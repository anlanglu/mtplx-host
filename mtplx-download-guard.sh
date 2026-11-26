#!/usr/bin/env bash
# Keep the Flash-Next download alive independently of OpenCode.
#
# Started once under launchd (launchctl submit), this loop:
#   - exits when the pack is complete
#   - otherwise resumes `mtplx pull` whenever no pull is running
#
# It is safe to run alongside the pull that is already in progress: it only
# sleeps while that process is alive.
set -u

PACK="Qwen3.8-Flash-Next-MTPLX-Bare-Speed"
REPO="Youssofal/$PACK"
MODEL="$HOME/.mtplx/models/Youssofal--$PACK"
LOG="$HOME/.mtplx/logs/download-flashnext.log"
GUARD_LOG="$HOME/.mtplx/logs/download-guard.log"
MTPLX="$HOME/.mtplx/bin/mtplx"

mkdir -p "$(dirname "$LOG")"

log() { echo "$(date '+%F %T') $*" >>"$GUARD_LOG"; }

complete() {
  for f in config.json tokenizer.json model.safetensors.index.json \
           mtplx_runtime.json mtp.safetensors ngram-table.safetensors; do
    [ -f "$MODEL/$f" ] || return 1
  done
  if compgen -G "$MODEL/*.incomplete" >/dev/null; then
    return 1
  fi
  return 0
}

log "guard started (pid $$)"

while :; do
  if complete; then
    log "download complete; exiting"
    exit 0
  fi

  if pgrep -f "mtplx pull $REPO" >/dev/null; then
    sleep 30
    continue
  fi

  log "no pull running; starting/resuming"
  "$MTPLX" pull "$REPO" --download-backend auto --progress-json >>"$LOG" 2>&1
  log "pull exited with status $?; checking again"
  sleep 10
done
