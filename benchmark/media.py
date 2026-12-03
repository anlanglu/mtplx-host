#!/usr/bin/env python3
"""Benchmark the image, 3D and video job services: memory, time, lease size.

usage: media.py [image] [3d] [video] [--video-steps N] [--video-duration S]
       (default: image and 3d; video is slow, ask for it by name)

For each service this submits real jobs through its own HTTP API (admin key
from ~/.mtplx/router.key), samples the memory of the service's process tree
(the worker is a child process that loads the weights per job) and of the
whole machine while the job runs, and writes results/<host>/media-<name>.json:
wall time, peak footprint, how much the system's memory use rose, and the
LEASE_GB the service currently asks the router for, so fit.py can recommend a
lease size.

Do NOT run this while the router is serving people: each job takes a router
lease, which stops idle chat models to make room (exactly as in production).
The script refuses to start while chat requests are active.
"""
import base64, json, os, re, struct, subprocess, sys, threading, time, urllib.request, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import bench  # noqa: E402  (host_id, hardware, footprint helpers)

KEY = open(os.path.expanduser("~/.mtplx/router.key")).read().strip()
SERVICES = {"image": 8006, "3d": 8009, "video": 8005}


def http(method, url, body=None, raw=False, timeout=60):
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                 {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return data if raw else json.loads(data)


def tree_pids(root):
    """root pid and all its descendants."""
    out = bench.sh("ps -axo pid=,ppid=").stdout
    kids = {}
    for line in out.splitlines():
        p, pp = map(int, line.split())
        kids.setdefault(pp, []).append(p)
    seen, todo = set(), [root]
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


def gpu_alloc_gb():
    """Metal-allocated memory (ioreg), where mmap'd/wired model weights show up."""
    out = bench.sh("ioreg -r -d 1 -c AGXAccelerator").stdout
    m = re.search(r'"Alloc system memory"=(\d+)', out)
    return int(m.group(1)) / 1e9 if m else 0.0


def system_used_gb():
    out = bench.sh("vm_stat").stdout
    ps = int(re.search(r"page size of (\d+)", out).group(1))
    g = lambda k: int(re.search(rf"{k}:\s+(\d+)\.", out).group(1)) * ps / 1e9  # noqa: E731
    return g("Anonymous pages") + g("Pages wired down") + g("Pages occupied by compressor")


class Sampler(threading.Thread):
    def __init__(self, root_pid):
        super().__init__(daemon=True)
        self.root, self.stop_ev = root_pid, threading.Event()
        self.base = system_used_gb()
        self.tree_peak = self.sys_peak = self.gpu_peak = 0.0
        self.gpu_min = gpu_alloc_gb()
        self.lease = None

    def run(self):
        while not self.stop_ev.is_set():
            self.sys_peak = max(self.sys_peak, system_used_gb())
            g = gpu_alloc_gb()
            self.gpu_peak, self.gpu_min = max(self.gpu_peak, g), min(self.gpu_min, g)
            total = sum(bench.footprint_gb(p) for p in tree_pids(self.root))
            self.tree_peak = max(self.tree_peak, total)
            try:
                for l in http("GET", "http://127.0.0.1:8100/router/status", timeout=5).get("leases", []):
                    if l["status"] == "granted" and l["name"] != "benchmark":
                        self.lease = max(self.lease or 0, l["gb"])
            except Exception:
                pass
            self.stop_ev.wait(2.0)

    def finish(self):
        self.stop_ev.set(); self.join(15)
        return {"tree_peak_gb": round(self.tree_peak, 2),
                "system_rise_gb": round(max(0.0, self.sys_peak - self.base), 2),
                "gpu_alloc_peak_gb": round(self.gpu_peak, 2),
                "gpu_alloc_rise_gb": round(max(0.0, self.gpu_peak - self.gpu_min), 2),
                "router_lease_gb": self.lease}


def configured_lease(name):
    src = open(os.path.join(REPO, f"mtplx-{name}-service.py")).read()
    m = re.search(r"(?m)^LEASE_GB\s*=\s*(.+)$", src)
    lease = eval(m.group(1), {}) if m else None            # a float or a {pipeline: GB} dict
    mu = re.search(r"(?m)^LEASE_GB_UPSCALE\s*=\s*(.+)$", src)
    if mu and isinstance(lease, dict):  # upscale is a separate dict + label
        lease["upscale"] = eval(mu.group(1), {})
    return lease


def run_job(name, body, timeout_s):
    port = SERVICES[name]
    base = f"http://127.0.0.1:{port}"
    pid = bench.listener_pid(port)
    if not pid:
        return {"error": f"{name} service is not listening on {port}"}
    samp = Sampler(pid); samp.start()
    t0 = time.time()
    try:
        job = http("POST", base + "/v1/jobs", body)
        jid = job["job_id"]
        while time.time() - t0 < timeout_s:
            st = http("GET", f"{base}/v1/jobs/{jid}")
            if st.get("status") in ("done", "failed"):
                break
            time.sleep(3)
        else:
            st = {"status": "timeout"}
        res = {"status": st.get("status"), "wall_s": round(time.time() - t0, 1), "error": st.get("error")}
        if st.get("status") == "done":
            kind = {"image": "image", "3d": "model", "video": "video"}[name]
            res["_output"] = http("GET", f"{base}/v1/jobs/{jid}/{kind}", raw=True, timeout=300)
    except Exception as e:  # noqa: BLE001
        res = {"status": "error", "error": str(e)[:300], "wall_s": round(time.time() - t0, 1)}
    time.sleep(3)
    res.update(samp.finish())
    return res


def tiny_png(w=512, h=512):
    """Plain gradient PNG, used only if no image job output is available for 3D."""
    raw = b"".join(b"\x00" + b"".join(bytes((x * 255 // w, y * 255 // h, 128)) for x in range(w)) for y in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def main():
    args = sys.argv[1:]
    steps = int(args[args.index("--video-steps") + 1]) if "--video-steps" in args else 2
    dur = int(args[args.index("--video-duration") + 1]) if "--video-duration" in args else 2
    names = [a for a in args if a in SERVICES] or ["image", "3d"]

    try:
        st = http("GET", "http://127.0.0.1:8100/router/status", timeout=10)
        if st.get("active"):
            sys.exit("chat requests are active; run this when the host is idle")
    except Exception:
        pass
    out_dir = bench.OUT
    os.makedirs(out_dir, exist_ok=True)
    first_image = None
    for name in names:
        runs = []
        if name == "image":
            teapot = "a red ceramic teapot on a wooden table, studio light"
            # H3 streams its DiT (--dit-mode stream); Qwen is measured at its
            # default memory_mode (prefetch) and its hungriest (resident).
            cases = [("h3-512x512", {"prompt": teapot, "width": 512, "height": 512}, "h3"),
                     ("h3-1024x1024", {"prompt": teapot, "width": 1024, "height": 1024}, "h3"),
                     ("qwen-512x512", {"model": "qwen", "prompt": teapot, "width": 512, "height": 512}, "qwen"),
                     ("qwen-1024x1024", {"model": "qwen", "prompt": teapot, "width": 1024, "height": 1024}, "qwen"),
                     ("qwen-1024x1024-resident", {"model": "qwen", "prompt": teapot, "width": 1024, "height": 1024,
                                                  "memory_mode": "resident"}, "qwen")]
            # Upscale cases run last so they can feed the first generated
            # (1024²) image; a callable body is resolved when the case starts.
            cases += [
                ("upscale-2x", lambda: {"operation": "upscale", "scale": 2,
                                        "image_base64": base64.b64encode(first_image or tiny_png()).decode()}),
                ("upscale-4x", lambda: {"operation": "upscale", "scale": 4,
                                        "image_base64": base64.b64encode(first_image or tiny_png()).decode()}),
            ]
            timeout = 1800
        elif name == "3d":
            img = first_image or tiny_png()
            b64 = base64.b64encode(img).decode()
            cases = [("512", {"image_base64": b64, "pipeline_type": "512"}),
                     ("1024", {"image_base64": b64, "pipeline_type": "1024"}),
                     ("1024_cascade", {"image_base64": b64, "pipeline_type": "1024_cascade"})]
            timeout = 3600
        else:
            cases = [(f"{dur}s_{steps}steps", {"prompt": "a paper boat drifting on a pond", "duration": dur, "steps": steps})]
            timeout = 4 * 3600
        for label, body, *_ in cases:
            if callable(body):
                body = body()
            print(f"[{name}] {label} ...", flush=True)
            r = run_job(name, body, timeout)
            blob = r.pop("_output", None)
            if blob and name == "image" and first_image is None:
                first_image = blob
            r["case"] = label
            lease = configured_lease(name)
            if isinstance(lease, dict):
                key = label.split("-")[0] if name == "image" else label
                val = lease.get(key)
                if isinstance(val, dict):  # upscale: keyed by scale
                    val = val.get(int(label.split("-")[1][0]))
                r["configured_lease_gb"] = val
            else:
                r["configured_lease_gb"] = lease
            runs.append(r)
            print(f"[{name}] {r}", flush=True)
        json.dump({"service": name, "hardware": bench.HW, "finished": time.strftime("%F %T"), "runs": runs},
                  open(os.path.join(out_dir, f"media-{name}.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
