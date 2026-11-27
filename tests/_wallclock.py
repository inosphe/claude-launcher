"""A wall clock the test sets, for stamps product code takes with ``time.time()``.

On this machine (WSL2) ``time.time()`` steps back 0.55-0.61 s about every
32 s; cause unknown (claunch-gkdp7, claunch-qf4vx.1). A test that reads the
host clock around a product stamp, or orders two product stamps taken a
moment apart, then fails without any change in the code under test
(claunch-7df73). Two ways out, in this order:

* :func:`set_wall_clock` -- replace the ``time`` a product module imported
  with one whose ``time()`` the test controls, and assert the exact value.
  Every other attribute (``monotonic``, ``sleep``, ...) is the real one.
* :data:`BACKSTEP_S` -- where the stamp cannot be injected without changing a
  product signature, allow the recorded stamp to be *earlier* than a host
  reading the test took before it by at most this much. Only that direction:
  an upper bound ("recorded <= a reading taken after") stays exact, and so
  does the check that a stamp is recorded at all.
"""

from __future__ import annotations

import time as _time
from types import ModuleType
from typing import Any

# The largest backward step observed on this host (claunch-gkdp7: 0.55-0.61 s,
# maximum 0.611 s).
BACKSTEP_S = 0.611


class SetClock:
    """``time`` with a ``time()`` that returns ``now`` and then adds ``step``."""

    def __init__(self, start: float, step: float = 0.0) -> None:
        self.now = float(start)
        self.step = float(step)

    def time(self) -> float:
        value = self.now
        self.now += self.step
        return value

    def __getattr__(self, name: str) -> Any:
        return getattr(_time, name)


def set_wall_clock(monkeypatch: Any, *modules: ModuleType, start: float,
                   step: float = 0.0) -> SetClock:
    """Point each module's ``time`` global at one :class:`SetClock`."""
    clock = SetClock(start, step)
    for module in modules:
        assert getattr(module, "time", None) is _time, (
            f"{module.__name__} does not use the time module as 'time'")
        monkeypatch.setattr(module, "time", clock)
    return clock
