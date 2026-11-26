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
- `/mtplx-install/` → `~/repos/mtplx-host/public/` (static files)

> **Note:** Static file serving on the Tailscale `serve` route currently returns
> 403 on this build. Users must copy the installer script manually to remote
> machines (via scp, AirDrop, etc.).

### Router autostart

The router does **not** auto-start after reboot. Users must run
`./mtplx-router.sh start` manually.

---

## Client Setup (macOS)

Each remote user installs OpenCode locally and points it at the host router.

### 1. Copy the installer

Copy `mtplx-client-install.sh` to the remote machine (scp, AirDrop, USB, etc.):

```bash
scp ~/repos/mtplx-host/mtplx-client-install.sh <user>@<remote>:/tmp/
```

### 2. Get a key from the host admin

Ask the host admin to run:

```bash
./mtplx-router.sh key add <Your Name>
```

They will give you the key value (shown once).

### 3. Run the installer

On the remote machine:

```bash
cd /tmp
chmod +x mtplx-client-install.sh
./mtplx-client-install.sh \
  --base https://<host-tailnet-name>.ts.net \
  --key mtr_XXXXXXX
```

**What it does** (in order):

1. Installs Tailscale (via Homebrew cask) and logs in if needed
2. Installs OpenCode (latest release)
3. Installs the `mtplx-session-headers` plugin (byte-identical to host version)
4. Writes `~/.config/opencode/opencode.jsonc` with all 5 providers
5. Verifies connectivity to the router

**Options:**
- `--fresh` — write a clean MTPLX-only config (preserves existing config as
  backup)
- Without `--fresh` — merges MTPLX providers into any existing config,
  preserving other providers

Re-run anytime to re-verify or repair.

### Updating after the host changes models

The installer now **discovers model IDs from the host at install time** instead
of shipping hardcoded values. If the host adds, removes, or renames models,
existing clients just re-run the same command — the script overwrites the MTPLX
providers with the discovered IDs and leaves any non-MTPLX providers untouched.

If the model IDs haven't changed (most of the time), re-running is a no-op and
harmless. Existing clients who already ran the old installer **don't need to do
anything** — their config is already correct.

---

## Client Setup (Windows)

Each remote user installs OpenCode locally and points it at the host router.

### 1. Copy the installer

Copy `mtplx-client-install.ps1` to the remote machine (scp, USB, etc.):

```powershell
Copy-Item mtplx-client-install.ps1 C:\Users\<user>\Downloads\
```

### 2. Get a key from the host admin

Ask the host admin to run:

```bash
./mtplx-router.sh key add <Your Name>
```

They will give you the key value (shown once).

### 3. Run the installer

Open PowerShell 5.1+ (or PowerShell 7) as a regular user:

```powershell
cd C:\Users\<user>\Downloads
.\mtplx-client-install.ps1 -Base "https://<host-tailnet-name>.ts.net" -Key "mtr_XXXXXXX"
```

**What it does** (in order):

1. Installs Tailscale (via winget) and logs in if needed
2. Downloads and extracts OpenCode for Windows
3. Installs the `mtplx-session-headers` plugin (byte-identical to host version)
4. Writes `%USERPROFILE%\.config\opencode\opencode.jsonc` with all 5 providers
5. Verifies connectivity to the router

**Options:**
- `-Fresh` — write a clean MTPLX-only config (preserves existing config as
  backup)
- Without `-Fresh` — merges MTPLX providers into any existing config,
  preserving other providers

Re-run anytime to re-verify or repair.

---

## Using OpenCode

After installation, open a new terminal and run:

```bash
opencode
```

- Starts on **MTPLX 27B** by default
- Switch models with `/models`
- Subagents run on **9B** (`mtplx`)
- If you see 503 errors on the first Flash-Next request, that's normal
  (it loads ~99 GB and evicts other models). Subsequent requests will be fast.

Your API key and the host URL live in `~/.config/opencode/opencode.jsonc`.

---

## Configuration Reference

All providers share these settings:

- **context**: 65536
- **KV cache**: q8
- **output**: 16384
- **compaction**: `{ "auto": true, "buffer": "25%" }`

---

## Troubleshooting

### "Could not connect" / "NeedsLogin"

Open the Tailscale app and log in. The installer handles this automatically on
first run.

### 503 on model requests

The router may be processing a queued request or loading Flash-Next. Wait a
moment and retry.

### Key rejected (401)

The host admin may have revoked your key. Ask them to run:

```bash
./mtplx-router.sh key rm <Your Name>
./mtplx-router.sh key add <Your Name>
```

Then re-run the client installer with the new key.

### Static serve 403

If you need to serve files from the host via Tailscale `serve`, try a
world-readable directory like `/Users/Shared/mtplx-install/` to isolate whether
the issue is macOS TCC/ACL or the Tailscale build.
