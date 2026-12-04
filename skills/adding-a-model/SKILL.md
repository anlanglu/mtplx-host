---
name: adding-a-model
description: Add a new chat model to the MTPLX host (port, conf, engine, router, access class, website, client installers, release). Use when hosting a new model on mtplx-host or wiring an existing checkpoint into the router.
---

# Adding a model to MTPLX

End to end: weights → engine → conf → router → access class → website →
installer → release → verify. Edit and commit on the laptop under
`~/local_ai_host` (three repos), push, and `git pull` on the host
(`ssh anlanglu@169.254.12.162`, repos in `~/repos/`). NEVER develop on the
host: launchd `sync-website.sh` hard-resets its checkouts to `origin/main`
every 10 minutes. Host shell: `mtplx` and `brew` are not on the SSH PATH —
`export PATH="$HOME/.mtplx/bin:/opt/homebrew/bin:$PATH"`.

## 1. Pick the checkpoint

- Check the HF repo's `config.json` for `architectures` / `model_type`, total
  size, gated-ness, and license. Budget is 100 GB shared across chat models,
  image/video/3D leases and other resident weights — a model's resident
  footprint (not its file size) is what matters; MLX packs stream weights
  via mmap, so a quant larger than free RAM can still run.
- Engine: `mtplx` (default) serves the known Qwen3.x archs; `sushi`
  (`ENGINE=sushi`) for Sushi-native affine packs (`qwen4_exp`); `omlx`
  (`ENGINE=omlx`, jundot/omlx, port-scoped daemons) for brand-new archs —
  it added `qwen4_moe` day one. Prefer a quant the target engine explicitly
  supports (for oMLX, oQ builds; verify exotic quants load BEFORE writing
  the conf).
- Naming convention: key = short (`qwen4u`), `MODEL_ORG`/`PACK` = HF org +
  repo, pack dir on host = `~/.mtplx/models/<ORG>--<PACK>`, provider =
  `mtplx-<key>`, model id = lowercase `mtplx-<something>`, display name =
  human name.

## 2. Port

Allocate the next free port above the media services. In use:
8000 9B, 8001 27B, 8002 35B, 8003 inkling, 8004 flashnext, 8005 video
service, 8006 image service, 8007 sushi, 8008 qwen4, 8009 3D service,
8010 qwen4u, 8100 router, 8199 static site. Next free: **8011+**.
Verify on the host: `lsof -iTCP:<port> -sTCP:LISTEN`.

## 3. Download the weights

The host's link to the HF xet CDN can be throttled to ~10 KB/s on the IPs
DNS hands out. Old-style LFS repos are fine with `hf download`. For xet-
stored repos use the CDN-IP probing loop (template: host `~/.mtplx/
q4-curl-fetch.sh` — probes every `us.aws.cdn.hf.co` A record with a 4 MB
range, pins the fastest, resumes with `curl -C -`, verifies every safetensors
header, and writes `.sha256` LAST as the completion marker). Completion
detection MUST be a marker file, not size alone. For long downloads also arm
a background watcher that greps the marker or notices the downloader
process gone, and kill any `hf`/curl that stalls (a watchdog that kills the
hf process every 5 stagnant minutes makes the retry loop actually retry).

## 4. The conf — `mtplx-host/model-config/<key>.conf`

A shell snippet sourced by `mtplx-serve.sh` AND read by the router's
`load_specs()`. Required keys (missing one fails router load loudly):
`NAME PACK PORT MODEL_ID PROVIDER CONTEXT_WINDOW KV_QUANT PARALLEL BASE_GB
KV_KIB MAX_OUTPUT`. Optional: `MODEL_ORG` (HF org, default Youssofal),
`VISION` (no = router refuses image input), `ENGINE` (`mtplx` default |
`sushi` | `omlx`), `CHECK_FILES` (must-exist files, completion marker LAST),
`CHECK_DOWNLOAD`, `NOTE`, `OMLX_MEMORY_GUARD_GB`, plus launcher-required
`SCHED_MODE PROFILE DEPTH`. Copy `flashnext.conf` (mtplx) / `sushi.conf` /
`qwen4.conf` (omlx) as the template.

Memory numbers: `BASE_GB` = resident under load, `KV_KIB` = KiB per token —
measure with the context ladder (`benchmark/run.sh all`, `fit.py`) and put
the measurement commands in the conf as comments. Provisional numbers are
fine to ship (mark them PROVISIONAL) but revisit with
`benchmark/run.sh media`/`fit` — leases from media jobs require a router
with no traffic; never leave a lease held.

## 5. Router integration (`mtplx-host/mtplx-router.py`)

- Specs load automatically from `model-config/*.conf` at import →
  **router restart is required** for a new conf.
- Add `PROVIDER` to `DISPLAY_NAMES` (used by `/all_models` and the
  dashboard).
- `generate_dashboard.py`: add the port to `port_to_model`.
- Selftest asserts are dynamic (`set(BY_KEY)`-derived) but still run it:
  `./mtplx-router.sh selftest` on the host (runs offline, safe anytime).
- Restart only in a window where `/router/status` (admin key,
  `~/.mtplx/router.key`, never print it) shows `active: 0, queue: 0,
  leases: 0`, then `launchctl kickstart -k gui/$(id -u)/
  com.anlanglu.mtplx-router`. Restarting also stops ready models (they
  reload on next request, ~2 min). After restart: `./mtplx-router.sh check`
  and confirm the new key appears in `/router/status` models.

## 6. Access class

`~/.mtplx/model-classes.json` on the host (NOT in git — edit live, it
hot-reloads, no restart): new model goes in `"testing"` (every default key)
or `"restricted"` (explicitly granted keys only — that's the uncensored
class, see sushi). Default grant for new keys is `unrestricted,testing`.
Models absent from the file are `unrestricted`. CLI: `./mtplx-router.sh
model set <key> <class>` / `model list`.

## 7. Website (`timeshare-website/`)

- `index.html`: add a `cast-i` card in the models section (name, size ·
  window · access note in the muted span, one plain-language sentence).
- `app.css`: add `--m-<key>` swatch color (must not look like existing ones)
  and use it via `var(--m-<key>)`.
- `usage.js`: add the provider to the `MODELS` map (name, color, port) so
  the usage charts label it; unknown providers render as "Other".
- `learn.js`: once benchmarked, add the simulator entry (base/kib/ctx/pre/
  dec from the conf + benchmark results) and calibrate the router's
  `estimate_tokens` provider list in `mtplx-router.py` if it needs a
  specific fallback.
- The Models-and-media STATUS TABLE is automatic (rows come from
  `status.json`, generated on the host each minute from the router) — do
  NOT hand-edit `status.json`/`stats.json`; they're gitignored and
  regenerated.
- GitHub Pages deploys on push; the host mirror refreshes within the 10-min
  sync.

## 8. Client installers (`mtplx-client/`)

Every touchpoint, in BOTH `mtplx-client-install.sh` and
`mtplx-client-install.ps1`, byte-identical where they overlap:

1. config-strip provider list (`.sh` `for pid in [...]` Python heredoc;
   `.ps1` `foreach ($pid0 in @(...))` — single quotes!)
2. plugin provider set (`mtplxProviderIDs = new Set([...])`)
3. plugin provider loop (`for (const providerID of [...])`)
4. PROVIDERS table (`.sh` is a 4-tuple `(prefix, name, "id", fallback)`,
   `.ps1` a 3-tuple `(prefix, name, fallback)` — keep the shared strings
   identical)
5. CONTEXT map (`"<provider>": <context window>`)
6. `PREFERRED` list (new models go after their siblings; deprecated ones
   stay last)

Then: bump `INSTALLER_VERSION` in the `.sh` only (`YYYY-MM-DD-HHMM`),
`bash -n` both, confirm the `.ps1` still starts with the UTF-8 BOM
(`efbbbf`). When Python-embedding text changes, `re.subn` replacements
containing `\n` need a lambda, not a string.

## 9. Host README (`mtplx-host/README.md`)

Update the model count sentence, the Models table (provider ID | model |
session bank), and add a paragraph: engine + why, pack + size + port +
class, install command for the engine.

## 10. Release and host the new installer scripts

Gate first: the router must actually publish the provider —
`GET /router/models` (no auth; this is what the installer discovers from)
must include it. Installers skip providers the host hasn't published yet,
so releasing a few hours early is safe; releasing before the conf is
loaded is not (users would install without the provider entry and wonder
why).

The GitHub Release IS the hosting: the website buttons point at
`.../releases/latest/download/mtplx-client-install.(sh|ps1)`, and GitHub
serves the newest non-prerelease as `latest` — so a successful
`gh release create` is all it takes; no website change.

```
cd ~/local_ai_host/mtplx-client
git status --porcelain            # must be clean — assets are committed files
git tag v<INSTALLER_VERSION>      # tag must equal the .sh INSTALLER_VERSION string
git push -q origin --tags
gh release create v<INSTALLER_VERSION> \
  mtplx-client-install.sh mtplx-client-install.ps1 \
  --title "MTPLX client v<INSTALLER_VERSION>" \
  --notes "<one line: what's new + 're-run with --update'>"
```

Verify: `gh release list` shows it as Latest, and
`curl -sL https://github.com/anlanglu/mtplx-client/releases/latest/download/mtplx-client-install.sh | grep <new-provider>`
finds the new provider (GitHub's /latest/download redirect must resolve to
the NEW tag, not the old one). Then tell users: existing installs re-run
with `--update` (keeps base+key); a restricted-class model also needs their
key granted that class before it will serve them.

## 11. Verify

- `./mtplx-router.sh check` → `ok` (or BLOCKED while weights download).
- Chat: admin key POST `/mtplx-<key>/v1/chat/completions` with a small
  prompt; if `VISION=yes`, a 1x1-image request; a tool-calls request.
- Website: `https://mtplx-host.taild96075.ts.net/status/status.json`
  includes the model with the right `access`/`need_gb`.
- Memory: router `status` shows the measured `base`; compare with conf and
  fix the conf if the measured value is much higher.

## Gotchas

- macOS bash is 3.2 (no `declare -A`). Heredocs inside single-quoted remote
  `ssh '...'` strings need quoting care — split compound remote scripts into
  separate `ssh` calls rather than heredocs to avoid parse blowups.
- xet CDN ≠ LFS CDN: old repos download fine with `hf`; xet repos need the
  IP-pinning script (step 3). Same for the host's flaky general internet
  paths — always resume with `curl -C -`.
- Reasoning models emit `reasoning_content` — tests need generous
  `max_tokens`; new confs default `reasoning=false` in the request builder.
- Never restart the router with traffic; never print the admin key; never
  commit `status.json`/`stats.json`; never leave a media lease held.
