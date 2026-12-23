"""A running video steps aside for a chat and carries on afterwards (2026-12-15).

Real Router (dry-run, no models, in this process) + its real HTTP handler + the real MemoryLease
client + the real JobStore.run from local-ai-video-service.py. Only the engine is a stand-in: a
small script that behaves like the patched generate.py (prints its step lines, saves
state.json after every step under --state, stops after the step in flight on SIGUSR1 with exit
75, carries on from the saved step, prints "decoding", writes the output). The real engine's
resume (same result as a run never paused) is checked on the host with the real model:
local-ai-host README, "Videos pause for chat".

Run with a SCRATCH home (the router writes usage logs):

  HOME=$(mktemp -d) /usr/bin/python3 benchmark/video_pause_e2e.py <repo dir>

Checks: (1) no chat, no pause; (2) a chat that cannot fit beside the video pauses it at once
(the step in flight, far from its end, is cut); (3) the job waits while the chat goes on, then
(4) carries on from its saved step and finishes, its saved state deleted; (5) a step about to
end is let finish (SIGUSR1, exit 75, no step redone); (6) a grant over a chat finishes a step
before it may pause; (7) the decode is never paused; (8) an engine without the patch runs as
before (no --state, the lease never pausable).
"""
import importlib.util, json, os, sys, tempfile, threading, time
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
home = Path(os.environ.get("HOME", ""))
if not str(home).startswith(("/tmp", "/private/tmp", "/var/folders", tempfile.gettempdir())):
    sys.exit("refusing to run: HOME must be a scratch folder (the router writes logs there)")
scratch = Path(tempfile.mkdtemp(prefix="video-pause-e2e-"))
sys.path.insert(0, str(repo))
PORT = 8191


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


# ---- the real router, in-process, no models ------------------------------------------------
R = load("local_ai_router_mod", repo / "local-ai-router.py")
R.pressure_level = lambda: 1
R.preflight = lambda spec: None
R.system_available_bytes = lambda: 120_000_000_000
router = R.Router(budget_gb=100, margin_gb=6, dry_run=True, adopt=False)
router._preflight = lambda spec: None
router.start()
R.Handler.router = router
R.Handler.require_auth = False
R.Handler.chat_jobs = None
R.Handler.max_body = 1 << 20
srv = R.RouterHTTPServer(("127.0.0.1", PORT), R.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

# ---- a stand-in engine ------------------------------------------------------------------------
engine = scratch / "engine"
(engine / "scripts").mkdir(parents=True)
(engine / "minimax_h3_mlx").mkdir()
(engine / "minimax_h3_mlx" / "resume.py").write_text("# the patch is applied\n")
venv = scratch / "venv"
(venv / "bin").mkdir(parents=True)
os.symlink(sys.executable, venv / "bin" / "python3")
cfg_file, events_file = scratch / "engine.json", scratch / "events.jsonl"
os.environ["FAKE_ENGINE_CFG"], os.environ["FAKE_ENGINE_LOG"] = str(cfg_file), str(events_file)
(engine / "scripts" / "generate.py").write_text(r'''
import argparse, json, os, signal, sys, time
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("prompt"); p.add_argument("-o"); p.add_argument("-c"); p.add_argument("-t")
p.add_argument("-d"); p.add_argument("-s", type=int); p.add_argument("--aspect", nargs=2)
p.add_argument("--seed"); p.add_argument("--state"); p.add_argument("--width"); p.add_argument("--height")
p.add_argument("--image", action="append"); p.add_argument("--anchor", action="append")
a = p.parse_args()
cfg = json.loads(Path(os.environ["FAKE_ENGINE_CFG"]).read_text())
def note(**e):
    with open(os.environ["FAKE_ENGINE_LOG"], "a") as f:
        f.write(json.dumps(dict(e, pid=os.getpid(), t=time.time())) + "\n")
stop = []
if a.state:
    signal.signal(signal.SIGUSR1, lambda *_: stop.append(1))
total = a.s - 1
state = Path(a.state) / "state.json" if a.state else None
start = json.loads(state.read_text())["next_step"] if state and state.exists() else 0
note(event="start", start=start, state=bool(a.state))
print("loading MiniMax-H3 from stand-in", flush=True)
time.sleep(cfg["load_s"])
if start:
    print(f"resuming at step {start}/{total}", flush=True)
for i in range(start, total):
    t0 = time.time()
    time.sleep(cfg["step_s"][i] if isinstance(cfg["step_s"], list) else cfg["step_s"])
    if state:
        state.parent.mkdir(parents=True, exist_ok=True)
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps({"next_step": i + 1}))
        os.replace(tmp, state)
    note(event="step", done=i + 1)
    print(f"  step {i + 1}/{total}  {time.time() - t0:.1f}s  eta 0.1 min", flush=True)
    if stop and i + 1 < total:
        print(f"paused after step {i + 1}/{total}", flush=True)
        note(event="paused", done=i + 1)
        sys.exit(75)
print("decoding", flush=True)
note(event="decoding")
time.sleep(cfg["decode_s"])
Path(a.o).write_bytes(b"not really an mp4")
note(event="done")
''')


def engine_cfg(step_s, load_s=0.3, decode_s=0.5):
    cfg_file.write_text(json.dumps({"step_s": step_s, "load_s": load_s, "decode_s": decode_s}))


def events(kind=None):
    if not events_file.exists():
        return []
    out = [json.loads(line) for line in events_file.read_text().splitlines() if line.strip()]
    return [e for e in out if kind is None or e["event"] == kind]


# ---- the real video service's job runner, pointed at the scratch router and engine ---------
V = load("local_ai_video_mod", repo / "local-ai-video-service.py")
import local_ai_lease


class ScratchLease(local_ai_lease.MemoryLease):
    def __init__(self, *a, **k):
        k.setdefault("router_url", f"http://127.0.0.1:{PORT}")
        super().__init__(*a, **k)


V.MemoryLease = ScratchLease
V.MLX_LOCK_FILE = scratch / "mlx.lock"
V.PAUSE_FINISH_STEP_S = 1.0          # a step ending within 1 s is let finish (20 s on the host)
store = V.JobStore(out=scratch / "out", repo=engine, venv=venv, model=scratch / "model",
                   max_queue=4, retention_h=48, adopt_fresh_h=6)
(scratch / "out").mkdir()

fails = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ((" -- " + str(detail)) if not cond else ""))
    if not cond:
        fails.append(label)


def wait_for(pred, secs, step=0.05):
    t0 = time.time()
    while time.time() - t0 < secs:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def lease():
    with router.lock:
        return next(iter(router.leases.values()), None)


def queued_lease():
    with router.lock:
        return next(iter(router.lease_queue), None)


def chat():
    """A chat that cannot fit beside the video's 92 GB: qwen48 needs ~69 GB."""
    sp = R.BY_KEY["qwen48"]
    return router.enqueue("qwen48", 1000, b"{}", "/v1/chat/completions", {},
                          provider=sp.provider, model_id=sp.model_id)


def chat_done(req):
    """The chat ends and its grace runs out (no next turn): chat is quiet again. Its model is
    stopped, as the router does when the video's lease needs the memory."""
    router.release(req)
    with router.lock:
        router.last_chat = 0.0
        router.lock.notify_all()


def start_job(n, steps=8):
    jid = f"h3vjob_test{n}"
    data = {"job_id": jid, "status": "running", "prompt": "a red fox", "duration": 5,
            "steps": steps, "canvas": "16x9", "seed": 7, "created": time.time(), "key": "tester"}
    store.store(data)
    t = threading.Thread(target=store.run, args=(data,), daemon=True)
    t.start()
    return jid, t


def job(jid):
    return store.load(jid) or {}


events_file.write_text("")

# 1-4: a video pauses for a chat at once (a long step is cut), waits, carries on, finishes
engine_cfg(step_s=3.0)          # 3 s steps: asked 0.5 s into one, the pause cuts it
jid, t = start_job(1)
check("the job's lease is granted", wait_for(lambda: lease() is not None, 5))
check("the lease says it may be paused once the engine runs",
      wait_for(lambda: lease() is not None and lease().pausable, 5))
check("two steps done, the third under way", wait_for(lambda: len(events("step")) == 2, 10))
time.sleep(0.5)
check("(1) nobody waiting: no pause", lease() is not None and not lease().reclaim
      and not events("paused"))
asked = time.monotonic()
c = chat()
check("(2) the chat gets the memory within 1.5 s", wait_for(lambda: c.admitted, 1.5),
      f"after {time.monotonic() - asked:.1f}s")
print(f"     chat admitted {time.monotonic() - asked:.2f} s after it arrived")
check("(2) the long step was cut, not waited for", len(events("step")) == 2 and not events("paused"))
check("(3) the job is paused and waits for memory",
      wait_for(lambda: job(jid).get("paused") is True and queued_lease() is not None, 5),
      job(jid))
check("(3) its progress is shown", job(jid).get("progress") == {"done": 2, "total": 7}, job(jid))
time.sleep(1.0)
check("(3) it stays paused while the chat runs", queued_lease() is not None and lease() is None)
engine_cfg(step_s=0.3)
chat_done(c)
check("(4) it gets the memory back once chat is quiet", wait_for(lambda: lease() is not None, 5))
check("(4) the job finishes", wait_for(lambda: job(jid).get("status") == "done", 15), job(jid))
starts = events("start")
check("(4) the second run carried on from the saved step", [s["start"] for s in starts] == [0, 2],
      starts)
check("(4) every step ran once, the cut one twice in all",
      [e["done"] for e in events("step")] == [1, 2, 3, 4, 5, 6, 7], [e["done"] for e in events("step")])
check("(4) the job counts one pause and no longer looks paused",
      job(jid).get("pauses") == 1 and "paused" not in job(jid) and "progress" not in job(jid), job(jid))
check("(4) the saved state is deleted", not (store.job_dir(jid) / "resume").exists())
check("(4) the lease is gone", lease() is None and queued_lease() is None)
t.join(5)

# 5: a step about to end is let finish: SIGUSR1, exit 75, nothing redone
events_file.write_text("")
engine_cfg(step_s=1.5)
jid, t = start_job(2)
check("(5) job 2 running", wait_for(lambda: len(events("step")) == 2, 8))
time.sleep(0.7)                            # 0.8 s of the step left: within PAUSE_FINISH_STEP_S
c = chat()
check("(5) the chat gets the memory", wait_for(lambda: c.admitted, 5))
check("(5) the step in flight finished and the engine stopped after it",
      len(events("paused")) == 1 and events("paused")[0]["done"] == 3, events())
check("(5) the job waits", wait_for(lambda: queued_lease() is not None, 5))
engine_cfg(step_s=0.2)
chat_done(c)
check("(5) the job finishes", wait_for(lambda: job(jid).get("status") == "done", 15), job(jid))
check("(5) no step redone", [e["done"] for e in events("step")] == [1, 2, 3, 4, 5, 6, 7],
      [e["done"] for e in events("step")])
t.join(5)

# 6: a grant over a chat (it waited its turn) finishes a step before it may pause
events_file.write_text("")
router.lease_promote_s = 1.0
engine_cfg(step_s=2.5, load_s=0.3)
busy = chat()
check("(6) a chat is running", wait_for(lambda: busy.admitted, 5))
router.release(busy)                       # it answered just now: chat is going (grace)
jid, t = start_job(3)
check("(6) the job is granted over the chat once it has waited",
      wait_for(lambda: lease() is not None, 6) and lease().forced, lease() and vars(lease()))
c = chat()                                 # the next turn
time.sleep(1.5)
check("(6) not paused before it has finished a step", lease() is not None and not c.admitted
      and not lease().pausable)
check("(6) paused once a step is saved", wait_for(lambda: c.admitted, 6))
check("(6) that step was saved", [e["done"] for e in events("step")][:1] == [1], events())
router.lease_promote_s = R.LEASE_PROMOTE_S
engine_cfg(step_s=0.2)
chat_done(c)
check("(6) the job finishes", wait_for(lambda: job(jid).get("status") == "done", 20), job(jid))
t.join(5)

# 7: the decode is never paused
events_file.write_text("")
engine_cfg(step_s=0.2, decode_s=2.5)
jid, t = start_job(4)
check("(7) decoding", wait_for(lambda: bool(events("decoding")), 8))
time.sleep(0.8)
check("(7) the lease says no pause while it decodes", lease() is not None and not lease().pausable)
c = chat()
time.sleep(1.0)
check("(7) the chat waits for the decode", not c.admitted and lease() is not None)
check("(7) the job finishes unpaused", wait_for(lambda: job(jid).get("status") == "done", 8)
      and not events("paused") and len(events("start")) == 1, events())
check("(7) then the chat runs", wait_for(lambda: c.admitted, 5))
chat_done(c)
t.join(5)

# 8: an engine without the patch runs as before
events_file.write_text("")
(engine / "minimax_h3_mlx" / "resume.py").unlink()
engine_cfg(step_s=0.6)
jid, t = start_job(5, steps=5)
check("(8) the lease is granted", wait_for(lambda: lease() is not None, 5))
check("(8) no --state for an old engine", wait_for(lambda: bool(events("start")), 5)
      and events("start")[0]["state"] is False)
time.sleep(0.8)
c = chat()
time.sleep(1.2)
check("(8) the lease is never pausable and the chat waits", lease() is not None
      and not lease().pausable and not c.admitted)
check("(8) the job finishes", wait_for(lambda: job(jid).get("status") == "done", 10), job(jid))
check("(8) then the chat runs", wait_for(lambda: c.admitted, 5))
chat_done(c)
t.join(5)

print(f"\n{'ALL PASS' if not fails else f'{len(fails)} FAILED'}")
sys.exit(1 if fails else 0)
