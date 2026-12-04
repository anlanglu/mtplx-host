# How the host protects your prompts and generated files

This is the scheme for **images, video and 3D** (the job services), plus what
happens to **chat** data. The website's *Privacy* tab says the same thing in
plain language; this file is the technical version. Code: `mtplx_vault.py`.
The whole host is public for anyone to audit: https://github.com/anlanglu/mtplx-host
(installers: https://github.com/anlanglu/mtplx-client, website:
https://github.com/anlanglu/timeshare-website).

## In one paragraph

Your API key never leaves your machine except in the `Authorization` header,
and the host stores only its SHA-256 hash. From your key the host derives a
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
  (they would be deleted within 48 h anyway).

## Chat

Chat conversations live on **your** computer; the host receives them with each
request and keeps no transcript or request log with prompt text (the usage log
holds key name, model, token counts and timings only). Two things the model
server writes do contain conversation content, and both are deleted 48 hours
after last use (hourly, by `mtplx-bank-prune.py`, launchd
`com.anlanglu.mtplx-bank-prune`):

* the **prefix cache** (`~/.mtplx/session-bank`), which lets a long
  conversation avoid being re-read on every message. It stores the
  conversation's token ids, which decode back to the prompt text;
* **reply debug files** (`~/.mtplx/metrics/gen/chatcmpl-*.txt`), the text of
  recent answers.

Neither is sealed with your key, because the model server needs the cache to
resume instantly. The cost of expiring the cache is only speed: the first
message after an entry expires re-reads the conversation (a few seconds, up to
roughly two minutes for a 100,000-token session).

## For operators

* `GET /health` on the image, video and 3D services reports
  `"at_rest_encryption": true` when the library loaded. If it says `false`
  new jobs are **not** sealed; fix the venv (`pip install cryptography`) and
  restart. The three venvs used by the launchd jobs each need it.
* Jobs submitted before this scheme have no `pub` or `finished` stamp. They are
  left alone by the pruner; delete them by hand when you decide to
  (`find <service-out> -maxdepth 1 -mtime +2 -exec rm -rf {} +`).
* Tuning: `RETENTION_H` (48) and `GRACE_S` (3600) in `mtplx_vault.py`.
* A job downloaded by the admin key does not start the 1 h clock; only the
  owner's download does.
