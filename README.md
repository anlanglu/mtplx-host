# MTPLX Shared Models — Installation Guide

## Overview

Five local MTPLX models run on a 128 GB MacBook via a FIFO RAM queue/router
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

Flash-Next loads ~99 GB and evicts other models — the first request triggers a
brief 503 on the other models. That's expected.

### Image generation (host-side job service)

There is a sixth capability, but it is **not** a router chat model:
`mtplx-image-service.py` runs MiniMax H3-Image via MLX (`h3-image-mlx`)
**on this host** and serves a small JSON job API from `127.0.0.1:8006`:

- `POST /v1/jobs` — submit a job (returns a job id + queue position)
- `GET /v1/jobs/<id>` — poll status (`queued` reports queue position)
- `GET /v1/jobs/<id>/image` — finished PNG, served only to the key that
  submitted the job (or the admin key)
- `GET /health` — open

Jobs are serialised through one FIFO queue (the CLI reloads weights per
call), so roughly 30 s per 1024² image plus any queue wait. It is exposed
to the tailnet with `tailscale serve --bg --set-path /image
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
edge). Exposed with `tailscale serve --bg --set-path /video
http://127.0.0.1:8005`, managed by launchd agent `com.anlanglu.mtplx-video`,
and covered by the same MiniMax Community License caveat as H3-Image.
Like image generation, remote users install nothing extra — the
`mtplx-image-generation` plugin also ships a `generate_video` tool that
polls this service (multi-hour timeout).

---

## Host Setup (MacBook)

The host runs the router and model downloads. See `mtplx-router.sh` and
`mtplx-router.py` for the core.

### Router management

```bash
cd ~/repos/mtplx-host
./mtplx-router.sh start    # start the router
./mtplx-router.sh stop     # stop the router
./mtplx-router.sh check    # verify all 5 endpoints
./mtplx-router.sh key add <name>   # create a key for a remote user
./mtplx-router.sh key rm <name>    # revoke a user's key
./mtplx-router.sh key list           # list all users
./mtplx-router.sh key show <name>    # show a key (shown once at creation)
```

### Key management

Keys are stored as SHA-256 hashes in `~/.mtplx/router-keys.json`. They are shown
**once** at creation time — not re-readable later. To re-issue a key, use
`key rm` then `key add --force`.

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

> **Never point `/` at the static server (8199).** The model API is served by
> the router at 8100; the Python static server cannot handle POST, so every
> model request will fail with HTTP 501. Add new static routes with
> `tailscale serve --bg --set-path /<name> <target>` instead of re-mapping `/`.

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
