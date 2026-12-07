# ComfyUI speed benchmark: the full run, instructions for Sean

Thanks for the quick run on 6 December. This time we would like **all 21 workflows**, images and
videos, so every case has a time measured on your RTX 5090 instead of the kit's estimate. The Mac
ran the same 21 on 7 December.

This is the same package as last time: the same kit-v2 workflows, prompts, seeds and input images.
The runner has two additions: `--check` now also tells you whether your ComfyUI has every model file
the workflows load, and `--unload-between` starts each model family from a cold load, the way the
Mac's run did.

It should take **about 30 to 45 minutes**: the kit's own estimates add up to 18 minutes of
generation, plus loading each of the 10 model families from disk. You do not need to install
anything: the script uses only Python 3.10+.

## Before you start
- Start ComfyUI the way you normally do (`run_nvidia_gpu.bat`), **with your usual settings**.
  We want your real setup, so do not add or remove flags. The benchmark records the launch flags,
  ComfyUI version, torch version and GPU driver by itself.
- The models are the kit's files, as last time, plus the two video families (LTX 2.5 and
  MiniMax H3 video). Step 1 below lists anything missing.
- Close other GPU-heavy programs (games, video, another ComfyUI) and leave the machine alone while
  it runs. A hot, busy GPU gives slower numbers.

## Run it
Open PowerShell in this folder (the one that contains `comfy\`), then:

```powershell
# 1. check: is ComfyUI reachable, and does it have every model file the 21 workflows load? (runs nothing)
py -3 comfy\comfy_bench.py --check

# 2. the full run: all 21 cases, one at a time, each model family starting from a cold load
py -3 comfy\comfy_bench.py --unload-between
```

If step 1 says model files are missing, you can download them and check again, or just go ahead:
those cases record an error and the rest run normally. Either way, tell us which ones were missing.

If the run stops (power, a crash, you pressed Ctrl+C), run the same command again with `--resume`
added: finished cases are kept.

The script prints one line per case, for example `-> done 41.2s (exec 38.9s)`. "exec" is
ComfyUI's own clock: model loading, sampling and decoding, without upload or queue time.

Why no `--repeat 2` this time: last time's warm repeats turned out to be ComfyUI cache hits on both
machines (0.1 to 2 seconds), so they measured nothing. `--unload-between` frees ComfyUI's loaded
models before the first case of each family (the same call as the kit's unload), so each family's
first case includes loading from disk, on your machine and on the Mac alike.

## Send it back
Send us the folder **`results\`**. It contains one folder named after your machine, with
`comfy-all.json` in it. That file holds only timings, memory numbers, ComfyUI's launch settings and
versions, and the fixed test prompts and seeds that are in this package. No personal data.

Please also tell us, in a message:
1. your ComfyUI launch line (the `.bat` contents) if you changed it from the default;
2. anything unusual (another program was running, a case needed a different model file, ...).

## Notes
- The benchmark writes its images and videos into your ComfyUI `output` folder, with names starting
  with the case name (for example `ltx_2_5_distilled_text_to_video_4090_defaults_00001_.mp4`).
  Delete them afterwards if you like.
- Cases that need an input picture use the three small images in `comfy\fixtures\`.
- One case at a time; the script waits for ComfyUI's queue to be empty before each one.
