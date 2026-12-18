"""The remote terminal registry (claunch-supqt, docs/remote-terminal.md).

One per daemon (``app["terminal_hub"]``). It holds:

* terminals -- remote PCs that enrolled the way a pool worker does (a
  secret, a person's approval, a token handed out until first used);
* requests -- a session asking a person for one terminal;
* grants -- a person's yes: session x terminal, until a time, until the
  session ends, or without limit, revocable at any time;
* jobs -- one command each, queued for the terminal to take by long-poll,
  its output streamed back in chunks and its exit code at the end.

Every command is judged against the grants here before it is queued: a
session with no live grant is refused and nothing reaches the remote PC.

HTTP lives in :mod:`.terminal_api`; this module knows nothing of aiohttp so
the rules can be tested on their own. ``clock`` is injectable; ``notify(session,
message)`` types a block into a session; ``session_alive(name)`` answers
whether a session still runs; ``pool_lease(worker_name)`` says whether the
pool worker of that name holds a lease now (read only, the pool is not
touched).
"""

from __future__ import annotations

import asyncio
import codecs
import copy
import hashlib
import hmac
import json
import logging
import ntpath
import os
import posixpath
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import atomic
from ..terminal_redact import LineRedactor, redact

log = logging.getLogger(__name__)

PROTOCOL = 1
#: The long-poll ceiling (a relay call gives up at 30 s), as the pool's.
MAX_WAIT = 25.0
#: How long an exec call may wait for its job to end before it answers.
DEFAULT_EXEC_WAIT = 30.0
MAX_EXEC_WAIT = 120.0
DEFAULT_TIMEOUT = 600
MAX_TIMEOUT = 6 * 3600
MAX_COMMAND = 32 * 1024
#: A job's kept output; past it the output is counted and dropped.
MAX_OUTPUT = 4 * 1024 * 1024
#: One read of a job's output.
MAX_READ = 256 * 1024
#: The output head kept in the audit log (decision d-log).
AUDIT_HEAD = 2048
#: The audit fields a job carries (the log line adds terminal, times, head).
AUDIT_FIELDS = ("job_id", "session", "terminal_id", "shell", "cwd", "command", "state",
                "exit_code", "in_lease_slot", "pool_lease_active")
#: The dashboard's history: rows by default, at most, and the log tail read.
AUDIT_LIST = 50
AUDIT_LIST_MAX = 500
AUDIT_TAIL = 4 * 1024 * 1024
#: Finished jobs kept in the state file.
KEEP_JOBS = 200
MAX_PENDING = 32
#: A terminal is online while its last heartbeat is this recent.
ONLINE_FOR = 90.0

EXPIRIES = {"1h": 3600.0, "session": None, "forever": None}
SHELLS = ("powershell", "pwsh", "cmd", "bash", "sh", "zsh")
OS_NAMES = ("windows", "linux", "macos")
FINAL = ("done", "failed", "timeout", "cancelled", "lost")

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class TerminalError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_protocol(body: dict) -> None:
    if body.get("protocol") != PROTOCOL:
        raise TerminalError(400, "protocol_unsupported",
                            f"protocol {body.get('protocol')!r} is not supported "
                            f"(this daemon speaks {PROTOCOL})")


def _platform(value) -> dict:
    if not isinstance(value, dict):
        raise TerminalError(400, "bad_request", "platform must be an object")
    os_name = str(value.get("os") or "")
    if os_name not in OS_NAMES:
        raise TerminalError(400, "bad_request", f"platform.os must be one of {', '.join(OS_NAMES)}")
    out = {"os": os_name, "arch": str(value.get("arch") or ""),
           "release": str(value.get("release") or "")}
    if value.get("wsl"):
        out["wsl"] = True
    return out


def in_slot(cwd: Optional[str], slot_root: Optional[str], os_name: str) -> bool:
    """Whether ``cwd`` is inside the pool worker's slot root on that OS."""
    if not cwd or not slot_root:
        return False
    if os_name == "windows":
        a = ntpath.normcase(ntpath.normpath(cwd))
        b = ntpath.normcase(ntpath.normpath(slot_root))
        sep = "\\"
    else:
        a = posixpath.normpath(cwd)
        b = posixpath.normpath(slot_root)
        sep = "/"
    return a == b or a.startswith(b.rstrip(sep) + sep)


def default_shell(os_name: str) -> str:
    return "powershell" if os_name == "windows" else "bash"


def check_shell(shell: Optional[str], os_name: str) -> str:
    shell = (shell or "").strip().lower() or default_shell(os_name)
    if shell not in SHELLS:
        raise TerminalError(400, "bad_request", f"shell must be one of {', '.join(SHELLS)}")
    if os_name == "windows" and shell in ("bash", "sh", "zsh"):
        raise TerminalError(400, "bad_request", f"{shell} is not a shell of a Windows terminal")
    if os_name != "windows" and shell == "cmd":
        raise TerminalError(400, "bad_request", "cmd is a Windows shell")
    return shell


class TerminalHub:
    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time,
                 notify: Optional[Callable[[str, str], bool]] = None,
                 session_alive: Optional[Callable[[str], bool]] = None,
                 pool_lease: Optional[Callable[[str], bool]] = None) -> None:
        self.root = Path(root)
        self.clock = clock
        self.notify = notify
        self.session_alive = session_alive
        self.pool_lease = pool_lease
        self.terminals: Dict[str, dict] = {}
        self.requests: Dict[str, dict] = {}
        self.grants: Dict[str, dict] = {}
        self.jobs: Dict[str, dict] = {}
        self._queues: Dict[str, List[str]] = {}
        self._wake: Dict[str, asyncio.Event] = {}
        self._job_events: Dict[str, asyncio.Event] = {}
        self._redactors: Dict[str, LineRedactor] = {}
        #: The command as the session wrote it, until the terminal takes the
        #: job. Only the masked text is stored (state, audit, views); a
        #: queued job does not outlive a restart, so this needs no disk.
        self._commands: Dict[str, str] = {}
        self._load()

    # ---- persistence ---------------------------------------------------- #

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def audit_path(self) -> Path:
        return self.root / "audit.jsonl"

    def output_path(self, job_id: str) -> Path:
        return self.root / "jobs" / f"{job_id}.log"

    def _load(self) -> None:
        try:
            doc = json.loads(atomic.read_text(self.state_path))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("terminal hub: unreadable %s, starting empty", self.state_path, exc_info=True)
            return
        if not isinstance(doc, dict):
            return
        for key in ("terminals", "requests", "grants", "jobs"):
            value = doc.get(key)
            if isinstance(value, dict):
                setattr(self, key, {k: v for k, v in value.items() if isinstance(v, dict)})
        now = self.clock()
        for job in self.jobs.values():
            if job.get("state") not in FINAL:
                # The daemon went down under it: its end is unknown and it is
                # not sent again (the command may have run).
                job["state"] = "lost"
                job["ended"] = now
                job["error"] = "the daemon restarted while the job was queued or running"
                self._audit(job)

    def _save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        done = sorted((j for j in self.jobs.values() if j.get("state") in FINAL),
                      key=lambda j: j.get("created", 0))
        for old in done[:-KEEP_JOBS] if len(done) > KEEP_JOBS else []:
            self.jobs.pop(old["job_id"], None)
        data = json.dumps({"version": 1, "terminals": self.terminals, "requests": self.requests,
                           "grants": self.grants, "jobs": self.jobs}, ensure_ascii=False)
        with atomic.scratch(self.state_path) as tmp:
            tmp.write_text(data, encoding="utf-8")
            atomic.replace(tmp, self.state_path)

    def _audit(self, job: dict) -> None:
        line = {k: job.get(k) for k in AUDIT_FIELDS}
        line["terminal"] = (self.terminals.get(job.get("terminal_id")) or {}).get("name")
        line["created_at"] = _iso(job.get("created"))
        line["ended_at"] = _iso(job.get("ended"))
        line["output_head"] = self._read(job["job_id"], 0, AUDIT_HEAD)[0]
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("terminal hub: could not write the audit line of %s", job["job_id"],
                        exc_info=True)

    def _tell(self, session: str, message: str) -> None:
        if self.notify is None or not session:
            return
        try:
            self.notify(session, message)
        except Exception:  # noqa: BLE001 -- the decision stands without the note
            log.exception("terminal hub: could not tell %s", session)

    # ---- views ---------------------------------------------------------- #

    def online(self, rec: dict) -> bool:
        beat = rec.get("last_heartbeat")
        return (rec.get("status") == "approved" and beat is not None
                and self.clock() - beat <= ONLINE_FOR)

    def lease_active(self, rec: dict) -> bool:
        name = rec.get("pool_worker")
        if not name or self.pool_lease is None:
            return False
        try:
            return bool(self.pool_lease(name))
        except Exception:  # noqa: BLE001 -- a pool that cannot answer is no lease
            return False

    def public_terminal(self, rec: dict) -> dict:
        out = {k: v for k, v in rec.items() if k not in ("token_hash", "secret_hash", "token_plain")}
        out["online"] = self.online(rec)
        out["last_heartbeat_at"] = _iso(rec.get("last_heartbeat"))
        out["pool_lease_active"] = self.lease_active(rec)
        out["running"] = [j["job_id"] for j in self.jobs.values()
                          if j["terminal_id"] == rec["terminal_id"]
                          and j.get("state") in ("queued", "running")]
        return out

    def public_grant(self, g: dict) -> dict:
        out = dict(g)
        out["expires_at_iso"] = _iso(g.get("expires_at"))
        out["granted_at_iso"] = _iso(g.get("granted_at"))
        out["terminal"] = (self.terminals.get(g["terminal_id"]) or {}).get("name")
        return out

    def public_request(self, r: dict) -> dict:
        out = dict(r)
        out["terminal"] = (self.terminals.get(r["terminal_id"]) or {}).get("name")
        out["requested_at_iso"] = _iso(r.get("requested"))
        return out

    def list_view(self) -> dict:
        self.expire()
        return {
            "terminals": [self.public_terminal(r) for r in sorted(
                self.terminals.values(), key=lambda r: r.get("created", 0))],
            "requests": [self.public_request(r) for r in sorted(
                self.requests.values(), key=lambda r: r.get("requested", 0))],
            "grants": [self.public_grant(g) for g in self.grants.values()
                       if g.get("state") == "active"],
        }

    def audit_view(self, *, limit: int = AUDIT_LIST, terminal: str = "",
                   session: str = "") -> dict:
        """The dashboard's command history (claunch-supqt.2): the jobs still
        queued or running, and the newest ended ones from the audit log.

        Only the audit log's own fields are read back -- the command and the
        output head there were masked before they were written -- and only
        the log's last ``AUDIT_TAIL`` bytes are read, so a long log costs one
        bounded read. ``terminal`` matches a terminal's id or name."""
        self.expire()
        limit = max(1, min(int(limit or AUDIT_LIST), AUDIT_LIST_MAX))

        def wanted(row: dict) -> bool:
            if terminal and terminal not in (row.get("terminal_id"), row.get("terminal")):
                return False
            return not session or row.get("session") == session

        active = []
        for job in sorted(self.jobs.values(), key=lambda j: j.get("created", 0), reverse=True):
            if job.get("state") in FINAL:
                continue
            row = {k: job.get(k) for k in AUDIT_FIELDS}
            row["terminal"] = (self.terminals.get(job.get("terminal_id")) or {}).get("name")
            row["created_at"] = _iso(job.get("created"))
            row["ended_at"] = None
            if wanted(row):
                active.append(row)
        ended, truncated = [], False
        try:
            with open(self.audit_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - AUDIT_TAIL)
                fh.seek(start)
                data = fh.read()
            truncated = start > 0
        except FileNotFoundError:
            data = b""
        except OSError:
            log.warning("terminal hub: could not read %s", self.audit_path, exc_info=True)
            data = b""
        lines = data.decode("utf-8", errors="replace").splitlines()
        if truncated and lines:
            lines = lines[1:]  # the first line was cut by the seek
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and wanted(row):
                ended.append(row)
                if len(ended) >= limit:
                    break
        return {"active": active, "ended": ended, "limit": limit, "truncated": truncated}

    def session_view(self, session: str) -> dict:
        """What the session's terminal header line shows."""
        self.expire()
        rows = []
        for r in self.requests.values():
            if r["session"] == session and r["status"] == "pending":
                rows.append({"kind": "request", **self.public_request(r)})
        for g in self.grants.values():
            if g["session"] == session and g.get("state") == "active":
                rec = self.terminals.get(g["terminal_id"]) or {}
                rows.append({"kind": "grant", **self.public_grant(g),
                             "online": self.online(rec) if rec else False,
                             "pool_lease_active": self.lease_active(rec) if rec else False,
                             "running": sum(1 for j in self.jobs.values()
                                            if j["session"] == session
                                            and j["terminal_id"] == g["terminal_id"]
                                            and j.get("state") in ("queued", "running"))})
        return {"session": session, "rows": rows}

    # ---- enrolment (as the pool's, docs/test-worker-pool.md 2) ----------- #

    def _terminal(self, ref: str) -> dict:
        ref = str(ref or "")
        rec = self.terminals.get(ref)
        if rec is None:
            named = [r for r in self.terminals.values()
                     if r.get("name") == ref and r.get("status") == "approved"]
            rec = named[0] if len(named) == 1 else None
        if rec is None:
            raise TerminalError(404, "terminal_unknown", f"no terminal {ref!r}")
        return rec

    def register(self, body: dict) -> dict:
        check_protocol(body)
        name = str(body.get("name") or "")
        if not _NAME_RE.match(name):
            raise TerminalError(400, "bad_request", "name must be 1-64 of [A-Za-z0-9._-]")
        secret = body.get("enroll_secret")
        if not isinstance(secret, str) or len(secret) < 32:
            raise TerminalError(400, "bad_request", "enroll_secret must be a string of 32+ characters")
        platform = _platform(body.get("platform"))
        if sum(1 for r in self.terminals.values() if r.get("status") == "pending") >= MAX_PENDING:
            raise TerminalError(429, "too_many_pending", "too many terminals wait for a person")
        tid = "t-" + secrets.token_hex(4)
        while tid in self.terminals:
            tid = "t-" + secrets.token_hex(4)
        now = self.clock()
        self.terminals[tid] = {
            "terminal_id": tid, "name": name, "status": "pending", "platform": platform,
            "version": str(body.get("version") or ""),
            "hostname": str(body.get("hostname") or "")[:255],
            "home": None, "pool_worker": None, "slot_root": None,
            "created": now, "created_at": _iso(now), "decided_at": None,
            "last_heartbeat": None, "secret_hash": _hash(secret), "token_hash": None,
        }
        self._save()
        return {"terminal_id": tid, "status": "pending"}

    def register_status(self, body: dict) -> dict:
        check_protocol(body)
        rec = self.terminals.get(str(body.get("terminal_id") or ""))
        if rec is None:
            raise TerminalError(404, "terminal_unknown", "no such terminal")
        secret = body.get("enroll_secret")
        if not isinstance(secret, str) or not hmac.compare_digest(_hash(secret), rec["secret_hash"]):
            raise TerminalError(401, "token_mismatch", "enroll_secret does not match")
        out = {"terminal_id": rec["terminal_id"], "status": rec["status"]}
        if rec["status"] == "approved" and rec.get("token_plain"):
            out["token"] = rec["token_plain"]
        return out

    def _decide(self, tid: str, frm: tuple, to: str) -> dict:
        rec = self._terminal(tid)
        if rec["status"] not in frm:
            raise TerminalError(409, "terminal_bad_state",
                                f"terminal {rec['terminal_id']} is {rec['status']}, cannot become {to}")
        rec["status"] = to
        rec["decided_at"] = _iso(self.clock())
        return rec

    def approve_terminal(self, tid: str) -> dict:
        rec = self._decide(tid, ("pending",), "approved")
        token = secrets.token_urlsafe(32)
        rec["token_hash"] = _hash(token)
        rec["token_plain"] = token
        self._save()
        return self.public_terminal(rec)

    def reject_terminal(self, tid: str) -> dict:
        rec = self._decide(tid, ("pending",), "rejected")
        self._save()
        return self.public_terminal(rec)

    def revoke_terminal(self, tid: str) -> dict:
        rec = self._decide(tid, ("approved",), "revoked")
        rec.pop("token_plain", None)
        for g in list(self.grants.values()):
            if g["terminal_id"] == rec["terminal_id"] and g.get("state") == "active":
                self._end_grant(g, "revoked", "the terminal was revoked")
        for r in self.requests.values():
            if r["terminal_id"] == rec["terminal_id"] and r["status"] == "pending":
                r["status"] = "withdrawn"
        self._save()
        return self.public_terminal(rec)

    def authenticate(self, authorization: Optional[str]) -> dict:
        auth = str(authorization or "")
        if not auth.startswith("Bearer ") or not auth[7:].strip():
            raise TerminalError(401, "token_required", "Authorization: Bearer <terminal token> is required")
        digest = _hash(auth[7:].strip())
        for rec in self.terminals.values():
            stored = rec.get("token_hash")
            if stored and hmac.compare_digest(stored, digest):
                if rec["status"] != "approved":
                    raise TerminalError(403, "not_approved",
                                        f"terminal {rec['terminal_id']} is {rec['status']}")
                if rec.get("token_plain"):
                    rec.pop("token_plain", None)
                    self._save()
                return rec
        raise TerminalError(401, "token_mismatch", "the token matches no approved terminal")

    def heartbeat(self, rec: dict, body: dict) -> dict:
        check_protocol(body)
        rec["last_heartbeat"] = self.clock()
        if body.get("platform") is not None:
            rec["platform"] = _platform(body["platform"])
        for key in ("version", "home", "pool_worker", "slot_root"):
            value = body.get(key)
            rec[key] = str(value)[:1024] if value else None
        running = {str(j) for j in body.get("running") or []}
        cancel = []
        for jid in running:
            job = self.jobs.get(jid)
            if job is None or job["terminal_id"] != rec["terminal_id"] or job.get("cancel"):
                cancel.append(jid)
        # A job the terminal took but no longer reports ended without a
        # word (its process died): it is lost.
        for job in self.jobs.values():
            if (job["terminal_id"] == rec["terminal_id"] and job.get("state") == "running"
                    and job["job_id"] not in running
                    and self.clock() - float(job.get("started") or 0) > 2 * MAX_WAIT):
                self._finish(job, "lost", error="the terminal no longer runs it")
        return {"cancel": sorted(cancel)}

    # ---- requests and grants ------------------------------------------- #

    def active_grant(self, session: str, tid: str) -> Optional[dict]:
        self.expire()
        for g in self.grants.values():
            if g["session"] == session and g["terminal_id"] == tid and g.get("state") == "active":
                return g
        return None

    def request_access(self, session: str, terminal: str, reason: str = "") -> dict:
        if not session:
            raise TerminalError(400, "bad_request", "a request names the asking session")
        rec = self._terminal(terminal)
        if rec["status"] != "approved":
            raise TerminalError(409, "terminal_bad_state", f"terminal {rec['name']} is {rec['status']}")
        grant = self.active_grant(session, rec["terminal_id"])
        if grant is not None:
            return {"status": "granted", "grant": self.public_grant(grant)}
        for r in self.requests.values():
            if r["session"] == session and r["terminal_id"] == rec["terminal_id"] \
                    and r["status"] == "pending":
                return {"status": "pending", "request": self.public_request(r)}
        rid = "tr-" + secrets.token_hex(4)
        now = self.clock()
        self.requests[rid] = {"id": rid, "session": session, "terminal_id": rec["terminal_id"],
                              "reason": str(reason or "")[:1000], "status": "pending",
                              "requested": now, "decided_at": None, "decided_by": None,
                              "grant_id": None}
        self._save()
        return {"status": "pending", "request": self.public_request(self.requests[rid])}

    def _request(self, rid: str) -> dict:
        r = self.requests.get(str(rid or ""))
        if r is None:
            raise TerminalError(404, "request_unknown", f"no terminal request {rid!r}")
        return r

    def approve_request(self, rid: str, expiry: str, *, by: str = "user") -> dict:
        r = self._request(rid)
        if r["status"] != "pending":
            raise TerminalError(409, "request_decided", f"request {rid} is {r['status']}")
        if expiry not in EXPIRIES:
            raise TerminalError(400, "bad_request", f"expiry must be one of {', '.join(EXPIRIES)}")
        now = self.clock()
        span = EXPIRIES[expiry]
        gid = "tg-" + secrets.token_hex(4)
        grant = {"id": gid, "session": r["session"], "terminal_id": r["terminal_id"],
                 "expiry": expiry, "expires_at": now + span if span else None,
                 "granted_at": now, "granted_by": by, "state": "active", "request_id": rid,
                 "ended_at": None, "ended_reason": None}
        self.grants[gid] = grant
        r.update(status="approved", decided_at=_iso(now), decided_by=by, grant_id=gid)
        self._save()
        name = (self.terminals.get(r["terminal_id"]) or {}).get("name") or r["terminal_id"]
        until = {"1h": f"until {_iso(grant['expires_at'])}", "session": "until this session ends",
                 "forever": "with no time limit"}[expiry]
        self._tell(r["session"], (
            f"[claunch terminal] access to terminal {name} approved {until} (grant {gid}).\n"
            f"Run commands with the terminal_exec tool (or 'claunch terminal exec {name} -- CMD'). "
            "The person can revoke it at any time."))
        return self.public_grant(grant)

    def reject_request(self, rid: str, *, by: str = "user") -> dict:
        r = self._request(rid)
        if r["status"] != "pending":
            raise TerminalError(409, "request_decided", f"request {rid} is {r['status']}")
        r.update(status="rejected", decided_at=_iso(self.clock()), decided_by=by)
        self._save()
        name = (self.terminals.get(r["terminal_id"]) or {}).get("name") or r["terminal_id"]
        self._tell(r["session"], f"[claunch terminal] access to terminal {name} was rejected "
                                 f"(request {rid}). Do not ask again for the same work.")
        return self.public_request(r)

    def withdraw_request(self, rid: str, session: str) -> dict:
        r = self._request(rid)
        if r["session"] != session:
            raise TerminalError(403, "not_yours", "only the asking session withdraws its request")
        if r["status"] == "pending":
            r["status"] = "withdrawn"
            self._save()
        return self.public_request(r)

    def revoke_grant(self, gid: str, *, by: str = "user") -> dict:
        g = self.grants.get(str(gid or ""))
        if g is None:
            raise TerminalError(404, "grant_unknown", f"no terminal grant {gid!r}")
        if g.get("state") == "active":
            self._end_grant(g, "revoked", f"revoked by {by}")
            self._save()
        return self.public_grant(g)

    def extend_grant(self, gid: str, expiry: str, *, by: str = "user") -> dict:
        """Set an active grant's expiry again (claunch-supqt.2, th-f92092).

        ``1h`` runs one hour from now (Extend, or Forever off on an hour
        grant); ``forever`` lifts the limit and keeps the expiry it replaced
        in ``before_forever`` so the dashboard can turn it off again;
        ``session`` ends it with the session. A person's route only."""
        g = self.grants.get(str(gid or ""))
        if g is None:
            raise TerminalError(404, "grant_unknown", f"no terminal grant {gid!r}")
        self.expire()
        if g.get("state") != "active":
            raise TerminalError(409, "grant_ended", f"grant {gid} is {g.get('state')}")
        if expiry not in EXPIRIES:
            raise TerminalError(400, "bad_request", f"expiry must be one of {', '.join(EXPIRIES)}")
        now = self.clock()
        span = EXPIRIES[expiry]
        if expiry == "forever":
            if g.get("expiry") != "forever":
                g["before_forever"] = g.get("expiry")
        else:
            g.pop("before_forever", None)
        g.update(expiry=expiry, expires_at=now + span if span else None,
                 extended_at=now, extended_by=by)
        self._save()
        name = (self.terminals.get(g["terminal_id"]) or {}).get("name") or g["terminal_id"]
        until = {"1h": f"until {_iso(g['expires_at'])}", "session": "until this session ends",
                 "forever": "with no time limit"}[expiry]
        self._tell(g["session"], f"[claunch terminal] access to terminal {name} now runs {until} "
                                 f"(grant {gid}, changed by {by}).")
        return self.public_grant(g)

    def _end_grant(self, g: dict, state: str, why: str) -> None:
        g.update(state=state, ended_at=self.clock(), ended_reason=why)
        for job in self.jobs.values():
            if job["session"] == g["session"] and job["terminal_id"] == g["terminal_id"] \
                    and job.get("state") in ("queued", "running"):
                self._cancel(job, f"the grant ended ({state})")
        name = (self.terminals.get(g["terminal_id"]) or {}).get("name") or g["terminal_id"]
        self._tell(g["session"], f"[claunch terminal] access to terminal {name} ended: {why} "
                                 f"(grant {g['id']}). Running commands there were stopped.")

    def expire(self) -> None:
        """End the grants whose time has passed or whose session is gone."""
        now = self.clock()
        changed = False
        for g in list(self.grants.values()):
            if g.get("state") != "active":
                continue
            if g.get("expires_at") is not None and now >= g["expires_at"]:
                self._end_grant(g, "expired", "its hour is over")
                changed = True
            elif g.get("expiry") == "session" and self.session_alive is not None:
                try:
                    alive = self.session_alive(g["session"])
                except Exception:  # noqa: BLE001
                    alive = True
                if not alive:
                    self._end_grant(g, "expired", "the session ended")
                    changed = True
        if changed:
            self._save()

    def session_ended(self, session: str) -> None:
        changed = False
        for g in list(self.grants.values()):
            if g["session"] == session and g.get("state") == "active" and g.get("expiry") == "session":
                self._end_grant(g, "expired", "the session ended")
                changed = True
        for r in self.requests.values():
            if r["session"] == session and r["status"] == "pending":
                r["status"] = "withdrawn"
                changed = True
        if changed:
            self._save()

    # ---- jobs ----------------------------------------------------------- #

    def _wake_for(self, tid: str) -> asyncio.Event:
        ev = self._wake.get(tid)
        if ev is None:
            ev = self._wake[tid] = asyncio.Event()
        return ev

    def _job_event(self, jid: str) -> asyncio.Event:
        ev = self._job_events.get(jid)
        if ev is None:
            ev = self._job_events[jid] = asyncio.Event()
        return ev

    def _job(self, jid: str) -> dict:
        job = self.jobs.get(str(jid or ""))
        if job is None:
            raise TerminalError(404, "job_unknown", f"no terminal job {jid!r}")
        return job

    def exec(self, session: str, terminal: str, command: str, *, cwd: Optional[str] = None,
             shell: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        rec = self._terminal(terminal)
        tid = rec["terminal_id"]
        if self.active_grant(session, tid) is None:
            raise TerminalError(403, "terminal_no_grant",
                                f"session {session} has no live grant on terminal {rec['name']}: "
                                "ask with terminal_request and wait for the person's answer")
        if rec["status"] != "approved":
            raise TerminalError(409, "terminal_bad_state", f"terminal {rec['name']} is {rec['status']}")
        if not isinstance(command, str) or not command.strip():
            raise TerminalError(400, "bad_request", "command is empty")
        if len(command) > MAX_COMMAND:
            raise TerminalError(400, "bad_request", f"command is over {MAX_COMMAND} characters")
        os_name = (rec.get("platform") or {}).get("os") or "linux"
        shell = check_shell(shell, os_name)
        try:
            limit = int(timeout) if timeout is not None else DEFAULT_TIMEOUT
        except (TypeError, ValueError):
            raise TerminalError(400, "bad_request", "timeout must be a number of seconds") from None
        limit = max(1, min(limit, MAX_TIMEOUT))
        cwd = str(cwd) if cwd else None
        jid = "tj-" + secrets.token_hex(5)
        now = self.clock()
        job = {"job_id": jid, "session": session, "terminal_id": tid, "command": redact(command),
               "shell": shell, "cwd": cwd, "timeout": limit, "state": "queued",
               "created": now, "started": None, "ended": None, "exit_code": None,
               "error": None, "output_bytes": 0, "dropped_bytes": 0, "cancel": False,
               "in_lease_slot": in_slot(cwd or rec.get("home"), rec.get("slot_root"), os_name),
               "pool_lease_active": self.lease_active(rec)}
        self.jobs[jid] = job
        self._queues.setdefault(tid, []).append(jid)
        self._commands[jid] = command
        self._redactors[jid] = LineRedactor()
        self._save()
        self._wake_for(tid).set()
        return self.job_view(jid)

    async def claim(self, rec: dict, wait: float) -> Optional[dict]:
        """The next queued job of this terminal, waiting up to ``wait``."""
        tid = rec["terminal_id"]
        wait = max(0.0, min(float(wait or 0), MAX_WAIT))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            # A grant may have ended while the job waited in the queue: the
            # judgement made at exec time is taken again here, so nothing
            # runs on a grant that is over (review 3).
            self.expire()
            queue = self._queues.get(tid) or []
            while queue:
                jid = queue.pop(0)
                job = self.jobs.get(jid)
                if job is None or job.get("state") != "queued":
                    self._commands.pop(jid, None)
                    continue
                if self.active_grant(job["session"], tid) is None:
                    self._finish(job, "cancelled",
                                 error="the grant ended before the terminal took the job")
                    continue
                job["state"] = "running"
                job["started"] = self.clock()
                job["pool_lease_active"] = bool(job.get("pool_lease_active")) or \
                    self.lease_active(self.terminals.get(tid) or rec)
                self._save()
                self._job_event(jid).set()
                self._job_events.pop(jid, None)
                command = self._commands.pop(jid, None)
                return {"job_id": jid, "command": job["command"] if command is None else command,
                        "shell": job["shell"], "cwd": job["cwd"], "timeout": job["timeout"]}
            left = deadline - loop.time()
            if left <= 0:
                return None
            ev = self._wake_for(tid)
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), left)
            except asyncio.TimeoutError:
                return None

    def _append(self, job: dict, text: str) -> None:
        if not text:
            return
        data = text.encode("utf-8")
        room = MAX_OUTPUT - job["output_bytes"]
        if room <= 0:
            job["dropped_bytes"] += len(data)
            return
        if len(data) > room:
            keep = data[:room].decode("utf-8", errors="ignore").encode("utf-8")
            job["dropped_bytes"] += len(data) - len(keep)
            data = keep
        path = self.output_path(job["job_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as fh:
            fh.write(data)
        job["output_bytes"] += len(data)

    def output(self, rec: dict, jid: str, body: dict) -> dict:
        check_protocol(body)
        job = self._job(jid)
        if job["terminal_id"] != rec["terminal_id"]:
            raise TerminalError(404, "job_unknown", f"no terminal job {jid!r} for this terminal")
        data = body.get("data")
        if isinstance(data, str) and data and job.get("state") == "running":
            red = self._redactors.setdefault(jid, LineRedactor())
            self._append(job, red.feed(data))
            self._job_event(jid).set()
            self._job_events.pop(jid, None)
        return {"cancel": bool(job.get("cancel"))}

    def done(self, rec: dict, jid: str, body: dict) -> dict:
        check_protocol(body)
        job = self._job(jid)
        if job["terminal_id"] != rec["terminal_id"]:
            raise TerminalError(404, "job_unknown", f"no terminal job {jid!r} for this terminal")
        if job.get("state") in FINAL:
            return {}
        code = body.get("exit_code")
        code = int(code) if isinstance(code, int) and not isinstance(code, bool) else None
        if job.get("cancel"):
            state = "cancelled"
        elif body.get("timed_out"):
            state = "timeout"
        elif body.get("error") or code is None:
            state = "failed"
        else:
            state = "done"
        job["pool_lease_active"] = bool(job.get("pool_lease_active")) or \
            self.lease_active(self.terminals.get(job["terminal_id"]) or rec)
        self._finish(job, state, exit_code=code,
                     error=redact(str(body.get("error") or ""))[:2000] or None)
        return {}

    def _finish(self, job: dict, state: str, *, exit_code: Optional[int] = None,
                error: Optional[str] = None) -> None:
        self._commands.pop(job["job_id"], None)
        red = self._redactors.pop(job["job_id"], None)
        if red is not None:
            self._append(job, red.flush())
        job.update(state=state, ended=self.clock())
        if exit_code is not None:
            job["exit_code"] = exit_code
        if error:
            job["error"] = error
        try:
            self._queues.get(job["terminal_id"], []).remove(job["job_id"])
        except ValueError:
            pass
        self._audit(job)
        self._save()
        self._job_event(job["job_id"]).set()
        self._job_events.pop(job["job_id"], None)

    def _cancel(self, job: dict, why: str) -> None:
        if job.get("state") == "queued":
            self._finish(job, "cancelled", error=why)
        elif job.get("state") == "running":
            job["cancel"] = True
            job["error"] = why

    def cancel_job(self, jid: str, session: Optional[str]) -> dict:
        job = self._job(jid)
        if session is not None and job["session"] != session:
            raise TerminalError(403, "not_yours", "only the session that started a job cancels it")
        self._cancel(job, "cancelled by its session" if session else "cancelled by a person")
        self._save()
        return self.job_view(jid)

    def _read(self, jid: str, offset: int, limit: int = MAX_READ) -> tuple:
        try:
            with open(self.output_path(jid), "rb") as fh:
                fh.seek(max(0, offset))
                raw = fh.read(limit)
        except FileNotFoundError:
            return "", max(0, offset)
        text = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(raw, final=False)
        return text, max(0, offset) + len(text.encode("utf-8"))

    def job_view(self, jid: str, offset: int = 0) -> dict:
        job = self._job(jid)
        out = {k: v for k, v in job.items() if k != "cancel"}
        out["cancel_requested"] = bool(job.get("cancel"))
        out["terminal"] = (self.terminals.get(job["terminal_id"]) or {}).get("name")
        out["created_at"] = _iso(job.get("created"))
        out["ended_at"] = _iso(job.get("ended"))
        text, nxt = self._read(jid, int(offset or 0))
        out["output"] = text
        out["offset"] = int(offset or 0)
        out["next_offset"] = nxt
        out["more"] = nxt < job["output_bytes"]
        out["finished"] = job.get("state") in FINAL
        return out

    async def wait_job(self, jid: str, wait: float, *, offset: int = 0,
                       until_end: bool = True) -> dict:
        """The job after it ends, or after ``wait`` seconds; with
        ``until_end`` false, as soon as output past ``offset`` arrives."""
        job = self._job(jid)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, min(float(wait or 0), MAX_EXEC_WAIT))
        while job.get("state") not in FINAL:
            if not until_end and job["output_bytes"] > offset:
                break
            left = deadline - loop.time()
            if left <= 0:
                break
            try:
                await asyncio.wait_for(self._job_event(jid).wait(), left)
            except asyncio.TimeoutError:
                break
        return self.job_view(jid, offset)

    def copy_state(self) -> dict:
        return copy.deepcopy({"terminals": self.terminals, "requests": self.requests,
                              "grants": self.grants, "jobs": self.jobs})
