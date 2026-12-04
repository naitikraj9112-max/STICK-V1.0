"""Tests for Sarvam narration generation and multimedia/health integration."""

import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from communication.server import start_communication_server
from multimedia.manager import MultimediaManager
from multimedia.providers.sarvam_text import SarvamTextProvider
from multimedia.providers.sarvam_tts import SarvamTTSProvider
from session_manager import SessionManager


def test_sarvam_text_provider_generates_narration():
    provider = SarvamTextProvider(api_key="sk_sarvam_test", model="sarvam-105b-conversations")
    assert provider.available is True

    fake_client = MagicMock()
    fake_client.chat.completions.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Revenue rose 18 percent this quarter."))]
    )

    with patch("multimedia.providers.sarvam_text.SarvamAI", return_value=fake_client):
        result = provider.generate("Narrate Q3 slide", correlation_id="sarvam-corr")

    assert result == "Revenue rose 18 percent this quarter."
    call_kwargs = fake_client.chat.completions.call_args.kwargs
    assert call_kwargs["model"] == "sarvam-105b-conversations"
    assert "reasoning_effort" not in call_kwargs


def test_sarvam_text_provider_sets_low_reasoning_for_105b_and_rejects_empty():
    provider = SarvamTextProvider(api_key="sk_sarvam_test", model="sarvam-105b")
    fake_client = MagicMock()
    fake_client.chat.completions.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=""))]
    )

    with patch("multimedia.providers.sarvam_text.SarvamAI", return_value=fake_client):
        with pytest.raises(RuntimeError, match="empty narration"):
            provider.generate("Narrate Q3 slide")

    assert fake_client.chat.completions.call_args.kwargs["reasoning_effort"] == "low"


def test_multimedia_manager_selects_sarvam_for_narration_and_tts():
    with TemporaryDirectory() as tmpdir, \
         patch("multimedia.manager.SARVAM_API_KEY", "sk_sarvam_test"), \
         patch("multimedia.providers.tts_factory.SARVAM_API_KEY", "sk_sarvam_test"), \
         patch("multimedia.providers.sarvam_tts.SARVAM_API_KEY", "sk_sarvam_test"), \
         patch("multimedia.providers.sarvam_text.SARVAM_API_KEY", "sk_sarvam_test"):
        manager = MultimediaManager("sarvam-narration", artifact_dir=Path(tmpdir))
        assert isinstance(manager.narration_agent.provider, SarvamTextProvider)
        assert isinstance(manager.tts_agent.provider, SarvamTTSProvider)
        assert manager.status()["sarvam_configured"] is True
        assert manager.status()["video_provider"] != "openrouter"


def test_health_reports_sarvam_and_huggingface_without_openrouter():
    manager = SessionManager()
    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", "sk-sarvam"), \
         patch("communication.server.HF_TOKEN", ""), \
         patch("communication.server.HF_VIDEO_SPACE", ""), \
         patch("communication.server.VIDEO_ENABLED", False), \
         patch("communication.server.resolve_ffmpeg_executable", return_value=None), \
         patch("communication.server.shutil.which", return_value=None), \
         patch("auth.DATABASE_URL", ""), \
         patch("session_manager.DATABASE_URL", ""), \
         patch.object(manager, "sample_memory_health", return_value="not_configured"):
        server = start_communication_server(manager, host="127.0.0.1", port=18016, block=False)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = HTTPConnection("127.0.0.1", 18016, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["multimedia"]["sarvam_configured"] is True
            assert body["multimedia"]["video_provider"] == "huggingface"
            assert "openrouter_configured" not in body["multimedia"]
        finally:
            server.shutdown()
            server.server_close()
