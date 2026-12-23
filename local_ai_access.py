"""Access classes for the host's non-chat capabilities (video, 3d, comfy, studio).

Same rules as chat models in the router: a capability has a class in
~/.local_ai/model-classes.json (missing = unrestricted); a key may use it if
the class is in the key's "classes" grant in ~/.local_ai/router-keys.json
(missing grant = unrestricted + testing). The admin key is never gated.
The "deprecated" class is admin-only: no named key may use it, whatever its
grant says.
Both files are re-read on every check, so changes apply without a restart.
"""

from __future__ import annotations

import json
from pathlib import Path

CLASSES_FILE = Path.home() / ".local_ai" / "model-classes.json"
KEYS_FILE = Path.home() / ".local_ai" / "router-keys.json"
DEFAULT_GRANT = ("unrestricted", "testing")
ADMIN_ONLY_CLASSES = ("deprecated",)


def _load(path: Path, field: str) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    inner = data.get(field) if isinstance(data, dict) else None
    return inner if isinstance(inner, dict) else {}


def capability_class(capability: str) -> str:
    return str(_load(CLASSES_FILE, "models").get(capability) or "unrestricted")


def may_use(key_name: str, capability: str) -> bool:
    if key_name in ("admin", "no-auth"):
        return True
    klass = capability_class(capability)
    if klass in ADMIN_ONLY_CLASSES:
        return False
    meta = _load(KEYS_FILE, "keys").get(key_name)
    if not isinstance(meta, dict):
        return False
    grant = meta.get("classes") or list(DEFAULT_GRANT)
    return klass in grant
