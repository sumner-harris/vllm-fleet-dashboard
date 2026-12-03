"""Token accounting regression test: run before shipping any change to counting.

    python3 tools/test_accounting.py

Simulates Ergo -- two data-parallel workers behind one gateway, with a second
protocol door onto the same engine -- through jittered polls, worker restarts,
a dashboard crash, a clean restart, and a new server appearing mid-run. Exits
non-zero unless the stored total matches ground truth exactly.
"""
import os, random, sqlite3, sys, tempfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
_tmp = tempfile.mkdtemp(prefix="fleet-acct-")
_cfg = os.path.join(_tmp, "cfg.yaml")
with open(_cfg, "w") as fh:
    fh.write("\n".join([
        "title: accounting test",
        "poll_interval_s: 5",
        'database: "%s"' % os.path.join(_tmp, "acct.db"),
        "db_flush_s: 60",
        "nodes:",
        "  - name: ergo",
        "    host: 127.0.0.1",
        "    public_host: 10.2.167.11",
        "    apis: {openai: 8031, anthropic: 8032}",
    ]) + "\n")
os.environ["FLEET_CONFIG"] = _cfg
import server.app as A
from server.store import HistoryStore

rnd = random.Random(42)
GEN, PROMPT = "vllm:generation_tokens_total", "vllm:prompt_tokens_total"
node = A.CONFIG["nodes"][0]
counter = {0: 0.0, 1: 0.0}            # what each worker's /metrics shows
truth_generated = truth_lost_tail = 0.0
naive = {"prev_sum": None, "total": 0.0}   # the pre-fix algorithm, for comparison
restart_at = {140, 610}               # polls at which worker 1 dies mid-interval
baseline = None                       # counters at the first reading
new_ep_from = 520                     # a new single-worker server comes up here
new_counter = 0.0
truth_new = 0.0
crash_at, clean_restart_at = 330, 480
POLLS = 800
now = 1_800_000_000.0

def reopen_store(clean):
    if clean:
        A.STORE.close()
    # a crash: the in-memory accumulator is simply gone, nothing flushed
    A.STORE = HistoryStore(A.CONFIG["database"], flush_every_s=60.0)
    A.STATE["prev_counters"].clear()            # memory is gone either way
    A.STORE.counters_source = lambda: A.STATE["prev_counters"]
    A.restore_counters()

for i in range(POLLS):
    dt = rnd.uniform(3, 11)
    now += dt
    for w in (0, 1):
        made = rnd.uniform(50, 900) * dt / 5
        if w == 1 and i in restart_at:
            # dies partway through: the tail before death is never observable
            cut = rnd.random()
            truth_generated += made
            truth_lost_tail += made * cut
            counter[1] = made * (1 - cut)        # fresh process, counting from 0
            continue
        counter[w] += made
        truth_generated += made

    if i >= new_ep_from:
        made = rnd.uniform(20, 300) * dt / 5
        new_counter += made
        truth_new += made        # started fresh: every one of these is new work
    if baseline is None:
        baseline = counter[0] + counter[1]

    if i == crash_at:
        reopen_store(clean=False)
    if i == clean_restart_at:
        reopen_store(clean=True)

    def worker(rank):
        return {"rank": rank, "port": 8100 + rank, "reachable": True,
                "counters": {GEN: counter[rank], PROMPT: counter[rank] * 3.5}}
    total = counter[0] + counter[1]
    snapshot = {
        "hostname": "ergo", "gpus": [], "gpu_error": None, "docker_error": None,
        "containers": [], "web_uis": [],
        "servers": [
            {"port": 8031, "engine": "vllm", "reachable": True, "models": [{"id": "ergo"}],
             "metrics": {GEN: total, PROMPT: total * 3.5},
             "workers": [worker(0), worker(1)], "bind_scope": "all",
             "listen_addrs": ["0.0.0.0"], "container": "ergo-engine-1",
             "uptime_s": 86400 + i * 7},
            # the same engine seen again through the Anthropic door
            {"port": 8032, "engine": "vllm", "reachable": True, "models": [{"id": "ergo"}],
             "metrics": {GEN: total, PROMPT: total * 3.5}, "bind_scope": "all",
             "listen_addrs": ["0.0.0.0"]},
        ] + ([{"port": 8040, "engine": "vllm", "reachable": True, "models": [{"id": "embed"}],
               "metrics": {GEN: new_counter, PROMPT: new_counter * 2},
               "bind_scope": "all", "listen_addrs": ["0.0.0.0"],
               "uptime_s": (i - new_ep_from) * 7 + dt}] if i >= new_ep_from else []),
    }
    derived = A.derive_node(node, snapshot, None, now)
    A.STORE.record([derived], now, A.CONFIG["poll_interval_s"])

    # old algorithm: sum first, drop any interval the sum went down, rate x nominal
    if naive["prev_sum"] is not None and total >= naive["prev_sum"]:
        naive["total"] += (total - naive["prev_sum"]) / dt * A.CONFIG["poll_interval_s"]
    naive["prev_sum"] = total

A.STORE.flush(now)
c = sqlite3.connect(A.CONFIG["database"])
counted_ergo = c.execute("SELECT COALESCE(SUM(gen_tokens),0) FROM endpoint_samples WHERE port=8031").fetchone()[0]
counted_new = c.execute("SELECT COALESCE(SUM(gen_tokens),0) FROM endpoint_samples WHERE port=8040").fetchone()[0]
counted = counted_ergo + counted_new
ports = sorted(r[0] for r in c.execute("SELECT DISTINCT port FROM endpoint_samples"))
observable = truth_generated - truth_lost_tail - baseline + truth_new
eps = [e["port"] for e in derived["endpoints"]]
apis = [(a["label"], a["base_url"]) for a in derived["endpoints"][0].get("access_apis", [])]

print(f"polls {POLLS}, 2 workers, 2 worker restarts, 1 dashboard crash, 1 clean restart")
print(f"endpoints after dedupe: {eps}    rows stored for ports: {ports}")
print(f"access doors on that row: {apis}")
print()
print(f"Ergo tokens generated              {truth_generated:>14,.2f}")
print(f"  before monitoring began (history)  {baseline:>11,.2f}   (correctly not counted)")
print(f"  lost in dying workers' tails       {truth_lost_tail:>11,.2f}   (unobservable by any scraper)")
print(f"new server that started at poll {new_ep_from}  {truth_new:>12,.2f}   (first interval included)")
print(f"observable since monitoring began  {observable:>14,.2f}")
print(f"counted by the dashboard           {counted:>14,.2f}   diff {counted - observable:+.6f}")
ergo_obs = truth_generated - truth_lost_tail - baseline
print(f"old algorithm on Ergo              {naive['total']:>14,.2f}   diff {naive['total'] - ergo_obs:+,.0f}"
      f"  ({(naive['total'] - ergo_obs) / ergo_obs * 100:+.2f}%)")
ok = abs(counted - observable) < 1e-6 and eps == [8031, 8040] and ports == [8031, 8040]
print("\nRESULT:", "EXACT — no double counting, no missed counting" if ok else "MISMATCH")
sys.exit(0 if ok else 1)
