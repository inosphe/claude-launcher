"""Peer operations: what one mesh member may do to another member's checkout.

A member on another machine cannot read that machine's files or run git
there, so the mesh carries three read-side operations over the same
authenticated peer links its messages already ride (``/peer/*`` bridged by
the relay, one link token per edge — see ``MeshManager._check_link_token``):

- **file** — one file, read from inside the target session's working
  directory. The path is resolved and must stay under that directory once
  symlinks are followed; anything else is refused before a byte is read.
- **git** — a read-only git query (``status`` / ``diff`` / ``log`` /
  ``show`` / ``branch``) in that directory. Only the operations named here
  run, and every argument is a typed field, never a free option string, so
  a caller cannot smuggle ``--output`` or a second command through.
- **lease** — the coordination primitive. Two members that edit the same
  file on two machines have no shared filesystem lock, so the mesh's
  authority (``peers[0]``, the one daemon that already sequences every
  message) keeps a registry of ``key -> holder`` with a TTL. Acquire
  succeeds when the key is free or expired, is idempotent for its holder,
  and otherwise reports who holds it and until when -- or, with ``wait``,
  queues the caller (FIFO) and grants it the key when it is given back.
  Every grant carries a per-key token that only grows (fencing); an expired
  lease is handed on (``on_expire: release``) or kept ``stalled`` while its
  bound process / window grant may still run (``stall``, the default for
  ``ue-heavy@*``). Keys are plain strings by convention
  (``path:<repo-relative>``, ``issue:<id>``, ``<resource>@<machine>``); only
  the ``@<machine>`` suffix is read, and only to record the key's owner.
  Each mesh has its own registry: the same key in two meshes does not
  exclude each other (claunch-0fm1r.1).

This module is the pure part: no mesh, no transport. ``MeshManager`` resolves
handles to sessions and machines, checks the member graph, and routes a call
locally or across a link; the functions here take a directory and answer.
"""

from __future__ import annotations

import fnmatch
import hashlib
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

#: Default and hard cap on bytes handed back by :func:`read_file` — the reply
#: is one JSON document over a bridged stream, and the caller is an agent
#: whose context the bytes are typed into.
FILE_DEFAULT_MAX = 64 * 1024
FILE_HARD_MAX = 1024 * 1024
#: git output cap, same reasoning.
GIT_OUTPUT_MAX = 256 * 1024
GIT_TIMEOUT = 20.0

#: Lease TTL bounds (seconds). A lease with no renewal must expire on its
#: own: the holder may have been killed mid-edit, and a key held forever by
#: a dead session is the deadlock this primitive exists to prevent.
LEASE_DEFAULT_TTL = 15 * 60
LEASE_MAX_TTL = 60 * 60
#: How long a waiter stays in a key's queue at most (seconds).
LEASE_MAX_WAIT = 60 * 60
#: The holder is told this many seconds before its lease expires (only for
#: a lease taken for longer than that).
LEASE_WARN_BEFORE = 10 * 60
#: A stalled key nobody settled for this long goes to the user as well.
LEASE_STALL_ESCALATE = 10 * 60
#: What an expired lease does: ``release`` hands the key on, ``stall`` keeps
#: it (stalled) while its bound process / window grant may still be running.
LEASE_POLICIES = ("release", "stall")
#: Keys whose default ``on_expire`` is ``stall`` (fnmatch patterns): a heavy
#: build machine slot must not be handed to the next job while the last one
#: may still be running on it.
LEASE_STALL_PATTERNS = ("ue-heavy@*",)
#: ``leases.json`` document version (the old file is a flat key -> lease map).
LEASE_FILE_VERSION = 2

GIT_OPS = ("status", "diff", "log", "show", "branch")
#: Which typed arguments each operation reads. Anything else in ``args`` is
#: refused rather than ignored, so a typo does not silently change the query.
GIT_ARGS: Dict[str, tuple] = {
    "status": ("paths",),
    "diff": ("base", "head", "paths", "stat", "cached"),
    "log": ("n", "range", "paths"),
    "show": ("ref", "stat"),
    "branch": (),
}
_REF_MAX = 200


class OpsError(Exception):
    """A refused or failed peer operation (bad path, unknown op, git error)."""


class LeaseHeld(OpsError):
    """Acquire refused: another holder has the key."""

    def __init__(self, lease: dict) -> None:
        super().__init__(
            f"lease {lease['key']!r} is held by {lease['holder']!r} "
            f"until {lease['expires_at']}"
        )
        self.lease = lease


class StaleToken(OpsError):
    """A renew / release / check carried a token that is not the key's
    current grant: the key was handed on since that token was issued."""

    def __init__(self, lease: dict, token: int) -> None:
        super().__init__(
            f"token {token} on {lease['key']!r} is stale: the current grant is "
            f"token {lease.get('token')} held by {lease['holder']!r}"
        )
        self.lease = lease
        self.token = token


def default_on_expire(key: str) -> str:
    """``stall`` for keys matching :data:`LEASE_STALL_PATTERNS`, else ``release``."""
    return "stall" if any(fnmatch.fnmatchcase(key, p) for p in LEASE_STALL_PATTERNS) else "release"


def key_owner(key: str) -> str:
    """The machine named after the last ``@`` of a key (``ue-heavy@pc1`` ->
    ``pc1``), or "". Recorded and shown only: the mesh authority still
    decides every key (claunch-0fm1r.1 decision d-owner)."""
    head, sep, tail = str(key).rpartition("@")
    if not sep or not head or not tail or "/" in tail or ":" in tail:
        return ""
    return tail


# --------------------------------------------------------------------------- #
# file
# --------------------------------------------------------------------------- #
def _sandbox(cwd: str, rel: str) -> Path:
    """``rel`` resolved under ``cwd``, or :class:`OpsError`.

    Both sides are resolved (symlinks followed) before the containment check,
    so a link inside the checkout that points outside it is refused the same
    as ``../``. An absolute ``rel`` is accepted only when it already lies
    under ``cwd`` — a caller that copied a path from ``git status`` output on
    the other machine should not have to relativise it first.
    """
    if not cwd:
        raise OpsError("the target session has no working directory")
    if not rel or not str(rel).strip():
        raise OpsError("'path' is required")
    root = Path(cwd).resolve()
    candidate = Path(rel)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        target = candidate.resolve()
    except OSError as exc:
        raise OpsError(f"cannot resolve {rel!r}: {exc}") from None
    try:
        target.relative_to(root)
    except ValueError:
        raise OpsError(
            f"{rel!r} is outside the session's working directory"
        ) from None
    return target


def read_file(cwd: str, path: str, *, max_bytes: Optional[int] = None) -> dict:
    """Read one file from under ``cwd``.

    Returns ``{path, size, content, truncated, sha256, encoding}`` where
    ``path`` is the resolved path relative to ``cwd`` (forward slashes),
    ``sha256`` is over the WHOLE file even when the content was cut, so the
    reader can tell "same file" from "same prefix", and ``encoding`` is
    ``utf-8`` or ``base64`` (binary content is not typed into a terminal).

    Two fields are added in the shared transfer shape (claunch-xd5bn.1,
    file_carry) and the six above keep their names and meaning: ``bytes``,
    the length of what ``content`` carries, and ``content_sha256``, the digest
    of those bytes. When ``truncated`` they differ from ``size`` and
    ``sha256``, which is how a reader knows the content is not the file.
    """
    limit = FILE_DEFAULT_MAX if not max_bytes else min(int(max_bytes), FILE_HARD_MAX)
    if limit <= 0:
        raise OpsError("'max_bytes' must be positive")
    target = _sandbox(cwd, path)
    if target.is_dir():
        raise OpsError(f"{path!r} is a directory")
    if not target.is_file():
        raise OpsError(f"{path!r} does not exist")
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise OpsError(f"cannot read {path!r}: {exc}") from None
    digest = hashlib.sha256(raw).hexdigest()
    cut = raw[:limit]
    try:
        content = cut.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        import base64

        content = base64.b64encode(cut).decode("ascii")
        encoding = "base64"
    return {
        "path": target.relative_to(Path(cwd).resolve()).as_posix(),
        "size": len(raw),
        "content": content,
        "truncated": len(raw) > limit,
        "sha256": digest,
        "encoding": encoding,
        "bytes": len(cut),
        "content_sha256": hashlib.sha256(cut).hexdigest(),
    }


def read_chunk(cwd: str, path: str, offset, length, *, size=None,
               mtime_ns=None) -> dict:
    """One piece of a file under ``cwd`` for a chunked fetch (claunch-xd5bn.1).

    The path rule is :func:`read_file`'s (the sandbox); the piece rules --
    offset and length as read positions only, the per-piece cap, the
    changed-file refusal -- are ``file_carry.read_chunk``'s. Answers its
    result plus the cwd-relative ``path``.
    """
    from .. import file_carry

    target = _sandbox(cwd, path)
    if target.is_dir():
        raise OpsError(f"{path!r} is a directory")
    if not target.is_file():
        raise OpsError(f"{path!r} does not exist")
    try:
        answer = file_carry.read_chunk(str(target), offset, length,
                                       size=size, mtime_ns=mtime_ns)
    except file_carry.CarryError as exc:
        raise OpsError(str(exc)) from None
    except OSError as exc:
        raise OpsError(f"cannot read {path!r}: {exc}") from None
    answer["path"] = target.relative_to(Path(cwd).resolve()).as_posix()
    return answer


# --------------------------------------------------------------------------- #
# git (read-only)
# --------------------------------------------------------------------------- #
def _ref(value, what: str) -> str:
    """A git revision argument that cannot be read as an option."""
    s = str(value or "").strip()
    if not s:
        raise OpsError(f"'{what}' is required")
    if s.startswith("-") or len(s) > _REF_MAX or any(c.isspace() for c in s):
        raise OpsError(f"'{what}' is not a valid revision: {s!r}")
    return s


def _paths(cwd: str, value) -> List[str]:
    if value in (None, "", []):
        return []
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if s.startswith("-"):
            raise OpsError(f"path {s!r} looks like an option")
        # Must stay inside the checkout, same rule as file reads.
        _sandbox(cwd, s)
        out.append(s)
    return out


def git_argv(cwd: str, op: str, args: Optional[dict] = None) -> List[str]:
    """The argv (after ``git``) for a whitelisted read-only query.

    Separated from running it so the tests can check exactly what would be
    executed, and so a refused argument fails before any process starts.
    """
    args = dict(args or {})
    if op not in GIT_OPS:
        raise OpsError(
            f"unknown git op {op!r} (allowed: {', '.join(GIT_OPS)})"
        )
    unknown = sorted(set(args) - set(GIT_ARGS[op]))
    if unknown:
        raise OpsError(
            f"git {op} does not take {', '.join(unknown)} "
            f"(allowed: {', '.join(GIT_ARGS[op]) or 'nothing'})"
        )
    if op == "status":
        argv = ["status", "--porcelain=v1", "--branch", "--untracked-files=all"]
        paths = _paths(cwd, args.get("paths"))
        return argv + (["--", *paths] if paths else [])
    if op == "diff":
        argv = ["diff", "--no-color", "--no-ext-diff"]
        if args.get("stat"):
            argv.append("--stat")
        if args.get("cached"):
            argv.append("--cached")
        base = args.get("base")
        head = args.get("head")
        if base:
            argv.append(_ref(base, "base"))
        if head:
            if not base:
                raise OpsError("'head' needs 'base'")
            argv.append(_ref(head, "head"))
        paths = _paths(cwd, args.get("paths"))
        return argv + (["--", *paths] if paths else [])
    if op == "log":
        n = args.get("n", 20)
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise OpsError("'n' must be an integer") from None
        if not 1 <= n <= 500:
            raise OpsError("'n' must be between 1 and 500")
        argv = ["log", "--no-color", f"--max-count={n}",
                "--format=%h%x09%an%x09%aI%x09%s"]
        if args.get("range"):
            argv.append(_ref(args["range"], "range"))
        paths = _paths(cwd, args.get("paths"))
        return argv + (["--", *paths] if paths else [])
    if op == "show":
        argv = ["show", "--no-color", "--no-ext-diff", _ref(args.get("ref"), "ref")]
        if args.get("stat"):
            argv.append("--stat")
        return argv
    # branch
    return ["branch", "--no-color", "--list", "--format=%(HEAD)%09%(refname:short)%09%(objectname:short)"]


def git_query(cwd: str, op: str, args: Optional[dict] = None) -> dict:
    """Run one whitelisted read-only git query in ``cwd``.

    Returns ``{op, argv, rc, output, truncated}``. A non-zero exit is not an
    exception: ``output`` then carries git's own message, which is what the
    caller wants to read (an unknown ref, not a repository, ...).
    """
    if not cwd:
        raise OpsError("the target session has no working directory")
    argv = git_argv(cwd, op, args)
    try:
        proc = subprocess.run(
            ["git", *argv],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise OpsError(f"git {op} did not finish within {GIT_TIMEOUT:.0f}s") from None
    except FileNotFoundError:
        raise OpsError("git is not on PATH on the target machine") from None
    except OSError as exc:
        raise OpsError(f"cannot run git: {exc}") from None
    text = proc.stdout if proc.returncode == 0 else (proc.stdout + proc.stderr)
    truncated = len(text) > GIT_OUTPUT_MAX
    return {
        "op": op,
        "argv": argv,
        "rc": proc.returncode,
        "output": text[:GIT_OUTPUT_MAX],
        "truncated": truncated,
    }


# --------------------------------------------------------------------------- #
# leases
# --------------------------------------------------------------------------- #
class LeaseRegistry:
    """``key -> lease`` with expiry, a FIFO queue per key and fencing tokens;
    the mesh authority owns one per mesh.

    A lease is ``{key, holder, note, acquired_at, expires_at, renewals,
    token, on_expire, bind, owner, state, ...}`` with times as epoch seconds.
    ``now`` is injectable so the tests do not sleep.

    - **queue** — ``acquire(wait=True)`` on a held key puts the caller at the
      end of that key's queue instead of refusing it. Whenever the key is
      given back (release, expiry, a holder's session ending, a forced
      release) the first waiter is granted it on the spot.
    - **token** — every grant of a key takes the next number of that key's
      counter (never reused, persisted), so work stamped with an old token
      can be told from the current holder's (:meth:`check`, and ``token``
      on :meth:`renew` / :meth:`release`).
    - **on_expire** — ``release`` (the old behaviour: an expired lease is
      gone) or ``stall``: an expired lease whose bound process or window
      grant may still be running is not handed on; it turns ``stalled``
      until the holder renews or releases, the bound target is seen gone,
      or the arbiter forces it (:meth:`force_release`).
    - **events** — every write that changes who holds or waits appends an
      event; the daemon drains them (:meth:`drain_events`) and tells the
      sessions. The registry itself sends nothing.
    """

    def __init__(
        self, leases: Optional[Dict[str, dict]] = None, *,
        queues: Optional[Dict[str, List[dict]]] = None,
        tokens: Optional[Dict[str, int]] = None,
    ) -> None:
        self._leases: Dict[str, dict] = dict(leases or {})
        self._queues: Dict[str, List[dict]] = {
            k: [dict(w) for w in v] for k, v in (queues or {}).items() if v
        }
        self._tokens: Dict[str, int] = {k: int(v) for k, v in (tokens or {}).items()}
        for key, lease in self._leases.items():
            # A lease from the old flat file has no token: number it now so
            # every live lease can be checked.
            if not lease.get("token"):
                lease["token"] = self._next_token(key)
            else:
                self._tokens[key] = max(self._tokens.get(key, 0), int(lease["token"]))
        self._events: List[dict] = []

    # -- persistence ------------------------------------------------------ #
    def to_dict(self) -> dict:
        return {
            "version": LEASE_FILE_VERSION,
            "leases": {k: dict(v) for k, v in self._leases.items()},
            "queues": {k: [dict(w) for w in v] for k, v in self._queues.items() if v},
            "tokens": dict(self._tokens),
        }

    @classmethod
    def from_dict(cls, doc) -> "LeaseRegistry":
        """Read ``leases.json``: the versioned document, or the old flat
        ``key -> lease`` map (no queues, no tokens)."""
        if not isinstance(doc, dict):
            return cls()
        if doc.get("version") == LEASE_FILE_VERSION and isinstance(doc.get("leases"), dict):
            raw, raw_q, raw_t = doc["leases"], doc.get("queues"), doc.get("tokens")
        else:
            raw, raw_q, raw_t = doc, {}, {}
        good = {}
        for key, entry in raw.items():
            if isinstance(entry, dict) and entry.get("holder"):
                good[str(key)] = dict(entry)
        queues: Dict[str, List[dict]] = {}
        if isinstance(raw_q, dict):
            for key, waiters in raw_q.items():
                if isinstance(waiters, list):
                    ok = [dict(w) for w in waiters if isinstance(w, dict) and w.get("holder")]
                    if ok:
                        queues[str(key)] = ok
        tokens: Dict[str, int] = {}
        if isinstance(raw_t, dict):
            for key, n in raw_t.items():
                try:
                    tokens[str(key)] = int(n)
                except (TypeError, ValueError):
                    continue
        return cls(good, queues=queues, tokens=tokens)

    # -- helpers ---------------------------------------------------------- #
    @staticmethod
    def _expired(lease: dict, now: float) -> bool:
        return float(lease.get("expires_at") or 0) <= now

    @classmethod
    def state_of(cls, lease: dict, now: float) -> Optional[str]:
        """``held``, ``stalled``, or None when the lease is gone.

        An expired ``release`` lease is gone. An expired ``stall`` lease
        with a bound target is ``stalled`` until something settles it; one
        with nothing bound has nothing to wait for and is gone as well.
        """
        if not cls._expired(lease, now) and lease.get("state") != "stalled":
            return "held"
        if lease.get("on_expire") == "stall" and lease.get("bind"):
            return "stalled"
        return None

    def _next_token(self, key: str) -> int:
        n = self._tokens.get(key, 0) + 1
        self._tokens[key] = n
        return n

    def _emit(self, event: str, key: str, **fields) -> None:
        self._events.append({"event": event, "key": key, **fields})

    def drain_events(self) -> List[dict]:
        """The events since the last drain, oldest first (and forget them)."""
        out, self._events = self._events, []
        return out

    @staticmethod
    def _ttl(ttl) -> float:
        if ttl in (None, ""):
            return float(LEASE_DEFAULT_TTL)
        try:
            ttl = float(ttl)
        except (TypeError, ValueError):
            raise OpsError("'ttl' must be a number of seconds") from None
        if ttl <= 0:
            raise OpsError("'ttl' must be positive")
        return min(ttl, float(LEASE_MAX_TTL))

    @staticmethod
    def _wait(wait_ttl) -> float:
        if wait_ttl in (None, ""):
            return float(LEASE_MAX_WAIT)
        try:
            wait_ttl = float(wait_ttl)
        except (TypeError, ValueError):
            raise OpsError("'wait_ttl' must be a number of seconds") from None
        if wait_ttl <= 0:
            raise OpsError("'wait_ttl' must be positive")
        return min(wait_ttl, float(LEASE_MAX_WAIT))

    @staticmethod
    def _policy(key: str, on_expire) -> str:
        if on_expire in (None, ""):
            return default_on_expire(key)
        if on_expire not in LEASE_POLICIES:
            raise OpsError(
                f"'on_expire' must be one of {', '.join(LEASE_POLICIES)}, not {on_expire!r}"
            )
        return str(on_expire)

    @staticmethod
    def _bind(bind) -> Optional[dict]:
        """``{machine, pid, pid_start?}`` or ``{machine, window_grant}``."""
        if not bind:
            return None
        if not isinstance(bind, dict):
            raise OpsError("'bind' must be an object")
        machine = str(bind.get("machine") or "").strip()
        if not machine:
            raise OpsError("'bind' needs the machine the bound target runs on")
        out: dict = {"machine": machine}
        if bind.get("window_grant"):
            out["window_grant"] = str(bind["window_grant"])
        elif bind.get("pid") not in (None, ""):
            try:
                out["pid"] = int(bind["pid"])
            except (TypeError, ValueError):
                raise OpsError("'bind.pid' must be an integer") from None
            if bind.get("pid_start") not in (None, ""):
                out["pid_start"] = str(bind["pid_start"])
        else:
            raise OpsError("'bind' needs a pid or a window_grant")
        return out

    def _new_lease(
        self, key: str, holder: str, *, ttl: float, note: str, on_expire: str,
        bind: Optional[dict], now: float,
    ) -> dict:
        lease = {
            "key": key,
            "holder": holder,
            "note": str(note or ""),
            "acquired_at": now,
            "expires_at": now + ttl,
            "ttl": ttl,
            "renewals": 0,
            "renewed_at": None,
            "token": self._next_token(key),
            "on_expire": on_expire,
            "bind": bind,
            "owner": key_owner(key),
            "state": "held",
            "warned": False,
        }
        self._leases[key] = lease
        return lease

    def _grant_next(self, key: str, now: float) -> Optional[dict]:
        """Give a free ``key`` to its first live waiter, if any."""
        queue = self._queues.get(key) or []
        while queue:
            waiter = queue.pop(0)
            if float(waiter.get("wait_until") or 0) <= now:
                self._emit("wait_timeout", key, holder=waiter["holder"], waiter=dict(waiter))
                continue
            lease = self._new_lease(
                key, waiter["holder"], ttl=float(waiter.get("ttl") or LEASE_DEFAULT_TTL),
                note=waiter.get("note") or "", on_expire=waiter.get("on_expire")
                or default_on_expire(key), bind=waiter.get("bind"), now=now,
            )
            lease["waited"] = now - float(waiter.get("queued_at") or now)
            self._emit("granted", key, holder=lease["holder"], lease=dict(lease))
            break
        if not queue:
            self._queues.pop(key, None)
        return self._leases.get(key)

    def _drop(self, key: str, now: float, *, event: str, **fields) -> None:
        lease = self._leases.pop(key, None)
        if lease is not None:
            self._emit(event, key, holder=lease["holder"], lease=dict(lease), **fields)
        self._grant_next(key, now)

    def _settle(self, key: str, now: float, alive=None) -> None:
        """Bring ``key`` up to ``now``: an expired lease is dropped (and the
        key handed on) or turned stalled, per its ``on_expire``.

        ``alive(bind)`` answers True / False / None (cannot tell); without it
        every bound target counts as cannot-tell, which keeps a stall key.
        """
        lease = self._leases.get(key)
        if lease is None:
            if self._queues.get(key):
                self._grant_next(key, now)
            return
        if not self._expired(lease, now) and lease.get("state") != "stalled":
            return
        bind = lease.get("bind")
        verdict = alive(bind) if (alive is not None and bind) else None
        if lease.get("on_expire") == "stall" and bind and verdict is not False:
            lease["alive"] = verdict
            if lease.get("state") != "stalled":
                lease["state"] = "stalled"
                lease["stalled_at"] = now
                self._emit(
                    "stalled", key, holder=lease["holder"], lease=dict(lease),
                    waiters=[w["holder"] for w in self._queues.get(key, [])],
                )
            return
        if lease.get("state") == "stalled":
            self._drop(key, now, event="expired", reason="bound target gone")
        else:
            self._drop(
                key, now, event="expired",
                reason="bound target gone" if verdict is False else "ttl",
                unanswered=bool(lease.get("warned")),
            )

    # -- queries ---------------------------------------------------------- #
    def get(self, key: str, *, now: Optional[float] = None) -> Optional[dict]:
        """The live (held or stalled) lease on ``key``, or None."""
        now = time.time() if now is None else now
        lease = self._leases.get(key)
        if lease is None:
            return None
        state = self.state_of(lease, now)
        if state is None:
            return None
        return {**lease, "state": state}

    def list(self, *, now: Optional[float] = None, holder: str = "") -> List[dict]:
        """Live leases, oldest first; ``holder`` narrows to one member."""
        now = time.time() if now is None else now
        out = []
        for v in self._leases.values():
            state = self.state_of(v, now)
            if state is None or (holder and v["holder"] != holder):
                continue
            out.append({**v, "state": state})
        out.sort(key=lambda v: (float(v["acquired_at"]), v["key"]))
        return out

    def waiters(self, key: str, *, now: Optional[float] = None) -> List[dict]:
        """``key``'s queue, first in line first (timed-out waiters left out)."""
        now = time.time() if now is None else now
        return [
            {**w, "position": i + 1}
            for i, w in enumerate(
                w for w in self._queues.get(key, [])
                if float(w.get("wait_until") or 0) > now
            )
        ]

    def table(self, *, now: Optional[float] = None) -> List[dict]:
        """Every key with a live lease or a queue: the lease (or None) and
        its waiters — the lock screen's rows."""
        now = time.time() if now is None else now
        keys = set(self._leases) | set(self._queues)
        rows = []
        for key in sorted(keys):
            lease = self.get(key, now=now)
            waiting = self.waiters(key, now=now)
            if lease is None and not waiting:
                continue
            rows.append({"key": key, "owner": key_owner(key), "lease": lease,
                         "waiters": waiting, "token": self._tokens.get(key, 0)})
        return rows

    def check(self, key: str, token, *, now: Optional[float] = None) -> dict:
        """Is ``token`` the current grant of ``key``? (fencing check)"""
        now = time.time() if now is None else now
        try:
            token = int(token)
        except (TypeError, ValueError):
            raise OpsError("'token' must be an integer") from None
        lease = self.get(key, now=now)
        current = lease["token"] if lease else None
        return {
            "key": key, "token": token, "valid": current == token,
            "current_token": current, "holder": lease["holder"] if lease else None,
            "state": lease["state"] if lease else "free",
        }

    def _check_token(self, current: dict, token) -> None:
        if token in (None, ""):
            return
        try:
            token = int(token)
        except (TypeError, ValueError):
            raise OpsError("'token' must be an integer") from None
        if int(current.get("token") or 0) != token:
            raise StaleToken(current, token)

    # -- writes ----------------------------------------------------------- #
    def acquire(
        self, key: str, holder: str, *, ttl=None, note: str = "",
        now: Optional[float] = None, wait: bool = False, wait_ttl=None,
        on_expire=None, bind=None,
    ) -> dict:
        """Take ``key`` for ``holder``.

        Free or expired: a fresh lease with the next token. Already ours: the
        deadline is pushed out (same as :meth:`renew`), so a holder that
        re-acquires by habit is not refused its own key. Someone else's and
        live: :class:`LeaseHeld`, carrying the lease so the caller can see
        who and until when — or, with ``wait``, a queue entry
        ``{state: "queued", position, wait_until, ...}``. A waiter that asks
        again keeps its place.
        """
        key = str(key or "").strip()
        holder = str(holder or "").strip()
        if not key:
            raise OpsError("'key' is required")
        if not holder:
            raise OpsError("a lease needs a holder")
        now = time.time() if now is None else now
        ttl = self._ttl(ttl)
        policy = self._policy(key, on_expire)
        bound = self._bind(bind)
        self._settle(key, now)
        current = self._leases.get(key)
        if current is not None and self.state_of(current, now) is not None:
            if current["holder"] != holder:
                if not wait:
                    raise LeaseHeld({**current, "state": self.state_of(current, now)})
                return self._enqueue(
                    key, holder, ttl=ttl, note=note, on_expire=policy, bind=bound,
                    wait_ttl=wait_ttl, now=now, held_by=current,
                )
            self._renew_in_place(current, ttl=ttl, now=now)
            if note:
                current["note"] = str(note)
            if on_expire not in (None, ""):
                current["on_expire"] = policy
            if bound is not None:
                current["bind"] = bound
            return dict(current)
        queue = self._queues.get(key) or []
        if queue and queue[0]["holder"] != holder:
            # Free only for an instant (a grant is pending a settle): the
            # line is first come, first served.
            if not wait:
                raise OpsError(f"{key!r} is being handed to the first waiter")
            return self._enqueue(
                key, holder, ttl=ttl, note=note, on_expire=policy, bind=bound,
                wait_ttl=wait_ttl, now=now, held_by=None,
            )
        if queue:
            queue.pop(0)
            if not queue:
                self._queues.pop(key, None)
        self._leases.pop(key, None)
        return dict(self._new_lease(
            key, holder, ttl=ttl, note=note, on_expire=policy, bind=bound, now=now,
        ))

    def _enqueue(
        self, key: str, holder: str, *, ttl: float, note: str, on_expire: str,
        bind: Optional[dict], wait_ttl, now: float, held_by: Optional[dict],
    ) -> dict:
        queue = self._queues.setdefault(key, [])
        for i, w in enumerate(queue):
            if w["holder"] == holder:
                return {**w, "state": "queued", "position": i + 1,
                        "held_by": held_by["holder"] if held_by else None,
                        "lease": dict(held_by) if held_by else None, "already": True}
        waiter = {
            "key": key, "holder": holder, "note": str(note or ""), "ttl": ttl,
            "on_expire": on_expire, "bind": bind, "queued_at": now,
            "wait_until": now + self._wait(wait_ttl),
        }
        queue.append(waiter)
        self._emit("queued", key, holder=holder, waiter=dict(waiter),
                   position=len(queue),
                   held_by=held_by["holder"] if held_by else None)
        return {**waiter, "state": "queued", "position": len(queue),
                "held_by": held_by["holder"] if held_by else None,
                "lease": dict(held_by) if held_by else None}

    def _renew_in_place(self, current: dict, *, ttl: float, now: float) -> None:
        current["expires_at"] = now + ttl
        current["ttl"] = ttl
        current["renewals"] = int(current.get("renewals") or 0) + 1
        current["renewed_at"] = now
        current["warned"] = False
        if current.get("state") == "stalled":
            current["state"] = "held"
            current.pop("stalled_at", None)
            current.pop("escalated", None)
            self._emit("revived", current["key"], holder=current["holder"],
                       lease=dict(current))

    def renew(
        self, key: str, holder: str, *, ttl=None, now: Optional[float] = None,
        token=None,
    ) -> dict:
        """Push the deadline of a lease ``holder`` already has (a stalled
        one included: renewing it is the holder answering)."""
        now = time.time() if now is None else now
        current = self._leases.get(key)
        if current is None or self.state_of(current, now) is None:
            raise OpsError(f"no live lease on {key!r} to renew")
        if current["holder"] != holder:
            raise LeaseHeld({**current, "state": self.state_of(current, now)})
        self._check_token(current, token)
        self._renew_in_place(current, ttl=self._ttl(ttl), now=now)
        return dict(current)

    def release(
        self, key: str, holder: str, *, now: Optional[float] = None, token=None,
    ) -> dict:
        """Give ``key`` back. Only the holder may; an expired lease is gone
        already and releasing it is a no-op that says so. A waiter that
        releases leaves the queue. The first waiter, if any, is granted the
        key (``granted_to``)."""
        now = time.time() if now is None else now
        key = str(key or "").strip()
        holder = str(holder or "").strip()
        current = self._leases.get(key)
        if current is None or self.state_of(current, now) is None:
            left = self._leave_queue(key, holder)
            self._settle(key, now)
            out = {"key": key, "released": False, "reason": "not held"}
            if left:
                out.update(reason="left the queue", left_queue=True)
            return out
        if current["holder"] != holder:
            if self._leave_queue(key, holder):
                return {"key": key, "released": False, "reason": "left the queue",
                        "left_queue": True}
            raise LeaseHeld({**current, "state": self.state_of(current, now)})
        self._check_token(current, token)
        self._leases.pop(key, None)
        nxt = self._grant_next(key, now)
        out = {"key": key, "released": True, "holder": holder}
        if nxt is not None:
            out["granted_to"] = nxt["holder"]
        return out

    def _leave_queue(self, key: str, holder: str) -> bool:
        queue = self._queues.get(key) or []
        keep = [w for w in queue if w["holder"] != holder]
        if len(keep) == len(queue):
            return False
        if keep:
            self._queues[key] = keep
        else:
            self._queues.pop(key, None)
        return True

    def force_release(
        self, key: str, by: str, *, reason: str = "", now: Optional[float] = None,
    ) -> dict:
        """The arbiter (the holder's parent, or a person) takes ``key`` from
        its holder; the first waiter is granted it. Who may call this is the
        daemon's check, not the registry's."""
        now = time.time() if now is None else now
        current = self._leases.get(key)
        if current is None or self.state_of(current, now) is None:
            self._settle(key, now)
            return {"key": key, "released": False, "reason": "not held"}
        holder = current["holder"]
        self._drop(key, now, event="forced", by=str(by or ""), reason=str(reason or ""))
        nxt = self._leases.get(key)
        out = {"key": key, "released": True, "holder": holder, "forced_by": by}
        if nxt is not None:
            out["granted_to"] = nxt["holder"]
        return out

    def holder_gone(self, holder: str, alive=None, *, now: Optional[float] = None) -> List[str]:
        """``holder``'s session ended (or the member left the mesh).

        Its queue places go. Its ``release`` keys are handed on now. Its
        ``stall`` keys are handed on when nothing is bound or the bound
        target is seen gone; a bound target that is alive or cannot be
        checked keeps the key, stalled, for the arbiter. Returns the keys
        given back.
        """
        now = time.time() if now is None else now
        for key in list(self._queues):
            self._leave_queue(key, holder)
        dropped = []
        for key, lease in list(self._leases.items()):
            if lease.get("holder") != holder:
                continue
            bind = lease.get("bind")
            verdict = alive(bind) if (alive is not None and bind) else None
            if lease.get("on_expire") == "stall" and bind and verdict is not False:
                lease["alive"] = verdict
                if lease.get("state") != "stalled":
                    lease["state"] = "stalled"
                    lease["stalled_at"] = now
                    self._emit(
                        "stalled", key, holder=holder, lease=dict(lease),
                        reason="holder session ended",
                        waiters=[w["holder"] for w in self._queues.get(key, [])],
                    )
                continue
            self._drop(key, now, event="expired", reason="holder session ended")
            dropped.append(key)
        return dropped

    def release_all(self, holder: str, alive=None) -> List[str]:
        """Drop every lease ``holder`` has (a member left, its session died);
        same rule as :meth:`holder_gone`."""
        return self.holder_gone(holder, alive)

    def tick(self, now: Optional[float] = None, alive=None) -> List[dict]:
        """Advance every key to ``now`` and return the events since the last
        drain: grants, expiries, stalls, the warning ``LEASE_WARN_BEFORE``
        seconds before an expiry, timed-out waiters, and a stall nobody
        settled for ``LEASE_STALL_ESCALATE`` seconds (once)."""
        now = time.time() if now is None else now
        for key in list(self._queues):
            queue = self._queues.get(key) or []
            keep = []
            for w in queue:
                if float(w.get("wait_until") or 0) <= now:
                    self._emit("wait_timeout", key, holder=w["holder"], waiter=dict(w),
                               held_by=(self._leases.get(key) or {}).get("holder"))
                else:
                    keep.append(w)
            if keep:
                self._queues[key] = keep
            else:
                self._queues.pop(key, None)
        for key in sorted(set(self._leases) | set(self._queues)):
            self._settle(key, now, alive)
            lease = self._leases.get(key)
            if lease is None:
                continue
            if lease.get("state") == "stalled":
                if (not lease.get("escalated")
                        and now - float(lease.get("stalled_at") or now) >= LEASE_STALL_ESCALATE):
                    lease["escalated"] = True
                    self._emit("stall_escalate", key, holder=lease["holder"],
                               lease=dict(lease))
                continue
            left = float(lease["expires_at"]) - now
            if (not lease.get("warned") and left <= LEASE_WARN_BEFORE
                    and float(lease.get("ttl") or 0) > LEASE_WARN_BEFORE):
                lease["warned"] = True
                self._emit("expiring", key, holder=lease["holder"], lease=dict(lease),
                           seconds_left=left)
        return self.drain_events()

    def prune(self, *, now: Optional[float] = None) -> int:
        """Forget gone entries; returns how many were dropped. Keys with a
        queue are handed on rather than forgotten."""
        now = time.time() if now is None else now
        dead = [k for k, v in self._leases.items() if self.state_of(v, now) is None]
        for k in dead:
            if self._queues.get(k):
                self._settle(k, now)
            else:
                self._leases.pop(k, None)
        return len(dead)
