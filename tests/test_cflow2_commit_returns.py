"""A ``commit`` field in ``returns`` is resolved to the full hash it names in the
run's checkout, or the report is refused (claunch-ega6b).

The incident: a pr-open report carried the tip abbreviated as ``929c185370``
(the commit was ``929c1853713d...``). The engine wrote the string into
``data.landing.tip`` as given, the landed-wait probe could not find it in the
checkout three times running, and the landing question went to a person. The
agent had no tool to correct the record.
"""

from __future__ import annotations

import hashlib
import subprocess
import textwrap

import pytest

from claude_launcher.cflow2 import frontend, layers, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

CHART = """
cflow: 2
name: t
nodes:
  pr-open:
    prompt: open the PR
    returns:
      ok: {tip: commit, note: str}
  after: {prompt: B, returns: {ok: {old: "commit?"}}}
body:
  - pr-open
  - after
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "one")
    return root


def _start(cwd):
    chart = frontend.compile_text(textwrap.dedent(CHART))
    runtime.start(chart, cwd=str(cwd), scope="t", caps={}, now=T0)


def _report(cwd, node, value, outcome="ok"):
    return runtime.report(node, outcome, value, cwd=str(cwd), scope="t", now=T0)


def _recorded(cwd, label):
    return RunStore(str(cwd), "t").load_state()["result"][label]["value"]


def test_an_abbreviated_tip_is_recorded_as_the_full_hash(repo):
    full = _git(repo, "rev-parse", "HEAD")
    _start(repo)
    _report(repo, "pr-open", {"tip": full[:10], "note": "n"})
    assert _recorded(repo, "pr-open")["tip"] == full
    assert len(full) == 40


def test_a_full_hash_is_recorded_as_given(repo):
    full = _git(repo, "rev-parse", "HEAD")
    _start(repo)
    _report(repo, "pr-open", {"tip": full, "note": "n"})
    assert _recorded(repo, "pr-open")["tip"] == full


def test_a_hash_that_names_no_commit_is_refused(repo):
    """The incident's value: hex, the right length to look like an abbreviated
    hash, but no commit in this checkout has it."""
    _start(repo)
    with pytest.raises(runtime.FlowError, match=r"report for pr-open refused: field 'tip': "
                                                r"'929c185370' is not a commit"):
        _report(repo, "pr-open", {"tip": "929c185370", "note": "n"})
    # nothing moved: the task is still the one to report
    st = runtime.status(cwd=str(repo), scope="t", now=T0)
    assert [t["label"] for t in st["tasks"]] == ["pr-open"]


@pytest.mark.parametrize("given", ["HEAD", "master", "--all", "zz12345", "abc"])
def test_a_value_that_is_not_a_hash_is_refused(repo, given):
    """A ref name would record whatever it points at when the report lands, and
    an option-shaped value must not reach git's argument list."""
    _start(repo)
    with pytest.raises(runtime.FlowError, match="must be a commit hash"):
        _report(repo, "pr-open", {"tip": given, "note": "n"})


def test_an_ambiguous_prefix_is_refused(repo):
    """Two commits share a 4-character prefix; git cannot pick one.

    The pair is built by hashing commit objects and writing only the two whose
    prefixes collide: committing until the birthday bound produced a collision
    used to leave ~30% of runs with none and took minutes on Windows. The loop
    is bounded by the 65536 four-hex prefixes, so a collision is certain."""
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    stamp = "1700000000 +0000"
    seen = {}
    pair = None
    collision = ()
    for n in range(1 << 17):
        body = (f"tree {tree}\nparent {head}\n"
                f"author t <t@example.com> {stamp}\n"
                f"committer t <t@example.com> {stamp}\n\nc{n}\n").encode()
        sha = hashlib.sha1(b"commit %d\0" % len(body) + body).hexdigest()
        prefix = sha[:4]
        if prefix in seen:
            pair = prefix
            collision = (seen[prefix], (sha, body))
            break
        seen[prefix] = (sha, body)
    assert pair, "no two commits shared a 4-character prefix in 131072 tries"
    for i, (sha, body) in enumerate(collision):
        written = subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo,
            input=body, capture_output=True, check=True).stdout.decode().strip()
        assert written == sha
        _git(repo, "update-ref", f"refs/heads/ambiguous-{i}", sha)
    _start(repo)
    # Match the field value's verdict, not the path: the pytest tmp directory
    # name carries this test's name, so a bare "ambiguous" also matches
    # "not a commit in .../test_an_ambiguous_prefix_is0/repo".
    with pytest.raises(runtime.FlowError,
                       match=rf"'tip': '{pair}' is ambiguous --"):
        _report(repo, "pr-open", {"tip": pair, "note": "n"})


def test_an_optional_commit_left_out_or_null_is_not_resolved(repo):
    full = _git(repo, "rev-parse", "HEAD")
    _start(repo)
    _report(repo, "pr-open", {"tip": full, "note": "n"})
    _report(repo, "after", {"old": None})
    assert _recorded(repo, "after")["old"] is None


def test_a_fail_outcome_is_not_resolved(repo):
    _start(repo)
    _report(repo, "pr-open", {"reason": "nope"}, outcome="fail")


def test_outside_a_git_checkout_the_value_passes_as_reported(tmp_path):
    """No checkout, nothing to judge by: the engine records the value."""
    _start(tmp_path)
    _report(tmp_path, "pr-open", {"tip": "929c185370", "note": "n"})
    assert _recorded(tmp_path, "pr-open")["tip"] == "929c185370"


def test_the_round_worktree_is_where_the_commit_is_looked_up(repo, tmp_path):
    """A run moved to another checkout (data.workspace_move) reports that
    checkout's commits; the run directory itself does not have them."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _git(run_dir, "init", "-q", "-b", "master")
    full = _git(repo, "rev-parse", "HEAD")
    _start(run_dir)
    store = RunStore(str(run_dir), "t")
    with store.lock():
        state = store.load_state()
        state.setdefault("data", {})["workspace_move"] = {"worktree": str(repo)}
        store.save_state(state)
    _report(run_dir, "pr-open", {"tip": full[:8], "note": "n"})
    assert _recorded(run_dir, "pr-open")["tip"] == full


def test_the_worker_definition_declares_its_landing_tips_as_commits():
    """The tips that flow into the landing record are the ones typed
    ``commit``; ``str`` there is how the abbreviated tip got recorded."""
    chart = layers.load("improv-worker-v2")
    want = {"commit", "pr-open", "landing-reissue-mark", "rebase", "integration-request",
            "landed", "self-merge-prepare"}
    got = {}
    for node in chart.nodes.values():
        if node.label in want:
            got[node.label] = (runtime.returns_of(node).get("ok") or {}).get("tip")
    assert got == {label: "commit" for label in want}, got
