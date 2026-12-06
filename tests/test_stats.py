import re
import time

from boti.db import encode, uid
from boti.feeds import FeedConfig
from boti.stats import dashboard_stats


def feed(store, channel):
    identity, now = uid(), time.time()
    config = FeedConfig(channel=channel, group_ids=["pc-1-g1"])
    store.execute(
        "INSERT INTO feeds(id,channel,data,created,updated) VALUES (?,?,?,?,?)",
        (identity, channel, config.model_dump_json(), now, now),
    )
    return identity


def checked_clip(store, job, asset, status, passed, age, task_index):
    clip, now = uid(), time.time()
    store.execute(
        "INSERT INTO clips(id,job_id,group_id,start,end,score,metadata,status,asset_id,created,updated) "
        "VALUES(?,?,'pc-1-g1',10,40,90,'{}',?,?,?,?)",
        (clip, job, status, asset["id"], now - age, now - age),
    )
    task = store.add_task(job, "quality", f"q{task_index}", {})
    store.execute(
        "UPDATE tasks SET status='complete',worker_id='pc-1',started=?,finished=? WHERE id=?",
        (now - age - 60, now - age, task),
    )
    store.execute(
        "INSERT INTO quality_reports VALUES(?,?,?,?,?,?,?,?,?,?)",
        (task, clip, 1, asset["id"], asset["sha256"], "fixture", 0, passed, encode({}), now - age),
    )


def test_empty_dashboard_stats_do_not_invent_rates(store):
    stats = dashboard_stats(store)
    assert stats["ready_24h"] == 0 and stats["pass_percent_24h"] is None
    assert stats["average_clip_seconds"] is None
    assert len(stats["hourly"]) == 24 and stats["hourly"][-1]["hours_ago"] == 0
    assert stats["channels"] == []


def test_dashboard_stats_count_hours_windows_and_channel_yield(store):
    busy, quiet = feed(store, "busychannel"), feed(store, "quietchannel")
    job, _ = store.create_job("https://kick.com/busychannel/videos/abc", "abc", ["pc-1-g1"], provider="kick")
    store.execute("UPDATE jobs SET status='processing' WHERE id=?", (job,))
    store.execute(
        "INSERT INTO feed_items VALUES (?,?,?,?,?,?,?)",
        (busy, "abc", "https://kick.com/busychannel/videos/abc", "VOD", time.time() - 7200, "imported", job),
    )
    store.execute(
        "INSERT INTO feed_items VALUES (?,?,?,?,?,?,NULL)",
        (quiet, "def", "https://kick.com/quietchannel/videos/def", "VOD", time.time() - 3600, "pending"),
    )
    path = store.config.root / "media" / "fixture.mp4"
    path.write_bytes(b"fixture")
    asset = store.add_asset(job, path)
    checked_clip(store, job, asset, "ready", 1, 600, 1)  # last hour
    checked_clip(store, job, asset, "ready", 1, 5 * 3600, 2)  # five hours ago
    checked_clip(store, job, asset, "skipped", 0, 5 * 3600, 3)
    checked_clip(store, job, asset, "ready", 1, 3 * 86400, 4)  # this week only

    stats = dashboard_stats(store)
    assert (stats["ready_1h"], stats["ready_24h"], stats["ready_7d"]) == (1, 2, 3)
    assert stats["decided_24h"] == 3 and stats["pass_percent_24h"] == 67
    assert stats["pace_24h_from_last_hour"] == 24
    assert stats["hourly"][-1] == {"hours_ago": 0, "ready": 1, "rejected": 0}
    assert stats["hourly"][-6] == {"hours_ago": 5, "ready": 1, "rejected": 1}
    assert stats["average_clip_seconds"] == 30 and stats["ready_minutes_24h"] == 1
    assert stats["tasks_24h"]["quality"]["completed"] == 3
    assert stats["jobs"]["processing"] == 1
    first, second = stats["channels"]
    assert first["channel"] == "busychannel"
    assert (first["ready_24h"], first["ready_total"], first["pass_percent"], first["active"]) == (2, 3, 75, 1)
    assert second["channel"] == "quietchannel" and second["pending"] == 1 and second["pass_percent"] is None


def test_snapshot_carries_stats_and_index_stamps_each_asset(client, admin_headers):
    snapshot = client.get("/api/snapshot", headers=admin_headers).json()
    assert snapshot["stats"]["hourly"] and "channels" in snapshot["stats"]
    page = client.get("/").text
    links = re.findall(r'(?:src|href)="(/static/[^"]+)"', page)
    assert "/static/stats.js" in {link.split("?")[0] for link in links}
    assert all(re.search(r"\?v=[\d.]+-\d+-\d+$", link) for link in links)
    for link in links:
        assert client.get(link).status_code == 200
