import test from 'node:test';
import assert from 'node:assert/strict';
import { linkKickUsername, linkPayoutId } from '../src/services/antiAltService.js';

function createInMemoryUserModel() {
  const users = new Map();

  function matchesFilter(doc, filter) {
    for (const [key, val] of Object.entries(filter)) {
      if (val && typeof val === 'object' && '$ne' in val) {
        if (doc[key] === val.$ne) return false;
      } else if (doc[key] !== val) {
        return false;
      }
    }
    return true;
  }

  return {
    users,
    findOne(filter) {
      let found = null;
      for (const doc of users.values()) {
        if (matchesFilter(doc, filter)) {
          found = { ...doc };
          break;
        }
      }
      return {
        select() {
          return this;
        },
        async lean() {
          return found;
        },
      };
    },
    async findOneAndUpdate(filter, update, options = {}) {
      const id = filter.discordUserId;
      let doc = users.get(id);
      if (!doc && options.upsert) {
        doc = {
          discordUserId: id,
          ineligible: false,
          flaggedWithIds: [],
          ...(update.$setOnInsert || {}),
        };
      }
      if (!doc) return null;

      if (update.$set) {
        // Simulate unique index check on kickUsernameLower & payoutIdLower
        for (const other of users.values()) {
          if (other.discordUserId === id) continue;
          if (
            update.$set.kickUsernameLower &&
            other.kickUsernameLower === update.$set.kickUsernameLower
          ) {
            const err = new Error('Duplicate key');
            err.code = 11000;
            throw err;
          }
          if (update.$set.payoutIdLower && other.payoutIdLower === update.$set.payoutIdLower) {
            const err = new Error('Duplicate key');
            err.code = 11000;
            throw err;
          }
        }
        Object.assign(doc, update.$set);
      }

      if (update.$addToSet) {
        for (const [k, v] of Object.entries(update.$addToSet)) {
          const arr = Array.isArray(doc[k]) ? doc[k] : [];
          if (!arr.includes(v)) arr.push(v);
          doc[k] = arr;
        }
      }

      users.set(id, doc);
      return { ...doc };
    },
  };
}

test('Anti-alt enforces strict 1-to-1-to-1 lock and flags both Discord IDs on conflict', async () => {
  const userModel = createInMemoryUserModel();
  const alerts = [];
  const alertFn = async (payload) => alerts.push(payload);

  // User 1 links Kick and payout ID cleanly
  const r1 = await linkKickUsername({
    discordUserId: '111',
    discordTag: 'main#1',
    rawKickUsername: 'StreamerFan_99',
    userModel,
    alertFn,
  });
  assert.equal(r1.ok, true);

  const p1 = await linkPayoutId({
    discordUserId: '111',
    discordTag: 'main#1',
    rawPayoutId: 'fan@okaxis',
    userModel,
    alertFn,
  });
  assert.equal(p1.ok, true);

  // User 2 attempts same Kick username with different casing -> blocked & both flagged!
  const r2 = await linkKickUsername({
    discordUserId: '222',
    discordTag: 'alt#2',
    rawKickUsername: 'streamerfan_99',
    userModel,
    alertFn,
  });
  assert.equal(r2.ok, false);
  assert.equal(r2.code, 'ALT_CONFLICT');
  assert.equal(userModel.users.get('111').ineligible, true);
  assert.equal(userModel.users.get('222').ineligible, true);
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].offenderId, '222');
  assert.equal(alerts[0].ownerId, '111');

  // User 3 attempts same payout ID -> blocked & flagged with 111
  const p3 = await linkPayoutId({
    discordUserId: '333',
    discordTag: 'alt#3',
    rawPayoutId: 'FAN@OKAXIS',
    userModel,
    alertFn,
  });
  assert.equal(p3.ok, false);
  assert.equal(p3.code, 'ALT_CONFLICT');
  assert.equal(userModel.users.get('333').ineligible, true);
  assert.equal(alerts.length, 2);
});
