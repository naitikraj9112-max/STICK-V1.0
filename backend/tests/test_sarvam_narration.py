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


def test_sarvam_realtime_bridge_forwards_quota_error_and_close_reason():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    from communication.sarvam_realtime import SarvamRealtimeBridge

    class FakeSarvamStream:
        def __init__(self, events, exc=None):
            self._events = list(events)
            self._exc = exc

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._events:
                return self._events.pop(0)
            if self._exc:
                raise self._exc
            raise StopAsyncIteration

        async def send_realtime_audio_input(self, _chunk):
            return None

        async def send_realtime_end(self):
            return None

    class FakeBrowserSocket:
        def __init__(self):
            self.sent = []
            self.closed = []

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(5)
            raise StopAsyncIteration

        async def send(self, payload):
            self.sent.append(json.loads(payload))

        async def close(self, code=1000, reason=""):
            self.closed.append((code, reason))

    quota_exc = ConnectionClosedError(Close(1003, "Credits exhausted."), None)
    fake_stream = FakeSarvamStream(
        [
            SimpleNamespace(
                event="error",
                code="quota_exceeded",
                is_fatal=True,
                message="Credits exhausted. Visit the API Dashboard to review and manage your subscription.",
            )
        ],
        exc=quota_exc,
    )
    fake_client = SimpleNamespace(
        speech_to_text_realtime_streaming=SimpleNamespace(connect=MagicMock(return_value=fake_stream))
    )
    browser = FakeBrowserSocket()
    bridge = SarvamRealtimeBridge()

    with patch("communication.sarvam_realtime.SARVAM_API_KEY", "sk_test"), \
         patch("communication.sarvam_realtime.AsyncSarvamAI", return_value=fake_client):
        asyncio.run(bridge._handle_client(browser))

    assert browser.sent
    assert browser.sent[0]["event"] == "error"
    assert browser.sent[0]["code"] == "quota_exceeded"
    assert browser.sent[0]["fatal"] is True
    assert "Credits exhausted" in browser.sent[0]["message"]
    assert browser.closed and browser.closed[0][0] == 1008
    assert "Credits exhausted" in browser.closed[0][1]

    # Also verify upstream close without a prior error event still forwards reason.
    browser2 = FakeBrowserSocket()
    fake_stream2 = FakeSarvamStream([], exc=ConnectionClosedError(Close(1003, "Credits exhausted."), None))
    fake_client2 = SimpleNamespace(
        speech_to_text_realtime_streaming=SimpleNamespace(connect=MagicMock(return_value=fake_stream2))
    )
    with patch("communication.sarvam_realtime.SARVAM_API_KEY", "sk_test"), \
         patch("communication.sarvam_realtime.AsyncSarvamAI", return_value=fake_client2):
        asyncio.run(bridge._handle_client(browser2))

    assert browser2.sent
    assert browser2.sent[0]["event"] == "error"
    assert browser2.sent[0]["fatal"] is True
    assert "Credits exhausted" in browser2.sent[0]["message"]
    assert browser2.closed and browser2.closed[0][0] == 1008
