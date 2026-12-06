"""Unit tests for PresentationGenerator, PptMasterAdapter, and SVG templates."""

from pathlib import Path
from tempfile import TemporaryDirectory
import time

from presentation_generator.generator import PresentationGenerator
from presentation_generator.ppt_master_adapter import PptMasterAdapter
from presentation_generator.svg_templates import _wrap_lines, build_scene_svg


class SpyAdapter:
    available = True

    def __init__(self, fail_first_validate: bool = False):
        self.fail_first_validate = fail_first_validate
        self.validate_calls = 0
        self.write_all_calls: list[dict | None] = []
        self.write_single_calls: list[dict | None] = []

    def write_scene_svg(self, scene, workspace: Path, filename=None, scene_images=None):
        self.write_single_calls.append(scene_images)
        out = workspace / "svg_output"
        out.mkdir(parents=True, exist_ok=True)
        path = out / (filename or f"{scene['id']}.svg")
        path.write_text("<svg/>", encoding="utf-8")
        return path

    def write_all_scenes(self, scenes, workspace: Path, scene_images=None):
        self.write_all_calls.append(scene_images)
        out = workspace / "svg_output"
        out.mkdir(parents=True, exist_ok=True)
        for stale in out.glob("*.svg"):
            stale.unlink()
        for idx, scene in enumerate(scenes, start=1):
            self.write_scene_svg(scene, workspace, f"{idx:02d}_{scene['id']}.svg", scene_images)

    def validate(self, _workspace: Path):
        self.validate_calls += 1
        if self.fail_first_validate and self.validate_calls == 1:
            return ["text overflow"]
        return []

    def export(self, workspace: Path) -> Path:
        exports = workspace / "exports"
        exports.mkdir(parents=True, exist_ok=True)
        out = exports / "deck.pptx"
        out.write_bytes(b"pptx-bytes")
        return out


def _sample_state(kind="hero", stage="introduction", title="Stick Engine"):
    return {
        "current_scene": {
            "id": "scene-1",
            "kind": kind,
            "status": "editing",
            "content": {
                "title": title,
                "subtitle": "Live slide creation from speech",
                "cards": ["Fast capture", "Clean layout"],
                "card_items": [
                    {"title": "Fast capture", "body": "Streams 16kHz PCM audio cleanly."},
                    {"title": "Clean layout", "body": "Exports native DrawingML slides."},
                ],
                "metrics": [],
                "primary_idea": "Live slide creation",
                "presentation_stage": stage,
            },
        },
        "completed_scenes": [],
        "metadata": {"presentation_stage": stage},
    }


def test_validation_retry_preserves_scene_images():
    with TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        img = tmp / "hero.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        adapter = SpyAdapter(fail_first_validate=True)
        generator = PresentationGenerator(
            adapter=adapter,
            artifact_dir=tmp / "artifacts",
            session_id="retry-img",
            scene_image_resolver=lambda _state: {"scene-1": str(img)},
        )
        result = generator.generate_for_action("start_new_scene", _sample_state())
        assert result.status == "ready"
        assert result.corrected is True
        assert len(adapter.write_all_calls) == 2
        assert adapter.write_all_calls[0] == {"scene-1": str(img)}
        assert adapter.write_all_calls[1] == {"scene-1": str(img)}


def test_incremental_write_cleans_stale_same_index_svg():
    with TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        adapter = PptMasterAdapter(tmpdir, workspace)
        hero_scene = {
            "id": "scene-1",
            "kind": "hero",
            "page_role": "cover",
            "presentation_stage": "introduction",
            "slide_index": 1,
            "slide_total": 1,
            "content": {"title": "Intro", "subtitle": "Start"},
        }
        first_path = adapter.write_scene_svg(hero_scene, workspace)
        assert first_path.name == "01_cover_introduction.svg"

        cards_scene = {
            "id": "scene-1",
            "kind": "cards",
            "page_role": "content",
            "presentation_stage": "solution",
            "slide_index": 1,
            "slide_total": 1,
            "content": {"title": "Solution", "cards": ["One", "Two"]},
        }
        second_path = adapter.write_scene_svg(cards_scene, workspace)
        assert second_path.name == "01_content_solution.svg"

        remaining = list((workspace / "svg_output").glob("*.svg"))
        assert remaining == [second_path]


def test_svg_templates_wrap_long_copy_and_support_dark_theme():
    lines = _wrap_lines("This is a moderately long presentation subtitle that should wrap across lines cleanly", 26, 3)
    assert len(lines) >= 2
    assert all(len(line) <= 27 for line in lines)

    scene = {
        "id": "scene-dark",
        "kind": "cards",
        "theme": "dark",
        "presentation_stage": "solution",
        "slide_index": 1,
        "slide_total": 1,
        "content": {
            "title": "Architecture Overview",
            "subtitle": "Modular streaming voice pipeline with isolated workspace outputs and automated validation",
            "card_items": [
                {"title": "Voice Bridge", "body": "Streams live PCM chunks directly to Sarvam Saaras with low latency"},
                {"title": "Slide Planner", "body": "Structures concise layouts from natural speech in real time"},
                {"title": "PPT Exporter", "body": "Validates SVG geometry and writes editable native PowerPoint"},
                {"title": "Media Engine", "body": "Generates crisp photorealistic imagery asynchronously"},
            ],
            "accent": "sky",
        },
    }
    svg = build_scene_svg(scene)
    assert 'fill="#0B1020"' in svg
    assert svg.count("<text ") >= 8


def test_cancel_pending_stops_debounced_export():
    with TemporaryDirectory() as tmpdir:
        adapter = SpyAdapter()
        generator = PresentationGenerator(adapter=adapter, artifact_dir=Path(tmpdir), session_id="cancel-test")
        generator.schedule_for_action("start_new_scene", _sample_state())
        generator.cancel_pending()
        time.sleep(0.7)
        assert adapter.validate_calls == 0


def test_schedule_coalesces_concurrent_updates_to_latest_state():
    from threading import Event

    started_first = Event()
    release_first = Event()
    exported_titles: list[str] = []

    class SlowBlockingAdapter(SpyAdapter):
        def __init__(self):
            super().__init__()
            self._last_title = ""

        def write_all_scenes(self, scenes, workspace: Path, scene_images=None):
            self._last_title = scenes[-1]["content"]["title"]
            super().write_all_scenes(scenes, workspace, scene_images=scene_images)

        def export(self, workspace: Path) -> Path:
            if not started_first.is_set():
                started_first.set()
                release_first.wait(timeout=5)
            exported_titles.append(self._last_title)
            return super().export(workspace)

    with TemporaryDirectory() as tmpdir:
        seen_statuses: list[tuple[str, str]] = []
        adapter = SlowBlockingAdapter()
        generator = PresentationGenerator(adapter=adapter, artifact_dir=Path(tmpdir), session_id="coalesce-test")
        orig_set_if = generator._set_if_current

        def capture(epoch, result, cleanup_on_stale=True):
            seen_statuses.append((result.status, result.message))
            return orig_set_if(epoch, result, cleanup_on_stale=cleanup_on_stale)

        generator._set_if_current = capture  # type: ignore[method-assign]

        generator.schedule_for_action("start_new_scene", _sample_state(title="Slide 1"))
        assert started_first.wait(timeout=3)

        # Rapidly queue 3 updates while Slide 1 export is still running; only Slide 4 should run next.
        generator.schedule_for_action("start_new_scene", _sample_state(title="Slide 2"))
        generator.schedule_for_action("start_new_scene", _sample_state(title="Slide 3"))
        generator.schedule_for_action("start_new_scene", _sample_state(title="Slide 4"))
        release_first.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (generator._worker_active or len(exported_titles) < 2):
            time.sleep(0.05)

        assert exported_titles == ["Slide 1", "Slide 4"]
        assert adapter.validate_calls == 2
        assert ("validating", "Validating structured SVG pages…") in seen_statuses
        assert any(status == "generating" and msg.startswith("Exporting ") for status, msg in seen_statuses)


def test_adapter_export_uses_explicit_output_and_quiet_flags():
    with TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        adapter = PptMasterAdapter(tmpdir, workspace)
        captured = {}

        def fake_run(script, ws, *arguments):
            captured["script"] = script
            captured["args"] = arguments
            target = workspace / "exports" / "presentation.pptx"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"PK\x03\x04pptx")
            return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        adapter._run = fake_run  # type: ignore[method-assign]
        out = adapter.export(workspace)
        assert captured["script"] == "svg_to_pptx.py"
        assert "--quick-generate" in captured["args"]
        assert "-o" in captured["args"]
        assert "-q" in captured["args"]
        assert out == workspace / "exports" / "presentation.pptx"
