#!/usr/bin/env python3
"""Decode a ComfyUI quantized .safetensors (fp8 / int8 / int8_convrot / w4a8) into plain bf16, once.

Why: on Apple GPUs (MPS) ComfyUI has no kernels for these formats, so it runs them through the
portable fallback that decodes every weight again on every forward pass. For a diffusion model
that is a cost per step; for a prompt-enhancer LLM that writes a long prompt token by token it is
~2 s per token (the 9B w4a8 upsamplers: 263 tokens = 9 min on the GPU, 29 min on the CPU). A bf16
copy is an ordinary model: no per-step decode, at 2x the size of int8 (about 4x for w4a8).

The values are exactly what ComfyUI's own decoder (comfy_kitchen's layout `dequantize`) produces
at run time, so this is the same model, just stored decoded. Layers that are not quantized are
copied byte for byte; the file keeps its keys, so ComfyUI detects it as the same model.

Run with ComfyUI's python (it imports ComfyUI's quant registry):

  ~/.local_ai/comfyui/.venv/bin/python mps_bf16.py MODELS/text_encoders/x_w4a8.safetensors
      -> writes MODELS/text_encoders/x_w4a8.mps_bf16.safetensors next to it
  ... mps_bf16.py SRC [DST] --check REF.safetensors   # compare against an official bf16 file
  ... mps_bf16.py SRC --dry-run                       # list what would be decoded

Not handled (refused, the file is left alone): nvfp4, mxfp8 and the other 4-bit tensor-core
formats; their Mac route is the int8 or bf16 file Comfy-Org publishes next to them.
"""
import argparse, json, os, struct, sys, time

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("src")
ap.add_argument("dst", nargs="?", default="")
ap.add_argument("--check", default="", help="official bf16 file: report per-layer error against it")
ap.add_argument("--dry-run", action="store_true")
ap.add_argument("--comfy", default=os.environ.get("COMFY_DIR", os.path.expanduser("~/.local_ai/comfyui/ComfyUI")))
args = ap.parse_args()
sys.argv = sys.argv[:1]                     # comfy.cli_args parses argv on import
sys.path.insert(0, args.comfy)

import torch                                 # noqa: E402
from safetensors import safe_open            # noqa: E402
import comfy.quant_ops as qo                 # noqa: E402  (registers comfy_kitchen ops + layouts)

GROUPED_BITS = {"asym_w4a8_int8": 4, "w3a8_int8": 3, "w5a8_int8": 5, "w6a8_int8": 6}
QUANT_EXTRAS = {"comfy_quant", "weight_scale", "weight_scale_2", "input_scale", "pre_quant_scale",
                "weight_s_rel", "weight_s_channel", "weight_codebook"}
ST_DTYPE = {torch.bfloat16: "BF16", torch.float16: "F16", torch.float32: "F32", torch.float64: "F64",
            torch.int8: "I8", torch.uint8: "U8", torch.int16: "I16", torch.int32: "I32", torch.int64: "I64",
            torch.bool: "BOOL", torch.float8_e4m3fn: "F8_E4M3", torch.float8_e5m2: "F8_E5M2"}


def decode(f, prefix, conf):
    """bf16 weight for one quantized layer, via the same layout class + params ComfyUI's loader builds."""
    w = f.get_tensor(prefix + ".weight")
    experts = w.shape[0] if w.ndim == 3 else None      # MoE: [E, out, in]; every op below is per row,
    if experts:                                         # so decode as [E*out, in] and fold back
        w = w.reshape(-1, w.shape[-1])

    def get(k):
        if f"{prefix}.{k}" not in KEYS:
            return None
        t = f.get_tensor(f"{prefix}.{k}")
        if experts and k in ("weight_scale", "weight_s_rel", "weight_s_channel") and t.ndim >= 2:
            t = t.reshape(-1, *t.shape[2:]) if t.ndim > 2 else t.reshape(-1)
        return t

    out = _decode(prefix, conf, w, get)
    return out.reshape(experts, -1, out.shape[-1]) if experts else out


def _decode(prefix, conf, w, get):
    fmt = conf.get("format")
    params = conf.get("params") if isinstance(conf.get("params"), dict) else {}
    algo = qo.QUANT_ALGOS.get(fmt)
    if algo is None:
        raise SystemExit(f"{prefix}: unknown format {fmt!r}")
    layout = qo.get_layout_class(algo["comfy_tensor_layout"])
    bf = torch.bfloat16
    if fmt in ("float8_e4m3fn", "float8_e5m2"):
        q = w.view(algo["storage_t"]) if w.dtype == torch.uint8 else w
        p = layout.Params(scale=get("weight_scale").float(), orig_dtype=bf, orig_shape=tuple(q.shape))
        return layout.dequantize(q, p)
    if fmt == "int8_tensorwise":
        p = layout.Params(scale=get("weight_scale"), orig_dtype=bf, orig_shape=tuple(w.shape),
                          convrot=bool(conf.get("convrot", params.get("convrot", False))),
                          convrot_groupsize=int(conf.get("convrot_groupsize", params.get("convrot_groupsize", 256))))
        return layout.dequantize(w, p)
    if fmt in GROUPED_BITS:
        bits = GROUPED_BITS[fmt]
        s_rel = get("weight_s_rel")
        if s_rel.dtype == torch.uint8:
            s_rel = s_rel.view(torch.float8_e4m3fn)
        n, k = w.shape[0], w.shape[1] * 8 // bits
        p = layout.Params(scale=s_rel, orig_dtype=bf, orig_shape=(n, k), s_channel=get("weight_s_channel"),
                          codebook=get("weight_codebook"),
                          group_size=int(conf.get("group_size", params.get("group_size", 16))),
                          convrot_groupsize=int(conf.get("convrot_groupsize", params.get("convrot_groupsize", 256))))
        return layout.dequantize(w, p)
    raise SystemExit(f"{prefix}: format {fmt} is not handled here (use the int8/bf16 file Comfy-Org publishes)")


def header_of(path):
    with open(path, "rb") as fh:
        n = struct.unpack("<Q", fh.read(8))[0]
        return json.loads(fh.read(n))


src = os.path.abspath(args.src)
stem = src[:-len(".safetensors")] if src.endswith(".safetensors") else src
dst = os.path.abspath(args.dst) if args.dst else stem + ".mps_bf16.safetensors"
meta = header_of(src).get("__metadata__", {}) or {}

with safe_open(src, framework="pt", device="cpu") as f:
    KEYS = list(f.keys())
    quant = {}
    for k in KEYS:
        if k.endswith(".comfy_quant"):
            quant[k[:-len(".comfy_quant")]] = json.loads(bytes(f.get_tensor(k).tolist()).decode())
    if not quant:
        raise SystemExit(f"{os.path.basename(src)}: no quantized layers (no .comfy_quant keys) - nothing to do")
    fmts = {}
    for c in quant.values():
        fmts[c.get("format")] = fmts.get(c.get("format"), 0) + 1
    print(f"{os.path.basename(src)}: {len(KEYS)} tensors, {len(quant)} quantized layers {fmts}")
    if args.dry_run:
        sys.exit(0)

    # pass 1: names, shapes, dtypes (decoded weights are bf16 at their logical shape)
    plan = []
    for k in KEYS:
        base, _, leaf = k.rpartition(".")
        if base in quant and leaf in QUANT_EXTRAS:
            continue
        if base in quant and leaf == "weight":
            plan.append((k, "decode", base))
        else:
            plan.append((k, "copy", None))

    ref = safe_open(args.check, framework="pt", device="cpu") if args.check else None
    ref_keys = set(ref.keys()) if ref else set()
    tmp = dst + ".part"
    entries, blobs_meta, offset = {}, [], 0
    t0 = time.time()
    # shapes up front (the header comes first); then one layer in memory at a time
    shapes = {}
    for k, how, base in plan:
        shp, dt = list(f.get_slice(k).get_shape()), f.get_slice(k).get_dtype()
        if how == "decode":
            c = quant[base]
            if c.get("format") in GROUPED_BITS:     # packed codes: last dim is K * bits / 8
                shp = shp[:-1] + [shp[-1] * 8 // GROUPED_BITS[c["format"]]]
            dt = "BF16"
        shapes[k] = (shp, dt)
    size_of = {"BF16": 2, "F16": 2, "F32": 4, "F64": 8, "I8": 1, "U8": 1, "I16": 2, "I32": 4, "I64": 8,
               "BOOL": 1, "F8_E4M3": 1, "F8_E5M2": 1}
    for k, _, _ in plan:
        shape, dt = shapes[k]
        n = size_of[dt]
        for d in shape:
            n *= d
        entries[k] = {"dtype": dt, "shape": shape, "data_offsets": [offset, offset + n]}
        offset += n
    new_meta = {kk: vv for kk, vv in meta.items() if kk != "_quantization_metadata"}
    new_meta.update({"mps_bf16_from": os.path.basename(src), "mps_bf16_layers": str(len(quant))})
    head = json.dumps({"__metadata__": new_meta, **entries}, separators=(",", ":")).encode()
    head += b" " * ((8 - len(head) % 8) % 8)

    errs = []
    with open(tmp, "wb") as out:
        out.write(struct.pack("<Q", len(head)))
        out.write(head)
        for i, (k, how, base) in enumerate(plan):
            t = decode(f, base, quant[base]) if how == "decode" else f.get_tensor(k)
            t = t.contiguous()
            if how == "decode" and ref is not None and k in ref_keys:
                r = ref.get_tensor(k).float()
                a = t.float().reshape(r.shape) if t.numel() == r.numel() else None
                if a is None:
                    errs.append((k, float("nan"), float("nan")))
                else:
                    rel = float((a - r).norm() / r.norm().clamp_min(1e-12))
                    cos = float(torch.nn.functional.cosine_similarity(a.flatten(), r.flatten(), dim=0))
                    errs.append((k, rel, cos))
            assert list(t.shape) == entries[k]["shape"], (k, t.shape, entries[k]["shape"])
            out.write(t.view(torch.uint8).numpy().tobytes() if t.numel() else b"")
            if (i + 1) % 200 == 0:
                print(f"  {i + 1}/{len(plan)} tensors, {time.time() - t0:.0f}s", flush=True)
    os.replace(tmp, dst)

print(f"wrote {dst} ({os.path.getsize(dst) / 1e9:.2f} GB, was {os.path.getsize(src) / 1e9:.2f} GB) in {time.time() - t0:.0f}s")
if args.check:
    good = [e for e in errs if e[1] == e[1]]
    if not good:
        print("check: no decoded layer matched a key in the reference file")
    else:
        worst = max(good, key=lambda e: e[1])
        print(f"check vs {os.path.basename(args.check)}: {len(good)} layers compared, "
              f"mean rel err {sum(e[1] for e in good) / len(good):.4f}, worst {worst[1]:.4f} ({worst[0]}), "
              f"min cos {min(e[2] for e in good):.5f}; shape mismatches {len(errs) - len(good)}")
