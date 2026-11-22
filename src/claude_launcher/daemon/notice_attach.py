"""The notices a session holds until its next delivery (claunch-2ybw3.7).

A notice whose ``notice_delivery`` entry is ``attach`` (and whose kind is in
:data:`delivery_strategy.APPLIED_ATTACH_KINDS`) is not typed in on its own:
it asks nothing of the agent, and a delivery that starts a turn of its own
costs a request for a message the agent only has to read. It is held here
and typed in ahead of the next delivery to the same session, in one paste
with it. A notice nobody follows waits at most its ``max_delay``; then every
notice held for the session goes in as one block (``cap_hit``).

One buffer per session, in memory. A daemon restart loses what it holds, and
each sender's own record decides whether that matters: the cflow watch
advances its cursor only when ``on_done(True)`` says the line was typed in,
so a lost line is read again; a ``cflow2: restart`` announcement and a
``session resume`` are written when a restart happens and the next one
writes its own.

Pure bookkeeping: :class:`AttachBuffer` keeps the items, the session
(:meth:`Session.deliver`) does the typing and the timer.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

log = logging.getLogger("claunch.daemon.notice_attach")

#: Between the notices of one block and the delivery they ride on.
SEPARATOR = "\n"


@dataclass
class Held:
    text: str
    kind: str
    at: float                   # wall clock it was held
    max_delay: float
    on_done: Optional[Callable[[bool], None]] = None
    wake: str = ""

    @property
    def due(self) -> float:
        return self.at + self.max_delay


@dataclass
class AttachBuffer:
    items: List[Held] = field(default_factory=list)

    def hold(self, text: str, kind: str, max_delay: float, *,
             on_done: Optional[Callable[[bool], None]] = None, wake: str = "",
             now: Optional[float] = None) -> Held:
        item = Held(text, kind, time.time() if now is None else now,
                    float(max_delay), on_done, wake)
        self.items.append(item)
        return item

    def due_at(self) -> Optional[float]:
        """When the oldest deadline falls (wall clock), or ``None``."""
        return min((i.due for i in self.items), default=None)

    def take(self) -> List[Held]:
        items, self.items = self.items, []
        return items

    def restore(self, items: List[Held]) -> None:
        """Put back what a failed delivery took, ahead of anything held
        since, so the order they were held in survives."""
        self.items = list(items) + self.items

    def __len__(self) -> int:
        return len(self.items)


def compose(items: List[Held], text: str = "") -> str:
    """The held notices, oldest first, ahead of ``text``."""
    parts = [i.text for i in items]
    if text:
        parts.append(text)
    return SEPARATOR.join(parts)


def settle(items: List[Held], ok: bool) -> None:
    """Tell each item's sender how its notice ended. Never raises."""
    for item in items:
        if item.on_done is None:
            continue
        try:
            item.on_done(bool(ok))
        except Exception:  # noqa: BLE001 -- a sender's bookkeeping
            log.exception("attached notice callback (%s) failed", item.kind)
