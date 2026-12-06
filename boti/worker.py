from __future__ import annotations

import asyncio
import importlib.util
import logging
import platform
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import psutil
from pydantic import BaseModel, Field, field_validator

from boti import __version__
from boti.ai import LocalAI, cuda_whisper_error, release_whisper, transcribe, whisper_resident_gb
from boti.media import available_encoder, dependencies, render, sha256
from boti.resources import MemoryGate
from boti.styles import RENDER_REVISION

log = logging.getLogger(__name__)


class WorkerConfig(BaseModel):
    id: str
    token: str = Field(min_length=20)
    coordinator_url: str
    cache_dir: str = "worker-data"
    archive_dir: str | None = None
    capabilities: list[str] = Field(
        default_factory=lambda: ["transcribe", "analyze", "render", "quality", "repair"]
    )
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:4b"
    # Whisper runs on an NVIDIA GPU whenever one works; "cpu" was the old generated default and no
    # longer forces the CPU. Set gpu=false to keep everything on the CPU.
    whisper_device: str = Field(default="auto", pattern="^(auto|cpu|cuda)$")
    gpu: bool = True
    whisper_model: str = "medium"
    # Parallel decoding of long source chunks; 0 keeps the sequential decoder. Empty picks 16 on a
    # GPU with room to spare and 8 otherwise.
    whisper_batch_size: int | None = Field(default=None, ge=0, le=32)
    # Keep Whisper loaded between tasks for this long; 0 frees it after every task.
    whisper_keep_seconds: int = Field(default=300, ge=0, le=3600)
    encoder: str = Field(default="auto", pattern="^(auto|cpu)$")
    verify_tls: bool | str = True
    memory_min_available_gb: float = Field(default=2, ge=0.25, le=128)
    memory_max_percent: float = Field(default=90, ge=50, le=99)
    # Tasks run side by side when they use different resources (AI model, Whisper, video encode).
    # One task rarely fills a modern PC: a 12-thread CPU sat at ~33% while transcribing alone.
    # Empty picks 3 with a working GPU (AI, Whisper and encoding each run on it) and 2 without.
    slots: int | None = Field(default=None, ge=1, le=4)

    @field_validator("coordinator_url", "ollama_url")
    @classmethod
    def valid_url(cls, value):
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Expected an HTTP(S) URL without embedded credentials")
        return value.rstrip("/")


def windows_gpu() -> dict:
    """Largest graphics card on Windows, any vendor (an AMD card runs the AI through Vulkan)."""
    try:
        import winreg
    except ImportError:
        return {}
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    best = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for index in range(64):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                        name = winreg.QueryValueEx(key, "DriverDesc")[0]
                        memory = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0]
                except OSError:
                    continue
                if type(memory) is int and memory > best.get("bytes", 0):
                    best = {"name": name, "bytes": memory}
    except OSError:
        return {}
    if not best:
        return {}
    return {"name": best["name"], "vram_gb": round(best["bytes"] / 1024**3, 1)}


def gpu_info() -> dict:
    """Graphics card name and memory, or {} when there is none."""
    if not shutil.which("nvidia-smi"):
        return windows_gpu() if platform.system() == "Windows" else {}
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        name, total, free = [part.strip() for part in output.splitlines()[0].split(",")]
        return {
            "name": name,
            "vram_gb": round(float(total) / 1024, 1),
            "vram_free_gb": round(float(free) / 1024, 1),
        }
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {}


def resolve_gpu(config: WorkerConfig) -> tuple[WorkerConfig, str]:
    """Decide once per start where Whisper runs, then size batches and slots for that hardware."""
    error = "GPU u çaktivizua në konfigurim (gpu: false)"
    if config.gpu:
        if importlib.util.find_spec("faster_whisper") is None:
            error = "Whisper nuk është instaluar"
        else:
            error = cuda_whisper_error(config.whisper_model)
    device = "cpu" if error else "cuda"
    if error and config.whisper_device == "cuda":
        log.warning("Whisper nuk mund të përdorë GPU-në (%s); po punon në CPU", error)
    roomy = gpu_info().get("vram_gb", 0) >= 10
    update = {"whisper_device": device}
    if config.whisper_batch_size is None:
        update["whisper_batch_size"] = 16 if device == "cuda" and roomy else 8
    if config.slots is None:
        update["slots"] = 3 if device == "cuda" else 2
    return config.model_copy(update=update), error


def inspect_hardware(config: WorkerConfig, probe_ai=False) -> dict:
    tools = dependencies()
    hardware = {
        "boti_version": __version__,
        "render_revision": RENDER_REVISION,
        "quality_revision": 1,
        "os": platform.platform(),
        "cpu_count": psutil.cpu_count(),
        "ram_gb": round(psutil.virtual_memory().total / 1024**3, 1),
        "ffmpeg": tools,
        "whisper": importlib.util.find_spec("faster_whisper") is not None,
        "ollama": False,
        "model": config.model,
        "slots": config.slots or 2,
        "whisper_device": config.whisper_device,
        "gpu": gpu_info(),
    }
    try:
        response = httpx.get(f"{config.ollama_url}/api/tags", timeout=5)
        response.raise_for_status()
        hardware["ollama"] = any(m.get("name") == config.model for m in response.json().get("models", []))
    except (httpx.HTTPError, ValueError):
        pass
    hardware["encoder"] = available_encoder(config.encoder) if tools.get("ffmpeg") else "unavailable"
    capabilities = []
    if hardware["whisper"]:
        capabilities.append("transcribe")
    if hardware["ollama"] and all(tools.get(k) for k in ("ffmpeg", "ffprobe")):
        capabilities.append("analyze")
        if hardware["whisper"]:
            capabilities.append("quality")
    if all(tools.get(k) for k in ("ffmpeg", "ffprobe", "subtitles")):
        capabilities.append("render")
    if hardware["whisper"] and tools.get("ffmpeg"):
        capabilities.append("repair")
    # Existing v0.3 configs gain the new roles only alongside their original analysis/transcription roles.
    allowed = set(config.capabilities)
    if "analyze" in allowed:
        allowed.add("quality")
    if "transcribe" in allowed:
        allowed.add("repair")
    hardware["capabilities"] = [c for c in capabilities if c in allowed]
    if probe_ai and any(c in hardware["capabilities"] for c in ("analyze", "quality")):
        try:
            with httpx.Client(timeout=300) as client:
                result = LocalAI(config.ollama_url, config.model, client).chat(
                    "Return the requested JSON only.",
                    'Return {"ok": true}.',
                    {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
                )
                hardware["ai_probe"] = result.get("ok") is True
                client.post(
                    f"{config.ollama_url}/api/generate", json={"model": config.model, "keep_alive": 0}
                )
            if not hardware["ai_probe"]:
                hardware["capabilities"] = [
                    c for c in hardware["capabilities"] if c not in {"analyze", "quality"}
                ]
        except Exception as exc:
            hardware["ai_probe"] = False
            hardware["ai_error"] = f"Modeli nuk e përfundoi provën: {type(exc).__name__}"
            hardware["capabilities"] = [
                c for c in hardware["capabilities"] if c not in {"analyze", "quality"}
            ]
    return hardware


class Worker:
    def __init__(self, config: WorkerConfig):
        config, self.gpu_error = resolve_gpu(config)
        self.config = config
        self.cache = Path(config.cache_dir).resolve() / config.id
        self.cache.mkdir(parents=True, exist_ok=True)
        self.archive_dir = (
            Path(config.archive_dir).resolve()
            if config.archive_dir
            else self.cache.parent / "archive" / config.id
        )
        self.hardware = inspect_hardware(config)
        self.memory_gate = MemoryGate()
        self.ai_used = False
        self.ai_resident_gb = 0
        self.ai_gpu_percent = None  # Share of the loaded AI model in GPU memory; None until seen.
        self.active: dict[str, dict] = {}
        self.lost: set[str] = set()
        self.running: set[asyncio.Task] = set()
        self.stopped = asyncio.Event()
        self.client = httpx.AsyncClient(
            base_url=config.coordinator_url,
            headers={"Authorization": f"Bearer {config.token}"},
            verify=config.verify_tls,
            timeout=httpx.Timeout(360, connect=15),
        )

    async def heartbeat(self):
        while not self.stopped.is_set():
            try:
                async with httpx.AsyncClient(timeout=2) as model_client:
                    response = await model_client.get(self.config.ollama_url + "/api/ps")
                    response.raise_for_status()
                    loaded = [
                        m for m in response.json().get("models", []) if m.get("name") == self.config.model
                    ]
                    size = sum(m.get("size", 0) for m in loaded)
                    self.ai_resident_gb = size / 1024**3
                    if size:
                        self.ai_gpu_percent = round(100 * sum(m.get("size_vram", 0) for m in loaded) / size)
            except (httpx.HTTPError, ValueError, TypeError):
                self.ai_resident_gb = 0
            body = {
                "capabilities": self.hardware["capabilities"],
                "hardware": {
                    **self.hardware,
                    **self.memory_gate.check(
                        min_gb=self.config.memory_min_available_gb, max_percent=self.config.memory_max_percent
                    ),
                    "ai_resident_gb": self.ai_resident_gb,
                    "whisper_resident_gb": whisper_resident_gb(),
                    "ai_gpu_percent": self.ai_gpu_percent,
                    "gpu_error": self.gpu_error,
                    "cpu_percent": psutil.cpu_percent(),
                    "free_gb": round(shutil.disk_usage(self.cache).free / 1024**3, 1),
                    "archive_folder": str(self.archive_dir),
                    "archive_protocol": 1,
                    "cache_purge_generation": getattr(self, "cache_purge_generation", 0),
                },
            }
            body["leases"] = [
                {"task_id": task["id"], "lease_token": task["lease_token"]}
                for task in list(self.active.values())
            ]
            try:
                response = await self.client.post("/api/worker/heartbeat", json=body)
                response.raise_for_status()
                self.lost.update(response.json().get("lost") or [])
            except httpx.HTTPError:
                log.warning("Main-i nuk arrihet; agjenti pret lidhjen")
            try:
                await asyncio.wait_for(self.stopped.wait(), timeout=10)
            except TimeoutError:
                pass

    async def download_assets(self, task, directory):
        paths = {}
        for asset in task["assets"]:
            destination = directory / (asset["id"] + Path(asset["name"]).suffix)
            if not destination.exists() or sha256(destination) != asset["sha256"]:
                temp = destination.with_suffix(".part")
                size = 0
                async with self.client.stream(
                    "GET",
                    f"/api/worker/tasks/{task['id']}/assets/{asset['id']}",
                    headers={"X-Lease-Token": task["lease_token"]},
                ) as response:
                    response.raise_for_status()
                    with temp.open("wb") as handle:
                        async for block in response.aiter_bytes():
                            size += len(block)
                            if size > asset["size"]:
                                raise ValueError("Transferimi tejkaloi madhësinë e deklaruar")
                            handle.write(block)
                if size != asset["size"] or sha256(temp) != asset["sha256"]:
                    temp.unlink(missing_ok=True)
                    raise ValueError("Kontrolli i integritetit të segmentit dështoi")
                temp.replace(destination)
            paths[asset["id"]] = destination
        return paths

    def process(self, task, paths, directory):
        payload = task["payload"]
        if task["kind"] == "transcribe":
            return transcribe(
                paths[payload["audio_id"]],
                self.config.whisper_model,
                self.config.whisper_device,
                language=payload.get("language"),
                vocabulary=payload.get("vocabulary", ""),
                batch_size=self.config.whisper_batch_size,
            )
        if task["kind"] == "analyze":
            with httpx.Client(timeout=1200) as client:
                return LocalAI(
                    self.config.ollama_url, self.config.model, client, self.ai_keep_alive()
                ).analyze(
                    paths[payload["audio_id"]],
                    paths[payload["proxy_id"]],
                    payload["transcript"],
                    payload["duration"],
                    directory,
                    payload["threshold"],
                    payload.get("limits"),
                )
        if task["kind"] == "quality":
            from boti.quality import check_rendered

            with httpx.Client(timeout=1200) as client:
                return check_rendered(
                    LocalAI(self.config.ollama_url, self.config.model, client, self.ai_keep_alive()),
                    paths[payload["asset_id"]],
                    payload,
                    directory,
                    self.config,
                )
        if task["kind"] == "repair":
            from boti.quality import repair_metadata

            return repair_metadata(payload, paths[payload["segment_id"]], self.config)
        if task["kind"] == "render":
            destination = directory / "output.mp4"
            segments = self.clip_captions(payload, paths[payload["segment_id"]])
            if segments is not None:
                payload = {**payload, "segments": segments}
            result = render(
                paths[payload["segment_id"]],
                destination,
                payload,
                self.hardware["encoder"],
                paths.get(payload.get("logo_id")),
            )
            if segments is not None:
                result["segments"] = segments
            return {**result, "output": str(destination)}
        raise ValueError("Unknown task kind")

    def clip_captions(self, payload, segment) -> list | None:
        """Captions from the clip's own audio, transcribed before the first render.

        Captions taken from the long VOD chunk drift by words; the final check then rejects the clip
        and it is rendered a second time after the same retranscription. On a GPU this costs a few
        seconds, so it is done up front. None keeps the existing captions (CPU, no speech, errors)."""
        if self.config.whisper_device != "cuda" or not (payload.get("rules") or {}).get("captions", True):
            return None
        if not payload.get("segments"):
            return None  # No speech was found in this moment; nothing to correct.
        try:
            detected = transcribe(
                segment,
                self.config.whisper_model,
                self.config.whisper_device,
                language=payload.get("language"),
                vocabulary=payload.get("vocabulary", ""),
            )["segments"]
        except Exception as exc:  # GPU busy or out of memory: render with the existing captions.
            log.warning("Titrat nuk u ritranskriptuan para renderimit: %s", type(exc).__name__)
            return None
        finally:
            if self.hardware.get("gpu", {}).get("vram_gb", 0) < 10:
                release_whisper()  # A small card is needed by the AI model next to this render.
        return detected or None

    def ai_stays_loaded(self) -> bool:
        """A model fully in GPU memory holds no RAM, so reloading it for every task only wastes time.
        It is still unloaded when Whisper shares a small card with it."""
        if (self.ai_gpu_percent or 0) < 90:
            return False
        return self.config.whisper_device != "cuda" or self.hardware.get("gpu", {}).get("vram_gb", 0) >= 10

    def ai_keep_alive(self) -> str:
        return "10m" if self.ai_stays_loaded() else "30s"

    def ai_active(self) -> bool:
        return any(t["kind"] in {"analyze", "quality"} for t in self.active.values())

    async def execute_task(self, task):
        self.active[task["id"]] = task
        self.lost.discard(task["id"])
        directory = self.cache / task["id"] / task["lease_token"][:12]
        directory.mkdir(parents=True, exist_ok=True)
        try:
            if task["kind"] not in {"analyze", "quality"}:
                # Never unload the model under a parallel AI task.
                if not self.ai_active() and not self.ai_stays_loaded():
                    await self.release_idle_ai()
            else:
                self.ai_used = True
            if task["kind"] == "analyze" and not self.ai_stays_loaded():
                release_whisper()  # The vision model needs the RAM; analysis never uses Whisper.
            paths = await self.across_restarts(lambda: self.download_assets(task, directory))
            result = await asyncio.to_thread(self.process, task, paths, directory)
            if task["id"] in self.lost:
                log.warning("Caktimi skadoi; rezultati nuk dorëzohet")
                return
            if task["kind"] == "render":
                output = Path(result.pop("output"))
                from boti.archive import retain

                result["archive"] = await asyncio.to_thread(retain, output, self.archive_dir)

                async def blocks():
                    with output.open("rb") as handle:
                        while block := handle.read(1024 * 1024):
                            yield block

                digest = sha256(output)
                response = await self.across_restarts(
                    lambda: self.client.put(
                        f"/api/worker/tasks/{task['id']}/output",
                        content=blocks(),
                        headers={
                            "X-Lease-Token": task["lease_token"],
                            "Content-Type": "video/mp4",
                            "Content-Length": str(output.stat().st_size),
                            "X-SHA256": digest,
                        },
                    )
                )
                response.raise_for_status()
                result.update(response.json())
            response = await self.across_restarts(
                lambda: self.client.post(
                    f"/api/worker/tasks/{task['id']}/complete",
                    json={"lease_token": task["lease_token"], "result": result},
                )
            )
            response.raise_for_status()
            log.info("U përfundua %s: %s", task["kind"], task["id"])
        except Exception as exc:
            log.error("Detyra %s dështoi (%s)", task["id"], type(exc).__name__)
            # Request URLs include only internal identifiers, never credentials or access tokens.
            error = (
                str(exc)[:1200]
                if not isinstance(exc, httpx.HTTPError)
                else f"Lidhja/API: {type(exc).__name__}"
            )
            try:
                await self.client.post(
                    f"/api/worker/tasks/{task['id']}/fail",
                    json={"lease_token": task["lease_token"], "error": error, "retryable": True},
                )
            except httpx.HTTPError:
                pass
        finally:
            self.active.pop(task["id"], None)
            self.lost.discard(task["id"])
            shutil.rmtree(directory, ignore_errors=True)

    async def across_restarts(self, call, attempts=24, pause=5.0):
        """Retry a request to the main while it restarts (~20 s) instead of throwing away finished
        work; three such failures used to mark a good clip as technically failed."""
        for attempt in range(attempts):
            try:
                return await call()
            except httpx.TransportError:
                if attempt == attempts - 1 or self.stopped.is_set():
                    raise
                await asyncio.sleep(pause)

    async def wait_for_slot(self, seconds=5):
        """Sleep until a running task finishes or a few seconds pass, whichever is first."""
        if self.running:
            await asyncio.wait(self.running, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(seconds)

    async def release_idle_ai(self):
        if not self.ai_used:
            return
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                running = await client.get(self.config.ollama_url + "/api/ps")
                running.raise_for_status()
                if any(m.get("name") == self.config.model for m in running.json().get("models", [])):
                    response = await client.post(
                        self.config.ollama_url + "/api/generate",
                        json={"model": self.config.model, "keep_alive": 0},
                    )
                    response.raise_for_status()
            self.ai_used = False
        except httpx.HTTPError:
            pass  # Auto-expiry still applies; never interrupt a model used by an active task.

    async def run(self):
        heartbeat = asyncio.create_task(self.heartbeat())
        from boti.archive import service

        archive_service = asyncio.create_task(service(self))
        checked = time.monotonic()
        log.info(
            "%s u nis. Aftësitë: %s",
            self.config.id,
            ", ".join(self.hardware["capabilities"]) or "asnjë; shih doctor",
        )
        try:
            while not self.stopped.is_set():
                if time.monotonic() - checked > 300:
                    self.hardware = await asyncio.to_thread(inspect_hardware, self.config)
                    checked = time.monotonic()
                try:
                    from boti.purge import service_one

                    if await service_one(self):
                        continue
                    if len(self.active) >= self.config.slots:
                        await self.wait_for_slot()
                        continue
                    if self.memory_gate.check(
                        min_gb=self.config.memory_min_available_gb, max_percent=self.config.memory_max_percent
                    )["memory_paused"]:
                        if not self.active:
                            await self.release_idle_ai()
                            release_whisper()
                        await self.wait_for_slot()
                        continue
                    release_whisper(self.config.whisper_keep_seconds)
                    response = await self.client.post("/api/worker/claim")
                    response.raise_for_status()
                    task = response.json().get("task")
                    if task:
                        # Run it in the background and immediately ask for work for the free slot;
                        # the main only hands out a task that uses a different resource.
                        self.active[task["id"]] = task  # Reserve the slot before the task starts.
                        job = asyncio.create_task(self.execute_task(task))
                        self.running.add(job)
                        job.add_done_callback(self.running.discard)
                        continue
                except httpx.HTTPError:
                    log.warning("Radha nuk arrihet; riprovim pas 5 sekondash")
                await self.wait_for_slot()
        finally:
            self.stopped.set()
            if self.running:
                await asyncio.gather(*self.running, return_exceptions=True)
            await heartbeat
            await archive_service
            await self.client.aclose()


def run_worker(path: Path):
    config = WorkerConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
    asyncio.run(Worker(config).run())
