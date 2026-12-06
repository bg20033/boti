import json
import shutil

import pytest
from test_lean import downloader, lean_job

from boti.config import Settings
from boti.media import run, validate_output
from boti.pipeline import Pipeline
from boti.sources import ADAPTERS, KickVOD, YouTubeVideo, source_format
from boti.styles import render_revision
from boti.video import VideoQuality, frame_size, output_size


def test_one_central_setting_holds_both_resolutions_and_defaults_to_720p():
    video = Settings().video
    assert (video.source_quality, video.output_resolution) == (720, 720)
    assert video.output() == {"width": 720, "height": 1280}
    assert frame_size(720, "landscape") == (1280, 720) and frame_size(1080) == (1080, 1920)
    assert output_size({}) == (1080, 1920)  # Renders queued before the setting existed.
    assert output_size({"output": {"width": 720, "height": 1280}}) == (720, 1280)
    with pytest.raises(ValueError):
        output_size({"output": {"width": 721, "height": 1280}})  # Never a stretched or odd frame.


def test_source_quality_follows_its_own_setting_independently_of_the_export():
    video = VideoQuality(source_quality=1080, output_resolution=720)
    assert source_format(KickVOD, video) == "best[height<=1080]/best"
    assert source_format(KickVOD, VideoQuality()) == KickVOD.format == "best[height<=720]/best"
    assert "bestvideo[height<=720][vcodec^=avc1]" in source_format(YouTubeVideo, VideoQuality())
    # The analysis copy stays light whatever the clip quality.
    assert source_format(ADAPTERS["twitch"], video, lean=True) == "best[height<=360]/worst"


def test_clip_sources_and_render_payloads_follow_the_central_settings(store, monkeypatch):
    row, _ = lean_job(store)
    seen = []
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader(seen, {"url": "https://cdn.example/x.m3u8"}))
    monkeypatch.setattr("boti.pipeline.cut_remote", lambda streams, target, *a: target.write_bytes(b"x"))
    settings = store.settings()
    settings.video = VideoQuality(source_quality=1080, output_resolution=1080)
    store.save_settings(settings)
    Pipeline(store).prepare_renders(row, None)
    payload = json.loads(store.one("SELECT payload FROM tasks WHERE kind='render'")["payload"])
    assert seen[0]["format"] == "best[height<=1080]/best"
    assert payload["output"] == {"width": 1080, "height": 1920}
    # Only workers that size their renders may take it; older ones always made 1080x1920.
    assert payload["render_revision"] == render_revision(payload) == 5


def test_settings_api_round_trips_the_video_settings(client, admin_headers):
    settings = client.get("/api/snapshot", headers=admin_headers).json()["settings"]
    assert settings["video"]["output_resolution"] == 720
    body = {**settings, "video": {**settings["video"], "source_quality": 1080}}
    assert client.put("/api/settings", headers=admin_headers, json=body).status_code == 200
    assert (
        client.get("/api/snapshot", headers=admin_headers).json()["settings"]["video"]["source_quality"]
        == 1080
    )
    body["video"]["output_resolution"] = 900
    assert client.put("/api/settings", headers=admin_headers, json=body).status_code == 422


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
@pytest.mark.parametrize("resolution", [720, 1080])
def test_render_exports_the_configured_size_without_changing_timing(tmp_path, resolution):
    from boti.media import render

    source = tmp_path / "source.mp4"
    run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000",
            "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(source),
        ]
    )  # fmt: skip
    payload = {
        "start": 100,
        "end": 106,
        "output": VideoQuality(output_resolution=resolution).output(),
        "segments": [{"start": 0.5, "end": 2.5, "text": " Hello there"}],
        "rules": {"min_seconds": 5, "max_seconds": 20},
    }
    result = render(source, tmp_path / "out.mp4", payload)
    assert (result["width"], result["height"]) == frame_size(resolution)
    assert abs(result["duration"] - 6) < 0.1
    assert result["audio"]["cleanup"].startswith("highpass")
    with pytest.raises(ValueError, match="H.264/AAC"):
        validate_output(tmp_path / "out.mp4", 6, 5, 20, frame_size(1080 if resolution == 720 else 720))
