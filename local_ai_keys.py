"""Keys made in the person's own browser: key requests and key replacement.

Until 2026-12-11 every key was made on the host (`local-ai-router.sh key add`) and handed on by
whoever made it, so they had seen it. Now a key can be made where it will be used:

* Request. The chat page makes a key in the person's browser and sends the host only its
  SHA-256 hash, with a name and a note (POST /v1/key-requests, no key needed). An approver (a
  key whose router-keys.json entry has "approver": true; the admin key too) sees the request in
  the chat page and approves or declines it (/v1/key-requests/<id>/approve|decline). Approving
  adds the hash to router-keys.json, which is how every key is stored, so nobody but the person
  ever holds the key. Both screens show a check code derived from the hash: the approver asks the
  person for theirs, so a request made in someone else's name is not approved by mistake. The
  requesting page polls GET /v1/key-requests/<id> with the new key as its bearer (the key is not
  valid yet: the host compares its hash) until it is approved, then signs in.
* Replace. A signed-in key sends a new key (POST /v1/keys/replace): the host swaps the hash in
  place (same name, access and history), seals the key's connected MCP servers to the new key
  (local_ai_connect.rekey), and keeps the old hash, so a device still using the old key is told it
  was replaced (401 key_replaced) and the page can move that device's local data across (GET
  /v1/key?prev=<sha256 of the old key>). The raw new key reaches the host here, as every key does
  on every request; it is not stored.

The public request endpoint is limited: at most MAX_PENDING requests wait at once, a client (the
address Tailscale Funnel names) may send PER_CLIENT_DAY a day, names and notes are short and a
name already in use is refused. A request that is not decided in PENDING_DAYS is dropped, and a
decided one is forgotten KEEP_DECIDED_DAYS later. Names are compared without case, spaces or
punctuation ("Sam." is "sam"), so a request cannot borrow a lookalike of a key's name, and the
names the usage page merges into someone else (MERGED_NAMES) are never handed out again. If
router-keys.json cannot be read, nothing that would save it runs (it would be saved empty). Requests live in ~/.local_ai/key-requests.json
(mode 0600: names, notes, hashes; never a key). Edits to router-keys.json and the requests take a
file lock (the router and `local-ai-router.sh key` both write).
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

CHECK_PREFIX = "mtplx-check:"
NAME_RE = re.compile(r"^[^\x00-\x1f\x7f<>\"\\/`]{1,40}$")
KEY_RE = re.compile(r"^mtr_[A-Za-z0-9_-]{32,64}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^kr_[A-Za-z0-9_-]{8,24}$")
RESERVED = {"admin", "no-auth", "local"}
# Old key names the public usage page (generate_dashboard.py) counts as someone else's: one person,
# several names over time. Never given to a new key. People's names stay out of this public repo:
# the host keeps them in ~/.local_ai/merged-names.json, {"old name": "the name it counts as"}.
MERGED_NAMES_FILE = Path.home() / ".local_ai" / "merged-names.json"


def merged_names() -> dict:
    out = {"test": "admin", "testuser": "admin"}    # the owner's removed test keys
    try:
        d = json.loads(MERGED_NAMES_FILE.read_text())
    except (OSError, ValueError):
        d = None
    if isinstance(d, dict):
        out.update({str(k): str(v) for k, v in d.items() if isinstance(k, str) and isinstance(v, str)})
    return out


MERGED_NAMES = merged_names()           # as the process started; merged_names() reads it again
MAX_PENDING = 20
PER_CLIENT_DAY = 3
PENDING_DAYS = 7
KEEP_DECIDED_DAYS = 7
KEEP_REPLACED = 5                       # old hashes kept per key (for the "replaced" answer)
GRANTABLE = ("unrestricted", "testing", "restricted")
DEFAULT_GRANT = list(GRANTABLE)         # what every key had when requests began


class KeysError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def check_code(h: str) -> str:
    """Twelve hex characters (48 bits) from the key's hash, shown on both screens (the page
    computes the same). Six were too few: a key with someone else's code took a second to find."""
    d = hashlib.sha256((CHECK_PREFIX + h).encode()).hexdigest()[:12].upper()
    return d[:4] + "-" + d[4:8] + "-" + d[8:]


def clean_name(name) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()


def name_ok(name: str) -> bool:
    """1-40 characters, at least one letter or digit, no markup characters and no invisible ones
    (direction marks and the like can make a name look like another)."""
    return bool(NAME_RE.match(name)) and bool(same_name(name)) and not any(
        unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp") for c in name)


def same_name(name: str) -> str:
    """What two names are compared by: letters and digits only, any case or width."""
    return "".join(c for c in unicodedata.normalize("NFKC", str(name)).casefold() if c.isalnum())


NAME_RULE = "a name of 1 to 40 characters with a letter or digit, please (no < > \" / \\ or `)"


def clean_note(note) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(note or "")).strip()[:300]


class Keys:
    def __init__(self, keys_file: Path, requests_file: Path | None = None, rekey=None):
        """rekey(old_key, new_key) -> (written, old): seals a key's connections to its new key
        (local_ai_connect.rekey); None when connections are not available."""
        self.keys_file = Path(keys_file)
        self.requests_file = Path(requests_file or self.keys_file.with_name("key-requests.json"))
        self.lock_file = self.keys_file.with_name("router-keys.lock")
        # names of removed keys: never given to a new key (chat jobs are kept by name, audit J5)
        self.retired_file = self.keys_file.with_name("retired-key-names.json")
        self.rekey = rekey
        self.recent: dict = {}              # client -> times it sent a request (today)
        self.mem = threading.Lock()

    # -- files ---------------------------------------------------------------------------

    @contextmanager
    def locked(self):
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read(self, path: Path, field: str, empty, strict: bool = False):
        """The file's `field`, or `empty` if it is missing. A file that exists but cannot be read
        is `empty` too, unless strict: then it is an error, so nothing saves over it."""
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return empty
        except (OSError, ValueError) as e:
            if strict:
                raise KeysError(500, "%s could not be read (%s): nothing was changed" % (path.name, e),
                                "server_error")
            return empty
        v = data.get(field) if isinstance(data, dict) else None
        if not isinstance(v, type(empty)):
            if strict:
                raise KeysError(500, "%s has no %r list: nothing was changed" % (path.name, field),
                                "server_error")
            return empty
        return v

    def _write(self, path: Path, obj) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    def load_keys(self, strict: bool = False) -> dict:
        return self._read(self.keys_file, "keys", {}, strict)

    def save_keys(self, keys: dict) -> None:
        self._write(self.keys_file, {"keys": keys})

    def load_requests(self, strict: bool = False) -> list:
        """Caller holds the lock. Drops what has expired. strict: a file that exists but cannot be
        read is an error, so a caller that saves never writes over it as if it were empty."""
        t = time.time()
        reqs = [r for r in self._read(self.requests_file, "requests", [], strict)
                if isinstance(r, dict) and r.get("id")
                and (r.get("status") != "pending" or t - r.get("created", 0) < PENDING_DAYS * 86400)
                and (r.get("status") == "pending" or t - r.get("decided", 0) < KEEP_DECIDED_DAYS * 86400)]
        return reqs

    def save_requests(self, reqs: list) -> None:
        self._write(self.requests_file, {"requests": reqs})

    def load_retired(self) -> list:
        return [n for n in self._read(self.retired_file, "names", []) if isinstance(n, str)]

    def retire(self, name: str) -> None:
        """Caller holds the lock (the CLI's `key rm`)."""
        names = self.load_retired()
        if name not in names:
            self._write(self.retired_file, {"names": names + [name]})

    # -- who may do what -------------------------------------------------------------------

    def is_approver(self, name: str) -> bool:
        if name == "admin":
            return True
        meta = self.load_keys().get(name)
        return bool(isinstance(meta, dict) and meta.get("approver") and not meta.get("disabled"))

    def set_approver(self, name: str, on: bool) -> None:
        with self.locked():
            keys = self.load_keys(strict=True)
            if name not in keys:
                raise KeysError(404, "no such key: %s" % name, "not_found")
            if on:
                keys[name]["approver"] = True
            else:
                keys[name].pop("approver", None)
            self.save_keys(keys)

    def replaced_name(self, raw_key: str) -> str:
        """The name of the key this one was replaced by, or ""."""
        if not raw_key:
            return ""
        h = hash_key(raw_key)
        for name, meta in self.load_keys().items():
            if isinstance(meta, dict) and any(hmac.compare_digest(h, str(x)) for x in meta.get("replaced") or []):
                return name
        return ""

    def _taken(self, keys: dict, reqs: list, name: str = "", h: str = "", skip: str = "") -> str:
        """Why a name or hash cannot be used, or ""."""
        if name:
            low = same_name(name)
            if any(low == same_name(n) for n in list(RESERVED) + list(merged_names()) + list(keys)
                   + self.load_retired()):
                return "that name is already used: pick another"
            if any(r["status"] == "pending" and r["id"] != skip and same_name(r["name"]) == low for r in reqs):
                return "someone has already asked for a key with that name: pick another"
        if h:
            for meta in keys.values():
                if isinstance(meta, dict) and (meta.get("hash") == h or h in (meta.get("replaced") or [])):
                    return "that key is already in use"
            if any(r["status"] == "pending" and r["id"] != skip and r["hash"] == h for r in reqs):
                return "that key has already been asked for"
        return ""

    # -- requests ----------------------------------------------------------------------------

    def submit(self, name, note, h, client: str = "") -> dict:
        name, note, h = clean_name(name), clean_note(note), str(h or "").lower()
        if not name_ok(name):
            raise KeysError(400, NAME_RULE)
        if not HASH_RE.match(h):
            raise KeysError(400, "send the SHA-256 of the new key (64 hex characters)")
        t = time.time()
        with self.locked():
            reqs = self.load_requests(strict=True)
            # the same request sent again (its answer was lost on the way): the same answer
            again = next((r for r in reqs if r["status"] == "pending" and r["hash"] == h
                          and r["name"] == name), None)
            if again:
                return {"id": again["id"], "status": "pending", "check": check_code(h), "name": name}
            # checked and counted inside the file lock, which lets one request through at a time
            with self.mem:
                sent = [x for x in self.recent.get(client, []) if x > t - 86400]
            if len(sent) >= PER_CLIENT_DAY:
                raise KeysError(429, "too many requests from here today: try again tomorrow", "rate_limited")
            if sum(1 for r in reqs if r["status"] == "pending") >= MAX_PENDING:
                raise KeysError(429, "too many requests are waiting: try again later", "rate_limited")
            why = self._taken(self.load_keys(strict=True), reqs, name, h)
            if why:
                raise KeysError(409, why, "conflict")
            req = {"id": "kr_" + secrets.token_urlsafe(9), "name": name, "note": note, "hash": h,
                   "created": round(t, 3), "status": "pending"}
            reqs.append(req)
            self.save_requests(reqs)
            with self.mem:
                if len(self.recent) > 10000:
                    self.recent.clear()
                self.recent[client] = sent + [t]
        return {"id": req["id"], "status": "pending", "check": check_code(h), "name": name}

    def _find(self, reqs: list, rid: str) -> dict:
        r = next((r for r in reqs if r["id"] == rid), None) if ID_RE.match(rid or "") else None
        if r is None:
            raise KeysError(404, "no such request (a request is kept 7 days)", "not_found")
        return r

    def status(self, rid: str, raw_key: str) -> dict:
        """For the person who asked: their request's state, proven by the key itself."""
        with self.locked():
            r = self._find(self.load_requests(), rid)
        if not raw_key or not hmac.compare_digest(hash_key(raw_key), r["hash"]):
            raise KeysError(404, "no such request (a request is kept 7 days)", "not_found")
        return {"id": r["id"], "status": r["status"], "name": r.get("final") or r["name"],
                "check": check_code(r["hash"])}

    def withdraw(self, rid: str, raw_key: str) -> None:
        with self.locked():
            reqs = self.load_requests(strict=True)
            r = self._find(reqs, rid)
            if not raw_key or not hmac.compare_digest(hash_key(raw_key), r["hash"]):
                raise KeysError(404, "no such request (a request is kept 7 days)", "not_found")
            if r["status"] == "pending":
                reqs.remove(r)
                self.save_requests(reqs)

    def listing(self) -> list:
        """For approvers: waiting requests first, then the recently decided; no hashes."""
        with self.locked():
            reqs = self.load_requests()
        out = [{"id": r["id"], "name": r["name"], "note": r.get("note", ""), "created": r["created"],
                "status": r["status"], "check": check_code(r["hash"]), "final": r.get("final"),
                "decided": r.get("decided"), "by": r.get("by"), "classes": r.get("classes")}
               for r in reqs]
        # two requests showing the same code: one of them may be someone copying the other's
        for o in out:
            o["same_code"] = sum(1 for x in out if x["check"] == o["check"]) > 1
        out.sort(key=lambda r: (r["status"] != "pending", -(r.get("decided") or r["created"])))
        return out

    def decide(self, rid: str, approve: bool, by: str, name=None, classes=None) -> dict:
        with self.locked():
            reqs = self.load_requests(strict=True)
            r = self._find(reqs, rid)
            if r["status"] != "pending":
                raise KeysError(409, "that request was already %s" % r["status"], "conflict")
            if approve:
                final = clean_name(name) or r["name"]
                if not name_ok(final):
                    raise KeysError(400, NAME_RULE)
                if classes is not None and not (isinstance(classes, list)
                                                and all(isinstance(c, str) for c in classes)):
                    raise KeysError(400, "classes is a list of model groups")
                grant = DEFAULT_GRANT if classes is None else [c for c in GRANTABLE if c in classes]
                if not grant:
                    raise KeysError(400, "give the key access to at least one group of models")
                keys = self.load_keys(strict=True)
                why = self._taken(keys, reqs, final, r["hash"], skip=r["id"])
                if why:
                    raise KeysError(409, why, "conflict")
                keys[final] = {"hash": r["hash"], "created": time.strftime("%Y-%m-%d"),
                               "label": ("asked: " + r.get("note", ""))[:80].rstrip(": "),
                               "classes": grant, "requested": r["id"], "approved_by": by}
                self.save_keys(keys)
                r.update(final=final, classes=grant)
            r.update(status="approved" if approve else "declined", decided=round(time.time(), 3), by=by)
            self.save_requests(reqs)
        return {k: r.get(k) for k in ("id", "name", "status", "final", "classes", "by", "decided")}

    # -- replacing a key -----------------------------------------------------------------------

    def replace(self, name: str, old_key: str, new_key: str) -> dict:
        new_key = str(new_key or "")
        if not KEY_RE.match(new_key):
            raise KeysError(400, "the new key must look like mtr_ followed by at least 32 letters, "
                                 "digits, - or _")
        if name in RESERVED:
            raise KeysError(403, "this key cannot be replaced here", "forbidden")
        old_h, new_h = hash_key(old_key), hash_key(new_key)
        with self.locked():
            keys = self.load_keys(strict=True)
            meta = keys.get(name)
            if not isinstance(meta, dict) or not hmac.compare_digest(str(meta.get("hash", "")), old_h):
                raise KeysError(403, "send this request with the key you are replacing", "forbidden")
            why = self._taken(keys, self.load_requests(), h=new_h)
            if why:
                raise KeysError(409, why, "conflict")

            def commit():
                meta["replaced"] = ((meta.get("replaced") or []) + [old_h])[-KEEP_REPLACED:]
                meta["hash"] = new_h
                meta["replaced_at"] = time.strftime("%Y-%m-%d %H:%M")
                self.save_keys(keys)
            # rekey(old, new, commit) seals the connections to the new key, calls commit() while it
            # still holds them (so a token refresh cannot slip in between), then removes the old ones
            res = self.rekey(old_key, new_key, commit) if self.rekey else commit() or {}
        return {"name": name, "connections": len((res or {}).get("moved") or []),
                "not_moved": list((res or {}).get("skipped") or [])}
