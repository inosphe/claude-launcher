"""The tree-write guard at node entry and exit (claunch-fnu6g.2, D).

D: a node whose effects write the tree runs only for the tree's recorded
owner or a granted co-writer; the main checkout has no owner check (D9).
D4: HEAD, the checked-out branch and the index are compared when the node
ends, and only a change its effects do not permit is a violation -- with
the same text on the tool error and the dashboard card. D4': uncommitted
working-tree changes are never evidence. D6: a co-writer may not commit or
change branches. C: a ``git.worktree`` node is entry-exempt and must leave
the tree it started in unchanged.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from claude_launcher import mcp_forward
from claude_launcher.cflow2 import access_gate, frontend, runtime, tree_guard
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_clock, tree_access

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(tree_access, "STATE", tree_access._State())
    monkeypatch.setattr(access_gate, "PROVIDER", None)
    # a person's terminal: no session name and no session token, so the start
    # check judges the run's driver (test_tree_access.py covers identity).
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv(mcp_forward.TOKEN_ENV, raising=False)


def _chart(body: str):
    return frontend.compile_text("cflow: 2\nname: t\nnodes:\n" + body + "body: a\n")


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _commit(cwd, msg="x"):
    _git(cwd, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", msg)


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    _commit(main, "init")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    return main, wt


def _info(access="rw", *, enforced=True, reason="location record (created)"):
    return {"access": access, "source": "default", "reason": reason, "enforced": enforced,
            "change": tree_access.CHANGE_HOW}


def _lookup(monkeypatch, table):
    monkeypatch.setattr(access_gate, "lookup",
                        lambda name: (table.get(name), "test") if name in table
                        else (None, "no such session"))


def _enforced():
    tree_access.STATE.enforced = True


def _start(cwd, body, *, driver, scope=None):
    return runtime.start(_chart(body), cwd=str(cwd), scope=scope or driver, driver=driver,
                         caps={}, now=T0)


def _state(cwd, scope):
    return RunStore(str(cwd), scope).load_state()


def _tasks(st):
    return [t["label"] for t in st.get("tasks") or []]


TASK_WRITE = "  a: {prompt: A, effects: [fs.write]}\n"
TASK_COMMIT = "  a: {prompt: A, effects: [fs.write, git.commit]}\n"
TASK_BRANCH = "  a: {prompt: A, effects: [fs.write, git.branch]}\n"
TASK_WORKTREE = "  a: {prompt: A, effects: [git.worktree]}\n"


# ------------------------------------------------------------------ entry


def test_a_foreign_tree_refuses_the_node_before_it_runs(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info(), "w2": _info()})
    st = _start(wt, TASK_WRITE, driver="w2")
    assert _tasks(st) == []                       # the node never started
    recs = _state(wt, "w2")["tree_violations"]
    assert recs[0]["kind"] == "entry" and recs[0]["node"] == "a"
    text = recs[0]["message"]
    assert "refused" in text and "not the owner" in text and "owner: w1" in text
    assert "dashboard" in text                    # the way to get rw is named
    assert "retry" not in text.lower()


def test_each_refusal_names_the_door_that_changes_its_fact(home, repo, monkeypatch):
    """claunch-bxqxw: an ownership refusal pointed at the ro/rw toggle, which
    does not touch the tree record (claunch-v3on9, claunch-5w4fg). Now an
    ownership refusal names the permissions section (take over / co-writer)
    and says the toggle does not help; a read-only refusal keeps the toggle.
    The record carries the kind, tree and owner the daemon files a request by."""
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    tree_access.grant_co_writer(str(wt), "c1", by="user")
    _enforced()
    _lookup(monkeypatch, {"w1": _info(), "w2": _info(), "c1": _info(),
                          "r1": _info("ro", reason="mesh role reviewer")})
    monkeypatch.setattr(access_gate, "check_start", lambda *a, **k: None)
    root = tree_access.tree_root(str(wt))

    _start(wt, TASK_WRITE, driver="w2", scope="w2")
    rec = _state(wt, "w2")["tree_violations"][0]
    assert (rec["reason"], rec["tree"], rec["owner"], rec["driver"]) == \
        ("not-owner", root, "w1", "w2")
    assert "permissions section" in rec["message"] and "take over" in rec["message"]
    assert "/api/trees/action" in rec["message"]
    assert "/api/sessions/<name>/access" not in rec["message"]

    _start(wt, TASK_COMMIT, driver="c1", scope="c1")
    rec = _state(wt, "c1")["tree_violations"][0]
    assert rec["reason"] == "co-writer" and "take over" in rec["message"]
    assert "/api/sessions/<name>/access" not in rec["message"]

    _start(wt, TASK_WRITE, driver="r1", scope="r1")
    rec = _state(wt, "r1")["tree_violations"][0]
    assert rec["reason"] == "read-only"
    assert "/api/sessions/<name>/access" in rec["message"]
    assert "/api/trees/action" not in rec["message"]


def test_the_owner_runs_and_its_tree_facts_are_captured(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    st = _start(wt, TASK_WRITE, driver="w1")
    assert _tasks(st) == ["a"]
    frame = _state(wt, "w1")["inst"][st["tasks"][0]["instance"]]["frame"]
    snap = frame["tree_guard"]
    assert snap["head"] and snap["branch"] == "side" and snap["index"]


def test_nothing_is_refused_before_the_backfill(home, repo, monkeypatch):
    """The entry check reads the daemon's own answer -- the same door the run
    start check uses -- and its ``enforced`` (this boot's backfill) decides."""
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _lookup(monkeypatch, {"w1": _info(), "w2": _info(enforced=False)})
    assert not tree_access.STATE.enforced
    st = _start(wt, TASK_WRITE, driver="w2")
    assert _tasks(st) == ["a"]
    assert not _state(wt, "w2").get("tree_violations")


def test_a_read_only_session_is_refused_at_entry(home, repo, monkeypatch):
    """The start check is the run-level one (test_tree_access.py); this is a
    session flipped to ro while the run is live, so start is let through."""
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info("ro", reason="mesh role reviewer")})
    monkeypatch.setattr(access_gate, "check_start", lambda *a, **k: None)
    st = _start(wt, TASK_WRITE, driver="w1")
    assert _tasks(st) == []
    rec = _state(wt, "w1")["tree_violations"][0]
    assert rec["kind"] == "entry" and "read-only" in rec["message"]
    assert "dashboard" in rec["message"]


def test_a_co_writer_does_not_commit_or_change_branches(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    tree_access.grant_co_writer(str(wt), "c1", by="user")
    _enforced()
    _lookup(monkeypatch, {"w1": _info(), "c1": _info()})
    for body, effect, scope in ((TASK_COMMIT, "git.commit", "c1-commit"),
                                (TASK_BRANCH, "git.branch", "c1-branch")):
        st = _start(wt, body, driver="c1", scope=scope)
        assert _tasks(st) == [], effect
        rec = _state(wt, scope)["tree_violations"][0]
        assert effect in rec["message"] and "co-writer" in rec["message"]
        assert "D6" in rec["message"] and "retry" not in rec["message"].lower()
    # a plain write node is what the grant is for
    st = _start(wt, TASK_WRITE, driver="c1", scope="c1-write")
    assert _tasks(st) == ["a"]


def test_the_main_checkout_has_no_owner_check(home, repo, monkeypatch):
    main, _wt = repo
    _enforced()
    _lookup(monkeypatch, {"w2": _info()})
    st = _start(main, TASK_WRITE, driver="w2")
    assert _tasks(st) == ["a"]
    assert not _state(main, "w2").get("tree_violations")


def test_an_unrecorded_linked_tree_is_not_refused(home, repo, monkeypatch):
    _main, wt = repo
    _enforced()
    _lookup(monkeypatch, {"w2": _info()})
    st = _start(wt, TASK_WRITE, driver="w2")
    assert _tasks(st) == ["a"]


# ------------------------------------------------------------------ exit (D4)


def test_a_head_change_outside_the_effects_is_a_violation(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    st = _start(wt, TASK_WRITE, driver="w1")
    _commit(wt)
    with pytest.raises(runtime.FlowError) as err:
        runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)
    text = str(err.value)
    assert "tree change outside the node's effects" in text and "HEAD" in text
    # D4: the node's own outcome is not changed, and the run went on
    state = _state(wt, "w1")
    assert state["result"]["a"]["outcome"] == "ok"
    assert state["tree_violations"][0]["kind"] == "exit"
    assert state["tree_violations"][0]["message"] == text   # one sentence, both channels


def test_a_staged_change_without_commit_is_a_violation(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    _start(wt, TASK_WRITE, driver="w1")
    (wt / "f.txt").write_text("x", encoding="utf-8")
    _git(wt, "add", "f.txt")
    with pytest.raises(runtime.FlowError, match="index"):
        runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)


def test_a_commit_node_may_change_head_and_index(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    _start(wt, TASK_COMMIT, driver="w1")
    (wt / "f.txt").write_text("x", encoding="utf-8")
    _git(wt, "add", "f.txt")
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "c")
    st = runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)
    assert not _state(wt, "w1").get("tree_violations")
    assert st["status"] == "done"


def test_a_branch_node_may_switch_the_branch(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    _start(wt, TASK_BRANCH, driver="w1")
    _git(wt, "switch", "-q", "-c", "other")
    runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)
    assert not _state(wt, "w1").get("tree_violations")


def _differing_base(main):
    """A commit on master whose tree differs from the one ``side`` holds, so
    a checkout of it rewrites the index (the claunch-ybc28 shape)."""
    (main / "m.txt").write_text("m", encoding="utf-8")
    _git(main, "add", "m.txt")
    _commit(main, "master file")


def test_a_branch_node_may_check_out_a_branch_whose_tree_differs(
        home, repo, monkeypatch):
    main, wt = repo
    _differing_base(main)
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    _start(wt, TASK_BRANCH, driver="w1")
    # a normal checkout materialises the new HEAD's tree into the index
    _git(wt, "switch", "-q", "-c", "from-master", "master")
    runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)
    assert not _state(wt, "w1").get("tree_violations")


def test_a_branch_node_that_stages_content_still_reports_the_index(
        home, repo, monkeypatch):
    main, wt = repo
    _differing_base(main)
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info()})
    _start(wt, TASK_BRANCH, driver="w1")
    _git(wt, "switch", "-q", "-c", "from-master", "master")
    (wt / "s.txt").write_text("s", encoding="utf-8")
    _git(wt, "add", "s.txt")          # index moves away from HEAD's tree
    with pytest.raises(runtime.FlowError, match="index"):
        runtime.report("a", "ok", {}, cwd=str(wt), scope="w1", now=T0 + 1)


def test_uncommitted_changes_are_never_evidence(home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    tree_access.grant_co_writer(str(wt), "c1", by="user")
    _enforced()
    _lookup(monkeypatch, {"w1": _info(), "c1": _info()})
    _start(wt, TASK_WRITE, driver="c1")
    (wt / "f.txt").write_text("x", encoding="utf-8")     # unstaged, someone else's
    runtime.report("a", "ok", {}, cwd=str(wt), scope="c1", now=T0 + 1)
    assert not _state(wt, "c1").get("tree_violations")


# ------------------------------------------------------------------ git.worktree


def test_a_worktree_node_is_entry_exempt_and_the_original_tree_must_not_move(
        home, repo, monkeypatch):
    _main, wt = repo
    tree_access.record_owner(str(wt), "w1", source="created")
    _enforced()
    _lookup(monkeypatch, {"w1": _info(), "w2": _info()})
    st = _start(wt, TASK_WORKTREE, driver="w2")          # not the owner: still runs
    assert _tasks(st) == ["a"]
    _commit(wt)
    with pytest.raises(runtime.FlowError, match="HEAD"):
        runtime.report("a", "ok", {}, cwd=str(wt), scope="w2", now=T0 + 1)


# ------------------------------------------------------------------ unit


def test_compare_reads_only_what_the_effects_do_not_permit():
    before = {"path": "/r", "head": "a" * 40, "branch": "side", "index": "i1"}
    after = dict(before, head="b" * 40, branch="other", index="i2")
    assert [c.split()[0] for c in tree_guard.compare(before, after, ["fs.write"])] == [
        "HEAD", "branch", "index"]
    assert tree_guard.compare(before, after, ["git.commit"]) == [
        c for c in tree_guard.compare(before, after, []) if c.startswith("branch")]
    assert tree_guard.compare(before, after, ["git.branch"]) == [
        c for c in tree_guard.compare(before, after, []) if c.startswith("index")]
    # a merge and a rebase move HEAD and the index, and keep the branch name
    assert tree_guard.compare(before, after, ["git.merge", "git.rebase"]) == [
        c for c in tree_guard.compare(before, after, []) if c.startswith("branch")]
    # an index that could not be written (a conflict) is not compared
    assert tree_guard.compare(dict(before, index=""), dict(after, index=""), [
        "fs.write"]) == [c for c in tree_guard.compare(before, after, ["fs.write"])
                         if not c.startswith("index")]
    # another checkout is another tree, not a change of this one
    assert tree_guard.compare(before, dict(after, path="/elsewhere"), []) == []


def test_a_branch_switch_may_materialise_the_new_heads_tree():
    before = {"path": "/r", "head": "a" * 40, "head_tree": "t1", "branch": "side",
              "index": "t1"}
    after = dict(before, head="b" * 40, head_tree="t2", branch="other", index="t2")
    assert tree_guard.compare(before, after, ["git.branch"]) == []


def test_a_branch_node_that_stages_content_is_not_a_materialisation():
    before = {"path": "/r", "head": "a" * 40, "head_tree": "t1", "branch": "side",
              "index": "t1"}
    after = dict(before, head="b" * 40, head_tree="t2", branch="other", index="staged")
    assert [c.split()[0] for c in tree_guard.compare(before, after, ["git.branch"])] == [
        "index"]


def test_a_branch_switch_without_a_head_tree_is_still_a_violation():
    before = {"path": "/r", "head": "a" * 40, "branch": "side", "index": "t1"}
    after = dict(before, head="b" * 40, branch="other", index="t2")
    assert [c.split()[0] for c in tree_guard.compare(before, after, ["git.branch"])] == [
        "index"]


def test_snapshot_of_something_that_is_not_a_checkout_is_empty(tmp_path):
    assert tree_guard.snapshot(str(tmp_path)) == {}


# ------------------------------------------------------------------ dashboard card


class FakeSession:
    def __init__(self, name):
        self.sdef = SimpleNamespace(name=name)
        self.shown = []

    def notify(self, text, ttl=None, level=None):
        self.shown.append((text, level))
        return 1


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


def test_each_violation_reaches_the_dashboard_card_once(tmp_path):
    sess = FakeSession("w1")
    clock = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                     threaded=False)
    state = {"tree_violations": [{"message": "one"}]}
    clock._tree_cards(str(tmp_path), "w1", state, "w1")
    assert sess.shown == [("one", "warn")]
    clock._tree_cards(str(tmp_path), "w1", state, "w1")     # already shown
    assert len(sess.shown) == 1
    state["tree_violations"].append({"message": "two"})
    clock._tree_cards(str(tmp_path), "w1", state, "w1")
    assert [t for t, _ in sess.shown] == ["one", "two"]
    # a new run in the same slot starts its own count
    clock._tree_cards(str(tmp_path), "w1", {"tree_violations": [{"message": "three"}]}, "w1")
    assert [t for t, _ in sess.shown] == ["one", "two", "three"]
