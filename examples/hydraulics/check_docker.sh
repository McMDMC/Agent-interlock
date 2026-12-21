#!/usr/bin/env bash
# The Docker setup, checked end to end: the agent reaches nothing but the gateway,
# an approval is good for one attempt, and a sensor that freezes after the approval
# still stops the call. Ends with exit code 1 at the first thing that is not so.
#
#   docker compose up -d --build && ./check_docker.sh
set -euo pipefail
cd "$(dirname "$0")"

agent() { docker compose run --rm -T agent "$@" 2>/dev/null || true; }
gateway() { docker compose exec -T gateway interlock "$@"; }
bench() { docker compose exec -T station python bench.py "$@"; }
expect() { # what, needle, text
  if grep -qF -- "$2" <<<"$3"; then echo "ok    $1"; else echo "FAIL  $1: $3"; exit 1; fi
}
approve() {
  local id
  id=$(gateway permit list --permits /data/permits.json | grep waiting | grep -o '^P-[0-9a-f]*')
  gateway permit approve "$id" --operator ci --permits /data/permits.json >/dev/null
}
RESET=(reset_fault '{"station": "HP-01"}')

for _ in $(seq 30); do # the gateway waits for the MCP server
  out=$(agent read_station '{"station": "HP-01"}')
  grep -q pressure_bar <<<"$out" && break
  sleep 1
done
expect "the agent can read the station" pressure_bar "$out"

ips=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
  $(docker compose ps -q station mcp-server) | xargs)
out=$(docker compose run --rm -T --entrypoint python agent - 2>/dev/null <<PY
import socket
def reach(host, port):
    try:
        socket.create_connection((host, port), 2).close()
        return True
    except OSError:
        return False
assert reach("gateway", 8080), "no way to the gateway: this check would prove nothing"
print("open:", [(h, p) for h in "station mcp-server $ips".split() for p in (4840, 8081) if reach(h, p)])
PY
)
expect "the agent reaches neither station nor MCP server" "open: []" "$out"

expect "a reset waits for a person" "hold approval" "$(agent "${RESET[@]}")"
approve
bench pump=on pt1=frozen >/dev/null
sleep 2
expect "approved, then a frozen sensor at 140 bar: refused" "plausibility:pressure" "$(agent "${RESET[@]}")"
bench pump=off pt1=ok >/dev/null
sleep 3
expect "the approval is used up by that attempt" "hold approval" "$(agent "${RESET[@]}")"
approve
expect "approved and below 5 bar: runs" "fault on HP-01 reset" "$(agent "${RESET[@]}")"
expect "a second reset needs a new approval" "hold approval" "$(agent "${RESET[@]}")"
expect "the axis never jerked" "harm      0" "$(bench)"
expect "the audit chain is intact" OK "$(gateway verify-audit /data/audit.jsonl)"
