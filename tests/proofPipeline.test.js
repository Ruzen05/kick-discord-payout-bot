import test from 'node:test';
import assert from 'node:assert/strict';
import { processProofSubmission } from '../src/handlers/proofHandler.js';

function createMockModels({ userDoc, existingProofs = [], existingClaims = [] }) {
  const proofs = [...existingProofs];
  const claims = [...existingClaims];

  const userModel = {
    findOne: () => ({ lean: async () => userDoc }),
  };

  const proofModel = {
    findOne: (q) => ({
      select: () => ({
        lean: async () => proofs.find((p) => p.sha256 === q.sha256) || null,
      }),
      lean: async () => proofs.find((p) => p.sha256 === q.sha256) || null,
    }),
    find: () => ({
      select: () => ({ lean: async () => proofs }),
    }),
    async create(doc) {
      const row = { _id: `proof_${proofs.length + 1}`, ...doc };
      proofs.push(row);
      return row;
    },
    async updateOne(filter, update) {
      const row = proofs.find((p) => p._id === filter._id);
      if (row && update.$set) Object.assign(row, update.$set);
    },
  };

  const claimModel = {
    findOne: (q) => ({
      lean: async () =>
        claims.find((c) => c.sessionId === q.sessionId && c.discordUserId === q.discordUserId) ||
        null,
    }),
    async create(doc) {
      const row = { ...doc };
      claims.push(row);
      return row;
    },
  };

  return { userModel, proofModel, claimModel, proofs, claims };
}

const baseConfig = {
  duplicateDhashThreshold: 6,
  minMessages: 100,
  minSpreadMinutes: 45,
};

const activeSession = {
  sessionId: 'sess_100',
  code: 'STREAM42',
};

test('processProofSubmission approves valid screenshot + 100 msgs + 45m spread', async () => {
  const models = createMockModels({
    userDoc: {
      discordUserId: 'u1',
      kickUsername: 'kick_pro',
      payoutId: 'pro@upi',
      ineligible: false,
    },
  });

  const logged = [];
  const res = await processProofSubmission({
    discordUserId: 'u1',
    discordTag: 'pro#1',
    messageId: 'm1',
    messageUrl: 'https://discord.com/channels/1/2/m1',
    imageBuffer: Buffer.from('img-1'),
    activeSession,
    telemetryCache: {
      async getSessionTelemetry() {
        return {
          messageCount: 105,
          watchMinutes: 49,
          spreadMs: 47 * 60_000,
          spreadMinutes: 47,
        };
      },
    },
    ocrService: {
      async extractText() {
        return 'kick_pro: !watchtime STREAM42';
      },
    },
    payoutLogService: {
      async logEligiblePayout(payload) {
        logged.push(payload);
      },
    },
    config: baseConfig,
    hashFn: async () => ({ sha256: 'sha_1', dhash: '0000000000000001' }),
    ...models,
  });

  assert.equal(res.ok, true);
  assert.equal(models.claims.length, 1);
  assert.equal(logged.length, 1);
  assert.equal(models.proofs[0].passed, true);
});

test('processProofSubmission rejects 3-minute spam script and <100 messages with exact reasons', async () => {
  const models = createMockModels({
    userDoc: {
      discordUserId: 'u2',
      kickUsername: 'spammer',
      payoutId: 'spam@upi',
      ineligible: false,
    },
  });

  const res = await processProofSubmission({
    discordUserId: 'u2',
    discordTag: 'spam#2',
    messageId: 'm2',
    messageUrl: 'https://discord.com/channels/1/2/m2',
    imageBuffer: Buffer.from('img-2'),
    activeSession,
    telemetryCache: {
      async getSessionTelemetry() {
        return {
          messageCount: 80,
          watchMinutes: 3,
          spreadMs: 3 * 60_000,
          spreadMinutes: 3,
        };
      },
    },
    ocrService: {
      async extractText() {
        return 'spammer: !watchtime'; // also missing STREAM42
      },
    },
    payoutLogService: {},
    config: baseConfig,
    hashFn: async () => ({ sha256: 'sha_2', dhash: 'ffffffffffffffff' }),
    ...models,
  });

  assert.equal(res.ok, false);
  assert.equal(res.reasons.length, 3);
  assert.match(res.reasons[0], /Missing current session code/);
  assert.match(res.reasons[1], /<100 messages/);
  assert.match(res.reasons[2], /<45 minutes/);
});

test('processProofSubmission blocks duplicate screenshot and alerts PAYOUT_LOG_CHANNEL_ID', async () => {
  const models = createMockModels({
    userDoc: {
      discordUserId: 'u3',
      kickUsername: 'reuser',
      ineligible: false,
    },
    existingProofs: [
      {
        sha256: 'sha_existing',
        dhash: '00000000000000ff',
        discordUserId: 'u1',
        sessionId: 'sess_99',
        createdAt: new Date('2026-12-01T10:00:00Z'),
      },
    ],
  });

  const dupAlerts = [];
  const res = await processProofSubmission({
    discordUserId: 'u3',
    discordTag: 'reuser#3',
    messageId: 'm3',
    messageUrl: 'https://discord.com/channels/1/2/m3',
    imageBuffer: Buffer.from('img-dup'),
    activeSession,
    telemetryCache: {
      async getSessionTelemetry() {
        throw new Error('Should not reach telemetry when duplicate');
      },
    },
    ocrService: {
      async extractText() {
        throw new Error('Should not run OCR on duplicate image');
      },
    },
    payoutLogService: {
      async alertDuplicateScreenshot(payload) {
        dupAlerts.push(payload);
      },
    },
    config: baseConfig,
    hashFn: async () => ({ sha256: 'sha_existing', dhash: '00000000000000ff' }),
    ...models,
  });

  assert.equal(res.ok, false);
  assert.equal(res.duplicate, true);
  assert.equal(dupAlerts.length, 1);
  assert.equal(dupAlerts[0].submitterId, 'u3');
  assert.equal(dupAlerts[0].existingProof.discordUserId, 'u1');
});
