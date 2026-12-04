"""Sarvam AI chat-completions provider for slide narration."""

import logging

from sarvamai import SarvamAI

from config import SARVAM_API_KEY, SARVAM_TEXT_MODEL
from multimedia.providers.base import TextProvider

LOGGER = logging.getLogger(__name__)

DEFAULT_SARVAM_TEXT_MODEL = "sarvam-105b-conversations"


class SarvamTextProvider(TextProvider):
    """Generates spoken slide narration scripts via Sarvam chat completions."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self._api_key = api_key
        self._model = model

    @property
    def api_key(self) -> str:
        raw = SARVAM_API_KEY if self._api_key is None else self._api_key
        return (raw or "").strip()

    @property
    def model(self) -> str:
        raw = SARVAM_TEXT_MODEL if self._model is None else self._model
        return (raw or "").strip() or DEFAULT_SARVAM_TEXT_MODEL

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def generate(self, prompt: str, correlation_id: str = "-") -> str:
        if not self.available:
            raise RuntimeError("SARVAM_API_KEY is not configured")

        client = SarvamAI(api_subscription_key=self.api_key)
        kwargs: dict = {
            "messages": [{"role": "user", "content": prompt}],
            "model": self.model,
            "temperature": 0.4,
            "max_tokens": 768,
        }
        if self.model == "sarvam-105b":
            kwargs["reasoning_effort"] = "low"

        response = client.chat.completions(**kwargs)
        choices = getattr(response, "choices", None) or []
        message = getattr(choices[0], "message", None) if choices else None
        text = (getattr(message, "content", None) or "").strip()
        if not text:
            raise RuntimeError("Sarvam returned empty narration text")
        LOGGER.info("[%s] Sarvam narration generated via %s", correlation_id, self.model)
        return text
