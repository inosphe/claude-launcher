"""Finish a profile that arrived through config sync the way ``claunch create`` does.

A profile copied in from another machine -- ``claunch sync`` pulling the
server's document, or mux-relay's ``/sync`` page writing ``/api/config/doc``
(claunch-b7xml) -- gets its directory from :func:`bootstrap.reconcile`, which
only creates the storage root and seeds Claude's global config. ``claunch
create`` does three more things, and a synced profile used to miss all three:

* copy the parent's skills and MCP servers into it (Claude harness, parent set),
* converge it onto the shared plugin declaration (:mod:`plugins`),
* install claunch's MCP server and skills into it (``claunch install <p>``).

The first two are what create does without asking; :func:`setup` runs them.
The install is the step create asks about (``[Y/n]``), so it is separate
(:func:`install`) and each caller decides how to ask: the CLI asks on a
terminal (``cli._install_after_create``), the daemon reads it from the request.

Nothing here raises for a single profile's failure: the config is already
written when these run, so a failed step is reported, not rolled back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, List, Optional

from . import harnesses, lineage, profile as profile_mod
from .profile import Profile


def setup(p: Profile) -> List[str]:
    """Run create's unasked steps on ``p``; one report line per thing done or failed."""
    from . import migrate as migrate_mod, plugins as plugins_mod

    lines: List[str] = []
    if lineage.effective_harness(p) != harnesses.CLAUDE_HARNESS:
        return lines
    parent_name = lineage.get_parent(p)
    if parent_name:
        try:
            parent = profile_mod.require(parent_name)
            copied = migrate_mod.migrate(p, parent.config_dir, skills=True, mcp=True)
        except Exception as exc:  # noqa: BLE001 -- reported, the profile still exists
            lines.append(f"could not copy from parent {parent_name!r}: {exc}")
        else:
            bits = []
            if copied.skills:
                bits.append(f"skills: {', '.join(copied.skills)}")
            if copied.mcp_servers:
                bits.append(f"mcp: {', '.join(copied.mcp_servers)}")
            if bits:
                lines.append(f"copied from parent {parent_name!r} ({'; '.join(bits)})")
    try:
        shared = plugins_mod.apply_to(p)
    except Exception as exc:  # noqa: BLE001
        lines.append(f"could not apply shared plugins: {exc}")
    else:
        for action in shared.done:
            lines.append(f"applied shared {action.describe()}")
        for action, error in shared.failed:
            lines.append(
                f"could not apply shared {action.describe()}: {plugins_mod.error_line(error)}"
            )
    return lines


def install(p: Profile) -> List[str]:
    """``claunch install <p>``: register the MCP server and every skill in ``p``."""
    from . import install as install_mod

    return install_mod.install_into_profile(p)


@dataclass
class Finished:
    """What happened to one created profile (the config doc API's answer row)."""

    profile: str
    config_dir: str
    setup: List[str] = field(default_factory=list)
    #: Lines the install printed; ``None`` when it was not run.
    installed: Optional[List[str]] = None
    #: Why the install failed, if it did.
    error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "profile": self.profile,
            "config_dir": self.config_dir,
            "setup": list(self.setup),
            "installed": None if self.installed is None else list(self.installed),
            "error": self.error,
        }


def finish(created: Iterable[Profile], *, install_too: bool) -> List[Finished]:
    """:func:`setup` every profile in ``created``, then :func:`install` it if asked."""
    out: List[Finished] = []
    for p in created:
        row = Finished(profile=p.name, config_dir=str(p.config_dir), setup=setup(p))
        if install_too:
            try:
                row.installed = install(p)
            except Exception as exc:  # noqa: BLE001 -- one profile must not stop the rest
                row.error = f"install failed: {exc}"
        out.append(row)
    return out
