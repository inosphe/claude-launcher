"""The remote terminal's settings file (claunch-supqt, docs/remote-terminal.md 1).

``<launcher home>/terminal/config.json``, separate from the pool worker's
``worker/config.json``: the two processes enrol, hold tokens and run on
their own. The file holds terminal tokens, so on POSIX it is readable by its
owner only. Every write goes through :func:`update` (the lock of
``worker_config.locked``, a fresh read), so ``terminal run`` and the
``terminal add-daemon`` commands never undo each other's changes.
"""

from __future__ import annotations

import copy
import json
import os
import re
import socket
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import atomic, config
from . import worker_config as wc

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SECRET_KEYS = ("token", "enroll_secret")


class ConfigError(ValueError):
    pass


def path() -> Path:
    return config.launcher_home() / "terminal" / "config.json"


def defaults() -> Dict[str, Any]:
    return {"name": None, "daemons": {}}


def normalize(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError("the terminal settings must be a JSON object")
    out = defaults()
    name = raw.get("name")
    if name is not None:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ConfigError("name must be 1-64 of [A-Za-z0-9._-]")
        out["name"] = name
    daemons = raw.get("daemons") or {}
    if not isinstance(daemons, dict):
        raise ConfigError("daemons must be an object")
    for key, entry in daemons.items():
        if not NAME_RE.match(str(key)) or not isinstance(entry, dict):
            raise ConfigError(f"daemon {key!r}: a name of [A-Za-z0-9._-] and an object")
        out["daemons"][str(key)] = dict(entry)
    return out


def load(file: Optional[Path] = None) -> Dict[str, Any]:
    file = file or path()
    try:
        text = atomic.read_text(file)
    except FileNotFoundError:
        return defaults()
    except OSError as exc:
        raise ConfigError(f"cannot read {file}: {exc}") from None
    try:
        return normalize(json.loads(text))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{file} is not valid JSON: {exc}") from None


def save(cfg: Dict[str, Any], file: Optional[Path] = None) -> Path:
    file = file or path()
    file.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(normalize(cfg), indent=2, ensure_ascii=False) + "\n"
    with atomic.scratch(file) as tmp:
        tmp.write_text(data, encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        atomic.replace(tmp, file)
    return file


def update(change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
           file: Optional[Path] = None) -> Dict[str, Any]:
    file = file or path()
    try:
        with wc.locked(file):
            cfg = load(file)
            new = change(copy.deepcopy(cfg))
            if new is None:
                return cfg
            save(new, file)
            return normalize(new)
    except wc.ConfigError as exc:
        raise ConfigError(str(exc)) from None


def terminal_name(cfg: Dict[str, Any]) -> str:
    if cfg.get("name"):
        return cfg["name"]
    host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname() or "terminal")[:64]
    return host or "terminal"


def public(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The settings with the secrets taken out (for display)."""
    out = copy.deepcopy(cfg)
    for entry in out["daemons"].values():
        for key in SECRET_KEYS:
            if entry.get(key):
                entry[key] = "***"
        relay = entry.get("relay")
        if isinstance(relay, dict) and relay.get("token"):
            relay["token"] = "***"
    return out
