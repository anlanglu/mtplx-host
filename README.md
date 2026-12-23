# Local AI Shared Models — Installation Guide

## The rename

Until 2026-12-23 the project was called **mtplx**, after the MTPLX engine it began on (retired
2026-12-22). Owner: "now that we have no mlxtp, i dont like the name mtplx is still mentioned
everywhere ... local_ai replaces mtplx". Spelling: `local-ai` in dashed names (scripts,
providers, model ids, launchd labels, headers, plugin folders), `local_ai` in Python modules and
folders, `LOCAL_AI_` for environment variables, "Local AI" in text people read, `LocalAi` in JS
names. The repos are `anlanglu/local-ai-host` and `anlanglu/local-ai-client` (GitHub redirects
the old names), checked out on the host at `~/repos/local-ai-host` and
`~/repos/timeshare-website`. The data folder is `~/.local_ai`; `~/.mtplx` is a link to it, so old
scripts and paths keep working.

Old clients keep working with the host:

- The router answers every old provider and model id (`mtplx-qwen48`,
  `mtplx-qwen4-35b-a3b-8bit`, ...) as its new name (`renamed_to`), and the retired ones as
  before. `/v1/models` lists only the new names.
- Every `x-mtplx-*` request header is read as `x-local-ai-*` unless the new one is there too
  (`old_header_names`), and CORS allows both.
- An old `[mtplx] Queued for` notice is stripped from histories like the new one.
- The Usage tab and `generate_dashboard.py` count old and new names as one model.

Kept on purpose, because changing them breaks something already stored or published:

- Crypto labels: `mtplx-vault-v1` (sealed jobs and results), `mtplx-home:` (home base codes),
  `mtplx-home-seal-v1` / `mtplx-home-dek:` (a shared home base's sealed files), `mtplx-check:`
  (key request check codes).
- The public address `mtplx-host.taild96075.ts.net` (Tailscale machine name), and newhost.py's
  default machine name.
- Wire ids older clients check: the home base's `"app": "mtplx-home"`, and the queue notice's
  chunk id `chatcmpl-mtplx-queued-`.
- The chat page's browser storage names (`mtplx.chat.*`, `mtplx.home.*`, `mtplx-lang`,
  IndexedDB `mtplx-chat`, ...): renaming them would sign everyone out and lose saved chats.
- Mentions of the MTPLX engine and app, a third-party product.
- Old release assets keep their names (`mtplx-client-install.sh` in tags before 2026-12-23).

The client side moves itself: the client and home base installers move `~/.mtplx` to
`~/.local_ai` (leaving a link), replace the old plugin folders, providers and launchd / systemd /
Task Scheduler jobs, and stop with nothing changed if the host still uses the old names.

## Overview

Five local models run on a 128 GB MacBook via a FIFO RAM queue/router
(port 8100), exposed over Tailscale. Each remote user runs their own OpenCode
so only prompts and token streams cross the wire (~1.2 MB/s upload).

### Models

| Provider ID | Model | Session Bank |
|---|---|---|
| `local-ai-qwen48` | Qwen4 35B-A3B 8-bit *(unrestricted: every key; the default)* | 6 GB |
| `local-ai-qwen4ou8` | Qwen4 35B-A3B OpenUncensored 8-bit *(restricted)* | 6 GB |
| `local-ai-glimmer` | Muse Glimmer 1.5 30B, dense, bf16 *(unrestricted)* | none |
| `local-ai-glimmerou` | Muse Glimmer 1.5 30B OpenUncensored, dense, bf16 *(restricted)* | none |
| `local-ai-mistral5u` | Mistral 5 Nano 95B-A7B OpenUncensored, MoE, native MXFP4 experts *(restricted)* | none |

**The 6-bit Qwen4 packs were retired 2026-12-14** (owner: "retire both of the 6 bit models
... make qwen48 default. keep the 6 bit model files on the host though. we can come back to
delete them in a few days"): `qwen4` (port 8008) and `qwen4ou` (8011) have no conf any more, so
the router no longer serves them. **Their files were deleted 2026-12-18** (owner: "fully retire
those two models, deleting the files"): both packs (~90 GB), the Hugging Face cache stub, their
`~/.local_ai/omlx-models/` dirs, their `~/.omlx/model_settings.json` and `model-classes.json`
entries (backups `*.bak-20261218-*-retire6bit`), fetch scripts and daemon/fetch logs. The usage
history (`usage.jsonl`, `request-log-8008/8011.jsonl`) is kept. A request that still names one (an OpenCode config from before the
installer that removed them) is answered by its 8-bit successor, same base model and class:
`local-ai-qwen4` -> qwen48, `local-ai-qwen4ou` -> qwen4ou8 (`RETIRED_TO` in `local-ai-router.py`; the
router rewrites the model id, logs the first use of each, and never lists them).

**Inkling 2 Mini and both Gemma 4 models were retired 2026-12-22** (owner: "Let's retire inkling
and the Gemma models"): `inkling` (port 8003), `gemma4u` (8015) and `gemma4` (8016) have no conf
any more. In the week before, Gemma 4 26B Uncensored had ~36 requests from people, Gemma 4 31B 6
and Inkling 2. Old OpenCode configs reach the default model of the same class: `local-ai-inkling`
and `local-ai-gemma4` -> qwen48, `local-ai-gemma4u` -> qwen4ou8 (`RETIRED_TO`). Inkling was the last
model on the MTPLX engine (the MTPLX app's runtime). That engine's code left the launcher,
router and setup script the same day, the app and its runtime were deleted from the host, and the
project's own names went from mtplx to local-ai (see "The rename"). Nothing writes the MTPLX
session bank or reply debug files any more, and `mtplx-tps.sh` (live tokens/sec of MTPLX engine
models) was removed. Their benchmark results and the sections below
stay as the record.

**Retired models are removed (2026-12-08, owner's rule).** The 9B, 27B, 35B,
Flash-Next, Flash-Next Uncensored (Sushi), Qwen4 Uncensored and the 9B
Uncensored fast lane are gone: confs, weights, the Sushi engine branch and their
launchd jobs. Their usage history stays in the logs; the website showed it as
one "Retired" entry until 2026-12-22 and leaves it out since. Their ports (8000-8002, 8004, 8007, 8010, 8013) are not
reused. Their benchmark results stay in `benchmark/results/` for reference.
How to remove a model: `skills/adding-a-model/SKILL.md`, "Retiring a model".

**Fast lane (none since 2026-12-08).** The 9B Uncensored (`qwen35u`) was the
fast lane for a day; the owner found it no faster in use than qwen4ou and much
weaker (qwen4ou decodes ~202 tok/s to its ~101; its only edge was never needing
a load), and it was removed. The mechanism stays in the router for a future
model, and `_fast_lane_selftest` tests it on a made-up 9 GB stand-in. A conf
with `FAST_LANE=yes` changes how the router treats that model:
- It is loaded whenever nothing big is waiting and it fits with 8 GB to spare,
  and it is never stopped for being idle.
- Its requests may go ahead of the FIFO queue, but only into memory that the
  head of the queue (a chat request or a media lease) does not need.
- When the head is short of memory, the fast model takes no new requests and
  is unloaded first, if that alone makes room. If it is busy, the router waits
  for it rather than unloading a bigger model. If unloading it would not be
  enough, it stays loaded and the others go first.
- Model loads and unloads run on a worker thread, one at a time, so requests
  to a loaded model keep being admitted while another model loads.
The rules are in the router's docstring and `_victim`/`_fast_jump`/
`_fast_reload_ok`, with tests in `_fast_lane_selftest`.

**Media is background work (2026-12-10):** image, video, 3D and ComfyUI jobs
wait while chats are going, like background chat jobs. On 2026-12-10 an image
batch ran all day (3,903 jobs of ~16 s, 52 GB each, so each one unloaded the
chat model): the chats that overlapped an image job waited a median 27 s and
83 of 92 had to reload their model, while the rest waited 0 s. The first
version (chat first, 2026-12-08) held a lease back for only 3 min and kept a
chat model loaded for only 30 s after it answered.
- A queued lease waits while a chat is going: a chat request is queued or
  running, or one finished in the last 2 min (`CHAT_GRACE_S`; 95% of the pauses
  between turns were shorter, 91% under 30 s). This holds even when the job
  would fit beside the chat, since the two would share the GPU. A background
  chat job (nobody watching, not promoted) is not a chat here. Background chat
  jobs and leases go in arrival order among themselves.
- Once a lease has waited 15 min (`lease_promote_s`, the same setting as
  `--chat-job-promote`) it joins the queue in arrival order, so it always runs.
  With chats going all day, a batch gets one job through every 15 min or so.
- An idle lease (ComfyUI keeps its lease for 10 min between jobs) is asked to
  hand its memory back while a chat is going, so its next job queues and waits
  like any other.
- A media job that is already running is not stopped, except a video (next
  section): a chat that arrives during an image waits for it (~16 s). A ComfyUI
  batch already running keeps its lease until its queue is empty.
- `/router/status` shows `media_waits_for` (why a lease is held back, "" when
  it is not) and `lease_promote_s`. The router log says `lease … waits in the
  background: …` once per lease, and `lease … granted after N s`. Tests 3 and
  9–15 in `_fast_lane_selftest`; `benchmark/comfy/lease_e2e.py` for ComfyUI.

**Videos pause for chat (2026-12-15).** That day one key ran 11 videos back to
back from 11:10, two at a time, ~18 min each, at 92 of the 100 GB. Any chat that
arrived during one waited for it to end (an Everything request waited 15 min at
14:51). Now a running video steps aside:
- The engine saves its progress after every step
  (`patches/minimax-h3-mlx-pause.patch`, `generate.py --state <job>/resume`): the
  rows after the step, the prompt embeddings and the text tags, by atomic
  renames. The same command carries on from the last saved step without loading
  the text encoder or encoding the keyframes again, and computes exactly what an
  uninterrupted run would (checked bit for bit on the host). SIGUSR1 stops it
  after the step in flight (exit 75).
- The video service's lease is *pausable*. While the engine runs, the service
  tells the router whether a pause is acceptable now
  (`POST /router/lease/<id>/pausable`): never while it decodes (its last
  minutes), and after a grant over a chat (it had waited `lease_promote_s`; the
  poll answer says `forced`) only once it has finished a step, so a video always
  gets done.
- When a chat (not a background chat job) is queued, cannot fit and no model
  can be stopped for it, the router asks pausable leases to step aside
  (`_request_pause`). The holder's heartbeat long-polls
  (`GET /router/lease/<id>?wait=25&reclaim=1`), so it hears at once. The
  service lets the step in flight finish if it should end within 20 s
  (`PAUSE_FINISH_STEP_S`, SIGUSR1), else stops the engine now (SIGTERM; that
  step is redone). It releases the lease and queues a new one, which waits while
  chat is going like any media lease and joins the queue after 15 min. It keeps
  the MLX lock, so no other media job runs in between.
- Job status adds `progress {done, total}`, `pauses` and `paused` (waiting for
  memory again). Video log: `job … a chat needs the memory; pausing at step
  k/N`, `paused with k/N steps saved`, `memory is back after pause N; carrying
  on`; router: `asking lease … to pause`. The usage stats leave the pauses out
  of a video's time. The status page shows a paused video as waiting for memory.
- The saved state is in the job folder only while the job runs: deleted when it
  ends (SECURITY.md). A service restart keeps it, so the re-queued job carries
  on instead of starting over.
- An engine without the patch (no `minimax_h3_mlx/resume.py`) runs as before:
  no `--state`, and the lease never says it may pause.
- Images, 3D, ComfyUI and Studio jobs are not paused.
- Tests: `_fast_lane_selftest` 16–18 (each fails when its rule is removed);
  `benchmark/video_pause_e2e.py`, 39 checks (real router, lease client and job
  runner, a stand-in engine; `HOME=$(mktemp -d) /usr/bin/python3
  benchmark/video_pause_e2e.py .`). The real engine, on the host from a patched
  copy (448x256, 3 steps, a keyframe): a run stopped by SIGUSR1 (it finished the
  step in flight, step 2) and one killed 2.8 s into step 2 both ended with rows
  identical bit for bit to an uninterrupted run's, and the decoded frames and
  audio byte-identical. A killed engine exits within a second. A fresh start is
  ready to step after ~19 s (text encoder 5.6 s, transformer 3.8 s, AdaLN cache
  2-3 s); a resume skips the text encoder and is ready in ~3 s.

**Voice steps are part of a chat (2026-12-18).** The chat page's microphone and Read Aloud
(Studio's `/v1/voice/*`, see `STUDIO.md`) take a lease too, but someone is waiting for the answer
in the middle of a chat, so the lease is *interactive* (`MemoryLease(..., interactive=True)`, the
`interactive` field of `POST /router/lease`; only up to `INTERACTIVE_MAX_GB` 16, and only the
admin key may take leases at all):
- It is not held back while a chat is going (`_chat_going`), and it may go ahead of a media lease
  waiting at the head of the lease queue. It is never `forced`.
- If it cannot fit and nothing can be unloaded, it asks a pausable lease (a video, a ComfyUI batch)
  to step aside, as a waiting chat does (`_request_pause(..., for_chat_lease=True)`).
- Requests still go in arrival order against it: a chat that arrived first is admitted first.
- Tests: `_fast_lane_selftest` 19-20 (granted beside a running chat while an image lease waits; a
  17 GB request is not interactive; a held video is asked to pause for it).

**Idle timeout:** an idle chat model (other than a fast-lane model, when there
is one, which is never stopped for idling) is stopped after 2 hours (`--idle-timeout`,
`LOCAL_AI_ROUTER_IDLE_S`; 15 min until 2026-12-08). Memory is reclaimed on demand
anyway: stopping an idle model when another needs the memory takes ~2 s, while
reloading one takes ~11 s.

**oMLX prompt cache on disk:** every oMLX model shares `~/.omlx/cache`, and
oMLX scans all of it at each load. Under oMLX's "auto" size it reached 1.38 TB
by 2026-12-08, and the scan took 2.1 s of an ~11 s load (0.18 s at 342 GB on
12-05). The launcher now caps it at 1 TB for every model
(`OMLX_SSD_CACHE_MAX_SIZE` in `local-ai-serve.sh`, not a conf key: one shared
budget), about 3 days of conversations. oMLX trims the least recently used
blocks as it saves new ones; it was down to 1 TB within an hour, and the scan
now takes 1.65 s. It does not save the read time of KV blocks to disk, so after
a restart a conversation started more than ~3 days ago can miss once and
re-read its prompt in full. Since 2026-12-09 `local-ai-bank-prune.py` (hourly) also deletes every file in
`~/.omlx/cache` saved more than 48 hours ago, the limit the Privacy page and
`SECURITY.md` promise; the first run removed 425 GB, leaving 632 GB. A deleted
file is a cache miss to oMLX, so a conversation older than 48 hours re-reads
its start once.

**Launcher waits (2026-12-08):** `local-ai-serve.sh` waits for events instead of
re-checking on a timer wherever there is an event to wait for:
- oMLX start: the admin load call returns when the weights are resident, so the
  launcher waits for its answer instead of checking the model state every 2 s.
  A refused load (404, 500, or 507 "does not fit") fails at once with oMLX's
  reason. The launcher used to wait out its 270 s timeout on those. A crashed
  daemon also fails at once. Only "is it listening yet" is still checked, every
  0.1 s, because oMLX has no ready signal.
- Stop: macOS's kqueue reports the daemon's exit as it happens, instead of a
  check once a second (`wait_exit`; it falls back to that check if python3
  fails).
- A start that fails or times out now stops the daemon it started. The router
  counts a failed start as stopped and frees its memory, so a leftover daemon
  held memory nobody accounted for. It also kept the port busy, so every later
  start failed with "Port … is busy" (2026-12-04).

The old timers cost ~0.5 s per oMLX load and ~0.5 s per stop (router and model
logs, 12-05..08: 1,068 loads; the daemon takes ~1.5 s to shut down).

**Qwen4:** Qwen's first open Qwen4 checkpoint (35B MoE, 3B active, 20B n-gram
PLE, MTP, vision) is architecture `qwen4_moe`, which mtplx 2.13.3 cannot
load; oMLX (`jundot/omlx`) added it day-one, so
`qwen4.conf` sets `ENGINE=omlx` (the Qwen4 packs ship their own tokenizer code, so the confs set `TRUST_REMOTE_CODE=yes`, and oMLX's Python needs `pip install xgrammar` via `/opt/homebrew/Cellar/omlx/<ver>/libexec/bin/python3.11 -m pip`; repeat after `brew upgrade omlx`) and the launcher learned an omlx branch: one
oMLX daemon per model via a private scan dir under
`~/.local_ai/omlx-models/<model>/`, loopback bind, and readiness = the admin
API reporting the pack loaded (oMLX lazy-loads and evicts under memory
pressure). Pack: `mlx-community/Qwen4-35B-A3B-oQ6e-mtp` (48.7 GB, port 8008,
class `testing`). Install: `brew tap jundot/omlx https://github.com/jundot/omlx
&& brew install jundot/omlx/omlx --with-custom-kernel` (custom kernels are
required for Qwen4's fast paths). Memory numbers in the confs are measured
(`benchmark/run.sh`). A second pack, `vanch007/Qwen4-35B-A3B-Uncensored-oQ6e-mtp` (48.7 GB, port 8011, conf
`qwen4ou.conf`, class `restricted`), is the oQ6e MLX port of the
OpenUncensored team's ablation (their own repo is 113.6 GB BF16, over the router
budget). It needs the same engine setup, including `TRUST_REMOTE_CODE=yes` and
xgrammar in oMLX's Python; its Python files are byte-identical to the
mlx-community qwen4 pack. A third, `zviratko/Qwen4-35B-A3B-Uncensored-oQ8e-mtp`
(62.05 GB, port 8012, conf `qwen4ou8.conf`, class `restricted`), is zviratko's
oQ8e mixed-precision rebuild of the same OpenUncensored checkpoint — ~13 GB
larger than the oQ6e packs, sized from the 2026-12-05 benchmark (BASE 68 / KV
48 / window 458752 / guard 92; needles verified to 520k, cold prefill 230 s at
520k, inside the router's 300 s limit). Decode ~97 tok/s, roughly half the
oQ6e siblings' — the bandwidth cost of 8-bit weights. The vision tower is
retained at BF16; an image request was verified through the router on
2026-12-05. A fourth, `mlx-community/Qwen4-35B-A3B-oQ8e-mtp` (62.06 GB, port 8014,
conf `qwen48.conf`, class `unrestricted`), is mlx-community's oQ8e build of the
plain Qwen4 checkpoint, the 8-bit counterpart of `qwen4` (added 2026-12-13; the
owner means to retire both oQ6e packs once the 8-bit ones prove themselves). Its
Python files are byte-identical to the other three packs'. Benchmarked 2026-12-14
(`results/M5Max-128GB/qwen48{,_long}.json`): within 1 GB of qwen4ou8 at every size,
every needle found to 520k, 138 tok/s on prose with MTP; window 458752, BASE 69, KV 48.
**Since 2026-12-14 the two oQ6e packs (the first two above) are retired** (see the Models
table): qwen48 is the default model and qwen4ou8 the OpenUncensored one.

**Gemma 4 26B-A4B Uncensored** (`gemma4u`, added 2026-12-16, **retired 2026-12-22**; owner: an uncensored Gemma 4, "is
there any chance of running full 16B instead of the quantized model?", then this repo) is
`llmfan46/gemma-4-26B-A4B-it-ultra-uncensored-heretic`: Google's Gemma 4 26B-A4B with refusals
ablated by Heretic (only `attn.o_proj` in layers 11-22), at **full bf16 precision, not quantized**
(51.6 GB, two shards, Hugging Face layout; oMLX's mlx-vlm sanitizes the names at load). Port 8015,
conf `gemma4u.conf`, class `restricted`, oMLX engine, no Python in the repo (no
`trust_remote_code`). A MoE with 3.8B of 25.2B parameters active per word; 5 of its 30 layers are
full attention, the rest a 1024-token sliding window. Text and images in, tool calls. **Thinking:** Gemma 4's
template thinks only when a request sets `enable_thinking`, which no client sends, so it never
thought until 2026-12-17 (owner: "turn on thinking"): conf `THINKING=yes` makes the launcher write
`enable_thinking: true` into oMLX's model settings at each start, and a request can still turn it
off (`reasoning_effort: "none"` or `chat_template_kwargs`). Downloaded by `~/.local_ai/g4u-fetch.sh` (every LFS file checked against Hugging Face's
sha256). **MTP:** Gemma 4 ships its multi-token-prediction head separately
(`google/gemma-4-26B-A4B-it-assistant`, 0.84 GB); conf key `MTP_DRAFTER` makes the launcher merge
it into the pack once with oMLX's own `omlx.oq.combine_gemma4_assistant_mtp` (writes
`model-mtp.safetensors` and `text_config.mtp_assistant_config`), so `MTP=yes` runs it through
oMLX's batched MTP path with the prompt caches intact; without the drafter or oMLX's Python it
starts without MTP. Benchmarked 2026-12-16 (`results/M5Max-128GB/gemma4u{,_mtpoff}.json`): 53.7 GB
loaded, every planted code found to 250k, peak 73.6 GB at 250k, cold prefill 248 s at 250k; conf
window 262144 (the model's own), BASE 58.5, KV 64, guard 80. MTP on vs off: prose 64 vs 55 tok/s,
predictable text 137 vs 57, after a 30k prompt 69 vs 26, four short requests 38 vs 30 tok/s in
total (unlike the Qwen4 packs, MTP wins under concurrency too); 62-68% of drafts accepted on
prose. It writes prose at about half qwen48's speed (bf16 weights: twice the bytes per word).
Through the router: the vision test, a tool call and its result turn passed. MTP draft depth
(2026-12-18, `gemma4u_depth{2,4,def}.json`, one prose and one predictable run each): capping oMLX's
adaptive depth (`mtp_adaptive_max_depth` in `~/.omlx/model_settings.json`; the default goes up to
8) at 2 or 4 gave prose 73 vs 68 tok/s, inside the runs' own spread (64-88), and slowed predictable
text (94 and 107 vs 139), so the default stays. On a MoE each drafted word wakes other experts, so
a verify step costs several plain ones: that is why MTP gains little on its prose.

**Gemma 4 31B** (`gemma4`, added 2026-12-18, **retired 2026-12-22**; owner: "a regular dense gemma4 model going. i want
full 16 bit, and it doesnt have to be uncensored", then "it doesnt need to be restricted") is
Google's own `google/gemma-4-31B-it` at bf16 (62.6 GB, two shards). Port 8016, conf
`gemma4.conf`, class `unrestricted`, oMLX engine, MTP through the merged
`google/gemma-4-31B-it-assistant` head (as gemma4u), `THINKING=yes`. Dense: every one of its ~31B
parameters is read for each word, so it is the slowest model here (about 9 tok/s is the bandwidth
limit at bf16 without MTP). 60 layers, 10 full attention, the rest a 1024-token sliding window;
text and images in, tool calls. Benchmarked 2026-12-18 (`results/M5Max-128GB/gemma4{,_mtpoff}.json`):
64.8 GB loaded, every planted code found to 128k, peak 78.1 GB at 1k with MTP (66.8 without) and
88.8 GB at 128k, cold prefill 325-700 tok/s (274 s at 100k, 394 s at 128k); 160k was refused by
oMLX's prefill guard. Conf window 98304 (the 100 GB budget: 131072 would reserve 103.4 GB), BASE
79.5, KV 160, guard 95, so it runs alone. MTP pays off on a dense model: prose 23 vs 7.1 tok/s,
predictable text 48 vs 7.2, after a 30k prompt 22 vs 4.4. By hand (2026-12-18, port 8016 behind a
lease): pong, arithmetic with thinking on and off, the vision test, a tool call and its result
turn, Chinese.

**Muse Glimmer 1.5 30B** (`glimmer`, and its uncensored twin `glimmerou`, added 2026-12-22; owner,
2026-12-21: "There is a new muse glimmer, can we support that? I want full 16 bit, normal and
uncensored") is Meta's `meta-models/Muse-Glimmer-1.5-30B` (2026-12-18) at bf16 (59.6 GB, 12 shards,
commit 4bc2b405), and `OpenUncensored/Muse-Glimmer-1.5-30B-Uncensored` (commit c3dfca9f: 104 o_proj /
down_proj tensors edited by directional ablation, everything else byte-identical to Meta's; card:
refusals 5/100, MMLU unchanged, KL 0.017). Ports 8017 / 8018, confs `glimmer.conf` / `glimmerou.conf`,
classes `unrestricted` / `restricted`, oMLX engine (needs **0.8.8+**: DFlash for Glimmer and right
positions for non-square images; the host went 0.8.5 -> 0.8.8 on 2026-12-21, rollback kit in
`~/.local_ai/omlx-upgrade-20261221/`). Dense: 52 layers (13 global + 39 sliding-2048, 2 KV heads), so
about 10 tok/s at bf16 is the bandwidth limit; Meta's DFlash-2 drafter
`meta-models/Muse-Glimmer-1.5-30B-assistant` (commit f8417c12, 5.5 GB bf16, shared by both; conf
`DFLASH`/`DFLASH_DRAFTER`, the launcher writes `dflash_enabled`/`dflash_draft_model` into
`~/.omlx/model_settings.json` at each start) lifts that for one request at a time. Reasoning is
`reasoning_effort` low/medium/high/xhigh (the template always reasons); conf `REASONING_EFFORTS` makes
the router map anything else ("none"/"minimal" -> low, "max" -> xhigh). The OpenUncensored repo also
holds `abliteration_edit.safetensors` (the 7 MB edit itself): it lives in
`~/.local_ai/models/OpenUncensored--Muse-Glimmer-1.5-30B-Uncensored-extra/`, never in the pack folder
(oMLX loads every `*.safetensors` there; `newhost.py` skips it via conf `PACK_EXCLUDE`).
Benchmarked 2026-12-22 (`results/M5Max-128GB/glimmer{,_dfoff}.json`, efforts at low): 62.4 GB
loaded, peak 67.7 GB already at 1k with DFlash (62.1 without) and 67.8 GB at 228k, every planted code
found to 228k, cold prefill 500-770 tok/s (145 s at 91k, 193 s at 117k, 338 s at 182k). DFlash vs
off: prose 26 vs 9.9 tok/s (runs 18-34), predictable text 104 vs 10, after a 30k prompt 55 vs 9.8;
four at once 9-10 tok/s each. Conf window 131072 (163840 would take ~303 s cold, over fit.py's 300 s),
BASE 67.5, KV 9, guard 95: it runs beside small leases only. By hand on the same run (port 8017):
37x43 at every effort, a tool call and its result turn, the vision test on square, wide and tall
pictures, Chinese, streaming (reasoning first).
The uncensored pack measured the same (`glimmerou.json`, 1k/32k/128k: 62.4 GB loaded, peak 67.7 GB,
prefill 486-746 tok/s, DFlash prose 16-33 tok/s, code ~78) and passed the same checks by hand on 8018;
its conf takes glimmer's BASE/KV/window.

### Mistral 5 Nano 95B-A7B OpenUncensored (2026-12-22)

Owner, 2026-12-21: "let me get a version of mistral 5 uncensored that would fit". Mistral 5 Nano
Preview (`mistralai/NemoChonk-Nano-95B-A7B-Preview`, 2026-12-17) is a MoE with 95.2B parameters and
6.7B active per token: 512 routed experts (top 10) in a 768-wide latent plus a shared expert, 32
linear-attention (GDP) and 8 sparse-attention (DSA, one KV head) blocks, Pixtral vision, a depth-3 MTP
head and a 1M context. Mistral ships the experts in MXFP4 (trained that way) and the trunk in FP8;
no 16-bit release exists, and the bigger Flash (422B-A24B) does not fit. The pack
(`mistral5u`, port 8019, restricted) is `dsif2012/NemoChonk-Nano-95B-A7B-Uncensored-oQ4e-mtp` @3c5ad4ce,
oMLX's own oQ4e of `OpenUncensored/NemoChonk-Nano-95B-A7B-Uncensored` (the team behind glimmerou):
experts bit-exact MXFP4, 217 trunk tensors 8-bit, vision and MTP kept, 58.5 GB, no Python. Its card:
refusals 3/100 at low effort, 2/100 at high (Mistral's own 98-99), MMLU 86.7 vs 88.3 (n.s.), KL 0.031.
Licence: Mistral 5 Ecosystem Open-Weight (MIT-style; >$1B revenue or model-as-a-service needs an
agreement). Needs oMLX 0.8.7+ (`mistral_large5`); efforts low/high/max (oMLX maps the other names
itself, so the conf has no `REASONING_EFFORTS`); the conf writes `REASONING_EFFORT=high` (the template's
default) at every start, since the bench leaves `low` in `~/.omlx/model_settings.json`.

Benchmarked 2026-12-22 05:11-05:53 in four phases, each its own 94 GB lease so chats got in between
(`mistral5u{,_mtpoff,_long}.json`): by hand (`m5test.py`) 37x43 at every effort, a tool call and its
result turn, the vision test on square, wide and tall pictures, Chinese, streaming; 57.7-59.5 GB
loaded, peak 60.4 GB at 1k, 69.0 at 250k, 71.4 at 500k, 78.5 at 1M; the needle found at every length
to 1M. Cold prefill 2,000-3,100 tok/s: 67 s at 128k, 110 s at 250k, 240 s at 500k, 658 s at 1M. MTP
on vs off: prose ~98-108 vs 72 tok/s, short 156 vs 73, after 30k 126 vs 68; four short requests 88
tok/s in total. Conf: BASE 66.5, KV 12 (fit.py), window 458752 (set by prefill time: ~215 s cold,
inside the router's 300 s), guard 95, MTP on. It runs beside small leases only (66.5 + 32 > 94).

### Image generation (retired 2026-12-19)

The host's own image service (`local-ai-image-service.py` on 8006, Funnel `/image`, launchd
`com.anlanglu.local-ai-image`: MiniMax H3-Image and Qwen Image 2.1 turbo, the Real-ESRGAN
upscaler, curated Qwen LoRA styles, an opt-in prompt enhancer and `POST /v1/review`) was
retired on 2026-12-19 at the owner's call ("since comfyui already have the image review
workflow I'm ok with retiring that too"). Pictures, edits, masks, upscaling and reviews come
from the ComfyUI kit (see "ComfyUI kit" below and `SECURITY.md`); its `review_image` runs the
same review code (`local_ai_review.py`).

Why: by 12-18 its only picture traffic was one person's script, which had moved to ComfyUI
(230 ComfyUI jobs that day, none on the image service after 10:29); upscaling had no use in
December; reviews were the one thing left, and ComfyUI has had `review_image` since 12-18.
ComfyUI keeps a model loaded between jobs (H3 ~9 s a picture against ~15-16 s here, which
reloaded per job), reserves each workflow's real size and steps aside for chat between jobs.

What happens to old callers: the Funnel path is gone, so `/image/...` reaches the router, which
answers **410 `service_retired`** with a pointer to ComfyUI and `--update`
(`RETIRED_PATHS` in `local-ai-router.py`). Client installers from 2026-12-19 drop the plugin's
`generate_image`, `cancel_image`, `upscale_image` and `review_image`. The `image` capability
class stays in `model-classes.json` but gates nothing. Usage history (`launchd-image.log`)
is kept; the Usage tab counted it until 2026-12-22 and leaves it out since. Port 8006 is not reused. The code, the LoRA table and the
upscaler setup are in git history: `git show bff2ef8:local-ai-image-service.py`,
`git show bff2ef8:README.md`.

### Video generation (host-side job service)

`local-ai-video-service.py` runs MiniMax H3-Video via
MLX (`minimax-h3-mlx` port under `~/.local_ai/h3-video-mlx`) and serves the
same JSON job API from `127.0.0.1:8005` (`GET /v1/jobs/<id>/video` returns
the finished MP4; `GET /v1/jobs/<id>/frame` returns a first-frame PNG the
worker extracts with ffmpeg so a vision chat model can check a clip cheaply
— best-effort, jobs never fail over it; health reports `ready: false` until
the ~115 GB weights are downloaded). Jobs still run **serially** — behind one
host-wide MLX lock (`~/.local_ai/mlx-generation.lock`; the image service shared it until
2026-12-19) so generation never competes with itself. H3-Video is *slow*: a 5 s clip takes
roughly 9 min per sampling step and a 15 s clip about 1 h per step, so jobs
need hours, and the service enforces a 6 h timeout per job. Wall-clock is
heavily load-dependent, though: the per-step numbers above are a benchmark
pass, while the 2026-12-05 end-to-end test (keyframed 5 s 16×9 clip, idle
host, empty queue) finished the draft preview in ~5 min and the **full
render in ~15 min**. Treat "hours" as the busy-host bound, not the typical
case. Canvas options
are limited to `16x9 / 9x16 / 1x1 / 4x3 / 3x4` (H3 is trained for a 768-px
short edge). Exposed with `tailscale funnel --bg --set-path /video
http://127.0.0.1:8005`, managed by launchd agent `com.anlanglu.local-ai-video`,
and covered by the MiniMax Community License (not usable in US/EU/UK/South Korea).
Remote users install nothing extra — the `local-ai-image-generation` plugin (the name is
historical) ships a `generate_video` tool that polls this service (multi-hour timeout).

One-time install on the host (~115 GB of weights, nothing committed):

```bash
git clone https://github.com/PipeNetwork/minimax-h3-mlx.git ~/.local_ai/h3-video-mlx
cd ~/.local_ai/h3-video-mlx
python3.12 -m venv .venv
.venv/bin/pip install mlx numpy safetensors huggingface_hub mlx-vlm transformers
# keyframe (fl2va) encoding needs torch, even though generation stays on MLX
# (transformers loads the Qwen3-VL processor's video subcomponent through it):
.venv/bin/pip install torch torchvision
# weights: the 8-bit transformer pack + the FL2VA parts from the gated
# upstream release (accept the MiniMax license with the host's HF account):
hf download pipenetwork/MiniMax-H3-MLX-8bit --local-dir checkpoints/dit-8bit
hf download MiniMaxAI/MiniMax-H3 --include 'FL2VA/*' --local-dir checkpoints
# small config/tokenizer files that keyframed jobs die without at prompt
# encoding — older fetches of the FL2VA parts predate them, so run this too:
hf download MiniMaxAI/MiniMax-H3 --include 'FL2VA/processor/*' --local-dir checkpoints
# keyframe fixes (not yet fixed upstream; a `git pull` may need them
# re-applied), run inside ~/.local_ai/h3-video-mlx:
git apply ~/repos/local-ai-host/patches/minimax-h3-mlx-keyframe-fixes.patch
```

Without any of the last three steps a *text-to-video* job still renders —
the gaps only bite keyframed jobs, and then minutes deep into an hours-long
run, which is why the service preflights them at submit time and `/health`
reports `keyframe_ready`. The two bugs those patches fix (channels-first
vision conv weights; a vision/text merge that cannot broadcast) are detailed
in the patch header.

**Stepped video workflow — approve cheap, render expensive.** The intended
flow puts a gate between every expensive step: (1) make keyframes with the
ComfyUI kit (the image service until 2026-12-19); (2) review them with the kit's
`review_image` on the result's handle (a host vision model checks artifacts and, given a
`reference`, likeness 0–10 — seconds to minutes, no lease); (3) get the user's OK on the still
keyframe; (4) submit a job with `"preview": true` — a draft canvas render
(`DRAFT_SIZES` in the service, ≈⅓ the tokens per step) that lands in minutes
(the older ~15–30 min estimate was for a loaded host; ~5 min observed idle,
2026-12-05) and shows motion, gait, composition and identity-in-motion at
draft-grade sharpness (H3 is trained for a 768-px short edge — a preview
is for approving the *clip*, not judging final quality); (5) only after
that, the full render, same keyframe and prompt. Preview jobs queue like
any job (a draft holds the queue slot for its length) and their status
carries `"preview": true`; the client plugin surfaces it as
`generate_video(preview: true)`.

The gates run **hands-free** — no waiting at each gate for a pre-approving
user. A chat model cannot watch the MP4 itself, so approve the draft by
extracting frames (`ffmpeg -ss <t> -i <preview>.mp4 -frames:v 1 -q:v 2
f.jpg`), sending them with `comfy_upload` and `review_image`-ing them against the keyframe as `reference`
(likeness + artifacts); then render the full clip with the **preview's
seed** so the approved motion carries over. Verified end-to-end
2026-12-05 (beach-run clip: keyframe review 8/10 → draft frames consistent
→ full render in ~15 min on an idle host).

### Image-to-3D generation (host-side job service)

`local-ai-3d-service.py` serves **Microsoft TRELLIS.2-4B** (Apple Silicon port
[`sanchez-kim/trellis-silicon`](https://github.com/sanchez-kim/trellis-silicon))
with the same job API as image/video on `127.0.0.1:8009`
(`GET /v1/jobs/<id>/model` returns the GLB; `/health` reports `ready: false`
plus the reason until the CLI exists). Launchd agent
`com.anlanglu.local-ai-3d`; route `tailscale funnel --bg --set-path /3d
http://127.0.0.1:8009`. Pipelines `512` / `1024` / `1024_cascade` lease
24 / 27 / 30 GB. Original Microsoft TRELLIS (v1) is CUDA-only and is not
served.

One-time install on the host (needs Python 3.11+, Xcode Metal toolchain:
`xcodebuild -downloadComponent MetalToolchain`):

```bash
git clone https://github.com/sanchez-kim/trellis-silicon.git ~/.local_ai/trellis-silicon
cd ~/.local_ai/trellis-silicon && bash setup.sh
source .venv/bin/activate && hf auth login
```

Accept the gated licenses on Hugging Face first, with the account whose token
is on the host:
[`facebook/dinov3-vitl16-pretrain-lvd1689m`](https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m),
[`microsoft/TRELLIS.2-4B`](https://huggingface.co/microsoft/TRELLIS.2-4B)
(and [`briaai/RMBG-2.0`](https://huggingface.co/briaai/RMBG-2.0) only if you set
`REMBG_MODEL=briaai/RMBG-2.0`; the default remover is the ungated BiRefNet).
The first run downloads ~15 GB of weights.

### Background chat jobs (replies that survive a disconnect)

A normal chat is a streaming request, so if the client goes away (a phone app
sent to the background, a closed laptop) the reply is lost. A chat job is the
same request submitted once and finished by the host. Authenticate with a
router key, exactly as for chat. Code: `local_ai_chatjobs.py` (security model in
`SECURITY.md`, "Background chat jobs").

| Call | What it does |
|---|---|
| `POST /v1/chat/jobs` | body = a chat-completions request (`model`, `messages`, tools, images as usual); `stream` is ignored. 202 + `{"id": "chatjob_...", "status": "queued"}` |
| `GET /v1/chat/jobs/<id>` | `status` (`queued` / `running` / `done` / `failed` / `cancelled`), `phase` (`waiting` for the main queue to clear, `queued`, `running`), `output_chars`, `preempted`, `usage`, `error`, `expires`. `?wait=<s>` (max 30) long-polls until it finishes |
| `GET /v1/chat/jobs/<id>/events` | the reply as live SSE with `id:` numbers; reconnect with `?from=<n>` or the standard `Last-Event-ID` header to continue. A reader that arrives after the job finished gets the sealed result replayed. Owner only |
| `GET /v1/chat/jobs/<id>/result` | the finished `chat.completion` JSON, opened in memory with your key; 409 if not finished or failed |
| `GET /v1/chat/jobs` | your jobs, newest first (metadata only; the admin key sees everyone's metadata, never content) |
| `DELETE /v1/chat/jobs/<id>` | cancels a running job (it also leaves the router queue) or deletes a finished one now |
| `POST /v1/chat/jobs/cancel` `{"session": "<id>"}` | explicit "stop": cancels your unfinished jobs for that client session (the id the client sends as `x-local-ai-session-id` / `x-session-id`) |
| `POST /v1/chat/jobs/background` `{"session": "<id>"}` | explicit "carry on without me": that session's resumable jobs finish even if no reader returns |

**Resumable chat (for clients that stream, e.g. OpenCode).** Send an ordinary
streaming request to `/<provider>/v1/chat/completions` with the header
`x-local-ai-resume: <key>` (any string up to 128 characters of `A-Za-z0-9_.:-`,
e.g. a hash of the session id and request). The request runs as a job and
streams as usual. If the client drops and retries with the same key it
reattaches to the running job and gets the whole reply, with no second
generation; a retry after the job finished (but before it was fully read) gets the reply
replayed; a reply that was already delivered is never replayed, so asking
again regenerates. `x-local-ai-resume: auto` derives the key from the session id
header and the request body: an identical retry reattaches, the next step of
an agent turn (different body) does not. Without the encryption library, or
for any request the job service cannot take, the header is ignored and it is
a normal chat. A resumable job is deleted 15 minutes after the client has
read the reply, or 2 hours after it finished if nobody did.

**Intent is never guessed from a closed connection** (Esc, a closed lid and a
lost network look identical on the wire). Cancel and background are explicit
calls (the two `POST` rows above; the OpenCode plugin sends them, see
`local-ai-client`). A resumable job whose reader has been gone for 2 minutes
(`--chat-job-reconnect`, env `LOCAL_AI_CHAT_JOB_RECONNECT_S`; enough to survive a
lid close or a network blip) and that was not marked background is cancelled
as abandoned, which frees its memory. Jobs submitted with `POST /v1/chat/jobs`
are background jobs from the start and are never cancelled this way.

**Background queue.** A job nobody is watching never costs a real chat time:
- A job is *foreground* while someone is attached to it (an open events
  stream, or the live reader of a resumable chat), otherwise *background*.
- A background job does not enter the router queue while real chats are
  waiting; it waits (`phase: waiting`) and starts when the main queue is empty.
  With nothing waiting it just runs to completion.
- If a real chat has waited 60 s (`--chat-job-grace`) behind a running or
  queued background job, that job is cancelled and starts over later. Only a
  chat genuinely blocked by it counts (its model's slots full, or memory held
  by background-only models); a model load never triggers it.
- After 15 min of waiting (`--chat-job-promote`), or after 2 preemptions, a job
  joins the regular queue and is never preempted again, so every job finishes.

The request is finished by replaying it against the router itself, so model
classes, queueing, memory admission and usage logging are the normal ones
(usage rows carry the purpose `background_chat` or `resumable_chat`). Finished
background jobs are sealed to the owner's key at once and deleted 48 hours
after they finish (`--chat-job-retention-hours`, env
`LOCAL_AI_CHAT_JOB_RETENTION_H`). Unfinished jobs are failed when the router
restarts (the key was only in memory), so the client resubmits. The feature
needs `cryptography` in the router's Python: `/usr/bin/python3 -m pip install
--user cryptography`; without it the endpoint answers 503 and nothing is
stored.

### Browser chat (the website's chat page)

`timeshare-website/chat.html` (luckysourdough.com/chat.html, and the host's own copy at
`/status/chat.html`) lets anyone with a key chat with the models in a browser, phones
included. It calls the router directly: `/v1/models` to sign in,
`/<provider>/v1/chat/completions` streaming with `x-local-ai-resume` (a resumable chat, so a
reply survives a sleeping phone), and `/v1/chat/jobs/background` and `/cancel` by
conversation id. For a browser on luckysourdough.com to do that, the router sends CORS
headers to the origins in `CORS_ORIGINS` (env `LOCAL_AI_CORS_ORIGINS`, default
`https://luckysourdough.com,https://www.luckysourdough.com`), and only to them. Preflights
need no key. Chats are kept in the browser, not on the host. Security: `SECURITY.md`
"Chat".

With the page's **Tools** switch on, each message runs as an agent task instead: the same
OpenCode agent as `delegate_task`, through the task server's JSON API (`/tasks/v1/agent`,
see the next section). A task carries the conversation so far and inherits the previous
reply's files.

### Task server for other AI agents (MCP)

`local-ai-tasks-mcp.py` lets Claude (claude.ai, Desktop, Code), Codex and other
MCP clients hand tasks to an agent on the host's models at
`https://mtplx-host.taild96075.ts.net/tasks/mcp`. Its tools are `delegate_task`,
`check_task`, `get_task_file`, `cancel_task` and `list_tasks`.

- **Agent mode (default).** `local_ai_agent.py` runs a real OpenCode agent
  (`~/.opencode/bin/opencode`: shell, files, web fetch and search) per task,
  in a throwaway folder under `/private/tmp/local-ai-agent/` inside a macOS
  sandbox. For keys with the comfy capability it also gets the ComfyUI kit's
  MCP tools. Its model calls, ComfyUI calls and internet access all go through a gateway
  on 127.0.0.1:8203. The gateway swaps a task token for the caller's key and
  lets through only ports 80/443 of public addresses. The final answer and
  the folder's files are sealed to the caller's key in `~/.local_ai/agent-tasks/`
  and deleted after 48 h.
  In the web chat, when the person has a home base, the page sends its time zone and
  schedules (`schedules` in the task request) and the agent also gets a `schedules` MCP
  server on the gateway (`/sched/mcp`, answered in `local_ai_agent.sched_rpc`):
  `schedule_add`, `schedule_remove`, `schedule_list`. The host cannot reach the home base,
  so these only record what to set up (checked as the home base would, at most 5 adds and 5
  removals); the result's `schedules` carries them, and the chat page shows each with Add
  or Skip. The home base sends the same for a request that came through Everything
  (2026-12-23). The rules and `schedule_list` show the first 150 characters of each task;
  `schedule_list` with a name returns the whole one, and replacing a longer one is refused
  until it was read (2026-12-23). Never offered to MCP callers (`delegate_task`).
  `schedule_add` takes `quiet`
  (2026-12-19) for a check that should only post when a run finds or does something; the
  home base does the rest (client `MEMORY_AND_SCHEDULES.md`, "Quiet checks").
- **Text mode.** One background chat job (above).

Callers sign in with `Authorization: Bearer <key>` or with OAuth 2.1 (DCR +
PKCE, for claude.ai connectors). The tokens are the key sealed with
`~/.local_ai/tasks-mcp.secret`, and nothing is stored. The server runs as launchd
`com.anlanglu.local-ai-tasks-mcp` (port 8202, system Python + `cryptography`)
behind three Funnel routes: `/tasks` and the two OAuth `/.well-known/` paths at
the root, because `/` is the router's.

Tests:
- `/usr/bin/python3 local-ai-tasks-mcp.py selftest` (120 checks, fake router, fake
  ComfyUI and fake OpenCode in the real sandbox).
- `/usr/bin/python3 local_ai_agent.py sandbox-check` (33 escape and refusal checks
  on the live machine; re-run after macOS or OpenCode updates).

Connected MCP servers (`local_ai_connect.py`): any key holder can add any public `https` MCP
server in the web chat. Sign-in is OAuth (including Robinhood's paste-the-localhost-address
step), an API key/header, or none, and access is read-only or full, per server. Each
connection is sealed to its key. The task gateway adds the credentials, enforces
read-only, and reaches only public addresses.

How to connect each client, and the owner's commands: `TASKS_MCP.md`.
Security: `SECURITY.md`.

### Memory leases (video, 3D, ComfyUI and Studio)

Those services are not router models, but their working sets are huge
(video ~85 GB, 3D ~20-25 GB; ComfyUI and Studio below). Before each job a service asks the
router for a **memory lease** (`local_ai_lease.py`; video 92 GB, 3D 24-30 GB; the retired image
service took 52 GB for H3 / 11 GB for Qwen). Leases are sized from `benchmark/run.sh media`
measurements via `fit.py` (rise + ~2 GB); never lower one on a single measurement:

- The router evicts idle chat models to make room, then counts the lease in
  its used-memory ledger, so chat requests cannot start models into that
  memory while a job runs. A chat request that needs memory waits until the
  lease is released (a video job can take hours).
- Leases are kept alive by polling and expire after 120 s without it, so a
  crashed service cannot pin memory. After a router restart a running job
  re-registers its lease automatically.
- If the router is unreachable the job runs anyway (file lock only).
- Access: `video`, `3d` and `comfy` have classes like chat models
  (`./local-ai-router.sh model set video|3d|comfy restricted`; stored in
  `model-classes.json`, enforced by the services via `local_ai_access.py`, which
  re-reads the files per request). A key needs the capability's class in its
  grant (`key classes NAME --classes ...`); the admin key is never gated.
  Currently all of them are `restricted` (`image` too, which gates nothing since the image
  service was retired).
- API (admin key only): `POST /router/lease {name, gb}`,
  `GET|DELETE /router/lease/<id>`; active leases show in `/router/status`
  under `leases`. `GET /router/lease/<id>?wait=<s>` (max 30) holds the answer
  until the lease is granted, released or expired, or until `<s>` pass.
- **The job starts the moment its lease is granted (2026-12-08).** The router
  answers the `POST` with `queued` and grants a few milliseconds later, but the
  client used to sleep 3 s before asking again, so every media job sat ~3 s with
  its memory granted. While queued, the client now polls with `?wait=25`, and
  the router answers at the grant: 13–17 ms from the memory being freed to the
  job starting, versus 0.7–2.4 s before (spare-port test with the real client
  and router). Against a router without `wait`, the client falls back to one
  poll every 3 s, so the router and the services can be restarted in any order.
  Since a poll is now open for most of the wait, a router restart usually cuts
  one; the client keeps asking (up to 30 s, `ROUTER_DOWN_S`), gets 404 for the
  old lease from the new router and queues again. It used to run the job without
  a lease as soon as the router failed to answer.

**Idle leases are released on demand.** A holder between jobs may mark its lease *idle*
(`POST /router/lease/<id>/idle {"idle": true}`; `GET /router/lease/<id>` then also returns `idle`
and `release_requested`). When a chat request, or another lease, is waiting and nothing else can
be evicted, the router sets `release_requested` on the idle lease(s); the holder frees its memory
and releases at its next poll. ComfyUI polls every 2 s, so it hands the memory back within a few
seconds (after `POST /free`), instead of holding it for the full `COMFY_LEASE_GRACE_S` (600 s). With
nobody waiting it still keeps the lease for that long, so back-to-back jobs start warm. A busy lease
is never asked. `benchmark/comfy/lease_e2e.py` tests this end to end (real router in-process,
real wrapper lease class, fake ComfyUI /free).

**ComfyUI** (`local-ai-comfy-mcp.py`, the MCP wrapper on 8200) takes the same kind of lease
for every kit job, kept for `COMFY_LEASE_GRACE_S` (600 s) after the last job so chained runs
do not thrash the chat models. **Each workflow family reserves its own measured size up front
(2026-12-18):** `WORKFLOW_GB` in the wrapper (MiniMax H3 the whole 100 GB budget, LTX 2.5 85,
Qwen Image 2.1 54, Klein 46, Ming 42, Ideogram 40, Flux Fill 36, Krea and Fibo 32, audio and
masks 16; any other workflow 32, or 64 for video), raised to 1.15 × the biggest footprint ever
measured for that family (`~/.local_ai/comfy-memory.json`, `COMFY_MEMORY_FILE`), capped at the
router's budget. Before, every job started at 32 GB and grew only after a measurement 15 s in,
registered as already held (nothing evicted): Qwen ran at 46.5 GB on 32 and the ledger reached
108 GB of 100 on 2026-12-18. ComfyUI keeps every model it loaded until told to drop them, so a
job of another family first **unloads ComfyUI** and resizes the lease (smaller: registered as
held at once; bigger: queued like any lease). The footprint of ComfyUI's process tree is
measured every 3 s while a job runs and once after it; only a family loaded alone is recorded,
and each `comfy-usage.jsonl` line has `lease_gb` and `peak_gb`. The lease is only bookkeeping:
when the grace period ends the wrapper first unloads ComfyUI's models (the kit's
`unload_models`, `POST /free`) and only then releases the lease; if a job is running or the
unload fails, the lease is kept and the unload retried every 15 s. `COMFY_UNLOAD_ON_IDLE=0`
turns the unload off. A job can also unload right when it ends with `unload_after=true`.

**ComfyUI pauses for chat between jobs (2026-12-18, owner: "add pause points in the comfy UI
workflow ... just like how we do for video generation").** The lease is pausable while jobs
run. When a chat is queued and cannot fit, the router asks for the memory (`_request_pause`);
the job in progress finishes (ComfyUI cannot stop a job part-way without losing it), then the
wrapper unloads ComfyUI and releases, and the next job queues for a new lease, which waits while
chat is going like any media lease (up to 15 min). A lease granted over a chat (it had waited
its turn) finishes one job before it says it may be paused, so a queue always moves. So a chat
waits at most for one ComfyUI job (Qwen about 1 min; a ComfyUI video several minutes). Log
lines: `a chat needs the memory; ComfyUI steps aside after the job in progress`, `comfy lease
released: a chat needed the memory`, `<family> needs other models than <families>; unloading
ComfyUI first`, `comfy lease ... -> N GB (smaller workflow)`. Tests:
`benchmark/comfy/lease_e2e.py` (70 checks: real router in-process, real wrapper, fake ComfyUI
and footprint; 8 mutations of the new rules each caught).

**ComfyUI access and storage** (`local_ai_comfy_secure.py`, wired in by the wrapper; full
description in `SECURITY.md`, "ComfyUI kit"). The kit has no notion of users, so the
wrapper adds: a router key on every request (capability `comfy`, set its class in
`~/.local_ai/model-classes.json`; a missing class means unrestricted), per-owner jobs and
listings, admin-only process tools, **sealed results and settings** (`~/.local_ai/comfy-jobs/`,
48 h / 1 h after download, same vault as image/video/3D), and downloads instead of host
paths: `GET /comfy/v1/jobs/<id>[/files/<file>]`, `POST /comfy/v1/uploads`, the
`fetch_output` tool, and the client plugin's `comfy_download` / `comfy_upload`; and a
`review_image` tool (a host vision model looks at one of your handles with
`local_ai_review.py`; `benchmark/review_e2e.py` tests that code). The wrapper
refuses to start without the `cryptography` package (the kit's venv has it). Test it
without a GPU or the router: `benchmark/comfy/secure_e2e.py` runs the real kit against a
fake ComfyUI (`KIT=~/.local_ai/comfyui-kit-v3 <kit venv python> benchmark/comfy/secure_e2e.py
<scratch dir> .` — sign-in, scoping, sealing, no plain leftovers, downloads, uploads,
review_image (against a fake router), expiry; 67 checks on 2026-12-18). Run it on the host from a
scratch copy of the repo with `HOME` set to a scratch folder.

---

## Host Setup (MacBook)

The host runs the router and model downloads. See `local-ai-router.sh` and
`local-ai-router.py` for the core, and `local-ai-serve.sh` plus `model-config/`
for the model daemons (one launcher script, one config file per model).

**Deploying a change**: after `git pull` on the host, the launchd-run
services keep executing the old code until restarted —
`launchctl kickstart -k gui/$(id -u)/com.anlanglu.local-ai-<svc>` one service
per call. Passing several targets to a single kickstart has silently
restarted only the first one (observed 2026-12-04: the video service kept
serving stale code and quietly ignored new job fields). Check
`ps -o lstart -p $(pgrep -f <script>)` when in doubt. Restart the router
with `./local-ai-router.sh queue-restart` (since 2026-12-13): the restart goes
ahead of everything waiting, nothing new is admitted or granted, it waits
only for the requests being answered (`--limit`, 10 min by default, then it
restarts anyway and their clients retry), tells waiting requests "restarting,
retry" (error type `router_restarting`) and exits for launchd to start it
again. Media jobs need not finish: they keep running and register their memory
again as held. Don't kickstart the router while it answers requests; media services only need an empty queue (a
restart mid-job re-queues fresh jobs).

### Router management

```bash
cd ~/repos/local-ai-host
./local-ai-router.sh start    # start the router
./local-ai-router.sh stop     # stop the router
./local-ai-router.sh check    # verify all 6 endpoints
./local-ai-router.sh key add <name>   # create a key for a remote user
                                 # (add --classes unrestricted,testing to
                                 #  grant specific model classes; default:
                                 #  all classes except restricted)
./local-ai-router.sh key classes <name> --classes ...  # regrant an
                                 # existing key without re-issuing it
./local-ai-router.sh key rm <name>    # revoke a user's key
./local-ai-router.sh key disable <name>  # keep the key but reject it
./local-ai-router.sh key list           # list all users (with class grants)
./local-ai-router.sh key show <name>    # show a key (shown once at creation)
./local-ai-router.sh model list         # per-model access class
./local-ai-router.sh model set <key> <class>  # assign a model to
                                 # unrestricted | testing | restricted | deprecated
```

Models belong to one of four access classes (`~/.local_ai/model-classes.json`;
models missing from that file are `unrestricted`): `unrestricted` = every
key holder may use it; `testing` = every key holder except those whose key
is granted fewer classes (e.g. a key granted only `unrestricted`);
`restricted` = only keys explicitly granted it (two friends' keys, the
owner's, and the admin key); `deprecated` = models on their way out, usable by the **admin key
only**: it cannot be granted to a named key (`key add/classes --classes
deprecated` is refused, and a hand-edited grant containing it is ignored).
New models should be added to `testing` or `restricted` with `model set`. Key grants live
in `~/.local_ai/router-keys.json` (`classes` per key entry; keys without a
grant default to `unrestricted` + `testing`). The admin key and `--no-auth`
bypass class gating. As of 2026-12-22: `qwen48` and `glimmer` unrestricted; `qwen4ou8`,
`glimmerou`, `mistral5u`, video, 3D, comfy and studio restricted. `deprecated` is only for the few days
before a retired model is removed. Run `./local-ai-router.sh model list` for the current
assignment (the live `~/.local_ai/model-classes.json` is not in git).

### Model daemons

Every model daemon is started by one script; per-model settings live in
`model-config/<model>.conf`:

```bash
./local-ai-serve.sh qwen48 start        # start a model (args from its conf)
./local-ai-serve.sh qwen4ou8 status     # check one daemon
```

The router normally starts and stops models on its own; use these commands
only to intervene manually. Each conf declares its memory estimate
(`BASE_GB` for weights plus runtime overhead, `KV_KIB` per token, plus
`PARALLEL`/`CONTEXT_WINDOW`); the router and the launcher both read those
numbers instead of hardcoding any per-model rule. The figures come from the
benchmarks below, so qwen4ou8 and qwen48 reserve 68 and 69 GB (+ KV) against the router's
100 GB budget and no other chat model fits beside it; that falls out of the
estimates, and you stop the other daemons first only if memory gets tight.
The router never lowers a model's configured base to its idle footprint: the
conf value is the footprint under load.

### Benchmarks and context windows (2026-12-02)

Method: one request per context size (about 1k to 250k tokens of random
words, q8 KV, prefix cache cold), each with a "secret code" planted at the
start that the model must repeat; peak process footprint (`footprint`
`phys_footprint`) sampled during the request plus the process peak. Models
were started directly from a scratch copy of the launcher with
`CONTEXT_WINDOW=262144` while a router lease kept real traffic out.

| Model | Idle GB | Peak GB at 8k / 64k / 250k | Prefill tok/s (8k / 128k) | Decode tok/s (short / after 30k) | Retrieval | Context now |
|---|---|---|---|---|---|---|
| `local-ai-inkling` Inkling 2 Mini (retired 2026-12-22) | 21.7 | 30 / 36 / 45 | 2322 / 1817 | n/a (output is buffered) | ok to 247k (reasons first, needs ~800 answer tokens) | 192k |

The same run covered the models since removed (9B, 27B, 35B, Flash-Next,
Sushi); their rows are in `benchmark/results/M5Max-128GB/`. The Qwen4 family
was measured on 2026-12-05 (numbers in each conf's header).

Findings:

- Memory grows with prompt length much faster than the theoretical q8 KV
  size (16-48 KiB/token); the old estimates were 2-5x too low at long
  context. The curve is concave: a jump of 3-10 GB within the first ~8k tokens
  (prefill working memory), then roughly 40-100 KiB per token. `BASE_GB` now
  includes that working memory and `KV_KIB` is the fitted per-token growth;
  both stay above every measured peak. Three concurrent 32k requests peak
  well below three times one request (the prefill working memory is shared).
- The prefix cache works: a follow-up turn on a ~30k-token conversation starts
  in 0.2-0.5 s, while a cold 30k prompt took 13-42 s depending on the model.
- A window is capped where the measured peak would reserve more than the
  whole budget for one request, or where the planted code was lost.
- Decode slows 7-31% with 30k tokens in the cache.

#### Re-running the benchmark (new host, new models, new engine)

Everything is in `benchmark/` and is machine-independent: it reads the RAM
size and chip from the machine, sizes its router lease from the router's own
budget, and writes to `benchmark/results/<chip>-<RAM>GB/` (this host's
numbers live in `M5Max-128GB/`), so a new computer never overwrites the old
results.

```bash
benchmark/run.sh quick        # 1k-64k ladder on every conf: sanity check, ~1 h
benchmark/run.sh              # the full ladder to ~250k tokens, all confs (hours)
benchmark/run.sh qwen48,glimmer  # only some confs
benchmark/run.sh media        # image + 3D jobs: peak memory, time, lease size
benchmark/run.sh fit          # recompute recommendations from stored results
benchmark/run.sh apply        # ...and rewrite BASE_GB / KV_KIB / CONTEXT_WINDOW
```

`benchmark/run.sh comfy` is a separate suite: it runs S.'s 21 ComfyUI
workflows (vendored from his comfyui-agent-kit-v2) against a ComfyUI on this
host via torch MPS, to compare this machine with his RTX 5090 box on the same
graphs. Setup, the macOS replacement table and the instructions for his side
are in `benchmark/comfy/README.md`.

`fit.py` documents its rules at the top of the file: `KV_KIB` is the fitted
per-token slope, `BASE_GB` is the smallest base that keeps the router's
reservation above every measured peak (+1.5 GB), and `CONTEXT_WINDOW` is the
largest window that passed retrieval, fits the router budget, and prefills in
under 5 minutes cold. Knobs: `--budget`, `--headroom`, `--max-cold-s`;
per-model hard caps and reasoning-model handling are in `benchmark/caps.json`.
The 2026-12-02 numbers above were hand-fitted before `fit.py` existed; running
it on the stored results reproduces the same context windows and bases within
about 2 GB.

Checklist when moving to a new computer:

1. Run `setup/new-host.sh` (guide: [setup/README.md](setup/README.md)). It installs the stack,
   copies the weights from the old host (or downloads them), writes the launchd jobs with the
   router budget for the new RAM (`LOCAL_AI_ROUTER_BUDGET_GB` in the router plist), sets up
   Tailscale from scratch and runs the self-tests. Access starts blank (new admin key, no user
   keys); `setup/set-host-url.sh` re-points the website when the public URL changes.
2. Pass `fit.py --budget` the new budget (the script prints it).
3. `benchmark/run.sh quick`, then the full run for any model whose window you
   want raised; `benchmark/run.sh media` for image/3D (and `media video` for
   video, which takes about an hour or more per clip).
4. `benchmark/run.sh apply`, read the diff, then update `CONTEXT` in
   `local-ai-client-install.sh` / `.ps1`, restart the router when it is idle,
   and re-release the client installers.
5. Let the telemetry (below) run for a week to see real headroom.
6. The benchmark's model list is the `model-config/*.conf` files, so a new
   model needs only a conf to be benchmarked.

### Host telemetry (capacity planning)

`local-ai-telemetry.py` (launchd job `com.anlanglu.local-ai-telemetry`, kept alive)
appends one JSON line every 15 s (every 5 s while a request is running) to
`~/.local_ai/logs/host-metrics.jsonl`; rotated at 64 MB, four files kept (about
a month). A `meta` line describing the hardware (chip, cores, RAM, GPU wired
limit, swap size, macOS version) is written at start and daily, so a log
stays interpretable after a migration. A sample has CPU user/sys/idle and
load, GPU utilisation and GPU-allocated memory, memory (free, active, wired,
compressed, "used" as Activity Monitor counts it, pressure level, swap, page
and swap in/out rates), thermal limit, each model/service process's footprint
and CPU, the router's reserved GB, queue and leases, and the biggest
processes outside the stack. Not available without sudo: power draw and
temperatures (`powermetrics`).

```bash
python3 local-ai-telemetry.py report 7     # text summary of the last 7 days
```

The report shows p50/p95/p99/max for memory, GPU and CPU, how long each model
was resident, pressure/swap/throttle counts, and the least free memory seen.
The router's `usage.jsonl` "queued/admitted/done" lines now also carry, per
request: `est_prompt`, `est_output`, `real_prompt`, `real_completion`,
`real_cached` (engine-counted), `ctx_limit`, `images`, `queue_depth`,
`reserve_gb`, `used_gb` (router total after admission), `cold_start` and
`evicted` (which models were stopped for this request). Together they say how
big requests really are, how good the router's token estimate is
(`real_prompt / est_prompt`), how often a model has to reload, and what each
load costs. `generate_dashboard.py` summarises both logs into `stats.json`
(`context` and `host` sections), shown on the Usage page as "How much each
request carries", "Memory in use" and "GPU busy". The memory chart's top is the
Mac's RAM (128 GB), and readings above it are capped there (2026-12-22, owner: the
axis went to 150): while macOS swaps hard, `mem.used` (anonymous + wired + compressor
pages from one `vm_stat` call) can read a few GB over the RAM because the counters
move while they are read (one sample of 2,402 read 130.3 GB, at pressure 4).

Things to look at after a week: peak `mem.used` vs RAM (can the 100 GB budget
rise?), `pressure`/`swapout_s` samples (is it already too high?), the
`cold_start` and `evicted` counts (are models fighting for memory, i.e. would
more RAM or a smaller `BASE_GB` help?), requests near `ctx_limit` (is a window
too small?), and `real/est` token ratio (is the estimator wasteful?).

### Key management

Keys are stored as SHA-256 hashes in `~/.local_ai/router-keys.json`. They are shown
**once** at creation time — not re-readable later. To re-issue a key, use
`key rm` then `key add --force`.

A key can also be switched off without deleting it: `key disable NAME` sets
`"disabled": true` on its entry and the router then rejects its requests like
an unknown key's; `key enable NAME` brings it back — the key value never
changes. `key list` marks disabled keys. On 2026-12-09 the owner's laptop key
was disabled and his Mac Mini key renamed twice; the website merges all of the
owner's names into one person (see the merged names below).

Each key entry may carry a `"classes"` grant listing the model access
classes it may use (entries without one default to `unrestricted` and
`testing`). The router rejects chat requests for models whose class the
key does not hold with HTTP 403 `model_not_allowed`, and `/v1/models`
only lists the allowed models. The admin key can use every model
regardless of class. Only inference reaches an engine (`ENGINE_POST_PATHS`:
`/v1/chat/completions`, `/v1/completions`, `/v1/messages` and its
`count_tokens`, `/v1/responses`, `/v1/embeddings`, `/v1/tokenize`,
`/v1/detokenize`, `/v1/rerank`); the router answers `GET /v1/models` itself and
404s everything else, for every key, because oMLX's admin API (`/admin`, `/api`,
`/v1/models/<id>/load|unload`) needs no credentials on loopback.

**Keys made in the person's browser (2026-12-11; `local_ai_keys.py`).** Friends no longer
need a key made here: on the chat page they press *Request one*, their browser makes the key,
and the host receives only its SHA-256, a name and a note. An approver approves or declines it
in the chat page (Settings → Key), after comparing the check code on both screens, and never
sees the key. A signed-in key can also replace itself with one made in the browser. Commands:

```bash
./local-ai-router.sh key approver "NAME" on|off      # who may approve requests (the admin key always may)
./local-ai-router.sh key requests                     # waiting and recently decided requests, with check codes
./local-ai-router.sh key approve kr_… [--name N] [--classes unrestricted,testing,restricted]
./local-ai-router.sh key decline kr_…
```

Endpoints: `POST /v1/key-requests` (no key; `{name, note, hash}`), `GET|DELETE
/v1/key-requests/<id>` (bearer = the requested key, not yet valid; the host compares hashes),
`GET /v1/key-requests` and `POST /v1/key-requests/<id>/approve|decline` (approvers),
`GET /v1/key[?prev=<sha256 of an old key>]` (name, access, approver; whether that old key was
this key's before it was replaced), `POST /v1/keys/replace` (`{key}`, sent with the current
key: the hash is swapped in place, connected MCP servers are re-sealed to the new key
(`local_ai_connect.rekey`), and the old hash is kept so the old key gets `401 key_replaced`).
Approving gives the access chosen in the page (default: unrestricted, testing, restricted,
which every key had when requests began). Limits and storage: `SECURITY.md`, "Who sees a key
when it is made". `router-keys.json` edits by the router and by `key …` take a file lock
(`router-keys.lock`), and nothing saves over a `router-keys.json` that cannot be read (the
request is refused with a 500 instead). An approver's home base sends a phone notification for
each new request (every 5 min, if notifications are on).

Details that matter:

- The check code is 12 hex characters (`ABCD-EF12-3456`, 48 bits of the hash). People should
  send it privately: anyone who sees it could try to make a key with the same code, and the
  approver list flags requests that share a code (`same_code`).
- Names are compared without case, spaces or punctuation (`Sam.` is `sam`), and names with
  invisible characters or no letter or digit are refused. Old names that the usage page counts
  as someone else's (`merged_names()` in `local_ai_keys.py`, which `generate_dashboard.py` reads)
  are never given to a new key, nor are removed keys' names; `key add` checks the same.
- Sending the same request again (same name and key, its answer lost) gets the same answer, so
  a page can resend safely. The limit of 3 requests a day per address counts only requests
  saved, and holds when requests arrive together.
- Replacing a key moves each connection while holding that connection's lock (shared with the
  task server's token refresh, `local_ai_connect.file_lock`). A connection that does not open with
  the old key (a damaged file) is left as it is and named in `not_moved`, instead of stopping
  the replacement.

Current users: *(see `local-ai-router.sh key list` on the host)*

### Usage tracking

The router records every request to `~/.local_ai/logs/usage.jsonl` (append-only
JSONL). The `usage` subcommand prints a summary table:

```bash
./local-ai-router.sh usage                 # last 7 days, all users
./local-ai-router.sh usage --days 30       # last 30 days
./local-ai-router.sh usage --key alice    # single user
./local-ai-router.sh usage --limit 20      # show 20 recent records
```

Output includes total requests, tokens, average throughput, breakdown by user
and model, and a table of recent records. The admin API also exposes this data
at `GET /router/usage?key=NAME&days=N&limit=N`: it needs a key, and any key but the
admin's sees only its own requests (audit 2026-12-11, R2: it used to answer anyone).

### Tailscale

The host uses the Tailscale **cask app** (system extension). The hostname is
configured during Tailscale setup. Serve config routes:

- `/` → `http://127.0.0.1:8100` (tailnet-only, ACME HTTPS)
- `/local-ai-install/` → `~/repos/local-ai-client/` (static files; client repo
  is the source of truth for the installer scripts)
- `/status` → `http://127.0.0.1:8198/` (`serve_site.py`, CORS-enabled
  static server over the TimeShare website repo; needed so the GitHub
  Pages site can fetch `status.json` cross-origin)
- `/image` was `http://127.0.0.1:8006` (the image service) until 2026-12-19; removed, so
  old callers reach the router's 410 (see "Image generation (retired 2026-12-19)")
- `/video` → `http://127.0.0.1:8005` (video job service; see
  "Video generation" above)
- `/3d` → `http://127.0.0.1:8009` (image-to-3D job service; see
  "Image-to-3D generation" above)
- `/tasks` → `http://127.0.0.1:8202`, plus
  `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-authorization-server` → the same paths on 8202 (task
  server; see "Task server for other AI agents" above)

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
every 60 s by the `com.anlanglu.local-ai-status-refresh` launchd job, which
runs `update_status.py` — reads the admin key from `~/.local_ai/router.key`,
polls the router's `/router/status`, and publishes a key-free snapshot with
user names abbreviated to initials) is **not** committed. Instead,
`index.html` fetches it cross-origin from
`https://mtplx-host.taild96075.ts.net/status/status.json`, served by
`serve_site.py` (port 8198, launchd job `com.anlanglu.local-ai-site`) which
adds `Access-Control-Allow-Origin: *` — plain `python3 -m http.server`
does not. This is why the `/status` → 8198 Funnel/serve route must stay.

The **Usage Stats** tab embeds `stats.html`, which is now committed,
hand-written formatting (the generator no longer writes HTML): it renders
whatever is in `stats.json`, an untracked data file that
`generate_dashboard.py` regenerates hourly via the launchd job
`com.anlanglu.local-ai-stats-gen`. `stats.html` always fetches its data from
the 8198 route (`https://mtplx-host.taild96075.ts.net/status/stats.json`),
so the numbers stay fresh even when `stats.html` is served from GitHub
Pages — which never carries generated data. Editing formatting from any
computer works: edit + push, and the `com.anlanglu.local-ai-sync` job
(`sync-website.sh`, every 10 min) hard-resets both checkouts to origin and
re-runs the generator. Generated output is never committed, so refreshes
don't churn git history.

What the Usage tab counts (2026-12-08; retired models left out since 2026-12-22):
- **Only the models and services on the host today.** Owner, 2026-12-22: "stop
  tracking the usage of retired models. im ok with keeping the logs for future
  stats. but no need to show the data in the graphs anymore". A usage line whose
  provider has no conf (a removed model, or one of the few early records that
  name no model) is skipped as it is read, so every number (totals, people, per
  day, waits, sizes, the host charts) is about current models. The retired image
  service's jobs (`launchd-image.log`) and leases are skipped the same way. In the
  host charts' 7 days, their memory and GPU time count as "macOS and other". The
  logs stay on the host. Retiring a model needs no change here: deleting its conf
  takes it off the tab. (Until then they were one grey "Retired" entry.)
- **Chat requests** come from the router's `usage.jsonl`, one per finished
  request, under the model's provider.
- **Video and 3D jobs** come from the services' own logs (`launchd-video.log`,
  `launchd-3d.log`), because they never pass through the router as requests. A
  job counts once, when it is done, for the key that queued it. Its time runs
  from its "running" line to "done", so the queue wait is left out.
- **ComfyUI jobs** come from `~/.local_ai/logs/comfy-usage.jsonl`, one line per
  finished kit job (owner, workflow, status, ComfyUI's run time), written by
  `local-ai-comfy-mcp.py` since 2026-12-08. Only "done" jobs count. Earlier ComfyUI
  jobs are not counted: the kit forgets a job 48 h after it ends and the
  wrapper's log never named owners.
- **Who is using it** splits each person's bar by model in the Models chart's
  colours, from `users.<alias>.byModel`. A bar's length is chat requests plus
  media jobs.
- **One person, several key names** are merged before any of the counting:
  `generate_dashboard.py` folds each old name into the name it counts as, so
  one person is one bar across chat, media jobs and ComfyUI jobs. People's
  names stay out of this public repo: the map is `~/.local_ai/merged-names.json`
  on the host (`{"old name": "name it counts as"}`; `merged_names()` in
  `local_ai_keys.py` reads it and adds the owner's removed "test"/"testuser"
  keys, counted as Admin). Add future alias names there.
- **Colours** are the dataviz reference palette's dark slots in its tested
  order, given out in one fixed stacking order: qwen48 orange (qwen4's, which it
  took over when the 6-bit packs were retired), qwen4ou8 aqua, glimmer 3D's violet in 135° stripes,
  mistral5u qwen48's orange in 45° stripes, glimmerou Studio's blue in 45° stripes, then
  video green, 3D violet, ComfyUI red, Studio blue (the slot qwen4ou freed; 2026-12-14)
  (`app.css`, `CHAT_ORDER` / `modelOrder` in `usage.js`; validated again in this order on
  2026-12-22 once images and "retired" left the tab: dark CVD 9.4, light 9.2). Models past the palette's
  hues get a media job's hue in stripes, always named in a legend or table; gauges use the solid
  hue. When Inkling (yellow) and the Gemmas (violet and blue stripes) were retired on 2026-12-22,
  the Glimmers' old coral and pink stripes ended up beside qwen48's orange and the image
  service's pink, so they took the Gemmas' slots (validated in that order, both modes: worst
  adjacent CVD 9.2, normal vision 22.5). Neighbours pass the colour-blind and normal-vision checks
  against the card surface; a new model or colour means re-running the validator on the new order.
- **Writing speed** is a speedometer per model (`gauge()` in `usage.js`): a
  240° arc in the model's colour on one shared scale (the fastest model's
  median plus 15%, rounded up to 50 tok/s), with the median tok/s printed beside
  it (under it on phones). The tooltip adds the fastest 5%.

> **Note:** Static file serving on the Tailscale `serve` route works on the
> current build (verified for `/status` and `/local-ai-install`); if it ever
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
troubleshooting) lives in the **`local-ai-client`** repo
(`~/repos/local-ai-client/README.md`). Remote users should copy the installer
scripts from there and request a key on the chat page (or get one from the host admin).
