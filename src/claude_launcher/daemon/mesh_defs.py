"""Writes of ``mesh.json``, kept off the daemon's event loop (claunch-noib2).

Every ``/peer/mesh/sync`` that carries a roster rewrites the whole definition
file: 1.8 MB for the 4,661-member ``claunch`` mesh on 2026-12-02. On the
12:32:38 stall the loop thread was sampled inside ``tempfile.mkstemp`` and
``write_text`` for 3.578 s -- the whole daemon, every HTTP request and every
terminal socket, waiting on one file write. How long a write takes is the
filesystem's answer on the day, so it is not work to do on the one thread
everything shares.

The split here follows what the write needs and what the live state allows:

* The document is built and serialised by the caller. That is the only place
  the live objects (the roster, links, the policy dict) may be read; serialise
  them on another thread and a concurrent change turns into a torn snapshot or
  a ``RuntimeError``. Serialising costs tens of milliseconds for a large
  mesh, and the caller still holds the loop during it.
* The text -- immutable from then on -- is handed to one worker thread, which
  creates the scratch file beside the target and renames it over it
  (``atomic.scratch``/``atomic.replace``), so a reader only ever sees a whole
  file.
* The newest text for a path replaces any text still waiting for it: a burst
  of changes (an edge rewrite fans out a join at a time) costs one write per
  path, not one write per change, and memory stays one document per path.
* :meth:`DefWriter.flush` waits for what is outstanding. A daemon shutdown,
  a directory move or a test that reads the file right after a change calls
  it; nothing else does.

Without a writer -- before :meth:`MeshManager.start`, which is how a boot and
most of the test suite run -- the caller writes inline, exactly as before.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from .. import atomic

log = logging.getLogger("claunch.daemon.mesh")

#: How long :meth:`DefWriter.flush` waits by default. A write of the largest
#: mesh.json measured here (1.8 MB) took 2-7 ms on an idle disk; the ceiling
#: is for the slow case (a stalled disk), and it is a flush timeout, not a
#: queue bound -- a timeout is logged and the write still finishes.
FLUSH_TIMEOUT = 10.0


def write_def(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, creating its directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic.scratch(path) as tmp:
        tmp.write_text(text, encoding="utf-8")
        atomic.replace(tmp, path)


class DefWriter:
    """One worker thread writing the newest ``mesh.json`` text per path."""

    def __init__(self, write: Callable[[Path, str], None] = write_def) -> None:
        self._write = write
        self._lock = threading.Lock()
        #: Newest pending text per target path. A newer submit overwrites it.
        self._pending: Dict[Path, str] = {}
        #: Paths being written right now (``flush`` waits for these too).
        self._writing = 0
        self._idle = threading.Condition(self._lock)
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        #: Writes that raised, kept for tests and for one shutdown log line.
        self._failures = 0

    # -- lifecycle ------------------------------------------------------ #
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._run, name="claunch-mesh-defs", daemon=True
            )
            self._thread.start()

    def close(self, timeout: float = FLUSH_TIMEOUT) -> None:
        """Write what is pending, then stop the worker."""
        self.flush(timeout)
        with self._lock:
            self._stop = True
            thread = self._thread
            self._thread = None
            self._idle.notify_all()
        if thread is not None:
            thread.join(timeout)

    # -- work ----------------------------------------------------------- #
    def submit(self, path: Path, text: str) -> None:
        """Hand one document over; returns without waiting for the write."""
        with self._lock:
            thread = self._thread
            if thread is not None:
                self._pending[path] = text
                self._idle.notify_all()
                return
        # No worker (before ``start``, after ``close``): write it here, the
        # way every persist worked before this module existed.
        self._write_one(path, text)

    def flush(self, timeout: float = FLUSH_TIMEOUT) -> bool:
        """Wait until nothing is pending or being written.

        Returns ``False`` on timeout; the writes are not cancelled.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._pending or self._writing:
                left = deadline - time.monotonic()
                if left <= 0:
                    log.warning(
                        "mesh definitions: flush timed out with %d pending, "
                        "%d writing", len(self._pending), self._writing,
                    )
                    return False
                self._idle.wait(left)
        return True

    @property
    def failures(self) -> int:
        return self._failures

    def _write_one(self, path: Path, text: str) -> None:
        try:
            self._write(path, text)
        except OSError as exc:
            with self._lock:
                self._failures += 1
            # A definition that cannot be written is logged, not raised: the
            # in-memory mesh is the authority and the next change writes the
            # whole document again. This is the caller's old behaviour.
            log.warning("mesh: cannot persist definition %s: %s", path, exc)

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._pending and not self._stop:
                    self._idle.wait(0.5)
                if self._stop and not self._pending:
                    return
                batch = list(self._pending.items())
                self._pending.clear()
                self._writing = len(batch)
            for path, text in batch:
                try:
                    self._write_one(path, text)
                finally:
                    with self._lock:
                        self._writing -= 1
                        self._idle.notify_all()
