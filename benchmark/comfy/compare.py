#!/usr/bin/env python3
"""Join two comfy_bench.py result files into a side-by-side comparison.

usage: compare.py OURS.json HIS.json [-o compare.json]

Prints a markdown table (case, seconds each side, speed ratio, memory) and
writes the same data as JSON. The two files come from different machines but
must cover the same case names; a case missing on one side shows as "-".
`friend_seconds` from cases.json (Sean's registry estimate) is shown as a
third column when present, so the table is useful even before his real run
arrives. The comparable number is `exec_s` (ComfyUI's own clock: model load
+ sampling + decode, no upload/queue overhead) when both sides have it;
wall time is the fallback. A `--repeat` warm run is usually a ComfyUI
node-cache hit on both machines (~0.1-2 s), so warm/warm ratios are
meaningless unless a side really re-sampled. Memory columns differ in kind
(Mac: system rise + process tree + GPU alloc; Windows: VRAM + system), so
they are printed but not ratioed.
"""
import argparse, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load(path):
    doc = json.load(open(path))
    return doc, {r["case"]: r for r in doc.get("runs", [])}


def fmt(x, nd=1):
    return f"{x:.{nd}f}" if isinstance(x, (int, float)) else "-"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ours")
    ap.add_argument("his")
    ap.add_argument("-o", "--out", default="")
    args = ap.parse_args()

    a_doc, a = load(args.ours)
    b_doc, b = load(args.his)
    cases = json.load(open(os.path.join(HERE, "cases.json")))["cases"]
    names = [c["name"] for c in cases if c["name"] in a or c["name"] in b]
    fam = {c["name"]: c["family"] for c in cases}
    friend = {c["name"]: c.get("friend_seconds") for c in cases}

    rows = []
    for n in names:
        ra, rb = a.get(n), b.get(n)
        sa = ra.get("wall_s") if ra and ra.get("status") == "done" else None
        sb = rb.get("wall_s") if rb and rb.get("status") == "done" else None
        wa, wb = (ra or {}).get("warm_s"), (rb or {}).get("warm_s")      # from --repeat 2
        ea, eb = (ra or {}).get("exec_s"), (rb or {}).get("exec_s")      # ComfyUI's own clock
        # exec_s first: load + sampling + decode, no queue/upload overhead, and a
        # --repeat warm run is usually a ComfyUI node-cache hit (~0.1-2 s on both
        # machines), so warm/warm ratios are meaningless unless a side really
        # re-sampled. Then warm, then wall. ratio = his / our; >1 = we are faster.
        ratio = (round(eb / ea, 3) if ea and eb
                 else round(wb / wa, 2) if wa and wb
                 else round(sb / sa, 2) if sa and sb else None)
        rows.append({"case": n, "family": fam.get(n),
                     "our_s": sa, "his_s": sb, "our_warm_s": wa, "his_warm_s": wb,
                     "our_exec_s": (ra or {}).get("exec_s"), "his_exec_s": (rb or {}).get("exec_s"),
                     "his_est_s": friend.get(n), "speed_ratio_his_over_our": ratio,
                     "our_status": ra.get("status") if ra else None,
                     "his_status": rb.get("status") if rb else None,
                     "our_mem": (ra or {}).get("mem"), "his_mem": (rb or {}).get("mem"),
                     "our_cold": (ra or {}).get("cold"), "his_cold": (rb or {}).get("cold")})

    print(f"our side:   {a_doc.get('host')} comfyui {a_doc.get('comfyui_version')} ({args.ours})")
    print(f"his side:   {b_doc.get('host')} comfyui {b_doc.get('comfyui_version')} ({args.his})")
    print("ratio = his / our exec_s when both sides have it (else warm, else wall); >1 means this Mac is faster\n")
    print("| case | family | our wall s | our exec s | his wall s | his exec s | his est s | ratio | our mem (sys+tree GB) | his mem (vram GB) |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        om = r["our_mem"] or {}
        hm = r["his_mem"] or {}
        mem_o = "-".join(str(x) for x in (om.get("system_rise_gb"), om.get("tree_peak_gb")) if x) or "-"
        mem_h = str(hm.get("vram_peak_gb") or hm.get("gpu_alloc_peak_gb") or "-")
        print(f"| {r['case']} | {r['family']} | {fmt(r['our_s'])} | {fmt(r['our_exec_s'])} | {fmt(r['his_s'])} | "
              f"{fmt(r['his_exec_s'])} | {fmt(r['his_est_s'], 0)} | {fmt(r['speed_ratio_his_over_our'], 3)} | {mem_o} | {mem_h} |")

    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.ours)), "comfy-compare.json")
    json.dump({"our": args.ours, "his": args.his, "our_host": a_doc.get("host"),
               "his_host": b_doc.get("host"), "rows": rows}, open(out, "w"), indent=1)
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
