import express from 'express';

export function createHealthServer({
  port = 8080,
  telemetryCache,
  sessionService,
  isDatabaseConnected,
  isDiscordReady,
}) {
  const app = express();

  const healthPayload = () => ({
    status: 'ok',
    uptimeSeconds: Math.floor(process.uptime()),
    timestamp: new Date().toISOString(),
    dbConnected: isDatabaseConnected(),
    discordReady: isDiscordReady(),
    activeSessionId: sessionService?.getActiveSession()?.sessionId || null,
    cachedUsers: telemetryCache?.getSize() ?? 0,
    dirtyUsers: telemetryCache?.getDirtyCount() ?? 0,
  });

  app.get('/health', (_req, res) => {
    res.status(200).json(healthPayload());
  });

  app.get('/', (_req, res) => {
    res.status(200).json(healthPayload());
  });

  let server = null;

  return {
    app,
    start() {
      return new Promise((resolve) => {
        server = app.listen(port, () => resolve(server));
      });
    },
    stop() {
      return new Promise((resolve, reject) => {
        if (!server) return resolve();
        server.close((err) => (err ? reject(err) : resolve()));
      });
    },
  };
}
