"""Persistent saved-projects ("memory") storage with Neon PostgreSQL + local fallback."""

from abc import ABC, abstractmethod
from copy import deepcopy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:
    psycopg = None
    Jsonb = None

from config import DATABASE_URL, PRESENTATION_ARTIFACT_DIR
from db_pool import get_postgres_pool
from presentation_cover import is_cover_scene
from rendering import render_scene
from session import new_presentation_state

LOGGER = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_valid_uuid(value: str) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def count_substantive_slides(state: dict | None) -> int:
    if not state:
        return 0
    completed = [s for s in (state.get("completed_scenes") or []) if not is_cover_scene(s)]
    current = state.get("current_scene")
    has_current = bool(current) and not is_cover_scene(current)
    return len(completed) + (1 if has_current else 0)


def derive_project_title(
    state: dict | None,
    existing_title: str = "",
    custom_title: bool = False,
) -> str:
    if custom_title and existing_title and existing_title.strip():
        return existing_title.strip()[:120]
    state = state or {}
    metadata = state.get("metadata") or {}
    meta_title = str(metadata.get("presentation_title") or "").strip()
    if meta_title:
        return meta_title[:120]

    for scene in state.get("completed_scenes") or []:
        if not is_cover_scene(scene):
            title = str((scene.get("content") or {}).get("title") or "").strip()
            if title:
                return title[:120]

    current = state.get("current_scene") or {}
    if current and not is_cover_scene(current):
        title = str((current.get("content") or {}).get("title") or "").strip()
        if title:
            return title[:120]

    cleaned = (existing_title or "").strip()
    return cleaned[:120] if cleaned else "Untitled presentation"


def build_thumbnail_scene(
    state: dict | None,
    session_id: str | None = None,
    scene_images: dict[str, str] | None = None,
    scene_image_status: dict[str, str] | None = None,
) -> dict | None:
    if not state:
        return None
    deck_theme = state.get("theme") or None
    current = state.get("current_scene")
    if current and not is_cover_scene(current):
        return render_scene(current, session_id=session_id, scene_images=scene_images, scene_image_status=scene_image_status, theme=deck_theme)
    completed = [s for s in (state.get("completed_scenes") or []) if not is_cover_scene(s)]
    if completed:
        return render_scene(completed[-1], session_id=session_id, scene_images=scene_images, scene_image_status=scene_image_status, theme=deck_theme)
    if current:
        return render_scene(current, session_id=session_id, theme=deck_theme)
    return None


def _project_summary(record: dict) -> dict:
    created_at = record["created_at"]
    updated_at = record["updated_at"]
    return {
        "id": str(record["id"]),
        "user_id": record["user_id"],
        "title": record["title"],
        "custom_title": bool(record.get("custom_title", False)),
        "slide_count": int(record.get("slide_count", 0)),
        "stage": record.get("stage", "introduction"),
        "session_id": record.get("session_id", ""),
        "thumbnail_scene": deepcopy(record.get("thumbnail_scene")),
        "transcript_count": int(record["transcript_count"]) if "transcript_count" in record else len(record.get("transcript_history") or []),
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else str(created_at),
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else str(updated_at),
    }


def _project_detail(record: dict) -> dict:
    summary = _project_summary(record)
    summary["presentation_state"] = deepcopy(record.get("presentation_state") or new_presentation_state())
    summary["transcript_history"] = list(record.get("transcript_history") or [])
    return summary


class ProjectRepository(ABC):
    """Persistence interface for saved user presentation projects."""

    @abstractmethod
    def list_projects(self, user_id: str) -> list[dict]: ...

    @abstractmethod
    def get_project(self, project_id: str, user_id: str) -> dict | None: ...

    @abstractmethod
    def save_project(self, record: dict) -> dict: ...

    @abstractmethod
    def delete_project(self, project_id: str, user_id: str) -> bool: ...

    @abstractmethod
    def delete_user_projects(self, user_id: str) -> int: ...

    @abstractmethod
    def user_owns_session(self, session_id: str, user_id: str) -> bool: ...


class InMemoryProjectRepository(ProjectRepository):
    """Thread-safe fallback project repository with optional JSON file persistence."""

    def __init__(self, persist_path: str | Path | None = None):
        self._projects: dict[str, dict] = {}
        self._lock = Lock()
        self._persist_path = Path(persist_path) if persist_path else None
        if self._persist_path:
            self._load_from_disk()

    def _load_from_disk(self) -> None:
        if not self._persist_path or not self._persist_path.is_file():
            return
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for pid, item in raw.items():
                    if isinstance(item, dict):
                        self._projects[pid] = item
        except Exception as error:
            LOGGER.warning("Could not load local projects fallback file: %s", error)

    def _flush_to_disk(self) -> None:
        if not self._persist_path:
            return
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            serializable = {}
            for pid, rec in self._projects.items():
                copy = dict(rec)
                for field in ("created_at", "updated_at"):
                    if isinstance(copy.get(field), datetime):
                        copy[field] = copy[field].isoformat()
                serializable[pid] = copy
            tmp_path = self._persist_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(serializable, indent=2), encoding="utf-8")
            tmp_path.replace(self._persist_path)
        except Exception as error:
            LOGGER.warning("Could not write local projects fallback file: %s", error)

    def list_projects(self, user_id: str) -> list[dict]:
        with self._lock:
            items = [deepcopy(rec) for rec in self._projects.values() if rec.get("user_id") == user_id]
        items.sort(key=lambda r: str(r.get("updated_at", "")), reverse=True)
        return items

    def get_project(self, project_id: str, user_id: str) -> dict | None:
        with self._lock:
            rec = self._projects.get(str(project_id))
            if not rec or rec.get("user_id") != user_id:
                return None
            return deepcopy(rec)

    def save_project(self, record: dict) -> dict:
        with self._lock:
            copy = deepcopy(record)
            self._projects[str(copy["id"])] = copy
            self._flush_to_disk()
            return deepcopy(copy)

    def delete_project(self, project_id: str, user_id: str) -> bool:
        with self._lock:
            rec = self._projects.get(str(project_id))
            if not rec or rec.get("user_id") != user_id:
                return False
            self._projects.pop(str(project_id), None)
            self._flush_to_disk()
            return True

    def delete_user_projects(self, user_id: str) -> int:
        with self._lock:
            to_delete = [pid for pid, rec in self._projects.items() if rec.get("user_id") == user_id]
            for pid in to_delete:
                self._projects.pop(pid, None)
            if to_delete:
                self._flush_to_disk()
            return len(to_delete)

    def user_owns_session(self, session_id: str, user_id: str) -> bool:
        if not session_id:
            return False
        with self._lock:
            return any(
                rec.get("user_id") == user_id and rec.get("session_id") == session_id
                for rec in self._projects.values()
            )


class PostgresProjectRepository(ProjectRepository):
    """Neon PostgreSQL repository for saved presentation projects."""

    _init_lock = Lock()
    _initialized_urls: set[str] = set()

    def __init__(self, database_url: str | None = None):
        self.database_url = database_url or DATABASE_URL
        if not self.database_url or psycopg is None or Jsonb is None:
            raise RuntimeError("PostgreSQL project storage is not configured")
        self._pool = get_postgres_pool(self.database_url)
        self.initialize()

    def _run_with_conn(self, operation):
        return self._pool.run_with_conn(operation)

    def initialize(self) -> None:
        with self._init_lock:
            if self.database_url in self._initialized_urls:
                return
            statements = [
                """CREATE TABLE IF NOT EXISTS saved_projects (
                    id UUID PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT 'Untitled presentation',
                    custom_title BOOLEAN NOT NULL DEFAULT FALSE,
                    slide_count INTEGER NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT 'introduction',
                    session_id TEXT NOT NULL DEFAULT '',
                    presentation_state JSONB NOT NULL,
                    transcript_history JSONB NOT NULL DEFAULT '[]'::jsonb,
                    thumbnail_scene JSONB,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS idx_saved_projects_user_updated ON saved_projects (user_id, updated_at DESC)",
            ]

            def _init(conn):
                with conn.cursor() as cur:
                    for stmt in statements:
                        cur.execute(stmt)

            self._run_with_conn(_init)
            self._initialized_urls.add(self.database_url)

    def list_projects(self, user_id: str) -> list[dict]:
        query = """
            SELECT id, user_id, title, custom_title, slide_count, stage, session_id,
                   thumbnail_scene,
                   jsonb_array_length(COALESCE(transcript_history, '[]'::jsonb)) AS transcript_count,
                   created_at, updated_at
            FROM saved_projects
            WHERE user_id = %s
            ORDER BY updated_at DESC
        """

        def _list(conn):
            with conn.cursor() as cur:
                cur.execute(query, (user_id,))
                return [
                    {
                        "id": str(row[0]),
                        "user_id": row[1],
                        "title": row[2],
                        "custom_title": bool(row[3]),
                        "slide_count": int(row[4]),
                        "stage": row[5],
                        "session_id": row[6] or "",
                        "thumbnail_scene": row[7],
                        "transcript_count": int(row[8] or 0),
                        "created_at": row[9],
                        "updated_at": row[10],
                    }
                    for row in cur.fetchall()
                ]

        return self._run_with_conn(_list)

    def get_project(self, project_id: str, user_id: str) -> dict | None:
        if not _is_valid_uuid(project_id):
            return None
        query = """
            SELECT id, user_id, title, custom_title, slide_count, stage, session_id,
                   presentation_state, transcript_history, thumbnail_scene, created_at, updated_at
            FROM saved_projects
            WHERE id = %s AND user_id = %s
        """

        def _get(conn):
            with conn.cursor() as cur:
                cur.execute(query, (str(project_id), user_id))
                row = cur.fetchone()
                return self._row_to_record(row) if row else None

        return self._run_with_conn(_get)

    def save_project(self, record: dict) -> dict:
        query = """
            INSERT INTO saved_projects (
                id, user_id, title, custom_title, slide_count, stage, session_id,
                presentation_state, transcript_history, thumbnail_scene, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                title = EXCLUDED.title,
                custom_title = EXCLUDED.custom_title,
                slide_count = EXCLUDED.slide_count,
                stage = EXCLUDED.stage,
                session_id = EXCLUDED.session_id,
                presentation_state = EXCLUDED.presentation_state,
                transcript_history = EXCLUDED.transcript_history,
                thumbnail_scene = EXCLUDED.thumbnail_scene,
                updated_at = EXCLUDED.updated_at
            WHERE saved_projects.user_id = EXCLUDED.user_id
            RETURNING id, user_id, title, custom_title, slide_count, stage, session_id,
                      presentation_state, transcript_history, thumbnail_scene, created_at, updated_at
        """

        def _save(conn):
            with conn.cursor() as cur:
                cur.execute(
                    query,
                    (
                        str(record["id"]),
                        record["user_id"],
                        record["title"],
                        bool(record.get("custom_title", False)),
                        int(record.get("slide_count", 0)),
                        record.get("stage", "introduction"),
                        record.get("session_id", ""),
                        Jsonb(record.get("presentation_state") or new_presentation_state()),
                        Jsonb(record.get("transcript_history") or []),
                        Jsonb(record["thumbnail_scene"]) if record.get("thumbnail_scene") is not None else None,
                        record["created_at"],
                        record["updated_at"],
                    ),
                )
                row = cur.fetchone()
                if not row:
                    raise PermissionError("Cannot overwrite a project owned by another user.")
                return self._row_to_record(row)

        return self._run_with_conn(_save)

    def delete_project(self, project_id: str, user_id: str) -> bool:
        if not _is_valid_uuid(project_id):
            return False

        def _delete(conn):
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM saved_projects WHERE id = %s AND user_id = %s",
                    (str(project_id), user_id),
                )
                return cur.rowcount > 0

        return self._run_with_conn(_delete)

    def delete_user_projects(self, user_id: str) -> int:
        def _delete_user(conn):
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM saved_projects WHERE user_id = %s",
                    (user_id,),
                )
                return int(cur.rowcount or 0)

        return self._run_with_conn(_delete_user)

    def user_owns_session(self, session_id: str, user_id: str) -> bool:
        if not session_id:
            return False

        def _owns(conn):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM saved_projects WHERE user_id = %s AND session_id = %s LIMIT 1",
                    (user_id, session_id),
                )
                return cur.fetchone() is not None

        return self._run_with_conn(_owns)

    @staticmethod
    def _row_to_record(row) -> dict:
        return {
            "id": str(row[0]),
            "user_id": row[1],
            "title": row[2],
            "custom_title": bool(row[3]),
            "slide_count": int(row[4]),
            "stage": row[5],
            "session_id": row[6] or "",
            "presentation_state": row[7],
            "transcript_history": row[8] or [],
            "thumbnail_scene": row[9],
            "created_at": row[10],
            "updated_at": row[11],
        }


class ProjectManager:
    """High-level manager for persistent user presentation projects ("memory")."""

    def __init__(self, repository: ProjectRepository | None = None):
        if repository is not None:
            self.repository = repository
            self.database_backed = isinstance(repository, PostgresProjectRepository)
        elif DATABASE_URL and psycopg is not None:
            try:
                self.repository = PostgresProjectRepository()
                self.database_backed = True
            except Exception as error:
                LOGGER.warning("PostgreSQL project storage unavailable; using local fallback: %s", error)
                fallback_file = Path(PRESENTATION_ARTIFACT_DIR) / "_projects_fallback.json"
                self.repository = InMemoryProjectRepository(persist_path=fallback_file)
                self.database_backed = False
        else:
            fallback_file = Path(PRESENTATION_ARTIFACT_DIR) / "_projects_fallback.json"
            self.repository = InMemoryProjectRepository(persist_path=fallback_file)
            self.database_backed = False

    def list_projects(self, user_id: str) -> list[dict]:
        return [_project_summary(rec) for rec in self.repository.list_projects(user_id)]

    def get_project(self, project_id: str, user_id: str) -> dict | None:
        rec = self.repository.get_project(project_id, user_id)
        return _project_detail(rec) if rec else None

    def create_project(
        self,
        user_id: str,
        title: str | None = None,
        output_language: str = "en",
        presentation_state: dict | None = None,
        transcript_history: list[str] | None = None,
        session_id: str = "",
        scene_images: dict[str, str] | None = None,
        scene_image_status: dict[str, str] | None = None,
    ) -> dict:
        now = _utc_now()
        state = deepcopy(presentation_state) if presentation_state else new_presentation_state()
        if output_language:
            state.setdefault("metadata", {})["output_language"] = output_language
        clean_title = (title or "").strip()
        custom = bool(clean_title)
        derived_title = derive_project_title(state, existing_title=clean_title, custom_title=custom)
        record = {
            "id": str(uuid4()),
            "user_id": user_id or "local-user",
            "title": derived_title,
            "custom_title": custom,
            "slide_count": count_substantive_slides(state),
            "stage": (state.get("metadata") or {}).get("presentation_stage", "introduction"),
            "session_id": session_id,
            "presentation_state": state,
            "transcript_history": list(transcript_history or []),
            "thumbnail_scene": build_thumbnail_scene(
                state, session_id=session_id or None, scene_images=scene_images, scene_image_status=scene_image_status
            ),
            "created_at": now,
            "updated_at": now,
        }
        saved = self.repository.save_project(record)
        return _project_detail(saved)

    def save_progress(
        self,
        project_id: str,
        user_id: str,
        presentation_state: dict,
        transcript_history: list[str] | None = None,
        session_id: str | None = None,
        scene_images: dict[str, str] | None = None,
        scene_image_status: dict[str, str] | None = None,
        title: str | None = None,
        existing_record: dict | None = None,
    ) -> dict | None:
        existing = existing_record if existing_record is not None else self.repository.get_project(project_id, user_id)
        if not existing:
            return None
        now = _utc_now()
        state = deepcopy(presentation_state)
        clean_title = (title or "").strip() if title is not None else None
        custom_title = bool(existing.get("custom_title", False))
        if clean_title:
            custom_title = True
            next_title = clean_title[:120]
        else:
            next_title = derive_project_title(state, existing_title=existing.get("title", ""), custom_title=custom_title)
        effective_session = session_id if session_id is not None else existing.get("session_id", "")
        next_history = list(transcript_history) if transcript_history is not None else list(existing.get("transcript_history") or [])
        updated = {
            **existing,
            "title": next_title,
            "custom_title": custom_title,
            "slide_count": count_substantive_slides(state),
            "stage": (state.get("metadata") or {}).get("presentation_stage", existing.get("stage", "introduction")),
            "session_id": effective_session,
            "presentation_state": state,
            "transcript_history": next_history,
            "thumbnail_scene": build_thumbnail_scene(
                state,
                session_id=effective_session or None,
                scene_images=scene_images,
                scene_image_status=scene_image_status,
            ),
            "updated_at": now,
        }
        saved = self.repository.save_project(updated)
        return _project_detail(saved)

    def rename_project(self, project_id: str, user_id: str, title: str) -> dict | None:
        clean_title = (title or "").strip()[:120]
        if not clean_title:
            raise ValueError("Project title cannot be empty.")
        existing = self.repository.get_project(project_id, user_id)
        if not existing:
            return None
        existing["title"] = clean_title
        existing["custom_title"] = True
        existing["updated_at"] = _utc_now()
        saved = self.repository.save_project(existing)
        return _project_detail(saved)

    def delete_project(self, project_id: str, user_id: str) -> bool:
        return self.repository.delete_project(project_id, user_id)

    def delete_user_projects(self, user_id: str) -> int:
        return self.repository.delete_user_projects(user_id)

    def user_owns_session(self, session_id: str, user_id: str) -> bool:
        return self.repository.user_owns_session(session_id, user_id)
