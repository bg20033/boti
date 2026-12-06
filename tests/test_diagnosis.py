import json
import time

from boti.db import encode, uid
from boti.diagnosis import diagnose


def ready_clips(store, count, group="pc-1-g1", status="ready"):
    job, _ = store.create_job(f"https://twitch.tv/videos/{uid()[:6]}", uid()[:8], [group])
    now = time.time()
    for _ in range(count):
        store.execute(
            "INSERT INTO clips(id,job_id,group_id,start,end,score,metadata,status,created,updated) "
            "VALUES (?,?,?,0,30,90,?,?,?,?)",
            (uid(), job, group, encode({"title": "Moment"}), status, now - 3600, now - 3000),
        )
    return job


def finished_task(store, job, worker, kind, seconds):
    now = time.time()
    store.execute(
        "INSERT INTO tasks(id,job_id,kind,task_key,payload,status,worker_id,created,updated,started,finished) "
        "VALUES (?,?,?,?,'{}','complete',?,?,?,?,?)",
        (uid(), job, kind, uid(), worker, now - 7200, now, now - 7000, now - 7000 + seconds),
    )


def keys(report):
    return [item["key"] for item in report["findings"]]


def enable_publishing(store):
    settings = store.settings()
    settings.publishing_enabled = True
    store.save_settings(settings)


def test_no_connected_account_is_the_critical_bottleneck(store):
    enable_publishing(store)
    ready_clips(store, 12)
    report = diagnose(store)
    assert report["bottleneck"] == "publish"
    first = report["findings"][0]
    assert first["key"] == "no_accounts" and first["severity"] == "critical"
    assert first["evidence"][0].startswith("12 klipe gati")
    assert any("In production" in fix for fix in first["fixes"])


def test_connected_groups_set_publishing_capacity(store):
    enable_publishing(store)
    ready_clips(store, 3)
    store.execute(
        "UPDATE accounts SET status='connected',settings=? WHERE group_id='pc-1-g1' AND platform='youtube'",
        (json.dumps({"daily_limit": 5}),),
    )
    report = diagnose(store)
    publish = next(stage for stage in report["chain"] if stage["key"] == "publish")
    assert publish["per_day"] == 5 and "no_accounts" not in keys(report)


def stuck_kick_vod(store, metadata, c="a"):
    job, _ = store.create_job(
        "https://kick.com/streamer/videos/" + c * 8 + f"-{c * 4}-{c * 4}-{c * 4}-" + c * 12, "v" + c, []
    )
    store.execute(
        "UPDATE jobs SET metadata=?,created=? WHERE id=?",
        (json.dumps(metadata), time.time() - 3 * 86400, job),
    )
    return job


def test_vods_stuck_on_disk_say_how_much_space_is_missing(store):
    settings = store.settings()
    settings.lean_download = False
    store.save_settings(settings)
    stuck_kick_vod(store, {"download_estimated_bytes": 10**15})
    item = next(item for item in diagnose(store)["findings"] if item["key"] == "disk_blocked")
    assert item["severity"] == "critical" and item["title"].startswith("1 VOD")
    assert "3.0 ditë" in item["evidence"][0]
    assert any("Shkarkim i lehtë" in fix for fix in item["fixes"])


def test_lean_download_ignores_the_stale_full_quality_estimate(store):
    stuck_kick_vod(store, {"download_estimated_bytes": 10**15, "reserve_bytes": 1000})
    assert "disk_blocked" not in keys(diagnose(store))
    stuck_kick_vod(store, {"download_estimated_bytes": 10**15, "lean": True}, "b")
    item = next(item for item in diagnose(store)["findings"] if item["key"] == "disk_blocked")
    assert not any("Shkarkim i lehtë" in fix for fix in item["fixes"])


def test_idle_pcs_point_to_the_missing_input_not_to_more_hardware(store):
    store.heartbeat("pc-1", ["render"], {})
    store.heartbeat("pc-2", ["render"], {})
    job = ready_clips(store, 4)
    finished_task(store, job, "pc-1", "render", 60)
    store.create_job("https://twitch.tv/videos/999", "999", ["pc-1-g1"])  # waiting VOD
    item = next(item for item in diagnose(store)["findings"] if item["key"] == "idle_workers")
    assert item["title"].startswith("PC-të rrinë kot") and "VOD" in item["evidence"][-1]


def test_a_pc_much_slower_at_the_same_job_is_named_with_the_ollama_check(store):
    job = ready_clips(store, 10)
    for _ in range(5):
        finished_task(store, job, "pc-1", "quality", 30)
        finished_task(store, job, "pc-2", "quality", 300)
    item = next(item for item in diagnose(store)["findings"] if item["key"] == "slow_pc-2_quality")
    assert "10×" in item["title"] and "ollama ps" in item["fixes"][0]
    assert "slow_pc-1_quality" not in keys(diagnose(store))


def test_database_locked_failures_say_the_code_fix_landed_and_ask_for_a_retry(store):
    job, _ = store.create_job("https://twitch.tv/videos/555", "555", [])
    store.execute(
        "UPDATE jobs SET status='failed',error='database is locked',updated=? WHERE id=?", (time.time(), job)
    )
    item = next(item for item in diagnose(store)["findings"] if item["key"] == "ingest_failures")
    assert item["owner"] == "operator" and item["severity"] == "medium"
    assert item["evidence"] == ["1 × databaza e zënë (database is locked)"]
    assert "u rregullua" in item["fixes"][0] and "Provo sërish" in item["fixes"][0]


def test_never_connected_pcs_are_listed(store):
    store.heartbeat("pc-1", ["render"], {})
    found = {item["key"]: item for item in diagnose(store)["findings"]}
    item = found["unused_workers"]
    assert "pc-3: nuk është lidhur kurrë" in item["evidence"] and item["severity"] == "low"
    assert not any(line.startswith("pc-1") for line in item["evidence"])
    assert "offline_workers" not in found  # Nothing that once worked has stopped.


def test_findings_are_ordered_by_severity_and_lower_the_score(store):
    enable_publishing(store)
    ready_clips(store, 5)
    report = diagnose(store)
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    ranks = [order[item["severity"]] for item in report["findings"]]
    assert ranks == sorted(ranks) and report["score"] < 100


def test_diagnosis_endpoint_is_admin_only(client, admin_headers):
    assert client.get("/api/diagnosis").status_code in (401, 403)
    body = client.get("/api/diagnosis", headers=admin_headers).json()
    assert {"score", "chain", "bottleneck", "findings"} <= set(body)
