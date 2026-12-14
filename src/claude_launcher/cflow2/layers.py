"""Where v2 definitions live (``docs/cflow-v2.md`` section 1).

Three layers, nearest first: the project's ``.claunch/workflows/v2/``, the
global ``<launcher home>/workflows/v2/``, and the package's
``workflows/v2/``. A name is a file stem; the nearest layer wins and the
files it hides are reported as ``shadows``.

Definitions are found by *name* only (doc section 1): :func:`find` refuses
a path, so ``include``/``call``, the definition API and a start by name
read nothing outside these three directories. The one path-based load is
starting a generated file (``.cflow2/generated/*.yaml``), whose containment
the daemon checks (``daemon/cflow2_web.choose``) before :func:`load_file`.

A long-lived process (the daemon) pins the package layer at its start
(:func:`pin_package`): its compiler is the code it imported then, and a
checkout that moves on underneath an editable install would otherwise hand
that compiler definitions written for newer code (claunch-qjgfr,
claunch-nzrdb). :func:`package_drift` says what the package directory on
disk has changed since.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import yaml

from .. import atomic
from .. import config
from . import ir
from . import layouts
from claude_launcher import request_context

LAYER_PROJECT = "project"
LAYER_GLOBAL = "global"
LAYER_PACKAGE = "package"
LAYER_FILE = "file"

PROJECT_V2 = Path(".claunch") / "workflows" / "v2"
#: where :func:`pin_package` keeps its copy of the shipped prompt packs, under
#: the pinned directory; also the name prefix of those files in the digests
PACK_DIR = "prompt_packs"

#: compiled charts by (path as given, its stat, :func:`layer_stamp`) -- an
#: ``include``/``call`` resolves by name from the layer files, so their stamp
#: covers everything a chart was built from (claunch-cb65c.1: a session start
#: compiled the same files three times on the daemon loop). The charts are
#: shared: a caller must not change one (``inputs.apply`` copies first).
_COMPILED: "OrderedDict[tuple, ir.Chart]" = OrderedDict()
_COMPILED_MAX = 256
_COMPILED_LOCK = threading.Lock()

#: the definition names each compiled file resolved (its includes and
#: calls, transitively) by path -- what :func:`drift_of` checks
_DEPS: Dict[str, frozenset] = {}

#: the package layer as :func:`pin_package` copied it: ``(dir, {file name:
#: sha256}, pinned at)``; ``None`` reads the package directory itself
_PINNED: Optional[Tuple[Path, Dict[str, str], float]] = None

#: :func:`_digests` of the live package directory, by its stat stamp
_LIVE: Optional[Tuple[tuple, Dict[str, str]]] = None


@dataclass
class Located2:
    name: str
    path: Path
    layer: str
    shadows: Tuple[Path, ...] = ()
    #: why the file could not be compiled (``None`` when it compiles)
    error: Optional[str] = None
    kind: Optional[str] = None
    description: str = ""


def live_package_dir() -> Path:
    """The package's ``workflows/v2`` on disk, pinned or not."""
    return Path(__file__).resolve().parent.parent / "workflows" / "v2"


def package_dir() -> Path:
    """The package layer this process reads: the pinned copy once
    :func:`pin_package` ran, the package directory before."""
    return _PINNED[0] if _PINNED is not None else live_package_dir()


def _digests(base: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for source, name in _layer_files(base):
        try:
            out[name] = hashlib.sha256(source.read_bytes()).hexdigest()
        except OSError:
            continue
    return out


def _layer_files(base: Path):
    """``(path, name)`` for a package layer directory: its definitions,
    under the ``layouts/`` name prefix its layout files, and under the
    ``prompt_packs/`` prefix the shipped packs that go with it
    (:func:`_pack_source`)."""
    try:
        paths = sorted(base.glob("*.yaml"))
    except OSError:
        paths = []
    for path in paths:
        yield path, path.name
    try:
        paths = sorted((Path(base) / layouts.LAYOUT_DIR).glob("*.yaml"))
    except OSError:
        paths = []
    for path in paths:
        yield path, f"{layouts.LAYOUT_DIR}/{path.name}"
    try:
        paths = sorted(_pack_source(base).glob("*.md"))
    except OSError:
        paths = []
    for path in paths:
        yield path, f"{PACK_DIR}/{path.name}"


def _replace_dir(tmp: Path, dest: Path) -> None:
    """Rename the finished ``tmp`` directory onto ``dest``, clearing a ``dest``
    that outlived the caller's ``rmtree`` on the way.

    ``atomic.replace`` absorbs a *file* destination that another process is
    still holding: that is a transient state its retry budget outlasts. A
    *directory* destination is a different failure with the same ``WinError 5``
    -- ``MoveFileEx`` cannot replace a directory with a file, so the retry
    spends its whole budget and raises. ``shutil.rmtree(..., ignore_errors=True)``
    leaves the directory in place when a child is held, which is how this
    arises: a stray process (this machine keeps children alive far past their
    parent, see the browser frame stall in AGENTS.md) holds one of ``dest``'s
    children, the first ``rmtree`` removes nothing, and the rename fails
    (claunch-4iggu.1).

    So the directory case is the caller's: remove ``dest`` again now that the
    first attempt had a chance to fail, and rename once more. One retry, not a
    loop -- a directory that survives two ``rmtree`` calls is not a transition
    and the error belongs to the caller.

    Two things this does NOT claim. It does not narrow the race between two
    processes pinning at once: A creates ``dest``, B's first rename fails, B
    removes A's ``dest`` and lands its own -- last pin wins, which is what
    happened before this helper existed, so this is the same outcome and not a
    window this function opened. And the removal is not keyed to the *reason*
    the rename failed: when ``dest`` is a directory but the failure was a held
    handle on ``tmp``, this takes the same branch. ``atomic.replace``'s budget
    already outlasts a ``tmp`` handle, so that path is hard to reach; if it is
    reached, the behaviour is still the one above -- remove ``dest`` once more,
    and raise the first error if the second rename fails too."""
    try:
        atomic.replace(tmp, dest)
        return
    except OSError as first:
        if not dest.is_dir():
            raise
        shutil.rmtree(dest, ignore_errors=True)
        try:
            atomic.replace(tmp, dest)
        except OSError:
            raise first


def pin_package(dest: Union[str, Path]) -> Path:
    """Copy the package layer's ``*.yaml`` into ``dest`` (replacing what is
    there) and read the package layer from that copy for the rest of this
    process. Meant for the daemon's start, so the definitions it serves are
    the ones its compiler and runtime were written for."""
    global _PINNED
    dest = Path(dest)
    src = live_package_dir()
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for path in sorted(src.glob("*.yaml")):
        shutil.copy2(path, tmp / path.name)
    # Layout files are pinned with the definitions they belong to: a chart
    # compiled against the pinned layer embeds them (cflow2/layouts.py).
    layout_src = src / layouts.LAYOUT_DIR
    if layout_src.is_dir():
        layout_dest = tmp / layouts.LAYOUT_DIR
        layout_dest.mkdir()
        for path in sorted(layout_src.glob("*.yaml")):
            shutil.copy2(path, layout_dest / path.name)
    # So are the shipped prompt packs: a definition inlines their sections
    # (${pack:}, claunch-5flfc), and a pack edited or a section id removed on
    # disk must not change or break a pinned definition before the restart.
    pack_dest = tmp / PACK_DIR
    pack_dest.mkdir()
    for path in sorted(_pack_source(src).glob("*.md")):
        shutil.copy2(path, pack_dest / path.name)
    shutil.rmtree(dest, ignore_errors=True)
    # Through ``atomic`` and not ``os.replace``: two processes pinning at once --
    # a daemon and a test process, or several pytest workers sharing a scratch
    # root -- rename over the same ``dest``, and on Windows the loser's
    # ``MoveFileEx`` sees ``WinError 5`` while the winner's replace is in flight.
    # The retry absorbs that; a real conflict still raises (claunch-4iggu.1).
    #
    # The retry does NOT absorb the other way this rename fails: a FILE
    # destination that a loser's handle keeps busy is a transient state the
    # budget outlasts, but a DIRECTORY that survived the ``rmtree`` above fails
    # with the same ``WinError 5`` and never clears, because ``MoveFileEx``
    # cannot replace a directory with a file at all -- the budget is spent and
    # the error raised (measured: 0.316 s then ``PermissionError``, while a
    # destination the rmtree did remove succeeds in 1 ms). So the caller
    # handles it: see ``_replace_dir`` above.
    _replace_dir(tmp, dest)
    _PINNED = (dest, _digests(dest), time.time())
    return dest


def _live_digests() -> Dict[str, str]:
    global _LIVE
    base = live_package_dir()
    stamp = []
    # The stamp has to move with everything ``_digests`` folds -- the layout
    # files under ``layouts/`` included -- or a layer whose only change is a
    # new or edited layout keeps answering from the previous cache entry.
    for source, name in _layer_files(base):
        try:
            st = os.stat(source)
        except OSError:
            continue
        stamp.append((name, st.st_mtime_ns, st.st_size))
    key = tuple(stamp)
    if _LIVE is None or _LIVE[0] != key:
        _LIVE = (key, _digests(base))
    return _LIVE[1]


def package_drift() -> Optional[dict]:
    """What the package directory on disk changed since :func:`pin_package`:
    ``{"pinned_at", "changed", "added", "removed"}`` (file names), ``None``
    when nothing is pinned."""
    if _PINNED is None:
        return None
    pinned, live = _PINNED[1], _live_digests()
    return {
        "pinned_at": _PINNED[2],
        "changed": sorted(n for n in pinned if n in live and live[n] != pinned[n]),
        "added": sorted(n for n in live if n not in pinned),
        "removed": sorted(n for n in pinned if n not in live),
    }


def drift_of(name: str, cwd: Optional[str] = None) -> List[str]:
    """The package files behind definition ``name`` -- its own file and every
    definition it includes or calls, as far as they come from the package
    layer -- whose copy on disk differs from the pinned one. Empty when
    nothing is pinned or nothing behind ``name`` moved."""
    drift = package_drift()
    if not drift:
        return []
    moved = set(drift["changed"]) | set(drift["removed"])
    if not moved:
        return []
    path = find(name, cwd)
    if path is None:
        return []
    if str(path) not in _DEPS:
        try:
            _compile(path, cwd)
        except Exception:  # noqa: BLE001 - a file that does not compile has its own error
            pass
    names = {name} | set(_DEPS.get(str(path), ()))
    out = []
    for dep in sorted(names):
        if dep.startswith(f"{PACK_DIR}/"):
            if dep in moved:
                out.append(dep)
            continue
        hit = find(dep, cwd)
        if hit is not None and hit.parent == package_dir() and hit.name in moved:
            out.append(hit.name)
    return out


def global_dir() -> Path:
    return config.launcher_home() / "workflows" / "v2"


def project_dir(cwd: Optional[str] = None) -> Path:
    return Path(cwd or request_context.cwd()) / PROJECT_V2


def search_dirs(cwd: Optional[str] = None) -> List[Tuple[str, Path]]:
    """``(layer, dir)`` in priority order: project, global, package."""
    return [
        (LAYER_PROJECT, project_dir(cwd)),
        (LAYER_GLOBAL, global_dir()),
        (LAYER_PACKAGE, package_dir()),
    ]


def _candidates(cwd: Optional[str] = None) -> Dict[str, List[Tuple[str, Path]]]:
    hits: Dict[str, List[Tuple[str, Path]]] = {}
    seen = set()
    for layer, base in search_dirs(cwd):
        if not base.is_dir():
            continue
        try:
            resolved = base.resolve()
        except OSError:
            continue
        # The same directory reached twice is listed once, under the nearer
        # layer: e.g. a launcher home whose workflows/v2 is a symlink to the
        # package's, or a project layer pointing at the global one. (The
        # project layer of this checkout is .claunch/workflows/v2, which is
        # not the package directory src/claude_launcher/workflows/v2.)
        if resolved in seen:
            continue
        seen.add(resolved)
        for path in sorted(base.glob("*.yaml")):
            hits.setdefault(path.stem, []).append((layer, path))
    return hits


def is_name(name: str) -> bool:
    """Whether ``name`` is a bare definition name (no path separator, no
    ``.yaml`` suffix, not ``.``/``..``)."""
    name = str(name or "")
    return bool(name) and "/" not in name and "\\" not in name \
        and not name.endswith((".yaml", ".yml")) and name not in (".", "..") \
        and not name.startswith("~")


def find(name: str, cwd: Optional[str] = None) -> Optional[Path]:
    """The layer file a definition name resolves to; ``None`` for an
    unknown name and for anything that is not a bare name (a path)."""
    if not is_name(name):
        return None
    hits = _candidates(cwd).get(name)
    return hits[0][1] if hits else None


def resolver(cwd: Optional[str] = None):
    """A ``resolve_include`` for :mod:`frontend` bound to ``cwd``."""
    return lambda name: find(name, cwd)


def shipped_pack_dir() -> Path:
    """The packs claunch ships, as a ``${pack:}`` reference reads them: the
    copy :func:`pin_package` made beside the definitions once it ran, the
    package's ``prompt_packs/`` before (claunch-5flfc)."""
    from .. import prompt_packs

    return _PINNED[0] / PACK_DIR if _PINNED is not None else prompt_packs.PACKAGE_DIR


def _pack_source(base: Path) -> Path:
    """The shipped packs that belong with the package layer ``base``: the
    package's own directory for the live layer, the pinned copy's
    ``prompt_packs/`` for a pinned one."""
    from .. import prompt_packs

    return prompt_packs.PACKAGE_DIR if base == live_package_dir() else Path(base) / PACK_DIR


def pack_dirs(cwd: Optional[str] = None) -> List[Path]:
    """Where a ``${pack:}`` reference reads prompt packs, nearest first: the
    workspace's ``.claunch/prompts`` (``cwd`` is the workspace, as for the
    project layer) and the packs claunch ships (:func:`shipped_pack_dir`) --
    the order ``prompt_packs.pack_copy`` reads them in."""
    from .. import prompt_packs

    return [prompt_packs.install_dir(Path(cwd or request_context.cwd())),
            shipped_pack_dir()]


def pack_resolver(cwd: Optional[str] = None):
    """A ``resolve_pack`` for :mod:`frontend` bound to ``cwd``: the
    workspace's installed copy (an edit there wins, as in
    ``prompt_packs.pack_copy``), else the shipped copy from
    :func:`shipped_pack_dir` marked ``prompt_packs.PACKAGE``; ``None`` for a
    pack that is neither."""
    from .. import prompt_packs

    workspace = Path(cwd or request_context.cwd())

    def resolve(pack_id: str):
        try:
            pack_id = prompt_packs.check_id(pack_id)
        except prompt_packs.PackError:
            return None
        for pack in prompt_packs.installed(workspace):
            if pack.id == pack_id:
                return pack
        path = shipped_pack_dir() / f"{pack_id}.md"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        return replace(prompt_packs.parse(pack_id, raw), source=prompt_packs.PACKAGE)
    return resolve


def _stamp_dir(directory: Union[str, Path], suffix: str, out: list) -> None:
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(suffix))
    except OSError:
        return
    for name in names:
        path = os.path.join(str(directory), name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append((path, st.st_mtime_ns, st.st_size))


def pack_stamp(cwd: Optional[str] = None) -> tuple:
    """``(path, mtime_ns, size)`` of every prompt pack in :func:`pack_dirs`."""
    out: list = []
    for directory in pack_dirs(cwd):
        _stamp_dir(directory, ".md", out)
    return tuple(out)


def layer_stamp(cwd: Optional[str] = None) -> tuple:
    """``(path, mtime_ns, size)`` of every ``*.yaml`` in the layers visible
    from ``cwd``, of every layout file under each layer's ``layouts/`` (a
    compiled chart embeds the layouts it referenced, so a layout edit has
    to change the cache key too), and of every prompt pack a ``${pack:}``
    reference could read (:func:`pack_dirs`; a chart embeds the sections it
    referenced, claunch-5flfc). A missing directory adds nothing, so two
    directories with no project layer share one stamp."""
    out: list = []
    for _layer, base in search_dirs(cwd):
        for directory in (base, Path(base) / layouts.LAYOUT_DIR):
            _stamp_dir(directory, ".yaml", out)
    return tuple(out) + pack_stamp(cwd)


def _recording(cwd: Optional[str], seen: set):
    base = resolver(cwd)

    def resolve(name: str):
        seen.add(name)
        return base(name)
    return resolve


def _deps(seen: set, chart: ir.Chart) -> frozenset:
    """What :func:`drift_of` checks for one compiled file: the definition
    names it resolved and, as ``prompt_packs/<pack>.md``, the shipped packs
    whose sections it inlined (``meta.packs``, claunch-5flfc)."""
    from .. import prompt_packs

    packs = {f"{PACK_DIR}/{ref.partition('#')[0]}.md"
             for ref, where in (chart.meta.get("packs") or {}).items()
             if where.get("source") == prompt_packs.PACKAGE}
    return frozenset(seen) | frozenset(packs)


def _compile(path: Path, cwd: Optional[str]) -> ir.Chart:
    from . import frontend, layouts

    seen: set = set()
    try:
        st = os.stat(path)
    except OSError:
        chart = frontend.compile_file(path, resolve_include=_recording(cwd, seen),
                                      resolve_layout=layouts.resolver(cwd),
                                      resolve_pack=pack_resolver(cwd))
        _DEPS[str(path)] = _deps(seen, chart)
        return chart
    key = (str(path), st.st_mtime_ns, st.st_size, layer_stamp(cwd))
    with _COMPILED_LOCK:
        hit = _COMPILED.get(key)
        if hit is not None:
            _COMPILED.move_to_end(key)
            return hit
    chart = frontend.compile_file(path, resolve_include=_recording(cwd, seen),
                                  resolve_layout=layouts.resolver(cwd),
                                  resolve_pack=pack_resolver(cwd))
    with _COMPILED_LOCK:
        _DEPS[str(path)] = _deps(seen, chart)
        _COMPILED[key] = chart
        while len(_COMPILED) > _COMPILED_MAX:
            _COMPILED.popitem(last=False)
    return chart


def list_definitions(cwd: Optional[str] = None) -> List[Located2]:
    """Every v2 definition visible from ``cwd``; a file that does not
    compile is listed with ``error`` set rather than dropped."""
    out: List[Located2] = []
    for name, hits in sorted(_candidates(cwd).items()):
        layer, path = hits[0]
        item = Located2(name, path, layer, tuple(p for _, p in hits[1:]))
        try:
            chart = _compile(path, cwd)
        except Exception as exc:  # noqa: BLE001 - a listing must survive any file
            item.error = str(exc) or type(exc).__name__
            # A procedure with an invalid body still belongs in Procedures.
            # Metadata is only for display; keep the compiler's error above.
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    kind = doc.get("kind", ir.KIND_WORKFLOW)
                    item.kind = kind if kind in ir.KINDS else None
                    description = doc.get("description")
                    item.description = description if isinstance(description, str) else ""
            except (OSError, UnicodeError, yaml.YAMLError):
                pass
        else:
            item.kind = chart.kind
            item.description = chart.description
        out.append(item)
    return out


def load(name: str, cwd: Optional[str] = None) -> ir.Chart:
    """Compile the definition ``name`` from the layers (a path is refused)."""
    from . import frontend

    if not is_name(str(name)):
        raise frontend.FrontendError(
            f"{name!r} is a path; v2 definitions are loaded by name from the layers "
            f"(a generated file is started through its .cflow2/generated path)"
        )
    path = find(str(name), cwd)
    if path is None:
        candidates = _candidates(cwd)
        names = ", ".join(sorted(candidates)) or "(none)"
        raise frontend.FrontendError(
            f"no v2 definition named {name!r} (available: {names}; searched "
            f"{', '.join(str(d) for _, d in search_dirs(cwd))})"
            f"{v1_hint(str(name), cwd, candidates)}"
        )
    return _compile(path, cwd)


def v1_hint(name: str, cwd: Optional[str], candidates: Optional[dict] = None) -> str:
    """The sentence a "no v2 definition" refusal ends with when ``name`` is a
    cflow v1 workflow (claunch-9hq34): it names the v1 engine, the v2
    counterpart when the layers have ``<name>-v2``, and the session's run that
    is likely already there. ``""`` when ``name`` is no v1 workflow either."""
    try:
        from ..cflow import state as cflow_state

        v1 = {n for n, _ in cflow_state.list_workflows(cwd or None)}
    except Exception:  # noqa: BLE001 - a hint never breaks the refusal
        return ""
    if name not in v1:
        return ""
    if candidates is None:
        candidates = _candidates(cwd)
    twin = f"{name}-v2"
    counterpart = (f"; its v2 counterpart is {twin!r}" if twin in candidates else "")
    return (f". {name!r} is a cflow v1 workflow{counterpart}. A session created "
            f"with a v1 run already holds it: call the cflow v1 'status' tool "
            f"rather than starting another run")


def load_file(path: Union[str, Path], cwd: Optional[str] = None) -> ir.Chart:
    """Compile a file the caller already located: a layer file from
    :func:`list_definitions`, or a generated file whose containment the
    caller checked. Its includes and calls resolve by name in ``cwd``'s
    layers."""
    return _compile(Path(path), cwd)
