#!/usr/bin/env python3
"""Expire the chat prefix cache (~/.mtplx/session-bank) after a fixed age.

The bank stores, per cached conversation prefix, its token ids (which decode
back to the prompt text) and the model's attention state for them. Entries
older than --ttl-hours (default 48, by last access) are deleted. If no entry
is left the blob store is emptied too; with live entries the shared blobs are
kept (they are content-addressed and shared between entries), and the next run
removes them once the last entry referencing them expires.

It also deletes the model servers' generated-reply debug files
(~/.mtplx/metrics/gen/chatcmpl-*.txt, the text of recent answers) older than
the same limit.

Run hourly by launchd (com.anlanglu.mtplx-bank-prune). Safe to run while the
chat servers are up: a missing entry is just a cache miss, and the first
message after it re-reads the conversation (seconds to ~2 minutes for very
long sessions). Use --dry-run to look first.
"""
import argparse
import shutil
import sqlite3
import sys
import time
from pathlib import Path

BANK = Path.home() / ".mtplx" / "session-bank"
GEN = Path.home() / ".mtplx" / "metrics" / "gen"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", default=str(BANK))
    ap.add_argument("--ttl-hours", type=float, default=48.0)
    ap.add_argument("--gen-dir", default=str(GEN))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    bank = Path(a.bank)
    db = bank / "manifest.sqlite"
    cutoff = time.time() - a.ttl_hours * 3600
    gen = Path(a.gen_dir)
    stale = [f for f in gen.glob("chatcmpl-*.txt") if f.stat().st_mtime < cutoff] \
        if gen.is_dir() else []
    print(f"{len(stale)} expired reply files")
    if not a.dry_run:
        for f in stale:
            f.unlink(missing_ok=True)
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
        if left == 0 and old:
            blobs = bank / "blobs"
            if blobs.is_dir():
                shutil.rmtree(blobs, ignore_errors=True)
                blobs.mkdir(mode=0o700)
            con.execute("vacuum")
            print("bank empty: blob store cleared")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
