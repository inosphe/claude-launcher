"""Per-state session name lists, kept in one place (claunch-tyuio).

:func:`~.session.session_category` answers which partition one record is in.
That answer used to be computed again for every record on every read: the
rail poll (13-16 a minute) walked the whole registry -- 8,017 records, 7,976
of them exited -- to draw the 40 live rows, because the state filter ran
after the registry had been collected. This module holds the same partition
as **name lists**, so a reader asks for a state and gets names instead of
filtering what it assembled.

Nothing here decides a category. :func:`session_category` stays the one
answer and this class only caches it: the function is not moved, wrapped, or
copied into a consumer, so a caller that keeps asking the function (the
observer's per-row read) gets the same answer as a caller that reads a list.

**Order is the contract.** ``/api/sessions`` answers in ``manager.list()``
order -- oldest session first, ties by registry insertion -- and the client
draws in it, so a state list must hold that order too. A record that moves
from one state to another keeps its creation position (its rank), rather
than joining the end of its new list; otherwise a poll taken after a
transition would reorder rows the client has on screen and "the response
bytes did not change" stops being true. A record new to the registry joins
the end, which is where ``created_at`` puts it.

**What keeps the lists honest.** The cache is rebuilt, never verified, per
request:

* **Membership** -- the registry's own epoch (``manager._SessionMap``, which
  bumps on every insert, delete, clear and replace) is compared on each
  read. A create, a drop, a restore or a respawn rebuilds once.
* **In-place transitions** -- every path that flips a record's state calls
  ``manager.note_state()``, which moves one name in O(1).

A transition path that forgets is what this design must not lose to. The
state fields are data descriptors (``session._StateField``), so
``object.__setattr__`` reaches the hook too: no write syntax on a record
skips the notification (claunch-tyuio.2.1). What can still miss is a record
whose hook was never attached -- built outside a registry, as a test does by
hand -- or a value written straight into ``__dict__``. For such a write the
page check covers the two directions unequally:

* **out of** the partition being read -- this cache still files the name
  there, so the read asks for the record, re-judges it against
  :func:`session_category`, and one rebuild corrects the page before it is
  served (a mismatch the rebuild cannot explain is raised, not answered);
* **into** the partition being read -- this cache does not file the name
  there, so the read never asks for the record and has nothing to judge:
  that page and its ``counts`` leave the row out until the next rebuild. A
  membership change (create, drop, restore, respawn) rebuilds; so does a read
  of the partition the name is still filed under, but only while that read's
  pool is within ``daemon/api.py``'s ``_STATE_CHECK_MAX`` -- a read over the
  cap skips the check, so a large partition gone stale waits for the next
  membership change.

Rebuilding on every request instead would cost the very walk this module
exists to remove. Both directions are pinned in
``tests/test_session_state_lists.py``, and ``daemon/api.py``'s
``_STATE_CHECK_MAX`` carries the same split for the cap on the check.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Tuple

from .session import session_category


class StateLists:
    """The registry's names, sorted into its seven state partitions.

    ``names(category)`` is one partition in creation order; ``lists()`` is
    every partition in one call, which is the shape a consumer wants -- a
    caller that asks once must not have to ask per state afterwards.
    """

    def __init__(self) -> None:
        self.epoch = None
        self._names: List[str] = []
        self._rank: Dict[str, int] = {}
        self._cat: Dict[str, str] = {}
        self._by_cat: Dict[str, List[str]] = {}

    # ------------------------------------------------------------ building
    def build(self, ordered: Iterable[Tuple[str, object]], epoch) -> "StateLists":
        """Rebuild from ``(name, session)`` pairs in the manager's order."""
        names: List[str] = []
        rank: Dict[str, int] = {}
        cat: Dict[str, str] = {}
        by_cat: Dict[str, List[str]] = {}
        for position, (name, session) in enumerate(ordered):
            name = str(name)
            names.append(name)
            rank[name] = position
            category = session_category(session)
            cat[name] = category
            by_cat.setdefault(category, []).append(name)
        self._names, self._rank, self._cat, self._by_cat = names, rank, cat, by_cat
        self.epoch = epoch
        return self

    # ------------------------------------------------------------ reading
    def names(self, category: str) -> List[str]:
        """The names in one state, creation order first."""
        return list(self._by_cat.get(category, ()))

    def lists(self) -> Dict[str, List[str]]:
        """Every state's names, in one call (each one a copy)."""
        return {category: list(names) for category, names in self._by_cat.items()}

    def names_for(self, categories) -> List[str]:
        """The names in any of ``categories``, creation order first.

        ``None`` is every name (what an absent or unknown state word asks
        for). One category is that list; several are read off the whole
        order, because a broad state is a walk whatever shape it takes and
        keeping one ordered list makes that walk a dict lookup per name
        instead of a partition decision per record.
        """
        if categories is None:
            return list(self._names)
        wanted = {str(c) for c in categories}
        if len(wanted) == 1:
            return self.names(next(iter(wanted)))
        return [name for name in self._names if self._cat.get(name) in wanted]

    def counts(self) -> Dict[str, int]:
        """How many names each state holds."""
        return {category: len(names) for category, names in self._by_cat.items()}

    def category_of(self, name: str):
        """What this cache believes about one record, or None if it has no
        opinion (a name the registry did not have when the cache was built)."""
        return self._cat.get(str(name))

    def order(self) -> List[str]:
        """Every name, creation order first."""
        return list(self._names)

    # ------------------------------------------------------------ updating
    def note(self, name: str, category: str) -> None:
        """Record that ``name`` is now in ``category``, keeping its rank.

        A no-op when the cache already says so, and when it has no opinion
        about ``name`` -- a name it never saw belongs to a registry build
        that has not happened yet, and the next read rebuilds on the epoch
        that creation moved.
        """
        name = str(name)
        old = self._cat.get(name)
        if old is None or old == category:
            return
        bucket = self._by_cat.get(old)
        if bucket is not None:
            try:
                bucket.remove(name)
            except ValueError:  # pragma: no cover - a bucket that lost it
                pass
        self._cat[name] = category
        self._place(category, name, self._rank.get(name, len(self._names)))

    def _place(self, category: str, name: str, rank: int) -> None:
        """Insert ``name`` into its new bucket at its creation rank (the
        buckets are sorted by rank, so a binary search finds the slot)."""
        bucket = self._by_cat.setdefault(category, [])
        ranks = self._rank
        low, high = 0, len(bucket)
        while low < high:
            middle = (low + high) // 2
            if ranks.get(bucket[middle], 0) < rank:
                low = middle + 1
            else:
                high = middle
        bucket.insert(low, name)
