"""Tests verifying selective AI slide imagery and clean layout rendering."""

import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from multimedia.live_imagery import LiveImageryManager
from presentation_generator.export_scene import enrich_scenes_for_export
from presentation_generator.svg_templates import build_scene_svg
from presentation_generator.visual_strategy import resolve_visual_plan
from rendering import render_presentation


def test_selective_imagery_only_on_hero_and_compact_cards():
    hero_slide = {
        "id": "scene-hero",
        "kind": "hero",
        "status": "editing",
        "presentation_stage": "introduction",
        "content": {"title": "Smart Waste Management", "subtitle": "AI-driven recycling at scale."},
    }
    compact_cards = {
        "id": "scene-cards-2",
        "kind": "cards",
        "status": "editing",
        "content": {
            "title": "Core Capabilities",
            "card_items": [{"title": "Detection"}, {"title": "Routing"}],
        },
    }
    four_cards = {
        "id": "scene-cards-4",
        "kind": "cards",
        "status": "editing",
        "presentation_stage": "problem",
        "content": {
            "title": "Why Waste Management Is a Growing Crisis",
            "card_items": [
                {"title": "Population"},
                {"title": "Disposal"},
                {"title": "Segregation"},
                {"title": "Consequences"},
            ],
        },
    }
    workflow = {
        "id": "scene-pipe",
        "kind": "pipeline",
        "status": "editing",
        "presentation_stage": "workflow",
        "content": {"title": "How It Works", "card_items": [{"title": "Upload"}, {"title": "Classify"}, {"title": "Sort"}]},
    }
    results = {
        "id": "scene-metrics",
        "kind": "metric",
        "status": "editing",
        "presentation_stage": "results",
        "content": {"title": "Impact", "metrics": [{"label": "Diversion", "value": "68%"}]},
    }

    assert resolve_visual_plan(hero_slide).needs_gemini_image is True
    assert resolve_visual_plan(compact_cards).strategy == "cards_with_small_visual"
    assert resolve_visual_plan(compact_cards).needs_gemini_image is True

    assert resolve_visual_plan(four_cards).strategy == "cards_full_width"
    assert resolve_visual_plan(four_cards).needs_gemini_image is False
    assert resolve_visual_plan(workflow).strategy == "pipeline_horizontal"
    assert resolve_visual_plan(workflow).needs_gemini_image is False
    assert resolve_visual_plan(results).strategy == "metrics_dashboard"
    assert resolve_visual_plan(results).needs_gemini_image is False

    with TemporaryDirectory() as tmpdir:
        img = Path(tmpdir) / "slide.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        hero_svg = build_scene_svg(enrich_scenes_for_export({"current_scene": hero_slide, "completed_scenes": []})[0], background_image=img)
        pipe_svg = build_scene_svg(enrich_scenes_for_export({"current_scene": workflow, "completed_scenes": []})[0], background_image=img)
        assert "gemini-slide-visual" in hero_svg
        assert 'href="data:image/png;base64,' in hero_svg
        assert "xlink:href=" not in hero_svg
        assert "gemini-slide-visual" not in pipe_svg


def test_live_imagery_generates_for_hero_and_skips_pipeline():
    hero_slide = {
        "id": "waste-hero",
        "kind": "hero",
        "status": "editing",
        "presentation_stage": "introduction",
        "content": {"title": "Smart Waste Management", "subtitle": "Cleaner cities through computer vision"},
    }
    pipeline_slide = {
        "id": "waste-pipe",
        "kind": "pipeline",
        "status": "editing",
        "presentation_stage": "workflow",
        "content": {"title": "How the AI Classifies Waste", "card_items": [{"title": "Upload"}, {"title": "Classify"}, {"title": "Dispose"}]},
    }
    fake_provider = MagicMock()
    fake_provider.available = True

    def fake_generate(prompt: str, output_path: Path, correlation_id: str = "-"):
        target = output_path.with_suffix(".jpg")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        return {"path": str(target), "mime_type": "image/jpeg"}

    fake_provider.generate.side_effect = fake_generate

    with TemporaryDirectory() as tmpdir, \
         patch("multimedia.live_imagery.configured_image_provider", return_value=fake_provider):
        imagery = LiveImageryManager("sess-selective", artifact_dir=Path(tmpdir))
        imagery.schedule(pipeline_slide, "start_new_scene", hero_slide, "corr-pipe")
        fake_provider.generate.assert_not_called()

        imagery.schedule(hero_slide, "replace", None, "corr-hero")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and imagery.status_summary()["ready_count"] == 0:
            time.sleep(0.02)

        assert imagery.status_summary()["ready_count"] == 1
        rendered = render_presentation(
            {"current_scene": hero_slide, "completed_scenes": [pipeline_slide], "theme": {}, "metadata": {}},
            session_id="sess-selective",
            scene_images=imagery.scene_image_map(),
            scene_image_status=imagery.scene_status_map(),
        )
        assert rendered["current_scene"]["props"]["needs_gemini_image"] is True
        assert rendered["current_scene"]["props"]["hero_image_status"] == "ready"
        assert rendered["completed_scenes"][0]["props"]["needs_gemini_image"] is False
