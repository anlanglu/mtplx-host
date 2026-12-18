#!/usr/bin/env python3
"""
mtplx-image-service.py — host-side image generation for MTPLX.

Serves two image models through the h3-image-mlx CLI in
~/.mtplx/h3-image-mlx/.venv — MiniMax H3-Image (default, best quality) and
Qwen Image 2.1 turbo ("model": "qwen", fast drafts and edits) — as a small
JSON job API, so every MTPLX client — cheap Macs, Windows machines, anything
with an OpenCode plugin — gets image generation without downloading 49 GB of
weights or needing Apple Silicon. One serialised worker runs jobs FIFO;
clients submit a job, poll for queue position, then download the PNG when it
is ready.

    POST /v1/jobs                 -> {job_id, status, position, seed}
    GET  /v1/jobs/<id>            -> status (and position while queued)
    GET  /v1/jobs/<id>/image      -> image/png when done
    POST /v1/jobs/<id>/cancel     -> stop a queued or running job
    POST /v1/review               -> {model, review, truncated}; a vision
                                    model reviews an image (or scores it
                                    against a reference) — see README
    GET  /v1/capabilities         -> model + limits this service serves
    GET  /health                  -> {status: "ok", queue: N, running: id|null}

Every job gets a seed — the caller's, or a fresh random one at submit time —
and the API echoes it back so a finished image can be reproduced or tweaked.
When the host clamps a requested width/height/seed, the job carries short
"notes" saying so, also echoed on every read. The optional "model" field
("h3" default, or "qwen") picks the model; the qwen-only fields
(negative_prompt, steps, memory_mode, lora, lora_scale, reference_mode,
strength, transparent) are refused with a clear 400 for other models, since
the CLI would refuse the flags anyway.

API keys are the same as the router's: Authorization: Bearer <key>, checked
against the sha256 hashes in ~/.mtplx/router-keys.json plus the admin key in
~/.mtplx/router.key. A job's PNG is only served to the key that submitted
it: it is sealed to that key (mtplx_vault), so the admin key sees the job's
status but cannot open the picture.

The service is stdlib-only and must be run from the host that has the
h3-image-mlx venv and weights. On the MTPLX host it is kept running by the
launchd job com.anlanglu.mtplx-image and exposed to the tailnet with
`tailscale serve --set-path /image http://127.0.0.1:8006`.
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
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mtplx_access import may_use
import mtplx_vault as vault
from mtplx_lease import MemoryLease, wait_flock

log = logging.getLogger("mtplx-image")

HOME = Path.home()
KEY_PREFIX = "mtr_"

DEFAULT_VENV = HOME / ".mtplx" / "h3-image-mlx" / ".venv"
DEFAULT_MODELS = HOME / ".mtplx" / "h3-image-mlx" / "models"
# Qwen keeps its own models dir: its pinned vae/config.json collides with
# H3's in a shared dir (upstream expects a dedicated --models directory).
DEFAULT_QWEN_MODELS = HOME / ".mtplx" / "h3-image-mlx" / "qwen-models"
# Phase 4 will serve curated LoRAs from a catalog here (name -> file, scale,
# use-when text); --lora itself takes any file path, which API users keep.
DEFAULT_LORA_DIR = HOME / ".mtplx" / "h3-image-mlx" / "loras"
DEFAULT_OUT = HOME / ".mtplx" / "h3-image-mlx" / "service-out"
KEYS_FILE = HOME / ".mtplx" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".mtplx" / "router.key"

JOB_ID_PREFIX = "h3job_"
MIN_DIM, MAX_DIM, DIM_STEP = 256, 4096, 32
MAX_REFERENCE_IMAGES = 16
MAX_REFERENCE_BYTES = 16 * 1024 * 1024   # per image, decoded
GENERATION_TIMEOUT_S = 1800
SEED_LIMIT = 2 ** 32          # the CLI's seed range; requests wrap into it
MAX_NOTES = 6                 # clamping advisories echoed back per job
MAX_NOTE_CHARS = 200
# A cancelled job id stays visible (410 + reason) for a day, then its dir is
# pruned like a transient failure. Finished dirs are deleted 48 h after they
# finished, or 1 h after the owner downloaded them (mtplx_vault.expired); their
# contents are sealed to the owner's key from the moment they finish.
CANCEL_RETENTION_S = 24 * 3600

# Vision review proxy (POST /v1/review — Gate 1 of the stepped video
# workflow). The caller's own chat model may be text-only, so reviews run on
# one of the host's vision towers, reached on the router with the host admin
# key: the caller's *chat* classes are not consulted (the review is gated
# here, by the media class that gates image jobs). Cold vision banks can
# take minutes to load; that is the timeout, not a hang.
ROUTER_URL = "http://127.0.0.1:8100"
# Vision models a review may use. Each passed the vision check on this host (colours of two
# halves, reading "HOTEL 42", a small yellow circle; benchmark/vision_check.py): qwen4ou8 on
# 2026-12-06, qwen48 through the router on 2026-12-14, gemma4u through the router on 2026-12-16,
# gemma4 (Gemma 4 31B) through the router on 2026-12-18.
# qwen48 first: the default chat model since the 6-bit packs were retired (2026-12-14), so it is
# usually already loaded; the Gemmas are used when one is the model loaded, or when asked for by
# name (gemma4 is the slowest: a dense 31B at bf16).
REVIEW_MODELS = (
    ("mtplx-qwen4-35b-a3b-8bit", 69.0),                  # qwen48 (the default chat model)
    ("mtplx-qwen4-35b-a3b-openuncensored-8bit", 68.0),   # qwen4ou8
    ("mtplx-gemma-4-26b-a4b-uncensored", 58.5),          # gemma4u (bf16)
    ("mtplx-gemma-4-31b", 79.5),                         # gemma4 (dense, bf16)
)
REVIEW_MODEL_ALLOW = tuple(m for m, _ in REVIEW_MODELS)
REVIEW_MODEL_DEFAULT = REVIEW_MODELS[0][0]   # when the router cannot be asked
# When the caller does not name a model: one that is already loaded (no load, no eviction),
# else one that is loading, else the smallest.
REVIEW_MODEL_PREFERENCE = REVIEW_MODEL_ALLOW
# Identical reviews (same person, image, reference, question and model) asked again within this
# window are answered from memory, and identical ones asked at the same time run once. The
# reply text is kept in memory only, never on disk.
REVIEW_CACHE_S = 600
REVIEW_CACHE_MAX = 64


def pick_review_model() -> str:
    """The review model to use now (see REVIEW_MODEL_PREFERENCE). Falls back to the default
    when the router cannot be asked."""
    try:
        rq = urllib.request.Request(ROUTER_URL + "/router/status",
                                    headers={"Authorization": f"Bearer {ensure_admin_key()}"})
        with urllib.request.urlopen(rq, timeout=5) as resp:
            models = json.load(resp).get("models") or {}
    except Exception:  # noqa: BLE001 — router busy or restarting: keep the default
        return REVIEW_MODEL_DEFAULT
    state = {m.get("model_id"): m.get("status") for m in models.values()}
    for wanted in ("ready", "starting"):
        for mid in REVIEW_MODEL_PREFERENCE:
            if state.get(mid) == wanted:
                return mid
    return REVIEW_MODEL_PREFERENCE[0]


_review_lock = threading.Lock()
_review_inflight: dict[str, threading.Event] = {}
_review_done: dict[str, tuple[float, dict]] = {}


def _review_cache_get(key: str) -> dict | None:
    with _review_lock:
        now = time.time()
        for k in [k for k, (t, _) in _review_done.items() if now - t > REVIEW_CACHE_S]:
            del _review_done[k]
        hit = _review_done.get(key)
        return dict(hit[1]) if hit else None


def _review_cache_put(key: str, result: dict) -> None:
    with _review_lock:
        _review_done[key] = (time.time(), dict(result))
        while len(_review_done) > REVIEW_CACHE_MAX:
            del _review_done[min(_review_done, key=lambda k: _review_done[k][0])]
REVIEW_MAX_IMAGE_BYTES = 16 * 1024 * 1024   # per decoded image, like references
REVIEW_MAX_QUESTION_CHARS = 4000
REVIEW_MAX_TOKENS = 2000                # vision banks reason before answering
REVIEW_TIMEOUT_S = 600                  # includes a cold vision-bank load

REVIEW_RUBRIC_DEFAULT = (
    "Review this AI-generated image for use as a keyframe or preview. "
    "Report concisely: (a) visible artifacts (distorted face, hands or "
    "limbs, warped body, garbled text, broken composition); (b) whether it "
    "is usable as a keyframe. End your reply with exactly this line: "
    "VERDICT: ok|problem <one-line detail>"
)
REVIEW_RUBRIC_WITH_REFERENCE = (
    "Image 1 is a reference; image 2 is an AI-generated result to review. "
    "Report concisely: (a) visible artifacts in image 2 (distorted face, "
    "hands or limbs, warped body, garbled text); (b) how closely image 2's "
    "main subject matches image 1. End your reply with exactly these two "
    "lines: ARTIFACTS: ok|problem <one-line detail>; "
    "LIKENESS: <0-10 integer>"
)

# Single host-wide lock so an H3-Image job and an H3-Video job never run at
# the same time: their working sets (~46 GB + ~85 GB) do not fit together
# in 128 GB of unified memory, and thrashing would stall both queues.
# mtplx-video-service.py takes the same lock file.
MLX_LOCK_FILE = HOME / ".mtplx" / "mlx-generation.lock"
LOCK_WAIT_TIMEOUT_S = 10 * 3600
# Memory the router reserves for one image job, per model. These are
# measured, not guessed: benchmark/media.py records the system/GPU memory
# rise per model and case under benchmark/results/, and fit.py recommends
# rise + ~2 GB. Never lower a lease on a single measurement.
LEASE_GB = {"h3": 52.0, "qwen": 11.0}  # qwen measured 2026-12-03: worst
# clean rise 8.3 GB (resident mode) + fit.py headroom; rerun media bench in
# a fully idle window before lowering further.
# Upscale jobs (Phase 3) lease under the "image" kind too, per scale; the
# interim numbers wait for the first bench measurement, same rule: never
# lower a lease on a single measurement, and never raise it on one noise hit.
# Measured 2026-12-03 on the host (M5 Max): Real-ESRGAN MLX, tiled 256 px.
# Worst observed footprint = mx.get_peak_memory + process RSS at the API's
# size caps: scale 2 at 2048² out ≈ 1.56 + 1.17 GB; scale 4 at 8000² out ≈
# 3.41 + 1.21 GB (27 s). Leases round those up with ~40 % headroom.
LEASE_GB_UPSCALE = {2: 4.0, 4: 6.0}

# Models served through the h3-image-mlx CLI. "cli" is the --model value;
# "extra_fields" are accepted for that model only — the CLI rejects Qwen
# flags on H3, so the API rejects them with a clear 400 first.
MODEL_SPECS = {
    "h3": {"cli": "h3", "precisions": ("int8",)},
    "qwen": {
        "cli": "qwen-image-2.1-turbo",
        # The int8/Q8 pack (~17 GB) is what is installed; bf16 packs exist
        # but were not fetched — add "bf16" here when they are, and fetch
        # them into the dedicated qwen models dir.
        "precisions": ("int8",),
        "extra_fields": ("negative_prompt", "steps", "memory_mode",
                         "lora", "lora_scale", "reference_mode", "strength",
                         "transparent", "style", "style_strength"),
    },
}
QWEN_MEMORY_MODES = ("resident", "prefetch", "micro-fast", "micro")
DEFAULT_QWEN_MEMORY_MODE = "prefetch"
QWEN_MAX_STEPS = 64
QWEN_EXTRA_FIELDS = MODEL_SPECS["qwen"]["extra_fields"]
QWEN_REFERENCE_MODES = ("edit", "variation")
MAX_NEGATIVE_PROMPT_CHARS = 2000
# LoRA ids: names and sub-paths only — no ".."; Phase 4's catalog additionally
# rejects path-like names for catalogued styles.
LORA_ID_RE = re.compile(r"[A-Za-z0-9._:/-]{1,120}")


# ---------------------------------------------------------------------------
# Upscaling (Phase 3): POST {"operation":"upscale", ...} runs one tiled
# Real-ESRGAN pass through UPSCALE_SCRIPT (an out-of-repo script under
# ~/.mtplx/upscaler with its own venv and weights — the image venv only has
# mlx for the generation packages, so the upscaler keeps its deps separate).
# Same job API, auth, MLX lock and cancel semantics as generation; the
# result PNG is served from the normal /image route.
# ---------------------------------------------------------------------------
UPSCALE_SCRIPT = Path(os.environ.get("MTPLX_UPSCALE_SCRIPT",
                                     str(HOME / ".mtplx" / "upscaler" / "upscaler.py")))
# The upscaler keeps its own venv (realesrgan-mlx); only the script override
# is testable against the fake. Default weight pack per scale: x2 uses the
# native x2 pack (sharper than half-sampling the x4 output).
UPSCALE_VENV_PY = HOME / ".mtplx" / "upscaler" / ".venv" / "bin" / "python"
UPSCALE_DEFAULT_WEIGHTS = {2: "RealESRGAN_x2plus", 4: "RealESRGAN_x4plus"}
MAX_UPSCALE_INPUT_BYTES = 32 * 1024 * 1024   # encoded input PNG/JPEG
MAX_UPSCALE_INPUT_PIXELS = 16_000_000        # ~4000x4000 source ceiling
MAX_UPSCALE_OUTPUT_PIXELS = 64_000_000       # output-pixel ceiling
UPSCALE_SCALES = (2, 4)


# ---------------------------------------------------------------------------
# API keys (same two layers as mtplx-router.py: hashed remote keys + an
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
# output.png, so a service restart does not lose finished work and queued
# jobs can be re-adopted (only if still fresh).

STATUSES = ("queued", "running", "done", "failed", "cancelled")


class JobStore:
    def __init__(
        self,
        out: Path,
        venv: Path,
        models: Path,
        qwen_models: Path,
        lora_dir: Path,
        max_queue: int,
        retention_h: float,
        adopt_fresh_h: float,
    ) -> None:
        self.out = out
        self.venv = venv
        self.models = models
        self.qwen_models = qwen_models
        self.lora_dir = lora_dir
        self.max_queue = max_queue
        self.retention_s = retention_h * 3600
        self.adopt_fresh_s = adopt_fresh_h * 3600
        self.lock = threading.Condition()
        self.queue: list[str] = []          # job ids awaiting a worker slot
        self.running_id: str | None = None
        # Fair ordering across keys: the job whose key was served longest ago
        # goes next, so one key's backlog never makes everyone else wait for
        # all of it (queue order breaks ties, so one key alone stays FIFO).
        self._served: dict[str, int] = {}
        self._serve_n = 0
        self._keys: dict[str, str] = {}     # job id -> key name (cache)
        self.proc: subprocess.Popen | None = None  # live CLI process (guard: lock)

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
            status = data["status"]
            if status == "cancelled":
                since = max(float(data.get("created", 0)),
                            float(data.get("cancelled", 0)))
                if now - since > CANCEL_RETENTION_S:
                    shutil.rmtree(d, ignore_errors=True)
                continue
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

    def prune(self) -> None:
        """Drop job dirs no longer worth keeping.

        ``cancelled`` dirs expire after CANCEL_RETENTION_S (from creation or
        cancellation, whichever is later). ``queued``/``running`` dirs that no
        live queue owns and that outlived the retention window are dropped —
        adopt() normally resolves those at startup. Finished dirs go 48 h
        after they finished or 1 h after the owner downloaded them (see
        mtplx_vault); dirs from before that scheme have no ``finished``
        stamp and are left alone. Dirs with unreadable job.json are removed.
        """
        now = time.time()
        with self.lock:
            live = set(self.queue)
            if self.running_id:
                live.add(self.running_id)
        for d in self.out.iterdir():
            if not d.is_dir() or d.name in live:
                continue
            data = self.load(d.name)
            if data is None:
                shutil.rmtree(d, ignore_errors=True)
                log.info("pruned job dir %s", d.name)
                continue
            if vault.expired(data, now):
                shutil.rmtree(d, ignore_errors=True)
                log.info("pruned job dir %s (finished, expired)", d.name)
                continue
            if data.get("pub") and data.get("status") in vault.TERMINAL \
                    and vault.has_plaintext(d):
                # e.g. a cancelled job whose process wrote a file afterwards
                vault.seal_dir(d, data["pub"])
            status = data.get("status")
            if status == "cancelled":
                since = max(float(data.get("created", 0)),
                            float(data.get("cancelled", 0)))
                if now - since > CANCEL_RETENTION_S:
                    shutil.rmtree(d, ignore_errors=True)
                    log.info("pruned job dir %s (cancelled)", d.name)
            elif status in ("queued", "running"):
                if now - float(data.get("created", 0)) > self.retention_s:
                    shutil.rmtree(d, ignore_errors=True)
                    log.info("pruned job dir %s (orphaned)", d.name)

    # -- queue state -------------------------------------------------------

    def _key_of(self, job_id: str) -> str:
        k = self._keys.get(job_id)
        if k is None:
            k = str((self.load(job_id) or {}).get("key") or "")
            self._keys[job_id] = k
        return k

    def order(self) -> list[str]:
        """Queued job ids in the order they will run (caller holds lock)."""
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

    def key_depth(self, key: str) -> int:
        """Jobs this key has waiting or running (caller holds lock)."""
        n = sum(1 for j in self.queue if self._key_of(j) == key)
        if self.running_id and str((self.load(self.running_id) or {}).get("key") or "") == key:
            n += 1
        return n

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

    def cancel(self, job_id: str) -> dict | None:
        """Mark a job cancelled: dequeue it, or kill the live CLI process.

        Returns the updated job dict; unchanged when the job already
        reached a terminal state (caller decides what to report). A killed
        generation is reaped by the worker, which sees the cancelled status
        on disk and leaves it alone.
        """
        data = self.load(job_id)
        if data is None:
            return None
        if data.get("status") not in ("queued", "running"):
            return data
        with self.lock:
            cur = self.load(job_id) or data
            if cur.get("status") not in ("queued", "running"):
                return cur   # finished on another thread while we waited
            if job_id in self.queue:
                self.queue.remove(job_id)
            proc = self.proc if self.running_id == job_id else None
            cur["status"] = "cancelled"
            cur["cancelled"] = time.time()
            cur.pop("error", None)
            self.store(cur)
        if proc is not None:
            try:
                proc.kill()
                log.info("job %s: killed generation process (pid %s)",
                         job_id, proc.pid)
            except OSError:
                log.warning("job %s: could not kill pid %s", job_id, proc.pid)
        return cur

    # -- execution ---------------------------------------------------------

    def preflight(self) -> str | None:
        if not (self.venv / "bin" / "h3-image-mlx").exists():
            return (
                f"h3-image-mlx CLI not found at {self.venv / 'bin' / 'h3-image-mlx'}; "
                "install the venv or run the host setup from the README"
            )
        if not self.models.is_dir():
            return f"model weights not found at {self.model_dir_hint()}"
        return None

    def model_dir_hint(self) -> Path:
        return self.models

    def style_catalog(self) -> dict:
        """Curated LoRA styles served from /v1/capabilities (Phase 4).

        catalog.json maps name -> {file, default_scale, when, trigger_words};
        file is relative to the loras dir. Absent or unreadable file = no
        styles; a broken entry is skipped, not fatal.
        """
        try:
            raw = json.loads((self.lora_dir / "catalog.json").read_text())
        except (OSError, ValueError):
            return {}
        out: dict = {}
        if not isinstance(raw, dict):
            return {}
        for name, entry in raw.items():
            if not LORA_ID_RE.fullmatch(str(name)) or ".." in str(name) \
                    or not isinstance(entry, dict) or not entry.get("file"):
                continue
            if not (self.lora_dir / str(entry["file"])).exists():
                continue
            out[str(name)] = {
                "when": str(entry.get("when", ""))[:300],
                "default_scale": entry.get("default_scale", 1.0),
                "trigger_words": str(entry.get("trigger_words", ""))[:200],
            }
        return out

    def _acquire_mlx_lock(self, job_id: str) -> object | None:
        """Take the host-wide MLX lock, waiting up to LOCK_WAIT_TIMEOUT_S (woken as soon as
        it is free: mtplx_lease.wait_flock). Returns the open lock file (caller must release),
        or None on timeout."""
        return wait_flock(MLX_LOCK_FILE, LOCK_WAIT_TIMEOUT_S, f"job {job_id}")

    def _reference_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "refs"

    def _spawn_reap_wait(self, job_id: str, args: list, *, timeout_s: int,
                         env: dict, fail) -> bool:
        """Spawn, register the proc, honour cancels, wait out the timeout.

        Returns True when the process exited 0; fails the job (via fail) and
        returns False on every other path. Shared by generation and upscale.
        """
        try:
            proc = subprocess.Popen(
                args, env=env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            )
        except OSError as exc:
            fail(f"could not run {Path(args[0]).name}: {exc}")
            return False
        with self.lock:
            self.proc = proc
            # Closing the race where a cancel lands between the pre-spawn
            # check and Popen: kill here so nobody leaves an orphan on the
            # MLX lock.
            cancelled_now = (self.load(job_id) or {}).get(
                "status") == "cancelled"
        if cancelled_now:
            proc.kill()
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            with self.lock:
                self.proc = None
            log.info("job %s: cancelled as the process started; stopped",
                     job_id)
            return False
        try:
            try:
                stdout, stderr = proc.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                # Popen does not kill the child on timeout; do it here,
                # then reap so the slot frees even on a stubborn MLX run.
                proc.kill()
                try:
                    proc.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
                fail(f"generation timed out after {timeout_s}s")
                return False
        finally:
            with self.lock:
                self.proc = None
        if proc.returncode != 0:
            tail = (stderr or stdout or "no output").strip()
            fail(f"{Path(args[0]).name} exited {proc.returncode}: "
                 f"{tail[-1500:]}")
            return
        return True

    def run_upscale(self, data: dict) -> None:
        """One tiled Real-ESRGAN pass; same slot/lock/lease discipline as
        generation, smaller lease, and a plain python worker script."""
        job_id = data["job_id"]
        d = self.job_dir(job_id)
        out_path = d / "output.png"

        def fail(msg: str) -> None:
            cur = self.load(job_id) or data
            if cur.get("status") == "cancelled":
                log.info("job %s: cancelled (late failure ignored: %s)",
                         job_id, msg[:200])
                return
            log.warning("job %s failed: %s", job_id, msg)
            cur["status"] = "failed"
            cur["error"] = msg[-2000:]
            self.store(cur)

        if not UPSCALE_SCRIPT.exists():
            fail(f"upscaler not installed at {UPSCALE_SCRIPT}; see the host "
                 "README (Phase 3)")
            return
        src = self._reference_dir(job_id) / (data.get("source_file")
                                            or "source.png")
        if not src.exists():
            fail("upscale source image missing from the job dir")
            return
        lock = self._acquire_mlx_lock(job_id)
        if lock is None:
            fail("timed out waiting for the MLX lock (another generation "
                 f"held it for over {LOCK_WAIT_TIMEOUT_S // 3600} h)")
            return

        def drop_lock() -> None:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except OSError:
                pass

        if (self.load(job_id) or {}).get("status") == "cancelled":
            drop_lock()
            log.info("job %s: cancelled before upscaling started", job_id)
            return
        scale = int(data.get("scale", 2))
        gone = lambda: (self.load(job_id) or {}).get("status") == "cancelled"   # noqa: E731
        lease = MemoryLease("image", LEASE_GB_UPSCALE.get(scale, 10.0), cancelled=gone)
        if not lease.acquire():
            drop_lock()
            if gone():                       # cancelled while it waited for memory (audit M13)
                log.info("job %s: cancelled while waiting for memory", job_id)
                return
            fail("timed out waiting for the router to free memory for "
                 "upscaling")
            return
        env = {**os.environ, "H3_ASYNC": "1", "H3_PREFETCH": "1"}
        interpreter = str(UPSCALE_VENV_PY) if UPSCALE_VENV_PY.exists()             else sys.executable
        weights = (UPSCALE_DEFAULT_WEIGHTS.get(scale, "RealESRGAN_x4plus"))
        args = [interpreter, str(UPSCALE_SCRIPT),
                "--input", str(src), "--output", str(out_path),
                "--scale", str(scale), "--weights", weights]
        log.info("job %s: upscaling %sx", job_id, scale)
        ok = False
        try:
            ok = self._spawn_reap_wait(job_id, args,
                                       timeout_s=GENERATION_TIMEOUT_S,
                                       env=env, fail=fail)
        finally:
            try:
                lease.release()
            finally:                         # the MLX lock is freed whatever release does (review Q2)
                drop_lock()
        if not ok:
            return
        if not out_path.exists():
            fail("upscaler finished without writing a file")
            return
        if (self.load(job_id) or data).get("status") == "cancelled":
            log.info("job %s: cancelled as the upscale finished; output "
                     "kept only until the dir is pruned", job_id)
            return
        data["status"] = "done"
        data.pop("error", None)
        self.store(data)
        log.info("job %s: done (%s, %.1fs)", job_id, out_path,
                 time.time() - float(data.get("created", time.time())))

    def run(self, data: dict) -> None:
        """Run one generation in a serialised worker; caller owns the slot.

        Always work from the stored record: the worker hands us just the
        job id, and adoption after a restart likewise; callers pass a dict
        that may not hold the fields below.
        """
        data = self.load(data["job_id"]) or data
        if data.get("operation") == "upscale":
            self.run_upscale(data)
            return
        job_id = data["job_id"]
        d = self.job_dir(job_id)
        out_path = d / "output.png"

        def fail(msg: str) -> None:
            # A cancel may have landed while the process was still dying;
            # the cancelled status on disk wins over this failure.
            cur = self.load(job_id) or data
            if cur.get("status") == "cancelled":
                log.info("job %s: cancelled (late failure ignored: %s)",
                         job_id, msg[:200])
                return
            log.warning("job %s failed: %s", job_id, msg)
            cur["status"] = "failed"
            cur["error"] = msg[-2000:]
            self.store(cur)

        model = data.get("model", "h3")
        spec = MODEL_SPECS.get(model) or MODEL_SPECS["h3"]
        models_dir = self.qwen_models if model == "qwen" else self.models
        if not models_dir.is_dir():
            fail(f"{model} weights not found at {models_dir}; fetch them "
                 f"with: h3-image-mlx fetch --model {spec['cli']} "
                 f"--precision int8 --models {models_dir}")
            return
        args = [
            str(self.venv / "bin" / "h3-image-mlx"), "generate",
            "--model", spec["cli"],
            "--models", str(models_dir),
            "--precision", data.get("precision", "int8"),
            "--prompt", str(data["prompt"]),
            "--output", str(out_path),
            "--width", str(data["width"]),
            "--height", str(data["height"]),
        ]
        if model == "h3":
            args += ["--dit-mode", "stream"]  # measured peak 6.1 GB (2026-12)
        else:
            args += ["--memory-mode",
                     data.get("memory_mode", DEFAULT_QWEN_MEMORY_MODE)]
        # A catalogued style is just a curated LoRA: resolve it here, after
        # the queued job was validated (admin can fix the catalog without
        # resubmitting; a style that vanished from disk fails with a clear
        # error at run time).
        style_entry = None
        style_file = None
        if model == "qwen" and data.get("style"):
            try:
                catalog = json.loads((self.lora_dir / "catalog.json").read_text())
            except (OSError, ValueError):
                catalog = {}
            entry = catalog.get(data["style"]) if isinstance(catalog, dict) else None
            if not isinstance(entry, dict) or not entry.get("file"):
                fail(f"style '{data['style']}' is no longer installed")
                return
            style_file = str(entry["file"])
            style_entry = entry
            if not (self.lora_dir / style_file).exists():
                fail(f"style '{data['style']}' weights missing at "
                     f"{self.lora_dir / style_file}")
                return
        if isinstance(data.get("seed"), int):
            args += ["--seed", str(data["seed"])]
        refs_dir = self._reference_dir(job_id)
        for name in data.get("reference_files", []):
            args += ["--reference", str(refs_dir / name)]
        if model == "qwen":
            if data.get("negative_prompt"):
                args += ["--negative-prompt", str(data["negative_prompt"])]
            if isinstance(data.get("steps"), int):
                args += ["--steps", str(data["steps"])]
            if data.get("lora"):
                args += ["--lora", str(data["lora"])]
            if isinstance(data.get("lora_scale"), (int, float)):
                args += ["--lora-scale", str(float(data["lora_scale"]))]
            if style_entry is not None:
                args += ["--lora", str(self.lora_dir / style_file)]
                scale = data.get("style_strength",
                                 style_entry.get("default_scale", 1.0))
                args += ["--lora-scale", str(float(scale))]
            if data.get("reference_mode"):
                args += ["--reference-mode", str(data["reference_mode"])]
            if data.get("strength") is not None:
                args += ["--strength", str(data["strength"])]
            if data.get("transparent"):
                args += ["--transparent"]

        lock = self._acquire_mlx_lock(job_id)
        if lock is None:
            fail("timed out waiting for the MLX lock (another generation "
                 f"held it for over {LOCK_WAIT_TIMEOUT_S // 3600} h)")
            return

        def drop_lock() -> None:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except OSError:
                pass

        # A cancel can land while we wait for the lock or the lease; stop
        # before burning GPU time a caller no longer wants.
        if (self.load(job_id) or {}).get("status") == "cancelled":
            drop_lock()
            log.info("job %s: cancelled before generation started", job_id)
            return

        gone = lambda: (self.load(job_id) or {}).get("status") == "cancelled"   # noqa: E731
        lease = MemoryLease("image", LEASE_GB[model], cancelled=gone)
        if not lease.acquire():
            drop_lock()
            if gone():                       # cancelled while it waited for memory (audit M13)
                log.info("job %s: cancelled while waiting for memory", job_id)
                return
            fail("timed out waiting for the router to free memory for image "
                 "generation")
            return

        env = {**os.environ, "H3_ASYNC": "1", "H3_PREFETCH": "1"}
        log.info("job %s: running generation (%sx%s, %d refs)",
                 job_id, data["width"], data["height"],
                 len(data.get("reference_files", [])))
        try:
            ok = self._spawn_reap_wait(job_id, args,
                                       timeout_s=GENERATION_TIMEOUT_S,
                                       env=env, fail=fail)
        finally:
            try:
                lease.release()
            finally:                         # the MLX lock is freed whatever release does (review Q2)
                drop_lock()
        if not ok:
            return
        if not out_path.exists():
            fail("h3-image-mlx finished without writing a file")
            return
        if (self.load(job_id) or data).get("status") == "cancelled":
            log.info("job %s: cancelled as the generation finished; output "
                     "kept only until the dir is pruned", job_id)
            return
        data["status"] = "done"
        data.pop("error", None)
        self.store(data)
        log.info("job %s: done (%s, %.1fs)", job_id, out_path,
                 time.time() - float(data.get("created", time.time())))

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


def clamp_dim(value: object, fallback: int) -> int:
    raw = value if isinstance(value, int) and not isinstance(value, bool) else fallback
    raw = min(MAX_DIM, max(MIN_DIM, raw))
    return max(MIN_DIM, round(raw / DIM_STEP) * DIM_STEP)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: JobStore
    key_store: KeyStore
    require_auth: bool = True
    max_body: int = 64 * 1024 * 1024
    _upscale_req: dict = {}  # set by do_POST just before _submit_upscale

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

    def _error(self, code: int, message: str, kind: str = "image_error") -> None:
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
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
                    **vault.status(),
                })
            return
        if path == "/v1/capabilities":
            # Open, like /health: clients probe this to discover limits and
            # whether the service supports cancel (old services 404 here).
            self._json(200, {
                "models": ["h3", "qwen"],
                "precisions": ["int8"],
                "min_dim": MIN_DIM,
                "max_dim": MAX_DIM,
                "dim_step": DIM_STEP,
                "default_size": {"width": 1024, "height": 1024},
                "max_prompt_chars": 4000,
                "max_reference_images": MAX_REFERENCE_IMAGES,
                "max_reference_bytes": MAX_REFERENCE_BYTES,
                "max_queue": self.store.max_queue,
                # Phase 4 catalog: {name: {when, default_scale, trigger_words}}.
                "styles": self.store.style_catalog(),
                "cancel": True,
                "upscale": {
                    "scales": list(UPSCALE_SCALES),
                    "max_input_bytes": MAX_UPSCALE_INPUT_BYTES,
                    "max_input_pixels": MAX_UPSCALE_INPUT_PIXELS,
                    "max_output_pixels": MAX_UPSCALE_OUTPUT_PIXELS,
                    "available": UPSCALE_SCRIPT.exists(),
                },
                # Per-model details so agents can pick (top-level
                # "precisions" stays H3's, which is what old clients use).
                "model_options": {
                    "h3": {"precisions": list(MODEL_SPECS["h3"]["precisions"]),
                           "weights": self.store.models.is_dir()},
                    "qwen": {
                        "precisions": list(MODEL_SPECS["qwen"]["precisions"]),
                        "fields": list(QWEN_EXTRA_FIELDS),
                        "memory_modes": list(QWEN_MEMORY_MODES),
                        "max_steps": QWEN_MAX_STEPS,
                        "reference_modes": list(QWEN_REFERENCE_MODES),
                        "max_negative_prompt_chars": MAX_NEGATIVE_PROMPT_CHARS,
                        "weights": self.store.qwen_models.is_dir(),
                    },
                },
            })
            return
        if not self._authorize():
            return

        parts = path.split("/")
        # /v1/jobs/<id> and /v1/jobs/<id>/image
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

            if len(parts) == 5 and parts[4] == "image":
                raw, why = (vault.read_artifact(
                    self.store.job_dir(job_id), "output.png", self._bearer())
                    if data.get("status") == "done" else (None, "missing"))
                if why == "denied":
                    self._error(403, "this result is sealed to the key that "
                                "created it; only that key can open it",
                                "forbidden")
                    return
                if raw is None:
                    self._error(409, f"job is {data.get('status')}, no image yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                if self.client_key == owner:
                    vault.mark_downloaded(self.store, job_id)
                self.close_connection = True
                return

            out = {
                "job_id": job_id,
                "status": data.get("status"),
                "created": data.get("created"),
                "model": data.get("model", "h3"),
                "width": data.get("width"),
                "height": data.get("height"),
                "seed": data.get("seed"),
            }
            if data.get("operation"):
                out["operation"] = data["operation"]
            if data.get("scale") is not None:
                out["scale"] = data["scale"]
            # Echo qwen-only options back so a caller can re-run a job as-is.
            for key in QWEN_EXTRA_FIELDS:
                if key in data:
                    out[key] = data[key]
            if data.get("status") in ("queued", "running"):
                pos = self.store.position(job_id)
                if pos is not None:
                    out["position"] = pos
            if data.get("error"):
                out["error"] = data["error"]
            if data.get("notes"):
                out["notes"] = data["notes"]
            self._json(200, out)
            return

        if path == "/v1/queue":
            with self.store.lock:
                jobs = []
                now = time.time()
                ids = ([self.store.running_id] if self.store.running_id else []) \
                    + self.store.order()
                for i, jid in enumerate(ids):
                    d = self.store.load(jid) or {}
                    jobs.append({
                        "status": "running" if i == 0 and jid == self.store.running_id else "queued",
                        "key": d.get("key") if self.client_key == "admin" else None,
                        "model": d.get("model"),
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

    def _submit_upscale(self) -> None:
        """POST /v1/jobs {"operation":"upscale", ...}: queued like a
        generation job; the source image lands in the job dir at submit
        time so a bad upload fails fast. Expects self._upscale_req set."""
        req = self._upscale_req
        scale = req.get("scale", 2)
        if not isinstance(scale, int) or isinstance(scale, bool) \
                or scale not in UPSCALE_SCALES:
            self._error(400, "'scale' must be 2 or 4")
            return
        b64 = req.get("image_base64")
        if not isinstance(b64, str) or not b64:
            self._error(400, "'image_base64' must be a non-empty base64 string")
            return
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            self._error(400, "'image_base64' is not valid base64")
            return
        if not raw:
            self._error(400, "'image_base64' decoded to zero bytes")
            return
        if len(raw) > MAX_UPSCALE_INPUT_BYTES:
            self._error(400, f"upscale input exceeds "
                        f"{MAX_UPSCALE_INPUT_BYTES // 1024 // 1024} MB")
            return
        if not raw.startswith(b"\x89PNG") and not raw.startswith(b"\xff\xd8"):
            self._error(400, "upscale input must be PNG or JPEG")
            return

        job_id = JOB_ID_PREFIX + secrets.token_urlsafe(9)
        with self.store.lock:          # the limit first: a refused upload is never written (M14)
            full = self.store.key_depth(self.client_key) >= self.store.max_queue
        if full:
            self._error(429, f"you already have {self.store.max_queue} "
                        "image jobs queued or running; try again in a "
                        "minute", "queue_full")
            return
        refs_dir = self.store.job_dir(job_id) / "refs"
        refs_dir.mkdir(parents=True, exist_ok=True)
        (refs_dir / "source.png").write_bytes(raw)
        with self.store.lock:
            if self.store.key_depth(self.client_key) >= self.store.max_queue:
                shutil.rmtree(self.store.job_dir(job_id), ignore_errors=True)
                self._error(429, f"you already have {self.store.max_queue} "
                            "image jobs queued or running; try again in a "
                            "minute", "queue_full")
                return
            position = self.store.depth()
            data = {
                "job_id": job_id,
                "status": "queued",
                "created": time.time(),
                "key": self.client_key, "pub": self._pub(),
                "operation": "upscale",
                "model": "upscale",
                "scale": scale,
                "source_file": "source.png",
            }
            self.store.store(data)
            self.store.enqueue(job_id)
        log.info("job %s queued at position %d (key=%s, upscale x%s)",
                 job_id, position, self.client_key, scale)
        self._json(200, {"job_id": job_id, "status": "queued",
                         "position": position, "model": "upscale",
                         "scale": scale})

    def _review(self) -> None:
        """POST /v1/review — vision review of a generated image (Gate 1).

        Body: {"image_base64" or "image_handle": required,
               "reference_base64" or "reference_handle": optional,
               "question": optional override of the default rubric,
               "model": optional, one of REVIEW_MODEL_ALLOW}.
        A handle is a ComfyUI kit result or upload of the caller's own
        ("job:<id>/<file>", "upload:<id>/<file>"), opened with the caller's key.
        Returns the vision model's answer verbatim plus a truncated flag.
        Runs outside the job queue: the router queues the chat turn itself,
        and no MLX lock or lease is taken.
        """
        if not may_use(self.client_key, "image"):
            self._error(403, "image generation is restricted; ask the host admin "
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

        def _decoded(field: str, required: bool) -> bytes | None:
            raw = req.get(field)
            if raw is None:
                if required:
                    self._error(400, f"'{field}' must be a non-empty base64 string")
                return None
            if not isinstance(raw, str) or not raw:
                self._error(400, f"'{field}' must be a non-empty base64 string")
                return None
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                self._error(400, f"'{field}' is not valid base64")
                return None
            if not data:
                self._error(400, f"'{field}' decoded to zero bytes")
                return None
            if len(data) > REVIEW_MAX_IMAGE_BYTES:
                self._error(400, f"'{field}' exceeds "
                                 f"{REVIEW_MAX_IMAGE_BYTES // 1024 // 1024} MB decoded")
                return None
            return data

        def _from_handle(field: str) -> bytes | None:
            """A ComfyUI kit result or upload of the caller's own, opened with their key."""
            handle = req.get(field)
            if not isinstance(handle, str) or not handle.strip():
                self._error(400, f"'{field}' must be a handle like job:<id>/<file>")
                return None
            try:
                import mtplx_comfy_secure as comfy
                bearer = self._bearer()
                data, _name = comfy.read_handle(handle.strip(), comfy.Caller(
                    self.client_key, bearer, vault.pub_for(bearer)))
            except Exception as exc:  # noqa: BLE001 — SecureError or a missing file
                self._error(404, f"{field}: {exc}", "not_found")
                return None
            if len(data) > REVIEW_MAX_IMAGE_BYTES:
                self._error(400, f"'{field}' exceeds {REVIEW_MAX_IMAGE_BYTES // 1024 // 1024} MB")
                return None
            return data

        if "image_handle" in req and "image_base64" not in req:
            image = _from_handle("image_handle")
        else:
            image = _decoded("image_base64", required=True)
        if image is None:
            return
        if "reference_handle" in req and "reference_base64" not in req:
            reference = _from_handle("reference_handle")
            if reference is None:
                return
        else:
            reference = _decoded("reference_base64", required=False)
            if "reference_base64" in req and reference is None:
                return

        model = req.get("model") or pick_review_model()
        if model not in REVIEW_MODEL_ALLOW:
            self._error(400, f"'model' must be one of: {', '.join(REVIEW_MODEL_ALLOW)}")
            return
        question = req.get("question")
        if question is not None and (
                not isinstance(question, str) or not question.strip()):
            self._error(400, "'question' must be a non-empty string when present")
            return
        if isinstance(question, str) and len(question) > REVIEW_MAX_QUESTION_CHARS:
            self._error(400, f"'question' must be at most "
                             f"{REVIEW_MAX_QUESTION_CHARS} characters")
            return

        def _data_url(data: bytes) -> str:
            if data[:3] == b"\xff\xd8\xff":
                mime = "image/jpeg"
            elif data[:4] == b"RIFF":
                mime = "image/webp"
            else:
                mime = "image/png"
            return f"data:{mime};base64,{base64.b64encode(data).decode()}"

        rubric = (question.strip() if question
                  else REVIEW_RUBRIC_WITH_REFERENCE if reference
                  else REVIEW_RUBRIC_DEFAULT)
        content = []
        if reference:
            content.append({"type": "image_url",
                            "image_url": {"url": _data_url(reference)}})
        content.append({"type": "text", "text": rubric})
        content.append({"type": "image_url",
                        "image_url": {"url": _data_url(image)}})

        # Same person, same images, same question, same model: answer once (see REVIEW_CACHE_S).
        ckey = hashlib.sha256(b"\0".join([
            self.client_key.encode(), model.encode(), rubric.encode(),
            hashlib.sha256(image).digest(),
            hashlib.sha256(reference or b"").digest()])).hexdigest()
        cached = _review_cache_get(ckey)
        if cached is None:
            with _review_lock:
                ev = _review_inflight.get(ckey)
                leader = ev is None
                if leader:
                    _review_inflight[ckey] = threading.Event()
            if not leader:
                ev.wait(REVIEW_TIMEOUT_S + 30)      # the identical request already running
                cached = _review_cache_get(ckey)    # None if it failed: run it ourselves
                if cached is None:
                    with _review_lock:
                        _review_inflight.setdefault(ckey, threading.Event())
        if cached is not None:
            log.info("review by %s on %s answered from the last identical review",
                     self.client_key, model)
            cached["cached"] = True
            self._json(200, cached)
            return
        try:
            self._review_call(model, content, ckey)
        finally:
            with _review_lock:
                done = _review_inflight.pop(ckey, None)
            if done is not None:
                done.set()

    def _review_call(self, model: str, content: list, ckey: str) -> None:
        """One review turn on the router (admin key, credited to the caller)."""
        payload = json.dumps({
            "model": model,
            "temperature": 0,
            "max_tokens": REVIEW_MAX_TOKENS,
            "messages": [{"role": "user", "content": content}],
        }).encode()
        auth = f"Bearer {ensure_admin_key()}"
        t0 = time.monotonic()
        try:
            rq = urllib.request.Request(
                ROUTER_URL + "/v1/chat/completions", data=payload, method="POST",
                headers={"Authorization": auth, "Content-Type": "application/json",
                         # shown and counted as the person who asked, not as admin
                         "x-mtplx-on-behalf-of": self.client_key})
            with urllib.request.urlopen(rq, timeout=REVIEW_TIMEOUT_S) as resp:
                out = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode()[:300]
            except Exception:
                pass
            log.warning("review by %s failed: HTTP %s %s",
                        self.client_key, exc.code, detail)
            self._error(502, f"router refused the review turn (HTTP {exc.code}): {detail}",
                        "router_error")
            return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("review by %s failed: router unreachable: %s",
                        self.client_key, exc)
            self._error(502, f"router unreachable for review: {exc}", "router_error")
            return

        choice = (out.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        if not text:
            text = "(the vision model exhausted its token budget before " \
                   "answering — retry with a shorter/simpler question)"
        log.info("review by %s on %s done in %.1fs", self.client_key, model,
                 time.monotonic() - t0)
        result = {
            "model": model,
            "review": text,
            "truncated": choice.get("finish_reason") == "length",
        }
        if not result["truncated"]:
            _review_cache_put(ckey, result)
        self._json(200, result)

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

        # POST /v1/jobs/<id>/cancel — stop a queued or running job. Owner
        # (or admin) only; cancelling twice is fine, cancelling a finished
        # job returns it unchanged.
        parts = path.split("/")
        if (len(parts) == 5 and parts[1] == "v1" and parts[2] == "jobs"
                and parts[4] == "cancel"):
            data = self.store.load(parts[3])
            if data is None:
                self._error(404, "unknown job id", "not_found")
                return
            if self.client_key not in (data.get("key"), "admin"):
                self._error(403, "this job belongs to another key", "forbidden")
                return
            data = self.store.cancel(parts[3])
            status = (data or {}).get("status")
            if data is None:
                self._error(404, "unknown job id", "not_found")
                return
            if status in ("done", "failed"):
                self._error(409, f"job is {status}, nothing to cancel")
                return
            log.info("job %s cancelled by %s", parts[3], self.client_key)
            self._json(200, {"job_id": parts[3], "status": status})
            return

        if path == "/v1/review":
            self._review()
            return

        if path != "/v1/jobs":
            self._error(404, "unknown path", "not_found")
            return
        if not may_use(self.client_key, "image"):
            self._error(403, "image generation is restricted; ask the host admin "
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

        operation = req.get("operation")
        if operation == "upscale":
            self._upscale_req = req
            self._submit_upscale()
            return
        if operation is not None:
            self._error(400, "'operation' must be 'upscale' when present")
            return

        prompt = req.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._error(400, "'prompt' must be a non-empty string")
            return
        if len(prompt) > 4000:
            self._error(400, "'prompt' must be at most 4000 characters")
            return

        model = req.get("model", "h3")
        if model not in MODEL_SPECS:
            self._error(400, "'model' must be one of: "
                        + ", ".join(sorted(MODEL_SPECS)))
            return

        # Style implies qwen (Phase 4): an explicit h3 + style is a request
        # for the style's model — the style wins, and the job notes say so.
        style_won = False
        if req.get("style") is not None and model == "h3":
            model = "qwen"
            style_won = True

        precision = req.get("precision", "int8")
        if precision not in MODEL_SPECS[model]["precisions"]:
            self._error(400, f"model '{model}' is served at "
                        f"{' or '.join(MODEL_SPECS[model]['precisions'])} "
                        "precision")
            return

        seed = req.get("seed")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            self._error(400, "'seed' must be an integer")
            return

        # Qwen-only options. The CLI refuses these flags on H3, so a queued
        # H3 job carrying them would die deep in the queue; refuse at submit.
        named_qwen_fields = [k for k in QWEN_EXTRA_FIELDS if k in req]
        if model != "qwen":
            if named_qwen_fields:
                self._error(
                    400, f"model '{model}' does not accept "
                    f"{', '.join(sorted(named_qwen_fields))} (qwen-only)")
                return
        qwen_opts: dict = {}
        if model == "qwen":
            style = req.get("style")
            if style is not None:
                if not isinstance(style, str) or not LORA_ID_RE.fullmatch(style) \
                        or "/" in style or "\\" in style or ".." in style:
                    self._error(400, "'style' must be a plain catalog name")
                    return
                entry = self.store.style_catalog().get(style)
                if entry is None:
                    self._error(400, "unknown style; 'style' must be one of: "
                                + (", ".join(sorted(self.store.style_catalog()))
                                   or "(none installed)"))
                    return
                qwen_opts["style"] = style
            style_strength = req.get("style_strength")
            if style_strength is not None:
                try:
                    style_strength = float(style_strength)
                except (TypeError, ValueError):
                    style_strength = -1.0
                if not 0.0 <= style_strength <= 2.0:
                    self._error(400, "'style_strength' must be a number "
                                "between 0 and 2")
                    return
                qwen_opts["style_strength"] = style_strength
            neg = req.get("negative_prompt")
            if neg is not None:
                if not isinstance(neg, str) or len(neg) > MAX_NEGATIVE_PROMPT_CHARS:
                    self._error(
                        400, f"'negative_prompt' must be a string of at most "
                        f"{MAX_NEGATIVE_PROMPT_CHARS} characters")
                    return
                qwen_opts["negative_prompt"] = neg
            steps = req.get("steps")
            if steps is not None:
                if (isinstance(steps, bool) or not isinstance(steps, int)
                        or not 1 <= steps <= QWEN_MAX_STEPS):
                    self._error(400, f"'steps' must be an integer between 1 "
                                f"and {QWEN_MAX_STEPS}")
                    return
                qwen_opts["steps"] = steps
            memory_mode = req.get("memory_mode")
            if memory_mode is not None:
                if memory_mode not in QWEN_MEMORY_MODES:
                    self._error(400, "'memory_mode' must be one of: "
                                + ", ".join(QWEN_MEMORY_MODES))
                    return
                qwen_opts["memory_mode"] = memory_mode
            lora = req.get("lora")
            if lora is not None:
                if not isinstance(lora, str) or not LORA_ID_RE.fullmatch(lora) \
                        or ".." in lora:
                    self._error(400, "'lora' must be a LoRA name or path of "
                                "letters, digits, and .-_/ characters")
                    return
                qwen_opts["lora"] = lora
            lora_scale = req.get("lora_scale")
            if lora_scale is not None:
                try:
                    lora_scale = float(lora_scale)
                except (TypeError, ValueError):
                    lora_scale = -1.0
                if not 0.0 <= lora_scale <= 2.0:
                    self._error(400, "'lora_scale' must be a number "
                                "between 0 and 2")
                    return
                qwen_opts["lora_scale"] = lora_scale
            reference_mode = req.get("reference_mode")
            if reference_mode is not None:
                if reference_mode not in QWEN_REFERENCE_MODES:
                    self._error(400, "'reference_mode' must be "
                                "'edit' or 'variation'")
                    return
                qwen_opts["reference_mode"] = reference_mode
            strength = req.get("strength")
            if strength is not None:
                try:
                    strength = float(strength)
                except (TypeError, ValueError):
                    strength = -1.0
                if not 0.0 <= strength <= 1.0:
                    self._error(400, "'strength' must be a number "
                                "between 0 and 1")
                    return
                qwen_opts["strength"] = strength
            transparent = req.get("transparent")
            if transparent is not None:
                if not isinstance(transparent, bool):
                    self._error(400, "'transparent' must be true or false")
                    return
                if transparent:
                    qwen_opts["transparent"] = True

        refs = req.get("references", [])
        if not isinstance(refs, list):
            self._error(400, "'references' must be an array")
            return
        if len(refs) > MAX_REFERENCE_IMAGES:
            self._error(400, f"at most {MAX_REFERENCE_IMAGES} reference images")
            return

        # Decode reference images to the job dir before enqueuing, so a bad
        # upload is rejected at submit time rather than deep in the queue.
        job_id = JOB_ID_PREFIX + secrets.token_urlsafe(9)
        refs_dir = self.store.job_dir(job_id) / "refs"
        ref_files: list[str] = []
        queued = False
        try:
            for i, ref in enumerate(refs):
                if not isinstance(ref, dict):
                    self._error(400, "each reference must be an object")
                    return
                data_b64 = ref.get("data_base64")
                if not isinstance(data_b64, str) or not data_b64:
                    self._error(400, f"references[{i}] needs 'data_base64'")
                    return
                try:
                    raw = base64.b64decode(data_b64, validate=True)
                except (binascii.Error, ValueError):
                    self._error(400, f"references[{i}] is not valid base64")
                    return
                if len(raw) > MAX_REFERENCE_BYTES:
                    self._error(
                        400,
                        f"references[{i}] exceeds {MAX_REFERENCE_BYTES // 1024 // 1024} MB",
                    )
                    return
                if not raw:
                    self._error(400, f"references[{i}] is empty")
                    return
                name = str(ref.get("name") or f"ref-{i + 1}.png")
                name = "".join(c for c in name if c.isalnum() or c in "-._")[-60:] or f"ref-{i + 1}.png"
                refs_dir.mkdir(parents=True, exist_ok=True)
                (refs_dir / name).write_bytes(raw)
                ref_files.append(name)

            with self.store.lock:
                # max_queue is a per-key limit: the whole queue is unbounded,
                # and jobs take turns between keys, so one key's backlog
                # doesn't lock out the others.
                if self.store.key_depth(self.client_key) >= self.store.max_queue:
                    self._error(
                        429,
                        f"you already have {self.store.max_queue} image jobs "
                        "queued or running; try again in a minute",
                        "queue_full",
                    )
                    return
                position = self.store.depth()
                width = clamp_dim(req.get("width"), 1024)
                height = clamp_dim(req.get("height"), 1024)
                # Every job carries a seed: the caller's (wrapped into the
                # CLI's range) or a fresh random one, so finished images are
                # reproducible and the echo never says "seed: none".
                if isinstance(seed, int):
                    job_seed = seed % SEED_LIMIT
                else:
                    job_seed = secrets.randbelow(SEED_LIMIT)
                notes: list[str] = []
                for dim, want, got in (("width", req.get("width"), width),
                                       ("height", req.get("height"), height),
                                       ("seed", seed, job_seed)):
                    if (isinstance(want, int) and not isinstance(want, bool)
                            and want != got):
                        notes.append(f"{dim} {want} clamped to {got}")
                if style_won:
                    notes.append(f"style '{qwen_opts.get('style')}' runs on "
                                 "qwen (style implies qwen, not h3)")
                data = {
                    "job_id": job_id,
                    "status": "queued",
                    "created": time.time(),
                    "key": self.client_key, "pub": self._pub(),
                    "prompt": prompt,
                    "model": model,
                    "width": width,
                    "height": height,
                    "seed": job_seed,
                    "precision": precision,
                    **qwen_opts,
                    "reference_files": ref_files,
                }
                if notes:
                    data["notes"] = [n[:MAX_NOTE_CHARS] for n in notes[:MAX_NOTES]]
                self.store.store(data)
                self.store.enqueue(job_id)
                queued = True
            log.info("job %s queued at position %d (key=%s, seed=%d)",
                     job_id, position, self.client_key, job_seed)
            out = {
                "job_id": job_id,
                "status": "queued",
                "position": position,
                "model": model,
                "width": data["width"],
                "height": data["height"],
                "seed": job_seed,
                **qwen_opts,
            }
            if notes:
                out["notes"] = data["notes"]
            self._json(202, out)
        except Exception:
            log.exception("failed to create job")
            self._error(500, "could not create job")
            return
        finally:
            if not queued:      # refused (429, a bad reference): no uploaded picture stays (audit M14)
                shutil.rmtree(self.store.job_dir(job_id), ignore_errors=True)

    def do_HEAD(self) -> None:  # noqa: N802
        if urllib.parse.urlparse(self.path).path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._error(404, "unknown path", "not_found")


class ImageHTTPServer(ThreadingHTTPServer):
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
        venv=Path(args.venv),
        models=Path(args.models),
        qwen_models=Path(args.qwen_models),
        lora_dir=Path(args.loras),
        max_queue=args.max_queue,
        retention_h=args.job_retention_hours,
        adopt_fresh_h=args.adopt_fresh_hours,
    )
    problem = store.preflight()
    if problem:
        log.error("preflight: %s", problem)
        return 2
    if not store.qwen_models.is_dir():
        log.warning("preflight: qwen weights not found at %s; qwen jobs "
                    "will fail until fetched there", store.qwen_models)
    Handler.store = store

    store.adopt()
    worker = threading.Thread(target=store.worker, daemon=True, name="h3-worker")
    worker.start()

    httpd = ImageHTTPServer((args.host, args.port), Handler)
    log.info("image service on http://%s:%d (out=%s)", args.host, args.port, store.out)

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
        description="MTPLX host-side H3-Image job service (JSON + PNG).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the job API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8006)
    s.add_argument("--venv", default=str(DEFAULT_VENV))
    s.add_argument("--models", default=str(DEFAULT_MODELS))
    s.add_argument("--qwen-models", default=str(DEFAULT_QWEN_MODELS),
                   help="Qwen models dir (kept separate from H3; shared "
                        "dirs collide on vae/config.json)")
    s.add_argument("--loras", default=str(DEFAULT_LORA_DIR),
                   help="curated LoRA dir with catalog.json (Phase 4)")
    s.add_argument("--out", default=str(DEFAULT_OUT))
    s.add_argument("--max-queue", type=int, default=8,
                   help="max queued+running jobs per key before 429 (total queue is unbounded)")
    s.add_argument("--job-retention-hours", type=float, default=24,
                   help="how long finished jobs and their PNGs are kept")
    s.add_argument("--adopt-fresh-hours", type=float, default=2,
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
