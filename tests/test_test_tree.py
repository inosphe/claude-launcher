"""The test tree and the gate's run modes (claunch-ce872).

``src/claude_launcher/test_tree.py`` decides which mode ``tools/changed_tests.py``
runs in and, in ``sampling``, which tests the first pass runs and what the
second pass expands to. The cases pin the parts a reader cannot check by
running the gate once:

* the mode order: command line, then ``CLAUNCH_TEST_MODE``, then ``full``
  under ``CI``, else ``sampling`` -- and a misspelt mode is an error;
* a module no declaration names still has a node, so the tree covers the
  suite;
* the sample is a function of the seed and the node ids, every module runs at
  least one test, and importance moves the share;
* a failure expands to its own module, the selection's modules of its node,
  and every module of a declared node it reaches (below it, depending on it);
  a derived (file-prefix) node does not widen past the selection
  (claunch-bq56v);
* a sampled receipt never answers for a partial run, and a partial key is the
  key every receipt on disk was filed under.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from claude_launcher import test_tiers, test_tree

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "changed_tests.py"


def _load():
    spec = importlib.util.spec_from_file_location("changed_tests_tt", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changed_tests = _load()


# -- mode -----------------------------------------------------------------


@pytest.mark.parametrize(
    "cli, env, want",
    [
        ("partial", {"CLAUNCH_TEST_MODE": "full", "CI": "true"}, ("partial", "cli")),
        (None, {"CLAUNCH_TEST_MODE": "Partial", "CI": "true"}, ("partial", "env")),
        (None, {"CI": "true"}, ("full", "ci")),
        (None, {"CI": "1"}, ("full", "ci")),
        (None, {"CI": "false"}, ("sampling", "default")),
        (None, {"CI": ""}, ("sampling", "default")),
        (None, {}, ("sampling", "default")),
    ],
)
def test_mode_order(cli, env, want):
    assert test_tree.resolve_mode(cli, env) == want


def test_a_misspelt_mode_is_an_error_not_a_fallback():
    with pytest.raises(ValueError, match="names no mode"):
        test_tree.resolve_mode(None, {"CLAUNCH_TEST_MODE": "ful", "CI": "true"})


def test_gate_flags_map_to_modes():
    """``--sampling``/``--no-sampling``/``--full`` are the three modes, and exclusive."""
    for flag, mode in (("--sampling", "sampling"), ("--no-sampling", "partial"), ("--full", "full")):
        assert flag in SCRIPT.read_text(encoding="utf-8")
        assert test_tree.resolve_mode(mode, {})[0] == mode
    with pytest.raises(SystemExit):
        changed_tests.main(["--full", "--no-sampling", "--list"])


def test_gate_refuses_a_misspelt_env_mode(monkeypatch, capsys):
    monkeypatch.setenv("CLAUNCH_TEST_MODE", "sample")
    assert changed_tests.main(["--list"]) == changed_tests.CANNOT_TELL
    assert "names no mode" in capsys.readouterr().out


# -- tree -----------------------------------------------------------------


DECL = {
    "nodes": [
        {
            "name": "cflow",
            "modules": ["tests/test_cflow_*.py"],
            "importance": "high",
            "children": [
                {"name": "cflow-rail", "modules": ["tests/test_cflow_rail*.py"]},
            ],
        },
        {"name": "web", "modules": ["tests/test_web_*.py"], "depends": ["cflow-rail"]},
        {"name": "gates", "modules": ["tests/test_gate.py"], "importance": "critical",
         "smoke": ["tests/test_gate.py::test_smoke*"]},
    ]
}


def test_deepest_declared_node_wins_and_undeclared_modules_are_derived():
    tree = test_tree.parse_tree(DECL)
    assert tree.node_for("tests/test_cflow_rail_x.py").name == "cflow-rail"
    assert tree.node_for("tests/test_cflow_store.py").name == "cflow"
    derived = tree.node_for("tests\\test_mesh_wire.py")
    assert (derived.name, derived.derived, derived.importance) == ("mesh", True, "normal")


def test_declaration_errors_are_named():
    with pytest.raises(ValueError, match="unknown node 'nope'"):
        test_tree.parse_tree({"nodes": [{"name": "a", "depends": ["nope"]}]})
    with pytest.raises(ValueError, match="importance"):
        test_tree.parse_tree({"nodes": [{"name": "a", "importance": "urgent"}]})
    with pytest.raises(ValueError, match="declared twice"):
        test_tree.parse_tree({"nodes": [{"name": "a"}, {"name": "a"}]})


def test_the_repository_declaration_parses_and_names_real_modules():
    tree = test_tree.load_tree(ROOT)
    on_disk = set(test_tree.repo_modules(ROOT))
    for node in tree.nodes.values():
        for pattern in node.modules:
            assert any(
                __import__("fnmatch").fnmatchcase(m, pattern) for m in on_disk
            ), f"{node.name}: {pattern} matches no test module"


def test_without_a_declaration_every_module_is_derived(tmp_path):
    assert test_tree.load_tree(tmp_path).nodes == {}


# -- sample ---------------------------------------------------------------


def _ids(module, n):
    return [f"{module}::test_{i:03d}" for i in range(n)]


def test_sample_is_deterministic_per_seed_and_moves_with_it():
    tree = test_tree.parse_tree(DECL)
    ids = _ids("tests/test_mesh_a.py", 40)
    a = test_tree.sample(ids, tree, rate=0.25, seed="s1").picked
    b = test_tree.sample(ids, tree, rate=0.25, seed="s1").picked
    c = test_tree.sample(ids, tree, rate=0.25, seed="s2").picked
    assert a == b
    assert a != c
    # first test is the representative; ceil(39 * 0.25) = 10 more
    assert ids[0] in a and len(a) == 11
    assert a == [n for n in ids if n in set(a)]   # collection order kept


def test_importance_sets_the_share():
    tree = test_tree.parse_tree(DECL)
    high = test_tree.sample(_ids("tests/test_cflow_store.py", 41), tree, rate=0.25, seed="x")
    normal = test_tree.sample(_ids("tests/test_mesh_a.py", 41), tree, rate=0.25, seed="x")
    critical = test_tree.sample(_ids("tests/test_gate.py", 41), tree, rate=0.25, seed="x")
    assert len(high.picked) == 1 + 20       # rate doubled
    assert len(normal.picked) == 1 + 10
    assert critical.complete


def test_declared_smoke_tests_are_the_representatives():
    tree = test_tree.parse_tree({"nodes": [
        {"name": "g", "modules": ["tests/test_g.py"], "smoke": ["tests/test_g.py::test_smoke*"],
         "importance": "low"},
    ]})
    ids = _ids("tests/test_g.py", 10) + ["tests/test_g.py::test_smoke_a", "tests/test_g.py::test_smoke_b"]
    picked = test_tree.sample(ids, tree, rate=0.0, seed="x").picked
    assert picked == ["tests/test_g.py::test_smoke_a", "tests/test_g.py::test_smoke_b"]


def test_every_module_runs_at_least_one_test():
    tree = test_tree.Tree()
    ids = _ids("tests/test_a.py", 3) + _ids("tests/test_b.py", 1)
    smp = test_tree.sample(ids, tree, rate=0.0, seed="x")
    assert {test_tree.module_of(n) for n in smp.picked} == {"tests/test_a.py", "tests/test_b.py"}
    assert smp.modules["tests/test_a.py"] == ("a", 1, 3)


# -- expansion ------------------------------------------------------------


def test_failure_expands_to_children_and_dependents():
    """Declared nodes keep their whole reach, inside the selection or not."""
    tree = test_tree.parse_tree(DECL)
    modules = [
        "tests/test_cflow_store.py", "tests/test_cflow_rail_x.py",
        "tests/test_web_rail.py", "tests/test_mesh_a.py", "tests/test_gate.py",
    ]
    nodes, mods, rules = test_tree.narrow_expansion(
        ["tests/test_cflow_store.py::test_x"], tree,
        ["tests/test_cflow_store.py"], modules,
    )
    # cflow failed: its child cflow-rail, and web which depends on cflow-rail
    assert nodes == ["cflow", "cflow-rail", "web"]
    assert mods == ["tests/test_cflow_rail_x.py", "tests/test_cflow_store.py", "tests/test_web_rail.py"]
    assert rules == {
        "tests/test_cflow_rail_x.py": "declared",
        "tests/test_cflow_store.py": "failed",
        "tests/test_web_rail.py": "declared",
    }


def test_a_leaf_failure_does_not_widen_to_its_parent():
    tree = test_tree.parse_tree(DECL)
    nodes, mods, _ = test_tree.narrow_expansion(
        ["tests/test_web_rail.py::test_y"], tree, ["tests/test_web_rail.py"],
        ["tests/test_web_rail.py", "tests/test_cflow_store.py"],
    )
    assert nodes == ["web"] and mods == ["tests/test_web_rail.py"]


# The three cases claunch-bq56v names. ``daemon`` is a derived node here: no
# declaration names ``tests/test_daemon_*.py``, so its node is the prefix.
_DAEMON = ["tests/test_daemon_a.py", "tests/test_daemon_b.py", "tests/test_daemon_c.py"]


def test_a_same_prefix_module_outside_the_selection_stays_out():
    tree = test_tree.parse_tree(DECL)
    nodes, mods, _ = test_tree.narrow_expansion(
        ["tests/test_daemon_a.py::test_x"], tree,
        ["tests/test_daemon_a.py"], _DAEMON + ["tests/test_mesh_a.py"],
    )
    assert nodes == ["daemon"]
    assert mods == ["tests/test_daemon_a.py"]


def test_the_failing_module_and_selected_modules_of_its_node_come_in():
    tree = test_tree.parse_tree(DECL)
    selection = ["tests/test_daemon_a.py", "tests/test_daemon_b.py", "tests/test_mesh_a.py"]
    nodes, mods, rules = test_tree.narrow_expansion(
        ["tests/test_daemon_a.py::test_x"], tree, selection,
        _DAEMON + ["tests/test_mesh_a.py"],
    )
    assert mods == ["tests/test_daemon_a.py", "tests/test_daemon_b.py"]
    assert rules == {
        "tests/test_daemon_a.py": "failed",
        "tests/test_daemon_b.py": "selection-node",
    }
    # A failing module outside the module list (and the selection) still runs.
    _, mods, rules = test_tree.narrow_expansion(
        ["tools/test_x.py::test_y"], tree, [], _DAEMON,
    )
    assert mods == ["tools/test_x.py"] and rules == {"tools/test_x.py": "failed"}


def test_a_critical_declared_node_keeps_every_module():
    """A declared critical node runs whole in pass 2, selected or not."""
    tree = test_tree.parse_tree({"nodes": [
        {"name": "gates", "importance": "critical",
         "modules": ["tests/test_gate.py", "tests/test_sweep.py"]},
    ]})
    nodes, mods, rules = test_tree.narrow_expansion(
        ["tests/test_gate.py::test_x"], tree, ["tests/test_gate.py"],
        ["tests/test_gate.py", "tests/test_sweep.py", "tests/test_gate_other.py"],
    )
    assert nodes == ["gates"]
    assert mods == ["tests/test_gate.py", "tests/test_sweep.py"]
    assert rules["tests/test_sweep.py"] == "declared"


def test_the_repository_tree_keeps_its_critical_nodes_whole():
    """The real declaration: a failure in one test-gates module runs them all."""
    tree = test_tree.load_tree(ROOT)
    every = test_tree.repo_modules(ROOT)
    gates = sorted(m for m in every if tree.node_for(m).name == "test-gates")
    assert len(gates) > 1
    _, mods, _ = test_tree.narrow_expansion(
        ["tests/test_sweep.py::test_x"], tree, ["tests/test_sweep.py"], every,
    )
    assert mods == gates


def _conditional(when=("tools/gate.py",), changed=None):
    node = {"name": "gates", "modules": ["tests/test_gate.py"], "importance": "critical"}
    if when is not None:
        node["when_changed"] = list(when)
    return test_tree.parse_tree({"nodes": [node]}, changed)


@pytest.mark.parametrize("changed, in_force", [
    (["tools/gate.py"], True),                       # the gate's code changed
    (["tests/test_gate.py"], True),                  # one of its own modules
    (["src/web/app.js"], False),                     # an unrelated change
    ([], False),
    (None, True),                                    # paths unknown: fail closed
])
def test_when_changed_makes_critical_depend_on_the_change(changed, in_force):
    tree = _conditional(changed=changed)
    assert tree.critical == {"gates": in_force}
    assert tree.node_for("tests/test_gate.py").importance == (
        "critical" if in_force else "normal")
    smp = test_tree.sample(_ids("tests/test_gate.py", 41), tree, rate=0.25, seed="x")
    assert smp.complete is in_force


def test_when_changed_matches_globs():
    assert _conditional(["tools/gate_*.py"], ["tools/gate_b.py"]).critical == {"gates": True}
    assert _conditional(["tools/gate_*.py"], ["tools/other.py"]).critical == {"gates": False}


def test_a_critical_node_without_when_changed_is_critical_for_any_change():
    tree = _conditional(when=None, changed=["src/web/app.js"])
    assert tree.critical == {"gates": True}
    assert tree.node_for("tests/test_gate.py").importance == "critical"


@pytest.mark.parametrize("node", [
    {"name": "n", "modules": ["tests/test_n.py"], "importance": "high",
     "when_changed": ["tools/n.py"]},
    {"name": "n", "modules": ["tests/test_n.py"], "importance": "critical",
     "when_changed": []},
    {"name": "n", "modules": ["tests/test_n.py"], "importance": "critical",
     "when_changed": "tools/n.py"},
])
def test_when_changed_is_a_non_empty_list_on_a_critical_node(node):
    with pytest.raises(ValueError, match="when_changed"):
        test_tree.parse_tree({"nodes": [node]}, ["tools/n.py"])


@pytest.mark.parametrize("changed, gates", [
    (["src/claude_launcher/web/static/app.js"], False),
    (["src/claude_launcher/daemon/beads.py", "tests/test_daemon_beads.py"], False),
    (["tools/changed_tests.py"], True),
    # The verdict lives in the package; tools/merge_ready.py is only its
    # entry point (claunch-ll42g), so a verdict change touches this file alone.
    (["src/claude_launcher/gates/merge_ready.py"], True),
    (["src/claude_launcher/test_tree.py"], True),
    (["tests/test_tree.yaml"], True),
    (["tests/test_merge_ready.py"], True),
    (None, True),
])
def test_the_repository_gate_node_is_critical_only_for_a_gate_change(changed, gates):
    """claunch-hnv43: the gate's tests run in full when the change touches the
    gate, and are sampled otherwise. The timeline node stays unconditional."""
    tree = test_tree.load_tree(ROOT, changed)
    assert tree.critical == {"test-gates": gates, "timeline": True}


# -- receipts -------------------------------------------------------------


def test_partial_key_is_unchanged_and_sampling_key_differs():
    files = ["tests/test_a.py", "tests/test_b.py"]
    legacy = changed_tests.selection_key(files)
    assert changed_tests.selection_key(files, (), "") == legacy
    sampled = changed_tests.selection_key(files, (), changed_tests.sampling_variant(0.25, None))
    full = changed_tests.selection_key(files, (), "full")
    assert len({legacy, sampled, full}) == 3
    assert changed_tests.sampling_variant(0.25, None) != changed_tests.sampling_variant(0.5, None)


def test_a_sampled_receipt_does_not_answer_for_a_partial_run(tmp_path):
    import json

    files = ["tests/test_a.py"]
    variant = changed_tests.sampling_variant(0.25, None)
    path = changed_tests.receipt_path(ROOT, "t" * 40, files, tmp_path, (), variant)
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {"tree": "t" * 40, "selection": files, "deselected": [],
               "exit_code": 0, "variant": variant}
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert changed_tests.find_receipt(ROOT, "t" * 40, files, tmp_path, (), variant)
    assert changed_tests.find_receipt(ROOT, "t" * 40, files, tmp_path, ()) is None
    # even under the partial key's file name, a body that says sampling is refused
    legacy = changed_tests.receipt_path(ROOT, "t" * 40, files, tmp_path, ())
    legacy.write_text(json.dumps(receipt), encoding="utf-8")
    assert changed_tests.find_receipt(ROOT, "t" * 40, files, tmp_path, ()) is None


def test_sampled_pass_hands_pytest_an_argsfile():
    cmd = changed_tests.build_command(
        ["tests/test_a.py", "tests/test_b.py"], basetemp="bt", args=["@x.args"], units=2,
    )
    assert "@x.args" in cmd and "tests/test_a.py" not in cmd
    assert cmd[cmd.index("-n") + 1] == "2"
    full = changed_tests.build_command(
        ["tests"], basetemp="bt", with_tail=True, units=changed_tests.MAX_WORKERS,
    )
    # ``full`` lifts the tail but still leaves the browser harnesses to the
    # separate job (claunch-ry8in); only the T2 sweep runs with no ``-m``.
    assert full[full.index("-m") + 1] == test_tiers.LIFTED_EXPR
    assert full[full.index("-n") + 1] == str(changed_tests.MAX_WORKERS)


# -- the time budget (claunch-hnv43) -----------------------------------------


@pytest.mark.parametrize(
    "cli, env, expected",
    [
        (None, {}, (test_tree.DEFAULT_BUDGET, "default")),
        (None, {"CLAUNCH_TEST_BUDGET": "120"}, (120.0, "env")),
        (90.0, {"CLAUNCH_TEST_BUDGET": "120"}, (90.0, "cli")),
        (0.0, {"CLAUNCH_TEST_BUDGET": "120"}, (None, "cli")),
        (None, {"CLAUNCH_TEST_BUDGET": "off"}, (None, "env")),
        (None, {"CLAUNCH_TEST_BUDGET": "0"}, (None, "env")),
    ],
)
def test_the_budget_follows_the_command_line_then_the_environment(cli, env, expected):
    assert test_tree.resolve_budget(cli, env) == expected


@pytest.mark.parametrize("cli, env", [(-1.0, {}), (None, {"CLAUNCH_TEST_BUDGET": "five"}),
                                      (None, {"CLAUNCH_TEST_BUDGET": "-3"})])
def test_a_budget_that_is_not_seconds_is_an_error(cli, env):
    with pytest.raises(ValueError):
        test_tree.resolve_budget(cli, env)


def _declared(critical=()):
    return test_tree.parse_tree({"nodes": [
        {"name": f"n{i}", "modules": [m], "importance": "critical"}
        for i, m in enumerate(critical)
    ]})


def test_fit_keeps_critical_modules_past_the_target():
    costs = {"tests/test_gate.py": (10, 500.0), "tests/test_a.py": (2, 5.0)}
    fit = test_tree.fit_budget(
        costs, _declared(["tests/test_gate.py"]), target=100, width=1,
        overhead=0, seed="s",
    )
    assert fit.kept[0] == "tests/test_gate.py" and fit.forced == ["tests/test_gate.py"]
    assert fit.dropped == {"tests/test_a.py": (2, 5.0)}, "nothing fits beside it"
    assert fit.predicted == 500.0 and fit.whole == 505.0


def test_fit_skips_a_module_that_does_not_fit_and_keeps_smaller_ones_after_it():
    costs = {"tests/test_big.py": (40, 90.0), "tests/test_a.py": (4, 20.0),
             "tests/test_b.py": (4, 20.0)}
    rank = {"tests/test_a.py": 0, "tests/test_big.py": 1, "tests/test_b.py": 2}
    fit = test_tree.fit_budget(costs, _declared(), target=60, width=1, overhead=10,
                               seed="s", rank=rank)
    assert fit.kept == ["tests/test_a.py", "tests/test_b.py"]
    assert fit.dropped == {"tests/test_big.py": (40, 90.0)}
    assert fit.predicted == 50.0


def test_fit_spreads_the_seconds_over_the_width_it_will_run_with():
    costs = {f"tests/test_{c}.py": (1, 40.0) for c in "abcd"}
    narrow = test_tree.fit_budget(costs, _declared(), target=100, width=1, overhead=0, seed="s")
    wide = test_tree.fit_budget(costs, _declared(), target=100, width=4, overhead=0, seed="s")
    assert len(narrow.kept) == 2 and len(wide.kept) == 4
    assert wide.predicted == 40.0


def test_fit_is_the_same_for_a_seed_and_moves_with_it():
    costs = {f"tests/test_{i:02d}.py": (1, 10.0) for i in range(20)}
    one = test_tree.fit_budget(costs, _declared(), target=50, width=1, overhead=0, seed="a")
    again = test_tree.fit_budget(costs, _declared(), target=50, width=1, overhead=0, seed="a")
    other = test_tree.fit_budget(costs, _declared(), target=50, width=1, overhead=0, seed="b")
    assert one.kept == again.kept and len(one.kept) == 5
    assert set(one.kept) != set(other.kept)


def test_fit_keeps_the_callers_keep_whatever_it_costs():
    costs = {"tests/test_failed.py": (30, 300.0), "tests/test_other.py": (1, 1.0)}
    fit = test_tree.fit_budget(costs, _declared(), target=10, width=1, overhead=0,
                               seed="s", keep=["tests/test_failed.py"])
    assert fit.kept == ["tests/test_failed.py"]
    assert list(fit.dropped) == ["tests/test_other.py"]


def test_the_package_file_of_every_checkout_only_gate_is_declared_in_test_gates():
    """claunch-ll42g: a gate that runs through a checkout's ``tools/`` entry
    point keeps its verdict in ``src/claude_launcher/gates/<module>.py``. A
    change to that file alone is a gate change, so it must be in test-gates'
    ``when_changed`` or the gate's own tests are sampled."""
    import yaml

    from claude_launcher import cli_gate

    root = Path(__file__).resolve().parents[1]
    tree = yaml.safe_load((root / "tests" / "test_tree.yaml").read_text(encoding="utf-8"))
    declared = next(n for n in tree["nodes"] if n["name"] == "test-gates")["when_changed"]
    for module in cli_gate.CHECKOUT_ONLY:
        assert f"src/claude_launcher/gates/{module}.py" in declared, module
        assert f"tools/{module}.py" in declared, module
