import asyncio
import hashlib
import io
import re
from typing import Any, Dict, Tuple

from PIL import Image, ImageOps, ImageStat
import pytesseract


def compute_image_hashes(image_bytes: bytes) -> Tuple[str, str]:
    """Compute exact SHA-256 hex and 64-bit perceptual difference hash (dHash)."""
    sha256 = hashlib.sha256(image_bytes).hexdigest()

    with Image.open(io.BytesIO(image_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("L").resize((9, 8), Image.Resampling.BILINEAR)
        get_pixels = getattr(img, "get_flattened_data", img.getdata)
        pixels = list(get_pixels())

    bits = 0
    for row in range(8):
        row_offset = row * 9
        for col in range(8):
            left = pixels[row_offset + col]
            right = pixels[row_offset + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)

    dhash = f"{bits:016x}"
    return sha256, dhash


def hamming_distance_hex(hex_a: str, hex_b: str) -> int:
    if not hex_a or not hex_b or len(hex_a) != 16 or len(hex_b) != 16:
        return 64
    xor = int(hex_a, 16) ^ int(hex_b, 16)
    return xor.bit_count()


async def find_duplicate_proof(
    sha256: str,
    dhash: str,
    proofs_collection: Any,
    dhash_threshold: int = 6,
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
    min_dist = 65
    cursor = proofs_collection.find(
        {},
        {"sha256": 1, "dhash": 1, "discordUserId": 1, "sessionId": 1, "messageId": 1, "createdAt": 1},
    )
    async for row in cursor:
        dist = hamming_distance_hex(dhash, row.get("dhash", ""))
        if dist <= dhash_threshold and dist < min_dist:
            min_dist = dist
            closest = row
            if dist == 0:
                break

    if closest:
        return {
            "duplicate": True,
            "match_type": "perceptual-dhash",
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


def verify_ocr_requirements(text: str, kick_username: str, session_code: str) -> Dict[str, Any]:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    lower_text = normalized.lower()
    lower_kick = (kick_username or "").strip().lower()
    lower_code = (session_code or "").strip().lower()

    has_kick = bool(lower_kick) and (lower_kick in lower_text)
    has_watchtime = bool(re.search(r"!\s*watchtime", normalized, flags=re.IGNORECASE))
    has_code = bool(lower_code) and (lower_code in lower_text)

    return {
        "passed": has_kick and has_watchtime and has_code,
        "has_kick_username": has_kick,
        "has_watchtime_cmd": has_watchtime,
        "has_session_code": has_code,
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
