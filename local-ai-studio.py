#!/usr/bin/env python3
"""Studio: S.'s newer media tools, rebuilt for the Mac with MLX and served over MCP like the ComfyUI kit.

Tools (STUDIO_PLAN.md in ~/local_ai_host has the choices and the measurements behind them):

  transcribe      speech to text (Parakeet / Whisper in MLX), optionally with who-spoke-when (pyannote)
  speak           text to speech (Qwen3-TTS in MLX): a described voice, a reference voice, or a plain one
  make_sound      sound effects, short music or soundscapes (Stable Audio 3 in MLX)
  make_music      songs with or without lyrics (ACE-Step 1.5 in MLX)
  read_text       text from an image or PDF (Apple Vision, or PaddleOCR-VL in MLX for tables)
  look_at_video   what happens and what is said in a video (frames + transcript, read by qwen48)
  smooth_video    double or quadruple a video's frame rate (RIFE in MLX)
  get_job, cancel_job, list_jobs, fetch_output

How it runs. One stdlib HTTP server on 127.0.0.1:8204 (funnel /studio -> /studio/mcp): MCP streamable
HTTP, stateless, JSON responses (the task server's transport), plus /v1/uploads and
/v1/jobs/<id>/files/<name> for files, and /health and /v1/queue for the status page. Jobs run one at a
time on a worker thread; each engine step runs as its own process in that engine's venv under
~/.local_ai/studio (local_ai_studio_engine.py), so its memory is gone when the step ends, and holds a router
memory lease (local_ai_lease.MemoryLease, "studio") only for that step. Studio does not take the host-wide
MLX generation lock: its steps are small (1-30 GB, seconds to a minute) and the lease already keeps
memory honest, so it never waits behind the image queue.

Rules (as the ComfyUI wrapper, SECURITY.md "Studio"):
* Every request except /health and /v1/queue needs a router key whose class allows "studio".
* Jobs belong to the key that made them; other keys get "unknown job". The admin key sees job
  states (not contents) for the status page.
* When a job finishes, its inputs, outputs and request text are sealed to the owner's key
  (local_ai_vault, MTXV1) and the plain copies deleted. Deleted 48 h after finishing, or 1 h after the
  owner's last download.
* Inputs are handles (upload:<id>/<name> from POST /v1/uploads, or job:<id>/<file> from one of your
  own jobs) or data: URLs; never host paths.
* The raw key is held in memory only while the caller's job needs it.

Voice for the chat page (2026-12-18): /v1/voice (what the key may use), /v1/voice/transcribe (a
recording -> text for the message box) and /v1/voice/speak (a piece of a reply -> MP3). They answer
in the same request, run on their own lane (a second worker, so they never queue behind music or
video), take "interactive" router leases (part of a chat: not held back while chats are going), and
keep nothing: the job's folder is deleted when the step ends and the result lives only until the
answer is sent. CORS lets the website's origins call them (LOCAL_AI_CORS_ORIGINS, as the router).

Run:  /usr/bin/python3 local-ai-studio.py serve          (launchd com.anlanglu.local-ai-studio)
      /usr/bin/python3 local-ai-studio.py selftest       (fake engines, fake router, temp dirs)
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

log = logging.getLogger("studio")

HOME = Path.home()
VERSION = "2026-12-14"
CAPABILITY = "studio"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LEASE_NAME = "studio"
VISION_MODEL = "local-ai-qwen4-35b-a3b-8bit"          # qwen48: loaded for chat anyway, has a vision tower
MAX_UPLOAD = 200 * 1024 * 1024
MAX_INLINE = 25 * 1024 * 1024                       # data: URLs inside a tool call
INLINE_OUT = 8 * 1024 * 1024                        # fetch_output returns smaller files inline
UPLOAD_RETENTION_S = 24 * 3600
WAIT_MAX_S = 50                                     # a tool call waits at most this long, then gives the id
MAX_PER_OWNER = 8                                   # queued + running jobs one key may have, like the 3D service
OPEN_PATHS = ("/health", "/v1/queue")
NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
HANDLE_RE = re.compile(r"^(upload|job):([a-z0-9]{8,40})/([A-Za-z0-9._-]{1,120})$")
JOB_RE = re.compile(r"^st_[a-f0-9]{16}$")
TERMINAL = ("done", "failed", "cancelled")
# voice for the chat page (see the module doc)
VOICE_MAX_BYTES = 10 * 1024 * 1024                  # one recording
VOICE_MAX_S = 300                                   # transcribed at most (5 minutes)
VOICE_MAX_CHARS = 600                               # one piece of a reply (the page sends ~350)
VOICE_REF_MAX = 2 * 1024 * 1024                     # a saved voice sample, decoded
VOICE_PER_OWNER = 3                                 # waiting or running at once per key
VOICE_WAIT_S = 120                                  # the request waits this long, then 503
VOICE_LEASE_WAIT_S = 90                             # for memory (the router lets voice go first)
AUDIO_EXT = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
             "audio/aac": ".aac", "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
             "video/webm": ".webm", "video/mp4": ".m4a"}
CORS_ORIGINS = tuple(o.strip().rstrip("/") for o in os.environ.get(
    "LOCAL_AI_CORS_ORIGINS", "https://luckysourdough.com,https://www.luckysourdough.com").split(",") if o.strip())


def _cfg():
    """Paths and switches, read when the service starts (the self-test points them at temp dirs)."""
    st = Path(os.environ.get("STUDIO_HOME", str(HOME / ".local_ai" / "studio")))
    return {
        "home": st,
        "jobs": Path(os.environ.get("STUDIO_JOBS_DIR", str(HOME / ".local_ai" / "studio-jobs"))),
        "port": int(os.environ.get("STUDIO_PORT", "8204")),
        "router": os.environ.get("STUDIO_ROUTER", "http://127.0.0.1:8100"),
        "engine": os.environ.get("STUDIO_ENGINE", str(HERE / "local_ai_studio_engine.py")),
        "python": os.environ.get("STUDIO_PYTHON"),          # self-test: one python for every venv
        "no_lease": os.environ.get("STUDIO_NO_LEASE") == "1",
        "usage": Path(os.environ.get("STUDIO_USAGE_LOG", str(HOME / ".local_ai" / "logs" / "studio-usage.jsonl"))),
        "public": os.environ.get("STUDIO_PUBLIC_BASE", _public_url() + "/studio"),
    }


def _public_url() -> str:
    try:
        u = (HOME / ".local_ai" / "public-url").read_text().strip().rstrip("/")
        if u.startswith("https://"):
            return u
    except OSError:
        pass
    return "https://mtplx-host.taild96075.ts.net"


# Engine steps: venv, router lease (GB), time limit (s). Leases from the 2026-12-14 measurements
# (peak memory footprint + headroom); never lower one on a single measurement.
STEPS = {
    "transcribe": (".venv", 7, 1800),           # Parakeet 4.9 GB, Whisper fp16 3.3 GB
    "speakers": (".venv-pyannote", 8, 1800),    # pyannote on MPS 5.4 GB
    "speak": (".venv", 12, 900),                # Qwen3-TTS 7.3-9.4 GB with the engine's cache cap and chunked decode (2026-12-18)
    "make_sound": (".venv", 12, 600),           # SA3 small 3.5-4.0, medium 9.4 GB
    "make_music": (".venv-ace", 30, 1200),      # ACE-Step turbo + 1.7B planner
    "read_text": (".venv", 5, 1200),            # PaddleOCR-VL 2.9 GB; Apple Vision 0.2 GB
    "frames": (".venv", 7, 1800),               # ffmpeg + transcript
    "interpolate": (".venv", 12, 3600),         # RIFE 720p 4.4 GB
}


class ToolError(Exception):
    pass


class Busy(ToolError):
    """Too many voice steps waiting for this key (HTTP 429)."""


# --------------------------------------------------------------------------- keys

class Caller:
    def __init__(self, name: str, raw: str):
        import local_ai_vault as vault
        self.name, self.raw, self.pub = name, raw, vault.pub_for(raw)

    @property
    def admin(self) -> bool:
        return self.name == "admin"


def _bearer(headers) -> str:
    raw = headers.get("Authorization") or headers.get("authorization") or ""
    if raw[:7].lower() == "bearer ":
        return raw[7:].strip()
    return (headers.get("x-api-key") or "").strip()


# --------------------------------------------------------------------------- inputs

def _safe_name(name: str, default: str = "file") -> str:
    n = NAME_RE.sub("_", Path(str(name or "")).name).strip("._")[:120]
    return n or default


class Studio:
    """Jobs, uploads, the worker and the tools. One per process."""

    def __init__(self, cfg: dict, keys) -> None:
        self.cfg, self.keys = cfg, keys
        self.root: Path = cfg["jobs"]
        self.uploads = self.root / "_uploads"
        self.root.mkdir(parents=True, exist_ok=True)
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs: dict[str, dict] = {}            # id -> job (memory: raw key, result, process)
        self.queue: list[str] = []
        self.vqueue: list[str] = []                # voice steps for the chat page: their own lane
        self._load()

    # -- store -------------------------------------------------------------

    def jdir(self, jid: str) -> Path:
        return self.root / jid

    def _disk(self, job: dict) -> dict:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def store(self, job: dict) -> None:
        """Write job.json; a finished job is sealed here (inputs, outputs, request text)."""
        import local_ai_vault as vault
        d = self.jdir(job["job_id"])
        d.mkdir(parents=True, exist_ok=True)
        disk = vault.on_store(d, self._disk(job))
        if disk.get("status") != job.get("status"):          # could not seal: vault failed it
            job["status"], job["error"] = disk["status"], disk.get("error")
        tmp = d / "job.json.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(disk, fh)
        tmp.replace(d / "job.json")

    # the interface local_ai_vault.mark_downloaded wants
    def load(self, jid: str) -> Optional[dict]:
        try:
            return json.loads((self.jdir(jid) / "job.json").read_text())
        except (OSError, ValueError):
            return None

    def _load(self) -> None:
        """Start-up: forget nothing finished; a job the last run left queued or running failed."""
        for d in sorted(self.root.glob("st_*")):
            data = self.load(d.name)
            if not data:
                continue
            if data.get("voice"):                   # a voice step cut off by a restart: keep nothing
                _rmtree(d)
                continue
            if data.get("status") not in TERMINAL:
                data["status"], data["error"] = "failed", "the studio service restarted while it ran"
                (d / "work").exists() and _rmtree(d / "work")
                self.store(data)
            self.jobs[d.name] = data

    # -- uploads -----------------------------------------------------------

    def save_upload(self, caller: Caller, name: str, data: bytes) -> str:
        import local_ai_vault as vault
        if len(data) > MAX_UPLOAD:
            raise ToolError("that file is over %d MB" % (MAX_UPLOAD // 2**20))
        uid = uuid.uuid4().hex[:16]
        name = _safe_name(name, "upload")
        d = self.uploads / uid
        d.mkdir(parents=True)
        blob = vault.seal(caller.pub, data, ("%s/%s" % (uid, name)).encode())
        (d / (name + vault.SUFFIX)).write_bytes(blob)
        (d / "meta.json").write_text(json.dumps({"owner": caller.name, "created": time.time(), "name": name}))
        return "upload:%s/%s" % (uid, name)

    def materialize(self, caller: Caller, ref, dest_dir: Path, default_name: str) -> str:
        """An input (handle or data: URL) -> a plain file in the job's work/in/. Returns its name."""
        import local_ai_vault as vault
        dest_dir.mkdir(parents=True, exist_ok=True)
        if isinstance(ref, bytes):                  # a voice recording sent as the request body
            name = _safe_name(default_name)
            (dest_dir / name).write_bytes(ref)
            return name
        if not isinstance(ref, str) or not ref.strip():
            raise ToolError("a file is missing: give an upload:… or job:… handle, or a data: URL")
        ref = ref.strip()
        if ref.startswith("data:"):
            head, _, b64 = ref.partition(",")
            if ";base64" not in head or len(b64) > MAX_INLINE * 4 // 3 + 4:
                raise ToolError("a data: URL must be base64 and at most %d MB" % (MAX_INLINE // 2**20))
            try:
                data = base64.b64decode(b64, validate=False)
            except ValueError:
                raise ToolError("that data: URL is not valid base64")
            ext = mimetypes.guess_extension(head[5:].split(";")[0]) or ""
            name = _safe_name(default_name + ext)
        else:
            m = HANDLE_RE.match(ref)
            if not m:
                raise ToolError("files are passed as upload:<id>/<name> (POST /studio/v1/uploads), "
                                "job:<id>/<file> (one of your own results) or a data: URL, not host paths")
            kind, hid, name = m.groups()
            if kind == "upload":
                d = self.uploads / hid
                try:
                    meta = json.loads((d / "meta.json").read_text())
                except (OSError, ValueError):
                    raise ToolError("unknown upload %s" % hid)
                if meta.get("owner") != caller.name:
                    raise ToolError("unknown upload %s" % hid)
                try:
                    data = vault.open_blob(caller.raw, (d / (name + vault.SUFFIX)).read_bytes(),
                                           ("%s/%s" % (hid, name)).encode())
                except (OSError, vault.Denied):
                    raise ToolError("unknown upload %s/%s" % (hid, name))
            else:
                jid = "st_" + hid if not hid.startswith("st_") else hid
                job = self.own(caller, jid)
                data, why = vault.read_artifact(self.jdir(jid), "out/" + name, caller.raw)
                if data is None:
                    raise ToolError("job %s has no file %s" % (jid, name))
                del job
        (dest_dir / name).write_bytes(data)
        return name

    # -- jobs --------------------------------------------------------------

    def own(self, caller: Caller, jid: str) -> dict:
        with self.lock:
            job = self.jobs.get(jid) if JOB_RE.match(str(jid or "")) else None
            if not job or (job.get("owner") != caller.name):
                raise ToolError("unknown job %s" % jid)
            return job

    def submit(self, caller: Caller, tool: str, plan: list, params: dict, inputs: dict, summary: str,
               voice: bool = False) -> dict:
        with self.lock:
            mine = sum(1 for j in self.jobs.values() if j.get("owner") == caller.name
                       and j.get("status") in ("queued", "running") and bool(j.get("voice")) == voice)
        if voice and mine >= VOICE_PER_OWNER:
            raise Busy("%d voice steps are already waiting for this key; try again in a moment" % mine)
        if not voice and mine >= MAX_PER_OWNER and not caller.admin:
            raise ToolError("you have %d studio jobs waiting or running; wait for one to finish" % mine)
        jid = "st_" + uuid.uuid4().hex[:16]
        d = self.jdir(jid)
        work = d / "work"
        (work / "in").mkdir(parents=True)
        (d / "out").mkdir()
        try:
            for key, (ref, default) in inputs.items():
                params[key] = self.materialize(caller, ref, work / "in", default)
        except Exception:
            _rmtree(d)
            raise
        (work / "params.json").write_text(json.dumps(params, ensure_ascii=False))
        job = {"job_id": jid, "owner": caller.name, "tool": tool, "status": "queued", "created": time.time(),
               "pub": caller.pub, "plan": plan, "summary": summary[:120],
               "prompt": json.dumps(params, ensure_ascii=False),       # sealed at finish (vault SEALED_FIELDS)
               "_raw": caller.raw, "_event": threading.Event()}
        if voice:
            # nothing of it is kept: no request text on disk, the folder goes when the step ends
            job["voice"] = True
            del job["prompt"]
            (d / "job.json").write_text(json.dumps({"job_id": jid, "tool": tool, "voice": True}))
        with self.cv:
            self.jobs[jid] = job
            if voice:
                self.vqueue.append(jid)
            else:
                self.store(job)
                self.queue.append(jid)
            self.cv.notify_all()
        log.info("job %s %s queued for %s", jid, tool, caller.name)
        return job

    def cancel(self, caller: Caller, jid: str) -> dict:
        job = self.own(caller, jid)
        with self.lock:
            if job["status"] in TERMINAL:
                return job
            job["_cancel"] = True
            if job["status"] == "queued":
                self.queue = [q for q in self.queue if q != jid]
                self.vqueue = [q for q in self.vqueue if q != jid]
                self._finish(job, "cancelled", "cancelled")
            proc = job.get("_proc")
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
        return job

    def _finish(self, job: dict, status: str, error: Optional[str] = None) -> None:
        job["status"], job["finished"] = status, time.time()
        if error:
            job["error"] = error[:500]
        if job.get("voice"):
            _rmtree(self.jdir(job["job_id"]))   # a voice step keeps nothing on disk
        else:
            work = self.jdir(job["job_id"]) / "work"
            if work.exists():
                _rmtree(work)                   # inputs and intermediates: only out/ is kept (and sealed)
            self.store(job)
        job.pop("_raw", None)
        job.pop("_proc", None)
        ev = job.get("_event")
        if ev:
            ev.set()
        try:
            line = {"ts": round(time.time(), 3), "job_id": job["job_id"], "owner": job["owner"], "tool": job["tool"],
                    "status": status, "run_s": round(job["finished"] - job.get("started", job["finished"]), 1)}
            if job.get("voice"):
                line["via"] = "voice"
            self.cfg["usage"].parent.mkdir(parents=True, exist_ok=True)
            with open(self.cfg["usage"], "a") as fh:
                fh.write(json.dumps(line) + "\n")
        except OSError:
            log.exception("usage line")

    # -- worker ------------------------------------------------------------

    def worker(self, voice: bool = False) -> None:
        """One job at a time from the queue (or, voice=True, from the chat page's voice lane)."""
        while True:
            with self.cv:
                q = self.vqueue if voice else self.queue
                while not q:
                    self.cv.wait()
                    q = self.vqueue if voice else self.queue
                jid = q.pop(0)
                job = self.jobs.get(jid)
                if not job or job["status"] != "queued":
                    continue
                job["status"], job["started"] = "running", time.time()
                if not voice:
                    self.store(job)
            try:
                result = self._run(job)
                if job.get("_cancel"):
                    self._finish(job, "cancelled", "cancelled")
                    continue
                job["_result"] = result
                if voice:                       # kept in memory until the answer is sent
                    mp3 = self.jdir(jid) / "out" / "speech.mp3"
                    if mp3.exists():
                        job["_audio"] = mp3.read_bytes()
                else:
                    (self.jdir(jid) / "out" / "result.json").write_text(json.dumps(result, ensure_ascii=False))
                job["files"] = [f for f in result.get("files", [])]
                self._finish(job, "done")
                log.info("job %s done in %.1f s", jid, job["finished"] - job["started"])
            except Exception as exc:     # noqa: BLE001 — any failure ends the job, never the worker
                if job.get("_cancel"):
                    self._finish(job, "cancelled", "cancelled")
                else:
                    log.warning("job %s failed: %s", jid, exc)
                    self._finish(job, "failed", str(exc) if isinstance(exc, ToolError) else
                                 "%s: %s" % (type(exc).__name__, exc))

    def _step(self, job: dict, step: str) -> dict:
        venv, gb, limit = STEPS[step]
        py = self.cfg["python"] or str(self.cfg["home"] / venv / "bin" / "python")
        d = self.jdir(job["job_id"])
        lease = None
        voice = bool(job.get("voice"))
        if not self.cfg["no_lease"]:
            from local_ai_lease import MemoryLease
            # 15 minutes, like the other media jobs (the website says so): chats go first. A voice step
            # is part of a chat (interactive: the router doesn't hold it back) and someone is waiting.
            lease = MemoryLease(LEASE_NAME, gb, wait_timeout_s=VOICE_LEASE_WAIT_S if voice else 900,
                                cancelled=lambda: bool(job.get("_cancel")), interactive=voice)
            if not lease.acquire():
                if voice:
                    raise ToolError("the host had no memory free for this just now; try again in a moment")
                raise ToolError("the host had no memory free for this step within 15 minutes (chats go first); "
                                "try again later")
        try:
            if job.get("_cancel"):
                raise ToolError("cancelled")
            env = dict(os.environ, HF_HUB_OFFLINE="1", TOKENIZERS_PARALLELISM="false",
                       STUDIO_HOME=str(self.cfg["home"]), PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.Popen([py, self.cfg["engine"], step, str(d)], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env, text=True)
            job["_proc"] = proc
            try:
                tail = proc.communicate(timeout=limit)[0] or ""
            except subprocess.TimeoutExpired:
                proc.kill()
                raise ToolError("the %s step took longer than %d minutes" % (step, limit // 60))
            finally:
                job.pop("_proc", None)
        finally:
            if lease is not None:
                lease.release()
        try:
            res = json.loads((d / "work" / (step + ".json")).read_text())
        except (OSError, ValueError):
            log.warning("step %s of %s ended without a result: %s", step, job["job_id"], tail[-800:])
            raise ToolError("the %s step stopped unexpectedly" % step)
        if res.get("error"):
            raise ToolError(res["error"])
        return res

    def _run(self, job: dict) -> dict:
        params = json.loads((self.jdir(job["job_id"]) / "work" / "params.json").read_text())
        tool = job["tool"]
        if tool == "transcribe":
            res = self._step(job, "transcribe")
            if params.get("speakers"):
                turns = self._step(job, "speakers")["turns"]
                res["segments"] = (label_words(res.pop("words"), turns) if res.get("words")
                                   else label_segments(res["segments"], turns))
                res["text"] = "\n".join("%s: %s" % (s.get("speaker", "?"), s["text"]) for s in res["segments"])
                res["speakers"] = sorted({s.get("speaker") for s in res["segments"] if s.get("speaker")})
            out = self.jdir(job["job_id"]) / "out"
            (out / "transcript.txt").write_text(res["text"] + "\n")
            (out / "transcript.srt").write_text(to_srt(res["segments"]))
            (out / "transcript.json").write_text(json.dumps(res["segments"], ensure_ascii=False, indent=1))
            res["files"] = ["transcript.txt", "transcript.srt", "transcript.json"]
            return res
        if tool == "look_at_video":
            seen = self._step(job, "frames")
            return self._look(job, params, seen)
        step = {"smooth_video": "interpolate"}.get(tool, tool)
        return self._step(job, step)

    def _look(self, job: dict, params: dict, seen: dict) -> dict:
        """Frames + transcript -> qwen48 through the router, with the caller's own key."""
        work = self.jdir(job["job_id"]) / "work"
        q = str(params.get("question") or "Describe what happens in this video, scene by scene, and what is said.")
        content = [{"type": "text", "text": "These are %d frames from a %.0f-second video, in order, with their times, "
                    "and the transcript of its sound.\n\n%s" % (len(seen["frames"]), seen.get("duration_s") or 0, q)}]
        for f in seen["frames"]:
            content.append({"type": "text", "text": "Frame at %.1f s:" % f["t"]})
            b64 = base64.b64encode((work / f["file"]).read_bytes()).decode()
            content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}})
        content.append({"type": "text", "text": "Transcript: " + (seen.get("transcript") or "(no speech)")})
        body = {"model": VISION_MODEL, "messages": [{"role": "user", "content": content}], "max_tokens": 3000,
                "temperature": 0.2, "stream": False}
        rq = urllib.request.Request(self.cfg["router"] + "/v1/chat/completions", data=json.dumps(body).encode(),
                                    method="POST", headers={"Authorization": "Bearer " + job.get("_raw", ""),
                                                            "Content-Type": "application/json",
                                                            "x-local-ai-client": "studio",
                                                            "x-local-ai-session-id": "studio-" + job["job_id"]})
        try:
            with urllib.request.urlopen(rq, timeout=1200) as r:
                v = json.load(r)
        except urllib.error.HTTPError as e:
            raise ToolError("the vision model refused (%d): %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
        except (urllib.error.URLError, OSError) as e:
            raise ToolError("the vision model could not be reached: %s" % e)
        answer = str(((v.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        answer = re.sub(r"(?s)<think>.*?</think>", "", answer).strip()
        out = self.jdir(job["job_id"]) / "out"
        (out / "answer.md").write_text(answer + "\n")
        (out / "transcript.txt").write_text((seen.get("transcript") or "") + "\n")
        return {"text": answer, "transcript": seen.get("transcript", ""), "duration_s": seen.get("duration_s"),
                "frames": len(seen["frames"]), "files": ["answer.md", "transcript.txt"]}

    # -- reading results ---------------------------------------------------

    def result(self, caller: Caller, job: dict) -> dict:
        """The finished job's result: from memory right after it ran, else opened with the owner's key."""
        import local_ai_vault as vault
        if job.get("_result") is not None:
            return job["_result"]
        data, why = vault.read_artifact(self.jdir(job["job_id"]), "out/result.json", caller.raw)
        if data is None:
            return {}
        try:
            return json.loads(data)
        except ValueError:
            return {}

    def file(self, caller: Caller, jid: str, name: str) -> bytes:
        import local_ai_vault as vault
        job = self.own(caller, jid)
        if job.get("status") != "done":
            raise ToolError("job %s is %s" % (jid, job.get("status")))
        name = _safe_name(name)
        data, why = vault.read_artifact(self.jdir(jid), "out/" + name, caller.raw)
        if data is None:
            raise ToolError("job %s has no file %s" % (jid, name))
        vault.mark_downloaded(self, jid)
        with self.lock:
            fresh = self.load(jid)
            if fresh:
                job.update({k: fresh[k] for k in ("downloaded", "touched") if k in fresh})
        return data

    # -- housekeeping ------------------------------------------------------

    def prune(self, now: Optional[float] = None) -> int:
        import local_ai_vault as vault
        now = now or time.time()
        n = 0
        with self.lock:
            for jid, job in list(self.jobs.items()):
                if vault.expired(self._disk(job), now):
                    _rmtree(self.jdir(jid))
                    self.jobs.pop(jid, None)
                    n += 1
        for d in self.uploads.iterdir() if self.uploads.exists() else []:
            try:
                created = json.loads((d / "meta.json").read_text()).get("created", 0)
            except (OSError, ValueError):
                created = 0
            if now - created > UPLOAD_RETENTION_S:
                _rmtree(d)
                n += 1
        return n

    def active(self, with_owner: bool) -> list:
        now = time.time()
        with self.lock:
            rows = []
            for j in sorted((j for j in self.jobs.values() if j.get("status") in ("queued", "running")),
                            key=lambda j: j.get("created", 0)):
                r = {"status": j["status"], "workflow": j["tool"], "age_s": int(now - j.get("created", now))}
                if j["status"] == "running":
                    r["wait_s"] = int(j.get("started", now) - j.get("created", now))
                    r["run_s"] = int(now - j.get("started", now))
                else:
                    r["wait_s"] = int(now - j.get("created", now))
                if with_owner:
                    r["key"] = j.get("owner", "")
                rows.append(r)
            return rows


def _rmtree(p: Path) -> None:
    import shutil
    shutil.rmtree(p, ignore_errors=True)


def label_segments(segs: list, turns: list) -> list:
    """Each transcript segment gets the speaker who talks most during it (the WhisperX way); speakers are
    renamed Speaker 1, 2, … in order of first appearance."""
    order: dict[str, str] = {}
    out = []
    for s in segs:
        best, most = None, 0.0
        for t in turns:
            ov = min(s["end"], t["end"]) - max(s["start"], t["start"])
            if ov > most:
                best, most = t["speaker"], ov
        if best is None and turns:                               # no overlap: the nearest turn
            best = min(turns, key=lambda t: min(abs(t["start"] - s["start"]), abs(t["end"] - s["end"])))["speaker"]
        if best is not None and best not in order:
            order[best] = "Speaker %d" % (len(order) + 1)
        out.append(dict(s, speaker=order.get(best)) if best is not None else dict(s))
    return out


def label_words(words: list, turns: list, gap_s: float = 1.5) -> list:
    """Word-level labels (the WhisperX way, owner's test 2026-12-14: Whisper's segments span several
    speakers, so labelling whole segments put everyone under Speaker 1). Each word gets the speaker whose
    turn covers its middle (else the nearest turn); consecutive words of one speaker form a segment, and a
    pause over gap_s starts a new one. Speakers are renamed Speaker 1, 2, … in order of first appearance."""
    order: dict = {}
    segs: list = []

    def who(w):
        mid = (w["start"] + w["end"]) / 2
        for t in turns:
            if t["start"] <= mid <= t["end"]:
                return t["speaker"]
        if not turns:
            return None
        return min(turns, key=lambda t: min(abs(t["start"] - mid), abs(t["end"] - mid)))["speaker"]

    for w in words:
        sp = who(w)
        if sp is not None and sp not in order:
            order[sp] = "Speaker %d" % (len(order) + 1)
        name = order.get(sp)
        cur = segs[-1] if segs else None
        if cur and cur.get("speaker") == name and w["start"] - cur["end"] <= gap_s:
            cur["text"] += w["text"]
            cur["end"] = round(w["end"], 2)
        else:
            if cur:
                cur["text"] = cur["text"].strip()
            segs.append({"start": round(w["start"], 2), "end": round(w["end"], 2), "text": w["text"], "speaker": name})
    if segs:
        segs[-1]["text"] = segs[-1]["text"].strip()
    return [s for s in segs if s["text"]]


def to_srt(segs: list) -> str:
    def ts(t):
        ms = int(round(float(t) * 1000))
        return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)
    blocks = []
    for i, s in enumerate(segs, 1):
        who = (s.get("speaker") + ": ") if s.get("speaker") else ""
        blocks.append("%d\n%s --> %s\n%s%s\n" % (i, ts(s["start"]), ts(s["end"]), who, s["text"]))
    return "\n".join(blocks)


# --------------------------------------------------------------------------- tools

INSTRUCTIONS = (
    "Studio: media tools on the Local AI host, all running on Apple Silicon (MLX). transcribe turns speech into "
    "text (optionally with who said what), speak turns text into speech, make_sound makes sound effects, "
    "short music or soundscapes, make_music makes songs (with lyrics or instrumental), read_text reads the "
    "text in an image or PDF, look_at_video says what happens and what is said in a video, smooth_video "
    "raises a video's frame rate. Files go in as handles: upload one with POST /studio/v1/uploads (the Local AI "
    "plugin's studio_upload tool does it), pass a job:<id>/<file> from one of your own results, or a data: "
    "URL for small files. Long jobs return an id: call get_job with it. Results are private to your key and "
    "deleted 48 hours after they finish (1 hour after you download them).")

FILE_DESC = ("A file: upload:<id>/<name> (from POST /studio/v1/uploads), job:<id>/<file> (from one of your "
             "own studio jobs) or a data: URL (base64, up to 25 MB).")
WAIT = {"type": "integer", "minimum": 0, "maximum": WAIT_MAX_S,
        "description": "How long to wait for the result, in seconds (default 45, at most %d); longer jobs "
                       "return an id for get_job." % WAIT_MAX_S}


def tool_defs() -> list:
    s = lambda props, req: {"type": "object", "properties": props, "required": req}   # noqa: E731
    return [
        {"name": "transcribe", "title": "Transcribe speech",
         "description": "Speech to text from an audio or video file, with timestamps (TXT, SRT, JSON). "
                        "Optional speakers: who said what.",
         "inputSchema": s({"audio": {"type": "string", "description": FILE_DESC},
                           "language": {"type": "string", "description": "Optional: language code (en, zh, ja, "
                                        "de, …). Without it the language is detected."},
                           "speakers": {"type": ["boolean", "integer"], "description": "Optional: true to label "
                                        "who speaks when, or the number of speakers if you know it. For speech "
                                        "that is not in a European language, also give language."},
                           "wait_seconds": WAIT}, ["audio"])},
        {"name": "speak", "title": "Text to speech",
         "description": "Speak a text aloud (WAV + MP3). Describe a voice, or give a short reference "
                        "recording to speak in that voice.",
         "inputSchema": s({"text": {"type": "string", "description": "What to say (up to 5,000 characters)."},
                           "voice": {"type": "string", "description": "Optional: the voice to use, in words "
                                     "(e.g. 'a calm older man with a slight British accent')."},
                           "reference_audio": {"type": "string", "description": "Optional: a recording of the "
                                               "voice to copy (3-20 s; only the first 30 s are used). " + FILE_DESC},
                           "reference_text": {"type": "string", "description": "Optional: what is said in the "
                                              "reference recording."},
                           "language": {"type": "string", "description": "Optional: the language of the text."},
                           "wait_seconds": WAIT}, ["text"])},
        {"name": "make_sound", "title": "Make a sound",
         "description": "A sound effect, short instrumental music or a soundscape from a description (WAV + MP3).",
         "inputSchema": s({"prompt": {"type": "string", "description": "What it should sound like."},
                           "kind": {"type": "string", "enum": ["effect", "music", "soundscape"],
                                    "description": "effect (default), music (instrumental) or soundscape "
                                                   "(ambience, longer and richer)."},
                           "seconds": {"type": "number", "minimum": 1, "maximum": 120,
                                       "description": "Length in seconds (default 8)."},
                           "seed": {"type": "integer"}, "wait_seconds": WAIT}, ["prompt"])},
        {"name": "make_music", "title": "Make music",
         "description": "A song or instrumental from a style description, with optional lyrics (WAV + MP3).",
         "inputSchema": s({"prompt": {"type": "string", "description": "Style, instruments, mood, vocals."},
                           "lyrics": {"type": "string", "description": "Optional: lyrics with section tags on "
                                      "their own lines ([Verse], [Chorus], …). Leave out for instrumental."},
                           "seconds": {"type": "integer", "minimum": 10, "maximum": 240,
                                       "description": "Length in seconds (default 30)."},
                           "seed": {"type": "integer"}, "wait_seconds": WAIT}, ["prompt"])},
        {"name": "read_text", "title": "Read text",
         "description": "The text in an image or PDF (Markdown, one section per page).",
         "inputSchema": s({"file": {"type": "string", "description": FILE_DESC},
                           "engine": {"type": "string", "enum": ["auto", "vision", "paddle"],
                                      "description": "vision (default: instant, plain text) or paddle (tables, "
                                                     "formulas and layout, slower)."},
                           "max_pages": {"type": "integer", "minimum": 1, "maximum": 100},
                           "wait_seconds": WAIT}, ["file"])},
        {"name": "look_at_video", "title": "Look at a video",
         "description": "What happens in a video and what is said in it, or the answer to a question about it.",
         "inputSchema": s({"video": {"type": "string", "description": FILE_DESC},
                           "question": {"type": "string", "description": "Optional: what to find out."},
                           "frames": {"type": "integer", "minimum": 1, "maximum": 16,
                                      "description": "How many frames to look at (default 8)."},
                           "language": {"type": "string", "description": "Optional: the spoken language."},
                           "wait_seconds": WAIT}, ["video"])},
        {"name": "smooth_video", "title": "Smooth a video",
         "description": "Raise a video's frame rate 2x or 4x with in-between frames (RIFE); the sound is kept.",
         "inputSchema": s({"video": {"type": "string", "description": FILE_DESC},
                           "factor": {"type": "integer", "enum": [2, 4]}, "wait_seconds": WAIT}, ["video"])},
        {"name": "get_job", "title": "Get a studio job",
         "description": "A job's state, and its result when it is done.",
         "inputSchema": s({"id": {"type": "string"}, "wait_seconds": WAIT}, ["id"])},
        {"name": "cancel_job", "title": "Cancel a studio job", "description": "Stop a job that has not finished.",
         "inputSchema": s({"id": {"type": "string"}}, ["id"])},
        {"name": "list_jobs", "title": "List studio jobs", "description": "Your recent jobs, newest first.",
         "inputSchema": s({"limit": {"type": "integer", "minimum": 1, "maximum": 50}}, [])},
        {"name": "fetch_output", "title": "Fetch a result file",
         "description": "A result file: audio and images up to 8 MB come back inline, anything else as a "
                        "download link (it needs your key).",
         "inputSchema": s({"id": {"type": "string"}, "file": {"type": "string"}}, ["id", "file"])},
    ]


def _num(v, lo, hi, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, x))


def _text(v, field, limit, required=True) -> str:
    t = str(v or "").strip()
    if required and not t:
        raise ToolError("%s is empty" % field)
    if len(t) > limit:
        raise ToolError("%s is longer than %d characters" % (field, limit))
    return t


def call_tool(st: Studio, caller: Caller, name: str, a: dict) -> dict:
    wait = int(_num(a.get("wait_seconds"), 0, WAIT_MAX_S, 45))
    if name == "transcribe":
        sp = a.get("speakers")
        p = {"language": _text(a.get("language"), "language", 10, False) or None,
             "speakers": int(sp) if isinstance(sp, int) and not isinstance(sp, bool) and sp > 0 else bool(sp)}
        job = st.submit(caller, name, ["transcribe"] + (["speakers"] if sp else []), p,
                        {"audio": (a.get("audio"), "audio")}, "transcribe")
    elif name == "speak":
        p = {"text": _text(a.get("text"), "text", 5000), "voice": _text(a.get("voice"), "voice", 500, False) or None,
             "reference_text": _text(a.get("reference_text"), "reference_text", 2000, False) or None,
             "language": _text(a.get("language"), "language", 20, False) or None}
        inputs = {"reference_audio": (a["reference_audio"], "voice")} if a.get("reference_audio") else {}
        job = st.submit(caller, name, ["speak"], p, inputs, "speak")
    elif name == "make_sound":
        kind = a.get("kind") or "effect"
        if kind not in ("effect", "music", "soundscape"):
            raise ToolError("kind is effect, music or soundscape")
        p = {"prompt": _text(a.get("prompt"), "prompt", 1000), "kind": kind,
             "seconds": round(_num(a.get("seconds"), 1, 120, 8), 1), "seed": a.get("seed")}
        job = st.submit(caller, name, ["make_sound"], p, {}, "make_sound " + kind)
    elif name == "make_music":
        p = {"prompt": _text(a.get("prompt"), "prompt", 1000), "lyrics": _text(a.get("lyrics"), "lyrics", 4000, False),
             "seconds": int(_num(a.get("seconds"), 10, 240, 30)), "seed": a.get("seed")}
        job = st.submit(caller, name, ["make_music"], p, {}, "make_music")
    elif name == "read_text":
        eng = a.get("engine") or "auto"
        if eng not in ("auto", "vision", "paddle"):
            raise ToolError("engine is auto, vision or paddle")
        p = {"engine": eng, "max_pages": int(_num(a.get("max_pages"), 1, 100, 30))}
        job = st.submit(caller, name, ["read_text"], p, {"file": (a.get("file"), "document")}, "read_text")
    elif name == "look_at_video":
        p = {"question": _text(a.get("question"), "question", 2000, False) or None,
             "frames": int(_num(a.get("frames"), 1, 16, 8)),
             "language": _text(a.get("language"), "language", 10, False) or None}
        job = st.submit(caller, name, ["frames", "vision"], p, {"video": (a.get("video"), "video")}, "look_at_video")
    elif name == "smooth_video":
        f = int(a.get("factor") or 2)
        if f not in (2, 4):
            raise ToolError("factor is 2 or 4")
        job = st.submit(caller, name, ["interpolate"], {"factor": f}, {"video": (a.get("video"), "video")},
                        "smooth_video x%d" % f)
    elif name == "get_job":
        job = st.own(caller, str(a.get("id") or ""))
    elif name == "cancel_job":
        job = st.cancel(caller, str(a.get("id") or ""))
        return _content("Job %s is %s." % (job["job_id"], job["status"]))
    elif name == "list_jobs":
        n = int(_num(a.get("limit"), 1, 50, 10))
        with st.lock:
            mine = sorted((j for j in st.jobs.values() if j.get("owner") == caller.name and not j.get("voice")),
                          key=lambda j: j.get("created", 0), reverse=True)[:n]
        if not mine:
            return _content("You have no studio jobs (finished ones are deleted after 48 hours).")
        return _content("\n".join("%s  %s  %s  %s" % (j["job_id"], j["tool"], j["status"],
                                                       time.strftime("%Y-%m-%d %H:%M", time.localtime(j["created"])))
                                  for j in mine))
    elif name == "fetch_output":
        return fetch_output(st, caller, str(a.get("id") or ""), str(a.get("file") or ""))
    else:
        raise ToolError("unknown tool %s" % name)
    ev = job.get("_event")
    if ev is not None and wait:
        ev.wait(wait)
    return job_reply(st, caller, job)


def _content(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def job_reply(st: Studio, caller: Caller, job: dict) -> dict:
    jid, status = job["job_id"], job["status"]
    if status in ("queued", "running"):
        return _content("Job %s is %s (%s). Call get_job with this id for the result." % (jid, status, job["tool"]))
    if status != "done":
        return _content("Job %s %s: %s" % (jid, status, job.get("error") or status), is_error=status == "failed")
    res = st.result(caller, job)
    lines = []
    if res.get("text"):
        lines.append(res["text"])
    if res.get("speakers"):
        lines.append("\nSpeakers: %s" % ", ".join(res["speakers"]))
    files = res.get("files") or job.get("files") or []
    if files:
        lines.append("\nFiles (job %s, private to your key; fetch_output or the links):" % jid)
        for f in files:
            lines.append("- %s: %s/v1/jobs/%s/files/%s  (handle job:%s/%s)" % (f, st.cfg["public"], jid, f, jid[3:], f))
    if res.get("audio_s"):
        lines.append("Length: %.1f s" % res["audio_s"])
    return _content("\n".join(lines).strip() or "Job %s is done." % jid)


def fetch_output(st: Studio, caller: Caller, jid: str, name: str) -> dict:
    data = st.file(caller, jid, name)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    url = "%s/v1/jobs/%s/files/%s" % (st.cfg["public"], jid, _safe_name(name))
    if len(data) <= INLINE_OUT and mime.startswith(("audio/", "image/")):
        kind = "audio" if mime.startswith("audio/") else "image"
        return {"content": [{"type": kind, "data": base64.b64encode(data).decode(), "mimeType": mime},
                            {"type": "text", "text": "%s (%d KB). Also at %s" % (name, len(data) // 1024, url)}],
                "isError": False}
    if mime.startswith("text/") or name.endswith((".md", ".srt", ".json", ".txt")):
        return _content(data.decode("utf-8", "replace")[:200000])
    return _content("%s is %d MB: download it from %s with your key (Authorization: Bearer)." %
                    (name, len(data) // 2**20, url))


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "local-ai-studio"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # noqa: N802 — no per-request access log (keys, names)
        return

    # CORS for the website's chat page (voice); the host's own copy of the page is same-origin
    def _cors_origin(self):
        headers = getattr(self, "headers", None)
        origin = (headers.get("Origin") or "").rstrip("/") if headers is not None else ""
        return origin if origin and origin in CORS_ORIGINS else None

    def end_headers(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers", "X-Audio-Seconds")
            self.send_header("Vary", "Origin")
        super().end_headers()

    def do_OPTIONS(self):  # noqa: N802 — preflight: no key needed, only the website's origins pass
        ok = self._cors_origin() is not None
        self.send_response(204 if ok else 403)
        if ok:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @property
    def st(self) -> Studio:
        return self.server.studio        # type: ignore[attr-defined]

    def _send(self, code: int, body: bytes, ctype: str = "application/json", extra=None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode())

    def _err(self, code: int, msg: str, kind: str) -> None:
        self._json(code, {"error": {"message": msg, "type": kind}})

    def _path(self) -> str:
        p = self.path.split("?", 1)[0]
        return p[len("/studio"):] if p.startswith("/studio/") else p

    def _caller(self) -> Optional[Caller]:
        raw = _bearer(self.headers)
        name = self.st.keys.lookup(raw) if raw else None
        if name is None:
            self._err(401, "missing or invalid API key; send Authorization: Bearer <key>", "unauthorized")
            return None
        from local_ai_access import may_use
        if not may_use(name, CAPABILITY):
            self._err(403, "this key may not use studio", "forbidden")
            return None
        return Caller(name, raw)

    def do_GET(self):  # noqa: N802
        p = self._path()
        if p == "/health":
            rows = self.st.active(False)
            return self._json(200, {"ready": True, "running": any(r["status"] == "running" for r in rows),
                                    "queue": sum(1 for r in rows if r["status"] != "running")})
        if p == "/v1/queue":
            raw = _bearer(self.headers)
            admin = bool(raw) and self.st.keys.lookup(raw) == "admin"
            return self._json(200, {"jobs": self.st.active(admin)[:20]})
        caller = self._caller()
        if caller is None:
            return
        if p == "/v1/voice":                    # the chat page: may this key use voice, and the limits
            return self._json(200, {"voice": True, "max_record_s": VOICE_MAX_S, "max_bytes": VOICE_MAX_BYTES,
                                    "max_chars": VOICE_MAX_CHARS, "max_ref_bytes": VOICE_REF_MAX})
        m = re.match(r"^/v1/jobs/(st_[a-f0-9]{16})$", p)
        if m:                                   # the plugin's studio_download lists a job's files here
            try:
                job = self.st.own(caller, m.group(1))
            except ToolError as e:
                return self._err(404, str(e), "not_found")
            return self._json(200, {"job_id": job["job_id"], "tool": job["tool"], "status": job["status"],
                                    "error": job.get("error"),
                                    "files": [{"name": f} for f in job.get("files") or []]})
        m = re.match(r"^/v1/jobs/(st_[a-f0-9]{16})/files/([A-Za-z0-9._-]{1,120})$", p)
        if m:
            try:
                data = self.st.file(caller, m.group(1), m.group(2))
            except ToolError as e:
                return self._err(404, str(e), "not_found")
            mime = mimetypes.guess_type(m.group(2))[0] or "application/octet-stream"
            return self._send(200, data, mime, {"Content-Disposition": 'attachment; filename="%s"' % m.group(2)})
        if p == "/mcp":
            return self._send(405, b"", "text/plain", {"Allow": "POST"})
        self._err(404, "unknown path", "not_found")

    def do_DELETE(self):  # noqa: N802 — MCP session end: stateless, nothing to end
        self._send(405, b"", "text/plain", {"Allow": "POST"})

    def _body(self, limit: int) -> Optional[bytes]:
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            n = -1
        if n < 0 or n > limit:
            self._err(413, "the body is too large", "too_large")
            return None
        return self.rfile.read(n) if n else b""

    def do_POST(self):  # noqa: N802
        p = self._path()
        caller = self._caller()
        if caller is None:
            return
        if p == "/v1/voice/transcribe":
            return self._voice_transcribe(caller)
        if p == "/v1/voice/speak":
            return self._voice_speak(caller)
        if p == "/v1/uploads":
            data = self._body(MAX_UPLOAD)
            if data is None:
                return
            from urllib.parse import parse_qs
            q = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            name = (q.get("name") or [self.headers.get("X-Filename") or "upload"])[0]
            try:
                handle = self.st.save_upload(caller, name, data)
            except ToolError as e:
                return self._err(400, str(e), "bad_request")
            return self._json(201, {"handle": handle, "bytes": len(data), "expires_in_s": UPLOAD_RETENTION_S})
        if p != "/mcp":
            return self._err(404, "unknown path", "not_found")
        raw = self._body(MAX_INLINE * 2)
        if raw is None:
            return
        try:
            msg = json.loads(raw or b"null")
        except ValueError:
            return self._json(400, rpc_error(None, -32700, "parse error"))
        if isinstance(msg, list):
            out = [r for r in (self._rpc(m, caller) for m in msg) if r is not None]
            return self._json(200, out) if out else self._send(202, b"", "text/plain")
        reply = self._rpc(msg, caller)
        if reply is None:
            return self._send(202, b"", "text/plain")
        self._json(200, reply)

    # -- voice for the chat page -----------------------------------------------

    def _voice_run(self, caller: Caller, tool: str, plan: list, params: dict, inputs: dict) -> Optional[dict]:
        """Submit a voice step, wait for it, and forget it. Sends the error itself and returns None."""
        try:
            job = self.st.submit(caller, tool, plan, params, inputs, "voice " + tool, voice=True)
        except Busy as e:
            self._err(429, str(e), "busy")
            return None
        except ToolError as e:
            self._err(400, str(e), "bad_request")
            return None
        try:
            if not job["_event"].wait(VOICE_WAIT_S):
                self.st.cancel(caller, job["job_id"])
                self._err(503, "the host is busy; try again in a moment", "busy")
                return None
            if job["status"] != "done":
                self._err(502 if job["status"] == "failed" else 503, job.get("error") or job["status"], "failed")
                return None
            return job
        finally:
            with self.st.lock:
                self.st.jobs.pop(job["job_id"], None)

    def _voice_transcribe(self, caller: Caller) -> None:
        """POST /v1/voice/transcribe?lang=xx, the recording as the body -> {"text", "language", "audio_s"}."""
        data = self._body(VOICE_MAX_BYTES)
        if data is None:
            return
        if len(data) < 64:
            return self._err(400, "the recording is empty", "bad_request")
        from urllib.parse import parse_qs
        q = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
        lang = re.sub(r"[^a-z-]", "", (q.get("lang") or [""])[0].lower())[:10] or None
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        job = self._voice_run(caller, "transcribe", ["transcribe"],
                              {"language": lang, "speakers": False, "max_s": VOICE_MAX_S},
                              {"audio": (data, "recording" + AUDIO_EXT.get(ctype, ".webm"))})
        if job is not None:
            r = job.get("_result") or {}
            self._json(200, {"text": r.get("text", ""), "language": r.get("language"), "audio_s": r.get("audio_s")})

    def _voice_speak(self, caller: Caller) -> None:
        """POST /v1/voice/speak {"text", "voice"?, "ref"? (data: URL), "ref_text"?, "language"?} -> MP3."""
        raw = self._body(VOICE_REF_MAX * 2 + 64 * 1024)
        if raw is None:
            return
        try:
            a = json.loads(raw or b"{}")
            if not isinstance(a, dict):
                raise ValueError
            p = {"text": _text(a.get("text"), "text", VOICE_MAX_CHARS),
                 "voice": _text(a.get("voice"), "voice", 300, False) or None,
                 "reference_text": _text(a.get("ref_text"), "ref_text", 500, False) or None,
                 "language": _text(a.get("language"), "language", 20, False) or None}
        except ValueError:
            return self._err(400, "the body is JSON: {text, voice?, ref?, ref_text?, language?}", "bad_request")
        except ToolError as e:
            return self._err(400, str(e), "bad_request")
        inputs = {}
        ref = a.get("ref")
        if ref:
            if not isinstance(ref, str) or not ref.startswith("data:audio/") or len(ref) > VOICE_REF_MAX * 4 // 3 + 64:
                return self._err(400, "ref is a data:audio/… URL of at most %d MB" % (VOICE_REF_MAX // 2**20),
                                 "bad_request")
            inputs["reference_audio"] = (ref, "voice")
        job = self._voice_run(caller, "speak", ["speak"], p, inputs)
        if job is not None:
            audio = job.get("_audio")
            if not audio:
                return self._err(502, "the speech model wrote no audio", "failed")
            secs = (job.get("_result") or {}).get("audio_s")
            self._send(200, audio, "audio/mpeg", {"X-Audio-Seconds": str(secs or "")})

    def _rpc(self, msg, caller: Caller) -> Optional[dict]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "invalid JSON-RPC message")
        method = msg.get("method")
        if method is None or "id" not in msg:
            return None
        mid, params = msg["id"], msg.get("params") or {}
        if not isinstance(params, dict):
            return rpc_error(mid, -32602, "params must be an object")
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "local-ai-studio", "title": "Local AI studio", "version": VERSION},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_defs()}
        elif method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return rpc_error(mid, -32602, "arguments must be an object")
            try:
                result = call_tool(self.st, caller, str(params.get("name")), args)
            except ToolError as e:
                result = _content(str(e), is_error=True)
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "logging/setLevel":
            result = {}
        else:
            return rpc_error(mid, -32601, "method not found: %s" % method)
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _keystore():
    from local_ai_comfy_secure import KeyStore      # router-keys.json + the admin key, re-read on change
    return KeyStore()


def serve(cfg: dict, keys=None) -> Server:
    st = Studio(cfg, keys or _keystore())
    threading.Thread(target=st.worker, daemon=True, name="studio-worker").start()
    threading.Thread(target=st.worker, args=(True,), daemon=True, name="studio-voice").start()

    def pruner():
        while True:
            time.sleep(600)
            try:
                n = st.prune()
                if n:
                    log.info("pruned %d expired jobs/uploads", n)
            except Exception:  # noqa: BLE001
                log.exception("prune")
    threading.Thread(target=pruner, daemon=True, name="studio-prune").start()
    srv = Server(("127.0.0.1", cfg["port"]), Handler)
    srv.studio = st                              # type: ignore[attr-defined]
    return srv


# --------------------------------------------------------------------------- self-test

FAKE_ENGINE = r'''
import json, sys, time
from pathlib import Path
step, d = sys.argv[1], Path(sys.argv[2])
p = json.loads((d / "work" / "params.json").read_text())
out = d / "out"; out.mkdir(exist_ok=True)
w = d / "work"
if step == "transcribe":
    data = (w / "in" / p["audio"]).read_bytes()
    r = {"model": "whisper", "text": "hello there general kenobi", "segments": [
        {"start": 0.0, "end": 3.0, "text": "hello there general kenobi"}], "audio_s": 3.0, "in_bytes": len(data)}
    if p.get("speakers"):
        r["words"] = [{"text": " hello", "start": 0.0, "end": 0.6}, {"text": " there", "start": 0.7, "end": 1.4},
                      {"text": " general", "start": 1.6, "end": 2.2}, {"text": " kenobi", "start": 2.3, "end": 3.0}]
elif step == "speakers":
    r = {"turns": [{"start": 0.0, "end": 1.55, "speaker": "SPEAKER_07"}, {"start": 1.55, "end": 3.0, "speaker": "SPEAKER_02"}]}
elif step == "speak":
    if p["text"] == "SLOW":
        time.sleep(30)
    (out / "speech.wav").write_bytes(b"RIFF" + b"\0" * 64); (out / "speech.mp3").write_bytes(b"ID3" + b"\0" * 32)
    r = {"model": "fake", "files": ["speech.wav", "speech.mp3"], "audio_s": 2.0}
elif step == "make_sound" and p["prompt"] == "BOOM":
    (w / "make_sound.json").write_text(json.dumps({"error": "the sound model ran out of memory"})); sys.exit(2)
elif step == "make_sound" and p["prompt"] == "CRASH":
    sys.exit(9)
elif step == "frames":
    (w / "frame-00.jpg").write_bytes(b"\xff\xd8fake")
    r = {"duration_s": 4.0, "frames": [{"t": 2.0, "file": "frame-00.jpg"}], "transcript": "a narrator talks", "segments": []}
else:
    (out / "x.wav").write_bytes(b"RIFF"); r = {"files": ["x.wav"]}
(w / (step + ".json")).write_text(json.dumps(r))
'''


def selftest() -> int:
    import hashlib
    import shutil
    import tempfile
    import local_ai_vault as vault
    if not vault.AVAILABLE:
        print("selftest: the cryptography package is missing")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="studio-test-"))
    fails = []
    n = [0]

    def ok(cond, what):
        n[0] += 1
        if not cond:
            fails.append(what)
            print("FAIL", what)

    # keys: a studio key, a second studio key, a key without studio
    import local_ai_access
    keys = {"ann": "mtr_test_ann_0123456789", "bob": "mtr_test_bob_0123456789", "cat": "mtr_test_cat_0123456789"}
    kf, af, cf = tmp / "router-keys.json", tmp / "router.key", tmp / "model-classes.json"
    kf.write_text(json.dumps({"keys": {
        "ann": {"hash": hashlib.sha256(keys["ann"].encode()).hexdigest(), "classes": ["unrestricted", "restricted"]},
        "bob": {"hash": hashlib.sha256(keys["bob"].encode()).hexdigest(), "classes": ["unrestricted", "restricted"]},
        "cat": {"hash": hashlib.sha256(keys["cat"].encode()).hexdigest(), "classes": ["unrestricted"]}}}))
    af.write_text("mtr_test_admin_000000000")
    cf.write_text(json.dumps({"models": {"studio": "restricted"}}))
    local_ai_access.KEYS_FILE, local_ai_access.CLASSES_FILE = kf, cf
    from local_ai_comfy_secure import KeyStore
    eng = tmp / "fake_engine.py"
    eng.write_text(FAKE_ENGINE)

    # a fake router for look_at_video: answers with what it was sent
    seen = {}

    class R(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen["auth"], seen["body"] = self.headers.get("Authorization"), body
            imgs = sum(1 for c in body["messages"][0]["content"] if c.get("type") == "image_url")
            ans = {"choices": [{"message": {"content": "<think>x</think>It shows %d frame(s); %s" % (
                imgs, body["messages"][0]["content"][-1]["text"])}}]}
            b = json.dumps(ans).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers()
            self.wfile.write(b)
    rs = ThreadingHTTPServer(("127.0.0.1", 0), R)
    threading.Thread(target=rs.serve_forever, daemon=True).start()

    cfg = {"home": tmp / "home", "jobs": tmp / "jobs", "port": 0, "router": "http://127.0.0.1:%d" % rs.server_port,
           "engine": str(eng), "python": sys.executable, "no_lease": True, "usage": tmp / "usage.jsonl",
           "public": "https://host.example/studio"}
    srv = serve(cfg, KeyStore(kf, af))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port

    def http(method, path, key=None, body=None, raw=None, headers=None):
        h = dict(headers or {})
        if key:
            h["Authorization"] = "Bearer " + key
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None and "Content-Type" not in h:
            h["Content-Type"] = "application/json"
        rq = urllib.request.Request(base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(rq, timeout=30) as r:
                b = r.read()
                return r.status, (json.loads(b) if r.headers.get("Content-Type", "").startswith("application/json") and b else b)
        except urllib.error.HTTPError as e:
            b = e.read()
            try:
                return e.code, json.loads(b)
            except ValueError:
                return e.code, b

    def call(key, tool, args):
        st_, v = http("POST", "/studio/mcp", key, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                   "params": {"name": tool, "arguments": args}})
        r = v["result"]
        return "\n".join(c.get("text", "") for c in r["content"] if c.get("type") == "text"), r["isError"], r

    A, B, C = keys["ann"], keys["bob"], keys["cat"]
    try:
        # sign-in
        ok(http("POST", "/mcp", None, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 401, "no key: 401")
        ok(http("POST", "/mcp", "mtr_wrong", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 401, "wrong key: 401")
        ok(http("POST", "/mcp", C, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 403, "no studio class: 403")
        ok(http("GET", "/health")[0] == 200 and http("GET", "/v1/queue")[0] == 200, "health and queue are open")
        st_, v = http("POST", "/studio/mcp", A, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                 "params": {"protocolVersion": "2025-06-18"}})
        ok(v["result"]["protocolVersion"] == "2025-06-18" and "Studio" in v["result"]["instructions"], "initialize")
        st_, v = http("POST", "/studio/mcp", A, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in v["result"]["tools"]]
        ok(names[:7] == ["transcribe", "speak", "make_sound", "make_music", "read_text", "look_at_video",
                         "smooth_video"] and "fetch_output" in names, "tools/list")
        ok(http("POST", "/studio/mcp", A, {"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202,
           "a notification gets 202")

        # upload -> transcribe with speakers, waited for
        st_, v = http("POST", "/studio/v1/uploads?name=../../etc/meeting.wav", A, raw=b"RIFFaudio-bytes",
                      headers={"Content-Type": "application/octet-stream"})
        h = v.get("handle", "")
        ok(st_ == 201 and re.match(r"^upload:[a-f0-9]{16}/etc_meeting\.wav$|^upload:[a-f0-9]{16}/meeting\.wav$", h),
           "upload: a handle, the name made safe (%s)" % h)
        up = cfg["jobs"] / "_uploads" / h.split(":")[1].split("/")[0]
        ok(not any(b"audio-bytes" in f.read_bytes() for f in up.rglob("*") if f.is_file()), "the upload is sealed on disk")
        txt, err, _ = call(A, "transcribe", {"audio": h, "speakers": True, "wait_seconds": 20})
        ok(not err and "Speaker 1: hello there" in txt and "Speaker 2: general kenobi" in txt
           and "transcript.srt" in txt, "transcribe + speakers: labelled, renamed in order, files listed")
        jid = re.search(r"job (st_[a-f0-9]{16})", txt).group(1)
        jd = cfg["jobs"] / jid
        disk = json.loads((jd / "job.json").read_text())
        ok(disk["status"] == "done" and "prompt" not in disk and "sealed" in disk and not (jd / "work").exists()
           and all(f.name.endswith(".sealed") for f in (jd / "out").iterdir()), "finished job sealed, work dir gone")
        ok("general kenobi" not in json.dumps(disk) and all(b"kenobi" not in f.read_bytes() for f in jd.rglob("*")
                                                            if f.is_file()), "no transcript in the clear on disk")
        st_, data = http("GET", "/studio/v1/jobs/%s/files/transcript.srt" % jid, A)
        ok(st_ == 200 and b"00:00:00,000 --> 00:00:01,400" in data and b"Speaker 1" in data, "download: owner gets the SRT")
        ok(http("GET", "/studio/v1/jobs/%s/files/transcript.srt" % jid, B)[0] == 404, "download: another key gets 404")
        st_, info = http("GET", "/studio/v1/jobs/%s" % jid, A)
        ok(st_ == 200 and info["status"] == "done" and [f["name"] for f in info["files"]] ==
           ["transcript.txt", "transcript.srt", "transcript.json"] and http("GET", "/studio/v1/jobs/%s" % jid, B)[0] == 404,
           "job info: the owner gets the file list, others 404")
        ok(http("GET", "/studio/v1/jobs/%s/files/..%%2Fjob.json" % jid, A)[0] in (404, 400), "download: no path tricks")
        txt, err, _ = call(B, "get_job", {"id": jid})
        ok(err and "unknown job" in txt, "another key: unknown job")
        txt, err, _ = call(A, "get_job", {"id": jid})
        ok(not err and "Speaker 2: general kenobi" in txt, "get_job: the result again")
        st_ = cfg["jobs"]
        studio = srv.studio                         # type: ignore[attr-defined]
        studio.jobs[jid].pop("_result", None)
        txt, err, _ = call(A, "get_job", {"id": jid})
        ok(not err and "Speaker 2: general kenobi" in txt, "get_job: opened from the sealed copy with the key")
        ok(json.loads((jd / "job.json").read_text()).get("downloaded"), "a download is recorded (1 h clock)")

        # inputs: host paths refused, data: URLs, own job outputs, other people's uploads
        txt, err, _ = call(A, "transcribe", {"audio": "/etc/passwd"})
        ok(err and "not host paths" in txt, "a host path is refused")
        txt, err, _ = call(B, "transcribe", {"audio": h})
        ok(err and "unknown upload" in txt, "another key cannot use my upload")
        txt, err, _ = call(A, "transcribe", {"audio": "data:audio/wav;base64," + base64.b64encode(b"RIFFx").decode(),
                                              "wait_seconds": 20})
        ok(not err and "hello there" in txt, "a data: URL input")
        txt, err, _ = call(A, "speak", {"text": "Hello", "voice": "a calm voice", "wait_seconds": 20})
        sj = re.search(r"job (st_[a-f0-9]{16})", txt).group(1)
        ok(not err and "speech.mp3" in txt, "speak: files listed")
        txt, err, _ = call(A, "transcribe", {"audio": "job:%s/speech.wav" % sj[3:], "wait_seconds": 20})
        ok(not err and "hello there" in txt, "a job:<id>/<file> handle from my own result")
        txt, err, _ = call(B, "transcribe", {"audio": "job:%s/speech.wav" % sj[3:]})
        ok(err and "unknown job" in txt, "not from someone else's job")
        _, err, r = call(A, "fetch_output", {"id": sj, "file": "speech.mp3"})
        ok(not err and r["content"][0]["type"] == "audio" and r["content"][0]["mimeType"] == "audio/mpeg",
           "fetch_output: audio inline")

        # failures, cancel, queue
        txt, err, _ = call(A, "make_sound", {"prompt": "BOOM", "wait_seconds": 20})
        ok(err and "ran out of memory" in txt, "an engine's own error comes back")
        txt, err, _ = call(A, "make_sound", {"prompt": "CRASH", "wait_seconds": 20})
        ok(err and "stopped unexpectedly" in txt, "an engine crash is a failed job, the worker lives on")
        txt, err, _ = call(A, "make_sound", {"prompt": "x", "kind": "nope"})
        ok(err and "kind is" in txt, "argument checks")
        txt, err, _ = call(A, "speak", {"text": "SLOW", "wait_seconds": 1})
        slow = re.search(r"Job (st_[a-f0-9]{16}) is (running|queued)", txt)
        ok(slow is not None, "a long job returns its id")
        txt2, _, _ = call(A, "speak", {"text": "after", "wait_seconds": 0})
        queued = re.search(r"Job (st_[a-f0-9]{16}) is queued", txt2)
        st_, q = http("GET", "/v1/queue")
        ok(queued and len(q["jobs"]) == 2 and "key" not in q["jobs"][0], "queue: one running, one waiting, no names")
        st_, q = http("GET", "/v1/queue", "mtr_test_admin_000000000")
        ok(q["jobs"][0].get("key") == "ann", "queue: the admin key sees owners")
        extra = [call(A, "make_sound", {"prompt": "x", "wait_seconds": 0}) for _ in range(6)]
        txt, err, _ = call(A, "make_sound", {"prompt": "x", "wait_seconds": 0})
        ok(err and "8 studio jobs" in txt, "at most 8 waiting or running per key")
        for t_, e_, _r in extra:
            call(A, "cancel_job", {"id": re.search(r"(st_[a-f0-9]{16})", t_).group(1)})
        time.sleep(1.0)
        txt, err, _ = call(A, "cancel_job", {"id": queued.group(1)})
        ok("cancelled" in txt, "cancel a queued job")
        txt, err, _ = call(A, "cancel_job", {"id": slow.group(1)})
        t0 = time.time()
        while studio.jobs[slow.group(1)]["status"] not in TERMINAL and time.time() - t0 < 10:
            time.sleep(0.2)
        ok(studio.jobs[slow.group(1)]["status"] == "cancelled" and time.time() - t0 < 10, "cancel a running job: stopped")

        # look_at_video: frames + transcript to the router with the caller's key
        txt, err, _ = call(A, "look_at_video", {"video": "data:video/mp4;base64," + base64.b64encode(b"mp4").decode(),
                                                 "question": "What colour?", "wait_seconds": 20})
        ok(not err and txt.startswith("It shows 1 frame(s); Transcript: a narrator talks") and "<think>" not in txt,
           "look_at_video: frames and transcript sent, the thinking dropped")
        ok(seen.get("auth") == "Bearer " + A and "What colour?" in json.dumps(seen["body"]),
           "look_at_video: with the caller's own key and question")

        # voice for the chat page: limits, CORS, an answer in the same request, nothing kept, own lane
        ORIGIN = CORS_ORIGINS[0]

        def raw_req(method, path, key=None, data=None, headers=None):
            h = dict(headers or {})
            if key:
                h["Authorization"] = "Bearer " + key
            rq = urllib.request.Request(base + path, data=data, method=method, headers=h)
            try:
                with urllib.request.urlopen(rq, timeout=60) as r:
                    return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
            except urllib.error.HTTPError as e:
                return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

        st_, v = http("GET", "/studio/v1/voice", A)
        ok(st_ == 200 and v["voice"] is True and v["max_chars"] == VOICE_MAX_CHARS, "voice: a studio key may use it")
        ok(http("GET", "/studio/v1/voice", C)[0] == 403 and http("GET", "/studio/v1/voice")[0] == 401,
           "voice: not without studio, not without a key")
        st_, hd, _b = raw_req("OPTIONS", "/studio/v1/voice/speak", headers={
            "Origin": ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"})
        ok(st_ == 204 and hd.get("access-control-allow-origin") == ORIGIN
           and "Authorization" in hd.get("access-control-allow-headers", ""), "voice: the website's preflight passes")
        st_, hd, _b = raw_req("OPTIONS", "/studio/v1/voice/speak", headers={"Origin": "https://evil.example"})
        ok(st_ == 403 and "access-control-allow-origin" not in hd, "voice: another site's preflight fails")
        before = {d.name for d in cfg["jobs"].glob("st_*")}
        rec = b"\x1aE\xdf\xa3" + b"opus-recording-bytes" * 8
        st_, hd, b = raw_req("POST", "/studio/v1/voice/transcribe", A, rec,
                             {"Content-Type": "audio/webm;codecs=opus", "Origin": ORIGIN})
        r = json.loads(b) if st_ == 200 else {}
        ok(st_ == 200 and r.get("text") == "hello there general kenobi" and hd.get("access-control-allow-origin") == ORIGIN,
           "voice: transcribe answers in the same request, readable by the website (%s)" % st_)
        ok({d.name for d in cfg["jobs"].glob("st_*")} == before and not any(j.get("voice") for j in studio.jobs.values())
           and not any(b"opus-recording-bytes" in f.read_bytes() for f in cfg["jobs"].rglob("*") if f.is_file()),
           "voice: nothing of the recording or the job is kept")
        lines = [json.loads(l) for l in cfg["usage"].read_text().splitlines()]
        ok(lines[-1]["tool"] == "transcribe" and lines[-1].get("via") == "voice" and "text" not in lines[-1],
           "voice: a usage line, marked voice, without the words")
        ref = "data:audio/mpeg;base64," + base64.b64encode(b"ID3" + b"\0" * 200).decode()
        st_, hd, b = raw_req("POST", "/studio/v1/voice/speak", A, json.dumps(
            {"text": "Here is a piece of the reply.", "ref": ref, "ref_text": "Hello."}).encode(),
            {"Content-Type": "application/json", "Origin": ORIGIN})
        ok(st_ == 200 and b.startswith(b"ID3") and hd.get("content-type") == "audio/mpeg"
           and hd.get("x-audio-seconds") == "2.0" and "X-Audio-Seconds" in hd.get("access-control-expose-headers", ""),
           "voice: speak returns the MP3 and its length (%s)" % st_)
        ok({d.name for d in cfg["jobs"].glob("st_*")} == before, "voice: speak keeps nothing either")
        bad = [raw_req("POST", "/studio/v1/voice/speak", A, json.dumps({"text": "x" * (VOICE_MAX_CHARS + 1)}).encode())[0],
               raw_req("POST", "/studio/v1/voice/speak", A, json.dumps({"text": "hi", "ref": "/etc/passwd"}).encode())[0],
               raw_req("POST", "/studio/v1/voice/transcribe", A, b"tiny")[0],
               raw_req("POST", "/studio/v1/voice/transcribe", C, rec)[0]]
        ok(bad == [400, 400, 400, 403], "voice: too long, a path for a voice, an empty recording, no studio: %s" % bad)
        # its own lane: a voice step is answered while a long studio job runs
        txt, _, _ = call(A, "speak", {"text": "SLOW", "wait_seconds": 1})
        long_job = re.search(r"Job (st_[a-f0-9]{16})", txt).group(1)
        t0 = time.time()
        st_, hd, b = raw_req("POST", "/studio/v1/voice/transcribe", A, rec, {"Content-Type": "audio/mp4"})
        ok(st_ == 200 and time.time() - t0 < 10, "voice: not queued behind a long studio job (%.1f s)" % (time.time() - t0))
        call(A, "cancel_job", {"id": long_job})
        # three at once per key, then 429
        outs = []
        th = [threading.Thread(target=lambda: outs.append(raw_req("POST", "/studio/v1/voice/speak", A,
                                                                  json.dumps({"text": "SLOW"}).encode())[0]))
              for _ in range(3)]
        for t_ in th:
            t_.start()
        t0 = time.time()
        while sum(1 for j in list(studio.jobs.values()) if j.get("voice")) < 3 and time.time() - t0 < 10:
            time.sleep(0.1)
        st_, _h, b = raw_req("POST", "/studio/v1/voice/speak", A, json.dumps({"text": "one more"}).encode())
        ok(st_ == 429, "voice: at most %d waiting per key (%s)" % (VOICE_PER_OWNER, st_))
        for j in [j for j in list(studio.jobs.values()) if j.get("voice")]:
            studio.cancel(Caller("ann", A), j["job_id"])
        for t_ in th:
            t_.join(20)
        t0 = time.time()                            # each request forgets its step right after answering
        while any(j.get("voice") for j in list(studio.jobs.values())) and time.time() - t0 < 5:
            time.sleep(0.05)
        ok(len(outs) == 3 and all(o in (502, 503) for o in outs) and not any(j.get("voice") for j in studio.jobs.values()),
           "voice: cancelled steps answer and are forgotten (%s)" % outs)
        # the router lease: interactive for voice, not for other jobs
        import types
        got = []

        class FakeLease:
            def __init__(self, name, gb, **kw):
                got.append(dict(kw, gb=gb))

            def acquire(self):
                return True

            def release(self):
                pass
        real_mod = sys.modules.get("local_ai_lease")
        sys.modules["local_ai_lease"] = types.SimpleNamespace(MemoryLease=FakeLease)
        studio.cfg["no_lease"] = False
        try:
            raw_req("POST", "/studio/v1/voice/transcribe", A, rec)
            call(A, "transcribe", {"audio": "data:audio/wav;base64," + base64.b64encode(b"RIFFx").decode(),
                                   "wait_seconds": 20})
        finally:
            studio.cfg["no_lease"] = True
            if real_mod is not None:
                sys.modules["local_ai_lease"] = real_mod
            else:
                sys.modules.pop("local_ai_lease", None)
        ok(len(got) == 2 and got[0]["interactive"] is True and got[0]["wait_timeout_s"] == VOICE_LEASE_WAIT_S
           and got[1]["interactive"] is False and got[1]["wait_timeout_s"] == 900,
           "voice: its lease is part of a chat; other jobs' are not (%s)" % got)
        # the engine's speech language: a code or a name, else auto (mlx-audio's own default was English)
        import local_ai_studio_engine as eng_mod
        ok([eng_mod.tts_lang(x) for x in (None, "", "zh", "zh-CN", "Chinese", "en", "xx")] ==
           ["auto", "auto", "chinese", "chinese", "chinese", "english", "auto"], "engine: speech language")

        # list, usage, prune, restart
        txt, err, _ = call(A, "list_jobs", {"limit": 50})
        ok(txt.count("st_") >= 6 and "transcribe" in txt, "list_jobs: mine")
        txt, err, _ = call(B, "list_jobs", {})
        ok("no studio jobs" in txt, "list_jobs: not other people's")
        lines = [json.loads(l) for l in cfg["usage"].read_text().splitlines()]
        ok(any(l["tool"] == "transcribe" and l["owner"] == "ann" and l["status"] == "done" for l in lines),
           "usage lines for the Usage tab")
        ok(studio.prune(time.time() + 49 * 3600) >= 6 and not jd.exists() and not up.exists(),
           "prune: finished jobs after 48 h, uploads after 24 h")
        studio2 = Studio(dict(cfg), KeyStore(kf, af))
        (cfg["jobs"] / "st_0123456789abcdef").mkdir()
        (cfg["jobs"] / "st_0123456789abcdef" / "job.json").write_text(json.dumps(
            {"job_id": "st_0123456789abcdef", "owner": "ann", "status": "running", "tool": "speak", "created": 1}))
        studio2._load()
        ok(studio2.jobs["st_0123456789abcdef"]["status"] == "failed", "start-up: a job left running is failed")
        vd = cfg["jobs"] / "st_fedcba9876543210"
        (vd / "work" / "in").mkdir(parents=True)
        (vd / "job.json").write_text(json.dumps({"job_id": vd.name, "tool": "speak", "voice": True}))
        (vd / "work" / "params.json").write_text(json.dumps({"text": "private words"}))
        studio3 = Studio(dict(cfg), KeyStore(kf, af))
        ok(not vd.exists() and vd.name not in studio3.jobs, "start-up: a voice step cut off by a restart is deleted")
    finally:
        srv.shutdown()
        rs.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print("selftest: %d checks, %d failed" % (n[0], len(fails)))
    return 1 if fails else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local AI studio (MCP)")
    ap.add_argument("cmd", choices=["serve", "selftest"])
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if a.cmd == "selftest":
        logging.getLogger().setLevel(logging.ERROR)
        return selftest()
    cfg = _cfg()
    srv = serve(cfg)
    log.info("studio on 127.0.0.1:%d (jobs %s)", cfg["port"], cfg["jobs"])
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
