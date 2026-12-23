#!/usr/bin/env python3
"""Expire the chat prefix cache (~/.local_ai/session-bank) after a fixed age.

The bank stores, per cached conversation prefix, its token ids (which decode
back to the prompt text) and the model's attention state for them. Entries
older than --ttl-hours (default 48, by last access) are deleted. Blobs are
content-addressed and shared between entries: one is deleted when it was last
written before the cutoff and no remaining entry's files mention its name (it
used to be only when no entry at all was left, so a daily user's old blobs
stayed forever: audit 2026-12-11, J4). A blob written during the run is never
old enough, so an entry saved meanwhile keeps its blobs (J10).

It also deletes the model servers' generated-reply debug files
(~/.local_ai/metrics/gen/chatcmpl-*.txt, the text of recent answers) older than
the same limit.

And it applies the same limit to oMLX's prompt cache (~/.omlx/cache, the Qwen4
models): every file there (KV blocks, GDN sidecars, boundary snapshots, vision
features; all .safetensors) last written more than --ttl-hours ago is deleted.
oMLX itself only caps the cache by size (1 TB, oldest first, about 3 days of
conversations), so without this the cache kept conversations past the 48 hours
the Privacy page promises (fixed 2026-12-09). oMLX rewrites a sidecar's time
when it reads it but not a block's, so a block goes 48 hours after it was saved
even if a conversation still uses it; that conversation just re-reads that part
once and saves it again. Deleting is safe with the daemons running: oMLX treats
a missing file as a cache miss and drops its index entry (load_block,
prefix_cache's "use valid prefix", the vision and snapshot loaders), the same
path its own size cap takes.

Run hourly by launchd (com.anlanglu.local-ai-bank-prune). Safe to run while the
chat servers are up: a missing entry is just a cache miss, and the first
message after it re-reads the conversation (seconds to ~2 minutes for very
long sessions). Use --dry-run to look first.
"""
import argparse
import os
import shutil
import stat
import sqlite3
import sys
import time
from pathlib import Path

BANK = Path.home() / ".local_ai" / "session-bank"
GEN = Path.home() / ".local_ai" / "metrics" / "gen"
OMLX_CACHE = Path.home() / ".omlx" / "cache"


def prune_omlx(root, cutoff, dry_run):
    """Delete regular files under root last modified before cutoff.
    Returns (deleted files, deleted bytes, kept files)."""
    deleted = size = kept = 0
    if not root.is_dir():
        return deleted, size, kept
    for dirpath, _dirs, files in os.walk(str(root), followlinks=False):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue                     # oMLX evicted it meanwhile
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_mtime >= cutoff:
                kept += 1
                continue
            deleted += 1
            size += st.st_size
            if not dry_run:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
    return deleted, size, kept


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", default=str(BANK))
    ap.add_argument("--ttl-hours", type=float, default=48.0)
    ap.add_argument("--gen-dir", default=str(GEN))
    ap.add_argument("--omlx-cache", default=str(OMLX_CACHE))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    bank = Path(a.bank)
    db = bank / "manifest.sqlite"
    cutoff = time.time() - a.ttl_hours * 3600
    gen = Path(a.gen_dir)
    stale = []
    for f in (gen.glob("chatcmpl-*.txt") if gen.is_dir() else []):
        try:
            if f.stat().st_mtime < cutoff:
                stale.append(f)
        except FileNotFoundError:            # removed meanwhile: one file never stops the run (J11)
            pass
    print(f"{len(stale)} expired reply files")
    if not a.dry_run:
        for f in stale:
            f.unlink(missing_ok=True)
    n, size, kept = prune_omlx(Path(a.omlx_cache), cutoff, a.dry_run)
    print(f"oMLX cache: {n} expired files ({size / 1e9:.1f} GB){' (dry run)' if a.dry_run else ''}, "
          f"{kept} kept")
    if not db.exists():
        print("no bank at", bank)
        return 0
    con = sqlite3.connect(str(db), timeout=30)
    try:
        old = con.execute("select entry_id, entry_dir from entries where last_access_s < ?",
                          (cutoff,)).fetchall()
        left = con.execute("select count(*) from entries where last_access_s >= ?",
                           (cutoff,)).fetchone()[0]
        print(f"{len(old)} expired entries, {left} kept (ttl {a.ttl_hours} h)")
        if a.dry_run:
            return 0
        for entry_id, entry_dir in old:
            p = (bank / entry_dir).resolve()
            if bank.resolve() in p.parents:
                shutil.rmtree(p, ignore_errors=True)
            con.execute("delete from entries where entry_id = ?", (entry_id,))
        con.commit()
        live_dirs = [bank / d for (d,) in con.execute(
            "select entry_dir from entries where last_access_s >= ?", (cutoff,)).fetchall()]
        n, size = prune_blobs(bank / "blobs", live_dirs, cutoff)
        print(f"{n} unreferenced old blobs deleted ({size / 1e9:.1f} GB)")
        if old:
            con.execute("vacuum")
    finally:
        con.close()
    return 0


def prune_blobs(blobs, live_dirs, cutoff):
    """Delete blobs last written before cutoff that no live entry's files mention."""
    old = {}
    if not blobs.is_dir():
        return 0, 0
    for dirpath, _dirs, files in os.walk(str(blobs), followlinks=False):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                old[path] = (name.split(".")[0].encode(), st.st_size)
    if not old:
        return 0, 0
    wanted = set()
    stems = {stem for stem, _ in old.values() if len(stem) >= 8}
    for d in live_dirs:
        for dirpath, _dirs, files in os.walk(str(d), followlinks=False):
            for name in files:
                try:
                    with open(os.path.join(dirpath, name), "rb") as fh:
                        data = fh.read(64 << 20)
                except OSError:
                    continue
                wanted.update(s for s in stems if s in data)
                if len(wanted) == len(stems):
                    break
    n = size = 0
    for path, (stem, sz) in old.items():
        if stem in wanted or len(stem) < 8:      # referenced, or a name too short to search for
            continue
        try:
            os.unlink(path)
            n += 1
            size += sz
        except FileNotFoundError:
            pass
    return n, size


if __name__ == "__main__":
    sys.exit(main())
