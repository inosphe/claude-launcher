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
  slow.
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
