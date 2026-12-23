#!/usr/bin/env bash
# Start/stop a model daemon (oMLX).
#
# Every model daemon is started by this one script; the per-model settings
# live in model-config/<model>.conf.
#
# Usage: local-ai-serve.sh <model> [start|stop|status] [parallel=off|agent|throughput]
#
#   <model>             qwen48 | qwen4ou8 | glimmer | glimmerou | mistral5u (one per conf)
#
#   parallel=N          N concurrent requests, 1-16 (default: per model)
#   parallel=agent      alias for 4
#   parallel=throughput alias for 8
#   parallel=off        alias for 1; one request at a time
#
# A bare "parallel=..." implies "start".
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="$SCRIPT_DIR/model-config"

usage() {
  local models
  models=$(ls "$CONFIG_DIR" 2>/dev/null | sed 's/\.conf$//' | tr '\n' ' ')
  echo "Usage: $(basename "${BASH_SOURCE[0]}") <model> [start|stop|status] [parallel=off|agent|throughput]" >&2
  echo "  <model>             one of: $models" >&2
  echo "  parallel=N          N concurrent requests, 1-16 (default: per model)" >&2
  echo "  parallel=agent      alias for 4" >&2
  echo "  parallel=throughput alias for 8" >&2
  echo "  parallel=off        alias for 1; one request at a time" >&2
  echo "  A bare 'parallel=...' implies 'start'." >&2
}

# Settings a conf file must provide (see model-config/*.conf):
#   NAME, PACK, PORT, MODEL_ID, PROVIDER, CONTEXT_WINDOW, PARALLEL
# Optional settings, defaulted here so a conf file can omit them:
#   CHECK_FILES     space-separated files that must exist under MODEL_PATH
#   CHECK_DOWNLOAD  1 = also refuse to start while *.incomplete shards exist
CHECK_FILES=""
CHECK_DOWNLOAD=0
#   ENGINE          omlx (the jundot/oMLX server), the only engine since the
#                   MTPLX engine's last model was retired (2026-12-22)
ENGINE=omlx
#   OMLX_MEMORY_GUARD_GB  omlx only: hard ceiling for the memory guard (GB)
OMLX_MEMORY_GUARD_GB=
#   MTP             omlx only: yes|no, multi-token prediction (needs MTP heads
#                   in the pack); unset leaves oMLX's own setting unchanged
MTP=
#   MTP_DRAFTER     omlx only: Hugging Face org/repo of a separate MTP head
#                   (Gemma 4's "-assistant" checkpoints), downloaded to
#                   ~/.local_ai/models/<org>--<repo>; merged into the pack once
MTP_DRAFTER=
#   THINKING        omlx only: yes|no, the chat template's enable_thinking
#                   default (Gemma 4 thinks only when it is on; a request's own
#                   chat_template_kwargs or reasoning_effort "none" still wins);
#                   unset leaves oMLX's own setting unchanged
THINKING=
#   DFLASH          omlx only: yes|no, DFlash speculative decoding with a
#                   separate draft model (oMLX 0.8.8+: Qwen4, Gemma 4, Muse
#                   Glimmer; Glimmer and Gemma speculate for one request at a
#                   time). Not together with MTP=yes. unset leaves it unchanged
DFLASH=
#   DFLASH_DRAFTER  omlx only: Hugging Face org/repo of the DFlash draft model,
#                   downloaded to ~/.local_ai/models/<org>--<repo> (with .sha256);
#                   if it is missing, the model starts without DFlash
DFLASH_DRAFTER=
#   DFLASH_DRAFT_QUANT  omlx only: yes|no, let oMLX quantize a bf16 draft model
#                   to 4-bit at load (oMLX's default is yes); unset = default
DFLASH_DRAFT_QUANT=
#   REASONING_EFFORT  omlx only: the chat template's reasoning_effort default
#                   (Muse Glimmer: low|medium|high|xhigh; its template's own
#                   default is xhigh); a request's reasoning_effort or
#                   chat_template_kwargs still wins; unset leaves it unchanged
REASONING_EFFORT=

# Size cap for oMLX's prompt cache on disk (~/.omlx/cache). Every oMLX model
# shares that folder and one size budget, so this is set here for all of them,
# not per conf: daemons with different caps would trim it to the smallest.
# oMLX's "auto" default let it grow to half the free disk (2.85 TB); at
# 1.38 TB (2026-12-08) each load spent 2.1 s scanning it (0.18 s at 342 GB on
# 12-05). It grew ~300 GB a day, so 1 TB holds about 3 days of conversations.
# oMLX evicts the least recently used blocks, a few per save, but it does not
# save the read time of KV blocks to disk, so after a restart their age is
# when they were written: a conversation started more than ~3 days ago can
# miss once and re-read its prompt in full.
OMLX_SSD_CACHE_MAX_SIZE=1TB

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
for var in NAME PACK PORT MODEL_ID PROVIDER CONTEXT_WINDOW PARALLEL; do
  if [ -z "${!var:-}" ]; then
    echo "Config $CONFIG does not set $var" >&2
    exit 1
  fi
done
if [ "$ENGINE" != omlx ]; then
  echo "Config $CONFIG sets ENGINE=$ENGINE; only omlx is supported" >&2
  exit 1
fi

# MODEL_ORG is the Hugging Face org of the pack, so Repo and the on-disk dir
# reflect it (e.g. mlx-community--Qwen4-35B-A3B-oQ8e-mtp).
MODEL_ORG="${MODEL_ORG:-Youssofal}"
REPO="$MODEL_ORG/$PACK"
MODEL_PATH="$HOME/.local_ai/models/$MODEL_ORG--$PACK"
LOG="$HOME/.local_ai/logs/local-ai-$MODEL.log"
OPENCODE_MODEL="$PROVIDER/$MODEL_ID"
STATE_DIR="$HOME/.local_ai/run"
STATE_FILE="$STATE_DIR/local-ai-$MODEL.mode"

# The number of requests oMLX serves at once (--max-concurrent-requests).
apply_parallel() {
  local spec n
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
}

apply_parallel "$PARALLEL"

# oMLX lists discovered models on /v1/models before their weights are resident, and it keeps a model
# unloaded until the first request unless asked, so for that engine "up"
# means the admin API reports the pack actually loaded.
omlx_loaded() {
  curl -fsS -m 3 "http://127.0.0.1:$PORT/admin/api/models" 2>/dev/null \
    | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
models = data if isinstance(data, list) else (data or {}).get("models") or []
for m in models:
    state = str(m.get("state") or m.get("status") or "").lower()
    if m.get("loaded") or state in ("loaded", "ready", "resident"):
        sys.exit(0)
sys.exit(1)'
}

is_up() { omlx_loaded; }

# oMLX loads models lazily; ask it to load the one pack in its scan dir and
# wait for the answer. The admin load call returns once the weights are
# resident (or at once if the daemon dies), so that answer is the readiness
# event and nothing needs polling. Before it, the daemon has to be listening;
# oMLX gives no signal for that, so check every 0.1 s (a refused local
# connection costs next to nothing). The admin API knows the model by its
# directory name ($PACK), NOT by the model_alias that /v1/models shows (alias
# -> "Model not found"). Its answer goes to the model log.
# Args: server pid, deadline (in $SECONDS). Returns 0 when oMLX says loaded,
# 2 when it refused (the reason is printed to stderr), 1 when the answer is
# unclear (daemon gone, timed out, or "already loading"): the caller then
# checks the model state itself.
omlx_load() {
  local server=$1 deadline=$2 body code
  until curl -fsS -m 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; do
    if ! kill -0 "$server" 2>/dev/null || [ "$SECONDS" -ge "$deadline" ]; then
      echo "[local-ai-serve] daemon never answered /health; no load requested" >>"$LOG"
      return 1
    fi
    sleep 0.1
  done
  echo "[local-ai-serve] loading $PACK" >>"$LOG"
  body=$(mktemp -t local-ai-load)
  # The curl timeout ends at the deadline, so the launcher stays under the
  # router's 300 s limit (never 0: that would mean no timeout at all).
  code=$(curl -sS -m $(( deadline > SECONDS ? deadline - SECONDS : 1 )) \
           -o "$body" -w '%{http_code}' -X POST \
           "http://127.0.0.1:$PORT/admin/api/models/$PACK/load" 2>>"$LOG") || true
  cat "$body" >>"$LOG"
  echo >>"$LOG"
  case "$code" in
    2??) rm -f "$body"; return 0 ;;
    # 404 not found, 500 load error, 507 does not fit in memory (oMLX's
    # admin/routes.py). 409 means a load is already under way: wait for it.
    404|500|507)
      echo "oMLX could not load $PACK (HTTP $code): $(cat "$body")" >&2
      rm -f "$body"; return 2 ;;
  esac
  rm -f "$body"
  return 1
}

# Wait for process $1 to exit, for up to $2 seconds, without polling: macOS's
# kqueue reports a process's exit the moment it happens, for any process, not
# only our own children. Returns 0 once it is gone, 1 if it is still running.
wait_exit() {
  local rc=0
  python3 - "$1" "$2" <<'PY' || rc=$?
import select, sys
pid, timeout = int(sys.argv[1]), float(sys.argv[2])
kq = select.kqueue()
try:
    kq.control([select.kevent(pid, select.KQ_FILTER_PROC,
                              select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                              select.KQ_NOTE_EXIT)], 0)
except ProcessLookupError:
    sys.exit(0)  # already gone
sys.exit(0 if kq.control(None, 1, timeout) else 3)
PY
  case "$rc" in
    0) return 0 ;;
    3) return 1 ;;
  esac
  # The helper itself failed: fall back to checking once a second.
  for _ in $(seq 1 "$2"); do kill -0 "$1" 2>/dev/null || return 0; sleep 1; done
  ! kill -0 "$1" 2>/dev/null
}

# Stop process $1 cleanly: SIGTERM, up to $2 seconds to exit (oMLX needs
# ~1.5 s to save its cache and free 45 GB), then SIGKILL.
stop_pid() {
  kill "$1" 2>/dev/null || return 0
  wait_exit "$1" "$2" && return 0
  kill -9 "$1" 2>/dev/null || true
  wait_exit "$1" 5 || true
}

port_pid() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | head -1 || true; }

cmd="${1:-start}"
shift || true

parallel_spec=""
if [ "$cmd" != "${cmd#parallel=}" ]; then
  parallel_spec="${cmd#parallel=}"
  cmd=start
fi
for arg in "$@"; do
  case "$arg" in
    parallel=*) parallel_spec="${arg#*=}" ;;
    *) echo "Unknown argument: $arg" >&2; usage; exit 2 ;;
  esac
done
if [ -n "${parallel_spec:-}" ]; then apply_parallel "$parallel_spec"; fi


case "$cmd" in
  start)
    if is_up; then
      echo "$NAME is already running on port $PORT."
      echo "  Model: $PACK"
      echo "To change parallel, stop it first: $(basename "${BASH_SOURCE[0]}") $MODEL stop"
      exit 0
    fi
    export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
    command -v omlx >/dev/null || { echo "omlx not found in PATH (brew tap jundot/omlx https://github.com/jundot/omlx && brew install jundot/omlx/omlx --with-custom-kernel)" >&2; exit 1; }
    # Something (e.g. a half-loaded earlier start) already owns the port.
    [ -z "$(port_pid)" ] || { echo "Port $PORT is busy but $NAME is not ready (still loading?)" >&2; exit 1; }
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
    echo "Parallel: $PARALLEL concurrent"
    echo "$PARALLEL" > "$STATE_FILE"
    # oMLX scans a model *directory* and may host several models at once;
    # give it a scan dir holding exactly this pack, so one daemon == one
    # model and the router's per-model start/stop lifecycle still holds.
    OMLX_SCAN_DIR="$HOME/.local_ai/omlx-models/$MODEL"
    mkdir -p "$OMLX_SCAN_DIR"
    [ -e "$OMLX_SCAN_DIR/$PACK" ] || ln -s "$MODEL_PATH" "$OMLX_SCAN_DIR/$PACK"
    # The router forwards the *client's* key to engines; oMLX would reject
    # it as its own. Loopback bind + these two settings makes oMLX accept
    # requests without an engine key, which is what loopback needs.
    python3 - <<'PY' || true
import json, os, pathlib
p = pathlib.Path(os.environ["HOME"]) / ".omlx" / "settings.json"
try:
    s = json.loads(p.read_text())
    if not isinstance(s, dict):
        s = {}
except Exception:
    s = {}
changed = False
# oMLX keeps these under "auth"; at the top level they are ignored and its
# admin API (used below to load the model and check readiness) answers
# "Admin authentication required".
auth = s.get("auth")
if not isinstance(auth, dict):
    auth = s["auth"] = {}
for k in ("skip_api_key_verification", "allow_unauthenticated_inference"):
    if not auth.get(k):
        auth[k] = True
        changed = True
if changed:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(s, indent=2) + "\n")
PY
    # Per-model oMLX settings (~/.omlx/model_settings.json):
    #  - model_alias = MODEL_ID: oMLX only answers to the alias or the pack
    #    directory name, while the router forwards the client's model id
    #    (MODEL_ID) unchanged; without the alias every request fails with
    #    "Model 'local-ai-...' not found. Available models: <pack>".
    #  - trust_remote_code (conf TRUST_REMOTE_CODE=yes): packs that ship
    #    their own tokenizer / chat-template code (Qwen4) fail to load
    #    otherwise ("contains custom code which must be executed"). Opt in
    #    per conf, after reading the code in the pack.
    #  - mtp_enabled (conf MTP=yes|no): multi-token prediction. oMLX leaves
    #    it off unless asked, even for packs that ship MTP heads (the
    #    "-mtp" Qwen4 builds). Written both ways so the conf, not a toggle
    #    once flipped in oMLX's admin page, decides; unset leaves it alone.
    #  - enable_thinking (conf THINKING=yes|no): the template's thinking
    #    default. Gemma 4's template renders an empty thought block unless
    #    enable_thinking is true, and no client sends it (2026-12-17, owner:
    #    "turn on thinking"). oMLX merges it below the request's own kwargs.
    # Gemma 4 keeps its MTP head in a separate "-assistant" checkpoint (conf
    # MTP_DRAFTER). oMLX's own combine step (the one its oQ export runs)
    # merges it into the pack once: model-mtp.safetensors under
    # language_model.mtp.* plus text_config.mtp_assistant_config, after
    # which mtp_enabled runs it through the batched MTP path. It needs
    # oMLX's Python (mlx), not the system one. If the merge can't happen,
    # MTP is switched off for this start rather than failing the load.
    OMLX_MTP_EFF="${MTP:-}"
    if [ "$OMLX_MTP_EFF" = yes ] && [ -n "$MTP_DRAFTER" ] && [ ! -f "$MODEL_PATH/model-mtp.safetensors" ]; then
      DRAFTER_PATH="$HOME/.local_ai/models/${MTP_DRAFTER/\//--}"
      OMLX_BIN="$(command -v omlx || true)"
      OMLX_PY="${OMLX_BIN%/bin/omlx}/opt/omlx/libexec/bin/python3"
      if [ ! -f "$DRAFTER_PATH/config.json" ] || [ ! -f "$DRAFTER_PATH/.sha256" ]; then
        echo "MTP drafter $MTP_DRAFTER is not downloaded ($DRAFTER_PATH); serving without MTP" >&2
        OMLX_MTP_EFF=no
      elif [ ! -x "$OMLX_PY" ]; then
        echo "oMLX's Python not found ($OMLX_PY); serving without MTP" >&2
        OMLX_MTP_EFF=no
      elif "$OMLX_PY" -c 'import sys; from omlx.oq import combine_gemma4_assistant_mtp as c; c(sys.argv[1], sys.argv[2])' \
          "$MODEL_PATH" "$DRAFTER_PATH" >>"$LOG" 2>&1; then
        echo "Merged the MTP drafter $MTP_DRAFTER into $PACK"
      else
        rm -f "$MODEL_PATH/model-mtp.safetensors"
        echo "Could not merge the MTP drafter $MTP_DRAFTER (see $LOG); serving without MTP" >&2
        OMLX_MTP_EFF=no
      fi
    fi
    # DFlash (conf DFLASH / DFLASH_DRAFTER): oMLX loads the draft model from
    # dflash_draft_model, a local folder here (never a Hub download at
    # load). A missing draft means this start goes without DFlash, as with
    # MTP_DRAFTER above.
    OMLX_DFLASH_EFF="${DFLASH:-}"
    OMLX_DFLASH_DRAFT=""
    if [ "$OMLX_DFLASH_EFF" = yes ]; then
      if [ -z "$DFLASH_DRAFTER" ]; then
        echo "DFLASH=yes needs DFLASH_DRAFTER; serving without DFlash" >&2
        OMLX_DFLASH_EFF=no
      else
        OMLX_DFLASH_DRAFT="$HOME/.local_ai/models/${DFLASH_DRAFTER/\//--}"
        if [ ! -f "$OMLX_DFLASH_DRAFT/config.json" ] || [ ! -f "$OMLX_DFLASH_DRAFT/.sha256" ]; then
          echo "DFlash drafter $DFLASH_DRAFTER is not downloaded ($OMLX_DFLASH_DRAFT); serving without DFlash" >&2
          OMLX_DFLASH_EFF=no
          OMLX_DFLASH_DRAFT=""
        fi
      fi
    fi
    OMLX_MODEL_ID="$PACK" OMLX_ALIAS="$MODEL_ID" OMLX_TRUST="${TRUST_REMOTE_CODE:-no}" \
    OMLX_MTP="$OMLX_MTP_EFF" OMLX_THINKING="${THINKING:-}" \
    OMLX_DFLASH="$OMLX_DFLASH_EFF" OMLX_DFLASH_DRAFT="$OMLX_DFLASH_DRAFT" \
    OMLX_DFLASH_QUANT="${DFLASH_DRAFT_QUANT:-}" OMLX_EFFORT="${REASONING_EFFORT:-}" python3 - <<'PY' || true
import json, os, pathlib, sys
p = pathlib.Path(os.environ["HOME"]) / ".omlx" / "model_settings.json"
try:
    d = json.loads(p.read_text())
except Exception:
    d = {}
models = d.setdefault("models", {})
m = models.setdefault(os.environ["OMLX_MODEL_ID"], {})
changed = False
if m.get("model_alias") != os.environ["OMLX_ALIAS"]:
    m["model_alias"] = os.environ["OMLX_ALIAS"]
    changed = True
if os.environ["OMLX_TRUST"] == "yes" and not m.get("trust_remote_code"):
    m["trust_remote_code"] = True
    changed = True
mtp = {"yes": True, "no": False}.get(os.environ["OMLX_MTP"])
if mtp is None and os.environ["OMLX_MTP"]:
    print(f"MTP={os.environ['OMLX_MTP']!r} ignored: use yes or no", file=sys.stderr)
if mtp is not None and m.get("mtp_enabled") is not mtp:
    m["mtp_enabled"] = mtp
    changed = True
think = {"yes": True, "no": False}.get(os.environ["OMLX_THINKING"])
if think is None and os.environ["OMLX_THINKING"]:
    print(f"THINKING={os.environ['OMLX_THINKING']!r} ignored: use yes or no", file=sys.stderr)
if think is not None and m.get("enable_thinking") is not think:
    m["enable_thinking"] = think
    changed = True
dflash = {"yes": True, "no": False}.get(os.environ["OMLX_DFLASH"])
if dflash is None and os.environ["OMLX_DFLASH"]:
    print(f"DFLASH={os.environ['OMLX_DFLASH']!r} ignored: use yes or no", file=sys.stderr)
if dflash is not None and m.get("dflash_enabled") is not dflash:
    m["dflash_enabled"] = dflash
    changed = True
draft = os.environ["OMLX_DFLASH_DRAFT"]
if dflash and draft and m.get("dflash_draft_model") != draft:
    m["dflash_draft_model"] = draft
    changed = True
quant = {"yes": True, "no": False}.get(os.environ["OMLX_DFLASH_QUANT"])
if quant is None and os.environ["OMLX_DFLASH_QUANT"]:
    print(f"DFLASH_DRAFT_QUANT={os.environ['OMLX_DFLASH_QUANT']!r} ignored: use yes or no", file=sys.stderr)
if quant is not None and m.get("dflash_draft_quant_enabled") is not quant:
    m["dflash_draft_quant_enabled"] = quant
    changed = True
effort = os.environ["OMLX_EFFORT"]
if effort:
    ct = m.get("chat_template_kwargs")
    if not isinstance(ct, dict):
        ct = {}
    if ct.get("reasoning_effort") != effort:
        ct["reasoning_effort"] = effort
        m["chat_template_kwargs"] = ct
        changed = True
if changed:
    d.setdefault("version", 3)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".local_ai.tmp")
    tmp.write_text(json.dumps(d, indent=2) + "\n")
    tmp.replace(p)
PY
    nohup omlx serve --model-dir "$OMLX_SCAN_DIR" --host 127.0.0.1 --port "$PORT" \
      --headless --max-concurrent-requests "$PARALLEL" \
      --paged-ssd-cache-max-size "$OMLX_SSD_CACHE_MAX_SIZE" \
      ${OMLX_MEMORY_GUARD_GB:+--memory-guard-gb "$OMLX_MEMORY_GUARD_GB"} \
      >>"$LOG" 2>&1 &
    wait_s=270   # stay under the router's 300 s launcher timeout
    pid=$!
    deadline=$((SECONDS + wait_s))
    # Load the weights now, so they are resident before the router sends
    # traffic, and wait for oMLX's answer (see omlx_load).
    load_rc=0
    omlx_load "$pid" "$deadline" || load_rc=$?
    if [ "$load_rc" = 2 ]; then
      stop_pid "$pid" 10
      exit 1
    fi
    while :; do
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
      [ "$SECONDS" -lt "$deadline" ] || break
      # Only reached when oMLX's load answer was unclear.
      sleep 0.5
    done
    echo "Timed out waiting for $NAME. See $LOG" >&2
    # The router counts a failed start as stopped and frees its memory, so
    # do not leave a daemon behind: it would hold that memory unaccounted
    # and keep the port busy for the next start. 10 s keeps the launcher
    # under the router's 300 s.
    stop_pid "$pid" 10
    exit 1
    ;;
  stop)
    # oMLX is a plain daemon: kill whoever owns the port. The check is
    # port-based so a daemon whose model got memory-evicted is still
    # stopped cleanly.
    pid=$(port_pid)
    if [ -n "$pid" ]; then
      stop_pid "$pid" 30
      echo "Stopped the oMLX server on port $PORT (pid $pid)."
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
