# New host setup plan

Goal: one script that turns a fresh Apple Silicon Mac into a working mtplx host, with no
AI agent and no tokens. You give it the amount of RAM, where the models should live, and
where the models come from (copied from the current host, or downloaded from Hugging Face).
It does the rest and can be re-run safely after any failure.

Status: plan only, nothing built yet. Written 2026-12-06.

## How it is run

```
git clone https://github.com/<you>/mtplx-host ~/repos/mtplx-host
~/repos/mtplx-host/setup/new-host.sh --ram 256 --data-dir /Volumes/Models/mtplx \
    --copy-from anlanglu@169.254.12.162
```

| Option | Meaning |
|---|---|
| `--ram <GB>` | Required. Sizes the router budget and decides what fits (see Memory). The script compares it with the real RAM and warns if they differ. |
| `--data-dir <path>` | Where the big folders live. Default `~/.mtplx` (internal disk). Can be an external drive. |
| `--place <name>=<path>` | Override for one folder, e.g. `--place comfyui=/Volumes/B/comfyui` when one drive is not big enough. |
| `--copy-from <ssh host or folder>` | Copy weights from the old host over SSH, or from a folder made by `new-host.sh export` (e.g. on the T7). **Default source when given.** |
| `--download` | Download from Hugging Face instead (or `--download-missing`: copy what exists, download the rest). |
| `--models <file>` | List of Hugging Face links, one per line, with an optional role. Default: generated from the active model configs plus the media stacks. |
| `--include-retired` | Also bring the retired models (about 340 GB more). Off by default. |
| `--skip video,comfy,3d,image` | Leave out whole stacks. |
| `--check` | Dry run: what is missing, how much space each place needs against free space, how long the copy should take. Changes nothing. |

Every step checks first and only does what is missing, logs to `~/.mtplx/logs/setup.log`,
and the whole script can be re-run.

## What gets moved (measured on the current host)

| Folder | Size | Notes |
|---|---|---|
| `models/` active chat (qwen4, qwen4ou, qwen4ou8, inkling) | 167 GB | |
| `models/` retired (9b, 27b, 35b, flashnext, sushi, qwen4u) | 341 GB | skipped unless `--include-retired` |
| `comfyui/ComfyUI/models` | 584 GB | the bf16 families we fetched; copy, no re-download |
| `h3-video-mlx` | 107 GB | weights copied, venv rebuilt |
| `ltx-mlx` | 82 GB | |
| `h3-image-mlx` | 64 GB | weights copied, venv rebuilt |
| `~/.cache/huggingface/hub` (TRELLIS, DINOv3, BiRefNet) | 27 GB | |
| `trellis-silicon`, `upscaler`, `comfyui-kit-v3` | about 2 GB | kit is copied as-is (93 MB), outputs/runs excluded |
| **Total, active only** | **about 1.03 TB** | |

**Never copied:**
- `~/.omlx/cache` (702 GB). It is oMLX's SSD prompt cache and rebuilds itself.
- The venvs. They hold absolute paths and are rebuilt on the new Mac.
- `omlx-models/` symlinks. These are absolute and get regenerated.
- Logs, metrics, scratch folders, and sealed jobs (those expire within 48 h anyway).
- **Anything to do with access.** That means `router.key`, `router-keys.json`, the vault keys
  and the Tailscale identity. The new host starts from a blank slate (see Access).

## Access: a blank slate

Nothing from the old host's access setup carries over.
- **Keys.** A new admin key goes in `~/.mtplx/router.key` (mode 600, never printed). The new
  `router-keys.json` is empty, so every friend gets a new key from the new host. Old keys stop
  working when the old host goes off.
- **Classes.** `model-classes.json` starts from a template kept in git
  (`setup/model-classes.default.json`). The template holds which models are unrestricted,
  restricted or retired, but no people. Who may use a restricted model is granted again per key.
- **Tailscale.** A fresh login on the new Mac, with a new machine name, and the 8 Funnel paths
  mapped from scratch. If it's a different tailnet, the public URL changes. Today it is
  `mtplx-host.taild96075.ts.net`, written into about a dozen files:
  - the two client installers
  - the image-generation and session-header plugins
  - the comfy wrapper
  - the website (`index.html`, `usage.js`)
  - the READMEs
- **One place for the URL.** Before the move, all of those read it from one place. The host repo
  gets a `HOST_URL` file, and the client and website get a single constant each. Then a script,
  `setup/set-host-url.sh <new url>`, rewrites them and shows the diff.
- **Pushing the new URL out.** After that come a client release and a website sync. Friends
  reinstall with their new key, which they need to do anyway.

## Storage: internal or external

The services all look under `~/.mtplx/...`. Rather than change every script, the setup puts each
big folder at its chosen place and leaves a symlink in `~/.mtplx` pointing to it. No service code
changes, and folders can be moved later with one command (`new-host.sh move comfyui /Volumes/B`).

Extra steps when a folder is on an external drive:
- **Check the drive.** It must be APFS (the script refuses exFAT, because of permissions and
  symlinks) and fast enough. It runs a short read test and warns below about 2 GB/s, since model
  load time follows drive speed.
- **Keep the drive quiet.** Turn off Spotlight indexing on the folder and exclude it from Time
  Machine.
- **Mount guard.** At boot, launchd can start the services before the drive is mounted. A small
  wrapper makes each model service wait for the volume (up to a few minutes), and
  `mtplx-router.sh check` reports "data drive not mounted" instead of "model missing".
- **oMLX SSD cache stays on the internal disk** by default. It is write-heavy, and the internal
  disk is fastest.

`--check` prints a table of each folder, where it will go, the size needed and the free space
there, and stops if anything does not fit.

## Where the weights come from

**1. Copy from the old host (default).** This takes hours; a fresh download takes days and can
break midway.
- **The link.** The current SSH link (169.254.x.x) is a Thunderbolt Bridge, the fastest option.
  The script uses `rsync -a --partial --info=progress2` per folder, so it resumes after any
  interruption and skips files already there.
- **Throughput.** For speed it may run 2 to 4 folders in parallel, or stream with tar for the
  big ComfyUI tree. Expect roughly one to two hours for 1 TB over Thunderbolt. Wi-Fi or Tailscale
  works but is much slower.
- **Verification.** After copying, it compares file lists and sizes against the source and checks
  the hashes in each model's `.safetensors` index where present.
- **The old host keeps serving.** It only reads, and the copy can be niced.
- **Drive option.** `new-host.sh export /Volumes/T7/mtplx-export` on the old host writes the same
  layout to a drive, and `--copy-from /Volumes/T7/mtplx-export` reads it on the new one. Use this
  if the two Macs cannot be connected.

**2. Download from Hugging Face (`--download`).**
- **Downloader.** A resumable, parallel downloader generalised from
  `benchmark/comfy/fetch_models.sh`. It resumes partial files, which the current one does not
  (that is why the pause restarted two files).
- **Token.** Gated repos (FLUX Klein, LTX, TRELLIS) need a Hugging Face token. The script asks
  once and stores it only in the Hugging Face cache, through the same private header file we use
  today.
- **Model list.** The ComfyUI families come from the list in `fetch_models.sh` (the bf16 set we
  confirmed). Chat models come from `MODEL_ORG`/`PACK` in each `.conf`.

**3. Mixed (`--copy-from ... --download-missing`).** Copies what the old host has and downloads
the rest, e.g. a new model added only on the new Mac.

A Hugging Face link that matches no existing config gets a starter config marked provisional,
until the benchmark measures it.

## Memory

From `--ram`:
- **Router budget:** about 78% of RAM, always leaving at least 24 GB for macOS. That gives
  128 → 100 (today), 192 → 150, 256 → 200, 512 → 400. The margin stays at 6 GB.
- **What fits:** each media lease is checked against the budget, e.g. video needs 92 GB. Anything
  that cannot fit is left disabled, with a note in the summary.
- **Later:** after the optional benchmark, `fit.py --apply` replaces the estimates with measured
  numbers.

## Steps, in order

1. **Preflight.** Apple Silicon, macOS version, RAM, and the storage table from above.
2. **Base tools.** Xcode command-line tools, Homebrew, Python 3.12, git, ffmpeg, and the
   Tailscale app.
3. **Repos.** Clone `mtplx-host`, `mtplx-client` and `timeshare-website` into `~/repos/`. They are
   public, so no login.
4. **Engines.** oMLX (brew tap plus `--with-custom-kernel`) and the MTPLX runtime. The router also
   gets `cryptography`.
5. **Storage.** Create the folders at their chosen places, plus the symlinks.
6. **Weights.** Copy or download (see above), then verify.
7. **Media stacks.** Rebuild venvs for image, video (clone plus our `patches/`), 3D, upscaler,
   ComfyUI pinned to v0.47.0 with its custom nodes, and the kit venv. Regenerate the
   `omlx-models` symlinks.
8. **Generated config.**
   - The 14 launchd plists, from templates with the right home folder and paths (today they
     hard-code `/Users/anlanglu`).
   - The budget computed from `--ram`.
   - A fresh admin key, an empty keys file, and classes from the template.
9. **Tailscale.** A fresh login (the one interactive step) and the machine name. The script maps
   the 8 Funnel paths, prints the new public URL, and runs `set-host-url.sh` against the local
   repo clones. It doesn't push or release.
10. **Start and verify.**
    - Load the launchd jobs and health-check every port.
    - Run the existing self-tests: router selftest, `review_e2e`, `comfy/secure_e2e`,
      `comfy/lease_e2e`.
    - Print a summary of what is running, what was skipped and why.
11. **Optional `--benchmark`.** The quick benchmark ladder, then `fit.py`.

## Cutover (printed at the end as a checklist)

1. Check the new host on its new URL with your own new key. The self-tests have already passed.
2. Commit the URL change, release the client, and sync the website. Then the website and new
   installs point at the new host.
3. Issue new keys to friends, who rerun the installer with them.
4. On the old host: bootout the launchd jobs, turn off Funnel, and remove it from the tailnet.
   Keep its files until the new host has run a few days.

## What we need from Sean

Nothing. We already have everything on this host:
- The kit is copied from `~/.mtplx/comfyui-kit-v3` (our copy of his v3).
- The ComfyUI models are copied from this host.
- For a fresh download, his list is already in `fetch_models.sh`.

Only two things would change that: if he releases a newer kit we want, or for his benchmark
numbers to compare against the new Mac.

## Build order

0. Put the host URL in one place, plus `set-host-url.sh` and the classes template. This can ship
   now with no behaviour change.
1. `--check` plus the storage table. Useful on the current host right away.
2. The copy step (rsync per folder, verify) and `export`.
3. Plist templates, plus the budget from `--ram`.
4. Engines, venvs and media stacks.
5. The resumable downloader (`--download`).
6. Tailscale, self-tests and the cutover checklist.

Test plan: run `--check` on the current host, then do a full run into a scratch user account
(or a spare Mac) with `--skip video,comfy` to keep it quick, then a full run on the new Mac.
