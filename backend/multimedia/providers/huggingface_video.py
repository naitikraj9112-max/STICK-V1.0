"""Hugging Face ZeroGPU Gradio Space provider for free cloud MP4 generation."""

import contextlib
import importlib.util
import io
import logging
import shutil
import time
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

import requests

from config import HF_TOKEN, HF_VIDEO_SPACE, MEDIA_TIMEOUT_SECONDS
from multimedia.models import VideoGenerationResult

LOGGER = logging.getLogger(__name__)

DEFAULT_HF_VIDEO_SPACE = "Lightricks/ltx-video-distilled"


def build_presentation_video_prompt(manifest: dict, scenes: list[dict] | None = None) -> str:
    """Summarize presentation scenes/narration into a concise video generation prompt."""
    lines = ["Create a smooth, modern editorial presentation highlight video (16:9)."]
    scene_items = scenes or []
    for index, scene in enumerate(scene_items[:5], start=1):
        content = scene.get("content") or {}
        title = str(content.get("title") or f"Slide {index}").strip()
        subtitle = str(content.get("subtitle") or "").strip()
        summary = f"Scene {index}: {title}"
        if subtitle:
            summary += f" - {subtitle}"
        lines.append(summary)

    if not scene_items:
        for index, seg in enumerate((manifest.get("segments") or [])[:5], start=1):
            lines.append(f"Scene {index}: {seg.get('scene_id', 'slide')}")

    return " ".join(lines)[:1500]


def _gradio_client_available() -> bool:
    return importlib.util.find_spec("gradio_client") is not None


def _extract_video_source(result: Any) -> str | None:
    """Extract a local file path or URL from a Gradio Space prediction output."""
    if isinstance(result, str) and result.strip():
        return result.strip()
    if isinstance(result, dict):
        for key in ("video", "path", "url"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            nested = _extract_video_source(val)
            if nested:
                return nested
    if isinstance(result, (list, tuple)):
        for item in result:
            found = _extract_video_source(item)
            if found:
                return found
    return None


def _first_visual_path(manifest: dict, scenes: list[dict] | None = None) -> str | None:
    """Return an existing local slide or generated image path to feed I2V Spaces if needed."""
    for seg in manifest.get("segments") or []:
        for field in ("render_path", "slide", "visual", "slide_asset", "visual_asset"):
            candidate = str(seg.get(field) or "").strip()
            if candidate and Path(candidate).is_file():
                return candidate
    for scene in scenes or []:
        candidate = str((scene.get("metadata") or {}).get("image_path") or "").strip()
        if candidate and Path(candidate).is_file():
            return candidate
    return None


class HuggingFaceVideoProvider:
    """Generates free short MP4 presentation clips via a Hugging Face ZeroGPU Space."""

    def __init__(self, hf_token: str | None = None, space_id: str | None = None, retry_delay: float = 1.0):
        self._hf_token = hf_token
        self._space_id = space_id
        self.retry_delay = retry_delay

    @property
    def hf_token(self) -> str:
        raw = HF_TOKEN if self._hf_token is None else self._hf_token
        return (raw or "").strip()

    @property
    def configured_space(self) -> str:
        raw = HF_VIDEO_SPACE if self._space_id is None else self._space_id
        return (raw or "").strip()

    @property
    def space_id(self) -> str:
        return self.configured_space or DEFAULT_HF_VIDEO_SPACE

    @property
    def explicitly_configured(self) -> bool:
        return bool(self.hf_token or self.configured_space)

    @property
    def available(self) -> bool:
        return _gradio_client_available()

    def _build_call_kwargs(
        self,
        endpoint_params: list[dict],
        prompt: str,
        visual_path: str | None,
        handle_file_fn,
    ) -> dict[str, Any]:
        """Map Stick's video parameters onto a Gradio Space's declared schema."""
        param_names = {p.get("parameter_name") for p in endpoint_params}
        kwargs: dict[str, Any] = {}

        if "prompt" in param_names:
            kwargs["prompt"] = prompt
        if "negative_prompt" in param_names:
            kwargs["negative_prompt"] = "worst quality, blurry, jittery, distorted, watermark, ugly"
        if "mode" in param_names:
            kwargs["mode"] = "text-to-video"
        if "height_ui" in param_names:
            kwargs["height_ui"] = 288
        if "width_ui" in param_names:
            kwargs["width_ui"] = 512
        if "height" in param_names:
            kwargs["height"] = 288
        if "width" in param_names:
            kwargs["width"] = 512
        if "duration_ui" in param_names:
            kwargs["duration_ui"] = 2
        if "duration_seconds" in param_names:
            kwargs["duration_seconds"] = 3
        if "ui_frames_to_use" in param_names:
            kwargs["ui_frames_to_use"] = 9
        if "randomize_seed" in param_names:
            kwargs["randomize_seed"] = True
        if "ui_guidance_scale" in param_names:
            kwargs["ui_guidance_scale"] = 1
        if "improve_texture_flag" in param_names:
            kwargs["improve_texture_flag"] = True

        # Supply an image for image-to-video Spaces when required or no text-only path exists.
        if visual_path:
            for p in endpoint_params:
                pname = str(p.get("parameter_name") or "")
                ptype = str((p.get("type") or {}).get("type") or "")
                component = str(p.get("component") or "")
                if (pname in {"input_image", "image"} or component == "Image") and ptype == "object":
                    if pname != "input_image_filepath" or kwargs.get("mode") != "text-to-video":
                        kwargs[pname] = handle_file_fn(visual_path)
                        break

        return kwargs

    def _choose_endpoint(self, client: Any, visual_path: str | None) -> tuple[str, list[dict]]:
        """Inspect Space API endpoints and pick the cleanest video generation route."""
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                api = client.view_api(return_format="dict") or {}
        except Exception:
            api = {}
        named = api.get("named_endpoints") or {}
        if "/text_to_video" in named:
            return "/text_to_video", named["/text_to_video"].get("parameters", [])
        for preferred in ("/generate_video", "/generate", "/predict"):
            if preferred in named:
                return preferred, named[preferred].get("parameters", [])
        for ep_name, ep_spec in named.items():
            returns = ep_spec.get("returns") or []
            if any(str(ret.get("component") or "").lower() == "video" for ret in returns):
                return ep_name, ep_spec.get("parameters", [])
        if named and visual_path:
            first_name, first_spec = next(iter(named.items()))
            return first_name, first_spec.get("parameters", [])
        return "/text_to_video", []

    def render(
        self,
        manifest: dict,
        output_path: Path,
        correlation_id: str = "-",
        scenes: list[dict] | None = None,
    ) -> VideoGenerationResult:
        if not self.available:
            return VideoGenerationResult(
                status="error",
                message="gradio_client is not installed for Hugging Face video generation.",
                error_code="HF_CLIENT_UNAVAILABLE",
            )

        from gradio_client import Client, handle_file

        prompt = build_presentation_video_prompt(manifest, scenes)
        visual_path = _first_visual_path(manifest, scenes)

        try:
            client_kwargs: dict[str, Any] = {"verbose": False}
            if self.hf_token:
                client_kwargs["token"] = self.hf_token

            last_exc: Exception | None = None
            raw_result: Any = None
            for attempt in range(2):
                try:
                    client = Client(self.space_id, **client_kwargs)
                    api_name, params = self._choose_endpoint(client, visual_path)
                    call_kwargs = self._build_call_kwargs(params, prompt, visual_path, handle_file)
                    LOGGER.info("[%s] Submitting Hugging Face Space %s%s (attempt %s)", correlation_id, self.space_id, api_name, attempt + 1)
                    raw_result = client.predict(**call_kwargs, api_name=api_name)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    msg_lower = f"{type(exc).__name__} {exc}".lower()
                    is_transient = isinstance(exc, CancelledError) or any(
                        token in msg_lower
                        for token in ("cancellederror", "eof", "ssl", "connecterror", "readerror", "timeout", "connection")
                    )
                    if not is_transient or attempt >= 1:
                        raise
                    LOGGER.warning("[%s] Transient Hugging Face Space stream error (%s); retrying", correlation_id, type(exc).__name__)
                    if self.retry_delay > 0:
                        time.sleep(self.retry_delay)
            if last_exc is not None:
                raise last_exc
            source = _extract_video_source(raw_result)
            if not source:
                return VideoGenerationResult(
                    status="error",
                    message=f"Hugging Face Space {self.space_id} returned no video file.",
                    error_code="HF_EMPTY_VIDEO",
                )

            output_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = output_path.with_suffix(".mp4.tmp")
            src_path = Path(source)
            if src_path.is_file():
                shutil.copyfile(src_path, temp_path)
            elif source.startswith(("http://", "https://")):
                headers = {"Authorization": f"Bearer {self.hf_token}"} if self.hf_token else {}
                resp = requests.get(source, headers=headers, timeout=max(float(MEDIA_TIMEOUT_SECONDS), 60.0))
                resp.raise_for_status()
                temp_path.write_bytes(resp.content)
            else:
                return VideoGenerationResult(
                    status="error",
                    message=f"Unreadable video output from Hugging Face Space: {source}",
                    error_code="HF_INVALID_OUTPUT",
                )

            temp_path.replace(output_path)
            LOGGER.info("[%s] Hugging Face video ready at %s via %s", correlation_id, output_path, self.space_id)
            return VideoGenerationResult(
                status="ready",
                message=f"Video ready via Hugging Face ({self.space_id})",
                artifact_path=str(output_path),
            )
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            lower = detail.lower()
            if "quota" in lower or "exceeded" in lower or "zerogpu" in lower:
                return VideoGenerationResult(
                    status="error",
                    message=(
                        f"Hugging Face ZeroGPU quota reached on {self.space_id}. "
                        "Add a free HF_TOKEN in .env or try another HF_VIDEO_SPACE. "
                        f"Details: {detail[:220]}"
                    ),
                    error_code="HF_ZEROGPU_QUOTA",
                )
            if "sleeping" in lower or "runtime_error" in lower or "paused" in lower or "not found" in lower:
                return VideoGenerationResult(
                    status="error",
                    message=f"Hugging Face Space {self.space_id} is unavailable right now: {detail[:220]}",
                    error_code="HF_SPACE_UNAVAILABLE",
                )
            LOGGER.exception("[%s] Hugging Face video generation failed", correlation_id)
            return VideoGenerationResult(
                status="error",
                message=f"Hugging Face video error ({self.space_id}): {detail[:240]}",
                error_code="HF_VIDEO_ERROR",
            )
