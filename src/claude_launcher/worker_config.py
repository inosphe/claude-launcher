"""The worker's settings file and the rules for changing it.

The file ``<launcher home>/worker/config.json`` is the one source of truth for
the worker's machine policy. Two writers change it: the owner (the CLI or the
localhost settings page, ``by == "local"``) and an approved daemon asking over
the protocol (:func:`apply_remote_change`, ``by == <daemon name>``). When both
edit, the last applied value wins and ``last_change`` records who and when, so
both screens can show it.

Fields (all optional in the file; a missing one takes its default):

    mode                dedicated | workstation | disabled
    min_idle_seconds    >= 0
    min_free_memory_mb  >= 0
    min_free_cpu_pct    0..100
    cpu_count           >= 1, or null for every logical CPU
    cpu_multiplier      > 0 and <= 16
    budget              {total, sweep_width, targeted_width}, each >= 1 or null
                        (null = derived, ``worker_policy.resolve_budget``)
    daemons             {<name>: {remote_edit: bool, ...}} -- changed locally only
    last_change         {by: <daemon name> | "local", at: ISO-8601 UTC} | null

A remote request is ``{"daemon": <name>, "set": {<field>: <value>}}`` (the
protocol adds a ``change_id`` the worker echoes back; it plays no part here).
It is all or nothing: any rejection leaves the config unchanged.

Rejections are ``{"code", "field", "detail"}`` objects (docs/test-worker-pool.md):

    unknown_field         the name is not a setting at all
    out_of_range          wrong type or outside the allowed range
    not_remote_editable   a real field a daemon may not change (daemons, last_change)
    remote_edit_disabled  the daemon's remote_edit switch is off
    daemon_not_registered the requesting daemon is not one of this worker's
    bad_request           the request itself is malformed
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import atomic, config
from . import worker_policy as wp

LOCAL = "local"
POLICY_FIELDS = (
    "mode", "min_idle_seconds", "min_free_memory_mb", "min_free_cpu_pct",
    "cpu_count", "cpu_multiplier", "budget",
)
BUDGET_FIELDS = ("total", "sweep_width", "targeted_width")
MAX_MULTIPLIER = 16.0


class ConfigError(ValueError):
    """The settings file cannot be used (unreadable or not valid)."""


def rejection(code: str, field: Optional[str], detail: str) -> Dict[str, Any]:
    return {"code": code, "field": field, "detail": detail}


NON_REMOTE_FIELDS = ("daemons", "last_change")


def path() -> Path:
    return config.launcher_home() / "worker" / "config.json"


def defaults() -> Dict[str, Any]:
    return {
        "mode": wp.DEFAULT_MODE,
        "min_idle_seconds": wp.DEFAULT_MIN_IDLE_SECONDS,
        "min_free_memory_mb": wp.DEFAULT_MIN_FREE_MEMORY_MB,
        "min_free_cpu_pct": wp.DEFAULT_MIN_FREE_CPU_PCT,
        "cpu_count": wp.logical_cpus(),
        "cpu_multiplier": wp.DEFAULT_CPU_MULTIPLIER,
        "budget": {"total": None, "sweep_width": None, "targeted_width": None},
        "daemons": {},
        "last_change": None,
    }


# ------------------------------------------------------------ validation


def _number(name: str, value: Any, lo: float, hi: Optional[float] = None,
            *, integer: bool = False, lo_open: bool = False) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: expected a number, got {value!r}")
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{name}: not a finite number")
    if integer:
        if int(value) != value:
            raise ValueError(f"{name}: expected a whole number, got {value!r}")
        value = int(value)
    if (value <= lo) if lo_open else (value < lo):
        raise ValueError(f"{name}: must be {'>' if lo_open else '>='} {lo}, got {value}")
    if hi is not None and value > hi:
        raise ValueError(f"{name}: must be <= {hi}, got {value}")
    return value


def validate_field(name: str, value: Any) -> Any:
    """The normalized value of one policy field, or ValueError."""
    if name == "mode":
        if value not in wp.MODES:
            raise ValueError(f"mode: must be one of {', '.join(wp.MODES)}, got {value!r}")
        return value
    if name in ("min_idle_seconds", "min_free_memory_mb"):
        return _number(name, value, 0)
    if name == "min_free_cpu_pct":
        return _number(name, value, 0, 100)
    if name == "cpu_count":
        return None if value is None else _number(name, value, 1, integer=True)
    if name == "cpu_multiplier":
        return _number(name, value, 0, MAX_MULTIPLIER, lo_open=True)
    if name == "budget":
        if not isinstance(value, dict):
            raise ValueError("budget: expected an object")
        unknown = sorted(set(value) - set(BUDGET_FIELDS))
        if unknown:
            raise ValueError(f"budget: unknown field(s) {', '.join(unknown)}")
        return {
            key: None if val is None else _number(f"budget.{key}", val, 1, integer=True)
            for key, val in value.items()
        }
    raise ValueError(f"unknown field {name!r}")


# ------------------------------------------------------- load and save


def normalize(raw: Any) -> Dict[str, Any]:
    """A complete, valid config from file content. Unknown top-level keys are
    dropped; a field that fails validation raises ConfigError."""
    if not isinstance(raw, dict):
        raise ConfigError("the settings file must hold a JSON object")
    out = defaults()
    for name in POLICY_FIELDS:
        if name not in raw:
            continue
        try:
            value = validate_field(name, raw[name])
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if name == "budget":
            out["budget"].update(value)
        else:
            out[name] = value
    daemons = raw.get("daemons") or {}
    if not isinstance(daemons, dict):
        raise ConfigError("daemons: expected an object")
    for dname, entry in daemons.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"daemons.{dname}: expected an object")
        entry = dict(entry)
        entry["remote_edit"] = bool(entry.get("remote_edit", True))
        out["daemons"][str(dname)] = entry
    last = raw.get("last_change")
    if isinstance(last, dict) and last.get("by") and last.get("at"):
        out["last_change"] = {"by": str(last["by"]), "at": str(last["at"])}
    return out


def load(file: Optional[Path] = None) -> Dict[str, Any]:
    """The settings; defaults when the file does not exist."""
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
    data = json.dumps(normalize(cfg), indent=2, ensure_ascii=False) + "\n"
    with atomic.scratch(file) as tmp:
        tmp.write_text(data, encoding="utf-8")
        atomic.replace(tmp, file)
    return file


def to_policy(cfg: Dict[str, Any]) -> wp.Policy:
    return wp.Policy(
        mode=cfg["mode"],
        min_idle_seconds=cfg["min_idle_seconds"],
        min_free_memory_mb=cfg["min_free_memory_mb"],
        min_free_cpu_pct=cfg["min_free_cpu_pct"],
        cpu_count=cfg["cpu_count"],
        cpu_multiplier=cfg["cpu_multiplier"],
        budget=wp.Budget(**cfg["budget"]),
    )


# ------------------------------------------------------------- changes


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _apply(cfg: Dict[str, Any], values: Dict[str, Any], by: str,
           now: Optional[str]) -> Dict[str, Any]:
    new = copy.deepcopy(cfg)
    for name, value in values.items():
        if name == "budget":
            new["budget"].update(value)
        else:
            new[name] = value
    if any(new[k] != cfg[k] for k in POLICY_FIELDS):
        new["last_change"] = {"by": by, "at": now or _now()}
    return new


def _validate_set(values: Any) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if not isinstance(values, dict) or not values:
        return {}, [rejection("bad_request", "set", "set: expected a non-empty object")]
    clean: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []
    for name, value in values.items():
        if name in NON_REMOTE_FIELDS:
            errors.append(rejection("not_remote_editable", name, f"{name}: cannot be changed this way"))
        elif name not in POLICY_FIELDS:
            errors.append(rejection("unknown_field", str(name), f"{name}: not a setting"))
        else:
            try:
                clean[name] = validate_field(name, value)
            except ValueError as exc:
                errors.append(rejection("out_of_range", name, str(exc)))
    return clean, errors


def apply_local_change(cfg: Dict[str, Any], values: Dict[str, Any], *,
                       now: Optional[str] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The owner's edit (CLI, localhost page). Same validation as a remote
    request; all or nothing."""
    clean, errors = _validate_set(values)
    if errors:
        return cfg, errors
    return _apply(cfg, clean, LOCAL, now), []


def apply_remote_change(cfg: Dict[str, Any], request: Any, *,
                        now: Optional[str] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """An approved daemon's change request. Returns ``(new config, rejections)``;
    with any rejection the returned config is the input, unchanged."""
    if not isinstance(request, dict):
        return cfg, [rejection("bad_request", None, "request: expected an object")]
    daemon = request.get("daemon")
    if not isinstance(daemon, str) or not daemon.strip() or daemon == LOCAL:
        return cfg, [rejection("bad_request", "daemon", "daemon: a daemon name is required")]
    entry = cfg["daemons"].get(daemon)
    if entry is None:
        return cfg, [rejection("daemon_not_registered", "daemon",
                               f"daemon {daemon!r} is not registered with this worker")]
    if not entry.get("remote_edit", True):
        return cfg, [rejection("remote_edit_disabled", None,
                               f"remote edit is off for daemon {daemon!r}")]
    clean, errors = _validate_set(request.get("set"))
    if errors:
        return cfg, errors
    return _apply(cfg, clean, daemon, now), []


def set_remote_edit(cfg: Dict[str, Any], daemon: str, allowed: bool) -> Dict[str, Any]:
    """Local switch: may ``daemon`` change the policy remotely?"""
    if daemon not in cfg["daemons"]:
        raise KeyError(daemon)
    new = copy.deepcopy(cfg)
    new["daemons"][daemon]["remote_edit"] = bool(allowed)
    return new


def remote_view(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """What the worker reports to a daemon after a change: the applied policy
    and the last change, without the daemon list."""
    view = {k: copy.deepcopy(cfg[k]) for k in POLICY_FIELDS}
    view["last_change"] = copy.deepcopy(cfg["last_change"])
    return view
