#!/usr/bin/env python3
"""
vLLM Fleet Dashboard — aggregation server.

Polls a node agent (agent/spark_agent.py) on each machine, derives rates and
rolling history, and serves both the JSON API and the single-page dashboard.

    uvicorn server.app:app --host 0.0.0.0 --port 8080

Config: ./config.yaml (override with FLEET_CONFIG).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, Header, HTTPException, Query

from .store import HistoryStore

SERVER_VERSION = "1.9.0"
EXPECTED_AGENT_VERSION = "1.8.0"   # the agent this server release ships with
from fastapi.responses import FileResponse, JSONResponse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONFIG_PATH = Path(os.environ.get("FLEET_CONFIG", BASE_DIR.parent / "config.yaml"))

DEFAULTS = {
    "poll_interval_s": 10,
    "request_timeout_s": 5.0,
    "history_points": 720,          # 720 × 10s = 2 hours
    "agent_port": 9900,
    "title": "vLLM Fleet",
    "history_file": "",             # optional path; survives restarts when set
    "admin_token": "",              # when set, control endpoints require it
    "verify_lan": True,             # probe advertised URLs from the dashboard host
    "database": "./fleet-history.db",  # long-term daily history; "" disables it
    "db_flush_s": 60,               # how often raw pre-aggregated rows are written
    "keep_raw_days": 0,             # 0 = discard raw rows once the day is rolled up
    # A machine whose LLM server disappears is flagged for this long, then it is
    # treated as a GPU-compute machine. No config edit needed either way.
    "llm_grace_hours": 24,
}


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


API_LABELS = {"openai": "OpenAI-compatible", "anthropic": "Anthropic Messages"}


def normalize_apis(raw) -> list[dict]:
    """{openai: 8031, anthropic: {port: 8032, label: "..."}} -> ordered list."""
    out = []
    if not isinstance(raw, dict):
        return out
    for proto, spec in raw.items():
        proto = str(proto).strip().lower()
        port = spec.get("port") if isinstance(spec, dict) else spec
        label = spec.get("label") if isinstance(spec, dict) else None
        try:
            port = int(port)
        except (TypeError, ValueError):
            continue
        out.append({"protocol": proto, "port": port,
                    "label": label or API_LABELS.get(proto, proto)})
    return out


def parse_expect(v):
    """expect_llm: true / false / auto (or absent)."""
    if v is None or (isinstance(v, str) and v.strip().lower() in ("", "auto")):
        return None
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "on", "1")
    return bool(v)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(
            f"config not found at {CONFIG_PATH}\n"
            f"Copy config.example.yaml to config.yaml and fill in your 5 machines."
        )
    raw = yaml.safe_load(CONFIG_PATH.read_text()) or {}
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k != "nodes"}}
    nodes = []
    for i, node in enumerate(raw.get("nodes") or []):
        if not node.get("host"):
            raise SystemExit(f"nodes[{i}] is missing 'host'")
        nodes.append(
            {
                "name": node.get("name") or node["host"],
                "host": node["host"],
                "agent_port": int(node.get("agent_port", cfg["agent_port"])),
                "agent_token": node.get("agent_token") or raw.get("agent_token") or "",
                "public_host": node.get("public_host") or node["host"],
                "note": node.get("note") or "",
                # One engine reachable through several protocol front-ends, e.g.
                # {openai: 8031, anthropic: 8032}. Advertised on one row, counted once.
                "apis": normalize_apis(node.get("apis")),
                # Optional label per port: {8031: "OpenAI Responses/Chat"}. Shown on
                # the endpoint row itself rather than crammed into the machine note.
                "port_labels": {
                    int(k): str(v)
                    for k, v in (node.get("port_labels") or {}).items()
                    if str(k).strip().isdigit()
                },
                # so copied tunnel commands are paste-ready
                "ssh_user": node.get("ssh_user") or raw.get("ssh_user") or "",
                # Used when a node has no agent: probe these vLLM ports directly.
                "vllm_ports": [int(p) for p in (node.get("vllm_ports") or [])],
                "agent": node.get("agent", True),
                # None (default) = decide from what is running; True = always an
                # LLM server, flag it when none is found; False = never flag.
                # expect_vllm is the older name for the same key.
                "expect_llm": parse_expect(
                    node.get("expect_llm", node.get("expect_vllm"))),
            }
        )
    if not nodes:
        raise SystemExit("config.yaml has no nodes")
    cfg["nodes"] = nodes
    return cfg


CONFIG = load_config()
ADMIN_TOKEN = os.environ.get("FLEET_ADMIN_TOKEN") or CONFIG.get("admin_token") or ""

STORE: HistoryStore | None = None
if CONFIG.get("database"):
    try:
        STORE = HistoryStore(
            CONFIG["database"],
            flush_every_s=float(CONFIG.get("db_flush_s", 60)),
            keep_raw_days=int(CONFIG.get("keep_raw_days", 0)),
        )
        STORE.counters_source = lambda: STATE["prev_counters"]
        print(f"[history] {CONFIG['database']} "
              f"(flush {CONFIG.get('db_flush_s', 60)}s, keep raw {CONFIG.get('keep_raw_days', 0)}d)")
    except Exception as exc:
        print(f"[history] disabled — could not open {CONFIG['database']}: {exc}")


def require_admin(token: str | None) -> None:
    """Viewing is open to anyone who can reach the host; changing state is not."""
    if not ADMIN_TOKEN:
        return  # no token configured — controls are open (single-user setup)
    if not token or token != ADMIN_TOKEN:
        raise HTTPException(403, "admin token required")


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

STATE: dict[str, Any] = {
    "nodes": {},        # name -> latest node snapshot (derived)
    "history": {},      # name -> deque of samples
    "fleet_history": deque(maxlen=CONFIG["history_points"]),
    "prev_counters": {},  # "node|port" -> {ts, prompt, gen, e2e_sum, e2e_count, ...}
    "llm_seen": {},     # name -> last time an LLM server (vLLM or Ollama) was present
    "generated_at": 0.0,
    "poll_ms": 0,
}
for n in CONFIG["nodes"]:
    STATE["history"][n["name"]] = deque(maxlen=CONFIG["history_points"])


def restore_counters() -> None:
    """Last flushed counter readings, so the interval across a restart is counted."""
    if STORE is None:
        return
    names = {n["name"] for n in CONFIG["nodes"]}
    saved = {k: v for k, v in STORE.load_counters().items() if k.split("|")[0] in names}
    STATE["prev_counters"].update(saved)
    if saved:
        print(f"[history] restored {len(saved)} counter readings from the last flush")


def restore_llm_seen() -> None:
    """When each machine last had an LLM server, so a restart doesn't forget
    that one has just gone missing. The history database already holds it."""
    names = {n["name"] for n in CONFIG["nodes"]}
    if STORE is not None:
        for name, ts in STORE.last_llm_seen().items():
            if name in names:
                STATE["llm_seen"][name] = max(ts, STATE["llm_seen"].get(name, 0))


def node_role(node: dict, has_llm: bool, now: float) -> tuple[str, bool]:
    """('llm' | 'compute', llm_missing). Decided from what runs on the machine."""
    if has_llm:
        return "llm", False
    expect = node["expect_llm"]
    if expect is True:
        return "llm", True
    if expect is False:
        return "compute", False
    seen = STATE["llm_seen"].get(node["name"])
    if seen and now - seen <= float(CONFIG["llm_grace_hours"]) * 3600:
        return "llm", True
    return "compute", False


def restore_history() -> None:
    path = CONFIG.get("history_file")
    if not path:
        return
    f = Path(path)
    if not f.exists():
        return
    try:
        blob = json.loads(f.read_text())
    except Exception:
        return
    for name, ts in (blob.get("llm_seen") or {}).items():
        STATE["llm_seen"][name] = max(float(ts), STATE["llm_seen"].get(name, 0))
    for name, points in (blob.get("nodes") or {}).items():
        if name in STATE["history"]:
            STATE["history"][name].extend(points[-CONFIG["history_points"]:])
    STATE["fleet_history"].extend((blob.get("fleet") or [])[-CONFIG["history_points"]:])


def persist_history() -> None:
    path = CONFIG.get("history_file")
    if not path:
        return
    try:
        Path(path).write_text(
            json.dumps(
                {
                    "nodes": {k: list(v) for k, v in STATE["history"].items()},
                    "fleet": list(STATE["fleet_history"]),
                    "llm_seen": STATE["llm_seen"],
                }
            )
        )
    except Exception:
        pass


# --------------------------------------------------------------------------
# polling
# --------------------------------------------------------------------------


async def fetch_agent(client: httpx.AsyncClient, node: dict) -> dict:
    url = f"http://{node['host']}:{node['agent_port']}/stats"
    headers = {}
    if node["agent_token"]:
        headers["Authorization"] = f"Bearer {node['agent_token']}"
    resp = await client.get(url, headers=headers, timeout=CONFIG["request_timeout_s"])
    resp.raise_for_status()
    return resp.json()


async def fetch_direct(client: httpx.AsyncClient, node: dict) -> dict:
    """Agent-free fallback: talk to the configured vLLM ports over the network."""
    entries = []
    for port in node["vllm_ports"]:
        base = f"http://{node['host']}:{port}"
        entry = {"port": port, "reachable": False, "models": [], "error": None,
                 "container": None, "metrics": None, "metrics_error": None}
        try:
            r = await client.get(f"{base}/v1/models", timeout=CONFIG["request_timeout_s"])
            r.raise_for_status()
            entry["reachable"] = True
            for item in (r.json() or {}).get("data", []) or []:
                entry["models"].append({"id": item.get("id"),
                                        "max_model_len": item.get("max_model_len")})
        except Exception as exc:
            entry["error"] = str(exc)[:200]
        if entry["reachable"]:
            try:
                m = await client.get(f"{base}/metrics", timeout=CONFIG["request_timeout_s"])
                m.raise_for_status()
                import sys

                sys.path.insert(0, str(BASE_DIR.parent / "agent"))
                from spark_agent import parse_prometheus  # type: ignore

                entry["metrics"] = parse_prometheus(m.text)
            except Exception as exc:
                entry["metrics_error"] = str(exc)[:200]
        entries.append(entry)
    return {
        "hostname": node["name"],
        "gpus": [],
        "gpu_error": "no agent on this node — GPU stats unavailable",
        "containers": [],
        "docker_error": "no agent on this node",
        "vllm": entries,
        "agent_version": None,
        "collected_at": time.time(),
        "no_agent": True,
    }


COUNTER_KEYS = (
    "vllm:generation_tokens_total",
    "vllm:prompt_tokens_total",
    "vllm:e2e_request_latency_seconds_sum",
    "vllm:e2e_request_latency_seconds_count",
    "vllm:time_to_first_token_seconds_sum",
    "vllm:time_to_first_token_seconds_count",
)


def counter_delta(cur, prev):
    """Increase of a monotonic counter since the last reading, Prometheus-style.

    A counter that went *down* means the process restarted and began again from
    zero, so everything it holds now is new work. Discarding the interval —
    which is what a plain `cur >= prev` guard does — throws those tokens away.
    """
    if cur is None or prev is None:
        return None
    return cur - prev if cur >= prev else cur


def derive_endpoint(node: dict, entry: dict, now: float) -> dict:
    """Turn one vLLM endpoint's raw metrics into display-ready numbers."""
    metrics = entry.get("metrics") or {}
    base_key = f"{node['name']}|{entry['port']}"

    # One counter stream per data-parallel worker when the agent reports them,
    # otherwise one stream for the endpoint. Each is differenced on its own, so
    # one worker restarting cannot erase or cancel out the others' work.
    streams = []
    if entry.get("workers"):
        for w in entry["workers"]:
            streams.append((f"{base_key}|w{w['rank']}", w.get("counters") or {}))
    elif metrics:
        streams.append((base_key, {k: metrics.get(k) for k in COUNTER_KEYS}))

    # A stream with no previous reading is normally a baseline: its counter holds
    # the process's whole lifetime, which must not land on today. The exception
    # is a process that started within the last few polls — then every token in
    # its counter is new work, and skipping it would miss its first interval.
    fresh_window = max(30.0, 3.0 * float(CONFIG["poll_interval_s"]))
    up = entry.get("uptime_s")
    started_recently = up is not None and up <= fresh_window

    deltas: dict[str, float | None] = {k: None for k in COUNTER_KEYS}
    dts = []
    for skey, counters in streams:
        prev = STATE["prev_counters"].get(skey)
        if prev is None and started_recently and any(v is not None for v in counters.values()):
            prev = {"ts": now - (up or 0.0), **{k: 0.0 for k in COUNTER_KEYS}}
        if prev and now > prev.get("ts", now):
            dts.append(now - prev["ts"])
            for k in COUNTER_KEYS:
                d = counter_delta(counters.get(k), prev.get(k))
                if d is not None:
                    deltas[k] = (deltas[k] or 0.0) + d
        if any(v is not None for v in counters.values()):
            # an unreachable worker keeps its last reading, so the gap it was
            # away for is counted when it comes back
            STATE["prev_counters"][skey] = {"ts": now, **counters}
    dt = max(dts) if dts else None

    gen_delta = deltas["vllm:generation_tokens_total"]
    prompt_delta = deltas["vllm:prompt_tokens_total"]
    gen_tps = round(gen_delta / dt, 1) if gen_delta is not None and dt else None
    prompt_tps = round(prompt_delta / dt, 1) if prompt_delta is not None and dt else None
    avg_latency_s = ttft_s = None
    n_e2e = deltas["vllm:e2e_request_latency_seconds_count"]
    if n_e2e:
        avg_latency_s = round((deltas["vllm:e2e_request_latency_seconds_sum"] or 0) / n_e2e, 2)
    n_ttft = deltas["vllm:time_to_first_token_seconds_count"]
    if n_ttft:
        ttft_s = round((deltas["vllm:time_to_first_token_seconds_sum"] or 0) / n_ttft, 3)

    cache = metrics.get("vllm:gpu_cache_usage_perc")
    if cache is None:
        cache = metrics.get("vllm:kv_cache_usage_perc")

    models = [m.get("id") for m in (entry.get("models") or []) if m.get("id")]
    engine = entry.get("engine") or "vllm"
    port = entry["port"]

    # How you actually reach this server depends on what it is bound to, not on
    # which engine it is. A loopback-only server (Ollama under an IT policy that
    # forbids 0.0.0.0, for instance) is reached through a tunnel, so that — not a
    # LAN URL that would never work — is what the dashboard hands you.
    scope = entry.get("bind_scope") or "unknown"
    on_network = scope in ("all", "specific")
    host = node["public_host"]
    lan_url = f"http://{host}:{port}/v1" if on_network else None
    local_url = f"http://localhost:{port}/v1"
    base_url = lan_url or local_url
    ssh_target = f"{node['ssh_user']}@{host}" if node.get("ssh_user") else host
    tunnel_cmd = f"ssh -N -L {port}:localhost:{port} {ssh_target}"
    return {
        "port": entry["port"],
        "engine": engine,
        "gateway_apis": normalize_apis(entry.get("apis")),
        "engine_version": entry.get("engine_version"),
        "label": (node.get("port_labels") or {}).get(port),
        "bind_scope": scope,
        "listen_addrs": entry.get("listen_addrs") or [],
        "on_network": on_network,
        "lan_url": lan_url,
        "local_url": local_url,
        "tunnel_cmd": tunnel_cmd,
        "sync_hint": f"NVIDIA Sync → Custom App → localhost:{port}",
        "lan_verified": None,
        # Ollama only: what is resident in VRAM vs pulled and ready on disk
        "loaded": entry.get("loaded") or [],
        "available": entry.get("available") or [],
        "loaded_count": entry.get("loaded_count"),
        "available_count": entry.get("available_count"),
        "vram_mib": entry.get("vram_mib"),
        "next_unload_s": entry.get("next_unload_s"),
        "reachable": bool(entry.get("reachable")),
        "error": entry.get("error"),
        "models": models,
        "model_detail": entry.get("models") or [],
        "base_url": base_url,
        "curl": (
            f"curl {base_url}/chat/completions -H 'Content-Type: application/json' "
            f"-d '{{\"model\":\"{models[0] if models else 'MODEL'}\","
            f"\"messages\":[{{\"role\":\"user\",\"content\":\"hi\"}}]}}'"
        ),
        "container": entry.get("container"),
        "container_id": entry.get("container_id"),
        "image": entry.get("image"),
        "health": entry.get("health"),
        "uptime_s": entry.get("uptime_s"),
        "restarts": entry.get("restarts"),
        "max_model_len": entry.get("max_model_len"),
        "tensor_parallel_size": entry.get("tensor_parallel_size"),
        "gpu_memory_utilization": entry.get("gpu_memory_utilization"),
        "requests_running": metrics.get("vllm:num_requests_running"),
        "requests_waiting": metrics.get("vllm:num_requests_waiting"),
        "kv_cache_pct": round(cache * 100, 1) if cache is not None else None,
        "preemptions": metrics.get("vllm:num_preemptions_total"),
        "gen_tps": gen_tps,
        "prompt_tps": prompt_tps,
        # exact counter increases this poll — what the history store sums, so
        # daily totals never depend on how regular the polling was
        "gen_delta": gen_delta,
        "prompt_delta": prompt_delta,
        "auth_required": bool(entry.get("auth_required")),
        "avg_latency_s": avg_latency_s,
        "ttft_s": ttft_s,
        "metrics_error": entry.get("metrics_error"),
        "has_metrics": bool(metrics),
    }


def _shq(text: str) -> str:
    """Single-quote for a POSIX shell."""
    return "'" + text.replace("'", "'\\''") + "'"


def build_access(node: dict, ep: dict, api: dict) -> dict:
    """Copy-ready URL and a sample request that is correct for this protocol."""
    host, port = node["public_host"], api["port"]
    model = ep["models"][0] if ep.get("models") else "MODEL"
    proto = api["protocol"]
    if proto == "anthropic":
        base = f"http://{host}:{port}"
        body = json.dumps({"model": model, "max_tokens": 256,
                           "messages": [{"role": "user", "content": "hi"}]})
        curl = (f"curl {base}/v1/messages -H 'content-type: application/json' "
                f"-H 'anthropic-version: 2023-06-01' -d {_shq(body)}")
    else:  # openai and anything OpenAI-shaped
        base = f"http://{host}:{port}/v1"
        body = json.dumps({"model": model,
                           "messages": [{"role": "user", "content": "hi"}]})
        curl = (f"curl {base}/chat/completions -H 'Content-Type: application/json' "
                f"-d {_shq(body)}")
    target = f"{node['ssh_user']}@{host}" if node.get("ssh_user") else host
    return {"protocol": proto, "label": api["label"], "port": port, "base_url": base,
            "curl": curl, "tunnel_cmd": f"ssh -N -L {port}:localhost:{port} {target}",
            "local_url": base.replace(f"http://{host}:", "http://localhost:")}


def attach_apis(node: dict, endpoints: list[dict]) -> list[dict]:
    """Fold protocol front-ends for one engine into a single row.

    Several ports onto the same engine must be one endpoint, or the same model
    and the same tokens appear twice.
    """
    # An agent can report several independent gateway pairs on the same node.
    # Keep one set of metrics per engine and use the legacy node mapping only
    # for engines without explicit protocol ports.
    for ep in endpoints:
        gateway = ep.pop("gateway_apis", [])
        if gateway:
            ep["access_apis"] = [build_access(node, ep, a) for a in gateway]
    apis = node.get("apis") or []
    if not apis:
        return endpoints
    ports = {a["port"] for a in apis}
    primary = next((e for e in endpoints if e["port"] in ports), None)
    if primary is None:
        vllm = [e for e in endpoints if e["engine"] == "vllm"]
        primary = vllm[0] if len(vllm) == 1 else None
    if primary is None or primary.get("access_apis"):
        return endpoints
    primary["access_apis"] = [build_access(node, primary, a) for a in apis]
    return [e for e in endpoints if e is primary or e["port"] not in ports]


def fmt_hours(s: float) -> str:
    h = s / 3600
    if h < 1:
        return f"{max(1, round(s / 60))} min"
    if h < 48:
        return f"{round(h)} h"
    return f"{round(h / 24)} days"


def derive_node(node: dict, snapshot: dict | None, error: str | None, now: float) -> dict:
    if snapshot is None:
        role, _ = node_role(node, False, now)
        return {
            "name": node["name"],
            "host": node["host"],
            "public_host": node["public_host"],
            "note": node["note"],
            "role": role,
            "llm_last_seen": STATE["llm_seen"].get(node["name"]),
            "status": "offline",
            "status_reason": error or "agent unreachable",
            "endpoints": [],
            "gpus": [],
            "last_seen": STATE["nodes"].get(node["name"], {}).get("last_seen"),
        }

    endpoints = attach_apis(node, [
        derive_endpoint(node, e, now)
        for e in (snapshot.get("servers") or snapshot.get("vllm") or [])
    ])
    web_uis = []
    for w in (snapshot.get("web_uis") or []):
        port = w.get("port")
        if not port:
            continue
        scope = w.get("bind_scope") or "unknown"
        on_net = scope in ("all", "specific")
        host = node["public_host"]
        ssh_target = f"{node['ssh_user']}@{host}" if node.get("ssh_user") else host
        # Open WebUI is commonly run with --network host behind an SSH tunnel
        # (see NVIDIA's DGX Spark guide), so offer the tunnel when it is not
        # actually on the network — 3000 locally is the convention there.
        web_uis.append(
            {
                "name": w.get("name"),
                "port": port,
                "bind_scope": scope,
                "listen_addrs": w.get("listen_addrs") or [],
                "on_network": on_net,
                "url": f"http://{host}:{port}" if on_net else None,
                "local_url": "http://localhost:3000",
                "tunnel_cmd": f"ssh -N -L 3000:localhost:{port} {ssh_target}",
                "uptime_s": w.get("uptime_s"),
                "restarts": w.get("restarts"),
                "lan_verified": None,
            }
        )
    gpus = snapshot.get("gpus") or []

    mem_total = sum(g.get("memory_total_mib") or 0 for g in gpus)
    mem_used = sum(g.get("memory_used_mib") or 0 for g in gpus)
    utils = [g.get("util_gpu_pct") for g in gpus if g.get("util_gpu_pct") is not None]

    no_agent = bool(snapshot.get("no_agent"))
    problems = []
    if snapshot.get("gpu_error") and not no_agent:
        problems.append(snapshot["gpu_error"])
    if snapshot.get("docker_error") and not no_agent:
        problems.append(snapshot["docker_error"])
    down = [e for e in endpoints if not e["reachable"]]
    if down:
        problems.append(
            "vLLM not answering on port " + ", ".join(str(e["port"]) for e in down)
        )
    if endpoints:
        STATE["llm_seen"][node["name"]] = now
    role, llm_missing = node_role(node, bool(endpoints), now)
    if llm_missing:
        seen = STATE["llm_seen"].get(node["name"])
        msg = "no LLM server (vLLM or Ollama) found on this node"
        if seen and node["expect_llm"] is None:
            msg += (f" — last seen {fmt_hours(now - seen)} ago; listed as GPU compute "
                    f"after {fmt_hours(float(CONFIG['llm_grace_hours']) * 3600)} without one")
        problems.append(msg)

    status = "online"
    if llm_missing or down or (
        snapshot.get("gpu_error") and not no_agent
    ):
        status = "degraded"
    if endpoints and all(not e["reachable"] for e in endpoints):
        status = "degraded"

    return {
        "name": node["name"],
        "host": node["host"],
        "public_host": node["public_host"],
        "note": node["note"],
        "role": role,
        "llm_last_seen": STATE["llm_seen"].get(node["name"]),
        "status": status,
        "status_reason": "; ".join(problems) if problems else "",
        "hostname": snapshot.get("hostname"),
        "board_model": snapshot.get("board_model"),
        "arch": snapshot.get("arch"),
        "kernel": snapshot.get("kernel"),
        "agent_version": snapshot.get("agent_version"),
        "no_agent": snapshot.get("no_agent", False),
        "uptime_s": snapshot.get("uptime_s"),
        "load_avg": snapshot.get("load_avg"),
        "cpu_count": snapshot.get("cpu_count"),
        "disk_root": snapshot.get("disk_root"),
        "host_memory": snapshot.get("host_memory"),
        "unified_memory": snapshot.get("unified_memory", False),
        "gpus": gpus,
        "gpu_mem_total_mib": mem_total or None,
        "gpu_mem_used_mib": mem_used or None,
        "gpu_mem_used_pct": round(mem_used / mem_total * 100, 1) if mem_total else None,
        "gpu_util_pct": round(sum(utils) / len(utils), 1) if utils else None,
        "containers": snapshot.get("containers") or [],
        "endpoints": endpoints,
        "web_uis": web_uis,
        "gen_tps": round(
            sum(e["gen_tps"] or 0 for e in endpoints if e["engine"] == "vllm"), 1
        ) if endpoints else 0.0,
        "engines": sorted({e["engine"] for e in endpoints}),
        "requests_running": sum(e["requests_running"] or 0 for e in endpoints),
        "requests_waiting": sum(e["requests_waiting"] or 0 for e in endpoints),
        "collected_at": snapshot.get("collected_at"),
        "last_seen": now,
    }


async def verify_lan(client: httpx.AsyncClient, nodes: list[dict]) -> None:
    """Bind scope says what the process intends; this says what actually works
    from where the dashboard sits, so a firewall shows up too."""

    async def probe(host: str, e: dict) -> None:
        path = "/api/version" if e["engine"] == "ollama" else "/v1/models"
        try:
            r = await client.get(f"http://{host}:{e['port']}{path}", timeout=2.5)
            e["lan_verified"] = r.status_code < 500
        except Exception:
            e["lan_verified"] = False

    async def probe_ui(host: str, w: dict) -> None:
        try:
            r = await client.get(f"http://{host}:{w['port']}/", timeout=2.5)
            w["lan_verified"] = r.status_code < 500
        except Exception:
            w["lan_verified"] = False

    tasks = []
    for n in nodes:
        for e in n["endpoints"]:
            if not e["reachable"]:
                continue
            if not e["on_network"]:
                e["lan_verified"] = False   # loopback: known, no probe needed
                continue
            tasks.append(probe(n["public_host"], e))
        for w in n.get("web_uis") or []:
            if not w["on_network"]:
                w["lan_verified"] = False
                continue
            tasks.append(probe_ui(n["public_host"], w))
    if tasks:
        await asyncio.gather(*tasks)


async def poll_once() -> None:
    now = time.time()
    t0 = time.perf_counter()
    async with httpx.AsyncClient(follow_redirects=False) as client:

        async def one(node: dict):
            try:
                if node["agent"]:
                    return node, await fetch_agent(client, node), None
                return node, await fetch_direct(client, node), None
            except Exception as exc:
                if node["vllm_ports"]:
                    try:  # agent down, but we still know the ports — degrade gracefully
                        snap = await fetch_direct(client, node)
                        snap["gpu_error"] = f"agent unreachable ({type(exc).__name__})"
                        return node, snap, None
                    except Exception:
                        pass
                return node, None, f"{type(exc).__name__}: {exc}"[:200]

        results = await asyncio.gather(*(one(n) for n in CONFIG["nodes"]))

        derived_nodes = [derive_node(node, snap, err, now) for node, snap, err in results]
        if CONFIG["verify_lan"]:
            try:
                await verify_lan(client, derived_nodes)
            except Exception as exc:
                print(f"[poll] lan verification skipped: {exc}")

    fleet_tps = 0.0
    for node, derived in zip(CONFIG["nodes"], derived_nodes):
        STATE["nodes"][node["name"]] = derived
        fleet_tps += derived.get("gen_tps") or 0.0
        STATE["history"][node["name"]].append(
            {
                "t": int(now),
                "u": derived.get("gpu_util_pct"),
                "m": derived.get("gpu_mem_used_pct"),
                "g": derived.get("gen_tps"),
                "r": derived.get("requests_running"),
                "ok": derived["status"] != "offline",
            }
        )

    online = [n for n in STATE["nodes"].values() if n["status"] != "offline"]
    utils = [n["gpu_util_pct"] for n in online if n.get("gpu_util_pct") is not None]

    def role_util(role: str):
        u = [n["gpu_util_pct"] for n in online
             if n.get("role") == role and n.get("gpu_util_pct") is not None]
        return round(sum(u) / len(u), 1) if u else None

    STATE["fleet_history"].append(
        {
            "t": int(now),
            "u": round(sum(utils) / len(utils), 1) if utils else None,
            "ul": role_util("llm"),
            "uc": role_util("compute"),
            "g": round(fleet_tps, 1),
            "n": len(online),
        }
    )
    STATE["generated_at"] = now
    STATE["poll_ms"] = int((time.perf_counter() - t0) * 1000)

    if STORE is not None:
        try:
            STORE.record(derived_nodes, now, float(CONFIG["poll_interval_s"]))
        except Exception as exc:
            print(f"[history] record failed: {exc}")


def fleet_summary(role: str | None = None) -> dict:
    nodes = [n for n in STATE["nodes"].values() if role is None or n.get("role") == role]
    online = [n for n in nodes if n["status"] != "offline"]
    gpus = [g for n in online for g in n.get("gpus") or []]
    endpoints = [e for n in online for e in n["endpoints"]]
    live_endpoints = [e for e in endpoints if e["reachable"]]
    models = sorted({m for e in live_endpoints for m in e["models"]})
    available = sorted({
        m.get("id") for e in live_endpoints for m in (e.get("available") or []) if m.get("id")
    })
    ollama_eps = [e for e in live_endpoints if e["engine"] == "ollama"]
    mem_total = sum(g.get("memory_total_mib") or 0 for g in gpus)
    mem_used = sum(g.get("memory_used_mib") or 0 for g in gpus)
    utils = [g.get("util_gpu_pct") for g in gpus if g.get("util_gpu_pct") is not None]
    return {
        "nodes_total": len(nodes),
        "nodes_online": len(online),
        "nodes_degraded": len([n for n in nodes if n["status"] == "degraded"]),
        "nodes_offline": len([n for n in nodes if n["status"] == "offline"]),
        "gpus": len(gpus),
        "endpoints_total": len(endpoints),
        "endpoints_live": len(live_endpoints),
        "endpoints_networked": len([e for e in live_endpoints if e["on_network"]]),
        "endpoints_local_only": len([e for e in live_endpoints if not e["on_network"]]),
        "endpoints_unverified": len(
            [e for e in live_endpoints if e["on_network"] and e["lan_verified"] is False]
        ),
        "models_loaded": len(models),
        "model_list": models,
        "models_available": len(available),
        "available_list": available,
        "ollama_endpoints": len(ollama_eps),
        "ollama_vram_mib": round(sum(e.get("vram_mib") or 0 for e in ollama_eps), 1) or None,
        "web_uis": [w for n in online for w in (n.get("web_uis") or [])],
        "gpu_mem_total_mib": mem_total or None,
        "gpu_mem_used_mib": mem_used or None,
        "gpu_mem_used_pct": round(mem_used / mem_total * 100, 1) if mem_total else None,
        "gpu_util_pct": round(sum(utils) / len(utils), 1) if utils else None,
        "gen_tps": round(sum(n.get("gen_tps") or 0 for n in online), 1),
        "requests_running": sum(n.get("requests_running") or 0 for n in online),
        "requests_waiting": sum(n.get("requests_waiting") or 0 for n in online),
    }


# --------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------

app = FastAPI(title="vLLM Fleet Dashboard", docs_url="/api/docs", redoc_url=None)
_task: asyncio.Task | None = None


async def poll_loop() -> None:
    counter = 0
    while True:
        try:
            await poll_once()
        except Exception as exc:  # never let the loop die
            print(f"[poll] error: {exc}")
        counter += 1
        if counter % 6 == 0:
            persist_history()
        if STORE is not None:
            try:
                rolled = STORE.maybe_rollup()
                if rolled:
                    print(f"[history] rolled up {', '.join(rolled)}")
            except Exception as exc:
                print(f"[history] rollup failed: {exc}")
        await asyncio.sleep(CONFIG["poll_interval_s"])


@app.on_event("startup")
async def startup() -> None:
    global _task
    restore_history()
    restore_counters()
    restore_llm_seen()
    _task = asyncio.create_task(poll_loop())


@app.on_event("shutdown")
async def shutdown() -> None:
    if _task:
        _task.cancel()
    persist_history()
    if STORE is not None:
        STORE.close()


@app.get("/api/fleet")
async def api_fleet(history: bool = True):
    order = [n["name"] for n in CONFIG["nodes"]]
    payload = {
        "title": CONFIG["title"],
        "server_version": SERVER_VERSION,
        "expected_agent_version": EXPECTED_AGENT_VERSION,
        "generated_at": STATE["generated_at"],
        "poll_interval_s": CONFIG["poll_interval_s"],
        "poll_ms": STATE["poll_ms"],
        "fleet": fleet_summary(),
        # The same summary for each half of the view switch.
        "fleet_by_role": {"llm": fleet_summary("llm"), "compute": fleet_summary("compute")},
        "nodes": [STATE["nodes"][n] for n in order if n in STATE["nodes"]],
    }
    if history:
        payload["history"] = {k: list(v) for k, v in STATE["history"].items()}
        payload["fleet_history"] = list(STATE["fleet_history"])
    return JSONResponse(payload)


@app.get("/api/node/{name}")
async def api_node(name: str):
    if name not in STATE["nodes"]:
        raise HTTPException(404, f"no node named {name!r}")
    return JSONResponse(
        {"node": STATE["nodes"][name], "history": list(STATE["history"].get(name, []))}
    )


@app.post("/api/refresh")
async def api_refresh(x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    await poll_once()
    return {"ok": True, "generated_at": STATE["generated_at"]}


@app.get("/api/whoami")
async def api_whoami(x_admin_token: str | None = Header(default=None)):
    """Lets the page decide whether to show admin controls. Never leaks the token."""
    return {
        "admin_required": bool(ADMIN_TOKEN),
        "admin": (not ADMIN_TOKEN) or x_admin_token == ADMIN_TOKEN,
    }


@app.get("/api/daily")
async def api_daily(days: int = Query(30, ge=1, le=3650), include_today: bool = True):
    """Daily summaries, newest day last. Today is computed live from raw rows."""
    if STORE is None:
        raise HTTPException(404, "history database is disabled (set 'database' in config.yaml)")
    payload = STORE.daily(days)
    payload["today"] = STORE.today_partial() if include_today else None
    payload["stats"] = STORE.stats()
    payload["node_order"] = [n["name"] for n in CONFIG["nodes"]]
    return JSONResponse(payload)


@app.get("/api/history/stats")
async def api_history_stats():
    if STORE is None:
        return {"enabled": False}
    return {"enabled": True, **STORE.stats()}


@app.post("/api/history/rollup")
async def api_history_rollup(x_admin_token: str | None = Header(default=None)):
    """Force a rollup now (normally happens at the first poll after midnight)."""
    require_admin(x_admin_token)
    if STORE is None:
        raise HTTPException(404, "history database is disabled")
    STORE.flush()
    return {"ok": True, "rolled_up": STORE.maybe_rollup(), "stats": STORE.stats()}


@app.get("/healthz")
async def healthz():
    stale = time.time() - STATE["generated_at"] if STATE["generated_at"] else None
    return {"ok": True, "last_poll_age_s": round(stale, 1) if stale else None}


NO_STORE = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}


@app.get("/history.js")
async def historyjs():
    return FileResponse(
        STATIC_DIR / "history.js", media_type="application/javascript", headers=NO_STORE
    )


@app.get("/app.js")
async def appjs():
    return FileResponse(
        STATIC_DIR / "app.js", media_type="application/javascript", headers=NO_STORE
    )


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html", headers=NO_STORE)
