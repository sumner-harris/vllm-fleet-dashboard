#!/usr/bin/env python3
"""
vllm-fleet-agent — a dependency-free status agent for DGX Spark / HP ZGX nodes
running vLLM in Docker.

Exposes JSON over HTTP:
    GET /health   -> {"ok": true, ...}
    GET /stats    -> full node snapshot (GPU, host, docker, vLLM endpoints)

Only the Python standard library is used, so it runs on a bare node with no
pip install. Optional bearer-token auth via FLEET_AGENT_TOKEN.

Usage:
    python3 spark_agent.py --port 9900
Env:
    FLEET_AGENT_TOKEN   shared secret; if set, requests must send
                        "Authorization: Bearer <token>"
    FLEET_AGENT_BIND    bind address (default 0.0.0.0)
    FLEET_AGENT_PORT    port (default 9900)
    FLEET_VLLM_PORTS    comma-separated extra ports to probe for vLLM
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AGENT_VERSION = "1.8.0"
CACHE_TTL = 2.0  # seconds; collapses dashboard polls into one collection

# Continuous GPU sampling. nvidia-smi's utilization figure covers only about the
# last second, so a dashboard polling every 5s sees ~20% of the timeline and
# misses short bursts entirely. A background sampler watches the GPU the whole
# time and reports mean/peak/busy over a rolling window, so a 1-second embedding
# job is visible no matter when the scrape lands.
SAMPLE_INTERVAL_MS = int(os.environ.get("FLEET_SAMPLE_INTERVAL_MS", "500"))
SAMPLE_WINDOW_S = float(os.environ.get("FLEET_SAMPLE_WINDOW_S", "12"))
BUSY_THRESHOLD = float(os.environ.get("FLEET_BUSY_THRESHOLD", "20"))
RING_SECONDS = 180.0

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def run(cmd: list[str], timeout: float = 6.0) -> tuple[int, str, str]:
    """Run a command, never raise."""
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover
        return 1, "", f"{cmd[0]}: {exc}"


def to_num(value, default=None):
    if value is None:
        return default
    text = str(value).strip()
    if text in ("", "N/A", "[N/A]", "[Not Supported]", "Insufficient Permissions"):
        return default
    try:
        num = float(text)
    except ValueError:
        return default
    return int(num) if num.is_integer() else round(num, 2)


def http_json(url: str, timeout: float = 2.5):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# --------------------------------------------------------------------------
# GPU collection
# --------------------------------------------------------------------------

NVSMI_FIELDS = [
    "index",
    "uuid",
    "name",
    "memory.total",
    "memory.used",
    "memory.free",
    "utilization.gpu",
    "utilization.memory",
    "temperature.gpu",
    "power.draw",
    "power.limit",
    "clocks.sm",
    "persistence_mode",
]


def gpus_from_nvidia_smi() -> tuple[list[dict], str | None]:
    if not shutil.which("nvidia-smi"):
        return [], "nvidia-smi not on PATH"
    code, out, err = run(
        [
            "nvidia-smi",
            f"--query-gpu={','.join(NVSMI_FIELDS)}",
            "--format=csv,noheader,nounits",
        ]
    )
    if code != 0:
        return [], (err or out).strip()[:300] or "nvidia-smi failed"

    gpus = []
    for line in out.strip().splitlines():
        cells = [c.strip() for c in line.split(",")]
        if len(cells) < len(NVSMI_FIELDS):
            continue
        row = dict(zip(NVSMI_FIELDS, cells))
        total = to_num(row["memory.total"])
        used = to_num(row["memory.used"])
        gpus.append(
            {
                "index": to_num(row["index"], 0),
                "uuid": row["uuid"],
                "name": row["name"],
                "memory_total_mib": total,
                "memory_used_mib": used,
                "memory_free_mib": to_num(row["memory.free"]),
                "memory_used_pct": round(used / total * 100, 1)
                if total and used is not None
                else None,
                "util_gpu_pct": to_num(row["utilization.gpu"]),
                "util_mem_pct": to_num(row["utilization.memory"]),
                "temp_c": to_num(row["temperature.gpu"]),
                "power_w": to_num(row["power.draw"]),
                "power_limit_w": to_num(row["power.limit"]),
                "clock_sm_mhz": to_num(row["clocks.sm"]),
                "source": "nvidia-smi",
            }
        )
    return gpus, None


def gpus_from_tegra_sysfs() -> tuple[list[dict], str | None]:
    """Fallback for Tegra/GB10-class boards where nvidia-smi is unavailable.

    GPU load lives in sysfs; memory is unified with host RAM, so memory
    figures are filled in later from /proc/meminfo by collect_gpus().
    """
    load_paths = [
        "/sys/devices/platform/gpu.0/load",
        "/sys/devices/gpu.0/load",
        "/sys/class/devfreq/17000000.gpu/device/load",
    ]
    for path in load_paths:
        try:
            with open(path) as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        load = to_num(raw)
        if load is None:
            continue
        # sysfs reports per-mille (0-1000) on Tegra
        util = round(load / 10.0, 1) if load > 100 else float(load)
        name = "Integrated NVIDIA GPU"
        try:
            with open("/proc/device-tree/model") as fh:
                name = fh.read().strip("\x00").strip() or name
        except OSError:
            pass
        return (
            [
                {
                    "index": 0,
                    "uuid": None,
                    "name": name,
                    "util_gpu_pct": util,
                    "source": "tegra-sysfs",
                }
            ],
            None,
        )
    return [], "no NVIDIA GPU interface found (nvidia-smi and sysfs both absent)"


def host_memory() -> dict:
    info = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                kb = to_num(rest.strip().split(" ")[0])
                if kb is not None:
                    info[key] = kb / 1024.0  # MiB
    except OSError:
        return {}
    total = info.get("MemTotal")
    available = info.get("MemAvailable")
    if total is None:
        return {}
    used = total - available if available is not None else None
    return {
        "total_mib": round(total, 1),
        "available_mib": round(available, 1) if available is not None else None,
        "used_mib": round(used, 1) if used is not None else None,
        "used_pct": round(used / total * 100, 1) if used is not None else None,
    }


UNIFIED_HINTS = ("gb10", "spark", "orin", "thor", "grace blackwell", "igpu")


class GpuSampler:
    """Streams `nvidia-smi ... -lms N` and keeps a short ring of samples.

    One long-lived subprocess, not one per reading, so the cost is negligible.
    Falls back silently: if nothing can be sampled the agent still reports the
    point-in-time values it always did.
    """

    def __init__(self) -> None:
        self._ring: dict[int, deque] = {}
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._started = False
        self._error: str | None = None
        self._last_reading = 0.0
        self._t_start = 0.0
        self.source: str | None = None

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._t_start = time.time()
        threading.Thread(target=self._run, daemon=True, name="gpu-sampler").start()

    def _record(self, idx: int, util: float, mem: float | None) -> None:
        now = time.time()
        with self._lock:
            ring = self._ring.setdefault(int(idx), deque())
            ring.append((now, float(util), float(mem or 0)))
            cutoff = now - RING_SECONDS
            while ring and ring[0][0] < cutoff:
                ring.popleft()
            self._last_reading = now

    def _run(self) -> None:
        # NVML first: the library nvidia-smi itself sits on. No subprocess, no
        # pipe buffering, microseconds per read. nvidia-smi streaming is the
        # fallback for a box where the library can't be loaded.
        if self._run_nvml():
            return
        self._run_smi()

    def _run_nvml(self) -> bool:
        import ctypes
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
        except OSError:
            return False

        class Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        class Mem(ctypes.Structure):
            _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                        ("used", ctypes.c_ulonglong)]

        try:
            init = getattr(lib, "nvmlInit_v2", None) or lib.nvmlInit
            count_fn = getattr(lib, "nvmlDeviceGetCount_v2", None) or lib.nvmlDeviceGetCount
            handle_fn = (getattr(lib, "nvmlDeviceGetHandleByIndex_v2", None)
                         or lib.nvmlDeviceGetHandleByIndex)
            if init() != 0:
                return False
            n = ctypes.c_uint(0)
            if count_fn(ctypes.byref(n)) != 0 or n.value == 0:
                return False
            handles = []
            for i in range(n.value):
                h = ctypes.c_void_p()
                if handle_fn(ctypes.c_uint(i), ctypes.byref(h)) == 0:
                    handles.append((i, h))
        except Exception:
            return False
        if not handles:
            return False

        self.source = "nvml"
        self._error = None
        step = SAMPLE_INTERVAL_MS / 1000.0
        while True:
            t0 = time.time()
            got = 0
            for i, h in handles:
                u = Util()
                if lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) != 0:
                    continue
                m = Mem()
                # Unified-memory boards (GB10) answer NOT_SUPPORTED here: fine.
                mem = m.used / 1048576 if lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) == 0 else None
                self._record(i, u.gpu, mem)
                got += 1
            self._error = None if got else "NVML returned no utilization readings"
            time.sleep(max(0.05, step - (time.time() - t0)))

    def _run_smi(self) -> None:
        self.source = "nvidia-smi"
        while True:
            if not shutil.which("nvidia-smi"):
                self._error = "nvidia-smi not on PATH"
                return
            cmd = [
                "nvidia-smi",
                "--query-gpu=index,utilization.gpu,memory.used",
                "--format=csv,noheader,nounits",
                # The long form: "-lms500" is rejected outright ("not recognized"),
                # which is how the sampler silently never ran before 1.7.0.
                f"--loop-ms={SAMPLE_INTERVAL_MS}",
            ]
            # nvidia-smi holds its output in a block buffer when writing to a
            # pipe; stdbuf asks for line-at-a-time so timestamps are real.
            if shutil.which("stdbuf"):
                cmd = ["stdbuf", "-oL"] + cmd
            try:
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
                )
            except Exception as exc:
                self._error = f"sampler failed to start: {exc}"
                time.sleep(30)
                continue

            lines = 0
            try:
                for line in self._proc.stdout:  # type: ignore[union-attr]
                    cells = [c.strip() for c in line.split(",")]
                    if len(cells) < 3:
                        continue
                    idx, util, mem = to_num(cells[0]), to_num(cells[1]), to_num(cells[2])
                    if idx is None or util is None:
                        continue
                    self._record(int(idx), util, mem)
                    lines += 1
                    self._error = None
            except Exception as exc:
                self._error = f"sampler read error: {exc}"
            if not lines:
                # Exited without a single reading: say why instead of retrying silently.
                err = ""
                try:
                    err = (self._proc.stderr.read() or "").strip()  # type: ignore[union-attr]
                except Exception:
                    pass
                self._error = "nvidia-smi sampler exited: " + (err.splitlines()[0] if err else
                                                              f"code {self._proc.poll()}")[:160]
            time.sleep(5)  # nvidia-smi died (driver reload?) — restart it

    def window(self, index: int, seconds: float = SAMPLE_WINDOW_S) -> dict | None:
        cutoff = time.time() - seconds
        with self._lock:
            ring = self._ring.get(index)
            pts = [p for p in ring if p[0] >= cutoff] if ring else []
        if not pts:
            return None
        utils = [p[1] for p in pts]
        mems = [p[2] for p in pts]
        busy = sum(1 for u in utils if u >= BUSY_THRESHOLD)
        return {
            "window_s": round(seconds, 1),
            "samples": len(pts),
            "interval_ms": SAMPLE_INTERVAL_MS,
            "util_mean": round(sum(utils) / len(utils), 1),
            "util_max": round(max(utils), 1),
            "util_min": round(min(utils), 1),
            "busy_pct": round(busy / len(utils) * 100, 1),
            "busy_threshold": BUSY_THRESHOLD,
            "mem_used_max_mib": round(max(mems), 1) if any(mems) else None,
        }

    @property
    def error(self) -> str | None:
        if self._error:
            return self._error
        # Started a while ago and still nothing: never let that pass silently.
        if self._started and time.time() - self._last_reading > 30 and self._t_start \
                and time.time() - self._t_start > 30:
            return "GPU sampler has produced no readings"
        return None


SAMPLER = GpuSampler()


def collect_gpus() -> dict:
    gpus, error = gpus_from_nvidia_smi()
    if not gpus:
        gpus, fallback_error = gpus_from_tegra_sysfs()
        error = error if gpus else (fallback_error or error)

    hmem = host_memory()
    model = board_model()
    unified = any(h in (model or "").lower() for h in UNIFIED_HINTS) or any(
        h in (g.get("name") or "").lower() for h in UNIFIED_HINTS for g in gpus
    )

    for gpu in gpus:
        win = SAMPLER.window(int(gpu.get("index") or 0))
        gpu["window"] = win
        if win:
            # The point sample is a coin flip on a bursty box; the window is not.
            gpu["util_gpu_pct_sampled"] = gpu.get("util_gpu_pct")
            gpu["util_gpu_pct"] = win["util_mean"]
            gpu["util_peak_pct"] = win["util_max"]
            gpu["busy_pct"] = win["busy_pct"]

        # On unified-memory boards (DGX Spark GB10 and friends) the GPU shares
        # one physical pool with the CPU. Report the host pool so the number
        # means something, and label it so the dashboard can say so.
        if unified and hmem:
            if not gpu.get("memory_total_mib"):
                gpu["memory_total_mib"] = hmem.get("total_mib")
                gpu["memory_used_mib"] = hmem.get("used_mib")
                gpu["memory_free_mib"] = hmem.get("available_mib")
                gpu["memory_used_pct"] = hmem.get("used_pct")
                gpu["memory_source"] = "host-unified"
            else:
                gpu["memory_source"] = gpu.get("source")
            gpu["unified_memory"] = True
        else:
            gpu["unified_memory"] = False
            gpu["memory_source"] = gpu.get("source")

    return {
        "gpus": gpus,
        "gpu_error": error,
        "host_memory": hmem,
        "unified": unified,
        "sampler_error": SAMPLER.error,
        "sampler_source": SAMPLER.source,
    }


def board_model() -> str | None:
    for path in ("/proc/device-tree/model", "/sys/class/dmi/id/product_name"):
        try:
            with open(path) as fh:
                text = fh.read().strip("\x00").strip()
            if text:
                return text
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------
# Docker collection
# --------------------------------------------------------------------------

VLLM_HINTS = ("vllm", "openai.api_server", "vllm-openai")
OLLAMA_HINTS = ("ollama",)
# Open WebUI talks TO Ollama and carries OLLAMA_* env vars, so it must be
# classified before Ollama or it would be probed as a model server.
WEBUI_HINTS = ("open-webui", "openwebui", "open_webui")
DEFAULT_OLLAMA_PORT = 11434
INSPECT_CHUNK = 40  # keep argv and output size sane on busy hosts


def docker_available() -> bool:
    return bool(shutil.which("docker"))


def dig(obj, *path, default=None):
    """Walk a nested dict safely; docker inspect output varies by version."""
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def collect_containers() -> tuple[list[dict], str | None]:
    if not docker_available():
        return [], "docker not on PATH"
    code, out, err = run(["docker", "ps", "-a", "--format", "{{.ID}}"], timeout=8.0)
    if code != 0:
        return [], (err or out).strip()[:300] or "docker ps failed"
    ids = [line.strip() for line in out.splitlines() if line.strip()]
    if not ids:
        return [], None

    containers, errors = [], []
    for i in range(0, len(ids), INSPECT_CHUNK):
        chunk = ids[i : i + INSPECT_CHUNK]
        # No --format: plain `docker inspect` emits a JSON array on every
        # version. (An earlier build used a Go template with `dict`, which
        # docker's template engine does not define.)
        code, out, err = run(["docker", "inspect", *chunk], timeout=20.0)
        if code != 0:
            errors.append((err or out).strip()[:200])
            continue
        try:
            raws = json.loads(out)
        except json.JSONDecodeError as exc:
            errors.append(f"could not parse docker inspect output: {exc}")
            continue
        for raw in raws:
            try:
                containers.append(normalize_container(raw))
            except Exception as exc:  # one odd container must not kill the rest
                errors.append(f"{raw.get('Id', '?')[:12]}: {exc}"[:200])
    return containers, "; ".join(errors)[:300] or None


def normalize_container(raw: dict) -> dict:
    cfg = raw.get("Config") or {}
    state = raw.get("State") or {}

    argv: list[str] = []
    for value in (cfg.get("Entrypoint"), cfg.get("Cmd"), raw.get("Args")):
        if isinstance(value, list):
            argv.extend(str(v) for v in value)
    blob = " ".join(argv).lower()
    image = str(cfg.get("Image") or "").lower()

    env = {}
    for item in cfg.get("Env") or []:
        key, _, value = str(item).partition("=")
        env[key] = value

    is_router = any(os.path.basename(str(a)) == "vllm-router" for a in argv)
    is_vllm = not is_router and (
        any(h in blob for h in VLLM_HINTS)
        or any(h in image for h in VLLM_HINTS)
        or any(k.startswith("VLLM_") for k in env)
    )
    name_l = str(raw.get("Name") or "").lower()
    is_webui = any(h in image or h in blob or h in name_l for h in WEBUI_HINTS)
    is_ollama = not is_vllm and not is_webui and (
        any(h in blob for h in OLLAMA_HINTS)
        or any(h in image for h in OLLAMA_HINTS)
        or any(k.startswith("OLLAMA_") for k in env)
    )
    if is_webui:
        engine = "webui"
    elif is_vllm:
        engine = "vllm"
    elif is_ollama:
        engine = "ollama"
    else:
        engine = None

    ports = []
    for container_port, bindings in (dig(raw, "NetworkSettings", "Ports", default={}) or {}).items():
        cport = to_num(str(container_port).split("/")[0])
        for binding in bindings or []:
            hport = to_num((binding or {}).get("HostPort"))
            if hport:
                ports.append(
                    {
                        "host_ip": (binding or {}).get("HostIp") or "0.0.0.0",
                        "host_port": hport,
                        "container_port": cport,
                    }
                )

    netmode = str(dig(raw, "HostConfig", "NetworkMode", default="") or "")
    # --network host publishes nothing, so recover the port from argv/env.
    arg_port = argv_flag(argv, "--port") or env.get("VLLM_PORT") or env.get("PORT")
    if engine == "ollama":
        # Ollama takes its bind address from OLLAMA_HOST, e.g. "0.0.0.0:11434".
        arg_port = arg_port or host_port_of(env.get("OLLAMA_HOST"))
    elif engine == "webui":
        arg_port = arg_port or host_port_of(env.get("WEBUI_URL")) or "8080"
    if not ports and to_num(arg_port):
        ports.append(
            {"host_ip": "0.0.0.0", "host_port": to_num(arg_port), "container_port": to_num(arg_port)}
        )
    if not ports and netmode.startswith("host"):
        default_port = {"ollama": DEFAULT_OLLAMA_PORT, "webui": 8080}.get(engine, 8000)
        if engine:
            ports.append({"host_ip": "0.0.0.0", "host_port": default_port,
                          "container_port": default_port})

    status = state.get("Status")
    started = state.get("StartedAt")
    return {
        "id": str(raw.get("Id") or "")[:12],
        "name": str(raw.get("Name") or "").lstrip("/"),
        "image": cfg.get("Image"),
        "state": status,
        "health": dig(state, "Health", "Status"),
        "started_at": started,
        "uptime_s": iso_age(started) if status == "running" else None,
        "restarts": to_num(raw.get("RestartCount"), 0),
        "network_mode": netmode,
        "network_ips": [n["IPAddress"] for n in
                        (dig(raw, "NetworkSettings", "Networks", default={}) or {}).values()
                        if n and n.get("IPAddress")],
        "worker_port": to_num(arg_port),
        "worker_count": (to_num(argv_flag(argv, "--data-parallel-size-local")
                             or argv_flag(argv, "--data-parallel-size") or 1)
                         if "--data-parallel-multi-port-external-lb" in argv else 1),
        "ports": ports,
        "is_vllm": is_vllm,
        "engine": engine,
        "model_arg": argv_flag(argv, "--model") or env.get("MODEL"),
        "served_model_name": argv_flag(argv, "--served-model-name"),
        "tensor_parallel_size": to_num(argv_flag(argv, "--tensor-parallel-size")),
        "gpu_memory_utilization": to_num(argv_flag(argv, "--gpu-memory-utilization")),
        "max_model_len": to_num(argv_flag(argv, "--max-model-len")),
    }


def host_port_of(value: str | None) -> str | None:
    """Pull the port out of an OLLAMA_HOST-style value ("0.0.0.0:11434", ":11434")."""
    if not value:
        return None
    tail = str(value).rsplit(":", 1)[-1].strip("/")
    return tail if tail.isdigit() else None


def argv_flag(argv: list[str], flag: str) -> str | None:
    for i, token in enumerate(argv):
        if token == flag and i + 1 < len(argv):
            return argv[i + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return None


def iso_delta(stamp: str | None) -> int | None:
    """Signed seconds between an ISO timestamp and now: positive = in the past."""
    if not stamp:
        return None
    text = str(stamp).strip()
    if text.startswith("0001-01-01"):
        return None
    text = re.sub(r"\.(\d{6})\d+", r".\1", text).replace("Z", "+00:00")
    try:
        import datetime as _dt

        moment = _dt.datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_dt.timezone.utc)
        return int((_dt.datetime.now(_dt.timezone.utc) - moment).total_seconds())
    except Exception:
        return None


def iso_age(stamp: str | None) -> int | None:
    """Seconds since an ISO timestamp (container start time)."""
    delta = iso_delta(stamp)
    return None if delta is None else max(0, delta)


def iso_until(stamp: str | None) -> int | None:
    """Seconds from now until an ISO timestamp (Ollama's expires_at)."""
    delta = iso_delta(stamp)
    return None if delta is None else max(0, -delta)


# --------------------------------------------------------------------------
# vLLM endpoint probing (from the node itself, so host-network and
# loopback-bound servers are still found)
# --------------------------------------------------------------------------


def candidate_servers(containers: list[dict]) -> list[tuple[int, dict | None, str, bool]]:
    """(port, container, engine, implicit) for every model server worth probing."""
    seen: dict[int, tuple[dict | None, str, bool]] = {}
    # Explicit client port for engines behind a separate gateway, e.g.
    # FLEET_VLLM_GATEWAYS=engine:8031/8032 (OpenAI[/Anthropic]). Resolve private IPs at each poll.
    gateways = {}
    for spec in os.getenv("FLEET_VLLM_GATEWAYS", "").split(","):
        name, _, ports = spec.strip().rpartition(":")
        parts = ports.split("/")
        if name and len(parts) <= 2 and all(p.isdecimal() and 0 < int(p) <= 65535 for p in parts):
            gateways[name] = dict(zip(("openai", "anthropic"), map(int, parts)))
    for c in containers:
        if c["state"] != "running" or c.get("engine") not in ("vllm", "ollama"):
            continue
        if c["engine"] == "vllm" and c["name"] in gateways:
            apis = gateways[c["name"]]
            seen[apis["openai"]] = (dict(c, behind_gateway=True, apis=apis), "vllm", False)
            continue
        for p in c["ports"]:
            port = p.get("host_port")
            if port and port not in seen:
                seen[port] = (c, c["engine"], False)

    for env_name, engine in (("FLEET_VLLM_PORTS", "vllm"), ("FLEET_OLLAMA_PORTS", "ollama")):
        for raw in (os.environ.get(env_name) or "").split(","):
            port = to_num(raw.strip())
            if port and port not in seen:
                seen[port] = (None, engine, False)

    # Ollama is usually a systemd service with no container to inspect, so try
    # the default port. Implicit probes are dropped unless something answers —
    # a node without Ollama must not sprout a phantom "down" row.
    if DEFAULT_OLLAMA_PORT not in seen:
        seen[DEFAULT_OLLAMA_PORT] = (None, "ollama", True)

    return [(port, c, engine, imp) for port, (c, engine, imp) in sorted(seen.items())]


def _hex_ip(raw: str) -> str:
    """/proc/net/tcp local_address hex -> dotted or colon notation."""
    if len(raw) == 8:  # IPv4, little-endian
        octets = [int(raw[i : i + 2], 16) for i in range(0, 8, 2)][::-1]
        return ".".join(str(o) for o in octets)
    if len(raw) == 32:  # IPv6, little-endian within each 4-byte group
        groups = [raw[i : i + 8] for i in range(0, 32, 8)]
        flat = b""
        for g in groups:
            flat += bytes.fromhex(g)[::-1]
        if flat == b"\x00" * 16:
            return "::"
        if flat == b"\x00" * 15 + b"\x01":
            return "::1"
        if flat[:12] == b"\x00" * 10 + b"\xff\xff":  # IPv4-mapped
            return ".".join(str(b) for b in flat[12:])
        return ":".join(flat[i : i + 2].hex() for i in range(0, 16, 2))
    return raw


def listen_map() -> dict[int, list[str]]:
    """port -> addresses it is LISTENing on, straight from the kernel.

    This is how the agent knows whether a server is reachable from the network
    or only from the machine itself — without changing anything about how the
    server is run.
    """
    ports: dict[int, list[str]] = {}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as fh:
                next(fh, None)  # header
                for line in fh:
                    cols = line.split()
                    if len(cols) < 4 or cols[3] != "0A":  # 0A = TCP_LISTEN
                        continue
                    local = cols[1]
                    addr_hex, _, port_hex = local.rpartition(":")
                    try:
                        port = int(port_hex, 16)
                    except ValueError:
                        continue
                    addr = _hex_ip(addr_hex)
                    bucket = ports.setdefault(port, [])
                    if addr not in bucket:
                        bucket.append(addr)
        except OSError:
            continue
    return ports


LOOPBACK_PREFIXES = ("127.", "::1")


def classify_bind(port: int, listens: dict[int, list[str]]) -> tuple[str, list[str]]:
    """-> ("all" | "loopback" | "specific" | "unknown", addresses)"""
    addrs = listens.get(port) or []
    if not addrs:
        return "unknown", []
    if any(a in ("0.0.0.0", "::") for a in addrs):
        return "all", addrs
    if all(a.startswith(LOOPBACK_PREFIXES) for a in addrs):
        return "loopback", addrs
    return "specific", addrs


def blank_entry(port: int, container: dict | None, engine: str) -> dict:
    return {
        "port": port,
        "engine": engine,
        "container": container["name"] if container else None,
        "container_id": container["id"] if container else None,
        "image": container["image"] if container else None,
        "uptime_s": container["uptime_s"] if container else None,
        "restarts": container["restarts"] if container else None,
        "health": container["health"] if container else None,
        "tensor_parallel_size": container.get("tensor_parallel_size") if container else None,
        "max_model_len": container.get("max_model_len") if container else None,
        "gpu_memory_utilization": container.get("gpu_memory_utilization") if container else None,
        "reachable": False,
        "models": [],
        "error": None,
    }


COUNTER_KEYS = (
    "vllm:generation_tokens_total",
    "vllm:prompt_tokens_total",
    "vllm:e2e_request_latency_seconds_sum",
    "vllm:e2e_request_latency_seconds_count",
    "vllm:time_to_first_token_seconds_sum",
    "vllm:time_to_first_token_seconds_count",
)


def probe_vllm(port: int, container: dict | None, host: str = "127.0.0.1", rank=None) -> dict:
    """Liveness and model names from /v1/models; token counts from /metrics.

    The two are deliberately independent. With API keys enabled, /v1/models
    answers 401 to the agent (which sends no key) while authenticated users keep
    generating tokens. If a refused /v1/models stopped the /metrics scrape, those
    real tokens would never be counted. vLLM's key guards /v1 routes, not
    /metrics, so any server that *answers* gets its counters read.
    """
    base = f"http://{host}:{port}"
    entry = blank_entry(port, container, "vllm")
    answered = False
    try:
        payload = http_json(f"{base}/v1/models")
        entry["reachable"] = answered = True
        for item in (payload or {}).get("data", []) or []:
            entry["models"].append(
                {
                    "id": item.get("id"),
                    "max_model_len": item.get("max_model_len"),
                    "owned_by": item.get("owned_by"),
                }
            )
    except urllib.error.HTTPError as exc:
        answered = True
        entry["http_status"] = exc.code
        if exc.code in (401, 403):
            entry["reachable"] = True          # up, just keyed
            entry["auth_required"] = True
        else:
            entry["error"] = f"HTTP {exc.code} on /v1/models"
    except Exception as exc:
        entry["error"] = str(exc)[:200]

    if answered:
        metrics, metrics_error = fetch_metrics(port, host=host, rank=rank)
        entry["metrics"] = metrics
        entry["metrics_error"] = metrics_error
        if metrics and not entry["reachable"]:
            # e.g. a gateway that 404s /v1/models but serves /metrics: it is
            # working, and its counters must keep being read
            entry["reachable"] = True
        if not entry["models"] and metrics and metrics.get("_model_names"):
            for name in metrics["_model_names"]:
                entry["models"].append({"id": name, "from": "metrics"})
    else:
        entry["metrics"] = None
        entry["metrics_error"] = "server unreachable"

    if not entry["models"] and container:
        fallback = container.get("served_model_name") or container.get("model_arg")
        if fallback:
            entry["models"].append({"id": fallback, "from": "container-args"})
    return entry


def mib(value) -> float | None:
    """Bytes -> MiB, or None for a missing/zero value."""
    num = to_num(value)
    if not num:
        return None
    return round(num / 1048576.0, 1)


def probe_ollama(port: int, container: dict | None, host: str = "127.0.0.1") -> dict:
    """Ollama has no metrics endpoint; what it does have is an honest view of
    which models are resident in VRAM and which are pulled and ready."""
    base = f"http://{host}:{port}"
    entry = blank_entry(port, container, "ollama")
    entry["metrics"] = None
    entry["metrics_error"] = "Ollama exposes no Prometheus metrics"
    entry["loaded"] = []
    entry["available"] = []

    try:
        version = http_json(f"{base}/api/version")
        entry["reachable"] = True
        entry["engine_version"] = (version or {}).get("version")
    except urllib.error.HTTPError as exc:
        entry["error"] = f"HTTP {exc.code} on /api/version"
        return entry
    except Exception as exc:
        entry["error"] = str(exc)[:200]
        return entry

    try:  # models currently resident in memory
        for m in (http_json(f"{base}/api/ps") or {}).get("models", []) or []:
            details = m.get("details") or {}
            entry["loaded"].append(
                {
                    "id": m.get("name") or m.get("model"),
                    "vram_mib": mib(m.get("size_vram")),
                    "size_mib": mib(m.get("size")),
                    "expires_in_s": iso_until(m.get("expires_at")),
                    "parameter_size": details.get("parameter_size"),
                    "quantization": details.get("quantization_level"),
                    "family": details.get("family"),
                }
            )
    except Exception as exc:
        entry["ps_error"] = str(exc)[:200]

    try:  # everything pulled onto this box, ready to load on first request
        for m in (http_json(f"{base}/api/tags") or {}).get("models", []) or []:
            details = m.get("details") or {}
            entry["available"].append(
                {
                    "id": m.get("name") or m.get("model"),
                    "size_mib": mib(m.get("size")),
                    "parameter_size": details.get("parameter_size"),
                    "quantization": details.get("quantization_level"),
                    "modified_at": m.get("modified_at"),
                }
            )
    except Exception as exc:
        entry["tags_error"] = str(exc)[:200]

    entry["models"] = [{"id": m["id"], "from": "ollama-ps"} for m in entry["loaded"] if m.get("id")]
    entry["loaded_count"] = len(entry["loaded"])
    entry["available_count"] = len(entry["available"])
    entry["vram_mib"] = round(sum(m.get("vram_mib") or 0 for m in entry["loaded"]), 1) or None
    expiries = [m["expires_in_s"] for m in entry["loaded"] if m.get("expires_in_s")]
    entry["next_unload_s"] = min(expiries) if expiries else None
    return entry


def probe_gateway_workers(port, container):
    entry = blank_entry(port, container, "vllm")
    base = container.get("worker_port")
    count = container.get("worker_count") or 1
    if not base or not container["network_ips"]:
        entry["error"] = "Missing Docker network address or worker port"
        return entry
    workers = []
    for rank in range(int(count)):
        for host in container["network_ips"]:
            worker = probe_vllm(base + rank, container, host, rank=rank)
            if worker["reachable"]:
                break
        workers.append(worker)
    entry["models"] = next((w["models"] for w in workers if w["models"]), [])
    entry["auth_required"] = any(w.get("auth_required") for w in workers)
    # Per-worker counters. Summing before differencing hides a single worker's
    # restart (its counter resets, the sum drops, the interval is lost or partly
    # subtracted); the server differences each worker on its own instead.
    entry["workers"] = [
        {
            "rank": rank,
            "port": w["port"],
            "reachable": w["reachable"],
            "counters": {k: (w.get("metrics") or {}).get(k) for k in COUNTER_KEYS},
        }
        for rank, w in enumerate(workers)
    ]
    failures = [f"{w['port']}: {w['error']}" for w in workers if not w["reachable"]]
    entry["reachable"] = not failures
    entry["error"] = ", ".join(failures) or None
    entry["metrics"] = None
    errors = [f"{w['port']}: {w.get('metrics_error') or 'no recognized metrics'}"
              for w in workers if not w.get("metrics")]
    entry["metrics_error"] = ", ".join(errors) or None
    if not errors:
        metrics = {}
        for key in WANTED_METRICS:
            values = [w["metrics"][key] for w in workers if key in w["metrics"]]
            if values:
                metrics[key] = sum(values) / len(values) if key.endswith("_perc") else sum(values)
        entry["metrics"] = metrics
    return entry


def collect_servers(containers: list[dict]) -> list[dict]:
    cands = candidate_servers(containers)
    if not cands:
        return []

    listens = listen_map()

    def probe(item):
        port, container, engine, implicit = item
        if container and container.get("behind_gateway"):
            entry = probe_gateway_workers(port, container)
            if "anthropic" in container["apis"]:
                entry["apis"] = container["apis"]
            entry["bind_scope"], entry["listen_addrs"] = classify_bind(port, listens)
            return entry
        run = probe_ollama if engine == "ollama" else probe_vllm
        entry = run(port, container)
        scope, addrs = classify_bind(port, listens)

        # A server told to bind one interface (OLLAMA_HOST=10.0.0.5:11434, or
        # vLLM --host <ip>) does not answer on loopback at all. The kernel knows
        # where it is listening, so try that before giving up.
        if not entry["reachable"]:
            for addr in addrs:
                if addr.startswith(LOOPBACK_PREFIXES) or addr in ("0.0.0.0", "::"):
                    continue
                retry = run(port, container, addr)
                if retry["reachable"]:
                    retry["probe_host"] = addr
                    entry = retry
                    break

        entry.setdefault("probe_host", "127.0.0.1")
        entry["implicit"] = implicit
        entry["bind_scope"] = scope
        entry["listen_addrs"] = addrs
        return entry

    with ThreadPoolExecutor(max_workers=min(8, len(cands))) as pool:
        results = list(pool.map(probe, cands))
    # an unprompted guess that found nothing is not news
    return [e for e in results if e["reachable"] or not e.get("implicit")]


def collect_webuis(containers: list[dict]) -> list[dict]:
    """Open WebUI and friends: not model servers, but worth linking to."""
    listens = listen_map()
    uis = []
    for c in containers:
        if c.get("engine") != "webui" or c["state"] != "running":
            continue
        for p in c["ports"]:
            uis.append(
                {
                    "name": c["name"],
                    "image": c["image"],
                    "port": p.get("host_port"),
                    "uptime_s": c["uptime_s"],
                    "restarts": c["restarts"],
                    "bind_scope": classify_bind(p.get("host_port"), listens)[0],
                    "listen_addrs": classify_bind(p.get("host_port"), listens)[1],
                }
            )
            break
    return uis


# --------------------------------------------------------------------------
# Prometheus /metrics scraping (done on the node, so vLLM servers bound to
# 127.0.0.1 are still covered)
# --------------------------------------------------------------------------

WANTED_METRICS = {
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:num_requests_swapped",
    "vllm:gpu_cache_usage_perc",
    "vllm:kv_cache_usage_perc",
    "vllm:cpu_cache_usage_perc",
    "vllm:prompt_tokens_total",
    "vllm:generation_tokens_total",
    "vllm:num_preemptions_total",
    "vllm:request_success_total",
    "vllm:e2e_request_latency_seconds_sum",
    "vllm:e2e_request_latency_seconds_count",
    "vllm:time_to_first_token_seconds_sum",
    "vllm:time_to_first_token_seconds_count",
    "vllm:time_per_output_token_seconds_sum",
    "vllm:time_per_output_token_seconds_count",
}

_SAMPLE_RE = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?P<labels>\{[^}]*\})?\s+(?P<value>[^\s]+)")


def parse_prometheus(text: str, rank=None) -> dict:
    """Sum each wanted metric across label sets; also note the model_name label."""
    totals: dict[str, float] = {}
    model_names: list[str] = []
    # If the frontend exports multiple engines for a metric, keep the local rank.
    engines = {}
    if rank is not None:
        for sample in re.finditer(r'^(vllm:[\w:]+)\{([^}]+)\}', text, re.M):
            label = re.search(r'\bengine="(\d+)"', sample[2])
            if label:
                engines.setdefault(sample[1], set()).add(label[1])
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE_RE.match(line)
        if not m:
            continue
        name = m.group("name")
        if name not in WANTED_METRICS:
            continue
        try:
            value = float(m.group("value"))
        except ValueError:
            continue
        if value != value:  # NaN
            continue
        if len(engines.get(name, ())) > 1:
            label = re.search(r'\bengine="(\d+)"', m.group("labels") or "")
            if label and label[1] != str(rank):
                continue
        totals[name] = totals.get(name, 0.0) + value
        labels = m.group("labels") or ""
        lm = re.search(r'model_name="([^"]*)"', labels)
        if lm and lm.group(1) and lm.group(1) not in model_names:
            model_names.append(lm.group(1))
    if model_names:
        totals["_model_names"] = model_names  # type: ignore[assignment]
    return totals


def fetch_metrics(port: int, timeout: float = 2.5, host: str = "127.0.0.1", rank=None) -> tuple[dict | None, str | None]:
    url = f"http://{host}:{port}/metrics"
    try:
        req = urllib.request.Request(url, headers={"Accept": "text/plain"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        return parse_prometheus(body, rank), None
    except Exception as exc:
        return None, str(exc)[:200]


# --------------------------------------------------------------------------
# snapshot
# --------------------------------------------------------------------------


def load_avg() -> list[float] | None:
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except OSError:
        return None


def disk_root() -> dict | None:
    try:
        usage = shutil.disk_usage("/")
    except OSError:
        return None
    return {
        "total_gib": round(usage.total / 1024**3, 1),
        "used_gib": round(usage.used / 1024**3, 1),
        "used_pct": round(usage.used / usage.total * 100, 1),
    }


def build_snapshot() -> dict:
    t0 = time.time()
    gpu_info = collect_gpus()
    containers, docker_error = collect_containers()
    servers = collect_servers(containers)
    web_uis = collect_webuis(containers)
    return {
        "agent_version": AGENT_VERSION,
        "collected_at": time.time(),
        "collect_ms": int((time.time() - t0) * 1000),
        "hostname": socket.gethostname(),
        "board_model": board_model(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "uptime_s": host_uptime(),
        "load_avg": load_avg(),
        "cpu_count": os.cpu_count(),
        "disk_root": disk_root(),
        "host_memory": gpu_info["host_memory"],
        "unified_memory": gpu_info["unified"],
        "gpus": gpu_info["gpus"],
        "gpu_error": gpu_info["gpu_error"],
        "sampler_error": gpu_info.get("sampler_error"),
        "sampler_source": gpu_info.get("sampler_source"),
        "docker_error": docker_error,
        "containers": containers,
        "servers": servers,
        "vllm": servers,   # kept so an older dashboard still reads this agent
        "web_uis": web_uis,
    }


def host_uptime() -> int | None:
    try:
        with open("/proc/uptime") as fh:
            return int(float(fh.read().split()[0]))
    except (OSError, ValueError):
        return None


_cache: dict = {"at": 0.0, "data": None}


def cached_snapshot() -> dict:
    now = time.time()
    if _cache["data"] is not None and now - _cache["at"] < CACHE_TTL:
        return _cache["data"]
    data = build_snapshot()
    _cache.update(at=now, data=data)
    return data


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = f"vllm-fleet-agent/{AGENT_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep journald quiet
        if os.environ.get("FLEET_AGENT_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = os.environ.get("FLEET_AGENT_TOKEN")
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        return header.strip() == f"Bearer {token}"

    def do_OPTIONS(self):
        self._send(204, {})

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            self._send(200, {"ok": True, "agent_version": AGENT_VERSION,
                             "hostname": socket.gethostname()})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if path in ("/", "/stats"):
            try:
                self._send(200, cached_snapshot())
            except Exception as exc:
                self._send(500, {"error": f"collection failed: {exc}"})
            return
        self._send(404, {"error": "not found", "paths": ["/health", "/stats"]})


def main() -> int:
    ap = argparse.ArgumentParser(description="vLLM fleet node agent")
    ap.add_argument("--bind", default=os.environ.get("FLEET_AGENT_BIND", "0.0.0.0"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("FLEET_AGENT_PORT", "9900")))
    ap.add_argument("--once", action="store_true",
                    help="print one snapshot as JSON and exit (for testing)")
    args = ap.parse_args()

    SAMPLER.start()
    if args.once:
        time.sleep(1.5)   # let the sampler collect a couple of points
        print(json.dumps(build_snapshot(), indent=2, default=str))
        return 0

    httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
    httpd.daemon_threads = True
    sys.stderr.write(
        f"vllm-fleet-agent {AGENT_VERSION} listening on {args.bind}:{args.port} "
        f"(auth: {'on' if os.environ.get('FLEET_AGENT_TOKEN') else 'off'})\n"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
