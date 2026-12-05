"""Registry for presentation sessions and their orchestrators."""

import logging
import shutil
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from config import DATABASE_URL, PRESENTATION_ARTIFACT_DIR
from memory import MemoryManager
from memory.repository import UnavailableMemoryRepository
from multimedia import MultimediaManager
from multimedia.live_imagery import LiveImageryManager
from orchestrator import PresentationOrchestrator
from presentation_cover import is_cover_scene
from presentation_generator import PresentationGenerator
from presentation_generator.models import GenerationResult
from presentation_generator.scene_images import build_scene_image_map
from session import (
    PresentationSession,
    complete_session,
    fail_session,
    mark_active,
    mark_connected,
    mark_disconnected,
    session_summary,
)

LOGGER = logging.getLogger(__name__)


class SessionManager:
    """Create and manage one orchestrator + state per presentation session."""

    def __init__(self, user_id: str = "local-user", presentation_id: str = "local-presentation"):
        self.user_id = user_id
        self.presentation_id = presentation_id
        self._sessions: dict[str, PresentationSession] = {}
        self._orchestrators: dict[str, PresentationOrchestrator] = {}
        self._lock = RLock()
        self._cached_memory_health: tuple[float, str] | None = None

    def create(
        self,
        user_id: str | None = None,
        project_id: str | None = None,
        presentation_state: dict | None = None,
        transcript_history: list[str] | None = None,
        source_session_id: str | None = None,
        is_temporary: bool = False,
    ) -> PresentationSession:
        with self._lock:
            self.cleanup_stale_sessions()
            effective_user = user_id or self.user_id
            session = PresentationSession(
                user_id=effective_user,
                project_id=None if is_temporary else project_id,
                is_temporary=bool(is_temporary),
                transcript_history=list(transcript_history or []),
            )
            self._sessions[session.session_id] = session
            orchestrator = self._build_orchestrator(session)
            if session.is_temporary:
                orchestrator.memory_manager = MemoryManager(
                    repository=UnavailableMemoryRepository(),
                    user_id=session.user_id or "guest",
                    presentation_id="temporary-session",
                    session_id=session.session_id,
                )
            elif (
                project_id
                and getattr(getattr(orchestrator, "memory_manager", None), "scope", None)
            ):
                orchestrator.memory_manager.scope.presentation_id = project_id
            if presentation_state is not None:
                orchestrator.presentation_state = deepcopy(presentation_state)
                self._restore_project_assets(orchestrator, source_session_id)
            self._orchestrators[session.session_id] = orchestrator
            LOGGER.info(
                "[%s] session created user=%s project=%s temp=%s",
                session.session_id,
                effective_user,
                session.project_id or "-",
                session.is_temporary,
            )
            return session

    def find_active_session_for_project(self, project_id: str, user_id: str) -> PresentationSession | None:
        with self._lock:
            for session in reversed(list(self._sessions.values())):
                if (
                    session.project_id == project_id
                    and session.user_id == user_id
                    and session.status not in {"disconnected", "completed", "failed"}
                ):
                    return session
            return None

    def _restore_project_assets(self, orchestrator: PresentationOrchestrator, source_session_id: str | None) -> None:
        state = orchestrator.presentation_state or {}
        if source_session_id:
            try:
                existing_images = build_scene_image_map(state, session_id=source_session_id)
                live_imagery = getattr(orchestrator, "live_imagery", None)
                if existing_images and live_imagery and hasattr(live_imagery, "workspace"):
                    target_dir = Path(live_imagery.workspace.images_dir)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    with live_imagery._lock:
                        for scene_id, src_str in existing_images.items():
                            src = Path(src_str)
                            if src.is_file():
                                dst = target_dir / src.name
                                if src.resolve() != dst.resolve():
                                    shutil.copy2(src, dst)
                                live_imagery._paths[scene_id] = str(dst)
                                live_imagery._status[scene_id] = "ready"
            except Exception as error:
                LOGGER.warning("[%s] could not restore project scene images: %s", orchestrator.session_id, error)

            try:
                generator = getattr(orchestrator, "presentation_generator", None)
                src_pptx = Path(PRESENTATION_ARTIFACT_DIR) / source_session_id / "presentation.pptx"
                if generator and src_pptx.is_file():
                    generator.session_artifact_dir.mkdir(parents=True, exist_ok=True)
                    dst_pptx = generator.session_artifact_dir / "presentation.pptx"
                    if src_pptx.resolve() != dst_pptx.resolve():
                        shutil.copy2(src_pptx, dst_pptx)
                    current = state.get("current_scene") or {}
                    generator.last_result = GenerationResult(
                        status="ready",
                        scene_id=current.get("id"),
                        artifact_path=str(dst_pptx),
                        message="Restored saved PowerPoint deck",
                    )
                    return
            except Exception as error:
                LOGGER.warning("[%s] could not restore project pptx: %s", orchestrator.session_id, error)

        # If slides exist and PPT Master is configured, rebuild PPTX if no saved artifact was copied.
        try:
            generator = getattr(orchestrator, "presentation_generator", None)
            has_slides = bool(state.get("completed_scenes")) or (
                bool(state.get("current_scene")) and not is_cover_scene(state.get("current_scene"))
            )
            if has_slides and generator and getattr(generator, "adapter", None) and generator.adapter.available:
                generator.schedule_for_action("sync_images", deepcopy(state))
        except Exception as error:
            LOGGER.warning("[%s] could not schedule restored pptx rebuild: %s", orchestrator.session_id, error)

    def cleanup_stale_sessions(self, max_idle_seconds: float = 3600.0, max_sessions: int = 100) -> int:
        """Evict old disconnected/completed sessions so in-memory maps stay bounded."""
        with self._lock:
            now = datetime.now(timezone.utc)
            removed = 0
            for session_id in list(self._sessions):
                session = self._sessions[session_id]
                if session.status in {"active", "connected"}:
                    continue
                age = (now - session.updated_at).total_seconds()
                if age >= max_idle_seconds:
                    self._evict_session(session_id)
                    removed += 1

            while len(self._sessions) >= max_sessions:
                candidates = [
                    sid for sid, sess in self._sessions.items()
                    if sess.status not in {"active", "connected"}
                ]
                if not candidates:
                    break
                oldest = min(candidates, key=lambda sid: self._sessions[sid].updated_at)
                self._evict_session(oldest)
                removed += 1
            return removed

    def _cleanup_temporary_workspace(self, session_id: str) -> None:
        if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
            return
        try:
            root = Path(PRESENTATION_ARTIFACT_DIR).resolve()
            target = (root / session_id).resolve()
            if target.parent == root and target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        except Exception as error:
            LOGGER.warning("[%s] temporary artifact cleanup skipped: %s", session_id, error)

    def cleanup_user_temporary_sessions(self, user_id: str) -> int:
        if not user_id:
            return 0
        with self._lock:
            targets = [
                sid for sid, sess in self._sessions.items()
                if sess.is_temporary and sess.user_id == user_id
            ]
            for sid in targets:
                self._evict_session(sid)
            return len(targets)

    def _evict_session(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        orchestrator = self._orchestrators.pop(session_id, None)
        if orchestrator:
            orchestrator.finalize_session()
        if session and session.is_temporary:
            self._cleanup_temporary_workspace(session_id)
        self._sessions.pop(session_id, None)

    def get(self, session_id: str) -> PresentationSession | None:
        return self._sessions.get(session_id)

    def get_orchestrator(self, session_id: str) -> PresentationOrchestrator | None:
        return self._orchestrators.get(session_id)

    def connect(self, session_id: str) -> PresentationSession | None:
        session = self.get(session_id)
        if not session:
            return None
        mark_connected(session)
        LOGGER.info("[%s] WebRTC connected", session_id)
        return session

    def note_transcript(self, session_id: str) -> None:
        session = self.get(session_id)
        if session and session.status in {"created", "connected"}:
            mark_active(session)

    def disconnect(self, session_id: str) -> None:
        with self._lock:
            session = self.get(session_id)
            if not session:
                return
            mark_disconnected(session)
            orchestrator = self._orchestrators.get(session_id)
            if orchestrator:
                orchestrator.finalize_session()
            if session.is_temporary:
                self._cleanup_temporary_workspace(session_id)
            LOGGER.info("[%s] session disconnected", session_id)

    def complete(self, session_id: str) -> None:
        with self._lock:
            session = self.get(session_id)
            if not session:
                return
            complete_session(session)
            orchestrator = self._orchestrators.get(session_id)
            if orchestrator:
                orchestrator.finalize_session()
            LOGGER.info("[%s] session completed", session_id)

    def shutdown_all(self) -> None:
        with self._lock:
            for session_id in list(self._sessions):
                session = self._sessions[session_id]
                if session.status not in {"completed", "failed"}:
                    complete_session(session)
                orchestrator = self._orchestrators.get(session_id)
                if orchestrator:
                    orchestrator.finalize_session()
            LOGGER.info("All sessions shut down (%s total)", len(self._sessions))

    def health_summary(self) -> dict:
        sessions = [session_summary(session) for session in self._sessions.values()]
        active = sum(1 for session in self._sessions.values() if session.status == "active")
        connected = sum(1 for session in self._sessions.values() if session.connection_status == "connected")
        return {"session_count": len(sessions), "active_sessions": active, "connected_sessions": connected, "sessions": sessions[-5:]}

    def sample_memory_health(self, max_age_seconds: float = 30.0) -> str:
        if self._cached_memory_health and (time.monotonic() - self._cached_memory_health[0]) < max_age_seconds:
            return self._cached_memory_health[1]
        orchestrator = next(iter(self._orchestrators.values()), None)
        if orchestrator:
            status = orchestrator.memory_manager.health()
            self._cached_memory_health = (time.monotonic(), status)
            return status
        if not DATABASE_URL:
            return "not_configured"
        try:
            from memory.repository import PostgresMemoryRepository

            repository = PostgresMemoryRepository(initialize_schema=False)
            status = "healthy" if repository.health() else "unavailable"
        except Exception:
            status = "unavailable"
        self._cached_memory_health = (time.monotonic(), status)
        return status

    def _build_orchestrator(self, session: PresentationSession) -> PresentationOrchestrator:
        generator = PresentationGenerator(session_id=session.session_id)
        multimedia = MultimediaManager(session_id=session.session_id)
        live_imagery = LiveImageryManager(session_id=session.session_id)
        memory_manager = (
            MemoryManager(
                repository=UnavailableMemoryRepository(),
                user_id=session.user_id or "guest",
                presentation_id="temporary-session",
                session_id=session.session_id,
            )
            if session.is_temporary
            else None
        )
        return PresentationOrchestrator(
            session_id=session.session_id,
            user_id=session.user_id or self.user_id,
            presentation_id=session.project_id or self.presentation_id,
            memory_manager=memory_manager,
            presentation_generator=generator,
            multimedia_manager=multimedia,
            live_imagery_manager=live_imagery,
        )
