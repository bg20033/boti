"""Estimate complete source storage before downloading a long VOD."""

import math


def source_bytes(info):
    for key in ("filesize", "filesize_approx"):
        value = info.get(key)
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return int(value)
    duration, bitrate = info.get("duration"), info.get("tbr")
    if all(type(n) in (int, float) and math.isfinite(n) and n > 0 for n in (duration, bitrate)):
        return int(duration * bitrate * 1000 / 8)
    return 0


def downloaded_source_bytes(directory):
    size = 0
    for path in directory.glob("source.*"):
        try:
            if (
                "-Frag" not in path.name
                and ".temp." not in path.name
                and path.suffix in {".mp4", ".webm", ".mkv", ".part"}
                and path.is_file()
            ):
                size = max(size, path.stat().st_size)
        except OSError:
            pass
    return size


def postprocess_reserve(metadata, directory):
    # A durable checkpoint is written only after yt-dlp's remux/fixup completed.
    if (directory / "download.json").is_file():
        return 0
    return max(metadata.get("download_estimated_bytes", 0), downloaded_source_bytes(directory))


def lean_download(settings, job):
    """Kick/Twitch/YouTube jobs download a 360p analysis copy; clips are fetched at Settings.video.source_quality later."""
    return bool(
        settings.lean_download
        and job.get("provider") in {"kick", "twitch", "youtube"}
        and job.get("run_mode") != "trial"
    )


def queued_reserve(metadata, directory, lean):
    if lean and not metadata.get("lean"):
        # The estimate and any partial file belong to the full-quality download, which the light
        # copy replaces; its real size is measured again on probe.
        return metadata.get("reserve_bytes", 0)
    return ingest_reserve(metadata, directory)


def ingest_reserve(metadata, directory):
    estimate = metadata.get("download_estimated_bytes", 0)
    downloaded = downloaded_source_bytes(directory)
    return (
        metadata.get("reserve_bytes", 0)
        + max(0, estimate - downloaded)
        + postprocess_reserve(metadata, directory)
    )
