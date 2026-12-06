"""Route editorial work to the main PC and execution to connected workers."""

import json
import time

from boti.resources import ai_memory_blocked, memory_blocked, quality_memory_blocked

EDITORIAL = frozenset({"analyze", "quality"})
EXECUTION = frozenset({"transcribe", "render", "repair"})
# Tasks sharing a resource class never run side by side on one PC: one AI model, one Whisper
# model, one video encode. Different classes can share a PC that reports more than one slot.
RESOURCE_CLASS = {
    "analyze": "ai",
    "quality": "ai",
    "transcribe": "speech",
    "repair": "speech",
    "render": "video",
}


def worker_slots(hardware) -> int:
    """Concurrent tasks a worker accepts; workers that don't report it run one at a time."""
    if isinstance(hardware, str):
        hardware = json.loads(hardware or "{}")
    slots = (hardware or {}).get("slots", 1)
    return max(1, min(4, slots)) if type(slots) is int else 1


def shares_small_gpu(hardware) -> bool:
    """Whisper and the AI model both on a card too small for the two: an RTX 2060 has 6 GB and the
    model with its context takes ~5 GB, so a parallel Whisper would run out of GPU memory."""
    if isinstance(hardware, str):
        hardware = json.loads(hardware or "{}")
    hardware = hardware or {}
    vram = (hardware.get("gpu") or {}).get("vram_gb", 0)
    return hardware.get("whisper_device") == "cuda" and type(vram) in (int, float) and vram < 10


def free_kinds(running_kinds, capabilities, hardware=None):
    """Capabilities still usable next to the tasks a worker is already running."""
    classes = dict(RESOURCE_CLASS)
    if shares_small_gpu(hardware):
        classes.update(transcribe="ai", repair="ai")  # One GPU model at a time; video still runs alongside.
    occupied = {classes.get(kind, kind) for kind in running_kinds}
    return {kind for kind in capabilities if classes.get(kind, kind) not in occupied}


def eligible_capabilities(
    workers,
    primary_id=None,
    now=None,
    render_revision=0,
    quality_worker_id=None,
    quality_parallel_workers=1,
    memory_min_available_gb=2,
    memory_max_percent=90,
    blocked=None,
):
    """blocked: per worker, the kinds it cannot start right now (all slots taken, or that resource
    already in use). The main helps with execution only when no capable remote can start it, so
    queued transcripts/renders never wait next to an idle main."""
    blocked = blocked or {}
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
        elif quality_memory_blocked(hardware):
            available[worker["id"]].discard("quality")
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
            kind in caps and kind not in blocked.get(identity, ())
            for identity, caps in available.items()
            if identity != primary_id
        ):
            primary.discard(kind)
    return available
