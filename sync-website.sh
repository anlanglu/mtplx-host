#!/bin/zsh
# Keep the served site in sync with GitHub.
#
# The server serves straight from its working trees, so source edits made on
# any other machine only take effect here once these checkouts match
# origin/main. Hard-reset rather than plain `pull`: on this machine the
# working-tree copies of these files are treated as disposable (stats.html
# is regenerated below; status.json is gitignored and untouched). If you
# hand-edit files directly on the server, this wipes those edits within one
# interval — edit GitHub and let this script sync instead.
set -e
for r in "$HOME/repos/timeshare-website" "$HOME/repos/mtplx-host"; do
  git -C "$r" fetch --quiet origin
  git -C "$r" checkout --quiet main 2>/dev/null \
    || git -C "$r" checkout --quiet -B main origin/main
  git -C "$r" reset --quiet --hard origin/main
done
# Regenerate the stats dashboard so its behaviour comes from the pulled
# generator (generating last keeps the output consistent with the code).
python3 "$HOME/repos/mtplx-host/generate_dashboard.py"
