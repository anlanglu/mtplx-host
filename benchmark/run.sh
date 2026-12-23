#!/usr/bin/env bash
# Repeatable host benchmark: run it on a new machine, read the table, apply.
#
#   benchmark/run.sh                 # chat models only, full ladder (hours)
#   benchmark/run.sh quick           # 1k-64k ladder, no concurrency: sanity check on a new host
#   benchmark/run.sh 9b,27b          # only these confs
#   benchmark/run.sh media           # 3D jobs (add `video` for the slow one; --image PNG for 3D)
#   benchmark/run.sh comfy           # S.'s 21 ComfyUI workflows (cross-benchmark; see comfy/README.md)
#   benchmark/run.sh fit             # just recompute recommendations from stored results
#   benchmark/run.sh apply           # same, and rewrite model-config/*.conf
#
# Results go to benchmark/results/<chip>-<RAM>GB/, so a new machine never
# overwrites the old one's numbers.
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local_ai/bin:/opt/homebrew/bin:$PATH"
case "${1:-all}" in
  fit)   exec python3 fit.py ;;
  apply) exec python3 fit.py --apply ;;
  media) shift; exec python3 media.py "$@" ;;
  comfy) shift; exec python3 comfy/comfy_bench.py "$@" ;;
  quick) python3 driver.py all --rungs 1000,8000,32000,64000 --no-concurrency ;;
  *)     python3 driver.py "${1:-all}" "${@:2}" ;;
esac
python3 fit.py
