"""The child-name index answers what the directory walk answered, without the walk.

``/api/sessions/check`` asks for a child's next name before every create, and
a parent with no ``children`` entry in the counter file got its answer from a
walk of every session directory with one ``is_dir`` (a ``stat``) per entry, on
the daemon's loop: 10,577 entries and a 6.6 s loop stall on a cold disk cache
(claunch-lrt95.16). The answer now comes from one table per sessions root,
rebuilt only when that root's mtime moved, and the routes ask for the name off
the loop.

What holds here:

* the table's answer is the walk's answer for every base, including the
  short-suffix bound (``_DISK_LETTER_LIMIT`` / ``_DISK_NUMBER_LIMIT``,
  claunch-yz8ns) and the named instances' roots;
* a directory made by someone else (another instance, the CLI, a person) is
  counted on the next question, and an unchanged root is not read again;
* 10,000 directories with a slow ``stat`` answer in under 100 ms;
* every route that settles a name -- the check, a worktree create and an
  ordinary create (claunch-lrt95.16.1) -- keeps the loop ticking while it is
  slow;
* the ordinary create also reserves the name and records the session's
  location off the loop (claunch-lrt95.16.1.1), and a definition refused after
  that gives its tree back.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import random
import time

import pytest

from claude_launcher.daemon import paths, session_seq
from claude_launcher.daemon.manager import SessionManager

#: How long a slowed call takes, and the loop lag a test accepts meanwhile --
#: the numbers ``tests/test_loop_lag_slow_disk.py`` uses.
SLOW = 0.5
LAG_LIMIT = 0.2


@pytest.fixture(autouse=True)
def _fresh_index(monkeypatch):
    """Every test starts with no table, as a daemon does at boot."""
    monkeypatch.setattr(session_seq, "_indexes", {})


def _walk(base: str) -> int:
    """The walk the index replaced, verbatim (session_seq before claunch-lrt95.16),
    over ``dirs()`` -- the reference the index must agree with."""
    prefix = base + "-"
    highest = -1
    for name in session_seq.dirs():
        if not name.startswith(prefix):
            continue
        head = name[len(prefix):].split("-", 1)[0]
        if not head:
            continue
        index = None
        if len(head) <= session_seq._DISK_LETTER_LIMIT:
            index = session_seq._letter_index(head)
        if index is None and len(head) <= session_seq._DISK_NUMBER_LIMIT:
            index = session_seq._number_index(head)
        if index is not None:
            highest = max(highest, index)
    return highest + 1


def _age(root: pathlib.Path, seconds: float = 60.0) -> None:
    """Move ``root``'s mtime into the past, out of the racy window, as a root
    nobody touched for a while reads."""
    then = time.time() - seconds
    os.utime(root, (then, then))


def _roots(home) -> list:
    main = paths.base_home() / "daemon" / "sessions"
    other = paths.base_home() / "daemons" / "other" / "sessions"
    for root in (main, other):
        root.mkdir(parents=True, exist_ok=True)
    return [main, other]


_HEADS = ["a", "b", "z", "aa", "zz", "aaa", "1", "2", "9", "10", "99", "100",
          "rev", "urgentmsg", "A", "x1", ""]


def _random_name(rng: random.Random) -> str:
    parts = [rng.choice(["s1", "s12", "s29", "boss", "job"])]
    for _ in range(rng.randint(0, 3)):
        parts.append(rng.choice(_HEADS))
    return "-".join(parts)


def test_the_index_answers_what_the_walk_answers_for_every_base(home):
    rng = random.Random(1216)
    main, other = _roots(home)
    names = set()
    for _ in range(600):
        name = _random_name(rng)
        names.add(name)
        (rng.choice([main, other]) / name).mkdir(exist_ok=True)
    # A file is not a session directory, in the walk or in the table.
    (main / "s1-q").write_text("not a dir", encoding="utf-8")

    bases = {"", "nobody", "s1-q"}
    for name in names:
        parts = name.split("-")
        bases.update("-".join(parts[:i]) for i in range(1, len(parts) + 1))
    assert len(bases) > 50

    for base in sorted(bases):
        assert session_seq._children_on_disk(base) == _walk(base), base


def test_the_index_keeps_the_short_suffix_bound(home):
    main, _ = _roots(home)
    for name in ("s29-urgentmsg", "s29-aaa", "s29-100", "s29-b", "s29-b-99"):
        (main / name).mkdir()
    # ``urgentmsg``, ``aaa`` and ``100`` are a person's names, not a count.
    assert session_seq._children_on_disk("s29") == 2  # one past "b"
    assert session_seq._children_on_disk("s29-b") == 99  # one past "99"


def test_a_directory_made_elsewhere_is_counted_and_a_quiet_root_is_not_reread(
    home, monkeypatch,
):
    main, other = _roots(home)
    (main / "boss-a").mkdir()
    _age(main)
    _age(other)

    reads: list = []
    real = session_seq._scan

    def counted(root):
        reads.append(str(root))
        return real(root)

    monkeypatch.setattr(session_seq, "_scan", counted)

    assert session_seq._children_on_disk("boss") == 1
    first = len(reads)
    assert session_seq._children_on_disk("boss") == 1
    assert len(reads) == first, "an unchanged root was read again"

    # Another instance (or the CLI, or a person) makes a directory: the root's
    # mtime moves, so the next question reads that root -- and only that one.
    (other / "boss-c").mkdir()
    assert session_seq._children_on_disk("boss") == 3
    assert reads[first:] == [str(other)], reads[first:]


def test_a_root_changed_within_the_racy_window_is_read_again(home):
    """An mtime as recent as the scan may hide an entry made in the same tick
    after it, so such a table is used once and rebuilt on the next question."""
    main, _ = _roots(home)
    (main / "boss-a").mkdir()
    assert session_seq._children_on_disk("boss") == 1
    held = session_seq._indexes[str(main)]
    assert held[0] is None, "a fresh root's table was trusted"
    # Pretend the next entry landed in the same mtime tick.
    stamp = os.stat(main).st_mtime_ns
    (main / "boss-d").mkdir()
    os.utime(main, ns=(stamp, stamp))
    assert session_seq._children_on_disk("boss") == 4


def test_ten_thousand_directories_with_a_slow_stat_answer_under_100ms(
    home, monkeypatch,
):
    main, _ = _roots(home)
    for i in range(10_000):
        os.mkdir(main / f"s{i}")
    for name in ("boss-a", "boss-b"):
        os.mkdir(main / name)
    _age(main)

    # A cold disk cache: every ``stat`` of a session directory costs a
    # millisecond. The walk paid it 10,000 times; the table pays none.
    real_is_dir = pathlib.Path.is_dir
    sessions = str(main)

    def slow_is_dir(self, *args, **kwargs):
        if str(self).startswith(sessions):
            time.sleep(0.001)
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "is_dir", slow_is_dir)

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    session_seq.warm()
    started = time.monotonic()
    name = mgr.auto_child_name("boss")
    took = time.monotonic() - started
    assert name == "boss-c"
    assert took < 0.1, f"auto child name took {took:.3f}s over 10,000 directories"


def _slow_settle(monkeypatch):
    real = SessionManager.settle_name

    def slow(self, *args, **kwargs):
        time.sleep(SLOW)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SessionManager, "settle_name", slow)


async def _max_lag(work):
    """Run ``work`` with a 10 ms ticker; the ticker's largest lateness and
    ``work``'s result (``tests/test_loop_lag_slow_disk.py``'s helper)."""
    lags = []
    done = asyncio.Event()

    async def tick():
        while not done.is_set():
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            lags.append(time.monotonic() - t0 - 0.01)

    ticker = asyncio.ensure_future(tick())
    await asyncio.sleep(0.03)
    try:
        result = await work
    finally:
        done.set()
        await ticker
    return max(lags), result


def _post_lag(route: str, body: dict):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app

    async def go():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async def post():
                resp = await client.post(
                    route, headers={"Authorization": "Bearer sekrit"}, json=body)
                return resp.status, await resp.json()

            return await _max_lag(post())
        finally:
            await mgr.shutdown_all()
            await client.close()

    return asyncio.run(go())


def test_the_check_route_settles_the_name_off_the_loop(home, monkeypatch):
    _slow_settle(monkeypatch)
    lag, (status, doc) = _post_lag("/api/sessions/check", {"beads": False})
    assert status == 200, doc
    assert doc["name"] == "s0", doc
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s name settle"


def test_the_create_route_settles_a_worktree_name_off_the_loop(
    home, monkeypatch, tmp_path,
):
    """A create that cuts a generated worktree settles the session's name
    first, to name the checkout after it. Refused right after (the cwd is no
    repository), so the settle's lag is all this measures."""
    _slow_settle(monkeypatch)
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    lag, (status, doc) = _post_lag(
        "/api/sessions",
        {"beads": False, "worktree": "", "cwd": str(plain)})
    assert status >= 400, doc
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s name settle"



def _slow_auto_names(monkeypatch):
    """Slow the half of a settle that reads the disk -- the counter's next
    name -- and leave the check of a filled-in name as it is, since stage()
    still makes that check on the loop and it reads nothing."""
    for attr in ("auto_name", "auto_child_name"):
        real = getattr(SessionManager, attr)

        def slow(self, *args, _real=real, **kwargs):
            time.sleep(SLOW)
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(SessionManager, attr, slow)


_PY_CHILD = "import sys\nfor line in sys.stdin:\n    print(line.strip())\n"


def _register_py_profile() -> None:
    """A profile whose harness is a plain python loop, so a create gets past
    the profile check to stage() (``tests/test_session_check_workspace.py``)."""
    import sys

    from claude_launcher import lineage, profile, store

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", _PY_CHILD]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


@pytest.mark.parametrize("extra, name", [
    ({}, "s0"),
    ({"parent": "boss"}, "boss-a"),
], ids=["root", "child"])
def test_the_create_route_settles_an_automatic_name_off_the_loop(
    home, monkeypatch, tmp_path, extra, name,
):
    """A create with no worktree and no name -- the form's and the CLI's
    ordinary one -- settles the counter's next name before stage() reserves
    it (claunch-lrt95.16.1). It used to settle inside stage(), on the loop:
    0.497 s of lag for this 0.5 s settle."""
    _register_py_profile()
    _slow_auto_names(monkeypatch)
    lag, (status, doc) = _post_lag("/api/sessions", {
        "beads": False, "profile": "py", "cwd": str(tmp_path), **extra})
    assert status < 300, doc
    assert doc["name"] == name, doc
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s name settle"


def _linked_worktree(tmp_path: pathlib.Path) -> pathlib.Path:
    """A linked worktree: the location record takes ownership of one, with
    ``git`` runs and a trees.json write (claunch-fnu6g A)."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q", "-b", "master"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, check=True)
    tree = tmp_path / "tree"
    subprocess.run([*git, "worktree", "add", "-q", str(tree)], cwd=repo, check=True)
    return tree


def _slow(monkeypatch, module, *names):
    for attr in names:
        real = getattr(module, attr)

        def slow(*args, _real=real, **kwargs):
            time.sleep(SLOW)
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, attr, slow)


@pytest.mark.parametrize("slowed", ["reserve", "location"])
@pytest.mark.parametrize("extra, name", [
    ({}, "s0"),
    ({"parent": "boss"}, "boss-a"),
], ids=["root", "child"])
def test_the_create_route_prepares_the_session_off_the_loop(
    home, monkeypatch, tmp_path, extra, name, slowed,
):
    """After the name is settled, stage() reserved it (the name's directory,
    the counter) and recorded the session's location (``git`` runs, a
    trees.json write) on the loop -- 3 ``git`` runs and 58-72 disk calls per
    create from a linked worktree (claunch-lrt95.16.1.1). Both now run in a
    worker thread under the stage lock. Only the inner disk calls are slowed:
    slowing the methods that call them would slow what stays on the loop too."""
    from claude_launcher.daemon import tree_access

    _register_py_profile()
    if slowed == "reserve":
        _slow(monkeypatch, session_seq, "claim", "claim_child")
    else:
        _slow(monkeypatch, tree_access, "record_owner")
    lag, (status, doc) = _post_lag("/api/sessions", {
        "beads": False, "profile": "py", "cwd": str(_linked_worktree(tmp_path)),
        **extra})
    assert status < 300, doc
    assert doc["name"] == name, doc
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s {slowed}"


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _def(**fields):
    from claude_launcher.daemon.harness import SessionDef

    return SessionDef.from_dict({"name": "", "profile": "py", **fields})


def _owner(tree: pathlib.Path):
    from claude_launcher.daemon import tree_access

    rec = tree_access.load_trees().get(tree_access.tree_root(str(tree)))
    return (rec or {}).get("owner")


def test_a_definition_refused_after_preparation_gives_its_tree_back(home, tmp_path):
    """The preparation took the worktree for the new name; the definition is
    then refused (no such profile) and nothing is registered, so the tree's
    ownership goes back, as discard() gives back a never-started session's.
    The number stays spent: the counter never rewinds (manager.discard)."""
    from claude_launcher.profile import ProfileError

    tree = _linked_worktree(tmp_path)

    async def go():
        mgr = _manager()
        prepared = mgr.prepare_stage(_def(profile="no-such", cwd=str(tree)), auto=True)
        assert prepared.name == "s0"
        assert _owner(tree) == "s0"
        with pytest.raises(ProfileError):
            mgr.stage(prepared, prepared=True)
        assert "s0" not in mgr._sessions
        assert _owner(tree) is None
        with pytest.raises(ProfileError):
            mgr.stage(_def(profile="no-such", cwd=str(tree)))
        assert _owner(tree) is None

    asyncio.run(go())


def test_a_prepared_name_registered_meanwhile_is_refused(home, tmp_path):
    """Between the preparation in its thread and the registration on the
    loop another path registered the same name: the registration refuses it
    and leaves the live session's tree record alone."""
    from claude_launcher.daemon.manager import ManagerError

    _register_py_profile()
    tree = _linked_worktree(tmp_path)

    async def go():
        mgr = _manager()
        prepared = mgr.prepare_stage(_def(cwd=str(tree)), auto=True)
        first = mgr.stage(prepared, prepared=True)
        with pytest.raises(ManagerError, match="already exists"):
            mgr.stage(prepared, prepared=True)
        assert mgr._sessions["s0"] is first
        assert _owner(tree) == "s0"
        mgr.discard("s0")

    asyncio.run(go())


def test_a_refused_resume_reserves_no_number(home, tmp_path):
    """The resume check reads only the registry and can refuse, so it runs
    before the reservation: a refused request spends no number."""
    from claude_launcher.daemon.manager import ManagerError

    _register_py_profile()

    async def go():
        mgr = _manager()
        source = mgr.stage(_def(cwd=str(tmp_path)))
        assert source.sdef.name == "s0" and not source.sdef.conversation_id
        with pytest.raises(ManagerError, match="no pinned conversation"):
            mgr.stage(_def(cwd=str(tmp_path), resume="s0"))
        assert mgr.settle_name("") == "s1"
        mgr.discard("s0")

    asyncio.run(go())


def test_staging_keeps_fields_the_record_does_not_carry(home, tmp_path):
    """The reserved name goes onto the definition with ``replace``, so a field
    the persisted record leaves out survives staging (claunch-lrt95.16.1.2):
    the old ``from_dict({**to_dict(), "name": ...})`` copy dropped these."""
    _register_py_profile()

    async def go():
        mgr = _manager()
        session = mgr.stage(_def(cwd=str(tmp_path), user_reward=2, user_penalty=1,
                                 forked_branch="b"))
        assert (session.sdef.user_reward, session.sdef.user_penalty,
                session.sdef.forked_branch) == (2, 1, "b")
        mgr.discard(session.sdef.name)

    asyncio.run(go())


# -- the other async creates: spawn, respawn, the simulation API (claunch-lrt95.16.1.3)


def _no_launch(monkeypatch):
    """create_async stages, then launches; only the staging is measured."""
    async def launch(self, session, **kw):
        return session

    monkeypatch.setattr(SessionManager, "launch_async", launch)


@pytest.mark.parametrize("slowed", ["reserve", "location"])
@pytest.mark.parametrize("path", ["create", "spawn"])
def test_the_other_creates_prepare_the_session_off_the_loop(
    home, monkeypatch, tmp_path, path, slowed,
):
    """create_async (the simulation API) and stage_child_async (every
    spawn route) reserved the name and recorded the location on the loop.
    Both now prepare in a worker thread under the manager's stage lock."""
    from claude_launcher.daemon import tree_access

    _register_py_profile()
    _no_launch(monkeypatch)
    tree = _linked_worktree(tmp_path)

    async def go():
        mgr = _manager()
        if path == "spawn":
            await mgr.create_async(_def(name="boss", cwd=str(tree)))
        if slowed == "reserve":
            _slow(monkeypatch, session_seq, "claim", "claim_child")
        else:
            _slow(monkeypatch, tree_access, "record_owner")
        if path == "create":
            work = mgr.create_async(_def(cwd=str(tree)))
        else:
            work = mgr.stage_child_async("boss", {})
        return await _max_lag(work)

    lag, session = asyncio.run(go())
    assert session.sdef.name == ("s0" if path == "create" else "boss-a")
    assert lag < LAG_LIMIT, f"loop lag {lag:.3f}s during a {SLOW}s {slowed}"


def test_the_api_create_and_a_spawn_share_one_stage_lock(home):
    from claude_launcher.daemon.api import build_app

    async def go():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        return app["session_stage_lock"] is mgr.stage_lock

    assert asyncio.run(go())


def test_concurrent_creates_and_spawns_get_distinct_names(home, monkeypatch, tmp_path):
    """Root creates and children of one parent, all at once, while each
    reservation waits in its thread: every name is different."""
    _register_py_profile()
    _no_launch(monkeypatch)

    async def go():
        mgr = _manager()
        await mgr.create_async(_def(name="boss", cwd=str(tmp_path)))
        _slow(monkeypatch, session_seq, "claim", "claim_child")
        made = await asyncio.gather(
            *(mgr.create_async(_def(cwd=str(tmp_path))) for _ in range(3)),
            *(mgr.stage_child_async("boss", {}) for _ in range(3)),
        )
        return [s.sdef.name for s in made]

    names = asyncio.run(go())
    assert len(set(names)) == len(names), names


def test_a_respawn_keeps_its_name_and_does_not_move_the_counter(home, monkeypatch):
    """A respawn re-creates a session under the name it had: a person's name
    for the counter (claunch-62wxc), so the next automatic name is unchanged."""
    from claude_launcher.daemon.harness import SessionDef

    _register_py_profile()
    _no_launch(monkeypatch)

    async def go():
        mgr = _manager()
        first = await mgr.create_async(_def())
        mgr._retire(SessionDef(name="old", profile="py"),
                    {"created_at": "2026-08-24T08:30:00+00:00"})
        revived = await mgr.respawn_async("old")
        nxt = await mgr.create_async(_def())
        return first.sdef.name, revived.sdef.name, nxt.sdef.name

    assert asyncio.run(go()) == ("s0", "old", "s1")


def test_a_respawn_never_leaves_its_name_missing(home, monkeypatch):
    """respawn_async takes the exited record off the list and stages the new
    one in its place. An await between the two (waiting for the stage lock,
    or a worker thread) let a reader in between to find no session of that
    name: a held session's wake answered 'no session named' to the dashboard
    poll. A restore has nothing to prepare off the loop, so it does not wait
    for the lock another create holds."""
    from claude_launcher.daemon.harness import SessionDef

    _register_py_profile()
    _no_launch(monkeypatch)

    async def go():
        mgr = _manager()
        mgr._retire(SessionDef(name="old", profile="py"),
                    {"created_at": "2026-08-24T08:30:00+00:00"})
        seen = []
        async with mgr.stage_lock:          # another create is preparing
            task = asyncio.create_task(mgr.respawn_async("old"))
            for _ in range(5):
                await asyncio.sleep(0)
                seen.append(mgr.get("old").sdef.name)
            revived = await asyncio.wait_for(task, 5.0)
        return seen, revived.sdef.name

    seen, name = asyncio.run(go())
    assert seen == ["old"] * 5 and name == "old"


@pytest.mark.worktree
def test_concurrent_worktree_spawns_name_their_own_checkouts(home, monkeypatch, tmp_path):
    """What the stage lock is for: a spawn that cuts a checkout settles the
    child's name first, names the checkout after it, and reserves the name
    only after the cut. Two such spawns of one parent, the cut slowed so they
    overlap: without the lock both settle the same name and share one
    checkout (claunch-lrt95.16.1.3). With it each child gets its own."""
    from claude_launcher import worktree as worktree_mod

    _register_py_profile()
    _no_launch(monkeypatch)
    tree = _linked_worktree(tmp_path)

    async def go():
        mgr = _manager()
        await mgr.create_async(_def(name="boss", cwd=str(tree)))
        _slow(monkeypatch, worktree_mod, "resolve")
        return await asyncio.gather(
            mgr.stage_child_async("boss", {"worktree": "auto"}),
            mgr.stage_child_async("boss", {"worktree": "auto"}),
            return_exceptions=True,
        )

    made = asyncio.run(go())
    assert not [m for m in made if isinstance(m, BaseException)], made
    names = [s.sdef.name for s in made]
    cwds = [str(s.sdef.cwd) for s in made]
    assert len(set(names)) == 2 and len(set(cwds)) == 2, (names, cwds)
    for name, cwd in zip(names, cwds):
        assert name in pathlib.Path(cwd).name, (name, cwd)
