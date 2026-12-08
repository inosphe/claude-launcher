"""``claunch gate landing-target`` (claunch-od1mx.1).

The landing gate used to pass five machine checks and then file a request
whose routing was tried only afterwards, as the daemon pushed it. When the
routing failed the board had already moved to ``in_review`` and the failure
arrived as a journal line and a nudge loop that reported success twenty-five
times over about four hours without sending anything (claunch-od1mx,
``20261027-192120-21d28c``).

This gate is the question asked *first*: is there a session that would take
the request? It adds no routing rule -- it runs the daemon's
``landing_route.Router``, the same code the push clock runs, through the
endpoint in ``daemon/api.py``. What is pinned here is the contract the
workflow branches on, and in particular the one distinction that makes the
gate safe to act on:

* ``0`` there is a target, ``1`` there is none, ``2`` this could not be told;
* and **``2`` is never spelled as ``1``**. A round that reads "could not
  tell" as "nobody can merge" holds a person to a re-routing decision nobody
  showed was needed; a round that reads it as ``0`` files a request at a
  target that may not be there. The Router marks the difference itself
  (``Target.undecidable``, set where its walk stopped on a fact it could not
  read), so the gate never matches on the wording of a reason.

The last test here is the one that keeps that honest: it asserts the Router
still raises the flag at each place it gives up on reading something, so a
new unreadable branch added to the walk without a flag is red rather than
silently reclassified as "there is nobody".
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import landing_target as gate  # noqa: E402  (the tools/ entry, as a gate runs it)


# --------------------------------------------------------------------------- #
# the exit codes
# --------------------------------------------------------------------------- #
def _target(**over):
    """One daemon answer, shaped like the endpoint's (``api._landing_target``
    plus ``measured``, which the shared answer path always sets).

    ``measured`` is not decoration: the gate reads the tree record for that
    checkout, and an answer that names none is *could not tell* by design
    (claunch-fnu6g.7). A fake answer without it would pin the old reading of
    a shape the daemon never sends."""
    holder = {"cwd": "/repo", "run": "main", "main": True, "version": "v2"}
    doc = {"owner": "lead1", "holder": holder, "why": "", "passed": [],
           "refused": [], "undecidable": False,
           "measured": str(Path.cwd())}
    doc.update(over)
    return doc


def test_a_target_is_zero():
    assert gate.verdict(_target()) == gate.TARGET == 0


def test_nobody_is_one():
    doc = {"owner": None, "holder": None,
           "why": "parent 'p1' holds no 'merger' role in the worker's mesh ('m')",
           "passed": [], "refused": [], "undecidable": False}
    assert gate.verdict(doc) == gate.NO_TARGET == 1


def test_the_daemon_not_answering_is_not_nobody():
    """No answer is not an answer. Without this the gate would send a person
    a re-routing decision on the strength of a daemon that was merely
    restarting."""
    assert gate.verdict(None) == gate.CANNOT_TELL == 2


def test_an_unreadable_walk_is_not_nobody():
    """The distinction the workflow acts on: the Router says it could not
    read something, so 'nobody can merge' has not been established."""
    doc = {"owner": None, "holder": None, "why": "the worker's mesh membership "
           "could not be read", "passed": [], "refused": [], "undecidable": True}
    assert gate.verdict(doc) == gate.CANNOT_TELL == 2


def test_undecidable_wins_over_a_target_too():
    """Defensive: a self-contradicting answer is not a green. A walk that
    says both 'here is a holder' and 'I could not read the roster' has not
    shown the holder is routable."""
    assert gate.verdict(_target(undecidable=True)) == gate.CANNOT_TELL


# --------------------------------------------------------------------------- #
# the render: the Router's own sentences, not a paraphrase
# --------------------------------------------------------------------------- #
def test_the_no_target_line_carries_the_routers_sentence():
    why = ("parent 's1524' holds no 'merger' role in the worker's mesh ('s1524'); "
           "mesh leader fallback: no leader in mesh 's1524'")
    doc = {"owner": None, "holder": None, "why": why, "passed": [], "refused": [],
           "undecidable": False}
    line = gate._render(doc, gate.NO_TARGET)
    assert why in line
    assert line.startswith("no target:")


def test_the_target_line_names_who_was_passed_over():
    doc = _target(passed=["parent 'p1' holds no 'merger' role in the worker's mesh ('m')"])
    line = gate._render(doc, gate.TARGET)
    assert "lead1" in line and "/repo" in line
    assert "passed over" in line


def test_the_target_line_says_which_mesh_it_was_read_in():
    """claunch-t9rj8: the wide pass can route a worker to a name its own
    rosters do not carry. The one line names that mesh, or a reader sees
    ``s29`` beside a ``gds6`` worker and has no way to tell where it came
    from -- the trap the coordinator fell into once already."""
    doc = _target(found_in="claunch")
    line = gate._render(doc, gate.TARGET)
    assert "found in mesh 'claunch'" in line
    assert "not one of the worker's own" in line
    assert gate.verdict(doc) == gate.TARGET
    # a first-pass target says nothing extra
    assert "found in mesh" not in gate._render(_target(), gate.TARGET)


def test_the_target_line_says_a_stacked_request_was_demoted():
    """claunch-0ka8c: the one-line verdict names the demotion, so the round
    that reads it knows its stacked request is going to the leader's queue."""
    from claude_launcher.daemon import landing_route

    demoted = landing_route.demotion("lead1", "this session has no parent session")
    line = gate._render(_target(demoted=demoted), gate.TARGET)
    assert demoted in line
    assert gate.verdict(_target(demoted=demoted)) == gate.TARGET


def test_the_target_line_says_whether_the_channel_was_opened():
    """claunch-4ec0k: ``--connect`` puts the channel on the same line."""
    opened = _target(channel={"connected": True, "opened": True, "mesh": "claunch",
                              "handle": "w-h", "owner_handle": "s29"})
    line = gate._render(opened, gate.TARGET)
    assert "channel: connected (opened) in mesh 'claunch': w-h <-> s29" in line
    there = _target(channel={"connected": True, "opened": False, "mesh": "claunch",
                             "handle": "w-h", "owner_handle": "s29"})
    assert "connected (already there)" in gate._render(there, gate.TARGET)
    missing = _target(channel={"connected": False, "opened": False,
                               "why": "'s29' has no member in mesh 'x'"})
    assert "channel: missing ('s29' has no member in mesh 'x')" in gate._render(
        missing, gate.TARGET)
    assert "channel" not in gate._render(_target(), gate.TARGET)


def test_connect_posts_to_the_connect_route(monkeypatch):
    """The routing question is a GET; opening the channel is a POST on its
    own route, so an older daemon's 404 names the route that is missing."""
    from claude_launcher import daemon_client

    calls = []

    class Client:
        def get(self, path, **kw):
            calls.append(("GET", path))
            return _target()

        def post(self, path, body=None, **kw):
            calls.append(("POST", path))
            return _target(channel={"connected": True})

    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: Client())
    doc, _ = gate.ask("/w", "w@main", connect=True)
    assert calls == [("POST", f"{gate.CONNECT_PATH}?cwd=%2Fw&scope=w%40main")]
    assert doc["channel"] == {"connected": True}
    calls.clear()
    gate.ask("/w", "w@main")
    assert calls and calls[0][0] == "GET" and calls[0][1].startswith(gate.PATH + "?")


# --------------------------------------------------------------------------- #
# the wiring: the workflow's command is this gate
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# a receiver between rounds (claunch-az237.6)
# --------------------------------------------------------------------------- #
def _deferred_nobody():
    return {"owner": None, "holder": None, "why": "mesh leader: 's29' has no run",
            "passed": [], "refused": [], "undecidable": False,
            "deferred": "declares a landing queue at /repo but run 's29@main' is "
                        "'done', not running -- the receiver exists, its queue is "
                        "not live now"}


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def __call__(self):
        return self.now


def _answers(monkeypatch, *docs):
    seq = list(docs)
    asked = []

    def ask(cwd, scope, relation="", timeout=gate.TIMEOUT, connect=False, join=False):
        asked.append((cwd, scope, relation, connect, join))
        return (seq.pop(0) if len(seq) > 1 else seq[0]), ""
    # the functions live in the package module; the tools/ entry copies them
    monkeypatch.setattr(gate._impl, "ask", ask)
    return asked


def test_a_receiver_between_rounds_is_asked_again_until_it_stands_up(monkeypatch):
    asked = _answers(monkeypatch, _deferred_nobody(), _deferred_nobody(), _target())
    clock = _Clock()
    doc, _ = gate.ask_through_gap("/repo", "w1", "independent", clock=clock,
                                  sleep=clock.sleep)
    assert gate.verdict(doc) == gate.TARGET
    assert len(asked) == 3 and clock.slept == [gate.DEFERRED_EVERY] * 2
    assert doc["deferred_wait"] == {"asked_again": 2, "seconds": 20.0,
                                    "limit": gate.DEFERRED_WAIT}


def test_a_gap_that_does_not_close_stands_as_no_target_with_the_wait(monkeypatch):
    _answers(monkeypatch, _deferred_nobody())
    clock = _Clock()
    doc, _ = gate.ask_through_gap("/repo", "w1", "independent", clock=clock,
                                  sleep=clock.sleep)
    assert gate.verdict(doc) == gate.NO_TARGET
    assert sum(clock.slept) == gate.DEFERRED_WAIT == 80.0
    assert doc["deferred_wait"]["asked_again"] == 8
    line = gate._render(doc, gate.NO_TARGET)
    assert "not live now" in line and "asked again 8 times" in line


@pytest.mark.parametrize("doc", [
    {"owner": None, "holder": None, "why": "nobody", "undecidable": False},
    {"owner": None, "holder": None, "why": "?", "undecidable": True,
     "deferred": "declares a landing queue ... not live now"},
    None,
])
def test_only_a_deferred_nobody_is_asked_again(monkeypatch, doc):
    """A definite nobody, cannot-tell (even with a deferred note) and no
    daemon answer at once: the wait is for the between-rounds case alone."""
    asked = _answers(monkeypatch, doc)
    clock = _Clock()
    out, _ = gate.ask_through_gap("/repo", "w1", "stacked", clock=clock, sleep=clock.sleep)
    assert len(asked) == 1 and clock.slept == []
    assert out is None or "deferred_wait" not in out


def test_a_zero_wait_answers_at_once(monkeypatch):
    asked = _answers(monkeypatch, _deferred_nobody())
    clock = _Clock()
    doc, _ = gate.ask_through_gap("/repo", "w1", "stacked", wait=0, clock=clock,
                                  sleep=clock.sleep)
    assert len(asked) == 1 and gate.verdict(doc) == gate.NO_TARGET


def test_the_cli_takes_the_deferred_wait(monkeypatch, capsys):
    seen = {}

    def through(cwd, scope, relation, timeout, connect=False, join=False, wait=None):
        seen["wait"] = wait
        return _target(), ""
    monkeypatch.setattr(gate._impl, "ask_through_gap", through)
    assert gate.main(["--repo", "/repo", "--scope", "w1", "--relation", "stacked",
                      "--deferred-wait", "30"]) == gate.TARGET
    assert seen["wait"] == 30.0
    assert gate.main(["--repo", "/repo", "--scope", "w1", "--relation", "stacked"]) == 0
    assert seen["wait"] == gate.DEFERRED_WAIT


def test_claunch_gate_knows_the_name():
    from claude_launcher import cli_gate

    assert cli_gate.GATES["landing-target"] == "landing_target"
    # ...and the tools/ entry exists: the project layer's direct
    # `python tools/landing_target.py` spelling reaches it (`claunch gate`
    # itself runs the installed package for this gate, claunch-kst3n).
    script = Path(__file__).resolve().parents[1] / "tools" / "landing_target.py"
    assert script.is_file()


def test_it_loads_on_the_standard_library_alone():
    """`uv run --no-sync` never populates a worktree's .venv, so a gate that
    imports a third-party module fails to start -- and to the workflow a
    failed start is exit 2, i.e. 'could not tell' on every round. The gate
    reaches the daemon through ``daemon_client``, which is stdlib-only by
    design, and nothing else."""
    import subprocess

    out = subprocess.run(
        [sys.executable, "-S", "-E", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]);"
         "import claude_launcher.gates.landing_target as g; print(g.CANNOT_TELL)",
         str(Path(__file__).resolve().parents[1] / "src")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    assert out.returncode == 0, out.stderr[-1500:]
    assert out.stdout.strip() == "2"


# --------------------------------------------------------------------------- #
# the Router's flag -- the reason the codes can be trusted
# --------------------------------------------------------------------------- #
def _blind_router():
    """A Router whose mesh raises where the walk reads membership."""
    from claude_launcher.daemon import landing_route

    class _BrokenMesh:
        def meshes_for_session(self, scope):
            raise RuntimeError("roster unreadable")

    class _Manager:
        def get(self, name):
            raise KeyError(name)

    return landing_route.Router(_Manager(), _BrokenMesh(), lambda s, r: [])


def test_an_unreadable_mesh_membership_sets_undecidable():
    """``Router.merger_role`` cannot read the worker's meshes, so it has not
    shown that anybody lacks the role. The flag is what tells the probe so;
    without it the walk would be a confident 'nobody'."""
    router = _blind_router()
    found = router.stacked("/repo", "w1")
    assert found.holder is None
    assert found.undecidable is True
    assert "could not be read" in found.why


def test_the_independent_direction_flags_too():
    """``relation: independent`` routes through ``Router.independent``, whose
    walk is the leader one. A flag set only in ``stacked`` would leave every
    independent run reading an unreadable roster as a definite nobody --
    the arrangement this issue was measured in."""
    found = _blind_router().independent("/repo", "w1")
    assert found.holder is None
    assert found.undecidable is True, found.why


def test_a_definite_nobody_is_not_undecidable():
    """The mirror case: a walk that read everything and found nobody. This is
    the answer the workflow sends to a person, so it must not be flagged."""
    from claude_launcher.daemon import landing_route

    class _EmptyMesh:
        members: dict = {}

    class _MeshOk:
        def meshes_for_session(self, scope):
            return [{"mesh": "m", "handle": "w", "role": "worker"}]

        def get(self, name):
            return _EmptyMesh()

        def is_local_member(self, mesh, m):
            return True

    class _Mgr:
        def get(self, name):
            raise KeyError(name)

    found = landing_route.Router(_Mgr(), _MeshOk(), lambda s, r: []).stacked("/repo", "w1")
    assert found.holder is None
    assert found.undecidable is False, found.why


@pytest.mark.parametrize("where", ["merger_role", "merger", "leader"])
def test_every_unreadable_branch_raises_the_flag(where):
    """Guard the guard: the flag is only worth having if every place the walk
    gives up on reading actually sets it.

    Each branch is driven directly, not through ``stacked()``: the leader
    walk reads the same membership, so a broken ``merger_role`` is still
    caught by the fallback and the stacked-level test cannot tell the two
    apart. That is exactly how a branch loses its flag without any test
    going red.
    """
    from claude_launcher.daemon import landing_route

    class _BrokenMesh:
        def meshes_for_session(self, scope):
            raise RuntimeError("roster unreadable")

    class _Mgr:
        def __init__(self, names=()):
            self.names = names

        def get(self, name):
            if name in self.names:
                return type("S", (), {"exited": False, "sdef": None})()
            raise KeyError(name)

    def _holders(session, repo):
        raise RuntimeError("slot unreadable")

    blind: list = []
    if where == "merger_role":
        # the mesh membership the role is read in
        landing_route.Router(_Mgr(), _BrokenMesh(), _holders).merger_role(
            "w1", "p1", blind)
    elif where == "merger":
        # the run slots a session drives. The session must hold the role,
        # or the walk returns before it ever reads the slots -- the branch
        # under test.
        r = landing_route.Router(_Mgr(names={"p1"}), _MergerMesh(), _holders)
        holder, why = r.merger("p1", "/repo", "w1", blind)
        assert holder is None and "could not be read" in why, why
    else:
        # the mesh membership the leader search is read in
        landing_route.Router(_Mgr(), _BrokenMesh(), _holders).leader(
            "w1", [], "/repo", tried=set(), blind=blind)
    assert blind, f"{where} swallowed an unreadable source without recording it"


class _QuietMesh:
    """A mesh that reads normally and holds nobody."""

    def meshes_for_session(self, scope):
        return [{"mesh": "m", "handle": "p", "role": "worker"}]

    def get(self, name):
        return type("M", (), {"members": {}})()

    def is_local_member(self, mesh, member):
        return True


class _MergerMesh(_QuietMesh):
    """The same, with ``p1`` holding ``merger`` -- so the walk reaches the
    run slots instead of stopping at the role."""

    def get(self, name):
        member = type("R", (), {"session": "p1", "roles": ["merger"],
                                "handle": "p", "role": "worker"})()
        return type("M", (), {"members": {"p": member}})()


# --------------------------------------------------------------------------- #
# --channel: the channel's state as an exit code (claunch-1uvx5.5)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("channel,code", [
    ({"connected": True, "opened": False, "mesh": "m"}, 0),
    ({"connected": False, "join": "claunch", "why": "only in claunch"}, 3),
    ({"connected": False, "why": "no member"}, 4),
])
def test_the_channel_verdict_reads_the_daemons_channel(channel, code):
    assert gate.channel_verdict(_target(channel=channel)) == code
    assert (gate.JOINABLE, gate.NO_CHANNEL) == (3, 4)


def test_the_channel_verdict_keeps_the_routing_codes():
    nobody = {"owner": None, "holder": None, "why": "x", "passed": [],
              "refused": [], "undecidable": False}
    assert gate.channel_verdict(nobody) == gate.NO_TARGET
    assert gate.channel_verdict(None) == gate.CANNOT_TELL
    # a target with no channel in the answer (the plain path) cannot tell
    assert gate.channel_verdict(_target()) == gate.CANNOT_TELL


def test_channel_implies_connect_and_changes_only_its_own_exit(monkeypatch, capsys):
    seen = {}
    doc = _target(channel={"connected": False, "why": "no member"})

    def through(cwd, scope, relation, timeout, connect=False, join=False, wait=None):
        seen["connect"] = connect
        return doc, ""
    monkeypatch.setattr(gate._impl, "ask_through_gap", through)
    argv = ["--repo", "/repo", "--scope", "w1", "--relation", "stacked"]
    assert gate.main(argv + ["--channel"]) == gate.NO_CHANNEL
    assert seen["connect"] is True
    # without --channel the same answer is the plain routing verdict
    assert gate.main(argv) == gate.TARGET
    assert seen["connect"] is False


# --------------------------------------------------------------------------- #
# a git read the locale cannot decode (claunch-sw8kg)
# --------------------------------------------------------------------------- #
#
# `subprocess.run(text=True)` decodes with the process locale -- cp949 here.
# A UTF-8 child kills the reader thread and leaves `stdout` None, so
# `out.stdout.strip()` raised AttributeError *inside* `_git`, which is past the
# OSError catch below it. Nothing caught it, and `base_record`'s own `except
# Exception` turned it into "the tree records could not be read" -- a base that
# is dropped without saying the checkout's git was unreadable at all.

def test_a_git_read_the_locale_cannot_decode_is_cannot_tell(monkeypatch):
    """`_git` returns a code, never raises: it is the only reader in the walk
    that a broken stream can kill."""
    import subprocess as sp

    dead = sp.CompletedProcess(["git"], 0, stdout=None, stderr="")
    monkeypatch.setattr(sp, "run", lambda argv, **kw: dead)
    code, message = gate._git("/repo", "rev-parse", "HEAD")
    assert code != 0, "읽지 못한 것이 '읽었다'로 접혔다"
    assert message, "읽지 못한 이유가 비었다"


def test_the_git_read_asks_for_utf8(monkeypatch):
    import subprocess as sp

    seen = []

    def record(argv, **kw):
        seen.append(kw)
        return sp.CompletedProcess(argv, 0, stdout="abc\n", stderr="")

    monkeypatch.setattr(sp, "run", record)
    assert gate._git("/repo", "rev-parse", "HEAD") == (0, "abc")
    assert seen[0].get("encoding") == "utf-8"


def test_an_unreadable_git_is_a_reason_not_an_exception(monkeypatch):
    """The whole point of `_git`'s contract: it *returns* ``(code, message)``
    so a caller can fold a failure into its own answer. An AttributeError on
    the way out defeats that contract -- `base_record`'s `except Exception`
    then reports "the tree records could not be read", which points at the
    records file rather than at a git that could not be decoded."""
    import subprocess as sp

    dead = sp.CompletedProcess(["git"], 0, stdout=None, stderr="")
    monkeypatch.setattr(sp, "run", lambda argv, **kw: dead)
    code, message = gate._git("/repo", "merge-base", "--is-ancestor", "a", "b")
    assert code == 127, "읽지 못한 자식이 '성공'으로 접히면 안 된다"
    assert isinstance(message, str) and message
