"""Delegated asks of cflow v2 runs: the mesh side (``docs/cflow-v2.md`` 2.2).

The runtime keeps an ask's state (``runtime._open_ask`` and friends); this
module does what needs the daemon, always outside the run lock:

- :func:`route` resolves the next ``from`` group of every ask that needs one
  against one reading of the mesh roster (v1's :func:`..cflow.responders.pool`
  and :meth:`~..cflow.responders.Pool.match`, so candidates, scopes,
  ``connect`` and the "never something the run spawned" rule are v1's),
  applies the result under the lock (:func:`.runtime.ask_apply_route`), then
  delivers the question as a mesh ``decide`` message -- the same door v1's
  :func:`..cflow.responders.deliver` uses -- and records the ask in a small
  index so the responder can answer by id alone;
- :func:`tick` is what the daemon clock (and the driver's MCP calls) run: ask
  timeouts (applied by the runtime's time tick) and routing;
- :func:`answer_by_id` is ``flow_answer``: find the run an ask id belongs to
  through the index, answer it, wake the asking session;
- :func:`pending_for` lists the open asks addressed to a session;
- :func:`who_answers` previews, without wiring anything, which ``from``
  groups of a task's ask would reach someone (``claunch cflow2 responders``).

``pool_fn`` / ``deliver_fn`` / ``nudge_fn`` / ``withdraw_fn`` are injectable so
tests (and a caller that must not call its own daemon synchronously) can
replace the daemon traffic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import runtime
from . import store as store_mod
from .store import RunStore

PoolFn = Callable[..., Any]
DeliverFn = Callable[[Dict[str, Any], Dict[str, Any]], Optional[str]]
NudgeFn = Callable[[str, str, str], Any]
#: ``(thread_id, *, owner, guest) -> (added, why)`` -- :func:`default_invite`.
InviteFn = Callable[..., Tuple[bool, Optional[str]]]

NUDGE_ANSWERED = (
    "[cflow2] an ask of your run was answered. Call flow_status and continue from "
    "where it put the run."
)
NUDGE_FELL = (
    "[cflow2] an ask of your run could not be answered by any responder: {how}"
)

#: Every cflow2 ask id starts with this (a v1 ask is ``ask-<hex>``). The
#: prefix is how an answer call knows which gate owns the id it was handed:
#: an agent asked by one family reaches for whichever ``answer`` tool its
#: tool list offers, and an id silently belonging to the other family made
#: that call report "it was answered, it moved past you" about a request
#: that was open and waiting (claunch-c3vq4).
ID_PREFIX = "ask2-"


# -- the index: ask id -> run --------------------------------------------------


def index_dir() -> Path:
    from .. import config

    return config.launcher_home() / "cflow2" / "asks"


def _index_write(ask_id: str, cwd: str, scope: str, sessions: List[str]) -> None:
    try:
        d = index_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{ask_id}.json").write_text(
            json.dumps({"ask": ask_id, "cwd": cwd, "scope": scope, "sessions": sessions}),
            encoding="utf-8")
    except OSError:
        pass  # the message still names cwd and scope


def _index_read(ask_id: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((index_dir() / f"{ask_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _index_drop(ask_id: str) -> None:
    try:
        (index_dir() / f"{ask_id}.json").unlink()
    except OSError:
        pass


# -- daemon traffic (defaults) -------------------------------------------------


def default_pool(*, session: str, mesh: str = "", cwd: Optional[str] = None) -> Any:
    from ..cflow import responders

    return responders.pool(session=session, mesh=mesh, cwd=cwd)


def home_mesh(session: str, *, cwd: Optional[str] = None,
              pool_fn: Optional[PoolFn] = None) -> str:
    """The one mesh ``session`` would be asked from right now, or "" (no
    session, no daemon, no mesh, several). A run started outside the daemon
    pins it (``runtime.start(mesh=...)``, claunch-5itbf) so a mesh the driver
    joins later does not make its asks ambiguous."""
    if not str(session or "").strip():
        return ""
    pool = (pool_fn or default_pool)(session=session, mesh="", cwd=cwd)
    if getattr(pool, "problem", ""):
        return ""
    return str(getattr(pool, "mesh", "") or "")


def because_lines(rec: Dict[str, Any]) -> List[str]:
    """Why the question opened, for the responder's message: the choice the
    driver took to get here and the reason it gave (``runtime._ask_because``).
    Empty when the ask sits under no choice."""
    b = rec.get("because") or {}
    if not b.get("option"):
        return []
    head = f"Why this question is open: at {b.get('choice')!r} " \
           f"{b.get('by') or 'the driver'} chose {b.get('option')!r}"
    reason = str(b.get("reason") or "").strip()
    return [head + (":" if reason else "."), *([reason] if reason else []), ""]


#: The capability a responder's harness declares when its sessions get the
#: claunch MCP tools (``harnesses.yaml``), i.e. ``flow_asks`` to read a
#: question by id and ``flow_answer`` to answer it.
MCP_CAPABILITY = "mcp.claunch"

#: ``session -> harness name`` (``""`` when it cannot be read):
#: :func:`default_harness_of`. Tests replace it.
HarnessFn = Callable[[str], str]


def default_harness_of(session: str) -> str:
    """The harness ``session`` was created with, read from this daemon
    instance's session registry (``sessions.db``, opened read-only), or ""
    when there is no such row or the registry cannot be read."""
    import sqlite3

    from ..daemon import paths

    name = str(session or "").strip()
    if not name:
        return ""
    try:
        db = paths.sessions_db()
        if not db.is_file():
            return ""
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute("SELECT data FROM sessions WHERE name = ?", (name,)).fetchone()
        finally:
            conn.close()
        sdef = (json.loads(row[0]) or {}).get("def") or {} if row else {}
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return ""
    return str(sdef.get("harness") or "") if isinstance(sdef, dict) else ""


#: The door :func:`reads_by_id` goes through; tests replace it.
HARNESS_FN: HarnessFn = default_harness_of


def reads_by_id(session: str, *, harness_fn: Optional[HarnessFn] = None) -> bool:
    """Whether ``session`` can read a question by its id (``flow_asks``):
    its harness is known and declares :data:`MCP_CAPABILITY`. A harness that
    cannot be read, or one that does not declare it (pi has no MCP client;
    kimi, Cursor Agent and devin declare nothing), reads ``False`` -- the
    mesh message is then the only place it sees the question."""
    from .. import harnesses
    from . import caps

    name = (harness_fn or HARNESS_FN)(session)
    if not name:
        return False
    try:
        entry = harnesses.get(name)
    except Exception:  # noqa: BLE001 - an unreadable registry is "cannot tell"
        return False
    return bool(entry) and caps.enabled(getattr(entry, "capabilities", None) or {},
                                        MCP_CAPABILITY)


def carries_prompt(rec: Dict[str, Any], *, harness_fn: Optional[HarnessFn] = None) -> bool:
    """Whether the ``decide`` message for ``rec`` carries the question's text
    (claunch-trh9f.8). The text is sent once, by ``flow_asks``; the message
    points there. It carries the text when any session asked cannot read it
    by id (:func:`reads_by_id`), or when nobody asked names a session."""
    sessions = [str(e.get("session") or "") for e in rec.get("asked") or []]
    if not any(sessions):
        return True
    return not all(s and reads_by_id(s, harness_fn=harness_fn) for s in sessions)


def question_text(rec: Dict[str, Any], *, workflow: str, sender: str, cwd: str,
                  scope: str, with_prompt: bool = True) -> str:
    """The message a responder receives: the question, the answers, the tool.

    With ``with_prompt`` false the question's text is left out and the
    message says where it is read once: ``flow_asks`` (the MCP tool), or the
    run's ``claunch cflow2 status --json`` for a session whose MCP process is
    down. The head line, the ask id, why it opened, the answers and the
    answer tool stay (claunch-trh9f.8)."""
    opts = "\n".join(f"  - {o['name']}: {o.get('description') or ''}".rstrip()
                     for o in runtime._ask_choices(rec))
    if with_prompt:
        body = [str(rec.get("prompt") or "").strip()]
    else:
        body = [
            f"Question {rec['id']!r}: read its text with the claunch 'flow_asks' tool (its "
            f"'prompt' field) -- it is sent there once and not repeated here.",
            f"Without the claunch MCP tools: 'claunch cflow2 status --scope {scope} --json' "
            f"in {cwd} (asks[] with ask {rec['id']!r}, field prompt).",
        ]
    lines = [
        f"{sender} needs a decision on cflow2 workflow {workflow!r}, task "
        f"{rec.get('label') or rec.get('node')!r}.",
        "",
        *body,
        "",
        *because_lines(rec),
        *handed_lines(rec),
        "Answer with one of:",
        opts,
        "  - abstain: you have no basis to decide -- passes it further up",
        "",
        f"Record it with the claunch 'flow_answer' tool: {{ask_id: {rec['id']!r}, "
        f"decision: <one of the above>, reason: <why>}}. Judge it yourself -- you were "
        f"asked because {sender} does not get to decide this one. (Run: {cwd}, scope "
        f"{scope}.)",
    ]
    if rec.get("deadline"):
        lines.append(f"If you do not answer within {float(rec.get('timeout') or 0):g}s, it "
                     f"moves on without you.")
        lines.extend(_deadline_care_lines(rec))
    allow = (rec.get("delegate") or {}).get("allow") or []
    if allow:
        # Shown on purpose (user decision, thread th-ea5c7c): a delegated
        # answerer that sees the bound answers inside it, and a pick outside
        # it would be a mistake rather than a judgement.
        lines.append("")
        lines.append("This ask is delegated to you with a limit: you may answer "
                     + ", ".join(repr(a) for a in allow)
                     + ". The other options are shown so you can judge the question, but "
                       "picking one is recorded as your abstention and the question goes to "
                       "a person. 'abstain' and 'reframe' are always yours.")
    return "\n".join(lines)


def handed_lines(rec: Dict[str, Any]) -> List[str]:
    """How a question a person handed to the parent got there (claunch-17ytf,
    review m-4bb40680 item 2): that a person handed it over, and why it had
    fallen to that person -- no group could be asked, or one ran out its
    time. Nothing for a question routed the usual way."""
    tp = rec.get("to_parent") or {}
    if not tp.get("pending"):
        return []
    fell = tp.get("fell") or {}
    kind = {"timeout": "a responder group ran out its time",
            "no-candidate": "no responder could be asked"}.get(
        str(fell.get("kind") or ""), "it fell to a person")
    line = (f"Handed to you by {tp.get('by') or 'a person'} with 'to-parent': the question "
            f"had fallen to a person because {kind} ({fell.get('detail') or 'no detail'}).")
    if tp.get("reason"):
        line += f" Their note: {tp['reason']}"
    return [line, "If you abstain or do not answer, it goes back to that person.", ""]


def _deadline_care_lines(rec: Dict[str, Any]) -> List[str]:
    """What the responder is told about the deadline's care (claunch-yfgz4):
    the reminder it will get and the extension it may ask for. Nothing when
    the step declares neither."""
    out: List[str] = []
    if rec.get("remind_before"):
        out.append(f"You will get one reminder when {float(rec['remind_before']):g}s are left.")
    ext = rec.get("extend") or {}
    if ext:
        out.append(f"Need more time? Ask with the claunch 'flow_ask_extend' tool: {{ask_id: "
                   f"{rec['id']!r}, reason: <what you are still checking>}} -- up to "
                   f"{float(ext.get('seconds') or 0):g}s each, {int(ext.get('max') or 0)} "
                   f"time(s).")
    return out


def reminder_text(item: Dict[str, Any], *, sender: str) -> str:
    """The reminder a responder gets as its deadline nears (claunch-yfgz4):
    which question, how long is left, how to answer, how to ask for time."""
    opts = "|".join(item.get("options") or []) or "<option>"
    lines = [
        f"cflow2 reminder from {sender}: the question I sent you ({item.get('ask')}, "
        f"{item.get('workflow')}/{item.get('label') or item.get('node')}) closes in about "
        f"{max(0, int(float(item.get('remaining') or 0)))}s. When it closes it moves on "
        f"without you.",
        f"Answer with the claunch 'flow_answer' tool: {{ask_id: {item.get('ask')!r}, "
        f"decision: <{opts}|abstain>, reason: <why>}}.",
    ]
    ext = item.get("extend") or {}
    if ext and int(ext.get("left") or 0) > 0:
        lines.append(f"If you need more time, ask with 'flow_ask_extend': {{ask_id: "
                     f"{item.get('ask')!r}, reason: <what you are still checking>}} -- up to "
                     f"{float(ext.get('seconds') or 0):g}s, {int(ext['left'])} request(s) left.")
    elif ext:
        lines.append("No extension is left on this question; answer or abstain.")
    return "\n".join(lines)


def default_remind(item: Dict[str, Any], *, sender: str) -> Optional[str]:
    """Post a deadline reminder to ``item['pending']`` through the mesh
    (claunch-yfgz4). A ``say``, because it asks the responder to act."""
    from .. import daemon_client
    from ..cflow import responders

    to = [e.get("handle") for e in item.get("pending") or [] if e.get("handle")]
    if not to or not item.get("mesh"):
        return None
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        return f"the claunch {daemon_client.unreachable_reason(why)}, so nobody was reminded"
    try:
        client.post(f"/api/mesh/{item['mesh']}/messages",
                    {"from": sender, "to": to, "body": reminder_text(item, sender=sender),
                     "type": "say",
                     "ref": {"kind": "cflow2.ask.reminder", "id": item.get("ask"),
                             "task": item.get("label") or item.get("node")}},
                    timeout=responders.CALL_TIMEOUT)
    except daemon_client.DaemonClientError as exc:
        return f"the reminder could not be delivered: {exc}"
    return None


def default_deliver(rec: Dict[str, Any], ctx: Dict[str, Any]) -> Optional[str]:
    """Post the question to the responders through the mesh (v1's door:
    ``POST /api/mesh/<mesh>/messages``, type ``decide``). Returns a failure
    reason; best-effort like v1 -- the ask is recorded and answerable either
    way."""
    from .. import daemon_client
    from ..cflow import responders

    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        return f"the claunch {daemon_client.unreachable_reason(why)}, so nobody was notified"
    try:
        client.post(
            f"/api/mesh/{ctx['mesh']}/messages",
            {"from": ctx["sender"], "to": [e.get("handle") for e in rec.get("asked") or []],
             "body": question_text(rec, workflow=ctx.get("workflow") or "",
                                   sender=ctx["sender"], cwd=ctx["cwd"], scope=ctx["scope"],
                                   with_prompt=carries_prompt(rec)),
             "type": "decide",
             "ref": {"kind": "cflow2.ask", "id": rec["id"], "task": rec.get("label")
                     or rec.get("node")}},
            timeout=responders.CALL_TIMEOUT,
        )
    except daemon_client.DaemonClientError as exc:
        return f"the question could not be delivered: {exc}"
    return None


def default_invite(thread_id: str, *, owner: str, guest: str) -> Tuple[bool, Optional[str]]:
    """Make ``guest`` a guest of ``thread_id`` as its owner (``POST
    /api/threads/<id>/guests``). Returns ``(added, why)``: ``why`` is the
    refusal or failure (None on success), ``added`` is false when the session
    already was a guest. A session this daemon does not host is refused with
    404 (``no session ... on this daemon``) -- a thread is one daemon's, and
    its guests are that daemon's sessions (user decision th-885c2d)."""
    from .. import daemon_client
    from ..cflow import responders

    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        return False, f"the claunch {daemon_client.unreachable_reason(why)}"
    if owner:
        # The invite is the thread owner's (claunch-ra1vt): the daemon judges
        # an actor by its header before a body ``session``, so a routing that
        # runs in another session's process -- a parent driving its child's
        # run -- would otherwise be written as that session and refused.
        from ..daemon import actors

        client.actor = actors.header_value(actors.AGENT, owner)
    try:
        res = client.post(f"/api/threads/{thread_id}/guests",
                          {"session": owner, "guest": guest},
                          timeout=responders.CALL_TIMEOUT)
    except daemon_client.DaemonClientError as exc:
        return False, str(exc)
    if not isinstance(res, dict):
        return True, None
    if res.get("error"):
        return False, str(res["error"])
    return bool(res.get("added", True)), None


#: The door :func:`invite_asked` goes through; tests replace it.
INVITE_FN: InviteFn = default_invite


def invite_asked(rec: Dict[str, Any], *, owner: str, cwd: Optional[str],
                 scope: Optional[str], invite_fn: Optional[InviteFn] = None) -> List[Dict[str, Any]]:
    """``ask.invite`` (claunch-kvh4l): the sessions this routing asked become
    guests of the ask's thread now -- when the question reaches them, not
    after they answered -- so the one who will answer can discuss it in that
    thread first. Called on every routing, so a responder that takes the
    question over after an abstention or a timeout is invited too; one that
    already is a guest comes back ``added: false`` and nothing changes. A
    member this daemon does not host is not invited (it cannot be a guest,
    th-885c2d); it answers through the board and ``answer`` alone. Each
    outcome is journaled (``ask_invited`` / ``ask_invite_failed``); a failure
    never stops the question."""
    thread = rec.get("invite")
    if not thread:
        return []
    out: List[Dict[str, Any]] = []
    for e in rec.get("asked") or []:
        guest = str(e.get("session") or "")
        if not guest or guest == owner:
            continue
        # A member this daemon does not host is never asked (responders.answerable
        # needs ``local``), so every row here is a hosted session (th-885c2d).
        added, why = (invite_fn or INVITE_FN)(thread, owner=owner, guest=guest)
        row = {"ask": rec["id"], "node": rec.get("node"), "thread": thread, "guest": guest,
               "handle": e.get("handle")}
        if why:
            row["reason"] = why
            runtime.note("ask_invite_failed", cwd=cwd, scope=scope, **row)
        else:
            row["added"] = added
            runtime.note("ask_invited", cwd=cwd, scope=scope, **row)
        out.append(row)
    return out


def _closed_notice(item: Dict[str, Any], *, sender: str, to: List[str]) -> Optional[str]:
    """An ``fyi`` that a question is closed without a person's answer (it
    timed out to the next group, its task was cancelled, another responder
    answered, or the whole group abstained)."""
    from .. import daemon_client
    from ..cflow import responders

    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        return f"the claunch {daemon_client.unreachable_reason(why)}, so nobody was told"
    body = (f"cflow2: the question I sent you ({item.get('ask')}, {item.get('workflow')}/"
            f"{item.get('label') or item.get('node')}) is closed: {item.get('decision')}. "
            f"There is nothing left to decide here; do not answer it.")
    try:
        client.post(f"/api/mesh/{item['mesh']}/messages",
                    {"from": sender, "to": to, "body": body, "type": "fyi",
                     "ref": {"kind": "cflow2.ask.withdrawn", "id": item.get("ask"),
                             "task": item.get("label") or item.get("node")}},
                    timeout=responders.CALL_TIMEOUT)
    except daemon_client.DaemonClientError as exc:
        return f"the withdrawal could not be delivered: {exc}"
    return None


def default_nudge(session: str, message: str, cwd: str) -> Any:
    from ..cflow import responders

    return responders.nudge(session, message, cwd=cwd)


def default_withdraw(answered: Dict[str, Any], *, sender: str) -> Optional[str]:
    """Tell the responders in ``answered['pending']`` the question is closed
    (answered, timed out to the next group, cancelled, or everyone of the
    group abstained); ``decision`` says which."""
    from ..cflow import responders

    to = [e.get("handle") for e in answered.get("pending") or [] if e.get("handle")]
    if not to or not answered.get("mesh"):
        return None
    if answered.get("reason_kind") == "closed":
        return _closed_notice(answered, sender=sender, to=to)
    return responders.withdraw(
        {"id": answered.get("ask"), "step": answered.get("label") or answered.get("node")},
        mesh=str(answered["mesh"]), sender=sender, workflow=str(answered.get("workflow") or ""),
        to=to, decision=str(answered.get("decision")))


# -- routing -------------------------------------------------------------------


def _session_of(scope: str) -> str:
    return "" if scope in ("", store_mod.DEFAULT_SCOPE) else store_mod.session_of(scope)


def _driver(st: RunStore, state: Optional[Dict[str, Any]] = None) -> str:
    """The session a run's asks speak for: the driver recorded at start
    (never the scope a caller named -- a scope can be any slot)."""
    try:
        state = state if state is not None else st.load_state()
    except store_mod.StoreError:
        return ""
    return runtime.driver_of(state)


#: Roles whose group gets the question as one member, not all of them. A
#: review is one reviewer's work (role-reviewer: "one reviewer per artifact"),
#: and a group of every reviewer in the mesh put eight ``decide`` messages and
#: seven withdrawals into eight terminals for one answer (claunch-v0h29.1).
SINGLE_RESPONDER_ROLES = frozenset({"reviewer"})


def _asks_one(cand: Any) -> bool:
    return str(cand.role).lower() in SINGLE_RESPONDER_ROLES


#: ``(session) -> True|False|None`` -- whether a session can still answer an
#: ask. ``True``: running, waiting or held (a delivery wakes a held session).
#: ``False``: the daemon holds no such session, or it exited with no hold --
#: nothing there can answer. ``None``: it could not be told, and this pass then
#: says nothing about it. Only the daemon holds the sessions, so only the
#: daemon passes one; a caller without it behaves exactly as before
#: (claunch-m5frn).
AliveFn = Callable[[str], Optional[bool]]


def default_alive(session: str) -> Optional[bool]:
    """The daemon's reading of ``session`` for a person's ``to-parent``
    (claunch-17ytf), through its API (``GET /api/sessions/<name>``), so the
    CLI outside the daemon reads the same as the web UI inside it: ``False``
    when the daemon holds no such session or it ended without a hold, ``True``
    when it is live or held, ``None`` when the daemon cannot be asked."""
    from .. import daemon_client

    name = str(session or "").strip()
    if not name:
        return None
    try:
        client = daemon_client.connect()
    except Exception:  # noqa: BLE001 - no daemon: unknown, never "gone"
        return None
    if client is None:
        return None
    try:
        info = client.get(f"/api/sessions/{name}")
    except Exception as exc:  # noqa: BLE001 - only "no such session" reads as gone
        return False if getattr(exc, "status", None) == 404 else None
    if not isinstance(info, dict):
        return None
    held = bool(info.get("held_at"))
    ended = str(info.get("status") or "") in ("exited", "archived")
    return False if ended and not held else True


def _alive(alive_fn: Optional[AliveFn], session: str) -> Optional[bool]:
    """``alive_fn``'s answer for one session; anything unclear is ``None``."""
    name = str(session or "").strip()
    if alive_fn is None or not name:
        return None
    try:
        return alive_fn(name)
    except Exception:  # noqa: BLE001 - a roster read that fails decides nothing
        return None


def _is_owner(cand: Dict[str, Any]) -> bool:
    """A ``{owner: true}`` candidate (claunch-fnu6g E, D7): the recorded owner
    of the run's own worktree, not a role on the roster.

    The owner is resolved from ``daemon.tree_access.tree_of(<run cwd>)`` by
    the caller, because only the daemon's tree records know it. The group is
    skipped when there is no record, when the owner is the run's own driver
    (asking yourself), or when the owner is no longer live -- in each case the
    ask falls through to ``otherwise`` (a person) at once, never after the
    group's deadline."""
    return bool(cand.get("owner"))


def _is_parent(cand: Dict[str, Any]) -> bool:
    """A ``{role: parent}`` candidate: the driver's own parent session
    (``runtime.driver_parent_of``), not a mesh role (claunch-vjp4y.2).

    The parent is a *session relationship*, so the roster cannot resolve it:
    such a candidate never reaches the pool. When the driver has no parent the
    group is skipped with that reason, and the ask falls through to whatever
    comes after it -- a person, under ``otherwise: human``."""
    return str(cand.get("role") or "").strip().lower() == runtime.PARENT_ROLE


def expired_in_run(state: Dict[str, Any], rec: Dict[str, Any]) -> frozenset:
    """Handles that an earlier question of the same node left unanswered at
    its deadline, in this run (claunch-az237.29).

    ``runtime._expire_asks`` records them on the ask it timed out
    (``rec["expired"]``), and closed ask records stay in ``state["asks"]``, so
    this is the run's own memory of who already cost it a deadline. An ask is
    never matched against itself: its own earlier timeout is handled inside
    the ask, by ``rec["passed"]`` moving to the group's next member.
    """
    out = set()
    node = rec.get("node")
    for other in (state.get("asks") or {}).values():
        if other.get("id") == rec.get("id") or other.get("node") != node:
            continue
        out.update(other.get("expired") or ())
    return frozenset(out)


def _tree_owner(cwd: str) -> str:
    """The recorded owner of the linked worktree ``cwd`` stands in, or "".

    Read from the daemon's tree records (``daemon.tree_access``): the owner
    of a ``{owner: true}`` candidate is a declaration the daemon wrote, not a
    fact anyone can infer from a cwd (claunch-fnu6g A, D3). A run in the main
    checkout -- which has no record -- has no owner to ask."""
    if not cwd:
        return ""
    try:
        from ..daemon import tree_access

        rec = tree_access.tree_of(str(cwd))
    except Exception:  # noqa: BLE001 - no daemon module, no record: no owner
        return ""
    return str((rec or {}).get("owner") or "").strip()


def _no_parent_reason(remote_parent: Any = None) -> str:
    from .. import parent_ref

    return parent_ref.no_parent_reason(remote_parent)


def plan_route(rec: Dict[str, Any], pool: Any, *, parent: str = "",
               parent_alive: Optional[bool] = None,
               owner: str = "", owner_alive: Optional[bool] = None,
               driver: str = "",
               expired: frozenset = frozenset(),
               remote_parent: Any = None) -> Dict[str, Any]:
    """Which group of ``rec`` answers, read off one roster (``pool``).

    ``remote_parent`` (a :class:`claude_launcher.parent_ref.ParentRef`, or
    ``None``) is the driver's parent when it is on another host
    (claunch-oyrb6.2). ``parent`` is "" then. The ``{role: parent}`` group is
    skipped with a reason naming that parent and its host -- carrying the
    question to another host is epic claunch-oyrb6 steps 3-4 -- so the ask
    falls to whatever follows (a person, under ``otherwise: human``), never
    to a local session that shares the parent's name.

    ``parent`` is the driving session's parent (``runtime.driver_parent_of``),
    which is what a ``{role: parent}`` candidate names (claunch-vjp4y.2). That
    group is resolved against the session hierarchy, never the roster, and is
    asked directly (:func:`route`): its answer comes back with ``flow_answer``
    like any responder's.

    ``parent_alive`` is what the caller knows about that session
    (:func:`_alive`): ``False`` skips the group now instead of asking a
    session that cannot answer and waiting out its deadline, ``True`` or
    ``None`` ask it as before. The roster says nothing about a parent, so only
    the caller -- the daemon, which holds the sessions -- can tell.

    ``expired`` names the handles :func:`expired_in_run` found: a group that
    holds one of them is skipped whole, because the run already spent a
    deadline on it and asking it again spends another (the user decision of
    claunch-az237.29: the group, not just the handle, is what moves on).

    ``owner``/``owner_alive`` are a ``{owner: true}`` candidate's resolution
    (claunch-fnu6g E, D7): ``owner`` is read from the tree record by the
    caller (:func:`_tree_owner`), ``owner_alive`` is :func:`_alive`'s answer
    for it. The group is asked directly, like the parent, and skipped at once
    -- no deadline spent -- when there is no owner, the owner is ``driver``
    itself, or the owner has exited. Whatever follows then answers: the
    person, under ``otherwise: human``."""
    from ..cflow import model as v1

    cands = rec.get("from") or []
    group = int(rec.get("group") or 0)
    plan: Dict[str, Any] = {"ask": rec["id"], "from_group": group, "skipped": [],
                            "asked": [], "mesh": getattr(pool, "mesh", "")}
    if getattr(pool, "unreadable", False) and group < len(cands) \
            and int(rec.get("deferrals") or 0) < runtime.MAX_ROSTER_DEFERRALS:
        plan["defer"] = getattr(pool, "problem", "") or "the mesh roster could not be read"
        return plan
    if runtime._to_parent_pending(rec):
        # A person handed the question to the driver's parent (claunch-17ytf):
        # only the parent is asked, directly, and the ``from`` groups stay
        # spent. A parent that is gone (or none) falls back to the person at
        # once -- ``ask_apply_route`` takes the empty plan to ``_ask_fall``.
        plan["group"] = group
        cand = f"{runtime.PARENT_ROLE} (handed over by a person)"
        if not parent:
            plan["skipped"].append({"group": group, "candidate": cand,
                                    "reason": "the driving session has no parent session"})
        elif parent_alive is False:
            plan["skipped"].append({"group": group, "candidate": cand,
                                    "reason": f"the parent session {parent!r} has exited"})
        else:
            plan["asked"] = [{"session": parent, "handle": parent}]
            plan["direct"] = "parent"
        return plan
    passed = rec.get("passed") or {}
    while group < len(cands):
        c = cands[group]
        if _is_owner(c):
            if not owner:
                plan["skipped"].append({
                    "group": group, "candidate": "owner (the run's worktree record)",
                    "reason": "the run's checkout has no recorded owner -- a person answers"})
            elif driver and owner == driver:
                plan["skipped"].append({
                    "group": group, "candidate": "owner (the run's worktree record)",
                    "reason": (f"the tree's recorded owner {owner!r} is this run's own driver "
                               f"-- a run does not ask itself (D7); a person answers")})
            elif owner_alive is False:
                plan["skipped"].append({
                    "group": group, "candidate": "owner (the run's worktree record)",
                    "reason": (f"the tree's recorded owner {owner!r} is not live (held or "
                               f"exited) -- nothing there to decide now (D3 keeps the record; "
                               f"a person takes the tree over, or the run asks again once the "
                               f"owner is back)")})
            else:
                plan["asked"] = [{"session": owner, "handle": owner}]
                # Asked directly, like the parent: the owner is a session the
                # tree record names, not necessarily a roster member this run
                # is wired to, so the question is typed into its terminal.
                plan["direct"] = "owner"
                break
            group += 1
            continue
        if _is_parent(c):
            if parent and parent_alive is False:
                plan["skipped"].append({
                    "group": group,
                    "candidate": f"{runtime.PARENT_ROLE} (driver's parent)",
                    "reason": f"the parent session {parent!r} has exited -- nothing there to "
                              f"ask (a person may put the question back with 'retry' once it "
                              f"is back)"})
                group += 1
                continue
            if parent:
                plan["asked"] = [{"session": parent, "handle": parent}]
                # Not ``single``: that flag also decides how the group moves
                # on when its member abstains (``runtime._ask_escalate`` asks
                # the next *member* of a single group), and the parent has no
                # next member -- a spent parent group goes to the group after
                # it, or to a person.
                plan["direct"] = "parent"
                break
            plan["skipped"].append({"group": group,
                                    "candidate": f"{runtime.PARENT_ROLE} (driver's parent)",
                                    "reason": _no_parent_reason(remote_parent)})
            group += 1
            continue
        cand = v1.Candidate(role=c["role"], scope=c.get("scope") or v1.SCOPE_ANY,
                            connect=bool(c.get("connect")))
        one = _asks_one(cand)
        gone = sorted({m.handle for m in pool.eligible(cand) if m.handle in expired})
        if gone:
            plan["skipped"].append({
                "group": group, "candidate": cand.describe(),
                "reason": (f"{', '.join(gone)} ran out its deadline earlier in this "
                           f"run, so this group is not asked again in it")})
            group += 1
            continue
        tried = frozenset(passed.get("handles") or ()) if passed.get("group") == group \
            else frozenset()
        found, reason = pool.match(cand, autowire=True, one=one, exclude=tried)
        if found:
            plan["asked"] = [m.to_dict() for m in found]
            plan["single"] = one
            break
        plan["skipped"].append({"group": group, "candidate": cand.describe(),
                                "reason": reason or "nobody matched"})
        group += 1
    plan["group"] = group
    if not plan["asked"] and getattr(pool, "problem", ""):
        # Every group ran out because the roster gave no pool at all (several
        # meshes and none named, no membership, no daemon) -- not because
        # nobody holds the role. An ask declaring ``on_unroutable`` finishes
        # with that outcome instead of its ``otherwise`` (claunch-5itbf).
        plan["unroutable"] = str(pool.problem)
        if getattr(pool, "ambiguous", ()):
            plan["meshes"] = list(pool.ambiguous)
    if getattr(pool, "wired", None):
        plan["wired"] = list(pool.wired)
    return plan


def who_answers(node_ref: str, *, role: str = "", cwd: Optional[str] = None,
                scope: Optional[str] = None, mesh: str = "",
                pool_fn: Optional[PoolFn] = None) -> Dict[str, Any]:
    """Who task ``node_ref``'s ``ask`` would go to right now, one entry per
    ``from`` group (read-only) -- v1's :func:`..cflow.engine.who_answers` for
    a v2 run (claunch-3va8h).

    A step reads it *before* the question is opened: a worker that finds no
    reviewer spawns its own before ``peer-review`` routes. So every group is
    reported, not only the first that answers, and ``role`` keeps only the
    groups naming that role ("is there a *reviewer*" must not be answered yes
    by the leader group below it). Nothing is wired: a ``connect: true`` group
    lists the answerable members it would wire when the question opens.

    The roster is read in ``mesh`` when given, else in the run's own mesh
    (``state.mesh``) -- the one its asks are routed in.
    """
    from ..cflow import model as v1

    st = RunStore(cwd, scope)
    if not st.exists():
        raise runtime.FlowError(f"no cflow2 run here for scope {st.scope!r}")
    snap = runtime.Run.load(st)
    node = snap.chart.by_label(node_ref)
    if node is None:
        raise runtime.FlowError(f"workflow {snap.chart.name!r} has no node {node_ref!r}")
    spec = runtime._ask_spec(node) if node.get("ask") else {"from": []}
    if not spec["from"]:
        raise runtime.FlowError(
            f"node {node_ref!r} asks nobody -- it declares no 'ask' with 'from' groups")
    mesh = str(mesh or "").strip() or runtime.mesh_of(snap.state)
    pool = (pool_fn or default_pool)(session=_driver(st, snap.state), mesh=mesh,
                                     cwd=str(st.cwd))
    wanted = role.strip().lower()
    parent = runtime.driver_parent_of(snap.state)
    driver = _driver(st, snap.state)
    owner = _tree_owner(str(st.cwd))
    groups = []
    for c in spec["from"]:
        if wanted and c["role"] != wanted:
            continue
        if _is_owner(c):
            # Liveness is the daemon's reading (``plan_route``'s
            # ``owner_alive``); this read-only view has none, so it names the
            # owner the record holds and says why that one would not be asked.
            entry = {"candidate": "owner (the run's worktree record)",
                     "asks": [owner] if owner and owner != driver else [], "relations": {}}
            if not owner:
                entry["reason"] = "the run's checkout has no recorded owner"
            elif owner == driver:
                entry["reason"] = (f"the tree's recorded owner {owner!r} is this run's own "
                                   f"driver -- a person answers")
            groups.append(entry)
            continue
        if _is_parent(c):
            entry = {"candidate": f"{runtime.PARENT_ROLE} (driver's parent)",
                     "asks": [parent] if parent else [], "relations": {}}
            if not parent:
                entry["reason"] = _no_parent_reason(
                    runtime.driver_parent_ref(snap.state))
            groups.append(entry)
            continue
        cand = v1.Candidate(role=c["role"], scope=c["scope"] or v1.SCOPE_ANY,
                            connect=c["connect"])
        one = _asks_one(cand)
        _, reason = pool.match(cand, one=one)
        named = pool.eligible(cand)
        would = [m for m in named
                 if m.answerable and (m.handle in pool.reachable or cand.connect)]
        if one and would:
            would = [pool.pick_one(would)]
        answerable = [m for m in named if m.answerable]
        orphan_of = getattr(pool, "orphan_of", None) or {}
        entry = {
            "candidate": cand.describe(),
            "asks": [m.handle for m in would],
            "relations": {m.handle: pool.relation(m.handle) for m in answerable},
            # the session name behind each handle: a handle is unique only in
            # its mesh, and what a step hands on (thread_invite) takes a name
            "sessions": {m.handle: m.session for m in answerable},
            # an orphan's lost spawner, so a person deciding whether to use it
            # sees that its parent has left (claunch-7yo1g)
            "orphans": {m.handle: orphan_of.get(m.handle) or ""
                        for m in answerable if m.handle in (pool.orphans or ())},
        }
        if reason and not entry["asks"]:
            entry["reason"] = reason
        groups.append(entry)
    return {
        "node": node.label or node.id, "role": wanted, "me": pool.me, "mesh": pool.mesh,
        "groups": groups, "resolves": any(g["asks"] for g in groups),
        "first": _first_responder(groups),
        "unreadable": bool(getattr(pool, "unreadable", False)),
        "problem": getattr(pool, "problem", ""),
        "ambiguous": list(getattr(pool, "ambiguous", ()) or ()),
    }


def _first_responder(groups: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The member the ask would go to first: the first handle of the first
    group that reaches anyone, with its relation, session and orphan mark --
    or None when no group does. Groups are a preference order, so this is
    who a step is about to rely on (claunch-7yo1g: a worker asks a person
    before it relies on a sibling's or an ancestor's reviewer)."""
    for g in groups:
        if not g.get("asks"):
            continue
        handle = g["asks"][0]
        orphans = g.get("orphans") or {}
        return {
            "handle": handle,
            "session": (g.get("sessions") or {}).get(handle) or "",
            "relation": (g.get("relations") or {}).get(handle) or "",
            "orphan": handle in orphans,
            "orphan_of": orphans.get(handle) or "",
            "candidate": g.get("candidate") or "",
        }
    return None


def route(*, cwd: Optional[str] = None, scope: Optional[str] = None,
          now: Optional[float] = None, pool_fn: Optional[PoolFn] = None,
          deliver_fn: Optional[DeliverFn] = None,
          nudge_fn: Optional[NudgeFn] = None,
          invite_fn: Optional[InviteFn] = None,
          alive_fn: Optional[AliveFn] = None,
          owner_alive_fn: Optional[AliveFn] = None) -> List[Dict[str, Any]]:
    """Route every ask waiting for its next group, and invite the sessions it
    asked into the ask's thread when it declares one (``ask.invite``).
    Returns the routed plans.

    ``alive_fn`` (:data:`AliveFn`) is the daemon's reading of the sessions: a
    parent group whose session can no longer answer is skipped now instead of
    being asked into a deadline (claunch-m5frn). ``owner_alive_fn`` is the
    stricter reading a ``{owner: true}`` group uses: a held owner is skipped
    to the person at once (D7), because a held session is not one the question
    is meant to wait 300 s for. Without it the owner uses ``alive_fn``."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return []
    snap = runtime.Run.load(st, now)
    if snap.status not in runtime.LIVE_STATUSES:
        return []
    if "storage-recovery" in runtime._halted(snap):
        return []
    todo = runtime.asks_to_route(snap)
    if not todo:
        return []
    session = _driver(st, snap.state)
    parent = runtime.driver_parent_of(snap.state)
    mesh = str(todo[0].get("mesh") or "") or runtime.mesh_of(snap.state)
    pool = (pool_fn or default_pool)(session=session, mesh=mesh, cwd=str(st.cwd))
    parent_alive = _alive(alive_fn, parent)
    owner = _tree_owner(str(st.cwd))
    owner_alive = _alive(owner_alive_fn or alive_fn, owner)
    remote_parent = None if parent else runtime.driver_parent_ref(snap.state)
    plans = [plan_route(rec, pool, parent=parent, parent_alive=parent_alive,
                        owner=owner, owner_alive=owner_alive, driver=session,
                        expired=expired_in_run(snap.state, rec),
                        remote_parent=remote_parent) for rec in todo]
    routed = runtime.ask_apply_route(plans, cwd=cwd, scope=scope, now=now)
    deliver = deliver_fn or default_deliver
    failures = []
    for plan in routed:
        rec = plan["record"]
        sessions = [e.get("session") for e in rec.get("asked") or [] if e.get("session")]
        _index_write(rec["id"], str(st.cwd), st.scope, sessions)
        ctx = {"mesh": rec.get("mesh") or plan.get("mesh") or "",
               "sender": getattr(pool, "me", "") or session, "workflow": plan.get("workflow"),
               "cwd": str(st.cwd), "scope": st.scope}
        if plan.get("direct"):
            # The parent -- or the tree's owner (``{owner: true}``) -- is a
            # session, not a roster member: there is no mesh channel to post
            # a ``decide`` message into, so the question is typed into its
            # terminal. Its answer comes back through ``flow_answer`` like any
            # responder's (the index above names it).
            text = question_text(rec, workflow=ctx["workflow"] or "", sender=ctx["sender"],
                                 cwd=ctx["cwd"], scope=ctx["scope"],
                                 with_prompt=carries_prompt(rec))
            target = str((rec.get("asked") or [{}])[0].get("session") or "")
            try:
                (nudge_fn or default_nudge)(target, text, str(st.cwd))
            except Exception as exc:  # noqa: BLE001 - recorded, the ask stands
                why = f"the question could not be delivered to {target!r}: {exc}"
            else:
                why = None
        else:
            why = deliver(rec, ctx)
        if why:
            failures.append((rec, why))
        invite_asked(rec, owner=session, cwd=cwd, scope=scope, invite_fn=invite_fn)
    for rec, why in failures:
        runtime.note("ask_undelivered", cwd=cwd, scope=scope, ask=rec["id"],
                     node=rec.get("node"), reason=why)
    return routed


def drop_gone_responders(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                         now: Optional[float] = None,
                         alive_fn: Optional[AliveFn] = None) -> bool:
    """Escalate every asked group whose sessions can no longer answer.

    An ask waits on its responders until ``deadline`` and only then tries the
    next group (``runtime._expire_asks``). A responder that *exited* cannot
    answer at any point before it, so the wait is the whole deadline for
    nothing -- the case that left a run stopped for half an hour behind a
    parent session that had died (claunch-m5frn). This is the reading
    :func:`plan_route` makes before it asks, taken again for a group that is
    already asked, on the daemon's pass.

    Only a group where *every* asked session reads ``False`` is dropped: one
    that can still answer keeps the question, and a session whose state could
    not be read (``None``) is not treated as gone. Returns whether anything
    moved (the caller routes next)."""
    if alive_fn is None:
        return False
    st = RunStore(cwd, scope)
    if not st.exists():
        return False
    moved = False

    def op(r: runtime.Run) -> None:
        nonlocal moved
        if r.status not in runtime.LIVE_STATUSES or store_mod.recovery_held(r.state):
            return
        for rec in list((r.state.get("asks") or {}).values()):
            if rec.get("status") != "open" or rec.get("resolution") != runtime.RES_ASKED:
                continue
            asked = [e for e in rec.get("asked") or [] if e.get("session")]
            if not asked:
                continue
            states = [_alive(alive_fn, str(e.get("session"))) for e in asked]
            if any(s is not False for s in states):
                continue
            who = ", ".join(str(e.get("session")) for e in asked)
            runtime._ask_escalate(
                r, rec, f"{who} exited before answering; nothing there to wait for")
            moved = True

    runtime._mutate(cwd, scope, now, op)
    return moved


def tick(*, cwd: Optional[str] = None, scope: Optional[str] = None,
         now: Optional[float] = None, pool_fn: Optional[PoolFn] = None,
         deliver_fn: Optional[DeliverFn] = None,
         alive_fn: Optional[AliveFn] = None,
         owner_alive_fn: Optional[AliveFn] = None) -> List[str]:
    """Expire asks past their deadline and route the ones that need a group.

    Returns notices for the run's own session: asks that fell to a person or
    to the driver since the last look (each said once). ``alive_fn`` makes a
    group whose responders have all exited move on now rather than at its
    deadline, and keeps such a session from being asked at all
    (claunch-m5frn)."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return []
    runtime.status(cwd=cwd, scope=scope, now=now, tick=True)  # applies ask timeouts
    drop_gone_responders(cwd=cwd, scope=scope, now=now, alive_fn=alive_fn)
    route(cwd=cwd, scope=scope, now=now, pool_fn=pool_fn, deliver_fn=deliver_fn,
          alive_fn=alive_fn, owner_alive_fn=owner_alive_fn)
    return _fell_notices(cwd, scope, now)


def _fell_notices(cwd: Optional[str], scope: Optional[str],
                  now: Optional[float]) -> List[str]:
    out: List[str] = []

    def op(r: runtime.Run) -> None:
        for rec in (r.state.get("asks") or {}).values():
            if rec.get("status") != "open" or rec.get("notified") == rec.get("resolution"):
                continue
            if rec.get("resolution") not in (runtime.RES_HUMAN, runtime.RES_SELF):
                continue
            rec["notified"] = rec["resolution"]
            if not rec.get("from"):
                continue  # never routed: the driver saw it in its own status
            out.append(NUDGE_FELL.format(how=runtime._ask_how(rec["instance"], rec)))

    runtime._mutate(cwd, scope, now, op)
    return out


def needs_routing(cwd: Optional[str] = None, scope: Optional[str] = None,
                  now: Optional[float] = None) -> bool:
    st = RunStore(cwd, scope)
    if not st.exists():
        return False
    try:
        snap = runtime.Run.load(st, now)
    except store_mod.StoreError:
        return False
    return snap.status in runtime.LIVE_STATUSES and bool(runtime.asks_to_route(snap))


# -- answering -----------------------------------------------------------------


def answer_by_id(ask_id: str, decision: str, reason: Optional[str] = None, *,
                 by_session: str, now: Optional[float] = None,
                 pool_fn: Optional[PoolFn] = None, deliver_fn: Optional[DeliverFn] = None,
                 nudge_fn: Optional[NudgeFn] = None) -> Dict[str, Any]:
    """``flow_answer``: answer an ask by id, wherever its run lives."""
    entry = _index_read(ask_id)
    if not entry or by_session not in (entry.get("sessions") or []):
        raise runtime.FlowError(
            f"no open request {ask_id!r} is waiting on you -- it was answered, it moved past "
            f"you, or its run left the task. Call flow_asks for what is actually open")
    cwd, scope = entry["cwd"], entry["scope"]
    receipt = runtime.answer(ask_id, decision, reason, by_session=by_session, cwd=cwd,
                             scope=scope, now=now)
    if receipt.get("decision") == runtime.ASK_ABSTAIN:
        if not receipt.get("moved"):
            return receipt  # the rest of the group still has it
        # the next group is asked now rather than on the clock's next tick
        route(cwd=cwd, scope=scope, now=now, pool_fn=pool_fn, deliver_fn=deliver_fn)
    else:
        _index_drop(ask_id)
    driver = _driver(RunStore(cwd, scope)) or scope
    # The answer is committed above; waking the driver is best-effort and must
    # not turn that receipt into an error (claunch-pxir7.3).
    try:
        woken = (nudge_fn or default_nudge)(driver, NUDGE_ANSWERED, cwd)
    except Exception:
        woken = None
    receipt["nudged"] = woken or None
    return receipt


def extend_by_id(ask_id: str, reason: Optional[str], seconds: Optional[float] = None, *,
                 by_session: str, now: Optional[float] = None) -> Dict[str, Any]:
    """``flow_ask_extend``: a responder asks for more time on an ask by id,
    wherever its run lives (claunch-yfgz4). The bounds and the checks are
    :func:`.runtime.extend_ask`'s."""
    entry = _index_read(ask_id)
    if not entry or by_session not in (entry.get("sessions") or []):
        raise runtime.FlowError(
            f"no open request {ask_id!r} is waiting on you -- it was answered, it moved past "
            f"you, or its run left the task. Call flow_asks for what is actually open")
    return runtime.extend_ask(ask_id, reason, seconds, by_session=by_session,
                              cwd=entry["cwd"], scope=entry["scope"], now=now)


def pending_for(session: str) -> List[Dict[str, Any]]:
    """Open asks addressed to ``session`` on this machine (index + state)."""
    out: List[Dict[str, Any]] = []
    session = str(session or "").strip()
    if not session:
        return out
    try:
        files = sorted(index_dir().glob(f"{ID_PREFIX}*.json"))
    except OSError:
        return out
    for path in files:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if session not in (entry.get("sessions") or []):
            continue
        try:
            st = RunStore(entry["cwd"], entry["scope"])
            state = st.load_state()
        except (store_mod.StoreError, KeyError, OSError):
            _index_drop(path.stem)
            continue
        rec = (state.get("asks") or {}).get(entry.get("ask"))
        if not rec or rec.get("status") != "open" or rec.get("resolution") != runtime.RES_ASKED \
                or not any(e.get("session") == session for e in rec.get("asked") or []):
            if not rec or rec.get("status") != "open":
                _index_drop(path.stem)
            continue
        out.append({
            "ask_id": rec["id"], "kind": rec.get("kind"), "prompt": rec.get("prompt"),
            "because": rec.get("because"),
            "options": [o["name"] for o in runtime._ask_choices(rec)] + [runtime.ASK_ABSTAIN],
            "delegate": rec.get("delegate"),
            "deadline": rec.get("deadline"), "workflow": state.get("workflow"),
            # How many extensions this responder may still ask for
            # (flow_ask_extend, claunch-yfgz4); absent when the step allows none.
            **({"extensions_left": int((rec.get("extend") or {}).get("max") or 0)
                - int(rec.get("extensions") or 0),
                "extend_seconds": float((rec.get("extend") or {}).get("seconds") or 0)}
               if rec.get("extend") else {}),
            "task": rec.get("label") or rec.get("node"),
            "from_session": runtime.driver_of(state) or entry["scope"],
            "cwd": entry["cwd"],
        })
    return out


def run_is_passive(st: RunStore) -> bool:
    """Whether the run in this slot leaves its driver nothing to do
    (:func:`.ir.chart_is_passive` on its snapshot). Every nudge typed after
    a person's command tells the driver to call flow_status; a passive
    run's driver (a pi job session, gds-job-v2) has nothing to move -- its
    only choice is the quiet give-up door (claunch-cb3kh), which it takes
    from its tool guidance -- so the line would only spend a turn
    (gds6-676x.7, claunch-l0pak). An unreadable
    snapshot is not passive: the nudge goes out as before."""
    from . import ir

    try:
        return ir.chart_is_passive(st.load_chart())
    except Exception:  # noqa: BLE001
        return False


def nudge_driver(message: str, *, cwd: Optional[str] = None,
                 scope: Optional[str] = None,
                 nudge_fn: Optional[NudgeFn] = None) -> Any:
    """Type ``message`` into the session driving the run at (cwd, scope):
    a person's command changed the run and the driver should read it now
    (claunch-2xyjw). A held driver is woken for it (``/deliver``). Best
    effort: the change is recorded either way; returns the targets that
    accepted it, or None."""
    try:
        st = RunStore(cwd, scope)
        driver = _driver(st) or _session_of(st.scope)
        if not driver:
            return None
        if run_is_passive(st):
            return None
        return (nudge_fn or default_nudge)(driver, message, str(st.cwd)) or None
    except Exception:  # noqa: BLE001
        return None


def human_approve(node: Optional[str] = None, *, decision: Optional[str] = None,
                  decline: bool = False, reason: Optional[str] = None,
                  by: Optional[str] = None, cwd: Optional[str] = None,
                  scope: Optional[str] = None, now: Optional[float] = None,
                  withdraw_fn: Optional[Callable[..., Any]] = None,
                  nudge_fn: Optional[NudgeFn] = None,
                  alive_fn: Optional[AliveFn] = None) -> Dict[str, Any]:
    """A person's answer (CLI, web UI): apply it, tell the responders that
    still had the question that it is closed, wake the run's session.

    ``to-parent`` hands the question to the driver's parent instead
    (claunch-17ytf). A parent the daemon reads as gone is refused here, before
    anything is written: only the daemon knows the sessions, and the runtime
    applies the hand-over under the run lock without asking it."""
    if str(decision or "").strip().casefold() == runtime.ASK_TO_PARENT:
        st0 = RunStore(cwd, scope)
        try:
            parent = runtime.driver_parent_of(st0.load_state())
        except store_mod.StoreError:
            parent = ""
        if parent and _alive(alive_fn or default_alive, parent) is False:
            raise runtime.FlowError(
                f"the driving session's parent {parent!r} has exited, so the question cannot "
                f"be handed to it; answer it here. Nothing was applied")
    payload = runtime.approve(node, decision=decision, decline=decline, reason=reason,
                              caller=runtime.CALLER_USER, by=by, cwd=cwd, scope=scope, now=now)
    answered = payload.get("answered") or {}
    st = RunStore(cwd, scope)
    driver = _driver(st) or _session_of(st.scope)
    if answered.get("pending"):
        sender = driver
        try:
            (withdraw_fn or default_withdraw)(answered, sender=sender)
        except Exception:  # noqa: BLE001 - best effort, the answer is recorded
            pass
    if answered.get("ask"):
        _index_drop(answered["ask"])
    # A retry is not an answer: the question is back with its candidates and
    # the run has not moved on it, so the driver is told that instead
    # (claunch-m5frn).
    picked = str(answered.get("decision") or "").casefold()
    what = ("put an ask of your run back to its candidates" if picked == runtime.ASK_RETRY
            else f"handed an ask of your run to your parent {answered.get('parent')}"
            if picked == runtime.ASK_TO_PARENT
            else f"answered an ask of your run ({answered.get('decision')})")
    try:
        payload["nudged"] = (nudge_fn or default_nudge)(
            driver or _session_of(st.scope),
            f"[cflow2] a person {what}. Call flow_status and continue.", str(st.cwd)) or None
    except Exception:  # noqa: BLE001
        payload["nudged"] = None
    return payload

