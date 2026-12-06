"""Unit and HTTP integration tests for Google OAuth, login flow, and session isolation."""

from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
from threading import Thread
from urllib.parse import parse_qs, urlparse
from unittest.mock import Mock, patch

import pytest

from auth import AuthManager, GUEST_COOKIE, InMemoryAuthRepository, OAUTH_STATE_COOKIE, SESSION_COOKIE
from communication.server import start_communication_server
from session_manager import SessionManager


def _extract_cookies(response) -> dict[str, str]:
    jar = SimpleCookie()
    for header in response.headers.get_all("Set-Cookie") or []:
        jar.load(header)
    return {name: morsel.value for name, morsel in jar.items()}


def test_auth_manager_google_oauth_pkce_and_state_validation():
    repo = InMemoryAuthRepository()
    manager = AuthManager(repository=repo, secret="test-signing-secret")

    with patch("auth.GOOGLE_CLIENT_ID", "client-123"), patch("auth.GOOGLE_CLIENT_SECRET", "secret-456"):
        auth_url, state_cookie = manager.build_google_login("http://127.0.0.1:8001/auth/google/callback")
        parsed = urlparse(auth_url)
        params = parse_qs(parsed.query)
        assert parsed.netloc == "accounts.google.com"
        assert params["client_id"] == ["client-123"]
        assert params["code_challenge_method"] == ["S256"]
        state = params["state"][0]

        with pytest.raises(ValueError, match="OAuth state"):
            manager.complete_google_callback("auth-code", "wrong-state", state_cookie)

        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {"access_token": "acc-1", "id_token": "id-1"}
        info_resp = Mock(status_code=200)
        info_resp.json.return_value = {
            "aud": "client-123",
            "sub": "google-sub-1",
            "email": "naitik@example.com",
            "email_verified": "true",
            "name": "Naitik Raj",
            "picture": "https://example.com/avatar.png",
        }

        with patch("auth.requests.post", return_value=token_resp), patch("auth.requests.get", return_value=info_resp):
            user, session_token = manager.complete_google_callback("auth-code", state, state_cookie)

        assert user["email"] == "naitik@example.com"
        assert user["name"] == "Naitik Raj"

        resolved = manager.resolve_auth(f"{SESSION_COOKIE}={session_token}")
        assert resolved["authenticated"] is True
        assert resolved["user"]["id"] == user["id"]

        manager.logout(f"{SESSION_COOKIE}={session_token}")
        after_logout = manager.resolve_auth(f"{SESSION_COOKIE}={session_token}")
        assert after_logout["authenticated"] is False


def test_auth_manager_rejects_audience_mismatch():
    manager = AuthManager(repository=InMemoryAuthRepository(), secret="test-secret")
    with patch("auth.GOOGLE_CLIENT_ID", "expected-client"), patch("auth.GOOGLE_CLIENT_SECRET", "secret"):
        auth_url, state_cookie = manager.build_google_login("http://127.0.0.1:8001/auth/google/callback")
        state = parse_qs(urlparse(auth_url).query)["state"][0]
        token_resp = Mock(status_code=200)
        token_resp.json.return_value = {"id_token": "bad-id"}
        info_resp = Mock(status_code=200)
        info_resp.json.return_value = {"aud": "other-client", "sub": "1", "email": "a@b.com", "email_verified": "true"}

        with patch("auth.requests.post", return_value=token_resp), patch("auth.requests.get", return_value=info_resp):
            with pytest.raises(ValueError, match="audience"):
                manager.complete_google_callback("code", state, state_cookie)


def test_http_login_guest_google_callback_and_user_isolation():
    session_manager = SessionManager()
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="http-test-secret")

    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("memory.repository.DATABASE_URL", ""), \
         patch("auth.GOOGLE_CLIENT_ID", "google-client"), \
         patch("auth.GOOGLE_CLIENT_SECRET", "google-secret"):
        server = start_communication_server(
            session_manager, host="127.0.0.1", port=18015, block=False, auth_manager=auth_manager
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Unauthenticated GET / redirects to /login
            conn = HTTPConnection("127.0.0.1", 18015, timeout=5)
            conn.request("GET", "/")
            r_root = conn.getresponse()
            r_root.read()
            assert r_root.status == 302
            assert r_root.getheader("Location") == "/login"

            # 2. GET /login serves the login page
            conn.request("GET", "/login")
            r_login = conn.getresponse()
            html = r_login.read().decode("utf-8")
            assert r_login.status == 200
            assert "Continue with Google" in html
            assert "Continue as Guest" in html

            # 3. Guest login sets cookie and unlocks GET /
            conn.request("POST", "/auth/guest", body=b"{}", headers={"Content-Type": "application/json"})
            r_guest = conn.getresponse()
            r_guest.read()
            assert r_guest.status == 200
            guest_cookies = _extract_cookies(r_guest)
            assert GUEST_COOKIE in guest_cookies

            conn.request("GET", "/", headers={"Cookie": f"{GUEST_COOKIE}={guest_cookies[GUEST_COOKIE]}"})
            r_app = conn.getresponse()
            r_app.read()
            assert r_app.status == 200

            # 4. Full Google OAuth login -> callback -> /auth/me -> /session user scoping
            conn.request("GET", "/auth/google/login", headers={"Host": "127.0.0.1:18015"})
            r_oauth = conn.getresponse()
            r_oauth.read()
            assert r_oauth.status == 302
            oauth_loc = r_oauth.getheader("Location")
            oauth_cookies = _extract_cookies(r_oauth)
            state = parse_qs(urlparse(oauth_loc).query)["state"][0]
            state_cookie = oauth_cookies[OAUTH_STATE_COOKIE]

            token_resp = Mock(status_code=200)
            token_resp.json.return_value = {"id_token": "id-tok", "access_token": "acc-tok"}
            info_resp = Mock(status_code=200)
            info_resp.json.return_value = {
                "aud": "google-client",
                "sub": "sub-999",
                "email": "presenter@stick.ai",
                "email_verified": "true",
                "name": "Stick Presenter",
                "picture": "https://example.com/p.png",
            }
            with patch("auth.requests.post", return_value=token_resp), patch("auth.requests.get", return_value=info_resp):
                conn.request(
                    "GET",
                    f"/auth/google/callback?code=ok-code&state={state}",
                    headers={"Cookie": f"{OAUTH_STATE_COOKIE}={state_cookie}"},
                )
                r_cb = conn.getresponse()
                r_cb.read()

            assert r_cb.status == 302
            assert r_cb.getheader("Location") == "/"
            cb_cookies = _extract_cookies(r_cb)
            session_cookie = cb_cookies[SESSION_COOKIE]

            conn.request("GET", "/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={session_cookie}"})
            r_me = conn.getresponse()
            me_body = r_me.read().decode("utf-8")
            assert r_me.status == 200
            assert '"authenticated": true' in me_body
            assert "presenter@stick.ai" in me_body

            conn.request(
                "POST",
                "/session",
                body=b'{"output_language":"en"}',
                headers={"Content-Type": "application/json", "Cookie": f"{SESSION_COOKIE}={session_cookie}"},
            )
            r_sess = conn.getresponse()
            sess_body = r_sess.read().decode("utf-8")
            assert r_sess.status == 200
            created = session_manager.get(json.loads(sess_body)["session_id"])
            assert created is not None
            assert created.user_id != "local-user"

            # 5. Logout clears session and redirects GET / back to /login
            conn.request(
                "POST",
                "/auth/logout",
                body=b"{}",
                headers={"Content-Type": "application/json", "Cookie": f"{SESSION_COOKIE}={session_cookie}"},
            )
            r_out = conn.getresponse()
            r_out.read()
            assert r_out.status == 200

            conn.request("GET", "/", headers={"Cookie": f"{SESSION_COOKIE}={session_cookie}"})
            r_after = conn.getresponse()
            r_after.read()
            assert r_after.status == 302
            assert r_after.getheader("Location") == "/login"
        finally:
            server.shutdown()
            server.server_close()


def test_auth_required_blocks_unauthenticated_api_and_guest():
    session_manager = SessionManager()
    auth_manager = AuthManager(repository=InMemoryAuthRepository(), secret="strict-secret")

    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("auth.AUTH_REQUIRED", True):
        server = start_communication_server(
            session_manager, host="127.0.0.1", port=18016, block=False, auth_manager=auth_manager
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", 18016, timeout=5)
            conn.request("POST", "/session", body=b"{}", headers={"Content-Type": "application/json"})
            r_sess = conn.getresponse()
            r_sess.read()
            assert r_sess.status == 401

            conn.request("POST", "/auth/guest", body=b"{}", headers={"Content-Type": "application/json"})
            r_guest = conn.getresponse()
            r_guest.read()
            assert r_guest.status == 403
        finally:
            server.shutdown()
            server.server_close()
