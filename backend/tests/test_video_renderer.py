"""Tests for local FFmpeg presentation rendering (slides + audio into MP4)."""

import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from multimedia.composer import VideoComposer
from multimedia.models import MediaAsset, TimelineItem, VideoTimeline
from multimedia.video_renderer import VideoRenderer, resolve_ffmpeg_executable
from multimedia.workspace import MediaWorkspace


def _write_silence_wav(path: Path, seconds: float = 1.2, rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(seconds * rate))


def test_resolve_ffmpeg_executable_uses_bundled_fallback():
    exe = resolve_ffmpeg_executable()
    assert exe is not None and Path(exe).is_file()
    assert resolve_ffmpeg_executable("definitely-missing-ffmpeg-binary") is None


def test_video_renderer_renders_slides_and_audio_to_playable_mp4():
    renderer = VideoRenderer()
    assert renderer.available is True

    with TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        workspace = MediaWorkspace("mp4-render-test", base)
        workspace.ensure()

        img_path = workspace.image_path("scene-1", "jpg")
        Image.new("RGB", (512, 512), color=(46, 125, 50)).save(img_path)
        audio_path = workspace.audio_path("scene-1", "wav")
        _write_silence_wav(audio_path, seconds=1.2)

        scenes = [
            {
                "id": "scene-1",
                "kind": "cards",
                "status": "editing",
                "presentation_stage": "problem",
                "content": {
                    "eyebrow": "The Problem",
                    "title": "Why Waste Management Is a Crisis",
                    "subtitle": "Segregation and tracking break at scale.",
                    "card_items": [
                        {"title": "Population", "body": "Rising city waste."},
                        {"title": "Disposal", "body": "Contaminated water."},
                        {"title": "Segregation", "body": "Mixed streams."},
                        {"title": "Health", "body": "Public risk."},
                    ],
                },
            },
            {
                "id": "scene-2",
                "kind": "pipeline",
                "status": "editing",
                "presentation_stage": "workflow",
                "content": {
                    "title": "Smart Sorting Pipeline",
                    "card_items": [
                        {"title": "Upload", "body": "Snap photo"},
                        {"title": "Classify", "body": "AI detection"},
                        {"title": "Recycle", "body": "Route bin"},
                    ],
                },
            },
        ]
        timeline = VideoTimeline(
            session_id="mp4-render-test",
            total_duration=2.5,
            items=[
                TimelineItem(
                    scene_id="scene-1",
                    start_time=0.0,
                    end_time=1.3,
                    duration=1.3,
                    visual_asset=str(img_path),
                    audio_asset=str(audio_path),
                ),
                TimelineItem(
                    scene_id="scene-2",
                    start_time=1.3,
                    end_time=2.5,
                    duration=1.2,
                ),
            ],
        )
        assets = [
            MediaAsset(asset_id="scene-1-image", scene_id="scene-1", type="image", path=str(img_path), status="ready"),
            MediaAsset(asset_id="scene-1-audio", scene_id="scene-1", type="audio", path=str(audio_path), status="ready"),
        ]

        manifest = VideoComposer(workspace).compose(timeline, assets, scenes)
        result = renderer.render(manifest, workspace.video_path, correlation_id="render-test")

        assert result.status == "ready"
        mp4 = Path(result.artifact_path)
        assert mp4.is_file()
        raw = mp4.read_bytes()
        assert len(raw) > 10_000
        assert b"moov" in raw and b"vide" in raw and b"soun" in raw


def test_video_renderer_formats_timeout_cleanly_and_uses_fast_stillimage_flags():
    import subprocess
    from unittest.mock import patch

    renderer = VideoRenderer(ffmpeg_path="ffmpeg")
    with TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        slide = base / "slide.png"
        Image.new("RGB", (640, 360), color=(20, 20, 20)).save(slide)
        out = base / "out.mp4"
        manifest = {"segments": [{"scene_id": "s1", "duration": 4.0, "render_path": str(slide)}]}

        with patch("multimedia.video_renderer.resolve_ffmpeg_executable", return_value="/usr/bin/ffmpeg"), \
             patch("multimedia.video_renderer.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 120)) as run_mock:
            res = renderer.render(manifest, out, correlation_id="timeout-test")

        cmd = run_mock.call_args.args[0]
        assert "-framerate" in cmd and cmd[cmd.index("-framerate") + 1] == "1"
        assert "-preset" in cmd and cmd[cmd.index("-preset") + 1] == "ultrafast"
        assert "-tune" in cmd and cmd[cmd.index("-tune") + 1] == "stillimage"
        assert res.status == "error"
        assert res.error_code == "VIDEO_RENDER_FAILED"
        assert "/usr/bin/ffmpeg" not in res.message
        assert "timed out" in res.message.lower()
