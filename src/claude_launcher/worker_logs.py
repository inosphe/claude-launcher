"""What a test worker sends of its logs to a daemon (claunch-i5bqz.26).

Two kinds of stream, both uploaded as pieces numbered by byte offset in the
worker's own count (docs/test-worker-pool.md, "Logs"):

* a lease's output, one stream per phase (fetching, checkout, setup,
  testing, reporting), posted to ``/pool/lease/<id>/log`` by the run while
  it goes on and once more before the result;
* the worker process's own log (registration, heartbeat failures, policy
  decisions, errors), posted to ``/pool/worker-log`` on every connection
  after its heartbeat, each daemon at its own position.

Text is masked (``log_redact``) when it is written here, before anything is
held or sent. A stream keeps at most ``BUFFER_MAX`` unsent bytes: past that
the oldest go, and the next piece declares the hole with ``from`` so the
daemon writes a marker where they were. A piece the daemon refuses
(``offset_mismatch``) is answered with the position it has, and the stream
goes on from there.

An old daemon answers 404 without a ``code`` for these paths: the stream
stops trying on that connection (the lease runs on; its result carries the
output tail as before).
"""

from __future__ import annotations

import logging
import secrets as secrets_mod
import time
from typing import Callable, Dict, Iterable, List, Optional

from . import log_redact

#: Bytes of text in one piece (the daemon takes up to 256 KiB).
PIECE = 64 * 1024
#: Bytes of all the pieces of one upload.
UPLOAD_MAX = 192 * 1024
#: Unsent bytes a stream holds before it drops its oldest.
BUFFER_MAX = 1024 * 1024
#: Seconds between a running lease's uploads.
FLUSH_EVERY = 3.0
#: A partial line longer than this is written out without waiting for its end.
PARTIAL_MAX = 4096
#: After an old daemon refused the log paths, try them again after this long.
RETRY_UNSUPPORTED = 600.0

PHASES = ("fetching", "checkout", "setup", "testing", "reporting")


def _char_cut(data: bytes, limit: int) -> int:
    """The largest length <= ``limit`` that does not split a UTF-8 character."""
    if len(data) <= limit:
        return len(data)
    cut = limit
    while cut > 0 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return cut or limit


class Tape:
    """An append-only byte stream that keeps its newest ``BUFFER_MAX`` bytes,
    read by one or more readers, each at its own position (``sent``)."""

    def __init__(self, buffer_max: int = BUFFER_MAX, *, compact: bool = False) -> None:
        self.data = bytearray()
        self.base = 0  # stream offset of data[0]
        self.sent: Dict[str, int] = {}
        self._max = buffer_max
        self._compact_sent = compact

    @property
    def end(self) -> int:
        return self.base + len(self.data)

    def write(self, text: str) -> None:
        if not text:
            return
        self.data += text.encode("utf-8")
        if len(self.data) > self._max:
            cut = len(self.data) - self._max * 3 // 4
            # Never cut into a character: the readers decode from data[0].
            while cut < len(self.data) and (self.data[cut] & 0xC0) == 0x80:
                cut += 1
            del self.data[:cut]
            self.base += cut
        self._compact()

    def piece(self, reader: str = "", limit: int = PIECE) -> Optional[dict]:
        """The next piece for ``reader``: ``{offset, text}``, with ``from``
        when bytes between its position and ``offset`` are gone."""
        sent = self.sent.get(reader, 0)
        start = max(sent, self.base)
        if start >= self.end:
            return None
        chunk = bytes(self.data[start - self.base:start - self.base + limit + 4])
        chunk = chunk[:_char_cut(chunk, limit)]
        out = {"offset": start, "text": chunk.decode("utf-8", errors="replace")}
        if start > sent:
            out["from"] = sent
        return out

    def ack(self, reader: str, stored) -> None:
        """The daemon has ``reader``'s stream up to ``stored``."""
        if isinstance(stored, int) and not isinstance(stored, bool) and stored >= 0:
            self.sent[reader] = min(stored, self.end)
            self._compact()

    def drop_reader(self, reader: str) -> None:
        self.sent.pop(reader, None)

    def pending(self, reader: str = "") -> int:
        return max(0, self.end - max(self.sent.get(reader, 0), self.base))

    def _compact(self) -> None:
        """A lease tape (one reader) does not keep what its reader has. The
        worker log keeps it, up to ``buffer_max``, for a connection that
        joins later."""
        if not self._compact_sent or len(self.sent) != 1:
            return
        upto = min(self.sent.values())
        if upto > self.base:
            del self.data[:min(upto, self.end) - self.base]
            self.base = min(upto, self.end)


class LeaseLog:
    """A lease's output by phase, masked and held for upload."""

    def __init__(self, redact: Callable[[str], str]) -> None:
        self._redact = redact
        self.tapes: Dict[str, Tape] = {}
        self._partial: Dict[str, str] = {}
        self.last_output: Optional[float] = None  # time.time() of the last output
        self.off = False  # the daemon does not take lease logs

    def _tape(self, phase: str) -> Tape:
        tape = self.tapes.get(phase)
        if tape is None:
            tape = self.tapes[phase] = Tape(compact=True)
            tape.sent[""] = 0
        return tape

    def output(self, phase: str, text: str) -> None:
        """Process output: whole lines are written at once, a partial line
        waits for its end (so a secret is not masked in two halves) until
        it is long or the next upload."""
        if not text:
            return
        self.last_output = time.time()
        held = self._partial.get(phase, "") + text
        nl = held.rfind("\n")
        if nl >= 0:
            self._tape(phase).write(self._redact(held[:nl + 1]))
            held = held[nl + 1:]
        if len(held) > PARTIAL_MAX:
            self._tape(phase).write(self._redact(held))
            held = ""
        self._partial[phase] = held

    def line(self, phase: str, text: str) -> None:
        """A line of the worker's own (the command, its exit)."""
        self._flush_partial(phase)
        self._tape(phase).write(self._redact(text.rstrip("\n") + "\n"))

    def _flush_partial(self, phase: Optional[str] = None) -> None:
        for p in [phase] if phase else list(self._partial):
            held = self._partial.pop(p, "")
            if held:
                self._tape(p).write(self._redact(held))

    def pieces(self, budget: int = UPLOAD_MAX) -> List[dict]:
        self._flush_partial()
        out: List[dict] = []
        for phase in PHASES:
            tape = self.tapes.get(phase)
            if tape is None or budget <= 0:
                continue
            piece = tape.piece("", min(PIECE, budget))
            if piece is not None:
                out.append({"phase": phase, **piece})
                budget -= len(piece["text"].encode("utf-8"))
        return out

    def pending(self) -> int:
        return sum(t.pending() for t in self.tapes.values()) + \
            sum(len(v) for v in self._partial.values())

    def ack(self, stored) -> None:
        if not isinstance(stored, dict):
            return
        for phase, n in stored.items():
            if phase in self.tapes:
                self.tapes[phase].ack("", n)

    async def upload(self, post, lease_id: str) -> bool:
        """One upload of what is pending. False when nothing more should be
        tried for this lease (an old daemon, the lease gone)."""
        from .worker_transport import Unreachable

        if self.off:
            return False
        streams = self.pieces()
        if not streams:
            return True
        try:
            status, answer = await post(f"/pool/lease/{lease_id}/log",
                                        {"protocol": 1, "streams": streams})
        except Unreachable:
            return True
        if status == 200:
            self.ack(answer.get("stored"))
            return True
        # 404 without a code: a daemon from before the log paths. 404
        # unknown_lease / 409 lease_not_yours: not ours to write any more.
        # 400/413: this worker sends something the daemon will not take;
        # sending it again would be refused again.
        if status in (400, 404, 409, 413):
            self.off = True
            return False
        return True

    async def drain(self, post, lease_id: str, deadline: float) -> None:
        """Upload until nothing is pending, the daemon stops taking it, or
        ``deadline`` (time.monotonic())."""
        while self.pending() and time.monotonic() < deadline:
            before = self.pending()
            if not await self.upload(post, lease_id) or self.pending() >= before:
                return


class WorkerLog(logging.Handler):
    """The worker process's log, kept for every connection to upload."""

    def __init__(self, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.tape = Tape()
        self.session = secrets_mod.token_hex(8)
        self._redact = log_redact.Redactor(log_redact.secret_env_values())
        self.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        self.off_until: Dict[str, float] = {}

    def secrets(self, values: Iterable[str]) -> None:
        """Mask these values too (the daemon tokens and enroll secrets)."""
        self._redact.add(*[v for v in values if v])

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.tape.write(self._redact(self.format(record) + "\n"))
        except Exception:  # noqa: BLE001 -- logging must not raise
            self.handleError(record)

    async def upload(self, key: str, call) -> None:
        """Send connection ``key`` what it has not got. ``call(path, body)``
        returns ``(status, body)`` and raises ``Unreachable``."""
        from .worker_transport import Unreachable

        if time.monotonic() < self.off_until.get(key, 0.0):
            return
        # emit() runs under self.lock on whichever thread logged; the tape
        # is read and moved under the same lock.
        with self.lock:
            self.tape.sent.setdefault(key, self.tape.base)
        for _ in range(4):
            with self.lock:
                piece = self.tape.piece(key)
            if piece is None:
                return
            try:
                status, answer = await call("/pool/worker-log",
                                            {"protocol": 1, "session": self.session, **piece})
            except Unreachable:
                return
            if status != 200:
                # An old daemon (404, no code) or a piece it will not take.
                self.off_until[key] = time.monotonic() + RETRY_UNSUPPORTED
                return
            with self.lock:
                self.tape.ack(key, answer.get("stored"))
            if answer.get("refused"):
                continue

    def forget(self, key: str) -> None:
        with self.lock:
            self.tape.drop_reader(key)
        self.off_until.pop(key, None)
