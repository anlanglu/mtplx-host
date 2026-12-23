#!/usr/bin/env python3
"""Turn benchmark results into BASE_GB / KV_KIB / CONTEXT_WINDOW for the confs.

usage: fit.py [--host M5Max-128GB] [--budget 100] [--apply] [--max-cold-s 300]

Reads results/<host>/<model>*.json (default: this machine's folder) and, for
every model, prints what to put in model-config/<model>.conf. With --apply it
rewrites those three lines in the confs.

The router reserves, per request,
    base + tokens * KV_KIB * 1024 * 1.10 + 256 MiB
so the fit chooses numbers that keep that line ABOVE every measured peak
(plus --headroom GB), instead of describing the average:

  KV_KIB    least-squares slope of peak footprint vs prompt tokens over the
            points >= 30k tokens (below that the curve is dominated by the
            one-off prefill working memory), converted to KiB/token and
            divided by the router's 1.10 safety factor.
  BASE_GB   the smallest base for which the line clears every measured peak
            + headroom, rounded up to 0.5 GB. It is the model's footprint
            UNDER LOAD (weights + prefill scratch), not the idle footprint.
  CONTEXT_WINDOW  the largest rung of this ladder that
            - passed the planted-code retrieval test at every size up to it
              (if the top rung failed, 1/1.5 of the last passing size),
            - has a full-window reservation <= budget - 1 GB (a request that
              big could never be admitted otherwise),
            - has a cold prefill under --max-cold-s (interpolated from the
              measured prefill speed), and
            - is within caps.json for that model (documented hard limits).
"""
import argparse, glob, json, math, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
LADDER = [16384, 32768, 49152, 65536, 98304, 131072, 163840, 196608, 229376, 262144]
ROUTER_SAFETY = 1.10
OVERHEAD_GB = 256 * 1024 * 1024 / 1e9


def lstsq(pts):
    n = len(pts)
    sx = sum(x for x, _ in pts); sy = sum(y for _, y in pts)
    sxx = sum(x * x for x, _ in pts); sxy = sum(x * y for x, y in pts)
    d = n * sxx - sx * sx
    return (n * sxy - sx * sy) / d if d else 0.0


def load(host_dir, key, reasoner=False):
    """Rungs from every results file of one model, newest data wins per target."""
    rungs, base = {}, {}
    # Only this model's files: <key>.json and <key>_<tag>.json (a bare "<key>*"
    # would also read gemma4u*.json as gemma4's, qwen4ou8*.json as qwen4ou's).
    files = glob.glob(os.path.join(host_dir, f"{key}.json")) + glob.glob(os.path.join(host_dir, f"{key}_*.json"))
    for f in sorted(files):
        r = json.load(open(f))
        if f.endswith(f"{key}.json"):
            base = r
        for x in r.get("rungs", []):
            if not x.get("prompt_tokens"):
                continue
            t = x["target"]
            prev = rungs.get(t)
            peak = x.get("peak_sampled_gb") or x.get("peak_gb")
            # A reasoning model that ran out of output tokens before answering is
            # inconclusive (caps.json: "reasoner"); anything else that misses failed.
            ok = True if x.get("needle_ok") else (None if reasoner and not (x.get("answer") or "").strip() else False)
            row = {"tokens": x["prompt_tokens"], "peak": peak, "ok": ok,
                   "prefill": x.get("prefill_tok_s"), "target": t}
            if prev:                      # merge a re-run (e.g. longer answer budget)
                row["ok"] = True if (prev["ok"] or row["ok"]) else (None if None in (prev["ok"], row["ok"]) else False)
                row["peak"] = max(prev["peak"] or 0, row["peak"] or 0)
                row["prefill"] = row["prefill"] or prev["prefill"]
            rungs[t] = row
    return base, sorted(rungs.values(), key=lambda r: r["tokens"])


def fit_model(key, base_res, rungs, a, caps):
    idle = base_res.get("footprint_warm_gb") or base_res.get("footprint_loaded_gb") or 0
    pts = [(r["tokens"], r["peak"]) for r in rungs if r["peak"]]
    big = [p for p in pts if p[0] >= 30000] or pts
    slope = max(lstsq(big), 0.0) if len(big) >= 2 else 0.0           # GB per token
    kib_raw = slope * 1e9 / 1024
    kib = math.ceil(kib_raw / ROUTER_SAFETY)
    eff = kib * 1024 * ROUTER_SAFETY / 1e9                           # what the router will add per token
    need = max(p - eff * t - OVERHEAD_GB for t, p in pts) + a.headroom
    base = math.ceil(max(need, idle) * 2) / 2

    def reserve(ctx):
        return base + ctx * eff + OVERHEAD_GB

    # retrieval ceiling
    ok_upto = 0
    for r in rungs:
        if r["ok"] is False:
            break
        if r["ok"]:
            ok_upto = r["tokens"]
    top_failed = any(r["ok"] is False for r in rungs)
    ceiling = ok_upto / 1.5 if top_failed else float("inf")
    # cold prefill ceiling
    with_speed = [r for r in rungs if r["prefill"]]

    def cold_s(ctx):
        """Cold prefill seconds at ctx, from the measured speed nearest above it."""
        if not with_speed:
            return 0.0
        near = next((r for r in with_speed if r["tokens"] >= ctx * 0.9), with_speed[-1])
        return ctx / near["prefill"]
    slow = min((r["prefill"] for r in with_speed), default=None)
    cap = caps.get(key, {}).get("max_context", float("inf"))
    tested = max((r["target"] for r in rungs), default=0)
    why = []
    best = 0
    for c in LADDER:
        if c > tested * 1.05:
            why.append(f"not tested beyond {tested}"); break
        if c > ceiling:
            why.append(f"retrieval failed above ~{int(ok_upto)}"); break
        if reserve(c) > a.budget - 1.0:
            why.append(f"{c} would reserve {reserve(c):.1f} GB, more than the budget {a.budget:g} less 1 GB"); break
        if cold_s(c) > a.max_cold_s:
            why.append(f"cold prefill at {c} would take {cold_s(c):.0f}s (> {a.max_cold_s:g}s)"); break
        if c > cap:
            why.append(f"capped by caps.json: {caps[key].get('why','')}"); break
        best = c
    return {"idle_gb": idle, "base_gb": base, "kv_kib": kib, "kv_kib_raw": round(kib_raw, 1),
            "context": best, "full_reserve_gb": round(reserve(best), 1) if best else None,
            "limited_by": why[-1] if why else "ladder top", "tested_up_to": tested,
            "retrieval_ok_up_to": int(ok_upto), "slowest_prefill_tok_s": slow}


def default_budget():
    """The router's budget: env override, else the constant in local-ai-router.py."""
    if os.environ.get("LOCAL_AI_ROUTER_BUDGET_GB"):
        return float(os.environ["LOCAL_AI_ROUTER_BUDGET_GB"])
    m = re.search(r"(?m)^DEFAULT_BUDGET_GB\s*=\s*([0-9.]+)", open(os.path.join(REPO, "local-ai-router.py")).read())
    return float(m.group(1)) if m else 100.0


def apply_conf(key, res):
    path = os.path.join(REPO, "model-config", f"{key}.conf")
    s = open(path).read()
    for name, val in (("BASE_GB", res["base_gb"]), ("KV_KIB", res["kv_kib"]), ("CONTEXT_WINDOW", res["context"])):
        if re.search(rf"(?m)^{name}=", s):
            s = re.sub(rf"(?m)^{name}=.*$", f"{name}={val:g}" if name != "CONTEXT_WINDOW" else f"{name}={val}", s)
        else:
            s += f"\n{name}={val}\n"
    open(path, "w").write(s)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", help="results subfolder (default: this machine)")
    ap.add_argument("--budget", type=float, help="router memory budget in GB (default: LOCAL_AI_ROUTER_BUDGET_GB or the router's default)")
    ap.add_argument("--headroom", type=float, default=1.5, help="GB the reservation must clear every measured peak by")
    ap.add_argument("--max-cold-s", type=float, default=300.0)
    ap.add_argument("--apply", action="store_true", help="rewrite BASE_GB/KV_KIB/CONTEXT_WINDOW in model-config/*.conf")
    a = ap.parse_args()
    sys.path.insert(0, HERE)
    if not a.host:
        import bench
        a.host = bench.host_id()
    host_dir = os.path.join(HERE, "results", a.host)
    if a.budget is None:
        a.budget = default_budget()
    if not os.path.isdir(host_dir):
        sys.exit(f"no results in {host_dir}; run benchmark/run.sh on this machine first "
                 f"(or pass --host to use another machine's results)")
    caps = json.load(open(os.path.join(HERE, "caps.json"))) if os.path.exists(os.path.join(HERE, "caps.json")) else {}
    out = {}
    print(f"results: {host_dir}   budget {a.budget:g} GB   headroom {a.headroom:g} GB\n")
    print(f"{'model':<10}{'idle':>7}{'BASE_GB':>9}{'KV_KIB':>8}{'CONTEXT':>9}{'full reserve':>14}  limited by")
    for f in sorted(glob.glob(os.path.join(host_dir, "*.json"))):
        key = os.path.basename(f)[:-5]
        if key.startswith("media-") or "_" in key or not os.path.exists(os.path.join(REPO, "model-config", f"{key}.conf")):
            continue
        base_res, rungs = load(host_dir, key, caps.get(key, {}).get("reasoner", False))
        if not rungs:
            continue
        r = fit_model(key, base_res, rungs, a, caps)
        out[key] = r
        print(f"{key:<10}{r['idle_gb']:>7.1f}{r['base_gb']:>9.1f}{r['kv_kib']:>8}{r['context']:>9}"
              f"{(r['full_reserve_gb'] or 0):>12.1f} GB  {r['limited_by']}")
        if a.apply:
            apply_conf(key, r)
    media = {}
    for f in sorted(glob.glob(os.path.join(host_dir, "media-*.json"))):
        m = json.load(open(f))
        print(f"\n{m['service']} jobs (LEASE_GB in local-ai-{m['service']}-service.py; not applied automatically)")
        for r in m["runs"]:
            if r.get("status") != "done":
                print(f"  {r['case']:<14} {r.get('status')}: {r.get('error')}")
                continue
            peak = max(r["tree_peak_gb"], r["system_rise_gb"], r.get("gpu_alloc_rise_gb", 0))
            rec = math.ceil(peak + a.headroom + 0.5)
            media.setdefault(m["service"], {})[r["case"]] = {"peak_gb": peak, "recommended_lease_gb": rec,
                                                              "configured_lease_gb": r.get("configured_lease_gb"), "wall_s": r["wall_s"]}
            print(f"  {r['case']:<14} peak {peak:6.1f} GB  took {r['wall_s']:7.0f}s  "
                  f"lease now {r.get('configured_lease_gb')}  recommended {rec}")
    out["media"] = media
    json.dump(out, open(os.path.join(host_dir, "recommended.json"), "w"), indent=1)
    print("\nwrote", os.path.join(host_dir, "recommended.json"))
    if a.apply:
        print("applied to model-config/*.conf; also update CONTEXT in the client installers "
              "(local-ai-client-install.sh/.ps1) and restart the router when it is idle.")
    else:
        print("dry run; add --apply to write the confs.")


if __name__ == "__main__":
    main()
