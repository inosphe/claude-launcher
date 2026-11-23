"""A landing gate older than its target does not decide the landing (claunch-az237.10).

The case (th-35d04f, s7396, claunch-h1gi4.3): a worktree cut at
``9eb548a63``, before the browser job left the landing gate, kept running its
own copy of ``tools/merge_ready.py`` -- and that copy kept answering ``6``
("browser job: no receipt"), a code master had already retired. A person was
asked to skip it three times; one rebase made it ``0``. Separately, a
``git push -u`` pointed the branch's upstream at its own remote copy, and every
gate reading ``@{upstream}`` as the integration target then answered ``2``.

What is pinned here:

* ``--deps`` is the gate's own list of the files its verdict reads -- read out
  of ``sys.modules`` after loading every branch of the verdict path, not kept
  by hand (1, 2, 3), and complete without an outside package installed (8).
* The stale-gate check: the target changed a file in that set and the branch
  did not -> ``3``; after the rebase it is quiet (4).
* An upstream that is the branch's own remote copy is refused with the cause
  and the command that puts it back, by both gates (5).
* ``align`` sends ``3`` and the retired codes to ``rebase``, and stops ``2`` and
  any undeclared code (a shell's 124) in front of a person with the gate's
  reason lines (6). The push rule says the same words in every place (7).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "tools" / "merge_ready.py"
WF = Path(claude_launcher.__file__).parent / "workflows"
V2 = WF / "v2" / "improv-worker-v2.yaml"
V1_REMOTE = WF / "improv-worker-remote.yaml"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


merge_ready = _load(GATE, "merge_ready_stale_under_test")
landed_check = _load(ROOT / "tools" / "landed_check.py", "landed_check_stale_under_test")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _verdict(capsys, *argv: str):
    code = merge_ready.main(list(argv))
    out = capsys.readouterr()
    return code, out.out + out.err


def _paths(deps) -> set:
    return {path for mark, _role, path in deps if mark != "external"}


# --------------------------------------------------------------------------- #
# (1)(2)(3) --deps is the gate's own list
# --------------------------------------------------------------------------- #
def test_deps_holds_the_files_every_gate_names():
    """(2) A floor, so an empty or near-empty set cannot pass as "nothing moved"."""
    paths = _fresh_deps()
    assert {"tools/merge_ready.py", "tools/sweep.py", "tools/changed_tests.py",
            "src/claude_launcher/test_tiers.py"} <= paths


def _fresh_deps() -> set:
    """``--deps`` from a fresh interpreter: in this one pytest has already
    imported most of the package, which would hide a missing forced import."""
    proc = subprocess.run([sys.executable, str(GATE), "--deps"], capture_output=True,
                          text=True, encoding="utf-8", env=dict(os.environ), cwd=str(ROOT))
    return {line.split()[-1] for line in proc.stdout.splitlines()
            if line.startswith(("gate ", "selector ")) and "external" not in line}


def test_deps_loads_the_late_imports():
    """(3) The two imports inside functions are loaded on purpose: without them
    the set had 13 files where the verdict reads 17, and ``gates/`` drift went
    unseen (BRIEF v3)."""
    paths = _fresh_deps()
    assert "src/claude_launcher/cflow/checkout.py" in paths
    assert "src/claude_launcher/gates/landed_check.py" in paths
    assert any(p.startswith("src/claude_launcher/cflow/") and p != "src/claude_launcher/cflow/checkout.py"
               for p in paths)


def test_deps_reads_the_role_and_stays_inside_the_gate_dirs():
    deps = merge_ready.gate_deps()
    roles = {path: role for _m, role, path in deps}
    assert roles["tools/changed_tests.py"] == "selector"
    assert roles["tools/merge_ready.py"] == "gate"
    assert all(p.split("/", 1)[0] in merge_ready.GATE_DIRS for p in _paths(deps)), deps


_RUN_THE_VERDICT_PATH = textwrap.dedent("""
    import importlib.util, json, sys
    from pathlib import Path
    gate, repo = Path(sys.argv[1]), sys.argv[2]
    spec = importlib.util.spec_from_file_location("merge_ready_full", gate)
    mr = importlib.util.module_from_spec(spec); spec.loader.exec_module(mr)
    root = gate.resolve().parents[1]
    # every branch: the target-advance rules (selector), the session checkout
    # lookup (cflow), the branch-elsewhere lookup (gates)
    mr.main(["--repo", repo, "--branch", "cand", "--allow-target-advance"])
    mr.main(["--branch", "no-such-branch-anywhere"])
    seen = set()
    for m in list(sys.modules.values()):
        f = getattr(m, "__file__", None)
        if not f:
            continue
        try:
            rel = Path(f).resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        if rel.split("/", 1)[0] in ("src", "tools"):
            seen.add(rel)
    seen |= {"tools/merge_ready.py", "tools/sweep.py", "tools/changed_tests.py"}
    print("SEEN " + json.dumps(sorted(seen)))
    print("DEPS " + json.dumps(sorted(p for m, r, p in mr.gate_deps() if m != "external")))
""")


def test_what_the_verdict_path_imports_is_inside_deps(tmp_path):
    """(1) Run the gate to the end on every branch in a fresh interpreter, and
    every file of this checkout it imported is one ``--deps`` names."""
    repo = tmp_path / "r"
    _git(tmp_path, "init", "-q", "-b", "master", str(repo))
    _write(repo, "a.py", "A = 1\n")
    _commit(repo, "root")
    _git(repo, "checkout", "-q", "-b", "cand")
    _write(repo, "b.py", "B = 1\n")
    _commit(repo, "branch")
    _git(repo, "checkout", "-q", "master")
    _write(repo, "c.py", "C = 1\n")
    _commit(repo, "target moved")
    proc = subprocess.run(
        [sys.executable, "-c", _RUN_THE_VERDICT_PATH, str(GATE), str(repo)],
        capture_output=True, text=True, encoding="utf-8", env=dict(os.environ), cwd=str(tmp_path),
    )
    lines = {line.split(" ", 1)[0]: json.loads(line.split(" ", 1)[1])
             for line in proc.stdout.splitlines() if line.startswith(("SEEN ", "DEPS "))}
    assert "SEEN" in lines and "DEPS" in lines, proc.stdout + proc.stderr
    assert set(lines["SEEN"]) <= set(lines["DEPS"]), sorted(set(lines["SEEN"]) - set(lines["DEPS"]))


_NO_YAML = textwrap.dedent("""
    import sys, runpy
    class NoYaml:
        def find_spec(self, name, path=None, target=None):
            if name == "yaml" or name.startswith("yaml."):
                raise ModuleNotFoundError("No module named 'yaml'", name="yaml")
            return None
    sys.meta_path.insert(0, NoYaml())
    sys.argv = [sys.argv[1], "--deps"]
    runpy.run_path(sys.argv[0], run_name="__main__")
""")


def test_deps_is_complete_without_an_outside_package():
    """(8) A bare ``.venv`` (``uv run --no-sync`` never syncs) has no ``yaml``,
    so ``cflow/checkout.py`` cannot import. Its file and what it imports at
    import time are read with ``ast`` instead -- ``cflow/model.py`` and
    ``cflow/state.py`` are still compared -- and the set is complete (exit 0),
    so the gate is not stopped in every such worktree."""
    proc = subprocess.run(
        [sys.executable, "-c", _NO_YAML, str(GATE)],
        capture_output=True, text=True, encoding="utf-8", env=dict(os.environ), cwd=str(ROOT),
    )
    out = proc.stdout
    assert "gate unavailable (no yaml): src/claude_launcher/cflow/checkout.py" in out, out + proc.stderr
    assert "gate src/claude_launcher/cflow/model.py" in out, out
    assert "gate src/claude_launcher/cflow/state.py" in out, out
    assert out.rstrip().endswith("exit: 0"), out


def test_a_broken_gate_module_leaves_the_set_incomplete(monkeypatch, capsys):
    """Any other import failure is ``unavailable`` and ``--deps`` answers ``2``
    without dying."""
    real = importlib.import_module

    def broken(name, *a, **kw):
        if name == "claude_launcher.gates.landed_check":
            raise SyntaxError("broken on purpose")
        return real(name, *a, **kw)

    monkeypatch.setattr(merge_ready.importlib, "import_module", broken)
    code, out = _verdict(capsys, "--deps")
    assert code == merge_ready.CANNOT_TELL, out
    assert "gate unavailable: src/claude_launcher/gates/landed_check.py" in out
    # an earlier import left it in sys.modules; the failure still wins
    assert "gate src/claude_launcher/gates/landed_check.py" not in out.splitlines()


# --------------------------------------------------------------------------- #
# (4) the stale-gate check
# --------------------------------------------------------------------------- #
def _gate_repo(tmp_path: Path, *, target: Dict[str, str], branch: Dict[str, str]) -> Path:
    """A repository laid out like this one, with ``cand`` forked from master."""
    repo = tmp_path / "gate-repo"
    _git(tmp_path, "init", "-q", "-b", "master", str(repo))
    for path in ("tools/sweep.py", "src/claude_launcher/test_tiers.py", "docs/readme.md"):
        _write(repo, path, "v1\n")
    _commit(repo, "root")
    _git(repo, "checkout", "-q", "-b", "cand")
    _write(repo, "work.py", "W = 1\n")
    for path, text in branch.items():
        _write(repo, path, text)
    _commit(repo, "branch work")
    _git(repo, "checkout", "-q", "master")
    for path, text in target.items():
        _write(repo, path, text)
    _commit(repo, "target moved")
    return repo


def test_a_gate_file_the_target_changed_asks_for_a_rebase(tmp_path, capsys):
    repo = _gate_repo(tmp_path, target={"tools/sweep.py": "v2\n"}, branch={})
    code, out = _verdict(capsys, "--repo", str(repo), "--branch", "cand", "--target", "master")
    assert code == merge_ready.REBASE, out
    assert out.startswith("rebase: stale gate"), out
    assert "  stale gate: tools/sweep.py" in out


def test_after_the_rebase_the_check_is_quiet(tmp_path, capsys):
    repo = _gate_repo(tmp_path, target={"tools/sweep.py": "v2\n"}, branch={})
    _git(repo, "checkout", "-q", "cand")
    _git(repo, "rebase", "-q", "master")
    _git(repo, "checkout", "-q", "master")
    _write(repo, "docs/readme.md", "v2\n")
    _commit(repo, "target moved again, no gate file")
    code, out = _verdict(capsys, "--repo", str(repo), "--branch", "cand", "--target", "master")
    assert code == merge_ready.REMEASURE, out
    assert "stale" not in out


def test_a_gate_file_this_branch_changed_too_is_not_stale(tmp_path, capsys):
    """``moved - mine``: the branch's own edit to the gate is the normal case."""
    repo = _gate_repo(tmp_path, target={"tools/sweep.py": "v2\n"},
                      branch={"tools/sweep.py": "mine\n"})
    code, out = _verdict(capsys, "--repo", str(repo), "--branch", "cand", "--target", "master")
    assert "stale" not in out, out
    assert code == merge_ready.REBASE and "pre-merge conflicts" in out, out


def test_an_incomplete_set_cannot_clear_a_moved_target(tmp_path, capsys, monkeypatch):
    repo = _gate_repo(tmp_path, target={"docs/readme.md": "v2\n"}, branch={})
    monkeypatch.setattr(merge_ready, "gate_deps",
                        lambda: [("unavailable", "gate", "src/claude_launcher/x.py")])
    code, out = _verdict(capsys, "--repo", str(repo), "--branch", "cand", "--target", "master")
    assert code == merge_ready.CANNOT_TELL, out
    assert "gate unavailable: src/claude_launcher/x.py" in out


def _have(*revs: str) -> bool:
    return all(subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{r}^{{commit}}"],
                              capture_output=True).returncode == 0 for r in revs)


@pytest.mark.skipif(not _have("8b7aefb73", "cf37811e5"),
                    reason="the case's commits are not in this clone")
def test_the_case_replays_stale_and_its_rebase_replays_quiet():
    """The recorded pair: tip ``8b7aefb73``, target ``cf37811e5`` (s7396)."""
    deps = merge_ready.gate_deps()
    stale, _ = merge_ready._stale_gate(ROOT, "8b7aefb73", "cf37811e5", deps)
    assert {"tools/merge_ready.py", "tools/sweep.py",
            "src/claude_launcher/test_tiers.py"} <= {p for _r, p in stale}
    quiet, _ = merge_ready._stale_gate(ROOT, "cf37811e5", "cf37811e5", deps)
    assert quiet == []


# --------------------------------------------------------------------------- #
# (5) an upstream that is the branch's own remote copy
# --------------------------------------------------------------------------- #
def _pushed_with_u(tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    repo = tmp_path / "w"
    _git(tmp_path, "init", "-q", "-b", "master", str(repo))
    _write(repo, "a.py", "A = 1\n")
    _commit(repo, "root")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "master")
    _git(repo, "checkout", "-q", "-b", "feat")
    _write(repo, "b.py", "B = 1\n")
    _commit(repo, "work")
    _git(repo, "push", "-q", "-u", "origin", "feat")
    return repo


def test_merge_ready_names_push_u_when_the_upstream_is_the_branch(tmp_path, capsys):
    repo = _pushed_with_u(tmp_path)
    code, out = _verdict(capsys, "--repo", str(repo))
    assert code == merge_ready.CANNOT_TELL, out
    assert "its own remote copy" in out and "git push -u" in out, out
    assert "--set-upstream-to=<remote>/<base> feat" in out, out


def test_master_on_origin_master_keeps_the_standing_on_the_target_text(tmp_path, capsys):
    repo = _pushed_with_u(tmp_path)
    _git(repo, "checkout", "-q", "master")
    _git(repo, "branch", "-q", "--set-upstream-to=origin/master")
    code, out = _verdict(capsys, "--repo", str(repo))
    assert code == merge_ready.CANNOT_TELL, out
    assert "integration target itself" in out and "push -u" not in out, out


def test_landed_check_names_push_u_when_the_upstream_is_the_branch(tmp_path, capsys, monkeypatch):
    from claude_launcher.gates import landed_check as impl

    monkeypatch.setattr(impl, "_record_worktrees", lambda: ([], ""))
    repo = _pushed_with_u(tmp_path)
    code = landed_check.main(["--repo", str(repo), "--target", "@{upstream}"])
    err = capsys.readouterr().err
    assert code == landed_check.CANNOT_TELL, err
    assert "its own remote copy" in err and "git push -u" in err, err


# --------------------------------------------------------------------------- #
# (6) align: retired -> rebase, 2 and undeclared -> a person
# --------------------------------------------------------------------------- #
def _doc() -> Dict[str, Any]:
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _find(tree: Any, key: str, value: Any) -> Any:
    if isinstance(tree, dict):
        if tree.get(key) == value:
            return tree
        tree = list(tree.values())
    if isinstance(tree, list):
        for item in tree:
            found = _find(item, key, value)
            if found is not None:
                return found
    return None


def _align_branches() -> List[Dict[str, Any]]:
    align = _find(_doc()["procedures"]["land"]["body"], "id", "align")
    return align["loop"]["do"][1]["cond"]


def test_the_workflow_rebases_exactly_the_retired_codes():
    """The ``align`` cond cannot read a Python constant, so the two sets are
    held equal here: a code retired in the gate and not in the workflow (or
    the reverse) is red."""
    rebase = [b for b in _align_branches() if b.get("then") == "rebase"]
    assert len(rebase) == 1
    codes = {int(c) for c in re.findall(r"code == (\d+)", rebase[0]["if"])}
    assert codes - {merge_ready.REBASE} == set(merge_ready.RETIRED)
    assert not set(merge_ready.RETIRED) & set(merge_ready.DECLARED)
    assert _align_branches()[-1] == {"else": "gate-cannot-tell"}


def _stub(name: str, returns: Dict[str, Any]) -> Dict[str, Any]:
    return {"title": name, "prompt": name, "done_when": name, "returns": returns, "effects": []}


def _align_chart(tmp_path):
    doc = _doc()
    align = _find(doc["procedures"]["land"]["body"], "id", "align")
    nodes = {k: _stub(k, doc["nodes"][k]["returns"]) for k in ("merge-ready", "rebase")}
    nodes["gate-cannot-tell"] = doc["nodes"]["gate-cannot-tell"]
    nodes["after-align"] = _stub("after-align", {"ok": {}})
    flow = {"cflow": 2, "name": "align-drive", "nodes": nodes, "body": [align, "after-align"]}
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _gate(code: int, output: str = "") -> Dict[str, Any]:
    return {"code": code, "verdict": f"code {code}", "target": "master", "output": output}


def _labels(st) -> List[str]:
    return [t["label"].rsplit("/", 1)[-1] for t in st.get("tasks", [])]


@pytest.fixture
def drive(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "align", "now": 1.0}
    return runtime.start(_align_chart(tmp_path), caps={}, **kw), kw


def _report(st, label: str, value, kw):
    task = next(t for t in st["tasks"] if t["label"].rsplit("/", 1)[-1] == label)
    return runtime.report(task["instance"], "ok", value, **kw)


def test_a_retired_code_goes_to_rebase_without_a_person(drive):
    st, kw = drive
    st = _report(st, "merge-ready", _gate(6, "blocked: browser job no receipt"), kw)
    assert _labels(st) == ["rebase"]
    assert not st.get("asks")


def test_a_shell_code_stops_in_front_of_a_person_with_the_reason(drive):
    st, kw = drive
    reason = "cannot tell: gate unavailable: src/claude_launcher/x.py"
    st = _report(st, "merge-ready", _gate(124, reason), kw)
    assert "rebase" not in _labels(st)
    asks = st.get("asks") or []
    assert [a["label"] for a in asks] == ["gate-cannot-tell"], st
    assert reason in asks[0]["prompt"]
    runtime.approve(None, decision="remeasure", reason="fixed", **kw)
    st = runtime.status(**kw)
    assert _labels(st) == ["merge-ready"]
    st = _report(st, "merge-ready", _gate(0), kw)
    assert _labels(st) == ["after-align"]


def test_cannot_tell_does_not_rebase(drive):
    st, kw = drive
    st = _report(st, "merge-ready", _gate(2, "its own remote copy"), kw)
    assert "rebase" not in _labels(st)
    assert [a["label"] for a in st.get("asks") or []] == ["gate-cannot-tell"]


def test_a_conflict_still_rebases(drive):
    st, kw = drive
    st = _report(st, "merge-ready", _gate(3), kw)
    assert _labels(st) == ["rebase"]


# --------------------------------------------------------------------------- #
# (7) the push rule, word for word in every place
# --------------------------------------------------------------------------- #
PUSH_RULE = ("`git push -u`(`--set-upstream`)는 쓰지 않는다 — upstream을 이 브랜치의 "
             "원격 사본으로 덮어, `@{upstream}`을 통합 대상으로 읽는 게이트가 판정 불가"
             "(code 2)를 낸다. push 뒤 `git rev-parse --abbrev-ref @{upstream}`이 "
             "`<remote>/<base>`인지 확인하고, 아니면 `git branch "
             "--set-upstream-to=<remote>/<base>`로 되돌린다.")


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


@pytest.mark.parametrize("where", [
    ("v2", "remote-setup"), ("v2", "pr-open"),
])
def test_the_push_rule_is_in_every_v2_push_step(where):
    _, node = where
    assert _flat(PUSH_RULE) in _flat(_doc()["nodes"][node]["prompt"]), node


def test_the_push_rule_is_twice_in_the_v1_remote_layer():
    text = _flat(V1_REMOTE.read_text(encoding="utf-8"))
    assert text.count(_flat(PUSH_RULE)) == 2
