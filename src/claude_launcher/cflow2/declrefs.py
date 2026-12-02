"""Compile-time references into a definition's own declarations (claunch-az237.34).

A definition's prompt sentences used to spell out facts that its declaration
already holds ("the default is stacked"), and the two copies drifted when the
declaration changed (the relation sentence of ``improv-child-spawn-v2`` copied
``default: stacked`` and went stale the day it was removed, claunch-7l7z7).
A prompt may now write the fact as a reference and let the compiler fill it in:

    ``{{inputs.<name>.<field>}}``   a start input of the workflow
    ``{{params.<name>.<field>}}``   a parameter visible where the task sits

The fields are the declaration's own: ``type``, ``default``, ``required``,
``choices``, ``set_by``, ``label``, ``help``, ``placeholder``, ``group`` and
``wide`` for inputs; ``type``, ``default``, ``required`` and ``description`` for
params. A value renders as plain text: strings as written, ``true``/``false``
for booleans, numbers as numbers, lists comma-separated, and ``없음`` for a
value that is not declared.

The compiler (:func:`substitute_chart`, called at the end of
``frontend.compile_text``) replaces every reference in a task's prompt,
``done_when``, ask/choose prompt and in a rule's text, and recomputes each
task's ``text_id`` from the result. An unknown input/param name or field is a
compile error, and so is any ``{{...}}`` left after substitution --
:func:`..check._declaration_checks` reports the same text as an error for a
chart built without the compiler.

The prose side is a check, not a generator: a prompt sentence that still
states a declared fact by hand is compared with the declaration when the two
sit on one line (see :func:`claims_in_line`). It compares ASCII value tokens
only, so :data:`PROSE_LIMITS` says what it cannot see; that sentence travels
with each finding and in ``claunch cflow2 validate``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from . import ir

#: The two declaration kinds a reference may name.
KINDS = ("inputs", "params")

#: Fields a reference may read, per kind.
FIELDS: Dict[str, Tuple[str, ...]] = {
    "inputs": ("type", "default", "required", "choices", "set_by", "label", "help",
               "placeholder", "group", "wide"),
    "params": ("type", "default", "required", "description"),
}

#: What a value that the declaration does not hold renders as.
NONE_TEXT = "없음"

#: The prose check's blind spots (claunch-az237.34): they are printed beside
#: its findings so a green run is not read as "no drift can exist".
PROSE_LIMITS = ("prose check: same-line ASCII value tokens only -- Korean prose "
                "values, claims split across lines and prose not converted to a "
                "declaration reference are not checked")

#: ``{{inputs.<name>.<field>}}`` / ``{{params.<name>.<field>}}``.
REF_RE = re.compile(r"\{\{(inputs|params)\.([A-Za-z_][A-Za-z0-9_]*)\."
                    r"([A-Za-z_][A-Za-z0-9_]*)\}\}")
#: Anything left in braces after substitution is an unresolved reference.
UNRESOLVED_RE = re.compile(r"\{\{[^{}]*\}\}")

#: ``기본값은 X`` / ``기본값: X`` -- a sentence claiming an input's default.
DEFAULT_CLAIM_RE = re.compile(r"기본값(?:은|는|이|가|:)?\s*[`「『'\"]?"
                              r"([A-Za-z][A-Za-z0-9_./:|-]*)")
#: ``생략하면 X`` / ``생략 시`` -- the value an omitted argument takes.
OMIT_CLAIM_RE = re.compile(r"생략(?:하)?면\s*[`「『'\"]?"
                           r"([A-Za-z][A-Za-z0-9_./:|-]*)")
#: ``set_by: [agent]`` / ``set_by [user, agent]``.
SETBY_CLAIM_RE = re.compile(r"set_by\s*[:=]?\s*\[?\s*"
                            r"((?:agent|user)(?:\s*,\s*(?:agent|user))*)")

#: Node properties that are prose a person reads as the task's prompt.
PROSE_KEYS = ("prompt", "done_when")


@dataclass(frozen=True)
class Ref:
    kind: str
    name: str
    field: str
    raw: str


def parse(text: str) -> List[Ref]:
    """Every reference in ``text``, in order."""
    return [Ref(m.group(1), m.group(2), m.group(3), m.group(0))
            for m in REF_RE.finditer(text or "")]


class RefError(ValueError):
    """A reference that does not resolve against the declarations here."""


def render_value(value: Any) -> str:
    """The plain text a declaration value renders as (module doc)."""
    if value is None:
        return NONE_TEXT
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = [render_value(v) for v in value]
        return ", ".join(parts) if parts else NONE_TEXT
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def render(decl: Dict[str, Any], kind: str, field: str) -> str:
    """The text ``{{<kind>.<name>.<field>}}`` stands for. Raises
    :class:`RefError` for a field the kind does not declare."""
    if field not in FIELDS.get(kind, ()):
        raise RefError(f"no field {field!r} on a {kind[:-1]} (fields: "
                       f"{', '.join(FIELDS.get(kind, ()))})")
    decl = decl or {}
    if field == "type":
        return str(decl.get("type") or ("string" if kind == "inputs" else "str"))
    if field == "required":
        return "true" if decl.get("required") else "false"
    if field in ("set_by", "choices"):
        return render_value(list(decl.get(field) or []))
    return render_value(decl.get(field))


def params_at(chart: ir.Chart, node: Optional[ir.Node]) -> Dict[str, Any]:
    """The ``params`` declarations a task's ``$params`` reads: the nearest
    enclosing scope's, else the chart's own (docs 2.2)."""
    if node is not None:
        cur = node.parent
        while cur is not None:
            holder = chart.node(cur)
            if holder.type == ir.T_SCOPE and holder.get("params"):
                return holder.get("params") or {}
            cur = holder.parent
    return chart.params or {}


def decls_at(chart: ir.Chart, node: Optional[ir.Node]) -> Dict[str, Dict[str, Any]]:
    """The declaration tables visible at ``node``."""
    return {"inputs": dict((chart.meta or {}).get("inputs") or {}),
            "params": params_at(chart, node)}


def prose_of_node(node: ir.Node) -> List[Tuple[str, str]]:
    """``(where, text)`` for every prose property the node renders."""
    out: List[Tuple[str, str]] = []
    for key in PROSE_KEYS:
        text = node.get(key)
        if isinstance(text, str) and text:
            out.append((key, text))
    ask = node.get("ask")
    if isinstance(ask, dict) and isinstance(ask.get("prompt"), str) and ask["prompt"]:
        out.append(("ask.prompt", ask["prompt"]))
    return out


def prose_of_chart(chart: ir.Chart) -> List[Tuple[Optional[str], str, str]]:
    """``(node id or None, where, text)`` for every prose surface a reader
    gets as prompt text: task prose, ask/choose prompts and rule texts."""
    out: List[Tuple[Optional[str], str, str]] = []
    for node in chart.walk():
        if node.type in (ir.T_TASK, ir.T_CHOOSE):
            for where, text in prose_of_node(node):
                out.append((node.id, where, text))
    for rid, rule in (chart.rules or {}).items():
        text = (rule or {}).get("text")
        if isinstance(text, str) and text:
            out.append((None, f"rule {rid}", text))
    return out


def _sub_one(text: str, decls: Dict[str, Dict[str, Any]], where: str,
             problems: List[str]) -> str:
    if "{{" not in text:  # the common case: no reference in this text
        return text

    def repl(m: "re.Match[str]") -> str:
        kind, name, field = m.group(1), m.group(2), m.group(3)
        decl = (decls.get(kind) or {}).get(name)
        if decl is None:
            known = ", ".join(sorted(decls.get(kind) or {})) or "none"
            problems.append(f"{where}: {m.group(0)}: no {kind[:-1]} {name!r} is declared "
                            f"here (declared: {known})")
            return m.group(0)
        try:
            return render(decl, kind, field)
        except RefError as exc:
            problems.append(f"{where}: {m.group(0)}: {exc}")
            return m.group(0)

    out = REF_RE.sub(repl, text)
    for m in UNRESOLVED_RE.finditer(out):
        problems.append(f"{where}: {m.group(0)} is not a declaration reference "
                        f"(write {{{{inputs.<name>.<field>}}}} or "
                        f"{{{{params.<name>.<field>}}}})")
    return out


def substitute_chart(chart: ir.Chart) -> List[str]:
    """Replace every declaration reference in the chart's prose with its
    declared value, in place, and return what did not resolve. A task's
    ``text_id`` is recomputed from the substituted prompt (docs 2.1: the id
    is the content id of the text a task carries)."""
    problems: List[str] = []
    for node in chart.walk():
        if node.type not in (ir.T_TASK, ir.T_CHOOSE):
            continue
        decls = decls_at(chart, node)
        changed = False
        for key, text in prose_of_node(node):
            new = _sub_one(text, decls, f"task {node.id} {key}", problems)
            if new != text:
                changed = True
                if key == "ask.prompt":
                    node.props["ask"]["prompt"] = new
                else:
                    node.props[key] = new
        if changed and node.type == ir.T_TASK:
            node.props["text_id"] = ir.text_id(
                node.get("title") or "", node.get("prompt") or "",
                node.get("done_when") or "")
    if chart.rules:
        rules = dict(chart.rules)
        for rid, rule in rules.items():
            text = (rule or {}).get("text")
            if not isinstance(text, str) or not text:
                continue
            new = _sub_one(text, {"inputs": dict((chart.meta or {}).get("inputs") or {}),
                                  "params": chart.params or {}},
                           f"rule {rid}", problems)
            if new != text:
                rules[rid] = {**rule, "text": new}
        chart.rules = rules
    return problems


def claims_in_line(line: str) -> List[Tuple[str, str]]:
    """``(field, claimed text)`` for the declaration facts a prose line states
    by hand. An omission claim is a default claim (an omitted argument takes
    the default)."""
    out: List[Tuple[str, str]] = []
    for m in DEFAULT_CLAIM_RE.finditer(line):
        out.append(("default", m.group(1)))
    for m in OMIT_CLAIM_RE.finditer(line):
        out.append(("default", m.group(1)))
    for m in SETBY_CLAIM_RE.finditer(line):
        out.append(("set_by", m.group(1)))
    return out


def mentions(line: str, name: str) -> bool:
    """Whether ``line`` names the declaration ``name`` as a whole word."""
    if not name:
        return False
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])",
                     line) is not None


__all__ = ("KINDS", "FIELDS", "NONE_TEXT", "PROSE_LIMITS", "Ref", "RefError",
           "claims_in_line", "decls_at", "mentions", "params_at", "parse",
           "prose_of_chart", "prose_of_node", "render", "render_value",
           "substitute_chart")
