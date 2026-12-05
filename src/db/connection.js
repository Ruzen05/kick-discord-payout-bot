import mongoose from 'mongoose';
import { User, StreamSession, ScreenshotProof, PayoutClaim } from './models.js';

export async function connectDatabase(uri) {
  mongoose.set('strictQuery', true);
  await mongoose.connect(uri, {
    maxPoolSize: 10,
    minPoolSize: 1,
    serverSelectionTimeoutMS: 10_000,
    socketTimeoutMS: 45_000,
  });

  // Ensure unique partial indexes exist before accepting traffic
  await Promise.all([
    User.syncIndexes(),
    StreamSession.syncIndexes(),
    ScreenshotProof.syncIndexes(),
    PayoutClaim.syncIndexes(),
  ]);
}

export async function disconnectDatabase() {
  if (mongoose.connection.readyState !== 0) {
    await mongoose.disconnect();
  }
}

export function isDatabaseConnected() {
  return mongoose.connection.readyState === 1;
}
