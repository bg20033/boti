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


def ai_memory_blocked(hardware):
    available = hardware.get("available_ram_gb")
    if (
        available is None
        and type(hardware.get("ram_gb")) in (int, float)
        and type(hardware.get("ram_percent")) in (int, float)
    ):
        available = hardware["ram_gb"] * (1 - hardware["ram_percent"] / 100)
    if type(available) not in (int, float) or not math.isfinite(available):
        return False
    resident = hardware.get("ai_resident_gb", 0)
    if type(resident) not in (int, float) or not math.isfinite(resident):
        resident = 0
    return available + max(0, resident) < 6
