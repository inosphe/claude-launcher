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

    A row is keyed by (path, type) and holds how many such containers there
    are, the sum of their lengths, and their estimated bytes (own size plus
    length times the mean size of a sample of elements). The walk descends
    into only ``sample`` elements of a container, so each child carries a
    weight -- its parent's weight times ``len / sampled`` -- and its row is
    scaled by it: 10,000 sessions sampled 64 at a time still count as
    10,000. Read-only.

    Leaves, opaque objects and objects already met are dropped before they
    are queued, and a path string is built only when a container is
    visited, so the walk's own allocation is bounded by the containers it
    visits, not by every element it looks at.
    """
    t0 = time.monotonic()
    seen: set = set()
    rows: Dict[Tuple[str, str], List[float]] = {}
    # (parent path, suffix, object, weight, is_root)
    queue: collections.deque = collections.deque()

    def push(parent: str, suffix: str, obj: object, weight: float) -> None:
        if isinstance(obj, _LEAF) or isinstance(obj, _OPAQUE) or id(obj) in seen:
            return
        queue.append((parent, suffix, obj, weight, False))

    for path, obj in roots:
        queue.append((path, "", obj, 1.0, True))
    visits = 0
    skipped = 0
    while queue and visits < max_visits:
        parent, suffix, obj, weight, is_root = queue.popleft()
        if id(obj) in seen or (is_root and isinstance(obj, _LEAF)):
            continue
        seen.add(id(obj))
        visits += 1
        path = parent + suffix
        try:
            n: Optional[int] = None
            elems: List[object] = []
            if isinstance(obj, dict):
                n = len(obj)
                head = list(itertools.islice(iter(obj.items()), sample))
                keyed = n > KEYED
                w = weight * n / len(head) if head else weight
                for k, v in head:
                    elems.append(v)
                    if keyed or not isinstance(k, str):
                        push(path, "[*]", v, w)
                    elif not (isinstance(v, _LEAF) or isinstance(v, _OPAQUE)):
                        push(path, f"[{k}]", v, w)
            elif isinstance(obj, _SEQ):
                n = len(obj)
                elems = list(itertools.islice(iter(obj), sample))
                w = weight * n / len(elems) if elems else weight
                for v in elems:
                    push(path, "[*]", v, w)
            else:
                # object.__getattribute__: a class's own __getattr__ /
                # __getattribute__ (lazy proxies) never runs from the walk.
                try:
                    attrs = object.__getattribute__(obj, "__dict__")
                except AttributeError:
                    attrs = None
                if isinstance(attrs, dict):
                    for k, v in list(attrs.items()):
                        if not (isinstance(v, _LEAF) or isinstance(v, _OPAQUE)):
                            push(path, f".{k}", v, weight)
                for name in getattr(type(obj), "__slots__", ()) or ():
                    if isinstance(name, str):
                        try:
                            v = object.__getattribute__(obj, name)
                        except AttributeError:
                            continue
                        push(path, f".{name}", v, weight)
            if n is not None:
                est = sys.getsizeof(obj) + n * _sample_size(elems)
                row = rows.setdefault((path, type(obj).__name__), [0.0, 0.0, 0.0])
                row[0] += weight
                row[1] += weight * n
                row[2] += weight * est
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
            {"path": p, "type": t, "count": int(round(c)), "len": int(round(n)),
             "bytes": int(b)}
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


def format_line(result: dict, rss: Mapping[str, int], top: int = TOP,
                rss_after: Optional[Mapping[str, int]] = None) -> str:
    """One log line. ``rss`` is read before the pass and ``rss_after`` after
    it, so the pass's own allocation shows apart from the daemon's curve."""
    mem = " ".join(f"{k}={v // 1024}MB" for k, v in rss.items())
    if rss_after and "VmRSS" in rss_after:
        mem += f" rss_after={rss_after['VmRSS'] // 1024}MB"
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
        before = _rss_kb()
        result = census(list(self.roots()))
        line = format_line(result, before, rss_after=_rss_kb())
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
