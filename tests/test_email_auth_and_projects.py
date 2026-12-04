"""Unit and HTTP integration tests for email/Neon auth, saved projects memory, and frontend contracts."""

from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from auth import (
    AuthManager,
    AuthValidationError,
    EmailAlreadyExistsError,
    InMemoryAuthRepository,
    InvalidCredentialsError,
    SESSION_COOKIE,
)
from communication.server import start_communication_server
from critic import CriticDecision
from demo_memory import InMemoryRepository
from memory import MemoryManager
from orchestrator import PresentationOrchestrator
from presentation_cover import is_cover_scene
from presentation_generator import PresentationGenerator
from projects import InMemoryProjectRepository, ProjectManager
from semantic_detector import UpdateDecision
from session_manager import SessionManager


def _extract_cookies(response) -> dict[str, str]:
    jar = SimpleCookie()
    for header in response.headers.get_all("Set-Cookie") or []:
        jar.load(header)
    return {name: morsel.value for name, morsel in jar.items()}


class _LocalDetector:
    def detect(self, _previous, latest):
        words = latest.split()
        complete = len(words) >= 4
        return UpdateDecision(
            should_plan=complete,
            reason="local",
            approved_content=latest,
            update_type="completed_idea" if complete else "incomplete",
        )


class _LocalCritic:
    def review(self, _decision, _context):
        return CriticDecision(approved=True, reason="ok")


def _local_planner(transcript, state, **_kwargs):
    if is_cover_scene(state.get("current_scene")):
        return {
            "action": "replace",
            "kind": "hero",
            "title": " ".join(transcript.split()[:4]) or "Stick Project",
            "subtitle": transcript[:90],
            "cards": [],
            "metrics": [],
            "primary_idea": transcript[:100],
            "presentation_stage": "introduction",
        }
    return {
        "action": "start_new_scene",
        "kind": "cards",
        "title": "Next Section",
        "subtitle": transcript[:90],
        "cards": [transcript[:40]],
        "metrics": [],
        "primary_idea": transcript[:100],
        "presentation_stage": "solution",
    }


def _wire_local_orchestrators(manager: SessionManager) -> None:
    def _build_orchestrator(session):
        return PresentationOrchestrator(
            session_id=session.session_id,
            user_id=session.user_id,
            presentation_id=session.project_id or manager.presentation_id,
            planner=_local_planner,
            semantic_detector=_LocalDetector(),
            critic=_LocalCritic(),
            memory_manager=MemoryManager(
                repository=InMemoryRepository(),
                user_id=session.user_id,
                presentation_id=session.project_id or manager.presentation_id,
                session_id=session.session_id,
            ),
            presentation_generator=PresentationGenerator(session_id=session.session_id, adapter=None),
        )

    manager._build_orchestrator = _build_orchestrator  # type: ignore[method-assign]


def test_email_signup_login_validation_and_google_linking():
    repo = InMemoryAuthRepository()
    manager = AuthManager(repository=repo, secret="email-test-secret")

    with pytest.raises(AuthValidationError):
        manager.register_with_email("not-an-email", "StrongPass123", "Bad")

    with pytest.raises(AuthValidationError):
        manager.register_with_email("naitik@stick.ai", "short", "ShortPw")

    user, token = manager.register_with_email("Naitik@Stick.AI", "StrongPass123", "Naitik")
    assert user["email"] == "naitik@stick.ai"
    assert user["auth_provider"] == "email"

    resolved = manager.resolve_auth(f"{SESSION_COOKIE}={token}")
    assert resolved["authenticated"] is True
    assert resolved["user"]["id"] == user["id"]

    with pytest.raises(EmailAlreadyExistsError):
        manager.register_with_email("naitik@stick.ai", "AnotherPass123", "Dup")

    with pytest.raises(InvalidCredentialsError):
        manager.login_with_email("naitik@stick.ai", "WrongPassword")

    logged_user, login_token = manager.login_with_email("naitik@stick.ai", "StrongPass123")
    assert logged_user["id"] == user["id"]
    assert manager.resolve_auth(f"{SESSION_COOKIE}={login_token}")["authenticated"] is True

    # Google OAuth with the same verified email links seamlessly & keeps user ID
    with patch("auth.GOOGLE_CLIENT_ID", "cid"), patch("auth.GOOGLE_CLIENT_SECRET", "csec"):
        auth_url, state_cookie = manager.build_google_login("http://127.0.0.1:8001/auth/google/callback")
        from urllib.parse import parse_qs, urlparse

        state = parse_qs(urlparse(auth_url).query)["state"][0]
        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {"id_token": "id-1", "access_token": "acc-1"}
        info_resp = Mock(status_code=200)
        info_resp.json.return_value = {
            "aud": "cid",
            "sub": "sub-linked-1",
            "email": "naitik@stick.ai",
            "email_verified": "true",
            "name": "Naitik Google",
            "picture": "https://example.com/av.png",
        }
        with patch("auth.requests.post", return_value=token_resp), patch("auth.requests.get", return_value=info_resp):
            g_user, _ = manager.complete_google_callback("code-1", state, state_cookie)

        assert g_user["id"] == user["id"]
        assert g_user["auth_provider"] == "both"

        # Google-only account cannot be hijacked via /auth/signup or password login
        info_resp2 = Mock(status_code=200)
        info_resp2.json.return_value = {
            "aud": "cid",
            "sub": "sub-google-only",
            "email": "googleonly@stick.ai",
            "email_verified": "true",
            "name": "Google Only",
            "picture": "",
        }
        auth_url2, state_cookie2 = manager.build_google_login("http://127.0.0.1:8001/auth/google/callback")
        state2 = parse_qs(urlparse(auth_url2).query)["state"][0]
        with patch("auth.requests.post", return_value=token_resp), patch("auth.requests.get", return_value=info_resp2):
            manager.complete_google_callback("code-2", state2, state_cookie2)

        with pytest.raises(EmailAlreadyExistsError, match="Google Sign-In"):
            manager.register_with_email("googleonly@stick.ai", "StrongPass123", "Attacker")

        with pytest.raises(InvalidCredentialsError, match="Google Sign-In"):
            manager.login_with_email("googleonly@stick.ai", "StrongPass123")


def test_http_email_auth_and_projects_crud_resume_and_isolation():
    session_manager = SessionManager()
    _wire_local_orchestrators(session_manager)
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="proj-http-secret")
    project_manager = ProjectManager(repository=InMemoryProjectRepository())

    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("memory.repository.DATABASE_URL", ""):
        server = start_communication_server(
            session_manager,
            host="127.0.0.1",
            port=18017,
            block=False,
            auth_manager=auth_manager,
            project_manager=project_manager,
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def req(method, path, body=None, cookie=None):
                conn = HTTPConnection("127.0.0.1", 18017, timeout=6)
                headers = {}
                payload = None
                if body is not None:
                    payload = json.dumps(body).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                if cookie:
                    headers["Cookie"] = cookie
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {}), _extract_cookies(resp)

            # 1. User A signs up with email
            status, body, cookies_a = req(
                "POST",
                "/auth/signup",
                {"name": "Alice", "email": "alice@stick.ai", "password": "Password123!"},
            )
            assert status == 200
            assert body["ok"] is True
            cookie_a = f"{SESSION_COOKIE}={cookies_a[SESSION_COOKIE]}"

            # Duplicate email returns 409
            status_dup, _, _ = req(
                "POST",
                "/auth/signup",
                {"name": "Alice2", "email": "alice@stick.ai", "password": "Password123!"},
            )
            assert status_dup == 409

            # Wrong password returns 401
            status_bad, _, _ = req(
                "POST",
                "/auth/login",
                {"email": "alice@stick.ai", "password": "WrongPassword!"},
            )
            assert status_bad == 401

            # 2. Alice creates a new saved project + session
            status, created_proj, _ = req(
                "POST",
                "/projects",
                {"output_language": "en", "create_session": True},
                cookie=cookie_a,
            )
            assert status == 201
            proj_id = created_proj["project"]["id"]
            sess_id = created_proj["session_id"]

            # 3. Alice sends a transcript; progress auto-saves to project
            status, tr_res, _ = req(
                "POST",
                "/transcript",
                {
                    "session_id": sess_id,
                    "transcript": "Extract AI automates complex document intelligence",
                    "is_final": True,
                    "event_id": "tr-proj-1",
                },
                cookie=cookie_a,
            )
            assert status == 200
            assert tr_res["scene_updated"] is True
            assert tr_res["project_id"] == proj_id

            status, listed_a, _ = req("GET", "/projects", cookie=cookie_a)
            assert status == 200
            assert len(listed_a["projects"]) == 1
            assert listed_a["projects"][0]["slide_count"] == 1
            assert "Extract AI" in listed_a["projects"][0]["title"]

            # 4. Alice renames project; custom title sticks after more slides
            status, renamed, _ = req(
                "PATCH",
                f"/projects/{proj_id}",
                {"title": "Q4 Investor Pitch"},
                cookie=cookie_a,
            )
            assert status == 200
            assert renamed["project"]["title"] == "Q4 Investor Pitch"

            status, tr2_res, _ = req(
                "POST",
                "/transcript",
                {
                    "session_id": sess_id,
                    "transcript": "Our pipeline turns audio into slides instantly",
                    "is_final": True,
                    "event_id": "tr-proj-2",
                },
                cookie=cookie_a,
            )
            assert status == 200
            status, detail_a, _ = req("GET", f"/projects/{proj_id}", cookie=cookie_a)
            assert detail_a["project"]["title"] == "Q4 Investor Pitch"
            assert detail_a["project"]["slide_count"] == 2

            # 5. Simulate fresh server session: clear SessionManager maps and resume project
            session_manager._sessions.clear()
            session_manager._orchestrators.clear()
            status, resumed, _ = req("POST", f"/projects/{proj_id}/resume", {}, cookie=cookie_a)
            assert status == 200
            assert resumed["project_id"] == proj_id
            assert len(resumed["transcript_history"]) == 2
            assert len(resumed["presentation"]["completed_scenes"]) == 1
            assert resumed["presentation"]["current_scene"]["props"]["title"] == "Next Section"

            # 6. User B signs up -> completely isolated from Alice's projects
            status, _, cookies_b = req(
                "POST",
                "/auth/signup",
                {"name": "Bob", "email": "bob@stick.ai", "password": "BobPassword123!"},
            )
            assert status == 200
            cookie_b = f"{SESSION_COOKIE}={cookies_b[SESSION_COOKIE]}"

            status, listed_b, _ = req("GET", "/projects", cookie=cookie_b)
            assert status == 200
            assert listed_b["projects"] == []

            for m, p, b in [
                ("GET", f"/projects/{proj_id}", None),
                ("POST", f"/projects/{proj_id}/resume", {}),
                ("PATCH", f"/projects/{proj_id}", {"title": "Hijacked"}),
                ("DELETE", f"/projects/{proj_id}", None),
            ]:
                st, _, _ = req(m, p, b, cookie=cookie_b)
                assert st == 404

            # 7. Alice deletes her project
            status, del_res, _ = req("DELETE", f"/projects/{proj_id}", cookie=cookie_a)
            assert status == 200
            assert del_res["ok"] is True
            status_after, _, _ = req("GET", f"/projects/{proj_id}", cookie=cookie_a)
            assert status_after == 404
        finally:
            server.shutdown()
            server.server_close()


def test_local_project_fallback_persistence_across_restarts(tmp_path):
    store_file = tmp_path / "projects_fallback.json"
    mgr1 = ProjectManager(repository=InMemoryProjectRepository(persist_path=store_file))
    created = mgr1.create_project(user_id="local-user", title="Offline Deck")
    mgr1.save_progress(
        created["id"],
        "local-user",
        {
            "current_scene": {"id": "s1", "kind": "hero", "status": "editing", "content": {"title": "Persisted"}},
            "completed_scenes": [],
            "theme": {},
            "metadata": {"presentation_stage": "introduction"},
        },
        transcript_history=["Persisted transcript line"],
        session_id="sess-offline",
    )

    # Re-instantiate from disk as if server restarted without Neon
    mgr2 = ProjectManager(repository=InMemoryProjectRepository(persist_path=store_file))
    loaded = mgr2.get_project(created["id"], "local-user")
    assert loaded is not None
    assert loaded["title"] == "Offline Deck"
    assert loaded["slide_count"] == 1
    assert loaded["transcript_history"] == ["Persisted transcript line"]


def test_resume_project_restores_media_images_and_pptx_artifact(tmp_path):
    with patch("session_manager.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("multimedia.workspace.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.generator.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.scene_images.PRESENTATION_ARTIFACT_DIR", tmp_path):
        old_sess = "old-session-123"
        old_images = tmp_path / old_sess / "media" / "images"
        old_images.mkdir(parents=True, exist_ok=True)
        (old_images / "scene-abc.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        old_pptx = tmp_path / old_sess / "presentation.pptx"
        old_pptx.write_bytes(b"PK\x03\x04fake-pptx")

        manager = SessionManager()
        _wire_local_orchestrators(manager)
        state = {
            "current_scene": {
                "id": "scene-abc",
                "kind": "hero",
                "status": "editing",
                "content": {"title": "Space Deck", "subtitle": "Mars habitat"},
            },
            "completed_scenes": [],
            "theme": {},
            "metadata": {"presentation_stage": "introduction"},
        }
        resumed = manager.create(
            user_id="user-1",
            project_id="proj-1",
            presentation_state=state,
            transcript_history=["Build space deck"],
            source_session_id=old_sess,
        )
        orch = manager.get_orchestrator(resumed.session_id)
        assert "scene-abc" in orch.live_imagery.scene_image_map()
        assert orch.presentation_generator.status()["status"] == "ready"
        assert Path(orch.presentation_generator.status()["artifact_path"]).is_file()


def test_projects_require_auth_when_auth_required_enabled():
    session_manager = SessionManager()
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="strict-proj-secret")
    project_manager = ProjectManager(repository=InMemoryProjectRepository())

    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("auth.AUTH_REQUIRED", True):
        server = start_communication_server(
            session_manager,
            host="127.0.0.1",
            port=18018,
            block=False,
            auth_manager=auth_manager,
            project_manager=project_manager,
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", 18018, timeout=5)
            conn.request("GET", "/projects")
            r1 = conn.getresponse()
            r1.read()
            assert r1.status == 401

            conn.request("POST", "/projects", body=b"{}", headers={"Content-Type": "application/json"})
            r2 = conn.getresponse()
            r2.read()
            assert r2.status == 401
        finally:
            server.shutdown()
            server.server_close()


def test_frontend_glasshour_themes_webgl_and_auth_elements():
    static_dir = Path(__file__).resolve().parents[1] / "communication" / "static"
    login_html = (static_dir / "login.html").read_text(encoding="utf-8")
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")

    # Landing / Auth page assertions
    assert 'data-theme="dark"' in login_html
    assert 'data-theme="light"' in login_html
    assert "backdrop-filter" in login_html
    assert 'id="webgl-stage"' in login_html
    assert 'id="stick-loader"' in login_html
    assert "/static/stick-logo.svg" in login_html
    assert "/auth/signup" in login_html
    assert "/auth/login" in login_html
    assert "Already have an account?" in login_html
    assert "Continue with Google" in login_html
    assert "Continue as Guest" in login_html

    # Main studio workspace assertions + bugfix regressions
    assert 'data-theme="dark"' in index_html
    assert 'data-theme="light"' in index_html
    assert "backdrop-filter" in index_html
    assert "--border-hover" in index_html
    assert 'id="projects-view"' in index_html
    assert 'id="projects-grid"' in index_html
    assert 'id="project-tabs-list"' in index_html
    assert "/projects" in index_html
    assert "THINKING_MS" in index_html
    assert 'content: "";' in index_html
    assert "components[scene?.component] || HeroScene" in index_html
    assert "mat3(uModel)" not in login_html
    assert "INLINE_SVG_PATHS" in index_html
    assert 'id="header-project-title"' in index_html
    # Mobile drawer backdrop must be inside .app stacking context before .nav-sidebar
    assert index_html.index('<div class="app">') < index_html.index('id="sidebar-backdrop"') < index_html.index('id="nav-sidebar"')


def test_non_string_auth_payloads_return_400_not_500():
    session_manager = SessionManager()
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="type-test-secret")
    project_manager = ProjectManager(repository=InMemoryProjectRepository())

    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("memory.repository.DATABASE_URL", ""):
        server = start_communication_server(
            session_manager,
            host="127.0.0.1",
            port=18019,
            block=False,
            auth_manager=auth_manager,
            project_manager=project_manager,
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", 18019, timeout=5)
            for path, payload in [
                ("/auth/signup", {"email": 12345, "password": "Password123!", "name": "Num"}),
                ("/auth/signup", {"email": "ok@stick.ai", "password": "Password123!", "name": ["bad"]}),
                ("/auth/login", {"email": {"bad": 1}, "password": "Password123!"}),
            ]:
                conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 400
        finally:
            server.shutdown()
            server.server_close()


def test_saved_project_media_after_restart_and_disconnected_session_not_reused(tmp_path):
    with patch("session_manager.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("multimedia.workspace.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.generator.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.scene_images.PRESENTATION_ARTIFACT_DIR", tmp_path):
        session_manager = SessionManager()
        _wire_local_orchestrators(session_manager)
        auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="media-restart-secret")
        project_manager = ProjectManager(repository=InMemoryProjectRepository())

        with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
             patch("communication.server.SARVAM_API_KEY", ""), \
             patch("memory.repository.DATABASE_URL", ""):
            server = start_communication_server(
                session_manager,
                host="127.0.0.1",
                port=18020,
                block=False,
                auth_manager=auth_manager,
                project_manager=project_manager,
            )
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def req(method, path, body=None, cookie=None):
                    conn = HTTPConnection("127.0.0.1", 18020, timeout=5)
                    headers = {}
                    payload = None
                    if body is not None:
                        payload = json.dumps(body).encode("utf-8")
                        headers["Content-Type"] = "application/json"
                    if cookie:
                        headers["Cookie"] = cookie
                    conn.request(method, path, body=payload, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    return resp.status, raw, _extract_cookies(resp)

                st, _, cookies_a = req("POST", "/auth/signup", {"name": "Alice", "email": "a@stick.ai", "password": "Password123!"})
                assert st == 200
                cookie_a = f"{SESSION_COOKIE}={cookies_a[SESSION_COOKIE]}"

                st, _, cookies_b = req("POST", "/auth/signup", {"name": "Bob", "email": "b@stick.ai", "password": "Password123!"})
                assert st == 200
                cookie_b = f"{SESSION_COOKIE}={cookies_b[SESSION_COOKIE]}"

                st, created_raw, _ = req("POST", "/projects", {"create_session": True}, cookie=cookie_a)
                assert st == 201
                created = json.loads(created_raw.decode("utf-8"))
                proj_id = created["project"]["id"]
                sess_id = created["session_id"]

                st, _, _ = req(
                    "POST",
                    "/transcript",
                    {"session_id": sess_id, "transcript": "Stick captures live ideas as slides", "is_final": True, "event_id": "m1"},
                    cookie=cookie_a,
                )
                assert st == 200

                orch = session_manager.get_orchestrator(sess_id)
                scene_id = orch.presentation_state["current_scene"]["id"]
                img_path = tmp_path / sess_id / "media" / "images" / f"{scene_id}.png"
                img_path.parent.mkdir(parents=True, exist_ok=True)
                img_bytes = b"\x89PNG\r\n\x1a\nfakeimg"
                img_path.write_bytes(img_bytes)
                with orch.live_imagery._lock:
                    orch.live_imagery._paths[scene_id] = str(img_path)
                    orch.live_imagery._status[scene_id] = "ready"

                # GET /presentation syncs newly finished background image into saved project thumbnail
                st, _, _ = req("GET", f"/presentation?session_id={sess_id}", cookie=cookie_a)
                assert st == 200
                st, detail_raw, _ = req("GET", f"/projects/{proj_id}", cookie=cookie_a)
                assert st == 200
                detail = json.loads(detail_raw.decode("utf-8"))
                assert detail["project"]["thumbnail_scene"]["props"].get("hero_image_url")

                # Disconnect session (e.g. browser refresh) -> resume must mint fresh session, not reuse disconnected one
                req("POST", "/session/disconnect", {"session_id": sess_id}, cookie=cookie_a)
                assert session_manager.find_active_session_for_project(proj_id, detail["project"]["user_id"]) is None

                # Simulate server restart by clearing active sessions before checking old media URL
                session_manager._sessions.clear()
                session_manager._orchestrators.clear()

                st_a, media_a, _ = req("GET", f"/presentation/media?session_id={sess_id}&scene_id={scene_id}", cookie=cookie_a)
                assert st_a == 200
                assert media_a == img_bytes

                st_b, _, _ = req("GET", f"/presentation/media?session_id={sess_id}&scene_id={scene_id}", cookie=cookie_b)
                assert st_b == 404

                # Resume creates new session and restores image
                st_res, res_raw, _ = req("POST", f"/projects/{proj_id}/resume", {}, cookie=cookie_a)
                assert st_res == 200
                res_data = json.loads(res_raw.decode("utf-8"))
                assert res_data["session_id"] != sess_id
                assert res_data["presentation"]["current_scene"]["props"].get("hero_image_status") == "ready"
            finally:
                server.shutdown()
                server.server_close()
