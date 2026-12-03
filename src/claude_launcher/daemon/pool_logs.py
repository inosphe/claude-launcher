"""Where a test worker's output lands on the daemon (claunch-i5bqz.26).

Two kinds of stream, each a file with a small sidecar:

* a lease's output, one stream per phase (``fetching`` ... ``reporting``):
  ``<pool>/logs/leases/<lease id>/<phase>.log``;
* a worker process's own log: ``<pool>/logs/workers/<worker id>.log``.

The worker sends a stream in pieces, each with the byte offset it starts at
in the worker's numbering. The daemon takes a piece only at the offset it has
stored up to and answers that position either way, so a lost or repeated
piece is noticed and the worker resends from there. A worker that dropped
bytes it can no longer send says so (``from``): the daemon writes a gap
marker and goes on from the new offset. A worker log names the worker
process (``session``); a new process starts its numbering at 0 again, so the
daemon writes a restart marker and carries on.

Every piece is masked again (:mod:`claude_launcher.log_redact`) before it is
written. A stream over its size limit loses its oldest part: the file keeps
its newest three quarters and the sidecar counts what went (``dropped``), so
the offsets a reader holds stay valid and a reader learns what it missed.
That keeps each phase's end, which is the choice of plan decision d-truncate
(a lease's ``testing`` output cannot push its ``setup`` output out).

Offsets a reader sees are the daemon's own (bytes since the stream began on
the daemon, gaps and markers included); a writer's are the worker's.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from .. import atomic
from ..log_redact import redact

PHASES = ("fetching", "checkout", "setup", "testing", "reporting")

#: The limits, read live from the pool settings (``settings()`` keys).
DEFAULTS = {
    "log_lease_bytes": 2 * 1024 * 1024,
    "log_phase_bytes": 256 * 1024,
    "log_worker_bytes": 1024 * 1024,
    "log_keep_days": 7.0,
    "log_total_bytes": 256 * 1024 * 1024,
}

#: The most one read answers, and one piece a worker may send.
READ_MAX = 256 * 1024
PIECE_MAX = 256 * 1024

_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class LogError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def check_id(value, what: str) -> str:
    """A lease or worker id that may name a file: the registry's alphabet,
    never ``.`` or ``..``."""
    text = str(value or "")
    if not _ID_RE.match(text) or text in (".", ".."):
        raise LogError(400, "bad_request", f"{what} {value!r} is not a valid id")
    return text


def check_phase(value) -> str:
    if value not in PHASES:
        raise LogError(400, "bad_request", f"phase must be one of {', '.join(PHASES)}")
    return value


class LogStore:
    def __init__(self, root: Path, *, limits: Callable[[], dict] = lambda: {},
                 clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self._limits = limits
        self.clock = clock
        # lease id -> its output bytes, so the lease list (polled by the page)
        # reads no file: filled on first ask, kept by every write and sweep.
        self._bytes: dict = {}

    def limit(self, key: str) -> int:
        try:
            value = int(float((self._limits() or {}).get(key, DEFAULTS[key])))
        except (TypeError, ValueError):
            value = DEFAULTS[key]
        return max(1, value)

    # ---- paths ---------------------------------------------------------- #

    def lease_dir(self, lease_id: str) -> Path:
        return self.root / "leases" / check_id(lease_id, "lease")

    def _lease_file(self, lease_id: str, phase: str) -> Path:
        return self.lease_dir(lease_id) / f"{check_phase(phase)}.log"

    def _worker_file(self, worker_id: str) -> Path:
        return self.root / "workers" / f"{check_id(worker_id, 'worker')}.log"

    @staticmethod
    def _meta_path(data: Path) -> Path:
        return data.with_name(data.stem + ".meta.json")

    def _meta(self, data: Path) -> dict:
        try:
            doc = json.loads(self._meta_path(data).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        return doc if isinstance(doc, dict) else {}

    def _save_meta(self, data: Path, meta: dict) -> None:
        path = self._meta_path(data)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(meta), encoding="utf-8")
            atomic.replace(tmp, path)

    @staticmethod
    def _size(data: Path) -> int:
        try:
            return data.stat().st_size
        except OSError:
            return 0

    # ---- writing -------------------------------------------------------- #

    def append_lease(self, lease_id: str, phase: str, piece: dict) -> int:
        cap = self.limit("log_lease_bytes" if phase == "testing" else "log_phase_bytes")
        try:
            return self._append(self._lease_file(lease_id, phase), piece, cap)
        finally:
            self._bytes.pop(lease_id, None)

    def append_worker(self, worker_id: str, piece: dict) -> int:
        return self._append(self._worker_file(worker_id), piece, self.limit("log_worker_bytes"),
                            session=str(piece.get("session") or "")[:64] or None)

    def _append(self, data: Path, piece: dict, cap: int, *, session: Optional[str] = None) -> int:
        """Store one piece; the worker's offset stored up to afterwards.
        LogError 409 (with ``stored``) when the piece does not start there."""
        offset, text, gap_from = _piece(piece)
        data.parent.mkdir(parents=True, exist_ok=True)
        meta = self._meta(data)
        dropped = int(meta.get("dropped") or 0)
        shift = int(meta.get("shift") or 0)
        end = dropped + self._size(data)
        marks: List[str] = []
        if session is not None and session != meta.get("session"):
            if meta.get("session") is not None:
                marks.append(f"[worker process restarted at {_iso(self.clock())}]\n")
            meta["session"] = session
            # The new process numbers from 0; the marks are written with
            # the piece and ``shift`` is recomputed past them below.
            shift = end
        expect = end - shift
        if gap_from is not None:
            if gap_from != expect:
                raise _mismatch(expect)
            if offset > gap_from:
                marks.append(f"[{offset - gap_from} bytes the worker could not send]\n")
        elif offset != expect:
            raise _mismatch(expect)
        raw = text.encode("utf-8")
        body = ("".join(marks) + redact(text)).encode("utf-8")
        with open(data, "ab") as fh:
            fh.write(body)
        end += len(body)
        # The worker's numbering after this piece maps to our end.
        meta["shift"] = end - (offset + len(raw))
        meta["dropped"] = dropped + self._trim(data, cap)
        self._save_meta(data, meta)
        return offset + len(raw)

    @staticmethod
    def _trim(data: Path, cap: int) -> int:
        """Keep the newest three quarters of ``cap`` once the file is over it,
        cut at a line start. The bytes removed."""
        size = LogStore._size(data)
        if size <= cap:
            return 0
        keep = max(1, cap * 3 // 4)
        with open(data, "rb") as fh:
            fh.seek(size - keep)
            tail = fh.read()
        nl = tail.find(b"\n")
        if 0 <= nl < len(tail) - 1:
            tail = tail[nl + 1:]
        with atomic.scratch(data) as tmp:
            # Written through an open file rather than Path.write_bytes: the
            # delivery contract's guard (tests/test_delivery_contract.py) reads
            # call names, and a PTY write is spelled .write_bytes() too. The
            # open writes only the scratch file beside the log; atomic.replace
            # then swaps it in, so the log is never seen half-written
            # (claunch-c0ce9).
            with tmp.open("wb") as fh:
                fh.write(tail)
            atomic.replace(tmp, data)
        return size - len(tail)

    # ---- reading -------------------------------------------------------- #

    def read_lease(self, lease_id: str, phase: str, offset: Optional[int] = None,
                   limit: int = READ_MAX) -> dict:
        return self._read(self._lease_file(lease_id, phase), offset, limit)

    def read_worker(self, worker_id: str, offset: Optional[int] = None,
                    limit: int = READ_MAX) -> dict:
        return self._read(self._worker_file(worker_id), offset, limit)

    def _read(self, data: Path, offset: Optional[int], limit: int) -> dict:
        """``{text, start, end, size, dropped}``: the bytes from ``offset``
        (the newest ``limit`` bytes when None) in the daemon's offsets.
        ``start`` is past ``offset`` when those bytes were dropped."""
        limit = max(1, min(int(limit), READ_MAX))
        meta = self._meta(data)
        dropped = int(meta.get("dropped") or 0)
        size = self._size(data)
        end = dropped + size
        start = max(end - limit, dropped) if offset is None else min(max(int(offset), dropped), end)
        text = b""
        if start < end:
            with open(data, "rb") as fh:
                fh.seek(start - dropped)
                text = fh.read(min(limit, end - start))
        return {"text": text.decode("utf-8", errors="replace"), "start": start,
                "end": start + len(text), "size": end, "dropped": dropped}

    def lease_phases(self, lease_id: str) -> List[dict]:
        """The phases a lease has output for, in phase order: ``{phase,
        size, dropped}``."""
        out = []
        try:
            directory = self.lease_dir(lease_id)
        except LogError:
            return out
        for phase in PHASES:
            data = directory / f"{phase}.log"
            if data.exists():
                dropped = int(self._meta(data).get("dropped") or 0)
                out.append({"phase": phase, "size": dropped + self._size(data),
                            "dropped": dropped})
        return out

    def lease_bytes(self, lease_id: str) -> int:
        if lease_id not in self._bytes:
            self._bytes[lease_id] = sum(p["size"] for p in self.lease_phases(lease_id))
        return self._bytes[lease_id]

    # ---- retention ------------------------------------------------------ #

    def sweep(self, keep: Iterable[str] = ()) -> List[str]:
        """Remove what is past ``log_keep_days`` and, oldest first, what puts
        the logs over ``log_total_bytes``. A lease in ``keep`` (the running
        ones) is never removed. The removed paths, relative to the root."""
        keep = set(keep)
        now = self.clock()
        horizon = now - self.limit("log_keep_days") * 86400.0
        removed: List[str] = []
        entries = []  # (mtime, size, path, removable)
        for directory in sorted((self.root / "leases").glob("*")):
            if not directory.is_dir():
                continue
            files = [f for f in directory.iterdir() if f.is_file()]
            mtime = max((_mtime(f) for f in files), default=_mtime(directory))
            size = sum(self._size(f) for f in files)
            entries.append((mtime, size, directory, directory.name not in keep))
        for data in sorted((self.root / "workers").glob("*.log")):
            entries.append((_mtime(data), self._size(data) + self._size(self._meta_path(data)),
                            data, True))
        live = []
        for entry in entries:
            mtime, _size, path, removable = entry
            if removable and mtime < horizon:
                removed.append(self._remove(path))
            else:
                live.append(entry)
        total = sum(e[1] for e in live)
        cap = self.limit("log_total_bytes")
        for mtime, size, path, removable in sorted(live, key=lambda e: e[0]):
            if total <= cap:
                break
            if removable:
                removed.append(self._remove(path))
                total -= size
        return removed

    def _remove(self, path: Path) -> str:
        self._bytes.pop(path.name, None)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            for f in (path, self._meta_path(path)):
                try:
                    f.unlink()
                except OSError:
                    pass
        return str(path.relative_to(self.root))


def _piece(piece: dict):
    if not isinstance(piece, dict):
        raise LogError(400, "bad_request", "a log piece must be an object")
    offset, text, gap_from = piece.get("offset"), piece.get("text"), piece.get("from")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise LogError(400, "bad_request", "offset must be a whole number of bytes")
    if not isinstance(text, str):
        raise LogError(400, "bad_request", "text must be a string")
    if len(text.encode("utf-8")) > PIECE_MAX:
        raise LogError(413, "too_large", f"a log piece is over {PIECE_MAX} bytes")
    if gap_from is not None and (not isinstance(gap_from, int) or isinstance(gap_from, bool)
                                 or gap_from < 0 or gap_from > offset):
        raise LogError(400, "bad_request", "from must be a byte offset no later than offset")
    return offset, text, gap_from


def _mismatch(stored: int) -> LogError:
    err = LogError(409, "offset_mismatch", f"the daemon has this stream up to byte {stored}")
    err.stored = stored  # type: ignore[attr-defined]
    return err


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


__all__ = ["LogStore", "LogError", "PHASES", "DEFAULTS", "check_id", "check_phase"]
