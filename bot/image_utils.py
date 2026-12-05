import asyncio
import hashlib
import io
import re
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageOps, ImageStat
import pytesseract


def compute_image_hashes(image_bytes: bytes) -> Tuple[str, str, str]:
    """
    Compute exact SHA-256 hex, 64-bit difference hash (dHash), and 64-bit average hash (aHash).
    """
    sha256 = hashlib.sha256(image_bytes).hexdigest()

    with Image.open(io.BytesIO(image_bytes)) as img:
        gray = ImageOps.exif_transpose(img).convert("L")

        # dHash: 9x8 horizontal neighbor comparison
        d_img = gray.resize((9, 8), Image.Resampling.BILINEAR)
        get_d = getattr(d_img, "get_flattened_data", d_img.getdata)
        d_pixels = list(get_d())

        d_bits = 0
        for row in range(8):
            row_offset = row * 9
            for col in range(8):
                left = d_pixels[row_offset + col]
                right = d_pixels[row_offset + col + 1]
                d_bits = (d_bits << 1) | (1 if left > right else 0)
        dhash = f"{d_bits:016x}"

        # aHash: 8x8 mean comparison
        a_img = gray.resize((8, 8), Image.Resampling.BILINEAR)
        get_a = getattr(a_img, "get_flattened_data", a_img.getdata)
        a_pixels = list(get_a())
        avg = sum(a_pixels) / len(a_pixels)

        a_bits = 0
        for px in a_pixels:
            a_bits = (a_bits << 1) | (1 if px >= avg else 0)
        ahash = f"{a_bits:016x}"

    return sha256, dhash, ahash


def hamming_distance_hex(hex_a: str, hex_b: str) -> int:
    if not hex_a or not hex_b or len(hex_a) != 16 or len(hex_b) != 16:
        return 64
    xor = int(hex_a, 16) ^ int(hex_b, 16)
    return xor.bit_count()


async def find_duplicate_proof(
    sha256: str,
    dhash: str,
    ahash: str,
    proofs_collection: Any,
    threshold: int = 6,
) -> Dict[str, Any]:
    exact = await proofs_collection.find_one({"sha256": sha256})
    if exact:
        return {
            "duplicate": True,
            "match_type": "exact-sha256",
            "distance": 0,
            "existing": exact,
        }

    closest = None
    best_type = None
    min_dist = 65
    cursor = proofs_collection.find(
        {},
        {
            "sha256": 1,
            "dhash": 1,
            "ahash": 1,
            "discordUserId": 1,
            "sessionId": 1,
            "channelId": 1,
            "messageId": 1,
            "createdAt": 1,
        },
    )
    async for row in cursor:
        d_dist = hamming_distance_hex(dhash, row.get("dhash", ""))
        a_dist = hamming_distance_hex(ahash, row.get("ahash", ""))
        dist = min(d_dist, a_dist)
        if dist <= threshold and dist < min_dist:
            min_dist = dist
            closest = row
            best_type = "perceptual-dhash" if d_dist <= a_dist else "perceptual-ahash"
            if dist == 0:
                break

    if closest:
        return {
            "duplicate": True,
            "match_type": best_type or "perceptual-hash",
            "distance": min_dist,
            "existing": closest,
        }

    return {"duplicate": False}


def preprocess_for_ocr(image_bytes: bytes) -> Image.Image:
    """Invert dark-mode Kick chat screenshots, normalize contrast, and upscale small images."""
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img).convert("L")

    mean_luma = ImageStat.Stat(img).mean[0]
    if mean_luma < 128:
        img = ImageOps.invert(img)

    img = ImageOps.autocontrast(img)

    if img.width < 1200:
        new_w = min(img.width * 2, 2400)
        new_h = max(1, int(img.height * (new_w / img.width)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    return img


def verify_ocr_requirements(
    text: str, kick_username: str, session_code: Optional[str] = None
) -> Dict[str, Any]:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    lower_text = normalized.lower()
    lower_kick = (kick_username or "").strip().lower()
    lower_code = (session_code or "").strip().lower()

    has_kick = bool(lower_kick) and (lower_kick in lower_text)
    has_watchtime = bool(re.search(r"!\s*watchtime", normalized, flags=re.IGNORECASE))
    code_required = bool(lower_code)
    has_code = True if not code_required else (lower_code in lower_text)

    return {
        "passed": has_kick and has_watchtime and has_code,
        "has_kick_username": has_kick,
        "has_watchtime_cmd": has_watchtime,
        "has_session_code": has_code,
        "code_required": code_required,
        "normalized_text": normalized,
    }


class OcrService:
    """Bounded-concurrency pytesseract runner to keep Render free-tier memory low."""

    def __init__(self, concurrency: int = 1):
        self._semaphore = asyncio.Semaphore(max(1, concurrency))

    def _run_sync(self, image_bytes: bytes) -> str:
        processed = preprocess_for_ocr(image_bytes)
        return pytesseract.image_to_string(processed, lang="eng") or ""

    async def extract_text(self, image_bytes: bytes) -> str:
        async with self._semaphore:
            return await asyncio.to_thread(self._run_sync, image_bytes)
