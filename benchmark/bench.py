#!/usr/bin/env python3
"""Benchmark one oMLX model: footprint, context ladder, throughput.

Runs on the host. Starts the model directly (bypassing the router, which is
held off by a lease taken by the caller) from a scratch copy of the launcher
with CONTEXT_WINDOW raised, so contexts beyond the production limit work.

usage: bench.py <key> [--max-ctx N] [--rungs 1000,8000,...] [--no-concurrency]
"""
import argparse, json, os, random, re, subprocess, sys, threading, time, urllib.request

HOME = os.path.expanduser("~")
os.environ["PATH"] = HOME + "/.local_ai/bin:/opt/homebrew/bin:" + os.environ.get("PATH", "")
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)                       # the local-ai-host checkout
BENCH = os.path.join(HERE, ".work")                # scratch launcher copy (git-ignored)
sys.path.insert(0, REPO)


def _sysctl(name):
    return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True).stdout.strip()


RAM_GB = int(_sysctl("hw.memsize") or 0) / 1e9
ABORT_GB = float(os.environ.get("ABORT_GB") or RAM_GB - 14)   # stop the ladder near the RAM ceiling


def hardware():
    """Hardware description stored with every result (see local-ai-telemetry.py)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("telemetry", os.path.join(REPO, "local-ai-telemetry.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.meta_record()


def host_id(hw=None):
    """Folder name for this machine's results, e.g. M5Max-128GB."""
    hw = hw or hardware()
    chip = "".join(c for c in (hw.get("chip") or "unknown").replace("Apple", "") if c.isalnum())
    return f"{chip}-{hw.get('ram_gb')}GB"


HW = hardware()
OUT = os.path.join(HERE, "results", host_id(HW))


def sh(cmd, timeout=900):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)


def read_conf(path):
    out = {}
    for line in open(path):
        m = re.match(r'^([A-Z_0-9]+)=(.*)$', line.strip())
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"')
    return out


def scratch_launcher(key, max_ctx, overrides=()):
    """Copy of the launcher whose conf has CONTEXT_WINDOW raised for the test,
    plus any --set KEY=VALUE overrides (e.g. MTP=no for an A/B run)."""
    sh(f"rm -rf '{BENCH}/run' && mkdir -p '{BENCH}/run' && cp '{REPO}/local-ai-serve.sh' '{BENCH}/run/' "
       f"&& cp -R '{REPO}/model-config' '{BENCH}/run/'")
    path = f"{BENCH}/run/model-config/{key}.conf"
    text = open(path).read()
    for k, v in [("CONTEXT_WINDOW", str(max_ctx))] + list(overrides):
        line = f'{k}="{v}"'
        text, n = re.subn(rf"(?m)^{k}=.*$", lambda _m: line, text)
        if not n:
            text += "\n" + line + "\n"
    open(path, "w").write(text)
    return path


def listener_pid(port):
    r = sh(f"lsof -tiTCP:{port} -sTCP:LISTEN | head -1")
    return int(r.stdout.strip()) if r.stdout.strip() else 0


def footprint_gb(pid, peak=False):
    r = sh(f"footprint -p {pid} -f bytes", 30).stdout
    m = re.search(r"phys_footprint%s:\s*([0-9]+) B" % ("_peak" if peak else ""), r)
    return int(m.group(1)) / 1e9 if m else 0.0


def swap_gb():
    m = re.search(r"used = ([0-9.]+)M", sh("sysctl -n vm.swapusage").stdout)
    return float(m.group(1)) / 1024 if m else 0.0


class Sampler(threading.Thread):
    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid, self.peak, self.stop_ev, self.samples = pid, 0.0, threading.Event(), []

    def run(self):
        while not self.stop_ev.is_set():
            g = footprint_gb(self.pid)
            self.samples.append(g)
            self.peak = max(self.peak, g)
            self.stop_ev.wait(1.5)

    def finish(self):
        self.stop_ev.set()
        self.join(10)
        return self.peak


WORDS = ("amber basil copper delta ember fjord garnet harbor indigo juniper kettle lantern "
         "meadow nickel orchid pepper quartz river saffron timber umber velvet willow xenon "
         "yarrow zephyr anchor bridge candle dragon engine forest glacier hammer island jungle "
         "kingdom lighthouse mountain network ocean palace quiver rocket station tunnel valley").split()


def make_text(chars, rng):
    parts, n = [], 0
    while n < chars:
        s = " ".join(rng.choice(WORDS) for _ in range(rng.randint(8, 16))) + ". "
        parts.append(s)
        n += len(s)
    return "".join(parts)


def chat(port, model, messages, max_tokens, timeout=3600, temperature=0.0):
    """temperature=None leaves sampling to the server's per-model defaults,
    which is what real traffic gets."""
    body = {"model": model, "messages": messages, "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            "chat_template_kwargs": {"enable_thinking": False}}
    if temperature is not None:
        body["temperature"] = temperature
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                 json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t0 = time.time()
    first = None
    text, usage, nchunks = "", None, 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if obj.get("usage"):
                usage = obj["usage"]
            ch = (obj.get("choices") or [{}])[0].get("delta") or {}
            piece = (ch.get("content") or "") + (ch.get("reasoning_content") or ch.get("reasoning") or "")
            if piece:
                if first is None:
                    first = time.time()
                nchunks += 1
                text += piece
    t1 = time.time()
    ptok = (usage or {}).get("prompt_tokens")
    ctok = (usage or {}).get("completion_tokens") or nchunks
    ttft = (first or t1) - t0
    dec = (t1 - (first or t1))
    return {"prompt_tokens": ptok, "completion_tokens": ctok, "ttft_s": round(ttft, 2),
            "decode_s": round(dec, 2),
            "decode_tok_s": round((ctok - 1) / dec, 1) if dec > 0.2 and ctok > 1 else None,
            "prefill_tok_s": round(ptok / ttft, 0) if ptok and ttft > 0 else None,
            "text": text}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("key")
    ap.add_argument("--max-ctx", type=int, default=262144)
    ap.add_argument("--rungs", default="1000,8000,32000,64000,100000,128000,200000,250000")
    ap.add_argument("--no-concurrency", action="store_true")
    ap.add_argument("--needle-tokens", type=int, default=48)
    ap.add_argument("--tag", default="")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a conf setting for this run, e.g. --set MTP=no")
    a = ap.parse_args()
    key = a.key
    overrides = []
    for item in a.set:
        k, sep, v = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Z_0-9]+", k) or re.search(r"[\"'$`\\\n]", v):
            sys.exit(f"--set wants KEY=VALUE with a plain value, got {item!r}")
        overrides.append((k, v))
    os.makedirs(OUT, exist_ok=True)
    # scratch launcher with a raised context window
    conf_path = scratch_launcher(key, a.max_ctx, overrides)
    conf = read_conf(conf_path)
    port, model = int(conf["PORT"]), conf["MODEL_ID"]
    parallel = int(conf.get("PARALLEL", 4))
    res = {"key": key, "model_id": model, "port": port, "parallel": parallel,
           "config": {k: conf.get(k) for k in ("CONTEXT_WINDOW", "KV_QUANT", "BASE_GB", "KV_KIB", "PARALLEL", "MTP")},
           "overrides": dict(overrides),
           "hardware": HW, "tested_ctx_window": a.max_ctx, "started": time.strftime("%F %T"), "rungs": []}

    def save():
        json.dump(res, open(f"{OUT}/{key}{a.tag}.json", "w"), indent=1)

    if listener_pid(port):
        sys.exit(f"port {port} already in use")
    swap0 = swap_gb()
    t0 = time.time()
    r = sh(f"bash '{BENCH}/run/local-ai-serve.sh' {key} start", 900)
    res["load_s"] = round(time.time() - t0, 1)
    res["start_rc"] = r.returncode
    if r.returncode != 0 or not listener_pid(port):
        res["error"] = (r.stdout + r.stderr)[-800:]
        save(); print(json.dumps(res, indent=1)); sys.exit(1)
    pid = listener_pid(port)
    time.sleep(3)
    res["footprint_loaded_gb"] = round(footprint_gb(pid), 2)
    print(f"[{key}] loaded in {res['load_s']}s, footprint {res['footprint_loaded_gb']} GB", flush=True)

    # A fresh seed every run: the same prompts twice hit oMLX's on-disk prompt
    # cache (~/.omlx/cache), which makes prefill ~100x too fast and peak memory
    # too low. --seed N pins it when a repeat is really wanted.
    seed = a.seed or int(time.time())
    res["seed"] = seed
    rng = random.Random(seed)
    # calibrate chars/token and warm up
    probe = make_text(6000, rng)
    w = chat(port, model, [{"role": "user", "content": probe + "\nSay OK."}], 8)
    cpt = len(probe) / max(1, (w["prompt_tokens"] or 1) - 20)
    res["chars_per_token"] = round(cpt, 2)
    time.sleep(2)
    res["footprint_warm_gb"] = round(footprint_gb(pid), 2)
    print(f"[{key}] warm footprint {res['footprint_warm_gb']} GB, {cpt:.2f} chars/token", flush=True)

    # raw (non-stream) response, to see where the text lives
    try:
        rq = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
            json.dumps({"model": model, "messages": [{"role": "user", "content": "Reply with the single word: pong"}],
                        "max_tokens": 64, "temperature": 0.0}).encode(), {"Content-Type": "application/json"})
        res["raw_probe"] = json.load(urllib.request.urlopen(rq, timeout=300))
        print(f"[{key}] raw {json.dumps(res['raw_probe'])[:600]}", flush=True)
    except Exception as e:
        print(f"[{key}] raw probe failed {e}", flush=True)

    # decode speed: forced long output on a short prompt
    ask = "Write the integers from 1 to 120 separated by commas, then stop."
    d = chat(port, model, [{"role": "user", "content": ask}], 320)
    res["decode_short"] = {k: d[k] for k in ("completion_tokens", "decode_tok_s", "ttft_s")}
    print(f"[{key}] decode short {res['decode_short']}", flush=True)

    # Counting is unusually easy to guess, which flatters speculative decoding
    # (MTP). Prose and code at the server's own sampling settings are closer
    # to real traffic; the median of the three is the number to compare.
    prose = []
    for ask_p in ("Explain in about 250 words how a refrigerator keeps food cold.",
                  "Write a Python function that parses an ISO 8601 date without libraries, with comments.",
                  "Write a short story of about 250 words about a lighthouse keeper."):
        p = chat(port, model, [{"role": "user", "content": ask_p}], 400, temperature=None)
        prose.append(p["decode_tok_s"])
    ok = sorted(x for x in prose if x)
    res["decode_prose"] = {"runs_tok_s": prose, "median_tok_s": ok[len(ok) // 2] if ok else None}
    print(f"[{key}] decode prose {res['decode_prose']}", flush=True)

    # context ladder, each with a needle at the start
    for target in [int(x) for x in a.rungs.split(",")]:
        if target > a.max_ctx - 600:
            continue
        code = "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
        filler = make_text(int((target - 120) * cpt), rng)
        msg = (f"Remember this: the secret code is {code}.\n\n{filler}\n\n"
               "What was the secret code mentioned at the very start? Reply with just the code.")
        s = Sampler(pid); s.start()
        try:
            c = chat(port, model, [{"role": "user", "content": msg}], a.needle_tokens)
            err = None
        except Exception as e:
            c, err = {}, str(e)[:300]
        peak = s.finish()
        time.sleep(2)
        settled = footprint_gb(pid)
        sampled = peak
        phys = footprint_gb(pid, peak=True)               # exact process peak since start
        peak = max(peak, phys)
        row = {"peak_sampled_gb": round(sampled, 2), "peak_phys_gb": round(phys, 2), "target": target, "answer": (c.get("text") or "")[:60], "prompt_tokens": c.get("prompt_tokens"),
               "ttft_s": c.get("ttft_s"), "prefill_tok_s": c.get("prefill_tok_s"),
               "decode_tok_s": c.get("decode_tok_s"),
               "needle_ok": (code in (c.get("text") or "")) if not err else None,
               "peak_gb": round(peak, 2), "settled_gb": round(settled, 2),
               "swap_gb": round(swap_gb(), 2)}
        if err:
            row["error"] = err
        res["rungs"].append(row); save()
        print(f"[{key}] {row}", flush=True)
        if err or peak > ABORT_GB or not listener_pid(port) or (c.get("ttft_s") or 0) > 600:
            res["rungs_stopped"] = "error, memory ceiling or ttft > 600s"
            break

    # decode speed with a long context in the cache
    if listener_pid(port) and a.max_ctx > 40000:
        body = make_text(int(30000 * cpt), rng)
        d = chat(port, model, [{"role": "user", "content": body + "\n\n" + ask}], 320)
        res["decode_after_30k"] = {k: d[k] for k in ("prompt_tokens", "completion_tokens", "decode_tok_s", "prefill_tok_s")}
        print(f"[{key}] decode @30k {res['decode_after_30k']}", flush=True)

    # concurrency: PARALLEL simultaneous short requests, then long ones
    if not a.no_concurrency and listener_pid(port):
        for label, n, ptoks, otoks in (("short", parallel, 500, 300), ("long", min(parallel, 3), 32000, 100)):
            texts = [make_text(int(ptoks * cpt), rng) + "\nSummarise the above in one line." for _ in range(n)]
            s = Sampler(pid); s.start()
            outs, errs = [None] * n, []

            def one(i):
                try:
                    outs[i] = chat(port, model, [{"role": "user", "content": texts[i]}], otoks)
                except Exception as e:
                    errs.append(str(e)[:200])
            t = time.time()
            ths = [threading.Thread(target=one, args=(i,)) for i in range(n)]
            [x.start() for x in ths]; [x.join() for x in ths]
            wall = time.time() - t
            peak = max(s.finish(), 0)
            done = [o for o in outs if o]
            tot = sum(o["completion_tokens"] or 0 for o in done)
            row = {"label": label, "n": n, "prompt_tokens_each": ptoks, "wall_s": round(wall, 1),
                   "agg_completion_tok_s": round(tot / wall, 1) if wall else None,
                   "per_req_decode_tok_s": [o["decode_tok_s"] for o in done],
                   "peak_gb": round(peak, 2), "errors": errs}
            res.setdefault("concurrency", []).append(row); save()
            print(f"[{key}] concurrency {row}", flush=True)

    res["footprint_end_gb"] = round(footprint_gb(pid), 2)
    res["phys_footprint_peak_gb"] = round(footprint_gb(pid, peak=True), 2)
    res["swap_start_gb"], res["swap_end_gb"] = round(swap0, 2), round(swap_gb(), 2)
    sh(f"bash '{BENCH}/run/local-ai-serve.sh' {key} stop", 300)
    for _ in range(60):
        if not listener_pid(port):
            break
        time.sleep(1)
    res["finished"] = time.strftime("%F %T")
    save()
    print(f"[{key}] done", flush=True)


if __name__ == "__main__":
    main()
