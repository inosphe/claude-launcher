"""The session-name counter: auto-assignment never rewinds.

``daemon/manager.py`` used to pick the next session name by scanning for the
lowest free ``sN``. Two consequences of that scan are what these tests hold:

* a directory left behind by a failed creation kept its number forever, so the
  numbers a fleet had spent ran far ahead of the sessions it had;
* deleting such a directory made its number available again, so a session
  created *later* could be named lower than one created before it — and a
  recycled name makes two histories share one output log, one report directory
  and one worktree name.

The counter that replaces the scan is ``<launcher home>/daemon/session-seq.json``
(:mod:`claude_launcher.daemon.session_seq`). ``clear-sessions --logs`` deletes
directories and no longer frees names.

The manager is driven directly (no PTY) wherever the question is only about
what name it picks and what it leaves on disk.
"""

from __future__ import annotations

import asyncio
import json
import sys

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import paths, session_seq
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.session import DeadSession

#: The smallest harness that satisfies ``normalize``: one that is not claude,
#: so it needs no profile. The manager only has to *stage* these sessions, so
#: the command is never run.
CHILD = "import sys\nprint('READY')\n"


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _init_repo(path) -> None:
    """A repository to cut a worktree from.

    ``POST /api/sessions`` with a generated worktree name resolves the checkout
    against ``cwd``, so a request whose ``cwd`` is not a repository is refused
    before the session is staged. The worktree path is exercised only where
    there is something to cut from.
    """
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=path, check=True,
                       capture_output=True)

    git("init", "-q")
    git("config", "user.email", "probe@example.invalid")
    git("config", "user.name", "probe")
    (path / "f.txt").write_text("x\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "init")


def _record(mgr: SessionManager, name: str) -> DeadSession:
    """A record holding ``name``, without a PTY or a directory.

    The shape a restore leaves behind, and the one place a name can be taken
    without the filesystem saying so.
    """
    record = DeadSession(SessionDef(name=name, harness="claude", cwd="."), exit_code=0)
    mgr._sessions[name] = record
    return record


def _seq() -> int:
    return session_seq.read()[0]


def _filed_seq() -> int:
    """The number the counter *file* holds.

    :func:`_seq` answers a number even with no file, because it rebuilds one
    from the directories — which means it answers the same number whether or
    not the stage wrote anything. A test holding "the stage spent its number"
    must read the file, or it passes on the recovery path alone.
    """
    return json.loads(session_seq.file().read_text())[session_seq.NEXT]


def _take(mgr: SessionManager) -> str:
    """The next name, reserved -- what ``stage`` does, without a session.

    ``auto_name`` only proposes (see ``settle_name``), so a test that wants a
    number *spent* has to reserve it the way the manager does.
    """
    return mgr._reserve(mgr.auto_name(), auto=True)


def test_the_first_allocation_starts_at_zero_on_a_fresh_home(home):
    assert not session_seq.file().exists()
    assert _take(_manager()) == "s0"
    assert json.loads(session_seq.file().read_text()) == {"next": 1}


def test_the_counter_recovers_from_the_highest_directory_plus_one(home):
    """No counter file, but sessions already on disk: the next number is above
    every one of them, not the lowest gap among them.

    This is the case a migrated or hand-cleaned home hits, and the one where a
    "lowest free" answer would collide with a name that is in use.
    """
    for name in ("s0", "s1", "s4", "s1305-rev", "job-3"):
        paths.session_dir(name).mkdir(parents=True)

    number, source = session_seq.read()
    assert number == 5
    assert source.startswith("recovered")

    assert _take(_manager()) == "s5"
    assert _seq() == 6


def test_the_counter_recovers_from_a_record_whose_directory_is_gone(home):
    """Both sources are needed. ``clear-sessions --logs`` takes the directory
    and leaves the record's name in the durable store, so a recovery that read
    only directories would hand that name out again."""
    paths.session_dir("s2").mkdir(parents=True)

    mgr = _manager()
    _record(mgr, "s9")  # a record with no directory at all
    # Nothing on disk says 9; the registry does.
    assert session_seq.recover(records=list(mgr._sessions)) == 10
    assert _take(mgr) == "s10"


def test_a_corrupt_counter_file_recovers_instead_of_failing(home):
    paths.session_dir("s7").mkdir(parents=True)
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    session_seq.file().write_text("{not json", encoding="utf-8")

    number, source = session_seq.read()
    assert number == 8
    assert "unusable document" in source
    assert _take(_manager()) == "s8"


def test_an_unusable_value_recovers_rather_than_being_handed_out(home):
    paths.session_dir("s2").mkdir(parents=True)
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    for broken in ('{"next": -4}', '{"next": "9"}', '{"next": true}', '{}'):
        session_seq.file().write_text(broken, encoding="utf-8")
        number, source = session_seq.read()
        assert number == 3, broken
        assert source.startswith("recovered"), broken


def test_allocation_steps_by_one_and_advances_the_counter(home):
    mgr = _manager()
    assert [_take(mgr) for _ in range(4)] == ["s0", "s1", "s2", "s3"]
    assert _seq() == 4
    # Each name was reserved: the directory exists before the counter moved.
    for name in ("s0", "s1", "s2", "s3"):
        assert paths.session_dir(name).is_dir()


def test_deleting_the_counter_does_not_rewind_the_numbers(home):
    """The whole point of the change: erasing state must not hand a live
    session's name to a new one.

    The counter is rebuilt from the directories, so a deleted counter file
    resumes above them. A deleted *directory* (``clear-sessions --logs``) frees
    no number either, because the counter does not look at directories again
    once it has a value.
    """
    mgr = _manager()
    for _ in range(3):
        _take(mgr)

    session_seq.file().unlink()
    assert _take(mgr) == "s3"

    # Now delete every directory, as `clear-sessions --logs` would, and the
    # counter still stands: numbers already handed out are spent.
    import shutil
    for name in ("s0", "s1", "s2", "s3"):
        shutil.rmtree(paths.session_dir(name))
    assert _take(mgr) == "s4"


def test_a_name_already_on_disk_is_stepped_over_and_the_counter_moves(home):
    """A person's ``s9000`` costs the sequence nothing, but a *number* the
    counter points at that is taken is skipped and the counter moved past it —
    otherwise every allocation would retry the same taken pair."""
    paths.session_dir("s0").mkdir(parents=True)
    paths.session_dir("s1").mkdir(parents=True)
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    session_seq.file().write_text('{"next": 0}')

    assert _take(_manager()) == "s2"
    assert _seq() == 3


def test_a_hand_chosen_name_does_not_consume_a_number(home):
    """``settle_name`` with a name that is not in the sequence leaves the
    counter exactly where it was: the numbers are the auto-assignment's, and a
    person typing ``s9000`` or ``s1305-rev`` is not asking it to skip theirs."""
    mgr = _manager()
    assert _take(mgr) == "s0"
    before = _seq()

    assert mgr.settle_name("s9000") == "s9000"
    assert mgr.settle_name("s1305-rev") == "s1305-rev"
    assert mgr.settle_name("job-17") == "job-17"
    assert _seq() == before

    # And the sequence carries on from where it was, not from s9000.
    assert mgr.settle_name("") == "s1"


def test_a_hand_chosen_numeric_name_does_not_move_the_counter(home, tmp_path):
    """The shape of a name says nothing about where it came from.

    ``s9000`` typed by a person is in the sequence's own format but is not a
    number the sequence spent, so creating a session with it must leave the
    counter where it was. Moving it to 9001 is the issue's own symptom — the
    auto numbers running ahead of the fleet — reached from the other side.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        assert _take(mgr) == "s0"

        hand = mgr.stage(SessionDef(name="s9000", harness="py", cwd=str(tmp_path)))
        assert hand.sdef.name == "s9000"
        assert _seq() == 1, "a hand-given s9000 spent the sequence's numbers"

        # The auto sequence carries on from 1, and steps over the hand name if
        # it ever reaches it.
        assert _take(mgr) == "s1"
        for name in ("s0", "s1", "s9000"):
            mgr.discard(name)

    asyncio.run(run())


def test_a_child_that_named_no_child_still_spends_its_number(home, tmp_path):
    """``stage_child`` settles a candidate and puts it on the definition before
    calling ``stage``, so ``stage`` sees a filled-in name. Read as "the caller
    chose", that would leave the counter behind while the directory is made —
    and the next allocation would step over a number for no reason.

    ``stage_child`` therefore passes ``auto`` explicitly. This test drives it
    through a real spawn so the flag cannot silently go missing again.

    Since claunch-yz8ns the name a child without one gets is its parent's
    (``boss-a``) rather than the root sequence's ``s0``, and the counter it
    spends is the parent's. The flag matters just as much there: read as "the
    caller chose", a child would leave its parent's counter behind and the next
    child would be named over the first one's directory.
    """
    _register_py_harness()
    # A spawned child inherits its parent's profile by default; letting the
    # request name one is what puts a child through stage_child with no
    # name at all, which is the path this test is about.
    store.update(
        lambda doc: doc.update({"spawn": {"allow_profile": True, "allow_cwd": True}})
    )

    async def run():
        mgr = _manager()
        parent = mgr.stage(SessionDef(name="boss", harness="py", cwd=str(tmp_path)))
        child = mgr.stage_child("boss", {"profile": "py", "cwd": str(tmp_path)})
        assert child.sdef.name == "boss-a", child.sdef.name
        # The suffix was spent, not merely used for a directory: the file must
        # say so (the directories alone would answer the same after a loss).
        assert session_seq.file().exists(), "the child's stage wrote no counter"
        document = json.loads(session_seq.file().read_text())
        assert document[session_seq.CHILDREN] == {"boss": 1}
        assert document[session_seq.NEXT] == 0, (
            "a child allocation moved the root counter"
        )

        # And the next child of the same parent is consecutive, not boss-a.
        assert mgr.auto_child_name("boss") == "boss-b"
        assert _child(mgr, "boss") == "boss-b"

        for name in ("boss", "boss-a", "boss-b"):
            mgr.discard(name)

    asyncio.run(run())


def test_the_web_worktree_path_still_spends_its_number(home, tmp_path):
    """``POST /api/sessions`` with a generated worktree name settles a
    candidate into ``body["name"]`` before ``stage`` sees it. That is a
    counter name, so the counter must move — otherwise every web session made
    with a worktree would leave a number behind.

    The request must actually succeed here. An earlier version of this test
    wrapped its assertion in ``if resp.status in (200, 201)``, which reads as a
    pass when the route refuses the request: the path it exists to hold never
    ran. ``cwd`` is a real repository, because the route cuts a checkout from
    it, and a directory that is not one refuses the request with 400.
    """
    import asyncio as _asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    _register_py_harness()
    _init_repo(tmp_path)

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "", "worktree": "", "profile": "py",
                      "cwd": str(tmp_path), "task": ""},
                headers={"Authorization": "Bearer sekrit"},
            )
            assert resp.status in (200, 201), (resp.status, await resp.text())
            name = str((await resp.json()).get("name") or "")
            assert name.startswith("s"), name
            assert paths.session_dir(name).is_dir()
            # The counter *file* has to carry it, not just the directory: with
            # no file ``session_seq.read()`` rebuilds the number from the
            # directories and answers the same value whether or not the stage
            # ever wrote one.
            assert session_seq.file().exists(), "the stage never wrote the counter"
            assert _filed_seq() == int(name[1:]) + 1
        finally:
            await client.close()
            await mgr.shutdown_all()

    _asyncio.run(run())


def test_a_hand_chosen_numeric_name_is_stepped_over_when_reached(home):
    """A person's ``s1`` is a name in the sequence's own shape, so the sequence
    has to step over it when it gets there — without being told what the
    person's number was."""
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    session_seq.file().write_text('{"next": 0}')
    paths.session_dir("s1").mkdir(parents=True)

    mgr = _manager()
    assert _take(mgr) == "s0"
    # s1 is taken by a person's session: the sequence steps to s2.
    assert _take(mgr) == "s2"


def test_a_record_without_a_directory_still_holds_its_name(home):
    """A restored record is a name in use even when nobody has made its
    directory yet, so the manager's own registry is consulted too."""
    mgr = _manager()
    _record(mgr, "s0")
    assert _take(mgr) == "s1"


def test_settle_name_refuses_a_name_a_record_holds(home):
    mgr = _manager()
    _record(mgr, "s3")
    try:
        mgr.settle_name("s3")
    except ManagerError as exc:
        assert "already exists" in str(exc)
    else:  # pragma: no cover - the assertion above is the point
        raise AssertionError("settle_name took a name a record holds")


def test_the_name_settled_is_the_name_the_stage_then_reserves(home, tmp_path):
    """The caller cuts a worktree named for the settled name; the session must
    then actually get it. Settling writes nothing, so this checks the pair —
    candidate, then reservation — lands on one name."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        name = mgr.settle_name("")
        assert name == "s0"
        session = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == name
        assert paths.session_dir(name).is_dir()
        mgr.discard(name)

    asyncio.run(run())


def test_a_staged_session_does_not_take_a_second_number(home, tmp_path):
    """``stage`` settles a candidate and reserves it: one number, one directory.

    A second reservation would make every session appear to consume two.
    """
    _register_py_harness()

    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == "s0"
        assert _seq() == 1
        mgr.discard("s0")

    asyncio.run(run())


def test_a_named_staged_session_leaves_the_counter_alone(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        session = mgr.stage(SessionDef(name="mine", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == "mine"
        assert not session_seq.file().exists()
        mgr.discard("mine")

    asyncio.run(run())


def test_a_discarded_session_does_not_give_its_number_back(home, tmp_path):
    """The counter never rewinds. An attempt that fails after taking a name
    costs that number, which is cheaper than a rule that decides case by case
    whether a failed attempt may safely return one — that rule is where a
    double allocation would come from."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        mgr.discard("s0")
        assert _take(mgr) == "s1"

    asyncio.run(run())


def test_within_process_allocation_hands_out_no_duplicate(home):
    """Two creators that read the counter at the same moment must not both
    write ``N + 1``: the read-decide-write is one critical section, and the
    directory is the reservation for anything outside it."""
    import threading

    mgr = _manager()
    names: list = []
    errors: list = []
    barrier = threading.Barrier(8)

    def take():
        try:
            barrier.wait()
            names.append(_take(mgr))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=take) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(names) == 8
    assert len(set(names)) == 8, names
    assert _seq() == 8


def test_two_managers_in_one_home_do_not_collide(home):
    """The directory is the reservation, so a second manager — another
    daemon's view of the same home — steps over a name the first one made
    even when both read the same counter value."""
    first, second = _manager(), _manager()
    assert _take(first) == "s0"
    # Rewind the counter as if the second manager had read it before the first
    # one wrote: _reserve finds the candidate taken and takes the next number.
    session_seq.file().write_text('{"next": 0}')
    assert _take(second) == "s1"
    assert _seq() == 2


def test_settle_name_spends_nothing_when_the_request_is_refused(home, tmp_path):
    """The regression that made this split necessary.

    ``POST /api/sessions`` settles a name so the worktree can be named after
    it, and then checks the worktree, the harness, the profile and the kind.
    Every one of those can still refuse the request. A ``settle_name`` that
    reserved the name would therefore leave one spent number and one empty
    directory for every rejected form — 3,824 of those directories is the
    measurement that started this issue.

    So: settling a name must leave the counter file untouched and no directory
    behind, and only staging (which happens after the last refusal) may spend.
    """
    _register_py_harness()
    mgr = _manager()

    name = mgr.settle_name("")
    assert name == "s0"
    # Nothing spent, nothing on disk.
    assert not session_seq.file().exists()
    assert not paths.session_dir("s0").is_dir()

    # Settling again answers the same candidate: it was never reserved.
    assert mgr.settle_name("") == "s0"

    # Only the stage -- past every check -- spends the number.
    async def run():
        session = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == "s0"
        assert _seq() == 1
        assert paths.session_dir("s0").is_dir()
        mgr.discard("s0")

    asyncio.run(run())


def test_a_candidate_taken_meanwhile_is_replaced_at_stage(home, tmp_path):
    """A settled name is a proposal. Another creator can take it before the
    stage reserves it, and the stage then takes the next number instead of
    failing a request that is otherwise ready to run."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        candidate = mgr.settle_name("")
        assert candidate == "s0"
        # Another creator wins the race.
        paths.session_dir("s0").mkdir(parents=True)

        session = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == "s1"
        mgr.discard("s1")

    asyncio.run(run())


def test_a_person_may_reuse_a_name_whose_directory_outlived_its_record(home, tmp_path):
    """``clear-sessions --logs`` can leave a directory with no record (or the
    reverse). A hand-given name is the person's to reuse — master let them, and
    this change does not take that away. Only the auto sequence must never
    reuse a number."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        paths.session_dir("mine").mkdir(parents=True)
        session = mgr.stage(SessionDef(name="mine", harness="py", cwd=str(tmp_path)))
        assert session.sdef.name == "mine"
        mgr.discard("mine")

    asyncio.run(run())


def test_clear_sessions_does_not_free_a_number(home):
    """``clear --logs`` drops the record and the directory; the counter keeps
    the number spent. The CLI says so in its help."""
    mgr = _manager()
    _record(mgr, "s0")
    paths.session_dir("s0").mkdir(parents=True)
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    session_seq.file().write_text('{"next": 1}')

    removed = mgr.clear(logs=True)
    assert removed == ["s0"]
    assert not paths.session_dir("s0").is_dir()

    assert mgr.auto_name() == "s1"


# --------------------------------------------------------------------------- #
# Child names (claunch-yz8ns): a spawn is named after its parent
#
# ``<parent>-a`` for a root's children, ``<parent>-1`` for theirs, and so on.
# The user's rule names the shape by level, so these tests hold the level and
# the counter separately: a wrong suffix for a level and a recycled suffix both
# look like "a plausible name" from outside.
# --------------------------------------------------------------------------- #

def _child(mgr: SessionManager, parent: str) -> str:
    """The next child name, reserved -- what ``stage_child`` ends up doing."""
    return mgr._reserve(
        mgr.auto_child_name(parent), auto=True, parent=parent
    )


def test_a_roots_child_is_named_with_a_letter(home, tmp_path):
    """Level 2 of the user's rule: ``s1234-a``, then ``s1234-b``."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        assert root.sdef.name == "s0"

        first = mgr.stage_child(root.sdef.name, {})
        assert first.sdef.name.startswith("s0-"), first.sdef.name
        assert first.sdef.parent == "s0"
        assert mgr.depth(first.sdef.name) == 1

        second = mgr.stage_child(root.sdef.name, {})
        assert second.sdef.name != first.sdef.name
        assert second.sdef.name[len("s0-"):].isalpha(), second.sdef.name

        for name in (root.sdef.name, first.sdef.name, second.sdef.name):
            mgr.discard(name)

    asyncio.run(run())


def test_a_grandchild_is_named_with_a_number(home, tmp_path):
    """Levels 3 and below: ``s0-a-1``, then ``s0-a-1-1``."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = mgr.stage(SessionDef(name="", harness="py", cwd=str(tmp_path)))
        child = mgr.stage_child(root.sdef.name, {})
        grandchild = mgr.stage_child(child.sdef.name, {})
        suffix = grandchild.sdef.name[len(child.sdef.name) + 1:]
        assert grandchild.sdef.name.startswith(child.sdef.name + "-")
        assert suffix.isdigit(), grandchild.sdef.name

        great = mgr.stage_child(grandchild.sdef.name, {})
        assert great.sdef.name.startswith(grandchild.sdef.name + "-")
        assert great.sdef.name[len(grandchild.sdef.name) + 1:].isdigit()

        for name in (root.sdef.name, child.sdef.name, grandchild.sdef.name,
                     great.sdef.name):
            mgr.discard(name)

    asyncio.run(run())


def test_the_suffix_shape_comes_from_the_level_not_from_siblings(home):
    """``child_suffix`` is the whole rule in one place, so it is held there.

    Every child of a root counts in letters — including the 27th, which the
    ``z`` boundary has to widen — and every level below counts in numbers from
    one. Read off a sibling count instead, level 3 would start at ``a`` too.
    """
    assert [session_seq.child_suffix(i, 0) for i in range(3)] == ["a", "b", "c"]
    assert session_seq.child_suffix(25, 0) == "z"
    assert session_seq.child_suffix(26, 0) == "aa"
    assert [session_seq.child_suffix(i, 1) for i in range(3)] == ["1", "2", "3"]
    assert [session_seq.child_suffix(i, 4) for i in range(2)] == ["1", "2"]


def test_each_parent_counts_its_children_separately(home):
    """Two roots' children must not share a counter: the second root's first
    child has to be ``-a`` even after the first root has spent several."""
    first, second = _manager(), _manager()
    paths.session_dir("s0").mkdir(parents=True)
    paths.session_dir("s1").mkdir(parents=True)

    assert _child(first, "s0") == "s0-a"
    assert _child(first, "s0") == "s0-b"
    assert _child(first, "s1") == "s1-a"
    assert _child(second, "s0") == "s0-c"


def test_a_child_suffix_is_not_handed_out_again_after_clear_sessions(home):
    """The reason a child counter exists at all (the user's own question).

    ``clear-sessions --logs`` deletes the directory and drops the record. A
    suffix recomputed from the directories would then start again at ``-a``,
    and two sessions would share one output log, report directory and worktree
    name — exactly what the root counter was built to stop.
    """
    first = _manager()
    assert _child(first, "s0") == "s0-a"
    assert _child(first, "s0") == "s0-b"

    second = _manager()
    _record(second, "s0-a")
    _record(second, "s0-b")
    assert second.clear(logs=True) == ["s0-a", "s0-b"]
    assert not paths.session_dir("s0-a").is_dir()

    assert _child(second, "s0") == "s0-c"


def test_a_child_counter_survives_the_file_being_deleted(home):
    """The counter is rebuilt from the directories, as the root one is: a home
    whose ``session-seq.json`` was lost must not restart at ``-a``."""
    mgr = _manager()
    assert _child(mgr, "s0") == "s0-a"
    assert _child(mgr, "s0") == "s0-b"

    session_seq.file().unlink()
    assert _child(_manager(), "s0") == "s0-c"


def test_a_document_without_a_children_table_still_allocates_children(home):
    """Every counter file written before this change has one key. Reading it
    must not raise, and the children it has already made on disk are counted —
    the table is only an accelerator over the directories, not the truth."""
    paths.session_dir("s0").mkdir(parents=True)
    paths.session_dir("s0-a").mkdir(parents=True)
    session_seq.file().parent.mkdir(parents=True, exist_ok=True)
    session_seq.file().write_text('{"next": 1}')

    mgr = _manager()
    assert mgr.auto_child_name("s0") == "s0-b"
    assert _child(mgr, "s0") == "s0-b"
    document = json.loads(session_seq.file().read_text())
    assert document[session_seq.NEXT] == 1, "a child allocation moved the root counter"
    assert document[session_seq.CHILDREN] == {"s0": 2}
    # The next root is still the root sequence's, untouched by the child.
    assert _take(mgr) == "s1"


def test_the_reservation_is_the_directory_not_the_counter(home):
    """A child name the filesystem already holds is stepped over, and the
    counter only moves for the name that was actually taken."""
    paths.session_dir("s0").mkdir(parents=True)
    paths.session_dir("s0-a").mkdir(parents=True)

    mgr = _manager()
    assert mgr.auto_child_name("s0") == "s0-b"
    assert _child(mgr, "s0") == "s0-b"
    assert paths.session_dir("s0-b").is_dir()


def test_a_persons_child_name_gets_no_suffix_rule(home, tmp_path):
    """A name a person typed is used as it is, whatever its shape — the rule
    applies to auto-assigned names only."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        root = mgr.stage(SessionDef(name="boss", harness="py", cwd=str(tmp_path)))
        assert root.sdef.name == "boss"
        child = mgr.stage_child("boss", {"name": "mine"})
        assert child.sdef.name == "mine"
        mgr.discard("mine")
        mgr.discard("boss")

    asyncio.run(run())


def test_a_child_of_a_person_named_session_extends_that_name(home):
    """The rule reads off the parent's name, so a hand-named parent's children
    are still named after it — ``mine-a``, not an ``sN``."""
    paths.session_dir("mine").mkdir(parents=True)
    mgr = _manager()
    assert mgr.auto_child_name("mine") == "mine-a"


def test_a_child_allocation_spends_the_child_counter_and_not_the_root_one(home):
    """The two counters are separate facts, and the file keeps both: a root
    allocation must not disturb a parent's next suffix, and the reverse."""
    mgr = _manager()
    assert _take(mgr) == "s0"
    assert _child(mgr, "s0") == "s0-a"
    assert _take(mgr) == "s1"
    assert _child(mgr, "s0") == "s0-b"
    document = json.loads(session_seq.file().read_text())
    assert document[session_seq.NEXT] == 2
    assert document[session_seq.CHILDREN] == {"s0": 2}


def test_a_persons_long_suffix_does_not_move_the_child_counter(home):
    """A child name a person typed is not a step of the sequence.

    ``s29-urgentmsg`` has the parent-and-a-suffix SHAPE, and decoding its
    ``urgentmsg`` as a base-26 letter index would put the next child of ``s29``
    hundreds of letters past ``z``. The auto shape is short (``a``..``zz``), and
    anything longer in a parent's namespace is somebody's own name.
    """
    paths.session_dir("s29").mkdir(parents=True)
    paths.session_dir("s29-urgentmsg").mkdir(parents=True)
    paths.session_dir("s29-brdsc").mkdir(parents=True)

    assert session_seq.child_names("s29") == ("s29", 0)
    assert _manager().auto_child_name("s29") == "s29-a"


def test_the_suffix_the_generator_makes_is_the_suffix_it_reads_back(home):
    """A name ``child_suffix`` writes must decode to the index it came from.

    This is the property the two decoders and the generator must share, at
    every level and *past the lengths a person's name defence would reject*:
    index 26 is ``aa`` at the root's children and ``27`` below it, index 99 is
    ``cv`` and ``100``, index 702 is ``zz`` and ``aaa``. Both of the last two
    are the boundary the rework was about (claunch-yz8ns, reported by
    s6551-rev): ``claim_child`` read them back as ``None``, so
    ``allocate_child`` proposed a name it could never reserve and looped.
    """
    for depth in (0, 1, 3):
        for index in (0, 1, 25, 26, 27, 98, 99, 100, 700, 701, 702, 703):
            suffix = session_seq.child_suffix(index, depth)
            assert session_seq._suffix_index(suffix, depth) == index, (
                f"depth {depth} index {index} wrote {suffix!r}, which reads "
                f"back as {session_seq._suffix_index(suffix, depth)!r}"
            )


def test_the_hundredth_child_of_a_parent_below_the_root_is_named(home):
    """The 100th child reserves and terminates instead of looping.

    ``s0-a``'s children count in numbers, so its 100th is ``s0-a-100`` — a
    three-character suffix. Before the rework the decoder refused it, so every
    reservation answered ``False`` and ``allocate_child`` retried the same
    candidate forever; this test fails by hanging, not by asserting, which is
    why it is bounded rather than left to pytest's own timeout.
    """
    paths.session_dir("s0").mkdir(parents=True)
    paths.session_dir("s0-a").mkdir(parents=True)
    session_seq.commit_child("s0-a", 98)  # 99 children taken, the next is the 100th

    import threading

    answer = {}

    def allocate():
        answer["name"] = session_seq.allocate_child("s0-a", 1)

    worker = threading.Thread(target=allocate, daemon=True)
    worker.start()
    worker.join(20)
    assert not worker.is_alive(), "allocate_child did not terminate within 20s"
    assert answer["name"] == "s0-a-100"
    assert paths.session_dir("s0-a-100").is_dir()
    assert json.loads(session_seq.file().read_text())[session_seq.CHILDREN]["s0-a"] == 100


def test_the_seven_hundred_and_third_child_of_a_root_is_named(home):
    """``zz`` is index 701; the next root child is ``aaa`` and must reserve.

    Same defect, seen at the letter level: a two-letter bound reads ``aaa`` as
    ``None``. The bound still applies where it was meant — a person's
    ``s0-urgentmsg`` does not move the counter (held by
    ``test_a_persons_long_suffix_does_not_move_the_child_counter``) — because
    it now lives in the directory scan and not in the decoder.
    """
    paths.session_dir("s0").mkdir(parents=True)
    # ``commit_child(base, i)`` records that index ``i`` was handed out, so the
    # table holds ``i + 1`` as the NEXT index. Recording 701 makes 702 — the
    # ``aaa`` level — the next one to hand out.
    session_seq.commit_child("s0", 701)

    import threading

    answer = {}

    def allocate():
        answer["name"] = session_seq.allocate_child("s0", 0)

    worker = threading.Thread(target=allocate, daemon=True)
    worker.start()
    worker.join(20)
    assert not worker.is_alive(), "allocate_child did not terminate within 20s"
    assert answer["name"] == "s0-aaa"
    assert paths.session_dir("s0-aaa").is_dir()
