"""A name-keyed table that sheds only what its readers stopped asking for.

The exited rows' caches (:mod:`exited_rows`, :mod:`rail_superseded`) were
plain dicts emptied whenever they reached 4,096 entries, a bound against
the entries of removed records piling up. A session list reads every ended
row on each build, and on this machine there were about 4,340 of them
(claunch-zb4uy): the table filled part-way through every build, was emptied,
and the next build read each row's file off the disk again -- the repeated
1-2 s of ``row.exited`` in every default ``GET /api/sessions``.

:class:`KeptTable` keeps the bound's purpose without the emptying. When an
insert finds it full, it drops the entries no read asked for since the
previous time it was full (a removed record's entry is never asked for
again, so it goes) and sets the next bound to twice what remained: a working
set larger than the floor makes the table grow instead of being thrown away
on every pass. The table is a ``dict``; the caller's own lock guards it, as
it guarded the plain dict.
"""

from __future__ import annotations

from typing import Any, Dict, Hashable


class KeptTable(dict):
    """``dict`` whose :meth:`keep` evicts the entries unread since the last
    eviction instead of emptying the table.

    A read is :meth:`get`; ``in`` and ``[]`` do not count as one. Not
    thread-safe on its own: hold the lock that guards the table.
    """

    def __init__(self, floor: int) -> None:
        super().__init__()
        self.floor = floor
        self.bound = floor
        self._seen: Dict[Hashable, int] = {}
        self._era = 0

    def get(self, key: Hashable, default: Any = None) -> Any:
        if key in self:
            self._seen[key] = self._era
            return dict.__getitem__(self, key)
        return default

    def keep(self, key: Hashable, value: Any) -> None:
        """Store ``value`` under ``key``, shedding unread entries first when
        the table is full."""
        if key not in self and len(self) >= self.bound:
            self._shed()
        self[key] = value
        self._seen[key] = self._era

    def _shed(self) -> None:
        for key in [k for k in self if self._seen.get(k, -1) < self._era]:
            del self[key]
            self._seen.pop(key, None)
        self._era += 1
        self.bound = max(self.floor, 2 * len(self))

    def pop(self, key: Hashable, *default: Any) -> Any:
        self._seen.pop(key, None)
        return super().pop(key, *default)

    def clear(self) -> None:
        super().clear()
        self._seen.clear()
        self.bound = self.floor
        self._era = 0
