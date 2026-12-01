"""Context summaries, stage 3 (claunch-5cijd.3): the sessions as a tree, the
person's touches, the sibling order they give, and the attention stack.

Nothing here reads a transcript. The inputs are the stage 1 and 2 ledger
(:mod:`ctxsum_store`), the session records the manager holds (issue, spawn
parent, the visit and input stamps) and, for labels only, the board.

**Nodes.** A view is a forest of two kinds of node: a session, and a group
of nodes. Node ids are ``s:<session>`` and ``g:<kind>:<ref>``:

- ``g:session:<name>`` -- a session and what was placed under it,
- ``g:issue:<id>`` -- the sessions on an issue's child issues,
- ``g:topic:<n>`` / ``g:user:<n>`` -- a stored group (Jev's, a person's),
- ``g:noissue`` -- the issue view's group of sessions without an issue.

**The unified view** is stored: each session gets one place, once
(``tree_nodes``), by the first rule that applies --

1. *issue*: its issue has a parent issue (dotted ids, as :mod:`plan.joint`
   reads them) -> ``g:issue:<parent issue>``;
2. *spawn*: it has a spawn parent -> ``g:session:<parent>``;
3. *topic*: neither -> Jev is asked ``mine``/``not_mine`` about each stored
   group (:mod:`megathread_route`'s scorer); the best one over the threshold
   takes it, otherwise it starts a group of its own.

A place is never recomputed. A person's move replaces it and wins. When a
view is read, an issue group whose issue is held by a session of the tree is
that session's group, so a parent session and the holders of its issue's
children are one family.

**The spawn and issue views** are computed at each request.

**Reading.** A group with one child is merged into that child (flattening),
and a branch whose latest activity -- a touch, the session records' input
and visit stamps, a session's creation -- is ``ctxsum_tree_prune_after``
seconds old, with no unanswered question, no stack entry and no busy session
in it, is returned as one line (pruning). A branch nothing is known of is
not folded. Both are decided at read time; the ledger keeps everything. A
view also carries ``recent``: its sessions as one flat list, latest first.

**What the ``ctxsum`` setting gates** is the calls that leave the daemon:
the topic rule (Jev) and the group summaries (the ``llm:`` backend). The
issue and spawn rules, the touches and the stack run with the setting off.

**Touches** are the person's: an exchange a person opened, a thread message
or an answer of theirs, a visit or typed input the session record stamps,
and what the screen reports. A group's touch is its latest descendant's;
siblings are ordered by it, latest first -- by the record's own input and
visit stamps where no touch is on file. A node with neither (never touched)
comes after every touched one, newest creation first, and by id, numbers
compared as numbers, where there is no creation time either
(claunch-5cijd.10 R3: the page shows the whole tree in this order and
nothing else).

**The stack** is the places to return to. When the touches move from session
A to session B, A goes on it with the time it was left, a gist and the
questions waiting there. It leaves when the person touches A again, when A
ends, when everything that waited there is settled, when the stack is over
its cap, or by hand -- never by age: an entry with nothing open waiting that
was left more than :data:`STACK_STALE_AFTER` ago is only listed last. Touches
older than the ledger's first stack pass (``stack_since``) are history: they
set the focus and put nothing on the stack.

The page stopped showing the stack in claunch-5cijd.10 (R3, the person's
「사용한 순서로 최상단에 배열」): the stack, the focus and the stack's place
marks are no longer in any API answer, and ``/api/ctxsum/stack`` and
``/api/ctxsum/stack/remove`` are not routed. The ledger keeps them and the
pass keeps them up to date (:meth:`Tree.advance_stack`); nothing reads them.

**Group summaries** (``bundle_summaries``) are what a group's children have
in common, written by the daemon's ``llm:`` backend under the ``ctxsum``
feature. The unified view's are refreshed by the pass when a child's summary
changed; the other views' are written on request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

from aiohttp import web

from .. import store
from ..plan.joint import issue_parent
from . import briefing, ctxsum_events, ctxsum_store, jev
from .session import STATUS_BUSY, STATUS_EXITED

log = logging.getLogger(__name__)

FEATURE = "ctxsum"
#: The purpose a topic judgment is metered under in the LLM usage ledger
#: (feature ``jev``); the segment judgments of stage 1 are ``ctxsum``.
JEV_PURPOSE = "ctxsum_tree"
VIEWS = ("unified", "spawn", "issue")
#: Group summary format version (``bundle_summaries.format``).
FORMAT = 1
#: Seconds between two passes of the clock.
TREE_POLL = 15.0
#: Group summaries one pass may write, and sessions one pass may ask Jev about.
BUNDLES_PER_PASS = 3
TOPICS_PER_PASS = 2
#: Seconds before a failed topic judgment (no key, a Jev error) is tried again.
TOPIC_RETRY = 600.0
#: Children one group summary prompt carries (the latest touched).
BUNDLE_MEMBERS = 12
#: Seconds between two reads of a board's issue titles.
TITLES_TTL = 120.0
#: A board still missing an id it was read for is retried this often, not on
#: every pass -- one unreadable board must not own the rotation.
TITLES_RETRY = 30.0
TOPIC_CONCURRENCY = 4
#: Sessions the flat latest-first list of a view carries (``recent``). The
#: page draws each with its whole cumulative summary; twelve of those is
#: about two screens, and it is the stack's own default cap.
RECENT_LIMIT = 12
#: Seconds the touch count of a node looks back (``touches``): three days.
TOUCH_WINDOW = 259200.0
MINE, NOT_MINE = "mine", "not_mine"
TOPIC_QUESTION = "topic"
TOPIC_INSTRUCTIONS = (
    "`session` is one AI coding agent session: its task and a summary of its "
    "conversation with the user. `group` is a group of sessions that work on "
    "one subject. Decide whether THIS session belongs in that group."
)
TOPIC_CRITERIA = {
    MINE: (
        "The session works on the same subject, feature or line of work as the "
        "group, including work already finished there."
    ),
    NOT_MINE: (
        "The session's work is a different subject than the group's, or the "
        "overlap is only general (same repository, same tools)."
    ),
}
#: ``status`` values of a session nobody can return to: its process ended,
#: or the manager no longer holds its record.
GONE = "gone"
ENDED = (STATUS_EXITED, GONE)
NO_ISSUE = "g:noissue"
SESSION_GROUP = "g:session:"
ISSUE_GROUP = "g:issue:"


#: How long a stack entry with nothing waiting stays among the cards the page
#: shows first. An older one stays on the stack and in the ledger as it is and
#: is listed behind 「더 보기」 (``stale`` in :meth:`Tree.stack_view`); nothing
#: leaves the stack by age (claunch-5cijd.9 R2). Seconds.
STACK_STALE_AFTER = 7200.0


def policy(cfg: Dict[str, Any]) -> Dict[str, Any]:
    def num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key))
        except (TypeError, ValueError):
            return default
    return {
        "prune_after": max(0.0, num("ctxsum_tree_prune_after", 43200.0)),
        "stack_max": max(1, int(num("ctxsum_stack_max", 12))),
        "bundle_min_interval": max(0.0, num("ctxsum_tree_bundle_min_interval", 600.0)),
        "topic_ratio": max(1.0, num("ctxsum_tree_topic_ratio", 9.0)),
        "topic_candidates": max(0, int(num("ctxsum_tree_topic_candidates", 12))),
    }


# --------------------------------------------------------------------------- #
# the session records
# --------------------------------------------------------------------------- #
def session_info(session: Any) -> Dict[str, Any]:
    """What the tree reads of one managed session. Read-only."""
    sdef = session.sdef
    try:
        status = session.status()
    except Exception:  # noqa: BLE001 - a session mid-teardown
        status = None
    try:
        viewers = int(session.viewers())
    except Exception:  # noqa: BLE001 - a session kind without viewers
        viewers = 0
    return {
        "name": str(sdef.name),
        "issue": str(getattr(sdef, "issue", None) or ""),
        "parent": str(getattr(sdef, "parent", None) or getattr(sdef, "orphan_of", None) or ""),
        "task": str(getattr(sdef, "task", None) or ""),
        "cwd": str(getattr(sdef, "cwd", None) or ""),
        "status": status,
        "last_visited_at": getattr(session, "last_visited_at", None),
        "last_input_at": getattr(session, "last_input_at", None),
        "created_at": getattr(session, "created_at", None),
        "viewers": viewers,
    }


def briefing_line(name: str) -> str:
    """The session's briefing one-line, read from the briefing's cache (no
    call is made). ``""`` when none was composed or it cannot be read."""
    try:
        digest = briefing.digest(name)
    except Exception:  # noqa: BLE001 - the briefing is read only, never required
        return ""
    return str((digest or {}).get("one_line") or "").strip()


def _alive(infos: Optional[Dict[str, Dict[str, Any]]], name: str) -> bool:
    """Whether the session can still be returned to. Unknown is yes."""
    if infos is None:
        return True
    info = infos.get(name)
    return info is not None and info.get("status") != STATUS_EXITED


def placement_for(info: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """``(parent node id, rule)`` by the issue and spawn rules, or ``None``
    when neither applies and the topic rule decides."""
    up = issue_parent(info.get("issue") or "")
    if up:
        return ISSUE_GROUP + up, "issue"
    if info.get("parent"):
        return SESSION_GROUP + info["parent"], "spawn"
    return None


# --------------------------------------------------------------------------- #
# assembling a view
# --------------------------------------------------------------------------- #
def assemble(pointers: Dict[str, str], group_parent: Callable[[str], str],
             canonical: Callable[[str], str] = lambda g: g
             ) -> Tuple[Dict[str, str], set]:
    """Every node's parent node id (``""``: a root) and the nodes a cycle
    was cut at.

    ``pointers`` is each session's parent group (``""``: none).
    ``group_parent`` answers a group's own parent, except for a
    ``g:session:<x>`` whose session is in ``pointers``: that group stands
    where its session was pointed, and the session moves into it.
    ``canonical`` maps a group id to the one it is drawn as.
    """
    ptr = {name: (canonical(p) if p else "") for name, p in pointers.items()}
    parent: Dict[str, str] = {}
    todo = [p for p in ptr.values() if p]
    while todo:
        group = todo.pop()
        if group in parent:
            continue
        anchor = group[len(SESSION_GROUP):] if group.startswith(SESSION_GROUP) else None
        if anchor is not None and anchor in ptr:
            up = ptr[anchor]
        else:
            up = group_parent(group) or ""
            up = canonical(up) if up else ""
        parent[group] = up
        if up:
            todo.append(up)
    for name, p in ptr.items():
        own = SESSION_GROUP + name
        parent["s:" + name] = own if own in parent else p
    broken = set()
    for start in sorted(parent):
        seen: List[str] = []
        at = start
        while at and at not in seen:
            seen.append(at)
            at = parent.get(at, "")
        if at:
            victim = min(seen[seen.index(at):])
            parent[victim] = ""
            broken.add(victim)
    return parent, broken


def _children(parent: Dict[str, str]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for node, up in parent.items():
        out.setdefault(up, []).append(node)
    return out


def _natural(node_id: str) -> Tuple[Any, ...]:
    """``s29`` before ``s1035``: the digit runs of an id compare as numbers."""
    return tuple((0, int(part)) if part.isdigit() else (1, part)
                 for part in re.split(r"(\d+)", node_id) if part)


def _order(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Siblings by last use (claunch-5cijd.10 R3): the touched ones first,
    latest ``recent_at`` first (a group's is its latest descendant's); then
    the ones never touched, newest ``created_at`` first; then the ones with
    neither by id, the numbers in it compared as numbers."""
    def key(node: Dict[str, Any]) -> Tuple[Any, ...]:
        if node["recent_at"] is not None:
            return (0, -node["recent_at"], _natural(node["id"]))
        if node["created_at"] is not None:
            return (1, -node["created_at"], _natural(node["id"]))
        return (2, 0.0, _natural(node["id"]))
    return sorted(nodes, key=key)


def flatten(node: Dict[str, Any]) -> Dict[str, Any]:
    """The node with every one-child group below it merged into that child.
    The child carries the groups it absorbed in ``merged``, outermost first."""
    if node["kind"] != "group":
        return node
    node["children"] = [flatten(c) for c in node["children"]]
    if len(node["children"]) != 1:
        return node
    child = node["children"][0]
    brief = {k: node.get(k) for k in ("id", "group_kind", "label", "anchor", "issue", "via")}
    child["merged"] = [brief, *child.get("merged", [])]
    return child


def _recent(node: Dict[str, Any], now: float, after: float) -> bool:
    """Whether the node was touched (or, with no touch on file, typed into
    or visited) within ``after`` seconds (``0``: any counts, since nothing
    is ever old then)."""
    touched = node["recent_at"]
    return touched is not None and (after <= 0 or now - touched < after)


def is_quiet(node: Dict[str, Any], now: float, after: float) -> bool:
    """A branch nobody can return to and nothing points at: every session in
    it has ended, no touch within ``after``, no unanswered question, nothing
    on the stack and not the focus."""
    return bool(node["ended"]) and not node["unanswered"] and not node["attention"] \
        and not _recent(node, now, after)


def drop_quiet(nodes: List[Dict[str, Any]], now: float, after: float
               ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """``nodes`` without the quiet branches (:func:`is_quiet`), at every
    depth, and what was left out: ``{"nodes", "sessions"}`` (``nodes`` counts
    the branches cut at this level, ``sessions`` the sessions in them and in
    the branches cut below). A group that lost children carries the same
    count in ``quiet``."""
    kept: List[Dict[str, Any]] = []
    out = {"nodes": 0, "sessions": 0}
    for node in nodes:
        if is_quiet(node, now, after):
            out["nodes"] += 1
            out["sessions"] += node["sessions"]
            continue
        if node["children"]:
            node["children"], inner = drop_quiet(node["children"], now, after)
            if inner["nodes"]:
                node["quiet"] = inner
                out["sessions"] += inner["sessions"]
        kept.append(node)
    return kept, out


def last_activity(node: Dict[str, Any]) -> Optional[float]:
    """The latest moment anything is known of the node: a touch, the session
    records' input and visit stamps, or the time a session was created."""
    times = [node[k] for k in ("touched_at", "active_at", "created_at")
             if node.get(k) is not None]
    return max(times) if times else None


def prune(node: Dict[str, Any], now: float, after: float) -> int:
    """Fold every branch below (and including) ``node`` whose latest activity
    (:func:`last_activity`) is ``after`` seconds old or more, and that holds
    no unanswered question, no stack entry and no busy session: it keeps its
    line and loses its children. A branch nothing is known of is not folded:
    an empty ledger says nothing about how old a branch is. Returns how many
    nodes were folded."""
    if not node["children"]:
        return 0
    last = last_activity(node)
    old = last is not None and now - last >= after
    if old and not node["unanswered"] and not node["attention"] and not node["busy"]:
        node["pruned"] = True
        node["children"] = []
        return 1
    return sum(prune(child, now, after) for child in node["children"])


# --------------------------------------------------------------------------- #
# the group summary
# --------------------------------------------------------------------------- #
_RULES = (
    "규칙:\n"
    "- 한국어로 쓴다.\n"
    "- 입력에 없는 사실을 쓰지 않는다.\n"
    "- 명령, 경로, 식별자, 이슈 id, 세션 이름은 원문 그대로 둔다.\n"
    "- JSON 객체 하나만 출력한다. 코드 펜스나 설명을 붙이지 않는다.\n"
)


def llm_preset(cfg: Dict[str, Any]) -> str:
    """``ctxsum_llm_preset``: the saved ``llm.presets`` id the summary calls
    use, or ``""`` to follow the briefing backend (claunch-5cijd.8)."""
    return str(cfg.get("ctxsum_llm_preset") or "").strip()


def llm_for(cfg: Dict[str, Any], doc: Optional[dict] = None) -> Dict[str, Any]:
    """The backend the summary calls (segment, session, bundle) go to: the
    preset ``ctxsum_llm_preset`` names, or the briefing backend when it names
    none. A name that is no longer a saved preset also resolves to the
    briefing backend (:func:`briefing.llm_config`); the settings view reports
    that as ``llm_preset_missing``. Read at every call, so a change applies
    to the next request and to none already answered."""
    return briefing.llm_config(doc, preset=llm_preset(cfg) or None)


def bundle_parts(label: str, members: Sequence[Dict[str, Any]]) -> Tuple[str, str]:
    """``(instructions, content)``: the instructions are the same bytes on
    every bundle call, the content is the group's name and children
    (``ctxsum.segment_parts`` says why they are apart). ``members`` are the
    group's children that have a summary: a session's ``{session, goal,
    state, open}`` or a group's ``{group, title, common}``."""
    instructions = (
        "아래는 한 묶음에 속한 AI 코딩 에이전트 세션들(또는 하위 묶음들)의 요약이다. "
        "이 자식들이 공유하는 맥락을 요약하라.\n\n" + _RULES +
        "\n출력 형식:\n"
        '{"title": "묶음의 주제, 30자 이내 한 줄", '
        '"common": "자식들이 공유하는 목표와 맥락, 2~3문장, 300자 이내", '
        '"differences": ["자식마다 다른 점 한 줄(이름: 내용), 항목당 80자 이내, 최대 6개"]}\n'
    )
    content = ((f"묶음 이름: {label}\n\n" if label else "")
               + "## 자식\n" + "\n".join(
                   f"- {json.dumps(m, ensure_ascii=False)}" for m in members) + "\n")
    return instructions, content


def bundle_prompt(label: str, members: Sequence[Dict[str, Any]]) -> str:
    """Both parts of :func:`bundle_parts` as one text."""
    instructions, content = bundle_parts(label, members)
    return instructions + "\n" + content


def bundle_fields(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    common = str(doc.get("common") or "").strip()
    if not common:
        return None
    raw = doc.get("differences")
    differences = [str(v).strip() for v in raw if str(v).strip()][:6] \
        if isinstance(raw, list) else []
    return {"title": str(doc.get("title") or "").strip()[:60], "common": common,
            "differences": differences}


def bundle_body(fields: Dict[str, Any]) -> str:
    tail = "\n".join(f"- {d}" for d in fields["differences"])
    return fields["common"] + (f"\n\n차이:\n{tail}" if tail else "")


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        doc = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


# --------------------------------------------------------------------------- #
# the topic judgment
# --------------------------------------------------------------------------- #
def topic_logit(answer: Dict[str, Any]) -> float:
    """``ln p(mine) - ln p(not_mine)`` of one Choice, the way
    :func:`megathread_route.scores` reads it."""
    from . import megathread_route      # imports the cflow2 web layer: on demand
    return float(megathread_route.scores(answer)["logit"])


def topic_questions() -> Dict[str, dict]:
    return {TOPIC_QUESTION: {"type": "choice", "instructions": TOPIC_INSTRUCTIONS,
                             "criteria": dict(TOPIC_CRITERIA)}}


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _first_line(text: str, limit: int = 140) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return _clip(line, limit)
    return ""


_ISSUE_LINE = re.compile(r"^\s*issue:\s*\S+\s*$", re.IGNORECASE)


def _task_line(text: str, limit: int = 140) -> str:
    """The task's first line that says something: a line that is only
    ``issue: <id>`` (the daemon's opening for an issue-backed session) is
    skipped, since the issue's own title says it better (REVIEW NOTE 2, A2)."""
    for line in (text or "").splitlines():
        if line.strip() and not _ISSUE_LINE.match(line):
            return _clip(line, limit)
    return ""


def _latest(*values: Any) -> Optional[float]:
    times = [t for t in (ctxsum_events.to_epoch(v) for v in values) if t is not None]
    return max(times) if times else None


class TreeError(Exception):
    """A request the tree refuses; ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# the service
# --------------------------------------------------------------------------- #
#: ``None`` says the directory files on no board at all; an empty list says a
#: board with no rows. The rotation reads neither every pass, but the two are
#: different facts, and only the first lets a cwd be dropped from the
#: rotation until its window comes round again (claunch-c2k7k.1.1).
IssuesReader = Callable[[str], Awaitable[Optional[List[dict]]]]


class Tree:
    """Places sessions, files touches, keeps the stack and builds the views.

    ``sessions`` answers the managed sessions (``manager.list``); ``issues``
    reads a board's issues for a session's ``cwd`` (labels only; optional).
    """

    def __init__(self, ledger: Callable[[], ctxsum_store.Ledger],
                 sessions: Callable[[], Sequence[Any]],
                 issues: Optional[IssuesReader] = None) -> None:
        self._ledger = ledger
        self._sessions = sessions
        self._issues = issues
        self._lock: Optional[asyncio.Lock] = None
        self._titles: Dict[str, str] = {}
        #: When each board (by cwd) was last read for titles; the TTL is per
        #: board, so one new session does not re-read every other board.
        self._titled_cwds: Dict[str, float] = {}
        #: When a read left wanted ids unresolved, per cwd: such a cwd stays
        #: due, so it is retried no sooner than ``TITLES_RETRY`` and the
        #: rotation below keeps it from being the only one ever read.
        self._title_miss: Dict[str, float] = {}
        #: cwds whose reader answered ``None``: the directory files on no
        #: board, so there is nothing to retry until the TTL comes round or
        #: the cwd leaves ``wanted`` and comes back (claunch-c2k7k.1.1).
        self._boardless: Set[str] = set()
        #: The last cwd this rotation read; the next pass starts after it.
        self._title_cursor = ""
        #: The visit and input stamps the last pass read off each session
        #: record: a record whose stamps did not move files nothing.
        self._stamps: Dict[str, Tuple[Any, Any]] = {}

    @property
    def ledger(self) -> ctxsum_store.Ledger:
        return self._ledger()

    def infos(self) -> Dict[str, Dict[str, Any]]:
        """A snapshot of the session records, by name. **Call it on the event
        loop thread**: ``manager.list()`` walks (and repairs) the manager's
        own tables, which the loop changes as sessions come and go. The
        snapshot is plain data and is what the ledger work, done in worker
        threads, reads."""
        out: Dict[str, Dict[str, Any]] = {}
        try:
            sessions = list(self._sessions())
        except Exception:  # noqa: BLE001 - a pass without records beats no pass
            log.exception("context tree: the session list could not be read")
            return out
        for session in sessions:
            try:
                info = session_info(session)
            except Exception:  # noqa: BLE001 - one odd record must not hide the rest
                log.debug("context tree: unreadable session record", exc_info=True)
                continue
            out[info["name"]] = info
        return out

    # placing -------------------------------------------------------------- #
    def place_by_rules(self, infos: Dict[str, Dict[str, Any]], now: float) -> int:
        """File a place for every session the issue or spawn rule decides
        and that has none yet. Returns how many were filed."""
        led = self.ledger
        placed = {row["session"] for row in led.tree_nodes()}
        count = 0
        for name, info in infos.items():
            if name in placed:
                continue
            decided = placement_for(info)
            if decided is None:
                continue
            if led.place(name, decided[0], decided[1], now=now,
                         issue=info["issue"], spawn_parent=info["parent"]):
                count += 1
        return count

    def _describe(self, info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """What Jev is shown of a session, or ``None`` when there is nothing
        to judge it by yet (no summary and no task)."""
        summary = self.ledger.session_summary(info["name"])
        fields = (summary or {}).get("fields") or {}
        task = _clip(info.get("task") or "", 600)
        if not fields and not task:
            return None
        out: Dict[str, Any] = {"name": info["name"]}
        if task:
            out["task"] = task
        if fields:
            out["summary"] = {"goal": fields.get("goal") or "",
                              "state": fields.get("state") or ""}
        if info.get("issue"):
            out["issue"] = _clip(f"{info['issue']} {self._titles.get(info['issue'], '')}", 200)
        return out

    def topic_candidates(self, limit: int) -> List[Dict[str, Any]]:
        """The stored groups a session may join, the latest touched first:
        ``{id, label, summary, members: [{session, goal}]}``."""
        led = self.ledger
        touches = led.last_touches()
        summaries = led.session_summaries()
        bundles = led.bundle_summaries("unified")
        members: Dict[str, List[str]] = {}
        for row in led.tree_nodes():
            members.setdefault(row["parent"], []).append(row["session"])
        out = []
        for group in led.tree_groups():
            if group["kind"] not in ("topic", "user"):
                continue
            names = members.get(group["id"], [])
            touched = max((touches[n]["at"] for n in names if n in touches), default=0.0)
            bundle = (bundles.get(group["id"]) or {}).get("fields") or {}
            out.append({
                "id": group["id"], "label": group["label"], "touched": touched,
                "summary": bundle.get("common") or "",
                "members": [{"session": n, "goal": _clip(str(
                    ((summaries.get(n) or {}).get("fields") or {}).get("goal") or ""), 160)}
                    for n in names[:6]],
            })
        out.sort(key=lambda g: (-g["touched"], g["id"]))
        return out[:max(0, limit)]

    async def place_topics(self, infos: Dict[str, Dict[str, Any]], cfg: Dict[str, Any],
                           now: float, *, limit: int = TOPICS_PER_PASS) -> Dict[str, Any]:
        """Ask Jev where the sessions with no issue parent and no spawn parent
        belong. One Choice per candidate group; a session none of them takes
        starts its own group. With no key or a failed call nothing is filed
        and the session is tried again after :data:`TOPIC_RETRY`."""
        led = self.ledger
        pol = policy(cfg)
        out: Dict[str, Any] = {"judged": 0, "calls": 0, "joined": 0, "new": 0, "errors": 0}
        placed = {row["session"] for row in await asyncio.to_thread(led.tree_nodes)}
        api_key, _ = jev.resolve_key(cfg)
        threshold = math.log(pol["topic_ratio"])
        for name in sorted(infos):
            if out["judged"] + out["errors"] >= limit:
                break
            info = infos[name]
            if name in placed or placement_for(info) is not None \
                    or info.get("status") == STATUS_EXITED:
                continue
            tried = await asyncio.to_thread(led.state, "topic_try:" + name)
            if isinstance(tried, dict) and now - float(tried.get("at") or 0) < TOPIC_RETRY:
                continue
            described = await asyncio.to_thread(self._describe, info)
            if described is None:
                continue
            if not api_key:
                await asyncio.to_thread(led.set_state, "topic_try:" + name,
                                        {"at": now, "error": "no_key"}, now)
                out["errors"] += 1
                continue
            candidates = await asyncio.to_thread(self.topic_candidates,
                                                 pol["topic_candidates"])
            if candidates and (await asyncio.to_thread(led.budget, cfg, now))["jev_exceeded"]:
                # Nothing is filed, not even a retry mark: the session is
                # asked about in the first pass the budget allows again.
                out["budget"] = "exceeded"
                break
            gate = asyncio.Semaphore(TOPIC_CONCURRENCY)

            async def ask(group: Dict[str, Any]) -> float:
                state = {"session": described,
                         "group": {k: group[k] for k in ("label", "summary", "members")}}
                async with gate:
                    response = await jev.system_one(
                        cfg, state, topic_questions(), key=api_key,
                        model=jev.model_for(cfg, FEATURE), feature=JEV_PURPOSE, session=name)
                tokens, estimated = ctxsum_store.tokens_of(
                    response.get("usage"), prompt_chars=len(str(state)))
                await asyncio.to_thread(
                    led.add_spend, ctxsum_store.SPEND_JEV_TOPIC, tokens, now=now,
                    session=name, estimated=estimated, usage=response.get("usage"))
                return topic_logit((response.get("answers") or {}).get(TOPIC_QUESTION) or {})

            results = await asyncio.gather(*(ask(g) for g in candidates),
                                           return_exceptions=True)
            out["calls"] += len(candidates)
            failed = [r for r in results if isinstance(r, BaseException)]
            for exc in failed:
                if not isinstance(exc, jev.JevError):
                    raise exc
            if failed:
                await asyncio.to_thread(
                    led.set_state, "topic_try:" + name,
                    {"at": now, "error": f"jev_error: {failed[0]}"[:300]}, now)
                out["errors"] += 1
                continue
            scores = [{"group": g["id"], "logit": round(float(r), 4)}
                      for g, r in zip(candidates, results)]
            best = max(scores, key=lambda s: s["logit"], default=None)

            def file() -> str:
                if best is not None and best["logit"] >= threshold:
                    group_id, how = best["group"], "joined"
                else:
                    fields = described.get("summary") or {}
                    task_lines = (info.get("task") or "").strip().splitlines()
                    label = _clip(fields.get("goal")
                                  or (task_lines[0] if task_lines else "") or name, 60)
                    group_id, how = led.new_group(
                        "topic", label, created_by="jev", seed=name, now=now), "new"
                led.place(name, group_id, "topic", now=now, issue=info["issue"],
                          data={"scores": scores, "threshold": round(threshold, 4),
                                "how": how})
                return how
            out[await asyncio.to_thread(file)] += 1
            out["judged"] += 1
        return out

    # touches -------------------------------------------------------------- #
    def derive_touches(self, infos: Dict[str, Dict[str, Any]], now: float) -> int:
        """File the person's touches the ledger and the session records show
        and that are not on file. Returns how many were new.

        Counted: an exchange a person opened (or the opening task a person
        gave), a thread message a person wrote, an answer a person gave, and
        the record's visit and input stamps. Not counted: a plan decision the
        session's own default answered and a gate another session answered --
        their ``answered_by`` is not ``user``.
        """
        led = self.ledger
        cursor = led.state("touch_cursor") or {}
        last_exchange = int(cursor.get("exchange") or 0)
        last_event = float(cursor.get("event") or 0.0)
        new = 0
        for row in led.exchanges_after(last_exchange):
            last_exchange = max(last_exchange, int(row["id"]))
            by_user = row["opener"] == "user" or (
                row["family"] == "task" and "user" in (row["senders"] or []))
            if not by_user:
                continue
            at = ctxsum_events.to_epoch(row["ts_start"]) or float(row["created_at"])
            new += led.add_touch(row["session"], "input", f"x:{row['id']}", at,
                                 now=now) is not None
        for row in led.events_updated_since(last_event):
            last_event = max(last_event, float(row["updated_at"]))
            if row["author"] == "user":
                new += led.add_touch(row["session"], "thread", row["key"],
                                     float(row["ts"]), now=now) is not None
            if row["answered_by"] == "user" and row["answered_at"]:
                new += led.add_touch(row["session"], "answer",
                                     f"{row['kind']}:{row['key']}",
                                     float(row["answered_at"]), now=now) is not None
        led.set_state("touch_cursor", {"exchange": last_exchange, "event": last_event}, now)
        stamps: List[Tuple[str, str, str, float, bool]] = []
        for name, info in infos.items():
            seen = (info.get("last_visited_at"), info.get("last_input_at"))
            if self._stamps.get(name) == seen:
                continue                # filed by an earlier pass of this process
            self._stamps[name] = seen
            visited = ctxsum_events.to_epoch(seen[0])
            if visited is not None:
                # The record stamps both edges of a viewer socket. A stamp
                # read while nobody is watching is the closing edge: it says
                # the person was here until then, not that they came back.
                stamps.append((name, "visit", str(seen[0]), visited,
                               info.get("viewers", 0) > 0))
            typed = ctxsum_events.to_epoch(seen[1])
            if typed is not None:
                stamps.append((name, "input", f"t:{seen[1]}", typed, True))
        for name in [n for n in self._stamps if n not in infos]:
            del self._stamps[name]
        return new + led.add_touches(stamps, now=now)

    # the stack ------------------------------------------------------------ #
    def _gist(self, name: str) -> Tuple[str, str]:
        led = self.ledger
        title = led.latest_titles().get(name) or ""
        if title:
            return title, "segment"
        exchange = led.last_exchange(name)
        if exchange is not None:
            return ctxsum_events.first_line(exchange["digest"], 120), "exchange"
        return "", ""

    def _push(self, name: str, stopped_at: float, left_for: str, now: float) -> None:
        led = self.ledger
        gist, source = self._gist(name)
        waiting = [{"kind": e["kind"], "key": e["key"], "ref": e["ref"],
                    "quote": e["quote"], "ts": e["ts"]}
                   for e in led.unanswered_events(name)]
        led.push_stack(name, stopped_at, now=now, left_for=left_for, gist=gist,
                       gist_source=source, waiting=waiting)

    def advance_stack(self, infos: Optional[Dict[str, Dict[str, Any]]],
                      cfg: Dict[str, Any], now: float) -> Dict[str, Any]:
        """Replay the touches not yet seen, in the order they happened, and
        settle the stack. ``infos`` is the live session records (``None``:
        unknown, no entry is dropped for an ended session)."""
        led = self.ledger
        pol = policy(cfg)
        horizon = pol["prune_after"] or float("inf")
        cursor = int(led.state("stack_cursor") or 0)
        focus = led.state("focus")
        # The ledger's first pass reads the whole history the ledger and the
        # records hold, and the exchanges a reader files later go back hours.
        # Touches older than that first pass are history: they move the focus
        # to the latest of them and put nothing on the stack.
        since = led.state("stack_since")
        if since is None:
            since = now
            led.set_state("stack_since", since, now)
        since = float(since)
        out: Dict[str, Any] = {"pushed": 0, "removed": {}}

        def removed(entry_id: int, why: str) -> None:
            if led.remove_stack(entry_id, why, now):
                out["removed"][why] = out["removed"].get(why, 0) + 1

        def push(name: str, at: float, left_for: str) -> None:
            if _alive(infos, name) and now - at < horizon:
                self._push(name, at, left_for, now)
                out["pushed"] += 1

        for touch in led.touches_after(cursor):
            cursor = max(cursor, int(touch["id"]))
            if not touch["focus"]:
                continue
            name, at = touch["session"], float(touch["at"])
            if at < since:
                if not isinstance(focus, dict) or at >= float(focus["at"]):
                    focus = {"session": name, "at": at}
                continue
            if not isinstance(focus, dict):
                focus = {"session": name, "at": at}
            elif at < float(focus["at"]):
                # A touch filed late (an exchange is read at its turn's end):
                # the person was there before where they are now. Where they
                # went next is not known here, so the entry's ``left_for`` is
                # empty -- the one path that leaves it empty.
                if name == focus["session"]:
                    continue
                entry = led.stack_entry(name)
                if entry is not None:
                    led.set_stack_stop(entry["id"], at)
                elif (led.last_stop(name) or float("-inf")) < at:
                    push(name, at, "")
            elif name == focus["session"]:
                focus["at"] = at
            else:
                entry = led.stack_entry(name)
                if entry is not None:
                    removed(entry["id"], "returned")
                push(focus["session"], float(focus["at"]), name)
                focus = {"session": name, "at": at}
        for entry in led.stack():
            name = entry["session"]
            if isinstance(focus, dict) and name == focus["session"]:
                removed(entry["id"], "returned")
            elif not _alive(infos, name):
                removed(entry["id"], "session_end")
            elif entry["waiting"]:
                still = {(e["kind"], e["key"]) for e in led.unanswered_events(name)}
                if not any((w.get("kind"), w.get("key")) in still for w in entry["waiting"]):
                    removed(entry["id"], "resolved")
        entries = led.stack()
        for entry in entries[pol["stack_max"]:]:
            removed(entry["id"], "cap")
        led.set_state("stack_cursor", cursor, now)
        if isinstance(focus, dict):
            led.set_state("focus", focus, now)
        return out

    def touch(self, name: str, kind: str, at: Optional[float], cfg: Dict[str, Any],
              now: float, infos: Optional[Dict[str, Dict[str, Any]]] = None
              ) -> Dict[str, Any]:
        """A touch the screen reports (``open``: the session window,
        ``panel``: the item panel). Settles the stack at once; the answer
        carries the touch alone (the stack is not shown, claunch-5cijd.10)."""
        if kind not in ("open", "panel"):
            raise TreeError("'kind' must be 'open' or 'panel'")
        infos = self.infos() if infos is None else infos
        if name not in infos and self.ledger.tree_node(name) is None \
                and self.ledger.cursor(name) is None:
            raise TreeError(f"no session {name!r}", 404)
        at = float(at) if at is not None else now
        touch_id = self.ledger.add_touch(name, kind, f"api:{at:.3f}", at, now=now)
        self.advance_stack(infos, cfg, now)
        return {"touch": {"id": touch_id, "session": name, "kind": kind, "at": at,
                          "new": touch_id is not None}}

    def stack_view(self, history: int = 20, now: Optional[float] = None) -> Dict[str, Any]:
        """Not routed since claunch-5cijd.10 (the page shows no stack); kept
        with the ledger's stack. The stack as the page listed it: the
        entries the place left last first, the ``stale`` ones (nothing open waiting, stopped longer than
        :data:`STACK_STALE_AFTER` ago) after the rest."""
        led = self.ledger
        now = time.time() if now is None else float(now)
        summaries = led.session_summaries()
        entries = []
        for entry in led.stack():
            name = entry["session"]
            now_open = {(e["kind"], e["key"]) for e in led.unanswered_events(name)}
            waiting = [{**w, "open": (w.get("kind"), w.get("key")) in now_open}
                       for w in entry["waiting"] or []]
            fields = (summaries.get(name) or {}).get("fields") or {}
            stale = (not any(w["open"] for w in waiting)
                     and now - float(entry["stopped_at"]) > STACK_STALE_AFTER)
            entries.append({**entry, "waiting": waiting, "node": "s:" + name,
                            "stale": stale,
                            "goal": fields.get("goal") or "",
                            "state": fields.get("state") or "",
                            "open": fields.get("open") or [],
                            "progress": fields.get("progress") or []})
        entries.sort(key=lambda e: e["stale"])     # stable: the order within each part stays
        return {"focus": led.state("focus"), "entries": entries,
                "stale_after": STACK_STALE_AFTER,
                "removed": led.stack_history(limit=history)}

    def stack_remove(self, name: str, now: float) -> Dict[str, Any]:
        entry = self.ledger.stack_entry(name)
        if entry is None:
            raise TreeError(f"{name!r} is not on the stack", 404)
        self.ledger.remove_stack(entry["id"], "manual", now)
        return self.stack_view(now=now)

    # views ---------------------------------------------------------------- #
    def _graph(self, view: str, infos: Dict[str, Dict[str, Any]]
               ) -> Tuple[Dict[str, str], set, Dict[str, Dict[str, Any]]]:
        """``(parent of every node, nodes a cycle was cut at, per-session
        facts)`` of one view, before flattening and pruning."""
        led = self.ledger
        rows = {row["session"]: row for row in led.tree_nodes()}
        known = set(led.last_touches()) | {c["session"] for c in led.cursors()}
        facts: Dict[str, Dict[str, Any]] = {}
        for name in set(infos) | (set(rows) & known):
            info, row = infos.get(name), rows.get(name)
            facts[name] = {
                "issue": (info or {}).get("issue") or (row or {}).get("issue") or "",
                "spawn_parent": (info or {}).get("parent")
                or (row or {}).get("spawn_parent") or "",
                "status": (info or {}).get("status") if info else GONE,
                "via": (row or {}).get("rule") or "pending",
                "placed": row,
                "task": _task_line((info or {}).get("task") or ""),
                "briefing": briefing_line(name) if info else "",
                "active_at": _latest((info or {}).get("last_input_at"),
                                     (info or {}).get("last_visited_at")),
                "created_at": _latest((info or {}).get("created_at")),
            }
        groups = {g["id"]: g for g in led.tree_groups()}

        def stored_parent(group: str) -> Optional[str]:
            row = groups.get(group)
            return row["parent"] if row is not None and row["parent"] is not None else None

        if view == "spawn":
            pointers = {n: (SESSION_GROUP + f["spawn_parent"] if f["spawn_parent"] else "")
                        for n, f in facts.items()}
            parent, broken = assemble(pointers, lambda g: "")
        elif view == "issue":
            pointers = {n: (ISSUE_GROUP + f["issue"] if f["issue"] else NO_ISSUE)
                        for n, f in facts.items()}

            def issue_up(group: str) -> str:
                up = issue_parent(group[len(ISSUE_GROUP):]) \
                    if group.startswith(ISSUE_GROUP) else None
                return ISSUE_GROUP + up if up else ""
            parent, broken = assemble(pointers, issue_up)
        else:
            pointers = {n: (f["placed"]["parent"] if f["placed"] else "")
                        for n, f in facts.items()}
            holders: Dict[str, str] = {}
            # An issue's holder is the session placed first among those on
            # it; a session not placed yet (the topic rule is pending) counts,
            # after the placed ones.
            for name in sorted(facts, key=lambda n: (
                    (facts[n]["placed"] or {}).get("placed_at", float("inf")), n)):
                if facts[name]["issue"]:
                    holders.setdefault(facts[name]["issue"], name)

            def canonical(group: str) -> str:
                if group.startswith(ISSUE_GROUP):
                    holder = holders.get(group[len(ISSUE_GROUP):])
                    if holder:
                        return SESSION_GROUP + holder
                return group

            def group_up(group: str) -> str:
                moved = stored_parent(group)
                if moved is not None:
                    return moved
                if group.startswith(ISSUE_GROUP):
                    up = issue_parent(group[len(ISSUE_GROUP):])
                    return ISSUE_GROUP + up if up else ""
                return ""
            parent, broken = assemble(pointers, group_up, canonical)
        return parent, broken, facts

    def _group_meta(self, group: str, facts: Dict[str, Dict[str, Any]],
                    summaries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        meta: Dict[str, Any] = {"group_kind": group.split(":", 2)[1], "anchor": None,
                                "issue": None}
        if group.startswith(SESSION_GROUP):
            name = group[len(SESSION_GROUP):]
            goal = ((summaries.get(name) or {}).get("fields") or {}).get("goal") or ""
            fact = facts.get(name) or {}
            title = self._titles.get(fact.get("issue") or "", "") if fact.get("issue") else ""
            meta.update(anchor=name, label=goal or fact.get("task") or title or name,
                        gone=name not in facts)
        elif group.startswith(ISSUE_GROUP):
            issue = group[len(ISSUE_GROUP):]
            title = self._titles.get(issue, "")
            meta.update(issue=issue, label=f"{issue} {title}".strip())
        elif group == NO_ISSUE:
            meta.update(group_kind="noissue", label="이슈 없음")
        else:
            row = self.ledger.tree_group(group)
            meta["label"] = (row or {}).get("label") or group
        return meta

    def build(self, view: str, infos: Dict[str, Dict[str, Any]], *,
              bundles: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
        """The view's full forest: ``{roots, nodes}`` where ``nodes`` maps
        every node id to its dict (the same objects the forest holds)."""
        led = self.ledger
        parent, broken, facts = self._graph(view, infos)
        children = _children(parent)
        summaries = led.session_summaries()
        unanswered = led.unanswered_by_session()
        touches = led.last_touches()
        titles = led.latest_titles()
        stacked = {e["session"] for e in led.stack()}
        focus = led.state("focus")
        focus_name = focus.get("session") if isinstance(focus, dict) else None
        written = led.bundle_summaries(view) if bundles else {}
        counts = led.touch_counts((time.time() if now is None else now) - TOUCH_WINDOW)
        failures = led.summary_failures()
        deferred = led.states(ctxsum_store.DEFERRED_PREFIX)
        nodes: Dict[str, Dict[str, Any]] = {}

        def summary_state(name: str, summary: Optional[Dict[str, Any]]
                          ) -> Optional[Dict[str, Any]]:
            """Why the session's summary is missing or behind: the budget
            deferred it, or its latest attempt failed. ``None``: neither."""
            if name in deferred:
                mark = deferred[name] if isinstance(deferred[name], dict) else {}
                return {"state": "deferred", "error": "budget_exceeded",
                        "at": mark.get("at")}
            failed = failures.get(name)
            if failed is not None and (summary is None
                                       or failed["at"] > float(summary["created_at"])):
                return {"state": "failed", "error": failed["error"], "at": failed["at"],
                        "stage": failed["stage"]}
            return None

        def make(node_id: str) -> Dict[str, Any]:
            if node_id.startswith("s:"):
                name = node_id[2:]
                fact = facts[name]
                summary = summaries.get(name)
                waiting = unanswered.get(name, [])
                touch = touches.get(name)
                node = {
                    "id": node_id, "kind": "session", "session": name,
                    "label": name, "status": fact["status"], "issue": fact["issue"],
                    "issue_title": self._titles.get(fact["issue"], "") if fact["issue"] else "",
                    "spawn_parent": fact["spawn_parent"], "via": fact["via"],
                    "anchor": parent.get(node_id) == SESSION_GROUP + name,
                    "summary": None if summary is None else {
                        **(summary["fields"] or {}), "revision": summary["revision"],
                        "created_at": summary["created_at"]},
                    "title": titles.get(name, ""),
                    "unanswered": len(waiting),
                    "unanswered_items": [
                        {"kind": e["kind"], "ref": e["ref"], "quote": e["quote"], "ts": e["ts"]}
                        for e in waiting[-5:]],
                    "summary_state": summary_state(name, summary),
                    "task": fact["task"],
                    "briefing": fact["briefing"],
                    "touched_at": touch["at"] if touch else None,
                    "touch_kind": touch["kind"] if touch else "",
                    "active_at": fact["active_at"], "created_at": fact["created_at"],
                    "recent_at": touch["at"] if touch else fact["active_at"],
                    "touches": counts.get(name, 0),
                    "busy": fact["status"] == STATUS_BUSY,
                    "live": 0 if fact["status"] in ENDED else 1,
                    # the stack and the focus are not shown (claunch-5cijd.10):
                    # they only keep a branch from being dropped as quiet
                    "attention": name in stacked or name == focus_name,
                    "ended": fact["status"] in ENDED,
                    "sessions": 1, "children": [], "pruned": False,
                    "_rev": summary["revision"] if summary else 0,
                }
            else:
                kids = [make(c) for c in children.get(node_id, [])]
                times = [k["touched_at"] for k in kids if k["touched_at"] is not None]

                def newest(key: str) -> Optional[float]:
                    found = [k[key] for k in kids if k[key] is not None]
                    return max(found) if found else None
                bundle = written.get(node_id)
                signature = sorted([k["id"], k["_rev"]] for k in kids)
                node = {
                    "id": node_id, "kind": "group",
                    **self._group_meta(node_id, facts, summaries),
                    "via": "", "touched_at": max(times) if times else None,
                    "active_at": newest("active_at"), "created_at": newest("created_at"),
                    "recent_at": newest("recent_at"),
                    "touches": sum(k["touches"] for k in kids),
                    "busy": any(k["busy"] for k in kids),
                    "live": sum(k["live"] for k in kids),
                    # what a group summary needs: two children that have one
                    "summarized": sum(1 for k in kids if k["summary"]),
                    "unanswered": sum(k["unanswered"] for k in kids),
                    "attention": any(k["attention"] for k in kids),
                    "sessions": sum(k["sessions"] for k in kids),
                    "ended": all(k["ended"] for k in kids),
                    "children": _order(kids), "pruned": False,
                    "summary": None if bundle is None else {
                        **(bundle["fields"] or {}), "id": bundle["id"],
                        "created_at": bundle["created_at"],
                        "stale": bundle["members"] != signature},
                    "_rev": bundle["id"] if bundle else 0,
                    "_signature": signature,
                }
            if node_id in broken:
                node["cycle_cut"] = True
            nodes[node_id] = node
            return node

        roots = _order([make(n) for n in children.get("", [])])
        return {"roots": roots, "nodes": nodes}

    def view(self, view: str, cfg: Dict[str, Any], *, now: float, prune_branches: bool = True,
             flatten_groups: bool = True, quiet: bool = False,
             infos: Optional[Dict[str, Dict[str, Any]]] = None,
             recent_limit: int = RECENT_LIMIT) -> Dict[str, Any]:
        """One view, as the routes return it. ``quiet`` keeps the branches
        :func:`drop_quiet` would leave out. ``recent`` is the view's sessions
        as one flat list, latest first, whatever the tree folds or drops."""
        if view not in VIEWS:
            raise TreeError("'view' must be one of " + ", ".join(VIEWS))
        pol = policy(cfg)
        infos = self.infos() if infos is None else infos
        built = self.build(view, infos, now=now)
        roots = built["roots"]
        sessions = [n for n in built["nodes"].values() if n["kind"] == "session"]
        # The flat list: every session by when it was last touched (typed
        # into or visited, with no touch on file), latest first. Copies
        # without children: the tree below folds and drops, this does not.
        recent = [{**n, "children": []} for n in sorted(
            (n for n in sessions if n["recent_at"] is not None),
            key=lambda n: (-n["recent_at"], _natural(n["id"])))[:max(0, recent_limit)]]
        # Live sessions nothing is on file for yet (spawned, not typed into
        # or visited): kept apart so a batch of new workers does not push
        # the sessions the person was working with out of ``recent``
        # (REVIEW NOTE 3). Newest first.
        fresh = [{**n, "children": []} for n in sorted(
            (n for n in sessions if n["recent_at"] is None and n["live"]),
            key=lambda n: (-(n["created_at"] or 0.0), _natural(n["id"])))]
        activity = [n["recent_at"] for n in sessions if n["recent_at"] is not None]
        counts = {
            "live": sum(n["live"] for n in sessions),
            "unanswered": sum(n["unanswered"] for n in sessions),
            "last_activity": max(activity) if activity else None,
            "summarized": sum(1 for n in sessions if n["summary"]),
            "sessions": sum(1 for n in built["nodes"].values() if n["kind"] == "session"),
            "groups": sum(1 for n in built["nodes"].values() if n["kind"] == "group"),
            "pending": sum(1 for n in built["nodes"].values()
                           if n["kind"] == "session" and n["via"] == "pending"),
            "pruned": 0, "quiet_roots": 0, "quiet_sessions": 0,
        }
        for node in [*built["nodes"].values(), *recent, *fresh]:
            node.pop("_rev", None)
            node.pop("_signature", None)
        if flatten_groups:
            roots = _order([flatten(r) for r in roots])
        if not quiet:
            roots, left_out = drop_quiet(roots, now, pol["prune_after"])
            counts["quiet_roots"] = left_out["nodes"]
            counts["quiet_sessions"] = left_out["sessions"]
        if prune_branches and pol["prune_after"] > 0:      # 0: never fold
            counts["pruned"] = sum(prune(r, now, pol["prune_after"]) for r in roots)
        return {"view": view, "generated_at": now,
                "settings": {**pol, "enabled": bool(cfg.get(FEATURE)),
                             "prune": prune_branches, "flatten": flatten_groups,
                             "quiet": quiet},
                "roots": roots, "recent": recent, "fresh": fresh, "counts": counts}

    # moving --------------------------------------------------------------- #
    def move(self, node: str, parent: Optional[str], *, now: float,
             new_group: Optional[str] = None, label: Optional[str] = None,
             infos: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """A person's move of a session or a group to another parent
        (``""`` or ``"root"``: the top), or into a new group they name.
        ``label`` alone renames a stored group."""
        led = self.ledger
        infos = self.infos() if infos is None else infos
        if node.startswith(SESSION_GROUP):
            node = "s:" + node[len(SESSION_GROUP):]
        if label is not None and parent is None and new_group is None:
            row = led.tree_group(node)
            if row is None or row["kind"] not in ("topic", "user"):
                raise TreeError(f"{node!r} is not a group that can be renamed", 404)
            led.set_group(node, now=now, label=_clip(label, 80))
            return {"node": node, "label": _clip(label, 80)}
        if new_group is not None:
            if not str(new_group).strip():
                raise TreeError("'new_group' must be a label")
        elif parent is None:
            raise TreeError("'parent' or 'new_group' is required")
        target = "" if parent in (None, "", "root") else str(parent)
        graph, _, facts = self._graph("unified", infos)
        if node.startswith("s:"):
            if node[2:] not in facts:
                raise TreeError(f"no session {node[2:]!r} in the tree", 404)
        elif node not in graph and led.tree_group(node) is None:
            raise TreeError(f"no node {node!r} in the tree", 404)
        elif not node.startswith(("g:topic:", "g:user:", ISSUE_GROUP)):
            raise TreeError(f"{node!r} cannot be moved")
        if target:
            if target.startswith("s:"):
                target = SESSION_GROUP + target[2:]
            if target.startswith(SESSION_GROUP):
                if target[len(SESSION_GROUP):] not in facts:
                    raise TreeError(f"no session {target[len(SESSION_GROUP):]!r} in the tree", 404)
            elif target.startswith(("g:topic:", "g:user:")):
                if led.tree_group(target) is None:
                    raise TreeError(f"no group {target!r}", 404)
            elif not target.startswith(ISSUE_GROUP):
                raise TreeError(f"{target!r} cannot hold a node")
            # the target must not sit inside what is being moved
            inside = {node, SESSION_GROUP + node[2:]} if node.startswith("s:") else {node}
            at, seen = target, set()
            while at and at not in seen:
                if at in inside:
                    raise TreeError("a node cannot be moved into its own branch")
                seen.add(at)
                if at not in graph and at.startswith(SESSION_GROUP):
                    # a session nothing is under yet: its group would stand
                    # where the session is
                    at = graph.get("s:" + at[len(SESSION_GROUP):], "")
                else:
                    at = graph.get(at, "")
        if new_group is not None:
            target = led.new_group("user", _clip(str(new_group), 80), created_by="user",
                                   now=now, parent=target)
        if node.startswith("s:"):
            name = node[2:]
            if led.tree_node(name) is None:
                fact = facts[name]
                led.place(name, target, "user", now=now, issue=fact["issue"],
                          spawn_parent=fact["spawn_parent"])
            led.move(name, target, now=now)
        else:
            led.set_group(node, now=now, parent=target,
                          kind="issue" if node.startswith(ISSUE_GROUP) else node.split(":")[1])
        return {"node": node, "parent": target}

    # group summaries ------------------------------------------------------ #
    @staticmethod
    def _bundle_members(node: Dict[str, Any]) -> List[Dict[str, Any]]:
        members = []
        for child in node["children"][:BUNDLE_MEMBERS]:
            summary = child.get("summary")
            if not summary:
                continue
            if child["kind"] == "session":
                members.append({"session": child["session"], "goal": summary.get("goal") or "",
                                "state": summary.get("state") or "",
                                "open": summary.get("open") or []})
            else:
                members.append({"group": child["label"], "title": summary.get("title") or "",
                                "common": summary.get("common") or ""})
        return members

    async def summarize_bundle(self, view: str, node: Dict[str, Any],
                               cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """One LLM call for one group; files the attempt, usable or not. A
        call the budget does not allow is not made and files no attempt."""
        led = self.ledger
        members = self._bundle_members(node)
        if len(members) < 2:
            return {"node": node["id"], "error": "not_enough_members"}
        if cfg is None:
            cfg = await asyncio.to_thread(store.daemon_config)
        llm = await asyncio.to_thread(llm_for, cfg)
        if not briefing.llm_configured(llm):
            return {"node": node["id"], "error": "llm_not_configured"}
        if (await asyncio.to_thread(led.budget, cfg))["exceeded"]:
            return {"node": node["id"], "error": "budget_exceeded"}
        meta = {"provider": str(llm.get("provider") or ""), "model": str(llm.get("model") or "")}
        text, error, usage = "", "", {}
        try:
            instructions, content = bundle_parts(node["label"], members)
            answer = await briefing.call_llm(
                llm, content, timeout=ctxsum_store.llm_timeout(cfg),
                purpose="bundle", feature=FEATURE, system=instructions)
            reported = getattr(answer, "usage", None)
            tokens, estimated = ctxsum_store.tokens_of(
                reported, prompt_chars=len(instructions) + len(content),
                completion_tokens=answer.completion_tokens)
            await asyncio.to_thread(
                led.add_spend, ctxsum_store.SPEND_BUNDLE, tokens, now=time.time(),
                estimated=estimated, usage=reported)
            prompt_tokens, cached_tokens = ctxsum_store.cache_of(reported)
            text = answer.text
            usage = {"completion_tokens": answer.completion_tokens,
                     "finish_reason": answer.finish_reason,
                     "prompt_tokens": prompt_tokens, "cached_tokens": cached_tokens}
        except briefing.BriefingError as exc:
            error = str(exc)[:300]
        fields = bundle_fields(_parse_json(text) or {}) if text else None
        if fields is None:
            error = error or "unparsable"
            await asyncio.to_thread(
                led.add_bundle_summary, view, node["id"], node["_signature"], fmt=FORMAT,
                ok=False, now=time.time(), body=text, usage=usage, error=error, **meta)
            return {"node": node["id"], "error": error}
        row_id = await asyncio.to_thread(
            led.add_bundle_summary, view, node["id"], node["_signature"], fmt=FORMAT,
            ok=True, now=time.time(), title=fields["title"], body=bundle_body(fields),
            fields=fields, usage=usage, **meta)
        return {"node": node["id"], "id": row_id, "summary": fields}

    async def refresh_bundles(self, cfg: Dict[str, Any], now: float, *,
                              limit: int = BUNDLES_PER_PASS,
                              infos: Optional[Dict[str, Dict[str, Any]]] = None
                              ) -> Dict[str, Any]:
        """Write the unified view's group summaries that are due: a child's
        summary changed since the last one, and the group was not tried
        within ``ctxsum_tree_bundle_min_interval``. Deepest groups first."""
        pol = policy(cfg)
        infos = self.infos() if infos is None else infos
        built = await asyncio.to_thread(self.build, "unified", infos)
        attempts = await asyncio.to_thread(self.ledger.bundle_attempts, "unified")
        due: List[Dict[str, Any]] = []

        def walk(node: Dict[str, Any]) -> None:
            for child in node["children"]:
                walk(child)
            if node["kind"] != "group" or len(self._bundle_members(node)) < 2:
                return
            summary = node["summary"]
            if summary is not None and not summary["stale"]:
                return
            if now - attempts.get(node["id"], float("-inf")) < pol["bundle_min_interval"]:
                return
            due.append(node)
        for root in built["roots"]:
            walk(root)
        out: Dict[str, Any] = {"due": len(due), "written": 0, "calls": 0, "errors": []}
        for node in due[:max(0, limit)]:
            result = await self.summarize_bundle("unified", node, cfg)
            if result.get("error") in ("llm_not_configured", "budget_exceeded"):
                out["errors"].append(result["error"])
                break
            out["calls"] += 1
            if "error" in result:
                out["errors"].append(result["error"])
            else:
                out["written"] += 1
        return out

    async def bundle(self, view: str, node_id: str, *, force: bool = False) -> Dict[str, Any]:
        """The summary of one group of one view, written now when it has none
        or its children changed (or ``force``)."""
        if view not in VIEWS:
            raise TreeError("'view' must be one of " + ", ".join(VIEWS))
        infos = self.infos()
        built = await asyncio.to_thread(self.build, view, infos)
        node = built["nodes"].get(node_id)
        if node is None or node["kind"] != "group":
            raise TreeError(f"no group {node_id!r} in the {view} view", 404)
        summary = node["summary"]
        if summary is not None and not summary["stale"] and not force:
            return {"view": view, "node": node_id, "summary": summary, "written": False}
        cfg = await asyncio.to_thread(store.daemon_config)
        if not cfg.get(FEATURE):
            # the setting gates every LLM call, a requested one included
            raise TreeError("summaries_off", 409)
        result = await self.summarize_bundle(view, node, cfg)
        if "error" in result:
            status = 409 if result["error"] in ("not_enough_members",
                                                "llm_not_configured") else 502
            if result["error"] == "budget_exceeded":
                status = 429
            raise TreeError(result["error"], status)
        row = (await asyncio.to_thread(self.ledger.bundle_summaries, view))[node_id]
        return {"view": view, "node": node_id, "written": True,
                "summary": {**row["fields"], "id": row["id"],
                            "created_at": row["created_at"], "stale": False}}

    # labels --------------------------------------------------------------- #
    async def refresh_titles(self, infos: Dict[str, Dict[str, Any]], now: float) -> None:
        """Issue titles for the labels, from the boards the sessions file on.
        Read-only, best effort: a board that cannot be read leaves the ids.

        Incremental (claunch-c2k7k.1): the pass this runs in is on the event
        loop, so a board is read only when it has to be -- a session
        references an id this tree does not hold yet, or the board has not
        been read within ``TITLES_TTL``. A tick that changes nothing costs
        set operations, not a board listing per directory.

        One board per pass, taken round-robin, so with N directories a board
        is read every ``max(TITLES_TTL, N * TREE_POLL)`` seconds and a title
        can be that stale. A board that cannot resolve an id is retried every
        ``TITLES_RETRY`` instead of on each pass, and the rotation moves past
        whichever board was read last, so it cannot starve the others.

        A cwd the reader answers ``None`` for files on no board
        (claunch-c2k7k.1.1): between the retry windows it is not due and is
        not re-resolved. When its ``TITLES_TTL`` comes round it is due like
        any other cwd and may take that pass's one rotation slot; the read
        then costs one ``_board_root`` resolution (0.26 ms median, 10.8 ms
        p95 on this machine) -- a workspace/git lookup, not a board listing,
        because the callback stops before the listing for such a cwd. So a
        boardless cwd costs at most one resolution per ``TITLES_TTL`` and can
        use a pass's slot that often, where before it cost one every
        ``TITLES_RETRY`` (30 s) and could take a slot that often. A cwd that
        leaves ``wanted`` and comes back is looked at at once. A board that
        appears for the cwd is picked up within ``TITLES_TTL``. Labels only;
        nothing the views decide reads this."""
        if self._issues is None:
            return
        wanted: Dict[str, set] = {}
        for info in infos.values():
            if info["issue"] and info["cwd"]:
                wanted.setdefault(str(info["cwd"]), set()).add(str(info["issue"]))
        if not wanted:
            self._titles.clear()
            self._titled_cwds.clear()
            self._boardless.clear()
            return
        # Drop titles nothing references any more; an id that comes back is
        # read again (it counts as unseen), so the map stays bounded.
        live = set().union(*wanted.values())
        self._titles = {k: v for k, v in self._titles.items() if k in live}
        self._titled_cwds = {c: at for c, at in self._titled_cwds.items() if c in wanted}
        # A cwd pruned here and readmitted counts as unseen: its board may
        # have changed with the directory or the session.
        self._boardless &= set(wanted)
        def is_due(cwd, ids):
            seen = self._titled_cwds.get(cwd)
            if seen is None or now - seen >= TITLES_TTL:
                return True
            if ids <= self._titles.keys():
                return False
            # No board at all: the TTL above is the next look, not the retry
            # window -- there is nothing to retry, and being due every pass
            # would spend the rotation's one slot and starve real boards
            # (claunch-c2k7k.1.1).
            if cwd in self._boardless:
                return False
            # Unresolved ids keep a board due, but not on every pass: the
            # board may never list them, and retrying it each tick would
            # read one board forever and starve the rest (claunch-c2k7k.1
            # review).
            missed = self._title_miss.get(cwd)
            return missed is None or now - missed >= TITLES_RETRY

        due = [(cwd, ids) for cwd, ids in sorted(wanted.items()) if is_due(cwd, ids)]
        # One board per pass (claunch-c2k7k.1), taken round-robin: the pass
        # after this one starts past the board just read, so a permanently
        # due board cannot hold the front of the alphabetical order forever.
        if due:
            later = [item for item in due if item[0] > self._title_cursor]
            cwd, ids = (later or due)[0]
            self._title_cursor = cwd
            # Stamped before the read, so a failed read is not retried on the
            # next pass: it waits the retry window when the ids were still
            # unresolved, and the TTL when an earlier read had resolved them.
            self._titled_cwds[cwd] = now
            try:
                rows = await self._issues(cwd)
            except Exception:  # noqa: BLE001 - labels only
                log.debug("context tree: no issue titles for %r", cwd, exc_info=True)
                # A failed read says nothing about the board: it is not the
                # "no board" answer, and the retry window still applies.
                rows = []
            if rows is None:
                # The directory files on no board (claunch-c2k7k.1.1).
                self._boardless.add(cwd)
                self._title_miss.pop(cwd, None)
            else:
                self._boardless.discard(cwd)
                for row in rows:
                    if isinstance(row, dict) and row.get("id"):
                        self._titles[str(row["id"])] = str(row.get("title") or "")
                if ids <= self._titles.keys():
                    self._title_miss.pop(cwd, None)
                else:
                    self._title_miss[cwd] = now

    # one pass ------------------------------------------------------------- #
    async def tick(self, cfg: Optional[Dict[str, Any]] = None, *,
                   bundles: bool = True, llm: bool = True) -> Dict[str, Any]:
        """Place what is unplaced, file the new touches, settle the stack and
        refresh the group summaries that are due. One pass at a time.

        ``llm=False`` is the pass that calls nothing outside the daemon: the
        issue and spawn rules, the touches and the stack. The topic rule
        (Jev) and the group summaries (the ``llm:`` backend) are left out.
        It is what the clock runs while the ``ctxsum`` setting is off."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if cfg is None:
                cfg = await asyncio.to_thread(store.daemon_config)
            now = time.time()
            infos = self.infos()
            await self.refresh_titles(infos, now)
            out: Dict[str, Any] = {
                "sessions": len(infos),
                "placed": await asyncio.to_thread(self.place_by_rules, infos, now),
                "topics": await self.place_topics(infos, cfg, now) if llm else None,
                "touches": await asyncio.to_thread(self.derive_touches, infos, now),
                "stack": await asyncio.to_thread(self.advance_stack, infos, cfg, now),
            }
            if bundles and llm:
                out["bundles"] = await self.refresh_bundles(cfg, now, infos=infos)
            return out


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _flag(request: web.Request, name: str, default: bool = True) -> bool:
    value = request.query.get(name)
    if value is None or value == "":
        return default
    return value.lower() not in ("0", "false", "no", "off")


async def _body(request: web.Request) -> Optional[Dict[str, Any]]:
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, UnicodeError):
        return None
    return body if isinstance(body, dict) else None


async def _guard(work) -> web.Response:
    try:
        return web.json_response(await work())
    except TreeError as exc:
        return _error(str(exc), exc.status)
    except (store.StoreError, ctxsum_store.LedgerError) as exc:
        return _error(str(exc), 500)


async def h_tree(request: web.Request) -> web.Response:
    tree: Tree = request.app["ctxsum_tree"]

    async def work():
        cfg = await asyncio.to_thread(store.daemon_config)
        infos = tree.infos()
        return await asyncio.to_thread(
            lambda: tree.view(request.query.get("view") or "unified", cfg, now=time.time(),
                              prune_branches=_flag(request, "prune"),
                              flatten_groups=_flag(request, "flatten"),
                              quiet=_flag(request, "quiet", False), infos=infos))
    return await _guard(work)


async def h_refresh(request: web.Request) -> web.Response:
    """One pass now. It follows the ``ctxsum`` setting as the clock does:
    off, it is the pass that calls nothing outside the daemon (no Jev, no
    LLM), and nothing in the body turns those calls on. ``{"bundles":
    false}`` leaves the group summaries."""
    tree: Tree = request.app["ctxsum_tree"]
    body = await _body(request)
    if body is None:
        return _error("body must be a JSON object")

    async def work():
        cfg = await asyncio.to_thread(store.daemon_config)
        return {"result": await tree.tick(
            cfg, bundles=body.get("bundles", True) is not False,
            llm=bool(cfg.get(FEATURE)))}
    return await _guard(work)


async def h_move(request: web.Request) -> web.Response:
    tree: Tree = request.app["ctxsum_tree"]
    body = await _body(request)
    if body is None or not isinstance(body.get("node"), str) or not body["node"]:
        return _error("body must be a JSON object with 'node'")
    for key in ("parent", "new_group", "label"):
        if body.get(key) is not None and not isinstance(body[key], str):
            return _error(f"'{key}' must be a string")
    infos = tree.infos()
    return await _guard(lambda: asyncio.to_thread(
        lambda: tree.move(body["node"], body.get("parent"), now=time.time(),
                          new_group=body.get("new_group"), label=body.get("label"),
                          infos=infos)))


async def h_bundle(request: web.Request) -> web.Response:
    tree: Tree = request.app["ctxsum_tree"]
    body = await _body(request)
    if body is None or not isinstance(body.get("node"), str) or not body["node"]:
        return _error("body must be a JSON object with 'node'")
    return await _guard(lambda: tree.bundle(
        str(body.get("view") or "unified"), body["node"], force=bool(body.get("force"))))


async def h_touch(request: web.Request) -> web.Response:
    tree: Tree = request.app["ctxsum_tree"]
    body = await _body(request)
    if body is None or not isinstance(body.get("session"), str) or not body["session"]:
        return _error("body must be a JSON object with 'session'")
    at = body.get("at")
    if at is not None and (isinstance(at, bool) or not isinstance(at, (int, float))):
        return _error("'at' must be epoch seconds")

    async def work():
        cfg = await asyncio.to_thread(store.daemon_config)
        infos = tree.infos()
        return await asyncio.to_thread(
            tree.touch, body["session"], str(body.get("kind") or "open"), at, cfg,
            time.time(), infos)
    return await _guard(work)


def install(app, summarizer) -> Tree:
    """The routes and the tree service (``app["ctxsum_tree"]``). The clock
    that runs its passes is :class:`ctxsum.ContextSummaryClock`."""
    async def issues(cwd: str) -> Optional[List[dict]]:
        # ``None`` for "this directory files on no board" -- the rotation
        # drops such a cwd until its TTL instead of re-reading it
        # (claunch-c2k7k.1.1). An empty list would say "board with no rows".
        board = app.get("beads")
        if board is None:
            return None
        from . import beads
        root = await asyncio.to_thread(beads._board_root, cwd)
        if root is None:
            return None
        return await board.issues_or_stale(root)

    tree = Tree(lambda: summarizer.ledger, lambda: app["manager"].list(), issues)
    app["ctxsum_tree"] = tree
    app.router.add_get("/api/ctxsum/tree", h_tree)
    app.router.add_post("/api/ctxsum/tree/refresh", h_refresh)
    app.router.add_post("/api/ctxsum/tree/move", h_move)
    app.router.add_post("/api/ctxsum/tree/bundles", h_bundle)
    app.router.add_post("/api/ctxsum/touch", h_touch)
    return tree
