"""The mesh list's index, and what changed in it since a stamp (claunch-wj2xp).

``GET /api/mesh`` used to answer ``mesh_info`` once per mesh: every roster
row, every member's ``pending``/``owed`` (members times messages) and every
member pair. Measured 2026-11-30 on the live daemon: 29.5 MB in 4.6-7.3 s,
the encode on the event loop and 7.8% of the remaining loop-stall samples.
No reader of the list used more than a slice of it.

The list now answers one small row per mesh (``MeshManager.mesh_index_row``:
stored values and lengths only), and this module gives those rows a
revision so a reader can ask for the meshes that changed:

- Each row is compared with the one this process last answered for the same
  mesh. A row that differs takes the next revision number; a mesh that is
  gone is remembered as a removal at its own revision.
- ``stamp`` names this process and the newest revision. A reader that sends
  it back as ``since`` gets the rows whose revision is newer and the names
  removed after it. A stamp from another process (the daemon restarted), or
  older than the removals still remembered, gets the whole index -- the
  reader cannot be told what it missed, so it is told everything.

The comparison runs when the list is read, over the rows only, so a change
needs no hook in the many places the mesh state moves; what makes a row
differ is in the row (``messages``, ``member_count``, ``def_rev`` ...). The
rows are O(1) each, so a read costs the number of meshes.
"""

from __future__ import annotations

import collections
import secrets
from typing import Deque, Dict, Iterable, List, Optional, Tuple

#: Removals remembered for ``since`` answers. A reader whose stamp is older
#: than the oldest one kept gets the whole index instead of a partial one.
REMOVALS_KEPT = 1024


class MeshIndex:
    """Revisions for the mesh list's rows. Event-loop only, like the
    manager whose meshes it lists."""

    def __init__(self) -> None:
        #: Names this process; a stamp from another process is unknown.
        self.boot = secrets.token_hex(4)
        self.rev = 0
        #: name -> (row as last answered, its revision)
        self._rows: Dict[str, Tuple[dict, int]] = {}
        self._removed: Deque[Tuple[int, str]] = collections.deque()
        #: Revisions at or below this may have lost a removal.
        self._floor = 0

    def stamp(self) -> str:
        return f"{self.boot}.{self.rev}"

    def refresh(self, rows: Iterable[dict]) -> List[Tuple[dict, int]]:
        """Take the current rows (one per mesh, keyed by ``name``) and return
        each with its revision, in the order given."""
        out: List[Tuple[dict, int]] = []
        seen = set()
        for row in rows:
            name = row["name"]
            seen.add(name)
            held = self._rows.get(name)
            if held is not None and held[0] == row:
                out.append(held)
                continue
            self.rev += 1
            entry = (row, self.rev)
            self._rows[name] = entry
            out.append(entry)
        for name in [n for n in self._rows if n not in seen]:
            del self._rows[name]
            self.rev += 1
            self._removed.append((self.rev, name))
            while len(self._removed) > REMOVALS_KEPT:
                self._floor = self._removed.popleft()[0]
        return out

    def since(self, stamp: str) -> Optional[int]:
        """The revision a reader's ``stamp`` names, or None when this process
        cannot say what changed after it (another boot, a revision it never
        gave, or one older than the removals it still remembers)."""
        boot, sep, rev = str(stamp or "").partition(".")
        if not sep or boot != self.boot:
            return None
        try:
            n = int(rev)
        except ValueError:
            return None
        if n < self._floor or n > self.rev:
            return None
        return n

    def removed_after(self, rev: int) -> List[str]:
        return [name for at, name in self._removed if at > rev]
