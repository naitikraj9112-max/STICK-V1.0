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
    static_dir = Path(__file__).resolve().parents[2] / "frontend"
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
             patch("memory.repository.DATABASE_URL", ""), \
             patch("presentation_generator.generator.PPT_MASTER_ROOT", ""), \
             patch("multimedia.live_imagery.configured_image_provider", return_value=None):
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


def test_delete_slide_updates_state_exports_and_saved_project(tmp_path):
    from presentation_generator.models import GenerationResult

    with patch("presentation_generator.generator.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("multimedia.workspace.PRESENTATION_ARTIFACT_DIR", tmp_path):
        session_manager = SessionManager()
        _wire_local_orchestrators(session_manager)
        auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="delete-slide-secret")
        project_manager = ProjectManager(repository=InMemoryProjectRepository())

        with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
             patch("communication.server.SARVAM_API_KEY", ""), \
             patch("memory.repository.DATABASE_URL", ""), \
             patch("multimedia.live_imagery.configured_image_provider", return_value=None):
            server = start_communication_server(
                session_manager,
                host="127.0.0.1",
                port=18021,
                block=False,
                auth_manager=auth_manager,
                project_manager=project_manager,
            )
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def req(method, path, body=None, cookie=None):
                    conn = HTTPConnection("127.0.0.1", 18021, timeout=10)
                    try:
                        headers = {}
                        payload = None
                        if body is not None:
                            payload = json.dumps(body).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        if cookie:
                            headers["Cookie"] = cookie
                        conn.request(method, path, body=payload, headers=headers)
                        resp = conn.getresponse()
                        raw = json.loads(resp.read().decode("utf-8"))
                        return resp.status, raw, _extract_cookies(resp)
                    finally:
                        conn.close()

                st, _, cookies = req("POST", "/auth/signup", {"name": "Naitik", "email": "del@stick.ai", "password": "Password123!"})
                assert st == 200
                cookie = f"{SESSION_COOKIE}={cookies[SESSION_COOKIE]}"

                st, created, _ = req("POST", "/projects", {"create_session": True}, cookie=cookie)
                assert st == 201
                proj_id = created["project"]["id"]
                sess_id = created["session_id"]

                # Create 2 slides: Slide 1 (cover -> hero replacement), Slide 2 (new scene)
                st, _, _ = req("POST", "/transcript", {"session_id": sess_id, "transcript": "Opening overview of clean energy", "is_final": True, "event_id": "d1"}, cookie=cookie)
                assert st == 200
                orch = session_manager.get_orchestrator(sess_id)
                slide_1_id = orch.presentation_state["current_scene"]["id"]

                # Simulate time gap & second slide
                from time import monotonic
                orch.presentation_state["current_scene"]["created_at"] = "2020-01-01T00:00:00+00:00"
                st, _, _ = req("POST", "/transcript", {"session_id": sess_id, "transcript": "Now let us examine the market problem and challenges", "is_final": True, "event_id": "d2"}, cookie=cookie)
                assert st == 200
                slide_2_id = orch.presentation_state["current_scene"]["id"]
                assert slide_2_id != slide_1_id
                assert len(orch.presentation_state["completed_scenes"]) == 1

                # Create fake PPTX artifact & cached imagery entry
                orch.presentation_generator.session_artifact_dir.mkdir(parents=True, exist_ok=True)
                pptx_file = orch.presentation_generator.session_artifact_dir / "presentation.pptx"
                pptx_file.write_bytes(b"PK\x03\x04fake-pptx")
                orch.presentation_generator._set(GenerationResult(status="ready", scene_id=slide_2_id, artifact_path=str(pptx_file)))
                with orch.live_imagery._lock:
                    orch.live_imagery._paths[slide_1_id] = "fake1.png"
                    orch.live_imagery._status[slide_1_id] = "ready"

                # Cover & unknown slide rejections
                st, _, _ = req("POST", "/scene/delete", {"session_id": sess_id, "scene_id": "stick-cover"}, cookie=cookie)
                assert st == 400
                st, _, _ = req("POST", "/scene/delete", {"session_id": sess_id, "scene_id": "nonexistent"}, cookie=cookie)
                assert st == 404

                # Delete completed Slide 1 -> Slide 2 remains and project persists slide_count=1
                st, del1, _ = req("POST", "/scene/delete", {"session_id": sess_id, "scene_id": slide_1_id}, cookie=cookie)
                assert st == 200
                assert del1["deleted"] is True
                assert del1["remaining_count"] == 1
                assert slide_1_id not in orch.live_imagery.scene_image_map()
                assert del1["presentation"]["current_scene"]["id"] == slide_2_id
                assert del1["presentation"]["completed_scenes"] == []

                st, proj_after_1, _ = req("GET", f"/projects/{proj_id}", cookie=cookie)
                assert st == 200
                assert proj_after_1["project"]["slide_count"] == 1

                # Delete active Slide 2 -> deck resets cleanly to Stick cover & clears PPTX artifact
                st, del2, _ = req("POST", "/scene/delete", {"session_id": sess_id, "scene_id": slide_2_id}, cookie=cookie)
                assert st == 200
                assert del2["deleted"] is True
                assert del2["remaining_count"] == 0
                assert del2["presentation"]["current_scene"]["component"] == "CoverScene"
                assert del2["presentation"]["generation"]["status"] == "idle"
                assert not pptx_file.exists()

                st, proj_after_2, _ = req("GET", f"/projects/{proj_id}", cookie=cookie)
                assert st == 200
                assert proj_after_2["project"]["slide_count"] == 0
            finally:
                server.shutdown()
                server.server_close()


def test_frontend_exposes_slide_delete_controls():
    index_html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="stage-delete-btn"' in index_html
    assert "slide-thumb-delete" in index_html
    assert "confirmAndDeleteSlide" in index_html
    assert '"/scene/delete"' in index_html


def test_frontend_exposes_flow_studio_and_command_dock():
    static_dir = Path(__file__).resolve().parents[2] / "frontend"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    login_html = (static_dir / "login.html").read_text(encoding="utf-8")

    # Monochrome Google Flow obsidian/alabaster palettes + black CTAs
    assert "#000000" in index_html
    assert "#f6f6f4" in index_html
    assert "#000000" in login_html
    assert "#f6f6f4" in login_html

    # Flow Studio workspace elements & slide-over Inspector drawer
    assert "flow-command-dock" in index_html
    assert "flow-command-capsule" in index_html
    assert 'id="director-backdrop"' in index_html
    assert 'id="director-drawer-btn"' in index_html
    assert 'id="director-close-btn"' in index_html
    assert 'id="stage-prev-btn"' in index_html
    assert 'id="stage-next-btn"' in index_html
    assert 'id="header-export-btn"' in index_html
    assert "openDirectorDrawer" in index_html
    assert "closeDirectorDrawer" in index_html
    assert 'switchView("projects", true)' in index_html


def test_frontend_exposes_demo_banner_sound_effects_and_export_popup():
    static_dir = Path(__file__).resolve().parents[2] / "frontend"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    login_html = (static_dir / "login.html").read_text(encoding="utf-8")

    expected_notice = "This is a demo deployment currently working on free models — results may vary."
    for html_text in (index_html, login_html):
        assert 'id="demo-banner"' in html_text
        assert expected_notice in html_text

    # Web Audio sound effects for start, stop, and export readiness
    assert "playStickSound" in index_html
    assert 'playStickSound("start")' in index_html
    assert 'playStickSound("stop")' in index_html
    assert 'playStickSound("ready")' in index_html

    # Export-ready popup for PPTX and Video
    assert 'id="export-ready-popup"' in index_html
    assert 'id="export-popup-pptx-btn"' in index_html
    assert 'id="export-popup-video-btn"' in index_html
    assert 'id="export-popup-gen-video-btn"' in index_html
    assert "evaluateExportReadyPopup" in index_html


def test_env_example_readme_and_openai_priority_config():
    import os
    import runpy

    root_dir = Path(__file__).resolve().parents[2]
    env_example = (root_dir / ".env.example").read_text(encoding="utf-8")
    readme = (root_dir / "README.md").read_text(encoding="utf-8")

    # Provider priority ordering in .env.example: OpenAI -> Gemini -> Pollinations & Cloudflare -> Hugging Face
    idx_openai = env_example.index("OPENAI_API_KEY=")
    idx_gemini = env_example.index("GEMINI_API_KEY=")
    idx_poll = env_example.index("POLLINATIONS_API_KEY=")
    idx_cf = env_example.index("CF_WORKER_URL=")
    idx_hf = env_example.index("HF_TOKEN=")
    assert idx_openai < idx_gemini < idx_poll < idx_cf < idx_hf

    # README includes Pollinations and Cloudflare free key setup guides
    assert "enter.pollinations.ai" in readme
    assert "dash.cloudflare.com" in readme
    assert "CF_WORKER_URL" in readme
    assert "OPENAI_API_KEY" in readme

    config_path = str(root_dir / "backend" / "config.py")
    with patch("dotenv.load_dotenv"), patch.dict(
        os.environ,
        {"OPENAI_API_KEY": "sk-openai-test", "DEEPSEEK_API_KEY": "sk-deepseek-test", "OPENAI_MODEL": "", "OPENAI_BASE_URL": ""},
        clear=False,
    ):
        ns = runpy.run_path(config_path)
        assert ns["DEEPSEEK_API_KEY"] == "sk-openai-test"
        assert ns["DEEPSEEK_MODEL"] == "gpt-4o-mini"
        assert ns["DEEPSEEK_BASE_URL"] == "https://api.openai.com/v1"

    with patch("dotenv.load_dotenv"), patch.dict(
        os.environ,
        {"OPENAI_API_KEY": "", "DEEPSEEK_API_KEY": "sk-deepseek-only", "DEEPSEEK_MODEL": "", "DEEPSEEK_BASE_URL": ""},
        clear=False,
    ):
        ns = runpy.run_path(config_path)
        assert ns["DEEPSEEK_API_KEY"] == "sk-deepseek-only"
        assert ns["DEEPSEEK_MODEL"] == "deepseek-chat"
        assert ns["DEEPSEEK_BASE_URL"] == "https://api.deepseek.com"


def test_guest_mode_temporary_no_memory_three_export_limit_and_cleanup(tmp_path):
    from auth import GUEST_COOKIE, GUEST_QUOTA_COOKIE
    from memory.repository import UnavailableMemoryRepository
    from multimedia.models import VideoGenerationResult
    from presentation_generator.models import GenerationResult

    with patch("session_manager.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("multimedia.workspace.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.generator.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.scene_images.PRESENTATION_ARTIFACT_DIR", tmp_path):
        session_manager = SessionManager()
        _wire_local_orchestrators(session_manager)
        auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="guest-limit-secret")
        project_manager = ProjectManager(repository=InMemoryProjectRepository())

        # Seed a legacy local-user file and an authenticated user's deck, verify scoped cleanup
        project_manager.create_project(user_id="local-user", title="Stale Guest Deck")
        keep_auth = project_manager.create_project(user_id="real-auth-user", title="Real Saved Deck")
        assert len(project_manager.list_projects("local-user")) == 1
        assert project_manager.delete_user_projects("local-user") == 1
        assert project_manager.list_projects("local-user") == []
        assert len(project_manager.list_projects("real-auth-user")) == 1
        assert project_manager.list_projects("real-auth-user")[0]["id"] == keep_auth["id"]

        with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
             patch("communication.server.SARVAM_API_KEY", ""), \
             patch("memory.repository.DATABASE_URL", ""), \
             patch("presentation_generator.generator.PPT_MASTER_ROOT", ""), \
             patch("multimedia.live_imagery.configured_image_provider", return_value=None):
            server = start_communication_server(
                session_manager,
                host="127.0.0.1",
                port=18022,
                block=False,
                auth_manager=auth_manager,
                project_manager=project_manager,
            )
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                cookie_jar: dict[str, str] = {}

                def req(method, path, body=None, parse_json=True):
                    conn = HTTPConnection("127.0.0.1", 18022, timeout=8)
                    headers = {}
                    payload = None
                    if body is not None:
                        payload = json.dumps(body).encode("utf-8")
                        headers["Content-Type"] = "application/json"
                    if cookie_jar:
                        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_jar.items())
                    conn.request(method, path, body=payload, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    for hdr in resp.headers.get_all("Set-Cookie") or []:
                        jar = SimpleCookie()
                        jar.load(hdr)
                        for name, morsel in jar.items():
                            if morsel["max-age"] == "0" or morsel.value == "":
                                cookie_jar.pop(name, None)
                            else:
                                cookie_jar[name] = morsel.value
                    parsed = json.loads(raw.decode("utf-8")) if (parse_json and raw) else raw
                    return resp.status, parsed, resp.headers

                # 1. Enter guest mode -> 3 exports left, memory disabled
                st, guest_body, _ = req("POST", "/auth/guest", {})
                assert st == 200
                assert GUEST_COOKIE in cookie_jar
                assert guest_body["guest_export_limit"] == 3
                assert guest_body["guest_exports_remaining"] == 3
                assert guest_body["memory_enabled"] is False

                st, me_body, _ = req("GET", "/auth/me")
                assert st == 200
                assert me_body["memory_enabled"] is False
                assert me_body["guest_export_limit"] == 3
                assert me_body["guest_exports_remaining"] == 3

                # 2. Projects memory is disabled in guest mode
                st, listed, _ = req("GET", "/projects")
                assert st == 200
                assert listed["projects"] == []
                assert listed["memory_enabled"] is False

                st, deny_create, _ = req("POST", "/projects", {"create_session": True})
                assert st == 403
                assert deny_create["error"]["code"] == "guest_memory_disabled"

                # 3. Create temporary session -> ephemereal, UnavailableMemoryRepository, never persisted
                st, sess_body, _ = req("POST", "/session", {"output_language": "en"})
                assert st == 200
                sess_id = sess_body["session_id"]
                assert sess_body["session"]["is_temporary"] is True
                assert sess_body["memory_enabled"] is False

                sess_obj = session_manager.get(sess_id)
                orch = session_manager.get_orchestrator(sess_id)
                assert sess_obj is not None and sess_obj.is_temporary is True
                assert isinstance(orch.memory_manager.repository, UnavailableMemoryRepository)

                st, tr_res, _ = req(
                    "POST",
                    "/transcript",
                    {
                        "session_id": sess_id,
                        "transcript": "Temporary guest pitch that will not persist to memory",
                        "is_final": True,
                        "event_id": "guest-tr-1",
                    },
                )
                assert st == 200
                assert tr_res["scene_updated"] is True
                assert tr_res["project_id"] is None
                assert project_manager.list_projects(sess_obj.user_id) == []

                # 4. Enforce 3-export cap across PPTX + MP4 downloads
                pptx_path = tmp_path / sess_id / "presentation.pptx"
                mp4_path = tmp_path / sess_id / "presentation.mp4"
                pptx_path.parent.mkdir(parents=True, exist_ok=True)
                pptx_path.write_bytes(b"PK\x03\x04guest-pptx")
                mp4_path.write_bytes(b"ftypmp42-guest")
                orch.presentation_generator.cancel_pending()
                orch.presentation_generator.last_result = GenerationResult(
                    status="ready",
                    scene_id=orch.presentation_state["current_scene"]["id"],
                    artifact_path=str(pptx_path),
                    message="Ready",
                )
                with orch.multimedia_manager._lock:
                    orch.multimedia_manager.last_result = VideoGenerationResult(
                        status="ready",
                        artifact_path=str(mp4_path),
                        message="Ready",
                    )

                st1, raw1, hdr1 = req("GET", f"/presentation/download?session_id={sess_id}", parse_json=False)
                assert st1 == 200 and raw1 == b"PK\x03\x04guest-pptx"
                assert hdr1.get("X-Guest-Exports-Remaining") == "2"
                assert GUEST_QUOTA_COOKIE in cookie_jar

                st2, raw2, hdr2 = req("GET", f"/presentation/download?session_id={sess_id}", parse_json=False)
                assert st2 == 200 and raw2 == b"PK\x03\x04guest-pptx"
                assert hdr2.get("X-Guest-Exports-Remaining") == "1"

                st3, raw3, hdr3 = req("GET", f"/presentation/video/download?session_id={sess_id}", parse_json=False)
                assert st3 == 200 and raw3 == b"ftypmp42-guest"
                assert hdr3.get("X-Guest-Exports-Remaining") == "0"

                # 4th export & video generate blocked cleanly with 403
                st4, deny4, _ = req("GET", f"/presentation/download?session_id={sess_id}")
                assert st4 == 403
                assert deny4["error"]["code"] == "guest_export_limit"
                assert deny4["guest_exports_remaining"] == 0

                st5, deny_vid, _ = req("POST", "/presentation/video/generate", {"session_id": sess_id})
                assert st5 == 403
                assert deny_vid["error"]["code"] == "guest_export_limit"

                # Re-entering guest mode preserves the quota cookie limit
                st_re, re_guest, _ = req("POST", "/auth/guest", {})
                assert st_re == 200
                assert re_guest["guest_exports_remaining"] == 0

                # 5. Temporary guest workspace folder cleans up on disconnect
                assert (tmp_path / sess_id).is_dir()
                st_dc, _, _ = req("POST", "/session/disconnect", {"session_id": sess_id})
                assert st_dc == 200
                assert not (tmp_path / sess_id).exists()

                # 6. Signing up unlocks full memory and unlimited exports
                st_up, _, _ = req(
                    "POST",
                    "/auth/signup",
                    {"name": "Upgraded User", "email": "upgrade@stick.ai", "password": "Password123!"},
                )
                assert st_up == 200
                assert GUEST_COOKIE not in cookie_jar
                assert GUEST_QUOTA_COOKIE not in cookie_jar

                st_me2, me2, _ = req("GET", "/auth/me")
                assert st_me2 == 200
                assert me2["memory_enabled"] is True
                assert me2["guest_export_limit"] is None

                # Frontend also documents guest temporary limit
                static_dir = Path(__file__).resolve().parents[2] / "frontend"
                login_html = (static_dir / "login.html").read_text(encoding="utf-8")
                index_html = (static_dir / "index.html").read_text(encoding="utf-8")
                assert "Temporary session" in login_html
                assert "guest_export_limit" in index_html
                assert "handleExportDownload" in index_html
            finally:
                server.shutdown()
                server.server_close()


def test_db_pool_reuses_connections_across_threads_and_flow_fonts():
    from db_pool import PostgresConnectionPool

    opened = []

    class FakeConn:
        closed = False
        broken = False
        autocommit = True

        def close(self):
            self.closed = True

    pool = PostgresConnectionPool("postgresql://fake/test", max_size=4)
    with patch.object(pool, "_open_conn", side_effect=lambda: opened.append(1) or FakeConn()):
        for _ in range(5):
            def _worker():
                pool.run_with_conn(lambda _conn: True)

            t = Thread(target=_worker)
            t.start()
            t.join()

    # Sequential HTTP request threads reuse the single pooled connection
    assert len(opened) == 1

    static_dir = Path(__file__).resolve().parents[2] / "frontend"
    for filename in ("login.html", "index.html"):
        html = (static_dir / filename).read_text(encoding="utf-8")
        assert "Plus Jakarta Sans" in html
        assert "Space Grotesk" not in html


def test_templates_presets_svg_export_and_live_theme_switching(tmp_path):
    from PIL import Image
    from communication import server as srv
    from multimedia.composer import VideoComposer
    from multimedia.workspace import MediaWorkspace
    from presentation_generator.export_scene import enrich_scenes_for_export
    from presentation_generator.svg_templates import build_scene_svg
    from presentation_themes import list_accent_swatches, list_template_presets, normalize_theme
    from session import new_presentation_state
    from session_manager import SessionManager

    presets = {item["id"]: item for item in list_template_presets()}
    for expected_id in ("student", "hackathon", "pitch", "research", "minimal"):
        assert expected_id in presets
        assert presets[expected_id]["recommended_for"].startswith("Recommended")
    swatches = {s["id"] for s in list_accent_swatches()}
    assert {"emerald", "sky", "violet", "indigo", "ember", "noir"}.issubset(swatches)

    hackathon = normalize_theme({"template_id": "hackathon"})
    assert hackathon["mode"] == "dark"
    assert hackathon["accent"] == "sky"
    assert hackathon["colors"]["bg"] == "#070B14"

    state = new_presentation_state()
    state["theme"] = hackathon
    scene = {
        "id": "scene-1",
        "presentation_stage": "solution",
        "kind": "pipeline",
        "slide_index": 1,
        "slide_total": 1,
        "content": {
            "eyebrow": "Architecture",
            "title": "Edge Inference Pipeline",
            "subtitle": "Real-time multimodal deck builder.",
            "cards": ["Ingest", "Plan", "Render"],
            "card_items": [{"title": "Ingest"}, {"title": "Plan"}, {"title": "Render"}],
            "accent": "sky",
        },
    }
    state["current_scene"] = scene
    enriched = enrich_scenes_for_export(state)
    assert enriched[0]["theme"]["template_id"] == "hackathon"
    svg_hack = build_scene_svg(enriched[0])
    assert 'fill="#070B14"' in svg_hack
    assert 'fill="#38BDF8"' in svg_hack

    noir_dark = normalize_theme({"template_id": "minimal", "mode": "dark", "accent": "noir"})
    state["theme"] = noir_dark
    enriched_noir = enrich_scenes_for_export(state)
    svg_noir = build_scene_svg(enriched_noir[0])
    assert 'fill="#090A0D"' in svg_noir
    assert 'fill="#F8FAFC"' in svg_noir

    composer = VideoComposer(MediaWorkspace("tpl-test", artifact_dir=tmp_path))
    png_out = tmp_path / "hack_frame.png"
    rendered_path = composer._render_pil_slide(png_out, enriched[0])
    assert Path(rendered_path).is_file()
    with Image.open(rendered_path) as img:
        assert img.getpixel((0, 0)) == (56, 189, 248)
        assert img.getpixel((20, 20)) == (7, 11, 20)

    port = 18099
    with patch("session_manager.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("multimedia.workspace.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.generator.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("presentation_generator.scene_images.PRESENTATION_ARTIFACT_DIR", tmp_path), \
         patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("memory.repository.DATABASE_URL", ""):
        mgr = SessionManager()
        _wire_local_orchestrators(mgr)
        auth_mgr = AuthManager(repository=InMemoryAuthRepository(), secret="template-test-secret")
        proj_mgr = ProjectManager(repository=InMemoryProjectRepository())
        server = srv.start_communication_server(
            mgr,
            host="127.0.0.1",
            port=port,
            block=False,
            auth_manager=auth_mgr,
            project_manager=proj_mgr,
        )
        Thread(target=server.serve_forever, daemon=True).start()
        cookie_jar = {}
        try:
            def req(method, path, body=None):
                conn = HTTPConnection("127.0.0.1", port, timeout=10)
                headers = {}
                if cookie_jar:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_jar.items())
                payload = None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    payload = json.dumps(body).encode("utf-8")
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8")
                for hdr in resp.headers.get_all("Set-Cookie") or []:
                    jar = SimpleCookie()
                    jar.load(hdr)
                    for cname, morsel in jar.items():
                        if morsel["max-age"] == "0" or morsel.value == "":
                            cookie_jar.pop(cname, None)
                        else:
                            cookie_jar[cname] = morsel.value
                conn.close()
                return resp.status, (json.loads(raw) if raw else {})

            st, _ = req("POST", "/auth/signup", {
                "name": "Template Tester",
                "email": "templates@stick.ai",
                "password": "Password123!",
            })
            assert st == 200

            st_t, tpl_data = req("GET", "/templates")
            assert st_t == 200
            assert len(tpl_data["templates"]) == 5
            assert len(tpl_data["accents"]) >= 6

            st_c, created = req("POST", "/projects", {
                "title": "Hackathon Demo",
                "output_language": "en",
                "create_session": True,
                "theme": {"template_id": "hackathon", "mode": "dark", "accent": "sky"},
            })
            assert st_c == 201
            sess_id = created["session_id"]
            proj_id = created["project"]["id"]
            assert created["presentation"]["theme"]["template_id"] == "hackathon"

            st_s, tr_out = req("POST", "/transcript", {
                "session_id": sess_id,
                "transcript": "Our edge latency engine cuts inference latency in half.",
                "is_final": True,
                "event_id": "tpl-tr-1",
            })
            assert st_s == 200
            assert tr_out["scene_updated"] is True

            st_th, updated = req("POST", "/presentation/theme", {
                "session_id": sess_id,
                "theme": {"template_id": "student", "mode": "light", "accent": "emerald"},
            })
            assert st_th == 200
            assert updated["theme"]["template_id"] == "student"
            assert updated["theme"]["mode"] == "light"
            assert updated["theme"]["accent"] == "emerald"
            assert updated["presentation"]["current_scene"]["props"]["accent"] == "emerald"
            assert updated["presentation"]["current_scene"]["props"]["deck_theme"]["template_id"] == "student"

            st_res, resumed = req("POST", f"/projects/{proj_id}/resume", {})
            assert st_res == 200
            assert resumed["presentation"]["theme"]["template_id"] == "student"
            assert resumed["presentation"]["theme"]["accent"] == "emerald"
        finally:
            server.shutdown()
            server.server_close()

    static_dir = Path(__file__).resolve().parents[2] / "frontend"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    for marker in (
        'id="template-modal"',
        'id="header-template-btn"',
        'id="director-template-btn"',
        "openTemplateModal",
        "applyDeckTheme",
        "Student & Academic",
        "Hackathon Ready",
        "Startup Pitch",
        "Research & Technical",
        "Studio Minimal",
    ):
        assert marker in index_html


def test_separated_frontend_pwa_assets_cors_and_deployment_config():
    import config as cfg
    from communication import server as srv

    assert cfg.FRONTEND_DIR == cfg.ROOT_DIR / "frontend"
    assert cfg.PRESENTATION_ARTIFACT_DIR == cfg.ROOT_DIR / "artifacts"
    assert (cfg.FRONTEND_DIR / "manifest.webmanifest").is_file()
    assert (cfg.FRONTEND_DIR / "sw.js").is_file()
    assert (cfg.FRONTEND_DIR / "config.js").is_file()
    assert (cfg.FRONTEND_DIR / "icons" / "stick-logo.svg").is_file()

    auth_mgr = AuthManager(repository=InMemoryAuthRepository(), secret="deploy-test-secret")
    with patch("auth.GOOGLE_REDIRECT_URI", ""), \
         patch("auth.PUBLIC_BASE_URL", "https://stick.example.com"):
        assert auth_mgr.resolve_redirect_uri("evil.example") == "https://stick.example.com/auth/google/callback"

    with patch("auth.GOOGLE_REDIRECT_URI", ""), \
         patch("auth.PUBLIC_BASE_URL", ""), \
         patch("auth.CORS_ALLOWED_ORIGINS", ("https://app.stick.example",)):
        assert auth_mgr.resolve_redirect_uri("app.stick.example", "https") == "https://app.stick.example/auth/google/callback"
        assert auth_mgr.resolve_redirect_uri("evil.example", "https") == f"http://127.0.0.1:{cfg.PRESENTATION_PORT}/auth/google/callback"

    mgr = SessionManager()
    _wire_local_orchestrators(mgr)
    proj_mgr = ProjectManager(repository=InMemoryProjectRepository())
    port = 18098
    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("communication.server.CORS_ALLOWED_ORIGINS", ("https://stick-ui.vercel.app",)), \
         patch("memory.repository.DATABASE_URL", ""):
        server = srv.start_communication_server(
            mgr,
            host="127.0.0.1",
            port=port,
            block=False,
            auth_manager=auth_mgr,
            project_manager=proj_mgr,
        )
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/manifest.webmanifest")
            r_man = conn.getresponse()
            manifest_body = r_man.read().decode("utf-8")
            assert r_man.status == 200
            assert "application/manifest+json" in (r_man.getheader("Content-Type") or "")
            assert json.loads(manifest_body)["short_name"] == "Stick"

            conn.request("GET", "/sw.js")
            r_sw = conn.getresponse()
            sw_body = r_sw.read().decode("utf-8")
            assert r_sw.status == 200
            assert r_sw.getheader("Service-Worker-Allowed") == "/"
            assert "PRECACHE_ASSETS" in sw_body

            conn.request("GET", "/static/icons/stick-logo.svg")
            r_icon = conn.getresponse()
            r_icon.read()
            assert r_icon.status == 200

            conn.request("OPTIONS", "/templates", headers={"Origin": "https://stick-ui.vercel.app"})
            r_opt = conn.getresponse()
            r_opt.read()
            assert r_opt.status == 204
            assert r_opt.getheader("Access-Control-Allow-Origin") == "https://stick-ui.vercel.app"
            assert r_opt.getheader("Access-Control-Allow-Credentials") == "true"

            conn.request("GET", "/health?quick=1", headers={"Origin": "https://stick-ui.vercel.app"})
            r_health = conn.getresponse()
            r_health.read()
            assert r_health.status == 200
            assert r_health.getheader("Access-Control-Allow-Origin") == "https://stick-ui.vercel.app"
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


def test_pwa_ios_android_install_and_mobile_optimizations():
    import config as cfg
    from PIL import Image

    frontend_dir = cfg.FRONTEND_DIR
    icons_dir = frontend_dir / "icons"

    expected_icons = {
        "icon-192.png": (192, 192),
        "icon-512.png": (512, 512),
        "icon-maskable-512.png": (512, 512),
        "apple-touch-icon.png": (180, 180),
    }
    for filename, expected_size in expected_icons.items():
        icon_path = icons_dir / filename
        assert icon_path.is_file(), f"Missing PWA icon {filename}"
        with Image.open(icon_path) as im:
            assert im.size == expected_size
            if filename == "apple-touch-icon.png":
                assert im.mode == "RGB"

    manifest = json.loads((frontend_dir / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert manifest["id"] == "/"
    assert any(i.get("sizes") == "192x192" and i.get("type") == "image/png" for i in manifest["icons"])
    assert any(
        i.get("sizes") == "512x512" and i.get("type") == "image/png" and i.get("purpose") == "any"
        for i in manifest["icons"]
    )
    assert any(
        i.get("sizes") == "512x512" and i.get("type") == "image/png" and i.get("purpose") == "maskable"
        for i in manifest["icons"]
    )

    sw_js = (frontend_dir / "sw.js").read_text(encoding="utf-8")
    assert "stick-static-v2" in sw_js
    assert "/static/offline.html" in sw_js
    assert "/static/pwa-install.js" in sw_js
    assert "/static/pwa-install.css" in sw_js
    assert "/apple-touch-icon.png" in sw_js
    assert 'event.request.mode === "navigate"' in sw_js

    offline_html = (frontend_dir / "offline.html").read_text(encoding="utf-8")
    assert "viewport-fit=cover" in offline_html
    assert "window.location.reload()" in offline_html

    pwa_js = (frontend_dir / "pwa-install.js").read_text(encoding="utf-8")
    assert "beforeinstallprompt" in pwa_js
    assert "Add to Home Screen" in pwa_js
    assert "Install Stick on iPhone & iPad" in pwa_js
    assert "Install Stick on Android" in pwa_js
    assert "syncThemeColor" in pwa_js

    pwa_css = (frontend_dir / "pwa-install.css").read_text(encoding="utf-8")
    assert "@media (min-width: 1025px) and (pointer: fine)" in pwa_css
    assert "env(safe-area-inset-bottom" in pwa_css

    for html_name in ("index.html", "login.html"):
        html_text = (frontend_dir / html_name).read_text(encoding="utf-8")
        assert "viewport-fit=cover" in html_text
        assert 'name="apple-mobile-web-app-capable" content="yes"' in html_text
        assert 'name="apple-mobile-web-app-status-bar-style" content="black-translucent"' in html_text
        assert 'href="/static/icons/apple-touch-icon.png"' in html_text
        assert 'href="/static/pwa-install.css"' in html_text
        assert 'src="/static/pwa-install.js"' in html_text
        assert "data-pwa-install-trigger" in html_text
        assert "env(safe-area-inset-top" in html_text
        assert "font-size: 16px !important;" in html_text

    index_html = (frontend_dir / "index.html").read_text(encoding="utf-8")
    assert "100dvh" in index_html
    assert "scroll-snap-type: x proximity" in index_html

    session_manager = SessionManager()
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="pwa-http-secret")
    project_manager = ProjectManager(repository=InMemoryProjectRepository())
    with patch("communication.server.SARVAM_API_KEY", ""), patch("memory.repository.DATABASE_URL", ""):
        server = start_communication_server(
            session_manager,
            host="127.0.0.1",
            port=0,
            block=False,
            auth_manager=auth_manager,
            project_manager=project_manager,
        )
        bound_port = server.server_address[1]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            checks = [
                ("/apple-touch-icon.png", "image/png"),
                ("/apple-touch-icon-precomposed.png", "image/png"),
                ("/static/icons/icon-192.png", "image/png"),
                ("/static/icons/icon-512.png", "image/png"),
                ("/static/icons/icon-maskable-512.png", "image/png"),
                ("/static/offline.html", "text/html"),
                ("/static/pwa-install.js", "javascript"),
                ("/static/pwa-install.css", "text/css"),
                ("/manifest.webmanifest", "application/manifest+json"),
                ("/sw.js", "javascript"),
            ]
            for route, expected_ct in checks:
                conn = HTTPConnection("127.0.0.1", bound_port, timeout=5)
                conn.request("GET", route)
                resp = conn.getresponse()
                body = resp.read()
                assert resp.status == 200, f"Unexpected status for {route}: {resp.status}"
                assert expected_ct in (resp.getheader("Content-Type") or "").lower(), route
                assert len(body) > 0
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
