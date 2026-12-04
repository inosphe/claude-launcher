"""Open a new pi session on a copy of an earlier session's conversation.

``POST /api/sessions`` takes ``continue_from: <session name>``. The new
session starts knowing what that session's pi conversation held, and the
source conversation is left as it was.

``pi --fork <file>`` does the copy itself, but it cannot be used here: pi
refuses ``--fork`` together with ``--session``, and claunch hands every pi
launch ``--session <pinned file>`` (:func:`harness.pi_session_file`) so that a
restart reopens that session's own conversation. Under ``--fork`` pi would
also name the copy itself and write it only when the first answer arrives
(pi 1.1.0, measured 2026-12-04 against a stub model), leaving a window in
which the pinned id names no file. So claunch writes what ``--fork`` writes --
a new header (``id``, ``timestamp``, ``cwd``, ``parentSession``) over the
source's other lines, byte for byte -- straight to the pinned path, and opens
it with the usual ``--session``.

The copy is written before the session is staged, through a temporary file
and a rename, so a failed write leaves no half-written conversation behind.
Every way the copy cannot be made ends in a *fresh* conversation plus a
reason in the response; a request is never refused for a missing source
(only for a harness that is not pi, which cannot take a copy at all).
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import harnesses as harness_registry
from .. import lineage, profile as profile_mod
from .harness import PI_HARNESS, pi_session_file, steers_pi_conversation

FORKED = "forked"
FRESH = "fresh"


class ContinueRefused(ValueError):
    """The request cannot take ``continue_from`` at all (a 400)."""


@dataclass(frozen=True)
class Outcome:
    """What the create answers under ``continue_from``."""

    source: str
    status: str  # FORKED | FRESH
    reason: str = ""
    conversation_id: str = ""
    path: str = ""  # the copy written for this create; not part of the answer

    def to_dict(self) -> dict:
        out = {"from": self.source, "status": self.status}
        if self.reason:
            out["reason"] = self.reason
        if self.conversation_id:
            out["conversation_id"] = self.conversation_id
        return out


def _pi_home(profile_selector: str) -> Optional[Path]:
    """Directory pi keeps its sessions under for this profile, or ``None``
    when the profile does not select pi."""
    prof = profile_mod.require_selector(profile_selector)
    if lineage.effective_harness(prof) != PI_HARNESS:
        return None
    entry = harness_registry.get(PI_HARNESS)
    if entry is None or not entry.home_env:
        return None
    return entry.profile_home(prof.config_dir)


def check_request(body: dict) -> None:
    """Refuse a create ``continue_from`` cannot be honoured for."""
    if not body.get("profile"):
        raise ContinueRefused("'continue_from' needs a profile that selects the pi harness")
    try:
        home = _pi_home(str(body["profile"]))
    except Exception as exc:  # noqa: BLE001 -- ProfileError and anything under it
        raise ContinueRefused(f"'continue_from': {exc}") from exc
    if home is None:
        raise ContinueRefused(
            "'continue_from' only applies to the pi harness; profile "
            f"{body['profile']!r} does not select it"
        )
    if body.get("resume") is not None or body.get("conversation_id"):
        raise ContinueRefused(
            "'continue_from' names the conversation to open; it cannot be "
            "combined with 'resume' or 'conversation_id'"
        )
    if steers_pi_conversation(body.get("args") or ()):
        raise ContinueRefused(
            "'continue_from' cannot be combined with pi args that already "
            "pick a conversation (--session, --fork, --continue, --resume)"
        )


def source_file(source) -> tuple[Optional[str], str]:
    """The source session's pi conversation file, or ``(None, reason)``."""
    sdef = source.sdef
    if sdef.harness != PI_HARNESS:
        return None, f"source session runs {sdef.harness!r}, not pi"
    if not sdef.conversation_id:
        return None, "source session has no pinned conversation"
    if not sdef.profile:
        return None, "source session has no profile"
    try:
        home = _pi_home(sdef.profile)
    except Exception as exc:  # noqa: BLE001
        return None, f"source profile unreadable: {exc}"
    if home is None:
        return None, "source profile does not select pi"
    path = pi_session_file(
        str(home), os.path.abspath(sdef.cwd or os.getcwd()), sdef.conversation_id
    )
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return None, "source conversation file is missing or empty"
    return path, ""


def write_copy(src: str, dst: str, *, new_id: str, cwd: str) -> None:
    """Write ``dst`` as pi's ``--fork`` writes it: a fresh header over the
    source's remaining lines, unchanged.

    Only complete lines are copied. A source pi is still writing may end in
    half a line, which is dropped; a source with no newline at all has not
    finished its header line, so there is nothing to copy yet.

    Raises ``ValueError`` when ``src`` does not start with a complete pi
    session header, and ``OSError`` when the write fails; nothing is left at
    ``dst`` in either case.
    """
    with open(src, "rb") as stream:
        first = stream.readline()
        rest = stream.read()
    if not first.endswith(b"\n"):
        raise ValueError("source has no complete line yet")
    rest = rest[: rest.rfind(b"\n") + 1]
    try:
        header = json.loads(first)
    except ValueError as exc:
        raise ValueError(f"source header is not JSON: {exc}") from exc
    if not isinstance(header, dict) or header.get("type") != "session":
        raise ValueError("source does not start with a pi session header")
    header.update(
        id=new_id,
        timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        cwd=cwd,
        parentSession=src,
    )
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f"{dst}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as out:
            out.write(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n")
            out.write(rest)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def continue_session(manager, source_name: str, body: dict) -> Outcome:
    """Settle ``continue_from`` for a create that :func:`check_request`
    accepted: copy the source conversation, or say why not."""
    try:
        source = manager.get(source_name)
    except Exception:  # noqa: BLE001 -- ManagerError: no such session
        return Outcome(source_name, FRESH, "no session with that name")
    src, why = source_file(source)
    if src is None:
        return Outcome(source_name, FRESH, why)
    home = _pi_home(str(body["profile"]))
    cwd = os.path.abspath(str(body.get("cwd") or "") or os.getcwd())
    new_id = str(uuid.uuid4())
    dst = pi_session_file(str(home), cwd, new_id)
    try:
        write_copy(src, dst, new_id=new_id, cwd=cwd)
    except (OSError, ValueError) as exc:
        return Outcome(source_name, FRESH, f"could not copy the conversation: {exc}")
    return Outcome(source_name, FORKED, conversation_id=new_id, path=dst)


def discard_copy(outcome: Optional[Outcome]) -> None:
    """Remove the copy ``outcome`` wrote, for a create that ended without a
    session to own it. Only that one file; the source is never touched."""
    if outcome is None or not outcome.path:
        return
    try:
        os.unlink(outcome.path)
    except OSError:
        pass
