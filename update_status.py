#!/usr/bin/env python3
"""
Refresh the website status.json with live router status.

Reads the admin key from ~/.mtplx/router.key, polls the router's
/router/status endpoint, and writes the payload to
repos/timeshare-website/status.json so the static status page can
show it without ever needing an API key in the browser.

Run from launchd once a minute (see launchd/com.anlanglu.mtplx-status-refresh.plist).
"""

import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
KEY_FILE = HOME / ".mtplx" / "router.key"
ROUTER = "http://127.0.0.1:8100/router/status"
OUT = HOME / "repos/timeshare-website/status.json"


def fetch_status() -> dict:
    key = KEY_FILE.read_text().strip()
    req = urllib.request.Request(ROUTER, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def abbreviate(name: str) -> str:
    """Show users as initials on the public page."""
    if not name:
        return "?"
    parts = name.replace("-", " ").split()
    return "".join(p[0].upper() for p in parts)[:2]


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    try:
        status = fetch_status()
    except Exception as exc:  # noqa: BLE001 — always leave a readable file
        payload = {
            "ok": False,
            "error": f"could not reach router: {exc}",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    else:
        # Replace display names with initials before publishing.
        for item in status.get("queue", []):
            if item.get("client"):
                item["client"] = abbreviate(item["client"])
        for item in status.get("active", []):
            if item.get("client"):
                item["client"] = abbreviate(item["client"])
        payload = {"ok": True, "updated_at": datetime.now(timezone.utc).isoformat(),
                   **status}
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(OUT)
    print(f"wrote {OUT} ok={payload.get('ok')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
