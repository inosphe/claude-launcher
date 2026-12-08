"""Fleet launch proposals: an agent recommends a launch, a person runs it
(claunch-9t953).

An agent cannot launch a fleet (``fleet.launch`` is the person's, the 403 in
``fleet_api.launch`` and ``docs/fleet.md`` section 6). What it can do is
*propose* one: a preset and a launch body (``fleet.launch_inputs`` /
``fleet.check_launch``) with a reason. The proposal is shown to the person as
a notification card and a thread message, both carrying the same id; opening
either shows the Fleet launch form as a modal prefilled with the agent's
values. The person edits and launches it, or declines it. The proposer's
terminal is told the outcome.

**There is no clock here.** Unlike :mod:`spawn_gate` (whose unanswered
request is created after five minutes), nothing in this module arms a timer
or stores a deadline: a proposal stays ``pending`` until a person acts on
it, the proposer withdraws it, or a newer proposal replaces it. That is the
user's rule, and ``tests/test_fleet_proposals.py`` holds it.

States::

    pending -> launching -> launched
            \\           \\-> pending   (the launch failed; the person may retry)
             -> declined | withdrawn | superseded

Every move out of ``pending`` happens once. A second launch, decline or
withdraw on a settled proposal is refused with 409 and changes nothing: the
card and the thread read the one record, so neither can settle it twice
(the user's note on decision d1).

Replacement (decision d3): a new proposal from the same session for the same
preset settles the pending one as ``superseded`` (``superseded_by`` names
the new id). A proposal for another preset leaves it alone.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import atomic

log = logging.getLogger(__name__)

FILE = "fleet-proposals.json"

PENDING = "pending"
#: Transient: a person pressed Launch and the import is running. A second
#: press finds nothing pending. A daemon that stops mid-launch leaves it
#: here; :meth:`FleetProposals._load` puts it back to ``pending``.
LAUNCHING = "launching"
LAUNCHED = "launched"
DECLINED = "declined"
WITHDRAWN = "withdrawn"
SUPERSEDED = "superseded"

OPEN = (PENDING, LAUNCHING)
SETTLED = (LAUNCHED, DECLINED, WITHDRAWN, SUPERSEDED)

#: Settled records kept for the notification history and the proposer.
KEEP_SETTLED = 60
#: Pending proposals one session may hold at once (across presets).
MAX_PENDING_PER_SESSION = 5
REASON_MAX = 2000
#: The proposer of a proposal a spec import files on its own (claunch-dwwyx)
#: when no session imported it -- a person in the 명세 import modal or in their own shell.
#: No terminal is told and no thread is opened for it: the notification card
#: is the person's way to it, and the import's answer names its id.
SPEC_IMPORT = "spec-import"


class ProposalRefused(Exception):
    """A request the store will not take; ``status`` is the HTTP answer."""

    def __init__(self, status: int, message: str, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_reason(text) -> str:
    return " ".join(str(text or "").split())[:REASON_MAX]


def outcome_message(row: dict) -> str:
    """The block typed into the proposer's terminal when a proposal settles."""
    rid, preset = row.get("id"), row.get("preset")
    status = row.get("status")
    # The head docs/fleet.md and the MCP tools name (claunch-9t953.1), the
    # same shape as the spawn gate's ``[claunch spawn-request <id>]``.
    head = f"[claunch fleet-proposal {rid}] {preset}: "
    if status == LAUNCHED:
        result = row.get("result") or {}
        names = result.get("sessions") or []
        lines = [head + f"LAUNCHED by {row.get('decided_by') or 'the person'}."]
        if result.get("mesh"):
            lines.append(f"mesh: {result['mesh']}")
        if names:
            lines.append("sessions: " + ", ".join(names))
        if row.get("edited"):
            lines.append("the person changed some of your values before launching "
                         "(read 'launch' in GET /api/fleet/proposals/" + str(rid) + ").")
        return "\n".join(lines)
    if status == DECLINED:
        why = row.get("decline_reason") or ""
        return head + "DECLINED by the person" + (f": {why}" if why else ".") + \
            " Nothing was launched."
    if status == SUPERSEDED:
        return head + f"superseded by your newer proposal {row.get('superseded_by')}."
    if status == WITHDRAWN:
        return head + "withdrawn. Nothing was launched."
    return head + str(status)


class FleetProposals:
    """The fleet proposals of one daemon, pending and settled.

    ``notify(session, text)`` types into the proposer's terminal;
    ``on_change(record)`` is called after every change (the thread mirror,
    :class:`ThreadMirror`); a dict it returns is merged into the record
    (the thread id it opened)."""

    def __init__(self, *, path: Optional[Path] = None,
                 notify: Optional[Callable[[str, str], bool]] = None,
                 on_change: Optional[Callable[[dict], None]] = None) -> None:
        self.path = Path(path) if path is not None else None
        self._notify = notify
        self.on_change = on_change
        self.records: Dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------ storage
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable %s; starting with no fleet proposals", self.path)
            return
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            if row.get("status") == LAUNCHING:
                row["status"] = PENDING
            self.records[str(row["id"])] = row

    def _save(self) -> None:
        if self.path is None:
            return
        settled = sorted((r for r in self.records.values() if r.get("status") in SETTLED),
                         key=lambda r: r.get("decided_at") or r.get("proposed_at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self.records.pop(row["id"], None)
        body = json.dumps(list(self.records.values()), ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    def _changed(self, row: dict, *, tell: bool) -> None:
        self._save()
        if tell and self._notify is not None and row.get("session") \
                and row.get("session") != SPEC_IMPORT:
            try:
                row["told"] = bool(self._notify(row["session"], outcome_message(row)))
            except Exception:  # noqa: BLE001 -- the outcome stands without the note
                log.exception("could not tell %s about %s", row.get("session"), row.get("id"))
                row["told"] = False
            self._save()
        if self.on_change is not None:
            try:
                more = self.on_change(dict(row))
            except Exception:  # noqa: BLE001
                log.exception("fleet proposal %s: on_change failed", row.get("id"))
                more = None
            if isinstance(more, dict) and more:
                row.update(more)
                self._save()

    # ------------------------------------------------------------- reading
    def list(self) -> List[dict]:
        return sorted((dict(r) for r in self.records.values()),
                      key=lambda r: r.get("proposed_at") or "", reverse=True)

    def get(self, rid: str) -> Optional[dict]:
        row = self.records.get(str(rid))
        return dict(row) if row else None

    def _open(self, rid: str) -> dict:
        row = self.records.get(str(rid))
        if row is None:
            raise ProposalRefused(404, f"no fleet proposal {rid}")
        if row.get("status") != PENDING:
            extra = {"proposal": dict(row)}
            if row.get("superseded_by"):
                extra["superseded_by"] = row["superseded_by"]
            raise ProposalRefused(409, f"fleet proposal {rid} is {row.get('status')}", **extra)
        return row

    # ------------------------------------------------------------- writing
    def submit(self, *, session: str, preset: str, launch: dict, reason: str = "",
               supersede: bool = True) -> dict:
        """File a proposal (already checked by the caller against the
        preset). A pending one from ``session`` for ``preset`` is superseded
        unless ``supersede`` is false (a spec import's proposals are one per
        epic, and the import checks there is none pending for it)."""
        session = str(session or "").strip()
        if not session:
            raise ProposalRefused(400, "a proposal is filed by a session")
        older = [r for r in self.records.values()
                 if r.get("session") == session and r.get("status") == PENDING]
        replaced = [r for r in older if r.get("preset") == preset] if supersede else []
        if session != SPEC_IMPORT and len(older) - len(replaced) >= MAX_PENDING_PER_SESSION:
            raise ProposalRefused(429, f"{session} already has {len(older)} pending fleet "
                                       "proposals; withdraw one first")
        row = {"id": "fp-" + secrets.token_hex(4), "session": session,
               "preset": str(preset), "launch": dict(launch),
               "reason": clean_reason(reason), "status": PENDING,
               "proposed_at": _stamp()}
        if replaced:
            row["replaces"] = replaced[-1]["id"]
            if replaced[-1].get("thread"):
                row["thread"] = replaced[-1]["thread"]
        self.records[row["id"]] = row
        for old in replaced:
            old.update(status=SUPERSEDED, superseded_by=row["id"],
                       decided_at=_stamp(), decided_by=session)
            self._changed(old, tell=False)
        self._changed(row, tell=False)
        return dict(row)

    def decline(self, rid: str, *, decided_by: str = "web", reason: str = "") -> dict:
        row = self._open(rid)
        row.update(status=DECLINED, decided_by=decided_by, decided_at=_stamp(),
                   decline_reason=clean_reason(reason))
        self._changed(row, tell=True)
        return dict(row)

    def withdraw(self, rid: str, *, session: str) -> dict:
        row = self.records.get(str(rid))
        if row is not None and str(session or "") != row.get("session"):
            raise ProposalRefused(403, f"only {row.get('session')} can withdraw {rid}")
        row = self._open(rid)
        row.update(status=WITHDRAWN, decided_by=str(session), decided_at=_stamp())
        self._changed(row, tell=False)
        return dict(row)

    def begin_launch(self, rid: str) -> dict:
        """A person pressed Launch on ``rid``: hold it so a second press (the
        card and the thread, two tabs) is refused before anything is made."""
        row = self._open(rid)
        row["status"] = LAUNCHING
        self._save()
        return dict(row)

    def finish_launch(self, rid: str, *, launch: dict, result: dict,
                      decided_by: str = "web") -> dict:
        row = self.records.get(str(rid))
        if row is None or row.get("status") != LAUNCHING:
            raise ProposalRefused(409, f"fleet proposal {rid} is not launching")
        row.update(status=LAUNCHED, decided_by=decided_by, decided_at=_stamp(),
                   result=dict(result), edited=dict(launch) != row.get("launch"),
                   launched_with=dict(launch))
        self._changed(row, tell=True)
        return dict(row)

    def fail_launch(self, rid: str, error: str) -> dict:
        """The import stopped: the proposal is the person's again."""
        row = self.records.get(str(rid))
        if row is None or row.get("status") != LAUNCHING:
            return dict(row or {})
        row.update(status=PENDING, last_error=clean_reason(error))
        self._changed(row, tell=False)
        return dict(row)


THREAD_REF = "fleet-proposal:"
CLOSES_THREAD = (LAUNCHED, DECLINED, WITHDRAWN)


def thread_text(row: dict) -> str:
    """The thread message a proposal is posted as (markdown)."""
    launch = row.get("launch") or {}
    task = str(launch.get("task") or "").strip().splitlines()
    where = " · ".join(x for x in (
        f"워크스페이스 `{launch['workspace']}`" if launch.get("workspace") else "",
        f"메시 `{launch['mesh']}`" if launch.get("mesh") else "",
        f"프로젝트 `{launch['project']}`" if launch.get("project") else "") if x)
    lines = [f"**Fleet 실행 제안** `{row.get('id')}` — 프리셋 `{row.get('preset')}`", ""]
    if row.get("reason"):
        lines.append(f"이유: {row['reason']}")
    if task:
        lines.append(f"작업: {task[0][:300]}")
    if where:
        lines.append(where)
    lines += ["", "알림 카드나 이 메시지의 **열기**로 값을 확인·수정한 뒤 실행하거나 거절합니다. "
              "시한이 없고, 사람이 실행하기 전에는 아무것도 만들어지지 않습니다."]
    return "\n".join(lines)


def result_text(row: dict) -> str:
    """The thread line a settled proposal adds."""
    rid, status = row.get("id"), row.get("status")
    if status == LAUNCHED:
        names = (row.get("result") or {}).get("sessions") or []
        return (f"`{rid}` 실행됨" + (f" — 세션 {', '.join(names)}" if names else "") +
                (" (값을 수정해 실행)" if row.get("edited") else ""))
    if status == DECLINED:
        why = row.get("decline_reason") or ""
        return f"`{rid}` 거절됨" + (f": {why}" if why else "") + " — 실행하지 않았습니다."
    if status == WITHDRAWN:
        return f"`{rid}` 제안한 세션이 철회했습니다 — 실행하지 않았습니다."
    if status == SUPERSEDED:
        return f"`{rid}` 새 제안 `{row.get('superseded_by')}`으로 교체됐습니다."
    return f"`{rid}` {status}"


class ThreadMirror:
    """``on_change`` for :class:`FleetProposals`: the thread side of a
    proposal (decision d1). The store is the one state; the thread message
    carries the proposal id and a copy of its status in ``data``, so the
    pane draws its buttons only while the proposal is pending and the
    buttons themselves go through the same routes the card uses (a second
    settlement is a 409 there).

    A pending proposal opens a thread in the proposer's session (or posts
    into the thread of the proposal it replaces); a settled one updates its
    message's ``data``, adds a result line and closes the thread unless it
    was replaced (the replacement continues in it)."""

    def __init__(self, threads: Callable[[], object]) -> None:
        self._threads = threads

    def __call__(self, row: dict) -> Optional[dict]:
        store = self._threads()
        if store is None:
            return None
        session, rid = row.get("session"), row.get("id")
        if session == SPEC_IMPORT:
            return None   # no session to hold the thread; the card stands
        ref = THREAD_REF + str(rid)
        if row.get("status") == PENDING:
            if store.by_ref(session, ref) is not None:
                return None   # a retried launch put it back; the message stands
            tid = row.get("thread")
            if not tid:
                opened = store.open(session, session, f"Fleet 제안: {row.get('preset')}")
                tid = opened["thread"]["id"]
            store.post(session, tid, thread_text(row), kind="system", ref=ref, system=True,
                       data={"fleet_proposal": rid, "preset": row.get("preset"),
                             "status": PENDING})
            return {"thread": tid}
        msg = store.by_ref(session, ref)
        if msg is None:
            return None
        data = {**(msg.get("data") or {}), "status": row.get("status")}
        if row.get("superseded_by"):
            data["superseded_by"] = row["superseded_by"]
        store.update_data(session, msg["seq"], data)
        tid = row.get("thread") or msg.get("thread")
        if tid:
            store.post(session, tid, result_text(row), kind="system", system=True,
                       data={"fleet_proposal_result": rid, "status": row.get("status")})
            if row.get("status") in CLOSES_THREAD:
                store.set_status(session, tid, "closed")
        return None


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE
