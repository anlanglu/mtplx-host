#!/usr/bin/env python3
"""Run the quick cases on MLX (mflux) instead of ComfyUI, same prompts, sizes, steps, guidance and seed.

Why: ComfyUI's math runs on PyTorch's MPS backend; mflux runs the same models natively on MLX. This
measures the same work both ways so the faster engine can be chosen per family, with the images
saved for a side-by-side quality check (MLX and PyTorch draw different noise for the same seed, so
compositions differ the way two seeds do; quality is what should match).

Records use comfy_bench.py's shape (exec_s, status, outputs, mem, notes, chat_overlap), so
compare.py joins them with ComfyUI or S.'s results. exec_s is the whole mflux process: start,
weight load, sampling, decode, save — the same cold-start scope as a ComfyUI cold exec_s.

  python3 comfy/mlx_bench.py --models ~/.local_ai/mflux/models            # every case with a model present
  python3 comfy/mlx_bench.py --only qwen_2_1_quality_text_to_image --retry-contended 3
  python3 comfy/mlx_bench.py --list

Models are local copies of the official Hugging Face repos (benchmark/comfy/fetch_models.sh --repo
OWNER/NAME --to DIR/NAME): Qwen/Qwen-Image-2.1, briaai/Fibo-2.0-dev, ideogram-ai/ideogram-4-fp8.
"""
import argparse, json, os, re, subprocess, sys, tempfile, time, urllib.request

SUITE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SUITE)
import comfy_bench as cb  # noqa: E402  (router guard, chat_overlap, wait_quiet, hwinfo)

# case -> how to run it on mflux. "dir" is the model folder under --models; values come from cases.json.
MLX_CASES = {
    "qwen_2_1_quality_text_to_image": {
        "cli": "mflux-generate-qwen-2.1", "dir": "Qwen-Image-2.1", "base": "qwen-image-2.1",
        "args": lambda v: ["--prompt", v["prompt"], "--steps", str(v["steps"]), "--guidance", str(float(v["cfg"])),
                           "--width", "1024", "--height", "1024"]
                          + (["--negative-prompt", v["negative_prompt"]] if v.get("negative_prompt") else []),
        "note": "1:1 1MP = 1024x1024 (ComfyUI ResolutionSelector, multiple 8); guidance 1 = no negative pass, as cfg 1",
    },
    "fibo_2_0_dev_text_to_image": {
        "cli": "mflux-generate-fibo2", "dir": "Fibo-2.0-dev", "base": "fibo2",
        "args": lambda v: ["--prompt", v["prompt"], "--negative-prompt", v["negative_prompt"],
                           "--steps", str(v["steps"]), "--guidance", str(float(v["cfg"])),
                           "--width", str(v["width"]), "--height", str(v["height"])],
        "note": "JSON caption + the kit's JSON negative prompt, 50 steps, guidance 5",
    },
    "ideogram_v4_text_to_image": {
        "cli": "mflux-generate-ideogram4", "dir": "ideogram-4-fp8", "base": "ideogram4",
        "args": lambda v: ["--prompt", v["prompt"], "--width", "1024", "--height", "1024"],
        "note": "default preset V4_DEFAULT_20 (20 steps, guidance schedule, both transformers) ~ the kit's "
                "'Default' preset with DualModelGuider cfg 7 -> 3 for the last 30%",
    },
}


def run_one(case, spec, models, venv_bin, outdir):
    v = case["values"]
    out = os.path.join(outdir, case["name"] + ".png")
    model_dir = os.path.join(models, spec["dir"])
    cmd = [os.path.join(venv_bin, spec["cli"]), "--model", model_dir, "--base-model", spec["base"],
           "--seed", str(v.get("seed", case.get("seed", 12345))), "--output", out] + spec["args"](v)
    rec = {"case": case["name"], "family": case["family"], "job_type": case["job_type"], "seed": case.get("seed"),
           "values": v, "engine": "mflux", "status": "error", "error": None, "outputs": [],
           "notes": [spec["note"]], "cli": [os.path.basename(cmd[0])] + [a if len(a) < 120 else a[:117] + "..."
                                                                         for a in cmd[1:]]}
    if not os.path.isdir(model_dir):
        rec["error"] = f"model folder missing: {model_dir}"
        return rec
    if os.path.exists(out):
        os.remove(out)
    t0 = time.time()
    # /usr/bin/time -l: macOS reports the process's peak memory footprint (MLX GPU memory included)
    p = subprocess.run(["/usr/bin/time", "-l"] + cmd, capture_output=True, text=True)
    wall = time.time() - t0
    log = (p.stdout or "") + (p.stderr or "")
    m = re.search(r"(\d+)\s+peak memory footprint", log)
    rec["mem"] = {"sampler": "macos-time", "peak_footprint_gb": round(int(m.group(1)) / 1e9, 2) if m else None}
    rec["exec_s"] = rec["wall_s"] = round(wall, 1)
    overlap = cb.chat_overlap(t0, time.time())
    if overlap is not None:
        rec["chat_overlap"] = overlap
    if p.returncode == 0 and os.path.isfile(out):
        rec["status"] = "done"
        rec["outputs"] = [out]
    else:
        tail = [ln for ln in log.splitlines() if ln.strip() and "peak memory" not in ln and not re.match(r"\s+\d+\s+\w", ln)]
        rec["error"] = (" | ".join(tail[-4:]) or f"exit {p.returncode}")[:1200]
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default=os.path.expanduser("~/.local_ai/mflux/models"))
    ap.add_argument("--venv-bin", default=os.path.expanduser("~/.local_ai/mflux/.venv/bin"))
    ap.add_argument("--outdir", default=os.path.expanduser("~/.local_ai/mflux/out"))
    ap.add_argument("--only", default="", help="case name(s), comma-separated")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--retry-contended", type=int, default=0, metavar="N")
    ap.add_argument("--comfy-base", default="http://127.0.0.1:8188", help="unloaded first so it holds no memory")
    ap.add_argument("--force", action="store_true",
                    help="skip the router-idle guard and the quiet waits (each record still carries chat_overlap); "
                         "for paired runs on a host whose chat never goes quiet")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    cases = [c for c in json.load(open(cb.CASES))["cases"] if c["name"] in MLX_CASES]
    if args.only:
        want = {w.strip() for w in args.only.split(",")}
        cases = [c for c in cases if c["name"] in want]
    if args.list:
        for c in cases:
            d = os.path.join(args.models, MLX_CASES[c["name"]]["dir"])
            print(f"{c['name']:44s} {MLX_CASES[c['name']]['cli']:28s} {'ok' if os.path.isdir(d) else 'MISSING ' + d}")
        return
    hw = cb.hwinfo()
    out = args.out or os.path.join(SUITE, "..", "results", cb.host_id(hw), "mlx-quick.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    os.makedirs(args.outdir, exist_ok=True)
    ok, why = cb.router_idle()
    if ok is False and not args.force:
        if not args.retry_contended:
            sys.exit(f"router not idle ({why}); pass --retry-contended N to wait for a quiet router")
        print(f"router busy ({why}); waiting for 60 s of quiet ...", flush=True)
        cb.wait_quiet(60, 14400)
    try:
        ver = subprocess.run([os.path.join(args.venv_bin, "python"), "-c",
                              "import importlib.metadata as m; print(m.version('mflux'), m.version('mlx'))"],
                             capture_output=True, text=True).stdout.split()
    except OSError:
        ver = []
    blob = {"suite": "comfy-quick-on-mlx", "engine": "mflux", "mflux": ver[0] if ver else None,
            "mlx": ver[1] if len(ver) > 1 else None, "host": cb.host_id(hw), "hardware": hw,
            "started": time.strftime("%F %T"), "runs": []}
    for case in cases:
        spec = MLX_CASES[case["name"]]
        if args.retry_contended and not args.force:
            cb.wait_quiet(30)
        try:
            cb.unload(args.comfy_base)        # ComfyUI keeps models resident; give MLX the same clean slate
        except Exception:  # noqa: BLE001 — ComfyUI down is fine
            pass
        print(f"[{case['family']}] {case['name']} on {spec['cli']} ...", flush=True)
        rec = run_one(case, spec, args.models, args.venv_bin, args.outdir)
        tries = []
        while rec.get("chat_overlap") and rec["status"] == "done" and len(tries) < args.retry_contended:
            tries.append({k: rec.get(k) for k in ("exec_s", "chat_overlap")})
            print(f"  contended ({rec['chat_overlap']} chat request(s)); waiting for quiet, retry {len(tries)}", flush=True)
            cb.wait_quiet()
            rec = run_one(case, spec, args.models, args.venv_bin, args.outdir)
        if tries:
            rec["contended_tries"] = tries
        blob["runs"].append(rec)
        blob["finished"] = time.strftime("%F %T")
        json.dump(blob, open(out, "w"), indent=1)
        print(f"  -> {rec['status']} {rec.get('exec_s')}s peak {rec.get('mem', {}).get('peak_footprint_gb')} GB"
              + (f" ERROR {rec['error']}" if rec.get("error") else ""), flush=True)
    print(f"-> {out}")


if __name__ == "__main__":
    main()
