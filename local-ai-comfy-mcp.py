#!/usr/bin/env python3
"""S.'s ComfyUI agent kit, served over streamable HTTP for the friends.

The kit's server (comfyui-mcp/server.py) is stdio-only and pins ComfyUI to
the loopback address, so it cannot run on a friend's machine. This wrapper
imports it unchanged and re-serves the same 46 tools over streamable HTTP on
127.0.0.1:8200. The funnel path /comfy then exposes it as
https://mtplx-host.taild96075.ts.net/comfy/mcp, and the client installer
writes that URL into opencode.jsonc under mcp.servers.comfyui.

Kit location: ~/.local_ai/comfyui-kit-v3 (rsync'd from the laptop's Downloads;
outside the repos, so the launchd hard-reset never touches it). Run by
launchd as com.anlanglu.local-ai-comfy-mcp. The kit's own autostart brings
ComfyUI up if it is down; ComfyUI itself is normally already running.

It also serves two plain HTTP routes for the status page (update_status.py
polls the media services' /health and /v1/queue like any other service):
the kit keeps its job registry in server.JOBS, so the active jobs are
published there. The kit does not know which friend submitted a job, so
jobs carry the workflow name instead of an owner.

Everything except /health and /v1/queue needs a router key; jobs are per-owner,
their files and prompts are sealed when they finish, and results are downloaded
through authenticated routes (local_ai_comfy_secure.py, SECURITY.md).

And every kit job gates on a router memory lease (see below): ComfyUI runs
outside the router's budget, so without a lease a workflow could push the
host past it while chat models still hold their memory.
"""
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

from starlette.responses import JSONResponse
from starlette.routing import Route

from local_ai_lease import MemoryLease
import local_ai_comfy_secure as secure

log = logging.getLogger("comfy-mcp")

KIT = os.environ.get("COMFY_KIT_DIR", os.path.expanduser("~/.local_ai/comfyui-kit-v3"))
PORT = int(os.environ.get("COMFY_MCP_PORT", "8200"))

sys.path.insert(0, os.path.join(KIT, "comfyui-mcp"))
import server  # noqa: E402  — registers all kit tools at import time

secure.install(server)   # sign-in, per-owner jobs, sealed storage, downloads (see that module)

settings = server.mcp.settings
settings.host = "127.0.0.1"
settings.port = PORT
settings.streamable_http_path = "/mcp"
# The funnel and tailnet deliver a non-localhost Host header; the SDK's
# DNS-rebinding guard would 421 it otherwise.
ts = getattr(settings, "transport_security", None)
if ts is not None:
    _pub = secure._public_url()   # ~/.local_ai/public-url on a new host, else the current one
    ts.allowed_hosts = list(ts.allowed_hosts) + sorted({
        "mtplx-host.taild96075.ts.net", _pub.split("://", 1)[1], "*.ts.net", "169.254.12.162",
    })
    ts.allowed_origins = list(ts.allowed_origins) + sorted({
        "https://mtplx-host.taild96075.ts.net", _pub,
    })


# --- Status-page routes: /health and /v1/queue -----------------------------

ACTIVE = server.ACTIVE  # ("queued", "starting_comfyui", "submitted", "running")


def _active_jobs(with_owner: bool = False) -> list[dict]:
    """The kit's in-flight jobs, in submission order, in /v1/queue shape.
    ``with_owner`` adds each job's owner (key name) as "key", like the image,
    video and 3D services do for the admin key; the status page shows initials.

    A job is *waiting* from submission until ComfyUI actually starts it (behind other
    jobs, for the memory lease, while ComfyUI starts up) and *running* from then on:
    wait_s and run_s are reported separately so the status page can show how busy the
    host is (waiting) apart from how fast it works (running). age_s stays for old readers."""
    now = time.time()
    with server.JOBS_LOCK:
        jobs = sorted((j for j in server.JOBS.values()
                       if j.get("status") in ACTIVE),
                      key=lambda j: j.get("t0", 0.0))
    out = []
    for j in jobs:
        t0 = float(j.get("t0") or now)
        running = j.get("status") == "running"
        t_run = j.get("_t_run") if running else None
        row = {"status": "running" if running else "queued",
               "workflow": j.get("workflow"),
               "age_s": int(now - t0)}
        if with_owner:
            row["key"] = j.get("_owner") or ""
        if running:
            row["wait_s"] = int(max(0.0, (t_run or now) - t0))
            row["run_s"] = int(max(0.0, now - t_run)) if t_run else 0
        else:
            row["wait_s"] = int(now - t0)
        out.append(row)
    return out


def _record_run_starts() -> None:
    """Stamp the moment each job first shows as running (every 2 s: cheap, no I/O)."""
    while True:
        time.sleep(2.0)
        try:
            now = time.time()
            with server.JOBS_LOCK:
                for j in server.JOBS.values():
                    if j.get("status") == "running" and "_t_run" not in j:
                        j["_t_run"] = now
        except Exception:  # noqa: BLE001 — never let the recorder die
            log.exception("run-start recorder error")


async def health_endpoint(_request):
    jobs = _active_jobs()
    return JSONResponse({"ready": True,
                         "running": any(j["status"] == "running" for j in jobs),
                         "queue": sum(1 for j in jobs if j["status"] != "running")})


async def queue_endpoint(request):
    # Open route (the status page polls it), but owners are named only to the
    # admin key: the status job asks with it and publishes initials.
    auth = request.headers.get("authorization", "")
    presented = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    is_admin = bool(presented) and secure.KEYS.lookup(presented) == "admin"
    return JSONResponse({"jobs": _active_jobs(with_owner=is_admin)[:20]})


def build_app():
    """The MCP app with the status routes inserted ahead of the catch-all."""
    app = server.mcp.streamable_http_app()  # creates the session manager too
    app.routes.insert(0, Route("/v1/queue", queue_endpoint))
    app.routes.insert(0, Route("/health", health_endpoint))
    for route in reversed(secure.routes(server)):   # /v1/jobs, /v1/jobs/<id>/files/<f>, /v1/uploads
        app.routes.insert(0, route)
    app.add_middleware(secure.AuthMiddleware)       # a key is required for everything else
    return app


# --- Router memory lease ----------------------------------------------------
#
# The router owns the host's memory budget; ComfyUI lives outside it. Every
# kit job therefore takes a router lease (the same MemoryLease the
# image/video/3D services use) BEFORE it touches ComfyUI, so the router
# evicts idle chat models to make room first. The kit's worker is strictly
# serial, so one lease covers the queue; it survives the gap between jobs
# (grace period) so back-to-back or chained runs do not thrash the chat
# models in and out.
#
# Sizing (2026-12-18, owner: "the ComfyUI reserves too little memory ... fix that"): every
# job used to start with 32 GB and grow only once the footprint had been measured, 15 s
# later, by registering the bigger lease as already held, so nothing was evicted for it.
# Qwen Image 2.1 then ran at 46.5 GB on a 32 GB lease, and the router's ledger reached
# 108 GB of its 100 GB budget (10:17 that day); H3 loads 84 GB of models (ComfyUI's own
# log) and would have started beside the 69 GB chat model. Now a job reserves its
# workflow family's measured size up front (WORKFLOW_GB), raised by the biggest footprint
# ever measured for that family (comfy-memory.json), capped at the router's budget. ComfyUI
# keeps every model it has loaded until told to drop them, so before a job of another
# family it is unloaded first and the lease is resized to the new family: the lease then
# covers what is really in memory, and each measurement belongs to one family.
#
# Pausing for chat (2026-12-18, owner: "add pause points in the comfy UI workflow ... just
# like how we do for video generation today"): the lease is pausable while jobs run. When
# a chat is queued and cannot fit, the router asks for the memory back; ComfyUI lets the
# job in progress finish (a ComfyUI job cannot be stopped part-way without losing it),
# then unloads, releases, and its next job queues for a new lease, which waits while chat
# is going like any media lease. A lease granted over a chat (it had waited its turn)
# finishes one job before it may be paused again, so a queue always moves.

LEASE_NAME = "comfy"
LEASE_GB = float(os.environ.get("COMFY_LEASE_GB", "32"))              # a workflow WORKFLOW_GB lacks
VIDEO_LEASE_GB = float(os.environ.get("COMFY_VIDEO_LEASE_GB", "64"))  # ... and a t2v/i2v one
LEASE_GRACE_S = float(os.environ.get("COMFY_LEASE_GRACE_S", "600"))   # keep after last job
UNLOAD_ON_IDLE = os.environ.get("COMFY_UNLOAD_ON_IDLE", "1") != "0"   # free ComfyUI's models when the lease ends
MEASURE_EVERY_S = 15.0                                                # with no job running
MEASURE_BUSY_S = 3.0                                                  # while a job runs (one measurement ~0.1 s)
RELEASE_POLL_S = 2.0                                                  # how fast an idle lease notices the router wants it back
SHRINK_SLACK_GB = 4.0                                                 # after a switch, a lease this much too big is resized
MEMORY_FILE = os.environ.get("COMFY_MEMORY_FILE",
                             os.path.expanduser("~/.local_ai/comfy-memory.json"))
DEFAULT_BUDGET_GB = 100.0

# What each workflow family holds while it runs (GB to reserve; the first matching name
# prefix wins). Measured on this host: "live" = the footprint of ComfyUI's process tree
# during real jobs, "bench" = the tree peak in benchmark/results/M5Max-128GB/
# comfy-all-mac.json (2026-12-07), "log" = model sizes in ComfyUI's own log
# ("loaded completely; N MB"). About 15% over the measured peak.
WORKFLOW_GB = (
    ("minimax_h3_", 100.0),     # the whole budget: H3 image 110.7 GB with its prompt enhancer (bench),
                                # 89 loading / 74 warm without (2026-12-14); models 84 GB (log); video 91 (bench)
    ("ltx_2_5_", 85.0),         # bench 69.8-73.5 GB
    ("qwen_2_1_", 54.0),        # live 46.5 GB (Phil's batches, 2026-12-17/18); bench 28.8-41.4
    ("flux_3_klein_", 46.0),    # bench 39.7 GB (t2i)
    ("ming_", 42.0),            # bench 36.3 GB
    ("ideogram_", 40.0),        # bench 34.8 GB
    ("flux_fill_", 36.0),       # bench 30.8 GB
    ("krea_2_", 32.0),          # bench 21.8-24.3 GB
    ("fibo_2_", 32.0),          # bench 26.2 GB; models 24 GB (log)
    ("audio_", 16.0),           # models 2.5-9.3 GB (log: Stable Audio 3, ACE-Step 1.5); never grew past 32
    ("grounding_dino_", 16.0),  # masks: small models
    ("sam_", 16.0),
)


def _family(job: dict) -> str:
    """The workflow family a job loads models of: its WORKFLOW_GB prefix, else its workflow."""
    name = str(job.get("workflow") or "")
    for prefix, _gb in WORKFLOW_GB:
        if name.startswith(prefix):
            return prefix.rstrip("_")
    return name or "other"


_BUDGET = {"gb": 0.0, "at": 0.0}


def _budget_gb() -> float:
    """The router's memory budget (a lease may not be bigger), asked every 10 minutes."""
    if time.time() - _BUDGET["at"] > 600:
        try:
            info = MemoryLease(LEASE_NAME, 1.0)._call("GET", "/router/status", timeout=5)
            gb = float(info.get("budget_gb") or 0)
        except Exception:  # noqa: BLE001 — the default is the budget this host has always had
            gb = 0.0
        _BUDGET["at"] = time.time()
        if gb > 0:
            _BUDGET["gb"] = gb
    return _BUDGET["gb"] or DEFAULT_BUDGET_GB


class _Measured:
    """The biggest ComfyUI footprint measured per workflow family, kept across restarts, so a
    family that turns out bigger than WORKFLOW_GB reserves enough from its next first job on.
    Only measurements taken while that family alone was loaded count."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.peaks = {str(k): float(v["gb"]) for k, v in data.items()
                          if isinstance(v, dict) and float(v.get("gb") or 0) > 0}
        except (OSError, ValueError, TypeError):
            self.peaks = {}

    def get(self, family: str) -> float:
        with self.lock:
            return self.peaks.get(family, 0.0)

    def note(self, family: str, gb: float) -> None:
        with self.lock:
            if gb <= self.peaks.get(family, 0.0) + 0.5:
                return
            self.peaks[family] = round(gb, 1)
            data = {k: {"gb": v} for k, v in sorted(self.peaks.items())}
        log.info("comfy: %s measured at %.1f GB (its biggest so far)", family, gb)
        try:
            tmp = f"{self.path}.tmp{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("comfy: could not save %s", self.path)


MEASURED = _Measured(MEMORY_FILE)


def _job_gb(job: dict) -> float:
    """What a job reserves: its family's size, or the most ever measured for it plus 15%."""
    name = str(job.get("workflow") or "")
    base = next((gb for prefix, gb in WORKFLOW_GB if name.startswith(prefix)), None)
    if base is None:
        job_type = str((job.get("_wf") or {}).get("job_type") or "")
        base = VIDEO_LEASE_GB if job_type.startswith(("t2v", "i2v")) else LEASE_GB
    return round(min(_budget_gb(), max(base, MEASURED.get(_family(job)) * 1.15)), 1)


def _comfy_tree_gb() -> float:
    """phys_footprint of the ComfyUI process tree in GB (0 when unknown)."""
    try:
        pid = server._listener_pid()
        if not pid:
            return 0.0
        out = subprocess.run(["ps", "-axo", "pid=", "ppid="],
                             capture_output=True, text=True, timeout=10).stdout
        kids: dict[int, list[int]] = {}
        for line in out.splitlines():
            try:
                p, pp = map(int, line.split())
            except ValueError:
                continue
            kids.setdefault(pp, []).append(p)
        total, stack = 0.0, [pid]
        while stack:
            p = stack.pop()
            stack.extend(kids.get(p, ()))
            fp = subprocess.run(["footprint", "-p", str(p), "-f", "bytes"],
                                capture_output=True, text=True, timeout=30).stdout
            m = re.search(r"phys_footprint:\s*([0-9]+) B", fp)
            if m:
                total += int(m.group(1)) / 1e9
        return total
    except Exception:  # noqa: BLE001 — measurement is best-effort
        return 0.0


def _unload_comfy() -> bool:
    """Ask ComfyUI to drop its models and cached memory (the kit's unload_models, /free). False if it did not."""
    try:
        res = server.unload_models(force=False)
    except Exception:  # noqa: BLE001 — a failed unload must not kill the monitor
        log.exception("comfy unload failed")
        return False
    if res.get("unloaded") or res.get("up") is False:
        log.info("comfy models unloaded: freed %s GB", res.get("freed_gb", 0))
        return True
    log.info("comfy unload skipped: %s", res.get("refused") or res)
    return False


class _ComfyLease:
    """One router lease shared by the kit's serial job worker.

    Between jobs the lease is marked IDLE at the router. An idle lease is kept (the next job
    starts warm, for up to LEASE_GRACE_S) only while nobody else needs the memory: if a chat
    request or another lease is waiting, the router asks for it back and this class unloads
    ComfyUI's models and releases it within a couple of seconds. While jobs run it is
    PAUSABLE: a chat that cannot fit makes the router ask for it back, and it is given back
    after the job in progress (before_job/after_job)."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.lease: MemoryLease | None = None
        self.gb = 0.0
        self.idle_since: float | None = None
        self.releasing = False            # an unload+release is in progress
        self.idle_flag = False            # what the router currently believes
        self.retry_release_at = 0.0       # back-off after a failed early release
        self.acquiring = False            # waiting for a lease, outside the lock
        # Families whose models ComfyUI may hold (since its last unload). "?" until the
        # first look: models left by an earlier run of this service, or by a benchmark.
        self.families: set[str] = {"?"}
        self.forced = False               # the lease was granted over a chat (see the top)
        self.jobs_here = 0                # jobs finished under this lease
        self.pause_said = False           # what the router was last told (set_pausable)
        self.pause_wanted = False         # a chat asked for the memory: give it back after this job
        self.running: str | None = None   # family of the job in progress
        self.job_peak = 0.0               # biggest footprint measured during it

    def _new_lease(self, gb: float, held: bool = False, cancelled=None) -> MemoryLease:
        lease = MemoryLease(LEASE_NAME, gb, heartbeat_s=RELEASE_POLL_S, held=held,
                            cancelled=cancelled, pausable=True)
        lease.on_release_request = self._on_release_request
        return lease

    def acquire(self, gb: float, notes: list | None = None, fit: bool = False,
                cancelled=None) -> None:
        """Before a job: hold a lease of at least ``gb``. A bigger job frees ComfyUI's memory
        before handing the old lease back (else chat models could load into memory ComfyUI
        still holds), and the wait for the new lease happens outside the lock, so the monitor
        is never stuck behind it (audit M7). ``fit`` (after an unload for another family):
        also shrink a lease that is too big, so the memory goes back to chat."""
        with self.cond:
            while self.releasing or self.acquiring:   # an early release or another wait first
                self.cond.wait(1.0)
            self.idle_since = None
            if self.lease is not None and gb <= self.gb:
                self._set_idle(False)
                if not (fit and self.gb - gb >= SHRINK_SLACK_GB):
                    return
            grow = self.lease is not None
            self.acquiring = True
        try:
            if grow and gb <= self.gb:
                # Smaller: what ComfyUI now holds is already ours, so the smaller lease is
                # registered as held (granted at once) before the bigger one goes.
                lease = self._new_lease(gb, held=True)
                if lease.acquire():
                    with self.cond:
                        log.info("comfy lease %s -> %.0f GB (smaller workflow)", self.lease.lease_id, gb)
                        old, self.lease, self.gb = self.lease, lease, gb
                        self.idle_flag, self.pause_said = False, False
                    old.release()
                return
            if grow:
                log.info("comfy lease %s -> %.0f GB (bigger job)", self.lease.lease_id, gb)
                if not fit and _unload_comfy():
                    with self.cond:
                        self.families.clear()
                with self.cond:
                    self._drop()
            lease = self._new_lease(gb, cancelled=cancelled)
            ok = lease.acquire()
            with self.cond:
                if ok:
                    self.lease, self.gb, self.idle_flag = lease, gb, False
                    self.forced, self.jobs_here, self.pause_said = lease.forced, 0, False
                    log.info("comfy lease held: %.0f GB%s", gb,
                             ", over a chat that waited" if lease.forced else "")
                elif notes is not None and not (cancelled and cancelled()):
                    notes.append("no memory lease (refused or timed out): the job did not wait for one")
        finally:
            with self.cond:
                self.acquiring = False
                self.cond.notify_all()

    def before_job(self, family: str, gb: float, notes: list | None = None,
                   cancelled=None) -> None:
        """Make room for a job of ``family``: give the memory to a chat that asked for it,
        unload another family's models, then hold a lease of the job's size."""
        if self.pause_wanted:
            self._pause()
        with self.cond:
            while self.releasing or self.acquiring:
                self.cond.wait(1.0)
            other = sorted(self.families - {family})
        switched = False
        if other:
            log.info("comfy: %s needs other models than %s; unloading ComfyUI first",
                     family, ", ".join(other))
            if _unload_comfy():
                with self.cond:
                    self.families.clear()
                switched = True
        self.acquire(gb, notes, fit=switched, cancelled=cancelled)
        with self.cond:
            self.families.add(family)
            self.running, self.job_peak = family, 0.0
            self._say_pausable()

    def after_job(self) -> float:
        """A job ended: measure what ComfyUI holds now, give the memory to a chat that asked
        for it, else go idle if nothing else is queued. Returns the job's peak footprint (GB)."""
        gb = _comfy_tree_gb()
        if gb:
            self.measured(gb)
        with self.cond:
            peak, self.running = self.job_peak, None
            self.jobs_here += 1
        if self.pause_wanted:
            self._pause()
        else:
            self.touch()
            self.sync_idle()
            with self.cond:
                self._say_pausable()
        return peak

    def measured(self, gb: float) -> None:
        """A footprint measurement: note it for the family loaded alone, grow the lease to it."""
        with self.cond:
            fams = set(self.families)
            if self.running is not None:
                self.job_peak = max(self.job_peak, gb)
        if len(fams) == 1 and "?" not in fams:
            MEASURED.note(next(iter(fams)), gb)
        self.grow_to(gb * 1.15)

    def _say_pausable(self) -> None:
        """Caller holds the lock. A busy lease may be paused, except one granted over a chat
        until a job has finished under it (else a stream of chats could stop the queue)."""
        lease = self.lease
        ok = lease is not None and (not self.forced or self.jobs_here > 0)
        if lease is not None and ok != self.pause_said:
            self.pause_said = ok
            lease.set_pausable(ok)

    def _pause(self) -> None:
        """Give the memory to the chat that asked: unload ComfyUI, then release (between jobs)."""
        with self.cond:
            while self.releasing or self.acquiring:
                self.cond.wait(1.0)
            if self.lease is None:
                self.pause_wanted = False
                return
            self.releasing = True
        ok = _unload_comfy()
        with self.cond:
            if ok:
                log.info("comfy lease released: a chat needed the memory (the next job queues for it)")
                self.families.clear()
                self._drop()
            else:
                self.pause_wanted = False     # it is asked again while the chat still waits
            self.releasing = False
            self.cond.notify_all()

    def _drop(self) -> None:
        if self.lease is not None:
            self.lease.release()
            self.lease, self.gb, self.idle_flag = None, 0.0, False
        self.pause_wanted = self.pause_said = False
        self.jobs_here = 0

    def _set_idle(self, idle: bool) -> None:
        """Tell the router whether we are between jobs (it may then reclaim the lease)."""
        lease = self.lease
        if lease is not None and idle != self.idle_flag:
            self.idle_flag = idle
            lease.set_idle(idle)

    def touch(self) -> None:
        with self.lock:
            if self.lease is not None:
                self.idle_since = None

    def sync_idle(self) -> None:
        """Mark the lease idle when no job is queued or running, busy otherwise."""
        busy = bool(_active_jobs())
        with self.lock:
            self._set_idle(not busy)

    def _release_now(self, why: str) -> bool:
        """Unload ComfyUI's models, then release the lease, unless a job showed up.

        The lease is only the router's bookkeeping; ComfyUI keeps its models in memory until
        told to drop them (POST /free), so releasing the lease alone would let the router load
        chat models into memory ComfyUI still holds: the unload comes first. It runs outside the
        lock (it can take ~20 s); `releasing` makes a job that arrives meanwhile wait and re-lease."""
        with self.cond:
            if self.lease is None or self.releasing or _active_jobs():
                return False
            self.releasing = True
        ok = True
        try:
            if UNLOAD_ON_IDLE:
                ok = _unload_comfy()
        finally:
            with self.cond:
                if ok and self.lease is not None and not _active_jobs():
                    log.info("comfy lease released: %s", why)
                    if UNLOAD_ON_IDLE:
                        self.families.clear()
                    self._drop()
                else:
                    ok = False
                self.releasing = False
                self.cond.notify_all()
        return ok

    def _on_release_request(self) -> None:
        """Heartbeat thread: the router needs this memory, for a waiting request (idle lease)
        or for a chat that cannot fit (busy lease: given back after the job in progress)."""
        if _active_jobs():
            with self.cond:
                if self.pause_said and not self.pause_wanted and self.lease is not None:
                    self.pause_wanted = True
                    log.info("comfy: a chat needs the memory; ComfyUI steps aside after the job in progress")
            return
        if time.time() < self.retry_release_at:
            return
        if not self._release_now("another request needed the memory"):
            self.retry_release_at = time.time() + 15.0   # busy or unload failed: ask again later

    def idle(self) -> None:
        """After LEASE_GRACE_S with no job, release the lease (and unload) even if nobody asks."""
        with self.lock:
            if self.lease is None:
                return
            self._set_idle(True)
            now = time.time()
            if self.idle_since is None:
                self.idle_since = now
                return
            if now - self.idle_since < LEASE_GRACE_S:
                return
        self._release_now(f"idle for {LEASE_GRACE_S:.0f} s")

    def grow_to(self, gb: float) -> None:
        """ComfyUI measured bigger than its lease: that memory is already in use, so register
        the bigger lease as held (granted at once, nothing evicted) and only then drop the old
        one. It used to drop first and wait, leaving the job unleased for minutes."""
        gb = min(gb, _budget_gb())
        with self.cond:
            if self.lease is None or gb <= self.gb or self.acquiring or self.releasing:
                return
            old = self.lease
        lease = self._new_lease(gb, held=True)
        if not lease.acquire():
            return
        with self.cond:
            if self.lease is old:
                log.info("comfy lease %s -> %.0f GB (measured)", old.lease_id, gb)
                self.lease, self.gb, self.idle_flag, self.pause_said = lease, gb, False, False
                self._say_pausable()
                old.release()
            else:
                lease.release()


LEASE = _ComfyLease()
MEASURE_NOW = threading.Event()        # a job started: measure at once, not in up to 15 s


def _lease_monitor() -> None:
    """Keep the lease honest: measure ComfyUI while jobs run (grow the lease to it, note the
    family's size), reap the lease when idle."""
    if _comfy_tree_gb() < 3.0:         # nothing loaded yet: the first job need not unload
        with LEASE.cond:
            LEASE.families.discard("?")
    while True:
        MEASURE_NOW.wait(MEASURE_BUSY_S if _active_jobs() else MEASURE_EVERY_S)
        MEASURE_NOW.clear()
        try:
            if _active_jobs():
                LEASE.touch()
                gb = _comfy_tree_gb()
                if gb:
                    LEASE.measured(gb)
            else:
                LEASE.idle()
        except Exception:  # noqa: BLE001 — the monitor must never die
            log.exception("comfy lease monitor error")


_orig_run_job = server._run_job

# One line per finished kit job for the website's Usage tab (generate_dashboard.py
# counts the "done" ones per owner). Nothing else keeps that: the kit forgets a
# job 48 h after it ends and this wrapper's log names no owner. Owner names stay
# on this host; stats.json publishes initials only.
COMFY_USAGE_LOG = os.path.expanduser("~/.local_ai/logs/comfy-usage.jsonl")


def _record_usage(job: dict, lease_gb: float = 0.0, peak_gb: float = 0.0) -> None:
    try:
        run_s = job.get("run_seconds")
        line = {"ts": round(time.time(), 3), "job_id": job.get("job_id"),
                "owner": job.get("_owner"), "workflow": job.get("workflow"),
                "status": job.get("status"),
                "run_s": run_s if run_s is not None else job.get("seconds"),
                "lease_gb": lease_gb, "peak_gb": round(peak_gb, 1)}
        with open(COMFY_USAGE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — a usage line must never fail a job
        log.exception("comfy usage record failed")


def _run_job_leased(job: dict) -> None:
    gb = _job_gb(job)
    LEASE.before_job(_family(job), gb, notes=job.setdefault("notes", []),
                     cancelled=lambda: bool(job.get("cancelled")))
    MEASURE_NOW.set()
    peak = 0.0
    try:
        _orig_run_job(job)             # secure.install wrapped it: sets the owner, seals at the end
    finally:
        try:
            peak = LEASE.after_job()   # gives the memory to a waiting chat, or goes idle
        finally:
            _record_usage(job, gb, peak)


server._run_job = _run_job_leased

if __name__ == "__main__":
    import uvicorn
    if not log.handlers:
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(name)s %(levelname)s %(message)s")
    threading.Thread(target=_lease_monitor, daemon=True,
                     name="comfy-lease-monitor").start()
    threading.Thread(target=_record_run_starts, daemon=True,
                     name="comfy-run-start").start()
    uvicorn.run(build_app(), host=settings.host, port=settings.port)
