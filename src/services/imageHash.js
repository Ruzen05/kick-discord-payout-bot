import crypto from 'node:crypto';
import sharp from 'sharp';

/**
 * Compute exact SHA-256 hash and a 64-bit perceptual difference hash (dHash).
 * dHash resizes to 9x8 grayscale and compares horizontal neighbor luminance.
 */
export async function computeImageHashes(buffer) {
  const sha256 = crypto.createHash('sha256').update(buffer).digest('hex');

  const { data } = await sharp(buffer)
    .rotate()
    .grayscale()
    .resize(9, 8, { fit: 'fill' })
    .raw()
    .toBuffer({ resolveWithObject: true });

  let bits = 0n;
  for (let row = 0; row < 8; row += 1) {
    const rowOffset = row * 9;
    for (let col = 0; col < 8; col += 1) {
      const left = data[rowOffset + col];
      const right = data[rowOffset + col + 1];
      bits = (bits << 1n) | (left > right ? 1n : 0n);
    }
  }

  const dhash = bits.toString(16).padStart(16, '0');
  return { sha256, dhash };
}

/**
 * Compute Hamming distance between two 64-bit hex dHashes (0..64).
 */
export function hammingDistanceHex(hexA, hexB) {
  if (!hexA || !hexB || hexA.length !== 16 || hexB.length !== 16) {
    return 64;
  }
  let xor = BigInt(`0x${hexA}`) ^ BigInt(`0x${hexB}`);
  let distance = 0;
  while (xor > 0n) {
    xor &= xor - 1n;
    distance += 1;
  }
  return distance;
}

/**
 * Check if an image matches or is perceptually near-identical to any prior proof.
 */
export async function findDuplicateProof({
  sha256,
  dhash,
  proofModel,
  dhashThreshold = 6,
}) {
  const exactMatch = await proofModel
    .findOne({ sha256 })
    .select('sha256 dhash discordUserId sessionId messageId createdAt')
    .lean();

  if (exactMatch) {
    return {
      duplicate: true,
      matchType: 'exact-sha256',
      distance: 0,
      existing: exactMatch,
    };
  }

  const allProofs = await proofModel
    .find({})
    .select('sha256 dhash discordUserId sessionId messageId createdAt')
    .lean();

  let closest = null;
  let minDistance = Infinity;

  for (const row of allProofs) {
    const distance = hammingDistanceHex(dhash, row.dhash);
    if (distance <= dhashThreshold && distance < minDistance) {
      minDistance = distance;
      closest = row;
      if (distance === 0) break;
    }
  }

  if (closest) {
    return {
      duplicate: true,
      matchType: 'perceptual-dhash',
      distance: minDistance,
      existing: closest,
    };
  }

  return { duplicate: false };
}
