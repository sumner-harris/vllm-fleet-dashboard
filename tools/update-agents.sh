#!/usr/bin/env bash
# Update the fleet agent on every machine in the dashboard config, from zgx1.
#
#   bash tools/update-agents.sh            update every machine not already current
#   bash tools/update-agents.sh h2001 ...  only the named machines
#   bash tools/update-agents.sh --check    report versions only (HTTP, no SSH, no passwords)
#   bash tools/update-agents.sh --force    update even machines that report current
#
# Per machine: one SSH login (password) and one sudo password, in a single session
# that pulls the repo, runs the installer and verifies the running version.
#
# It never destroys work: a clone with uncommitted changes is skipped, and a clone
# that has diverged from GitHub is reset only when every local commit is already
# on GitHub as an identical patch (a backup branch is kept). Logins come from each
# node's ssh_user in the config, else the top-level ssh_user, else it asks.
set -u

CONFIG="${FLEET_CONFIG:-/opt/vllm-fleet-dashboard/config.yaml}"
REPO_URL="https://github.com/sumner-harris/vllm-fleet-dashboard.git"
HERE="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)"

CHECK=0; FORCE=0; ONLY=()
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) ONLY+=("$a") ;;
  esac
done

# ---------- read the inventory (the /opt copy is root-only, so sudo if needed) --
if [ -r "$CONFIG" ]; then CFG_TEXT="$(cat "$CONFIG")"
else CFG_TEXT="$(sudo cat "$CONFIG")" || { echo "cannot read $CONFIG"; exit 1; }
fi
NODES="$(printf '%s' "$CFG_TEXT" | python3 -c '
import sys, yaml
cfg = yaml.safe_load(sys.stdin) or {}
port = cfg.get("agent_port", 9900); user = cfg.get("ssh_user") or ""
for n in cfg.get("nodes") or []:
    if n.get("agent", True) is False:
        continue
    print("\t".join([str(n.get("name") or n["host"]), str(n["host"]),
                     str(n.get("agent_port", port)), str(n.get("ssh_user") or user)]))
')" || { echo "could not parse $CONFIG"; exit 1; }

# ---------- the version this release ships, straight from GitHub ----------------
EXPECT=""
for r in "$HERE" "$HOME/vllm-fleet-dashboard"; do
  if [ -d "$r/.git" ] && git -C "$r" fetch -q origin 2>/dev/null; then
    EXPECT="$(git -C "$r" show origin/main:agent/spark_agent.py 2>/dev/null \
              | sed -n 's/^AGENT_VERSION = "\(.*\)"/\1/p' | head -1)"
    [ -n "$EXPECT" ] && break
  fi
done
[ -n "$EXPECT" ] || { echo "could not read the agent version on GitHub"; exit 1; }

health() {  # host port -> running agent version, or "none"
  curl -s --max-time 4 "http://$1:$2/health" 2>/dev/null \
    | python3 -c 'import json,sys;print(json.load(sys.stdin).get("agent_version") or "none")' 2>/dev/null \
    || echo none
}

# ---------- what runs on each machine (one SSH session) -------------------------
read -r -d '' REMOTE <<'EOF'
set -u
BEFORE="$(curl -s --max-time 3 "http://localhost:$PORT/health" 2>/dev/null \
  | python3 -c 'import json,sys;print(json.load(sys.stdin).get("agent_version") or "none")' 2>/dev/null || echo none)"
AFTER="$BEFORE"
result() { printf '\nRESULT|%s|%s|%s|%s\n' "$BEFORE" "$AFTER" "$1" "$2"; exit 0; }

C=""
for d in "$HOME/vllm-fleet-dashboard" "$HOME/Desktop/vllm-fleet-dashboard"; do
  if [ -d "$d/.git" ]; then
    if [ -z "$C" ]; then C="$d"; else echo "note: second clone at $d, not used"; fi
  fi
done
if [ -z "$C" ]; then
  C="$HOME/vllm-fleet-dashboard"
  echo "no clone found, cloning into $C"
  git clone -q "$REPO_URL" "$C" || result FAILED "git clone failed (can this machine reach GitHub?)"
fi
cd "$C" || result FAILED "cannot enter $C"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  result SKIPPED "uncommitted changes in $C, left untouched"
fi
git fetch -q origin || result FAILED "git fetch failed (can this machine reach GitHub?)"
if git merge-base --is-ancestor HEAD origin/main; then
  git merge -q --ff-only origin/main || result FAILED "fast-forward failed"
else
  if git cherry origin/main HEAD | grep -q '^+'; then
    result SKIPPED "local commits not on GitHub: $(git log --format='%h %s' origin/main..HEAD | head -3 | tr '\n' ';')"
  fi
  B="backup-before-update-$(date +%Y%m%d-%H%M%S)"
  git branch "$B" HEAD
  git reset -q --hard origin/main
  echo "diverged clone: its local commits were already on GitHub; reset to origin/main (kept as $B)"
fi

V="$(sed -n 's/^AGENT_VERSION = "\(.*\)"/\1/p' agent/spark_agent.py | head -1)"
[ "$V" = "$EXPECT" ] || result FAILED "repo has agent $V, expected $EXPECT"

echo "installing agent $V on port $PORT (sudo password may be requested)"
sudo bash agent/install-agent.sh "$PORT" || result FAILED "installer failed"
for _ in 1 2 3 4 5; do
  sleep 1
  AFTER="$(curl -s --max-time 3 "http://localhost:$PORT/health" 2>/dev/null \
    | python3 -c 'import json,sys;print(json.load(sys.stdin).get("agent_version") or "none")' 2>/dev/null || echo none)"
  [ "$AFTER" = "$EXPECT" ] && break
done
[ "$AFTER" = "$EXPECT" ] && result UPDATED "$C" || result FAILED "agent reports $AFTER after install"
EOF

# ---------- plan ---------------------------------------------------------------
declare -a PLAN=()
while IFS=$'\t' read -r name host port user; do
  [ -z "$name" ] && continue
  if [ ${#ONLY[@]} -gt 0 ]; then
    keep=0; for o in "${ONLY[@]}"; do [ "$o" = "$name" ] && keep=1; done
    [ $keep -eq 1 ] || continue
  fi
  PLAN+=("$name"$'\t'"$host"$'\t'"$port"$'\t'"$user")
done <<< "$NODES"
[ ${#PLAN[@]} -gt 0 ] || { echo "no matching machines in $CONFIG"; exit 1; }

echo "Target agent version (GitHub main): $EXPECT"
echo
printf '%-16s %-16s %-6s %-10s\n' MACHINE HOST PORT RUNNING
declare -A RUNNING=()
for row in "${PLAN[@]}"; do
  IFS=$'\t' read -r name host port user <<< "$row"
  v="$(health "$host" "$port")"; RUNNING[$name]="$v"
  printf '%-16s %-16s %-6s %-10s\n' "$name" "$host" "$port" "$v"
done

if [ $CHECK -eq 1 ]; then
  behind=0
  for row in "${PLAN[@]}"; do IFS=$'\t' read -r name _ <<< "$row"; [ "${RUNNING[$name]}" = "$EXPECT" ] || behind=$((behind+1)); done
  echo; echo "$behind of ${#PLAN[@]} not on $EXPECT"
  exit 0
fi

echo
read -r -p "Update the machines that are not on $EXPECT? [y/N] " go
[ "${go,,}" = "y" ] || { echo "nothing done"; exit 0; }

LOGDIR="$(mktemp -d /tmp/agent-update-XXXXXX)"
declare -A STATUS=() DETAIL=() AFTERV=()
B64="$(printf '%s\n' "$REMOTE" | base64 -w0)"

for row in "${PLAN[@]}"; do
  IFS=$'\t' read -r name host port user <<< "$row"
  if [ "${RUNNING[$name]}" = "$EXPECT" ] && [ $FORCE -eq 0 ]; then
    STATUS[$name]="CURRENT"; AFTERV[$name]="$EXPECT"; DETAIL[$name]="already on $EXPECT"; continue
  fi
  echo; echo "══════════ $name ($host)"
  log="$LOGDIR/$name.log"
  envs="REPO_URL='$REPO_URL' PORT='$port' EXPECT='$EXPECT'"
  if [ "$host" = "127.0.0.1" ] || [ "$host" = "localhost" ]; then
    env REPO_URL="$REPO_URL" PORT="$port" EXPECT="$EXPECT" bash -c "$REMOTE" 2>&1 | tee "$log"
  else
    if [ -z "$user" ]; then read -r -p "SSH username for $name [$USER]: " user; user="${user:-$USER}"; fi
    ssh -t -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$user@$host" \
      "$envs bash -c \"\$(echo $B64 | base64 -d)\"" 2>&1 | tee "$log"
  fi
  line="$(tr -d '\r' < "$log" | grep '^RESULT|' | tail -1)"
  if [ -n "$line" ]; then
    IFS='|' read -r _ before after st det <<< "$line"
    STATUS[$name]="$st"; AFTERV[$name]="$after"; DETAIL[$name]="$det"
  else
    STATUS[$name]="FAILED"; AFTERV[$name]="${RUNNING[$name]}"
    DETAIL[$name]="$(tr -d '\r' < "$log" | grep -v '^\s*$' | tail -1 | cut -c1-70)"
  fi
done

# ---------- summary, re-checked from here over HTTP ------------------------------
echo; echo "══════════ summary (versions re-read from zgx1 over HTTP)"
printf '%-16s %-10s %-10s %-9s %s\n' MACHINE BEFORE NOW STATUS DETAIL
for row in "${PLAN[@]}"; do
  IFS=$'\t' read -r name host port user <<< "$row"
  now="$(health "$host" "$port")"
  printf '%-16s %-10s %-10s %-9s %s\n' "$name" "${RUNNING[$name]}" "$now" "${STATUS[$name]:-?}" "${DETAIL[$name]:-}"
done
echo; echo "Per-machine logs: $LOGDIR"
