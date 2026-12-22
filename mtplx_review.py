"""Vision review: one chat turn on a host vision model, looking at an image someone made.

Used by the ComfyUI kit wrapper (MCP tool review_image, mtplx_comfy_secure.py). Until
2026-12-19 the image service (POST /image/v1/review, the client plugin's own review_image)
shared it; that service is retired. Stdlib only, so any of the host's Pythons can import it.

The caller's own chat model may be text-only, so a review runs on one of the host's vision
models, reached on the router with the host admin key and credited to the caller with
x-mtplx-on-behalf-of (the router honours that header only from the admin key). The caller
gates reviews by its own capability class (comfy). Nothing is written to disk: the reply
is kept in memory for REVIEW_CACHE_S so an identical repeat is answered at once.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

log = logging.getLogger("mtplx-review")

ROUTER_URL = "http://127.0.0.1:8100"
# Vision models a review may use. Each passed the vision check on this host (colours of two
# halves, reading "HOTEL 42", a small yellow circle; benchmark/vision_check.py): qwen4ou8 on
# 2026-12-06, qwen48 through the router on 2026-12-14, gemma4u through the router on 2026-12-16,
# gemma4 (Gemma 4 31B) through the router on 2026-12-18.
# qwen48 first: the default chat model since the 6-bit packs were retired (2026-12-14), so it is
# usually already loaded; the Gemmas are used when one is the model loaded, or when asked for by
# name (gemma4 is the slowest: a dense 31B at bf16).
REVIEW_MODELS = (
    ("mtplx-qwen4-35b-a3b-8bit", 69.0),                  # qwen48 (the default chat model)
    ("mtplx-qwen4-35b-a3b-openuncensored-8bit", 68.0),   # qwen4ou8
    ("mtplx-gemma-4-26b-a4b-uncensored", 58.5),          # gemma4u (bf16)
    ("mtplx-gemma-4-31b", 79.5),                         # gemma4 (dense, bf16)
    ("mtplx-muse-glimmer-1.5-30b", 67.5),                # glimmer (dense, bf16, 2026-12-22)
    ("mtplx-muse-glimmer-1.5-30b-openuncensored", 67.5), # glimmerou
    ("mtplx-mistral-5-nano-95b-a7b-openuncensored", 66.5),  # mistral5u (MoE, 2026-12-22)
)
REVIEW_MODEL_ALLOW = tuple(m for m, _ in REVIEW_MODELS)
REVIEW_MODEL_DEFAULT = REVIEW_MODELS[0][0]   # when the router cannot be asked
# When the caller does not name a model: one that is already loaded (no load, no eviction),
# else one that is loading, else the first.
REVIEW_MODEL_PREFERENCE = REVIEW_MODEL_ALLOW
# Identical reviews (same person, image, reference, question and model) asked again within this
# window are answered from memory, and identical ones asked at the same time run once. The
# reply text is kept in memory only, never on disk.
REVIEW_CACHE_S = 600
REVIEW_CACHE_MAX = 64
REVIEW_MAX_IMAGE_BYTES = 16 * 1024 * 1024   # per decoded image
REVIEW_MAX_QUESTION_CHARS = 4000
REVIEW_MAX_TOKENS = 2000                # vision models reason before answering
REVIEW_TIMEOUT_S = 600                  # includes a cold model load and the router queue

REVIEW_RUBRIC_DEFAULT = (
    "Review this AI-generated image for use as a keyframe or preview. "
    "Report concisely: (a) visible artifacts (distorted face, hands or "
    "limbs, warped body, garbled text, broken composition); (b) whether it "
    "is usable as a keyframe. End your reply with exactly this line: "
    "VERDICT: ok|problem <one-line detail>"
)
REVIEW_RUBRIC_WITH_REFERENCE = (
    "Image 1 is a reference; image 2 is an AI-generated result to review. "
    "Report concisely: (a) visible artifacts in image 2 (distorted face, "
    "hands or limbs, warped body, garbled text); (b) how closely image 2's "
    "main subject matches image 1. End your reply with exactly these two "
    "lines: ARTIFACTS: ok|problem <one-line detail>; "
    "LIKENESS: <0-10 integer>"
)


class ReviewError(Exception):
    """A review that cannot be done: status is the HTTP status it would be answered with."""

    def __init__(self, status: int, message: str, kind: str = "bad_request") -> None:
        super().__init__(message)
        self.status, self.kind = status, kind


def pick_model(admin_key: str, router_url: Optional[str] = None) -> str:
    """The review model to use now (see REVIEW_MODEL_PREFERENCE). Falls back to the default
    when the router cannot be asked."""
    router_url = router_url or ROUTER_URL
    try:
        rq = urllib.request.Request(router_url + "/router/status",
                                    headers={"Authorization": f"Bearer {admin_key}"})
        with urllib.request.urlopen(rq, timeout=5) as resp:
            models = json.load(resp).get("models") or {}
    except Exception:  # noqa: BLE001 — router busy or restarting: keep the default
        return REVIEW_MODEL_DEFAULT
    state = {m.get("model_id"): m.get("status") for m in models.values()}
    for wanted in ("ready", "starting"):
        for mid in REVIEW_MODEL_PREFERENCE:
            if state.get(mid) == wanted:
                return mid
    return REVIEW_MODEL_PREFERENCE[0]


def data_url(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif data[:4] == b"RIFF":
        mime = "image/webp"
    else:
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


class _Job:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[dict] = None
        self.error: Optional[ReviewError] = None


_lock = threading.Lock()
_inflight: dict = {}      # cache key -> _Job (running)
_done: dict = {}          # cache key -> (finished at, result)


def _cache_get(key: str) -> Optional[dict]:
    """Under _lock."""
    now = time.time()
    for k in [k for k, (t, _) in _done.items() if now - t > REVIEW_CACHE_S]:
        del _done[k]
    hit = _done.get(key)
    return dict(hit[1]) if hit else None


def _cache_put(key: str, result: dict) -> None:
    """Under _lock."""
    _done[key] = (time.time(), dict(result))
    while len(_done) > REVIEW_CACHE_MAX:
        del _done[min(_done, key=lambda k: _done[k][0])]


def review(who: str, image: bytes, reference: Optional[bytes] = None,
           question: Optional[str] = None, model: Optional[str] = None, *,
           admin_key: str, router_url: Optional[str] = None,
           wait: float = REVIEW_TIMEOUT_S + 30, via: str = "") -> Optional[dict]:
    """Review `image` (and compare it with `reference`) for the key named `who`.

    Returns {"model", "review", "truncated"}, plus "cached": True when the answer is an
    identical request's (an earlier one within REVIEW_CACHE_S, or one running at the same time).
    Returns None when the review is still running after `wait` seconds: it carries on, and the
    same call again joins it. Raises ReviewError for a bad request or a failed review.
    router_url defaults to ROUTER_URL as it is when called (tests point it at a fake).
    """
    router_url = router_url or ROUTER_URL
    for label, data in (("image", image), ("reference", reference)):
        if data is not None and not data:
            raise ReviewError(400, f"the {label} is empty")
        if data is not None and len(data) > REVIEW_MAX_IMAGE_BYTES:
            raise ReviewError(400, f"the {label} is larger than "
                                   f"{REVIEW_MAX_IMAGE_BYTES // 1024 // 1024} MB")
    if question is not None and (not isinstance(question, str) or not question.strip()):
        raise ReviewError(400, "'question' must be a non-empty string when present")
    if isinstance(question, str) and len(question) > REVIEW_MAX_QUESTION_CHARS:
        raise ReviewError(400, f"'question' must be at most {REVIEW_MAX_QUESTION_CHARS} characters")
    model = model or pick_model(admin_key, router_url)
    if model not in REVIEW_MODEL_ALLOW:
        raise ReviewError(400, f"'model' must be one of: {', '.join(REVIEW_MODEL_ALLOW)}")

    rubric = (question.strip() if question
              else REVIEW_RUBRIC_WITH_REFERENCE if reference
              else REVIEW_RUBRIC_DEFAULT)
    content = []
    if reference:
        content.append({"type": "image_url", "image_url": {"url": data_url(reference)}})
    content.append({"type": "text", "text": rubric})
    content.append({"type": "image_url", "image_url": {"url": data_url(image)}})

    # Same person, same images, same question, same model: answer once (see REVIEW_CACHE_S).
    key = hashlib.sha256(b"\0".join([
        who.encode(), model.encode(), rubric.encode(),
        hashlib.sha256(image).digest(),
        hashlib.sha256(reference or b"").digest()])).hexdigest()
    with _lock:
        hit = _cache_get(key)
        job = None if hit else _inflight.get(key)
        joined = job is not None
        if not hit and not joined:
            job = _inflight[key] = _Job()
            threading.Thread(target=_run, name="review", daemon=True,
                             args=(key, job, who, model, content, admin_key, router_url, via)).start()
    if hit:
        log.info("review by %s on %s answered from the last identical review%s",
                 who, model, f" ({via})" if via else "")
        hit["cached"] = True
        return hit
    if not job.event.wait(max(0.0, wait)):
        return None
    if job.error is not None:
        raise job.error
    out = dict(job.result)
    if joined:
        out["cached"] = True
    return out


def _run(key: str, job: _Job, who: str, model: str, content: list, admin_key: str,
         router_url: str, via: str) -> None:
    try:
        job.result = _call(who, model, content, admin_key, router_url, via)
        if not job.result["truncated"]:
            with _lock:
                _cache_put(key, job.result)
    except ReviewError as exc:
        job.error = exc
    except Exception as exc:  # noqa: BLE001 — every waiter gets an answer
        log.exception("review by %s failed", who)
        job.error = ReviewError(502, f"the review failed ({type(exc).__name__})", "router_error")
    finally:
        with _lock:
            _inflight.pop(key, None)
        job.event.set()


def _call(who: str, model: str, content: list, admin_key: str, router_url: str, via: str) -> dict:
    """One review turn on the router (admin key, credited to the caller)."""
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "max_tokens": REVIEW_MAX_TOKENS,
        "messages": [{"role": "user", "content": content}],
    }).encode()
    t0 = time.monotonic()
    try:
        rq = urllib.request.Request(
            router_url + "/v1/chat/completions", data=payload, method="POST",
            headers={"Authorization": f"Bearer {admin_key}", "Content-Type": "application/json",
                     # shown and counted as the person who asked, not as admin
                     "x-mtplx-on-behalf-of": who})
        with urllib.request.urlopen(rq, timeout=REVIEW_TIMEOUT_S) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode()[:300]
        except Exception:  # noqa: BLE001
            pass
        log.warning("review by %s failed: HTTP %s %s", who, exc.code, detail)
        raise ReviewError(502, f"router refused the review turn (HTTP {exc.code}): {detail}",
                          "router_error") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("review by %s failed: router unreachable: %s", who, exc)
        raise ReviewError(502, f"router unreachable for review: {exc}", "router_error") from None

    choice = (out.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    if not text:
        text = ("(the vision model exhausted its token budget before "
                "answering — retry with a shorter/simpler question)")
    log.info("review by %s on %s done in %.1fs%s", who, model, time.monotonic() - t0,
             f" ({via})" if via else "")
    return {"model": model, "review": text, "truncated": choice.get("finish_reason") == "length"}
