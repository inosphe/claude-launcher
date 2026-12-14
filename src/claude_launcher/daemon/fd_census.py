"""What the daemon's open file descriptors point at (claunch-ked8t).

The live daemon on D06 held 18,946 descriptors 80 minutes after a start and
gained 7 every 25 s. From a session the descriptors cannot be classified:
sessions run in another user namespace, so ``readlink /proc/<pid>/fd/*``,
``fdinfo`` and ``ss -p`` are refused. The daemon can read its own
``/proc/self/fd``, so it counts itself.

:func:`census` reads every link once and folds them into a bounded answer:
the total, a count per kind (``socket``, ``pipe``, ``anon_inode:<name>``,
``file``, ``dev``), and the :data:`TOP` largest targets -- a socket by its
protocol and peer (from ``/proc/self/net``), a file by its directory. It never
lists the descriptors one by one, so the answer stays small at 20,000 open
descriptors. Each answer also carries the difference from the previous one,
per kind and per target, which is what names a leak that grows between two
readings.

Only Linux has ``/proc/self/fd``. Elsewhere (Windows) the answer is
``supported: false`` with every count ``None``: unknown, never zero.

:class:`FdCensusClock` takes a census every :data:`INTERVAL` seconds on a
thread of its own and logs one line (``fd census: ...``) only when the total
is at least :data:`LOG_FLOOR` and has grown by :data:`LOG_STEP` since the line
it logged last -- a quiet daemon logs nothing.

Everything here only reads.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import posixpath
import re
import threading
import time
from typing import Dict, Optional, Tuple

log = logging.getLogger("claunch.daemon.fd_census")

#: Where the process's own descriptors are listed.
FD_DIR = "/proc/self/fd"
#: Where the process's own socket tables are (same network namespace).
NET_DIR = "/proc/self/net"
#: Targets an answer carries, largest first.
TOP = 20
#: Seconds between two passes of the clock.
INTERVAL = 60.0
#: First pass this long after boot.
FIRST_DELAY = 60.0
#: The clock logs nothing below this many descriptors.
LOG_FLOOR = 1024
#: ... and nothing until the total has grown this much since the last line.
LOG_STEP = 512
#: Characters of a target name kept in an answer.
NAME_MAX = 160

_SOCKET = re.compile(r"^socket:\[(\d+)\]$")
_PIPE = re.compile(r"^pipe:\[(\d+)\]$")
_ANON = re.compile(r"^anon_inode:\[?([^\]]*)\]?$")
_TCP_STATES = {
    "01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1",
    "05": "FIN_WAIT2", "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT",
    "09": "LAST_ACK", "0A": "LISTEN", "0B": "CLOSING",
}

_lock = threading.Lock()
_previous: Optional[dict] = None


def supported(fd_dir: str = FD_DIR) -> bool:
    """Whether this platform lists the process's descriptors."""
    return os.path.isdir(fd_dir)


def _hex_addr(text: str) -> str:
    """``0100007F:1F90`` (``/proc/net/tcp``) as ``127.0.0.1:8080``."""
    try:
        addr, port = text.split(":")
        port_n = int(port, 16)
        if len(addr) == 8:
            raw = bytes.fromhex(addr)[::-1]
            host = ".".join(str(b) for b in raw)
        else:
            raw = bytes.fromhex(addr)
            # /proc/net/tcp6 stores four little-endian 32-bit words.
            words = [raw[i:i + 4][::-1] for i in range(0, 16, 4)]
            full = b"".join(words)
            if full[:12] == b"\x00" * 10 + b"\xff\xff":
                host = ".".join(str(b) for b in full[12:])
            else:
                host = "[" + ":".join(full[i:i + 2].hex() for i in range(0, 16, 2)) + "]"
        return f"{host}:{port_n}"
    except (ValueError, IndexError):
        return text


def _socket_table(net_dir: str = NET_DIR) -> Dict[str, str]:
    """Socket inode -> a short description, from the process's socket tables.

    A TCP socket is named by its state and its peer, or by its local address
    while it listens (``tcp LISTEN 127.0.0.1:8378``); a UNIX socket by its
    path (``unix /run/x.sock``, ``unix (unnamed)``). An inode in none of the
    tables (netlink, a socket of another namespace) stays out of the map.
    """
    table: Dict[str, str] = {}
    for proto in ("tcp", "tcp6", "udp", "udp6"):
        try:
            with open(os.path.join(net_dir, proto), encoding="ascii", errors="replace") as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10:
                        continue
                    local, remote, state, inode = parts[1], parts[2], parts[3], parts[9]
                    kind = proto.rstrip("6")
                    if kind == "tcp":
                        name = _TCP_STATES.get(state.upper(), state)
                        where = _hex_addr(local) if name == "LISTEN" else _hex_addr(remote)
                        table[inode] = f"{kind} {name} {where}"
                    else:
                        table[inode] = f"{kind} {_hex_addr(local)}"
        except OSError:
            continue
    try:
        with open(os.path.join(net_dir, "unix"), encoding="utf-8", errors="replace") as fh:
            next(fh, None)
            for line in fh:
                parts = line.split()
                if len(parts) < 7:
                    continue
                inode = parts[6]
                path = parts[7] if len(parts) > 7 else "(unnamed)"
                table[inode] = f"unix {path}"
    except OSError:
        pass
    return table


def _file_group(target: str, home: str) -> str:
    """The group a file descriptor counts under: its directory, home folded."""
    # /proc links are POSIX paths whatever ``os.path`` is.
    directory = posixpath.dirname(target) or target
    if home and (directory == home or directory.startswith(home + "/")):
        directory = "~" + directory[len(home):]
    # Numbered directories (zvec segments, session ids) fold into one row.
    directory = re.sub(r"/\d+(?=/|$)", "/<n>", directory)
    return directory


def _classify(target: str, sockets: Dict[str, str], home: str) -> Tuple[str, str]:
    """``(kind, target group)`` of one ``readlink`` result."""
    m = _SOCKET.match(target)
    if m:
        return "socket", sockets.get(m.group(1), "socket (no table entry)")
    if _PIPE.match(target):
        return "pipe", "pipe"
    m = _ANON.match(target)
    if target.startswith("anon_inode:") and m:
        name = m.group(1) or "?"
        return f"anon_inode:{name}", f"anon_inode:{name}"
    if target.startswith("/dev/"):
        group = re.sub(r"\d+$", "<n>", target)
        return "dev", group
    if target.startswith("/"):
        suffix = " (deleted)"
        if target.endswith(suffix):
            return "file", _file_group(target[: -len(suffix)], home) + suffix
        return "file", _file_group(target, home)
    return "other", target.split(":", 1)[0]


def _diff(now: Dict[str, int], before: Dict[str, int]) -> Dict[str, int]:
    keys = set(now) | set(before)
    out = {k: now.get(k, 0) - before.get(k, 0) for k in keys}
    return {k: v for k, v in out.items() if v}


def census(*, fd_dir: str = FD_DIR, net_dir: str = NET_DIR, top: int = TOP,
           remember: bool = True, now: Optional[float] = None,
           home: Optional[str] = None) -> dict:
    """One reading of the process's descriptors; see the module doc.

    ``remember`` keeps this reading as the base of the next one's ``delta``
    (the clock and the API share it, so a reading by either moves it).
    """
    global _previous
    at = time.time() if now is None else now
    if not supported(fd_dir):
        return {
            "supported": False,
            "why": f"{fd_dir} does not exist on this platform ({os.name})",
            "at": at,
            "total": None,
            "by_kind": None,
            "top": None,
            "delta": None,
        }
    try:
        names = os.listdir(fd_dir)
    except OSError as exc:
        return {
            "supported": False,
            "why": f"{fd_dir} could not be listed: {exc}",
            "at": at,
            "total": None,
            "by_kind": None,
            "top": None,
            "delta": None,
        }
    sockets = _socket_table(net_dir)
    home = os.path.expanduser("~") if home is None else home
    kinds: collections.Counter = collections.Counter()
    groups: collections.Counter = collections.Counter()
    gone = 0
    for name in names:
        try:
            target = os.readlink(os.path.join(fd_dir, name))
        except OSError:
            # Closed between the listing and the read (or the listing's own
            # descriptor): not one this reading can name.
            gone += 1
            continue
        kind, group = _classify(target, sockets, home)
        kinds[kind] += 1
        groups[group[:NAME_MAX]] += 1
    total = sum(kinds.values())
    max_fd = max((int(n) for n in names if n.isdigit()), default=None)
    reading = {
        "supported": True,
        "at": at,
        "total": total,
        "max_fd": max_fd,
        "unreadable": gone,
        "by_kind": dict(kinds.most_common()),
        "groups": len(groups),
        "top": [{"target": g, "count": c} for g, c in groups.most_common(max(0, top))],
    }
    with _lock:
        before = _previous
        if remember:
            _previous = {"at": at, "total": total, "by_kind": dict(kinds), "groups": dict(groups)}
    if before is None:
        reading["delta"] = None
    else:
        grown = _diff(dict(groups), before["groups"])
        ranked = sorted(grown.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[: max(0, top)]
        reading["delta"] = {
            "since": before["at"],
            "seconds": round(at - before["at"], 1),
            "total": total - before["total"],
            "by_kind": _diff(dict(kinds), before["by_kind"]),
            "top": [{"target": g, "change": c} for g, c in ranked],
        }
    return reading


def reset() -> None:
    """Forget the previous reading (tests)."""
    global _previous
    with _lock:
        _previous = None


def format_line(reading: dict) -> str:
    """One log line: total, kinds, the five largest targets, the change."""
    kinds = ", ".join(f"{k} {v}" for k, v in (reading.get("by_kind") or {}).items())
    tops = "; ".join(f"{t['target']} {t['count']}" for t in (reading.get("top") or [])[:5])
    line = f"fd census: {reading.get('total')} open (max fd {reading.get('max_fd')}) -- {kinds} -- top: {tops}"
    delta = reading.get("delta")
    if delta:
        grew = "; ".join(f"{t['target']} {t['change']:+d}" for t in delta["top"][:5])
        line += f" -- {delta['total']:+d} in {delta['seconds']:g}s: {grew}"
    return line


class FdCensusClock:
    """Takes a :func:`census` every ``interval`` seconds on its own thread
    and logs it only past :data:`LOG_FLOOR` and every :data:`LOG_STEP` of
    growth after that."""

    def __init__(self, *, interval: float = INTERVAL, first_delay: float = FIRST_DELAY,
                 floor: int = LOG_FLOOR, step: int = LOG_STEP) -> None:
        self.interval = interval
        self.first_delay = first_delay
        self.floor = floor
        self.step = step
        self._task: Optional[asyncio.Task] = None
        self.logged_total: Optional[int] = None
        self.last: Optional[str] = None

    def start(self) -> None:
        if self._task is None and supported():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def should_log(self, total: Optional[int]) -> bool:
        if total is None or total < self.floor:
            return False
        if self.logged_total is None:
            return True
        return total - self.logged_total >= self.step

    def pass_once(self) -> Optional[str]:
        reading = census()
        total = reading.get("total")
        if not self.should_log(total):
            return None
        line = format_line(reading)
        self.logged_total = total
        self.last = line
        log.warning("%s", line)
        return line

    async def _run(self) -> None:
        delay = self.first_delay
        while True:
            await asyncio.sleep(delay)
            delay = self.interval
            done = asyncio.get_running_loop().create_future()

            def work() -> None:
                # A thread of its own, like the heap census: a pool worker
                # stuck behind a slow job would delay the reading that is
                # meant to show what that job leaks.
                try:
                    self.pass_once()
                except Exception:  # noqa: BLE001 -- a diagnostic never stops the daemon
                    log.warning("fd census failed", exc_info=True)
                finally:
                    loop = done.get_loop()
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(
                            lambda: done.done() or done.set_result(None))

            threading.Thread(target=work, name="fd-census", daemon=True).start()
            await done
