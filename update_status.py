#!/usr/bin/env python3
"""
Refresh the website status.json with live router status.

Reads the admin key from ~/.local_ai/router.key, polls the router's
/router/status endpoint, and writes the payload to
repos/timeshare-website/status.json so the static status page can
show it without ever needing an API key in the browser.

Run from launchd once a minute (see launchd/com.anlanglu.local-ai-status-refresh.plist).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_ai_access import capability_class  # noqa: E402  (same rules as the router)

HOME = Path(os.path.expanduser("~"))
KEY_FILE = HOME / ".local_ai" / "router.key"
ROUTER = "http://127.0.0.1:8100/router/status"
OUT = HOME / "repos/timeshare-website/status.json"


def conf_base_gb(key: str) -> float | None:
    """BASE_GB from model-config/<key>.conf: the benchmarked resident size
    under load. The router's live figure is 0 while a model is unloaded."""
    try:
        for line in (Path(__file__).resolve().parent / "model-config" / f"{key}.conf").read_text().splitlines():
            if line.startswith("BASE_GB="):
                return float(line.split("=", 1)[1].split("#")[0].strip().strip('"'))
    except (OSError, ValueError):
        pass
    return None


def fetch_status() -> dict:
    key = KEY_FILE.read_text().strip()
    req = urllib.request.Request(ROUTER, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


# Media job services shown next to the chat models: port, health URL.
# comfy is the ComfyUI MCP wrapper (local-ai-comfy-mcp.py), which serves
# /health and /v1/queue from the kit's job registry on the same port.
# The image service (8006) was retired on 2026-12-19: pictures come from ComfyUI.
MEDIA = {
    "video": 8005,
    "3d": 8009,
    "comfy": 8200,
    "studio": 8204,    # local-ai-studio.py: speech, sound, music, text in images, video (lease "studio" per step)
}


def fetch_jobs(port: int) -> list[dict]:
    """Running + queued jobs of a media service, owners shown as initials.

    Uses the admin key (the services only name job owners to the admin), and
    publishes initials only, like the chat queue. Workflow names (ComfyUI)
    are not published: the page shows "ComfyUI workflow" as the model.
    """
    try:
        key = KEY_FILE.read_text().strip()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/queue",
                                     headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            jobs = json.loads(resp.read()).get("jobs") or []
    except Exception:  # noqa: BLE001 — older service or offline: no job list
        return []
    return [{"status": j.get("status"), "client": abbreviate(j.get("key") or ""),
             "age_s": j.get("age_s", 0),
             "wait_s": j.get("wait_s"), "run_s": j.get("run_s")}
            for j in jobs][:20]


TASKS_QUEUE = "http://127.0.0.1:8202/v1/agent/queue"


def fetch_agents() -> list[dict]:
    """Agent tasks not finished yet (running, then the queue in order), from the task server's
    admin-only list. Owners are published as initials, like the chat queue; nothing else about a
    task is (no prompt, no id). `delegated`: another AI handed it over (MCP), and it waits in the
    background behind people's chats; otherwise a person's own Tools reply."""
    try:
        key = KEY_FILE.read_text().strip()
        req = urllib.request.Request(TASKS_QUEUE, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            jobs = json.loads(resp.read()).get("jobs") or []
    except Exception:  # noqa: BLE001 — an older task server, or it is down: no list
        return []
    return [{"status": j.get("status"), "client": abbreviate(j.get("key") or ""),
             "delegated": bool(j.get("delegated")), "model": j.get("model") or "",
             "position": j.get("position") or 0, "age_s": j.get("age_s", 0),
             "wait_s": j.get("wait_s"), "run_s": j.get("run_s")}
            for j in jobs][:60]


def fetch_media(leases: list[dict]) -> dict:
    """Snapshot of the media services for the status page.

    Combines each service's open /health with the router's memory leases
    (name, GB reserved, queued or granted). No keys or job ids are published.
    comfy has no lease (it runs inside ComfyUI's own memory), so it simply
    never matches one.
    """
    by_name = {}
    for lease in leases or []:
        by_name.setdefault(lease.get("name"), lease)
    out = {}
    for name, port in MEDIA.items():
        entry = {"port": port, "state": "offline", "queue": 0, "reserved_gb": 0.0}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                h = json.loads(resp.read())
            entry["queue"] = int(h.get("queue") or 0)
            if h.get("ready") is False:
                entry["state"] = "not set up"
            elif h.get("running") and h.get("weights") == "downloading":
                entry["state"] = "downloading weights"
            elif h.get("running"):
                entry["state"] = "generating"
            elif entry["queue"]:
                entry["state"] = "queued"
            else:
                entry["state"] = "idle"
        except Exception:  # noqa: BLE001
            pass
        entry["jobs"] = fetch_jobs(port)
        lease = by_name.get(name)
        if lease:
            if lease.get("status") == "granted":
                entry["reserved_gb"] = lease.get("gb", 0.0)
                entry["held_s"] = lease.get("held_s", 0)
                # image/video/3D: the lease is held only while a job runs, so its age is the
                # run time and the rest of the job's age was waiting (queue + memory). ComfyUI
                # keeps its lease between jobs and reports wait_s/run_s itself.
                for j in entry["jobs"]:
                    if j["status"] == "running" and j.get("run_s") is None and name != "comfy":
                        j["run_s"] = min(entry["held_s"], j["age_s"])
                        j["wait_s"] = max(0, j["age_s"] - j["run_s"])
            elif entry["state"] in ("idle", "queued", "generating"):
                entry["state"] = "waiting for memory"
        out[name] = entry
    return out


def fetch_host_work(leases: list[dict]) -> list[dict]:
    """Other memory leases than the media services': a benchmark (benchmark/driver.py, lease
    "benchmark") or other work on the host itself. It keeps chats and media jobs waiting while it
    holds the memory, so the page shows it too (owner, 2026-12-14: "that would be cool to see in
    the live status"): its kind, size and age only."""
    out = []
    for lease in leases or []:
        name = str(lease.get("name") or "")
        if not name or name in MEDIA:
            continue
        out.append({"name": name[:40], "gb": round(float(lease.get("gb") or 0), 1),
                    "status": "running" if lease.get("status") == "granted" else "queued",
                    "age_s": int(lease.get("held_s") or 0)})
    return out


def abbreviate(name: str) -> str:
    """Show users as initials on the public page."""
    if not name:
        return "?"
    # Same initials as the Usage tab (generate_dashboard.make_aliases): brackets and
    # dashes split words, so "Ann Lee (laptop)" is "AL", never "A(".
    parts = [p for p in name.replace("-", " ").replace("(", " ").replace(")", " ").split() if p]
    return "".join(p[0].upper() for p in parts)[:2] or "?"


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
        leases = status.pop("leases", [])
        status["media"] = fetch_media(leases)
        status["host_work"] = fetch_host_work(leases)
        status["agents"] = fetch_agents()
        # conversation ids are private (and were enough to stall someone's chat): never public
        # (audit M6); the page shows no sessions
        status.pop("sessions", None)
        # Access class per model / service (public: who may use it, not who has it).
        for key, m in status.get("models", {}).items():
            m["access"] = capability_class(key)
            m["need_gb"] = conf_base_gb(key)
        for key, m in status["media"].items():
            m["access"] = capability_class(key)
        payload = {"ok": True, "updated_at": datetime.now(timezone.utc).isoformat(),
                   **status}
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(OUT)
    print(f"wrote {OUT} ok={payload.get('ok')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
