import { Client, GatewayIntentBits, Events } from 'discord.js';
import { loadConfig } from './config.js';
import { connectDatabase, disconnectDatabase, isDatabaseConnected } from './db/connection.js';
import { TelemetryCache } from './cache/telemetryCache.js';
import { SessionService } from './services/sessionService.js';
import { OcrService } from './services/ocrService.js';
import { PayoutLogService } from './services/payoutLogService.js';
import { createProofMessageHandler } from './handlers/proofHandler.js';
import { createCommandAndChatHandler } from './handlers/commandHandler.js';
import { createHealthServer } from './server/healthServer.js';

async function main() {
  const config = loadConfig({ validate: true });

  await connectDatabase(config.dbUri);
  console.log('[DB] Connected to MongoDB and synced indexes.');

  const sessionService = new SessionService();
  const activeSession = await sessionService.loadActiveSession();
  console.log(
    activeSession
      ? `[Session] Resumed active session ${activeSession.sessionId}`
      : '[Session] No active session yet (waiting for !sessioncode)'
  );

  const telemetryCache = new TelemetryCache({
    flushIntervalMs: config.flushIntervalMs,
    watchGapCapMinutes: config.watchGapCapMinutes,
  });

  if (activeSession) {
    const warmed = await telemetryCache.warmForSession(activeSession.sessionId);
    console.log(`[Cache] Warmed ${warmed} users for active session.`);
  }
  telemetryCache.startAutoFlush();

  const ocrService = new OcrService({ concurrency: config.ocrConcurrency });

  const client = new Client({
    intents: [
      GatewayIntentBits.Guilds,
      GatewayIntentBits.GuildMessages,
      GatewayIntentBits.MessageContent,
    ],
  });

  const payoutLogService = new PayoutLogService({
    client,
    payoutLogChannelId: config.payoutLogChannelId,
  });

  const handleProofMessage = createProofMessageHandler({
    config,
    sessionService,
    telemetryCache,
    ocrService,
    payoutLogService,
  });

  const handleCommandOrChat = createCommandAndChatHandler({
    config,
    telemetryCache,
    sessionService,
    payoutLogService,
  });

  client.once(Events.ClientReady, (readyClient) => {
    console.log(`[Discord] Logged in as ${readyClient.user.tag}`);
  });

  client.on(Events.MessageCreate, async (message) => {
    try {
      const handledAsProof = await handleProofMessage(message);
      if (!handledAsProof) {
        await handleCommandOrChat(message);
      }
    } catch (err) {
      console.error('[Discord] Unhandled message error:', err);
    }
  });

  const healthServer = createHealthServer({
    port: config.port,
    telemetryCache,
    sessionService,
    isDatabaseConnected,
    isDiscordReady: () => client.isReady(),
  });

  await healthServer.start();
  console.log(`[HTTP] Health check listening on port ${config.port} (/health)`);

  await client.login(config.discordToken);

  let shuttingDown = false;
  async function gracefulShutdown(signal) {
    if (shuttingDown) return;
    shuttingDown = true;
    console.log(`[Shutdown] Received ${signal}. Flushing dirty telemetry cache...`);

    try {
      const result = await telemetryCache.shutdown();
      console.log(`[Shutdown] Flushed ${result.flushed} dirty user record(s).`);
    } catch (err) {
      console.error('[Shutdown] Failed final cache flush:', err);
    }

    await Promise.allSettled([
      ocrService.shutdown(),
      healthServer.stop(),
      client.destroy(),
      disconnectDatabase(),
    ]);

    console.log('[Shutdown] Clean exit.');
    process.exit(0);
  }

  process.on('SIGINT', () => gracefulShutdown('SIGINT'));
  process.on('SIGTERM', () => gracefulShutdown('SIGTERM'));
}

main().catch((err) => {
  console.error('[Fatal] Startup failed:', err);
  process.exit(1);
});
