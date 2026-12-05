import sharp from 'sharp';
import { createWorker } from 'tesseract.js';

/**
 * Preprocess screenshot for OCR:
 * - Detect dark-mode screenshots (typical Kick chat) and invert so text is dark on light.
 * - Grayscale + normalize contrast + upscale small screenshots.
 */
export async function preprocessForOcr(buffer) {
  const base = sharp(buffer).rotate();
  const [metadata, stats] = await Promise.all([base.metadata(), base.stats()]);

  const meanLuminance =
    stats.channels.length > 0
      ? stats.channels.slice(0, 3).reduce((acc, ch) => acc + ch.mean, 0) /
        Math.min(3, stats.channels.length)
      : 128;

  let pipeline = sharp(buffer).rotate().grayscale();

  if (meanLuminance < 128) {
    pipeline = pipeline.negate({ alpha: false });
  }

  pipeline = pipeline.normalize();

  if (metadata.width && metadata.width < 1200) {
    const targetWidth = Math.min(metadata.width * 2, 2400);
    pipeline = pipeline.resize({ width: targetWidth, kernel: 'lanczos3' });
  }

  return pipeline.png().toBuffer();
}

/**
 * Evaluate extracted OCR text against the three required verification criteria:
 * (a) user's linked kickUsername appears in the image
 * (b) !watchtime command text is visible
 * (c) current !sessioncode appears in the chat text
 */
export function verifyOcrRequirements({ text, kickUsername, sessionCode }) {
  const normalizedText = String(text || '')
    .replace(/\s+/g, ' ')
    .trim();
  const lowerText = normalizedText.toLowerCase();

  const lowerKick = String(kickUsername || '').trim().toLowerCase();
  const lowerCode = String(sessionCode || '').trim().toLowerCase();

  const hasKickUsername = Boolean(lowerKick) && lowerText.includes(lowerKick);
  const hasWatchtimeCmd = /!\s*watchtime/i.test(normalizedText);
  const hasSessionCode = Boolean(lowerCode) && lowerText.includes(lowerCode);

  return {
    passed: hasKickUsername && hasWatchtimeCmd && hasSessionCode,
    hasKickUsername,
    hasWatchtimeCmd,
    hasSessionCode,
    normalizedText,
  };
}

/**
 * Bounded-concurrency OCR service using a reusable Tesseract worker pool
 * so burst screenshot uploads never exceed Render free-tier memory limits.
 */
export class OcrService {
  constructor({ concurrency = 1, logger = console } = {}) {
    this.concurrency = Math.max(1, concurrency);
    this.logger = logger;
    this.workers = [];
    this.idleWorkers = [];
    this.waitQueue = [];
    this.shuttingDown = false;
  }

  async #createWorkerInstance() {
    const worker = await createWorker('eng', 1, {
      logger: () => {},
    });
    return worker;
  }

  async #acquireWorker() {
    if (this.shuttingDown) {
      throw new Error('OCR service is shutting down');
    }

    if (this.idleWorkers.length > 0) {
      return this.idleWorkers.pop();
    }

    if (this.workers.length < this.concurrency) {
      // Reserve slot synchronously before async creation
      const placeholder = { placeholder: true };
      this.workers.push(placeholder);
      try {
        const worker = await this.#createWorkerInstance();
        const idx = this.workers.indexOf(placeholder);
        if (idx !== -1) this.workers[idx] = worker;
        return worker;
      } catch (err) {
        const idx = this.workers.indexOf(placeholder);
        if (idx !== -1) this.workers.splice(idx, 1);
        throw err;
      }
    }

    return new Promise((resolve, reject) => {
      this.waitQueue.push({ resolve, reject });
    });
  }

  #releaseWorker(worker, broken = false) {
    if (broken) {
      const idx = this.workers.indexOf(worker);
      if (idx !== -1) this.workers.splice(idx, 1);
      worker.terminate().catch(() => {});
      if (this.waitQueue.length > 0 && !this.shuttingDown) {
        const next = this.waitQueue.shift();
        this.#acquireWorker().then(next.resolve, next.reject);
      }
      return;
    }

    if (this.waitQueue.length > 0 && !this.shuttingDown) {
      const next = this.waitQueue.shift();
      next.resolve(worker);
      return;
    }

    this.idleWorkers.push(worker);
  }

  async extractText(imageBuffer) {
    const processed = await preprocessForOcr(imageBuffer);
    const worker = await this.#acquireWorker();
    let broken = false;

    try {
      const {
        data: { text },
      } = await worker.recognize(processed);
      return text || '';
    } catch (err) {
      broken = true;
      this.logger.error('[OcrService] Worker recognition error:', err);
      throw err;
    } finally {
      this.#releaseWorker(worker, broken);
    }
  }

  async shutdown() {
    this.shuttingDown = true;
    while (this.waitQueue.length > 0) {
      const waiter = this.waitQueue.shift();
      waiter.reject(new Error('OCR service terminated'));
    }
    const terminations = this.workers
      .filter((w) => w && !w.placeholder && typeof w.terminate === 'function')
      .map((w) => w.terminate().catch(() => {}));
    this.workers = [];
    this.idleWorkers = [];
    await Promise.all(terminations);
  }
}
