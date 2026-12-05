"""Google OAuth 2.0, email/password, and Neon PostgreSQL session authentication for Stick."""

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from threading import Lock
import time
from urllib.parse import urlencode, urlparse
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
    CORS_ALLOWED_ORIGINS,
    CROSS_SITE_COOKIES,
    DATABASE_TIMEOUT_SECONDS,
    DATABASE_URL,
    FRONTEND_URL,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_REDIRECT_URI,
    PRESENTATION_PORT,
    PUBLIC_BASE_URL,
)
from db_pool import get_postgres_pool

LOGGER = logging.getLogger(__name__)

SESSION_COOKIE = "stick_session"
GUEST_COOKIE = "stick_guest"
GUEST_QUOTA_COOKIE = "stick_guest_quota"
OAUTH_STATE_COOKIE = "stick_oauth_state"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(ValueError):
    """Base user-facing authentication error."""


class AuthValidationError(AuthError):
    """Raised when signup or login input fails validation."""


class EmailAlreadyExistsError(AuthError):
    """Raised when registering an email that already has an account."""


class InvalidCredentialsError(AuthError):
    """Raised when email/password credentials do not match."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def normalize_email(email: str) -> str:
    if email is None:
        return ""
    if not isinstance(email, str):
        raise AuthValidationError("Enter a valid email address.")
    return email.strip().lower()


def hash_password(password: str) -> str:
    """Hash a password with per-user salt using scrypt (or PBKDF2 fallback)."""
    salt = secrets.token_bytes(16)
    encoded_pw = password.encode("utf-8")
    if hasattr(hashlib, "scrypt"):
        digest = hashlib.scrypt(encoded_pw, salt=salt, n=16384, r=8, p=1, dklen=32)
        return f"scrypt$16384$8$1${_b64url(salt)}${_b64url(digest)}"
    digest = hashlib.pbkdf2_hmac("sha256", encoded_pw, salt, 310_000, dklen=32)
    return f"pbkdf2_sha256$310000${_b64url(salt)}${_b64url(digest)}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Constant-time verification against a stored scrypt/PBKDF2 password hash."""
    if not password or not stored_hash or "$" not in stored_hash:
        return False
    parts = stored_hash.split("$")
    try:
        if parts[0] == "scrypt" and len(parts) == 6:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = _b64url_decode(parts[4])
            expected = _b64url_decode(parts[5])
            if not hasattr(hashlib, "scrypt"):
                return False
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
        if parts[0] == "pbkdf2_sha256" and len(parts) == 4:
            iterations = int(parts[1])
            salt = _b64url_decode(parts[2])
            expected = _b64url_decode(parts[3])
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
    except Exception:
        return False
    return False


class AuthRepository(ABC):
    """Persistence interface for Stick users and cookie sessions."""

    @abstractmethod
    def upsert_google_user(self, google_sub: str, email: str, name: str, avatar_url: str) -> dict: ...

    @abstractmethod
    def create_email_user(self, email: str, password_hash: str, name: str) -> dict: ...

    @abstractmethod
    def get_user_by_email(self, email: str) -> dict | None: ...

    @abstractmethod
    def update_last_login(self, user_id: str) -> None: ...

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
        self._user_id_by_email: dict[str, str] = {}
        self._sessions: dict[str, tuple[str, datetime]] = {}
        self._lock = Lock()

    def upsert_google_user(self, google_sub: str, email: str, name: str, avatar_url: str) -> dict:
        now = _utc_now()
        norm_email = normalize_email(email)
        with self._lock:
            user_id = self._user_id_by_sub.get(google_sub) or self._user_id_by_email.get(norm_email)
            if user_id and user_id in self._users_by_id:
                user = self._users_by_id[user_id]
                old_email = normalize_email(user.get("email", ""))
                if old_email and old_email != norm_email:
                    self._user_id_by_email.pop(old_email, None)
                provider = "both" if user.get("password_hash") else "google"
                user.update({
                    "google_sub": google_sub,
                    "email": norm_email,
                    "name": user.get("name") or name,
                    "avatar_url": avatar_url or user.get("avatar_url", ""),
                    "auth_provider": provider,
                    "email_verified": True,
                    "last_login_at": now,
                })
                if name and user.get("auth_provider") == "google":
                    user["name"] = name
                self._user_id_by_sub[google_sub] = user_id
                self._user_id_by_email[norm_email] = user_id
                return dict(user)

            user_id = str(uuid4())
            user = {
                "id": user_id,
                "google_sub": google_sub,
                "email": norm_email,
                "name": name,
                "avatar_url": avatar_url,
                "password_hash": None,
                "auth_provider": "google",
                "email_verified": True,
                "created_at": now,
                "last_login_at": now,
            }
            self._users_by_id[user_id] = user
            self._user_id_by_sub[google_sub] = user_id
            self._user_id_by_email[norm_email] = user_id
            return dict(user)

    def create_email_user(self, email: str, password_hash: str, name: str) -> dict:
        now = _utc_now()
        norm_email = normalize_email(email)
        with self._lock:
            existing_id = self._user_id_by_email.get(norm_email)
            if existing_id and existing_id in self._users_by_id:
                existing = self._users_by_id[existing_id]
                if existing.get("google_sub") and not existing.get("password_hash"):
                    raise EmailAlreadyExistsError(
                        "An account with this email already exists via Google Sign-In. Continue with Google to access it."
                    )
                raise EmailAlreadyExistsError("An account with this email already exists. Please sign in instead.")

            user_id = str(uuid4())
            user = {
                "id": user_id,
                "google_sub": None,
                "email": norm_email,
                "name": name,
                "avatar_url": "",
                "password_hash": password_hash,
                "auth_provider": "email",
                "email_verified": False,
                "created_at": now,
                "last_login_at": now,
            }
            self._users_by_id[user_id] = user
            self._user_id_by_email[norm_email] = user_id
            return dict(user)

    def get_user_by_email(self, email: str) -> dict | None:
        norm_email = normalize_email(email)
        with self._lock:
            user_id = self._user_id_by_email.get(norm_email)
            user = self._users_by_id.get(user_id) if user_id else None
            return dict(user) if user else None

    def update_last_login(self, user_id: str) -> None:
        with self._lock:
            user = self._users_by_id.get(user_id)
            if user:
                user["last_login_at"] = _utc_now()

    def create_session(self, user_id: str, token_hash: str, expires_at: datetime) -> None:
        with self._lock:
            self._sessions[token_hash] = (user_id, expires_at)

    def get_user_by_session(self, token_hash: str) -> dict | None:
        with self._lock:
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
        with self._lock:
            self._sessions.pop(token_hash, None)


class PostgresAuthRepository(AuthRepository):
    """Neon PostgreSQL repository for Google OAuth + email/password users and sessions."""

    _init_lock = Lock()
    _initialized_urls: set[str] = set()
    _session_cache_lock = Lock()
    _session_cache: dict[tuple[str, str], tuple[float, datetime, dict]] = {}
    _SESSION_CACHE_TTL_SECONDS = 15.0

    def __init__(self, database_url: str | None = None):
        self.database_url = database_url or DATABASE_URL
        if not self.database_url or psycopg is None:
            raise RuntimeError("PostgreSQL auth storage is not configured")
        self._pool = get_postgres_pool(self.database_url)
        self.initialize()

    def _run_with_conn(self, operation):
        return self._pool.run_with_conn(operation)

    def initialize(self) -> None:
        with self._init_lock:
            if self.database_url in self._initialized_urls:
                return
            statements = [
                """CREATE TABLE IF NOT EXISTS users (
                    id UUID PRIMARY KEY,
                    google_sub TEXT UNIQUE,
                    email TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    password_hash TEXT,
                    auth_provider TEXT NOT NULL DEFAULT 'google',
                    email_verified BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL,
                    last_login_at TIMESTAMPTZ NOT NULL
                )""",
                "ALTER TABLE users ALTER COLUMN google_sub DROP NOT NULL",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_provider TEXT NOT NULL DEFAULT 'google'",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower ON users (LOWER(email))",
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
        norm_email = normalize_email(email)
        candidate_id = str(uuid4())

        def _upsert(conn):
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """SELECT id, google_sub, email, name, avatar_url, password_hash, auth_provider, created_at, last_login_at
                       FROM users WHERE google_sub = %s""",
                    (google_sub,),
                )
                row = cur.fetchone()
                if row:
                    cur.execute(
                        """UPDATE users SET
                               email = %s,
                               name = %s,
                               avatar_url = %s,
                               email_verified = TRUE,
                               last_login_at = %s
                           WHERE id = %s
                           RETURNING id, google_sub, email, name, avatar_url, auth_provider, created_at, last_login_at""",
                        (norm_email, name, avatar_url, now, row[0]),
                    )
                    return cur.fetchone()

                cur.execute(
                    """SELECT id, password_hash, name, avatar_url
                       FROM users WHERE LOWER(email) = LOWER(%s)""",
                    (norm_email,),
                )
                by_email = cur.fetchone()
                if by_email:
                    existing_id, existing_pw, existing_name, existing_avatar = by_email
                    provider = "both" if existing_pw else "google"
                    cur.execute(
                        """UPDATE users SET
                               google_sub = %s,
                               email = %s,
                               name = %s,
                               avatar_url = %s,
                               auth_provider = %s,
                               email_verified = TRUE,
                               last_login_at = %s
                           WHERE id = %s
                           RETURNING id, google_sub, email, name, avatar_url, auth_provider, created_at, last_login_at""",
                        (
                            google_sub,
                            norm_email,
                            existing_name or name,
                            avatar_url or existing_avatar or "",
                            provider,
                            now,
                            existing_id,
                        ),
                    )
                    return cur.fetchone()

                cur.execute(
                    """INSERT INTO users (id, google_sub, email, name, avatar_url, password_hash, auth_provider, email_verified, created_at, last_login_at)
                       VALUES (%s, %s, %s, %s, %s, NULL, 'google', TRUE, %s, %s)
                       RETURNING id, google_sub, email, name, avatar_url, auth_provider, created_at, last_login_at""",
                    (candidate_id, google_sub, norm_email, name, avatar_url, now, now),
                )
                return cur.fetchone()

        row = self._run_with_conn(_upsert)
        return {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
            "auth_provider": row[5],
            "created_at": row[6],
            "last_login_at": row[7],
        }

    def create_email_user(self, email: str, password_hash: str, name: str) -> dict:
        now = _utc_now()
        norm_email = normalize_email(email)
        candidate_id = str(uuid4())

        def _create(conn):
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    "SELECT id, google_sub, password_hash FROM users WHERE LOWER(email) = LOWER(%s)",
                    (norm_email,),
                )
                existing = cur.fetchone()
                if existing:
                    if existing[1] and not existing[2]:
                        raise EmailAlreadyExistsError(
                            "An account with this email already exists via Google Sign-In. Continue with Google to access it."
                        )
                    raise EmailAlreadyExistsError("An account with this email already exists. Please sign in instead.")

                cur.execute(
                    """INSERT INTO users (id, google_sub, email, name, avatar_url, password_hash, auth_provider, email_verified, created_at, last_login_at)
                       VALUES (%s, NULL, %s, %s, '', %s, 'email', FALSE, %s, %s)
                       RETURNING id, google_sub, email, name, avatar_url, auth_provider, created_at, last_login_at""",
                    (candidate_id, norm_email, name, password_hash, now, now),
                )
                return cur.fetchone()

        try:
            row = self._run_with_conn(_create)
        except psycopg.errors.UniqueViolation as error:
            existing = self.get_user_by_email(norm_email)
            if existing and existing.get("google_sub") and not existing.get("password_hash"):
                raise EmailAlreadyExistsError(
                    "An account with this email already exists via Google Sign-In. Continue with Google to access it."
                ) from error
            raise EmailAlreadyExistsError("An account with this email already exists. Please sign in instead.") from error
        return {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
            "auth_provider": row[5],
            "created_at": row[6],
            "last_login_at": row[7],
        }

    def get_user_by_email(self, email: str) -> dict | None:
        norm_email = normalize_email(email)
        query = """
            SELECT id, google_sub, email, name, avatar_url, password_hash, auth_provider, email_verified, created_at, last_login_at
            FROM users
            WHERE LOWER(email) = LOWER(%s)
        """

        def _get(conn):
            with conn.cursor() as cur:
                cur.execute(query, (norm_email,))
                return cur.fetchone()

        row = self._run_with_conn(_get)
        if not row:
            return None
        return {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
            "password_hash": row[5],
            "auth_provider": row[6],
            "email_verified": bool(row[7]),
            "created_at": row[8],
            "last_login_at": row[9],
        }

    def update_last_login(self, user_id: str) -> None:
        now = _utc_now()

        def _touch(conn):
            with conn.cursor() as cur:
                cur.execute("UPDATE users SET last_login_at = %s WHERE id = %s", (now, user_id))

        self._run_with_conn(_touch)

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
        cache_key = (self.database_url, token_hash)
        now_mono = time.monotonic()
        with self._session_cache_lock:
            cached = self._session_cache.get(cache_key)
            if cached:
                cached_until, session_exp, cached_user = cached
                if now_mono < cached_until and _utc_now() < session_exp:
                    return dict(cached_user)
                self._session_cache.pop(cache_key, None)

        query = """
            SELECT u.id, u.google_sub, u.email, u.name, u.avatar_url, u.auth_provider, s.expires_at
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
        expires_at = row[6]
        if expires_at <= _utc_now():
            self.delete_session(token_hash)
            return None
        user = {
            "id": str(row[0]),
            "google_sub": row[1],
            "email": row[2],
            "name": row[3],
            "avatar_url": row[4],
            "auth_provider": row[5],
        }
        with self._session_cache_lock:
            self._session_cache[cache_key] = (
                time.monotonic() + self._SESSION_CACHE_TTL_SECONDS,
                expires_at,
                dict(user),
            )
            if len(self._session_cache) > 512:
                self._session_cache.clear()
        return user

    def delete_session(self, token_hash: str) -> None:
        with self._session_cache_lock:
            self._session_cache.pop((self.database_url, token_hash), None)

        def _delete(conn):
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (token_hash,))

        self._run_with_conn(_delete)


class AuthManager:
    """Coordinate Google OAuth 2.0 (PKCE + CSRF state), email/password auth, and session cookies."""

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
            if DATABASE_URL or AUTH_REQUIRED:
                LOGGER.warning("AUTH_SESSION_SECRET is not set; generating ephemeral secret (sessions/cookies reset on restart).")
            raw_secret = secrets.token_urlsafe(32)
        self._secret = raw_secret.encode("utf-8")

    @property
    def google_configured(self) -> bool:
        return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

    @property
    def email_auth_configured(self) -> bool:
        return True

    @property
    def auth_required(self) -> bool:
        return AUTH_REQUIRED

    def resolve_redirect_uri(self, host_header: str = "", forwarded_proto: str = "") -> str:
        if GOOGLE_REDIRECT_URI:
            return GOOGLE_REDIRECT_URI
        if PUBLIC_BASE_URL:
            return f"{PUBLIC_BASE_URL}/auth/google/callback"
        host = (host_header or "").strip()
        hostname = host.split(":", 1)[0].lower()
        allowed_hosts = {"127.0.0.1", "localhost"}
        for origin in (*CORS_ALLOWED_ORIGINS, FRONTEND_URL):
            if origin:
                parsed = urlparse(origin)
                if parsed.hostname:
                    allowed_hosts.add(parsed.hostname.lower())
        if host and hostname in allowed_hosts:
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
        cross_site = CROSS_SITE_COOKIES and secure
        samesite = "None" if cross_site else "Lax"
        parts = [f"{name}={value}", "Path=/", "HttpOnly", f"SameSite={samesite}", f"Max-Age={max_age}"]
        if secure or cross_site:
            parts.append("Secure")
        return "; ".join(parts)

    def _mint_session_for_user(self, user: dict) -> tuple[dict, str]:
        session_token = secrets.token_urlsafe(32)
        expires_at = _utc_now() + timedelta(days=AUTH_SESSION_TTL_DAYS)
        self.repository.create_session(user["id"], _hash_token(session_token), expires_at)
        return self._public_user(user), session_token

    def register_with_email(self, email: str, password: str, name: str = "") -> tuple[dict, str]:
        norm_email = normalize_email(email)
        if not norm_email or len(norm_email) > 254 or not _EMAIL_RE.match(norm_email):
            raise AuthValidationError("Enter a valid email address.")
        if not isinstance(password, str) or not password.strip() or len(password) < 8:
            raise AuthValidationError("Password must be at least 8 characters long.")
        if len(password) > 256:
            raise AuthValidationError("Password must be 256 characters or fewer.")
        if name is not None and not isinstance(name, str):
            raise AuthValidationError("Name must be text.")
        clean_name = (name or "").strip()[:100] or norm_email.split("@", 1)[0]
        pw_hash = hash_password(password)
        user = self.repository.create_email_user(norm_email, pw_hash, clean_name)
        return self._mint_session_for_user(user)

    def login_with_email(self, email: str, password: str) -> tuple[dict, str]:
        norm_email = normalize_email(email)
        if not norm_email or not _EMAIL_RE.match(norm_email) or not isinstance(password, str) or not password:
            raise AuthValidationError("Enter your email address and password.")
        user = self.repository.get_user_by_email(norm_email)
        if not user:
            raise InvalidCredentialsError("Invalid email or password.")
        stored_hash = user.get("password_hash")
        if not stored_hash:
            raise InvalidCredentialsError("This account uses Google Sign-In. Please continue with Google.")
        if not verify_password(password, stored_hash):
            raise InvalidCredentialsError("Invalid email or password.")
        self.repository.update_last_login(user["id"])
        return self._mint_session_for_user(user)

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
        return self._mint_session_for_user(user)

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

    def create_guest_token(self, guest_id: str | None = None) -> str:
        return self._sign_payload({
            "guest": True,
            "guest_id": guest_id or str(uuid4()),
            "exp": (_utc_now() + timedelta(days=AUTH_SESSION_TTL_DAYS)).timestamp(),
        })

    def create_guest_quota_token(self, exports_used: int) -> str:
        return self._sign_payload({
            "exports_used": max(0, int(exports_used)),
            "exp": (_utc_now() + timedelta(days=AUTH_SESSION_TTL_DAYS)).timestamp(),
        })

    def parse_guest_quota_cookie(self, cookie_header: str | None) -> int:
        cookies = self.parse_cookies(cookie_header)
        quota_token = cookies.get(GUEST_QUOTA_COOKIE, "")
        payload = self._verify_payload(quota_token) if quota_token else None
        if not payload:
            return 0
        try:
            return max(0, int(payload.get("exports_used", 0)))
        except (TypeError, ValueError):
            return 0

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
                    "guest_id": None,
                    "guest_exports_used": 0,
                    "user": self._public_user(user),
                }

        guest_token = cookies.get(GUEST_COOKIE, "")
        guest_payload = self._verify_payload(guest_token) if guest_token else None
        if guest_payload and guest_payload.get("guest") is True and not self.auth_required:
            return {
                "authenticated": False,
                "guest": True,
                "guest_id": str(guest_payload.get("guest_id") or "guest"),
                "guest_exports_used": self.parse_guest_quota_cookie(cookie_header),
                "user": None,
            }
        return {
            "authenticated": False,
            "guest": False,
            "guest_id": None,
            "guest_exports_used": self.parse_guest_quota_cookie(cookie_header),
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
            "email_auth_configured": self.email_auth_configured,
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
            "auth_provider": user.get("auth_provider", "google"),
        }
