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
"""
import os
import sys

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

if __name__ == "__main__":
    server.mcp.run(transport="streamable-http")
