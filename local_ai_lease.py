"""Memory lease client shared by the host's job services (image, video, 3D).

The router owns the host's memory budget. Before a heavy MLX/Metal job
starts, the service asks the router for a lease; the router evicts idle chat
models to make room and keeps chat requests from taking that memory while the
job runs. The lease is kept alive by polling and freed on release (or after
LEASE_TTL_S in the router if this process dies).

Failure policy: if the router cannot be reached for ROUTER_DOWN_S the job runs
anyway (the host-wide file lock still serialises generation jobs), so a router
outage never blocks media generation; the heartbeat then registers the lease as
held once the router is back. A router that answers and refuses (a 4xx: too big
for the budget, a bad key) fails the job instead of letting it run unleased
(audit 2026-12-11, M11). `cancelled` (a callable) ends a wait for a job nobody
wants any more (M13); `held=True` registers memory the caller already occupies
(granted at once, no eviction; ComfyUI growing mid-job, M7).

`pausable=True` (the video service, 2026-12-15): the holder can stop its job and carry on later,
and says when that would be acceptable with set_pausable(). While it holds the lease its
heartbeat waits on the router (GET ...?wait=&reclaim=1), so when a chat needs the memory the
router's request reaches on_release_request within moments; the holder stops the job, calls
release() and queues a new lease. `forced` is True when the router granted the lease over a
chat (it had waited its turn): the holder should make progress before it says it may pause.

`interactive=True` (Studio's voice steps for the chat page, 2026-12-18): the step is part of a
chat, so the router does not hold it back while chats are going (small leases only; the router's
INTERACTIVE_MAX_GB).

    lease = MemoryLease("video", 85)
    if not lease.acquire():          # waited too long for memory
        ...fail the job...
    try:
        run_job()
    finally:
        lease.release()
"""

from __future__ import annotations

import fcntl
import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("local-ai-lease")

ROUTER_URL = "http://127.0.0.1:8100"
ADMIN_KEY_FILE = Path.home() / ".local_ai" / "router.key"
# While queued, each poll asks the router to answer as soon as the lease is
# granted, or after WAIT_S if it is still queued (GET ...?wait=WAIT_S), so the job
# starts within milliseconds of the grant. Before 2026-12-08 the client slept 3 s
# between polls and each job sat ~3 s after its grant. A router that predates the
# wait answers at once; then the client goes back to one poll every POLL_S.
WAIT_S = 25.0
POLL_S = 3.0
# A queued lease whose router stops answering keeps retrying this long (a router
# restart takes a few seconds) before the job runs without a lease.
ROUTER_DOWN_S = 30.0
HEARTBEAT_S = 20.0


class MemoryLease:
    def __init__(self, name: str, gb: float, router_url: str = ROUTER_URL,
                 wait_timeout_s: float = 3600.0, heartbeat_s: float = HEARTBEAT_S,
                 held: bool = False, cancelled=None, pausable: bool = False,
                 interactive: bool = False) -> None:
        self.name = name
        self.interactive = interactive       # part of a chat: not held back while chats are going
        self.gb = gb
        self.held = held
        self.pausable = pausable             # the holder may be asked to pause its job
        self._pause_ok = False               # what it last told the router (set_pausable)
        self.forced = False                  # granted over a chat (see the module doc)
        self.cancelled = cancelled
        self.heartbeat_s = heartbeat_s
        # Called (in the heartbeat thread) when the router asks an IDLE lease to hand its memory
        # back because something else is waiting, or a pausable one to pause because a chat
        # needs the memory. The callback should free the memory and then call release(). Only
        # leases that called set_idle(True) or set_pausable(True) are ever asked.
        self.on_release_request = None
        self.url = router_url.rstrip("/")
        self.wait_timeout_s = wait_timeout_s
        self.lease_id: str | None = None
        self._stop = threading.Event()
        self._lk = threading.Lock()          # release() and the heartbeat's re-register
        self._beat: threading.Thread | None = None

    # -- router calls ------------------------------------------------------

    def _call(self, method: str, path: str, body: dict | None = None,
              timeout: float = 10.0) -> dict:
        """The router's JSON answer. Any reply that is cut off or not JSON is a URLError, like a
        router that can't be reached: before 2026-12-13 a ValueError or http.client.HTTPException
        escaped release() and a media job never unlocked the MLX lock (review Q2)."""
        try:
            key = ADMIN_KEY_FILE.read_text().strip()
        except OSError:
            key = ""
        req = urllib.request.Request(
            self.url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError:
            raise
        except http.client.HTTPException as exc:
            raise urllib.error.URLError(f"the router's reply was cut off ({exc!r})")
        try:
            d = json.loads(raw or b"{}")
        except ValueError as exc:
            raise urllib.error.URLError(f"the router's reply is not JSON ({exc})")
        return d if isinstance(d, dict) else {}

    # -- public ------------------------------------------------------------

    def _start_beat(self) -> None:
        self._beat = threading.Thread(target=self._heartbeat, daemon=True,
                                      name=f"lease-{self.name}")
        self._beat.start()

    def acquire(self) -> bool:
        """Block until the router grants the memory. False = timed out, refused, or cancelled."""
        start = time.monotonic()
        try:
            while True:
                got = self._acquire(start)
                if got is not None:
                    return got
                # None: the router restarted while we queued (404 for our lease). Queue again,
                # in this loop (it was a recursion); the wait limit still counts from the start.
        except Exception:  # noqa: BLE001 — the caller unlocks the MLX lock on False
            log.exception("%s: the memory lease failed", self.name)
            self.release()
            return False

    def _run_without(self, why: str) -> bool:
        log.warning("%s: %s; running without a lease, and registering once the router is back",
                    self.name, why)
        old = self.lease_id
        self.lease_id = None
        if old:                              # best effort: our queued lease would wait for its TTL
            try:
                self._call("DELETE", f"/router/lease/{old}", timeout=3)
            except (urllib.error.URLError, OSError):
                pass
        self._start_beat()                   # 404 for no lease -> registers it as held
        return True

    def _acquire(self, start: float):
        down_since, err = None, None
        while True:
            try:
                info = self._call("POST", "/router/lease",
                                  {"name": self.name, "gb": self.gb, "held": self.held,
                                   "pausable": False, "interactive": self.interactive,
                                   "client": f"{self.name}-service"})
                break
            except urllib.error.HTTPError as exc:
                if 400 <= exc.code < 500:
                    log.error("%s: the router refused a %.0f GB lease (HTTP %d); not running "
                              "without one", self.name, self.gb, exc.code)
                    return False
                err = exc
            except (urllib.error.URLError, OSError) as exc:
                err = exc
            down_since = down_since or time.monotonic()
            if time.monotonic() - down_since >= ROUTER_DOWN_S:
                return self._run_without(f"router lease unavailable for {ROUTER_DOWN_S:.0f} s ({err})")
            if self.cancelled and self.cancelled():
                return False
            self._stop.wait(2.0)
        self.lease_id = info.get("lease_id")
        down_since, told = None, False
        while info.get("status") != "granted":
            asked = time.monotonic()
            if asked - start >= self.wait_timeout_s:
                self.release()
                return False
            if self.cancelled and self.cancelled():
                log.info("%s: the job was cancelled while waiting for memory", self.name)
                self.release()
                return False
            try:
                info = self._call("GET", f"/router/lease/{self.lease_id}?wait={WAIT_S:g}",
                                  timeout=WAIT_S + 10)
                down_since = None
                if info.get("restarting") and not told:
                    told = True
                    log.info("%s: the router restarts first; the job queues again after it", self.name)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:          # router restarted while we queued: queue again
                    self.lease_id = None
                    return None
                if 400 <= exc.code < 500:
                    log.error("%s: the router refused the lease (HTTP %d)", self.name, exc.code)
                    self.release()
                    return False
                down_since, err = down_since or asked, exc     # a 5xx counts as down too
            except (urllib.error.URLError, OSError) as exc:
                # A poll is now open for most of the wait, so a router restart usually
                # cuts one. Keep asking: once the router is back it answers 404 for the
                # old lease and we queue again. Run without only if it stays away.
                down_since, err = down_since or asked, exc
            if down_since is not None:
                if time.monotonic() - down_since >= ROUTER_DOWN_S:
                    return self._run_without(f"router unreachable for "
                                             f"{time.monotonic() - down_since:.0f} s ({err})")
                log.warning("%s: router unreachable (%s); retrying", self.name, err)
            if info.get("status") != "granted":
                # An old router (or an error) answered at once: wait out the rest of POLL_S.
                self._stop.wait(max(0.0, POLL_S - (time.monotonic() - asked)))
        self.forced = bool(info.get("forced"))
        log.info("%s: memory lease granted (%.0f GB%s)", self.name, self.gb,
                 ", over a chat that waited" if self.forced else "")
        self._start_beat()
        return True

    def set_idle(self, idle: bool) -> None:
        """Tell the router whether the holder is between jobs (idle leases may be reclaimed)."""
        if not self.lease_id:
            return
        try:
            self._call("POST", f"/router/lease/{self.lease_id}/idle", {"idle": bool(idle)})
        except (urllib.error.URLError, OSError):
            pass

    def set_pausable(self, ok: bool) -> None:
        """Tell the router whether the job may be paused now (pausable leases only)."""
        if not self.pausable:
            return
        self._pause_ok = bool(ok)
        if not self.lease_id:
            return
        try:
            self._call("POST", f"/router/lease/{self.lease_id}/pausable", {"pausable": bool(ok)})
        except (urllib.error.URLError, OSError):
            pass

    def _heartbeat(self) -> None:
        if self.pausable:
            # Wait on the router instead of sleeping, so a pause request arrives at once. A
            # reply that came back early without one (an older router answers at once) waits
            # out the heartbeat interval, so this never spins.
            while not self._stop.is_set():
                began = time.monotonic()
                try:
                    asked = self._beat_once(wait_s=WAIT_S)
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s: lease heartbeat: %r", self.name, exc)
                    asked = False
                spent = time.monotonic() - began
                pause = 2.0 if asked else (self.heartbeat_s - spent if spent < WAIT_S - 5 else 0.0)
                if pause > 0 and self._stop.wait(pause):
                    return
            return
        while not self._stop.wait(self.heartbeat_s):
            try:
                self._beat_once()
            except Exception as exc:  # noqa: BLE001 — one bad reply must not end the beat
                log.warning("%s: lease heartbeat: %r", self.name, exc)

    def _beat_once(self, wait_s: float = 0.0) -> bool:
        """One poll. True if the router asked for the memory back (and the callback ran)."""
        try:
            if not self.lease_id:            # running without: register as held once it can
                raise urllib.error.HTTPError("", 404, "no lease yet", None, None)
            if wait_s > 0:
                info = self._call("GET", f"/router/lease/{self.lease_id}?wait={wait_s:g}&reclaim=1",
                                  timeout=wait_s + 10)
            else:
                info = self._call("GET", f"/router/lease/{self.lease_id}")
            if info.get("release_requested") and callable(self.on_release_request):
                try:
                    self.on_release_request()
                except Exception:  # noqa: BLE001 — a failing callback must not kill the beat
                    log.exception("%s: release callback failed", self.name)
                return True
            return False
        except urllib.error.HTTPError as exc:
            if exc.code != 404 or self._stop.is_set():   # released meanwhile: nothing to keep
                return False
            # router restarted (or we ran without): register as held
            try:
                info = self._call("POST", "/router/lease",
                                  {"name": self.name, "gb": self.gb, "held": True,
                                   "pausable": self._pause_ok,
                                   "client": f"{self.name}-service"})
            except (urllib.error.URLError, OSError):
                return False
            with self._lk:
                if not self._stop.is_set():
                    self.lease_id = info.get("lease_id")
                    return False
            # released meanwhile: give back what was just registered
            if info.get("lease_id"):
                try:
                    self._call("DELETE", f"/router/lease/{info['lease_id']}")
                except (urllib.error.URLError, OSError):
                    pass
            return False
        except (urllib.error.URLError, OSError):
            return False

    def release(self) -> None:
        """Never raises: the caller unlocks the MLX lock right after (review Q2)."""
        with self._lk:
            self._stop.set()
            lid, self.lease_id = self.lease_id, None
        if lid:
            try:
                self._call("DELETE", f"/router/lease/{lid}")
            except Exception as exc:  # noqa: BLE001 — the router frees it after LEASE_TTL_S
                log.warning("%s: could not release the lease (%r)", self.name, exc)


def wait_flock(path, timeout_s: float, label: str = ""):
    """The host-wide MLX lock: a blocking flock in a helper thread, so a waiting service is
    woken the moment the lock is released. Polling every 30 s let a busy service (a video
    backlog) re-take it seconds later, so an image or 3D job could wait hours and time out
    (audit 2026-12-11, M12). Returns the open file holding the lock, or None after timeout_s
    (the helper then releases it as soon as it gets it)."""
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        pass
    log.info("%s: waiting for the MLX lock", label)
    got, guard, state = threading.Event(), threading.Lock(), {"abandoned": False}

    def take() -> None:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError:
            return
        with guard:
            if not state["abandoned"]:
                got.set()
                return
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()

    threading.Thread(target=take, daemon=True, name="mlx-lock-wait").start()
    if got.wait(timeout_s):
        return fh
    with guard:
        if got.is_set():
            return fh
        state["abandoned"] = True
    return None
