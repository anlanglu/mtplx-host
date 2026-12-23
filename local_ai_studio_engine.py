#!/usr/bin/env python3
"""Studio engine runner: one job step, run inside the engine's own venv by local-ai-studio.py.

    <venv>/bin/python local_ai_studio_engine.py STEP JOB_DIR

Reads JOB_DIR/work/params.json (plain only while the job runs; the service seals the folder when it
finishes), reads inputs from JOB_DIR/work/in/, writes results to JOB_DIR/out/ and a summary to
JOB_DIR/work/STEP.json. Models are local copies under ~/.local_ai/studio/models (HF_HUB_OFFLINE=1: nothing
is downloaded while a job runs). Steps and engines (STUDIO_PLAN.md has the measurements):

  transcribe   Parakeet TDT 0.6B v3 (25 European languages) or Whisper large-v3-turbo (99), mlx-audio
  speakers     pyannote speaker-diarization-community-1 on MPS (the .venv-pyannote venv)
  speak        Qwen3-TTS: 1.7B VoiceDesign for a described voice, 0.6B Base otherwise (and for a
               reference voice), mlx-audio
  make_sound   Stable Audio 3 small-SFX / small-music / medium, mlx-audio
  make_music   ACE-Step 1.5 turbo with its 1.7B planner, MLX (the .venv-ace venv)
  read_text    Apple Vision text recognition, or PaddleOCR-VL 1.6 (mlx-vlm) for tables and formulas
  frames       a video's frames (ffmpeg) + its transcript, for look_at_video
  interpolate  RIFE 4.25 in MLX (rife-mlx, reviewed copy)

Every audio result is limited to -1 dBFS peaks and also written as MP3.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ST = Path(os.environ.get("STUDIO_HOME", str(Path.home() / ".local_ai" / "studio")))
MODELS = ST / "models"
FF = os.environ.get("STUDIO_FFMPEG", "/opt/homebrew/bin/ffmpeg")
FFPROBE = os.environ.get("STUDIO_FFPROBE", "/opt/homebrew/bin/ffprobe")
PY = sys.executable

# Parakeet v3's languages; anything else (or no language given) goes to Whisper
PARAKEET_LANGS = {"bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de", "el", "hu", "it", "lv", "lt",
                  "mt", "pl", "pt", "ro", "sk", "sl", "es", "sv", "ru", "uk"}
SOUND_MODELS = {"effect": "stable-audio-3-small-sfx", "music": "stable-audio-3-small-music",
                "soundscape": "stable-audio-3-medium"}
# Qwen3-TTS's languages (its config's codec_language_id) by code; anything else is "auto". mlx-audio's
# command line defaults to "en", which read Chinese text as English sounds (2026-12-18: Whisper heard
# "Ok, next telefon É" for a Chinese line); "auto" got Chinese, English and mixed lines word for word.
TTS_LANGS = {"zh": "chinese", "en": "english", "fr": "french", "de": "german", "it": "italian",
             "ja": "japanese", "ko": "korean", "pt": "portuguese", "ru": "russian", "es": "spanish"}


def tts_lang(lang) -> str:
    """A language code or name -> the name Qwen3-TTS takes, else "auto" (it works out the language)."""
    l = str(lang or "").strip().lower()
    if l in TTS_LANGS.values():
        return l
    return TTS_LANGS.get(l.split("-")[0].split("_")[0], "auto")


class StepError(Exception):
    pass


def run(argv, timeout=1800, name=None):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-6:]
        name = name or (Path(argv[0]).name if argv[0] != PY else argv[2])
        raise StepError("%s failed: %s" % (name, " | ".join(tail)[-600:]))
    return p.stdout


# Qwen3-TTS runs through mlx-audio's own command line with two memory fixes (2026-12-18, measured with
# ~/.local_ai/studio/tts_mem.py and tts_mem3.py; STUDIO.md, "Known limits"):
# - MLX's buffer cache is capped. Uncapped, MLX keeps freed buffers for reuse: a 26 s line peaked at
#   18-20 GB with 7-8 GB in use.
# - The audio decoder evaluates one 300-token chunk (24 s) at a time. mlx-audio's chunked_decode builds every
#   chunk lazily and evaluates them together, so a 5,000-character text (~6 minutes of speech) had 20 GB in
#   use and peaked at 75 GB (97 GB with the plain voice). Same chunks, same left context, so the audio is
#   the same.
# With both, every case peaked at 7.3-9.4 GB; the lease in local-ai-studio.py STEPS is 12. Check the patch
# after upgrading mlx-audio (the assert stops a run if chunked_decode is gone).
TTS_CACHE_BYTES = 1 << 30
REF_MAX_S = 30                  # a reference voice: the first 30 s (the tool asks for 3-20 s)
TTS_RUN = ("import sys, runpy, mlx.core as mx\n"
           "mx.set_cache_limit(int(sys.argv[1]))\n"
           "from mlx_audio.tts.models.qwen3_tts import speech_tokenizer as st\n"
           "def chunked_decode(self, codes, chunk_size=300, left_context_size=25):\n"
           "    wavs, start = [], 0\n"
           "    while start < codes.shape[-1]:\n"
           "        end = min(start + chunk_size, codes.shape[-1])\n"
           "        ctx = left_context_size if start - left_context_size > 0 else start\n"
           "        w = self(codes[..., start - ctx:end])[..., ctx * self.total_upsample:]\n"
           "        mx.eval(w)\n"
           "        wavs.append(w)\n"
           "        start = end\n"
           "    return mx.concatenate(wavs, axis=-1)\n"
           "assert hasattr(st.Qwen3TTSSpeechTokenizerDecoder, 'chunked_decode'), 'mlx-audio changed: check the patch'\n"
           "st.Qwen3TTSSpeechTokenizerDecoder.chunked_decode = chunked_decode\n"
           "sys.argv = ['mlx_audio.tts.generate'] + sys.argv[2:]\n"
           "runpy.run_module('mlx_audio.tts.generate', run_name='__main__', alter_sys=True)\n")


def seconds(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip()
    try:
        return round(float(out), 2)
    except ValueError:
        return None


def finish_audio(raw: Path, out_dir: Path, stem: str) -> list:
    """-1 dBFS peak limit, then WAV (48 kHz for music/sound, as made for speech) and MP3."""
    wav, mp3 = out_dir / (stem + ".wav"), out_dir / (stem + ".mp3")
    run([FF, "-y", "-loglevel", "error", "-i", str(raw), "-af", "alimiter=limit=0.891:level=false", str(wav)])
    run([FF, "-y", "-loglevel", "error", "-i", str(wav), "-c:a", "libmp3lame", "-q:a", "2", str(mp3)])
    raw.unlink(missing_ok=True)
    return [wav.name, mp3.name]


def to_wav16k(src: Path, dst: Path, limit_s=None) -> Path:
    run([FF, "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ar", "16000", "-ac", "1"]
        + (["-t", str(limit_s)] if limit_s else []) + [str(dst)])
    return dst


def srt_time(t):
    ms = int(round(float(t) * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


# --------------------------------------------------------------------------- steps

def step_transcribe(p, job, work, out):
    src = work / "in" / p["audio"]
    wav = to_wav16k(src, work / "audio16k.wav", p.get("max_s"))      # max_s: the chat page's voice limit
    lang = (p.get("language") or "").lower()[:5] or None
    # Speaker labels need good word timings: Parakeet's are far better than Whisper's (14-turn test
    # 2026-12-14: Parakeet got the first 8 turns exactly, Whisper merged them into 7 segments), so with
    # speakers and no language Parakeet is used; other languages must be named (they go to Whisper).
    model = p.get("model") or ("parakeet" if lang in PARAKEET_LANGS or (lang is None and p.get("speakers"))
                               else "whisper")
    path = MODELS / ("parakeet-tdt-0.6b-v3" if model == "parakeet" else "whisper-large-v3-turbo-asr-fp16")
    argv = [PY, "-m", "mlx_audio.stt.generate", "--model", str(path), "--audio", str(wav),
            "--output-path", str(work / "stt"), "--format", "json"]
    gen = {}
    if model == "whisper":
        if lang:
            argv += ["--language", lang]
        else:
            # the command's own --language default is "en", which made Whisper write Chinese speech as
            # made-up English (2026-12-18); None (passed in --gen-kwargs, applied last) lets it detect it
            gen["language"] = None
        if p.get("speakers"):
            gen["word_timestamps"] = True
    if gen:
        argv += ["--gen-kwargs", json.dumps(gen)]
    run(argv)
    raw = json.loads(next(iter(sorted(work.glob("stt*.json")))).read_text())
    chunks = raw.get("sentences") or raw.get("segments") or []
    segs = [{"start": round(float(s.get("start") or 0), 2), "end": round(float(s.get("end") or 0), 2),
             "text": str(s.get("text") or "").strip()} for s in chunks]
    res = {"model": model, "language": lang, "text": str(raw.get("text") or "").strip(), "segments": segs,
           "audio_s": seconds(wav)}
    if p.get("speakers"):
        res["words"] = words_of(chunks)
    return res


def words_of(chunks) -> list:
    """Word timings for speaker labels: Whisper's words, or Parakeet's sub-word tokens joined into words
    (a token starting with a space starts a new word). Each word keeps its leading space."""
    words = []
    for c in chunks:
        if c.get("words"):
            for w in c["words"]:
                words.append({"text": str(w.get("word") or w.get("text") or ""), "start": float(w.get("start") or 0),
                              "end": float(w.get("end") or 0)})
        elif c.get("tokens"):
            for t in c["tokens"]:
                txt = str(t.get("text") or "")
                if words and not txt.startswith(" ") and words[-1]["end"] >= float(t.get("start") or 0) - 0.3:
                    words[-1]["text"] += txt
                    words[-1]["end"] = float(t.get("end") or words[-1]["end"])
                else:
                    words.append({"text": txt if txt.startswith(" ") else " " + txt,
                                  "start": float(t.get("start") or 0), "end": float(t.get("end") or 0)})
    return words


def step_speakers(p, job, work, out):
    import torch
    from pyannote.audio import Pipeline
    # a local copy (fetched once at setup with the host's HF token; the licence is accepted), so a job
    # never needs the token
    pipe = Pipeline.from_pretrained(str(MODELS / "speaker-diarization-community-1"))
    pipe.to(torch.device("mps"))
    kw = {}
    n = p.get("speakers")
    if type(n) is int and n > 1:            # a count only when one was given (true is not "1 speaker")
        kw["num_speakers"] = n
    res = pipe(str(work / "audio16k.wav"), **kw)
    ann = getattr(res, "speaker_diarization", res)
    return {"turns": [{"start": round(t.start, 2), "end": round(t.end, 2), "speaker": s}
                      for t, _, s in ann.itertracks(yield_label=True)]}


def step_speak(p, job, work, out):
    text = str(p["text"])
    ref = p.get("reference_audio")
    if p.get("voice") and not ref:
        model, extra = "Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit", ["--instruct", str(p["voice"])]
    else:
        model, extra = "Qwen3-TTS-12Hz-0.6B-Base-8bit", []
        if ref:
            # the model takes the whole reference as its prompt: only its first REF_MAX_S are used, and a
            # transcript of a longer recording no longer matches, so then Whisper transcribes the part used
            src = work / "in" / ref
            whole = (seconds(src) or 0) <= REF_MAX_S
            extra = ["--ref_audio", str(to_wav16k(src, work / "ref.wav", REF_MAX_S))]
            if p.get("reference_text") and whole:
                extra += ["--ref_text", str(p["reference_text"])]
            else:
                # mlx-audio transcribes the reference itself; its default is a Hub id, which can't be
                # fetched with HF_HUB_OFFLINE (a reference voice without its text used to fail): use our copy
                extra += ["--stt_model", str(MODELS / "whisper-large-v3-turbo-asr-fp16")]
    extra += ["--lang_code", tts_lang(p.get("language"))]
    tts = work / "tts"
    run([PY, "-c", TTS_RUN, str(TTS_CACHE_BYTES), "--model", str(MODELS / model), "--text", text,
         "--output_path", str(tts), "--file_prefix", "speech", "--join_audio"] + extra, name="mlx_audio.tts.generate")
    raw = next(iter(sorted(tts.rglob("*.wav"))), None)
    if raw is None:
        raise StepError("the speech model wrote no audio")
    files = finish_audio(raw, out, "speech")
    return {"model": model, "files": files, "audio_s": seconds(out / files[0])}


def step_make_sound(p, job, work, out):
    kind = p.get("kind") or "effect"
    model = SOUND_MODELS[kind]
    raw = work / "sound-raw.wav"
    argv = [PY, "-m", "mlx_audio.music.generate", "--model", str(MODELS / model), "--caption", str(p["prompt"]),
            "--duration", str(p["seconds"]), "--output", str(raw)]
    if p.get("seed") is not None:
        argv += ["--seed", str(int(p["seed"]))]
    run(argv)
    files = finish_audio(raw, out, kind)
    return {"model": model, "files": files, "audio_s": seconds(out / files[0])}


def step_make_music(p, job, work, out):
    src = ST / "ace-step-src"
    os.environ.setdefault("ACESTEP_LM_BACKEND", "mlx")
    os.environ["ACESTEP_CHECKPOINTS_DIR"] = str(MODELS / "Ace-Step1.5")
    sys.path.insert(0, str(src))
    os.chdir(src)
    from acestep.handler import AceStepHandler
    from acestep.llm_inference import LLMHandler
    from acestep.inference import GenerationParams, GenerationConfig, generate_music
    dit = AceStepHandler()
    status, ok = dit.initialize_service(project_root=str(src), config_path="acestep-v15-turbo", device="mps",
                                        use_mlx_dit=True)
    if not ok:
        raise StepError("the music model did not load: %s" % str(status)[:300])
    llm = LLMHandler()
    llm.initialize(checkpoint_dir=str(MODELS / "Ace-Step1.5"), lm_model_path="acestep-5Hz-lm-1.7B",
                   backend="mlx", device="mps")
    kw = {"caption": str(p["prompt"]), "lyrics": str(p.get("lyrics") or "[Instrumental]"),
          "duration": int(p["seconds"])}
    if p.get("seed") is not None:
        kw["seed"] = int(p["seed"])
    res = generate_music(dit, llm, GenerationParams(**kw), GenerationConfig(batch_size=1, audio_format="wav"),
                         save_dir=str(work / "ace"))
    if not res.success:
        raise StepError("the music model failed: %s" % str(res.error)[:300])
    raw = Path(next(a["path"] for a in res.audios if a.get("path")))
    files = finish_audio(raw, out, "music")
    return {"model": "ACE-Step 1.5 turbo", "files": files, "audio_s": seconds(out / files[0])}


def _pdf_pages(pdf: Path, work: Path, limit: int) -> list:
    """Render a PDF's pages to PNG at 200 dpi with Quartz (no extra packages)."""
    import Quartz
    from Foundation import NSURL
    doc = Quartz.CGPDFDocumentCreateWithURL(NSURL.fileURLWithPath_(str(pdf)))
    if doc is None:
        raise StepError("that file is not a readable PDF")
    pages = []
    for i in range(1, min(Quartz.CGPDFDocumentGetNumberOfPages(doc), limit) + 1):
        page = Quartz.CGPDFDocumentGetPage(doc, i)
        box = Quartz.CGPDFPageGetBoxRect(page, Quartz.kCGPDFMediaBox)
        scale = 200 / 72.0
        w, h = int(box.size.width * scale), int(box.size.height * scale)
        ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
                                           Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
        Quartz.CGContextScaleCTM(ctx, scale, scale)
        Quartz.CGContextDrawPDFPage(ctx, page)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        dest = work / ("page-%03d.png" % i)
        d = Quartz.CGImageDestinationCreateWithURL(NSURL.fileURLWithPath_(str(dest)), "public.png", 1, None)
        Quartz.CGImageDestinationAddImage(d, img, None)
        Quartz.CGImageDestinationFinalize(d)
        pages.append(dest)
    return pages


def _vision_text(img: Path) -> str:
    import Vision
    from Foundation import NSURL
    h = Vision.VNImageRequestHandler.alloc().initWithURL_options_(NSURL.fileURLWithPath_(str(img)), None)
    rq = Vision.VNRecognizeTextRequest.alloc().init()
    rq.setRecognitionLevel_(0)
    rq.setUsesLanguageCorrection_(True)
    rq.setAutomaticallyDetectsLanguage_(True)
    h.performRequests_error_([rq], None)
    return "\n".join(o.topCandidates_(1)[0].string() for o in (rq.results() or []))


def _paddle_text(img: Path) -> str:
    raw = run([PY, "-m", "mlx_vlm.generate", "--model", str(MODELS / "PaddleOCR-VL-1.6-4bit"), "--image", str(img),
               "--prompt", "OCR:", "--max-tokens", "4000", "--temperature", "0"])
    lines = raw.splitlines()
    marks = [i for i, l in enumerate(lines) if l.startswith("==========")]
    if len(marks) >= 2:                          # the CLI frames the answer with ===== lines
        lines = lines[marks[0] + 1:marks[-1]]
    return "\n".join(l for l in lines if not l.startswith(("Files:", "Prompt:", "<|"))).strip()


def step_read_text(p, job, work, out):
    src = work / "in" / p["file"]
    pages = _pdf_pages(src, work, int(p.get("max_pages") or 30)) if src.suffix.lower() == ".pdf" else [src]
    engine = p.get("engine") or "auto"
    texts = []
    for i, pg in enumerate(pages, 1):
        e = engine if engine != "auto" else "vision"
        t = _vision_text(pg) if e == "vision" else _paddle_text(pg)
        texts.append(("## Page %d\n\n" % i if len(pages) > 1 else "") + t)
    text = "\n\n".join(texts)
    (out / "text.md").write_text(text)
    return {"engine": engine if engine != "auto" else "vision", "pages": len(pages), "text": text,
            "files": ["text.md"]}


def step_frames(p, job, work, out):
    src = work / "in" / p["video"]
    dur = seconds(src) or 0.0
    n = max(1, min(int(p.get("frames") or 8), 16))
    shots = []
    for k in range(n):
        t = (k + 0.5) * dur / n if dur else 0.0
        dest = work / ("frame-%02d.jpg" % k)
        run([FF, "-y", "-loglevel", "error", "-ss", "%.2f" % t, "-i", str(src), "-frames:v", "1",
             "-vf", "scale='min(768,iw)':-2", str(dest)])
        if dest.exists():
            shots.append({"t": round(t, 1), "file": dest.name})
    transcript = {"text": "", "segments": []}
    has_audio = "audio" in subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type", "-of",
                                           "csv=p=0", str(src)], capture_output=True, text=True).stdout
    if has_audio:
        transcript = step_transcribe({"audio": p["video"], "language": p.get("language")}, job, work, out)
    return {"duration_s": dur, "frames": shots, "transcript": transcript.get("text", ""),
            "segments": transcript.get("segments", [])}


def step_interpolate(p, job, work, out):
    from rife_mlx.utils.weights import build_model
    from rife_mlx.pipeline_mlx import interpolate_sequence
    from rife_mlx.video import read_frames, write_video
    src = work / "in" / p["video"]
    model = build_model("4.25", weights_dir=str(MODELS / "RIFE-4.25"))
    frames, fps = read_frames(str(src))
    if len(frames) > 2400:
        raise StepError("that video has %d frames; the limit is 2400 (100 s at 24 fps)" % len(frames))
    mult = int(p.get("factor") or 2)
    res = interpolate_sequence(model, frames, multi=mult)
    dest = out / "smooth.mp4"
    write_video(str(dest), res, fps * mult, audio_from=str(src))
    return {"files": [dest.name], "fps": fps * mult, "frames": len(res)}


STEPS = {"transcribe": step_transcribe, "speakers": step_speakers, "speak": step_speak,
         "make_sound": step_make_sound, "make_music": step_make_music, "read_text": step_read_text,
         "frames": step_frames, "interpolate": step_interpolate}


def main():
    step, job_dir = sys.argv[1], Path(sys.argv[2])
    work, out = job_dir / "work", job_dir / "out"
    out.mkdir(parents=True, exist_ok=True)
    params = json.loads((work / "params.json").read_text())
    t = time.time()
    try:
        res = STEPS[step](params, json.loads((job_dir / "job.json").read_text()), work, out)
        res["step_s"] = round(time.time() - t, 2)
        (work / (step + ".json")).write_text(json.dumps(res, ensure_ascii=False))
    except StepError as e:
        (work / (step + ".json")).write_text(json.dumps({"error": str(e)}))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
