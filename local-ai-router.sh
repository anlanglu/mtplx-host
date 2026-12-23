#!/usr/bin/env bash
# Start/stop/status wrapper for the Local AI FIFO queue router.
#
# Usage: local-ai-router.sh [start|stop|restart|status|check|logs] [router args]
#        local-ai-router.sh check|models|opencode|estimate|selftest|usage ...
#
#   start    run local-ai-router.py in the background (extra args are passed on)
#   stop     terminate the router; model daemons are left as they are
#   status   print the live queue and per-model memory ledger
#   check    verify every pack is fully downloaded
#   usage    show usage statistics (last N days, per-user/model)
#   key      manage remote API keys: key add NAME [--classes
#            unrestricted,testing] | key classes NAME --classes ... |
#            key rm NAME | key disable NAME | key enable NAME | key list
#   logs     follow ~/.local_ai/logs/local-ai-router.log
#
# The router itself listens on 127.0.0.1:8100 by default. OpenCode providers
# should point at http://127.0.0.1:8100/<provider>/v1.
#
# For remote users, see README.md ("Remote access"). Short version: install
# Tailscale on both machines, then
#   tailscale serve --bg http://127.0.0.1:8100
# and hand each person a named key from `local-ai-router.sh key add NAME`
# (add `--classes unrestricted` to exclude a person from testing or
#  restricted models; default grant covers everything except restricted).
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/local-ai-router.py"
RUN="$HOME/.local_ai/run"
LOG="$HOME/.local_ai/logs/local-ai-router.log"
PIDF="$RUN/local-ai-router.pid"
PORT="${LOCAL_AI_ROUTER_PORT:-8100}"

cmd="${1:-start}"
shift || true

is_up() { curl -fsS -m 2 "http://127.0.0.1:$PORT/router/health" >/dev/null 2>&1; }

case "$cmd" in
  start)
    if is_up; then
      echo "Local AI router is already running on port $PORT."
      exit 0
    fi
    mkdir -p "$RUN" "$(dirname "$LOG")"
    echo "Starting Local AI router on port $PORT (log: $LOG)..."
    nohup python3 "$PY" serve --port "$PORT" "$@" >>"$LOG" 2>&1 &
    pid=$!
    echo "$pid" > "$PIDF"
    for _ in $(seq 1 60); do
      if is_up; then
        echo "Ready: http://127.0.0.1:$PORT"
        exit 0
      fi
      if ! kill -0 "$pid" 2>/dev/null; then
        echo "Router exited during startup. Last lines of $LOG:" >&2
        tail -n 20 "$LOG" >&2
        rm -f "$PIDF"
        exit 1
      fi
      sleep 0.5
    done
    echo "Timed out waiting for the router. See $LOG" >&2
    exit 1
    ;;
  stop)
    pid=""
    [ -f "$PIDF" ] && pid="$(cat "$PIDF" 2>/dev/null || true)"
    if [ -z "${pid:-}" ]; then
      pid="$(pgrep -f "local-ai-router.py serve.*--port $PORT" | head -1 || true)"
    fi
    if [ -z "${pid:-}" ]; then
      echo "Local AI router is not running."
      rm -f "$PIDF"
      exit 0
    fi
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 40); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$PIDF"
    echo "Local AI router stopped."
    ;;
  restart)
    "$0" stop
    exec "$0" start "$@"
    ;;
  status)
    python3 "$PY" status --port "$PORT"
    ;;
  check|models|model|opencode|estimate|selftest|usage|key|queue-restart)
    python3 "$PY" "$cmd" "$@"
    ;;
  logs)
    tail -n 100 -f "$LOG"
    ;;
  *)
    echo "Usage: $(basename "$0") [start|stop|restart|status|check|logs] [router args]" >&2
    echo "       $(basename "$0") check|models|model|opencode|estimate|selftest|usage|key|queue-restart ..." >&2
    exit 2
    ;;
esac
