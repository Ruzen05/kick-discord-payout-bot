import mongoose from 'mongoose';

const userSchema = new mongoose.Schema(
  {
    discordUserId: { type: String, required: true, unique: true },
    discordTag: { type: String, default: '' },
    kickUsername: { type: String, default: null },
    kickUsernameLower: { type: String, default: undefined },
    payoutId: { type: String, default: null },
    payoutIdLower: { type: String, default: undefined },
    ineligible: { type: Boolean, default: false, index: true },
    ineligibleReason: { type: String, default: null },
    flaggedWithIds: { type: [String], default: [] },
    flaggedAt: { type: Date, default: null },

    // Live / latest stream session telemetry
    messageCount: { type: Number, default: 0 },
    watchMinutes: { type: Number, default: 0 },
    firstMessageAt: { type: Date, default: null },
    lastMessageAt: { type: Date, default: null },
    activeSessionId: { type: String, default: null, index: true },
  },
  { timestamps: true }
);

// Strict 1-to-1-to-1 uniqueness across discordUserId, kickUsername (case-insensitive), and payoutId.
userSchema.index(
  { kickUsernameLower: 1 },
  {
    unique: true,
    partialFilterExpression: { kickUsernameLower: { $type: 'string' } },
  }
);

userSchema.index(
  { payoutIdLower: 1 },
  {
    unique: true,
    partialFilterExpression: { payoutIdLower: { $type: 'string' } },
  }
);

const streamSessionSchema = new mongoose.Schema(
  {
    sessionId: { type: String, required: true, unique: true },
    code: { type: String, required: true },
    startedAt: { type: Date, required: true, default: Date.now },
    startedBy: { type: String, required: true },
    active: { type: Boolean, default: true, index: true },
  },
  { timestamps: true }
);

const screenshotProofSchema = new mongoose.Schema(
  {
    sha256: { type: String, required: true, unique: true },
    dhash: { type: String, required: true, index: true },
    discordUserId: { type: String, required: true, index: true },
    sessionId: { type: String, required: true, index: true },
    messageId: { type: String, required: true },
    passed: { type: Boolean, default: false },
    createdAt: { type: Date, default: Date.now, index: true },
  },
  { timestamps: false }
);

const payoutClaimSchema = new mongoose.Schema(
  {
    sessionId: { type: String, required: true },
    sessionCode: { type: String, required: true },
    discordUserId: { type: String, required: true },
    kickUsername: { type: String, required: true },
    payoutId: { type: String, default: null },
    messageCount: { type: Number, required: true },
    watchMinutes: { type: Number, required: true },
    spreadMinutes: { type: Number, required: true },
    proofMessageId: { type: String, required: true },
    proofUrl: { type: String, default: '' },
    sha256: { type: String, required: true },
    paid: { type: Boolean, default: false },
    verifiedAt: { type: Date, default: Date.now },
  },
  { timestamps: true }
);

payoutClaimSchema.index({ sessionId: 1, discordUserId: 1 }, { unique: true });

export const User = mongoose.models.User || mongoose.model('User', userSchema);
export const StreamSession =
  mongoose.models.StreamSession || mongoose.model('StreamSession', streamSessionSchema);
export const ScreenshotProof =
  mongoose.models.ScreenshotProof || mongoose.model('ScreenshotProof', screenshotProofSchema);
export const PayoutClaim =
  mongoose.models.PayoutClaim || mongoose.model('PayoutClaim', payoutClaimSchema);
