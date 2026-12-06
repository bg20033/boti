"""Every PC is kept busy: parallel slots, the main helping out, and AI going to the fast PC."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from boti.db import encode, uid

ALL = ["transcribe", "analyze", "render", "quality", "repair"]


def online(store, worker, slots=1, **hardware):
    store.heartbeat(worker, ALL, {"render_revision": 9, "quality_revision": 1, "slots": slots, **hardware})


@pytest.fixture
def job(store):
    settings = store.settings()
    settings.analysis_worker_id = "pc-1"
    settings.quality_worker_id = None
    store.save_settings(settings)
    job_id, _ = store.create_job("https://twitch.tv/videos/123", "123", ["pc-1-g1"])
    store.execute("UPDATE jobs SET status='processing' WHERE id=?", (job_id,))
    return job_id


def test_a_two_slot_pc_runs_tasks_that_use_different_resources(store, job):
    online(store, "pc-1")
    online(store, "pc-2", slots=2)
    for kind in ("transcribe", "transcribe", "render"):
        store.add_task(job, kind, uid(), {})
    assert store.claim("pc-2")["kind"] == "render"  # Render is handed out before transcription.
    assert store.claim("pc-2")["kind"] == "transcribe"  # Second slot: a different resource.
    assert store.claim("pc-2") is None  # Both slots taken.


def test_one_slot_and_old_workers_keep_running_one_task(store, job):
    online(store, "pc-1")
    store.heartbeat("pc-2", ALL, {"render_revision": 9})  # 0.18 worker: no "slots" reported.
    store.add_task(job, "transcribe", "a", {})
    store.add_task(job, "render", "b", {})
    assert store.claim("pc-2") is not None
    assert store.claim("pc-2") is None


def test_the_same_resource_never_runs_twice_on_one_pc(store, job):
    online(store, "pc-1")
    online(store, "pc-2", slots=3)
    store.add_task(job, "transcribe", "a", {})
    store.add_task(job, "repair", "b", {})  # Repair also uses Whisper.
    assert store.claim("pc-2")["kind"] == "repair"
    assert store.claim("pc-2") is None


def test_main_helps_when_no_remote_can_start_that_kind_even_with_a_free_slot(store, job):
    online(store, "pc-1")
    online(store, "pc-2", slots=2)
    store.add_task(job, "transcribe", "a", {})
    store.add_task(job, "transcribe", "b", {})
    assert store.claim("pc-1") is None  # pc-2 can still transcribe.
    assert store.claim("pc-2")["kind"] == "transcribe"
    # pc-2 still has a slot, but not for Whisper: the main takes the waiting transcript.
    assert store.claim("pc-1")["kind"] == "transcribe"


def slow_history(store, job, slow="pc-2", fast="pc-3", kind="analyze"):
    now = time.time()
    for worker, seconds in ((slow, 300), (fast, 30)):
        for _ in range(5):
            store.execute(
                "INSERT INTO tasks(id,job_id,kind,task_key,payload,status,worker_id,created,updated,started,finished) "
                "VALUES (?,?,?,?,'{}','complete',?,?,?,?,?)",
                (uid(), job, kind, uid(), worker, now - 7200, now, now - 7000, now - 7000 + seconds),
            )


def test_ai_goes_to_the_much_faster_pc_and_the_slow_one_keeps_executing(store, job):
    settings = store.settings()
    settings.analysis_worker_id = None
    store.save_settings(settings)
    online(store, "pc-2", available_ram_gb=12)
    online(store, "pc-3", available_ram_gb=12)
    slow_history(store, job)
    store.add_task(job, "analyze", "a", {})
    store.add_task(job, "transcribe", "b", {})
    assert store.claim("pc-2")["kind"] == "transcribe"
    assert store.claim("pc-3")["kind"] == "analyze"


def test_a_pc_whose_gpu_was_fixed_gets_ai_work_back_at_once(store, job):
    settings = store.settings()
    settings.analysis_worker_id = None
    store.save_settings(settings)
    online(store, "pc-2", available_ram_gb=12)
    online(store, "pc-3", available_ram_gb=12)
    slow_history(store, job)  # pc-2 was 10x slower...
    now = time.time()
    for _ in range(5):  # ...until its GPU worked again: its latest analyses are as fast as pc-3's.
        store.execute(
            "INSERT INTO tasks(id,job_id,kind,task_key,payload,status,worker_id,created,updated,started,finished) "
            "VALUES (?,?,?,?,'{}','complete','pc-2',?,?,?,?)",
            (uid(), job, "analyze", uid(), now - 600, now, now - 100, now - 70),
        )
    store.add_task(job, "analyze", "a", {})
    assert store.claim("pc-2")["kind"] == "analyze"


def test_old_slow_timings_expire_so_the_pc_is_measured_again(store, job):
    settings = store.settings()
    settings.analysis_worker_id = None
    store.save_settings(settings)
    online(store, "pc-2", available_ram_gb=12)
    online(store, "pc-3", available_ram_gb=12)
    slow_history(store, job)
    store.execute("UPDATE tasks SET finished=finished-?,started=started-?", (4 * 3600, 4 * 3600))
    store.add_task(job, "analyze", "a", {})
    assert store.claim("pc-2")["kind"] == "analyze"


def test_slow_pc_still_does_ai_when_the_fast_one_cannot(store, job):
    settings = store.settings()
    settings.analysis_worker_id = None
    store.save_settings(settings)
    online(store, "pc-2", available_ram_gb=12)
    online(store, "pc-3", available_ram_gb=3)  # Not enough RAM for the AI model right now.
    slow_history(store, job)
    store.add_task(job, "analyze", "a", {})
    assert store.claim("pc-2")["kind"] == "analyze"


def test_heartbeat_extends_every_lease_and_reports_only_the_lost_one(client, store, job, worker_headers):
    online(store, "pc-2", slots=2)
    store.add_task(job, "transcribe", "a", {})
    store.add_task(job, "render", "b", {})
    first, second = store.claim("pc-2"), store.claim("pc-2")
    store.execute("UPDATE tasks SET lease_expires=0 WHERE id=?", (second["id"],))
    response = client.post(
        "/api/worker/heartbeat",
        headers=worker_headers["pc-2"],
        json={
            "capabilities": ALL,
            "hardware": {"slots": 2, "render_revision": 9},
            "leases": [
                {"task_id": first["id"], "lease_token": first["lease_token"]},
                {"task_id": second["id"], "lease_token": second["lease_token"]},
            ],
        },
    )
    assert response.status_code == 200 and response.json()["lost"] == [second["id"]]
    lease = store.one("SELECT lease_expires FROM tasks WHERE id=?", (first["id"],))["lease_expires"]
    assert lease > time.time() + 60


def test_worker_fills_both_slots_and_claims_again_when_one_frees(monkeypatch):
    from boti.worker import Worker

    worker = object.__new__(Worker)
    worker.config = SimpleNamespace(
        id="pc-test", slots=2, memory_min_available_gb=2, memory_max_percent=90, whisper_keep_seconds=300
    )
    worker.memory_gate = SimpleNamespace(check=lambda **_: {"memory_paused": False})
    worker.active, worker.lost, worker.running = {}, set(), set()
    worker.stopped = asyncio.Event()
    worker.hardware = {"capabilities": ALL}
    queue = [
        {"id": "t1", "kind": "transcribe"},
        {"id": "t2", "kind": "render"},
        {"id": "t3", "kind": "render"},
    ]
    peak, finished = [0], []

    class Response:
        def __init__(self, task):
            self.task = task

        def raise_for_status(self):
            pass

        def json(self):
            return {"task": self.task}

    class Client:
        async def post(self, path):
            if not queue and len(finished) == 3:
                worker.stopped.set()
            return Response(queue.pop(0) if queue else None)

        async def aclose(self):
            pass

    async def execute(task):
        worker.active[task["id"]] = task
        peak[0] = max(peak[0], len(worker.active))
        await asyncio.sleep(0.05)
        worker.active.pop(task["id"])
        finished.append(task["id"])

    async def idle(*_):
        return False

    worker.client = Client()
    worker.execute_task = execute
    worker.heartbeat = lambda: idle()
    monkeypatch.setattr("boti.archive.service", lambda _: idle())
    monkeypatch.setattr("boti.purge.service_one", idle)
    monkeypatch.setattr("boti.worker.release_whisper", lambda *_: False)

    async def wait(seconds=5):
        if worker.running:
            await asyncio.wait(worker.running, timeout=0.2, return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(0.01)

    worker.wait_for_slot = wait
    asyncio.run(asyncio.wait_for(worker.run(), 5))
    assert peak[0] == 2 and sorted(finished) == ["t1", "t2", "t3"]


def test_ingest_recovers_from_a_locked_database_instead_of_failing_the_vod(store, monkeypatch):
    from boti.pipeline import Pipeline

    job_id, _ = store.create_job("https://twitch.tv/videos/77", "77", ["pc-1-g1"])
    pipeline = Pipeline(store)

    def locked(row):
        store.execute("UPDATE jobs SET status='downloading' WHERE id=?", (row["id"],))
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pipeline, "ingest", locked)
    pipeline.ingest_next()
    row = store.one("SELECT status,error FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "queued" and "e zënë" in row["error"]
    # A status update lost to the lock is repaired on the next round.
    store.execute("UPDATE jobs SET status='downloading' WHERE id=?", (job_id,))
    monkeypatch.setattr(pipeline, "ingest", lambda row: None)
    pipeline.ingest_next()
    assert store.one("SELECT status FROM jobs WHERE id=?", (job_id,))["status"] == "queued"


def finished_vod(store):
    job_id, _ = store.create_job("https://twitch.tv/videos/88", "88", ["pc-1-g1"])
    store.execute(
        "UPDATE jobs SET status='complete',completed=?,metadata=? WHERE id=?",
        (time.time() - 30 * 86400, encode({}), job_id),
    )
    directory = store.config.root / "media" / job_id
    directory.mkdir(parents=True)
    source = directory / "source.mp4"
    source.write_bytes(b"x" * 10)
    return job_id, source


def test_source_cleanup_deletes_files_after_releasing_the_database(store, monkeypatch):
    from pathlib import Path

    from boti.retention import cleanup_sources

    job_id, source = finished_vod(store)
    original = Path.unlink
    seen = []

    def unlink(self, *args, **kwargs):
        # Another writer must get in while the file is removed.
        store.execute("UPDATE settings SET value=value WHERE key='config'")
        seen.append(self.name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = cleanup_sources(store, job_id)
    assert result["jobs_cleaned"] == 1 and seen == ["source.mp4"] and not source.exists()
    assert json.loads(store.one("SELECT metadata FROM jobs WHERE id=?", (job_id,))["metadata"])[
        "originals_cleaned"
    ]


def test_source_cleanup_retries_a_file_windows_still_holds(store, monkeypatch):
    from pathlib import Path

    from boti.retention import cleanup_sources

    job_id, source = finished_vod(store)

    def held(self, *args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "unlink", held)
    assert cleanup_sources(store, job_id)["retry_jobs"] == 1 and source.exists()
    metadata = json.loads(store.one("SELECT metadata FROM jobs WHERE id=?", (job_id,))["metadata"])
    assert "originals_cleaned" not in metadata  # The next sweep tries again.


def test_finished_work_survives_a_restart_of_the_main():
    import httpx

    from boti.worker import Worker

    worker = object.__new__(Worker)
    worker.stopped = asyncio.Event()
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("main restarting")
        return "uploaded"

    assert asyncio.run(worker.across_restarts(flaky, pause=0)) == "uploaded" and len(calls) == 3

    async def broken():
        raise httpx.HTTPStatusError("bad", request=httpx.Request("GET", "http://x"), response=None)

    with pytest.raises(httpx.HTTPStatusError):  # A real refusal from the main is not retried.
        asyncio.run(worker.across_restarts(broken, pause=0))
