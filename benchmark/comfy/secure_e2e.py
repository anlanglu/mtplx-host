"""End-to-end test of local_ai_comfy_secure against the real kit server.py with a
FAKE ComfyUI (no GPU, no router, no lease). Run with the kit's venv python:

  KIT=~/.local_ai/comfyui-kit-v3 <kit venv python> benchmark/comfy/secure_e2e.py <scratch-dir> <repo-dir>
"""
import asyncio, base64, hashlib, http.server, json, os, shutil, socketserver, sys, threading, time, uuid
from pathlib import Path

scratch = Path(sys.argv[1]).resolve()
repo = Path(sys.argv[2]).resolve()
kit = Path(os.environ["KIT"]).expanduser()
shutil.rmtree(scratch, ignore_errors=True)
scratch.mkdir(parents=True)

# ---- scratch layout: a tools dir (copy of the kit's json + workflows), fake ComfyUI dirs
tools = scratch / "tools"; tools.mkdir()
for f in kit.glob("*.json"):
    shutil.copy(f, tools / f.name)
shutil.copytree(kit / "api_workflows", tools / "api_workflows")
comfy = scratch / "ComfyUI"; (comfy / "output").mkdir(parents=True); (comfy / "input").mkdir(); (comfy / "temp").mkdir()
jobs_root = scratch / "jobs"
keys_file = scratch / "router-keys.json"; admin_file = scratch / "router.key"
alice, bob, admin = "mtr_alice_" + "a" * 24, "mtr_bob_" + "b" * 24, "mtr_admin_" + "c" * 24
h = lambda k: hashlib.sha256(k.encode()).hexdigest()
carol = "mtr_carol_" + "d" * 24
keys_file.write_text(json.dumps({"keys": {
    "Alice": {"hash": h(alice), "classes": ["unrestricted", "restricted"]},
    "Bob": {"hash": h(bob), "classes": ["unrestricted", "restricted"]},
    "Carol": {"hash": h(carol), "classes": ["unrestricted"]}}}))
classes_file = scratch / "model-classes.json"
classes_file.write_text(json.dumps({"models": {"comfy": "restricted"}}))
admin_file.write_text(admin)

PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8cfc0f01f0005000201a5f645400000000049454e44ae426082")
PROMPT_SECRET = "SECRET-PROMPT-purple-dragon-9d2"

# ---- fake ComfyUI
state = {"history": {}, "uploads": []}
class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _j(self, obj, code=200):
        raw = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        p = self.path
        if p.startswith("/system_stats"): return self._j({"devices": [], "system": {}})
        if p.startswith("/queue"): return self._j({"queue_running": [], "queue_pending": []})
        if p.startswith("/history/"):
            pid = p.split("/history/")[1].split("?")[0]
            return self._j({pid: state["history"][pid]} if pid in state["history"] else {})
        if p.startswith("/object_info/"):
            cls = p.split("/object_info/")[1].split("?")[0]
            return self._j({cls: {"input": {"required": {}, "optional": {}}, "output": [], "name": cls}})
        if p.startswith("/object_info"): return self._j({})
        if p.startswith("/view"): return self._j({}, 404)
        return self._j({})
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n)
        if self.path == "/prompt":
            req = json.loads(body); g = req["prompt"]; pid = uuid.uuid4().hex
            outs = {}
            for nid, node in g.items():
                prefix = node.get("inputs", {}).get("filename_prefix")
                if prefix:
                    d = comfy / "output" / Path(prefix).parent; d.mkdir(parents=True, exist_ok=True)
                    fn = Path(prefix).name + "_00001_.png"
                    (d / fn).write_bytes(PNG + PROMPT_SECRET.encode())   # the "image" carries the prompt like PNG metadata
                    outs[nid] = {"images": [{"filename": fn, "subfolder": str(Path(prefix).parent), "type": "output"}]}
            state["history"][pid] = {"prompt": [0, pid, g], "outputs": outs,
                                      "status": {"status_str": "success", "messages": []}}
            return self._j({"prompt_id": pid})
        if self.path == "/upload/image":
            name = "up_" + uuid.uuid4().hex[:8] + ".png"
            (comfy / "input" / name).write_bytes(body); state["uploads"].append(name)
            return self._j({"name": name, "subfolder": "", "type": "input"})
        return self._j({})
class TS(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True
fake = TS(("127.0.0.1", 8291), Fake); threading.Thread(target=fake.serve_forever, daemon=True).start()

# ---- fake router for review_image: /router/status + /v1/chat/completions (records each call)
rstate = {"calls": [], "delay": 0.0, "status": 200, "models": {}}
class Router(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _j(self, obj, code=200):
        raw = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def do_GET(self): self._j({"models": rstate["models"]})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        parts = body["messages"][0]["content"]
        rstate["calls"].append({"model": body["model"], "auth": self.headers.get("Authorization"),
                                "for": self.headers.get("x-local-ai-on-behalf-of"),
                                "images": [c["image_url"]["url"] for c in parts if c["type"] == "image_url"],
                                "text": "".join(c.get("text", "") for c in parts)})
        time.sleep(rstate["delay"])
        if rstate["status"] != 200:
            return self._j({"error": {"message": "router said no"}}, rstate["status"])
        self._j({"choices": [{"message": {"content": "Hands look fine. VERDICT: ok"}, "finish_reason": "stop"}]})
rsrv = TS(("127.0.0.1", 0), Router); threading.Thread(target=rsrv.serve_forever, daemon=True).start()

# ---- the kit, pointed at the scratch dirs
os.environ.update({"COMFY_BASE_URL": "http://127.0.0.1:8291", "COMFY_DIR": str(comfy), "AGENT_TOOLS_DIR": str(tools),
                   "AGENT_OUTPUTS_DIR": str(tools / "outputs"), "COMFY_AUTOSTART": "0",
                   "COMFY_JOBS_DIR": str(jobs_root), "COMFY_PUBLIC_BASE": "http://127.0.0.1:8292"})
sys.path.insert(0, str(kit / "comfyui-mcp")); sys.path.insert(0, str(repo))
import server
import local_ai_comfy_secure as secure
import local_ai_access
local_ai_access.KEYS_FILE, local_ai_access.CLASSES_FILE = keys_file, classes_file
secure.KEYS = secure.KeyStore(keys_file, admin_file)
secure.install(server)
secure.review.ROUTER_URL = f"http://127.0.0.1:{rsrv.server_address[1]}"

from starlette.routing import Route
from starlette.responses import JSONResponse
app = server.mcp.streamable_http_app()
for r in reversed(secure.routes(server)): app.routes.insert(0, r)
async def health(_): return JSONResponse({"ready": True})
app.routes.insert(0, Route("/health", health))
app.add_middleware(secure.AuthMiddleware)
import uvicorn
cfg = uvicorn.Config(app, host="127.0.0.1", port=8292, log_level="warning")
srv = uvicorn.Server(cfg); threading.Thread(target=srv.run, daemon=True).start()
for _ in range(100):
    try:
        import urllib.request; urllib.request.urlopen("http://127.0.0.1:8292/health", timeout=1); break
    except Exception: time.sleep(0.1)

import urllib.request, urllib.error
def http(method, path, key=None, data=None):
    req = urllib.request.Request("http://127.0.0.1:8292" + path, data=data, method=method)
    if key: req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=60) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()

fails = []
def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + ((" -- " + str(detail)[:200]) if not cond else ""))
    if not cond: fails.append(label)

# ---- HTTP-level auth
check("no key -> 401 on /mcp", http("POST", "/mcp", None, b"{}")[0] == 401)
check("bad key -> 401 on /v1/jobs", http("GET", "/v1/jobs", "mtr_nope")[0] == 401)
check("/health open", http("GET", "/health")[0] == 200)
check("valid key without the comfy class -> 403", http("GET", "/v1/jobs", carol)[0] == 403)

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def call(key, tool, args=None):
    async with streamablehttp_client("http://127.0.0.1:8292/mcp", headers={"Authorization": "Bearer " + key}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args or {})
            txt = "".join(getattr(c, "text", "") for c in res.content)
            return res, txt

def js(txt):
    try: return json.loads(txt)
    except Exception: return {"_raw": txt}

async def main():
    # tools list needs a key
    async with streamablehttp_client("http://127.0.0.1:8292/mcp", headers={"Authorization": "Bearer " + alice}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize(); tl = await s.list_tools()
            names = {t.name for t in tl.tools}
    check("tools served incl. fetch_output", "run_workflow" in names and "fetch_output" in names, sorted(names)[:5])
    check("tools served incl. review_image", "review_image" in names, sorted(names)[-5:])

    # alice runs a job
    res, txt = await call(alice, "run_workflow", {"name": "qwen_2_1_quality_text_to_image", "prompt": PROMPT_SECRET, "wait": True, "timeout_s": 60})
    out = js(txt); jid = out.get("job_id")
    check("alice job done", out.get("status") == "done", txt[:300])
    check("result has handles, no host path", all(str(x).startswith("job:") for x in out.get("output_files", [])) and str(scratch) not in txt, txt[:400])
    check("result carries download urls", bool(out.get("downloads")) and out["downloads"][0]["url"].startswith("http://127.0.0.1:8292/v1/jobs/"), out.get("downloads"))
    check("job sealed", out.get("sealed") is True, out.get("sealed"))

    # nothing plain left anywhere on disk
    plain = []
    for root in (scratch,):
        for f in root.rglob("*"):
            if f.is_file():
                try:
                    if PROMPT_SECRET.encode() in f.read_bytes() and f.suffix not in (".py",):
                        plain.append(str(f.relative_to(scratch)))
                except OSError: pass
    check("prompt/image bytes appear in NO plain file", not plain, plain)
    check("ComfyUI output dir emptied of the job's files", not [f for f in (comfy / "output").rglob("*") if f.is_file()], [str(f) for f in (comfy / "output").rglob("*") if f.is_file()])
    check("kit runs/ manifest removed", not list((tools / "runs").glob(f"{jid}.json")))
    sealed_files = sorted(p.name for p in (jobs_root / jid).iterdir())
    check("job folder holds only sealed blobs + job.json", all(n.endswith(".sealed") or n == "job.json" for n in sealed_files), sealed_files)

    # download by the owner via HTTP
    st, body = http("GET", f"/v1/jobs/{jid}/files/{out['downloads'][0]['handle'].split('/')[-1]}", alice)
    check("owner downloads the decrypted image", st == 200 and body.startswith(PNG[:8]), st)
    st, _ = http("GET", f"/v1/jobs/{jid}/files/{out['downloads'][0]['handle'].split('/')[-1]}", bob)
    check("another key cannot download (404)", st == 404, st)
    st, body = http("GET", f"/v1/jobs/{jid}/files/{out['downloads'][0]['handle'].split('/')[-1]}", admin)
    check("admin cannot open it (403)", st == 403, (st, body[:80]))
    st, _ = http("GET", f"/v1/jobs/{jid}/files/{out['downloads'][0]['handle'].split('/')[-1]}", None)
    check("no key cannot download (401)", st == 401, st)
    st, body = http("GET", "/v1/jobs", alice); check("alice lists her job", jid in body.decode())
    st, body = http("GET", "/v1/jobs", bob); check("bob's list is empty", jid not in body.decode())

    # MCP: scoping
    _, t = await call(bob, "get_job_status", {"job_id": jid})
    check("bob: unknown job_id via get_job_status", "unknown job_id" in t, t[:200])
    _, t = await call(bob, "get_run_manifest", {"job_id": jid})
    check("bob: cannot read the manifest", "unknown job_id" in t, t[:200])
    _, t = await call(bob, "list_recent_outputs", {})
    check("bob: recent outputs does not show alice's", jid not in t and "_" not in js(t).get("files", [{}])[0:1] , t[:200])
    _, t = await call(alice, "list_recent_outputs", {})
    check("alice: recent outputs shows handles", f"job:{jid}/" in t and str(scratch) not in t, t[:300])
    _, t = await call(alice, "get_run_manifest", {"job_id": jid})
    check("alice: manifest opens (prompt visible to her only)", PROMPT_SECRET in t and str(scratch) not in t, t[:200])
    _, t = await call(bob, "stop_comfyui", {})
    check("bob: stop_comfyui is admin-only", "admin-only" in t, t[:200])
    _, t = await call(bob, "inspect_gguf", {"path": "/etc/passwd"})
    check("bob: inspect_gguf admin-only", "admin-only" in t, t[:200])
    _, t = await call(bob, "get_job_status", {"job_id": "../../etc/passwd"})
    check("bob: weird job id is just unknown", "unknown job_id" in t, t[:200])

    # fetch_output inline
    res, t = await call(alice, "fetch_output", {"handle": f"job:{jid}/" + out["downloads"][0]["handle"].split("/")[-1]})
    kinds = [type(c).__name__ for c in res.content]
    check("alice: fetch_output returns an image", "ImageContent" in kinds, kinds)
    res, t = await call(bob, "fetch_output", {"handle": f"job:{jid}/" + out["downloads"][0]["handle"].split("/")[-1]})
    check("bob: fetch_output of alice's handle refused", "unknown handle" in t or res.isError, t[:200])

    # uploads: bob uploads, uses handle in an edit job; raw host paths refused
    st, body = http("POST", "/v1/uploads?name=in.png", bob, PNG)
    up = json.loads(body); handle = up.get("handle")
    check("bob uploads an image (sealed)", st == 200 and handle.startswith("upload:"), (st, body[:100]))
    up_dir = next((jobs_root / "_uploads").rglob("*.sealed"))
    check("upload stored only sealed", PNG not in up_dir.read_bytes())
    _, t = await call(bob, "run_workflow", {"name": "qwen_2_1_turbo_image_editing", "prompt": PROMPT_SECRET, "image_path": "/etc/hosts.png", "wait": True, "timeout_s": 60})
    check("bob: raw host path refused", "not accepted" in t or "does not exist" in t, t[:300])
    _, t = await call(alice, "run_workflow", {"name": "qwen_2_1_turbo_image_editing", "prompt": "x", "image_path": handle, "wait": True, "timeout_s": 60})
    check("alice cannot use bob's upload handle", "unknown handle" in t, t[:300])
    # no host path of any kind, anywhere in the arguments (audit M1: videos and audio were unchecked)
    secret_video = scratch / "host-secret.mov"; secret_video.write_bytes(b"not for bob")
    kit_tools = server.mcp._tool_manager._tools
    for tool_name, args in (("postprocess_saved_output", {"image_path": str(secret_video)}),
                            ("postprocess_saved_output", {"image_path": "/nonexistent/x.mov"}),
                            ("postprocess_saved_output", {"image_path": "file://" + str(secret_video)}),
                            ("extract_saved_video_frame", {"source_video": "~/Movies/x.mov"}),
                            ("refine_saved_video", {"source_video": "../../x.mp4", "method": "x", "prompt": "x"}),

                            ("postprocess_saved_output", {"image_path": "x.png",
                                                          "audio": {"tracks": [{"path": str(secret_video)}]}})):
        if tool_name not in kit_tools:
            continue
        _, t = await call(bob, tool_name, args)
        check(f"bob: {tool_name} with a host path {args} refused", "not accepted" in t, t[:300])
    _, t = await call(admin, "postprocess_saved_output", {"image_path": "/nonexistent/x.mov"})
    check("admin: host paths still allowed (no refusal)", "not accepted" not in t, t[:300])
    # shared runs and loaders (audit M2, M3, M4)
    for tool_name, args in (("run_image_sequence", {"workflow": "x"}), ("get_image_sequence_status", {}),
                            ("get_processing_chain_status", {}), ("mix_video_audio", {"video_path": "x", "audio": {}})):
        if tool_name in kit_tools:
            _, t = await call(bob, tool_name, args)
            check(f"bob: {tool_name} is admin-only", "admin-only" in t, t[:200])
    if "get_node_info" in kit_tools:
        _, t = await call(bob, "get_node_info", {"class_type": "LoadImage"})
        check("bob: the file loaders' choices (everyone's uploads) are not shown", "not shown" in t, t[:200])
    _, t = await call(bob, "run_workflow", {"name": "qwen_2_1_turbo_image_editing", "prompt": "x", "image_path": handle,
                                             "node_overrides": {"1": {"image": "agent_someone_else.png"}},
                                             "wait": True, "timeout_s": 60})
    check("bob: an override may not pick a file input", "may not set the file input" in t, t[:300])
    _, t = await call(bob, "run_workflow", {"name": "qwen_2_1_turbo_image_editing", "prompt": PROMPT_SECRET, "image_path": handle, "wait": True, "timeout_s": 60})
    o2 = js(t)
    check("bob: edit job with an upload handle runs", o2.get("status") == "done", t[:900])
    print("EDITJOB", json.dumps({k: o2.get(k) for k in ("status", "error", "notes")})[:600])
    leftover = [f for d in ((comfy / "input"), (jobs_root / "_tmp")) for f in d.rglob("*") if f.is_file()]
    check("no plain input image / temp copy left after the job", not leftover, [str(x) for x in leftover])

    # review_image: a host vision model looks at the caller's own image (local_ai_review; the
    # image service's /v1/review shared it until that service was retired, 2026-12-19)
    def disk():
        return sorted(str(f.relative_to(scratch)) for f in scratch.rglob("*") if f.is_file())
    before = disk()
    img_h = f"job:{jid}/" + out["downloads"][0]["handle"].split("/")[-1]
    rstate["calls"].clear()
    res, t = await call(alice, "review_image", {"image": img_h})
    c0 = rstate["calls"][0] if rstate["calls"] else {}
    check("alice: review_image of her result answers", not res.isError and "VERDICT: ok" in t
          and "Model: local-ai-qwen4-35b-a3b-8bit" in t, t[:300])
    check("review ran on the router with the admin key, credited to alice",
          c0.get("auth") == "Bearer " + admin and c0.get("for") == "Alice", {k: c0.get(k) for k in ("auth", "for")})
    check("the router got her decrypted image and the default check",
          len(c0.get("images", [])) == 1 and "VERDICT" in c0.get("text", "")
          and base64.b64decode(c0["images"][0].split(",", 1)[1]).startswith(PNG[:8]), c0.get("text", "")[:120])
    res, t = await call(alice, "review_image", {"image": img_h})
    check("an identical review again is answered at once, no second router call",
          "identical review" in t and len(rstate["calls"]) == 1, (t[:200], len(rstate["calls"])))
    res, t = await call(bob, "review_image", {"image": img_h})
    check("bob: review of alice's result refused", (res.isError or "unknown handle" in t)
          and len(rstate["calls"]) == 1, (t[:200], len(rstate["calls"])))
    res, t = await call(admin, "review_image", {"image": img_h})
    check("admin: cannot review alice's sealed result either", (res.isError or "unknown handle" in t)
          and len(rstate["calls"]) == 1, (t[:200], len(rstate["calls"])))
    res, t = await call(bob, "review_image", {"image": handle, "reference": handle})
    c1 = rstate["calls"][-1]
    check("bob: his upload with a reference -> two images and the likeness check",
          not res.isError and len(c1["images"]) == 2 and "LIKENESS" in c1["text"] and c1["for"] == "Bob", c1.get("text", "")[:120])
    res, t = await call(bob, "review_image", {"image": handle, "question": "Is the sky green? Answer yes or no."})
    check("bob: his own question replaces the check", rstate["calls"][-1]["text"].startswith("Is the sky green"), rstate["calls"][-1]["text"][:80])
    n = len(rstate["calls"])
    res, t = await call(bob, "review_image", {"image": handle, "model": "local-ai-untested-model"})
    check("an untested model is refused", (res.isError or "must be one of" in t) and len(rstate["calls"]) == n, t[:200])
    res, t = await call(bob, "review_image", {"image": "job:nope1234/x.png"})
    check("an unknown handle is refused", res.isError or "unknown handle" in t, t[:200])
    res, t = await call(bob, "review_image", {"image": "/etc/hosts"})
    check("a host path is refused", (res.isError or "not a handle" in t) and len(rstate["calls"]) == n, t[:200])
    rstate["models"] = {"glimmer": {"model_id": "local-ai-muse-glimmer-1.5-30b", "status": "ready"}}
    res, t = await call(bob, "review_image", {"image": handle, "question": "loaded model?"})
    check("without a model: the vision model already loaded", "local-ai-muse-glimmer-1.5-30b" in t
          and rstate["calls"][-1]["model"] == "local-ai-muse-glimmer-1.5-30b", t[:200])
    rstate["models"] = {}
    # a slow review: the wait ends, the review carries on, the same call again picks it up
    rstate["delay"] = 3.0; n = len(rstate["calls"])
    res, t = await call(bob, "review_image", {"image": handle, "question": "slow one", "timeout_s": 1})
    check("a review not ready by timeout_s says to call again", "still running" in t, t[:200])
    res, t = await call(bob, "review_image", {"image": handle, "question": "slow one", "timeout_s": 30})
    check("calling again gets the same review (one router call)", "VERDICT: ok" in t and len(rstate["calls"]) == n + 1,
          (t[:200], len(rstate["calls"]) - n))
    # while a review waits on the router, the other tools still answer (it runs off the event loop)
    rstate["delay"] = 4.0
    async def timed(coro):
        t0 = time.monotonic(); r = await coro; return r, time.monotonic() - t0
    slow = asyncio.ensure_future(call(bob, "review_image", {"image": handle, "question": "blocking?", "timeout_s": 30}))
    await asyncio.sleep(0.8)
    (_, tq), dt = await timed(call(alice, "get_job_status", {"job_id": jid}))
    (_, ts) = await slow
    check("another tool answers while a review waits on the router", dt < 2.5 and "VERDICT" in ts, (round(dt, 2), tq[:80]))
    rstate["delay"] = 0.0; rstate["status"] = 500
    res, t = await call(bob, "review_image", {"image": handle, "question": "router fails"})
    check("a router failure comes back as an error", res.isError or "router refused" in t, t[:200])
    rstate["status"] = 200
    check("reviews leave nothing on disk", disk() == before, sorted(set(disk()) ^ set(before))[:5])

    # expiry
    meta_p = jobs_root / jid / "job.json"; m = json.loads(meta_p.read_text()); m["finished"] -= 49 * 3600; meta_p.write_text(json.dumps(m))
    secure.prune()
    check("job deleted 48 h after finishing", not (jobs_root / jid).exists())

asyncio.run(main())
if os.environ.get("SERVE"):
    async def mk():
        res, t = await call(alice, "run_workflow", {"name": "qwen_2_1_quality_text_to_image", "prompt": PROMPT_SECRET, "wait": True, "timeout_s": 60})
        return js(t)["job_id"]
    jid2 = asyncio.run(mk())
    (scratch / "serve.json").write_text(json.dumps({"alice": alice, "job": jid2}))
    time.sleep(int(os.environ["SERVE"]))
print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
