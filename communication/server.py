"""HTTP boundary between microphone transcription and the presentation pipeline."""

import importlib.util
import json
import logging
import shutil
from copy import deepcopy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlparse

from auth import AUTH_SESSION_TTL_DAYS, AuthManager, GUEST_COOKIE, OAUTH_STATE_COOKIE, SESSION_COOKIE
from communication.events import TranscriptEvent
from config import CF_WORKER_URL, DATABASE_URL, DEEPSEEK_API_KEY, FFMPEG_PATH, GEMINI_API_KEY, GOOGLE_REDIRECT_URI, HF_TOKEN, HF_VIDEO_SPACE, POLLINATIONS_API_KEY, PPT_MASTER_ROOT, PRESENTATION_PORT, SARVAM_API_KEY, SARVAM_STT_MODEL, VIDEO_ENABLED
from communication.sarvam_realtime import SarvamRealtimeBridge
from multimedia.providers.sarvam_stt import transcribe_audio
from multimedia.video_renderer import resolve_ffmpeg_executable
from presentation_generator.ppt_master_adapter import PptMasterAdapter
from presentation_context import normalize_output_language
from reliability import failure
from rendering import render_presentation
from session import session_summary

STATIC_DIR = Path(__file__).with_name("static")
LOGGER = logging.getLogger(__name__)
MAX_JSON_BODY_BYTES = 1_048_576


class RequestTooLargeError(ValueError):
    """Raised when an incoming JSON payload exceeds MAX_JSON_BODY_BYTES."""


def ppt_master_status() -> str:
    if not PPT_MASTER_ROOT:
        return "unconfigured"
    adapter = PptMasterAdapter(PPT_MASTER_ROOT, "")
    return "ready" if adapter.scripts.is_dir() else "unavailable"


def start_communication_server(session_manager, host: str = "127.0.0.1", port: int = PRESENTATION_PORT, block: bool = True, auth_manager: AuthManager | None = None):
    """Serve the microphone transcription client and presentation pipeline."""
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY is missing. Add it to .env before starting the application.")

    auth = auth_manager or AuthManager()
    realtime_bridge = SarvamRealtimeBridge() if SARVAM_API_KEY else None
    if realtime_bridge and not realtime_bridge.start():
        realtime_bridge = None
    server = ThreadingHTTPServer((host, port), make_request_handler(session_manager, realtime_bridge, auth))
    server.sarvam_realtime_bridge = realtime_bridge
    server.auth_manager = auth
    LOGGER.info("Presentation server listening on http://%s:%s", host, port)
    if block:
        server.serve_forever()
    return server


def make_request_handler(session_manager, realtime_bridge=None, auth_manager: AuthManager | None = None):
    """Create a handler with access to the session-scoped presentation pipeline."""
    auth = auth_manager or AuthManager()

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
                self.send_json({
                    "status": "degraded" if core_degraded else "healthy",
                    "backend": "healthy",
                    "neon": memory_status,
                    "database_configured": bool(DATABASE_URL),
                    "deepseek_configuration": "healthy" if DEEPSEEK_API_KEY else "unavailable",
                    "speech_recognition": "sarvam-realtime" if realtime_bridge and realtime_bridge.available else "sarvam" if SARVAM_API_KEY else "browser",
                    "speech_recognition_model": SARVAM_STT_MODEL if SARVAM_API_KEY else None,
                    "speech_recognition_websocket": f"ws://127.0.0.1:{realtime_bridge.port}" if realtime_bridge and realtime_bridge.available else None,
                    "ppt_master": ppt_status,
                    "auth": {
                        "google_configured": auth.google_configured,
                        "auth_required": auth.auth_required,
                        "database_backed": auth.database_backed,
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
                self.send_json(auth.status_payload(auth_state), extra_headers={"Cache-Control": "no-store"})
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
                set_cookies = [
                    auth.format_cookie(SESSION_COOKIE, session_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=https),
                    auth.format_cookie(OAUTH_STATE_COOKIE, "", max_age=0, secure=https),
                    auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                ]
                self._send_redirect("/", cookies=set_cookies)
                return

            if path == "/auth/logout":
                auth.logout(self.headers.get("Cookie"))
                https = self._is_https()
                self._send_redirect(
                    "/login",
                    cookies=[
                        auth.format_cookie(SESSION_COOKIE, "", max_age=0, secure=https),
                        auth.format_cookie(GUEST_COOKIE, "", max_age=0, secure=https),
                    ],
                )
                return

            if path == "/presentation/media":
                if not self._require_api_auth(auth_state):
                    return
                orchestrator = self._resolve_orchestrator(query)
                if not orchestrator:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                scene_ids = query.get("scene_id", [])
                if not scene_ids:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                image_path = orchestrator.live_imagery.scene_image_map().get(scene_ids[0])
                if not image_path:
                    image_path = orchestrator.multimedia_manager.scene_image_map().get(scene_ids[0])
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
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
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
                content = Path(artifact).read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.presentationml.presentation")
                self.send_header("Content-Disposition", "attachment; filename=presentation.pptx")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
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
                content = Path(artifact).read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", "attachment; filename=presentation.mp4")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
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
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                }.get(asset.suffix.lower(), "application/octet-stream")
                content = asset.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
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
                    if auth.auth_required:
                        self.send_json(failure("auth", "Guest access is disabled when authentication is required", retryable=False), HTTPStatus.FORBIDDEN)
                        return
                    guest_token = auth.create_guest_token()
                    cookie = auth.format_cookie(GUEST_COOKIE, guest_token, max_age=AUTH_SESSION_TTL_DAYS * 86400, secure=self._is_https())
                    self.send_json({"ok": True, "guest": True, "redirect": "/"}, cookies=[cookie])
                    return

                if path == "/auth/logout":
                    auth.logout(self.headers.get("Cookie"))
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
                        return
                    if not SARVAM_API_KEY:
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

                if path == "/session":
                    if not self._require_api_auth(auth_state):
                        return
                    user_id = auth_state["user"]["id"] if auth_state["authenticated"] else None
                    session = session_manager.create(user_id=user_id)
                    orchestrator = session_manager.get_orchestrator(session.session_id)
                    output_language = data.get("output_language")
                    if output_language:
                        orchestrator.presentation_state.setdefault("metadata", {})["output_language"] = normalize_output_language(output_language)
                    presentation = render_presentation(
                        orchestrator.presentation_state,
                        session_id=session.session_id,
                    )
                    self.send_json({
                        "session_id": session.session_id,
                        "session": session_summary(session),
                        "presentation": presentation,
                    })
                    return

                if path == "/session/disconnect":
                    session_id = data.get("session_id")
                    if session_id:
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
                    self.send_json(result, HTTPStatus.OK if result.get("success") else HTTPStatus.BAD_REQUEST)
                    return

                if path == "/presentation/video/generate":
                    if not self._require_api_auth(auth_state):
                        return
                    session_id = data.get("session_id")
                    orchestrator = session_manager.get_orchestrator(session_id) if session_id else None
                    if not orchestrator:
                        self.send_json(failure("session", "Unknown session_id"), HTTPStatus.NOT_FOUND)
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
                        session.execution_metadata["last_result"] = {
                            "planned": result.get("planned"),
                            "success": result.get("success", True),
                            "reason": result.get("reason", ""),
                            "correlation_id": result.get("correlation_id"),
                            "scene_updated": result.get("scene_updated"),
                        }
                    self.send_json({
                        "success": result.get("success", True),
                        "planned": result["planned"],
                        "reason": result.get("reason", ""),
                        "correlation_id": event.event_id,
                        "session_id": session_id,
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

        def _is_https(self) -> bool:
            forwarded = (self.headers.get("X-Forwarded-Proto") or "").lower()
            return forwarded == "https" or GOOGLE_REDIRECT_URI.startswith("https://")

        def _require_api_auth(self, auth_state: dict) -> bool:
            if auth.auth_required and not auth_state["authenticated"]:
                self.send_json(failure("auth", "Authentication required. Sign in with Google at /login.", retryable=False), HTTPStatus.UNAUTHORIZED)
                return False
            return True

        def _send_redirect(self, location: str, cookies: list[str] | None = None) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            for cookie in cookies or []:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_html(self, file_path: Path) -> None:
            content = file_path.read_text(encoding="utf-8").encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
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
