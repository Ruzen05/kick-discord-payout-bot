import { PermissionFlagsBits, AttachmentBuilder } from 'discord.js';
import { User, PayoutClaim } from '../db/models.js';
import { linkKickUsername, linkPayoutId } from '../services/antiAltService.js';

function isModerator(message, modRoleId) {
  if (!message.member) return false;
  if (
    message.member.permissions.has(PermissionFlagsBits.Administrator) ||
    message.member.permissions.has(PermissionFlagsBits.ManageGuild) ||
    message.member.permissions.has(PermissionFlagsBits.ModerateMembers)
  ) {
    return true;
  }
  if (modRoleId && message.member.roles.cache.has(modRoleId)) {
    return true;
  }
  return false;
}

function extractUserId(arg) {
  if (!arg) return null;
  const match = String(arg).trim().match(/^(?:<@!?)?(\d{15,22})>?$/);
  return match ? match[1] : null;
}

function maskPayoutId(payoutId) {
  if (!payoutId) return 'Not set (`!setpayout <id>`)';
  if (payoutId.length <= 6) return '***';
  return `${payoutId.slice(0, 3)}***${payoutId.slice(-3)}`;
}

export function createCommandAndChatHandler({
  config,
  telemetryCache,
  sessionService,
  payoutLogService,
  logger = console,
}) {
  const prefix = config.commandPrefix;

  function isTrackedChannel(message) {
    if (!message.guildId) return false;
    if (
      message.channelId === config.proofChannelId ||
      message.channelId === config.payoutLogChannelId
    ) {
      return false;
    }
    if (config.trackedChannelIds.size > 0) {
      return config.trackedChannelIds.has(message.channelId);
    }
    return true;
  }

  return async function handleMessage(message) {
    if (message.author.bot || !message.guildId) return;
    if (message.channelId === config.proofChannelId) return;

    const content = (message.content || '').trim();
    const activeSession = sessionService.getActiveSession();

    // Handle prefix commands
    if (content.startsWith(prefix)) {
      const parts = content.slice(prefix.length).trim().split(/\s+/);
      const command = (parts.shift() || '').toLowerCase();

      try {
        switch (command) {
          case 'linkkick':
          case 'link':
          case 'kick': {
            const rawKick = parts[0];
            if (!rawKick) {
              await message.reply(`Usage: \`${prefix}linkkick <kick_username>\``);
              return;
            }
            const res = await linkKickUsername({
              discordUserId: message.author.id,
              discordTag: message.author.tag || message.author.username,
              rawKickUsername: rawKick,
              telemetryCache,
              alertFn: (payload) => payoutLogService.alertAntiAltConflict(payload),
            });
            if (res.ok) {
              await message.reply(
                res.alreadyLinked
                  ? `Your Discord is already linked to Kick user \`${res.kickUsername}\`.`
                  : `Linked your Discord to Kick user \`${res.kickUsername}\` (1-to-1 lock active).`
              );
            } else {
              await message.reply(res.message);
            }
            return;
          }

          case 'setpayout':
          case 'payout':
          case 'upi':
          case 'linkpayout': {
            const rawPayout = parts[0];
            if (!rawPayout) {
              await message.reply(`Usage: \`${prefix}setpayout <upi_or_payout_id>\``);
              return;
            }
            const res = await linkPayoutId({
              discordUserId: message.author.id,
              discordTag: message.author.tag || message.author.username,
              rawPayoutId: rawPayout,
              telemetryCache,
              alertFn: (payload) => payoutLogService.alertAntiAltConflict(payload),
            });
            if (res.ok) {
              await message.reply(
                res.alreadyLinked
                  ? `Your payout ID is already locked to \`${maskPayoutId(res.payoutId)}\`.`
                  : `Locked your payout ID (\`${maskPayoutId(res.payoutId)}\`).`
              );
            } else {
              await message.reply(res.message);
            }
            return;
          }

          case 'watchtime':
          case 'stats':
          case 'profile':
          case 'me': {
            const userDoc = await User.findOne({ discordUserId: message.author.id }).lean();
            const telemetry = await telemetryCache.getSessionTelemetry(
              message.author.id,
              activeSession?.sessionId || null
            );

            const statusLine = userDoc?.ineligible
              ? `Ineligible (${userDoc.ineligibleReason || 'Flagged'})`
              : 'Eligible';

            const lines = [
              `**Kick Account:** ${userDoc?.kickUsername ? `\`${userDoc.kickUsername}\`` : `Not linked (\`${prefix}linkkick <name>\`)`}`,
              `**Payout ID:** ${maskPayoutId(userDoc?.payoutId)}`,
              `**Status:** ${statusLine}`,
            ];

            if (activeSession) {
              lines.push(
                `**Active Session:** \`${activeSession.sessionId}\``,
                `**Messages:** ${telemetry.messageCount} / ${config.minMessages}`,
                `**Watch Time:** ${telemetry.watchMinutes}m`,
                `**Time Spread:** ${telemetry.spreadMinutes}m / ${config.minSpreadMinutes}m`
              );
            } else {
              lines.push('**Active Session:** None (waiting for mod `!sessioncode`)');
            }

            await message.reply(lines.join('\n'));
            return;
          }

          case 'sessioncode': {
            if (!isModerator(message, config.modRoleId)) {
              await message.reply('Only moderators can set the stream session code.');
              return;
            }
            const code = parts[0];
            if (!code) {
              await message.reply(`Usage: \`${prefix}sessioncode <code>\``);
              return;
            }
            const session = await sessionService.startNewSession({
              code,
              startedBy: message.author.id,
            });
            await message.reply(
              `Active stream session started!\n**Session ID:** \`${session.sessionId}\`\n**Code:** \`${session.code}\`\n**Started:** <t:${Math.floor(new Date(session.startedAt).getTime() / 1000)}:F>`
            );
            return;
          }

          case 'payouts':
          case 'exportpayouts': {
            if (!isModerator(message, config.modRoleId)) {
              await message.reply('Only moderators can view/export payouts.');
              return;
            }
            const targetSessionId = parts[0] || activeSession?.sessionId;
            if (!targetSessionId) {
              await message.reply('No active session and no session ID provided.');
              return;
            }

            const claims = await PayoutClaim.find({ sessionId: targetSessionId })
              .sort({ verifiedAt: 1 })
              .lean();

            if (claims.length === 0) {
              await message.reply(`No verified payout claims found for session \`${targetSessionId}\`.`);
              return;
            }

            const csvHeader =
              'discordUserId,kickUsername,payoutId,messageCount,watchMinutes,spreadMinutes,paid,verifiedAt\n';
            const csvRows = claims
              .map((c) =>
                [
                  c.discordUserId,
                  c.kickUsername,
                  c.payoutId || '',
                  c.messageCount,
                  c.watchMinutes,
                  c.spreadMinutes,
                  c.paid,
                  new Date(c.verifiedAt).toISOString(),
                ].join(',')
              )
              .join('\n');

            const attachment = new AttachmentBuilder(Buffer.from(csvHeader + csvRows, 'utf8'), {
              name: `payouts-${targetSessionId}.csv`,
            });

            await message.reply({
              content: `Verified claims for \`${targetSessionId}\`: **${claims.length}**`,
              files: [attachment],
            });
            return;
          }

          case 'markpaid': {
            if (!isModerator(message, config.modRoleId)) {
              await message.reply('Only moderators can mark payouts as paid.');
              return;
            }
            const targetId = extractUserId(parts[0]);
            if (!targetId || !activeSession) {
              await message.reply(
                `Usage: \`${prefix}markpaid <@user|discordId>\` (requires an active session)`
              );
              return;
            }
            const updated = await PayoutClaim.findOneAndUpdate(
              { sessionId: activeSession.sessionId, discordUserId: targetId },
              { $set: { paid: true } },
              { new: true }
            );
            if (!updated) {
              await message.reply(`No verified claim found for <@${targetId}> in this session.`);
              return;
            }
            await message.reply(`Marked <@${targetId}> (\`${updated.payoutId || 'N/A'}\`) as paid.`);
            return;
          }

          case 'unflag': {
            if (!isModerator(message, config.modRoleId)) {
              await message.reply('Only moderators can unflag accounts.');
              return;
            }
            const targetId = extractUserId(parts[0]);
            if (!targetId) {
              await message.reply(`Usage: \`${prefix}unflag <@user|discordId>\``);
              return;
            }
            const updated = await User.findOneAndUpdate(
              { discordUserId: targetId },
              { $set: { ineligible: false, ineligibleReason: null, flaggedAt: null } },
              { new: true }
            );
            telemetryCache.syncIdentity(targetId, {
              ineligible: false,
              ineligibleReason: null,
            });
            await message.reply(
              updated
                ? `Cleared ineligible flag for <@${targetId}>.`
                : `No record found for \`${targetId}\`.`
            );
            return;
          }

          case 'unlink': {
            if (!isModerator(message, config.modRoleId)) {
              await message.reply('Only moderators can unlink accounts.');
              return;
            }
            const targetId = extractUserId(parts[0]);
            const mode = (parts[1] || 'all').toLowerCase();
            if (!targetId || !['kick', 'payout', 'all'].includes(mode)) {
              await message.reply(`Usage: \`${prefix}unlink <@user|discordId> [kick|payout|all]\``);
              return;
            }

            const unsetFields = {};
            const setFields = {};
            if (mode === 'kick' || mode === 'all') {
              setFields.kickUsername = null;
              unsetFields.kickUsernameLower = 1;
            }
            if (mode === 'payout' || mode === 'all') {
              setFields.payoutId = null;
              unsetFields.payoutIdLower = 1;
            }

            await User.updateOne(
              { discordUserId: targetId },
              { $set: setFields, $unset: unsetFields }
            );
            telemetryCache.syncIdentity(targetId, setFields);
            await message.reply(`Unlinked \`${mode}\` bindings for <@${targetId}>.`);
            return;
          }

          case 'help': {
            await message.reply(
              [
                `**User Commands:**`,
                `- \`${prefix}linkkick <username>\` — Link your Kick username (1-to-1 lock)`,
                `- \`${prefix}setpayout <payout_id>\` — Set your UPI / payout handle (1-to-1 lock)`,
                `- \`${prefix}watchtime\` — View your linked details & current session stats`,
                `**Proof Verification:** Post your Kick \`!watchtime\` screenshot (showing username, \`!watchtime\`, and active session code) in <#${config.proofChannelId}> after reaching ${config.minMessages}+ messages over ${config.minSpreadMinutes}+ minutes.`,
                `**Mod Commands:** \`${prefix}sessioncode <code>\`, \`${prefix}payouts\`, \`${prefix}markpaid <@user>\`, \`${prefix}unflag <@user>\`, \`${prefix}unlink <@user> [kick|payout|all]\``,
              ].join('\n')
            );
            return;
          }

          default:
            break;
        }
      } catch (err) {
        logger.error(`[CommandHandler] Error in ${prefix}${command}:`, err);
        await message.reply(`Command failed: ${err.message || 'Internal error'}`).catch(() => {});
        return;
      }
    }

    // Track non-command chat activity in tracked channels for the active session
    if (activeSession && isTrackedChannel(message)) {
      await telemetryCache.recordMessage({
        discordUserId: message.author.id,
        discordTag: message.author.tag || message.author.username,
        activeSessionId: activeSession.sessionId,
        timestampMs: message.createdTimestamp || Date.now(),
      });
    }
  };
}
