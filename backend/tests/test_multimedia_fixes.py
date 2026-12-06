"""Tests for multimedia fixes: status reporting, cached image reuse, fallback rendering, and TTS language."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from PIL import Image

from multimedia.composer import VideoComposer
from multimedia.models import MediaPlan, SceneMediaPlan
from multimedia.providers.sarvam_tts import SarvamTTSProvider
from multimedia.tts_agent import TTSAgent
from multimedia.workspace import MediaWorkspace
from speech_to_presentation import _rendered_to_raw_state


def test_multimedia_status_reports_pollinations_and_renderer():
    from multimedia.manager import MultimediaManager

    with TemporaryDirectory() as tmpdir, \
         patch("multimedia.manager.POLLINATIONS_API_KEY", "sk_pol"), \
         patch("multimedia.manager.CF_WORKER_URL", ""), \
         patch("multimedia.manager.GEMINI_API_KEY", ""), \
         patch("multimedia.providers.image_factory.POLLINATIONS_API_KEY", "sk_pol"), \
         patch("multimedia.providers.image_factory.CF_WORKER_URL", ""):
        manager = MultimediaManager("test-pol", artifact_dir=Path(tmpdir))
        status = manager.status()
        assert status["image_provider"] == "pollinations"
        assert "renderer_available" in status
        assert status["image_provider_configured"] is True


def test_multimedia_reuses_existing_live_scene_image():
    from multimedia.manager import MultimediaManager

    with TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        session_id = "reuse-img-session"
        images_dir = base / session_id / "media" / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        existing = images_dir / "scene-1.png"
        existing.write_bytes(b"\x89PNG\r\n\x1a\nexisting")

        fake_image_provider = MagicMock()
        fake_image_provider.available = True
        manager = MultimediaManager(session_id, artifact_dir=base, image_provider=fake_image_provider)

        plan = MediaPlan(
            session_id=session_id,
            scenes=[
                SceneMediaPlan(
                    scene_id="scene-1",
                    needs_image=True,
                    needs_narration=True,
                    needs_tts=False,
                    image_prompt="Space launch pad",
                    narration_prompt="Narrate launch",
                )
            ],
        )
        state = {
            "current_scene": {
                "id": "scene-1",
                "kind": "hero",
                "status": "editing",
                "content": {"title": "Launch", "subtitle": "First stage booster", "presentation_stage": "introduction"},
            },
            "completed_scenes": [],
        }
        with patch("multimedia.manager.resolve_scene_image_path", return_value=existing):
            results = asyncio.run(manager._execute_media_tasks(plan, state, "corr-1"))

        fake_image_provider.generate.assert_not_called()
        image_results = [r for r in results if r.task_type == "image"]
        assert len(image_results) == 1
        assert image_results[0].status == "success"
        assert image_results[0].path == str(existing)
        assert image_results[0].metadata.get("cached") is True


def test_composer_renders_rich_pil_fallback_slide():
    with TemporaryDirectory() as tmpdir:
        workspace = MediaWorkspace("pil-fallback", Path(tmpdir))
        composer = VideoComposer(workspace)
        scene = {
            "id": "scene-cards",
            "kind": "cards",
            "content": {
                "eyebrow": "Solution",
                "title": "Why Stick Works",
                "subtitle": "Structured slides generated in real time",
                "accent": "sky",
                "card_items": [
                    {"title": "Realtime STT", "body": "Captures speech cleanly"},
                    {"title": "Native PPTX", "body": "Editable shapes and text"},
                ],
            },
        }
        out_path = composer._render_fallback_slide("scene-cards", scene)
        assert out_path
        img_path = Path(out_path)
        assert img_path.is_file()
        with Image.open(img_path) as img:
            assert img.size == (1280, 720)


def test_sarvam_tts_uses_session_language_and_falls_back_to_v3_for_ml():
    provider = SarvamTTSProvider()
    client = MagicMock()
    response = MagicMock()
    client.text_to_speech.convert.return_value = response

    with TemporaryDirectory() as tmpdir:
        workspace = MediaWorkspace("tts-lang", Path(tmpdir))
        workspace.ensure()
        agent = TTSAgent(provider, workspace)

        def write_audio(_resp, filename):
            Path(filename).write_bytes(b"RIFFdata")

        with patch("multimedia.providers.sarvam_tts.SARVAM_API_KEY", "fake-key"), \
             patch("multimedia.providers.sarvam_tts.SarvamAI", return_value=client), \
             patch("multimedia.providers.sarvam_tts.save", side_effect=write_audio):
            res = agent.synthesize("scene-ml", "Welcome", "corr-ml", language="ml-IN")

        assert res.status == "success"
        client.text_to_speech.convert.assert_called_once_with(
            text="Welcome",
            language_code="ml-IN",
            model="bulbul:v3",
            speaker="shubh",
            pace=1.0,
        )


def test_speech_to_presentation_unwraps_rendered_state():
    rendered = {
        "current_scene": {
            "id": "s2",
            "component": "CardsScene",
            "status": "editing",
            "props": {"title": "Features", "subtitle": "Key benefits", "cards": ["Fast", "Clean"]},
        },
        "completed_scenes": [
            {
                "id": "s1",
                "component": "HeroScene",
                "status": "completed",
                "props": {"title": "Intro", "subtitle": "Welcome"},
            }
        ],
        "metadata": {"presentation_stage": "solution"},
    }
    raw = _rendered_to_raw_state(rendered)
    assert raw["current_scene"]["kind"] == "cards"
    assert raw["current_scene"]["content"]["title"] == "Features"
    assert raw["completed_scenes"][0]["kind"] == "hero"
    assert raw["completed_scenes"][0]["content"]["title"] == "Intro"


def test_video_composer_overlays_visual_onto_svg_png_output():
    with TemporaryDirectory() as tmpdir:
        workspace = MediaWorkspace("svg-overlay", Path(tmpdir))
        workspace.ensure()
        svg_dir = workspace.ppt_master_svg_dir
        svg_dir.mkdir(parents=True, exist_ok=True)
        svg_file = svg_dir / "01_hero_introduction.svg"
        svg_file.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720"></svg>', encoding="utf-8")

        visual_path = workspace.image_path("scene-hero", "png")
        Image.new("RGB", (400, 400), color=(215, 42, 42)).save(visual_path)

        composer = VideoComposer(workspace)
        scene = {
            "id": "scene-hero",
            "kind": "hero",
            "slide_index": 1,
            "presentation_stage": "introduction",
            "content": {"title": "Vision AI", "subtitle": "Real-time inspection"},
        }

        def fake_svg_converter(_svg, png_out):
            Image.new("RGB", (1280, 720), color=(250, 250, 250)).save(png_out)
            return True

        with patch.object(composer, "_svg_to_png_ffmpeg", side_effect=fake_svg_converter):
            slide_png, is_real = composer.resolve_slide_asset(scene, visual_asset=str(visual_path))

        assert is_real is True
        assert Path(slide_png).is_file()
        with Image.open(slide_png) as rendered:
            # Inside hero_split_visual bounds (720, 132, 464, 464) -> center (952, 364)
            r, g, b = rendered.getpixel((952, 364))
            assert r > 180 and g < 80 and b < 80


def test_image_agent_falls_back_when_primary_provider_fails():
    from multimedia.image_agent import ImageAgent

    primary = MagicMock()
    primary.available = True
    primary.generate.side_effect = RuntimeError("402 quota exceeded")

    fallback = MagicMock()
    fallback.available = True

    with TemporaryDirectory() as tmpdir:
        workspace = MediaWorkspace("img-fallback", Path(tmpdir))
        workspace.ensure()
        out_img = workspace.image_path("scene-1", "png")

        def ok_generate(_prompt, output_path, _corr="-"):
            target = output_path.with_suffix(".png")
            Image.new("RGB", (64, 64), color=(16, 185, 129)).save(target)
            return {"path": str(target), "mime_type": "image/png", "bytes": target.stat().st_size}

        fallback.generate.side_effect = ok_generate
        agent = ImageAgent(primary, workspace, fallback_providers=[fallback])
        res = agent.generate("scene-1", "City skyline", "corr-fb")

        assert res.status == "success"
        assert Path(res.path).is_file()
        primary.generate.assert_called_once()
        fallback.generate.assert_called_once()
