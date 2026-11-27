"""Quick job dispatch: the leader's one-form worker, preconfigured in YAML.

A leader session hands work out by spawning children, and in practice it
spawns the same *kind* of child every time: a worker-role session driving the
worker workflow, in a checkout of its own, briefed with one task. The spawn
wizard can build that child, but it asks every question every time; the
dashboard's quick-job form asks only the task and reads everything else from
here.

The defaults live in ``~/.claude-launcher/.claunch.yaml`` (see :mod:`store`), so they are the
user's to set and survive the daemon::

    quick_job:
      role: worker             # the child's role (stance at every spawn)
      workflow: ''             # cflow run started for the child; '' leaves it
                               # to the pair the parent's own run declares
      worktree: auto           # auto: a new checkout of its own; none: the
                               # parent's directory; any other word: that
                               # worktree (true/false are refused)
      name_prefix: job         # child names/worktrees are stamped after this
      task: ''                 # text placed before the typed job description

This is *defaults for a form*, not a policy: what a child may actually be is
still :mod:`spawn`'s decision, and a default that the spawn policy refuses is
refused at spawn time exactly as if it had been typed. Malformed values fall
back field by field rather than raising, the same reading discipline
:class:`~claude_launcher.spawn.SpawnPolicy` keeps — a YAML typo must read as
a wrong default, not a broken dashboard.
"""

from __future__ import annotations

from typing import Optional

from . import store
from . import worktree as worktree_mod

#: What the form offers before anybody edits the config. ``workflow`` is
#: empty on purpose: which run a child drives is the parent's pair to declare
#: (``default_child_cflow`` on the workflow the parent is running), and a name
#: hard-coded here would hand the same run to the children of a session
#: driving something else entirely -- the whole bug the pair closes. Naming
#: one still works, and overrides the pair for every quick job. The prefix
#: keeps a fleet of quick jobs recognisable in the rail.
DEFAULTS = {
    "role": "worker",
    "workflow": "",
    "worktree": worktree_mod.SPAWN_AUTO,
    "name_prefix": "job",
    "task": "",
}

#: The block's string-valued keys, for load/save symmetry.
_STR_KEYS = ("role", "workflow", "name_prefix", "task")


def load(doc: Optional[dict] = None) -> dict:
    """The ``quick_job`` block over :data:`DEFAULTS`, field by field.

    Unknown keys are dropped and wrongly-typed values fall back alone: the
    block is read on a dashboard poll, and one bad field must not take the
    other four defaults down with it.

    ``worktree`` is read by :func:`claude_launcher.worktree.spawn_choice`,
    the same reading every spawn entry point uses (claunch-ouvjx). A value
    it refuses -- the ``worktree: true`` this block used to default to, a
    ``false``, an empty string -- is not silently replaced: the field keeps
    its default and the block carries ``worktree_error``, the refusal with
    the file to fix, which the dashboard's quick-job panel shows instead of
    its spawn button. A YAML left over from before the change is refused
    the way a typed ``worktree: true`` is, rather than read as ``auto``.
    """
    raw = (doc if doc is not None else store.load()).get("quick_job")
    block = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key in _STR_KEYS:
            if isinstance(raw.get(key), str):
                block[key] = raw[key].strip()
        if "worktree" in raw:
            try:
                block["worktree"] = worktree_mod.spawn_choice(raw["worktree"])
            except worktree_mod.WorktreeError as exc:
                block["worktree_error"] = worktree_error(exc)
    return block


def worktree_error(exc: Exception) -> str:
    """The refusal of a stored ``quick_job.worktree``, with the file to fix."""
    return (
        f"quick_job.worktree in {store.path()}: {exc} -- set it to "
        "'auto' (or 'none') and save, or edit the file"
    )


def save(values: dict) -> dict:
    """Merge ``values`` into the stored block and return the result.

    A partial update on purpose — the form saves the fields it shows, and a
    key it does not name keeps its stored value. Values are normalised the
    way :func:`load` reads them, so what is written is exactly what the next
    read reports; a key that is not the block's is refused with a
    ``ValueError`` rather than stored and silently never read again.
    """
    unknown = sorted(set(values) - set(DEFAULTS))
    if unknown:
        raise ValueError(
            f"unknown quick_job key(s): {', '.join(unknown)} — "
            f"known: {', '.join(sorted(DEFAULTS))}"
        )
    clean: dict = {}
    for key in _STR_KEYS:
        if key in values:
            if not isinstance(values[key], str):
                raise ValueError(f"quick_job.{key} must be a string")
            clean[key] = values[key].strip()
    if "worktree" in values:
        try:
            clean["worktree"] = worktree_mod.spawn_choice(values["worktree"])
        except worktree_mod.WorktreeError as exc:
            raise ValueError(f"quick_job.worktree: {exc}") from None

    def put(doc: dict) -> None:
        block = doc.get("quick_job")
        if not isinstance(block, dict):
            block = {}
        block.update(clean)
        doc["quick_job"] = block

    return load(store.update(put))
