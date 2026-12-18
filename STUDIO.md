# Studio

Media tools on the host that run on Apple Silicon with MLX: speech to text (with who-spoke-when), text to
speech, sound effects and music, songs with lyrics, reading text in images and PDFs, describing videos,
and smoothing videos. It is S.'s newer tool set rebuilt for the Mac, served over MCP the way the ComfyUI
kit is. Access: keys whose class allows `studio` (the `restricted` class). Security: `SECURITY.md`,
"Studio".

## Using it

From an agent (OpenCode with the mtplx plugin, Claude Code, …), the MCP server is
`https://<host>/studio/mcp` with `Authorization: Bearer <your mtplx key>`.

| Tool | What it does | Typical time |
|---|---|---|
| `transcribe` | Speech to text from audio or video: text, SRT and JSON with timestamps. `speakers: true` labels who speaks when. `language` picks the engine (Parakeet for European languages, Whisper for the rest); give it for non-European speech with speakers. | 2-12 s for a few minutes |
| `speak` | Text to speech, WAV + MP3. `voice` describes a voice in words; `reference_audio` (+ `reference_text`) copies a voice from a short recording. | 2-15 s |
| `make_sound` | `kind`: effect (default), music (instrumental) or soundscape. Up to 120 s. | ~1-2 s |
| `make_music` | A song from a style description, with `lyrics` (section tags like `[Verse]` on their own lines) or instrumental. 10-240 s. | ~30 s for 30 s |
| `read_text` | Text in an image or PDF, as Markdown. `engine`: vision (Apple's, instant, plain text) or paddle (tables, formulas, layout). | <1-3 s a page |
| `look_at_video` | What happens and what is said in a video, or the answer to `question`. | ~30 s |
| `smooth_video` | 2x or 4x the frame rate with in-between frames; the sound is kept. | ~10-25 s for 12 s of 720p |
| `get_job`, `cancel_job`, `list_jobs`, `fetch_output` | Jobs that take longer than the wait return an id. | |

Files go in as handles: `POST /studio/v1/uploads?name=<file>` (Bearer, raw bytes) returns
`upload:<id>/<file>`; a finished job's file is `job:<id>/<file>`; small files can be `data:` URLs.
Results are downloaded from `GET /studio/v1/jobs/<id>/files/<file>` with your key, or come back inline
from `fetch_output` (audio and images up to 8 MB). Everything is deleted 48 hours after it finishes, or
1 hour after you download it.

## How it runs

- `mtplx-studio.py serve` (launchd `com.anlanglu.mtplx-studio`, `/usr/bin/python3`, port 8204; funnel
  `/studio` → `127.0.0.1:8204`). One worker runs jobs in order. Logs: `~/.mtplx/logs/studio.log`; one line
  per finished job in `~/.mtplx/logs/studio-usage.jsonl`.
- Each engine step runs as `<venv>/bin/python mtplx_studio_engine.py <step> <job dir>` and holds a router
  memory lease ("studio") only for that step. Leases (GB): transcribe 7, speakers 8, speak 12, make_sound
  12, make_music 30, read_text 5, frames 7, interpolate 12 (the `STEPS` table; measured 2026-12-14, never
  lower one on a single measurement). Studio does not take the MLX generation lock.
- `look_at_video` sends 8 frames (ffmpeg) and the transcript to qwen48 through the router with the
  caller's key.
- Everything lives under `~/.mtplx/studio` on the host:

| Path | What |
|---|---|
| `.venv` | Python 3.12: mlx 0.32.5, mlx-audio 0.6.10, mlx-vlm 0.8.4, parakeet-mlx 0.8.1, pyobjc Vision/Quartz, rife-mlx 0.1.0 (from `rife-mlx-src`, reviewed copy of xocialize/rife-mlx at 764b89b) |
| `.venv-pyannote` | pyannote.audio 4.2.0, torch 2.15 (MPS) |
| `.venv-ace` | ACE-Step 1.5 (`ace-step-src`, official repo at 2e59c9d), MLX backend |
| `models/` | parakeet-tdt-0.6b-v3, whisper-large-v3-turbo-asr-fp16/-4bit, Qwen3-TTS 1.7B VoiceDesign 8-bit and 0.6B Base 8-bit, stable-audio-3 small-sfx / small-music / medium, PaddleOCR-VL-1.6-4bit, RIFE-4.25, MOSS-Transcribe-Diarize (fallback, not wired), speaker-diarization-community-1, Ace-Step1.5 |
| `snapfetch.py` | Fast model fetcher (parallel range requests over the fastest CDN addresses; the HF CDN gives ~1-4 MB/s per connection here) |
| `studio_bench.py`, `diar_bench.py`, `ace_bench.py`, `rife_bench.py`, `lookvid.py` | The phase-1 measurements |

## Checking it

- `/usr/bin/python3 mtplx-studio.py selftest`: fake engines and router, temp dirs (41 checks: sign-in,
  ownership, sealing, uploads and handles, downloads, failures, cancel, queue, look_at_video, prune).
- A test instance without launchd or the funnel: `STUDIO_PORT=8214 STUDIO_JOBS_DIR=… STUDIO_USAGE_LOG=…
  /usr/bin/python3 mtplx-studio.py serve`, then `~/.mtplx/studio/svc/studio_e2e.py` calls every tool on
  the real engines with the admin key.

## Known limits

- Speaker labels are best with Parakeet's word timings; Whisper's (other languages) are rougher.
- Apple Vision reads tables column by column; use `engine: paddle` for tables.
- `speak` memory (fixed 2026-12-18): the engine caps MLX's buffer cache at 1 GB and decodes the audio one
  24 s chunk at a time (`TTS_RUN` in `mtplx_studio_engine.py`, a patch of mlx-audio 0.6.10's
  `chunked_decode`: check it after an upgrade). Before, MLX kept every freed buffer and mlx-audio
  evaluated all chunks together: a 26 s line peaked at 18-20 GB and a 5,000-character text at 75 GB
  (described voice) and 97 GB (plain voice), all under a 20 GB lease. Now every case peaks at 7.3-9.4 GB
  (lease 12), and runs as fast or faster. Measured with `~/.mtplx/studio/tts_mem.py` (the cap alone) and
  `tts_mem3.py` (the engine itself, each result transcribed back with Parakeet: 7-8% word errors on short
  lines as before; a single 5,000-character paragraph comes out at ~20% with or without the fix).
- A reference voice uses its first 30 s. Without a transcript (or with the transcript of a longer
  recording) the local Whisper copy transcribes the part used; before, mlx-audio's default was a Hub id,
  which can't be fetched offline, so a reference without its text failed.
- Not built yet: keeping an engine loaded between back-to-back jobs, Foley sound for videos (licence:
  no EU/UK/South Korea), MiniMax Music 3 (licence: safeguards for hosted use), a photo-library index (that
  belongs on each person's home base, not the shared host).
