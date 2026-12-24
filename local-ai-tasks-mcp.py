#!/usr/bin/env python3
"""Local AI task server: other AI agents hand text tasks to this host's models over MCP.

Claude (claude.ai, Claude Desktop, Claude Code), Codex, OpenCode and any other
MCP client connect to https://<host>/tasks/mcp and get five tools:

  delegate_task  start a task; waits up to ~45 s for the result, else returns an id
  check_task     wait for / collect a task's result (long answers page by offset)
  get_task_file  read a file an agent task left in its folder
  cancel_task    stop a running task, or delete a finished one now
  list_tasks     your recent tasks

Two modes:
  * agent (default): a real OpenCode agent on the host's models, with OpenCode's
    tools (shell, files, web fetch/search), in a throwaway folder inside a macOS
    sandbox. local_ai_agent.py runs it: the sandbox, the gateway that swaps a task
    token for the caller's key and filters internet access, sealing at the end.
  * text: one background chat job on the router (local_ai_chatjobs.py): no tools.
Either way the task survives the caller disconnecting, and its request and
result are sealed to the caller's key when it finishes and deleted 48 h later.

This server stores nothing: no task text, no keys, no token list.

Sign-in, two ways; both end with the caller's own router key:
  * Header: ``Authorization: Bearer mtr_...`` (Claude Code, Codex, OpenCode...).
  * OAuth 2.1, for claude.ai / Claude Desktop custom connectors and any client
    that prefers it: dynamic client registration, authorization code + PKCE
    (S256 only), refresh tokens. The sign-in page asks for the router key once.
    Client ids, codes and tokens are sealed blobs (AES-256-GCM, key derived
    from ~/.local_ai/tasks-mcp.secret), so they are opaque to the client and need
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

Run:  /usr/bin/python3 local-ai-tasks-mcp.py            (launchd com.anlanglu.local-ai-tasks-mcp)
      /usr/bin/python3 local-ai-tasks-mcp.py selftest   (fake router, loopback only)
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
import mimetypes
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

import local_ai_agent
import local_ai_connect

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - checked at start-up
    AESGCM = None

log = logging.getLogger("tasks-mcp")

VERSION = "2026.12.07"
HOME = Path.home()
MT = HOME / ".local_ai"
MOUNT = "/tasks"                       # the Funnel path; stripped before requests arrive
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SCOPE = "tasks"
ACTIVE = ("queued", "running")
JOB_ID_RE = re.compile(r"^chatjob_[A-Za-z0-9_-]{4,64}$")
KEY_RE = re.compile(r"^mtr_[A-Za-z0-9_-]{8,128}$")
# Default model: qwen48 (owner, 2026-12-14: "make qwen48 default"), else qwen4ou8. The 6-bit
# packs were retired that day.
PREFERRED = ("local-ai-qwen4-35b-a3b-8bit", "local-ai-qwen4-35b-a3b-openuncensored-8bit")
DEFAULT_WAIT_S = 45        # under Codex's 60 s default tool timeout
MAX_WAIT_S = 120
PAGE_CHARS = 60_000        # ~15k tokens: under Claude Code's 25k-token tool output cap
MAX_BINARY = 5 << 20      # largest non-text file get_task_file returns (base64)
# Images an agent made are attached to its result, so a client sees them even if its
# cached tool list predates get_task_file.
INLINE_IMAGES, INLINE_IMAGE_MAX = 4, 3 << 20
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_BODY = 28 * 1024 * 1024        # 20 MB of files as base64 JSON (review Q7: it was 12)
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
    "Hands tasks to an AI agent that runs on the Local AI host's own models. In agent mode (the "
    "default) it is a full OpenCode agent in a sandbox on the host: a shell (python, git, curl, "
    "pip), its own scratch folder, web fetch and web search. It cannot see your files or this "
    "conversation: put what it needs in `task`, `context` and `files`. Text mode is one model "
    "reply without tools. Tasks run in the background, so delegate_task may return a task id "
    "instead of the result; then call check_task with that id (do other work in between). Files "
    "the agent makes come back with get_task_file. Results are kept 48 hours; list_tasks finds "
    "ids you lost.")


def public_url() -> str:
    """This host's public URL; setup/newhost.py writes ~/.local_ai/public-url on a new host."""
    try:
        u = (MT / "public-url").read_text().strip().rstrip("/")
        if u.startswith("https://"):
            return u
    except OSError:
        pass
    return "https://mtplx-host.taild96075.ts.net"


class Config:
    def __init__(self) -> None:
        self.port = int(os.environ.get("LOCAL_AI_TASKS_PORT", "8202"))
        self.router = os.environ.get("LOCAL_AI_ROUTER_URL", "http://127.0.0.1:8100").rstrip("/")
        self.public = os.environ.get("LOCAL_AI_TASKS_PUBLIC_URL", public_url()).rstrip("/")
        self.secret_file = Path(os.environ.get("LOCAL_AI_TASKS_SECRET",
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
    """A tool-level failure, returned to the caller as an isError result (the web API
    answers with `status`)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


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

    def catalog(self) -> dict:
        """model id -> {prefix, display, context}, from the router's public catalogue
        (cached 10 min). The prefix is the provider path agent tasks need."""
        now = time.time()
        if self.names[0] > now:
            return self.names[1]
        cat = {}
        try:
            status, obj = self.router.call("GET", "/router/models", timeout=5)
            if status == 200:
                for p in obj.get("providers") or []:
                    if isinstance(p, dict) and p.get("id"):
                        cat[p["id"]] = {"prefix": p.get("prefix") or "",
                                        "display": p.get("display") or p["id"],
                                        "context": p.get("context_length") or 0,
                                        "vision": p.get("vision", True) is not False,
                                        "fast_lane": bool(p.get("fast_lane"))}
        except RouterDown:
            pass
        if cat:
            self.names = (now + 600, cat)
        return cat

    def display_names(self) -> dict:
        return {k: v["display"] for k, v in self.catalog().items()}

    def comfy_ok(self, key: str) -> bool:
        """Whether this key may use the host's ComfyUI kit: an authenticated probe of the
        kit server (401/403 = no; down = no), cached 60 s."""
        h = "comfy:" + hashlib.sha256(key.encode()).hexdigest()
        now = time.time()
        with self.lock:
            hit = self.cache.get(h)
            if hit and hit[0] > now:
                return hit[1]
        ok = False
        try:
            st, _ = Router(local_ai_agent.COMFY_URL).call("GET", "/v1/jobs", key, timeout=5)
            ok = st == 200
        except RouterDown:
            pass
        with self.lock:
            self.cache[h] = (now + KEY_CACHE_S, ok)
        return ok


def current_id(model, ids: list):
    """A model id from before the rename (2026-12-23, mtplx-... -> local-ai-...) as its new name,
    when the key may use that: older chat pages, home bases and MCP clients still send old ids."""
    if isinstance(model, str) and model.startswith("mtplx-") and model not in ids:
        new = "local-ai-" + model[len("mtplx-"):]
        if new in ids:
            return new
    return model


def default_model(ids: list) -> str:
    for m in PREFERRED:
        if m in ids:
            return m
    return ids[0] if ids else ""


# ---------------------------------------------------------------- the tools

def agent_tools_text(comfy: bool, connections: tuple = ()) -> str:
    """What the host's agent can do, for the caller's key (shown in delegate_task)."""
    base = ("a shell (zsh, python3, git, curl, pip), reading and writing files in its own "
            "folder, web fetch, web search and subagents")
    if comfy:
        base += (", plus the host's ComfyUI kit: image generation and editing, upscaling, "
                 "video and audio workflows, whose results it saves as files in its folder")
    if connections:
        word = {"full": "full access", "read": "read-only", "none": "off"}
        parts = []
        for c in connections:
            ma = c.get("model_access") or {}
            extra = "; ".join(f"{word.get(v, v)} with {m}" for m, v in sorted(ma.items())
                              if v != c["access"])
            parts.append(f"{c['name']} ({word.get(c['access'], c['access'])}"
                         + (f"; {extra}" if extra else "") + ")")
        base += f", plus the MCP servers you connected in the web chat: {'; '.join(parts)}"
    if not comfy:
        return base + ". (The host's ComfyUI workflows are not available to your key.)"
    return base


def fast_lane_text(ids: list, cat: dict) -> str:
    """The sentence that tells a caller when to pick the fast-lane model."""
    fast = [i for i in ids if (cat.get(i) or {}).get("fast_lane")]
    if not fast:
        return ""
    text_only = all((cat.get(i) or {}).get("vision") is False for i in fast)
    return (f" {' and '.join(fast)} is the fast lane: a small model the host keeps loaded and "
            "lets skip the queue, so it starts within seconds even when the host is busy. Pick "
            "it for quick, simple jobs (short answers, summaries, rewording, simple lookups and "
            "scripts) or when a reply is needed now; it is weaker than the default at hard "
            "reasoning, coding and long agent work"
            + (", and it reads text only (no images)." if text_only else "."))


def tool_defs(app: "App", models: list, key: str = "") -> list:
    ids = [m["id"] for m in models]
    names = app.keys.display_names()
    lines = []
    for m in models:
        ctx = m.get("context_length")
        lines.append(f"{m['id']} ({names.get(m['id'], m['id'])}"
                     + (f", {int(ctx) // 1024}k context" if ctx else "") + ")")
    model_prop: dict = {"type": "string",
                        "description": ("Host model to use. Leave it unset unless the task "
                                        "needs a specific model: the default is usually the "
                                        "one already loaded, and another model may need "
                                        "minutes to load when the host is busy. Default: "
                                        f"{default_model(ids) or 'none available'}. "
                                        "Available to your key: " + "; ".join(lines) + "."
                                        + fast_lane_text(ids, app.keys.catalog()))}
    if ids:
        model_prop["enum"] = ids
    agent_why = app.agents.available()
    tools_text = agent_tools_text(bool(key) and not agent_why and app.keys.comfy_ok(key),
                                  tuple(app.connect.connected(key)) if key and not agent_why else ())
    mode_prop = {"type": "string", "enum": ["agent", "text"],
                 "description": ("agent (default): a full OpenCode agent with a shell, files and the "
                                 "web. text: one model reply, no tools; faster for pure writing.")}
    if agent_why:
        mode_prop["description"] = ("Agent mode is unavailable on this host right now ("
                                    + agent_why + "), so the default is text.")
    wait_prop = {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_S,
                 "description": (f"Seconds to wait for the result before returning the task id "
                                 f"instead (default {DEFAULT_WAIT_S}). Keep it below your "
                                 "client's tool timeout.")}
    reasoning_prop = {"type": "boolean",
                      "description": "Text mode: also return the model's reasoning (default false)."}
    task_id_prop = {"type": "string", "description": "The task id (agent_... or chatjob_...)."}
    return [
        {
            "name": "delegate_task",
            "title": "Delegate a task to the Local AI host",
            "description": (
                "Hand a task to an AI agent that runs on the Local AI host's own models, and get its "
                "result. In agent mode (the default) it is a full OpenCode agent in a sandbox on "
                f"the host. Its tools for your key: {tools_text}. It returns its final answer plus "
                "any files it made (read them with get_task_file). It cannot "
                "see your files or this conversation, so put everything it needs in `task`, "
                "`context` and `files`. Text mode is one model reply with no tools. Tasks run in "
                "the background: if one is not done within wait_seconds you get a task id to "
                "collect later with check_task. You can delegate many agent tasks at once: two run "
                "at a time per key and the rest wait in the host's queue (people's live chats go "
                "first), so send them all and collect them with check_task."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task": {"type": "string",
                             "description": ("What the agent should do, written as complete "
                                             "instructions for someone who has seen nothing of "
                                             "your conversation. Say what result you want back.")},
                    "mode": mode_prop,
                    "context": {"type": "string",
                                "description": ("Material the task needs: code, documents, logs, "
                                                "data. In agent mode it is saved as CONTEXT.md in "
                                                "the agent's folder.")},
                    "files": {"type": "array", "maxItems": 500,
                              "description": ("Agent mode: files to place in the agent's folder "
                                              "before it starts (20 MB in all, counted after base64 is decoded)."),
                              "items": {"type": "object", "required": ["path", "content"],
                                        "properties": {
                                            "path": {"type": "string",
                                                     "description": "Relative path, e.g. src/app.py"},
                                            "content": {"type": "string",
                                                        "description": "The file's text (or base64)."},
                                            "encoding": {"type": "string",
                                                         "enum": ["utf-8", "base64"]}}}},
                    "system": {"type": "string",
                               "description": ("Optional extra instructions: role, tone, output "
                                               "format.")},
                    "model": model_prop,
                    "files_from": {"type": "string",
                                   "description": ("Agent mode: an earlier agent task id "
                                                   "(agent_...) whose result files the new "
                                                   "task starts with, for follow-ups such as "
                                                   "'now make the picture bluer'.")},
                    "max_minutes": {"type": "integer", "minimum": 1,
                                    "maximum": local_ai_agent.MAX_MINUTES,
                                    "description": ("Agent mode: time limit in minutes (default "
                                                    f"{local_ai_agent.DEFAULT_MINUTES}).")},
                    "max_output_tokens": {"type": "integer", "minimum": 256,
                                          "description": ("Text mode: cap on the reply, including "
                                                          "reasoning (default: the model's "
                                                          "maximum, usually 16384).")},
                    "temperature": {"type": "number", "minimum": 0, "maximum": 2,
                                    "description": "Text mode only."},
                    "wait_seconds": wait_prop,
                    "include_reasoning": reasoning_prop,
                },
                "required": ["task"],
            },
            "annotations": {"title": "Delegate a task to the Local AI host", "readOnlyHint": False,
                            "destructiveHint": False, "idempotentHint": False,
                            "openWorldHint": True},
        },
        {
            "name": "check_task",
            "title": "Check a delegated task",
            "description": ("Wait for a task started with delegate_task and return its result, "
                            "or its progress (steps, tool calls) if it is still running. Long "
                            "answers come in pages: pass the offset it gives you."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": task_id_prop,
                    "wait_seconds": wait_prop,
                    "include_reasoning": reasoning_prop,
                    "include_earlier": {"type": "boolean",
                                        "description": ("Agent mode: also return the text of the "
                                                        "agent's messages before its final one "
                                                        "(it may have written part of its answer "
                                                        "there, between tool calls).")},
                    "offset": {"type": "integer", "minimum": 0,
                               "description": "Start the answer at this character (paging)."},
                },
                "required": ["task_id"],
            },
            "annotations": {"title": "Check a delegated task", "readOnlyHint": True,
                            "openWorldHint": False},
        },
        {
            "name": "get_task_file",
            "title": "Get a file an agent task made",
            "description": ("Read one file from a finished agent task's folder. The task's "
                            "result lists the files. Text comes back as text (long files in "
                            "pages), images as images, anything else as base64."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": task_id_prop,
                    "path": {"type": "string", "description": "The file's path, as listed."},
                    "offset": {"type": "integer", "minimum": 0,
                               "description": "Text files: start at this character (paging)."},
                },
                "required": ["task_id", "path"],
            },
            "annotations": {"title": "Get a file an agent task made", "readOnlyHint": True,
                            "openWorldHint": False},
        },
        {
            "name": "cancel_task",
            "title": "Cancel or delete a task",
            "description": ("Stop a running task, or delete a finished task and its stored "
                            "result and files now instead of after 48 hours."),
            "inputSchema": {"type": "object", "properties": {"task_id": task_id_prop},
                            "required": ["task_id"]},
            "annotations": {"title": "Cancel or delete a task", "readOnlyHint": False,
                            "destructiveHint": True, "idempotentHint": True,
                            "openWorldHint": False},
        },
        {
            "name": "list_tasks",
            "title": "List your tasks",
            "description": ("Your recent tasks on the Local AI host, newest first: id, mode, "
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
    if not (JOB_ID_RE.match(jid) or local_ai_agent.ID_RE.match(jid)):
        raise ToolError("`task_id` must be a task id like agent_... or chatjob_... "
                        "(list_tasks shows your recent ones)")
    return jid


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return str(n)


def _page(text: str, offset: int, jid: str, tool: str = "check_task", extra: str = "") -> str:
    page = text[offset:offset + PAGE_CHARS]
    if not page:
        return f"[No text at offset {offset}: it is {len(text):,} characters long.]"
    rest = len(text) - (offset + PAGE_CHARS)
    if rest > 0:
        page += (f"\n[It continues: {rest:,} more characters. Call {tool} with "
                 f'task_id="{jid}"{extra} and offset={offset + PAGE_CHARS}.]')
    return page


class Tools:
    def __init__(self, app: "App"):
        self.app = app

    def call(self, name: str, key: str, models: list, args: dict):
        """A tool's result: text, or a dict with MCP `content` (and `isError`)."""
        fn = {"delegate_task": self.delegate, "check_task": self.check,
              "cancel_task": self.cancel, "list_tasks": self.listing,
              "get_task_file": self.get_file}.get(name)
        if fn is None:
            raise RpcError(-32602, f"unknown tool: {name}")
        return fn(key, models, args)

    # -- delegate_task --------------------------------------------------------

    def delegate(self, key: str, models: list, args: dict):
        task = args.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ToolError("`task` is required: the instructions for the host's agent")
        context = args.get("context") or ""
        system = args.get("system") or ""
        if not isinstance(context, str) or not isinstance(system, str):
            raise ToolError("`context` and `system` must be text")
        mode = args.get("mode") or ("text" if self.app.agents.available() else "agent")
        if mode not in ("agent", "text"):
            raise ToolError("`mode` must be agent or text")
        ids = [m["id"] for m in models]
        if not ids:
            raise ToolError("Your key may not use any chat model on this host.")
        model = current_id(args.get("model"), ids) or default_model(ids)
        if model not in ids:
            raise ToolError(f"Model {model!r} is not available to your key. "
                            f"Choose one of: {', '.join(ids)}")
        spec = next(m for m in models if m["id"] == model)
        wait = _int_arg(args, "wait_seconds", DEFAULT_WAIT_S, 0, MAX_WAIT_S)
        if mode == "agent":
            t = self.start_agent(key, models, args)
            return self._collect_agent(key, t.id, wait, 0)
        cap = int(spec.get("max_output_tokens") or 16384)
        max_out = _int_arg(args, "max_output_tokens", cap, 256, cap)
        user = task.strip()
        if context.strip():
            user += "\n\n<context>\n" + context + "\n</context>"
        body = {"model": model, "max_tokens": max_out,
                "messages": [{"role": "system", "content": system or DEFAULT_SYSTEM},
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
        log.info("text task %s submitted by %s (%s, %d chars)", jid, who(key), model, len(user))
        return self._collect(key, jid, wait, bool(args.get("include_reasoning")), 0)

    def start_agent(self, key: str, models: list, args: dict, audience: str = "agent"):
        """Validate an agent request and start it (delegate_task and the web chat's API)."""
        why = self.app.agents.available()
        if why:
            raise ToolError(f"Agent mode is unavailable on this host right now ({why}). "
                            'Use mode="text" for a plain model reply.', 503)
        task = args.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ToolError("`task` is required: the instructions for the host's agent")
        context, system = args.get("context") or "", args.get("system") or ""
        if not isinstance(context, str) or not isinstance(system, str):
            raise ToolError("`context` and `system` must be text")
        ids = [m["id"] for m in models]
        if not ids:
            raise ToolError("Your key may not use any chat model on this host.", 403)
        model = current_id(args.get("model"), ids) or default_model(ids)
        if model not in ids:
            raise ToolError(f"Model {model!r} is not available to your key. "
                            f"Choose one of: {', '.join(ids)}", 403)
        spec = next(m for m in models if m["id"] == model)
        files = args.get("files") or []
        if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
            raise ToolError("`files` must be a list of {path, content} objects")
        inherit = list(args.get("inherit") or [])
        if args.get("files_from"):
            inherit.insert(0, args["files_from"])
        if not all(isinstance(i, str) and local_ai_agent.ID_RE.match(i) for i in inherit):
            raise ToolError("`files_from` must be an agent task id (agent_...)")
        cat = self.app.keys.catalog().get(model) or {}
        if not cat.get("prefix"):
            raise ToolError(f"The host's model list has no provider for {model}; try again.", 503)
        minutes = _int_arg(args, "max_minutes", local_ai_agent.DEFAULT_MINUTES, 1,
                           local_ai_agent.MAX_MINUTES)
        text = task.strip()
        if system.strip():
            text = "Instructions from the caller:\n" + system.strip() + "\n\n" + text
        ctx_len = int(spec.get("context_length") or cat.get("context") or 131072)
        try:
            t = self.app.agents.start(key, text, context, files, model, cat["prefix"], ctx_len,
                                      minutes, comfy=self.app.keys.comfy_ok(key),
                                      inherit=inherit, session=str(args.get("session") or ""),
                                      audience=audience,
                                      connections=self.app.connect.connected(key, model),
                                      vision=cat.get("vision", True),
                                      sched=args.get("schedules") if audience == "person" else None)
        except local_ai_agent.AgentError as exc:
            raise ToolError("The host did not start the agent task: " + exc.message, exc.status)
        log.info("agent task %s submitted by %s (%s, %s, %d files, %d inherited)", t.id, who(key),
                 model, audience, len(files), len(inherit))
        return t

    # -- agent results ------------------------------------------------------------

    def _collect_agent(self, key: str, tid: str, wait: int, offset: int, earlier: bool = False):
        try:
            v = self.app.agents.wait(tid, key, wait)
        except local_ai_agent.AgentError as exc:
            raise ToolError(f"Task {tid}: {exc.message}")
        if v.get("status") in local_ai_agent.PENDING:
            return self._agent_progress(tid, v)
        try:
            res = self.app.agents.result(tid, key)
        except local_ai_agent.AgentError as exc:
            raise ToolError(f"Task {tid} {v.get('status')}: {exc.message}")
        return self._agent_answer(key, tid, v, res, offset, earlier)

    @staticmethod
    def _agent_progress(tid: str, v: dict) -> str:
        if v.get("status") == "queued":
            return (f"Agent task {tid} is waiting in the host's queue (place {v.get('position') or '?'}, for "
                    f"{fmt_dur(v.get('waiting_s') or 0)}). It starts when one of your "
                    f"{local_ai_agent.MAX_DELEGATED_PER_OWNER} agent slots is free and no one's live chat is "
                    "waiting for the host; its time limit starts then.\n"
                    f'Call check_task with task_id="{tid}" later to collect the result; each call waits up '
                    f"to {DEFAULT_WAIT_S}s. You can do other work, or delegate more tasks, meanwhile.")
        if v.get("status") == "starting":
            where = "starting up"
        else:
            where = (f"working: {v.get('steps', 0)} steps and {v.get('tool_calls', 0)} tool "
                     "calls so far" + (f", last: {v['last_tool']}" if v.get("last_tool") else ""))
        return (f"Agent task {tid} is still {where} (running for "
                f"{fmt_dur(time.time() - (v.get('started') or v.get('created') or time.time()))}).\n"
                f'Call check_task with task_id="{tid}" to collect the result; each call waits up '
                f"to {DEFAULT_WAIT_S}s. You can do other work in the meantime.")

    def _agent_answer(self, key: str, tid: str, v: dict, res: dict, offset: int,
                      with_earlier: bool = False) -> dict:
        status = res.get("status") or v.get("status")
        answer = (res.get("answer") or "").strip()
        earlier = [e for e in res.get("earlier") or [] if isinstance(e, str) and e.strip()]
        head = ""
        if status != "done":
            head = (f"[Agent task {tid} {status}"
                    + (f": {res['error']}" if res.get("error") else "")
                    + (". What it had so far:]\n\n" if answer else ".]\n"))
        text = head + (answer or ("[The agent gave no final message.]" if status == "done" else ""))
        if with_earlier and earlier:
            text = ("[The agent's earlier messages, in order:]\n\n" + "\n\n---\n\n".join(earlier)
                    + "\n\n[Its final message:]\n\n" + text)
        parts = [_page(text, offset, tid)]
        if earlier and not with_earlier and offset == 0:
            n = sum(len(e) for e in earlier)
            parts.append(f"\n\n(The agent also wrote {len(earlier)} earlier message"
                         f"{'s' if len(earlier) != 1 else ''} ({n:,} characters) between its tool "
                         f"calls. If the answer above looks cut short, call check_task with "
                         f'task_id="{tid}" and include_earlier=true.)')
        files = res.get("files") or []
        # a repository the agent cloned: its own files are not results (review T2)
        repos = {str(f.get("path") or "").split("/.git/", 1)[0] for f in files
                 if "/.git/" in str(f.get("path") or "")}
        in_repo = lambda p: any(p.startswith(r + "/") for r in repos)    # noqa: E731
        images, image_names = [], []
        if offset == 0 and status == "done":
            for f in files:
                p = str(f.get("path") or "")
                if (len(images) >= INLINE_IMAGES or not p.lower().endswith(IMAGE_EXTS)
                        or int(f.get("size") or 0) > INLINE_IMAGE_MAX
                        or f.get("new") is False          # carried over from an earlier task
                        or in_repo(p) or p.startswith(".git/")):
                    continue
                try:
                    data = self.app.agents.read_file(tid, key, p)
                except local_ai_agent.AgentError:
                    continue
                images.append({"type": "image", "data": base64.b64encode(data).decode(),
                               "mimeType": mimetypes.guess_type(p)[0] or "image/png"})
                image_names.append(p)
        if files and offset == 0:
            # git's own files in a cloned repo are one line each repo, not a page of hooks
            git_n: dict = {}
            listed = []
            for f in files:
                p = str(f.get("path") or "")
                root = p.split("/.git/", 1)[0] + "/.git/" if "/.git/" in p else (".git/" if p.startswith(".git/") else "")
                if root:
                    if root not in git_n:
                        listed.append({"path": root, "_git": True})
                    git_n[root] = git_n.get(root, 0) + 1
                else:
                    listed.append(f)
            shown = listed[:60]
            parts.append("\n\nFiles in its folder (read them with get_task_file; if you have no "
                         "such tool, reconnect to this server to refresh its tool list):\n" + "\n".join(
                (f"- {f['path']} ({git_n[f['path']]} file{'s' if git_n[f['path']] != 1 else ''}: git's own, "
                 "from a cloned repository)"
                 if f.get("_git") else f"- {f['path']} ({fmt_size(int(f.get('size') or 0))})")
                for f in shown)
                + (f"\n- ... and {len(listed) - 60} more" if len(listed) > 60 else ""))
        if image_names:
            parts.append("\n\nAttached below: " + ", ".join(image_names) + ".")
        if res.get("skipped_files") and offset == 0:
            parts.append(f"\n({len(res['skipped_files'])} large files were not kept: past the "
                         f"{local_ai_agent.MAX_SEALED_FILES_BYTES >> 20} MB limit.)")
        counts: dict = {}
        for x in res.get("tools") or []:
            counts[x.get("tool")] = counts.get(x.get("tool"), 0) + 1
        meta = [f"agent task {tid}", str(v.get("model") or "")]
        if res.get("steps"):
            meta.append(f"{res['steps']} steps")
        if counts:
            meta.append("tools: " + ", ".join(f"{k} ×{n}" for k, n in
                                              sorted(counts.items(), key=lambda kv: -kv[1])))
        out_tok = (res.get("tokens") or {}).get("output")
        if out_tok:
            meta.append(f"{out_tok:,} output tokens")
        if v.get("finished") and (v.get("started") or v.get("created")):
            # from its start: time spent waiting in the queue is not its own (review T3)
            meta.append(f"took {fmt_dur(v['finished'] - (v.get('started') or v['created']))}")
            if v.get("started") and v.get("created") and v["started"] - v["created"] >= 60:
                meta.append(f"after {fmt_dur(v['started'] - v['created'])} in the queue")
        parts.append("\n\n— " + " · ".join(m for m in meta if m))
        return {"content": [{"type": "text", "text": "".join(parts)}] + images,
                "isError": status == "failed"}

    # -- check_task / cancel_task / list_tasks / get_task_file ---------------------

    def check(self, key: str, models: list, args: dict):
        jid = _job_id(args)
        wait = _int_arg(args, "wait_seconds", DEFAULT_WAIT_S, 0, MAX_WAIT_S)
        offset = _int_arg(args, "offset", 0, 0, 1 << 40)
        if jid.startswith(local_ai_agent.ID_PREFIX):
            return self._collect_agent(key, jid, wait, offset, bool(args.get("include_earlier")))
        return self._collect(key, jid, wait, bool(args.get("include_reasoning")), offset)

    def cancel(self, key: str, models: list, args: dict) -> str:
        jid = _job_id(args)
        if jid.startswith(local_ai_agent.ID_PREFIX):
            try:
                done = self.app.agents.cancel(jid, key)
            except local_ai_agent.AgentError as exc:
                raise ToolError(f"Could not cancel {jid}: {exc.message}")
            return (f"Task {jid} was cancelled." if done == "cancelled"
                    else f"Task {jid} and its stored result and files were deleted.")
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
        rows = [dict(j, _mode="text") for j in obj.get("data") or []
                if isinstance(j, dict) and j.get("mode", "background") == "background"
                # the admin key's listing covers everyone's jobs: keep only its own
                and j.get("owner") in (None, "admin")]
        rows += [dict(j, _mode="agent") for j in self.app.agents.listing(key, 50)]
        rows.sort(key=lambda j: j.get("created") or 0, reverse=True)
        if not rows:
            return "You have no tasks on the host (finished ones are kept 48 hours)."
        now_t = time.time()
        out = [f"Your {min(limit, len(rows))} most recent tasks (newest first):"]
        for j in rows[:limit]:
            line = (f"- {j['id']} · {j['_mode']} · {j.get('status')} · {j.get('model')} · "
                    f"started {fmt_dur(now_t - (j.get('created') or now_t))} ago")
            if j.get("finished"):
                line += f" · took {fmt_dur(j['finished'] - (j.get('started') or j.get('created') or j['finished']))}"
            elif j.get("phase") and j["_mode"] == "text":
                line += f" · {j['phase']}"
            if j["_mode"] == "agent" and j.get("tool_calls"):
                line += f" · {j['tool_calls']} tool calls"
            toks = (j.get("usage") or {}).get("completion_tokens")
            if toks:
                line += f" · {toks:,} output tokens"
            if j.get("error"):
                line += f" · {str(j['error'])[:120]}"
            out.append(line)
        return "\n".join(out)

    def get_file(self, key: str, models: list, args: dict):
        jid = _job_id(args)
        if not jid.startswith(local_ai_agent.ID_PREFIX):
            raise ToolError("Only agent tasks (agent_...) have files.")
        path = str(args.get("path") or "").strip()
        if not path:
            raise ToolError("`path` is required: one of the files listed with the task's result")
        offset = _int_arg(args, "offset", 0, 0, 1 << 40)
        try:
            data = self.app.agents.read_file(jid, key, path)
        except local_ai_agent.AgentError as exc:
            raise ToolError(f"{jid}: {exc.message}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None:
            return _page(text, offset, jid, "get_task_file", f', path="{path}"')
        if len(data) > MAX_BINARY:
            raise ToolError(f"{path} is {fmt_size(len(data))}; binary files over "
                            f"{fmt_size(MAX_BINARY)} cannot be returned through MCP.")
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        b64 = base64.b64encode(data).decode()
        label = {"type": "text", "text": f"{path} ({mime}, {fmt_size(len(data))}) from {jid}"}
        if mime.startswith("image/"):
            return {"content": [{"type": "image", "data": b64, "mimeType": mime}, label]}
        return {"content": [{"type": "resource", "resource": {
            "uri": f"local-ai-task://{jid}/{urllib.parse.quote(path)}", "mimeType": mime,
            "blob": b64}}, label]}

    # -- text tasks: wait, then answer or progress -----------------------------------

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
        parts = [_page(text, offset, jid)]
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
        self.agents = local_ai_agent.AgentRunner(cfg.router)
        self.connect = local_ai_connect.ConnectService(cfg.base)
        self.agents.connect = self.connect
        self.lock = threading.Lock()
        self.used_codes: dict = {}
        self.failures: dict = {}
        self.names: dict = {}           # sha256(key) -> (until, the router's name for it)

    def key_name(self, key: str) -> str:
        """The name the router gives a key (GET /v1/key), cached for 10 minutes; "" if unknown."""
        h = hashlib.sha256(key.encode()).hexdigest()
        with self.lock:
            hit = self.names.get(h)
        if hit and hit[0] > time.time():
            return hit[1]
        try:
            status, v = self.router.call("GET", "/v1/key", key, timeout=10)
        except Exception:  # noqa: BLE001 — the router not answering: no name this time
            return ""
        name = str(v.get("name") or "") if status == 200 and isinstance(v, dict) else ""
        with self.lock:
            if len(self.names) > 1000:
                self.names.clear()
            self.names[h] = (time.time() + 600, name)
        return name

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
<h1>Connect an app to the Local AI host</h1>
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
<label for=key>Your Local AI key</label>
<input id=key type=password name=key placeholder="mtr_..." autocomplete=current-password required>
{err}
<div class=row><button class=primary name=action value=connect>Connect</button>
<button name=action value=cancel formnovalidate>Cancel</button></div>
</form>
<p class=muted>Your key is the one the host owner gave you. It starts with <code>mtr_</code>.</p>
"""
    return page_html("Connect to the Local AI host", body)


def info_html(cfg: Config) -> bytes:
    url = html.escape(cfg.resource)
    body = f"""
<h1>Local AI task server</h1>
<p>This is an MCP server. It lets AI agents such as Claude, Codex and OpenCode hand text tasks
to the models on this host. Add this URL to your agent:</p>
<div class=card><code>{url}</code></div>
<p><b>Claude Code:</b> <code>claude mcp add --transport http --scope user local-ai-tasks {url}
--header "Authorization: Bearer YOUR_KEY"</code></p>
<p><b>claude.ai or Claude Desktop:</b> Settings → Connectors → Add custom connector, paste the
URL, then sign in with your key when asked.</p>
<p class=muted>You need a key from the host owner.</p>
"""
    return page_html("Local AI task server", body)


# ---------------------------------------------------------------- HTTP handler

class BodyTooBig(Exception):
    pass


def attachment(name: str) -> str:
    """Content-Disposition for a download. A header holds plain ASCII only: any other name goes
    in filename* (RFC 6266) beside a stand-in; put in as it was, it broke the whole answer."""
    name = re.sub(r'[\x00-\x1f\x7f"\\]', "", name) or "file"
    plain = re.sub(r"[^\x20-\x7e]", "_", name)
    return f'attachment; filename="{plain}"' + (
        "" if plain == name else "; filename*=UTF-8''" + urllib.parse.quote(name, safe="", errors="replace"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "local-ai-tasks"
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
        """The client, for the sign-in throttle: X-Forwarded-For only from Tailscale (loopback),
        never from whoever sends it (audit A4)."""
        peer = self.client_address[0] if self.client_address else ""
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd[:64] if fwd and peer in ("127.0.0.1", "::1") else peer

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
        fn = self._agent_api if path.startswith("/v1/agent/") else table.get(path)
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
            "/connect/callback": self._connect_callback,
        })

    def _connect_callback(self, query: str) -> None:
        try:
            ok, msg = self.app.connect.finish(query)
        except local_ai_connect.ConnectError as exc:
            ok, msg = False, exc.message
        self._page(200, local_ai_connect.callback_page(ok, msg))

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
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": ("Authorization, Content-Type, Accept, "
                                             "Mcp-Protocol-Version, Mcp-Session-Id, "
                                             "Last-Event-ID"),
            "Access-Control-Max-Age": "86400"})

    # -- the web chat's API: agent tasks for a person ------------------------------------

    def _agent_api(self, query: str) -> None:
        """JSON API for timeshare-website chat.html (tools on). Same sign-in as /mcp:
        GET  /v1/agent/info                    can this key use agent mode / ComfyUI
        POST /v1/agent/tasks                   start: task, model, files, inherit, session
        GET  /v1/agent/tasks/<id>?wait=<s>     progress (status, steps, recent tool calls)
        GET  /v1/agent/tasks/<id>/result       answer, files, tool calls
        GET  /v1/agent/tasks/<id>/files/<path> one file
        DELETE /v1/agent/tasks/<id>            cancel, or delete a finished one"""
        key, sent = self._bearer_key()
        if key is None:
            return self._unauthorized(sent)
        self._who = who(key)
        try:
            models = self.app.keys.models(key)
        except RouterDown:
            return self._json(503, {"error": {"message": "The host's router is not answering; "
                                              "try again shortly."}}, {"Retry-After": "30"})
        if models is None:
            return self._unauthorized(True)
        rest = self._route()[0].split("/")[3:]
        method, runner = self.command, self.app.agents
        try:
            if rest == ["queue"] and method == "GET":
                # the host's status page (update_status.py): every unfinished agent task, owners by
                # key name. The admin key only: it names other people's keys.
                if self.app.key_name(key) != "admin":
                    return self._json(403, {"error": {"message": "only the host's admin key may list the queue"}})
                jobs = []
                for j in runner.queue_view():
                    k = j.pop("key", "")
                    j.pop("owner", None)
                    j["key"] = self.app.key_name(k) if k else ""
                    jobs.append(j)
                return self._json(200, {"jobs": jobs})
            if rest == ["info"] and method == "GET":
                why = runner.available()
                comfy = not why and self.app.keys.comfy_ok(key)
                conns = tuple(self.app.connect.connected(key)) if not why else ()
                return self._json(200, {"agent": not why, "why": why, "comfy": comfy,
                                        "connections": list(conns),
                                        "tools": agent_tools_text(comfy, conns),
                                        "default_minutes": local_ai_agent.DEFAULT_MINUTES,
                                        "max_minutes": local_ai_agent.MAX_MINUTES,
                                        # the page may send `schedules` (its home base): the agent
                                        # gets the schedules tools (local_ai_agent.SCHED_RULES)
                                        "schedules": True})
            if rest == ["tasks"] and method == "POST":
                try:
                    args = json.loads(self._body() or b"{}")
                except ValueError:
                    args = None
                if not isinstance(args, dict):
                    return self._json(400, {"error": {"message": "body must be a JSON object"}})
                t = self.app.tools.start_agent(key, models, args, audience="person")
                return self._json(202, t.view())
            if rest == ["tasks"] and method == "GET":
                return self._json(200, {"tasks": runner.listing(key, 50)})
            if rest[:1] == ["connections"]:
                cs = self.app.connect

                def body_json() -> dict:
                    try:
                        d = json.loads(self._body() or b"{}")
                    except ValueError:
                        d = None
                    return d if isinstance(d, dict) else {}
                if rest == ["connections"] and method == "GET":
                    return self._json(200, cs.list(key))
                if rest == ["connections"] and method == "POST":
                    return self._json(200, cs.add(key, body_json()))
                if len(rest) == 3 and method == "POST" and rest[2] == "signin":
                    return self._json(200, cs.signin(key, rest[1]))
                if len(rest) == 3 and method == "POST" and rest[2] == "finish":
                    ok, message = cs.finish_pasted(key, rest[1], str(body_json().get("url") or ""))
                    return self._json(200 if ok else 400, {"ok": ok, "message": message})
                if len(rest) == 3 and method == "POST" and rest[2] == "settings":
                    return self._json(200, cs.update(key, rest[1], body_json()))
                if len(rest) == 2 and method == "DELETE":
                    cs.remove(key, rest[1])
                    return self._json(200, {"id": rest[1], "removed": True})
            if len(rest) >= 2 and rest[0] == "tasks":
                tid = rest[1]
                if len(rest) == 2 and method == "GET":
                    qs = urllib.parse.parse_qs(query)
                    wait = min(30.0, max(0.0, float(qs.get("wait", ["0"])[0] or 0)))
                    return self._json(200, runner.wait(tid, key, wait))
                if len(rest) == 2 and method == "DELETE":
                    return self._json(200, {"id": tid, "result": runner.cancel(tid, key)})
                if rest[2:] == ["result"] and method == "GET":
                    return self._json(200, runner.result(tid, key))
                if len(rest) >= 4 and rest[2] == "files" and method in ("GET", "HEAD"):
                    rel = urllib.parse.unquote("/".join(rest[3:]))
                    data = runner.read_file(tid, key, rel)
                    return self._send(200, data, mimetypes.guess_type(rel)[0] or
                                      "application/octet-stream",
                                      {"Content-Disposition": attachment(rel.rsplit("/", 1)[-1])})
            return self._json(404, {"error": {"message": "unknown path"}})
        except ToolError as exc:
            return self._json(exc.status, {"error": {"message": str(exc)}})
        except local_ai_agent.AgentError as exc:
            return self._json(exc.status, {"error": {"message": exc.message}})
        except local_ai_connect.ConnectError as exc:
            return self._json(exc.status, {"error": {"message": exc.message}})
        except ValueError:
            return self._json(400, {"error": {"message": "bad query parameter"}})

    # -- metadata -------------------------------------------------------------

    def _prm(self) -> dict:
        c = self.app.cfg
        return {"resource": c.resource, "authorization_servers": [c.issuer],
                "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
                "resource_name": "Local AI task server", "resource_documentation": c.base + "/"}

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
                          "Send Authorization: Bearer <your Local AI key>, or sign in with OAuth.",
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
                    "serverInfo": {"name": "local-ai-tasks", "title": "Local AI host tasks",
                                   "version": VERSION},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tool_defs(self.app, models, key)}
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
            out = self.app.tools.call(str(name), key, models, args)
            if isinstance(out, dict):
                return {"content": out["content"], "isError": bool(out.get("isError"))}
            text, is_error = out, False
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
        if res and res.rstrip("/") not in (self.app.cfg.base.rstrip("/"),
                                           self.app.cfg.base.rstrip("/") + "/mcp"):   # exact (audit A5)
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

FAKE_OPENCODE = r'''#!/usr/bin/python3
# Stand-in for OpenCode in the selftest: `serve` listens on its port; `run` prints
# OpenCode-style JSON events, calls the model through the gateway and writes a file.
import json, os, socket, sys, time, urllib.request
args = sys.argv[1:]
if args[:1] == ["serve"]:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", int(args[args.index("--port") + 1])))
    s.listen(8)
    while True:
        s.accept()[0].close()
cfg = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
prov = next(iter(cfg["providers"].values()))["settings"]
inh = " INHERITED" if os.path.exists("out.txt") else ""
inh += " MEMCOPY" if os.path.exists("memory/health-history.md") else ""
aud = " PERSON" if open(os.environ["HOME"] + "/.config/opencode/AGENTS.md").read().startswith("# You are chatting") else ""
msg = args[-1]
def ev(kind, **part):
    print(json.dumps({"type": kind, "part": part}), flush=True)
ev("step_start", messageID="m1")
req = urllib.request.Request(prov["baseURL"] + "/chat/completions",
                             data=json.dumps({"model": "x", "messages": []}).encode(),
                             headers={"Authorization": "Bearer " + prov["apiKey"],
                                      "Content-Type": "application/json"})
reply = json.loads(urllib.request.urlopen(req, timeout=30).read())["choices"][0]["message"]["content"]
open("out.txt", "w").write("made by the agent\n")
if "EARLY" in msg:
    ev("text", messageID="m1", text="EARLY FINDINGS before a tool call")
if "CLONE" in msg:
    os.makedirs("repo/.git/hooks", exist_ok=True)
    for f in ("repo/.git/HEAD", "repo/.git/hooks/pre-commit.sample", "repo/README.md"):
        open(f, "w").write("x\n")
    png = open("pic.png", "rb").read() if os.path.exists("pic.png") else b"\x89PNG\r\n\x1a\n" + bytes(64)
    open("repo/fixture.png", "wb").write(png)
    open("mine.png", "wb").write(png)
ev("tool_use", messageID="m1", tool="write", state={"status": "completed", "input": {"filePath": "out.txt"}})
ev("step_finish", messageID="m1", reason="tool-calls", tokens={"input": 10, "output": 5, "cache": {"read": 0}})
servers = {k: v for k, v in (((cfg.get("mcp") or {}).get("servers")) or {}).items() if k not in ("comfyui", "schedules")}
rules_txt = open(os.environ["HOME"] + "/.config/opencode/AGENTS.md").read()
sch = ((cfg.get("mcp") or {}).get("servers") or {}).get("schedules")
snote = ""
if sch:
    def srpc(method, params, i):
        r = urllib.request.Request(sch["url"], data=json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}).encode(),
                                   headers=dict(sch["headers"], **{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}))
        return json.loads(urllib.request.urlopen(r, timeout=30).read())
    init = srpc("initialize", {"protocolVersion": "2025-06-18"}, 1)["result"]["serverInfo"]["name"]
    tl = ",".join(t["name"] for t in srpc("tools/list", {}, 2)["result"]["tools"])
    def call(name, a, i):
        r = srpc("tools/call", {"name": name, "arguments": a}, i)["result"]
        return ("ERR:" if r["isError"] else "OK:") + r["content"][0]["text"][:600] + (" END" if "TASK-END" in r["content"][0]["text"] else "")
    calls = [call("schedule_add", {"when": "daily 12:30", "name": "Lunch check-in", "task": "Ask what I had for lunch."}, 3),
             call("schedule_add", {"when": "at noonish", "name": "Bad", "task": "x"}, 4),
             call("schedule_add", {"when": "every 5m", "name": "Too often", "task": "x"}, 5),
             call("schedule_add", {"when": "mon,wed 7pm", "name": "Gym", "task": "Remind me.", "tools": False, "chat": "new"}, 6),
             call("schedule_add", {"when": "every 15m", "name": "NVDA watch", "task": "Tell me if NVDA crosses 185.", "quiet": True}, 9),
             call("schedule_remove", {"name": "Old one"}, 7),
             call("schedule_list", {}, 8),
             call("schedule_add", {"when": "daily 06:00", "name": "old one", "task": "Rewritten blind."}, 10),
             call("schedule_list", {"name": "OLD ONE"}, 11),
             call("schedule_list", {"name": "nothing like it"}, 12),
             call("schedule_add", {"when": "daily 06:00", "name": "Old one", "task": "Rewritten whole."}, 13)]
    snote = " SCHED %s tools=%s calls=%s rules=%s qrule=%s dupe=%s" % (init, tl, "|".join(calls), "Only schedule_add schedules" in rules_txt,
        "set quiet=true" in rules_txt,
        "- Old one (daily 06:00, tools, results come to this chat): Ask what I had for breakfast and log it. xxx" in rules_txt
        and "x…" in rules_txt and "x" * 140 not in rules_txt)
bnote = "" if servers else " NO BROKER"
for sid in sorted(servers):
    sv = servers[sid]
    def brpc(method, params, i, sv=sv):
        r = urllib.request.Request(sv["url"], data=json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}).encode(),
                                   headers=dict(sv["headers"], **{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}))
        return json.loads(urllib.request.urlopen(r, timeout=30).read())
    def tryrpc(*a):
        try:
            return brpc(*a)
        except Exception as e:
            return {"error": str(e)}
    early = tryrpc("tools/call", {"name": "get_portfolio", "arguments": {}}, 9)
    names = [t["name"] for t in brpc("tools/list", {}, 1)["result"]["tools"]]
    port = brpc("tools/call", {"name": "get_portfolio", "arguments": {}}, 2)["result"]["content"][0]["text"]
    order = brpc("tools/call", {"name": "place_equity_order", "arguments": {}}, 3)
    other = tryrpc("resources/read", {"uri": "x://y"}, 4)
    rb = urllib.request.Request(sv["url"], data=json.dumps([
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_portfolio", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "place_equity_order", "arguments": {}}}]).encode(),
        headers=dict(sv["headers"], **{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}))
    try:
        batch = json.loads(urllib.request.urlopen(rb, timeout=30).read())
    except Exception:
        batch = None
    ids = sorted(x.get("id") for x in batch) if isinstance(batch, list) else batch
    bnote += " CONN %s: tools=%s portfolio=%s order=%s;" % (sid, ",".join(names), port, "BLOCKED" if "error" in order else "PLACED")
    if "error" in order:     # a read-only connection
        bnote += " RO %s: early=%s other=%s batch=%s;" % (sid, "LISTFIRST" if "tools first" in str(early) else "PASSED",
                                                          "BLOCKED" if "not allowed" in str(other) else "PASSED", ids)
if servers:
    bnote += " fullrule=%s" % ("Full-access ones" in rules_txt)
comfy = ((cfg.get("mcp") or {}).get("servers") or {}).get("comfyui")
if comfy:
    r = urllib.request.Request(comfy["url"], data=b"{}", headers=dict(comfy["headers"], **{"Content-Type": "application/json"}))
    saw = json.loads(urllib.request.urlopen(r, timeout=30).read())
    note = " COMFY SAW %s %s" % (saw["saw"], saw["path"])
    r = urllib.request.Request(os.environ["LOCAL_AI_COMFY"] + "/v1/jobs/j1/files/pic.png",
                               headers={"Authorization": "Bearer " + os.environ["LOCAL_AI_TASK_TOKEN"]})
    open("pic.png", "wb").write(urllib.request.urlopen(r, timeout=30).read())
else:
    note = " NO COMFY"
open("\u5348\u9910 100% \u8bb0\u5f55.txt", "w").write("rice")
if "SLEEP" in msg:
    time.sleep(120)
if "NAP" in msg:
    time.sleep(3)
ev("text", messageID="m2", text="AGENT DONE: " + reply + note + " websearch="
   + str((cfg.get("websearch") or {}).get("provider")) + inh + aud + bnote + snote)
ev("step_finish", messageID="m2", reason="stop", tokens={"input": 3, "output": 4, "cache": {"read": 0}})
'''


def selftest() -> None:  # noqa: C901 - one linear script
    """End to end against a fake router: MCP, all four tools, and the OAuth flow."""
    import socket
    import tempfile

    good, other = "mtr_" + "g" * 32, "mtr_" + "o" * 32
    allowed = {good: ["local-ai-qwen4-35b-a3b-8bit"],
               other: ["local-ai-qwen4-35b-a3b-8bit", "local-ai-qwen4-35b-a3b-openuncensored-8bit"]}
    admin = "mtr_" + "a" * 32
    allowed[admin] = ["local-ai-qwen4-35b-a3b-8bit"]
    names = {good: "alice", other: "bob", admin: "admin"}
    jobs: dict = {}
    jlock = threading.Lock()
    seen: list = []
    rstate = {"chat": False}               # the fake router says a person's chat is waiting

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
            if u.path == "/router/status":         # the agent queue asks whether a person's chat waits
                if self._owner() is None:
                    return
                return self._j(200, {"queue": [{"seq": 1, "chat": True}] if rstate["chat"] else
                                     [{"seq": 2, "chat": False}]})
            if u.path == "/router/models":
                return self._j(200, {"providers": [
                    {"prefix": "local-ai-qwen48", "id": "local-ai-qwen4-35b-a3b-8bit", "display": "Qwen4",
                     "context_length": 458752},
                    {"prefix": "local-ai-qwen4ou8", "id": "local-ai-qwen4-35b-a3b-openuncensored-8bit",
                     "display": "Qwen4 OpenUncensored"}]})
            owner = self._owner()
            if owner is None:
                return
            key = (self.headers.get("Authorization") or "")[7:]
            if u.path == "/v1/key":
                return self._j(200, {"name": owner})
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
            if self.path.endswith("/chat/completions"):      # the agent gateway, key swapped in
                seen.append((owner, self.path, self.headers.get("x-local-ai-session-id", ""),
                             self.headers.get("x-local-ai-client", "")))
                return self._j(200, {"choices": [{"message": {"content": "ROUTER SAW " + owner}}]})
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

    class FakeComfy(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _who(self):
            name = names.get((self.headers.get("Authorization") or "")[7:])
            if name is None:
                self._send(401, b'{"error": "sign-in required"}')
            elif name != "alice":
                self._send(403, b'{"error": "no comfy capability"}')
            return name if name == "alice" else None

        def do_GET(self):
            if self._who() is None:
                return
            if self.path.startswith("/v1/jobs/j1/files/"):
                return self._send(200, PNG, "image/png")
            self._send(200, b'{"jobs": []}')

        def do_POST(self):
            owner = self._who()
            if owner is None:
                return
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._send(200, json.dumps({"saw": owner, "path": self.path}).encode())

    PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    fcomfy = Server(("127.0.0.1", 0), FakeComfy)

    broker_state = {"orders": 0, "refreshes": 0, "challenge": "", "registered": 0}

    class FakeBroker(BaseHTTPRequestHandler):
        """An outside MCP server with its own OAuth (discovery, DCR, PKCE, refresh)."""
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, obj, headers=None):
            b = json.dumps(obj).encode()
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b)
            self.close_connection = True

        def do_GET(self):
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/.well-known/oauth-protected-resource/mcp":
                return self._send(200, {"resource": base + "/mcp", "authorization_servers": [base]})
            if u.path == "/.well-known/oauth-authorization-server":
                return self._send(200, {"issuer": base, "authorization_endpoint": base + "/authorize",
                                        "token_endpoint": base + "/token",
                                        "registration_endpoint": base + "/register"})
            if u.path == "/authorize":
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                broker_state["challenge"] = q["code_challenge"]
                loc = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "code-1", "state": q["state"]})
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(404, {})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            if self.path == "/register":
                broker_state["registered"] += 1
                return self._send(201, {"client_id": "fake-client"})
            if self.path == "/token":
                f = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
                if f["grant_type"] == "authorization_code":
                    if b64u(hashlib.sha256(f["code_verifier"].encode()).digest()) != broker_state["challenge"]:
                        return self._send(400, {"error": "invalid_grant"})
                    return self._send(200, {"access_token": "acc-1", "refresh_token": "ref-1",
                                            "expires_in": 1, "token_type": "Bearer"})
                broker_state["refreshes"] += 1
                return self._send(200, {"access_token": "acc-2", "expires_in": 3600,
                                        "token_type": "Bearer"})
            if self.path in ("/mcp", "/open/mcp", "/keyed/mcp"):
                base = f"http://127.0.0.1:{self.server.server_address[1]}"
                if self.path == "/mcp":
                    auth = self.headers.get("Authorization") or ""
                    good_auth, who_ = auth in ("Bearer acc-1", "Bearer acc-2"), auth[7:]
                elif self.path == "/keyed/mcp":
                    good_auth, who_ = self.headers.get("X-Api-Key") == "secret123", "key"
                else:
                    good_auth, who_ = True, "open"
                if not good_auth:
                    return self._send(401, {"error": "unauthorized"}, {
                        "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'}
                        if self.path == "/mcp" else {})
                msg = json.loads(raw)
                if "id" not in msg:
                    return self._send(202, {})
                if msg["method"] == "initialize":
                    return self._send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake"}}})
                if msg["method"] == "tools/list":
                    return self._send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                        {"name": "get_portfolio", "inputSchema": {"type": "object"},
                         "annotations": {"readOnlyHint": True}},
                        {"name": "place_equity_order", "inputSchema": {"type": "object"},
                         "annotations": {"readOnlyHint": False}}]}})
                if msg["method"] == "tools/call":
                    if msg["params"]["name"] != "get_portfolio":
                        broker_state["orders"] += 1
                    return self._send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "content": [{"type": "text", "text": "PORTFOLIO 42 via " + who_}]}})
            self._send(404, {})

    fbroker = Server(("127.0.0.1", 0), FakeBroker)
    threading.Thread(target=fbroker.serve_forever, daemon=True).start()
    local_ai_connect.ALLOW_PRIVATE = True      # the stand-ins live on loopback
    threading.Thread(target=fcomfy.serve_forever, daemon=True).start()
    local_ai_agent.COMFY_URL = f"http://127.0.0.1:{fcomfy.server_address[1]}"
    fake = Server(("127.0.0.1", 0), FakeRouter)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp(prefix="tasks-mcp-selftest-")
    os.environ.update(LOCAL_AI_ROUTER_URL=f"http://127.0.0.1:{fake.server_address[1]}",
                      LOCAL_AI_TASKS_PUBLIC_URL="https://host.example",
                      LOCAL_AI_TASKS_SECRET=os.path.join(tmp, "secret"))
    agent_on = sys.platform == "darwin" and os.path.exists(local_ai_agent.SANDBOX_EXEC)
    agent_tmp = Path(tempfile.mkdtemp(prefix="local-ai-selftest-", dir="/private/tmp"))
    fake_oc = agent_tmp / "bin" / "opencode"
    fake_oc.parent.mkdir()
    fake_oc.write_text(FAKE_OPENCODE)
    fake_oc.chmod(0o755)
    local_ai_agent.OPENCODE = fake_oc
    local_ai_agent.STORE = agent_tmp / "store"
    local_ai_agent.WORK_ROOT = agent_tmp / "work"
    _s = socket.socket()
    _s.bind(("127.0.0.1", 0))
    local_ai_agent.GATEWAY_PORT = _s.getsockname()[1]
    _s.close()
    ctmp = Path(tempfile.mkdtemp(prefix="local-ai-selftest-connect-"))
    local_ai_connect.STORE = ctmp / "connections"
    local_ai_connect.CONFIG_FILE = ctmp / "connections.json"
    local_ai_connect.CONFIG_FILE.write_text(json.dumps({"allowed_keys": ["*"]}))
    local_ai_connect.KEYS_FILE = ctmp / "router-keys.json"
    local_ai_connect.KEYS_FILE.write_text(json.dumps({"keys": {
        "alice": {"hash": hashlib.sha256(good.encode()).hexdigest()},
        "bob": {"hash": hashlib.sha256(other.encode()).hexdigest()}}}))
    local_ai_connect.ADMIN_KEY_FILE = ctmp / "no-admin-key"
    srv = make_server(Config(), port=0)
    if agent_on:
        srv.RequestHandlerClass.app.agents.start_services()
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
    ok(set(tools) == {"delegate_task", "check_task", "cancel_task", "list_tasks",
                      "get_task_file"}, "tools/list")
    ok(tools["delegate_task"]["inputSchema"]["properties"]["model"]["enum"]
       == ["local-ai-qwen4-35b-a3b-8bit"], "model enum follows the key")
    ok("Leave it unset unless" in tools["delegate_task"]["inputSchema"]["properties"]["model"]
       ["description"], "model description says to keep the default")
    _cat = {"q": {"fast_lane": False}, "f": {"fast_lane": True, "vision": False}}
    ok(fast_lane_text(["q"], _cat) == "" and "f is the fast lane" in fast_lane_text(["q", "f"], _cat)
       and "text only" in fast_lane_text(["f"], _cat),
       "the fast-lane model gets its when-to-use sentence (text only noted), others none")
    st, _, obj = rpc(good, "nope/nope")
    ok(obj["error"]["code"] == -32601, "unknown method")
    st, _, obj = rpc(good, "tools/call", {"name": "nope", "arguments": {}})
    ok(obj["error"]["code"] == -32602, "unknown tool")
    st, _, obj = req("GET", "/tasks/mcp", headers={"Authorization": "Bearer " + good})
    ok(st == 405, "GET /mcp is 405 (no SSE stream)")
    st, _, obj = req("OPTIONS", "/tasks/mcp")
    ok(st == 204, "CORS preflight")

    # the tools
    text, err = tool(good, "delegate_task", {"task": "say hi", "context": "CTX", "wait_seconds": 10, "mode": "text"})
    ok(not err and text.startswith("ECHO:say hi") and "<context>\nCTX\n</context>" in text
       and "local-ai-qwen4-35b-a3b-8bit" in text and "7 output tokens" in text, "delegate + answer")
    body = list(jobs.values())[-1]["body"]
    ok(body["messages"][0]["content"] == DEFAULT_SYSTEM and body["max_tokens"] == 16384,
       "default system prompt and max_tokens")
    text, err = tool(good, "delegate_task", {"task": "x", "model": "local-ai-qwen4-35b-a3b-openuncensored-8bit"})
    ok(err and "not available to your key" in text, "model outside the key's classes")
    text, err = tool(good, "delegate_task", {"task": "old id", "wait_seconds": 10, "mode": "text",
                                             "model": "mtplx-qwen4-35b-a3b-8bit"})
    ok(not err and list(jobs.values())[-1]["body"]["model"] == "local-ai-qwen4-35b-a3b-8bit",
       "a model id from before the rename runs as its new name")
    text, err = tool(good, "delegate_task", {"task": "x", "model": "mtplx-qwen4-35b-a3b-openuncensored-8bit"})
    ok(err and "not available to your key" in text, "an old id the key may not use is still refused")
    text, err = tool(good, "delegate_task", {"task": "   "})
    ok(err and "`task` is required" in text, "empty task")
    text, err = tool(good, "delegate_task", {"task": "SLOW one", "wait_seconds": 0, "mode": "text"})
    jid = re.search(r"(chatjob_\S+?) is not finished", text).group(1)
    ok(not err and "check_task" in text, "slow task returns an id")
    text, err = tool(good, "check_task", {"task_id": jid, "wait_seconds": 10, "include_reasoning": True})
    ok(not err and "<reasoning>\nthinking...\n</reasoning>" in text and "ECHO:SLOW one" in text,
       "check_task collects, with reasoning")
    text, err = tool(other, "check_task", {"task_id": jid, "wait_seconds": 0})
    ok(err and "not found" in text, "another key cannot read it")
    text, err = tool(good, "delegate_task", {"task": "LONG", "wait_seconds": 10, "mode": "text"})
    ljid = re.search(r'task_id="(chatjob_[^"]+)" and offset=60000', text).group(1)
    ok(not err and text.count("x") >= PAGE_CHARS, "long answer, page 1")
    text, err = tool(good, "check_task", {"task_id": ljid, "offset": 120000, "wait_seconds": 0})
    ok(not err and "offset=" not in text and text.count("x") >= 30000, "last page")
    text, err = tool(good, "check_task", {"task_id": "../etc"})
    ok(err and "task id like" in text, "task id validated")
    text, err = tool(good, "delegate_task", {"task": "SLOW cancel me", "wait_seconds": 0, "mode": "text"})
    cjid = re.search(r"(chatjob_\S+?) is not finished", text).group(1)
    text, err = tool(good, "cancel_task", {"task_id": cjid})
    ok(not err and "cancelled" in text, "cancel running")
    text, err = tool(good, "cancel_task", {"task_id": ljid})
    ok(not err and "deleted" in text, "delete finished")
    text, err = tool(good, "list_tasks", {"limit": 5})
    ok(not err and jid in text and "· done ·" in text, "list_tasks")

    def agent_id(text):
        m = re.search(r"(agent_[0-9a-f]+)", text)
        return m.group(1) if m else ""

    # agent mode: a fake OpenCode inside the real sandbox, model calls through the gateway
    if agent_on:
        text, err = tool(good, "delegate_task", {"task": "build it", "wait_seconds": 60,
                                                 "files": [{"path": "in/a.txt", "content": "hi"}]})
        ok(not err and "AGENT DONE: ROUTER SAW alice" in text and "out.txt" in text
           and "in/a.txt" in text and "write ×1" in text, "agent task: answer, files, tool counts: " + text[:300])
        ok("websearch=random" in text, "web search provider preset (headless runs cannot pick one)")
        ok(seen and seen[-1][0] == "alice" and seen[-1][1] == "/local-ai-qwen48/v1/chat/completions"
           and seen[-1][2].startswith("agent_") and seen[-1][3] == "tasks-agent",
           "gateway swapped the task token for the caller's key")
        ok("COMFY SAW alice /mcp" in text and "pic.png" in text,
           "ComfyUI through the gateway with the caller's key, result saved to the folder")
        aid = re.search(r"agent task (agent_[0-9a-f]+)", text).group(1)
        st, _, obj = rpc(good, "tools/call", {"name": "get_task_file",
                                              "arguments": {"task_id": aid, "path": "pic.png"}})
        c0 = obj["result"]["content"][0]
        ok(c0.get("type") == "image" and c0.get("mimeType") == "image/png"
           and base64.b64decode(c0["data"]) == PNG, "get_task_file returns an image as an image")
        desc_a = [t for t in rpc(good, "tools/list")[2]["result"]["tools"]
                  if t["name"] == "delegate_task"][0]["description"]
        desc_b = [t for t in rpc(other, "tools/list")[2]["result"]["tools"]
                  if t["name"] == "delegate_task"][0]["description"]
        ok("ComfyUI kit: image generation" in desc_a and "not available to your key" in desc_b,
           "delegate_task tells each caller what the host agent can use")
        text, err = tool(other, "delegate_task", {"task": "no comfy here", "wait_seconds": 60})
        ok(not err and "AGENT DONE: ROUTER SAW bob NO COMFY" in text,
           "a key without the ComfyUI capability gets no ComfyUI tools")
        text, err = tool(good, "get_task_file", {"task_id": aid, "path": "out.txt"})
        ok(not err and text.startswith("made by the agent"), "get_task_file")
        # review T1/T2: text before a tool call is kept; a cloned repo's images are not results
        text, err = tool(other, "delegate_task", {"task": "EARLY CLONE", "wait_seconds": 60})
        ok(not err and "EARLY FINDINGS" not in text and "1 earlier message" in text
           and "include_earlier=true" in text, "T1: the answer says the agent wrote earlier text: " + text[:200])
        eid = re.search(r"agent task (agent_[0-9a-f]+)", text).group(1)
        ok("repo/.git/ (2 files: git's own" in text and "hooks/pre-commit" not in text
           and "repo/README.md" in text, "T2: a cloned repo's .git is one line in the file list")
        st, _, obj = rpc(other, "tools/call", {"name": "check_task", "arguments": {"task_id": eid, "wait_seconds": 0}})
        imgs = obj["result"]["content"][1:]
        ok("Attached below: mine.png." in obj["result"]["content"][0]["text"] and len(imgs) == 1,
           "T2: images inside a cloned repo are not attached")
        text, err = tool(other, "check_task", {"task_id": eid, "wait_seconds": 0, "include_earlier": True})
        ok(not err and text.index("EARLY FINDINGS") < text.index("AGENT DONE"),
           "T1: include_earlier returns the earlier text before the final message")
        ok("PERSON" not in text, "an MCP caller gets the agent rules, not the chat rules")
        text, err = tool(good, "delegate_task", {"task": "again", "files_from": aid, "wait_seconds": 60})
        ok(not err and "INHERITED" in text, "files_from: a follow-up starts with the earlier files")
        text, err = tool(good, "check_task", {"task_id": aid, "wait_seconds": 0})
        ok(not err and "AGENT DONE" in text and "Attached below: pic.png" in text,
           "check_task on a finished agent task")
        st, _, obj = rpc(good, "tools/call", {"name": "check_task",
                                              "arguments": {"task_id": aid, "wait_seconds": 0}})
        imgs = [c for c in obj["result"]["content"] if c.get("type") == "image"]
        ok(len(imgs) == 1 and base64.b64decode(imgs[0]["data"]) == PNG,
           "images the agent made are attached to its result (no get_task_file needed)")
        text, err = tool(other, "get_task_file", {"task_id": aid, "path": "out.txt"})
        ok(err and "unknown task" in text, "another key cannot read agent files")
        text, err = tool(good, "delegate_task", {"task": "SLEEP please", "wait_seconds": 0})
        sid = re.search(r"(agent_[0-9a-f]+) is still", text).group(1)
        ok(not err, "slow agent task returns an id")
        text, err = tool(good, "cancel_task", {"task_id": sid})
        ok(not err and "cancelled" in text, "cancel a running agent task")
        text, err = tool(good, "list_tasks", {})
        ok(aid in text and "· agent ·" in text, "list_tasks shows agent tasks")
        text, err = tool(good, "cancel_task", {"task_id": aid})
        ok(not err and "deleted" in text, "delete a finished agent task")
        # the queue: extra delegated tasks wait instead of being refused, behind people's chats
        # review Q1: a queue tick while start() still prepares the folder must not start it
        seen_q1 = []
        real_prepare = local_ai_agent.AgentRunner._prepare
        def tick_first(runner, t, *a, **kw):
            runner._dispatch()
            seen_q1.append(t.status)
            return real_prepare(runner, t, *a, **kw)
        local_ai_agent.AgentRunner._prepare = tick_first
        try:
            text, err = tool(good, "delegate_task", {"task": "NAP ready", "wait_seconds": 30})
        finally:
            local_ai_agent.AgentRunner._prepare = real_prepare
        if "AGENT DONE" not in text and agent_id(text):
            text, err = tool(good, "check_task", {"task_id": agent_id(text), "wait_seconds": 30})
        ok(seen_q1 == ["queued"] and "AGENT DONE" in text,
           "Q1: a queued task waits for its folder and prompt, then runs with them: %s %s" % (seen_q1, text[:80]))
        q = [tool(good, "delegate_task", {"task": "NAP %d" % i, "wait_seconds": 0})[0] for i in range(3)]
        ok(all(agent_id(x) for x in q) and "waiting in the host's queue (place 1" in q[2]
           and "queue" not in q[0] and "queue" not in q[1],
           "queue: a third delegated task waits instead of a 429: %s" % q[2][:120])
        H = {"Authorization": "Bearer " + good}
        st, _, qv = req("GET", "/tasks/v1/agent/queue", headers={"Authorization": "Bearer " + admin})
        qjobs = qv.get("jobs") or []        # (not `jobs`: the fake router's own table)
        ok(st == 200 and [j["status"] for j in qjobs].count("queued") == 1 and len(qjobs) == 3
           and all(j["key"] == "alice" and j["delegated"] for j in qjobs)
           and next(j for j in qjobs if j["status"] == "queued")["position"] == 1
           and good not in json.dumps(qv) and "owner" not in json.dumps(qv),
           "queue: the admin key lists every unfinished task, owners by key name, no keys: %s" % qjobs)
        ok(req("GET", "/tasks/v1/agent/queue", headers=H)[0] == 403, "queue: other keys may not list it")
        st, _, v = req("POST", "/tasks/v1/agent/tasks", {"task": "web while delegating", "session": "conv-q"}, headers=H)
        ok(st == 202, "queue: the person's own Tools task still starts while delegated ones fill their slots")
        web_q = v.get("id", "")
        text, err = tool(good, "check_task", {"task_id": agent_id(q[2]), "wait_seconds": 40})
        if "AGENT DONE" not in text:
            text, err = tool(good, "check_task", {"task_id": agent_id(q[2]), "wait_seconds": 40})
        ok(not err and "AGENT DONE" in text, "queue: it starts once a slot frees, and finishes")
        for x in q[:2]:
            tool(good, "check_task", {"task_id": agent_id(x), "wait_seconds": 30})
        for _ in range(30):
            st, _, v = req("GET", f"/tasks/v1/agent/tasks/{web_q}?wait=5", headers=H)
            if v.get("status") not in ("starting", "running"):
                break
        rstate["chat"] = True
        text, err = tool(good, "delegate_task", {"task": "NAP held", "wait_seconds": 3})
        held = agent_id(text)
        ok(not err and "waiting in the host's queue" in text, "queue: while a person's chat waits, it does not start")
        text, err = tool(good, "cancel_task", {"task_id": held})
        ok(not err and "cancelled" in text, "queue: a waiting task can be cancelled")
        text, err = tool(good, "check_task", {"task_id": held, "wait_seconds": 0})
        ok("cancelled before it started" in text, "queue: and says so: %s" % text[:120])
        text, err = tool(good, "delegate_task", {"task": "NAP later", "wait_seconds": 2})
        later = agent_id(text)
        ok("waiting in the host's queue" in text, "queue: held again")
        rstate["chat"] = False
        text, err = tool(good, "check_task", {"task_id": later, "wait_seconds": 40})
        ok(not err and "AGENT DONE" in text, "queue: starts once the chat is through")
        rstate["chat"], promote = True, local_ai_agent.QUEUE_PROMOTE_S
        local_ai_agent.QUEUE_PROMOTE_S = 2
        try:
            text, err = tool(good, "delegate_task", {"task": "NAP promoted", "wait_seconds": 1})
            text, err = tool(good, "check_task", {"task_id": agent_id(text), "wait_seconds": 40})
            ok(not err and "AGENT DONE" in text, "queue: a task that waited long enough starts even while chats wait")
        finally:
            local_ai_agent.QUEUE_PROMOTE_S, rstate["chat"] = promote, False
        # the web chat's API
        H = {"Authorization": "Bearer " + good}
        st, _, info = req("GET", "/tasks/v1/agent/info", headers=H)
        ok(st == 200 and info["agent"] and info["comfy"] and "ComfyUI" in info["tools"],
           "web API: what agent mode offers this key")
        st, _, v = req("POST", "/tasks/v1/agent/tasks", {
            "task": "web hello", "session": "conv-123",
            "files": [{"path": "attachments/a.txt", "content": "aGk=", "encoding": "base64"},
                      {"path": "memory/health-history.md", "content": "# Health: history\n- Dec 1 lunch\n"}]},
            headers=H)
        ok(st == 202 and v["id"].startswith("agent_") and "recent" in v, "web API: start a task")
        rid = v["id"]
        for _ in range(30):
            st, _, v = req("GET", f"/tasks/v1/agent/tasks/{rid}?wait=5", headers=H)
            if v.get("status") not in ("starting", "running"):
                break
        st, _, res = req("GET", f"/tasks/v1/agent/tasks/{rid}/result", headers=H)
        ok(st == 200 and "AGENT DONE" in res["answer"] and "PERSON" in res["answer"]
           and {"pic.png", "attachments/a.txt"} <= {f["path"] for f in res["files"]},
           "web API: result with files, chat rules for a person")
        ok(seen[-1][2] == "conv-123" and seen[-1][3] == "tasks-web",
           "web API: model calls carry the conversation id (prefix cache)")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", f"/tasks/v1/agent/tasks/{rid}/files/pic.png", headers=H)
        r = conn.getresponse()
        body_bytes = r.read()
        conn.close()
        ok(r.status == 200 and body_bytes == PNG and r.getheader("Content-Type") == "image/png"
           and r.getheader("Access-Control-Allow-Origin") == "*", "web API: download a file")
        zh = urllib.parse.quote("\u5348\u9910 100% \u8bb0\u5f55.txt")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", f"/tasks/v1/agent/tasks/{rid}/files/{zh}", headers=H)
        r = conn.getresponse()
        body_bytes, cd = r.read(), r.getheader("Content-Disposition") or ""
        conn.close()
        ok(r.status == 200 and body_bytes == b"rice" and cd.isascii()
           and cd.endswith("; filename*=UTF-8''" + zh),
           "web API: download a file with a Chinese name: %s %s" % (r.status, cd))
        st, _, v2 = req("POST", "/tasks/v1/agent/tasks", {"task": "follow up", "inherit": [rid]},
                        headers=H)
        for _ in range(30):
            st, _, v2 = req("GET", f"/tasks/v1/agent/tasks/{v2['id']}?wait=5", headers=H)
            if v2.get("status") not in ("starting", "running"):
                break
        st, _, res2 = req("GET", f"/tasks/v1/agent/tasks/{v2['id']}/result", headers=H)
        ok("INHERITED" in res2["answer"], "web API: a follow-up inherits the earlier files")
        ok("MEMCOPY" in res["answer"] and "MEMCOPY" not in res2["answer"]
           and not any(f["path"].startswith("memory/") for f in res["files"] + res2["files"]),
           "web API: a note history copy is in the task's folder, never in its sealed result, and a follow-up doesn't get it")
        new1 = {f["path"]: f.get("new") for f in res["files"]}
        new2 = {f["path"]: f.get("new") for f in res2["files"]}
        ok(new1.get("out.txt") is True and new1.get("attachments/a.txt") is False,
           "web API: files the agent made are new; the person's own attachment is not: %s" % new1)
        ok(new2 and not any(new2.values()), "web API: a follow-up shows no carried-over or unchanged file as new: %s" % new2)
        st, _, _ = req("GET", f"/tasks/v1/agent/tasks/{rid}/result",
                       headers={"Authorization": "Bearer " + other})
        ok(st == 404, "web API: another key cannot read it")
        ok(info.get("schedules") is True, "web API: the host offers the schedules tools")
        sched = {"tz": "America/Los_Angeles", "utc": "UTC-08:00", "chats": True,
                 "list": [{"name": "Old one", "when": "daily 06:00", "tools": True, "here": True,
                           "task": "Ask what I had for breakfast and log it. " + "x" * 300 + "\nTASK-END"}]}
        st, _, v3 = req("POST", "/tasks/v1/agent/tasks", {"task": "add a lunch check-in", "schedules": sched},
                        headers=H)
        for _ in range(30):
            st, _, v3 = req("GET", f"/tasks/v1/agent/tasks/{v3['id']}?wait=5", headers=H)
            if v3.get("status") not in ("starting", "running"):
                break
        st, _, res3 = req("GET", f"/tasks/v1/agent/tasks/{v3['id']}/result", headers=H)
        a3 = res3.get("answer", "")
        ok("SCHED schedules tools=schedule_add,schedule_remove,schedule_list" in a3 and "rules=True" in a3
           and "dupe=True" in a3,
           "schedules: a person with a home base gets the tools and the rules: " + a3[-300:])
        ok("OK:Suggested \"Lunch check-in\"" in a3 and "ERR:Not added: could not read" in a3
           and "ERR:Not added: schedules run at most every 15" in a3 and "OK:Removing \"Old one\" is suggested" in a3
           and "Lunch check-in (daily 12:30)" in a3 and "Old one (daily 06:00): Ask what I had for breakfast" in a3,
           "schedules: adds are checked as the home base would, removes and the list work")
        ops = res3.get("schedules") or []
        ok([o["op"] for o in ops] == ["add", "add", "add", "remove", "add"] and ops[0]["tools"] is True and ops[0]["chat"] == "this"
           and ops[1]["name"] == "Gym" and ops[1]["tools"] is False and ops[1]["chat"] == "new"
           and ops[0]["task"] == "Ask what I had for lunch." and ops[0]["quiet"] is False
           and ops[2]["name"] == "NVDA watch" and ops[2]["quiet"] is True,
           "schedules: the result carries what to set up: %s" % ops)
        ok('ERR:Not added: "old one" exists, and you have seen only the start' in a3
           and "OK:Old one (daily 06:00, tools, results come to this chat). Its whole task:" in a3 and " END|" in a3
           and "ERR:They have no schedule called that: Old one." in a3 and ops[4]["task"] == "Rewritten whole."
           and 'OK:Suggested "Old one" (daily 06:00, with tools), replacing' in a3,
           "schedules: changing one needs its whole task read first (the list shows only the start)")
        ok('OK:Suggested "NVDA watch" (every 15m, with tools, quiet: posted only when' in a3 and "qrule=True" in a3,
           "schedules: a quiet check can be asked for, and the rules say when")
        ok(res.get("schedules") == [] and "SCHED" not in res["answer"], "schedules: none without a home base")
        # time windows (2026-12-22): checked as the home base checks them, only offered when it runs them
        wp = local_ai_agent.when_problem
        ok(all(wp(w) == "" for w in ("weekdays 06:00-19:00 every 15m", "weekdays every 15m from 6am to 7pm",
                                     "mon,wed 9-5pm every 2h", "weekdays 9:00-17:00 hourly", "weekdays every 30m",
                                     "every 15m between 9 and 5pm", "daily 22:00-02:00 every 30m",
                                     "hourly :15", "every 30m", "weekdays 07:30")),
           "schedules: time windows and the old forms pass")
        ok(all(wp(w) for w in ("weekdays 06:00-19:00 every 5m", "weekdays 06:00-06:00 every 15m",
                               "funday 06:00-19:00 every 15m", "weekdays 25:00-19:00 every 15m", "every 15m sometime")),
           "schedules: bad windows are refused")
        ok("too old for time windows" in wp("weekdays 06:00-19:00 every 15m", False) and wp("every 30m", False) == "",
           "schedules: an older home base gets no window")
        base = dict(sched, list=[])
        ok("06:00-19:00 every 15m" in local_ai_agent.sched_rules(dict(local_ai_agent.sched_conf(base), windows=True))
           and "06:00-19:00" not in local_ai_agent.sched_rules(local_ai_agent.sched_conf(base))
           and local_ai_agent.sched_conf(dict(base, windows=True))["windows"] is True,
           "schedules: the rules offer windows only when the home base runs them")
        text, err = tool(good, "delegate_task", {"task": "an MCP caller", "schedules": sched, "wait_seconds": 60})
        ok(not err and "SCHED" not in text, "schedules: never for an MCP caller")
        st, _, _ = req("GET", "/tasks/v1/agent/info")
        ok(st == 401, "web API: needs a key")
        st, h, _ = req("OPTIONS", "/tasks/v1/agent/tasks")
        ok("DELETE" in h.get("Access-Control-Allow-Methods", ""), "web API: browsers may cancel")
        for x in (rid, v2["id"]):
            req("DELETE", f"/tasks/v1/agent/tasks/{x}", headers=H)

        # connected MCP servers: any address, any key, sealed to the key, access per connection
        import local_ai_vault
        HB = {"Authorization": "Bearer " + other}
        fb = f"http://127.0.0.1:{fbroker.server_address[1]}"
        CU = "/tasks/v1/agent/connections"
        st, _, cs = req("GET", CU, headers=HB)
        ok(st == 200 and cs["allowed"] and cs["connections"] == [] and cs["presets"],
           "connect: every key may connect its own servers")
        local_ai_connect.ALLOW_PRIVATE = False
        st, _, r = req("POST", CU, {"url": fb + "/open/mcp"}, headers=H)
        st2, _, r2 = req("POST", CU, {"url": "https://localhost/mcp"}, headers=H)
        local_ai_connect.ALLOW_PRIVATE = True
        ok(st == 400 and "https" in r["error"]["message"] and st2 == 400
           and "public" in r2["error"]["message"],
           "connect: only https on the public internet (never the host's own services or the LAN)")
        # a tailnet name opens only as the connecting key's own home base
        real_gai = local_ai_connect.socket.getaddrinfo
        fake_ips = {"hb.tail-test.ts.net": "100.101.102.103", "other.tail-test.ts.net": "100.101.102.104",
                    "lan.tail-test.ts.net": "192.168.1.5", "lo.tail-test.ts.net": "127.0.0.1"}

        def fake_gai(host, *a, **k):
            if str(host) in fake_ips:
                return [(local_ai_connect.socket.AF_INET, local_ai_connect.socket.SOCK_STREAM, 6, "", (fake_ips[str(host)], 443))]
            return real_gai(host, *a, **k)
        real_proof, real_probe = local_ai_connect.HOME_PROOF, local_ai_connect.mcp_probe
        local_ai_connect.socket.getaddrinfo = fake_gai
        local_ai_connect.ALLOW_PRIVATE = False
        try:
            proofs = []
            local_ai_connect.HOME_PROOF = lambda h, k: proofs.append((h, k)) or False
            st, _, r = req("POST", CU, {"url": "https://other.tail-test.ts.net/browser/mcp"}, headers=H)
            ok(st == 400 and "public" in r["error"]["message"] and proofs == [("other.tail-test.ts.net", good)],
               "connect: a tailnet name that is not the key's own home base is refused")
            ok(not local_ai_connect.home_base_proof("example.com", good)
               and not local_ai_connect.home_base_proof("lan.tail-test.ts.net", good),
               "connect: the home base proof needs a ts.net name on a tailnet address")
            local_ai_connect.HOME_PROOF = lambda h, k: True
            local_ai_connect.mcp_probe = lambda url, headers: {"status": 200, "www": "", "tools": [{"name": "x"}], "error": ""}
            st, _, r = req("POST", CU, {"url": "https://hb.tail-test.ts.net/browser/mcp", "name": "Home browser",
                                        "auth": "header", "header_value": "Bearer mtb_x", "access": "full"}, headers=H)
            ok(st == 200 and r["connected"] and "hb.tail-test.ts.net" in local_ai_connect.HOME_BASE_HOSTS,
               "connect: the key's own home base on the tailnet is added")
            local_ai_connect.HOME_BASE_HOSTS.clear()
            url, _, _ = srv.RequestHandlerClass.app.connect.forward_info(good, r["id"])
            ok(local_ai_connect.public_ip("hb.tail-test.ts.net") == "100.101.102.103",
               "connect: after a restart its name is allowed again when it is used")
            for bad in ("other.tail-test.ts.net", "lan.tail-test.ts.net", "lo.tail-test.ts.net"):
                local_ai_connect.HOME_BASE_HOSTS.add(bad) if bad != "other.tail-test.ts.net" else None
                try:
                    local_ai_connect.public_ip(bad)
                    ok(False, "connect: %s stays refused" % bad)
                except local_ai_connect.ConnectError:
                    ok(True, "connect: %s stays refused (only tailnet addresses, only proved names)" % bad)
            req("DELETE", CU + "/" + r["id"], headers=H)
        finally:
            local_ai_connect.socket.getaddrinfo = real_gai
            local_ai_connect.HOME_PROOF, local_ai_connect.mcp_probe = real_proof, real_probe
            local_ai_connect.HOME_BASE_HOSTS.clear()
            local_ai_connect.ALLOW_PRIVATE = True
        st, _, r = req("POST", CU, {"url": fb + "/open/mcp", "name": "Open Tools"}, headers=H)
        ok(st == 200 and r["connected"] and r["tools"] == 2 and r["id"] == "open-tools",
           "connect: an open server is added with its tool count")
        st, _, r = req("POST", CU, {"url": fb + "/keyed/mcp", "name": "Keyed", "auth": "header",
                                    "header_name": "X-Api-Key", "header_value": "wrong"}, headers=H)
        ok(st == 400 and "refused" in r["error"]["message"], "connect: a wrong API key is refused")
        st, _, r = req("POST", CU, {"url": fb + "/keyed/mcp", "name": "Keyed", "auth": "header",
                                    "header_name": "X-Api-Key", "header_value": "secret123"}, headers=H)
        ok(st == 200 and r["connected"], "connect: an API-key server is added")
        st, _, d = req("POST", CU, {"url": fb + "/mcp", "name": "Broker", "access": "full"}, headers=H)
        au = urllib.parse.urlsplit(d.get("url", ""))
        aq = {k: v[0] for k, v in urllib.parse.parse_qs(au.query).items()}
        ok(st == 200 and d["id"] == "broker" and not d["paste"] and aq.get("code_challenge_method") == "S256"
           and aq.get("redirect_uri") == "https://host.example/tasks/connect/callback",
           "connect: an OAuth server gets discovery, registration and a PKCE sign-in link")
        bc = http.client.HTTPConnection("127.0.0.1", fbroker.server_address[1], timeout=10)
        bc.request("GET", au.path + "?" + au.query)
        loc = bc.getresponse().getheader("Location")
        bc.close()
        st, _, page = req("GET", "/tasks/connect/callback?" + urllib.parse.urlsplit(loc).query)
        ok(st == 200 and "is connected" in page, "connect: the sign-in comes back and is stored")
        st, _, page = req("GET", "/tasks/connect/callback?code=x&state=forged")
        ok("does not match" in page, "connect: a forged or reused sign-in is refused")
        st, _, d = req("POST", CU, {"url": fb + "/mcp", "name": "Broker", "loopback": True}, headers=HB)
        lu = urllib.parse.urlsplit(d.get("url", ""))
        ok(st == 200 and d["paste"] and "localhost%3A53682" in d["url"], "connect: localhost sign-in when asked")
        bc = http.client.HTTPConnection("127.0.0.1", fbroker.server_address[1], timeout=10)
        bc.request("GET", lu.path + "?" + lu.query)
        landed = bc.getresponse().getheader("Location")
        bc.close()
        st, _, r = req("POST", CU + "/broker/finish", {"url": landed}, headers=H)
        ok(st == 400, "connect: another key cannot finish your sign-in")
        st, _, r = req("POST", CU + "/broker/finish", {"url": landed}, headers=HB)
        ok(st == 200 and r["ok"], "connect: the pasted address finishes it")
        sealed = list((ctmp / "connections").glob("*.sealed"))
        blob = b"".join(f.read_bytes() for f in sealed)
        ok(len(sealed) == 4 and not any(x in blob for x in (b"secret123", b"acc-1", b"acc-2", b"/keyed/mcp")),
           "connect: addresses, keys and tokens are sealed, nothing readable on disk")
        st, _, ca = req("GET", CU, headers=H)
        st, _, cb = req("GET", CU, headers=HB)
        ok([c["id"] for c in ca["connections"]] == ["broker", "keyed", "open-tools"]
           and [c["id"] for c in cb["connections"]] == ["broker"]
           and next(c for c in ca["connections"] if c["id"] == "broker")["access"] == "full",
           "connect: each key sees only its own connections")
        desc_a = [t for t in rpc(good, "tools/list")[2]["result"]["tools"]
                  if t["name"] == "delegate_task"][0]["description"]
        ok("Broker (full access)" in desc_a and "Open Tools (read-only)" in desc_a,
           "connect: the caller's AI is told about its connections and their access")
        text, err = tool(good, "delegate_task", {"task": "use my servers", "wait_seconds": 60})
        ok(not err and "CONN broker: tools=get_portfolio,place_equity_order portfolio=PORTFOLIO 42 via acc-2 order=PLACED" in text
           and "CONN keyed: tools=get_portfolio portfolio=PORTFOLIO 42 via key order=BLOCKED" in text
           and "CONN open-tools: tools=get_portfolio portfolio=PORTFOLIO 42 via open order=BLOCKED" in text
           and "fullrule=True" in text,
           "connect: full access passes everything; read-only hides and refuses write tools: " + text[-900:])
        ok("RO keyed: early=LISTFIRST other=BLOCKED batch=[5, 6]" in text
           and "RO open-tools: early=LISTFIRST other=BLOCKED batch=[5, 6]" in text,
           "connect: read-only refuses calls before a tool list, other methods, and answers a mixed batch whole")
        import ipaddress as _ip
        ok(not any(local_ai_connect.is_public(_ip.ip_address(a)) for a in ("64:ff9b::7f00:1", "fec0::1", "2002:7f00:1::1"))
           and local_ai_connect.is_public(_ip.ip_address("8.8.8.8")),
           "connect: NAT64, site-local and 6to4 addresses are not the internet (audit A6)")
        ok(broker_state["orders"] == 1 and broker_state["refreshes"] >= 1,
           "connect: only the full-access call reached a server; tokens refresh")
        text, err = tool(other, "delegate_task", {"task": "use mine", "wait_seconds": 60})
        ok(not err and "CONN broker:" in text and "order=BLOCKED" in text and "open-tools" not in text,
           "connect: another key's task gets only its own (read-only) connection")
        st, _, v = req("POST", CU + "/broker/settings", {"access": "read"}, headers=H)
        text, err = tool(good, "delegate_task", {"task": "again", "wait_seconds": 60})
        ok(v["access"] == "read" and "CONN broker: tools=get_portfolio portfolio" in text
           and broker_state["orders"] == 1, "connect: switching to read-only takes effect at once")
        # per-model levels (the broker's default is read-only by now)
        M4 = "local-ai-qwen4-35b-a3b-8bit"
        st, _, v = req("POST", CU + "/broker/settings", {"model_access": {M4: "full"}}, headers=H)
        text, err = tool(good, "delegate_task", {"task": "per model full", "wait_seconds": 60})
        ok(not err and v["model_access"] == {M4: "full"}
           and "CONN broker: tools=get_portfolio,place_equity_order" in text
           and "order=PLACED" in text.split("CONN broker:")[1].split(";")[0] and broker_state["orders"] == 2,
           "per model: a model set to full access gets every tool though the default is read-only")
        desc_m = [t for t in rpc(good, "tools/list")[2]["result"]["tools"]
                  if t["name"] == "delegate_task"][0]["description"]
        ok("Broker (read-only; full access with local-ai-qwen4-35b-a3b-8bit)" in desc_m,
           "per model: the caller's AI is told which model gets which level")
        st, _, v = req("POST", CU + "/broker/settings", {"model_access": {M4: "none"}}, headers=H)
        text, err = tool(good, "delegate_task", {"task": "per model none", "wait_seconds": 60})
        ok(not err and "CONN broker" not in text and "CONN keyed" in text,
           "per model: a model with no access does not get the server at all")
        try:
            srv.RequestHandlerClass.app.connect.forward_info(good, "broker", model=M4)
            refused = False
        except local_ai_connect.ConnectError as exc:
            refused = exc.status == 403
        ok(refused, "per model: the gateway refuses a server switched off for the task's model")
        st, _, v = req("POST", CU + "/broker/settings", {"model_access": {M4: "default"}}, headers=H)
        st2, _, _ = req("POST", CU + "/broker/settings", {"model_access": {M4: "admin"}}, headers=H)
        ok(v["model_access"] == {} and st2 == 400, "per model: back to the default; a bad level is refused")
        st, _, _ = req("DELETE", CU + "/open-tools", headers=H)
        st, _, ca = req("GET", CU, headers=H)
        ok(st == 200 and [c["id"] for c in ca["connections"]] == ["broker", "keyed"], "connect: remove deletes it")
        # two writers saving the same connection at once (a token refresh and a settings
        # change, or two first-use migrations) must not rename each other's temp file away
        _cs, _race_errs = srv.RequestHandlerClass.app.connect, []

        def _writer(i):
            try:
                for _ in range(25):
                    _cs._write(local_ai_connect.STORE / "race.sealed", bytes([i]) * 64)
            except Exception as exc:  # noqa: BLE001
                _race_errs.append(exc)
        _ths = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
        [x.start() for x in _ths]
        [x.join() for x in _ths]
        (local_ai_connect.STORE / "race.sealed").unlink()
        ok(not _race_errs and not list(local_ai_connect.STORE.glob("*.tmp")),
           "connect: parallel saves of one connection neither fail nor leave temp files")
        ok(local_ai_agent.strip_queue_notice(
            "[local-ai] Queued for m (position 7 in queue). The model may still be loading while another "
            "model holds memory; this reply will continue once it is admitted.\n\nHello") == "Hello",
           "agent answers: the router's queue notice is removed")
        owner_a = hashlib.sha256(good.encode()).hexdigest()
        (ctmp / "connections" / "robinhood.client.json").write_text(json.dumps({
            "client_id": "rh-client", "redirect_uri": "http://localhost:53682/callback"}))
        (ctmp / "connections" / f"robinhood.{owner_a}.sealed").write_bytes(local_ai_vault.seal(
            local_ai_vault.pub_for(good), json.dumps({"access_token": "old", "refresh_token": "r"}).encode(),
            f"connection:robinhood:{owner_a}".encode()))
        st, _, ca = req("GET", CU, headers=H)
        rh = next((c for c in ca["connections"] if c["id"] == "robinhood"), {})
        ok(rh.get("connected") and rh.get("access") == "read" and rh.get("paste")
           and not (ctmp / "connections" / f"robinhood.{owner_a}.sealed").exists(),
           "connect: an older Robinhood connection moves over (read-only until switched)")
        ok(not list(local_ai_agent.WORK_ROOT.glob("agent_*")), "no task folders left behind")
        ok(not local_ai_agent._ps_tagged("agent_"), "no task processes left behind")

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
    ok(st == 200 and len(obj["result"]["tools"]) == 5, "MCP with the access token")
    text, err = tool(tok["access_token"], "delegate_task", {"task": "via oauth", "wait_seconds": 10, "mode": "text"})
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
    fcomfy.shutdown()
    fbroker.shutdown()
    shutil_rm = __import__("shutil").rmtree
    shutil_rm(ctmp, ignore_errors=True)
    srv.shutdown()
    import shutil
    shutil.rmtree(agent_tmp, ignore_errors=True)
    print(f"selftest ok: {checks[0]} checks" + ("" if agent_on else " (agent mode skipped: not macOS)"))


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="Local AI task server (MCP)")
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
    try:
        srv.RequestHandlerClass.app.agents.start_services()
    except Exception:
        log.exception("agent mode is unavailable (text tasks still work)")
    log.info("Local AI task server %s on 127.0.0.1:%d, public %s, router %s",
             VERSION, cfg.port, cfg.resource, cfg.router)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
