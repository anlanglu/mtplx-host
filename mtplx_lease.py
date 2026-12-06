"""Memory lease client shared by the host's job services (image, video, 3D).

The router owns the host's memory budget. Before a heavy MLX/Metal job
starts, the service asks the router for a lease; the router evicts idle chat
models to make room and keeps chat requests from taking that memory while the
job runs. The lease is kept alive by polling and freed on release (or after
LEASE_TTL_S in the router if this process dies).

Failure policy: if the router cannot be reached the job runs anyway (the
host-wide file lock still serialises generation jobs), so a router outage
never blocks media generation.

    lease = MemoryLease("video", 85)
    if not lease.acquire():          # waited too long for memory
        ...fail the job...
    try:
        run_job()
    finally:
        lease.release()
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("mtplx-lease")

ROUTER_URL = "http://127.0.0.1:8100"
ADMIN_KEY_FILE = Path.home() / ".mtplx" / "router.key"
POLL_S = 3.0
HEARTBEAT_S = 20.0


class MemoryLease:
    def __init__(self, name: str, gb: float, router_url: str = ROUTER_URL,
                 wait_timeout_s: float = 3600.0, heartbeat_s: float = HEARTBEAT_S) -> None:
        self.name = name
        self.gb = gb
        self.heartbeat_s = heartbeat_s
        # Called (in the heartbeat thread) when the router asks an IDLE lease to hand its memory
        # back because something else is waiting. The callback should free the memory and then
        # call release(). Only leases that called set_idle(True) are ever asked.
        self.on_release_request = None
        self.url = router_url.rstrip("/")
        self.wait_timeout_s = wait_timeout_s
        self.lease_id: str | None = None
        self._stop = threading.Event()
        self._beat: threading.Thread | None = None

    # -- router calls ------------------------------------------------------

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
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
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read() or b"{}")

    # -- public ------------------------------------------------------------

    def acquire(self) -> bool:
        """Block until the router grants the memory. False = timed out."""
        try:
            info = self._call("POST", "/router/lease",
                              {"name": self.name, "gb": self.gb,
                               "client": f"{self.name}-service"})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("%s: router lease unavailable (%s); running without",
                        self.name, exc)
            return True
        self.lease_id = info.get("lease_id")
        waited = 0.0
        while info.get("status") != "granted":
            if waited >= self.wait_timeout_s:
                self.release()
                return False
            self._stop.wait(POLL_S)
            waited += POLL_S
            try:
                info = self._call("GET", f"/router/lease/{self.lease_id}")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:      # router restarted while we queued
                    return self.acquire()
                log.warning("%s: lease poll failed: %s", self.name, exc)
            except (urllib.error.URLError, OSError) as exc:
                log.warning("%s: router unreachable (%s); running without",
                            self.name, exc)
                self.lease_id = None
                return True
        log.info("%s: memory lease granted (%.0f GB)", self.name, self.gb)
        self._beat = threading.Thread(target=self._heartbeat, daemon=True,
                                      name=f"lease-{self.name}")
        self._beat.start()
        return True

    def set_idle(self, idle: bool) -> None:
        """Tell the router whether the holder is between jobs (idle leases may be reclaimed)."""
        if not self.lease_id:
            return
        try:
            self._call("POST", f"/router/lease/{self.lease_id}/idle", {"idle": bool(idle)})
        except (urllib.error.URLError, OSError, ValueError):
            pass

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.heartbeat_s):
            try:
                info = self._call("GET", f"/router/lease/{self.lease_id}")
                if info.get("release_requested") and callable(self.on_release_request):
                    try:
                        self.on_release_request()
                    except Exception:  # noqa: BLE001 — a failing callback must not kill the beat
                        log.exception("%s: release callback failed", self.name)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:      # router restarted: re-register as held
                    try:
                        info = self._call(
                            "POST", "/router/lease",
                            {"name": self.name, "gb": self.gb, "held": True,
                             "client": f"{self.name}-service"})
                        self.lease_id = info.get("lease_id")
                    except (urllib.error.URLError, OSError, ValueError):
                        pass
            except (urllib.error.URLError, OSError):
                pass

    def release(self) -> None:
        self._stop.set()
        if self.lease_id:
            try:
                self._call("DELETE", f"/router/lease/{self.lease_id}")
            except (urllib.error.URLError, OSError):
                pass
            self.lease_id = None
