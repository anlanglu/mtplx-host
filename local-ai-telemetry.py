#!/usr/bin/env python3
"""Host telemetry: CPU, GPU, RAM, swap, pressure and per-model memory.

    local-ai-telemetry.py run            # sampler loop (launchd keeps it alive)
    local-ai-telemetry.py report [DAYS]  # text summary for capacity planning

One JSON line per sample is appended to ~/.local_ai/logs/host-metrics.jsonl.
A `{"type": "meta"}` line with the hardware description is written at start
and once a day, so a log from an older machine stays interpretable after a
migration. Stdlib only; macOS only. No sudo needed (so no power/temperature
readings: those need `powermetrics`).

What a sample holds (GB unless noted):
  cpu         user/sys/idle % since the previous sample, load averages
  gpu         device/renderer/tiler utilisation %, GPU-allocated memory
  mem         free/active/inactive/wired/compressed, "used" the way Activity
              Monitor counts it, memory-pressure level, swap used,
              page-in/out and swap-in/out rates per second
  procs       phys_footprint and CPU % of every model/service listener
  router      reserved GB, budget, active/queued requests, leases
  top_rss     biggest processes that are NOT part of the stack
The sampler speeds up (FAST_S) while the router has active requests, so
prefill peaks are not missed.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
LOG = HOME / ".local_ai" / "logs" / "host-metrics.jsonl"
KEY_FILE = HOME / ".local_ai" / "router.key"
CONF_DIR = Path(__file__).resolve().parent / "model-config"
ROUTER = "http://127.0.0.1:8100/router/status"
SLOW_S, FAST_S = 15.0, 5.0
ROTATE_BYTES = 64 * 1024 * 1024
KEEP = 4
EXTRA_PORTS = {"video": 8005, "3d": 8009, "router": 8100}   # image (8006) retired 2026-12-19
PATH = f"{HOME}/.local_ai/bin:/opt/homebrew/bin:/usr/bin:/usr/sbin:/bin:/sbin"
GB = 1e9


def sh(cmd: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "PATH": PATH}).stdout
    except Exception:  # noqa: BLE001
        return ""


# ── CPU ticks via host_statistics (no subprocess, accurate deltas) ──────────

try:
    _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    _libc.mach_host_self.restype = ctypes.c_uint
    _libc.host_statistics.argtypes = [ctypes.c_uint, ctypes.c_int,
                                      ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
except Exception:  # noqa: BLE001
    _libc = None


def cpu_ticks() -> tuple[int, int, int, int] | None:
    if _libc is None:
        return None
    arr = (ctypes.c_uint * 4)()
    n = ctypes.c_uint(4)
    if _libc.host_statistics(_libc.mach_host_self(), 3, arr, ctypes.byref(n)) != 0:
        return None
    return tuple(int(x) for x in arr)  # user, system, idle, nice


def cpu_pct(prev, cur) -> dict | None:
    if not prev or not cur:
        return None
    d = [(c - p) % (1 << 32) for p, c in zip(prev, cur)]
    tot = sum(d) or 1
    return {"user": round(100 * (d[0] + d[3]) / tot, 1),
            "sys": round(100 * d[1] / tot, 1),
            "idle": round(100 * d[2] / tot, 1)}


# ── memory, GPU, thermal ────────────────────────────────────────────────────

def vm_counters() -> dict:
    out = sh(["vm_stat"])
    ps = int(re.search(r"page size of (\d+)", out).group(1)) if "page size" in out else 16384
    vals = {}
    for line in out.splitlines():
        m = re.match(r'"?([^":]+)"?:\s+(\d+)\.', line)
        if m:
            vals[m.group(1).strip()] = int(m.group(2))
    return {"ps": ps, **vals}


def sysctl(name: str) -> str:
    return sh(["sysctl", "-n", name]).strip()


def mem_sample(prev: dict | None, dt: float) -> tuple[dict, dict]:
    v = vm_counters()
    ps = v["ps"]
    g = lambda k: v.get(k, 0) * ps / GB  # noqa: E731
    swap = re.search(r"used = ([0-9.]+)M", sysctl("vm.swapusage"))
    out = {
        "free": round(g("Pages free"), 2),
        "active": round(g("Pages active"), 2),
        "inactive": round(g("Pages inactive"), 2),
        "wired": round(g("Pages wired down"), 2),
        "compressed": round(g("Pages occupied by compressor"), 2),
        "file_cache": round(g("File-backed pages"), 2),
        # Activity Monitor "Memory Used": app (anonymous) + wired + compressed
        "used": round(g("Anonymous pages") + g("Pages wired down")
                      + g("Pages occupied by compressor"), 2),
        "pressure": int(sysctl("kern.memorystatus_vm_pressure_level") or 0),
        "avail_pct": int(sysctl("kern.memorystatus_level") or 0),
        "swap_used": round(float(swap.group(1)) / 1024, 2) if swap else 0.0,
    }
    if prev and dt > 0:
        for name, key in (("Pageouts", "pageout_s"), ("Swapouts", "swapout_s"),
                          ("Swapins", "swapin_s"), ("Pageins", "pagein_s")):
            if name in v and name in prev:
                out[key] = round(max(0, v[name] - prev[name]) / dt, 1)
    return out, v


def gpu_sample() -> dict:
    out = sh(["ioreg", "-r", "-d", "1", "-c", "AGXAccelerator"])
    m = re.search(r'"PerformanceStatistics" = \{(.*?)\}', out, re.S)
    if not m:
        return {}
    stats = dict(re.findall(r'"([^"]+)"=(\d+)', m.group(1)))
    n = lambda k: int(stats.get(k, 0))  # noqa: E731
    return {"device": n("Device Utilization %"), "renderer": n("Renderer Utilization %"),
            "tiler": n("Tiler Utilization %"),
            "alloc": round(n("Alloc system memory") / GB, 2),
            "in_use": round(n("In use system memory") / GB, 2)}


def thermal() -> dict:
    out = sh(["pmset", "-g", "therm"])
    d = {}
    for k in ("CPU_Speed_Limit", "CPU_Scheduler_Limit", "CPU_Available_CPUs"):
        m = re.search(rf"{k}\s*=\s*(\d+)", out)
        if m:
            d[k.lower()] = int(m.group(1))
    return d


# ── processes ───────────────────────────────────────────────────────────────

def port_map() -> dict[str, int]:
    """name -> port for every chat model conf plus the media services."""
    ports = dict(EXTRA_PORTS)
    for conf in sorted(CONF_DIR.glob("*.conf")):
        text = conf.read_text()
        p = re.search(r"^PORT=(\d+)", text, re.M)
        if p:
            ports[conf.stem] = int(p.group(1))
    return ports


def listeners() -> dict[int, int]:
    """port -> pid for every TCP listener."""
    out = sh(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pn"], 15)
    res, pid = {}, 0
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            m = re.search(r":(\d+)$", line)
            if m:
                res.setdefault(int(m.group(1)), pid)
    return res


def footprint(pid: int) -> tuple[float, float]:
    out = sh(["footprint", "-p", str(pid), "-f", "bytes"], 20)
    a = re.search(r"phys_footprint:\s*(\d+) B", out)
    b = re.search(r"phys_footprint_peak:\s*(\d+) B", out)
    return (int(a.group(1)) / GB if a else 0.0, int(b.group(1)) / GB if b else 0.0)


def proc_samples(ports: dict[str, int]) -> dict:
    lis = listeners()
    pids = {name: lis[port] for name, port in ports.items() if port in lis}
    cpu = {}
    if pids:
        for line in sh(["ps", "-o", "pid=,%cpu=", "-p", ",".join(map(str, set(pids.values())))]).splitlines():
            f = line.split()
            if len(f) == 2:
                cpu[int(f[0])] = float(f[1])
    out = {}
    for name, pid in pids.items():
        fp, peak = footprint(pid)
        out[name] = {"pid": pid, "gb": round(fp, 2), "peak_gb": round(peak, 2),
                     "cpu": cpu.get(pid, 0.0)}
    return out


def top_rss(skip_pids: set[int], n: int = 4) -> list[dict]:
    out = []
    for line in sh(["ps", "-axo", "pid=,rss=,comm=", "-m"]).splitlines()[:40]:
        f = line.split(None, 2)
        if len(f) == 3 and int(f[0]) not in skip_pids:
            out.append({"proc": os.path.basename(f[2])[:40], "gb": round(int(f[1]) * 1024 / GB, 2)})
        if len(out) >= n:
            break
    return out


def router_sample() -> dict:
    try:
        key = KEY_FILE.read_text().strip()
        req = urllib.request.Request(ROUTER, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            st = json.load(r)
    except Exception:  # noqa: BLE001
        return {}
    return {
        "used_gb": st.get("used_gb"), "budget_gb": st.get("budget_gb"),
        "active": len(st.get("active") or []), "queued": len(st.get("queue") or []),
        "models": {k: v.get("status") for k, v in (st.get("models") or {}).items()
                   if v.get("status") != "stopped"},
        "leases": [{"name": l["name"], "gb": l["gb"], "status": l["status"]}
                   for l in st.get("leases") or []],
    }


# ── metadata ────────────────────────────────────────────────────────────────

def meta_record() -> dict:
    hw = sh(["system_profiler", "SPHardwareDataType"], 30)
    gpu = sh(["system_profiler", "SPDisplaysDataType"], 30)
    pick = lambda pat, txt: (re.search(pat, txt).group(1).strip() if re.search(pat, txt) else "")  # noqa: E731
    return {
        "type": "meta", "ts": time.time(),
        "chip": pick(r"Chip:\s*(.+)", hw) or sysctl("machdep.cpu.brand_string"),
        "model": pick(r"Model Identifier:\s*(.+)", hw),
        "cores_total": pick(r"Total Number of Cores:\s*(.+)", hw),
        "gpu_cores": pick(r"Total Number of Cores:\s*(\d+)", gpu),
        "ram_gb": round(int(sysctl("hw.memsize") or 0) / (1 << 30)),
        "macos": sysctl("kern.osproductversion"),
        "gpu_wired_limit_mb": int(sysctl("iogpu.wired_limit_mb") or 0),
        "swap_total_gb": round(float((re.search(r"total = ([0-9.]+)M", sysctl("vm.swapusage")) or [0, "0"])[1]) / 1024, 2),
        "disk_free_gb": round(shutil.disk_usage("/").free / GB),
        "sampler": {"slow_s": SLOW_S, "fast_s": FAST_S},
    }


# ── log handling ────────────────────────────────────────────────────────────

def append(rec: dict) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if LOG.exists() and LOG.stat().st_size > ROTATE_BYTES:
        for i in range(KEEP - 1, 0, -1):
            src = LOG.with_name(f"{LOG.name}.{i}")
            if src.exists():
                src.replace(LOG.with_name(f"{LOG.name}.{i + 1}"))
        LOG.replace(LOG.with_name(LOG.name + ".1"))
    with open(LOG, "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def run() -> int:
    ports = port_map()
    append(meta_record())
    last_meta = time.time()
    prev_cpu, prev_vm, prev_t = cpu_ticks(), None, time.time()
    interval = SLOW_S
    while True:
        time.sleep(interval)
        now = time.time()
        try:
            cur_cpu = cpu_ticks()
            mem, prev_vm = mem_sample(prev_vm, now - prev_t)
            procs = proc_samples(ports)
            rt = router_sample()
            rec = {
                "type": "sample", "ts": round(now, 1),
                "cpu": {**(cpu_pct(prev_cpu, cur_cpu) or {}),
                        "load": [round(x, 2) for x in os.getloadavg()]},
                "gpu": gpu_sample(), "mem": mem, "therm": thermal(),
                "procs": procs, "router": rt,
                "top_rss": top_rss({p["pid"] for p in procs.values()}),
                "disk_free": round(shutil.disk_usage("/").free / GB),
            }
            append(rec)
            prev_cpu, prev_t = cur_cpu, now
            interval = FAST_S if rt.get("active") else SLOW_S
            if now - last_meta > 86400:
                append(meta_record())
                last_meta = now
        except Exception as exc:  # noqa: BLE001 - never die; just log and go on
            print("sample failed:", exc, file=sys.stderr, flush=True)
            interval = SLOW_S


# ── report ──────────────────────────────────────────────────────────────────

def load_samples(days: float) -> tuple[list[dict], dict]:
    cutoff = time.time() - days * 86400
    files = sorted(LOG.parent.glob(LOG.name + "*"), reverse=True)
    samples, meta = [], {}
    for fp in files:
        for line in fp.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("type") == "meta":
                meta = r
            elif r.get("ts", 0) >= cutoff:
                samples.append(r)
    samples.sort(key=lambda r: r["ts"])
    return samples, meta


def pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q / 100 * len(xs)))]


def report(days: float = 7.0) -> int:
    s, meta = load_samples(days)
    if not s:
        print("no samples yet in", LOG)
        return 1
    span_h = (s[-1]["ts"] - s[0]["ts"]) / 3600
    print(f"{meta.get('chip','?')}  {meta.get('ram_gb','?')} GB RAM  "
          f"GPU wired limit {meta.get('gpu_wired_limit_mb') or 'default'} MB  "
          f"swap file {meta.get('swap_total_gb','?')} GB")
    print(f"{len(s)} samples over {span_h:.1f} h\n")

    def row(label, xs, unit=""):
        print(f"  {label:<26} p50 {pct(xs,50):7.1f}  p95 {pct(xs,95):7.1f}  "
              f"p99 {pct(xs,99):7.1f}  max {max(xs) if xs else 0:7.1f} {unit}")

    g = lambda path: [x for x in (_dig(r, path) for r in s) if isinstance(x, (int, float))]  # noqa: E731
    busy = [r for r in s if (r.get("router") or {}).get("active")]
    print("Memory")
    row("used (Activity Monitor)", g("mem.used"), "GB")
    row("wired", g("mem.wired"), "GB")
    row("compressed", g("mem.compressed"), "GB")
    row("GPU allocated", g("gpu.alloc"), "GB")
    row("swap used", g("mem.swap_used"), "GB")
    row("router reserved", g("router.used_gb"), "GB")
    print(f"  pressure>1 samples: {sum(1 for r in s if r['mem'].get('pressure', 1) > 1)}"
          f"   swapout>0 samples: {sum(1 for r in s if r['mem'].get('swapout_s', 0) > 0)}"
          f"   pageout>0 samples: {sum(1 for r in s if r['mem'].get('pageout_s', 0) > 0)}")
    print("\nCompute")
    row("CPU busy %", [100 - r["cpu"]["idle"] for r in s if "idle" in r.get("cpu", {})], "%")
    row("GPU device %", g("gpu.device"), "%")
    if busy:
        row("GPU device % (busy)", [_dig(r, "gpu.device") or 0 for r in busy], "%")
    throttled = sum(1 for r in s if (r.get("therm") or {}).get("cpu_speed_limit", 100) < 100)
    print(f"  thermally throttled samples: {throttled}")
    print(f"\nBusy {100*len(busy)/len(s):.1f}% of samples (requests in flight).")

    print("\nPer-process footprint (GB, while running)")
    names = sorted({n for r in s for n in (r.get("procs") or {})})
    for n in names:
        xs = [r["procs"][n]["gb"] for r in s if n in r.get("procs", {})]
        if xs:
            print(f"  {n:<12} resident {100*len(xs)/len(s):5.1f}% of time  "
                  f"p50 {pct(xs,50):5.1f}  max {max(xs):5.1f}")
    pk = max(g("mem.used") or [0])
    free = min(g("mem.free") or [0])
    ram = meta.get("ram_gb") or 0
    print("\nHeadroom")
    print(f"  peak memory used {pk:.1f} GB of {ram} GB; least free {free:.1f} GB; "
          f"peak router reservation {max(g('router.used_gb') or [0]):.1f} GB.")
    if ram and pk < ram - 16 and not any(r["mem"].get("pressure", 1) > 1 for r in s):
        print("  No pressure seen: the memory budget could be raised toward "
              f"{int(ram - 16)} GB if requests are queueing for memory.")
    return 0


def _dig(rec: dict, path: str):
    for k in path.split("."):
        rec = rec.get(k) if isinstance(rec, dict) else None
    return rec


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        sys.exit(run())
    if cmd == "report":
        sys.exit(report(float(sys.argv[2]) if len(sys.argv) > 2 else 7.0))
    print(__doc__)
    sys.exit(2)
