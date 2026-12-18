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
    min_free_disk_mb    >= 0 (default 15360): free disk the volume holding the
                        checkout slots needs before any lease, in every mode;
                        below it the worker first removes free slots, oldest
                        use first, then takes no lease (claunch-f4ucp). 0: off.
    slot_idle_days      >= 0 (default 7): a free checkout slot unused for this
                        many days is removed at ``worker run`` start and after a
                        lease gives its slot back. 0: never.
    cpu_count           >= 1, or null for every logical CPU
    cpu_multiplier      > 0 and <= 16
    uv_system_certs     true | false (default false): the workspace setup command
                        (``uv sync``) runs with ``UV_SYSTEM_CERTS=1``, for a machine
                        whose HTTPS goes through a TLS proxy with its own CA. The
                        test run's environment never gets it. A ``UV_SYSTEM_CERTS``
                        already in the worker's environment is left as it is. A lease
                        reads the value when it starts, so a change applies from the
                        next lease.
    allow_commands      true | false (default true): whether this worker runs the
                        requests that are not pytest (``claunch window run`` with
                        any other command, claunch-i5bqz.32, .38) for the
                        workspaces it serves, as the command a requester sends,
                        after the setup protocol. A pytest command is not one of
                        them: it runs as a pytest job whatever this says. An older
                        settings file's ``command_workspaces`` list is ignored (the
                        setting starts at its default, true) and is not written
                        again.
    budget              {total, sweep_width, targeted_width}, each >= 1 or null
                        (null = derived, ``worker_policy.resolve_budget``)
    daemons             {<name>: {remote_edit: bool, ...}} -- changed locally only.
                        The worker process keeps each daemon's connection here
                        too (``url`` or ``relay``, ``worker_id``,
                        ``enroll_secret``, ``token``, ``status``; see
                        ``worker_process``); :func:`public` hides the secrets.
    name                the worker's name on the daemons (1-64 of
                        [A-Za-z0-9._-]); null: the host name
    workspaces          {<name>: {path, clone_url?, remote?, setup?, python?}} -- the
                        local checkout a lease of that workspace runs in
    last_change         {by: <daemon name> | "local", at: ISO-8601 UTC} | null

Every writer -- the CLI, the settings page and ``claunch worker run`` -- is a
separate process doing load, change, save. :func:`update` does that under a
lock on ``config.lock`` and reads the file again inside it, so one writer
never saves over a field another one has just written (a page save erasing
the token the worker process received a moment before).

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

import contextlib
import copy
import json
import logging
import os
import re
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import atomic, config
from . import worker_policy as wp

LOCAL = "local"
POLICY_FIELDS = (
    "mode", "min_idle_seconds", "min_free_memory_mb", "min_free_cpu_pct",
    "min_free_disk_mb", "slot_idle_days", "cpu_count", "cpu_multiplier", "budget", "uv_system_certs", "allow_commands",
)
BUDGET_FIELDS = ("total", "sweep_width", "targeted_width")
MAX_MULTIPLIER = 16.0
#: Keys of a daemon entry that are secrets: never shown, never sent.
SECRET_KEYS = ("token", "enroll_secret")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
#: How long a writer waits for another process's write before giving up.
LOCK_TIMEOUT = 10.0

log = logging.getLogger(__name__)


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
        "min_free_disk_mb": wp.DEFAULT_MIN_FREE_DISK_MB,
        "slot_idle_days": wp.DEFAULT_SLOT_IDLE_DAYS,
        "cpu_count": wp.logical_cpus(),
        "cpu_multiplier": wp.DEFAULT_CPU_MULTIPLIER,
        "budget": {"total": None, "sweep_width": None, "targeted_width": None},
        "uv_system_certs": False,
        "allow_commands": True,
        "daemons": {},
        "workspaces": {},
        "name": None,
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
    if name in ("min_idle_seconds", "min_free_memory_mb", "min_free_disk_mb", "slot_idle_days"):
        return _number(name, value, 0)
    if name == "min_free_cpu_pct":
        return _number(name, value, 0, 100)
    if name == "cpu_count":
        return None if value is None else _number(name, value, 1, integer=True)
    if name == "cpu_multiplier":
        return _number(name, value, 0, MAX_MULTIPLIER, lo_open=True)
    if name == "uv_system_certs":
        if not isinstance(value, bool):
            raise ValueError(f"uv_system_certs: expected true or false, got {value!r}")
        return value
    if name == "allow_commands":
        if not isinstance(value, bool):
            raise ValueError(f"allow_commands: expected true or false, got {value!r}")
        return value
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


def validate_workspace(name: str, entry: Any) -> Dict[str, Any]:
    """A workspace entry: ``path`` (required), ``clone_url``, ``setup`` (the
    command list that prepares a checkout's test environment) and ``python``
    (the interpreter to run pytest with instead of the checkout's venv)."""
    if not isinstance(entry, dict):
        raise ValueError(f"workspaces.{name}: expected an object")
    path_ = entry.get("path")
    if not isinstance(path_, str) or not path_.strip():
        raise ValueError(f"workspaces.{name}.path: a directory is required")
    out: Dict[str, Any] = {"path": path_}
    for key in ("clone_url", "python", "remote"):
        if entry.get(key) is not None:
            if not isinstance(entry[key], str) or not entry[key].strip():
                raise ValueError(f"workspaces.{name}.{key}: expected text")
            out[key] = entry[key]
    if entry.get("setup") is not None:
        setup = entry["setup"]
        if (not isinstance(setup, list) or not setup
                or not all(isinstance(a, str) and a for a in setup)):
            raise ValueError(f"workspaces.{name}.setup: expected a non-empty list of strings")
        out["setup"] = list(setup)
    return out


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
        if "verify_tls" in entry and not isinstance(entry["verify_tls"], bool):
            raise ConfigError(f"daemons.{dname}.verify_tls: expected true or false")
        relay = entry.get("relay")
        if isinstance(relay, dict) and "verify_tls" in relay and not isinstance(relay["verify_tls"], bool):
            raise ConfigError(f"daemons.{dname}.relay.verify_tls: expected true or false")
        out["daemons"][str(dname)] = entry
    clash = relay_verify_clash(out["daemons"])
    if clash:
        raise ConfigError(clash)
    if raw.get("name") is not None:
        if not isinstance(raw["name"], str) or not NAME_RE.match(raw["name"]):
            raise ConfigError("name: 1-64 of [A-Za-z0-9._-]")
        out["name"] = raw["name"]
    workspaces = raw.get("workspaces") or {}
    if not isinstance(workspaces, dict):
        raise ConfigError("workspaces: expected an object")
    for wname, entry in workspaces.items():
        try:
            out["workspaces"][str(wname)] = validate_workspace(str(wname), entry)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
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
    """Write ``cfg``. The file holds worker tokens, so on POSIX it is
    readable by its owner only. A read-modify-write goes through
    :func:`update` instead."""
    file = file or path()
    data = json.dumps(normalize(cfg), indent=2, ensure_ascii=False) + "\n"
    with atomic.scratch(file) as tmp:
        tmp.write_text(data, encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        atomic.replace(tmp, file)
    return file


def lock_path(file: Optional[Path] = None) -> Path:
    file = file or path()
    return file.with_name(file.name.rsplit(".", 1)[0] + ".lock")


@contextlib.contextmanager
def locked(file: Optional[Path] = None, *, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """Hold the settings lock (``config.lock`` beside the file) against
    other processes: ``fcntl.flock`` on POSIX, ``msvcrt.locking`` on
    Windows. ConfigError when another process holds it for ``timeout``
    seconds: a lost update is worse than a refused one."""
    lock = lock_path(file)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            import msvcrt  # type: ignore[import-not-found]
        except ImportError:
            msvcrt = None  # type: ignore[assignment]
        if msvcrt is not None:
            def take() -> None:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def drop() -> None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def take() -> None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def drop() -> None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + timeout
        while True:
            try:
                take()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ConfigError(f"{lock} is held by another process") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                drop()
    finally:
        os.close(fd)


def update(change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
           file: Optional[Path] = None) -> Dict[str, Any]:
    """Read the file under the lock, apply ``change`` and save what it
    returns (``None``: nothing to save). Returns the config now in force.
    ``change`` sees the file as it is at this moment, not as the caller
    read it earlier, so a field another process wrote in between stays."""
    with locked(file):
        cfg = load(file)
        new = change(copy.deepcopy(cfg))
        if new is None:
            return cfg
        save(new, file)
        return normalize(new)


def public(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """``cfg`` without its secrets: the daemon entries' token and enroll
    secret and a relay's backend token become ``"set"`` (or are absent)."""
    out = copy.deepcopy(cfg)
    for entry in out.get("daemons", {}).values():
        for key in SECRET_KEYS:
            if entry.get(key):
                entry[key] = "set"
        relay = entry.get("relay")
        if isinstance(relay, dict) and relay.get("token"):
            relay["token"] = "set"
    return out


def worker_name(cfg: Dict[str, Any]) -> str:
    """The configured name, else the host name made fit for the protocol."""
    if cfg.get("name"):
        return cfg["name"]
    host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname() or "worker")[:64]
    return host or "worker"


def to_policy(cfg: Dict[str, Any]) -> wp.Policy:
    return wp.Policy(
        mode=cfg["mode"],
        min_idle_seconds=cfg["min_idle_seconds"],
        min_free_memory_mb=cfg["min_free_memory_mb"],
        min_free_cpu_pct=cfg["min_free_cpu_pct"],
        min_free_disk_mb=cfg["min_free_disk_mb"],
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


def effective_verify_tls(entry: Dict[str, Any]) -> bool:
    """Whether a daemon entry verifies its TLS certificate. The one reader:
    a relay entry's ``relay.verify_tls`` when it is set, else the entry's own
    ``verify_tls`` (the LAN address), else true. The uplink, ``worker daemons``
    and the settings page all read it through here."""
    relay = entry.get("relay")
    if isinstance(relay, dict) and "verify_tls" in relay:
        return bool(relay["verify_tls"])
    return bool(entry.get("verify_tls", True))


def relay_verify_clash(daemons: Dict[str, Any]) -> Optional[str]:
    """Why these daemons cannot coexist, or None. Relay daemons that share one
    (url, token) share one uplink, and the uplink is keyed by that pair plus
    verify_tls; two different verify_tls values on the pair would replace each
    other's uplink on every call. So they must agree."""
    seen: Dict[tuple, tuple] = {}
    for dname, entry in daemons.items():
        relay = entry.get("relay")
        if not isinstance(relay, dict) or not relay.get("url"):
            continue
        key = (relay.get("url"), relay.get("token"))
        verify = effective_verify_tls(entry)
        if key in seen and seen[key][1] != verify:
            return (f"daemons.{dname} and daemons.{seen[key][0]} use the same relay "
                    f"and token with different verify_tls; set the same value on both "
                    f"(claunch worker config daemon-verify-tls {dname} on|off, or "
                    f"add-daemon --no-verify-tls for a new entry)")
        seen.setdefault(key, (dname, verify))
    return None


def set_verify_tls(cfg: Dict[str, Any], daemon: str, verify: bool) -> Dict[str, Any]:
    """Local setting: whether ``daemon``'s certificate is verified. It is
    written where :func:`effective_verify_tls` reads it. Not a remote field:
    ``apply_remote_change`` rejects it (``daemons`` is in NON_REMOTE_FIELDS and
    ``verify_tls`` is not a policy field)."""
    if daemon not in cfg["daemons"]:
        raise KeyError(daemon)
    new = copy.deepcopy(cfg)
    entry = new["daemons"][daemon]
    if isinstance(entry.get("relay"), dict):
        entry["relay"]["verify_tls"] = bool(verify)
    else:
        entry["verify_tls"] = bool(verify)
    clash = relay_verify_clash(new["daemons"])
    if clash:
        raise ConfigError(clash)
    return new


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
