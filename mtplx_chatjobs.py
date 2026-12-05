"""Background chat jobs: a chat completion that survives the client going away.

A normal chat request is a streaming HTTP call; if the client disconnects (a
phone app switched to the background, a laptop lid closed) the reply is lost.
A *chat job* is the same request submitted once and finished by the host:

    POST   /v1/chat/jobs              body = an ordinary chat-completions request
    GET    /v1/chat/jobs              your jobs (metadata only)
    GET    /v1/chat/jobs/<id>         status; ?wait=<seconds> long-polls
    GET    /v1/chat/jobs/<id>/result  the finished chat.completion (opened in
                                      memory with your key)
    DELETE /v1/chat/jobs/<id>         cancel, or delete now

How it works
  The worker replays the request against the router's own loopback endpoint
  with the owner's key, so queueing, model classes, memory admission, usage
  accounting and session handling are exactly those of a normal chat. It reads
  the stream to the end, assembles one chat.completion and stores it.

Privacy (same scheme as images/video/3D, see SECURITY.md and mtplx_vault.py)
  * While queued or running the request is a plain file in a private folder
    (the model has to read it) and the owner's key is held in this process's
    memory only. The key is never written to disk, so a router restart cannot
    resume a job: it is marked failed and the client submits it again.
  * The moment the job finishes, the request (messages and attached images)
    and the reply are sealed to the owner's public key (X25519 + AES-256-GCM)
    and the plain copies are deleted. Only metadata stays readable: job id,
    status, the key's NAME, model, times, token counts.
  * Finished jobs are deleted ``retention_h`` hours after they finished
    (default 48), by a pruner that runs every few minutes.
  * If the encryption library is missing the service refuses new jobs rather
    than keep plaintext.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import secrets
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Optional

import mtplx_vault as vault

log = logging.getLogger("mtplx.chatjobs")

ID_PREFIX = "chatjob_"
REQUEST_FILE = "request.json"
RESULT_FILE = "result.json"
ACTIVE = ("queued", "running")
TERMINAL = vault.TERMINAL            # done, failed, cancelled

DEFAULT_RETENTION_H = 48.0
DEFAULT_MAX_TOTAL_WAIT_S = 4 * 3600.0   # queue retries + generation, per job
MAX_ACTIVE_PER_KEY = 8
MAX_ACTIVE_TOTAL = 32
MAX_STORED_PER_KEY = 200
MAX_WAIT_PARAM_S = 30.0
PRUNE_EVERY_S = 300.0
QUEUE_MARKER_ID = "chatcmpl-mtplx-queued-"   # the router's "you are queued" chunk
# Errors the router emits when the queue is busy; retrying is safe because
# nothing was generated.
RETRY_TYPES = ("queue_timeout", "queue_full", "session_busy_timeout")
# Headers a client may send that change how the router treats the request.
FORWARD_HEADERS = ("x-mtplx-session-id", "x-session-affinity", "x-session-id",
                   "x-claude-code-session-id", "x-claude-code-agent-id",
                   "x-openwebui-chat-id", "x-openwebui-user-id",
                   "x-mtplx-request-kind")   # same names the router's session_key() reads


class JobError(Exception):
    """Carries an HTTP status for the router handler."""

    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Stream assembly: SSE chat chunks -> one chat.completion message
# ---------------------------------------------------------------------------


class Assembler:
    """Folds chat.completion.chunk deltas into a chat.completion object."""

    def __init__(self) -> None:
        self.id = ""
        self.model = ""
        self.created = 0
        self.content: list = []
        self.reasoning: list = []
        self.tool_calls: dict = {}
        self.finish: Optional[str] = None
        self.usage: Optional[dict] = None
        self.chars = 0
        self.saw_delta = False

    def feed(self, obj: dict) -> None:
        if obj.get("id") and not self.id:
            self.id = str(obj["id"])
        if obj.get("model"):
            self.model = str(obj["model"])
        if obj.get("created") and not self.created:
            self.created = int(obj["created"])
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                self.content.append(text)
                self.chars += len(text)
                self.saw_delta = True
            for rkey in ("reasoning_content", "reasoning"):
                rtext = delta.get(rkey)
                if isinstance(rtext, str) and rtext:
                    self.reasoning.append(rtext)
                    self.chars += len(rtext)
                    self.saw_delta = True
                    break
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                slot = self.tool_calls.setdefault(
                    int(tc.get("index", 0)),
                    {"id": "", "type": "function",
                     "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str):
                    slot["function"]["arguments"] += fn["arguments"]
                    self.chars += len(fn["arguments"])
                self.saw_delta = True
            if choice.get("finish_reason"):
                self.finish = choice["finish_reason"]

    def completion(self) -> dict:
        message: dict = {"role": "assistant",
                         "content": "".join(self.content) or None}
        if self.reasoning:
            message["reasoning_content"] = "".join(self.reasoning)
        if self.tool_calls:
            message["tool_calls"] = [self.tool_calls[i]
                                     for i in sorted(self.tool_calls)]
        out = {
            "id": self.id or "chatcmpl-job",
            "object": "chat.completion",
            "created": self.created or int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": self.finish or "stop"}],
        }
        if self.usage:
            out["usage"] = self.usage
        return out


# ---------------------------------------------------------------------------
# The job manager
# ---------------------------------------------------------------------------


class ChatJobs:
    def __init__(self, root: Path, router_url: str,
                 retention_h: float = DEFAULT_RETENTION_H,
                 max_total_wait_s: float = DEFAULT_MAX_TOTAL_WAIT_S,
                 retry_sleep_s: float = 10.0) -> None:
        self.root = Path(root)
        self.router_url = router_url.rstrip("/")
        self.retention_s = float(retention_h) * 3600.0
        self.max_total_wait_s = float(max_total_wait_s)
        self.retry_sleep_s = float(retry_sleep_s)
        self.lock = threading.RLock()
        self.live: dict = {}            # job_id -> runtime state (memory only)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(str(self.root), 0o700)

    # -- availability -------------------------------------------------------

    @staticmethod
    def available() -> bool:
        return bool(vault.AVAILABLE)

    # -- disk ---------------------------------------------------------------

    def _dir(self, job_id: str) -> Path:
        # Ids are generated here; reject anything that could leave the root.
        if not job_id.startswith(ID_PREFIX) or not job_id.replace("_", "").replace("-", "").isalnum():
            raise JobError(404, "unknown job", "not_found")
        return self.root / job_id

    def load(self, job_id: str) -> Optional[dict]:
        try:
            path = self._dir(job_id) / "job.json"
            return json.loads(path.read_text())
        except (OSError, ValueError, JobError):
            return None

    def store(self, data: dict) -> None:
        """Write job.json; on a terminal status seal everything else."""
        job_dir = self._dir(data["id"])
        if data.get("status") in TERMINAL:
            data.setdefault("finished", time.time())
            pub = data.get("pub")
            if vault.AVAILABLE and pub:
                vault.seal_dir(job_dir, pub)
        _write_private(job_dir / "job.json", json.dumps(data).encode())

    @staticmethod
    def public_view(data: dict, live: Optional[dict] = None) -> dict:
        view = {
            "id": data["id"], "object": "chat.job", "status": data["status"],
            "model": data.get("model"), "created": int(data.get("created", 0)),
        }
        for k in ("finished", "downloaded"):
            if data.get(k) is not None:
                view[k] = int(data[k])
        if data.get("finished") is not None:
            view["expires"] = int(data["finished"] + data.get("retention_s", 0))
        if data.get("error"):
            view["error"] = data["error"]
        if data.get("usage"):
            view["usage"] = data["usage"]
        if live is not None and data["status"] in ACTIVE:
            view["output_chars"] = live.get("chars", 0)
            if live.get("attempts", 1) > 1:
                view["attempts"] = live["attempts"]
        return view

    # -- submit -------------------------------------------------------------

    def submit(self, raw_key: str, owner: str, body: dict, model_id: str,
               headers: dict) -> dict:
        if not vault.AVAILABLE:
            raise JobError(503, "background chat is unavailable: the host's "
                                "encryption library is missing, and jobs are "
                                "never stored unsealed", "unavailable")
        if not raw_key:
            raise JobError(400, "background chat needs an API key", "invalid_request_error")
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise JobError(400, "body must be a chat-completions request with "
                                "a non-empty 'messages' list", "invalid_request_error")
        with self.lock:
            mine = [d for d in self._all() if d.get("owner") == owner]
            active_mine = sum(1 for d in mine if d["status"] in ACTIVE)
            if active_mine >= MAX_ACTIVE_PER_KEY:
                raise JobError(429, f"you already have {active_mine} unfinished "
                                    "background chats; wait for one to finish "
                                    "or cancel one", "too_many_jobs")
            if len(self.live) >= MAX_ACTIVE_TOTAL:
                raise JobError(429, "the host has too many background chats "
                                    "running; try again shortly", "too_many_jobs")
            if len(mine) >= MAX_STORED_PER_KEY:
                raise JobError(429, f"you have {len(mine)} stored jobs; delete "
                                    "some", "too_many_jobs")
            job_id = ID_PREFIX + secrets.token_urlsafe(12).replace("-", "a")
            job_dir = self.root / job_id
            os.mkdir(str(job_dir), 0o700)
            req = dict(body)
            req["stream"] = True
            fwd = {k: v for k, v in headers.items() if k.lower() in FORWARD_HEADERS}
            _write_private(job_dir / REQUEST_FILE,
                           json.dumps({"body": req, "headers": fwd}).encode())
            data = {
                "id": job_id, "owner": owner, "pub": vault.pub_for(raw_key),
                "status": "queued", "model": model_id, "created": time.time(),
                "retention_s": self.retention_s,
            }
            _write_private(job_dir / "job.json", json.dumps(data).encode())
            live = {"chars": 0, "attempts": 0, "cancel": threading.Event(),
                    "conn": None, "done": threading.Event()}
            self.live[job_id] = live
        t = threading.Thread(target=self._run, args=(job_id, raw_key),
                             name=job_id, daemon=True)
        t.start()
        log.info("chat job %s queued for %s (%s)", job_id, owner, model_id)
        return self.public_view(data, live)

    # -- worker -------------------------------------------------------------

    def _finish(self, job_id: str, status: str, error: str = "",
                completion: Optional[dict] = None) -> None:
        with self.lock:
            data = self.load(job_id)
            if data is None:
                return
            job_dir = self._dir(job_id)
            if data["status"] in TERMINAL:      # e.g. cancelled while running
                return
            if completion is not None:
                _write_private(job_dir / RESULT_FILE,
                               json.dumps(completion).encode())
                if completion.get("usage"):
                    data["usage"] = {k: completion["usage"].get(k) for k in
                                     ("prompt_tokens", "completion_tokens",
                                      "total_tokens")
                                     if isinstance(completion["usage"].get(k), int)}
            data["status"] = status
            if error:
                data["error"] = error[:300]
            self.store(data)
            live = self.live.pop(job_id, None)
        if live is not None:
            live["done"].set()
        log.info("chat job %s %s%s", job_id, status, f" ({error})" if error else "")

    def _run(self, job_id: str, raw_key: str) -> None:
        live = self.live.get(job_id)
        try:
            payload = json.loads((self._dir(job_id) / REQUEST_FILE).read_text())
            deadline = time.time() + self.max_total_wait_s
            while True:
                if live["cancel"].is_set():
                    self._finish(job_id, "cancelled", "cancelled")
                    return
                live["attempts"] += 1
                outcome, detail, completion = self._attempt(
                    job_id, raw_key, payload, live)
                if live["cancel"].is_set():
                    self._finish(job_id, "cancelled", "cancelled")
                    return
                if outcome == "done":
                    self._finish(job_id, "done", completion=completion)
                    return
                if outcome == "retry" and time.time() + self.retry_sleep_s < deadline:
                    live["cancel"].wait(self.retry_sleep_s)
                    continue
                self._finish(job_id, "failed",
                             detail or "the host could not complete the request")
                return
        except Exception as exc:  # noqa: BLE001 - never leave a job "running"
            log.exception("chat job %s crashed", job_id)
            self._finish(job_id, "failed", f"internal error: {type(exc).__name__}")
        finally:
            # raw_key goes out of scope with this frame; nothing keeps it.
            raw_key = ""  # noqa: F841

    def _attempt(self, job_id: str, raw_key: str, payload: dict, live: dict):
        """One loopback request. -> (outcome, detail, completion)."""
        parsed = urllib_parse(self.router_url)
        conn = http.client.HTTPConnection(parsed[0], parsed[1], timeout=7200)
        live["conn"] = conn
        asm = Assembler()
        try:
            headers = {"Authorization": "Bearer " + raw_key,
                       "Content-Type": "application/json",
                       "Accept": "text/event-stream",
                       "x-mtplx-purpose": "background_chat"}
            headers.update(payload.get("headers") or {})
            conn.request("POST", "/v1/chat/completions",
                         body=json.dumps(payload["body"]).encode(), headers=headers)
            # getresponse() drops conn.sock for close-delimited replies, so
            # keep our own handle: cancel shuts it down to unblock the reader.
            live["sock"] = conn.sock
            resp = conn.getresponse()
            if resp.status != 200:
                raw = resp.read()
                try:
                    err = json.loads(raw).get("error", {})
                except ValueError:
                    err = {}
                kind = err.get("type", "")
                msg = err.get("message") or f"router answered HTTP {resp.status}"
                if resp.status in (429, 503) and kind in RETRY_TYPES:
                    return "retry", msg, None
                return "fail", msg, None
            error = None
            saw_done = False
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("error"):
                    error = obj["error"]
                    break
                if str(obj.get("id", "")).startswith(QUEUE_MARKER_ID):
                    continue                    # the router's "queued" notice
                asm.feed(obj)
                live["chars"] = asm.chars
                if asm.saw_delta:
                    self._mark_running(job_id)
            if error:
                kind = error.get("type", "")
                msg = error.get("message") or kind or "upstream error"
                if not asm.saw_delta and kind in RETRY_TYPES:
                    return "retry", msg, None
                return "fail", msg, None
            if live["cancel"].is_set():
                return "fail", "cancelled", None
            if not asm.saw_delta and asm.finish is None:
                return "fail", "the model returned no reply", None
            if asm.finish is None and not saw_done:
                # The stream was cut (router or engine restarted mid-reply):
                # never present a truncated reply as a finished one.
                return "fail", "the reply was cut off before it finished", None
            return "done", "", asm.completion()
        except (OSError, http.client.HTTPException) as exc:
            if live["cancel"].is_set():
                return "fail", "cancelled", None
            return "fail", f"lost contact with the model server: {type(exc).__name__}", None
        finally:
            live["conn"] = None
            live["sock"] = None
            try:
                conn.close()
            except OSError:
                pass

    def _mark_running(self, job_id: str) -> None:
        with self.lock:
            data = self.load(job_id)
            if data and data["status"] == "queued":
                data["status"] = "running"
                data["started"] = time.time()
                _write_private(self._dir(job_id) / "job.json",
                               json.dumps(data).encode())

    # -- queries ------------------------------------------------------------

    def _all(self) -> list:
        out = []
        try:
            names = sorted(os.listdir(str(self.root)))
        except OSError:
            return out
        for name in names:
            if name.startswith(ID_PREFIX):
                d = self.load(name)
                if d:
                    out.append(d)
        return out

    def list_jobs(self, owner: Optional[str], limit: int = 50) -> list:
        """Newest first. ``owner`` None = every job (admin; metadata only)."""
        jobs = [d for d in self._all() if owner is None or d.get("owner") == owner]
        jobs.sort(key=lambda d: d.get("created", 0), reverse=True)
        out = []
        for d in jobs[:max(1, min(limit, 200))]:
            v = self.public_view(d, self.live.get(d["id"]))
            if owner is None:
                v["owner"] = d.get("owner")
            out.append(v)
        return out

    def _authorized(self, job_id: str, owner: str, is_admin: bool) -> dict:
        data = self.load(job_id)
        if data is None:
            raise JobError(404, "unknown job (it may have expired)", "not_found")
        if data.get("owner") != owner and not is_admin:
            # Same answer as an unknown id: do not confirm other people's ids.
            raise JobError(404, "unknown job (it may have expired)", "not_found")
        return data

    def status(self, job_id: str, owner: str, is_admin: bool,
               wait_s: float = 0.0) -> dict:
        data = self._authorized(job_id, owner, is_admin)
        wait_s = max(0.0, min(float(wait_s), MAX_WAIT_PARAM_S))
        if wait_s and data["status"] in ACTIVE:
            live = self.live.get(job_id)
            if live is not None:
                live["done"].wait(wait_s)
                data = self.load(job_id) or data
        view = self.public_view(data, self.live.get(job_id))
        if is_admin and data.get("owner") != owner:
            view["owner"] = data.get("owner")
        return view

    def result(self, job_id: str, raw_key: str, owner: str,
               is_admin: bool = False) -> dict:
        data = self._authorized(job_id, owner, is_admin)
        if data.get("owner") != owner:
            # Only the admin gets here: metadata is visible, content is not.
            raise JobError(403, "this result is sealed to its owner's key; "
                                "even the admin key cannot open it", "forbidden")
        if data["status"] in ACTIVE:
            raise JobError(409, "the job has not finished yet", "job_not_finished")
        if data["status"] != "done":
            raise JobError(409, data.get("error") or f"job {data['status']}",
                           "job_" + data["status"])
        job_dir = self._dir(job_id)
        blob, err = vault.read_artifact(job_dir, RESULT_FILE, raw_key)
        if err == "denied":
            raise JobError(403, "this result is sealed to the key that created "
                                "it", "forbidden")
        if blob is None:
            raise JobError(404, "the result is no longer on the host", "not_found")
        with self.lock:
            fresh = self.load(job_id)
            if fresh is not None:
                now = time.time()
                fresh.setdefault("downloaded", now)
                fresh["touched"] = now
                _write_private(job_dir / "job.json", json.dumps(fresh).encode())
        return json.loads(blob)

    def delete(self, job_id: str, owner: str, is_admin: bool) -> dict:
        data = self._authorized(job_id, owner, is_admin)
        job_dir = self._dir(job_id)
        live = self.live.get(job_id)
        if live is not None and data["status"] in ACTIVE:
            live["cancel"].set()
            sock = live.get("sock")
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)        # unblock the reader
                except OSError:
                    pass
            live["done"].wait(10.0)
            return {"id": job_id, "object": "chat.job", "status": "cancelled"}
        shutil.rmtree(str(job_dir), ignore_errors=True)
        return {"id": job_id, "object": "chat.job", "deleted": True}

    # -- lifecycle ----------------------------------------------------------

    def adopt(self) -> int:
        """Start-up: unfinished jobs cannot continue (the owner's key was only
        in memory), so fail and seal them; the client resubmits."""
        n = 0
        for d in self._all():
            if d["status"] in ACTIVE and d["id"] not in self.live:
                d["status"] = "failed"
                d["error"] = ("interrupted by a host restart; send the "
                              "request again")
                self.store(d)
                n += 1
        if n:
            log.info("chat jobs: %d unfinished job(s) failed after restart", n)
        return n

    def prune(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        removed = 0
        try:
            names = os.listdir(str(self.root))
        except OSError:
            return 0
        for name in names:
            if not name.startswith(ID_PREFIX):
                continue
            d = self.load(name)
            path = self.root / name
            if d is None:
                # No readable job.json: an interrupted submit. Leave it a day.
                try:
                    if now - path.stat().st_mtime > 86400:
                        shutil.rmtree(str(path), ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
                continue
            if d["status"] in ACTIVE and name not in self.live and \
                    now - float(d.get("created", now)) > self.max_total_wait_s + 600:
                d["status"] = "failed"
                d["error"] = "timed out"
                self.store(d)
                continue
            if vault.expired(d, now, retention_s=self.retention_s,
                             grace_s=float("inf")):
                shutil.rmtree(str(path), ignore_errors=True)
                removed += 1
                log.info("pruned chat job %s (finished, expired)", name)
        return removed

    def start_pruner(self) -> None:
        def loop() -> None:
            while True:
                try:
                    self.prune()
                except Exception:  # noqa: BLE001
                    log.exception("chat job prune failed")
                time.sleep(PRUNE_EVERY_S)
        threading.Thread(target=loop, name="chatjobs-prune", daemon=True).start()


def urllib_parse(url: str):
    """-> (host, port) for http://host:port."""
    rest = url.split("://", 1)[-1].split("/", 1)[0]
    host, _, port = rest.partition(":")
    return host, int(port or 80)


# ---------------------------------------------------------------------------
# Self-test (called from `mtplx-router.py selftest`; offline)
# ---------------------------------------------------------------------------


def selftest() -> None:
    import tempfile
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    if not vault.AVAILABLE:
        print("chat jobs selftest skipped: 'cryptography' is not installed for "
              "this Python (background chat stays off until it is)")
        return

    KEY_A, KEY_B = "mtr_selftest_key_A_000000000000000000", "mtr_selftest_key_B_000000000000000000"
    SECRET = "the-secret-prompt-9f3a"
    script = {"mode": "ok", "calls": 0}

    def chunk(delta, finish=None, extra=None):
        o = {"id": "chatcmpl-x1", "object": "chat.completion.chunk",
             "created": 1, "model": "m", "choices": [{"index": 0, "delta": delta,
                                                      "finish_reason": finish}]}
        o.update(extra or {})
        return b"data: " + json.dumps(o).encode() + b"\n\n"

    class Stub(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # noqa: D401
            pass

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n))
            script["calls"] += 1
            script["last_body"] = body
            script["last_auth"] = self.headers.get("Authorization")
            script["last_purpose"] = self.headers.get("x-mtplx-purpose")
            if self.headers.get("Authorization") not in ("Bearer " + KEY_A, "Bearer " + KEY_B):
                raw = json.dumps({"error": {"message": "bad key", "type": "unauthorized"}}).encode()
                self.send_response(401)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            w = self.wfile
            mode = script["mode"]
            try:
                if mode == "retry" and script["calls"] == 1:
                    w.write(b'data: {"error": {"message": "busy", "type": "queue_timeout"}}\n\n')
                    return
                w.write(b": queued\n\n")
                w.write(chunk({"content": "[mtplx] Queued"}, extra={"id": QUEUE_MARKER_ID + "7"}))
                if mode == "slow":
                    for _ in range(100):
                        w.write(chunk({"content": "z"}))
                        w.flush()
                        time.sleep(0.1)
                    return
                w.write(chunk({"role": "assistant", "reasoning_content": "think "}))
                w.write(chunk({"content": "Hel"}))
                w.write(chunk({"content": "lo"}))
                w.write(chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                               "function": {"name": "get", "arguments": '{"a"'}}]}))
                w.write(chunk({"tool_calls": [{"index": 0, "function": {"arguments": ":1}"}}]}))
                if mode == "cut":
                    return
                w.write(chunk({}, "tool_calls", {"usage": {"prompt_tokens": 5,
                                                           "completion_tokens": 3,
                                                           "total_tokens": 8}}))
                w.write(b"data: [DONE]\n\n")
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    tmp = Path(tempfile.mkdtemp(prefix="mtplx-chatjobs-"))
    try:
        jobs = ChatJobs(tmp / "jobs", base, retention_h=48, retry_sleep_s=0.05)
        body = {"model": "m", "messages": [{"role": "user", "content": SECRET}]}

        def wait(job_id, owner, key=None):
            for _ in range(200):
                v = jobs.status(job_id, owner, False)
                if v["status"] in TERMINAL:
                    return v
                time.sleep(0.05)
            raise AssertionError("job did not finish")

        # 1. happy path: queued marker dropped, deltas assembled, key stays out of disk
        v = jobs.submit(KEY_A, "alice", body, "m", {"x-session-id": "s1", "cookie": "no"})
        assert v["status"] == "queued" and v["id"].startswith(ID_PREFIX)
        v = wait(v["id"], "alice")
        jid = v["id"]
        assert v["status"] == "done", v
        assert v["usage"]["total_tokens"] == 8 and "expires" in v
        assert script["last_auth"] == "Bearer " + KEY_A
        assert script["last_purpose"] == "background_chat"
        assert script["last_body"]["stream"] is True
        res = jobs.result(jid, KEY_A, "alice")
        msg = res["choices"][0]["message"]
        assert msg["content"] == "Hello" and msg["reasoning_content"] == "think "
        assert msg["tool_calls"][0]["function"] == {"name": "get", "arguments": '{"a":1}'}
        assert res["choices"][0]["finish_reason"] == "tool_calls"
        assert "Queued" not in json.dumps(res)

        # 2. at rest: nothing readable, no key, no plaintext files
        d = tmp / "jobs" / jid
        names = sorted(p.name for p in d.iterdir())
        assert names == ["job.json", "request.json.sealed", "result.json.sealed"], names
        blob = b"".join(p.read_bytes() for p in d.iterdir())
        for needle in (SECRET.encode(), b"Hello", KEY_A.encode(), b"think"):
            assert needle not in blob, needle
        meta = json.loads((d / "job.json").read_text())
        assert meta["owner"] == "alice" and "sealed" not in meta and "request" not in meta
        assert oct(os.stat(str(d / "job.json")).st_mode & 0o777) == "0o600"
        assert oct(os.stat(str(d)).st_mode & 0o777) == "0o700"

        # 3. access control
        for who, key, adm in (("bob", KEY_B, False),):
            try:
                jobs.result(jid, key, who, adm)
                raise AssertionError("other user read a result")
            except JobError as e:
                assert e.status == 404
        try:
            jobs.result(jid, KEY_B, "admin", True)
            raise AssertionError("admin opened a user's result")
        except JobError as e:
            assert e.status == 403
        try:
            jobs.result(jid, KEY_B, "alice")      # right name, wrong key
            raise AssertionError("wrong key opened a result")
        except JobError as e:
            assert e.status == 403
        assert jobs.status(jid, "admin", True)["owner"] == "alice"
        assert [j["id"] for j in jobs.list_jobs("alice")] == [jid]
        assert jobs.list_jobs("bob") == []
        try:
            jobs.status("chatjob_../../etc", "alice", False)
            raise AssertionError("path traversal accepted")
        except JobError as e:
            assert e.status == 404

        # 4. retention
        fin = json.loads((d / "job.json").read_text())["finished"]
        assert jobs.prune(fin + 47 * 3600) == 0 and d.exists()
        assert jobs.result(jid, KEY_A, "alice")      # a download does not shorten it
        assert jobs.prune(fin + 49 * 3600) == 1 and not d.exists()
        jobs.retention_s = 96 * 3600                 # "or potentially longer"
        v = jobs.submit(KEY_A, "alice", body, "m", {})
        v = wait(v["id"], "alice")
        fin = json.loads((tmp / "jobs" / v["id"] / "job.json").read_text())["finished"]
        assert jobs.prune(fin + 60 * 3600) == 0 and jobs.prune(fin + 97 * 3600) == 1
        jobs.retention_s = 48 * 3600

        # 5. retry on a busy queue, then success
        script.update(mode="retry", calls=0)
        v = wait(jobs.submit(KEY_A, "alice", body, "m", {})["id"], "alice")
        assert v["status"] == "done" and script["calls"] == 2, (v, script["calls"])

        # 6. a cut stream is a failure, never a half reply passed off as done
        script.update(mode="cut", calls=0)
        v = wait(jobs.submit(KEY_A, "alice", body, "m", {})["id"], "alice")
        assert v["status"] == "failed" and "cut off" in v["error"], v
        try:
            jobs.result(v["id"], KEY_A, "alice")
            raise AssertionError("result of a failed job")
        except JobError as e:
            assert e.status == 409

        # 7. rejected key fails at once (no retry loop)
        script.update(mode="ok", calls=0)
        v = wait(jobs.submit("mtr_wrong", "carol", body, "m", {})["id"], "carol")
        assert v["status"] == "failed" and script["calls"] == 1 and "bad key" in v["error"]

        # 8. cancel a running job
        script.update(mode="slow", calls=0)
        sub = jobs.submit(KEY_A, "alice", body, "m", {})
        for _ in range(100):
            if jobs.status(sub["id"], "alice", False)["status"] == "running":
                break
            time.sleep(0.05)
        assert jobs.status(sub["id"], "alice", False)["status"] == "running"
        assert jobs.delete(sub["id"], "alice", False)["status"] == "cancelled"
        _st = jobs.status(sub["id"], "alice", False)
        assert _st["status"] == "cancelled", _st
        assert jobs.delete(sub["id"], "alice", False)["deleted"] is True
        try:
            jobs.status(sub["id"], "alice", False)
            raise AssertionError("deleted job still visible")
        except JobError as e:
            assert e.status == 404

        # 9. restart: an unfinished job is failed and sealed, not resumed
        script.update(mode="ok", calls=0)
        ghost = ID_PREFIX + "ghost000000000"
        gdir = tmp / "jobs" / ghost
        os.mkdir(str(gdir), 0o700)
        _write_private(gdir / REQUEST_FILE, json.dumps({"body": body}).encode())
        _write_private(gdir / "job.json", json.dumps({
            "id": ghost, "owner": "alice", "pub": vault.pub_for(KEY_A),
            "status": "running", "model": "m", "created": time.time()}).encode())
        assert jobs.adopt() == 1
        assert jobs.status(ghost, "alice", False)["status"] == "failed"
        assert not (gdir / REQUEST_FILE).exists() and (gdir / (REQUEST_FILE + ".sealed")).exists()

        # 10. limits and refusal without a key
        try:
            jobs.submit("", "dave", body, "m", {})
            raise AssertionError("keyless submit accepted")
        except JobError as e:
            assert e.status == 400
        try:
            jobs.submit(KEY_A, "alice", {"model": "m"}, "m", {})
            raise AssertionError("empty messages accepted")
        except JobError as e:
            assert e.status == 400
    finally:
        srv.shutdown()
        shutil.rmtree(str(tmp), ignore_errors=True)
    print("chat jobs selftest ok")
