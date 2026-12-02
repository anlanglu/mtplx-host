#!/usr/bin/env bash
# Start/stop an MTPLX model daemon.
#
# All five model launchers (9B, 27B, 35B, Inkling, Flash-Next) used to be
# near-identical scripts that differed only in configuration. They now share
# this one script; the per-model settings live in model-config/<model>.conf.
#
# Usage: mtplx-serve.sh <model> [start|stop|status]
#                       [session-cache=off|on|<GB>]
#                       [parallel=off|agent|throughput]
#
#   <model>             9b | 27b | 35b | inkling | flashnext
#   session-cache=off   disable the on-disk KV prefix cache (default)
#   session-cache=on    enable it with MTPLX's automatic disk budget
#   session-cache=16    enable it capped at 16 GB (disk and RAM bank)
#
#   parallel=N          N concurrent decodes, 1-16 (default: per model)
#   parallel=agent      alias for 4
#   parallel=throughput alias for 8
#   parallel=off        alias for 1; serialize, one decode at a time
#
# A bare "session-cache=..." or "parallel=..." implies "start".
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="$SCRIPT_DIR/model-config"

usage() {
  local models
  models=$(ls "$CONFIG_DIR" 2>/dev/null | sed 's/\.conf$//' | tr '\n' ' ')
  echo "Usage: $(basename "${BASH_SOURCE[0]}") <model> [start|stop|status] [session-cache=off|on|<GB>] [parallel=off|agent|throughput]" >&2
  echo "  <model>             one of: $models" >&2
  echo "  session-cache=off   disable the on-disk KV prefix cache (default)" >&2
  echo "  session-cache=on    enable it with MTPLX's automatic disk budget" >&2
  echo "  session-cache=16    enable it capped at 16 GB (disk and RAM bank)" >&2
  echo "  parallel=N          N concurrent decodes, 1-16 (default: per model)" >&2
  echo "  parallel=agent      alias for 4" >&2
  echo "  parallel=throughput alias for 8" >&2
  echo "  parallel=off        alias for 1; serialize, one decode at a time" >&2
  echo "  A bare 'session-cache=...' or 'parallel=...' implies 'start'." >&2
}

# Settings a conf file must provide (see model-config/*.conf):
#   NAME, PACK, PORT, MODEL_ID, PROVIDER, DEFAULT_BANK, CONTEXT_WINDOW,
#   KV_QUANT, PARALLEL, SCHED_MODE, PROFILE, DEPTH
# Optional settings, defaulted here so a conf file can omit them:
#   CHAT_TEMPLATE   --chat-template-profile to pass to mtplx serve
#   CHECK_FILES     space-separated files that must exist under MODEL_PATH
#   CHECK_DOWNLOAD  1 = also refuse to start while *.incomplete shards exist
CHAT_TEMPLATE=""
CHECK_FILES=""
CHECK_DOWNLOAD=0
#   ENGINE          mtplx (default) or sushi (the beamivalice/sushi server,
#                   needed by Sushi-native checkpoints mtplx cannot load)
ENGINE=mtplx

MODEL="${1:-}"
shift || true

if [ -z "$MODEL" ]; then
  echo "Missing model name." >&2
  usage
  exit 2
fi

CONFIG="$CONFIG_DIR/$MODEL.conf"
if [ ! -f "$CONFIG" ]; then
  echo "Unknown model '$MODEL'." >&2
  usage
  exit 2
fi
# shellcheck source=/dev/null
source "$CONFIG"

# A new conf file that forgets a required setting should fail loudly rather
# than start a half-configured daemon.
for var in NAME PACK PORT MODEL_ID PROVIDER DEFAULT_BANK CONTEXT_WINDOW \
           KV_QUANT PARALLEL SCHED_MODE PROFILE DEPTH; do
  if [ -z "${!var:-}" ]; then
    echo "Config $CONFIG does not set $var" >&2
    exit 1
  fi
done

# Default org is the Youssofal MTPLX packs. A conf that points at a raw
# checkpoint from another publisher sets MODEL_ORG to that org, so Repo and
# the on-disk dir reflect it (e.g. yomie4343's Flash-Next Sushi build).
MODEL_ORG="${MODEL_ORG:-Youssofal}"
REPO="$MODEL_ORG/$PACK"
MODEL_PATH="$HOME/.mtplx/models/$MODEL_ORG--$PACK"
LOG="$HOME/.mtplx/logs/mtplx-$MODEL.log"
OPENCODE_MODEL="$PROVIDER/$MODEL_ID"
STATE_DIR="$HOME/.mtplx/run"
STATE_FILE="$STATE_DIR/mtplx-$MODEL.mode"

CACHE_MODE=off
CACHE_MAX=""
BANK_MAX="$DEFAULT_BANK"

# Session-cache handling is identical for every model: "off" disables the
# on-disk KV prefix cache, "on" lets MTPLX pick the budget, and a number
# caps it (which also caps the RAM bank).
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

# Decode width follows the requested number; the scheduler mode comes from
# the conf file, because not every architecture supports batched decoding.
apply_parallel() {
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
    SCHED_ARGS=(--scheduler-mode "$SCHED_MODE" --batching-preset "$preset" \
                --max-active-requests "$n" --decode-batch-max "$n")
  fi
}

SCHED_ARGS=()
apply_parallel "$PARALLEL"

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

# Sushi lists its model on /v1/models while it is still loading weights, so
# for that engine "up" means the model state is "ready".
is_up() {
  if [ "$ENGINE" = sushi ]; then
    curl -fsS -m 2 "http://127.0.0.1:$PORT/v1/models" 2>/dev/null \
      | grep -q '"state":"ready"'
  else
    curl -fsS -m 2 "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1
  fi
}

port_pid() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | head -1 || true; }

cmd="${1:-start}"
shift || true

cache_spec=""
parallel_spec=""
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
if [ -n "$cache_spec" ]; then parse_cache "$cache_spec"; fi
if [ -n "${parallel_spec:-}" ]; then apply_parallel "$parallel_spec"; fi

CACHE_ARGS=(--ssd-session-cache "$CACHE_MODE")
if [ -n "$CACHE_MAX" ]; then
  CACHE_ARGS+=(--ssd-session-cache-max-size "$CACHE_MAX")
fi

# The full command line for mtplx serve, assembled from the conf settings.
SERVE_ARGS=(--host 127.0.0.1 --port "$PORT" --model "$MODEL_PATH"
            --profile "$PROFILE" --depth "$DEPTH" --generation-mode mtp
            --reasoning auto --reasoning-effort medium
            --context-window "$CONTEXT_WINDOW"
            --paged-kv-quantization "$KV_QUANT")
if [ -n "$CHAT_TEMPLATE" ]; then
  SERVE_ARGS+=(--chat-template-profile "$CHAT_TEMPLATE")
fi
SERVE_ARGS+=("${SCHED_ARGS[@]}" --retrieval-max-resident 2 "${CACHE_ARGS[@]}"
             --no-stats-footer --yes)

case "$cmd" in
  start)
    if is_up; then
      echo "$NAME is already running on port $PORT."
      echo "  Model: $PACK"
      show_cache
      echo "To change session-cache, stop it first: $(basename "${BASH_SOURCE[0]}") $MODEL stop"
      exit 0
    fi
    if [ "$ENGINE" = sushi ]; then
      export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
      command -v sushi >/dev/null || { echo "sushi not found in PATH (brew install beamivalice/tap/sushi)" >&2; exit 1; }
      # Something (e.g. a half-loaded earlier start) already owns the port.
      [ -z "$(port_pid)" ] || { echo "Port $PORT is busy but $NAME is not ready (still loading?)" >&2; exit 1; }
    else
      command -v mtplx >/dev/null || { echo "mtplx not found in PATH" >&2; exit 1; }
    fi
    [ -d "$MODEL_PATH" ] || { echo "Model not found: $MODEL_PATH" >&2; exit 1; }
    for f in $CHECK_FILES; do
      [ -f "$MODEL_PATH/$f" ] || {
        echo "Model is incomplete: missing $f (download still running?)" >&2
        exit 1
      }
    done
    if [ "$CHECK_DOWNLOAD" = 1 ] && compgen -G "$MODEL_PATH/*.incomplete" >/dev/null; then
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
    if [ "$ENGINE" = sushi ]; then
      # VISION=no in the conf serves text only (saves ~1 GB); otherwise load
      # the vision tower (--vision is required on SSD-streamed loads).
      case "${VISION:-yes}" in
        no|false|0|off) SUSHI_VISION_FLAG=--no-vision ;;
        *) SUSHI_VISION_FLAG=--vision ;;
      esac
      nohup sushi serve --model "$MODEL_PATH" --host 127.0.0.1 --port "$PORT" \
        $SUSHI_VISION_FLAG --ctx-size "$CONTEXT_WINDOW" --kv-quant 8 \
        --max-concurrent "$PARALLEL" >>"$LOG" 2>&1 &
      tries=140   # loading ~60 GB of weights; stay under the router's 300 s
    else
      MTPLX_SESSION_BANK_MAX_BYTES="$BANK_MAX" nohup mtplx serve \
        "${SERVE_ARGS[@]}" >>"$LOG" 2>&1 &
      tries=90
    fi
    pid=$!
    for _ in $(seq 1 "$tries"); do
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
    if [ "$ENGINE" = sushi ]; then
      pid=$(port_pid)
      if [ -n "$pid" ]; then
        kill "$pid"
        for _ in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
        echo "Stopped the Sushi server on port $PORT (pid $pid)."
      else
        echo "$NAME is not running."
      fi
    elif is_up; then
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
      [ "$ENGINE" = sushi ] || show_cache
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
