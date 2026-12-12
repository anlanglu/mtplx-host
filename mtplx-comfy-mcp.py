#!/usr/bin/env python3
"""Sean's ComfyUI agent kit, served over streamable HTTP for the friends.

The kit's server (comfyui-mcp/server.py) is stdio-only and pins ComfyUI to
the loopback address, so it cannot run on a friend's machine. This wrapper
imports it unchanged and re-serves the same 46 tools over streamable HTTP on
127.0.0.1:8200. The funnel path /comfy then exposes it as
https://mtplx-host.taild96075.ts.net/comfy/mcp, and the client installer
writes that URL into opencode.jsonc under mcp.servers.comfyui.

Kit location: ~/.mtplx/comfyui-kit-v3 (rsync'd from the laptop's Downloads;
outside the repos, so the launchd hard-reset never touches it). Run by
launchd as com.anlanglu.mtplx-comfy-mcp. The kit's own autostart brings
ComfyUI up if it is down; ComfyUI itself is normally already running.

It also serves two plain HTTP routes for the status page (update_status.py
polls the media services' /health and /v1/queue like any other service):
the kit keeps its job registry in server.JOBS, so the active jobs are
published there. The kit does not know which friend submitted a job, so
jobs carry the workflow name instead of an owner.

Everything except /health and /v1/queue needs a router key; jobs are per-owner,
their files and prompts are sealed when they finish, and results are downloaded
through authenticated routes (mtplx_comfy_secure.py, SECURITY.md).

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

from mtplx_lease import MemoryLease
import mtplx_comfy_secure as secure

log = logging.getLogger("comfy-mcp")

KIT = os.environ.get("COMFY_KIT_DIR", os.path.expanduser("~/.mtplx/comfyui-kit-v3"))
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
    _pub = secure._public_url()   # ~/.mtplx/public-url on a new host, else the current one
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
# models in and out, and it is grown from the measured ComfyUI memory
# footprint when a job turns out to need more — never shrunk on a single
# measurement, the same discipline as the image service.
#
# Sizing: image/audio/mask workflows measured 16–27 GB tree peak on the M5
# Max bench (ming 21, fibo 20, ideogram 27, qwen 25, krea 27), so the
# default covers them with headroom. Video workflows (t2v/i2v: LTX 22B,
# MiniMax video) are heavier and unbenched yet — the footprint measurement
# grows the lease when their real numbers arrive.

LEASE_NAME = "comfy"
LEASE_GB = float(os.environ.get("COMFY_LEASE_GB", "32"))              # image/audio/mask
VIDEO_LEASE_GB = float(os.environ.get("COMFY_VIDEO_LEASE_GB", "64"))  # t2v/i2v
LEASE_GRACE_S = float(os.environ.get("COMFY_LEASE_GRACE_S", "600"))   # keep after last job
UNLOAD_ON_IDLE = os.environ.get("COMFY_UNLOAD_ON_IDLE", "1") != "0"   # free ComfyUI's models when the lease ends
MEASURE_EVERY_S = 15.0
RELEASE_POLL_S = 2.0                                                  # how fast an idle lease notices the router wants it back


def _lease_gb(job: dict) -> float:
    job_type = str((job.get("_wf") or {}).get("job_type") or "")
    return VIDEO_LEASE_GB if job_type.startswith(("t2v", "i2v")) else LEASE_GB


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
    ComfyUI's models and releases it within a couple of seconds (RELEASE_POLL_S heartbeat)."""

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

    def acquire(self, gb: float, notes: list | None = None) -> None:
        """Before a job. A bigger job frees ComfyUI's memory before handing the old lease back
        (else chat models could load into memory ComfyUI still holds), and the wait for the new
        lease happens outside the lock, so the monitor is never stuck behind it (audit M7)."""
        with self.cond:
            while self.releasing or self.acquiring:   # an early release or another wait first
                self.cond.wait(1.0)
            self.idle_since = None
            if self.lease is not None and gb <= self.gb:
                self._set_idle(False)
                return
            grow = self.lease is not None
            self.acquiring = True
        try:
            if grow:
                log.info("comfy lease %s -> %.0f GB (bigger job)", self.lease.lease_id, gb)
                _unload_comfy()
                with self.cond:
                    self._drop()
            lease = MemoryLease(LEASE_NAME, gb, heartbeat_s=RELEASE_POLL_S)
            lease.on_release_request = self._on_release_request
            ok = lease.acquire()
            with self.cond:
                if ok:
                    self.lease, self.gb, self.idle_flag = lease, gb, False
                    log.info("comfy lease held: %.0f GB", gb)
                elif notes is not None:
                    notes.append("no memory lease (refused or timed out): the job did not wait for one")
        finally:
            with self.cond:
                self.acquiring = False
                self.cond.notify_all()

    def _drop(self) -> None:
        if self.lease is not None:
            self.lease.release()
            self.lease, self.gb, self.idle_flag = None, 0.0, False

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
                    self._drop()
                else:
                    ok = False
                self.releasing = False
                self.cond.notify_all()
        return ok

    def _on_release_request(self) -> None:
        """Heartbeat thread: the router needs this memory for a waiting request."""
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
        """A running job measured bigger than its lease: that memory is already in use, so
        register the bigger lease as held (granted at once, nothing evicted) and only then drop
        the old one. It used to drop first and wait, leaving the job unleased for minutes."""
        with self.cond:
            if self.lease is None or gb <= self.gb * 1.15 or self.acquiring or self.releasing:
                return
            old = self.lease
        lease = MemoryLease(LEASE_NAME, gb, heartbeat_s=RELEASE_POLL_S, held=True)
        lease.on_release_request = self._on_release_request
        if not lease.acquire():
            return
        with self.cond:
            if self.lease is old:
                log.info("comfy lease %s -> %.0f GB (measured)", old.lease_id, gb)
                self.lease, self.gb, self.idle_flag = lease, gb, False
                old.release()
            else:
                lease.release()


LEASE = _ComfyLease()


def _lease_monitor() -> None:
    """Keep the lease honest: grow it from measurements, reap it when idle."""
    while True:
        time.sleep(MEASURE_EVERY_S)
        try:
            if _active_jobs():
                LEASE.touch()
                gb = _comfy_tree_gb()
                if gb:
                    LEASE.grow_to(gb * 1.15)
            else:
                LEASE.idle()
        except Exception:  # noqa: BLE001 — the monitor must never die
            log.exception("comfy lease monitor error")


_orig_run_job = server._run_job

# One line per finished kit job for the website's Usage tab (generate_dashboard.py
# counts the "done" ones per owner). Nothing else keeps that: the kit forgets a
# job 48 h after it ends and this wrapper's log names no owner. Owner names stay
# on this host; stats.json publishes initials only.
COMFY_USAGE_LOG = os.path.expanduser("~/.mtplx/logs/comfy-usage.jsonl")


def _record_usage(job: dict) -> None:
    try:
        run_s = job.get("run_seconds")
        line = {"ts": round(time.time(), 3), "job_id": job.get("job_id"),
                "owner": job.get("_owner"), "workflow": job.get("workflow"),
                "status": job.get("status"),
                "run_s": run_s if run_s is not None else job.get("seconds")}
        with open(COMFY_USAGE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — a usage line must never fail a job
        log.exception("comfy usage record failed")


def _run_job_leased(job: dict) -> None:
    LEASE.acquire(_lease_gb(job), notes=job.setdefault("notes", []))
    try:
        _orig_run_job(job)             # secure.install wrapped it: sets the owner, seals at the end
    finally:
        LEASE.touch()
        LEASE.sync_idle()              # no other job queued: the router may reclaim the lease now
        _record_usage(job)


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
