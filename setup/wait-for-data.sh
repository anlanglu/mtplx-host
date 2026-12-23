#!/bin/bash
# launchd wrapper for the services that read model files. When setup put big folders on an
# external drive (~/.local_ai/storage.json), wait up to 10 minutes after login for the drive to
# mount, then start the service. Without that file, or once everything is there, it just starts.
f="$HOME/.local_ai/storage.json"
if [ -f "$f" ]; then
  for i in $(seq 1 120); do
    missing=$(/usr/bin/python3 -c '
import json, os, sys
d = json.load(open(sys.argv[1]))
print(" ".join(p for p in d.values() if not os.path.isdir(p)))' "$f" 2>/dev/null)
    [ -z "$missing" ] && break
    [ $((i % 6)) = 1 ] && echo "$(date '+%F %T') waiting for the data drive: $missing"
    sleep 5
  done
  [ -n "$missing" ] && echo "$(date '+%F %T') data drive still missing, starting anyway: $missing"
fi
exec "$@"
