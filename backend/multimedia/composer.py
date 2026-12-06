"""Combine slide visuals, images, narration, and audio for video rendering."""

import json
import logging
import shutil
import subprocess
from pathlib import Path

from config import FFMPEG_PATH
from multimedia.models import MediaAsset, VideoTimeline
from multimedia.video_renderer import resolve_ffmpeg_executable
from multimedia.workspace import MediaWorkspace
from presentation_generator.scene_images import resolve_scene_image_path
from presentation_generator.slide_paths import resolve_scene_svg
from presentation_generator.visual_strategy import resolve_visual_plan
from presentation_themes import normalize_theme

LOGGER = logging.getLogger(__name__)


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    cleaned = str(hex_color or "").strip().lstrip("#")
    if len(cleaned) != 6:
        return fallback
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return fallback


class VideoComposer:
    """Prepare a render manifest from timeline + assets."""

    def __init__(self, workspace: MediaWorkspace):
        self.workspace = workspace

    def compose(self, timeline: VideoTimeline, assets: list[MediaAsset], scenes: list[dict] | None = None) -> dict:
        self.workspace.ensure()
        scene_by_id = {scene["id"]: scene for scene in scenes or []}
        segments = []
        for item in timeline.items:
            scene = scene_by_id.get(item.scene_id, {"id": item.scene_id, "slide_index": 1})
            visual = item.visual_asset or str((scene.get("metadata") or {}).get("image_path") or "")
            if not visual or not Path(visual).is_file():
                found_image = self._find_workspace_image(item.scene_id) or resolve_scene_image_path(
                    item.scene_id, timeline.session_id
                )
                if found_image:
                    visual = str(found_image)
            slide_path, slide_is_real = self.resolve_slide_asset(scene, visual_asset=visual)
            if not slide_path and item.slide_asset and Path(item.slide_asset).is_file():
                slide_path = item.slide_asset
                slide_is_real = True
                if visual and Path(visual).is_file():
                    self._overlay_visual_onto_png(Path(slide_path), scene, visual)
            render_path = self._pick_render_path(slide_path, slide_is_real, visual, item.scene_id, scene)
            segments.append(
                {
                    "scene_id": item.scene_id,
                    "duration": item.duration,
                    "slide": slide_path,
                    "visual": visual,
                    "render_path": render_path,
                    "audio": item.audio_asset,
                    "narration": item.narration_asset,
                    "transition": item.transition,
                }
            )
        manifest = {
            "session_id": timeline.session_id,
            "total_duration": timeline.total_duration,
            "segments": segments,
            "output": str(self.workspace.video_path),
        }
        self.workspace.compose_manifest_path.write_text(json.dumps(manifest, indent=2))
        return manifest

    def _find_workspace_image(self, scene_id: str) -> Path | None:
        safe = scene_id.replace("/", "_").replace(":", "_")
        images_dir = self.workspace.images_dir
        if not images_dir.is_dir():
            return None
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            candidate = images_dir / f"{safe}{ext}"
            if candidate.is_file():
                return candidate
        return None

    def _theme_palette_rgb(self, scene: dict) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
        content = scene.get("content") or {}
        raw_theme = scene.get("theme") or content.get("deck_theme")
        deck_theme = normalize_theme(raw_theme) if raw_theme else None
        if deck_theme:
            colors = deck_theme["colors"]
            return (
                _hex_to_rgb(colors["bg"], (250, 250, 250)),
                _hex_to_rgb(colors["title"], (17, 24, 39)),
                _hex_to_rgb(colors["subtitle"], (75, 85, 99)),
                _hex_to_rgb(colors["card_bg"], (255, 255, 255)),
                _hex_to_rgb(colors["card_border"], (229, 231, 235)),
                _hex_to_rgb(colors["muted"], (107, 114, 128)),
                _hex_to_rgb(deck_theme["accent_hex"], (14, 165, 233)),
            )
        accent_rgb = {
            "ember": (255, 107, 74),
            "lime": (110, 175, 40),
            "sky": (14, 165, 233),
            "violet": (139, 92, 246),
            "emerald": (16, 185, 129),
            "indigo": (99, 102, 241),
            "noir": (17, 24, 39),
        }.get(content.get("accent", "sky"), (14, 165, 233))
        return (
            (250, 250, 250),
            (17, 24, 39),
            (75, 85, 99),
            (255, 255, 255),
            (229, 231, 235),
            (107, 114, 128),
            accent_rgb,
        )

    def _paste_visual_on_image(
        self,
        image,
        scene: dict,
        visual_asset: str,
        card_border_rgb: tuple[int, int, int],
        bg_rgb: tuple[int, int, int],
    ) -> bool:
        plan = resolve_visual_plan(scene)
        img_path = Path(visual_asset) if visual_asset else None
        if not plan.visual_bounds or not img_path or not img_path.is_file():
            return False
        bounds = plan.visual_bounds
        try:
            from PIL import Image, ImageDraw, ImageOps

            with Image.open(img_path) as src:
                rgb_src = src.convert("RGB")
                if bounds.fit == "contain":
                    contained = ImageOps.contain(rgb_src, (bounds.width, bounds.height), method=Image.Resampling.LANCZOS)
                    fitted = Image.new("RGB", (bounds.width, bounds.height), color=bg_rgb)
                    offset_x = (bounds.width - contained.width) // 2
                    offset_y = (bounds.height - contained.height) // 2
                    fitted.paste(contained, (offset_x, offset_y))
                else:
                    fitted = ImageOps.fit(rgb_src, (bounds.width, bounds.height), method=Image.Resampling.LANCZOS)
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle(
                    [bounds.x, bounds.y, bounds.x + bounds.width, bounds.y + bounds.height],
                    radius=16,
                    fill=bg_rgb,
                )
                mask = Image.new("L", (bounds.width, bounds.height), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, bounds.width, bounds.height], radius=16, fill=255)
                image.paste(fitted, (bounds.x, bounds.y), mask)
                draw.rounded_rectangle(
                    [bounds.x, bounds.y, bounds.x + bounds.width, bounds.y + bounds.height],
                    radius=16,
                    outline=card_border_rgb,
                    width=2,
                )
                return True
        except Exception:
            LOGGER.warning("Failed compositing slide visual %s", visual_asset, exc_info=True)
            return False

    def _overlay_visual_onto_png(self, png_path: Path, scene: dict | None, visual_asset: str) -> None:
        if not scene or not visual_asset or not png_path.is_file() or not Path(visual_asset).is_file():
            return
        try:
            from PIL import Image

            bg_rgb, _, _, _, card_border_rgb, _, _ = self._theme_palette_rgb(scene)
            with Image.open(png_path) as base_img:
                canvas = base_img.convert("RGB")
            if canvas.size != (1280, 720):
                canvas = canvas.resize((1280, 720), Image.Resampling.LANCZOS)
            if self._paste_visual_on_image(canvas, scene, visual_asset, card_border_rgb, bg_rgb):
                canvas.save(png_path)
        except Exception:
            LOGGER.warning("Failed overlaying visual onto %s", png_path, exc_info=True)

    def resolve_slide_asset(self, scene: dict, visual_asset: str = "") -> tuple[str, bool]:
        """Return PNG path for a scene and whether it came from a real PPT SVG."""
        svg = resolve_scene_svg(scene, self.workspace.ppt_master_svg_dir)
        png = self.workspace.slide_path(scene["id"])
        if svg and self._svg_to_png(svg, png, scene=scene, visual_asset=visual_asset):
            return str(png), True
        rendered = self._render_pil_slide(png, scene, visual_asset=visual_asset)
        if rendered:
            return rendered, False
        return "", False

    def _pick_render_path(
        self,
        slide_path: str,
        slide_is_real: bool,
        visual_asset: str,
        scene_id: str,
        scene: dict | None = None,
    ) -> str:
        if slide_path and Path(slide_path).is_file():
            return slide_path
        fallback = self._render_fallback_slide(scene_id, scene, visual_asset=visual_asset)
        if fallback:
            return fallback
        if visual_asset and Path(visual_asset).is_file():
            return visual_asset
        return slide_path or visual_asset

    def _svg_to_png(self, svg_path: Path, png_path: Path, scene: dict | None = None, visual_asset: str = "") -> bool:
        png_path.parent.mkdir(parents=True, exist_ok=True)
        for converter in (self._svg_to_png_qlmanage, self._svg_to_png_rsvg, self._svg_to_png_ffmpeg):
            if converter(svg_path, png_path) and png_path.is_file():
                # Ensure the generated slide visual is composited even if the SVG used a placeholder
                # or the SVG rasterizer (e.g. FFmpeg/librsvg) skipped embedded data-URI images.
                self._overlay_visual_onto_png(png_path, scene, visual_asset)
                return True
        rendered = self._render_pil_slide(
            png_path,
            scene or {"id": svg_path.stem, "content": {"title": svg_path.stem}},
            visual_asset=visual_asset,
        )
        return bool(rendered)

    def _svg_to_png_qlmanage(self, svg_path: Path, png_path: Path) -> bool:
        if not shutil.which("qlmanage"):
            return False
        temp_dir = png_path.parent / ".svg_convert"
        temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                ["qlmanage", "-t", "-s", "1280", "-o", str(temp_dir), str(svg_path)],
                capture_output=True,
                check=True,
                timeout=30,
            )
            generated = temp_dir / f"{svg_path.name}.png"
            if generated.is_file():
                generated.replace(png_path)
                return True
        except (subprocess.SubprocessError, OSError):
            return False
        finally:
            for leftover in temp_dir.glob("*.png"):
                if leftover != png_path:
                    leftover.unlink(missing_ok=True)
        return False

    def _svg_to_png_rsvg(self, svg_path: Path, png_path: Path) -> bool:
        if not shutil.which("rsvg-convert"):
            return False
        try:
            subprocess.run(
                ["rsvg-convert", "-w", "1280", "-h", "720", "-o", str(png_path), str(svg_path)],
                capture_output=True,
                check=True,
                timeout=30,
            )
            return png_path.is_file()
        except (subprocess.SubprocessError, OSError):
            return False

    def _svg_to_png_ffmpeg(self, svg_path: Path, png_path: Path) -> bool:
        ffmpeg_exe = resolve_ffmpeg_executable(FFMPEG_PATH)
        if not ffmpeg_exe:
            return False
        try:
            subprocess.run(
                [ffmpeg_exe, "-y", "-i", str(svg_path), "-frames:v", "1", str(png_path)],
                capture_output=True,
                check=True,
                timeout=30,
            )
            return png_path.is_file()
        except (subprocess.SubprocessError, OSError):
            return False

    def _render_fallback_slide(self, scene_id: str, scene: dict | None = None, visual_asset: str = "") -> str:
        png = self.workspace.slide_path(scene_id)
        return self._render_pil_slide(
            png,
            scene or {"id": scene_id, "content": {"title": scene_id[:48]}},
            visual_asset=visual_asset,
        )

    def _render_pil_slide(self, png_path: Path, scene: dict, visual_asset: str = "") -> str:
        """Render a clean 1280x720 fallback slide via Pillow when native SVG tools are absent."""
        try:
            import textwrap
            from PIL import Image, ImageDraw, ImageFont, ImageOps

            def _font(size: int):
                for name in ("arial.ttf", "DejaVuSans.ttf"):
                    try:
                        return ImageFont.truetype(name, size)
                    except OSError:
                        continue
                return ImageFont.load_default()

            content = scene.get("content") or {}
            plan = resolve_visual_plan(scene)
            bg_rgb, title_rgb, sub_rgb, card_bg_rgb, card_border_rgb, muted_rgb, accent_rgb = self._theme_palette_rgb(scene)

            png_path.parent.mkdir(parents=True, exist_ok=True)
            image = Image.new("RGB", (1280, 720), color=bg_rgb)
            draw = ImageDraw.Draw(image)
            draw.rectangle([0, 0, 1280, 6], fill=accent_rgb)

            has_visual = self._paste_visual_on_image(image, scene, visual_asset, card_border_rgb, bg_rgb)

            eyebrow = str(content.get("eyebrow") or "").strip().upper()
            title = str(content.get("title") or scene.get("id", "Slide")).strip()
            subtitle = str(content.get("subtitle") or "").strip()

            if plan.strategy == "hero_visual_focus" and has_visual:
                y = 532
                if eyebrow:
                    draw.text((96, y), eyebrow[:48], fill=accent_rgb, font=_font(16))
                    y += 26
                draw.text((96, y), title[:60], fill=title_rgb, font=_font(34))
                y += 42
                if subtitle:
                    draw.text((96, y), subtitle[:95], fill=sub_rgb, font=_font(20))
                image.save(png_path)
                return str(png_path) if png_path.is_file() else ""

            header_wrap = 24 if plan.strategy == "hero_split_visual" else (34 if has_visual else 44)
            sub_wrap = 38 if plan.strategy == "hero_split_visual" else (54 if has_visual else 72)
            y = 180 if plan.strategy == "hero_split_visual" else 84
            if eyebrow:
                draw.text((96, y), eyebrow[:48], fill=accent_rgb, font=_font(16))
                y += 32
            for line in textwrap.wrap(title, width=header_wrap)[:3]:
                draw.text((96, y), line, fill=title_rgb, font=_font(40))
                y += 50
            if subtitle:
                y += 10
                for line in textwrap.wrap(subtitle, width=sub_wrap)[:3]:
                    draw.text((96, y), line, fill=sub_rgb, font=_font(22))
                    y += 32

            cards = content.get("card_items") or [{"title": c, "body": ""} for c in (content.get("cards") or [])]
            metrics = content.get("metrics") or []
            if plan.strategy == "pipeline_horizontal" and cards:
                py = max(y + 44, 340)
                count = min(len(cards), 5)
                span = 960 // max(count, 1)
                dot_fg = bg_rgb if sum(accent_rgb) > 540 else (255, 255, 255)
                for idx, item in enumerate(cards[:count]):
                    cx = 160 + idx * span
                    if idx < count - 1:
                        draw.line([cx + 32, py, 160 + (idx + 1) * span - 32, py], fill=accent_rgb, width=4)
                    draw.ellipse([cx - 28, py - 28, cx + 28, py + 28], fill=accent_rgb)
                    draw.text((cx - 5, py - 10), str(idx + 1), fill=dot_fg, font=_font(18))
                    step_lines = textwrap.wrap(str(item.get("title", "")), width=16)[:2]
                    for line_idx, line in enumerate(step_lines):
                        draw.text((cx - 64, py + 44 + line_idx * 22), line, fill=title_rgb, font=_font(16))
            elif metrics:
                y = max(y + 28, 320)
                for idx, metric in enumerate(metrics[:4]):
                    x = 96 + idx * 276
                    draw.rounded_rectangle([x, y, x + 252, y + 170], radius=14, fill=card_bg_rgb, outline=card_border_rgb, width=2)
                    draw.text((x + 22, y + 36), str(metric.get("value", "—"))[:10], fill=accent_rgb, font=_font(40))
                    draw.text((x + 22, y + 106), str(metric.get("label", ""))[:20].upper(), fill=muted_rgb, font=_font(15))
            elif cards:
                y = max(y + 24, 304)
                card_w = 380 if has_visual else 520
                gap_x = 400 if has_visual else 560
                for idx, card in enumerate(cards[:4]):
                    col = idx % 2
                    row = idx // 2
                    x = 96 + col * gap_x
                    cy = y + row * 158
                    draw.rounded_rectangle([x, cy, x + card_w, cy + 138], radius=14, fill=card_bg_rgb, outline=card_border_rgb, width=2)
                    draw.rectangle([x, cy, x + card_w, cy + 5], fill=accent_rgb)
                    draw.text((x + 18, cy + 22), str(card.get("title", ""))[:32], fill=title_rgb, font=_font(19))
                    body_wrap = 38 if has_visual else 50
                    body_lines = textwrap.wrap(str(card.get("body", "")), width=body_wrap)[:2]
                    for b_idx, bline in enumerate(body_lines):
                        draw.text((x + 18, cy + 56 + b_idx * 22), bline, fill=muted_rgb, font=_font(15))

            image.save(png_path)
            return str(png_path) if png_path.is_file() else ""
        except Exception:
            return ""
