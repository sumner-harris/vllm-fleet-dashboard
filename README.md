# vLLM Fleet Dashboard

One page that shows all five DGX Spark / HP ZGX machines at once: which models are
loaded on which ports, whether each vLLM container is actually serving, GPU memory
and utilization per box, live throughput, and a copy button for every endpoint URL.

```
┌───────────────┐   HTTP :9900   ┌──────────────────────────┐
│  spark-01     │◄───────────────┤                          │
│  spark-02     │◄───────────────┤   dashboard (FastAPI)    │◄── browser :8080
│  spark-03     │◄───────────────┤   polls every 10s,       │
│  zgx-01       │◄───────────────┤   keeps 2h of history    │
│  zgx-02       │◄───────────────┤                          │
└───────────────┘                └──────────────────────────┘
   agent reads nvidia-smi,
   docker, and each vLLM's
   /v1/models + /metrics
```

The agent runs **on each node** because vLLM's own `/metrics` endpoint knows nothing
about the GPU — it reports KV-cache usage and request counts, not memory or SM
utilization. `nvidia-smi` has to be read locally. The agent also finds vLLM servers
bound to `127.0.0.1` and containers on `--network host`, which a remote scan cannot.

## What you get

| Per machine | Per model server |
|---|---|
| Online / degraded / offline, with the reason | Port and model ID (from `/v1/models`) |
| GPU name, memory used / total, compute % | Serving / down, container name, uptime, restart count |
| Temperature, power draw | Requests running and queued, KV-cache % |
| 2 hours of GPU-utilization history | Generation tok/s, end-to-end latency, TTFT (vLLM) |
| Open WebUI links | Resident + available models, VRAM, unload countdown (Ollama) |
| Board model, host uptime | Copy buttons: base URL, model ID, ready-to-run `curl` |

### Reachability: what works from where you're standing

Discovery and reachability are separate questions, and the dashboard answers both.
The agent reads `/proc/net/tcp` and `/proc/net/tcp6` for the LISTEN socket behind
each port, so it knows whether a server is bound to all interfaces or only to
loopback — without changing anything about how that server is run.

| bound to | the row shows |
|---|---|
| `0.0.0.0` (vLLM, typically) | **NETWORK** badge, the LAN URL, copy buttons for URL / model ID / curl |
| `127.0.0.1` (Ollama, under a no-auth policy) | **LOCAL ONLY** badge, what it is actually listening on, and a copy button for `ssh -N -L 11434:localhost:11434 <host>` — plus a note that NVIDIA Sync's Custom App does the same mapping |

The dashboard then does a second, independent check: it tries each advertised LAN
URL *from the dashboard host*. Bind scope says what the process intends; the probe
says what actually works, so a firewall shows up too — a row bound to the network
but not answering is flagged "Bound to the network but not answering from the
dashboard host — firewall?". Set `verify_lan: false` in `config.yaml` to skip it.

This is what makes the page engine-agnostic in practice. A colleague reading it gets
the URL when there is a usable URL, and the tunnel command when there isn't —
whether that endpoint is vLLM served to the whole network or Ollama kept on loopback
because it has no authentication.

### Ollama and Open WebUI

The agent also finds **Ollama** on each node — whether it runs as a systemd service
or in Docker — by probing `127.0.0.1:11434`. Ollama stays bound to loopback exactly
as intended; nothing needs to be exposed to the network, because the agent is already
on the machine.

For each Ollama server you get:

- **Resident models** (`/api/ps`) — what is loaded in VRAM right now, each with its
  own VRAM cost, parameter size, quantization, and a countdown to its `keep_alive`
  unload. Per-model memory attribution that vLLM can't give you, since vLLM
  preallocates one pool.
- **Available models** (`/api/tags`) — everything pulled onto that box and ready to
  serve, with sizes; expandable, with a copy button per model ID.
- **No throughput, latency, queue depth or KV cache.** Ollama exposes no Prometheus
  endpoint, so those read `–` rather than a made-up zero. The fleet throughput tile
  says "vLLM only" when an Ollama server is present.

An idle Ollama has unloaded everything and reads **ready** in green — that is healthy,
not down. It only goes red when `/api/version` stops answering.

**Open WebUI** containers are detected too, including the common
`--network host` form from NVIDIA's DGX Spark guide, which puts it on **8080**.
They carry `OLLAMA_BASE_URL`, so they are classified before Ollama and never probed
as a model server. If Open WebUI is bound to the network the card shows a clickable
link; if it is on loopback the card offers the tunnel instead —
`ssh -N -L 3000:localhost:8080 <host>`, then open `http://localhost:3000`, which is
exactly the mapping that guide describes.

> **Port note:** Open WebUI's default is 8080 and so is this dashboard's. On a
> machine running both, install the dashboard elsewhere —
> `sudo bash deploy/install-dashboard.sh 8088`. The installer now refuses to claim
> a port that is already listening.

Set `ssh_user` in `config.yaml` (globally or per node) and every tunnel command the
dashboard hands out is paste-ready: `ssh -N -L 11434:localhost:11434 you@10.123.23.31`.

If Ollama listens somewhere other than 11434, set `FLEET_OLLAMA_PORTS=11434,11435`
in that node's unit file.

DGX Spark's GB10 shares one memory pool between CPU and GPU. The agent detects that
and reports the unified pool, labeled "unified memory" on the card, so the number
means what you expect.

---

## Install

### 1. On each of the five machines

Copy the `agent/` folder over and run the installer as root:

```bash
scp -r agent/ user@192.168.1.101:/tmp/fleet-agent
ssh user@192.168.1.101 'sudo bash /tmp/fleet-agent/install-agent.sh 9900'
```

That drops `spark_agent.py` into `/opt/vllm-fleet-agent/`, installs a systemd unit,
and starts it. Check it:

```bash
curl -s localhost:9900/health
curl -s localhost:9900/stats | python3 -m json.tool | head -40
```

The agent is one stdlib-only Python file — no pip install, no container. It needs to
run as a user that can execute `docker ps` and `nvidia-smi` (root by default).

Re-running the installer later upgrades an agent in place — it reinstalls the file
and restarts the service.

#### Multiple vLLM engines behind gateways

Set `FLEET_VLLM_GATEWAYS` in a systemd drop-in on the GPU host. Each entry pairs
the exact Docker engine container name with its public OpenAI and optional
Anthropic ports. For example, use `sudo systemctl edit vllm-fleet-agent` and enter

```ini
[Service]
Environment="FLEET_VLLM_GATEWAYS=flash-engine-1:8031/8032,glimmer-engine-1:8033/8034"
```

Restart the agent with `sudo systemctl restart vllm-fleet-agent`. The agent reads
metrics directly from each private worker, even if both use port 8100. The
dashboard counts each engine once and shows both API URLs on its row. The
node's `public_host` (or `host`) supplies the client address. Single-port entries
such as `flash-engine-1:8031` still support the node-level `apis` mapping.

Open the port to the dashboard host only:

```bash
sudo ufw allow from <DASHBOARD_IP> to any port 9900 proto tcp
```

**Want a shared secret?** Pass it as the second argument
(`install-agent.sh 9900 my-token`) and put the same value under `agent_token:` in
`config.yaml`.

### 2. On whichever machine hosts the dashboard

```bash
cp config.example.yaml config.yaml
$EDITOR config.yaml          # put in your 5 IPs, names, and notes
pip install -r requirements.txt
uvicorn server.app:app --host 0.0.0.0 --port 8080
```

Open `http://<that machine>:8080`.

Or with Docker:

```bash
cd docker && docker compose up -d --build
```

To run the dashboard itself under systemd, the same pattern as the agent works —
`ExecStart=/usr/bin/python3 -m uvicorn server.app:app --host 0.0.0.0 --port 8080`
with `WorkingDirectory=` pointing at this folder.

---

## Deploying it for other people

Pick one machine that is always on and can reach all five nodes — one of the Sparks
is fine, or any small always-up host on the same network. Then, from the project
folder on that machine:

```bash
cp config.example.yaml config.yaml
$EDITOR config.yaml                       # your 5 IPs and names
sudo bash deploy/install-dashboard.sh 8080
```

That creates an unprivileged `fleetdash` user, installs into
`/opt/vllm-fleet-dashboard` with its own virtualenv, starts a systemd service that
survives reboots, generates an admin token, and prints two links:

```
Share this with colleagues:     http://fleet-host.your-lab.ornl.gov:8080/
Your admin link (keep private): http://fleet-host.your-lab.ornl.gov:8080/?admin=<token>
```

Send the first one around. Anyone on the network who opens it gets the live
dashboard — no login, nothing to install, and nothing they can change. Open the
second link once yourself: the token is stored in your browser, the URL is scrubbed
from the address bar, an `admin` marker appears in the header, and the Refresh
control becomes available. Opening `?admin=` with an empty value signs that browser
back out.

Then open the port to the lab network and no further:

```bash
sudo ufw allow from 192.168.0.0/16 to any port 8080 proto tcp   # adjust to your subnet
sudo ufw reload
```

The token is read from `FLEET_ADMIN_TOKEN` in the unit file (mode 640, root-owned) so
it never sits in `config.yaml`, which colleagues may end up reading. It's stored at
`/etc/vllm-fleet-dashboard.token` if you need it again:

```bash
sudo cat /etc/vllm-fleet-dashboard.token
```

**What "read-only" covers.** Every viewer can fetch the dashboard and the JSON API.
Only an admin can `POST /api/refresh`, the one call that makes the server act. The
API exposes hostnames, ports, model names and load — no credentials and no way to
reach the vLLM servers through it. Treat the page as visible to anyone on the network
you open the port to.

### Updating every agent at once

From the dashboard host:

```bash
bash tools/update-agents.sh --check     # versions only: HTTP, no SSH, no passwords
bash tools/update-agents.sh             # update everything not on the current version
bash tools/update-agents.sh h2001       # just the named machines
```

It reads the machine list from `/opt/vllm-fleet-dashboard/config.yaml`, so it never
drifts from the dashboard. Each machine costs one SSH login and one sudo password,
in a single session; machines already current are skipped without asking for
either. Logins come from each node's `ssh_user` (or the top-level one), otherwise it
asks. A clone with uncommitted changes is left alone, and a clone that has diverged
from GitHub is reset only when every local commit is already on GitHub as an
identical patch, with a backup branch kept. It finishes with a table of before/after
versions, re-read over HTTP from the dashboard host.

### Updating

Re-running the installer is the upgrade path — it stops the service, copies the new
code in, and restarts:

```bash
cd vllm-fleet-dashboard
git pull
sudo bash deploy/install-dashboard.sh 8080     # same port you installed on
sudo bash agent/install-agent.sh 9900          # on each node, including this one
```

The live config is `/opt/vllm-fleet-dashboard/config.yaml`, copied there at install
time — editing the repo copy alone changes nothing until you re-run the installer
(which backs up the old one to `config.yaml.bak` if it differs). Your sparkline
history lives beside it and survives upgrades.

### Optional: a hostname instead of a port number

`deploy/Caddyfile.example` puts the dashboard behind
`https://fleet.your-lab.ornl.gov` with a certificate. Worth doing if you want the
admin token encrypted in transit — over plain HTTP it travels in a header on the
internal network. If you add the proxy, change the unit's `--host 0.0.0.0` to
`--host 127.0.0.1` so the proxy becomes the only way in.

### Reaching it from off-site

Don't open the port outward. Colleagues off the lab network should come in over the
lab VPN, or tunnel to it over SSH:

```bash
ssh -L 8080:fleet-host:8080 you@lab-gateway    # then open http://localhost:8080
```

Anything beyond that (an institutional reverse proxy, a public hostname) is an ORNL
networking/security decision rather than a configuration change here.

---

## History: what is kept, and for how long

Two tiers, in one SQLite file (`database:` in `config.yaml`):

- **Raw rows**, pre-aggregated every `db_flush_s` (60s default), covering the
  current day only.
- **Daily rows**, one per machine, per endpoint and per model, kept forever.

Just after midnight every finished day is collapsed into daily rows and its raw
rows are deleted. A day of six machines costs a few kilobytes, so a year is a
file you can email.

Each daily row holds mean / peak / busy-percent GPU utilization, mean and peak
memory, uptime percent and outage count; per endpoint, the tokens generated and
prompted that day, KV-cache mean and peak, peak concurrency and restarts; per
model, hours offered and — for Ollama — hours actually resident in VRAM, with
peak VRAM.

The **History** tab shows it: fleet totals, then one panel per machine with
utilization (mean and peak), tokens per day and availability, then a table of
every model seen. Today appears alongside the finished days, computed live from
the raw rows, so the view is never a day behind.

```
GET /api/daily?days=30      # daily rows + today's partial + store stats
GET /api/history/stats      # file size, row counts, day range
POST /api/history/rollup    # force a rollup now (admin token)
```

Or just open the file:

```sql
sqlite3 /opt/vllm-fleet-dashboard/fleet-history.db \
  "SELECT day, node, util_mean, util_peak, busy_pct, uptime_pct FROM daily_node ORDER BY day DESC LIMIT 20;"
```

### Catching short bursts

`nvidia-smi` reports utilization over roughly the last second, so a dashboard
polling every 5s would see about 20% of the timeline and miss a one-second
embedding job most of the time — and a daily "peak" built from those samples
would be fiction.

So the agent doesn't rely on poll-time sampling. It reads the GPUs every 500 ms
through NVML (the driver library behind `nvidia-smi`; it falls back to streaming
`nvidia-smi --loop-ms` where the library can't be loaded) and keeps a rolling
window, reporting **mean, peak and busy-percent** for that window on every scrape.
If no readings arrive, the agent reports `sampler_error` instead of going quiet.

Agents before 1.7.0 passed `-lms500` to `nvidia-smi`, which rejects it, so their
sampler never ran and no busy % was stored. The History tab estimates those days
from mean utilization × time and labels the tile when it does. A burst is captured
whenever it happens, and both the live card and the daily rollup inherit that.
Tune with `FLEET_SAMPLE_INTERVAL_MS`, `FLEET_SAMPLE_WINDOW_S` and
`FLEET_BUSY_THRESHOLD` in the agent's unit file.

Token counts never had this problem: they come from cumulative counters, so
every token between two polls is counted regardless of when it was produced.

## Token accounting

Daily token totals are exact for everything a scraper can observe. What that
means precisely:

- **Counter resets count.** When a server or one data-parallel worker restarts,
  its counter starts again from zero; the tokens it has produced since are new
  work and are counted (Prometheus `increase()` semantics). Each DP worker is
  differenced separately, so one restarting can't cancel out the others.
- **Poll timing doesn't matter.** The store sums exact counter increases, never
  rate × configured interval, so slow or irregular polls lose nothing.
- **Restarts and crashes of the dashboard lose nothing.** The last counter
  readings are saved in the same transaction as the rows they produced, so after
  any restart the first increase starts exactly where the stored totals stop.
- **API keys don't stop counting.** A `/v1/models` refused with 401 marks the
  server "API key required", not down, and `/metrics` is still read.
- **One engine is counted once**, however many protocol doors it has (`apis:`).
- **A server that starts after monitoring began** has its first interval counted;
  one that was already running starts from its first reading, so its lifetime
  history isn't dumped onto today.

The one thing no scraper can count: tokens a process generates between the last
scrape and the moment it dies — that counter is gone with the process. At a 5s
poll that's at most a few seconds of one worker's output per crash.

`tools/test_accounting.py` checks all of this against ground truth and exits
non-zero on any difference; `tools/test_agent_http.py` covers keyed servers and
per-worker counters over real HTTP. Run both before changing counting code.

## Configuration

`config.yaml` is the whole inventory. The fields that matter:

```yaml
poll_interval_s: 10          # every node, every 10s
history_points: 720          # 2h of sparkline history at that interval
history_file: "./fleet-history.json"   # survives a restart; omit to keep in RAM

nodes:
  - name: spark-01           # what the card is titled
    host: 192.168.1.101      # how the dashboard reaches the agent
    agent_port: 9900
    public_host: spark-01.lan  # optional: what the copy-ready URLs should say
    note: "GB10 · lab bench"
```

**LLM serving vs GPU compute — no config needed.** The switch at the top of the
page (All · LLM serving · GPU compute) filters the cards, the table, the summary
tiles and the History tab. Each machine sorts itself by what is running on it:

- a vLLM or Ollama server is present → **LLM serving**, with endpoint rows and token stats;
- nothing is running → **GPU compute**, with a card built around GPU utilization,
  busy %, peak and memory, and no "missing server" warning;
- an LLM server *disappears* → the machine stays under LLM serving, flagged
  *degraded*, for `llm_grace_hours` (default 24) in case it crashed. After that it
  moves to GPU compute. If a server comes back, it moves back at once.

The "last seen" time comes from the history database, so a dashboard restart
doesn't lose it. GPU utilization is tracked and stored for every machine either way.

Override per machine only if the automatic choice is wrong: `expect_llm: true`
always flags a missing server (for a box that must be serving), `expect_llm: false`
never does. `expect_vllm` is accepted as the old name for the same key.

A node with `agent: false` and `vllm_ports: [8000, 8001]` is polled directly over the
network — you still get models, ports, throughput and KV cache, but no GPU stats.
Useful for a box you can't install on yet.

Adding a sixth machine later is two lines in `config.yaml` plus the installer on that
box; nothing else changes.

## API

The page is a thin client over a plain JSON API, so you can script against it:

| Endpoint | Returns |
|---|---|
| `GET /api/fleet` | Everything: fleet summary, all nodes, all endpoints, history |
| `GET /api/fleet?history=false` | Same without the history arrays (small) |
| `GET /api/node/{name}` | One node plus its history |
| `POST /api/refresh` | Force an immediate poll — **admin token required** (`X-Admin-Token`) |
| `GET /api/whoami` | Whether this caller has admin rights |
| `GET /healthz` | Liveness plus age of the last poll |
| `GET /api/docs` | Interactive OpenAPI docs |

Example — which machine is free right now:

```bash
curl -s localhost:8080/api/fleet?history=false \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); \
    print(sorted(((n["gpu_util_pct"] or 0, n["name"]) for n in d["nodes"] \
    if n["status"]=="online"))[0][1])'
```

## Reading the page

- **Cards / Table** — cards for browsing, table for scanning all endpoints at once
  and copying URLs. Every status also carries an icon and a word, never color alone.
- **Meters** turn amber past 80% and red past 92%; the number beside them always
  says the same thing.
- **Sparklines** show GPU utilization over the retained window; hover for the value
  at a point in time. A gap means the node was unreachable then.
- **Theme** follows your OS by default; the button overrides it.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Node shows *offline* | Agent not running, or port 9900 blocked. `systemctl status vllm-fleet-agent` on that box. |
| Node *degraded*, "vLLM not answering on port N" | The container is up but the server isn't accepting requests — still loading weights, or it crashed. Check `docker logs`. |
| "no vLLM server found on this node" | The agent looks for containers whose image or command mentions vLLM. If yours is named something else, set `FLEET_VLLM_PORTS=8000,8001` in the unit file. |
| `template parsing error: function "dict" not defined` | Agent older than 1.2.0. Upgrade it: re-run `sudo bash agent/install-agent.sh 9900` on that node. |
| Ollama not showing up | **Check the agent version first** — `curl -s localhost:9900/health` on that node. Ollama support landed in 1.3.0; an older agent shows GPU and vLLM but never looks for Ollama. Upgrade with `sudo bash agent/install-agent.sh 9900`. If the version is current, Ollama may be on a non-default port: set `FLEET_OLLAMA_PORTS` in the unit file. |
| Ollama shows "nothing resident" | Normal: `keep_alive` expired and the models unloaded. The next request reloads one. |
| Ollama row has no tok/s | Expected — Ollama publishes no metrics endpoint. |
| "Bound to the network but not answering" | The server listens on 0.0.0.0 but the dashboard host can't reach it — almost always a firewall between the two. |
| A row says LOCAL ONLY that you expect to be public | That server is bound to 127.0.0.1. Intentional for Ollama; for vLLM, check its `--host` flag. |
| GPU stats missing, everything else fine | `nvidia-smi` isn't on PATH for the agent's user, or the agent isn't running as root. |
| tok/s shows `–` | Needs two consecutive polls to derive a rate; it fills in after ~20s. |
| Refresh button missing | That browser has no admin token — open the `?admin=<token>` link once. |
| Colleagues can't load the page | Firewall. Check `sudo ufw status` on the dashboard host and that the service is bound to `0.0.0.0`. |
| Model column empty on a down endpoint | vLLM isn't answering, so the name comes from the container's `--model` argument if it has one. |

## Layout

```
agent/spark_agent.py             the node agent (stdlib only, one file)
agent/install-agent.sh           systemd installer, run on each node
agent/vllm-fleet-agent.service   the unit it installs
server/app.py                    polling, rate derivation, history, JSON API
server/static/index.html         the page
server/static/app.js             rendering, sparklines, copy buttons
config.example.yaml              inventory template
server/store.py                  SQLite history: raw rows, nightly rollup, reads
server/static/history.js         the History tab
deploy/install-dashboard.sh      installs the dashboard as a systemd service
deploy/vllm-fleet-dashboard.service  the unit it installs
deploy/Caddyfile.example         optional HTTPS + hostname in front of it
docker/                          Dockerfile + compose for the dashboard
tools/fake_fleet.py              simulates 5 machines so you can try it offline
```

To see it without touching hardware:

```bash
python3 tools/fake_fleet.py &                       # 5 fake agents on 199xx
FLEET_CONFIG=tools/sim-config.yaml uvicorn server.app:app --port 8080
```
