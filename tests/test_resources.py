from boti.pipeline import Pipeline
from boti.resources import MemoryGate, ai_memory_blocked, memory_blocked


def test_memory_gate_resumes_with_headroom_and_supports_legacy_heartbeats():
    gate = MemoryGate()
    assert gate.check({"available_ram_gb": 1, "ram_percent": 94})["memory_paused"]
    assert gate.check({"available_ram_gb": 2.3, "ram_percent": 84})["memory_paused"]
    assert not gate.check({"available_ram_gb": 3, "ram_percent": 80})["memory_paused"]
    assert memory_blocked({"ram_gb": 16, "ram_percent": 95})
    assert not memory_blocked({})
    assert not memory_blocked({"ram_percent": float("nan")})
    assert ai_memory_blocked({"available_ram_gb": 3})
    assert not ai_memory_blocked({"available_ram_gb": 3, "ai_resident_gb": 4})
    assert not ai_memory_blocked({"available_ram_gb": 8})
    # Whisper is released before analysis, so its RAM is available to the AI model.
    assert ai_memory_blocked({"available_ram_gb": 5.2})
    assert not ai_memory_blocked({"available_ram_gb": 5.2, "whisper_resident_gb": 1.1})
    assert ai_memory_blocked({"available_ram_gb": 5.2, "whisper_resident_gb": float("nan")})


def test_whisper_footprint_is_measured_while_loaded_and_cleared_on_release(monkeypatch):
    import sys
    import types

    from boti import ai

    rss = iter([1_000_000_000, 2_200_000_000])
    monkeypatch.setattr(ai, "_process_rss", lambda: next(rss))
    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=lambda *a, **k: object())
    )
    monkeypatch.setattr(
        ai, "_whisper", {"key": None, "model": None, "users": 0, "last_used": 0.0, "bytes": 0}
    )
    assert ai.whisper_resident_gb() == 0
    ai._acquire_whisper("medium", "cpu")
    ai._release_use()
    assert ai.whisper_resident_gb() == round(1_200_000_000 / 1024**3, 3)
    assert ai.release_whisper() and ai.whisper_resident_gb() == 0


def test_memory_pressure_on_main_offloads_analysis_without_consuming_a_lease(store):
    settings = store.settings()
    settings.analysis_worker_id = "pc-1"
    store.save_settings(settings)
    store.heartbeat("pc-1", ["analyze", "render"], {"ram_gb": 16, "ram_percent": 95})
    store.heartbeat("pc-2", ["analyze", "render"], {"ram_gb": 16, "ram_percent": 50})
    job, _ = store.create_job("https://twitch.tv/videos/123", "123", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing' WHERE id=?", (job,))
    task = store.add_task(job, "analyze", "first", {})
    assert store.claim("pc-1") is None
    assert store.one("SELECT attempts FROM tasks WHERE id=?", (task,))["attempts"] == 0
    assert store.claim("pc-2")["id"] == task


def test_ingestion_waits_for_memory_then_automatically_resumes(store, monkeypatch):
    job, _ = store.create_job("https://twitch.tv/videos/123", "123", ["pc-1-g1"])
    pipeline = Pipeline(store)
    called = []
    monkeypatch.setattr(pipeline, "ingest", lambda row: called.append(row["id"]))
    monkeypatch.setattr("boti.resources.memory_sample", lambda: {"available_ram_gb": 1, "ram_percent": 95})
    pipeline.ingest_next()
    assert not called and store.one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "queued"
    monkeypatch.setattr("boti.resources.memory_sample", lambda: {"available_ram_gb": 3, "ram_percent": 80})
    pipeline.ingest_next()
    assert called == [job]


def test_remux_waits_for_temporary_copy_space_and_keeps_download(store, monkeypatch):
    job, _ = store.create_job("https://twitch.tv/videos/123", "123", ["pc-1-g1"])
    available = {"ok": True}
    pipeline = Pipeline(store)
    monkeypatch.setattr(pipeline, "has_space", lambda reserve=0: available["ok"])

    class Downloader:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False, ie_key=None):
            if download:
                source = store.config.root / "media" / job / "source.mp4"
                source.write_bytes(b"x" * 100)
                available["ok"] = False
                self.options["postprocessor_hooks"][0]({"status": "started", "postprocessor": "FixupM3u8"})
                raise AssertionError("Postprocessing should have waited before writing its second copy")
            return {"duration": 60, "filesize": 100, "title": "VOD", "uploader_id": "test"}

    monkeypatch.setattr("yt_dlp.YoutubeDL", Downloader)
    pipeline.ingest_next()
    row = store.one("SELECT status,error FROM jobs WHERE id=?", (job,))
    assert row["status"] == "queued" and "Konvertimi pret" in row["error"]
    assert (store.config.root / "media" / job / "source.mp4").is_file()


def test_model_release_does_not_load_a_cold_model(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx

    from boti.worker import Worker

    original_client = httpx.AsyncClient
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(200, json={"models": []})

    monkeypatch.setattr(
        "boti.worker.httpx.AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    worker = object.__new__(Worker)
    worker.ai_used = True
    worker.config = SimpleNamespace(ollama_url="http://localhost:11434", model="qwen3.5:4b")
    asyncio.run(worker.release_idle_ai())
    assert requests == [("GET", "/api/ps")] and not worker.ai_used
