"""Connected MCP servers: anyone with a key can connect outside MCP servers (any address,
added in the web chat's Settings) to their own agent tasks. Each connection belongs to the
key that made it; no other key, not even the admin key, can use or see it.

How it fits together
  * Who. Every key except the admin key, unless ~/.local_ai/connections.json narrows it
    ("allowed_keys": ["*"] is everyone; a list of key names limits it).
  * What. A connection is an MCP server address plus how to sign in to it:
      - oauth:  the host is an OAuth 2.1 client (RFC 9728 / 8414 discovery, dynamic client
                registration or a client id the person gives, PKCE S256, refresh). The
                service's own sign-in page returns to <public>/tasks/connect/callback, or,
                for services that only accept localhost (Robinhood), to
                http://localhost:53682/callback, and the person pastes that address into
                Settings (POST .../finish).
      - header: an API key or other header value the person pastes.
      - none:   an open server.
    and an access level the person picks: "read" (only read tools) or "full".
  * Sealed. The whole connection (address, header values, tokens, settings) is sealed to the
    key with local_ai_vault (X25519 + AES-256-GCM) in ~/.local_ai/connections/<sha256(key)>.<id>
    .sealed. Only a request carrying that key opens it. The sign-in callback only needs the
    key's PUBLIC half, taken when the person pressed Connect.
  * The agent never sees a secret. Its OpenCode reaches a connection through the task
    gateway (local_ai_agent.py, /connect/<id>/mcp), which opens the record with the task
    owner's key, refreshes tokens, adds the credentials on the way out, and for read-only
    connections filters tools/list and refuses other tools/call before they leave the host.
  * Public internet only. Every request the host makes for a connection (probe, discovery,
    sign-in, the gateway's forwarding) goes to https on a public (global) address: the name
    is resolved and the connection pinned to the checked address, redirects re-checked. So a
    key holder cannot make the host reach its own services, the LAN or the tailnet.

Files (in ~/.local_ai, outside the repos and the agent sandbox's reach)
  connections.json                     optional {"allowed_keys": ["*"]}
  connections/<owner>.<id>.sealed      one connection, sealed to its key
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import html
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

try:
    import local_ai_vault as vault
except ImportError:  # pragma: no cover
    vault = None

log = logging.getLogger("tasks-connect")

HOME = Path.home()
MT = HOME / ".local_ai"
CONFIG_FILE = Path(os.environ.get("LOCAL_AI_CONNECT_CONFIG", str(MT / "connections.json")))
STORE = Path(os.environ.get("LOCAL_AI_CONNECT_STORE", str(MT / "connections")))
KEYS_FILE = MT / "router-keys.json"
ADMIN_KEY_FILE = MT / "router.key"
ALLOW_PRIVATE = False        # selftest only: lets connections reach loopback stand-ins
PENDING_TTL_S = 900
MAX_CONNECTIONS = 20
USER_AGENT = "local-ai-host/1.0 (connected MCP servers)"
RESERVED = {"comfyui"}
LOOPBACK_REDIRECT = "http://localhost:53682/callback"
# services known to accept only partner domains or localhost as the sign-in return address
LOOPBACK_HOSTS = {"agent.robinhood.com"}
PRESETS = [{"name": "Robinhood", "url": "https://agent.robinhood.com/mcp/trading", "loopback": True}]
READ_ONLY = re.compile(r"^(get|list|search|lookup|fetch|read|describe|show|find|query|view|count)(_|$)", re.I)
# legacy (single-provider) connections, migrated on first use with the key
LEGACY = {"robinhood": {"name": "Robinhood", "url": "https://agent.robinhood.com/mcp/trading"}}


def is_read_only(name: str, annotations=None) -> bool:
    """A tool counts as read-only if the server says so (readOnlyHint), else by its name."""
    if isinstance(annotations, dict) and "readOnlyHint" in annotations:
        return bool(annotations["readOnlyHint"])
    return bool(READ_ONLY.match(str(name or "")))


def owner_of(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


CID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


@contextlib.contextmanager
def file_lock(owner: str, cid: str):
    """One connection's lock, shared by the processes that write it: the task server (token
    refresh, settings) and the router (a key replaced, see rekey)."""
    if not (re.match(r"^[0-9a-f]{64}$", owner or "") and CID_RE.match(cid or "")):
        raise ConnectError(404, "unknown connection")
    d = STORE / ".locks"
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(d / f"{owner}.{cid}"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _unlink(p) -> None:
    try:
        Path(p).unlink()
    except OSError:
        pass


def rekey(old_key: str, new_key: str, commit=None) -> dict:
    """A key is being replaced (local_ai_keys.Keys.replace): seal its connections to the new key.
    Holding every one of its connections' locks (so a token refresh cannot write an old copy in
    between), it writes the new files, calls commit() (which saves the new key), then deletes the
    old files. If commit() raises, the new files are deleted and nothing has changed. A connection
    that does not open with the old key (a damaged file) is left as it is and named in "skipped":
    it could not be used before either, and it must not stop the key being replaced.
    Returns {"moved": [ids], "skipped": [ids]}."""
    if vault is None or not getattr(vault, "AVAILABLE", False):
        if commit:
            commit()
        return {"moved": [], "skipped": []}
    svc = ConnectService("http://localhost/tasks")
    svc._migrate(old_key)                   # a legacy (single-provider) file becomes a current one
    old_owner, new_owner = owner_of(old_key), owner_of(new_key)
    pub = vault.pub_for(new_key)
    ids = svc._ids(old_owner)
    written, old, moved, skipped = [], [], [], []
    with contextlib.ExitStack() as held:
        for cid in ids:
            held.enter_context(file_lock(old_owner, cid))
        try:
            for cid in ids:
                path = svc._file(old_owner, cid)
                try:
                    rec = json.loads(vault.open_blob(old_key, path.read_bytes(), svc._aad(old_owner, cid)))
                except Exception as e:
                    log.warning("connection %s does not open with the key being replaced (%s): left as it is",
                                cid, e)
                    skipped.append(cid)
                    continue
                target = svc._file(new_owner, cid)
                svc._write(target, vault.seal(pub, json.dumps(rec).encode(), svc._aad(new_owner, cid)))
                written.append(target)
                old.append(path)
                moved.append(cid)
            if commit:
                commit()
        except Exception:
            for p in written:
                _unlink(p)
            raise
        for p in old:
            _unlink(p)
    for cid in moved:
        _unlink(STORE / ".locks" / f"{old_owner}.{cid}")
    return {"moved": moved, "skipped": skipped}


class ConnectError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ---------------------------------------------------------------- public-internet-only HTTP

# A person's own Local AI home base can be on the host's tailnet (its Funnel name resolves to its
# tailnet address from here). Such a name is allowed only after it proved to be the connecting
# key's own home base (home_base_proof); only those names are ever added here, and only tailnet
# addresses (never loopback or the LAN) are allowed for them.
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
# Not the internet, though Python 3.9's is_global says so (audit 2026-12-11, A6): site-local IPv6,
# NAT64 (64:ff9b::7f00:1 can reach this host's loopback on a NAT64 network) and 6to4.
NOT_PUBLIC = tuple(ipaddress.ip_network(n) for n in (
    "fec0::/10", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "100.64.0.0/10",
    "::/96"))    # IPv4-compatible IPv6 (::127.0.0.1): macOS won't route it, but it is not the internet


def is_public(ip) -> bool:
    return ip.is_global and not ip.is_multicast and not any(ip in n for n in NOT_PUBLIC)
HOME_BASE_HOSTS: set = set()


def public_ip(host: str, allow_home: bool = True) -> str:
    """allow_home=False: only a public address. Adding a connection asks that way, so a tailnet
    host another key proved (HOME_BASE_HOSTS is shared) still needs this key's own proof
    (audit A3)."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        raise ConnectError(400, f"could not find {host}")
    home = allow_home and str(host or "").lower().rstrip(".") in HOME_BASE_HOSTS
    for _f, _t, _p, _c, sa in infos:
        try:
            ip = ipaddress.ip_address(str(sa[0]).split("%", 1)[0])
        except ValueError:
            continue
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ALLOW_PRIVATE or is_public(ip):
            return str(ip)
        if home and any(ip in n for n in TAILNET):
            return str(ip)
    raise ConnectError(400, f"{host} is not a public internet address")


def home_base_proof(host: str, key: str) -> bool:
    """True if https://host is the Local AI home base of this key's owner: on the tailnet, and it
    answers /api/info to the key's home base code, SHA-256("mtplx-home:" + key), which only that
    person's own home base accepts. The key itself is never sent."""
    host = str(host or "").lower().rstrip(".")
    if not host.endswith(".ts.net"):
        return False
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    ips = []
    for *_x, sa in infos:
        try:
            ip = ipaddress.ip_address(str(sa[0]).split("%", 1)[0])
        except ValueError:
            continue
        if any(ip in n for n in TAILNET):
            ips.append(str(ip))
    if not ips:
        return False
    code = hashlib.sha256(("mtplx-home:" + key).encode()).hexdigest()
    conn = _Pinned(host, ips[0], 443, 10)
    try:
        conn.request("GET", "/api/info", headers={"Authorization": "Bearer " + code, "User-Agent": USER_AGENT})
        r = conn.getresponse()
        d = json.loads(r.read(65536) or b"{}")
        return r.status == 200 and isinstance(d, dict) and d.get("app") == "mtplx-home"
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def check_url(url: str):
    u = urllib.parse.urlsplit(str(url or "").strip())
    if u.scheme != "https" and not (ALLOW_PRIVATE and u.scheme == "http"):
        raise ConnectError(400, "the address must start with https://")
    if not u.hostname:
        raise ConnectError(400, "that is not a web address")
    if u.username or u.password:
        raise ConnectError(400, "put credentials in the header field, not in the address")
    return u


class _Pinned(http.client.HTTPSConnection):
    """HTTPS to a name, but connected to an address checked beforehand (no re-resolving)."""

    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedPlain(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def open_pinned(url: str, timeout: float = 60):
    """(connection, path) for a public https address; the caller sends and closes."""
    u = check_url(url)
    ip = public_ip(u.hostname)
    port = u.port or (443 if u.scheme == "https" else 80)
    conn = (_Pinned if u.scheme == "https" else _PinnedPlain)(u.hostname, ip, port, timeout)
    return conn, (u.path or "/") + (f"?{u.query}" if u.query else "")


def hget(headers: dict, name: str) -> str:
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return ""


def request(method: str, url: str, headers: Optional[dict] = None, body=None,
            form: Optional[dict] = None, timeout: float = 20, redirects: int = 3) -> tuple:
    """(status, headers, parsed body) over public https only; redirects re-checked."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    for _ in range(redirects + 1):
        conn, path = open_pinned(url, timeout)
        try:
            conn.request(method, path, body=data, headers=h)
            r = conn.getresponse()
            raw, status, rh = r.read(), r.status, dict(r.getheaders())
        except (OSError, http.client.HTTPException) as e:
            raise ConnectError(502, f"could not reach {urllib.parse.urlsplit(url).hostname}: {e}")
        finally:
            conn.close()
        loc = hget(rh, "Location")
        if status in (301, 302, 303, 307, 308) and loc and method == "GET":
            url = urllib.parse.urljoin(url, loc)
            continue
        break
    return status, rh, parse_body(raw, hget(rh, "Content-Type"))


def parse_body(raw: bytes, ctype: str):
    """JSON, an SSE stream of JSON events (returns the list), or text."""
    if "text/event-stream" in (ctype or ""):
        out = []
        for line in raw.decode("utf-8", "replace").split("\n"):
            if line.startswith("data:"):
                try:
                    out.append(json.loads(line[5:].strip()))
                except ValueError:
                    pass
        return out
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return raw.decode("utf-8", "replace")


def rpc_result(parsed, rid):
    """The JSON-RPC reply with id `rid` from a JSON or SSE body."""
    items = parsed if isinstance(parsed, list) else [parsed]
    for x in items:
        if isinstance(x, dict) and x.get("id") == rid:
            return x
    return None


def mcp_probe(url: str, headers: dict) -> dict:
    """Initialize and list tools. {"status", "www", "tools": [...] | None, "error"}."""
    h = dict(headers, **{"Accept": "application/json, text/event-stream"})
    st, rh, d = request("POST", url, h, body={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "local-ai-host", "version": "1"}}})
    out = {"status": st, "www": hget(rh, "WWW-Authenticate"), "tools": None, "error": ""}
    loc = hget(rh, "Location")
    if st in (307, 308) and loc:
        # e.g. FastMCP's POST /mcp -> /mcp/ (review Q19): the caller probes the new address once.
        # Only on the same server: the headers may carry a token.
        new = urllib.parse.urljoin(url, loc)
        a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(new)
        if (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port) and new != url:
            out["moved"] = new
        else:
            out["error"] = f"the server sends this address on to another server ({b.hostname})"
        return out
    if st in (401, 403) or not 200 <= st < 300:
        if not 200 <= st < 300 and st not in (401, 403):
            out["error"] = f"the server answered HTTP {st}"
        return out
    sess = hget(rh, "Mcp-Session-Id")
    if sess:
        h["Mcp-Session-Id"] = sess
    try:
        request("POST", url, h, body={"jsonrpc": "2.0", "method": "notifications/initialized"})
        st2, _, d2 = request("POST", url, h, body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        res = rpc_result(d2, 2) or {}
        tools = (res.get("result") or {}).get("tools")
        out["tools"] = tools if isinstance(tools, list) else []
        if not isinstance(tools, list):
            out["error"] = f"tools/list answered HTTP {st2}"
    except ConnectError as e:
        out["error"] = e.message
    return out


# ---------------------------------------------------------------- the service

def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:30].strip("-")
    if not s or not s[0].isalpha():
        s = "mcp-" + s if s else "mcp"
    return s


class ConnectService:
    def __init__(self, public_base: str):
        """public_base: the task server's public URL, e.g. https://<host>/tasks."""
        self.callback = public_base.rstrip("/") + "/connect/callback"
        self.lock = threading.Lock()
        self.migrate_lock = threading.Lock()
        self.pending: dict = {}
        self.key_locks: dict = {}
        self._names = (0.0, {})

    # -- who ---------------------------------------------------------------------------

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
        name = self.key_name(key)
        if not name or name == "admin":
            return False
        try:
            names = json.loads(CONFIG_FILE.read_text()).get("allowed_keys")
        except (OSError, ValueError, AttributeError):
            names = None
        return names is None or "*" in names or name in names

    def _need(self, key: str) -> str:
        if not self.allowed(key):
            raise ConnectError(403, "connected MCP servers are not available to this key")
        return owner_of(key)

    # -- storage -------------------------------------------------------------------------

    def _file(self, owner: str, cid: str) -> Path:
        return STORE / f"{owner}.{cid}.sealed"

    @staticmethod
    def _aad(owner: str, cid: str) -> bytes:
        return f"mcp-connection:{owner}:{cid}".encode()

    def _write(self, path: Path, data: bytes) -> None:
        STORE.mkdir(parents=True, exist_ok=True)
        os.chmod(STORE, 0o700)
        # A temp name per writer: two requests saving the same connection at once
        # (a token refresh and a settings change, or two first-use migrations)
        # must not rename each other's file away.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def _save(self, pub: str, owner: str, rec: dict) -> None:
        rec["updated"] = int(time.time())
        self._write(self._file(owner, rec["id"]),
                    vault.seal(pub, json.dumps(rec).encode(), self._aad(owner, rec["id"])))

    def _load(self, key: str, cid: str) -> dict:
        owner = owner_of(key)
        if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", cid or ""):
            raise ConnectError(404, "unknown connection")
        try:
            blob = self._file(owner, cid).read_bytes()
        except OSError:
            raise ConnectError(404, "unknown connection")
        try:
            return json.loads(vault.open_blob(key, blob, self._aad(owner, cid)))
        except Exception:
            raise ConnectError(403, "this connection belongs to another key")

    def _ids(self, owner: str) -> list:
        return sorted(p.name[len(owner) + 1:-len(".sealed")] for p in STORE.glob(f"{owner}.*.sealed"))

    def _migrate(self, key: str) -> None:
        """Connections made before arbitrary servers existed (robinhood.<owner>.sealed).
        One at a time: two first requests arriving together migrated twice."""
        with self.migrate_lock:
            self._migrate_locked(key)

    def _migrate_locked(self, key: str) -> None:
        owner = owner_of(key)
        for pid, info in LEGACY.items():
            old = STORE / f"{pid}.{owner}.sealed"
            if not old.exists() or self._file(owner, pid).exists():
                continue
            try:
                tok = json.loads(vault.open_blob(key, old.read_bytes(), f"connection:{pid}:{owner}".encode()))
                client = json.loads((STORE / f"{pid}.client.json").read_text())
            except Exception:
                continue
            rec = {"id": pid, "name": info["name"], "url": info["url"], "auth": "oauth",
                   "access": "read", "headers": {}, "created": int(time.time()), "tools": None,
                   "oauth": {"client_id": client.get("client_id"), "client_secret": client.get("client_secret"),
                             "redirect": client.get("redirect_uri") or LOOPBACK_REDIRECT,
                             "authorization_endpoint": "https://robinhood.com/oauth",
                             "token_endpoint": "https://api.robinhood.com/oauth2/token/",
                             "resource": info["url"], "scopes": "internal"},
                   "tokens": tok}
            self._save(vault.pub_for(key), owner, rec)
            for f in (old, STORE / f"{pid}.{owner}.json"):
                try:
                    f.unlink()
                except OSError:
                    pass
            log.info("migrated the %s connection of key %s", pid, self.key_name(key))

    @staticmethod
    def view(rec: dict) -> dict:
        u = urllib.parse.urlsplit(rec.get("url", ""))
        needs = rec.get("auth") == "oauth" and not (rec.get("tokens") or {}).get("access_token")
        return {"id": rec["id"], "name": rec.get("name") or rec["id"], "url": rec.get("url"),
                "host": u.hostname, "auth": rec.get("auth"), "access": rec.get("access", "read"),
                "model_access": dict(rec.get("model_access") or {}),
                "connected": not needs, "needs_signin": needs, "tools": rec.get("tools"),
                "paste": (rec.get("oauth") or {}).get("redirect") == LOOPBACK_REDIRECT,
                "created": rec.get("created"), "updated": rec.get("updated")}

    def list(self, key: str) -> dict:
        if not self.allowed(key):
            return {"allowed": False, "connections": [], "presets": []}
        self._migrate(key)
        out = []
        for cid in self._ids(owner_of(key)):
            try:
                out.append(self.view(self._load(key, cid)))
            except ConnectError:
                continue
        return {"allowed": True, "connections": out, "presets": PRESETS}

    def connected(self, key: str, model: str = "") -> list:
        """[{id, name, access, model_access}] the key's agent tasks may use. With a model,
        access is that model's level and servers switched off for it are left out."""
        out = []
        for c in self.list(key)["connections"]:
            if not c["connected"]:
                continue
            access = effective_access(c, model) if model else c["access"]
            if access == "none":
                continue
            out.append({"id": c["id"], "name": c["name"], "access": access,
                        "model_access": c.get("model_access") or {}})
        return out

    # -- adding ----------------------------------------------------------------------------

    def add(self, key: str, args: dict) -> dict:
        owner = self._need(key)
        self._migrate(key)
        ids = self._ids(owner)
        if len(ids) >= MAX_CONNECTIONS:
            raise ConnectError(429, f"at most {MAX_CONNECTIONS} connections per key")
        url = str(args.get("url") or "").strip()
        u = check_url(url)
        home_base = False
        try:
            public_ip(u.hostname, allow_home=False)
        except ConnectError:
            if not HOME_PROOF(u.hostname, key):
                raise
            if u.path.rstrip("/") != "/browser/mcp":
                # the only thing a home base offers the agent; nothing else on the tailnet is
                # reachable this way (audit A2: a key holder's own node could otherwise be any server)
                raise ConnectError(400, "on a home base, only its browser can be connected "
                                        "(https://<home base>/browser/mcp)")
            home_base = True                # the key's own home base, on the tailnet
            HOME_BASE_HOSTS.add(u.hostname.lower().rstrip("."))
        host_word = u.hostname.split(".")[-2] if u.hostname.count(".") else u.hostname
        base = _slug(args.get("name") or host_word)
        cid, n = base, 2
        while cid in ids or cid in RESERVED:
            cid, n = f"{base[:27]}-{n}", n + 1
        auth = args.get("auth") if args.get("auth") in ("auto", "header", "none") else "auto"
        headers = {}
        if auth == "header":
            hname = str(args.get("header_name") or "Authorization").strip()
            hval = str(args.get("header_value") or "").strip()
            if not re.match(r"^[A-Za-z0-9-]{1,64}$", hname) or not hval or "\n" in hval or "\r" in hval:
                raise ConnectError(400, "give a header name and a value (for example Authorization: Bearer …)")
            headers[hname] = hval
        rec = {"id": cid, "name": str(args.get("name") or "").strip()[:60] or u.hostname,
               "url": url, "auth": "none", "headers": headers, "home_base": home_base,
               "access": "full" if args.get("access") == "full" else "read",
               "created": int(time.time()), "tools": None}
        probe = mcp_probe(url, headers)
        if probe.get("moved"):
            url = probe["moved"]
            u = check_url(url)
            if home_base and u.path.rstrip("/") != "/browser/mcp":
                raise ConnectError(400, "on a home base, only its browser can be connected "
                                        "(https://<home base>/browser/mcp)")
            rec["url"] = url
            probe = mcp_probe(url, headers)
        if 200 <= probe["status"] < 300:
            rec["auth"] = "header" if headers else "none"
            rec["tools"] = len(probe["tools"] or [])
            self._save(vault.pub_for(key), owner, rec)
            log.info("connection %s added for key %s (%s)", cid, self.key_name(key), rec["auth"])
            return {"id": cid, "connected": True, "tools": rec["tools"],
                    "warning": probe["error"], "connection": self.view(rec)}
        if probe["status"] in (401, 403):
            if auth == "header":
                raise ConnectError(400, f"the server refused that header (HTTP {probe['status']})")
            if auth == "none":
                raise ConnectError(400, "the server needs a sign-in: choose Automatic or a header")
            rec["auth"] = "oauth"
            loop = bool(args.get("loopback")) or u.hostname in LOOPBACK_HOSTS
            rec["oauth"] = self._oauth_setup(url, probe["www"], loop,
                                             str(args.get("client_id") or "").strip(),
                                             str(args.get("client_secret") or "").strip())
            return dict(self._begin(key, rec), id=cid)
        raise ConnectError(400, probe["error"] or f"the server answered HTTP {probe['status']}")

    def _oauth_setup(self, url: str, www: str, loop: bool, client_id: str, client_secret: str) -> dict:
        u = urllib.parse.urlsplit(url)
        origin = f"{u.scheme}://{u.netloc}"
        m = re.search(r'resource_metadata="([^"]+)"', www or "")
        cands = ([m.group(1)] if m else []) + [origin + "/.well-known/oauth-protected-resource" + u.path,
                                               origin + "/.well-known/oauth-protected-resource"]
        prm = None
        for c in cands:
            try:
                st, _, d = request("GET", c)
            except ConnectError:
                continue
            if st == 200 and isinstance(d, dict) and d.get("authorization_servers"):
                prm = d
                break
        issuer = (prm or {}).get("authorization_servers", [origin])[0].rstrip("/")
        iu = urllib.parse.urlsplit(issuer)
        io, ip = f"{iu.scheme}://{iu.netloc}", iu.path.rstrip("/")
        asm = None
        for c in ([io + "/.well-known/oauth-authorization-server" + ip,
                   io + "/.well-known/openid-configuration" + ip, issuer + "/.well-known/openid-configuration"]
                  if ip else [io + "/.well-known/oauth-authorization-server",
                              io + "/.well-known/openid-configuration"]):
            try:
                st, _, d = request("GET", c)
            except ConnectError:
                continue
            if st == 200 and isinstance(d, dict) and d.get("authorization_endpoint"):
                asm = d
                break
        if not asm:
            raise ConnectError(400, "the server asks for a sign-in but does not say how (no OAuth "
                                    "metadata); try the API key option instead")
        sm = re.search(r'scope="([^"]+)"', www or "")
        scopes = sm.group(1) if sm else " ".join((prm or {}).get("scopes_supported") or [])
        redirect = LOOPBACK_REDIRECT if loop else self.callback
        if not client_id:
            if not asm.get("registration_endpoint"):
                raise ConnectError(400, "this service does not let apps register themselves: add a "
                                        "client ID (and secret) under Advanced")
            st, _, d = request("POST", asm["registration_endpoint"], body={
                "client_name": "Local AI host (connected MCP servers)", "redirect_uris": [redirect],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none"})
            if st not in (200, 201) or not isinstance(d, dict) or not d.get("client_id"):
                why = (d.get("error_description") or d.get("error")) if isinstance(d, dict) else ""
                raise ConnectError(400, f"the service refused to register this host (HTTP {st}"
                                        f"{': ' + str(why) if why else ''})")
            client_id, client_secret = d["client_id"], d.get("client_secret") or ""
        return {"client_id": client_id, "client_secret": client_secret or None, "redirect": redirect,
                "authorization_endpoint": asm["authorization_endpoint"],
                "token_endpoint": asm["token_endpoint"],
                "revocation_endpoint": asm.get("revocation_endpoint"),
                "resource": (prm or {}).get("resource") or url, "scopes": scopes}

    def _begin(self, key: str, rec: dict) -> dict:
        o = rec["oauth"]
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            for s in [s for s, v in self.pending.items() if v["exp"] < now]:
                del self.pending[s]
            self.pending[state] = {"owner": owner_of(key), "pub": vault.pub_for(key), "rec": rec,
                                   "verifier": verifier, "name": self.key_name(key),
                                   "exp": now + PENDING_TTL_S}
        q = {"response_type": "code", "client_id": o["client_id"], "redirect_uri": o["redirect"],
             "code_challenge": b64u(hashlib.sha256(verifier.encode()).digest()),
             "code_challenge_method": "S256", "state": state, "resource": o["resource"]}
        if o.get("scopes"):
            q["scope"] = o["scopes"]
        sep = "&" if "?" in o["authorization_endpoint"] else "?"
        return {"url": o["authorization_endpoint"] + sep + urllib.parse.urlencode(q),
                "paste": o["redirect"] == LOOPBACK_REDIRECT, "connected": False}

    def signin(self, key: str, cid: str) -> dict:
        self._need(key)
        rec = self._load(key, cid)
        if rec.get("auth") != "oauth":
            raise ConnectError(400, "this connection does not use a sign-in")
        return dict(self._begin(key, rec), id=cid)

    def finish_pasted(self, key: str, cid: str, pasted: str) -> tuple:
        owner = self._need(key)
        text = (pasted or "").strip()
        query = urllib.parse.urlsplit(text).query if "://" in text else text.lstrip("?")
        return self.finish(query, owner=owner, cid=cid)

    def finish(self, query: str, owner: str = "", cid: str = "") -> tuple:
        """The service's redirect back, or a pasted one. Returns (ok, message)."""
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        state = q.get("state", "")
        with self.lock:
            p = self.pending.get(state)
            if p and ((owner and p["owner"] != owner) or (cid and p["rec"]["id"] != cid)):
                p = None                         # someone else's sign-in: leave it alone
            if p and p.get("used"):
                p = None
            if p:
                # kept in `pending` until saved, so a change made meanwhile (update) reaches it
                # and a removal (remove) stops it (review Q20)
                p["used"] = True
        if not p or p["exp"] < time.time():
            return False, ("That does not match a sign-in in progress (it may have expired, been "
                           "used, or be from another try). Press Connect again.")
        try:
            return self._finish(p, q)
        finally:
            with self.lock:
                if self.pending.get(state) is p:
                    del self.pending[state]

    def _finish(self, p: dict, q: dict) -> tuple:
        rec, o = p["rec"], p["rec"]["oauth"]
        if q.get("error"):
            return False, f"{rec['name']} did not connect: {q.get('error_description') or q['error']}."
        try:
            st, _, tok = request("POST", o["token_endpoint"], form={
                "grant_type": "authorization_code", "code": q.get("code", ""),
                "redirect_uri": o["redirect"], "client_id": o["client_id"],
                "client_secret": o.get("client_secret"), "code_verifier": p["verifier"],
                "resource": o["resource"]})
        except ConnectError as e:
            return False, e.message
        if st != 200 or not isinstance(tok, dict) or not tok.get("access_token"):
            why = (tok.get("error_description") or tok.get("error")) if isinstance(tok, dict) else ""
            return False, f"{rec['name']} did not hand over access (HTTP {st}{': ' + why if why else ''})."
        tok["obtained_at"] = time.time()
        rec["tokens"] = tok
        try:
            probe = mcp_probe(rec["url"], {"Authorization": "Bearer " + tok["access_token"]})
            if probe["tools"] is not None:
                rec["tools"] = len(probe["tools"])
        except ConnectError:
            pass
        with self._conn_lock(p["owner"], rec["id"]):
            if p.get("gone"):
                return False, f"{rec['name']} was removed while you signed in."
            self._save(p["pub"], p["owner"], rec)
        log.info("connection %s signed in for key %s", rec["id"], p["name"])
        return True, f"{rec['name']} is connected."

    # -- changing and removing -----------------------------------------------------------

    @contextlib.contextmanager
    def _conn_lock(self, owner: str, cid: str):
        """This process's lock and the cross-process one (file_lock) for one connection."""
        with self.lock:
            lk = self.key_locks.setdefault((owner, cid), threading.Lock())
        with lk, file_lock(owner, cid):
            yield

    def update(self, key: str, cid: str, args: dict) -> dict:
        owner = self._need(key)
        with self._conn_lock(owner, cid):
            return self._update_locked(key, owner, cid, args)

    def _update_locked(self, key: str, owner: str, cid: str, args: dict) -> dict:
        rec = self._load(key, cid)
        if args.get("access") in ("read", "full"):
            rec["access"] = args["access"]
        if isinstance(args.get("model_access"), dict):
            ma = dict(rec.get("model_access") or {})
            for mid, level in args["model_access"].items():
                if not (isinstance(mid, str) and MODEL_ID_RE.match(mid)):
                    raise ConnectError(400, "model ids are lowercase letters, digits, dots and dashes")
                if level in ("full", "read", "none"):
                    ma[mid] = level
                elif level in ("default", "", None):
                    ma.pop(mid, None)
                else:
                    raise ConnectError(400, "a model's access is full, read, none or default")
            if len(ma) > MAX_MODEL_RULES:
                raise ConnectError(400, f"at most {MAX_MODEL_RULES} per-model settings per server")
            rec["model_access"] = ma
        if args.get("name"):
            rec["name"] = str(args["name"]).strip()[:60]
        self._save(vault.pub_for(key), owner, rec)
        with self.lock:                     # a sign-in in progress saves these too (review Q20)
            for p in self.pending.values():
                if p["owner"] == owner and p["rec"].get("id") == cid:
                    for k in ("access", "model_access", "name"):
                        if k in rec:
                            p["rec"][k] = rec[k]
        return self.view(rec)

    def remove(self, key: str, cid: str) -> None:
        owner = self._need(key)
        with self._conn_lock(owner, cid):
            try:
                rec = self._load(key, cid)
            except ConnectError:
                rec = None
            try:
                self._file(owner, cid).unlink()
            except OSError:
                pass
            with self.lock:                 # a sign-in in progress does not bring it back
                for st in [st for st, p in self.pending.items()
                           if p["owner"] == owner and p["rec"].get("id") == cid]:
                    self.pending[st]["gone"] = True
                    del self.pending[st]
        o, tok = (rec or {}).get("oauth") or {}, (rec or {}).get("tokens") or {}
        if o.get("revocation_endpoint"):
            for kind in ("refresh_token", "access_token"):
                if tok.get(kind):
                    try:
                        request("POST", o["revocation_endpoint"], timeout=8, form={
                            "token": tok[kind], "token_type_hint": kind, "client_id": o.get("client_id")})
                    except ConnectError:
                        pass
        log.info("connection %s removed for key %s", cid, self.key_name(key))

    # -- for the gateway -------------------------------------------------------------------

    def forward_info(self, key: str, cid: str, force_refresh: bool = False, model: str = "") -> tuple:
        """(url, headers to add, access) for one of the key's connections. With a model, the
        access is that model's level; a server switched off for it is refused (checked on every
        call, so a change applies to tasks already running)."""
        owner = self._need(key)
        with self._conn_lock(owner, cid):
            rec = self._load(key, cid)
            if rec.get("home_base"):        # proved when it was added; remembered after a restart
                HOME_BASE_HOSTS.add(str(urllib.parse.urlsplit(rec["url"]).hostname or "").lower())
            access = effective_access(rec, model) if model else rec.get("access", "read")
            if access == "none":
                raise ConnectError(403, f"{rec.get('name') or cid} is switched off for this model "
                                        "(the person can change that in the chat's Settings)")
            if rec.get("auth") != "oauth":
                return rec["url"], dict(rec.get("headers") or {}), access
            tok, o = rec.get("tokens") or {}, rec["oauth"]
            if not tok.get("access_token"):
                raise ConnectError(401, f"{rec['name']} needs a sign-in: open the chat's Settings")
            expires = tok.get("obtained_at", 0) + float(tok.get("expires_in") or 3600)
            if force_refresh or time.time() >= expires - 60:
                if not tok.get("refresh_token"):
                    raise ConnectError(401, f"{rec['name']} signed out: sign in again in the chat's Settings")
                st, _, new = request("POST", o["token_endpoint"], form={
                    "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                    "client_id": o["client_id"], "client_secret": o.get("client_secret"),
                    "resource": o.get("resource")})
                if st != 200 or not isinstance(new, dict) or not new.get("access_token"):
                    raise ConnectError(401, f"{rec['name']} could not be renewed: sign in again in "
                                            "the chat's Settings")
                new.setdefault("refresh_token", tok["refresh_token"])
                new["obtained_at"] = time.time()
                rec["tokens"] = tok = new
                self._save(vault.pub_for(key), owner, rec)
            return rec["url"], {"Authorization": "Bearer " + tok["access_token"]}, access


HOME_PROOF = home_base_proof              # the selftest swaps in a stand-in


MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
MAX_MODEL_RULES = 50


def effective_access(rec: dict, model: str) -> str:
    """A connection's level for one model: its own setting if it has one, else the default
    (full or read). "none" means that model's tasks do not get the server at all."""
    level = (rec.get("model_access") or {}).get(model)
    return level if level in ("full", "read", "none") else (rec.get("access") or "read")


def callback_page(ok: bool, message: str) -> bytes:
    color = "#34d399" if ok else "#f87171"
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content=noindex><title>Connected MCP servers</title>"
            f"<style>body{{margin:0;font:16px/1.5 -apple-system,system-ui,sans-serif;background:#0b1020;"
            f"color:#e6ebf5;display:grid;place-items:center;min-height:100vh}}"
            f"main{{max-width:28rem;padding:1.5rem;background:#141a2e;border-radius:12px}}"
            f"h1{{font-size:1.2rem;color:{color}}}</style></head><body><main>"
            f"<h1>{'Connected' if ok else 'Not connected'}</h1><p>{html.escape(message)}"
            f"{' You can close this tab and go back to the chat.' if ok else ''}</p>"
            f"</main></body></html>").encode()
