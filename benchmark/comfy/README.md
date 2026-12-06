# ComfyUI cross-benchmark (vs Sean's RTX 5090 box)

Sean runs **comfyui-agent-kit-v2**: 21 validated ComfyUI workflows (image,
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
| `cases.json` | the bench definition: 21 cases, fixed values + registry targets, fixtures, Sean's `typical_seconds` estimates. Generated — edit `make_cases.py`, not this. |
| `make_cases.py` | regenerates `cases.json` from a kit checkout (`--kit DIR`, default `$COMFY_KIT` or `~/Downloads/comfyui-agent-kit-v2`). Re-run after a kit update and commit the diff. |
| `comfy_bench.py` | the runner. Stdlib-only, Python 3.10+, macOS **and** Windows. Talks to ComfyUI's HTTP API (`--base`, default `http://127.0.0.1:8188`) — no MCP needed. |
| `fetch_models.sh` | host-side: downloads every model file the 21 workflows need (~230 GB) into `~/.mtplx/comfyui/ComfyUI/models`. `--check` lists what is missing. |
| `compare.py` | joins two result files (ours + Sean's) into a markdown table + JSON. |
| `workflows/`, `custom_nodes/`, `fixtures/` | vendored graphs, nodes, and the three input images (below). |

Results land in `benchmark/results/<chip>-<RAM>GB/comfy-*.json` — the same
folder and spirit as `media-*.json` (this Mac: `M5Max-128GB`; Sean's box
will be e.g. `RTX5090-64GB`).

## Running on this host

One-time setup (all under `~/.mtplx/comfyui/`, nothing committed):

```bash
git clone https://github.com/comfyanonymous/ComfyUI.git ~/.mtplx/comfyui/ComfyUI
cd ~/.mtplx/comfyui/ComfyUI && git checkout v0.47.0   # the version Sean validated on
/opt/homebrew/bin/python3.12 -m venv ~/.mtplx/comfyui/.venv
~/.mtplx/comfyui/.venv/bin/pip install -U pip
~/.mtplx/comfyui/.venv/bin/pip install torch torchvision torchaudio   # MPS is built in
~/.mtplx/comfyui/.venv/bin/pip install -r requirements.txt huggingface_hub
cp -R ~/repos/mtplx-host/benchmark/comfy/custom_nodes/* ComfyUI/custom_nodes/
# gated repos (FLUX.3 Klein, LTX 2.5): accept the licenses once with the host's HF account
~/.mtplx/comfyui/.venv/bin/hf auth login
# models (~230 GB; the xet CDN throttles per connection, so fetch_models.sh
# downloads in up to 16 parallel range chunks spread over the three fastest
# CDN IPs — a few MB/s aggregate, hours not days; resumable and idempotent —
# run detached):
nohup ~/repos/mtplx-host/benchmark/comfy/fetch_models.sh > ~/.mtplx/logs/comfy-fetch.nohup.log 2>&1 &
```

Run + serve:

```bash
cd ~/.mtplx/comfyui/ComfyUI && ~/.mtplx/comfyui/.venv/bin/python main.py --port 8188 &
cd ~/repos/mtplx-host/benchmark
./run.sh comfy              # all 21 cases (videos are slow; --only to slice)
./run.sh comfy --only ltx_2_5 --resume
./run.sh comfy --check      # ComfyUI up? graphs + fixtures present?
```

The runner refuses to start while the router is busy (same fairness rule as
`media.py`; `--force` overrides). Cases run grouped by family; the first case
of each family is recorded `cold: true` because it pays the model load —
compare warm numbers, or run twice with `--resume` and keep the second run.

## Running on Sean's side

**Ready-made package and instructions: `SEAN.md`** (also zipped as
`~/local_ai_host/sean-comfy-bench.zip`). The runner records, per case, the cold first run and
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

| Sean's (Windows/NVIDIA) | Here (macOS/M5 Max) | Notes |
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
| ideogram | fp8_scaled | **yes, as-is** (2026-12-05) | none — 112.4 s vs Sean's ~30 s estimate; tree peak 26.6 GB (`comfy-ideogram.json`) |
| fibo | int8_convrot | **yes, as-is** (2026-12-05) | none — 343.0 s vs ~30 s estimate (slowest image family so far); tree peak 20.0 GB (`comfy-fibo.json`) |
| qwen_image_2_1 | int8_convrot | **yes, as-is** (2026-12-05) | none — all 5 cases done: t2i cold 78.2 s / turbo 26.1 s, edit 120.5 s, turbo edit 30.2 s, inspired 116.5 s; tree peak 25.4 GB (`comfy-qwen-image-2-1.json`) |
| minimax_h3_image | int8_convrot + nvfp4_awq + w4a8 | loads and samples, but the 32B **nvfp4_awq encoder runs emulated on CPU** | second attempt (v2 graphs): t2i **interrupted at the TextGenerateV2 node** (23:15) after 167 s; edit **crashed ComfyUI** (connection reset, tree peak 147 GB — memory pressure). The v3 graphs switch that enhancer branch off — vendoring them is the candidate fix, with an int8/bf16 encoder swap (kit v3 §1.2 G) as backup (`comfy-minimax-h3-image.json`). **2026-12-06 quick run: the v2 t2i does complete — 2 h 31 m total, ~2 h 27 m of it the w4a8 9B prompt enhancer on CPU (~3000 tokens at 2–3.5 tok/s); the H3 16MP sampling itself is 4 m 10 s (6 steps, 42 s/step) + VAE** (`comfy-quick.json`) |
| minimax_h3_video | int8_convrot | ? | |
| krea_2 | fp8_scaled | **yes, as-is** (2026-12-05) | none — t2i 191.7 s, style-reference LoRA 116.4 s vs ~20 s friend estimates (fp8 emulated on MPS); tree peak 21.0 / 26.9 GB (`comfy-krea-2.json`) |
| flux_3_klein | int8_convrot + w4a8 | **yes, as-is** (2026-12-06) | none — t2i wall 1751.8 s, but ~29 m of it is the w4a8 9B prompt **upsampler on CPU** (~6.4 tok/s); the flux sampling itself is a small fraction; tree peak 36.5 GB (`comfy-quick.json`) |
| ltx_2_5 | int8_convrot | ? | |
| flux_fill | fp16/bf16 (t5xxl, fill dev) | **yes, as-is** (2026-12-06) | none — outpaint preview wall 94.5 s / exec 92.4 s (vs Sean's 24.2 s); tree peak 32.4 GB (`comfy-quick.json`) |

**2026-12-05 follow-up (v3 kit):** the kit's `model_compatibility.json` lists bf16 alternates
for the families above and `fetch_models.sh` now has them as families (`fibo_bf16`,
`qwen_bf16`, `krea_bf16`, `klein_bf16`, `ltx_bf16`, plus `extras` and `audio`). For
`minimax_h3_image` the nvfp4_awq encoder has an **int8_convrot** sibling in the same repo
(`h3_enc`, 27 GB, the format fibo/qwen already run in on MPS) and a bf16 one (51.5 GB in
`Comfy-Org/MiniMax-H3`, not fetched). H3 video has `minimax_h3_fl2va_pruned_bf16` (40 GB)
and an fp16 video VAE. Re-run each family's cases after its files land and update the table.

**2026-12-06: first cross-benchmark vs Sean's real run.** Sean ran the quick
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
our constraint (tree peaks ≤ 36.5 GB of 128 GB); Sean peaks at 30.5 GB of his
32 GB VRAM — he is the bound side. Caveats: our run had contention (HF model
downloads + chat traffic), his had 4.6 GB VRAM used by other apps; every warm
repeat was a node-cache hit on both machines. The two enhancer cases need
`--timeout 7200`+ (minimax: 9093 s), and a timed-out case leaves its prompt
running in ComfyUI — interrupt it, or the next cases each burn 300 s on
"queue never emptied".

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
- First-run effects: each family's first case is `cold` (model load). Sean's
  registry `typical_seconds` are estimates at default settings validated at
  reduced size — they are a placeholder column until his real run lands.
