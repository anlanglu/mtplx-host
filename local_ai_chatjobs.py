"""Background chat jobs: a chat completion that survives the client going away.

A normal chat request is a streaming HTTP call; if the client disconnects (a
phone app switched to the background, a laptop lid closed) the reply is lost.
A *chat job* is the same request submitted once and finished by the host.

API (all under the router, same bearer keys as chat)
    POST   /v1/chat/jobs               body = an ordinary chat-completions request
    GET    /v1/chat/jobs               your jobs (metadata only)
    GET    /v1/chat/jobs/<id>          status; ?wait=<seconds> long-polls
    GET    /v1/chat/jobs/<id>/events   live text as SSE, resumable (?from=<n>)
    GET    /v1/chat/jobs/<id>/result   the finished chat.completion
    DELETE /v1/chat/jobs/<id>          cancel, or delete now
    POST   <provider>/v1/chat/completions  with header ``x-local-ai-resume: <key>``
           and stream=true: the same request run as a *resumable* job. The
           reply streams as usual; if the client drops and retries with the
           same key it reattaches to the running job instead of starting over.
           ``x-local-ai-resume: auto`` derives the key from the client's session
           id header and the request body, so a retry with an identical body
           reattaches and a different step of the same turn does not.
    POST   /v1/chat/jobs/cancel      {"session": "<id>"}  explicit "stop"
    POST   /v1/chat/jobs/background  {"session": "<id>"}  explicit "keep going
           without me": that session's resumable jobs finish even with no reader

Intent is never inferred from a closed connection (Esc and a lost network look
the same on the wire): cancel and background are explicit calls. A resumable job
whose reader has been gone for ``reconnect_s`` (120 s, to survive a lid close or
a network blip) and that was not marked background is cancelled as abandoned,
which frees its memory. Jobs submitted with POST /v1/chat/jobs are background
jobs from the start and are never reaped this way.

How it works
  A worker replays the request against the router's own loopback endpoint with
  the owner's key, so queueing, model classes, memory admission, usage
  accounting and session handling are exactly those of a normal chat. It reads
  the stream to the end, keeps the text in memory for readers, and stores one
  assembled chat.completion.

Background queue (so a job nobody is watching never costs a real chat time)
  * A job is *foreground* while someone is attached to it (an open events
    stream) or once it has been promoted; otherwise it is *background*.
  * A background job does not enter the router's queue while real chats are
    waiting. It waits on its own list and starts when the main queue is empty.
  * If a real chat has been waiting ``grace_s`` (60 s) behind a running or
    queued background job, that job is cancelled and goes back to the
    background list; it starts over later (the prefix cache usually makes the
    re-read cheap, but the reply itself restarts).
  * After ``promote_s`` (15 min) of waiting, or after ``preempt_cap`` (2)
    preemptions, a job is promoted: it joins the regular queue and is never
    preempted again. So a background job always finishes.
  * With nothing waiting a job simply runs to completion.

Privacy (same scheme as images/video/3D, see SECURITY.md and local_ai_vault.py)
  * While queued or running the request is a plain file in a private folder
    (the model has to read it); the reply text lives in this process's memory
    only; the owner's key is held in memory only and never written to disk, so
    a router restart cannot resume a job: it is marked failed and the client
    submits it again.
  * The moment the job finishes, the request (messages and attached images)
    and the reply are sealed to the owner's public key (X25519 + AES-256-GCM)
    and the plain copies are deleted. Only metadata stays readable: job id,
    status, the key's NAME, model, times, token counts, the resume key.
  * Background jobs are deleted ``retention_h`` hours (default 48) after they
    finish. Resumable jobs are deleted 15 minutes after the client has read
    the reply, or 2 hours after it finished if nobody ever did.
  * If the encryption library is missing the service refuses new jobs rather
    than keep plaintext (resumable requests then fall back to a normal chat).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Optional

import local_ai_vault as vault

log = logging.getLogger("local-ai.chatjobs")

ID_PREFIX = "chatjob_"
REQUEST_FILE = "request.json"
RESULT_FILE = "result.json"
ACTIVE = ("queued", "running")
TERMINAL = vault.TERMINAL            # done, failed, cancelled

DEFAULT_RETENTION_H = 48.0
DEFAULT_MAX_TOTAL_WAIT_S = 24 * 3600.0  # last-resort cap on queue retries
DEFAULT_GRACE_S = 60.0                  # a real chat waits this long, then jobs yield
DEFAULT_PROMOTE_S = 15 * 60.0           # waiting this long = join the regular queue
DEFAULT_PREEMPT_CAP = 2
DEFAULT_RECONNECT_S = 120.0             # a resumable job with no reader this long is abandoned
POLICY_TICK_S = 2.0
GATE_POLL_S = 2.0
RESUMABLE_KEEP_AFTER_READ_S = 15 * 60.0
RESUMABLE_KEEP_UNREAD_S = 2 * 3600.0
MAX_ACTIVE_PER_KEY = 16
MAX_ACTIVE_TOTAL = 64
MAX_STORED_PER_KEY = 200
MAX_WAIT_PARAM_S = 30.0
MAX_BUFFER_BYTES = 32 * 1024 * 1024
KEEPALIVE_S = 15.0
PRUNE_EVERY_S = 300.0
QUEUE_MARKER_ID = "chatcmpl-mtplx-queued-"   # the router's "you are queued" chunk (a wire id: older
                                             # home bases skip it by this name, so it kept it at the rename)
# Errors the router emits when the queue is busy; retrying is safe because
# nothing was generated.
RETRY_TYPES = ("queue_timeout", "queue_full", "session_busy_timeout")
# Headers a client may send that change how the router treats the request
# (the names the router's session_key() reads).
FORWARD_HEADERS = ("x-local-ai-session-id", "x-session-affinity", "x-session-id",
                   "x-claude-code-session-id", "x-claude-code-agent-id",
                   "x-openwebui-chat-id", "x-openwebui-user-id",
                   "x-local-ai-request-kind")
_RESUME_RE = re.compile(r"[^A-Za-z0-9_.:-]")
# Where the client's conversation id may be (the order the router's own
# session_key() reads them), used for cancel/background by session.
SESSION_HEADERS = ("x-local-ai-session-id", "x-session-affinity", "x-session-id",
                   "x-claude-code-session-id", "x-openwebui-chat-id")


class JobError(Exception):
    """Carries an HTTP status for the router handler."""

    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


def clean_resume_key(raw: str) -> str:
    return _RESUME_RE.sub("", raw or "")[:128]


def session_of(headers: dict) -> str:
    """The client's conversation id from request headers ('' if none)."""
    low = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    for name in SESSION_HEADERS:
        if low.get(name):
            return clean_resume_key(low[name])
    return ""


def derive_resume_key(session: str, body: dict) -> str:
    """Idempotency key for ``x-local-ai-resume: auto``: the same session and an
    identical request body give the same key (so a retry reattaches), a
    different body (the next step of the agent loop) gives a different one.
    '' when the client sent no session id (then there is nothing to key on)."""
    if not session:
        return ""
    canon = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return "auto-" + hashlib.sha256((session + "\0" + canon).encode()).hexdigest()[:40]


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tmp.replace(path)
    except BaseException:
        try:                         # never leave a half-written plain copy (audit J3)
            tmp.unlink()
        except OSError:
            pass
        raise


def _sse(payload: bytes, index=None) -> bytes:
    head = b"id: %s\n" % str(index).encode() if index is not None else b""
    return head + b"data: " + payload + b"\n\n"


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


def synthesize_stream(completion: dict) -> list:
    """A finished chat.completion as stream chunks (for a reader that arrives
    after the job is done). Returns raw JSON payloads, not SSE frames."""
    choice = (completion.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    base = {"id": completion.get("id", "chatcmpl-job"),
            "object": "chat.completion.chunk",
            "created": completion.get("created", int(time.time())),
            "model": completion.get("model", "")}
    delta: dict = {"role": "assistant"}
    if msg.get("content"):
        delta["content"] = msg["content"]
    if msg.get("reasoning_content"):
        delta["reasoning_content"] = msg["reasoning_content"]
    if msg.get("tool_calls"):
        delta["tool_calls"] = [dict(tc, index=i)
                               for i, tc in enumerate(msg["tool_calls"])]
    first = dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}])
    last = dict(base, choices=[{"index": 0, "delta": {},
                                "finish_reason": choice.get("finish_reason") or "stop"}])
    if completion.get("usage"):
        last["usage"] = completion["usage"]
    return [json.dumps(first).encode(), json.dumps(last).encode()]


# ---------------------------------------------------------------------------
# The job manager
# ---------------------------------------------------------------------------


class ChatJobs:
    def __init__(self, root: Path, router_url: str,
                 retention_h: float = DEFAULT_RETENTION_H,
                 max_total_wait_s: float = DEFAULT_MAX_TOTAL_WAIT_S,
                 retry_sleep_s: float = 10.0, router=None,
                 grace_s: float = DEFAULT_GRACE_S,
                 promote_s: float = DEFAULT_PROMOTE_S,
                 preempt_cap: int = DEFAULT_PREEMPT_CAP,
                 gate_poll_s: float = GATE_POLL_S,
                 reconnect_s: float = DEFAULT_RECONNECT_S) -> None:
        self.root = Path(root)
        self.router_url = router_url.rstrip("/")
        self.retention_s = float(retention_h) * 3600.0
        self.max_total_wait_s = float(max_total_wait_s)
        self.retry_sleep_s = float(retry_sleep_s)
        self.router = router            # read-only peek at the queue; may be None
        self.grace_s = float(grace_s)
        self.promote_s = float(promote_s)
        self.preempt_cap = int(preempt_cap)
        self.gate_poll_s = float(gate_poll_s)
        self.reconnect_s = float(reconnect_s)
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

    def _write_meta(self, data: dict) -> None:
        _write_private(self._dir(data["id"]) / "job.json", json.dumps(data).encode())

    def store(self, data: dict) -> None:
        """Write job.json; on a terminal status seal everything else."""
        job_dir = self._dir(data["id"])
        if data.get("status") in TERMINAL:
            data.setdefault("finished", time.time())
            pub = data.get("pub")
            if vault.AVAILABLE and pub:
                vault.seal_dir(job_dir, pub)
                if vault.drop_plaintext(job_dir) and data["status"] == "done":
                    data["status"] = "failed"                 # audit J3: never done but unsealed
                    data["error"] = "the reply could not be stored sealed"
                data.setdefault("sealed_at", time.time())    # read_artifact: no plain leftovers
        self._write_meta(data)

    def public_view(self, data: dict, live: Optional[dict] = None) -> dict:
        view = {
            "id": data["id"], "object": "chat.job", "status": data["status"],
            "model": data.get("model"), "created": int(data.get("created", 0)),
            "mode": data.get("mode", "background"),
        }
        for k in ("finished", "downloaded"):
            if data.get(k) is not None:
                view[k] = int(data[k])
        if data.get("finished") is not None:
            if data.get("consumed") is not None:
                view["expires"] = int(data["consumed"] + RESUMABLE_KEEP_AFTER_READ_S)
            else:
                view["expires"] = int(data["finished"] + data.get("retention_s", 0))
        if data.get("error"):
            view["error"] = data["error"]
        if data.get("usage"):
            view["usage"] = data["usage"]
        # The owner's own labels, so another of their devices can find a reply that is
        # still being written and follow it (the chat page's home base sync).
        for k in ("resume", "session"):
            if data.get(k):
                view[k] = data[k]
        if live is not None and data["status"] in ACTIVE:
            view["output_chars"] = live.get("chars", 0)
            view["phase"] = live.get("phase", "queued")
            if live.get("attempts", 1) > 1:
                view["attempts"] = live["attempts"]
            if live.get("preempts"):
                view["preempted"] = live["preempts"]
            if live.get("mode") == "resumable":
                view["keep"] = bool(live.get("keep"))
        return view

    # -- submit -------------------------------------------------------------

    def submit(self, raw_key: str, owner: str, body: dict, model_id: str,
               headers: dict, mode: str = "background",
               resume_key: str = "", model_key: str = "") -> dict:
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
            data = {
                "id": job_id, "owner": owner, "pub": vault.pub_for(raw_key),
                "status": "queued", "model": model_id, "created": time.time(),
                "mode": mode,
                "retention_s": (RESUMABLE_KEEP_UNREAD_S if mode == "resumable"
                                else self.retention_s),
            }
            if resume_key:
                data["resume"] = resume_key
            session = session_of(headers)
            if session:
                data["session"] = session
            self._write_meta(data)                 # first: see prune for a folder without one
            _write_private(job_dir / REQUEST_FILE,
                           json.dumps({"body": req, "headers": fwd}).encode())
            live = {"chars": 0, "attempts": 0, "cancel": threading.Event(),
                    "conn": None, "sock": None, "done": threading.Event(),
                    "mode": mode, "model_key": model_key, "owner": owner,
                    "session": session, "keep": False, "detached_at": None,
                    "cancel_reason": "",
                    # a resumable job starts with its creating reader attached
                    "attached": 1 if mode == "resumable" else 0,
                    "promoted": False, "waited": 0.0, "preempts": 0,
                    "preempt": False, "phase": "waiting", "started": 0.0,
                    "buf": [], "buf_bytes": 0, "epoch": 0, "finished": False, "overflow": False,
                    "cond": threading.Condition()}
            self.live[job_id] = live
        t = threading.Thread(target=self._run, args=(job_id, raw_key),
                             name=job_id, daemon=True)
        t.start()
        log.info("chat job %s queued for %s (%s, %s)", job_id, owner, model_id, mode)
        return self.public_view(data, live)

    def find_resumable(self, owner: str, resume_key: str) -> Optional[dict]:
        """Newest job of this owner made with this resume key that a retry
        should reattach to: unfinished, or finished successfully but not yet
        fully read. A reply the client has already received is never replayed,
        so asking again (regenerate) generates a fresh one."""
        best = None
        for d in self._all():
            if d.get("owner") == owner and d.get("resume") == resume_key \
                    and not d.get("consumed") \
                    and d.get("status") in ACTIVE + ("done",):
                if best is None or d.get("created", 0) > best.get("created", 0):
                    best = d
        return best

    # -- scheduling policy --------------------------------------------------

    @staticmethod
    def _foreground(live: dict) -> bool:
        return bool(live["promoted"] or live["attached"] > 0)

    def is_background(self, job_id: Optional[str], jobclass: str = "") -> bool:
        """For the router: is the request tagged with this job id background work (a job
        nobody is watching and that was not promoted)? Media leases wait behind chats but
        not behind these: they are background work too. Takes no lock (the router calls it
        while holding its own)."""
        if not job_id:
            return False
        live = self.live.get(job_id)
        if live is not None:
            return not self._foreground(live)
        return jobclass == "background"

    def _is_fg_pending(self, p) -> bool:
        """Is this queued router request a real chat (or a watched job)?"""
        return not self.is_background(p.meta.get("job"), p.meta.get("jobclass") or "")

    def _fg_waiting(self, own_job: str) -> bool:
        r = self.router
        if r is None:
            return False
        with r.lock:
            pend = list(r.pending)
        return any(self._is_fg_pending(p) for p in pend
                   if p.meta.get("job") != own_job)

    def _preemptible(self, jid: Optional[str]) -> bool:
        live = self.live.get(jid) if jid else None
        return bool(live and not self._foreground(live)
                    and live["preempts"] < self.preempt_cap)

    def policy_tick(self, now: Optional[float] = None) -> list:
        """One look at the queue. Returns the job ids it preempted.

        A real chat that has waited ``grace_s`` and is stuck behind background
        work makes that work yield: queued background requests ahead of it are
        taken out of the queue, and running ones that hold the slot or memory
        it needs are cancelled. Background jobs restart later.
        """
        r = self.router
        if r is None:
            return []
        now = time.time() if now is None else now
        with r.lock:
            pend = list(r.pending)
            inflight = [dict(v) for v in r.inflight.values()]
        waiter = next((p for p in pend if self._is_fg_pending(p)
                       and now - p.created >= self.grace_s), None)
        if waiter is None:
            return []
        victims = []
        for p in pend:                                # queued background ahead of it
            if p is waiter:
                break
            jid = p.meta.get("job")
            if self._preemptible(jid):
                victims.append(jid)
        if not victims:
            info = r.head_blockers()
            if not info or info.get("seq") != waiter.seq:
                return []
            running = [v for v in inflight if v.get("job")]
            if info["kind"] == "slots":
                cands = [v["job"] for v in running
                         if v["model"] == info["key"] and self._preemptible(v["job"])]
                cands.sort(key=lambda j: self.live[j]["started"], reverse=True)
                victims = cands[:1]                   # one slot is enough
            elif info["kind"] == "memory":
                for model in info.get("models", []):
                    on_model = [v for v in inflight if v["model"] == model]
                    if on_model and all(self._preemptible(v.get("job"))
                                        for v in on_model):
                        victims += [v["job"] for v in on_model]
        for jid in dict.fromkeys(victims):
            self._preempt(jid)
        return list(dict.fromkeys(victims))

    def _preempt(self, jid: str) -> None:
        live = self.live.get(jid)
        if live is None or live.get("conn") is None:
            # nothing in flight (waiting at the gate, or the router still lists a request this
            # job already gave up): flagging it would throw away its next reply (audit J1)
            return
        log.info("chat job %s yields to a waiting chat (preemption %d)",
                 jid, live["preempts"] + 1)
        live["preempt"] = True
        sock = live.get("sock")
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)        # the router drops the request
            except OSError:
                pass

    def _gate(self, job_id: str, live: dict) -> bool:
        """Wait until this job may enter the router's queue. False = cancelled.

        Foreground jobs go straight in. A background job waits while real
        chats are queued, and is promoted after ``promote_s`` of waiting.
        """
        t0 = time.time()
        live["phase"] = "waiting"
        try:
            while True:
                if live["cancel"].is_set():
                    return False
                if self._foreground(live):
                    return True
                waited = live["waited"] + (time.time() - t0)
                if waited >= self.promote_s:
                    live["promoted"] = True
                    log.info("chat job %s waited %.0f s: promoted to the regular "
                             "queue", job_id, waited)
                    return True
                if not self._fg_waiting(job_id):
                    return True
                live["cancel"].wait(self.gate_poll_s)
        finally:
            live["waited"] += time.time() - t0
            live["phase"] = "queued"

    # -- worker -------------------------------------------------------------

    def _finish(self, job_id: str, status: str, error: str = "",
                completion: Optional[dict] = None) -> None:
        """Always ends the job in memory, even when storing fails (a full disk): it used to
        leave it "running" forever, counting toward the limits (audit J2). A job whose files
        could not be written stays "running" on disk until prune fails it."""
        try:
            with self.lock:
                data = self.load(job_id)
                if data is None or data["status"] in TERMINAL:   # e.g. cancelled while running
                    return
                job_dir = self._dir(job_id)
                if completion is not None:
                    try:
                        _write_private(job_dir / RESULT_FILE, json.dumps(completion).encode())
                    except OSError as exc:
                        status, error, completion = "failed", f"could not store the reply: {exc}", None
                if completion is not None and completion.get("usage"):
                    data["usage"] = {k: completion["usage"].get(k) for k in
                                     ("prompt_tokens", "completion_tokens",
                                      "total_tokens")
                                     if isinstance(completion["usage"].get(k), int)}
                data["status"] = status
                if error:
                    data["error"] = error[:300]
                try:
                    self.store(data)
                except Exception:  # noqa: BLE001
                    log.exception("chat job %s: could not record that it %s", job_id, status)
        finally:
            with self.lock:
                live = self.live.pop(job_id, None)
        if live is not None:
            with live["cond"]:
                live["finished"] = True
                live["cond"].notify_all()
            live["done"].set()
        log.info("chat job %s %s%s", job_id, status, f" ({error})" if error else "")

    def _run(self, job_id: str, raw_key: str) -> None:
        live = self.live.get(job_id)
        try:
            payload = json.loads((self._dir(job_id) / REQUEST_FILE).read_text())
            deadline = time.time() + self.max_total_wait_s
            while True:
                if live["cancel"].is_set() or not self._gate(job_id, live):
                    self._finish(job_id, "cancelled", live["cancel_reason"] or "cancelled")
                    return
                live["attempts"] += 1
                outcome, detail, completion = self._attempt(
                    job_id, raw_key, payload, live)
                if live["cancel"].is_set():
                    self._finish(job_id, "cancelled", live["cancel_reason"] or "cancelled")
                    return
                if outcome == "done":
                    self._finish(job_id, "done", completion=completion)
                    return
                if outcome == "preempt":
                    if live["phase"] == "running":      # only lost work counts
                        live["preempts"] += 1
                    live["preempt"] = False
                    if live["preempts"] >= self.preempt_cap:
                        live["promoted"] = True      # next time it keeps its place
                    self._reset_buffer(live)
                    continue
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

    @staticmethod
    def _reset_buffer(live: dict) -> None:
        with live["cond"]:
            live["buf"] = []
            live["buf_bytes"] = 0
            live["overflow"] = False
            live["epoch"] += 1
            live["chars"] = 0
            live["cond"].notify_all()

    def _attempt(self, job_id: str, raw_key: str, payload: dict, live: dict):
        """One loopback request. -> (outcome, detail, completion)."""
        parsed = urllib_parse(self.router_url)
        conn = http.client.HTTPConnection(parsed[0], parsed[1], timeout=7200)
        live["preempt"] = False                # a flag from an earlier attempt is not for this one
        live["conn"] = conn
        asm = Assembler()
        live["started"] = 0.0
        fg = self._foreground(live)
        try:
            headers = {"Authorization": "Bearer " + raw_key,
                       "Content-Type": "application/json",
                       "Accept": "text/event-stream",
                       "x-local-ai-purpose": ("resumable_chat" if live["mode"] == "resumable"
                                           else "background_chat"),
                       "x-local-ai-job": job_id,
                       "x-local-ai-class": "attached" if fg else "background"}
            headers.update(payload.get("headers") or {})
            conn.request("POST", "/v1/chat/completions",
                         body=json.dumps(payload["body"]).encode(), headers=headers)
            # getresponse() drops conn.sock for close-delimited replies, so
            # keep our own handle: cancel/preempt shut it down to unblock us.
            live["sock"] = conn.sock
            if live["cancel"].is_set() or live["preempt"]:
                # it came while the request was being sent, before there was a socket (audit J8)
                try:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass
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
                if live["cancel"].is_set():
                    break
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
                if asm.saw_delta and live["phase"] != "running":
                    live["phase"] = "running"
                    live["started"] = time.time()
                    self._mark_running(job_id)
                with live["cond"]:
                    if live["buf_bytes"] < MAX_BUFFER_BYTES:
                        live["buf"].append(data)
                        live["buf_bytes"] += len(data)
                    else:
                        live["overflow"] = True       # live readers are told (audit J6)
                    live["cond"].notify_all()
            if live["cancel"].is_set():
                return "fail", "cancelled", None
            if (saw_done or asm.finish is not None) and not error and asm.saw_delta:
                return "done", "", asm.completion()    # finished: a late preempt does not undo it
            if live["preempt"]:
                return "preempt", "", None
            if error:
                kind = error.get("type", "")
                msg = error.get("message") or kind or "upstream error"
                if not asm.saw_delta and kind in RETRY_TYPES:
                    return "retry", msg, None
                return "fail", msg, None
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
            if live["preempt"]:
                return "preempt", "", None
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
                self._write_meta(data)

    # -- readers (events) ---------------------------------------------------

    def iter_events(self, job_id: str, raw_key: str, owner: str,
                    start: int = 0, with_ids: bool = False,
                    counted: bool = False, last_epoch: Optional[int] = None):
        """Yield the job's reply as SSE frames: live if it is still running
        (replayed from chunk ``start``), reconstructed from the sealed result
        if it has finished. Only the owner may read content. While a reader is
        attached the job counts as foreground. ``counted`` = the caller already
        registered as a reader at submit time (resumable mode)."""
        live = self.live.get(job_id)            # first: a job finishing now has stored its result
        data = self.load(job_id)                # before it left self.live (audit J7)
        if data is None or data.get("owner") != owner:
            raise JobError(404, "unknown job (it may have expired)", "not_found")
        if live is not None and vault.AVAILABLE and data.get("pub") \
                and vault.pub_for(raw_key) != data["pub"]:
            # a key with the same name is not the same key (a removed name handed out again:
            # audit J5); the stream is the job's content
            raise JobError(404, "unknown job (it may have expired)", "not_found")
        if live is None:
            for frame in self._finished_frames(job_id, data, raw_key, with_ids):
                yield frame
            return
        with live["cond"]:                      # the reaper reads these under the same lock (J9)
            if not counted:
                live["attached"] += 1
            live["detached_at"] = None
        idx = max(0, int(start))
        epoch = live["epoch"]
        if last_epoch is not None and last_epoch != epoch:
            # the reader's last event was from an attempt before a preemption: this attempt's
            # reply starts again from its first chunk (ids name the attempt: "E-I" after the first)
            idx = 0
        try:
            while True:
                frames, state = [], ""
                with live["cond"]:
                    if live["epoch"] != epoch:
                        state = "restarted"
                    elif idx < len(live["buf"]):
                        frames = live["buf"][idx:idx + 64]
                    elif live.get("overflow"):
                        state = "overflow"
                    elif live["finished"]:
                        state = "finished"
                    else:
                        live["cond"].wait(KEEPALIVE_S)
                        if idx >= len(live["buf"]) and not live["finished"] \
                                and live["epoch"] == epoch:
                            state = "idle"          # nothing new: send a keepalive
                        else:
                            state = "again"         # woke up for a reason: re-read
                if state == "again":
                    continue
                if frames:
                    for raw in frames:
                        yield _sse(raw, (idx if epoch == 0 else f"{epoch}-{idx}") if with_ids else None)
                        idx += 1
                    continue
                if state == "idle":
                    yield b": keepalive\n\n"
                    continue
                if state == "restarted":
                    yield _sse(json.dumps({"error": {
                        "message": "the job was restarted; reconnect to read "
                                   "it again", "type": "job_restarted"}}).encode())
                    return
                if state == "overflow":
                    # past what is kept for live readers: the whole reply is in the result
                    yield _sse(json.dumps({"error": {
                        "message": "the reply is too long to stream; read it from "
                                   f"/v1/chat/jobs/{job_id}/result when it finishes",
                        "type": "job_reply_too_long"}}).encode())
                    return
                break
        finally:
            with live["cond"]:
                live["attached"] = max(0, live["attached"] - 1)
                if live["attached"] == 0:
                    live["detached_at"] = time.time()
        final = self.load(job_id) or data
        if final.get("status") == "done":
            yield b"data: [DONE]\n\n"
        else:
            yield _sse(json.dumps({"error": {
                "message": final.get("error") or f"job {final.get('status')}",
                "type": "job_" + str(final.get("status"))}}).encode())

    def _finished_frames(self, job_id: str, data: dict, raw_key: str,
                         with_ids: bool):
        if data["status"] in ACTIVE:
            # In the files but not in memory: left over from a restart that
            # adopt() has not failed yet. Treat as failed.
            raise JobError(409, "the job is no longer running", "job_failed")
        if data["status"] != "done":
            yield _sse(json.dumps({"error": {
                "message": data.get("error") or f"job {data['status']}",
                "type": "job_" + data["status"]}}).encode())
            return
        completion = self.result(job_id, raw_key, data["owner"])
        for i, raw in enumerate(synthesize_stream(completion)):
            yield _sse(raw, i if with_ids else None)
        yield b"data: [DONE]\n\n"

    def reader_check(self, job_id: str, owner: str) -> None:
        """Raise 404 unless ``owner`` owns the job (content is owner-only)."""
        data = self.load(job_id)
        if data is None or data.get("owner") != owner:
            raise JobError(404, "unknown job (it may have expired)", "not_found")

    def release_reader(self, job_id: str) -> None:
        """A reader that was counted at submit time never started reading."""
        live = self.live.get(job_id)
        if live is not None:
            with live["cond"]:
                live["attached"] = max(0, live["attached"] - 1)
                if live["attached"] == 0:
                    live["detached_at"] = time.time()

    def mark_consumed(self, job_id: str) -> None:
        """A resumable job's reader received the whole reply: start the short
        deletion clock (the sealed copy lingers briefly in case the last bytes
        were lost on the way)."""
        with self.lock:
            data = self.load(job_id)
            if data and data.get("mode") == "resumable" and not data.get("consumed") \
                    and data.get("status") == "done":
                data["consumed"] = time.time()
                self._write_meta(data)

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
                self._write_meta(fresh)
        out = json.loads(blob)
        self.mark_consumed(job_id)      # a resumable job read this way is read too (plausible list)
        return out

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

    # -- explicit intent: cancel / background, and abandonment --------------

    def _stop(self, live: dict, reason: str) -> None:
        live["cancel_reason"] = reason
        live["cancel"].set()
        sock = live.get("sock")
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)        # unblock the worker
            except OSError:
                pass

    def cancel_session(self, owner: str, session: str) -> list:
        """The user pressed stop: cancel this owner's unfinished jobs for the
        client session. Returns the job ids."""
        if not session:
            return []
        hit = [(jid, live) for jid, live in list(self.live.items())
               if live.get("owner") == owner and live.get("session") == session]
        for _jid, live in hit:
            self._stop(live, "cancelled")
        for _jid, live in hit:
            live["done"].wait(10.0)
        return [jid for jid, _ in hit]

    def keep_session(self, owner: str, session: str) -> list:
        """The user said 'carry on without me': that session's resumable jobs
        finish even if no reader comes back. Returns the job ids."""
        if not session:
            return []
        hit = [jid for jid, live in list(self.live.items())
               if live.get("owner") == owner and live.get("session") == session
               and live.get("mode") == "resumable"]
        for jid in hit:
            self.live[jid]["keep"] = True
        return hit

    def reap_abandoned(self, now: Optional[float] = None) -> list:
        """Cancel resumable jobs whose reader left ``reconnect_s`` ago and that
        were not marked background: nobody is coming back for the reply, so the
        model's memory goes to someone who is waiting."""
        now = time.time() if now is None else now
        reaped = []
        for jid, live in list(self.live.items()):
            if live.get("mode") != "resumable" or live.get("keep"):
                continue
            with live["cond"]:                 # a reader attaching now is seen (audit J9)
                gone = live.get("detached_at")
                stop = (live["attached"] == 0 and gone is not None
                        and now - gone > self.reconnect_s and not live["cancel"].is_set())
                if stop:
                    log.info("chat job %s abandoned (no reader for %.0f s); cancelling",
                             jid, now - gone)
                    self._stop(live, "abandoned: the client did not reconnect")
            if stop:
                reaped.append(jid)
        return reaped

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
                # No readable job.json: an interrupted submit (job.json is written first,
                # so at most an empty folder). Gone after an hour.
                try:
                    if now - path.stat().st_mtime > 3600:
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
            gone = False
            if d.get("consumed") is not None:
                gone = now - float(d["consumed"]) > RESUMABLE_KEEP_AFTER_READ_S
            if not gone:
                gone = vault.expired(
                    d, now, retention_s=float(d.get("retention_s", self.retention_s)),
                    grace_s=float("inf"))
            if gone:
                shutil.rmtree(str(path), ignore_errors=True)
                removed += 1
                log.info("pruned chat job %s (finished, expired)", name)
        return removed

    def start(self) -> None:
        """Background threads: the pruner and the queue policy."""
        def prune_loop() -> None:
            while True:
                try:
                    self.prune()
                except Exception:  # noqa: BLE001
                    log.exception("chat job prune failed")
                time.sleep(PRUNE_EVERY_S)

        def policy_loop() -> None:
            while True:
                try:
                    self.reap_abandoned()
                    self.policy_tick()
                except Exception:  # noqa: BLE001
                    log.exception("chat job policy failed")
                time.sleep(POLICY_TICK_S)

        threading.Thread(target=prune_loop, name="chatjobs-prune", daemon=True).start()
        threading.Thread(target=policy_loop, name="chatjobs-policy", daemon=True).start()

    start_pruner = start       # earlier name; the router calls start()


def urllib_parse(url: str):
    """-> (host, port) for http://host:port."""
    rest = url.split("://", 1)[-1].split("/", 1)[0]
    host, _, port = rest.partition(":")
    return host, int(port or 80)


# ---------------------------------------------------------------------------
# Self-test (called from `local-ai-router.py selftest`; offline)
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
            script["last_purpose"] = self.headers.get("x-local-ai-purpose")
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
                w.write(chunk({"content": "[local-ai] Queued"}, extra={"id": QUEUE_MARKER_ID + "7"}))
                if mode == "paced":
                    for i in range(10):
                        w.write(chunk({"content": "w%d " % i}))
                        w.flush()
                        time.sleep(0.05)
                    w.write(chunk({}, "stop", {"usage": {"prompt_tokens": 2,
                                                         "completion_tokens": 10,
                                                         "total_tokens": 12}}))
                    w.write(b"data: [DONE]\n\n")
                    return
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
    tmp = Path(tempfile.mkdtemp(prefix="local-ai-chatjobs-"))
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

        # 11-20: background queue, preemption, events, resumable jobs ----------
        class Req:                       # a queued router request
            _seq = [100]

            def __init__(self, created, job=None, jobclass=None):
                Req._seq[0] += 1
                self.seq, self.key, self.created = Req._seq[0], "m", created
                self.meta = {}
                if job:
                    self.meta["job"] = job
                if jobclass:
                    self.meta["jobclass"] = jobclass

        class FakeRouter:                # the three things the policy reads
            def __init__(self):
                self.lock = threading.Condition()
                self.pending, self.inflight, self.blockers = [], {}, None

            def head_blockers(self):
                return self.blockers

        fr = FakeRouter()
        j2 = ChatJobs(tmp / "jobs2", base, retry_sleep_s=0.05, router=fr,
                      grace_s=1.0, promote_s=30.0, preempt_cap=2, gate_poll_s=0.05)

        def wait2(job_id, owner="alice", phase=None, secs=10):
            for _ in range(int(secs / 0.05)):
                v = j2.status(job_id, owner, False)
                if (phase and v.get("phase") == phase) or (not phase and v["status"] in TERMINAL):
                    return v
                time.sleep(0.05)
            raise AssertionError(("timeout", phase, v))

        # 11. background gate: waits while a real chat is queued, runs when it clears
        script.update(mode="ok", calls=0)
        real = Req(time.time())
        fr.pending = [real]
        jid = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(jid, phase="waiting")
        time.sleep(0.4)
        assert script["calls"] == 0 and j2.status(jid, "alice", False)["phase"] == "waiting"
        fr.pending = []
        v = wait2(jid)
        assert v["status"] == "done" and script["calls"] == 1

        # 12. promotion: waiting past promote_s joins the regular queue
        j2.promote_s = 0.3
        script.update(mode="ok", calls=0)
        fr.pending = [Req(time.time())]
        v = wait2(j2.submit(KEY_A, "alice", body, "m", {})["id"])
        assert v["status"] == "done" and script["calls"] == 1     # ran despite the queue
        fr.pending = []
        j2.promote_s = 30.0

        # 13. preemption: a real chat waited past grace behind a running job
        script.update(mode="slow", calls=0)
        jid = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(jid, phase="running")
        waiter = Req(time.time() - 5)
        fr.pending = [waiter]
        fr.inflight = {1: {"seq": 1, "model": "m", "job": jid}}
        fr.blockers = {"seq": waiter.seq, "key": "m", "kind": "slots", "models": ["m"]}
        young = Req(time.time())                                    # not yet past grace
        fr.pending, w0 = [young], fr.pending
        assert j2.policy_tick() == []
        fr.pending = w0
        fr.blockers["kind"] = "loading"                             # a model load: leave jobs alone
        assert j2.policy_tick() == []
        fr.blockers["kind"] = "slots"
        script["mode"] = "ok"                                       # the restart will finish quickly
        assert j2.policy_tick() == [jid]
        for _ in range(100):                                        # it yields, then waits for the main queue
            if j2.status(jid, "alice", False).get("phase") == "waiting":
                break
            time.sleep(0.05)
        v = j2.status(jid, "alice", False)
        assert v["phase"] == "waiting" and v.get("preempted") == 1, v
        n = script["calls"]
        time.sleep(0.3)
        assert script["calls"] == n                                 # still held back
        # a reader back with the last id of the first attempt gets this attempt from its start
        got_ids = []

        def read_after():
            for fr_ in j2.iter_events(jid, KEY_A, "alice", start=5, with_ids=True, last_epoch=0):
                if fr_.startswith(b"id: "):
                    got_ids.append(fr_.split(b"\n", 1)[0])
                    return
        rt = threading.Thread(target=read_after, daemon=True)
        rt.start()
        time.sleep(0.2)
        fr.pending, fr.inflight, fr.blockers = [], {}, None         # main queue done
        v = wait2(jid)
        rt.join(5)
        assert got_ids == [b"id: 1-0"], got_ids
        assert v["status"] == "done" and script["calls"] == n + 1
        assert j2.result(jid, KEY_A, "alice")["choices"][0]["message"]["content"] == "Hello"

        # 14. a watched job (attached reader) is foreground: never preempted
        script.update(mode="paced", calls=0)
        jid = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(jid, phase="running")
        gen = j2.iter_events(jid, KEY_A, "alice")
        next(gen)                                                    # attach
        waiter = Req(time.time() - 5)
        fr.pending, fr.inflight = [waiter], {2: {"seq": 2, "model": "m", "job": jid}}
        fr.blockers = {"seq": waiter.seq, "key": "m", "kind": "slots", "models": ["m"]}
        assert j2.policy_tick() == []
        gen.close()                                                  # detach
        fr.pending, fr.inflight, fr.blockers = [], {}, None
        wait2(jid)

        # 15. memory blocker: all requests on the blocking model must be jobs
        script.update(mode="slow", calls=0)
        ja = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(ja, phase="running")
        waiter = Req(time.time() - 5)
        fr.pending = [waiter]
        fr.blockers = {"seq": waiter.seq, "key": "m", "kind": "memory", "models": ["big"]}
        fr.inflight = {3: {"seq": 3, "model": "big", "job": ja},
                       4: {"seq": 4, "model": "big", "job": None}}   # a real chat too
        assert j2.policy_tick() == []
        fr.inflight = {3: {"seq": 3, "model": "big", "job": ja}}
        script["mode"] = "ok"
        assert j2.policy_tick() == [ja]
        fr.pending, fr.inflight, fr.blockers = [], {}, None
        assert wait2(ja)["status"] == "done"

        # 16. queued background request ahead of a waiting real chat is pulled out
        script.update(mode="slow", calls=0)
        jb = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(jb, phase="running")
        old_bg = Req(time.time() - 9, job=jb, jobclass="background")
        waiter = Req(time.time() - 5)
        fr.pending = [old_bg, waiter]
        script["mode"] = "ok"
        assert j2.policy_tick() == [jb]
        fr.pending = []
        assert wait2(jb)["status"] == "done"

        # 17. at the preemption cap a job is promoted and keeps its place
        j2.preempt_cap = 1
        script.update(mode="slow", calls=0)
        jc = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        wait2(jc, phase="running")
        waiter = Req(time.time() - 5)
        fr.pending = [waiter]
        fr.inflight = {5: {"seq": 5, "model": "m", "job": jc}}
        fr.blockers = {"seq": waiter.seq, "key": "m", "kind": "slots", "models": ["m"]}
        script["mode"] = "slow"
        assert j2.policy_tick() == [jc]
        for _ in range(100):
            if j2.live.get(jc) and j2.live[jc]["promoted"]:
                break
            time.sleep(0.05)
        assert j2.live[jc]["promoted"] and j2.live[jc]["preempts"] == 1
        wait2(jc, phase="running", secs=10)                         # promoted: runs despite the queue
        assert j2.policy_tick() == []                               # and is not preempted again
        j2.delete(jc, "alice", False)
        fr.pending, fr.inflight, fr.blockers = [], {}, None
        j2.preempt_cap = 2

        # 18. events: replay from an offset, then a late reader gets the sealed result
        script.update(mode="paced", calls=0)
        jid = j2.submit(KEY_A, "alice", body, "m", {})["id"]
        got = []
        g1 = j2.iter_events(jid, KEY_A, "alice", with_ids=True)
        for frame in g1:
            got.append(frame)
            if len(got) == 3:
                break
        g1.close()
        assert got[0].startswith(b"id: 0\ndata: ") and got[2].startswith(b"id: 2\n"), got
        rest = list(j2.iter_events(jid, KEY_A, "alice", start=3, with_ids=True))
        assert rest[0].startswith(b"id: 3\n") and rest[-1] == b"data: [DONE]\n\n"
        text = ""
        for fr_ in got + rest[:-1]:
            payload = json.loads(fr_.split(b"data: ", 1)[1])
            for ch in payload.get("choices") or []:
                text += (ch.get("delta") or {}).get("content") or ""
        assert text == "".join("w%d " % i for i in range(10)), text
        wait2(jid)
        late = list(j2.iter_events(jid, KEY_A, "alice"))
        assert late[-1] == b"data: [DONE]\n\n" and b"w9" in b"".join(late)
        try:
            list(j2.iter_events(jid, KEY_B, "bob"))
            raise AssertionError("another user read the stream")
        except JobError as e:
            assert e.status == 404
        try:
            list(j2.iter_events(jid, KEY_B, "alice"))                # right name, wrong key
            raise AssertionError("wrong key read the stream")
        except JobError as e:
            assert e.status == 403

        # 19. resumable: a retry with the same resume key reattaches
        script.update(mode="paced", calls=0)
        v = j2.submit(KEY_A, "alice", body, "m", {}, mode="resumable", resume_key="k1")
        rid = v["id"]
        assert v["mode"] == "resumable" and j2.live[rid]["attached"] == 1
        again = j2.find_resumable("alice", "k1")
        assert again and again["id"] == rid and j2.find_resumable("bob", "k1") is None
        first = []
        g = j2.iter_events(rid, KEY_A, "alice", counted=True)
        for frame in g:
            first.append(frame)
            if len(first) == 2:
                break
        g.close()                                                    # the client dropped
        assert j2.live[rid]["attached"] == 0
        full = list(j2.iter_events(rid, KEY_A, "alice"))             # the retry: whole reply again
        assert full[-1] == b"data: [DONE]\n\n" and b"w9" in b"".join(full)
        assert script["calls"] == 1                                  # no second generation
        wait2(rid)
        done_again = list(j2.iter_events(rid, KEY_A, "alice"))       # retry after it finished
        assert b"w9" in b"".join(done_again) and done_again[-1] == b"data: [DONE]\n\n"
        j2.mark_consumed(rid)
        assert j2.find_resumable("alice", "k1") is None              # delivered: a new ask regenerates
        meta = json.loads((tmp / "jobs2" / rid / "job.json").read_text())
        assert meta["resume"] == "k1" and "consumed" in meta and "w9" not in json.dumps(meta)
        assert next(v for v in j2.list_jobs("alice") if v["id"] == rid)["resume"] == "k1"  # owner can find it
        assert j2.list_jobs("bob") == [] or all(v["id"] != rid for v in j2.list_jobs("bob"))
        t0 = meta["consumed"]
        assert j2.prune(t0 + 14 * 60) == 0 and (tmp / "jobs2" / rid).exists()
        assert j2.prune(t0 + 16 * 60) >= 1 and not (tmp / "jobs2" / rid).exists()

        # 20. unread resumable jobs go after 2 h; failed ones are not reattached to
        script.update(mode="paced", calls=0)
        v = j2.submit(KEY_A, "alice", body, "m", {}, mode="resumable", resume_key="k2")
        j2.release_reader(v["id"])
        fin = wait2(v["id"])
        meta = json.loads((tmp / "jobs2" / v["id"] / "job.json").read_text())
        assert j2.prune(meta["finished"] + 119 * 60) == 0
        assert j2.prune(meta["finished"] + 121 * 60) >= 1
        script.update(mode="cut", calls=0)
        v = j2.submit(KEY_A, "alice", body, "m", {}, mode="resumable", resume_key="k3")
        j2.release_reader(v["id"])
        assert wait2(v["id"])["status"] == "failed"
        assert j2.find_resumable("alice", "k3") is None

        # 21-25: explicit intent (cancel / background) and the reconnect window --
        j3 = ChatJobs(tmp / "jobs3", base, retry_sleep_s=0.05, reconnect_s=0.4,
                      gate_poll_s=0.05)

        def wait3(job_id, owner="alice", secs=10):
            for _ in range(int(secs / 0.05)):
                v = j3.status(job_id, owner, False)
                if v["status"] in TERMINAL:
                    return v
                time.sleep(0.05)
            raise AssertionError(("timeout", v))

        # 21. nobody returns within the window: the job is abandoned and stopped
        script.update(mode="slow", calls=0)
        v = j3.submit(KEY_A, "alice", body, "m", {"x-session-id": "s-1"},
                      mode="resumable", resume_key="r1")
        meta = json.loads((tmp / "jobs3" / v["id"] / "job.json").read_text())
        assert meta["session"] == "s-1"
        j3.release_reader(v["id"])                                  # the reader left
        assert j3.reap_abandoned() == []                            # still inside the window
        time.sleep(0.6)
        assert j3.reap_abandoned() == [v["id"]]
        f = wait3(v["id"])
        assert f["status"] == "cancelled" and "abandoned" in f["error"], f
        assert j3.find_resumable("alice", "r1") is None

        # 22. "/background": marked keep, it is not reaped and finishes
        script.update(mode="paced", calls=0)
        v = j3.submit(KEY_A, "alice", body, "m", {"x-session-id": "s-2"},
                      mode="resumable", resume_key="r2")
        j3.release_reader(v["id"])
        assert j3.keep_session("bob", "s-2") == []                  # not your session
        assert j3.keep_session("alice", "s-2") == [v["id"]]
        assert j3.keep_session("alice", "") == []
        time.sleep(0.6)
        assert j3.reap_abandoned() == []
        assert wait3(v["id"])["status"] == "done"

        # 23. a job submitted as a background job has no reader to lose
        script.update(mode="paced", calls=0)
        v = j3.submit(KEY_A, "alice", body, "m", {"x-session-id": "s-4"})
        time.sleep(0.6)
        assert j3.reap_abandoned() == [] and wait3(v["id"])["status"] == "done"

        # 24. a reader that comes back inside the window keeps it alive; "stop" ends it
        script.update(mode="slow", calls=0)
        v = j3.submit(KEY_A, "alice", body, "m", {"x-session-id": "s-3"},
                      mode="resumable", resume_key="r3")
        j3.release_reader(v["id"])
        time.sleep(0.2)
        g = j3.iter_events(v["id"], KEY_A, "alice")
        next(g)                                                     # reattached
        time.sleep(0.6)
        assert j3.reap_abandoned() == []                            # a reader is attached
        g.close()
        assert j3.cancel_session("bob", "s-3") == []                # not yours
        assert j3.cancel_session("alice", "s-3") == [v["id"]]
        f = wait3(v["id"])
        assert f["status"] == "cancelled" and f["error"] == "cancelled", f

        # 25. keys: session extraction and the "auto" resume key
        assert session_of({"x-session-id": "abc"}) == "abc" and session_of({}) == ""
        assert session_of({"X-Session-Affinity": "aff", "x-session-id": "abc"}) == "aff"
        b1 = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "z": 1}
        b2 = {"z": 1, "messages": [{"content": "hi", "role": "user"}], "model": "m"}
        b3 = dict(b1, messages=b1["messages"] + [{"role": "assistant", "content": "x"}])
        k = derive_resume_key("s", b1)
        assert k and k == derive_resume_key("s", b2)                # same request, same key
        assert k != derive_resume_key("s", b3) and k != derive_resume_key("t", b1)
        assert derive_resume_key("", b1) == ""
        assert clean_resume_key(k) == k                             # survives the sanitiser
    finally:
        srv.shutdown()
        shutil.rmtree(str(tmp), ignore_errors=True)
    print("chat jobs selftest ok")
