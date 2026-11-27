"""Typed start inputs of a v2 definition (``docs/cflow-v2.md`` 2.6).

A definition declares ``inputs:`` at the top level; the compiler checks the
declaration with :func:`schema` and keeps it in ``chart.meta['inputs']``.
Whoever starts a run (the dashboard's form, ``--input``, the MCP spawn tool)
hands the raw values to :func:`normalize`, and the runtime folds the result
into the chart with :func:`apply` before it writes ``chart.json`` -- so the
snapshot records what the run was started with.

Types:

=============  ==============================================================
type           value
=============  ==============================================================
``string``     one line of text
``text``       text, several lines
``int``        an integer
``bool``       true / false
``enum``       one of ``choices``
``list``       a list of strings (form/CLI text: one per line, or commas)
``invariants`` a list of ``{text, probe}``: rules the run must keep
``acceptance`` a list of ``{text, probe}``: what must hold when it finishes
=============  ==============================================================

What :func:`apply` does with the values:

- ``data['inputs']`` holds every input (prompts read ``${inputs.goal}``).
- Each ``invariants`` item is a rule ``input-invariant-<n>`` (why: "user-
  declared invariant", delivered to every task). An item with a ``probe`` is
  also an ``always`` monitor of the same name: the probe exiting 0 is the
  invariant holding; a non-zero exit halts the run (``on_violation: halt``).
- The ``acceptance`` items are listed in ``spec['acceptance']`` (``[{id,
  text, probe}]``), which the runtime checks before the run finishes ok (a
  probe's exit 0 = met), and together are one rule ``input-acceptance``
  delivered to every task, so the last task's prompt carries them for the
  agent's own check of the text-only items.

Two declaration keys only shape the form, never the value: ``group`` puts the
input in a block with a heading of that name (the other inputs of the same
group are drawn beside it, so a group's rows line up with each other), and
``wide: true`` makes the row take the whole width of its block instead of
one of its two columns.

A ``string`` input may declare ``options: {from, of, empty}``: its value is
picked from a list the host fills at run time instead of a fixed ``choices``
(the form draws a combobox, docs/cflow-v2.md 2.6). ``from`` names the list:
``profiles`` (the launcher's profiles), ``harnesses`` (the harnesses a
profile may run), ``models`` (the model presets and model choices a
profile's harness takes) or ``routes`` (a routing slot selection,
claunch-cvife.1: ``tier:<id>`` or ``PROFILE[:HARNESS][@MODEL]`` -- the
combobox offers the tiers and the profiles, and a value is checked by
parsing it rather than by list membership, so a typed ``:HARNESS`` /
``@MODEL`` suffix is accepted when it launches). ``harnesses`` and
``models`` depend on a profile: ``of`` names the ``profiles`` input that
holds it; without ``of``, or while that input is empty, the profile is what
an empty value of it means. ``empty`` on a ``profiles`` input says what
that is: ``session`` (the run's own session's profile, the only meaning). The lists come from a *catalog* the caller
hands :func:`normalize` and :func:`settle` (``claude_launcher.input_options``
builds one); without a catalog the engine does not check them -- the
engine has no launcher config of its own. A value outside its list is
refused like an enum's, and so is a parent change that leaves a dependent's
value outside the parent's new list.

An input declared ``set_by: [agent]`` may be written once more after the
run started, while it is still empty, by the run's driver
(``runtime.set_input`` through ``flow_input`` / ``claunch cflow2 input``).
An input declared ``set_by: [user]`` may be changed by a person at any time
(``claunch cflow2 input --user``, the run page, ``POST /api/cflow2/input``);
it may be a ``bool``. :func:`settle` checks either write the way
:func:`normalize` checks a start.

Two declaration keys tie an input's value to the run's course:

- ``round_reset: <value>`` -- when a ``rounds: true`` loop starts its second
  or later iteration, the runtime writes this value into the input
  (journal ``input_set`` with ``by: round-reset``). An input a person wrote
  during the round that just ended keeps that write (:func:`round_resets`'s
  ``keep``): a value chosen for the next round is not lost at its start.
- ``lock: {by, in, value}`` -- while input ``by`` holds one of the values in
  ``in``, this input is read-only and holds ``value``. :func:`normalize`
  forces it at start, :func:`settle` refuses a write to it, and a write of
  ``by`` that makes the lock hold also writes ``value`` into it
  (:func:`forced`). When ``by`` leaves ``in`` the input keeps the forced
  value until somebody changes it. ``by`` may not be locked itself.
  :func:`view` hands the lock to forms, which draw the input disabled.

Probes are shell commands a person typed. They run as written; no run value
is ever substituted into them (the same rule as ``verify``).

Constraints across inputs (top-level ``input_constraints:``) are checked by
:func:`constraints` at compile time and kept in ``chart.meta['input_constraints']``.
Each is ``{assert, fields, message}``: ``assert`` is an expression
(``cflow2/expr.py``) over ``$inputs.<name>`` that must be true for the values
to be accepted; ``fields`` (default: the inputs it reads) are the inputs a
form marks when it is false. :func:`normalize` evaluates them after the
per-field checks, so a start, the dashboard's ``POST /api/cflow2/inputs/check``
and the CLI refuse the same values with the same message.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from . import ir

T_STRING = "string"
T_TEXT = "text"
T_INT = "int"
T_BOOL = "bool"
T_ENUM = "enum"
T_LIST = "list"
T_INVARIANTS = "invariants"
T_ACCEPTANCE = "acceptance"
TYPES = (T_STRING, T_TEXT, T_INT, T_BOOL, T_ENUM, T_LIST, T_INVARIANTS, T_ACCEPTANCE)
#: Types whose value is a list.
LIST_TYPES = (T_LIST, T_INVARIANTS, T_ACCEPTANCE)
#: Types whose items are ``{text, probe}``.
CHECK_TYPES = (T_INVARIANTS, T_ACCEPTANCE)

KEYS = ("type", "label", "help", "required", "default", "choices", "placeholder", "precheck",
        "set_by", "options", "group", "wide", "round_reset", "lock")
#: Keys of ``lock:`` (module doc): the input whose value locks this one, the
#: values of it that lock, and the value this input is held at meanwhile.
LOCK_KEYS = ("by", "in", "value")
#: What ``options.from`` may name (the module docstring): the lists a host's
#: catalog answers.
OPT_PROFILES = "profiles"
OPT_HARNESSES = "harnesses"
OPT_MODELS = "models"
OPT_ROUTES = "routes"
OPTION_SOURCES = (OPT_PROFILES, OPT_HARNESSES, OPT_MODELS, OPT_ROUTES)
#: Lists that are a profile's, and so take ``of``.
OPTION_DEPENDENT = (OPT_HARNESSES, OPT_MODELS)
OPTION_KEYS = ("from", "of", "empty")
#: What an empty ``profiles`` input stands for (``options.empty``).
EMPTY_SESSION = "session"
EMPTY_MEANINGS = (EMPTY_SESSION,)
#: Start inputs retired with a replacement (claunch-cvife.1): naming one is
#: refused with the new name, never silently accepted -- no alias. Used only
#: when the schema declares the replacement.
RETIRED_INPUTS = {
    "delegate_profile": "delegate_route",
    "delegate_model": "delegate_route",
    "reviewer_profile": "reviewer_route",
    "reviewer_harness": "reviewer_route",
}


def _unknown_input(name: str, schema_: Dict[str, Any]) -> str:
    """Why ``name`` is not an input of ``schema_``: a retired name points at
    its replacement."""
    new = RETIRED_INPUTS.get(str(name))
    if new and new in (schema_ or {}):
        return (f"input {name!r} was replaced by {new!r} (claunch-cvife.1): give "
                f"{new}: 'tier:<id>' or 'PROFILE[:HARNESS][@MODEL]'")
    return f"unknown input {name!r} (declared: {', '.join(schema_ or {}) or 'none'})"
#: What ``precheck:`` may name: a readiness check the start form runs before
#: the user may turn the input on (``gh``: GET /api/tools/gh?cwd= says the
#: client is installed and signed in to the repository's host; ``fork``:
#: the selected harness supports conversation copying). The session creation
#: boundary enforces fork; the workflow rechecks gh when it acts.
PRECHECKS = ("gh", "fork")
#: Who ``set_by:`` may let write an input after the run started
#: (:func:`settle`): ``agent`` is the run's driver, through ``flow_input`` or
#: ``claunch cflow2 input``, and fills an empty input once; ``user`` is a
#: person, through ``claunch cflow2 input --user``, the dashboard's run page
#: or ``POST /api/cflow2/input``, and may change the value at any time
#: (claunch-umq1f).
SETTER_AGENT = "agent"
SETTER_USER = "user"
SETTERS = (SETTER_AGENT, SETTER_USER)
#: Types an input the agent fills after start may have. ``bool`` has no
#: empty value (an unset one is false), and the check lists are folded into
#: rules and monitors at start (:func:`apply`), which a later write would not
#: redo.
SETTABLE_TYPES = (T_STRING, T_TEXT, T_INT, T_ENUM, T_LIST)
#: Types a person may change after start: the agent's, and ``bool`` -- a
#: person overwrites, so a value that is never empty is no obstacle. The
#: check lists stay out for the reason above.
USER_SETTABLE_TYPES = SETTABLE_TYPES + (T_BOOL,)
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

RULE_INVARIANT = "input-invariant-{n}"
RULE_ACCEPTANCE = "input-acceptance"
INVARIANT_WHY = "user-declared invariant"
ACCEPTANCE_WHY = "user-declared acceptance criteria"
#: Seconds between two runs of an invariant's probe.
MONITOR_EVERY = 300
#: The header the compiler puts above delivered rule texts (frontend).
RULES_HEADER = "── 규칙 ──"

_TRUE = ("true", "yes", "y", "1", "on")
_FALSE = ("false", "no", "n", "0", "off", "")


CONSTRAINT_KEYS = ("assert", "fields", "message")
#: The error key a violated constraint is reported under when it names no
#: field (an ``errors`` mapping is name -> why).
CONSTRAINT_ERROR_KEY = "_constraints"


class InputsError(ValueError):
    """A declaration that does not hold together (compile time)."""


# --------------------------------------------------------------------------- #
# declaration
# --------------------------------------------------------------------------- #
def schema(raw: Any) -> Dict[str, Dict[str, Any]]:
    """The ``inputs:`` declaration checked and filled in: every entry has
    every key of :data:`KEYS` (``required`` defaults to false). Raises
    :class:`InputsError` naming the input."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InputsError(f"inputs must be a mapping of name -> declaration, got {type(raw).__name__}")
    out: Dict[str, Dict[str, Any]] = {}
    for name, decl in raw.items():
        name = str(name)
        if not NAME_RE.match(name):
            raise InputsError(f"input {name!r}: a name is letters, digits and _ (not starting "
                              f"with a digit)")
        if isinstance(decl, str):
            decl = {"type": decl}
        if decl is None:
            decl = {}
        if not isinstance(decl, dict):
            raise InputsError(f"input {name!r}: the declaration must be a mapping")
        unknown = [k for k in decl if k not in KEYS]
        if unknown:
            raise InputsError(f"input {name!r}: unknown key {unknown[0]!r} (allowed: {', '.join(KEYS)})")
        typ = decl.get("type", T_STRING)
        if typ not in TYPES:
            raise InputsError(f"input {name!r}: unknown type {typ!r} (allowed: {', '.join(TYPES)})")
        required = decl.get("required", False)
        if not isinstance(required, bool):
            raise InputsError(f"input {name!r}: required must be true or false")
        for key in ("label", "help", "placeholder"):
            if decl.get(key) is not None and not isinstance(decl[key], str):
                raise InputsError(f"input {name!r}: {key} must be a string")
        choices = decl.get("choices")
        if typ == T_ENUM:
            if not isinstance(choices, list) or not choices \
                    or not all(isinstance(c, str) and c for c in choices):
                raise InputsError(f"input {name!r}: an enum needs choices, a list of strings")
            if len(set(choices)) != len(choices):
                raise InputsError(f"input {name!r}: choices repeat a value")
        elif choices is not None:
            raise InputsError(f"input {name!r}: choices apply to type enum only")
        group = decl.get("group")
        if group is not None:
            if not isinstance(group, str) or not group.strip():
                raise InputsError(f"input {name!r}: group must be a non-empty name")
            group = group.strip()
        wide = decl.get("wide", False)
        if not isinstance(wide, bool):
            raise InputsError(f"input {name!r}: wide must be true or false")
        precheck = decl.get("precheck")
        if precheck is not None and precheck not in PRECHECKS:
            raise InputsError(f"input {name!r}: unknown precheck {precheck!r} "
                              f"(allowed: {', '.join(PRECHECKS)})")
        if precheck == "fork" and typ != T_BOOL:
            raise InputsError(f"input {name!r}: precheck fork requires type bool")
        set_by = decl.get("set_by")
        if set_by is not None:
            if isinstance(set_by, str):
                set_by = [set_by]
            if not isinstance(set_by, list) or not all(isinstance(x, str) for x in set_by):
                raise InputsError(f"input {name!r}: set_by must be a list of "
                                  f"{', '.join(SETTERS)}")
            bad = [x for x in set_by if x not in SETTERS]
            if bad:
                raise InputsError(f"input {name!r}: unknown set_by {bad[0]!r} "
                                  f"(allowed: {', '.join(SETTERS)})")
            if SETTER_AGENT in set_by and typ not in SETTABLE_TYPES:
                raise InputsError(f"input {name!r}: set_by {SETTER_AGENT} applies to types "
                                  f"{', '.join(SETTABLE_TYPES)}, not {typ}")
            if SETTER_USER in set_by and typ not in USER_SETTABLE_TYPES:
                raise InputsError(f"input {name!r}: set_by {SETTER_USER} applies to types "
                                  f"{', '.join(USER_SETTABLE_TYPES)}, not {typ}")
        options = _options_decl(name, typ, decl.get("options"))
        entry = {
            "type": typ,
            "label": decl.get("label") or name,
            "help": decl.get("help") or "",
            "required": required,
            "default": None,
            "choices": list(choices) if typ == T_ENUM else None,
            "placeholder": decl.get("placeholder") or "",
            "precheck": precheck,
            "set_by": sorted(set(set_by or [])),
            "options": options,
            "group": group,
            "wide": wide,
            "round_reset": None,
            "lock": None,
        }
        if decl.get("default") is not None:
            value, err = _coerce(entry, decl["default"], strict=True)
            if err:
                raise InputsError(f"input {name!r}: default {decl['default']!r} {err}")
            entry["default"] = value
        if decl.get("round_reset") is not None:
            if typ in CHECK_TYPES:
                raise InputsError(f"input {name!r}: round_reset does not apply to type {typ}")
            value, err = _coerce(entry, decl["round_reset"], strict=True)
            if err:
                raise InputsError(f"input {name!r}: round_reset {decl['round_reset']!r} {err}")
            entry["round_reset"] = value
        out[name] = entry
        if decl.get("lock") is not None:
            entry["lock"] = decl["lock"]  # checked below, once every input is known
    for name, entry in out.items():
        if entry.get("lock") is not None:
            entry["lock"] = _lock_decl(name, entry, entry["lock"], out)
    for name, entry in out.items():
        parent = (entry.get("options") or {}).get("of")
        if parent is None:
            continue
        pdecl = out.get(parent)
        if pdecl is None:
            raise InputsError(f"input {name!r}: options.of names {parent!r}, which is not "
                              f"declared")
        if ((pdecl.get("options") or {}).get("from")) != OPT_PROFILES:
            raise InputsError(f"input {name!r}: options.of names {parent!r}, which is not an "
                              f"input with options from {OPT_PROFILES}")
    return out


def _lock_decl(name: str, entry: Dict[str, Any], raw: Any,
               decls: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """``lock:`` checked: ``{by, in, value}``. ``by`` names another declared
    input that is not itself locked (no chains), ``in`` lists values of it
    (each checked against its type), ``value`` is a value of this input."""
    if not isinstance(raw, dict):
        raise InputsError(f"input {name!r}: lock must be a mapping (by, in, value)")
    unknown = [k for k in raw if k not in LOCK_KEYS]
    if unknown:
        raise InputsError(f"input {name!r}: unknown lock key {unknown[0]!r} "
                          f"(allowed: {', '.join(LOCK_KEYS)})")
    if entry["type"] in CHECK_TYPES:
        raise InputsError(f"input {name!r}: lock does not apply to type {entry['type']}")
    by = raw.get("by")
    if not isinstance(by, str) or by not in decls:
        raise InputsError(f"input {name!r}: lock.by must name a declared input")
    if by == name:
        raise InputsError(f"input {name!r}: lock.by names the input itself")
    if (decls[by].get("lock")) is not None:
        raise InputsError(f"input {name!r}: lock.by names {by!r}, which is locked itself")
    when = raw.get("in")
    if not isinstance(when, list) or not when:
        raise InputsError(f"input {name!r}: lock.in must be a non-empty list of values of {by!r}")
    held = []
    for v in when:
        got, err = _coerce(decls[by], v, strict=True)
        if err:
            raise InputsError(f"input {name!r}: lock.in value {v!r} of {by!r} {err}")
        held.append(got)
    if "value" not in raw:
        raise InputsError(f"input {name!r}: lock needs the value the input is held at")
    if raw["value"] is None:
        value = _empty(entry)
    else:
        value, err = _coerce(entry, raw["value"], strict=True)
        if err:
            raise InputsError(f"input {name!r}: lock.value {raw['value']!r} {err}")
    return {"by": by, "in": held, "value": value}


def lock_of(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any],
            name: str) -> Optional[Dict[str, Any]]:
    """Input ``name``'s ``lock`` when it holds for ``values`` (its ``by``
    input holds one of ``in``), else ``None``."""
    lock = ((schema_ or {}).get(name) or {}).get("lock")
    if not lock:
        return None
    return lock if (values or {}).get(lock["by"]) in lock["in"] else None


def forced(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any]) -> Dict[str, Any]:
    """name -> value for every input whose ``lock`` holds for ``values`` and
    whose value differs from the one the lock holds it at: what a write of
    the ``by`` input (or a start) must also write."""
    out: Dict[str, Any] = {}
    for name in schema_ or {}:
        lock = lock_of(schema_, values, name)
        if lock is not None and (values or {}).get(name) != lock["value"]:
            out[name] = copy.deepcopy(lock["value"])
    return out


def round_resets(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any],
                 keep: Optional[List[str]] = None) -> Dict[str, Any]:
    """name -> value for every input declaring ``round_reset`` whose value
    differs from it, skipping the names in ``keep`` (inputs a person wrote
    during the round that just ended -- their write carries to the next
    round). What the runtime writes when a ``rounds: true`` loop starts its
    second or later iteration. Locks are applied on top
    (:func:`forced`) by the caller."""
    out: Dict[str, Any] = {}
    for name, decl in (schema_ or {}).items():
        if decl.get("round_reset") is None or name in (keep or []):
            continue
        if (values or {}).get(name) != decl["round_reset"]:
            out[name] = copy.deepcopy(decl["round_reset"])
    return out


def _options_decl(name: str, typ: str, raw: Any) -> Optional[Dict[str, Any]]:
    """``options:`` checked: ``{from, of, empty}`` with every key present
    (``of``/``empty`` ``None`` where they do not apply)."""
    if raw is None:
        return None
    if typ != T_STRING:
        raise InputsError(f"input {name!r}: options apply to type string only")
    if isinstance(raw, str):
        raw = {"from": raw}
    if not isinstance(raw, dict):
        raise InputsError(f"input {name!r}: options must be a mapping (from, of, empty)")
    unknown = [k for k in raw if k not in OPTION_KEYS]
    if unknown:
        raise InputsError(f"input {name!r}: unknown options key {unknown[0]!r} "
                          f"(allowed: {', '.join(OPTION_KEYS)})")
    src = raw.get("from")
    if src not in OPTION_SOURCES:
        raise InputsError(f"input {name!r}: options.from must be one of "
                          f"{', '.join(OPTION_SOURCES)}")
    of = raw.get("of")
    if of is not None:
        if src not in OPTION_DEPENDENT:
            raise InputsError(f"input {name!r}: options.of applies to "
                              f"{', '.join(OPTION_DEPENDENT)} only")
        if not isinstance(of, str) or not NAME_RE.match(of):
            raise InputsError(f"input {name!r}: options.of must name another input")
        if of == name:
            raise InputsError(f"input {name!r}: options.of names the input itself")
    empty = raw.get("empty")
    if empty is not None:
        if src != OPT_PROFILES:
            raise InputsError(f"input {name!r}: options.empty applies to {OPT_PROFILES} only")
        if empty not in EMPTY_MEANINGS:
            raise InputsError(f"input {name!r}: options.empty must be one of "
                              f"{', '.join(EMPTY_MEANINGS)}")
    elif src == OPT_PROFILES:
        empty = EMPTY_SESSION
    return {"from": src, "of": of, "empty": empty}


def _input_refs(text: str) -> List[str]:
    """The input names an assert reads (``$inputs.<name>``), in order."""
    from . import expr

    names: List[str] = []

    def walk(node: Any) -> None:
        if not isinstance(node, tuple) or not node:
            return
        if node[0] == "ref":
            if node[1] == "inputs" and node[2] and node[2][0][0] == "field":
                if node[2][0][1] not in names:
                    names.append(node[2][0][1])
            for seg in node[2]:
                if seg[0] == "index":
                    walk(seg[1])
            return
        for item in node[1:]:
            if isinstance(item, (list, tuple)):
                if isinstance(item, list):
                    for sub in item:
                        walk(sub)
                else:
                    walk(item)

    walk(expr.parse(text).ast)
    return names


def constraints(raw: Any, schema_: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The ``input_constraints:`` declaration checked against the inputs
    schema: a list of ``{assert, fields, message}``. The assert must parse,
    read only ``$inputs`` (no collection functions) and name declared
    inputs; ``fields`` defaults to the inputs it reads. Raises
    :class:`InputsError` naming the constraint (1-based)."""
    from . import expr

    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InputsError("input_constraints must be a list of {assert, fields, message}")
    out: List[Dict[str, Any]] = []
    for n, item in enumerate(raw, 1):
        where = f"input_constraints[{n}]"
        if isinstance(item, str):
            item = {"assert": item}
        if not isinstance(item, dict):
            raise InputsError(f"{where}: must be a mapping with assert (or the assert text)")
        unknown = [k for k in item if k not in CONSTRAINT_KEYS]
        if unknown:
            raise InputsError(f"{where}: unknown key {unknown[0]!r} "
                              f"(allowed: {', '.join(CONSTRAINT_KEYS)})")
        text = item.get("assert")
        if not isinstance(text, str) or not text.strip():
            raise InputsError(f"{where}: assert must be a non-empty expression")
        try:
            roots = expr.references(text)
            calls = expr.collection_calls(text)
            reads = _input_refs(text)
        except expr.ExprError as exc:
            raise InputsError(f"{where}: assert does not parse: {exc}") from None
        other = sorted(r for r in roots if r != "inputs")
        if other:
            raise InputsError(f"{where}: assert may read only $inputs, not ${other[0]}")
        if calls:
            raise InputsError(f"{where}: assert may not call collection functions")
        undeclared = [r for r in reads if r not in schema_]
        if undeclared:
            raise InputsError(f"{where}: $inputs.{undeclared[0]} is not a declared input")
        fields = item.get("fields")
        if fields is None:
            fields = reads
        if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            raise InputsError(f"{where}: fields must be a list of input names")
        bad = [f for f in fields if f not in schema_]
        if bad:
            raise InputsError(f"{where}: field {bad[0]!r} is not a declared input")
        message = item.get("message")
        if message is not None and (not isinstance(message, str) or not message.strip()):
            raise InputsError(f"{where}: message must be a non-empty string")
        out.append({"assert": text.strip(), "fields": list(fields),
                    "message": (message or "").strip() or f"constraint not met: {text.strip()}"})
    return out


def violations(constraints_: Optional[List[Dict[str, Any]]], values: Dict[str, Any]
               ) -> List[Dict[str, Any]]:
    """The constraints that do not hold for ``values`` (normalized), each
    ``{assert, fields, message}``. An assert that cannot be evaluated counts
    as not holding, with the evaluation error appended to its message."""
    from . import expr

    out: List[Dict[str, Any]] = []
    for c in constraints_ or []:
        try:
            ok = expr.truthy(expr.evaluate(c["assert"], {"inputs": values}))
            message = c["message"]
        except expr.ExprError as exc:
            ok, message = False, f"{c['message']} (cannot evaluate: {exc})"
        if not ok:
            out.append({**c, "message": message})
    return out


# --------------------------------------------------------------------------- #
# values
# --------------------------------------------------------------------------- #
def _empty(decl: Dict[str, Any]) -> Any:
    if decl["type"] in LIST_TYPES:
        return []
    if decl["type"] == T_BOOL:
        return False
    return None


def initial(decl: Dict[str, Any]) -> Any:
    """The value an input holds when nobody gave one: its ``default``, else
    the type's empty value -- what :func:`normalize` writes for an absent
    input at a start. Also what a definition update writes for an input the
    new definition declares and the live run does not hold yet."""
    if decl.get("default") is not None:
        return copy.deepcopy(decl["default"])
    return _empty(decl)


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) \
        or (isinstance(value, (list, dict)) and not value)


def _text_items(text: str) -> List[str]:
    lines = [ln.strip() for ln in text.splitlines()]
    if len([ln for ln in lines if ln]) <= 1 and "," in text:
        lines = [p.strip() for p in text.split(",")]
    return [ln for ln in lines if ln]


def _check_item(item: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if isinstance(item, str):
        item = {"text": item}
    if not isinstance(item, dict):
        return None, "items must be {text, probe} objects or strings"
    extra = [k for k in item if k not in ("text", "probe")]
    if extra:
        return None, f"unknown item key {extra[0]!r} (allowed: text, probe)"
    text = item.get("text")
    probe = item.get("probe")
    if not isinstance(text, str) or not text.strip():
        return None, "every item needs a non-empty text"
    if probe is not None and not isinstance(probe, str):
        return None, "a probe must be a shell command string"
    probe = probe.strip() if isinstance(probe, str) and probe.strip() else None
    return {"text": text.strip(), "probe": probe}, None


def _coerce(decl: Dict[str, Any], value: Any, strict: bool = False) -> Tuple[Any, Optional[str]]:
    """``(value, None)`` or ``(None, why)``. ``strict`` (a declared default)
    refuses the text spellings a form or CLI would send."""
    typ = decl["type"]
    if typ in (T_STRING, T_TEXT):
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None, "is not text"
        if strict and not isinstance(value, str):
            return None, "is not text"
        value = str(value)
        if typ == T_STRING and "\n" in value.strip():
            return None, "must be one line (use type text for several)"
        return value, None
    if typ == T_INT:
        if isinstance(value, bool):
            return None, "is not an integer"
        if isinstance(value, int):
            return value, None
        if isinstance(value, str) and not strict and re.match(r"^\s*-?\d+\s*$", value):
            return int(value), None
        return None, "is not an integer"
    if typ == T_BOOL:
        if isinstance(value, bool):
            return value, None
        if isinstance(value, str) and not strict and value.strip().lower() in _TRUE + _FALSE:
            return value.strip().lower() in _TRUE, None
        return None, "is not true or false"
    if typ == T_ENUM:
        if isinstance(value, str) and value in decl["choices"]:
            return value, None
        return None, f"is not one of {', '.join(decl['choices'])}"
    if typ == T_LIST:
        if isinstance(value, str) and not strict:
            return _text_items(value), None
        if isinstance(value, list) and all(isinstance(x, str) for x in value):
            return [x.strip() for x in value if x.strip()], None
        return None, "is not a list of strings"
    # invariants / acceptance
    if isinstance(value, str) and not strict:
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError as exc:
                return None, f"is not valid JSON: {exc}"
        else:
            value = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not isinstance(value, list):
        return None, "is not a list of {text, probe} items"
    items = []
    for raw in value:
        if isinstance(raw, dict) and _is_empty(raw.get("text")) and _is_empty(raw.get("probe")):
            continue  # an empty form row
        item, err = _check_item(raw)
        if err:
            return None, err
        items.append(item)
    return items, None


# --------------------------------------------------------------------------- #
# options lists (a host's catalog)
# --------------------------------------------------------------------------- #
#: A catalog answers the lists ``options:`` names. Any object with these
#: methods; ``None`` from a profile's list means "cannot say" (an unknown or
#: unreadable profile -- its own input reports that), and the value is not
#: checked against it:
#:
#: - ``profiles() -> list``
#: - ``harnesses(profile) -> list | None``
#: - ``models(profile) -> list | None``
#: - ``empty_profile(meaning) -> str | None`` -- what an empty ``profiles``
#:   input stands for (:data:`EMPTY_MEANINGS`); ``None`` when unknown.
#: - ``routes() -> list`` and ``route_error(value) -> str | None`` -- a
#:   ``routes`` input's combobox and its check (optional: a catalog without
#:   them does not check ``routes`` inputs).
Catalog = Any


def option_profile(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any], name: str,
                   catalog: Catalog) -> Optional[str]:
    """The profile input ``name``'s list is of (its ``options.of`` value,
    or what an empty one means); ``None`` for a ``profiles`` list."""
    opts = (schema_.get(name) or {}).get("options") or {}
    if opts.get("from") not in OPTION_DEPENDENT:
        return None
    of = opts.get("of")
    value = (values or {}).get(of) if of else None
    if not _is_empty(value):
        return str(value)
    meaning = ((schema_.get(of) or {}).get("options") or {}).get("empty") if of else None
    return catalog.empty_profile(meaning or EMPTY_SESSION)


def option_items(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any], name: str,
                 catalog: Catalog) -> Optional[List[str]]:
    """The values input ``name`` may take now; ``None`` when the catalog
    cannot say (or the input declares no ``options``)."""
    opts = (schema_.get(name) or {}).get("options") or {}
    src = opts.get("from")
    if src == OPT_PROFILES:
        return list(catalog.profiles())
    if src == OPT_ROUTES:
        routes = getattr(catalog, "routes", None)
        return list(routes()) if routes else None
    if src not in OPTION_DEPENDENT:
        return None
    profile = option_profile(schema_, values, name, catalog)
    if not profile:
        return None
    got = catalog.harnesses(profile) if src == OPT_HARNESSES else catalog.models(profile)
    return None if got is None else list(got)


def _option_error(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any], name: str,
                  catalog: Catalog) -> Optional[str]:
    decl = schema_[name]
    value = (values or {}).get(name)
    if not decl.get("options") or _is_empty(value):
        return None
    if decl["options"]["from"] == OPT_ROUTES:
        check = getattr(catalog, "route_error", None)
        err = check(value) if check else None
        return f"{decl['label']} {value!r}: {err}" if err else None
    items = option_items(schema_, values, name, catalog)
    if items is None or value in items:
        return None
    shown = ", ".join(items) or "none"
    src = decl["options"]["from"]
    if src == OPT_PROFILES:
        return f"{decl['label']} {value!r} is not a profile (profiles: {shown})"
    profile = option_profile(schema_, values, name, catalog)
    what, verb = ("a harness", "may run") if src == OPT_HARNESSES else ("a model", "takes")
    return f"{decl['label']} {value!r} is not {what} profile {profile!r} {verb} (choices: {shown})"


def option_errors(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any],
                  catalog: Catalog) -> Dict[str, str]:
    """name -> why, for every input with ``options`` whose value is outside
    its list. Inputs absent from ``values`` (already refused) are skipped."""
    out: Dict[str, str] = {}
    if catalog is None:
        return out
    for name in schema_ or {}:
        if name not in (values or {}):
            continue
        err = _option_error(schema_, values, name, catalog)
        if err:
            out[name] = err
    return out


def option_lists(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any],
                 catalog: Catalog) -> Dict[str, Dict[str, Any]]:
    """What a form fills its comboboxes with: name -> ``{from, profile,
    items}`` for every input with ``options`` (``items`` ``None`` when the
    catalog cannot say, ``profile`` the profile a dependent list is of)."""
    out: Dict[str, Dict[str, Any]] = {}
    if catalog is None:
        return out
    for name, decl in (schema_ or {}).items():
        if not decl.get("options"):
            continue
        out[name] = {"from": decl["options"]["from"],
                     "profile": option_profile(schema_, values, name, catalog),
                     "items": option_items(schema_, values, name, catalog)}
    return out


def normalize(schema_: Dict[str, Dict[str, Any]], raw: Optional[Dict[str, Any]],
              constraints_: Optional[List[Dict[str, Any]]] = None,
              catalog: Catalog = None
              ) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """``(values, errors)`` for the raw values a form, CLI or tool sent.

    Strings are coerced (``int``, ``bool``, ``list`` from newline or comma
    text, check lists from JSON or one text per line); an absent or empty
    value takes the default, else the type's empty value (``None``, ``[]``,
    ``false``). ``errors`` maps an input name (or an unknown key) to why it
    was refused: a required input with no value (``None``, empty text and
    an empty list do not satisfy it), a value of the wrong type, a key the
    schema does not declare.

    ``constraints_`` (:func:`constraints`) are evaluated when every input
    they read passed its own check; a violated one is reported under each
    of its ``fields`` (or :data:`CONSTRAINT_ERROR_KEY` when it has none).

    ``catalog`` (see :data:`Catalog`) checks the inputs that declare
    ``options``; without one they are checked as plain strings."""
    raw = raw or {}
    errors: Dict[str, str] = {}
    values: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return {}, {"_": "inputs must be an object of name -> value"}
    for key in raw:
        if key not in schema_:
            errors[str(key)] = _unknown_input(str(key), schema_) if str(key) in RETIRED_INPUTS \
                else ("unknown input (declared: "
                                f"{', '.join(schema_) or 'none'})")
    for name, decl in schema_.items():
        value = raw.get(name)
        if not _is_empty(value):
            value, err = _coerce(decl, value)
            if err:
                errors[name] = f"{decl['label']} {err}"
                continue
        if _is_empty(value):
            value = initial(decl)
        if decl["required"] and _is_empty(value):
            errors[name] = f"{decl['label']} is required"
            continue
        values[name] = value
    for name, value in forced(schema_, values).items():
        if name in values:
            values[name] = value
    for name, err in option_errors(schema_, values, catalog).items():
        errors.setdefault(name, err)
        values.pop(name, None)
    ready = [c for c in constraints_ or []
             if all(r in values for r in _input_refs(c["assert"]))]
    for c in violations(ready, values):
        for key in c["fields"] or [CONSTRAINT_ERROR_KEY]:
            if key not in errors:
                errors[key] = c["message"]
    return values, errors


def check(schema_: Dict[str, Dict[str, Any]], raw: Optional[Dict[str, Any]],
          constraints_: Optional[List[Dict[str, Any]]] = None,
          catalog: Catalog = None) -> Dict[str, Any]:
    """:func:`normalize` that raises :class:`InputsError` (message lists
    every field; ``.errors`` holds the mapping)."""
    values, errors = normalize(schema_, raw, constraints_, catalog)
    if errors:
        exc = InputsError("invalid inputs: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
        exc.errors = errors  # type: ignore[attr-defined]
        raise exc
    return values


def user_only(decl: Optional[Dict[str, Any]]) -> bool:
    """Whether an input declaration lets a person alone change it after the
    start: ``set_by`` names ``user`` and nothing else (claunch-yunqs)."""
    return list((decl or {}).get("set_by") or []) == [SETTER_USER]


def settle(schema_: Dict[str, Dict[str, Any]], values: Dict[str, Any], name: str,
           raw: Any, setter: str,
           constraints_: Optional[List[Dict[str, Any]]] = None,
           catalog: Catalog = None) -> Any:
    """The value ``setter`` may write into the started run's input ``name``
    (docs/cflow-v2.md 2.6), checked the way a start checks it. ``values`` is
    the run's current ``data.inputs``. Raises :class:`InputsError` when the
    input is undeclared, its ``set_by`` does not name ``setter``, the value
    is of the wrong type, or a constraint does not hold with it.

    ``agent`` fills an empty input once: refused when the input already
    holds a value (the message carries it) or the value is empty. ``user``
    overwrites whatever the input holds; an empty value clears it unless the
    input is required.

    With a ``catalog`` an input with ``options`` is checked against its
    list, and a ``profiles`` input is refused when the new value leaves a
    dependent (``options.of`` naming it) holding a value outside its new
    list -- the dependent is changed or cleared first."""
    decl = (schema_ or {}).get(name)
    if decl is None:
        raise InputsError(_unknown_input(name, schema_))
    if setter not in (decl.get("set_by") or []):
        raise InputsError(f"input {name!r} is fixed when the run starts; its declaration has "
                          f"no set_by: [{setter}]")
    current = (values or {}).get(name)
    lock = lock_of(schema_, values, name)
    if lock is not None:
        raise InputsError(f"{decl['label']} is read-only while {lock['by']} is "
                          f"{(values or {}).get(lock['by'])}; it holds "
                          f"{json.dumps(lock['value'], ensure_ascii=False)}")
    if setter == SETTER_USER:
        if _is_empty(raw) and decl["type"] != T_BOOL:
            if decl.get("required"):
                raise InputsError(f"{decl['label']} is required")
            value = _empty(decl)
        else:
            value, err = _coerce(decl, raw)
            if err:
                raise InputsError(f"{decl['label']} {err}")
            # ' , ' coerces to [] for a list: still a clear, so required holds
            if decl.get("required") and decl["type"] != T_BOOL and _is_empty(value):
                raise InputsError(f"{decl['label']} is required")
    else:
        if not _is_empty(current):
            exc = InputsError(f"input {name!r} already holds "
                              f"{json.dumps(current, ensure_ascii=False)}; "
                              f"it is written only while empty")
            exc.current = current  # type: ignore[attr-defined]
            raise exc
        if _is_empty(raw):
            raise InputsError(f"input {name!r}: an empty value writes nothing")
        value, err = _coerce(decl, raw)
        if err:
            raise InputsError(f"{decl['label']} {err}")
        if _is_empty(value):
            raise InputsError(f"input {name!r}: an empty value writes nothing")
    merged = {**(values or {}), name: value}
    merged.update(forced(schema_, merged))
    if catalog is not None:
        err = _option_error(schema_, merged, name, catalog)
        if err:
            raise InputsError(err)
        for dep, ddecl in schema_.items():
            if (ddecl.get("options") or {}).get("of") != name:
                continue
            err = _option_error(schema_, merged, dep, catalog)
            if err:
                raise InputsError(f"input {name!r}: {err}; change or clear {dep!r} first")
    ready = [c for c in constraints_ or []
             if name in _input_refs(c["assert"])
             and all(r in merged for r in _input_refs(c["assert"]))]
    broken = violations(ready, merged)
    if broken:
        raise InputsError(f"input {name!r}: {broken[0]['message']}")
    return value


# --------------------------------------------------------------------------- #
# folding into the chart
# --------------------------------------------------------------------------- #
def _probe_name(rule_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", rule_id)


def _deliver(chart: ir.Chart, rule_id: str, text: str) -> None:
    for node in chart.nodes.values():
        if node.type != ir.T_TASK:
            continue
        prompt = node.props.get("prompt") or ""
        if RULES_HEADER in prompt:
            prompt = prompt.rstrip("\n") + "\n" + text + "\n"
        else:
            prompt = prompt.rstrip("\n") + ("\n\n" if prompt.strip() else "") \
                + RULES_HEADER + "\n" + text + "\n"
        node.props["prompt"] = prompt
        node.props["rules"] = list(node.props.get("rules") or []) + [rule_id]
        node.props["text_id"] = ir.text_id(node.props.get("title") or "", prompt,
                                           node.props.get("done_when") or "")


def apply(chart: ir.Chart, values: Dict[str, Any]) -> ir.Chart:
    """A copy of ``chart`` with the start inputs folded in (module doc).
    ``values`` are :func:`normalize`'s. The original chart is not changed."""
    out = ir.Chart.from_dict(copy.deepcopy(chart.to_dict()))
    if out.meta.get("inputs_applied"):
        raise InputsError(f"{chart.name}: inputs were already applied to this chart")
    decls = out.meta.get("inputs") or {}
    out.data = dict(out.data or {})
    out.data["inputs"] = copy.deepcopy(values)
    out.meta["inputs_applied"] = True
    out.rules = dict(out.rules or {})
    out.spec = dict(out.spec or {})
    n = 0
    acceptance: List[Dict[str, Any]] = []
    for name, decl in decls.items():
        items = values.get(name) or []
        if decl.get("type") == T_INVARIANTS:
            for item in items:
                n += 1
                rid = RULE_INVARIANT.format(n=n)
                text = f"── 사용자 불변식 {n} ({decl.get('label') or name}) ──\n{item['text']}"
                if item.get("probe"):
                    text += f"\n(기계 확인: `{item['probe']}` — 종료 코드 0이 지켜짐이다)"
                out.rules[rid] = {"text": text, "why": INVARIANT_WHY, "deliver": "all",
                                  "effect": None}
                _deliver(out, rid, text)
                if item.get("probe"):
                    pname = _probe_name(rid)
                    mons = dict(out.spec.get("monitors") or {})
                    mons[rid] = {"always": f"$probe.{pname} != null",
                                 "probe": {pname: item["probe"]},
                                 "every": MONITOR_EVERY, "on_violation": "halt"}
                    out.spec["monitors"] = mons
        elif decl.get("type") == T_ACCEPTANCE:
            for item in items:
                acceptance.append({"id": f"input-acceptance-{len(acceptance) + 1}",
                                   "input": name, "text": item["text"],
                                   "probe": item.get("probe")})
    if acceptance:
        out.spec["acceptance"] = list(out.spec.get("acceptance") or []) + acceptance
        lines = ["── 완료 기준 (사용자 선언) — 런이 끝나기 전에 전부 충족돼야 한다 ──"]
        for item in acceptance:
            how = f" — 기계 확인: `{item['probe']}`(종료 코드 0)" if item.get("probe") \
                else " — 기계 확인 없음: 마지막 작업에서 스스로 대조해 보고에 적는다"
            lines.append(f"- {item['text']}{how}")
        text = "\n".join(lines)
        out.rules[RULE_ACCEPTANCE] = {"text": text, "why": ACCEPTANCE_WHY, "deliver": "all",
                                      "effect": None}
        _deliver(out, RULE_ACCEPTANCE, text)
    return out


def view(schema_: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The schema as an ordered list (what a form draws)."""
    return [{"name": name, **copy.deepcopy(decl)} for name, decl in (schema_ or {}).items()]


__all__ = ("TYPES", "InputsError", "schema", "constraints", "violations", "normalize", "check",
           "settle", "apply", "view", "option_items", "option_errors", "option_lists",
           "lock_of", "forced", "round_resets")


# --------------------------------------------------------------------------- #
# dependency graph and change impact (claunch-cetzf.1)
# --------------------------------------------------------------------------- #
#: An input read in a prompt (``${data.inputs.x}``), an expression
#: (``$data.inputs.x``) or an input constraint (``$inputs.x``).
_INPUT_REF_RE = re.compile(r"(?:\bdata\.inputs|\$inputs)\.([A-Za-z_][A-Za-z0-9_]*)")


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def _refs(value: Any) -> List[str]:
    out: List[str] = []
    for text in _strings(value):
        for m in _INPUT_REF_RE.finditer(text):
            if m.group(1) not in out:
                out.append(m.group(1))
    return out


def dependencies(chart: ir.Chart) -> Dict[str, Dict[str, List[str]]]:
    """Which rules and nodes read each declared input: ``{name: {"rules":
    [rule ids whose text or when reads it], "conditional": [rule ids whose
    when reads it], "nodes": [node ids whose props read it]}}``. Every
    declared input has an entry, empty lists when nothing reads it. A node's
    props include the baked rule texts, so a node that receives a rule
    reading the input is listed too."""
    decls = (chart.meta or {}).get("inputs") or {}
    out: Dict[str, Dict[str, List[str]]] = {
        n: {"rules": [], "conditional": [], "nodes": []} for n in decls}

    def add(name: str, key: str, ident: str) -> None:
        entry = out.get(name)
        if entry is not None and ident not in entry[key]:
            entry[key].append(ident)

    for rid, rule in (chart.rules or {}).items():
        rule = rule or {}
        for name in _refs([rule.get("text"), rule.get("when")]):
            add(name, "rules", rid)
        for name in _refs(rule.get("when")):
            add(name, "conditional", rid)
    for node in chart.nodes.values():
        names = _refs(node.props)
        cond_rules = [rid for rid in node.props.get("rules") or []
                      if ((chart.rules or {}).get(rid) or {}).get("when") is not None]
        for rid in cond_rules:
            names += [n for n in _refs([(chart.rules.get(rid) or {}).get("text"),
                                        (chart.rules.get(rid) or {}).get("when")])
                      if n not in names]
        for name in names:
            add(name, "nodes", node.id)
    return out


def impact(chart: ir.Chart, name: str, before: Dict[str, Any], after: Dict[str, Any],
           active_nodes: List[Tuple[str, str]]) -> Dict[str, Any]:
    """What changing input ``name`` changes (claunch-cetzf.1): the
    conditional rules that turn on or off (``when`` evaluated over the run
    data ``before`` and ``after`` the write), and which of the run's open
    ``active_nodes`` (``(instance, node id)``) read the input, so their
    prompt is re-rendered with the new value."""
    from . import expr as expr_mod

    deps = dependencies(chart).get(name) or {"rules": [], "conditional": [], "nodes": []}

    def holds(cond: str, data: Dict[str, Any]) -> Optional[bool]:
        try:
            return expr_mod.truthy(expr_mod.evaluate(cond, {"data": data, "params": {}}))
        except Exception:  # noqa: BLE001 - shown as unknown
            return None

    rules = []
    for rid in deps["conditional"]:
        body = (chart.rules or {}).get(rid) or {}
        was, now = holds(body["when"], before), holds(body["when"], after)
        if was != now:
            rules.append({"id": rid, "when": body["when"], "was": was, "now": now,
                          "text": str(body.get("text") or "").strip()})
    nodes = set(deps["nodes"])
    tasks = [{"instance": iid, "node": nid} for iid, nid in active_nodes if nid in nodes]
    return {"input": name, "rules": rules, "tasks": tasks, "readers": len(deps["nodes"])}


def format_impact(impact_v: Optional[Dict[str, Any]]) -> str:
    """The block a driver's nudge carries after an input change: rules that
    turned on or off, and the open tasks whose prompt now reads the new
    value. Empty when the change touches neither."""
    if not impact_v:
        return ""
    lines: List[str] = []
    for rule in impact_v.get("rules") or []:
        state = {True: "켜짐", False: "꺼짐", None: "판정 불가"}[rule.get("now")]
        lines.append(f"- 규칙 {rule['id']}: {state} (조건 {rule['when']})")
        if rule.get("now") and rule.get("text"):
            lines.extend("    " + ln for ln in rule["text"].splitlines())
    tasks = impact_v.get("tasks") or []
    if tasks:
        lines.append("- 이 값을 읽는 열린 작업: " + ", ".join(
            f"{t['node']}({t['instance']})" for t in tasks)
            + " — 프롬프트를 새 값으로 다시 읽는다")
    if not lines:
        return ""
    return "\n── 입력 변경의 영향 ──\n" + "\n".join(lines)
