import { EmbedBuilder } from 'discord.js';

export class PayoutLogService {
  constructor({ client, payoutLogChannelId, logger = console }) {
    this.client = client;
    this.payoutLogChannelId = payoutLogChannelId;
    this.logger = logger;
    this.cachedChannel = null;
  }

  async #getChannel() {
    if (this.cachedChannel) return this.cachedChannel;
    if (!this.payoutLogChannelId) return null;

    const channel = await this.client.channels.fetch(this.payoutLogChannelId).catch((err) => {
      this.logger.error('[PayoutLogService] Failed to fetch PAYOUT_LOG_CHANNEL_ID:', err);
      return null;
    });

    if (channel && channel.isTextBased()) {
      this.cachedChannel = channel;
      return channel;
    }
    return null;
  }

  async alertAntiAltConflict({ offenderId, ownerId, fieldLabel, valueDisplay, reason }) {
    const channel = await this.#getChannel();
    if (!channel) return;

    const embed = new EmbedBuilder()
      .setColor(0xe74c3c)
      .setTitle('Anti-Alt Violation Flagged')
      .setDescription(
        `Duplicate **${fieldLabel}** submission blocked. Both Discord accounts have been marked **ineligible**.`
      )
      .addFields(
        { name: 'Attempted By', value: `<@${offenderId}> (\`${offenderId}\`)`, inline: true },
        { name: 'Existing Owner', value: `<@${ownerId}> (\`${ownerId}\`)`, inline: true },
        { name: 'Conflicting Value', value: `\`${valueDisplay}\``, inline: false },
        { name: 'Details', value: reason || '1-to-1-to-1 lock violation', inline: false }
      )
      .setTimestamp();

    await channel.send({ embeds: [embed] }).catch((err) => {
      this.logger.error('[PayoutLogService] Failed to send anti-alt alert:', err);
    });
  }

  async alertDuplicateScreenshot({
    submitterId,
    submitterTag,
    existingProof,
    matchType,
    distance,
    messageUrl,
  }) {
    const channel = await this.#getChannel();
    if (!channel) return;

    const embed = new EmbedBuilder()
      .setColor(0xe67e22)
      .setTitle('Duplicate / Reused Screenshot Rejected')
      .addFields(
        {
          name: 'Submitted By',
          value: `<@${submitterId}> (\`${submitterId}\` ${submitterTag || ''})`.trim(),
          inline: true,
        },
        {
          name: 'Original Submitter',
          value: `<@${existingProof.discordUserId}> (\`${existingProof.discordUserId}\`)`,
          inline: true,
        },
        { name: 'Match Type', value: `${matchType} (distance: ${distance})`, inline: true },
        { name: 'Original Session', value: `\`${existingProof.sessionId}\``, inline: true },
        {
          name: 'Original Submitted At',
          value: existingProof.createdAt
            ? `<t:${Math.floor(new Date(existingProof.createdAt).getTime() / 1000)}:F>`
            : 'Unknown',
          inline: true,
        },
        { name: 'Rejected Message', value: messageUrl || 'N/A', inline: false }
      )
      .setTimestamp();

    await channel.send({ embeds: [embed] }).catch((err) => {
      this.logger.error('[PayoutLogService] Failed to send duplicate screenshot alert:', err);
    });
  }

  async logEligiblePayout({ claim, messageUrl }) {
    const channel = await this.#getChannel();
    if (!channel) return;

    const embed = new EmbedBuilder()
      .setColor(0x2ecc71)
      .setTitle('Eligible Payout Verified')
      .addFields(
        { name: 'Discord User', value: `<@${claim.discordUserId}> (\`${claim.discordUserId}\`)`, inline: true },
        { name: 'Kick Username', value: `\`${claim.kickUsername}\``, inline: true },
        { name: 'Payout ID', value: `\`${claim.payoutId || 'NOT_SET (!setpayout)'}\``, inline: true },
        { name: 'Messages', value: `${claim.messageCount}`, inline: true },
        { name: 'Watch Minutes', value: `${claim.watchMinutes}m`, inline: true },
        { name: 'Time Spread', value: `${claim.spreadMinutes}m`, inline: true },
        { name: 'Session', value: `\`${claim.sessionId}\` (code: \`${claim.sessionCode}\`)`, inline: false },
        { name: 'Proof Link', value: messageUrl || claim.proofUrl || 'N/A', inline: false }
      )
      .setTimestamp();

    await channel.send({ embeds: [embed] }).catch((err) => {
      this.logger.error('[PayoutLogService] Failed to log eligible payout:', err);
    });
  }
}
