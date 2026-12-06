"""Tests for Hugging Face ZeroGPU video generation without OpenRouter."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from multimedia.manager import MultimediaManager
from multimedia.models import VideoGenerationResult
from multimedia.providers.huggingface_video import HuggingFaceVideoProvider


def test_huggingface_video_provider_renders_local_gradio_output():
    provider = HuggingFaceVideoProvider(hf_token="hf_test", space_id="Lightricks/ltx-video-distilled")

    with TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        gradio_mp4 = tmp / "gradio_out.mp4"
        gradio_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42hf")
        target_mp4 = tmp / "presentation.mp4"

        fake_client = MagicMock()
        fake_client.view_api.return_value = {
            "named_endpoints": {
                "/text_to_video": {
                    "parameters": [
                        {"parameter_name": "prompt", "type": {"type": "string"}},
                        {"parameter_name": "mode", "type": {"type": "string"}},
                        {"parameter_name": "width_ui", "type": {"type": "number"}},
                        {"parameter_name": "height_ui", "type": {"type": "number"}},
                    ]
                }
            }
        }
        fake_client.predict.return_value = ({"video": str(gradio_mp4), "subtitles": None}, 42)

        with patch("gradio_client.Client", return_value=fake_client) as client_cls:
            result = provider.render(
                {"segments": [{"scene_id": "scene-1"}]},
                target_mp4,
                correlation_id="hf-test-1",
                scenes=[{"id": "scene-1", "content": {"title": "HF Demo", "subtitle": "ZeroGPU video"}}],
            )

        assert result.status == "ready"
        assert target_mp4.read_bytes() == b"\x00\x00\x00\x18ftypmp42hf"
        assert client_cls.call_args.args[0] == "Lightricks/ltx-video-distilled"
        assert client_cls.call_args.kwargs["token"] == "hf_test"
        assert fake_client.predict.call_args.kwargs["mode"] == "text-to-video"
        assert fake_client.predict.call_args.kwargs["api_name"] == "/text_to_video"


def test_huggingface_video_provider_reports_quota_cleanly():
    provider = HuggingFaceVideoProvider(hf_token="", space_id="Lightricks/ltx-video-distilled")
    fake_client = MagicMock()
    fake_client.view_api.return_value = {"named_endpoints": {"/text_to_video": {"parameters": []}}}
    fake_client.predict.side_effect = RuntimeError("You have exceeded your GPU quota (60s requested)")

    with TemporaryDirectory() as tmpdir, \
         patch("gradio_client.Client", return_value=fake_client):
        result = provider.render({}, Path(tmpdir) / "presentation.mp4")

    assert result.status == "error"
    assert result.error_code == "HF_ZEROGPU_QUOTA"
    assert "HF_TOKEN" in result.message


def test_huggingface_video_provider_retries_transient_stream_error():
    from concurrent.futures import CancelledError

    provider = HuggingFaceVideoProvider(hf_token="hf_test", space_id="Lightricks/ltx-video-distilled", retry_delay=0.0)
    with TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        gradio_mp4 = tmp / "retry_out.mp4"
        gradio_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42retry")
        target_mp4 = tmp / "presentation.mp4"

        client_bad = MagicMock()
        client_bad.view_api.return_value = {"named_endpoints": {"/text_to_video": {"parameters": []}}}
        client_bad.predict.side_effect = CancelledError()

        client_ok = MagicMock()
        client_ok.view_api.return_value = {"named_endpoints": {"/text_to_video": {"parameters": []}}}
        client_ok.predict.return_value = ({"video": str(gradio_mp4)}, 7)

        with patch("gradio_client.Client", side_effect=[client_bad, client_ok]):
            result = provider.render({}, target_mp4)

        assert result.status == "ready"
        assert target_mp4.read_bytes() == b"\x00\x00\x00\x18ftypmp42retry"


def test_multimedia_manager_uses_huggingface_when_ffmpeg_unavailable():
    fake_renderer = MagicMock()
    fake_renderer.available = False
    fake_image = MagicMock()
    fake_image.available = False
    fake_tts = MagicMock()
    fake_tts.available = False
    fake_text = MagicMock()
    fake_text.available = True
    fake_text.generate.return_value = "Narration."

    fake_hf = MagicMock()
    fake_hf.available = True
    fake_hf.explicitly_configured = False
    fake_hf.space_id = "Lightricks/ltx-video-distilled"

    with TemporaryDirectory() as tmpdir, \
         patch("multimedia.manager.SARVAM_API_KEY", "sk_sarvam"):
        out = Path(tmpdir) / "hf-sess" / "presentation.mp4"
        fake_hf.render.return_value = VideoGenerationResult(status="ready", message="Video ready", artifact_path=str(out))
        manager = MultimediaManager(
            "hf-sess",
            artifact_dir=Path(tmpdir),
            image_provider=fake_image,
            text_provider=fake_text,
            tts_provider=fake_tts,
            renderer=fake_renderer,
            hf_video_provider=fake_hf,
        )
        status = manager.status()
        assert status["video_provider"] == "huggingface"
        assert status["sarvam_configured"] is True
        res = manager.generate_video(
            {"current_scene": {"id": "scene-1", "kind": "hero", "status": "editing", "content": {"title": "Test"}}, "completed_scenes": []}
        )
        assert res.status == "ready"
        fake_hf.render.assert_called_once()


def test_multimedia_manager_falls_back_to_huggingface_when_ffmpeg_fails():
    fake_renderer = MagicMock()
    fake_renderer.available = True
    fake_renderer.render.return_value = VideoGenerationResult(
        status="error",
        message="Video rendering timed out after 120s on this server CPU. Please retry.",
        error_code="VIDEO_RENDER_FAILED",
    )
    fake_image = MagicMock()
    fake_image.available = False
    fake_tts = MagicMock()
    fake_tts.available = False
    fake_text = MagicMock()
    fake_text.available = True
    fake_text.generate.return_value = "Narration."

    fake_hf = MagicMock()
    fake_hf.available = True
    fake_hf.explicitly_configured = True
    fake_hf.space_id = "Lightricks/ltx-video-distilled"

    with TemporaryDirectory() as tmpdir, \
         patch("multimedia.manager.HF_TOKEN", "hf_test"):
        out = Path(tmpdir) / "hf-fallback" / "presentation.mp4"
        fake_hf.render.return_value = VideoGenerationResult(status="ready", message="Video ready", artifact_path=str(out))
        manager = MultimediaManager(
            "hf-fallback",
            artifact_dir=Path(tmpdir),
            image_provider=fake_image,
            text_provider=fake_text,
            tts_provider=fake_tts,
            renderer=fake_renderer,
            hf_video_provider=fake_hf,
        )
        res = manager.generate_video(
            {"current_scene": {"id": "scene-1", "kind": "hero", "status": "editing", "content": {"title": "Test"}}, "completed_scenes": []}
        )
        assert res.status == "ready"
        fake_renderer.render.assert_called_once()
        fake_hf.render.assert_called_once()
