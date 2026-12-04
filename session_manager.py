"""Registry for presentation sessions and their orchestrators."""

import logging
import time
from datetime import datetime, timezone
from threading import RLock

from config import DATABASE_URL
from multimedia import MultimediaManager
from multimedia.live_imagery import LiveImageryManager
from orchestrator import PresentationOrchestrator
from presentation_generator import PresentationGenerator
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

    def create(self, user_id: str | None = None) -> PresentationSession:
        with self._lock:
            self.cleanup_stale_sessions()
            effective_user = user_id or self.user_id
            session = PresentationSession(user_id=effective_user)
            self._sessions[session.session_id] = session
            self._orchestrators[session.session_id] = self._build_orchestrator(session)
            LOGGER.info("[%s] session created user=%s", session.session_id, effective_user)
            return session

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

    def _evict_session(self, session_id: str) -> None:
        orchestrator = self._orchestrators.pop(session_id, None)
        if orchestrator:
            orchestrator.finalize_session()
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
        return PresentationOrchestrator(
            session_id=session.session_id,
            user_id=session.user_id or self.user_id,
            presentation_id=self.presentation_id,
            presentation_generator=generator,
            multimedia_manager=multimedia,
            live_imagery_manager=live_imagery,
        )
