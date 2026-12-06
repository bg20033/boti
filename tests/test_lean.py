import json
import time

import pytest

from boti.db import encode, uid
from boti.pipeline import Pipeline
from boti.sources import KickVOD

KICK = "https://kick.com/streamer/videos/01a1b7a3-f0e8-7254-aef0-2384158ccac2"


class Stop(Exception):
    pass


def downloader(seen, info=None):
    class Downloader:
        def __init__(self, options):
            self.options = options
            seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False, ie_key=None):
            if download:
                raise Stop
            return info or {"duration": 3600, "filesize_approx": 10**8, "title": "VOD", "uploader_id": "x"}

    return Downloader


def test_lean_ingest_downloads_a_light_copy_and_drops_full_quality_fragments(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    directory = store.config.root / "media" / job
    directory.mkdir(parents=True)
    stale = directory / "source.mp4.part"
    stale.write_bytes(b"x" * 100)  # Half of a full-quality download from before the switch.
    seen = []
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader(seen))
    with pytest.raises(Stop):
        Pipeline(store).ingest(store.one("SELECT * FROM jobs WHERE id=?", (job,)))
    assert seen[0]["format"] == KickVOD.lean_format
    assert not stale.exists()
    metadata = json.loads(store.one("SELECT metadata FROM jobs WHERE id=?", (job,))["metadata"])
    assert metadata["lean"] is True and metadata["download_estimated_bytes"] == 10**8


def test_lean_resume_keeps_its_own_fragments_and_switch_off_restores_full_quality(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    directory = store.config.root / "media" / job
    directory.mkdir(parents=True)
    store.execute("UPDATE jobs SET metadata=? WHERE id=?", (encode({"lean": True}), job))
    partial = directory / "source.mp4.part"
    partial.write_bytes(b"x")
    seen = []
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader(seen))
    pipeline = Pipeline(store)
    with pytest.raises(Stop):
        pipeline.ingest(store.one("SELECT * FROM jobs WHERE id=?", (job,)))
    assert partial.exists()
    settings = store.settings()
    settings.lean_download = False
    store.save_settings(settings)
    with pytest.raises(Stop):
        pipeline.ingest(store.one("SELECT * FROM jobs WHERE id=?", (job,)))
    assert seen[-1]["format"] == KickVOD.format and not partial.exists()


def test_resume_refetches_fragments_cut_off_by_a_restart(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    directory = store.config.root / "media" / job
    directory.mkdir(parents=True)
    store.execute("UPDATE jobs SET metadata=? WHERE id=?", (encode({"lean": True}), job))
    finished, cut_off, state = (
        directory / "source.mp4.part-Frag2",
        directory / "source.mp4.part-Frag3.part",
        directory / "source.mp4.ytdl",
    )
    for path in (finished, cut_off, state):
        path.write_bytes(b"x")
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader([]))
    with pytest.raises(Stop):
        Pipeline(store).ingest(store.one("SELECT * FROM jobs WHERE id=?", (job,)))
    assert finished.exists() and state.exists() and not cut_off.exists()


def test_a_fragment_the_cdn_refuses_to_resume_requeues_instead_of_failing(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    directory = store.config.root / "media" / job
    directory.mkdir(parents=True)
    cut_off = directory / "source.mp4.part-Frag9.part"

    class Downloader(downloader([])):
        def extract_info(self, url, download=False, ie_key=None):
            if download:
                cut_off.write_bytes(b"half")
                raise RuntimeError("[download] Got error: HTTP Error 416: Range Not Satisfiable")
            return super().extract_info(url, download, ie_key)

    monkeypatch.setattr("yt_dlp.YoutubeDL", Downloader)
    pipeline = Pipeline(store)
    for attempt in (1, 2):
        pipeline.ingest_next()
        row = store.one("SELECT status,error,metadata FROM jobs WHERE id=?", (job,))
        assert row["status"] == "queued" and "vazhdon vetë" in row["error"]
        assert json.loads(row["metadata"])["fragment_retries"] == attempt
    store.execute("UPDATE jobs SET metadata=json_set(metadata,'$.fragment_retries',20) WHERE id=?", (job,))
    pipeline.ingest_next()
    assert store.one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "failed"


def test_queue_ignores_the_stale_full_quality_estimate_of_a_lean_job(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    store.execute(
        "UPDATE jobs SET metadata=? WHERE id=?",
        (encode({"download_estimated_bytes": 60 * 1024**3, "reserve_bytes": 5 * 1024**2}), job),
    )
    pipeline = Pipeline(store)
    started = []
    monkeypatch.setattr(pipeline, "ingest", lambda row: started.append(row["id"]))
    monkeypatch.setattr(pipeline, "has_space", lambda reserve=0: reserve < 1024**3)
    pipeline.ingest_next()
    assert started == [job]
    settings = store.settings()
    settings.lean_download = False
    store.save_settings(settings)
    store.execute("UPDATE jobs SET status='queued' WHERE id=?", (job,))
    started.clear()
    pipeline.ingest_next()
    assert started == []


def lean_job(store, clips=1, lean=True):
    job, _ = store.create_job(KICK, uid()[:8], ["pc-1-g1"])
    store.execute(
        "UPDATE jobs SET status='processing',metadata=? WHERE id=?",
        (encode({"lean": lean, "channel": "kick:streamer"}), job),
    )
    (store.config.root / "media" / job).mkdir(parents=True)
    ids = []
    for index in range(clips):
        clip = uid()
        ids.append(clip)
        store.execute(
            """INSERT INTO clips(id,job_id,group_id,start,end,score,metadata,created,updated)
            VALUES (?,?,'pc-1-g1',?,?,?,?,?,?)""",
            (
                clip,
                job,
                3600 + index * 100,
                3630 + index * 100,
                90 - index,
                encode({}),
                time.time(),
                time.time(),
            ),
        )
    return store.one("SELECT * FROM jobs WHERE id=?", (job,)), ids


def test_lean_render_fetches_each_section_from_the_provider(store, monkeypatch):
    row, (clip,) = lean_job(store)
    seen, cuts = [], []
    info = {"url": "https://cdn.example/1080p60.m3u8", "http_headers": {"Referer": "https://kick.com/"}}
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader(seen, info))
    monkeypatch.setattr("boti.pipeline.cut_segment", lambda *a: pytest.fail("No local cut for lean jobs"))

    def cut_remote(streams, target, start, length):
        cuts.append((streams, start, length))
        target.write_bytes(b"1080p section")

    monkeypatch.setattr("boti.pipeline.cut_remote", cut_remote)
    pipeline = Pipeline(store)
    pipeline.prepare_renders(row, None)
    assert seen[0]["format"] == KickVOD.format
    assert cuts == [([{"url": info["url"], "http_headers": info["http_headers"]}], 3600, 30)]
    assert store.one("SELECT status FROM clips WHERE id=?", (clip,))["status"] == "rendering"
    assert store.one("SELECT count(*) n FROM tasks WHERE kind='render'")["n"] == 1
    # Stream URLs are reused for the job's next clips instead of asking the provider again.
    store.execute("UPDATE clips SET status='preparing',current_version=2 WHERE id=?", (clip,))
    pipeline.prepare_renders(row, None)
    assert len(seen) == 1 and len(cuts) == 2


def test_full_quality_jobs_still_cut_their_local_source(store, monkeypatch):
    row, _ = lean_job(store, lean=False)
    cuts = []
    monkeypatch.setattr("boti.pipeline.cut_remote", lambda *a: pytest.fail("Local source exists"))
    monkeypatch.setattr(
        "boti.pipeline.cut_segment", lambda src, dest, *a: (cuts.append(src), dest.write_bytes(b"x"))
    )
    Pipeline(store).prepare_renders(row, "source.mp4")
    assert cuts == ["source.mp4"]


def test_provider_failures_back_off_then_fail_only_that_clip(store, monkeypatch):
    row, (clip, other) = lean_job(store, clips=2)
    seen, attempts = [], []
    monkeypatch.setattr("yt_dlp.YoutubeDL", downloader(seen, {"url": "https://cdn.example/x.m3u8"}))

    def broken(streams, target, start, length):
        attempts.append(start)
        raise RuntimeError("HTTP error 403 Forbidden")

    monkeypatch.setattr("boti.pipeline.cut_remote", broken)
    pipeline = Pipeline(store)
    pipeline.prepare_renders(row, None)
    assert len(attempts) == 1  # The other clip waits instead of hammering a failing provider.
    pipeline.prepare_renders(row, None)
    assert len(attempts) == 1  # Backing off.
    for _ in range(4):
        failures, _ = pipeline._section_failures[clip]
        pipeline._section_failures[clip] = (failures, 0)
        pipeline.prepare_renders(row, None)
    assert len(attempts) == 5 and len(seen) == 5  # Expired URLs are resolved again after a failure.
    failed = store.one("SELECT status,quality_reason FROM clips WHERE id=?", (clip,))
    assert failed["status"] == "technical_failed" and "403" in failed["quality_reason"]
    assert store.one("SELECT status FROM clips WHERE id=?", (other,))["status"] == "preparing"
    assert store.one("SELECT status FROM jobs WHERE id=?", (row["id"],))["status"] == "processing"
    assert store.one("SELECT 1 FROM events WHERE level='warning' AND message LIKE ?", (f"%{clip}%",))


def test_remote_cut_seeks_early_and_trims_the_preroll(tmp_path, monkeypatch):
    from boti import media

    commands = []
    monkeypatch.setattr(media, "run", lambda command, **kwargs: commands.append(command))
    monkeypatch.setattr("pathlib.Path.replace", lambda self, target: None)
    streams = [{"url": "https://cdn.example/v.m3u8", "http_headers": {"Referer": "https://kick.com/"}}]
    media.cut_remote(streams, tmp_path / "a.mp4", 3600, 30)
    media.cut_remote(streams, tmp_path / "b.mp4", 5, 30)
    late, early = commands
    assert late[late.index("-i") - 1] == "3588.000" and late[late.index("-t") - 1] == "12.000"
    assert "Referer: https://kick.com/\r\n" in late
    assert early[early.index("-i") - 1] == "0.000" and early[early.index("-t") - 1] == "5.000"


def test_a_remux_cut_off_by_a_restart_does_not_hold_the_disk(store, monkeypatch):
    job, _ = store.create_job(KICK, "v1", ["pc-1-g1"])
    directory = store.config.root / "media" / job
    directory.mkdir(parents=True)
    finished = directory / "source.mp4"
    finished.write_bytes(b"x" * 100)
    interrupted = directory / "source.temp.mp4"
    interrupted.write_bytes(b"x" * 90)
    pipeline = Pipeline(store)
    started = []
    monkeypatch.setattr(pipeline, "ingest", lambda row: started.append(row["id"]))
    pipeline.ingest_next()
    assert started == [job] and finished.exists() and not interrupted.exists()
