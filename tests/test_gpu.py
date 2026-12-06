from types import SimpleNamespace

from boti.diagnosis import diagnose
from boti.worker import Worker, WorkerConfig, resolve_gpu


def config(**values):
    return WorkerConfig(id="pc-1", token="x" * 24, coordinator_url="http://main:8765", **values)


def test_a_working_gpu_moves_whisper_onto_it_and_adds_a_slot(monkeypatch):
    monkeypatch.setattr("boti.worker.cuda_whisper_error", lambda model: "")
    monkeypatch.setattr("boti.worker.gpu_info", lambda: {"name": "RTX 3060", "vram_gb": 12.0})
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    # "cpu" is what older generated configs contain; it no longer keeps a GPU idle.
    resolved, error = resolve_gpu(config(whisper_device="cpu"))
    assert error == ""
    assert (resolved.whisper_device, resolved.whisper_batch_size, resolved.slots) == ("cuda", 16, 3)


def test_without_a_usable_gpu_whisper_stays_on_the_cpu(monkeypatch):
    monkeypatch.setattr("boti.worker.cuda_whisper_error", lambda model: "Nuk u gjet GPU NVIDIA")
    monkeypatch.setattr("boti.worker.gpu_info", lambda: {})
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    resolved, error = resolve_gpu(config())
    assert error == "Nuk u gjet GPU NVIDIA"
    assert (resolved.whisper_device, resolved.whisper_batch_size, resolved.slots) == ("cpu", 8, 2)


def test_explicit_settings_and_gpu_off_are_respected(monkeypatch):
    monkeypatch.setattr("boti.worker.cuda_whisper_error", lambda model: must_not_probe())
    monkeypatch.setattr("boti.worker.gpu_info", lambda: {"name": "RTX 3060", "vram_gb": 12.0})
    resolved, error = resolve_gpu(config(gpu=False, slots=4, whisper_batch_size=2))
    assert "gpu: false" in error
    assert (resolved.whisper_device, resolved.whisper_batch_size, resolved.slots) == ("cpu", 2, 4)


def must_not_probe():
    raise AssertionError("The GPU must not be probed when it is switched off")


def worker(gpu_percent, device="cuda", vram=12.0):
    instance = object.__new__(Worker)
    instance.config = SimpleNamespace(whisper_device=device)
    instance.hardware = {"gpu": {"vram_gb": vram}}
    instance.ai_gpu_percent = gpu_percent
    return instance


def test_the_ai_model_stays_loaded_only_when_it_lives_in_spare_gpu_memory():
    assert worker(100).ai_stays_loaded() and worker(100).ai_keep_alive() == "10m"
    assert worker(100, device="cpu", vram=6).ai_stays_loaded()  # Whisper is not competing for VRAM.
    assert not worker(100, vram=6).ai_stays_loaded()  # A small card is shared with Whisper.
    assert not worker(40).ai_stays_loaded()  # Mostly in RAM: unload it for other work.
    assert not worker(None).ai_stays_loaded() and worker(None).ai_keep_alive() == "30s"


def test_diagnosis_names_a_pc_whose_gpu_sits_idle(store):
    store.heartbeat(
        "pc-2",
        ["transcribe", "analyze"],
        {"gpu": {"name": "RTX 3060"}, "whisper_device": "cpu", "gpu_error": "libcudnn", "ai_gpu_percent": 35},
    )
    store.heartbeat("pc-1", ["transcribe"], {"gpu": {"name": "RTX 3060"}, "whisper_device": "cuda"})
    found = {item["key"]: item for item in diagnose(store)["findings"]}
    assert "gpu_unused_pc-1" not in found
    evidence = " ".join(found["gpu_unused_pc-2"]["evidence"])
    assert "libcudnn" in evidence and "35%" in evidence


def test_ai_and_whisper_take_turns_on_a_small_gpu_but_video_runs_alongside():
    from boti.routing import free_kinds

    every = {"analyze", "quality", "transcribe", "repair", "render"}
    small = {"whisper_device": "cuda", "gpu": {"name": "RTX 2060", "vram_gb": 6.0}}
    large = {"whisper_device": "cuda", "gpu": {"name": "RTX 3090", "vram_gb": 24.0}}
    assert free_kinds(["analyze"], every, small) == {"render"}
    assert free_kinds(["transcribe"], every, small) == {"render"}
    assert free_kinds(["analyze"], every, large) == {"transcribe", "repair", "render"}
    assert free_kinds(["analyze"], every, {"whisper_device": "cpu"}) == {"transcribe", "repair", "render"}


def test_the_main_never_hands_a_small_gpu_pc_whisper_next_to_its_ai_task(store):
    import json

    small = {"slots": 3, "whisper_device": "cuda", "gpu": {"vram_gb": 6.0}, "quality_revision": 1}
    store.heartbeat("pc-1", ["transcribe", "analyze", "render", "quality", "repair"], small)
    job, _ = store.create_job("https://twitch.tv/videos/5", "5", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing' WHERE id=?", (job,))
    for kind in ("analyze", "transcribe"):
        store.execute(
            "INSERT INTO tasks(id,job_id,kind,task_key,payload,status,created,updated) "
            "VALUES (?,?,?,?,?, 'queued',0,0)",
            (kind, job, kind, kind, json.dumps({})),
        )
    first = store.claim("pc-1")
    assert first and store.claim("pc-1") is None


def test_a_model_held_in_gpu_memory_needs_little_ram():
    from boti.resources import ai_memory_blocked

    tight = {"available_ram_gb": 3.0}
    assert ai_memory_blocked(tight)  # CPU model: 6 GB needed.
    assert not ai_memory_blocked({**tight, "gpu": {"name": "RX 6600", "vram_gb": 8.0}})
    assert not ai_memory_blocked({**tight, "ai_gpu_percent": 100})
    # Measured partly on the CPU (a 6 GB card): back to the RAM requirement.
    assert ai_memory_blocked({**tight, "gpu": {"vram_gb": 6.0}, "ai_gpu_percent": 76})


def render_worker(device="cuda", vram=6.0):
    instance = object.__new__(Worker)
    instance.config = SimpleNamespace(whisper_device=device, whisper_model="medium")
    instance.hardware = {"gpu": {"vram_gb": vram}}
    return instance


def test_gpu_workers_transcribe_the_clip_audio_before_the_first_render(monkeypatch, tmp_path):
    calls, released = [], []
    fresh = [{"start": 0.0, "end": 1.0, "text": " exact", "words": []}]
    monkeypatch.setattr("boti.worker.transcribe", lambda *a, **k: calls.append(a) or {"segments": fresh})
    monkeypatch.setattr("boti.worker.release_whisper", lambda *a: released.append(True))
    payload = {"segments": [{"start": 0.0, "end": 1.0, "text": " drift"}], "language": "en"}
    assert render_worker().clip_captions(payload, tmp_path / "s.mp4") == fresh
    assert released  # A 6 GB card is handed back to the AI model.
    assert render_worker(device="cpu").clip_captions(payload, tmp_path / "s.mp4") is None
    assert render_worker().clip_captions({**payload, "rules": {"captions": False}}, tmp_path) is None
    assert render_worker().clip_captions({**payload, "segments": []}, tmp_path) is None
    assert len(calls) == 1


def test_a_failed_pre_render_transcription_keeps_the_existing_captions(monkeypatch, tmp_path):
    def busy(*a, **k):
        raise RuntimeError("CUDA failed with error out of memory")

    monkeypatch.setattr("boti.worker.transcribe", busy)
    monkeypatch.setattr("boti.worker.release_whisper", lambda *a: True)
    assert render_worker().clip_captions({"segments": [{"start": 0, "end": 1}]}, tmp_path) is None


def test_much_slower_cpu_transcription_is_left_to_the_gpu_pcs(store):
    import json
    import time

    from boti.db import uid

    settings = store.settings()
    settings.analysis_worker_id = None
    store.save_settings(settings)
    for worker in ("pc-1", "pc-2"):
        store.heartbeat(worker, ["transcribe", "render"], {"slots": 2, "available_ram_gb": 12})
    job, _ = store.create_job("https://twitch.tv/videos/6", "6", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing' WHERE id=?", (job,))
    now = time.time()
    for worker, seconds in (("pc-2", 160), ("pc-1", 7)):
        for _ in range(5):
            store.execute(
                "INSERT INTO tasks(id,job_id,kind,task_key,payload,status,worker_id,created,updated,started,finished) "
                "VALUES (?,?,'transcribe',?,'{}','complete',?,?,?,?,?)",
                (uid(), job, uid(), worker, now - 900, now, now - 600, now - 600 + seconds),
            )
    store.add_task(job, "transcribe", "chunk", json.dumps({}))
    store.add_task(job, "render", "clip", {})
    assert store.claim("pc-2")["kind"] == "render"
    assert store.claim("pc-1")["kind"] == "transcribe"


def test_captions_transcribed_before_render_become_the_clips_captions(store):
    import json
    import time

    from boti.db import encode, uid
    from boti.pipeline import Pipeline

    job, _ = store.create_job("https://twitch.tv/videos/7", "7", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing',review_mode='automatic' WHERE id=?", (job,))
    clip = uid()
    old = [{"start": 0.0, "end": 1.0, "text": " drift", "words": []}]
    fresh = [{"start": 0.0, "end": 1.0, "text": " exact", "words": []}]
    store.execute(
        "INSERT INTO clips(id,job_id,group_id,start,end,score,metadata,status,created,updated) "
        "VALUES (?,?,'pc-1-g1',0,30,90,?,'rendering',?,?)",
        (clip, job, encode({"title": "Moment", "segments": old}), time.time(), time.time()),
    )
    store.execute(
        "INSERT INTO clip_versions(clip_id,version,metadata,created) VALUES (?,1,?,?)",
        (clip, encode({"segments": old}), time.time()),
    )
    output = store.config.root / "media" / job / "output.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"video")
    asset = store.add_asset(job, output)["id"]
    task = store.add_task(job, "render", "r", {"clip_id": clip, "version": 1})
    store.execute(
        "UPDATE tasks SET status='complete',result=? WHERE id=?",
        (encode({"asset_id": asset, "segments": fresh}), task),
    )
    Pipeline(store).accept_renders(store.one("SELECT * FROM jobs WHERE id=?", (job,)))
    row = store.one("SELECT metadata,status FROM clips WHERE id=?", (clip,))
    assert json.loads(row["metadata"])["segments"] == fresh and row["status"] == "checking"
    version = store.one("SELECT metadata FROM clip_versions WHERE clip_id=?", (clip,))
    assert json.loads(version["metadata"])["segments"] == fresh


def test_a_cpu_whisper_pc_with_little_ram_analyses_but_leaves_final_checks_to_others():
    from boti.resources import ai_memory_blocked, quality_memory_blocked

    main = {"available_ram_gb": 2.8, "gpu": {"name": "RX 6600", "vram_gb": 8.0}, "whisper_device": "cpu"}
    assert not ai_memory_blocked(main) and quality_memory_blocked(main)
    assert not quality_memory_blocked({**main, "available_ram_gb": 6.0})
    assert not quality_memory_blocked({**main, "whisper_device": "cuda"})


def test_whisper_on_the_cpu_of_an_amd_pc_is_expected_not_a_fault(store):
    store.heartbeat(
        "main-local",
        ["transcribe", "analyze"],
        {
            "gpu": {"name": "AMD Radeon RX 6600", "vram_gb": 8.0},
            "whisper_device": "cpu",
            "ai_gpu_percent": 100,
        },
    )
    store.heartbeat(
        "pc-1",
        ["analyze"],
        {"gpu": {"name": "RTX 2060", "vram_gb": 6.0}, "whisper_device": "cuda", "ai_gpu_percent": 76},
    )
    found = {item["key"]: item for item in diagnose(store)["findings"]}
    assert "gpu_unused_main-local" not in found
    partly = found["gpu_unused_pc-1"]
    assert partly["severity"] == "medium" and any("OLLAMA_FLASH_ATTENTION" in fix for fix in partly["fixes"])
