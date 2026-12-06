#!/usr/bin/env python3
"""Generate cases.json from Sean's comfyui-agent-kit registry.

The bench definition must be machine-independent: both machines run the same
21 workflows with the same prompts, seeds and sizes, so the only variable is
the hardware. This script reads the kit's mcp_registry.json (paths, targets,
defaults, typical_seconds) and writes cases.json — the file comfy_bench.py
actually consumes. cases.json is committed; the kit is NOT needed at bench
time (workflow graphs are vendored under workflows/).

usage: make_cases.py [--kit DIR] [--out cases.json]

Kit defaults for the pinned set: --kit defaults to $COMFY_KIT or
~/Downloads/comfyui-agent-kit-v2. Re-run after a kit update and commit the
diff (friend_seconds and the targets move with the registry).
"""
import argparse, json, os, sys, time

# Bench vocabulary — the same prompts the host benchmark already uses
# (media.py: teapot / paper boat), so the two suites stay comparable.
TEAPOT = "A red ceramic teapot on a wooden table, studio light"
EDIT = "Change the teapot from red to blue, keep everything else the same"
INSPIRED = ("Using this picture as the style and composition reference, "
            "make a winter scene with the same layout")
BOAT = "A paper boat drifting on a pond, gentle ripples, overcast light"
BOAT_MOTION = ("The paper boat drifts slowly across the pond, gentle ripples, "
               "slow push-in camera")
OUTPANT = ("The pond and far shore continue naturally on both sides, "
           "calm water, overcast sky")

# Fibo and Ideogram want structured JSON captions, not sentences (kit README
# section 9). Ideogram's key order matters; bbox is [y_min, x_min, y_max, x_max]
# on a 0-1000 scale.
FIBO_PROMPT = json.dumps({
    "short_description": "A red ceramic teapot on a wooden table",
    "objects": [{"description": "a glossy red ceramic teapot", "location": "center"}],
    "background_setting": "wooden table",
    "lighting": {"conditions": "studio light"},
    "aesthetics": {"composition": "centered"},
})
IDEOGRAM_PROMPT = json.dumps({
    "high_level_description": "A red ceramic teapot on a wooden table",
    "style_description": {
        "aesthetics": "clean product photo",
        "lighting": "soft studio light",
        "photo": "50mm lens, shallow depth of field",
        "medium": "photograph",
    },
    "compositional_deconstruction": {
        "background": "plain wooden table, blurred",
        "elements": [{"type": "obj", "bbox": [250, 300, 800, 700],
                      "desc": "a single glossy red ceramic teapot"}],
    },
})

PROMPTS = {  # per workflow; falls back to the job-type default below
    "fibo_2_0_dev_text_to_image": FIBO_PROMPT,
    "ideogram_v4_text_to_image": IDEOGRAM_PROMPT,
    "qwen_2_1_quality_image_editing_2_image_slots": EDIT,
    "qwen_2_1_turbo_image_editing": EDIT,
    "minimax_h3_image_edit_built_in_template": EDIT,
    "qwen_2_1_quality_image_inspired_2_image_slots": INSPIRED,
    "flux_3_klein_image_inspired": INSPIRED,
    "krea_2_turbo_image_inspired_style_reference_lora": INSPIRED,
    "ltx_2_5_distilled_image_to_video_4090_defaults": BOAT_MOTION,
    "ltx_2_5_distilled_first_last_frame_to_video": BOAT_MOTION,
    "minimax_h3_image_to_video_built_in_template": BOAT_MOTION,
    "flux_fill_explore_32_9_outpaint_preview": OUTPANT,
    "flux_fill_generate_and_export_32_9_preview_5120x1440_7680x2160": OUTPANT,
}
JOB_TYPE_PROMPT = {"t2i": TEAPOT, "edit": EDIT, "inspiration": INSPIRED,
                   "t2v": BOAT, "i2v": BOAT_MOTION}

# Input-image fixtures, committed under fixtures/ (identical files on both
# machines, so both do exactly the same work). Generated once on the host
# with H3: sq = teapot 1024x1024, wide/wide2 = pond scenes 1344x768.
IMAGES = {
    "qwen_2_1_quality_image_editing_2_image_slots": {"image_1": "fixtures/fixture_sq.png"},
    "qwen_2_1_turbo_image_editing": {"image_1": "fixtures/fixture_sq.png"},
    "qwen_2_1_quality_image_inspired_2_image_slots": {"image_1": "fixtures/fixture_sq.png"},
    "flux_3_klein_image_inspired": {"reference_image": "fixtures/fixture_sq.png"},
    "krea_2_turbo_image_inspired_style_reference_lora": {"reference_image": "fixtures/fixture_sq.png"},
    "minimax_h3_image_edit_built_in_template": {"image": "fixtures/fixture_sq.png"},
    "minimax_h3_image_to_video_built_in_template": {"first_frame": "fixtures/fixture_sq.png"},
    "ltx_2_5_distilled_image_to_video_4090_defaults": {"first_frame": "fixtures/fixture_wide.png"},
    "ltx_2_5_distilled_first_last_frame_to_video": {"first_frame": "fixtures/fixture_wide.png",
                                                    "last_frame": "fixtures/fixture_wide2.png"},
    "flux_fill_explore_32_9_outpaint_preview": {"source_image": "fixtures/fixture_wide.png"},
    "flux_fill_generate_and_export_32_9_preview_5120x1440_7680x2160": {"source_image": "fixtures/fixture_wide.png"},
}

FAMILY = [  # first match wins; also the bench order (images first, videos last)
    ("qwen_image_2_1", ("qwen_2_1_",)),
    ("minimax_h3_image", ("minimax_h3_image_text", "minimax_h3_image_edit")),
    ("flux_3_klein", ("flux_3_klein_",)),
    ("krea_2", ("krea_2_",)),
    ("ming", ("ming_",)),
    ("fibo", ("fibo_",)),
    ("ideogram", ("ideogram_",)),
    ("flux_fill", ("flux_fill_",)),
    ("minimax_h3_video", ("minimax_h3_text_to_video", "minimax_h3_image_to_video")),
    ("ltx_2_5", ("ltx_2_5_",)),
]

# Parameters pinned to their registry default on every run, so both machines
# execute the identical graph even if a workflow file drifts. Everything else
# (model names, samplers, LoRA slots, region controls) stays as exported.
PIN = {
    "prompt", "negative_prompt", "seed", "steps", "cfg", "denoise",
    "duration_seconds", "fps", "step_preset", "turbo_lora_toggle",
    "prompt_enhancer_on", "prompt_upsampler_on", "region_enabled",
    "size_aspect_ratio", "size_megapixels", "size_multiple",
    "aspect_ratio", "megapixels", "width", "height",
    "reference_megapixels", "max_megapixels", "working_width", "working_height",
    "reference_style_strength", "guidance", "pad_left", "pad_right",
    "sampler", "scheduler", "sampler_stage_2",
}
SEED = 12345


def family_of(name):
    for fam, prefixes in FAMILY:
        if name.startswith(prefixes):
            return fam
    return "other"


def norm_targets(spec):
    """Replicates server.py _norm_param's target normalisation: a param is
    either {"targets": [...]} or a flat {"node"/"node_id"/"id", "input"/...}."""
    t = spec.get("targets")
    if t is None:
        t = [spec]
    out = []
    for x in (t if isinstance(t, list) else [t]):
        node = x.get("node", x.get("node_id", x.get("id")))
        inp = x.get("input", x.get("input_name", x.get("field")))
        if node is None or inp is None:
            sys.exit(f"param target needs node+input: {spec}")
        out.append({"node": str(node), "input": str(inp)})
    return out


def norm_default(spec, defaults, pname):
    return defaults.get(pname, spec.get("default"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", default=os.environ.get("COMFY_KIT")
                    or os.path.expanduser("~/Downloads/comfyui-agent-kit-v2"))
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "cases.json"))
    args = ap.parse_args()

    reg = json.load(open(os.path.join(args.kit, "mcp_registry.json")))
    entries = {w["name"]: w for w in reg["workflows"]}
    if len(entries) != len(reg["workflows"]):
        sys.exit("duplicate workflow names in registry")

    cases, seen = [], set()
    for fam, _ in FAMILY:
        for name, w in entries.items():
            if family_of(name) != fam or name in seen:
                continue
            seen.add(name)
            params = w.get("inputs", {})
            defaults = w.get("defaults") or {}
            values, targets = {}, {}
            prompt = PROMPTS.get(name) or JOB_TYPE_PROMPT.get(w.get("job_type", ""), TEAPOT)
            values["prompt"] = prompt
            if "prompt" in params:
                targets["prompt"] = norm_targets(params["prompt"])
            neg = params.get("negative_prompt")
            # qwen's negative defaults to ""; pin it explicitly. Fibo's JSON
            # template negative gets pinned to its registry default by the PIN
            # loop below — both machines run the identical value either way.
            if neg and name.startswith("qwen"):
                values["negative_prompt"] = norm_default(neg, defaults, "negative_prompt") or ""
                targets["negative_prompt"] = norm_targets(neg)
            if "seed" in params:
                values["seed"] = SEED
                targets["seed"] = norm_targets(params["seed"])
            for pname, spec in params.items():
                if pname in PIN and pname not in values and norm_default(spec, defaults, pname) is not None:
                    values[pname] = norm_default(spec, defaults, pname)
                    targets[pname] = norm_targets(spec)
            imgs = IMAGES.get(name, {})
            # EVERY image param gets its registry target — filled ones are
            # overwritten with the uploaded fixture, unfilled ones are what
            # apply_values uses to unlink the placeholder LoadImage node.
            for pname, spec in params.items():
                if pname in imgs or (isinstance(spec, dict)
                        and (spec.get("type") in ("image", "images")
                             or pname.startswith("image"))):
                    targets[pname] = norm_targets(spec)
            # every image/images param of the workflow: the runner unlinks the
            # LoadImage nodes of the optional ones it does not fill (replicates
            # server.py apply_values), so the list must be complete.
            img_params = [pname for pname, spec in params.items()
                          if (isinstance(spec, dict) and spec.get("type") in ("image", "images"))
                          or pname.startswith("image")]
            cases.append({
                "name": name,
                "family": fam,
                "job_type": w.get("job_type", "?"),
                "file": "workflows/" + w["api_file"],
                "friend_seconds": w.get("typical_seconds"),
                "seed": SEED,
                "values": values,
                "targets": targets,
                "images": imgs,
                "image_params": sorted(img_params),
                "notes": (w.get("notes") or "")[:200],
            })
    missing = set(entries) - seen
    if missing:
        sys.exit(f"no family matched: {sorted(missing)} — extend FAMILY in make_cases.py")

    doc = {"generated": time.strftime("%F %T"), "kit": os.path.basename(args.kit),
           "seed_policy": f"fixed seed {SEED} on every case, both machines",
           "cases": cases}
    json.dump(doc, open(args.out, "w"), indent=1, ensure_ascii=False)
    print(f"wrote {args.out}: {len(cases)} cases in {len({c['family'] for c in cases})} families")
    for c in cases:
        print(f"  {c['family']:16s} {c['name']:58s} {c['job_type']:12s} ~{c['friend_seconds']}s")


if __name__ == "__main__":
    main()
