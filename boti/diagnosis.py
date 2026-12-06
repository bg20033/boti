"""System diagnosis: where clips get stuck, measured over the last days, with concrete fixes.

Every finding carries the numbers that triggered it and who can fix it: the operator (accounts, disk,
PCs) or the code. The capacity chain compares each stage in the same unit, ready clips per day, so
the weakest link is the one that limits everything after it.
"""

import json
import re
import shutil
import time

from boti.operations import PLATFORM_NAMES
from boti.storage_budget import lean_download, queued_reserve

WINDOW_DAYS = 7
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
SEVERITY_COST = {"critical": 30, "high": 15, "medium": 7, "low": 2}
KIND_NAMES = {
    "transcribe": "transkriptimin",
    "analyze": "analizën",
    "render": "renderimin",
    "quality": "kontrollin e cilësisë",
    "repair": "riparimin",
}
FAILURE_KINDS = (
    ("unavailable", ("privat", "NOT_FOUND", "m3u8", "live", "paarritsh"), "VOD i paarritshëm ose ende live"),
    ("db_locked", ("database is locked",), "databaza e zënë (database is locked)"),
    ("conversion", ("Conversion failed", "write to closed file"), "konvertimi pas shkarkimit dështoi"),
    ("disk", ("disk", "hapësirë"), "mungesë disku"),
)


def finding(key, severity, area, title, evidence, fixes, owner="operator"):
    return {
        "key": key,
        "severity": severity,
        "area": area,
        "title": title,
        "evidence": evidence,
        "fixes": fixes,
        "owner": owner,
    }


def gb(value):
    return round(value / 1024**3, 1)


def hours_text(seconds):
    hours = seconds / 3600
    return (
        f"{hours / 24:.1f} ditë"
        if hours >= 48
        else f"{hours:.0f} orë"
        if hours >= 2
        else f"{seconds / 60:.0f} min"
    )


def diagnose(store, now=None):
    now = now or time.time()
    since = now - WINDOW_DAYS * 86400
    settings = store.settings()
    findings = []

    # ---- Measurements -------------------------------------------------------------------------
    clips = store.one(
        """SELECT count(*) proposed,coalesce(sum(status IN ('ready','archived')),0) ready,
        coalesce(sum(status='skipped'),0) skipped,coalesce(sum(status='technical_failed'),0) failed
        FROM clips WHERE created>?""",
        (since,),
    )
    decided = clips["ready"] + clips["skipped"] + clips["failed"]
    acceptance = clips["ready"] / decided if decided else None
    workers = store.all("SELECT id,last_seen,paused,hardware FROM workers ORDER BY id")
    online = [w for w in workers if (w["last_seen"] or 0) > now - 180 and not w["paused"]]
    busy = {
        row["worker_id"]: row["seconds"] or 0
        for row in store.all(
            """SELECT worker_id,sum(finished-started) seconds FROM tasks WHERE status='complete'
            AND finished>? AND started IS NOT NULL AND worker_id IS NOT NULL GROUP BY worker_id""",
            (since,),
        )
    }
    total_busy = sum(busy.values())
    per_clip_seconds = total_busy / clips["proposed"] if clips["proposed"] and total_busy else None
    compute_per_day = len(online) * 86400 * 0.75 / per_clip_seconds if per_clip_seconds and online else None
    accounts = store.all(
        """SELECT a.id,a.platform,a.status,a.settings,a.error,a.group_id,g.name group_name,g.paused
        FROM accounts a JOIN groups g ON g.id=a.group_id"""
    )
    connected = [a for a in accounts if a["status"] == "connected" and not a["paused"]]
    attention = [a for a in accounts if a["status"] == "needs_attention"]
    # Distinct videos per day: each group posts the same video to its platforms.
    group_limits = {}
    for account in connected:
        limit = json.loads(account["settings"] or "{}").get("daily_limit") or settings.posts_per_account_daily
        group_limits[account["group_id"]] = max(group_limits.get(account["group_id"], 0), limit)
    publish_per_day = sum(group_limits.values()) if settings.publishing_enabled else 0
    published = store.one(
        "SELECT count(DISTINCT clip_id) n FROM publications WHERE status='published' AND updated>?", (since,)
    )["n"]
    unpublished = store.one(
        """SELECT count(*) n FROM clips c WHERE c.status IN ('ready','archived') AND NOT EXISTS
        (SELECT 1 FROM publications p WHERE p.clip_id=c.id AND p.status='published')"""
    )["n"]
    free = shutil.disk_usage(store.config.root).free
    floor = settings.min_free_gb * 1024**3
    queued_jobs = store.all(
        "SELECT id,url,provider,run_mode,created,metadata FROM jobs WHERE status='queued' ORDER BY created"
    )
    blocked = []
    for job in queued_jobs:
        directory = store.config.root / "media" / job["id"]
        need = queued_reserve(json.loads(job["metadata"]), directory, lean_download(settings, job))
        if need and need + floor > free:
            blocked.append({**job, "need": need})
    sources_per_day = clips["proposed"] / WINDOW_DAYS
    ready_per_day = clips["ready"] / WINDOW_DAYS
    rate = acceptance if acceptance is not None else 1

    chain = [
        {
            "key": "sources",
            "label": "Video burimore",
            "per_day": round(sources_per_day * rate, 1),
            "detail": f"{clips['proposed']} momente të zgjedhura në {WINDOW_DAYS} ditë"
            + (f"; {len(blocked)} VOD presin disk" if blocked else ""),
        },
        {
            "key": "compute",
            "label": "Përpunimi në PC",
            "per_day": round(compute_per_day * rate, 1) if compute_per_day else None,
            "detail": f"{len(online)} PC online · {per_clip_seconds / 60:.1f} min pune për klip"
            if per_clip_seconds
            else f"{len(online)} PC online · ende pa matje",
        },
        {
            "key": "quality",
            "label": "Kalojnë cilësinë",
            "per_day": round(ready_per_day, 1),
            "detail": f"{acceptance:.0%} pranohen ({clips['ready']} nga {decided})"
            if acceptance is not None
            else "Ende pa vendime",
        },
        {
            "key": "publish",
            "label": "Publikimi",
            "per_day": publish_per_day,
            "detail": f"{len(connected)} llogari të lidhura · {published} video të publikuara në {WINDOW_DAYS} ditë",
        },
    ]
    limits = [stage for stage in chain if stage["key"] != "quality" and stage["per_day"] is not None]
    bottleneck = min(limits, key=lambda stage: stage["per_day"])["key"] if limits else None

    # ---- Publishing ---------------------------------------------------------------------------
    if not settings.publishing_enabled:
        findings.append(
            finding(
                "publishing_off",
                "high",
                "publish",
                "Publikimi automatik është i fikur",
                [f"{unpublished} klipe gati presin të publikohen."],
                ["Ndize publikimin te Konfigurimi kur llogaritë të jenë lidhur."],
            )
        )
    elif not connected:
        evidence = [
            f"{unpublished} klipe gati, por asnjë llogari e lidhur: dalin 0 video në ditë.",
            f"Në {WINDOW_DAYS} ditët e fundit u publikuan {published} video.",
        ]
        evidence += [
            f"{PLATFORM_NAMES.get(a['platform'], a['platform'])} · {a['group_name']}: "
            f"{(a['error'] or 'kërkon rilidhje')[:160]}"
            for a in attention
        ]
        findings.append(
            finding(
                "no_accounts",
                "critical",
                "publish",
                "Asnjë llogari publikimi nuk punon",
                evidence,
                [
                    "Google Cloud → OAuth consent screen: kalo nga 'Testing' në 'In production', pastaj lidhe "
                    "prapë YouTube-in. Në 'Testing' leja skadon çdo 7 ditë.",
                    "Lidh Instagram, X dhe TikTok te Llogaritë (Upload-Post), së paku për një grup.",
                    f"Çdo grup i lidhur nxjerr deri {settings.posts_per_account_daily} video në ditë.",
                ],
            )
        )
    else:
        if attention:
            findings.append(
                finding(
                    "accounts_attention",
                    "high",
                    "publish",
                    f"{len(attention)} llogari kanë nevojë për rilidhje",
                    [
                        f"{PLATFORM_NAMES.get(a['platform'], a['platform'])} · {a['group_name']}: "
                        f"{(a['error'] or 'kërkon rilidhje')[:160]}"
                        for a in attention
                    ],
                    ["Rilidhi te Llogaritë. Nëse YouTube bie çdo 7 ditë, kalo OAuth në 'In production'."],
                )
            )
        if ready_per_day > publish_per_day:
            backlog_days = unpublished / max(1, publish_per_day)
            findings.append(
                finding(
                    "publish_capacity",
                    "high" if backlog_days > 7 else "medium",
                    "publish",
                    "Publikimi s'ia del ritmit të prodhimit",
                    [
                        f"Gati {ready_per_day:.0f} klipe/ditë, dalin vetëm {publish_per_day}/ditë.",
                        f"{unpublished} klipe në pritje ≈ {backlog_days:.0f} ditë punë.",
                    ],
                    ["Lidh më shumë grupe/llogari.", "Ose ul prodhimin te klipet me pikë më të larta."],
                )
            )

    # ---- Ingest -------------------------------------------------------------------------------
    if blocked:
        oldest = now - blocked[0]["created"]
        needs = sorted(job["need"] for job in blocked)
        findings.append(
            finding(
                "disk_blocked",
                "critical" if oldest > 86400 else "high",
                "sources",
                f"{len(blocked)} VOD presin hapësirë në disk",
                [
                    f"Më i vjetri pret {hours_text(oldest)}.",
                    f"Secili kërkon {gb(needs[0])}–{gb(needs[-1])} GB; main-i ka {gb(free)} GB të lira "
                    f"(pragu {settings.min_free_gb:g} GB).",
                    f"Shkarkimi i lehtë është aktiv: merret kopje {settings.video.analysis_quality}p dhe klipet në "
                    f"{settings.video.source_quality}p direkt nga platforma."
                    if settings.lean_download
                    else f"VOD-et shkarkohen të plota në cilësi deri {settings.video.source_quality}p, edhe pse klipet "
                    "përdorin vetëm disa minuta.",
                ],
                [
                    f"Liro ose shto disk: me {gb(needs[0] + floor - free) + 1:.0f} GB më shumë niset i pari.",
                    *(
                        []
                        if settings.lean_download
                        else [
                            f"Aktivizo “Shkarkim i lehtë” te Cilësimet: kopje {settings.video.analysis_quality}p për analizë "
                            f"dhe vetëm klipet në {settings.video.source_quality}p (kursen rreth 90% të diskut dhe kohës së shkarkimit)."
                        ]
                    ),
                    "Hiq nga radha VOD-et shumë të gjata që s'do nisen dot.",
                ],
            )
        )
    failures = {}
    for job in store.all("SELECT error FROM jobs WHERE status='failed' AND updated>?", (since,)):
        text = job["error"] or ""
        kind = next((k for k, needles, _ in FAILURE_KINDS if any(n in text for n in needles)), "other")
        failures[kind] = failures.get(kind, 0) + 1
    if failures:
        names = {k: label for k, _, label in FAILURE_KINDS} | {"other": "gabime të tjera"}
        fixes = []
        if failures.get("db_locked"):
            fixes.append(
                "'database is locked' u rregullua në kod: pastrimi i skedarëve s'e mban më databazën dhe "
                "shkarkimi riprovon vetë kur databaza është e zënë. Provo sërish VOD-et e dështuara."
            )
        if failures.get("conversion"):
            fixes.append("Konvertimi zakonisht dështon kur mbaron disku: liro disk dhe provo sërish.")
        if failures.get("unavailable"):
            fixes.append("Mos shto VOD derisa streami të mbarojë; VOD-et e fshira nga Kick s'kthehen.")
        findings.append(
            finding(
                "ingest_failures",
                "medium",
                "sources",
                f"{sum(failures.values())} VOD dështuan në {WINDOW_DAYS} ditë",
                [f"{n} × {names[k]}" for k, n in sorted(failures.items(), key=lambda item: -item[1])],
                fixes or ["Hap punët e dështuara te Videot për hollësi."],
                owner="operator",
            )
        )

    # ---- Workers ------------------------------------------------------------------------------
    if online:
        # The last day only, per slot: a week-long average keeps reporting idle PCs long after the
        # queue was fixed, and a PC running two tasks at once is not "busy 200%".
        day = {
            row["worker_id"]: row["seconds"] or 0
            for row in store.all(
                """SELECT worker_id,sum(min(finished,?)-max(started,?)) seconds FROM tasks
                WHERE status='complete' AND finished>? AND started IS NOT NULL
                AND worker_id IS NOT NULL GROUP BY worker_id""",
                (now, now - 86400, now - 86400),
            )
        }

        def slots(worker):
            value = json.loads(worker["hardware"] or "{}").get("slots")
            return value if isinstance(value, int) and value > 0 else 1

        usage = {w["id"]: min(1.0, day.get(w["id"], 0) / (86400 * slots(w))) for w in online}
        average = sum(usage.values()) / len(usage)
        empty_days = (
            WINDOW_DAYS
            - store.one(
                "SELECT count(DISTINCT date(created,'unixepoch')) n FROM clips WHERE created>?", (since,)
            )["n"]
        )
        if average < 0.25 and (queued_jobs or blocked):
            findings.append(
                finding(
                    "idle_workers",
                    "high",
                    "compute",
                    f"PC-të rrinë kot {1 - average:.0%} të kohës (24 orët e fundit)",
                    [
                        ", ".join(f"{name} {share:.0%}" for name, share in usage.items())
                        + " e kapacitetit në punë gjatë 24 orëve të fundit.",
                        f"{empty_days} nga {WINDOW_DAYS} ditët e fundit pa asnjë klip të ri.",
                        "Nuk mungon fuqia e PC-ve: mungojnë VOD-et e shkarkuara.",
                    ],
                    ["Zgjidh fillimisht pengesën e shkarkimit/diskut më sipër."]
                    if blocked
                    else [
                        "Disku s'e bllokon më radhën: shkarkimi i lehtë dhe 2 VOD njëherësh e mbushin "
                        "radhën. Ky tregues bie gjatë ditëve të ardhshme.",
                        "Nëse prapë rrinë kot, ndiq më shumë kanale që të hyjnë më shumë VOD.",
                    ],
                )
            )
    for worker in online:
        hardware = json.loads(worker["hardware"] or "{}")
        gpu = hardware.get("gpu") or {}
        if not gpu.get("name"):
            continue
        problems, fixes = [], []
        # Whisper's GPU path needs CUDA. An AMD/Intel card cannot run it, so Whisper on the CPU
        # there is expected, not a fault (its AI model still uses the card through Ollama).
        nvidia = bool(re.search(r"nvidia|geforce|rtx|gtx|quadro|tesla", gpu["name"], re.I))
        if hardware.get("whisper_device") == "cpu" and nvidia:
            problems.append(
                f"Whisper punon në CPU edhe pse ka {gpu['name']}"
                + (f": {hardware['gpu_error']}" if hardware.get("gpu_error") else ".")
            )
            fixes.append(
                f"Në {worker['id']}: git pull, uv sync --locked --extra worker dhe rinis worker-in; "
                "kjo instalon bibliotekat CUDA që i duhen Whisper-it. Nëse prapë s'ecën, përditëso "
                "drajverin NVIDIA (nvidia-smi duhet të punojë)."
            )
        share = hardware.get("ai_gpu_percent")
        if type(share) in (int, float) and share < 90:
            problems.append(f"Modeli AI është vetëm {share:.0f}% në GPU; pjesa tjetër ecën ngadalë në CPU.")
            fixes.append(
                f"Në {worker['id']} ekzekuto 'ollama ps' dhe 'nvidia-smi'. Mbyll programet që zënë "
                "memorien e kartës, ose rinis Ollama-n (systemctl restart ollama) që ta rilexojë GPU-në."
            )
            if gpu.get("vram_gb", 99) < 10:
                fixes.append(
                    "Në kartat e vogla (6–8 GB) modeli hyn i tëri me 'sudo systemctl edit ollama': "
                    "Environment=OLLAMA_FLASH_ATTENTION=1 dhe Environment=OLLAMA_KV_CACHE_TYPE=q8_0, "
                    "pastaj 'sudo systemctl restart ollama'."
                )
        if problems:
            # Whisper idle on an NVIDIA card wastes it entirely; a partly offloaded model only slows AI.
            whisper_idle = any(problem.startswith("Whisper") for problem in problems)
            findings.append(
                finding(
                    f"gpu_unused_{worker['id']}",
                    "high" if whisper_idle else "medium",
                    "compute",
                    f"{worker['id']} nuk e shfrytëzon GPU-në",
                    problems,
                    fixes,
                )
            )
    never = [w["id"] for w in workers if not w["last_seen"] or w["last_seen"] < 86400 * 365]
    stale = [w["id"] for w in workers if (w["last_seen"] or 0) < now - 3600 and w["id"] not in never]
    if stale:
        # A PC that worked before and stopped: its share of the work is missing.
        findings.append(
            finding(
                "offline_workers",
                "medium",
                "compute",
                f"{len(stale)} PC janë offline",
                [f"{name}: offline" for name in stale],
                [
                    "Nise worker-in në ato PC (README, seksioni i workerave) ose fshiji nga lista.",
                    "Më shumë PC shkurtojnë radhën kur një VOD i gjatë ndahet në shumë pjesë.",
                ],
            )
        )
    if never:
        # Registered but never started: nothing was lost, it is spare capacity waiting to be set up.
        findings.append(
            finding(
                "unused_workers",
                "low",
                "compute",
                f"{len(never)} PC të regjistruara s'janë lidhur kurrë",
                [f"{name}: nuk është lidhur kurrë" for name in never],
                [
                    "Nise worker-in në ato PC (README, seksioni i workerave) për më shumë fuqi, "
                    "ose fshiji nga lista nëse nuk do t'i përdorësh."
                ],
            )
        )
    from boti.db import SLOW_KINDS, recent_speeds

    # The latest tasks only: a PC whose GPU was fixed an hour ago is no longer slow.
    with store.connect() as db:
        recent = recent_speeds(db, tuple(KIND_NAMES), now - store.SLOW_AI_WINDOW)
    speeds = [
        {"worker_id": worker_id, "kind": kind, "n": 5, "seconds": seconds}
        for (worker_id, kind), seconds in recent.items()
    ]
    for kind in KIND_NAMES:
        rows = [row for row in speeds if row["kind"] == kind]
        if len(rows) < 2:
            continue
        fastest = min(rows, key=lambda row: row["seconds"])
        for row in rows:
            if row["seconds"] >= 3 * fastest["seconds"] and row["seconds"] - fastest["seconds"] >= 60:
                ai = kind in {"analyze", "quality", "repair"}
                findings.append(
                    finding(
                        f"slow_{row['worker_id']}_{kind}",
                        # The main already routes these kinds to the much faster PC by itself.
                        "low" if kind in SLOW_KINDS else "medium",
                        "compute",
                        f"{row['worker_id']} bën {KIND_NAMES[kind]} "
                        f"{row['seconds'] / fastest['seconds']:.0f}× më ngadalë",
                        [
                            f"{row['worker_id']}: {row['seconds'] / 60:.1f} min (mesorja e {row['n']} punëve të fundit); "
                            f"{fastest['worker_id']}: {fastest['seconds'] / 60:.1f} min."
                        ],
                        [
                            f"Në {row['worker_id']} ekzekuto 'ollama ps': modeli duhet të jetë '100% GPU'. "
                            "Nëse shkruan CPU, rregullo drajverët e GPU-së. Deri atëherë boti ia lë vetë "
                            "punët AI PC-së më të shpejtë dhe këtij i jep transkriptim e renderim."
                            if ai
                            else f"Kontrollo ngarkesën e CPU-së në {row['worker_id']} ose hiqja këtë rol."
                        ],
                    )
                )
    waits = store.all(
        """SELECT kind,count(*) n,avg(started-created) wait,avg(finished-started) run FROM tasks
        WHERE status='complete' AND finished>? AND started IS NOT NULL GROUP BY kind HAVING n>=10""",
        (since,),
    )
    for row in waits:
        if row["wait"] > 900 and row["wait"] > 10 * row["run"]:
            findings.append(
                finding(
                    f"wait_{row['kind']}",
                    "low",
                    "compute",
                    f"Radha e gjatë për {KIND_NAMES.get(row['kind'], row['kind'])}",
                    [
                        f"Pret mesatarisht {hours_text(row['wait'])} në radhë, ndërsa puna zgjat "
                        f"{row['run'] / 60:.1f} min ({row['n']} punë)."
                    ],
                    ["Një VOD i gjatë ndahet në dhjetëra pjesë njëherësh; më shumë PC online e shkurtojnë."],
                )
            )
    from boti.styles import RENDER_REVISION, EditStyle

    needed = (
        EditStyle.model_validate(settings.editing.model_dump()).required_revision if settings.editing else 0
    )
    revisions = {w["id"]: json.loads(w["hardware"] or "{}").get("render_revision", 0) for w in online}
    if online and needed and max(revisions.values()) < needed:
        findings.append(
            finding(
                "renderer_outdated",
                "critical",
                "compute",
                "Asnjë PC online s'mund ta renderojë stilin e zgjedhur",
                [f"Stili kërkon versionin {needed} të renderuesit; PC-të kanë {max(revisions.values())}."],
                ["Përditëso workerat (git pull) dhe rinisi."],
            )
        )
    elif online and min(revisions.values()) < RENDER_REVISION:
        behind = [name for name, value in revisions.items() if value < RENDER_REVISION]
        findings.append(
            finding(
                "renderer_behind",
                "low",
                "compute",
                "Disa PC s'i kanë veçoritë më të reja të editimit",
                [f"{', '.join(behind)}: renderuesi {min(revisions.values())}, i fundit {RENDER_REVISION}."],
                ["Përditëso dhe rinis workerat që të marrin stilin Kinematik."],
            )
        )

    # ---- Quality ------------------------------------------------------------------------------
    if decided >= 10 and acceptance < 0.75:
        reasons = {
            row["repair"] or "none": row["n"]
            for row in store.all(
                """SELECT json_extract(result,'$.verdict.repair') repair,count(*) n FROM quality_reports
                WHERE passed=0 AND created>? GROUP BY repair""",
                (since,),
            )
        }
        advice = {
            "captions": (
                "titrat",
                "Shto emrat dhe fjalët e streamerit te Profili i streamerit; në PC me GPU përdor "
                "whisper_model 'large-v3'.",
            ),
            "boundaries": ("prerja e historisë", "Rrit max_seconds që momentet të mos priten në mes."),
            "layout": ("pamja", "Për streamerin me pamje të gabuar zgjidh 'Ekran i plotë' te Profili."),
            "none": ("përmbajtja", "Rrit pragun e pikëve që të zgjidhen vetëm momentet më të forta."),
        }
        ordered = sorted(reasons.items(), key=lambda item: -item[1])
        findings.append(
            finding(
                "quality_rejections",
                "medium",
                "quality",
                f"{1 - acceptance:.0%} e klipeve refuzohen",
                [f"{n} × {advice.get(reason, (reason,))[0]}" for reason, n in ordered],
                [advice[reason][1] for reason, _ in ordered[:2] if reason in advice],
            )
        )
    latency = store.one(
        """SELECT avg(updated-created) seconds,count(*) n FROM clips WHERE status IN ('ready','archived')
        AND created>?""",
        (since,),
    )
    if latency["n"] >= 10 and latency["seconds"] > 3 * 3600:
        findings.append(
            finding(
                "slow_ready",
                "low",
                "quality",
                "Klipet presin shumë derisa të jenë gati",
                [f"Mesatarisht {hours_text(latency['seconds'])} nga zgjedhja e momentit deri te klipi gati."],
                ["Pjesa më e madhe është pritje në radhë; më shumë PC online dhe AI në GPU e shkurtojnë."],
            )
        )

    findings.sort(key=lambda item: SEVERITY_ORDER[item["severity"]])
    score = max(0, 100 - sum(SEVERITY_COST[item["severity"]] for item in findings))
    return {
        "generated_at": now,
        "window_days": WINDOW_DAYS,
        "score": score,
        "chain": chain,
        "bottleneck": bottleneck,
        "findings": findings,
    }
