"""``--wizard``: the same session, chosen from lists instead of typed.

``new-session`` and ``spawn`` spell everything out as flags, which is what
makes them scriptable and what makes them hard to type: a session's harness,
profile, directory, role, mesh, workflow and worktree -- and a child's parent,
workspace and mesh -- are all *closed sets* the daemon already publishes, and
a human typing them from memory is guessing at names a picker could simply
show. The web dashboard has had that form for a while (harness/profile/
directory/role/resume, then the "start it working" block); this is the same
form for a terminal, so a session can be built where the person already is
instead of in a browser.

Two commands, two forms, one engine: :class:`Form` knows about rows, pickers
and eighty columns and nothing about sessions, while :class:`Wizard`
(``new-session``) and :class:`SpawnWizard` (``spawn``) each answer their own
command. Neither posts anything -- both fill in the namespace argparse would
have built and hand it back, so the policy, the refusals and the onboarding
are the daemon's, unchanged.

**Every field that has an answer set is multiple choice.** A mistyped mesh, a
workflow that is not declared in this directory, a workspace that no longer
exists -- each of those is a refusal from the daemon *after* the session was
half arranged, and the cheapest way to never provoke one is to never offer it.
Only what genuinely is free text (a name, an opening task, extra harness
flags) is typed.

The two answers the flags-only door cannot really ask for are here too:
whether to branch off into a git worktree, and whether to attach afterwards.
``--worktree`` is otherwise a yes/no prompt fired *after* the command line is
already committed, and ``-a`` is a flag you remember once you are reading the
"attach:" hint it prints.

Rendering is deliberately ASCII and self-contained: this paints into a Windows
console as often as a Unix terminal, and a box-drawing character on a legacy
code page arrives as a question mark -- or as an encoding error that takes the
form down with it. The raw-terminal and keyboard-read layers are borrowed from
:mod:`attach`, which already solved reading arrow keys on both platforms.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import unicodedata
from datetime import datetime
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Dict, List, Optional

from . import worktree
from .codex_mode import (
    runtime_args as _codex_runtime_args,
    runtime_state as _codex_runtime_state,
)
from .cflow.model import FILTER_TYPES, RoleFilter
from .store import ROLE_WORKFLOW_NONE

#: Value of the worktree picker's "name it myself" entry. Not a name anyone
#: could type (``validate_name`` rejects the space), so it cannot collide with
#: a real worktree.
NAME_IT = "@name it"

#: The resume picker's "let claude ask" entry. The API spells that as the
#: empty string, which the form already spends on "(new conversation)".
PICKER = "@picker"


# --------------------------------------------------------------------------- #
# terminal text
# --------------------------------------------------------------------------- #
def width(text: str) -> int:
    """Columns ``text`` occupies, counting CJK/full-width cells as two.

    Paths and session names are the user's, not ours: a Korean directory name
    in the Directory picker would otherwise push every column right of it out
    of alignment.
    """
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def fit(text: str, cols: int) -> str:
    """``text`` truncated to ``cols`` display columns, with an ASCII ellipsis."""
    if cols <= 0:
        return ""
    if width(text) <= cols:
        return text
    if cols <= 3:
        return "." * cols
    out: List[str] = []
    used = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (
            2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        )
        if used + w > cols - 3:
            break
        out.append(ch)
        used += w
    return "".join(out) + "..."


def pad(text: str, cols: int) -> str:
    """``text`` padded with spaces to ``cols`` display columns."""
    return text + " " * max(0, cols - width(text))


# --------------------------------------------------------------------------- #
# keyboard
# --------------------------------------------------------------------------- #
#: Escape sequences a terminal in raw mode delivers as one chunk, mapped to
#: the key names the form reasons about. Both the CSI (``ESC [``) and SS3
#: (``ESC O``) spellings of the arrows are listed: Windows' VT input emits the
#: first, a Unix terminal in application-cursor mode the second.
_SEQUENCES = {
    "[A": "up", "[B": "down", "[C": "right", "[D": "left",
    "OA": "up", "OB": "down", "OC": "right", "OD": "left",
    "[H": "home", "[F": "end", "OH": "home", "OF": "end",
    "[1~": "home", "[4~": "end", "[7~": "home", "[8~": "end",
    "[5~": "pageup", "[6~": "pagedown",
    "[3~": "delete", "[Z": "backtab",
}

#: Control characters with a name. Enter has both spellings: a raw Unix
#: terminal sends CR, a Windows console can send LF.
_CONTROLS = {
    "\r": "enter", "\n": "enter", "\t": "tab", " ": "space",
    "\x7f": "backspace", "\x08": "backspace",
    "\x03": "cancel",    # Ctrl+C
    "\x04": "cancel",    # Ctrl+D
    "\x13": "submit",    # Ctrl+S
    "\x01": "home",      # Ctrl+A
    "\x05": "end",       # Ctrl+E
    "\x15": "killline",  # Ctrl+U
}


def decode_keys(text: str) -> List[str]:
    """Split raw terminal input into key names and literal characters.

    A key is either a name from the tables above or a single printable
    character (which is what a text field inserts). Unknown escape sequences
    are swallowed whole rather than typed: a mouse report or an unmapped
    function key must not end up inside somebody's opening task.
    """
    keys: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            rest = text[i + 1:]
            if not rest:
                keys.append("escape")
                i += 1
                continue
            matched, key = "", ""
            for seq, name in _SEQUENCES.items():
                if rest.startswith(seq) and len(seq) > len(matched):
                    matched, key = seq, name
            if matched:
                keys.append(key)
                i += 1 + len(matched)
                continue
            if rest[0] in "[O":
                j = 1
                while j < len(rest) and not ("@" <= rest[j] <= "~"):
                    j += 1
                i += 1 + min(j + 1, len(rest))
                continue
            keys.append("escape")
            i += 1
            continue
        name = _CONTROLS.get(ch)
        if name:
            keys.append(name)
        elif ch >= " ":
            keys.append(ch)
        i += 1
    return keys


# --------------------------------------------------------------------------- #
# fields
# --------------------------------------------------------------------------- #
@dataclass
class Option:
    """One answer in a picker."""

    label: str
    value: Any
    detail: str = ""
    #: Shown but unpickable -- a harness that is not installed, a workspace
    #: whose directory is gone. Hiding those would read as "claunch does not
    #: know about pi", which is the wrong thing to learn.
    disabled: bool = False


@dataclass
class Field:
    key: str
    label: str
    #: Section heading this field opens, if any (drawn above it).
    section: str = ""
    #: What this field is for, one line, shown while it has the cursor.
    hint: str = ""
    hidden: bool = False
    disabled: bool = False
    #: Why it is disabled -- shown in place of the value, so a greyed-out row
    #: never leaves the reader guessing.
    disabled_note: str = ""

    @property
    def selectable(self) -> bool:
        return not self.hidden and not self.disabled

    def display(self) -> str:  # pragma: no cover - overridden
        return ""


@dataclass
class ChoiceField(Field):
    options: List[Option] = dataclass_field(default_factory=list)
    index: int = 0
    #: Rendered when there is nothing to pick from.
    empty: str = "(none available)"

    @property
    def value(self) -> Any:
        if not self.options:
            return None
        return self.options[self.index].value

    def display(self) -> str:
        if not self.options:
            return self.empty
        opt = self.options[self.index]
        return f"{opt.label}  {opt.detail}".rstrip() if opt.detail else opt.label

    def select(self, value: Any) -> bool:
        """Move to the option holding ``value``; False when there is none."""
        for i, opt in enumerate(self.options):
            if opt.value == value and not opt.disabled:
                self.index = i
                return True
        return False

    def cycle(self, step: int) -> None:
        """Next/previous pickable option, without wrapping past the ends."""
        i = self.index
        for _ in range(len(self.options)):
            i += step
            if not 0 <= i < len(self.options):
                return
            if not self.options[i].disabled:
                self.index = i
                return


@dataclass
class MultiField(ChoiceField):
    """A picker where several answers stand at once (mesh ``--connect``)."""

    chosen: List[Any] = dataclass_field(default_factory=list)

    @property
    def value(self) -> List[Any]:
        return list(self.chosen)

    def toggle(self, index: int) -> None:
        if not 0 <= index < len(self.options):
            return
        value = self.options[index].value
        if value in self.chosen:
            self.chosen.remove(value)
        else:
            self.chosen.append(value)

    def display(self) -> str:
        if not self.options:
            return self.empty
        if not self.chosen:
            return "(the whole mesh)"
        return ", ".join(str(v) for v in self.chosen)


@dataclass
class CheckboxField(Field):
    """One boolean answer, rendered and operated as a checkbox.

    Most boolean answers in the wizard are sentences whose two alternatives
    need a picker (for example, whether the daemon restores a session).  A
    harness runtime switch is different: its name already states the whole
    setting, and opening a two-row picker only obscures that it is a toggle.
    ``Space``/``Enter`` toggle it directly; left and right retain the form's
    usual false/true keyboard convention.
    """

    checked: bool = False

    @property
    def value(self) -> bool:
        return bool(self.checked)

    def display(self) -> str:
        return "[x] enabled" if self.checked else "[ ] disabled"

    def select(self, value: Any) -> bool:
        self.checked = bool(value)
        return True


@dataclass
class TextField(Field):
    text: str = ""
    placeholder: str = ""

    @property
    def value(self) -> str:
        return self.text.strip()

    def display(self) -> str:
        return self.text if self.text else self.placeholder


@dataclass
class ActionField(Field):
    """The Create row -- a field, so Enter means the same thing everywhere."""

    def display(self) -> str:
        return ""


# --------------------------------------------------------------------------- #
# where the answers come from
# --------------------------------------------------------------------------- #
class Sources:
    """The closed sets the form offers, and where each one is read from.

    An object rather than a dict of lists because two of them depend on an
    answer given *in* the form: the workflows declared in a directory follow
    the Directory picker, and a mesh's roster follows the Mesh picker. Tests
    subclass this; :class:`DaemonSources` is the real one.
    """

    def harnesses(self) -> List[dict]:
        return [{"name": "claude", "available": True, "description": ""}]

    def profiles(self) -> List[str]:
        return []

    def profile_selectors(self) -> List[str]:
        """Execution choices; old sources fall back to their bare profiles."""
        return self.profiles()

    def profile_options(self) -> List[dict]:
        return [
            {"value": value, "label": value}
            for value in self.profile_selectors()
        ]

    def profile_details(self) -> List[dict]:
        return [
            {
                "name": name,
                "harness": "claude",
                "harness_available": True,
                "borrow_allowed": True,
                "borrow_mode": "provider-token",
            }
            for name in self.profiles()
        ]

    def profile_harness(self, name: str) -> dict:
        for item in self.profile_details():
            if item.get("name") == name:
                return item
        return {"name": name, "harness": "", "harness_available": False}

    def borrow_options(self, profile_selector: str) -> List[dict]:
        return [
            {
                "name": name,
                "label": name,
                "selectable": True,
                "valid": True,
                "message": "",
            }
            for name in self.profiles()
        ]

    def workspaces(self) -> List[dict]:
        return []

    def projects(self) -> List[dict]:
        """The projects a session can be filed under, the default one first.

        Rows exactly as ``/api/projects`` publishes them
        (:meth:`projects.Project.to_dict`): ``name``, ``default_workspace``,
        ``default_cwd``, ``is_default``. Empty from a daemon too old to serve
        them, and the form then has no Project row to show -- the launch files
        under the default project, which is what it did before the row existed.
        """
        return []

    def roles(self) -> List[dict]:
        return []

    def roles_for(self, mesh: str) -> List[dict]:
        """The selected mesh's vocabulary; packaged roles as a fallback."""
        return self.roles()

    def sessions(self) -> List[dict]:
        return []

    def session(self, name: str) -> dict:
        """One session's whole row, ``{}`` when there is none.

        The list rows may be a projection (:meth:`DaemonSources.sessions`);
        what the form inherits from a parent (model, effort, args, tools,
        borrow, ...) is read off this row instead.
        """
        for s in self.sessions() or []:
            if s.get("name") == name:
                return s
        return {}

    def resumable(self) -> List[dict]:
        return []

    def spawn_report(self, parent: str) -> dict:
        """What ``parent`` may spawn right now: the policy, and its budget.

        The daemon answers this per session rather than per machine, and the
        spawn form is built out of it -- which fields are unlockable, which
        workspaces a child may be sent to, and whether there is a slot left at
        all. Empty when it cannot be asked, which reads as "nothing unlocked".
        """
        return {}

    def meshes(self) -> List[dict]:
        return []

    def mesh_of(self, session: str) -> str:
        """The mesh ``session`` is a member of, or "" -- the child's default."""
        return ""

    def members(self, mesh: str) -> List[str]:
        return []

    def issues(self, cwd: str, parent: str = "") -> List[dict]:
        """The board issues a session created in ``cwd`` could be put on.

        Each row is the daemon's own verdict as well as the issue: ``mode``
        (``assigned`` — nobody holds it, it would be assigned; ``joined`` — a
        running session holds it and the assignment would stay put) and
        ``held_by``. The form only shows what the daemon already decided, so
        the row a user reads and the thing that then happens cannot disagree.
        """
        return []

    def workflows(self, cwd: str) -> List[dict]:
        """The cflow workflows declared in ``cwd``.

        Entries are mappings -- name, default_role, priority, filter_roles
        (see :func:`_workflow_entry`); a bare name is accepted from simpler
        sources and reads as a workflow with none of that declared.
        """
        return []

    def git(self, cwd: str) -> dict:
        """What ``cwd`` looks like to git: ``repo``, ``branch``, ``branches``,
        ``worktrees``.

        One question, because the worktree rows need all four and they have
        to agree: offering a branch list read from one directory beside a
        worktree list read from another is how a picker starts lying.
        """
        return {"repo": False, "branch": "", "branches": [], "worktrees": []}


class DaemonSources(Sources):
    """The live sets: the daemon's API for everything it knows, git for the
    rest.

    Every list is fetched once and cached. The form is open for seconds, and a
    refetch mid-form would be a picker that changes under the cursor -- the
    web UI polls because it is a dashboard that stays open, which this is not.
    A daemon that cannot answer leaves that one picker empty rather than
    failing the wizard: an old daemon still creates sessions perfectly well.
    """

    def __init__(self, client) -> None:
        self.client = client
        self._cache: Dict[str, Any] = {}

    def _get(self, key: str, path: str, field: str, default):
        if key in self._cache:
            return self._cache[key]
        try:
            doc = self.client.get(path)
            value = doc.get(field) or default
        except Exception:
            value = default
        self._cache[key] = value
        return value

    def harnesses(self) -> List[dict]:
        return self._get(
            "harnesses", "/api/harnesses", "harnesses",
            [{"name": "claude", "available": True, "description": ""}],
        )

    def profiles(self) -> List[str]:
        return self._get("profiles", "/api/profiles", "profiles", [])

    def profile_selectors(self) -> List[str]:
        return self._get(
            "profile_selectors", "/api/profiles", "profile_selectors", []
        ) or self.profiles()

    def profile_options(self) -> List[dict]:
        options = self._get(
            "profile_options", "/api/profiles", "profile_options", []
        )
        return options or super().profile_options()

    def profile_details(self) -> List[dict]:
        details = self._get(
            "profile_details", "/api/profiles", "profile_details", []
        )
        return details or super().profile_details()

    def borrow_options(self, profile_selector: str) -> List[dict]:
        from urllib.parse import quote

        selector = str(profile_selector or "")
        key = "borrow_options:" + selector
        return self._get(
            key,
            "/api/borrow-options?profile=" + quote(selector, safe=""),
            "options",
            [],
        )

    def workspaces(self) -> List[dict]:
        return self._get("workspaces", "/api/workspaces", "workspaces", [])

    def projects(self) -> List[dict]:
        return self._get("projects", "/api/projects", "projects", [])

    def roles(self) -> List[dict]:
        return self._get("roles", "/api/roles", "roles", [])

    def roles_for(self, mesh: str) -> List[dict]:
        if not mesh:
            return self.roles()
        from urllib.parse import quote

        quoted = quote(mesh, safe="")
        return self._get(
            f"roles:{mesh}", f"/api/mesh/{quoted}/roles", "roles", []
        )

    def sessions(self) -> List[dict]:
        # The ``picker`` field preset: the keys the Parent and Resume pickers
        # and the mesh member filter read (daemon/session_listing.py). Every
        # session -- the picker shows exited and archived ones too, so the
        # state is named: the list's default is ``current`` now
        # (claunch-0ephi.9). A parent's whole definition comes from
        # :meth:`session` (claunch-pxir7.4).
        return self._get("sessions", "/api/sessions?fields=picker&state=all", "sessions", [])

    def session(self, name: str) -> dict:
        """``GET /api/sessions/{name}``, the parent's whole row.

        A 404 (the record is gone) answers ``{}``: the session is in no list
        either, so the form inherits nothing, as it did when this was a scan
        of the full list. Any other failure (a daemon that does not answer,
        or one too old for the route) falls back to the picker row, the
        closest thing the form has.
        """
        if not name:
            return {}
        key = "session:" + name
        if key not in self._cache:
            from urllib.parse import quote

            try:
                row = self.client.get(f"/api/sessions/{quote(name, safe='')}")
                self._cache[key] = row if isinstance(row, dict) else {}
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    self._cache[key] = {}
                else:
                    self._cache[key] = super().session(name)
        return self._cache[key]

    def resumable(self) -> List[dict]:
        # A session with no pinned conversation has nothing to resume; an
        # exited one does, and picking that up elsewhere is the whole point.
        return [s for s in self.sessions() if s.get("conversation_id")]

    def spawn_report(self, parent: str) -> dict:
        key = "spawn:" + parent
        if key not in self._cache:
            from urllib.parse import quote

            try:
                self._cache[key] = self.client.get(
                    f"/api/sessions/{quote(parent)}/children"
                )
            except Exception:
                # An unknown parent, or a daemon too old to report: the form
                # falls back to "nothing unlocked", which is the policy's own
                # default and refuses nothing the daemon would have allowed.
                self._cache[key] = {}
        return self._cache[key]

    def meshes(self) -> List[dict]:
        # The index: one row per mesh, no roster (claunch-wj2xp). The pickers
        # read names; a roster is read per mesh (`members`).
        return self._get("meshes", "/api/mesh", "meshes", [])

    def mesh_of(self, session: str) -> str:
        # The daemon's own answer for the session (`parent_meshes` of the
        # spawn report, `MeshManager.meshes_for_session`) rather than a scan
        # of every roster, which the mesh index no longer carries.
        for row in self.spawn_report(session).get("parent_meshes") or []:
            if isinstance(row, dict) and not row.get("parent_channel"):
                return str(row.get("mesh") or "")
        return ""

    def _roster(self, mesh: str) -> List[dict]:
        """``mesh``'s current members, walked a page at a time from
        ``/api/mesh/<name>/members``; the mesh document's ``members`` on a
        daemon that predates the paged route."""
        key = "roster:" + mesh
        if key in self._cache:
            return self._cache[key]
        from urllib.parse import quote

        rows: List[dict] = []
        cursor = None
        try:
            while True:
                path = f"/api/mesh/{quote(mesh, safe='@')}/members"
                if cursor:
                    path += "?cursor=" + quote(cursor)
                page = self.client.get(path)
                rows.extend(page.get("members") or [])
                cursor = page.get("next_cursor")
                if not cursor:
                    break
        except Exception as exc:  # noqa: BLE001 - an old daemon, or none
            # 405: a daemon started before the paged route (it has only the
            # POST that joins). Anything else leaves what was read.
            if not rows and getattr(exc, "status", None) in (404, 405):
                try:
                    rows = self.client.get(
                        f"/api/mesh/{quote(mesh, safe='@')}"
                    ).get("members") or []
                except Exception:  # noqa: BLE001 - the picker is then empty
                    rows = []
        self._cache[key] = rows
        return rows

    def members(self, mesh: str) -> List[str]:
        sessions = {str(s.get("name") or ""): s for s in self.sessions()}

        def connectable(member: dict) -> bool:
            # A remote daemon owns its session lifecycle, so this daemon has
            # no local status record on which to reject it.  Local dead or
            # archived sessions cannot receive a newly-created child's mesh
            # messages and therefore do not belong in this picker.
            if member.get("local") is False:
                return True
            session = sessions.get(str(member.get("session") or ""))
            return session is None or (
                session.get("status") != "exited"
                and not session.get("archived_at")
            )

        if not any(m.get("name") == mesh for m in self.meshes()):
            return []
        return [
            str(x.get("handle") or "")
            for x in self._roster(mesh)
            if x.get("handle") and connectable(x)
        ]

    def issues(self, cwd: str, parent: str = "") -> List[dict]:
        key = f"beads:{cwd}:{parent}"
        if key in self._cache:
            return self._cache[key]
        from urllib.parse import quote

        try:
            doc = self.client.get(
                "/api/beads/candidates?cwd=" + quote(cwd)
                + ("&parent=" + quote(parent) if parent else "")
            )
            rows = [i for i in (doc.get("issues") or []) if i.get("id")]
        except Exception:
            # No board, no br, or a daemon too old to answer: the picker is
            # empty and the other two answers still work. A wizard that
            # refused because the board could not be read would be refusing
            # over the one field that is optional.
            rows = []
        self._cache[key] = rows
        return rows

    def workflows(self, cwd: str) -> List[dict]:
        key = "wf:" + cwd
        if key in self._cache:
            return self._cache[key]
        try:
            from urllib.parse import quote

            doc = self.client.get(f"/api/cflow/workflows?cwd={quote(cwd)}")
            entries = [
                _workflow_entry(w)
                for w in (doc.get("workflows") or [])
                if not (isinstance(w, dict) and w.get("error"))
            ]
            overrides = doc.get("role_workflows")
        except Exception:
            entries, overrides = [], None
        self._cache[key] = [e for e in entries if e["name"]]
        self._cache["rw:" + cwd] = _role_overrides(overrides)
        return self._cache[key]

    def role_workflows(self, cwd: str) -> Dict[str, str]:
        """Settings' per-role auto-pick overrides, served with ``cwd``'s
        workflow list (an older daemon serves none)."""
        if "rw:" + cwd not in self._cache:
            self.workflows(cwd)
        return self._cache.get("rw:" + cwd) or {}

    def git(self, cwd: str) -> dict:
        key = "git:" + cwd
        if key in self._cache:
            return self._cache[key]
        from urllib.parse import quote

        try:
            doc = self.client.get(f"/api/git?cwd={quote(cwd)}")
        except Exception:
            # Asked of the daemon rather than of git directly, because the
            # directory being described is the daemon's -- a parent's cwd, a
            # registered workspace -- and only the same-machine case makes
            # the two readings identical. A daemon too old to answer leaves
            # that case working.
            doc = worktree.info(cwd)
        self._cache[key] = doc
        return doc




# --------------------------------------------------------------------------- #
# the worktree rows, which both forms ask exactly the same way
# --------------------------------------------------------------------------- #
#: The four answers the board question has, in the order they are offered:
#: mint one from the task (the default, and what every release before this
#: did), pick one that already exists, or none at all -- and "none at all"
#: is two answers, because it leaves the session without a goal and the two
#: shapes say opposite things about what it should then do. BEADS_NONE keeps
#: its old spelling on the wire so a preset or a script that already says
#: "none" keeps meaning what it meant.
BEADS_NEW = "new"
BEADS_PICK = "existing"
BEADS_NONE = "none"
BEADS_NONE_AUTO = "none-auto"


def issue_fields(
    preset: str = "", *, none: bool = False, none_auto: bool = False,
    pending: bool = False, text: str = "", section: str = "",
) -> List[Field]:
    """The board rows, asked identically by ``new-session`` and ``spawn``.

    Three rows rather than one picker with four kinds of entry in it: the
    *mode* is a closed question with four answers and belongs on its own
    line, and each of the two rows under it is a question only under one of
    those answers. :func:`sync_issues` fills them and hides each under the
    answers it does not belong to.

    The text row is what the minted issue SAYS. It exists because the two
    things that used to share the opening task are not the same thing: the
    task is what the session is told when it boots, the issue is the record
    of the work, and an operator with a specification to file wants it on the
    board rather than in a terminal's scrollback. Left empty it changes
    nothing -- the issue is minted from the task, as it always was.
    """
    # The two "no issue" rows say what PICKING one would do rather than just
    # naming the absence. They are the same absence on the board and opposite
    # instructions to the session, and the session cannot tell them apart by
    # looking: one answer covering both is what left it inferring, and
    # inferring is how a session told "no issue" went looking for one.
    mode = ChoiceField(
        key="beads", label="Board", section=section,
        hint="the issue this session works: a new one, one that already "
             "exists, or none -- and if none, whether it goes and finds its "
             "own work or waits for you",
        options=[
            Option("new issue", BEADS_NEW),
            Option("an existing issue", BEADS_PICK),
            Option("no issue -- wait for my instructions", BEADS_NONE),
            Option("no issue -- it picks its own off the board", BEADS_NONE_AUTO),
        ],
    )
    # A flag given alongside --wizard pre-fills its field, the same way every
    # other row on these forms is pre-filled.
    mode.select(
        BEADS_NONE_AUTO if none_auto
        else BEADS_NONE if none
        else BEADS_PICK if preset or pending
        else BEADS_NEW
    )
    issue_text = TextField(
        key="issue_text", label="Issue text",
        placeholder="(empty: the opening task is used)",
        hint="what the new issue says -- first line is its title, the whole "
             "of it the goal; the session is told to go read it",
        text=text or "",
    )
    issue = ChoiceField(
        key="issue", label="Issue",
        hint="picked from this directory's board; a row saying 'held by' "
             "would be JOINED, not assigned -- the holder keeps it",
        options=[],
        empty="(no open issue on this directory's board)",
    )
    if preset:
        # Carried even when the daemon cannot list the board, so a preset id
        # from the command line is never silently dropped.
        issue.options = [Option(preset, preset)]
    elif pending:
        issue.options = [_PENDING_OPTION]
    return [mode, issue_text, issue]


#: The pick row's last entry: "an existing issue", none named yet
#: (claunch-5p2j4). Its value is the empty id, which :func:`issue_pending`
#: reads as that answer. Without it the row could not be left empty unless the
#: board had nothing on it -- and an empty row used to go out as "new".
_PENDING_OPTION = Option(
    "(not picked yet -- name it later)", "",
    "nothing is minted; the session waits to be told which",
)


def _issue_option(row: dict) -> Option:
    """One board row as the picker draws it: what it is, and what picking it
    would DO — the second half being the part a user cannot infer."""
    iid = str(row.get("id") or "")
    title = str(row.get("title") or "").strip()
    label = f"{iid}  {title}".rstrip()
    bits = [str(row.get("status") or "")]
    if row.get("held_by"):
        bits.append(f"held by {row['held_by']} -- JOIN, not assign")
    return Option(label, iid, ", ".join(b for b in bits if b))


def sync_issues(form: "Form", cwd: str, *, parent: str = "") -> None:
    """Refill the issue picker for ``cwd`` and hide each conditional row
    unless it is the answer it belongs to.

    Refetched only when the directory (or the parent whose directory it is)
    actually changed, like every other conditional list on these forms — a
    picker that reloads under the cursor is a picker that moves while it is
    being read.

    The text row is hidden rather than cleared under the other two answers:
    somebody who types a specification, changes their mind about the mode and
    changes it back should find their words where they left them.
    """
    mode = form.value("beads")
    form.field("issue_text").hidden = mode != BEADS_NEW
    issue = form.field("issue")
    issue.hidden = mode != BEADS_PICK
    if issue.hidden:
        return
    key = (cwd, parent)
    if form._issues_for != key:
        form._issues_for = key
        chosen = issue.value
        rows = form.sources.issues(cwd, parent) or []
        issue.options = [_issue_option(r) for r in rows] + [_PENDING_OPTION]
        if chosen == "":
            issue.select("")
        elif chosen and not issue.select(chosen):
            # A preset (or a previous directory's pick) that this board does
            # not have: kept as its own row rather than dropped, so the user
            # sees the id they asked for instead of a silently different one.
            issue.options.insert(0, Option(str(chosen), chosen, "not on this board"))
            issue.index = 0


def issue_answers(form: "Form") -> "tuple":
    """``(issue, no_issue, no_issue_auto, issue_text)`` — the flags the
    commands take.

    Only ever one of them at a time: the mode row decides which, and the ones
    that do not belong to it come back empty. The form is the one place that
    holds all of them at once (a hidden row keeps its value), so it is also
    the place that has to drop the ones the answer does not mean.
    """
    mode = form.value("beads")
    if mode == BEADS_NONE:
        return None, True, False, None
    if mode == BEADS_NONE_AUTO:
        return None, False, True, None
    if mode == BEADS_PICK:
        return (form.value("issue") or None), False, False, None
    return None, False, False, (form.value("issue_text") or None)


def issue_pending(form: "Form") -> bool:
    """True when the answer is "an existing issue" with none picked yet
    (``--issue-pending``, claunch-5p2j4).

    Kept out of :func:`issue_answers` so its four callers keep their shape:
    this is the one answer that the pick row reaches with nothing in it, and
    sending nothing there used to read as "new issue" and mint one from the
    task for work that already had an issue.
    """
    return form.value("beads") == BEADS_PICK and not form.value("issue")


def worktree_fields(auto_detail: str, section: str = "") -> List[Field]:
    """The four rows that put a launch in a checkout of its own.

    Four and not one because they are four different questions and three of
    them only exist once the one above has been answered: *which* checkout,
    *called* what, brought up to date or not, and up to date with *what*.

    They are built here rather than in each form because a child asks them
    identically to a parent -- the directory being branched differs, and
    nothing else does.
    """
    return [
        ChoiceField(
            key="worktree", label="Worktree", section=section,
            hint="a checkout of its own, so this agent cannot collide with "
                 "another working in the same repository",
            options=[],
        ),
        TextField(
            key="worktree_name", label="Worktree name",
            placeholder="(auto)",
            hint="also the branch name; an existing one is returned to, not rebuilt",
        ),
        ChoiceField(
            key="branch_from", label="Branch from",
            hint="where the NEW branch starts: another worktree (its branch, "
                 "committed work only) or a branch; an existing checkout "
                 "keeps its own branch and is offered Update instead",
            options=[],
        ),
        ChoiceField(
            key="update", label="Update",
            hint="a checkout you come back to is as far behind as the day you "
                 "left it",
            options=[
                Option("(no) - open it exactly as you left it", False),
                Option("yes - rebase it onto a branch first", True),
            ],
        ),
        ChoiceField(
            key="rebase_onto", label="Rebase onto",
            hint="the branch to catch up with; a rebase that cannot be done "
                 "cleanly refuses the launch rather than half-doing it",
            options=[],
        ),
    ]


def sync_worktree(form: "Form", cwd: str, *, allowed: bool = True, note: str = "") -> None:
    """Rebuild the worktree rows for ``cwd``, and hide the ones that do not
    apply yet.

    ``allowed`` is the policy's answer (``spawn.allow_worktree``); a locked
    row is greyed with the key that opens it rather than removed, while a
    directory that is no repository at all takes the rows away entirely --
    there is nothing there to be wrong about.
    """
    wt = form.field("worktree")
    signature = (cwd, allowed)
    if getattr(form, "_worktrees_for", None) != signature:
        form._worktrees_for = signature
        keep = wt.value
        info = form.sources.git(cwd) if cwd else {}
        # How a NEW checkout would be made (worktree.creation_mode), named on
        # the two "new worktree" rows so it is seen before it is chosen.
        form._worktree_create = info.get("create") or {}
        if not allowed:
            wt.options, wt.hidden, wt.disabled = [], False, True
            wt.disabled_note = note
        elif info.get("repo"):
            wt.options = [
                Option("(none) - work in the directory as it stands", False),
                Option("new worktree", "", auto_detail(form)),
                Option("new worktree, named...", NAME_IT, create_detail(form)),
            ] + [
                Option(n, n, "existing") for n in (info.get("worktrees") or [])
            ]
            wt.index = 0
            wt.select(keep)
            wt.hidden, wt.disabled = False, False
        else:
            wt.options, wt.hidden, wt.disabled = [], True, False

        # The branch this checkout is cut from is the one worth catching up
        # with, so it leads the list: `master` for a launch from the main
        # checkout, the parent's own branch for a child.
        base = form.field("rebase_onto")
        here = info.get("branch") or ""
        base.options = (
            [Option(here, here, "the branch this one is cut from")] if here else []
        ) + [Option(b, b) for b in (info.get("branches") or []) if b != here]
        base.index = 0

        # Where a NEW checkout starts. The default is the main checkout's
        # HEAD (what the daemon cuts from when nothing is named), named here
        # because it is not always the trunk. A branch row is spelled
        # refs/heads/<name> so it is never read as a worktree of that name.
        start = form.field("branch_from")
        head = info.get("root_branch") or ""
        on_wt = info.get("worktree_branches") or {}
        start.options = [
            Option("(HEAD)", "", f"the main checkout, on {head}" if head
                   else "the main checkout's HEAD"),
        ] + [
            Option(n, n, f"worktree, on {on_wt[n]}" if on_wt.get(n) else "worktree")
            for n in (info.get("worktrees") or [])
        ] + [
            Option(b, f"refs/heads/{b}", "branch")
            for b in (info.get("branches") or [])
            if b not in set(on_wt.values())
        ]
        start.index = 0

    # Re-read every pass, not only when the list is rebuilt: a child's
    # auto-name is made of answers given further down the form, and a picker
    # showing the name it *would* have had is worse than showing none.
    for opt in wt.options:
        if opt.value == "":
            opt.detail = auto_detail(form)

    reusing = isinstance(wt.value, str) and wt.value not in ("", NAME_IT)
    form.field("worktree_name").hidden = not wt.selectable or wt.value != NAME_IT
    # One question per kind of checkout: a new one is asked where it starts,
    # a reused one whether to catch up (Update / Rebase onto) -- never both,
    # which the daemon refuses anyway (worktree._checkout).
    form.field("branch_from").hidden = (
        not wt.selectable or wt.value not in ("", NAME_IT)
    )
    # Only a *reused* checkout can be behind: a new one is cut from the
    # repository as it stands, so there is nothing for it to catch up on.
    form.field("update").hidden = not wt.selectable or not reusing
    form.field("rebase_onto").hidden = (
        form.field("update").hidden or not form.value("update")
    )


def auto_detail(form: "Form") -> str:
    """What "new worktree" would call itself, spelled out in the picker --
    and how it would be made, when the daemon said."""
    name = form.auto_worktree_name()
    named = f"auto-named: {name}" if name else "auto-named"
    how = create_detail(form)
    return f"{named} · {how}" if how else named


def create_detail(form: "Form") -> str:
    """How a new checkout of the form's repository would be made: the
    copy-on-write case and the full-copy case it can silently become are
    the two a person needs to see before choosing (worktree.creation_mode)."""
    create = getattr(form, "_worktree_create", None) or {}
    return worktree.MODE_WORDS.get(create.get("mode", ""), create.get("mode", ""))


def check_worktree(form: "Form") -> List[tuple]:
    """``(field, why)`` for a worktree answer the launch could not carry out."""
    out: List[tuple] = []
    if form.field("worktree_name").selectable and form.value("worktree_name"):
        try:
            worktree.validate_name(form.value("worktree_name"))
        except worktree.WorktreeError as exc:
            out.append(("worktree_name", str(exc)))
    if form.value("update") and not form.value("rebase_onto"):
        out.append((
            "rebase_onto",
            "nothing to rebase onto: this repository reports no branches, so "
            "pick 'no' under Update",
        ))
    return out


def branch_from_answer(form: "Form") -> str:
    """Where a new checkout starts, or "" for the daemon's default."""
    field = form.field("branch_from")
    return "" if field.hidden or not field.selectable else str(field.value or "")


def worktree_answer(form: "Form") -> tuple:
    """``(worktree choice, rebase base)`` in the spelling the flags use."""
    wt = form.field("worktree")
    choice = wt.value
    if not wt.selectable or choice is False or choice is None:
        # Answered, and answered "no": leaving it as ASK would put the old
        # y/N prompt on the screen straight after a form that just asked.
        return worktree.NEVER, ""
    if choice == NAME_IT:
        choice = form.value("worktree_name") or form.auto_worktree_name()
    base = str(form.value("rebase_onto") or "") if form.value("update") else ""
    return choice, base


# --------------------------------------------------------------------------- #
# the Workflow row: shared between the two forms, like the worktree rows
# --------------------------------------------------------------------------- #
def _workflow_entry(raw) -> dict:
    """One workflow the sources offered, normalized.

    The daemon serves mappings (name, description, default_role, priority,
    filter_roles); a bare name -- an older daemon, a simpler test double --
    reads as a workflow that volunteers for nobody and says nothing about
    itself.
    """
    if isinstance(raw, dict):
        try:
            priority = int(raw.get("priority") or 0)
        except (TypeError, ValueError):
            # Every other field here degrades rather than raises, and this is
            # the one coercion that can throw. A picker that dies because one
            # workflow in the list carried a priority the parser would have
            # refused is worse than that workflow sorting as unranked.
            priority = 0
        return {
            "name": str(raw.get("name") or ""),
            "description": str(raw.get("description") or ""),
            "default_role": str(raw.get("default_role") or "").strip().lower(),
            "priority": priority,
            "filter_roles": raw.get("filter_roles"),
            # cflow v2 runs beside v1 (docs/cflow-v2.md): the daemon tells
            # the two apart by `version` and marks v1 `deprecated`. An older
            # daemon says neither, and its entries read as plain v1.
            "version": 2 if raw.get("version") == 2 else 1,
            "deprecated": bool(raw.get("deprecated")),
            # a v2 workflow's typed start inputs (docs/cflow-v2.md 2.6)
            "inputs": list(raw.get("inputs") or []) if raw.get("version") == 2 else [],
        }
    return {
        "name": str(raw or ""), "description": "", "default_role": "",
        "priority": 0, "filter_roles": None, "version": 1, "deprecated": False,
        "inputs": [],
    }


def ask_inputs(fields: List[dict], ask=input, say=print) -> dict:
    """Prompt each declared start input of a v2 workflow on the terminal,
    one line at a time (``fields`` = the list entry's ``inputs``). Kept
    plain on purpose: the dashboard's form is the rich surface. A blank
    answer leaves the input to its default; the daemon validates the result
    (``cflow2/inputs.normalize``) and refuses the create naming the field.

    ``text`` and ``list`` read lines until a blank one; ``invariants`` and
    ``acceptance`` read a text and an optional probe per item until a blank
    text."""
    out: dict = {}
    if not fields:
        return out
    say("This workflow takes start inputs (blank = default/none):")
    for f in fields:
        name, typ = f.get("name"), f.get("type")
        label = f.get("label") or name
        mark = " *" if f.get("required") else ""
        if f.get("help"):
            say(f"  {label}: {f['help']}")
        if typ in ("text", "list"):
            say(f"  {label}{mark} -- one line each, blank line to finish")
            lines = []
            while True:
                line = ask("    > ")
                if not line.strip():
                    break
                lines.append(line)
            if lines:
                out[name] = "\n".join(lines) if typ == "text" else lines
        elif typ in ("invariants", "acceptance"):
            say(f"  {label}{mark} -- a text, then its probe command (blank: none); "
                f"blank text to finish")
            items = []
            while True:
                text = ask("    text  > ")
                if not text.strip():
                    break
                probe = ask("    probe > ").strip()
                items.append({"text": text.strip(), "probe": probe or None})
            if items:
                out[name] = items
        else:
            hint = f" ({'/'.join(f.get('choices') or [])})" if typ == "enum" else \
                (" (y/n)" if typ == "bool" else "")
            value = ask(f"  {label}{mark}{hint}: ")
            if value.strip():
                out[name] = value.strip()
    return out


def _workflow_admits(entry: dict, role: str) -> bool:
    """Would this workflow's ``filter_roles`` let ``role`` drive it?

    True with no filter at all -- a workflow that says nothing about who may
    drive it admits everyone. With a filter and no role picked, the question
    is put to the filter the same as any other role: an empty string is what
    :class:`RoleFilter` sees, and a whitelist refuses it (nothing empty is
    ever listed in one) while a blacklist admits it (same reason). That
    keeps a workflow that opted into ``filter_roles: {type: whitelist,
    roles: [worker]}`` off the row until a role it actually admits is
    picked, instead of leaving it selectable by a form nobody has told what
    the session is for. :func:`_workflow_options` uses this to leave a
    refused workflow off the row entirely rather than merely rank it last.

    Whether a filter admits a role is :class:`RoleFilter`'s rule, not this
    form's: the same words decided here and at start time must not be able to
    drift apart.

    A ``type`` outside the vocabulary is the exception, because there is no
    rule to defer to: the parser rejects such a file, so nothing that reached
    :class:`RoleFilter` legitimately can hold one, and its whitelist-or-else
    reading would take the unknown word as a blacklist -- volunteering the
    very workflow an unreadable filter might have been written to keep away.
    An answer that cannot be trusted is not one to volunteer on.
    """
    f = entry.get("filter_roles")
    if not isinstance(f, dict):
        return True
    kind = str(f.get("type") or "").strip().lower()
    if kind not in FILTER_TYPES:
        return False
    return RoleFilter(
        type=kind,
        roles=tuple(str(r).strip().lower() for r in (f.get("roles") or [])),
    ).allows(role)


def _workflow_rank(entry: dict, role: str) -> tuple:
    """Sort key: the picked role's own candidates first, then the rest --
    each band by descending priority. Only called on entries the role's
    filter already admits (see :func:`_workflow_options`), so there is no
    third, refused band here. The arrow keys walk the same ranking the
    auto-pick used."""
    band = 0 if role and entry["default_role"] == role else 1
    return (band, -entry["priority"], entry.get("version") == 2, entry["name"])


#: How much of a workflow's ``description`` an option row carries, in display
#: columns. The dashboard's picker settled on the same budget for the same
#: reason (``wfOptionLabel`` in app.js): a description is a paragraph, an
#: option is one row, and this row is already padded to 34 columns before the
#: terminal gets a say in what is left.
WORKFLOW_DESC_COLS = 48


def _one_line(text: str, cols: int = WORKFLOW_DESC_COLS) -> str:
    """A paragraph as one option-sized row.

    Newlines and runs of space collapse to single spaces first -- a folded
    YAML scalar arrives carrying the author's line breaks, and a row that
    kept them would not be one row. The cut itself is :func:`fit`, the same
    one every other row in this form is drawn through: display columns rather
    than characters (a Korean description is twice as wide as it is long) and
    an ASCII ellipsis, because this is printed to a console that may not be
    able to encode a nicer one.
    """
    return fit(" ".join(str(text or "").split()), cols)


def workflow_tag(entry: dict) -> str:
    """The version marker a Workflow row carries: " [v2]" on a cflow v2
    workflow, " [v1, deprecated]" on a v1 one the daemon marked deprecated,
    nothing for an entry that says neither (an older daemon). ASCII, like
    the rest of this form's rows: the console may not encode more.
    The dashboard's `cflowVersionTag` says the same."""
    if entry.get("version") == 2:
        return " [v2]"
    if entry.get("deprecated"):
        return " [v1, deprecated]"
    return ""


def workflow_value(entry: dict, entries: List[dict]) -> str:
    """What picking ``entry`` sends as ``workflow``: its name, or
    ``v2:<name>`` for a v2 workflow whose name a v1 one also declares --
    the daemon keeps v1 on a bare shared name, and reads the prefix as
    ``workflow_version: 2``."""
    if entry.get("version") == 2 and any(
        e["name"] == entry["name"] and e.get("version") != 2 for e in entries
    ):
        return "v2:" + entry["name"]
    return entry["name"]


def _workflow_options(entries: List[dict], role: str) -> List[Option]:
    """Rows for the Workflow picker: only what ``role`` may drive.

    A workflow ``role``'s ``filter_roles`` refuses is left out entirely --
    picking a role also picks from what that role may actually run, the
    same rule :func:`sync_workflows` applies to the dashboard's Workflow
    row. A workflow with no filter stays listed regardless of ``role``; one
    with a filter is off the row until a role it admits is picked, empty
    ``role`` included (see :func:`_workflow_admits`).
    """
    out = []
    admitted = [e for e in entries if _workflow_admits(e, role)]
    for e in sorted(admitted, key=lambda e: _workflow_rank(e, role)):
        detail = []
        if e["default_role"]:
            detail.append(f"default for {e['default_role']}")
        if e["priority"]:
            detail.append(f"priority {e['priority']}")
        line = ", ".join(detail)
        # What the workflow DOES, last. The facts before it are short and
        # bounded and one of them is a warning, while a description has no
        # length anyone controls -- so the description is the part that loses
        # when the row is fit to a narrow terminal, rather than the part that
        # pushes a refusal off the end of it.
        desc = _one_line(e.get("description") or "")
        if desc:
            line = f"{line} -- {desc}" if line else desc
        out.append(Option(e["name"] + workflow_tag(e), workflow_value(e, entries), line))
    return out


def _role_overrides(raw) -> Dict[str, str]:
    """``role_workflows`` as the daemon serves it, cleaned: lower-cased
    role -> non-empty value. Anything else reads as no overrides."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for role, value in raw.items():
        role = str(role or "").strip().lower()
        value = value.strip() if isinstance(value, str) else ""
        if role and value:
            out[role] = value
    return out


def _override_value(entries: List[dict], role: str, value: str) -> Optional[str]:
    """What a Settings override auto-selects among ``entries``: the option
    value it names, "" for the no-pick value, or ``None`` when it names
    nothing here that ``role`` may drive (then ``default_role`` decides).
    A bare name takes the entry the picker sends that name for (v1 on a
    name both formats declare); ``v2:<name>`` the v2 one."""
    if value == ROLE_WORKFLOW_NONE:
        return ""
    want_v2 = value.startswith("v2:")
    name = value[3:] if want_v2 else value
    admitted = [e for e in entries if _workflow_admits(e, role)]
    for e in admitted:
        if e["name"] != name:
            continue
        if want_v2 and e.get("version") != 2:
            continue
        picked = workflow_value(e, entries)
        if not want_v2 and picked != name:
            continue
        return picked
    return None


def _workflow_default(
    entries: List[dict], role: str, overrides: Optional[Dict[str, str]] = None
) -> str:
    """The workflow a picked role selects on its own: Settings' override for
    that role when it names a workflow declared here that the role may
    drive, else the highest-priority one declaring ``default_role: <role>``
    that its own filter admits."""
    if not role:
        return ""
    if overrides and role in overrides:
        picked = _override_value(entries, role, overrides[role])
        if picked is not None:
            return picked
    best = [
        e for e in entries
        if e["default_role"] == role and _workflow_admits(e, role)
    ]
    # v1 before v2 at equal priority: while the two run side by side a v2
    # workflow is offered, never volunteered over the v1 one it may replace.
    best.sort(key=lambda e: (-e["priority"], e.get("version") == 2, e["name"]))
    return workflow_value(best[0], entries) if best else ""


def sync_workflows(
    form: "Form", cwd: str, role: str, paired: Optional[str] = None
) -> None:
    """Rebuild the Workflow row when the directory, the role or the pair changed.

    Two forms, two rules for what the row selects on its own, and ``paired``
    is which one applies. Omitted (``new-session``, where a person is making
    a session that answers to nobody) the row auto-picks the chosen role's
    default workflow, rivals settled by priority. Passed (``spawn``, where the
    session being made is a *child*) the row takes the parent's pair instead
    -- the daemon's ``child_cflow``, which is "" when the parent's own run
    pairs with nothing, and then this row picks nothing at all.

    The role default is deliberately NOT a fallback on the child path. Which
    run a child drives is a property of the procedure its parent is running,
    not of the child's role: a role travels across every workflow, so reading
    the child's run off it handed a worker-role child the worker flow even
    when its parent was driving something else entirely. On the child path
    the pair is the only answer, and "no pair" is one of its answers.

    Either way the auto-pick only ever writes over a row this function filled
    in last time: a workflow a person picked survives every later role change,
    and an auto-pick is never mistaken for one because the last auto-picked
    value is remembered and compared.
    """
    role = str(role or "").strip().lower()
    wf = form.field("workflow")
    key = (cwd, role, paired)
    if form._workflows_for == key:
        return
    form._workflows_for = key
    keep = wf.value
    raw = (form.sources.workflows(cwd) or []) if cwd else []
    entries = [e for e in map(_workflow_entry, raw) if e["name"]]
    wf.options = [Option("(none)", "")] + _workflow_options(entries, role)
    wf.index = 0
    if keep and keep != form._workflow_auto and wf.select(keep):
        return
    if paired is not None:
        auto = str(paired or "")
    else:
        rw = getattr(form.sources, "role_workflows", None)
        overrides = rw(cwd) if (rw and cwd) else {}
        auto = _workflow_default(entries, role, overrides)
    form._workflow_auto = auto if auto and wf.select(auto) else ""


# --------------------------------------------------------------------------- #
# the form
# --------------------------------------------------------------------------- #
#: Width of the label column. The longest label ("Worktree name") plus air.
LABEL_W = 16

#: Modes. "form" moves between fields, "pick" is a picker open over one of
#: them, "edit" is a text field taking characters.
FORM, PICK, EDIT = "form", "pick", "edit"

_HELP = {
    FORM: "up/down move   left/right change   Enter open   Ctrl+S create   Esc cancel",
    PICK: "up/down move   Enter pick   Esc back",
    EDIT: "Enter accept   Esc discard   Ctrl+U clear",
}

_HELP_MULTI = "up/down move   Space toggle   Enter done   Esc back"
_HELP_CHECKBOX = (
    "up/down move   Space/Enter toggle   left off   right on   Ctrl+S create   Esc cancel"
)


class Form:
    """A form's whole state: fields, cursor, mode, and what it says.

    Kept free of terminal I/O on purpose -- :meth:`handle` takes a key name
    and :meth:`render` returns lines. The loop that reads a keyboard and
    paints a console is :func:`run`, and everything worth testing is on this
    side of that line.

    Two commands build a session and neither is the other (see
    :mod:`cli_sessions`): ``new-session`` is the human's, ``spawn`` is a
    session's. They ask for different things, so they are two subclasses --
    what they share is the part with no opinion about sessions at all: rows,
    pickers, a text cursor, and how any of it looks in eighty columns.
    """

    #: Shown top left, and in front of a picker's own title.
    title = "claunch"

    #: What :func:`run` remembers on submit and re-offers as defaults next
    #: time (see :mod:`wizard_recall`). An empty key opts the form out. Only
    #: repeatable ANSWERS belong in the field list -- never per-launch
    #: identity (name, worktree), per-conversation state (resume, fork) or
    #: directions (cwd, workspace).
    recall_key = ""
    recall_fields: tuple = ()

    def __init__(self, sources: Sources, *, cwd: str = "", defaults: Any = None) -> None:
        self.sources = sources
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.mode = FORM
        self.focus = 0
        self.error = ""
        #: Picker state: which option is under the cursor while mode is PICK.
        self.pick = 0
        #: Text editor state while mode is EDIT.
        self.buffer = ""
        self.cursor = 0
        self.fields: List[Field] = self._build(defaults)
        self._sync()
        self.focus = self._next_selectable(-1, +1)

    # -- what a subclass fills in ---------------------------------------- #
    def _build(self, defaults: Any) -> List[Field]:
        """The rows, in the order they are read."""
        raise NotImplementedError

    def _sync(self) -> None:
        """Re-derive what is offered and what is greyed out, after any change."""

    def _check(self) -> List[tuple]:
        """``(field, why)`` for everything that would be refused downstream."""
        return []

    def apply(self, args: Any) -> Any:
        """Write every answer onto the namespace the command would have built."""
        raise NotImplementedError

    def summary(self) -> str:
        """One line naming what is about to be built, as the form closes."""
        return "creating a session"

    def auto_worktree_name(self) -> str:
        """What "new worktree" is called when nobody names it.

        Empty means "whoever cuts it decides" -- which for ``new-session`` is
        :func:`worktree.default_name`, the pane plus the second. A child has
        no pane and is cut by the daemon, so :class:`SpawnWizard` answers
        with a name of its own rather than letting the daemon invent one.
        """
        return ""

    # -- lookups --------------------------------------------------------- #
    def field(self, key: str) -> Field:
        for f in self.fields:
            if f.key == key:
                return f
        raise KeyError(key)

    def value(self, key: str) -> Any:
        return getattr(self.field(key), "value", None)

    @property
    def current(self) -> Field:
        return self.fields[self.focus]

    def problems(self) -> List[str]:
        """What would make the daemon refuse -- checked before anything is built."""
        return [why for _, why in self._check()]

    # -- keys ------------------------------------------------------------ #
    def handle(self, key: str) -> Optional[str]:
        """Apply one key. Returns "create", "cancel", or None to keep going."""
        if self.mode == PICK:
            return self._handle_pick(key)
        if self.mode == EDIT:
            return self._handle_edit(key)
        return self._handle_form(key)

    def _next_selectable(self, start: int, step: int) -> int:
        i = start
        for _ in range(len(self.fields)):
            i += step
            if not 0 <= i < len(self.fields):
                return max(0, min(len(self.fields) - 1, start))
            if self.fields[i].selectable:
                return i
        return max(0, start)

    def _handle_form(self, key: str) -> Optional[str]:
        f = self.current
        if key in ("cancel", "escape"):
            return "cancel"
        if key == "submit":
            return self._submit()
        if key in ("up", "backtab"):
            self.focus = self._next_selectable(self.focus, -1)
        elif key in ("down", "tab"):
            self.focus = self._next_selectable(self.focus, +1)
        elif key in ("left", "right") and isinstance(f, CheckboxField):
            f.select(key == "right")
            self.error = ""
            self._sync()
        elif key in ("left", "right") and isinstance(f, ChoiceField) \
                and not isinstance(f, MultiField):
            f.cycle(+1 if key == "right" else -1)
            self.error = ""
            self._sync()
        elif key in ("enter", "space"):
            if isinstance(f, ActionField):
                return self._submit()
            if isinstance(f, CheckboxField):
                f.select(not f.value)
                self.error = ""
                self._sync()
            elif isinstance(f, ChoiceField):
                self.mode = PICK
                self.pick = f.index
            elif isinstance(f, TextField):
                self._start_edit(f)
        elif isinstance(f, TextField) and key == "backspace":
            self._start_edit(f)
            self._handle_edit("backspace")
        elif isinstance(f, TextField) and len(key) == 1 and key >= " ":
            self._start_edit(f)
            self._insert(key)
        return None

    def _submit(self) -> Optional[str]:
        found = self._check()
        if not found:
            return "create"
        key, self.error = found[0]
        field = self.field(key)
        if field.selectable:
            self.focus = self.fields.index(field)
        return None

    def _handle_pick(self, key: str) -> Optional[str]:
        f = self.current
        n = len(f.options)
        if key in ("escape", "cancel"):
            self.mode = FORM
        elif key == "up":
            self.pick = max(0, self.pick - 1)
        elif key == "down":
            self.pick = min(n - 1, self.pick + 1)
        elif key == "home":
            self.pick = 0
        elif key == "end":
            self.pick = max(0, n - 1)
        elif key == "pageup":
            self.pick = max(0, self.pick - 10)
        elif key == "pagedown":
            self.pick = min(max(0, n - 1), self.pick + 10)
        elif key == "space" and isinstance(f, MultiField):
            f.toggle(self.pick)
        elif key == "enter":
            if isinstance(f, MultiField):
                f.toggle(self.pick)
                self.mode = FORM
            elif 0 <= self.pick < n and not f.options[self.pick].disabled:
                f.index = self.pick
                self.mode = FORM
                self.error = ""
            elif 0 <= self.pick < n:
                # An unpickable entry that silently ignores Enter reads as a
                # broken key, so it says why it is there instead.
                self.error = (
                    f.options[self.pick].label + " "
                    + (f.options[self.pick].detail or "cannot be chosen")
                )
            hidden_before = [x.hidden for x in self.fields]
            self._sync()
            nxt = self.fields.index(f) + 1
            if (self.mode == FORM and nxt < len(self.fields)
                    and hidden_before[nxt] and self.fields[nxt].selectable):
                # A choice that reveals the field under it gave half an
                # answer: "named..." wants the name, a mesh wants a handle.
                # Landing there beats leaving the new row to be noticed.
                self.focus = nxt
        elif len(key) == 1 and key.isprintable():
            # Type-to-jump: the one thing a long list (resume, workspaces)
            # needs that arrows alone make tedious.
            lowered = key.lower()
            order = list(range(self.pick + 1, n)) + list(range(0, self.pick + 1))
            for i in order:
                if f.options[i].label.lower().startswith(lowered):
                    self.pick = i
                    break
        return None

    # -- text editing ---------------------------------------------------- #
    def _start_edit(self, f: TextField) -> None:
        self.mode = EDIT
        self.buffer = f.text
        self.cursor = len(self.buffer)
        self.error = ""

    def _insert(self, ch: str) -> None:
        self.buffer = self.buffer[: self.cursor] + ch + self.buffer[self.cursor:]
        self.cursor += len(ch)

    def _handle_edit(self, key: str) -> Optional[str]:
        f = self.current
        if key == "enter":
            f.text = self.buffer
            self.mode = FORM
            self._sync()
        elif key in ("escape", "cancel"):
            self.mode = FORM
        elif key == "backspace":
            if self.cursor:
                self.buffer = self.buffer[: self.cursor - 1] + self.buffer[self.cursor:]
                self.cursor -= 1
        elif key == "delete":
            self.buffer = self.buffer[: self.cursor] + self.buffer[self.cursor + 1:]
        elif key == "left":
            self.cursor = max(0, self.cursor - 1)
        elif key == "right":
            self.cursor = min(len(self.buffer), self.cursor + 1)
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = len(self.buffer)
        elif key == "killline":
            self.buffer, self.cursor = "", 0
        elif key == "space":
            self._insert(" ")
        elif len(key) == 1 and key >= " ":
            self._insert(key)
        return None

    # -- rendering ------------------------------------------------------- #
    #: ANSI on. Turned off for tests and for a terminal that cannot colour.
    color = True

    def _sgr(self, text: str, code: str) -> str:
        return text if not self.color else "\x1b[" + code + "m" + text + "\x1b[0m"

    def render(self, cols: int, rows: int) -> List[str]:
        """The whole screen, as at most ``rows`` lines of at most ``cols`` columns.

        A list rather than a blob so a test can read the form the way a person
        would, and so the caller owns how lines are terminated (raw mode wants
        CRLF, a file does not).
        """
        cols = max(24, cols)
        rows = max(8, rows)
        head = self._head(cols)
        foot = self._foot(cols)
        body_rows = rows - len(head) - len(foot)
        body, cursor = (
            self._picker_body(cols) if self.mode == PICK else self._form_body(cols)
        )
        return head + self._window(body, cursor, body_rows) + foot

    def _head(self, cols: int) -> List[str]:
        title = self.title
        if self.mode == PICK:
            title += "  /  " + self.current.label
        # Truncated before it is styled: `fit` measures characters, and an
        # escape sequence measured as text would eat the title it decorates.
        return [self._sgr(fit(title, cols), "1"), ""]

    def _foot(self, cols: int) -> List[str]:
        f = self.current
        if self.mode == PICK and isinstance(f, MultiField):
            help_line = _HELP_MULTI
        elif self.mode == FORM and isinstance(f, CheckboxField):
            help_line = _HELP_CHECKBOX
        else:
            help_line = _HELP[self.mode]
        styled = (
            self._sgr(fit("! " + self.error, cols), "31")
            if self.error
            else self._sgr(fit("  " + f.hint, cols), "2")
        )
        return ["", styled, self._sgr(fit("  " + help_line, cols), "2")]

    def _window(self, body: List[str], cursor: int, height: int) -> List[str]:
        """``height`` lines of ``body`` that keep line ``cursor`` in view."""
        if height <= 0:
            return []
        if len(body) <= height:
            return body + [""] * (height - len(body))
        top = max(0, min(cursor - height // 2, len(body) - height))
        window = body[top:top + height]
        # Say so when there is more above or below: a form that silently ends
        # at the bottom of a short terminal reads as a form with fewer fields.
        if top > 0:
            window[0] = self._sgr("  ^ more above", "2")
        if top + height < len(body):
            window[-1] = self._sgr("  v more below", "2")
        return window

    def _form_body(self, cols: int) -> "tuple":
        lines: List[str] = []
        cursor = 0
        section = ""
        for i, f in enumerate(self.fields):
            if f.hidden:
                continue
            if f.section and f.section != section:
                section = f.section
                lines.append("")
                lines.append(self._sgr("  " + f.section, "2"))
            focused = i == self.focus
            if focused:
                cursor = len(lines)
            lines.append(self._row(f, focused, cols))
        return lines, cursor

    def _row(self, f: Field, focused: bool, cols: int) -> str:
        mark = self._sgr(">", "1;32") if focused else " "
        if isinstance(f, ActionField):
            body = "[ " + f.label + " ]"
            return " " + mark + " " + (
                self._sgr(body, "7") if focused else self._sgr(body, "1")
            )
        label = pad(f.label, LABEL_W)
        if f.disabled:
            return self._sgr(fit("   " + label + (f.disabled_note or "-"), cols), "2")
        if focused and self.mode == EDIT and isinstance(f, TextField):
            value = self._editing(cols - LABEL_W - 4)
        else:
            shown = f.display()
            value = fit(shown, max(4, cols - LABEL_W - 4))
            if isinstance(f, TextField) and not f.text:
                value = self._sgr(value, "2")
        return " " + mark + " " + (self._sgr(label, "1") if focused else label) + value

    def _editing(self, cols: int) -> str:
        """The buffer with a visible caret, scrolled to keep the caret in view."""
        text = self.buffer
        start = 0
        if self.cursor > cols - 1:
            start = self.cursor - (cols - 1)
        shown = text[start:start + cols]
        at = self.cursor - start
        head, ch, tail = shown[:at], shown[at:at + 1] or " ", shown[at + 1:]
        return head + (self._sgr(ch, "7") if self.color else "|" + ch) + tail

    def _picker_body(self, cols: int) -> "tuple":
        f = self.current
        lines: List[str] = []
        for i, opt in enumerate(f.options):
            chosen = isinstance(f, MultiField) and opt.value in f.chosen
            box = ("[x] " if chosen else "[ ] ") if isinstance(f, MultiField) else ""
            here = i == self.pick
            mark = self._sgr(">", "1;32") if here else " "
            label = box + opt.label
            if not isinstance(f, MultiField) and i == f.index:
                label += " *"
            text = fit((pad(label, 34) + (opt.detail or "")).rstrip(), cols - 4)
            if opt.disabled:
                text = self._sgr(text, "2")
            elif here:
                text = self._sgr(text, "1")
            lines.append(" " + mark + " " + text)
        if not lines:
            lines.append(self._sgr("   " + f.empty, "2"))
        return lines, self.pick


def _profile_own_auth_label(
    selector: str, harness_name: str, auth: str = ""
) -> str:
    """Describe the auth selected by an OAuth/none profile selector."""
    base = str(selector or "").split(":", 1)[0]
    identity = (
        f"{base}/{harness_name}"
        if base and harness_name
        else base or harness_name or "selected profile"
    )
    if auth == "oauth":
        return f"({identity} profile's own OAuth login)"
    if auth == "none":
        return f"({identity} uses no authentication)"
    return f"({identity} profile authentication)"


def _model_ids_in_play(
    capabilities: dict, detail: dict, borrow: str, selector: str
) -> dict:
    """What each model choice in this picker actually reaches.

    A form offers the harness's declared choices (``sonnet``, ``luna``) and
    sends the picked one as the launch's model. The alias is what the launch
    passes; what the backend answers on is a different string, resolved out of
    config the form never reads -- the profile's own environment on Claude,
    the harness's ``model_aliases`` elsewhere. The daemon resolves it and
    publishes it per profile (``profile_details[].model_ids``); this only
    decides whether it still describes the launch being arranged, on the
    dashboard model row's rule (its sibling ``modelIdsInPlay`` in
    ``web/static/app.js``):

    * a declared harness that resolves its own aliases is not about the
      profile at all, so its ids always apply;
    * a builtin (Claude) harness resolves the alias out of the profile's
      environment, so its ids stop applying once a borrow names another
      profile -- that launch talks to the lender's backend.

    An alias the daemon did not resolve has no entry and is left alone.
    """
    ids = dict(detail.get("model_ids") or {})
    if not capabilities.get("builtin"):
        return ids
    lender = str(borrow or "").split(":", 1)[0]
    if lender and lender != str(selector or "").split(":", 1)[0]:
        return {}
    return ids


def _model_options(choices: List[str], ids: dict) -> List["Option"]:
    """Model answers: the alias, and the id the daemon resolved it to."""
    return [
        Option(value, value, str(ids.get(value) or "")) for value in choices
    ]


#: The harness whose builtin tools the forms offer as switches. Named, like
#: the Codex section: the rows are Pi's and carry Pi's label, so another
#: harness that one day declares ``tools`` gets its own section rather than
#: this one.
PI_HARNESS = "pi"


def _tools_names(text: Any) -> Optional[List[str]]:
    """``--tools`` as typed beside ``--wizard``: absent, ``[]``, or names.

    The same three answers ``cli_sessions`` reads -- ``None`` for "did not
    say", the literal ``none`` for the empty list -- so a flag pre-fills the
    checkboxes exactly as it would have filled the request.
    """
    if text is None:
        return None
    if isinstance(text, (list, tuple)):
        return [str(name) for name in text]
    names = [part.strip() for part in str(text).split(",") if part.strip()]
    if len(names) == 1 and names[0].lower() == "none":
        return []
    return names


def _tool_name(field: Field) -> str:
    """The tool a ``tool:<name>`` checkbox stands for."""
    return field.key.partition(":")[2]


def pi_tool_fields(sources: Sources, hint: str) -> List[CheckboxField]:
    """One checkbox per builtin tool the Pi harness declares.

    Built from the harness list the daemon publishes rather than from a
    fixed list here, so a tool added to the package appears on the form
    without the form learning its name. The first row opens the section;
    all of them are shown and hidden together, so the heading always has
    a row under it. An older daemon that publishes no ``tools`` yields no
    rows and no section.
    """
    entry = next(
        (h for h in sources.harnesses() if h.get("name") == PI_HARNESS), {}
    )
    fields: List[CheckboxField] = []
    for name in entry.get("tools") or []:
        fields.append(CheckboxField(
            key=f"tool:{name}", label=str(name),
            section="PI RUNTIME" if not fields else "",
            hint=hint,
        ))
    return fields


def _profile_default_tools(detail: dict, fields: List[CheckboxField]) -> List[str]:
    """The tools a session of this profile gets when nobody says otherwise.

    The daemon publishes it per selector (``profile_details[i].tools``) with
    the profile's ``harness_options.pi.tools`` switches applied. A daemon
    that predates the field publishes nothing, and the harness default is
    every tool it declares.
    """
    declared = detail.get("tools")
    if declared is None:
        return [_tool_name(f) for f in fields]
    return [str(name) for name in declared]


class Wizard(Form):
    """``new-session``: the human's door, with every field spelled out.

    Nothing is inherited here -- there is no parent to inherit from -- so the
    form is long, and its length is the honest shape of the command.
    """

    title = "claunch new-session"

    recall_key = "new"
    # No `workflow`: that row is filled by `sync_workflows` from the
    # directory and the role, and takes no preset -- remembering it would
    # promise a default the form never applies.
    recall_fields = (
        "profile", "model", "borrow", "null_token", "role", "args",
        "mesh", "restore", "attach", "skip_permissions",
        "codex_yolo", "codex_sandbox",
    )

    # -- construction ---------------------------------------------------- #
    def _build(self, d: Any) -> List[Field]:
        def get(name, fallback=None):
            return getattr(d, name, fallback) if d is not None else fallback

        # What each conditional list was last built for, so `_sync` refetches
        # only when the answer it follows has actually changed.
        self._workflows_for: Optional[tuple] = None
        self._workflow_auto: str = ""
        self._members_for: Optional[str] = None
        self._roles_for: Optional[str] = None
        self._worktrees_for: Optional[str] = None
        self._issues_for: Optional[tuple] = None
        self._borrow_for: Optional[str] = None
        self._preset_borrow: str = get("borrow") or ""
        self._models_for: Optional[tuple] = None
        self._preset_model: str = get("model") or ""
        self._preset_effort: str = get("effort") or ""
        self._tools_for: Optional[str] = None
        self._tools_default: List[str] = []
        self._preset_tools: Optional[List[str]] = _tools_names(get("tools", None))

        profile_defs = self.sources.profile_options() or [
            {"value": p, "label": p}
            for p in (self.sources.profile_selectors() or [])
        ]
        profiles = [str(item.get("value") or "") for item in profile_defs]
        profile = ChoiceField(
            key="profile", label="Profile : Harness",
            hint="which login and config the harness runs under ('claunch list')",
            options=[Option("(select a profile)", "")] + [
                Option(
                    str(item.get("label") or item.get("value") or ""),
                    str(item.get("value") or ""),
                    str(item.get("harness") or ""),
                )
                for item in profile_defs
                if item.get("value")
            ],
        )
        # Every harness comes from a profile, so the first real one is
        # the default: "(no profile)" should be an answer somebody gave, not
        # the one they get by not looking.
        if profiles:
            profile.index = 1
        if get("profile"):
            profile.select(get("profile"))

        model = ChoiceField(
            key="model", label="Model",
            hint="model alias handed to the selected harness at launch",
            options=[Option("(harness default)", "")],
        )
        effort = ChoiceField(
            key="effort", label="Reasoning effort",
            hint="reasoning effort handed to the selected harness at launch",
            options=[Option("(harness default)", "")],
        )

        borrow = ChoiceField(
            key="borrow", label="Borrow",
            hint="run with ANOTHER profile's token and backend; this "
                 "profile's config, env and skills stay put",
            options=[Option("(this profile's own token)", "")],
        )

        null = ChoiceField(
            key="null_token", label="Null token",
            hint="launch with no OAuth token at all -- even an inherited one "
                 "is cleared, so claude starts at /login",
            options=[
                Option("no - inject the profile's token", False),
                Option("yes - launch unauthenticated", True),
            ],
        )
        if get("null_token"):
            null.select(True)

        # Above the Directory row because it answers it: picking a project
        # moves the directory to that project's default workspace. The web
        # form's first group is ordered the same way round (index.html,
        # "Where it works").
        self._project_rows: List[dict] = [
            row for row in (self.sources.projects() or []) if row.get("name")
        ]
        project = ChoiceField(
            key="project", label="Project",
            hint="which project the session is filed under; picking one moves "
                 "the Directory row to its default workspace",
            options=[
                Option(
                    str(row.get("name")), str(row.get("name")),
                    str(row.get("default_workspace") or ""),
                )
                for row in self._project_rows
            ],
        )
        # The daemon lists the default project first and marks it, so the row
        # opens on the answer nobody has to give.
        for i, row in enumerate(self._project_rows):
            if row.get("is_default"):
                project.index = i
                break
        preset_project = str(get("project") or "")
        if preset_project and not project.select(preset_project):
            # A project this daemon does not list still has to reach
            # `projects.require`, which refuses it by name and says which ones
            # exist. Dropping it here would file the session under the default
            # instead of refusing anything.
            project.options.append(Option(preset_project, preset_project, ""))
            project.index = len(project.options) - 1
        # A daemon too old to publish projects has no row to show.
        project.hidden = not project.options

        directory = ChoiceField(
            key="cwd", label="Directory",
            hint="where the session runs; register more with 'claunch workspace add'",
            options=self._directory_options(get("cwd")),
        )
        directory.select(os.path.abspath(get("cwd")) if get("cwd") else self.cwd)
        # Without the wizard, `--project NAME` and no `-c` starts the session
        # in that project's default workspace (`cli_sessions._cmd_new_session`).
        # The form opens on the same answer, rather than filing the session
        # under one project while starting it where the command was typed.
        if preset_project and not get("cwd"):
            target = self._project_default_cwd(project.value)
            if target:
                directory.select(target)
        # Which project the Directory row currently holds the default of, so
        # `_sync` moves it when that answer changes and never moves it over a
        # directory somebody picked by hand.
        self._project_cwd_for: str = str(project.value or "")


        roles = self.sources.roles() or []
        role = ChoiceField(
            key="role", label="Role",
            hint="this mesh membership's stance; delivered in the common opening briefing",
            options=[Option("(no role)", "")]
            + [
                Option(
                    r.get("name", ""), r.get("name", ""),
                    ", ".join(r.get("aliases") or []),
                )
                for r in roles
            ],
        )
        preset_role = get("role") or ""
        if preset_role and not (get("mesh") or ""):
            # A pre-membership recall file may contain the old standalone
            # session role. Drop that remembered half-pair, while preserving
            # a role explicitly typed on this command line so validation can
            # ask for its missing mesh instead of silently discarding intent.
            from . import wizard_recall

            if not wizard_recall.typed(d, "role"):
                preset_role = ""
        role.select(preset_role)

        resume = ChoiceField(
            key="resume", label="Resume",
            hint="open an existing conversation instead of starting a new one",
            options=[
                Option("(new conversation)", None),
                Option("pick in the harness own picker", PICKER),
            ]
            + [
                Option(s.get("name", ""), s.get("name", ""), s.get("status", ""))
                for s in (self.sources.resumable() or [])
            ],
        )
        if get("resume") is not None:
            resume.select(get("resume") or PICKER)

        fork = ChoiceField(
            key="fork_session", label="Fork",
            hint="work on a COPY of that conversation, leaving the original untouched",
            options=[Option("no", False), Option("yes - copy it first", True)],
        )
        if get("fork_session"):
            fork.select(True)

        extra = get("args") or []
        args_field = TextField(
            key="args", label="Args",
            placeholder="(extra harness flags)",
            hint="passed through to the harness verbatim",
            text=" ".join(x for x in extra if x != "--"),
        )

        # Codex exposes two independent runtime decisions.  They live in a
        # named harness section rather than being inferred from generic
        # capability flags: another harness may also declare a permission
        # toggle, but it must receive its own labels and layout.
        remembered_yolo = get("codex_yolo", None)
        if remembered_yolo is None:
            # One-release migration from the former generic Approval mode
            # row.  With no recalled value, match the packaged Codex launch.
            remembered_yolo = get("skip_permissions", None)
        if remembered_yolo is None:
            remembered_yolo = True
        remembered_sandbox = get("codex_sandbox", None)
        if remembered_sandbox is None:
            old_full_access = get("full_access", None)
            remembered_sandbox = (
                not bool(old_full_access) if old_full_access is not None else False
            )
        codex_yolo = CheckboxField(
            key="codex_yolo", label="YOLO mode", section="CODEX RUNTIME",
            hint="skip approval prompts; with Sandbox off this uses Codex's "
                 "dangerous bypass mode",
            checked=bool(remembered_yolo),
        )
        codex_sandbox = CheckboxField(
            key="codex_sandbox", label="Sandbox",
            hint="limit file writes to the workspace; may be combined with "
                 "YOLO mode",
            checked=bool(remembered_sandbox),
        )
        skip_permissions = CheckboxField(
            key="skip_permissions", label="Skip permissions",
            section="CLAUDE RUNTIME",
            hint="launch Claude with --dangerously-skip-permissions",
            checked=bool(get("skip_permissions")),
        )
        # Pi's builtin tools, one checkbox each, in a section of their own
        # like Codex's. Seeded in `_sync` rather than here: the default for
        # each is the PROFILE's (its harness_options.pi.tools switches), and
        # which profile is picked is not known until the rows above are. Not
        # recalled, for the same reason: the answer the form remembers would
        # be a deviation from a profile default that may since have changed.
        self._tool_fields = pi_tool_fields(
            self.sources,
            hint="a builtin tool claunch adds to Pi; the default is the "
                 "profile's (harness_options.pi.tools)",
        )

        meshes = self.sources.meshes() or []
        mesh = ChoiceField(
            key="mesh", label="Mesh", section="START IT WORKING",
            hint="a mesh it joins at creation, so it can be talked to",
            options=[Option("(none)", "")]
            + [Option(m.get("name", ""), m.get("name", "")) for m in meshes],
        )
        mesh.select(get("mesh") or "")
        # The project's default mesh fills the row the way its default
        # workspace fills Directory: on the opening answer only when no
        # --mesh was given, and afterwards through `_sync_project_mesh`.
        if not get("mesh"):
            target = self._project_default_mesh(project.value)
            if target:
                mesh.select(target)
        self._project_mesh_for: str = str(project.value or "")
        # No Handle row (claunch-exo1o): a mesh handle is the session name.
        connect = MultiField(
            key="connect", label="Connect",
            hint="members it may message; none chosen leaves it the whole mesh",
            options=[], chosen=list(get("connect") or []),
        )

        workflow = ChoiceField(
            key="workflow", label="Workflow",
            hint="a cflow workflow started for it, from those declared in that "
                 "directory; picking a role selects its default one",
            options=[],
        )
        context = TextField(
            key="context", label="Context",
            placeholder="(what this run is about)",
            hint="the context string that workflow run carries",
            text=get("context") or "",
        )
        task = TextField(
            key="task", label="Opening task",
            placeholder="typed in once it has booted - what it is for",
            hint="the first thing it is told, sent when the harness is ready",
            text=get("task") or "",
        )

        restore = ChoiceField(
            key="restore", label="Restore", section="AFTERWARDS",
            hint="whether the daemon relaunches this session when it restarts",
            options=[
                Option("(daemon default)", None),
                Option("relaunch it on daemon restart", True),
                Option("do not relaunch it", False),
            ],
        )
        restore.select(get("restore"))
        attach = ChoiceField(
            key="attach", label="Attach",
            hint="take over this terminal right away (Ctrl+] detaches; the "
                 "session lives on)",
            options=[
                Option("no - leave it running in the daemon", False),
                Option("yes - attach this terminal now", True),
            ],
        )
        attach.select(bool(get("attach")))

        name = TextField(
            key="name", label="Name", placeholder="(auto)",
            hint="the session's name -- how every other command refers to it",
            text=get("name") or "",
        )

        return [
            name, profile, model, effort, borrow, null, project, directory,
            *worktree_fields(""), role,
            resume, fork, skip_permissions, codex_yolo, codex_sandbox,
            *self._tool_fields,
            args_field, mesh, connect, workflow, context, task,
            # After the task, because the default answer is read from it and
            # the other two are only worth asking once the reader has seen
            # what this session is for.
            *issue_fields(
                get("issue") or "", none=bool(get("no_issue")),
                none_auto=bool(get("no_issue_auto")),
                pending=bool(get("issue_pending")),
                text=get("issue_text") or "",
            ),
            restore, attach,
            ActionField(key="create", label="Create session"),
        ]

    def _project_default_cwd(self, name: Optional[str]) -> str:
        """The directory project ``name`` starts its sessions in, or "".

        Read from the row the daemon published rather than worked out here:
        ``default_cwd`` is already blank when the project has no default
        workspace and when the workspace it names is no longer registered,
        and those two answer the same way (:meth:`projects.Project.default_cwd`).
        """
        for row in self._project_rows:
            if row.get("name") == name:
                return str(row.get("default_cwd") or "")
        return ""

    def _project_default_mesh(self, name: Optional[str]) -> str:
        """The default mesh of project ``name``, or "".

        Both "no mesh" states read as "": a project whose row carries no
        ``default_mesh`` key (never set) and one whose value is ``null``
        (set to none) leave the Mesh row empty alike.
        """
        for row in self._project_rows:
            if row.get("name") == name:
                return str(row.get("default_mesh") or "")
        return ""

    def _sync_project_mesh(self) -> None:
        """Move the Mesh row to the picked project's default mesh.

        The rule of :meth:`_sync_project_cwd` (and of the web form's
        ``applyProjectDefaultMesh``): the row moves while it is still empty or
        still holds the previous project's default, never over a mesh the
        operator picked, and a mesh this daemon does not list is not picked.
        """
        field = self.field("project")
        if field.hidden:
            return
        picked = str(field.value or "")
        if picked == self._project_mesh_for:
            return
        before = self._project_default_mesh(self._project_mesh_for)
        self._project_mesh_for = picked
        mesh = self.field("mesh")
        current = str(mesh.value or "")
        if current and current != before:
            return
        target = self._project_default_mesh(picked)
        if not (target and mesh.select(target)):
            mesh.select("")

    def _sync_project_cwd(self) -> None:
        """Move the Directory row to the picked project's default workspace.

        A default, and the rule the web form already applies
        (``applyProjectDefaultCwd`` in app.js): the row moves while it still
        holds an answer the form supplied -- the directory the command was
        typed in, or the previous project's default -- and never over one the
        operator picked. A project with no default sends it back to the typed
        directory, because leaving the previous project's workspace there
        would file the session under one project and start it in another's
        checkout.
        """
        field = self.field("project")
        if field.hidden:
            return
        picked = str(field.value or "")
        if picked == self._project_cwd_for:
            return
        before = self._project_default_cwd(self._project_cwd_for)
        self._project_cwd_for = picked
        cwd = self.field("cwd")
        if cwd.value != self.cwd and not (before and cwd.value == before):
            return
        target = self._project_default_cwd(picked)
        if target:
            cwd.select(target)
        elif before and cwd.value == before:
            cwd.select(self.cwd)

    def _directory_options(self, preset: Optional[str]) -> List[Option]:
        """This directory first, then the registered workspaces.

        The CLI's own default is the directory you are standing in, and the
        wizard must not quietly move a launch somewhere else -- the workspace
        registry is what the *web* form has instead of a current directory,
        not a replacement for one.
        """
        seen = {os.path.normcase(self.cwd)}
        options = [Option("this directory", self.cwd, self.cwd)]
        for w in self.sources.workspaces() or []:
            path = w.get("path") or ""
            if not path or os.path.normcase(path) in seen:
                continue
            seen.add(os.path.normcase(path))
            options.append(
                Option(
                    w.get("name") or path, path,
                    path if w.get("exists", True) else path + " (missing)",
                    disabled=not w.get("exists", True),
                )
            )
        if preset:
            full = os.path.abspath(preset)
            if os.path.normcase(full) not in seen:
                options.append(Option(full, full, ""))
        return options

    def _sync_borrow_options(self, selector: str, own_label: str) -> None:
        if self._borrow_for == selector:
            return
        self._borrow_for = selector
        field = self.field("borrow")
        keep = self._preset_borrow or field.value or ""
        reports = self.sources.borrow_options(selector) if selector else []
        runtime_base = str(selector or "").split(":", 1)[0]
        field.options = [Option(own_label, "")] + [
            Option(
                str(item.get("label") or item.get("name") or ""),
                str(item.get("name") or ""),
                str(item.get("message") or ""),
                disabled=not bool(item.get("selectable", item.get("valid", True))),
            )
            for item in reports
            if item.get("name") and item.get("name") != runtime_base
        ]
        field.index = 0
        field.select(keep)
        # A remembered/typed lender that is now denied must not survive as an
        # invisible value. The disabled option remains visible with its reason.
        selected = next((o for o in field.options if o.value == field.value), None)
        if selected is None or selected.disabled:
            field.select("")
        self._preset_borrow = ""

    # -- dependencies between fields ------------------------------------- #
    def _sync(self) -> None:
        """Re-derive what is offered and what is greyed out.

        Run after every change, because most of this form is conditional: the
        worktree question only exists inside a repository, ``--fork-session``
        is claude's "use with --resume" and is a *rejected* choice without
        one, and the workflows on offer are the ones declared in the directory
        currently picked.
        """
        detail = self.sources.profile_harness(self.value("profile") or "")
        harness_name = detail.get("harness") or ""
        claude = harness_name == "claude"
        capabilities = next(
            (h for h in self.sources.harnesses()
             if h.get("name") == harness_name), {}
        )
        # The model row's second column: what this profile resolves each alias
        # to. Part of the rebuild key because it can move without the harness
        # moving -- a lender picked two rows down changes it.
        borrow_now = str(self.value("borrow") or "")
        models_for = (harness_name, borrow_now, self.value("profile") or "")
        if self._models_for != models_for:
            self._models_for = models_for
            model = self.field("model")
            keep = self._preset_model or model.value or ""
            choices = [str(value) for value in capabilities.get("models") or []]
            model.options = [Option("(harness default)", "")] + _model_options(
                choices,
                _model_ids_in_play(
                    capabilities, detail, borrow_now, self.value("profile") or ""
                ),
            )
            model.index = 0
            model.select(keep)
            self._preset_model = ""
        self.field("model").hidden = not bool(capabilities.get("models"))
        effort = self.field("effort")
        effort.options = [Option("(harness default)", "")] + [
            Option(str(value), str(value)) for value in capabilities.get("efforts") or []
        ]
        effort.hidden = not bool(capabilities.get("efforts"))
        if self._preset_effort:
            effort.select(self._preset_effort)
            self._preset_effort = ""
        borrow_allowed = bool(detail.get("borrow_allowed", claude))
        self._sync_borrow_options(
            self.value("profile") or "",
            (
                "(this profile's own token)"
                if borrow_allowed
                else _profile_own_auth_label(
                    self.value("profile") or "",
                    harness_name,
                    str(capabilities.get("auth") or ""),
                )
            ),
        )
        for key in ("resume", "null_token"):
            f = self.field(key)
            f.disabled = not claude
            f.disabled_note = "the claude harness only"
        role = self.field("role")
        role.disabled = False
        role.disabled_note = ""
        borrow = self.field("borrow")
        borrow.disabled = not borrow_allowed
        borrow.disabled_note = (
            "the selected harness keeps auth in its own profile storage"
        )
        if claude and self.value("null_token"):
            # `run` refuses the pair outright ("--null launches without any
            # OAuth token"); the form's way of never provoking that refusal
            # is to never offer it.
            borrow.disabled = True
            borrow.disabled_note = "--null launches without any token"
            borrow.select("")
        fork = self.field("fork_session")
        resuming = self.value("resume") is not None
        fork.disabled = not (claude and resuming)
        fork.disabled_note = "needs a conversation to fork"
        if fork.disabled:
            fork.select(False)
        codex_runtime = harness_name == "codex"
        self.field("skip_permissions").hidden = not claude
        self.field("codex_yolo").hidden = not codex_runtime
        self.field("codex_sandbox").hidden = not codex_runtime
        pi_runtime = harness_name == PI_HARNESS and bool(self._tool_fields)
        selector = self.value("profile") or ""
        if pi_runtime and self._tools_for != selector:
            # Re-seeded per profile, because the default is the profile's:
            # a box ticked under one profile is not an answer about another.
            # A flag typed beside --wizard seeds the first Pi profile seen.
            self._tools_for = selector
            self._tools_default = _profile_default_tools(detail, self._tool_fields)
            wanted = (
                self._preset_tools if self._preset_tools is not None
                else self._tools_default
            )
            self._preset_tools = None
            for f in self._tool_fields:
                f.select(_tool_name(f) in wanted)
        for f in self._tool_fields:
            f.hidden = not pi_runtime

        self._sync_project_cwd()
        self._sync_project_mesh()
        cwd = self.value("cwd") or self.cwd
        sync_worktree(self, cwd)

        mesh = self.value("mesh") or ""
        role_field = self.field("role")
        if self._roles_for != mesh:
            self._roles_for = mesh
            picked = self.value("role") or ""
            rows = self.sources.roles_for(mesh)
            role_field.options = [Option("(no role)", "")] + [
                Option(
                    r.get("name", ""), r.get("name", ""),
                    ", ".join(r.get("aliases") or []),
                )
                for r in rows
            ]
            allowed = {o.value for o in role_field.options}
            role_field.select(picked if picked in allowed else "")
        connect = self.field("connect")
        if self._members_for != mesh:
            self._members_for = mesh
            members = self.sources.members(mesh) if mesh else []
            connect.options = [Option(h, h) for h in members]
            connect.chosen = [c for c in connect.chosen if c in members]
        connect.hidden = not mesh or not connect.options

        # A disabled role row has no membership to hold it and therefore must
        # not keep steering workflow ranking.
        role = "" if self.field("role").disabled else (self.value("role") or "")
        sync_workflows(self, cwd, role)
        self.field("context").hidden = not self.value("workflow")
        sync_issues(self, cwd)

    # -- validation ------------------------------------------------------ #
    def _check(self) -> List[tuple]:
        """``(field, why)`` for everything that would be refused downstream.

        Paired with the field rather than reported on its own so Create can
        put the cursor where the answer has to change -- a complaint printed
        beside a cursor that is somewhere else is a complaint about nothing.
        """
        out: List[tuple] = []
        if not self.value("profile"):
            out.append((
                "profile",
                "a profile is required because it selects the harness",
            ))
        detail = self.sources.profile_harness(self.value("profile") or "")
        if self.value("profile") and not detail.get("harness_available", True):
            out.append((
                "profile",
                f"profile {self.value('profile')!r} selects unavailable harness "
                f"{detail.get('harness')!r}",
            ))
        if self.value("role") and not self.value("mesh"):
            out.append(("role", "a role requires a mesh membership"))
        out.extend(check_worktree(self))
        return out

    # -- the answers ----------------------------------------------------- #
    def apply(self, args: Any) -> Any:
        """Write every answer onto ``args``, in ``new-session``'s own spelling.

        The namespace argparse would have built, so the wizard adds a door to
        the command rather than a second implementation of it: everything past
        this point -- the refusal from inside a session, the worktree, the
        onboarding payload, the attach -- is the code that has always run.
        """
        args.name = self.value("name")
        args.harness = None
        args.profile = self.value("profile") or None
        args.model = (
            None if self.field("model").hidden else self.value("model") or None
        )
        args.effort = None if self.field("effort").hidden else self.value("effort") or None
        detail = self.sources.profile_harness(self.value("profile") or "")
        claude = detail.get("harness") == "claude"
        borrow_allowed = bool(detail.get("borrow_allowed", claude))
        args.borrow = (
            (self.value("borrow") or None) if borrow_allowed else None
        )
        args.null_token = bool(self.value("null_token")) if claude else False
        args.project = self.value("project") or None
        args.cwd = self.value("cwd") or self.cwd

        args.worktree, args.rebase_onto = worktree_answer(self)
        args.branch_from = branch_from_answer(self) or None

        args.role = self.value("role") or None
        resume = self.value("resume")
        args.resume = None if resume is None else ("" if resume == PICKER else resume)
        args.fork_session = bool(self.value("fork_session")) and args.resume is not None

        text = self.field("args").value
        try:
            args.args = shlex.split(text, posix=os.name != "nt") if text else []
        except ValueError:
            args.args = text.split()
        capabilities = next(
            (h for h in self.sources.harnesses()
             if h.get("name") == detail.get("harness")), {}
        )
        args.codex_yolo = bool(self.value("codex_yolo"))
        args.codex_sandbox = bool(self.value("codex_sandbox"))
        args.skip_permissions = bool(self.value("skip_permissions"))
        if claude and args.skip_permissions:
            args.args.extend(capabilities.get("skip_permissions_args") or [])
        if detail.get("harness") == "codex":
            args.args = _codex_runtime_args(
                args.args,
                capabilities,
                yolo=args.codex_yolo,
                sandbox=args.codex_sandbox,
            )
        # In --tools' own spelling, and only when the set differs from the
        # profile's default: an absent key is what tells the daemon to apply
        # the profile's switches, and "none" is how the empty set travels.
        args.tools = None
        if self._tool_fields and not self._tool_fields[0].hidden:
            chosen = [_tool_name(f) for f in self._tool_fields if f.value]
            if sorted(chosen) != sorted(self._tools_default):
                args.tools = ",".join(chosen) or "none"

        args.mesh = self.value("mesh") or None
        args.handle = None  # DEPRECATED input (claunch-exo1o)
        args.connect = list(self.value("connect") or []) if args.mesh else []
        args.workflow = self.value("workflow") or None
        args.context = (self.value("context") or None) if args.workflow else None
        # The role's workflow was offered (auto-picked) and the person cleared
        # it: that is a "no", sent as '-' so the daemon records the refusal
        # on the session instead of asking it again (claunch-val3l.1).
        if not args.workflow and args.mesh and getattr(self, "_workflow_auto", ""):
            args.workflow = "-"
        args.task = self.value("task") or None
        (
            args.issue, args.no_issue, args.no_issue_auto, args.issue_text
        ) = issue_answers(self)
        args.issue_pending = issue_pending(self)
        args.restore = self.value("restore")
        args.attach = bool(self.value("attach"))
        return args

    def summary(self) -> str:
        """One line naming what is about to be built, printed as the form closes.

        The form is on the alternate screen and vanishes with it; without this
        the scrollback would show a session appearing out of nothing.
        """
        parts = [
            "profile " + str(self.value("profile") or "(none)"),
            "in " + str(self.value("cwd")),
        ]
        if not self.field("model").hidden and self.value("model"):
            parts.append("model " + str(self.value("model")))
        if self.value("borrow"):
            parts.append("borrowing " + str(self.value("borrow")))
        detail = self.sources.profile_harness(self.value("profile") or "")
        if detail.get("harness") == "claude":
            if self.value("null_token"):
                parts.append("no oauth token")
            if self.value("skip_permissions"):
                parts.append("Claude permission prompts disabled")
        elif detail.get("harness") == "codex":
            parts.append(
                "Codex "
                + ("YOLO" if self.value("codex_yolo") else "approval prompts")
                + (" with sandbox" if self.value("codex_sandbox") else " without sandbox")
            )
        elif self._tool_fields and not self._tool_fields[0].hidden:
            chosen = [_tool_name(f) for f in self._tool_fields if f.value]
            parts.append("tools " + (", ".join(chosen) or "none"))
        wt, base = worktree_answer(self)
        if wt is not worktree.NEVER:
            parts.append("worktree " + (wt or "(auto)"))
            if base:
                parts.append("rebased onto " + base)
            if branch_from_answer(self):
                parts.append("branched from " + branch_from_answer(self))
        for label, key in (("mesh", "mesh"), ("workflow", "workflow"),
                           ("role", "role")):
            if self.value(key):
                parts.append(label + " " + _role_shown(self, key, self.value(key)))
        if self.value("resume") is not None:
            parts.append("resuming " + (self.value("resume") or "(picker)"))
        parts.append(_issue_summary(self))
        return "creating: " + ", ".join(parts)



def _role_shown(form: "Form", key: str, value) -> str:
    """A summary value, with the subrole a leader is always given beside it
    (claunch-lhgfx): the daemon adds ``merger`` at the join when the chosen
    mesh's vocabulary has it (the Role row's options are that vocabulary),
    so the summary says so before the session exists."""
    text = str(value)
    if key == "role" and text == "leader":
        try:
            known = {o.value for o in form.field("role").options}
        except Exception:
            known = set()
        if "merger" in known:
            return text + " (+merger)"
    return text


def _issue_summary(form: "Form") -> str:
    """The board answer on the closing line — including the fact that a pick
    may be a JOIN, which is the half a user would otherwise learn from the
    session's own opening block, and whether a new issue was written here or
    read off the task, which is the half that decides where to go looking for
    what this session was actually asked to do."""
    issue, none, none_auto, text = issue_answers(form)
    if issue_pending(form):
        return "existing issue, not picked yet -- waits to be told which"
    if none_auto:
        # Which of the two it was, because they are the same on the board and
        # opposite in the session: a line reading only "no issue" would hide
        # the half that decides what the session does next.
        return "no issue, picks its own"
    if none:
        return "no issue, waits for instructions"
    if not issue:
        return "new issue, written here" if text else "new issue from the task"
    row = next(
        (o for o in form.field("issue").options if o.value == issue), None
    )
    held = row.detail if row and "held by" in (row.detail or "") else ""
    return f"issue {issue}" + (f" ({held})" if held else "")


def _natural(name: str) -> tuple:
    """Sort key that reads digit runs as numbers, so ``s9`` precedes ``s10``.

    Session names are auto-generated with a counter, so a plain string sort
    puts the tenth session between the first and the second -- which reads as
    no order at all once a fleet passes nine.
    """
    return tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"(\d+)", name) if part
    )


def _can_parent(session: dict) -> bool:
    """Whether ``session`` can take a child at all.

    The daemon refuses a child of an exited session outright (its record is
    what a respawn would revive, not something to hang more work off), so this
    is the one fact about a parent the form can be sure of without asking.
    Slots and depth it cannot: those are one request per session, and the
    picker would spend a round trip on every row to grey out one of them.
    """
    return session.get("status") != "exited"


def _parent_rank(session: dict, here: str) -> tuple:
    """Order the Parent picker by what a caller is most likely to want.

    Their own session first -- ``spawn`` run inside one means *this* one, and
    the form should open on the answer the bare command would have given.
    Then the sessions that can take a child, then the ones that cannot, so the
    default is never a row the daemon will reject. Names break the tie, read
    as numbers.
    """
    name = session.get("name", "")
    return (name != here, not _can_parent(session), _natural(name))


def _parent_option(session: dict, here: str) -> Option:
    """One row of the Parent picker: the session, and why it can or cannot."""
    name = session.get("name", "")
    live = _can_parent(session)
    # Shown rather than hidden, like every other unpickable row: a session
    # missing from the list reads as gone, and this one is a respawn away.
    status = session.get("status", "") if live else "exited - respawn it first"
    detail = ", ".join(
        x for x in (
            status,
            session.get("role") or "",
            session.get("profile") or session.get("harness") or "",
            session.get("cwd") or "",
        ) if x
    )
    label = f"{name} (you)" if name and name == here else name
    return Option(label, name, detail, disabled=not live)


class SpawnWizard(Form):
    """``spawn``: a CHILD of a session, and only what a child may be asked.

    The shorter form, and shorter for a reason. A child is a copy of its
    parent -- same harness, same profile, same directory -- and every field
    here is either an override the ``spawn`` policy has unlocked (harness,
    profile, a borrowed login, workspace, args) or part of the arrangement
    the child is born into. A row the policy keeps locked is greyed out with
    the key that opens it, not hidden: the form is also how a person learns
    what the policy currently is. There is no free-text directory row -- a
    registered *workspace* is the vouched-for exception, and a worktree is
    cut from whatever directory that answer settles on.

    The parent picker is the field that has no equivalent in the other form,
    and it is the reason this one exists. ``spawn`` normally reads its parent
    from ``$CLAUNCH_SESSION``, which is set for agents and for nobody else --
    a person at a terminal has to name one, and naming one from memory is
    guessing at a session list the daemon can simply show.
    """

    title = "claunch spawn"

    # Narrower than new-session's on purpose: harness, args and workspace
    # options here are the parent's and the policy's to offer, so a
    # remembered pick could only be re-offered against a different parent
    # than it was made for. `mesh` and `workflow` are out for a sharper
    # reason -- neither row takes a preset (the mesh follows the parent, the
    # workflow follows the role), and the mesh a child belongs in is its
    # parent's answer, not last launch's.
    #
    # The PARENT itself IS remembered, though. It is the one answer every
    # other row is re-read from, and "spawn another child of the same fleet
    # member" is the human's most repeated spawn -- the form opens on the
    # previous parent instead of making them re-pick it. A remembered parent
    # that no longer stands (exited, or gone since) simply is not selected:
    # `ChoiceField.select` skips rows that cannot take a child, and the form
    # falls back to the session it was invoked from.
    recall_key = "spawn"
    recall_fields = ("parent", "profile", "borrow", "null_token", "role", "attach")

    #: The mesh picker's "none at all" entry. The API spells it exactly so.
    NO_MESH = "-"
    #: The same spelling for the run: an EMPTY Workflow row on a parent that
    #: pairs its children with one has to travel as a refusal, or the daemon
    #: would read the silence as "inherit" and hand the child the very run
    #: this form was just used to take away.
    NO_WORKFLOW = "-"

    #: The Args row's hint with nothing known about the parent yet. Left
    #: empty the child runs the parent's args, so the row says so rather
    #: than letting a blank box read as "no args".
    ARGS_HINT = "passed to the harness INSTEAD of the parent's own args"

    def _build(self, d: Any) -> List[Field]:
        def get(name, fallback=None):
            return getattr(d, name, fallback) if d is not None else fallback

        # Everything below the parent is rebuilt when the parent changes; this
        # remembers which one it was last built for.
        self._parent_for: Optional[str] = None
        self._mesh_for: Optional[str] = None
        self._workflows_for: Optional[tuple] = None
        self._workflow_auto: str = ""
        self._worktrees_for: Optional[tuple] = None
        self._issues_for: Optional[tuple] = None
        self._codex_mode_for: Optional[tuple] = None
        self._codex_mode_original: "tuple[bool, bool]" = (True, False)
        self._codex_base_args: List[str] = []
        self._model_for: Optional[tuple] = None
        self._model_original: str = ""
        self._tools_for: Optional[tuple] = None
        self._tools_original: List[str] = []
        #: Which project the Workspace row currently holds the default of, so
        #: `_sync` moves it when that answer changes and never moves it over a
        #: workspace somebody picked by hand.
        self._project_for: str = ""
        #: Rows exactly as the spawn report carries them, kept for the lookup
        #: from a project name to the workspace it defaults to.
        self._project_rows: List[dict] = []
        # Fixed once, not per render: a name that ticked over between the
        # picker showing it and Create sending it would cut a worktree under
        # a name nobody read.
        self._stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self._report: dict = {}
        #: workspace name -> path, so the workflow list can follow a pick that
        #: travels to the daemon as a name.
        self._paths: Dict[str, str] = {}

        sessions = self.sources.sessions() or []
        here = os.environ.get("CLAUNCH_SESSION") or ""
        parent = ChoiceField(
            key="parent", label="Parent",
            hint="the session this one becomes a child of",
            options=[
                _parent_option(s, here)
                for s in sorted(sessions, key=lambda s: _parent_rank(s, here))
            ],
            empty="(no sessions yet - 'claunch new-session' makes the first)",
        )
        # Land on something that can actually take a child: an exited session
        # is offered but refused, so it must not be what the form defaults to.
        parent.index = next(
            (i for i, o in enumerate(parent.options) if not o.disabled), 0
        )
        parent.select(get("parent") or here or "")

        # Only exists while the parent's child cap is actually reached (shown
        # by _rebuild_for_parent), and pre-answered yes when it does: the cap
        # warns rather than refusing, so this row reports a crossing that is
        # about to happen and offers the strict reading to whoever wants it.
        # A row that is always there stops being read.
        over_limit = ChoiceField(
            key="over_limit", label="Over limit", hidden=True,
            hint="the child cap is soft: it warns and lets the spawn "
                 "through (the parent may end up at, say, 5/4). Answer no "
                 "to be refused at the cap instead",
            options=[
                Option("yes - spawn past it, with a warning", True),
                Option("no - hold me to the cap, refuse", False),
            ],
        )
        # Only a recalled NO needs moving: yes is where the row already
        # stands, and an unanswered row means "did not say", which is yes.
        if get("over_limit") is False:
            over_limit.select(False)

        name = TextField(
            key="name", label="Name", placeholder="(auto)",
            hint="the child's session name, how every other command refers to it",
            text=get("name") or "",
        )
        # Options for these two are the parent's to decide (they are rebuilt
        # in _rebuild_for_parent), so a flag given alongside --wizard is
        # remembered here and consumed on the first rebuild.
        self._preset_profile: str = get("profile") or ""
        self._preset_borrow: str = get("borrow") or ""
        self._preset_model: Optional[str] = get("model", None)
        self._preset_effort: Optional[str] = get("effort", None)
        self._borrow_for: Optional[str] = None
        #: The same flag, kept rather than consumed: `_preset_profile` is
        #: spent seeding the row on the first rebuild, and after that
        #: nothing remembers that the user asked for a profile at all.
        #: A value the policy will not allow is handled by where it CAME
        #: from, so this must be the command line's answer only -- `d` has
        #: the recall merged in behind it, and a remembered profile is not
        #: something this person asked for (see wizard_recall.typed).
        from . import wizard_recall

        self._typed_profile: str = (
            "" if d is None else str(wizard_recall.typed(d, "profile") or "")
        )
        self._typed_model: Optional[str] = (
            None if d is None or wizard_recall.typed(d, "model") is None
            else str(wizard_recall.typed(d, "model"))
        )
        profile = ChoiceField(
            key="profile", label="Profile : Harness",
            hint="a different profile for the child (spawn.allow_profile "
                 "decides whether it may be one)",
            options=[],
        )
        model = ChoiceField(
            key="model", label="Model",
            hint="model alias for the child (spawn.allow_args decides whether it may change)",
            options=[Option("(harness default)", "")],
        )
        self._typed_effort: Optional[str] = (
            None if d is None or wizard_recall.typed(d, "effort") is None
            else str(wizard_recall.typed(d, "effort"))
        )
        effort = ChoiceField(
            key="effort", label="Reasoning effort",
            hint="reasoning effort for the child (spawn.allow_args decides whether it may change)",
            options=[Option("(harness default)", "")],
        )
        # Tools follow effort's shape: a preset seeds the rows on the first
        # Pi parent, a TYPED value travels even onto a locked row.
        self._preset_tools: Optional[List[str]] = _tools_names(get("tools", None))
        self._typed_tools: Optional[str] = (
            None if d is None or wizard_recall.typed(d, "tools") is None
            else str(wizard_recall.typed(d, "tools"))
        )
        self._tool_fields = pi_tool_fields(
            self.sources,
            hint="a builtin tool for the child (spawn.allow_args decides "
                 "whether it may change)",
        )
        borrow = ChoiceField(
            key="borrow", label="Borrow",
            hint="run the child with ANOTHER profile's token and backend; "
                 "its config, env and skills stay put (spawn.allow_profile)",
            options=[],
        )
        null = ChoiceField(
            key="null_token", label="Null token",
            hint="launch the child with no OAuth token at all -- never "
                 "gated: this takes a credential away rather than granting one",
            options=[
                Option("no - authenticate as the parent does", False),
                Option("yes - launch unauthenticated", True),
            ],
        )
        if get("null_token"):
            null.select(True)
        # Above the directory rows on purpose: a fork is only possible while
        # the child stays where its parent is, so the row that offers it is
        # read before the rows that would take it away.
        fork = ChoiceField(
            key="fork", label="Fork",
            hint="start the child from a COPY of the parent's conversation, "
                 "so it knows what the parent knows (the parent's own is "
                 "left untouched)",
            options=[
                Option("no - the child starts fresh", False),
                Option("yes - copy the parent's conversation", True),
            ],
        )
        if get("fork"):
            fork.select(True)
        extra = get("args") or []
        # Empty, like every other override row: the box is what the child
        # would run INSTEAD of its parent's args, so pre-filling it with the
        # parent's own would read as a value somebody typed and would be
        # sent back verbatim. What the parent runs belongs in the hint, the
        # way the harness/profile/workspace rows carry "(the parent's: X)"
        # -- the inherited value is shown, not proposed.
        args_field = TextField(
            key="args", label="Args",
            # Blank, not "(none)": left empty the child runs its parent's
            # args, so a parenthetical claiming no args would be a lie the
            # row tells at a glance. The hint says what empty means.
            placeholder="",
            hint=self.ARGS_HINT,
            text=" ".join(x for x in extra if x != "--"),
        )
        codex_yolo = CheckboxField(
            key="codex_yolo", label="YOLO mode", section="CODEX RUNTIME",
            hint="skip approval prompts; with Sandbox off this uses Codex's "
                 "dangerous bypass mode",
            checked=True,
        )
        codex_sandbox = CheckboxField(
            key="codex_sandbox", label="Sandbox",
            hint="limit file writes to the workspace; may be combined with "
                 "YOLO mode",
            checked=False,
        )
        # Above the Workspace row because it answers it: naming a project
        # moves the row below to that project's default workspace, the same
        # order new-session's form asks Project and Directory in. Options are
        # the parent's to offer, so they are filled in _rebuild_for_parent
        # with the rest of them.
        project = ChoiceField(
            key="project", label="Project",
            hint="the roster this child is filed under; naming one starts it "
                 "in that project's default workspace",
            options=[],
        )
        self._project_preset = str(get("project") or "")
        workspace = ChoiceField(
            key="workspace", label="Workspace",
            hint="a registered directory to run the child in instead of its "
                 "parent's -- the only way a child changes directory",
            options=[],
        )

        mesh = ChoiceField(
            key="mesh", label="Mesh", section="START IT WORKING",
            hint="the mesh the child is enrolled in, so parent and child can "
                 "talk at all",
            options=[],
        )
        # No Handle row (claunch-exo1o): the child's handle is its name.
        role = ChoiceField(
            key="role", label="Role",
            hint="the child's mesh stance, delivered in its opening briefing",
            options=[Option("(no role)", "")]
            + [
                Option(
                    r.get("name", ""), r.get("name", ""),
                    ", ".join(r.get("aliases") or []),
                )
                for r in (self.sources.roles() or [])
            ],
        )
        role.select(get("role") or "")
        connect = MultiField(
            key="connect", label="Connect",
            hint="other members the child may message; it can always reach "
                 "its parent",
            options=[], chosen=list(get("connect") or []),
        )
        workflow = ChoiceField(
            key="workflow", label="Workflow",
            hint="a cflow workflow started for the child, from those declared "
                 "in the directory it will run in; preselected from the "
                 "parent's own run (default_child_cflow), empty when it "
                 "pairs with none",
            options=[],
        )
        context = TextField(
            key="context", label="Context",
            placeholder="(what this run is about)",
            hint="the context string that workflow run carries",
            text=get("context") or "",
        )
        task = TextField(
            key="task", label="Opening task",
            placeholder="typed into the child once it has booted - what it is for",
            hint="why this child exists; without it, it boots knowing nothing",
            text=get("task") or "",
        )
        attach = ChoiceField(
            key="attach", label="Attach", section="AFTERWARDS",
            hint="take over this terminal right away (Ctrl+] detaches; the "
                 "child lives on)",
            options=[
                Option("no - leave it running in the daemon", False),
                Option("yes - attach this terminal now", True),
            ],
        )
        attach.select(bool(get("attach")))
        return [
            parent, over_limit, name, profile, model, effort, borrow, null, fork,
            project, workspace,
            *worktree_fields(""), codex_yolo, codex_sandbox,
            *self._tool_fields, args_field,
            mesh, role, connect, workflow, context, task,
            # The board rows follow the task here too, and read the CHILD's
            # directory rather than this session's -- a spawn into a workspace
            # is a spawn onto another repository's board.
            *issue_fields(
                get("issue") or "", none=bool(get("no_issue")),
                none_auto=bool(get("no_issue_auto")),
                pending=bool(get("issue_pending")),
                text=get("issue_text") or "",
            ), attach,
            ActionField(key="create", label="Spawn child"),
        ]

    def auto_worktree_name(self) -> str:
        """A child's own name, or its parent's, plus the second.

        `new-session` names an unnamed worktree after the Herdr pane, which a
        child does not have -- and the daemon, which cuts this one, has no
        pane either and would fall back to a bare constant. The session it is
        *for* is the honest answer, and it makes `git worktree list` afterwards
        say which agent each checkout belongs to.
        """
        who = self.value("name") or self.value("parent") or "child"
        who = re.sub(r"[^A-Za-z0-9._-]+", "-", str(who)).strip("-") or "child"
        return f"{who}-{self._stamp}"

    # -- lookups against the parent -------------------------------------- #
    def _session(self, name: str) -> dict:
        return self.sources.session(name) or {}

    def _child_cwd(self) -> str:
        """Where the child will actually run -- a workspace, or the parent's."""
        chosen = self.value("workspace") or ""
        if chosen:
            return self._paths.get(chosen, "")
        return self._session(self.value("parent") or "").get("cwd") or ""

    def _default_project(self) -> str:
        """The project a session with no project of its own is filed under.

        Read off the report rather than spelled here: the daemon marks the
        default row (`projects.Project.to_dict`), and writing the name a
        second time in this file is how the two come to disagree.
        """
        for row in self._project_rows:
            if row.get("is_default"):
                return str(row.get("name") or "")
        return ""

    def _project_workspace(self, name: str) -> str:
        """The workspace a project starts its sessions in, by name."""
        for row in self._project_rows:
            if row.get("name") == name:
                return str(row.get("default_workspace") or "")
        return ""

    def _sync_project_workspace(self) -> None:
        """Follow a project change down to the Workspace row.

        `spawn._file_under_project` sends a child to the named project's
        default workspace when the request settles no directory of its own,
        so the form answers the Workspace row the same way rather than
        leaving it reading "the parent's directory" for a child that will
        not be there. Every row below reads the child's directory through
        :meth:`_child_cwd`, so moving the answer here is also what keeps the
        board, worktree and workflow rows asking about the right tree.

        Two things it does not do. It does not move over a workspace somebody
        picked by hand -- only over the answer it put there itself, tracked
        the same way new-session's form tracks the Directory row. And it does
        not move at all while the policy holds the row shut, which is the one
        case where the daemon warns and leaves the child with its parent
        (`spawn.allow_workspace`).
        """
        field = self.field("project")
        if field.hidden:
            return
        picked = str(field.value or "")
        if picked == self._project_for:
            return
        before = self._project_workspace(self._project_for)
        self._project_for = picked
        workspace = self.field("workspace")
        if workspace.disabled:
            return
        if workspace.value and workspace.value != before:
            return
        target = self._project_workspace(picked)
        if target and workspace.select(target):
            return
        # Back to the parent's directory: the project picked has no default
        # workspace, or the one it names is no longer registered. Either way
        # the answer standing there belongs to the project just left.
        if before:
            workspace.select("")

    def _mesh_now(self) -> str:
        """The mesh the child lands in: the one picked, or the parent's own."""
        picked = self.value("mesh") or ""
        if picked == self.NO_MESH:
            return ""
        return picked or self.sources.mesh_of(self.value("parent") or "")

    def _sync_borrow_options(self, selector: str, own_label: str) -> None:
        key = selector + "|" + own_label
        if self._borrow_for == key:
            return
        self._borrow_for = key
        field = self.field("borrow")
        keep = self._preset_borrow or field.value or ""
        reports = self.sources.borrow_options(selector) if selector else []
        field.options = [Option(own_label, "")] + [
            Option(
                str(item.get("label") or item.get("name") or ""),
                str(item.get("name") or ""),
                str(item.get("message") or ""),
                disabled=not bool(item.get("selectable", item.get("valid", True))),
            )
            for item in reports
            if item.get("name")
        ]
        field.index = 0
        field.select(keep)
        selected = next((o for o in field.options if o.value == field.value), None)
        if selected is None or selected.disabled:
            field.select("")
        self._preset_borrow = ""

    # -- dependencies between fields ------------------------------------- #
    def _sync(self) -> None:
        """Re-derive the form from the parent, then from what was picked.

        The parent decides most of this form -- what the child would inherit,
        and what the policy lets it override -- so the daemon's spawn report
        is read once per parent and the rows are rebuilt from it. Reading it
        here rather than provoking a refusal is the point of the whole form:
        a session with no slots left says so on the Parent row, before
        anything else has been filled in.
        """
        parent = self.value("parent") or ""
        if self._parent_for != parent:
            self._parent_for = parent
            self._report = self.sources.spawn_report(parent) if parent else {}
            self._rebuild_for_parent(parent)

        may = self._report.get("may_choose") or []
        args_f = self.field("args")
        args_f.disabled = "args" not in may
        args_f.disabled_note = (
            "the child runs its parent's args (spawn.allow_args)"
        )
        # Borrow follows the harness auth contract. OAuth harnesses name their
        # selected profile login on a disabled row; Claude and API-key
        # harnesses may expose lenders. Null remains Claude-only and greys the
        # borrow row rather than provoking the daemon's refusal of the pair.
        picked_profile = self.value("profile") or ""
        parent_info = self._session(parent)
        effective_selector = picked_profile or parent_info.get("profile") or ""
        detail = self.sources.profile_harness(
            effective_selector
        )
        # An older daemon may unlock a profile without publishing selector
        # details. In that compatibility case the child still inherits the
        # parent's harness until the daemon resolves the pick.
        child_harness = (
            detail.get("harness") or parent_info.get("harness") or ""
        )
        borrow_f = self.field("borrow")
        null_f = self.field("null_token")
        inherited = (
            " - no token" if parent_info.get("null_token")
            else f" - borrows {parent_info['borrow']}"
            if parent_info.get("borrow")
            else ""
        )
        capabilities = next(
            (h for h in self.sources.harnesses()
             if h.get("name") == child_harness), {}
        )
        # The borrow this launch would end up with: the row's own answer, or
        # -- the head option -- the parent's, which a child inherits when the
        # row is locked or left alone. It decides whether the row below still
        # describes the backend in play (see _model_ids_in_play).
        borrow_now = (
            str(self.value("borrow") or "")
            or str(parent_info.get("borrow") or "")
        )
        model_for = (
            parent, effective_selector, child_harness,
            str(parent_info.get("model") or ""),
            str(parent_info.get("effort") or ""),
            borrow_now,
        )
        if model_for != self._model_for:
            self._model_for = model_for
            inherited_model = (
                str(parent_info.get("model") or "")
                if child_harness == parent_info.get("harness") else ""
            )
            choices = [str(value) for value in capabilities.get("models") or []]
            model_f = self.field("model")
            model_f.options = [Option("(harness default)", "")] + _model_options(
                choices,
                _model_ids_in_play(
                    capabilities, detail, borrow_now, effective_selector
                ),
            )
            model_f.index = 0
            wanted = (
                self._preset_model
                if self._preset_model is not None else inherited_model
            )
            model_f.select(wanted)
            self._preset_model = None
            self._model_original = inherited_model
        model_f = self.field("model")
        model_f.hidden = not bool(capabilities.get("models"))
        model_f.disabled = not model_f.hidden and "model" not in may
        if model_f.disabled:
            inherited_label = self._model_original or "harness default"
            model_f.disabled_note = (
                f"inherited from the parent: {inherited_label} (spawn.allow_args)"
            )
        else:
            model_f.disabled_note = ""
        effort_f = self.field("effort")
        effort_f.options = [Option("(harness default)", "")] + [
            Option(str(value), str(value)) for value in capabilities.get("efforts") or []
        ]
        inherited_effort = str(parent_info.get("effort") or "") if child_harness == parent_info.get("harness") else ""
        wanted_effort = self._preset_effort if self._preset_effort is not None else inherited_effort
        effort_f.select(wanted_effort)
        self._preset_effort = None
        effort_f.hidden = not bool(capabilities.get("efforts"))
        effort_f.disabled = not effort_f.hidden and "args" not in may
        effort_f.disabled_note = "spawn policy does not allow changing effort" if effort_f.disabled else ""
        mode_for = (parent, effective_selector, child_harness)
        if mode_for != self._codex_mode_for:
            self._codex_mode_for = mode_for
            self._codex_base_args = (
                list(parent_info.get("args") or [])
                if child_harness == parent_info.get("harness") else []
            )
            state = _codex_runtime_state(
                self._codex_base_args, capabilities
            )
            self.field("codex_yolo").select(state[0])
            self.field("codex_sandbox").select(state[1])
            self._codex_mode_original = state
        codex_runtime = child_harness == "codex"
        inherits_codex_mode = child_harness == parent_info.get("harness")
        for key in ("codex_yolo", "codex_sandbox"):
            field = self.field(key)
            field.hidden = not codex_runtime
            field.disabled = codex_runtime and "args" not in may
            if field.disabled:
                state = "enabled" if field.value else "disabled"
                field.disabled_note = (
                    f"inherited from the parent: {state} (spawn.allow_args)"
                    if inherits_codex_mode else
                    f"Codex default: {state} (spawn.allow_args to override)"
                )
            else:
                field.disabled_note = ""
        # The Pi rows, seeded the way model is: from the parent's own choice
        # when the child keeps its harness, from the profile's default
        # otherwise. The parent's record carries `tools` only when it was
        # chosen, so an absent key is the profile default too.
        pi_runtime = child_harness == PI_HARNESS and bool(self._tool_fields)
        inherits_tools = (
            child_harness == parent_info.get("harness")
            and parent_info.get("tools") is not None
        )
        tools_for = (
            parent, effective_selector, child_harness,
            tuple(parent_info.get("tools") or ()) if inherits_tools else None,
        )
        if pi_runtime and tools_for != self._tools_for:
            self._tools_for = tools_for
            inherited_tools = (
                [str(name) for name in parent_info.get("tools") or []]
                if inherits_tools
                else _profile_default_tools(detail, self._tool_fields)
            )
            wanted_tools = (
                self._preset_tools if self._preset_tools is not None
                else inherited_tools
            )
            self._preset_tools = None
            for field in self._tool_fields:
                field.select(_tool_name(field) in wanted_tools)
            self._tools_original = inherited_tools
        for field in self._tool_fields:
            field.hidden = not pi_runtime
            field.disabled = pi_runtime and "args" not in may
            if field.disabled:
                state = "enabled" if field.value else "disabled"
                field.disabled_note = (
                    f"inherited from the parent: {state} (spawn.allow_args)"
                    if inherits_tools else
                    f"profile default: {state} (spawn.allow_args to override)"
                )
            else:
                field.disabled_note = ""
        borrow_allowed = bool(
            detail.get("borrow_allowed", child_harness == "claude")
        )
        self._sync_borrow_options(
            effective_selector,
            (
                f"(as the parent authenticates{inherited})"
                if borrow_allowed
                else _profile_own_auth_label(
                    effective_selector,
                    child_harness,
                    str(capabilities.get("auth") or ""),
                )
            ),
        )
        if child_harness and child_harness != "claude":
            null_f.disabled, null_f.disabled_note = (
                True, "the claude harness only",
            )
            # Answered back to "no", the way the borrow row below is: `apply`
            # reads every answer through its disable, so a yes left standing
            # on a greyed row is dropped at the press without a word. See the
            # fork row's own note further down -- same rule, same reason.
            null_f.select(False)
        else:
            null_f.disabled = False
        if not borrow_allowed:
            borrow_f.disabled = True
            borrow_f.disabled_note = (
                "the selected harness keeps auth in its own profile storage"
            )
            borrow_f.select("")
        elif child_harness == "claude" and null_f.value:
            borrow_f.disabled = True
            borrow_f.disabled_note = "--null launches without any token"
            borrow_f.select("")
        else:
            borrow_f.disabled = "borrow" not in may
            borrow_f.disabled_note = (
                "the child authenticates as its parent does "
                "(spawn.allow_profile)"
            )

        mesh_field = self.field("mesh")
        no_mesh = mesh_field.value == self.NO_MESH
        connect = self.field("connect")
        mesh = self._mesh_now()
        if self._mesh_for != mesh:
            self._mesh_for = mesh
            members = [
                h for h in (self.sources.members(mesh) if mesh else [])
                if h != parent
            ]
            connect.options = [Option(h, h) for h in members]
            connect.chosen = [c for c in connect.chosen if c in members]
        connect.hidden = no_mesh or not connect.options

        # Before the directory is read, not after: every row below answers
        # for the tree the child lands in, and a project picked this pass has
        # already moved which tree that is.
        self._sync_project_workspace()
        cwd = self._child_cwd()
        # The child's board is the board of the directory the child lands in,
        # which is the parent's unless a workspace moved it -- so the picker
        # is asked by parent when there is no workspace, and the daemon
        # resolves the directory the same way the spawn will.
        sync_issues(
            self, cwd, parent="" if self.value("workspace") else parent
        )
        # Cut from where the child will actually run: a worktree of the
        # workspace it was sent to, or of the parent's own checkout.
        sync_worktree(
            self, cwd,
            allowed="worktree" in (self._report.get("may_choose") or []),
            note="a child inherits its parent's directory (spawn.allow_worktree)",
        )
        # Read after the directory rows, because it depends on them. Forking
        # needs two things the policy has no say in: a parent holding a
        # claude conversation (the daemon says so in may_choose -- an older
        # one never will, which greys the row rather than offering something
        # it would refuse), and a child that stays in the directory that
        # conversation was held in. Claude keeps transcripts per directory,
        # so a workspace or a worktree of its own would leave the child
        # opening a conversation that is not there.
        fork_f = self.field("fork")
        choice, _base = worktree_answer(self)
        elsewhere = (
            "a workspace" if self.value("workspace")
            else "a worktree of its own" if choice is not worktree.NEVER
            else ""
        )
        if child_harness and child_harness not in ("claude", "codex"):
            fork_f.disabled = True
            fork_f.disabled_note = "the Claude or Codex harness only"
        elif "fork" not in may:
            fork_f.disabled = True
            fork_f.disabled_note = "the parent has no Claude or Codex conversation to copy"
        elif elsewhere:
            fork_f.disabled = True
            fork_f.disabled_note = (
                f"the child runs in {elsewhere}, and claude keeps transcripts "
                "per directory"
            )
        else:
            fork_f.disabled = False
        # The answer goes back to "no" with the row, and this is the whole
        # point of the two lines. `apply` reads fork through its disable, so a
        # yes standing on a greyed row travels as False -- the operator picked
        # the copy, picked a worktree, pressed Spawn, and got a child that
        # started empty with the row still reading "yes" behind it. Measured:
        # session s245's recorded argv is `--session-id <uuid>` with no
        # `--resume` and no refusal anywhere (claunch-409i). Reset here, the
        # row and what will be sent are the same thing again.
        if fork_f.disabled:
            fork_f.select(False)
        # A child's run comes from its parent's pair, never from its own role
        # -- "" (the daemon's answer when the parent pairs with nothing) is
        # itself the answer, so it is passed rather than falling back.
        sync_workflows(
            self,
            cwd,
            self.value("role") or "",
            paired=str(self._report.get("child_cflow") or ""),
        )
        self.field("context").hidden = not self.value("workflow")

    def _rebuild_for_parent(self, parent: str) -> None:
        """The three rows whose *options* are the parent's, plus its budget."""
        info = self._session(parent)
        report = self._report

        used = report.get("children_used")
        left = report.get("children_remaining")
        self.field("parent").hint = (
            "the session this one becomes a child of"
            if used is None else
            f"child of this one: {used} running, {left} left "
            f"(depth {report.get('depth')}/{report.get('max_depth')})"
        )
        # The override row exists only when the daemon says the cap is what
        # stands in the way AND says it is soft (an older daemon reports no
        # soft_blocked_by, and would refuse the override anyway).
        self.field("over_limit").hidden = not report.get("soft_blocked_by")

        may = report.get("may_choose") or []
        # The report carries the names when the field is unlocked (the same
        # courtesy as workspaces); an older daemon that unlocked the field
        # without naming the options falls back to asking for the list.
        option_defs = report.get("profile_options")
        if not option_defs and (
            report.get("profile_selectors") or report.get("profiles")
        ):
            option_defs = [
                {"value": value, "label": value}
                for value in (
                    report.get("profile_selectors")
                    or report.get("profiles")
                    or []
                )
            ]
        if not option_defs:
            option_defs = self.sources.profile_options()

        profile = self.field("profile")
        keep = profile.value
        profile.options = [
            Option(
                "(the parent's"
                + (f": {info['profile']}" if info.get("profile") else "") + ")",
                "",
            )
        ] + [
            Option(
                str(item.get("label") or item.get("value") or ""),
                str(item.get("value") or ""),
                str(item.get("harness") or ""),
            )
            for item in option_defs
            if item.get("value")
        ]
        profile.index = 0
        profile.select(self._preset_profile or keep)
        self._preset_profile = ""
        profile.disabled = "profile" not in may
        profile.disabled_note = (
            "the child runs under its parent's profile (spawn.allow_profile)"
        )

        borrow = self.field("borrow")
        self._borrow_for = None
        # The base state; _sync layers auth capability and --null greys on
        # top of it every pass.
        borrow.disabled = "borrow" not in may
        borrow.disabled_note = (
            "the child authenticates as its parent does (spawn.allow_profile)"
        )

        # The one inherited value with no options list to carry it: the Args
        # row is free text, so what the parent runs is spelled out in its
        # hint instead of sitting in an option label.
        theirs = " ".join(str(a) for a in (info.get("args") or ()) if a != "--")
        self.field("args").hint = (
            f"{self.ARGS_HINT} (the parent's: {theirs})" if theirs
            else f"{self.ARGS_HINT} (it has none of its own)"
        )

        workspace = self.field("workspace")
        keep = workspace.value
        spaces = report.get("workspaces")
        # Absent, not empty, when the policy has it locked: the report only
        # lists workspaces when a child may be sent to one.
        self._paths = {
            (w.get("name") or ""): (w.get("path") or "") for w in (spaces or [])
        }
        workspace.options = [
            Option(
                "(the parent's directory"
                + (f": {info['cwd']}" if info.get("cwd") else "") + ")",
                "",
            )
        ] + [
            Option(
                w.get("name") or "", w.get("name") or "",
                (w.get("path") or "") + ("" if w.get("exists", True) else " (missing)"),
                disabled=not w.get("exists", True),
            )
            for w in (spaces or [])
        ]
        workspace.index = 0
        workspace.select(keep)
        workspace.disabled = spaces is None
        workspace.disabled_note = (
            "the child inherits its parent's directory (spawn.allow_workspace)"
        )

        # Present whatever the policy says, and never greyed: filing a child
        # under a project is not gated (`spawn._file_under_project`), so the
        # report lists every project the way `/api/projects` publishes them.
        # The first entry is what the daemon reaches on its own -- a request
        # naming no project files the child under its parent's -- so leaving
        # this row alone has to travel as nothing at all, which is what the
        # empty value does in `apply`.
        project = self.field("project")
        keep = project.value
        self._project_rows = [
            p for p in (report.get("projects") or []) if p.get("name")
        ]
        theirs = str(info.get("project") or "") or self._default_project()
        project.options = [Option(f"(the parent's: {theirs})", "")] + [
            Option(
                str(p.get("name")), str(p.get("name")),
                str(p.get("default_workspace") or ""),
            )
            for p in self._project_rows
        ]
        project.index = 0
        preset = keep or self._project_preset
        if preset and not project.select(preset):
            # A project this daemon does not list still has to reach
            # `projects.require`, which refuses it by name and says which
            # ones exist. Dropping it here would file the child under its
            # parent's project instead of refusing anything.
            project.options.append(Option(preset, preset, ""))
            project.index = len(project.options) - 1
        # A daemon too old to report projects leaves only the inherited
        # entry, and a row with one answer is not a question.
        project.hidden = len(project.options) < 2
        # Deliberately the INHERITED answer rather than what now stands: a
        # `--project` typed alongside `--wizard` then reaches the Workspace
        # row through the same move a pick does, instead of needing its own
        # path here. A workspace already picked survives it -- the move only
        # writes over the answer it put there itself.
        self._project_for = ""

        mesh = self.field("mesh")
        keep = mesh.value
        theirs = self.sources.mesh_of(parent)
        inherited = (
            f"(the parent's: {theirs})" if theirs
            else "(the parent's - it is in none, so one is opened for the pair)"
        )
        mesh.options = [
            Option(inherited, ""),
            Option("- parent channel only", self.NO_MESH,
                   "skip a team mesh; keep the parent/child connection"),
        ] + [
            Option(m.get("name", ""), m.get("name", ""))
            for m in (self.sources.meshes() or [])
            if m.get("name") and m.get("name") != theirs
        ]
        mesh.index = 0
        mesh.select(keep)

    # -- validation ------------------------------------------------------ #
    def _check(self) -> List[tuple]:
        out: List[tuple] = []
        if not self.value("parent"):
            out.append((
                "parent",
                "no parent to spawn from: 'spawn' makes a session's child, "
                "and there is no session here yet",
            ))
            return out
        blocked = list(self._report.get("blocked_by") or [])
        soft = list(self._report.get("soft_blocked_by") or [])
        # The soft cap is not in ``blocked_by`` any more -- it does not
        # refuse. It becomes a refusal only where the operator ASKED for one,
        # which is the no on this row, and then it is theirs to take back.
        if soft and self._cap_answer() is False:
            blocked = blocked + [b for b in soft if b not in blocked]
        elif soft:
            # ...and subtracted where a daemon old enough to fold it into
            # both lists put it there. That daemon still honours the
            # `over_limit: true` this form is about to send, so stopping on
            # its fold would refuse a spawn it would have allowed.
            blocked = [b for b in blocked if b not in soft]
        if blocked:
            fix = (
                "the Over limit row says no: answer yes to spawn past the "
                "cap with a warning, or free a slot ('claunch kill-session "
                "<child>')"
                if soft and all(b in soft for b in blocked) else
                "pick another parent, or free a slot "
                "('claunch kill-session <child>')"
            )
            out.append(("parent", "; ".join(blocked) + " - " + fix))
        out.extend(check_worktree(self))
        return out

    def _cap_answer(self) -> Optional[bool]:
        """What the Over limit row says, or ``None`` when it was not asked.

        Three-valued because the daemon's default is three-valued: absent
        means "did not say", which crosses the cap with a warning, and only an
        explicit ``False`` asks to be refused at it. Collapsing that to a bool
        would send a no nobody gave.

        Read through the hidden flag, like borrow reads through its disable:
        an answer given while the row was shown, on a parent that then changed
        to one with slots free, must not travel as an override nobody was
        asked about.
        """
        if self.field("over_limit").hidden:
            return None
        return bool(self.value("over_limit"))

    # -- the answers ----------------------------------------------------- #
    def apply(self, args: Any) -> Any:
        """Write the answers onto ``spawn``'s own namespace.

        Same reasoning as the other form: this fills in the flags rather than
        posting anything, so the policy, the refusal and the onboarding report
        are the daemon's, unchanged.
        """
        args.parent = self.value("parent")
        args.over_limit = self._cap_answer()
        args.name = self.value("name")
        args.harness = None
        # Read through the disable, like borrow and args below: a value
        # standing on a greyed-out row is not an answer the user gave --
        # it is what the row held before the policy shut it, or before the
        # parent changed under the form (which `wizard_recall.drop_locked`
        # cannot catch: it runs once, before either can happen). Sending
        # that provokes a 403 naming a field nobody in this form could
        # still choose.
        #
        # A profile TYPED this session is the exception, and travels even
        # onto a locked row: it is this person's current intent, so the
        # daemon's refusal is the loud failure it deserves rather than a
        # silent drop. Same line drop_locked draws, same seam it reads.
        args.profile = (
            self._typed_profile or None
            if self.field("profile").disabled
            else self.value("profile") or None
        )
        model_f = self.field("model")
        selected_model = str(model_f.value or "")
        if model_f.hidden:
            args.model = None
        elif model_f.disabled:
            args.model = self._typed_model
        else:
            # ``None`` means inherit.  An explicit empty string is retained
            # when the picker changed from the parent's model to the harness
            # default so the spawn request can clear that inherited pin.
            args.model = (
                None if selected_model == self._model_original else selected_model
            )
        effort_f = self.field("effort")
        selected_effort = str(effort_f.value or "")
        inherited_effort = str(self._session(args.parent).get("effort") or "")
        if effort_f.hidden:
            args.effort = None
        elif effort_f.disabled:
            args.effort = self._typed_effort
        else:
            args.effort = None if selected_effort == inherited_effort else selected_effort
        # Tools: None inherits (the parent's choice, or the profile default
        # when the parent made none); a set that differs travels in --tools'
        # spelling, "none" for the empty one. A locked row sends only what
        # was TYPED, like effort.
        args.tools = None
        if self._tool_fields and not self._tool_fields[0].hidden:
            if self._tool_fields[0].disabled:
                args.tools = self._typed_tools
            else:
                chosen = [_tool_name(f) for f in self._tool_fields if f.value]
                if sorted(chosen) != sorted(self._tools_original):
                    args.tools = ",".join(chosen) or "none"
        # Read through the disable, like the other form: a borrow picked and
        # then greyed out (harness flipped, null said yes) must not travel.
        args.borrow = (
            None if self.field("borrow").disabled
            else self.value("borrow") or None
        )
        args.null_token = (
            bool(self.value("null_token"))
            if not self.field("null_token").disabled else False
        )
        # Read through the disable, like borrow: a yes given before a
        # workspace was picked must not travel as a fork the daemon would
        # refuse, or worse, honour into an empty conversation.
        args.fork = (
            bool(self.value("fork")) if not self.field("fork").disabled else False
        )
        text = "" if self.field("args").disabled else self.field("args").value
        try:
            args.args = shlex.split(text, posix=os.name != "nt") if text else []
        except ValueError:
            args.args = text.split()
        codex_yolo = self.field("codex_yolo")
        codex_sandbox = self.field("codex_sandbox")
        args.codex_yolo = bool(codex_yolo.value)
        args.codex_sandbox = bool(codex_sandbox.value)
        if not codex_yolo.hidden and not codex_yolo.disabled:
            selected = (args.codex_yolo, args.codex_sandbox)
            changed = selected != self._codex_mode_original
            if text or changed:
                capabilities = next(
                    (
                        h for h in self.sources.harnesses()
                        if h.get("name") == "codex"
                    ),
                    {},
                )
                base = args.args if text else self._codex_base_args
                args.args = _codex_runtime_args(
                    base,
                    capabilities,
                    yolo=args.codex_yolo,
                    sandbox=args.codex_sandbox,
                )
        # Empty is the whole point of the inherited entry: `spawn` files a
        # child under its parent's project when the request names none, so a
        # row nobody touched has to travel as nothing rather than as the
        # parent's project spelled out. Sending the name would make every
        # spawn take the `asked` path in `_file_under_project`, which is the
        # one that moves the child's directory.
        args.project = self.value("project") or None
        # The workspace travels as a NAME, which is what `-w` means and what
        # the API resolves -- a path would be the free-text directory that
        # spawn.allow_cwd exists to keep an agent away from.
        args.workspace = self.value("workspace") or None
        # A child's worktree is cut by the daemon, from the parent's own
        # repository -- so it travels as a NAME, never a path, and never as
        # `cwd`. An auto-named one is named here rather than there: the
        # daemon has no pane and no session of its own to name it after.
        choice, base = worktree_answer(self)
        args.worktree = (
            None if choice is worktree.NEVER
            else (choice or self.auto_worktree_name())
        )
        args.rebase_onto = base or None
        args.branch_from = branch_from_answer(self) or None
        mesh = self.value("mesh") or ""
        args.mesh = mesh or None
        args.handle = None  # DEPRECATED input (claunch-exo1o)
        args.role = self.value("role") or None
        args.connect = (
            list(self.value("connect") or []) if mesh != self.NO_MESH else []
        )
        picked = self.value("workflow") or ""
        paired = str(self._report.get("child_cflow") or "")
        args.workflow = picked or (self.NO_WORKFLOW if paired else None)
        args.context = (self.value("context") or None) if picked else None
        args.task = self.value("task") or None
        (
            args.issue, args.no_issue, args.no_issue_auto, args.issue_text
        ) = issue_answers(self)
        args.issue_pending = issue_pending(self)
        args.attach = bool(self.value("attach"))
        return args

    def summary(self) -> str:
        parts = ["child of " + str(self.value("parent"))]
        answer = self._cap_answer()
        if answer is True:
            parts.append("over the child cap")
        elif answer is False:
            parts.append("held to the child cap")
        if self.value("profile"):
            parts.append("profile " + str(self.value("profile")))
        if not self.field("model").hidden and self.value("model"):
            parts.append("model " + str(self.value("model")))
        if not self.field("borrow").disabled and self.value("borrow"):
            parts.append("borrowing " + str(self.value("borrow")))
        if not self.field("null_token").disabled and self.value("null_token"):
            parts.append("no oauth token")
        if not self.field("fork").disabled and self.value("fork"):
            parts.append("forking the parent's conversation")
        if not self.field("codex_yolo").hidden:
            parts.append(
                "Codex "
                + ("YOLO" if self.value("codex_yolo") else "approval prompts")
                + (" with sandbox" if self.value("codex_sandbox") else " without sandbox")
            )
        for label, key in (
            ("workspace", "workspace"), ("role", "role"),
            ("workflow", "workflow"),
        ):
            if self.value(key):
                parts.append(label + " " + _role_shown(self, key, self.value(key)))
        choice, base = worktree_answer(self)
        if choice is not worktree.NEVER:
            parts.append("worktree " + (choice or self.auto_worktree_name()))
            if base:
                parts.append("rebased onto " + base)
            if branch_from_answer(self):
                parts.append("branched from " + branch_from_answer(self))
        mesh = self.value("mesh") or ""
        parts.append(
            "no mesh" if mesh == self.NO_MESH
            else "mesh " + (mesh or self._mesh_now() or "(a new one for the pair)")
        )
        parts.append(_issue_summary(self))
        return "spawning: " + ", ".join(parts)

# --------------------------------------------------------------------------- #
# the loop
# --------------------------------------------------------------------------- #
#: Alternate screen + hidden cursor, so the form leaves no trace in the
#: scrollback of the terminal it borrowed.
_ENTER = "\x1b[?1049h\x1b[?25l"
_LEAVE = "\x1b[?25h\x1b[?1049l"


class WizardUnavailable(Exception):
    """Raised when there is no person at a terminal to fill the form in."""


def available() -> bool:
    """Whether the form can be shown: a real terminal, with a human at it.

    The same test the worktree question uses, and for the same reason -- every
    managed session runs on a PTY, so an agent's stdin is a terminal by every
    check Python can make, and a form painted into one is not filled in, it
    hangs the launch.
    """
    return worktree.interactive()


def require_terminal() -> None:
    """Raise unless there is somebody here to fill the form in.

    Separate from :func:`run` so the caller can refuse *before* it starts a
    daemon on the way to a form that cannot be shown: a scripted
    ``new-session --wizard`` should fail having changed nothing.
    """
    if not available():
        raise WizardUnavailable(
            "--wizard needs an interactive terminal -- it is a form, and there "
            "is nobody here to fill it in. Pass the fields as flags instead "
            "(the command's --help lists them)"
        )


def _write(text: str, stream=None) -> None:
    """Write ``text``, surviving a console that cannot encode all of it.

    A legacy Windows code page (cp949, cp1252) cannot represent every path or
    session name that could reach this screen, and an encoding error mid-frame
    would leave the terminal in raw mode with half a form on it.
    """
    out = stream or sys.stdout
    enc = getattr(out, "encoding", None) or "utf-8"
    try:
        out.write(text)
    except UnicodeEncodeError:
        out.write(text.encode(enc, "replace").decode(enc, "replace"))
    out.flush()


def _paint(wiz: Form, stream=None) -> None:
    import shutil

    size = shutil.get_terminal_size((100, 30))
    lines = wiz.render(size.columns - 1, size.lines - 1)
    # Home, then clear each line as it is drawn and the rest at the end:
    # clearing the whole screen first is what makes a full-redraw form flicker.
    frame = "\x1b[H" + "".join(line + "\x1b[K\r\n" for line in lines) + "\x1b[J"
    _write(frame, stream)


def run(
    args: Any,
    *,
    sources: Optional[Sources] = None,
    cwd: str = "",
    form: type = None,
) -> bool:
    """Fill ``args`` in from the form. False when the user backed out.

    ``args`` is the command's own namespace, so flags typed before
    ``--wizard`` arrive as the form's starting values -- ``claunch new -s api
    --wizard`` opens with the name already filled in. ``form`` picks which
    command is being answered (:class:`Wizard` for ``new-session``,
    :class:`SpawnWizard` for ``spawn``).
    """
    from . import attach as attach_mod, wizard_recall

    require_terminal()
    form_cls = form or Wizard
    remembered = wizard_recall.load(form_cls.recall_key)
    wiz = form_cls(
        sources or Sources(), cwd=cwd,
        defaults=wizard_recall.defaults(args, remembered),
    )
    # Only now is it known which rows the policy locked, so this is where a
    # remembered answer that landed on one is taken back out.
    if wizard_recall.drop_locked(wiz, args, remembered):
        wiz._sync()
    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    outcome = None
    _write(_ENTER)
    try:
        with attach_mod._RawTerminal():
            while outcome is None:
                _paint(wiz)
                data = attach_mod._read_stdin()
                if not data:  # stdin closed under us: the same as Esc
                    outcome = "cancel"
                    break
                for key in decode_keys(decoder.decode(data)):
                    outcome = wiz.handle(key)
                    if outcome:
                        break
    finally:
        _write(_LEAVE)
    if outcome != "create":
        print("cancelled; nothing was created", file=sys.stderr)
        return False
    wiz.apply(args)
    # A row the policy greyed out holds whatever the form put there, not an
    # answer this person gave -- remembering one would replay a locked
    # choice under the next parent, which is how a recall starts causing
    # refusals instead of saving typing.
    wizard_recall.save(
        wiz.recall_key,
        {
            k: getattr(args, k, None)
            for k in wiz.recall_fields
            if not wiz.field(k).disabled
        },
    )
    print(wiz.summary(), file=sys.stderr)
    return True
