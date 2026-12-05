import test from 'node:test';
import assert from 'node:assert/strict';
import { createHealthServer } from '../src/server/healthServer.js';

test('Health server responds 200 OK on /health with status telemetry', async () => {
  const srv = createHealthServer({
    port: 0,
    telemetryCache: { getSize: () => 420, getDirtyCount: () => 12 },
    sessionService: { getActiveSession: () => ({ sessionId: 'sess_live' }) },
    isDatabaseConnected: () => true,
    isDiscordReady: () => true,
  });

  const httpServer = await srv.start();
  try {
    const address = httpServer.address();
    const res = await fetch(`http://127.0.0.1:${address.port}/health`);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.status, 'ok');
    assert.equal(body.dbConnected, true);
    assert.equal(body.discordReady, true);
    assert.equal(body.activeSessionId, 'sess_live');
    assert.equal(body.cachedUsers, 420);
    assert.equal(body.dirtyUsers, 12);
  } finally {
    await srv.stop();
  }
});
