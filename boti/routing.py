"""Route editorial work to the main PC and execution to connected workers."""

import json
import time

from boti.resources import ai_memory_blocked, memory_blocked

EDITORIAL = frozenset({"analyze", "quality"})
EXECUTION = frozenset({"transcribe", "render", "repair"})


def eligible_capabilities(
    workers,
    primary_id=None,
    now=None,
    render_revision=0,
    quality_worker_id=None,
    quality_parallel_workers=1,
    memory_min_available_gb=2,
    memory_max_percent=90,
    busy=frozenset(),
):
    """busy: workers currently running a task. The main helps with execution only when every
    capable remote PC is busy, so queued transcripts/renders never wait on an idle main."""
    now = time.time() if now is None else now
    available = {}
    hardware_by_id = {}
    for worker in workers:
        capabilities = worker["capabilities"]
        if isinstance(capabilities, str):
            capabilities = json.loads(capabilities)
        available[worker["id"]] = (
            set(capabilities) if not worker["paused"] and (worker["last_seen"] or 0) > now - 30 else set()
        )
        hardware = worker["hardware"]
        if isinstance(hardware, str):
            hardware = json.loads(hardware)
        hardware_by_id[worker["id"]] = hardware
        if memory_blocked(hardware, memory_min_available_gb, memory_max_percent):
            available[worker["id"]].difference_update(EDITORIAL | EXECUTION)
        elif ai_memory_blocked(hardware):
            available[worker["id"]].difference_update(EDITORIAL)
        if render_revision:
            hardware = worker["hardware"]
            if isinstance(hardware, str):
                hardware = json.loads(hardware)
            if hardware.get("render_revision", 0) < render_revision:
                available[worker["id"]].discard("render")
    primary = available.get(primary_id, set())
    for kind in EDITORIAL & primary:
        if kind == "quality" and quality_worker_id:
            continue
        for identity, capabilities in available.items():
            if identity != primary_id:
                capabilities.discard(kind)
    if quality_worker_id:
        for identity, capabilities in available.items():
            if hardware_by_id[identity].get("quality_revision", 0) < 1:
                capabilities.discard("quality")
        preferred = available.get(quality_worker_id, set())
        target = quality_worker_id if "quality" in preferred else primary_id if "quality" in primary else None
        targets = {target} if target else set()
        if quality_parallel_workers > 1:
            remote = [
                identity
                for identity, caps in available.items()
                if identity != primary_id and "quality" in caps
            ]
            remote.sort(key=lambda identity: (identity != quality_worker_id, identity))
            if remote:
                targets = set(remote[:quality_parallel_workers])
        if targets:
            for identity, capabilities in available.items():
                if identity not in targets:
                    capabilities.discard("quality")
    # Execution belongs to the remote PCs while one of them is free to take it. When all capable
    # remotes are busy (or none is connected), the main joins in instead of idling next to a queue.
    for kind in EXECUTION:
        if any(
            kind in caps and identity not in busy
            for identity, caps in available.items()
            if identity != primary_id
        ):
            primary.discard(kind)
    return available
