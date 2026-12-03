"""Agent probing over real HTTP: keyed servers and per-worker counters.

    python3 tools/test_agent_http.py
"""
import os, sys, threading, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent"))
import spark_agent as A

def serve(handler_factory):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

def worker(rank, gen, keyed=False, all_engines=False):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def send(self, code, body, ctype):
            b = body.encode(); self.send_response(code)
            self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if self.path.startswith("/v1/models"):
                if keyed: return self.send(401, '{"error":"unauthorized"}', "application/json")
                return self.send(200, json.dumps({"data": [{"id": "ergo"}]}), "application/json")
            if self.path.startswith("/metrics"):
                engines = [0, 1] if all_engines else [rank]
                lines = "".join(
                    f'vllm:generation_tokens_total{{engine="{e}",model_name="ergo"}} {gen[e]}\n'
                    f'vllm:prompt_tokens_total{{engine="{e}",model_name="ergo"}} {gen[e]*3}\n'
                    for e in engines)
                return self.send(200, lines, "text/plain")
            self.send(404, "", "text/plain")
    return H

print("1. API keys on: /v1/models answers 401 to the agent")
gen = {0: 12345.0, 1: 0}
s = serve(worker(0, gen, keyed=True))
e = A.probe_vllm(s.server_address[1], None)
print(f"   reachable={e['reachable']}  auth_required={e.get('auth_required')}  "
      f"gen counter read={e['metrics'] and e['metrics'].get('vllm:generation_tokens_total')}  "
      f"model={[m['id'] for m in e['models']]}")
ok1 = e["reachable"] and e.get("auth_required") and e["metrics"]["vllm:generation_tokens_total"] == 12345.0
s.shutdown()

print("\n2. Two DP workers, each /metrics exporting BOTH engines (must not double count)")
gen = {0: 1000.0, 1: 2500.0}
w0 = serve(worker(0, gen, all_engines=True))
# workers sit on consecutive ports: start rank 1 on base+1
base = w0.server_address[1]
try:
    w1 = ThreadingHTTPServer(("127.0.0.1", base + 1), worker(1, gen, all_engines=True))
    threading.Thread(target=w1.serve_forever, daemon=True).start()
except OSError:
    sys.exit("   could not bind base+1; rerun")
container = {"name": "ergo-engine-1", "id": "x", "image": "vllm", "uptime_s": 5000, "restarts": 0,
             "health": None, "worker_port": base, "worker_count": 2,
             "network_ips": ["127.0.0.1"], "behind_gateway": True}
g = A.probe_gateway_workers(8031, container)
per_worker = {w["rank"]: w["counters"]["vllm:generation_tokens_total"] for w in g["workers"]}
total = g["metrics"]["vllm:generation_tokens_total"]
print(f"   per-worker counters: {per_worker}    aggregate: {total}   (true total 3500)")
ok2 = per_worker == {0: 1000.0, 1: 2500.0} and total == 3500.0

print("\n3. Same, keyed workers")
w0.shutdown(); w1.shutdown()
w0 = serve(worker(0, gen, keyed=True)); base = w0.server_address[1]
w1 = ThreadingHTTPServer(("127.0.0.1", base + 1), worker(1, gen, keyed=True))
threading.Thread(target=w1.serve_forever, daemon=True).start()
container["worker_port"] = base
g = A.probe_gateway_workers(8031, container)
print(f"   reachable={g['reachable']}  auth_required={g['auth_required']}  "
      f"aggregate={g['metrics'] and g['metrics'].get('vllm:generation_tokens_total')}")
ok3 = g["reachable"] and g["auth_required"] and g["metrics"]["vllm:generation_tokens_total"] == 3500.0

ok = ok1 and ok2 and ok3
print("\nRESULT:", "ALL PASS" if ok else f"FAIL {ok1, ok2, ok3}")
sys.exit(0 if ok else 1)
