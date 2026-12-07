"""Which of the daemon's own structures hold the heap (claunch-lrt95.5).

The live daemon reached 12.9 GB RSS three hours after a restart, and on the
free-threaded build one cyclic collection then stopped the loop for 16-39 s
(``loop_lag`` ``pause: gc`` lines). The process cannot be inspected from a
session: sessions run in another user namespace, so ``sys.remote_exec`` and
every ptrace-based tool are refused (``/proc/<pid>/maps`` permission denied),
and ``gc.get_objects()`` would itself stop the world for as long as a
collection does.

So the daemon measures itself, every :data:`INTERVAL` seconds, on a thread of
its own (never the loop, never a pool worker): a breadth-first walk from the
roots :func:`start` is given -- the app, the session and mesh managers, and the
``claude_launcher`` modules -- that reads ``len()`` of every container it
meets and estimates its size from a sample of its elements. The walk only
reads. It visits at most :data:`MAX_VISITS` objects and descends into at most
:data:`SAMPLE` elements of one container, so its cost does not grow with the
heap: a container of ten million entries costs one ``len()`` and
:data:`SAMPLE` steps.

One log line per pass (``heap census: ...``) carries the process RSS and the
largest structures by estimated size, each named by the attribute path it was
reached by (``manager._sessions[*].history``). Comparing those lines over the
hours after a restart is what names the structure that grows with RSS.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import sys
import threading
import time
import types
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

log = logging.getLogger("claunch.daemon.heap_census")

#: Seconds between two passes.
INTERVAL = 600.0
#: First pass this long after boot, so a restore's transient peak is not the
#: first reading.
FIRST_DELAY = 300.0
#: Objects one pass may visit.
MAX_VISITS = 2_000_000
#: Elements of one container the walk descends into and sizes.
SAMPLE = 64
#: Rows of the log line.
TOP = 12
#: A dict longer than this is a keyed collection: its keys become ``*`` in the
#: path so ten thousand sessions fold into one row.
KEYED = 64

_enabled = True


def enabled() -> bool:
    """Whether the clock measures (``daemon.heap_census``)."""
    return _enabled


def set_enabled(on: bool) -> None:
    """Turn the clock's passes on or off; read before every pass."""
    global _enabled
    _enabled = bool(on)


_LEAF = (str, bytes, bytearray, int, float, bool, complex, type(None), memoryview)
_OPAQUE = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType,
           types.MethodType, types.CodeType, types.FrameType)
_SEQ = (list, tuple, set, frozenset, collections.deque)


def _sample_size(items: List[object]) -> float:
    if not items:
        return 0.0
    total = 0
    for x in items:
        try:
            total += sys.getsizeof(x)
        except Exception:
            pass
    return total / len(items)


def census(roots: Iterable[Tuple[str, object]], *, max_visits: int = MAX_VISITS,
           sample: int = SAMPLE) -> dict:
    """Walk ``roots`` and fold every container met into rows.

    A row is keyed by (path, type) and holds how many such containers were
    met, the sum of their lengths, and their estimated bytes (own size plus
    length times the mean size of a sample of elements). Read-only.
    """
    t0 = time.monotonic()
    seen: set = set()
    rows: Dict[Tuple[str, str], List[float]] = {}
    queue = collections.deque()
    for path, obj in roots:
        queue.append((path, obj, True))
    visits = 0
    skipped = 0
    while queue and visits < max_visits:
        path, obj, is_root = queue.popleft()
        if isinstance(obj, _LEAF) or id(obj) in seen:
            continue
        if not is_root and isinstance(obj, _OPAQUE):
            continue
        seen.add(id(obj))
        visits += 1
        try:
            kids: List[Tuple[str, object]] = []
            n: Optional[int] = None
            elems: List[object] = []
            if isinstance(obj, dict):
                n = len(obj)
                head = list(itertools.islice(iter(obj.items()), sample))
                keyed = n > KEYED
                for k, v in head:
                    name = "*" if keyed or not isinstance(k, str) else k
                    kids.append((f"{path}[{name}]", v))
                    elems.append(k)
                    elems.append(v)
            elif isinstance(obj, _SEQ):
                n = len(obj)
                head = list(itertools.islice(iter(obj), sample))
                kids = [(f"{path}[*]", v) for v in head]
                elems = head
            else:
                # object.__getattribute__: a class's own __getattr__ /
                # __getattribute__ (lazy proxies) never runs from the walk.
                try:
                    attrs = object.__getattribute__(obj, "__dict__")
                except AttributeError:
                    attrs = None
                if isinstance(attrs, dict):
                    for k, v in list(attrs.items()):
                        kids.append((f"{path}.{k}", v))
                for name in getattr(type(obj), "__slots__", ()) or ():
                    if isinstance(name, str):
                        try:
                            kids.append((f"{path}.{name}", object.__getattribute__(obj, name)))
                        except AttributeError:
                            pass
            if n is not None:
                est = sys.getsizeof(obj) + n * _sample_size(elems if not isinstance(obj, dict)
                                                            else elems[1::2])
                row = rows.setdefault((path, type(obj).__name__), [0, 0, 0.0])
                row[0] += 1
                row[1] += n
                row[2] += est
            for kid in kids:
                if id(kid[1]) not in seen:
                    queue.append((kid[0], kid[1], False))
        except Exception:
            # Another thread resized the container while it was read
            # (RuntimeError on a free-threaded build), or a property raised:
            # this one container is left out, counted, and the walk goes on.
            skipped += 1
            continue
    ranked = sorted(rows.items(), key=lambda kv: kv[1][2], reverse=True)
    return {
        "seconds": time.monotonic() - t0,
        "visits": visits,
        "truncated": bool(queue),
        "skipped": skipped,
        "rows": [
            {"path": p, "type": t, "count": int(c), "len": int(n), "bytes": int(b)}
            for (p, t), (c, n, b) in ranked
        ],
    }


def _rss_kb() -> Dict[str, int]:
    out: Dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("VmRSS", "RssAnon", "VmSwap"):
                    out[key] = int(rest.split()[0])
    except (OSError, ValueError):
        pass
    return out


def format_line(result: dict, rss: Mapping[str, int], top: int = TOP) -> str:
    mem = " ".join(f"{k}={v // 1024}MB" for k, v in rss.items())
    head = "; ".join(
        f"{r['path']} {r['type']} n={r['len']} x{r['count']} ~{r['bytes'] // (1 << 20)}MB"
        for r in result["rows"][:top]
    )
    return (
        f"heap census: {mem} visits={result['visits']}"
        f"{' (truncated)' if result['truncated'] else ''}"
        f" skipped={result.get('skipped', 0)} secs={result['seconds']:.1f} top: {head}"
    )


def module_roots(prefix: str = "claude_launcher") -> List[Tuple[str, object]]:
    """Every loaded module under ``prefix``, as ``mod:<name>`` roots."""
    return [
        (f"mod:{name}", mod)
        for name, mod in list(sys.modules.items())
        if name.startswith(prefix) and isinstance(mod, types.ModuleType)
    ]


class HeapCensusClock:
    """Runs :func:`census` every ``interval`` seconds on its own thread."""

    def __init__(self, roots: Callable[[], Iterable[Tuple[str, object]]], *,
                 interval: float = INTERVAL, first_delay: float = FIRST_DELAY) -> None:
        self.roots = roots
        self.interval = interval
        self.first_delay = first_delay
        self._task: Optional[asyncio.Task] = None
        self.last: Optional[str] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def pass_once(self) -> str:
        line = format_line(census(list(self.roots())), _rss_kb())
        self.last = line
        log.info("%s", line)
        return line

    async def _run(self) -> None:
        delay = self.first_delay
        while True:
            await asyncio.sleep(delay)
            delay = self.interval
            if not enabled():
                continue
            done = asyncio.get_running_loop().create_future()

            def work() -> None:
                try:
                    self.pass_once()
                except Exception:
                    log.warning("heap census failed", exc_info=True)
                finally:
                    loop = done.get_loop()
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(
                            lambda: done.done() or done.set_result(None))

            threading.Thread(target=work, name="heap-census", daemon=True).start()
            await done
