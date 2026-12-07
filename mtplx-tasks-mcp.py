#!/usr/bin/env python3
"""mtplx task server: other AI agents hand text tasks to this host's models over MCP.

Claude (claude.ai, Claude Desktop, Claude Code), Codex, OpenCode and any other
MCP client connect to https://<host>/tasks/mcp and get four tools:

  delegate_task  start a task (instructions + optional pasted context) on a host
                 model; waits up to ~45 s for the answer, else returns a task id
  check_task     wait for / collect a task's answer (long answers page by offset)
  cancel_task    stop a running task, or delete a finished one now
  list_tasks     your recent tasks

A task is a background chat job on the router (mtplx_chatjobs.py): it waits
behind real chats, survives the caller disconnecting, and its request and
answer are sealed to the caller's key when it finishes and deleted 48 h later.
The host model gets text only: no tools, no files, no internet.

This server stores nothing: no task text, no keys, no token list.

Sign-in, two ways; both end with the caller's own router key:
  * Header: ``Authorization: Bearer mtr_...`` (Claude Code, Codex, OpenCode...).
  * OAuth 2.1, for claude.ai / Claude Desktop custom connectors and any client
    that prefers it: dynamic client registration, authorization code + PKCE
    (S256 only), refresh tokens. The sign-in page asks for the router key once.
    Client ids, codes and tokens are sealed blobs (AES-256-GCM, key derived
    from ~/.mtplx/tasks-mcp.secret), so they are opaque to the client and need
    no server-side storage. Every request re-checks the key with the router
    (cached 60 s), so removing a key cuts off its tokens too. Deleting the
    secret file revokes every token and client registration at once.

Public URLs (Tailscale Funnel; setup/newhost.py ROUTES):
  /tasks                                   -> 127.0.0.1:8202
  /.well-known/oauth-protected-resource    -> 127.0.0.1:8202/.well-known/oauth-protected-resource
  /.well-known/oauth-authorization-server  -> 127.0.0.1:8202/.well-known/oauth-authorization-server
"/" belongs to the router; clients look for OAuth metadata at the host root
first, so the authorization server's issuer is the host root and the two
well-known paths are routed here.

MCP transport: streamable HTTP, stateless, JSON responses only (no SSE stream,
no session id); protocol versions 2024-11-05 to 2025-11-25.
Python 3.9 standard library + ``cryptography`` (the router's Python has it).

Run:  /usr/bin/python3 mtplx-tasks-mcp.py            (launchd com.anlanglu.mtplx-tasks-mcp)
      /usr/bin/python3 mtplx-tasks-mcp.py selftest   (fake router, loopback only)
Guide: TASKS_MCP.md. Security: SECURITY.md "Task server (MCP)".
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import http.client
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - checked at start-up
    AESGCM = None

log = logging.getLogger("tasks-mcp")

VERSION = "2026.12.07"
HOME = Path.home()
MT = HOME / ".mtplx"
MOUNT = "/tasks"                       # the Funnel path; stripped before requests arrive
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SCOPE = "tasks"
ACTIVE = ("queued", "running")
JOB_ID_RE = re.compile(r"^chatjob_[A-Za-z0-9_-]{4,64}$")
KEY_RE = re.compile(r"^mtr_[A-Za-z0-9_-]{8,128}$")
# Default model: the installer's default chat model, else the unrestricted one.
PREFERRED = ("mtplx-qwen4-35b-a3b-openuncensored", "mtplx-qwen4-35b-a3b",
             "mtplx-qwen4-35b-a3b-openuncensored-8bit")
DEFAULT_WAIT_S = 45        # under Codex's 60 s default tool timeout
MAX_WAIT_S = 120
PAGE_CHARS = 60_000        # ~15k tokens: under Claude Code's 25k-token tool output cap
MAX_BODY = 12 * 1024 * 1024
ACCESS_TTL_S = 24 * 3600
REFRESH_TTL_S = 90 * 24 * 3600
CODE_TTL_S = 600
KEY_CACHE_S = 60
FAIL_WINDOW_S, FAIL_MAX = 600, 10      # wrong keys on the sign-in page, per address
DEFAULT_SYSTEM = (
    "You are completing a task that another AI agent handed to you. You cannot ask "
    "questions, use tools, read files or browse: work only from what is given, state any "
    "assumption briefly, and reply with the finished result.")
INSTRUCTIONS = (
    "Hands self-contained text tasks to AI models running on the mtplx host: drafting, "
    "summarising, reviewing or rewriting code or text, brainstorming, a second opinion. "
    "The host model cannot see your files, tools or this conversation, and has no internet: "
    "put everything it needs in `task` and `context`. Tasks run as background jobs and may "
    "wait while the host is busy, so delegate_task can return a task id instead of the "
    "answer; then call check_task with that id (do other work in between). Answers are kept "
    "48 hours; list_tasks finds ids you lost.")


def public_url() -> str:
    """This host's public URL; setup/newhost.py writes ~/.mtplx/public-url on a new host."""
    try:
        u = (MT / "public-url").read_text().strip().rstrip("/")
        if u.startswith("https://"):
            return u
    except OSError:
        pass
    return "https://mtplx-host.taild96075.ts.net"


class Config:
    def __init__(self) -> None:
        self.port = int(os.environ.get("MTPLX_TASKS_PORT", "8202"))
        self.router = os.environ.get("MTPLX_ROUTER_URL", "http://127.0.0.1:8100").rstrip("/")
        self.public = os.environ.get("MTPLX_TASKS_PUBLIC_URL", public_url()).rstrip("/")
        self.secret_file = Path(os.environ.get("MTPLX_TASKS_SECRET",
                                               str(MT / "tasks-mcp.secret")))

    @property
    def base(self) -> str:
        return self.public + MOUNT

    @property
    def resource(self) -> str:
        return self.base + "/mcp"

    @property
    def prm_url(self) -> str:
        return self.public + "/.well-known/oauth-protected-resource" + MOUNT + "/mcp"

    @property
    def issuer(self) -> str:
        return self.public


# ---------------------------------------------------------------- small helpers

def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def fmt_dur(s: float) -> str:
    """Durations as the owner likes them: 42s, 16m 35s, 2h 05m."""
    s = max(0, int(round(s)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def who(key: str) -> str:
    """A short, non-reversible tag for logs (never the key or its name)."""
    return hashlib.sha256(key.encode()).hexdigest()[:8] if key else "-"


class Sealer:
    """Opaque, tamper-proof blobs: ``<kind>_<base64url(nonce | AES-GCM ciphertext)>``.
    The kind is the associated data, so a code can never pass as a token."""

    def __init__(self, path: Path):
        if AESGCM is None:
            raise SystemExit("the cryptography package is missing: "
                             "/usr/bin/python3 -m pip install --user cryptography")
        secret = self._load(path)
        self.aead = AESGCM(hmac.new(secret, b"tasks-mcp aead", hashlib.sha256).digest())
        self.mac_key = hmac.new(secret, b"tasks-mcp mac", hashlib.sha256).digest()

    @staticmethod
    def _load(path: Path) -> bytes:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = os.urandom(32)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            log.info("created a new sign-in secret at %s", path)
            return data
        if len(data) != 32:
            raise SystemExit(f"{path} is not a 32-byte secret; delete it to make a new one "
                             "(that signs every connected app out)")
        return data

    def seal(self, kind: str, payload: dict) -> str:
        nonce = os.urandom(12)
        ct = self.aead.encrypt(nonce, json.dumps(payload, separators=(",", ":")).encode(),
                               kind.encode())
        return f"{kind}_{b64u(nonce + ct)}"

    def open(self, token: str, kind: str) -> Optional[dict]:
        if not isinstance(token, str) or not token.startswith(kind + "_") or len(token) > 8192:
            return None
        try:
            raw = b64u_dec(token[len(kind) + 1:])
            data = json.loads(self.aead.decrypt(raw[:12], raw[12:], kind.encode()))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("exp") and data["exp"] < time.time():
            return None
        return data

    def mac(self, label: str, value: str) -> str:
        return b64u(hmac.new(self.mac_key, f"{label}:{value}".encode(), hashlib.sha256).digest())


# ---------------------------------------------------------------- router client

class RouterDown(Exception):
    pass


class ToolError(Exception):
    """A tool-level failure, returned to the caller as an isError result."""


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Router:
    def __init__(self, base: str):
        u = urllib.parse.urlsplit(base)
        self.host, self.port = u.hostname or "127.0.0.1", u.port or 80

    def call(self, method: str, path: str, key: str = "", body: Optional[dict] = None,
             timeout: float = 30.0) -> tuple:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except OSError as exc:
            raise RouterDown(str(exc)) from exc
        finally:
            conn.close()
        try:
            obj = json.loads(raw or b"{}")
        except ValueError:
            obj = {"error": {"message": raw[:300].decode("utf-8", "replace")}}
        return resp.status, obj if isinstance(obj, dict) else {"data": obj}


def router_message(obj: dict, status: int) -> str:
    err = obj.get("error")
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])
    if isinstance(err, str):
        return err
    return f"the host's router answered HTTP {status}"


class Keys:
    """Which router keys are valid and which models each may use (router GET /v1/models)."""

    def __init__(self, router: Router):
        self.router = router
        self.lock = threading.Lock()
        self.cache: dict = {}
        self.names: tuple = (0.0, {})

    def models(self, key: str) -> Optional[list]:
        """The models this key may use, or None if the router rejects the key."""
        if not KEY_RE.match(key or ""):
            return None
        h = hashlib.sha256(key.encode()).hexdigest()
        now = time.time()
        with self.lock:
            hit = self.cache.get(h)
            if hit and hit[0] > now:
                return hit[1]
        status, obj = self.router.call("GET", "/v1/models", key, timeout=10)
        if status == 200 and isinstance(obj.get("data"), list):
            models = [m for m in obj["data"] if isinstance(m, dict) and m.get("id")]
            with self.lock:
                if len(self.cache) > 1000:
                    self.cache.clear()
                self.cache[h] = (now + KEY_CACHE_S, models)
            return models
        if status in (401, 403):
            with self.lock:
                self.cache.pop(h, None)
            return None
        raise RouterDown(f"router answered HTTP {status} to a key check")

    def display_names(self) -> dict:
        """model id -> display name, from the router's public catalogue (cached 10 min)."""
        now = time.time()
        if self.names[0] > now:
            return self.names[1]
        names = {}
        try:
            status, obj = self.router.call("GET", "/router/models", timeout=5)
            if status == 200:
                for p in obj.get("providers") or []:
                    if isinstance(p, dict) and p.get("id"):
                        names[p["id"]] = p.get("display") or p["id"]
        except RouterDown:
            pass
        self.names = (now + 600, names)
        return names


def default_model(ids: list) -> str:
    for m in PREFERRED:
        if m in ids:
            return m
    return ids[0] if ids else ""


# ---------------------------------------------------------------- the tools

def tool_defs(app: "App", models: list) -> list:
    ids = [m["id"] for m in models]
    names = app.keys.display_names()
    lines = []
    for m in models:
        ctx = m.get("context_length")
        lines.append(f"{m['id']} ({names.get(m['id'], m['id'])}"
                     + (f", {int(ctx) // 1024}k context" if ctx else "") + ")")
    model_prop: dict = {"type": "string",
                        "description": ("Host model to use. Default: "
                                        f"{default_model(ids) or 'none available'}. "
                                        "Available to your key: " + "; ".join(lines) + ".")}
    if ids:
        model_prop["enum"] = ids
    wait_prop = {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_S,
                 "description": (f"Seconds to wait for the answer before returning the task id "
                                 f"instead (default {DEFAULT_WAIT_S}). Keep it below your "
                                 "client's tool timeout.")}
    reasoning_prop = {"type": "boolean",
                      "description": "Also return the model's reasoning text (default false)."}
    task_id_prop = {"type": "string", "description": "The task id (chatjob_...)."}
    return [
        {
            "name": "delegate_task",
            "title": "Delegate a task to the mtplx host",
            "description": (
                "Hand a self-contained text task to an AI model running on the mtplx host and "
                "get its answer: drafting, summarising, reviewing or rewriting code or text, "
                "brainstorming, a second opinion. The host model sees only what you send: no "
                "files, tools, internet or conversation history, so include all needed material "
                "in `context`. Waits up to wait_seconds; a slower task returns a task id to "
                "collect later with check_task."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string",
                             "description": ("What the host model should do, written as complete "
                                             "instructions for someone who has seen nothing of "
                                             "your conversation.")},
                    "context": {"type": "string",
                                "description": ("Material the task needs: code, documents, logs, "
                                                "data. Paste the relevant parts; the host cannot "
                                                "read your files.")},
                    "system": {"type": "string",
                               "description": ("Optional system prompt (role, tone, output "
                                               "format). A short default is used otherwise.")},
                    "model": model_prop,
                    "max_output_tokens": {"type": "integer", "minimum": 256,
                                          "description": ("Cap on the reply, including the "
                                                          "model's reasoning. Default: the "
                                                          "model's maximum (usually 16384).")},
                    "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                    "wait_seconds": wait_prop,
                    "include_reasoning": reasoning_prop,
                },
                "required": ["task"],
            },
            "annotations": {"title": "Delegate a task to the mtplx host", "readOnlyHint": False,
                            "destructiveHint": False, "idempotentHint": False,
                            "openWorldHint": False},
        },
        {
            "name": "check_task",
            "title": "Check a delegated task",
            "description": ("Wait for a task started with delegate_task and return its answer, "
                            "or its progress if it is still running. Long answers come in pages: "
                            "pass the offset it gives you to read the next page."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": task_id_prop,
                    "wait_seconds": wait_prop,
                    "include_reasoning": reasoning_prop,
                    "offset": {"type": "integer", "minimum": 0,
                               "description": "Start the answer at this character (paging)."},
                },
                "required": ["task_id"],
            },
            "annotations": {"title": "Check a delegated task", "readOnlyHint": True,
                            "openWorldHint": False},
        },
        {
            "name": "cancel_task",
            "title": "Cancel or delete a task",
            "description": ("Stop a running task, or delete a finished task and its stored "
                            "answer now instead of after 48 hours."),
            "inputSchema": {"type": "object", "properties": {"task_id": task_id_prop},
                            "required": ["task_id"]},
            "annotations": {"title": "Cancel or delete a task", "readOnlyHint": False,
                            "destructiveHint": True, "idempotentHint": True,
                            "openWorldHint": False},
        },
        {
            "name": "list_tasks",
            "title": "List your tasks",
            "description": ("Your recent background tasks on the mtplx host, newest first: id, "
                            "status, model and times. Use it to find a task id you lost."),
            "inputSchema": {"type": "object",
                            "properties": {"limit": {"type": "integer", "minimum": 1,
                                                     "maximum": 50,
                                                     "description": "How many (default 10)."}}},
            "annotations": {"title": "List your tasks", "readOnlyHint": True,
                            "openWorldHint": False},
        },
    ]


def _int_arg(args: dict, name: str, default: int, lo: int, hi: int) -> int:
    v = args.get(name)
    if v is None or v == "":
        return default
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        raise ToolError(f"`{name}` must be a whole number")


def _job_id(args: dict) -> str:
    jid = str(args.get("task_id") or "").strip()
    if not JOB_ID_RE.match(jid):
        raise ToolError("`task_id` must be a task id like chatjob_... "
                        "(list_tasks shows your recent ones)")
    return jid


class Tools:
    def __init__(self, app: "App"):
        self.app = app

    def call(self, name: str, key: str, models: list, args: dict) -> str:
        fn = {"delegate_task": self.delegate, "check_task": self.check,
              "cancel_task": self.cancel, "list_tasks": self.listing}.get(name)
        if fn is None:
            raise RpcError(-32602, f"unknown tool: {name}")
        return fn(key, models, args)

    # -- delegate_task --------------------------------------------------------

    def delegate(self, key: str, models: list, args: dict) -> str:
        task = args.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ToolError("`task` is required: the instructions for the host model")
        context = args.get("context") or ""
        system = args.get("system") or DEFAULT_SYSTEM
        if not isinstance(context, str) or not isinstance(system, str):
            raise ToolError("`context` and `system` must be text")
        ids = [m["id"] for m in models]
        if not ids:
            raise ToolError("Your key may not use any chat model on this host.")
        model = args.get("model") or default_model(ids)
        if model not in ids:
            raise ToolError(f"Model {model!r} is not available to your key. "
                            f"Choose one of: {', '.join(ids)}")
        spec = next(m for m in models if m["id"] == model)
        cap = int(spec.get("max_output_tokens") or 16384)
        max_out = _int_arg(args, "max_output_tokens", cap, 256, cap)
        wait = _int_arg(args, "wait_seconds", DEFAULT_WAIT_S, 0, MAX_WAIT_S)
        user = task.strip()
        if context.strip():
            user += "\n\n<context>\n" + context + "\n</context>"
        body = {"model": model, "max_tokens": max_out,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        if args.get("temperature") is not None:
            try:
                body["temperature"] = max(0.0, min(2.0, float(args["temperature"])))
            except (TypeError, ValueError):
                raise ToolError("`temperature` must be a number from 0 to 2")
        status, obj = self.app.router.call("POST", "/v1/chat/jobs", key, body, timeout=30)
        if status != 202 or not JOB_ID_RE.match(str(obj.get("id") or "")):
            raise ToolError("The host did not accept the task: " + router_message(obj, status))
        jid = obj["id"]
        log.info("task %s submitted by %s (%s, %d chars)", jid, who(key), model, len(user))
        return self._collect(key, jid, wait, bool(args.get("include_reasoning")), 0)

    # -- check_task / cancel_task / list_tasks -----------------------------------

    def check(self, key: str, models: list, args: dict) -> str:
        jid = _job_id(args)
        wait = _int_arg(args, "wait_seconds", DEFAULT_WAIT_S, 0, MAX_WAIT_S)
        offset = _int_arg(args, "offset", 0, 0, 1 << 40)
        return self._collect(key, jid, wait, bool(args.get("include_reasoning")), offset)

    def cancel(self, key: str, models: list, args: dict) -> str:
        jid = _job_id(args)
        status, obj = self.app.router.call("DELETE", f"/v1/chat/jobs/{jid}", key, timeout=30)
        if status != 200:
            raise ToolError(f"Could not cancel {jid}: " + router_message(obj, status))
        if obj.get("status") == "cancelled":
            return f"Task {jid} was cancelled."
        return f"Task {jid} and its stored answer were deleted."

    def listing(self, key: str, models: list, args: dict) -> str:
        limit = _int_arg(args, "limit", 10, 1, 50)
        status, obj = self.app.router.call("GET", "/v1/chat/jobs?limit=200", key, timeout=15)
        if status != 200:
            raise ToolError("Could not list tasks: " + router_message(obj, status))
        jobs = [j for j in obj.get("data") or []
                if isinstance(j, dict) and j.get("mode", "background") == "background"
                # the admin key's listing covers everyone's jobs: keep only its own
                and j.get("owner") in (None, "admin")]
        if not jobs:
            return "You have no background tasks on the host (finished ones are kept 48 hours)."
        now = time.time()
        out = [f"Your {min(limit, len(jobs))} most recent tasks (newest first):"]
        for j in jobs[:limit]:
            line = (f"- {j['id']} · {j.get('status')} · {j.get('model')} · "
                    f"started {fmt_dur(now - j.get('created', now))} ago")
            if j.get("finished"):
                line += f" · took {fmt_dur(j['finished'] - j.get('created', j['finished']))}"
            elif j.get("phase"):
                line += f" · {j['phase']}"
            toks = (j.get("usage") or {}).get("completion_tokens")
            if toks:
                line += f" · {toks:,} output tokens"
            if j.get("error"):
                line += f" · {str(j['error'])[:120]}"
            out.append(line)
        return "\n".join(out)

    # -- shared: wait, then answer or progress --------------------------------------

    def _status(self, key: str, jid: str, wait: float) -> dict:
        path = f"/v1/chat/jobs/{jid}" + (f"?wait={int(wait)}" if wait >= 1 else "")
        status, obj = self.app.router.call("GET", path, key, timeout=wait + 20)
        if status == 404:
            raise ToolError(f"Task {jid} was not found. It may have expired (answers are kept "
                            "48 hours), been deleted, or belong to another key.")
        if status != 200:
            raise ToolError(f"Could not read task {jid}: " + router_message(obj, status))
        return obj

    def _collect(self, key: str, jid: str, wait: int, reasoning: bool, offset: int) -> str:
        deadline = time.monotonic() + wait
        st = self._status(key, jid, min(30.0, wait))
        while st.get("status") in ACTIVE:
            remaining = deadline - time.monotonic()
            if remaining < 1:
                return self._progress(jid, st)
            st = self._status(key, jid, min(30.0, remaining))
        if st.get("status") != "done":
            raise ToolError(f"Task {jid} {st.get('status')}"
                            + (f": {st['error']}" if st.get("error") else "")
                            + ". Submit it again with delegate_task if you still need it.")
        status, comp = self.app.router.call("GET", f"/v1/chat/jobs/{jid}/result", key,
                                            timeout=30)
        if status != 200:
            raise ToolError(f"Could not read the answer of {jid}: "
                            + router_message(comp, status))
        return self._answer(jid, st, comp, reasoning, offset)

    @staticmethod
    def _progress(jid: str, st: dict) -> str:
        phase = st.get("phase") or st.get("status")
        where = {"waiting": "waiting for the host to be free (people's live chats go first)",
                 "queued": "queued for its model (it may be loading)",
                 "running": "running"}.get(phase, str(phase))
        chars = st.get("output_chars") or 0
        return (f"Task {jid} is not finished yet: {where}"
                + (f", {chars:,} characters written so far" if chars else "") + ".\n"
                f'Call check_task with task_id="{jid}" to collect the answer; each call waits '
                f"up to {DEFAULT_WAIT_S}s. You can do other work in the meantime.")

    @staticmethod
    def _answer(jid: str, st: dict, comp: dict, reasoning: bool, offset: int) -> str:
        choice = ((comp.get("choices") or [{}])[0]) or {}
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        thought = msg.get("reasoning_content") or ""
        finish = choice.get("finish_reason")
        text = content
        if reasoning and thought:
            text = f"<reasoning>\n{thought}\n</reasoning>\n\n{content}"
        if not content.strip():
            text += ("\n[The model gave no answer"
                     + (": it spent its whole token budget on reasoning. Resubmit with a larger "
                        "max_output_tokens or a narrower task." if finish == "length" else ".")
                     + "]")
        page = text[offset:offset + PAGE_CHARS]
        parts = [page] if page else [f"[No text at offset {offset}: the answer is "
                                     f"{len(text):,} characters long.]"]
        rest = len(text) - (offset + PAGE_CHARS)
        if rest > 0:
            parts.append(f"\n[The answer continues: {rest:,} more characters. Call check_task "
                         f'with task_id="{jid}" and offset={offset + PAGE_CHARS}.]')
        usage = comp.get("usage") or st.get("usage") or {}
        meta = [f"task {jid}", str(comp.get("model") or st.get("model") or "")]
        if usage.get("completion_tokens"):
            meta.append(f"{usage['completion_tokens']:,} output tokens")
        if st.get("finished") and st.get("created"):
            meta.append(f"took {fmt_dur(st['finished'] - st['created'])}")
        if finish == "length" and content.strip():
            meta.append("cut off at max_output_tokens")
        parts.append("\n\n— " + " · ".join(m for m in meta if m))
        return "".join(parts)


# ---------------------------------------------------------------- app state

class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.sealer = Sealer(cfg.secret_file)
        self.router = Router(cfg.router)
        self.keys = Keys(self.router)
        self.tools = Tools(self)
        self.lock = threading.Lock()
        self.used_codes: dict = {}
        self.failures: dict = {}

    def use_code(self, jti: str, exp: float) -> bool:
        """Authorization codes are single-use: remember spent ones until they expire."""
        now = time.time()
        with self.lock:
            for j in [j for j, e in self.used_codes.items() if e < now]:
                del self.used_codes[j]
            if jti in self.used_codes:
                return False
            self.used_codes[jti] = exp
            return True

    def throttled(self, addr: str) -> bool:
        now = time.time()
        with self.lock:
            recent = [t for t in self.failures.get(addr, []) if t > now - FAIL_WINDOW_S]
            self.failures[addr] = recent
            return len(recent) >= FAIL_MAX

    def failed(self, addr: str) -> None:
        with self.lock:
            self.failures.setdefault(addr, []).append(time.time())
            if len(self.failures) > 5000:
                self.failures.clear()

    def client_tag(self, client_id: str) -> str:
        return hashlib.sha256(client_id.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- OAuth helpers

LOOPBACK = ("localhost", "127.0.0.1", "::1")
BAD_SCHEMES = ("javascript", "data", "file", "vbscript", "about", "blob", "ftp", "ws", "wss")


def redirect_allowed(uri: str) -> bool:
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    p = urllib.parse.urlsplit(uri)
    scheme = p.scheme.lower()
    if p.fragment:
        return False
    if scheme == "https":
        return bool(p.hostname)
    if scheme == "http":
        return p.hostname in LOOPBACK
    return scheme not in BAD_SCHEMES and bool(re.match(r"^[a-z][a-z0-9+.-]*$", scheme))


def redirect_matches(registered: list, given: str) -> bool:
    if given in registered:
        return True
    g = urllib.parse.urlsplit(given)
    if g.scheme == "http" and g.hostname in LOOPBACK:   # RFC 8252: any port on loopback
        for r in registered:
            rr = urllib.parse.urlsplit(r)
            if (rr.scheme == "http" and rr.hostname == g.hostname and rr.path == g.path
                    and rr.query == g.query):
                return True
    return False


def with_query(uri: str, params: dict) -> str:
    p = urllib.parse.urlsplit(uri)
    extra = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    query = p.query + ("&" if p.query and extra else "") + extra
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, query, ""))


def redirect_label(uri: str) -> str:
    p = urllib.parse.urlsplit(uri)
    if p.scheme == "http" and p.hostname in LOOPBACK:
        return "an app on this computer (localhost)"
    if p.scheme == "https":
        return p.hostname or uri
    return f"the app that opens {p.scheme}:// links"


PAGE_CSS = """
:root{color-scheme:light dark;--fg:#1d1d1f;--muted:#6e6e73;--bg:#fff;--card:#f5f5f7;--line:#d2d2d7;
--accent:#0a66c2;--bad:#b42318}
@media (prefers-color-scheme:dark){:root{--fg:#f5f5f7;--muted:#a1a1a6;--bg:#111;--card:#1c1c1e;
--line:#3a3a3c;--accent:#4c9aff;--bad:#ff6b5b}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 -apple-system,system-ui,sans-serif;color:var(--fg);
background:var(--bg)}main{max-width:34rem;margin:0 auto;padding:2.5rem 1.25rem}
h1{font-size:1.4rem;margin:0 0 1rem}p,li{margin:.5rem 0}ul{padding-left:1.2rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:1rem 1.1rem;
margin:1rem 0}.muted{color:var(--muted);font-size:.9rem}.bad{color:var(--bad);font-weight:600}
label{display:block;font-weight:600;margin:.25rem 0}input[type=password]{width:100%;font:inherit;
padding:.6rem .7rem;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg)}
.row{display:flex;gap:.6rem;margin-top:1rem}button{font:inherit;padding:.55rem 1.1rem;border-radius:8px;
border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
code{font:.9em ui-monospace,Menlo,monospace;overflow-wrap:anywhere}
"""


def page_html(title: str, body: str) -> bytes:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content=noindex><title>{html.escape(title)}</title>"
            f"<style>{PAGE_CSS}</style></head><body><main>{body}</main></body></html>").encode()


AUTH_FIELDS = ("client_id", "redirect_uri", "response_type", "code_challenge",
               "code_challenge_method", "state", "scope", "resource")


def consent_html(client: dict, redirect: str, params: dict, error: str = "") -> bytes:
    hidden = "".join(
        f"<input type=hidden name={f} value=\"{html.escape(str(params[f]), quote=True)}\">"
        for f in AUTH_FIELDS if params.get(f))
    err = f"<p class=bad role=alert>{html.escape(error)}</p>" if error else ""
    body = f"""
<h1>Connect an app to the mtplx host</h1>
<p>An app that calls itself <b>{html.escape(client.get('n') or 'an unnamed app')}</b> wants to
send tasks to the AI models on this host using your key.</p>
<div class=card><ul>
<li>It can start text tasks on the models your key allows, read the answers, and cancel them.</li>
<li>It gets a token that only works here. It never sees your key.</li>
<li>Tasks are stored sealed to your key and deleted 48 hours after they finish.</li>
</ul></div>
<p class=muted>After you connect you go back to <b>{html.escape(redirect_label(redirect))}</b>.
Only continue if you started this from that app.</p>
<form method=post autocomplete=on>{hidden}
<input type=text name=username value=mtplx autocomplete=username hidden>
<label for=key>Your mtplx key</label>
<input id=key type=password name=key placeholder="mtr_..." autocomplete=current-password required>
{err}
<div class=row><button class=primary name=action value=connect>Connect</button>
<button name=action value=cancel formnovalidate>Cancel</button></div>
</form>
<p class=muted>Your key is the one the host owner gave you. It starts with <code>mtr_</code>.</p>
"""
    return page_html("Connect to the mtplx host", body)


def info_html(cfg: Config) -> bytes:
    url = html.escape(cfg.resource)
    body = f"""
<h1>mtplx task server</h1>
<p>This is an MCP server. It lets AI agents such as Claude, Codex and OpenCode hand text tasks
to the models on this host. Add this URL to your agent:</p>
<div class=card><code>{url}</code></div>
<p><b>Claude Code:</b> <code>claude mcp add --transport http --scope user mtplx-tasks {url}
--header "Authorization: Bearer YOUR_KEY"</code></p>
<p><b>claude.ai or Claude Desktop:</b> Settings → Connectors → Add custom connector, paste the
URL, then sign in with your key when asked.</p>
<p class=muted>You need a key from the host owner.</p>
"""
    return page_html("mtplx task server", body)


# ---------------------------------------------------------------- HTTP handler

class BodyTooBig(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mtplx-tasks"
    sys_version = ""
    app: App

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - quiet; see _done
        pass

    # -- plumbing -----------------------------------------------------------

    def _route(self) -> tuple:
        u = urllib.parse.urlsplit(self.path)
        path = u.path or "/"
        if path == MOUNT or path.startswith(MOUNT + "/"):   # tolerate an unstripped prefix
            path = path[len(MOUNT):] or "/"
        return path.rstrip("/") or "/", u.query

    def _addr(self) -> str:
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or self.client_address[0]

    def _body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                line = self.rfile.readline(65537)
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                        pass
                    return bytes(out)
                if len(out) + size > MAX_BODY:
                    raise BodyTooBig()
                out += self.rfile.read(size)
                self.rfile.readline(3)
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise BodyTooBig()
        return self.rfile.read(n) if n > 0 else b""

    def _send(self, code: int, body: bytes, ctype: str, headers: Optional[dict] = None,
              cors: bool = True) -> None:
        self._code = code
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if body or code not in (202, 204, 302):
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers",
                             "WWW-Authenticate, Mcp-Session-Id, Mcp-Protocol-Version")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)
        self.close_connection = True

    def _json(self, code: int, obj, headers: Optional[dict] = None) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json", headers)

    def _page(self, code: int, body: bytes) -> None:
        self._send(code, body, "text/html; charset=utf-8", {
            "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; "
                                        "frame-ancestors 'none'; base-uri 'none'"),
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}, cors=False)

    def _oauth_error(self, code: int, error: str, desc: str,
                     headers: Optional[dict] = None) -> None:
        self._json(code, {"error": error, "error_description": desc}, headers)

    def _dispatch(self, table: dict) -> None:
        t0 = time.monotonic()
        self._code, self._who = 0, "-"
        path, query = self._route()
        fn = table.get(path)
        if fn is None and path.startswith("/.well-known/oauth-protected-resource"):
            fn = table.get("/.well-known/oauth-protected-resource")
        if fn is None and path.startswith("/.well-known/oauth-authorization-server"):
            fn = table.get("/.well-known/oauth-authorization-server")
        try:
            if fn is None:
                if path == "/mcp":
                    self._send(405, b"", "text/plain", {"Allow": "POST, OPTIONS"})
                else:
                    self._json(404, {"error": "not_found"})
            else:
                fn(query)
        except BodyTooBig:
            self._json(413, {"error": "request_too_large",
                             "error_description": f"bodies are limited to {MAX_BODY >> 20} MB"})
        except (BrokenPipeError, ConnectionResetError):
            self._code = self._code or 499
        except Exception:
            log.exception("error handling %s %s", self.command, path)
            if not self._code:
                self._json(500, {"error": "server_error"})
        if path != "/health":
            log.info("%s %s %s %.1fs %s", self.command, path, self._code,
                     time.monotonic() - t0, self._who)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch({
            "/health": lambda q: self._json(200, {"status": "ok", "version": VERSION}),
            "/": lambda q: self._page(200, info_html(self.app.cfg)),
            "/.well-known/oauth-protected-resource": lambda q: self._json(200, self._prm()),
            "/.well-known/oauth-authorization-server": lambda q: self._json(200, self._asm()),
            "/oauth/authorize": self._authorize_get,
        })

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch({"/mcp": self._mcp, "/oauth/register": self._register,
                        "/oauth/authorize": self._authorize_post, "/oauth/token": self._token})

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch({})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._code, self._who = 204, "-"
        self._send(204, b"", "text/plain", {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": ("Authorization, Content-Type, Accept, "
                                             "Mcp-Protocol-Version, Mcp-Session-Id, "
                                             "Last-Event-ID"),
            "Access-Control-Max-Age": "86400"})

    # -- metadata -------------------------------------------------------------

    def _prm(self) -> dict:
        c = self.app.cfg
        return {"resource": c.resource, "authorization_servers": [c.issuer],
                "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
                "resource_name": "mtplx task server", "resource_documentation": c.base + "/"}

    def _asm(self) -> dict:
        c = self.app.cfg
        return {
            "issuer": c.issuer,
            "authorization_endpoint": c.base + "/oauth/authorize",
            "token_endpoint": c.base + "/oauth/token",
            "registration_endpoint": c.base + "/oauth/register",
            "scopes_supported": [SCOPE],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post",
                                                      "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
            "service_documentation": c.base + "/",
        }

    # -- MCP ------------------------------------------------------------------

    def _bearer_key(self) -> tuple:
        """(router key or None, whether any credential was sent)."""
        raw = self.headers.get("Authorization") or ""
        tok = raw[7:].strip() if raw[:7].lower() == "bearer " else ""
        tok = tok or (self.headers.get("x-api-key") or "").strip()
        if not tok:
            return None, False
        if tok.startswith("mtat_"):
            data = self.app.sealer.open(tok, "mtat")
            return (data.get("k") if data else None), True
        return (tok if KEY_RE.match(tok) else None), True

    def _unauthorized(self, sent: bool) -> None:
        c = self.app.cfg
        hdr = f'Bearer resource_metadata="{c.prm_url}", scope="{SCOPE}"'
        if sent:
            hdr += (', error="invalid_token", error_description="The key or token is wrong, '
                    'expired or revoked"')
        self._oauth_error(401, "invalid_token" if sent else "unauthorized",
                          "Send Authorization: Bearer <your mtplx key>, or sign in with OAuth.",
                          {"WWW-Authenticate": hdr})

    def _mcp(self, query: str) -> None:
        key, sent = self._bearer_key()
        if key is None:
            return self._unauthorized(sent)
        self._who = who(key)
        try:
            models = self.app.keys.models(key)
        except RouterDown:
            return self._json(503, {"error": "router_unavailable", "error_description":
                                    "The host's router is not answering; try again shortly."},
                              {"Retry-After": "30"})
        if models is None:
            return self._unauthorized(True)
        try:
            msg = json.loads(self._body() or b"null")
        except ValueError:
            return self._json(400, rpc_error(None, -32700, "parse error: body is not JSON"))
        if isinstance(msg, list):
            out = [r for r in (self._rpc(m, key, models) for m in msg) if r is not None]
            return self._json(200, out) if out else self._send(202, b"", "text/plain")
        reply = self._rpc(msg, key, models)
        if reply is None:
            return self._send(202, b"", "text/plain")
        self._json(200, reply)

    def _rpc(self, msg, key: str, models: list) -> Optional[dict]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "invalid JSON-RPC message")
        method = msg.get("method")
        if method is None or "id" not in msg:   # a notification, or a reply to us
            return None
        mid, params = msg["id"], msg.get("params") or {}
        if not isinstance(params, dict):
            return rpc_error(mid, -32602, "params must be an object")
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                result = {
                    "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "mtplx-tasks", "title": "mtplx host tasks",
                                   "version": VERSION},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tool_defs(self.app, models)}
            elif method == "tools/call":
                result = self._call_tool(key, models, params)
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": []}
            elif method == "prompts/list":
                result = {"prompts": []}
            elif method == "logging/setLevel":
                result = {}
            else:
                return rpc_error(mid, -32601, f"method not found: {method}")
        except RpcError as exc:
            return rpc_error(mid, exc.code, exc.message)
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _call_tool(self, key: str, models: list, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "arguments must be an object")
        try:
            text, is_error = self.app.tools.call(str(name), key, models, args), False
        except ToolError as exc:
            text, is_error = str(exc), True
        except RouterDown:
            text, is_error = ("The host's router is not answering; try again in a minute. "
                              "A task that was already submitted keeps running."), True
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    # -- OAuth: registration --------------------------------------------------

    def _register(self, query: str) -> None:
        try:
            meta = json.loads(self._body() or b"{}")
        except ValueError:
            meta = None
        if not isinstance(meta, dict):
            return self._oauth_error(400, "invalid_client_metadata", "body must be a JSON object")
        uris = meta.get("redirect_uris")
        if (not isinstance(uris, list) or not uris or len(uris) > 10
                or not all(isinstance(u, str) for u in uris)):
            return self._oauth_error(400, "invalid_redirect_uri",
                                     "redirect_uris must be a list of 1-10 URLs")
        for u in uris:
            if not redirect_allowed(u):
                return self._oauth_error(400, "invalid_redirect_uri",
                                         f"redirect URI not allowed: {u[:200]}")
        method = meta.get("token_endpoint_auth_method") or "none"
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            method = "none"
        name = re.sub(r"[\x00-\x1f]", "", str(meta.get("client_name") or ""))[:80]
        issued = int(time.time())
        client_id = self.app.sealer.seal("mtc", {"n": name, "r": uris, "m": method,
                                                 "t": issued})
        out = {"client_id": client_id, "client_id_issued_at": issued,
               "redirect_uris": uris, "grant_types": ["authorization_code", "refresh_token"],
               "response_types": ["code"], "token_endpoint_auth_method": method,
               "scope": SCOPE}
        if name:
            out["client_name"] = name
        if method != "none":
            out["client_secret"] = self.app.sealer.mac("client-secret", client_id)
            out["client_secret_expires_at"] = 0
        log.info("registered client %r (%s)", name, method)
        self._json(201, out)

    # -- OAuth: authorize (sign-in page) -----------------------------------------

    def _auth_request(self, params: dict):
        """Validate an authorization request. Returns (client, redirect) or sends a page."""
        client = self.app.sealer.open(params.get("client_id", ""), "mtc")
        if not client:
            self._page(400, page_html("Sign-in link not valid", (
                "<h1>This sign-in link is not valid</h1><p>The app is not registered with "
                "this host, or the host's sign-in secret was reset. Remove the connector "
                "in your app and add it again.</p>")))
            return None
        regs = client.get("r") or []
        redirect = params.get("redirect_uri") or (regs[0] if len(regs) == 1 else "")
        if not redirect or not redirect_matches(regs, redirect):
            self._page(400, page_html("Sign-in link not valid", (
                "<h1>This sign-in link is not valid</h1><p>The return address does not match "
                "the one the app registered.</p>")))
            return None
        return client, redirect

    def _back(self, redirect: str, params: dict, **fields) -> None:
        fields.setdefault("state", params.get("state"))
        fields["iss"] = self.app.cfg.issuer
        self._send(302, b"", "text/plain", {"Location": with_query(redirect, fields)},
                   cors=False)

    def _auth_problem(self, params: dict) -> Optional[tuple]:
        if params.get("response_type") != "code":
            return "unsupported_response_type", "only response_type=code is supported"
        if not params.get("code_challenge") or params.get("code_challenge_method") != "S256":
            return "invalid_request", "PKCE with code_challenge_method=S256 is required"
        res = params.get("resource")
        if res and not res.rstrip("/").startswith(self.app.cfg.base):
            return "invalid_target", f"this server only issues tokens for {self.app.cfg.resource}"
        return None

    def _authorize_get(self, query: str) -> None:
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        got = self._auth_request(params)
        if got is None:
            return
        client, redirect = got
        problem = self._auth_problem(params)
        if problem:
            return self._back(redirect, params, error=problem[0], error_description=problem[1])
        params["redirect_uri"] = redirect
        self._page(200, consent_html(client, redirect, params))

    def _authorize_post(self, query: str) -> None:
        params = {k: v[0] for k, v in urllib.parse.parse_qs(self._body().decode(
            "utf-8", "replace")).items()}
        got = self._auth_request(params)
        if got is None:
            return
        client, redirect = got
        problem = self._auth_problem(params)
        if problem:
            return self._back(redirect, params, error=problem[0], error_description=problem[1])
        if params.get("action") == "cancel":
            return self._back(redirect, params, error="access_denied",
                              error_description="the user declined")
        addr = self._addr()
        if self.app.throttled(addr):
            return self._page(429, page_html("Too many tries", (
                "<h1>Too many wrong keys</h1><p>Wait ten minutes and try again.</p>")))
        key = params.get("key", "").strip()
        try:
            models = self.app.keys.models(key)
        except RouterDown:
            return self._page(503, page_html("Host busy", (
                "<h1>The host is not answering</h1><p>Its router is restarting or down. "
                "Try again in a minute.</p>")))
        if models is None:
            self.app.failed(addr)
            time.sleep(1.0)
            return self._page(200, consent_html(client, redirect, params,
                                                "That key was not accepted. Check it and "
                                                "try again."))
        self._who = who(key)
        code = self.app.sealer.seal("mtac", {
            "k": key, "c": self.app.client_tag(params["client_id"]), "r": redirect,
            "ch": params["code_challenge"], "j": secrets.token_urlsafe(9),
            "exp": int(time.time()) + CODE_TTL_S})
        log.info("sign-in by %s for client %r", self._who, client.get("n"))
        self._back(redirect, params, code=code)

    # -- OAuth: token -----------------------------------------------------------

    def _token(self, query: str) -> None:
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self._body().decode(
            "utf-8", "replace")).items()}
        client_id, secret = form.get("client_id", ""), form.get("client_secret", "")
        basic = self.headers.get("Authorization") or ""
        if basic[:6].lower() == "basic ":
            try:
                cid, _, sec = base64.b64decode(basic[6:].strip()).decode().partition(":")
                client_id = urllib.parse.unquote_plus(cid) or client_id
                secret = urllib.parse.unquote_plus(sec) or secret
            except (ValueError, UnicodeDecodeError):
                return self._oauth_error(401, "invalid_client", "bad Basic credentials")
        client = self.app.sealer.open(client_id, "mtc")
        if not client:
            return self._oauth_error(401, "invalid_client",
                                     "unknown client; register again")
        if client.get("m", "none") != "none":
            want = self.app.sealer.mac("client-secret", client_id)
            if not secret or not hmac.compare_digest(secret, want):
                return self._oauth_error(401, "invalid_client", "wrong client secret")
        tag = self.app.client_tag(client_id)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            code = self.app.sealer.open(form.get("code", ""), "mtac")
            if not code or code.get("c") != tag:
                return self._oauth_error(400, "invalid_grant", "code is invalid or expired")
            if form.get("redirect_uri") and form["redirect_uri"] != code.get("r"):
                return self._oauth_error(400, "invalid_grant", "redirect_uri does not match")
            verifier = form.get("code_verifier", "")
            if not verifier or not hmac.compare_digest(
                    b64u(hashlib.sha256(verifier.encode()).digest()), code.get("ch", "")):
                return self._oauth_error(400, "invalid_grant", "PKCE verification failed")
            if not self.app.use_code(code["j"], code["exp"]):
                return self._oauth_error(400, "invalid_grant", "code was already used")
            key = code["k"]
        elif grant == "refresh_token":
            rt = self.app.sealer.open(form.get("refresh_token", ""), "mtrt")
            if not rt or rt.get("c") != tag:
                return self._oauth_error(400, "invalid_grant",
                                         "refresh token is invalid or expired")
            key = rt["k"]
            try:
                if self.app.keys.models(key) is None:
                    return self._oauth_error(400, "invalid_grant", "the key was revoked")
            except RouterDown:
                return self._oauth_error(503, "temporarily_unavailable",
                                         "the host's router is not answering")
        else:
            return self._oauth_error(400, "unsupported_grant_type",
                                     "use authorization_code or refresh_token")
        self._who = who(key)
        now = int(time.time())
        self._json(200, {
            "access_token": self.app.sealer.seal("mtat", {"k": key, "c": tag,
                                                          "exp": now + ACCESS_TTL_S}),
            "token_type": "Bearer", "expires_in": ACCESS_TTL_S, "scope": SCOPE,
            "refresh_token": self.app.sealer.seal("mtrt", {"k": key, "c": tag,
                                                           "exp": now + REFRESH_TTL_S}),
        }, {"Pragma": "no-cache"})


def rpc_error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def make_server(cfg: Config, port: Optional[int] = None) -> Server:
    handler = type("BoundHandler", (Handler,), {"app": App(cfg)})
    return Server(("127.0.0.1", cfg.port if port is None else port), handler)


# ---------------------------------------------------------------- selftest

def selftest() -> None:  # noqa: C901 - one linear script
    """End to end against a fake router: MCP, all four tools, and the OAuth flow."""
    import tempfile

    good, other = "mtr_" + "g" * 32, "mtr_" + "o" * 32
    allowed = {good: ["mtplx-qwen4-35b-a3b"],
               other: ["mtplx-qwen4-35b-a3b", "mtplx-qwen4-35b-a3b-openuncensored"]}
    names = {good: "alice", other: "bob"}
    jobs: dict = {}
    jlock = threading.Lock()

    class FakeRouter(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _j(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def _owner(self):
            k = (self.headers.get("Authorization") or "")[7:]
            if k not in names:
                self._j(401, {"error": {"message": "missing or invalid API key",
                                        "type": "unauthorized"}})
                return None
            return names[k]

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/router/models":
                return self._j(200, {"providers": [
                    {"prefix": "mtplx-qwen4", "id": "mtplx-qwen4-35b-a3b", "display": "Qwen4"},
                    {"prefix": "mtplx-qwen4ou", "id": "mtplx-qwen4-35b-a3b-openuncensored",
                     "display": "Qwen4 OpenUncensored"}]})
            owner = self._owner()
            if owner is None:
                return
            key = (self.headers.get("Authorization") or "")[7:]
            if u.path == "/v1/models":
                return self._j(200, {"object": "list", "data": [
                    {"id": m, "context_length": 458752, "max_output_tokens": 16384}
                    for m in allowed[key]]})
            if u.path == "/v1/chat/jobs":
                with jlock:
                    mine = [dict(j["view"]) for j in jobs.values() if j["owner"] == owner]
                return self._j(200, {"object": "list", "data": mine[::-1]})
            m = re.match(r"^/v1/chat/jobs/([^/]+)(/result)?$", u.path)
            job = jobs.get(m.group(1)) if m else None
            if not job or job["owner"] != owner:
                return self._j(404, {"error": {"message": "unknown job (it may have expired)"}})
            if m.group(2):
                if job["view"]["status"] != "done":
                    return self._j(409, {"error": {"message": "not finished"}})
                return self._j(200, job["result"])
            wait = float(urllib.parse.parse_qs(u.query).get("wait", ["0"])[0])
            if wait:
                job["done"].wait(min(wait, 30))
            return self._j(200, job["view"])

        def do_POST(self):
            owner = self._owner()
            if owner is None:
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = body["messages"][-1]["content"]
            jid = "chatjob_" + secrets.token_urlsafe(9).replace("-", "a")
            view = {"id": jid, "object": "chat.job", "status": "queued", "model": body["model"],
                    "created": int(time.time()), "mode": "background", "phase": "waiting"}
            job = {"owner": owner, "view": view, "done": threading.Event(), "body": body}
            jobs[jid] = job

            def finish():
                time.sleep(3.0 if "SLOW" in text else 0.2)
                if job["view"]["status"] == "cancelled":
                    return
                answer = ("x" * 150_000) if "LONG" in text else ("ECHO:" + text)
                job["result"] = {"object": "chat.completion", "model": body["model"],
                                 "choices": [{"index": 0, "finish_reason": "stop",
                                              "message": {"role": "assistant",
                                                          "content": answer,
                                                          "reasoning_content": "thinking..."}}],
                                 "usage": {"completion_tokens": 7}}
                view.update(status="done", finished=int(time.time()), usage={"completion_tokens": 7})
                view.pop("phase", None)
                job["done"].set()
            threading.Thread(target=finish, daemon=True).start()
            self._j(202, view)

        def do_DELETE(self):
            owner = self._owner()
            if owner is None:
                return
            jid = self.path.rsplit("/", 1)[-1]
            job = jobs.get(jid)
            if not job or job["owner"] != owner:
                return self._j(404, {"error": {"message": "unknown job"}})
            if job["view"]["status"] in ACTIVE:
                job["view"]["status"] = "cancelled"
                job["done"].set()
                return self._j(200, {"id": jid, "status": "cancelled"})
            del jobs[jid]
            return self._j(200, {"id": jid, "deleted": True})

    fake = Server(("127.0.0.1", 0), FakeRouter)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp(prefix="tasks-mcp-selftest-")
    os.environ.update(MTPLX_ROUTER_URL=f"http://127.0.0.1:{fake.server_address[1]}",
                      MTPLX_TASKS_PUBLIC_URL="https://host.example",
                      MTPLX_TASKS_SECRET=os.path.join(tmp, "secret"))
    srv = make_server(Config(), port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def req(method, path, body=None, headers=None, form=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        h = dict(headers or {})
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        try:
            obj = json.loads(raw) if raw else None
        except ValueError:
            obj = raw.decode("utf-8", "replace")
        return r.status, dict(r.getheaders()), obj

    n = [0]

    def rpc(token, method, params=None, path="/tasks/mcp"):
        n[0] += 1
        return req("POST", path, {"jsonrpc": "2.0", "id": n[0], "method": method,
                                  "params": params or {}},
                   {"Authorization": "Bearer " + token,
                    "Accept": "application/json, text/event-stream"})

    def tool(token, name, args):
        st, _, obj = rpc(token, "tools/call", {"name": name, "arguments": args})
        assert st == 200, (st, obj)
        res = obj["result"]
        return res["content"][0]["text"], res["isError"]

    checks = [0]

    def ok(cond, what):
        assert cond, what
        checks[0] += 1

    # health, info page, 401 + discovery
    st, _, obj = req("GET", "/health")
    ok(st == 200 and obj["status"] == "ok", "health")
    st, h, page = req("GET", "/tasks/")
    ok(st == 200 and "https://host.example/tasks/mcp" in page, "info page")
    st, h, obj = rpc("", "initialize")
    ok(st == 401 and 'resource_metadata="https://host.example/.well-known/oauth-protected-'
       'resource/tasks/mcp"' in h.get("WWW-Authenticate", ""), "401 points at PRM")
    st, h, obj = rpc("mtr_" + "z" * 32, "initialize")
    ok(st == 401 and 'error="invalid_token"' in h["WWW-Authenticate"], "unknown key is 401")
    for p in ("/.well-known/oauth-protected-resource/tasks/mcp",
              "/.well-known/oauth-protected-resource", "/tasks/.well-known/oauth-protected-resource"):
        st, _, prm = req("GET", p)
        ok(st == 200 and prm["resource"] == "https://host.example/tasks/mcp"
           and prm["authorization_servers"] == ["https://host.example"], f"PRM at {p}")
    st, _, asm = req("GET", "/.well-known/oauth-authorization-server")
    ok(st == 200 and asm["issuer"] == "https://host.example"
       and asm["token_endpoint"] == "https://host.example/tasks/oauth/token"
       and asm["code_challenge_methods_supported"] == ["S256"], "AS metadata")

    # MCP with a raw key
    st, _, obj = rpc(good, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "t", "version": "1"}})
    ok(st == 200 and obj["result"]["protocolVersion"] == "2025-06-18"
       and "tools" in obj["result"]["capabilities"], "initialize")
    st, _, obj = rpc(good, "initialize", {"protocolVersion": "1999-01-01"})
    ok(obj["result"]["protocolVersion"] == PROTOCOLS[0], "unknown protocol -> latest")
    st, _, obj = req("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"Authorization": "Bearer " + good})
    ok(st == 202 and obj is None, "notification -> 202")
    st, _, obj = rpc(good, "tools/list")
    tools = {t["name"]: t for t in obj["result"]["tools"]}
    ok(set(tools) == {"delegate_task", "check_task", "cancel_task", "list_tasks"}, "tools/list")
    ok(tools["delegate_task"]["inputSchema"]["properties"]["model"]["enum"]
       == ["mtplx-qwen4-35b-a3b"], "model enum follows the key")
    st, _, obj = rpc(good, "nope/nope")
    ok(obj["error"]["code"] == -32601, "unknown method")
    st, _, obj = rpc(good, "tools/call", {"name": "nope", "arguments": {}})
    ok(obj["error"]["code"] == -32602, "unknown tool")
    st, _, obj = req("GET", "/tasks/mcp", headers={"Authorization": "Bearer " + good})
    ok(st == 405, "GET /mcp is 405 (no SSE stream)")
    st, _, obj = req("OPTIONS", "/tasks/mcp")
    ok(st == 204, "CORS preflight")

    # the tools
    text, err = tool(good, "delegate_task", {"task": "say hi", "context": "CTX", "wait_seconds": 10})
    ok(not err and text.startswith("ECHO:say hi") and "<context>\nCTX\n</context>" in text
       and "mtplx-qwen4-35b-a3b" in text and "7 output tokens" in text, "delegate + answer")
    body = list(jobs.values())[-1]["body"]
    ok(body["messages"][0]["content"] == DEFAULT_SYSTEM and body["max_tokens"] == 16384,
       "default system prompt and max_tokens")
    text, err = tool(good, "delegate_task", {"task": "x", "model": "mtplx-qwen4-35b-a3b-openuncensored"})
    ok(err and "not available to your key" in text, "model outside the key's classes")
    text, err = tool(good, "delegate_task", {"task": "   "})
    ok(err and "`task` is required" in text, "empty task")
    text, err = tool(good, "delegate_task", {"task": "SLOW one", "wait_seconds": 0})
    jid = re.search(r"(chatjob_\S+?) is not finished", text).group(1)
    ok(not err and "check_task" in text, "slow task returns an id")
    text, err = tool(good, "check_task", {"task_id": jid, "wait_seconds": 10, "include_reasoning": True})
    ok(not err and "<reasoning>\nthinking...\n</reasoning>" in text and "ECHO:SLOW one" in text,
       "check_task collects, with reasoning")
    text, err = tool(other, "check_task", {"task_id": jid, "wait_seconds": 0})
    ok(err and "not found" in text, "another key cannot read it")
    text, err = tool(good, "delegate_task", {"task": "LONG", "wait_seconds": 10})
    ljid = re.search(r'task_id="(chatjob_[^"]+)" and offset=60000', text).group(1)
    ok(not err and text.count("x") >= PAGE_CHARS, "long answer, page 1")
    text, err = tool(good, "check_task", {"task_id": ljid, "offset": 120000, "wait_seconds": 0})
    ok(not err and "offset=" not in text and text.count("x") >= 30000, "last page")
    text, err = tool(good, "check_task", {"task_id": "../etc"})
    ok(err and "task id like" in text, "task id validated")
    text, err = tool(good, "delegate_task", {"task": "SLOW cancel me", "wait_seconds": 0})
    cjid = re.search(r"(chatjob_\S+?) is not finished", text).group(1)
    text, err = tool(good, "cancel_task", {"task_id": cjid})
    ok(not err and "cancelled" in text, "cancel running")
    text, err = tool(good, "cancel_task", {"task_id": ljid})
    ok(not err and "deleted" in text, "delete finished")
    text, err = tool(good, "list_tasks", {"limit": 5})
    ok(not err and jid in text and "· done ·" in text, "list_tasks")

    # OAuth: register, authorize, token, refresh, then MCP with the token
    redirect = "https://claude.ai/api/mcp/auth_callback"
    st, _, reg = req("POST", "/tasks/oauth/register", {"client_name": "Claude",
                                                       "redirect_uris": [redirect],
                                                       "token_endpoint_auth_method": "none"})
    ok(st == 201 and reg["client_id"].startswith("mtc_") and "client_secret" not in reg,
       "register public client")
    st, _, bad = req("POST", "/tasks/oauth/register", {"redirect_uris": ["javascript:alert(1)"]})
    ok(st == 400 and bad["error"] == "invalid_redirect_uri", "bad redirect refused")
    verifier = secrets.token_urlsafe(48)
    challenge = b64u(hashlib.sha256(verifier.encode()).digest())
    auth = {"response_type": "code", "client_id": reg["client_id"], "redirect_uri": redirect,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "st8",
            "scope": "tasks", "resource": "https://host.example/tasks/mcp"}
    st, h, page = req("GET", "/tasks/oauth/authorize?" + urllib.parse.urlencode(auth))
    ok(st == 200 and "Claude" in page and "claude.ai" in page and "frame-ancestors 'none'"
       in h.get("Content-Security-Policy", ""), "consent page")
    st, _, page = req("GET", "/tasks/oauth/authorize?" + urllib.parse.urlencode(
        dict(auth, redirect_uri="https://evil.example/cb")))
    ok(st == 400 and "not valid" in page, "mismatched redirect shows an error, no redirect")
    st, h, _ = req("GET", "/tasks/oauth/authorize?" + urllib.parse.urlencode(
        dict(auth, code_challenge_method="plain")))
    ok(st == 302 and "error=invalid_request" in h["Location"], "PKCE S256 required")
    st, _, page = req("POST", "/tasks/oauth/authorize", form=dict(auth, key="mtr_" + "w" * 32,
                                                                   action="connect"))
    ok(st == 200 and "not accepted" in page, "wrong key re-asks")
    st, h, _ = req("POST", "/tasks/oauth/authorize", form=dict(auth, action="cancel"))
    ok(st == 302 and "error=access_denied" in h["Location"] and "state=st8" in h["Location"],
       "cancel -> access_denied")
    st, h, _ = req("POST", "/tasks/oauth/authorize", form=dict(auth, key=good, action="connect"))
    loc = urllib.parse.urlsplit(h.get("Location", ""))
    q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
    ok(st == 302 and loc.netloc == "claude.ai" and q.get("state") == "st8"
       and q.get("iss") == "https://host.example" and q["code"].startswith("mtac_"), "code issued")
    tok_form = {"grant_type": "authorization_code", "code": q["code"], "redirect_uri": redirect,
                "client_id": reg["client_id"], "code_verifier": "wrong" + verifier}
    st, _, obj = req("POST", "/tasks/oauth/token", form=tok_form)
    ok(st == 400 and obj["error"] == "invalid_grant", "PKCE mismatch refused")
    st, _, tok = req("POST", "/tasks/oauth/token", form=dict(tok_form, code_verifier=verifier))
    ok(st == 200 and tok["access_token"].startswith("mtat_") and tok["token_type"] == "Bearer"
       and good not in json.dumps(tok), "token issued, key not visible")
    st, _, obj = req("POST", "/tasks/oauth/token", form=dict(tok_form, code_verifier=verifier))
    ok(st == 400 and "already used" in obj["error_description"], "code is single-use")
    st, _, obj = rpc(tok["access_token"], "tools/list")
    ok(st == 200 and len(obj["result"]["tools"]) == 4, "MCP with the access token")
    text, err = tool(tok["access_token"], "delegate_task", {"task": "via oauth", "wait_seconds": 10})
    ok(not err and "ECHO:via oauth" in text, "task via the access token")
    forged = tok["access_token"][:-4] + ("AAAA" if not tok["access_token"].endswith("AAAA") else "BBBB")
    st, _, _ = rpc(forged, "tools/list")
    ok(st == 401, "tampered token refused")
    st, _, obj = rpc(q["code"], "tools/list")
    ok(st == 401, "a code is not a token")
    st, _, tok2 = req("POST", "/tasks/oauth/token", form={
        "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
        "client_id": reg["client_id"]})
    ok(st == 200 and tok2["access_token"] != tok["access_token"], "refresh")
    st, _, reg2 = req("POST", "/tasks/oauth/register", {"redirect_uris": [redirect],
                                                        "token_endpoint_auth_method":
                                                            "client_secret_basic"})
    ok(st == 201 and reg2.get("client_secret"), "confidential client gets a secret")
    st, _, obj = req("POST", "/tasks/oauth/token", form={
        "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
        "client_id": reg2["client_id"]})
    ok(st == 401 and obj["error"] == "invalid_client", "secret required for that client")
    basic = base64.b64encode(f"{reg2['client_id']}:{reg2['client_secret']}".encode()).decode()
    st, _, obj = req("POST", "/tasks/oauth/token", form={
        "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]},
        headers={"Authorization": "Basic " + basic})
    ok(st == 400 and obj["error"] == "invalid_grant", "refresh token bound to its client")
    loop_reg = req("POST", "/tasks/oauth/register",
                   {"redirect_uris": ["http://localhost:3118/callback"]})[2]
    st, _, page = req("GET", "/tasks/oauth/authorize?" + urllib.parse.urlencode(dict(
        auth, client_id=loop_reg["client_id"], redirect_uri="http://localhost:49152/callback")))
    ok(st == 200 and "this computer" in page, "loopback redirect, any port")

    fake.shutdown()
    srv.shutdown()
    print(f"selftest ok: {checks[0]} checks")


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="mtplx task server (MCP)")
    ap.add_argument("command", nargs="?", default="serve", choices=("serve", "selftest"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "selftest":
        logging.getLogger().setLevel(logging.WARNING)
        selftest()
        return
    cfg = Config()
    srv = make_server(cfg)
    log.info("mtplx task server %s on 127.0.0.1:%d, public %s, router %s",
             VERSION, cfg.port, cfg.resource, cfg.router)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
