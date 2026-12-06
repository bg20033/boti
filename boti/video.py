"""The one place for video resolutions: what is downloaded and what is exported.

Change them in Settings (`video`), via the dashboard or PUT /api/settings:

    source_quality     SOURCE_DOWNLOAD_QUALITY: highest source height fetched for clips (lean jobs
                       cut each clip from the provider at this height; full downloads use it too).
    output_resolution  OUTPUT_RESOLUTION: short side of every export. 720 gives 720x1280 vertical
                       (1280x720 landscape); 1080 gives 1080x1920.
    analysis_quality   Height of the light copy used only for transcription and AI analysis. It never
                       reaches an export, so it stays small to save disk and bandwidth.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

DEFAULT_SOURCE_QUALITY = 720
DEFAULT_OUTPUT_RESOLUTION = 720
DEFAULT_ANALYSIS_QUALITY = 360
# Renders queued before resolutions were configurable carry no size and were made at 1080x1920.
LEGACY_OUTPUT = (1080, 1920)
# Workers older than this revision always render 1080x1920 and must not receive sized renders.
SIZED_RENDER_REVISION = 5


class VideoQuality(BaseModel):
    source_quality: Literal[480, 720, 1080, 1440] = DEFAULT_SOURCE_QUALITY
    output_resolution: Literal[720, 1080] = DEFAULT_OUTPUT_RESOLUTION
    analysis_quality: Literal[240, 360, 480, 720] = DEFAULT_ANALYSIS_QUALITY

    def output(self) -> dict:
        width, height = frame_size(self.output_resolution)
        return {"width": width, "height": height}


def frame_size(resolution: int, orientation: str = "vertical") -> tuple[int, int]:
    """16:9 frame whose short side is `resolution`, e.g. 720 -> (720, 1280) vertical."""
    long_side = round(resolution * 16 / 9 / 2) * 2
    return (resolution, long_side) if orientation == "vertical" else (long_side, resolution)


ALLOWED_OUTPUTS = {frame_size(value) for value in (720, 1080)}


def output_size(payload: dict | None) -> tuple[int, int]:
    """Export size a render payload asks for; legacy payloads keep 1080x1920."""
    requested = (payload or {}).get("output") or {}
    size = (requested.get("width"), requested.get("height"))
    if not requested:
        return LEGACY_OUTPUT
    if size not in ALLOWED_OUTPUTS:
        raise ValueError(f"Rezolucion i panjohur i eksportit: {size[0]}×{size[1]}")
    return size


def format_selector(height: int, youtube: bool = False) -> str:
    """yt-dlp format choice: the best stream up to `height`, never stretched up."""
    if youtube:
        # H.264 + AAC first: no transcode before cutting. Separate streams are merged by FFmpeg.
        return (
            f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
        )
    return f"best[height<={height}]/best"


def analysis_selector(height: int, youtube: bool = False) -> str:
    """Light copy for analysis: falls back to the smallest stream rather than a large one."""
    if youtube:
        return f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<={height}]/worst"
    return f"best[height<={height}]/worst"


def bitrate_scale(size: tuple[int, int]) -> float:
    """Bitrate budget relative to 1080x1920 for the same visual quality per pixel."""
    return size[0] * size[1] / (1080 * 1920)
