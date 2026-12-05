import { StreamSession } from '../db/models.js';

export class SessionService {
  constructor({ sessionModel = StreamSession } = {}) {
    this.sessionModel = sessionModel;
    this.activeSession = null;
  }

  async loadActiveSession() {
    const doc = await this.sessionModel
      .findOne({ active: true })
      .sort({ startedAt: -1 })
      .lean();
    this.activeSession = doc || null;
    return this.activeSession;
  }

  getActiveSession() {
    return this.activeSession;
  }

  async startNewSession({ code, startedBy }) {
    const trimmedCode = String(code || '').trim();
    if (!trimmedCode || trimmedCode.length < 2 || trimmedCode.length > 64) {
      throw new Error('Session code must be between 2 and 64 characters.');
    }

    const startedAt = new Date();
    const sessionId = `sess_${startedAt.getTime()}`;

    await this.sessionModel.updateMany({ active: true }, { $set: { active: false } });
    const created = await this.sessionModel.create({
      sessionId,
      code: trimmedCode,
      startedAt,
      startedBy,
      active: true,
    });

    this.activeSession = created.toObject();
    return this.activeSession;
  }
}
