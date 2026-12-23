#!/bin/bash
# Point everything at a new public host URL (after a move to a new Mac or tailnet).
#
#   setup/set-host-url.sh https://mtplx-host.tailXXXX.ts.net          change, commit, show the diff
#   setup/set-host-url.sh https://mtplx-host.tailXXXX.ts.net --push   ...and push all three repos
#
# The current URL is recorded in setup/HOST_URL. Every file in local-ai-host, local-ai-client and
# timeshare-website that mentions its host name is rewritten. The client installers take the URL
# as an argument, so no client release is needed; the website goes live when pushed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPOS="$(cd "$HERE/../.." && pwd)"
NEW="${1:-}"; PUSH="${2:-}"
case "$NEW" in https://*) ;; *) echo "usage: $0 https://<host>.<tailnet>.ts.net [--push]" >&2; exit 2 ;; esac
NEW="${NEW%/}"
OLD="$(tr -d '[:space:]' < "$HERE/HOST_URL")"
[ "$OLD" = "$NEW" ] && { echo "already $NEW"; exit 0; }
old_host="${OLD#https://}"; new_host="${NEW#https://}"
echo "$OLD -> $NEW"
for r in local-ai-host local-ai-client timeshare-website; do
  d="$REPOS/$r"
  [ -d "$d/.git" ] || { echo "  $r: not found at $d, skipped"; continue; }
  files=$(git -C "$d" grep -l -F "$old_host" -- . ':!benchmark/results' 2>/dev/null || true)
  if [ "$r" = local-ai-host ]; then files="$files"$'\n'"setup/HOST_URL"; fi
  files=$(printf '%s\n' "$files" | sed '/^$/d' | sort -u)
  [ -z "$files" ] && { echo "  $r: nothing to change"; continue; }
  while IFS= read -r f; do
    if [ "$f" = setup/HOST_URL ]; then echo "$NEW" > "$d/$f"; continue; fi
    old_re=$(printf '%s' "$old_host" | sed 's/[.]/\\./g')
    sed -i '' "s#$old_re#$new_host#g" "$d/$f"
  done <<< "$files"
  git -C "$d" add -A -- $files
  git -C "$d" commit -q -m "Point at the new host: $new_host"
  echo "  $r:"; git -C "$d" show --stat --format= HEAD | sed 's/^/    /'
  if [ "$PUSH" = --push ]; then git -C "$d" push -q && echo "    pushed"; fi
done
[ "$PUSH" = --push ] || echo "Committed, not pushed. Push each repo (or re-run with --push) to publish."
