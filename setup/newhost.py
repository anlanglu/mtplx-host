#!/usr/bin/env python3
"""Set up this Mac as an mtplx host.

Run it through setup/new-host.sh, which installs the Xcode tools and Homebrew first. The short
guide is setup/README.md. Uses only the standard library on the system Python 3.9. Every stage
checks before it acts, so the whole thing can be re-run after any failure; it picks up where it
stopped.

  new-host.sh --ram 256 --copy-from anlanglu@169.254.12.162       copy from the old host
  new-host.sh --ram 256 --data-dir /Volumes/Models/mtplx ...      big folders on another drive
  new-host.sh --ram 256 --download                                download from Hugging Face
  new-host.sh --ram 256 ... --check                               show the plan, change nothing
  new-host.sh export /Volumes/T7/mtplx-export                     (old host) copy to a drive
  new-host.sh move comfyui /Volumes/B/mtplx                       move one folder later

Access always starts from a blank slate: a new admin key, no named keys, classes from
setup/model-classes.default.json and a fresh Tailscale login. Nothing access-related is copied.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
USER = getpass.getuser()
MT = HOME / ".mtplx"
REPO = Path(__file__).resolve().parent.parent          # mtplx-host
SETUP = REPO / "setup"
LOG_PATH = MT / "logs" / "setup.log"
STORAGE_FILE = MT / "storage.json"
PUBLIC_URL_FILE = MT / "public-url"
GITHUB = "https://github.com/anlanglu"
BREW = "/opt/homebrew/bin/brew"
PY312 = "/opt/homebrew/bin/python3.12"
TS = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
MTPLX_APP = Path("/Applications/MTPLX.app")
MTPLX_VENV = HOME / "Library" / "Application Support" / "MTPLX" / "runtime-venv"
LAUNCH_AGENTS = HOME / "Library" / "LaunchAgents"
UID = os.getuid()

STACKS = ("chat", "image", "video", "3d", "comfy", "studio")
# Memory each media stack leases from the router for one job (GB). A stack whose lease does
# not fit the budget is left out. ComfyUI: 32 for image workflows, 64 for video workflows.
LEASES = {"image": 52, "video": 92, "3d": 30, "comfy": 32, "studio": 30}
COMFY_VIDEO_LEASE = 64
# How the kit's MCP server starts ComfyUI. On MPS, ComfyUI's defaults are slow: sub-quadratic
# attention, and every text encoder / prompt enhancer on the CPU in fp16. These two flags gave
# 1.2-3x on the 2026-12-06 cross-benchmark (benchmark/comfy/README.md).
COMFY_START_CMD = "{python} main.py --listen 127.0.0.1 --port {port} --use-pytorch-cross-attention --gpu-only"
# launchd services that belong to a stack (the rest are always installed)
SERVICE_STACK = {"image": "image", "video": "video", "3d": "3d", "comfy-mcp": "comfy",
                 "tasks-mcp": "chat", "studio": "studio"}
# launchd services never installed on a new host (the tps-8001/8002 watchers for
# retired models were here until their plists were removed, 2026-12-08)
SKIP_SERVICES: set[str] = set()
# services that read model files: their launchd job waits for an external data drive
GUARDED_SERVICES = {"router", "image", "video", "3d", "comfy-mcp"}
# Funnel routes: path, target, stack (None = always)
ROUTES = [
    ("/", "http://127.0.0.1:8100", None),
    ("/image", "http://127.0.0.1:8006", "image"),
    ("/video", "http://127.0.0.1:8005", "video"),
    ("/3d", "http://127.0.0.1:8009", "3d"),
    ("/comfy", "http://127.0.0.1:8200", "comfy"),
    ("/studio", "http://127.0.0.1:8204", "studio"),        # mtplx-studio.py (STUDIO.md)
    ("/status", "http://127.0.0.1:8198/", None),
    ("/mtplx-install", "http://127.0.0.1:8199", None),
    # task server (MCP) for other AI agents; OAuth clients look for its metadata at the root
    ("/tasks", "http://127.0.0.1:8202", "chat"),
    ("/.well-known/oauth-protected-resource",
     "http://127.0.0.1:8202/.well-known/oauth-protected-resource", "chat"),
    ("/.well-known/oauth-authorization-server",
     "http://127.0.0.1:8202/.well-known/oauth-authorization-server", "chat"),
]
HEALTH = [  # name, url, stack
    ("router", "http://127.0.0.1:8100/router/status", None),
    ("image", "http://127.0.0.1:8006/health", "image"),
    ("video", "http://127.0.0.1:8005/health", "video"),
    ("3d", "http://127.0.0.1:8009/health", "3d"),
    ("comfy", "http://127.0.0.1:8200/health", "comfy"),
    ("studio", "http://127.0.0.1:8204/health", "studio"),
    ("tasks (MCP)", "http://127.0.0.1:8202/health", "chat"),
    ("status site", "http://127.0.0.1:8198/", None),
    ("installer files", "http://127.0.0.1:8199/mtplx-client-install.sh", None),
]
HF_HUB_REPOS = ["models--microsoft--TRELLIS.2-4B", "models--microsoft--TRELLIS-image-large",
                "models--facebook--dinov3-vitl16-pretrain-lvd1689m", "models--ZhengPeng7--BiRefNet"]
# Never copied: users' results and uploads, logs, macOS clutter
COMMON_EXCLUDES = [".DS_Store"]


# ---------------------------------------------------------------- output and commands

_log_lock = threading.Lock()


def log(msg: str = "", quiet: bool = False) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    with _log_lock:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
        if not quiet:
            print(msg, flush=True)


def stage(title: str) -> None:
    log("")
    log(f"== {title}")


def die(msg: str) -> None:
    log(f"STOPPED: {msg}")
    log(f"Fix that and run the same command again. Full log: {LOG_PATH}")
    sys.exit(1)


def run(cmd, check: bool = True, quiet: bool = False, cwd=None, env=None,
        interactive: bool = False, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a command. Output goes to the log (and the screen unless quiet). interactive: the
    command talks to the terminal directly (password prompts, logins)."""
    cmd = [str(c) for c in cmd]
    log("$ " + " ".join(shlex.quote(c) for c in cmd), quiet=True)
    full_env = None if env is None else {**os.environ, **env}
    if interactive:
        p = subprocess.run(cmd, cwd=cwd, env=full_env)
        out = ""
    else:
        p = subprocess.Popen(cmd, cwd=cwd, env=full_env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                             errors="replace")
        lines = []
        for line in p.stdout:
            lines.append(line)
            log(line.rstrip("\n"), quiet=quiet)
        p.wait()
        out = "".join(lines)
    res = subprocess.CompletedProcess(cmd, p.returncode, out, "")
    if check and p.returncode != 0:
        tail = "".join(out.splitlines(True)[-15:]) if quiet else ""
        if tail:
            print(tail, end="")
        die(f"command failed ({p.returncode}): {' '.join(cmd[:4])} ...")
    return res


def out_of(cmd, check: bool = False) -> str:
    try:
        r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if check and r.returncode != 0:
        return ""
    return r.stdout.strip()


def ask(question: str, default_no: bool = True) -> bool:
    if not sys.stdin.isatty():
        return not default_no
    a = input(f"{question} [{'y/N' if default_no else 'Y/n'}] ").strip().lower()
    return (a in ("y", "yes")) if default_no else (a not in ("n", "no"))


def gb(n_bytes: float) -> str:
    return f"{n_bytes / 1e9:,.1f} GB"


# ---------------------------------------------------------------- models and items

def read_conf(path: Path) -> dict:
    conf = {}
    for line in path.read_text().splitlines():
        m = re.match(r'^([A-Z_]+)=(.*)$', line.strip())
        if m:
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            conf[m.group(1)] = v
    return conf


def default_classes() -> dict:
    return json.loads((SETUP / "model-classes.default.json").read_text())["models"]


def all_confs() -> list:
    out = []
    for p in sorted((REPO / "model-config").glob("*.conf")):
        c = read_conf(p)
        if "PACK" not in c:
            continue
        out.append({"key": p.stem, "org": c.get("MODEL_ORG", "Youssofal"), "pack": c["PACK"],
                    "engine": c.get("ENGINE", "mtplx"), "base_gb": float(c.get("BASE_GB", 0) or 0),
                    "conf": c})
    return out


def parse_model_links(path: Path) -> list:
    """A --models file: one Hugging Face link (or org/repo) per line, # comments allowed."""
    repos = []
    for line in Path(path).expanduser().read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.search(r'(?:huggingface\.co/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?$', line)
        if not m:
            die(f"not a Hugging Face model link: {line}")
        repos.append((m.group(1), m.group(2)))
    return repos


class Plan:
    """Everything decided from the command line before any work starts."""

    def __init__(self, a):
        self.a = a
        self.classes = default_classes()
        self.skip = set(s.strip() for s in (a.skip or "").split(",") if s.strip())
        bad = self.skip - set(STACKS)
        if bad:
            die(f"--skip takes {', '.join(STACKS)} (got {', '.join(sorted(bad))})")
        self.unknown_links = []
        self.models = self._choose_models()
        self.data_dir = Path(a.data_dir).expanduser() if getattr(a, "data_dir", None) else None
        self.place = {}
        for p in getattr(a, "place", None) or []:
            if "=" not in p:
                die(f"--place takes name=path (got {p})")
            k, v = p.split("=", 1)
            self.place[k.strip()] = Path(v).expanduser()
        self.budget = None
        self.notes = []

    def _choose_models(self) -> list:
        confs = all_confs()
        links = getattr(self.a, "models", None)
        if links:
            chosen = []
            for org, repo in parse_model_links(links):
                match = [c for c in confs if c["org"].lower() == org.lower()
                         and c["pack"].lower() == repo.lower()]
                if match:
                    chosen.append(match[0])
                else:
                    self.unknown_links.append((org, repo))
            return chosen
        retired_ok = getattr(self.a, "include_retired", False)
        return [c for c in confs
                if retired_ok or self.classes.get(c["key"], "unrestricted") != "deprecated"]

    def stacks(self) -> list:
        return [s for s in STACKS if s not in self.skip]

    def target(self, item) -> Path:
        if not item.placeable:
            return item.home_path
        if item.name in self.place:
            return self.place[item.name]
        if self.data_dir:
            return self.data_dir / item.name
        return item.home_path


class Item:
    def __init__(self, name, home_path, stack, est_gb, excludes=(), split=None, only=None,
                 venvs=(), placeable=True, venv_item=False):
        self.name = name
        self.home_path = Path(home_path)
        self.stack = stack
        self.est_gb = est_gb
        self.excludes = list(excludes)
        self.split = split              # children of this subfolder copy as separate jobs
        self.only = only                # copy only these children
        self.venvs = list(venvs)        # left out when the old host's home folder differs
        self.placeable = placeable
        self.venv_item = venv_item      # the whole item is a Python environment


def build_items(plan: Plan) -> list:
    packs = [f"{m['org']}--{m['pack']}" for m in plan.models]
    # A separate MTP head (conf MTP_DRAFTER, Gemma 4) lives next to the packs; the
    # launcher merges it in at the first start, so a copied pack may already hold it.
    packs += [d.replace("/", "--", 1) for d in sorted({m["conf"].get("MTP_DRAFTER", "")
                                                        for m in plan.models} - {""})]
    packs += [f"{o}--{r}" for o, r in plan.unknown_links]
    items = [
        Item("models", MT / "models", "chat", 167, only=packs),
        Item("mtplx-app", MTPLX_APP, "chat", 0.6, placeable=False),
        Item("mtplx-runtime", MTPLX_VENV, "chat", 1.5, placeable=False, venv_item=True),
        Item("comfyui", MT / "comfyui", "comfy", 586, split="ComfyUI/models", venvs=[".venv"],
             excludes=["/ComfyUI/output/", "/ComfyUI/input/", "/ComfyUI/temp/"]),
        Item("comfyui-kit-v3", MT / "comfyui-kit-v3", "comfy", 0.1, venvs=[".venv"],
             excludes=["/outputs/", "/runs/", "/settings_snapshots/"]),
        Item("studio", MT / "studio", "studio", 41, venvs=[".venv", ".venv-pyannote", ".venv-ace"],
             excludes=["/bench/", "/test-jobs/", "/svc/", "/hf/"]),
        Item("h3-image-mlx", MT / "h3-image-mlx", "image", 64, venvs=[".venv"],
             excludes=["/out/", "/service-out/"]),
        Item("upscaler", MT / "upscaler", "image", 0.4, venvs=[".venv"]),
        Item("h3-video-mlx", MT / "h3-video-mlx", "video", 107, split="checkpoints",
             venvs=[".venv"], excludes=["/out/", "/service-out/"]),
        Item("trellis-silicon", MT / "trellis-silicon", "3d", 1.3, venvs=[".venv"],
             excludes=["/service-out/"]),
        Item("hf-hub", HOME / ".cache" / "huggingface" / "hub", "3d", 27, only=HF_HUB_REPOS),
    ]
    needs_mtplx = any(m["engine"] == "mtplx" for m in plan.models)
    return [i for i in items if i.stack in plan.stacks()
            and (needs_mtplx or i.name not in ("mtplx-app", "mtplx-runtime"))]


# ---------------------------------------------------------------- sizing (local or remote)

PROBE_SRC = r'''
import fnmatch, json, os, sys
def size(root, skip):
    tot = files = 0
    if not os.path.isdir(root):
        return None
    for d, dirs, fs in os.walk(root):
        rel = os.path.relpath(d, root)
        rel = "" if rel == "." else rel + "/"
        dirs[:] = [x for x in dirs
                   if not any(fnmatch.fnmatch("/" + rel + x + "/", s) for s in skip)]
        for f in fs:
            if f == ".DS_Store":
                continue
            p = os.path.join(d, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if os.path.islink(p):
                continue
            tot += st.st_size
            files += 1
    return [tot, files]
def probe(reqs):
    out = []
    for r in reqs:
        root = os.path.realpath(os.path.expanduser(r["path"]))
        e = {"exists": os.path.exists(root)}
        if r.get("size"):
            e["size"] = size(root, set(r.get("skip", [])))
        if r.get("children"):
            try:
                e["children"] = sorted(x for x in os.listdir(root)
                                       if os.path.isdir(os.path.join(root, x)))
            except OSError:
                e["children"] = []
        out.append(e)
    return out
if __name__ == "__main__":
    print(json.dumps({"home": os.path.expanduser("~"), "results": probe(json.loads(sys.argv[1]))}))
'''
_probe_ns: dict = {}
exec(compile(PROBE_SRC, "probe", "exec"), _probe_ns)
local_probe = _probe_ns["probe"]


class Source:
    """Where the weights come from: the old host over SSH, or a folder made by `export`."""
    kind = "none"
    home = str(HOME)

    def path(self, item: Item) -> str:
        raise NotImplementedError

    def probe(self, reqs: list) -> list:
        return local_probe(reqs)

    def rsync_src(self, path: str) -> str:
        return path.rstrip("/") + "/"

    def rsync_e(self) -> list:
        return []


class LocalHome(Source):
    """This Mac's own folders (used by `export` on the old host)."""
    kind = "local"

    def path(self, item):
        return str(item.home_path)


class ExportFolder(Source):
    kind = "folder"

    def __init__(self, folder: Path):
        self.folder = folder
        mf = folder / "manifest.json"
        if not mf.exists():
            die(f"{folder} has no manifest.json: make it with `new-host.sh export {folder}` "
                f"on the old host")
        self.home = json.loads(mf.read_text()).get("home", "")

    def path(self, item):
        return str(self.folder / item.name)


class SSHSource(Source):
    kind = "ssh"

    def __init__(self, host: str):
        self.host = host
        # one shared SSH connection, so the password is asked once; a short path because
        # macOS limits socket paths to 104 characters
        cm = Path("/tmp") / f"mtplx-ssh-{UID}"
        cm.mkdir(mode=0o700, exist_ok=True)
        self.ctl = str(cm / "%C")
        self.opts = ["-o", f"ControlPath={self.ctl}", "-o", "ServerAliveInterval=30"]
        self.home = ""

    def connect(self) -> None:
        if subprocess.run(["ssh", *self.opts, "-O", "check", self.host],
                          capture_output=True).returncode == 0:
            pass
        else:
            log(f"Connecting to the old host ({self.host}); enter its password if asked.")
            r = subprocess.run(["ssh", *self.opts, "-o", "ControlMaster=yes",
                                "-o", "ControlPersist=2h", "-o", "ConnectTimeout=15",
                                "-fN", self.host])
            if r.returncode != 0:
                die(f"cannot reach {self.host} over SSH. On the old host turn on System "
                    f"Settings > General > Sharing > Remote Login, and check the cable/address.")
        self.home = self.probe_raw([])["home"]

    def probe_raw(self, reqs):
        cmd = ["ssh", *self.opts, self.host,
               "/usr/bin/python3 -c " + shlex.quote(PROBE_SRC) + " " + shlex.quote(json.dumps(reqs))]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            die(f"could not read folder sizes on {self.host}: {r.stderr.strip()[:300]}")
        return json.loads(r.stdout)

    def probe(self, reqs):
        return self.probe_raw(reqs)["results"]

    def path(self, item):
        p = item.home_path
        try:
            return self.home + "/" + str(p.relative_to(HOME))
        except ValueError:
            return str(p)             # /Applications/MTPLX.app

    def rsync_src(self, path):
        return f"{self.host}:{shlex.quote(path.rstrip('/') + '/')}"

    def rsync_e(self):
        return ["-e", "ssh " + " ".join(shlex.quote(o) for o in self.opts)]


# ---------------------------------------------------------------- copy jobs

class Job:
    def __init__(self, item: Item, rel: str, src: str, dst: Path, excludes: list):
        self.item = item
        self.rel = rel
        self.src = src
        self.dst = dst
        self.excludes = excludes
        self.src_size = None       # [bytes, files]

    @property
    def label(self) -> str:
        return self.item.name + (f"/{self.rel}" if self.rel else "")

    def skips(self) -> list:
        return [e for e in self.excludes if e.startswith("/") and e.endswith("/")]


def make_jobs(items: list, source: Source, dst_of, same_home: bool) -> list:
    """One copy job per item, or per child for split items, so big trees copy in parallel."""
    jobs = []
    # children of split folders, read in one round trip
    splits = [i for i in items if i.split]
    kids = source.probe([{"path": source.path(i) + "/" + i.split, "children": True}
                         for i in splits]) if splits else []
    kid_map = {i.name: k.get("children", []) for i, k in zip(splits, kids)}
    for it in items:
        if it.venv_item and not same_home:
            continue
        sp, dp = source.path(it), dst_of(it)
        if it.only is not None:
            for c in it.only:
                jobs.append(Job(it, c, sp + "/" + c, dp / c, list(COMMON_EXCLUDES)))
            continue
        ex = list(COMMON_EXCLUDES) + it.excludes
        if not same_home:
            ex += [f"/{v}/" for v in it.venvs]
        if it.split:
            for c in kid_map.get(it.name, []):
                jobs.append(Job(it, f"{it.split}/{c}", f"{sp}/{it.split}/{c}",
                                dp / it.split / c, list(COMMON_EXCLUDES)))
            ex.append(f"/{it.split}/*/")
        jobs.append(Job(it, "", sp, dp, ex))
    return jobs


def size_jobs(jobs: list, source: Source) -> None:
    res = source.probe([{"path": j.src, "size": True, "skip": j.skips()} for j in jobs])
    for j, r in zip(jobs, res):
        j.src_size = r.get("size") if r.get("exists") else None


def dst_sizes(jobs: list) -> list:
    return local_probe([{"path": str(j.dst), "size": True, "skip": j.skips()} for j in jobs])


def rsync_cmd(job: Job, source: Source, extra=()) -> list:
    cmd = ["/usr/bin/rsync", "-a", "--partial", *extra, *source.rsync_e()]
    for e in job.excludes:
        cmd.append(f"--exclude={e}")
    cmd += [source.rsync_src(job.src), str(job.dst) + "/"]
    return cmd


def copy_jobs(jobs: list, source: Source, parallel: int = 3, checksums: bool = False) -> list:
    """Copy every job (resumable: rsync skips what is already there). Returns failed jobs."""
    todo = [j for j in jobs if j.src_size]
    missing = [j for j in jobs if not j.src_size]
    for j in missing:
        log(f"  not on the source, skipped: {j.label}")
    total = sum(j.src_size[0] for j in todo)
    if not todo:
        return []
    log(f"Copying {gb(total)} in {len(todo)} parts, {parallel} at a time. Safe to stop "
        f"(Ctrl-C) and re-run: it carries on where it stopped.")
    done = threading.Event()
    t0 = time.time()
    start_have = sum((r.get("size") or [0])[0] for r in dst_sizes(todo))

    def progress():
        while not done.wait(30):
            have = sum((r.get("size") or [0])[0] for r in dst_sizes(todo))
            rate = (have - start_have) / max(1.0, time.time() - t0)
            left = (total - have) / rate if rate > 1e6 else 0
            eta = f", about {int(left // 60)} min left" if left else ""
            log(f"  {gb(have)} of {gb(total)} ({100 * have / max(total, 1):.0f}%), "
                f"{rate / 1e9:.2f} GB/s{eta}")

    th = threading.Thread(target=progress, daemon=True)
    th.start()
    failed = []

    def one(j: Job):
        j.dst.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 4):
            r = run(rsync_cmd(j, source, ["-c"] if checksums else []), check=False, quiet=True)
            if r.returncode == 0:
                log(f"  copied {j.label} ({gb(j.src_size[0])})")
                return True
            log(f"  {j.label}: attempt {attempt} failed (rsync {r.returncode}), retrying")
            time.sleep(10)
        failed.append(j)
        return False

    with ThreadPoolExecutor(max_workers=parallel) as ex:
        list(ex.map(one, sorted(todo, key=lambda j: -j.src_size[0])))
    done.set()
    return failed


def verify_jobs(jobs: list) -> list:
    """Every copied part has the same number of files and bytes as the source."""
    bad = []
    for j, r in zip(jobs, dst_sizes(jobs)):
        if not j.src_size:
            continue
        if r.get("size") != j.src_size:
            bad.append((j, r.get("size")))
    return bad


# ---------------------------------------------------------------- storage

def mount_point(p: Path) -> Path:
    p = Path(os.path.abspath(p))
    while not p.exists():
        p = p.parent
    while not os.path.ismount(p):
        p = p.parent
    return p


def is_external(p: Path) -> bool:
    return str(mount_point(p)).startswith("/Volumes/")


def free_bytes(p: Path) -> int:
    return shutil.disk_usage(mount_point(p)).free


def fs_type(mp: Path) -> str:
    try:
        info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", str(mp)],
                                             capture_output=True).stdout)
        return (info.get("FilesystemType") or info.get("FilesystemName") or "").lower()
    except Exception:
        return ""


def write_speed(folder: Path, size_mb: int = 1024) -> float:
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".speedtest-")
    buf = os.urandom(8 << 20)
    try:
        t0 = time.time()
        with os.fdopen(fd, "wb") as f:
            for _ in range(size_mb // 8):
                f.write(buf)
            f.flush()
            os.fsync(f.fileno())
        return size_mb / 1024 / max(time.time() - t0, 1e-3)
    finally:
        os.unlink(tmp)


def place_item(item: Item, target: Path) -> None:
    """Make item.home_path usable: the folder itself, or a symlink to target."""
    home = item.home_path
    target.mkdir(parents=True, exist_ok=True)
    if target == home:
        return
    if home.is_symlink():
        if Path(os.readlink(home)) == target:
            return
        die(f"{home} already points to {os.readlink(home)}; use `new-host.sh move {item.name} "
            f"<folder>` to move it")
    if home.exists():
        if any(home.iterdir()):
            die(f"{home} already has files; to put it at {target} use "
                f"`new-host.sh move {item.name} {target.parent}`")
        home.rmdir()
    home.parent.mkdir(parents=True, exist_ok=True)
    home.symlink_to(target)
    log(f"  {home} -> {target}")


def save_storage(plan: Plan, items: list) -> None:
    data = json.loads(STORAGE_FILE.read_text()) if STORAGE_FILE.exists() else {}
    for it in items:
        if it.placeable:
            data[it.name] = str(plan.target(it))
    STORAGE_FILE.write_text(json.dumps(data, indent=2) + "\n")


# ---------------------------------------------------------------- memory

def real_ram_gb() -> int:
    try:
        return round(int(out_of(["sysctl", "-n", "hw.memsize"])) / 2**30)
    except ValueError:
        return 0


def memory_plan(plan: Plan) -> None:
    ram = plan.a.ram
    real = real_ram_gb()
    if real and abs(real - ram) > max(4, ram * 0.05):
        log(f"NOTE: --ram {ram} but this Mac has {real} GB. Using {ram} as asked.")
    plan.budget = int(min(round(ram * 0.78), ram - 24))
    if plan.budget < 16:
        die(f"--ram {ram} leaves a router budget of {plan.budget} GB; at least 48 GB of RAM is needed")
    log(f"Memory: {ram} GB RAM -> router budget {plan.budget} GB (macOS keeps {ram - plan.budget} GB), "
        f"margin 6 GB")
    for st, need in LEASES.items():
        if st in plan.skip:
            continue
        if need > plan.budget:
            plan.skip.add(st)
            plan.notes.append(f"{st} left out: one job needs {need} GB, budget is {plan.budget} GB")
    if "comfy" not in plan.skip and COMFY_VIDEO_LEASE > plan.budget:
        plan.notes.append(f"ComfyUI video workflows need {COMFY_VIDEO_LEASE} GB and will not run")
    for m in plan.models:
        if m["base_gb"] > plan.budget:
            plan.notes.append(f"chat model {m['key']} needs {m['base_gb']:.0f} GB and cannot load")
    for n in plan.notes:
        log(f"  - {n}")


# ---------------------------------------------------------------- check: the plan on screen

def storage_table(plan: Plan, items: list, jobs: list) -> bool:
    """Print where each folder goes, the space it needs and what is free. False = won't fit."""
    need_by_item: dict = {}
    for j in jobs:
        need_by_item.setdefault(j.item.name, 0)
        need_by_item[j.item.name] += (j.src_size or [0])[0]
    have = dst_sizes(jobs)
    have_by_item: dict = {}
    for j, h in zip(jobs, have):
        have_by_item[j.item.name] = have_by_item.get(j.item.name, 0) + (h.get("size") or [0])[0]
    by_volume: dict = {}
    log("")
    log(f"  {'folder':16s} {'size':>10s} {'already there':>14s}  goes to")
    for it in items:
        t = plan.target(it)
        need = need_by_item.get(it.name)
        if need is None:
            need = it.est_gb * 1e9 if plan.a.download or not jobs else 0
        got = have_by_item.get(it.name, 0)
        mp = mount_point(t)
        by_volume.setdefault(str(mp), 0)
        by_volume[str(mp)] += max(0, need - got)
        log(f"  {it.name:16s} {gb(need):>10s} {gb(got):>14s}  {t}")
    ok = True
    log("")
    for mp, need in by_volume.items():
        free = free_bytes(Path(mp))
        flag = "ok" if need < free * 0.95 else "NOT ENOUGH SPACE"
        if flag != "ok":
            ok = False
        log(f"  {mp}: needs {gb(need)} more, {gb(free)} free  {flag}")
    return ok


def check_drives(plan: Plan, items: list) -> bool:
    ok = True
    seen = set()
    for it in items:
        t = plan.target(it)
        mp = mount_point(t)
        if str(mp) in seen or not is_external(t):
            continue
        seen.add(str(mp))
        fs = fs_type(mp)
        if fs and "apfs" not in fs:
            log(f"  {mp} is {fs}; it must be APFS (Disk Utility > Erase > APFS). exFAT breaks "
                f"permissions and symlinks.")
            ok = False
            continue
        try:
            speed = write_speed(t if t.exists() else mp)
            log(f"  {mp}: APFS, writes {speed:.1f} GB/s"
                + ("" if speed >= 1.0 else "  (slow: models will take longer to load)"))
        except OSError as e:
            log(f"  {mp}: cannot write there ({e})")
            ok = False
    return ok


# ---------------------------------------------------------------- installs

def brew(*args, check=True):
    # straight to the terminal: Homebrew may ask for the password
    return run([BREW, *args], check=check, interactive=True)


def brew_has(formula: str, cask: bool = False) -> bool:
    return subprocess.run([BREW, "list", "--cask" if cask else "--formula", formula],
                          capture_output=True).returncode == 0


def install_base(plan: Plan) -> None:
    stage("Base tools")
    if not Path(BREW).exists():
        die("Homebrew is missing; run setup/new-host.sh (it installs Homebrew first)")
    for f in ["python@3.12", "ffmpeg", "git"]:
        if not brew_has(f):
            brew("install", f)
    if not Path(TS).exists():
        brew("install", "--cask", "tailscale-app")
    engines = {m["engine"] for m in plan.models}
    if "omlx" in engines and not shutil.which("omlx", path="/opt/homebrew/bin"):
        brew("tap", "jundot/omlx", "https://github.com/jundot/omlx")
        brew("install", "jundot/omlx/omlx", "--with-custom-kernel")
    if "omlx" in engines:
        pys = sorted(Path("/opt/homebrew/Cellar/omlx").glob("*/libexec/bin/python3*"))
        pys = [p for p in pys if re.search(r"python3\.\d+$", p.name)]
        if pys and subprocess.run([str(pys[-1]), "-c", "import xgrammar"],
                                  capture_output=True).returncode != 0:
            run([pys[-1], "-m", "pip", "install", "-q", "xgrammar"], quiet=True)
    if subprocess.run(["/usr/bin/python3", "-c", "import cryptography"],
                      capture_output=True).returncode != 0:
        run(["/usr/bin/python3", "-m", "pip", "install", "--user", "-q", "cryptography"], quiet=True)
    # The task server's agent mode runs OpenCode on this host (mtplx_agent.py looks for it
    # at ~/.opencode/bin/opencode, where the official installer puts it).
    if "chat" in plan.stacks() and not (HOME / ".opencode" / "bin" / "opencode").exists():
        # v2: the agent writes `providers`, which 1.x ignores (the client installers use v2 too);
        # pipefail so a failed download is not a silent success (audit 2026-12-11, I15)
        run(["/bin/bash", "-c", "set -o pipefail; curl -fsSL https://opencode.ai/v2/install | bash"], quiet=True)
        out = subprocess.run([str(HOME / ".opencode" / "bin" / "opencode"), "--version"],
                             capture_output=True, text=True)
        ver = re.search(r"(\d+)\.\d+\.\d+", out.stdout or "")
        if out.returncode != 0 or not ver or int(ver.group(1)) < 2:
            raise SystemExit("OpenCode 2 did not install (got %r): agent mode needs it" % (out.stdout or "").strip()[:40])
    log("  ok: Homebrew, Python 3.12, ffmpeg, git, Tailscale"
        + (", oMLX" if "omlx" in engines else "") + ", router crypto, OpenCode")


def install_repos() -> None:
    stage("Repos")
    if REPO != HOME / "repos" / "mtplx-host":
        die(f"this script must run from ~/repos/mtplx-host (it is at {REPO}); the services "
            f"expect that path. Clone it with: git clone {GITHUB}/mtplx-host ~/repos/mtplx-host")
    for name in ("mtplx-client", "timeshare-website"):
        d = HOME / "repos" / name
        if not (d / ".git").exists():
            run(["git", "clone", "-q", f"{GITHUB}/{name}.git", d])
    log("  ok: ~/repos/mtplx-host, mtplx-client, timeshare-website")


def venv_ok(venv: Path, probe: str = "import sys") -> bool:
    py = venv / "bin" / "python3"
    if not py.exists():
        py = venv / "bin" / "python"
    return py.exists() and subprocess.run([str(py), "-c", probe], capture_output=True,
                                          timeout=300).returncode == 0


def fresh_venv(venv: Path, python: str = PY312) -> Path:
    if venv.exists():
        aside = venv.with_name(venv.name + f".broken-{int(time.time())}")
        venv.rename(aside)
        log(f"  moved a broken environment aside: {aside}")
    log(f"  building the Python environment {venv} (can take several minutes)")
    run([python, "-m", "venv", venv], quiet=True)
    pip = venv / "bin" / "pip"
    run([pip, "install", "-q", "-U", "pip"], quiet=True)
    return pip


def git_clone_into(url: str, folder: Path, tag: str = "") -> None:
    """Clone into folder even when it already holds copied/downloaded weights."""
    if (folder / ".git").exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / ".clone-tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    run(["git", "clone", "-q", url, tmp], quiet=True)
    for p in tmp.iterdir():
        dest = folder / p.name
        if not dest.exists():
            p.rename(dest)
    shutil.rmtree(tmp, ignore_errors=True)
    if tag:
        run(["git", "-C", folder, "checkout", "-q", tag], quiet=True)


def install_mtplx_runtime() -> bool:
    if not MTPLX_APP.exists():
        log("  MTPLX app missing: install it from https://mtplx.com (or copy it with "
            "--copy-from), open it once, then run this again. Only Inkling needs it.")
        return False
    if not venv_ok(MTPLX_VENV, "import mtplx"):
        wheels = sorted((MTPLX_APP / "Contents/Resources/Runtime/Native").glob("mtplx-*.whl"))
        py = MTPLX_APP / "Contents/Resources/PythonRuntime/bin/python3"
        if not wheels or not py.exists():
            log("  MTPLX app has no bundled runtime; open the app once so it sets itself up")
            return False
        MTPLX_VENV.parent.mkdir(parents=True, exist_ok=True)
        pip = fresh_venv(MTPLX_VENV, str(py))
        run([pip, "install", "-q", wheels[-1]], quiet=True)
    wrapper = MT / "bin" / "mtplx"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    body = ("#!/bin/sh\n"
            f"export PYTHONPYCACHEPREFIX='{HOME}/Library/Caches/MTPLX/PythonBytecode'\n"
            f"exec '{MTPLX_VENV}/bin/mtplx' \"$@\"\n")
    if not wrapper.exists() or wrapper.read_text() != body:
        wrapper.write_text(body)
        wrapper.chmod(0o755)
    return True


def install_image() -> None:
    d = MT / "h3-image-mlx"
    if not venv_ok(d / ".venv", "import h3_image_mlx"):
        pip = fresh_venv(d / ".venv")
        run([pip, "install", "-q", "h3-image-mlx[qwen]"], quiet=True)
    u = MT / "upscaler"
    if not venv_ok(u / ".venv", "import realesrgan_mlx"):
        pip = fresh_venv(u / ".venv")
        run([pip, "install", "-q", "git+https://github.com/xocialize/realesrgan-mlx.git"
             "@52c0fc1044277900b995308095a1f3cc484a3581"], quiet=True)
    if not (u / "upscaler.py").exists():
        shutil.copy2(SETUP / "files" / "upscaler.py", u / "upscaler.py")


def install_video() -> None:
    d = MT / "h3-video-mlx"
    git_clone_into("https://github.com/PipeNetwork/minimax-h3-mlx.git", d)
    if not venv_ok(d / ".venv", "import mlx.core, torch, transformers"):
        pip = fresh_venv(d / ".venv")
        run([pip, "install", "-q", "mlx", "numpy", "safetensors", "huggingface_hub", "mlx-vlm",
             "transformers", "torch", "torchvision"], quiet=True)
    patch = REPO / "patches" / "minimax-h3-mlx-keyframe-fixes.patch"
    if subprocess.run(["git", "-C", str(d), "apply", "-R", "--check", str(patch)],
                      capture_output=True).returncode != 0:
        if subprocess.run(["git", "-C", str(d), "apply", "--check", str(patch)],
                          capture_output=True).returncode == 0:
            run(["git", "-C", d, "apply", patch], quiet=True)
        else:
            log("  NOTE: the video keyframe patch does not apply cleanly; keyframed video jobs "
                "may fail (text-to-video works). See README 'Video'.")


def install_3d() -> None:
    d = MT / "trellis-silicon"
    git_clone_into("https://github.com/sanchez-kim/trellis-silicon.git", d)
    if not venv_ok(d / ".venv", "import torch"):
        if Path("/Applications/Xcode.app").exists():
            run(["xcodebuild", "-downloadComponent", "MetalToolchain"], check=False,
                interactive=True)
        else:
            log("  NOTE: 3D needs the Metal toolchain from full Xcode (App Store); "
                "if setup.sh fails, install Xcode and run this again")
        run(["bash", "setup.sh"], cwd=d, quiet=True)


def install_studio() -> None:
    """Studio (STUDIO.md): three venvs under ~/.mtplx/studio. The models (~40 GB; pyannote's needs its
    Hugging Face licence accepted) and the reviewed rife-mlx and ACE-Step source come with --copy-from."""
    st = MT / "studio"
    if not (st / "models").exists():
        log("  Studio models missing: copy ~/.mtplx/studio with --copy-from (STUDIO.md)")
        return
    if not venv_ok(st / ".venv", "import mlx_audio, mlx_vlm, parakeet_mlx"):
        pip = fresh_venv(st / ".venv")
        run([pip, "install", "-q", "mlx-audio==0.6.10", "mlx-vlm==0.8.4", "parakeet-mlx==0.8.1",
             "pyobjc-framework-Vision", "pyobjc-framework-Quartz"], quiet=True)
        if (st / "rife-mlx-src").exists():           # the reviewed copy (764b89b), never GitHub HEAD
            run([pip, "install", "-q", st / "rife-mlx-src"], quiet=True)
    if not venv_ok(st / ".venv-pyannote", "import pyannote.audio"):
        pip = fresh_venv(st / ".venv-pyannote")
        run([pip, "install", "-q", "pyannote.audio==4.2.0"], quiet=True)
    if (st / "ace-step-src").exists() and not venv_ok(st / ".venv-ace", "import acestep"):
        pip = fresh_venv(st / ".venv-ace")
        run([pip, "install", "-q", "-e", st / "ace-step-src"], quiet=True)


def install_comfy() -> None:
    root = MT / "comfyui"
    git_clone_into("https://github.com/comfyanonymous/ComfyUI.git", root / "ComfyUI", "v0.47.0")
    if not venv_ok(root / ".venv", "import torch"):
        pip = fresh_venv(root / ".venv")
        run([pip, "install", "-q", "torch", "torchvision", "torchaudio"], quiet=True)
        run([pip, "install", "-q", "-r", root / "ComfyUI" / "requirements.txt",
             "huggingface_hub"], quiet=True)
    # --gpu-only keeps images on the GPU, where MPS refuses uneven "area" resizes (Qwen-VL reference
    # images in Krea/Qwen edit graphs); this startup patch runs just those on the CPU
    shutil.copytree(SETUP / "files" / "comfyui" / "mtplx_mps_compat",
                    root / "ComfyUI" / "custom_nodes" / "mtplx_mps_compat", dirs_exist_ok=True)
    kit = MT / "comfyui-kit-v3"
    if not (kit / "setup.sh").exists():
        log("  ComfyUI kit missing: copy it with --copy-from, or pass --kit <folder>")
        return
    cfg = kit / "config.json"
    cfg_ok = cfg.exists() and str(root) in cfg.read_text() and "--use-pytorch-cross-attention" in cfg.read_text()
    if not venv_ok(kit / ".venv", "import mcp, cryptography") or not cfg_ok:
        run(["bash", "setup.sh", "--comfyui-root", root, "--comfy-python",
             root / ".venv" / "bin" / "python", "--outputs-dir", kit / "outputs",
             "--start-cmd", COMFY_START_CMD],
            cwd=kit, quiet=True)
        if not venv_ok(kit / ".venv", "import cryptography"):
            run([kit / ".venv" / "bin" / "pip", "install", "-q", "cryptography"], quiet=True)


def install_engines(plan: Plan) -> None:
    stage("Engines and Python environments")
    st = plan.stacks()
    if any(m["engine"] == "mtplx" for m in plan.models):
        if install_mtplx_runtime():
            log("  ok: MTPLX runtime")
    steps = [("image", install_image), ("video", install_video), ("3d", install_3d),
             ("comfy", install_comfy), ("studio", install_studio)]
    for name, fn in steps:
        if name not in st:
            continue
        try:
            fn()
            log(f"  ok: {name}")
        except SystemExit:
            # one media stack failing should not stop the rest of the host
            plan.notes.append(f"{name} could not be set up (see {LOG_PATH}); fix it and run "
                              f"again, or leave it out with --skip {name}")
            log(f"  FAILED: {name}, carrying on with the rest")


# ---------------------------------------------------------------- downloads

_hf_ready: list = []


def hf_cli() -> str:
    venv = MT / "setup-venv"
    if _hf_ready:
        return _hf_ready[0]
    if not venv_ok(venv, "import huggingface_hub"):
        pip = fresh_venv(venv)
        run([pip, "install", "-q", "huggingface_hub[hf_xet]"], quiet=True)
    _hf_ready.append(str(venv / "bin" / "hf"))
    return _hf_ready[0]


def hf_token_ready() -> None:
    tok = HOME / ".cache" / "huggingface" / "token"
    if tok.exists() and tok.read_text().strip():
        return
    if not sys.stdin.isatty():
        log("  no Hugging Face token (~/.cache/huggingface/token): gated downloads will fail")
        return
    log("Some downloads (FLUX Klein, LTX, TRELLIS, MiniMax) are gated. Accept their licenses on "
        "huggingface.co with your account, then paste a read token from "
        "https://huggingface.co/settings/tokens")
    t = getpass.getpass("Hugging Face token (hidden; Enter to skip gated downloads): ").strip()
    if t:
        tok.parent.mkdir(parents=True, exist_ok=True)
        tok.write_text(t + "\n")
        tok.chmod(0o600)


def hf_download(repo: str, local_dir=None, include=None) -> bool:
    cmd = [hf_cli(), "download", repo]
    if local_dir:
        cmd += ["--local-dir", str(local_dir)]
    for pat in include or []:
        cmd += ["--include", pat]
    for attempt in range(1, 7):
        # straight to the terminal so the progress bar shows
        if run(cmd, check=False, interactive=sys.stdout.isatty(), quiet=True).returncode == 0:
            return True
        log(f"  {repo}: download attempt {attempt} dropped, retrying")
        time.sleep(15)
    log(f"  FAILED to download {repo}")
    return False


def safetensors_ok(folder: Path) -> bool:
    import struct
    for f in sorted(folder.glob("*.safetensors")):
        try:
            with open(f, "rb") as fh:
                n = struct.unpack("<Q", fh.read(8))[0]
                if not 8 < n < 1e8:
                    return False
                json.loads(fh.read(n))
        except (OSError, ValueError, struct.error):
            return False
    return True


def download_all(plan: Plan, items: list, only_missing_jobs=None) -> None:
    """Download weights from Hugging Face. only_missing_jobs: with --download-missing, the
    copy parts that the source did not have (None = download everything)."""
    stage("Download from Hugging Face")
    names = {i.name for i in items}
    want = (lambda name: name in names) if only_missing_jobs is None else \
        (lambda name: any(j.item.name == name for j in only_missing_jobs))
    hf_token_ready()
    if want("models"):
        for m in plan.models:
            d = MT / "models" / f"{m['org']}--{m['pack']}"
            if only_missing_jobs is not None and not any(j.rel == d.name for j in only_missing_jobs):
                continue
            log(f"  chat model {m['key']}: {m['org']}/{m['pack']}")
            if hf_download(f"{m['org']}/{m['pack']}", d):
                if not safetensors_ok(d):
                    die(f"{d} has a damaged .safetensors file; delete it and run again")
                if ".sha256" in m["conf"].get("CHECK_FILES", "") and not (d / ".sha256").exists():
                    out = out_of(["/bin/sh", "-c", f"cd {shlex.quote(str(d))} && "
                                  "shasum -a 256 *.safetensors"])
                    (d / ".sha256").write_text(out + "\n")
            drafter = m["conf"].get("MTP_DRAFTER", "")
            if drafter:
                dd = MT / "models" / drafter.replace("/", "--", 1)
                log(f"  MTP head for {m['key']}: {drafter}")
                # The launcher merges it only once .sha256 shows the download is whole.
                if hf_download(drafter, dd) and safetensors_ok(dd) and not (dd / ".sha256").exists():
                    out = out_of(["/bin/sh", "-c", f"cd {shlex.quote(str(dd))} && "
                                  "shasum -a 256 *.safetensors"])
                    (dd / ".sha256").write_text(out + "\n")
        for org, repo in plan.unknown_links:
            hf_download(f"{org}/{repo}", MT / "models" / f"{org}--{repo}")
    if want("h3-image-mlx"):
        d = MT / "h3-image-mlx"
        install_image()
        cli = d / ".venv" / "bin" / "h3-image-mlx"
        for model, sub in (("h3", "models"), ("qwen-image-2.1-turbo", "qwen-models")):
            run([cli, "fetch", "--model", model, "--precision", "int8", "--models", d / sub],
                check=False, quiet=True)
        if not (d / "loras" / "catalog.json").exists():
            plan.notes.append("image styles (LoRAs) are not downloadable: copy "
                              "~/.mtplx/h3-image-mlx/loras from the old host to use styles")
    if want("upscaler"):
        u = MT / "upscaler" / "models"
        for name in ("Real-ESRGAN-x4plus", "Real-ESRGAN-x2plus"):
            for f in ("config.json", "model.safetensors"):
                dest = u / name / f
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    run(["curl", "-sfL", "-C", "-", "-o", dest,
                         f"https://huggingface.co/mlx-community/{name}/resolve/main/{f}"],
                        quiet=True, check=False)
    if want("h3-video-mlx"):
        d = MT / "h3-video-mlx"
        git_clone_into("https://github.com/PipeNetwork/minimax-h3-mlx.git", d)
        hf_download("pipenetwork/MiniMax-H3-MLX-8bit", d / "checkpoints" / "dit-8bit")
        hf_download("MiniMaxAI/MiniMax-H3", d / "checkpoints", ["FL2VA/*"])
    if want("hf-hub"):
        for r in HF_HUB_REPOS:
            hf_download(r.replace("models--", "").replace("--", "/", 1))
    if want("comfyui"):
        root = MT / "comfyui"
        git_clone_into("https://github.com/comfyanonymous/ComfyUI.git", root / "ComfyUI", "v0.47.0")
        run(["bash", REPO / "benchmark" / "comfy" / "fetch_models.sh", "all"],
            env={"COMFY_ROOT": str(root)}, check=False)
    if want("comfyui-kit-v3") and not (MT / "comfyui-kit-v3" / "setup.sh").exists():
        kit = getattr(plan.a, "kit", None)
        if kit:
            run(["/usr/bin/rsync", "-a", "--exclude=/outputs/", "--exclude=/runs/",
                 "--exclude=/.venv/", str(Path(kit).expanduser()) + "/",
                 str(MT / "comfyui-kit-v3") + "/"])
        else:
            plan.notes.append("ComfyUI kit is not downloadable: pass --kit <folder> (a copy of "
                              "~/.mtplx/comfyui-kit-v3) or use --copy-from")
    if want("mtplx-app") and not MTPLX_APP.exists():
        plan.notes.append("install the MTPLX app from https://mtplx.com and open it once "
                          "(only Inkling needs it), then run this again")


def starter_confs(plan: Plan) -> None:
    """A model link that matches no config gets a provisional starter config to commit."""
    if not plan.unknown_links:
        return
    out = MT / "new-confs"
    out.mkdir(parents=True, exist_ok=True)
    used = {int(c["conf"].get("PORT", 0) or 0) for c in all_confs()}
    port = 8013
    for org, repo in plan.unknown_links:
        while port in used:
            port += 1
        used.add(port)
        d = MT / "models" / f"{org}--{repo}"
        size = (local_probe([{"path": str(d), "size": True}])[0].get("size") or [0])[0] / 1e9
        key = re.sub(r"[^a-z0-9]+", "", repo.lower())[:12] or "newmodel"
        engine = "mtplx" if "mtplx" in repo.lower() else "omlx"
        lines = [f"# PROVISIONAL starter config from setup/newhost.py for {org}/{repo}.",
                 "# Measure it (benchmark/run.sh), adjust, then commit it to model-config/.",
                 f'NAME="{repo}"', f'MODEL_ORG="{org}"', f'PACK="{repo}"', f"PORT={port}",
                 f'MODEL_ID="mtplx-{key}"', f'PROVIDER="mtplx-{key}"',
                 f"BASE_GB={max(8, round(size * 1.2 + 4))}", "KV_KIB=64",
                 "CONTEXT_WINDOW=131072", "KV_QUANT=q8", "PARALLEL=4", "MAX_OUTPUT=16384",
                 'DEFAULT_BANK="0G"', f'NOTE="provisional, unmeasured"']
        if engine == "omlx":
            lines[2:2] = ["ENGINE=omlx", "TRUST_REMOTE_CODE=yes"]
        (out / f"{key}.conf").write_text("\n".join(lines) + "\n")
        plan.notes.append(f"{org}/{repo} has no config yet: starter at {out / (key + '.conf')} "
                          f"(see skills/adding-a-model)")


# ---------------------------------------------------------------- launchd and access

def _subst(v):
    if isinstance(v, str):
        return v.replace("/Users/anlanglu", str(HOME))
    if isinstance(v, list):
        return [_subst(x) for x in v]
    if isinstance(v, dict):
        return {k: _subst(x) for k, x in v.items()}
    return v


def build_plists(plan: Plan) -> dict:
    out = {}
    st = plan.stacks()
    for src in sorted((REPO / "launchd").glob("*.plist")):
        label = src.stem
        svc = label.split("mtplx-", 1)[-1]
        if svc in SKIP_SERVICES:
            continue
        if SERVICE_STACK.get(svc) and SERVICE_STACK[svc] not in st:
            continue
        d = _subst(plistlib.loads(src.read_bytes()))
        if "UserName" in d:
            d["UserName"] = USER
        if svc == "router":
            env = d.setdefault("EnvironmentVariables", {})
            env["MTPLX_ROUTER_BUDGET_GB"] = str(plan.budget)
            env["MTPLX_ROUTER_MARGIN_GB"] = "6"
        if svc in GUARDED_SERVICES:
            d["ProgramArguments"] = ["/bin/bash", str(SETUP / "wait-for-data.sh")] + d["ProgramArguments"]
        out[label] = plistlib.dumps(d)
    return out


def launchd_loaded(label: str) -> bool:
    return subprocess.run(["launchctl", "print", f"gui/{UID}/{label}"],
                          capture_output=True).returncode == 0


def install_launchd(plan: Plan) -> list:
    stage("Services (launchd)")
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    (MT / "logs").mkdir(parents=True, exist_ok=True)
    plists = build_plists(plan)
    order = sorted(plists, key=lambda l: (not l.endswith("mtplx-router"), l))
    for label in order:
        path = LAUNCH_AGENTS / f"{label}.plist"
        data = plists[label]
        same = path.exists() and path.read_bytes() == data
        if same and launchd_loaded(label):
            continue
        if launchd_loaded(label):
            subprocess.run(["launchctl", "bootout", f"gui/{UID}/{label}"], capture_output=True)
            time.sleep(1)
        path.write_bytes(data)
        run(["launchctl", "bootstrap", f"gui/{UID}", path], check=False, quiet=True)
        log(f"  loaded {label}")
    log(f"  {len(plists)} services installed")
    return order


def install_access() -> None:
    stage("Access (blank slate)")
    cls = MT / "model-classes.json"
    if not cls.exists():
        shutil.copy2(SETUP / "model-classes.default.json", cls)
        log("  model classes from setup/model-classes.default.json")
    for old in ("router-keys.json",):
        if (MT / old).exists():
            log(f"  NOTE: {MT / old} already exists and is kept")
    log("  the router makes a new admin key (~/.mtplx/router.key) on its first start; add "
        "people with: ./mtplx-router.sh key add <name>")


# ---------------------------------------------------------------- tailscale

def ts_status() -> dict:
    try:
        return json.loads(out_of([TS, "status", "--json"]) or "{}")
    except ValueError:
        return {}


def setup_tailscale(plan: Plan) -> str:
    stage("Tailscale")
    if not Path(TS).exists():
        die("Tailscale app missing (brew install --cask tailscale-app)")
    if ts_status().get("BackendState") != "Running":
        run(["open", "-a", "Tailscale"], check=False, quiet=True)
        log("Log in to Tailscale now: click its menu bar icon > Log in, and allow the VPN "
            "configuration if macOS asks. Waiting...")
        for _ in range(180):
            if ts_status().get("BackendState") == "Running":
                break
            time.sleep(5)
        else:
            die("Tailscale is not logged in")
    name = plan.a.hostname
    run([TS, "set", f"--hostname={name}"], check=False, quiet=True)
    log("Setting up the public routes (Funnel). If it prints a link, open it to allow Funnel "
        "for this machine, then come back.")
    for path, target, st in ROUTES:
        if st and st not in plan.stacks():
            continue
        run([TS, "funnel", "--bg", "--set-path", path, target], interactive=True, check=False)
    dns = (ts_status().get("Self") or {}).get("DNSName", "").rstrip(".")
    if not dns:
        die("could not read this machine's Tailscale name")
    url = f"https://{dns}"
    PUBLIC_URL_FILE.write_text(url + "\n")
    log(f"  public URL: {url}")
    status = out_of([TS, "funnel", "status"])
    if "Funnel on" not in status:
        log("  NOTE: Funnel is not on yet; run `tailscale funnel status` to see why")
    return url


# ---------------------------------------------------------------- verify

def http_ok(url: str, key: str = "", timeout: float = 5) -> bool:
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status < 400
    except Exception:
        return False


def verify(plan: Plan, url: str) -> list:
    stage("Checking everything")
    problems = []
    key_file = MT / "router.key"
    for _ in range(60):
        if key_file.exists() and http_ok(HEALTH[0][1], key_file.read_text().strip()):
            break
        time.sleep(2)
    key = key_file.read_text().strip() if key_file.exists() else ""
    for name, u, st in HEALTH:
        if st and st not in plan.stacks():
            continue
        ok = False
        for _ in range(30):
            if http_ok(u, key if name == "router" else ""):
                ok = True
                break
            time.sleep(2)
        log(f"  {'ok  ' if ok else 'FAIL'} {name}")
        if not ok:
            problems.append(f"{name} is not answering ({u}); see ~/.mtplx/logs/")
    # model files: only the models chosen for this host must be complete
    chk = run(["/usr/bin/python3", REPO / "mtplx-router.py", "check"], check=False, quiet=True)
    wanted = {m["key"] for m in plan.models}
    for line in chk.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in wanted:
            log(f"  {'ok  ' if parts[1] == 'ok' else 'FAIL'} model {parts[0]}")
            if parts[1] != "ok":
                problems.append(f"model {parts[0]} files incomplete (./mtplx-router.sh check)")
    tests = [("router self-test", ["/usr/bin/python3", REPO / "mtplx-router.py", "selftest"],
              None, {})]
    if "image" in plan.stacks():
        tests.append(("vision review test", [MT / "h3-image-mlx/.venv/bin/python3",
                                             REPO / "benchmark/review_e2e.py", REPO], None, {}))
    if "comfy" in plan.stacks() and (MT / "comfyui-kit-v3/.venv/bin/python").exists():
        kpy = MT / "comfyui-kit-v3/.venv/bin/python"
        kit = {"KIT": str(MT / "comfyui-kit-v3")}
        tests.append(("ComfyUI security test", [kpy, REPO / "benchmark/comfy/secure_e2e.py",
                                                tempfile.mkdtemp(prefix="secure-e2e-"), "."],
                      REPO, kit))
        tests.append(("ComfyUI lease test", [kpy, REPO / "benchmark/comfy/lease_e2e.py", REPO],
                      REPO, {**kit, "HOME": tempfile.mkdtemp(prefix="lease-e2e-")}))
    for name, cmd, cwd, env in tests:
        r = run(cmd, check=False, quiet=True, cwd=cwd, env=env or None)
        log(f"  {'ok  ' if r.returncode == 0 else 'FAIL'} {name}")
        if r.returncode != 0:
            problems.append(f"{name} failed; details in {LOG_PATH}")
    if url:
        ok = any(http_ok(f"{url}/status/status.json", timeout=10) or time.sleep(10)
                 for _ in range(12))
        log(f"  {'ok  ' if ok else 'FAIL'} public URL {url}/status/status.json")
        if not ok:
            problems.append("the public URL does not answer yet (Funnel can take a few minutes)")
    return problems


# ---------------------------------------------------------------- commands

def cmd_setup(a) -> None:
    plan = Plan(a)
    log(f"=== mtplx new host setup, {time.strftime('%Y-%m-%d %H:%M')}  ({LOG_PATH})")
    if out_of(["uname", "-m"]) != "arm64":
        die("this needs an Apple Silicon Mac")
    stage("Plan")
    memory_plan(plan)
    if plan.unknown_links:
        log("  new models without a config: " + ", ".join(f"{o}/{r}" for o, r in plan.unknown_links))
    log("  chat models: " + (", ".join(m["key"] for m in plan.models) or "none"))
    log("  media: " + (", ".join(s for s in plan.stacks() if s != "chat") or "none"))
    items = build_items(plan)

    source = None
    if a.copy_from:
        p = Path(a.copy_from).expanduser()
        source = ExportFolder(p) if p.is_dir() else SSHSource(a.copy_from)
        if isinstance(source, SSHSource):
            source.connect()
        log(f"  weights from: {a.copy_from}" + (" (then Hugging Face for anything missing)"
                                                if a.download_missing else ""))
    elif a.download:
        log("  weights from: Hugging Face")
    else:
        die("say where the weights come from: --copy-from <old host or export folder>, or --download")
    same_home = bool(source) and source.home == str(HOME)
    if source and not same_home:
        log(f"  the old host's home folder is {source.home}, so Python environments are rebuilt "
            f"here instead of copied")

    stage("Storage")
    jobs = []
    if source:
        jobs = make_jobs(items, source, lambda it: plan.target(it), same_home)
        size_jobs(jobs, source)
    fits = storage_table(plan, items, jobs)
    drives_ok = check_drives(plan, items)
    if a.check:
        if REPO != HOME / "repos" / "mtplx-host":
            log(f"  NOTE: the real run must start from ~/repos/mtplx-host (this copy is at {REPO})")
        log("")
        log("Check only: nothing was changed." + ("" if fits and drives_ok else
                                                  " Fix the problems above first."))
        return
    if not fits or not drives_ok:
        die("not enough space or an unusable drive (see the table above); "
            "use --data-dir/--place or --skip")
    if not a.yes and not ask("Go ahead?", default_no=False):
        return

    install_repos()
    install_base(plan)
    stage("Folders")
    for it in items:
        if it.placeable:
            place_item(it, plan.target(it))
            if is_external(plan.target(it)):
                subprocess.run(["tmutil", "addexclusion", str(plan.target(it))],
                               capture_output=True)
    save_storage(plan, items)
    if source:
        stage("Copy from the old host")
        failed = copy_jobs(jobs, source, checksums=a.verify_checksums)
        if failed:
            die("could not copy: " + ", ".join(j.label for j in failed))
        bad = verify_jobs(jobs)
        for j, got in bad:
            log(f"  MISMATCH {j.label}: source {j.src_size}, here {got}")
        if bad:
            die("some copied folders differ from the source; run again to finish them")
        log("  every copied part matches the source (files and bytes)")
    if a.download or a.download_missing:
        missing = None if not source else [j for j in jobs if not j.src_size]
        if missing is None or missing:
            download_all(plan, items, missing)
    starter_confs(plan)
    install_engines(plan)
    install_access()
    install_launchd(plan)
    url = setup_tailscale(plan)
    problems = verify(plan, url)
    if a.benchmark:
        stage("Benchmark (about an hour)")
        run([REPO / "benchmark" / "run.sh", "quick"], check=False, cwd=REPO)
        run([REPO / "benchmark" / "run.sh", "fit"], check=False, cwd=REPO)
        log("  to use the measured numbers: benchmark/run.sh apply, read the diff, commit")
    summary(plan, url, problems)


def summary(plan: Plan, url: str, problems: list) -> None:
    stage("Done" if not problems else "Done, with problems")
    for p in problems:
        log(f"  PROBLEM: {p}")
    for n in plan.notes:
        log(f"  note: {n}")
    old = (SETUP / "HOST_URL").read_text().strip() if (SETUP / "HOST_URL").exists() else ""
    log("")
    log(f"Public URL: {url}")
    log("Next steps (cutover):")
    log("  1. Make your own key and try it:  cd ~/repos/mtplx-host && ./mtplx-router.sh key add <you>")
    if old and url and old != url:
        log(f"  2. Point the website at the new host:  setup/set-host-url.sh {url} --push")
    log("  3. Give everyone a new key (key add <name>); they rerun the installer with it.")
    log("  4. On the old host: stop its services, turn Funnel off, remove it from the tailnet.")
    log(f"Re-run this command any time; it only does what is missing. Log: {LOG_PATH}")


def cmd_export(a) -> None:
    """On the old host: copy the weights to a folder (an external drive) for a new host."""
    dest = Path(a.folder).expanduser()
    plan = Plan(a)
    items = build_items(plan)
    src = LocalHome()
    jobs = make_jobs(items, src, lambda it: dest / it.name, same_home=True)
    size_jobs(jobs, src)
    total = sum((j.src_size or [0])[0] for j in jobs)
    dest.mkdir(parents=True, exist_ok=True)
    free = free_bytes(dest)
    log(f"Export {gb(total)} to {dest} ({gb(free)} free)")
    if total > free:
        die("not enough space on that drive (use --skip or a bigger drive)")
    failed = copy_jobs(jobs, src)
    bad = verify_jobs(jobs)
    if failed or bad:
        die("export incomplete; run it again")
    (dest / "manifest.json").write_text(json.dumps(
        {"home": str(HOME), "created": time.strftime("%Y-%m-%d %H:%M"),
         "items": sorted({j.item.name for j in jobs})}, indent=2) + "\n")
    log(f"Done. On the new Mac: new-host.sh --ram <GB> --copy-from {dest}")


def cmd_move(a) -> None:
    """Move one big folder to another place and leave a symlink."""
    names = {"models", "comfyui", "comfyui-kit-v3", "h3-image-mlx", "upscaler", "h3-video-mlx",
             "trellis-silicon", "hf-hub"}
    if a.name not in names:
        die(f"move takes one of: {', '.join(sorted(names))}")
    home = (HOME / ".cache/huggingface/hub") if a.name == "hf-hub" else MT / a.name
    cur = Path(os.path.realpath(home))
    new = Path(a.to).expanduser() / a.name
    if cur == new:
        log("already there")
        return
    item = Item(a.name, home, "", 0)
    job = Job(item, "", str(cur), new, list(COMMON_EXCLUDES))
    size_jobs([job], LocalHome())
    need = (job.src_size or [0])[0]
    if need > free_bytes(new.parent if new.parent.exists() else Path(a.to)):
        die(f"not enough space at {a.to} for {gb(need)}")
    log(f"Moving {a.name} ({gb(need)}) from {cur} to {new}. Best done while the host is idle.")
    if copy_jobs([job], LocalHome(), parallel=1) or verify_jobs([job]):
        die("copy incomplete; run the move again")
    if home.is_symlink():
        home.unlink()
    elif home.exists():
        home.rename(home.with_name(home.name + ".moving-old"))
    home.symlink_to(new)
    data = json.loads(STORAGE_FILE.read_text()) if STORAGE_FILE.exists() else {}
    data[a.name] = str(new)
    STORAGE_FILE.write_text(json.dumps(data, indent=2) + "\n")
    old = home.with_name(home.name + ".moving-old") if (home.with_name(home.name + ".moving-old")).exists() else cur
    log(f"  {home} -> {new}")
    if ask(f"Delete the old copy at {old}?"):
        shutil.rmtree(old)
        log("  old copy deleted")
    else:
        log(f"  old copy kept at {old}")


def main(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["export"]:
        p = argparse.ArgumentParser(prog="new-host.sh export")
        p.add_argument("export")
        p.add_argument("folder")
        p.add_argument("--include-retired", action="store_true")
        p.add_argument("--skip", default="")
        p.add_argument("--models")
        a = p.parse_args(argv)
        return cmd_export(a)
    if argv[:1] == ["move"]:
        p = argparse.ArgumentParser(prog="new-host.sh move")
        p.add_argument("move")
        p.add_argument("name")
        p.add_argument("to")
        a = p.parse_args(argv)
        return cmd_move(a)
    p = argparse.ArgumentParser(prog="new-host.sh", description="Set up this Mac as an mtplx host. "
                                "Guide: setup/README.md")
    p.add_argument("--ram", type=int, required=True, help="RAM of this Mac in GB")
    p.add_argument("--copy-from", help="old host over SSH (user@address) or a folder made by export")
    p.add_argument("--download", action="store_true", help="download from Hugging Face instead")
    p.add_argument("--download-missing", action="store_true",
                   help="copy what the old host has, download the rest")
    p.add_argument("--data-dir", help="put the big folders here (e.g. an external drive)")
    p.add_argument("--place", action="append", help="one folder elsewhere: name=path (repeatable)")
    p.add_argument("--models", help="file of Hugging Face links: the chat models to set up")
    p.add_argument("--include-retired", action="store_true", help="also bring the retired models")
    p.add_argument("--skip", default="", help="leave out stacks: image,video,3d,comfy,studio")
    p.add_argument("--kit", help="(with --download) folder holding a copy of the ComfyUI kit")
    p.add_argument("--hostname", default="mtplx-host", help="Tailscale machine name")
    p.add_argument("--benchmark", action="store_true", help="run the quick benchmark at the end")
    p.add_argument("--verify-checksums", action="store_true",
                   help="compare file contents too (reads everything twice; slow)")
    p.add_argument("--check", action="store_true", help="show the plan; change nothing")
    p.add_argument("--yes", action="store_true", help="do not ask before starting")
    a = p.parse_args(argv)
    if a.download_missing and not a.copy_from:
        p.error("--download-missing goes with --copy-from")
    cmd_setup(a)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on.")
        sys.exit(130)
