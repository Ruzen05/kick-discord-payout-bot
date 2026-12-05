import { User } from '../db/models.js';

const KICK_USERNAME_REGEX = /^[a-zA-Z0-9_-]{2,30}$/;

export function normalizeKickUsername(raw) {
  const trimmed = String(raw || '').trim().replace(/^@+/, '');
  if (!KICK_USERNAME_REGEX.test(trimmed)) {
    return null;
  }
  return {
    display: trimmed,
    lower: trimmed.toLowerCase(),
  };
}

export function normalizePayoutId(raw) {
  const trimmed = String(raw || '').trim();
  if (trimmed.length < 3 || trimmed.length > 100 || /\s/.test(trimmed)) {
    return null;
  }
  return {
    display: trimmed,
    lower: trimmed.toLowerCase(),
  };
}

async function flagBothAccounts({
  userModel,
  telemetryCache,
  offenderId,
  offenderTag,
  ownerId,
  fieldLabel,
  valueDisplay,
  alertFn,
}) {
  const now = new Date();
  const reason = `Anti-alt conflict on ${fieldLabel}: "${valueDisplay}" (${offenderId} vs ${ownerId})`;

  await Promise.all([
    userModel.findOneAndUpdate(
      { discordUserId: offenderId },
      {
        $set: {
          discordTag: offenderTag || '',
          ineligible: true,
          ineligibleReason: reason,
          flaggedAt: now,
        },
        $addToSet: { flaggedWithIds: ownerId },
        $setOnInsert: { discordUserId: offenderId },
      },
      { upsert: true, new: true }
    ),
    userModel.findOneAndUpdate(
      { discordUserId: ownerId },
      {
        $set: {
          ineligible: true,
          ineligibleReason: reason,
          flaggedAt: now,
        },
        $addToSet: { flaggedWithIds: offenderId },
      },
      { new: true }
    ),
  ]);

  telemetryCache?.syncIdentity(offenderId, {
    ineligible: true,
    ineligibleReason: reason,
    discordTag: offenderTag,
  });
  telemetryCache?.syncIdentity(ownerId, {
    ineligible: true,
    ineligibleReason: reason,
  });

  if (typeof alertFn === 'function') {
    await alertFn({
      offenderId,
      ownerId,
      fieldLabel,
      valueDisplay,
      reason,
    });
  }
}

/**
 * Bind a Kick username under strict 1-to-1-to-1 uniqueness.
 * Conflicts immediately block and flag BOTH Discord IDs as ineligible.
 */
export async function linkKickUsername({
  discordUserId,
  discordTag = '',
  rawKickUsername,
  userModel = User,
  telemetryCache,
  alertFn,
}) {
  const parsed = normalizeKickUsername(rawKickUsername);
  if (!parsed) {
    return {
      ok: false,
      code: 'INVALID_FORMAT',
      message: 'Invalid Kick username. Use 2-30 characters (`a-z`, `0-9`, `_`, `-`).',
    };
  }

  const currentUser = await userModel.findOne({ discordUserId }).lean();
  if (currentUser?.ineligible) {
    return {
      ok: false,
      code: 'INELIGIBLE',
      message: `Your account is marked **ineligible** (${currentUser.ineligibleReason || 'flagged by anti-alt'}).`,
    };
  }

  if (currentUser?.kickUsernameLower && currentUser.kickUsernameLower !== parsed.lower) {
    return {
      ok: false,
      code: 'ALREADY_LOCKED',
      message: `Your Discord account is already locked to Kick username \`${currentUser.kickUsername}\`. Ask a mod to unlink it first.`,
    };
  }

  if (currentUser?.kickUsernameLower === parsed.lower) {
    return {
      ok: true,
      alreadyLinked: true,
      kickUsername: currentUser.kickUsername,
    };
  }

  const conflictOwner = await userModel
    .findOne({
      kickUsernameLower: parsed.lower,
      discordUserId: { $ne: discordUserId },
    })
    .select('discordUserId kickUsername')
    .lean();

  if (conflictOwner) {
    await flagBothAccounts({
      userModel,
      telemetryCache,
      offenderId: discordUserId,
      offenderTag: discordTag,
      ownerId: conflictOwner.discordUserId,
      fieldLabel: 'Kick username',
      valueDisplay: parsed.display,
      alertFn,
    });

    return {
      ok: false,
      code: 'ALT_CONFLICT',
      conflictOwnerId: conflictOwner.discordUserId,
      message:
        `Submission blocked: Kick username \`${parsed.display}\` is already tied to another Discord account. ` +
        `Both Discord accounts have been flagged and marked **ineligible**.`,
    };
  }

  try {
    const updated = await userModel.findOneAndUpdate(
      { discordUserId },
      {
        $set: {
          discordTag,
          kickUsername: parsed.display,
          kickUsernameLower: parsed.lower,
        },
        $setOnInsert: {
          discordUserId,
          ineligible: false,
        },
      },
      { upsert: true, new: true }
    );

    telemetryCache?.syncIdentity(discordUserId, {
      kickUsername: updated.kickUsername,
      discordTag,
    });

    return {
      ok: true,
      alreadyLinked: false,
      kickUsername: updated.kickUsername,
    };
  } catch (err) {
    if (err?.code === 11000) {
      const raceOwner = await userModel
        .findOne({ kickUsernameLower: parsed.lower, discordUserId: { $ne: discordUserId } })
        .select('discordUserId')
        .lean();

      if (raceOwner) {
        await flagBothAccounts({
          userModel,
          telemetryCache,
          offenderId: discordUserId,
          offenderTag: discordTag,
          ownerId: raceOwner.discordUserId,
          fieldLabel: 'Kick username',
          valueDisplay: parsed.display,
          alertFn,
        });
      }

      return {
        ok: false,
        code: 'ALT_CONFLICT',
        conflictOwnerId: raceOwner?.discordUserId || null,
        message:
          `Submission blocked: Kick username \`${parsed.display}\` is already tied to another Discord account. ` +
          `Both Discord accounts have been flagged and marked **ineligible**.`,
      };
    }
    throw err;
  }
}

/**
 * Bind a payout ID (e.g., UPI / handle) under strict 1-to-1-to-1 uniqueness.
 * Conflicts immediately block and flag BOTH Discord IDs as ineligible.
 */
export async function linkPayoutId({
  discordUserId,
  discordTag = '',
  rawPayoutId,
  userModel = User,
  telemetryCache,
  alertFn,
}) {
  const parsed = normalizePayoutId(rawPayoutId);
  if (!parsed) {
    return {
      ok: false,
      code: 'INVALID_FORMAT',
      message: 'Invalid payout ID. Must be 3-100 characters with no spaces (e.g. `name@upi`).',
    };
  }

  const currentUser = await userModel.findOne({ discordUserId }).lean();
  if (currentUser?.ineligible) {
    return {
      ok: false,
      code: 'INELIGIBLE',
      message: `Your account is marked **ineligible** (${currentUser.ineligibleReason || 'flagged by anti-alt'}).`,
    };
  }

  if (currentUser?.payoutIdLower && currentUser.payoutIdLower !== parsed.lower) {
    return {
      ok: false,
      code: 'ALREADY_LOCKED',
      message: `Your Discord account is already locked to a payout ID (\`${currentUser.payoutId}\`). Ask a mod to unlink it first.`,
    };
  }

  if (currentUser?.payoutIdLower === parsed.lower) {
    return {
      ok: true,
      alreadyLinked: true,
      payoutId: currentUser.payoutId,
    };
  }

  const conflictOwner = await userModel
    .findOne({
      payoutIdLower: parsed.lower,
      discordUserId: { $ne: discordUserId },
    })
    .select('discordUserId payoutId')
    .lean();

  if (conflictOwner) {
    await flagBothAccounts({
      userModel,
      telemetryCache,
      offenderId: discordUserId,
      offenderTag: discordTag,
      ownerId: conflictOwner.discordUserId,
      fieldLabel: 'Payout ID',
      valueDisplay: parsed.display,
      alertFn,
    });

    return {
      ok: false,
      code: 'ALT_CONFLICT',
      conflictOwnerId: conflictOwner.discordUserId,
      message:
        `Submission blocked: Payout ID \`${parsed.display}\` is already tied to another Discord account. ` +
        `Both Discord accounts have been flagged and marked **ineligible**.`,
    };
  }

  try {
    const updated = await userModel.findOneAndUpdate(
      { discordUserId },
      {
        $set: {
          discordTag,
          payoutId: parsed.display,
          payoutIdLower: parsed.lower,
        },
        $setOnInsert: {
          discordUserId,
          ineligible: false,
        },
      },
      { upsert: true, new: true }
    );

    telemetryCache?.syncIdentity(discordUserId, {
      payoutId: updated.payoutId,
      discordTag,
    });

    return {
      ok: true,
      alreadyLinked: false,
      payoutId: updated.payoutId,
    };
  } catch (err) {
    if (err?.code === 11000) {
      const raceOwner = await userModel
        .findOne({ payoutIdLower: parsed.lower, discordUserId: { $ne: discordUserId } })
        .select('discordUserId')
        .lean();

      if (raceOwner) {
        await flagBothAccounts({
          userModel,
          telemetryCache,
          offenderId: discordUserId,
          offenderTag: discordTag,
          ownerId: raceOwner.discordUserId,
          fieldLabel: 'Payout ID',
          valueDisplay: parsed.display,
          alertFn,
        });
      }

      return {
        ok: false,
        code: 'ALT_CONFLICT',
        conflictOwnerId: raceOwner?.discordUserId || null,
        message:
          `Submission blocked: Payout ID \`${parsed.display}\` is already tied to another Discord account. ` +
          `Both Discord accounts have been flagged and marked **ineligible**.`,
      };
    }
    throw err;
  }
}
