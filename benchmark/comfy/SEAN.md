# ComfyUI speed benchmark — instructions for Sean

We are comparing the same ComfyUI workflows on your RTX 5090 and on the Mac host (M5 Max),
to find out where the Mac loses time. We need **measured** numbers from your machine: the
"~20 s" figures in the kit are estimates, not runs.

It takes about **1 to 1.5 hours** for the image workflows, then optionally another hour for
the videos. You do not need to install anything: the script uses only Python 3.10+.

## Before you start
- Start ComfyUI the way you normally do (`run_nvidia_gpu.bat`), **with your usual settings** —
  we want your real setup, so do not add or remove flags. The benchmark records the launch
  flags, ComfyUI version, torch version and GPU driver by itself.
- The models for the kit's workflows must be in place (same files as the kit uses).
- Close other GPU-heavy programs (games, video, another ComfyUI) and leave the machine alone
  while it runs. A hot, busy GPU gives slower numbers.
- If your ComfyUI is not v0.47.0, that is fine, just tell us the version.

## Run it
Open PowerShell in the folder that contains `comfy\` (this folder's parent), then:

```powershell
# 1. quick check: is ComfyUI reachable, are all files here? (runs nothing)
py -3 comfy\comfy_bench.py --check

# 2. the image workflows, each run twice (first = cold, second = warm)
py -3 comfy\comfy_bench.py --no-video --repeat 2

# 3. optional, later: the video workflows (slower)
py -3 comfy\comfy_bench.py --only minimax_h3_video,ltx_2_5 --repeat 2
```

If it stops (power, a crash, you pressed Ctrl+C), run the same command again with `--resume`
added: finished cases are kept.

The script prints one line per case, for example
`-> done 41.2s (exec 38.9s) warm 17.4s`. "exec" is ComfyUI's own clock; "warm" is the second
run, after the models are loaded.

## Send it back
Send us the folder **`results\`** (it contains one folder named after your machine, with
`comfy-all.json` and possibly `comfy-minimax-h3-video-ltx-2-5.json`). Those files hold only
timings, memory numbers, ComfyUI's launch settings and the fixed test prompts and seeds that
are in this package. No personal data.

Please also tell us, in a message:
1. your ComfyUI launch line (the `.bat` contents) if you changed it from the default;
2. anything unusual (another program was running, a case needed a different model file, ...).

## Notes
- The benchmark writes its images into your ComfyUI `output` folder with names starting with
  the case name (for example `qwen_2_1_turbo_text_to_image_00001_.png`). Delete them afterwards if you like.
- Cases that need an input picture use the three small images in `comfy\fixtures\`.
- One case at a time; the script waits for ComfyUI's queue to be empty before each one.
