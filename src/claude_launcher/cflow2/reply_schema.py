"""MCP response schema v3 for the cflow v2 ``flow_*`` tools (claunch-kj99i.1).

Response schema versions
------------------------
``v1``
    The raw ``runtime.status`` payload: the whole run state (tasks with
    rendered prompts, choices, waits, collections, data, result, ...) with no
    envelope, no ``next`` and no elision.  Dashboard, CLI and daemon readers
    keep reading this shape.

``v2`` (default)
    The agent reply built by :mod:`.mcp`: ``next`` first, the brief payload
    (:func:`.mcp.brief`), text ids and ``recall`` (:mod:`.reply_delta`), the
    optional delta when ``daemon.flow_reply_reduce`` is on, and receipts for
    write tools in :data:`.mcp.RECEIPT_TOOLS`.

``v3`` (opt in with ``daemon.flow_reply_schema: v3``)
    A versioned envelope over the same current-state data::

        {"schema": "cflow2.mcp.v3", "run": ..., "scope": ..., "status": ...,
         "next": {...}, ...summary or selected sections...,
         "as_of": {"observed_at": ..., "state_revision": ..., "run_seq": ...},
         "changed_since_reference": "true" | "false" | "unknown",
         "reference": "reference" | "session_last" | "unavailable"}

    The registry below decides, per canonical tool name, what the default
    reply carries (``default_sections``, a summary with the current task and
    open ids), what ``sections=[...]`` can return from the current run state,
    whether a write defaults to a receipt, and the inline threshold.  It is an
    explicit name table; no regular expression selects a policy.  Unregistered
    tools follow :data:`DEFAULT_POLICY` (left exactly as v2 returned them).

The transition is the daemon setting ``flow_reply_schema`` (like
``flow_reply_reduce``): ``v2`` until a separate decision moves the default
to ``v3``.  Falling back to ``v2`` is setting the key (or keeping it unset).

v3 composes the existing reduction devices rather than adding a fifth one:
``brief`` still elides result values and settles collections, ``reply_delta``
still applies the delta/fold passes and the compaction/restart whole-reply
protocol, ``text_id``/``recall`` still carry prompt and rule text, and
``write_receipt`` is extended under v3 to ``flow_report``, ``flow_select``,
``flow_call`` and ``flow_move`` instead of growing another receipt path.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import store
from . import checkpoint, ir, reply_delta
from . import store as cflow_store
from claude_launcher import request_context

SCHEMA_VERSION = "cflow2.mcp.v3"
CONFIG_KEY = "flow_reply_schema"
SCHEMAS = ("v2", "v3")
DEFAULT_SCHEMA = "v2"

#: The envelope keys v3 always carries (``run`` is null only for an idle slot).
ENVELOPE_KEYS = ("schema", "run", "scope", "status", "next")

#: Sections that may be requested with ``sections=[...]`` (and ``full=true``
#: returns the whole run state, every one of them).
SELECTABLE_SECTIONS = (
    "tasks", "choices", "waits", "asks", "calls", "delegations", "groups",
    "loop_limits", "visit_limits", "verifying", "waiting_window", "collections",
    "data", "result", "inputs", "context", "landing_receipts", "sides",
    "acceptance", "person_picks", "move_request", "waiting_in_nested",
    "handed_answers", "invoke_refusals", "active", "pending_triggers",
)

#: Sections the default summary may carry (trimmed to what the next action
#: needs); every other selectable section is left out and named in
#: ``truncated`` when it has content.
DEFAULT_SECTIONS = (
    "tasks", "choices", "waits", "asks", "calls", "delegations", "loop_limits",
    "visit_limits", "verifying", "waiting_window", "move_request",
)

#: Summary schema field names per entry kind (documentation and tests).
_COMMON_SUMMARY = ("schema", "run", "scope", "status", "next", "as_of",
                   "changed_since_reference", "reference")
_STATUS_SUMMARY = _COMMON_SUMMARY + (
    "workflow", "round", "round_now", "started", "cwd", "driver", "ticked",
    "open", "tasks", "choices", "waits", "asks", "calls", "delegations",
    "loop_limits", "visit_limits", "verifying", "waiting_window",
    "move_request", "truncated", "reason", "halted", "outcome", "value", "note")
_RECEIPT_SUMMARY = _COMMON_SUMMARY + (
    "open", "receipt", "recorded", "called", "verifying", "verified",
    "held", "note", "truncated")


def _entry(*, receipt: bool, summary: Tuple[str, ...], default_sections: Tuple[str, ...],
           inline_max: int = 2048, selectable: Tuple[str, ...] = SELECTABLE_SECTIONS) -> dict:
    return {
        "summary_schema": summary,
        "default_sections": default_sections,
        "selectable_sections": selectable,
        "receipt": receipt,
        "inline_max": inline_max,
    }


#: Explicit tool registry: canonical internal tool name -> policy.  Adding a
#: tool here is deliberate; an unregistered tool keeps v2's reply unchanged.
TOOL_REGISTRY: Dict[str, dict] = {
    "flow_start": _entry(receipt=False, summary=_STATUS_SUMMARY,
                         default_sections=DEFAULT_SECTIONS),
    "flow_status": _entry(receipt=False, summary=_STATUS_SUMMARY,
                          default_sections=DEFAULT_SECTIONS),
    "flow_report": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                          default_sections=DEFAULT_SECTIONS),
    "flow_select": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                          default_sections=DEFAULT_SECTIONS),
    "flow_call": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                        default_sections=DEFAULT_SECTIONS),
    "flow_fork": _entry(receipt=False, summary=_STATUS_SUMMARY,
                        default_sections=DEFAULT_SECTIONS),
    "flow_approve": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                           default_sections=DEFAULT_SECTIONS),
    "flow_extend": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                          default_sections=DEFAULT_SECTIONS),
    "flow_collection": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                              default_sections=DEFAULT_SECTIONS),
    "flow_input": _entry(receipt=False, summary=_STATUS_SUMMARY,
                         default_sections=DEFAULT_SECTIONS),
    "flow_request_move": _entry(receipt=False, summary=_STATUS_SUMMARY,
                                default_sections=DEFAULT_SECTIONS),
    "flow_move": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                        default_sections=DEFAULT_SECTIONS),
    "flow_delegate": _entry(receipt=True, summary=_RECEIPT_SUMMARY,
                            default_sections=DEFAULT_SECTIONS),
}

#: What an unregistered tool gets: no v3 envelope, no section policy, the v2
#: reply unchanged (explicit default policy; never a regex guess).
DEFAULT_POLICY = {
    "registered": False,
    "schema": DEFAULT_SCHEMA,
    "receipt": False,
    "default_sections": (),
    "selectable_sections": (),
    "summary_schema": (),
    "inline_max": 0,
    "reason": "unregistered tool: v2 reply unchanged",
}


def policy(cfg: Optional[dict] = None) -> dict:
    """The reply schema in force (``v2`` unless ``flow_reply_schema`` is v3)."""
    if cfg is None:
        try:
            cfg = store.daemon_config()
        except Exception:  # noqa: BLE001 - unreadable config keeps the default
            cfg = {}
    raw = str((cfg or {}).get(CONFIG_KEY) or DEFAULT_SCHEMA).strip().lower()
    return {"schema": raw if raw in SCHEMAS else DEFAULT_SCHEMA}


# ── tool name normalization / registry ──


def normalize_call(name: str, args: Any) -> Tuple[str, dict]:
    """``(canonical internal tool name, arguments)``.

    The eco dispatcher (``mcp__claunch__call``) and the ``mcp__claunch__``
    prefix are normalized to the internal ``flow_*`` name; the registry is
    consulted with the result and never with a regex over arbitrary names."""
    args = dict(args) if isinstance(args, dict) else {}
    tool = str(name or "").strip()
    if tool in ("call", "mcp__claunch__call"):
        inner = tool
        if tool == "mcp__claunch__call" and isinstance(args.get("tool"), str):
            tool = args["tool"].strip()
            inner_args = args.get("arguments")
            if isinstance(inner_args, dict):
                args = dict(inner_args)
        elif tool == "call" and isinstance(args.get("tool"), str):
            tool = args["tool"].strip()
            inner_args = args.get("arguments")
            if isinstance(inner_args, dict):
                args = dict(inner_args)
        del inner
    if tool.startswith("mcp__claunch__"):
        tool = tool[len("mcp__claunch__"):]
    return tool, args


def canonical_tool_name(name: str) -> str:
    return normalize_call(name, {})[0]


def registry_entry(name: str) -> Optional[dict]:
    return TOOL_REGISTRY.get(canonical_tool_name(name))


def registry_policy(name: str) -> dict:
    entry = registry_entry(name)
    if entry is None:
        return dict(DEFAULT_POLICY)
    return {"registered": True, "schema": DEFAULT_SCHEMA, **entry}


# ── returns shorthand -> JSON Schema ──

#: One place for the shorthand type mapping: runtime validation and the MCP
#: response schema both derive from it.
RETURN_TYPE_SCHEMA: Dict[str, dict] = {
    "str": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "list": {"type": "array"},
    "dict": {"type": "object"},
    # non-optional ``any`` still refuses null in runtime validation (a null
    # required field reads as missing), so its schema does too
    "any": {"type": ["string", "number", "boolean", "array", "object"]},
    # runtime resolves this string as a commit in the checkout; resolution is
    # the extra semantic check after this type check
    "commit": {"type": "string"},
}


def type_schema(ftype: str) -> dict:
    """JSON Schema for one ``returns`` field type (``str``, ``int?``, ...)."""
    ftype = str(ftype)
    optional = ftype.endswith("?")
    base = ftype[:-1] if optional else ftype
    schema = dict(RETURN_TYPE_SCHEMA.get(base, {"type": "object"}))
    if optional:
        if schema:
            schema = {"anyOf": [schema, {"type": "null"}]}
        else:
            schema = {}
    return schema


def field_accepts(ftype: str, value: Any) -> bool:
    """Whether ``value`` fits a ``returns`` field type, by the same schema the
    v3 response carries (:func:`type_schema`).  The runtime's validation calls
    this so engine check and response schema share one definition."""
    return not _validate(value, type_schema(ftype), "value")


def outcome_schema(returns: Dict[str, Dict[str, str]], outcome: str) -> dict:
    fields = (returns or {}).get(outcome) or {}
    props: Dict[str, Any] = {}
    required: List[str] = []
    for name, ftype in fields.items():
        ftype = str(ftype)
        props[str(name)] = type_schema(ftype)
        if not ftype.endswith("?"):
            required.append(str(name))
    schema: Dict[str, Any] = {"type": "object", "properties": props,
                              "additionalProperties": True}
    if required:
        schema["required"] = required
    return schema


def returns_to_json_schema(returns: Dict[str, Dict[str, str]]) -> dict:
    """Workflow ``returns`` shorthand as a JSON Schema (outcome + value).

    A report is ``{outcome, value}``: one branch per declared outcome fixes
    the value's fields and required list.  ``fail`` is always accepted by the
    engine (with no fields unless declared), so its branch is always present
    even when the shorthand does not declare it."""
    returns = returns if isinstance(returns, dict) else {}
    outcomes = list(returns) or ["ok"]
    if ir.OUTCOME_FAIL not in outcomes:
        outcomes.append(ir.OUTCOME_FAIL)
    branches = []
    for outcome in outcomes:
        name = str(outcome)
        # The engine ignores value for an undeclared fail (and for a fail
        # declared with no fields), so that branch accepts any value.
        if name == ir.OUTCOME_FAIL and not returns.get(outcome):
            val_schema: dict = {}
        else:
            val_schema = outcome_schema(returns, name)
        branches.append({
            "type": "object",
            "required": ["outcome", "value"],
            "properties": {
                "outcome": {"const": name},
                "value": val_schema,
            },
            "additionalProperties": True,
        })
    if len(branches) == 1:
        return branches[0]
    return {"oneOf": branches}


def _looks_like_returns(obj: Any) -> bool:
    if not isinstance(obj, dict) or not obj:
        return False
    if any(k in obj for k in ("type", "properties", "oneOf", "anyOf", "required",
                              "$ref", "const", "enum")):
        return False
    return all(isinstance(v, dict) for v in obj.values())


def convert_returns_v3(payload: Any) -> Any:
    """v3 replies carry ``returns`` as JSON Schema, not YAML shorthand."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    if "next" in out and isinstance(out["next"], dict):
        nxt = dict(out["next"])
        for holder in (nxt, nxt.get("task") if isinstance(nxt.get("task"), dict) else None):
            if isinstance(holder, dict) and _looks_like_returns(holder.get("returns")):
                holder["returns"] = returns_to_json_schema(holder["returns"])
        out["next"] = nxt
    tasks = out.get("tasks")
    if isinstance(tasks, list):
        new_tasks = []
        for t in tasks:
            if isinstance(t, dict) and _looks_like_returns(t.get("returns")):
                new_tasks.append({**t, "returns": returns_to_json_schema(t["returns"])})
            else:
                new_tasks.append(t)
        out["tasks"] = new_tasks
    return out


# ── next discriminated union schema ──

_STR_OR_NULL = {"type": ["string", "null"]}
_NEXT_ACTIONS = {
    "report": {
        "type": "object",
        "required": ["do", "instance", "action"],
        "properties": {
            "do": {"const": "report"},
            "instance": {"type": "string"},
            "label": _STR_OR_NULL,
            "returns": {"type": "object"},
            "call_result": {"type": "boolean"},
            "calls": {"type": "array", "items": {"type": "string"}},
            "last_verify": {"type": "boolean"},
            "also": {"type": "array"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
            "task": {"type": "object"},
            "after": {"type": "string"},
        },
    },
    "select": {
        "type": "object",
        "required": ["do", "instance", "options", "action"],
        "properties": {
            "do": {"const": "select"},
            "instance": {"type": "string"},
            "label": _STR_OR_NULL,
            "options": {"type": "array", "items": {"type": "string"}},
            "also": {"type": "array"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
        },
    },
    "person": {
        "type": "object",
        "required": ["do", "action"],
        "properties": {
            "do": {"const": "person"},
            "on": {"type": "array"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
        },
    },
    "wait": {
        "type": "object",
        "required": ["do", "on", "ends", "action"],
        "properties": {
            "do": {"const": "wait"},
            "on": {"type": "array"},
            "ends": {"type": "string"},
            "call": {"type": "boolean"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
            "after": {"type": "string"},
        },
    },
    "delegate": {
        "type": "object",
        "required": ["do", "action"],
        "properties": {
            "do": {"const": "delegate"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
        },
    },
    "done": {
        "type": "object",
        "required": ["do"],
        "properties": {
            "do": {"const": "done"},
            "hint": {"type": "string"},
            "action": {"type": "string"},
            "scope": {"type": "string"},
            "cwd": {"type": "string"},
        },
    },
    "start": {
        "type": "object",
        "required": ["do", "action"],
        "properties": {
            "do": {"const": "start"},
            "action": {"type": "string"},
        },
    },
}

NEXT_SCHEMA: Dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "cflow2.mcp.v3.next",
    "title": "cflow v2 MCP next action (discriminated union on 'do')",
    "type": "object",
    "required": ["do"],
    "properties": {"do": {"enum": list(_NEXT_ACTIONS)}},
    "oneOf": [{**branch} for branch in _NEXT_ACTIONS.values()],
}


def _validate(value: Any, schema: Any, path: str = "next") -> List[str]:
    """A small validator for the JSON Schema subset NEXT_SCHEMA uses."""
    if not isinstance(schema, dict) or not schema:
        return []
    errors: List[str] = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must be {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: must be one of {schema['enum']}, got {value!r}")
    types = schema.get("type")
    if types is not None:
        allowed = types if isinstance(types, list) else [types]
        ok = False
        for t in allowed:
            if t == "null" and value is None:
                ok = True
            elif t == "string" and isinstance(value, str):
                ok = True
            elif t == "boolean" and isinstance(value, bool):
                ok = True
            elif t == "integer" and isinstance(value, int) and not isinstance(value, bool):
                ok = True
            elif t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                ok = True
            elif t == "array" and isinstance(value, list):
                ok = True
            elif t == "object" and isinstance(value, dict):
                ok = True
            elif t == "boolean" and isinstance(value, bool):
                ok = True
        if not ok:
            errors.append(f"{path}: expected type {allowed}, got {type(value).__name__}")
            return errors
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path}: missing required {key!r}")
        props = schema.get("properties") or {}
        for key, sub in props.items():
            if key in value:
                errors.extend(_validate(value[key], sub, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errors.extend(_validate(item, schema["items"], f"{path}[{i}]"))
    if "anyOf" in schema:
        if not any(not _validate(value, sub, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: does not match any allowed schema")
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not _validate(value, sub, path))
        if matches != 1:
            # the top-level discriminator lists branches; report the best branch
            branch = None
            if isinstance(value, dict) and value.get("do") in _NEXT_ACTIONS:
                branch = _NEXT_ACTIONS[value["do"]]
            if branch is not None:
                errors.extend(_validate(value, branch, path))
            elif matches == 0:
                errors.append(f"{path}: does not match any branch of oneOf")
    return errors


def validate_next(nxt: Any) -> List[str]:
    """Problems with a v3 ``next`` against :data:`NEXT_SCHEMA`; empty is valid."""
    if not isinstance(nxt, dict):
        return ["next: must be an object"]
    do = nxt.get("do")
    branch = _NEXT_ACTIONS.get(do) if isinstance(do, str) else None
    if branch is None:
        return [f"next.do: must be one of {list(_NEXT_ACTIONS)}, got {do!r}"]
    return _validate(nxt, branch, "next")


# ── as_of / changed_since_reference ──

_last_lock = threading.Lock()
LAST_FILE = "flow-last-reply.json"
LAST_KEEP = 64


def last_path(session: str) -> Optional[Path]:
    """The per-session file holding the last reply's revision.  It lives
    beside ``reply_delta``'s per-session sent-text file (same session
    directory), reusing that storage location."""
    if not session:
        return None
    try:
        sent = reply_delta.sent_path(session)
    except Exception:  # noqa: BLE001 - no session dir available
        return None
    if sent is None:
        return None
    return sent.with_name(LAST_FILE)


def _read_last(session: str) -> Dict[str, dict]:
    path = last_path(session)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_last(session: str, key: str, rec: dict) -> None:
    path = last_path(session)
    if path is None or not session:
        return
    with _last_lock:
        data = _read_last(session)
        data[key] = rec
        while len(data) > LAST_KEEP:
            data.pop(next(iter(data)))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def run_state_info(cwd: str, scope: Optional[str]) -> dict:
    """``{state_revision, run_seq, updated}`` of the run this reply reads."""
    now = _now_iso()
    out = {"observed_at": now, "state_revision": None, "run_seq": None, "updated": None}
    if not cwd:
        return out
    try:
        st = cflow_store.RunStore(cwd, scope)
        if not st.exists():
            return out
        state = st.load_state()
    except Exception:  # noqa: BLE001 - idle or unreadable slot: no revision
        return out
    rev = None
    if st.checkpoint_path.exists():
        try:
            rev = checkpoint.revision(st.checkpoint_path)
        except Exception:  # noqa: BLE001
            rev = None
    if rev is None:
        seq = state.get("seq")
        rev = int(seq) if isinstance(seq, int) else None
    out["state_revision"] = rev
    seq = state.get("seq")
    out["run_seq"] = int(seq) if isinstance(seq, int) else None
    out["updated"] = state.get("updated")
    return out


def _compare(args: dict, info: dict, session: str, ref_key: str) -> dict:
    """``{changed_since_reference, reference, note?}`` for this reply."""
    note_unknown = ("참조 시점과 달라졌을 수 있음: 비교할 참조 상태가 없습니다. observed_at 또는 "
                    "state_revision을 주거나 flow_status(sections=[...])로 현재 상태를 다시 "
                    "확인하세요.")
    cur_rev = info.get("state_revision")
    cur_updated = _parse_iso(info.get("updated"))
    given_rev = args.get("state_revision")
    given_obs = args.get("observed_at")
    if given_rev is not None or given_obs is not None:
        kind = "reference"
        if given_rev is not None:
            try:
                same = cur_rev is not None and int(given_rev) == int(cur_rev)
            except (TypeError, ValueError):
                return {"changed_since_reference": "unknown", "reference": kind,
                        "reference_note": note_unknown}
            if cur_rev is None:
                return {"changed_since_reference": "unknown", "reference": kind,
                        "reference_note": note_unknown}
            return {"changed_since_reference": "true" if not same else "false",
                    "reference": kind}
        obs_ts = _parse_iso(given_obs)
        if obs_ts is None or (cur_rev is None and cur_updated is None):
            return {"changed_since_reference": "unknown", "reference": kind,
                    "reference_note": note_unknown}
        if cur_updated is None:
            return {"changed_since_reference": "unknown", "reference": kind,
                    "reference_note": note_unknown}
        return {"changed_since_reference": "true" if cur_updated > obs_ts else "false",
                "reference": kind}
    rec = None
    if session:
        rec = _read_last(session).get(ref_key)
    if isinstance(rec, dict):
        kind = "session_last"
        was_rev = rec.get("state_revision")
        if cur_rev is not None and was_rev is not None:
            try:
                same = int(was_rev) == int(cur_rev)
            except (TypeError, ValueError):
                return {"changed_since_reference": "unknown", "reference": kind,
                        "reference_note": note_unknown}
            return {"changed_since_reference": "true" if not same else "false",
                    "reference": kind}
        was_obs = _parse_iso(rec.get("observed_at"))
        if cur_updated is not None and was_obs is not None:
            return {"changed_since_reference": "true" if cur_updated > was_obs else "false",
                    "reference": kind}
        return {"changed_since_reference": "unknown", "reference": kind,
                "reference_note": note_unknown}
    return {"changed_since_reference": "unknown", "reference": "unavailable",
            "reference_note": note_unknown}


def _reference_key(cwd: str, scope: str, run: Any) -> str:
    return f"{cwd}|{scope}|{run or ''}"


# ── v3 selection: summary or requested sections ──

_SECTION_KEYS = frozenset(SELECTABLE_SECTIONS)


def _brief_value(value: Any) -> Any:
    """A receipt's recorded value with long strings cut like brief's fields."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            text = json.dumps(v, ensure_ascii=False, sort_keys=True)
            out[k] = v if len(text) <= 80 else f"<elided: {len(text)} chars>"
        return out
    return value


def _open_ids(payload: dict) -> dict:
    def ids(items: Any, key: str = "instance") -> List[Any]:
        return [i.get(key) for i in items or [] if isinstance(i, dict) and i.get(key)]

    calls = payload.get("calls") or []
    delegations = payload.get("delegations") or []
    verifying = payload.get("verifying") or []
    return {
        "tasks": ids(payload.get("tasks")),
        "choices": ids(payload.get("choices")),
        "asks": [a.get("ask") or a.get("instance") for a in payload.get("asks") or []
                 if isinstance(a, dict) and (a.get("ask") or a.get("instance"))],
        "waits": ids(payload.get("waits")),
        "verifying": ids(verifying) if isinstance(verifying, list) else [],
        "calls": [c.get("id") for c in calls if isinstance(c, dict)
                  and c.get("status") == reply_delta.CALL_OPEN],
        "delegations": [d.get("id") for d in delegations if isinstance(d, dict)
                        and d.get("status") in reply_delta.OPEN_DELEGATION],
    }


def _current_task(tasks: List[dict], nxt: dict) -> Optional[dict]:
    if not tasks:
        return None
    inst = nxt.get("instance") if nxt.get("do") == "report" else None
    for t in tasks:
        if isinstance(t, dict) and t.get("instance") == inst:
            return t
    work = [t for t in tasks if isinstance(t, dict) and not t.get("standby")]
    return (work or tasks)[0]


def _current_choices(choices: List[dict], nxt: dict) -> List[dict]:
    if not choices:
        return []
    if nxt.get("do") == "select":
        hit = next((c for c in choices if isinstance(c, dict)
                    and c.get("instance") == nxt.get("instance")), None)
        return [hit] if hit is not None else []
    if nxt.get("do") == "person":
        for c in choices:
            if not isinstance(c, dict):
                continue
            choosers = set(c.get("choosers") or [c.get("chooser")])
            if ir.CHOOSER_AGENT not in choosers or c.get("held"):
                return [c]
    return []


def _section_note(name: str) -> str:
    return f'sections=["{name}"] or full=true'


def summary(payload: dict, args: dict, entry: dict, nxt: Optional[dict] = None) -> dict:
    """The default v3 reply from the current state: the next action's task or
    choice (with prompt/returns/rules), open ids, waits/asks/limits and
    terminal/error status.  Every other section with content is named in the
    structured ``truncated`` map (never removed by value-based null/[] rules)."""
    nxt = nxt or {}
    out: Dict[str, Any] = {}
    truncated: Dict[str, Any] = {}
    for key, value in payload.items():
        if key in _SECTION_KEYS:
            continue
        out[key] = value
    out["open"] = _open_ids(payload)
    tasks = [t for t in payload.get("tasks") or [] if isinstance(t, dict)]
    task = _current_task(tasks, nxt)
    if task is not None:
        out["tasks"] = [task]
        if len(tasks) > 1:
            truncated["tasks"] = {"shown": [task.get("instance")], "total": len(tasks),
                                  "see": _section_note("tasks")}
    choices = [c for c in payload.get("choices") or [] if isinstance(c, dict)]
    picked = _current_choices(choices, nxt)
    if picked:
        out["choices"] = picked
        if len(choices) > len(picked):
            truncated["choices"] = {"shown": [c.get("instance") for c in picked],
                                    "total": len(choices), "see": _section_note("choices")}
    for key in ("waits", "verifying", "asks", "loop_limits", "visit_limits",
                "waiting_window", "move_request"):
        if payload.get(key):
            out[key] = payload[key]
    calls = [c for c in payload.get("calls") or [] if isinstance(c, dict)
             and c.get("status") == reply_delta.CALL_OPEN]
    if calls:
        out["calls"] = calls
    if nxt.get("do") == "delegate":
        dels = [d for d in payload.get("delegations") or [] if isinstance(d, dict)
                and d.get("status") in reply_delta.OPEN_DELEGATION]
        if dels:
            out["delegations"] = dels
    keep = {str(k) for k in (args.get("results") or []) if isinstance(k, str)}
    result = payload.get("result")
    if isinstance(result, dict) and result:
        if keep:
            picked_result = {k: v for k, v in result.items() if k in keep}
            if picked_result:
                out["result"] = picked_result
            if len(picked_result) < len(result):
                truncated["result"] = {"shown": sorted(picked_result),
                                       "total": len(result), "see": _section_note("result")}
        else:
            truncated["result"] = {"total": len(result), "see": _section_note("result")}
    included = {"tasks", "choices", "waits", "verifying", "asks", "loop_limits",
                "visit_limits", "waiting_window", "move_request", "calls",
                "delegations", "result"}
    omitted = []
    for key in SELECTABLE_SECTIONS:
        if key in included or key not in payload:
            continue
        value = payload.get(key)
        if isinstance(value, (list, dict)) and not value:
            continue
        if value is None:
            continue
        omitted.append(key)
    if omitted:
        truncated["omitted_sections"] = omitted
    if truncated:
        out["truncated"] = truncated
    return out


def select_sections(payload: dict, args: dict, entry: dict) -> dict:
    """The v3 reply when the caller names ``sections=[...]``: current-state
    sections whole, plus the metadata fields and any ``results`` keys."""
    requested = args.get("sections")
    if not isinstance(requested, list) or not all(isinstance(s, str) for s in requested):
        raise ValueError("'sections' must be a list of section names")
    allowed = set(entry.get("selectable_sections") or ())
    unknown = [s for s in requested if s not in allowed]
    if unknown:
        raise ValueError(f"unknown section(s) {', '.join(unknown)} (allowed: "
                         f"{', '.join(sorted(allowed))})")
    out: Dict[str, Any] = {}
    for key, value in payload.items():
        if key in _SECTION_KEYS:
            continue
        out[key] = value
    out["open"] = _open_ids(payload)
    for name in requested:
        if name in payload:
            out[name] = payload[name]
    keep = {str(k) for k in (args.get("results") or []) if isinstance(k, str)}
    if keep and isinstance(payload.get("result"), dict):
        picked = {k: v for k, v in payload["result"].items() if k in keep}
        if picked:
            out["result"] = picked
    return out


def select_v3(payload: dict, args: dict, entry: dict, nxt: Optional[dict] = None) -> dict:
    if args.get("sections") is not None:
        return select_sections(payload, args, entry)
    return summary(payload, args, entry, nxt)


# ── envelope ──


def wrap_v3(payload: Dict[str, Any], *, args: dict, nxt: Optional[dict] = None,
            session: str = "", cwd: str = "", scope: Optional[str] = None) -> Dict[str, Any]:
    """``payload`` as the v3 envelope for this reply, with ``as_of`` and the
    comparison against the reference or this session's last reply revision."""
    out_payload = convert_returns_v3(payload)
    nxt_obj = nxt if nxt is not None else out_payload.get("next")
    if isinstance(nxt_obj, dict):
        nxt_obj = convert_returns_v3({"next": nxt_obj})["next"]
        problems = validate_next(nxt_obj)
        if problems:
            raise ValueError("v3 next does not match NEXT_SCHEMA: " + "; ".join(problems))
    scope_val = out_payload.get("scope")
    if scope_val is None:
        scope_val = scope if scope is not None else (args.get("scope") or "")
    cwd_val = cwd or str(args.get("cwd") or "").strip() or request_context.cwd()
    info = run_state_info(cwd_val, scope_val if scope_val else scope)
    ref_key = _reference_key(cwd_val, str(scope_val or ""), out_payload.get("run"))
    cmp_ = _compare(args, info, session, ref_key)
    envelope: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "run": out_payload.get("run"),
        "scope": scope_val,
        "status": out_payload.get("status"),
    }
    if nxt_obj is not None:
        envelope["next"] = nxt_obj
    for key, value in out_payload.items():
        if key not in envelope:
            envelope[key] = value
    envelope["as_of"] = {
        "observed_at": info["observed_at"],
        "state_revision": info["state_revision"],
        "run_seq": info["run_seq"],
    }
    envelope["changed_since_reference"] = cmp_["changed_since_reference"]
    envelope["reference"] = cmp_["reference"]
    if cmp_.get("reference_note"):
        envelope["reference_note"] = cmp_["reference_note"]
    if session:
        _write_last(session, ref_key, {
            "state_revision": info["state_revision"],
            "run_seq": info["run_seq"],
            "observed_at": info["observed_at"],
        })
    return envelope
