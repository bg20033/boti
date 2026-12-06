import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from boti import ai


@pytest.fixture
def fake_whisper(monkeypatch):
    loads, batched = [], []

    class Model:
        def __init__(self, *args, **kwargs):
            loads.append(args)

        def transcribe(self, path, **kwargs):
            word = SimpleNamespace(start=0.0, end=0.5, word=" hello")
            segment = SimpleNamespace(start=0.0, end=0.5, text=" hello", words=[word], no_speech_prob=0.1)
            return iter([segment]), SimpleNamespace(language="en")

    class Batched:
        def __init__(self, model):
            self.model = model

        def transcribe(self, path, batch_size, **kwargs):
            batched.append(batch_size)
            return self.model.transcribe(path, **kwargs)

    ai.release_whisper()
    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model, BatchedInferencePipeline=Batched)
    )
    yield loads, batched
    ai.release_whisper()


def test_whisper_model_is_loaded_once_across_tasks(fake_whisper):
    loads, _ = fake_whisper
    for _ in range(3):
        assert ai.transcribe(Path("chunk.wav"))["segments"][0]["text"] == " hello"
    assert len(loads) == 1


def test_idle_release_frees_the_model_only_after_the_keep_window(fake_whisper):
    loads, _ = fake_whisper
    ai.transcribe(Path("chunk.wav"))
    assert ai.release_whisper(idle_seconds=300) is False
    ai._whisper["last_used"] = time.monotonic() - 301
    assert ai.release_whisper(idle_seconds=300) is True
    ai.transcribe(Path("chunk.wav"))
    assert len(loads) == 2


def test_model_in_use_is_never_released(fake_whisper):
    ai._acquire_whisper("medium", "cpu")
    try:
        assert ai.release_whisper() is False
    finally:
        ai._release_use()
    assert ai.release_whisper() is True


def test_batched_decoding_only_when_requested(fake_whisper):
    _, batched = fake_whisper
    ai.transcribe(Path("chunk.wav"))
    assert batched == []
    result = ai.transcribe(Path("chunk.wav"), batch_size=8)
    assert batched == [8] and result["segments"][0]["words"][0]["word"] == " hello"


def test_batched_windows_are_split_into_sentences_by_word_timing():
    def word(text, start, end):
        return {"word": text, "start": start, "end": end}

    window = {
        "start": 0.0,
        "end": 30.0,
        "text": " Hi there. You lost? No",
        "words": [
            word(" Hi", 0.0, 0.3),
            word(" there.", 0.3, 0.7),
            word(" You", 0.8, 1.0),
            word(" lost?", 1.0, 1.4),
            word(" No", 2.5, 2.8),
        ]
        + [word(" la", 3.5 + i * 0.5, 3.9 + i * 0.5) for i in range(30)],
    }
    parts = ai.split_segments([window])
    assert [p["text"] for p in parts[:3]] == [" Hi there.", " You lost?", " No"]
    assert len(parts) == 5 and all(p["end"] - p["start"] <= 12.5 for p in parts)
    assert sum(len(p["words"]) for p in parts) == len(window["words"])
    assert parts[1]["start"] == 0.8 and parts[1]["end"] == 1.4


def test_worker_passes_batch_size_only_for_source_transcription(monkeypatch):
    from boti.worker import Worker

    calls = []
    monkeypatch.setattr("boti.worker.transcribe", lambda *args, **kwargs: calls.append(kwargs) or {})
    worker = object.__new__(Worker)
    worker.config = SimpleNamespace(whisper_model="medium", whisper_device="cpu", whisper_batch_size=6)
    task = {"kind": "transcribe", "payload": {"audio_id": "a", "language": "sq"}}
    worker.process(task, {"a": Path("a.wav")}, Path("."))
    assert calls == [{"language": "sq", "vocabulary": "", "batch_size": 6}]


def test_rendering_job_does_not_block_the_next_vod(store, monkeypatch):
    from boti.pipeline import Pipeline

    rendering, _ = store.create_job("https://twitch.tv/videos/123", "123", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing',stage='transcribe' WHERE id=?", (rendering,))
    queued, _ = store.create_job("https://twitch.tv/videos/456", "456", ["pc-1-g1"])
    settings = store.settings()
    settings.max_active_jobs = 1
    store.save_settings(settings)
    pipeline = Pipeline(store)
    calls = []
    monkeypatch.setattr(pipeline, "ingest", lambda item: calls.append(item["id"]))
    pipeline.ingest_next()
    assert calls == []  # Still transcribing: the limit holds.
    store.execute("UPDATE jobs SET stage='render' WHERE id=?", (rendering,))
    pipeline.ingest_next()
    assert calls == [queued]


def publication(store, platform, account_status, group="pc-1-g1"):
    from boti.db import encode, uid

    job, _ = store.create_job(f"https://twitch.tv/videos/{uid()[:6]}", uid()[:8], [group])
    clip = uid()
    store.execute(
        "INSERT INTO clips(id,job_id,group_id,start,end,score,metadata,status,created,updated) "
        "VALUES (?,?,?,0,30,90,?,'ready',0,0)",
        (clip, job, group, encode({"title": "Moment"})),
    )
    account = store.one("SELECT id FROM accounts WHERE group_id=? AND platform=?", (group, platform))
    store.execute(
        "UPDATE accounts SET status=?,error=? WHERE id=?",
        (
            account_status,
            "Autorizimi u revokua" if account_status == "needs_attention" else None,
            account["id"],
        ),
    )
    store.execute(
        "INSERT INTO publications(id,clip_id,account_id,platform,created,updated) VALUES (?,?,?,?,0,0)",
        (uid(), clip, account["id"], platform),
    )


def test_broken_and_missing_accounts_are_reported_first(client, store, admin_headers):
    settings = store.settings()
    settings.publishing_enabled = True
    store.save_settings(settings)
    publication(store, "youtube", "needs_attention")
    publication(store, "instagram", "disconnected")
    publication(store, "instagram", "disconnected")
    alerts = client.get("/api/snapshot", headers=admin_headers).json()["operations"]["bottlenecks"]
    assert alerts[0].startswith("YouTube · ") and "revokua" in alerts[0] and "1 video presin" in alerts[0]
    assert any("Instagram 2" in alert for alert in alerts)


def test_long_publishing_backlog_on_connected_account_is_reported(store):
    from boti.operations import publishing_alerts

    for _ in range(25):
        publication(store, "youtube", "connected")
    snapshot = {"settings": {**store.settings().model_dump(), "publishing_enabled": True}}
    alerts = publishing_alerts(store, snapshot)
    assert any("25 video në radhë me 3/ditë ≈ 9 ditë" in alert for alert in alerts)


def test_outdated_workers_are_named(store):
    from boti import __version__
    from boti.operations import worker_version_alerts

    workers = [
        {"id": "pc-1", "last_seen": time.time(), "hardware": {"boti_version": "0.16.1"}},
        {"id": "pc-2", "last_seen": time.time(), "hardware": {"boti_version": "0.16.1"}},
        {"id": "pc-3", "last_seen": time.time(), "hardware": {"boti_version": __version__}},
        {"id": "pc-4", "last_seen": 0, "hardware": {"boti_version": "0.1"}},
    ]
    assert worker_version_alerts({"workers": workers}) == [
        f"pc-1, pc-2 punojnë me versionin 0.16.1; main-i është {__version__}. Përditësoji workerat."
    ]


def test_account_break_is_logged_as_an_error_event(store):
    import httpx

    from boti.publishing import Publisher, Reconnect

    publication(store, "youtube", "connected")
    path = store.config.root / "media" / "clip.mp4"
    path.write_bytes(b"video")
    clip = store.one("SELECT id,job_id FROM clips")
    asset = store.add_asset(clip["job_id"], path)
    store.execute("UPDATE clips SET asset_id=? WHERE id=?", (asset["id"], clip["id"]))
    store.execute("UPDATE accounts SET credentials=? WHERE platform='youtube'", (store.config.encrypt({}),))
    settings = store.settings()
    settings.publishing_enabled = True
    store.save_settings(settings)
    publisher = Publisher(store, httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))

    def revoked(*args):
        raise Reconnect("Autorizimi i YouTube u revokua")

    publisher.youtube = revoked
    publisher.tick()
    events = store.all("SELECT message FROM events WHERE level='error' AND message LIKE 'Publikimi%'")
    assert len(events) == 1 and "revokua" in events[0]["message"]
    account = store.one("SELECT status FROM accounts WHERE platform='youtube' AND group_id='pc-1-g1'")
    assert account["status"] == "needs_attention"
