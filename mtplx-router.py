#!/usr/bin/env python3
"""
mtplx-router.py — FIFO admission, queueing, and model swapping for MTPLX.

Why this exists
---------------
The launchers in ~/repos/mtplx-host each start one MTPLX daemon on a fixed port.
OpenCode talks to those ports directly, so nothing stops two sessions from
loading 160 GB of models onto a 128 GB machine. This router sits in front of
the daemons and makes one decision per request:

    can this request fit right now?
        yes -> forward it to the model's daemon (starting it if needed)
        no  -> leave it at the front of a strict FIFO queue, evict idle
               models, and admit it once enough memory is free

Strict FIFO is deliberate: a 78 GiB Flash-Next request cannot be starved by a
steady stream of 9B requests, because later requests are not admitted while an
earlier one is waiting.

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
    mtplx-router.py serve [--host 127.0.0.1] [--port 8100] [--dry-run]
    mtplx-router.py status
    mtplx-router.py models
    mtplx-router.py estimate --model 27b --prompt-tokens 60000 --max-tokens 16000
    mtplx-router.py selftest

OpenCode should point each provider at http://127.0.0.1:8100/<provider>/v1,
for example http://127.0.0.1:8100/mtplx-27b/v1. The router strips the provider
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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
SCRIPTS = HOME / "repos" / "mtplx-host"
RUN_DIR = HOME / ".mtplx" / "run"
LOG_DIR = HOME / ".mtplx" / "logs"
PID_FILE = RUN_DIR / "mtplx-router.pid"
KEYS_FILE = HOME / ".mtplx" / "router-keys.json"
ADMIN_KEY_FILE = HOME / ".mtplx" / "router.key"
KEY_PREFIX = "mtr_"
# Forwarded upstream without these; client credentials stop at the router.
STRIP_HEADERS = (
    "host", "content-length", "connection", "transfer-encoding",
    "authorization", "x-api-key",
)

# ---------------------------------------------------------------------------
# Model catalogue
# ---------------------------------------------------------------------------
# base_gb   resident weights + runtime overhead, no conversation KV
# kv_kib    q8 KV cache per token, from config.json full-attention layers
#           (27B: 16 layers x 2 x 4 kv heads x 256 head_dim x 1 byte = 32 KiB)
# parallel  the launcher's default concurrent decode width


@dataclass(frozen=True)
class Spec:
    key: str
    provider: str
    port: int
    script: str
    pack: str
    model_id: str
    base_gb: float
    kv_kib: float
    parallel: int
    context: int
    output: int
    note: str = ""
    extra_files: tuple[str, ...] = ()

    @property
    def base_bytes(self) -> int:
        return int(self.base_gb * 1_000_000_000)

    @property
    def path(self) -> Path:
        return HOME / ".mtplx" / "models" / f"Youssofal--{self.pack}"


SPECS: tuple[Spec, ...] = (
    Spec(
        "9b", "mtplx", 8000, "mtplx-9b.sh",
        "Qwen3.5-9B-MTPLX-Optimized-Speed",
        "mtplx-qwen35-9b-optimized-speed",
        9.5, 16.0, 8, 65536, 16384,
        "fast subagent fan-out",
    ),
    Spec(
        "27b", "mtplx-27b", 8001, "mtplx-27b.sh",
        "Qwen3.8-27B-MTPLX-Optimized-Speed",
        "mtplx-qwen38-27b-optimized-speed",
        22.0, 32.0, 4, 65536, 16384,
        "main coding model",
    ),
    Spec(
        "35b", "mtplx-35b", 8002, "mtplx-35b.sh",
        "Qwen3.6-35B-A3B-MTPLX-Optimized-Balance",
        "mtplx-qwen36-35b-a3b-optimized-balance",
        30.5, 10.0, 8, 65536, 16384,
        "MoE balance",
    ),
    Spec(
        "inkling", "mtplx-inkling", 8003, "mtplx-inkling.sh",
        "Inkling-2-Mini-MTPLX-Optimized-Quality",
        "mtplx-inkling-2-mini-optimized-quality",
        21.5, 48.0, 8, 65536, 16384,
        "quality",
    ),
    Spec(
        "flashnext", "mtplx-flashnext", 8004, "mtplx-flashnext.sh",
        "Qwen3.8-Flash-Next-MTPLX-Bare-Speed",
        "mtplx-flash-next-bare-speed",
        80.0, 12.0, 4, 65536, 16384,
        "125B-A6B; runs alone",
        ("ngram-table.safetensors",),
    ),
)

BY_KEY = {s.key: s for s in SPECS}
BY_PROVIDER = {s.provider: s for s in SPECS}
BY_MODEL_ID = {s.model_id: s for s in SPECS}
# The 9B provider is plain "mtplx"; accept a bare provider/model body too.
BY_MODEL_ID.update({f"{s.provider}/{s.model_id}": s for s in SPECS})

DEFAULT_PORT = 8100
DEFAULT_BUDGET_GB = 90.0     # MTPLX's own ceiling is 90 GiB on a 128 GB Mac
DEFAULT_MARGIN_GB = 6.0      # headroom for macOS + OpenCode
DEFAULT_IDLE_S = 900.0       # stop an idle daemon after 15 minutes
DEFAULT_MAX_WAIT_S = 3600.0  # give up on a queued request after an hour
DEFAULT_MAX_QUEUE = 64       # refuse new work rather than buffer without bound
DEFAULT_TIMEOUT_S = 3600.0   # backend socket timeout
PAGE_SIZE = 16384

log = logging.getLogger("mtplx-router")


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


def estimate_tokens(body: dict, spec: Spec) -> tuple[int, int, int]:
    """Estimate (total tokens, prompt tokens, reserved output tokens)."""
    chars = images = 0

    for msg in body.get("messages") or []:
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


REQUIRED_MODEL_FILES = (
    "config.json",
    "tokenizer.json",
    "model.safetensors.index.json",
    "mtplx_runtime.json",
    "mtp.safetensors",
)


def preflight(spec: Spec) -> str | None:
    """Return why a pack cannot be served yet, or None if it looks complete.

    This runs *before* eviction, so an unfinished download cannot make the
    router stop four healthy models and then fail to load the new one.
    """
    path = spec.path
    if not path.is_dir():
        return f"model directory missing: {path}"
    missing = [
        f for f in REQUIRED_MODEL_FILES + spec.extra_files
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


class UsageLogger:
    """Thread-safe, append-only JSONL usage logger."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        USAGE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Touch the file so it exists
        USAGE_LOG_FILE.touch()

    def record(self, entry: UsageEntry) -> None:
        with self._lock:
            line = json.dumps(
                {k: v for k, v in entry.__dict__.items() if v is not None},
                default=str,
            )
            with open(USAGE_LOG_FILE, "a") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())

    def recent(self, limit: int = 50, key_filter: str | None = None,
               days: int | None = None) -> list[dict]:
        with self._lock:
            try:
                lines = USAGE_LOG_FILE.read_text().splitlines()
            except OSError:
                return []

        cutoff: float | None = None
        if days is not None:
            cutoff = time.time() - days * 86400

        # We only have the last record per seq; find the latest per seq.
        latest: dict[int, dict] = {}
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
            latest[seq] = rec

        # Sort by seq descending, take top N
        entries = sorted(latest.values(), key=lambda r: r.get("seq", 0), reverse=True)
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
        avg_throughput = (
            sum(r.get("throughput", 0) for r in records if r.get("throughput", 0) > 0)
            / done_count if done_count else 0
        )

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
        self.seq = 0
        self.used = 0
        self.running = True
        self._thread: threading.Thread | None = None
        self.usage = UsageLogger()
        if adopt and not dry_run:
            self._adopt()

    # -- bookkeeping ------------------------------------------------------

    def _adopt(self) -> None:
        """Take ownership of daemons that are already running."""
        for st in self.models.values():
            if port_is_up(st.spec.port):
                measured = process_footprint(st.spec.port)
                base = measured if measured >= st.spec.base_bytes * 0.5 else st.spec.base_bytes
                st.status = "ready"
                st.base_bytes = base
                st.last_used = time.time()
                self.used += st.base_bytes
                log.info(
                    "adopted %s on %d (base %.1f GB)",
                    st.spec.key, st.spec.port, st.base_bytes / 1e9,
                )

    def _fits(self, need: int) -> bool:
        if self.used + need > self.budget:
            return False
        if pressure_level() >= 2:
            return False
        return system_available_bytes() >= need + self.margin

    def _victim(self, exclude: str) -> ModelState | None:
        candidates = [
            st for key, st in self.models.items()
            if key != exclude
            and st.status == "ready"
            and st.active == 0
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda st: st.last_used or 0.0)

    # -- launcher control -------------------------------------------------

    def _run_launcher(self, spec: Spec, action: str) -> tuple[bool, str]:
        script = SCRIPTS / spec.script
        if not script.exists():
            return False, f"missing launcher {script}"
        try:
            p = subprocess.run(
                [str(script), action],
                capture_output=True, text=True, timeout=300, check=False,
            )
            output = (p.stdout + p.stderr).strip()
            return p.returncode == 0, output[-2000:]
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def _start_model(self, key: str, req: Pending | None = None) -> None:
        st = self.models[key]
        spec = st.spec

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
                if measured and measured >= spec.base_bytes * 0.5:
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
                st.retry_after = time.time() + 30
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
        if not self.dry_run:
            ok, msg = self._run_launcher(st.spec, "stop")
            if not ok:
                log.warning("launcher stop for %s failed: %s", key, msg)
                _run(["mtplx", "stop", "--port", str(st.spec.port)], timeout=30)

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
                until = time.time() + grace
                while time.time() < until and port_is_up(st.spec.port):
                    time.sleep(0.5)

            if port_is_up(st.spec.port):
                stopped = False
                log.error("%s is still listening; keeping its memory reserved", key)

        with self.lock:
            if stopped:
                st.status = "stopped"
                self.used = max(0, self.used - st.base_bytes)
                st.base_bytes = 0
                st.active = 0
                st.error = ""
            else:
                # Leave the ledger intact and back off before retrying.
                st.status = "ready"
                st.last_used = time.time()
                st.error = "failed to stop"
            self.lock.notify_all()

    # -- public request path ---------------------------------------------

    def queue_full(self) -> bool:
        with self.lock:
            return len(self.pending) >= self.max_queue

    def enqueue(
        self, key: str, tokens: int, body: bytes,
        backend_path: str, headers: dict[str, str], client: str = "local",
        provider: str = "", model_id: str = "",
    ) -> Pending:
        with self.lock:
            self.seq += 1
            req = Pending(
                seq=self.seq, key=key, tokens=tokens, body=body,
                backend_path=backend_path, headers=headers, client=client,
                provider=provider, model_id=model_id,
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
            self.used = max(0, self.used - req.cost)
            req.cost = 0
            self.lock.notify_all()
        log.info("done #%d %s (used %.1f GB)", req.seq, req.key, self.used / 1e9)

    # -- scheduler --------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._schedule, name="mtplx-router-scheduler", daemon=True
        )
        self._thread.start()

    def _schedule(self) -> None:
        last_health = 0.0
        while self.running:
            try:
                start_key: str | None = None
                start_req: Pending | None = None
                stop_model: ModelState | None = None

                with self.lock:
                    now = time.time()

                    # Occasionally verify that "ready" daemons are still alive.
                    if now - last_health > 15:
                        last_health = now
                        for st in self.models.values():
                            if st.status == "ready" and not port_is_up(st.spec.port):
                                log.warning("%s disappeared; marking stopped", st.spec.key)
                                st.status = "stopped"
                                self.used = max(0, self.used - st.base_bytes)
                                st.base_bytes = 0
                                st.active = 0

                    # Reclaim idle daemons only when nothing is waiting. While a
                    # request is queued, keep models up until memory is needed.
                    if not self.pending:
                        for st in self.models.values():
                            if (
                                st.status == "ready"
                                and st.active == 0
                                and now - (st.last_used or now) > self.idle_s
                            ):
                                stop_model = st
                                break

                    if stop_model is None:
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
                                self.pending.popleft()
                                head.admitted = True
                                head.cost = need
                                st.active += 1
                                st.last_used = now
                                self.used += need
                                self.inflight[head.seq] = {
                                    "seq": head.seq, "model": head.key,
                                    "model_id": head.model_id,
                                    "client": head.client,
                                    "path": head.backend_path,
                                    "started": now,
                                }
                                head.event.set()
                                self.lock.notify_all()
                                log.info(
                                    "admit #%d %s (active %d, used %.1f GB)",
                                    head.seq, head.key, st.active, self.used / 1e9,
                                )
                                self.usage.record(UsageEntry(
                                    seq=head.seq, key=head.client, provider=head.provider,
                                    model_id=head.model_id, status="admitted",
                                    client=head.client, request_start=head.created,
                                    admission_time=now, prompt_tokens=head.tokens,
                                ))
                                continue
                            stop_model = self._victim(exclude=head.key)
                            if stop_model is None:
                                self.lock.wait(0.5)
                                continue
                        else:
                            # stopped: verify the pack, then reserve base
                            problem = preflight(spec)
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
                            if now < st.retry_after:
                                self.lock.wait(0.5)
                                continue
                            need = spec.base_bytes + kv_bytes(head.tokens, spec)
                            if self._fits(need):
                                start_key = head.key
                                start_req = head
                            else:
                                stop_model = self._victim(exclude=head.key)
                                if stop_model is None:
                                    self.lock.wait(0.5)
                                    continue

                # Blocking work happens outside the state lock so handlers
                # can keep enqueuing while a 20 GB model loads.
                if stop_model is not None:
                    self._stop_model(stop_model)
                elif start_key is not None:
                    self._start_model(start_key, start_req)

            except Exception:  # noqa: BLE001
                log.exception("scheduler error")
                time.sleep(1.0)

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
                }
                for e in sorted(self.inflight.values(),
                                key=lambda e: e["started"])
            ]
            return {
                "active": active,
                "used_gb": round(self.used / 1e9, 2),
                "budget_gb": round(self.budget / 1e9, 2),
                "margin_gb": round(self.margin / 1e9, 2),
                "available_gb": round(system_available_bytes() / 1e9, 2),
                "swap_used_gb": round(swap_used_bytes() / 1e9, 2),
                "pressure_level": pressure_level(),
                "idle_timeout_s": self.idle_s,
                "max_queue": self.max_queue,
                "queue": queue,
                "models": models,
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


def split_provider(path: str) -> tuple[str | None, str]:
    parts = path.split("/", 2)
    if (
        len(parts) == 3
        and parts[1] in BY_PROVIDER
        and (parts[2] == "v1" or parts[2].startswith("v1/"))
    ):
        return parts[1], "/" + parts[2]
    return None, path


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


def models_payload(specs: list[Spec]) -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": s.model_id,
                "object": "model",
                "created": 0,
                "owned_by": "mtplx",
                "context_length": s.context,
                "max_output_tokens": s.output,
            }
            for s in specs
        ],
    }


# Public endpoint — no auth.  Returns every model keyed by its provider prefix
# so the client installer can discover model IDs at install time.
DISPLAY_NAMES: dict[str, str] = {
    "mtplx":           "Qwen3.5 9B",
    "mtplx-27b":       "Qwen3.8 27B",
    "mtplx-35b":       "Qwen3.6 35B-A3B",
    "mtplx-inkling":   "Inkling 2 Mini",
    "mtplx-flashnext": "Qwen3.8 Flash-Next 125B-A6B",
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
#                      use. Local clients (OpenCode, mtplx-router.sh) use it.
#   router-keys.json   named remote keys, stored only as sha256 hashes, so the
#                      file cannot be used to recover a key. `key add NAME`
#                      prints the key once; `key rm NAME` revokes it.
#
# A key is a bearer token: Authorization: Bearer <key> (x-api-key also works).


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

    def names(self) -> dict[str, dict]:
        with self._lock:
            self._reload()
            return dict(self._keys)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    router: Router
    key_store: KeyStore
    require_auth: bool = True
    max_body: int = 16 * 1024 * 1024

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

    # -- routes -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path in ("/health", "/router/health"):
            self._json(200, {"status": "ok"})
            return
        if path == "/router/models":
            self._json(200, all_models_payload())
            return
        if path == "/router/usage":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key_filter = qs.get("key", [None])[0]
            days = int(qs.get("days", ["7"])[0]) if qs.get("days") else 7
            limit = int(qs.get("limit", ["50"])[0]) if qs.get("limit") else 50
            records = self.router.usage.recent(limit=limit, key_filter=key_filter,
                                               days=days)
            summary = self.router.usage.summary(days=days)
            self._json(200, {"records": records, "summary": summary})
            return
        if not self._authorize():
            return
        if path in ("/router/status", "/status"):
            self._json(200, self.router.status())
            return

        provider, backend = split_provider(path)
        if backend.rstrip("/") == "/v1/models":
            specs = [BY_PROVIDER[provider]] if provider else list(SPECS)
            self._json(200, models_payload(specs))
            return

        self._forward("GET", provider, backend, b"")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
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

        key = resolve_key(parsed, provider)
        if not key:
            self._error(
                400,
                f"unknown model {parsed.get('model')!r}; known ids: "
                + ", ".join(sorted(BY_MODEL_ID)),
                "invalid_request_error",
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
        tokens, prompt, output = estimate_tokens(parsed, spec)
        headers = {k: v for k, v in self.headers.items()}
        client = getattr(self, "client_key", "local")
        req = self.router.enqueue(key, tokens, body, backend, headers, client,
                                  provider=provider, model_id=spec.model_id)

        # -- usage tracking: queued -----------------------------------------
        self.router.usage.record(UsageEntry(
            seq=req.seq, key=self.client_key, provider=provider,
            model_id=spec.model_id, status="queued", client=client,
            request_start=time.time(), prompt_tokens=tokens,
        ))

        log.info(
            "request #%d %s prompt~%d out~%d total~%d from %s",
            req.seq, key, prompt, output, tokens, client,
        )

        deadline = time.time() + self.router.max_wait_s

        # Streaming clients get headers and keepalives immediately, so a long
        # queue wait does not look like a dead connection to OpenCode.
        if parsed.get("stream"):
            self._sse_start()
            if not self._wait_streaming(req, deadline):
                return
            try:
                self._proxy_stream(req, spec)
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
                    seq=req.seq, key=self.client_key, provider=req.provider,
                    model_id=req.model_id, status="timeout",
                    client=req.client, request_start=req.created,
                    error=f"queue wait exceeded {int(self.router.max_wait_s)}s",
                    prompt_tokens=req.tokens,
                ))
                self._error(
                    503,
                    f"queue wait exceeded {int(self.router.max_wait_s)}s for {spec.model_id}",
                    "queue_timeout",
                )
                return

        if req.error:
            self.router.usage.record(UsageEntry(
                seq=req.seq, key=self.client_key, provider=req.provider,
                model_id=req.model_id, status="error",
                client=req.client, request_start=req.created,
                error=req.error, prompt_tokens=req.tokens,
            ))
            self._error(503, req.error, "model_start_failed")
            return

        try:
            self._forward("POST", provider, backend, req.body, req)
        finally:
            self.router.release(req)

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

    def _wait_streaming(self, req: Pending, deadline: float) -> bool:
        # There is no side channel to tell OpenCode "queued": the only
        # visible channel is the assistant text stream. Send one real chunk
        # with a marker so the session shows that the reply is waiting in
        # the queue; later keepalives stay invisible SSE comments.
        announced = False
        while True:
            if req.event.wait(2.0):
                if req.error:
                    self._sse({"error": {"message": req.error, "type": "model_start_failed"}})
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
                if not announced:
                    with self.router.lock:
                        try:
                            position = self.router.pending.index(req) + 1
                        except ValueError:
                            position = 1
                    self._sse({
                        "id": f"chatcmpl-mtplx-queued-{req.seq}",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": req.model_id,
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "content": (
                                    f"[mtplx] Queued for {req.model_id} "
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
            except (BrokenPipeError, ConnectionResetError):
                self.router.cancel(req)
                return False

    def _proxy_stream(self, req: Pending, spec: Spec) -> None:
        headers = {
            k: v for k, v in req.headers.items()
            if k.lower() not in STRIP_HEADERS
        }
        headers["x-mtplx-router"] = "1"
        conn = None
        first_chunk = True
        output_tokens = 0
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", spec.port, timeout=DEFAULT_TIMEOUT_S
            )
            conn.request("POST", req.backend_path, body=req.body, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                raw = resp.read()
                try:
                    detail = json.loads(raw)["error"]["message"]
                except Exception:
                    detail = raw.decode(errors="replace")[:500]
                self._sse({"error": {"message": detail, "type": "upstream_error"}})
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.client_key, provider=req.provider,
                    model_id=req.model_id, status="error",
                    client=req.client, request_start=req.created,
                    error=detail, prompt_tokens=req.tokens,
                ))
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
                        seq=req.seq, key=self.client_key, provider=req.provider,
                        model_id=req.model_id, status="ttft",
                        client=req.client, request_start=req.created,
                        ttft_time=time.time(), prompt_tokens=req.tokens,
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
                            delta = obj.get("choices", [{}])[0].get("delta", {})
                            content = delta.get("content", "")
                            if content:
                                output_tokens += len(content.split())
                        except json.JSONDecodeError:
                            pass
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected from %s", spec.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("stream proxy to %s failed: %s", spec.key, exc)
            try:
                self._sse({"error": {"message": str(exc), "type": "upstream_error"}})
            except Exception:
                pass
        finally:
            if conn is not None:
                conn.close()
            # Record done
            req_start = req.created
            resp_end = time.time()
            duration = resp_end - req_start
            throughput = output_tokens / duration if duration > 0 and output_tokens > 0 else 0
            self.router.usage.record(UsageEntry(
                seq=req.seq, key=self.client_key, provider=req.provider,
                model_id=req.model_id, status="done",
                client=req.client, request_start=req_start,
                response_end=resp_end, output_tokens=output_tokens,
                total_tokens=req.tokens + output_tokens,
                duration_s=round(duration, 2),
                throughput=round(throughput, 2),
            ))

    # -- proxy ------------------------------------------------------------

    def _forward(
        self, method: str, provider: str | None, path: str,
        body: bytes, req: Pending | None = None,
    ) -> None:
        if req is None:
            # GETs that are not queued still need a model to talk to.
            key = BY_PROVIDER[provider].key if provider else "27b"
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
        headers["x-mtplx-router"] = "1"

        conn = None
        first_chunk = True
        output_tokens = 0
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", spec.port, timeout=DEFAULT_TIMEOUT_S
            )
            conn.request(method, path, body=body or None, headers=headers)
            resp = conn.getresponse()

            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "content-length", "connection"):
                    continue
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            reader = getattr(resp, "read1", resp.read)
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                if first_chunk:
                    first_chunk = False
                    if req is not None:
                        self.router.usage.record(UsageEntry(
                            seq=req.seq, key=self.client_key, provider=req.provider,
                            model_id=req.model_id, status="ttft",
                            client=req.client, request_start=req.created,
                            ttft_time=time.time(), prompt_tokens=req.tokens,
                        ))
                self.wfile.write(chunk)
                self.wfile.flush()
                # Count output tokens from JSON response
                try:
                    full_text = chunk.decode(errors="replace")
                    obj = json.loads(full_text)
                    for choice in obj.get("choices", []):
                        msg = choice.get("message", {})
                        content = msg.get("content", "")
                        if content:
                            output_tokens += len(content.split())
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
        except (BrokenPipeError, ConnectionResetError):
            log.info("client disconnected from %s", spec.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("proxy to %s failed: %s", spec.key, exc)
            if not self.wfile.closed:
                try:
                    self._error(502, f"backend {spec.model_id} error: {exc}", "upstream_error")
                except Exception:
                    pass
        finally:
            if conn is not None:
                conn.close()
            if req is not None:
                req_start = req.created
                resp_end = time.time()
                duration = resp_end - req_start
                throughput = output_tokens / duration if duration > 0 and output_tokens > 0 else 0
                self.router.usage.record(UsageEntry(
                    seq=req.seq, key=self.client_key, provider=req.provider,
                    model_id=req.model_id, status="done",
                    client=req.client, request_start=req_start,
                    response_end=resp_end, output_tokens=output_tokens,
                    total_tokens=req.tokens + output_tokens,
                    duration_s=round(duration, 2),
                    throughput=round(throughput, 2),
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
    print(f"{'key':9s} {'provider':16s} {'port':>5s} {'base':>6s} {'kv/tok':>7s} "
          f"{'ctx':>6s} {'par':>3s}  pack")
    for s in SPECS:
        print(
            f"{s.key:9s} {s.provider:16s} {s.port:5d} {s.base_gb:5.1f}G "
            f"{s.kv_kib:6.1f}K {s.context:6d} {s.parallel:3d}  {s.pack}"
        )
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


def cmd_selftest(_args: argparse.Namespace) -> int:
    # estimation is monotonic and caps at context
    body = {"messages": [{"role": "user", "content": "x" * 320_000}], "max_tokens": 16384}
    total, prompt, out = estimate_tokens(body, BY_KEY["27b"])
    assert prompt > 100_000, prompt
    assert total == BY_KEY["27b"].context, total
    assert out == 16384, out

    # 27B q8 KV is 32 KiB/token, so 76k tokens is a bit over 2.4 GB
    kv = kv_bytes(76_000, BY_KEY["27b"])
    assert 2.4e9 < kv < 3.2e9, kv

    # lookup paths
    assert resolve_key({"model": "mtplx-qwen38-27b-optimized-speed"}, None) == "27b"
    assert resolve_key({"model": "mtplx-27b/mtplx-qwen38-27b-optimized-speed"}, None) == "27b"
    assert resolve_key({}, "mtplx-flashnext") == "flashnext"

    # FIFO order is preserved by the queue
    r = Router(dry_run=True, adopt=False)
    a = r.enqueue("9b", 1000, b"{}", "/v1/chat/completions", {},
                  provider="mtplx", model_id="mtplx-qwen35-9b-optimized-speed")
    b = r.enqueue("27b", 1000, b"{}", "/v1/chat/completions", {},
                  provider="mtplx-27b", model_id="mtplx-qwen38-27b-optimized-speed")
    assert [p.seq for p in r.pending] == [a.seq, b.seq]
    assert r.pending[0].key == "9b"
    assert a.provider == "mtplx"
    assert b.model_id == "mtplx-qwen38-27b-optimized-speed"

    # provider prefix parsing
    assert split_provider("/mtplx-27b/v1/chat/completions") == (
        "mtplx-27b", "/v1/chat/completions"
    )
    assert split_provider("/mtplx-27b/v1") == ("mtplx-27b", "/v1")
    assert split_provider("/v1/models") == (None, "/v1/models")

    # ledger math. Pin the OS probes so the test is deterministic on a busy box.
    global system_available_bytes, pressure_level
    real_avail, real_press = system_available_bytes, pressure_level
    system_available_bytes = lambda: 120_000_000_000
    pressure_level = lambda: 1
    try:
        r.used = 0
        st = r.models["27b"]
        st.status = "ready"
        st.base_bytes = BY_KEY["27b"].base_bytes
        r.used = st.base_bytes
        assert not r._fits(BY_KEY["flashnext"].base_bytes)  # 22 + 80 > 90
        r.used = 0
        assert r._fits(BY_KEY["flashnext"].base_bytes)      # 80 < 90
    finally:
        system_available_bytes, pressure_level = real_avail, real_press

    # cancel/release are idempotent and return the slot exactly once
    r2 = Router(dry_run=True, adopt=False)
    st2 = r2.models["27b"]
    st2.status = "ready"
    st2.base_bytes = BY_KEY["27b"].base_bytes
    r2.used = st2.base_bytes
    p = r2.enqueue("27b", 1000, b"{}", "/v1/chat/completions", {},
                   provider="mtplx-27b", model_id="mtplx-qwen38-27b-optimized-speed")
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
    for k in ("9b", "27b", "35b"):
        s = r3.models[k]
        s.status = "ready"
        s.base_bytes = BY_KEY[k].base_bytes
        s.last_used = 100.0 + BY_KEY[k].port
    r3.models["27b"].active = 1
    assert r3._victim(exclude="35b").spec.key == "9b"
    r3.models["9b"].active = 1
    assert r3._victim(exclude="35b") is None
    r3.enqueue("35b", 1000, b"{}", "/v1/chat/completions", {},
               provider="mtplx-35b", model_id="mtplx-qwen36-35b-a3b-optimized-balance")
    assert r3.queue_full()

    # an unfinished download is rejected before anything is evicted
    missing = Spec(
        key="x", provider="x", port=9, script="x.sh", pack="No-Such-Pack",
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

    # usage logger: basic round-trip
    ul = UsageLogger()
    ul.record(UsageEntry(
        seq=999, key="testuser", provider="mtplx-27b",
        model_id="mtplx-qwen38-27b-optimized-speed", status="done",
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

    print("selftest ok")
    return 0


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
        print(f"\n{'name':20s} {'created':12s} label")
        for name in sorted(keys):
            meta = keys[name]
            print(f"{name:20s} {str(meta.get('created', '-')):12s} {meta.get('label', '')}")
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
        print(f"revoked {args.name}")
        return 0

    # add
    if args.name in keys and not args.force:
        print(f"key {args.name} already exists; rm it first or pass --force", file=sys.stderr)
        return 1
    key = new_key()
    keys[args.name] = {
        "hash": hash_key(key),
        "created": time.strftime("%Y-%m-%d"),
        "label": args.label,
    }
    save_keys(keys)
    print(f"key for {args.name} (shown once):\n\n  {key}\n")
    print("Remote OpenCode provider settings:\n")
    print(f'  "apiKey": "{key}"')
    print('  "baseURL": "https://YOUR-HOST/mtplx-27b/v1"')
    print("\nThe key is stored only as a sha256 hash; revoke with:")
    print(f"  {Path(sys.argv[0]).name} key rm {args.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="MTPLX FIFO queue and model swapper")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the router")
    s.add_argument("--host", default=os.environ.get("MTPLX_ROUTER_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("MTPLX_ROUTER_PORT", DEFAULT_PORT)))
    s.add_argument("--budget-gb", type=float, default=float(os.environ.get("MTPLX_ROUTER_BUDGET_GB", DEFAULT_BUDGET_GB)))
    s.add_argument("--margin-gb", type=float, default=float(os.environ.get("MTPLX_ROUTER_MARGIN_GB", DEFAULT_MARGIN_GB)))
    s.add_argument("--idle-timeout", type=float, default=float(os.environ.get("MTPLX_ROUTER_IDLE_S", DEFAULT_IDLE_S)))
    s.add_argument("--max-wait", type=float, default=float(os.environ.get("MTPLX_ROUTER_MAX_WAIT_S", DEFAULT_MAX_WAIT_S)))
    s.add_argument("--max-queue", type=int, default=int(os.environ.get("MTPLX_ROUTER_MAX_QUEUE", DEFAULT_MAX_QUEUE)))
    s.add_argument("--no-adopt", action="store_true", help="do not take over running daemons")
    s.add_argument("--dry-run", action="store_true", help="log decisions, never start or stop models")
    s.add_argument("--stop-models-on-exit", action="store_true")
    s.add_argument("--no-auth", action="store_true", help="disable API keys (loopback only)")
    s.add_argument("--allow-insecure", action="store_true",
                   help="allow --no-auth on a non-loopback address")
    s.add_argument("--max-body-mb", type=float,
                   default=float(os.environ.get("MTPLX_ROUTER_MAX_BODY_MB", 16)),
                   help="reject request bodies larger than this")
    s.add_argument("--debug", action="store_true")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("status", help="print router status")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("models", help="print the model catalogue")
    s.set_defaults(func=cmd_models)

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
    s.add_argument("action", choices=("add", "rm", "list", "show"), nargs="?", default="list")
    s.add_argument("name", nargs="?")
    s.add_argument("--label", default="")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_key)

    args = p.parse_args(argv)
    if args.cmd == "estimate" and args.prompt_tokens is None and not args.prompt_chars:
        p.error("estimate needs --prompt-tokens or --prompt-chars")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
