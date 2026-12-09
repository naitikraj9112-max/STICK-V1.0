"""Pollinations.ai image-generation provider with multi-key rotation and failover."""

import logging
from pathlib import Path
from threading import Lock
from urllib.parse import quote

import requests

from config import MEDIA_TIMEOUT_SECONDS, POLLINATIONS_API_KEY
from multimedia.providers.base import ImageProvider

LOGGER = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {
    "image/png": (".png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n")),
    "image/jpeg": (".jpg", lambda data: data.startswith(b"\xff\xd8\xff")),
    "image/webp": (".webp", lambda data: len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"),
}

POLLINATIONS_BASE = "https://gen.pollinations.ai"
_ROTATION_LOCK = Lock()
_KEY_CURSOR = 0


def parse_pollinations_api_keys(raw_value: str | None) -> list[str]:
    """Parse one or more comma/newline-separated Pollinations API keys safely."""
    keys: list[str] = []
    seen: set[str] = set()
    for part in str(raw_value or "").replace("\n", ",").split(","):
        cleaned = part.strip().strip('"').strip("'").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            keys.append(cleaned)
    return keys


def _next_key_order(total: int) -> list[int]:
    global _KEY_CURSOR
    if total <= 1:
        return [0]
    with _ROTATION_LOCK:
        start = _KEY_CURSOR % total
        _KEY_CURSOR = (start + 1) % total
    return [(start + offset) % total for offset in range(total)]


def _detect_image_format(data: bytes, content_type: str) -> tuple[str, str]:
    mime_type = (content_type or "").split(";", 1)[0].strip().lower()
    for mime, (ext, sig_check) in IMAGE_EXTENSIONS.items():
        if sig_check(data):
            return ext, mime
    if mime_type.startswith("image/"):
        ext = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/webp": ".webp",
        }.get(mime_type, ".png")
        return ext, mime_type
    raise RuntimeError(f"Pollinations returned non-image content type: {mime_type or 'missing'}")


class PollinationsImageProvider(ImageProvider):
    def __init__(self, api_keys: list[str] | None = None):
        self._explicit_keys = parse_pollinations_api_keys(",".join(api_keys)) if api_keys is not None else None

    @property
    def api_keys(self) -> list[str]:
        if self._explicit_keys is not None:
            return list(self._explicit_keys)
        return parse_pollinations_api_keys(POLLINATIONS_API_KEY)

    @property
    def available(self) -> bool:
        return bool(self.api_keys)

    def generate(self, prompt: str, output_path: Path, correlation_id: str = "-") -> dict:
        keys = self.api_keys
        if not keys:
            raise RuntimeError("POLLINATIONS_API_KEY is not configured")

        encoded_prompt = quote(prompt, safe="")
        url = f"{POLLINATIONS_BASE}/image/{encoded_prompt}"
        params = {
            "width": 1024,
            "height": 1024,
            "nologo": "true",
            "enhance": "true",
        }

        last_error: Exception | None = None
        for idx in _next_key_order(len(keys)):
            api_key = keys[idx]
            try:
                response = requests.get(
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=MEDIA_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                data = response.content
                detected_ext, mime_type = _detect_image_format(data, response.headers.get("Content-Type", ""))

                target = output_path.with_suffix(detected_ext)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                LOGGER.info(
                    "[%s] pollinations image saved key_slot=%s/%s scene_path=%s bytes=%s mime=%s",
                    correlation_id,
                    idx + 1,
                    len(keys),
                    target.name,
                    len(data),
                    mime_type,
                )
                return {"path": str(target), "mime_type": mime_type, "bytes": len(data)}
            except Exception as exc:
                last_error = exc
                LOGGER.warning(
                    "[%s] pollinations image failed key_slot=%s/%s: %s",
                    correlation_id,
                    idx + 1,
                    len(keys),
                    exc,
                )

        assert last_error is not None
        raise last_error
