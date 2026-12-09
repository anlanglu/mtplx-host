#!/usr/bin/env bash
# Show live tokens/sec per OpenCode session, labelled with agent name + parent.
# Usage:
#   mtplx-tps.sh              # snapshot, all ports
#   mtplx-tps.sh --watch      # refresh every 2s
#   mtplx-tps.sh --port 8001  # single port
set -euo pipefail

WATCH=0
PORTS=(8003)   # mtplx-engine models only; inkling is the last one
while [[ $# -gt 0 ]]; do
  case "$1" in
    --watch|-w) WATCH=1; shift ;;
    --port) PORTS=("$2"); shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

snapshot() {
  local tmp; tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' RETURN

  opencode api get /api/session 2>/dev/null > "$tmp/sessions.json" || echo '{"data":[]}' > "$tmp/sessions.json"

  local i=0
  for p in "${PORTS[@]}"; do
    mtplx trace live --port "$p" --json 2>/dev/null > "$tmp/live-$p.json" \
      || echo '{"active":[]}' > "$tmp/live-$p.json"
  done

  python3 - "$tmp" "${PORTS[@]}" <<'PY'
import json, sys, os, time
tmp, ports = sys.argv[1], sys.argv[2:]

sess = json.load(open(os.path.join(tmp, 'sessions.json')))
items = sess.get('data', sess)
by = {s['id']: s for s in items}

rows = []
for p in ports:
    try:
        d = json.load(open(os.path.join(tmp, f'live-{p}.json')))
    except Exception:
        continue
    for r in d.get('active') or []:
        s = by.get(r.get('session_id'), {})
        rows.append((p, r, s))

if not rows:
    print(f"{time.strftime('%H:%M:%S')}  idle (no active generations)")
    raise SystemExit

print(f"{time.strftime('%H:%M:%S')}  {'agent':9s} {'port':5s} {'phase':8s} {'tps_now':>7s} {'tps_avg':>7s} {'gen':>6s}  session / title")
for p, r, s in sorted(rows, key=lambda x: -(x[1].get('tps_now') or 0)):
    agent = s.get('agent') or '?'
    parent = s.get('parentID')
    tag = 'sub' if parent else 'top'
    title = (s.get('title') or '')[:38]
    sid = (r.get('session_id') or '')[-8:]
    print(f"{'':8s}  {agent:9s} {p:5s} {str(r.get('phase')):8s} "
          f"{r.get('tps_now') or 0:7.1f} {r.get('tps_avg') or 0:7.1f} "
          f"{r.get('gen_tokens') or 0:6d}  {tag} {sid} {title}")
PY
}

if [[ $WATCH -eq 1 ]]; then
  while true; do clear; snapshot; sleep 2; done
else
  snapshot
fi
