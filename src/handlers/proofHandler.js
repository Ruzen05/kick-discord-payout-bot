import { User, ScreenshotProof, PayoutClaim } from '../db/models.js';
import { computeImageHashes, findDuplicateProof } from '../services/imageHash.js';
import { verifyOcrRequirements } from '../services/ocrService.js';

const IMAGE_EXTENSIONS = /\.(png|jpe?g|webp|gif|bmp)$/i;

export function findImageAttachment(attachments) {
  if (!attachments) return null;
  for (const att of attachments.values ? attachments.values() : attachments) {
    if (att.contentType?.startsWith('image/')) return att;
    if (att.name && IMAGE_EXTENSIONS.test(att.name)) return att;
  }
  return null;
}

export async function downloadAttachmentBuffer(url, maxBytes = 10 * 1024 * 1024) {
  const response = await fetch(url, {
    signal: AbortSignal.timeout(15_000),
  });

  if (!response.ok) {
    throw new Error(`Failed to download screenshot (HTTP ${response.status})`);
  }

  const contentLength = Number(response.headers.get('content-length') || 0);
  if (contentLength > maxBytes) {
    throw new Error(`Image exceeds maximum allowed size (${Math.round(maxBytes / (1024 * 1024))}MB).`);
  }

  const arrayBuffer = await response.arrayBuffer();
  const buffer = Buffer.from(arrayBuffer);
  if (buffer.length > maxBytes) {
    throw new Error(`Image exceeds maximum allowed size (${Math.round(maxBytes / (1024 * 1024))}MB).`);
  }
  return buffer;
}

/**
 * Pure/injectable verification pipeline for a submitted proof screenshot.
 */
export async function processProofSubmission({
  discordUserId,
  discordTag,
  messageId,
  messageUrl,
  imageBuffer,
  activeSession,
  telemetryCache,
  ocrService,
  payoutLogService,
  config,
  userModel = User,
  proofModel = ScreenshotProof,
  claimModel = PayoutClaim,
  hashFn = computeImageHashes,
  duplicateCheckFn = findDuplicateProof,
}) {
  if (!activeSession) {
    return {
      ok: false,
      reasons: ['No active stream session is running. Wait for a mod to set `!sessioncode <code>`.'],
    };
  }

  const user = await userModel.findOne({ discordUserId }).lean();

  if (user?.ineligible) {
    return {
      ok: false,
      reasons: [`Account marked ineligible: ${user.ineligibleReason || 'Anti-alt violation'}`],
    };
  }

  if (!user?.kickUsername) {
    return {
      ok: false,
      reasons: ['Kick account not linked. Run `!linkkick <your_kick_username>` first.'],
    };
  }

  const existingClaim = await claimModel
    .findOne({ sessionId: activeSession.sessionId, discordUserId })
    .lean();

  if (existingClaim) {
    return {
      ok: false,
      reasons: ['You have already been verified for the current stream session.'],
    };
  }

  const { sha256, dhash } = await hashFn(imageBuffer);
  const dup = await duplicateCheckFn({
    sha256,
    dhash,
    proofModel,
    dhashThreshold: config.duplicateDhashThreshold,
  });

  if (dup.duplicate) {
    await payoutLogService?.alertDuplicateScreenshot({
      submitterId: discordUserId,
      submitterTag: discordTag,
      existingProof: dup.existing,
      matchType: dup.matchType,
      distance: dup.distance,
      messageUrl,
    });

    return {
      ok: false,
      duplicate: true,
      reasons: [
        `Duplicate/reused image detected (${dup.matchType}, Hamming distance ${dup.distance}). This attempt has been logged.`,
      ],
    };
  }

  // Persist hash immediately to prevent concurrent identical uploads while OCR runs
  let savedProof;
  try {
    savedProof = await proofModel.create({
      sha256,
      dhash,
      discordUserId,
      sessionId: activeSession.sessionId,
      messageId,
      passed: false,
    });
  } catch (err) {
    if (err?.code === 11000) {
      const existing = await proofModel.findOne({ sha256 }).lean();
      if (existing) {
        await payoutLogService?.alertDuplicateScreenshot({
          submitterId: discordUserId,
          submitterTag: discordTag,
          existingProof: existing,
          matchType: 'exact-sha256',
          distance: 0,
          messageUrl,
        });
      }
      return {
        ok: false,
        duplicate: true,
        reasons: ['Duplicate image detected. This attempt has been logged.'],
      };
    }
    throw err;
  }

  const ocrText = await ocrService.extractText(imageBuffer);
  const ocrCheck = verifyOcrRequirements({
    text: ocrText,
    kickUsername: user.kickUsername,
    sessionCode: activeSession.code,
  });

  const telemetry = await telemetryCache.getSessionTelemetry(
    discordUserId,
    activeSession.sessionId
  );

  const minMessages = config.minMessages;
  const minSpreadMs = config.minSpreadMinutes * 60_000;
  const hasMinMessages = telemetry.messageCount >= minMessages;
  const hasMinSpread = telemetry.spreadMs >= minSpreadMs;

  const failedChecks = [];
  if (!ocrCheck.hasKickUsername) {
    failedChecks.push(`Linked Kick username \`${user.kickUsername}\` was not detected in the screenshot`);
  }
  if (!ocrCheck.hasWatchtimeCmd) {
    failedChecks.push('Missing `!watchtime` text in screenshot');
  }
  if (!ocrCheck.hasSessionCode) {
    failedChecks.push(`Missing current session code \`${activeSession.code}\` in chat text`);
  }
  if (!hasMinMessages) {
    failedChecks.push(
      `Insufficient messages: <${minMessages} messages (currently ${telemetry.messageCount}/${minMessages})`
    );
  }
  if (!hasMinSpread) {
    failedChecks.push(
      `Insufficient time spread: <${config.minSpreadMinutes} minutes between first and last message (currently ${telemetry.spreadMinutes}m/${config.minSpreadMinutes}m)`
    );
  }

  if (failedChecks.length > 0) {
    return {
      ok: false,
      reasons: failedChecks,
      ocrCheck,
      telemetry,
    };
  }

  await proofModel.updateOne({ _id: savedProof._id }, { $set: { passed: true } });

  let claim;
  try {
    claim = await claimModel.create({
      sessionId: activeSession.sessionId,
      sessionCode: activeSession.code,
      discordUserId,
      kickUsername: user.kickUsername,
      payoutId: user.payoutId || null,
      messageCount: telemetry.messageCount,
      watchMinutes: telemetry.watchMinutes,
      spreadMinutes: telemetry.spreadMinutes,
      proofMessageId: messageId,
      proofUrl: messageUrl,
      sha256,
    });
  } catch (err) {
    if (err?.code === 11000) {
      return {
        ok: false,
        reasons: ['You have already been verified for the current stream session.'],
      };
    }
    throw err;
  }

  await payoutLogService?.logEligiblePayout({ claim, messageUrl });

  return {
    ok: true,
    claim,
    telemetry,
  };
}

/**
 * Discord message handler for PROOF_CHANNEL_ID attachments.
 */
export function createProofMessageHandler({
  config,
  sessionService,
  telemetryCache,
  ocrService,
  payoutLogService,
  logger = console,
}) {
  return async function handleProofMessage(message) {
    if (message.author.bot || message.channelId !== config.proofChannelId) {
      return false;
    }

    const attachment = findImageAttachment(message.attachments);
    if (!attachment) {
      return false;
    }

    try {
      const imageBuffer = await downloadAttachmentBuffer(attachment.url, config.maxImageBytes);
      const activeSession = sessionService.getActiveSession();

      const result = await processProofSubmission({
        discordUserId: message.author.id,
        discordTag: message.author.tag || message.author.username,
        messageId: message.id,
        messageUrl: message.url,
        imageBuffer,
        activeSession,
        telemetryCache,
        ocrService,
        payoutLogService,
        config,
      });

      if (result.ok) {
        await message.react('✅').catch((err) => {
          logger.error('[ProofHandler] Failed to react with checkmark:', err);
        });
      } else {
        const reasonList = result.reasons.map((r) => `- ${r}`).join('\n');
        await message
          .reply(`Verification failed:\n${reasonList}`)
          .catch((err) => logger.error('[ProofHandler] Failed to reply:', err));
      }
    } catch (err) {
      logger.error('[ProofHandler] Error verifying proof:', err);
      await message
        .reply(`Could not process screenshot: ${err.message || 'Unexpected error'}`)
        .catch(() => {});
    }

    return true;
  };
}
