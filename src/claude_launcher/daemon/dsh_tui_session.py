"""PTY session helpers for the ``dsh-tui`` harness.

``dsh-tui`` (``@deepseek-harness-tui/dsh-tui``) is a terminal UI over the same
DeepSeek Harness profile layer as ``dsh-acp``; claunch runs it in the generic
PTY :class:`Session`, whose output rendering, idle/busy detection, interrupt
and web-terminal projection already fit it.  This module owns the two
dsh-tui-specific pieces:

* launch environment: skip the launchpad, open the session's working
  directory, keep the dsh backend, and resume a pinned session id through
  ``DSH_TUI_RESUME_SESSION`` (done in :func:`build_launch_env`);
* the session id: dsh-tui keeps its per-user preferences under
  ``$HOME/.dsh-tui`` — which for this harness is the isolated per-session home
  written by :mod:`claude_launcher.dsh_provider` — and records the active
  session in ``last-run.json`` (and ``resume.txt``).  A new session's id is
  claimed from there after launch so a daemon restore resumes it.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

from .. import dsh_provider, harnesses as harness_registry
from .. import profile as profile_mod
from .session import Session

log = logging.getLogger("claunch.daemon.dsh_tui")

HARNESS = dsh_provider.TUI_HARNESS
LAST_RUN_FILE = "last-run.json"
RESUME_FILE = "resume.txt"


def home_for(sdef) -> Optional[Path]:
    """The isolated ``HOME`` / ``DSH_HOME`` tree for one session, or None."""
    selector = str(getattr(sdef, "profile", "") or "").strip()
    if not selector:
        return None
    try:
        prof = profile_mod.require_selector(selector)
        entry = harness_registry.get(HARNESS)
        if entry is None:
            return None
        return dsh_provider.tui_home(prof, entry, str(sdef.name or ""))
    except Exception:  # noqa: BLE001 - a missing profile is a missing home
        return None


def _prefs_dir(home: Optional[Path]) -> Optional[Path]:
    return (home / ".dsh-tui") if home is not None else None


def read_last_run(home: Optional[Path]) -> Optional[dict]:
    """The parsed ``~/.dsh-tui/last-run.json`` records, or None."""
    prefs = _prefs_dir(home)
    if prefs is None:
        return None
    try:
        raw = json.loads((prefs / LAST_RUN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def read_session_id(home: Optional[Path]) -> Optional[str]:
    """The dsh-tui session id recorded in the isolated home, if any.

    ``last-run.json`` is preferred (it carries ``backendId`` and
    ``sessionId``); ``resume.txt`` is the fallback for an older or partially
    written record.  A record from another backend is ignored: this harness
    runs the ``dsh`` backend.
    """
    record = read_last_run(home)
    if record is not None:
        backend = str(record.get("backendId") or "").strip()
        session_id = str(record.get("sessionId") or "").strip()
        if session_id and (not backend or backend == "dsh"):
            return session_id
    prefs = _prefs_dir(home)
    if prefs is None:
        return None
    try:
        value = (prefs / RESUME_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def snapshot(home: Optional[Path]) -> Optional[str]:
    """The session id already recorded before a launch (for change detection)."""
    return read_session_id(home)


def claim_new(
    home: Optional[Path],
    known: Optional[str],
    *,
    timeout: float = 0.0,
) -> Optional[str]:
    """Wait for a new dsh-tui session id different from ``known``.

    ``timeout=0`` is a single scan (used by the manager's listing-poll
    recovery); a positive timeout polls until the TUI writes its record or the
    deadline passes.  A record with the same id as ``known`` is the previous
    session and never claimed.
    """
    if home is None:
        return None
    deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
    while True:
        found = read_session_id(home)
        if found and found != known:
            return found
        if timeout <= 0 or time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


def build_launch_env(sdef, env: dict, *, restoring: bool = False) -> None:
    """Set the dsh-tui environment for one launch (before session env)."""
    the_home = home_for(sdef)
    env["DSH_TUI_NO_LAUNCHPAD"] = "1"
    env["DSH_TUI_BACKEND"] = "dsh"
    conversation = str(getattr(sdef, "conversation_id", "") or "").strip()
    from .harness import steers_conversation

    steered = steers_conversation(getattr(sdef, "args", ()) or ())
    if conversation and not steered:
        env["DSH_TUI_RESUME_SESSION"] = conversation
    elif not conversation and not steered and getattr(sdef, "cwd", ""):
        # Open the session's directory directly instead of the launchpad's
        # workspace picker.  A resumed session adopts its own saved cwd; do
        # not hand it a different target.
        env["DSH_TUI_WORKSPACE_TARGET"] = str(sdef.cwd)
    if the_home is not None:
        # The runner already redirects HOME/USERPROFILE for dsh-tui; mirror
        # it here for callers/test doubles that build the env directly.
        env.setdefault("HOME", str(the_home))
        env.setdefault("USERPROFILE", str(the_home))


class DshTuiSession(Session):
    """A claunch session whose child is the dsh-tui terminal UI (PTY)."""

    async def send_command(self, command: str) -> None:
        """Type a slash command (``/model``, ``/effort``, ``/permission`` …).

        The PTY driver has no RPC surface; slash commands are ordinary TUI
        input, so the caller types them as text plus Enter.  Results appear in
        the same screen/transcript path as any other TUI output, and the
        session log reader picks up model/effort/context changes.
        """
        text = str(command or "").strip()
        if not text:
            return
        if not text.startswith("/"):
            text = "/" + text
        await self.paste(text, enter=True)
