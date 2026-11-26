"""The test tiers leave no test unrun (claunch-ov4zr).

T0 and T1 run ``-m "not slow_tail"``; T2 (the sweep) runs ``-m "not browser"``
(claunch-x221m), and the browser harnesses are judged after landing by
``tools/browser_job.py --post-landing``. The tiers are only safe if every
collected test is in exactly one of "core" and "tail", and the sweep's
command filters nothing but ``browser``. These checks read the
session's own collected items (``request.session.items``), so under a full
sweep they cover the whole suite and under a targeted run the selected modules.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _pytest.mark.expression import Expression

from claude_launcher import test_tiers

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _names(item) -> set:
    return {m.name for m in item.iter_markers()}


def _selected_by(expr: str, items) -> set:
    compiled = Expression.compile(expr)
    return {i.nodeid for i in items if compiled.evaluate(lambda n, i=i: n in _names(i))}


def test_every_collected_test_is_in_exactly_one_of_core_and_tail(request):
    items = request.session.items
    everything = {i.nodeid for i in items}
    core = _selected_by(test_tiers.CORE_EXPR, items)
    tail = _selected_by(test_tiers.TAIL_MARKER, items)
    assert core | tail == everything
    assert not core & tail
    assert len(core) + len(tail) == len(everything) == len(items)


def test_every_source_marker_puts_the_test_in_the_tail(request):
    tail = _selected_by(test_tiers.TAIL_MARKER, request.session.items)
    marked = {
        i.nodeid for i in request.session.items
        if set(test_tiers.SOURCE_MARKERS) & _names(i)
    }
    assert marked <= tail
    # and the tail holds nothing that is not marked at its source
    assert tail <= marked


def test_the_tail_marker_is_registered(pytestconfig):
    registered = {line.split(":", 1)[0].strip() for line in pytestconfig.getini("markers")}
    assert {test_tiers.TAIL_MARKER, *test_tiers.SOURCE_MARKERS} <= registered


def test_the_sweep_command_filters_only_the_browser_marker():
    sweep = _load("sweep")
    marks = re.findall(r"(?:^|\s)-m\s+\"([^\"]*)\"", sweep.DEFAULT_COMMAND)
    assert marks == [test_tiers.SWEEP_EXPR], sweep.DEFAULT_COMMAND
    assert len(re.findall(r"(?:^|\s)-m\b|--markers?\b", sweep.DEFAULT_COMMAND)) == 1
    assert test_tiers.TAIL_MARKER not in sweep.DEFAULT_COMMAND
    # The value the sweep falls back to under an older installed package.
    assert test_tiers.SWEEP_EXPR == f"not {test_tiers.BROWSER_MARKER}" == "not browser"


def test_the_sweep_expression_drops_only_the_browser_harnesses(request):
    """The sweep keeps the tail's other markers: it is still the only run
    that covers ``worktree`` and ``slow_shim``."""
    items = request.session.items
    swept = _selected_by(test_tiers.SWEEP_EXPR, items)
    dropped = {i.nodeid for i in items} - swept
    # What the sweep drops must be the harnesses and nothing else: a test
    # marked ``browser`` that is not a harness would be run by no tier, since
    # ``tools/browser_job.py --post-landing`` runs only ``BROWSER_CHECKS``.
    assert dropped == {i.nodeid for i in items if test_tiers.BROWSER_MARKER in _names(i)}
    assert all(HARNESS_NODE in n for n in dropped), sorted(
        n for n in dropped if HARNESS_NODE not in n)
    other_tail = {
        i.nodeid for i in items
        if {"worktree", "slow_shim"} & _names(i) and test_tiers.BROWSER_MARKER not in _names(i)
    }
    assert other_tail <= swept


#: The one test that carries ``browser``: each parameter is one harness of
#: ``BROWSER_CHECKS``, which is what the post-landing job runs.
HARNESS_NODE = "tests/test_web_topology.py::test_browser_harness["

_BROWSER_DECORATOR = re.compile(
    rf"^\s*(?:@pytest\.mark\.{test_tiers.BROWSER_MARKER}\b"
    rf"|pytestmark\b.*\bmark\.{test_tiers.BROWSER_MARKER}\b)", re.M)


def test_only_the_harness_test_carries_the_browser_marker():
    """The sweep's ``-m "not browser"`` is safe only while ``browser`` marks
    the harnesses alone (claunch-x221m review). This reads the source rather
    than the session, so it holds under a targeted run that did not collect
    ``tests/test_web_topology.py``."""
    found = {
        str(path.relative_to(ROOT)).replace("\\", "/"): len(_BROWSER_DECORATOR.findall(
            path.read_text(encoding="utf-8")))
        for path in (ROOT / "tests").rglob("*.py")
    }
    assert {p: n for p, n in found.items() if n} == {"tests/test_web_topology.py": 1}


def test_the_sweep_receipt_record_reads_the_expression_off_the_command():
    sweep = _load("sweep")
    rec = test_tiers.sweep_browser_record(sweep.default_command("s9"))
    assert rec == {"excluded": True, "expr": "not browser",
                   "judged_by": "tools/browser_job.py --post-landing"}
    for command in ("pytest tests -q", 'pytest -m "not browser and x"', "pytest -m not browser", None):
        assert test_tiers.sweep_browser_record(command)["excluded"] is False, command


def test_the_targeted_tiers_pass_the_core_expression_and_the_flag_lifts_it():
    ct = _load("changed_tests")
    default = ct.build_command(["tests/test_x.py"], basetemp="b")
    assert default[default.index("-m") + 1] == test_tiers.CORE_EXPR
    lifted = ct.build_command(["tests/test_x.py"], basetemp="b", with_tail=True)
    assert lifted[lifted.index("-m") + 1] == test_tiers.LIFTED_EXPR


def _marker_expr(cmd) -> str:
    assert cmd.count("-m") == 1, cmd
    return cmd[cmd.index("-m") + 1]


def _selects(expr: str, markers) -> bool:
    return Expression.compile(expr).evaluate(lambda n: n in set(markers))


@pytest.mark.parametrize("with_tail", [False, True])
@pytest.mark.parametrize("extra", [{}, {"units": 4}, {"args": ["@picked.txt"]}])
def test_no_landing_command_selects_a_browser_harness(with_tail, extra):
    """claunch-ry8in: a landing run never judges with the browser harnesses.

    Every command ``changed_tests`` can build -- core, lifted (``--with-tail``,
    a harness promotion, ``full``), sampled -- carries one ``-m`` and that
    expression rejects a harness's markers. Evaluated with pytest's own
    expression parser, so a spelling that pytest reads differently fails here.
    """
    ct = _load("changed_tests")
    cmd = ct.build_command(["tests/test_web_topology.py"], basetemp="b",
                           with_tail=with_tail, **extra)
    expr = _marker_expr(cmd)
    harness = {test_tiers.BROWSER_MARKER, test_tiers.TAIL_MARKER, "parametrize"}
    assert not _selects(expr, harness), f"{expr!r} selects a browser harness"
    assert _selects(expr, set()), f"{expr!r} drops an unmarked test"


def test_a_lifted_tail_brings_back_the_other_slow_markers():
    """The promotion still pays for ``worktree`` and ``slow_shim`` (claunch-swoah)."""
    for marker in test_tiers.SOURCE_MARKERS:
        markers = {marker, test_tiers.TAIL_MARKER}
        expected = marker != test_tiers.BROWSER_MARKER
        assert _selects(test_tiers.LIFTED_EXPR, markers) is expected, marker
        assert not _selects(test_tiers.CORE_EXPR, markers), marker


def test_the_browser_marker_is_a_source_marker():
    assert test_tiers.BROWSER_MARKER in test_tiers.SOURCE_MARKERS
    assert test_tiers.LANDING_EXPRS == (test_tiers.CORE_EXPR, test_tiers.LIFTED_EXPR)


def test_the_browser_record_is_owed_only_by_a_harness_change():
    """The receipt field: never run here; ``required`` follows the change."""
    owed = test_tiers.browser_record(["src/claude_launcher/web/static/app.js"])
    assert owed == {"run": False, "reason": "separate job", "required": True,
                    "job": "tools/browser_job.py",
                    "command": "uv run --no-sync python tools/browser_job.py"}
    assert test_tiers.browser_record(["tools/changed_tests.py"])["required"] is False
    unknown = test_tiers.browser_record(None)
    assert unknown["required"] is None and unknown["run"] is False


def test_browser_harness_nodes_are_all_in_the_tail(request):
    """The marker axis: a harness is slow, so the tail holds it.

    This used to be the only statement about harnesses, and it is still true --
    ``SOURCE_MARKERS`` did not move. What changed is that it is no longer the
    whole story: a round that edits a harness promotes the tail into the run
    itself (``test_a_harness_change_promotes_the_tail``), so "the harnesses
    are in the tail" and "the harnesses did not run" stopped being the same
    sentence. Both are pinned, apart, so neither can be mistaken for the other
    (claunch-swoah).

    Selection may omit harnesses via paths, sampling or --deselect. Registry
    completeness is checked by test_every_harness_is_registered, against the
    registry itself, independently of which items this run selected.
    """
    harnesses = [i for i in request.session.items if "::test_browser_harness[" in i.nodeid]
    assert all(test_tiers.is_tail(_names(i)) for i in harnesses)


def _harness_request(markers):
    item = SimpleNamespace(
        nodeid="tests/test_web_topology.py::test_browser_harness[one_browser.cjs]",
        iter_markers=lambda: [SimpleNamespace(name=name) for name in markers],
    )
    return SimpleNamespace(session=SimpleNamespace(items=[item]))


def test_browser_tail_check_accepts_a_selected_subset():
    test_browser_harness_nodes_are_all_in_the_tail(_harness_request(["browser"]))


@pytest.mark.parametrize("markers", [[], ["unit"]])
def test_browser_tail_check_rejects_a_harness_outside_the_tail(markers):
    with pytest.raises(AssertionError):
        test_browser_harness_nodes_are_all_in_the_tail(_harness_request(markers))


def test_a_harness_change_promotes_the_tail():
    """The selection axis: the tail is lifted, and only for a harness change.

    The exceptions to "the tail is left to the sweep" come from the change, not
    from the markers -- which is why they are asserted here rather than by
    touching ``SOURCE_MARKERS``. A round that edited no harness must not pay
    the 86-test tail, and a round that edited one must not pass without it.
    """
    assert test_tiers.promotes_tail(["tests/web/gateaside_browser.cjs"])
    assert test_tiers.promotes_tail(["tests/test_web_topology.py"])
    assert test_tiers.promotes_tail(
        ["src/claude_launcher/web/static/app.js"]
    ), "the harnesses boot the static assets; editing them reaches the tail"
    # A run in which some other file came first is still promoted.
    assert test_tiers.promotes_tail(
        ["src/claude_launcher/daemon/api.py", "tests/web/x_check.js"]
    )
    assert not test_tiers.promotes_tail([])
    assert not test_tiers.promotes_tail(["tools/changed_tests.py"])
    assert not test_tiers.promotes_tail(
        ["tests/test_web_topology_helpers.py"]
    ), "a prefix of the module name is not the module"
    assert not test_tiers.promotes_tail(
        ["docs/web/harness-notes.md"]
    ), "the word in a path is not the path"


def test_the_tail_variant_says_what_the_name_cannot():
    """The receipt key holds the mode and the tail as two fields, not one.

    ``full`` and ``sampling`` are answers about *how much* ran; the tail is an
    answer about *what*. Overwriting one with the other would let a whole-suite
    run and a ``--with-tail`` partial run share a key -- a sampled green
    answering for a run of everything, which is the failure ``selection_key``
    exists to prevent (claunch-ce872).
    """
    ct = _load("changed_tests")
    core = ct.selection_key(["tests/test_a.py"])
    tailed = ct.selection_key(["tests/test_a.py"], variant=test_tiers.TAIL_VARIANT)
    full = ct.selection_key(["tests/test_a.py"], variant="full")
    sampled = ct.selection_key(["tests/test_a.py"], variant="sampling:0.3")
    # A harness-promoted sampling run is still a sample (claunch-3j2lj.1): its
    # own key, neither the sample's nor the promoted-whole run's.
    promoted_sample = ct.selection_key(
        ["tests/test_a.py"], variant=ct.receipt_variant("sampling", "sampling:0.3", True)
    )
    assert len({core, tailed, full, sampled, promoted_sample}) == 5


def test_the_promoted_tail_expression_is_what_lifting_adds():
    """Collection of the tail a promoted sample runs in full: the lifted
    expression minus the core one, so ``browser`` stays out of it too."""
    assert test_tiers.PROMOTED_TAIL_EXPR == (
        f"{test_tiers.TAIL_MARKER} and not {test_tiers.BROWSER_MARKER}"
    )
    assert test_tiers.PROMOTED_TAIL_EXPR not in test_tiers.LANDING_EXPRS, (
        "a collection expression, never a landing run's -m"
    )


def test_the_source_markers_are_exactly_the_documented_three():
    assert test_tiers.SOURCE_MARKERS == ("worktree", "slow_shim", "browser")
    for marker in test_tiers.SOURCE_MARKERS:
        assert test_tiers.is_tail([marker])
    assert not test_tiers.is_tail(["unit", "asyncio"])


def test_the_collection_command_keeps_the_selection_and_lifts_the_filter():
    """What ``collect_without_core_filter`` hands pytest, not what reads it.

    Its only caller (``selection_is_all_tail``) reads the exit status, so this
    pins the properties that decide *what is collected*: the same paths, the
    same ``--deselect``, no ``-m`` core expression and no xdist width. The
    trailing ``--collect-only`` is here because pytest needs it; its position
    and the doubled ``-q`` are not part of any consumer's contract and are not
    asserted.
    """
    ct = _load("changed_tests")
    cmd = ct.build_command(
        ["tests/test_a.py", "tests/test_b.py"], basetemp="b", deselect=("tests/test_a.py::t",)
    )
    out = ct.collect_without_core_filter(cmd)
    assert "-m" not in out and test_tiers.CORE_EXPR not in out and "-n" not in out
    assert "--collect-only" in out
    assert {"tests/test_a.py", "tests/test_b.py", "--deselect", "tests/test_a.py::t"} <= set(out)
    lifted = ct.collect_without_core_filter(
        ct.build_command(["tests/test_a.py", "tests/test_b.py"], basetemp="b", with_tail=True)
    )
    assert "-m" not in lifted and test_tiers.LIFTED_EXPR not in lifted


def _run_tier(tmp_path, body: str, extra=(), expr=test_tiers.CORE_EXPR):
    """run_and_record over a throwaway repo, with the tier's real ``-m`` filter.

    It returns 0 for a pass and 1 for anything else, pytest's exit 5 included.
    """
    ct = _load("changed_tests")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    slow_tail\n    browser\n", encoding="utf-8"
    )
    (tmp_path / "test_t.py").write_text(body, encoding="utf-8")
    cmd = [sys.executable, "-m", "pytest", "test_t.py", "-q", "-p", "no:cacheprovider",
           "-m", expr, *extra, f"--basetemp={tmp_path / 'bt'}"]
    code = ct.run_and_record(tmp_path, ["test_t.py"], cmd, "t" * 40, "master", tmp_path / "r")
    return code


def test_a_selection_that_is_all_tail_is_this_tiers_empty_answer(tmp_path):
    body = "import pytest\n@pytest.mark.slow_tail\ndef test_slow():\n    pass\n"
    assert _run_tier(tmp_path, body) == 0


def test_a_selection_with_no_tests_at_all_still_fails(tmp_path):
    assert _run_tier(tmp_path, "x = 1\n") == 1


def test_a_lifted_selection_of_only_harnesses_is_an_empty_answer(tmp_path):
    """A promoted run whose selection is all browser collects nothing (claunch-ry8in).

    That is the same empty answer as an all-tail selection under the core
    filter, not a failure: the harnesses belong to the separate job.
    """
    body = "import pytest\n@pytest.mark.browser\ndef test_harness():\n    pass\n"
    assert _run_tier(tmp_path, body, expr=test_tiers.LIFTED_EXPR) == 0
    assert _run_tier(tmp_path, "x = 1\n", expr=test_tiers.LIFTED_EXPR) == 1


def test_a_deselect_that_removes_every_core_test_still_fails(tmp_path):
    body = "def test_core():\n    pass\n"
    assert _run_tier(tmp_path, body, extra=("--deselect", "test_t.py::test_core")) == 1
