"""At-rest protection and lifecycle for video / 3D job folders (and ComfyUI's).

Shared by local-ai-video-service.py, local-ai-3d-service.py and local_ai_comfy_secure.py
(and by local-ai-image-service.py until it was retired on 2026-12-19). The full description for users is SECURITY.md.

Encryption
  Each caller's API key deterministically derives an X25519 key pair
  (HKDF-SHA256 over the key). When a job is SUBMITTED the service stores only
  the public half (``pub`` in job.json). When the job FINISHES (done, failed or
  cancelled) everything sensitive is sealed to that public key with an
  ephemeral-static ECDH + HKDF + AES-256-GCM construction ("ECIES"):

    blob = b"MTXV1" | ephemeral public key (32) | nonce (12) | ciphertext+tag

  The host therefore holds nothing that can decrypt a finished job: opening it
  needs the private half, which only exists while the owner's key is presented
  on a request (the key is sent in the Authorization header as always). The
  admin key cannot open other people's jobs. Router-keys.json stores only
  sha256(key); that hash cannot be turned into the private key.

  What is sealed: the prompt and other request text, uploaded reference /
  source / keyframe / input images, and the generated file. What stays in the
  clear (needed to run queues and the status page): job id, status, owner key
  NAME, timestamps, model, size, seed.

  Not covered: queued and running jobs are plaintext on disk until they
  finish (the worker has to read them), and the host process sees prompts and
  keys in memory while handling requests.

Lifecycle
  A finished job is deleted RETENTION_H hours after it finished, or GRACE_S
  after the owner last downloaded it, whichever comes first.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("local-ai.vault")

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey, X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PublicFormat)
    AVAILABLE = True
except ImportError:  # pragma: no cover - reported loudly by status()
    AVAILABLE = False

MAGIC = b"MTXV1"
SUFFIX = ".sealed"
TERMINAL = ("done", "failed", "cancelled")
SEALED_FIELDS = ("prompt", "negative_prompt", "reference_files",
                 "source_file", "keyframe", "image_file")
RETENTION_H = 48.0          # hard cap after a job finishes
GRACE_S = 3600.0            # after the owner's last download or reuse

_SALT = b"mtplx-vault-v1"


class Denied(Exception):
    """The presented key cannot open this sealed item."""


def status() -> dict:
    return {"at_rest_encryption": AVAILABLE, "scheme": "MTXV1" if AVAILABLE else None}


# -- keys ---------------------------------------------------------------

def _private(raw_key: str):
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=_SALT,
                info=b"x25519 private key").derive(raw_key.encode())
    return X25519PrivateKey.from_private_bytes(seed)


def pub_for(raw_key: str | None) -> str | None:
    """Hex public key for a caller's key, or None (no key / no library)."""
    if not AVAILABLE or not raw_key:
        return None
    return _private(raw_key).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw).hex()


def _aead_key(shared: bytes, eph_pub: bytes, pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + pub,
                info=b"mtplx-vault-v1 aead").derive(shared)


# -- seal / open --------------------------------------------------------

def seal(pub_hex: str, plaintext: bytes, aad: bytes) -> bytes:
    pub = bytes.fromhex(pub_hex)
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(pub))
    nonce = os.urandom(12)
    ct = AESGCM(_aead_key(shared, eph_pub, pub)).encrypt(nonce, plaintext, aad)
    return MAGIC + eph_pub + nonce + ct


def open_blob(raw_key: str, blob: bytes, aad: bytes) -> bytes:
    if not AVAILABLE:
        raise Denied("encryption library missing on the host")
    if blob[:5] != MAGIC or len(blob) < 5 + 32 + 12 + 16:
        raise Denied("not a sealed item")
    priv = _private(raw_key)
    eph_pub, nonce, ct = blob[5:37], blob[37:49], blob[49:]
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared = priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    try:
        return AESGCM(_aead_key(shared, eph_pub, pub)).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise Denied("this item is sealed to a different key") from None


def _aad(job_dir: Path, rel: str) -> bytes:
    return f"{job_dir.name}/{rel}".encode()


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def seal_dir(job_dir: Path, pub_hex: str) -> int:
    """Seal every plaintext file in a job folder; returns how many. A stray *.tmp is a write
    that never finished (the job has, by now): deleted, never left in the clear (audit J3)."""
    n = 0
    if not job_dir.is_dir():
        return 0
    for f in sorted(job_dir.rglob("*")):
        if f.is_file() and f.name.endswith(".tmp"):
            try:
                f.unlink()
            except OSError:
                pass
            continue
        if not f.is_file() or f.name == "job.json" or f.name.endswith(SUFFIX):
            continue
        rel = str(f.relative_to(job_dir))
        try:
            _write_private(f.with_name(f.name + SUFFIX),
                           seal(pub_hex, f.read_bytes(), _aad(job_dir, rel)))
            f.unlink()
            n += 1
        except Exception:
            log.exception("could not seal %s; left in place", f)
    return n


def _sealed_job(job_dir: Path) -> bool:
    try:
        return "sealed_at" in json.loads((job_dir / "job.json").read_text())
    except (OSError, ValueError, TypeError):
        return False


def has_plaintext(job_dir: Path) -> bool:
    return any(f.is_file() and f.name != "job.json"
               and not f.name.endswith((SUFFIX, ".tmp"))
               for f in job_dir.rglob("*")) if job_dir.is_dir() else False


# -- job.json hook ------------------------------------------------------

def on_store(job_dir: Path, data: dict) -> dict:
    """Called by JobStore.store(). Returns the dict to write to disk.

    ``data`` (the caller's copy) only gains ``finished``; sealing happens on
    the returned copy so a worker that keeps using its own dict still has the
    prompt.
    """
    if data.get("status") not in TERMINAL:
        return data
    data.setdefault("finished", time.time())
    pub = data.get("pub")
    if not (AVAILABLE and pub):
        return data
    disk = dict(data)
    if "sealed" not in disk:
        fields = {k: disk.pop(k) for k in SEALED_FIELDS if k in disk}
        if fields:
            disk["sealed"] = base64.b64encode(seal(
                pub, json.dumps(fields, ensure_ascii=False).encode(),
                _aad(job_dir, "job.json"))).decode()
        err = disk.get("error")
        prompt = fields.get("prompt")
        if err and isinstance(prompt, str) and prompt:
            disk["error"] = err.replace(prompt, "[prompt]")
        disk["sealed_at"] = time.time()
    seal_dir(job_dir, pub)
    if drop_plaintext(job_dir) and disk.get("status") == "done":
        disk["status"] = "failed"
        disk["error"] = "the result could not be stored sealed"
    return disk


def drop_plaintext(job_dir: Path) -> int:
    """After seal_dir: a file that could not be sealed is deleted rather than kept in the
    clear (audit J3). Returns how many; the caller should not call the job done then."""
    n = 0
    for f in list(job_dir.rglob("*")) if job_dir.is_dir() else []:
        if f.is_file() and f.name != "job.json" and not f.name.endswith((SUFFIX, ".tmp")):
            n += 1
            try:
                f.unlink()
            except OSError:
                log.error("could not delete unsealed %s", f)
    return n


def read_artifact(job_dir: Path, name: str, raw_key: str):
    """-> (bytes, None) | (None, "missing") | (None, "denied")."""
    plain = job_dir / name
    if plain.is_file():
        # a plain file in a job already sealed is a leftover, not something to hand out without
        # the key (audit J3); before sealing (or without cryptography) it is the result
        if AVAILABLE and _sealed_job(job_dir):
            log.error("refusing a plain %s in sealed job %s", name, job_dir.name)
            return None, "missing"
        return plain.read_bytes(), None
    sealed = job_dir / (name + SUFFIX)
    if not sealed.is_file():
        return None, "missing"
    try:
        return open_blob(raw_key, sealed.read_bytes(), _aad(job_dir, name)), None
    except Denied:
        return None, "denied"


def artifact_exists(job_dir: Path, name: str) -> bool:
    return (job_dir / name).is_file() or (job_dir / (name + SUFFIX)).is_file()


# -- lifecycle ----------------------------------------------------------

def expired(data: dict, now: float, retention_s: float | None = None,
            grace_s: float | None = None) -> bool:
    """True when a FINISHED job should be deleted. Jobs without a
    ``finished`` stamp (made before this scheme) are never expired here."""
    if data.get("status") not in TERMINAL:
        return False
    fin = data.get("finished")
    if fin is None:
        return False
    retention_s = RETENTION_H * 3600 if retention_s is None else retention_s
    grace_s = GRACE_S if grace_s is None else grace_s
    if now - float(fin) > retention_s:
        return True
    dl = data.get("downloaded")
    if dl is not None:
        last = float(data.get("touched", dl))
        if now - last > grace_s:
            return True
    return False


def mark_downloaded(store, job_id: str) -> None:
    """Record a successful delivery; starts the short post-download clock."""
    with store.lock:
        data = store.load(job_id)
        if data is None:
            return
        now = time.time()
        data.setdefault("downloaded", now)
        data["touched"] = now
        store.store(data)
