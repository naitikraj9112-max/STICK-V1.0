"""Render final MP4 using FFmpeg."""

import logging
import shutil
import subprocess
from pathlib import Path

from config import FFMPEG_PATH, VIDEO_OUTPUT_FORMAT
from multimedia.models import VideoGenerationResult
from multimedia.timeline import _audio_duration

LOGGER = logging.getLogger(__name__)

_VIDEO_SCALE_FILTER = (
    "scale=1280:720:force_original_aspect_ratio=decrease,"
    "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
)


def resolve_ffmpeg_executable(configured: str = FFMPEG_PATH) -> str | None:
    """Resolve FFmpeg from PATH/explicit setting, falling back to bundled imageio-ffmpeg."""
    target = (configured or "ffmpeg").strip()
    found = shutil.which(target)
    if found:
        return found
    explicit = Path(target)
    if explicit.is_file():
        return str(explicit)
    if target != FFMPEG_PATH:
        return None
    try:
        import imageio_ffmpeg

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).is_file():
            return bundled
    except Exception:
        LOGGER.debug("imageio-ffmpeg fallback unavailable", exc_info=True)
    return None


class VideoRenderer:
    """Production local renderer; uses PATH FFmpeg or bundled imageio-ffmpeg."""

    def __init__(self, ffmpeg_path: str = FFMPEG_PATH):
        self.ffmpeg_path = ffmpeg_path

    @property
    def resolved_ffmpeg_path(self) -> str | None:
        return resolve_ffmpeg_executable(self.ffmpeg_path)

    @property
    def available(self) -> bool:
        return bool(self.resolved_ffmpeg_path)

    def render(self, manifest: dict, output_path: Path, correlation_id: str = "-") -> VideoGenerationResult:
        ffmpeg_exe = self.resolved_ffmpeg_path
        if not ffmpeg_exe:
            return VideoGenerationResult(
                status="error",
                message="FFmpeg is not available on this system.",
                error_code="VIDEO_RENDERER_UNAVAILABLE",
            )
        segments = manifest.get("segments") or []
        if not segments:
            return VideoGenerationResult(
                status="error",
                message="No timeline segments to render.",
                error_code="EMPTY_TIMELINE",
            )
        output_path = Path(output_path)
        if VIDEO_OUTPUT_FORMAT != "mp4":
            output_path = output_path.with_suffix(f".{VIDEO_OUTPUT_FORMAT}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        work_dir = output_path.parent / "video"
        work_dir.mkdir(parents=True, exist_ok=True)

        segment_files: list[Path] = []
        try:
            for index, segment in enumerate(segments):
                segment_path = work_dir / f"segment_{index:03d}.mp4"
                self._render_segment(ffmpeg_exe, segment, segment_path, correlation_id)
                segment_files.append(segment_path)
            self._concat_segments(ffmpeg_exe, segment_files, output_path, correlation_id)
            return VideoGenerationResult(
                status="ready",
                message=f"Video rendered · {len(segments)} scenes",
                artifact_path=str(output_path),
            )
        except subprocess.TimeoutExpired as error:
            LOGGER.exception("[%s] video render timed out", correlation_id)
            return VideoGenerationResult(
                status="error",
                message=f"Video rendering timed out after {int(error.timeout)}s on this server CPU. Please retry.",
                error_code="VIDEO_RENDER_FAILED",
            )
        except subprocess.CalledProcessError as error:
            stderr_text = (
                error.stderr.decode("utf-8", errors="replace")
                if isinstance(error.stderr, bytes)
                else str(error.stderr or "")
            )
            last_line = next((line.strip() for line in reversed(stderr_text.splitlines()) if line.strip()), "")
            LOGGER.exception("[%s] ffmpeg failed rc=%s stderr=%s", correlation_id, error.returncode, last_line[:240])
            detail = last_line[:180] if last_line else f"FFmpeg exited with code {error.returncode}."
            return VideoGenerationResult(
                status="error",
                message=f"Video rendering failed: {detail}",
                error_code="VIDEO_RENDER_FAILED",
            )
        except Exception as error:
            LOGGER.exception("[%s] video render failed", correlation_id)
            return VideoGenerationResult(
                status="error",
                message=str(error),
                error_code="VIDEO_RENDER_FAILED",
            )

    def _render_segment(self, ffmpeg_exe: str, segment: dict, output: Path, correlation_id: str) -> None:
        duration = max(1.0, float(segment.get("duration") or 6.0))
        slide = segment.get("render_path") or segment.get("slide") or segment.get("visual") or ""
        audio = segment.get("audio") or ""
        if not slide or not Path(slide).is_file():
            raise RuntimeError(f"No visual for scene {segment.get('scene_id')}")

        has_audio = bool(audio and Path(audio).is_file())
        if has_audio:
            measured = _audio_duration(audio)
            if measured and measured > 0:
                duration = max(duration, measured + 0.35)

        command = [
            ffmpeg_exe,
            "-y",
            "-loop",
            "1",
            "-framerate",
            "1",
            "-t",
            f"{duration:.2f}",
            "-i",
            slide,
        ]
        if has_audio:
            command.extend(["-i", audio])
        else:
            command.extend(
                [
                    "-f",
                    "lavfi",
                    "-t",
                    f"{duration:.2f}",
                    "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=44100",
                ]
            )
        command.extend(
            [
                "-vf",
                _VIDEO_SCALE_FILTER,
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-threads",
                "2",
                "-r",
                "12",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "128k",
                "-shortest",
                str(output),
            ]
        )
        subprocess.run(command, capture_output=True, check=True, timeout=120)

    def _concat_segments(self, ffmpeg_exe: str, segments: list[Path], output: Path, correlation_id: str) -> None:
        concat_file = output.parent / "video" / "concat.txt"
        lines = []
        for path in segments:
            safe_posix = path.resolve().as_posix().replace("'", "'\\''")
            lines.append(f"file '{safe_posix}'")
        concat_file.write_text("\n".join(lines), encoding="utf-8")
        subprocess.run(
            [
                ffmpeg_exe,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(output),
            ],
            capture_output=True,
            check=True,
            timeout=180,
        )
        LOGGER.info("[%s] video concat complete path=%s segments=%s", correlation_id, output, len(segments))
