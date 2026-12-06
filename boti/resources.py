"""Admission control for new work; never terminate an in-flight task."""

import math

import psutil


def memory_sample():
    memory = psutil.virtual_memory()
    return {
        "ram_percent": memory.percent,
        "available_ram_gb": round(memory.available / 1024**3, 3),
        "ram_gb": round(memory.total / 1024**3, 3),
    }


def memory_blocked(hardware, min_gb=2, max_percent=90):
    percent = hardware.get("ram_percent")
    available = hardware.get("available_ram_gb")
    total = hardware.get("ram_gb")

    def valid(value):
        return type(value) in (int, float) and math.isfinite(value)

    if not valid(available) and valid(total) and valid(percent):
        available = total * (1 - percent / 100)
    return bool(
        hardware.get("memory_paused")
        or (valid(available) and available < min_gb)
        or (valid(percent) and percent >= max_percent)
    )


class MemoryGate:
    def __init__(self):
        self.held = False

    def check(self, sample=None, min_gb=2, max_percent=90):
        sample = dict(memory_sample() if sample is None else sample)
        # Require headroom before resuming instead of oscillating around one threshold.
        self.held = memory_blocked(
            sample, min_gb + (0.5 if self.held else 0), max_percent - (5 if self.held else 0)
        )
        return {**sample, "memory_paused": self.held}


def ai_free_gb(hardware):
    """RAM the next AI task can use, or None when the PC does not report it."""
    available = hardware.get("available_ram_gb")
    if (
        available is None
        and type(hardware.get("ram_gb")) in (int, float)
        and type(hardware.get("ram_percent")) in (int, float)
    ):
        available = hardware["ram_gb"] * (1 - hardware["ram_percent"] / 100)
    if type(available) not in (int, float) or not math.isfinite(available):
        return None
    # The loaded AI model and the cached Whisper model (released before every AI task) both
    # become free for the next AI task, so neither may block it.
    releasable = 0
    for key in ("ai_resident_gb", "whisper_resident_gb"):
        value = hardware.get(key, 0)
        if type(value) in (int, float) and math.isfinite(value):
            releasable += max(0, value)
    return available + releasable


def ai_memory_blocked(hardware):
    free = ai_free_gb(hardware)
    return free is not None and free < ai_ram_needed_gb(hardware)


def quality_memory_blocked(hardware):
    """A final check also transcribes the clip; Whisper on the CPU needs ~2 GB next to the AI."""
    if hardware.get("whisper_device") == "cuda":
        return False
    free = ai_free_gb(hardware)
    return free is not None and free < ai_ram_needed_gb(hardware) + 2


def ai_ram_needed_gb(hardware) -> float:
    """The AI model needs ~6 GB of RAM on the CPU but little when it lives in GPU memory. An
    unmeasured model on a card with room for it counts as on the GPU until Ollama reports otherwise."""
    share = hardware.get("ai_gpu_percent")
    vram = (hardware.get("gpu") or {}).get("vram_gb", 0)
    if type(share) in (int, float):
        on_gpu = share >= 90
    else:
        on_gpu = type(vram) in (int, float) and vram >= 6
    return 2.5 if on_gpu else 6
