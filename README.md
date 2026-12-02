# MTPLX Shared Models — Installation Guide

## Overview

Six local MTPLX models run on a 128 GB MacBook via a FIFO RAM queue/router
(port 8100), exposed over Tailscale. Each remote user runs their own OpenCode
so only prompts and token streams cross the wire (~1.2 MB/s upload).

### Models

| Provider ID | Model | Session Bank |
|---|---|---|
| `mtplx` | Qwen3.5 9B (shared) | 6 GB |
| `mtplx-27b` | Qwen3.8 27B | 8 GB |
| `mtplx-35b` | Qwen3.6 35B-A3B | 6 GB |
| `mtplx-inkling` | Inkling 2 Mini | 6 GB |
| `mtplx-flashnext` | Qwen3.8 Flash-Next 125B-A6B | 6 GB |
| `mtplx-sushi` | Qwen3.8 Flash-Next Uncensored 125B-A6B *(restricted; not yet loadable, see below)* | 6 GB |

**Sushi:** `yomie4343`'s uncensored checkpoint is a Sushi-native affine pack
(`qwen4_exp`) that mtplx 2.13.3 cannot load, so `sushi.conf` sets
`ENGINE=sushi` and `mtplx-serve.sh` launches it with the Sushi engine
(`brew install beamivalice/tap/sushi`, verified on 1.8.1; ~2 min load, ~61 GB,
with the vision tower, port 8007; `VISION=no` in the conf serves text only).

Flash-Next loads ~99 GB and evicts other models — the first request triggers a
brief 503 on the other models. That's expected.

### Image generation (host-side job service)

There is a further capability, but it is **not** a router chat model:
`mtplx-image-service.py` runs MiniMax H3-Image via MLX (`h3-image-mlx`)
**on this host** and serves a small JSON job API from `127.0.0.1:8006`:

- `POST /v1/jobs` — submit a job (returns a job id + queue position)
- `GET /v1/jobs/<id>` — poll status (`queued` reports queue position)
- `GET /v1/jobs/<id>/image` — finished PNG, served only to the key that
  submitted the job (or the admin key)
- `GET /health` — open

Jobs are serialised through one FIFO queue (the CLI reloads weights per
call), so roughly 30 s per 1024² image plus any queue wait. It is exposed
to the tailnet with `tailscale funnel --bg --set-path /image
http://127.0.0.1:8006` and managed by the launchd agent
`com.anlanglu.mtplx-image` (installed from `launchd/`). Remote users do
**not** install anything for it: their `mtplx-image-generation` OpenCode
plugin (shipped in `mtplx-client`) calls this service over the tailnet, so
even cheap computers and Windows boxes get in-band image generation. The
weights are gated behind the MiniMax Community License (unusable in
US/EU/UK/South Korea, and cannot be used to improve other AI models); keep
that caveat in mind when sharing this setup. The venv lives in
`~/.mtplx/h3-image-mlx/.venv` and the ~46 GB weights in
`~/.mtplx/h3-image-mlx/models` — neither is committed.

### Video generation (host-side job service)

Same story for video: `mtplx-video-service.py` runs MiniMax H3-Video via
MLX (`minimax-h3-mlx` port under `~/.mtplx/h3-video-mlx`) and serves the
same JSON job API from `127.0.0.1:8005` (`GET /v1/jobs/<id>/video` returns
the finished MP4; health reports `ready: false` until the ~115 GB weights
are downloaded). Jobs still run **serially** — image and video share one
host-wide MLX lock (`~/.mtplx/mlx-generation.lock`) so generation never
competes with itself. H3-Video is *slow*: a 5 s clip takes roughly 9 min
per sampling step and a 15 s clip about 1 h per step, so jobs need hours,
and the service enforces a 6 h timeout per job. Canvas options are limited
to `16x9 / 9x16 / 1x1 / 4x3 / 3x4` (H3 is trained for a 768-px short
edge). Exposed with `tailscale funnel --bg --set-path /video
http://127.0.0.1:8005`, managed by launchd agent `com.anlanglu.mtplx-video`,
and covered by the same MiniMax Community License caveat as H3-Image.
Like image generation, remote users install nothing extra — the
`mtplx-image-generation` plugin also ships a `generate_video` tool that
polls this service (multi-hour timeout).

### Image-to-3D generation (host-side job service)

`mtplx-3d-service.py` serves **Microsoft TRELLIS.2-4B** (Apple Silicon port
[`sanchez-kim/trellis-silicon`](https://github.com/sanchez-kim/trellis-silicon))
with the same job API as image/video on `127.0.0.1:8009`
(`GET /v1/jobs/<id>/model` returns the GLB; `/health` reports `ready: false`
plus the reason until the CLI exists). Launchd agent
`com.anlanglu.mtplx-3d`; route `tailscale funnel --bg --set-path /3d
http://127.0.0.1:8009`. Pipelines `512` / `1024` / `1024_cascade` lease
24 / 27 / 30 GB. Original Microsoft TRELLIS (v1) is CUDA-only and is not
served.

One-time install on the host (needs Python 3.11+, Xcode Metal toolchain:
`xcodebuild -downloadComponent MetalToolchain`):

```bash
git clone https://github.com/sanchez-kim/trellis-silicon.git ~/.mtplx/trellis-silicon
cd ~/.mtplx/trellis-silicon && bash setup.sh
source .venv/bin/activate && hf auth login
```

Accept the gated licenses on Hugging Face first, with the account whose token
is on the host:
[`facebook/dinov3-vitl16-pretrain-lvd1689m`](https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m),
[`microsoft/TRELLIS.2-4B`](https://huggingface.co/microsoft/TRELLIS.2-4B)
(and [`briaai/RMBG-2.0`](https://huggingface.co/briaai/RMBG-2.0) only if you set
`REMBG_MODEL=briaai/RMBG-2.0`; the default remover is the ungated BiRefNet).
The first run downloads ~15 GB of weights.

### Memory leases (image, video and 3D)

Those three services are not router models, but their working sets are huge
(image ~46 GB, video ~85 GB, 3D ~20-25 GB). Before each job a service takes the
host-wide MLX file lock and then asks the router for a **memory lease**
(`mtplx_lease.py`; image 52 GB, video 92 GB, 3D 24-30 GB):

- The router evicts idle chat models to make room, then counts the lease in
  its used-memory ledger, so chat requests cannot start models into that
  memory while a job runs. A chat request that needs memory waits until the
  lease is released (a video job can take hours).
- Leases are kept alive by polling and expire after 120 s without it, so a
  crashed service cannot pin memory. After a router restart a running job
  re-registers its lease automatically.
- If the router is unreachable the job runs anyway (file lock only).
- Access: `image`, `video` and `3d` have classes like chat models
  (`./mtplx-router.sh model set image|video|3d restricted`; stored in
  `model-classes.json`, enforced by the services via `mtplx_access.py`, which
  re-reads the files per request). A key needs the capability's class in its
  grant (`key classes NAME --classes ...`); the admin key is never gated.
  Currently all three are `restricted`.
- API (admin key only): `POST /router/lease {name, gb}`,
  `GET|DELETE /router/lease/<id>`; active leases show in `/router/status`
  under `leases`.

---

## Host Setup (MacBook)

The host runs the router and model downloads. See `mtplx-router.sh` and
`mtplx-router.py` for the core, and `mtplx-serve.sh` plus `model-config/`
for the model daemons (one launcher script, one config file per model).

### Router management

```bash
cd ~/repos/mtplx-host
./mtplx-router.sh start    # start the router
./mtplx-router.sh stop     # stop the router
./mtplx-router.sh check    # verify all 6 endpoints
./mtplx-router.sh key add <name>   # create a key for a remote user
                                 # (add --classes unrestricted,testing to
                                 #  grant specific model classes; default:
                                 #  all classes except restricted)
./mtplx-router.sh key classes <name> --classes ...  # regrant an
                                 # existing key without re-issuing it
./mtplx-router.sh key rm <name>    # revoke a user's key
./mtplx-router.sh key list           # list all users (with class grants)
./mtplx-router.sh key show <name>    # show a key (shown once at creation)
./mtplx-router.sh model list         # per-model access class
./mtplx-router.sh model set <key> <class>  # assign a model to
                                 # unrestricted | testing | restricted
```

Models belong to one of three access classes (`~/.mtplx/model-classes.json`;
models missing from that file are `unrestricted`): `unrestricted` = every
key holder may use it; `testing` = every key holder except those whose key
is granted fewer classes (e.g. Brady, granted only `unrestricted`);
`restricted` = only keys explicitly granted it (Sean, Anlang, and the
admin key). Five of the six models are `unrestricted`; `sushi` is `restricted`; new models should
be added to `testing` or `restricted` with `model set`. Key grants live
in `~/.mtplx/router-keys.json` (`classes` per key entry; keys without a
grant default to `unrestricted` + `testing`). The admin key and `--no-auth`
bypass class gating.

### Model daemons

All six model launchers live in one script; per-model settings live in
`model-config/<model>.conf`:

```bash
./mtplx-serve.sh 9b start          # start a model (args from its conf)
./mtplx-serve.sh 27b status        # check one daemon
./mtplx-serve.sh 35b parallel=off  # start with 1 decode (serial)
./mtplx-serve.sh flashnext session-cache=16 parallel=agent
```

The router normally starts and stops models on its own; use these commands
only to intervene manually. Each conf declares its memory estimate
(`BASE_GB` for weights plus runtime overhead, `KV_KIB` per token, plus
`PARALLEL`/`CONTEXT_WINDOW`); the router and the launcher both read those
numbers instead of hardcoding any per-model rule. Flash-Next reserves
80 GB against the router's 100 GB budget, so only the 9B can co-load with
it in practice — but that falls out of the estimates, and you stop the
other daemons first only if memory gets tight.

### Key management

Keys are stored as SHA-256 hashes in `~/.mtplx/router-keys.json`. They are shown
**once** at creation time — not re-readable later. To re-issue a key, use
`key rm` then `key add --force`.

Each key entry may carry a `"classes"` grant listing the model access
classes it may use (entries without one default to `unrestricted` and
`testing`). The router rejects chat requests for models whose class the
key does not hold with HTTP 403 `model_not_allowed`, and `/v1/models`
only lists the allowed models. The admin key can use every model
regardless of class.

Current users: *(see `mtplx-router.sh key list` on the host)*

### Usage tracking

The router records every request to `~/.mtplx/logs/usage.jsonl` (append-only
JSONL). The `usage` subcommand prints a summary table:

```bash
./mtplx-router.sh usage                 # last 7 days, all users
./mtplx-router.sh usage --days 30       # last 30 days
./mtplx-router.sh usage --key alice    # single user
./mtplx-router.sh usage --limit 20      # show 20 recent records
```

Output includes total requests, tokens, average throughput, breakdown by user
and model, and a table of recent records. The admin API also exposes this data
at `GET /router/usage?key=NAME&days=N&limit=N` (requires auth).

### Tailscale

The host uses the Tailscale **cask app** (system extension). The hostname is
configured during Tailscale setup. Serve config routes:

- `/` → `http://127.0.0.1:8100` (tailnet-only, ACME HTTPS)
- `/mtplx-install/` → `~/repos/mtplx-client/` (static files; client repo
  is the source of truth for the installer scripts)
- `/status` → `http://127.0.0.1:8198/` (`serve_site.py`, CORS-enabled
  static server over the TimeShare website repo; needed so the GitHub
  Pages site can fetch `status.json` cross-origin)
- `/image` → `http://127.0.0.1:8006` (image job service; see
  "Image generation" above)
- `/video` → `http://127.0.0.1:8005` (video job service; see
  "Video generation" above)
- `/3d` → `http://127.0.0.1:8009` (image-to-3D job service; see
  "Image-to-3D generation" above)

> **Never point `/` at the static server (8199).** The model API is served by
> the router at 8100; the Python static server cannot handle POST, so every
> model request will fail with HTTP 501. Add new routes with
> `tailscale funnel --bg --set-path /<name> <target>` instead of re-mapping `/`.

> **Use `funnel`, not `serve`, when adding routes.** The host is published with
> Funnel (public internet: the luckysourdough.com status page and off-tailnet
> clients depend on it). `tailscale serve --set-path ...` silently switches
> Funnel **off** for the whole host, leaving it "tailnet only". After any
> route change, check `tailscale serve status` says `(Funnel on)` and
> `curl -s -o /dev/null -w '%{http_code}' https://<host>.ts.net/status/status.json`
> returns 200.

### Status page

The frontend lives in the separate **timeshare-website** repo
(`~/repos/timeshare-website`) and is **served by GitHub Pages** at
`https://luckysourdough.com` (custom domain; set `CNAME` in the repo,
enforce HTTP→HTTPS in Pages settings). `index.html` is the public-facing
server status page (live queue wait, memory pressure, model table) with a
Stats tab that embeds the usage dashboard (`stats.html`).

Because Pages only serves **committed** files, `status.json` (overwritten
every 60 s by the `com.anlanglu.mtplx-status-refresh` launchd job, which
runs `update_status.py` — reads the admin key from `~/.mtplx/router.key`,
polls the router's `/router/status`, and publishes a key-free snapshot with
user names abbreviated to initials) is **not** committed. Instead,
`index.html` fetches it cross-origin from
`https://mtplx-host.taild96075.ts.net/status/status.json`, served by
`serve_site.py` (port 8198, launchd job `com.anlanglu.mtplx-site`) which
adds `Access-Control-Allow-Origin: *` — plain `python3 -m http.server`
does not. This is why the `/status` → 8198 Funnel/serve route must stay.

The **Usage Stats** tab embeds `stats.html`, which is now committed,
hand-written formatting (the generator no longer writes HTML): it renders
whatever is in `stats.json`, an untracked data file that
`generate_dashboard.py` regenerates hourly via the launchd job
`com.anlanglu.mtplx-stats-gen`. `stats.html` always fetches its data from
the 8198 route (`https://mtplx-host.taild96075.ts.net/status/stats.json`),
so the numbers stay fresh even when `stats.html` is served from GitHub
Pages — which never carries generated data. Editing formatting from any
computer works: edit + push, and the `com.anlanglu.mtplx-sync` job
(`sync-website.sh`, every 10 min) hard-resets both checkouts to origin and
re-runs the generator. Generated output is never committed, so refreshes
don't churn git history.

> **Note:** Static file serving on the Tailscale `serve` route works on the
> current build (verified for `/status` and `/mtplx-install`); if it ever
> returns 403, copy the installer script manually to remote machines (via scp,
> AirDrop, etc.).

### Domain (GoDaddy → GitHub Pages)

To serve the site at `luckysourdough.com`, in GoDaddy DNS: delete the
**Domain Forwarding** record, point `@` (A records) at GitHub Pages —
`185.199.108.153`, `185.199.109.153`, `185.199.110.153`,
`185.199.111.153` — and add a `CNAME` for `www` → `anlanglu.github.io`.
GitHub will issue the TLS cert for `luckysourdough.com` once DNS resolves
to Pages (may take a few hours; verify with
`gh api repos/anlanglu/timeshare-website/pages --jq .https_enforced` and
`curl -sI https://luckysourdough.com/`).

### Router autostart

The router, the static installer server, the model daemons, and the image
and video job services run as launchd user agents (`~/Library/LaunchAgents/`,
installed from `launchd/`); they start at **login**, not boot — remote users
get nothing until someone logs in after a reboot.

---

## Client Setup

Client installation (macOS and Windows installer scripts, usage, and
troubleshooting) lives in the **`mtplx-client`** repo
(`~/repos/mtplx-client/README.md`). Remote users should copy the installer
scripts from there and get a key from the host admin.
