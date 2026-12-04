#!/usr/bin/env python3
"""Hold a router lease (keeps real traffic out) and run bench.py per model."""
import json, os, subprocess, sys, threading, time, urllib.request
H = os.path.expanduser("~"); K = open(H + "/.mtplx/router.key").read().strip()
def api(method, path, body=None):
    r = urllib.request.Request("http://127.0.0.1:8100" + path, json.dumps(body).encode() if body is not None else None,
        {"Authorization": "Bearer " + K, "Content-Type": "application/json"}, method=method)
    try:
        return json.load(urllib.request.urlopen(r, timeout=30))
    except Exception as e:
        return {"error": str(e)}
lease = api("POST", "/router/lease", {"name": "benchmark", "gb": 94, "client": "bench"})
lid = lease["lease_id"]; print("lease", lid, flush=True)
stop = threading.Event()
def hb():
    while not stop.wait(25):
        st = api("GET", "/router/lease/" + lid)
        if st.get("error") or st.get("status") is None:
            api("POST", "/router/lease", {"name": "benchmark", "gb": 94, "client": "bench", "held": True})
threading.Thread(target=hb, daemon=True).start()
for _ in range(240):
    st = api("GET", "/router/lease/" + lid)
    if st.get("status") == "granted": break
    time.sleep(5)
else:
    print("lease never granted", st, flush=True); sys.exit(1)
print("lease granted; router idle for chat", flush=True)
try:
    for key in sys.argv[1].split(","):
        extra = sys.argv[2:] 
        print("=== ", key, time.strftime("%T"), flush=True)
        subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.environ.get("SCRIPT", "bench.py")), key] + extra)
finally:
    stop.set()
    api("DELETE", "/router/lease/" + lid)
    print("lease released", flush=True)
