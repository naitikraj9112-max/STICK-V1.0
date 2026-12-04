"""Google OAuth 2.0 and Neon PostgreSQL session authentication for Stick."""

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
import base64
import hashlib
import hmac
import json
import logging
import secrets
from threading import Lock, local
from urllib.parse import urlencode
from uuid import uuid4

import requests

try:
    import psycopg
except ImportError:  # Allows running without psycopg installed when using in-memory fallback.
    psycopg = None

from config import (
    AUTH_REQUIRED,
    AUTH_SESSION_SECRET,
    AUTH_SESSION_TTL_DAYS,
    DATABASE_TIMEOUT_SECONDS,
    DATABASE_URL,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_REDIRECT_URI,
    PRESENTATION_PORT,
)

LOGGER = logging.getLogger(__name__)

SESSION_COOKIE = "stick_session"
GUEST_COOKIE = "stick_guest"
OAUTH_STATE_COOKIE = "stick_oauth_state"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


class AuthRepository(ABC):
    """Persistence interface for Stick users and cookie sessions."""

    @abstractmethod
    def upsert_google_user(self, google_sub: str, email: str, name: str, avatar_url: str) -> dict: ...

    @abstractmethod
    def create_session(self, user_id: str, token_hash: str, expires_at: datetime) -> None: ...

    @abstractmethod
    def get_user_by_session(self, token_hash: str) -> dict | None: ...

    @abstractmethod
    def delete_session(self, token_hash: str) -> None: ...


class InMemoryAuthRepository(AuthRepository):
    """Fallback auth store when Neon PostgreSQL is unconfigured or unavailable."""

    def __init__(self):
        self._users_by_id: dict[str, dict] = {}
        self._user_id_by_sub: dict[str, str] = {}
        self._sessions: dict[str, tuple[str, datetime]] = {}

    def upsert_google_user(self, google_sub: str, email: str, name: str, avatar_url: str) -> dict:
        now = _utc_now()
        user_id = self._user_id_by_sub.get(google_sub)
        if user_id and user_id in self._users_by_id:
            user = self._users_by_id[user_id]
            user.update({"email": email, "name": name, "avatar_url": avatar_url, "last_login_at": now})
            return dict(user)
        user_id = str(uuid4())
        user = {
            "id": user_id,
            "google_sub": google_sub,
            "email": email,
            "name": name,
            "avatar_url": avatar_url,
            "created_at": now,
            "last_login_at": now,
        }
        self._users_by_id[user_id] = user
        self._user_id_by_sub[google_sub] = user_id
        return dict(user)

    def create_session(self, user_id: str, token_hash: str, expires_at: datetime) -> None:
        self._sessions[token_hash] = (user_id, expires_at)

    def get_user_by_session(self, token_hash: str) -> dict | None:
        entry = self._sessions.get(token_hash)
        if not entry:
            return None
        user_id, expires_at = entry
        if expires_at <= _utc_now():
            self._sessions.pop(token_hash, None)
            return None
        user = self._users_by_id.get(user_id)
        return dict(user) if user else None

    def delete_session(self, token_hash: str) -> None:
        self._sessions.pop(token_hash, None)


class PostgresAuthRepository(AuthRepository):
    """Neon PostgreSQL repository for Google OAuth users and sessions."""

    _init_lock = Lock()
    _initialized_urls: set[str] = set()
    _thread_conns = local()

    def __init__(self, database_url: str | None = None):
        self.database_url = database_url or DATABASE_URL
        if not self.database_url or psycopg is None:
            raise RuntimeError("PostgreSQL auth storage is not configured")
        self.initialize()

    def _get_conn(self):
        pool = getattr(self._thread_conns, "conns", None)
        if pool is None:
            pool = {}
            self._thread_conns.conns = pool
        conn = pool.get(self.database_url)
        if conn is None or conn.closed or getattr(conn, "broken", False):
            conn = psycopg.connect(self.database_url, connect_timeout=DATABASE_TIMEOUT_SECONDS, autocommit=True)
            pool[self.database_url] = conn
        return conn

    def _drop_conn(self) -> None:
        pool = getattr(self._thread_conns, "conns", None) or {}
        conn = pool.pop(self.database_url, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _run_with_conn(self, operation):
        for attempt in range(2):
            conn = self._get_conn()
            try:
                return operation(conn)
            except psycopg.OperationalError:
                self._drop_conn()
                if attempt == 1:
                    raise

    def initialize(self) -> None:
        with self._init_lock:
            if self.database_url in self._initialized_urls:
                return
            statements = [
                """CREATE TABLE IF NOT EXISTS users (
                    id UUID PRIMARY KEY,
                    google_sub TEXT UNIQUE NOT NULL,
                    email TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL,
                    last_login_at TIMESTAMPTZ NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions (user_id)",
                "CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions (expires_at)",
            ]

            def _init(conn):
                with conn.cursor() as cur:
                    for statement in statements:
                        cur.execute(statement)

            self._run_with_conn(_init)
            self._initialized_urls.add(self.database_url)

    def upsert_google_user(self, google_sub: str, email: str, name: str, avatar_url: str) -> dict:
        now = _utc_now()
        candidate_id = str(uuid4())
        query = """
            INSERT INTO users (id, google_sub, email, name, avatar_url, created_at, last_login_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (google_sub) DO UPDATE SET
                email = EXCLUDED.email,
                name = EXCLUDED.name,
                avatar_url = EXCLUDED.avatar_url,
                last_login_at = EXCLUDED.last_login_at
            RETURNING id, google_sub, email, name, avatar_url, created_at, last_login_at
        """

        def _upsert(conn):
            with conn.cursor() as cur:
                cur.execute(query, (candidate_id, google_sub, email, name, avatar_url, now, now))
                return cur.fetchone()

        row = self._run_with_conn(_upsert)
        return {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
            "created_at": row[5],
            "last_login_at": row[6],
        }

    def create_session(self, user_id: str, token_hash: str, expires_at: datetime) -> None:
        now = _utc_now()

        def _create(conn):
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE expires_at <= %s", (now,))
                cur.execute(
                    """INSERT INTO auth_sessions (token_hash, user_id, expires_at, created_at)
                       VALUES (%s, %s, %s, %s)""",
                    (token_hash, user_id, expires_at, now),
                )

        self._run_with_conn(_create)

    def get_user_by_session(self, token_hash: str) -> dict | None:
        query = """
            SELECT u.id, u.google_sub, u.email, u.name, u.avatar_url, s.expires_at
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s
        """

        def _get(conn):
            with conn.cursor() as cur:
                cur.execute(query, (token_hash,))
                return cur.fetchone()

        row = self._run_with_conn(_get)
        if not row:
            return None
        expires_at = row[5]
        if expires_at <= _utc_now():
            self.delete_session(token_hash)
            return None
        return {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
        }

    def delete_session(self, token_hash: str) -> None:
        def _delete(conn):
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (token_hash,))

        self._run_with_conn(_delete)


class AuthManager:
    """Coordinate Google OAuth 2.0 (PKCE + CSRF state) and session cookies."""

    def __init__(self, repository: AuthRepository | None = None, secret: str | None = None):
        if repository is not None:
            self.repository = repository
            self.database_backed = isinstance(repository, PostgresAuthRepository)
        elif DATABASE_URL and psycopg is not None:
            try:
                self.repository = PostgresAuthRepository()
                self.database_backed = True
            except Exception as error:
                LOGGER.warning("PostgreSQL auth storage unavailable; using in-memory sessions: %s", error)
                self.repository = InMemoryAuthRepository()
                self.database_backed = False
        else:
            self.repository = InMemoryAuthRepository()
            self.database_backed = False

        raw_secret = (secret or AUTH_SESSION_SECRET or "").strip()
        if not raw_secret:
            raw_secret = secrets.token_urlsafe(32)
        self._secret = raw_secret.encode("utf-8")

    @property
    def google_configured(self) -> bool:
        return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

    @property
    def auth_required(self) -> bool:
        return AUTH_REQUIRED

    def resolve_redirect_uri(self, host_header: str = "", forwarded_proto: str = "") -> str:
        if GOOGLE_REDIRECT_URI:
            return GOOGLE_REDIRECT_URI
        host = (host_header or "").strip()
        hostname = host.split(":", 1)[0].lower()
        if host and hostname in {"127.0.0.1", "localhost"}:
            scheme = "https" if forwarded_proto.lower() == "https" else "http"
            return f"{scheme}://{host}/auth/google/callback"
        return f"http://127.0.0.1:{PRESENTATION_PORT}/auth/google/callback"

    def _sign_payload(self, payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        encoded = _b64url(raw)
        sig = _b64url(hmac.new(self._secret, encoded.encode("ascii"), hashlib.sha256).digest())
        return f"{encoded}.{sig}"

    def _verify_payload(self, token: str) -> dict | None:
        if not token or "." not in token:
            return None
        encoded, sig = token.split(".", 1)
        expected = _b64url(hmac.new(self._secret, encoded.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64url_decode(encoded).decode("utf-8"))
        except Exception:
            return None
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and _utc_now().timestamp() > exp:
            return None
        return payload

    def parse_cookies(self, cookie_header: str | None) -> dict[str, str]:
        if not cookie_header:
            return {}
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            return {}
        return {name: morsel.value for name, morsel in cookie.items()}

    def format_cookie(self, name: str, value: str, max_age: int, secure: bool = False) -> str:
        parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def build_google_login(self, redirect_uri: str) -> tuple[str, str]:
        """Return (Google OAuth URL, signed state cookie value)."""
        if not self.google_configured:
            raise RuntimeError("Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env.")
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(48)
        code_challenge = _b64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
        signed_state = self._sign_payload({
            "state": state,
            "verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "exp": (_utc_now() + timedelta(minutes=10)).timestamp(),
        })
        params = {
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "access_type": "online",
            "prompt": "select_account",
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}", signed_state

    def complete_google_callback(self, code: str, state: str, state_cookie_value: str) -> tuple[dict, str]:
        """Validate CSRF state, exchange code with Google, upsert user, and mint session token."""
        if not self.google_configured:
            raise RuntimeError("Google OAuth is not configured.")
        stored = self._verify_payload(state_cookie_value)
        if not stored or not state or not hmac.compare_digest(stored.get("state", ""), state):
            raise ValueError("Invalid or expired OAuth state. Please try signing in again.")

        token_resp = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": stored["redirect_uri"],
                "grant_type": "authorization_code",
                "code_verifier": stored["verifier"],
            },
            timeout=15,
        )
        if token_resp.status_code >= 400:
            raise RuntimeError("Failed to exchange Google authorization code.")
        tokens = token_resp.json()
        profile = self._fetch_google_profile(tokens)

        user = self.repository.upsert_google_user(
            google_sub=profile["sub"],
            email=profile["email"],
            name=profile.get("name") or profile["email"].split("@")[0],
            avatar_url=profile.get("picture") or "",
        )
        session_token = secrets.token_urlsafe(32)
        expires_at = _utc_now() + timedelta(days=AUTH_SESSION_TTL_DAYS)
        self.repository.create_session(user["id"], _hash_token(session_token), expires_at)
        return self._public_user(user), session_token

    def _fetch_google_profile(self, tokens: dict) -> dict:
        id_token = tokens.get("id_token")
        access_token = tokens.get("access_token")
        if id_token:
            info_resp = requests.get(GOOGLE_TOKENINFO_URL, params={"id_token": id_token}, timeout=15)
            if info_resp.status_code == 200:
                claims = info_resp.json()
                if claims.get("aud") != GOOGLE_CLIENT_ID:
                    raise ValueError("Google token audience mismatch.")
                if str(claims.get("email_verified", "false")).lower() != "true":
                    raise ValueError("Google account email is not verified.")
                if claims.get("sub") and claims.get("email"):
                    return {
                        "sub": claims["sub"],
                        "email": claims["email"],
                        "name": claims.get("name", ""),
                        "picture": claims.get("picture", ""),
                    }
        if not access_token:
            raise RuntimeError("Google token response did not include user identity.")
        user_resp = requests.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if user_resp.status_code >= 400:
            raise RuntimeError("Failed to fetch Google user profile.")
        profile = user_resp.json()
        if not profile.get("sub") or not profile.get("email"):
            raise RuntimeError("Incomplete Google user profile.")
        if profile.get("email_verified") is False:
            raise ValueError("Google account email is not verified.")
        return profile

    def create_guest_token(self) -> str:
        return self._sign_payload({
            "guest": True,
            "exp": (_utc_now() + timedelta(days=AUTH_SESSION_TTL_DAYS)).timestamp(),
        })

    def resolve_auth(self, cookie_header: str | None) -> dict:
        """Resolve current request auth context from cookies without failing."""
        cookies = self.parse_cookies(cookie_header)
        session_token = cookies.get(SESSION_COOKIE, "")
        if session_token:
            try:
                user = self.repository.get_user_by_session(_hash_token(session_token))
            except Exception as error:
                LOGGER.warning("Auth session lookup failed: %s", error)
                user = None
            if user:
                return {
                    "authenticated": True,
                    "guest": False,
                    "user": self._public_user(user),
                }

        guest_token = cookies.get(GUEST_COOKIE, "")
        guest_payload = self._verify_payload(guest_token) if guest_token else None
        if guest_payload and guest_payload.get("guest") is True and not self.auth_required:
            return {
                "authenticated": False,
                "guest": True,
                "user": None,
            }
        return {
            "authenticated": False,
            "guest": False,
            "user": None,
        }

    def logout(self, cookie_header: str | None) -> None:
        cookies = self.parse_cookies(cookie_header)
        session_token = cookies.get(SESSION_COOKIE, "")
        if session_token:
            try:
                self.repository.delete_session(_hash_token(session_token))
            except Exception as error:
                LOGGER.warning("Auth session logout cleanup failed: %s", error)

    def status_payload(self, auth_state: dict) -> dict:
        return {
            "authenticated": auth_state["authenticated"],
            "guest": auth_state["guest"],
            "auth_required": self.auth_required,
            "google_configured": self.google_configured,
            "database_backed": self.database_backed,
            "user": auth_state["user"],
        }

    @staticmethod
    def _public_user(user: dict) -> dict:
        return {
            "id": str(user["id"]),
            "email": user.get("email", ""),
            "name": user.get("name", ""),
            "avatar_url": user.get("avatar_url", ""),
        }
