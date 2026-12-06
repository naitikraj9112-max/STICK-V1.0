"""HTTP boundary between microphone transcription, auth, saved projects, and the presentation pipeline."""

import importlib.util
import json
import logging
import shutil
from copy import deepcopy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from auth import (
    AUTH_SESSION_TTL_DAYS,
    AuthManager,
    AuthValidationError,
    EmailAlreadyExistsError,
    GUEST_COOKIE,
    GUEST_QUOTA_COOKIE,
    InvalidCredentialsError,
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
)
from communication.events import TranscriptEvent
from communication.sarvam_realtime import SarvamRealtimeBridge
from config import (
    CF_WORKER_URL,
    CORS_ALLOWED_ORIGINS,
    DATABASE_URL,
    DEEPSEEK_API_KEY,
    FFMPEG_PATH,
    FRONTEND_DIR,
    FRONTEND_URL,
    GEMINI_API_KEY,
    GOOGLE_REDIRECT_URI,
    GUEST_EXPORT_LIMIT,
    HF_TOKEN,
    HF_VIDEO_SPACE,
    POLLINATIONS_API_KEY,
    PPT_MASTER_ROOT,
    PRESENTATION_HOST,
    PRESENTATION_PORT,
    PUBLIC_BASE_URL,
    SARVAM_API_KEY,
    SARVAM_REALTIME_ENABLED,
    SARVAM_STT_MODEL,
    SARVAM_STT_WS_PUBLIC_URL,
    VIDEO_ENABLED,
)
from db_pool import get_postgres_pool
from multimedia.providers.sarvam_stt import transcribe_audio
from multimedia.video_renderer import resolve_ffmpeg_executable
from presentation_context import normalize_output_language
from presentation_cover import is_cover_scene
from presentation_themes import list_accent_swatches, list_template_presets, normalize_theme
from presentation_generator.ppt_master_adapter import PptMasterAdapter, warm_ppt_master
from presentation_generator.scene_images import resolve_scene_image_path
from projects import ProjectManager
from reliability import failure
from rendering import render_presentation
from session import session_summary

STATIC_DIR = FRONTEND_DIR
LOGGER = logging.getLogger(__name__)
MAX_JSON_BODY_BYTES = 1_048_576


class RequestTooLargeError(ValueError):
    """Raised when an incoming JSON payload exceeds MAX_JSON_BODY_BYTES."""


def ppt_master_status() -> str:
    if not PPT_MASTER_ROOT:
        return "unconfigured"
    adapter = PptMasterAdapter(PPT_MASTER_ROOT, "")
    return "ready" if adapter.scripts.is_dir() else "unavailable"


def start_communication_server(
    session_manager,
    host: str = PRESENTATION_HOST,
    port: int = PRESENTATION_PORT,
    block: bool = True,
    auth_manager: AuthManager | None = None,
    project_manager: ProjectManager | None = None,
):
    """Serve the microphone transcription client, auth, projects, and presentation pipeline."""
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY is missing. Add it to .env before starting the application.")

    auth = auth_manager or AuthManager()
    projects = project_manager or ProjectManager()
    realtime_bridge = SarvamRealtimeBridge() if (SARVAM_API_KEY and SARVAM_REALTIME_ENABLED) else None
    if realtime_bridge and not realtime_bridge.start():
        realtime_bridge = None
    server = ThreadingHTTPServer(
        (host, port),
        make_request_handler(session_manager, realtime_bridge, auth, projects),
    )
    server.daemon_threads = True
    server.sarvam_realtime_bridge = realtime_bridge
    server.auth_manager = auth
    server.project_manager = projects
    if DATABASE_URL:
        Thread(target=lambda: get_postgres_pool(DATABASE_URL).warm(), daemon=True).start()
    if PPT_MASTER_ROOT:
        Thread(target=lambda: warm_ppt_master(PPT_MASTER_ROOT), daemon=True).start()
    LOGGER.info("Presentation server listening on http://%s:%s", host, port)
    if block:
        server.serve_forever()
    return server


def make_request_handler(
    session_manager,
    realtime_bridge=None,
    auth_manager: AuthManager | None = None,
    project_manager: ProjectManager | None = None,
):
    """Create a handler with access to the session-scoped presentation pipeline."""
    auth = auth_manager or AuthManager()
    projects = project_manager or ProjectManager()
    guest_export_lock = Lock()
    guest_export_counts: dict[str, int] = {}

    class CommunicationHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            path = parsed.path
            auth_state = auth.resolve_auth(self.headers.get("Cookie"))

            if path == "/health":
                quick = (query.get("quick") or [""])[0] in {"1", "true", "yes"}
                memory_status = (
                    (session_manager._cached_memory_health[1] if getattr(session_manager, "_cached_memory_health", None) else ("configured" if DATABASE_URL else "not_configured"))
                    if quick
                    else session_manager.sample_memory_health()
                )
                ppt_status = ppt_master_status()
                core_degraded = ppt_status == "unavailable"
                hf_client_ready = importlib.util.find_spec("gradio_client") is not None
                hf_configured = bool(HF_TOKEN or HF_VIDEO_SPACE)
                ffmpeg_ready = bool(resolve_ffmpeg_executable(FFMPEG_PATH))
                ws_url = (
                    (SARVAM_STT_WS_PUBLIC_URL or f"ws://127.0.0.1:{realtime_bridge.port}")
                    if realtime_bridge and realtime_bridge.available
                    else None
                )
                self.send_json({
                    "status": "degraded" if core_degraded else "healthy",
                    "backend": "healthy",
                    "neon": memory_status,
                    "database_configured": bool(DATABASE_URL),
                    "deepseek_configuration": "healthy" if DEEPSEEK_API_KEY else "unavailable",
                    "speech_recognition": "sarvam-realtime" if realtime_bridge and realtime_bridge.available else "sarvam" if SARVAM_API_KEY else "browser",
                    "speech_recognition_model": SARVAM_STT_MODEL if SARVAM_API_KEY else None,
                    "speech_recognition_websocket": ws_url,
                    "ppt_master": ppt_status,
                    "auth": {
                        "google_configured": auth.google_configured,
                        "email_auth_configured": auth.email_auth_configured,
                        "auth_required": auth.auth_required,
                        "database_backed": auth.database_backed,
                        "projects_database_backed": projects.database_backed,
                    },
                    "multimedia": {
                        "enabled": VIDEO_ENABLED or hf_client_ready,
                        "renderer_available": ffmpeg_ready or hf_client_ready,
                        "video_provider": (
                            "ffmpeg"
                            if ffmpeg_ready
                            else "huggingface"
                            if hf_client_ready
                            else "unavailable"
                        ),
                        "huggingface_configured": hf_configured,
                        "huggingface_space_available": hf_client_ready,
                        "sarvam_configured": bool(SARVAM_API_KEY),
                        "gemini_configured": bool(GEMINI_API_KEY),
                        "image_provider": "pollinations" if POLLINATIONS_API_KEY else "cloudflare" if CF_WORKER_URL else "gemini" if GEMINI_API_KEY else "unavailable",
                        "image_provider_configured": bool(POLLINATIONS_API_KEY or CF_WORKER_URL or GEMINI_API_KEY),
                    },
                    "sessions": session_manager.health_summary(),
                })
                return

            if path == "/auth/me":
                payload = auth.status_payload(auth_state)
                payload["projects_database_backed"] = projects.database_backed
                payload.update(self._guest_quota_info(auth_state))
                self.send_json(payload, extra_headers={"Cache-Control": "no-store"})
                return

            if path == "/login":
                if auth_state["authenticated"]:
                    self._send_redirect("/")
                    return
                self._send_html(STATIC_DIR / "login.html")
                return

            if path == "/auth/google/login":
                try:
                    redirect_uri = auth.resolve_redirect_uri(
                        self.headers.get("Host", ""),
                        self.headers.get("X-Forwarded-Proto", ""),
                    )
                    auth_url, state_cookie = auth.build_google_login(redirect_uri)
                except Exception as error:
                    LOGGER.warning("Google OAuth login start unavailable: %s", error)
                    self._send_redirect(f"/login?{urlencode({'error': str(error)})}")
                    return
                cookie_header = auth.format_cookie(OAUTH_STATE_COOKIE, state_cookie, max_age=600, secure=self._is_https())
                self._send_redirect(auth_url, cookies=[cookie_header])
                return

            if path == "/auth/google/callback":
                oauth_error = (query.get("error") or [""])[0]
                if oauth_error:
                    clear_state = auth.format_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=self._is_https())
                    self._send_redirect(
                        f"/login?{urlencode({'error': f'Google sign-in was cancelled or denied ({oauth_error}).'})}",
                        cookies=[clear_state],
                    )
                    return
                code = (query.get("code") or [""])[0]
                state = (query.get("state") or [""])[0]
                cookies = auth.parse_cookies(self.headers.get("Cookie"))
                state_cookie = cookies.get(OAUTH_STATE_COOKIE, "")
                try:
                    _user, session_token = auth.complete_google_callback(code, state, state_cookie)
                except Exception as error:
                    LOGGER.warning("Google OAuth callback failed: %s", error)
                    clear_state = auth.format_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=self._is_https())
                    self._send_redirect(
                        f"/login?{urlencode({'error': str(error)})}",
                        cookies=[clear_state],
                    )
                    return
                https = self._is_https()
                if auth_state.get("guest_id"):
                    session_manager.cleanup_user_temporary_sessions(f"guest:{auth_state['guest_id']}")
                set_cookies = [
                    auth.format_cookie(SESSION_COOKIE, session_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=https),
                    auth.format_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=https),
                    auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                    auth.format_cookie(GUEST_QUOTA_COOKIE, "", max_age=0, secure=https),
                ]
                self._send_redirect("/", cookies=set_cookies)
                return

            if path == "/auth/logout":
                auth.logout(self.headers.get("Cookie"))
                if auth_state.get("guest_id"):
                    session_manager.cleanup_user_temporary_sessions(f"guest:{auth_state['guest_id']}")
                https = self._is_https()
                self._send_redirect(
                    "/login",
                    cookies=[
                        auth.format_cookie(SESSION_COOKIE, "", max_age=0, secure=https),
                        auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                    ],
                )
                return

            if path == "/projects":
                if not self._require_api_auth(auth_state):
                    return
                if self._is_guest_mode(auth_state):
                    payload = {
                        "projects": [],
                        "database_backed": projects.database_backed,
                        "guest_mode": True,
                    }
                    payload.update(self._guest_quota_info(auth_state))
                    self.send_json(payload, extra_headers={"Cache-Control": "no-store"})
                    return
                user_id = self._effective_user_id(auth_state)
                try:
                    listed = projects.list_projects(user_id)
                except Exception:
                    LOGGER.exception("Projects list failed")
                    self.send_json(failure("projects", "Could not load saved projects", retryable=True), HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                self.send_json({
                    "projects": listed,
                    "database_backed": projects.database_backed,
                    "memory_enabled": True,
                }, extra_headers={"Cache-Control": "no-store"})
                return

            if path.startswith("/projects/") and path.count("/") == 2:
                if not self._require_api_auth(auth_state):
                    return
                if self._is_guest_mode(auth_state):
                    self._reject_guest_memory()
                    return
                project_id = unquote(path.removeprefix("/projects/").strip("/"))
                try:
                    project = projects.get_project(project_id, self._effective_user_id(auth_state))
                except Exception:
                    LOGGER.exception("Project get failed")
                    self.send_json(failure("projects", "Could not load project", retryable=True), HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                if not project:
                    self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                    return
                self.send_json({"project": project}, extra_headers={"Cache-Control": "no-store"})
                return

            if path == "/presentation/media":
                if not self._require_api_auth(auth_state):
                    return
                scene_ids = query.get("scene_id", [])
                session_ids = query.get("session_id", [])
                if not scene_ids or not session_ids:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                req_session_id = session_ids[0]
                req_scene_id = scene_ids[0]
                image_path = None
                orchestrator = self._resolve_orchestrator(query)
                if orchestrator:
                    image_path = orchestrator.live_imagery.scene_image_map().get(req_scene_id)
                    if not image_path:
                        image_path = orchestrator.multimedia_manager.scene_image_map().get(req_scene_id)
                elif (
                    req_session_id
                    and "/" not in req_session_id
                    and "\\" not in req_session_id
                    and ".." not in req_session_id
                    and projects.user_owns_session(req_session_id, self._effective_user_id(auth_state))
                ):
                    resolved = resolve_scene_image_path(req_scene_id, req_session_id)
                    if resolved:
                        image_path = str(resolved)
                if not image_path or not Path(image_path).is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content = Path(image_path).read_bytes()
                suffix = Path(image_path).suffix.lower()
                mime = {
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".png": "image/png",
                    ".webp": "image/webp",
                }.get(suffix, "application/octet-stream")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "no-cache")
                self._write_cors_headers()
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/templates":
                if not self._require_api_auth(auth_state):
                    return
                self.send_json({
                    "templates": list_template_presets(),
                    "accents": list_accent_swatches(),
                }, extra_headers={"Cache-Control": "public, max-age=300"})
                return

            if path == "/presentation":
                if not self._require_api_auth(auth_state):
                    return
                orchestrator = self._resolve_orchestrator(query)
                if not orchestrator:
                    self.send_json(failure("session", "Unknown or missing session_id"), HTTPStatus.NOT_FOUND)
                    return
                session = session_manager.get(orchestrator.session_id)
                scene_images = orchestrator.live_imagery.scene_image_map()
                scene_image_status = orchestrator.live_imagery.scene_status_map()
                if session and session.project_id and scene_images:
                    persisted_keys = session.execution_metadata.get("_persisted_images") or []
                    current_keys = sorted(scene_images.keys())
                    if current_keys != persisted_keys:
                        self._persist_session_project(session, orchestrator)
                        session.execution_metadata["_persisted_images"] = current_keys
                rendered = render_presentation(
                    orchestrator.presentation_state,
                    session_id=orchestrator.session_id,
                    scene_images=scene_images,
                    scene_image_status=scene_image_status,
                )
                rendered["generation"] = orchestrator.presentation_generator.status()
                rendered["video"] = orchestrator.multimedia_manager.status()
                rendered["live_imagery"] = orchestrator.live_imagery.status_summary()
                rendered["session"] = session_summary(session) if session else {}
                rendered["project_id"] = session.project_id if session else None
                quota_info = self._guest_quota_info(auth_state, orchestrator.session_id)
                rendered["quota"] = quota_info
                rendered.update(quota_info)
                self.send_json(rendered)
                return

            if path == "/presentation/download":
                if not self._require_api_auth(auth_state):
                    return
                orchestrator = self._resolve_orchestrator(query)
                if not orchestrator:
                    self.send_json(failure("session", "Unknown or missing session_id"), HTTPStatus.NOT_FOUND)
                    return
                artifact = orchestrator.presentation_generator.status().get("artifact_path")
                if not artifact or not Path(artifact).is_file():
                    self.send_json(failure("presentation_generator", "No generated presentation is available"), HTTPStatus.NOT_FOUND)
                    return
                allowed, quota_info, quota_cookies = self._consume_guest_export(auth_state, orchestrator.session_id)
                if not allowed:
                    self._reject_guest_export_limit(quota_info)
                    return
                self._send_export_download(
                    Path(artifact).read_bytes(),
                    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    "presentation.pptx",
                    quota_info,
                    quota_cookies,
                )
                return

            if path == "/presentation/video/status":
                if not self._require_api_auth(auth_state):
                    return
                orchestrator = self._resolve_orchestrator(query)
                if not orchestrator:
                    self.send_json(failure("session", "Unknown or missing session_id"), HTTPStatus.NOT_FOUND)
                    return
                self.send_json(orchestrator.multimedia_manager.status())
                return

            if path == "/presentation/video/download":
                if not self._require_api_auth(auth_state):
                    return
                orchestrator = self._resolve_orchestrator(query)
                if not orchestrator:
                    self.send_json(failure("session", "Unknown or missing session_id"), HTTPStatus.NOT_FOUND)
                    return
                status = orchestrator.multimedia_manager.status()
                artifact = status.get("artifact_path")
                if not artifact or not Path(artifact).is_file():
                    self.send_json(failure("multimedia", "No generated video is available"), HTTPStatus.NOT_FOUND)
                    return
                allowed, quota_info, quota_cookies = self._consume_guest_export(auth_state, orchestrator.session_id)
                if not allowed:
                    self._reject_guest_export_limit(quota_info)
                    return
                self._send_export_download(
                    Path(artifact).read_bytes(),
                    "video/mp4",
                    "presentation.mp4",
                    quota_info,
                    quota_cookies,
                )
                return

            if path == "/manifest.webmanifest":
                self._send_frontend_asset(
                    STATIC_DIR / "manifest.webmanifest",
                    "application/manifest+json; charset=utf-8",
                    cache_control="public, max-age=3600",
                )
                return

            if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                self._send_frontend_asset(
                    STATIC_DIR / "icons" / "apple-touch-icon.png",
                    "image/png",
                    cache_control="public, max-age=86400",
                )
                return

            if path == "/sw.js":
                self._send_frontend_asset(
                    STATIC_DIR / "sw.js",
                    "application/javascript; charset=utf-8",
                    cache_control="no-cache",
                    extra_headers={"Service-Worker-Allowed": "/"},
                )
                return

            if path.startswith("/static/"):
                rel = path.removeprefix("/static/").lstrip("/")
                asset = (STATIC_DIR / rel).resolve()
                if not str(asset).startswith(str(STATIC_DIR.resolve())):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                if not asset.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                mime = {
                    ".html": "text/html; charset=utf-8",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                    ".ico": "image/x-icon",
                    ".json": "application/json; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                    ".webmanifest": "application/manifest+json",
                }.get(asset.suffix.lower(), "application/octet-stream")
                self._send_frontend_asset(asset, mime)
                return

            if path != "/":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if not auth_state["authenticated"] and (auth.auth_required or not auth_state["guest"]):
                self._send_redirect("/login")
                return
            self._send_html(STATIC_DIR / "index.html")

        def do_POST(self):
            try:
                parsed = urlparse(self.path)
                path = parsed.path
                auth_state = auth.resolve_auth(self.headers.get("Cookie"))

                if path == "/auth/guest":
                    self._drain_body()
                    if auth.auth_required:
                        self.send_json(failure("auth", "Guest access is disabled when authentication is required", retryable=False), HTTPStatus.FORBIDDEN)
                        return
                    guest_token = auth.create_guest_token(guest_id=auth_state.get("guest_id"))
                    resolved_guest = auth.resolve_auth(f"{GUEST_COOKIE}={guest_token}")
                    guest_state = {
                        "authenticated": False,
                        "guest": True,
                        "guest_id": resolved_guest.get("guest_id"),
                        "guest_exports_used": auth.parse_guest_quota_cookie(self.headers.get("Cookie")),
                        "user": None,
                    }
                    quota_info = self._guest_quota_info(guest_state)
                    cookie = auth.format_cookie(GUEST_COOKIE, guest_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=self._is_https())
                    self.send_json({"ok": True, "guest": True, "redirect": "/", **quota_info}, cookies=[cookie])
                    return

                if path == "/auth/logout":
                    self._drain_body()
                    auth.logout(self.headers.get("Cookie"))
                    if auth_state.get("guest_id"):
                        session_manager.cleanup_user_temporary_sessions(f"guest:{auth_state['guest_id']}")
                    https = self._is_https()
                    self.send_json(
                        {"ok": True, "redirect": "/login"},
                        cookies=[
                            auth.format_cookie(SESSION_COOKIE, "", max_age=0, secure=https),
                            auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                        ],
                    )
                    return

                if path == "/speech/transcribe":
                    if not self._require_api_auth(auth_state):
                        self._drain_body()
                        return
                    if not SARVAM_API_KEY:
                        self._drain_body()
                        self.send_json(failure("speech_recognition", "Sarvam speech recognition is not configured"), HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 15 * 1024 * 1024:
                        self.send_json(failure("speech_recognition", "Audio clip is empty or exceeds the 15 MB limit", retryable=False), HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > 15 * 1024 * 1024 else HTTPStatus.BAD_REQUEST)
                        return
                    audio = self.rfile.read(length)
                    try:
                        result = transcribe_audio(audio, self.headers.get("Content-Type", "audio/webm"))
                    except ValueError as error:
                        self.send_json(failure("speech_recognition", str(error), retryable=False), HTTPStatus.BAD_REQUEST)
                        return
                    except Exception:
                        LOGGER.exception("Sarvam speech transcription failed")
                        self.send_json(failure("speech_recognition", "Sarvam could not transcribe this audio clip", retryable=True), HTTPStatus.BAD_GATEWAY)
                        return
                    self.send_json(result)
                    return

                data = self.read_json()

                if path == "/auth/signup":
                    try:
                        user, session_token = auth.register_with_email(
                            email=data.get("email", ""),
                            password=data.get("password", ""),
                            name=data.get("name", ""),
                        )
                    except AuthValidationError as error:
                        self.send_json(failure("auth", str(error), retryable=False), HTTPStatus.BAD_REQUEST)
                        return
                    except EmailAlreadyExistsError as error:
                        self.send_json(failure("auth", str(error), retryable=False), HTTPStatus.CONFLICT)
                        return
                    except Exception:
                        LOGGER.exception("Email signup storage error")
                        self.send_json(failure("auth", "Could not create account right now. Please try again.", retryable=True), HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    https = self._is_https()
                    if auth_state.get("guest_id"):
                        session_manager.cleanup_user_temporary_sessions(f"guest:{auth_state['guest_id']}")
                    cookies = [
                        auth.format_cookie(SESSION_COOKIE, session_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=https),
                        auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                        auth.format_cookie(GUEST_QUOTA_COOKIE, "", max_age=0, secure=https),
                    ]
                    self.send_json({"ok": True, "user": user, "redirect": "/"}, cookies=cookies)
                    return

                if path == "/auth/login":
                    try:
                        user, session_token = auth.login_with_email(
                            email=data.get("email", ""),
                            password=data.get("password", ""),
                        )
                    except AuthValidationError as error:
                        self.send_json(failure("auth", str(error), retryable=False), HTTPStatus.BAD_REQUEST)
                        return
                    except InvalidCredentialsError as error:
                        self.send_json(failure("auth", str(error), retryable=False), HTTPStatus.UNAUTHORIZED)
                        return
                    except Exception:
                        LOGGER.exception("Email login storage error")
                        self.send_json(failure("auth", "Could not sign in right now. Please try again.", retryable=True), HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    https = self._is_https()
                    if auth_state.get("guest_id"):
                        session_manager.cleanup_user_temporary_sessions(f"guest:{auth_state['guest_id']}")
                    cookies = [
                        auth.format_cookie(SESSION_COOKIE, session_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=https),
                        auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                        auth.format_cookie(GUEST_QUOTA_COOKIE, "", max_age=0, secure=https),
                    ]
                    self.send_json({"ok": True, "user": user, "redirect": "/"}, cookies=cookies)
                    return

                if path == "/projects":
                    if not self._require_api_auth(auth_state):
                        return
                    if self._is_guest_mode(auth_state):
                        self._reject_guest_memory()
                        return
                    user_id = self._effective_user_id(auth_state)
                    raw_title = data.get("title")
                    title = raw_title.strip() if isinstance(raw_title, str) else ""
                    raw_lang = data.get("output_language")
                    output_language = normalize_output_language(raw_lang) if isinstance(raw_lang, str) and raw_lang.strip() else "en"
                    raw_theme = data.get("theme")
                    theme_dict = normalize_theme(raw_theme) if raw_theme else None
                    create_live = data.get("create_session", True) is not False
                    if not create_live:
                        initial_state = new_presentation_state()
                        if theme_dict:
                            initial_state["theme"] = theme_dict
                        project = projects.create_project(
                            user_id=user_id,
                            title=title or None,
                            output_language=output_language,
                            presentation_state=initial_state,
                        )
                        self.send_json({"project": project}, HTTPStatus.CREATED)
                        return
                    session = session_manager.create(user_id=user_id, is_temporary=False)
                    orchestrator = session_manager.get_orchestrator(session.session_id)
                    if output_language:
                        orchestrator.presentation_state.setdefault("metadata", {})["output_language"] = output_language
                    if theme_dict:
                        orchestrator.presentation_state["theme"] = theme_dict
                    project = projects.create_project(
                        user_id=user_id,
                        title=title or None,
                        output_language=output_language,
                        presentation_state=orchestrator.presentation_state,
                        transcript_history=session.transcript_history,
                        session_id=session.session_id,
                    )
                    session.project_id = project["id"]
                    if getattr(getattr(orchestrator, "memory_manager", None), "scope", None):
                        orchestrator.memory_manager.scope.presentation_id = project["id"]
                    presentation = render_presentation(orchestrator.presentation_state, session_id=session.session_id)
                    presentation["project_id"] = project["id"]
                    self.send_json({
                        "project": project,
                        "session_id": session.session_id,
                        "session": session_summary(session),
                        "presentation": presentation,
                    }, HTTPStatus.CREATED)
                    return

                if path.startswith("/projects/") and path.endswith("/resume"):
                    if not self._require_api_auth(auth_state):
                        return
                    if self._is_guest_mode(auth_state):
                        self._reject_guest_memory()
                        return
                    project_id = unquote(path.removeprefix("/projects/").removesuffix("/resume").strip("/"))
                    self._handle_resume_project(project_id, auth_state)
                    return

                if path.startswith("/projects/") and path.endswith("/update"):
                    if not self._require_api_auth(auth_state):
                        return
                    if self._is_guest_mode(auth_state):
                        self._reject_guest_memory()
                        return
                    project_id = unquote(path.removeprefix("/projects/").removesuffix("/update").strip("/"))
                    self._handle_update_project(project_id, data, auth_state)
                    return

                if path.startswith("/projects/") and path.endswith("/delete"):
                    if not self._require_api_auth(auth_state):
                        return
                    if self._is_guest_mode(auth_state):
                        self._reject_guest_memory()
                        return
                    project_id = unquote(path.removeprefix("/projects/").removesuffix("/delete").strip("/"))
                    self._handle_delete_project(project_id, auth_state)
                    return

                if path == "/session":
                    if not self._require_api_auth(auth_state):
                        return
                    is_guest = self._is_guest_mode(auth_state)
                    requested_project_id = data.get("project_id")
                    if requested_project_id:
                        if is_guest:
                            self._reject_guest_memory()
                            return
                        self._handle_resume_project(str(requested_project_id), auth_state)
                        return
                    user_id = self._effective_user_id(auth_state)
                    session = session_manager.create(user_id=user_id, is_temporary=is_guest)
                    orchestrator = session_manager.get_orchestrator(session.session_id)
                    output_language = data.get("output_language")
                    if output_language:
                        orchestrator.presentation_state.setdefault("metadata", {})["output_language"] = normalize_output_language(output_language)
                    raw_theme = data.get("theme")
                    if raw_theme:
                        orchestrator.presentation_state["theme"] = normalize_theme(raw_theme)
                    presentation = render_presentation(
                        orchestrator.presentation_state,
                        session_id=session.session_id,
                    )
                    quota_info = self._guest_quota_info(auth_state, session.session_id)
                    self.send_json({
                        "session_id": session.session_id,
                        "project_id": session.project_id,
                        "session": session_summary(session),
                        "presentation": presentation,
                        **quota_info,
                    })
                    return

                if path == "/session/disconnect":
                    session_id = data.get("session_id")
                    if session_id:
                        session = session_manager.get(session_id)
                        orchestrator = session_manager.get_orchestrator(session_id)
                        if session and orchestrator and session.project_id:
                            self._persist_session_project(session, orchestrator)
                        session_manager.disconnect(session_id)
                    self.send_json({"success": True})
                    return

                if path == "/session/connect":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    if not session_id or not session_manager.connect(session_id):
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
                        return
                    self.send_json({"success": True, "session_id": session_id})
                    return

                if path == "/scene":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
                        return
                    session_manager.note_transcript(session_id)
                    scene_update = data.get("scene_update") or data.get("scene")
                    if not scene_update:
                        self.send_json(failure("communication", "scene_update is required"), HTTPStatus.BAD_REQUEST)
                        return
                    call_id = data.get("call_id")
                    LOGGER.info("[%s] scene call_id=%s action=%s", session_id, call_id, scene_update.get("action"))
                    result = orchestrator.apply_realtime_scene(scene_update, call_id)
                    session = session_manager.get(session_id)
                    if session and result.get("scene_updated"):
                        self._persist_session_project(session, orchestrator)
                    if session:
                        result["project_id"] = session.project_id
                    self.send_json(result, HTTPStatus.OK if result.get("success") else HTTPStatus.BAD_REQUEST)
                    return

                if path == "/scene/delete":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    scene_id = data.get("scene_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if isinstance(session_id, str) and session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
                        return
                    if not isinstance(scene_id, str) or not scene_id.strip():
                        self.send_json(failure("communication", "scene_id is required", retryable=False), HTTPStatus.BAD_REQUEST)
                        return
                    clean_scene_id = scene_id.strip()
                    if is_cover_scene({"id": clean_scene_id}):
                        self.send_json(failure("communication", "The cover slide cannot be deleted.", retryable=False), HTTPStatus.BAD_REQUEST)
                        return
                    outcome = orchestrator.delete_scene(clean_scene_id)
                    if not outcome.get("deleted"):
                        self.send_json(failure("session", outcome.get("reason") or "Slide not found"), HTTPStatus.NOT_FOUND)
                        return
                    session = session_manager.get(session_id)
                    scene_images = orchestrator.live_imagery.scene_image_map()
                    scene_image_status = orchestrator.live_imagery.scene_status_map()
                    if session:
                        session.execution_metadata["_persisted_images"] = sorted(scene_images.keys())
                        self._persist_session_project(session, orchestrator)
                    rendered = render_presentation(
                        orchestrator.presentation_state,
                        session_id=orchestrator.session_id,
                        scene_images=scene_images,
                        scene_image_status=scene_image_status,
                    )
                    rendered["generation"] = orchestrator.presentation_generator.status()
                    rendered["video"] = orchestrator.multimedia_manager.status()
                    rendered["live_imagery"] = orchestrator.live_imagery.status_summary()
                    rendered["session"] = session_summary(session) if session else {}
                    rendered["project_id"] = session.project_id if session else None
                    quota_info = self._guest_quota_info(auth_state, orchestrator.session_id)
                    rendered["quota"] = quota_info
                    rendered.update(quota_info)
                    self.send_json({
                        "success": True,
                        "deleted": True,
                        "scene_id": clean_scene_id,
                        "remaining_count": outcome.get("remaining_count", 0),
                        "project_id": session.project_id if session else None,
                        "presentation": rendered,
                        **quota_info,
                    })
                    return

                if path == "/presentation/theme":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown or missing session_id"), HTTPStatus.NOT_FOUND)
                        return
                    raw_theme = data.get("theme") if "theme" in data else {
                        k: data[k] for k in ("template_id", "template", "mode", "accent") if k in data
                    }
                    applied = orchestrator.apply_theme(raw_theme)
                    session = session_manager.get(session_id)
                    if session:
                        self._persist_session_project(session, orchestrator)
                    scene_images = orchestrator.live_imagery.scene_image_map()
                    scene_image_status = orchestrator.live_imagery.scene_status_map()
                    rendered = render_presentation(
                        orchestrator.presentation_state,
                        session_id=orchestrator.session_id,
                        scene_images=scene_images,
                        scene_image_status=scene_image_status,
                    )
                    rendered["generation"] = orchestrator.presentation_generator.status()
                    rendered["video"] = orchestrator.multimedia_manager.status()
                    rendered["live_imagery"] = orchestrator.live_imagery.status_summary()
                    rendered["session"] = session_summary(session) if session else {}
                    rendered["project_id"] = session.project_id if session else None
                    quota_info = self._guest_quota_info(auth_state, orchestrator.session_id)
                    rendered["quota"] = quota_info
                    rendered.update(quota_info)
                    self.send_json({
                        "success": True,
                        "theme": applied,
                        "project_id": session.project_id if session else None,
                        "presentation": rendered,
                        **quota_info,
                    })
                    return

                if path == "/presentation/video/generate":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
                        return
                    if self._is_guest_mode(auth_state):
                        quota_info = self._guest_quota_info(auth_state, orchestrator.session_id)
                        if quota_info["guest_exports_remaining"] <= 0:
                            self._reject_guest_export_limit(quota_info)
                            return
                    correlation_id = data.get("correlation_id") or f"video-{session_id}"

                    def run_video() -> None:
                        try:
                            orchestrator.multimedia_manager.generate_video(
                                deepcopy(orchestrator.presentation_state),
                                correlation_id,
                            )
                        except Exception:
                            LOGGER.exception("[%s] video generation failed", session_id)

                    Thread(target=run_video, daemon=True).start()
                    self.send_json({
                        "success": True,
                        "message": "Video generation started.",
                        "video": orchestrator.multimedia_manager.status(),
                    })
                    return

                if path == "/transcript":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
                        return
                    session_manager.note_transcript(session_id)
                    detected_language = str(data.get("language") or "").strip()
                    if detected_language and detected_language.lower() not in {"unknown", "auto"}:
                        orchestrator.presentation_state.setdefault("metadata", {})["output_language"] = normalize_output_language(detected_language)
                    event = TranscriptEvent(
                        transcript=data["transcript"],
                        is_final=data.get("is_final", False),
                        source=data.get("source", "browser-speech-recognition"),
                        event_id=data.get("event_id", "browser-event"),
                    )
                    LOGGER.info("[%s] transcript received event_id=%s final=%s chars=%s source=%s", session_id, event.event_id, event.is_final, len(event.transcript), event.source)
                    result = orchestrator.receive_transcript(event.transcript, event.event_id, event.is_final)
                    session = session_manager.get(session_id)
                    if session:
                        if event.is_final and event.transcript.strip():
                            clean_line = event.transcript.strip()
                            if not session.transcript_history or session.transcript_history[-1] != clean_line:
                                session.transcript_history.append(clean_line)
                        session.execution_metadata["last_result"] = {
                            "planned": result.get("planned"),
                            "success": result.get("success", True),
                            "reason": result.get("reason", ""),
                            "correlation_id": result.get("correlation_id"),
                            "scene_updated": result.get("scene_updated"),
                        }
                        if result.get("scene_updated") or (session.project_id and event.is_final):
                            self._persist_session_project(session, orchestrator)
                    self.send_json({
                        "success": result.get("success", True),
                        "planned": result["planned"],
                        "reason": result.get("reason", ""),
                        "correlation_id": event.event_id,
                        "session_id": session_id,
                        "project_id": session.project_id if session else None,
                        "scene_updated": result.get("scene_updated", False),
                    }, HTTPStatus.OK if result.get("success", True) else HTTPStatus.BAD_GATEWAY)
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except RequestTooLargeError:
                LOGGER.warning("Communication JSON request exceeded %s bytes", MAX_JSON_BODY_BYTES)
                self.send_json(failure("communication", "Request payload exceeds the 1 MB limit", retryable=False), HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            except (KeyError, ValueError) as error:
                LOGGER.warning("Communication request invalid: %s", error)
                self.send_json(failure("communication", "Request could not be processed", retryable=False), HTTPStatus.BAD_REQUEST)
            except json.JSONDecodeError:
                LOGGER.warning("Communication request had invalid JSON")
                self.send_json(failure("communication", "Request could not be processed", retryable=False), HTTPStatus.BAD_REQUEST)
            except RuntimeError as error:
                LOGGER.warning("Communication request failed: %s", error)
                self.send_json(failure("communication", "Request could not be processed", retryable=True), HTTPStatus.BAD_GATEWAY)

        def do_PATCH(self):
            try:
                parsed = urlparse(self.path)
                path = parsed.path
                auth_state = auth.resolve_auth(self.headers.get("Cookie"))
                if not path.startswith("/projects/") or path.count("/") != 2:
                    self._drain_body()
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                if not self._require_api_auth(auth_state):
                    self._drain_body()
                    return
                if self._is_guest_mode(auth_state):
                    self._drain_body()
                    self._reject_guest_memory()
                    return
                data = self.read_json()
                project_id = unquote(path.removeprefix("/projects/").strip("/"))
                self._handle_update_project(project_id, data, auth_state)
            except RequestTooLargeError:
                self.send_json(failure("communication", "Request payload exceeds the 1 MB limit", retryable=False), HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            except (ValueError, json.JSONDecodeError):
                self.send_json(failure("communication", "Request could not be processed", retryable=False), HTTPStatus.BAD_REQUEST)

        def do_OPTIONS(self):
            self._drain_body()
            origin = self._cors_origin()
            self.send_response(HTTPStatus.NO_CONTENT)
            if origin:
                self._write_cors_headers(origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
                self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self):
            self._drain_body()
            parsed = urlparse(self.path)
            path = parsed.path
            auth_state = auth.resolve_auth(self.headers.get("Cookie"))
            if not path.startswith("/projects/") or path.count("/") != 2:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if not self._require_api_auth(auth_state):
                return
            if self._is_guest_mode(auth_state):
                self._reject_guest_memory()
                return
            project_id = unquote(path.removeprefix("/projects/").strip("/"))
            self._handle_delete_project(project_id, auth_state)

        def _handle_resume_project(self, project_id: str, auth_state: dict) -> None:
            user_id = self._effective_user_id(auth_state)
            project = projects.get_project(project_id, user_id)
            if not project:
                self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                return

            session = session_manager.find_active_session_for_project(project_id, user_id)
            if session is None:
                session = session_manager.create(
                    user_id=user_id,
                    project_id=project["id"],
                    presentation_state=project["presentation_state"],
                    transcript_history=project["transcript_history"],
                    source_session_id=project.get("session_id"),
                )
            orchestrator = session_manager.get_orchestrator(session.session_id)
            scene_images = orchestrator.live_imagery.scene_image_map()
            scene_image_status = orchestrator.live_imagery.scene_status_map()
            project = projects.save_progress(
                project["id"],
                user_id,
                orchestrator.presentation_state,
                transcript_history=session.transcript_history,
                session_id=session.session_id,
                scene_images=scene_images,
                scene_image_status=scene_image_status,
                existing_record=project,
            ) or project
            rendered = render_presentation(
                orchestrator.presentation_state,
                session_id=session.session_id,
                scene_images=scene_images,
                scene_image_status=scene_image_status,
            )
            rendered["generation"] = orchestrator.presentation_generator.status()
            rendered["video"] = orchestrator.multimedia_manager.status()
            rendered["live_imagery"] = orchestrator.live_imagery.status_summary()
            rendered["session"] = session_summary(session)
            rendered["project_id"] = project["id"]
            self.send_json({
                "project": project,
                "session_id": session.session_id,
                "project_id": project["id"],
                "session": session_summary(session),
                "presentation": rendered,
                "transcript_history": list(session.transcript_history),
            })

        def _handle_update_project(self, project_id: str, data: dict, auth_state: dict) -> None:
            user_id = self._effective_user_id(auth_state)
            title = data.get("title")
            session_id = data.get("session_id")
            if session_id:
                session = session_manager.get(session_id)
                orchestrator = session_manager.get_orchestrator(session_id)
                if session and orchestrator and (session.user_id == user_id or not auth_state["authenticated"]):
                    session.project_id = project_id
                    updated = projects.save_progress(
                        project_id,
                        user_id,
                        orchestrator.presentation_state,
                        transcript_history=session.transcript_history,
                        session_id=session.session_id,
                        scene_images=orchestrator.live_imagery.scene_image_map(),
                        scene_image_status=orchestrator.live_imagery.scene_status_map(),
                        title=title,
                    )
                    if not updated:
                        self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                        return
                    self.send_json({"project": updated})
                    return

            if title is not None:
                try:
                    updated = projects.rename_project(project_id, user_id, str(title))
                except ValueError as error:
                    self.send_json(failure("projects", str(error), retryable=False), HTTPStatus.BAD_REQUEST)
                    return
                if not updated:
                    self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                    return
                self.send_json({"project": updated})
                return

            existing = projects.get_project(project_id, user_id)
            if not existing:
                self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                return
            self.send_json({"project": existing})

        def _handle_delete_project(self, project_id: str, auth_state: dict) -> None:
            user_id = self._effective_user_id(auth_state)
            deleted = projects.delete_project(project_id, user_id)
            if not deleted:
                self.send_json(failure("projects", "Project not found"), HTTPStatus.NOT_FOUND)
                return
            self.send_json({"ok": True, "deleted": project_id})

        def _persist_session_project(self, session, orchestrator) -> None:
            if getattr(session, "is_temporary", False):
                return
            user_id = session.user_id or ""
            if not user_id or user_id == "local-user" or str(user_id).startswith("guest"):
                return
            try:
                scene_images = orchestrator.live_imagery.scene_image_map()
                scene_image_status = orchestrator.live_imagery.scene_status_map()
                state = orchestrator.presentation_state
                has_substantive = bool(state.get("completed_scenes")) or (
                    bool(state.get("current_scene")) and not is_cover_scene(state.get("current_scene"))
                )
                if session.project_id:
                    saved = projects.save_progress(
                        session.project_id,
                        user_id,
                        state,
                        transcript_history=session.transcript_history,
                        session_id=session.session_id,
                        scene_images=scene_images,
                        scene_image_status=scene_image_status,
                    )
                    if saved:
                        return
                if not has_substantive and not session.transcript_history:
                    return
                created = projects.create_project(
                    user_id=user_id,
                    presentation_state=state,
                    transcript_history=session.transcript_history,
                    session_id=session.session_id,
                    scene_images=scene_images,
                    scene_image_status=scene_image_status,
                )
                session.project_id = created["id"]
                if getattr(getattr(orchestrator, "memory_manager", None), "scope", None):
                    orchestrator.memory_manager.scope.presentation_id = created["id"]
            except Exception as error:
                LOGGER.warning("[%s] project persistence failed; session continues: %s", session.session_id, error)

        @staticmethod
        def _is_guest_mode(auth_state: dict) -> bool:
            return not bool(auth_state.get("authenticated"))

        @staticmethod
        def _guest_quota_key(auth_state: dict, session_id: str = "") -> str:
            guest_id = auth_state.get("guest_id")
            if guest_id:
                return f"guest:{guest_id}"
            if session_id:
                return f"anon:{session_id}"
            return "anon:default"

        def _guest_quota_info(self, auth_state: dict, session_id: str = "") -> dict:
            if not self._is_guest_mode(auth_state):
                return {
                    "is_guest": False,
                    "memory_enabled": True,
                    "guest_export_limit": None,
                    "guest_exports_used": 0,
                    "guest_exports_remaining": None,
                }
            key = self._guest_quota_key(auth_state, session_id)
            cookie_used = int(auth_state.get("guest_exports_used", 0) or 0)
            with guest_export_lock:
                server_used = guest_export_counts.get(key, 0)
                used = max(server_used, cookie_used)
                if used > server_used:
                    guest_export_counts[key] = used
            return {
                "is_guest": True,
                "memory_enabled": False,
                "guest_export_limit": GUEST_EXPORT_LIMIT,
                "guest_exports_used": used,
                "guest_exports_remaining": max(0, GUEST_EXPORT_LIMIT - used),
            }

        def _consume_guest_export(self, auth_state: dict, session_id: str = "") -> tuple[bool, dict, list[str]]:
            if not self._is_guest_mode(auth_state):
                return True, self._guest_quota_info(auth_state, session_id), []
            key = self._guest_quota_key(auth_state, session_id)
            cookie_used = int(auth_state.get("guest_exports_used", 0) or 0)
            with guest_export_lock:
                used = max(guest_export_counts.get(key, 0), cookie_used)
                if used >= GUEST_EXPORT_LIMIT:
                    return False, {
                        "is_guest": True,
                        "memory_enabled": False,
                        "guest_export_limit": GUEST_EXPORT_LIMIT,
                        "guest_exports_used": used,
                        "guest_exports_remaining": 0,
                    }, []
                next_used = used + 1
                guest_export_counts[key] = next_used
            quota_cookie = auth.format_cookie(
                GUEST_QUOTA_COOKIE,
                auth.create_guest_quota_token(next_used),
                max_age=AUTH_SESSION_TTL_DAYS * 86400,
                secure=self._is_https(),
            )
            return True, {
                "is_guest": True,
                "memory_enabled": False,
                "guest_export_limit": GUEST_EXPORT_LIMIT,
                "guest_exports_used": next_used,
                "guest_exports_remaining": max(0, GUEST_EXPORT_LIMIT - next_used),
            }, [quota_cookie]

        def _reject_guest_memory(self) -> None:
            payload = failure(
                "auth",
                "Saved projects and memory are disabled in Guest mode. Sign in to save presentations.",
                retryable=False,
            )
            payload["error"]["code"] = "guest_memory_disabled"
            payload["memory_enabled"] = False
            self.send_json(payload, HTTPStatus.FORBIDDEN)

        def _reject_guest_export_limit(self, quota_info: dict) -> None:
            payload = failure(
                "auth",
                f"Guest export limit reached ({GUEST_EXPORT_LIMIT}/{GUEST_EXPORT_LIMIT}). Sign in to unlock unlimited exports.",
                retryable=False,
            )
            payload["error"]["code"] = "guest_export_limit"
            payload.update(quota_info)
            self.send_json(payload, HTTPStatus.FORBIDDEN)

        @staticmethod
        def _effective_user_id(auth_state: dict) -> str:
            if auth_state["authenticated"] and auth_state.get("user"):
                return auth_state["user"]["id"]
            guest_id = auth_state.get("guest_id")
            if guest_id:
                return f"guest:{guest_id}"
            return "guest-temp"

        def _cors_origin(self) -> str:
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if not origin:
                return ""
            allowed = {item for item in (*CORS_ALLOWED_ORIGINS, FRONTEND_URL) if item}
            return origin if origin in allowed else ""

        def _write_cors_headers(self, origin: str | None = None) -> None:
            resolved = origin if origin is not None else self._cors_origin()
            if resolved:
                self.send_header("Access-Control-Allow-Origin", resolved)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Vary", "Origin")

        def _is_https(self) -> bool:
            forwarded = (self.headers.get("X-Forwarded-Proto") or "").lower()
            return (
                forwarded == "https"
                or GOOGLE_REDIRECT_URI.startswith("https://")
                or PUBLIC_BASE_URL.startswith("https://")
            )

        def _require_api_auth(self, auth_state: dict) -> bool:
            if auth.auth_required and not auth_state["authenticated"]:
                self.send_json(failure("auth", "Authentication required. Sign in at /login.", retryable=False), HTTPStatus.UNAUTHORIZED)
                return False
            return True

        def _drain_body(self) -> None:
            raw_length = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_length)
            except ValueError:
                return
            if 0 < length <= MAX_JSON_BODY_BYTES:
                self.rfile.read(length)

        def _send_redirect(self, location: str, cookies: list[str] | None = None) -> None:
            target = location
            if FRONTEND_URL and target.startswith("/") and not target.startswith("/auth/"):
                target = f"{FRONTEND_URL}{target}"
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self._write_cors_headers()
            for cookie in cookies or []:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_export_download(
            self,
            content: bytes,
            content_type: str,
            filename: str,
            quota_info: dict,
            quota_cookies: list[str],
        ) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", f"attachment; filename={filename}")
            self.send_header("Cache-Control", "no-store")
            if quota_info.get("is_guest"):
                self.send_header("X-Guest-Exports-Remaining", str(quota_info["guest_exports_remaining"]))
                self.send_header("X-Guest-Exports-Used", str(quota_info["guest_exports_used"]))
            for cookie in quota_cookies:
                self.send_header("Set-Cookie", cookie)
            if self._cors_origin():
                self._write_cors_headers()
                self.send_header("Access-Control-Expose-Headers", "X-Guest-Exports-Remaining, X-Guest-Exports-Used")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _send_frontend_asset(
            self,
            file_path: Path,
            content_type: str,
            cache_control: str = "public, max-age=3600",
            extra_headers: dict | None = None,
        ) -> None:
            if not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache_control)
            self._write_cors_headers()
            self.send_header("Content-Length", str(len(content)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(content)

        def _send_html(self, file_path: Path) -> None:
            if not file_path.is_file():
                if FRONTEND_URL:
                    suffix = "/login" if file_path.name == "login.html" else "/"
                    self._send_redirect(f"{FRONTEND_URL}{suffix}")
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content = file_path.read_text(encoding="utf-8").encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self._write_cors_headers()
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _resolve_orchestrator(self, query: dict):
            session_ids = query.get("session_id", [])
            if not session_ids:
                return None
            return session_manager.get_orchestrator(session_ids[0])

        def read_json(self) -> dict:
            raw_length = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_length)
            except ValueError as error:
                raise ValueError("Invalid Content-Length header") from error
            if length < 0:
                raise ValueError("Negative Content-Length header")
            if length > MAX_JSON_BODY_BYTES:
                raise RequestTooLargeError("Payload exceeds limit")
            if length == 0:
                return {}
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("JSON request body must be an object")
            return data

        def send_json(self, data: dict, status: HTTPStatus = HTTPStatus.OK, cookies: list[str] | None = None, extra_headers: dict[str, str] | None = None) -> None:
            content = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self._write_cors_headers()
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            for cookie in cookies or []:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, _format, *_args):
            return

    return CommunicationHandler
