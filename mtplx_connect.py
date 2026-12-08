"""Connected accounts: let the owner's agent tasks use outside MCP servers that need a login
(Robinhood first), without any other key being able to touch them.

How it fits together
  * Owner-only. Only key NAMES listed in ~/.mtplx/connections.json ("allowed_keys") may
    connect an account; for everyone else the feature does not exist. The file is not in
    git: edit it on the host.
  * One connection per key. The host is an OAuth 2.1 client of the outside server: it
    discovers the server's authorization server (RFC 9728 / 8414), registers itself once
    (dynamic client registration, public client, PKCE S256), and sends the person to the
    server's own sign-in page. The server redirects back to
    <public>/tasks/connect/callback, where the host swaps the code for tokens.
  * Tokens are sealed to the connecting key (mtplx_vault: X25519 + AES-256-GCM, the same
    lock as task results) in ~/.mtplx/connections/<provider>.<sha256(key)>.sealed, so only
    a request carrying that key can open them; not other keys, not the admin key. The
    sign-in itself only needs the key's PUBLIC half (taken when the person clicks Connect),
    so the raw key is never kept for the callback.
  * The agent never sees a token. Its OpenCode reaches the account through the task
    gateway (mtplx_agent.py, /connect/<provider>/mcp), which opens the sealed tokens with
    the task owner's key (held in memory for the task), refreshes them when needed, and
    adds the Authorization header on the way out.
  * Loopback sign-in. Some services (Robinhood) only accept partner domains or localhost
    as the return address. For them the host registers http://localhost:<port>/callback:
    after approving, the browser lands on a page that cannot load, the person pastes that
    address into the chat's Settings, and the host finishes the exchange (POST
    /v1/agent/connections/<id>/finish). The one-time code only works with the PKCE verifier
    the host kept, and only for the key that started the sign-in.
  * Read-only, enforced by the gateway: tools/list answers are filtered to read tools
    (READ_ONLY: get_..., list_..., search...) and any other tools/call is refused before it
    leaves the host, so a prompt-injected agent cannot place an order even if it crafts
    its own requests.

Files (all in ~/.mtplx, outside the repos and outside the agent sandbox's reach)
  connections.json                    {"allowed_keys": ["Anlang", ...]}
  connections/<provider>.client.json  the host's client registration (not secret)
  connections/<provider>.<owner>.sealed / .json   tokens (sealed) / when, which key name
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

try:
    import mtplx_vault as vault
except ImportError:  # pragma: no cover
    vault = None

log = logging.getLogger("tasks-connect")

HOME = Path.home()
MT = HOME / ".mtplx"
CONFIG_FILE = Path(os.environ.get("MTPLX_CONNECT_CONFIG", str(MT / "connections.json")))
STORE = Path(os.environ.get("MTPLX_CONNECT_STORE", str(MT / "connections")))
KEYS_FILE = MT / "router-keys.json"
ADMIN_KEY_FILE = MT / "router.key"
PENDING_TTL_S = 900
USER_AGENT = "mtplx-host/1.0 (connected accounts)"

# Outside MCP servers the owner may connect. Read-only is enforced by the gateway.
PROVIDERS = {
    # Robinhood accepts listed partners and "any localhost platform" as return addresses,
    # not other domains (2026-12-07: our https callback got its oauth/error page).
    "robinhood": {"name": "Robinhood", "url": "https://agent.robinhood.com/mcp/trading",
                  "redirect": "http://localhost:53682/callback"},
}
READ_ONLY = re.compile(r"^(get|list|search|lookup|fetch|read|describe|show|find)(_|$)")


def is_read_only(tool: str) -> bool:
    return bool(READ_ONLY.match(str(tool or "")))


def owner_of(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class ConnectError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _http(method: str, url: str, form: Optional[dict] = None, body: Optional[dict] = None,
          headers: Optional[dict] = None, timeout: float = 20) -> tuple:
    """(status, headers, parsed JSON or text) without raising on HTTP errors."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, rh, raw = r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        status, rh, raw = e.code, dict(e.headers), e.read()
    except (OSError, ValueError) as e:
        raise ConnectError(502, f"could not reach {urllib.parse.urlsplit(url).netloc}: {e}")
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = raw.decode("utf-8", "replace")
    return status, rh, parsed


class ConnectService:
    def __init__(self, public_base: str):
        """public_base: the task server's public URL, e.g. https://<host>/tasks."""
        self.callback = public_base.rstrip("/") + "/connect/callback"
        self.lock = threading.Lock()
        self.pending: dict = {}          # state -> {owner, pub, provider, verifier, name, exp}
        self.meta: dict = {}             # provider -> discovered metadata
        self.key_locks: dict = {}
        self._names = (0.0, {})

    # -- who may use it ------------------------------------------------------------

    def key_name(self, key: str) -> str:
        try:
            if key and key == ADMIN_KEY_FILE.read_text().strip():
                return "admin"
        except OSError:
            pass
        try:
            mtime = KEYS_FILE.stat().st_mtime
        except OSError:
            return ""
        if self._names[0] != mtime:
            try:
                d = json.loads(KEYS_FILE.read_text())
                d = d.get("keys", d) if isinstance(d, dict) else {}
                self._names = (mtime, {m.get("hash"): n for n, m in d.items() if isinstance(m, dict)})
            except (OSError, ValueError):
                self._names = (mtime, {})
        return self._names[1].get(hashlib.sha256(key.encode()).hexdigest(), "")

    def allowed(self, key: str) -> bool:
        if vault is None or not getattr(vault, "AVAILABLE", False):
            return False
        try:
            names = json.loads(CONFIG_FILE.read_text()).get("allowed_keys") or []
        except (OSError, ValueError, AttributeError):
            return False
        name = self.key_name(key)
        return bool(name) and name in names

    # -- storage ---------------------------------------------------------------------

    def _paths(self, provider: str, owner: str) -> tuple:
        return STORE / f"{provider}.{owner}.sealed", STORE / f"{provider}.{owner}.json"

    def connected(self, key: str) -> list:
        """Providers this key has connected (and may still use)."""
        if not self.allowed(key):
            return []
        owner = owner_of(key)
        return [p for p in PROVIDERS if self._paths(p, owner)[0].exists()]

    def status(self, key: str) -> dict:
        ok = self.allowed(key)
        owner = owner_of(key)
        out = []
        for pid, p in PROVIDERS.items():
            sealed, meta = self._paths(pid, owner)
            m = {}
            if ok and meta.exists():
                try:
                    m = json.loads(meta.read_text())
                except (OSError, ValueError):
                    m = {}
            out.append({"id": pid, "name": p["name"], "connected": ok and sealed.exists(),
                        "connected_at": m.get("connected_at"),
                        "paste": self.redirect_for(pid) != self.callback})
        return {"allowed": ok, "providers": out if ok else []}

    def _write(self, path: Path, data: bytes) -> None:
        STORE.mkdir(parents=True, exist_ok=True)
        os.chmod(STORE, 0o700)
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def redirect_for(self, provider: str) -> str:
        return PROVIDERS.get(provider, {}).get("redirect") or self.callback

    # -- discovery and registration ----------------------------------------------------

    def discover(self, provider: str) -> dict:
        if provider in self.meta:
            return self.meta[provider]
        p = PROVIDERS.get(provider)
        if not p:
            raise ConnectError(404, "unknown account type")
        url = p["url"]
        st, h, _ = _http("POST", url, body={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                            "params": {"protocolVersion": "2025-06-18",
                                                       "capabilities": {},
                                                       "clientInfo": {"name": "mtplx-host",
                                                                      "version": "1"}}},
                         headers={"Accept": "application/json, text/event-stream"})
        prm_url = ""
        www = h.get("WWW-Authenticate") or h.get("Www-Authenticate") or ""
        m = re.search(r'resource_metadata="([^"]+)"', www)
        if m:
            prm_url = m.group(1)
        u = urllib.parse.urlsplit(url)
        origin = f"{u.scheme}://{u.netloc}"
        candidates = [prm_url] if prm_url else []
        candidates += [origin + "/.well-known/oauth-protected-resource" + u.path,
                       origin + "/.well-known/oauth-protected-resource"]
        prm = None
        for c in candidates:
            st, _, d = _http("GET", c)
            if st == 200 and isinstance(d, dict) and d.get("authorization_servers"):
                prm = d
                break
        if not prm:
            raise ConnectError(502, f"{p['name']} did not publish its sign-in details")
        issuer = prm["authorization_servers"][0].rstrip("/")
        iu = urllib.parse.urlsplit(issuer)
        iorigin, ipath = f"{iu.scheme}://{iu.netloc}", iu.path.rstrip("/")
        asm = None
        for c in ([iorigin + "/.well-known/oauth-authorization-server" + ipath,
                   iorigin + "/.well-known/openid-configuration" + ipath,
                   issuer + "/.well-known/openid-configuration"] if ipath else
                  [iorigin + "/.well-known/oauth-authorization-server",
                   iorigin + "/.well-known/openid-configuration"]):
            st, _, d = _http("GET", c)
            if st == 200 and isinstance(d, dict) and d.get("authorization_endpoint"):
                asm = d
                break
        if not asm:
            raise ConnectError(502, f"{p['name']} did not publish its authorization server")
        meta = {"resource": prm.get("resource") or url, "scopes": prm.get("scopes_supported") or [],
                "authorization_endpoint": asm["authorization_endpoint"],
                "token_endpoint": asm["token_endpoint"],
                "registration_endpoint": asm.get("registration_endpoint"),
                "revocation_endpoint": asm.get("revocation_endpoint")}
        self.meta[provider] = meta
        return meta

    def client(self, provider: str) -> dict:
        path = STORE / f"{provider}.client.json"
        try:
            c = json.loads(path.read_text())
            if c.get("redirect_uri") == self.redirect_for(provider) and c.get("client_id"):
                return c
        except (OSError, ValueError):
            pass
        meta = self.discover(provider)
        if not meta.get("registration_endpoint"):
            raise ConnectError(502, f"{PROVIDERS[provider]['name']} does not let new apps "
                                    "register themselves")
        st, _, d = _http("POST", meta["registration_endpoint"], body={
            "client_name": "mtplx host (connected accounts)",
            "redirect_uris": [self.redirect_for(provider)],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"})
        if st not in (200, 201) or not isinstance(d, dict) or not d.get("client_id"):
            why = d.get("error_description") or d.get("error") if isinstance(d, dict) else str(d)[:200]
            raise ConnectError(502, f"{PROVIDERS[provider]['name']} refused to register this host"
                                    f" (HTTP {st}{': ' + str(why) if why else ''})")
        c = {"client_id": d["client_id"], "client_secret": d.get("client_secret"),
             "redirect_uri": self.redirect_for(provider), "registered": int(time.time())}
        self._write(path, json.dumps(c).encode())
        log.info("registered with %s as %s", provider, c["client_id"][:12])
        return c

    # -- sign-in ---------------------------------------------------------------------

    def start(self, key: str, provider: str) -> str:
        if not self.allowed(key):
            raise ConnectError(403, "connected accounts are not available to this key")
        if provider not in PROVIDERS:
            raise ConnectError(404, "unknown account type")
        meta, c = self.discover(provider), self.client(provider)
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            for s in [s for s, v in self.pending.items() if v["exp"] < now]:
                del self.pending[s]
            self.pending[state] = {"owner": owner_of(key), "pub": vault.pub_for(key),
                                   "provider": provider, "verifier": verifier,
                                   "name": self.key_name(key), "exp": now + PENDING_TTL_S}
        q = {"response_type": "code", "client_id": c["client_id"],
             "redirect_uri": self.redirect_for(provider),
             "code_challenge": b64u(hashlib.sha256(verifier.encode()).digest()),
             "code_challenge_method": "S256", "state": state, "resource": meta["resource"]}
        if meta["scopes"]:
            q["scope"] = " ".join(meta["scopes"])
        sep = "&" if "?" in meta["authorization_endpoint"] else "?"
        return meta["authorization_endpoint"] + sep + urllib.parse.urlencode(q)

    def finish_pasted(self, key: str, provider: str, pasted: str) -> tuple:
        """Loopback sign-in: the address the browser landed on, pasted by the person."""
        if not self.allowed(key):
            raise ConnectError(403, "connected accounts are not available to this key")
        text = (pasted or "").strip()
        query = urllib.parse.urlsplit(text).query if "://" in text else text.lstrip("?")
        return self.finish(query, owner=owner_of(key), provider=provider)

    def finish(self, query: str, owner: str = "", provider: str = "") -> tuple:
        """The provider's redirect back (or a pasted one). Returns (ok, message)."""
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        with self.lock:
            p = self.pending.get(q.get("state", ""))
            if p and ((owner and p["owner"] != owner) or (provider and p["provider"] != provider)):
                p = None                         # someone else's sign-in: leave it alone
            if p:
                del self.pending[q["state"]]
        if not p or p["exp"] < time.time():
            return False, ("That address does not match a sign-in in progress (it may have "
                           "expired, been used, or be from another try). Press Connect again.")
        name = PROVIDERS[p["provider"]]["name"]
        if q.get("error"):
            return False, f"{name} did not connect: {q.get('error_description') or q['error']}."
        meta, c = self.discover(p["provider"]), self.client(p["provider"])
        st, _, tok = _http("POST", meta["token_endpoint"], form={
            "grant_type": "authorization_code", "code": q.get("code", ""),
            "redirect_uri": self.redirect_for(p["provider"]), "client_id": c["client_id"],
            "client_secret": c.get("client_secret"), "code_verifier": p["verifier"],
            "resource": meta["resource"]})
        if st != 200 or not isinstance(tok, dict) or not tok.get("access_token"):
            why = (tok.get("error_description") or tok.get("error")) if isinstance(tok, dict) else ""
            return False, f"{name} did not hand over access (HTTP {st}{': ' + why if why else ''})."
        tok["obtained_at"] = time.time()
        sealed, metapath = self._paths(p["provider"], p["owner"])
        aad = f"connection:{p['provider']}:{p['owner']}".encode()
        self._write(sealed, vault.seal(p["pub"], json.dumps(tok).encode(), aad))
        self._write(metapath, json.dumps({"provider": p["provider"], "key_name": p["name"],
                                          "connected_at": int(time.time())}).encode())
        log.info("%s connected for key %s", p["provider"], p["name"])
        return True, f"{name} is connected."

    def disconnect(self, key: str, provider: str) -> None:
        if not self.allowed(key):
            raise ConnectError(403, "connected accounts are not available to this key")
        sealed, metapath = self._paths(provider, owner_of(key))
        tok = None
        try:
            tok = self._open(key, provider)
        except ConnectError:
            pass
        for f in (sealed, metapath):
            try:
                f.unlink()
            except OSError:
                pass
        meta = self.meta.get(provider) or {}
        if tok and meta.get("revocation_endpoint"):
            try:
                c = self.client(provider)
                for kind in ("refresh_token", "access_token"):
                    if tok.get(kind):
                        _http("POST", meta["revocation_endpoint"], timeout=8, form={
                            "token": tok[kind], "token_type_hint": kind, "client_id": c["client_id"]})
            except ConnectError:
                pass
        log.info("%s disconnected for key %s", provider, self.key_name(key))

    # -- tokens for the gateway ----------------------------------------------------------

    def _open(self, key: str, provider: str) -> dict:
        owner = owner_of(key)
        sealed, _ = self._paths(provider, owner)
        try:
            blob = sealed.read_bytes()
        except OSError:
            raise ConnectError(404, f"{PROVIDERS.get(provider, {}).get('name', provider)} is not connected")
        try:
            return json.loads(vault.open_blob(key, blob, f"connection:{provider}:{owner}".encode()))
        except Exception:
            raise ConnectError(403, "this connection belongs to another key")

    def access_token(self, key: str, provider: str, force_refresh: bool = False) -> str:
        """A usable access token for this key's connection, refreshed when needed."""
        if not self.allowed(key):
            raise ConnectError(403, "connected accounts are not available to this key")
        owner = owner_of(key)
        with self.lock:
            lk = self.key_locks.setdefault((provider, owner), threading.Lock())
        with lk:
            tok = self._open(key, provider)
            expires = tok.get("obtained_at", 0) + float(tok.get("expires_in") or 3600)
            if not force_refresh and time.time() < expires - 60:
                return tok["access_token"]
            if not tok.get("refresh_token"):
                if force_refresh or time.time() >= expires:
                    raise ConnectError(401, "the connection expired: connect again from the chat's Settings")
                return tok["access_token"]
            meta, c = self.discover(provider), self.client(provider)
            st, _, new = _http("POST", meta["token_endpoint"], form={
                "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                "client_id": c["client_id"], "client_secret": c.get("client_secret"),
                "resource": meta["resource"]})
            if st != 200 or not isinstance(new, dict) or not new.get("access_token"):
                raise ConnectError(401, "the connection could not be renewed: connect again from "
                                        "the chat's Settings")
            new.setdefault("refresh_token", tok["refresh_token"])   # some servers do not rotate
            new["obtained_at"] = time.time()
            sealed, _ = self._paths(provider, owner)
            self._write(sealed, vault.seal(vault.pub_for(key), json.dumps(new).encode(),
                                           f"connection:{provider}:{owner}".encode()))
            return new["access_token"]


def callback_page(ok: bool, message: str) -> bytes:
    color = "#34d399" if ok else "#f87171"
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content=noindex><title>Connected accounts</title>"
            f"<style>body{{margin:0;font:16px/1.5 -apple-system,system-ui,sans-serif;background:#0b1020;"
            f"color:#e6ebf5;display:grid;place-items:center;min-height:100vh}}"
            f"main{{max-width:28rem;padding:1.5rem;background:#141a2e;border-radius:12px}}"
            f"h1{{font-size:1.2rem;color:{color}}}</style></head><body><main>"
            f"<h1>{'Connected' if ok else 'Not connected'}</h1><p>{html.escape(message)}</p>"
            f"</main></body></html>").encode()
