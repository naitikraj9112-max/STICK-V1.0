"""Kind-specific SVG slide templates aligned with PPT Master quick-generate flat export."""

import base64
import html
import mimetypes
import re
from pathlib import Path

from iconography import ACCENT_COLORS, DEFAULT_ACCENT
from presentation_generator.export_scene import STAGE_SECTION_LABEL
from presentation_themes import normalize_theme

CANVAS = "0 0 1280 720"
FONT = "Arial, Helvetica, sans-serif"
SUBTLE = "#6B7280"

THEMES = {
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


def accent_hex(token: str, mode: str = "light") -> str:
    clean = str(token or DEFAULT_ACCENT).strip().lower()
    if clean == "noir":
        return "#F8FAFC" if mode == "dark" else "#111827"
    return ACCENT_COLORS.get(clean, ACCENT_COLORS[DEFAULT_ACCENT])


def _theme_palette(scene: dict, content: dict) -> dict[str, str]:
    raw_theme = scene.get("theme") or content.get("deck_theme") or content.get("theme") or "light"
    if isinstance(raw_theme, dict):
        if raw_theme.get("colors") and raw_theme.get("mode"):
            mode = "dark" if str(raw_theme.get("mode")).lower() == "dark" else "light"
            palette = {**THEMES[mode], **{k: str(v) for k, v in raw_theme["colors"].items() if isinstance(v, str)}}
            accent = str(raw_theme.get("accent") or "").strip().lower()
            palette["mode"] = mode
            if accent:
                palette["accent"] = accent
                palette["accent_hex"] = str(raw_theme.get("accent_hex") or accent_hex(accent, mode))
            return palette
        normalized = normalize_theme(raw_theme)
        mode = normalized["mode"]
        palette = {**THEMES[mode], **normalized["colors"]}
        palette["mode"] = mode
        palette["accent"] = normalized["accent"]
        palette["accent_hex"] = normalized["accent_hex"]
        return palette
    mode = str(raw_theme).strip().lower()
    if mode in {"light", "dark"}:
        return {**THEMES[mode], "mode": mode}
    normalized = normalize_theme(mode)
    resolved_mode = normalized["mode"]
    return {
        **THEMES[resolved_mode],
        **normalized["colors"],
        "mode": resolved_mode,
        "accent": normalized["accent"],
        "accent_hex": normalized["accent_hex"],
    }


def _effective_accent_hex(content: dict, accent: str, palette: dict[str, str]) -> str:
    if palette.get("accent_hex"):
        return palette["accent_hex"]
    return accent_hex(content.get("accent", accent), palette.get("mode", "light"))


def _esc(text: str) -> str:
    return html.escape(str(text or ""))


def _words(text: str, limit: int) -> str:
    parts = re.split(r"\s+", str(text or "").strip())
    return " ".join(parts[:limit])


def _wrap_lines(text: str, max_chars: int, max_lines: int) -> list[str]:
    """Wrap text onto bounded lines without splitting ASCII words unnecessarily."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return []
    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        while len(word) > max_chars:
            if current:
                lines.append(current)
                current = ""
                if len(lines) >= max_lines:
                    break
            lines.append(word[:max_chars])
            word = word[max_chars:]
            if len(lines) >= max_lines:
                break
        if len(lines) >= max_lines:
            break
        if not word:
            continue
        candidate = f"{current} {word}".strip() if current else word
        if len(candidate) <= max_chars:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    lines = lines[:max_lines]
    if len(lines) == max_lines and len(" ".join(lines)) < len(cleaned):
        last = lines[-1]
        if len(last) >= max_chars - 1:
            last = last[: max(1, max_chars - 1)].rstrip()
        if not last.endswith("…"):
            lines[-1] = f"{last}…"
    return lines


def _svg_text_lines(
    x: int,
    y: int,
    lines: list[str],
    line_height: int,
    font_size: int,
    fill: str,
    font_weight: str = "400",
    text_anchor: str = "start",
    font_style: str = "",
) -> str:
    """Emit independent <text> lines compatible with both browsers and DrawingML export."""
    style_attr = f' font-style="{font_style}"' if font_style else ""
    anchor_attr = f' text-anchor="{text_anchor}"' if text_anchor != "start" else ""
    weight_attr = f' font-weight="{font_weight}"' if font_weight != "400" else ""
    return "".join(
        f'<text x="{x}" y="{y + idx * line_height}"{anchor_attr} font-family="{FONT}" '
        f'font-size="{font_size}"{weight_attr}{style_attr} fill="{fill}">{_esc(line)}</text>'
        for idx, line in enumerate(lines)
    )


def _fit_title_size(text: str, max_width: int = 560, max_size: int = 58, min_size: int = 24) -> int:
    length = max(len(str(text or "")), 1)
    fitted = int(max_width / (length * 0.58))
    return max(min_size, min(max_size, fitted))


def _page_role(scene: dict) -> str:
    return scene.get("page_role") or {"hero": "cover", "quote": "ending"}.get(scene.get("kind", "hero"), "content")


def _slide_filename(index: int, scene: dict) -> str:
    stage = scene.get("presentation_stage", "slide")
    role = _page_role(scene)
    return f"{index:02d}_{role}_{stage}.svg"


def _chrome(content: dict, scene: dict, accent: str, palette: dict[str, str] | None = None) -> tuple[str, str]:
    active_palette = palette or _theme_palette(scene, content)
    color = _effective_accent_hex(content, accent, active_palette)
    subtle = active_palette.get("muted", SUBTLE)
    index = scene.get("slide_index", 1)
    total = scene.get("slide_total", index)
    stage = scene.get("presentation_stage", "other")
    section = _esc(content.get("eyebrow") or STAGE_SECTION_LABEL.get(stage, "Section"))
    top = f'<rect x="0" y="0" width="1280" height="4" fill="{color}"/>'
    footer = (
        f'<g id="footer" data-pptx-bounds="96 656 1088 40">'
        f'<text x="96" y="682" font-family="{FONT}" font-size="14" fill="{subtle}">{section.upper()}</text>'
        f'<text x="1184" y="682" text-anchor="end" font-family="{FONT}" font-size="14" fill="{subtle}">{index} / {total}</text>'
        f'</g>'
    )
    return top, footer


def _hero_header_left(content: dict, accent: str, palette: dict[str, str]) -> str:
    """ZeroPrep-style hero copy column — title and subtitle on the left."""
    eyebrow = _esc(content.get("eyebrow") or "")
    raw_title = _words(content.get("title", "Untitled"), 8)
    raw_subtitle = _words(content.get("subtitle", ""), 22)
    color = _effective_accent_hex(content, accent, palette)
    title_size = _fit_title_size(raw_title, max_width=560)
    max_title_chars = max(14, int(560 / max(title_size * 0.56, 1)))
    title_lines = _wrap_lines(raw_title, max_title_chars, 2) or ["Untitled"]
    title_y = 212 if len(title_lines) > 1 else 240
    title_line_h = int(title_size * 1.15)
    title_svg = _svg_text_lines(
        96, title_y, title_lines, title_line_h, title_size, palette["title"], font_weight="700"
    )
    eyebrow_svg = (
        f'<text x="96" y="120" font-family="{FONT}" font-size="16" font-weight="600" fill="{color}" letter-spacing="2">{eyebrow.upper()}</text>'
        if eyebrow else ""
    )
    subtitle_lines = _wrap_lines(raw_subtitle, 40, 3)
    subtitle_y = max(352, title_y + len(title_lines) * title_line_h + 24)
    subtitle_svg = (
        f'<g id="subtitle" data-pptx-bounds="96 {subtitle_y - 26} 560 {len(subtitle_lines) * 34}">'
        + _svg_text_lines(96, subtitle_y, subtitle_lines, 32, 24, palette["subtitle"])
        + "</g>"
        if subtitle_lines else ""
    )
    return f'''{eyebrow_svg}
<g id="title" data-pptx-bounds="96 160 560 180">{title_svg}</g>
{subtitle_svg}'''


def _header_compact(content: dict, accent: str, palette: dict[str, str], max_width: int = 1088) -> str:
    eyebrow = _esc(content.get("eyebrow") or "")
    raw_title = _words(content.get("title", "Untitled"), 10)
    raw_subtitle = _words(content.get("subtitle", ""), 24)
    color = _effective_accent_hex(content, accent, palette)
    title_size = _fit_title_size(raw_title, max_width=max_width - 96, max_size=40, min_size=22)
    title = _esc(raw_title)
    eyebrow_svg = (
        f'<text x="96" y="108" font-family="{FONT}" font-size="14" font-weight="600" fill="{color}" letter-spacing="2">{eyebrow.upper()}</text>'
        if eyebrow else ""
    )
    max_sub_chars = 78 if max_width >= 1000 else 56
    subtitle_lines = _wrap_lines(raw_subtitle, max_sub_chars, 2)
    subtitle_svg = (
        f'<g id="subtitle" data-pptx-bounds="96 174 {max_width} 60">'
        + _svg_text_lines(96, 194, subtitle_lines, 24, 20, palette["subtitle"])
        + "</g>"
        if subtitle_lines else ""
    )
    return f'''{eyebrow_svg}
<g id="title" data-pptx-bounds="96 120 {max_width} 64"><text x="96" y="164" font-family="{FONT}" font-size="{title_size}" font-weight="700" fill="{palette["title"]}">{title}</text></g>
{subtitle_svg}'''


def _cards_block_full_width(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    items = content.get("card_items") or [{"title": c, "body": "", "icon": "•"} for c in content.get("cards", [])]
    parts = []
    cols = 2 if len(items) <= 4 else 3
    card_w = 520 if cols == 2 else 340
    gap_x = 560 if cols == 2 else 368
    max_title_chars = 36 if cols == 2 else 22
    max_body_chars = 52 if cols == 2 else 33
    for index, card in enumerate(items[:6]):
        col = index % cols
        row = index // cols
        x = 96 + col * gap_x
        y = 248 + row * 172
        title_text = _words(card.get("title", f"Point {index + 1}"), 5)
        body_text = _words(card.get("body", ""), 14)
        title_lines = _wrap_lines(title_text, max_title_chars, 1) or [f"Point {index + 1}"]
        body_lines = _wrap_lines(body_text, max_body_chars, 3)
        title_svg = _svg_text_lines(x + 18, y + 36, title_lines, 22, 18, palette["title"], font_weight="700")
        body_svg = _svg_text_lines(x + 18, y + 66, body_lines, 21, 15, palette["muted"])
        parts.append(
            f'<g id="card-{index + 1}" data-pptx-bounds="{x} {y} {card_w} 152">'
            f'<rect x="{x}" y="{y}" width="{card_w}" height="152" rx="14" fill="{palette["card_bg"]}" stroke="{palette["card_border"]}" stroke-width="1.5"/>'
            f'<rect x="{x}" y="{y}" width="{card_w}" height="5" rx="2" fill="{color}"/>'
            f'{title_svg}{body_svg}'
            f'</g>'
        )
    return "".join(parts)


def _cards_block_with_small_visual(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    items = content.get("card_items") or [{"title": c, "body": "", "icon": "•"} for c in content.get("cards", [])]
    parts = []
    for index, card in enumerate(items[:3]):
        col = index % 2
        row = index // 2
        x = 96 + col * 400
        y = 248 + row * 156
        title_text = _words(card.get("title", f"Point {index + 1}"), 5)
        body_text = _words(card.get("body", ""), 12)
        title_lines = _wrap_lines(title_text, 28, 1) or [f"Point {index + 1}"]
        body_lines = _wrap_lines(body_text, 38, 3)
        title_svg = _svg_text_lines(x + 14, y + 32, title_lines, 20, 17, palette["title"], font_weight="700")
        body_svg = _svg_text_lines(x + 14, y + 58, body_lines, 20, 14, palette["muted"])
        parts.append(
            f'<g id="card-{index + 1}" data-pptx-bounds="{x} {y} 380 138">'
            f'<rect x="{x}" y="{y}" width="380" height="138" rx="12" fill="{palette["card_bg"]}" stroke="{palette["card_border"]}" stroke-width="1.5"/>'
            f'<rect x="{x}" y="{y}" width="380" height="4" rx="2" fill="{color}"/>'
            f'{title_svg}{body_svg}'
            f'</g>'
        )
    return "".join(parts)


def _architecture_diagram_block(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    items = content.get("card_items") or []
    labels = [item.get("title", "") for item in items[:6] if item.get("title")]
    if not labels:
        labels = ["Browser", "Realtime", "Orchestrator", "State Manager", "PPT Generator", "PPTX"]
    parts = []
    y = 244
    for index, label in enumerate(labels):
        text = _esc(_words(label, 5))
        box_y = y + index * 66
        parts.append(
            f'<g id="arch-node-{index + 1}" data-pptx-bounds="320 {box_y - 6} 640 50">'
            f'<rect x="320" y="{box_y}" width="640" height="46" rx="12" fill="{palette["card_bg"]}" stroke="{color}" stroke-width="2"/>'
            f'<text x="640" y="{box_y + 29}" text-anchor="middle" font-family="{FONT}" font-size="20" font-weight="700" fill="{palette["title"]}">{text}</text>'
            f'</g>'
        )
        if index < len(labels) - 1:
            parts.append(
                f'<line x1="640" y1="{box_y + 46}" x2="640" y2="{box_y + 66}" stroke="{color}" stroke-width="2" marker-end="url(#arrow)"/>'
            )
    return (
        '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
        f'<path d="M0,0 L6,3 L0,6 Z" fill="{color}"/></marker></defs>'
        + "".join(parts)
    )


def _pipeline_horizontal_block(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    dot_text_fill = "#090A0D" if (palette.get("mode") == "dark" and color.upper() in {"#F8FAFC", "#FFFFFF"}) else "#FFFFFF"
    items = content.get("card_items") or [{"title": c, "body": "", "icon": "arrow-right"} for c in content.get("cards", [])]
    if not items:
        items = [{"title": "Input"}, {"title": "Plan"}, {"title": "Build"}, {"title": "Export"}]
    count = min(len(items), 5)
    span = 960 // max(count, 1)
    parts = [
        '<defs><marker id="pipe-arrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
        f'<path d="M0,0 L6,3 L0,6 Z" fill="{color}"/></marker></defs>'
    ]
    y = 356
    for index, card in enumerate(items[:count]):
        cx = 160 + span * index
        title_lines = _wrap_lines(_words(card.get("title", f"Step {index + 1}"), 4), 16, 2) or [f"Step {index + 1}"]
        body_lines = _wrap_lines(_words(card.get("body", ""), 10), 18, 2)
        title_svg = _svg_text_lines(cx, y + 58, title_lines, 20, 16, palette["title"], font_weight="700", text_anchor="middle")
        body_y = y + 58 + len(title_lines) * 20 + 6
        body_svg = (
            _svg_text_lines(cx, body_y, body_lines, 18, 13, palette["muted"], text_anchor="middle")
            if body_lines else ""
        )
        parts.append(
            f'<g id="pipe-{index + 1}" data-pptx-bounds="{cx - 80} {y - 36} 160 150">'
            f'<circle cx="{cx}" cy="{y}" r="34" fill="{color}"/>'
            f'<text x="{cx}" y="{y + 6}" text-anchor="middle" font-family="{FONT}" font-size="14" font-weight="700" fill="{dot_text_fill}">{index + 1}</text>'
            f'{title_svg}{body_svg}'
            f'</g>'
        )
        if index < count - 1:
            x1 = cx + 38
            x2 = 160 + span * (index + 1) - 38
            parts.append(f'<line x1="{x1}" y1="{y}" x2="{x2}" y2="{y}" stroke="{color}" stroke-width="3" marker-end="url(#pipe-arrow)"/>')
    return "".join(parts)


def _metrics_dashboard_block(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    metrics = content.get("metrics") or [{"value": "—", "label": "METRIC"}]
    parts = []
    count = min(len(metrics), 4)
    span = 1088 // max(count, 1)
    for index, metric in enumerate(metrics[:4]):
        cx = 96 + span * index + span // 2
        value = _esc(str(metric.get("value", "—")))
        label_lines = _wrap_lines(_words(metric.get("label", "METRIC"), 4).upper(), 16, 2) or ["METRIC"]
        label_svg = _svg_text_lines(cx, 408, label_lines, 18, 14, palette["muted"], font_weight="600", text_anchor="middle")
        parts.append(
            f'<g id="metric-{index + 1}" data-pptx-bounds="{cx - 120} 280 240 200">'
            f'<rect x="{cx - 110}" y="280" width="220" height="180" rx="16" fill="{palette["card_bg"]}" stroke="{palette["card_border"]}" stroke-width="1.5"/>'
            f'<text x="{cx}" y="368" text-anchor="middle" font-family="{FONT}" font-size="44" font-weight="700" fill="{color}">{value}</text>'
            f'{label_svg}'
            f'</g>'
        )
    return "".join(parts)


def _quote_typography_block(content: dict, accent: str, palette: dict[str, str]) -> str:
    color = _effective_accent_hex(content, accent, palette)
    quote_text = _words(content.get("title") or content.get("primary_idea") or "", 20)
    attribution = _esc(_words(content.get("subtitle") or "", 10))
    quote_lines = _wrap_lines(quote_text, 34, 3) or ["Quote"]
    quote_y = 290 if len(quote_lines) <= 2 else 264
    quote_svg = _svg_text_lines(
        640, quote_y, quote_lines, 50, 38, palette["title"], font_weight="700", text_anchor="middle", font_style="italic"
    )
    attrib_y = quote_y + len(quote_lines) * 50 + 24
    attrib_svg = (
        f'<text x="640" y="{attrib_y}" text-anchor="middle" font-family="{FONT}" font-size="22" fill="{palette["muted"]}">— {attribution}</text>'
        if attribution else ""
    )
    bar_y = attrib_y + 22
    return (
        f'<g id="quote" data-pptx-bounds="180 220 920 280">'
        f'{quote_svg}{attrib_svg}'
        f'<rect x="480" y="{bar_y}" width="320" height="4" rx="2" fill="{color}" opacity="0.5"/>'
        f'</g>'
    )


def _hero_focus_copy(content: dict, accent: str, palette: dict[str, str]) -> str:
    eyebrow = _esc(content.get("eyebrow") or "")
    raw_title = _words(content.get("title", "Untitled"), 8)
    raw_subtitle = _words(content.get("subtitle", ""), 22)
    color = _effective_accent_hex(content, accent, palette)
    title_size = _fit_title_size(raw_title, max_width=1020, max_size=44, min_size=26)
    eyebrow_svg = (
        f'<text x="96" y="536" font-family="{FONT}" font-size="14" font-weight="600" fill="{color}" letter-spacing="2">{eyebrow.upper()}</text>'
        if eyebrow else ""
    )
    subtitle_lines = _wrap_lines(raw_subtitle, 80, 2)
    subtitle_svg = (
        f'<g id="subtitle" data-pptx-bounds="96 590 1088 56">'
        + _svg_text_lines(96, 610, subtitle_lines, 24, 20, palette["subtitle"])
        + "</g>"
        if subtitle_lines else ""
    )
    return f'''{eyebrow_svg}
<g id="title" data-pptx-bounds="96 550 1088 60"><text x="96" y="578" font-family="{FONT}" font-size="{title_size}" font-weight="700" fill="{palette["title"]}">{_esc(raw_title)}</text></g>
{subtitle_svg}'''


def _visual_placeholder(bounds, accent: str, palette: dict[str, str]) -> str:
    color = palette.get("accent_hex") or accent_hex(accent, palette.get("mode", "light"))
    return (
        f'<g id="visual-placeholder" data-pptx-bounds="{bounds.x} {bounds.y} {bounds.width} {bounds.height}">'
        f'<rect x="{bounds.x}" y="{bounds.y}" width="{bounds.width}" height="{bounds.height}" rx="16" fill="{palette["placeholder_bg"]}" stroke="{palette["placeholder_border"]}" stroke-width="2"/>'
        f'<circle cx="{bounds.x + bounds.width // 2}" cy="{bounds.y + bounds.height // 2}" r="36" fill="{color}" opacity="0.14"/>'
        f'</g>'
    )


def _visual_image_block(image_path: Path | str, bounds, clip_id: str, palette: dict[str, str]) -> str:
    path = Path(image_path)
    if not path.is_file():
        return ""
    try:
        href = _image_data_uri(path)
    except OSError:
        return ""
    fit = "xMidYMid slice" if bounds.fit == "cover" else "xMidYMid meet"
    pad = 2
    return (
        f'<g id="slide-visual" data-pptx-bounds="{bounds.x} {bounds.y} {bounds.width} {bounds.height}">'
        f'<rect x="{bounds.x}" y="{bounds.y}" width="{bounds.width}" height="{bounds.height}" rx="16" fill="{palette["placeholder_bg"]}" stroke="{palette["placeholder_border"]}" stroke-width="1.5"/>'
        f'<defs><clipPath id="{clip_id}"><rect x="{bounds.x + pad}" y="{bounds.y + pad}" width="{bounds.width - pad * 2}" height="{bounds.height - pad * 2}" rx="14"/></clipPath></defs>'
        f'<image id="gemini-slide-visual" href="{href}" xlink:href="{href}" x="{bounds.x + pad}" y="{bounds.y + pad}" width="{bounds.width - pad * 2}" height="{bounds.height - pad * 2}" '
        f'preserveAspectRatio="{fit}" clip-path="url(#{clip_id})" data-pptx-role="hero-image"/>'
        f'</g>'
    )


def _image_data_uri(image_path: Path) -> str:
    mime = mimetypes.guess_type(str(image_path))[0] or "image/png"
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def build_scene_svg(scene: dict, background_image: Path | str | None = None) -> str:
    from presentation_generator.visual_strategy import resolve_visual_plan

    content = scene.get("content", {})
    palette = _theme_palette(scene, content)
    accent = palette.get("accent") or content.get("accent", DEFAULT_ACCENT)
    page_role = _page_role(scene)
    chrome_top, chrome_footer = _chrome(content, scene, accent, palette)
    plan = resolve_visual_plan(scene)
    clip_id = f"clip-{_esc(scene.get('id', 'slide')).replace(' ', '')[:20]}"

    strategy = plan.strategy
    if strategy == "quote_typography":
        body = _quote_typography_block(content, accent, palette)
        header = _header_compact(content, accent, palette)
    elif strategy == "architecture_diagram":
        header = _header_compact(content, accent, palette)
        body = _architecture_diagram_block(content, accent, palette)
    elif strategy == "pipeline_horizontal":
        header = _header_compact(content, accent, palette)
        body = _pipeline_horizontal_block(content, accent, palette)
    elif strategy == "metrics_dashboard":
        header = _header_compact(content, accent, palette)
        body = _metrics_dashboard_block(content, accent, palette)
    elif strategy == "cards_full_width":
        header = _header_compact(content, accent, palette)
        body = _cards_block_full_width(content, accent, palette)
    elif strategy == "cards_with_small_visual":
        header = _header_compact(content, accent, palette, max_width=780)
        body = _cards_block_with_small_visual(content, accent, palette)
    elif strategy == "hero_visual_focus":
        body = _hero_focus_copy(content, accent, palette)
        header = ""
    else:
        header = _hero_header_left(content, accent, palette)
        body = ""

    visual = ""
    if plan.visual_bounds and background_image:
        visual = _visual_image_block(background_image, plan.visual_bounds, clip_id, palette)
    elif plan.visual_bounds and plan.needs_gemini_image:
        visual = _visual_placeholder(plan.visual_bounds, accent, palette)

    return f'''<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="1280" height="720" viewBox="{CANVAS}" data-pptx-page-role="{page_role}" data-visual-strategy="{strategy}">
<rect id="background" width="1280" height="720" fill="{palette["bg"]}" data-pptx-role="background"/>
{chrome_top}
<g id="content" data-pptx-bounds="96 72 1088 560" font-family="{FONT}" fill="{palette["title"]}">{header}{body}{visual}</g>
{chrome_footer}
</svg>'''
