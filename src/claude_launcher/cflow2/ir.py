"""The cflow v2 intermediate representation: a hierarchical statechart.

The surface syntax (``frontend``) compiles into this; the runtime, the static
checker, the dashboard and the prompt renderer read only this. It is plain
data -- every value round-trips through JSON -- so a run snapshots it once
(``chart.json``) and is never re-interpreted against an edited definition.

Spec: ``docs/cflow-v2.md`` section 3.

Node types and their statechart reading:

=========  ==========================================  ======================
type       statechart                                  fields (beyond common)
=========  ==========================================  ======================
task       atomic state                                title, prompt, text_id,
                                                       done_when, verify, ask,
                                                       needs, returns, effects,
                                                       paths, budget, rules,
                                                       strict_budget
seq        compound state, children in order           children, pass_prev
cond       compound state with guarded transitions     branches[{guard, child}]
choose     external choice                             prompt, chooser,
                                                       require_reason,
                                                       options[{name,
                                                       description, guard,
                                                       child}]
loop       compound state with a self transition       mode, guard, max, child,
                                                       between, every, items,
                                                       as_name, parallel, carry
concurrent concurrent regions (old key: par)         branches{name: child},
                                                       settle
timeout    compound state with a timed transition      child, seconds, else_child
try        compound state with outcome transitions     child, catch{outcome:
                                                       child}, finally_child
wait       atomic state waiting on the outside         probe, poll, seconds,
                                                       describe
group      dynamic parallel region                     name, child, member,
                                                       limit, settle
control    a transition out of the enclosing scope     op, target, outcome,
                                                       value
scope      an inlined ``call``                         proc, child, with_
=========  ==========================================  ======================

Common to every node: ``id``, ``type``, ``parent``, ``src`` (``file:line``),
``label`` (the author's name, if any), ``executor`` (a delegation point when
non-empty), ``needs``, ``budget``, ``bind``, ``on`` (outcome -> node id of a
``control`` node or a subtree).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

#: Bumped when a stored ``chart.json`` would no longer read the same.
IR_VERSION = 1

#: The surface format this package compiles (the ``cflow:`` key's value).
FORMAT_VERSION = 2

KIND_WORKFLOW = "workflow"
KIND_PROCEDURE = "procedure"
#: Included only: fragments, rules, procedures and type declarations, no body.
KIND_LIBRARY = "library"
KINDS = (KIND_WORKFLOW, KIND_PROCEDURE, KIND_LIBRARY)

T_TASK = "task"
T_SEQ = "seq"
T_COND = "cond"
T_CHOOSE = "choose"
T_LOOP = "loop"
T_CONCURRENT = "concurrent"
T_TIMEOUT = "timeout"
T_TRY = "try"
T_WAIT = "wait"
T_GROUP = "group"
T_CONTROL = "control"
T_SCOPE = "scope"
#: An engine-issued dynamic call (docs 2.17.1, claunch-az237.11.1): the
#: engine starts the procedure itself -- no driver turn -- and, with
#: ``async``, the node ends at once and leaves a handle its block awaits.
T_INVOKE = "invoke"
#: The join of ``invoke async`` handles of the same block (docs 2.17.1).
T_AWAIT = "await"
#: A critical section (docs 2.17.2, claunch-az237.11.2): the body runs while
#: the block instance holds a named key of the machine's resource table.
T_MUTEX = "mutex"
NODE_TYPES = (
    T_TASK, T_SEQ, T_COND, T_CHOOSE, T_LOOP, T_CONCURRENT, T_TIMEOUT, T_TRY,
    T_WAIT, T_GROUP, T_CONTROL, T_SCOPE, T_INVOKE, T_AWAIT, T_MUTEX,
)
#: ``mutex.scope`` values: what qualifies the key (docs 2.17.2).
MUTEX_SCOPES = ("run", "session", "repo", "machine")
#: Outcomes of a ``mutex`` block that did not run its body: an enclosing
#: block of the same run holds the key, or the wait ran out (or would have
#: closed a wait-graph cycle) with no ``else``.
OUTCOME_LOCK_REENTRY = "lock_reentry"
OUTCOME_LOCK_TIMEOUT = "lock_timeout"
#: ``invoke`` modes: ``auto`` forks when the callee is forkable, ``fork``
#: asks for a fork (a callee that is not forkable runs inline, recorded as a
#: fallback), ``inline`` never forks.
INVOKE_MODES = ("auto", "fork", "inline")
#: ``invoke`` fail policies: ``value`` turns a callee's non-ok result into
#: ``ok`` with ``{ok: false, reason}``; ``raise`` passes the outcome on.
INVOKE_FAIL_VALUE = "value"
INVOKE_FAIL_RAISE = "raise"
INVOKE_FAILS = (INVOKE_FAIL_VALUE, INVOKE_FAIL_RAISE)
#: Node types an agent (or the outside) completes; everything else is
#: completed by the engine from its children.
ATOMIC_TYPES = (T_TASK, T_WAIT)

LOOP_WHILE = "while"
LOOP_UNTIL = "until"
LOOP_FOREACH = "foreach"
LOOP_RETRY = "retry"
LOOP_MODES = (LOOP_WHILE, LOOP_UNTIL, LOOP_FOREACH, LOOP_RETRY)

SETTLE_ALL = "all"                # every branch ok; first non-ok fails fast
SETTLE_ALL_SETTLED = "allSettled" # wait for every branch, whatever outcome
SETTLE_RACE = "race"              # first branch to finish decides
SETTLE_ANY = "any"                # first ok decides; all non-ok -> fail
SETTLE_QUORUM = "quorum"          # spelled quorum:K -- K ok decide
SETTLE_MODES = (SETTLE_ALL, SETTLE_ALL_SETTLED, SETTLE_RACE, SETTLE_ANY, SETTLE_QUORUM)

# A group's ``limit_counts`` (claunch-z6uif): what its ``limit`` counts.
# ``all`` (the default, also the meaning when the key is absent): every member
# forked so far. ``live``: the members still running -- a finished member
# frees its place, and its ``with``/result leave the run state (the journal
# keeps them) with the finished calls it made; the group's settle reads a
# tally of the finished outcomes instead of the member list.
LIMIT_COUNTS_ALL = "all"
LIMIT_COUNTS_LIVE = "live"
LIMIT_COUNTS = (LIMIT_COUNTS_ALL, LIMIT_COUNTS_LIVE)

CTL_CONTINUE = "continue"
CTL_BREAK = "break"
CTL_RAISE = "raise"
CTL_RETURN = "return"
CTL_END = "end"
CONTROL_OPS = (CTL_CONTINUE, CTL_BREAK, CTL_RAISE, CTL_RETURN, CTL_END)
#: A ``return``'s ``target`` when it ends the run itself: a return written in
#: a workflow body and spliced into a procedure (docs 2.2, block params).
#: Other returns name their call's scope node, or carry no target (the
#: nearest enclosing scope).
RETURN_RUN = "$run"

EXEC_INLINE = "inline"
EXEC_SUBAGENT = "subagent"
EXEC_SESSION = "session"
#: A quick-fork of the run's driver: a child session that starts with a copy
#: of the driver's whole conversation and stands in the driver's own
#: checkout (docs/cflow-v2.md 6.4, claunch-dm09i.1).
EXEC_FORK = "fork"
#: The engine itself runs the node: its ``do:`` steps (``run``, ``set`` ...)
#: execute at enter and the node is finished with outcome ``ok`` -- no agent
#: turn, no delegation (docs/cflow-v2.md 6.5, claunch-vrlus.1).
EXEC_ENGINE = "engine"
EXECUTORS = (EXEC_INLINE, EXEC_SUBAGENT, EXEC_SESSION, EXEC_FORK, EXEC_ENGINE)
#: Executors whose delegate is a child session the daemon starts.
SESSION_EXECUTORS = (EXEC_SESSION, EXEC_FORK)
#: Executors a definition or a snapshotted run may still name but the engine
#: no longer has (claunch-xjbrh removed ``headless``): the frontend drops
#: them with a warning and a loaded IR drops them silently, so a stale copy
#: (a global-layer workflow, an old run) falls through to its next executor
#: instead of failing to compile.
REMOVED_EXECUTORS = ("headless",)
#: Node types saved in a run's chart snapshot under an older spelling
#: (claunch-u7zh7.2 renamed ``par`` to :data:`T_CONCURRENT`): a loaded IR
#: reads them as the current type, so snapshots taken before the rename keep
#: walking their children and entering their runtime branches.
LEGACY_TYPES = {"par": T_CONCURRENT}


def delegated(executor: Optional[List[str]]) -> bool:
    """Whether a node with this ``executor`` list is handed to somebody else.

    ``inline`` and ``engine`` both run where the definition runs: a driver
    reads the task, or the engine executes its ``do:`` steps itself."""
    return bool(executor) and executor != [EXEC_INLINE] and EXEC_ENGINE not in executor

CHOOSER_AGENT = "agent"
CHOOSER_USER = "user"
CHOOSERS = (CHOOSER_AGENT, CHOOSER_USER)

#: The answerers a ``choose`` may name in ``chooser``. ``agent`` and ``user``
#: are the two the engine has always had; ``parent`` is the driving session's
#: parent, which the engine let answer a ``chooser: user`` gate anyway
#: (claunch-vjp4y) without any definition saying so. Naming it makes the
#: grant visible where it is decided (claunch-rbn72.3).
CHOOSER_PARENT = "parent"
CHOOSER_PARTS = (CHOOSER_AGENT, CHOOSER_USER, CHOOSER_PARENT)


def chooser_set(node: Any) -> frozenset:
    """The answerers a ``choose`` node names, as a set of
    :data:`CHOOSER_PARTS` members.

    ``chooser`` takes a name or a list of names (``chooser: [user, parent]``),
    because a gate's answerers had no spelling until claunch-rbn72.3: a
    ``chooser: user`` gate was the person's and the parent's, and the
    parent's half was the engine's implicit habit rather than the
    definition's word. Every reader goes through here -- a raw
    ``node.get("chooser")`` comparison reads the list as "not user" and
    quietly closes the gate.

    The scalar spellings keep the meaning they have always had, so a
    definition or a global-layer copy written before this change behaves
    exactly as it did:

    * ``agent`` -- the driver. ``chooser_set`` returns ``{agent}`` for it.
      The driver's parent may also pick through ``flow_select`` without
      being in the set: ``runtime._select_check`` lets a parent through
      on a gate whose set holds ``agent`` (claunch-rbn72.3.1).
    * ``user`` -- the person **and** the parent: the hierarchy's safety net
      (user decision, thread th-2b312a option A). Writing it as
      ``[user, parent]`` says the same thing and documents it.

    The list spelling is a complete statement of who may answer, not an
    addition to the scalar meaning: ``[user]`` is the person alone, which the
    scalar cannot say, and ``[parent]`` is the parent alone (a gate the driver
    hands up without waiting for a person). That is the whole point of the
    spelling -- before it, "a person, not the parent" was unsayable.

    An unknown member is dropped rather than raised here: the frontend is
    where a definition's spelling is validated, and a loaded IR must keep
    running a snapshot even if a part is later withdrawn."""
    # Both a compiled ``Node`` (props behind ``.get``) and a raw mapping (a
    # chart read back from a run file, a test's literal) are accepted; a
    # ``Node`` is a dataclass, not a mapping, so ``isinstance(x, Mapping)``
    # alone would read every compiled choice as ``agent``.
    raw = node.get("chooser") if hasattr(node, "get") else None
    if raw is None:
        raw = CHOOSER_AGENT
    if isinstance(raw, (list, tuple)):
        out = {str(name or "").strip().lower() for name in raw}
        out &= set(CHOOSER_PARTS)
        return frozenset(out or {CHOOSER_AGENT})
    part = str(raw or "").strip().lower()
    if part == CHOOSER_USER:
        # the scalar keeps its parent door (see the docstring)
        return frozenset({CHOOSER_USER, CHOOSER_PARENT})
    if part == CHOOSER_PARENT:
        return frozenset({CHOOSER_PARENT})
    return frozenset({CHOOSER_AGENT})


def chooser_name(node: Any) -> str:
    """One name for a ``chooser``, for the surfaces that carry a single
    string (the run payload the dashboard, the clock and the thread gates
    read).

    ``user`` wins over ``parent`` over ``agent``: the question this string
    answers everywhere is "may a person take it", and a gate a person may
    take must read as theirs however else it is spelled. The exact set
    travels beside it as ``choosers`` for a surface that needs it."""
    parts = chooser_set(node)
    for name in (CHOOSER_USER, CHOOSER_PARENT, CHOOSER_AGENT):
        if name in parts:
            return name
    return CHOOSER_AGENT


#: Default of the top-level ``max_visits`` (``chart.meta['max_visits']``): how
#: many times one node may be entered over a whole run before the run holds
#: for a person (reason ``visit_limit``), whatever loop got it there.
DEFAULT_MAX_VISITS = 200

#: Seconds between a recurring run's end and the auto start of its next round
#: when ``recur.min_gap`` is not given (docs 2.1, recur).
RECUR_MIN_GAP_DEFAULT = 60.0

#: A task's ``restart`` command runs one of these scripts and nothing else
#: (docs 2.2, restart): the script path, optionally behind an interpreter and
#: its flags. The daemon runs it with its own rights, so an agent-written
#: definition must not name an arbitrary command.
RESTART_SCRIPTS = ("tools/restart_live.sh", "tools/restart_live.ps1")
#: Interpreters a restart command may name, and the only flags each may take
#: (a flag mapped to True takes one value). No ``-c``/``-Command``: those run
#: text that is not the script.
RESTART_INTERPRETERS: Dict[str, Dict[str, bool]] = {
    "bash": {}, "sh": {},
    **{name: {"-noprofile": False, "-noninteractive": False, "-nologo": False,
              "-executionpolicy": True, "-file": False}
       for name in ("pwsh", "pwsh.exe", "powershell", "powershell.exe")},
}
_RESTART_SHELL_CHARS = set(";&|`$<>()\n\r")


def restart_refusal(command: str) -> Optional[str]:
    """``None`` when ``command`` runs an allowed restart script; otherwise
    the reason it is refused. Allowed: ``[<interpreter> [flag [value]]...]
    <script> [args]`` -- the script one of :data:`RESTART_SCRIPTS` (``./``
    prefix allowed), the flags those :data:`RESTART_INTERPRETERS` lists for
    the interpreter, and no shell operator anywhere."""
    text = str(command or "").strip()
    if not text:
        return "is empty"
    if any(c in _RESTART_SHELL_CHARS for c in text):
        return "may not contain shell operators (; & | ` $ < > ( ))"
    words = text.split()
    i = 0
    flags = RESTART_INTERPRETERS.get(words[0].lower())
    if flags is not None:
        i = 1
        while i < len(words) and words[i].startswith("-"):
            flag = words[i].lower()
            if flag not in flags:
                return f"may not pass {words[i]} to {words[0]} (allowed: {', '.join(flags) or 'none'})"
            i += 2 if flags[flag] else 1
    if i < len(words) and _restart_script(words[i]) is not None:
        return None
    return ("must run one of " + ", ".join(RESTART_SCRIPTS)
            + " (optionally behind an interpreter); got " + repr(text))


def _restart_script(word: str) -> Optional[str]:
    w = word[2:] if word.startswith("./") else word
    w = w.replace("\\", "/")
    return w if w in RESTART_SCRIPTS else None


#: The outcome a node reports when nothing more specific is declared.
OUTCOME_OK = "ok"
#: The outcome the engine assigns when something failed (a delegate that
#: returned nothing usable, an ``ensures`` that did not hold, a timeout).
OUTCOME_FAIL = "fail"
OUTCOME_TIMEOUT = "timeout"
#: A ``wait`` whose probe could not decide (exit code other than 0/1)
#: ``undecided_max`` times in a row.
OUTCOME_UNDECIDABLE = "undecidable"
#: A probing ``wait`` with ``wake`` that a matching mesh message ended before
#: its probe held (claunch-az237.16): the probe ran once more on arrival and
#: still did not hold.
OUTCOME_WOKEN = "woken"

#: Effect vocabulary. Free-form strings are allowed (``a.b``), these are the
#: ones the checker and the fallback planner know about.
EFFECT_FS_READ = "fs.read"
EFFECT_FS_WRITE = "fs.write"
EFFECT_GIT_COMMIT = "git.commit"
EFFECT_GIT_MERGE = "git.merge"
EFFECT_GIT_PUSH = "git.push"
EFFECT_BOARD_WRITE = "board.write"
EFFECT_TEST_RUN = "test.run"
EFFECT_SESSION_SPAWN = "session.spawn"
#: Effects that do not change anything outside the delegate -- a node whose
#: effects are all in this set is a read-only delegation (doc 6.4).
READ_ONLY_EFFECTS = frozenset({EFFECT_FS_READ, EFFECT_TEST_RUN})
EFFECT_GIT_BRANCH = "git.branch"
EFFECT_GIT_REBASE = "git.rebase"
#: A node that makes its own tree (a new linked worktree) and works there
#: (claunch-fnu6g C): it does not write the tree it starts in, so it is not a
#: tree write. The node-entry check (claunch-fnu6g.2) exempts it and compares
#: the original tree's HEAD, branch and index when it ends.
EFFECT_GIT_WORKTREE = "git.worktree"
#: ``ask option by: user`` (claunch-fnu6g E): the option is a person's alone.
#: The engine refuses it to any answerer that is not a person and records the
#: refusal; the status payload carries the key so a UI can mark it.
OPTION_BY_USER = "user"
#: Effects that write the session's working tree (claunch-fnu6g D1). A run
#: with a node declaring one needs a read-write (``rw``) session. Kept apart
#: from :data:`READ_ONLY_EFFECTS`, which answers another question (is a
#: delegation read-only) and counts board/mesh writes as writes.
TREE_WRITE_EFFECTS = frozenset({
    EFFECT_FS_WRITE, EFFECT_GIT_COMMIT, EFFECT_GIT_BRANCH, EFFECT_GIT_REBASE,
    EFFECT_GIT_MERGE, EFFECT_GIT_PUSH,
})
#: ``fs.write:<scope>`` scopes that live outside the working tree: the report
#: store and the session scratch directory. Any other scope -- a path, a
#: glob, a name not listed here -- is a tree write.
TREE_OUTSIDE_SCOPES = frozenset({"reports", "scratch"})
#: A session's permission and a run's requirement (claunch-fnu6g B, C).
ACCESS_RO = "ro"
ACCESS_RW = "rw"
ACCESS_VALUES = (ACCESS_RO, ACCESS_RW)

_EFFECT_RE = re.compile(r"^([^:()]+)(?::(.+)|\((.*)\))?$")


def effect_parts(effect: str) -> Tuple[str, Optional[str]]:
    """``fs.write:reports`` / ``fs.write(reports)`` -> (``fs.write``, ``reports``);
    the same split as :func:`cflow2.check.split_effect`."""
    m = _EFFECT_RE.match(str(effect).strip())
    if not m:
        return str(effect).strip(), None
    target = m.group(2) if m.group(2) is not None else m.group(3)
    return m.group(1).strip(), (target.strip() if target else None)


def writes_tree(effect: str) -> bool:
    """Whether one declared effect writes the working tree (claunch-fnu6g C)."""
    name, scope = effect_parts(effect)
    if name not in TREE_WRITE_EFFECTS:
        return False
    return not (name == EFFECT_FS_WRITE and scope in TREE_OUTSIDE_SCOPES)


#: The gate a plan wait polls: ``claunch gate plan-waiting`` answers whether
#: the session's plan still holds something for the user (claunch-rzepk).
#: A decision saved in the pane answers it, so that one wait is measured at
#: once instead of at its next poll (``runtime.wait_tick``'s ``probe_now``,
#: claunch-1uvx5.11).
PLAN_WAIT_GATE = "plan-waiting"


def probe_words(probe: Any) -> List[str]:
    """A compiled probe as its words.

    ``wait.probe`` is a command string or an argv list (``frontend._command``)
    and the chart keeps it as written, so every reader of what a probe means
    splits it here."""
    if isinstance(probe, str):
        return probe.split()
    if isinstance(probe, (list, tuple)):
        return [str(x) for x in probe]
    return []


def is_plan_wait(node: Any) -> bool:
    """Whether this wait node polls the plan-waiting gate.

    Matched on the probe, not on the node id: an id belongs to one workflow,
    while the command says what the wait means. Both readers go through here
    -- the rail (a run stopped on it is owed the person a card,
    ``daemon/cflow2_web``) and the clock (a saved decision re-measures that
    one wait, ``cflow2/runtime.wait_tick``) -- so the two cannot drift."""
    words = probe_words(node.get("probe") if hasattr(node, "get") else None)
    if "gate" not in words:
        return False
    at = words.index("gate")
    return at + 1 < len(words) and words[at + 1] == PLAN_WAIT_GATE


def node_access(node: "Node") -> Tuple[str, List[str]]:
    """``(access, effects)`` one node needs: its ``requires:`` when declared,
    else ``rw`` when an effect writes the tree. ``effects`` are the tree-write
    effects found (also under an override, so a report can show them)."""
    found = [str(e) for e in node.get("effects") or [] if writes_tree(e)]
    declared = node.get("requires")
    if declared in ACCESS_VALUES:
        return declared, found
    return (ACCESS_RW if found else ACCESS_RO), found


def required_access(chart: "Chart") -> Dict[str, Any]:
    """What a run of ``chart`` needs of its driver (claunch-fnu6g C, D1).

    ``access`` is ``rw`` when a node needs ``rw`` (its effects or its own
    ``requires:``), else ``ro``; a workflow-level ``requires:`` overrides the
    whole computation. ``by`` lists ``{node, label, effects}`` for each node
    that needs ``rw`` -- the evidence a refusal names -- and ``declared`` is
    the workflow-level override (None when computed).
    """
    by: List[Dict[str, Any]] = []
    for node in chart.walk():
        access, effects = node_access(node)
        if access == ACCESS_RW:
            by.append({"node": node.id, "label": node.label or node.id,
                       "effects": effects, "requires": node.get("requires")})
    declared = chart.meta.get("requires")
    if declared in ACCESS_VALUES:
        return {"access": declared, "declared": declared, "by": by}
    return {"access": ACCESS_RW if by else ACCESS_RO, "declared": None, "by": by}


class IRError(Exception):
    """A chart that does not hold together (raised by :func:`validate`)."""


@dataclass
class Node:
    id: str
    type: str
    parent: Optional[str] = None
    src: str = ""
    label: str = ""
    executor: List[str] = field(default_factory=list)
    needs: List[str] = field(default_factory=list)
    budget: Optional[Dict[str, Any]] = None
    bind: Optional[str] = None
    #: outcome -> node id (a ``control`` node or any subtree root)
    on: Dict[str, str] = field(default_factory=dict)
    #: type-specific fields, kept in one mapping so the dataclass does not
    #: grow a field per node type; :data:`FIELDS` names what each type holds.
    props: Dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.props.get(key, default)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id, "type": self.type}
        if self.parent is not None:
            out["parent"] = self.parent
        for key in ("src", "label"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.executor:
            out["executor"] = list(self.executor)
        if self.needs:
            out["needs"] = list(self.needs)
        if self.budget:
            out["budget"] = dict(self.budget)
        if self.bind:
            out["bind"] = self.bind
        if self.on:
            out["on"] = dict(self.on)
        out.update(self.props)
        return out

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Node":
        common = {"id", "type", "parent", "src", "label", "executor", "needs",
                  "budget", "bind", "on"}
        node_type = str(raw["type"])
        return cls(
            id=str(raw["id"]),
            type=LEGACY_TYPES.get(node_type, node_type),
            parent=raw.get("parent"),
            src=str(raw.get("src") or ""),
            label=str(raw.get("label") or ""),
            executor=[ex for ex in (raw.get("executor") or [])
                      if ex not in REMOVED_EXECUTORS],
            needs=list(raw.get("needs") or []),
            budget=dict(raw["budget"]) if raw.get("budget") else None,
            bind=raw.get("bind"),
            on=dict(raw.get("on") or {}),
            props={k: v for k, v in raw.items() if k not in common},
        )


#: Type -> the keys of ``props`` that hold child node ids (single id, list of
#: ids, or mapping of name -> id). The walkers below read only this table.
CHILD_KEYS: Dict[str, Tuple[str, ...]] = {
    T_TASK: (),
    T_SEQ: ("children",),
    T_COND: ("branches",),
    T_CHOOSE: ("options",),
    T_LOOP: ("child", "between"),
    T_CONCURRENT: ("branches",),
    T_TIMEOUT: ("child", "else_child"),
    T_TRY: ("child", "catch", "finally_child"),
    T_WAIT: (),
    T_GROUP: ("child", "member"),
    T_CONTROL: (),
    T_SCOPE: ("child",),
    T_INVOKE: (),
    T_AWAIT: (),
    T_MUTEX: ("child", "else_child"),
}


class LazyNodes(MutableMapping):
    """``Chart.nodes`` read back from JSON: each :class:`Node` is built the
    first time it is looked up.

    A run snapshot holds every node of its workflow (~800 for improv-worker-v2)
    while one pass of the daemon's clock looks up only the active instances'
    nodes (11-13 in the runs measured on 2026-10-26). Building all of them was
    most of a chart read: the clock re-read each live run's chart on every
    pass, and :class:`Node` construction was 132 of the 184 py-spy samples
    under those reads (``json.loads`` 26). Iterating ``values()``/``items()``
    still builds every node, as before.

    The shape every node needs (a mapping with ``id`` and ``type``) is checked
    here, so a damaged snapshot still fails where it is read. A chart shared
    between readers (:func:`..checkpoint.read_chart`) builds into one mapping:
    ``setdefault`` keeps the first node built when two threads race.
    """

    __slots__ = ("_raw", "_built")

    def __init__(self, raw: Dict[str, Any]) -> None:
        for nid, node in raw.items():
            if not isinstance(node, dict):
                raise IRError(f"node {nid!r} is not a mapping")
            if "id" not in node or "type" not in node:
                raise KeyError("id" if "id" not in node else "type")
        #: id -> its raw mapping, or None once a node was assigned directly;
        #: the key order is the chart's.
        self._raw: Dict[str, Optional[Dict[str, Any]]] = dict(raw)
        self._built: Dict[str, Node] = {}

    def __getitem__(self, node_id: str) -> Node:
        node = self._built.get(node_id)
        if node is None:
            node = self._built.setdefault(node_id, Node.from_dict(self._raw[node_id]))
        return node

    def __setitem__(self, node_id: str, node: Node) -> None:
        self._built[node_id] = node
        self._raw[node_id] = None

    def __delitem__(self, node_id: str) -> None:
        del self._raw[node_id]
        self._built.pop(node_id, None)

    def __iter__(self) -> Iterator[str]:
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def __contains__(self, node_id: object) -> bool:
        return node_id in self._raw

    def labels(self) -> Iterator[str]:
        """Every node's label in chart order, without building the nodes."""
        for nid, raw in self._raw.items():
            node = self._built.get(nid)
            yield node.label if node is not None else str(raw.get("label") or "")

    def __repr__(self) -> str:
        return f"LazyNodes({len(self._raw)} nodes, {len(self._built)} built)"


@dataclass
class Chart:
    name: str
    nodes: MutableMapping[str, Node]
    root: str
    kind: str = KIND_WORKFLOW
    description: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
    returns: Dict[str, Any] = field(default_factory=dict)
    data: Dict[str, Any] = field(default_factory=dict)
    rules: Dict[str, Any] = field(default_factory=dict)
    spec: Dict[str, Any] = field(default_factory=dict)
    source: str = ""
    warnings: List[str] = field(default_factory=list)
    ir_version: int = IR_VERSION
    #: claunch-0d6c2: what this run tells its parent session (normalized by
    #: the frontend); ``{}`` when the definition declares none.
    to_parent: Dict[str, Any] = field(default_factory=dict)
    #: claunch-0d6c2: what this run receives from its child sessions.
    from_children: Dict[str, Any] = field(default_factory=dict)

    # -- access ----------------------------------------------------------
    def node(self, node_id: str) -> Node:
        try:
            return self.nodes[node_id]
        except KeyError:
            raise IRError(f"{self.name}: no node {node_id!r}") from None

    def children(self, node_id: str) -> List[str]:
        """Direct children of a node, in declaration order (``on`` targets
        included, last)."""
        node = self.node(node_id)
        out: List[str] = []
        for key in CHILD_KEYS.get(node.type, ()):
            out.extend(_ids_in(node.props.get(key)))
        out.extend(v for v in node.on.values())
        return out

    def walk(self, start: Optional[str] = None) -> Iterator[Node]:
        """Every node reachable from ``start`` (default: root), pre-order."""
        seen = set()
        stack = [start or self.root]
        while stack:
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            node = self.node(nid)
            yield node
            stack.extend(reversed(self.children(nid)))

    def tasks(self) -> List[Node]:
        return [n for n in self.walk() if n.type == T_TASK]

    def ancestors(self, node_id: str) -> List[str]:
        out: List[str] = []
        cur = self.node(node_id).parent
        while cur is not None:
            out.append(cur)
            cur = self.node(cur).parent
        return out

    def labels(self) -> Iterator[str]:
        """Every node's label, in chart order (unbuilt nodes stay unbuilt)."""
        if isinstance(self.nodes, LazyNodes):
            return self.nodes.labels()
        return (n.label for n in self.nodes.values())

    def by_label(self, label: str) -> Optional[Node]:
        for node in self.nodes.values():
            if node.label == label or node.id == label:
                return node
        return None

    def delegation_points(self) -> List[Node]:
        return [n for n in self.walk() if delegated(n.executor)]

    # -- serialisation ---------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "ir_version": self.ir_version,
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "meta": dict(self.meta),
            "params": self.params,
            "returns": self.returns,
            "data": self.data,
            "rules": self.rules,
            "spec": self.spec,
            "source": self.source,
            "warnings": list(self.warnings),
            "root": self.root,
            "nodes": {nid: n.to_dict() for nid, n in self.nodes.items()},
            **({"to_parent": self.to_parent} if self.to_parent else {}),
            **({"from_children": self.from_children} if self.from_children else {}),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=1, sort_keys=False)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Chart":
        version = int(raw.get("ir_version") or 0)
        if version != IR_VERSION:
            raise IRError(
                f"chart {raw.get('name')!r} has ir_version {version}; this "
                f"build reads {IR_VERSION}"
            )
        return cls(
            name=str(raw["name"]),
            kind=str(raw.get("kind") or KIND_WORKFLOW),
            description=str(raw.get("description") or ""),
            meta=dict(raw.get("meta") or {}),
            params=dict(raw.get("params") or {}),
            returns=dict(raw.get("returns") or {}),
            data=dict(raw.get("data") or {}),
            rules=dict(raw.get("rules") or {}),
            spec=dict(raw.get("spec") or {}),
            source=str(raw.get("source") or ""),
            warnings=list(raw.get("warnings") or []),
            root=str(raw["root"]),
            nodes=LazyNodes(raw.get("nodes") or {}),
            to_parent=dict(raw.get("to_parent") or {}),
            from_children=dict(raw.get("from_children") or {}),
        )

    @classmethod
    def from_json(cls, text: str) -> "Chart":
        return cls.from_dict(json.loads(text))


def _ids_in(value: Any) -> List[str]:
    """Child ids held by one props value (see :data:`CHILD_KEYS`)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        out: List[str] = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict) and "child" in item:
                out.extend(_ids_in(item["child"]))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_ids_in(item if not isinstance(item, dict) else item.get("child")))
        return out
    return []


def ensures_target(key: str) -> str:
    """The node part of a ``spec.ensures`` key ``<node>.<outcome>`` (a node id
    may itself hold dots, the outcome does not)."""
    return str(key).rsplit(".", 1)[0]


def subtree_nodes(chart: Chart, node_id: str) -> List[Node]:
    """The nodes a delegation of ``node_id`` runs: the node and everything
    under it, without the node's own ``on`` handlers (those run after the
    delegation returned, in the delegating run)."""
    root = chart.node(node_id)
    skip = set(root.on.values())
    out: List[Node] = [root]
    stack = [c for c in reversed(chart.children(node_id)) if c not in skip]
    seen = {node_id}
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        node = chart.node(nid)
        out.append(node)
        stack.extend(reversed(chart.children(nid)))
    return out


def subtree_is_flat(chart: Chart, node_id: str) -> bool:
    """Whether the subtree under ``node_id`` is a plain list of tasks.

    Flat: every node is a ``task`` or a ``seq``; no node below the root
    carries ``on`` or ``bind``; and no ``spec.ensures`` key targets a node
    below the root. The root's own ``on``/``bind``/``ensures`` do not count:
    the delegating run applies them when the delegation returns (the
    runtime's completion of the delegation node). A flat subtree can be
    handed to an executor as one brief whose tasks run in order; anything
    else needs the engine to drive it (doc section 7).
    """
    nodes = subtree_nodes(chart, node_id)
    inside = set()
    for node in nodes:
        if node.type not in (T_TASK, T_SEQ):
            return False
        if node.id != node_id:
            if node.on or node.bind:
                return False
            inside.add(node.id)
            if node.label:
                inside.add(node.label)
    for key in ((chart.spec or {}).get("ensures") or {}):
        if ensures_target(key) in inside:
            return False
    return True


#: The node key that opts a node in as the target of a person's forced move
#: (docs/cflow-v2.md 2.11): ``force_target: true`` on a task or a combinator.
FORCE_TARGET = "force_target"


#: Node types that give a run's driver something to do: a task to report,
#: an agent's choice to take, a group whose members are forked tasks.
DRIVER_NODE_TYPES = frozenset({"task", "choose", "group"})


def is_driver_node(node: "Node") -> bool:
    """A node the run's driver has to act on. A ``choose`` whose chooser is
    the user is a person's (or the parent's) gate, not the driver's; a
    ``quiet`` agent's choice is a door the driver may take on its own and is
    never sent to (gds-job-v2's give-up, claunch-cb3kh)."""
    if node.type not in DRIVER_NODE_TYPES:
        return False
    if node.type == "choose":
        props = node.props or {}
        if props.get("quiet"):
            return False
        return CHOOSER_AGENT in chooser_set(props)
    return True


def chart_is_passive(chart: Chart) -> bool:
    """Whether a definition has nothing for its driver to do: no task, no
    agent's choice the driver is sent to, no fork group. Such a run
    (gds-job-v2, claunch-fvbz0) moves on the engine's clock and on people's
    picks; its driver is never sent to flow_status: not by its opening, and
    not by a nudge after a person acted on the run (claunch-l0pak's optional
    budget gate). A ``quiet`` choice keeps a chart passive: the driver may
    take it with its own flow_select (gds-job-v2's give-up, claunch-cb3kh;
    a pi job session gets flow_status/flow_select from pi_tools.mjs), and
    nothing sends it there."""
    nodes = getattr(chart, "nodes", None)
    if not nodes:
        return False
    return not any(is_driver_node(n) for n in nodes.values())


def force_slot(chart: Chart, parent_id: str, child_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Where ``child_id`` sits under ``parent_id``, as a forced move would seat
    it: ``(slot, "")`` with the role the child plays and the parent's frame
    field that points at it, or ``(None, why)`` when a move cannot rebuild
    that position (a par branch or group member has siblings whose state the
    move cannot invent; a foreach body needs an item; a catch, finally,
    between or ``on`` handler needs the outcome that led there)."""
    parent = chart.node(parent_id)
    t = parent.type
    if child_id in (parent.on or {}).values():
        return None, f"{child_id} is an 'on' handler of {parent_id}"
    if t == T_SEQ:
        return {"role": "seq", "idx": list(parent.get("children") or []).index(child_id)}, ""
    if t == T_COND:
        for i, br in enumerate(parent.get("branches") or []):
            if br.get("child") == child_id:
                return {"role": "branch", "branch": i}, ""
    elif t == T_CHOOSE:
        for opt in parent.get("options") or []:
            if opt.get("child") == child_id:
                return {"role": "option", "option": opt.get("name")}, ""
    elif t == T_LOOP:
        if parent.get("child") != child_id:
            return None, f"{child_id} is the 'between' of loop {parent_id}"
        if parent.get("mode") == LOOP_FOREACH:
            return None, f"{child_id} is the body of foreach {parent_id}, which needs an item"
        return {"role": "body"}, ""
    elif t in (T_TRY, T_TIMEOUT):
        if parent.get("child") == child_id:
            return {"role": "body"}, ""
        return None, f"{child_id} is a catch/finally/else of {t} {parent_id}"
    elif t == T_SCOPE:
        return {"role": "body"}, ""
    elif t == T_MUTEX:
        return None, f"{child_id} is inside mutex {parent_id}: a move cannot take its lock"
    elif t in (T_CONCURRENT, T_GROUP):
        return None, f"{child_id} is under {t} {parent_id}, whose siblings a move cannot rebuild"
    return None, f"{child_id} cannot be seated under {t} {parent_id}"


def force_path(chart: Chart, node_id: str) -> Tuple[List[Tuple[str, Optional[Dict[str, Any]]]], List[str]]:
    """The root-to-``node_id`` chain a forced move rebuilds: ``[(node id,
    slot under its parent)]`` (the root's slot is ``None``), and the reasons
    the chain cannot be rebuilt (empty: it can). A node inside a delegated
    subtree is refused too -- that subtree runs elsewhere as a whole."""
    chain: List[str] = []
    cur: Optional[str] = node_id
    while cur is not None:
        chain.append(cur)
        cur = chart.node(cur).parent
    chain.reverse()
    out: List[Tuple[str, Optional[Dict[str, Any]]]] = [(chain[0], None)]
    problems: List[str] = []
    if len(chain) == 1:
        problems.append(f"{node_id} is the root; a move needs a node under it")
    for parent_id, child_id in zip(chain, chain[1:]):
        parent = chart.node(parent_id)
        if delegated(parent.executor):
            problems.append(f"{child_id} is inside {parent_id}, delegated to "
                            f"{'/'.join(parent.executor)}")
        slot, why = force_slot(chart, parent_id, child_id)
        if why:
            problems.append(why)
        out.append((child_id, slot))
    return out, problems


def text_id(*parts: str) -> str:
    """Content-only id of a task's text: the template, never rendered values."""
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return digest[:12]


def validate(chart: Chart) -> None:
    """Structural checks every chart must pass, whoever produced it.

    The frontend runs this on what it compiles; the runtime runs it on a
    snapshot it loads. Semantic checks (spec, effects, reachability of an
    end) live in ``check``; these are the ones without which a walker would
    misbehave.
    """
    if chart.kind not in KINDS:
        raise IRError(f"{chart.name}: unknown kind {chart.kind!r}")
    if chart.root not in chart.nodes:
        raise IRError(f"{chart.name}: root {chart.root!r} is not a node")
    for nid, node in chart.nodes.items():
        if node.id != nid:
            raise IRError(f"{chart.name}: node keyed {nid!r} says id {node.id!r}")
        if node.type not in NODE_TYPES:
            raise IRError(f"{chart.name}: node {nid!r} has unknown type {node.type!r}")
        for ex in node.executor:
            if ex not in EXECUTORS:
                raise IRError(f"{chart.name}: node {nid!r} names unknown executor {ex!r}")
        for child in chart.children(nid):
            if child not in chart.nodes:
                raise IRError(f"{chart.name}: node {nid!r} points at missing {child!r}")
            if chart.nodes[child].parent != nid:
                raise IRError(
                    f"{chart.name}: node {child!r} is a child of {nid!r} but "
                    f"says parent {chart.nodes[child].parent!r}"
                )
        if node.type == T_LOOP:
            mode = node.get("mode")
            if mode not in LOOP_MODES:
                raise IRError(f"{chart.name}: loop {nid!r} has unknown mode {mode!r}")
            if not isinstance(node.get("max"), int) or node.get("max") < 1:
                raise IRError(f"{chart.name}: loop {nid!r} needs a positive integer max")
        if node.type in (T_CONCURRENT, T_GROUP):
            settle = str(node.get("settle") or "")
            base = settle.split(":", 1)[0]
            if base not in SETTLE_MODES:
                raise IRError(f"{chart.name}: {node.type} {nid!r} has unknown settle {settle!r}")
        if node.type == T_INVOKE:
            if not node.get("procedure"):
                raise IRError(f"{chart.name}: invoke {nid!r} names no procedure")
            if node.get("mode") not in INVOKE_MODES:
                raise IRError(f"{chart.name}: invoke {nid!r} has unknown mode {node.get('mode')!r}")
            if node.get("fail") not in INVOKE_FAILS:
                raise IRError(f"{chart.name}: invoke {nid!r} has unknown fail {node.get('fail')!r}")
        if node.type == T_AWAIT:
            base = str(node.get("settle") or "").split(":", 1)[0]
            if base not in SETTLE_MODES:
                raise IRError(f"{chart.name}: await {nid!r} has unknown settle "
                              f"{node.get('settle')!r}")
            if not node.get("of"):
                raise IRError(f"{chart.name}: await {nid!r} names no handle")
        if node.type == T_MUTEX:
            if not isinstance(node.get("name"), str) or not node.get("name"):
                raise IRError(f"{chart.name}: mutex {nid!r} has no name")
            if node.get("scope") not in MUTEX_SCOPES:
                raise IRError(f"{chart.name}: mutex {nid!r} has unknown scope {node.get('scope')!r}")
            if not isinstance(node.get("wait"), (int, float)) or isinstance(node.get("wait"), bool):
                raise IRError(f"{chart.name}: mutex {nid!r} needs a wait in seconds")
        if node.type == T_CONTROL and node.get("op") not in CONTROL_OPS:
            raise IRError(f"{chart.name}: control {nid!r} has unknown op {node.get('op')!r}")
        if node.get(FORCE_TARGET):
            _, problems = force_path(chart, nid)
            if problems:
                raise IRError(f"{chart.name}: {FORCE_TARGET} {node.label or nid!r} cannot be "
                              f"a forced move's target: " + "; ".join(problems))
    reached = {n.id for n in chart.walk()}
    stray = sorted(set(chart.nodes) - reached)
    if stray:
        raise IRError(f"{chart.name}: nodes not reachable from root: {', '.join(stray)}")
