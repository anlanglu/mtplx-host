#!/usr/bin/env python3
"""Run Sean's 21 ComfyUI workflows against a local ComfyUI and record the numbers.

The Mac-side twin of `benchmark/media.py`, same shape: one job at a time,
fixed cases, wall time + memory per case, results JSON under
`benchmark/results/<host>/comfy-*.json`. What is being compared is the
HARDWARE: both machines run the identical workflow graphs (vendored from
comfyui-agent-kit-v2) with the identical prompts, seeds and sizes from
`cases.json`, so Sean's RTX 5090 box and this M5 Max host produce numbers
that differ only by system. `compare.py` joins the two result files.

Runs on macOS (host) and Windows (Sean's box — he has the kit and OpenCode;
this script is stdlib-only, Python 3.10+). It talks to ComfyUI's HTTP API
directly (default http://127.0.0.1:8188), the same API the comfyui MCP server
uses; no MCP, no extra packages.

usage:
  comfy_bench.py                 # all 21 cases, in cases.json order
  comfy_bench.py --only ltx_2_5  # one family or case name (comma-separated)
  comfy_bench.py --check         # ComfyUI up? graphs + fixtures present?
  comfy_bench.py --list          # the case table
  comfy_bench.py --resume        # keep finished cases from the previous run
  comfy_bench.py --repeat 2      # run every case twice: cold (first) + warm (second)
  comfy_bench.py --no-video      # skip the hours-long video families
  comfy_bench.py --base URL --out FILE --timeout S --force

Fairness rules (same spirit as media.py):
  - the host's router must be idle (no active requests, empty queue, no
    leases) unless --force; Sean's machine has no router, so the guard
    skips itself when port 8100 does not answer;
  - on the host the run goes through the router's memory budget: it holds a
    router lease while ComfyUI works (the same MemoryLease the kit's MCP takes
    for friends' jobs), sized per family from this host's earlier measured
    peaks, so the router evicts chat models to make room and holds chat back
    while memory is short. At the end (and between families with
    --unload-between) ComfyUI is unloaded first, then the lease released;
  - ComfyUI's own queue must be empty before each case;
  - cases run grouped by family (cases.json order) so model swaps are
    minimal; the first case of each family is recorded `cold: true`
    (it pays the model load — compare warm numbers, or run --resume
    twice and keep the second run).
"""
import argparse, copy, glob, hashlib, json, os, platform, re, subprocess, sys
import threading, time, urllib.request, urllib.parse, uuid

SUITE = os.path.dirname(os.path.abspath(__file__))
try:   # the host's router lease client, at the repo root; Sean's package has none, so there it stays None
    sys.path.insert(0, os.path.normpath(os.path.join(SUITE, "..", "..")))
    from mtplx_lease import MemoryLease
except ImportError:
    MemoryLease = None
finally:
    sys.path.pop(0)
CASES = os.path.join(SUITE, "cases.json")
VIDEO_TYPES = ("t2v", "i2v")
SAVE_ADVANCED = ("SaveImageAdvanced", "SaveVideo", "SaveAudioAdvanced")


# ------------------------------------------------------------------ helpers
def http(base, method, path, body=None, headers=None, timeout=60, resp_raw=False):
    url = base + path
    if body is None:
        data = None
    elif isinstance(body, bytes):
        data = body  # pre-encoded request body (multipart upload)
    else:
        data = json.dumps(body).encode()
    hdr = {"Content-Type": "application/json"}
    hdr.update(headers or {})
    req = urllib.request.Request(url, data, hdr, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = r.read()
    return out if resp_raw else json.loads(out)


def sh(cmd, timeout=60):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)


def nvsmi(query):
    """First line of `nvidia-smi --query-gpu=<query>`; '' when there is no NVIDIA GPU. No shell,
    so the same call works in cmd.exe/PowerShell and zsh."""
    try:
        r = subprocess.run(["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.splitlines()[0].strip() if r.returncode == 0 and r.stdout.strip() else ""


def sysctl(name):
    return sh(f"sysctl -n {name} 2>/dev/null").stdout.strip()


def hwinfo():
    """{chip, ram_gb} — the same shape as the rest of the benchmark results."""
    if platform.system() == "Darwin":
        chip = sysctl("machdep.cpu.brand_string") or "Apple Silicon"
        ram = int(sysctl("hw.memsize") or 0)
        return {"chip": chip, "ram_gb": round(ram / 2**30)}
    chip = ""
    chip = nvsmi("name")
    if not chip:
        chip = platform.processor() or platform.machine() or "pc"
    ram = 0
    try:  # Windows: GlobalMemoryStatusEx via ctypes; macOS: sysctl
        import ctypes
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX(); st.dwLength = ctypes.sizeof(st)
        ctypes.windll.psapi.GlobalMemoryStatusEx(ctypes.byref(st))
        ram = st.ullTotalPhys
    except Exception:
        ram = int(sysctl("hw.memsize") or 0)
    return {"chip": chip, "ram_gb": round(ram / 2**30) if ram else 0}


def host_id(hw):
    """M5Max-128GB / RTX5090-64GB — same convention as bench.host_id."""
    chip = re.sub(r"(?i)^apple |^nvidia geforce ", "", hw.get("chip") or "unknown")
    chip = "".join(c for c in chip if c.isalnum())
    return f"{chip}-{hw.get('ram_gb')}GB"


def listener_pid(port):
    if platform.system() == "Darwin":
        out = sh(f"lsof -tiTCP:{port} -sTCP:LISTEN | head -1").stdout.strip()
        return int(out) if out else 0
    out = sh(f'netstat -aon | findstr ":{port}" | findstr LISTENING').stdout
    for line in out.splitlines():
        parts = line.split()
        if parts:
            return int(parts[-1])
    return 0


def tree_pids(root):
    out = sh("ps -axo pid=,ppid=" if platform.system() == "Darwin"
             else "wmic process get processid,parentprocessid /format:csv").stdout
    kids = {}
    for line in out.splitlines():
        try:
            if platform.system() == "Darwin":
                p, pp = map(int, line.split())
            else:  # csv: Node,CommandLine,...,ParentProcessId,ProcessId -> last two are messy; use tasklist fallback
                parts = [x.strip() for x in line.split(",")]
                if len(parts) < 3 or not parts[-1].isdigit():
                    continue
                p, pp = int(parts[-1]), int(parts[-2])
        except ValueError:
            continue
        kids.setdefault(pp, []).append(p)
    seen, todo = set(), [root]
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


class MemSampler(threading.Thread):
    """Peak memory while a case runs. macOS: vm_stat + ioreg + footprint (as
    media.py). Windows: nvidia-smi VRAM + GlobalMemoryStatusEx; per-process
    footprint is macOS-only and stays null."""

    def __init__(self, port):
        super().__init__(daemon=True)
        self.port, self.stop_ev = port, threading.Event()
        self.macos = platform.system() == "Darwin"
        self.pid = listener_pid(port) if self.macos else 0
        self.base = self._sys_gb()
        self.sys_peak = self.tree_peak = self.gpu_peak = 0.0
        self.gpu_min = self._gpu_gb()

    def _sys_gb(self):
        if self.macos:
            out = sh("vm_stat").stdout
            m = re.search(r"page size of (\d+)", out)
            if not m:
                return 0.0
            ps = int(m.group(1))
            g = lambda k: int(re.search(rf"{k}:\s+(\d+)\.", out).group(1)) * ps / 1e9  # noqa: E731
            return g("Anonymous pages") + g("Pages wired down") + g("Pages occupied by compressor")
        try:
            import ctypes
            class MSX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = MSX(); st.dwLength = ctypes.sizeof(st)
            ctypes.windll.psapi.GlobalMemoryStatusEx(ctypes.byref(st))
            return (st.ullTotalPhys - st.ullAvailPhys) / 1e9
        except Exception:
            return 0.0

    def _gpu_gb(self):
        if self.macos:
            out = sh("ioreg -r -d 1 -c AGXAccelerator").stdout
            m = re.search(r'"Alloc system memory"=(\d+)', out)
            return int(m.group(1)) / 1e9 if m else 0.0
        try:
            return float(nvsmi("memory.used")) / 1024
        except ValueError:
            return 0.0

    def run(self):
        while not self.stop_ev.is_set():
            self.sys_peak = max(self.sys_peak, self._sys_gb())
            g = self._gpu_gb()
            self.gpu_peak, self.gpu_min = max(self.gpu_peak, g), min(self.gpu_min, g)
            if self.macos and self.pid:
                total = 0.0
                for p in tree_pids(self.pid):
                    out = sh(f"footprint -p {p} -f bytes", 30).stdout
                    m = re.search(r"phys_footprint:\s*([0-9]+) B", out)
                    total += int(m.group(1)) / 1e9 if m else 0.0
                self.tree_peak = max(self.tree_peak, total)
            self.stop_ev.wait(2.0)

    def finish(self):
        self.stop_ev.set(); self.join(15)
        mem = {"sampler": "macos" if self.macos else "windows",
               "system_rise_gb": round(max(0.0, self.sys_peak - self.base), 2),
               "gpu_alloc_peak_gb": round(self.gpu_peak, 2),
               "vram_peak_gb": round(self.gpu_peak, 2) if not self.macos else None}
        if self.macos:
            mem["tree_peak_gb"] = round(self.tree_peak, 2)
        return mem


def chat_overlap(t0, t1, path=os.path.expanduser("~/.mtplx/logs/usage.jsonl")):
    """How many chat requests on this host's router overlapped [t0, t1], from its usage log
    (counts only; nothing else is read). None where there is no such log (Sean's box)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4_000_000))
            lines = fh.read().decode(errors="ignore").splitlines()[1:]
    except OSError:
        return None
    n = 0
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        s, e = d.get("request_start") or 0, d.get("response_end") or 0
        if d.get("status") == "done" and s and e and s < t1 and e > t0:
            n += 1
    return n


def wait_quiet(quiet_s=60, give_up_s=2700, own_lease=None):
    """Block until the router has been idle for quiet_s in a row (True), or give_up_s passed (False)."""
    t_end, quiet_since = time.time() + give_up_s, time.time()
    while time.time() < t_end:
        ok, _ = router_idle(own_lease)
        if ok is None:
            return True
        if ok is False:
            quiet_since = time.time()
        elif time.time() - quiet_since >= quiet_s:
            return True
        time.sleep(5)
    return False


def unload(base):
    """Unload models and reset ComfyUI's node cache (the same call the kit's unload_models makes)."""
    http(base, "POST", "/free", body={"unload_models": True, "free_memory": True}, timeout=60,
         resp_raw=True)   # ComfyUI answers 200 with an empty body
    time.sleep(5)


# ------------------------------------------------------- graph manipulation
def upload_image(base, path):
    """Same scheme as the kit's server.py: content-hashed name, overwrite."""
    data = open(path, "rb").read()
    ext = os.path.splitext(path)[1].lower()
    name = f"agent_{hashlib.sha256(data).hexdigest()[:32]}{ext}"
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
        f"Content-Type: image/{ext.lstrip('.') or 'octet-stream'}\r\n\r\n".encode(), data,
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'.encode(),
        f"--{boundary}--\r\n".encode(),
    ]
    res = http(base, "POST", "/upload/image", body=b"".join(parts),
               headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=120)
    sub = res.get("subfolder") or ""
    return (f"{sub}/{res['name']}" if sub else res["name"]), name


def apply_values(graph, case, values):
    """Replicates the kit server's apply_values: unlink optional image nodes
    that were not filled, then set every value at its registry targets."""
    g = copy.deepcopy(graph)
    targets = case["targets"]
    for pname in case.get("image_params", []):
        if pname in values:
            continue
        for t in targets.get(pname, []):
            gone = t["node"]
            g.pop(gone, None)
            for node in g.values():
                for k in [k for k, v in node["inputs"].items()
                          if isinstance(v, list) and len(v) == 2 and str(v[0]) == gone]:
                    del node["inputs"][k]
    for pname, val in values.items():
        for t in targets.get(pname, []):
            node = g.get(t["node"])
            if node is None:
                raise RuntimeError(f"case {case['name']}: node {t['node']} missing in graph")
            node["inputs"][t["input"]] = val
    return g


def _choices(spec):
    if spec[0] == "COMFY_DYNAMICCOMBO_V3":
        return [o["key"] for o in spec[1]["options"]]
    if isinstance(spec[0], list):
        return spec[0]
    if spec[0] == "COMBO" and len(spec) > 1:
        return spec[1].get("options", [])
    return None


def _expanded_widgets(inputs, values):
    result = {}

    def visit(fields, prefix=""):
        for section in ("required", "optional"):
            for name, spec in fields.get(section, {}).items():
                key = prefix + name
                result[key] = spec
                if spec[0] == "COMFY_DYNAMICCOMBO_V3":
                    selected = values.get(key, spec[1].get("default", spec[1]["options"][0]["key"]))
                    branch = next((o for o in spec[1]["options"] if o["key"] == selected), None)
                    if branch:
                        visit(branch["inputs"], key + ".")
    visit(inputs)
    return result


def fill_dynamic_defaults(base, graph, cache):
    """Kit runtime_controls.fill_dynamic_defaults: Save*Advanced nodes carry
    dotted composite widgets that must be filled from /object_info."""
    for node in graph.values():
        cls = node["class_type"]
        if cls not in SAVE_ADVANCED:
            continue
        if cls not in cache:
            cache[cls] = http(base, "GET", "/object_info/" + cls, timeout=30)[cls]["input"]
        values, expanded = node["inputs"], _expanded_widgets(cache[cls], node["inputs"])
        if cls == "SaveAudioAdvanced":
            for key, spec in expanded.items():
                allowed = _choices(spec)
                if "." in key and key in values and allowed is not None and values[key] not in allowed:
                    del values[key]
        for key, spec in expanded.items():
            if key not in values and "." in key:
                opts = spec[1] if len(spec) > 1 else {}
                value = opts.get("default")
                if value is None:
                    ch = _choices(spec)
                    if ch:
                        value = ch[0]
                if value is not None:
                    values[key] = value
        for key in list(values):
            if "." in key and key not in expanded:
                del values[key]
    return graph


def set_save_prefix(graph, label):
    for node in graph.values():
        if "filename_prefix" in node.get("inputs", {}):
            node["inputs"]["filename_prefix"] = "bench/" + label


def drop_zero_strength_loras(graph):
    """Sean's graphs ship placeholder LoraLoader nodes at strength 0.0 ("no-op
    by design") whose files are never in the kit's model tables — so on a
    machine without them the lora_name combo is empty and validation fails
    with "Value not in list". A strength-0 LoRA cannot change the sample, so
    rewire every consumer link through the loader (INPUT_TYPES order: model
    out = slot 0, clip out = slot 1) to the loader's own input link, and drop
    the dead nodes. Identical numerics with or without the files present."""
    dead = set()
    for nid, n in graph.items():
        if (n.get("class_type") == "LoraLoader"
                and n.get("inputs", {}).get("strength_model") == 0.0
                and n.get("inputs", {}).get("strength_clip") == 0.0):
            dead.add(nid)
    removed = set()
    for _ in range(10):  # a dead loader's input may itself be a dead loader
        if not dead:
            break
        for nid, loader in list(graph.items()):
            if nid not in dead or not isinstance(loader, dict):
                continue
            inlinks = [v for v in loader["inputs"].values()
                       if isinstance(v, list) and len(v) == 2]
            for other in graph.values():
                if not isinstance(other, dict):
                    continue
                for k, v in other["inputs"].items():
                    if isinstance(v, list) and len(v) == 2 and str(v[0]) == nid:
                        if v[1] < len(inlinks):
                            other["inputs"][k] = inlinks[v[1]]
            graph.pop(nid, None)
            removed.add(nid)
            dead.discard(nid)
    return removed


# ------------------------------------------------------------------- runner
def wait_queue_empty(base, timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        q = http(base, "GET", "/queue", timeout=10)
        if not q.get("queue_running") and not q.get("queue_pending"):
            return True
        time.sleep(3)
    return False


QUICK = ("qwen_2_1_quality_text_to_image", "minimax_h3_image_text_to_image_built_in_template",
         "flux_3_klein_text_to_image", "krea_2_turbo_text_to_image", "ming_image_0_2_design_text_to_image",
         "fibo_2_0_dev_text_to_image", "ideogram_v4_text_to_image", "flux_fill_explore_32_9_outpaint_preview")
MODEL_FOLDERS = ("diffusion_models", "unet", "text_encoders", "clip", "vae", "checkpoints", "loras")


def load_swaps(base):
    """--mac-weights: {kit file: Mac file} from mps_swaps.json, kept only where ComfyUI has the Mac file."""
    spec = json.load(open(os.path.join(SUITE, "mps_swaps.json")))["swaps"]
    have = set()
    for folder in MODEL_FOLDERS:
        try:
            have.update(http(base, "GET", "/models/" + folder, timeout=15) or [])
        except Exception:  # noqa: BLE001 — folder unknown to this ComfyUI
            pass
    return {old: new for old, new in spec.items() if new in have}, {old: new for old, new in spec.items() if new not in have}


def swap_weights(graph, swaps):
    """Point loader inputs at the Mac-native file (same model, bf16 instead of fp8/int8/w4a8/nvfp4)."""
    done = []
    for node in graph.values():
        for k, v in (node.get("inputs") or {}).items():
            if isinstance(v, str) and v in swaps:
                node["inputs"][k] = swaps[v]
                done.append(f"{v} -> {swaps[v]}")
    return sorted(set(done))


MODEL_EXT = (".safetensors", ".sft", ".pth", ".pt", ".ckpt", ".bin", ".gguf")


def comfy_model_files(base):
    """Basenames of every model file this ComfyUI can see, across all of its model folders."""
    try:
        folders = http(base, "GET", "/models", timeout=15) or list(MODEL_FOLDERS)
    except Exception:  # noqa: BLE001 — a ComfyUI without the folder list
        folders = list(MODEL_FOLDERS)
    have = set()
    for folder in folders:
        try:
            have.update(os.path.basename(f.replace("\\", "/"))
                        for f in http(base, "GET", "/models/" + folder, timeout=15) or [])
        except Exception:  # noqa: BLE001
            pass
    return have


def missing_models(cases, have, swaps=None):
    """{case: [model files its graph loads that this ComfyUI does not have]}, so a long run can say up
    front which cases will fail. Same graph preparation as run_case (values, strength-0 LoRAs, swaps)."""
    out = {}
    for case in cases:
        try:
            g = apply_values(json.load(open(os.path.join(SUITE, case["file"]))), case,
                             {**case["values"], **{p: "fixture.png" for p in case.get("images", {})}})
        except Exception as e:  # noqa: BLE001
            out[case["name"]] = [f"(graph not readable: {e})"]
            continue
        drop_zero_strength_loras(g)
        if swaps:
            swap_weights(g, swaps)
        need = {v for n in g.values() for v in (n.get("inputs") or {}).values()
                if isinstance(v, str) and v.lower().endswith(MODEL_EXT)}
        gone = sorted(v for v in need if os.path.basename(v.replace("\\", "/")) not in have)
        if gone:
            out[case["name"]] = gone
    return out


def report_missing_models(base, cases, swaps=None):
    gone = missing_models(cases, comfy_model_files(base), swaps)
    if not gone:
        print("model files: all present")
    else:
        print(f"model files missing, {len(gone)} case(s) will fail:")
        for name, files in gone.items():
            print(f"  {name}: {', '.join(files)}")
    return gone


def run_case(base, case, timeout_s, port, swaps=None):
    t0 = time.time()
    rec = {"case": case["name"], "family": case["family"], "job_type": case["job_type"],
           "seed": case.get("seed"), "values": case["values"], "images_used": {},
           "status": "error", "error": None, "outputs": []}
    graph_path = os.path.join(SUITE, case["file"])
    graph = json.load(open(graph_path))
    values = dict(case["values"])
    for pname, rel in case.get("images", {}).items():
        path = os.path.join(SUITE, rel)
        if not os.path.isfile(path):
            rec["error"] = f"fixture missing: {rel}"
            rec["wall_s"] = round(time.time() - t0, 1)
            return rec
        data = open(path, "rb").read()
        rec["images_used"][pname] = {"file": rel, "sha256_12": hashlib.sha256(data).hexdigest()[:12],
                                     "bytes": len(data)}
        values[pname], _ = upload_image(base, path)
    if not wait_queue_empty(base):
        rec["error"] = "ComfyUI queue never emptied"
        rec["wall_s"] = round(time.time() - t0, 1)
        return rec
    g = apply_values(graph, case, values)
    cache = {}
    try:
        g = fill_dynamic_defaults(base, g, cache)
    except Exception as e:  # noqa: BLE001 — object_info fetch failed; graph may still run
        rec.setdefault("notes", []).append(f"fill_dynamic_defaults: {e}")
    set_save_prefix(g, case["name"])
    if drop_zero_strength_loras(g):
        rec.setdefault("notes", []).append("dropped strength-0 LoraLoader placeholder(s)")
    if swaps:
        for s in swap_weights(g, swaps):
            rec.setdefault("notes", []).append("mac weights: " + s)
    samp = MemSampler(port)
    samp.start()
    try:
        res = http(base, "POST", "/prompt",
                   body={"prompt": g, "client_id": f"bench-{uuid.uuid4().hex[:8]}"},
                   # cold load + graph validation can outlast 120 s (first post-load case)
                   timeout=max(120, min(timeout_s, 900)))
        if res.get("node_errors"):
            raise RuntimeError("ComfyUI rejected the graph: " + json.dumps(res["node_errors"])[:1200])
        prompt_id = res["prompt_id"]
        rec["submit_s"] = round(time.time() - t0, 1)
        deadline = time.time() + timeout_s
        hist = {}
        while time.time() < deadline:
            try:
                hist = http(base, "GET", "/history/" + prompt_id, timeout=30)
            except OSError:   # ComfyUI can stall its HTTP thread for >30 s while loading a big model
                hist = {}
            if prompt_id in hist:
                break
            time.sleep(2)
        else:
            rec["status"] = "timeout"
            rec["error"] = f"gave up after {timeout_s}s"
            return rec
        h = hist[prompt_id]
        st = h.get("status", {})
        msgs = st.get("messages", [])
        ts = {m[0]: m[1].get("timestamp") for m in msgs
              if len(m) > 1 and isinstance(m[1], dict) and m[1].get("timestamp")}
        if ts.get("execution_start") and ts.get("execution_success"):
            # ComfyUI's own clock (ms): model load + sampling + decode, nothing else
            rec["exec_s"] = round((ts["execution_success"] - ts["execution_start"]) / 1000, 1)
        if st.get("status_str") == "error":
            err = ""
            for m in msgs:
                if m[0] == "execution_error":
                    err = f"{m[1].get('node_type')}: {m[1].get('exception_message', '')}"
            rec["error"] = (err or json.dumps(st))[:1200]
        elif any(m[0] == "execution_interrupted" for m in msgs):
            rec["status"] = "cancelled"
        else:
            rec["status"] = "done"
            for node_id, out in (h.get("outputs") or {}).items():
                for items in out.values():
                    if isinstance(items, list):
                        for it in items:
                            if isinstance(it, dict) and it.get("filename"):
                                sub = it.get("subfolder") or ""
                                rec["outputs"].append((sub + "/" if sub else "") + it["filename"])
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"[:1200]
    rec["wall_s"] = round(time.time() - t0, 1)
    overlap = chat_overlap(t0, time.time())
    if overlap is not None:
        rec["chat_overlap"] = overlap    # >0: shared the GPU with chat requests (see --retry-contended)
    time.sleep(2)
    rec["mem"] = samp.finish()
    return rec


def environment(base):
    """What the numbers were measured on: ComfyUI's own report (argv = launch flags, torch,
    python, devices) plus the GPU driver on NVIDIA boxes. Best effort, never fatal."""
    env = {"os": platform.platform(), "python": platform.python_version()}
    try:
        stats = http(base, "GET", "/system_stats", timeout=15)
        env["comfy_system"] = stats.get("system")
        env["comfy_devices"] = stats.get("devices")
    except Exception as e:  # noqa: BLE001
        env["comfy_system_error"] = str(e)[:200]
    smi = nvsmi("name,driver_version,memory.total,power.limit,clocks.max.sm")
    if smi:
        env["nvidia_smi"] = smi + "  (name, driver, MiB, power W, max SM MHz)"
    return env


def router_status(base_router="http://127.0.0.1:8100"):
    """The host router's /router/status (it needs the admin key like everywhere else); None when no
    router answers, as on Sean's machine."""
    headers = {}
    try:
        key = open(os.path.expanduser("~/.mtplx/router.key")).read().strip()
        if key:
            headers["Authorization"] = "Bearer " + key
    except OSError:
        pass
    try:
        req = urllib.request.Request(base_router + "/router/status", headers=headers)
        return json.loads(urllib.request.urlopen(req, timeout=5).read())
    except Exception:
        return None


def router_idle(own_lease=None):
    """(ok, why) — the host guard from media.py; None when no router answers. While the benchmark
    holds its own lease, that lease does not count, and neither do queued chat requests: they are
    waiting for the memory the lease holds, not using the GPU."""
    st = router_status()
    if st is None:
        return None, "no router on this machine"
    if st.get("active"):
        return False, f"{len(st['active'])} active request(s)"
    if st.get("queue") and not own_lease:
        return False, f"{len(st['queue'])} queued"
    others = [l for l in st.get("leases") or [] if l.get("id") != own_lease]
    if others:
        return False, f"{len(others)} lease(s)"
    return True, "idle"


LEASE_DEFAULT_GB = {"image": 32.0, "video": 64.0}   # the kit MCP's lease sizes for friends' jobs


def measured_peaks(results_dir, weights):
    """The largest ComfyUI tree peak (GB) this host measured per family in earlier runs with the same
    weights (results files written by this script)."""
    peak = {}
    for f in glob.glob(os.path.join(results_dir, "comfy-*.json")):
        try:
            d = json.load(open(f))
        except Exception:  # noqa: BLE001
            continue
        if (d.get("weights") or "kit (exact files)") != weights:
            continue
        for r in d.get("runs") or []:
            gb = (r.get("mem") or {}).get("tree_peak_gb")
            if r.get("status") == "done" and gb:
                peak[r["family"]] = max(peak.get(r["family"], 0.0), gb)
    return peak


class BenchLease:
    """Host only: run the benchmark through the router's memory budget. ComfyUI lives outside the
    router, so without a lease the router loads chat models into memory ComfyUI is using (and macOS
    compresses ComfyUI's models to fit them). With one, the router evicts idle chat models to make
    room and holds chat requests back while memory is short, as for friends' kit jobs. Does nothing
    where there is no router or no lease client (Sean's machine)."""

    def __init__(self, base, results_dir, weights):
        st = router_status() if MemoryLease else None
        self.on = st is not None
        self.base, self.budget = base, (st or {}).get("budget_gb")
        self.peaks = measured_peaks(results_dir, weights) if self.on else {}
        self.lease, self.gb = None, 0.0

    @property
    def id(self):
        return self.lease.lease_id if self.lease else None

    def size_for(self, case):
        """Measured family peak +10%, or the kit's default for the job type; at most the router budget."""
        if case["family"] in self.peaks:
            gb = self.peaks[case["family"]] * 1.1
        else:
            gb = LEASE_DEFAULT_GB["video" if case["job_type"].startswith(VIDEO_TYPES) else "image"]
        return round(min(gb, self.budget or gb))

    def hold(self, gb):
        """Hold at least gb, waiting for the router to grant it (it evicts idle chat models first)."""
        if not self.on or (self.lease and gb <= self.gb):
            return
        if self.lease:          # a bigger family next: re-lease at the new size (the models stay loaded)
            self.lease.release()
            self.lease, self.gb = None, 0.0
        print(f"  router lease: asking for {gb} GB", flush=True)
        lease = MemoryLease("comfy-bench", gb)
        if lease.acquire() and lease.lease_id:
            self.lease, self.gb = lease, gb
            print(f"  router lease: {gb} GB granted", flush=True)
        else:
            print("  router lease: not granted (router timed out or did not answer); running without", flush=True)

    def end(self):
        """Hand the memory back. The lease is only the router's bookkeeping and ComfyUI keeps its models
        until told, so unload ComfyUI first, then release. True if ComfyUI was unloaded."""
        if self.lease is None:
            return False
        ok = True
        try:
            unload(self.base)
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  (unload before releasing the lease failed: {e})", flush=True)
        self.lease.release()
        self.lease, self.gb = None, 0.0
        print("  router lease: released", flush=True)
        return ok


# --------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=os.environ.get("COMFY_BASE_URL", "http://127.0.0.1:8188"))
    ap.add_argument("--only", default="", help="family or case name(s), comma-separated")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--resume", action="store_true", help="keep finished cases from the previous run")
    ap.add_argument("--force", action="store_true", help="skip the router-idle guard")
    ap.add_argument("--timeout", type=int, default=0, help="per-case timeout seconds (default: 30 min image / 6 h video)")
    ap.add_argument("--out", default="")
    ap.add_argument("--repeat", type=int, default=1,
                    help="run each case N times in a row; run 1 is the cold/normal record, "
                         "later runs are stored under 'repeats' and summarised as warm_s")
    ap.add_argument("--no-video", action="store_true", help="skip the t2v/i2v cases (hours each on slow GPUs)")
    ap.add_argument("--quick", action="store_true",
                    help="the 8 quick cases (first case of each image family; Sean's 2026-12-06 run)")
    ap.add_argument("--mac-weights", action="store_true",
                    help="swap fp8/int8/w4a8/nvfp4 files for the Mac-native bf16 ones listed in mps_swaps.json "
                         "(same models; MPS has no kernels for the quantized formats). Default: the kit's exact files")
    ap.add_argument("--retry-contended", type=int, default=0, metavar="N",
                    help="host only: when chat requests overlapped a case (router usage log), wait for 60 s of "
                         "router quiet, unload, and run it again cold, up to N times (the idle guard only checks "
                         "at start; a 150k-token prefill mid-case halves ComfyUI's speed)")
    ap.add_argument("--unload-between", action="store_true",
                    help="unload ComfyUI's models (POST /free) before each family's cold case, so a family never "
                         "pays for the previous one's memory (unified memory: ComfyUI keeps models until macOS "
                         "reports pressure, and bf16 stacks are 30-100 GB). On the host each family also "
                         "hands its router lease back, so chat gets a turn between families")
    args = ap.parse_args()

    doc = json.load(open(CASES))
    cases = doc["cases"]
    if args.quick:
        cases = [c for c in cases if c["name"] in QUICK]
    if args.only:
        want = {w.strip() for w in args.only.split(",") if w.strip()}
        cases = [c for c in cases if c["name"] in want or c["family"] in want]
        if not cases:
            sys.exit(f"--only matched nothing: {sorted(want)}")

    if args.no_video:
        cases = [c for c in cases if not c["job_type"].startswith(VIDEO_TYPES)]

    if args.list:
        for c in cases:
            imgs = ",".join(c.get("images", {})) or "-"
            print(f"{c['family']:16s} {c['name']:58s} {c['job_type']:26s} ~{c['friend_seconds']}s  img:{imgs}")
        return

    hw = hwinfo()
    hid = host_id(hw)
    port = urllib.parse.urlparse(args.base).port or 8188
    name = ("comfy-" + re.sub(r"[^A-Za-z0-9]+", "-", args.only).strip("-") if args.only
            else "comfy-quick" if args.quick else "comfy-all")
    out = args.out or os.path.normpath(os.path.join(SUITE, "..", "results", hid,
                                                    name + ("-mac" if args.mac_weights else "") + ".json"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    weights = "mac (mps_swaps.json)" if args.mac_weights else "kit (exact files)"

    # --check / startup facts
    try:
        stats = http(args.base, "GET", "/system_stats", timeout=15)
        cv = (stats.get("system") or {}).get("comfyui_version", "?")
    except Exception as e:  # noqa: BLE001
        cv = None
        if not args.check:
            sys.exit(f"ComfyUI not reachable at {args.base}: {e}\n(start it, or pass --base)")
    missing = [c["name"] for c in cases if not os.path.isfile(os.path.join(SUITE, c["file"]))]
    missing += [f"{c['name']}:{rel}" for c in cases for rel in c.get("images", {}).values()
                if not os.path.isfile(os.path.join(SUITE, rel))]
    if args.check:
        print(f"base={args.base} comfyui={cv or 'DOWN'} queue={'empty' if cv and wait_queue_empty(args.base, 10) else '?'}")
        print(f"cases={len(cases)} missing_files={missing or 'none'}")
        ok, why = router_idle()
        print(f"router guard: {why}" + ("" if ok in (None, True) or args.force else " (would refuse; --force overrides)"))
        bl = BenchLease(args.base, os.path.dirname(out), weights)
        if bl.on:
            fams = {}
            for c in cases:
                fams[c["family"]] = max(fams.get(c["family"], 0), bl.size_for(c))
            print(f"router lease (budget {bl.budget:.0f} GB), GB per family: "
                  + ", ".join(f"{f} {g}" for f, g in fams.items()))
        if cv:
            report_missing_models(args.base, cases, load_swaps(args.base)[0] if args.mac_weights else None)
        return
    if missing:
        sys.exit(f"missing files: {missing}")

    if not args.force:
        ok, why = router_idle()
        if ok is False:
            sys.exit(f"router not idle ({why}); run when the host is idle or pass --force")

    swaps = None
    if args.mac_weights:
        swaps, absent = load_swaps(args.base)
        print(f"mac weights: {len(swaps)} swap(s) available"
              + (f"; not on this ComfyUI (kit file kept): {', '.join(sorted(absent.values()))}" if absent else ""))
    try:
        report_missing_models(args.base, cases, swaps)   # a warning only: those cases record their error
    except Exception as e:  # noqa: BLE001
        print(f"(model file check skipped: {e})")

    prev = []
    if args.resume and os.path.isfile(out):
        try:
            prev = json.load(open(out)).get("runs", [])
        except Exception:  # noqa: BLE001
            prev = []
    done = {r["case"] for r in prev if r.get("status") == "done"}
    seen_family = {r["family"] for r in prev}

    runs = list(prev)
    blob = {"suite": "comfy", "comfyui_version": cv, "comfy_base": args.base,
            "host": hid, "hardware": hw, "kit": doc.get("kit"),
            "started": time.strftime("%F %T"), "repeat": args.repeat,
            "weights": weights,
            "unload_between": args.unload_between,
            "env": environment(args.base), "runs": runs}
    lease = BenchLease(args.base, os.path.dirname(out), weights)
    blob["router_lease"] = lease.on

    def save():
        blob["finished"] = time.strftime("%F %T")
        json.dump(blob, open(out, "w"), indent=1)

    save()
    try:
        for case in cases:
            if case["name"] in done:
                print(f"[{case['family']}] {case['name']} ... done (resume)", flush=True)
                continue
            timeout = args.timeout or (6 * 3600 if case["job_type"].startswith(VIDEO_TYPES) else 1800)
            cold = case["family"] not in seen_family
            seen_family.add(case["family"])
            if cold and args.unload_between:
                # the previous family's memory goes back to the router (lease.end unloads ComfyUI first);
                # without a lease, just unload
                if not lease.end():
                    try:
                        unload(args.base)
                    except Exception as e:  # noqa: BLE001
                        print(f"  (unload before {case['family']} failed: {e})", flush=True)
            lease.hold(lease.size_for(case))
            if args.retry_contended:
                wait_quiet(30, own_lease=lease.id)
            print(f"[{case['family']}] {case['name']} ... (timeout {timeout}s, cold={cold})", flush=True)
            rec = run_case(args.base, case, timeout, port, swaps)
            tries = []
            while rec.get("chat_overlap") and rec["status"] == "done" and len(tries) < args.retry_contended:
                # it shared the GPU with chat requests: not comparable. Wait for a quiet router, start cold again.
                tries.append({k: rec.get(k) for k in ("exec_s", "wall_s", "chat_overlap")})
                print(f"  contended ({rec['chat_overlap']} chat request(s), exec {rec.get('exec_s')}s); "
                      f"waiting for a quiet router, then retry {len(tries)}/{args.retry_contended}", flush=True)
                wait_quiet(own_lease=lease.id)
                try:
                    unload(args.base)
                except Exception:  # noqa: BLE001
                    pass
                rec = run_case(args.base, case, timeout, port, swaps)
            if tries:
                rec["contended_tries"] = tries
            rec["cold"] = cold
            if lease.gb:
                rec["lease_gb"] = lease.gb
            runs.append(rec)
            save()
            for i in range(2, max(1, args.repeat) + 1):
                if rec["status"] != "done":
                    break            # a failing case will not get faster the second time
                print(f"  repeat {i}/{args.repeat} (warm) ...", flush=True)
                rep = run_case(args.base, case, timeout, port, swaps)
                rec.setdefault("repeats", []).append(
                    {k: rep.get(k) for k in ("status", "error", "wall_s", "exec_s", "mem")})
                if rep["status"] == "done" and rep.get("wall_s") is not None:
                    rec["warm_s"] = min(rec.get("warm_s") or 1e9, rep["wall_s"])
                    if rep.get("exec_s") is not None:
                        rec["warm_exec_s"] = min(rec.get("warm_exec_s") or 1e9, rep["exec_s"])
                save()
            mem = rec.get("mem", {})
            print(f"  -> {rec['status']} {rec.get('wall_s')}s"
                  + (f" (exec {rec['exec_s']}s)" if rec.get("exec_s") is not None else "")
                  + (f" warm {rec['warm_s']}s" if rec.get("warm_s") is not None else "")
                  + (f" sys+{mem.get('system_rise_gb')}GB" if mem.get("system_rise_gb") else "")
                  + (f" tree {mem.get('tree_peak_gb')}GB" if mem.get("tree_peak_gb") else "")
                  + (f" vram {mem.get('vram_peak_gb')}GB" if mem.get("vram_peak_gb") else "")
                  + (f" ERROR {rec['error']}" if rec.get("error") else ""), flush=True)
    finally:
        lease.end()   # also on Ctrl+C: ComfyUI unloaded, memory back to the router

    selected = {c["name"] for c in cases}
    n_done = sum(1 for r in runs if r.get("status") == "done" and r["case"] in selected)
    print(f"\n{len(runs) - len(prev)} case(s) run this invocation; {n_done}/{len(selected)} selected cases done -> {out}")


if __name__ == "__main__":
    main()
