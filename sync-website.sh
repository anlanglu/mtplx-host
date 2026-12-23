#!/bin/zsh
# Keep the served site in sync with GitHub.
#
# Design: stats.html is hand-written, committed formatting that renders
# stats.json at load time; generate_dashboard.py only produces stats.json
# (generated data, untracked). Nothing here ever commits generated output,
# so refreshes don't churn git history.
#
# The server serves straight from its working trees, so source edits made on
# any other machine only take effect here once these checkouts match
# origin/main. Hard-reset rather than plain `pull`: on this machine the
# working-tree copies of tracked files are treated as disposable (status.json
# and stats.json are gitignored and untouched by the reset). If you
# hand-edit files directly on the server, this wipes those edits within one
# interval — edit GitHub and let this script sync instead.
set -e
# local-ai-client is served as /local-ai-install/ (the installers people download from the
# host); it was missing from this list and sat on an old commit.
for r in "$HOME/repos/timeshare-website" "$HOME/repos/local-ai-host" "$HOME/repos/local-ai-client"; do
  git -C "$r" fetch --quiet origin
  git -C "$r" checkout --quiet main 2>/dev/null \
    || git -C "$r" checkout --quiet -B main origin/main
  git -C "$r" reset --quiet --hard origin/main
done
# Regenerate stats.json from the pulled generator (generator last: keeps the
# served data consistent with the code that produced it).
python3 "$HOME/repos/local-ai-host/generate_dashboard.py"
