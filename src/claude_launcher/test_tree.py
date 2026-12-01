"""The test tree, and the three run modes of the targeted gate.

``tools/changed_tests.py`` (T0 while working, T1 on the merge preview) runs in
one of three modes (claunch-ce872):

* ``partial``  -- every test of the modules the change selects. What the gate
  always did.
* ``sampling`` -- per module, its representative tests plus a seeded sample of
  the rest, at a rate set by the module's importance. When anything in that
  first pass fails, the gate runs a second pass over the failing modules and
  the selected modules of their nodes, plus every module of a declared node
  that failed, sits below one or depends on one (:func:`narrow_expansion`).
* ``full``     -- ``pytest tests``, the slow tail included: the sweep's range.

Which mode runs is :func:`resolve_mode`: the command line, then
``CLAUNCH_TEST_MODE``, then ``full`` when ``CI`` is set, else ``sampling``.
So a local daemon session samples and a CI job runs everything without either
side being configured. T2 (the post-merge sweep) is not touched: it never
reads this module.

The tree
--------
A node names a set of test modules (glob patterns), an importance, its
representative tests, the nodes it depends on, and the node above it. The
declaration is ``tests/test_tree.yaml``::

    nodes:
      - name: cflow2
        modules: ["tests/test_cflow2_*.py"]
        importance: high
        smoke: ["tests/test_cflow2_engine.py::test_*"]
        depends: [beads]
        children:
          - name: cflow2-rail
            modules: ["tests/test_cflow2_rail*.py"]

A module belongs to the deepest declared node whose pattern matches it. A
module no declaration matches gets a derived node named by its file-name
prefix (``tests/test_mesh_wire.py`` -> ``mesh``), importance ``normal``, no
dependencies -- so the tree covers every test module whether or not anybody
wrote the file. A node without ``smoke`` takes the first test of each module,
in collection order, as that module's representative.

Importance sets the share of a module's non-representative tests the first
pass runs, against the base rate (``--sample-rate``, default
:data:`DEFAULT_RATE`): ``critical`` runs all of them, ``high`` twice the rate,
``normal`` the rate, ``low`` half of it. Every module runs at least one test.

A ``critical`` node may name ``when_changed``, a list of repository paths
(glob patterns). It is then critical only in a run whose changed paths match
one of them or one of the node's own ``modules``, and ``normal`` in every
other run (claunch-hnv43). A run that does not know its changed paths
(``changed=None``) keeps it critical. A critical node without the list is
critical in every run. :attr:`Tree.critical` records, per declared critical
node, whether it was in force.

The sample is a function of the seed and the node id only, so the same seed
over the same collection picks the same tests; the gate seeds with the tree
hash, which keeps one tree's verdict stable and moves the sample with every
edit.

The time budget
---------------
``sampling`` and ``partial`` runs have a time budget (claunch-hnv43, default
:data:`DEFAULT_BUDGET` seconds, :func:`resolve_budget`). :func:`fit_budget`
keeps the modules whose predicted time fits it: ``critical`` modules always,
then the rest in a fixed order (the caller's rank, then importance, then the
seed), skipping a module that does not fit and trying the next. The gate
cuts a run that still goes past the budget and records it as undecidable.
"""

from __future__ import annotations

import fnmatch
import hashlib
import math
import os
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SAMPLING = "sampling"
PARTIAL = "partial"
FULL = "full"
MODES = (SAMPLING, PARTIAL, FULL)

#: Environment variable that picks the mode when the command line does not.
MODE_ENV = "CLAUNCH_TEST_MODE"
#: Set (truthy) by CI services; selects ``full`` when nothing else is said.
CI_ENV = "CI"

#: Share of a ``normal`` module's non-representative tests the first pass runs.
DEFAULT_RATE = 0.25

IMPORTANCE = {"critical": None, "high": 2.0, "normal": 1.0, "low": 0.5}
DEFAULT_IMPORTANCE = "normal"

#: Where the declaration lives, relative to the repository root.
TREE_FILE = "tests/test_tree.yaml"

_FALSY = {"", "0", "false", "no", "off"}


def resolve_mode(cli: Optional[str], env: Mapping[str, str]) -> Tuple[str, str]:
    """``(mode, how)``: the mode this run uses and what chose it.

    ``how`` is one of ``cli``, ``env``, ``ci``, ``default``. A value of
    :data:`MODE_ENV` that names no mode is an error, not a fallback: a CI job
    that misspells ``full`` must not quietly sample.
    """
    if cli:
        if cli not in MODES:
            raise ValueError(f"unknown mode {cli!r} (one of {', '.join(MODES)})")
        return cli, "cli"
    named = (env.get(MODE_ENV) or "").strip().lower()
    if named:
        if named not in MODES:
            raise ValueError(
                f"{MODE_ENV}={env.get(MODE_ENV)!r} names no mode "
                f"(one of {', '.join(MODES)})"
            )
        return named, "env"
    if (env.get(CI_ENV) or "").strip().lower() not in _FALSY:
        return FULL, "ci"
    return SAMPLING, "default"


@dataclass(frozen=True)
class Node:
    name: str
    modules: Tuple[str, ...] = ()
    importance: str = DEFAULT_IMPORTANCE
    smoke: Tuple[str, ...] = ()
    depends: Tuple[str, ...] = ()
    parent: Optional[str] = None
    depth: int = 0
    derived: bool = False
    #: Paths (glob patterns) that make a ``critical`` node critical; empty:
    #: always critical. See :func:`parse_tree`.
    when_changed: Tuple[str, ...] = ()


@dataclass
class Tree:
    nodes: Dict[str, Node] = field(default_factory=dict)
    #: Declaration order, so the first of two equally deep matches wins.
    order: List[str] = field(default_factory=list)
    #: Each node declared ``critical`` -> whether it is critical in this run.
    #: False only for a node whose ``when_changed`` matched no changed path;
    #: that node's importance is then :data:`DEFAULT_IMPORTANCE`.
    critical: Dict[str, bool] = field(default_factory=dict)

    def add(self, node: Node) -> None:
        if node.name in self.nodes:
            raise ValueError(f"test tree: node {node.name!r} declared twice")
        if node.importance not in IMPORTANCE:
            raise ValueError(
                f"test tree: node {node.name!r} has importance "
                f"{node.importance!r} (one of {', '.join(IMPORTANCE)})"
            )
        self.nodes[node.name] = node
        self.order.append(node.name)

    def check(self) -> None:
        for node in self.nodes.values():
            for dep in node.depends:
                if dep not in self.nodes:
                    raise ValueError(
                        f"test tree: node {node.name!r} depends on unknown "
                        f"node {dep!r}"
                    )

    def node_for(self, module: str) -> Node:
        """The deepest declared node matching ``module``, else a derived one."""
        rel = _posix(module)
        best: Optional[Node] = None
        for name in self.order:
            node = self.nodes[name]
            if node.derived:
                continue
            if any(fnmatch.fnmatchcase(rel, pat) for pat in node.modules):
                if best is None or node.depth > best.depth:
                    best = node
        if best is not None:
            return best
        name = derived_name(rel)
        node = self.nodes.get(name)
        if node is None:
            node = Node(name=name, derived=True)
            self.nodes[name] = node
            self.order.append(name)
        return node

    def children(self, name: str) -> List[str]:
        return [n for n in self.order if self.nodes[n].parent == name]

    def affected(self, names: Iterable[str]) -> List[str]:
        """``names``, every node below them, and every node depending on any.

        Transitive both ways: a dependent's dependents are affected too, and
        so are the descendants of a dependent.
        """
        seen: List[str] = []
        todo = list(names)
        while todo:
            name = todo.pop(0)
            if name in seen or name not in self.nodes:
                continue
            seen.append(name)
            todo.extend(self.children(name))
            todo.extend(
                n for n in self.order if name in self.nodes[n].depends
            )
        return seen


def derived_name(module: str) -> str:
    """``tests/test_mesh_wire.py`` -> ``mesh``; a module without a prefix keeps its stem."""
    stem = PurePosixPath(_posix(module)).stem
    if stem.startswith("test_"):
        stem = stem[len("test_"):]
    return stem.split("_", 1)[0] or stem


def _posix(path: str) -> str:
    return str(path).replace("\\", "/")


def critical_in_force(node: Node, changed: Optional[Iterable[str]]) -> bool:
    """Whether a declared ``critical`` node is critical for these changed paths.

    True without ``when_changed``, and True when ``changed`` is None: a run
    that cannot name its changed paths keeps the node critical. The node's
    own ``modules`` count as listed: a change to the gate's tests is a change
    to the gate.
    """
    if not node.when_changed or changed is None:
        return True
    return any(
        fnmatch.fnmatchcase(_posix(path), pat)
        for path in changed for pat in node.when_changed + node.modules
    )


def parse_tree(doc: Optional[Mapping], changed: Optional[Iterable[str]] = None) -> Tree:
    """A :class:`Tree` from the declaration's parsed YAML (None: no declaration).

    ``changed`` is the run's changed paths, repository-relative; None when the
    run does not know them. A ``critical`` node whose ``when_changed`` matches
    none of them is parsed as :data:`DEFAULT_IMPORTANCE`.
    """
    tree = Tree()
    changed = None if changed is None else [_posix(p) for p in changed]
    if not doc:
        return tree
    if not isinstance(doc, Mapping) or not isinstance(doc.get("nodes", []), list):
        raise ValueError("test tree: the file must hold a mapping with a 'nodes' list")

    def walk(items: Sequence, parent: Optional[str], depth: int) -> None:
        for item in items:
            if not isinstance(item, Mapping) or not item.get("name"):
                raise ValueError(f"test tree: every node needs a name ({item!r})")
            name = str(item["name"])
            importance = str(item.get("importance") or DEFAULT_IMPORTANCE)
            when = item.get("when_changed")
            if when is not None and (
                importance != "critical" or not isinstance(when, list) or not when
            ):
                raise ValueError(
                    f"test tree: node {name!r}: when_changed must be a non-empty "
                    f"list on a critical node"
                )
            node = Node(
                name=name,
                modules=tuple(_posix(m) for m in item.get("modules") or ()),
                importance=importance,
                smoke=tuple(_posix(s) for s in item.get("smoke") or ()),
                depends=tuple(str(d) for d in item.get("depends") or ()),
                parent=parent,
                depth=depth,
                when_changed=tuple(_posix(str(w)) for w in when or ()),
            )
            if importance == "critical":
                tree.critical[name] = critical_in_force(node, changed)
                if not tree.critical[name]:
                    node = replace(node, importance=DEFAULT_IMPORTANCE)
            tree.add(node)
            walk(item.get("children") or (), name, depth + 1)

    walk(doc.get("nodes") or (), None, 0)
    tree.check()
    return tree


def load_tree(repo: Path, changed: Optional[Iterable[str]] = None) -> Tree:
    """The repository's declared tree; an empty one (all derived) without a file.

    ``changed`` as in :func:`parse_tree`.
    """
    path = Path(repo) / TREE_FILE
    if not path.is_file():
        return Tree()
    import yaml  # the package already depends on it; imported here to keep this module light

    return parse_tree(yaml.safe_load(path.read_text(encoding="utf-8")), changed)


def module_of(nodeid: str) -> str:
    return _posix(nodeid.split("::", 1)[0])


def _rank(seed: str, nodeid: str) -> str:
    return hashlib.sha1(f"{seed}\0{nodeid}".encode("utf-8")).hexdigest()


def module_rate(node: Node, rate: float) -> float:
    factor = IMPORTANCE[node.importance]
    return 1.0 if factor is None else min(1.0, max(0.0, rate * factor))


@dataclass
class Sample:
    """The first pass: which node ids run, and what they stand for."""

    picked: List[str]
    total: int
    #: module -> (node name, picked, collected)
    modules: Dict[str, Tuple[str, int, int]]

    @property
    def complete(self) -> bool:
        return len(self.picked) == self.total


def sample(
    nodeids: Sequence[str], tree: Tree, *, rate: float = DEFAULT_RATE, seed: str = "0"
) -> Sample:
    """Representatives plus a seeded, importance-weighted share of each module."""
    by_module: Dict[str, List[str]] = {}
    for nid in nodeids:
        by_module.setdefault(module_of(nid), []).append(nid)
    keep: set = set()
    report: Dict[str, Tuple[str, int, int]] = {}
    for module, ids in by_module.items():
        node = tree.node_for(module)
        smoke = [
            n for n in ids
            if any(fnmatch.fnmatchcase(n, pat) for pat in node.smoke)
        ] or ids[:1]
        rest = [n for n in ids if n not in smoke]
        k = math.ceil(len(rest) * module_rate(node, rate))
        chosen = sorted(rest, key=lambda n: _rank(seed, n))[:k]
        picked = set(smoke) | set(chosen)
        keep |= picked
        report[module] = (node.name, len(picked), len(ids))
    return Sample(
        picked=[n for n in nodeids if n in keep],
        total=len(nodeids),
        modules=report,
    )


#: Why a module is in the second pass (:func:`narrow_expansion`), as the
#: receipt's ``expansion_rules`` records it.
EXPANDED_FAILED = "failed"
EXPANDED_SELECTION_NODE = "selection-node"
EXPANDED_DECLARED = "declared"


def narrow_expansion(
    failed: Iterable[str],
    tree: Tree,
    selection: Iterable[str],
    modules: Iterable[str],
) -> Tuple[List[str], List[str], Dict[str, str]]:
    """``(nodes, modules, rules)`` the second pass runs after ``failed`` node ids.

    The second pass of a sampling run (claunch-bq56v, option H). A module
    runs when

    * one of its tests failed (``failed``);
    * it is in ``selection`` -- the modules the change selected, the first
      pass's -- and its node is a failing node (``selection-node``);
    * its node is a *declared* node (``tests/test_tree.yaml``) that is a
      failing node, below one, or depends on one (``declared``). Here every
      module of ``modules`` (the repository's) counts, as the second pass did
      before claunch-bq56v: a declaration is a person saying these modules go together.

    A derived node -- the file-name prefix a module no declaration names
    gets -- is the case narrowed: ``test_daemon_x.py`` failing used to run
    every ``test_daemon_*.py`` of the checkout, and now runs the ones the
    change selected. Derived nodes have no children and nothing depends on
    them, so nothing else reaches them.

    ``rules`` maps each module to one of them: ``failed`` first, then
    ``declared``, then ``selection-node`` -- a selected module of a declared
    failing node is recorded as ``declared``.
    """
    failed = list(failed)
    selected = {_posix(m) for m in selection}
    hit: List[str] = []
    failing_modules: List[str] = []
    for nid in failed:
        mod = module_of(nid)
        if mod not in failing_modules:
            failing_modules.append(mod)
        name = tree.node_for(mod).name
        if name not in hit:
            hit.append(name)
    nodes = tree.affected(hit)
    wanted = set(nodes)
    rules: Dict[str, str] = {m: EXPANDED_FAILED for m in failing_modules}
    for m in sorted({_posix(m) for m in modules} | selected):
        if m in rules:
            continue
        node = tree.node_for(m)
        if node.name not in wanted:
            continue
        if not node.derived:
            rules[m] = EXPANDED_DECLARED
        elif m in selected:
            rules[m] = EXPANDED_SELECTION_NODE
    return nodes, sorted(rules), {m: rules[m] for m in sorted(rules)}


def repo_modules(repo: Path) -> List[str]:
    """Every ``tests/test_*.py`` of the checkout, repository-relative."""
    root = Path(repo) / "tests"
    if not root.is_dir():
        return []
    return sorted(
        p.relative_to(repo).as_posix() for p in root.rglob("test_*.py")
    )


def env_mode_note(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    return f"{MODE_ENV}={env.get(MODE_ENV, '')!r}, {CI_ENV}={env.get(CI_ENV, '')!r}"


#: Environment variable for the targeted run's time budget, in seconds
#: (claunch-hnv43). ``0`` or ``off`` turns the budget off.
BUDGET_ENV = "CLAUNCH_TEST_BUDGET"
#: The budget when neither the command line nor :data:`BUDGET_ENV` says
#: (user decision 2026-12-01, claunch-hnv43).
DEFAULT_BUDGET = 300.0
_BUDGET_OFF = {"0", "off", "none", "no", "false"}


def resolve_budget(cli: Optional[float], env: Mapping[str, str]) -> Tuple[Optional[float], str]:
    """``(seconds, how)``: the budget this run uses, None when it is off.

    The same order as :func:`resolve_mode`: the command line, then
    :data:`BUDGET_ENV`, then :data:`DEFAULT_BUDGET`. ``0`` turns it off. A
    value that is not a number of seconds is an error, not a fallback.
    """
    if cli is not None:
        if cli < 0:
            raise ValueError(f"--budget {cli:g} is negative")
        return (None if cli == 0 else float(cli)), "cli"
    named = (env.get(BUDGET_ENV) or "").strip().lower()
    if named:
        if named in _BUDGET_OFF:
            return None, "env"
        try:
            value = float(named)
        except ValueError:
            raise ValueError(
                f"{BUDGET_ENV}={env.get(BUDGET_ENV)!r} is not a number of seconds"
            ) from None
        if value < 0:
            raise ValueError(f"{BUDGET_ENV}={env.get(BUDGET_ENV)!r} is negative")
        return (None if value == 0 else value), "env"
    return DEFAULT_BUDGET, "default"


#: The order :func:`fit_budget` keeps non-critical modules in, by importance.
_IMPORTANCE_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}


def predict(seconds: float, modules: int, width: int, overhead: float) -> float:
    """Predicted wall time of one pass: ``overhead`` plus the tests' own
    seconds spread over the xdist width the pass runs with (one worker per
    module at most, as ``build_command`` sets it). 0 for an empty pass."""
    if modules <= 0:
        return 0.0
    return overhead + seconds / max(1, min(width, modules))


@dataclass
class Fit:
    """What :func:`fit_budget` kept and what it left out."""

    #: Kept modules, in the order they were kept (forced ones first).
    kept: List[str]
    #: module -> (tests, predicted seconds) for each module left out.
    dropped: Dict[str, Tuple[int, float]]
    #: Kept regardless of the target (``critical``, or the caller's ``keep``).
    forced: List[str]
    #: Predicted wall time of the kept modules, and of all of them.
    predicted: float
    whole: float


def fit_budget(
    costs: Mapping[str, Tuple[int, float]],
    tree: Tree,
    *,
    target: float,
    width: int,
    overhead: float,
    seed: str,
    rank: Optional[Mapping[str, int]] = None,
    keep: Iterable[str] = (),
) -> Fit:
    """Keep the modules of ``costs`` (module -> (tests, seconds)) that fit ``target``.

    ``critical`` modules and ``keep`` are kept whatever they cost. The others
    are tried in the order (``rank``, importance, seed) and each is kept when
    the pass with it still fits; one that does not fit is left out and the
    next is tried, so a large module does not shut out smaller ones behind
    it. The same input and seed give the same answer.
    """
    rank = rank or {}
    forced_set = set(keep) | {
        m for m in costs if tree.node_for(m).importance == "critical"
    }
    forced = sorted(m for m in costs if m in forced_set)
    rest = sorted(
        (m for m in costs if m not in forced_set),
        key=lambda m: (
            rank.get(m, len(rank) + 1000),
            _IMPORTANCE_ORDER.get(tree.node_for(m).importance, 2),
            _rank(seed, m),
        ),
    )
    kept = list(forced)
    total = sum(costs[m][1] for m in forced)
    dropped: Dict[str, Tuple[int, float]] = {}
    for module in rest:
        tests, seconds = costs[module]
        if predict(total + seconds, len(kept) + 1, width, overhead) <= target:
            kept.append(module)
            total += seconds
        else:
            dropped[module] = (tests, round(seconds, 1))
    whole = sum(seconds for _, seconds in costs.values())
    return Fit(
        kept=kept,
        dropped=dict(sorted(dropped.items())),
        forced=forced,
        predicted=round(predict(total, len(kept), width, overhead), 1),
        whole=round(predict(whole, len(costs), width, overhead), 1),
    )
