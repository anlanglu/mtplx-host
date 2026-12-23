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
- Engine: `mtplx` (default in the launcher) serves the known Qwen3.x archs (Inkling, the last
  model on it, retired 2026-12-22; no conf uses it now); `omlx`
  (`ENGINE=omlx`, jundot/omlx, port-scoped daemons) for brand-new archs —
  it added `qwen4_moe` day one. Prefer a quant the target engine explicitly
  supports (for oMLX, oQ builds; verify exotic quants load BEFORE writing
  the conf).
- A repo that is full-precision (check total size: BF16 ≈ 2 bytes/param) will not
  fit the 100 GB budget: use a community MLX/oQ quant of the same model and
  verify its `base_model` tag, and that its `.py` files hash-match a pack you
  already approved for `trust_remote_code` (qwen4ou was added this way).
- Naming convention: key = short (`qwen4ou`), `MODEL_ORG`/`PACK` = HF org +
  repo, pack dir on host = `~/.mtplx/models/<ORG>--<PACK>`, provider =
  `mtplx-<key>`, model id = lowercase `mtplx-<something>`, display name =
  human name.

## 2. Port

Allocate the next free port above the media services. In use:
8005 video service, 8009 3D service, 8012 qwen4ou8,
8014 qwen48, 8017 glimmer, 8018 glimmerou, 8019 mistral5u, 8100 router, 8199 static site. Ports of removed models (8000-8002, 8004, 8007,
8008 qwen4 and 8011 qwen4ou since 2026-12-14, 8010, 8013; 8003 inkling, 8015 gemma4u and 8016 gemma4
since 2026-12-22) and of the retired image service (8006,
2026-12-19) are not reused, so old logs
(`request-log-<port>.jsonl`) never mix two models. Next free: **8020+**.
(`setup/newhost.py` starter confs also count up from 8013, skipping ports in use.)
Verify on the host: `lsof -iTCP:<port> -sTCP:LISTEN`.

## 3. Download the weights

The host's link to the HF xet CDN can be throttled to ~10 KB/s on the IPs
DNS hands out. Old-style LFS repos are fine with `hf download`. For xet-
stored repos use the CDN-IP probing loop (template: host `~/.mtplx/
q4-curl-fetch.sh` — probes every `us.aws.cdn.hf.co` A record with a 4 MB
range, pins the fastest, resumes with `curl -C -`, verifies every safetensors
header, and writes `.sha256` LAST as the completion marker). Completion
detection MUST be a marker file, not size alone. The script must handle
`Location:` headers that are RELATIVE (`/api/resolve-cache/...`, which HF
returns for small files such as `.gitattributes`/`config.json`): prefix
`https://huggingface.co`, download directly with `-L`, no IP pinning. The
first version looped forever at 0 bytes on the first small file (log shows
`<file>: 0/N` repeated several times per second) and never reached the
weights. Rule of thumb: a log line repeating in under a second is a tight
failure loop, not progress. Each file pins its CDN IP when it starts, so a
slow IP stays slow for that whole file; to re-roll, kill only the `curl`
child (`pkill -f "curl -s -C - -o <pack dir>"`) and the loop re-probes and
resumes (a re-probe takes a few minutes; combined speed is capped, so two
downloads share it). Check progress by summing `*.safetensors` sizes
(`du` lies for in-flight files). After a long download, confirm the script
really reached its end (`...DONE...` marker in its log AND `.sha256`
present): it can exit after the last weight but before the tokenizer
files, which looks like "download finished" yet leaves the model
incomplete. Re-running the script is safe; finished files are skipped. For long downloads also arm
a background watcher that greps the marker or notices the downloader
process gone, and kill any `hf`/curl that stalls (a watchdog that kills the
hf process every 5 stagnant minutes makes the retry loop actually retry).

### oMLX engine: things that went wrong with Qwen4 (all fixed in `mtplx-serve.sh`)

Test an oMLX pack by hand BEFORE trusting the router (`ssh`, then
`curl localhost:<port>/admin/api/models` and
`curl -X POST localhost:<port>/admin/api/models/<id>/load`; the response
body names the exact failure). Order the failures show up in:

1. **"Admin authentication required"** on `/admin/api/models`. The launcher
   needs that API to load the weights and to decide "ready" (`is_up`).
   oMLX reads `skip_api_key_verification` and `allow_unauthenticated_inference`
   from the **`auth` object** of `~/.omlx/settings.json`; the script used to
   write them at the top level, which oMLX ignores. Daemons started before
   the fix keep the old settings; kill them.
2. **"Server exited during startup"** although the daemon is up. The common
   code after the engine `if/elif` does `pid=$!` and watches that pid; the
   omlx branch had started the background load helper last, so `$!` was the
   helper, which exits. The server must be the LAST background job in the
   branch. A symptom of the same bug family: the router then reports
   `Port <p> is busy but ... not ready (still loading?)` on every retry,
   because the earlier attempt left an orphan daemon holding the port.
3. **"contains custom code which must be executed ... `trust_remote_code`"**
   for packs shipping `tokenization_*.py` / `processing_*.py` (`auto_map`
   in `tokenizer_config.json`). It is per model in
   `~/.omlx/model_settings.json`. Set `TRUST_REMOTE_CODE=yes` in the conf
   and the launcher writes it. Running a repo's Python on the host that
   holds users' keys is the owner's decision: read the `.py` files first
   (no network/subprocess/eval/exec/pickle), compare hashes if two packs
   share them, and get explicit approval.
4. **"requires the following packages that were not found: xgrammar"** (the
   Qwen4 tokenizer imports it lazily, but transformers' import check scans
   the whole file). The packages must exist in oMLX's own Python, not the
   system one: `/opt/homebrew/Cellar/omlx/<ver>/libexec/bin/python3.11 -m pip`.
   A `brew upgrade omlx` replaces that environment, so note the install
   here and in the README, and repeat it after upgrades.
5. **"Model 'mtplx-...' not found. Available models: <pack name>"** from
   clients. The router forwards the client's model id (the conf's `MODEL_ID`)
   unchanged, but oMLX only answers to the pack directory name. The launcher
   sets oMLX's per-model `model_alias` = `MODEL_ID` in `model_settings.json`
   (applies at daemon start; `/v1/models` then lists the alias). The admin
   API (`/admin/api/models/<id>/load`) still wants the PACK name, not the
   alias ("Model not found"). Test every new oMLX model through the router
   with its real client id, not only on the engine port.
6. oMLX caches a failed load for the life of the daemon ("unavailable after
   a previous load failure"); restart the daemon (`pkill -f omlx-server`;
   the router re-launches it on the next request) after fixing the cause.

Gotchas specific to oMLX daemons: all of them share `~/.omlx/settings.json`
and `model_settings.json` (each start rewrites port/model_dir/memory guard
from its CLI flags and logs "CLI flag changed a saved setting"; harmless but
do not hand-edit while daemons start); `/health` shows
`engine_pool.loaded_count` (0 until weights are resident) and is the
reliable unauthenticated "loaded" signal; the router's readiness wait is
about 300 s, a 47 GB pack must be read from disk in that time.

## 4. The conf — `mtplx-host/model-config/<key>.conf`

A shell snippet sourced by `mtplx-serve.sh` AND read by the router's
`load_specs()`. Required keys (missing one fails router load loudly):
`NAME PACK PORT MODEL_ID PROVIDER CONTEXT_WINDOW KV_QUANT PARALLEL BASE_GB
KV_KIB MAX_OUTPUT`. Optional: `MODEL_ORG` (HF org, default Youssofal),
`VISION` (no = router refuses image input; also mark the provider in the installers'
`TEXT_ONLY` set), `FAST_LANE` (yes = the always-loaded fast lane, at most one model;
see the router docstring; no model uses it since the 9B was retired on 2026-12-08), `ENGINE` (`mtplx` default |
`omlx`), `CHECK_FILES` (must-exist files, completion marker LAST),
`CHECK_DOWNLOAD`, `NOTE`, `OMLX_MEMORY_GUARD_GB`, `TRUST_REMOTE_CODE`
(`yes` = oMLX may run the pack's own Python; see the oMLX section), `MTP` (oMLX only:
`yes`/`no` = multi-token prediction; oMLX leaves it off unless told, even for "-mtp"
packs. Check the pack really has MTP tensors (`mtp.` keys in
`model.safetensors.index.json`; some conversions drop them but keep the config entry),
and measure memory with it on: on the Qwen4 packs it adds under 1 GB loaded but about 5 GB
at 250k tokens, and makes four simultaneous requests about a quarter slower in total while
one request alone is 13-20% faster on prose. Benchmark both ways with
`bench.py <key> --set MTP=no --tag _mtpoff`), `MTP_DRAFTER` (oMLX only: Gemma 4's separate
"-assistant" MTP head, merged into the pack once), `THINKING` (oMLX only: `yes`/`no` = the
template's `enable_thinking` default; Gemma 4 thinks only when it is on, Qwen4 thinks unless it
is off; a request's own setting still wins), plus launcher-required
`SCHED_MODE PROFILE DEPTH` (mtplx engine). Copy `qwen4ou8.conf` (omlx) as the template; the
last mtplx-engine conf, `inkling.conf`, and the Gemma confs with `MTP_DRAFTER`/`THINKING` are in
git history (deleted 2026-12-22).

Memory numbers: `BASE_GB` = resident under load, `KV_KIB` = KiB per token —
measure with the context ladder (`benchmark/run.sh all`, `fit.py`) and put
the measurement commands in the conf as comments. Provisional numbers are
fine to ship (mark them PROVISIONAL) but revisit with
`benchmark/run.sh media`/`fit` — leases from media jobs require a router
with no traffic; never leave a lease held.

### Benchmark and size the conf (do this before declaring done)

`cd ~/repos/mtplx-host/benchmark && python3 driver.py <key>[,<key2>]` on the
host (it holds a 94 GB router lease, so chat waits; the lease queues FIFO
behind in-flight requests, so quiet clients first). `python3 fit.py` prints
`BASE_GB`, `KV_KIB`, context and the reason it stopped. The default ladder
stops at 250k ("ladder top"); if a model passes it and claims more, run a
second pass: `driver.py <key> --rungs 250000,350000,450000,520000 --max-ctx
540000 --no-concurrency --tag _long` and read `results/<host>/<key>_long.json`
(fit does not read tagged files). A repeated run with identical prompts is served from oMLX's on-disk prompt cache (`~/.omlx/cache`, 100+ GB) and looks ~100x faster with low memory peaks; bench.py now seeds the prompts from the clock, never trust a rerun made with `--seed`. Pick CONTEXT_WINDOW ~10% below the largest
passing rung, set KV_KIB to the raw fitted value, put the measurements in
the conf comment, set `OMLX_MEMORY_GUARD_GB` above the peak at that window
(Qwen4: 520k was killed by the guard), and update the installer `CONTEXT`
map (both scripts) plus the website card window text. `bench.py` addresses
oMLX models by PACK name (the router maps MODEL_ID); if a bench run dies at
once with "port already in use", an orphan daemon from a failed router start
holds the port: `pkill -f omlx-server`. Fix a failing launcher with the
oMLX section above before benchmarking. Also: `set -e` + `pipefail` in
`mtplx-serve.sh` make any background helper exit silently on its first
failed command; give every command that can fail early an `|| ...`.

## 5. Router integration (`mtplx-host/mtplx-router.py`)

- Specs load automatically from `model-config/*.conf` at import →
  **router restart is required** for a new conf.
- Add `PROVIDER` to `DISPLAY_NAMES` (used by `/all_models` and the
  dashboard).
- `generate_dashboard.py` needs nothing: it reads ports and providers from the
  confs, and counts any provider without a conf as "retired".
- Selftest asserts are dynamic (`set(BY_KEY)`-derived) but still run it:
  `./mtplx-router.sh selftest` on the host (runs offline, safe anytime).
- Restart with `./mtplx-router.sh queue-restart` on the host (since 2026-12-13): it goes ahead
  of everything waiting, waits only for the requests being answered (at most 10 min), then
  restarts and follows it until the router is back. Media jobs keep running through it. Don't
  wait for an idle window or use `launchctl kickstart -k` any more. Restarting also stops ready models (they
  reload on next request, ~2 min). After restart: `./mtplx-router.sh check`
  and confirm the new key appears in `/router/status` models.

## 6. Access class

`~/.mtplx/model-classes.json` on the host (NOT in git — edit live, it
hot-reloads, no restart): new model goes in `"testing"` (every default key)
or `"restricted"` (explicitly granted keys only — that's the uncensored
class, see qwen4ou). Default grant for new keys is `unrestricted,testing`.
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
  `status.json`, generated on the host each minute by `update_status.py`):
  Memory needed = the conf's `BASE_GB` (`need_gb`; the router's live figure
  is 0 for unloaded models), Runs at once = `PARALLEL`, Access =
  `model-classes.json` (`access`). So a correct conf and class are all the
  table needs. For a media service, add its fixed numbers to `MEDIA_NEED`
  and `MEDIA_NAMES` in `index.html`. Do NOT hand-edit `status.json`/`stats.json`; they're gitignored and
  regenerated.
- GitHub Pages deploys on push; the host mirror refreshes within the 10-min
  sync.

## 8. Client installers (`mtplx-client/`)

Every touchpoint, in BOTH `mtplx-client-install.sh` and
`mtplx-client-install.ps1`, byte-identical where they overlap:

1. config-strip provider list (`.sh` `for pid in [...]` Python heredoc;
   `.ps1` `foreach ($pid0 in @(...))` — single quotes!)
2. plugin provider set (`mtplxProviderIDs = new Set([...])`)
3. plugin provider list in `server.js` (`const providerIDs = [...]`; the same list
   is passed to `setupResumable` in `resumable.js`, which `.sh` and `.ps1` embed
   byte-identically with `plugins/mtplx-session-headers/resumable.js`)
4. PROVIDERS table (`.sh` is a 4-tuple `(prefix, name, "id", fallback)`,
   `.ps1` a 3-tuple `(prefix, name, fallback)` — keep the shared strings
   identical)
5. CONTEXT map (`"<provider>": <context window>`)
6. `PREFERRED` list (new models go after their siblings)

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

- Do not stop at the router's `models` status: after the first request the
  router status error text can lag. Read `~/.mtplx/logs/launchd-router.log`
  (`starting` → `ready <key>` → `admit`) and the model's own log
  (`~/.mtplx/logs/mtplx-<key>.log`).
- A client "Retry ... attempt N" loop hammering the new model (several
  requests per second from OpenCode) makes the router stop and start other
  models while you debug; do the manual `curl` load test above instead of
  reading the router log through that noise.

- `./mtplx-router.sh check` → `ok` (or BLOCKED while weights download).
- Chat: admin key POST `/mtplx-<key>/v1/chat/completions` with a small
  prompt; if `VISION=yes`, a 1x1-image request; a tool-calls request.
- Website: `https://mtplx-host.taild96075.ts.net/status/status.json`
  includes the model with the right `access`/`need_gb`.
- Memory: router `status` shows the measured `base`; compare with conf and
  fix the conf if the measured value is much higher.

## 12. Retiring a model

Owner's rule (2026-12-08): a retired model is **removed**, not kept around
admin-only. The `deprecated` class is only for the few days before removal.
Check first that nothing depends on it (`git grep` the key, provider and
model id in all three repos; `REVIEW_MODELS` in `mtplx_review.py`). Then:

- `mtplx-host`: delete the conf; add its key and BASE_GB to `RETIRED_BASE_GB` in
  `generate_dashboard.py` (else the Usage tab's memory chart files its past memory as "other");
  drop it from `DISPLAY_NAMES` and
  `setup/model-classes.default.json`; fix any selftest that names it (they
  use the made-up `small-test` model / qwen48 / qwen4ou8); README models table and its
  section. Router restart when idle (specs load at start).
- Installers: drop it from lists 2-6 above, and add its provider to
  `RETIRED_PROVIDERS` in both installers. That list keeps old OpenCode configs
  readable (the base URL and key can still be found in an old provider entry)
  and lets `--update` delete the stale entry. Release a new installer (step 10).
- Website: drop its `cast-i` card, its `usage.js` `MODELS` entry and its
  `app.css` colour (the Usage tab shows it under "Retired" automatically),
  and its `learn.js` simulator entry.
- Host, after the router restart: delete `~/.mtplx/models/<org>--<pack>`
  (and any copy in `~/.cache/huggingface/hub`), its
  `~/.mtplx/omlx-models/<key>` dir, its `~/.omlx/model_settings.json` entry,
  its `~/.mtplx/model-classes.json` entry, its fetch scripts in `~/.mtplx`,
  and any launchd job that only served it. Keep `usage.jsonl` and the
  `request-log-<port>.jsonl` files: they are the usage history.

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
