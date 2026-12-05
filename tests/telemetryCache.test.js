import test from 'node:test';
import assert from 'node:assert/strict';
import { TelemetryCache } from '../src/cache/telemetryCache.js';

function createMockUserModel(initialDocs = []) {
  const store = new Map(initialDocs.map((d) => [d.discordUserId, { ...d }]));
  const bulkCalls = [];

  return {
    store,
    bulkCalls,
    failNextBulk: false,
    find(filter) {
      const results = [...store.values()].filter((doc) =>
        filter.activeSessionId ? doc.activeSessionId === filter.activeSessionId : true
      );
      return {
        select() {
          return {
            async lean() {
              return results;
            },
          };
        },
      };
    },
    findOne(filter) {
      const doc = store.get(filter.discordUserId) || null;
      return {
        select() {
          return {
            async lean() {
              return doc;
            },
          };
        },
      };
    },
    async bulkWrite(ops) {
      if (this.failNextBulk) {
        this.failNextBulk = false;
        throw new Error('Simulated DB transient failure');
      }
      bulkCalls.push(ops);
      for (const op of ops) {
        const id = op.updateOne.filter.discordUserId;
        const existing = store.get(id) || { ...op.updateOne.update.$setOnInsert };
        store.set(id, { ...existing, ...op.updateOne.update.$set });
      }
      return { ok: 1 };
    },
  };
}

test('TelemetryCache accumulates telemetry in memory and flushes dirty records in batch', async () => {
  const userModel = createMockUserModel();
  const cache = new TelemetryCache({
    userModel,
    flushIntervalMs: 30_000,
    watchGapCapMinutes: 5,
  });

  const t0 = 1_700_000_000_000;
  await cache.recordMessage({
    discordUserId: 'u1',
    discordTag: 'user1#0001',
    activeSessionId: 'sess_1',
    timestampMs: t0,
  });
  await cache.recordMessage({
    discordUserId: 'u1',
    discordTag: 'user1#0001',
    activeSessionId: 'sess_1',
    timestampMs: t0 + 3 * 60_000,
  });
  await cache.recordMessage({
    discordUserId: 'u1',
    discordTag: 'user1#0001',
    activeSessionId: 'sess_1',
    timestampMs: t0 + 48 * 60_000,
  });

  assert.equal(userModel.bulkCalls.length, 0, 'No DB writes happen per message');
  assert.equal(cache.getDirtyCount(), 1);

  const telemetry = await cache.getSessionTelemetry('u1', 'sess_1');
  assert.equal(telemetry.messageCount, 3);
  assert.equal(telemetry.watchMinutes, 9); // 1 + 3 + min(45, 5)
  assert.equal(telemetry.spreadMinutes, 48);

  const flushRes = await cache.flushDirty();
  assert.equal(flushRes.flushed, 1);
  assert.equal(cache.getDirtyCount(), 0);
  assert.equal(userModel.store.get('u1').messageCount, 3);
});

test('TelemetryCache restores dirty flag if bulkWrite fails and resets on new session', async () => {
  const userModel = createMockUserModel();
  const cache = new TelemetryCache({ userModel });

  await cache.recordMessage({
    discordUserId: 'u2',
    activeSessionId: 'sess_A',
    timestampMs: 1_700_000_000_000,
  });

  userModel.failNextBulk = true;
  await assert.rejects(() => cache.flushDirty(), /Simulated DB transient failure/);
  assert.equal(cache.getDirtyCount(), 1);

  await cache.recordMessage({
    discordUserId: 'u2',
    activeSessionId: 'sess_B',
    timestampMs: 1_700_005_000_000,
  });
  const statsB = await cache.getSessionTelemetry('u2', 'sess_B');
  assert.equal(statsB.messageCount, 1);

  const shutdownRes = await cache.shutdown();
  assert.equal(shutdownRes.flushed, 1);
  assert.equal(userModel.store.get('u2').activeSessionId, 'sess_B');
});
