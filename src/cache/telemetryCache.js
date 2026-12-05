import { User } from '../db/models.js';

/**
 * High-concurrency in-memory telemetry cache backed by periodic MongoDB bulkWrites.
 * Avoids per-message disk or network writes while supporting 400-500+ concurrent chatters.
 */
export class TelemetryCache {
  constructor({
    userModel = User,
    flushIntervalMs = 30_000,
    watchGapCapMinutes = 5,
    logger = console,
  } = {}) {
    this.userModel = userModel;
    this.flushIntervalMs = flushIntervalMs;
    this.watchGapCapMinutes = watchGapCapMinutes;
    this.logger = logger;

    this.cache = new Map();
    this.pendingLoads = new Map();
    this.flushTimer = null;
    this.activeFlushPromise = null;
  }

  startAutoFlush() {
    if (this.flushTimer) return;
    this.flushTimer = setInterval(() => {
      this.flushDirty().catch((err) => {
        this.logger.error('[TelemetryCache] Periodic flush failed:', err);
      });
    }, this.flushIntervalMs);
    if (typeof this.flushTimer.unref === 'function') {
      this.flushTimer.unref();
    }
  }

  stopAutoFlush() {
    if (this.flushTimer) {
      clearInterval(this.flushTimer);
      this.flushTimer = null;
    }
  }

  /**
   * Warm cache for the current active session so existing users hit memory immediately.
   */
  async warmForSession(activeSessionId) {
    if (!activeSessionId) return 0;
    const docs = await this.userModel
      .find({ activeSessionId })
      .select(
        'discordUserId discordTag kickUsername payoutId ineligible ineligibleReason messageCount watchMinutes firstMessageAt lastMessageAt activeSessionId'
      )
      .lean();

    for (const doc of docs) {
      this.cache.set(doc.discordUserId, this.#docToEntry(doc));
    }
    return docs.length;
  }

  #docToEntry(doc) {
    return {
      discordUserId: doc.discordUserId,
      discordTag: doc.discordTag || '',
      kickUsername: doc.kickUsername || null,
      payoutId: doc.payoutId || null,
      ineligible: Boolean(doc.ineligible),
      ineligibleReason: doc.ineligibleReason || null,
      messageCount: Number(doc.messageCount || 0),
      watchMinutes: Number(doc.watchMinutes || 0),
      _watchMsCarry: 0,
      firstMessageAt: doc.firstMessageAt ? new Date(doc.firstMessageAt).getTime() : null,
      lastMessageAt: doc.lastMessageAt ? new Date(doc.lastMessageAt).getTime() : null,
      activeSessionId: doc.activeSessionId || null,
      dirty: false,
    };
  }

  #createBlankEntry(discordUserId, discordTag = '') {
    return {
      discordUserId,
      discordTag,
      kickUsername: null,
      payoutId: null,
      ineligible: false,
      ineligibleReason: null,
      messageCount: 0,
      watchMinutes: 0,
      _watchMsCarry: 0,
      firstMessageAt: null,
      lastMessageAt: null,
      activeSessionId: null,
      dirty: false,
    };
  }

  /**
   * Retrieve a user entry from memory, falling back to a single deduplicated DB read on cold miss.
   */
  async getOrLoad(discordUserId, discordTag = '') {
    const existing = this.cache.get(discordUserId);
    if (existing) {
      if (discordTag && existing.discordTag !== discordTag) {
        existing.discordTag = discordTag;
      }
      return existing;
    }

    if (this.pendingLoads.has(discordUserId)) {
      return this.pendingLoads.get(discordUserId);
    }

    const loadPromise = (async () => {
      try {
        const doc = await this.userModel
          .findOne({ discordUserId })
          .select(
            'discordUserId discordTag kickUsername payoutId ineligible ineligibleReason messageCount watchMinutes firstMessageAt lastMessageAt activeSessionId'
          )
          .lean();

        // Check again in case another path populated cache while awaiting
        if (this.cache.has(discordUserId)) {
          return this.cache.get(discordUserId);
        }

        const entry = doc
          ? this.#docToEntry(doc)
          : this.#createBlankEntry(discordUserId, discordTag);

        if (discordTag && !entry.discordTag) {
          entry.discordTag = discordTag;
        }
        this.cache.set(discordUserId, entry);
        return entry;
      } finally {
        this.pendingLoads.delete(discordUserId);
      }
    })();

    this.pendingLoads.set(discordUserId, loadPromise);
    return loadPromise;
  }

  /**
   * Update cached identity/eligibility fields immediately when DB bindings change.
   */
  syncIdentity(discordUserId, fields = {}) {
    const entry = this.cache.get(discordUserId);
    if (!entry) return;
    if ('kickUsername' in fields) entry.kickUsername = fields.kickUsername;
    if ('payoutId' in fields) entry.payoutId = fields.payoutId;
    if ('ineligible' in fields) entry.ineligible = Boolean(fields.ineligible);
    if ('ineligibleReason' in fields) entry.ineligibleReason = fields.ineligibleReason;
    if ('discordTag' in fields && fields.discordTag) entry.discordTag = fields.discordTag;
  }

  /**
   * Record a chat message in memory for the current active session.
   */
  async recordMessage({ discordUserId, discordTag = '', activeSessionId, timestampMs = Date.now() }) {
    if (!activeSessionId) return null;

    const entry = await this.getOrLoad(discordUserId, discordTag);

    if (entry.activeSessionId !== activeSessionId) {
      entry.activeSessionId = activeSessionId;
      entry.messageCount = 0;
      entry.watchMinutes = 0;
      entry._watchMsCarry = 0;
      entry.firstMessageAt = null;
      entry.lastMessageAt = null;
    }

    if (discordTag) {
      entry.discordTag = discordTag;
    }

    if (entry.firstMessageAt === null) {
      entry.firstMessageAt = timestampMs;
      entry.lastMessageAt = timestampMs;
      entry.watchMinutes = 1;
      entry._watchMsCarry = 0;
    } else {
      const gapMs = Math.max(0, timestampMs - entry.lastMessageAt);
      const maxGapMs = this.watchGapCapMinutes * 60_000;
      const creditedMs = Math.min(gapMs, maxGapMs) + entry._watchMsCarry;
      const addedMinutes = Math.floor(creditedMs / 60_000);
      entry._watchMsCarry = creditedMs % 60_000;
      entry.watchMinutes += addedMinutes;
      if (timestampMs > entry.lastMessageAt) {
        entry.lastMessageAt = timestampMs;
      }
    }

    entry.messageCount += 1;
    entry.dirty = true;
    return entry;
  }

  /**
   * Return normalized telemetry snapshot for a user in the specified session.
   */
  async getSessionTelemetry(discordUserId, activeSessionId) {
    const entry = await this.getOrLoad(discordUserId);
    if (!activeSessionId || entry.activeSessionId !== activeSessionId) {
      return {
        activeSessionId: activeSessionId || null,
        messageCount: 0,
        watchMinutes: 0,
        firstMessageAt: null,
        lastMessageAt: null,
        spreadMs: 0,
        spreadMinutes: 0,
      };
    }

    const spreadMs =
      entry.firstMessageAt !== null && entry.lastMessageAt !== null
        ? Math.max(0, entry.lastMessageAt - entry.firstMessageAt)
        : 0;

    return {
      activeSessionId: entry.activeSessionId,
      messageCount: entry.messageCount,
      watchMinutes: entry.watchMinutes,
      firstMessageAt: entry.firstMessageAt,
      lastMessageAt: entry.lastMessageAt,
      spreadMs,
      spreadMinutes: Math.floor(spreadMs / 60_000),
    };
  }

  getDirtyCount() {
    let count = 0;
    for (const entry of this.cache.values()) {
      if (entry.dirty) count += 1;
    }
    return count;
  }

  getSize() {
    return this.cache.size;
  }

  /**
   * Flush all dirty cache records to MongoDB in a single bulkWrite batch.
   */
  async flushDirty() {
    if (this.activeFlushPromise) {
      return this.activeFlushPromise;
    }

    this.activeFlushPromise = this.#executeFlush();
    try {
      return await this.activeFlushPromise;
    } finally {
      this.activeFlushPromise = null;
    }
  }

  async #executeFlush() {
    const dirtyEntries = [];
    for (const entry of this.cache.values()) {
      if (entry.dirty) {
        entry.dirty = false;
        dirtyEntries.push({
          entry,
          snapshot: {
            discordUserId: entry.discordUserId,
            discordTag: entry.discordTag,
            messageCount: entry.messageCount,
            watchMinutes: entry.watchMinutes,
            firstMessageAt: entry.firstMessageAt ? new Date(entry.firstMessageAt) : null,
            lastMessageAt: entry.lastMessageAt ? new Date(entry.lastMessageAt) : null,
            activeSessionId: entry.activeSessionId,
          },
        });
      }
    }

    if (dirtyEntries.length === 0) {
      return { flushed: 0 };
    }

    const ops = dirtyEntries.map(({ snapshot }) => ({
      updateOne: {
        filter: { discordUserId: snapshot.discordUserId },
        update: {
          $set: {
            discordTag: snapshot.discordTag,
            messageCount: snapshot.messageCount,
            watchMinutes: snapshot.watchMinutes,
            firstMessageAt: snapshot.firstMessageAt,
            lastMessageAt: snapshot.lastMessageAt,
            activeSessionId: snapshot.activeSessionId,
          },
          $setOnInsert: {
            discordUserId: snapshot.discordUserId,
            ineligible: false,
          },
        },
        upsert: true,
      },
    }));

    try {
      await this.userModel.bulkWrite(ops, { ordered: false });
      return { flushed: ops.length };
    } catch (err) {
      // Restore dirty flags so unsaved increments are retried on next flush
      for (const { entry } of dirtyEntries) {
        entry.dirty = true;
      }
      throw err;
    }
  }

  /**
   * Stop periodic timer and perform a final flush for graceful shutdown.
   */
  async shutdown() {
    this.stopAutoFlush();
    if (this.activeFlushPromise) {
      await this.activeFlushPromise;
    }
    return this.flushDirty();
  }
}
