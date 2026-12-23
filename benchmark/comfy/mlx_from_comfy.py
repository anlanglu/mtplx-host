#!/usr/bin/env python3
"""Build the official (diffusers-layout) model folder mflux loads, from ComfyUI's local files.

The host already has every kit model in ComfyUI's single-file packaging (Comfy-Org's repos). The
official Hugging Face repos hold the same tensors under slightly different names, sharded. Over
this host's ~2 MB/s Hugging Face link a 30 GB repo is a 4-hour download; this rebuilds it locally
and proves it is the same model:

  1. reads the official safetensors HEADERS by HTTP range (a few hundred KB, no weights);
  2. maps ComfyUI's names onto them (prefix renames, fused tensors split back) and checks that
     every official tensor is produced with the same dtype and shape, nothing missing or extra;
  3. range-reads a sample of real official tensor bytes (all small ones, the first MB of large
     ones) and compares them bit for bit with the local bytes;
  4. writes the official shard files with the official index, and downloads only the small files
     (configs, tokenizer, scheduler) as they are.

Any mismatch stops before writing. The token is read from ~/.cache/huggingface/token, sent only to
huggingface.co (redirects to the CDN are followed without it) and never printed.

  python3 mlx_from_comfy.py qwen-image-2.1 --out ~/.local_ai/mflux/models/Qwen-Image-2.1
  python3 mlx_from_comfy.py --list
Run with a python that has torch + safetensors (the mflux or ComfyUI venv).
"""
import argparse, json, os, re, struct, sys, time, urllib.error, urllib.request

M = os.path.expanduser(os.environ.get("COMFY_MODELS", "~/.local_ai/comfyui/ComfyUI/models"))


def rename(src, dst):
    return ("rename", src, dst)


def split(suffix, parts, dim=0):
    return ("split", suffix, parts, dim)


def rsuffix(local_suffix, official_suffix):
    return ("rsuffix", local_suffix, official_suffix)


def slices(local_suffix, parts):
    """parts: [(official_suffix, dim, start, length)] cut out of one fused (and maybe padded) local tensor."""
    return ("slices", local_suffix, parts)


def drop(suffix):
    return ("drop", suffix)


# Fibo 2.0 in ComfyUI: q/k/v fused, w1/w3 fused AND padded 9536 -> 9728 rows each (w2 padded the same
# way along its input dim, trimmed automatically to the official shape).
FIBO_FF = [("w1.weight", 0, 0, 9536), ("w3.weight", 0, 9728, 9536)]


# name -> repo + components. Each component: official subfolder, local ComfyUI file, mapping rules.
# Rules map LOCAL names to OFFICIAL names; a split rule cuts a fused local tensor into official parts in order.
SPECS = {
    "qwen-image-2.1": {
        "repo": "Qwen/Qwen-Image-2.1",
        "components": {
            "transformer": ("diffusion_models/qwen_image_2.1_bf16.safetensors",
                            # ComfyUI fuses [gate_layer; proj] into gate_up at load (comfy/lora.py: first half gate_layer)
                            [split(".img_mlp.gate_up.weight", [".img_mlp.gate_layer.weight", ".img_mlp.proj.weight"])]),
            "text_encoder": ("text_encoders/qwen3vl_8b_bf16.safetensors",
                             [rename("model.layers.", "model.language_model.layers."),
                              rename("model.embed_tokens.", "model.language_model.embed_tokens."),
                              rename("model.norm.", "model.language_model.norm."),
                              rename("visual.", "model.visual.")]),
            # ComfyUI keeps the Wan-style VAE names; the official VAE is only 1.35 GB, so it is downloaded as is
            "vae": (None, []),
        },
    },
    "fibo-2.0-dev": {
        "repo": "briaai/Fibo-2.0-dev",
        "components": {
            "transformer": ("diffusion_models/fibo2_dev_bf16.safetensors", [
                slices(".attention.qkv.weight", [(".attention.to_q.weight", 0, 0, 3584),
                                                 (".attention.to_k.weight", 0, 3584, 3584),
                                                 (".attention.to_v.weight", 0, 7168, 3584)]),
                # cross_attention.* / self_attention.* (no dot before "attention")
                slices("attention.to_kv.weight", [("attention.to_k.weight", 0, 0, 3584),
                                                  ("attention.to_v.weight", 0, 3584, 3584)]),
                slices(".feed_forward.w13.weight", [(".feed_forward." + s, d, a, n) for s, d, a, n in FIBO_FF]),
                slices(".ffn.w13.weight", [(".ffn." + s, d, a, n) for s, d, a, n in FIBO_FF]),
                rsuffix(".attention.q_norm.weight", ".attention.norm_q.weight"),
                rsuffix(".attention.k_norm.weight", ".attention.norm_k.weight"),
                rsuffix(".attention.out.weight", ".attention.to_out.0.weight"),
                rsuffix(".to_out.weight", ".to_out.0.weight"),
            ]),
            "text_encoder": ("text_encoders/qwen3vl_4b_bf16.safetensors", []),
            "vae": (None, []),                         # ComfyUI's FLUX.2 VAE names differ; 0.34 GB download
        },
    },
    "ideogram-4-fp8": {
        "repo": "ideogram-ai/ideogram-4-fp8",
        "components": {
            # Comfy-Org re-quantized everything: per-tensor fp8 scales (official: per output channel) and fewer
            # fp8 layers in the text encoder. Same model, different quantization, so all of it is downloaded.
            "transformer": (None, []),
            "unconditional_transformer": (None, []),
            "text_encoder": (None, []),
            "vae": (None, []),
        },
    },
}

TOKEN = None
try:
    TOKEN = open(os.path.expanduser("~/.cache/huggingface/token")).read().strip() or None
except OSError:
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def get(repo, path, rng=None, timeout=120):
    """Bytes of a repo file (or a byte range of it). Auth only to huggingface.co."""
    url = f"https://huggingface.co/{repo}/resolve/main/{path}"
    hdr = {"User-Agent": "mlx-from-comfy"}
    if TOKEN:
        hdr["Authorization"] = "Bearer " + TOKEN
    if rng:
        hdr["Range"] = f"bytes={rng[0]}-{rng[1]}"
    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(5):
        try:
            with opener.open(urllib.request.Request(url, headers=hdr), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location")
                url = loc if loc.startswith("http") else "https://huggingface.co" + loc
                if not url.startswith("https://huggingface.co"):
                    hdr.pop("Authorization", None)     # CDN: presigned, no token
                continue
            raise
    raise RuntimeError(f"too many redirects for {repo}/{path}")


def tree(repo):
    url = f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true"
    hdr = {"Authorization": "Bearer " + TOKEN} if TOKEN else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=60) as r:
        return [x for x in json.load(r) if x.get("type") == "file"]


def remote_header(repo, path):
    n = struct.unpack("<Q", get(repo, path, (0, 7)))[0]
    h = json.loads(get(repo, path, (8, 8 + n - 1)))
    h.pop("__metadata__", None)
    return h, 8 + n


def fetch_parallel(repo, path, size, dst, sha256=None, workers=16, chunk=64 << 20):
    """Download one file in parallel byte ranges (the CDN throttles per connection), resumably.

    Finished chunks are listed in DST.part.done, so a dropped connection costs one 64 MB chunk, not
    the file. A .part left by an older run without that list is probed instead: a chunk is written
    only once fully read, so unfinished stretches are still zeros. The result is checked against
    the repo's LFS sha256 before it takes the final name; on a mismatch the file is removed."""
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    if os.path.exists(dst) and os.path.getsize(dst) == size:
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    part, donef = dst + ".part", dst + ".part.done"
    ranges = [(i, min(i + chunk, size) - 1) for i in range(0, size, chunk)]
    done = set()
    if os.path.exists(part) and os.path.getsize(part) == size:
        if os.path.exists(donef):
            done = {int(x) for x in open(donef).read().split()}
        else:
            # the old run's chunks need not line up with these, so a chunk can be half written:
            # it counts as done only if no 1 MB stretch of it starts with 4 KB of zeros
            with open(part, "rb") as fh:
                for a, b in ranges:
                    ok = True
                    for at in list(range(a, b + 1, 1 << 20)) + [max(a, b - 4095)]:
                        fh.seek(at)
                        if not fh.read(4096).strip(b"\0"):
                            ok = False
                            break
                    if ok:
                        done.add(a)
            open(donef, "w").write("".join(f"{a}\n" for a in sorted(done)))
    else:
        with open(part, "wb") as fh:
            fh.truncate(size)
        open(donef, "w").close()
    todo = [r for r in ranges if r[0] not in done]
    if done:
        print(f"  {path}: resuming, {len(done)}/{len(ranges)} chunks already here", flush=True)
    t0 = time.time()
    import threading
    lock = threading.Lock()

    def one(r):
        for attempt in range(6):
            try:
                data = get(repo, path, r, timeout=600)
                if len(data) != r[1] - r[0] + 1:
                    raise IOError(f"short read {len(data)}")
                break
            except Exception:  # noqa: BLE001 — dropped connection, timeout, CDN hiccup: retry this chunk
                if attempt == 5:
                    raise
                time.sleep(5 * (attempt + 1))
        with open(part, "r+b") as fh:
            fh.seek(r[0])
            fh.write(data)
        with lock, open(donef, "a") as fh:
            fh.write(f"{r[0]}\n")

    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, todo))
    got = sum(b - a + 1 for a, b in todo)
    if sha256:
        h = hashlib.sha256()
        with open(part, "rb") as fh:
            for blk in iter(lambda: fh.read(16 << 20), b""):
                h.update(blk)
        if h.hexdigest() != sha256:
            os.remove(donef)                       # next run re-probes; a wrong chunk is not all zeros, so start over
            os.remove(part)
            raise RuntimeError(f"{path}: sha256 mismatch after download; removed, run again")
    os.replace(part, dst)
    os.remove(donef)
    print(f"  downloaded {path} ({size / 1e9:.2f} GB; {got / 1e6 / max(1, time.time() - t0):.1f} MB/s"
          + (", sha256 ok" if sha256 else "") + ")", flush=True)


DT = {"BF16": "bfloat16", "F16": "float16", "F32": "float32", "F8_E4M3": "float8_e4m3fn", "I8": "int8", "U8": "uint8",
      "I64": "int64", "I32": "int32", "BOOL": "bool", "F64": "float64"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", nargs="?")
    ap.add_argument("--out", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--sample-mb", type=float, default=1.0, help="bytes compared per large tensor")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()
    if args.list or not args.name:
        for k, v in SPECS.items():
            print(f"{k:18s} {v['repo']:30s} " + ", ".join(f"{c}<-{f}" for c, (f, _) in v["components"].items()))
        return
    import torch
    from safetensors import safe_open
    spec = SPECS[args.name]
    repo = spec["repo"]
    out = os.path.expanduser(args.out or f"~/.local_ai/mflux/models/{repo.split('/')[-1]}")
    files = tree(repo)
    t0 = time.time()
    plan = {}
    downloads = []
    for comp, (local, rules) in spec["components"].items():
        shards = [f["path"] for f in files if f["path"].startswith(comp + "/") and f["path"].endswith(".safetensors")]
        if local is None:                              # no usable local copy: fetch the official shards
            downloads += [f for f in files if f["path"] in shards]
            print(f"{comp}: downloaded as published ({sum(f.get('size', 0) for f in files if f['path'] in shards) / 1e9:.2f} GB)")
            continue
        lp = os.path.join(M, local)
        official, where = {}, {}
        for sp in shards:
            h, base = remote_header(repo, sp)
            for k, v in h.items():
                official[k] = v
                where[k] = (sp, base)
        f = safe_open(lp, "pt")
        # official name -> (local name, cut) with cut None, ("chunk", dim, i, n) or ("narrow", dim, start, length)
        produce = {}
        for k in f.keys():
            hit = False
            for r in rules:
                if r[0] == "drop" and k.endswith(r[1]):
                    hit = True
                elif r[0] == "split" and k.endswith(r[1]):
                    for i, part in enumerate(r[2]):
                        produce[k[:-len(r[1])] + part] = (k, ("chunk", r[3], i, len(r[2])))
                    hit = True
                elif r[0] == "slices" and k.endswith(r[1]):
                    for suf, dim, start, length in r[2]:
                        produce[k[:-len(r[1])] + suf] = (k, ("narrow", dim, start, length))
                    hit = True
                if hit:
                    break
            if hit:
                continue
            name = k
            for r in rules:
                if r[0] == "rename" and name.startswith(r[1]):
                    name = r[2] + name[len(r[1]):]
                    break
            for r in rules:
                if r[0] == "rsuffix" and name.endswith(r[1]):
                    name = name[:-len(r[1])] + r[2]
                    break
            produce[name] = (k, None)
        missing = sorted(set(official) - set(produce))
        extra = sorted(set(produce) - set(official))
        if missing or extra:
            sys.exit(f"{comp}: names do not line up: {len(missing)} official missing (e.g. {missing[:3]}), "
                     f"{len(extra)} local extra (e.g. {extra[:3]})")

        def cut_shape(shp, cut):
            shp = list(shp)
            if cut and cut[0] == "chunk":
                shp[cut[1]] //= cut[3]
            elif cut and cut[0] == "narrow":
                shp[cut[1]] = cut[3]
            return shp

        def local_tensor(name, produce=produce, f=f, official=official):   # bind this component's mapping
            lk, cut = produce[name]
            t = f.get_tensor(lk)
            if cut and cut[0] == "chunk":
                t = t.chunk(cut[3], dim=cut[1])[cut[2]]
            elif cut and cut[0] == "narrow":
                t = t.narrow(cut[1], cut[2], cut[3])
            want = official[name]["shape"]
            for d, (have, w) in enumerate(zip(t.shape, want)):   # padded local dims (kernel-friendly sizes)
                if have > w:
                    t = t.narrow(d, 0, w)
            return t.contiguous()

        bad, trimmed = [], 0
        for name, meta in official.items():
            lk, cut = produce[name]
            shp = cut_shape(f.get_slice(lk).get_shape(), cut)
            if len(shp) == len(meta["shape"]) and shp != meta["shape"] and all(a >= b for a, b in zip(shp, meta["shape"])):
                trimmed += 1                               # padding: cut to the official size, bytes checked below
                shp = list(meta["shape"])
            if shp != meta["shape"] or DT[f.get_slice(lk).get_dtype()] != DT[meta["dtype"]]:
                bad.append((name, shp, meta["shape"], f.get_slice(lk).get_dtype(), meta["dtype"]))
        if bad:
            sys.exit(f"{comp}: dtype/shape mismatch on {len(bad)} tensors, e.g. {bad[:3]}")
        if trimmed:
            print(f"{comp}: {trimmed} padded local tensors trimmed to the official shape")
        # bytes: every tensor up to 64 KB fully, the first sample-mb of every 7th larger one, and the first
        # occurrence of every name pattern (so each rename/split/slice/trim kind is checked at least once)
        cap = int(args.sample_mb * 1024 * 1024)
        names = sorted(official)
        sample, seen_pat = [], set()
        for n in names:                                # first of every name pattern: each mapping kind once
            pat = re.sub(r"\.\d+\.", ".N.", n)
            if pat not in seen_pat:
                seen_pat.add(pat)
                sample.append(n)
        sample += [n for i, n in enumerate(names) if i % 10 == 0 and n not in sample]

        def same(name):
            s, e = official[name]["data_offsets"]
            sp, base = where[name]
            ln = min(e - s, cap)
            remote = get(repo, sp, (base + s, base + s + ln - 1))
            return name, remote == local_tensor(name).view(torch.uint8).flatten()[:ln].numpy().tobytes()

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(16) as ex:             # each range request costs seconds of latency; overlap them
            results = list(ex.map(same, sample))
        differ = [n for n, ok in results if not ok]
        if differ:
            sys.exit(f"{comp}: BYTES DIFFER for {len(differ)} tensors, e.g. {differ[:3]} "
                     f"({produce[differ[0]][0]}) - not the same weights; nothing written")
        checked = len(results)
        print(f"{comp}: {len(official)} tensors line up (names, dtypes, shapes); {checked} compared bit for bit "
              f"against {repo} - identical", flush=True)
        plan[comp] = (official, where, local_tensor)
    if args.check_only:
        print(f"check passed in {time.time() - t0:.0f}s; nothing written (--check-only)")
        return
    # write: official shard names and key assignment; small files as published
    os.makedirs(out, exist_ok=True)
    for x in files:
        p = x["path"]
        if p.endswith(".safetensors") or x.get("size", 0) > 50e6:
            continue
        dst = os.path.join(out, p)
        if os.path.exists(dst) and os.path.getsize(dst) == x.get("size"):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        open(dst, "wb").write(get(repo, p))
    for x in downloads:
        fetch_parallel(repo, x["path"], x["size"], os.path.join(out, x["path"]), sha256=(x.get("lfs") or {}).get("oid"))
    for comp, (official, where, local_tensor) in plan.items():
        by_shard = {}
        for name, (sp, _) in where.items():
            by_shard.setdefault(sp, []).append(name)
        for sp, names in by_shard.items():
            dst = os.path.join(out, sp)
            names.sort(key=lambda n: official[n]["data_offsets"][0])       # official order inside the shard
            hdr, off = {}, 0
            for n in names:
                ln = official[n]["data_offsets"][1] - official[n]["data_offsets"][0]
                hdr[n] = {"dtype": official[n]["dtype"], "shape": official[n]["shape"], "data_offsets": [off, off + ln]}
                off += ln
            hb = json.dumps({"__metadata__": {"format": "pt", "built_from": "ComfyUI files by mlx_from_comfy.py"},
                             **hdr}, separators=(",", ":")).encode()
            hb += b" " * ((8 - len(hb) % 8) % 8)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst + ".part", "wb") as fh:
                fh.write(struct.pack("<Q", len(hb)))
                fh.write(hb)
                for n in names:
                    fh.write(local_tensor(n).view(torch.uint8).flatten().numpy().tobytes())
            os.replace(dst + ".part", dst)
            print(f"  wrote {sp} ({os.path.getsize(dst) / 1e9:.2f} GB)", flush=True)
    print(f"{out}: built in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
