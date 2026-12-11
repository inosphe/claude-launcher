"""Who a session's parent is, local or on another host (claunch-oyrb6.2).

A session's parent is either a session on this daemon (``SessionDef.parent``,
a name) or a session on another host reached over the mesh relay
(``SessionDef.remote_parent`` + ``remote_parent_machine`` +
``remote_parent_mesh``). The two are never held at once: an approved remote
adoption clears ``parent`` and a local reparent or detach clears the remote
fields (daemon/manager.py).

Why not ``name@host`` in ``parent``: ``@`` is the cflow2 daemon separator
(cflow2/store.DAEMON_SEP), so a scope or recipient carrying it reads as
another daemon's and is dropped (cflow2/store.is_own). And every local path
compares parent *names* — a remote name there would hand a same-named local
session the parent's authority and its notices.

This module is the one place that reads the pair. Paths that only ever mean
a local parent (tree walks, ``runtime.driver_parent_of``) keep reading
``parent``; a path that must tell "no parent" from "a parent elsewhere" reads
:func:`of_sdef` / :func:`of_state`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

#: cflow2 run-state key holding a remote driver parent as
#: ``{"session", "machine", "mesh"}`` (cflow_clock._sync_driver_parent keeps it
#: in step with the driving session's record). Beside ``driver_parent``, which
#: stays the local parent's name.
DRIVER_PARENT_REMOTE = "driver_parent_remote"


@dataclass(frozen=True)
class ParentRef:
    """A parent session. ``machine`` is ``None`` for a parent on this daemon,
    else the mesh machine id of the parent's daemon (``member.machine``)."""

    session: str
    machine: Optional[str] = None
    mesh: Optional[str] = None

    @property
    def remote(self) -> bool:
        return bool(self.machine)

    def label(self) -> str:
        """For prose: ``s1`` or ``s1 (host yusanghyun-D09)``. Not an address —
        nothing parses it back."""
        if self.remote:
            return f"{self.session} (host {self.machine})"
        return self.session

    def as_dict(self) -> dict:
        return {"session": self.session, "machine": self.machine,
                "mesh": self.mesh}


def remote_of_sdef(sdef: Any) -> Optional[ParentRef]:
    """The remote parent recorded on a session definition, or ``None``."""
    name = str(getattr(sdef, "remote_parent", None) or "").strip()
    machine = str(getattr(sdef, "remote_parent_machine", None) or "").strip()
    if not name or not machine:
        return None
    mesh = str(getattr(sdef, "remote_parent_mesh", None) or "").strip() or None
    return ParentRef(name, machine, mesh)


def of_sdef(sdef: Any) -> Optional[ParentRef]:
    """A session definition's parent: local first, then remote, else ``None``."""
    if sdef is None:
        return None
    local = str(getattr(sdef, "parent", None) or "").strip()
    if local:
        return ParentRef(local)
    return remote_of_sdef(sdef)


def remote_of_state(state: Mapping) -> Optional[ParentRef]:
    """The remote driver parent stored in a cflow2 run state, or ``None``."""
    raw = (state or {}).get(DRIVER_PARENT_REMOTE)
    if not isinstance(raw, Mapping):
        return None
    name = str(raw.get("session") or "").strip()
    machine = str(raw.get("machine") or "").strip()
    if not name or not machine:
        return None
    return ParentRef(name, machine, str(raw.get("mesh") or "").strip() or None)


def of_state(state: Mapping, local: str = "") -> Optional[ParentRef]:
    """A run's driver parent: ``local`` (the run's ``driver_parent``, from
    ``runtime.driver_parent_of``) first, then the stored remote one."""
    local = (local or "").strip()
    if local:
        return ParentRef(local)
    return remote_of_state(state)


def previous_label(sdef: Any) -> Optional[str]:
    """The prose name of whatever parent ``sdef`` has now (local, orphaned-of
    or remote) — what a move away from it reports as ``previous``."""
    local = str(getattr(sdef, "parent", None) or "").strip()
    if local:
        return local
    remote = remote_of_sdef(sdef)
    return remote.label() if remote else None


def no_parent_reason(remote: Optional[ParentRef] = None) -> str:
    """Why a run's ``{role: parent}`` candidate asked nobody: no parent at
    all, or a parent on another host the question cannot be carried to yet
    (epic claunch-oyrb6 steps 3-4). Shown on the person's card."""
    if remote is not None and remote.remote:
        return (f"the driving session's parent {remote.session!r} is on another "
                f"host ({remote.machine}); handing a question to a remote parent "
                f"is not built yet (epic claunch-oyrb6 steps 3-4), so a person "
                f"answers")
    return "the driving session has no parent session"
