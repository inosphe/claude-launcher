"""The daemon's reading of cflow v2 for its HTTP surfaces (``docs/cflow-v2.md`` 9-10).

Kept apart from ``api.py`` so the handlers there stay one call each, and so
the onboarding path (``onboard.preflight``) and the API decide the same way
which runtime a requested workflow belongs to:

- :func:`startable` -- the v2 half of ``GET /api/cflow/workflows``.
- :func:`choose` -- v1 or v2 for a spawn/start request, and the compiled
  chart when it is v2.
- :func:`chart_view`, :func:`run_detail`, :func:`run_summary`,
  :func:`definition_view` -- what the dashboard draws.

Name collisions: while v1 and v2 run side by side a name may be declared in
both formats. v1 wins unless the request says ``workflow_version: 2`` (or
spells the name ``v2:<name>``); a name declared only in v2 needs neither.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from ..cflow import state as cflow_state
from ..cflow2 import ir, layers
from ..cflow2 import store as store2

#: Carried by every v1 entry of the workflow list and shown beside v1 names.
DEPRECATED_NOTE = (
    "cflow v1 format is deprecated; v2 runs beside it (docs/cflow-v2.md)"
)

#: Where a session may write a v2 workflow for a child (doc section 1).
GENERATED_V2 = Path(store2.BASE_DIR) / "generated"

#: ``v2:<name>`` -- the spelling a picker uses for a v2 entry whose name a v1
#: workflow also declares; the daemon reads it as ``workflow_version: 2``.
V2_PREFIX = "v2:"

JOURNAL_TAIL = 200

_FORMAT_RE = re.compile(r"^cflow\s*:\s*['\"]?2['\"]?\s*(#.*)?$", re.MULTILINE)

#: cwd -> (stamp, entries)
_LISTS: Dict[str, Tuple[tuple, List[dict]]] = {}
#: cwd -> (stamp, rows) for :func:`definitions`
_DEFS: Dict[str, Tuple[tuple, List[dict]]] = {}

log = logging.getLogger(__name__)


class ChoiceError(ValueError):
    """A request naming a v2 workflow that cannot be honoured."""


class InputsInvalid(ChoiceError):
    """``cflow_inputs`` that do not satisfy the chart's ``inputs`` schema;
    ``errors`` maps each input (or unknown key) to why -- the 400 body
    carries it so a form can mark the field."""

    def __init__(self, message: str, errors: Dict[str, str]) -> None:
        super().__init__(message)
        self.errors = dict(errors)


# --------------------------------------------------------------------------- #
# listing
# --------------------------------------------------------------------------- #
def v1_marks(entry: dict) -> dict:
    """The version fields a v1 entry of the workflow list carries."""
    entry["version"] = 1
    entry["deprecated"] = True
    entry["format_deprecated"] = True
    entry["deprecated_note"] = DEPRECATED_NOTE
    return entry


def _stamp(cwd: str) -> tuple:
    out = []
    for _layer, base in layers.search_dirs(cwd):
        try:
            names = sorted(p for p in os.listdir(base) if p.endswith((".yaml", ".yml")))
        except OSError:
            out.append((str(base), None))
            continue
        for name in names:
            path = os.path.join(str(base), name)
            try:
                st = os.stat(path)
            except OSError:
                out.append((path, None))
            else:
                out.append((path, st.st_mtime_ns, st.st_size))
    # a listed row carries the compile error of a ${pack:} reference too
    return tuple(out) + layers.pack_stamp(cwd)


def _entry(item: "layers.Located2", cwd: str) -> Optional[dict]:
    entry: Dict[str, Any] = {
        "name": item.name,
        "path": str(item.path),
        "origin": item.layer,
        "shadowed": [str(p) for p in item.shadows],
        "version": 2,
        "deprecated": False,
    }
    if item.error:
        entry["error"] = item.error
        return entry
    if item.kind in (ir.KIND_PROCEDURE, ir.KIND_LIBRARY):
        return None  # called or included by other definitions, never started on its own
    try:
        chart = layers.load_file(item.path, cwd)
    except Exception as exc:  # noqa: BLE001 - a listing must survive any file
        entry["error"] = str(exc) or type(exc).__name__
        return entry
    meta = chart.meta or {}
    entry.update(
        description=chart.description,
        kind=chart.kind,
        steps=len(chart.tasks()),
        delegations=len(chart.delegation_points()),
        default_role=meta.get("default_role"),
        default_child_cflow=meta.get("default_child_cflow"),
        priority=meta.get("priority") or 0,
        filter_roles=meta.get("filter_roles"),
        recur=False,
        # the start form draws its fields from this (docs/cflow-v2.md 2.6)
        inputs=_inputs_view(chart),
        input_constraints=_constraints_view(chart),
    )
    return entry


def startable(cwd: str) -> List[dict]:
    """The v2 workflows startable in ``cwd`` (procedures left out), cached
    against every file in the three v2 layer directories -- an ``include`` is
    resolved by name from the same directories, so that set covers it."""
    return _with_drift(_listed(cwd), cwd)


def _listed(cwd: str) -> List[dict]:
    """:func:`startable` without the ``package_drift`` decoration -- the
    cached list itself. Readers that want names or compile errors read this:
    the decoration changes neither, and computing it walks the package
    digests once per entry while the daemon's pinned copy has drifted
    (claunch-0ephi.26: most of a spawn-requests list answer)."""
    stamp = _stamp(cwd)
    hit = _LISTS.get(cwd)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    out = []
    for item in layers.list_definitions(cwd):
        entry = _entry(item, cwd)
        if entry is not None:
            out.append(entry)
    _LISTS[cwd] = (stamp, out)
    return out


def drift_view(name: str, cwd: str) -> Optional[dict]:
    """``{"files", "pinned_at"}`` when the package files behind ``name``
    changed on disk after the daemon pinned them (claunch-nzrdb): the
    daemon still serves its copy, and a picker or the run page says so."""
    if not layers.is_name(str(name or "")):
        return None
    files = layers.drift_of(str(name), cwd)
    if not files:
        return None
    drift = layers.package_drift() or {}
    return {"files": files, "pinned_at": drift.get("pinned_at")}


def _with_drift(entries: List[dict], cwd: str) -> List[dict]:
    """``entries`` with ``package_drift`` (:func:`drift_view`) on each one
    whose package files moved. Outside the list cache, whose stamp covers the
    pinned copy and not the package directory that moves."""
    drift = layers.package_drift()
    if not drift or not (drift["changed"] or drift["removed"]):
        return entries
    out = []
    for entry in entries:
        view = None if entry.get("error") else drift_view(entry["name"], cwd)
        out.append(dict(entry, package_drift=view) if view else entry)
    return out


#: What a run with no measured definition verdict reports. ``state`` is the
#: vocabulary ``runtime.definition_check`` uses; ``unmeasured`` means this
#: daemon start's sweep did not look at this slot (it watches the running,
#: hold and paused sessions only, claunch-f1og0).
DEFINITION_UNMEASURED = "unmeasured"


def definition_update_view(cwd: str, scope: str, state: Optional[dict] = None) -> dict:
    """The run page's and the session header's definition-update fact.

    Three sources, in order: the verdict this daemon start's sweep measured
    (:mod:`..daemon.cflow2_definition`), the one the page's own check wrote,
    and -- when neither exists -- ``unmeasured``. A finished run reports
    ``none``: nothing can be applied to it, so the header shows nothing.

    ``state`` from ``runtime.definition_check`` is what every surface reads:
    ``same`` needs no update, ``differs`` can be applied and keeps the
    callstack, ``mismatch`` names the frames that have no seat, and
    ``unreadable`` means the definition could not be reloaded.
    """
    from . import cflow2_definition
    from ..cflow2 import runtime

    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return {"state": "none"}
        run_state = state if isinstance(state, dict) else st.load_state()
    except Exception as exc:  # noqa: BLE001 - shown, not raised
        return {"state": "unreadable", "reason": str(exc)}
    if run_state.get("status") not in runtime.LIVE_STATUSES:
        return {"state": "none"}
    found = cflow2_definition.verdict(str(st.cwd), st.scope)
    out = dict(found) if found else {"state": DEFINITION_UNMEASURED}
    recorded = run_state.get(runtime.DEFINITION_UPDATE)
    if isinstance(recorded, dict):
        out["last_update"] = recorded
    return out


def v2_names(cwd: str) -> List[str]:
    return [e["name"] for e in _listed(cwd) if not e.get("error")]


def v2_error(name: str, cwd: str) -> Optional[str]:
    """The compile error of the v2 definition ``name`` in ``cwd``, ``None``
    when it compiles or no v2 layer declares it. :func:`v2_names` leaves a
    broken definition out; a refusal that names the workflow quotes this so
    the reason is not lost (claunch-qjgfr: a daemon whose compiler predates
    a definition on disk refused it as "no v2 workflow named ...")."""
    for entry in _listed(cwd):
        if entry["name"] == name and entry.get("error"):
            return str(entry["error"])
    return None


def _broken(name: str, cwd: str, error: str) -> "ChoiceError":
    return ChoiceError(
        f"v2 workflow {name!r} in {cwd or 'the daemon cwd'} does not compile -- {error}"
    )


def v1_names(cwd: str) -> List[str]:
    return [name for name, _ in cflow_state.list_workflows(cwd or None)]


# --------------------------------------------------------------------------- #
# which runtime a request means
# --------------------------------------------------------------------------- #
def declares_v2(path: Path) -> bool:
    """Whether a file's text carries the ``cflow: 2`` format key."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(_FORMAT_RE.search(text))


def _same(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def generated_dirs(cwd: Optional[str], roots: Sequence[Optional[str]] = ()) -> List[Path]:
    out: List[Path] = []
    for base in (cwd, *roots):
        if not base:
            continue
        home = _same(Path(cflow_state.resolve_cwd(base)) / GENERATED_V2)
        if home not in out:
            out.append(home)
    return out


def _requested_version(version: Any) -> Optional[int]:
    if version in (None, ""):
        return None
    try:
        value = int(version)
    except (TypeError, ValueError):
        raise ChoiceError(f"workflow_version must be 1 or 2, not {version!r}") from None
    if value not in (1, 2):
        raise ChoiceError(f"workflow_version must be 1 or 2, not {version!r}")
    return value


def choose(
    workflow: str,
    version: Any = None,
    *,
    cwd: str,
    roots: Sequence[Optional[str]] = (),
) -> Optional[Tuple[str, ir.Chart]]:
    """``(ref, chart)`` when ``workflow`` is a v2 request, ``None`` for v1.

    ``ref`` is what the run records: the name, or the resolved absolute path
    of a generated file. A path is v2 when it sits in a ``.cflow2/generated``
    directory of ``cwd`` or of one of ``roots`` (the spawning session's), or
    when it sits in v1's ``.cflow/generated`` and its text says ``cflow: 2``;
    any other path asked for as v2 is refused, the containment rule v1
    applies to its own generated directory. A name is v2 when only the v2
    layers declare it, or when ``version`` is 2.
    """
    workflow = str(workflow or "").strip()
    want = _requested_version(version)
    if workflow.startswith(V2_PREFIX):
        workflow = workflow[len(V2_PREFIX):]
        if want == 1:
            raise ChoiceError(f"{V2_PREFIX}{workflow} names a v2 workflow; workflow_version is 1")
        want = 2
    if not workflow or want == 1:
        return None
    if workflow.endswith((".yaml", ".yml")):
        path = Path(workflow).expanduser()
        if not path.is_absolute():
            path = Path(cflow_state.resolve_cwd(cwd)) / path
        path = _same(path)
        homes = generated_dirs(cwd, roots)
        if path.parent in homes:
            if not path.is_file():
                raise ChoiceError(f"generated workflow file not found: {path}")
            return str(path), _compile_path(path, cwd)
        v1_home = False
        try:
            cflow_state.generated_workflow(str(path), cwd=cwd or None, roots=tuple(roots))
            v1_home = True
        except Exception:  # noqa: BLE001 - not v1's either: decided below
            v1_home = False
        if v1_home and declares_v2(path):
            return str(path), _compile_path(path, cwd)
        if want == 2 or (path.is_file() and declares_v2(path)):
            raise ChoiceError(
                f"{workflow!r} is outside the generated workflow directory -- a spawn may "
                f"name a v2 workflow file only from "
                f"{', '.join(str(h) for h in homes) or str(GENERATED_V2)}"
            )
        return None
    if want != 2:
        # Nothing in the request asked for v2: whatever goes wrong while the
        # v2 layers are consulted (an unreadable directory, a definition that
        # breaks the compiler) must not refuse a v1 spawn -- the request is
        # read as v1 and the v2 problem is logged.
        broken = None
        try:
            v2 = v2_names(cwd)
            if workflow not in v1_names(cwd):
                if workflow in v2:
                    return workflow, layers.load(workflow, cwd)
                # No v1 definition to fall back to: a v2 one that fails to
                # compile is what the request named, and its error is the answer.
                broken = v2_error(workflow, cwd)
        except Exception as exc:  # noqa: BLE001 - see above
            log.warning("cflow v2: could not decide whether %r is a v2 workflow in %s; "
                        "treating it as v1: %s", workflow, cwd, exc)
        if broken:
            raise _broken(workflow, cwd, broken)
        return None
    v2 = v2_names(cwd)
    if want == 2:
        if workflow not in v2:
            broken = v2_error(workflow, cwd)
            if broken:
                raise _broken(workflow, cwd, broken)
            raise ChoiceError(
                f"no v2 workflow named {workflow!r} in {cwd or 'the daemon cwd'} -- "
                f"available: {', '.join(v2) or '(none)'}"
            )
        return workflow, layers.load(workflow, cwd)
    return None


def _compile_path(path: Path, cwd: str) -> ir.Chart:
    from ..cflow2 import frontend

    try:
        return layers.load_file(path, cwd)
    except (frontend.FrontendError, ir.IRError) as exc:
        raise ChoiceError(f"generated workflow {str(path)!r}: {exc}") from None


def load(ref: str, cwd: str) -> ir.Chart:
    """The chart a :func:`choose` ``ref`` names (the compile cache's copy
    unless a file changed in between)."""
    if ref.endswith((".yaml", ".yml")):
        return _compile_path(Path(ref), cwd)
    return layers.load(ref, cwd)


def warm(
    cwd: str,
    workflow: str = "",
    version: Any = None,
    roots: Sequence[Optional[str]] = (),
) -> None:
    """Compile what a session start in ``cwd`` will read, so the calls the
    start makes on the daemon loop (preflight, ``inherit_workflow``, the run's
    start) find it in the caches. Meant for a worker thread
    (claunch-cb65c.1); every error is left for those calls to report."""
    try:
        startable(cwd)
    except Exception as exc:  # noqa: BLE001 - the real call reports it
        log.debug("v2 warm-up of %s: %s", cwd, exc)
    if not workflow:
        return
    try:
        choose(workflow, version, cwd=cwd, roots=roots)
    except Exception as exc:  # noqa: BLE001 - the real call reports it
        log.debug("v2 warm-up of %r in %s: %s", workflow, cwd, exc)


def check_params(chart: ir.Chart, params: Optional[dict]) -> dict:
    """The run's params as the runtime would take them, or :class:`ChoiceError`."""
    from ..cflow2 import runtime

    try:
        return runtime._validate_params(chart, params)  # noqa: SLF001 - same rule as start
    except runtime.FlowError as exc:
        raise ChoiceError(f"{chart.name}: {exc}") from None


def input_catalog(profile: Optional[str]) -> Any:
    """The catalog the inputs with ``options:`` are checked against
    (``claude_launcher.input_options``, claunch-iq1xc): ``profile`` is the
    profile of the session the run belongs to, ``None`` when not known."""
    from .. import input_options

    return input_options.Catalog(session_profile=profile or None)


def check_inputs(chart: ir.Chart, raw: Any, profile: Optional[str] = None,
                 harness: Optional[str] = None) -> Optional[dict]:
    """The start inputs a request carries (``cflow_inputs``), normalised
    against the chart's ``inputs`` schema (``cflow2/inputs.py``); ``None``
    when the chart declares none and the request sent none. Raises
    :class:`InputsInvalid` with per-field errors. ``profile`` is the run's
    session's (:func:`input_catalog`). ``harness`` is the resolved target
    harness on session creation, for transport-dependent inputs."""
    from ..cflow2 import inputs as inputs_mod

    schema = (chart.meta or {}).get("inputs") or {}
    if raw is not None and not isinstance(raw, dict):
        raise InputsInvalid("cflow_inputs must be an object of name -> value",
                            {"_": "cflow_inputs must be an object"})
    if not schema and not raw:
        return None
    values, errors = inputs_mod.normalize(schema, raw or {},
                                          (chart.meta or {}).get("input_constraints"),
                                          input_catalog(profile))
    if harness is not None:
        from ..harnesses import supports_conversation_fork

        for name, decl in schema.items():
            if (decl.get("precheck") == "fork" and values.get(name) is True
                    and not supports_conversation_fork(harness)):
                errors[name] = (f"{harness or 'unknown harness'} does not support "
                                "conversation fork; use false (inline)")
    if errors:
        raise InputsInvalid(
            f"{chart.name}: invalid inputs: " + "; ".join(f"{k}: {v}" for k, v in errors.items()),
            errors)
    return values


def _start_ready(chart: ir.Chart, inputs: Optional[dict], kwargs: dict) -> tuple:
    """:func:`start_run`'s preparation: the driver from the scope, and the
    start inputs."""
    import inspect

    from ..cflow2 import inputs as inputs_mod, runtime, store as store_mod

    if kwargs.get("driver") is None:
        kwargs["driver"] = runtime.scope_driver(
            store_mod.normalize_scope(kwargs.get("scope") or store_mod.DEFAULT_SCOPE))
    if inputs is not None:
        if "inputs" in inspect.signature(runtime.start).parameters:
            kwargs["inputs"] = inputs
        else:
            chart = inputs_mod.apply(chart, inputs)
    return chart, kwargs


def start_run(chart: ir.Chart, *, inputs: Optional[dict] = None, **kwargs: Any) -> dict:
    """``runtime.start`` with the start inputs folded in. The runtime takes
    ``inputs=`` itself (it calls ``inputs.apply`` before the snapshot); a
    runtime without that keyword gets a chart already applied here.

    The run's driver is the session its scope names unless the caller names
    one. The daemon starts runs for sessions (the run a new session is
    created with, a delegated session's oneshot run), and left to
    ``runtime.default_driver`` that would be whichever session's
    ``CLAUNCH_SESSION`` the daemon's own environment carried -- every such run
    was recorded as driven by the session whose shell had started the daemon,
    and its own session was refused (claunch-2yiij, claunch-2whs1)."""
    from ..cflow2 import runtime

    chart, kwargs = _start_ready(chart, inputs, kwargs)
    return runtime.start(chart, **kwargs)


async def start_run_async(chart: ir.Chart, *, inputs: Optional[dict] = None,
                          **kwargs: Any) -> dict:
    """:func:`start_run` on the daemon's start executor: the whole start --
    the chart snapshot, the run state, the save (an SQLite commit and an
    fsynced checkpoint replace) and what the run queues for after the lock --
    runs off the event loop. Same arguments, same result.

    claunch-5jwx2 moved only the snapshot to a worker; the save stayed on the
    loop and was 16 of the samples in 28 loop stalls of 5 s or more on a
    saturated disk (claunch-lrt95.6). The start holds the slot's flock from
    its first read to the save, so a second start or a report on the same
    scope waits for it on its own thread, and a reader without the lock sees
    only whole files (the run before, or none). The executor is the start's
    own (:func:`pools.cflow2_start`): on the background pool a start waited
    for a worker whenever the clocks' scans held all of them."""
    from . import pools

    return await pools.on(pools.cflow2_start(), start_run, chart, inputs=inputs, **kwargs)


def params_for(chart: ir.Chart, params: Any, context: Optional[str]) -> dict:
    """The params a request carries: its ``workflow_params`` mapping, plus
    ``context`` when the chart declares a param of that name."""
    out = dict(params) if isinstance(params, dict) else {}
    if context and "context" in (chart.params or {}) and "context" not in out:
        out["context"] = context
    return out


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #
def live_run(cwd: str, scope: str) -> Optional[dict]:
    """The state of a live v2 run in (cwd, scope), or ``None``."""
    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return None
        state = st.load_state()
    except Exception:  # noqa: BLE001 - an unreadable slot has no run to show
        return None
    from ..cflow2 import runtime

    return state if state.get("status") in runtime.LIVE_STATUSES else None


def has_run(cwd: str, scope: str) -> bool:
    try:
        return store2.RunStore(cwd, scope).exists()
    except Exception:  # noqa: BLE001
        return False


#: chart.json path -> ((mtime_ns, size, inode), its ``default_child_cflow``).
#: A run's chart is megabytes of JSON and the spawn-requests list reads it for
#: every asker on every poll; the stamp changes whenever the file is rewritten
#: (claunch-0ephi.26).
_CHILD_PAIRS: Dict[str, Tuple[tuple, str]] = {}
_CHILD_PAIRS_MAX = 256


def paired_child(parent_cwd: str, parent: str) -> str:
    """``meta.default_child_cflow`` of the live v2 run ``parent`` drives."""
    if not parent_cwd or live_run(parent_cwd, parent) is None:
        return ""
    try:
        path = store2.RunStore(parent_cwd, parent).chart_path
        st = path.stat()
    except (OSError, ValueError):
        return ""
    key, stamp = str(path), (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _CHILD_PAIRS.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    paired = str(((raw or {}).get("meta") or {}).get("default_child_cflow") or "")
    if len(_CHILD_PAIRS) >= _CHILD_PAIRS_MAX:
        _CHILD_PAIRS.clear()
    _CHILD_PAIRS[key] = (stamp, paired)
    return paired


def node_view(node: ir.Node, prompts: bool = False) -> dict:
    out: Dict[str, Any] = {"id": node.id, "type": node.type}
    if node.parent is not None:
        out["parent"] = node.parent
    if node.label:
        out["label"] = node.label
    if node.get("title"):
        out["title"] = node.get("title")
    if node.executor:
        out["executor"] = list(node.executor)
    if node.get(ir.FORCE_TARGET):
        # the run page offers "move here" on it (docs 2.11)
        out["force_target"] = True
    if node.get("layout"):
        # the step's layout reference (docs 2.12, cflow2/layouts.py)
        out["layout"] = node.get("layout")
    t = node.type
    if t == ir.T_LOOP:
        for key in ("mode", "max", "guard", "items", "parallel"):
            if node.get(key) is not None:
                out[key] = node.get(key)
    elif t == ir.T_CHOOSE:
        out["chooser"] = ir.chooser_name(node)
        out["choosers"] = sorted(ir.chooser_set(node))
        out["options"] = [o.get("name") for o in node.get("options") or []]
    elif t in (ir.T_CONCURRENT, ir.T_GROUP):
        out["settle"] = node.get("settle")
        if t == ir.T_GROUP:
            out["limit"] = node.get("limit")
            out["name"] = node.get("name")
    elif t == ir.T_SCOPE:
        out["proc"] = node.get("proc")
    elif t == ir.T_INVOKE:
        out["procedure"] = node.get("procedure")
        out["mode"] = node.get("mode")
        out["fail"] = node.get("fail")
        if node.get("async"):
            out["async"] = node.get("async")
    elif t == ir.T_AWAIT:
        out["of"] = list(node.get("of") or [])
        out["settle"] = node.get("settle")
    elif t == ir.T_CONTROL:
        out["op"] = node.get("op")
        if node.get("outcome"):
            out["outcome"] = node.get("outcome")
    elif t == ir.T_WAIT:
        out["describe"] = node.get("describe") or node.get("probe") or (
            "checks: " + ", ".join(c.get("id") or "" for c in node.get("checks"))
            if node.get("checks") else None) or (
            f"{node.get('seconds')}s" if node.get("seconds") else None) or (
            # a start input reference, read at the node's entry (claunch-jzqu7.2)
            node.get("seconds_expr"))
        if node.get("seconds_input"):
            out["seconds_input"] = node.get("seconds_input")
    elif t == ir.T_TIMEOUT:
        out["seconds"] = node.get("seconds")
        if node.get("seconds_input"):
            # the number is decided at entry; the chart shows the reference
            out["seconds"] = node.get("seconds_expr")
            out["seconds_input"] = node.get("seconds_input")
    elif t == ir.T_MUTEX:
        out["name"] = node.get("name")
        out["scope"] = node.get("scope")
        out["wait"] = node.get("wait")
    if prompts and t == ir.T_TASK and node.get("prompt"):
        out["prompt"] = node.get("prompt")
    return out


def _child_roles(chart: ir.Chart, node: ir.Node) -> List[Tuple[str, str]]:
    """``(child id, role)`` in display order -- the CLI's tree walk."""
    t = node.type
    out: List[Tuple[str, str]] = []
    if t == ir.T_SEQ:
        out += [(c, "") for c in node.get("children") or []]
    elif t == ir.T_COND:
        out += [(b["child"], f"if {b['guard']}" if b.get("guard") else "else")
                for b in node.get("branches") or []]
    elif t == ir.T_CHOOSE:
        out += [(o["child"], f"option {o['name']}") for o in node.get("options") or []
                if o.get("child")]
    elif t == ir.T_CONCURRENT:
        out += [(c, f"branch {n}") for n, c in (node.get("branches") or {}).items()]
    elif t == ir.T_LOOP:
        out.append((node.get("child"), "do"))
        if node.get("between"):
            out.append((node.get("between"), "between"))
    elif t in (ir.T_TIMEOUT, ir.T_MUTEX):
        out.append((node.get("child"), "do"))
        if node.get("else_child"):
            out.append((node.get("else_child"), "else"))
    elif t == ir.T_TRY:
        out.append((node.get("child"), "try"))
        out += [(c, f"catch {oc}") for oc, c in (node.get("catch") or {}).items()]
        if node.get("finally_child"):
            out.append((node.get("finally_child"), "finally"))
    elif t == ir.T_GROUP:
        out.append((node.get("child"), "do"))
        out.append((node.get("member"), "member"))
    elif t == ir.T_SCOPE:
        out.append((node.get("child"), ""))
    out += [(c, f"on {oc}") for oc, c in (node.on or {}).items()]
    return [(c, r) for c, r in out if c]


def chart_view(chart: ir.Chart, prompts: bool = False) -> dict:
    """The IR as the dashboard draws it: every node's display fields, and
    each node's children in order with the role each plays (``do``,
    ``option x``, ``catch fail``...). Prompts only when asked for."""
    nodes = {}
    for nid, node in chart.nodes.items():
        view = node_view(node, prompts)
        view["children"] = [c for c, _ in _child_roles(chart, node)]
        view["roles"] = [r for _, r in _child_roles(chart, node)]
        nodes[nid] = view
    meta = chart.meta or {}
    return {
        "name": chart.name,
        "kind": chart.kind,
        "description": chart.description,
        "source": chart.source,
        "root": chart.root,
        "meta": dict(meta),
        "params": chart.params,
        "warnings": list(chart.warnings),
        "nodes": nodes,
    }


def fallback_text(ev: dict) -> str:
    """One journal ``fallback``/``delegate_failed`` event as a line."""
    why = ev.get("cause") or ev.get("reason") or ev.get("error") or ""
    route = ev.get("route")
    decision = ev.get("decision")
    text = (f"{decision}: " if decision else "") + str(why)
    if route:
        text += f" (route {route})"
    return text.strip() or str(ev.get("event"))


def _fallbacks(journal: List[dict]) -> Dict[str, List[str]]:
    """Delegation id, instance or node -> the fallback reasons the journal
    recorded (a fallback decided before the delegation existed is keyed by
    the instance it was decided for)."""
    out: Dict[str, List[str]] = {}
    for ev in journal:
        if ev.get("event") not in ("fallback", "delegate_failed"):
            continue
        key = str(ev.get("delegation") or ev.get("instance") or ev.get("node") or "")
        out.setdefault(key, []).append(fallback_text(ev))
    return out


def delegations(state: dict, journal: List[dict]) -> List[dict]:
    reasons = _fallbacks(journal)
    out = []
    for did, rec in (state.get("delegations") or {}).items():
        entry = {k: rec.get(k) for k in ("id", "node", "label", "executor", "status",
                                         "receipt", "started", "finished", "errors")}
        entry["id"] = entry.get("id") or did
        route = rec.get("route")
        entry["route"] = route.get("route") if isinstance(route, dict) else route
        entry["degraded"] = list((route or {}).get("degraded") or []) \
            if isinstance(route, dict) else []
        entry["fallbacks"] = reasons.get(did, []) + reasons.get(str(rec.get("instance") or ""), [])
        out.append(entry)
    return out


def rail_subprocs(state: dict) -> List[dict]:
    """The open dynamic calls of a run, one line each, for the session rail
    and the terminal header: procedure, its pack, the calling task, the mode
    (``inline``/``fork``), the fork's state and session, and the fallback
    cause when a fork went inline.

    An ``invoke`` (docs 2.17.1) adds ``handle`` (async), ``pool_wait`` (it
    waits for a place in the fork pool) and ``preempt`` (it fell back to
    inline after its node was left and runs first). A callee failure an
    invoke passed on as an empty ``ok`` stays listed with ``masked_fail``
    (its outcome and reason) after the call ended (DECISION C)."""
    out = []
    masked = []
    for rec in (state.get("invoke_refusals") or {}).values():
        if isinstance(rec, dict) and isinstance(rec.get("masked_fail"), dict):
            masked.append({"id": rec.get("id"), "procedure": rec.get("procedure"),
                           "label": rec.get("node"), "mode": "inline", "by": "engine",
                           "handle": rec.get("handle"), "status": "refused",
                           "masked_fail": {k: rec["masked_fail"].get(k)
                                           for k in ("outcome", "reason", "at")}})
    for cid, rec in (state.get("calls") or {}).items():
        if isinstance(rec, dict) and rec.get("status") != "running" \
                and isinstance(rec.get("masked_fail"), dict):
            nested = rec.get("nested") if isinstance(rec.get("nested"), dict) else {}
            masked.append({"id": rec.get("id") or cid, "procedure": rec.get("procedure"),
                           "label": rec.get("label") or rec.get("node"),
                           "mode": rec.get("mode") or "inline", "by": rec.get("by"),
                           "handle": rec.get("handle"), "status": rec.get("status"),
                           "scope": nested.get("scope"), "cwd": nested.get("cwd"),
                           "masked_fail": {k: rec["masked_fail"].get(k)
                                           for k in ("outcome", "reason", "at")}})
    for cid, rec in (state.get("calls") or {}).items():
        if not isinstance(rec, dict) or rec.get("status") != "running":
            continue
        fork = rec.get("fork") if isinstance(rec.get("fork"), dict) else {}
        nested = rec.get("nested") if isinstance(rec.get("nested"), dict) else {}
        entry = {"id": rec.get("id") or cid, "procedure": rec.get("procedure"),
                 "pack": rec.get("pack"), "label": rec.get("label"),
                 "mode": rec.get("mode") or "inline", "started": rec.get("started"),
                 "by": rec.get("by") or "agent", "scope": nested.get("scope"),
                 "cwd": nested.get("cwd")}
        if fork:
            entry["fork"] = {k: fork.get(k) for k in ("status", "session") if fork.get(k)}
        if isinstance(rec.get("fallback"), dict):
            entry["fallback"] = {k: rec["fallback"].get(k)
                                 for k in ("cause", "at", "fork_session")
                                 if rec["fallback"].get(k)}
        if rec.get("handle"):
            entry["handle"] = rec["handle"]
        if fork.get("pool_wait"):
            entry["pool_wait"] = fork["pool_wait"]
        if rec.get("preempt"):
            entry["preempt"] = True
        out.append(entry)
    return out + masked


#: How many levels of calls the run page carries the callee reports of
#: (claunch-az237.12): the run's own calls are level 1, a callee's calls
#: level 2, and so on. A call below the limit is listed with
#: ``truncated: true`` and no reports -- its own run page has them.
CALL_REPORT_DEPTH = 3
#: A callee report's ``text``, and its ``value`` serialised as JSON, are cut
#: at this many characters for the run page (``text_truncated`` /
#: ``value_truncated``); the callee's own run page carries them whole.
CALL_REPORT_CHARS = 4000
#: (cwd, scope) -> (stamp, record) for :func:`_callee_record`; bounded.
#: ``run_detail`` runs in ``asyncio.to_thread`` (api.py), so page polls read
#: and fill this from several threads at once: every get, evict and set
#: holds :data:`_CALLEES_LOCK`. The slot is read outside it.
_CALLEES: Dict[Tuple[str, str], Tuple[tuple, dict]] = {}
_CALLEES_MAX = 512
_CALLEES_LOCK = threading.Lock()


def _slot_stamp(st: store2.RunStore) -> tuple:
    """What a callee slot's reading depends on: the size and mtime of every
    file it is read from. An unchanged stamp means the cached reading holds."""
    out = []
    for p in (st.journal_path, st.checkpoint_path,
              Path(str(st.checkpoint_path) + "-wal"), st.state_path):
        try:
            s = p.stat()
            out.append((s.st_mtime_ns, s.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _callee_report(e: dict) -> dict:
    """One ``reported`` event of a callee run, cut for the parent's page."""
    row = {k: e.get(k) for k in ("node", "instance", "outcome", "by", "ts")}
    text = e.get("text") if isinstance(e.get("text"), str) else ""
    if len(text) > CALL_REPORT_CHARS:
        text, row["text_truncated"] = text[:CALL_REPORT_CHARS], True
    row["text"] = text
    value = e.get("value")
    if value is not None:
        try:
            dumped = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            dumped = str(value)
        if len(dumped) > CALL_REPORT_CHARS:
            value, row["value_truncated"] = dumped[:CALL_REPORT_CHARS], True
    row["value"] = value
    return row


def _callee_record(cwd: str, scope: str) -> dict:
    """A callee slot read for its caller's page: ``journal`` (``ok``,
    ``missing`` when the slot has no journal any more, ``unreadable``), its
    ``reports`` oldest first, and its own ``calls`` records. Cached on
    :func:`_slot_stamp`, so a page poll re-reads only a slot that moved."""
    st = store2.RunStore(cwd, scope)
    key, stamp = (str(st.cwd), st.scope), _slot_stamp(st)
    with _CALLEES_LOCK:
        hit = _CALLEES.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    if stamp[0] is None and stamp[1] is None:
        rec: dict = {"journal": "missing", "reports": [], "calls": {}}
    else:
        try:
            events = st.journal()
            state = st.load_state() if st.exists() else {}
            rec = {"journal": "ok",
                   "reports": [_callee_report(e) for e in events
                               if isinstance(e, dict) and e.get("event") == "reported"],
                   "calls": state.get("calls") or {}}
        except (store2.StoreError, OSError, ValueError) as exc:
            log.debug("callee %s|%s unreadable: %s", cwd, scope, exc)
            rec = {"journal": "unreadable", "reports": [], "calls": {}}
    with _CALLEES_LOCK:
        if len(_CALLEES) >= _CALLEES_MAX and key not in _CALLEES:
            _CALLEES.pop(next(iter(_CALLEES)), None)
        _CALLEES[key] = (stamp, rec)
    return rec


def calls(state: dict, *, cwd: Optional[str] = None, depth: int = 1) -> List[dict]:
    """The run's dynamic calls (``flow_call``, docs/cflow-v2.md 2.12): which
    task called which procedure, how it stands, and the callee run's slot
    (its own run page) -- the calling task itself only shows ``calling``.

    With ``cwd`` (the run page, claunch-az237.12) each call also carries the
    callee run's reports (``reports``, ``journal``) and the callee's own
    calls in the same shape, down to :data:`CALL_REPORT_DEPTH` levels."""
    out = []
    for cid, rec in (state.get("calls") or {}).items():
        if not isinstance(rec, dict):
            continue
        nested = rec.get("nested") if isinstance(rec.get("nested"), dict) else {}
        entry = {k: rec.get(k) for k in ("instance", "node", "label", "procedure", "status",
                                         "started", "finished", "outcome", "pack", "by")}
        entry.update({"id": rec.get("id") or cid, "scope": nested.get("scope"),
                      "cwd": nested.get("cwd"), "mode": rec.get("mode") or "inline"})
        if isinstance(rec.get("fork"), dict):
            entry["fork"] = rec["fork"]
        if isinstance(rec.get("fallback"), dict):
            entry["fallback"] = rec["fallback"]
        # an invoke's call (docs 2.17.1): async handle, the await that names
        # it, and a callee failure passed on as an empty ok (DECISION C)
        for k in ("handle", "preempt", "masked_fail", "queue_max"):
            if rec.get(k) is not None and rec.get(k) is not False:
                entry[k] = rec[k]
        if rec.get("handle"):
            entry["async"] = True
        if cwd is not None and entry["scope"]:
            if depth > CALL_REPORT_DEPTH:
                entry["truncated"] = True
            else:
                where = str(entry["cwd"] or cwd)
                callee = _callee_record(where, str(entry["scope"]))
                entry["journal"] = callee["journal"]
                entry["reports"] = callee["reports"]
                entry["calls"] = calls({"calls": callee["calls"]}, cwd=where, depth=depth + 1)
        out.append(entry)
    return out


RUN_HISTORY_LIMIT = 10


def run_history(st: store2.RunStore, state: dict) -> dict:
    """Current run and recent archives; only saved start events imply a cause.

    Round numbers, visits and forced moves cannot establish a new run or a
    reload. Deduplicate by the saved run ID, and expose no task context.
    """
    paths = st.archived()
    selected = paths[-(RUN_HISTORY_LIMIT - 1):]
    records = [(st, state, True)]
    unavailable = 0
    for path in reversed(selected):
        old = store2.RunStore(str(st.cwd), st.scope)
        old.dir = path
        try:
            records.append((old, old.load_state(), False))
        except (store2.StoreError, OSError, ValueError):
            unavailable += 1
    rows = []
    seen = set()
    for source, saved, current in records:
        rid = saved.get("run_id")
        if not rid:
            unavailable += 1
            continue
        if rid in seen:
            continue
        seen.add(rid)
        try:
            events = source.start_events()
        except (store2.StoreError, OSError, ValueError):
            events = []
        start = next((e for e in events if e.get("event") == "started"
                      and e.get("run") == rid), None)
        # The live slot may turn over between the state and event reads.
        # An event log identifying another run cannot supply this run's cause.
        mismatch = start is None and any(e.get("event") == "started" for e in events)
        auto = next((e for e in events if e.get("event") == "round_auto_started"), None) \
            if not mismatch else None
        evidence = auto or start or {}
        rows.append({
            "run": rid, "current": current,
            **{k: saved.get(k) for k in ("workflow", "round", "status", "started", "finished")},
            "transition": {
                "event": evidence.get("event"), "at": evidence.get("ts"),
                "previous": auto.get("previous") if auto else None,
                "reloaded": auto.get("reloaded") if auto and
                isinstance(auto.get("reloaded"), bool) else None,
            },
        })
    return {"runs": rows, "limit": RUN_HISTORY_LIMIT,
            "truncated": len(paths) > len(selected), "unavailable": unavailable}


def run_detail(cwd: str, scope: str, prompts: bool = False,
               profile: Optional[str] = None) -> dict:
    """``GET /api/cflow2/run``: the run, its chart, the journal tail and the
    delegation rows. ``profile`` is the run's session's (the input editors'
    lists, :func:`input_catalog`)."""
    from ..cflow2 import runtime
    from . import cflow2_metrics

    st = store2.RunStore(cwd, scope)
    if not st.exists():
        return {"cwd": str(st.cwd), "scope": st.scope, "status": "idle", "run": None}
    payload = runtime.status(cwd=str(st.cwd), scope=st.scope, tick=False)
    state = st.load_state()
    chart = st.load_chart()
    journal = st.journal_tail(JOURNAL_TAIL)
    inst = state.get("inst") or {}
    return {
        "cwd": str(st.cwd),
        "scope": st.scope,
        "session": slot_session(st.scope),
        "status": state.get("status"),
        "run": payload,
        "chart": chart_view(chart, prompts),
        # The start inputs' declarations: the run page offers a person an
        # editor for each one whose set_by names user (claunch-umq1f).
        "input_decls": _inputs_view(chart),
        # What the editors of inputs with options: offer now (claunch-iq1xc).
        "input_options": _run_input_options(chart, state, profile),
        "history": run_history(st, state),
        # The package files behind this workflow changed on disk after the
        # daemon pinned them; the daemon keeps serving its copy (claunch-nzrdb).
        "package_drift": drift_view(str(state.get("workflow") or ""), str(st.cwd)),
        # The definition itself moved on and this live run can -- or cannot --
        # take it while keeping its callstack (claunch-f1og0). The sweep's
        # verdict when it has one, and the run's own answer otherwise.
        "definition_update": definition_update_view(str(st.cwd), st.scope, state),
        "throughput": cflow2_metrics.observations(st),
        # Which nodes have a live instance (the active configuration and its
        # ancestors), and which of those wait on the outside.
        "instances": [
            {"instance": iid, "node": rec.get("node"), "await": rec.get("await"),
             "parent": rec.get("parent"), "role": rec.get("role"),
             "frame": _plain(rec.get("frame") or {}),
             "returns": runtime.returns_of(chart.node(rec["node"])),
             "can_step_out": rec.get("parent") is not None and chart.node(rec["node"]).type
             not in (ir.T_TASK, ir.T_WAIT, ir.T_CONTROL, ir.T_INVOKE, ir.T_AWAIT)}
            for iid, rec in sorted(inst.items())
        ],
        "visits": state.get("visits") or {},
        "journal": journal,
        "delegations": delegations(state, journal),
        # each call with the callee run's reports, for the Reports cards
        # (claunch-az237.12)
        "calls": calls(state, cwd=str(st.cwd)),
    }


#: What a node of each type does when the run enters it -- the run page's
#: node pane says it next to the node's own fields (docs/cflow-v2.md 2.3).
NODE_HOW = {
    ir.T_TASK: "A unit of work. The driving agent reads the prompt, does it and reports "
               "an outcome its 'returns' declares (flow_report); a non-ok outcome stops "
               "the enclosing seq and goes to the nearest try/catch that names it. "
               "'verify' runs on the engine when the agent reports; 'ask' routes a question "
               "or approval to someone else before the task counts as done.",
    ir.T_SEQ: "Runs its children one after another. A child's non-ok outcome ends the "
              "sequence with that outcome.",
    ir.T_COND: "Takes the first branch whose guard is true (else the 'else' branch). The "
               "engine decides from run data; nobody is asked.",
    ir.T_CHOOSE: "An open decision. The chooser (agent or user) picks one option; an "
                 "option's guard decides whether it is offered now.",
    ir.T_LOOP: "Repeats its body while the guard holds (or over a list), up to 'max'. "
               "Reaching max asks a person to extend or stop the loop.",
    ir.T_CONCURRENT: "Runs its branches concurrently; 'settle' says when the whole is done "
              "(all, any, ...).",
    ir.T_TIMEOUT: "Runs its body with a deadline; when it passes, the body is cancelled "
                  "and the node ends 'timeout'.",
    ir.T_MUTEX: "A critical section: the body runs while this block holds the named key "
                "of the machine's resource table (one holder, waiters in arrival order). "
                "Past 'wait' seconds in the queue -- or when waiting would close a cycle of "
                "locks -- 'else' runs, or the node ends 'lock_timeout'; a key an enclosing "
                "block of the same run holds ends it 'lock_reentry'.",
    ir.T_TRY: "Runs its body; an outcome named under 'catch' runs that handler instead "
              "of ending the run, 'finally' runs either way.",
    ir.T_WAIT: "Waits on the outside: a probe command, checks or a pause. The daemon's "
               "clock re-checks it and wakes the session when it passes.",
    ir.T_GROUP: "A slot for members forked at run time (flow_fork); it ends when its "
                "members settle.",
    ir.T_CONTROL: "Ends the enclosing procedure, loop iteration or run with the given "
                  "outcome (return / continue / break).",
    ir.T_SCOPE: "Calls a procedure: its body runs here with the given params, and its "
                "outcome is this node's.",
    ir.T_INVOKE: "The engine calls a procedure as a run of its own, in a quick-fork of the "
                 "driver when the procedure is forkable (else inline). Without 'async' the "
                 "node waits for the result; with 'async' the block goes on and an 'await' "
                 "takes the result. 'fail: value' passes a callee failure on as ok "
                 "{ok: false, reason}, shown on the session rail.",
    ir.T_AWAIT: "Waits for the named 'invoke async' handles of its block; 'settle' says "
                "when it is done, like a concurrent block. Handles left open are cancelled.",
}


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def node_detail(cwd: str, scope: str, node_id: str) -> Optional[dict]:
    """``GET /api/cflow2/node``: one node of a run's chart in full -- every
    field the definition gave it (the task's prompt, done_when, returns,
    rules, verify, ask; a choice's options and guards), what its type does,
    its children with their roles, its live instances, visits, last result
    and its journal lines in the tail. ``None`` when the run or node is not
    there."""
    st = store2.RunStore(cwd, scope)
    if not st.exists():
        return None
    chart = st.load_chart()
    node = chart.nodes.get(node_id)
    if node is None:
        return None
    state = st.load_state()
    key = node.label or node.id
    fields = node.to_dict()
    for k in ("id", "type", "parent", "children", "child", "branches"):
        fields.pop(k, None)
    if fields.get("rules"):
        # a rule is named on the node and written once on the chart
        # a conditional rule (docs 2.5 when) carries its condition, so the
        # definition view says when it applies (claunch-cetzf.1)
        fields["rules"] = [{"id": rid, "text": (chart.rules.get(rid) or {}).get("text"),
                            **({"when": chart.rules[rid]["when"]}
                               if (chart.rules.get(rid) or {}).get("when") is not None else {})}
                           for rid in fields["rules"]]
    kids = []
    for cid, role in _child_roles(chart, node):
        c = chart.nodes.get(cid)
        if c is not None:
            kids.append({"id": cid, "role": role, "type": c.type,
                         "label": c.label or "", "title": c.get("title") or ""})
    inst = state.get("inst") or {}
    return {
        "node": node_view(node, True),
        "how": NODE_HOW.get(node.type, ""),
        "fields": _plain(fields),
        "children": kids,
        "instances": [{"instance": iid, "await": rec.get("await"), "frame": _plain(rec.get("frame"))}
                      for iid, rec in sorted(inst.items()) if rec.get("node") == node.id],
        "visits": int((state.get("visits") or {}).get(key) or 0),
        "result": _plain((state.get("result") or {}).get(key)),
        "journal": [e for e in st.journal_tail(JOURNAL_TAIL) if e.get("node") == node.id],
    }


def run_summary(cwd: str, scope: str) -> Optional[dict]:
    """One line's worth of a v2 run in (cwd, scope), or ``None`` without one."""
    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return None
        state = st.load_state()
        chart = st.load_chart()
    except Exception as exc:  # noqa: BLE001 - shown, not raised
        return {"cwd": cwd, "scope": scope, "status": "error", "error": str(exc), "version": 2}
    labels = []
    for iid in state.get("active") or []:
        rec = (state.get("inst") or {}).get(iid) or {}
        try:
            node = chart.node(rec.get("node"))
        except Exception:  # noqa: BLE001
            continue
        labels.append(node.get("title") or node.label or node.id)
    return {
        "version": 2,
        "cwd": str(st.cwd),
        "scope": st.scope,
        "session": slot_session(st.scope),
        "run": state.get("run_id"),
        "workflow": state.get("workflow"),
        "status": state.get("status"),
        "reason": state.get("reason"),
        "started": state.get("started"),
        "updated": state.get("updated"),
        "current": labels,
        "delegations": sum(1 for d in (state.get("delegations") or {}).values()
                           if d.get("status") in ("pending", "queued", "running")),
        # an open call's status is runtime.CALL_OPEN ("running")
        "calls": sum(1 for c in (state.get("calls") or {}).values()
                     if isinstance(c, dict) and c.get("status") == "running"),
    }


def slot_session(scope: str) -> str:
    """The session of this daemon a slot's page links to: its driver's name
    without ``@<daemon>`` (``s15`` for ``s15@main+stack``); "" for another
    daemon's slot or ``default``, whose session is not here to attach."""
    if store2.main_scope(scope) == store2.DEFAULT_SCOPE:
        return ""
    return store2.session_of(scope) if store2.is_own(scope) else ""


def list_runs(cwds: Sequence[str]) -> List[dict]:
    out = []
    seen = set()
    for cwd in cwds:
        if not cwd:
            continue
        try:
            resolved = str(store2.resolve_cwd(cwd))
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        for scope in store2.list_scopes(resolved):
            entry = run_summary(resolved, scope)
            if entry is not None:
                out.append(entry)
    return out


def _owed_by_person(state: dict, chart, inst: Optional[dict] = None) -> tuple:
    """What only a person releases on this run, as ``(owed, optional)``.

    ``owed`` is the blocking list: an open choice whose chooser is ``user``,
    an ask that fell to a human (or a halt), the driver's pending move
    request, and a wait on the plan-waiting gate -- the run is stopped there
    until the user decides in the plan panel (claunch-rzepk). ``optional``
    is its other half (claunch-hbmhk): user choices the run is NOT stopped
    on, because the region around them settles without their branch.

    An ask routed to the driver's parent is owed too (claunch-rbn72). The
    parent answers it from its own turn, but the delegation adds a hand and
    takes none away -- and while a routed ask is ``resolution: asked`` the
    run is not ``waiting_approval`` and no other branch below would list it,
    so leaving it out made the question invisible to the person for as long
    as the parent took (or for ever, with no timeout). It reads
    ``runtime.parent_asked`` for the same fact ``flow_gates`` does.

    One reader besides the rail row: the reminder clock holds a session's
    repeating sources while its run waits on a person (claunch-7s4sr), and
    it has to ask the same question the rail answers as ``blocking``.
    """
    from ..cflow2 import runtime

    inst = state.get("inst") or {} if inst is None else inst
    owed: List[str] = []
    optional: List[str] = []
    for iid, rec in sorted(inst.items()):
        if rec.get("await") != runtime.AW_CHOOSE:
            continue
        try:
            node = chart.node(rec.get("node"))
        except Exception:  # noqa: BLE001
            continue
        if ir.CHOOSER_USER in ir.chooser_set(node):
            label = node.get("title") or node.label or node.id
            if runtime.optional_choice(inst, chart, iid):
                optional.append(f"optional: {label}")
            else:
                owed.append(f"choose: {label}")
    status = state.get("status")
    if status == runtime.ST_WAITING:
        for a in state.get("approvals") or []:
            kind = a.get("kind")
            if kind == "ask" and a.get("resolution") != runtime.RES_HUMAN:
                continue
            if kind == runtime.HOLD_HALT:
                owed.append(f"halted: {a.get('monitor')}")
            else:
                owed.append(f"{kind}: {a.get('label') or a.get('node') or a.get('instance')}")
    # An ask the driver's parent is holding (claunch-rbn72): the run is not
    # waiting_approval on it, so nothing above lists it, and the parent's
    # answer is not the person's only door -- theirs stays open.
    held_by_parent = set(runtime.parent_asked(state))
    for aid in sorted(held_by_parent):
        rec = (state.get("asks") or {}).get(aid) or {}
        owed.append(f"ask: {rec.get('label') or rec.get('node') or aid}")
    move = runtime.pending_move(state)
    if move is not None:
        # The driver asked a person to move the run (flow_request_move): the
        # driver is held until somebody answers, whatever the status says.
        what = "report" if move.get("kind") == runtime.MOVE_KIND_REPORT else "move"
        owed.append(f"{what}: {move.get('title') or move.get('label') or move.get('node')}")
    for iid, rec in sorted(inst.items()):
        if rec.get("await") != runtime.AW_WAIT:
            continue
        try:
            node = chart.node(rec.get("node"))
        except Exception:  # noqa: BLE001
            continue
        if _is_plan_wait(node):
            # The run is stopped until the person decides in the plan panel
            # (claunch-rzepk). Nobody else releases it, so it is owed, and
            # owed is what makes the rail row raise a card at all.
            owed.append(f"plan: {node.id}")
    return owed, optional


def waits_on_person(cwd: str, scope: str) -> bool:
    """Whether the v2 run in ``(cwd, scope)`` is stopped on a person's gate.

    The rail's ``blocking`` fact, read without the rail's answers: an open
    user choice, an ask that fell to a human, a halt, the driver's move
    request, or a wait on the plan-waiting gate. Anything unreadable answers
    False -- a run whose state cannot be read has not shown that a person
    owes it anything, and holding a session's reminders for that would
    silence it for the wrong reason.
    """
    from ..cflow2 import store as store2

    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return False
        state = st.load_state()
        chart = st.load_chart()
    except Exception:  # noqa: BLE001 - unreadable is not a gate
        log.debug("cflow2 gate check skipped %s/%s", scope, cwd, exc_info=True)
        return False
    owed, _optional = _owed_by_person(state, chart)
    return bool(owed)


def rail_entry(cwd: str, scope: str) -> Optional[dict]:
    """The session rail's line for the v2 run a session drives: the run in
    the session's own directory under the session's own name, or ``None``.

    Kept apart from :func:`run_summary` (the Flows list) and from the v1
    badge: the rail asks a narrower question -- does this run want the
    person reading the rail -- and answers it with ``gated`` and ``owed``.
    ``owed`` names what only a person releases: the holds that put the run
    in ``waiting_approval`` (a loop or visit limit, a halt, an ask that fell
    to a human), every open choice whose chooser is ``user``, and a wait on
    the plan-waiting gate -- the round is stopped there until the user
    decides in the plan panel (claunch-rzepk).

    ``optional`` is the other half (claunch-hbmhk): open user choices the
    run is NOT stopped on -- a branch of a ``settle: race``/``any`` region,
    which the engine cancels when a sibling finishes
    (``runtime.optional_choice``). They belong to the person all the same
    (``gated``) and keep their cards, but a row is amber (``blocking``)
    only for the ones that hold the run, and the chip says which is which:
    a stopping gate must not read the same as a door nobody has to take.
    ``owed`` therefore stays the blocking list alone.

    ``started``/``updated``/``entered_at`` are the run's own clocks
    (claunch-c2emv): the dashboard's Chart page reads them to tell a run that
    is still moving from one that has sat in the same task, which ``current``
    alone cannot show -- the same title reads the same at one minute and at
    one hour."""
    from ..cflow2 import runtime

    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return None
        state = st.load_state()
        chart = st.load_chart()
    except Exception as exc:  # noqa: BLE001 - shown, not raised
        return {"cwd": cwd, "scope": scope, "status": "error", "error": str(exc),
                "workflow": None, "current": [], "owed": [], "optional": [],
                "gated": False, "blocking": False,
                "answers": [], "urgent_asks": [], "subprocs": [],
                "definition_update": {"state": "unreadable", "reason": str(exc)},
                "started": None, "updated": None,
                "entered_at": None, "round": None, "round_now": None}
    inst = state.get("inst") or {}
    current = []
    # The oldest active instance: how long the run has been in the tasks it
    # is in now. A run that advances replaces this instance, so the stamp
    # moves with it.
    entered_at = None
    for iid in state.get("active") or []:
        rec = inst.get(iid) or {}
        at = rec.get("entered_at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            entered_at = at if entered_at is None else min(entered_at, at)
        try:
            node = chart.node(rec.get("node"))
        except Exception:  # noqa: BLE001
            continue
        current.append(node.get("title") or node.label or node.id)
    owed, optional = _owed_by_person(state, chart, inst)
    status = state.get("status")
    answers = _rail_answers(str(st.cwd), st.scope, state) if (owed or optional) else []
    from .landing_wait import loop_limit_landing, worker_route
    landing_route = worker_route(state, chart)
    if landing_route is not None and any(a.get("kind") == runtime.HOLD_LOOP for a in answers):
        # The queued path's one human signal is this card (claunch-az237.16
        # DECISION A): it names who holds the request and where it stands
        # (claunch-az237.16.1). Read only when a loop limit is owed.
        try:
            hint = loop_limit_landing(landing_route)
        except Exception:  # noqa: BLE001 - the card still stands without it
            log.debug("loop-limit landing hint of %s failed", st.scope, exc_info=True)
            hint = None
        if hint is not None:
            for a in answers:
                if a.get("kind") == runtime.HOLD_LOOP:
                    a["landing"] = hint
    landing_q = _rail_landing_queue(state, chart)
    return {
        "cwd": str(st.cwd),
        "scope": st.scope,
        "run": state.get("run_id"),
        # the run's number among its slot's runs, any workflow (claunch-m2fcu)
        "session_run": (None if state.get("parent")
                        else state.get(runtime.SESSION_RUN_KEY) or runtime.session_run_number(st)),
        **({"_landing_route": landing_route} if landing_route is not None else {}),
        "workflow": state.get("workflow"),
        "status": status,
        "reason": state.get("reason"),
        "round": state.get("round"),
        # The round a person should read: ``round`` above is the slot's run
        # round and stays 1 for a workflow that loops its rounds inside one
        # run (improv-worker-v2), so the rail says the loop iteration instead
        # and the pages fall back to ``round`` when this is absent.
        "round_now": runtime.current_round(state, chart),
        # The run's clocks: when it started, when it last moved (any write to
        # the state moves this), and when the oldest task it is in now was
        # entered (epoch seconds, the stamp the state carries per instance).
        "started": state.get("started"),
        "updated": state.get("updated"),
        "entered_at": entered_at,
        "current": current,
        "owed": owed,
        "optional": optional,
        # ``gated`` is what raises the card, so it counts the optional doors
        # too: the person can still answer them, and the card is where that
        # answer lives (claunch-hbmhk). ``blocking`` is the narrower fact --
        # is the run actually stopped on this row -- and it alone paints the
        # row amber.
        "gated": bool(owed or optional),
        "blocking": bool(owed),
        "answers": answers,
        "urgent_asks": _rail_urgent(state),
        # The sub procedure calls open on this run (docs 2.12.2,
        # claunch-8t5r0.3): the session card and the session header show
        # which procedure runs, inline or in a fork, and a fork that fell
        # back to inline -- the same record the notification event reports.
        "subprocs": rail_subprocs(state),
        # The start inputs the run was launched with (runtime.status carries
        # the same under "inputs"). "Spawn same setup" seeds a child's spawn
        # form from this row, so the workflow's variables come over with it.
        "inputs": (state.get("data") or {}).get("inputs"),
        # Whether the definition this run started from has moved on, and
        # whether the live callstack can take it (claunch-f1og0). The session
        # header raises its update control from this field alone; it is the
        # sweep's verdict, so a run the sweep did not measure reads
        # ``unmeasured`` and shows nothing.
        "definition_update": definition_update_view(str(st.cwd), st.scope, state),
        # The landing request queue a LEADER's run holds (claunch-h1gi4.3):
        # the `landing` collection's counts by status, its oldest wait and the
        # rows so the header line and its tooltip can say what is waiting.
        # Absent for a run that declares no such collection -- a worker's --
        # so the header line simply has nothing to show there. It rides the
        # rail because that is the one request the dashboard already makes
        # for every live session; a field of its own would be a second poll
        # for the same files.
        **({"landing_queue": landing_q} if landing_q is not None else {}),
    }


#: The landing statuses a leader's queue moves through, in the order the
#: header line draws them: the ones that want the leader first.
_LANDING_STATUSES = ("requested", "waiting", "deferred", "rejected", "landed")


def _rail_landing_queue(state: dict, chart: Any) -> Optional[dict]:
    """The run's ``landing`` collection as the header line needs it, or None.

    ``{"count", "statuses": {status: n}, "oldest_at", "items": [...]}``.
    ``count`` and ``statuses`` are the whole queue, so a leader can read the
    size of what it owes without opening the Flows page; ``oldest_at`` is the
    earliest ``at`` stamp among the UNsettled rows -- the age of the request
    that has waited longest, not of one already landed or rejected. ``items``
    carries each record's identifying fields for the tooltip (a line per
    request would be a dozen rows in a header strip).

    The collection's declaration is read from the chart's ``collections``
    meta with no dependency on the runtime module: this is a display read,
    and a run whose landing collection has a different item shape (none does
    today) still yields the counts, only with fewer fields per item.
    """
    specs = (chart.meta or {}).get("collections") or {}
    if "landing" not in specs:
        return None
    spec = specs.get("landing") or {}
    cs = (state.get("collections") or {}).get("landing") or {}
    recs = [r for r in (cs.get("items") or []) if isinstance(r, dict)]
    statuses: Dict[str, int] = {}
    for rec in recs:
        key = str(rec.get("status") or "")
        statuses[key] = statuses.get(key, 0) + 1
    settled = set((spec.get("status") or {}).get("settled") or [])
    oldest = None
    for rec in recs:
        if str(rec.get("status") or "") in settled:
            continue
        at = rec.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0:
            oldest = at if oldest is None else min(oldest, at)
    item_fields = tuple((spec.get("item") or {}).keys()) or ("issue", "branch", "tip", "requested_by")
    items = []
    for rec in recs:
        row = {}
        for field in item_fields:
            if field in rec and rec[field] not in (None, ""):
                row[field] = rec[field]
        if "status" in rec:
            row["status"] = rec["status"]
        if "at" in rec:
            row["at"] = rec["at"]
        items.append(row)
    counts = {s: statuses[s] for s in _LANDING_STATUSES if s in statuses}
    for s in statuses:
        if s not in counts:
            counts[s] = statuses[s]
    return {"count": len(recs), "statuses": counts, "oldest_at": oldest, "items": items}


#: The longest question text a rail answer carries: the terminal strip shows
#: one line of it, and the rail payload is polled for every live session.
RAIL_PROMPT_MAX = 400


#: What a one-line reader takes off a markdown prompt before flattening it:
#: a v2 ask prompt is markdown (``## 일감``, ``- 하나``, ``**굵게**``,
#: `` `경로` ``), and the terminal strip and the operator status line draw
#: that field as plain text, so the markers used to be shown to the reader as
#: characters (claunch-ns4kd.1). Only markers a line can be recognised by are
#: matched, and only at the line start -- ``a_b`` and ``2*3`` are text.
_MD_FENCE = re.compile(r"^\s*(?:```|~~~)")
_MD_RULE = re.compile(r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_MD_QUOTE = re.compile(r"^\s{0,3}>\s?")
_MD_BULLET = re.compile(r"^\s*[-*+]\s+")
#: Up to two digits: a markdown ordered list runs 1., 2., … and a line that
#: opens with four digits and a dot is a date (``2026. 11. 2. 회의``), which
#: is text the reader wants to keep.
_MD_ORDERED = re.compile(r"^\s{0,3}\d{1,2}[.)]\s+")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
#: Three-marker emphasis (``***굵게기울임***``, ``___x___``) before the paired
#: two-marker form: run the two-marker pattern alone first and each side keeps
#: one asterisk (``***x***`` -> ``*x*``).
_MD_STRONG_ITALIC = re.compile(r"\*\*\*(.+?)\*\*\*|___(.+?)___")
_MD_STRONG = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
#: Strikethrough, then subscript. The single-tilde form excludes a second
#: tilde on either side and refuses whitespace, so the ``~`` of a path
#: (``~/.config``) and a lone ``~`` in prose stay as they are.
_MD_STRIKE = re.compile(r"~~(.+?)~~")
_MD_SUBSCRIPT = re.compile(r"(?<!~)~([^~\s]+)~(?!~)")
_MD_CODE = re.compile(r"`+([^`]*)`+")
#: A GFM table is recognised by its delimiter row (``|---|``, ``|---|---|``,
#: ``| :--- | ---: |``), which carries no text and is dropped; a row that opens
#: with a pipe becomes its cells, separated by spaces. A table with no
#: delimiter row still loses its outer pipes — they are table syntax either way.
#: The cell group repeats zero or more times: a one-column table's delimiter
#: row (``|---|``) has a single cell, and requiring a second one left it in the
#: text as ``---`` (claunch-edhbu.1). A bare ``---`` is a rule and is dropped by
#: :data:`_MD_RULE` on its own.
_MD_TABLE_DELIM = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_MD_TABLE_ROW = re.compile(r"^\s*\|")


def _rail_table_row(line: str) -> str:
    """A table row as its cells, joined by single spaces."""
    cells = (cell.strip() for cell in line.strip().strip("|").split("|"))
    return " ".join(cell for cell in cells if cell)


def _rail_strip_markdown(text: Any) -> str:
    """``text`` with its markdown markers taken off, line structure kept.

    The one-line readers (the terminal strip ``#term-cflow`` and the operator
    gate, which re-reads the same field) draw plain text, so the markdown a
    card renders has to become prose before it reaches them. What goes: fence
    and rule lines, heading/quote/list prefixes at the line start, table
    delimiter rows, the pipes of a table row, and the paired inline markers
    (``***``, ``**``, ``__``, ``~~``, ``~``, backticks) with the link and image
    syntax reduced to its text. What stays: the words, and the line breaks —
    :func:`_rail_prompt` does the flattening.
    """
    src = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in src.split("\n"):
        if _MD_FENCE.match(line) or _MD_RULE.match(line) or _MD_TABLE_DELIM.match(line):
            continue
        if _MD_TABLE_ROW.match(line):
            line = _rail_table_row(line)
        line = _MD_HEADING.sub("", line)
        line = _MD_QUOTE.sub("", line)
        line = _MD_BULLET.sub("", line)
        line = _MD_ORDERED.sub("", line)
        lines.append(line)
    out = "\n".join(lines)
    out = _MD_IMAGE.sub(lambda m: m.group(1), out)
    out = _MD_LINK.sub(lambda m: m.group(1), out)
    out = _MD_STRONG_ITALIC.sub(
        lambda m: m.group(1) if m.group(1) is not None else m.group(2), out
    )
    out = _MD_STRONG.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), out)
    out = _MD_STRIKE.sub(lambda m: m.group(1), out)
    out = _MD_SUBSCRIPT.sub(lambda m: m.group(1), out)
    out = _MD_CODE.sub(lambda m: m.group(1), out)
    return out


def _rail_prompt(text: Any) -> str:
    """``text`` as one line a reader can take in: markdown markers off,
    whitespace collapsed, cut at :data:`RAIL_PROMPT_MAX`."""
    flat = " ".join(_rail_strip_markdown(text).split())
    return flat if len(flat) <= RAIL_PROMPT_MAX else flat[:RAIL_PROMPT_MAX - 1] + "…"


#: The same question kept as written, for the dashboard's ask card: a v2 ask
#: prompt is markdown (headings, lists, fenced plans) and the card renders it
#: as markdown, so flattening it to one line was what made a request read as a
#: single wall of prose — and the 400-character cap above cut it mid-word
#: (claunch-ns4kd). Larger than the strip's cap because only a gate that waits
#: on a person carries it, and the strip does not read this field.
RAIL_PROMPT_MD_MAX = 1600


def _rail_markdown(text: Any) -> str:
    """``text`` with its line structure kept, cut at :data:`RAIL_PROMPT_MD_MAX`.

    Line endings are normalised and trailing spaces dropped, but no line is
    joined: the markdown a card draws is the markdown the ask wrote. The cut
    lands mid-line, which the dashboard's renderer takes as an unterminated
    line rather than a broken document — the same way it already draws a
    report whose fence never closes."""
    src = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    src = "\n".join(line.rstrip() for line in src.split("\n")).strip("\n")
    return src if len(src) <= RAIL_PROMPT_MD_MAX else src[:RAIL_PROMPT_MD_MAX - 1] + "…"


def _rail_notice_at(ask: dict, held_by_parent: bool) -> dict:
    """``{"notice_at": <epoch seconds>}`` for an ask whose definition
    declared ``notify_after`` and that the driver's parent still holds, else
    ``{}`` (claunch-az237.9).

    The dashboard's notification channel -- corner card, history row, the
    bell's count -- leaves such an ask out until this moment, so the parent
    gets its turn before the person is called. The rail row, the run page and
    the terminal strip still carry the presses from the start: this delays
    the notice, not the person's door. An ask that already fell to a person
    (``resolution: human``) carries none and is raised at once, as before.
    Read from the run's own stamp (``opened_at``) rather than when a browser
    first saw the row, so a reload or a second browser agrees on the moment."""
    after, opened = ask.get("notify_after"), ask.get("opened_at")
    if not held_by_parent or not after or not isinstance(opened, (int, float)) \
            or isinstance(opened, bool):
        return {}
    try:
        return {"notice_at": float(opened) + float(after)}
    except (TypeError, ValueError):
        return {}


#: How many of a run's urgent asks the rail row lists, newest first.
RAIL_URGENT_MAX = 20


def _rail_urgent(state: dict) -> List[dict]:
    """The run's ``urgent: true`` asks (claunch-x76l8.1), open and settled,
    for the dashboard's notification channel: an open one whose resolution
    is ``human`` is waiting on a person (its card and the bell's count), and
    a settled one tells the history how it ended (``status`` and, when
    answered, ``decision`` and ``by``)."""
    out = []
    for rec in (state.get("asks") or {}).values():
        if not isinstance(rec, dict) or not rec.get("urgent"):
            continue
        answer = rec.get("answer") or {}
        out.append({
            "id": rec.get("id"), "instance": rec.get("instance"),
            "label": rec.get("label") or rec.get("node"),
            "status": rec.get("status"), "resolution": rec.get("resolution"),
            "decision": answer.get("decision"), "by": answer.get("by"),
            "opened": rec.get("opened"), "closed": rec.get("closed"),
        })
    out.sort(key=lambda a: str(a.get("opened") or ""), reverse=True)
    return out[:RAIL_URGENT_MAX]


#: The gate a plan wait polls: ``claunch gate plan-waiting`` answers whether
#: the session's plan still holds an unchosen decision for the user
#: (claunch-rzepk). A run stopped on it waits on the person exactly as a
#: ``user`` choice does, so the rail counts it as owed and raises a card.
#:
#: The predicate lives in :mod:`..cflow2.ir` because the clock reads it too:
#: a decision saved in the pane re-measures that one wait instead of letting
#: it sit out its poll (``cflow2.runtime.wait_tick``'s ``probe_now``,
#: claunch-1uvx5.11). These names stay here for the rail's callers below and
#: for ``tests/test_cflow2_rail.py``; they are the same functions, not copies.
PLAN_WAIT_GATE = ir.PLAN_WAIT_GATE
_probe_words = ir.probe_words
_is_plan_wait = ir.is_plan_wait


#: Which of the two plan gates a plan wait is (claunch-kjh99). The probe's
#: ``--scope`` says what it counts: ``start`` is the work-start gate (the
#: unchosen decisions), anything else -- ``settle``, the probe's default --
#: is the closure gate before settlement (closure items included). The rail
#: used to label both ``plan``, so the strip read ``plan — plan-wait`` while
#: the run stood on ``settle/closure-wait-timed``.
PLAN_GATE_START = "start"
PLAN_GATE_CLOSURE = "closure"

#: The label each gate's answer carries. The start gate keeps ``plan``.
PLAN_GATE_LABELS = {PLAN_GATE_START: "plan", PLAN_GATE_CLOSURE: "closure"}


def _plan_wait_gate(node: Any) -> str:
    """``start`` or ``closure`` for a wait :func:`_is_plan_wait` accepted.

    Read from the probe for the reason ``_is_plan_wait`` reads it: a node id
    belongs to one workflow, the command says what the wait counts."""
    words = _probe_words(node.get("probe") if hasattr(node, "get") else None)
    for i, word in enumerate(words):
        if word == "--scope" and i + 1 < len(words):
            return PLAN_GATE_START if words[i + 1] == "start" else PLAN_GATE_CLOSURE
        if word.startswith("--scope="):
            return (PLAN_GATE_START if word.split("=", 1)[1] == "start"
                    else PLAN_GATE_CLOSURE)
    return PLAN_GATE_CLOSURE


def _parent_how(a: dict, state: dict, scope: str) -> dict:
    """The parent-facing ``how`` of one ask, read from the run's own records
    (claunch-az237.21).

    ``runtime.parent_ask_how`` decides which call the parent's hand actually
    takes -- ``flow_answer`` while the ask is routed to it, ``flow_approve``
    once it fell to a person and the definition names the parent. Carrying it
    on the rail row lets the child-gate block tell the parent's items from the
    person's; without it every ask read "waiting on a person", including the
    ones the parent itself must answer. Empty when the run has no parent or the
    ask has no parent door."""
    from ..cflow2 import runtime

    parent = runtime.driver_parent_of(state) or ""
    if not parent:
        return {}
    # The call the line prints takes the child's *session* as `scope=` (the
    # slot's qualifier is normalized away by every flow_* call, but the line
    # the parent copies should already be the short name).
    scope_name = store2.session_of(scope) or scope
    how = runtime.parent_ask_how(a, parent=parent, scope=scope_name, otherwise="")
    if not how:
        return {}
    allow = [str(x) for x in (a.get("delegate") or {}).get("allow") or []]
    return {"how_parent": how, **({"allow": allow} if allow else {})}


def _rail_answers(cwd: str, scope: str, state: dict) -> List[dict]:
    """What the terminal strip (#term-cflow) needs to answer each thing
    ``owed`` names, in the shape the run page posts: the instance to name,
    the question and the presses. Read from the same ``runtime.status``
    payload the run page draws, filtered to what only a person releases (a
    ``user`` choice, an ask that fell to a human, a loop or visit limit, a
    halt, the driver's move request, a wait on the plan-waiting gate). A halt
    and an acceptance hold carry no press -- the dashboard has
    no endpoint for them -- only the text.

    ``opened_at`` (claunch-l9znm.1) is the epoch second at which the run
    started waiting on a person, and it is what the dashboard's notice counts
    the card's age from: the age is a fact about the request, not about when
    a browser first saw it. The stamp comes from the run's own record
    (``runtime.py``'s ``opened_at`` on an ask, a hold or a move request) and
    is left out for a kind that carries none -- a state written before the
    stamp existed, or a hold this daemon cannot date -- so the dashboard
    falls back to its own first sight rather than showing an invented age."""
    from ..cflow2 import runtime

    try:
        payload = runtime.status(cwd=cwd, scope=scope, tick=False)
    except Exception:  # noqa: BLE001 - the rail line still shows ``owed``
        log.exception("cflow2 rail answers of %s/%s failed", cwd, scope)
        return []
    out: List[dict] = []
    move = runtime.pending_move(state)
    if move is not None:
        # First: while it is pending nothing else moves by the driver's hand.
        report = move.get("kind") == runtime.MOVE_KIND_REPORT
        plan = (payload.get("move_request") or {}).get("plan")
        effect = runtime.move_plan_line(plan) if plan else None
        asks = (f"asks you to report {move.get('label') or move.get('node')} as "
                f"{move.get('outcome')}"
                if report else
                f"asks to move the run to {move.get('label') or move.get('node')}"
                + (f" ({effect})" if effect else ""))
        out.append({
            "kind": "move", "request": move.get("id"), "node": move.get("node"),
            "label": move.get("title") or move.get("label") or move.get("node"),
            "by": move.get("by"), "reason": _rail_prompt(move.get("reason")),
            "from": move.get("from") or [],
            "report": report, "outcome": move.get("outcome"),
            **({"effect": effect} if effect else {}),
            "prompt": _rail_prompt(f"{move.get('by') or 'the driver'} {asks}: "
                                   f"{move.get('reason') or ''}"),
            **_rail_opened(move.get("at")),
        })
    for w in payload.get("waits") or []:
        if not _is_plan_wait(w):
            continue
        # No press: a plan decision is taken in the plan pane (app.js opens
        # it from the card), and the run page has no route for it.
        # ``gate`` tells the two plan gates apart on the strip and the card;
        # ``kind`` stays ``plan-wait`` because that is what every reader of
        # this row keys its behaviour on (claunch-kjh99). ``closes_at`` is the
        # wait's own deadline, present only when it has ``seconds``: the card
        # counts down to it (claunch-kjh99.1).
        gate = _plan_wait_gate(w)
        out.append({
            "kind": "plan-wait", "instance": w.get("instance"),
            "label": PLAN_GATE_LABELS[gate], "gate": gate,
            "prompt": _rail_prompt(
                w.get("describe")
                or "the plan still holds a decision for you -- decide it in the "
                   "plan panel and the round goes on"),
            **(_rail_closes(w.get("due")) if w.get("seconds") else {}),
        })
    for c in payload.get("choices") or []:
        if ir.CHOOSER_USER not in set(c.get("choosers") or [c.get("chooser")]):
            continue
        out.append({
            "kind": "choose", "instance": c.get("instance"),
            "label": c.get("label") or c.get("node"),
            "prompt": _rail_prompt(c.get("prompt")),
            "require_reason": bool(c.get("require_reason")),
            # What the step declared about its own notice (choose.criteria):
            # carried through unchanged, as an ask's is below. A person's
            # choice is a notice too (claunch-o1ubj).
            "criteria": [str(x) for x in (c.get("criteria") or [])],
            # A door the run is not stopped on (claunch-hbmhk): the card says
            # so, and its age reads as how long the door has been open
            # rather than how long the person has held the run.
            "optional": bool(c.get("optional")),
            "options": [{"name": o.get("name"), "description": o.get("description") or "",
                         **runtime.option_view(o)}
                        for o in c.get("options") or []],
            **_rail_opened(c.get("opened_at")),
            **_rail_closes(c.get("closes_at")),
        })
    # An ask a routed group holds for the driver's parent (claunch-rbn72)
    # carries a card too. ``owed`` lists it (``runtime.parent_asked``), so the
    # strip must be able to press it as well; ``held_by_parent`` says on the
    # card that a second hand is on it, so an answer here reads as the person
    # taking it first rather than as the only door.
    held_by_parent = set(runtime.parent_asked(state))
    for a in payload.get("asks") or []:
        asked_by_parent = a.get("resolution") == runtime.RES_ASKED \
            and str(a.get("ask") or "") in held_by_parent
        if a.get("resolution") != runtime.RES_HUMAN and not asked_by_parent:
            continue
        q = a.get("question") or {}
        out.append({
            "kind": "ask", "instance": a.get("instance"), "ask": a.get("ask"),
            "urgent": bool(a.get("urgent")),
            "held_by_parent": asked_by_parent,
            # What the parent may do about this ask, in the call that works for
            # its current state (claunch-az237.21). Empty when the ask has no
            # parent door; the child-gate block reads it to tell the parent's
            # items from the person's instead of calling every ask "a person's".
            **_parent_how(a, state, scope),
            # Not before this moment on the notification channel (claunch-az237.9).
            **_rail_notice_at(a, asked_by_parent),
            # What the step declared about its own notice (ask.criteria):
            # keywords the dashboard shows by, carried through unchanged.
            "criteria": [str(c) for c in (a.get("criteria") or [])],
            "label": a.get("label") or a.get("node"),
            "prompt": _rail_prompt(a.get("question_text") or a.get("prompt")
                                   or a.get("title")),
            # The same question as the ask wrote it, for the card that renders
            # it as markdown — the strip above shows one line (claunch-ns4kd).
            "prompt_md": _rail_markdown(a.get("question_text") or a.get("prompt")
                                        or a.get("title")),
            "require_reason": bool(a.get("require_reason")),
            "options": [{"name": o.get("name"), "description": o.get("description") or "",
                         **runtime.option_view(o)}
                        for o in a.get("options") or []]
            or [{"name": runtime.ASK_APPROVE, "description": "enter the task"},
                {"name": runtime.ASK_DECLINE, "description": "the task finishes declined"}],
            "recommended": q.get("recommended") if isinstance(q, dict) else None,
            **_rail_opened(a.get("opened_at")),
            **_rail_closes(a.get("closes_at")),
        })
    for lim in payload.get("loop_limits") or []:
        out.append({"kind": runtime.HOLD_LOOP, "instance": lim.get("instance"),
                    "label": lim.get("label") or lim.get("node"),
                    "count": lim.get("iterations"), "max": lim.get("max"),
                    # the loop's limit_hold (claunch-1ltj1): the raises its
                    # card offers instead of the ones sized from max, its
                    # release and the deadline the timeout releases at
                    **({"limit_hold": lim["limit_hold"]} if lim.get("limit_hold") else {}),
                    **_rail_opened(lim.get("opened_at"))})
    for lim in payload.get("visit_limits") or []:
        out.append({"kind": runtime.HOLD_VISIT, "instance": lim.get("instance"),
                    "label": lim.get("label") or lim.get("node"),
                    "count": lim.get("visits"), "max": lim.get("max"),
                    # the loop's limit_hold policy (claunch-fb1ej, formerly
                    # visit_hold): its raises, its release and the deadline
                    **({"visit_hold": lim["visit_hold"]} if lim.get("visit_hold") else {}),
                    **_rail_opened(lim.get("opened_at"))})
    if state.get("status") == runtime.ST_WAITING:
        for a in state.get("approvals") or []:
            if a.get("kind") == runtime.HOLD_HALT:
                out.append({"kind": "halt", "label": a.get("monitor"),
                            "prompt": f"halted by monitor {a.get('monitor')} "
                                      "(claunch cflow2 resume)",
                            **_rail_opened(a.get("opened_at"))})
            elif a.get("kind") == runtime.HOLD_ACCEPTANCE:
                out.append({"kind": runtime.HOLD_ACCEPTANCE, "label": "acceptance",
                            "prompt": "the run's acceptance criteria wait on a person",
                            **_rail_opened(a.get("opened_at"))})
    return out


def _rail_opened(value: Any) -> Dict[str, Any]:
    """``{"opened_at": <epoch>}`` when the run stamped when it opened, else
    ``{}``.

    The dashboard counts a gate card's age from this
    (claunch-l9znm.1); a kind the run cannot date leaves the field out and
    the card falls back to the browser's own first sight. ``opened_at`` is
    epoch seconds, so the page never parses an ISO string, and
    ``rail_entry``'s ``now`` lets it correct for a clock that differs from
    the daemon's."""
    at = _epoch(value)
    return {} if at is None else {"opened_at": at}


def _rail_closes(value: Any) -> Dict[str, Any]:
    """``{"closes_at": <epoch>}`` when the gate sits inside a ``timeout``
    window, else ``{}``.

    This is the enclosing ``timeout`` node's deadline, not the gate's own:
    a person's ``choose`` has no clock, and an ask's ``deadline`` is the
    routing group's and is cleared once it falls to a person
    (claunch-pgsuo.1). A run with no enclosing window leaves the key out
    entirely, so an older card reader sees exactly the payload it saw
    before."""
    at = _epoch(value)
    return {} if at is None else {"closes_at": at}


#: ``(cwd, scope) -> (stamp, entry)``. The rail polls every few seconds for
#: every live session, and a run's chart snapshot runs to hundreds of KB, so
#: an entry is recomputed only when its state or chart file changed.
_RAIL: Dict[Tuple[str, str], Tuple[Any, Optional[dict]]] = {}

#: The stamp an archived session's entry is cached under: it was never
#: compared with the gate registry, so it matches no real stamp and a later
#: compared read (a respawn) recomputes it and syncs.
_UNCOMPARED = object()

#: Keys of ``_RAIL`` whose entry is a pointer read (:func:`_rail_pointer`):
#: the state file alone, no chart and no gate registry comparison
#: (claunch-lrt95.14). Only the default rail poll serves such an entry, as the
#: stub it draws for an ended session; every other read treats it as a miss.
_RAIL_LIGHT: set = set()

#: Pointer reads still owed their full entry and registry comparison,
#: ``(cwd, scope) -> session``, oldest first. The default rail poll works them
#: off within :data:`RAIL_UPGRADE_BUDGET_S` per call.
_RAIL_OWED: Dict[Tuple[str, str], str] = {}

#: Thread CPU seconds one rail call spends on owed full entries (at least one
#: entry per call). A full entry costs 13-22 ms of CPU, most of it parsing a
#: chart of 250 KB to 3 MB; 300 of them on the first poll after a restart were
#: 7.3 s of CPU, 67 s of wall time on the loaded machine (claunch-lrt95.14).
RAIL_UPGRADE_BUDGET_S = 0.05

#: What the owed list did since it last filled (claunch-lrt95.14.1.2). After a
#: restart the first default poll owes every ended row's registry comparison
#: (297 in the isolated replay) and works them off over many polls; until a row
#: is worked off, a gate it holds that moved while the daemon was down is not
#: in the registry. ``filled_at`` is when the list went from empty to owing,
#: ``peak`` the most it owed since, ``polls`` the polls that worked it off,
#: ``drained_at`` when it was empty again (``None`` while it still owes),
#: ``added`` the rows owed since it filled. Polls update these without a lock,
#: so under concurrent polls they are approximate (claunch-lrt95.14.1.2.1).
_RAIL_OWED_STATS: Dict[str, Any] = {"filled_at": None, "drained_at": None,
                                    "peak": 0, "polls": 0, "added": 0}


def _owe(key: Tuple[str, str], name: str) -> None:
    """Owe ``key`` its full entry, and count it."""
    if key in _RAIL_OWED:
        return
    stats = _RAIL_OWED_STATS
    if not _RAIL_OWED:
        stats.update(filled_at=time.time(), drained_at=None, peak=0, polls=0,
                     added=0)
    _RAIL_OWED[key] = name
    stats["added"] += 1
    stats["peak"] = max(stats["peak"], len(_RAIL_OWED))


def _note_owed_drained() -> None:
    stats = _RAIL_OWED_STATS
    if _RAIL_OWED or stats["filled_at"] is None or stats["drained_at"] is not None:
        return
    stats["drained_at"] = time.time()
    log.info("rail owed: drained %d row(s) in %d poll(s), %.1f s after it filled",
             stats["peak"], stats["polls"], stats["drained_at"] - stats["filled_at"])


def rail_owed_status() -> Dict[str, Any]:
    """How many ended rows still owe their full entry and registry comparison
    (``owed``), and what the list did since it last filled."""
    return {"owed": len(_RAIL_OWED), **_RAIL_OWED_STATS}


def _rail_stamp(cwd: str, scope: str) -> Any:
    st = store2.RunStore(cwd, scope)
    out = []
    for path in (st.state_path, st.chart_path, st.checkpoint_path):
        try:
            info = path.stat()
        except OSError:
            out.append(None)
            continue
        out.append((info.st_mtime_ns, info.st_size))
    return tuple(out)


def rail_entries(sessions: Sequence[Tuple[str, str]], *, registry: Any = None,
                 force: bool = False, now: Optional[float] = None,
                 settled: Sequence[Tuple[str, str]] = (),
                 filed: Sequence[Tuple[str, str]] = (),
                 pointers: Sequence[Tuple[str, str]] = ()) -> Dict[str, dict]:
    """``GET /api/cflow2/rail``: ``{session: rail_entry}`` for each
    ``(session, cwd)`` that drives a v2 run; sessions without one are left
    out.

    With a ``registry`` (:class:`.gate_registry.GateRegistry`) every entry
    recomputed here -- its slot's files changed, or ``force`` -- is compared
    with the session's recorded gates (claunch-6vq2m.1): the registry hears of
    a gate opening or closing exactly when the run's files say so, and an
    unchanged slot costs three ``stat`` calls and no write. A slot whose
    state file is gone closes the session's gates as ``run ended``. Without
    one, the daemon's installed registry (:func:`.gate_registry.active`).

    ``settled`` are ``(session, cwd)`` of ended sessions that hold no open
    gate (claunch-6vq2m.1): their line is still shown (the session list's
    badge, "Spawn same setup", the chart page), but nobody drives their run,
    so an entry read once is served from the cache without a ``stat`` on
    later polls, and its ``answers`` are emptied -- what such a run still
    owes raised no gate in the registry, so it raises no card either.

    ``filed`` are ``(session, cwd)`` of archived sessions: served the same way
    (read once, ``answers`` emptied), but never compared with the registry --
    their gates were closed when they were filed away, and reading their run
    must not open them again. Their cache entry is marked uncompared, so a
    respawn's first read recomputes it and the registry opens what the run
    still owes.

    ``pointers`` are ``(session, cwd)`` of ended sessions whose row the caller
    answers as a stub (the default rail poll's ``_rail_exited_stub``:
    scope, status, lifecycle). They are read like ``sessions`` -- a stamp
    each, recomputed and compared when their files change -- except the
    first read in this process: that one reads the state file alone
    (:func:`_rail_pointer`) and leaves the full entry and its registry
    comparison owed (claunch-lrt95.14). A full entry parses the run's chart
    (250 KB to 3 MB, a different one for nearly every run), and the 300 ended
    sessions the poll carries after a restart cost 7.3 s of CPU -- 67 s on the
    loaded machine -- in one request, for four fields each. The owed entries
    are worked off by later calls that pass ``pointers``, within
    :data:`RAIL_UPGRADE_BUDGET_S` each, so the comparison a first read did
    before still happens, a few polls later. Any other read of such a
    session (``sessions``, ``settled``, ``filed``, the clock's comparison)
    finds no usable entry and computes the full one."""
    from . import gate_registry

    if registry is None:
        registry = gate_registry.active()
    out: Dict[str, dict] = {}

    def full(name: str, cwd: str, key: Tuple[str, str], stamp: Any) -> Optional[dict]:
        entry = rail_entry(cwd, name)
        _RAIL[key] = (stamp, entry)
        _RAIL_LIGHT.discard(key)
        _RAIL_OWED.pop(key, None)
        if registry is not None:
            try:
                registry.sync(name, cwd, name, entry, now=now)
            except Exception:  # noqa: BLE001 - the rail still answers
                log.exception("gate registry sync of %s/%s failed", cwd, name)
                # Read again next time: the comparison is owed.
                _RAIL.pop(key, None)
        return entry

    stamps: Dict[Tuple[str, str], Any] = {}
    marked = [(name, cwd, False) for name, cwd in sessions]
    marked += [(name, cwd, True) for name, cwd in pointers]
    for name, cwd, pointer in marked:
        if not name or not cwd:
            continue
        key = (cwd, name)
        try:
            stamp = _rail_stamp(cwd, name)
        except (OSError, ValueError):
            continue
        stamps[key] = stamp
        hit = _RAIL.get(key)
        if stamp[0] is None:
            _RAIL.pop(key, None)
            _RAIL_LIGHT.discard(key)
            _RAIL_OWED.pop(key, None)
            if registry is not None and (hit is not None or force):
                try:
                    registry.sync(name, cwd, name, None, now=now)
                except Exception:  # noqa: BLE001 - the rail still answers
                    log.exception("gate registry sync of %s/%s failed", cwd, name)
            continue
        light = key in _RAIL_LIGHT
        if hit is not None and hit[0] == stamp and not force and (pointer or not light):
            entry = hit[1]
        elif pointer and not force and hit is None:
            # Never read in this process: the stub needs the state file
            # alone. The full entry and its registry comparison are owed,
            # worked off below. A pointer whose run moved since (a gate
            # answered from the web) falls to the full read below, so the
            # registry sees the change on this poll -- that row only.
            entry = _rail_pointer(cwd, name)
            if entry is None:
                entry = full(name, cwd, key, stamp)
            else:
                _RAIL[key] = (stamp, entry)
                _RAIL_LIGHT.add(key)
                _owe(key, name)
        else:
            entry = full(name, cwd, key, stamp)
        if entry is not None:
            _merge_rail_row(out, name, entry)
    if pointers:
        _work_off_owed(full, stamps)
    once = [(name, cwd, True) for name, cwd in settled]
    once += [(name, cwd, False) for name, cwd in filed]
    for name, cwd, compare in once:
        if not name or not cwd:
            continue
        key = (cwd, name)
        hit = _RAIL.get(key)
        if key in _RAIL_LIGHT:
            hit = None  # a pointer read holds none of the row's body
        if hit is None or (compare and hit[0] is _UNCOMPARED):
            try:
                stamp = _rail_stamp(cwd, name)
            except (OSError, ValueError):
                continue
            hit = (stamp, rail_entry(cwd, name) if stamp[0] is not None else None)
            _RAIL[key] = hit if compare else (_UNCOMPARED, hit[1])
            _RAIL_LIGHT.discard(key)
            _RAIL_OWED.pop(key, None)
            if compare and registry is not None and hit[1] is not None:
                # Read for the first time in this process: a gate it still
                # owes is recorded (and the next poll reads it as held).
                try:
                    registry.sync(name, cwd, name, hit[1], now=now)
                except Exception:  # noqa: BLE001 - the rail still answers
                    log.exception("gate registry sync of %s/%s failed", cwd, name)
        if hit[1] is not None:
            row = dict(hit[1])
            row["answers"] = []
            out[name] = row
    from .landing_wait import enrich
    enrich(out, now)
    return out


def _merge_rail_row(out: Dict[str, dict], name: str, entry: Dict[str, Any]) -> None:
    """Add one slot's entry to ``name``'s rail row (claunch-gwxi6).

    The rail is keyed by session, and a session may drive more than one run
    slot when a start happened in another directory (a shell that ``cd``-ed
    into a second checkout): the entry read first -- the session's own
    directory -- is the row's identity (``cwd``, ``scope``, ``run``,
    ``workflow``, ``status``, ``current``), and every further slot
    contributes what only a person releases (``answers``, ``owed``,
    ``optional``, ``urgent_asks``, ``subprocs``), each answer tagged with the
    slot it belongs to so a press posts to that slot. ``slots`` names every
    slot the row gathers. Before this, the later slot overwrote the row and
    the other run's person gate appeared nowhere."""
    row = out.get(name)
    if row is None:
        row = dict(entry)
        row["answers"] = [_slot_answer(a, entry) if isinstance(a, dict) else a
                          for a in entry.get("answers") or []]
        for key in ("owed", "optional", "urgent_asks", "subprocs"):
            row[key] = list(entry.get(key) or [])
        row["slots"] = []
        out[name] = row
        _add_slot(row, entry)
        return
    _add_slot(row, entry)
    for key in ("owed", "optional", "urgent_asks", "subprocs"):
        mine = row.setdefault(key, [])
        for item in entry.get(key) or []:
            if item not in mine:
                mine.append(item)
    answers = row.setdefault("answers", [])
    for a in entry.get("answers") or []:
        if isinstance(a, dict):
            answers.append(_slot_answer(a, entry))
    row["gated"] = bool(row.get("gated") or entry.get("gated"))
    row["blocking"] = bool(row.get("blocking") or entry.get("blocking"))


def _add_slot(row: Dict[str, Any], entry: Dict[str, Any]) -> None:
    slot = {"cwd": entry.get("cwd"), "scope": entry.get("scope"),
            "run": entry.get("run"), "status": entry.get("status")}
    slots = row.setdefault("slots", [])
    if slot not in slots:
        slots.append(slot)


def _slot_answer(answer: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    """``answer`` with the slot it belongs to stamped on it (a copy)."""
    out = dict(answer)
    out.setdefault("cwd", entry.get("cwd"))
    out.setdefault("scope", entry.get("scope"))
    out.setdefault("run", entry.get("run"))
    return out


def forget_rail(name: str) -> None:
    """Drop the cached rail entries of session ``name``, so the next read
    recomputes them (and compares them with the gate registry again): a
    lifecycle hook closed its gates without its run file changing."""
    for key in [k for k in list(_RAIL) if k[1] == name]:
        _RAIL.pop(key, None)
        _RAIL_LIGHT.discard(key)
        _RAIL_OWED.pop(key, None)


def _rail_pointer(cwd: str, scope: str) -> Optional[dict]:
    """An ended session's rail entry from its state file alone: what the
    default poll's stub draws (``scope``, ``status``) and what the rest of
    the answer reads off a row (``run``, ``workflow``, ``cwd``), with the
    person-facing lists empty. None when the state cannot be read -- the
    caller then computes the full entry, error row included."""
    try:
        st = store2.RunStore(cwd, scope)
        if not st.exists():
            return None
        state = st.load_state()
    except Exception:  # noqa: BLE001 - the full read reports it
        return None
    return {"cwd": str(st.cwd), "scope": st.scope, "run": state.get("run_id"),
            "workflow": state.get("workflow"), "status": state.get("status"),
            "current": [], "owed": [], "optional": [], "gated": False,
            "blocking": False, "answers": [], "urgent_asks": [], "subprocs": []}


def _work_off_owed(full: Callable[..., Optional[dict]],
                   stamps: Dict[Tuple[str, str], Any]) -> None:
    """Compute owed full entries (pointer reads, oldest first) until this
    call has spent :data:`RAIL_UPGRADE_BUDGET_S` of thread CPU, at least one.
    An entry whose files changed since its pointer read is computed at its
    current stamp; one whose run is gone is dropped (the next read of it
    sees no run and closes its gates). ``stamps`` are the ones this call
    already read: such an entry is computed at that stamp, without a second
    ``stat``."""
    began = time.thread_time()
    if _RAIL_OWED:
        _RAIL_OWED_STATS["polls"] += 1
    while _RAIL_OWED:
        try:
            key = next(iter(_RAIL_OWED))
            name = _RAIL_OWED.pop(key)
        except (StopIteration, KeyError, RuntimeError):
            break  # another poll took it
        cwd = key[0]
        try:
            stamp = stamps[key] if key in stamps else _rail_stamp(cwd, name)
        except (OSError, ValueError):
            continue
        if stamp[0] is None:
            continue
        full(name, cwd, key, stamp)
        if time.thread_time() - began >= RAIL_UPGRADE_BUDGET_S:
            break
    _note_owed_drained()


def _epoch(value: Any) -> Optional[float]:
    """Epoch seconds from what ``runtime.status`` carries: a number, or the
    ``%Y-%m-%dT%H:%M:%SZ`` stamp its ``_iso`` writes for windows."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    import calendar
    import time as _time

    try:
        return float(calendar.timegm(_time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def run_timers(payload: dict, scope: str) -> List[dict]:
    """The countdowns in one ``runtime.status`` payload, as
    ``session_timers.timer`` dicts (claunch-7dzae):

    - ``hold`` -- a choice picked while its option's ``interval`` window was
      closed; the daemon applies the pick when ``opens_at`` passes
      (await-landing's ``nudge``).
    - ``window`` -- an option whose window is still closed with no pick
      queued behind it.
    - ``batch`` -- the same for an option that declares ``batch``
      (improv-leader-v2's ``integrate``): ``n/size`` waiting candidates, due
      ``interval`` seconds after the oldest arrived (claunch-1o6az). It
      stands in for the ``window`` / ``hold`` chip of that option; a window
      the full batch has already opened shows nothing.
    - ``wait`` -- a ``wait`` node with ``seconds``.
    - ``pause`` -- a loop's ``every`` pause until ``resume_at``.
    - ``ask`` -- an ask whose responders have until ``deadline``.
    """
    from . import session_timers as st

    out: List[Optional[dict]] = []
    for c in payload.get("choices") or []:
        label = c.get("label") or c.get("node") or "choice"
        held = c.get("held") or {}
        for o in c.get("options") or []:
            b = o.get("batch")
            if b and b.get("opens_epoch") is not None and b.get("opens_at") and b.get("count"):
                span = _num_or_none(b.get("interval"))
                first = _epoch(b.get("first_at"))
                is_held = o.get("name") == held.get("option")
                out.append(st.timer(
                    "cflow2", "batch", f"{scope}:{c.get('instance')}:{o.get('name')}:batch",
                    f"{o.get('name')} batch {b['count']}/{b['size']}", b["opens_epoch"],
                    since=first if first is not None else (
                        b["opens_epoch"] - span if span else None),
                    state=st.STATE_HELD if is_held else st.STATE_CLOSED, scope=scope,
                    detail=f"{b['count']} of {b['size']} {b.get('status')} requests in "
                           f"{b.get('collection')}; option {o.get('name')!r} opens when "
                           f"{b['size']} are waiting or {int(span or 0)}s after the first"
                           + ("; the held pick is applied then" if is_held else "")))
            if b or not o.get("window_opens_at") or o.get("name") == held.get("option"):
                continue
            opens = _epoch(o["window_opens_at"])
            # A paced option (strategy: fibonacci) is due after its current
            # step's interval, not the base (claunch-az237.15).
            interval = _num_or_none(o.get("interval_now", o.get("interval")))
            out.append(st.timer(
                "cflow2", "window", f"{scope}:{c.get('instance')}:{o.get('name')}",
                f"{label} · {o.get('name')}", opens,
                since=(opens - interval) if opens is not None and interval else None,
                state=st.STATE_CLOSED, scope=scope,
                detail=f"option {o.get('name')!r} of {label} opens again "
                       f"(interval {o.get('interval_now', o.get('interval'))}s)"))
        if held and not any(o.get("batch") for o in c.get("options") or []
                            if o.get("name") == held.get("option")):
            opt = held.get("option")
            interval = next((o.get("interval_now", o.get("interval"))
                             for o in c.get("options") or []
                             if o.get("name") == opt), None)
            reason = " ".join(str(held.get("reason") or "").split())
            opens = _epoch(held.get("opens_at"))
            span = _num_or_none(interval)
            # The fill runs over the whole window, as for a closed one; the
            # pick's own time is only the fallback without an interval.
            out.append(st.timer(
                "cflow2", "hold", f"{scope}:{c.get('instance')}:{opt}",
                f"{label} → {opt}", opens,
                since=(opens - span) if opens is not None and span else held.get("since"),
                state=st.STATE_HELD, scope=scope,
                detail=f"{opt!r} is held until its window opens"
                       + (f" (interval {interval}s)" if interval else "")
                       + "; the daemon applies it then"
                       + (f" -- {reason}" if reason else "")))
    for w in payload.get("waits") or []:
        node = w.get("node") or "wait"
        if w.get("kind") == "invoke" or (w.get("kind") == "await" and w.get("due") is None):
            continue  # waits on a callee run, not on a clock
        if w.get("kind") == "pause":
            out.append(st.timer("cflow2", "pause", f"{scope}:{w.get('instance')}",
                                f"{node} · every", w.get("resume_at"), state=st.STATE_WAITING,
                                scope=scope, detail=f"loop {node} resumes"))
            continue
        due = w.get("due")
        seconds = _num_or_none(w.get("seconds"))
        out.append(st.timer(
            "cflow2", "wait", f"{scope}:{w.get('instance')}", node, due,
            since=(due - seconds) if isinstance(due, (int, float)) and seconds else None,
            state=st.STATE_WAITING, scope=scope,
            detail=" ".join(str(w.get("describe") or f"wait {node}").split())))
    for a in payload.get("asks") or []:
        label = a.get("label") or a.get("node") or "ask"
        asked = ", ".join(h for h in a.get("asked") or [] if h)
        # The ask's own ``deadline`` is the routing group's clock and is
        # cleared when it falls to a person (``_ask_fall``); ``closes_at`` is
        # the enclosing ``timeout`` window, which is what actually cancels a
        # person's card. Prefer whichever fires first (claunch-pgsuo.1).
        due = a.get("deadline")
        closes = _epoch(a.get("closes_at"))
        if closes is not None and (not isinstance(due, (int, float)) or closes < due):
            due = closes
        out.append(st.timer(
            "cflow2", "ask", f"{scope}:{a.get('instance')}", f"{label} · ask", due,
            state=st.STATE_WAITING, scope=scope,
            detail=f"ask of {label} moves on past its deadline"
                   + (f" (asked: {asked})" if asked else "")))
    return [t for t in out if t]


def _num_or_none(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


#: ``(cwd, scope) -> (stamp, timers)``: every due time is absolute, so a
#: run's timers change only when its state or chart file does.
_TIMERS: Dict[Tuple[str, str], Tuple[Any, List[dict]]] = {}


def session_timers(cwd: str, session: str) -> List[dict]:
    """The timers of the v2 runs ``session`` (this daemon's) drives in
    ``cwd``: the main run (``<session>@<daemon>``) and its side runs
    (``<session>@<daemon>+<side>``)."""
    from ..cflow2 import runtime

    try:
        scopes = store2.list_scopes(cwd)
    except OSError:
        return []
    out: List[dict] = []
    for scope in scopes:
        bare = store2.unqualified(scope)
        if (bare != session and not bare.startswith(session + store2.SIDE_SEP)) \
                or not store2.is_own(scope):
            continue
        key = (cwd, scope)
        try:
            stamp = _rail_stamp(cwd, scope)
        except (OSError, ValueError):
            continue
        hit = _TIMERS.get(key)
        if hit is not None and hit[0] == stamp:
            out.extend(hit[1])
            continue
        try:
            payload = runtime.status(cwd=cwd, scope=scope, tick=False)
        except Exception:  # noqa: BLE001 - one unreadable run hides only itself
            log.exception("cflow2 timers of %s/%s failed", cwd, scope)
            continue
        link = "#/wf/" + quote(f"{scope}|{cwd}", safe="")
        timers = [{**t, "link": link} for t in run_timers(payload, scope)]
        _TIMERS[key] = (stamp, timers)
        out.extend(timers)
    return [dict(t) for t in out]


def layout_view(cwd: str, scope: str) -> Optional[dict]:
    """``GET /api/cflow2/layout``: one run's layout as a view model -- the
    gds6-df2s contract B payload ``{layout, api, title, blocks}``, built from
    the layout the run's chart snapshot carries (cflow2/layouts.py). The
    step-level reference wins while its node is live. ``None`` when there is
    no such run.

    The payload names no daemon credential and reads nothing outside the
    snapshot: the browser gets this JSON through the daemon's authenticated
    route, so the token never travels in it."""
    from ..cflow2 import layouts

    st = store2.RunStore(cwd, scope)
    if not st.exists():
        return None
    chart = st.load_chart()
    state = st.load_state()
    node = layouts.active_node(chart, state)
    return layouts.view_model(chart, node)


def layouts_view(cwd: Optional[str] = None) -> dict:
    """``GET /api/cflow2/layouts``: the registry -- every layout file the
    layers offer, with the ``api`` version and the component types each
    allows -- and the references a workflow may name."""
    from ..cflow2 import layouts

    entries = layouts.registry(cwd)
    return {
        "api": layouts.SUPPORTED_API,
        "layers": [{"layer": layer, "dir": str(base / layouts.LAYOUT_DIR)}
                   for layer, base in layers.search_dirs(cwd)],
        "layouts": entries,
        "refs": [e["ref"] for e in entries if e.get("ref")],
    }


def definition_view(name: str, cwd: str) -> dict:
    """``GET /api/cflow2/definition``: the compiled tree, the static check's
    findings and the source text of one v2 definition (read-only)."""
    from ..cflow2 import check

    if not layers.is_name(name):
        raise ChoiceError(f"{name!r} is not a definition name; the definition view reads "
                          f"v2 definitions by name from the layers only")
    path = layers.find(name, cwd)
    if path is None:
        raise ChoiceError(f"no v2 definition named {name!r}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ChoiceError(f"{path}: {exc}") from None
    out: Dict[str, Any] = {"name": name, "path": str(path), "text": text, "version": 2}
    try:
        chart = layers.load_file(path, cwd)
    except Exception as exc:  # noqa: BLE001 - the error is the answer
        out["error"] = str(exc) or type(exc).__name__
        return out
    out["chart"] = chart_view(chart, prompts=False)
    out["inputs"] = _inputs_view(chart)
    out["input_constraints"] = _constraints_view(chart)
    out["findings"] = [
        {"level": f.level, "code": f.code, "message": f.message, "node": f.node}
        for f in check.check(chart)
    ]
    out["delegations"] = [n.id for n in chart.delegation_points()]
    return out


def _constraints_view(chart: ir.Chart) -> List[dict]:
    """The cross-input asserts (``input_constraints``) a form shows beside
    the fields; the server evaluates them (:func:`inputs_check`)."""
    import copy as _copy

    return _copy.deepcopy((chart.meta or {}).get("input_constraints") or [])


def inputs_check(chart: ir.Chart, raw: Any, profile: Optional[str] = None,
                  harness: Optional[str] = None) -> dict:
    """What the start form asks while the user types: ``{ok, values,
    errors, options}`` -- the same :func:`check_inputs` a start runs,
    answered instead of raised. ``options`` is what the form's comboboxes
    hold for the values typed so far (``inputs.option_lists``)."""
    from ..cflow2 import inputs as inputs_mod

    catalog = input_catalog(profile)
    schema = (chart.meta or {}).get("inputs") or {}
    typed = dict(raw) if isinstance(raw, dict) else {}
    options = inputs_mod.option_lists(schema, typed, catalog)
    try:
        values = check_inputs(chart, raw, profile, harness)
    except InputsInvalid as exc:
        return {"ok": False, "values": None, "errors": exc.errors, "options": options}
    return {"ok": True, "values": values, "errors": {}, "options": options}



def _run_input_options(chart: ir.Chart, state: dict, profile: Optional[str]) -> dict:
    """name -> ``{from, profile, items}`` for a started run's inputs with
    ``options:``, at the values the run holds (``inputs.option_lists``)."""
    from ..cflow2 import inputs as inputs_mod

    schema = (chart.meta or {}).get("inputs") or {}
    if not any(d.get("options") for d in schema.values()):
        return {}
    values = ((state.get("data") or {}).get("inputs")) or {}
    return inputs_mod.option_lists(schema, values, input_catalog(profile))


def _inputs_view(chart: ir.Chart) -> List[dict]:
    from ..cflow2 import inputs as inputs_mod

    return inputs_mod.view((chart.meta or {}).get("inputs") or {})


def definitions(cwd: str) -> List[dict]:
    """The v2 rows of the definition editor's picker (procedures included),
    cached against the layer directories like :func:`startable` -- listing
    compiles every file. Call it off the event loop."""
    stamp = _stamp(cwd)
    hit = _DEFS.get(cwd)
    if hit is not None and hit[0] == stamp:
        return [dict(row) for row in hit[1]]
    rows = [
        {"name": i.name, "layer": i.layer, "path": str(i.path), "version": 2,
         "kind": i.kind, "description": i.description, "error": i.error, "active": True}
        for i in layers.list_definitions(cwd)
    ]
    _DEFS[cwd] = (stamp, rows)
    return [dict(row) for row in rows]
