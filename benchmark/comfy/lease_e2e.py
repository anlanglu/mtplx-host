"""The ComfyUI lease is released on demand, and held only while nobody is waiting.

Real Router (dry-run, no models, in this process) + the real HTTP handler + the real
MemoryLease client + the real _ComfyLease class from local-ai-comfy-mcp.py. Only ComfyUI's /free
is faked. Run with the kit's venv python and a SCRATCH home (the router writes usage logs):

  HOME=$(mktemp -d) KIT=~/.local_ai/comfyui-kit-v3 <kit venv python> benchmark/comfy/lease_e2e.py <repo dir>

Checks: (1) an idle lease is NOT asked to release while nobody waits; (2) a request that does
not fit makes the router ask, and the wrapper unloads ComfyUI and releases within seconds;
(3) a busy lease ignores the request and keeps working; (4) a job arriving mid-release waits
and re-leases instead of running without memory. Media is background work (2026-12-10): (5) a
new job waits while a chat is going and starts once it is quiet; (6) an idle lease is asked back
when a chat starts even if the chat fits beside it. Sizes and pauses (2026-12-18): (8) each workflow
family reserves its own size, raised by what was measured, never past the budget; (9) a job of
another family unloads ComfyUI first and resizes the lease (smaller at once, bigger by queueing),
and only a family loaded alone is measured; (10) a chat that cannot fit gets the memory after the
job in progress, and the next job waits for it; (11) a lease granted over a chat runs one job
before it may be paused.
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
                   "COMFY_AUTOSTART": "0", "COMFY_JOBS_DIR": str(scratch / "jobs"),
                   "COMFY_MEMORY_FILE": str(scratch / "comfy-memory.json")})
sys.path.insert(0, str(kit / "comfyui-mcp")); sys.path.insert(0, str(repo))

# ---- the real router, in-process, no models ------------------------------------------------
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m; spec.loader.exec_module(m)
    return m
R = load("local_ai_router_mod", repo / "local-ai-router.py")
R.pressure_level = lambda: 1                       # deterministic memory probes
R.preflight = lambda spec: None                   # no model files in a scratch home
R.system_available_bytes = lambda: 120_000_000_000
R.set_specs(R.with_small_test(R.SPECS))          # a 34.5 GB model for step 7 (no small model is live)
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
import local_ai_lease
class ScratchLease(local_ai_lease.MemoryLease):
    def __init__(self, *a, **k):
        k.setdefault("router_url", "http://127.0.0.1:8190")
        super().__init__(*a, **k)
wrapper = load("comfy_mcp_mod", repo / "local-ai-comfy-mcp.py")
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
sp = R.BY_KEY[R.SMALL_TEST]
small = router.enqueue(R.SMALL_TEST, 1000, b"{}", "/v1/chat/completions", {},
                       provider=sp.provider, model_id=sp.model_id)
check("a chat that fits makes the idle lease go", wait_for(lambda: lease_on_router() is None, 15)
      and len(unloads) == n + 1 and LEASE.lease is None)
check("the chat ran", wait_for(lambda: small.admitted, 5))
chat_done(small)


# ---- 8-11: sizes per workflow family, and pausing for chat (2026-12-18) ----------------------
FOOT = [0.0]                                         # what ComfyUI "holds" (its tree footprint)
wrapper._comfy_tree_gb = lambda: FOOT[0]
wrapper.COMFY_USAGE_LOG = str(scratch / "comfy-usage.jsonl")
memfile = scratch / "comfy-memory.json"
def J(wf, jt="t2i"):
    return {"workflow": wf, "_wf": {"job_type": jt}}
def quiet():
    with router.lock:
        router.pending.clear()
        router.last_chat = 0.0
        router.lock.notify_all()

# 8. sizes
check("Qwen 2.1 reserves 54 GB", wrapper._job_gb(J("qwen_2_1_quality_text_to_image")) == 54.0)
check("H3 reserves the whole budget", wrapper._job_gb(J("minimax_h3_image_text_to_image_lcm")) == 100.0)
check("audio reserves 16 GB", wrapper._job_gb(J("audio_sfx_stable_audio_3")) == 16.0)
check("a workflow not in the table keeps 32 GB, a video one 64",
      wrapper._job_gb(J("brand_new_thing")) == 32.0 and wrapper._job_gb(J("brand_new_clip", "t2v")) == 64.0)
wrapper.MEASURED.note("qwen_2_1", 50.0)
check("a bigger measured footprint raises the reservation by 15%",
      wrapper._job_gb(J("qwen_2_1_turbo_text_to_image")) == 57.5, wrapper._job_gb(J("qwen_2_1_turbo_text_to_image")))
check("and the measurement is saved", json.loads(memfile.read_text())["qwen_2_1"]["gb"] == 50.0)
check("a smaller one changes nothing", (wrapper.MEASURED.note("qwen_2_1", 40.0) or True)
      and wrapper.MEASURED.get("qwen_2_1") == 50.0)
check("it is read back after a restart", wrapper._Measured(str(memfile)).get("qwen_2_1") == 50.0)
wrapper.MEASURED.note("minimax_h3", 120.0)
check("never past the router's budget", wrapper._job_gb(J("minimax_h3_image_edit_lcm")) == 100.0)
memfile.unlink()
wrapper.MEASURED = wrapper._Measured(str(memfile))   # the table's sizes again

# 9. family switches, through the real job path (_run_job_leased) with a stand-in kit job;
#    the real monitor thread measures ComfyUI while jobs run
threading.Thread(target=wrapper._lease_monitor, daemon=True).start()
gates = {}
def fake_run(job):
    job["status"] = "running"
    gates[job["job_id"]].wait(60)
    job["status"] = "done"
wrapper._orig_run_job = fake_run
count = [0]
def submit(wf, foot=None):
    count[0] += 1
    jid = f"job{count[0]}"
    job = {"status": "queued", "t0": time.time(), "workflow": wf, "job_id": jid,
           "_wf": {"job_type": "t2i"}, "notes": []}
    server.JOBS[jid] = job
    gates[jid] = threading.Event()
    return job
def start(job, foot=None):
    if foot is not None:
        FOOT[0] = foot
    t = threading.Thread(target=wrapper._run_job_leased, args=(job,), daemon=True)
    t.start()
    return t
def finish(job, t):
    gates[job["job_id"]].set()
    t.join(30)
    return not t.is_alive()
def lease_gb():
    l = lease_on_router()
    return round(l.need / 1e9, 1) if l else None

quiet()
if LEASE.lease is not None:                           # from step 7's re-lease, if any
    LEASE._release_now("test reset")
with LEASE.cond:
    LEASE.families.clear()
n0 = len(unloads)
j1 = submit("qwen_2_1_quality_text_to_image"); t1 = start(j1, foot=30.0)
check("a Qwen job holds 54 GB before it starts", wait_for(lambda: j1["status"] == "running", 10)
      and lease_gb() == 54.0, lease_gb())
check("nothing was loaded, so nothing was unloaded", len(unloads) == n0)
check("the lease may be paused while the job runs", wait_for(lambda: lease_on_router().pausable, 5))
check("Qwen job finished", finish(j1, t1))
check("the family loaded alone was measured", wrapper.MEASURED.get("qwen_2_1") == 30.0)
line = json.loads(Path(wrapper.COMFY_USAGE_LOG).read_text().splitlines()[-1])
check("the usage line has the lease and the peak", line.get("lease_gb") == 54.0 and line.get("peak_gb") == 30.0, line)
check("lease idle between jobs", wait_for(lambda: lease_on_router().idle, 3))

j2 = submit("audio_sfx_stable_audio_3"); t2 = start(j2, foot=6.0)
check("an audio job after Qwen unloads ComfyUI first", wait_for(lambda: j2["status"] == "running", 10)
      and len(unloads) == n0 + 1, len(unloads) - n0)
check("and the lease shrinks to 16 GB at once (one lease, no wait)", lease_gb() == 16.0
      and len(router.leases) == 1 and queued_lease() is None, (lease_gb(), len(router.leases)))
check("audio job finished", finish(j2, t2))
check("audio measured on its own", wrapper.MEASURED.get("audio") == 6.0)
j3 = submit("audio_soundscape_stable_audio_3_medium"); t3 = start(j3, foot=7.0)
check("the same family again: no unload, same lease", wait_for(lambda: j3["status"] == "running", 10)
      and len(unloads) == n0 + 1 and lease_gb() == 16.0)
check("second audio job finished", finish(j3, t3))
j4 = submit("qwen_2_1_turbo_text_to_image"); t4 = start(j4, foot=31.0)
check("back to Qwen: one unload and a 54 GB lease", wait_for(lambda: j4["status"] == "running", 10)
      and len(unloads) == n0 + 2 and lease_gb() == 54.0, (len(unloads) - n0, lease_gb()))
check("Qwen job finished", finish(j4, t4))
wrapper._unload_comfy = lambda: False                 # an unload that fails
j5 = submit("krea_2_turbo_text_to_image"); t5 = start(j5, foot=70.0)
check("when the unload fails the job still runs", wait_for(lambda: j5["status"] == "running", 10))
check("the lease grows to what ComfyUI really holds", wait_for(lambda: (lease_gb() or 0) >= 80.0, 10), lease_gb())
check("Krea finished", finish(j5, t5))
check("two families loaded together are not measured as one", wrapper.MEASURED.get("krea_2") == 0.0)
wrapper._unload_comfy = lambda: (unloads.append(time.time()) or True)
LEASE._release_now("test reset")
with LEASE.cond:
    LEASE.families.clear()
check("reset: no lease", LEASE.lease is None and lease_on_router() is None)

# 10. a chat that cannot fit gets the memory after the job in progress
quiet()
FOOT[0] = 30.0
ja = submit("qwen_2_1_quality_text_to_image"); jb = submit("qwen_2_1_quality_text_to_image")
ta = start(ja)
check("job A runs on a 54 GB lease, job B queued behind it", wait_for(lambda: ja["status"] == "running", 10)
      and lease_gb() == 54.0 and wait_for(lambda: lease_on_router().pausable, 5))
n1 = len(unloads)
req = big_request()                                  # 68 GB: cannot fit beside 54
check("the router asks ComfyUI to step aside", wait_for(lambda: LEASE.pause_wanted, 10))
time.sleep(2)
check("but the job in progress keeps its memory", lease_on_router() is not None and len(unloads) == n1
      and not req.admitted and ja["status"] == "running")
t_end = time.time()
check("job A finished", finish(ja, ta))
check("then ComfyUI is unloaded and the lease released", wait_for(lambda: lease_on_router() is None, 10)
      and len(unloads) == n1 + 1 and LEASE.lease is None)
check("and the chat runs within seconds", wait_for(lambda: req.admitted, 10), f"{time.time() - t_end:.1f}s")
tb = start(jb)
check("job B waits for memory while the chat runs", wait_for(lambda: queued_lease() is not None, 5)
      and jb["status"] == "queued" and LEASE.lease is None)
router.release(req)
time.sleep(1)
check("and still waits right after it answered", jb["status"] == "queued")
chat_done(req)
check("job B runs once chat is quiet", wait_for(lambda: jb["status"] == "running", 10) and lease_gb() == 54.0)
check("job B finished", finish(jb, tb))
LEASE._release_now("test reset")

# 11. a lease granted over a chat (it waited its turn) runs one job before it may be paused
quiet()
promote = router.lease_promote_s
router.lease_promote_s = 1.5
with router.lock:
    router.last_chat = time.time()                    # a chat just answered: chat is going
jc = submit("qwen_2_1_quality_text_to_image"); jd = submit("qwen_2_1_quality_text_to_image")
tc = start(jc)
check("the job is granted over the chat after waiting its turn", wait_for(lambda: jc["status"] == "running", 10)
      and LEASE.forced)
check("and its lease may not be paused yet", not lease_on_router().pausable)
req = big_request()
time.sleep(3)
check("a chat that cannot fit does not stop it", not LEASE.pause_wanted and lease_on_router() is not None
      and not req.admitted)
check("job C finished", finish(jc, tc))
check("after one job the lease may be paused", wait_for(lambda: lease_on_router() is not None
      and (lease_on_router().pausable or LEASE.lease is None), 5))
check("and the waiting chat gets the memory before job D", wait_for(lambda: LEASE.pause_wanted, 10))
td = start(jd)
check("the chat ran", wait_for(lambda: req.admitted, 10))
router.lease_promote_s = promote
chat_done(req)
check("job D runs after it", wait_for(lambda: jd["status"] == "running", 15))
check("job D finished", finish(jd, td))

print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
