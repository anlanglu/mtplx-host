#!/usr/bin/env python3
"""
local-ai-video-service.py — host-side video generation for Local AI.

Serves the MiniMax H3-Video model (via the minimax-h3-mlx CLI in
~/.local_ai/h3-video-mlx) as a small JSON job API (as the image service served
H3-Image until it was retired on 2026-12-19) — clients submit a job, poll, and
download the MP4 when it is ready. H3-Video is a 33B joint video+audio
diffusion transformer: a 5-second clip takes roughly 9 minutes per
denoising step on an M3 Ultra (somewhat faster on M5) and there is no
sparse-attention release, so jobs are long and the queue is deliberately
small. The default is 5 s at 8 steps (~1.5-2.5 h); 15 s clips take
order-of-magnitude longer and are capped by --max-duration and the job
timeout.

    POST /v1/jobs                 -> {job_id, status, position, seed}
    GET  /v1/jobs/<id>            -> status (and position while queued)
    GET  /v1/jobs/<id>/video      -> video/mp4 when done
    GET  /v1/jobs/<id>/frame      -> first-frame PNG when done (if extracted)
    GET  /health                  -> {status: "ok", ready: bool,
                                      keyframe_ready: bool, queue: N,
                                      running: id|null}

Every job gets a seed — the caller's, or a fresh random one at submit time —
and the seed is echoed on submit and on every status read, so a clip can be
reproduced by resubmitting with the same seed.

Jobs that are still running keep a "running" status with a queue position;
if the service restarts mid-job the job is re-queued (only while it is
younger than --adopt-fresh-hours), otherwise it fails as "expired".

A job may set "preview": true to render a DRAFT at roughly half the canvas
(DRAFT_SIZES below): ~15-30 min instead of hours, draft-grade by design —
it is for approving motion, composition and identity-in-motion before
committing a full render, not for final quality.

API keys are the same as the router's: Authorization: Bearer <key>, checked
against the sha256 hashes in ~/.local_ai/router-keys.json plus the admin key in
~/.local_ai/router.key. A job's MP4 is only served to the key that submitted
it: it is sealed to that key (local_ai_vault), so the admin key sees the job's
status but cannot open the clip.

The service is stdlib-only and must be run from the host that has the
minimax-h3-mlx clone, its venv, and the downloaded weights. On the Local AI
host it is kept running by the launchd job com.anlanglu.local-ai-video and
exposed to the tailnet with
`tailscale serve --set-path /video http://127.0.0.1:8005`.

H3-Video (and the port) are under the MiniMax Community License: check you
may use generated video in your region, keep attribution if you redistribute
results, and do not use it to improve other video models.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from local_ai_access import may_use
import local_ai_vault as vault
from local_ai_lease import MemoryLease, wait_flock

log = logging.getLogger("local-ai-video")

HOME = Path.home()
KEY_PREFIX = "mtr_"

DEFAULT_REPO = HOME / ".local_ai" / "h3-video-mlx"
DEFAULT_VENV = HOME / ".local_ai" / "h3-video-mlx" / ".venv"
DEFAULT_MODEL = HOME / ".local_ai" / "h3-video-mlx" / "checkpoints"
DEFAULT_OUT = HOME / ".local_ai" / "h3-video-mlx" / "service-out"
KEYS_FILE = HOME / ".local_ai" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".local_ai" / "router.key"

# Single host-wide lock so an H3-Image job and an H3-Video job never run at
# the same time: their working sets (~46 GB + ~85 GB) do not fit together
# in 128 GB of unified memory, and thrashing would stall both queues.
MLX_LOCK_FILE = HOME / ".local_ai" / "mlx-generation.lock"
LOCK_WAIT_TIMEOUT_S = 10 * 3600

JOB_ID_PREFIX = "h3vjob_"
MIN_DURATION, MAX_DURATION = 5, 15        # seconds; 5 is the shortest clip
MIN_STEPS, MAX_STEPS = 4, 12              # keep worst-case wall-clock bounded
# Memory the router reserves for one video job (weights ~85 GB + working set).
LEASE_GB = 92.0
GENERATION_TIMEOUT_S = 6 * 3600           # infeasible configs are rejected
                                          # at submit; see estimated_runtime_s
# Canvas options keyed as "<w>x<h>" and passed straight to the CLI's
# --aspect, which resolves the ratio onto H3's 768-pixel-short-edge canvas
# (16x9 -> 1344x768, 9x16 -> 768x1344, 1x1 -> 768x768, ...). Deviating
# from those shapes is off-distribution, so nothing else is offered.
CANVAS_OPTIONS = {
    "16x9": (16, 9),
    "9x16": (9, 16),
    "1x1": (1, 1),
    "4x3": (4, 3),
    "3x4": (3, 4),
}
MAX_KEYFRAME_BYTES = 16 * 1024 * 1024     # per keyframe image, decoded

# "preview" (draft) renders: the same pipeline at roughly half the trained
# canvas's short edge, which cuts token cost per step to a quarter to a
# third — a ~15-30 min preview instead of a hours-long commitment. Quality
# is deliberately draft-grade (H3 is trained for a 768-px short edge; see
# the port's README); a preview is for checking motion, gait, composition
# and identity drift before paying for the full render, not final
# sharpness. Keyed like CANVAS_OPTIONS; (width, height), multiples of 32.
DRAFT_SIZES = {
    "16x9": (672, 384),
    "9x16": (384, 672),
    "1x1": (416, 416),
    "4x3": (512, 384),
    "3x4": (384, 512),
}

SEED_LIMIT = 2 ** 32          # the CLI's seed range; requests wrap into it

# Pausing for chat (2026-12-15, the owner's choice: a chat must not wait behind a running video).
# The engine saves its progress after every step (patches/minimax-h3-mlx-pause.patch, --state).
# The lease is pausable: when a chat is queued and cannot fit, the router asks for the memory
# back, and the service stops the engine, releases the lease, queues a new one (which waits
# while chat is going, like any media lease) and runs the same command again, which carries on
# from the last saved step. A run granted over a chat (it had waited its turn) finishes at least
# one step before it may be paused again, so a video always gets done.
PAUSE_EXIT = 75                  # the engine stopped after a step because it was asked (SIGUSR1)
# A pause waits for the step in flight when it should end within this long (nothing is lost);
# otherwise the engine is stopped at once and that step is done again later.
PAUSE_FINISH_STEP_S = 20.0
PAUSE_KILL_AFTER_S = 15.0        # SIGTERM, then SIGKILL after this
STATE_DIR = "resume"             # in the job's folder; deleted when the job ends
STEP_RE = re.compile(r"^\s*step (\d+)/(\d+)\s+([0-9.]+)s")
RESUME_RE = re.compile(r"^resuming at step (\d+)/(\d+)")


class EngineRun:
    """One run of the engine: its process, the tail of its output, and how far it is."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.tail: deque = deque(maxlen=80)
        self.phase = "loading"          # loading | steps | decoding
        self.done = 0                   # steps saved so far (carried over ones included)
        self.total = 0
        self.steps_here = 0             # steps finished in this run
        self.step_s = 0.0               # how long the last one took
        self.step_end = 0.0             # when it ended (monotonic)
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True, name="video-engine-out")
        self.reader.start()

    def _read(self) -> None:
        try:
            for line in self.proc.stdout:
                self._line(line.rstrip("\n"))
        except (OSError, ValueError):
            pass

    def _line(self, line: str) -> None:
        with self.lock:
            self.tail.append(line)
            m = STEP_RE.match(line)
            if m:
                self.done, self.total = int(m.group(1)), int(m.group(2))
                self.steps_here += 1
                self.step_s = float(m.group(3))
                self.step_end = time.monotonic()
                self.phase = "steps"
                return
            m = RESUME_RE.match(line)
            if m:
                self.done, self.total = int(m.group(1)), int(m.group(2))
            elif line.startswith("decoding"):
                self.phase = "decoding"

    def progress(self) -> tuple[int, int]:
        with self.lock:
            return self.done, self.total

    def pausable(self, forced: bool) -> bool:
        """May the run be stopped now? Not while it decodes (its last minutes), and after a
        grant over a chat not before it has finished a step."""
        with self.lock:
            if self.phase == "decoding":
                return False
            return not forced or self.steps_here > 0

    def stop(self) -> None:
        """Stop for a chat: let the step in flight finish if it ends soon (and is not the last),
        else stop at once; the next run redoes that step from the last saved one."""
        with self.lock:
            left = None
            if self.phase == "steps" and self.step_s > 0 and self.done + 1 < self.total:
                left = self.step_s - (time.monotonic() - self.step_end)
        if left is not None and left <= PAUSE_FINISH_STEP_S:
            try:
                self.proc.send_signal(signal.SIGUSR1)
                self.proc.wait(timeout=max(0.0, left) + PAUSE_FINISH_STEP_S)
                return
            except (subprocess.TimeoutExpired, OSError):
                pass
        self.kill()

    def kill(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=PAUSE_KILL_AFTER_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        except OSError:
            pass

    def output(self) -> str:
        with self.lock:
            return "\n".join(self.tail)


# ---------------------------------------------------------------------------
# API keys (same two layers as local-ai-router.py: hashed remote keys + an
# admin key; both live outside the repo and are never logged).
# ---------------------------------------------------------------------------

def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(24)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def ensure_admin_key() -> str:
    try:
        key = ADMIN_KEY_FILE.read_text().strip()
        if key:
            return key
    except OSError:
        pass
    key = new_key()
    ADMIN_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    ADMIN_KEY_FILE.write_text(key + "\n")
    os.chmod(ADMIN_KEY_FILE, 0o600)
    return key


def load_keys() -> dict[str, dict]:
    try:
        data = json.loads(KEYS_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    keys = data.get("keys") if isinstance(data, dict) else None
    return keys if isinstance(keys, dict) else {}


class KeyStore:
    """Named remote keys, re-read when the file changes (no restart needed)."""

    def __init__(self, admin: str) -> None:
        self.admin = admin
        self._mtime = -1.0
        self._keys: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _reload(self) -> None:
        try:
            mtime = KEYS_FILE.stat().st_mtime
        except OSError:
            mtime = -1.0
        if mtime == self._mtime:
            return
        self._keys = load_keys()
        self._mtime = mtime

    def lookup(self, presented: str) -> str | None:
        """Return the key's name, or None. Constant-time on the hash."""
        if not presented:
            return None
        if self.admin and hmac.compare_digest(presented, self.admin):
            return "admin"
        digest = hash_key(presented)
        with self._lock:
            self._reload()
            for name, meta in self._keys.items():
                stored = str(meta.get("hash", ""))
                if stored and hmac.compare_digest(digest, stored):
                    return name
        return None


# ---------------------------------------------------------------------------
# Job queue
# ---------------------------------------------------------------------------
# One worker thread pops job ids from a FIFO deque and runs the CLI. Every
# job lives on disk under <out>/<job_id>/ with job.json (status etc) and
# output.mp4 (+ output.wav if audio was produced), so a service restart
# does not lose finished work and queued jobs can be re-adopted (only if
# still fresh).

STATUSES = ("queued", "running", "done", "failed")


class JobStore:
    def __init__(
        self,
        out: Path,
        repo: Path,
        venv: Path,
        model: Path,
        max_queue: int,
        retention_h: float,
        adopt_fresh_h: float,
    ) -> None:
        self.out = out
        self.repo = repo
        self.venv = venv
        self.model = model
        self.max_queue = max_queue
        self.retention_s = retention_h * 3600
        self.adopt_fresh_s = adopt_fresh_h * 3600
        self.lock = threading.Condition()
        self._served: dict[str, int] = {}   # key -> turn it was last served
        self._serve_n = 0
        self._keys: dict[str, str] = {}     # job id -> key name (cache)
        self.queue: list[str] = []          # job ids awaiting a worker slot
        self.running_id: str | None = None

    # -- persistence -------------------------------------------------------

    def job_dir(self, job_id: str) -> Path:
        # a job id from a URL: never ".." or a path (review Q18)
        if not job_id or job_id.startswith(".") or "/" in job_id or "\\" in job_id:
            raise ValueError(f"not a job id: {job_id!r}")
        return self.out / job_id

    def load(self, job_id: str) -> dict | None:
        try:
            data = json.loads((self.job_dir(job_id) / "job.json").read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("status") not in STATUSES:
            return None
        return data

    def store(self, data: dict) -> None:
        d = self.job_dir(data["job_id"])
        d.mkdir(parents=True, exist_ok=True)
        data = vault.on_store(d, data)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n")
        tmp.replace(d / "job.json")

    def adopt(self) -> None:
        """Recover queue state from disk at startup."""
        self.out.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for d in sorted(self.out.iterdir()):
            if not (d / "job.json").exists():
                continue
            data = self.load(d.name)
            if data is None:
                continue
            if self._expired(data, now):
                shutil.rmtree(d, ignore_errors=True)
                continue
            status = data["status"]
            if status in ("queued", "running"):
                if now - float(data.get("created", 0)) > self.adopt_fresh_s:
                    data["status"] = "failed"
                    data["error"] = "job expired (service restarted)"
                    self.store(data)
                    continue
                data["status"] = "queued"
                self.store(data)
                with self.lock:
                    if d.name not in self.queue:
                        self.queue.append(d.name)
                log.info("re-queued job %s from disk", d.name)

    def _expired(self, data: dict, now: float) -> bool:
        """Finished jobs: 48 h after finishing or 1 h after download (see
        local_ai_vault). Jobs without a finish stamp (older, or still queued or
        running): the old created-time retention."""
        if data.get("finished") is not None:
            return vault.expired(data, now)
        return now - float(data.get("created", 0)) > self.retention_s

    def prune(self) -> None:
        """Drop job dirs older than the retention window."""
        now = time.time()
        with self.lock:                      # never a job that is queued or running (review Q16)
            live = set(self.queue)
            if self.running_id:
                live.add(self.running_id)
        for d in self.out.iterdir():
            if not d.is_dir() or d.name in live:
                continue
            try:
                data = json.loads((d / "job.json").read_text())
            except (OSError, json.JSONDecodeError):
                shutil.rmtree(d, ignore_errors=True)
                continue
            if self._expired(data, now):
                shutil.rmtree(d, ignore_errors=True)
                log.info("pruned job dir %s", d.name)
            elif data.get("pub") and data.get("status") in vault.TERMINAL \
                    and vault.has_plaintext(d):
                vault.seal_dir(d, data["pub"])

    # -- queue state -------------------------------------------------------

    def _key_of(self, job_id: str) -> str:
        k = self._keys.get(job_id)
        if k is None:
            k = str((self.load(job_id) or {}).get("key") or "")
            self._keys[job_id] = k
        return k

    def order(self) -> list[str]:
        """Queued job ids in the order they will run (caller holds lock).

        The key served longest ago goes next; queue order breaks ties, so a
        single key stays first-in-first-out.
        """
        pending = list(self.queue)
        served = dict(self._served)
        n = self._serve_n
        out: list[str] = []
        while pending:
            best = min(pending, key=lambda j: served.get(self._key_of(j), 0))
            pending.remove(best)
            n += 1
            served[self._key_of(best)] = n
            out.append(best)
        return out

    def key_depth(self, key: str) -> int:
        """Jobs this key has waiting or running (caller holds lock)."""
        n = sum(1 for j in self.queue if self._key_of(j) == key)
        if self.running_id and str((self.load(self.running_id) or {}).get("key") or "") == key:
            n += 1
        return n

    def position(self, job_id: str) -> int | None:
        with self.lock:
            if job_id in self.queue:
                return self.order().index(job_id)
            if self.running_id == job_id:
                return 0
            return None

    def enqueue(self, job_id: str) -> None:
        with self.lock:
            if job_id not in self.queue:
                self.queue.append(job_id)
            self.lock.notify_all()

    def depth(self) -> int:
        with self.lock:
            return len(self.queue) + (1 if self.running_id else 0)

    def next_job(self) -> str | None:
        """Block until a job is available; claim it as running."""
        with self.lock:
            while True:
                while self.queue and self.running_id is None:
                    nxt = self.order()[0]
                    self.queue.remove(nxt)
                    self._serve_n += 1
                    self._served[self._key_of(nxt)] = self._serve_n
                    self._keys.pop(nxt, None)
                    self.running_id = nxt
                    return self.running_id
                if self.running_id is None:
                    self.lock.wait(2.0)

    def finish(self) -> None:
        with self.lock:
            self.running_id = None
            self.lock.notify_all()

    # -- execution ---------------------------------------------------------

    def preflight(self) -> str | None:
        if not (self.repo / "scripts" / "generate.py").exists():
            return (
                f"generate.py not found under {self.repo}; "
                "clone minimax-h3-mlx or run the host setup from the README"
            )
        if not (self.venv / "bin" / "python3").exists():
            return f"venv not found at {self.venv}"
        # Real weights must be on disk: the 8-bit transformer shards plus the
        # FL2VA encoder/VAE weights. *.incomplete files (hf download still
        # in flight) keep us at ready: false so jobs are not accepted
        # against partial checkpoints.
        dit = self.model / "dit-8bit"
        if not any(dit.glob("model-*.safetensors")):
            return f"8-bit transformer weights missing under {dit}"
        if any(dit.glob("**/*.incomplete")):
            return f"transformer weight download still in progress under {dit}"
        fl2va = self.model / "FL2VA"
        if not (fl2va / "model_index.json").exists():
            return f"model weights not found at {fl2va}"
        # video_vae keeps its weights under source/ (CompVis-style layout the
        # port reproduces), the other two sit directly in the part dir, so
        # match weights anywhere below the part dir.
        for part in ("text_encoder", "video_vae", "audio_vae"):
            part_dir = fl2va / part
            if not any(part_dir.glob("**/*.safetensors")):
                return f"{part} weights missing under {part_dir}"
            if any(part_dir.glob("**/*.incomplete")):
                return f"{part} weight download still in progress under {part_dir}"
        return None

    def keyframe_preflight(self) -> str | None:
        """Extra prerequisites for keyframed (fl2va) jobs only.

        Text-to-video never touches the Qwen3-VL processor; keyframed runs
        encode their image through it. That needs the processor config dir
        beside the FL2VA parts (the gated upstream release hides it under
        FL2VA/processor — easy to miss when fetching the parts by hand), a
        venv that can import torch (transformers loads the processor's
        video subcomponent through torch even though generation stays on
        MLX), and the keyframe fixes from patches/minimax-h3-mlx-keyframe-
        fixes.patch applied to the port (not yet fixed upstream).
        """
        processor = self.model / "FL2VA" / "processor"
        if not (processor / "preprocessor_config.json").exists():
            return (
                f"keyframe processor files missing under {processor}; fetch "
                f"them with `hf download MiniMaxAI/MiniMax-H3 --include "
                f"'FL2VA/processor/*' --local-dir {self.model}`"
            )
        if not any((self.venv / "lib").glob(
                "python*/site-packages/torch/__init__.py")):
            return (
                "the video venv needs torch + torchvision for keyframe "
                "encoding: .venv/bin/pip install torch torchvision"
            )
        try:
            src = (self.repo / "minimax_h3_mlx" / "text_encoder.py").read_text()
        except OSError:
            src = ""
        if "Scatter the compacted vision rows" not in src:
            return (
                f"the port at {self.repo} is missing the keyframe encoding "
                "fixes; re-apply patches/minimax-h3-mlx-keyframe-fixes.patch "
                "(a `git pull` overwrites them until upstream merges)"
            )
        return None

    def _keyframe_path(self, job_id: str) -> Path | None:
        return self.job_dir(job_id) / "keyframe.png"

    def _acquire_mlx_lock(self, job_id: str) -> object | None:
        """Take the host-wide MLX lock, waiting up to LOCK_WAIT_TIMEOUT_S (woken as soon as
        it is free: local_ai_lease.wait_flock). Returns the open lock file (caller must release),
        or None on timeout."""
        return wait_flock(MLX_LOCK_FILE, LOCK_WAIT_TIMEOUT_S, f"job {job_id}")

    def run(self, data: dict) -> None:
        """Run one generation in a serialised worker; caller owns the slot."""
        job_id = data["job_id"]
        d = self.job_dir(job_id)
        out_path = d / "output.mp4"

        def fail(msg: str) -> None:
            log.warning("job %s failed: %s", job_id, msg)
            data["status"] = "failed"
            data["error"] = msg[-2000:]
            self.store(data)

        aspect = CANVAS_OPTIONS.get(
            data.get("canvas", "16x9"), CANVAS_OPTIONS["16x9"],
        )
        args = [
            str(self.venv / "bin" / "python3"), "-u",
            str(self.repo / "scripts" / "generate.py"),
            str(data["prompt"]),
            "-o", str(out_path),
            "-c", str(self.model / "FL2VA"),
            "-t", str(self.model / "dit-8bit"),
            "-d", str(data.get("duration", 5)),
            "-s", str(data.get("steps", 8)),
            "--aspect", str(aspect[0]), str(aspect[1]),
        ]
        if data.get("preview"):
            draft = DRAFT_SIZES.get(data.get("canvas", "16x9"))
            if draft:
                args += ["--width", str(draft[0]), "--height", str(draft[1])]
        if isinstance(data.get("seed"), int):
            args += ["--seed", str(data["seed"])]
        if data.get("keyframe"):
            kf = self._keyframe_path(job_id)
            if kf and kf.exists():
                args += ["--image", str(kf), "--anchor",
                         data.get("keyframe_anchor", "first")]

        lock = self._acquire_mlx_lock(job_id)
        if lock is None:
            fail("timed out waiting for the MLX lock (another generation "
                 f"held it for over {LOCK_WAIT_TIMEOUT_S // 3600} h)")
            return

        state_dir = d / STATE_DIR
        resumable = self.engine_can_pause()
        if resumable:
            args += ["--state", str(state_dir)]
        try:
            outcome, detail = self._generate(job_id, data, args, resumable)
        finally:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except OSError:
                pass
            # the saved rows come from the person's prompt: never kept past the job (a service
            # restart mid-job skips this, so the job carries on when it is re-queued)
            shutil.rmtree(state_dir, ignore_errors=True)
        for k in ("paused", "progress"):
            data.pop(k, None)
        if outcome != "ok":
            fail(detail)
            return
        if not out_path.exists():
            fail("generate.py finished without writing a file")
            return
        # First-frame still PNG so a vision-capable chat model can check a
        # clip cheaply instead of the whole MP4. Best-effort: a missing
        # frame never fails the job.
        frame_ok = False
        ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        try:
            fr = subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error", "-i", str(out_path),
                 "-frames:v", "1", str(d / "frame.png")],
                capture_output=True, timeout=60,
            )
            frame_ok = fr.returncode == 0 and (d / "frame.png").exists()
            if not frame_ok:
                log.info("job %s: first-frame extraction failed: %s",
                         job_id, (fr.stderr or b"")[-200:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.info("job %s: first-frame extraction skipped: %s",
                     job_id, exc)
        data["frame"] = frame_ok
        data["status"] = "done"
        data.pop("error", None)
        self.store(data)
        log.info("job %s: done (%s, %.1fs)", job_id, out_path,
                 time.time() - float(data.get("created", time.time())))

    def engine_can_pause(self) -> bool:
        """The engine saves its progress (patches/minimax-h3-mlx-pause.patch is applied)."""
        return (self.repo / "minimax_h3_mlx" / "resume.py").exists()

    def _generate(self, job_id: str, data: dict, args: list, resumable: bool) -> tuple[str, str]:
        """Run the engine to the end, pausing whenever a chat needs the memory (only if
        ``resumable``). Returns ("ok", "") or ("failed", why)."""
        ran_s, pauses = 0.0, 0
        while True:
            lease = MemoryLease("video", LEASE_GB, pausable=resumable)
            asked = threading.Event()
            lease.on_release_request = asked.set
            if not lease.acquire():
                return "failed", ("timed out waiting for the router to free memory for video "
                                  "generation")
            if pauses:
                data["paused"] = False
                self.store(data)
                log.info("job %s: memory is back after pause %d; carrying on", job_id, pauses)
            else:
                log.info("job %s: running generation (%s, %s s, %s steps%s)",
                         job_id, data.get("canvas", "16x9"), data.get("duration", 5),
                         data.get("steps", 8),
                         ", keyframe" if data.get("keyframe") else "")
            started = time.monotonic()
            try:
                outcome, detail = self._engine_once(job_id, data, args, lease, asked,
                                                    GENERATION_TIMEOUT_S - ran_s, resumable)
            finally:
                lease.release()
            ran_s += time.monotonic() - started
            if outcome != "paused":
                return outcome, detail
            pauses += 1
            data["pauses"] = pauses
            data["paused"] = True
            self.store(data)

    def _engine_once(self, job_id: str, data: dict, args: list, lease: MemoryLease,
                     asked: threading.Event, budget_s: float,
                     resumable: bool) -> tuple[str, str]:
        """One run of the engine under one lease: ("ok" | "paused" | "failed", why)."""
        try:
            proc = subprocess.Popen(args, env={**os.environ}, cwd=str(self.repo), text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as exc:
            return "failed", f"could not run generate.py: {exc}"
        eng = EngineRun(proc)
        deadline = time.monotonic() + max(0.0, budget_s)
        said, shown = None, None
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                asked.wait(0.5)                  # wakes at once when a chat needs the memory
                if time.monotonic() > deadline:
                    eng.kill()
                    return "failed", f"generation timed out after {GENERATION_TIMEOUT_S}s"
                done, total = eng.progress()
                if total and (done, total) != shown:
                    shown = (done, total)
                    data["progress"] = {"done": done, "total": total}
                    self.store(data)
                if not resumable:
                    continue
                ok = eng.pausable(lease.forced)
                if ok != said:
                    lease.set_pausable(ok)
                    said = ok
                if asked.is_set():
                    asked.clear()
                    if ok:
                        log.info("job %s: a chat needs the memory; pausing at step %d/%d",
                                 job_id, done, total)
                        eng.stop()
                        eng.reader.join(5)
                        log.info("job %s: paused with %d/%d steps saved", job_id,
                                 *eng.progress())
                        return "paused", ""
        finally:
            if proc.poll() is None:          # anything unexpected: never leave it running
                eng.kill()
        eng.reader.join(5)
        if rc == PAUSE_EXIT:
            return "paused", ""
        if rc != 0:
            tail = eng.output().strip() or "no output"
            return "failed", f"generate.py exited {rc}: {tail[-1500:]}"
        return "ok", ""

    def worker(self) -> None:
        """One job at a time, for ever: nothing a job does (a full disk while recording its
        status included) may end this thread, or every later job waits for good while /health
        still says ok (audit 2026-12-11, M5)."""
        while True:
            job_id = None
            try:
                job_id = self.next_job()
                data = self.load(job_id)
                if data is None or data.get("status") != "queued":
                    continue
                data["status"] = "running"
                self.store(data)
                self.run(data)
            except Exception:  # noqa: BLE001 — keep the worker alive
                log.exception("job %s: unexpected worker error", job_id)
                try:
                    cur = self.load(job_id) if job_id else None
                    if cur and cur.get("status") not in ("cancelled", "done", "failed"):
                        cur["status"] = "failed"
                        cur["error"] = "internal service error"
                        self.store(cur)
                except Exception:  # noqa: BLE001
                    log.exception("job %s: could not record the failure", job_id)
                time.sleep(1.0)
            finally:
                if job_id is not None:
                    self.finish()


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


def clamp(value: object, low: int, high: int, fallback: int) -> int:
    raw = value if isinstance(value, int) and not isinstance(value, bool) else fallback
    return min(high, max(low, raw))


# Measured wall-clock per denoising step on this host (h3-video-mlx
# README): ~8.8 min for a 5 s clip, ~62.4 min for 15 s at 1344x768.
# Interpolated linearly between those points; used to reject job configs
# that mathematically cannot finish inside GENERATION_TIMEOUT_S instead of
# burning hours proving it. Smaller canvases run a bit faster, so the
# estimate is deliberately conservative.
def estimated_runtime_s(duration_s: int, steps: int) -> float:
    per_step_min = 8.8 + (duration_s - 5) * (62.4 - 8.8) / 10.0
    return steps * per_step_min * 60.0


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: JobStore
    key_store: KeyStore
    require_auth: bool = True
    max_body: int = 64 * 1024 * 1024

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    # -- auth -------------------------------------------------------------

    def _bearer(self) -> str:
        raw = self.headers.get("Authorization") or ""
        if raw[:7].lower() == "bearer ":
            return raw[7:].strip()
        return (self.headers.get("x-api-key") or "").strip()

    def _pub(self) -> str | None:
        """Public half of the caller's vault key (stored with the job)."""
        return vault.pub_for(self._bearer()) if self.require_auth else None

    def _authorize(self) -> bool:
        """Identify the caller. Sets self.client_key; 401s and returns False."""
        if not self.require_auth:
            self.client_key = "no-auth"
            return True
        name = self.key_store.lookup(self._bearer())
        if name is None:
            self._error(
                401,
                "missing or invalid API key; send Authorization: Bearer <key>",
                "unauthorized",
            )
            return False
        self.client_key = name
        return True

    # -- helpers ----------------------------------------------------------

    def _json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _error(self, code: int, message: str, kind: str = "video_error") -> None:
        self._json(code, {"error": {"message": message, "type": kind}})

    def _read_body(self) -> bytes | None:
        """Read the request body with a hard cap; returns None on error."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, "bad Content-Length")
            return None
        if length <= 0:
            self._error(400, "empty request body")
            return None
        if length > self.max_body:
            self._error(413, f"request body exceeds {self.max_body // 1024 // 1024} MB")
            return None
        try:
            return self.rfile.read(length)
        except OSError:
            self._error(400, "could not read request body")
            return None

    # -- routes -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        try:
            self._do_get()
        except Exception as exc:  # noqa: BLE001 — always an answer, never a dropped connection
            log.exception("GET %s failed", self.path.split("?")[0][:80])
            try:
                self._error(500, f"the service could not do that ({type(exc).__name__})", "server_error")
            except Exception:  # noqa: BLE001 — the reply had already started
                pass

    def _do_get(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            with self.store.lock:
                self._json(200, {
                    "status": "ok",
                    "ready": self.store.preflight() is None,
                    "keyframe_ready": self.store.keyframe_preflight() is None,
                    **vault.status(),
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
                })
            return
        if not self._authorize():
            return

        parts = path.split("/")
        # /v1/jobs/<id> and /v1/jobs/<id>/video
        if len(parts) in (4, 5) and parts[1] == "v1" and parts[2] == "jobs":
            job_id = parts[3]
            data = self.store.load(job_id)
            if data is None:
                self._error(404, "unknown job id", "not_found")
                return
            owner = data.get("key")
            if self.client_key not in (owner, "admin"):
                self._error(403, "this job belongs to another key", "forbidden")
                return

            if len(parts) == 5 and parts[4] == "video":
                raw, why = (vault.read_artifact(
                    self.store.job_dir(job_id), "output.mp4", self._bearer())
                    if data.get("status") == "done" else (None, "missing"))
                if why == "denied":
                    self._error(403, "this result is sealed to the key that "
                                "created it; only that key can open it",
                                "forbidden")
                    return
                if raw is None:
                    self._error(409, f"job is {data.get('status')}, no video yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                if self.client_key == owner:
                    vault.mark_downloaded(self.store, job_id)
                self.close_connection = True
                return

            if len(parts) == 5 and parts[4] == "frame":
                raw, why = (vault.read_artifact(
                    self.store.job_dir(job_id), "frame.png", self._bearer())
                    if data.get("status") == "done" else (None, "missing"))
                if why == "denied":
                    self._error(403, "this result is sealed to the key that "
                                "created it; only that key can open it",
                                "forbidden")
                    return
                if raw is None:
                    self._error(409, "no first-frame PNG for this job")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                # The frame is a convenience copy; downloading it does not
                # count as the video being fetched for retention purposes.
                self.close_connection = True
                return

            out = {
                "job_id": job_id,
                "status": data.get("status"),
                "created": data.get("created"),
                "duration": data.get("duration"),
                "steps": data.get("steps"),
                "canvas": data.get("canvas"),
                "seed": data.get("seed"),
                "preview": bool(data.get("preview")),
            }
            if data.get("status") == "done" and data.get("frame"):
                out["frame"] = True
            if data.get("status") in ("queued", "running"):
                pos = self.store.position(job_id)
                if pos is not None:
                    out["position"] = pos
            if data.get("status") == "running":
                if data.get("progress"):
                    out["progress"] = data["progress"]      # {"done": steps saved, "total"}
                if data.get("pauses"):
                    out["pauses"] = data["pauses"]          # times it stepped aside for a chat
                    out["paused"] = bool(data.get("paused"))  # waiting for memory now
            if data.get("error"):
                out["error"] = data["error"]
            self._json(200, out)
            return

        if path == "/v1/queue":
            with self.store.lock:
                now = time.time()
                ids = ([self.store.running_id] if self.store.running_id else []) \
                    + self.store.order()
                jobs = []
                for jid in ids:
                    d = self.store.load(jid) or {}
                    jobs.append({
                        "status": "running" if jid == self.store.running_id else "queued",
                        "key": d.get("key") if self.client_key == "admin" else None,
                        "age_s": round(now - float(d.get("created", now))),
                    })
                self._json(200, {
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
                    "max_queue": self.store.max_queue,
                    "jobs": jobs,
                })
            return

        self._error(404, "unknown path", "not_found")

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._do_post()
        except Exception as exc:  # noqa: BLE001 — always an answer, never a dropped connection
            log.exception("POST %s failed", self.path.split("?")[0][:80])
            try:
                self._error(500, f"the service could not do that ({type(exc).__name__})", "server_error")
            except Exception:  # noqa: BLE001 — the reply had already started
                pass

    def _do_post(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if not self._authorize():
            return

        if path != "/v1/jobs":
            self._error(404, "unknown path", "not_found")
            return
        if not may_use(self.client_key, "video"):
            self._error(403, "video generation is restricted; ask the host admin "
                        "to grant this key the 'restricted' class",
                        "model_not_allowed")
            return

        body = self._read_body()
        if body is None:
            return
        try:
            req = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._error(400, "request body must be JSON")
            return
        if not isinstance(req, dict):
            self._error(400, "request body must be a JSON object")
            return

        prompt = req.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._error(400, "'prompt' must be a non-empty string")
            return
        if len(prompt) > 4000:
            self._error(400, "'prompt' must be at most 4000 characters")
            return

        duration = req.get("duration", 5)
        if isinstance(duration, bool) or not isinstance(duration, int):     # true is not 1
            self._error(400, "'duration' must be an integer")
            return
        duration = clamp(duration, MIN_DURATION, MAX_DURATION, 5)

        steps = req.get("steps", 8)
        if isinstance(steps, bool) or not isinstance(steps, int):
            self._error(400, "'steps' must be an integer")
            return
        steps = clamp(steps, MIN_STEPS, MAX_STEPS, 8)

        # Fail fast on configs that cannot finish within the job timeout
        # (e.g. 15 s at 8+ steps needs more than the 6 h cap).
        estimate = estimated_runtime_s(duration, steps)
        if estimate > GENERATION_TIMEOUT_S:
            self._error(
                400,
                f"{steps} steps at {duration} s would take about "
                f"{estimate / 3600:.1f} h, more than the host's "
                f"{GENERATION_TIMEOUT_S // 3600} h per-job cap; lower "
                "'duration' or 'steps'",
            )
            return

        seed = req.get("seed")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            self._error(400, "'seed' must be an integer")
            return

        canvas = req.get("canvas", "16x9")
        if canvas not in CANVAS_OPTIONS:
            self._error(400, "'canvas' must be one of " + ", ".join(CANVAS_OPTIONS))
            return

        preview = req.get("preview")
        if preview is not None and not isinstance(preview, bool):
            self._error(400, "'preview' must be a boolean or null")
            return

        keyframe = req.get("keyframe")
        if keyframe is not None and not isinstance(keyframe, dict):
            self._error(400, "'keyframe' must be an object or null")
            return

        anchor = req.get("keyframe_anchor", "first")
        if anchor not in ("first", "last"):
            self._error(400, "'keyframe_anchor' must be 'first' or 'last'")
            return

        # Decode the keyframe to the job dir before enqueuing, so a bad
        # upload is rejected at submit time rather than deep in the queue.
        problem = self.store.preflight()
        if problem:
            self._error(503, f"host cannot generate video yet: {problem}",
                        "not_ready")
            return
        if keyframe is not None:
            problem = self.store.keyframe_preflight()
            if problem:
                self._error(503, f"host cannot generate keyframed video yet: "
                                 f"{problem}", "not_ready")
                return
        job_id = JOB_ID_PREFIX + secrets.token_urlsafe(9)
        keyframe_name: str | None = None
        try:
            if keyframe is not None:
                data_b64 = keyframe.get("data_base64")
                if not isinstance(data_b64, str) or not data_b64:
                    self._error(400, "keyframe needs 'data_base64'")
                    return
                try:
                    raw = base64.b64decode(data_b64, validate=True)
                except (binascii.Error, ValueError):
                    self._error(400, "keyframe is not valid base64")
                    return
                if len(raw) > MAX_KEYFRAME_BYTES:
                    self._error(
                        400,
                        f"keyframe exceeds {MAX_KEYFRAME_BYTES // 1024 // 1024} MB",
                    )
                    return
                if not raw:
                    self._error(400, "keyframe is empty")
                    return
                # generate.py opens the keyframe with PIL; keep the file as
                # PNG bytes under one fixed name so repeated submits of a
                # queued job cannot mix images.
                job_dir = self.store.job_dir(job_id)
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "keyframe.png").write_bytes(raw)
                keyframe_name = "keyframe.png"

            with self.store.lock:
                if self.store.key_depth(self.client_key) >= self.store.max_queue:
                    # a refused job keeps no uploaded keyframe (audit M14)
                    shutil.rmtree(self.store.job_dir(job_id), ignore_errors=True)
                    self._error(
                        429,
                        f"you already have {self.store.max_queue} video jobs "
                        "queued or running; try again later",
                        "queue_full",
                    )
                    return
                position = self.store.depth()
                # Every job carries a seed: the caller's (wrapped into the
                # CLI's range) or a fresh random one, so the seed reported in
                # job status is the seed actually used and a finished clip can
                # be reproduced by resubmitting with it.
                if isinstance(seed, int):
                    job_seed = seed % SEED_LIMIT
                else:
                    job_seed = secrets.randbelow(SEED_LIMIT)
                data = {
                    "job_id": job_id,
                    "status": "queued",
                    "created": time.time(),
                    "key": self.client_key, "pub": self._pub(),
                    "prompt": prompt,
                    "duration": duration,
                    "steps": steps,
                    "canvas": canvas,
                    "seed": job_seed,
                    "keyframe": keyframe_name,
                    "keyframe_anchor": anchor,
                }
                if preview:
                    data["preview"] = True
                self.store.store(data)
                self.store.enqueue(job_id)
            log.info("job %s queued at position %d (key=%s, seed=%d)",
                     job_id, position, self.client_key, job_seed)
            self._json(202, {
                "job_id": job_id,
                "status": "queued",
                "position": position,
                "duration": duration,
                "steps": steps,
                "canvas": canvas,
                "seed": job_seed,
                "preview": bool(preview),
            })
        except Exception:
            log.exception("failed to create job")
            self._error(500, "could not create job")
            return

    def do_HEAD(self) -> None:  # noqa: N802
        if urllib.parse.urlparse(self.path).path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._error(404, "unknown path", "not_found")


class VideoHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if args.no_auth and not loopback and not args.allow_insecure:
        log.error(
            "refusing to serve %s without API keys; pass --allow-insecure if you "
            "really mean it", args.host,
        )
        return 2

    admin = ensure_admin_key()
    Handler.key_store = KeyStore(admin)
    Handler.require_auth = not args.no_auth
    Handler.max_body = int(args.max_body_mb * 1024 * 1024)

    store = JobStore(
        out=Path(args.out),
        repo=Path(args.repo),
        venv=Path(args.venv),
        model=Path(args.models),
        max_queue=args.max_queue,
        retention_h=args.job_retention_hours,
        adopt_fresh_h=args.adopt_fresh_hours,
    )
    problem = store.preflight()
    if problem:
        # Do not exit: the weights may still be downloading, and a service
        # that answers /health and refuses jobs with 503 is far easier to
        # diagnose (and survives launchd) than a crash loop.
        log.warning("not ready to generate: %s", problem)
    Handler.store = store

    store.adopt()
    worker = threading.Thread(target=store.worker, daemon=True, name="h3v-worker")
    worker.start()

    httpd = VideoHTTPServer((args.host, args.port), Handler)
    log.info("video service on http://%s:%d (out=%s)", args.host, args.port, store.out)

    def _prune_loop() -> None:
        while True:
            time.sleep(3600)
            try:
                store.prune()
            except Exception:  # noqa: BLE001
                log.exception("prune failed")

    threading.Thread(target=_prune_loop, daemon=True, name="prune").start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Local AI host-side H3-Video job service (JSON + MP4).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the job API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8005)
    s.add_argument("--repo", default=str(DEFAULT_REPO))
    s.add_argument("--venv", default=str(DEFAULT_VENV))
    s.add_argument("--models", default=str(DEFAULT_MODEL))
    s.add_argument("--out", default=str(DEFAULT_OUT))
    s.add_argument("--max-queue", type=int, default=2,
                   help="max queued+running jobs per key before 429 (clips are long)")
    s.add_argument("--job-retention-hours", type=float, default=48,
                   help="how long finished jobs and their MP4s are kept")
    s.add_argument("--adopt-fresh-hours", type=float, default=4,
                   help="re-queue queued jobs younger than this after a restart")
    s.add_argument("--max-body-mb", type=int, default=64)
    s.add_argument("--no-auth", action="store_true",
                   help="skip API-key checks (loopback only unless --allow-insecure)")
    s.add_argument("--allow-insecure", action="store_true")
    s.add_argument("--debug", action="store_true")
    s.set_defaults(fn=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)   # job folders and files: owner only
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
