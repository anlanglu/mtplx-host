#!/usr/bin/env python3
"""
local-ai-3d-service.py — host-side image-to-3D generation for Local AI.

Serves Microsoft TRELLIS.2-4B (Apple Silicon port, `trellis-silicon`) as the
same small JSON job API the image and video services use, so every Local AI
client gets 3D generation without a GPU or the ~15 GB of weights. One
serialised worker runs jobs FIFO; clients submit a photo, poll for queue
position, then download the textured GLB.

    POST /v1/jobs                 -> {job_id, status, position}
    GET  /v1/jobs/<id>            -> status (and position while queued)
    GET  /v1/jobs/<id>/model      -> model/gltf-binary when done
    GET  /health                  -> {status: "ok", ready: bool, queue: N, running: id|null}

Memory: before each job the worker takes the host-wide MLX file lock and then
a memory lease from the router (local_ai_lease.py), so the router evicts idle
chat models first and keeps chat from taking the memory while a job runs.

Auth is the router's (hashed keys in ~/.local_ai/router-keys.json plus the admin
key). A job's GLB is only served to the key that submitted it: it is sealed to
that key (local_ai_vault), so the admin key sees the job's status but cannot open it.
Managed by launchd (com.anlanglu.local-ai-3d) and exposed with
`tailscale serve --bg --set-path /3d http://127.0.0.1:8009`.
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

from local_ai_access import may_use
import local_ai_vault as vault
from local_ai_lease import MemoryLease, wait_flock

log = logging.getLogger("local-ai-3d")

HOME = Path.home()
KEY_PREFIX = "mtr_"

DEFAULT_REPO = HOME / ".local_ai" / "trellis-silicon"      # git clone + .venv
DEFAULT_OUT = HOME / ".local_ai" / "trellis-silicon" / "service-out"
KEYS_FILE = HOME / ".local_ai" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".local_ai" / "router.key"

JOB_ID_PREFIX = "t3job_"
MAX_IMAGE_BYTES = 24 * 1024 * 1024
GENERATION_TIMEOUT_S = 3600
PIPELINES = ("512", "1024", "1024_cascade")
TEXTURE_SIZES = (512, 1024, 2048)

# Peak memory use measured on the host (M5 Max/128 GB, 2026-12-02, whole
# system's rise during a job, benchmark/media.py): 21.7 / 31.6 / 34.9 GB.
# Upstream's per-process figures (18.5 / 20.9 / 23.5 GB) missed the export and
# texture stages. The lease adds ~2 GB headroom on top of the measured peak.
LEASE_GB = {"512": 24.0, "1024": 34.0, "1024_cascade": 37.0}

# Hugging Face weights trellis-silicon loads, fetched BEFORE a job takes the
# MLX lock and memory lease, so a multi-hour first download never holds 24+ GB
# of the router's budget while the machine is only waiting on the network.
# (repo, include patterns); the gated ones need `hf auth login` on the host.
PREFETCH = (
    ("microsoft/TRELLIS.2-4B", ()),
    ("microsoft/TRELLIS-image-large", ("ckpts/ss_dec_conv3d_16l8_fp16*",)),
    ("facebook/dinov3-vitl16-pretrain-lvd1689m", ()),
    ("ZhengPeng7/BiRefNet", ()),
)
PREFETCH_TIMEOUT_S = 24 * 3600

MLX_LOCK_FILE = HOME / ".local_ai" / "mlx-generation.lock"
LOCK_WAIT_TIMEOUT_S = 10 * 3600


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

STATUSES = ("queued", "running", "done", "failed")


class JobStore:
    def __init__(self, out: Path, repo: Path, max_queue: int,
                 retention_h: float, adopt_fresh_h: float) -> None:
        self.out = out
        self.repo = repo
        self.max_queue = max_queue
        self.retention_s = retention_h * 3600
        self.adopt_fresh_s = adopt_fresh_h * 3600
        self.lock = threading.Condition()
        self._served: dict[str, int] = {}   # key -> turn it was last served
        self._serve_n = 0
        self._keys: dict[str, str] = {}     # job id -> key name (cache)
        self.queue: list[str] = []
        self.running_id: str | None = None
        self._weights_lock = threading.Lock()
        self._weights_ok = False
        self.weights_error: str | None = None

    @property
    def weights_downloading(self) -> bool:
        return self._weights_lock.locked()

    def ensure_weights(self) -> str | None:
        """Download/verify the model weights; None on success, else a reason.

        Resumable and idempotent (`hf download` skips what is cached). Runs
        outside the MLX lock and memory lease; one download at a time.
        """
        with self._weights_lock:
            if self._weights_ok:
                return None
            hf = self.repo / ".venv" / "bin" / "hf"
            if not hf.exists():
                self.weights_error = f"hf CLI not found at {hf}"
                return self.weights_error
            for repo, includes in PREFETCH:
                cmd = [str(hf), "download", repo]
                for pat in includes:
                    cmd += ["--include", pat]
                log.info("fetching weights: %s", repo)
                try:
                    proc = subprocess.run(
                        cmd, env={**os.environ}, capture_output=True,
                        text=True, timeout=PREFETCH_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    self.weights_error = f"downloading {repo} timed out"
                    return self.weights_error
                except OSError as exc:
                    self.weights_error = f"could not run hf: {exc}"
                    return self.weights_error
                if proc.returncode != 0:
                    tail = (proc.stderr or proc.stdout or "").strip()[-600:]
                    self.weights_error = (
                        f"downloading {repo} failed (gated model not accepted "
                        f"or host not logged in with `hf auth login`?): {tail}")
                    log.warning(self.weights_error)
                    return self.weights_error
            self._weights_ok = True
            self.weights_error = None
            log.info("model weights ready")
            return None

    @property
    def cli(self) -> Path:
        return self.repo / ".venv" / "bin" / "trellis-silicon"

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
            if data["status"] in ("queued", "running"):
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

    def next_job(self) -> str:
        with self.lock:
            while True:
                if self.queue and self.running_id is None:
                    nxt = self.order()[0]
                    self.queue.remove(nxt)
                    self._serve_n += 1
                    self._served[self._key_of(nxt)] = self._serve_n
                    self._keys.pop(nxt, None)
                    self.running_id = nxt
                    return self.running_id
                self.lock.wait(2.0)

    def finish(self) -> None:
        with self.lock:
            self.running_id = None
            self.lock.notify_all()

    # -- execution ---------------------------------------------------------

    def preflight(self) -> str | None:
        """Why jobs cannot run yet, or None. Not fatal: /health reports it."""
        if not self.cli.exists():
            return (f"trellis-silicon CLI not found at {self.cli}; install it "
                    "(see local-ai-host README, 'Image-to-3D generation')")
        return None

    def _acquire_mlx_lock(self, job_id: str) -> object | None:
        """Take the host-wide MLX lock, waiting up to LOCK_WAIT_TIMEOUT_S (woken as soon as
        it is free: local_ai_lease.wait_flock). Returns the open lock file (caller must release),
        or None on timeout."""
        return wait_flock(MLX_LOCK_FILE, LOCK_WAIT_TIMEOUT_S, f"job {job_id}")

    def run(self, data: dict) -> None:
        job_id = data["job_id"]
        d = self.job_dir(job_id)
        out_stem = d / "model"
        out_path = d / "model.glb"

        def fail(msg: str) -> None:
            log.warning("job %s failed: %s", job_id, msg)
            data["status"] = "failed"
            data["error"] = msg[-2000:]
            self.store(data)

        problem = self.preflight()
        if problem:
            fail(problem)
            return

        # Weights first (possibly hours on a slow link) -- before the lock and
        # the memory lease, so nothing else is blocked while we only download.
        wproblem = self.ensure_weights()
        if wproblem:
            fail(wproblem)
            return

        args = [str(self.cli), str(d / data["image_file"]),
                "--seed", str(data["seed"]),
                "--output", str(out_stem),
                "--pipeline-type", data["pipeline_type"],
                "--texture-size", str(data["texture_size"])]
        if data.get("steps"):
            args += ["--steps", str(data["steps"])]
        if not data.get("texture", True):
            args.append("--no-texture")

        lock = self._acquire_mlx_lock(job_id)
        if lock is None:
            fail("timed out waiting for the MLX lock")
            return
        lease = MemoryLease("3d", LEASE_GB[data["pipeline_type"]])
        if not lease.acquire():
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            fail("timed out waiting for the router to free memory for 3D "
                 "generation")
            return

        log.info("job %s: running TRELLIS.2 (%s, tex %s)", job_id,
                 data["pipeline_type"], data["texture_size"])
        try:
            proc = subprocess.run(
                args, env={**os.environ}, capture_output=True, text=True,
                timeout=GENERATION_TIMEOUT_S, cwd=str(d),
            )
        except subprocess.TimeoutExpired:
            fail(f"generation timed out after {GENERATION_TIMEOUT_S}s")
            return
        except OSError as exc:
            fail(f"could not run trellis-silicon: {exc}")
            return
        finally:
            try:
                lease.release()
            finally:                         # the MLX lock is freed whatever release does (review Q2)
                try:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    lock.close()
                except OSError:
                    pass
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "no output").strip()
            fail(f"trellis-silicon exited {proc.returncode}: {tail[-1500:]}")
            return
        if not out_path.exists():
            fail("trellis-silicon finished without writing a GLB")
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


def looks_like_image(raw: bytes) -> str | None:
    """File extension for PNG/JPEG/WebP bytes, else None."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: JobStore
    key_store: KeyStore
    require_auth: bool = True
    max_body: int = 40 * 1024 * 1024

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _bearer(self) -> str:
        raw = self.headers.get("Authorization") or ""
        if raw[:7].lower() == "bearer ":
            return raw[7:].strip()
        return (self.headers.get("x-api-key") or "").strip()

    def _pub(self) -> str | None:
        """Public half of the caller's vault key (stored with the job)."""
        return vault.pub_for(self._bearer()) if self.require_auth else None

    def _authorize(self) -> bool:
        if not self.require_auth:
            self.client_key = "no-auth"
            return True
        name = self.key_store.lookup(self._bearer())
        if name is None:
            self._error(401, "missing or invalid API key; send "
                        "Authorization: Bearer <key>", "unauthorized")
            return False
        self.client_key = name
        return True

    def _json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _error(self, code: int, message: str, kind: str = "3d_error") -> None:
        self._json(code, {"error": {"message": message, "type": kind}})

    def _read_body(self) -> bytes | None:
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
            problem = self.store.preflight()
            with self.store.lock:
                self._json(200, {
                    "status": "ok",
                    "ready": problem is None,
                    **vault.status(),
                    "problem": problem,
                    "weights": ("downloading" if self.store.weights_downloading
                                else "ready" if self.store._weights_ok
                                else "pending"),
                    "weights_error": self.store.weights_error,
                    "queue": len(self.store.queue),
                    "running": self.store.running_id,
                })
            return
        if not self._authorize():
            return

        parts = path.split("/")
        if len(parts) in (4, 5) and parts[1] == "v1" and parts[2] == "jobs":
            job_id = parts[3]
            data = self.store.load(job_id)
            if data is None:
                self._error(404, "unknown job id", "not_found")
                return
            if self.client_key not in (data.get("key"), "admin"):
                self._error(403, "this job belongs to another key", "forbidden")
                return

            if len(parts) == 5 and parts[4] == "model":
                raw, why = (vault.read_artifact(
                    self.store.job_dir(job_id), "model.glb", self._bearer())
                    if data.get("status") == "done" else (None, "missing"))
                if why == "denied":
                    self._error(403, "this result is sealed to the key that "
                                "created it; only that key can open it",
                                "forbidden")
                    return
                if raw is None:
                    self._error(409, f"job is {data.get('status')}, no model yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "model/gltf-binary")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                if self.client_key == data.get("key"):   # `owner` was never defined (audit M9)
                    vault.mark_downloaded(self.store, job_id)
                self.close_connection = True
                return

            out = {
                "job_id": job_id,
                "status": data.get("status"),
                "created": data.get("created"),
                "pipeline_type": data.get("pipeline_type"),
                "texture_size": data.get("texture_size"),
                "seed": data.get("seed"),
            }
            if data.get("status") in ("queued", "running"):
                pos = self.store.position(job_id)
                if pos is not None:
                    out["position"] = pos
                if (data.get("status") == "running"
                        and self.store.weights_downloading):
                    out["phase"] = "downloading_weights"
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
        if not may_use(self.client_key, "3d"):
            self._error(403, "3D generation is restricted; ask the host admin "
                        "to grant this key the 'restricted' class",
                        "model_not_allowed")
            return

        problem = self.store.preflight()
        if problem:
            self._error(503, f"3D generation is not set up on this host yet: "
                        f"{problem}", "not_ready")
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

        b64 = req.get("image_base64")
        if not isinstance(b64, str) or not b64:
            self._error(400, "'image_base64' (PNG/JPEG/WebP) is required")
            return
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            self._error(400, "'image_base64' is not valid base64")
            return
        if len(raw) > MAX_IMAGE_BYTES:
            self._error(400, f"image exceeds {MAX_IMAGE_BYTES // 1024 // 1024} MB")
            return
        ext = looks_like_image(raw)
        if ext is None:
            self._error(400, "image must be PNG, JPEG or WebP")
            return

        pipeline = req.get("pipeline_type", "512")
        if pipeline not in PIPELINES:
            self._error(400, f"'pipeline_type' must be one of {', '.join(PIPELINES)}")
            return
        tex = req.get("texture_size", 1024)
        if tex not in TEXTURE_SIZES:
            self._error(400, f"'texture_size' must be one of {TEXTURE_SIZES}")
            return
        seed = req.get("seed", 42)
        if not isinstance(seed, int) or isinstance(seed, bool):
            self._error(400, "'seed' must be an integer")
            return
        steps = req.get("steps")
        if steps is not None and (not isinstance(steps, int)
                                  or isinstance(steps, bool)
                                  or not 4 <= steps <= 50):
            self._error(400, "'steps' must be an integer from 4 to 50")
            return
        texture = req.get("texture", True)
        if not isinstance(texture, bool):
            self._error(400, "'texture' must be true or false")
            return

        job_id = JOB_ID_PREFIX + secrets.token_urlsafe(9)
        try:
            with self.store.lock:
                if self.store.key_depth(self.client_key) >= self.store.max_queue:
                    self._error(429, f"you already have {self.store.max_queue} "
                                "3D jobs queued or running; try again later", "queue_full")
                    return
                position = self.store.depth()
                d = self.store.job_dir(job_id)
                d.mkdir(parents=True, exist_ok=True)
                image_file = f"input.{ext}"
                (d / image_file).write_bytes(raw)
                data = {
                    "job_id": job_id, "status": "queued",
                    "created": time.time(), "key": self.client_key, "pub": self._pub(),
                    "image_file": image_file, "seed": seed,
                    "pipeline_type": pipeline, "texture_size": tex,
                    "texture": texture,
                }
                if steps:
                    data["steps"] = steps
                self.store.store(data)
                self.store.enqueue(job_id)
            log.info("job %s queued at position %d (key=%s)", job_id,
                     position, self.client_key)
            self._json(202, {"job_id": job_id, "status": "queued",
                             "position": position,
                             "pipeline_type": pipeline, "texture_size": tex})
        except Exception:
            log.exception("failed to create job")
            self._error(500, "could not create job")

    def do_HEAD(self) -> None:  # noqa: N802
        if urllib.parse.urlparse(self.path).path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._error(404, "unknown path", "not_found")


class ThreeDHTTPServer(ThreadingHTTPServer):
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
        log.error("refusing to serve %s without API keys; pass "
                  "--allow-insecure if you really mean it", args.host)
        return 2

    Handler.key_store = KeyStore(ensure_admin_key())
    Handler.require_auth = not args.no_auth
    Handler.max_body = int(args.max_body_mb * 1024 * 1024)

    store = JobStore(out=Path(args.out), repo=Path(args.repo),
                     max_queue=args.max_queue,
                     retention_h=args.job_retention_hours,
                     adopt_fresh_h=args.adopt_fresh_hours)
    problem = store.preflight()
    if problem:
        # Keep serving: /health says ready=false, POST answers 503 until the
        # CLI is installed (no restart needed).
        log.warning("not ready: %s", problem)
    Handler.store = store

    store.adopt()
    if problem is None:
        threading.Thread(target=store.ensure_weights, daemon=True,
                         name="t3-weights").start()
    threading.Thread(target=store.worker, daemon=True, name="t3-worker").start()

    httpd = ThreeDHTTPServer((args.host, args.port), Handler)
    log.info("3D service on http://%s:%d (out=%s)", args.host, args.port, store.out)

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
        description="Local AI host-side TRELLIS.2 image-to-3D job service.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the job API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8009)
    s.add_argument("--repo", default=str(DEFAULT_REPO),
                   help="trellis-silicon checkout (with .venv)")
    s.add_argument("--out", default=str(DEFAULT_OUT))
    s.add_argument("--max-queue", type=int, default=8)
    s.add_argument("--job-retention-hours", type=float, default=48)
    s.add_argument("--adopt-fresh-hours", type=float, default=2)
    s.add_argument("--max-body-mb", type=int, default=40)
    s.add_argument("--no-auth", action="store_true")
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
