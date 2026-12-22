"""Vision review end to end: the shared review code (mtplx_review.py, what ComfyUI's
review_image tool runs) against a fake router. No model, no GPU, stdlib only:
  python3 benchmark/review_e2e.py <repo dir>
Checks: model choice (loaded first, else the first in the preference), an untested model
refused, credit to the caller (x-mtplx-on-behalf-of), identical reviews answered once
(concurrent and repeated), a different person never gets someone else's cached answer, a
review still running past `wait` returns None and the same call joins it, bad input refused,
nothing is written to disk. The ComfyUI tool itself (handles, owners, not blocking other
calls) is checked by benchmark/comfy/secure_e2e.py.
Until 2026-12-19 this drove the image service's POST /v1/review (that service is retired).
"""
import http.server, json, os, sys, tempfile, threading, time
from pathlib import Path
repo = Path(sys.argv[1]).resolve()
scratch = Path(tempfile.mkdtemp(prefix="review-e2e-"))
os.chdir(scratch)
sys.path.insert(0, str(repo))
import mtplx_review as rv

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
rv.ROUTER_URL = f"http://127.0.0.1:{rsrv.server_address[1]}"

# ---- two people; review() answers like the ComfyUI tool's call into mtplx_review
def review(who, image=None, reference=None, question=None, model=None, wait=60):
    """(status, answer) as the old HTTP endpoint gave them: 200, 400/502 for ReviewError."""
    try:
        out = rv.review(who, image if image is not None else PNG, reference, question, model,
                        admin_key="admin-key", wait=wait, via="test")
    except rv.ReviewError as e:
        return e.status, {"error": str(e)}
    return (202, {}) if out is None else (200, out)
alice, bob = "Alice", "Bob"

PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8cfc0f01f0005000201a5f645400000000049454e44ae426082")
fails = []
def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ((" -- " + str(detail)) if not cond else ""))
    if not cond: fails.append(label)

FIRST, SECOND = "mtplx-qwen4-35b-a3b-8bit", "mtplx-qwen4-35b-a3b-openuncensored-8bit"  # allowed vision models, preference order

# 1. model choice
state["models"] = {}
st, out = review(alice, question="q1")
check("nothing loaded -> the first vision model", st == 200 and out["model"] == FIRST, out)
state["models"] = {"qwen4ou8": {"model_id": SECOND, "status": "ready"}}
st, out = review(alice, question="q2")
check("a loaded vision model is used (no new load)", out.get("model") == SECOND, out)
state["models"] = {"qwen48": {"model_id": FIRST, "status": "ready"}, "qwen4ou8": {"model_id": SECOND, "status": "ready"}}
st, out = review(alice, question="q3")
check("two loaded: the first in the preference", out.get("model") == FIRST, out)
THIRD = "mtplx-gemma-4-26b-a4b-uncensored"   # gemma4u, added 2026-12-16
state["models"] = {"gemma4u": {"model_id": THIRD, "status": "ready"}}
st, out = review(alice, question="q5")
check("gemma4u loaded alone is used", out.get("model") == THIRD, out)
st, out = review(alice, question="q6", model=THIRD)
check("gemma4u by name is allowed", st == 200 and out.get("model") == THIRD, (st, out))
FOURTH = "mtplx-gemma-4-31b"   # gemma4, added 2026-12-18
state["models"] = {"gemma4": {"model_id": FOURTH, "status": "ready"}}
st, out = review(alice, question="q7")
check("gemma4 loaded alone is used", out.get("model") == FOURTH, out)
st, out = review(alice, question="q8", model=FOURTH)
check("gemma4 by name is allowed", st == 200 and out.get("model") == FOURTH, (st, out))
for n, (k, mid) in enumerate((("glimmer", "mtplx-muse-glimmer-1.5-30b"),             # added 2026-12-22
                              ("glimmerou", "mtplx-muse-glimmer-1.5-30b-openuncensored"),
                              ("mistral5u", "mtplx-mistral-5-nano-95b-a7b-openuncensored"))):
    state["models"] = {k: {"model_id": mid, "status": "ready"}}
    st, out = review(alice, question=f"q{20 + 2 * n}")
    check(f"{k} loaded alone is used", out.get("model") == mid, out)
    st, out = review(alice, question=f"q{21 + 2 * n}", model=mid)
    check(f"{k} by name is allowed", st == 200 and out.get("model") == mid, (st, out))
state["models"] = {}
st, out = review(alice, question="q9")
check("nothing loaded still -> the first, never the 31B", st == 200 and out["model"] == FIRST, out)
st, out = review(alice, question="q4", model="mtplx-untested-model")
check("an untested model is refused", st == 400, (st, out))

# 2. credit
check("router call credited to the caller", state["calls"][-1]["for"] == "Alice", state["calls"][-1])

# 3. identical reviews answered once
state["calls"].clear(); state["models"] = {}; state["delay"] = 1.5
results = []
ths = [threading.Thread(target=lambda: results.append(review(alice, question="same")))
       for _ in range(4)]
[t.start() for t in ths]; [t.join() for t in ths]
check("4 identical concurrent reviews -> 1 router call", len(state["calls"]) == 1, state["calls"])
check("all 4 got the answer", len(results) == 4 and all(s == 200 and r["review"] for s, r in results), results)
st, out = review(alice, question="same")
check("a repeat within the window is answered from memory", out.get("cached") is True and len(state["calls"]) == 1, (out, len(state["calls"])))
st, out = review(bob, question="same")
check("another person never gets the cached answer", out.get("cached") is not True and len(state["calls"]) == 2, (out, len(state["calls"])))
state["delay"] = 0.0

# 4. a slow review: past `wait` the call returns None and the review carries on; the same call
#    again joins it (one router call); bad input is refused before any router call
state["calls"].clear(); state["delay"] = 2.0
st, out = review(alice, question="slow", wait=0.3)
check("a review still running past wait returns None (still running)", st == 202, (st, out))
st, out = review(alice, question="slow", wait=10)
check("the same call again joins it and gets the answer", st == 200 and out.get("review") and len(state["calls"]) == 1,
      (st, out, len(state["calls"])))
state["delay"] = 0.0
check("an empty image is refused", review(alice, image=b"", question="e")[0] == 400)
check("an empty question is refused", review(alice, question="  ")[0] == 400)
check("an image over 16 MB is refused", review(alice, image=b"x" * (16 * 1024 * 1024 + 1), question="big")[0] == 400)
check("refusals never reach the router", len(state["calls"]) == 1, state["calls"])

# 5. nothing on disk: no files anywhere under the scratch folder (the working directory)
files = sorted(str(p.relative_to(scratch)) for p in scratch.rglob("*") if p.is_file())
check("reviews leave nothing on disk", files == [], files)

print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
