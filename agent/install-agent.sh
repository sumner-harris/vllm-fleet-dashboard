#!/usr/bin/env bash
# Install the fleet agent on one node. Run ON the node, as root:
#   sudo bash install-agent.sh [PORT] [TOKEN]
set -euo pipefail

PORT="${1:-9900}"
TOKEN="${2:-}"
DEST=/opt/vllm-fleet-agent
HERE="$(cd "$(dirname "$0")" && pwd)"

install -d "$DEST"
install -m 0755 "$HERE/spark_agent.py" "$DEST/spark_agent.py"

UNIT=/etc/systemd/system/vllm-fleet-agent.service

# Re-running this script is the upgrade path, so settings added to the unit by
# hand (FLEET_VLLM_GATEWAYS, FLEET_VLLM_PORTS, FLEET_OLLAMA_PORTS, a token...)
# must survive it. Keep every active Environment= line from the existing unit.
KEEP=""
if [ -f "$UNIT" ]; then
  KEEP="$(grep -E '^[[:space:]]*Environment=' "$UNIT" || true)"
  if [ -n "$TOKEN" ]; then   # a token given now replaces the old one
    KEEP="$(printf '%s\n' "$KEEP" | grep -v 'FLEET_AGENT_TOKEN=' || true)"
  fi
fi

sed "s|--port 9900|--port ${PORT}|" "$HERE/vllm-fleet-agent.service" > "$UNIT"
if [ -n "$TOKEN" ]; then
  sed -i "s|# Environment=FLEET_AGENT_TOKEN=change-me|Environment=FLEET_AGENT_TOKEN=${TOKEN}|" "$UNIT"
fi
# don't re-add anything the new template already sets
if [ -n "$KEEP" ]; then
  KEEP="$(printf '%s\n' "$KEEP" | grep -vxF -f <(grep -E '^[[:space:]]*Environment=' "$UNIT" || true) || true)"
fi
if [ -n "$KEEP" ]; then
  # insert the preserved lines right after [Service]
  TMP="$(mktemp)"
  awk -v keep="$KEEP" '{ print } /^\[Service\]/ { print keep }' "$UNIT" > "$TMP" && cat "$TMP" > "$UNIT"
  rm -f "$TMP"
  echo "Kept existing settings:"
  printf '%s\n' "$KEEP" | sed 's/^/  /'
fi

systemctl daemon-reload
systemctl enable vllm-fleet-agent
# restart, not just start, so re-running this script upgrades an existing agent
systemctl restart vllm-fleet-agent
sleep 1
systemctl --no-pager --lines=5 status vllm-fleet-agent || true

echo
echo "Agent listening on port ${PORT}. Quick check:"
echo "  curl -s localhost:${PORT}/health"
echo "Remember to allow the port from the dashboard host, e.g.:"
echo "  sudo ufw allow from <DASHBOARD_IP> to any port ${PORT} proto tcp"
