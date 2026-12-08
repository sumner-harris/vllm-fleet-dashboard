#!/usr/bin/env python3
"""
Local history store for the vLLM Fleet Dashboard.

Two tiers:
  * raw rows — pre-aggregated over a short window (default 60s), covering the
    current day only
  * daily rows — one per machine and per endpoint per day, kept forever

At the first poll after local midnight, every complete day still sitting in the
raw tables is collapsed into daily rows and the raw rows are deleted. The file
grows by a few kilobytes a day.

Burst fidelity comes from the agent: it samples the GPU continuously and reports
mean/peak/busy for a rolling window, so peaks survive both tiers rather than
depending on a poll happening to land on one.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS node_samples (
    ts INTEGER NOT NULL, node TEXT NOT NULL, span_s REAL NOT NULL,
    util_mean REAL, util_peak REAL, busy_pct REAL,
    mem_pct REAL, mem_used_mib REAL, mem_total_mib REAL,
    online INTEGER, endpoints_up INTEGER, endpoints_total INTEGER
);
CREATE INDEX IF NOT EXISTS ix_node_samples_ts ON node_samples(ts);

CREATE TABLE IF NOT EXISTS endpoint_samples (
    ts INTEGER NOT NULL, node TEXT NOT NULL, port INTEGER NOT NULL, span_s REAL NOT NULL,
    engine TEXT, up INTEGER, gen_tokens REAL, prompt_tokens REAL,
    kv_mean REAL, kv_peak REAL, req_peak REAL, restarts INTEGER
);
CREATE INDEX IF NOT EXISTS ix_endpoint_samples_ts ON endpoint_samples(ts);

CREATE TABLE IF NOT EXISTS model_samples (
    ts INTEGER NOT NULL, node TEXT NOT NULL, port INTEGER NOT NULL, span_s REAL NOT NULL,
    engine TEXT, model TEXT NOT NULL, polls INTEGER, resident INTEGER, vram_mib REAL
);
CREATE INDEX IF NOT EXISTS ix_model_samples_ts ON model_samples(ts);

CREATE TABLE IF NOT EXISTS daily_node (
    day TEXT NOT NULL, node TEXT NOT NULL,
    util_mean REAL, util_peak REAL, busy_pct REAL,
    mem_mean_pct REAL, mem_peak_pct REAL, mem_peak_mib REAL, mem_total_mib REAL,
    uptime_pct REAL, outages INTEGER, covered_s REAL, samples INTEGER,
    PRIMARY KEY (day, node)
);

CREATE TABLE IF NOT EXISTS daily_endpoint (
    day TEXT NOT NULL, node TEXT NOT NULL, port INTEGER NOT NULL,
    engine TEXT, up_pct REAL, gen_tokens REAL, prompt_tokens REAL,
    kv_mean REAL, kv_peak REAL, req_peak REAL, restarts INTEGER, covered_s REAL,
    PRIMARY KEY (day, node, port)
);

CREATE TABLE IF NOT EXISTS daily_model (
    day TEXT NOT NULL, node TEXT NOT NULL, port INTEGER NOT NULL, model TEXT NOT NULL,
    engine TEXT, served_s REAL, resident_s REAL, vram_peak_mib REAL,
    PRIMARY KEY (day, node, port, model)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _mean(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def _peak(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(max(vals), 2) if vals else None


class HistoryStore:
    """Accumulates polls in memory, flushes pre-aggregated rows, rolls up nightly."""

    def __init__(self, path: str, flush_every_s: float = 60.0, keep_raw_days: int = 0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.flush_every_s = flush_every_s
        self.keep_raw_days = keep_raw_days
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.commit()
        self._acc: dict = {"nodes": {}, "endpoints": {}, "models": {}}
        self._acc_start = time.time()
        self._acc_polls = 0
        self._interval = 10.0
        self.last_flush = 0.0
        self.last_rollup_day = self._meta_get("last_rollup_day", "")
        self.error = ""
        # Set by the server: returns the latest counter readings. Saved with
        # every flush, in the same transaction, so that after any restart —
        # clean or a crash — the first delta starts exactly where the stored
        # totals stop. Nothing counted twice, nothing skipped.
        self.counters_source = None

    # ---------------- meta ----------------

    def _meta_get(self, key: str, default: str = "") -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _meta_set(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ---------------- ingest ----------------

    def record(self, nodes: list[dict], now: float, interval_s: float) -> None:
        """Fold one poll into the in-memory accumulator."""
        acc = self._acc
        self._acc_polls += 1
        # Time covered is counted from polls, not from the wall clock: a clock
        # step or a stalled loop must not inflate or shrink a day's coverage.
        self._interval = interval_s
        for n in nodes:
            name = n["name"]
            slot = acc["nodes"].setdefault(
                name, {"util": [], "peak": [], "busy": [], "mem_pct": [], "mem_mib": [],
                       "mem_total": [], "online": 0, "polls": 0, "eps_up": [], "eps": []}
            )
            slot["polls"] += 1
            online = n["status"] != "offline"
            slot["online"] += 1 if online else 0
            gpus = n.get("gpus") or []
            # peak across GPUs, from the agent's continuous sampler when present
            peaks = [g.get("util_peak_pct") for g in gpus if g.get("util_peak_pct") is not None]
            busys = [g.get("busy_pct") for g in gpus if g.get("busy_pct") is not None]
            if n.get("gpu_util_pct") is not None:
                slot["util"].append(n["gpu_util_pct"])
            slot["peak"].append(max(peaks) if peaks else n.get("gpu_util_pct"))
            if busys:
                slot["busy"].append(max(busys))
            if n.get("gpu_mem_used_pct") is not None:
                slot["mem_pct"].append(n["gpu_mem_used_pct"])
            if n.get("gpu_mem_used_mib"):
                slot["mem_mib"].append(n["gpu_mem_used_mib"])
            if n.get("gpu_mem_total_mib"):
                slot["mem_total"].append(n["gpu_mem_total_mib"])
            eps = n.get("endpoints") or []
            slot["eps"].append(len(eps))
            slot["eps_up"].append(len([e for e in eps if e["reachable"]]))

            for e in eps:
                key = (name, e["port"])
                es = acc["endpoints"].setdefault(
                    key, {"engine": e.get("engine"), "up": 0, "polls": 0, "gen": 0.0,
                          "prompt": 0.0, "kv": [], "req": [], "restarts": 0}
                )
                es["polls"] += 1
                es["up"] += 1 if e["reachable"] else 0
                # The exact counter increase for this poll. (Rate x configured
                # interval undercounts whenever a poll runs long, which a fleet
                # with 5s timeouts will do.)
                if e.get("gen_delta"):
                    es["gen"] += e["gen_delta"]
                if e.get("prompt_delta"):
                    es["prompt"] += e["prompt_delta"]
                if e.get("kv_cache_pct") is not None:
                    es["kv"].append(e["kv_cache_pct"])
                if e.get("requests_running") is not None:
                    es["req"].append(e["requests_running"])
                if e.get("restarts"):
                    es["restarts"] = max(es["restarts"], e["restarts"])

                resident = {m.get("id"): m for m in (e.get("loaded") or []) if m.get("id")}
                offered = set(e.get("models") or []) | {
                    m.get("id") for m in (e.get("available") or []) if m.get("id")
                }
                for model in offered:
                    mk = (name, e["port"], model)
                    ms = acc["models"].setdefault(
                        mk, {"engine": e.get("engine"), "served": 0, "resident": 0, "vram": []}
                    )
                    ms["served"] += 1
                    if model in resident:
                        ms["resident"] += 1
                        v = resident[model].get("vram_mib")
                        if v:
                            ms["vram"].append(v)

        if now - self._acc_start >= self.flush_every_s:
            self.flush(now)

    def flush(self, now: float | None = None) -> None:
        """Write the accumulator out as one row per node / endpoint / model."""
        now = now or time.time()
        acc = self._acc
        interval = self._interval
        if not acc["nodes"]:
            self._acc_start = now
            return
        ts = int(now)
        try:
            with self._lock:
                for name, s in acc["nodes"].items():
                    self._db.execute(
                        "INSERT INTO node_samples(ts,node,span_s,util_mean,util_peak,busy_pct,"
                        "mem_pct,mem_used_mib,mem_total_mib,online,endpoints_up,endpoints_total)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ts, name, s["polls"] * interval,
                         _mean(s["util"]), _peak(s["peak"]), _mean(s["busy"]),
                         _mean(s["mem_pct"]), _peak(s["mem_mib"]), _peak(s["mem_total"]),
                         1 if s["online"] * 2 >= s["polls"] else 0,
                         int(round(_mean(s["eps_up"]) or 0)), int(round(_mean(s["eps"]) or 0))),
                    )
                for (name, port), e in acc["endpoints"].items():
                    self._db.execute(
                        "INSERT INTO endpoint_samples(ts,node,port,span_s,engine,up,gen_tokens,"
                        "prompt_tokens,kv_mean,kv_peak,req_peak,restarts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ts, name, port, e["polls"] * interval, e["engine"],
                         1 if e["up"] * 2 >= e["polls"] else 0,
                         e["gen"], e["prompt"], _mean(e["kv"]), _peak(e["kv"]),
                         _peak(e["req"]), e["restarts"]),
                    )
                for (name, port, model), m in acc["models"].items():
                    self._db.execute(
                        "INSERT INTO model_samples(ts,node,port,span_s,engine,model,polls,"
                        "resident,vram_mib) VALUES(?,?,?,?,?,?,?,?,?)",
                        (ts, name, port, m["served"] * interval, m["engine"], model,
                         m["served"], m["resident"], _peak(m["vram"])),
                    )
                if self.counters_source is not None:
                    self._meta_set("prev_counters", json.dumps(self.counters_source()))
                self._db.commit()
            self.error = ""
        except Exception as exc:
            self.error = f"history write failed: {exc}"[:200]
        self._acc = {"nodes": {}, "endpoints": {}, "models": {}}
        self._acc_start = now
        self._acc_polls = 0
        self.last_flush = now

    # ---------------- rollup ----------------

    def maybe_rollup(self, now: float | None = None) -> list[str]:
        """Collapse every complete day still in the raw tables. Returns days done."""
        now = now or time.time()
        today = day_of(now)
        if self.last_rollup_day == today:
            return []
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT ts FROM node_samples").fetchall()
        days = sorted({day_of(r["ts"]) for r in rows} - {today})
        done = []
        for day in days:
            try:
                self._rollup_day(day)
                done.append(day)
            except Exception as exc:
                self.error = f"rollup of {day} failed: {exc}"[:200]
        with self._lock:
            self.last_rollup_day = today
            self._meta_set("last_rollup_day", today)
            self._db.commit()
        return done

    def _rollup_day(self, day: str) -> None:
        start = datetime.strptime(day, "%Y-%m-%d")
        t0 = int(start.timestamp())
        t1 = int((start + timedelta(days=1)).timestamp())
        with self._lock:
            db = self._db
            rows = db.execute(
                "SELECT * FROM node_samples WHERE ts>=? AND ts<? ORDER BY node, ts", (t0, t1)
            ).fetchall()
            by_node: dict[str, list[sqlite3.Row]] = {}
            for r in rows:
                by_node.setdefault(r["node"], []).append(r)

            for node, rs in by_node.items():
                covered = sum(r["span_s"] for r in rs)
                up = sum(r["span_s"] for r in rs if r["online"])
                outages, prev = 0, 1
                for r in rs:
                    if prev and not r["online"]:
                        outages += 1
                    prev = r["online"]
                db.execute(
                    "INSERT OR REPLACE INTO daily_node(day,node,util_mean,util_peak,busy_pct,"
                    "mem_mean_pct,mem_peak_pct,mem_peak_mib,mem_total_mib,uptime_pct,outages,"
                    "covered_s,samples) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, node,
                     _mean([r["util_mean"] for r in rs]), _peak([r["util_peak"] for r in rs]),
                     _mean([r["busy_pct"] for r in rs]), _mean([r["mem_pct"] for r in rs]),
                     _peak([r["mem_pct"] for r in rs]), _peak([r["mem_used_mib"] for r in rs]),
                     _peak([r["mem_total_mib"] for r in rs]),
                     round(up / covered * 100, 2) if covered else None,
                     outages, round(covered, 1), len(rs)),
                )

            eps = db.execute(
                "SELECT * FROM endpoint_samples WHERE ts>=? AND ts<?", (t0, t1)
            ).fetchall()
            by_ep: dict[tuple, list[sqlite3.Row]] = {}
            for r in eps:
                by_ep.setdefault((r["node"], r["port"]), []).append(r)
            for (node, port), rs in by_ep.items():
                covered = sum(r["span_s"] for r in rs)
                up = sum(r["span_s"] for r in rs if r["up"])
                db.execute(
                    "INSERT OR REPLACE INTO daily_endpoint(day,node,port,engine,up_pct,gen_tokens,"
                    "prompt_tokens,kv_mean,kv_peak,req_peak,restarts,covered_s)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, node, port, rs[-1]["engine"],
                     round(up / covered * 100, 2) if covered else None,
                     sum(r["gen_tokens"] or 0 for r in rs),
                     sum(r["prompt_tokens"] or 0 for r in rs),
                     _mean([r["kv_mean"] for r in rs]), _peak([r["kv_peak"] for r in rs]),
                     _peak([r["req_peak"] for r in rs]),
                     max((r["restarts"] or 0) for r in rs), round(covered, 1)),
                )

            mods = db.execute(
                "SELECT * FROM model_samples WHERE ts>=? AND ts<?", (t0, t1)
            ).fetchall()
            by_model: dict[tuple, list[sqlite3.Row]] = {}
            for r in mods:
                by_model.setdefault((r["node"], r["port"], r["model"]), []).append(r)
            for (node, port, model), rs in by_model.items():
                # each raw row covers span_s and counted `resident` polls out of the
                # window's polls, so residency is a share of the window
                served = sum(r["span_s"] for r in rs)
                # each row covers span_s and saw `polls` polls, `resident` of which
                # had the model in VRAM — so residency is that share of the window
                resident = sum(
                    r["span_s"] * ((r["resident"] or 0) / (r["polls"] or 1)) for r in rs
                )
                db.execute(
                    "INSERT OR REPLACE INTO daily_model(day,node,port,model,engine,served_s,"
                    "resident_s,vram_peak_mib) VALUES(?,?,?,?,?,?,?,?)",
                    (day, node, port, model, rs[-1]["engine"], round(served, 1),
                     round(resident, 1), _peak([r["vram_mib"] for r in rs])),
                )

            if self.keep_raw_days <= 0:
                cutoff = t1
            else:
                cutoff = int((datetime.now() - timedelta(days=self.keep_raw_days)).timestamp())
            for table in ("node_samples", "endpoint_samples", "model_samples"):
                db.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
            db.commit()

    def last_llm_seen(self) -> dict:
        """node -> last time any LLM endpoint was recorded on it (epoch seconds)."""
        out: dict = {}
        try:
            with self._lock:
                for r in self._db.execute(
                        "SELECT node, MAX(day) AS d FROM daily_endpoint GROUP BY node"):
                    # end of that day: it was seen at some point during it
                    end = datetime.strptime(r["d"], "%Y-%m-%d") + timedelta(days=1)
                    out[r["node"]] = min(end.timestamp(), time.time())
                for r in self._db.execute(
                        "SELECT node, MAX(ts) AS t FROM endpoint_samples GROUP BY node"):
                    out[r["node"]] = max(float(r["t"]), out.get(r["node"], 0))
        except Exception:
            pass
        return out

    def load_counters(self) -> dict:
        try:
            with self._lock:
                raw = self._meta_get("prev_counters", "")
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    # ---------------- reads ----------------

    def daily(self, days: int = 30) -> dict:
        since = (date.today() - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._lock:
            nodes = [dict(r) for r in self._db.execute(
                "SELECT * FROM daily_node WHERE day>=? ORDER BY day, node", (since,))]
            endpoints = [dict(r) for r in self._db.execute(
                "SELECT * FROM daily_endpoint WHERE day>=? ORDER BY day, node, port", (since,))]
            models = [dict(r) for r in self._db.execute(
                "SELECT * FROM daily_model WHERE day>=? ORDER BY day, node, model", (since,))]
        return {"nodes": nodes, "endpoints": endpoints, "models": models}

    def today_partial(self) -> dict:
        """Today's numbers so far, computed from the raw rows on the fly."""
        today = date.today().strftime("%Y-%m-%d")
        t0 = int(datetime.strptime(today, "%Y-%m-%d").timestamp())
        with self._lock:
            nodes = [dict(r) for r in self._db.execute(
                "SELECT node, AVG(util_mean) util_mean, MAX(util_peak) util_peak,"
                " AVG(busy_pct) busy_pct, AVG(mem_pct) mem_mean_pct, MAX(mem_pct) mem_peak_pct,"
                " MAX(mem_used_mib) mem_peak_mib, MAX(mem_total_mib) mem_total_mib,"
                " SUM(CASE WHEN online THEN span_s ELSE 0 END)*100.0/SUM(span_s) uptime_pct,"
                " SUM(span_s) covered_s, COUNT(*) samples"
                " FROM node_samples WHERE ts>=? GROUP BY node", (t0,))]
            endpoints = [dict(r) for r in self._db.execute(
                "SELECT node, port, engine, SUM(gen_tokens) gen_tokens,"
                " SUM(prompt_tokens) prompt_tokens, AVG(kv_mean) kv_mean, MAX(kv_peak) kv_peak,"
                " MAX(req_peak) req_peak, MAX(restarts) restarts,"
                " SUM(CASE WHEN up THEN span_s ELSE 0 END)*100.0/SUM(span_s) up_pct,"
                " SUM(span_s) covered_s FROM endpoint_samples WHERE ts>=? GROUP BY node, port", (t0,))]
            models = [dict(r) for r in self._db.execute(
                "SELECT node, port, engine, model, SUM(span_s) served_s,"
                " SUM(span_s * CAST(COALESCE(resident,0) AS REAL) / MAX(polls,1)) resident_s,"
                " MAX(vram_mib) vram_peak_mib FROM model_samples WHERE ts>=? GROUP BY node, port, model",
                (t0,))]
        for r in nodes:
            r["day"] = today
        for r in endpoints:
            r["day"] = today
        for r in models:
            r["day"] = today
        return {"nodes": nodes, "endpoints": endpoints, "models": models}

    def stats(self) -> dict:
        with self._lock:
            counts = {
                t: self._db.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
                for t in ("node_samples", "endpoint_samples", "model_samples",
                          "daily_node", "daily_endpoint", "daily_model")
            }
            days = self._db.execute(
                "SELECT MIN(day) a, MAX(day) b, COUNT(DISTINCT day) n FROM daily_node"
            ).fetchone()
        size = self.path.stat().st_size if self.path.exists() else 0
        return {
            "path": str(self.path), "size_bytes": size, "rows": counts,
            "first_day": days["a"], "last_day": days["b"], "days_stored": days["n"],
            "last_rollup_day": self.last_rollup_day, "error": self.error,
        }

    def close(self) -> None:
        try:
            self.flush()
        finally:
            with self._lock:
                self._db.close()
