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
  dropped when unchanged.

Waits, calls, asks and the rest stay whole.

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
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Callable, Dict, Optional, Tuple

from .. import store
from claude_launcher import request_context

CONSUMER_PREFIX = "flow"

#: Tools whose reply may be reduced (the issue's list). Other flow_* tools
#: that return the status payload are always whole, and still count as the
#: driver having seen it.
DELTA_TOOLS = frozenset({
    "flow_status", "flow_report", "flow_select", "flow_call", "flow_approve", "flow_fork",
})

DEFAULT_FULL_EVERY = 8

NOTE = "unchanged: as in your previous reply (same_as: as that instance); full=true returns all"

_lock = threading.Lock()
_cache: Dict[Tuple[str, ...], Dict[str, Any]] = {}


def reset() -> None:
    """Forget every previous reply (tests; a new process starts this way)."""
    with _lock:
        _cache.clear()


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
        for k, v in now.items():
            entry_keys = {k, *(v.get("same") or [])} if (field == "result" and isinstance(v, dict)) else {k}
            if k in was and _same(was[k], v) and not keep.intersection(entry_keys):
                same.append(k)
            else:
                slim[k] = v
        if same:
            out[field] = slim
            unchanged[field] = same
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
            slim = dict(entry, items=fresh, unchanged_items=len(old))
            slim[field_name] = ids
            slim_cols[name] = slim
            touched.append(name)
        if touched:
            out["collections"] = slim_cols
            unchanged["collections"] = touched
    for field in ("inputs", "context"):
        if field in cur and field in prev and _same(cur[field], prev[field]):
            out.pop(field)
            unchanged[field] = True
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
    why = why or asked
    if why is not None:
        return _store(key, payload, why, reduced=0, bodies=bodies_of(payload))
    bodies = dict(prev.get("bodies") or {})
    count = prev["reduced"] + 1
    reduced, unchanged = diff(prev["payload"], payload, keep=keep, bodies=bodies)
    for h, inst in bodies_of(payload).items():
        bodies.setdefault(h, inst)
    if not unchanged:
        return _store(key, payload, "nothing-unchanged", reduced=count, bodies=bodies)
    reply: Dict[str, Any] = {"mode": "delta", "unchanged": unchanged, "note": NOTE}
    out = {**reduced, "reply": reply}
    if _size(out) >= _size(payload):
        # Leaving things out saved less than the meta costs: a reply never
        # outgrows the brief payload.
        return _store(key, payload, "not-smaller", reduced=count, bodies=bodies)
    _store(key, payload, None, reduced=count, bodies=bodies)
    return out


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
