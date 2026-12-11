"""The ComfyUI lease is released on demand, and held only while nobody is waiting.

Real Router (dry-run, no models, in this process) + the real HTTP handler + the real
MemoryLease client + the real _ComfyLease class from mtplx-comfy-mcp.py. Only ComfyUI's /free
is faked. Run with the kit's venv python and a SCRATCH home (the router writes usage logs):

  HOME=$(mktemp -d) KIT=~/.mtplx/comfyui-kit-v3 <kit venv python> benchmark/comfy/lease_e2e.py <repo dir>

Checks: (1) an idle lease is NOT asked to release while nobody waits; (2) a request that does
not fit makes the router ask, and the wrapper unloads ComfyUI and releases within seconds;
(3) a busy lease ignores the request and keeps working; (4) a job arriving mid-release waits
and re-leases instead of running without memory. Media is background work (2026-12-10): (5) a
new job waits while a chat is going and starts once it is quiet; (6) an idle lease is asked back
when a chat starts even if the chat fits beside it.
"""
import http.server, importlib.util, json, os, socketserver, sys, tempfile, threading, time
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
kit = Path(os.environ["KIT"]).expanduser()
scratch = Path(tempfile.mkdtemp(prefix="lease-e2e-"))
tools = scratch / "tools"; tools.mkdir()
(tools / "api_workflows").mkdir()
for f in kit.glob("*.json"):
    (tools / f.name).write_text(f.read_text())
comfy = scratch / "ComfyUI"; (comfy / "output").mkdir(parents=True); (comfy / "input").mkdir()
os.environ.update({"COMFY_BASE_URL": "http://127.0.0.1:8296", "COMFY_DIR": str(comfy),
                   "AGENT_TOOLS_DIR": str(tools), "AGENT_OUTPUTS_DIR": str(tools / "outputs"),
                   "COMFY_AUTOSTART": "0", "COMFY_JOBS_DIR": str(scratch / "jobs")})
sys.path.insert(0, str(kit / "comfyui-mcp")); sys.path.insert(0, str(repo))

# ---- the real router, in-process, no models ------------------------------------------------
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m)
    return m
R = load("mtplx_router_mod", repo / "mtplx-router.py")
R.pressure_level = lambda: 1                       # deterministic memory probes
R.preflight = lambda spec: None                   # no model files in a scratch home
R.system_available_bytes = lambda: 120_000_000_000
router = R.Router(budget_gb=100, margin_gb=6, dry_run=True, adopt=False)
router.start()
R.Handler.router = router
R.Handler.require_auth = False
R.Handler.chat_jobs = None
R.Handler.max_body = 1 << 20
srv = R.RouterHTTPServer(("127.0.0.1", 8190), R.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

# ---- fake ComfyUI (only what the wrapper touches) -------------------------------------------
class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        raw = b"{}"; self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(raw)
    do_POST = do_GET
class TS(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True
threading.Thread(target=TS(("127.0.0.1", 8296), Fake).serve_forever, daemon=True).start()

# ---- the real wrapper module, pointed at the scratch router --------------------------------
import mtplx_lease
class ScratchLease(mtplx_lease.MemoryLease):
    def __init__(self, *a, **k):
        k.setdefault("router_url", "http://127.0.0.1:8190")
        super().__init__(*a, **k)
wrapper = load("comfy_mcp_mod", repo / "mtplx-comfy-mcp.py")
wrapper.MemoryLease = ScratchLease
unloads = []
wrapper._unload_comfy = lambda: (unloads.append(time.time()) or True)
LEASE = wrapper.LEASE
server = wrapper.server

fails = []
def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ((" -- " + str(detail)) if not cond else ""))
    if not cond: fails.append(label)
def lease_on_router():
    with router.lock:
        return next(iter(router.leases.values()), None)
def wait_for(pred, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        if pred(): return True
        time.sleep(0.2)
    return False
def chat_done(req):
    """The chat ends and its grace runs out (no next turn): chat is quiet again."""
    router.cancel(req)
    with router.lock:
        router.pending.clear()
        router.last_chat = 0.0
        router.lock.notify_all()
def acquire_in_thread(gb):
    done = threading.Event()
    threading.Thread(target=lambda: (LEASE.acquire(gb), done.set()), daemon=True).start()
    return done
def queued_lease():
    with router.lock:
        return next(iter(router.lease_queue), None)
def big_request():
    """A chat request that cannot fit next to a 37 GB lease: qwen4ou8 needs ~68 GB."""
    sp = R.BY_KEY["qwen4ou8"]
    return router.enqueue("qwen4ou8", 1000, b"{}", "/v1/chat/completions", {},
                          provider=sp.provider, model_id=sp.model_id)

# 1. take the lease for a job, finish the job, lease goes idle at the router
LEASE.acquire(37.0)
l = lease_on_router()
check("lease granted by the router", l is not None and l.status == "granted" and abs(l.need / 1e9 - 37) < 0.01)
check("busy lease is not idle", l is not None and not l.idle)
LEASE.sync_idle()                                   # no job queued or running
check("lease marked idle at the router when no job is queued", wait_for(lambda: lease_on_router().idle, 3))

# 2. nobody is waiting: the idle lease is kept (warm for the next job)
time.sleep(5)
check("idle lease is NOT reclaimed while nobody waits", lease_on_router() is not None and not lease_on_router().reclaim and not unloads)

# 3. a job is running: a waiting request must not take the lease away
server.JOBS["fake1"] = {"status": "running", "t0": time.time(), "workflow": "x", "job_id": "fake1"}
LEASE.sync_idle()
check("lease goes back to busy while a job runs", wait_for(lambda: not lease_on_router().idle, 3))
req = big_request()
time.sleep(5)
check("busy lease keeps its memory while a request waits", lease_on_router() is not None and not unloads)

# 4. the job ends: the waiting request gets the memory within seconds
server.JOBS["fake1"]["status"] = "done"
LEASE.sync_idle()
t0 = time.time()
ok = wait_for(lambda: lease_on_router() is None, 15)
check("idle lease released for the waiting request", ok, f"waited {time.time() - t0:.1f}s")
check("it took only seconds", ok and time.time() - t0 < 10, f"{time.time() - t0:.1f}s")
check("ComfyUI's models were unloaded first", len(unloads) == 1, unloads)
check("wrapper dropped its lease", LEASE.lease is None)
check("the waiting chat got the memory", wait_for(lambda: req.admitted, 5))

# 5. a new job while that chat runs waits in the background; it starts once chat is quiet
done = acquire_in_thread(32.0)
check("a new job waits while a chat runs", wait_for(lambda: queued_lease() is not None, 5)
      and not done.wait(2) and LEASE.lease is None)
router.release(req)
check("and still waits right after the chat answered (grace)", not done.wait(2))
chat_done(req)
check("next job gets a fresh lease once chat is quiet", done.wait(8) and lease_on_router() is not None
      and abs(lease_on_router().need / 1e9 - 32) < 0.01)

# 6. race: a job arrives while the early release is unloading
LEASE.sync_idle()
wait_for(lambda: lease_on_router().idle, 3)
slow = threading.Event()
def slow_unload():
    slow.set(); time.sleep(3); return True
wrapper._unload_comfy = slow_unload
req = big_request()
check("release started (unload running)", slow.wait(8))
t0 = time.time()
done = acquire_in_thread(32.0)                       # the next job arrives mid-unload
check("the arriving job waited for the release", not done.wait(1.0))
check("its new lease then waits behind the chat", wait_for(lambda: queued_lease() is not None, 8)
      and LEASE.lease is None)
chat_done(req)
check("and is granted once chat is quiet", done.wait(8) and LEASE.lease is not None,
      f"lease={LEASE.lease}")
check("router shows exactly one lease for it", len(router.leases) == 1)

# 7. idle, and a chat that fits beside it starts: the lease is asked back anyway (the next job
#    should wait for the chat, not start beside it)
wrapper._unload_comfy = lambda: (unloads.append(time.time()) or True)
LEASE.sync_idle()
check("lease idle again", wait_for(lambda: lease_on_router() is not None and lease_on_router().idle, 3))
n = len(unloads)
sp = R.BY_KEY["inkling"]
small = router.enqueue("inkling", 1000, b"{}", "/v1/chat/completions", {},
                       provider=sp.provider, model_id=sp.model_id)
check("a chat that fits makes the idle lease go", wait_for(lambda: lease_on_router() is None, 15)
      and len(unloads) == n + 1 and LEASE.lease is None)
check("the chat ran", wait_for(lambda: small.admitted, 5))
chat_done(small)

print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
