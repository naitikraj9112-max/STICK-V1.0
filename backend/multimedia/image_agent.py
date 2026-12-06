"""Generate scene images via provider abstraction."""

import logging
from uuid import uuid4

from multimedia.models import MediaTaskResult
from multimedia.providers.base import ImageProvider
from multimedia.workspace import MediaWorkspace

LOGGER = logging.getLogger(__name__)


class ImageAgent:
    """Generates or skips images; never mutates presentation state."""

    def __init__(
        self,
        provider: ImageProvider | None,
        workspace: MediaWorkspace,
        fallback_providers: list[ImageProvider] | None = None,
    ):
        self.provider = provider
        self.workspace = workspace
        self.fallback_providers = list(fallback_providers or [])

    def _candidate_providers(self) -> list[ImageProvider]:
        candidates: list[ImageProvider] = []
        if self.provider and self.provider.available:
            candidates.append(self.provider)
        for fb in self.fallback_providers:
            if fb and fb.available and not any(type(existing) is type(fb) for existing in candidates):
                candidates.append(fb)
        return candidates

    def generate(self, scene_id: str, prompt: str, correlation_id: str = "-") -> MediaTaskResult:
        task_id = str(uuid4())
        if not prompt:
            return MediaTaskResult(
                task_id=task_id,
                scene_id=scene_id,
                task_type="image",
                status="skipped",
                metadata={"reason": "empty_prompt"},
            )
        candidates = self._candidate_providers()
        if not candidates:
            return MediaTaskResult(
                task_id=task_id,
                scene_id=scene_id,
                task_type="image",
                status="skipped",
                error="Image provider unavailable",
                metadata={"reason": "provider_unavailable"},
            )
        output = self.workspace.image_path(scene_id)
        last_error = ""
        for provider in candidates:
            try:
                result = provider.generate(prompt, output, correlation_id)
                return MediaTaskResult(
                    task_id=task_id,
                    scene_id=scene_id,
                    task_type="image",
                    status="success",
                    path=result["path"],
                    metadata=result,
                )
            except Exception as error:
                last_error = str(error)
                LOGGER.warning(
                    "[%s] image generation failed provider=%s scene=%s: %s",
                    correlation_id,
                    type(provider).__name__,
                    scene_id,
                    error,
                )
        return MediaTaskResult(
            task_id=task_id,
            scene_id=scene_id,
            task_type="image",
            status="failure",
            error=last_error,
        )
