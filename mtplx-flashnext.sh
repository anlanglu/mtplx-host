#!/usr/bin/env bash
# Start/stop Qwen3.8-Flash-Next-MTPLX-Bare-Speed (MTPLX Qwen3.8 Flash-Next Bare Speed) on port 8004.
#
# Qwen 3.8 Flash-Next is 125B-A6B: ~74 GB resident weights plus a 32 GB
# n-gram table streamed from SSD, peaking at ~78 GiB while serving. Run it
# ALONE on this 128 GB machine; stop the other daemons first.
#
# Usage: mtplx-flashnext.sh [start|stop|status] [session-cache=off|on|<GB>]
#                                  [parallel=off|agent|throughput]
#
#   session-cache=off   disable the on-disk KV prefix cache (default)
#   session-cache=on    enable it with MTPLX's automatic disk budget
#   session-cache=16    enable it capped at 16 GB (disk and RAM bank)
#
#   parallel=N          N concurrent decodes, 1-16 (default: 4)
#   parallel=agent      alias for 4
#   parallel=throughput alias for 8
#   parallel=off        alias for 1; serialize, one decode at a time
#
# A bare "session-cache=..." or "parallel=..." implies "start".
set -euo pipefail

NAME="MTPLX Qwen3.8 Flash-Next Bare Speed"
PACK="Qwen3.8-Flash-Next-MTPLX-Bare-Speed"
REPO="Youssofal/$PACK"
PORT=8004
MODEL_ID="mtplx-flash-next-bare-speed"
MODEL="$HOME/.mtplx/models/Youssofal--$PACK"
LOG="$HOME/.mtplx/logs/mtplx-flashnext.log"
OPENCODE_MODEL="mtplx-flashnext/$MODEL_ID"
DEFAULT_BANK="6G"

# 64k at q8 keeps each concurrent session's KV cache bounded, matching the
# other launchers. Raise both this and the matching limit.context in
# opencode.jsonc together if you need more room.
CONTEXT_WINDOW=65536
KV_QUANT=q8

CACHE_MODE=off
CACHE_MAX=""
BANK_MAX="$DEFAULT_BANK"

PARALLEL=4
SCHED_ARGS=(--scheduler-mode ar_batch --batching-preset agent \
            --max-active-requests 4 --decode-batch-max 4)
STATE_DIR="$HOME/.mtplx/run"
STATE_FILE="$STATE_DIR/mtplx-flashnext.mode"

is_up() { curl -fsS -m 2 "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1; }

usage() {
  echo "Usage: $(basename "$0") [start|stop|status] [session-cache=off|on|<GB>] [parallel=off|agent|throughput]" >&2
  echo "  session-cache=off   disable the on-disk KV prefix cache (default)" >&2
  echo "  session-cache=on    enable it with MTPLX's automatic disk budget" >&2
  echo "  session-cache=16    enable it capped at 16 GB (disk and RAM bank)" >&2
  echo "  parallel=N          N concurrent decodes, 1-16 (default: 4)" >&2
  echo "  parallel=agent      alias for 4" >&2
  echo "  parallel=throughput alias for 8" >&2
  echo "  parallel=off        alias for 1; serialize, one decode at a time" >&2
  echo "  A bare 'session-cache=...' or 'parallel=...' implies 'start'." >&2
}

parse_cache() {
  local spec n
  spec=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$spec" in
    off|none|no|0)
      CACHE_MODE=off; CACHE_MAX=""; BANK_MAX="$DEFAULT_BANK" ;;
    on|yes|auto)
      CACHE_MODE=on; CACHE_MAX=""; BANK_MAX="$DEFAULT_BANK" ;;
    *)
      if [[ "$spec" =~ ^([0-9]+)(g|gb|gib)?$ ]]; then
        n="${BASH_REMATCH[1]}"
        if (( n < 1 || n > 1024 )); then
          echo "session-cache size must be between 1 and 1024 GB" >&2
          exit 2
        fi
        CACHE_MODE=on; CACHE_MAX="${n}GB"; BANK_MAX="${n}G"
      else
        echo "Invalid session-cache value: $1" >&2
        echo "Use off, on, or a size in GB such as 16 or 16G." >&2
        exit 2
      fi
      ;;
  esac
}

parse_parallel() {
  local spec n preset
  spec=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$spec" in
    off|no|0|1|serial|solo) n=1 ;;
    agent) n=4 ;;
    throughput) n=8 ;;
    *)
      if [[ "$spec" =~ ^[0-9]+$ ]]; then
        n="$spec"
      else
        echo "Invalid parallel value: $1" >&2
        echo "Use a number 1-16, or off, agent (4), throughput (8)." >&2
        exit 2
      fi
      ;;
  esac
  if (( n < 1 || n > 16 )); then
    echo "parallel must be between 1 and 16 (got $n)" >&2
    exit 2
  fi
  PARALLEL="$n"
  if (( n == 1 )); then
    SCHED_ARGS=(--scheduler-mode serial --batching-preset solo)
  else
    if (( n <= 4 )); then preset=agent; else preset=throughput; fi
    SCHED_ARGS=(--scheduler-mode ar_batch --batching-preset "$preset" \
                --max-active-requests "$n" --decode-batch-max "$n")
  fi
}

cache_label() {
  if [ "$CACHE_MODE" = "off" ]; then
    printf 'off'
  else
    printf 'on%s' "${CACHE_MAX:+ (disk max $CACHE_MAX)}"
  fi
}

show_cache() {
  local json cache max ram
  json=$(mtplx settings get --port "$PORT" --json 2>/dev/null || true)
  [ -n "$json" ] || return 0
  cache=$(printf '%s' "$json" | awk -F'"' '/"ssd_session_cache":/ {print $4; exit}')
  [ -n "$cache" ] || return 0
  ram=$(printf '%s' "$json" | awk -F'"' '/"ram_session_cache_max_size":/ {print $4; exit}')
  if [ "$cache" = "off" ]; then
    echo "  Session cache: off${ram:+, RAM bank $ram}"
  else
    max=$(printf '%s' "$json" | awk -F'"' '/"ssd_session_cache_max_size":/ {print $4; exit}')
    echo "  Session cache: on${max:+ (disk max $max)}${ram:+, RAM bank $ram}"
  fi
}

cmd="${1:-start}"
shift || true

cache_spec=""
if [ "$cmd" != "${cmd#session-cache=}" ]; then
  cache_spec="${cmd#session-cache=}"
  cmd=start
fi
if [ "$cmd" != "${cmd#parallel=}" ]; then
  parallel_spec="${cmd#parallel=}"
  cmd=start
fi
for arg in "$@"; do
  case "$arg" in
    session-cache=*) cache_spec="${arg#*=}" ;;
    parallel=*) parallel_spec="${arg#*=}" ;;
    *) echo "Unknown argument: $arg" >&2; usage; exit 2 ;;
  esac
done
[ -n "$cache_spec" ] && parse_cache "$cache_spec"
[ -n "${parallel_spec:-}" ] && parse_parallel "$parallel_spec"

CACHE_ARGS=(--ssd-session-cache "$CACHE_MODE")
if [ -n "$CACHE_MAX" ]; then
  CACHE_ARGS+=(--ssd-session-cache-max-size "$CACHE_MAX")
fi

case "$cmd" in
  start)
    if is_up; then
      echo "$NAME is already running on port $PORT."
      echo "  Model: $PACK"
      show_cache
      echo "To change session-cache, stop it first: $(basename "$0") stop"
      exit 0
    fi
    command -v mtplx >/dev/null || { echo "mtplx not found in PATH" >&2; exit 1; }
    [ -d "$MODEL" ] || { echo "Model not found: $MODEL" >&2; exit 1; }
    for f in config.json tokenizer.json model.safetensors.index.json mtplx_runtime.json mtp.safetensors ngram-table.safetensors; do
      [ -f "$MODEL/$f" ] || {
        echo "Model is incomplete: missing $f (download still running?)" >&2
        exit 1
      }
    done
    if compgen -G "$MODEL/*.incomplete" >/dev/null; then
      echo "Model is incomplete: download shards are still being written" >&2
      exit 1
    fi
    mkdir -p "$(dirname "$LOG")" "$STATE_DIR"
    echo "Starting $NAME on port $PORT (log: $LOG)..."
    echo "Model: $PACK"
    echo "Repo:  $REPO"
    echo "Session cache: $(cache_label)"
    echo "Parallel: $PARALLEL concurrent"
    echo "$PARALLEL" > "$STATE_FILE"
    MTPLX_SESSION_BANK_MAX_BYTES="$BANK_MAX" nohup mtplx serve \
      --host 127.0.0.1 --port "$PORT" --model "$MODEL" \
      --profile turbo --depth 3 --generation-mode mtp \
      --reasoning auto --reasoning-effort medium \
      --context-window "$CONTEXT_WINDOW" \
      --paged-kv-quantization "$KV_QUANT" \
      "${SCHED_ARGS[@]}" \
      --retrieval-max-resident 2 "${CACHE_ARGS[@]}" \
      --no-stats-footer --yes >>"$LOG" 2>&1 &
    pid=$!
    for _ in $(seq 1 90); do
      if is_up; then
        echo "Ready: http://127.0.0.1:$PORT/v1"
        echo "OpenCode: $OPENCODE_MODEL"
        exit 0
      fi
      if ! kill -0 "$pid" 2>/dev/null; then
        echo "Server exited during startup. Last lines of $LOG:" >&2
        tail -n 20 "$LOG" >&2
        exit 1
      fi
      sleep 2
    done
    echo "Timed out waiting for $NAME. See $LOG" >&2
    exit 1
    ;;
  stop)
    if is_up; then
      mtplx stop --port "$PORT"
    else
      echo "$NAME is not running."
    fi
    rm -f "$STATE_FILE"
    ;;
  status)
    if is_up; then
      echo "$NAME: running on port $PORT"
      echo "  Model: $PACK"
      echo "  Repo:  $REPO"
      echo "  ID:    $MODEL_ID"
      pid=$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t | head -1 || true)
      if [ -n "${pid:-}" ]; then
        rss=$(ps -o rss= -p "$pid" | awk '{printf "%.1f GB", $1/1048576}')
        fp=$(footprint -p "$pid" 2>/dev/null | awk '/phys_footprint:/ {print $2" "$3; exit}')
        echo "  pid $pid, RSS $rss${fp:+, footprint $fp}"
      fi
      show_cache
      echo "  Parallel: $(cat "$STATE_FILE" 2>/dev/null || echo "unknown (started outside this script)") concurrent"
      echo "  OpenCode: $OPENCODE_MODEL"
    else
      echo "$NAME: not running (port $PORT, $PACK)"
    fi
    ;;
  *)
    usage
    exit 2
    ;;
esac
