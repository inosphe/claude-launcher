"""Send a ``flow_*`` reply as what changed since the reply before it
(claunch-2ybw3.8).

Every ``flow_*`` call returns the run's status payload, brief
(:func:`mcp.brief`), and on a long run most of it is what the driver got one
call ago: completed results, run data, the same task's prompt and rules, a
collection's items. With ``daemon.flow_reply_reduce`` on, a reply names those
instead of repeating them:

* ``result`` / ``data`` -- a key whose value equals the previous reply's is
  dropped and listed in ``reply.unchanged.result`` / ``.data``;
* ``tasks`` / ``choices`` -- one whose instance was in the previous reply
  with the same content keeps only ``instance``, ``node``, ``label``,
  ``title`` and ``unchanged: true``; one opened again under a new instance
  with the same content as one sent since the last whole reply (a loop's
  next visit of a node) is left out the same way and names that instance in
  ``same_as``;
* ``collections`` -- items already sent are dropped; the collection carries
  ``unchanged_items`` and the ids of those items, ``unchanged_keys`` (its
  key field) or ``unchanged_seqs`` (the record's ``seq``) -- a collection
  whose items no id names goes out whole;
* ``inputs`` and ``context`` (the start's free text, claunch-s9f1t) --
  dropped when unchanged;
* ``calls`` / ``delegations`` (claunch-trh9f.1) -- a finished one (a call
  no longer ``running``, a delegation no longer pending, queued or running)
  that the previous reply carried the same is dropped and its ``id`` listed
  in ``reply.unchanged.calls`` / ``.delegations``; an open one, or one whose
  entry changed, goes out whole;
* a ``result`` record whose outcome and value are the same and whose
  ``same`` only grew carries ``same_added`` alone (claunch-trh9f.1).

A list of names in ``reply.unchanged`` (and a collection's
``unchanged_keys`` / ``unchanged_seqs``) longer than :data:`NAMES_MAX`
becomes ``{"count": N}``, plus ``removed`` naming what the previous reply
had and this one has not: every name the previous reply carried that this
one neither shows nor removes is unchanged. Only a delta does this, so the
driver holds the previous reply whenever it reads one.

Waits, asks and the rest stay whole.

A delta carries ``reply`` (``mode: delta``, ``unchanged``, ``note``); a
reply without ``reply`` is whole, so reducing never makes a reply larger
than the brief payload -- a delta that is not smaller goes out whole
(``not-smaller``), as does one with nothing to leave out
(``nothing-unchanged``). The reply goes out whole also when the driver
may not have the previous one: the first reply for a run in this MCP process
(``first`` -- a restarted process starts empty), a compaction verdict since
the last whole reply (``compaction``, from the daemon's estimate,
:meth:`compaction_state.Tracker.consume`, consumer ``flow:<run key>``), a
session no signal can watch or a daemon that does not answer
(``uncertain``), the caller's ``full`` (``requested``), and every
``flow_reply_full_every``-th reply (``full_every``). With the setting off
nothing here runs and the reply is the brief payload as before.

The previous reply lives in memory, per ``(cwd, scope, side, run)``: the
MCP server is one process per session.

Text ids (claunch-trh9f.2). Every task and choice that carries a ``prompt``
carries ``text_id`` too (:func:`with_text_ids`): :func:`ir.text_id` of the
rendered title, prompt and done_when -- the text the driver reads, so a
change of run data is a new id, never the old id over new words. The ids
whose text went out in full to this session are kept on disk
(:func:`sent_path`, under the session's daemon directory), so they outlive
the MCP process. A whole reply sent because the process restarted
(``first``) or as the periodic one (``full_every``) leaves out the prompt
of a task or choice whose id is in that set: it keeps ``text_id`` and
``prompt_omitted: true``, and the reply carries ``reply`` with ``mode:
full``, ``why`` and the omitted ids. A new instance's text, a new session,
and every other reason (``compaction``, ``uncertain``, ``requested``,
``tool``) get the prompt in full; ``compaction`` also forgets the set. The
driver finds the id beside its text in its conversation, or calls
``flow_status`` with ``recall`` (:func:`recall`), which answers the current
text or ``stale_id``.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .. import store
from . import ir
from claude_launcher import request_context

CONSUMER_PREFIX = "flow"

#: Tools whose reply may be reduced (the issue's list). Other flow_* tools
#: that return the status payload are always whole, and still count as the
#: driver having seen it.
DELTA_TOOLS = frozenset({
    "flow_status", "flow_report", "flow_select", "flow_call", "flow_approve", "flow_fork",
})

DEFAULT_FULL_EVERY = 8

NOTE = ("unchanged: as in your previous reply (same_as: as that instance; {count}: every "
        "name of your previous reply not shown here nor in removed; same_added: joins "
        "that record's same); full=true returns all")

#: A ``reply.unchanged`` list (or a collection's ``unchanged_keys``) longer
#: than this goes out as a count (claunch-trh9f.1).
NAMES_MAX = 8

#: A call whose callee run has not finished (runtime ``CALL_OPEN``) and the
#: delegation states that are still open (runtime ``OPEN_DELEGATION``);
#: pinned against runtime by the tests, not imported (runtime imports this
#: module's caller).
CALL_OPEN = "running"
OPEN_DELEGATION = ("pending", "queued", "running")

_lock = threading.Lock()
_cache: Dict[Tuple[str, ...], Dict[str, Any]] = {}


def reset() -> None:
    """Forget every previous reply (tests; a new process starts this way).
    The sent text ids are on disk and stay: a restart does not forget them."""
    with _lock:
        _cache.clear()
        _task_bases.clear()


# ── text ids (claunch-trh9f.2) ──

#: Whole-reply reasons after which the driver still holds the texts it was
#: sent: the MCP process restarted (its memory, not the conversation, is
#: empty) or the periodic whole reply came round.
OMIT_WHY = frozenset({"first", "full_every"})

#: Whole-reply reasons after which the conversation may have lost them.
FORGET_WHY = frozenset({"compaction"})

#: How many sent ids a session keeps (newest last); older ones are dropped,
#: and their texts simply go out in full again.
SENT_MAX = 512

SENT_FILE = "flow-text-ids.json"

ID_NOTE = ("prompt_omitted: this task's prompt went to you in full before, beside its "
           "text_id -- use that text from your conversation. If it is not there (your "
           "context was compacted), call flow_status with recall=[<text_id>]: it "
           "answers the current text, or stale_id with the ids open now")

RULE_NOTE = ("text_omitted: this rule's text went to you in full before (true) or "
             "earlier in this reply (\"above\"), beside the same text_id -- use that "
             "text. If it is not in your conversation, call flow_rule with name=<the "
             "rule's id>")

_sent_lock = threading.Lock()


def text_id_of(item: dict) -> str:
    """The id of a task's or choice's text as the driver reads it."""
    return ir.text_id(str(item.get("title") or ""), str(item.get("prompt") or ""),
                      str(item.get("done_when") or ""))


def rule_text_id(rule: dict) -> str:
    """The id of a rule's text as the driver reads it (claunch-trh9f.10)."""
    return ir.text_id("rule", str(rule.get("id") or ""), str(rule.get("text") or ""))


def _has_text(rule: Any) -> bool:
    return isinstance(rule, dict) and isinstance(rule.get("text"), str)


#: The header the compiler puts above the rule texts it appends to a prompt
#: (``frontend._RULES_HEADER``, ``inputs.RULES_HEADER``; pinned by the tests).
RULES_HEADER = "── 규칙 ──"

#: What :func:`split_rules` leaves where the rule texts were.
RULES_MARK = ("── 규칙: rules[] ({ids}) -- text beside each text_id; "
              "text_omitted: flow_rule(name=<id>) ──")


def split_rules(task: dict) -> dict:
    """``task`` with the rule texts the compiler appended to its prompt (under
    :data:`RULES_HEADER`) taken out of the prompt: each stays in ``rules`` with
    its text, where it carries an id of its own (claunch-trh9f.10). A rule
    text the section does not hold word for word (rendered differently)
    stays where it is."""
    prompt = task.get("prompt")
    rules = task.get("rules")
    if not isinstance(prompt, str) or not isinstance(rules, list):
        return task
    at = prompt.find(RULES_HEADER)
    if at < 0:
        return task
    head, tail = prompt[:at], prompt[at + len(RULES_HEADER):]
    moved: List[str] = []
    for r in rules:
        text = r.get("text") if _has_text(r) else None
        body = text.strip() if text else ""
        if body and body in tail:
            tail = tail.replace(body, "", 1)
            moved.append(str(r.get("id") or ""))
    if not moved:
        return task
    rest = "\n".join(line for line in tail.split("\n") if line.strip())
    # The line left in the section's place: the task has rules, and where.
    mark = RULES_MARK.format(ids=", ".join(moved))
    prompt = head.rstrip("\n") + "\n\n" + mark + "\n" + (f"{rest}\n" if rest else "")
    return {**task, "prompt": prompt}


def _with_rule_ids(task: dict) -> dict:
    rules = task.get("rules")
    if not isinstance(rules, list) or not any(_has_text(r) for r in rules):
        return task
    return {**task, "rules": [{**r, "text_id": rule_text_id(r)} if _has_text(r) else r
                              for r in rules]}


def with_text_ids(payload: Any) -> Any:
    """``payload`` with ``text_id`` beside every task's and choice's prompt,
    and beside every rule text a task carries."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    for field in ("tasks", "choices"):
        items = out.get(field)
        if not isinstance(items, list):
            continue
        out[field] = [_with_ids(t) if isinstance(t, dict) else t for t in items]
    return out


def _with_ids(t: dict) -> dict:
    t = split_rules(t)
    if isinstance(t.get("prompt"), str):
        t = {**t, "text_id": text_id_of(t)}
    return _with_rule_ids(t)


def _map_rules(payload: dict, fn: Callable[[dict], Optional[dict]]) -> dict:
    """``payload`` with each rule text of its tasks passed through ``fn``
    (in order; ``None`` keeps the rule as it is)."""
    out = dict(payload)
    for field in ("tasks", "choices"):
        items = out.get(field)
        if not isinstance(items, list):
            continue
        slim = []
        for t in items:
            rules = t.get("rules") if isinstance(t, dict) else None
            if not isinstance(rules, list):
                slim.append(t)
                continue
            new_rules = []
            for r in rules:
                got = fn(r) if _has_text(r) and r.get("text_id") else None
                new_rules.append(r if got is None else got)
            slim.append({**t, "rules": new_rules})
        out[field] = slim
    return out


def _rule_stub(rule: dict, how: Any) -> dict:
    return {**{k: v for k, v in rule.items() if k != "text"}, "text_omitted": how}


#: What a choice may differ in from another instance of its node and still
#: be folded onto it (claunch-trh9f.11): its id, when it opened, its prompt
#: (carried as a diff) and that prompt's text id.
FOLD_OWN = ("instance", "opened_at", "prompt", "text_id")


def _fold_shape(choice: dict) -> str:
    return json.dumps({k: v for k, v in choice.items() if k not in FOLD_OWN},
                      ensure_ascii=False, sort_keys=True)


def prompt_diff(base: str, prompt: str) -> List[str]:
    """``prompt`` as the lines that change ``base`` into it: a unified diff
    with no context lines and no file header."""
    return [line for line in difflib.unified_diff(
        base.splitlines(), prompt.splitlines(), lineterm="", n=0)
        if not line.startswith(("---", "+++"))]


def fold_choices(payload: Any, *, session: str = "") -> Any:
    """Open choices of one node that differ only in their prompt, sent once
    (claunch-trh9f.11 D3): the first that carries its prompt in this reply
    stays whole and each later one keeps its ``instance``, ``opened_at`` and
    ``text_id`` with ``same_as`` (that first instance) and ``prompt_diff``
    (:func:`prompt_diff` from its prompt). A choice whose other fields
    (options, chooser, ...) differ stays whole, and so does one whose diff
    would be no shorter than its prompt. Run on the reply as it goes out --
    after :func:`shape` -- so ``same_as`` always names a prompt this reply
    carries: a choice the delta left out or whose prompt was omitted is no
    base and is not folded.

    :func:`shape` has already recorded every prompt it let through as sent
    in full. A folded choice went out as a diff, so with ``session`` its
    text id is taken back out of that set: a later whole reply then sends
    its prompt again instead of pointing at a full text the driver never
    got (claunch-trh9f.11 review)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("choices"), list):
        return payload
    bases: Dict[Tuple[str, str], dict] = {}
    out, folded = [], False
    for c in payload["choices"]:
        if not (isinstance(c, dict) and isinstance(c.get("prompt"), str)
                and c.get("instance") and c.get("node")):
            out.append(c)
            continue
        group = (str(c["node"]), _fold_shape(c))
        base = bases.get(group)
        if base is None:
            bases[group] = c
            out.append(c)
            continue
        delta = prompt_diff(base["prompt"], c["prompt"])
        if len(json.dumps(delta, ensure_ascii=False)) >= len(json.dumps(c["prompt"], ensure_ascii=False)):
            out.append(c)
            continue
        slim = {k: c[k] for k in ("instance", "node", "label", "opened_at", "text_id") if k in c}
        slim["same_as"] = base["instance"]
        slim["prompt_diff"] = delta
        out.append(slim)
        folded = True
    if not folded:
        return payload
    # an id a whole prompt in this reply still carries stays sent
    whole = {str(c["text_id"]) for c in out
             if isinstance(c, dict) and "prompt" in c and c.get("text_id")}
    unrecord_sent(session, [str(c["text_id"]) for c in out
                            if isinstance(c, dict) and "same_as" in c
                            and c.get("text_id") and str(c["text_id"]) not in whole])
    return {**payload, "choices": out, "choices_folded": FOLD_NOTE}


#: The line a reply carries when it folded choices.
FOLD_NOTE = ("a choice with same_as is that instance's choice (same options, chooser and "
             "criteria) with its prompt changed by prompt_diff (unified diff lines, no "
             "context); flow_status(full=true) returns it whole")


#: Whole task prompts this process sent a session, by task node and shape
#: (claunch-trh9f.13): ``{session: {(node, shape): {instance, text_id, prompt,
#: title, done_when}}}``. Like the previous reply it lives in memory: a new
#: process starts empty, and a verdict that the driver may have lost its
#: context drops it.
_task_bases: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}

#: Bases kept per session.
BASES_MAX = 32

#: Whole-reply reasons after which no earlier prompt is a base: the context
#: may have lost it (``compaction``, ``uncertain``), or the driver asked for
#: everything (``requested``).
NO_FOLD_WHY = frozenset({"compaction", "uncertain", "requested"})
# ("requested" is for a caller that passes ``why`` itself: call_tool never calls
# fold_tasks on ``full=true``.)

#: A task field a folded task never repeats: its prompt and the fields that
#: name it. Everything else must equal the base's, or the task stays whole.
TASK_OWN = ("instance", "opened_at", "prompt", "text_id", "title", "done_when", "rules")


def _task_shape(task: dict) -> str:
    """What two tasks of one node share when only their text differs: every
    field but :data:`TASK_OWN`, and which rules (id, text id) they carry --
    not the rule texts, which a reply may carry or leave out."""
    rules = [[r.get("id"), r.get("text_id")] for r in task.get("rules") or []
             if isinstance(r, dict)]
    body = {k: v for k, v in task.items() if k not in TASK_OWN}
    return json.dumps({"body": body, "rules": rules}, ensure_ascii=False, sort_keys=True)


def fold_tasks(payload: Any, *, session: str = "", why: Optional[str] = None,
               cfg: Optional[dict] = None) -> Any:
    """A task whose node this session was sent before, with only its text
    changed, goes out as that task's ``prompt_diff`` (claunch-trh9f.13).

    The base is the last task of the same node and shape whose prompt this
    process sent this session whole -- in an earlier reply or earlier in this
    one. The folded task keeps ``instance``, ``node``, ``label``, ``text_id``
    and its ``title``/``done_when`` when they differ, with ``same_as`` (the
    base instance) and ``prompt_diff``; every other field is the base's. A
    task with no such base, whose diff would be no shorter than its prompt, or
    that arrives in a reply after a verdict that the driver may have lost its
    context (``why``, :data:`NO_FOLD_WHY`) goes out whole, and becomes the
    base. A folded task's text id is taken out of the sent set: the driver
    never got that text whole, so a later whole reply sends it again (and
    ``flow_status(recall=[id])`` returns it now).

    Only with ``daemon.flow_reply_reduce`` on: the verdicts that say the driver
    may have lost a prompt come from the same daemon consult that setting turns
    on. Run on the reply as it goes out, before :func:`dedupe_rules`."""
    if not session or not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        return payload
    if not policy(cfg)["reduce"]:
        return payload
    if why in NO_FOLD_WHY:
        with _lock:
            _task_bases.pop(session, None)
    with _lock:
        bases = dict(_task_bases.get(session) or {})
    out, folded = [], []
    for t in payload["tasks"]:
        if not (isinstance(t, dict) and isinstance(t.get("prompt"), str)
                and t.get("instance") and t.get("node") and t.get("text_id")):
            out.append(t)
            continue
        group = (str(t["node"]), _task_shape(t))
        base = bases.get(group)
        slim = None
        if base is not None and base["text_id"] != t["text_id"]:
            delta = prompt_diff(base["prompt"], t["prompt"])
            if len(json.dumps(delta, ensure_ascii=False)) < len(json.dumps(t["prompt"], ensure_ascii=False)):
                slim = {k: t[k] for k in ("instance", "node", "label", "opened_at", "text_id") if k in t}
                slim["same_as"] = base["instance"]
                slim["prompt_diff"] = delta
                for k in ("title", "done_when"):
                    if t.get(k) != base.get(k):
                        slim[k] = t.get(k)
        if slim is None:
            bases.pop(group, None)
            bases[group] = {"instance": t["instance"], "text_id": t["text_id"], "prompt": t["prompt"],
                            "title": t.get("title"), "done_when": t.get("done_when")}
            out.append(t)
        else:
            out.append(slim)
            folded.append(str(t["text_id"]))
    while len(bases) > BASES_MAX:
        bases.pop(next(iter(bases)))
    with _lock:
        _task_bases[session] = bases
    if not folded:
        return payload
    whole = {str(t["text_id"]) for t in out
             if isinstance(t, dict) and "prompt" in t and t.get("text_id")}
    unrecord_sent(session, [i for i in folded if i not in whole])
    return {**payload, "tasks": out, "tasks_folded": TASK_FOLD_NOTE}


#: The line a reply carries when it folded tasks.
TASK_FOLD_NOTE = ("a task with same_as is that earlier task (same node, fields, rules) with its "
                  "prompt changed by prompt_diff (unified diff lines, no context); title and "
                  "done_when are the base's unless given; flow_status(recall=[text_id]) or "
                  "full=true returns it whole")


def dedupe_rules(payload: Any) -> Any:
    """``payload`` with a rule text that an earlier task of the same reply
    already carries left out: ``text_omitted: "above"`` beside its ``text_id``
    (claunch-trh9f.10)."""
    if not isinstance(payload, dict):
        return payload
    seen: set = set()

    def once(rule: dict) -> Optional[dict]:
        if rule["text_id"] in seen:
            return _rule_stub(rule, "above")
        seen.add(rule["text_id"])
        return None
    return _map_rules(payload, once)


def omit_sent_rules(payload: dict, sent: Iterable[str]) -> Tuple[dict, List[str]]:
    """``payload`` without the rule texts whose id is in ``sent``."""
    sent = set(sent)
    omitted: List[str] = []

    def drop(rule: dict) -> Optional[dict]:
        if rule["text_id"] in sent:
            omitted.append(str(rule["text_id"]))
            return _rule_stub(rule, True)
        return None
    return _map_rules(payload, drop), list(dict.fromkeys(omitted))


def sent_path(session: str) -> Optional[Path]:
    """Where a session's sent text ids live, or None with no session."""
    if not session:
        return None
    from ..daemon import paths

    return paths.session_dir(session) / SENT_FILE


def sent_ids(session: str) -> List[str]:
    """The ids whose text went to ``session`` in full (oldest first)."""
    path = sent_path(session)
    if path is None:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    ids = data.get("ids") if isinstance(data, dict) else None
    return [str(i) for i in ids] if isinstance(ids, list) else []


def _write_sent(session: str, ids: List[str]) -> None:
    path = sent_path(session)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"ids": ids[-SENT_MAX:]}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # Not recording only costs a whole prompt later: never fail a reply.
        pass


def record_sent(session: str, ids: Iterable[str], *, forget: bool = False) -> None:
    """Add ``ids`` to the session's sent set (``forget``: start it afresh)."""
    new = [i for i in ids if i]
    if not session or (not new and not forget):
        return
    with _sent_lock:
        have = [] if forget else sent_ids(session)
        seen = set(have)
        merged = have + [i for i in dict.fromkeys(new) if i not in seen]
        if merged != have or forget:
            _write_sent(session, merged)


def unrecord_sent(session: str, ids: Iterable[str]) -> None:
    """Take ``ids`` out of the session's sent set: their full text did not
    reach the driver after all (a folded choice, claunch-trh9f.11)."""
    gone = {i for i in ids if i}
    if not session or not gone:
        return
    with _sent_lock:
        have = sent_ids(session)
        kept = [i for i in have if i not in gone]
        if kept != have:
            _write_sent(session, kept)


def _prompted_ids(payload: dict) -> List[str]:
    """The text ids of the tasks and choices whose prompt ``payload`` carries,
    and of the rule texts it carries."""
    out = []
    for field in ("tasks", "choices"):
        for t in payload.get(field) or []:
            if not isinstance(t, dict):
                continue
            if isinstance(t.get("prompt"), str) and t.get("text_id"):
                out.append(str(t["text_id"]))
            for r in t.get("rules") or []:
                if _has_text(r) and r.get("text_id"):
                    out.append(str(r["text_id"]))
    return out


def omit_sent(payload: dict, sent: Iterable[str]) -> Tuple[dict, List[str]]:
    """``payload`` without the prompts whose text id is in ``sent``."""
    sent = set(sent)
    out = dict(payload)
    omitted: List[str] = []
    for field in ("tasks", "choices"):
        items = out.get(field)
        if not isinstance(items, list):
            continue
        slim = []
        for t in items:
            if (isinstance(t, dict) and isinstance(t.get("prompt"), str)
                    and t.get("text_id") in sent):
                slim.append({**{k: v for k, v in t.items() if k != "prompt"},
                             "prompt_omitted": True})
                omitted.append(str(t["text_id"]))
            else:
                slim.append(t)
        out[field] = slim
    return out, omitted


def recall(payload: dict, ids: Iterable[str]) -> Dict[str, Any]:
    """The current text behind each of ``ids`` among ``payload``'s open tasks
    and choices, or ``stale_id`` with the ids open now."""
    open_now: Dict[str, dict] = {}
    for field in ("tasks", "choices"):
        for t in payload.get(field) or []:
            if isinstance(t, dict) and isinstance(t.get("prompt"), str):
                t = split_rules(t)
                open_now.setdefault(text_id_of(t), t)
    answers = []
    for raw in ids:
        ident = str(raw or "").strip().lower()
        t = open_now.get(ident)
        if t is not None:
            answers.append({"status": "recalled", "id": ident,
                            "instance": t.get("instance"), "title": t.get("title"),
                            "prompt": t.get("prompt"), "done_when": t.get("done_when")})
        else:
            answers.append({
                "status": "stale_id", "id": ident,
                "current": [{"id": i, "instance": t.get("instance"), "title": t.get("title")}
                            for i, t in open_now.items()],
                "note": ("no open task or choice of this run has that text now: its run "
                         "data or definition changed, or it is done. Recall one of "
                         "'current' (or call flow_status with full=true) and act on that "
                         "text, not on what you remember")})
    return {"recall": answers, "of_run": payload.get("run")}


def policy(cfg: Optional[dict] = None) -> dict:
    if cfg is None:
        try:
            cfg = store.daemon_config()
        except Exception:  # noqa: BLE001 - an unreadable config keeps the default (off)
            cfg = {}
    try:
        every = int(cfg.get("flow_reply_full_every", DEFAULT_FULL_EVERY))
    except (TypeError, ValueError):
        every = DEFAULT_FULL_EVERY
    return {"reduce": bool(cfg.get("flow_reply_reduce", False)), "full_every": max(0, every)}


#: ``(session, connection id, cwd, scope, side, run)``. The first two are
#: ``request_context.connection_key()``: the previous reply is the one THIS
#: conversation saw, so one process serving many sessions -- or one session
#: over two connections -- must not answer a delta against another's reply
#: (claunch-2tt2r). In a stdio server they are constant for the process.
Key = Tuple[str, str, str, str, str, str]


def _key(args: dict, payload: dict) -> Key:
    cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
    return request_context.connection_key() + (
        cwd, str(args.get("scope") or payload.get("scope") or ""),
        str(args.get("side") or ""), str(payload.get("run") or ""))


def consumer_name(key: Key) -> str:
    _session, _conn, _cwd, scope, side, run = key
    return f"{CONSUMER_PREFIX}:{scope}{'+' + side if side else ''}:{run}"


def _daemon_consult(session: str, consumer: str, mark: bool) -> Optional[str]:
    """The daemon's answer: a reason to answer in full, or None."""
    if not session:
        return "uncertain"
    from .. import daemon_client

    try:
        client = daemon_client.connect()
        answer = client.post("/api/compaction/consume",
                             {"session": session, "consumer": consumer, "mark": mark})
    except Exception:  # noqa: BLE001 - an unreachable daemon cannot say: answer in full
        return "uncertain"
    if not isinstance(answer, dict):
        return "uncertain"
    why = answer.get("full")
    return str(why) if why else None


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, ensure_ascii=False, sort_keys=True) == json.dumps(
        b, ensure_ascii=False, sort_keys=True)


def _stub(task: dict, same_as: Optional[str] = None) -> dict:
    out = {k: task[k] for k in ("instance", "node", "label", "title") if k in task}
    out["unchanged"] = True
    if same_as is not None:
        out["same_as"] = same_as
    return out


def call_finished(call: dict) -> bool:
    return str(call.get("status") or CALL_OPEN) != CALL_OPEN


def delegation_finished(rec: dict) -> bool:
    return str(rec.get("status") or "pending") not in OPEN_DELEGATION


def names(listed: list, before: Any, now: Any) -> Any:
    """``listed`` as it goes out: the names, or past :data:`NAMES_MAX` their
    count with ``removed`` (in ``before``, not in ``now``)."""
    if len(listed) <= NAMES_MAX:
        return listed
    out: Dict[str, Any] = {"count": len(listed)}
    gone = [k for k in before if k not in set(now)]
    if gone:
        out["removed"] = gone
    return out


def _same_grew(was: Any, now: Any) -> Optional[list]:
    """The keys ``now``'s ``same`` adds when that is all that changed."""
    if not isinstance(was, dict) or not isinstance(now, dict):
        return None
    rest = {k: v for k, v in now.items() if k != "same"}
    if not _same(rest, {k: v for k, v in was.items() if k != "same"}):
        return None
    old, new = list(was.get("same") or []), list(now.get("same") or [])
    if not set(old) < set(new):
        return None
    return [k for k in new if k not in set(old)]


def body_hash(item: dict) -> str:
    """A task's or choice's content without its instance id: the same node
    opened again with the same prompt, rules and options hashes the same."""
    text = json.dumps({k: v for k, v in item.items() if k != "instance"},
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def bodies_of(payload: dict) -> Dict[str, str]:
    """``{body hash: instance}`` of the payload's tasks and choices."""
    out: Dict[str, str] = {}
    for field in ("tasks", "choices"):
        for item in payload.get(field) or []:
            if isinstance(item, dict) and item.get("instance"):
                out.setdefault(body_hash(item), str(item["instance"]))
    return out


def diff(prev: dict, cur: dict, keep: Any = (),
         bodies: Optional[Dict[str, str]] = None) -> Tuple[dict, dict]:
    """``cur`` without what ``prev`` already carried, and what was left out.

    ``bodies`` (``{body hash: instance}``) are the tasks and choices the
    driver got since its last whole reply: one opened again under a new
    instance with the same content is left out too, naming the instance
    that carried it (``same_as``)."""
    bodies = bodies or {}
    keep = {str(k) for k in keep or ()}
    out = dict(cur)
    unchanged: Dict[str, Any] = {}
    for field in ("result", "data"):
        now, was = cur.get(field), prev.get(field)
        if not isinstance(now, dict) or not isinstance(was, dict):
            continue
        slim, same = {}, []
        grew = False
        for k, v in now.items():
            entry_keys = {k, *(v.get("same") or [])} if (field == "result" and isinstance(v, dict)) else {k}
            added = _same_grew(was.get(k), v) if field == "result" and k in was else None
            if keep.intersection(entry_keys):
                slim[k] = v
            elif k in was and _same(was[k], v):
                same.append(k)
            elif added:
                slim[k] = {"same_added": added}
                grew = True
            else:
                slim[k] = v
        if same or grew:
            out[field] = slim
        if same:
            unchanged[field] = names(same, was, now)
    for field in ("tasks", "choices"):
        now, was = cur.get(field), prev.get(field)
        if not isinstance(now, list):
            continue
        was = was if isinstance(was, list) else []
        before = {t.get("instance"): t for t in was if isinstance(t, dict)}
        slim_list, same = [], []
        for t in now:
            if (isinstance(t, dict) and t.get("instance") in before
                    and _same(before[t["instance"]], t)):
                slim_list.append(_stub(t))
                same.append(t["instance"])
            elif (isinstance(t, dict) and t.get("instance")
                    and bodies.get(body_hash(t)) not in (None, t.get("instance"))):
                slim_list.append(_stub(t, same_as=bodies[body_hash(t)]))
                same.append(t["instance"])
            else:
                slim_list.append(t)
        if same:
            out[field] = slim_list
            unchanged[field] = same
    cols, was_cols = cur.get("collections"), prev.get("collections")
    if isinstance(cols, dict) and isinstance(was_cols, dict):
        slim_cols, touched = {}, []
        for name, entry in cols.items():
            was_entry = was_cols.get(name)
            if (not isinstance(entry, dict) or not isinstance(was_entry, dict)
                    or not isinstance(entry.get("items"), list)
                    or not isinstance(was_entry.get("items"), list)):
                slim_cols[name] = entry
                continue
            key = entry.get("key")
            field_name = "unchanged_keys" if key else "unchanged_seqs"
            ident = key or "seq"
            seen = {json.dumps(i, ensure_ascii=False, sort_keys=True) for i in was_entry["items"]}
            fresh, old = [], []
            for item in entry["items"]:
                (old if json.dumps(item, ensure_ascii=False, sort_keys=True) in seen
                 else fresh).append(item)
            ids = [i.get(ident) if isinstance(i, dict) else None for i in old]
            if not old or any(x is None for x in ids):
                # Nothing to leave out, or an item no id names: send it whole.
                slim_cols[name] = entry
                continue
            before = [i.get(ident) if isinstance(i, dict) else None for i in was_entry["items"]]
            if len(ids) > NAMES_MAX and any(x is None for x in before):
                # a count needs every earlier item named to say what went
                slim_cols[name] = entry
                continue
            slim = dict(entry, items=fresh, unchanged_items=len(old))
            slim[field_name] = names(ids, before,
                                     [i.get(ident) for i in entry["items"] if isinstance(i, dict)])
            slim_cols[name] = slim
            touched.append(name)
        if touched:
            out["collections"] = slim_cols
            unchanged["collections"] = touched
    for field in ("inputs", "context"):
        if field in cur and field in prev and _same(cur[field], prev[field]):
            out.pop(field)
            unchanged[field] = True
    for field, ident, finished in (("calls", "id", call_finished),
                                   ("delegations", "id", delegation_finished),
                                   # claunch-trh9f.13: a receipt is whole until it changes
                                   ("landing_receipts", "request_id", lambda _e: True)):
        now, was = cur.get(field), prev.get(field)
        if not isinstance(now, list) or not isinstance(was, list):
            continue
        before = {e.get(ident): e for e in was if isinstance(e, dict) and e.get(ident)}
        slim_list, same = [], []
        for e in now:
            if (isinstance(e, dict) and e.get(ident) in before and finished(e)
                    and _same(before[e[ident]], e)):
                same.append(e[ident])
            else:
                slim_list.append(e)
        if same:
            out[field] = slim_list
            unchanged[field] = names(same, list(before),
                                     [e.get(ident) for e in now if isinstance(e, dict)])
    return out, unchanged


def shape(tool: str, args: dict, payload: Dict[str, Any], *, session: str,
          cfg: Optional[dict] = None,
          consult: Optional[Callable[[str, str, bool], Optional[str]]] = None,
          keep: Any = ()) -> Dict[str, Any]:
    """The reply for ``payload`` (already brief, or whole on ``full``)."""
    pol = policy(cfg)
    if not pol["reduce"] or not isinstance(payload, dict) or "run" not in payload:
        return payload
    consult = consult or _daemon_consult
    key = _key(args, payload)
    with _lock:
        prev = _cache.get(key)
    why: Optional[str] = None
    if args.get("full"):
        why = "requested"
    elif tool not in DELTA_TOOLS:
        why = "tool"
    elif prev is None:
        why = "first"
    elif pol["full_every"] and prev["reduced"] >= pol["full_every"]:
        why = "full_every"
    asked = consult(session, consumer_name(key), why is not None)
    if why is None or (why in OMIT_WHY | {"tool"} and asked and asked not in OMIT_WHY):
        # The daemon's verdict (compaction, uncertain) says the driver may have
        # lost the texts: it outranks a restart's or the periodic whole reply,
        # which would leave the sent prompts out (claunch-trh9f.2 review). It
        # also outranks ``tool``: a reply to a tool outside DELTA_TOOLS
        # consumes the verdict (mark), so a ``tool`` left standing would let
        # fold_tasks keep a base the driver lost (claunch-trh9f.13 review).
        why = asked or why
    if why is not None:
        _store(key, payload, why, reduced=0, bodies=bodies_of(payload))
        return _whole(payload, why, session)
    bodies = dict(prev.get("bodies") or {})
    count = prev["reduced"] + 1
    reduced, unchanged = diff(prev["payload"], payload, keep=keep, bodies=bodies)
    for h, inst in bodies_of(payload).items():
        bodies.setdefault(h, inst)
    if not unchanged:
        _store(key, payload, "nothing-unchanged", reduced=count, bodies=bodies)
        return _whole(payload, "nothing-unchanged", session)
    reply: Dict[str, Any] = {"mode": "delta", "unchanged": unchanged, "note": NOTE}
    out = {**reduced, "reply": reply}
    if _size(out) >= _size(payload):
        # Leaving things out saved less than the meta costs: a reply never
        # outgrows the brief payload.
        _store(key, payload, "not-smaller", reduced=count, bodies=bodies)
        return _whole(payload, "not-smaller", session)
    _store(key, payload, None, reduced=count, bodies=bodies)
    out, rules_omitted = omit_sent_rules(out, sent_ids(session))
    if rules_omitted:
        reply["rule_text_omitted"] = rules_omitted
        reply["rule_note"] = RULE_NOTE
    record_sent(session, _prompted_ids(out))
    return out


def _whole(payload: Dict[str, Any], why: str, session: str) -> Dict[str, Any]:
    """A whole reply: after a restart or the periodic one, without the prompts
    this session was sent in full before (claunch-trh9f.2)."""
    if why in OMIT_WHY:
        sent = sent_ids(session)
        out, omitted = omit_sent(payload, sent)
        out, rules_omitted = omit_sent_rules(out, sent)
        record_sent(session, _prompted_ids(out))
        if omitted or rules_omitted:
            reply: Dict[str, Any] = {"mode": "full", "why": why}
            if omitted:
                reply.update(prompt_omitted=omitted, note=ID_NOTE)
            if rules_omitted:
                reply.update(rule_text_omitted=rules_omitted, rule_note=RULE_NOTE)
            out["reply"] = reply
            return out
        return payload
    record_sent(session, _prompted_ids(payload), forget=why in FORGET_WHY)
    return payload


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False))


def _store(key: Key, payload: Dict[str, Any], why: Optional[str], *,
           reduced: int, bodies: Dict[str, str]) -> Dict[str, Any]:
    """Remember the reply. A whole one goes out as it is, with no meta: a
    reply without ``reply`` is whole (:func:`last_why` says why).

    ``reduced`` counts the replies since the last one sent whole for a reason
    that the driver may have lost something (first, compaction, uncertain,
    full_every, requested, tool): ``not-smaller`` and ``nothing-unchanged``
    lose nothing, so they keep counting and keep ``bodies`` -- the window a
    ``same_as`` may point back into is at most ``flow_reply_full_every``
    replies."""
    with _lock:
        _cache[key] = {"payload": payload, "reduced": reduced, "why": why, "bodies": bodies}
    return payload


def last_why(args: dict, payload: dict) -> Optional[str]:
    """Why the last reply for this run went out whole (None: a delta)."""
    with _lock:
        entry = _cache.get(_key(args, payload))
    return entry.get("why") if entry else None
