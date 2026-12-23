# ComfyUI cross-benchmark (vs S.'s RTX 5090 box)

S. runs **comfyui-agent-kit-v2**: 21 validated ComfyUI workflows (image,
edit, video, outpaint) behind an MCP server on a Windows RTX 5090 32 GB.
This suite runs the **same 21 workflow graphs** against a ComfyUI on this
Mac (PyTorch MPS), with the same prompts, seeds and sizes, so
`compare.py` can put the two machines side by side. The comparison is
hardware-vs-hardware: same engine family (ComfyUI + torch), same graphs,
different GPU.

Everything here is vendored from the kit (2026-12-05) — `workflows/` (the
21 API graphs), `custom_nodes/` (the two optional finishing/masking nodes
every graph references), and the registry facts baked into `cases.json`.
The kit itself is not needed at runtime.

## Files

| file | what |
|---|---|
| `cases.json` | the bench definition: 21 cases, fixed values + registry targets, fixtures, S.'s `typical_seconds` estimates. Generated — edit `make_cases.py`, not this. |
| `make_cases.py` | regenerates `cases.json` from a kit checkout (`--kit DIR`, default `$COMFY_KIT` or `~/Downloads/comfyui-agent-kit-v2`). Re-run after a kit update and commit the diff. |
| `comfy_bench.py` | the runner. Stdlib-only, Python 3.10+, macOS **and** Windows. Talks to ComfyUI's HTTP API (`--base`, default `http://127.0.0.1:8188`) — no MCP needed. |
| `fetch_models.sh` | host-side: downloads every model file the 21 workflows need (~230 GB) into `~/.local_ai/comfyui/ComfyUI/models`. `--check` lists what is missing. `--repo OWNER/NAME --to DIR` mirrors one whole Hugging Face repo with the same parallel chunks. |
| `gpu_microbench.py` | one minute: achieved TFLOPS of a diffusion step's matmul and attention per dtype, in PyTorch-MPS and MLX (whichever the python has). Run with the GPU otherwise idle. |
| `mlx_bench.py` | runs the Qwen 2.1, Fibo 2.0 dev and Ideogram 4 quick cases on **mflux (MLX)** instead of ComfyUI: same prompts, sizes, steps, guidance, seed. Writes comfy_bench-shaped JSON and the images. See "MLX (mflux) instead of ComfyUI" below. |
| `mlx_from_comfy.py` | builds the official Hugging Face folders mflux loads from the ComfyUI files already on disk (renames, splits fused weights, trims padding), checks sampled bytes bit for bit against the repo, and downloads only what has no local twin. Resumable, SHA-256 checked. |
| `compare.py` | joins two result files (ours + S.'s) into a markdown table + JSON. |
| `mps_swaps.json` | `--mac-weights`: kit file → the same model in bf16 (what MPS runs natively). |
| `mps_bf16.py` | decodes an fp8 / int8 / w4a8 file into a bf16 copy once (`*.mps_bf16.safetensors`), for models with no published bf16. Run with ComfyUI's python. |
| `workflows/`, `custom_nodes/`, `fixtures/` | vendored graphs, nodes, and the three input images (below). |

Results land in `benchmark/results/<chip>-<RAM>GB/comfy-*.json` — the same
folder and spirit as `media-*.json` (this Mac: `M5Max-128GB`; S.'s box
will be e.g. `RTX5090-64GB`).

## Running on this host

One-time setup (all under `~/.local_ai/comfyui/`, nothing committed):

```bash
git clone https://github.com/comfyanonymous/ComfyUI.git ~/.local_ai/comfyui/ComfyUI
cd ~/.local_ai/comfyui/ComfyUI && git checkout v0.47.0   # the version S. validated on
/opt/homebrew/bin/python3.12 -m venv ~/.local_ai/comfyui/.venv
~/.local_ai/comfyui/.venv/bin/pip install -U pip
~/.local_ai/comfyui/.venv/bin/pip install torch torchvision torchaudio   # MPS is built in
~/.local_ai/comfyui/.venv/bin/pip install -r requirements.txt huggingface_hub
cp -R ~/repos/local-ai-host/benchmark/comfy/custom_nodes/* ComfyUI/custom_nodes/
# gated repos (FLUX.3 Klein, LTX 2.5): accept the licenses once with the host's HF account
~/.local_ai/comfyui/.venv/bin/hf auth login
# models (~230 GB; the xet CDN throttles per connection, so fetch_models.sh
# downloads in up to 16 parallel range chunks spread over the three fastest
# CDN IPs — a few MB/s aggregate, hours not days; resumable and idempotent —
# run detached):
nohup ~/repos/local-ai-host/benchmark/comfy/fetch_models.sh > ~/.local_ai/logs/comfy-fetch.nohup.log 2>&1 &
```

Run + serve:

```bash
# the two flags matter on MPS (see "Speeding up our side" below); the kit's config.json start_cmd has them
cd ~/.local_ai/comfyui/ComfyUI && ~/.local_ai/comfyui/.venv/bin/python main.py --listen 127.0.0.1 --port 8188 \
    --use-pytorch-cross-attention --gpu-only &
cd ~/repos/local-ai-host/benchmark
./run.sh comfy --quick --mac-weights --repeat 2   # the 8 cases S. ran, Mac-native weights
./run.sh comfy --quick                            # same, the kit's exact fp8/int8/w4a8 files
./run.sh comfy              # all 21 cases (videos are slow; --only to slice)
./run.sh comfy --only ltx_2_5 --resume
./run.sh comfy --check      # ComfyUI up? graphs + fixtures present?
```

`--mac-weights` needs Comfy-Org's bf16 diffusion files (`fetch_models.sh` families `fibo_bf16`,
`qwen_bf16`, `klein_bf16`, plus `minimax_h3_image_pruned_bf16`), the MiniMax int8 encoder
(`h3_enc`), and the two prompt enhancers decoded once on the host (~40 s each, 19.3 GB each):

```bash
M=~/.local_ai/comfyui/ComfyUI/models/text_encoders
for f in qwen3.5_9b_flux3_prompt_upsampler_w4a8 qwen3.5_9b_w4a8_gptq; do
  ~/.local_ai/comfyui/.venv/bin/python comfy/mps_bf16.py $M/$f.safetensors   # -> $f.mps_bf16.safetensors
done
# MiniMax H3 video (full suite only): no published bf16, so decode the kit's int8 files (~30 s)
M=~/.local_ai/comfyui/ComfyUI/models
~/.local_ai/comfyui/.venv/bin/python comfy/mps_bf16.py $M/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors
~/.local_ai/comfyui/.venv/bin/python comfy/mps_bf16.py $M/vae/minimax_h3_video_vae_int8_convrot.safetensors
```

A swap whose target file is missing is skipped (the run prints which), so the kit file is used.
On the host, use `--unload-between` (see "Speeding up our side"). The router lease below keeps
chat off the GPU, so `--retry-contended` should never fire there any more.

On the host the run goes through the router and **blocks everything else for the whole run**.
It takes the router's entire memory budget (100 GB) as a lease: the same `MemoryLease` that the
kit's MCP takes for friends' jobs.
- **Getting the lease.** The router lets running chat requests finish, unloads the chat models,
  and then grants it. Before asking, the runner unloads ComfyUI, because the router also wants
  that memory free in macOS (budget plus a 6 GB margin). If the lease isn't granted within
  15 minutes, nothing runs.
- **While it's held,** chat requests, friends' ComfyUI jobs and the image/video/3D services wait
  in the router's queue. A full run takes about 40–60 minutes. The router gives up on a queued
  chat request after an hour.
- **At the end,** also on Ctrl+C, ComfyUI is unloaded first and then the lease is released.
  Nothing is left holding memory.
- **Why block.** A smaller lease only reserves memory. In a test with a 27 GB lease, 5 chat
  requests ran beside Krea and it took 46 s instead of 29 s. A contended result means running
  the benchmark again, which disrupts more than one blocking run.
- **Without the lease client** (the suite copied elsewhere), the old rule applies: the runner
  refuses to start while the router is busy (same fairness rule as `media.py`; `--force`
  overrides). S.'s machine has no router, so all of this is skipped there.

Cases run grouped by family; the first case
of each family is recorded `cold: true` because it pays the model load —
compare warm numbers, or run twice with `--resume` and keep the second run.

## Running on S.'s side

**Ready-made package and instructions: `REMOTE_RUN.md`**, now for the full 21-case run with
`--unload-between`, to match `comfy-all-mac.json` (zipped as
`~/local_ai_host/comfy-bench-full.zip (named for him)`; the 2026-12-05 quick-run package was
`comfy-bench.zip`). `--check` also lists model files a case loads that his ComfyUI does not
have (`/models/<folder>` listings, after the same graph preparation as a run), and a real run
prints the same list as a warning. The runner records, per case, the cold first run and
(with `--repeat 2`) a warm second run (`warm_s`), ComfyUI's own execution time (`exec_s`, from
the history timestamps: load + sampling + decode, no upload or queue wait), and the
environment (`env`: ComfyUI's `/system_stats` incl. launch flags and torch version, plus the
NVIDIA driver). `compare.py` ratios **exec against exec** when both sides have it — a
`--repeat` warm run is usually a ComfyUI node-cache hit on both machines, so warm/warm
ratios are meaningless (2026-12-06 quick run: every warm was 0.1–2.2 s). `--no-video` skips the
hours-long video families.


He already has ComfyUI + the kit on the 5090 box. Copy this whole
`benchmark/` directory (or just `comfy/`) to his machine and run:

```powershell
py -3 comfy\comfy_bench.py            # his ComfyUI must be up on 8188 (run_nvidia_gpu.bat)
py -3 comfy\compare.py <his.json> <ours.json>
```

No router guard fires on his machine (port 8100 does not answer), and the
memory sampler switches to `nvidia-smi` VRAM + system RAM. He sends back
`results/<his-host>/comfy-all.json`; we commit it next to ours and compare.
Fixtures are committed, so both sides hash-verify the same input images
(`images_used.sha256_12` in each result record).

## What gets replaced on macOS

| S.'s (Windows/NVIDIA) | Here (macOS/M5 Max) | Notes |
|---|---|---|
| ComfyUI Windows **portable** 7z | `git clone` + venv | the kit's README: any self-started ComfyUI works over HTTP |
| `run_nvidia_gpu.bat` (CUDA) | `python main.py --port 8188` (MPS) | torch MPS is built into the pip wheels |
| `setup.ps1` / `unload_comfy.ps1` | this suite's scripts | the bench does not need the MCP server or the unload tooling |
| 7-Zip, winget, chocolatey | brew / pip / git | |
| `RealESRGAN_x4plus.pth` (GitHub) | same file | still downloaded by `fetch_models.sh` (the FLUX Fill export workflow uses it) |
| int8_convrot / nvfp4_awq / w4a8 / fp8_scaled files | **same files first**, fp16/bf16 alternates if MPS chokes | the replacement table below is filled in as families are smoke-tested |

### MPS replacement table (update as discovered)

| family | quant in the kit | runs on MPS? | replacement |
|---|---|---|---|
| ming | bf16 + w4a8 encoder | **yes, as-is** (2026-12-05) | none — cold 76.8 s incl. model load, warm 2.1 s; tree peak 21.3 GB, system rise 20.7 GB (`comfy-ming.json`, `comfy-ming-warm.json`) |
| ideogram | fp8_scaled | **yes, as-is** (2026-12-05) | none — 112.4 s vs S.'s ~30 s estimate; tree peak 26.6 GB (`comfy-ideogram.json`) |
| fibo | int8_convrot | **yes, as-is** (2026-12-05) | none — 343.0 s vs ~30 s estimate (slowest image family so far); tree peak 20.0 GB (`comfy-fibo.json`) |
| qwen_image_2_1 | int8_convrot | **yes, as-is** (2026-12-05) | none — all 5 cases done: t2i cold 78.2 s / turbo 26.1 s, edit 120.5 s, turbo edit 30.2 s, inspired 116.5 s; tree peak 25.4 GB (`comfy-qwen-image-2-1.json`) |
| minimax_h3_image | int8_convrot + nvfp4_awq + w4a8 | loads and samples, but the 32B **nvfp4_awq encoder runs emulated on CPU** | second attempt (v2 graphs): t2i **interrupted at the TextGenerateV2 node** (23:15) after 167 s; edit **crashed ComfyUI** (connection reset, tree peak 147 GB — memory pressure). The v3 graphs switch that enhancer branch off — vendoring them is the candidate fix, with an int8/bf16 encoder swap (kit v3 §1.2 G) as backup (`comfy-minimax-h3-image.json`). **2026-12-06 quick run: the v2 t2i does complete — 2 h 31 m total, ~2 h 27 m of it the w4a8 9B prompt enhancer on CPU (~3000 tokens at 2–3.5 tok/s); the H3 16MP sampling itself is 4 m 10 s (6 steps, 42 s/step) + VAE** (`comfy-quick.json`) **Later 2026-12-06: flags + `--mac-weights` (9B enhancer in bf16 via `mps_bf16.py`, 32B encoder int8, H3 bf16) → 495–630 s; see "Speeding up our side"** |
| minimax_h3_video | int8_convrot (+ nvfp4 32B encoder) | **yes, with `--mac-weights`** (2026-12-07) | diffusion model and video VAE → `mps_bf16.py` copies, encoder → int8; t2v 648.8 s (20 steps × ~25 s), i2v 643.8 s; tree peak 91 GB (`comfy-all-mac.json`) |
| krea_2 | fp8_scaled | **yes, as-is** (2026-12-05) | none — t2i 191.7 s, style-reference LoRA 116.4 s vs ~20 s friend estimates (fp8 emulated on MPS); tree peak 21.0 / 26.9 GB (`comfy-krea-2.json`) |
| flux_3_klein | int8_convrot + w4a8 | **yes, as-is** (2026-12-06) | none — t2i wall 1751.8 s, but ~29 m of it is the w4a8 9B prompt **upsampler on CPU** (~6.4 tok/s); the flux sampling itself is a small fraction; tree peak 36.5 GB (`comfy-quick.json`) **Later 2026-12-06: flags + `--mac-weights` (upsampler in bf16, 12.6 tok/s) → 52 s** |
| ltx_2_5 | int8_convrot | **yes, with `--mac-weights`** (2026-12-07) | 22B transformer → Lightricks' bf16 (Gemma 12B encoder kept int8, one pass); t2v 75.9 s cold, i2v 34.2 s, first+last frame 260.4 s; tree peak 74 GB (`comfy-all-mac.json`) |
| flux_fill | fp16/bf16 (t5xxl, fill dev) | **yes, as-is** (2026-12-06) | none — outpaint preview wall 94.5 s / exec 92.4 s (vs S.'s 24.2 s); tree peak 32.4 GB (`comfy-quick.json`) |

**2026-12-05 follow-up (v3 kit):** the kit's `model_compatibility.json` lists bf16 alternates
for the families above and `fetch_models.sh` now has them as families (`fibo_bf16`,
`qwen_bf16`, `krea_bf16`, `klein_bf16`, `ltx_bf16`, plus `extras` and `audio`). For
`minimax_h3_image` the nvfp4_awq encoder has an **int8_convrot** sibling in the same repo
(`h3_enc`, 27 GB, the format fibo/qwen already run in on MPS) and a bf16 one (51.5 GB in
`Comfy-Org/MiniMax-H3`, not fetched). H3 video has `minimax_h3_fl2va_pruned_bf16` (40 GB)
and an fp16 video VAE. Re-run each family's cases after its files land and update the table.

**2026-12-06: first cross-benchmark vs S.'s real run.** S. ran the quick
suite — the 8 image cases (the first case of each image family), kit-v2
graphs, `--repeat 2` — on the RTX 5090 box:
`results/RTX5090-62GB/comfy-quick.json`. The same 8 ran here:
`results/M5Max-128GB/comfy-quick.json`; join with
`python3 comfy/compare.py results/M5Max-128GB/comfy-quick.json results/RTX5090-62GB/comfy-quick.json`
(the committed `comfy-compare.json` is that output). Headline (exec_s,
his/ours): the 5090 is **4–15× faster on pure diffusion** (flux_fill
22.9/92.4, ideogram 22.8/104.3, krea 9.7/41.5, ming 14.0/74.3, qwen
10.5/120.1, fibo 21.2/327.4 — fibo's 50-step int8 is our slowest family) and
**~160–200× on the two prompt-enhancer cases** (minimax_h3_image
47.2/9092.8, flux_3_klein 10.8/1750.5), where the w4a8 9B text model runs on
**CPU** here (2–6.5 tok/s) and dominates everything — minimax's 2 h 31 m is
~2 h 27 m of text generation; its 16MP sampling is 4 m 10 s. Memory is never
our constraint (tree peaks ≤ 36.5 GB of 128 GB); S. peaks at 30.5 GB of his
32 GB VRAM — he is the bound side. Caveats: our run had contention (HF model
downloads + chat traffic), his had 4.6 GB VRAM used by other apps; every warm
repeat was a node-cache hit on both machines. The two enhancer cases need
`--timeout 7200`+ (minimax: 9093 s), and a timed-out case leaves its prompt
running in ComfyUI — interrupt it, or the next cases each burn 300 s on
"queue never emptied".

### Speeding up our side (2026-12-06, later the same day)

Where the time went, from ComfyUI's log of the run above:

1. **Every text encoder and prompt enhancer ran on the CPU, in fp16.** ComfyUI puts MPS in the
   `SHARED` vram state, and `text_encoder_device()` returns `cpu` for that state unless
   `--gpu-only` is passed. The two 9B prompt enhancers wrote their prompts at 3–7 s per token.
2. **Attention used the sub-quadratic fallback.** ComfyUI only turns on PyTorch's SDPA by default on
   NVIDIA/AMD/Intel; on MPS it needs `--use-pytorch-cross-attention`.
3. **The kit's int8 / w4a8 / nvfp4 files have no MPS kernels.** ComfyUI's portable fallback decodes
   the weights inside every forward pass. For diffusion that costs per step: int8_convrot is
   slower per step than bf16, while fp8_scaled is only a cast and is not. For the
   enhancers it costs per *token*: with fix 1 alone the 9B still managed only ~2 s per token on the GPU.

Fixes:

- **Launch flags** `--use-pytorch-cross-attention --gpu-only`, in the kit's `config.json`
  `start_cmd` (so the MCP server's autostart uses them) and in `setup/newhost.py`
  (`COMFY_START_CMD`). Flags alone: krea 41.5 → 33.0 s, klein 1750 → 556 s.
- **`--mac-weights`** (`mps_swaps.json`): the int8_convrot diffusion models swap to Comfy-Org's bf16
  twins, the two 9B enhancers to bf16 copies made by **`mps_bf16.py`**, and the nvfp4 32B
  MiniMax encoder to Comfy-Org's int8 sibling. fp8 files and one-pass encoders stay as shipped.
  `mps_bf16.py` was checked against an official bf16 file (qwen3vl 4B: 0.9 % mean error = int8
  rounding, identical keys and size); outputs looked right (same composition as the kit-file images).
  The enhancers went from ~2 s per token to 12.6 tok/s (klein) and ~20–23 tok/s (MiniMax, MTP on),
  with the same token counts as the CPU run (261 vs 263).
- In production only the flags changed. The kit's Mac defaults already pick bf16 models and keep
  the prompt enhancers off; `--mac-weights` is how this bench matches that.

Measuring traps found on the way (the runner handles both now):

- ComfyUI on unified memory keeps every model it loaded until macOS reports pressure, and it judges
  free memory by `psutil.available`, which counts reclaimable pages. After MiniMax (~110 GB of models),
  the next family loaded into a full machine: klein 49 s alone, 205 s straight after.
  **`--unload-between`** sends `POST /free` before each family's cold case.
- The router idle guard only checks at start. Chat traffic during a case (a 150k-token prefill)
  halved ComfyUI's step speed: same files, flux_fill 2.25 → 4.07 s/step.
  **`--retry-contended N`** counts overlapping chat requests from the router's usage log
  (`chat_overlap` in each record). It reruns a contended case cold, after 60 s of router quiet.

**Result**: `results/M5Max-128GB/comfy-quick-mac.json` (`--quick --mac-weights --unload-between
--retry-contended 3 --repeat 2`, ComfyUI started by the kit with the flags; no case overlapped chat),
joined with S.'s run in `comfy-compare-mac.json`. exec_s:

| case | 5090 (S.) | ours before | ours now | 5090 faster by: before | now |
|---|---|---|---|---|---|
| qwen 2.1 quality t2i | 10.5 | 120.1 | 51.3 | 11.4× | 4.9× |
| minimax h3 image t2i 16MP | 47.2 | 9092.8 | 629.9 | 193× | 13.3× |
| flux 3 klein t2i | 10.8 | 1750.5 | 52.0 | 162× | 4.8× |
| krea 2 turbo t2i | 9.7 | 41.5 | 32.2 | 4.3× | 3.3× |
| ming design t2i | 14.0 | 74.3 | 31.7 | 5.3× | 2.3× |
| fibo 2.0 dev t2i (50 steps) | 21.2 | 327.4 | 253.7 | 15.4× | 12.0× |
| ideogram v4 t2i | 22.8 | 104.3 | 119.8 | 4.6× | 5.3× |
| flux fill outpaint | 22.9 | 92.4 | 65.9 | 4.0× | 2.9× |
| **all 8** | **159** | **11 603** | **1 237** | **73×** | **7.8×** |

Notes on the new numbers:

- **minimax: 495–630 s depending on what else is resident.** Two clean runs with no chat model
  loaded took 495 s and 498 s. The recorded 630 s ran with a 54 GB chat model resident (idle, but
  using memory), so ComfyUI evicted part of the 32B encoder for the enhancer and loaded it again.
  Its parts: about 2,450 tokens at 24 tok/s (~100 s), 6 steps at 16 MP (35 s/step, 3.5 min), then loads and VAE.
- **ideogram got slower (4.51 → 5.26 s/step).** SDPA on MPS is slower than the sub-quadratic path
  for this model (likely its attention mask). Attention is a global flag, and every other family
  gained, so the flag stays.
- **fibo is still the worst ratio:** 50 steps at 4.85 s/step in bf16 (242 of its 254 s). That is plain
  compute. S.'s whole case takes 21 s, so his GPU is >11× faster per step.
- The remaining 2–13× is hardware: per-step diffusion compute (M5 Max GPU vs RTX 5090) plus model
  loads from disk on every cold case.

### All 21 cases on Mac weights (2026-12-07, night)

`comfy_bench.py --mac-weights --unload-between --retry-contended N` over the whole suite, with the
flags above and 11 swaps (three new ones for the video families: LTX 2.5's 22B transformer to
Lightricks' bf16, and MiniMax H3 video's diffusion model and VAE to `mps_bf16.py` copies). The
prompt enhancers of the Qwen and LTX graphs ship switched off, so their int8 LLMs never load and
need no swap. Videos ran first (02:00–02:30, chat quiet, at most 1 rerun), then images. All 21
done with no chat overlap and no reruns; every image and video was checked by eye.
Results: `../results/M5Max-128GB/comfy-all-mac.json`.

| case | ours now (s) | ours before (s) | 5090: S. measured / estimate (s) |
|---|---|---|---|
| qwen 2.1 quality t2i | 48.6 | 120.1 | 10.5 |
| qwen 2.1 turbo t2i | 17.9 | 26.1 | ~10 |
| qwen 2.1 quality edit (2 slots) | 55.1 | 120.5 | ~20 |
| qwen 2.1 turbo edit | 20.0 | 30.2 | ~10 |
| qwen 2.1 quality inspired (2 slots) | 54.9 | 116.5 | ~20 |
| minimax h3 image t2i 16MP | 407.7 | 9 092.8 | 47.2 |
| minimax h3 image edit | 521.3 | crashed | ~20 |
| flux 3 klein inspired | 69.4 | – | ~50 |
| flux 3 klein t2i | 37.6 (model loaded; cold 52.0) | 1 750.5 | 10.8 |
| krea 2 turbo t2i | 29.1 | 41.5 | 9.7 |
| krea 2 style-reference LoRA | 64.6 | 116.4 | ~20 |
| ming design t2i | 30.1 | 74.3 | 14.0 |
| fibo 2.0 dev t2i | 241.4 | 327.4 | 21.2 |
| ideogram v4 t2i | 119.8 | 104.3 | 22.8 |
| flux fill outpaint preview | 65.9 | 92.4 | 22.9 |
| flux fill export 5120/7680 | 5.4 (reuses the preview's cached sampling) | – | ~10 |
| minimax h3 t2v (5 s, 864×480) | 648.8 | never ran | ~110 |
| minimax h3 i2v (5 s, 640×640) | 643.8 | never ran | ~120 |
| ltx 2.5 t2v (3 s, 832×448) | 75.9 | never ran | ~160 |
| ltx 2.5 i2v (3 s, 832×448) | 34.2 | never ran | ~160 |
| ltx 2.5 first+last frame (5 s, 1280×704) | 260.4 | never ran | ~80 |

"Before" is the kit's exact files without the launch flags (Dec 5 per-family runs, Dec 6 quick
run). "~" values are S.'s own guesses from the kit (`friend_seconds`), not measurements; only the
8 unmarked ones were timed on his 5090. On those 8 we are now **6.3× slower** (994 s vs 159 s with
klein cold), down from 73× before any tuning and 7.8× in yesterday's quick run (MiniMax image
gained most: 408 s with no chat model resident vs 630 s). Each family's first case is cold
(models loaded from disk), later cases reuse loaded models, the same on both sides.

Where the rest goes: sampling is 70–95 % of a case and the GPU is 100 % busy during it (CPU
idle), so there is nothing left to parallelize. A microbenchmark of a 1 MP transformer step's
math (`matmul` 4096×3072×12288, SDPA 24×4096×128) on the M5 Max: **65 TFLOPS fp16 = bf16** in
PyTorch-MPS and 61 in MLX, attention ~49 TFLOPS in both. That is the GPU's matrix hardware at
work in both frameworks (it explains the MLX tie), and fp16 buys nothing over bf16. The gap is
the 5090's raw matrix throughput, larger still in the fp8/int8/fp4 formats the kit ships for it.

`--gpu-only` side effect, fixed: it keeps images on the GPU, where MPS refuses "area" resizes
whose sizes do not divide evenly (Qwen-VL reference images: the Krea style-reference case failed
with "Adaptive pool MPS: input sizes must be divisible"). `setup/files/comfyui/local_ai_mps_compat`
(installed by `newhost.py` into ComfyUI's `custom_nodes`) runs just those ops on the CPU,
bit-identical, milliseconds.

### MLX (mflux) instead of ComfyUI (2026-12-06, evening)

Question: do the same models run faster on Apple's own ML framework (MLX, via
[mflux](https://github.com/filipstrand/mflux) 0.24.0) than in ComfyUI on PyTorch's MPS backend?
Same model, prompt, size, steps, guidance and seed on both. MLX draws different noise for a given
seed, so compositions differ the way two seeds do; what has to match is quality.

mflux loads the **official** Hugging Face folders (Qwen/Qwen-Image-2.1, briaai/Fibo-2.0-dev,
ideogram-ai/ideogram-4-fp8; the last two are gated, accept once with the host's HF account).
`mlx_from_comfy.py` builds the first two from the ComfyUI files already on disk: Comfy-Org
stores the same weights fused (gate+up, qkv) and padded to kernel-friendly sizes, and the script
splits and trims them back and checks sampled bytes bit for bit against the repo (Fibo: 246
tensors identical; only the VAEs downloaded). Ideogram had to be downloaded whole (27 GB):
Comfy-Org re-quantized it (one fp8 scale per tensor instead of per channel), so it is the same
model but not the same bytes.

```sh
python3 -m venv ~/.local_ai/mflux/.venv && ~/.local_ai/mflux/.venv/bin/pip install mflux==0.24.0
~/.local_ai/mflux/.venv/bin/python benchmark/comfy/mlx_from_comfy.py --list
~/.local_ai/mflux/.venv/bin/python benchmark/comfy/mlx_from_comfy.py fibo-2.0-dev      # --check-only to just compare
python3 benchmark/comfy/mlx_bench.py --only qwen_2_1_quality_text_to_image --retry-contended 3
python3 benchmark/comfy/mlx_bench.py --force --only fibo_2_0_dev_text_to_image     # busy router: pair it (below)
```

mflux lives in its own venv on purpose: installing it into ComfyUI's would downgrade transformers
(5.26 → 5.24.1) under the kit's nodes.

Results: `../results/M5Max-128GB/mlx-vs-comfy.json` (Ideogram ComfyUI rounds 1–2 had no MLX
partner, as the transformer was still downloading; the table uses the paired rounds 3–4).

| case | ComfyUI (tuned) | mflux (MLX) | conditions | images |
|---|---|---|---|---|
| qwen 2.1 quality t2i | 51.3 s | **43.2 s** (−16%), peak 60 GB | both clean (no chat overlap) | same quality |
| fibo 2.0 dev t2i | 391.5, 368.1 s (avg 380) | 377.0, 386.9 s (avg 382) | paired, chat load on both (8–15 overlapping requests) | same quality |
| ideogram v4 t2i | 195.9, 204.9 s (avg 200) | 204.9, 187.1 s (avg 196), peak 32 GB | paired, chat load (1–4 overlapping requests) | same quality, same quirk (below) |

Fibo and Ideogram are ties: per step, MLX and MPS run these models at the same speed. Only
Qwen gains (16%), and that is too little to justify a second engine on its own. The big win on
this host was the weight format and launch flags ("Speeding up our side" above), not the engine;
what remains is the GPU itself.

Ideogram quirk: with this prompt ("clean product photo", plain background) Ideogram 4 sometimes
paints a grey-white checkerboard, the usual "transparent background" pattern, where the
background should be. It shows on both engines: ComfyUI at seeds 12345 and 1 (also on Dec 5,
before the launch flags), mflux at seed 2, out of 4 seeds each. It comes from the model, not the
engine or Comfy-Org's re-quantized weights.
**Paired runs:** that evening the router never had a quiet minute (248 chat requests in two hours,
longest gap 29 s), so `mlx_bench.py --force` / `comfy_bench.py --force` ran back to back, order
flipped each round, so both engines shared the same load. Absolute times are inflated (Fibo
380 s vs 254 s clean); the comparison between them holds.

Rule: try the kit's exact file first (same weights = fairest comparison);
only when MPS fails or falls back to CPU, download the family's fp16/bf16
(or fp8) alternate from the same or a Comfy-Org repo, note it here, and
record it in the case's `notes` when regenerating `cases.json`.

## Fairness rules (both sides)

- One job at a time; ComfyUI's queue must be empty before a case.
- Identical graphs, prompts, seeds (`12345`), sizes and steps — all pinned
  in `cases.json` from the kit registry, so a workflow-file drift cannot
  silently change the work.
- Wall time from submit to history-done is the comparable number. Memory
  columns differ in kind (Mac: system rise + process tree + GPU alloc;
  Windows: VRAM + system) — printed, never ratioed.
- First-run effects: each family's first case is `cold` (model load). S.'s
  registry `typical_seconds` are estimates at default settings validated at
  reduced size — they are a placeholder column until his real run lands.
