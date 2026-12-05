"""Generate only the affected slide artifact after state has already been committed."""

import logging
import shutil
from pathlib import Path
from threading import Lock, Timer

from config import GENERATION_DEBOUNCE_SECONDS, GENERATION_MAX_CORRECTIONS, PPT_MASTER_ROOT, PPT_MASTER_WORKSPACE, PRESENTATION_ARTIFACT_DIR
from presentation_generator.export_scene import compact_scene_for_retry, enrich_scenes_for_export
from presentation_generator.models import GenerationResult, visual_strategy
from presentation_generator.ppt_master_adapter import PptMasterAdapter, prepare_session_workspace
from presentation_generator.scene_images import build_scene_image_map
from presentation_generator.svg_templates import _slide_filename

LOGGER = logging.getLogger(__name__)


class PresentationGenerator:
    """Downstream design/generation layer; it reads state but never writes it."""

    def __init__(self, adapter=None, artifact_dir: str | Path | None = None, session_id: str | None = None, scene_image_resolver=None):
        self.session_id = session_id
        self.artifact_dir = Path(artifact_dir or PRESENTATION_ARTIFACT_DIR)
        self.session_artifact_dir = self.artifact_dir / session_id if session_id else self.artifact_dir
        self.session_workspace = self.session_artifact_dir / "ppt_master"
        self.scene_image_resolver = scene_image_resolver
        if adapter is not None:
            self.adapter = adapter
        elif PPT_MASTER_ROOT:
            workspace = str(self.session_workspace) if session_id else PPT_MASTER_WORKSPACE
            self.adapter = PptMasterAdapter(PPT_MASTER_ROOT, workspace)
        else:
            self.adapter = None
        self.last_result = GenerationResult(status="idle")
        self._state_lock = Lock()
        self._epoch = 0
        self._run_lock = Lock()
        self._debounce_lock = Lock()
        self._debounce_timer: Timer | None = None
        self._worker_active = False
        self._pending_action: str | None = None
        self._pending_state: dict | None = None

    def schedule_for_action(self, action: str, state: dict) -> None:
        """Debounce and coalesce rapid updates so only the latest state exports."""
        with self._debounce_lock:
            self._pending_action = action
            self._pending_state = state
            if self._worker_active:
                return
            if self._debounce_timer:
                self._debounce_timer.cancel()
            self._debounce_timer = Timer(GENERATION_DEBOUNCE_SECONDS, self._run_pending)
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _run_pending(self) -> None:
        with self._debounce_lock:
            if self._worker_active:
                return
            action = self._pending_action
            state = self._pending_state
            self._pending_action = None
            self._pending_state = None
            self._debounce_timer = None
            if not action or not state:
                return
            self._worker_active = True
        try:
            while action and state:
                self.generate_for_action(action, state)
                with self._debounce_lock:
                    action = self._pending_action
                    state = self._pending_state
                    self._pending_action = None
                    self._pending_state = None
        finally:
            with self._debounce_lock:
                self._worker_active = False

    def cancel_pending(self) -> None:
        """Cancel any queued debounced export on session teardown."""
        with self._debounce_lock:
            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None
            self._pending_action = None
            self._pending_state = None

    def _clear_svg_output(self) -> None:
        adapter_workspace = getattr(self.adapter, "workspace", None)
        workspace = Path(adapter_workspace) if adapter_workspace else self.session_workspace
        svg_dir = workspace / "svg_output"
        if svg_dir.is_dir():
            for path in svg_dir.glob("*.svg"):
                path.unlink(missing_ok=True)

    def reset_to_idle(self) -> GenerationResult:
        """Clear exported PPTX and SVG artifacts when all slides have been removed."""
        self.cancel_pending()
        with self._state_lock:
            self._epoch += 1
            final = self.session_artifact_dir / "presentation.pptx"
            final.unlink(missing_ok=True)
            result = GenerationResult(status="idle", message="Builds automatically as you speak")
            self.last_result = result
        if self._run_lock.acquire(blocking=False):
            try:
                self._clear_svg_output()
            finally:
                self._run_lock.release()
        return result

    def generate_for_action(self, action: str, state: dict) -> GenerationResult:
        with self._run_lock:
            return self._generate_for_action_locked(action, state)

    def _generate_for_action_locked(self, action: str, state: dict) -> GenerationResult:
        with self._state_lock:
            start_epoch = self._epoch
        scenes = enrich_scenes_for_export(state)
        if not scenes:
            return self._set_if_current(start_epoch, GenerationResult(status="idle", message="No scene requires generation."))
        scene = scenes[-1]
        if not self.adapter or not self.adapter.available:
            return self._set_if_current(start_epoch, GenerationResult(status="unavailable", scene_id=scene.get("id"), message="PPT Master is not configured."))
        previous = self.last_result
        log_prefix = f"[{self.session_id}]" if self.session_id else "[generation]"
        try:
            adapter_workspace = getattr(self.adapter, "workspace", None)
            workspace = Path(adapter_workspace) if adapter_workspace else self.session_workspace
            if self.session_id:
                workspace = prepare_session_workspace(workspace)
            else:
                workspace.mkdir(parents=True, exist_ok=True)
                (workspace / "validation").mkdir(parents=True, exist_ok=True)
            LOGGER.info("%s generation started scenes=%s action=%s stage=%s", log_prefix, len(scenes), action, scene.get("presentation_stage"))
            if not self._set_if_current(start_epoch, GenerationResult(
                status="generating",
                scene_id=scene["id"],
                message=f"Building {visual_strategy(scene)} for {scene.get('presentation_stage', 'slide')}…",
            ), cleanup_on_stale=False):
                return self.last_result
            scene_images = self._resolve_scene_images(state)
            self._write_scenes(action, scenes, workspace, scene_images)
            if not self._set_if_current(start_epoch, GenerationResult(status="validating", scene_id=scene["id"], message="Validating structured SVG pages…")):
                return self.last_result
            issues = self.adapter.validate(workspace)
            corrected = False
            if issues and GENERATION_MAX_CORRECTIONS:
                with self._state_lock:
                    if self._epoch != start_epoch:
                        self._clear_svg_output()
                        return self.last_result
                LOGGER.info("%s applying structured correction pass issues=%s", log_prefix, len(issues))
                corrected_scenes = [compact_scene_for_retry(item) for item in scenes]
                self.adapter.write_all_scenes(corrected_scenes, workspace, scene_images=scene_images)
                issues = self.adapter.validate(workspace)
                corrected = True
            if issues:
                LOGGER.warning("%s generation failed validation scene=%s issues=%s", log_prefix, scene.get("id"), issues[:3])
                return self._set_if_current(start_epoch, GenerationResult(
                    status="error",
                    scene_id=scene["id"],
                    message="Generated slide did not pass structured quality validation.",
                    quality_issues=issues,
                    artifact_path=previous.artifact_path,
                ))
            if not self._set_if_current(
                start_epoch,
                GenerationResult(
                    status="generating",
                    scene_id=scene["id"],
                    message=f"Exporting {len(scenes)} slide{'s' if len(scenes) != 1 else ''} to PowerPoint…",
                ),
                cleanup_on_stale=False,
            ):
                return self.last_result
            artifact = self.adapter.export(workspace)
            with self._state_lock:
                if self._epoch != start_epoch:
                    self._clear_svg_output()
                    return self.last_result
            self.session_artifact_dir.mkdir(parents=True, exist_ok=True)
            final = self.session_artifact_dir / "presentation.pptx"
            shutil.copy2(artifact, final)
            if not self._set_if_current(start_epoch, GenerationResult(
                status="ready",
                scene_id=scene["id"],
                artifact_path=str(final),
                corrected=corrected,
                message=f"Deck synced · {len(scenes)} slide{'s' if len(scenes) != 1 else ''} exported",
            )):
                final.unlink(missing_ok=True)
                return self.last_result
            LOGGER.info("%s generation completed artifact=%s slides=%s corrected=%s", log_prefix, final, len(scenes), corrected)
            return self.last_result
        except Exception:
            LOGGER.exception("%s generation failed; existing presentation artifact remains usable", log_prefix)
            return self._set_if_current(start_epoch, GenerationResult(
                status="error",
                scene_id=scene.get("id"),
                message="Presentation generation failed; previous artifact remains available.",
                artifact_path=previous.artifact_path,
            ))

    def _resolve_scene_images(self, state: dict) -> dict[str, str]:
        if self.scene_image_resolver:
            return self.scene_image_resolver(state) or {}
        if self.session_id:
            return build_scene_image_map(state, session_id=self.session_id)
        return {}

    def _write_scenes(self, action: str, scenes: list[dict], workspace: Path, scene_images: dict[str, str] | None = None) -> None:
        images = scene_images or {}
        if self._should_incremental(action, scenes, workspace):
            target = scenes[-1]
            filename = _slide_filename(target["slide_index"], target)
            self.adapter.write_scene_svg(target, workspace, filename=filename, scene_images=images)
            return
        self.adapter.write_all_scenes(scenes, workspace, scene_images=images)

    @staticmethod
    def _should_incremental(action: str, scenes: list[dict], workspace: Path | None = None) -> bool:
        if action == "sync_images" or action not in {"merge", "replace"} or not scenes:
            return False
        if workspace is not None:
            svg_dir = workspace / "svg_output"
            if not svg_dir.is_dir():
                return False
            existing = list(svg_dir.glob("*.svg"))
            if len(existing) != len(scenes):
                return False
        return True

    def status(self) -> dict:
        with self._state_lock:
            return self.last_result.model_dump()

    def _set_if_current(self, expected_epoch: int, result: GenerationResult, cleanup_on_stale: bool = True) -> bool:
        with self._state_lock:
            if self._epoch != expected_epoch:
                if cleanup_on_stale:
                    self._clear_svg_output()
                return False
            self.last_result = result
            return True

    def _set(self, result: GenerationResult) -> GenerationResult:
        with self._state_lock:
            self.last_result = result
            return result
