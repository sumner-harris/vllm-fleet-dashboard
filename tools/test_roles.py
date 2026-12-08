"""Machine-role regression test: which view a machine lands in, and when it is flagged.

    python3 tools/test_roles.py

Roles come from what runs on the machine, so nobody edits the config when a box
changes jobs. Checks: LLM vs compute detection, the grace period after an LLM
server disappears, expect_llm true/false/auto and the old expect_vllm name, and
that the "last seen" time survives a dashboard restart through the database.
"""
import os, sys, tempfile, time
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
_tmp = tempfile.mkdtemp(prefix="fleet-roles-")
_db = os.path.join(_tmp, "roles.db")
_cfg = os.path.join(_tmp, "cfg.yaml")
with open(_cfg, "w") as fh:
    fh.write("\n".join([
        "title: roles test",
        'database: "%s"' % _db,
        "llm_grace_hours: 24",
        "nodes:",
        "  - {name: auto,   host: 127.0.0.1}",
        "  - {name: always, host: 127.0.0.1, expect_llm: true}",
        "  - {name: never,  host: 127.0.0.1, expect_llm: false}",
        "  - {name: legacy, host: 127.0.0.1, expect_vllm: false}",
        "  - {name: auto2,  host: 127.0.0.1, expect_llm: auto}",
    ]) + "\n")
os.environ["FLEET_CONFIG"] = _cfg
import server.app as A

NODES = {n["name"]: n for n in A.CONFIG["nodes"]}
GPU = [{"index": 0, "util_gpu_pct": 80.0, "memory_total_mib": 1000, "memory_used_mib": 500}]
fails = []


def snap(with_llm: bool) -> dict:
    servers = []
    if with_llm:
        servers = [{"engine": "ollama", "port": 11434, "reachable": True, "models": [],
                    "bind_scope": "loopback", "listen_addrs": ["127.0.0.1"]}]
    return {"gpus": GPU, "servers": servers, "agent_version": A.EXPECTED_AGENT_VERSION}


def check(label, name, llm, now, role, status):
    d = A.derive_node(NODES[name], snap(llm), None, now)
    ok = d["role"] == role and d["status"] == status
    print(f"{'ok  ' if ok else 'FAIL'} {label:58s} role={d['role']:8s} status={d['status']}"
          + (f"  ({d['status_reason']})" if d["status_reason"] and not ok else ""))
    if not ok:
        fails.append(label)
    return d


now = time.time()
H = 3600
check("auto, nothing ever ran -> compute, online", "auto", False, now, "compute", "online")
check("auto, Ollama running -> llm, online", "auto", True, now, "llm", "online")
d = check("auto, LLM gone 2 h -> still llm, degraded", "auto", False, now + 2 * H, "llm", "degraded")
assert "last seen 2 h ago" in d["status_reason"], d["status_reason"]
check("auto, LLM gone 25 h -> compute, online", "auto", False, now + 25 * H, "compute", "online")
check("auto, LLM back -> llm, online", "auto", True, now + 26 * H, "llm", "online")
check("expect_llm: true, nothing running -> llm, degraded", "always", False, now, "llm", "degraded")
check("expect_llm: true, a day later -> still degraded", "always", False, now + 30 * H, "llm", "degraded")
check("expect_llm: false, LLM running -> llm (follows reality)", "never", True, now, "llm", "online")
check("expect_llm: false, LLM stops -> compute at once", "never", False, now + 60, "compute", "online")
check("expect_vllm: false (old name) -> compute, online", "legacy", False, now, "compute", "online")
check("expect_llm: auto (written out) -> compute", "auto2", False, now, "compute", "online")

# Offline machine: keeps its role, so it stays in the view it belongs to.
d = A.derive_node(NODES["auto"], None, "timeout", now + 26 * H + 60)
print(f"{'ok  ' if d['role'] == 'llm' else 'FAIL'} offline machine with recent LLM -> listed under llm")
if d["role"] != "llm":
    fails.append("offline role")

# Restart: "last seen" must come back from the database.
A.STORE.record([A.derive_node(NODES["auto2"], snap(True), None, now)], now, 10)
A.STORE.flush(now)
A.STATE["llm_seen"].clear()
A.restore_llm_seen()
d = check("after restart, auto2 LLM gone 1 h -> degraded (from db)", "auto2", False, now + H, "llm", "degraded")

# Summary splits by role.
A.STATE["nodes"] = {n: A.derive_node(NODES[n], snap(n == "auto"), None, now + 27 * H) for n in NODES}
by = {r: A.fleet_summary(r)["nodes_total"] for r in ("llm", "compute")}
ok = by["llm"] + by["compute"] == A.fleet_summary()["nodes_total"]
print(f"{'ok  ' if ok else 'FAIL'} fleet summary per role adds up: {by}")
if not ok:
    fails.append("summary")

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
