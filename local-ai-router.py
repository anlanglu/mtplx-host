#!/usr/bin/env python3
"""
local-ai-router.py — FIFO admission, queueing, and model swapping for Local AI.

Why this exists
---------------
The launcher (local-ai-serve.sh) starts one oMLX daemon per model on a fixed port.
OpenCode talks to those ports directly, so nothing stops two sessions from
loading 160 GB of models onto a 128 GB machine. This router sits in front of
the daemons and makes one decision per request:

    can this request fit right now?
        yes -> forward it to the model's daemon (starting it if needed)
        no  -> leave it at the front of a strict FIFO queue, evict idle
               models, and admit it once enough memory is free

Strict FIFO is deliberate: a 68 GB qwen4ou8 request cannot be starved by a
steady stream of requests to smaller models, because later requests are not admitted while an
earlier one is waiting.

One exception is the fast lane: a small model whose conf sets FAST_LANE=yes.
It is kept loaded, and its requests may go ahead of the queue, but only when
that cannot delay the head: the head fits beside it now, or the head is waiting
for other work and fits beside the whole fast lane once that work ends. Whenever the head (a chat request
or a media lease) is short of memory, the fast model takes no new requests, is
the first model unloaded, and a busy fast model is waited for rather than
unloading a bigger model. It is reloaded once nothing big is waiting. No model
uses it since 2026-12-08: the 9B fast lane (qwen35u) was retired and removed,
being no faster than qwen4ou once loaded and much weaker. The mechanism stays
for a future model.

Media leases (image, video, 3D, ComfyUI) are background work, like background
chat jobs (2026-12-10, the owner's request): a lease waits while a chat is
going, meaning a chat (not a background chat job) is queued or running, or one
answered in the last CHAT_GRACE_S (2 min). It joins the regular queue in
arrival order once it has waited lease_promote_s (15 min, the same as
--chat-job-promote), so it always runs. Background chat jobs and leases go in
arrival order among themselves. An idle lease (ComfyUI between jobs) is asked
to hand its memory back while a chat is going. A running media job is not
stopped, except a video (2026-12-15, the owner's choice): a lease whose holder
says it may be paused is asked to step aside when a chat is queued and cannot
fit, and its job carries on later from its last saved step (see
_request_pause).
Model loads and unloads run on a worker thread, one at a time, so requests to
models that are already loaded keep being admitted while another one loads.

Memory model
------------
    cost(request) = base(model) + kv_bytes_per_token * tokens

`base` is the resident weight/runtime footprint. `tokens` is the estimated
prompt plus the requested output, capped at the model's context. KV rates are
q8 values derived from each pack's config.json (full-attention layers only).
The ledger is the primary guard; system free memory and the macOS pressure
level are secondary guards.

Usage
-----
    local-ai-router.py serve [--host 127.0.0.1] [--port 8100] [--dry-run]
    local-ai-router.py status
    local-ai-router.py models
    local-ai-router.py model list|set <key> <class>   (per-model access class)
    local-ai-router.py key add|rm|list|show|classes    (per-key class grants)
    local-ai-router.py estimate --model qwen48 --prompt-tokens 60000 --max-tokens 16000
    local-ai-router.py selftest

Model access has four classes: unrestricted (every key), testing (every
key except those granted fewer classes), restricted (only keys
explicitly granted it, e.g. the owner's and the admin key), and
deprecated (models on their way out: the admin key only; it can never be
granted to a named key).

OpenCode should point each provider at http://127.0.0.1:8100/<provider>/v1,
for example http://127.0.0.1:8100/local-ai-qwen48/v1. The router strips the provider
prefix, maps the model id to a pack, and queues or forwards from there.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
# Where the launcher and model-config live: next to this file, so the checkout
# can sit anywhere (on the host it is ~/repos/local-ai-host).
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
try:  # background chat jobs (local_ai_chatjobs.py); the router runs without them
    import local_ai_chatjobs
except Exception:  # noqa: BLE001
    local_ai_chatjobs = None
import local_ai_keys  # key requests and key replacement (keys made in the person's browser)
# One launcher for every model; per-model settings live in model-config/.
LAUNCHER = SCRIPTS / "local-ai-serve.sh"
MODEL_CONFIG_DIR = SCRIPTS / "model-config"
RUN_DIR = HOME / ".local_ai" / "run"
LOG_DIR = HOME / ".local_ai" / "logs"
PID_FILE = RUN_DIR / "local-ai-router.pid"
KEYS_FILE = HOME / ".local_ai" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".local_ai" / "router.key"

# Model access classes. Each model belongs to exactly one class, recorded
# per spec key in MODEL_CLASSES_FILE; models missing from that file are
# "unrestricted". Each key entry may carry a "classes" grant listing the
# classes it may use; keys without a grant get DEFAULT_KEY_CLASSES, so a
# fresh key can use unrestricted and testing models but not restricted
# ones. The admin key and --no-auth bypass class gating entirely.
MODEL_CLASSES_FILE = HOME / ".local_ai" / "model-classes.json"
MODEL_CLASSES = ("unrestricted", "testing", "restricted", "deprecated")
# Classes only the admin key may use: never grantable to a named key, and
# ignored if one shows up in a key's grant (e.g. a hand-edited keys file).
ADMIN_ONLY_CLASSES = ("deprecated",)
DEFAULT_MODEL_CLASS = "unrestricted"
DEFAULT_KEY_CLASSES = ("unrestricted", "testing")
KEY_PREFIX = "mtr_"
# Browsers: the website's chat page (timeshare-website chat.html, luckysourdough.com) calls
# the router directly with the visitor's key. Only these origins get CORS headers; keys are
# bearer tokens, never cookies, so nothing is sent on a visitor's behalf by another site.
CORS_ORIGINS = tuple(o.strip().rstrip("/") for o in os.environ.get(
    "LOCAL_AI_CORS_ORIGINS", "https://luckysourdough.com,https://www.luckysourdough.com").split(",")
    if o.strip())
CORS_ALLOW_HEADERS = ("Authorization, Content-Type, x-local-ai-resume, x-local-ai-session-id, x-local-ai-client, "
                      # a chat page loaded before the rename (2026-12-22) sends the old names
                      "x-mtplx-resume, x-mtplx-session-id, x-mtplx-client")
# Header names before the rename (2026-12-22): older OpenCode plugins, home bases and chat pages
# send x-mtplx-<name>. Each is read as x-local-ai-<name> (Handler.parse_request).
OLD_HEADER, HEADER = "x-mtplx-", "x-local-ai-"


def old_header_names(headers) -> None:
    """Add x-local-ai-<name> for each x-mtplx-<name> the request has (unless it has both)."""
    for k, v in list(headers.items()):
        if k.lower().startswith(OLD_HEADER):
            new = HEADER + k[len(OLD_HEADER):].lower()
            if headers.get(new) is None:
                headers[new] = v
# Forwarded upstream without these; client credentials stop at the router.
STRIP_HEADERS = (
    "host", "content-length", "connection", "transfer-encoding",
    "authorization", "x-api-key",
)

# ---------------------------------------------------------------------------
# Model catalogue
# ---------------------------------------------------------------------------
# One Spec per model-config/<key>.conf, built by load_specs() below: the
# router reads the same files the launcher sources, so each model's memory
# estimate lives in exactly one place.
#
#   base_gb   resident weights + runtime overhead, no conversation KV
#             (conf: BASE_GB)
#   kv_kib    q8 KV cache per token, from config.json full-attention layers
#             (e.g. 16 layers x 2 x 4 kv heads x 256 head_dim x 1 byte
#             = 32 KiB) (conf: KV_KIB)
#   parallel  the launcher's default concurrent decode width
#             (conf: PARALLEL)


@dataclass(frozen=True)
class Spec:
    key: str
    provider: str
    port: int
    pack: str
    model_id: str
    base_gb: float
    kv_kib: float
    parallel: int
    context: int
    output: int
    note: str = ""
    extra_files: tuple[str, ...] = ()
    # Org the weights live under on disk; the path is
    # ~/.local_ai/models/{model_org}--{pack}. Defaults to the Youssofal packs,
    # but a checkpoint pulled from another publisher (e.g. vanch007)
    # sets MODEL_ORG in its conf so the router finds the right directory.
    model_org: str = "Youssofal"
    # False when the engine serves text only (conf: VISION=no). Requests
    # carrying images are refused up front instead of failing in the engine
    # with an error clients keep retrying.
    vision: bool = True
    # conf FAST_LANE=yes: kept loaded and allowed ahead of the queue (see the
    # module docstring). At most one model should set it.
    fast_lane: bool = False
    # conf REASONING_EFFORTS="low medium high xhigh": the only reasoning_effort values the model's
    # chat template names, weakest first (Muse Glimmer always reasons; other values reach it as
    # unknown strengths). Empty = pass whatever the client sends. See effort_fix.
    efforts: tuple[str, ...] = ()

    @property
    def base_bytes(self) -> int:
        return int(self.base_gb * 1_000_000_000)

    @property
    def path(self) -> Path:
        return HOME / ".local_ai" / "models" / f"{self.model_org}--{self.pack}"


def read_conf(path: Path) -> dict[str, str]:
    """Parse one model-config/<key>.conf file.

    Conf files are shell snippets sourced by local-ai-serve.sh; this reads
    only plain top-level KEY=VALUE assignments and ignores comments, which
    is all the router needs from them.
    """
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        if not name.replace("_", "").isalnum():
            continue  # shell syntax like `if [ "$X" = 1 ]; then`
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


# Settings every conf file must declare for the router to schedule it.
# A conf missing one fails loading loudly, same as in local-ai-serve.sh.
SPEC_REQUIRED_KEYS = (
    "NAME", "PACK", "PORT", "MODEL_ID", "PROVIDER", "CONTEXT_WINDOW",
    "KV_QUANT", "PARALLEL", "BASE_GB", "KV_KIB", "MAX_OUTPUT",
)


def load_specs(
    config_dir: Path = MODEL_CONFIG_DIR,
) -> tuple[Spec, ...]:
    """Build the model catalogue from model-config/<key>.conf files."""
    confs = sorted(config_dir.glob("*.conf"))
    if not confs:
        raise SystemExit(f"no model configs in {config_dir}")
    specs = []
    for conf in confs:
        c = read_conf(conf)
        missing = [k for k in SPEC_REQUIRED_KEYS if k not in c]
        if missing:
            raise SystemExit(f"{conf.name} does not set {', '.join(missing)}")
        specs.append(Spec(
            key=conf.stem,
            provider=c["PROVIDER"],
            port=int(c["PORT"]),
            pack=c["PACK"],
            model_id=c["MODEL_ID"],
            base_gb=float(c["BASE_GB"]),
            kv_kib=float(c["KV_KIB"]),
            parallel=int(c["PARALLEL"]),
            context=int(c["CONTEXT_WINDOW"]),
            output=int(c["MAX_OUTPUT"]),
            note=c.get("NOTE", ""),
            # CHECK_FILES lists every file the pack must ship before it
            # can serve; a conf without it falls back to
            # REQUIRED_MODEL_FILES in preflight().
            extra_files=(
                tuple(c["CHECK_FILES"].split()) if "CHECK_FILES" in c else ()
            ),
            model_org=c.get("MODEL_ORG", "Youssofal"),
            vision=c.get("VISION", "yes").strip().lower()
            not in ("no", "false", "0", "off"),
            fast_lane=c.get("FAST_LANE", "no").strip().lower()
            in ("yes", "true", "1", "on"),
            efforts=tuple(c.get("REASONING_EFFORTS", "").lower().split()),
        ))
    # Port order keeps the same catalogue order as the old hardcoded tuple.
    return tuple(sorted(specs, key=lambda s: s.port))


SPECS: tuple[Spec, ...] = load_specs()

BY_KEY = {s.key: s for s in SPECS}
# The 6-bit Qwen4 packs were retired 2026-12-14 (owner: "retire both of the 6 bit models ... make
# qwen48 default"). A request that still names one (by provider path or model id: an OpenCode
# config from before the installer that removed them) is answered by its 8-bit successor, the same
# base model in the same access class, under the successor's own id (oMLX answers to no other),
# until the person re-runs the installer with --update. Never listed in /router/models.
# Providers and model ids start with PREFIX; until the rename (2026-12-22) they started with
# OLD_PREFIX, and every retired model was only ever known by its old name.
PREFIX, OLD_PREFIX = "local-ai-", "mtplx-"
RETIRED_TO = {OLD_PREFIX + k: v for k, v in {
    "qwen4": "qwen48", "qwen4-35b-a3b": "qwen48",
    "qwen4ou": "qwen4ou8", "qwen4-35b-a3b-openuncensored": "qwen4ou8",
    # Retired 2026-12-22 (owner: "Let's retire inkling and the Gemma models"): each goes to the
    # default model of its access class, as above.
    "inkling": "qwen48", "inkling-2-mini-optimized-quality": "qwen48",
    "gemma4": "qwen48", "gemma-4-31b": "qwen48",
    "gemma4u": "qwen4ou8", "gemma-4-26b-a4b-uncensored": "qwen4ou8",
}.items() if v in BY_KEY}
# The rename (2026-12-22): an OpenCode config written before it names each current model by
# its old provider and model id. Answered the same way (renamed_to), until the person runs --update.
DEFAULT_KEY = "qwen48" if "qwen48" in BY_KEY else (SPECS[0].key if SPECS else "")  # bare GETs
BY_PROVIDER = {s.provider: s for s in SPECS}
BY_MODEL_ID = {s.model_id: s for s in SPECS}
# Accept a "provider/model" body too.
BY_MODEL_ID.update({f"{s.provider}/{s.model_id}": s for s in SPECS})

# Non-chat capabilities gated by the same classes; enforced by the job
# services themselves via local_ai_access.py.
# "comfy" is the ComfyUI wrapper (local_ai_comfy_secure.py checks it). It was
# missing here until 2026-12-08, so `model set` dropped its entry from the file
# and ComfyUI became unrestricted for ~1.5 h (no job ran meanwhile).
# "studio" is local-ai-studio.py. "image" went with the image service (retired 2026-12-19;
# its model-classes.json entry was removed 2026-12-22).
MEDIA_CAPABILITIES = ("video", "3d", "comfy", "studio")

# Retired services whose Funnel path is gone: their requests reach the router (Funnel's "/"),
# which answers 410 with where to go instead (Handler._retired_route).
RETIRED_PATHS = (
    ("/image", "The host's image service was retired on 2026-12-19. Make, edit, upscale and "
               "review pictures with the ComfyUI tools (comfyui): re-run the Local AI installer "
               "with --update to get them and drop the old image tools."),
)

DEFAULT_PORT = 8100
DEFAULT_BUDGET_GB = 100.0    # was 90 until 2026-11
DEFAULT_MARGIN_GB = 6.0      # headroom for macOS + OpenCode
# Stop an idle daemon after 2 hours (15 minutes until 2026-12-08). Memory is
# reclaimed on demand anyway (_victim, LRU), and stopping an idle model then
# costs ~2 s, while a reload costs ~11 s. 2026-12-05..08, the pauses that ended
# in a reload after an idle stop were nearly all 15 min to 2 h long.
DEFAULT_IDLE_S = 7200.0
DEFAULT_MAX_WAIT_S = 3600.0  # give up on a queued request after an hour
DEFAULT_MAX_QUEUE = 64       # refuse new work rather than buffer without bound
DEFAULT_TIMEOUT_S = 3600.0   # backend socket timeout
PAGE_SIZE = 16384

log = logging.getLogger("local-ai-router")


# ---------------------------------------------------------------------------
# Small OS probes
# ---------------------------------------------------------------------------


def _run(cmd: list[str], timeout: float = 10.0) -> str:
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return p.stdout
    except Exception:
        return ""


def vm_stat_pages() -> dict[str, int]:
    out = _run(["vm_stat"])
    pages: dict[str, int] = {}
    for line in out.splitlines():
        m = re.match(r"(.+?):\s+([0-9]+)\.", line)
        if m:
            pages[m.group(1).strip().lower()] = int(m.group(2))
    return pages


def system_available_bytes() -> int:
    """Free + reclaimable pages, the closest macOS equivalent of MemAvailable."""
    p = vm_stat_pages()
    if not p:
        return 0
    free = p.get("pages free", 0)
    inactive = p.get("pages inactive", 0)
    speculative = p.get("pages speculative", 0)
    purgeable = p.get("pages purgeable", 0)
    return (free + inactive + speculative + purgeable) * PAGE_SIZE


def pressure_level() -> int:
    out = _run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
    try:
        return int(out.strip())
    except ValueError:
        return 1


def swap_used_bytes() -> int:
    out = _run(["sysctl", "-n", "vm.swapusage"])
    m = re.search(r"used\s*=\s*([0-9.]+)([MG])", out)
    if not m:
        return 0
    value = float(m.group(1))
    return int(value * (1024**3 if m.group(2) == "G" else 1024**2))


def port_is_up(port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/v1/models", timeout=timeout
        ) as r:
            return r.status == 200
    except Exception:
        return False


def listener_pid(port: int) -> int | None:
    out = _run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"])
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


_UNIT = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}


def process_footprint(port: int) -> int:
    pid = listener_pid(port)
    if not pid:
        return 0
    out = _run(["footprint", "-p", str(pid)], timeout=20)
    m = re.search(r"phys_footprint:\s*([0-9.]+)\s*(TB|GB|MB|KB|B)", out)
    if m:
        return int(float(m.group(1)) * _UNIT[m.group(2)])
    out = _run(["ps", "-o", "rss=", "-p", str(pid)])
    try:
        return int(out.strip()) * 1024
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# Request estimation
# ---------------------------------------------------------------------------


def _content_chars(content) -> tuple[int, int]:
    """Return (text characters, image count) for an OpenAI message content."""
    if content is None:
        return 0, 0
    if isinstance(content, str):
        return len(content), 0
    chars = images = 0
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                chars += len(str(part))
                continue
            kind = part.get("type")
            if kind in ("image_url", "input_image", "image"):
                images += 1
            elif kind in ("text", "input_text"):
                chars += len(str(part.get("text", "")))
            else:
                chars += len(json.dumps(part, separators=(",", ":")))
    return chars, images


def as_bool(v) -> bool:
    """A JSON flag: true/false, 1/0, or the strings "true"/"false" (bool("false") is True: review Q12)."""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _messages(body) -> list:
    """The request's messages, or [] if it has none or they are not a list ("messages": 5 raised
    a TypeError before the handler's try, and the caller got a dropped connection: review Q9)."""
    m = body.get("messages") if isinstance(body, dict) else None
    return m if isinstance(m, list) else []


def count_images(body: dict) -> int:
    """Number of image parts across all chat messages in a request."""
    return sum(
        _content_chars(m.get("content"))[1]
        for m in _messages(body)
        if isinstance(m, dict)
    )


def estimate_tokens(body: dict, spec: Spec) -> tuple[int, int, int]:
    """Estimate (total tokens, prompt tokens, reserved output tokens)."""
    chars = images = 0

    for msg in _messages(body):
        if not isinstance(msg, dict):
            continue
        c, i = _content_chars(msg.get("content"))
        chars += c
        images += i
        # tool calls and results live in these fields
        for key in ("tool_calls", "function_call", "name", "tool_call_id"):
            if msg.get(key):
                chars += len(json.dumps(msg[key], separators=(",", ":")))

    for key in ("prompt", "input", "system", "instructions"):
        value = body.get(key)
        if isinstance(value, str):
            chars += len(value)
        elif value:
            chars += len(json.dumps(value, separators=(",", ":")))

    if body.get("tools"):
        chars += len(json.dumps(body["tools"], separators=(",", ":")))
    if body.get("response_format"):
        chars += len(json.dumps(body["response_format"], separators=(",", ":")))

    # 2.8 chars/token is deliberately pessimistic: code and JSON often run
    # closer to 3 chars/token, and overestimating only costs queue time.
    prompt = int(chars / 2.8 * 1.10) + 1
    prompt += images * 1024

    requested = body.get("max_tokens")
    if requested is None:
        requested = body.get("max_completion_tokens")
    try:
        requested = int(requested) if requested is not None else spec.output
    except (TypeError, ValueError):
        requested = spec.output
    requested = max(0, min(requested, spec.output))

    total = min(prompt + requested, spec.context)
    return max(total, 1), prompt, requested


def kv_bytes(tokens: int, spec: Spec) -> int:
    """KV cache for one request plus per-request runtime overhead."""
    raw = tokens * spec.kv_kib * 1024
    return int(raw * 1.10) + 256 * 1024 * 1024


# For a conf without CHECK_FILES (every conf has one). This was the MTPLX engine's pack list
# (mtplx_runtime.json, mtp.safetensors) until that engine went, 2026-12-22.
REQUIRED_MODEL_FILES = (
    "config.json",
    "tokenizer_config.json",
    "model.safetensors.index.json",
)


def preflight(spec: Spec) -> str | None:
    """Return why a pack cannot be served yet, or None if it looks complete.

    This runs *before* eviction, so an unfinished download cannot make the
    router stop four healthy models and then fail to load the new one.
    """
    path = spec.path
    if not path.is_dir():
        return f"model directory missing: {path}"
    # A conf that lists CHECK_FILES decides exactly what must exist; a
    # raw checkpoint from another publisher lists only the files it
    # actually ships. Without CHECK_FILES the default pack file list applies.
    required = spec.extra_files or REQUIRED_MODEL_FILES
    missing = [
        f for f in required
        if not (path / f).is_file()
    ]
    if missing:
        return (
            "model is incomplete: missing "
            + ", ".join(missing)
            + " (download still running?)"
        )
    if any(path.glob("*.incomplete")):
        return "model is incomplete: download shards are still being written"
    return None


# ---------------------------------------------------------------------------
# Router state
# ---------------------------------------------------------------------------


@dataclass
class ModelState:
    spec: Spec
    status: str = "stopped"          # stopped | starting | ready | stopping
    active: int = 0
    base_bytes: int = 0
    last_used: float = 0.0
    retry_after: float = 0.0
    error: str = ""


@dataclass
class Pending:
    seq: int
    key: str
    tokens: int
    body: bytes
    backend_path: str
    headers: dict[str, str]
    created: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    admitted: bool = False
    cost: int = 0
    error: str = ""
    client: str = "local"
    provider: str = ""
    model_id: str = ""
    # Context/memory facts gathered along the way, copied into usage lines.
    meta: dict = field(default_factory=dict)


def queue_notice_wanted(headers) -> bool:
    """False when the client asked for no "[local-ai] Queued for ..." text in the
    stream (header x-local-ai-quiet: 1; the agent gateway sends it)."""
    return (headers.get("x-local-ai-quiet") or "").strip() not in ("1", "true", "yes")


# The "[local-ai] Queued for ..." line (_wait_streaming) can only reach OpenCode inside the
# assistant's text, so clients send it back as part of the conversation. Take it out of
# earlier assistant messages before the model sees them: a model copied it as its whole
# reply (2026-12-10, after a turn that held only the notice), and long chats carried
# hundreds of copies. Deterministic, so the prompt cache still matches turn to turn.
# Chats from before the rename (2026-12-22) carry it as "[mtplx] Queued for ...".
QUEUE_NOTICE_RE = re.compile(r"\[(?:local-ai|mtplx)\] Queued for [^\n]*?once it is admitted\.[ \t]*(?:\n\n?)?")
QUEUE_NOTICE_TAGS = ("[local-ai] Queued for", "[mtplx] Queued for")


def _has_notice(text: str) -> bool:
    return any(t in text for t in QUEUE_NOTICE_TAGS)


def _no_notice(text: str) -> str:
    return QUEUE_NOTICE_RE.sub("", text) if _has_notice(text) else text


def strip_queue_notices(body: dict) -> bool:
    """Remove the router's queue notice from assistant messages in a chat request.
    An assistant message left with no text and no tool calls is dropped. True if changed."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list) or not any(
            isinstance(m, dict) and m.get("role") == "assistant"
            and _has_notice(json.dumps(m.get("content"), ensure_ascii=False))
            for m in msgs):
        return False
    out = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "assistant":
            c = m.get("content")
            if isinstance(c, str):
                m = dict(m, content=_no_notice(c))
                empty = not m["content"].strip()
            elif isinstance(c, list):
                parts = []
                for part in c:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        t = _no_notice(part["text"])
                        if t.strip() or t == part["text"]:
                            parts.append(dict(part, text=t))
                    else:
                        parts.append(part)
                m = dict(m, content=parts)
                empty = not parts
            else:
                empty = False
            if empty and not m.get("tool_calls"):
                continue
        out.append(m)
    body["messages"] = out
    return True


def usage_extra(req: "Pending", *names: str) -> dict:
    """Subset of req.meta that UsageEntry knows, for **-expansion."""
    return {n: req.meta[n] for n in names if n in req.meta}


def _count(v) -> int:
    """An engine's token count; anything that is not a number counts 0 (int("1,024") ended a
    healthy stream: review Q13)."""
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def take_usage(obj, tap: dict) -> None:
    """Remember the engine's own token counts from a response/SSE object."""
    u = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(u, dict):
        return
    tap["real_prompt"] = _count(u.get("prompt_tokens"))
    tap["real_completion"] = _count(u.get("completion_tokens"))
    d = u.get("prompt_tokens_details")
    d = d if isinstance(d, dict) else {}
    tap["real_cached"] = _count(d.get("cached_tokens") or u.get("cached_tokens"))
    # The oMLX engine reports its own timings; keep them for the speed log.
    if "generation_tokens_per_second" in u:
        tap["_eng"] = {k: u.get(k) for k in (
            "time_to_first_token", "total_time", "prompt_tokens_per_second",
            "generation_tokens_per_second")}


def write_engine_log(port: int, tap: dict) -> None:
    """Append one speed record to request-log-<port>.jsonl for engines (oMLX)
    that do not write their own. The dashboard reads that file. No message
    text, only numbers."""
    eng = tap.pop("_eng", None)
    if not eng:
        return
    try:
        rec = {
            "logged_at_s": time.time(),
            "prompt_tokens": tap.get("real_prompt", 0),
            "cached_tokens": tap.get("real_cached", 0),
            "completion_tokens": tap.get("real_completion", 0),
            "ttft_s": eng.get("time_to_first_token") or 0,
            "request_elapsed_s": eng.get("total_time") or 0,
            "prompt_tps": eng.get("prompt_tokens_per_second") or 0,
            "decode_tok_s": eng.get("generation_tokens_per_second") or 0,
            "source": "router",
        }
        with open(LOG_DIR / f"request-log-{port}.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:  # noqa: BLE001
        pass


# A lease reserves a slice of the memory budget for a non-LLM job (image,
# video, 3D generation). Those services are not router models, but their
# working sets are far larger than a chat model's, so they ask the router
# for memory first; the router evicts idle chat models to make room, and
# chat requests wait while a lease holds the memory. Leases expire unless
# the holder keeps polling, so a crashed service cannot pin memory.
# A queued request that has waited this long while the router is idle skips
# the macOS pressure / free-memory gates (see Router._starved).
STARVE_OVERRIDE_S = 120.0
# Fast lane: the model is reloaded only when this much memory would still be
# free beyond it (so the next ordinary request does not unload it again at
# once), not sooner than this after it was unloaded, and the check runs at
# most this often.
FAST_RELOAD_HEADROOM_GB = 8.0
FAST_RELOAD_COOLDOWN_S = 30.0
FAST_RELOAD_CHECK_S = 5.0
LEASE_TTL_S = 120.0
MAX_LEASE_GB = 120.0
# A lease poll may ask the router to hold its answer until the lease is granted,
# for at most this long (GET /router/lease/<id>?wait=N). Before 2026-12-08 the
# client asked every 3 s, so a media job sat ~3 s after its grant doing nothing.
LEASE_POLL_MAX_WAIT_S = 30.0
# Media is background work (2026-12-10). A media lease (image, video, 3D,
# ComfyUI) waits while a chat is going: a chat request (not a background chat
# job) is queued or running, or one finished less than CHAT_GRACE_S ago, since
# the person's next turn usually follows (95% of the pauses between turns were
# under 2 min, 91% under 30 s, 2026-12-03..10). An image job takes 52 GB, so it
# unloads the chat model: on 2026-12-10, with an image batch running all day,
# the chats that overlapped an image job waited a median 27 s and 83 of 92
# reloaded their model, against 0 s for the rest. The first version
# (2026-12-08) let chat go first for only 3 min and protected a chat model for
# only 30 s after it answered. A lease that has waited lease_promote_s
# (LEASE_PROMOTE_S, set from --chat-job-promote, like background chat jobs)
# joins the regular queue in arrival order, so it always runs.
CHAT_GRACE_S = 120.0
RESTART_LIMIT_S = 600.0             # a queued restart waits at most this long for running requests
LEASE_PROMOTE_S = 900.0
# A voice step for a chat page (Studio's /v1/voice: speech to text for the message box, a reply
# read aloud) is part of that chat, not background media (2026-12-18): its lease is "interactive"
# and does not wait while chats are going. It still needs the memory (it can stop an idle model
# like a chat request, and asks a pausable video or ComfyUI job to step aside), and goes in arrival
# order with the chat queue. Only small steps qualify (speech to text 7 GB, speech 12 GB); a bigger
# lease asking for it is an ordinary one. Only the host's services can take leases (admin key).
INTERACTIVE_MAX_GB = 16.0


@dataclass
class Lease:
    id: str
    name: str
    need: int
    client: str
    created: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    granted_at: float = 0.0
    status: str = "queued"          # queued | granted
    # A holder that is between jobs may mark its lease idle. An idle lease is kept (so the next
    # job starts warm) only while nobody else needs the memory: when a request or another lease
    # is waiting and nothing else can be evicted, the router sets ``reclaim`` and the holder
    # releases it at its next poll (see Router._request_idle_lease_release).
    idle: bool = False
    reclaim: bool = False
    yielded: bool = False           # logged once that it let chat go first
    # A holder that can stop its job and carry on later (the video service: the engine saves
    # its progress after every step) says when stopping now would be acceptable. While a chat
    # is queued and cannot fit, the router sets ``reclaim`` on such a lease; the holder stops
    # the job, releases the lease and queues a new one (see Router._request_pause).
    pausable: bool = False
    # Granted while a chat was going, because it had waited lease_promote_s. The holder should
    # then make some progress before it says it may be paused again, or a steady trickle of
    # chats could keep it from ever finishing.
    forced: bool = False
    # Part of a chat (a voice step for a chat page, INTERACTIVE_MAX_GB at most): it does not wait
    # while chats are going, and may go ahead of a media lease that does.
    interactive: bool = False


# ---------------------------------------------------------------------------
# Usage tracking
# ---------------------------------------------------------------------------

USAGE_LOG_FILE = LOG_DIR / "usage.jsonl"


@dataclass
class UsageEntry:
    seq: int
    key: str                # user name
    provider: str
    model_id: str
    status: str             # queued | admitted | ttft | done | error | timeout | cancelled
    client: str
    request_start: float    # when request arrived
    admission_time: float = 0.0
    ttft_time: float = 0.0
    response_end: float = 0.0
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    duration_s: float = 0.0
    ttft_s: float = 0.0
    throughput: float = 0.0  # tokens/sec (output tokens / generation time)
    error: str = ""
    # --- context and memory tracking (all optional; absent on old lines) ---
    est_prompt: int = 0      # router's pre-flight prompt estimate (tokens)
    est_output: int = 0      # output tokens reserved (max_tokens or default)
    ctx_limit: int = 0       # the model's configured CONTEXT_WINDOW
    images: int = 0          # image parts in the request
    queue_depth: int = 0     # requests already waiting when this one arrived
    reserve_gb: float = 0.0  # KV reservation granted at admission
    used_gb: float = 0.0     # router's total reserved GB right after admission
    cold_start: bool = False # this request made the router load its model
    evicted: str = ""        # models stopped to make room for this request
    real_prompt: int = 0     # prompt tokens as counted by the engine
    real_completion: int = 0 # completion tokens as counted by the engine
    real_cached: int = 0     # prompt tokens served from the prefix cache
    # Requests tagged by the caller via `x-local-ai-purpose` (e.g. the plugin's
    # prompt enhancer). None on normal requests, so nothing extra is logged.
    purpose: str | None = None


class UsageLogger:
    """Thread-safe, append-only JSONL usage logger."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        USAGE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Touch the file so it exists
        USAGE_LOG_FILE.touch()

    def record(self, entry: UsageEntry) -> None:
        """Never raises: a usage line that cannot be written (a full disk) must not fail or
        leak the request it describes (audit R3)."""
        try:
            line = json.dumps(
                {k: v for k, v in entry.__dict__.items() if v is not None},
                default=str,
            )
            with self._lock:
                with open(USAGE_LOG_FILE, "a") as f:
                    f.write(line + "\n")
                    f.flush()
                    os.fsync(f.fileno())
        except Exception as exc:  # noqa: BLE001
            log.warning("usage log write failed: %s", exc)

    def recent(self, limit: int = 50, key_filter: str | None = None,
               days: int | None = None) -> list[dict]:
        # read without the lock: request admission records usage under it (audit R2), and a
        # half-written last line is simply skipped below
        try:
            lines = USAGE_LOG_FILE.read_text().splitlines()
        except OSError:
            return []

        cutoff: float | None = None
        if days is not None:
            cutoff = time.time() - days * 86400

        # A request writes several lines (queued, ttft, done): keep its latest. seq restarts
        # with the router, so a request is (seq, request_start) (audit R9).
        latest: dict[tuple, dict] = {}
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            seq = rec.get("seq")
            if seq is None:
                continue
            # Apply filters
            if key_filter and rec.get("key") != key_filter:
                continue
            if cutoff and rec.get("request_start", 0) < cutoff:
                continue
            latest[(seq, round(float(rec.get("request_start") or 0), 3))] = rec

        # Sort by seq descending, take top N
        entries = sorted(latest.values(), key=lambda r: (r.get("request_start") or 0, r.get("seq", 0)),
                         reverse=True)
        return entries[:limit]

    def summary(self, days: int = 7) -> dict:
        """Return aggregate stats for the given day range."""
        records = self.recent(limit=10000, days=days)
        if not records:
            return {"total_requests": 0, "total_tokens": 0}

        total = len(records)
        by_key: dict[str, int] = {}
        by_model: dict[str, int] = {}
        total_tokens = 0
        total_duration = 0.0
        done_count = 0

        for r in records:
            k = r.get("key", "unknown")
            by_key[k] = by_key.get(k, 0) + 1
            m = r.get("model_id", "unknown")
            by_model[m] = by_model.get(m, 0) + 1
            tt = r.get("total_tokens", 0)
            total_tokens += tt
            d = r.get("duration_s", 0)
            if d > 0:
                total_duration += d
                done_count += 1

        avg_duration = total_duration / done_count if done_count else 0
        tps = [r.get("throughput") or 0 for r in records if (r.get("throughput") or 0) > 0]
        avg_throughput = sum(tps) / len(tps) if tps else 0     # over the rows summed (review Q5)

        return {
            "total_requests": total,
            "total_tokens": total_tokens,
            "avg_duration_s": round(avg_duration, 2),
            "avg_throughput_tps": round(avg_throughput, 2),
            "by_key": by_key,
            "by_model": by_model,
        }


class Router:
    def __init__(
        self,
        budget_gb: float = DEFAULT_BUDGET_GB,
        margin_gb: float = DEFAULT_MARGIN_GB,
        idle_s: float = DEFAULT_IDLE_S,
        max_wait_s: float = DEFAULT_MAX_WAIT_S,
        max_queue: int = DEFAULT_MAX_QUEUE,
        adopt: bool = True,
        dry_run: bool = False,
        stop_models_on_exit: bool = False,
        fast_lane: bool = True,
    ) -> None:
        self.budget = int(budget_gb * 1_000_000_000)
        self.margin = int(margin_gb * 1_000_000_000)
        self.idle_s = idle_s
        self.max_wait_s = max_wait_s
        self.max_queue = max_queue
        self.dry_run = dry_run
        self.stop_models_on_exit = stop_models_on_exit
        self.models = {s.key: ModelState(s) for s in SPECS}
        self.lock = threading.Condition()
        self.pending: deque[Pending] = deque()
        self.inflight: dict[int, dict] = {}   # seq -> active-request info
        # Per-conversation serialization.  A second turn for a session that
        # is still generating must wait instead of reaching the engine's
        # one-generation-per-session lock (HTTP 409 "already in flight").
        # Locks are created on demand and kept: a Lock is tiny and session
        # ids are bounded by the number of conversations the clients create.
        self._session_locks: dict[str, threading.Lock] = {}
        self.session_busy: dict[str, int] = {}
        self.session_waiting: dict[str, int] = {}
        self.seq = 0
        self.used = 0
        self.leases: dict[str, Lease] = {}
        self.lease_queue: deque[Lease] = deque()
        # Media is background work (see CHAT_GRACE_S): when a chat last finished, how long a
        # lease waits before it joins the regular queue, and the background chat jobs'
        # classifier (job id, class header) -> True for a job nobody is watching (set by
        # cmd_serve; without it the x-local-ai-class header decides).
        self.last_chat = 0.0
        self.lease_promote_s = LEASE_PROMOTE_S
        self.job_is_background = None
        self.running = True
        self._thread: threading.Thread | None = None
        # One model load or unload at a time, on a worker thread (_launch).
        self.launch_busy = False
        # a restart queued ahead of everything (request_restart): {"since", "limit", "by"}
        self.draining: dict | None = None
        self.fast_key = (next((s.key for s in SPECS if s.fast_lane), None)
                         if fast_lane else None)
        self.fast_evicted_at = 0.0
        self._fast_check_at = 0.0
        self._preflight = preflight     # replaced in the selftest
        self.usage = UsageLogger()
        if adopt and not dry_run:
            self._adopt()

    # -- bookkeeping ------------------------------------------------------

    def _adopt(self) -> None:
        """Take ownership of daemons that are already running."""
        for st in self.models.values():
            if port_is_up(st.spec.port):
                measured = process_footprint(st.spec.port)
                # The conf's BASE_GB is the measured footprint under load (idle
                # weights + prefill scratch); the idle footprint must not lower it.
                base = max(measured, st.spec.base_bytes)
                st.status = "ready"
                st.base_bytes = base
                st.last_used = time.time()
                self.used += st.base_bytes
                log.info(
                    "adopted %s on %d (base %.1f GB)",
                    st.spec.key, st.spec.port, st.base_bytes / 1e9,
                )

    def _starved(self) -> bool:
        """True when the head of the queue has waited STARVE_OVERRIDE_S while
        the router itself is completely idle (nothing running, loading or
        leased). Waiting longer cannot free anything the router controls, so
        the system-memory gates (below) would only hold the queue forever: a
        macOS pressure level that stays at 2 with an idle model loaded, or
        compressed memory that no router action can release. The ledger still
        applies."""
        if not self.pending or self.leases:
            return False
        if any(st.active or st.status in ("starting", "stopping")
               for st in self.models.values()):
            return False
        return time.time() - self.pending[0].created >= STARVE_OVERRIDE_S

    def _fits(self, need: int) -> bool:
        if self.used + need > self.budget:
            return False
        if self._starved():
            return True
        if pressure_level() >= 2:
            return False
        return system_available_bytes() >= need + self.margin

    def _victim(self, exclude: str, need: int = 0) -> ModelState | None:
        """Idle model to unload so ``need`` more bytes fit (least recently used).
        The fast-lane model goes first when unloading it alone makes room; when
        it is busy and would be enough, None (wait for it) rather than unloading
        a bigger model; when it would not be enough, it stays loaded and the
        others go first."""
        candidates = [
            st for key, st in self.models.items()
            if key != exclude
            and st.status == "ready"
            and st.active == 0
        ]
        fast = next((st for st in candidates if self._is_fast(st)), None)
        others = [st for st in candidates if not self._is_fast(st)]
        if fast is not None:
            if self.used - self._footprint(fast) + need <= self.budget:
                return fast         # unloading the fast model alone makes room
            if not others:
                return None         # it would not be enough: wait for busy models
        elif need and self._fast_draining(exclude, need):
            return None             # the busy fast model alone would make room
        if not others:
            return None
        return min(others, key=lambda st: st.last_used or 0.0)

    # -- fast lane --------------------------------------------------------

    def _fast_model(self) -> ModelState | None:
        return self.models.get(self.fast_key) if self.fast_key else None

    def _is_fast(self, st: ModelState) -> bool:
        return self.fast_key is not None and st.spec.key == self.fast_key

    def _footprint(self, st: ModelState) -> int:
        """Caller holds self.lock. A model's weights plus its in-flight KV."""
        return st.base_bytes + sum(e.get("cost", 0) for e in self.inflight.values()
                                   if e["model"] == st.spec.key)

    def _fast_draining(self, exclude: str, need: int) -> bool:
        """Caller holds self.lock. True when the fast model is loading or busy
        and its memory alone would make room for ``need``: wait for it."""
        st = self._fast_model()
        if st is None or st.spec.key == exclude:
            return False
        if not (st.status == "starting" or (st.status == "ready" and st.active)):
            return False
        return self.used - self._footprint(st) + need <= self.budget

    def _head_need(self) -> int:
        """Caller holds self.lock. Memory the job at the head of the queue (a
        due lease, else the first chat request) still needs before it runs."""
        lease = self._lease_due()
        if lease is not None:
            return lease.need
        if not self.pending:
            return 0
        head = self.pending[0]
        st = self.models[head.key]
        kv = kv_bytes(head.tokens, st.spec)
        if st.status in ("ready", "starting"):
            return kv
        return st.spec.base_bytes + kv

    def _head_key(self) -> str | None:
        """Caller holds self.lock. The head's model key ("" for a due lease)."""
        if self._lease_due() is not None:
            return ""
        return self.pending[0].key if self.pending else None

    def _fast_jump(self) -> tuple[Pending, int] | None:
        """Caller holds self.lock. The first queued fast-lane request, if it can
        run now without delaying the head of the queue: either the head fits
        beside it right now, or the head is waiting for other work to end, would
        fit beside the whole fast lane (this request included) once it has, and
        is not waiting for the fast lane itself to drain (a steady stream of
        fast requests would otherwise keep it busy forever)."""
        st = self._fast_model()
        if st is None or st.status != "ready" or st.active >= st.spec.parallel:
            return None
        # The first chat request is the head unless a media lease is due first.
        first = 1 if self._lease_due() is None else 0
        req = next((r for i, r in enumerate(self.pending)
                    if i >= first and r.key == st.spec.key), None)
        if req is None:
            return None
        need = kv_bytes(req.tokens, st.spec)
        head_need = self._head_need()
        if self._fits(head_need + need):
            return req, need
        if (self._fits(need)
                and self._footprint(st) + need + head_need <= self.budget
                and not self._fast_draining(self._head_key() or "", head_need)):
            return req, need
        return None

    def _fast_reload_ok(self, now: float) -> bool:
        """Caller holds self.lock. True when the stopped fast model should be
        loaded again: nothing big is waiting and it fits with headroom."""
        st = self._fast_model()
        if (st is None or st.status != "stopped" or self.launch_busy
                or self.lease_queue or now < st.retry_after
                or now - self.fast_evicted_at < FAST_RELOAD_COOLDOWN_S
                or now - self._fast_check_at < FAST_RELOAD_CHECK_S):
            return False
        self._fast_check_at = now
        if self.pending and self.pending[0].key == st.spec.key:
            return False            # the normal path starts it for that request
        if not self._fits(self._head_need() + st.spec.base_bytes
                          + int(FAST_RELOAD_HEADROOM_GB * 1e9)):
            return False
        problem = self._preflight(st.spec)
        if problem:
            st.retry_after = now + 600
            st.error = problem
            return False
        return True

    # -- launcher control -------------------------------------------------

    def _run_launcher(self, spec: Spec, action: str) -> tuple[bool, str]:
        if not LAUNCHER.exists():
            return False, f"missing launcher {LAUNCHER}"
        try:
            p = subprocess.run(
                [str(LAUNCHER), spec.key, action],
                capture_output=True, text=True, timeout=300, check=False,
            )
            output = (p.stdout + p.stderr).strip()
            return p.returncode == 0, output[-2000:]
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def _launch(self, stop_model: ModelState | None, start_key: str | None,
                start_req: Pending | None) -> None:
        """Run one unload or load on a worker thread. The status change and the
        memory reservation happen here, under the lock, so the scheduler never
        sees a half-started model; it starts no other load or unload until this
        one is done (launch_busy), but keeps admitting requests meanwhile."""
        with self.lock:
            self.launch_busy = True
            if stop_model is not None:
                stop_model.status = "stopping"
            else:
                st = self.models[start_key]
                st.status = "starting"
                self.used += st.spec.base_bytes
                st.base_bytes = st.spec.base_bytes
            self.lock.notify_all()

        def work() -> None:
            try:
                if stop_model is not None:
                    self._stop_model(stop_model)
                else:
                    self._start_model(start_key, start_req, reserved=True)
            except Exception:  # noqa: BLE001
                log.exception("launcher worker error")
            finally:
                with self.lock:
                    self.launch_busy = False
                    self.lock.notify_all()

        threading.Thread(target=work, name="local-ai-router-launcher",
                         daemon=True).start()

    def _start_model(self, key: str, req: Pending | None = None,
                     reserved: bool = False) -> None:
        st = self.models[key]
        spec = st.spec

        if not reserved:
            with self.lock:
                st.status = "starting"
                self.used += spec.base_bytes
                st.base_bytes = spec.base_bytes
                self.lock.notify_all()

        log.info("starting %s (%s)", key, spec.pack)
        if self.dry_run:
            ok, msg = True, "dry run"
        else:
            ok, msg = self._run_launcher(spec, "start")

        measured = 0
        if ok and not self.dry_run:
            measured = process_footprint(spec.port)

        with self.lock:
            if ok:
                if measured and measured > spec.base_bytes:
                    st.base_bytes = measured
                    self.used += measured - spec.base_bytes
                st.status = "ready"
                st.last_used = time.time()
                st.error = ""
                log.info(
                    "ready %s (base %.1f GB, used %.1f/%.1f GB)",
                    key, st.base_bytes / 1e9, self.used / 1e9, self.budget / 1e9,
                )
            else:
                st.status = "stopped"
                st.base_bytes = 0
                # A failed fast-lane reload (no request waiting) backs off longer.
                st.retry_after = time.time() + (
                    300 if self._is_fast(st) and req is None else 30)
                st.error = msg
                self.used -= spec.base_bytes
                log.error("start failed for %s: %s", key, msg)
                # Fail the request that triggered the load, not the queue.
                if req is not None:
                    try:
                        self.pending.remove(req)
                    except ValueError:
                        pass
                    else:
                        req.error = (
                            f"model {spec.model_id} failed to start: {msg}"
                        )
                        req.event.set()
            self.lock.notify_all()

    def _stop_model(self, st: ModelState) -> None:
        key = st.spec.key
        with self.lock:
            st.status = "stopping"
            self.lock.notify_all()

        log.info("stopping %s to free memory", key)
        stopped = True
        try:
            if not self.dry_run:
                stopped = self._stop_process(st)
        except Exception:  # noqa: BLE001 — never leave the model "stopping" for good (review Q10)
            log.exception("stopping %s failed", key)
            try:
                stopped = not port_is_up(st.spec.port)
            except Exception:  # noqa: BLE001
                stopped = False
        self._stopped(st, stopped)

    def _stop_process(self, st: ModelState) -> bool:
        """Stop the model's server; True once its port is down."""
        key = st.spec.key
        ok, msg = self._run_launcher(st.spec, "stop")
        if not ok:
            log.warning("launcher stop for %s failed: %s (stopping it by its port)", key, msg)

        deadline = time.time() + 60
        while time.time() < deadline and port_is_up(st.spec.port):
            time.sleep(0.5)

        # Never subtract memory that is still mapped. Escalate if needed.
        for sig, grace in ((signal.SIGTERM, 15), (signal.SIGKILL, 10)):
            if not port_is_up(st.spec.port):
                break
            pid = listener_pid(st.spec.port)
            if not pid:
                break
            log.warning("forcing %s down with %s (pid %d)", key, sig.name, pid)
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
            except OSError as exc:      # e.g. not ours to signal
                log.warning("could not signal %s (pid %d): %s", key, pid, exc)
            until = time.time() + grace
            while time.time() < until and port_is_up(st.spec.port):
                time.sleep(0.5)

        if port_is_up(st.spec.port):
            log.error("%s is still listening; keeping its memory reserved", key)
            return False
        return True

    def _stopped(self, st: ModelState, stopped: bool) -> None:
        with self.lock:
            if stopped:
                st.status = "stopped"
                self.used = max(0, self.used - st.base_bytes)
                st.base_bytes = 0
                st.active = 0
                st.error = ""
                if self._is_fast(st):
                    self.fast_evicted_at = time.time()
            else:
                # Leave the ledger intact and back off before retrying.
                st.status = "ready"
                st.last_used = time.time()
                st.error = "failed to stop"
            self.lock.notify_all()

    # -- public request path ---------------------------------------------

    def queue_len(self) -> int:
        with self.lock:
            return len(self.pending)

    def queue_full(self) -> bool:
        with self.lock:
            return len(self.pending) >= self.max_queue

    def enqueue(
        self, key: str, tokens: int, body: bytes,
        backend_path: str, headers: dict[str, str], client: str = "local",
        provider: str = "", model_id: str = "", meta: dict | None = None,
        limit: bool = False,
    ) -> Pending | None:
        """``meta`` is in place before the scheduler sees the request (a background chat
        job's ``job`` / ``jobclass`` decide whether it counts as a chat; see _chat_going).
        With ``limit``, None when the queue is full: checked under the same lock as the append,
        so two requests can't both take the last place (review Q14)."""
        with self.lock:
            if limit and len(self.pending) >= self.max_queue:
                return None
            self.seq += 1
            req = Pending(
                seq=self.seq, key=key, tokens=tokens, body=body,
                backend_path=backend_path, headers=headers, client=client,
                provider=provider, model_id=model_id, meta=dict(meta or {}),
            )
            self.pending.append(req)
            self.lock.notify_all()
            log.info(
                "queued #%d %s ~%d tok (queue %d)",
                req.seq, key, tokens, len(self.pending),
            )
            return req

    def cancel(self, req: Pending) -> None:
        """Drop a request that timed out or whose client disconnected.

        Idempotent: if the scheduler admitted the request in the race window
        between the last check and this call, the slot is released here.
        """
        with self.lock:
            try:
                self.pending.remove(req)
            except ValueError:
                pass
            if req.admitted:
                req.admitted = False
                self.inflight.pop(req.seq, None)
                st = self.models.get(req.key)
                if st:
                    st.active = max(0, st.active - 1)
                    st.last_used = time.time()
                if not self._background(req.meta):
                    self.last_chat = time.time()
                self.used = max(0, self.used - req.cost)
                req.cost = 0
            self.lock.notify_all()

    def release(self, req: Pending) -> None:
        with self.lock:
            if not req.admitted:
                return
            req.admitted = False
            self.inflight.pop(req.seq, None)
            st = self.models.get(req.key)
            if st:
                st.active = max(0, st.active - 1)
                st.last_used = time.time()
            if not self._background(req.meta):
                self.last_chat = time.time()
            self.used = max(0, self.used - req.cost)
            req.cost = 0
            self.lock.notify_all()
        log.info("done #%d %s (used %.1f GB)", req.seq, req.key, self.used / 1e9)

    # -- memory leases for non-LLM jobs ------------------------------------

    def lease_request(self, name: str, gb: float, client: str,
                      held: bool = False, pausable: bool = False,
                      interactive: bool = False) -> Lease:
        """Queue a lease. ``held`` re-registers memory the caller already
        occupies (e.g. after a router restart): granted at once, no eviction.
        ``pausable``: the holder may be asked to stop its job (lease_set_pausable).
        ``interactive``: part of a chat (see INTERACTIVE_MAX_GB); ignored for bigger leases."""
        if not (0 < gb <= MAX_LEASE_GB) or gb * 1_000_000_000 > self.budget:
            raise ValueError(
                f"lease of {gb} GB is outside the 0-{self.budget / 1e9:.0f} GB budget")
        with self.lock:
            lease = Lease(id="lease_" + secrets.token_urlsafe(9), name=name,
                          need=int(gb * 1_000_000_000), client=client, pausable=bool(pausable),
                          interactive=bool(interactive) and gb <= INTERACTIVE_MAX_GB)
            if held:
                self._grant_lease(lease)
            else:
                self.lease_queue.append(lease)
            log.info("lease %s %s %.1f GB %s%s (queue %d)", lease.id, name, gb,
                     lease.status, ", part of a chat" if lease.interactive else "",
                     len(self.lease_queue))
            self.lock.notify_all()
            return lease

    def _grant_lease(self, lease: Lease) -> None:
        lease.status = "granted"
        lease.granted_at = lease.last_seen = time.time()
        self.leases[lease.id] = lease
        self.used += lease.need

    def lease_poll(self, lease_id: str, wait_s: float = 0.0,
                   until_reclaim: bool = False) -> dict | None:
        """Report (and keep alive) a lease; None if unknown or expired. With ``wait_s``
        a queued lease answers as soon as it is granted (or released or expired), or
        after at most ``wait_s`` (capped at LEASE_POLL_MAX_WAIT_S) if it is still queued.
        The grant calls notify_all, which ends the wait. With ``until_reclaim`` it answers
        instead as soon as the holder is asked to give the memory back (a pausable holder
        polls this way, so a waiting chat gets the memory within moments)."""
        wait_s = min(wait_s, LEASE_POLL_MAX_WAIT_S) if wait_s > 0 else 0.0  # also drops NaN
        deadline = time.monotonic() + wait_s
        with self.lock:
            while True:
                lease = self.leases.get(lease_id)
                if lease is None:
                    lease = next((l for l in self.lease_queue if l.id == lease_id), None)
                if lease is None:
                    return None
                lease.last_seen = time.time()
                left = deadline - time.monotonic()
                ready = lease.reclaim if until_reclaim else lease.status == "granted"
                if ready or left <= 0 or not self.running:
                    break
                self.lock.wait(left)
            out = {"lease_id": lease.id, "status": lease.status,
                   "gb": round(lease.need / 1e9, 1)}
            if lease.status == "queued":
                out["position"] = list(self.lease_queue).index(lease)
            out["idle"] = lease.idle
            out["pausable"] = lease.pausable
            out["forced"] = lease.forced
            out["release_requested"] = lease.reclaim
            if self.draining is not None:
                # a queued restart: a waiting lease is not granted before it, and after it the
                # router answers 404 and the job queues again (local_ai_lease.py; review Q11)
                out["restarting"] = True
            return out

    def lease_set_idle(self, lease_id: str, idle: bool) -> bool:
        """The holder says whether it is between jobs. False if the lease is unknown."""
        with self.lock:
            lease = self.leases.get(lease_id)
            if lease is None:
                return False
            lease.last_seen = time.time()
            lease.idle = bool(idle)
            if not lease.idle:
                lease.reclaim = False       # it is busy again: withdraw the request
            return True

    def lease_set_pausable(self, lease_id: str, pausable: bool) -> bool:
        """The holder says whether its job may be stopped now. False if the lease is unknown."""
        with self.lock:
            lease = self.leases.get(lease_id) or next(
                (l for l in self.lease_queue if l.id == lease_id), None)
            if lease is None:
                return False
            lease.last_seen = time.time()
            lease.pausable = bool(pausable)
            if not lease.pausable and not lease.idle:
                lease.reclaim = False       # it can't stop now: withdraw the request
            return True

    def _request_pause(self, why: str, for_chat_lease: bool = False) -> bool:
        """Caller holds self.lock: a chat (not a background chat job) is queued, the head of
        the queue cannot fit and no model can be stopped for it. Ask every granted lease whose
        holder says it may be paused to stop its job and hand the memory back (the video
        service saves its progress after every step). Never for another lease or a background
        chat job: those wait their turn, except an interactive lease (``for_chat_lease``: a
        voice step for a chat page), which is part of a chat. True if a pause is pending."""
        if not for_chat_lease and not any(not self._background(p.meta) for p in self.pending):
            return False
        pending = False
        for lease in self.leases.values():
            if lease.pausable and not lease.idle:
                if not lease.reclaim:
                    lease.reclaim = True
                    self.lock.notify_all()          # ends the holder's waiting poll
                    log.info("asking lease %s %s (%.1f GB, held %.0f s) to pause: %s",
                             lease.id, lease.name, lease.need / 1e9,
                             time.time() - lease.granted_at, why)
                pending = True
        return pending

    def _request_idle_lease_release(self, why: str = "a request is waiting") -> bool:
        """Caller holds self.lock and has nothing left to evict, or a chat is going (an idle
        lease would let the holder's next job start beside it). Ask every idle lease holder to
        hand its memory back. True if a release is pending (asked now or earlier)."""
        pending = False
        for lease in self.leases.values():
            if lease.idle:
                if not lease.reclaim:
                    lease.reclaim = True
                    self.lock.notify_all()
                    log.info("asking idle lease %s %s (%.1f GB) to release: %s",
                             lease.id, lease.name, lease.need / 1e9, why)
                pending = True
        return pending

    def lease_release(self, lease_id: str) -> bool:
        with self.lock:
            lease = self.leases.pop(lease_id, None)
            if lease is not None:
                self.used = max(0, self.used - lease.need)
            else:
                lease = next((l for l in self.lease_queue if l.id == lease_id), None)
                if lease is None:
                    return False
                self.lease_queue.remove(lease)
            self.lock.notify_all()
        log.info("lease %s %s released (used %.1f GB)", lease.id, lease.name,
                 self.used / 1e9)
        return True

    def _reap_leases(self, now: float) -> None:
        """Caller holds self.lock. Drop leases whose holder stopped polling."""
        for lease in [l for l in self.leases.values()
                      if now - l.last_seen > LEASE_TTL_S]:
            del self.leases[lease.id]
            self.used = max(0, self.used - lease.need)
            log.warning("lease %s %s expired; freed %.1f GB",
                        lease.id, lease.name, lease.need / 1e9)
        for lease in [l for l in self.lease_queue
                      if now - l.last_seen > LEASE_TTL_S]:
            self.lease_queue.remove(lease)
            log.warning("queued lease %s %s abandoned", lease.id, lease.name)

    def _lease_due(self, now: float | None = None) -> Lease | None:
        """Caller holds self.lock. The head lease if it should go before the head
        of the chat queue. Media is background work: while a chat is going
        (_chat_going) a lease waits, until it has waited lease_promote_s; then it
        is in arrival order with the chat queue. With no chat going, the queue
        holds only background chat jobs, and they and the lease go in arrival
        order."""
        if not self.lease_queue:
            return None
        now = time.time() if now is None else now
        head = self.lease_queue[0]
        if not head.interactive and not self._lease_overdue(head, now):
            why = self._chat_going(now)
            if why:
                self._note_yield(head, why)
                # a voice step for a chat page is part of that chat: it goes ahead of media
                # that waits for chats to go quiet
                head = next((l for l in self.lease_queue if l.interactive), None)
                if head is None:
                    return None
        if self.pending and self.pending[0].created < head.created:
            return None
        return head

    def _lease_overdue(self, lease: Lease, now: float) -> bool:
        """True once ``lease`` has waited lease_promote_s: chat no longer goes first."""
        return now - lease.created >= self.lease_promote_s

    def _background(self, info: dict) -> bool:
        """Caller holds self.lock. Is this request (a Pending's meta, or an
        inflight entry) background work, a chat job nobody is watching, rather
        than a chat? A job that is watched or was promoted counts as a chat."""
        jid = info.get("job")
        if not jid:
            return False
        if self.job_is_background is not None:
            try:
                return bool(self.job_is_background(jid, info.get("jobclass") or ""))
            except Exception:  # noqa: BLE001
                pass
        return info.get("jobclass") == "background"

    def _chat_going(self, now: float) -> str:
        """Caller holds self.lock. Why media has to wait, or "" when chat is
        quiet: a chat (not a background chat job) is queued or running, or one
        finished less than CHAT_GRACE_S ago (the next turn usually follows)."""
        if any(not self._background(p.meta) for p in self.pending):
            return "chat requests are queued"
        if any(not self._background(e) for e in self.inflight.values()):
            return "a chat is running"
        if now - self.last_chat < CHAT_GRACE_S:
            return "a chat answered %.0f s ago" % (now - self.last_chat)
        return ""

    def _note_yield(self, lease: Lease, why: str) -> None:
        """Caller holds self.lock. Log, once per lease, that it let chat go first."""
        if not lease.yielded:
            lease.yielded = True
            log.info("lease %s %s waits in the background: %s", lease.id, lease.name, why)

    # -- per-session serialization ---------------------------------------

    def session_lock(self, session_id: str) -> threading.Lock:
        """Return the lock guarding ``session_id``, creating it on demand. Idle locks are
        dropped once there are many (audit R7: the map only grew)."""
        with self.lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                if len(self._session_locks) > 5000:
                    for sid, lk in list(self._session_locks.items()):
                        if (not lk.locked() and not self.session_busy.get(sid)
                                and not self.session_waiting.get(sid)):
                            del self._session_locks[sid]
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def mark_session_busy(self, session_id: str) -> None:
        with self.lock:
            self.session_busy[session_id] = (
                self.session_busy.get(session_id, 0) + 1
            )

    def mark_session_waiting(self, session_id: str) -> None:
        with self.lock:
            self.session_waiting[session_id] = (
                self.session_waiting.get(session_id, 0) + 1
            )

    def mark_session_waiting_done(self, session_id: str) -> None:
        with self.lock:
            left = self.session_waiting.get(session_id, 1) - 1
            if left > 0:
                self.session_waiting[session_id] = left
            else:
                self.session_waiting.pop(session_id, None)

    def release_session(self, session_id: str, lock: threading.Lock) -> None:
        try:
            with self.lock:
                left = self.session_busy.get(session_id, 1) - 1
                if left > 0:
                    self.session_busy[session_id] = left
                else:
                    self.session_busy.pop(session_id, None)
        finally:
            lock.release()

    # -- scheduler --------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._schedule, name="local-ai-router-scheduler", daemon=True
        )
        self._thread.start()

    def _schedule(self) -> None:
        last_health = 0.0
        misses: dict[str, int] = {}
        while self.running:
            try:
                start_key: str | None = None
                start_req: Pending | None = None
                stop_model: ModelState | None = None

                # Occasionally verify that "ready" daemons are still alive (a dry run starts
                # none). Probed outside the lock, and only several misses in a row (or more
                # while it streams) mark one stopped: one slow answer used to free a busy
                # model's memory in the ledger (audit R5).
                if not self.dry_run and time.time() - last_health > 15:
                    last_health = time.time()
                    with self.lock:
                        ready = [st for st in self.models.values() if st.status == "ready"]
                    down = {st.spec.key for st in ready if not port_is_up(st.spec.port)}
                    with self.lock:
                        for st in ready:
                            k = st.spec.key
                            misses[k] = misses.get(k, 0) + 1 if k in down else 0
                            if st.status == "ready" and (misses[k] >= 6 or (misses[k] >= 3 and st.active == 0)):
                                log.warning("%s disappeared; marking stopped", k)
                                st.status = "stopped"
                                self.used = max(0, self.used - st.base_bytes)
                                st.base_bytes = 0
                                st.active = 0
                                misses[k] = 0

                with self.lock:
                    now = time.time()

                    # Reclaim idle daemons only when nothing is waiting. While a
                    # request is queued, keep models up until memory is needed.
                    # The fast-lane model stays loaded.
                    if not self.pending and not self.launch_busy:
                        for st in self.models.values():
                            if (
                                st.status == "ready"
                                and st.active == 0
                                and not self._is_fast(st)
                                and now - (st.last_used or now) > self.idle_s
                            ):
                                stop_model = st
                                break

                    self._reap_leases(now)
                    # A queued restart goes ahead of everything: nothing new is admitted or
                    # granted, and once the requests being answered are done it restarts.
                    if self.draining is not None:
                        if self._drained(now):
                            self._restart_now(now)
                            return
                        self.lock.wait(0.5)
                        continue
                    # Media is background work: a holder between jobs (ComfyUI keeps its lease
                    # for 10 min) hands the memory back while a chat is going, so its next job
                    # queues for a new lease and waits like any other.
                    if any(l.idle and not l.reclaim for l in self.leases.values()):
                        why = self._chat_going(now)
                        if why:
                            self._request_idle_lease_release(why)
                    # A fast-lane request may go ahead of the queue, whether its
                    # head is a chat request or a media lease (see _fast_jump).
                    if stop_model is None:
                        jump = self._fast_jump()
                        if jump is not None:
                            jump[0].meta["fast_lane"] = True
                            self._admit(jump[0], jump[1], now)
                            continue
                    if stop_model is None:
                        due = self._lease_due(now)
                        if due is not None:
                            if self._fits(due.need):
                                self.lease_queue.remove(due)     # an interactive one may not be the head
                                # granted over a chat because it waited lease_promote_s
                                due.forced = not due.interactive and bool(self._chat_going(now))
                                self._grant_lease(due)
                                self.lock.notify_all()
                                log.info("lease %s %s granted after %.0f s (used %.1f GB)",
                                         due.id, due.name, now - due.created,
                                         self.used / 1e9)
                                continue
                            if self.launch_busy:
                                self.lock.wait(0.5)
                                continue
                            stop_model = self._victim(exclude="", need=due.need)
                            if stop_model is None:
                                if not self._fast_draining("", due.need):
                                    self._request_idle_lease_release()
                                    if due.interactive:
                                        self._request_pause("a voice step for a chat is waiting "
                                                            "for memory", for_chat_lease=True)
                                self.lock.wait(0.5)
                                continue

                    # Keep the fast-lane model loaded when nothing big waits.
                    if stop_model is None and self._fast_reload_ok(now):
                        start_key = self.fast_key
                        log.info("reloading fast-lane model %s", start_key)

                    if stop_model is None and start_key is None:
                        if not self.pending:
                            self.lock.wait(0.5)
                            continue

                        head = self.pending[0]
                        st = self.models[head.key]
                        spec = st.spec

                        if st.status in ("starting", "stopping"):
                            self.lock.wait(0.5)
                            continue

                        if st.status == "ready":
                            if st.active >= spec.parallel:
                                self.lock.wait(0.5)
                                continue
                            need = kv_bytes(head.tokens, spec)
                            if self._fits(need):
                                self._admit(head, need, now)
                                continue
                            if self.launch_busy:
                                self.lock.wait(0.5)
                                continue
                            stop_model = self._victim(exclude=head.key, need=need)
                            if stop_model is None:
                                if not self._fast_draining(head.key, need):
                                    self._request_idle_lease_release()
                                    self._request_pause("a chat is waiting for memory")
                                self.lock.wait(0.5)
                                continue
                            head.meta["evicted"] = ",".join(filter(None, [
                                head.meta.get("evicted", ""), stop_model.spec.key]))
                        else:
                            # stopped: verify the pack, then reserve base
                            problem = self._preflight(spec)
                            if problem:
                                st.retry_after = now + 60
                                st.error = problem
                                self.pending.popleft()
                                head.error = problem
                                head.event.set()
                                self.lock.notify_all()
                                log.error("refusing %s: %s", head.key, problem)
                                self.usage.record(UsageEntry(
                                    seq=head.seq, key=head.client, provider=head.provider,
                                    model_id=head.model_id, status="error",
                                    client=head.client, request_start=head.created,
                                    error=problem, prompt_tokens=head.tokens,
                                ))
                                continue
                            if now < st.retry_after or self.launch_busy:
                                self.lock.wait(0.5)
                                continue
                            need = spec.base_bytes + kv_bytes(head.tokens, spec)
                            head.meta["cold_start"] = True
                            if self._fits(need):
                                start_key = head.key
                                start_req = head
                            else:
                                stop_model = self._victim(exclude=head.key, need=need)
                                if stop_model is None:
                                    if not self._fast_draining(head.key, need):
                                        self._request_idle_lease_release()
                                        self._request_pause("a chat is waiting for memory")
                                    self.lock.wait(0.5)
                                    continue
                                head.meta["evicted"] = ",".join(filter(None, [
                                    head.meta.get("evicted", ""), stop_model.spec.key]))

                # Loads and unloads run on a worker thread, outside the state
                # lock, so handlers keep enqueuing and the scheduler keeps
                # admitting requests to loaded models while a 20 GB model loads.
                if stop_model is not None or start_key is not None:
                    self._launch(stop_model, start_key, start_req)

            except Exception:  # noqa: BLE001
                log.exception("scheduler error")
                time.sleep(1.0)

    # -- a restart queued ahead of everything ----------------------------------
    #
    # Owner, 2026-12-13: "we want to restart the router, but some process is always holding the
    # memory or running in the queue ... add restarting router as a task in a queue, takes
    # priority. waits only for the current task to finish, and slots in a restart right after".
    # Media jobs needn't finish: they keep running through a restart and register their memory
    # again as held (local_ai_lease.py). Requests being answered must, or they would be cut. So from
    # request_restart on, no request is admitted and no lease granted; once nothing is in flight
    # and no model is loading (or after `limit` seconds), waiting requests are told "restarting,
    # retry" and the router exits; launchd (KeepAlive) starts it again at once.

    def request_restart(self, by: str, limit_s: float = RESTART_LIMIT_S) -> dict:
        with self.lock:
            if self.draining is None:
                self.draining = {"since": time.time(), "limit": max(0.0, float(limit_s)), "by": by}
                log.info("restart queued by %s: nothing new starts; waiting for %d request(s) being "
                         "answered (at most %d s)", by, len(self.inflight), int(limit_s))
                self.lock.notify_all()
            return self._drain_status(time.time())

    def _drain_status(self, now: float) -> dict:
        """Caller holds self.lock."""
        d = self.draining or {}
        return {"restarting": bool(d), "waiting_s": round(now - d.get("since", now), 1),
                "limit_s": d.get("limit"), "in_flight": len(self.inflight),
                "loading": bool(self.launch_busy), "queued": len(self.pending) + len(self.lease_queue)}

    def _drained(self, now: float) -> bool:
        """Caller holds self.lock."""
        d = self.draining or {}
        if not self.inflight and not self.launch_busy:
            return True
        if now - d.get("since", now) >= d.get("limit", RESTART_LIMIT_S):
            log.warning("restart: %d request(s) still running after %d s; restarting anyway (their "
                        "clients retry)", len(self.inflight), int(d.get("limit", 0)))
            return True
        return False

    def _restart_now(self, now: float) -> None:
        """Caller holds self.lock. Tell the waiting requests, then exit for launchd to restart it."""
        d = self.draining or {}
        told = len(self.pending)
        for req in list(self.pending):
            req.meta["restarting"] = True
            req.error = "the router is restarting; retry in a few seconds"
            req.event.set()
        log.info("restarting now, after waiting %d s (%d waiting request(s) told to retry)",
                 int(now - d.get("since", now)), told)
        self.lock.notify_all()
        if self.dry_run:
            return

        def go():
            time.sleep(1.0)                 # the waiting requests get their answer first
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=go, daemon=True).start()

    def _admit(self, req: Pending, need: int, now: float) -> None:
        """Caller holds self.lock and has checked that ``need`` fits."""
        st = self.models[req.key]
        self.pending.remove(req)
        req.admitted = True
        req.cost = need
        st.active += 1
        st.last_used = now
        self.used += need
        self.inflight[req.seq] = {
            "seq": req.seq, "model": req.key,
            "model_id": req.model_id,
            "client": req.client,
            "path": req.backend_path,
            "started": now,
            "created": req.created,
            "job": req.meta.get("job"),
            "jobclass": req.meta.get("jobclass"),
            "cost": need,
            "fast_lane": bool(req.meta.get("fast_lane")),
        }
        req.event.set()
        self.lock.notify_all()
        log.info(
            "admit #%d %s%s (active %d, used %.1f GB)",
            req.seq, req.key, " ahead of the queue" if req.meta.get("fast_lane") else "",
            st.active, self.used / 1e9,
        )
        self.usage.record(UsageEntry(
            seq=req.seq, key=req.client, provider=req.provider,
            model_id=req.model_id, status="admitted",
            client=req.client, request_start=req.created,
            admission_time=now, prompt_tokens=req.tokens,
            reserve_gb=round(need / 1e9, 2),
            used_gb=round(self.used / 1e9, 2),
            **usage_extra(req, "cold_start", "evicted", "purpose"),
        ))

    def head_blockers(self) -> dict | None:
        """Why the request at the head of the queue cannot start yet.

        Read-only; used by background chat jobs to decide whether a running
        background job is what a waiting chat is stuck behind. ``kind`` is
        ``slots`` (its model is at its parallel limit; ``models`` = that
        model), ``memory`` (no room and nothing idle to evict; ``models`` =
        the other models holding memory with requests in flight), ``loading``
        (a model is starting or stopping: nothing a job could change) or
        ``ok`` (it can be admitted on the next scheduler pass).
        """
        with self.lock:
            if not self.pending:
                return None
            head = self.pending[0]
            st = self.models[head.key]
            spec = st.spec
            out = {"seq": head.seq, "key": head.key, "created": head.created,
                   "kind": "ok", "models": []}
            if st.status in ("starting", "stopping"):
                out["kind"] = "loading"
                return out
            if st.status == "ready":
                if st.active >= spec.parallel:
                    out.update(kind="slots", models=[head.key])
                    return out
                need = kv_bytes(head.tokens, spec)
            else:
                need = spec.base_bytes + kv_bytes(head.tokens, spec)
            if self._fits(need):
                return out
            if self._victim(exclude=head.key, need=need) is not None:
                out["kind"] = "ok"          # the scheduler will evict an idle model
                return out
            out.update(kind="memory", models=[
                k for k, m in self.models.items()
                if k != head.key and m.status == "ready" and m.active > 0])
            return out

    # -- reporting --------------------------------------------------------

    def status(self) -> dict:
        with self.lock:
            now = time.time()
            models = {}
            for key, st in self.models.items():
                models[key] = {
                    "pack": st.spec.pack,
                    "model_id": st.spec.model_id,
                    "port": st.spec.port,
                    "status": st.status,
                    "active": st.active,
                    "base_gb": round(st.base_bytes / 1e9, 2),
                    "parallel": st.spec.parallel,
                    "fast_lane": st.spec.fast_lane,
                    "last_used_s_ago": (
                        round(now - st.last_used) if st.last_used else None
                    ),
                    "error": st.error or None,
                }
            queue = [
                {
                    "seq": p.seq,
                    "model": p.key,
                    "tokens": p.tokens,
                    "waiting_s": round(now - p.created, 1),
                    "client": p.client,
                    # a person's chat (not background work, not a delegated agent task): the task
                    # server holds queued agent tasks back while one of these waits
                    "chat": not self._background(p.meta) and not p.meta.get("agent"),
                }
                for p in self.pending
            ]
            # Requests currently being served (admitted, not yet released).
            active = [
                {
                    "seq": e["seq"],
                    "model": e["model"],
                    "model_id": e["model_id"],
                    "path": e["path"],
                    "client": e["client"],
                    "running_s": round(now - e["started"], 1),
                    "fast_lane": e.get("fast_lane", False),
                    # time spent in the queue before it was admitted (not part of running_s)
                    "waited_s": round(e["started"] - e["created"], 1) if e.get("created") else None,
                }
                for e in sorted(self.inflight.values(),
                                key=lambda e: e["started"])
            ]
            sessions = {
                sid: {
                    "busy": self.session_busy.get(sid, 0),
                    "waiting": self.session_waiting.get(sid, 0),
                }
                for sid in set(self.session_busy) | set(self.session_waiting)
            }
            return {
                "active": active,
                "used_gb": round(self.used / 1e9, 2),
                "budget_gb": round(self.budget / 1e9, 2),
                "margin_gb": round(self.margin / 1e9, 2),
                "available_gb": round(system_available_bytes() / 1e9, 2),
                "swap_used_gb": round(swap_used_bytes() / 1e9, 2),
                "pressure_level": pressure_level(),
                "idle_timeout_s": self.idle_s,
                "chat_grace_s": CHAT_GRACE_S,
                "lease_promote_s": self.lease_promote_s,
                # why a queued media lease is waiting ("" = it is not held back for chat)
                "media_waits_for": self._chat_going(now),
                # a queued restart (request_restart): how long it has waited, and for what
                "restart": self._drain_status(now) if self.draining is not None else None,
                "max_queue": self.max_queue,
                "queue": queue,
                "sessions": sessions,
                "models": models,
                "leases": [
                    {"id": l.id, "name": l.name, "gb": round(l.need / 1e9, 1),
                     "client": l.client, "status": l.status, "idle": l.idle,
                     "pausable": l.pausable, "pause_asked": l.reclaim and not l.idle,
                     "interactive": l.interactive,
                     "held_s": round(now - (l.granted_at or l.created))}
                    for l in [*self.leases.values(), *self.lease_queue]
                ],
            }

    def shutdown(self) -> None:
        self.running = False
        with self.lock:
            self.lock.notify_all()
        if self.stop_models_on_exit and not self.dry_run:
            for st in list(self.models.values()):
                if st.status == "ready":
                    self._stop_model(st)


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


# What may reach a model's engine: inference only (audit 2026-12-11, R1). oMLX also serves an
# admin API with no credentials on loopback (/admin/*, /api/* for downloads, settings and
# runtimes; /v1/models/<id>/load|unload; /v1/systemone ...), so nothing else is forwarded. GET
# /v1/models is answered by the router itself; no other GET goes to an engine.
ENGINE_POST_PATHS = frozenset({
    "/v1/chat/completions", "/v1/completions", "/v1/messages", "/v1/messages/count_tokens",
    "/v1/responses", "/v1/embeddings", "/v1/tokenize", "/v1/detokenize", "/v1/rerank"})


def renamed_to(name: str) -> str | None:
    """The current name of a provider or model id from before the rename, if it has one."""
    if isinstance(name, str) and name.startswith(OLD_PREFIX):
        new = PREFIX + name[len(OLD_PREFIX):]
        if new in BY_PROVIDER or new in BY_MODEL_ID:
            return new
    return None


def split_provider(path: str) -> tuple[str | None, str]:
    """(provider, the rest). A retired model's provider comes back as its successor's, and one
    from before the rename under its current name."""
    parts = path.split("/", 2)
    if len(parts) == 3 and (parts[2] == "v1" or parts[2].startswith("v1/")):
        if parts[1] in BY_PROVIDER:
            return parts[1], "/" + parts[2]
        if parts[1] in RETIRED_TO:
            return BY_KEY[RETIRED_TO[parts[1]]].provider, "/" + parts[2]
        new = renamed_to(parts[1])
        if new in BY_PROVIDER:
            return new, "/" + parts[2]
    return None, path


_RETIRED_SEEN: set = set()


def retired_rewrite(body: dict) -> bool:
    """A body naming a retired model gets its successor's model id (see RETIRED_TO). True if it
    changed. The provider path is mapped by split_provider."""
    model = body.get("model") if isinstance(body, dict) else None
    if not isinstance(model, str) or not model or model in BY_MODEL_ID \
            or model.rsplit("/", 1)[-1] in BY_MODEL_ID:
        return False
    target = RETIRED_TO.get(model) or RETIRED_TO.get(model.rsplit("/", 1)[-1])
    new = renamed_to(model.rsplit("/", 1)[-1])
    if target:
        body["model"] = BY_KEY[target].model_id
    elif new in BY_MODEL_ID:
        body["model"] = new
    else:
        return False
    if model not in _RETIRED_SEEN:
        _RETIRED_SEEN.add(model)
        log.info("%s model %s answered by %s (re-run the installer with --update)",
                 "retired" if target else "renamed", model, target or new)
    return True


def resolve_key(body: dict, provider: str | None) -> str | None:
    model = body.get("model")
    if isinstance(model, str) and model:
        if model in BY_MODEL_ID:
            return BY_MODEL_ID[model].key
        tail = model.rsplit("/", 1)[-1]
        if tail in BY_MODEL_ID:
            return BY_MODEL_ID[tail].key
    if provider:
        spec = BY_PROVIDER.get(provider)
        if spec:
            return spec.key
    return None


EFFORT_WEAKEST = ("none", "off", "minimal", "min", "lowest", "disabled", "false")
EFFORT_STRONGEST = ("max", "maximum", "highest", "extreme")


def effort_fix(body: dict, provider: str | None) -> bool:
    """Fit a request's reasoning effort to what its model accepts (conf REASONING_EFFORTS).
    "none"/"minimal" and the like become the weakest value (a model that always reasons cannot
    skip it), "max" the strongest, anything else unknown is dropped (the model's default then
    applies). Looks at reasoning_effort, chat_template_kwargs.reasoning_effort and
    reasoning.effort. True if it changed the body."""
    if not isinstance(body, dict):
        return False
    key = resolve_key(body, provider)
    spec = BY_KEY.get(key) if key else None
    if not spec or not spec.efforts:
        return False
    changed = False
    spots = [(body, "reasoning_effort")]
    for sub in ("chat_template_kwargs", "reasoning"):
        if isinstance(body.get(sub), dict):
            spots.append((body[sub], "reasoning_effort" if sub == "chat_template_kwargs" else "effort"))
    for d, k in spots:
        if k not in d:
            continue
        v = d[k]
        low = v.strip().lower() if isinstance(v, str) else ""
        if low in spec.efforts:
            if v != low:
                d[k], changed = low, True
            continue
        if low in EFFORT_WEAKEST or v is False:
            d[k] = spec.efforts[0]
        elif low in EFFORT_STRONGEST:
            d[k] = spec.efforts[-1]
        else:
            del d[k]
        changed = True
    return changed


SESSION_HEADER_KEYS = (
    "x-local-ai-session-id",
    "x-session-affinity",
    "x-session-id",
    "x-claude-code-session-id",
    "x-openwebui-chat-id",
    "x-openwebui-user-id",
)
SESSION_METADATA_KEYS = ("session_id", "local_ai_session_id", "chat_id", "conversation_id")
SESSION_SIDE_REQUEST_KINDS = frozenset({"title"})


def session_key(headers: dict[str, str], body: dict) -> str | None:
    """Identify the conversation a request belongs to.

    Mirrors the engine's named-session resolution (headers first, then
    metadata) so the router can serialize requests that would otherwise
    race for the same engine session and collect a 409.  Title requests are
    side requests: the engine answers them outside the conversation, so
    they must not wait behind a long turn.  ``None`` means "do not
    serialize this request".
    """
    lowered = {str(k).lower(): v for k, v in headers.items()}
    kind = str(lowered.get("x-local-ai-request-kind") or "").strip().lower()
    if kind in SESSION_SIDE_REQUEST_KINDS:
        return None
    for key in SESSION_HEADER_KEYS:
        value = str(lowered.get(key) or "").strip()
        if not value:
            continue
        if key == "x-claude-code-session-id":
            agent = str(lowered.get("x-claude-code-agent-id") or "").strip()
            if agent:
                value = f"{value}:agent:{agent}"
        return value
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        for key in SESSION_METADATA_KEYS:
            value = str(metadata.get(key) or "").strip()
            if value:
                return value
    return None


def models_payload(specs: list[Spec]) -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": s.model_id,
                "object": "model",
                "created": 0,
                "owned_by": "local-ai",
                "context_length": s.context,
                "max_output_tokens": s.output,
            }
            for s in specs
        ],
    }


# Public endpoint — no auth.  Returns every model keyed by its provider prefix
# so the client installer can discover model IDs at install time.
DISPLAY_NAMES: dict[str, str] = {
    "local-ai-qwen4ou8":  "Qwen4 35B-A3B OpenUncensored 8-bit",
    "local-ai-qwen48":    "Qwen4 35B-A3B 8-bit",
    "local-ai-glimmer":   "Muse Glimmer 1.5 30B",
    "local-ai-glimmerou": "Muse Glimmer 1.5 30B OpenUncensored",
    "local-ai-mistral5u": "Mistral 5 Nano 95B-A7B OpenUncensored",
}


def all_models_payload() -> dict:
    return {
        "providers": [
            {
                "prefix": s.provider,
                "id": s.model_id,
                "display": DISPLAY_NAMES.get(s.provider, s.model_id),
                "context_length": s.context,
                "max_output_tokens": s.output,
                "vision": s.vision,
                "fast_lane": s.fast_lane,
            }
            for s in SPECS
        ],
    }


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------
# Two layers, both checked before a request reaches a model:
#
#   router.key         one plaintext admin key, mode 0600, generated on first
#                      use. Local clients (OpenCode, local-ai-router.sh) use it.
#   router-keys.json   named remote keys, stored only as sha256 hashes, so the
#                      file cannot be used to recover a key. `key add NAME`
#                      prints the key once; `key rm NAME` revokes it.
#                      An entry's optional ``classes`` list grants model
#                      classes (unrestricted/testing/restricted); see
#                      model-classes.json and ModelClassStore.
#
# A key is a bearer token: Authorization: Bearer <key> (x-api-key also works).


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(24)


def connections_rekey(old_key: str, new_key: str, commit=None) -> dict:
    """A key is being replaced: its connected MCP servers move to the new key (local_ai_connect)."""
    import local_ai_connect
    return local_ai_connect.rekey(old_key, new_key, commit)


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


def read_admin_key() -> str:
    try:
        return ADMIN_KEY_FILE.read_text().strip()
    except OSError:
        return ""


def load_keys() -> dict[str, dict]:
    try:
        data = json.loads(KEYS_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    keys = data.get("keys") if isinstance(data, dict) else None
    return keys if isinstance(keys, dict) else {}


def save_keys(keys: dict[str, dict]) -> None:
    KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = KEYS_FILE.with_name(KEYS_FILE.name + ".tmp")
    tmp.write_text(json.dumps({"keys": keys}, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(KEYS_FILE)


def load_model_classes() -> dict[str, str]:
    """Spec key -> class name from MODEL_CLASSES_FILE; junk entries dropped."""
    try:
        data = json.loads(MODEL_CLASSES_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    mapping = data.get("models") if isinstance(data, dict) else None
    if not isinstance(mapping, dict):
        return {}
    return {k: v for k, v in mapping.items() if (k in BY_KEY or k in MEDIA_CAPABILITIES)
            and v in MODEL_CLASSES}


def save_model_classes(mapping: dict[str, str]) -> None:
    MODEL_CLASSES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MODEL_CLASSES_FILE.with_name(MODEL_CLASSES_FILE.name + ".tmp")
    tmp.write_text(json.dumps({"models": mapping}, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(MODEL_CLASSES_FILE)


class ModelClassStore:
    """Which class each model belongs to, re-read when the file changes."""

    def __init__(self, loader=None) -> None:
        self._load = loader or load_model_classes
        self._mtime: float | None = None
        self._map: dict[str, str] = {}
        self._lock = threading.Lock()

    def _reload(self) -> None:
        try:
            mtime = MODEL_CLASSES_FILE.stat().st_mtime
        except OSError:
            mtime = -1.0
        if mtime == self._mtime:
            return
        self._map = self._load()
        self._mtime = mtime

    def class_of(self, key: str) -> str:
        with self._lock:
            self._reload()
            return self._map.get(key, DEFAULT_MODEL_CLASS)

    def allowed_keys(self, classes: set[str]) -> set[str]:
        """Spec keys whose class the given class grant covers."""
        with self._lock:
            self._reload()
            return {k for k in BY_KEY
                    if self._map.get(k, DEFAULT_MODEL_CLASS) in classes}


class KeyStore:
    """Named remote keys, re-read when the file changes (no restart needed)."""

    def __init__(self, admin: str, model_classes: ModelClassStore | None = None,
                 loader=None) -> None:
        self.admin = admin
        self.model_classes = model_classes or ModelClassStore()
        self._load = loader or load_keys
        self._mtime: float | None = None
        self._keys: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _reload(self) -> None:
        try:
            mtime = KEYS_FILE.stat().st_mtime
        except OSError:
            mtime = -1.0
        if mtime == self._mtime:
            return
        self._keys = self._load()
        self._mtime = mtime

    def lookup(self, presented: str) -> str | None:
        """Return the key's name, or None. Constant-time on the hash.

        A key whose entry carries ``"disabled": true`` is skipped here, so
        its requests are rejected like an unknown key's; ``key enable``
        brings it back without changing the key value.
        """
        if not presented:
            return None
        if self.admin and hmac.compare_digest(presented, self.admin):
            return "admin"
        digest = hash_key(presented)
        with self._lock:
            self._reload()
            for name, meta in self._keys.items():
                if meta.get("disabled"):
                    continue
                stored = str(meta.get("hash", ""))
                if stored and hmac.compare_digest(digest, stored):
                    return name
        return None

    def names(self) -> dict[str, dict]:
        with self._lock:
            self._reload()
            return dict(self._keys)

    def allowed_models(self, name: str) -> set[str] | None:
        """Model keys this key may use; None means every model is allowed.

        A key entry may carry ``"classes": ["unrestricted", "testing"]``
        — the model classes it may use (see MODEL_CLASSES). Entries
        without that field get DEFAULT_KEY_CLASSES: everything except
        ``restricted`` models. The admin and no-auth pseudo-keys are
        never class-gated.
        """
        if name in ("admin", "no-auth"):
            return None
        with self._lock:
            self._reload()
            meta = self._keys.get(name)
        if not meta:
            return set()          # removed while its request was in flight: nothing (audit R4)
        grant = meta.get("classes") or list(DEFAULT_KEY_CLASSES)
        classes = {c for c in grant
                   if c in MODEL_CLASSES and c not in ADMIN_ONLY_CLASSES}
        return self.model_classes.allowed_keys(classes)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    router: Router
    key_store: KeyStore
    require_auth: bool = True
    max_body: int = 16 * 1024 * 1024
    chat_jobs = None            # local_ai_chatjobs.ChatJobs, set by cmd_serve
    keys = None                 # local_ai_keys.Keys (key requests, replacement), set by cmd_serve

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def parse_request(self) -> bool:
        ok = super().parse_request()
        if ok:
            old_header_names(self.headers)
        return ok

    # -- CORS (the website's chat page) -----------------------------------

    def _cors_origin(self):
        headers = getattr(self, "headers", None)
        origin = (headers.get("Origin") or "").rstrip("/") if headers is not None else ""
        return origin if origin and origin in CORS_ORIGINS else None

    def end_headers(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        """CORS preflight: no key needed, and only the website's origins pass."""
        ok = self._cors_origin() is not None
        self.send_response(204 if ok else 403)
        if ok:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", CORS_ALLOW_HEADERS)
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    # -- auth -------------------------------------------------------------

    def _bearer(self) -> str:
        raw = self.headers.get("Authorization") or ""
        if raw[:7].lower() == "bearer ":
            return raw[7:].strip()
        return (self.headers.get("x-api-key") or "").strip()

    @property
    def usage_key(self) -> str:
        """Who a request is shown and counted as: the caller's key name, or, only for the admin
        key, the name in x-local-ai-on-behalf-of (see _on_behalf_of). Never used for access."""
        return getattr(self, "_usage_key", None) or getattr(self, "client_key", "local")

    def _on_behalf_of(self, headers: dict) -> None:
        """The host's own services call the router with the admin key on a user's behalf (the
        ComfyUI wrapper's review_image; the image service's /v1/review until 2026-12-19). They name that user in x-local-ai-on-behalf-of, so the queue,
        the status page and the usage stats show the real person. Only the admin key may do it,
        and only for a key that exists; access is still decided by the admin key."""
        self._usage_key = None
        if getattr(self, "client_key", None) != "admin":
            return
        for hname, hval in headers.items():
            if hname.lower() == "x-local-ai-on-behalf-of":
                name = str(hval).strip()[:80]
                if name and name in self.key_store.names():
                    self._usage_key = name
                return

    def _authorize(self) -> bool:
        """Identify the caller. Sets self.client_key; 401s and returns False."""
        if not self.require_auth:
            self.client_key = "no-auth"
            return True
        name = self.key_store.lookup(self._bearer())
        if name is None:
            if self.keys is not None and self.keys.replaced_name(self._bearer()):
                self._error(401, "this key was replaced with a new one: use the new key",
                            "key_replaced")
                return False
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
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def _error(self, code: int, message: str, kind: str = "router_error") -> None:
        self._json(code, {"error": {"message": message, "type": kind}})

    def _retired_route(self, path: str) -> bool:
        """Answer requests for a retired service with 410 and where to go instead.

        Funnel sends a path with no mapping of its own to the router, so once a service's
        Funnel path is removed, old clients still calling it land here (the image service,
        retired 2026-12-19: older installs' generate_image, cancel_image, upscale_image and
        review_image, and people's own scripts). Answered before the key check: it says only
        that the service is gone. The connection closes (_json), so an unread body is fine."""
        for prefix, message in RETIRED_PATHS:
            if path == prefix or path.startswith(prefix + "/"):
                self._error(410, message, "service_retired")
                return True
        return False

    # -- routes -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if self._retired_route(path):
            return
        if self._keys_route("GET", path):
            return
        if path in ("/health", "/router/health"):
            self._json(200, {"status": "ok"})
            return
        if path == "/router/models":
            self._json(200, all_models_payload())
            return
        if not self._authorize():
            return
        if path == "/router/usage":
            # behind a key (audit R2: it named every key to anyone); a key sees only its own
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                days = max(1, min(366, int(qs.get("days", ["7"])[0])))
                limit = max(1, min(10000, int(qs.get("limit", ["50"])[0])))
            except ValueError:
                self._error(400, "days and limit are whole numbers", "invalid_request_error")
                return
            admin = self.client_key in ("admin", "no-auth")
            key_filter = qs.get("key", [None])[0] if admin else self.client_key
            records = self.router.usage.recent(limit=limit, key_filter=key_filter, days=days)
            summary = (self.router.usage.summary(days=days) if admin
                       else {"total_requests": len(records)})
            self._json(200, {"records": records, "summary": summary})
            return
        if path in ("/router/status", "/status"):
            st = self.router.status()
            if self.client_key not in ("admin", "no-auth"):
                st["sessions"] = {"count": len(st.get("sessions") or {})}   # ids are other people's
            self._json(200, st)
            return
        if path.startswith("/router/lease/"):
            if not self._lease_authorized():
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                wait_s = float(qs.get("wait", ["0"])[0])
            except ValueError:
                wait_s = 0.0
            info = self.router.lease_poll(path.rsplit("/", 1)[-1], wait_s,
                                          until_reclaim=as_bool(qs.get("reclaim", [""])[0]))
            if info is None:
                self._error(404, "unknown or expired lease", "not_found")
            else:
                self._json(200, info)
            return

        if path == "/v1/chat/jobs" or path.startswith("/v1/chat/jobs/"):
            self._guarded("chat jobs GET", self._chat_jobs_get, path)
            return

        provider, backend = split_provider(path)
        if backend.rstrip("/") != "/v1/models":
            # nothing else goes to an engine (ENGINE_POST_PATHS)
            self._error(404, "unknown path", "not_found")
            return
        allowed = self.key_store.allowed_models(self.client_key)
        specs = [BY_PROVIDER[provider]] if provider else list(SPECS)
        if allowed is not None:
            specs = [s for s in specs if s.key in allowed]
        self._json(200, models_payload(specs))

    def _lease_authorized(self) -> bool:
        """Leases are for the host's own job services: admin key only."""
        if self.client_key in ("admin", "no-auth"):
            return True
        self._error(403, "leases need the admin key", "forbidden")
        return False

    def do_DELETE(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if self._retired_route(path):
            return
        if self._keys_route("DELETE", path):
            return
        if not self._authorize():
            return
        if path.startswith("/router/lease/"):
            if not self._lease_authorized():
                return
            if self.router.lease_release(path.rsplit("/", 1)[-1]):
                self._json(200, {"released": True})
            else:
                self._error(404, "unknown or expired lease", "not_found")
            return
        if path.startswith("/v1/chat/jobs/"):
            self._guarded("chat jobs DELETE", self._chat_jobs_delete, path)
            return
        self._error(404, "unknown path", "not_found")

    # -- keys made in the person's browser (see local_ai_keys.py) ------------------

    def _client_addr(self) -> str:
        """Who sent a request, for the request limits: Tailscale Funnel connects from loopback
        and names the real client in X-Forwarded-For."""
        peer = self.client_address[0] if self.client_address else ""
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd[:64] if fwd and peer in ("127.0.0.1", "::1") else peer

    def _small_body(self):
        """A small JSON object body (key requests), or None after answering an error."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 4096:
            self._error(413, "request body too large", "payload_too_large")
            return None
        raw = self.rfile.read(length) if length else b""
        try:
            obj = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            obj = None
        if not isinstance(obj, dict):
            self._error(400, "request body is not a JSON object", "invalid_request_error")
            return None
        return obj

    def _keys_route(self, method: str, path: str) -> bool:
        """/v1/key, /v1/key-requests[...] and /v1/keys/replace. True when answered."""
        if not (path in ("/v1/key", "/v1/keys/replace") or path == "/v1/key-requests"
                or path.startswith("/v1/key-requests/")):
            return False
        keys = self.keys
        if keys is None:
            self._error(503, "key requests are not enabled on this host", "unavailable")
            return True
        parts = path.strip("/").split("/")
        try:
            # without a valid key: asking for one, and following the request with the new key
            if path == "/v1/key-requests" and method == "POST":
                b = self._small_body()
                if b is None:
                    return True
                res = keys.submit(b.get("name"), b.get("note"), b.get("hash"), self._client_addr())
                log.info("key request %s from %r", res["id"], res["name"])
                self._json(202, res)
                return True
            if len(parts) == 3 and parts[1] == "key-requests" and method in ("GET", "DELETE"):
                if method == "GET":
                    self._json(200, keys.status(parts[2], self._bearer()))
                else:
                    keys.withdraw(parts[2], self._bearer())
                    self._json(200, {"withdrawn": True})
                return True
            # with one
            if not self._authorize():
                return True
            name = self.client_key
            if path == "/v1/key" and method == "GET":
                meta = self.key_store.names().get(name) or {}
                out = {"name": name, "approver": keys.is_approver(name),
                       "classes": None if name in ("admin", "no-auth")
                       else (meta.get("classes") or list(DEFAULT_KEY_CLASSES)),
                       "replaced_at": meta.get("replaced_at")}
                prev = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("prev", [""])[0]
                if prev:
                    out["prev_replaced"] = prev.lower() in (meta.get("replaced") or [])
                self._json(200, out)
                return True
            if path == "/v1/keys/replace" and method == "POST":
                b = self._small_body()
                if b is None:
                    return True
                if name in ("admin", "no-auth"):
                    self._error(403, "this key cannot be replaced here", "forbidden")
                    return True
                res = keys.replace(name, self._bearer(), b.get("key"))
                log.info("key %s replaced by its holder (%d connections moved to the new key%s)",
                         name, res["connections"],
                         ", %d damaged ones left" % len(res["not_moved"]) if res["not_moved"] else "")
                self._json(200, res)
                return True
            if not keys.is_approver(name):
                self._error(403, "only an approver can see key requests", "forbidden")
                return True
            if path == "/v1/key-requests" and method == "GET":
                self._json(200, {"requests": keys.listing(), "classes": list(local_ai_keys.GRANTABLE),
                                 "default": list(local_ai_keys.DEFAULT_GRANT)})
                return True
            if (len(parts) == 4 and parts[1] == "key-requests" and parts[3] in ("approve", "decline")
                    and method == "POST"):
                b = self._small_body()
                if b is None:
                    return True
                res = keys.decide(parts[2], parts[3] == "approve", name, b.get("name"), b.get("classes"))
                log.info("key request %s %s by %s%s", parts[2], res["status"], name,
                         " as %r" % res["final"] if res.get("final") else "")
                self._json(200, res)
                return True
            self._error(404, "unknown path", "not_found")
            return True
        except local_ai_keys.KeysError as e:
            self._error(e.status, e.message, e.kind)
            return True
        except Exception as e:              # always an answer, never a dropped connection
            log.exception("key route %s %s failed", method, path)
            self._error(500, "the host could not do that (%s)"
                        % type(e).__name__, "server_error")
            return True

    # -- background chat jobs (see local_ai_chatjobs.py) --------------------------

    def _guarded(self, what: str, fn, *args) -> None:
        """Always an answer, never a dropped connection (review Q14), as the key routes do."""
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed", what)
            try:
                self._error(500, "the host could not do that (%s)" % type(e).__name__,
                            "server_error")
            except Exception:  # noqa: BLE001 — the reply had already started
                pass

    def _jobs_service(self):
        if self.chat_jobs is None:
            self._error(503, "background chat is not enabled on this host",
                        "unavailable")
            return None
        return self.chat_jobs

    def _job_id_from(self, path: str) -> tuple[str, str]:
        rest = path[len("/v1/chat/jobs"):].strip("/")
        head, _, tail = rest.partition("/")
        return head, tail

    def _chat_jobs_submit(self, parsed: dict) -> None:
        svc = self._jobs_service()
        if svc is None:
            return
        key = resolve_key(parsed, None)
        if not key:
            self._error(
                400,
                f"unknown model {parsed.get('model')!r}; known ids: "
                + ", ".join(sorted(BY_MODEL_ID)),
                "invalid_request_error",
            )
            return
        allowed = self.key_store.allowed_models(self.client_key)
        if allowed is not None and key not in allowed:
            self._error(
                403,
                f"key {self.client_key} is not allowed to use model "
                f"{BY_KEY[key].model_id}",
                "model_not_allowed",
            )
            return
        spec = BY_KEY[key]
        if not spec.vision and count_images(parsed):
            self._error(400, f"{spec.model_id} is text-only and cannot read "
                             "images", "image_input_not_supported")
            return
        try:
            view = svc.submit(self._bearer(), self.client_key, parsed,
                              spec.model_id, dict(self.headers.items()))
        except local_ai_chatjobs.JobError as exc:
            self._error(exc.status, exc.message, exc.kind)
            return
        self._json(202, view)

    def _chat_jobs_session_action(self, path: str, parsed: dict) -> None:
        """Explicit intent for a client session: stop it, or let it finish
        without the client. Owner-scoped: you can only touch your own jobs."""
        svc = self._jobs_service()
        if svc is None:
            return
        session = local_ai_chatjobs.clean_resume_key(str(parsed.get("session") or ""))
        if not session:
            self._error(400, "body must be {\"session\": \"<client session id>\"}",
                        "invalid_request_error")
            return
        if path.endswith("/cancel"):
            ids = svc.cancel_session(self.client_key, session)
            self._json(200, {"object": "chat.job.action", "action": "cancel",
                             "session": session, "jobs": ids})
        else:
            ids = svc.keep_session(self.client_key, session)
            self._json(200, {"object": "chat.job.action", "action": "background",
                             "session": session, "jobs": ids})

    def _chat_jobs_get(self, path: str) -> None:
        svc = self._jobs_service()
        if svc is None:
            return
        is_admin = self.client_key in ("admin", "no-auth")
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        job_id, sub = self._job_id_from(path)
        try:
            if not job_id:
                limit = int(qs.get("limit", ["50"])[0])
                owner = None if is_admin else self.client_key
                self._json(200, {"object": "list",
                                 "data": svc.list_jobs(owner, limit)})
                return
            if sub == "result":
                self._json(200, svc.result(job_id, self._bearer(),
                                           self.client_key, is_admin))
                return
            if sub == "events":
                start = int(qs.get("from", ["0"])[0])
                last_epoch = None
                last_id = (self.headers.get("Last-Event-ID") or "").strip()
                m = re.fullmatch(r"(?:([0-9]{1,6})-)?([0-9]{1,9})", last_id)
                if m:                             # SSE reconnect convention
                    start, last_epoch = int(m.group(2)) + 1, int(m.group(1) or 0)
                svc.reader_check(job_id, self.client_key)
                gen = svc.iter_events(job_id, self._bearer(), self.client_key,
                                      start=start, with_ids=True, last_epoch=last_epoch)
                self._stream_job_frames(gen, svc, job_id, counted=False,
                                        consume=False)
                return
            if sub:
                self._error(404, "unknown path", "not_found")
                return
            wait = float(qs.get("wait", ["0"])[0])
            self._json(200, svc.status(job_id, self.client_key, is_admin, wait))
        except ValueError:
            self._error(400, "bad query parameter", "invalid_request_error")
        except local_ai_chatjobs.JobError as exc:
            self._error(exc.status, exc.message, exc.kind)

    def _chat_jobs_delete(self, path: str) -> None:
        svc = self._jobs_service()
        if svc is None:
            return
        job_id, sub = self._job_id_from(path)
        if not job_id or sub:
            self._error(404, "unknown path", "not_found")
            return
        is_admin = self.client_key in ("admin", "no-auth")
        try:
            self._json(200, svc.delete(job_id, self.client_key, is_admin))
        except local_ai_chatjobs.JobError as exc:
            self._error(exc.status, exc.message, exc.kind)

    def _stream_job_frames(self, gen, svc, job_id: str, counted: bool,
                           consume: bool) -> None:
        """Write a job's SSE frames to this connection. Headers go out first
        so the client sees a live stream while the job waits in the queue. A
        dropped connection just detaches the reader; the job carries on."""
        started = False
        try:
            self._sse_start()
            started = True
            for frame in gen:
                self.wfile.write(frame)
                self.wfile.flush()
            if consume:
                svc.mark_consumed(job_id)
        except local_ai_chatjobs.JobError as exc:
            try:
                self._sse({"error": {"message": exc.message, "type": exc.kind}})
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, OSError):
            log.info("job reader for %s disconnected; the job continues", job_id)
        finally:
            gen.close()
            if counted and not started:
                svc.release_reader(job_id)

    def _resumable_chat(self, parsed: dict, provider, resume_hdr: str) -> bool:
        """Opt-in resumable chat: the request runs as a job so that a client
        that drops and retries with the same ``x-local-ai-resume`` key reattaches
        to the reply instead of starting over. Returns False to fall back to a
        normal streaming chat (no encryption library, unknown model, caps...)."""
        svc = self.chat_jobs
        if svc is None or not svc.available() or not self.require_auth:
            return False
        raw = self._bearer()
        if resume_hdr.strip().lower() == "auto":
            # Derived from the client's session id and the request body: a
            # retry (identical body) reattaches, the next agent step does not.
            rk = local_ai_chatjobs.derive_resume_key(
                local_ai_chatjobs.session_of(dict(self.headers.items())), parsed)
        else:
            rk = local_ai_chatjobs.clean_resume_key(resume_hdr)
        key = resolve_key(parsed, provider)
        if not raw or not rk or not key or self.router.dry_run:
            return False
        allowed = self.key_store.allowed_models(self.client_key)
        if allowed is not None and key not in allowed:
            return False
        spec = BY_KEY[key]
        if not spec.vision and count_images(parsed):
            return False
        existing = svc.find_resumable(self.client_key, rk)
        counted = existing is None
        if existing is not None:
            job_id = existing["id"]
        else:
            try:
                view = svc.submit(raw, self.client_key, parsed, spec.model_id,
                                  dict(self.headers.items()), mode="resumable",
                                  resume_key=rk, model_key=key)
            except local_ai_chatjobs.JobError:
                return False
            job_id = view["id"]
        gen = svc.iter_events(job_id, raw, self.client_key, counted=counted)
        self._stream_job_frames(gen, svc, job_id, counted=counted, consume=True)
        return True

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if self._retired_route(path):
            return
        if self._keys_route("POST", path):
            return
        provider, backend = split_provider(path)
        if not self._authorize():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > self.max_body:
            self._error(
                413,
                f"request body is {length} bytes; limit is {self.max_body}",
                "payload_too_large",
            )
            return
        body = self.rfile.read(length) if length else b""

        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error(400, "request body is not valid JSON", "invalid_request_error")
            return
        if not isinstance(parsed, dict):
            self._error(400, "request body must be a JSON object", "invalid_request_error")
            return
        if strip_queue_notices(parsed) | retired_rewrite(parsed) | effort_fix(parsed, provider):   # every path below gets the clean copy
            body = json.dumps(parsed, ensure_ascii=False).encode("utf-8")

        if path == "/v1/chat/jobs":
            self._guarded("chat jobs submit", self._chat_jobs_submit, parsed)
            return
        if path in ("/v1/chat/jobs/cancel", "/v1/chat/jobs/background"):
            self._guarded("chat jobs action", self._chat_jobs_session_action, path, parsed)
            return

        resume_hdr = self.headers.get("x-local-ai-resume")
        if (resume_hdr and parsed.get("stream") and self.chat_jobs is not None
                and backend.rstrip("/").endswith("/chat/completions")):
            if self._resumable_chat(parsed, provider, resume_hdr):
                return

        if path == "/router/restart":
            # admin only: restart ahead of everything, once the requests being answered are done
            if self.client_key not in ("admin", "no-auth"):
                self._error(403, "only the host's admin key can restart the router", "forbidden")
                return
            try:
                limit = float(parsed.get("limit_s", RESTART_LIMIT_S))
            except (TypeError, ValueError):
                self._error(400, "limit_s is a number of seconds", "invalid_request_error")
                return
            self._json(202, self.router.request_restart("admin", max(0.0, min(limit, 3600.0))))
            return

        if path.startswith("/router/lease/") and path.endswith("/pausable"):
            if not self._lease_authorized():
                return
            lease_id = path[len("/router/lease/"):-len("/pausable")]
            if self.router.lease_set_pausable(lease_id, as_bool(parsed.get("pausable"))):
                self._json(200, {"lease_id": lease_id,
                                 "pausable": as_bool(parsed.get("pausable"))})
            else:
                self._error(404, "unknown or expired lease", "not_found")
            return

        if path.startswith("/router/lease/") and path.endswith("/idle"):
            if not self._lease_authorized():
                return
            lease_id = path[len("/router/lease/"):-len("/idle")]
            if self.router.lease_set_idle(lease_id, as_bool(parsed.get("idle"))):
                self._json(200, {"lease_id": lease_id, "idle": as_bool(parsed.get("idle"))})
            else:
                self._error(404, "unknown or expired lease", "not_found")
            return

        if path == "/router/lease":
            if not self._lease_authorized():
                return
            try:
                lease = self.router.lease_request(
                    str(parsed.get("name") or "job")[:40],
                    float(parsed.get("gb", 0)),
                    str(parsed.get("client") or self.client_key)[:40],
                    held=as_bool(parsed.get("held")),
                    pausable=as_bool(parsed.get("pausable")),
                    interactive=as_bool(parsed.get("interactive")),
                )
            except (ValueError, TypeError) as exc:
                self._error(400, str(exc), "invalid_request_error")
                return
            self._json(202, self.router.lease_poll(lease.id) or {})
            return

        if backend.rstrip("/") not in ENGINE_POST_PATHS:
            self._error(404, "unknown path", "not_found")
            return

        key = resolve_key(parsed, provider)
        if not key:
            self._error(
                400,
                f"unknown model {parsed.get('model')!r}; known ids: "
                + ", ".join(sorted(BY_MODEL_ID)),
                "invalid_request_error",
            )
            return

        allowed = self.key_store.allowed_models(self.client_key)
        if allowed is not None and key not in allowed:
            self._error(
                403,
                f"key {self.client_key} is not allowed to use model "
                f"{BY_KEY[key].model_id}",
                "model_not_allowed",
            )
            return

        if self.router.dry_run:
            self._error(503, "router is in dry-run mode", "dry_run")
            return

        if self.router.queue_full():
            self._error(
                429,
                f"queue is full ({self.router.max_queue} requests); retry shortly",
                "queue_full",
            )
            return

        spec = BY_KEY[key]
        if not spec.vision and count_images(parsed):
            self._error(
                400,
                f"{spec.model_id} is text-only and cannot read images. Do "
                "not attach or read image files with this model; switch to a "
                "vision-capable model, or describe the image in text. "
                "(Tools such as generate_3d take an image file path and do "
                "not need the model to see the image.)",
                "image_input_not_supported",
            )
            return
        tokens, prompt, output = estimate_tokens(parsed, spec)
        headers = {k: v for k, v in self.headers.items()}
        self._on_behalf_of(headers)
        client = self.usage_key
        session_id = session_key(headers, parsed)
        if session_id is not None:
            # one key's session never waits on another's (audit R7); very long ids are hashed
            if len(session_id) > 200:
                session_id = "sha256:" + hashlib.sha256(session_id.encode()).hexdigest()
            session_id = f"{self.client_key}|{session_id}"
        streaming = bool(parsed.get("stream"))
        # Optional purpose tag (e.g. "enhance_prompt" from the image plugin).
        # Header lookup is case-insensitive (clients are free to capitalize);
        # sanitized hard: one short token, no free text in the usage log.
        purpose_hdr = ""
        for hname, hval in headers.items():
            if hname.lower() == "x-local-ai-purpose":
                purpose_hdr = hval
                break
        purpose = re.sub(r"[^a-z0-9_-]", "", purpose_hdr.lower())[:32]
        # Background chat jobs tag their loopback requests so the job manager
        # can tell its own requests from real chats (see local_ai_chatjobs.py).
        # Not a trust boundary: a client can only demote or mislabel itself.
        job_hdr = jobclass_hdr = agent_hdr = ""
        for hname, hval in headers.items():
            if hname.lower() == "x-local-ai-job":
                job_hdr = re.sub(r"[^A-Za-z0-9_-]", "", hval)[:48]
            elif hname.lower() == "x-local-ai-class":
                jobclass_hdr = re.sub(r"[^a-z]", "", hval.lower())[:12]
            elif hname.lower() == "x-local-ai-client" and hval.strip().lower() == "tasks-agent":
                # an agent task another AI delegated (local_ai_agent.py): not a person waiting, so
                # the task server's queue does not count it as a chat (see status "chat")
                agent_hdr = "1"
        deadline = time.time() + self.router.max_wait_s

        # Streaming clients get headers and keepalives immediately, so a long
        # wait (queue or a previous turn in the same session) does not look
        # like a dead connection to OpenCode.
        if streaming:
            self._sse_start()

        # OpenCode sends a second request for a conversation while the first
        # provider stream is still open (a steer/follow-up).  The engine
        # allows one generation per named session and answers HTTP 409
        # otherwise, which OpenCode retries until it gives up.  Wait for the
        # previous turn here instead; the wait is bounded by max_wait_s and
        # the client sees keepalives rather than an error.
        session_lease = None
        if session_id is not None:
            try:
                session_lease = self._wait_session(session_id, deadline, streaming)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            if session_lease is None:
                message = (
                    f"session {session_id} was busy for "
                    f"{int(self.router.max_wait_s)}s; retry shortly"
                )
                if streaming:
                    self._sse({"error": {"message": message,
                                         "type": "session_busy_timeout"}})
                else:
                    self._error(503, message, "session_busy_timeout")
                return

        enqueued = None
        try:
            # Re-check after the session wait: the queue can fill while a
            # turn waits for its predecessor (enqueue checks it again, atomically).
            tags = {k: v for k, v in (("purpose", purpose), ("job", job_hdr),
                                      ("jobclass", jobclass_hdr), ("agent", agent_hdr)) if v}
            req = self.router.enqueue(key, tokens, body, backend, headers, client,
                                      provider=provider, model_id=spec.model_id, meta=tags,
                                      limit=True)
            if req is None:
                message = (
                    f"queue is full ({self.router.max_queue} requests); "
                    "retry shortly"
                )
                if streaming:
                    self._sse({"error": {"message": message, "type": "queue_full"}})
                else:
                    self._error(429, message, "queue_full")
                return
            enqueued = req
            req.meta.update(
                est_prompt=prompt, est_output=output, ctx_limit=spec.context,
                images=count_images(parsed),
                queue_depth=max(0, self.router.queue_len() - 1),
            )

            # -- usage tracking: queued -------------------------------------
            self.router.usage.record(UsageEntry(
                seq=req.seq, key=self.usage_key, provider=provider,
                model_id=spec.model_id, status="queued", client=client,
                request_start=req.created, prompt_tokens=tokens,   # one request, one (seq, start) (review Q5)
                **usage_extra(req, "est_prompt", "est_output", "ctx_limit",
                              "images", "queue_depth", "purpose"),
            ))

            log.info(
                "request #%d %s prompt~%d out~%d total~%d from %s%s",
                req.seq, key, prompt, output, tokens, client,
                f" session={session_id}" if session_id else "",
            )

            if streaming:
                if not self._wait_streaming(req, deadline):
                    return
                try:
                    self._proxy_stream(req, spec, deadline)
                finally:
                    self.router.release(req)
                return

            while True:
                if req.event.wait(1.0):
                    break
                with self.router.lock:
                    if req.admitted:
                        break
                if time.time() >= deadline:
                    self.router.cancel(req)
                    self.router.usage.record(UsageEntry(
                        seq=req.seq, key=self.usage_key, provider=req.provider,
                        model_id=req.model_id, status="timeout",
                        client=req.client, request_start=req.created,
                        error=f"queue wait exceeded {int(self.router.max_wait_s)}s",
                        prompt_tokens=req.tokens,
                        **usage_extra(req, "purpose"),
                    ))
                    self._error(
                        503,
                        f"queue wait exceeded {int(self.router.max_wait_s)}s "
                        f"for {spec.model_id}",
                        "queue_timeout",
                    )
                    return

            if req.error:
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.usage_key, provider=req.provider,
                    model_id=req.model_id, status="error",
                    client=req.client, request_start=req.created,
                    error=req.error, prompt_tokens=req.tokens,
                ))
                self._error(503, req.error, "router_restarting" if req.meta.get("restarting")
                            else "model_start_failed")
                return

            try:
                self._forward("POST", provider, backend, req.body, req)
            finally:
                self.router.release(req)
        finally:
            # any way out (an exception included) gives the slot back: cancel() does nothing
            # after a release, and drops a request still queued or admitted (audit R3)
            if enqueued is not None:
                self.router.cancel(enqueued)
            if session_lease is not None:
                self.router.release_session(session_id, session_lease)

    # -- streaming helpers ------------------------------------------------

    def _sse_start(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _sse(self, payload: dict) -> None:
        self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
        self.wfile.flush()

    def _sse_comment(self, text: str) -> None:
        self.wfile.write(b": " + text.encode() + b"\n\n")
        self.wfile.flush()

    def _wait_session(
        self, session_id: str, deadline: float, streaming: bool,
    ) -> threading.Lock | None:
        """Wait until no other request for this conversation is in flight.

        Returns the held lock, or ``None`` when the deadline expires.  For
        streaming clients, send SSE comments while waiting so OpenCode's
        stream does not look idle; comments are invisible to the model and
        do not become assistant content.
        """
        lock = self.router.session_lock(session_id)
        announced = False
        try:
            while True:
                if lock.acquire(timeout=1.0):
                    self.router.mark_session_busy(session_id)
                    if announced:
                        log.info("session %s is free; forwarding", session_id)
                    return lock
                if time.time() >= deadline:
                    return None
                if not announced:
                    announced = True
                    self.router.mark_session_waiting(session_id)
                    log.info(
                        "session %s has a turn in flight; waiting", session_id
                    )
                if streaming:
                    self._sse_comment(
                        "waiting for the previous turn in this session"
                    )
        finally:
            if announced:
                self.router.mark_session_waiting_done(session_id)

    def _wait_streaming(self, req: Pending, deadline: float) -> bool:
        # There is no side channel to tell OpenCode "queued": the only
        # visible channel is the assistant text stream. Send one real chunk
        # with a marker so the session shows that the reply is waiting in
        # the queue; later keepalives stay invisible SSE comments.
        announced = False
        while True:
            if req.event.wait(2.0):
                if req.error:
                    self._sse({"error": {"message": req.error, "type": "router_restarting"
                                         if req.meta.get("restarting") else "model_start_failed"}})
                    return False
                return True
            with self.router.lock:
                if req.admitted:
                    return True
            if time.time() >= deadline:
                self.router.cancel(req)
                self._sse({
                    "error": {
                        "message": f"queue wait exceeded {int(self.router.max_wait_s)}s",
                        "type": "queue_timeout",
                    }
                })
                return False
            try:
                position = 1
                if not announced:
                    with self.router.lock:
                        try:
                            position = self.router.pending.index(req) + 1
                        except ValueError:
                            position = 1
                # Position 1 means nobody is ahead (usually just a short
                # model load), so stay quiet; announce only once someone is.
                # Agent tasks ask for no notice (x-local-ai-quiet): the text
                # would land in the model's own output and later context.
                if not announced and position >= 2 and queue_notice_wanted(self.headers):
                    self._sse({
                        "id": f"chatcmpl-mtplx-queued-{req.seq}",   # a wire id, kept at the rename (QUEUE_MARKER_ID)
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": req.model_id,
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "content": (
                                    f"[local-ai] Queued for {req.model_id} "
                                    f"(position {position} in queue). The "
                                    "model may still be loading while another "
                                    "model holds memory; this reply will "
                                    "continue once it is admitted.\n\n"
                                )
                            },
                            "finish_reason": None,
                        }],
                    })
                    announced = True
                else:
                    self.wfile.write(b": queued\n\n")
                    self.wfile.flush()
            except OSError:           # any socket error, not only these two (audit R3)
                self.router.cancel(req)
                return False

    def _proxy_stream(
        self, req: Pending, spec: Spec, deadline: float | None = None,
    ) -> None:
        headers = {
            k: v for k, v in req.headers.items()
            if k.lower() not in STRIP_HEADERS
        }
        headers["x-local-ai-router"] = "1"
        conn = None
        first_chunk = True
        output_tokens = 0
        tap: dict = {}
        failed = None       # why the stream failed: then its last usage line is "error", not "done"
        try:
            # Even with the per-session gate above, the engine can still see
            # the previous generation for a moment after its stream ends.
            # A 409 there is safe to retry: the rejected request did not
            # generate anything.
            while True:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", spec.port, timeout=DEFAULT_TIMEOUT_S
                )
                conn.request(
                    "POST", req.backend_path, body=req.body, headers=headers
                )
                resp = conn.getresponse()
                if (
                    resp.status == 409
                    and deadline is not None
                    and time.time() < deadline
                ):
                    raw = resp.read()
                    conn.close()
                    conn = None
                    try:
                        detail = json.loads(raw)["error"]["message"]
                    except Exception:
                        detail = raw.decode(errors="replace")[:500]
                    log.info(
                        "upstream %s still busy for #%d (%s); waiting",
                        spec.key, req.seq, detail,
                    )
                    self._sse_comment(
                        "waiting for the previous turn in this session"
                    )
                    time.sleep(1.0)
                    continue
                break
            if resp.status >= 400:
                raw = resp.read()
                try:
                    detail = json.loads(raw)["error"]["message"]
                except Exception:
                    detail = raw.decode(errors="replace")[:500]
                self._sse({"error": {"message": detail, "type": "upstream_error"}})
                failed = detail
                return
            reader = getattr(resp, "read1", resp.read)
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                # TTFT: record on first chunk
                if first_chunk:
                    first_chunk = False
                    self.router.usage.record(UsageEntry(
                        seq=req.seq, key=self.usage_key, provider=req.provider,
                        model_id=req.model_id, status="ttft",
                        client=req.client, request_start=req.created,
                        ttft_time=time.time(), prompt_tokens=req.tokens,
                        **usage_extra(req, "purpose"),
                    ))
                self.wfile.write(chunk)
                self.wfile.flush()
                # Count output tokens from SSE delta tokens
                for line in chunk.decode(errors="replace").split("\n"):
                    line = line.strip()
                    if line.startswith("data: "):
                        data = line[6:]
                        if data == "[DONE]":
                            continue
                        try:
                            obj = json.loads(data)
                            take_usage(obj, tap)
                            # Some engines end the stream with a
                            # usage-only chunk whose "choices" is [].
                            choices = obj.get("choices") or [{}]
                            delta = choices[0].get("delta") or {}
                            content = delta.get("content", "")
                            if content:
                                output_tokens += len(content.split())
                        except (json.JSONDecodeError, AttributeError,
                                IndexError, TypeError):
                            pass
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected from %s", spec.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("stream proxy to %s failed: %s", spec.key, exc)
            failed = str(exc) or type(exc).__name__
            try:
                self._sse({"error": {"message": str(exc), "type": "upstream_error"}})
            except Exception:
                pass
        finally:
            if conn is not None:
                conn.close()
            write_engine_log(spec.port, tap)
            if failed is not None:
                # an upstream error or a broken stream is not a request done with 0 tokens: the
                # stats page counts "done" lines (review Q5)
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.usage_key, provider=req.provider,
                    model_id=req.model_id, status="error",
                    client=req.client, request_start=req.created,
                    error=failed[:500], prompt_tokens=req.tokens,
                    **usage_extra(req, "purpose"),
                ))
            else:
                # Record done
                req_start = req.created
                resp_end = time.time()
                duration = resp_end - req_start
                throughput = output_tokens / duration if duration > 0 and output_tokens > 0 else 0
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.usage_key, provider=req.provider,
                    model_id=req.model_id, status="done",
                    client=req.client, request_start=req_start,
                    response_end=resp_end, output_tokens=output_tokens,
                    total_tokens=req.tokens + output_tokens,
                    duration_s=round(duration, 2),
                    throughput=round(throughput, 2),
                    **tap, **usage_extra(req, "est_prompt", "est_output", "ctx_limit",
                                         "images", "queue_depth", "cold_start",
                                         "evicted", "purpose"),
                ))

    # -- proxy ------------------------------------------------------------

    def _forward(
        self, method: str, provider: str | None, path: str,
        body: bytes, req: Pending | None = None,
    ) -> None:
        if req is None:
            # GETs that are not queued still need a model to talk to.
            # bare GETs (no provider prefix) go to the unrestricted default model
            key = BY_PROVIDER[provider].key if provider else DEFAULT_KEY
            spec = BY_KEY[key]
        else:
            spec = BY_KEY[req.key]

        if self.router.dry_run:
            self._error(503, "router is in dry-run mode", "dry_run")
            return

        # A bare GET must not wake a 20 GB model just to answer.
        if req is None and not port_is_up(spec.port):
            self._error(
                503,
                f"model {spec.model_id} is not loaded; a queued chat request "
                "will start it",
                "model_stopped",
            )
            return

        headers = {}
        source = req.headers if req else dict(self.headers.items())
        for k, v in source.items():
            if k.lower() in STRIP_HEADERS:
                continue
            headers[k] = v
        headers["x-local-ai-router"] = "1"

        conn = None
        first_chunk = True
        started = False
        output_tokens = 0
        tap: dict = {}
        failed = None       # as in _proxy_stream: a failed request's last usage line is "error"
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", spec.port, timeout=DEFAULT_TIMEOUT_S
            )
            conn.request(method, path, body=body or None, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                failed = f"the model answered HTTP {resp.status}"

            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "content-length", "connection"):
                    continue
                if k.lower().startswith("access-control-"):
                    continue          # the router sets CORS itself (end_headers)
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            started = True

            reader = getattr(resp, "read1", resp.read)
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                if first_chunk:
                    first_chunk = False
                    if req is not None:
                        self.router.usage.record(UsageEntry(
                            seq=req.seq, key=self.usage_key, provider=req.provider,
                            model_id=req.model_id, status="ttft",
                            client=req.client, request_start=req.created,
                            ttft_time=time.time(), prompt_tokens=req.tokens,
                            **usage_extra(req, "purpose"),
                        ))
                self.wfile.write(chunk)
                self.wfile.flush()
                # Count output tokens from JSON response
                try:
                    full_text = chunk.decode(errors="replace")
                    obj = json.loads(full_text)
                    take_usage(obj, tap)
                    for choice in obj.get("choices", []):
                        msg = choice.get("message", {})
                        content = msg.get("content", "")
                        if content:
                            output_tokens += len(content.split())
                except Exception:          # counting only; never break the reply (audit R11)
                    pass
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected from %s", spec.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("proxy to %s failed: %s", spec.key, exc)
            failed = str(exc) or type(exc).__name__
            if not started and not self.wfile.closed:
                try:
                    self._error(502, f"backend {spec.model_id} error: {exc}", "upstream_error")
                except Exception:
                    pass
        finally:
            if conn is not None:
                conn.close()
            if req is not None and failed is not None:
                write_engine_log(spec.port, tap)
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.usage_key, provider=req.provider,
                    model_id=req.model_id, status="error",
                    client=req.client, request_start=req.created,
                    error=failed[:500], prompt_tokens=req.tokens,
                    **usage_extra(req, "purpose"),
                ))
            elif req is not None:
                write_engine_log(spec.port, tap)
                req_start = req.created
                resp_end = time.time()
                duration = resp_end - req_start
                throughput = output_tokens / duration if duration > 0 and output_tokens > 0 else 0
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.usage_key, provider=req.provider,
                    model_id=req.model_id, status="done",
                    client=req.client, request_start=req_start,
                    response_end=resp_end, output_tokens=output_tokens,
                    total_tokens=req.tokens + output_tokens,
                    duration_s=round(duration, 2),
                    throughput=round(throughput, 2),
                    **tap, **usage_extra(req, "est_prompt", "est_output", "ctx_limit",
                                         "images", "queue_depth", "cold_start",
                                         "evicted", "purpose"),
                ))


class RouterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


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
    Handler.keys = local_ai_keys.Keys(KEYS_FILE, rekey=connections_rekey)
    Handler.require_auth = not args.no_auth
    Handler.max_body = int(args.max_body_mb * 1024 * 1024)

    router = Router(
        budget_gb=args.budget_gb,
        margin_gb=args.margin_gb,
        idle_s=args.idle_timeout,
        max_wait_s=args.max_wait,
        max_queue=args.max_queue,
        adopt=not args.no_adopt,
        dry_run=args.dry_run,
        stop_models_on_exit=args.stop_models_on_exit,
    )
    router.start()

    Handler.router = router
    router.lease_promote_s = args.chat_job_promote   # media waits like background chat jobs
    if local_ai_chatjobs is not None:
        jobs = local_ai_chatjobs.ChatJobs(
            HOME / ".local_ai" / "chat-jobs", f"http://127.0.0.1:{args.port}",
            retention_h=args.chat_job_retention_hours, router=router,
            grace_s=args.chat_job_grace, promote_s=args.chat_job_promote,
            reconnect_s=args.chat_job_reconnect,
        )
        jobs.adopt()
        jobs.start()
        Handler.chat_jobs = jobs
        router.job_is_background = jobs.is_background
        log.info(
            "background chat jobs %s (kept %.0f h after finishing; yield to a "
            "waiting chat after %.0f s; join the regular queue after %.0f s)",
            "on" if jobs.available() else "OFF: encryption library missing",
            args.chat_job_retention_hours, args.chat_job_grace,
            args.chat_job_promote,
        )
    server = RouterHTTPServer((args.host, args.port), Handler)

    RUN_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))

    stop = threading.Event()

    def _signal(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    log.info(
        "router listening on http://%s:%d (budget %.1f GB, idle %.0fs%s%s)",
        args.host, args.port, args.budget_gb, args.idle_timeout,
        ", dry-run" if args.dry_run else "",
        ", auth off" if args.no_auth else ", api keys on",
    )
    try:
        stop.wait()
    finally:
        log.info("shutting down")
        server.shutdown()
        server.server_close()
        router.shutdown()
        try:
            PID_FILE.unlink()
        except FileNotFoundError:
            pass
    return 0


def cmd_queue_restart(args: argparse.Namespace) -> int:
    """Restart the router ahead of everything waiting (see request_restart), and follow it."""
    base = f"http://127.0.0.1:{args.port}"
    admin = read_admin_key()
    if not admin:
        print("no admin key in ~/.local_ai/router.key", file=sys.stderr)
        return 1

    def call(method, path, body=None, timeout=5.0):
        rq = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                    headers={"Authorization": f"Bearer {admin}", "Content-Type": "application/json"})
        with urllib.request.urlopen(rq, timeout=timeout) as r:
            return json.load(r)

    def took(s):
        s = int(s)
        return f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"
    try:
        st = call("POST", "/router/restart", {"limit_s": args.limit})
    except Exception as exc:  # noqa: BLE001
        print(f"the router did not take the restart: {exc}", file=sys.stderr)
        return 1
    t0 = time.time()
    print(f"restart queued: nothing new starts; waiting for {st['in_flight']} request(s) being answered "
          f"(at most {took(args.limit)}); {st['queued']} waiting")
    last, down = None, False
    while time.time() - t0 < args.limit + 120:
        time.sleep(2)
        try:
            v = call("GET", "/router/status")
        except Exception:  # noqa: BLE001
            if not down:
                print(f"router stopped after {took(time.time() - t0)}; launchd is starting it again")
            down = True
            continue
        r = v.get("restart")
        if r is None:                       # a new router: it answered without a queued restart
            print(f"router back after {took(time.time() - t0)}")
            return 0
        now = (r["in_flight"], r["loading"])
        if now != last:
            print(f"  {took(r['waiting_s'])}: {r['in_flight']} request(s) still being answered"
                  + (", a model loading" if r["loading"] else ""))
            last = now
    print("the router did not come back in time: check ~/.local_ai/logs/launchd-router.log", file=sys.stderr)
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    url = f"http://127.0.0.1:{args.port}/router/status"
    req = urllib.request.Request(url)
    admin = read_admin_key()
    if admin:
        req.add_header("Authorization", f"Bearer {admin}")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.load(r)
    except Exception as exc:  # noqa: BLE001
        print(f"router is not running on port {args.port}: {exc}", file=sys.stderr)
        return 1

    print(
        f"used {data['used_gb']:.1f} / {data['budget_gb']:.1f} GB"
        f"   available {data['available_gb']:.1f} GB"
        f"   swap {data['swap_used_gb']:.1f} GB"
        f"   pressure {data['pressure_level']}"
    )
    print()
    print(f"{'model':9s} {'status':9s} {'active':>6s} {'base':>7s} {'port':>5s}  pack")
    for key, m in data["models"].items():
        print(
            f"{key:9s} {m['status']:9s} {m['active']:6d} "
            f"{m['base_gb']:6.1f}G {m['port']:5d}  {m['pack']}"
        )
    print()
    if data["queue"]:
        print(f"queue ({len(data['queue'])}/{data['max_queue']}):")
        for q in data["queue"]:
            print(
                f"  #{q['seq']} {q['model']:9s} ~{q['tokens']:6d} tok"
                f"  waiting {q['waiting_s']:6.1f}s  {q.get('client', 'local')}"
            )
    else:
        print("queue: empty")
    return 0


def cmd_models(_args: argparse.Namespace) -> int:
    store = ModelClassStore()
    print(f"{'key':9s} {'provider':16s} {'port':>5s} {'base':>6s} {'kv/tok':>7s} "
          f"{'ctx':>6s} {'par':>3s}  {'class':13s} pack")
    for s in SPECS:
        print(
            f"{s.key:9s} {s.provider:16s} {s.port:5d} {s.base_gb:5.1f}G "
            f"{s.kv_kib:6.1f}K {s.context:6d} {s.parallel:3d}  "
            f"{store.class_of(s.key):13s} {s.pack}"
        )
    return 0


def cmd_model(args: argparse.Namespace) -> int:
    """Show or change the per-model access class."""
    if args.action == "list":
        store = ModelClassStore()
        print(f"{'key':9s} {'class':13s} model id")
        for s in SPECS:
            print(f"{s.key:9s} {store.class_of(s.key):13s} {s.model_id}")
        for cap in MEDIA_CAPABILITIES:
            print(f"{cap:9s} {store.class_of(cap):13s} (media service)")
        print("\nClasses: unrestricted = every key holder; testing = every key "
              "holder except\nkeys granted fewer classes; restricted = only "
              "keys granted that class;\ndeprecated = the admin key only (never "
              "grantable to a key).\nModels missing from model-classes.json "
              "are unrestricted. The router picks\nfile changes up live, but "
              "change key grants with `key classes NAME`.")
        return 0

    spec = BY_KEY.get(args.key) or BY_MODEL_ID.get(args.key)
    capability = args.key if args.key in MEDIA_CAPABILITIES else None
    if not spec and not capability:
        print(f"unknown model {args.key!r}", file=sys.stderr)
        return 2
    if args.klass not in MODEL_CLASSES:
        print(f"unknown class {args.klass!r}; classes: "
              + ", ".join(MODEL_CLASSES), file=sys.stderr)
        return 2
    # Change one entry and keep every other one as it is in the file, even an
    # entry this router does not know: other services read this file too.
    try:
        raw = json.loads(MODEL_CLASSES_FILE.read_text()).get("models")
    except (OSError, json.JSONDecodeError, AttributeError):
        raw = None
    mapping = dict(raw) if isinstance(raw, dict) else load_model_classes()
    name = capability or spec.key
    mapping[name] = args.klass
    save_model_classes(mapping)
    print(f"{name} ({capability and 'media service' or spec.model_id}) "
          f"is now class {args.klass}")
    return 0


def cmd_opencode(args: argparse.Namespace) -> int:
    """Print the baseURL each OpenCode provider needs for router mode."""
    print("Point each provider at the router (replace the existing baseURL):\n")
    for s in SPECS:
        print(f"  {s.provider:16s} http://127.0.0.1:{args.port}/{s.provider}/v1")
    print("\nModel ids, limits, headers and agents stay exactly as they are.")
    return 0


def cmd_check(_args: argparse.Namespace) -> int:
    bad = 0
    for s in SPECS:
        problem = preflight(s)
        print(f"{s.key:9s} {'ok' if not problem else 'BLOCKED':8s} {s.pack}")
        if problem:
            bad += 1
            print(f"          {problem}")
    return 0 if bad == 0 else 1


def cmd_estimate(args: argparse.Namespace) -> int:
    spec = BY_KEY.get(args.model) or BY_MODEL_ID.get(args.model)
    if not spec:
        print(f"unknown model {args.model!r}", file=sys.stderr)
        return 2
    prompt = args.prompt_tokens
    if prompt is None:
        prompt = int(args.prompt_chars / 3.2 * 1.10) + 1
    total = min(prompt + args.max_tokens, spec.context)
    kv = kv_bytes(total, spec)
    base = spec.base_bytes
    print(f"model       {spec.pack}")
    print(f"prompt      {prompt} tokens")
    print(f"output      {args.max_tokens} tokens")
    print(f"total       {total} tokens (context {spec.context})")
    print(f"base        {base / 1e9:.2f} GB")
    print(f"kv          {kv / 1e9:.2f} GB  ({spec.kv_kib} KiB/token q8 + overhead)")
    print(f"resident    {(base + kv) / 1e9:.2f} GB")
    return 0


# The selftests' small model. Every model on the host is 58-80 GB since Inkling 2 Mini (34.5 GB)
# was retired on 2026-12-22, and the checks need one small enough to sit beside a lease or another
# model (34.5 + 68 > the 100 GB budget, 34.5 alone fits). This is a made-up spec with Inkling's
# measured numbers (BASE 34.5, KV 41, 192k, 8 slots), never started: every router in the tests is
# a dry run. benchmark/comfy/lease_e2e.py uses it too.
SMALL_TEST = "small-test"


def with_small_test(specs: tuple[Spec, ...]) -> tuple[Spec, ...]:
    if not specs or any(s.key == SMALL_TEST for s in specs):
        return specs
    base = next((s for s in specs if s.key == "qwen48"), specs[0])
    return specs + (replace(base, key=SMALL_TEST, provider="local-ai-small-test", model_id=SMALL_TEST,
                            port=2, base_gb=34.5, kv_kib=41, parallel=8, context=196608,
                            output=16384, fast_lane=False, efforts=()),)


def set_specs(specs: tuple[Spec, ...]) -> tuple[Spec, ...]:
    """Swap the model table (tests only). Returns the old one, to put back the same way."""
    global SPECS, BY_KEY, BY_PROVIDER, BY_MODEL_ID
    old = SPECS
    SPECS = tuple(specs)
    BY_KEY = {s.key: s for s in SPECS}
    BY_PROVIDER = {s.provider: s for s in SPECS}
    BY_MODEL_ID = {s.model_id: s for s in SPECS}
    BY_MODEL_ID.update({f"{s.provider}/{s.model_id}": s for s in SPECS})
    return old


def _fast_lane_selftest() -> int:
    """The fast lane's rules, on dry-run routers with a real scheduler thread.
    The caller pins the OS memory probes. Returns the number of checks. No conf
    sets FAST_LANE=yes since the 9B fast lane was retired (2026-12-08), so a
    made-up 9 GB model (the small test model's settings, never started: dry-run
    routers) stands in for one here: the rules, and the chat-first checks that use them,
    keep being tested."""
    global SPECS, BY_KEY
    saved = SPECS, BY_KEY
    if not any(sp.fast_lane for sp in SPECS) and SMALL_TEST in BY_KEY:
        stand_in = replace(BY_KEY[SMALL_TEST], key="fast-test", provider="local-ai-fast-test",
                           model_id="fast-test", port=1, base_gb=9.0, fast_lane=True)
        SPECS = SPECS + (stand_in,)
        BY_KEY = {sp.key: sp for sp in SPECS}
    try:
        return _fast_lane_checks()
    finally:
        SPECS, BY_KEY = saved


def _fast_lane_checks() -> int:
    fast = next((sp for sp in SPECS if sp.fast_lane), None)
    if fast is None or "qwen48" not in BY_KEY or SMALL_TEST not in BY_KEY:
        return 0
    big, mid = BY_KEY["qwen48"], BY_KEY[SMALL_TEST]
    assert fast.base_bytes + 1e9 < mid.base_bytes <= big.base_bytes
    checks = 0

    def until(cond, t=6.0):
        end = time.time() + t
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return cond()

    def router(budget_gb=DEFAULT_BUDGET_GB, **kw):
        r = Router(budget_gb=budget_gb, dry_run=True, adopt=False, **kw)
        r._preflight = lambda spec: None
        r.usage = type("NoUsageLog", (), {"record": lambda self, e: None})()
        return r

    def ready(r, *keys):
        for k in keys:
            st = r.models[k]
            st.status, st.base_bytes, st.last_used = "ready", st.spec.base_bytes, time.time()
            r.used += st.base_bytes

    def ask(r, spec, tokens=1000):
        return r.enqueue(spec.key, tokens, b"{}", "/v1/chat/completions", {},
                         provider=spec.provider, model_id=spec.model_id)

    # 1) Every slot of the big model is busy: a fast-lane request goes ahead of
    #    the waiting big-model request.
    r = router()
    ready(r, fast.key, big.key)
    r.models[big.key].active = big.parallel
    a, f = ask(r, big), ask(r, fast)
    r.start()
    assert until(lambda: f.admitted), "fast request did not go ahead"
    assert not a.admitted and list(r.pending) == [a]
    assert r.status()["active"][0]["fast_lane"]
    r.release(f)
    r.shutdown()
    checks += 1

    # 2) A job short of memory: the fast model is unloaded first and the big
    #    model stays (unloading the fast model alone makes room).
    gb = (big.base_bytes + fast.base_bytes) / 1e9 + 1.0
    lease_gb = gb - big.base_gb - 0.5
    r = router(gb)
    ready(r, fast.key, big.key)
    r.start()
    lease = r.lease_request("comfy", lease_gb, "admin")
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    assert r.models[fast.key].status == "stopped" and r.models[big.key].status == "ready"
    r.shutdown()
    checks += 1

    # 3) The fast model is busy: wait for it rather than unload the big model.
    #    A new fast request goes ahead of a young job (chat first), but not of
    #    one that has waited lease_promote_s, so a steady stream of fast requests
    #    cannot hold the job off for good.
    r = router(gb)
    ready(r, fast.key, big.key)
    f = ask(r, fast)
    with r.lock:
        r._admit(f, kv_bytes(1000, fast), time.time())
    lease = r.lease_request("comfy", lease_gb, "admin")
    r.start()
    time.sleep(1.0)
    assert r.lease_poll(lease.id)["status"] == "queued"
    assert r.models[big.key].status == "ready" and r.models[fast.key].status == "ready"
    f2 = ask(r, fast)                   # chat first: a young job lets it go ahead
    assert until(lambda: f2.admitted), "a chat did not go ahead of a young job"
    r.release(f2)
    with r.lock:
        lease.created -= r.lease_promote_s  # the job has now waited its turn
    f3 = ask(r, fast)                   # it waits for the fast lane: no going ahead
    time.sleep(1.0)
    assert not f3.admitted, "a fast request went ahead of a job waiting for the fast lane"
    r.cancel(f3)
    r.release(f)
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    assert r.models[big.key].status == "ready" and r.models[fast.key].status == "stopped"
    r.shutdown()
    checks += 1

    # 4) The head waits on memory a busy big model holds, and unloading the
    #    fast model would not be enough: it stays loaded, a fast request goes
    #    ahead (the head fits beside the fast lane once the big model is idle),
    #    and then the big model is the one unloaded.
    r = router(gb)
    ready(r, fast.key, big.key)
    r.models[big.key].active = 1
    h, f = ask(r, mid), ask(r, fast)
    r.start()
    assert until(lambda: f.admitted), "fast request did not go ahead of a head waiting on other work"
    time.sleep(0.5)
    assert not h.admitted
    assert r.models[fast.key].status == "ready" and r.fast_evicted_at == 0
    with r.lock:
        r.models[big.key].active = 0
        r.lock.notify_all()
    assert until(lambda: h.admitted and f.admitted)
    assert r.models[big.key].status == "stopped" and r.fast_evicted_at == 0
    r.shutdown()
    checks += 1

    # 5) Idle: the fast model is loaded by itself and never unloaded for idling.
    r = router(idle_s=0.0)
    ready(r, big.key)
    r.models[big.key].last_used = 1.0
    r.start()
    assert until(lambda: r.models[fast.key].status == "ready"
                 and r.models[big.key].status == "stopped")
    time.sleep(0.5)
    assert r.models[fast.key].status == "ready"
    r.shutdown()
    checks += 1

    # 6) Loads run on a worker thread: while another model loads, a fast-lane
    #    request is still admitted.
    r = router()
    ready(r, fast.key)
    slow = r._start_model
    r._start_model = lambda *a, **k: (time.sleep(2.0), slow(*a, **k))[1]
    h = ask(r, mid)
    r.start()
    assert until(lambda: r.models[mid.key].status == "starting")
    f = ask(r, fast)
    assert until(lambda: f.admitted, 1.0), "fast request waited for a load"
    assert r.models[mid.key].status == "starting" and not h.admitted
    assert until(lambda: h.admitted)
    r.shutdown()
    checks += 1

    # 8) A media job holds memory and the big model's request waits for it to
    #    end (the live case: an image job running, chats queued behind it). A
    #    fast request goes ahead; when the job ends, the big model loads beside
    #    the still-loaded fast lane.
    r = router()
    ready(r, fast.key)
    held = r.lease_request("image", 52.0, "image-service", held=True)
    h, f = ask(r, big), ask(r, fast)
    r.start()
    assert until(lambda: f.admitted), "fast request waited behind a media job"
    assert not h.admitted
    r.release(f)
    r.lease_release(held.id)
    assert until(lambda: h.admitted)
    assert r.models[fast.key].status == "ready" and r.fast_evicted_at == 0
    r.shutdown()
    checks += 1

    # 9) A media job that needs the fast lane's memory too (it fits only
    #    without it) and has waited its turn (a young one lets chat go first,
    #    see 10) waits for a busy big model: no fast request goes ahead, since
    #    each would have to be drained before the job could start.
    r = router(gb)
    ready(r, fast.key, big.key)
    r.models[big.key].active = 1
    lease = r.lease_request("3d", gb - 4.0, "admin")
    lease.created -= r.lease_promote_s
    f = ask(r, fast)
    r.start()
    time.sleep(1.0)
    assert not f.admitted, "a fast request went ahead of a job that needs its memory"
    assert r.lease_poll(lease.id)["status"] == "queued"
    with r.lock:
        r.models[big.key].active = 0
        r.lock.notify_all()
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    r.shutdown()
    checks += 1

    # 10) Media is background work: a chat that arrives after a young media job
    #     goes first, and the job waits while the chat runs and for CHAT_GRACE_S
    #     after its answer (the person's next turn usually follows), then runs.
    #     The job needs the big model's memory; the fast lane alone is not enough.
    r = router(gb)
    ready(r, fast.key, big.key)
    lease = r.lease_request("image", big.base_gb, "admin")
    h = ask(r, big)                              # arrives after the job
    r.start()
    assert until(lambda: h.admitted), "a chat did not go ahead of a young media job"
    time.sleep(0.5)
    assert r.lease_poll(lease.id)["status"] == "queued", "a media job started during a chat"
    assert r.status()["media_waits_for"] == "a chat is running"
    r.release(h)                                 # answered just now: grace
    time.sleep(1.0)
    assert r.lease_poll(lease.id)["status"] == "queued", \
        "a media job unloaded a chat model that had just answered"
    assert r.models[big.key].status == "ready"
    assert r.status()["media_waits_for"].startswith("a chat answered")
    with r.lock:
        r.last_chat -= CHAT_GRACE_S              # no next turn came
        r.lock.notify_all()
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    assert r.models[big.key].status == "stopped" and r.models[fast.key].status == "ready"
    assert r.status()["media_waits_for"] == ""
    r.shutdown()
    checks += 1

    # 11) Once the job has waited lease_promote_s it is served in arrival order,
    #     grace or not, so it always runs (like a promoted background chat job).
    r = router(gb)
    ready(r, fast.key, big.key)
    r.models[big.key].active = 1
    lease = r.lease_request("image", big.base_gb, "admin")
    lease.created -= r.lease_promote_s
    h = ask(r, big)
    r.start()
    time.sleep(1.0)
    assert not h.admitted, "a chat went ahead of a media job that had waited its turn"
    with r.lock:
        r.models[big.key].active -= 1
        r.models[big.key].last_used = r.last_chat = time.time()  # it just answered
        r.lock.notify_all()
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    assert r.models[big.key].status == "stopped" and not h.admitted
    r.shutdown()
    checks += 1

    # 12) A media job that fits beside a running chat still waits for it (it
    #     would share the GPU): it starts once the chat is quiet, and nothing is
    #     unloaded for it.
    r = router()
    ready(r, big.key)
    h = ask(r, big)
    r.start()
    assert until(lambda: h.admitted)
    lease = r.lease_request("3d", 10.0, "admin")
    time.sleep(1.0)
    assert r.lease_poll(lease.id)["status"] == "queued", "a media job started beside a running chat"
    r.release(h)
    with r.lock:
        r.last_chat -= CHAT_GRACE_S
        r.lock.notify_all()
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    assert r.models[big.key].status == "ready"
    r.shutdown()
    checks += 1

    # 13) Background chat jobs are background work too: media does not wait for
    #     one, and one finishing does not start the grace. A watched job (the
    #     chat jobs service says so) is a chat.
    r = router()
    ready(r, big.key)
    b = r.enqueue(big.key, 1000, b"{}", "/v1/chat/completions", {}, provider=big.provider,
                  model_id=big.model_id, meta={"job": "job1", "jobclass": "background"})
    r.start()
    assert until(lambda: b.admitted)
    lease = r.lease_request("3d", 10.0, "admin")
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted"), \
        "a media job waited behind a background chat job"
    r.lease_release(lease.id)
    r.release(b)
    assert r.last_chat == 0.0, "a background chat job counted as a chat"
    r.job_is_background = lambda jid, cls: jid != "job2"       # job2 is being watched
    w = r.enqueue(big.key, 1000, b"{}", "/v1/chat/completions", {}, provider=big.provider,
                  model_id=big.model_id, meta={"job": "job2", "jobclass": "background"})
    assert until(lambda: w.admitted)
    lease = r.lease_request("3d", 10.0, "admin")
    time.sleep(1.0)
    assert r.lease_poll(lease.id)["status"] == "queued", "a media job ran beside a watched job"
    r.release(w)
    assert r.last_chat > 0
    with r.lock:
        r.last_chat -= CHAT_GRACE_S
        r.lock.notify_all()
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted")
    r.shutdown()
    checks += 1

    # 14) With chats running all the time, a media job still runs once it has
    #     waited lease_promote_s (shortened here), beside the running chat.
    r = router()
    r.lease_promote_s = 1.5
    ready(r, big.key)
    h = ask(r, big)
    r.start()
    assert until(lambda: h.admitted)
    lease = r.lease_request("3d", 10.0, "admin")
    time.sleep(0.7)
    assert r.lease_poll(lease.id)["status"] == "queued"
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted", 3.0), \
        "a media job waited past lease_promote_s"
    assert h.admitted
    r.shutdown()
    checks += 1

    # 15) A holder between jobs (ComfyUI keeps its lease idle for 10 min) is
    #     asked to hand the memory back while a chat is going, and not before.
    r = router()
    ready(r, big.key)
    # 20 GB: the big model (69 GB since the 8-bit packs) and the 9 GB stand-in fit beside it
    held = r.lease_request("comfy", 20.0, "comfy-service", held=True)
    r.lease_set_idle(held.id, True)
    r.start()
    time.sleep(0.7)
    assert not r.lease_poll(held.id)["release_requested"], "an idle lease was asked back with no chat"
    h = ask(r, big)
    assert until(lambda: r.lease_poll(held.id)["release_requested"]), \
        "an idle media lease was kept while a chat ran"
    assert until(lambda: h.admitted)
    r.shutdown()
    checks += 1

    # 16) A video job (pausable lease) holds the memory and a chat arrives that cannot fit
    #     beside it: the holder is asked to pause, its waiting poll answers at once, and
    #     once it releases, the chat runs; the job's next lease waits for the chat as usual.
    r = router(fast_lane=False)
    held = r.lease_request("video", 92.0, "video-service", held=True, pausable=True)
    r.start()
    time.sleep(0.6)
    assert not r.lease_poll(held.id)["release_requested"], "a video was asked to pause with no chat"
    r.lease_set_pausable(held.id, False)          # say it is loading on a forced grant
    h = ask(r, big)
    time.sleep(0.6)
    answer: list = []
    waiter = threading.Thread(target=lambda: answer.append(
        (time.monotonic(), r.lease_poll(held.id, 10.0, until_reclaim=True))))
    waiter.start()
    time.sleep(0.3)
    assert not answer, "a pausable holder's poll answered before anything was asked"
    with r.lock:
        held.pausable = True                      # no notify here: only the request may wake it
    asked_at = time.monotonic()
    waiter.join(5.0)
    assert answer and answer[0][1]["release_requested"], "a chat waiting behind a video did not pause it"
    assert answer[0][0] - asked_at < 2.0, "the pause request reached the holder late"
    assert not h.admitted
    r.lease_release(held.id)
    assert until(lambda: h.admitted), "the chat did not run after the video paused"
    again = r.lease_request("video", 92.0, "video-service", pausable=True)
    time.sleep(0.6)
    assert r.lease_poll(again.id)["status"] == "queued", "a paused video came back during the chat"
    r.shutdown()
    checks += 1

    # 17) Nothing else pauses a video: not a lease that can't pause (or says it can't
    #     right now, e.g. while it decodes, which also withdraws an earlier request), not a
    #     background chat job, not another media lease.
    r = router(fast_lane=False)
    still = r.lease_request("video", 92.0, "video-service", held=True)
    r.start()
    h = ask(r, big)
    time.sleep(0.8)
    assert not r.lease_poll(still.id)["release_requested"], "a lease that can't pause was asked to"
    r.lease_set_pausable(still.id, True)
    assert until(lambda: r.lease_poll(still.id)["release_requested"])
    r.lease_set_pausable(still.id, False)
    assert not r.lease_poll(still.id)["release_requested"], "the request outlived the holder's no"
    r.shutdown()
    r = router(fast_lane=False)
    held = r.lease_request("video", 92.0, "video-service", held=True, pausable=True)
    r.start()
    b = r.enqueue(big.key, 1000, b"{}", "/v1/chat/completions", {}, provider=big.provider,
                  model_id=big.model_id, meta={"job": "job1", "jobclass": "background"})
    time.sleep(0.8)
    assert not r.lease_poll(held.id)["release_requested"], "a background chat job paused a video"
    assert not b.admitted
    r.shutdown()
    r = router(fast_lane=False)
    held = r.lease_request("video", 92.0, "video-service", held=True, pausable=True)
    r.start()
    other = r.lease_request("image", 52.0, "image-service")
    other.created -= r.lease_promote_s
    time.sleep(0.8)
    assert not r.lease_poll(held.id)["release_requested"], "a media job paused a video"
    r.shutdown()
    checks += 1

    # 18) A lease granted over a chat (it had waited lease_promote_s) is marked forced, so
    #     its holder makes progress before it may be paused again; one granted when chat is
    #     quiet is not.
    r = router(fast_lane=False)
    r.lease_promote_s = 1.0
    ready(r, big.key)
    h = ask(r, big)
    r.start()
    assert until(lambda: h.admitted)
    lease = r.lease_request("3d", 10.0, "admin", pausable=True)
    assert until(lambda: r.lease_poll(lease.id)["status"] == "granted", 3.0)
    assert r.lease_poll(lease.id)["forced"], "a lease granted over a chat was not marked forced"
    r.release(h)
    r.lease_release(lease.id)
    with r.lock:
        r.last_chat -= CHAT_GRACE_S
    quiet = r.lease_request("3d", 10.0, "admin", pausable=True)
    assert until(lambda: r.lease_poll(quiet.id)["status"] == "granted")
    assert not r.lease_poll(quiet.id)["forced"]
    r.shutdown()
    checks += 1

    # 19) A voice step for a chat page (an interactive lease) is part of the chat: it does not
    #     wait while chats are going, and goes ahead of a media lease that does; that one still
    #     waits. A big lease asking to be interactive is an ordinary one.
    r = router(fast_lane=False)
    ready(r, big.key)
    h = ask(r, big)
    r.start()
    assert until(lambda: h.admitted)
    media = r.lease_request("image", 11.0, "image-service")
    voice = r.lease_request("studio", 7.0, "studio", interactive=True)
    assert until(lambda: r.lease_poll(voice.id)["status"] == "granted", 3.0), \
        "a voice step waited for a running chat"
    assert r.lease_poll(media.id)["status"] == "queued", "media went ahead with the voice step"
    assert not r.lease_poll(voice.id)["forced"], "a voice step was marked forced"
    assert r.status()["leases"][0]["interactive"] is True
    assert r.models[big.key].status == "ready", "the chat model was stopped for a voice step"
    r.lease_release(voice.id)
    r.release(h)
    time.sleep(0.6)
    assert r.lease_poll(media.id)["status"] == "queued", "media did not wait for the chat grace"
    huge = r.lease_request("studio", INTERACTIVE_MAX_GB + 1, "studio", interactive=True)
    assert not huge.interactive, "a big lease was let in as part of a chat"
    r.shutdown()
    checks += 1

    # 20) A voice step that can't fit asks a pausable video to step aside, like a chat does;
    #     an ordinary lease doesn't (17). It runs once the video lets go.
    r = router(fast_lane=False)
    held = r.lease_request("video", 92.0, "video-service", held=True, pausable=True)
    r.start()
    voice = r.lease_request("studio", 12.0, "studio", interactive=True)
    assert until(lambda: r.lease_poll(held.id)["release_requested"], 3.0), \
        "a voice step that can't fit did not ask the video to pause"
    assert r.lease_poll(voice.id)["status"] == "queued"
    r.lease_release(held.id)
    assert until(lambda: r.lease_poll(voice.id)["status"] == "granted", 3.0)
    r.shutdown()
    checks += 1

    # 7) Without the fast lane, nothing is preloaded.
    r = router(fast_lane=False)
    r.start()
    time.sleep(0.5)
    assert r.models[fast.key].status == "stopped"
    r.shutdown()
    checks += 1

    # 8) A queued restart goes ahead of everything (request_restart): nothing new is admitted and
    #    no lease granted; once the running request is done, the waiting ones are told to retry.
    r = router()
    ready(r, big.key)
    running = ask(r, big)
    with r.lock:
        r._admit(running, kv_bytes(1000, big), time.time())
    st = r.request_restart("test", 60)
    assert st["restarting"] and st["in_flight"] == 1, st
    waiting = ask(r, big)
    lease = r.lease_request("image", 5.0, "admin")
    r.start()
    time.sleep(1.0)
    assert not waiting.admitted and r.lease_poll(lease.id)["status"] == "queued", \
        "something started while a restart was queued"
    rs = r.status()["restart"]
    assert rs and rs["in_flight"] == 1 and rs["queued"] == 2, rs
    r.release(running)
    assert until(lambda: waiting.event.is_set()), "the restart did not go once the request was done"
    assert waiting.meta.get("restarting") and "restarting" in (waiting.error or "") and not waiting.admitted
    assert r.request_restart("again", 60)["restarting"]      # asking twice is harmless
    r.shutdown()
    checks += 1

    # 9) A request still running at the limit doesn't hold the restart off for good.
    r = router()
    ready(r, big.key)
    stuck = ask(r, big)
    with r.lock:
        r._admit(stuck, kv_bytes(1000, big), time.time())
    waiting = ask(r, big)
    r.request_restart("test", 0.5)
    r.start()
    assert until(lambda: waiting.event.is_set()), "the limit did not end the wait"
    r.shutdown()
    return checks + 1


def cmd_selftest(_args: argparse.Namespace) -> int:
    saved = set_specs(with_small_test(SPECS))
    try:
        return _selftest(_args)
    finally:
        set_specs(saved)


def _selftest(_args: argparse.Namespace) -> int:
    # never the real usage log: the public stats count every line in it (audit R10)
    global USAGE_LOG_FILE
    import tempfile as _tf
    USAGE_LOG_FILE = Path(_tf.mkdtemp(prefix="local-ai-selftest-usage-")) / "usage.jsonl"
    # The checks below use the small test model (34.5 GB, see SMALL_TEST) and two models on the
    # host today, qwen48 and qwen4ou8 (69 / 68 GB, large).
    ink, ou, ou8 = BY_KEY[SMALL_TEST], BY_KEY["qwen48"], BY_KEY["qwen4ou8"]

    # estimation is monotonic and caps at context
    body = {"messages": [{"role": "user", "content": "x" * (ink.context * 5)}], "max_tokens": 16384}
    total, prompt, out = estimate_tokens(body, ink)
    assert prompt > 100_000, prompt
    assert total == ink.context, total
    assert out == 16384, out

    # kv_bytes follows the conf's measured KV_KIB (x1.1 plus the fixed
    # per-request overhead)
    kv = kv_bytes(76_000, ink)
    expect = 76_000 * ink.kv_kib * 1024 * 1.10 + 256 * 1024 * 1024
    assert abs(kv - expect) < 1e6 and 1e9 < kv < 12e9, kv

    # lookup paths
    assert resolve_key({"model": ink.model_id}, None) == SMALL_TEST
    assert resolve_key({"model": f"{ink.provider}/{ink.model_id}"}, None) == SMALL_TEST
    assert resolve_key({}, ou.provider) == "qwen48"

    # FIFO order is preserved by the queue
    r = Router(dry_run=True, adopt=False)
    a = r.enqueue(SMALL_TEST, 1000, b"{}", "/v1/chat/completions", {},
                  provider=ink.provider, model_id=ink.model_id)
    b = r.enqueue("qwen48", 1000, b"{}", "/v1/chat/completions", {},
                  provider=ou.provider, model_id=ou.model_id)
    assert [p.seq for p in r.pending] == [a.seq, b.seq]
    assert r.pending[0].key == SMALL_TEST
    assert a.provider == ink.provider
    assert b.model_id == ou.model_id

    # provider prefix parsing
    assert split_provider("/local-ai-qwen48/v1/chat/completions") == (
        "local-ai-qwen48", "/v1/chat/completions"
    )
    assert split_provider("/local-ai-qwen48/v1") == ("local-ai-qwen48", "/v1")
    # a retired 6-bit model (an OpenCode config from before its retirement) reaches its successor
    if "local-ai-qwen4ou" in RETIRED_TO:
        assert split_provider("/local-ai-qwen4ou/v1/chat/completions") == ("local-ai-qwen4ou8", "/v1/chat/completions")
        _rb = {"model": "local-ai-qwen4-35b-a3b-openuncensored"}
        assert retired_rewrite(_rb) and _rb["model"] == BY_KEY["qwen4ou8"].model_id
        _rb = {"model": "local-ai-qwen4/local-ai-qwen4-35b-a3b"}
        assert retired_rewrite(_rb) and _rb["model"] == BY_KEY["qwen48"].model_id
        _rb = {"model": BY_KEY["qwen48"].model_id}
        assert not retired_rewrite(_rb) and not retired_rewrite({"model": "nope"})
        assert "local-ai-qwen4" not in BY_PROVIDER and DEFAULT_KEY == "qwen48"
    # Inkling and the two Gemmas (retired 2026-12-22) go to their class's default model
    if "local-ai-gemma4u" in RETIRED_TO:
        assert split_provider("/local-ai-gemma4u/v1/chat/completions") == ("local-ai-qwen4ou8", "/v1/chat/completions")
        assert split_provider("/local-ai-inkling/v1/chat/completions") == ("local-ai-qwen48", "/v1/chat/completions")
        for _old, _new in (("local-ai-gemma-4-31b", "qwen48"), ("local-ai-gemma4/local-ai-gemma-4-31b", "qwen48"),
                           ("local-ai-gemma-4-26b-a4b-uncensored", "qwen4ou8"),
                           ("local-ai-inkling/local-ai-inkling-2-mini-optimized-quality", "qwen48")):
            _rb = {"model": _old}
            assert retired_rewrite(_rb) and _rb["model"] == BY_KEY[_new].model_id, (_old, _rb)
        assert not {"local-ai-inkling", "local-ai-gemma4", "local-ai-gemma4u"} & set(BY_PROVIDER)
    # the rename (2026-12-22): every current model answers to its old provider and model id
    for _s in [x for x in SPECS if x.provider.startswith(PREFIX) and x.model_id.startswith(PREFIX)]:
        _old = "mtplx-" + _s.provider[len("local-ai-"):]
        assert split_provider(f"/{_old}/v1/chat/completions") == (_s.provider, "/v1/chat/completions"), _old
        _rb = {"model": "mtplx-" + _s.model_id[len("local-ai-"):]}
        assert retired_rewrite(_rb) and _rb["model"] == _s.model_id, _rb
        _rb = {"model": f"{_old}/mtplx-" + _s.model_id[len("local-ai-"):]}
        assert retired_rewrite(_rb) and _rb["model"] == _s.model_id, _rb
    assert split_provider("/local-ai-qwen4/v1/chat/completions") == (None, "/local-ai-qwen4/v1/chat/completions")
    _hm = http.client.HTTPMessage()
    _hm["X-Mtplx-Session-Id"] = "ses_old"; _hm["x-mtplx-quiet"] = "1"; _hm["x-local-ai-client"] = "new"
    _hm["x-mtplx-client"] = "old"
    old_header_names(_hm)
    assert _hm.get("x-local-ai-session-id") == "ses_old" and not queue_notice_wanted(_hm)
    assert _hm.get("x-local-ai-client") == "new", "a new header wins over the old one"
    assert split_provider("/v1/models") == (None, "/v1/models")

    # ledger math. Pin the OS probes so the test is deterministic on a busy box.
    global system_available_bytes, pressure_level
    real_avail, real_press = system_available_bytes, pressure_level
    system_available_bytes = lambda: 120_000_000_000
    pressure_level = lambda: 1
    try:
        r.used = 0
        st = r.models[SMALL_TEST]
        st.status = "ready"
        st.base_bytes = ink.base_bytes
        r.used = st.base_bytes
        assert not r._fits(ou8.base_bytes)              # small + qwen4ou8 > budget
        r.used = 0
        assert r._fits(ou8.base_bytes)                  # qwen4ou8 alone fits
        # system gates hold a request, but not forever when the router is idle
        pressure_level = lambda: 2
        r.pending.clear(); r.leases.clear()
        for m in r.models.values():
            m.active = 0
        r.models[SMALL_TEST].status = "stopped"; r.used = 0
        assert not r._fits(ink.base_bytes)              # pressure 2 holds it
        r.enqueue(SMALL_TEST, 1000, b"{}", "/v1/chat/completions", {},
                  provider=ink.provider, model_id="x")
        assert not r._fits(ink.base_bytes)              # not waited long enough
        r.pending[0].created -= STARVE_OVERRIDE_S + 1
        assert r._fits(ink.base_bytes)                  # idle + starved: admit
        r.models[SMALL_TEST].active = 1
        assert not r._fits(ink.base_bytes)              # busy router: still held
        r.models[SMALL_TEST].active = 0
        r.used = r.budget
        assert not r._fits(ink.base_bytes)              # ledger always applies
        r.pending.clear(); r.used = 0
        pressure_level = lambda: 1
    finally:
        system_available_bytes, pressure_level = real_avail, real_press

    # cancel/release are idempotent and return the slot exactly once
    r2 = Router(dry_run=True, adopt=False)
    st2 = r2.models[SMALL_TEST]
    st2.status = "ready"
    st2.base_bytes = ink.base_bytes
    r2.used = st2.base_bytes
    p = r2.enqueue(SMALL_TEST, 1000, b"{}", "/v1/chat/completions", {},
                   provider=ink.provider, model_id=ink.model_id)
    with r2.lock:
        r2.pending.popleft()
        p.admitted = True
        p.cost = kv_bytes(1000, st2.spec)
        st2.active = 1
        r2.used += p.cost
    r2.cancel(p)
    assert st2.active == 0 and p.cost == 0
    assert r2.used == st2.base_bytes
    r2.cancel(p)
    r2.release(p)
    assert st2.active == 0
    assert r2.used == st2.base_bytes

    # LRU victim choice skips busy models and the head's own model
    r3 = Router(dry_run=True, adopt=False, max_queue=1)
    for k, used_at in ((SMALL_TEST, 100.0), ("qwen4ou8", 200.0), ("qwen48", 300.0)):
        s = r3.models[k]
        s.status = "ready"
        s.base_bytes = BY_KEY[k].base_bytes
        s.last_used = used_at                      # the small model is the least recently used
    r3.models["qwen4ou8"].active = 1
    assert r3._victim(exclude="qwen48").spec.key == SMALL_TEST
    r3.models[SMALL_TEST].active = 1
    assert r3._victim(exclude="qwen48") is None
    r3.enqueue("qwen48", 1000, b"{}", "/v1/chat/completions", {},
               provider=ou.provider, model_id=ou.model_id)
    assert r3.queue_full()

    # status "chat": which queued requests are a person's chat (the agent task queue waits for
    # those), not background chat jobs or agent tasks another AI delegated
    rq = Router(dry_run=True, adopt=False)
    for meta in ({}, {"agent": "1"}, {"job": "j9", "jobclass": "background"}):
        rq.enqueue("qwen48", 1000, b"{}", "/v1/chat/completions", {}, provider=ou.provider,
                   model_id=ou.model_id, meta=meta)
    assert [q["chat"] for q in rq.status()["queue"]] == [True, False, False], rq.status()["queue"]

    # head_blockers(): why the head of the queue cannot start (read by the
    # background chat job policy)
    rb = Router(dry_run=True, adopt=False)
    assert rb.head_blockers() is None
    for k in (SMALL_TEST, "qwen48"):
        rb.models[k].status = "ready"
        rb.models[k].base_bytes = BY_KEY[k].base_bytes
        rb.models[k].last_used = 1.0
    sp = ou
    rb.enqueue("qwen48", 1000, b"{}", "/v1/chat/completions", {},
               provider=sp.provider, model_id=sp.model_id)
    rb.models["qwen48"].active = sp.parallel
    hb = rb.head_blockers()
    assert hb["kind"] == "slots" and hb["models"] == ["qwen48"], hb
    rb.models["qwen48"].active = 0
    rb._fits = lambda need: False                  # no room, and...
    rb.models[SMALL_TEST].active = 1                # ...the only other model is busy
    hb = rb.head_blockers()
    assert hb["kind"] == "memory" and hb["models"] == [SMALL_TEST], hb
    rb.models[SMALL_TEST].active = 0                # an idle model can be evicted
    assert rb.head_blockers()["kind"] == "ok"
    rb.models["qwen48"].status = "starting"
    assert rb.head_blockers()["kind"] == "loading"

    # an unfinished download is rejected before anything is evicted
    missing = Spec(
        key="x", provider="x", port=9, pack="No-Such-Pack",
        model_id="x", base_gb=1, kv_kib=1, parallel=1, context=1, output=1,
    )
    assert preflight(missing) is not None

    # api keys: admin round-trip, wrong key rejected, hashes one-way
    ks = KeyStore("mtr_admin")
    assert ks.lookup("mtr_admin") == "admin"
    assert ks.lookup("mtr_wrong") is None
    assert ks.lookup("") is None
    assert hash_key("x") == hashlib.sha256(b"x").hexdigest()
    assert new_key().startswith(KEY_PREFIX)

    # disabled keys: lookup skips them until re-enabled (the key value works
    # again unchanged; only the flag moves)
    ks4 = KeyStore("mtr_admin", loader=lambda: {
        "off": {"hash": hash_key("k-off"), "disabled": True},
        "on": {"hash": hash_key("k-on")},
    })
    assert ks4.lookup("k-off") is None
    assert ks4.lookup("k-on") == "on"
    assert ks4.lookup("mtr_admin") == "admin"

    # model classes: models without an entry are unrestricted; a key's
    # class grant gates which models it can use; admin/no-auth see all
    mc = ModelClassStore(loader=lambda: {SMALL_TEST: "testing",
                                          "qwen4ou8": "restricted"})
    assert mc.class_of(SMALL_TEST) == "testing"
    assert mc.class_of("qwen48") == "unrestricted"  # not in the mapping
    ks2 = KeyStore("mtr_admin", mc, loader=lambda: {
        "pat": {"hash": "", "classes": ["unrestricted"]},
        "sam": {"hash": "", "classes": ["unrestricted", "testing", "restricted"]},
        "alice": {"hash": ""},  # default grant: unrestricted + testing
    })
    # Written against the mock's classes dynamically so a new model conf
    # does not silently break the suite (only small-test/qwen4ou8 are
    # non-unrestricted in the mock mapping above).
    assert ks2.allowed_models("pat") == set(BY_KEY) - {SMALL_TEST, "qwen4ou8"}
    assert ks2.allowed_models("sam") == set(BY_KEY)
    assert ks2.allowed_models("alice") == set(BY_KEY) - {"qwen4ou8"}
    assert ks2.allowed_models("admin") is None
    assert ks2.allowed_models("no-auth") is None

    # deprecated models: admin only, even if a key's grant names the class
    mc3 = ModelClassStore(loader=lambda: {"qwen48": "deprecated", "qwen4ou8": "deprecated"})
    ks3 = KeyStore("mtr_admin", mc3, loader=lambda: {
        "plain": {"hash": ""},
        "everything": {"hash": "", "classes": list(MODEL_CLASSES)},
    })
    assert ks3.allowed_models("plain") == set(BY_KEY) - {"qwen48", "qwen4ou8"}
    assert ks3.allowed_models("everything") == set(BY_KEY) - {"qwen48", "qwen4ou8"}
    assert ks3.allowed_models("admin") is None

    # `model set` changes one entry and keeps the rest, unknown ones included
    global MODEL_CLASSES_FILE
    import tempfile
    real_classes_file = MODEL_CLASSES_FILE
    with tempfile.TemporaryDirectory() as td:
        MODEL_CLASSES_FILE = Path(td) / "model-classes.json"
        MODEL_CLASSES_FILE.write_text(json.dumps({"models": {
            "comfy": "restricted", "some-other-service": "restricted", "qwen48": "unrestricted"}}))
        try:
            cmd_model(argparse.Namespace(action="set", key="qwen48", klass="testing"))
            kept = json.loads(MODEL_CLASSES_FILE.read_text())["models"]
        finally:
            MODEL_CLASSES_FILE = real_classes_file
    assert kept == {"comfy": "restricted", "some-other-service": "restricted",
                    "qwen48": "testing"}, kept

    # usage logger: basic round-trip
    ul = UsageLogger()
    ul.record(UsageEntry(
        seq=999, key="testuser", provider=ink.provider,
        model_id=ink.model_id, status="done",
        client="test", request_start=time.time() - 60,
        response_end=time.time(), output_tokens=100,
        total_tokens=1000, duration_s=5.0, throughput=20.0,
    ))
    recs = ul.recent(limit=10, key_filter="testuser")
    assert len(recs) == 1
    assert recs[0]["seq"] == 999
    assert recs[0]["output_tokens"] == 100
    summary = ul.summary(days=7)
    assert summary["total_requests"] >= 1
    assert "by_key" in summary
    assert "by_model" in summary

    # session keys mirror the engine's named-session resolution
    assert session_key({"X-Local-Ai-Session-Id": "ses_1"}, {}) == "ses_1"
    assert session_key({"x-session-affinity": "ses_2"}, {}) == "ses_2"
    assert session_key(
        {"x-session-affinity": "ses_2", "x-local-ai-request-kind": "title"}, {}
    ) is None
    assert session_key({}, {"metadata": {"session_id": "ses_3"}}) == "ses_3"
    assert session_key({}, {}) is None
    assert session_key(
        {"x-claude-code-session-id": "cc", "x-claude-code-agent-id": "a1"}, {}
    ) == "cc:agent:a1"

    # per-session lock serializes a second turn until the first releases
    r4 = Router(dry_run=True, adopt=False)
    lock = r4.session_lock("ses_4")
    assert lock.acquire(timeout=1)
    r4.mark_session_busy("ses_4")
    acquired: list[bool] = []

    def _second_turn() -> None:
        acquired.append(lock.acquire(timeout=5))
        if acquired[-1]:
            r4.mark_session_busy("ses_4")

    t = threading.Thread(target=_second_turn)
    t.start()
    time.sleep(0.2)
    assert acquired == []
    r4.release_session("ses_4", lock)
    t.join(timeout=2)
    assert acquired == [True]
    assert not t.is_alive()
    r4.release_session("ses_4", lock)

    # memory leases: a big job evicts idle chat models, then holds the memory
    # until released; chat requests wait meanwhile; an abandoned lease expires.
    system_available_bytes = lambda: 120_000_000_000  # noqa: E731
    pressure_level = lambda: 1  # noqa: E731
    try:
        r5 = Router(dry_run=True, adopt=False, fast_lane=False)
        m = r5.models["qwen4ou8"]
        m.status = "ready"
        m.base_bytes = BY_KEY["qwen4ou8"].base_bytes
        r5.used = m.base_bytes
        r5.start()
        lease = r5.lease_request("video", 85.0, "admin")
        for _ in range(40):
            if r5.lease_poll(lease.id)["status"] == "granted":
                break
            time.sleep(0.1)
        assert r5.lease_poll(lease.id)["status"] == "granted"
        assert m.status == "stopped", m.status           # evicted for the job
        assert abs(r5.used - 85e9) < 1, r5.used
        r5.lease_release(lease.id)
        assert r5.used == 0 and r5.lease_poll(lease.id) is None
        held = r5.lease_request("image", 46.0, "admin", held=True)
        assert held.status == "granted" and r5.used == 46e9
        held.last_seen -= LEASE_TTL_S + 1                # holder went away
        with r5.lock:
            r5._reap_leases(time.time())
        assert r5.used == 0 and not r5.leases
        try:
            r5.lease_request("huge", 500.0, "admin")
            raise AssertionError("oversized lease accepted")
        except ValueError:
            pass
        # a waiting poll answers at the grant, not at the end of its wait
        held = r5.lease_request("image", 46.0, "admin", held=True)
        queued = r5.lease_request("video", 85.0, "admin")
        t0 = time.monotonic()
        assert r5.lease_poll(queued.id, 0.3)["status"] == "queued"
        assert 0.25 <= time.monotonic() - t0 < 2, "a queued poll did not wait"
        threading.Timer(0.5, r5.lease_release, args=(held.id,)).start()
        t0 = time.monotonic()
        assert r5.lease_poll(queued.id, 20.0)["status"] == "granted"
        assert time.monotonic() - t0 < 3, "a waiting poll missed the grant"
        r5.lease_release(queued.id)
        t0 = time.monotonic()
        assert r5.lease_poll(queued.id, 20.0) is None
        assert r5.lease_poll(queued.id, float("nan")) is None
        assert time.monotonic() - t0 < 1, "an unknown lease waited"
        assert r5.used == 0
        r5.shutdown()
        n_fast = _fast_lane_selftest()
        print(f"fast lane: {n_fast} checks")
    finally:
        system_available_bytes, pressure_level = real_avail, real_press

    img = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "x"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]}
    assert count_images(img) == 1 and count_images({"messages": []}) == 0
    assert all(BY_KEY[k].vision for k in ("qwen48", "qwen4ou8"))
    assert queue_notice_wanted({}) and queue_notice_wanted({"x-local-ai-quiet": "0"})
    assert not queue_notice_wanted({"x-local-ai-quiet": "1"})
    _n = ("[local-ai] Queued for local-ai-qwen4-35b-a3b-openuncensored (position 2 in queue). The model may "
          "still be loading while another model holds memory; this reply will continue once it is admitted.\n\n")
    _b = {"messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "/mempry on"},
        {"role": "assistant", "content": _n},                                    # only the notice: dropped
        {"role": "user", "content": "what do you know about me"},
        {"role": "assistant", "content": _n + "Here is what I know."},           # notice + reply: reply kept
        {"role": "assistant", "content": _n, "tool_calls": [{"id": "t1"}]},     # tool step: kept, empty text
        {"role": "tool", "content": "ok", "tool_call_id": "t1"},
        {"role": "assistant", "content": [{"type": "text", "text": _n}, {"type": "text", "text": "Done."}]},
        {"role": "user", "content": _n + "user text is never touched"}]}
    assert strip_queue_notices(_b)
    _m = _b["messages"]
    assert [x["role"] for x in _m] == ["system", "user", "user", "assistant", "assistant", "tool", "assistant", "user"]
    assert _m[3]["content"] == "Here is what I know." and _m[4]["content"] == "" and _m[4]["tool_calls"]
    assert _m[6]["content"] == [{"type": "text", "text": "Done."}] and _m[7]["content"].startswith("[local-ai] Queued")
    assert not strip_queue_notices({"messages": [{"role": "assistant", "content": "plain"}]})
    assert not strip_queue_notices({"prompt": "x"}) and not strip_queue_notices([])
    _b = {"messages": [{"role": "assistant", "content": _n.replace("[local-ai]", "[mtplx]") + "Old chat."}]}
    assert strip_queue_notices(_b) and _b["messages"][0]["content"] == "Old chat.", "a notice from before the rename"
    # reasoning effort fitted to a model that lists REASONING_EFFORTS (a stand-in spec)
    import dataclasses as _dc
    _es = _dc.replace(SPECS[0], key="effort-test", provider="effort-test-prov", model_id="effort-test-id",
                      efforts=("low", "medium", "high", "xhigh"))
    BY_KEY[_es.key] = _es; BY_MODEL_ID[_es.model_id] = _es; BY_PROVIDER[_es.provider] = _es
    try:
        _b = {"model": "effort-test-id", "reasoning_effort": "none"}
        assert effort_fix(_b, None) and _b["reasoning_effort"] == "low"
        _b = {"model": "effort-test-id", "reasoning_effort": "Minimal", "chat_template_kwargs": {"reasoning_effort": "max"}}
        assert effort_fix(_b, None) and _b["reasoning_effort"] == "low" and _b["chat_template_kwargs"]["reasoning_effort"] == "xhigh"
        _b = {"model": "effort-test-id", "reasoning_effort": "turbo", "reasoning": {"effort": "HIGH"}}
        assert effort_fix(_b, None) and "reasoning_effort" not in _b and _b["reasoning"]["effort"] == "high"
        _b = {"model": "x", "reasoning_effort": "medium"}                  # provider path names the model
        assert not effort_fix(_b, "effort-test-prov") and _b["reasoning_effort"] == "medium"
        _b = {"model": "effort-test-id"}
        assert not effort_fix(_b, None) and _b == {"model": "effort-test-id"}
        _b = {"model": SPECS[0].model_id, "reasoning_effort": "none"}       # a model without the list: untouched
        assert SPECS[0].efforts or (not effort_fix(_b, None) and _b["reasoning_effort"] == "none")
    finally:
        BY_KEY.pop(_es.key); BY_MODEL_ID.pop(_es.model_id); BY_PROVIDER.pop(_es.provider)
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _d:                                # the conf key is read
        _src = (MODEL_CONFIG_DIR / f"{SPECS[0].key}.conf").read_text()
        Path(_d, "efftest.conf").write_text(_src + '\nREASONING_EFFORTS="Low high"\n')
        assert load_specs(Path(_d))[0].efforts == ("low", "high")
    if local_ai_chatjobs is not None:
        local_ai_chatjobs.selftest()
    # CORS: the website's origin passes the preflight and gets its header back; others don't
    import http.client as _hc
    _H = type("CorsTestHandler", (Handler,), {"require_auth": False})
    _srv = RouterHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()

    def _req(method, path, origin):
        c = _hc.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
        c.request(method, path, headers={"Origin": origin,
                                         "Access-Control-Request-Method": "POST"})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status, {k.lower(): v for k, v in r.getheaders()}

    st, h = _req("OPTIONS", "/local-ai-qwen48/v1/chat/completions", CORS_ORIGINS[0])
    assert st == 204 and h.get("access-control-allow-origin") == CORS_ORIGINS[0], (st, h)
    assert "x-local-ai-resume" in h.get("access-control-allow-headers", ""), h
    st, h = _req("OPTIONS", "/v1/chat/completions", "https://evil.example")
    assert st == 403 and "access-control-allow-origin" not in h, (st, h)
    st, h = _req("GET", "/health", CORS_ORIGINS[0])
    assert st == 200 and h.get("access-control-allow-origin") == CORS_ORIGINS[0], (st, h)
    st, h = _req("GET", "/health", "https://evil.example")
    assert st == 200 and "access-control-allow-origin" not in h, (st, h)

    # only inference reaches an engine: never its admin API (audit R1)
    def _post(path, body):
        c = _hc.HTTPConnection("127.0.0.1", _srv.server_address[1], timeout=10)
        c.request("POST", path, body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status
    m = {"model": BY_KEY["qwen48"].model_id}
    for _p in ("/admin/api/models/x/unload", "/local-ai-qwen48/v1/models/x/unload", "/v1/models/x/load",
               "/api/hf/models", "/local-ai-qwen48/v1/systemone", "/local-ai-qwen48/admin/api/settings"):
        assert _post(_p, m) == 404, _p
    for _p in ("/admin/api/models", "/local-ai-qwen48/metrics", "/local-ai-qwen48/v1/models/x", "/api/status"):
        assert _req("GET", _p, CORS_ORIGINS[0])[0] == 404, _p
    assert _post("/v1/chat/completions", {"model": "nope"}) == 400      # an inference path gets past the gate
    _srv.shutdown()

    print(f"keys made in browsers: {_keys_selftest()} checks")
    print("selftest ok")
    return 0


def _keys_selftest() -> int:
    """Key requests and key replacement over HTTP: a temp router-keys.json, the real Handler and
    KeyStore, local_ai_keys, and (with cryptography) a real sealed connection moved to a new key."""
    global KEYS_FILE
    import http.client as _hc
    import tempfile
    import local_ai_connect
    tmp = Path(tempfile.mkdtemp(prefix="local-ai-keys-test-"))
    saved = KEYS_FILE, local_ai_connect.STORE, local_ai_connect.KEYS_FILE, local_ai_keys.MAX_PENDING
    KEYS_FILE = tmp / "router-keys.json"
    local_ai_connect.STORE, local_ai_connect.KEYS_FILE = tmp / "connections", KEYS_FILE
    OWNER, FRIEND, ADMIN = new_key(), new_key(), new_key()
    save_keys({"Owner": {"hash": hash_key(OWNER), "classes": list(local_ai_keys.GRANTABLE), "approver": True},
               "Friend": {"hash": hash_key(FRIEND), "classes": ["unrestricted", "testing"]}})
    kr = local_ai_keys.Keys(KEYS_FILE, rekey=connections_rekey)
    test_router = Router(dry_run=True, adopt=False)        # never started: status and usage only
    H = type("KeysTestHandler", (Handler,), {"require_auth": True, "key_store": KeyStore(ADMIN), "keys": kr,
                                             "router": test_router})
    srv = RouterHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    n = 0

    def http(method, path, key="", body=None, client=""):
        c = _hc.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        h = {"Content-Type": "application/json"}
        if key:
            h["Authorization"] = "Bearer " + key
        if client:
            h["X-Forwarded-For"] = client
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, (json.loads(raw) if raw else {})

    def ok(cond, what):
        nonlocal n
        assert cond, what
        n += 1

    try:
        # a retired service's path (the image service, 2026-12-19): 410 and where to go, with or
        # without a key, for every method; nothing else under a similar name is caught
        for method, path, body in (("POST", "/image/v1/jobs", {"prompt": "x"}), ("GET", "/image/health", None),
                                   ("GET", "/image", None), ("DELETE", "/image/v1/jobs/abc", None),
                                   ("POST", "/image/v1/review", {"image_base64": "AA=="})):
            st, out = http(method, path, body=body)
            ok(st == 410 and out.get("error", {}).get("type") == "service_retired"
               and "ComfyUI" in out["error"]["message"], f"{method} {path} says the image service is retired")
        ok(http("POST", "/image/v1/jobs", key=OWNER, body={"prompt": "x"})[0] == 410, "with a key too")
        ok(http("GET", "/images/health")[0] != 410 and http("GET", "/v1/image")[0] != 410,
           "only /image and below are caught")
        # asking for a key: only the hash leaves the browser
        GINA = new_key()
        gh = hash_key(GINA)
        ok(http("POST", "/v1/key-requests", body={"name": "Gina", "hash": "abc"})[0] == 400, "a bad hash is refused")
        ok(http("POST", "/v1/key-requests", body={"name": "<b>x</b>", "hash": gh})[0] == 400, "a bad name is refused")
        ok(http("POST", "/v1/key-requests", body={"name": "friend", "hash": gh})[0] == 409, "a name in use is refused")
        ok(http("POST", "/v1/key-requests", body={"name": "F.riend ", "hash": gh})[0] == 409,
           "and a lookalike of it (case, spaces and punctuation do not count)")
        ok(http("POST", "/v1/key-requests", body={"name": "Test-User", "hash": gh})[0] == 409,
           "an old name the usage page counts as someone else's is never handed out")
        ok(http("POST", "/v1/key-requests", body={"name": "Gina\u202e", "hash": gh})[0] == 400
           and http("POST", "/v1/key-requests", body={"name": "!!!", "hash": gh})[0] == 400,
           "names with invisible characters, or no letter or digit, are refused")
        ok(http("POST", "/v1/key-requests", body={"name": "x", "hash": hash_key(OWNER)})[0] == 409,
           "a hash in use is refused")
        st, r = http("POST", "/v1/key-requests", body={"name": "  Gina   B ", "note": "a friend's sister\x07", "hash": gh},
                     client="203.0.113.5")
        ok(st == 202 and r["id"].startswith("kr_") and r["check"] == local_ai_keys.check_code(gh)
           and r["name"] == "Gina B" and r["status"] == "pending", "a request is accepted: %s" % r)
        rid = r["id"]
        st, r2 = http("POST", "/v1/key-requests", body={"name": "Gina B", "note": "again", "hash": gh},
                      client="203.0.113.5")
        ok(st == 202 and r2["id"] == rid, "the same request sent again (its answer lost) gets the same answer")
        ok(len(r["check"]) == 14 and r["check"].count("-") == 2, "a 12-character check code: %s" % r["check"])
        ok(http("POST", "/v1/key-requests", body={"name": "Gina B", "hash": hash_key(new_key())})[0] == 409,
           "the same name cannot be asked for twice")
        ok(http("GET", "/v1/key-requests/" + rid, FRIEND)[0] == 404, "another key cannot follow the request")
        st, r = http("GET", "/v1/key-requests/" + rid, GINA)
        ok(st == 200 and r["status"] == "pending" and r["check"] == local_ai_keys.check_code(gh), "its own key can")
        ok(http("GET", "/v1/key", GINA)[0] == 401, "the new key does not work before it is approved")
        # approvers only
        ok(http("GET", "/v1/key-requests")[0] == 401, "the list needs a key")
        ok(http("GET", "/v1/key-requests", FRIEND)[0] == 403, "and an approver's")
        st, r = http("GET", "/v1/key-requests", OWNER)
        row = next((x for x in r.get("requests", []) if x["id"] == rid), {})
        ok(st == 200 and row.get("check") == local_ai_keys.check_code(gh) and row.get("note") == "a friend's sister"
           and "hash" not in row and r["default"] == list(local_ai_keys.GRANTABLE),
           "an approver sees the request with its check code, never the hash")
        st, me = http("GET", "/v1/key", OWNER)
        ok(st == 200 and me["name"] == "Owner" and me["approver"], "the page learns it is an approver")
        st, ml = http("GET", "/v1/models", FRIEND)
        ids = [x["id"] for x in ml.get("data", [])]
        ok(st == 200 and ids and http("GET", "/local-ai-qwen48/v1/models", FRIEND)[0] == 200
           and http("GET", "/local-ai-qwen48/metrics", FRIEND)[0] == 404, "the model list still answers; engine pages do not")
        # usage behind a key, and each key sees only its own (audit R2); one line per request (R9)
        t0 = time.time()
        for seq, who, start in ((1, "Friend", t0 - 30), (1, "Owner", t0 - 20), (2, "Owner", t0 - 10)):
            test_router.usage.record(UsageEntry(seq=seq, key=who, provider="p", model_id="m", status="done",
                                                client="c", request_start=start, total_tokens=5))
        ok(http("GET", "/router/usage")[0] == 401, "usage needs a key")
        ok(http("POST", "/router/restart", FRIEND, {})[0] == 403 and http("POST", "/router/restart", "", {})[0] == 401,
           "only the admin key can queue a restart")
        st, u = http("GET", "/router/usage", FRIEND)
        ok(st == 200 and [r["key"] for r in u["records"]] == ["Friend"] and "by_key" not in u["summary"],
           "a key sees only its own usage: %s" % u)
        st, u = http("GET", "/router/usage", ADMIN)
        bk = u.get("summary", {}).get("by_key", {})
        ok(st == 200 and bk.get("Friend") == 1 and bk.get("Owner") == 2,
           "the admin sees all, a restarted seq not merged: %s" % u.get("summary"))
        ok(http("GET", "/router/usage?days=abc", ADMIN)[0] == 400, "a bad number is a 400, not a dropped connection")
        # a body that is not an object (audit R6); session ids only for the admin (R7)
        ok(http("POST", "/v1/chat/completions", FRIEND, [])[0] == 400, "a JSON array body is refused with 400")
        with test_router.lock:
            test_router.session_busy["Owner|ses_secret"] = 1
        st, sv = http("GET", "/router/status", FRIEND)
        ok(st == 200 and sv["sessions"] == {"count": 1}, "other keys see only how many sessions, no ids")
        ok("Owner|ses_secret" in http("GET", "/router/status", ADMIN)[1]["sessions"], "the admin sees them")
        ok(H.key_store.allowed_models("Nobody") == set(), "a key with no entry may use nothing (audit R4)")
        ok(http("GET", "/v1/key", FRIEND)[1]["approver"] is False, "others are not")
        ok(http("POST", "/v1/key-requests/%s/approve" % rid, FRIEND, {})[0] == 403, "a non-approver cannot approve")
        ok(http("POST", "/v1/key-requests/%s/approve" % rid, OWNER, {"classes": []})[0] == 400,
           "approving with no access is refused")
        ok(http("POST", "/v1/key-requests/%s/approve" % rid, OWNER, {"classes": "unrestricted"})[0] == 400,
           "access given as a word, not a list, is refused (it used to grant more)")
        good = KEYS_FILE.read_text()
        KEYS_FILE.write_text(good[:-20])        # half-edited by hand
        st, r = http("POST", "/v1/key-requests/%s/approve" % rid, OWNER, {})
        ok(st in (401, 500) and KEYS_FILE.read_text() == good[:-20],
           "with router-keys.json unreadable, approving saves nothing over it: %s" % st)
        try:
            kr.decide(rid, True, "admin")
            ok(False, "the CLI path too")
        except local_ai_keys.KeysError as e:
            ok(e.status == 500 and KEYS_FILE.read_text() == good[:-20], "the CLI path too")
        KEYS_FILE.write_text(good)
        st, r = http("POST", "/v1/key-requests/%s/approve" % rid, OWNER, {"name": "Gina", "classes": ["unrestricted"]})
        ok(st == 200 and r["status"] == "approved" and r["final"] == "Gina", "approved, renamed: %s" % r)
        e = load_keys().get("Gina") or {}
        ok(e.get("hash") == gh and e.get("classes") == ["unrestricted"] and e.get("approved_by") == "Owner"
           and not e.get("approver"), "the key is stored as its hash, with the access chosen")
        everything = KEYS_FILE.read_text() + kr.requests_file.read_text()
        ok(GINA not in everything and OWNER not in everything, "no key is written anywhere")
        ok(oct(kr.requests_file.stat().st_mode & 0o777) == "0o600", "the requests file is private")
        st, me = http("GET", "/v1/key", GINA)
        ok(st == 200 and me["name"] == "Gina" and me["classes"] == ["unrestricted"], "the new key works now")
        ok(http("GET", "/v1/key-requests/" + rid, GINA)[1]["status"] == "approved", "and the page sees it approved")
        ok(http("POST", "/v1/key-requests/%s/approve" % rid, OWNER, {})[0] == 409, "it cannot be approved twice")
        # declined, withdrawn
        D = new_key()
        rid2 = http("POST", "/v1/key-requests", body={"name": "Dana", "hash": hash_key(D)}, client="203.0.113.6")[1]["id"]
        st, r = http("POST", "/v1/key-requests/%s/decline" % rid2, OWNER, {})
        ok(st == 200 and r["status"] == "declined" and "Dana" not in load_keys()
           and http("GET", "/v1/key-requests/" + rid2, D)[1]["status"] == "declined", "declined: no key")
        W = new_key()
        rid3 = http("POST", "/v1/key-requests", body={"name": "Wes", "hash": hash_key(W)}, client="203.0.113.7")[1]["id"]
        ok(http("DELETE", "/v1/key-requests/" + rid3, FRIEND)[0] == 404, "only its own key withdraws a request")
        ok(http("DELETE", "/v1/key-requests/" + rid3, W)[0] == 200
           and not any(x["id"] == rid3 for x in kr.listing()), "withdrawn")
        # limits
        got = []
        burst = [threading.Thread(target=lambda i=i: got.append(http(
            "POST", "/v1/key-requests", body={"name": "Spam %d" % i, "hash": hash_key(new_key())},
            client="198.51.100.9")[0])) for i in range(8)]
        [t.start() for t in burst]
        [t.join() for t in burst]
        ok(sorted(got) == [202] * 3 + [429] * 5, "3 requests a day from one place, even all at once: %s" % got)
        real_code = local_ai_keys.check_code
        local_ai_keys.check_code = lambda h: "AAAA-BBBB-CCCC"
        try:
            rows = [x for x in kr.listing() if x["status"] == "pending"]
            ok(len(rows) > 1 and all(x["same_code"] for x in rows), "requests showing the same code are flagged")
        finally:
            local_ai_keys.check_code = real_code
        ok(not any(x["same_code"] for x in kr.listing()), "and others are not")
        real_listing = kr.listing
        kr.listing = lambda: 1 / 0
        try:
            st, r = http("GET", "/v1/key-requests", OWNER)
            ok(st == 500 and r["error"]["type"] == "server_error", "an unexpected error is still answered")
        finally:
            kr.listing = real_listing
        local_ai_keys.MAX_PENDING = 3
        ok(http("POST", "/v1/key-requests", body={"name": "Late", "hash": hash_key(new_key())},
                client="198.51.100.10")[0] == 429, "and a cap on waiting requests")
        local_ai_keys.MAX_PENDING = saved[3]
        with kr.locked():
            reqs = kr.load_requests()
            reqs[-1]["created"] -= 8 * 86400
            kr.save_requests(reqs)
            ok(len(kr.load_requests()) == len(reqs) - 1, "an undecided request is dropped after 7 days")
        # replacing a key, with its connection moved to the new key
        vault_ok = bool(getattr(local_ai_connect.vault, "AVAILABLE", False))
        svc = local_ai_connect.ConnectService("http://localhost/tasks")
        if vault_ok:
            svc._save(local_ai_connect.vault.pub_for(FRIEND), local_ai_connect.owner_of(FRIEND),
                      {"id": "home-browser", "name": "Home browser", "url": "https://hb.example/browser/mcp"})
            (tmp / "connections" / (local_ai_connect.owner_of(FRIEND) + ".broken.sealed")).write_bytes(b"damaged")
        NEW = new_key()
        ok(http("POST", "/v1/keys/replace", FRIEND, {"key": "mtr_short"})[0] == 400, "a malformed new key is refused")
        ok(http("POST", "/v1/keys/replace", FRIEND, {"key": OWNER})[0] == 409, "a key already in use is refused")
        ok(http("POST", "/v1/keys/replace", ADMIN, {"key": NEW})[0] == 403, "the admin key is not replaced here")
        st, r = http("POST", "/v1/keys/replace", FRIEND, {"key": NEW})
        ok(st == 200 and r["name"] == "Friend" and r["connections"] == (1 if vault_ok else 0)
           and r["not_moved"] == (["broken"] if vault_ok else []),
           "replaced, a damaged connection left behind instead of stopping it: %s" % r)
        st, r = http("GET", "/v1/key", FRIEND)
        ok(st == 401 and r["error"]["type"] == "key_replaced", "the old key is told it was replaced")
        st, me = http("GET", "/v1/key?prev=" + hash_key(FRIEND), NEW)
        ok(st == 200 and me["name"] == "Friend" and me["prev_replaced"] and me["classes"] == ["unrestricted", "testing"],
           "the new key keeps the name and access, and confirms the old one")
        ok(http("GET", "/v1/key?prev=" + hash_key(OWNER), NEW)[1]["prev_replaced"] is False,
           "but not someone else's")
        ok(NEW not in KEYS_FILE.read_text() and FRIEND not in KEYS_FILE.read_text(), "no key written")
        if vault_ok:
            ok(svc._load(NEW, "home-browser")["name"] == "Home browser"
               and not (tmp / "connections" / (local_ai_connect.owner_of(FRIEND) + ".home-browser.sealed")).exists(),
               "its connection opens with the new key, and the old file is gone")
            # a token refresh in another process holds the connection: the replace waits for it
            NEW2 = new_key()
            done = []
            with local_ai_connect.file_lock(local_ai_connect.owner_of(NEW), "home-browser"):
                t = threading.Thread(target=lambda: done.append(http("POST", "/v1/keys/replace", NEW, {"key": NEW2})))
                t.start()
                time.sleep(0.5)
                ok(not done, "a replace waits while the connection is being written elsewhere")
            t.join(10)
            ok(done and done[0][0] == 200 and svc._load(NEW2, "home-browser")["name"] == "Home browser",
               "and finishes after it")
            NEW = NEW2
        ok(http("POST", "/v1/key-requests", body={"name": "Reuse", "hash": hash_key(FRIEND)},
                client="203.0.113.8")[0] == 409, "a replaced key cannot be asked for again")
        # the host's own commands
        kr.set_approver("Friend", True)
        ok(kr.is_approver("Friend") and kr.is_approver("admin"), "key approver NAME on")
        kr.set_approver("Friend", False)
        ok(not kr.is_approver("Friend"), "and off")
        try:
            kr.set_approver("Nobody", True)
            ok(False, "an unknown name")
        except local_ai_keys.KeysError as e:
            ok(e.status == 404, "an unknown name is refused")
    finally:
        srv.shutdown()
        KEYS_FILE, local_ai_connect.STORE, local_ai_connect.KEYS_FILE, local_ai_keys.MAX_PENDING = saved
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    return n


def cmd_usage(args: argparse.Namespace) -> int:
    days = args.days
    key_filter = args.key
    limit = args.limit

    logger = UsageLogger()
    summary = logger.summary(days=days)
    records = logger.recent(limit=limit, key_filter=key_filter, days=days)

    print(f"Usage summary (last {days} day{'s' if days != 1 else ''}):")
    print(f"  total requests : {summary['total_requests']}")
    print(f"  total tokens   : {summary['total_tokens']:,}")
    print(f"  avg duration   : {summary['avg_duration_s']:.1f}s")
    print(f"  avg throughput : {summary['avg_throughput_tps']:.1f} tok/s")
    if summary.get("by_key"):
        print(f"\n  by user:")
        for name, count in sorted(summary["by_key"].items()):
            print(f"    {name:20s} {count:5d} requests")
    if summary.get("by_model"):
        print(f"\n  by model:")
        for model, count in sorted(summary["by_model"].items()):
            print(f"    {model:50s} {count:5d} requests")

    if records:
        print(f"\nRecent {min(len(records), limit)} request{'s' if len(records) != 1 else ''}:")
        print(f"{'#':>4s} {'user':20s} {'model':40s} {'status':8s} "
              f"{'toks':>7s} {'dur':>7s} {'tok/s':>7s}")
        print("  " + "-" * 95)
        for r in records:
            seq = r.get("seq", "?")
            user = r.get("key", "?")
            model = r.get("model_id", "?")[:40]
            status = r.get("status", "?")
            total_toks = r.get("total_tokens", 0)
            dur = r.get("duration_s", 0)
            tp = r.get("throughput", 0)
            # Compute duration and throughput if not set (use available fields)
            req_start = r.get("request_start", 0)
            resp_end = r.get("response_end", 0)
            if dur <= 0 and resp_end and req_start:
                dur = resp_end - req_start
            if tp <= 0 and dur > 0 and total_toks > 0:
                tp = total_toks / dur
            print(f"{seq:>4d} {user:20s} {model:40s} {status:8s} "
                  f"{total_toks:>7,} {dur:>7.1f} {tp:>7.1f}")

    return 0


def cmd_key(args: argparse.Namespace) -> int:
    if args.action in ("requests", "approve", "decline", "approver"):
        try:
            return _cmd_requests(args)              # these take the lock themselves
        except local_ai_keys.KeysError as e:
            print(e.message, file=sys.stderr)
            return 1
    with local_ai_keys.Keys(KEYS_FILE).locked():      # the router edits the same file
        try:
            local_ai_keys.Keys(KEYS_FILE).load_keys(strict=True)
        except local_ai_keys.KeysError as e:           # never save over a file that cannot be read
            print(e.message, file=sys.stderr)
            return 1
        return _cmd_key(args)


def _cmd_requests(args: argparse.Namespace) -> int:
    """key requests / approve ID / decline ID / approver NAME on|off (keys made in browsers)."""
    kr = local_ai_keys.Keys(KEYS_FILE)
    if args.action == "requests":
        rows = kr.listing()
        if not rows:
            print("no key requests (a request is kept 7 days)")
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created"]))
            extra = r["status"] + (" as %s by %s" % (r["final"], r["by"]) if r.get("final") else
                                   " by %s" % r["by"] if r.get("by") else "")
            print(f"{r['id']:16s} {when}  {r['name']:20s} check {r['check']}  {extra}")
            if r.get("note"):
                print(f"{'':18s}{r['note']}")
        return 0
    if args.action == "approver":
        if not args.name or args.value not in ("on", "off"):
            print("key approver NAME on|off", file=sys.stderr)
            return 2
        kr.set_approver(args.name, args.value == "on")
        print(f"{args.name}: {'can' if args.value == 'on' else 'cannot'} approve key requests")
        return 0
    if not args.name:
        print(f"key {args.action} needs the request id (see: key requests)", file=sys.stderr)
        return 2
    grant = [c.strip() for c in args.classes.split(",") if c.strip()] if args.classes else None
    r = kr.decide(args.name, args.action == "approve", "admin", args.new_name or None, grant)
    print(f"request {r['id']} {r['status']}" + (f": key {r['final']} ({', '.join(r['classes'])})"
                                                 if r.get("final") else ""))
    return 0


def _cmd_key(args: argparse.Namespace) -> int:
    action = args.action
    admin = ensure_admin_key()

    if action == "show":
        print(ADMIN_KEY_FILE)
        print(admin)
        return 0

    keys = load_keys()

    if action == "list":
        print(f"admin key: {ADMIN_KEY_FILE} (mode {oct(ADMIN_KEY_FILE.stat().st_mode & 0o777)})")
        if not keys:
            print("no remote keys")
            return 0
        print(f"\n{'name':20s} {'created':12s} {'classes':28s} label")
        for name in sorted(keys):
            meta = keys[name]
            grant = meta.get("classes")
            ctxt = ",".join(grant) if grant else "default"
            label = meta.get("label", "")
            if meta.get("disabled"):
                label = ("[disabled] " + label).strip()
            print(f"{name:20s} {str(meta.get('created', '-')):12s} {ctxt:28s} {label}")
        return 0

    if not args.name:
        print(f"key {action} needs a name", file=sys.stderr)
        return 2

    if action == "rm":
        if args.name not in keys:
            print(f"no such key: {args.name}", file=sys.stderr)
            return 1
        keys.pop(args.name)
        save_keys(keys)
        # never handed to someone else later: chat jobs and usage are kept by name (audit J5)
        local_ai_keys.Keys(KEYS_FILE).retire(args.name)
        print(f"revoked {args.name} (the name stays reserved)")
        return 0

    if action in ("disable", "enable"):
        # keep the entry (and its key value); only the flag moves
        if args.name not in keys:
            print(f"no such key: {args.name}", file=sys.stderr)
            return 1
        if action == "disable":
            keys[args.name]["disabled"] = True
        else:
            keys[args.name]["disabled"] = False
        save_keys(keys)
        print(f"{'disabled' if action == 'disable' else 'enabled'} {args.name}")
        return 0

    # parse the class grant (used by both `add` and `classes`)
    grant: list[str] = []
    if args.classes:
        for token in args.classes.split(","):
            token = token.strip()
            if not token:
                continue
            if token not in MODEL_CLASSES:
                print(f"unknown model class {token!r}; classes: "
                      + ", ".join(MODEL_CLASSES), file=sys.stderr)
                return 2
            if token in ADMIN_ONLY_CLASSES:
                print(f"class {token!r} is admin-only and cannot be granted "
                      "to a key", file=sys.stderr)
                return 2
            if token not in grant:
                grant.append(token)
        if not grant:
            print("--classes must name at least one class", file=sys.stderr)
            return 2
        grant = sorted(grant, key=MODEL_CLASSES.index)

    if action == "classes":
        if args.name not in keys:
            print(f"no such key: {args.name}", file=sys.stderr)
            return 1
        if not grant:
            keys[args.name].pop("classes", None)
            save_keys(keys)
            print(f"{args.name}: back to the default grant "
                  f"({', '.join(DEFAULT_KEY_CLASSES)})")
            return 0
        keys[args.name]["classes"] = grant
        save_keys(keys)
        print(f"{args.name}: granted {', '.join(grant)}")
        return 0

    # add
    if args.name.lower() in local_ai_keys.RESERVED or not local_ai_keys.name_ok(args.name):
        # "admin" here would be treated as the admin key everywhere (audit R8)
        print(f"{args.name!r} cannot be a key name (reserved, or not 1-40 plain characters)",
              file=sys.stderr)
        return 1
    if args.name in keys and not args.force:
        print(f"key {args.name} already exists; rm it first or pass --force", file=sys.stderr)
        return 1
    # the same checks a key request gets (review Q15): no lookalike of another key, no removed
    # key's name, no name the usage page counts as someone else, none a request is waiting for
    kr = local_ai_keys.Keys(KEYS_FILE)
    why = kr._taken({n: m for n, m in keys.items() if n != args.name}, kr.load_requests(), args.name)
    if why:
        print(f"{args.name!r}: {why}", file=sys.stderr)
        return 1

    key = new_key()
    entry = {
        "hash": hash_key(key),
        "created": time.strftime("%Y-%m-%d"),
        "label": args.label,
    }
    if grant:
        entry["classes"] = grant
    keys[args.name] = entry
    save_keys(keys)
    print(f"key for {args.name} (shown once):\n\n  {key}\n")
    effective = grant or list(DEFAULT_KEY_CLASSES)
    allowed = ModelClassStore().allowed_keys(set(effective))
    print("Allowed models: " + ", ".join(
        f"{s.key} ({s.model_id})" for s in SPECS if s.key in allowed
    ) + "\n")
    print("Remote OpenCode provider settings:\n")
    print(f'  "apiKey": "{key}"')
    first = next((s for s in SPECS if s.key in allowed), SPECS[0])
    print(f'  "baseURL": "https://YOUR-HOST/{first.provider}/v1"')
    print("\nThe key is stored only as a sha256 hash; revoke with:")
    print(f"  {Path(sys.argv[0]).name} key rm {args.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Local AI FIFO queue and model swapper")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the router")
    s.add_argument("--host", default=os.environ.get("LOCAL_AI_ROUTER_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("LOCAL_AI_ROUTER_PORT", DEFAULT_PORT)))
    s.add_argument("--budget-gb", type=float, default=float(os.environ.get("LOCAL_AI_ROUTER_BUDGET_GB", DEFAULT_BUDGET_GB)))
    s.add_argument("--margin-gb", type=float, default=float(os.environ.get("LOCAL_AI_ROUTER_MARGIN_GB", DEFAULT_MARGIN_GB)))
    s.add_argument("--idle-timeout", type=float, default=float(os.environ.get("LOCAL_AI_ROUTER_IDLE_S", DEFAULT_IDLE_S)))
    s.add_argument("--chat-job-retention-hours", type=float,
                   default=float(os.environ.get("LOCAL_AI_CHAT_JOB_RETENTION_H", "48")),
                   help="delete finished background chat jobs this long after they finish")
    s.add_argument("--chat-job-grace", type=float,
                   default=float(os.environ.get("LOCAL_AI_CHAT_JOB_GRACE_S", "60")),
                   help="a real chat waits this long behind background chat jobs before they yield")
    s.add_argument("--chat-job-reconnect", type=float,
                   default=float(os.environ.get("LOCAL_AI_CHAT_JOB_RECONNECT_S", "120")),
                   help="a resumable chat whose reader has been gone this long is cancelled unless marked background")
    s.add_argument("--chat-job-promote", type=float,
                   default=float(os.environ.get("LOCAL_AI_CHAT_JOB_PROMOTE_S", "900")),
                   help="background work waiting this long joins the regular queue: a "
                        "background chat job, or a media lease (image, video, 3D, ComfyUI) "
                        "held back while chats run")
    s.add_argument("--max-wait", type=float, default=float(os.environ.get("LOCAL_AI_ROUTER_MAX_WAIT_S", DEFAULT_MAX_WAIT_S)))
    s.add_argument("--max-queue", type=int, default=int(os.environ.get("LOCAL_AI_ROUTER_MAX_QUEUE", DEFAULT_MAX_QUEUE)))
    s.add_argument("--no-adopt", action="store_true", help="do not take over running daemons")
    s.add_argument("--dry-run", action="store_true", help="log decisions, never start or stop models")
    s.add_argument("--stop-models-on-exit", action="store_true")
    s.add_argument("--no-auth", action="store_true", help="disable API keys (loopback only)")
    s.add_argument("--allow-insecure", action="store_true",
                   help="allow --no-auth on a non-loopback address")
    s.add_argument("--max-body-mb", type=float,
                   default=float(os.environ.get("LOCAL_AI_ROUTER_MAX_BODY_MB", 16)),
                   help="reject request bodies larger than this")
    s.add_argument("--debug", action="store_true")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("queue-restart", help="restart ahead of everything waiting, once the requests "
                                              "being answered are done")
    s.add_argument("--port", type=int, default=int(os.environ.get("LOCAL_AI_ROUTER_PORT", DEFAULT_PORT)))
    s.add_argument("--limit", type=float, default=RESTART_LIMIT_S,
                   help="seconds to wait for running requests before restarting anyway")
    s.set_defaults(func=cmd_queue_restart)

    s = sub.add_parser("status", help="print router status")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("models", help="print the model catalogue")
    s.set_defaults(func=cmd_models)

    s = sub.add_parser("model", help="show or change model access classes")
    s.add_argument("action", choices=("list", "set"), nargs="?", default="list")
    s.add_argument("key", nargs="?", help="model key or id (for set)")
    s.add_argument("klass", nargs="?", help="unrestricted|testing|restricted (for set)")
    s.set_defaults(func=cmd_model)

    s = sub.add_parser("check", help="verify each pack is fully downloaded")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("opencode", help="print the router baseURL for each provider")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(func=cmd_opencode)

    s = sub.add_parser("estimate", help="estimate one request's memory")
    s.add_argument("--model", required=True)
    s.add_argument("--prompt-tokens", type=int)
    s.add_argument("--prompt-chars", type=int, default=0)
    s.add_argument("--max-tokens", type=int, default=16384)
    s.set_defaults(func=cmd_estimate)

    s = sub.add_parser("selftest", help="run estimation and FIFO checks")
    s.set_defaults(func=cmd_selftest)

    s = sub.add_parser("usage", help="show usage statistics")
    s.add_argument("--days", type=int, default=7, help="lookback days (default: 7)")
    s.add_argument("--key", default=None, help="filter by user key name")
    s.add_argument("--limit", type=int, default=50, help="max records to show (default: 50)")
    s.set_defaults(func=cmd_usage)

    s = sub.add_parser("key", help="manage remote API keys")
    s.add_argument("action", choices=("add", "rm", "list", "show", "classes",
                                      "disable", "enable", "approver", "requests",
                                      "approve", "decline"), nargs="?", default="list")
    s.add_argument("name", nargs="?", help="key name (for approve / decline: the request id)")
    s.add_argument("value", nargs="?", help="for approver: on or off")
    s.add_argument("--name", dest="new_name", default="", help="approve: the key's name, if not the asked one")
    s.add_argument("--label", default="")
    s.add_argument("--classes", default="",
                   help="comma-separated model classes this key may use "
                        "(e.g. unrestricted,testing); default: all except "
                        "restricted")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_key)

    args = p.parse_args(argv)
    if args.cmd == "estimate" and args.prompt_tokens is None and not args.prompt_chars:
        p.error("estimate needs --prompt-tokens or --prompt-chars")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
