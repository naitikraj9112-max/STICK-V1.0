"""Curated presentation templates, audience recommendations, and color palettes."""

from copy import deepcopy
from iconography import ACCENT_COLORS, DEFAULT_ACCENT

ACCENT_SWATCHES = {
    "emerald": {"id": "emerald", "label": "Emerald", "hex": ACCENT_COLORS["emerald"]},
    "sky": {"id": "sky", "label": "Cobalt Sky", "hex": ACCENT_COLORS["sky"]},
    "violet": {"id": "violet", "label": "Electric Violet", "hex": ACCENT_COLORS["violet"]},
    "indigo": {"id": "indigo", "label": "Indigo", "hex": ACCENT_COLORS["indigo"]},
    "ember": {"id": "ember", "label": "Solar Ember", "hex": ACCENT_COLORS["ember"]},
    "lime": {"id": "lime", "label": "Lime", "hex": ACCENT_COLORS["lime"]},
    "noir": {"id": "noir", "label": "Monochrome", "hex": ACCENT_COLORS["noir"]},
}

BASE_SURFACES = {
    "light": {
        "bg": "#FAFAFA",
        "title": "#111827",
        "subtitle": "#4B5563",
        "card_bg": "#FFFFFF",
        "card_border": "#E5E7EB",
        "muted": "#6B7280",
        "placeholder_bg": "#EEF2F7",
        "placeholder_border": "#D1D5DB",
    },
    "dark": {
        "bg": "#0B1020",
        "title": "#FFFFFF",
        "subtitle": "#B8C4E0",
        "card_bg": "#141C33",
        "card_border": "#243052",
        "muted": "#94A3B8",
        "placeholder_bg": "#141C33",
        "placeholder_border": "#243052",
    },
}

TEMPLATE_PRESETS = {
    "student": {
        "id": "student",
        "name": "Student & Academic",
        "category": "student",
        "recommended_for": "Recommended · Students & Class",
        "description": "Warm editorial paper with clear reading hierarchy for lectures, projects, and assignments.",
        "default_mode": "light",
        "default_accent": "emerald",
        "surfaces": {
            "light": {
                "bg": "#FAF9F5",
                "title": "#111827",
                "subtitle": "#4B5563",
                "card_bg": "#FFFFFF",
                "card_border": "#E5E7EB",
                "muted": "#6B7280",
                "placeholder_bg": "#EEF2F0",
                "placeholder_border": "#CBD5E1",
            },
            "dark": {
                "bg": "#0E1418",
                "title": "#F8FAFC",
                "subtitle": "#CBD5E1",
                "card_bg": "#162028",
                "card_border": "#253441",
                "muted": "#94A3B8",
                "placeholder_bg": "#162028",
                "placeholder_border": "#2A3A48",
            },
        },
    },
    "hackathon": {
        "id": "hackathon",
        "name": "Hackathon Ready",
        "category": "hackathon",
        "recommended_for": "Recommended · Hackathon Demo",
        "description": "High-contrast dark projector canvas with vivid highlights built for fast 3-minute live pitches.",
        "default_mode": "dark",
        "default_accent": "sky",
        "surfaces": {
            "light": {
                "bg": "#F1F5FF",
                "title": "#0F172A",
                "subtitle": "#334155",
                "card_bg": "#FFFFFF",
                "card_border": "#CBD5E1",
                "muted": "#475569",
                "placeholder_bg": "#E2E8F0",
                "placeholder_border": "#CBD5E1",
            },
            "dark": {
                "bg": "#070B14",
                "title": "#F8FAFC",
                "subtitle": "#A5B4CF",
                "card_bg": "#101829",
                "card_border": "#22304C",
                "muted": "#8DA1C0",
                "placeholder_bg": "#101829",
                "placeholder_border": "#253554",
            },
        },
    },
    "pitch": {
        "id": "pitch",
        "name": "Startup Pitch",
        "category": "pitch",
        "recommended_for": "Recommended · Founders & Pitch",
        "description": "Executive contrast and sharp card framing tailored for product vision, traction, and metrics.",
        "default_mode": "dark",
        "default_accent": "violet",
        "surfaces": {
            "light": {
                "bg": "#F7F7F5",
                "title": "#0F1115",
                "subtitle": "#434750",
                "card_bg": "#FFFFFF",
                "card_border": "#E4E4E7",
                "muted": "#6B7280",
                "placeholder_bg": "#EEEEEC",
                "placeholder_border": "#D4D4D8",
            },
            "dark": {
                "bg": "#0C0D10",
                "title": "#FFFFFF",
                "subtitle": "#CBD5E1",
                "card_bg": "#15171E",
                "card_border": "#262A36",
                "muted": "#9CA3AF",
                "placeholder_bg": "#15171E",
                "placeholder_border": "#2B303E",
            },
        },
    },
    "research": {
        "id": "research",
        "name": "Research & Technical",
        "category": "research",
        "recommended_for": "Recommended · Research & Labs",
        "description": "Clean slate blueprint canvas engineered for papers, system diagrams, and benchmarks.",
        "default_mode": "light",
        "default_accent": "indigo",
        "surfaces": {
            "light": {
                "bg": "#F8FAFC",
                "title": "#0F172A",
                "subtitle": "#475569",
                "card_bg": "#FFFFFF",
                "card_border": "#CBD5E1",
                "muted": "#64748B",
                "placeholder_bg": "#EDF2F7",
                "placeholder_border": "#CBD5E1",
            },
            "dark": {
                "bg": "#0A101D",
                "title": "#F1F5F9",
                "subtitle": "#94A3B8",
                "card_bg": "#131D33",
                "card_border": "#233354",
                "muted": "#94A3B8",
                "placeholder_bg": "#131D33",
                "placeholder_border": "#263759",
            },
        },
    },
    "minimal": {
        "id": "minimal",
        "name": "Studio Minimal",
        "category": "minimal",
        "recommended_for": "Recommended · Keynotes & Briefs",
        "description": "Timeless monochrome sheet with calm typography and distraction-free focus.",
        "default_mode": "light",
        "default_accent": "noir",
        "surfaces": {
            "light": {
                "bg": "#FAFAFA",
                "title": "#111827",
                "subtitle": "#4B5563",
                "card_bg": "#FFFFFF",
                "card_border": "#E5E7EB",
                "muted": "#6B7280",
                "placeholder_bg": "#F1F5F9",
                "placeholder_border": "#D1D5DB",
            },
            "dark": {
                "bg": "#090A0D",
                "title": "#FFFFFF",
                "subtitle": "#B3B9C5",
                "card_bg": "#13151B",
                "card_border": "#242834",
                "muted": "#8B919E",
                "placeholder_bg": "#13151B",
                "placeholder_border": "#282C38",
            },
        },
    },
}

DEFAULT_TEMPLATE_ID = "minimal"


def _clean_accent(token: str | None, mode: str) -> str:
    candidate = str(token or "").strip().lower()
    if candidate in ACCENT_COLORS:
        return candidate
    return "sky"


def _accent_hex_for_mode(accent: str, mode: str) -> str:
    if accent == "noir":
        return "#F8FAFC" if mode == "dark" else "#111827"
    return ACCENT_COLORS.get(accent, ACCENT_COLORS[DEFAULT_ACCENT])


def normalize_theme(raw_theme: dict | str | None) -> dict:
    """Normalize a deck theme payload to concrete template_id, mode, accent, and palette colors."""
    if isinstance(raw_theme, str):
        token = raw_theme.strip().lower()
        if token in {"light", "dark"}:
            raw_theme = {"mode": token}
        elif token in TEMPLATE_PRESETS:
            raw_theme = {"template_id": token}
        else:
            raw_theme = {}
    elif not isinstance(raw_theme, dict):
        raw_theme = {}

    raw_id = str(raw_theme.get("template_id") or raw_theme.get("template") or DEFAULT_TEMPLATE_ID).strip().lower()
    preset = TEMPLATE_PRESETS.get(raw_id, TEMPLATE_PRESETS[DEFAULT_TEMPLATE_ID])

    raw_mode = str(raw_theme.get("mode") or preset["default_mode"]).strip().lower()
    mode = "dark" if raw_mode == "dark" else "light"

    raw_accent = raw_theme.get("accent") or preset["default_accent"]
    accent = _clean_accent(raw_accent, mode)
    accent_hex = _accent_hex_for_mode(accent, mode)

    surface = deepcopy(preset["surfaces"].get(mode) or BASE_SURFACES[mode])
    return {
        "template_id": preset["id"],
        "template_name": preset["name"],
        "recommended_for": preset["recommended_for"],
        "mode": mode,
        "accent": accent,
        "accent_hex": accent_hex,
        "colors": surface,
    }


def list_template_presets() -> list[dict]:
    """Return frontend-ready preset list with both light and dark surface tokens."""
    items = []
    for preset in TEMPLATE_PRESETS.values():
        items.append({
            "id": preset["id"],
            "name": preset["name"],
            "category": preset["category"],
            "recommended_for": preset["recommended_for"],
            "description": preset["description"],
            "default_mode": preset["default_mode"],
            "default_accent": preset["default_accent"],
            "surfaces": deepcopy(preset["surfaces"]),
        })
    return items


def list_accent_swatches() -> list[dict]:
    """Return ordered accent swatches for UI customization."""
    order = ("emerald", "sky", "violet", "indigo", "ember", "noir")
    return [deepcopy(ACCENT_SWATCHES[k]) for k in order if k in ACCENT_SWATCHES]
