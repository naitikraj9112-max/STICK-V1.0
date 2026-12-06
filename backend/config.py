import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
ROOT_DIR = BACKEND_DIR.parent
_ENV_FILE = ROOT_DIR / ".env" if (ROOT_DIR / ".env").is_file() else BACKEND_DIR / ".env"
load_dotenv(_ENV_FILE, override=False)


def _resolve_root_path(raw_value: str, default: Path) -> Path:
    cleaned = (raw_value or "").strip()
    if not cleaned:
        return default
    candidate = Path(cleaned)
    return candidate if candidate.is_absolute() else (ROOT_DIR / candidate).resolve()


def _resolve_optional_path(raw_value: str) -> str:
    cleaned = (raw_value or "").strip()
    if not cleaned:
        return ""
    candidate = Path(cleaned)
    return str(candidate if candidate.is_absolute() else (ROOT_DIR / candidate).resolve())

OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = (os.getenv("OPENAI_MODEL") or "").strip()
OPENAI_BASE_URL = (os.getenv("OPENAI_BASE_URL") or "").strip()

_RAW_DEEPSEEK_KEY = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
if OPENAI_API_KEY:
    DEEPSEEK_API_KEY = OPENAI_API_KEY
    DEEPSEEK_MODEL = OPENAI_MODEL or "gpt-4o-mini"
    DEEPSEEK_BASE_URL = OPENAI_BASE_URL or "https://api.openai.com/v1"
else:
    DEEPSEEK_API_KEY = _RAW_DEEPSEEK_KEY
    DEEPSEEK_MODEL = (os.getenv("DEEPSEEK_MODEL") or "deepseek-chat").strip()
    DEEPSEEK_BASE_URL = (os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
OPENROUTER_MODEL = (os.getenv("OPENROUTER_MODEL") or "").strip()
OPENROUTER_BASE_URL = (os.getenv("OPENROUTER_BASE_URL") or "").strip()
HF_TOKEN = (os.getenv("HF_TOKEN") or "").strip()
HF_VIDEO_SPACE = (os.getenv("HF_VIDEO_SPACE") or "").strip()
CF_WORKER_URL = (os.getenv("CF_WORKER_URL") or "").strip().rstrip("/")
POLLINATIONS_API_KEY = (os.getenv("POLLINATIONS_API_KEY") or "").strip()
DATABASE_URL = os.getenv("DATABASE_URL")
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "20"))
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "2"))
LLM_RETRY_BACKOFF_SECONDS = float(os.getenv("LLM_RETRY_BACKOFF_SECONDS", "0.5"))
DATABASE_TIMEOUT_SECONDS = int(os.getenv("DATABASE_TIMEOUT_SECONDS", "8"))
PRESENTATION_HOST = (
    os.getenv("HOST")
    or os.getenv("PRESENTATION_HOST")
    or ("0.0.0.0" if os.getenv("PORT") else "127.0.0.1")
).strip()
PRESENTATION_PORT = int(os.getenv("PORT") or os.getenv("PRESENTATION_PORT", "8001"))
PRESENTATION_LANGUAGE = os.getenv("PRESENTATION_LANGUAGE", "en").strip().lower() or "en"
FRONTEND_DIR = _resolve_root_path(os.getenv("FRONTEND_DIR", ""), ROOT_DIR / "frontend")
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
FRONTEND_URL = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
CORS_ALLOWED_ORIGINS = tuple(
    origin.strip().rstrip("/")
    for origin in (os.getenv("CORS_ALLOWED_ORIGINS") or "").split(",")
    if origin.strip()
)
CROSS_SITE_COOKIES = os.getenv("CROSS_SITE_COOKIES", "false").lower() in {"1", "true", "yes", "on"}
PPT_MASTER_ROOT = _resolve_optional_path(os.getenv("PPT_MASTER_ROOT", ""))
PPT_MASTER_WORKSPACE = _resolve_optional_path(os.getenv("PPT_MASTER_WORKSPACE", ""))
PRESENTATION_ARTIFACT_DIR = _resolve_root_path(os.getenv("PRESENTATION_ARTIFACT_DIR", ""), ROOT_DIR / "artifacts")
GENERATION_MAX_CORRECTIONS = int(os.getenv("GENERATION_MAX_CORRECTIONS", "1"))
_DEFAULT_DEBOUNCE = "1.2" if os.getenv("PORT") else "0.5"
GENERATION_DEBOUNCE_SECONDS = float(os.getenv("GENERATION_DEBOUNCE_SECONDS", _DEFAULT_DEBOUNCE))
MIN_NEW_SCENE_SECONDS = float(os.getenv("MIN_NEW_SCENE_SECONDS", "15"))
# Gemini multimedia (optional; used for image fallback and video narration/TTS)
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
SARVAM_API_KEY = (os.getenv("SARVAM_API_KEY") or "").strip()
SARVAM_TEXT_MODEL = (os.getenv("SARVAM_TEXT_MODEL") or "").strip() or "sarvam-105b-conversations"
SARVAM_TTS_MODEL = os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash").strip()
SARVAM_TTS_SPEAKER = os.getenv("SARVAM_TTS_SPEAKER", "").strip()
SARVAM_STT_MODEL = os.getenv("SARVAM_STT_MODEL", "saaras:v4").strip()
SARVAM_STT_WS_HOST = (os.getenv("SARVAM_STT_WS_HOST") or ("0.0.0.0" if os.getenv("PORT") else "127.0.0.1")).strip()
SARVAM_STT_WS_PORT = int(os.getenv("SARVAM_STT_WS_PORT", "8765"))
SARVAM_STT_WS_PUBLIC_URL = (os.getenv("SARVAM_STT_WS_PUBLIC_URL") or "").strip()
_RAW_SARVAM_REALTIME = (os.getenv("SARVAM_REALTIME_ENABLED") or "").strip().lower()
if _RAW_SARVAM_REALTIME:
    SARVAM_REALTIME_ENABLED = _RAW_SARVAM_REALTIME in {"1", "true", "yes", "on"}
elif os.getenv("PORT") and not SARVAM_STT_WS_PUBLIC_URL:
    SARVAM_REALTIME_ENABLED = False
else:
    SARVAM_REALTIME_ENABLED = True

MEDIA_MAX_CONCURRENCY = int(os.getenv("MEDIA_MAX_CONCURRENCY", "4"))
MEDIA_TIMEOUT_SECONDS = float(os.getenv("MEDIA_TIMEOUT_SECONDS", "60"))
MEDIA_RETRIES = int(os.getenv("MEDIA_RETRIES", "2"))
MEDIA_RETRY_BACKOFF_SECONDS = float(os.getenv("MEDIA_RETRY_BACKOFF_SECONDS", "0.75"))

VIDEO_ENABLED = os.getenv("VIDEO_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
VIDEO_OUTPUT_FORMAT = os.getenv("VIDEO_OUTPUT_FORMAT", "mp4")
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")

TTS_VOICE = os.getenv("TTS_VOICE", "Kore")
TTS_SPEED = float(os.getenv("TTS_SPEED", "1.0"))

# Authentication & Google OAuth (optional; Neon PostgreSQL persists users & sessions when configured)
GOOGLE_CLIENT_ID = (os.getenv("GOOGLE_CLIENT_ID") or "").strip()
GOOGLE_CLIENT_SECRET = (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip()
GOOGLE_REDIRECT_URI = (os.getenv("GOOGLE_REDIRECT_URI") or "").strip()
AUTH_SESSION_SECRET = (os.getenv("AUTH_SESSION_SECRET") or "").strip()
AUTH_REQUIRED = os.getenv("AUTH_REQUIRED", "false").lower() in {"1", "true", "yes", "on"}
AUTH_SESSION_TTL_DAYS = max(1, int(os.getenv("AUTH_SESSION_TTL_DAYS", "14")))
GUEST_EXPORT_LIMIT = max(1, int(os.getenv("GUEST_EXPORT_LIMIT", "3")))
