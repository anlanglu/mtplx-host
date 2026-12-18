"""Vision review end to end: the real image-service handler, a fake router, a real sealed
ComfyUI result. No model, no GPU. Run with the image service's python (it has `cryptography`):

  ~/.mtplx/h3-image-mlx/.venv/bin/python3 benchmark/review_e2e.py <repo dir>

Checks: model choice (loaded first, else smallest), credit to the caller (x-mtplx-on-behalf-of),
identical reviews answered once (concurrent and repeated), a different person never gets
someone else's cached answer, ComfyUI handles work for the owner only, nothing is written to disk.
"""
import base64, hashlib, http.server, importlib.util, json, os, sys, tempfile, threading, time
import urllib.request
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
scratch = Path(tempfile.mkdtemp(prefix="review-e2e-"))
os.environ["COMFY_JOBS_DIR"] = str(scratch / "comfy-jobs")
sys.path.insert(0, str(repo))
import mtplx_vault as vault

spec = importlib.util.spec_from_file_location("imgsvc", repo / "mtplx-image-service.py")
img = importlib.util.module_from_spec(spec); spec.loader.exec_module(img)

# ---- fake router: /router/status (loaded models) + /v1/chat/completions (counts calls)
state = {"models": {}, "calls": [], "delay": 0.0}
class Router(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _j(self, o):
        b = json.dumps(o).encode(); self.send_response(200)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self._j({"models": state["models"]})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state["calls"].append({"model": body["model"], "for": self.headers.get("x-mtplx-on-behalf-of")})
        time.sleep(state["delay"])
        self._j({"choices": [{"message": {"content": "LEFT=red VERDICT: ok"}, "finish_reason": "stop"}]})
class TS(http.server.ThreadingHTTPServer): daemon_threads = True
rsrv = TS(("127.0.0.1", 0), Router); threading.Thread(target=rsrv.serve_forever, daemon=True).start()
img.ROUTER_URL = f"http://127.0.0.1:{rsrv.server_address[1]}"
img.ensure_admin_key = lambda: "admin-key"
img.may_use = lambda name, cap: True

# ---- the real handler, two users
alice, bob = "mtr_alice_" + "a" * 24, "mtr_bob_" + "b" * 24
class Keys:
    def lookup(self, k): return {alice: "Alice", bob: "Bob"}.get(k)
img.Handler.key_store = Keys(); img.Handler.require_auth = True
isrv = TS(("127.0.0.1", 0), img.Handler); threading.Thread(target=isrv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{isrv.server_address[1]}"

def review(key, **body):
    rq = urllib.request.Request(BASE + "/v1/review", data=json.dumps(body).encode(), method="POST",
                                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(rq, timeout=60) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8cfc0f01f0005000201a5f645400000000049454e44ae426082")
B64 = base64.b64encode(PNG).decode()
fails = []
def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ((" -- " + str(detail)) if not cond else ""))
    if not cond: fails.append(label)

FIRST, SECOND = "mtplx-qwen4-35b-a3b-8bit", "mtplx-qwen4-35b-a3b-openuncensored-8bit"  # allowed vision models, preference order

# 1. model choice
state["models"] = {}
st, out = review(alice, image_base64=B64, question="q1")
check("nothing loaded -> the first vision model", st == 200 and out["model"] == FIRST, out)
state["models"] = {"qwen4ou8": {"model_id": SECOND, "status": "ready"}}
st, out = review(alice, image_base64=B64, question="q2")
check("a loaded vision model is used (no new load)", out.get("model") == SECOND, out)
state["models"] = {"qwen48": {"model_id": FIRST, "status": "ready"}, "qwen4ou8": {"model_id": SECOND, "status": "ready"}}
st, out = review(alice, image_base64=B64, question="q3")
check("two loaded: the first in the preference", out.get("model") == FIRST, out)
THIRD = "mtplx-gemma-4-26b-a4b-uncensored"   # gemma4u, added 2026-12-16
state["models"] = {"gemma4u": {"model_id": THIRD, "status": "ready"}}
st, out = review(alice, image_base64=B64, question="q5")
check("gemma4u loaded alone is used", out.get("model") == THIRD, out)
st, out = review(alice, image_base64=B64, question="q6", model=THIRD)
check("gemma4u by name is allowed", st == 200 and out.get("model") == THIRD, (st, out))
FOURTH = "mtplx-gemma-4-31b"   # gemma4, added 2026-12-18
state["models"] = {"gemma4": {"model_id": FOURTH, "status": "ready"}}
st, out = review(alice, image_base64=B64, question="q7")
check("gemma4 loaded alone is used", out.get("model") == FOURTH, out)
st, out = review(alice, image_base64=B64, question="q8", model=FOURTH)
check("gemma4 by name is allowed", st == 200 and out.get("model") == FOURTH, (st, out))
state["models"] = {}
st, out = review(alice, image_base64=B64, question="q9")
check("nothing loaded still -> the first, never the 31B", st == 200 and out["model"] == FIRST, out)
st, out = review(alice, image_base64=B64, question="q4", model="mtplx-untested-model")
check("an untested model is refused", st == 400, (st, out))

# 2. credit
check("router call credited to the caller", state["calls"][-1]["for"] == "Alice", state["calls"][-1])

# 3. identical reviews answered once
state["calls"].clear(); state["models"] = {}; state["delay"] = 1.5
results = []
ths = [threading.Thread(target=lambda: results.append(review(alice, image_base64=B64, question="same")))
       for _ in range(4)]
[t.start() for t in ths]; [t.join() for t in ths]
check("4 identical concurrent reviews -> 1 router call", len(state["calls"]) == 1, state["calls"])
check("all 4 got the answer", len(results) == 4 and all(s == 200 and r["review"] for s, r in results), results)
st, out = review(alice, image_base64=B64, question="same")
check("a repeat within the window is answered from memory", out.get("cached") is True and len(state["calls"]) == 1, (out, len(state["calls"])))
st, out = review(bob, image_base64=B64, question="same")
check("another person never gets the cached answer", out.get("cached") is not True and len(state["calls"]) == 2, (out, len(state["calls"])))
state["delay"] = 0.0

# 4. ComfyUI handles: Alice's sealed result
jid = "abc123def456"
jd = scratch / "comfy-jobs" / jid; jd.mkdir(parents=True)
(jd / "job.json").write_text(json.dumps({"job_id": jid, "owner": "Alice", "status": "done", "files": ["out.png"]}))
vault._write_private(jd / ("out.png" + vault.SUFFIX), vault.seal(vault.pub_for(alice), PNG, vault._aad(jd, "out.png")))
st, out = review(alice, image_handle=f"job:{jid}/out.png", question="handle")
check("owner reviews her ComfyUI result by handle", st == 200 and out.get("review"), (st, out))
st, out = review(bob, image_handle=f"job:{jid}/out.png", question="handle")
check("someone else's handle is unknown", st == 404, (st, out))
st, out = review(alice, image_handle=f"job:{jid}/missing.png", question="handle")
check("a missing file in a real job is a clean 404", st == 404, (st, out))

# 5. nothing on disk: no new files anywhere under the scratch home except the seeded job
files = sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*") if p.is_file())
check("reviews leave nothing on disk", files == [f"comfy-jobs/{jid}/job.json", f"comfy-jobs/{jid}/out.png.sealed"], files)

print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
