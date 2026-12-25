# How the host protects your prompts and generated files

This is the scheme for **video and 3D** (the job services; the image service followed it
until it was retired on 2026-12-19), the **ComfyUI kit** and **Studio**, and for
**background chat jobs** (a chat reply the host finishes even if the client
goes away), plus what happens to ordinary **chat** data. The website's *Privacy* tab says the same thing in
plain language; this file is the technical version. Code: `local_ai_vault.py`.
The whole host is public for anyone to audit: https://github.com/anlanglu/local-ai-host
(installers: https://github.com/anlanglu/local-ai-client, website:
https://github.com/anlanglu/timeshare-website).

## In one paragraph

Your API key never leaves your machine except in the `Authorization` header
(or, if you connect an app such as claude.ai to the task server with OAuth,
once on the host's own sign-in page; see "Task server (MCP)"), and the host
stores only its SHA-256 hash. From your key the host derives a
key pair. When you submit a job it keeps only the **public** half. The moment
the job finishes, your prompt, any pictures you uploaded and the result are
**sealed** to that public half. To open them again the host needs the private
half, which can only be rebuilt from your key, and that exists only while a
request carrying your key is being served. So a finished job on the host's disk
is unreadable to anyone who does not hold your key, including the host's
admin key. Finished jobs are then deleted: **1 hour after you download the
result, or 48 hours after it finished, whichever comes first.**

## Lifecycle of a job

| Stage | On the host's disk | Readable by |
|---|---|---|
| Queued / running | prompt and uploaded images as plain files in a private folder | the host's user account (the worker must read them to generate) |
| Running, video only | also `resume/`: the clip's unfinished rows after its last finished step and the prompt's embeddings, so it can step aside for someone's chat and carry on (2026-12-15) | the host's user account; deleted (not sealed) when the job ends. A service restart mid-job keeps it, so the re-queued job carries on |
| Finished (done, failed, cancelled) | everything sealed as `*.sealed`; only metadata in the clear | only the key that created the job |
| 1 h after your first download, or 48 h after finishing | folder deleted | no one |

Folders are `chmod 700`, files `600` (`umask 077`). The disk is FileVault
encrypted.

**Metadata that stays in the clear** on a finished job (the queue and the
status page need it): job id, status, the **name** of the key that owns it
(e.g. "Phil"), created/finished/downloaded times, model, image size, seed.
Never the prompt, never any image or file.

## The cryptography

* **Key derivation.** `priv = X25519(HKDF-SHA256(salt="mtplx-vault-v1",
  info="x25519 private key", ikm=<your API key>))`. API keys carry 192 bits of
  randomness, so this is not guessable offline. `router-keys.json` holds only
  `sha256(key)`, which cannot be turned into the private key.
* **Submit.** The service stores `pub = X25519 public key` in `job.json`.
* **Seal (on finish).** For each file and for the prompt fields: a fresh
  ephemeral X25519 key, ECDH with `pub`, HKDF-SHA256 to a 256-bit key, then
  AES-256-GCM. Blob layout: `"MTXV1" | ephemeral public key (32) | nonce (12) |
  ciphertext + tag`. The associated data binds each blob to its job id and file
  name, so files cannot be swapped between jobs.
* **Open (on download).** Your key arrives in the `Authorization` header, the
  private half is rebuilt, the file is decrypted in memory and streamed to you.
  The private half is never written to disk.
* **Library.** `cryptography` (OpenSSL backed). No home-made primitives.

Because sealing only needs the *public* half, the host holds no secret that can
decrypt your finished jobs, and a restart of any service loses nothing.

## What is and is not protected

Protected:
* someone browsing the host's files, a disk image or a backup of them;
* other accounts on the same Mac;
* the host's **admin** key (it cannot open another key's jobs; it gets a 403);
* leftovers: nothing is kept after the expiry above.

Not protected, and we say so plainly:
* **While a job is queued or running** its prompt and uploaded images are plain
  files, and the generating process holds them in memory.
* **The host sees your prompt and your key in memory** when it handles a
  request. Anyone who controls the running host software (the people who run
  it, or anyone who has taken over its account) could read requests as they
  arrive. This scheme limits what *stays* behind, it does not make the host
  blind. The model has to read your prompt to answer it.
* **Metadata** (above), and the usage log kept for the website: key name, model,
  token counts, timings. No prompt or answer text.
* If you lose or rotate your key, sealed jobs from the old key cannot be opened
  (they would be deleted within 48 h anyway). Replacing a key in the chat page moves
  your connected MCP servers to the new key; nothing else is moved.

## Who sees a key when it is made (2026-12-11)

Keys used to be made on the host (`local-ai-router.sh key add`) and handed on by whoever
made them, so they had seen them. Now a key can be made in the person's own browser:

* **Requesting a key.** The chat page makes the key (24 random bytes) in the browser and
  sends `POST /v1/key-requests` with only its SHA-256, a name and a note; no key is needed
  to ask. An **approver** (a key marked `"approver": true` in `router-keys.json`, set with
  `local-ai-router.sh key approver NAME on`; the admin key too) sees the request in the chat
  page, compares a check code derived from the hash (12 hex characters, 48 bits; six were
  too few, a key with a copied code took a second to find) with the one the person sends
  privately, and approves or declines it. Requests showing the same code are flagged, and a
  name cannot be a lookalike of another key's (case, spaces, punctuation and invisible
  characters do not count). Approving adds the hash to `router-keys.json`, the way every
  key is stored. No one but the person ever holds the key. Requests live in
  `~/.local_ai/key-requests.json` (mode 0600; names, notes, hashes), at most 20 wait at once,
  one address may send 3 a day, undecided ones go after 7 days, decided ones 7 days later.
* **Replacing a key.** `POST /v1/keys/replace`, sent with the current key, swaps the
  stored hash for a new key's, keeping the name, access and history. The raw new key
  reaches the host in that request (as every key does on every request) so the host can
  seal the key's connected MCP servers to it; it is not stored. The old hash is kept, so a
  device still using the old key gets `401 key_replaced` instead of a plain refusal. A home
  base follows a replacement only if the host confirms the new key replaced the home base's
  own key (`GET /v1/key?prev=<sha256 of the old key>`), so someone else's valid key cannot
  take a home base over.
* **Not changed:** the host still reads each key when it is used (above). This removes the
  copy the people who run the host used to see, not the need to trust the running host.

## ComfyUI kit

The image, edit, upscale and video workflows (S.'s agent kit, served by
`local-ai-comfy-mcp.py` at `/comfy/mcp`; since 2026-12-19 the only way to make pictures on the
host) follow the same rules as the job services. The kit itself was written for one person on their own machine (no
sign-in, results as host file paths, prompts in plain manifests), so
`local_ai_comfy_secure.py` wraps it without editing it:

| What | Rule |
|---|---|
| Sign-in | Every request except `/health` and `/v1/queue` (names and ages only) needs a router key whose class allows the `comfy` capability (`~/.local_ai/model-classes.json`). 401 without a key, 403 without the class. |
| Ownership | A job belongs to the key that submitted it. Other people's job ids are "unknown"; `list_saved_runs`, `list_recent_outputs` and `get_run_manifest` are per owner. `start_comfyui`, `stop_comfyui`, `unload_models` and `inspect_gguf` are admin-only. |
| Inputs | Host file paths are refused for everyone except the admin key, in any argument and for any kind of file (images, video, audio; `_check_arg_paths`, since 2026-12-11: before, only image paths were checked). Images arrive with `POST /v1/uploads` (sealed to your key, deleted after 24 h) and are passed as `upload:<id>/<file>`; a finished job's files (`job:<id>/<file>`) can be reused the same way. A decrypted copy exists only while the job that uses it runs. |
| Sealing | When a job finishes, its result files and its settings (prompt, executed graph, notes) are sealed to the owner's key (MTXV1, same as above) in `~/.local_ai/comfy-jobs/<id>/`. The kit's plain copies are deleted: its `outputs/` and `runs/` files, ComfyUI's `output/` and `temp/` files for the job, and the images uploaded into ComfyUI's `input/`. The kit's job record in memory keeps handles, never paths. |
| Downloads | `GET /v1/jobs/<id>/files/<file>` (Bearer) streams the decrypted file; the `fetch_output` tool returns small images inline; the client plugin's `comfy_download` saves them on the user's machine and `comfy_upload` sends inputs. The admin key gets 403. |
| Lifetime | Deleted 48 h after the job finished, or 1 h after the owner's last download (the vault rules). A restart marks jobs that were running as failed. |
| Reviews | `review_image` (since 2026-12-18) takes your handles only and opens them with your key, in memory; the image goes to a host vision model as one router turn on the admin key, labelled with your key name. Nothing is written; the reply is kept in memory for 10 minutes for an identical repeat. See "Vision reviews" below. |
| Owner only | Image sequences and processing chains (`run_image_sequence`, `run_processing_chain` and their status, pause, resume, export and fork) and `mix_video_audio`: their runs are shared by everyone and their workers skip this wrapper (no owner, lease or sealing), so only the admin key may use them (audit 2026-12-11, M2, M4, M8). A non-admin `node_overrides` may not set a file input, and the file loaders' schema (which lists everyone's uploads) is not shown (M3). |

Not protected, as for every job: while a job is queued or running its prompt and
pictures are plain (in memory, in ComfyUI's `input/` and `output/` folders), and
the host sees your key and prompt in memory while it handles a request.
ComfyUI's own process also holds the model weights and your last images in memory
until it is told to unload them (`COMFY_UNLOAD_ON_IDLE`). Results made before this
scheme existed were plain files and are not touched automatically.

## Studio

Studio (`local-ai-studio.py`, `/studio/mcp`; how-to: `STUDIO.md`) is our own server, built with the same rules
as the ComfyUI kit's wrapper from the start:

| What | Rule |
|---|---|
| Sign-in | Every request except `/health` and `/v1/queue` (tool names and ages; owners only for the admin key) needs a router key whose class allows `studio` (`~/.local_ai/model-classes.json`). 401 without a key, 403 without the class. |
| Ownership | A job belongs to the key that made it. Other people's job ids are "unknown" in every tool and on the download route; `list_jobs` lists your own. |
| Inputs | Never host paths. Files arrive with `POST /v1/uploads` (sealed to your key at once, deleted after 24 h) and are passed as `upload:<id>/<file>`, or as a finished job's `job:<id>/<file>` (your own only), or as a `data:` URL (up to 25 MB). A plain copy exists only in the job's `work/` folder while it runs, and that folder is deleted when it finishes. |
| Engines | Each step runs as its own process in a venv under `~/.local_ai/studio` with `HF_HUB_OFFLINE=1` and local model copies, so nothing is downloaded while your job runs. Third-party code: mlx-audio, mlx-vlm, parakeet-mlx (PyPI), pyannote.audio (PyPI; its model fetched once with the host's Hugging Face token, which jobs never use), ACE-Step 1.5 (official repo at a fixed commit), rife-mlx (a 35 KB GitHub project, read before install and installed from that reviewed copy, commit 764b89b, with the owner's OK 2026-12-14). The MOSS diarization repo's bundled Python files were deleted unused. |
| Sealing | When a job finishes, its result files, `result.json` (transcripts, recognised text, video descriptions) and the request (`prompt`: your text, lyrics, questions) are sealed to the owner's key (MTXV1) in `~/.local_ai/studio-jobs/<id>/`. |
| Downloads | `GET /v1/jobs/<id>/files/<file>` (Bearer, owner) streams the decrypted file; `fetch_output` returns audio and images up to 8 MB inline. |
| Lifetime | Deleted 48 h after the job finished, or 1 h after the owner's last download. A restart marks jobs that were running as failed. |
| look_at_video | The frames and transcript go to qwen48 through the router with *your own* key (usage counts to you, the router's rules apply); the router keeps no transcript, as for any chat request. |
| Voice for the chat page | `GET /v1/voice` (may this key use it), `POST /v1/voice/transcribe` (a recording as the body: at most 10 MB, 5 minutes transcribed) and `POST /v1/voice/speak` (at most 600 characters, with a voice description or a voice sample as a `data:audio/` URL of at most 2 MB) answer in the same request, with the same sign-in and class. **Nothing is kept:** no job record and no sealed copy; the job's folder (the recording or the text, while the engine runs, a few seconds) is deleted when the step ends; the result is held in memory only until it is sent; a voice step cut off by a restart is deleted at start-up; `list_jobs` never shows them; the usage line has the key name, tool, time and `"via": "voice"`, no words. At most 3 waiting per key. CORS: only the website's origins (`LOCAL_AI_CORS_ORIGINS`, as the router); a preflight needs no key. The voice sample the page reads with (the description spoken once) is kept in the person's browser, never on the host. |

Not protected, as for every job: while a job is queued or running its inputs are plain in its `work/` folder
and in memory, and the host sees your key and text while it handles the request (the raw key is kept in
memory until your job has run, for opening your uploads and for look_at_video).

## Vision reviews

The ComfyUI kit's `review_image` tool (`/comfy/mcp`, since 2026-12-18) shows an image to one
of the host's vision models and returns its written review (`local_ai_review.py`). Until
2026-12-19 the image service's `POST /image/v1/review` (the image plugin's own `review_image`)
did the same with the same code; that service is retired.

* **Nothing is written to disk.** The image(s), the question and the reply exist in the
  ComfyUI wrapper's memory for the request. The reply is also kept in memory for 10 minutes, keyed by
  the person and a hash of the images and question, so an identical repeat is answered without
  running again; nobody else can get it.
* **ComfyUI handles** (`job:…`, `upload:…`) are opened with the caller's own key, like a
  download: only the owner's handles work, and the decrypted bytes stay in memory.
* **Credit, not power.** The model turn runs on the host admin key (the vision models are
  restricted-class) but is labelled with the caller's key name (`x-local-ai-on-behalf-of`, accepted
  only from the admin key), so usage and the status page show who asked. The label never grants
  anything.
* Access needs the `comfy` class (the ComfyUI kit takes handles only, never host paths).

## Background chat jobs

`POST /v1/chat/jobs` takes an ordinary chat-completions request and finishes it
on the host even if the client disconnects (a phone app that was backgrounded,
a laptop that went to sleep). Code: `local_ai_chatjobs.py`; the sealing is the same
`local_ai_vault.py` used above.

| Stage | On the host's disk | Readable by |
|---|---|---|
| Queued / running | `request.json` (messages, attached images) as a plain file in a `chmod 700` folder | the host's user account |
| Finished (done, failed, cancelled) | `request.json.sealed`, `result.json.sealed`; `job.json` holds only metadata | only the key that created the job |
| 48 h after finishing (`--chat-job-retention-hours`, env `LOCAL_AI_CHAT_JOB_RETENTION_H`) | folder deleted by the pruner (every 5 min) | no one |

A *resumable* job (a streaming chat sent with the `x-local-ai-resume` header, see
the README) follows the same stages but is deleted sooner: 15 minutes after the
client has read the whole reply, or 2 hours after it finished if nobody did.
Its resume key (the client's own string, or for `x-local-ai-resume: auto` a hash of
the session id and the request) and the client's session id (a random
conversation id, no text) are kept in the clear in `job.json` so a retry can
find the job and "stop" or "background" can address it. A resumable job whose
reader has been gone for 2 minutes and that was not marked background is
cancelled and discarded (nothing partial is stored); "stop" cancels at once.

* **Same lock, same key.** The job stores the public half derived from the
  caller's API key; on finish the request and reply are sealed to it and the
  plain files are removed. Only the owner's key opens the result; the admin
  key gets 403 for another key's job, and another key gets 404. The admin can
  list job metadata (id, status, owner name, model, times, token counts).
* **No 1-hour post-download clock.** Unlike media jobs, a chat reply can be
  fetched again until the 48 h mark (another device, a retry), and the client
  may delete it sooner with `DELETE /v1/chat/jobs/<id>`. The sealed data is
  unreadable to anyone without the key, so the longer window is a convenience,
  not an exposure; raise or lower it with the flag above.
* **The reply text is in memory while it is generated.** To let a client
  reconnect mid-reply, the host keeps the chunks received so far in this
  process's memory (never on disk) until the job finishes; after that only the
  sealed copy exists. Readers of the live stream (`/events`, or the resumable
  chat) are owner-only.
* **The key is held in memory only.** A worker replays the request against the
  router's own loopback endpoint with the owner's key, so queueing, model
  classes, memory admission and usage logging behave exactly as for a normal
  chat. The key is never written to disk, so a router restart cannot resume a
  job: at start-up unfinished jobs are marked failed (and sealed) with
  "interrupted by a host restart" and the client submits again.
* **Fails closed.** If the `cryptography` library cannot be imported by the
  router's Python, `POST /v1/chat/jobs` returns 503 and nothing is stored.
* **Not protected** (as for media): a queued or running job's request is
  plain on disk until it finishes; the host sees the prompt and key in memory
  while it works; the model server's own prefix cache and reply debug files
  (next section) are written for these requests exactly as for a normal chat
  and are not sealed. Metadata in the clear: job id, status, key name, model,
  created/finished/downloaded times, token counts, a short error string, and for
  resumable jobs the resume key and the client's session id.
* **Queue behaviour** (not a privacy matter, but it explains what you may see):
  background jobs wait for the main queue to clear, yield to a real chat that
  has waited 60 s behind them (they start over later), and after 15 minutes of
  waiting or 2 preemptions join the regular queue for good. A cancelled run is
  discarded; nothing partial is stored.
* Limits: 16 unfinished jobs per key, 64 across the host, 200 stored per key.

## Task server (MCP)

`local-ai-tasks-mcp.py` (port 8202, public at `/tasks/mcp`) lets other AI agents
(Claude, Codex, ...) hand a task to an agent on the host's models. Guide:
`TASKS_MCP.md`. A task runs in one of two modes.

* **Text mode is a background chat job.** The server submits it to
  `POST /v1/chat/jobs` with the caller's own key, so everything in "Background
  chat jobs" above applies unchanged: plain on disk while queued or running,
  sealed to the caller's key when it finishes, deleted 48 hours later, and
  readable only with that key.
* **Agent mode (the default) runs commands on the host.** `local_ai_agent.py`
  starts a real OpenCode agent (shell, files, web fetch and search) for the
  task, in a macOS sandbox (`sandbox-exec`, the Seatbelt mechanism Codex CLI
  and Claude Code use). Every key holder can do this. What the sandbox
  allows and denies:
  - **Files.** It works in `/private/tmp/local-ai-agent/<id>/` (mode 0700). It
    may write only there. It may not read `/Users` (the owner's home: keys,
    logs, everyone's jobs), `/Volumes`, other temp folders or
    `/Library/Keychains`. It can read the rest of the system: programs and
    libraries.
  - **Network.** It may connect to two places only: its own OpenCode server
    port and the gateway on 127.0.0.1:8203. It cannot reach the router, the
    model servers, ComfyUI, the LAN or the tailnet directly, and it cannot
    look up DNS.
  - **The gateway** does two jobs:
    - It swaps a random per-task token for the caller's router key, so the
      key never enters the sandbox and a prompt-injected agent cannot leak it.
      It forwards only `chat/completions` and `models`.
    - It is the only way to the internet: an HTTP proxy that requires the
      task's token and reaches ports 80 and 443 of global addresses only. It
      resolves each name itself and connects to the address it checked, so a
      name pointed at a private address is refused, rebinding included.
  - **Processes.** It may not signal or inspect processes outside the
    sandbox. It may not create launchd jobs, send Apple Events, open apps
    through LaunchServices, write preferences, register mach services, or
    look up mach services outside a short allowlist. The keychain's
    SecurityServer is not on that allowlist. Those are the usual ways out of a
    Seatbelt sandbox.
  - **Tested.** `python3 local_ai_agent.py sandbox-check` tries all of the above
    on the host: 33 checks, each verified to work outside the sandbox and fail
    inside it. Re-run it after macOS or OpenCode updates.
  - **Limits per task.** 2 running per key and 6 on the host; 20 minutes by
    default (120 at most); 2 GB of files; 8 GB of memory; 2 GB of internet
    traffic. Breaking a limit kills the task's processes. Stragglers are
    found by an environment tag and killed too.
  - **What is on disk.**
    - While it runs: the task's folder, holding the caller's task, context
      and files, OpenCode's session database (the whole conversation) and
      whatever the agent wrote. All plain, as for a queued job.
    - When it ends: the final answer, a list of tool calls (name and a short
      argument) and a tar of the work folder (regular files only, at most
      200 MB) are sealed to the caller's key (`local_ai_vault`, the same lock as
      everything else). Copies of the person's saved note histories that the
      chat page or the home base put in the folder (`memory/<note>-history.md`,
      2026-12-18) are left out of that tar and never inherited by a later task:
      memory doesn't stay on the host. The folder, including OpenCode's database, is
      deleted. `meta.json` keeps only the id, a SHA-256 of the key, status,
      model, times and counts.
    - Sealed results are deleted after 48 hours. A restart of the task server
      fails running tasks (the key was only in memory) and deletes their
      folders.
  - **Usage.** Model calls are logged under the caller's key name, like
    their own OpenCode, so agent tasks appear in their usage stats.
  - **ComfyUI.** For a key with the `comfy` capability, the agent's
    OpenCode also gets the ComfyUI kit's MCP tools through the gateway's
    `/comfy` route. That route swaps the token for the caller's key and
    forwards only `/mcp`, `/v1/jobs…` and `/v1/uploads` to
    `local-ai-comfy-mcp.py`, so the kit's own rules apply ("ComfyUI kit"
    above): jobs are owned by the caller, sealed, and deleted after
    download. A result the agent saves into its folder is sealed with the
    task's files. Keys without the capability get no ComfyUI tools, and the
    route refuses them.
  - **Web search** uses OpenCode's providers that need no API key (Exa,
    Parallel; `websearch.provider = random`, switching when one is rate
    limited). The search queries go to that company, through the gateway.
  - **Not protected.** Prompt injection can make the agent do anything it is
    able to: fetch any public website, burn the time limit, write junk into
    its folder. It cannot reach the key, other people's data, or the host.
    The internet sees the host's IP address. A sandbox escape through a macOS
    bug would run as the host's user. That is why `sandbox-check` exists and
    why the egress filter does not rely on the sandbox alone.
* **The web chat's API.** `/tasks/v1/agent` (info, start, progress, result, files,
  cancel) serves the website's chat page when Tools is on. It uses the same sign-in as
  `/mcp` (a key, or an OAuth token) and sends a wildcard CORS header, which is safe because
  only bearer tokens are accepted, never cookies. Its tasks get rules for talking to a
  person. They carry the page's conversation id, for prefix-cache affinity, and the
  conversation so far as text.
* **Follow-ups inherit files.** A new task may name earlier agent tasks (MCP
  `files_from`, API `inherit`). Their sealed files are opened with the caller's key and
  copied into the new task's folder, which is plain while it runs, like any input. Only
  the caller's own tasks qualify; an expired or foreign one is skipped.
* **Schedules from the agent.** In the web chat with a home base, the agent's schedules tools
  only record suggestions; the host never reaches the home base. The chat page shows each
  suggestion with its full task text and sets it up only when the person presses Add, so a web
  page the agent reads cannot quietly add a recurring task.
* **Connected MCP servers** (`local_ai_connect.py`).
  - **Who.** Any key except the admin key may connect its own outside MCP servers from the
    web chat (`~/.local_ai/connections.json` can narrow this).
  - **Sealed.** A connection's whole record is sealed to the connecting key with
    `local_ai_vault`, in `~/.local_ai/connections/<sha256(key)>.<id>.sealed`. The record holds the
    address, header values or OAuth tokens and client, and the chosen access. That folder is
    outside the agent sandbox. Only that key opens it; no other key does, nor the admin key.
  - **Sign-in.** OAuth sign-ins use PKCE on the service's own page. They return to
    `/tasks/connect/callback`, which accepts only a pending, single-use state from the last
    15 minutes, or the person pastes the localhost address they landed on. Another key cannot
    finish someone's sign-in, and the callback needs only the key's public half.
  - **The agent never holds a secret.** The task gateway's `/connect/<id>/mcp` route opens
    the record with the task owner's key, refreshes tokens and adds the credentials.
  - **Access.**
    - *per model*: a connection can set its own level for each model (`model_access`:
      full, read or none). A task gets only the connections its model may use, at that model's
      level, and the gateway re-checks the level on every call (`forward_info(..., model=)`),
      refusing a connection switched off for the task's model.
    - *read*: `tools/list` keeps only read-only tools (the server's `readOnlyHint`, else
      the tool name), and other `tools/call` is refused before it leaves the host. Only
      `initialize`, `ping`, notifications, `tools/list` and those tool calls get through; a call
      made before the tool list was seen is refused, and a batch with a refused call is answered
      whole (audit 2026-12-11, A1, A7, A8).
    - *full*: everything passes, and the agent is told to act only when the person's own
      message clearly asks.
  - **Public internet only.** Every request the host makes for a connection (probe,
    discovery, registration, tokens, the gateway's forwarding) must be `https` to a global
    address. The host resolves the name itself and pins the connection to the checked
    address, so a later lookup cannot point it elsewhere, and it re-checks redirects. The
    host's own services, the LAN, link-local addresses and the tailnet are refused, even by
    name.
  - **Not protected.**
    - Whoever holds the connecting key can use its connections through tasks.
    - With full access, a prompt-injected agent could act on the account. The agent rules
      say not to, and that is the only defence.
    - The host sees credentials in memory while a task uses them.
    - What the agent reads from a server can end up in its answer and files, which are
      sealed to the same key.
* **The server itself keeps nothing else.** No task text, keys, tokens or
  client list on disk. Its log (`~/.local_ai/logs/tasks-mcp.log`) holds the path,
  status, timing, task id, model, counts, and an 8-hex-digit tag derived from a
  SHA-256 hash of the key. It never holds text, keys or tokens.
* **Two ways to sign in.** (1) The header `Authorization: Bearer <key>`, as
  for chat. (2) OAuth 2.1, for clients that cannot send a header (claude.ai
  and Claude Desktop custom connectors). With OAuth, the person types their key
  into the host's sign-in page (`/tasks/oauth/authorize`, served from this
  host, with framing blocked). The app then receives tokens, not the key.
* **What an OAuth token is.** Client ids, authorization codes, access tokens
  (24 h) and refresh tokens (90 days) are JSON sealed with AES-256-GCM under a
  key derived from `~/.local_ai/tasks-mcp.secret` (32 random bytes, mode 0600,
  made on first start). Each kind has its own associated data, so a code
  cannot be used as a token. A token holds the person's router key in
  encrypted form. The app that stores it (for claude.ai, Anthropic's servers)
  cannot read the key, but the host can. So **someone holding a token and the
  host's secret file has the key**. A token alone works only on the task
  server, for 24 hours (refresh: 90 days).
* **PKCE is mandatory** (S256 only). Codes live 10 minutes and are
  single-use. Refresh tokens are tied to the app they were issued to. Apps that
  registered with a client secret must present it. Redirect addresses must be
  `https`, loopback `http`, or an app's own URL scheme, and they must match
  the registration exactly (any port on loopback, per RFC 8252). Wrong keys
  on the sign-in page are slowed to 1 per second, with at most 10 per address
  per 10 minutes.
* **Revocation.** Every request re-checks the key with the router (cached
  60 s), so `key rm` cuts off a person's header access and all of their
  tokens. Deleting the secret file and restarting the service signs out every
  OAuth connection at once. Header users are not affected.
* **Not protected:** the same as for background chat jobs. Also, a token
  copied out of an app can start tasks as that person until it expires.

## Chat

Ordinary (streaming) chat conversations live on **your** computer; the host receives them with each
request and keeps no transcript or request log with prompt text (the usage log
holds key name, model, token counts and timings only). Three things the model
servers write do contain conversation content:

* the **oMLX prompt cache** (`~/.omlx/cache`), used by the Qwen4 models (most
  traffic). It holds the model's attention state for recent conversation
  prefixes (KV blocks, GDN sidecars, boundary snapshots, vision features),
  derived from the text, so a long conversation is not re-read on every
  message;
* the **MTPLX prefix cache** (`~/.local_ai/session-bank`), used by the Local AI
  engine. It stores the conversation's token ids, which decode back to the
  prompt text. No model has used that engine since Inkling was retired
  (2026-12-22), so nothing new is written there;
* **reply debug files** (`~/.local_ai/metrics/gen/chatcmpl-*.txt`), the text of
  recent answers from the MTPLX engine (none since 2026-12-22).

All three are deleted 48 hours after they were saved (the MTPLX bank: after
last use), hourly, by `local-ai-bank-prune.py` (launchd
`com.anlanglu.local-ai-bank-prune`). oMLX also caps its cache at 1 TB
(`OMLX_SSD_CACHE_MAX_SIZE` in `local-ai-serve.sh`) and deletes the oldest blocks
first when it is full. Deleting while the daemons run is safe: oMLX treats a
missing file as a cache miss. (From 2026-12-04, when the Qwen4 models arrived,
to 2026-12-09 the oMLX cache had only the size cap and kept about 3 days of
conversations, although this document said 48 hours.)

None is sealed with your key, because the model server needs the cache to
resume instantly. The cost of expiring the cache is only speed: the first
message after an entry expires re-reads the conversation (a few seconds, up to
roughly two minutes for a 100,000-token session).

**The website's chat page** (`timeshare-website/chat.html`, luckysourdough.com) is a
chat client in the browser:
- Its conversations are saved in that browser, one record per chat in IndexedDB (database
  `mtplx-chat`; until 2026-12-19 one `localStorage` list), under a SHA-256 tag of the key,
  and never on the host. A browser without IndexedDB keeps the `localStorage` list.
- Since 2026-12-25 the page opens at once with a key this browser has used before, and asks the
  host behind it: the host's last answers (the models the key may use, what the agent may do,
  the names of connected servers) are kept in `localStorage` under the same tag, never the
  key. A key the host refuses signs out within that first answer and removes them; when the
  host can't be reached, the chats kept in the browser can be read.
- The key is kept in the tab's `sessionStorage`, or in `localStorage` if the person
  ticks "Remember me".
- Replies are resumable chats (above: sealed while kept, deleted 15 minutes after the
  page has read them).
- The router answers CORS only for the site's origins (`CORS_ORIGINS`, env
  `LOCAL_AI_CORS_ORIGINS`). Keys are bearer tokens, not cookies, so another site cannot
  make a visitor's browser use theirs.
- Long conversations are summarised by a background chat job the page starts (same
  sealing; the page deletes the job once it has the summary). The summary is then kept
  with the chat in the browser.
- Model output is rendered by a Markdown renderer that escapes everything first. Links
  must be http(s) or mailto. The page's CSP allows scripts from the site only and
  connections to the site and the host only.

## For operators

* `GET /health` on the video and 3D services reports
  `"at_rest_encryption": true` when the library loaded. If it says `false`
  new jobs are **not** sealed; fix the venv (`pip install cryptography`) and
  restart. The venvs used by the launchd jobs each need it.
* Background chat jobs need `cryptography` in the **router's** Python (the
  launchd job runs `/usr/bin/python3`; install with
  `/usr/bin/python3 -m pip install --user cryptography`). The router logs
  `background chat jobs on (kept 48 h after finishing)` at start-up, or `OFF:
  encryption library missing`. `./local-ai-router.sh selftest` runs the job
  tests when the library is present and says so when it is skipped.
* Jobs submitted before this scheme have no `pub` or `finished` stamp. They are
  left alone by the pruner; delete them by hand when you decide to
  (`find <service-out> -maxdepth 1 -mtime +2 -exec rm -rf {} +`).
* Tuning: `RETENTION_H` (48) and `GRACE_S` (3600) in `local_ai_vault.py`.
* A job downloaded by the admin key does not start the 1 h clock; only the
  owner's download does.
