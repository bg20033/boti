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
