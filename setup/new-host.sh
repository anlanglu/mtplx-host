#!/bin/bash
# Set up this Mac as a Local AI host. Guide: setup/README.md
#
# This part only makes sure the Xcode command line tools and Homebrew are there (both may ask
# for your password), then hands over to newhost.py, which does everything else. Safe to re-run.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.local_ai/logs"

case " $* " in *" --check "*|*" export "*|*" move "*|*" -h "*|*" --help "*) light=1 ;; *) light=0 ;; esac

if [ "$(uname -m)" != arm64 ]; then
  echo "This needs an Apple Silicon Mac." >&2; exit 1
fi

if ! xcode-select -p >/dev/null 2>&1; then
  if [ "$light" = 1 ]; then
    echo "The Xcode command line tools are missing; run without --check to install them." >&2; exit 1
  fi
  echo "Installing the Xcode command line tools: a window opens, click Install."
  xcode-select --install || true
  until xcode-select -p >/dev/null 2>&1; do sleep 10; done
fi

if [ ! -x /opt/homebrew/bin/brew ] && [ "$light" = 0 ]; then
  echo "Installing Homebrew (it asks for your password)."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
fi

exec /usr/bin/python3 "$HERE/newhost.py" "$@"
