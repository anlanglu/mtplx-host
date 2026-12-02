#!/usr/bin/env python3
"""
mtplx-image-service.py — host-side image generation for MTPLX.

Serves the MiniMax H3-Image model (via the h3-image-mlx CLI in
~/.mtplx/h3-image-mlx/.venv) as a small JSON job API, so every MTPLX
client — cheap Macs, Windows machines, anything with an OpenCode plugin —
gets image generation without downloading 49 GB of weights or needing
Apple Silicon. One serialised worker runs jobs FIFO; clients submit a job,
poll for queue position, then download the PNG when it is ready.

    POST /v1/jobs                 -> {job_id, status, position}
    GET  /v1/jobs/<id>            -> status (and position while queued)
    GET  /v1/jobs/<id>/image      -> image/png when done
    GET  /health                  -> {status: "ok", queue: N, running: id|null}

API keys are the same as the router's: Authorization: Bearer <key>, checked
against the sha256 hashes in ~/.mtplx/router-keys.json plus the admin key in
~/.mtplx/router.key. A job's PNG is only served to the key that submitted
it (or the admin key).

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
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mtplx_access import may_use
from mtplx_lease import MemoryLease

log = logging.getLogger("mtplx-image")

HOME = Path.home()
KEY_PREFIX = "mtr_"

DEFAULT_VENV = HOME / ".mtplx" / "h3-image-mlx" / ".venv"
DEFAULT_MODELS = HOME / ".mtplx" / "h3-image-mlx" / "models"
DEFAULT_OUT = HOME / ".mtplx" / "h3-image-mlx" / "service-out"
KEYS_FILE = HOME / ".mtplx" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".mtplx" / "router.key"

JOB_ID_PREFIX = "h3job_"
MIN_DIM, MAX_DIM, DIM_STEP = 256, 4096, 32
MAX_REFERENCE_IMAGES = 16
MAX_REFERENCE_BYTES = 16 * 1024 * 1024   # per image, decoded
GENERATION_TIMEOUT_S = 1800

# Single host-wide lock so an H3-Image job and an H3-Video job never run at
# the same time: their working sets (~46 GB + ~85 GB) do not fit together
# in 128 GB of unified memory, and thrashing would stall both queues.
# mtplx-video-service.py takes the same lock file.
MLX_LOCK_FILE = HOME / ".mtplx" / "mlx-generation.lock"
LOCK_WAIT_TIMEOUT_S = 10 * 3600
# Memory the router reserves for one image job (weights ~46 GB + working set).
LEASE_GB = 52.0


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

STATUSES = ("queued", "running", "done", "failed")


class JobStore:
    def __init__(
        self,
        out: Path,
        venv: Path,
        models: Path,
        max_queue: int,
        retention_h: float,
        adopt_fresh_h: float,
    ) -> None:
        self.out = out
        self.venv = venv
        self.models = models
        self.max_queue = max_queue
        self.retention_s = retention_h * 3600
        self.adopt_fresh_s = adopt_fresh_h * 3600
        self.lock = threading.Condition()
        self.queue: list[str] = []          # job ids awaiting a worker slot
        self.running_id: str | None = None

    # -- persistence -------------------------------------------------------

    def job_dir(self, job_id: str) -> Path:
        return self.out / job_id

    def load(self, job_id: str) -> dict | None:
        try:
            data = json.loads((self.job_dir(job_id) / "job.json").read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("status") not in STATUSES:
            return None
        return data

    def store(self, data: dict) -> None:
        d = self.job_dir(data["job_id"])
        d.mkdir(parents=True, exist_ok=True)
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
            if now - float(data.get("created", 0)) > self.retention_s:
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

    def prune(self) -> None:
        """Drop job dirs older than the retention window."""
        now = time.time()
        for d in self.out.iterdir():
            try:
                data = json.loads((d / "job.json").read_text())
            except (OSError, json.JSONDecodeError):
                shutil.rmtree(d, ignore_errors=True)
                continue
            if now - float(data.get("created", 0)) > self.retention_s:
                shutil.rmtree(d, ignore_errors=True)
                log.info("pruned job dir %s", d.name)

    # -- queue state -------------------------------------------------------

    def position(self, job_id: str) -> int | None:
        with self.lock:
            if job_id in self.queue:
                return self.queue.index(job_id)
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
                    self.running_id = self.queue.pop(0)
                    return self.running_id
                if self.running_id is None:
                    self.lock.wait(2.0)

    def finish(self) -> None:
        with self.lock:
            self.running_id = None
            self.lock.notify_all()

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

    def _acquire_mlx_lock(self, job_id: str) -> object | None:
        """Take the host-wide MLX lock, waiting up to LOCK_WAIT_TIMEOUT_S.

        Returns the open lock file (caller must release), or None on timeout.
        """
        deadline = time.time() + LOCK_WAIT_TIMEOUT_S
        while True:
            fh = open(MLX_LOCK_FILE, "a+")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except OSError:
                fh.close()
                if time.time() >= deadline:
                    return None
                log.info("job %s: waiting for MLX lock (image/video job running)",
                         job_id)
                time.sleep(30)

    def _reference_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "refs"

    def run(self, data: dict) -> None:
        """Run one generation in a serialised worker; caller owns the slot."""
        job_id = data["job_id"]
        d = self.job_dir(job_id)
        out_path = d / "output.png"

        def fail(msg: str) -> None:
            log.warning("job %s failed: %s", job_id, msg)
            data["status"] = "failed"
            data["error"] = msg[-2000:]
            self.store(data)

        args = [
            str(self.venv / "bin" / "h3-image-mlx"), "generate",
            "--model", "h3",
            "--models", str(self.models),
            "--precision", data.get("precision", "int8"),
            "--dit-mode", "stream",
            "--prompt", str(data["prompt"]),
            "--output", str(out_path),
            "--width", str(data["width"]),
            "--height", str(data["height"]),
        ]
        if isinstance(data.get("seed"), int):
            args += ["--seed", str(data["seed"])]
        refs_dir = self._reference_dir(job_id)
        for name in data.get("reference_files", []):
            args += ["--reference", str(refs_dir / name)]

        lock = self._acquire_mlx_lock(job_id)
        if lock is None:
            fail("timed out waiting for the MLX lock (another generation "
                 f"held it for over {LOCK_WAIT_TIMEOUT_S // 3600} h)")
            return

        lease = MemoryLease("image", LEASE_GB)
        if not lease.acquire():
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            fail("timed out waiting for the router to free memory for image "
                 "generation")
            return

        env = {**os.environ, "H3_ASYNC": "1", "H3_PREFETCH": "1"}
        log.info("job %s: running generation (%sx%s, %d refs)",
                 job_id, data["width"], data["height"],
                 len(data.get("reference_files", [])))
        try:
            try:
                proc = subprocess.run(
                    args, env=env, capture_output=True, text=True,
                    timeout=GENERATION_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                fail(f"generation timed out after {GENERATION_TIMEOUT_S}s")
                return
            except OSError as exc:
                fail(f"could not run h3-image-mlx: {exc}")
                return
        finally:
            lease.release()
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except OSError:
                pass
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "no output").strip()
            fail(f"h3-image-mlx exited {proc.returncode}: {tail[-1500:]}")
            return
        if not out_path.exists():
            fail("h3-image-mlx finished without writing a file")
            return
        data["status"] = "done"
        data.pop("error", None)
        self.store(data)
        log.info("job %s: done (%s, %.1fs)", job_id, out_path,
                 time.time() - float(data.get("created", time.time())))

    def worker(self) -> None:
        while True:
            job_id = self.next_job()
            data = self.load(job_id)
            if data is None or data.get("status") != "queued":
                self.finish()
                continue
            data["status"] = "running"
            self.store(data)
            try:
                self.run(data)
            except Exception:  # noqa: BLE001 — keep the worker alive
                log.exception("job %s: unexpected worker error", job_id)
                data = self.load(job_id) or data
                data["status"] = "failed"
                data["error"] = "internal service error"
                self.store(data)
            finally:
                self.finish()


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


def clamp_dim(value: object, fallback: int) -> int:
    raw = value if isinstance(value, int) else fallback
    raw = min(MAX_DIM, max(MIN_DIM, raw))
    return max(MIN_DIM, round(raw / DIM_STEP) * DIM_STEP)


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
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            with self.store.lock:
                self._json(200, {
                    "status": "ok",
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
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
                img = self.store.job_dir(job_id) / "output.png"
                if data.get("status") != "done" or not img.exists():
                    self._error(409, f"job is {data.get('status')}, no image yet")
                    return
                raw = img.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True
                return

            out = {
                "job_id": job_id,
                "status": data.get("status"),
                "created": data.get("created"),
                "width": data.get("width"),
                "height": data.get("height"),
                "seed": data.get("seed"),
            }
            if data.get("status") in ("queued", "running"):
                pos = self.store.position(job_id)
                if pos is not None:
                    out["position"] = pos
            if data.get("error"):
                out["error"] = data["error"]
            self._json(200, out)
            return

        if path == "/v1/queue":
            with self.store.lock:
                self._json(200, {
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
                    "max_queue": self.store.max_queue,
                })
            return

        self._error(404, "unknown path", "not_found")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if not self._authorize():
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

        prompt = req.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._error(400, "'prompt' must be a non-empty string")
            return
        if len(prompt) > 4000:
            self._error(400, "'prompt' must be at most 4000 characters")
            return

        precision = req.get("precision", "int8")
        if precision not in ("int8",):
            self._error(400, "only --precision int8 is served (host memory)")
            return

        seed = req.get("seed")
        if seed is not None and not isinstance(seed, int):
            self._error(400, "'seed' must be an integer")
            return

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
                if self.store.depth() >= self.store.max_queue:
                    self._error(
                        429,
                        f"image queue is full ({self.store.max_queue} jobs); "
                        "try again in a minute",
                        "queue_full",
                    )
                    return
                position = self.store.depth()
                data = {
                    "job_id": job_id,
                    "status": "queued",
                    "created": time.time(),
                    "key": self.client_key,
                    "prompt": prompt,
                    "width": clamp_dim(req.get("width"), 1024),
                    "height": clamp_dim(req.get("height"), 1024),
                    "precision": precision,
                    "reference_files": ref_files,
                }
                if isinstance(seed, int):
                    data["seed"] = seed
                self.store.store(data)
                self.store.enqueue(job_id)
            log.info("job %s queued at position %d (key=%s)",
                     job_id, position, self.client_key)
            self._json(202, {
                "job_id": job_id,
                "status": "queued",
                "position": position,
                "width": data["width"],
                "height": data["height"],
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
        max_queue=args.max_queue,
        retention_h=args.job_retention_hours,
        adopt_fresh_h=args.adopt_fresh_hours,
    )
    problem = store.preflight()
    if problem:
        log.error("preflight: %s", problem)
        return 2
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
    s.add_argument("--out", default=str(DEFAULT_OUT))
    s.add_argument("--max-queue", type=int, default=8,
                   help="max queued+running jobs before 429")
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
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
