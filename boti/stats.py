"""Compact dashboard statistics measured from the main's own records."""

import time

HOUR = 3600
DAY = 86400


def dashboard_stats(store, now=None):
    now = now or time.time()
    day, week, hour = now - DAY, now - 7 * DAY, now - HOUR

    def decided(since):
        row = store.one(
            """SELECT count(*) decided,coalesce(sum(passed),0) passed FROM (
            SELECT q.clip_id,max(q.passed) passed FROM quality_reports q
            WHERE q.created>? GROUP BY q.clip_id)""",
            (since,),
        )
        return row["decided"], row["passed"]

    decided_1h, ready_1h = decided(hour)
    decided_24h, ready_24h = decided(day)
    _, ready_7d = decided(week)
    buckets = {
        int(row["bucket"]): row
        for row in store.all(
            """SELECT CAST((?-created)/3600 AS INTEGER) bucket,
            coalesce(sum(passed),0) passed,coalesce(sum(1-passed),0) failed
            FROM quality_reports WHERE created>? GROUP BY bucket""",
            (now, day),
        )
    }
    hourly = [
        {
            "hours_ago": index,
            "ready": buckets[index]["passed"] if index in buckets else 0,
            "rejected": buckets[index]["failed"] if index in buckets else 0,
        }
        for index in range(23, -1, -1)
    ]
    clip = store.one(
        """SELECT avg(c.end-c.start) seconds,coalesce(sum(c.end-c.start),0) total FROM clips c
        WHERE c.status IN ('ready','archived') AND c.updated>?""",
        (day,),
    )
    tasks = {
        row["kind"]: row
        for row in store.all(
            """SELECT kind,count(*) completed,avg(finished-started) average_seconds,
            coalesce(sum(json_extract(payload,'$.duration')),0) media_seconds
            FROM tasks WHERE status='complete' AND finished>? AND started IS NOT NULL GROUP BY kind""",
            (day,),
        )
    }
    failed_tasks = store.one("SELECT count(*) n FROM tasks WHERE status='failed' AND updated>?", (day,))["n"]
    jobs = store.one(
        """SELECT coalesce(sum(status='complete' AND completed>?),0) finished,
        coalesce(sum(status='failed' AND updated>?),0) failed,
        coalesce(sum(status IN ('queued','downloading')),0) waiting,
        coalesce(sum(status='processing'),0) processing FROM jobs""",
        (day, day),
    )
    channels = store.all(
        """SELECT f.id,f.channel,f.checked_at,f.error,json_extract(f.data,'$.enabled') enabled,
        (SELECT count(*) FROM feed_items i WHERE i.feed_id=f.id AND i.state='pending') pending,
        (SELECT count(*) FROM feed_items i WHERE i.feed_id=f.id AND i.state='imported') imported,
        (SELECT count(*) FROM feed_items i JOIN jobs j ON j.id=i.job_id
            WHERE i.feed_id=f.id AND j.status IN ('queued','downloading','processing')) active,
        (SELECT max(i.published) FROM feed_items i WHERE i.feed_id=f.id) latest_vod,
        (SELECT count(*) FROM feed_items i JOIN clips c ON c.job_id=i.job_id
            WHERE i.feed_id=f.id AND c.status IN ('ready','archived')) ready_total,
        (SELECT count(*) FROM feed_items i JOIN clips c ON c.job_id=i.job_id
            WHERE i.feed_id=f.id AND c.status IN ('ready','archived') AND c.updated>?) ready_24h,
        (SELECT count(*) FROM feed_items i JOIN clips c ON c.job_id=i.job_id
            WHERE i.feed_id=f.id AND c.status IN ('ready','archived','skipped','technical_failed')) decided_total
        FROM feeds f ORDER BY ready_24h DESC,ready_total DESC,f.channel""",
        (day,),
    )
    for row in channels:
        row["enabled"] = bool(row["enabled"])
        row["pass_percent"] = (
            round(row["ready_total"] / row["decided_total"] * 100) if row["decided_total"] else None
        )
    return {
        "generated_at": now,
        "ready_1h": ready_1h,
        "ready_24h": ready_24h,
        "ready_7d": ready_7d,
        "decided_1h": decided_1h,
        "decided_24h": decided_24h,
        "pass_percent_24h": round(ready_24h / decided_24h * 100) if decided_24h else None,
        "pace_24h_from_last_hour": ready_1h * 24,
        "hourly": hourly,
        "average_clip_seconds": round(clip["seconds"], 1) if clip["seconds"] else None,
        "ready_minutes_24h": round(clip["total"] / 60, 1),
        "vod_hours_transcribed_24h": round(
            (tasks["transcribe"]["media_seconds"] if "transcribe" in tasks else 0) / HOUR, 1
        ),
        "tasks_24h": {
            kind: {
                "completed": row["completed"],
                "average_seconds": round(row["average_seconds"] or 0, 1),
            }
            for kind, row in tasks.items()
        },
        "failed_tasks_24h": failed_tasks,
        "jobs": jobs,
        "channels": channels,
    }
