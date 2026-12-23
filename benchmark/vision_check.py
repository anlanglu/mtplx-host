#!/usr/bin/env python3
"""Can a model see? One image, one-line answer, through the router (admin key).

  python3 benchmark/vision_check.py <model id> [<model id> ...]

The image (fixtures/vision_test.png): left half red, right half blue, "HOTEL 42" in the middle,
a small yellow circle top-left. A model passes when it names both colours, reads the text and
finds the circle. Each model is loaded if needed (one at a time); a model is skipped while the
host is busy. Requests carry x-local-ai-purpose: vision-test, so they stay out of the usage stats.
Run it before adding a model to REVIEW_MODELS in local_ai_review.py.
Results 2026-12-06 (all passed): qwen4ou 17 s, qwen4 25 s, qwen4ou8 15 s (cold loads included);
2026-12-14: qwen48 passed (0.8 s, loaded). qwen4 and qwen4ou were retired that day.
2026-12-16: gemma4u passed (56 s, cold load included; the by-hand test on its own port gave the same line).
2026-12-18: gemma4 (Gemma 4 31B) passed (22 s, cold load included).
2026-12-22: glimmer (Muse Glimmer 1.5 30B) passed (17 s, loaded) and glimmerou passed (40 s, cold load
included), both at their default effort xhigh.
2026-12-22: mistral5u (Mistral 5 Nano 95B-A7B OpenUncensored) passed (18 s, loaded, effort high).
gemma4u and gemma4 were retired 2026-12-22.
"""
import base64, json, os, sys, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
K = open(os.path.expanduser("~/.local_ai/router.key")).read().strip()
IMG = base64.b64encode(open(os.path.join(HERE, "fixtures", "vision_test.png"), "rb").read()).decode()
Q = ("Look at the image. Answer on ONE line, exactly in this format and nothing else: "
     "LEFT=<colour of the left half> RIGHT=<colour of the right half> "
     "TEXT=<the text written in the middle> SHAPE=<the small shape in the top-left corner and its colour>")


def status():
    r = urllib.request.Request("http://127.0.0.1:8100/router/status", headers={"Authorization": "Bearer " + K})
    return json.load(urllib.request.urlopen(r, timeout=10))


def passed(txt):
    t = txt.lower().replace(" ", "")
    return all(x in t for x in ("left=red", "right=blue", "hotel42", "circle", "yellow"))


for mid in sys.argv[1:]:
    d = status()
    if d["active"] or d["queue"] or [l for l in (d.get("leases") or []) if l["name"] != "comfy"]:
        print(f"{mid} | SKIPPED: host busy", flush=True)
        continue
    body = json.dumps({"model": mid, "temperature": 0, "max_tokens": 1500, "messages": [{"role": "user", "content": [
        {"type": "text", "text": Q},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + IMG}}]}]}).encode()
    t0 = time.time()
    try:
        r = urllib.request.Request("http://127.0.0.1:8100/v1/chat/completions", data=body, method="POST",
                                   headers={"Authorization": "Bearer " + K, "Content-Type": "application/json",
                                            "x-local-ai-purpose": "vision-test"})
        c = json.load(urllib.request.urlopen(r, timeout=900))["choices"][0]
        txt = (c["message"].get("content") or "").strip().replace("\n", " ")
        print(f"{mid} | {'PASS' if passed(txt) else 'FAIL'} | {time.time() - t0:.0f}s | {txt[:200]}", flush=True)
    except urllib.error.HTTPError as e:
        print(f"{mid} | FAIL | HTTP {e.code} {e.read()[:200]!r}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"{mid} | FAIL | {e}", flush=True)
