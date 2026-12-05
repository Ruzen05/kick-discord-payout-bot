import 'dotenv/config';

function parsePositiveInt(value, fallback) {
  const parsed = Number.parseInt(value ?? '', 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

function parseNonNegativeInt(value, fallback) {
  const parsed = Number.parseInt(value ?? '', 10);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

function parseIdList(value) {
  if (!value) return new Set();
  return new Set(
    value
      .split(',')
      .map((id) => id.trim())
      .filter(Boolean)
  );
}

export function loadConfig({ validate = true } = {}) {
  const dbUri = process.env.MONGO_URI || process.env.DATABASE_URL || '';

  const config = {
    discordToken: process.env.DISCORD_TOKEN || '',
    dbUri,
    proofChannelId: process.env.PROOF_CHANNEL_ID || '',
    payoutLogChannelId: process.env.PAYOUT_LOG_CHANNEL_ID || '',
    trackedChannelIds: parseIdList(process.env.TRACKED_CHANNEL_IDS),
    modRoleId: process.env.MOD_ROLE_ID || '',
    commandPrefix: process.env.COMMAND_PREFIX || '!',
    port: parsePositiveInt(process.env.PORT, 8080),
    flushIntervalMs: parsePositiveInt(process.env.FLUSH_INTERVAL_MS, 30_000),
    minMessages: parsePositiveInt(process.env.MIN_MESSAGES, 100),
    minSpreadMinutes: parsePositiveInt(process.env.MIN_SPREAD_MINUTES, 45),
    duplicateDhashThreshold: parseNonNegativeInt(process.env.DUPLICATE_DHASH_THRESHOLD, 6),
    ocrConcurrency: parsePositiveInt(process.env.OCR_CONCURRENCY, 1),
    watchGapCapMinutes: parsePositiveInt(process.env.WATCH_GAP_CAP_MINUTES, 5),
    maxImageBytes: parsePositiveInt(process.env.MAX_IMAGE_BYTES, 10 * 1024 * 1024),
  };

  if (validate) {
    const missing = [];
    if (!config.discordToken) missing.push('DISCORD_TOKEN');
    if (!config.dbUri) missing.push('MONGO_URI (or DATABASE_URL)');
    if (!config.proofChannelId) missing.push('PROOF_CHANNEL_ID');
    if (!config.payoutLogChannelId) missing.push('PAYOUT_LOG_CHANNEL_ID');

    if (missing.length > 0) {
      throw new Error(`Missing required environment variables: ${missing.join(', ')}`);
    }
  }

  return config;
}
