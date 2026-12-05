import test from 'node:test';
import assert from 'node:assert/strict';
import sharp from 'sharp';
import {
  computeImageHashes,
  hammingDistanceHex,
  findDuplicateProof,
} from '../src/services/imageHash.js';
import { verifyOcrRequirements } from '../src/services/ocrService.js';

async function createGradientPng(width, height, invert = false) {
  const channels = 3;
  const raw = Buffer.alloc(width * height * channels);
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const idx = (y * width + x) * channels;
      const val = invert ? 255 - Math.floor((x / width) * 255) : Math.floor((x / width) * 255);
      raw[idx] = val;
      raw[idx + 1] = Math.floor((y / height) * 200);
      raw[idx + 2] = 120;
    }
  }
  return sharp(raw, { raw: { width, height, channels } }).png().toBuffer();
}

test('computeImageHashes detects exact and re-encoded near-identical images via dHash', async () => {
  const pngA = await createGradientPng(120, 80, false);
  const jpgA = await sharp(pngA).jpeg({ quality: 75 }).toBuffer();
  const pngB = await createGradientPng(120, 80, true);

  const hashPngA = await computeImageHashes(pngA);
  const hashJpgA = await computeImageHashes(jpgA);
  const hashPngB = await computeImageHashes(pngB);

  assert.notEqual(hashPngA.sha256, hashJpgA.sha256);
  const distSameVisual = hammingDistanceHex(hashPngA.dhash, hashJpgA.dhash);
  const distDifferent = hammingDistanceHex(hashPngA.dhash, hashPngB.dhash);

  assert.ok(distSameVisual <= 4, `Expected near-zero dHash distance, got ${distSameVisual}`);
  assert.ok(distDifferent > 10, `Expected large dHash distance, got ${distDifferent}`);

  const mockProofModel = {
    findOne(q) {
      const hit = q.sha256 === hashPngA.sha256 ? { ...hashPngA, discordUserId: 'u1' } : null;
      return {
        select: () => ({ lean: async () => hit }),
      };
    },
    find() {
      return {
        select: () => ({
          lean: async () => [{ ...hashPngA, discordUserId: 'u1', sessionId: 's1' }],
        }),
      };
    },
  };

  const dupRes = await findDuplicateProof({
    sha256: hashJpgA.sha256,
    dhash: hashJpgA.dhash,
    proofModel: mockProofModel,
    dhashThreshold: 6,
  });
  assert.equal(dupRes.duplicate, true);
  assert.equal(dupRes.matchType, 'perceptual-dhash');
});

test('verifyOcrRequirements checks kickUsername, !watchtime, and sessionCode', () => {
  const pass = verifyOcrRequirements({
    text: '14:22 CoolViewer_77: !watchtime KICK777\nKickBot: @CoolViewer_77 watched 1h 20m',
    kickUsername: 'coolviewer_77',
    sessionCode: 'KICK777',
  });
  assert.equal(pass.passed, true);

  const missingCode = verifyOcrRequirements({
    text: 'CoolViewer_77: !watchtime',
    kickUsername: 'coolviewer_77',
    sessionCode: 'KICK777',
  });
  assert.equal(missingCode.passed, false);
  assert.equal(missingCode.hasKickUsername, true);
  assert.equal(missingCode.hasWatchtimeCmd, true);
  assert.equal(missingCode.hasSessionCode, false);
});
