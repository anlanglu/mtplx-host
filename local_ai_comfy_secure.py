"""Per-user access, sealed storage and downloads for the ComfyUI MCP wrapper.

The kit server (comfyui-mcp/server.py) was written for ONE person on their own
machine: no sign-in, every tool trusts every caller, results are host file
paths, prompts and images are plain files. local-ai-comfy-mcp.py serves it to the
friends over the public Funnel, so this module puts the host's usual rules
around it WITHOUT editing the kit (see SECURITY.md, "ComfyUI kit"):

* Sign-in. Every request except /health and /v1/queue needs a router key
  (``Authorization: Bearer <key>``) whose class allows the "comfy" capability.
* Ownership. Each job is stamped with the key name that submitted it; job ids
  of other people are "unknown", the kit's host-wide listings are replaced by
  per-owner ones, and the tools that start/stop the shared ComfyUI process or
  read arbitrary host files are admin-only.
* Sealing. When a job finishes, its outputs and its settings (prompt, graph)
  are sealed to the owner's key with the same MTXV1 scheme as image/video/3D
  (local_ai_vault), and every plain copy the kit and ComfyUI made is deleted.
  Jobs are deleted 48 h after they finish, or 1 h after the owner's last
  download (the vault rules).
* Downloads. Results are never host paths. A finished job has handles
  ``job:<id>/<file>``; ``GET /v1/jobs/<id>/files/<file>`` (Bearer) streams the
  decrypted file, and the ``fetch_output`` tool returns small images inline.
* Reviews. The ``review_image`` tool has a host vision model look at one of the
  caller's own images (a handle), with local_ai_review.py (the image service's
  /v1/review until it was retired on 2026-12-19): run on the router with the
  admin key, credited to the caller, nothing written to disk.
* Uploads. ``POST /v1/uploads`` stores an input image sealed to the caller and
  returns ``upload:<id>/<file>``; a handle (output or upload) can be passed
  wherever a tool takes an image path. Raw host paths are refused for non-admin
  callers.

Not covered (and said so in SECURITY.md): a queued or running job is plain
in memory and in ComfyUI's input/output folders until it finishes, and the
host sees prompts and keys while it handles a request.

Raw API keys are only ever held in memory for the duration of a job.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import local_ai_review as review
import local_ai_vault as vault
from local_ai_access import may_use

log = logging.getLogger("comfy-secure")

HOME = Path.home()
KEYS_FILE = HOME / ".local_ai" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".local_ai" / "router.key"
JOBS_ROOT = Path(os.environ.get("COMFY_JOBS_DIR", str(HOME / ".local_ai" / "comfy-jobs")))
def _public_url() -> str:
    """This host's public URL. setup/newhost.py writes ~/.local_ai/public-url on a new host, so
    download links are right before the repos are re-pointed with setup/set-host-url.sh."""
    try:
        u = (HOME / ".local_ai" / "public-url").read_text().strip().rstrip("/")
        if u.startswith("https://"):
            return u
    except OSError:
        pass
    return "https://mtplx-host.taild96075.ts.net"


PUBLIC_BASE = os.environ.get("COMFY_PUBLIC_BASE", _public_url() + "/comfy")
CAPABILITY = "comfy"
UPLOAD_RETENTION_S = 24 * 3600
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
INLINE_MAX_MB = 8
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".avif"}
OPEN_PATHS = ("/health", "/v1/queue")          # no key: names and ages only
INFRA_TOOLS = {"start_comfyui", "stop_comfyui", "unload_models", "inspect_gguf",
               # Image sequences and processing chains run in detached workers that skip this
               # wrapper (no owner, no lease, no sealing) and their runs are shared by everyone,
               # so they are the owner's only (audit 2026-12-11, M2 and M4). Their registered
               # definitions (list_*, inspect_processing_chain) stay open.
               "run_image_sequence", "get_image_sequence_status", "pause_image_sequence",
               "resume_image_sequence", "export_image_sequence", "run_processing_chain",
               "get_processing_chain_status", "pause_processing_chain", "resume_processing_chain",
               "fork_processing_chain",
               # writes its result to the kit's shared outputs folder in the clear (M8)
               "mix_video_audio"}
# Inputs that name a file ComfyUI loads: a non-admin override could pick another person's upload
# from the shared input folder (audit M3)
FILE_WIDGETS = {"image", "images", "video", "file", "audio", "upload", "filename", "path", "mask"}
JOB_ID_TOOLS = {"get_job_status", "wait_for_job", "cancel_job", "resume_finishing"}
HANDLE_RE = re.compile(r"^(job|upload):([A-Za-z0-9-]{4,40})/([^/\\]{1,200})$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_pending: "contextvars.ContextVar[list | None]" = contextvars.ContextVar(
    "comfy_pending_tmp", default=None)                # materialised inputs awaiting a job
_current = threading.local()                          # the job the worker thread is running


class SecureError(Exception):
    """Raised inside tools; the wrapper turns it into the kit's ToolError."""


# --------------------------------------------------------------------------- keys

@dataclass
class Caller:
    name: str
    raw: str          # the API key: memory only, never stored
    pub: str | None   # vault public key derived from it

    @property
    def admin(self) -> bool:
        return self.name == "admin"

    @property
    def tag(self) -> str:
        return hashlib.sha256(self.name.encode()).hexdigest()[:16]


class KeyStore:
    """Named keys from router-keys.json, re-read when the file changes."""

    def __init__(self, keys_file: Path = KEYS_FILE, admin_file: Path = ADMIN_KEY_FILE) -> None:
        self.keys_file, self.admin_file = keys_file, admin_file
        self._mtime = -1.0
        self._keys: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _admin(self) -> str:
        try:
            return self.admin_file.read_text().strip()
        except OSError:
            return ""

    def _reload(self) -> None:
        try:
            mtime = self.keys_file.stat().st_mtime
        except OSError:
            mtime = -1.0
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self.keys_file.read_text())
        except (OSError, json.JSONDecodeError):
            data = {}
        keys = data.get("keys") if isinstance(data, dict) else None
        self._keys = keys if isinstance(keys, dict) else {}
        self._mtime = mtime

    def lookup(self, presented: str) -> str | None:
        if not presented:
            return None
        admin = self._admin()
        if admin and hmac.compare_digest(presented, admin):
            return "admin"
        digest = hashlib.sha256(presented.encode()).hexdigest()
        with self._lock:
            self._reload()
            for name, meta in self._keys.items():
                stored = str(meta.get("hash", ""))
                if stored and hmac.compare_digest(digest, stored):
                    return name
        return None


KEYS = KeyStore()


def bearer(headers) -> str:
    raw = headers.get("authorization") or headers.get("Authorization") or ""
    if raw[:7].lower() == "bearer ":
        return raw[7:].strip()
    return (headers.get("x-api-key") or "").strip()


def identify(headers) -> Caller | None:
    raw = bearer(headers)
    name = KEYS.lookup(raw)
    if name is None:
        return None
    return Caller(name, raw, vault.pub_for(raw))


def current_caller() -> Caller | None:
    """The caller of the MCP tool being run (from the HTTP request behind it)."""
    try:
        from mcp.server.lowlevel.server import request_ctx
        req = request_ctx.get().request
    except Exception:  # noqa: BLE001 — no request context (worker thread, tests)
        return None
    return identify(req.headers) if req is not None else None


# --------------------------------------------------------------------------- auth middleware

class AuthMiddleware:
    """Pure ASGI: refuse any HTTP request without a valid key and capability."""

    def __init__(self, app) -> None:
        self.app = app

    async def _deny(self, send, code: int, message: str, kind: str) -> None:
        body = json.dumps({"error": {"message": message, "type": kind}}).encode()
        await send({"type": "http.response.start", "status": code, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in OPEN_PATHS:
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        caller = identify(headers)
        if caller is None:
            return await self._deny(send, 401, "missing or invalid API key; send Authorization: "
                                    "Bearer <key>", "unauthorized")
        if not may_use(caller.name, CAPABILITY):
            return await self._deny(send, 403, "this key may not use the ComfyUI kit", "forbidden")
        return await self.app(scope, receive, send)


# --------------------------------------------------------------------------- job store

def job_dir(job_id: str) -> Path:
    return JOBS_ROOT / re.sub(r"[^a-zA-Z0-9-]", "", job_id)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    tmp.replace(path)


def _meta(job_id: str) -> dict | None:
    try:
        return json.loads((job_dir(job_id) / "job.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None


class _Store:
    """The small interface local_ai_vault.mark_downloaded wants."""
    lock = threading.RLock()

    @staticmethod
    def load(job_id: str):
        return _meta(job_id)

    @staticmethod
    def store(data: dict) -> None:
        _write_json(job_dir(data["job_id"]) / "job.json", data)


def _owner_of(server, job_id: str) -> str | None:
    j = server.JOBS.get(job_id)
    if j is not None:
        return j.get("_owner")
    m = _meta(job_id)
    return m.get("owner") if m else None


def require_owner(server, job_id: str, *, allow_admin: bool = False) -> None:
    c = current_caller()
    if c is None:
        raise SecureError("sign-in required")
    owner = _owner_of(server, str(job_id))
    if owner is None or not (owner == c.name or (allow_admin and c.admin)):
        raise SecureError(f"unknown job_id {job_id}")


class _SealingEvent(threading.Event):
    """The kit's per-job 'done' event. Setting it first seals the job's files
    and settings, so no waiter ever sees a finished job whose outputs are still
    plain files or host paths."""

    def __init__(self, job: dict) -> None:
        super().__init__()
        self._job = job

    def set(self) -> None:  # noqa: A003
        if not self.is_set():
            finish_job(_SERVER, self._job)
        super().set()


_SERVER = None   # the kit module, set by install()


class OwnedJobs(dict):
    """server.JOBS that stamps each new job with the submitting key."""

    def __setitem__(self, key, job):
        if isinstance(job, dict) and "_owner" not in job and not job.get("_recovered"):
            c = current_caller()
            parent = self.get(job.get("parent_job")) if job.get("parent_job") else None
            cur = getattr(_current, "job", None)
            if c is not None:
                job["_owner"], job["_pub"], job["_raw"] = c.name, c.pub, c.raw
            elif parent is not None and parent.get("_owner"):
                job["_owner"], job["_pub"], job["_raw"] = (
                    parent["_owner"], parent.get("_pub"), parent.get("_raw"))
            elif cur is not None and cur.get("_owner"):
                job["_owner"], job["_pub"], job["_raw"] = (
                    cur["_owner"], cur.get("_pub"), cur.get("_raw"))
            if "_owner" in job:
                pend = _pending.get()
                job["_tmp_inputs"] = list(pend) if pend else []
                if pend:
                    pend.clear()
                job["_done"] = _SealingEvent(job)
                _write_json(job_dir(str(key)) / "job.json", {
                    "job_id": str(key), "owner": job["_owner"], "status": "queued",
                    "workflow": job.get("workflow"), "created": time.time(), "files": []})
        super().__setitem__(key, job)


# --------------------------------------------------------------------------- handles

def _resolve_dir_for_handle(kind: str, hid: str, caller: Caller) -> Path:
    if kind == "job":
        meta = _meta(hid)
        if not meta or meta.get("owner") != caller.name:
            raise SecureError(f"unknown handle job:{hid}")
        return job_dir(hid)
    d = JOBS_ROOT / "_uploads" / caller.tag / re.sub(r"[^a-zA-Z0-9-]", "", hid)
    if not d.is_dir():
        raise SecureError(f"unknown handle upload:{hid}")
    return d


def read_handle(handle: str, caller: Caller) -> tuple[bytes, str]:
    m = HANDLE_RE.match(handle)
    if not m:
        raise SecureError(f"not a handle: {handle!r}")
    kind, hid, name = m.groups()
    d = _resolve_dir_for_handle(kind, hid, caller)
    data, why = vault.read_artifact(d, name, caller.raw)
    if why == "denied":
        raise SecureError("this item is sealed to a different key")
    if data is None:
        raise SecureError(f"no such file: {handle}")
    return data, name


def materialize(handle: str, caller: Caller) -> str:
    """Decrypt a handle into a private temp folder; the path stays valid until
    the job that uses it finishes (finish_job deletes it)."""
    data, name = read_handle(handle, caller)
    d = JOBS_ROOT / "_tmp" / caller.tag / uuid.uuid4().hex[:12]
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / name
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    pend = _pending.get()
    if pend is None:
        pend = []
        _pending.set(pend)
    pend.append(str(d))
    return str(p)


def _map_handles(obj, caller: Caller):
    """Replace every handle string anywhere in the tool arguments by a path."""
    if isinstance(obj, str):
        return materialize(obj, caller) if HANDLE_RE.match(obj) else obj
    if isinstance(obj, list):
        return [_map_handles(v, caller) for v in obj]
    if isinstance(obj, dict):
        return {k: _map_handles(v, caller) for k, v in obj.items()}
    return obj


def _inside_tmp(path: Path, caller_tag: str) -> bool:
    root = (JOBS_ROOT / "_tmp" / caller_tag).resolve()
    try:
        path.resolve().relative_to(root)
        return True
    except (ValueError, OSError):
        return False


def _check_path_allowed(path) -> None:
    """Non-admin callers (and their jobs) may only read images that came from
    one of their own handles."""
    p = Path(str(path)).expanduser()
    c = current_caller()
    if c is not None:
        if c.admin or _inside_tmp(p, c.tag):
            return
        raise SecureError("host file paths are not accepted: upload the image "
                          "(comfy_upload) and pass its upload: handle")
    job = getattr(_current, "job", None)
    if job is not None:
        if job.get("_owner") == "admin":
            return
        owner = job.get("_owner")
        if owner and _inside_tmp(p, hashlib.sha256(owner.encode()).hexdigest()[:16]):
            return
    raise SecureError("host file paths are not accepted for this job")


def _check_arg_paths(obj, c: "Caller") -> None:
    """Non-admin tool arguments, after handles became paths: no host path anywhere in them
    (audit 2026-12-11, M1). Only images went through _check_image/_upload_image; videos and audio
    (postprocess_saved_output, refine/extract video, audio tracks, sequence guides and exports)
    reached ffmpeg and ComfyUI unchecked. A string that looks like a path is refused whether or not
    it exists, so the answer never tells which host files exist; one with a separator that names
    an existing file (relative to the kit's folder) is refused too. The caller's own decrypted
    handles (in its _tmp folder) pass."""
    if isinstance(obj, dict):
        for v in obj.values():
            _check_arg_paths(v, c)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _check_arg_paths(v, c)
    elif isinstance(obj, str) and 0 < len(obj) <= 4096 and "\n" not in obj:
        s = obj.strip()
        if s.lower().startswith("file:"):
            s = re.sub(r"^file:(//)?", "", s, flags=re.I)
        pathy = s.startswith(("/", "~", "../", "./", "..\\")) or re.match(r"^[A-Za-z]:[\\/]", s)
        if not pathy and ("/" in s or "\\" in s):
            try:
                pathy = Path(s).expanduser().exists()
            except (OSError, ValueError):
                pathy = False
        if pathy and not _inside_tmp(Path(s).expanduser(), c.tag):
            raise SecureError("host file paths are not accepted: upload the file (comfy_upload) "
                              "and pass its upload: handle, or pass a job: handle")


def _check_overrides(tool: str, kwargs: dict) -> None:
    """Non-admin: no node override may pick a file input, and the file loaders' schema (whose
    choices list everyone's uploads in ComfyUI's shared input folder) is not shown (audit M3)."""
    ov = kwargs.get("node_overrides")
    if isinstance(ov, dict):
        for node, widgets in ov.items():
            for w in (widgets or {}) if isinstance(widgets, dict) else ():
                if str(w).lower() in FILE_WIDGETS:
                    raise SecureError(f"node_overrides may not set the file input {w!r} (node "
                                      f"{node}): pass your file as an upload: handle instead")
    if tool == "get_node_info":
        cls = str(kwargs.get("class_type") or "")
        if cls.lower().startswith("load") or "upload" in cls.lower():
            raise SecureError(f"{cls}: the file loaders' details are not shown on this shared "
                              "host (they list other people's files)")


# --------------------------------------------------------------------------- sealing at finish

def _safe(name: str) -> str:
    return SAFE_NAME_RE.sub("_", name)[:120] or "file"


def _unlink(path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _redact_paths(obj, roots: list[str]):
    if isinstance(obj, str):
        for r in roots:
            if r and obj.startswith(r):
                return "[host path removed]/" + Path(obj).name
        return obj
    if isinstance(obj, list):
        return [_redact_paths(v, roots) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_paths(v, roots) for k, v in obj.items()}
    return obj


def _host_roots(server) -> list[str]:
    return sorted({str(p) for p in (
        server.OUTPUTS_DIR, server.OUTPUT_DIR, server.TOOLS_DIR, server.COMFY_DIR,
        Path.home() / ".local_ai") if p}, key=len, reverse=True)


def finish_job(server, job: dict) -> None:
    """Seal a finished job's files and settings to its owner and delete every
    plain copy. Runs in the worker thread, in a finally: it must not raise."""
    try:
        _finish_job(server, job)
    except Exception:  # noqa: BLE001
        log.exception("sealing job %s failed", job.get("job_id"))


def _graph_names(graph) -> set:
    """Every string input in a ComfyUI API graph (file names among them)."""
    out = set()
    if isinstance(graph, dict):
        for node in graph.values():
            for v in ((node or {}).get("inputs") or {}).values() if isinstance(node, dict) else ():
                if isinstance(v, str):
                    out.add(v)
    return out


def _finish_job(server, job: dict) -> None:
    jid = str(job["job_id"])
    if job.get("status") in ("queued", "starting_comfyui", "submitted", "running"):
        return
    owner, pub = job.get("_owner"), job.get("_pub")
    d = job_dir(jid)
    d.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    roots = _host_roots(server)

    # 1. gather the outputs into the job folder (plain for a moment), then seal
    def adopt(path) -> str | None:
        src = Path(str(path))
        if not src.is_file():
            return None
        name = _safe(src.name)
        dest = d / name
        n = 1
        while dest.exists() or (d / (name + vault.SUFFIX)).exists():
            n += 1
            dest = d / f"{src.stem}_{n}{src.suffix}"
            name = dest.name
        shutil.copy2(src, dest)
        files.append(name)
        return name

    handle_of: dict[str, str] = {}
    for key in ("output_files", "still_frames", "mask_files"):
        for p in job.get(key) or []:
            name = adopt(p)
            if name:
                handle_of[str(p)] = f"job:{jid}/{name}"
    for a in job.get("artifacts") or []:
        p = a.get("path") if isinstance(a, dict) else None
        if p and str(p) not in handle_of:
            name = adopt(p)
            if name:
                handle_of[str(p)] = f"job:{jid}/{name}"

    # 2. the request: settings, prompt, executed graph, notes
    manifest = {k: job[k] for k in (
        "settings", "executed_graph", "notes", "finishing", "export", "audio", "routing",
        "runtime_controls", "finishing_reports", "audio_reports", "error") if k in job}
    manifest["workflow"] = job.get("workflow")
    (d / "manifest.json").write_text(json.dumps(manifest, default=str, ensure_ascii=False))

    sealed = False
    if vault.AVAILABLE and pub:
        vault.seal_dir(d, pub)
        sealed = not vault.has_plaintext(d)
    else:
        log.warning("job %s of %r is NOT sealed (no vault key / library)", jid, owner)

    # 3. every plain copy the kit and ComfyUI made
    for p in list(handle_of):
        _unlink(p)
    prefix = f"{job.get('workflow')}_{jid}"
    for base in (server.OUTPUT_DIR, server.COMFY_DIR / "temp"):
        if base.is_dir():
            for f in base.rglob(prefix + "*"):
                if f.is_file():
                    _unlink(f)
    _unlink(server.TOOLS_DIR / "runs" / f"{jid}.json")
    for name in getattr(_current, "uploads", []):
        _unlink(server.COMFY_DIR / "input" / name)
    _current.uploads = []
    # files the kit staged into ComfyUI's input folder itself (videos copied for a refine, a
    # frame extract or a post-process) and named in the job's graph, and audio receipts written
    # while it ran: plain copies the upload list never saw (audit M8)
    inp = server.COMFY_DIR / "input"
    for name in _graph_names(job.get("executed_graph") or job.get("_graph")):
        if name.startswith("agent_") and "/" not in name and "\\" not in name:
            _unlink(inp / name)
    t0 = float(job.get("t0") or 0)
    for base in {Path(str(server.OUTPUT_DIR)), server.TOOLS_DIR / "outputs"}:
        if t0 and base.is_dir():
            for f in base.rglob("*.audio.json"):
                try:
                    if f.stat().st_mtime >= t0 - 1:
                        _unlink(f)
                except OSError:
                    pass
    for tmp in job.get("_tmp_inputs") or []:
        shutil.rmtree(tmp, ignore_errors=True)
    job["_tmp_inputs"] = []

    # 4. what stays in memory and in the tool results: handles, never paths
    for key in ("output_files", "still_frames", "mask_files"):
        if key in job:
            job[key] = [handle_of.get(str(p), "[host path removed]") for p in job[key]]
    if job.get("artifacts"):
        job["artifacts"] = [dict(a, path=handle_of.get(str(a.get("path")), "[host path removed]"))
                            for a in job["artifacts"] if isinstance(a, dict)]
    for key in ("settings", "executed_graph", "_values", "_graph", "manifest_path"):
        job.pop(key, None)
    sealed_names = sorted({n for n in files})
    job["downloads"] = [{"handle": f"job:{jid}/{n}", "url": f"{PUBLIC_BASE}/v1/jobs/{jid}/files/{n}"}
                        for n in sealed_names]
    job["sealed"] = sealed

    meta = _meta(jid) or {"job_id": jid, "owner": owner, "created": job.get("t0")}
    meta.update({"workflow": job.get("workflow"),
                 "status": job.get("status") if job.get("status") in vault.TERMINAL else "failed",
                 "finished": time.time(), "files": sealed_names, "sealed": sealed})
    _write_json(d / "job.json", meta)
    job["_raw"] = None   # the key leaves memory with the job


# --------------------------------------------------------------------------- housekeeping

def prune(now: float | None = None) -> int:
    """Delete finished jobs past retention / post-download grace, old uploads."""
    now = now or time.time()
    n = 0
    if not JOBS_ROOT.is_dir():
        return 0
    for d in JOBS_ROOT.iterdir():
        if not d.is_dir() or d.name.startswith("_"):
            continue
        meta = _meta(d.name)
        if meta is None:
            continue
        if vault.expired(meta, now):
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    up = JOBS_ROOT / "_uploads"
    if up.is_dir():
        for owner_dir in up.iterdir():
            for d in owner_dir.iterdir() if owner_dir.is_dir() else []:
                try:
                    if now - d.stat().st_mtime > UPLOAD_RETENTION_S:
                        shutil.rmtree(d, ignore_errors=True)
                        n += 1
                except OSError:
                    pass
    tmp = JOBS_ROOT / "_tmp"
    if tmp.is_dir():   # leftovers of a crash (a live job's folder is younger than a day)
        for owner_dir in tmp.iterdir():
            for d in owner_dir.iterdir() if owner_dir.is_dir() else []:
                try:
                    if now - d.stat().st_mtime > 24 * 3600:
                        shutil.rmtree(d, ignore_errors=True)
                except OSError:
                    pass
    return n


def sweep_startup(server) -> None:
    """After a restart: unfinished jobs of the old process can never finish, and
    the kit left plain manifests behind. Remove what only this scheme can have
    put there; leave everything else for the owner to decide."""
    runs = server.TOOLS_DIR / "runs"
    if runs.is_dir():
        for f in runs.glob("*.json"):
            _unlink(f)
    if JOBS_ROOT.is_dir():
        for d in JOBS_ROOT.iterdir():
            if d.is_dir() and not d.name.startswith("_"):
                meta = _meta(d.name)
                # "failed", not "error": the vault only expires done/failed/cancelled jobs, so
                # "error" ones (and their folders) were kept for ever (audit M10)
                if meta and meta.get("status") in (None, "queued", "error"):
                    meta.update(status="failed", finished=meta.get("finished") or time.time(),
                                note="interrupted by a restart")
                    _write_json(d / "job.json", meta)


def _prune_loop() -> None:
    while True:
        time.sleep(600)
        try:
            prune()
        except Exception:  # noqa: BLE001
            log.exception("comfy prune failed")


# --------------------------------------------------------------------------- tools

def _scrub_result(server, result):
    return _redact_paths(result, _host_roots(server))


def _wrap(server, name: str, fn):
    """Wrap one kit tool: sign-in, ownership, handle mapping, path scrubbing."""
    ToolError = server.ToolError

    def before(kwargs: dict) -> dict:
        _pending.set([])
        c = current_caller()
        if c is None:
            raise ToolError("sign-in required")
        try:
            if name in INFRA_TOOLS and not c.admin:
                raise SecureError(f"{name} is admin-only on this shared host")
            if name in JOB_ID_TOOLS:
                require_owner(server, kwargs.get("job_id"), allow_admin=name in (
                    "get_job_status", "cancel_job"))
            mapped = _map_handles(kwargs, c)
            if not c.admin:
                _check_arg_paths(mapped, c)
                _check_overrides(name, mapped)
            return mapped
        except SecureError as e:
            _discard_pending()       # a refused call keeps no decrypted copy of its handles
            raise ToolError(str(e)) from None

    if asyncio.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(**kwargs):
            kwargs = before(kwargs)
            try:
                return _scrub_result(server, await fn(**kwargs))
            finally:
                _discard_pending()
    else:
        @functools.wraps(fn)
        def wrapper(**kwargs):
            kwargs = before(kwargs)
            try:
                return _scrub_result(server, fn(**kwargs))
            finally:
                _discard_pending()
    return wrapper


def _discard_pending() -> None:
    """Materialised inputs no job took over (the tool failed or made no job)."""
    pend = _pending.get()
    for d in pend or []:
        shutil.rmtree(d, ignore_errors=True)
    if pend:
        pend.clear()


def _own_manifest(server):
    def get_run_manifest(job_id: str, include_graph: bool = False) -> dict:
        """The saved manifest of one of YOUR jobs (settings, prompt, notes); opened with your key."""
        c = current_caller()
        require_owner(server, job_id)
        j = server.JOBS.get(job_id)
        if j is not None and j.get("status") in ("queued", "starting_comfyui", "submitted", "running"):
            m = {k: j[k] for k in ("workflow", "status", "settings", "notes") if k in j}
            return _redact_paths(m, _host_roots(server))
        data, why = vault.read_artifact(job_dir(job_id), "manifest.json", c.raw)
        if data is None:
            raise SecureError("manifest unavailable (sealed to a different key or expired)")
        m = json.loads(data)
        if not include_graph:
            m.pop("executed_graph", None)
        return _redact_paths(m, _host_roots(server))
    return get_run_manifest


def _own_listing(server, limit_default: int = 20):
    def list_saved_runs(limit: int = 20) -> dict:
        """Your recent jobs (newest first): id, workflow, status, files. Never prompts."""
        c = current_caller()
        rows = []
        if JOBS_ROOT.is_dir():
            for d in JOBS_ROOT.iterdir():
                m = _meta(d.name) if d.is_dir() and not d.name.startswith("_") else None
                if m and m.get("owner") == c.name:
                    rows.append({"job_id": m["job_id"], "workflow": m.get("workflow"),
                                 "status": m.get("status"), "finished": m.get("finished"),
                                 "files": m.get("files", [])})
        rows.sort(key=lambda r: r.get("finished") or 0, reverse=True)
        return {"runs": rows[:max(1, min(int(limit), 100))]}

    def list_recent_outputs(n: int = 10) -> dict:
        """Your most recent result files (newest first) with a handle and a download URL."""
        c = current_caller()
        out = []
        if JOBS_ROOT.is_dir():
            for d in JOBS_ROOT.iterdir():
                m = _meta(d.name) if d.is_dir() and not d.name.startswith("_") else None
                if m and m.get("owner") == c.name:
                    for name in m.get("files", []):
                        out.append({"handle": f"job:{m['job_id']}/{name}",
                                    "url": f"{PUBLIC_BASE}/v1/jobs/{m['job_id']}/files/{name}",
                                    "finished": m.get("finished") or 0})
        out.sort(key=lambda r: r["finished"], reverse=True)
        return {"files": out[:max(1, min(int(n), 100))]}
    return list_saved_runs, list_recent_outputs


def _fetch_output_tool(server):
    from mcp.server.fastmcp import Image

    def fetch_output(handle: str, max_mb: int = INLINE_MAX_MB):
        """Return one of YOUR result images inline (handle 'job:<id>/<file>', max 8 MB).
        For videos, audio and big files use the download URL with your API key."""
        c = current_caller()
        if c is None:
            raise SecureError("sign-in required")
        data, name = read_handle(handle, c)
        ext = Path(name).suffix.lower()
        limit = min(max(1, int(max_mb)), INLINE_MAX_MB) * 1024 * 1024
        if ext not in IMAGE_EXT or len(data) > limit:
            raise SecureError("not an image or larger than the inline limit; download it from "
                              f"{PUBLIC_BASE}/v1/jobs/<id>/files/<file> with your API key")
        m = HANDLE_RE.match(handle)
        if m and m.group(1) == "job":
            vault.mark_downloaded(_Store, m.group(2))
        return Image(data=data, format=ext.lstrip(".").replace("jpg", "jpeg"))
    return fetch_output


REVIEW_WAIT_MAX_S = 540      # under the installer's 600 s tool timeout for this server


def _review_tool(server):
    ToolError = server.ToolError

    async def review_image(image: str, reference: str | None = None, question: str | None = None,
                           model: str | None = None, timeout_s: int = 300) -> str:
        """Have a vision model on the host look at one of YOUR images and say what is wrong with it.

        image: a handle, 'job:<id>/<file>' (a result of these tools) or 'upload:<id>/<file>'.
        reference: optional second handle, e.g. the person or product the result should look
          like; the answer then rates the likeness 0-10 (ARTIFACTS: ... / LIKENESS: n).
        question: optional; replaces the default check, which lists visible artifacts (faces,
          hands, limbs, text, composition) and ends with 'VERDICT: ok|problem <detail>'.
        model: optional vision model id; without it, one already loaded (no model swap).
        timeout_s: how long to wait (max 540). A cold model can take a few minutes; if the
          answer is not ready, call again with the same arguments: it picks up the same review.
        Identical reviews within 10 minutes are answered at once. Nothing is saved."""
        c = current_caller()
        if c is None:
            raise ToolError("sign-in required")
        loaded = []
        for label, handle in (("image", image), ("reference", reference)):
            if handle is None or (label == "reference" and not str(handle).strip()):
                loaded.append(None)
                continue
            try:
                data, name = read_handle(str(handle).strip(), c)
            except SecureError as exc:
                raise ToolError(f"{label}: {exc}") from None
            except Exception as exc:  # noqa: BLE001 — a damaged or vanished file
                raise ToolError(f"{label}: could not be read ({type(exc).__name__})") from None
            if Path(name).suffix.lower() not in IMAGE_EXT:
                raise ToolError(f"{label}: {name} is not an image (png, jpg, webp, avif)")
            loaded.append(data)
        wait = min(max(1, int(timeout_s)), REVIEW_WAIT_MAX_S)
        try:
            out = await asyncio.to_thread(
                review.review, c.name, loaded[0], loaded[1], question, model,
                admin_key=KEYS._admin(), wait=wait, via="comfyui")
        except review.ReviewError as exc:
            raise ToolError(str(exc)) from None
        if out is None:
            return ("The review is still running (the vision model may be loading or busy). "
                    "Call review_image again with the same arguments to get it: it joins this "
                    "review instead of starting another.")
        head = f"Model: {out['model']}"
        if out.get("cached"):
            head += " (the answer to an identical review a moment ago)"
        text = out["review"]
        if out.get("truncated"):
            text += "\n\n(The model ran out of room before finishing; a shorter question helps.)"
        return head + "\n\n" + text
    return review_image


# --------------------------------------------------------------------------- HTTP routes

def routes(server):
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    def who(request):
        c = identify(request.headers)
        if c is None:
            return None, JSONResponse({"error": {"message": "sign-in required",
                                                 "type": "unauthorized"}}, status_code=401)
        return c, None

    async def list_jobs(request):
        c, err = who(request)
        if err:
            return err
        rows = []
        if JOBS_ROOT.is_dir():
            for d in JOBS_ROOT.iterdir():
                m = _meta(d.name) if d.is_dir() and not d.name.startswith("_") else None
                if m and m.get("owner") == c.name:
                    rows.append({k: m.get(k) for k in ("job_id", "workflow", "status",
                                                       "created", "finished", "files")})
        return JSONResponse({"jobs": rows})

    async def get_job(request):
        c, err = who(request)
        if err:
            return err
        jid = request.path_params["job_id"]
        m = _meta(jid)
        if not m or m.get("owner") != c.name:
            return JSONResponse({"error": {"message": "unknown job", "type": "not_found"}},
                                status_code=404)
        j = server.JOBS.get(jid)
        files = [{"name": n, "handle": f"job:{jid}/{n}",
                  "url": f"{PUBLIC_BASE}/v1/jobs/{jid}/files/{n}"} for n in m.get("files", [])]
        return JSONResponse({"job_id": jid, "workflow": m.get("workflow"),
                             "status": (j or {}).get("status") or m.get("status"),
                             "files": files})

    async def get_file(request):
        c, err = who(request)
        if err:
            return err
        jid, name = request.path_params["job_id"], request.path_params["name"]
        m = _meta(jid)
        if not m or m.get("owner") != c.name:
            code = 403 if (m and c.admin) else 404
            msg = ("this result is sealed to the key that submitted it; the admin key "
                   "cannot open it" if code == 403 else "unknown job")
            return JSONResponse({"error": {"message": msg, "type": "not_found"}}, status_code=code)
        data, why = vault.read_artifact(job_dir(jid), _safe(name), c.raw)
        if why == "denied":
            return JSONResponse({"error": {"message": "sealed to a different key",
                                           "type": "forbidden"}}, status_code=403)
        if data is None:
            return JSONResponse({"error": {"message": "no such file", "type": "not_found"}},
                                status_code=404)
        vault.mark_downloaded(_Store, jid)
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return Response(data, media_type=ctype, headers={
            "Content-Disposition": f'attachment; filename="{_safe(name)}"',
            "Cache-Control": "no-store"})

    async def upload(request):
        c, err = who(request)
        if err:
            return err
        if c.pub is None:
            return JSONResponse({"error": {"message": "encryption unavailable on the host",
                                           "type": "unavailable"}}, status_code=503)
        name = _safe(request.query_params.get("name") or "image.png")
        if Path(name).suffix.lower() not in IMAGE_EXT:
            return JSONResponse({"error": {"message": "png/jpg/webp/avif only",
                                           "type": "bad_request"}}, status_code=400)
        # the size is checked before and while reading, never after a whole upload is in
        # memory (audit M15)
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        body = bytearray()
        if declared <= MAX_UPLOAD_BYTES:
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_UPLOAD_BYTES:
                    break
        body = bytes(body) if declared <= MAX_UPLOAD_BYTES else b""
        if not body or len(body) > MAX_UPLOAD_BYTES:
            return JSONResponse({"error": {"message": "empty or larger than 50 MB",
                                           "type": "bad_request"}}, status_code=400)
        uid = uuid.uuid4().hex[:12]
        d = JOBS_ROOT / "_uploads" / c.tag / uid
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        vault._write_private(d / (name + vault.SUFFIX),
                             vault.seal(c.pub, body, vault._aad(d, name)))
        return JSONResponse({"handle": f"upload:{uid}/{name}", "bytes": len(body)})

    return [Route("/v1/jobs", list_jobs), Route("/v1/jobs/{job_id}", get_job),
            Route("/v1/jobs/{job_id}/files/{name}", get_file),
            Route("/v1/uploads", upload, methods=["POST"])]


# --------------------------------------------------------------------------- install

def install(server) -> None:
    """Wire everything into the imported kit module. Call once, before the app
    is built (the tool registry and JOBS are replaced in place)."""
    if not vault.AVAILABLE:
        raise RuntimeError("the 'cryptography' package is required to serve the ComfyUI kit "
                           "(sealed storage); refusing to start without it")
    global _SERVER
    _SERVER = server
    JOBS_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    sweep_startup(server)

    server.JOBS = OwnedJobs(server.JOBS)

    # choke points that read host files into ComfyUI
    orig_check, orig_upload = server._check_image, server._upload_image

    def check_image(path):
        _check_path_allowed(path)
        return orig_check(path)

    def upload_image(p):
        _check_path_allowed(p)
        name = orig_upload(p)
        ups = getattr(_current, "uploads", None)
        if ups is None:
            ups = _current.uploads = []
        ups.append(name)
        return name

    server._check_image, server._upload_image = check_image, upload_image

    # the worker thread runs one job at a time; say whose it is while it runs
    orig_run = server._run_job

    def run_job(job):
        _current.job, _current.uploads = job, []
        try:
            orig_run(job)          # ends by setting job["_done"], which seals the job
        finally:
            _current.job = None

    server._run_job = run_job

    # kit results: strip host paths everywhere
    orig_public = server._public_job

    def public_job(j):
        out = _redact_paths(orig_public(j), _host_roots(server))
        for k in ("downloads", "sealed"):
            if k in j:
                out[k] = j[k]
        return out

    server._public_job = public_job

    # replace the host-wide listings with per-owner ones
    manifest = _own_manifest(server)
    saved, recent = _own_listing(server)
    tools = server.mcp._tool_manager._tools
    for name, fn in (("get_run_manifest", manifest), ("list_saved_runs", saved),
                     ("list_recent_outputs", recent)):
        if name in tools:
            tools[name].fn = _wrap(server, name, fn)
    for name, tool in list(tools.items()):
        if name in ("get_run_manifest", "list_saved_runs", "list_recent_outputs"):
            continue
        tool.fn = _wrap(server, name, tool.fn)
    server.mcp.tool()(_fetch_output_tool(server))
    server.mcp.tool()(_review_tool(server))
    # every kit tool now goes through _wrap; fetch_output and review_image do their own checks
    threading.Thread(target=_prune_loop, daemon=True, name="comfy-prune").start()
