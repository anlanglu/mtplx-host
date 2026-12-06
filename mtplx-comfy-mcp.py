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
"""
import os
import sys
import time

from starlette.responses import JSONResponse
from starlette.routing import Route

KIT = os.environ.get("COMFY_KIT_DIR", os.path.expanduser("~/.mtplx/comfyui-kit-v3"))
PORT = int(os.environ.get("COMFY_MCP_PORT", "8200"))

sys.path.insert(0, os.path.join(KIT, "comfyui-mcp"))
import server  # noqa: E402  — registers all kit tools at import time

settings = server.mcp.settings
settings.host = "127.0.0.1"
settings.port = PORT
settings.streamable_http_path = "/mcp"
# The funnel and tailnet deliver a non-localhost Host header; the SDK's
# DNS-rebinding guard would 421 it otherwise.
ts = getattr(settings, "transport_security", None)
if ts is not None:
    ts.allowed_hosts = list(ts.allowed_hosts) + [
        "mtplx-host.taild96075.ts.net", "*.ts.net", "169.254.12.162",
    ]
    ts.allowed_origins = list(ts.allowed_origins) + [
        "https://mtplx-host.taild96075.ts.net",
    ]


# --- Status-page routes: /health and /v1/queue -----------------------------

ACTIVE = server.ACTIVE  # ("queued", "starting_comfyui", "submitted", "running")


def _active_jobs() -> list[dict]:
    """The kit's in-flight jobs, in submission order, in /v1/queue shape."""
    with server.JOBS_LOCK:
        jobs = sorted((j for j in server.JOBS.values()
                       if j.get("status") in ACTIVE),
                      key=lambda j: j.get("t0", 0.0))
    return [{"status": "running" if j.get("status") == "running" else "queued",
             "workflow": j.get("workflow"),
             "age_s": int(time.time() - float(j.get("t0") or time.time()))}
            for j in jobs]


async def health_endpoint(_request):
    jobs = _active_jobs()
    return JSONResponse({"ready": True,
                         "running": any(j["status"] == "running" for j in jobs),
                         "queue": sum(1 for j in jobs if j["status"] != "running")})


async def queue_endpoint(_request):
    return JSONResponse({"jobs": _active_jobs()[:20]})


def build_app():
    """The MCP app with the status routes inserted ahead of the catch-all."""
    app = server.mcp.streamable_http_app()  # creates the session manager too
    app.routes.insert(0, Route("/v1/queue", queue_endpoint))
    app.routes.insert(0, Route("/health", health_endpoint))
    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(build_app(), host=settings.host, port=settings.port)
