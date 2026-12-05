"""Inspect committed presentation state and produce a structured media plan."""

import json

from presentation_generator.export_scene import STAGE_SECTION_LABEL, enrich_scenes_for_export
from presentation_generator.visual_strategy import resolve_visual_plan
from multimedia.models import MediaPlan, SceneMediaPlan


ACCENT_DESCRIPTIONS = {
    "ember": "warm amber light",
    "lime": "fresh natural daylight",
    "sky": "crisp natural daylight",
    "violet": "soft twilight studio light",
}


def build_scene_photo_prompt(scene: dict, aspect: str = "square") -> str:
    """Build a clean photographic prompt without layout words that cause rendered text."""
    content = scene.get("content") or {}
    accent = ACCENT_DESCRIPTIONS.get(content.get("accent", "sky"), "crisp natural daylight")
    title = str(content.get("title") or "").strip()
    subtitle = str(content.get("subtitle") or "").strip()
    aspect_hint = {
        "square": "Square editorial photograph",
        "landscape": "Landscape editorial photograph",
        "wide": "Wide cinematic photograph",
    }.get(aspect, "Square editorial photograph")
    subject = f"{title}. {subtitle}".strip(". ")
    return (
        f"{aspect_hint} depicting the real-world subject: {subject}. "
        f"Lighting: {accent}, realistic textures, shallow depth of field, DSLR 35mm lens. "
        "Pure photography only — zero text, zero words, zero labels, zero signs, zero screens, zero illustrations."
    )


class MultimediaPlanner:
    """Read-only planner: never mutates presentation state."""

    def plan(self, session_id: str, state: dict) -> MediaPlan:
        metadata = state.get("metadata") or {}
        summary = metadata.get("presentation_summary") or {}
        goal = summary.get("goal") or metadata.get("presentation_goal") or metadata.get("goal") or ""
        audience = summary.get("audience") or metadata.get("audience") or "a professional audience"
        scenes = enrich_scenes_for_export(state)
        scene_plans = []
        for index, scene in enumerate(scenes):
            previous = scenes[index - 1] if index > 0 else None
            nxt = scenes[index + 1] if index + 1 < len(scenes) else None
            scene_plans.append(self._plan_scene(scene, previous, nxt, goal, audience))
        return MediaPlan(session_id=session_id, scenes=scene_plans, presentation_goal=goal, audience=audience)

    def _visual_role(self, strategy: str) -> str:
        if strategy in {"hero_split_visual", "hero_visual_focus"}:
            return "hero_visual"
        if strategy == "cards_with_small_visual":
            return "supporting_visual"
        if strategy in {"architecture_diagram", "pipeline_horizontal", "metrics_dashboard"}:
            return "svg_diagram"
        if strategy == "quote_typography":
            return "none"
        return "none"

    def _plan_scene(self, scene: dict, previous: dict | None, nxt: dict | None, goal: str, audience: str) -> SceneMediaPlan:
        content = scene.get("content") or {}
        kind = scene.get("kind", "hero")
        stage = scene.get("presentation_stage", "other")
        plan = resolve_visual_plan(scene)
        needs_image = plan.needs_gemini_image
        visual_role = self._visual_role(plan.strategy)
        narration_prompt = self._narration_prompt(scene, previous, nxt, goal, audience)
        image_prompt = self._image_prompt(scene, plan) if needs_image else ""
        estimated = self._estimate_duration(content, kind)
        priority = {"introduction": 90, "conclusion": 80, "problem": 70, "solution": 65}.get(stage, 50)
        return SceneMediaPlan(
            scene_id=scene["id"],
            needs_image=needs_image,
            needs_narration=True,
            needs_tts=True,
            needs_video_motion=True,
            media_priority=priority,
            image_prompt=image_prompt,
            narration_prompt=narration_prompt,
            estimated_duration=estimated,
            visual_role=visual_role,
        )

    def _image_prompt(self, scene: dict, plan) -> str:
        return build_scene_photo_prompt(scene, getattr(plan, "prompt_aspect", "square"))

    def _narration_prompt(self, scene: dict, previous: dict | None, nxt: dict | None, goal: str, audience: str) -> str:
        content = scene.get("content") or {}
        context = {
            "title": content.get("title", ""),
            "subtitle": content.get("subtitle", ""),
            "primary_idea": content.get("primary_idea", ""),
            "cards": content.get("cards", [])[:4],
            "metrics": content.get("metrics", [])[:3],
            "stage": scene.get("presentation_stage", "other"),
            "kind": scene.get("kind", "hero"),
            "previous_title": (previous or {}).get("content", {}).get("title", ""),
            "next_title": (nxt or {}).get("content", {}).get("title", ""),
            "presentation_goal": goal,
            "audience": audience,
        }
        return (
            "Write a natural presenter narration for this slide. "
            "Sound like a confident human presenter, not a slide reader. "
            "Use only facts present in the slide context. Do not invent statistics or product names. "
            "Keep it to 2-4 sentences (roughly 20-45 seconds spoken). "
            "Do not list bullet labels verbatim.\n\n"
            f"Slide context:\n{json.dumps(context, indent=2)}"
        )

    def _estimate_duration(self, content: dict, kind: str) -> float:
        words = " ".join(
            [
                str(content.get("title", "")),
                str(content.get("subtitle", "")),
                " ".join(content.get("cards") or []),
            ]
        ).split()
        base = max(6.0, min(18.0, len(words) * 0.45))
        if kind == "quote":
            base += 2.0
        if kind == "pipeline":
            base += 3.0
        return round(base, 1)
