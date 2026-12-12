"""Registering a workspace sets its board up — and says what it did.

Until claunch-9jgr2, ``POST /api/workspaces`` stored a directory and stopped
there: the board appeared later, silently, on the first ``claunch beads`` call
in it (:func:`cli_beads.autocreatable`) — and on a machine where nobody passed
``--shared-server`` that first appearance was an embedded board.

Three properties are pinned here, each because getting it wrong has a
concrete cost:

**The board is made on the spot when it is missing,** so the operator sees the
file appear while they are still looking at the screen that registered it.

**A board that is already there is left alone** — ``init_board`` is idempotent
by construction, but the route skips the call entirely, and the answer still
says which of the two happened. "Registered" and "registered and set up" are
different facts and the screen draws them differently.

**A failed setup does not undo the registration.** ``bd`` missing is the
ordinary case on a fresh machine; rolling the registration back would make the
operator retype the path for a problem the registry did not cause. The answer
stays 201 and carries ``board_error``.

``bd`` never runs: the app's board is replaced with one whose ``init_board``
is a recorder.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from claude_launcher import beads_db, workspaces
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER  # noqa: F401


class RecordingBoard(beads_mod.Board):
    """The real board with ``init_board`` recorded instead of run.

    A subclass rather than a stand-in: ``build_app`` hands the board its
    transport, its exit sweep and its remote resolver, and a hand-built double
    has to grow a new no-op for every one of those (``bind_remote``,
    ``session_exited``, ...). Inheriting keeps the rest of the object real, so
    the only thing this test changes is the call under test.
    """

    def __init__(self, *, raise_with=None, result=None):
        super().__init__()
        self.calls = []
        self._raise = raise_with
        self._result = result if result is not None else {
            "created": True, "imported": False, "prefix": "alpha",
            "policy": True, "gitignore": True,
            "state": {"database": True},
        }

    async def init_board(self, ref):
        self.calls.append(ref)
        if self._raise is not None:
            raise self._raise
        return dict(self._result)


def _app(tmp_path, board):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    return build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                     beads=board)


async def _post(tmp_path, board, body):
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(_app(tmp_path, board)))
    await client.start_server()
    try:
        resp = await client.post("/api/workspaces", json=body, headers=BEARER)
        return resp.status, await resp.json()
    finally:
        await client.close()


def _run(coro_factory):
    return asyncio.run(coro_factory())


@pytest.fixture
def fresh(tmp_path):
    """A directory with no board, which is what a new workspace looks like."""
    root = tmp_path / "trees" / "alpha"
    root.mkdir(parents=True)
    return root


def test_a_new_workspace_gets_its_board_made_in_the_same_call(tmp_path, fresh):
    board = RecordingBoard()
    status, doc = _run(lambda: _post(tmp_path, board, {"path": str(fresh)}))
    assert status == 201, doc
    assert len(board.calls) == 1, "the board was not set up"
    assert board.calls[0].name == "alpha"
    # The answer says what was made, not just that the call succeeded.
    assert doc["board"]["created"] is True
    assert doc["board_error"] is None
    # ...and the command the card shows rides the same answer.
    assert doc["init_command"] == api_mod.INIT_WORKSPACE_COMMAND


def test_a_workspace_that_already_has_a_board_is_not_touched(tmp_path, fresh):
    """``init_board`` would answer "already there"; the route skips the call."""
    (fresh / ".beads").mkdir()
    (fresh / ".beads" / "beads.db").write_bytes(b"")
    board = RecordingBoard()
    status, doc = _run(lambda: _post(tmp_path, board, {"path": str(fresh)}))
    assert status == 201, doc
    assert board.calls == [], "a board that exists was set up again"
    assert doc["board"] == "present"
    assert doc["board_error"] is None


def test_a_failed_setup_still_registers_and_says_why(tmp_path, fresh):
    """``bd`` missing must not cost the operator their registration."""
    board = RecordingBoard(
        raise_with=beads_mod.BeadsUnavailable("'bd' is not installed on the "
                                              "daemon machine"))
    status, doc = _run(lambda: _post(tmp_path, board, {"path": str(fresh)}))
    assert status == 201, "a board failure rolled the registration back"
    assert doc["board"] is None
    assert "not installed" in (doc["board_error"] or "")
    # The registration itself stands: the directory is in the registry.
    names = [w.name for w in workspaces.list_all()]
    assert "alpha" in names, "the workspace was not registered"


def test_the_workspaces_list_carries_the_command_and_the_board_facts(tmp_path, fresh):
    """The page draws its hint from this one read, so the facts live here."""
    from aiohttp.test_utils import TestClient, TestServer

    workspaces.add(str(fresh), "alpha")

    async def run():
        client = TestClient(TestServer(_app(tmp_path, RecordingBoard())))
        await client.start_server()
        try:
            resp = await client.get("/api/workspaces", headers=BEARER)
            return await resp.json()
        finally:
            await client.close()

    doc = _run(run)
    assert doc["init_command"] == api_mod.INIT_WORKSPACE_COMMAND
    row = [w for w in doc["workspaces"] if w["name"] == "alpha"][0]
    assert row["board_missing"] is True, "a boardless row did not say so"
    assert row["board_mode"] is None


def test_an_existing_board_reports_its_mode(tmp_path, fresh):
    """The hint says WHY a board needs setting up, so the mode is the value.

    **Both files, since claunch-d4z32.** This test used to write only
    ``metadata.json`` and expect ``"server"``. That is now
    ``"mismatch"``: metadata says server and ``config.yaml`` carries no
    ``dolt.shared-server``, which is exactly the ``--server --server-port N``
    shape that ``bd`` does NOT read through the shared server. A board that
    is genuinely on the shared server has both (the third assertion).
    """
    (fresh / ".beads").mkdir()
    (fresh / ".beads" / "beads.db").write_bytes(b"")
    (fresh / ".beads" / "metadata.json").write_text(
        '{"dolt_mode": "server"}', encoding="utf-8")
    workspaces.add(str(fresh), "alpha")
    ref = beads_db.workspace_ref(workspaces.find("alpha"))
    assert ref.exists()

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(_app(tmp_path, RecordingBoard())))
        await client.start_server()
        try:
            return await (await client.get("/api/workspaces",
                                           headers=BEARER)).json()
        finally:
            await client.close()

    doc = _run(run)
    row = [w for w in doc["workspaces"] if w["name"] == "alpha"][0]
    assert row["board_missing"] is False
    assert row["board_mode"] == "mismatch"

    # The two agreeing states, each from the same route. Written here rather
    # than as a separate test because the row is rebuilt per request and the
    # question is what the ROUTE reports, not what the predicate answers.
    for yaml_body, expected in (
        ("dolt:\n    shared-server: true\n", "server"),
        (None, "embedded"),
    ):
        (fresh / ".beads" / "metadata.json").write_text(
            '{"dolt_mode": "embedded"}' if yaml_body is None
            else '{"dolt_mode": "server"}', encoding="utf-8")
        config = fresh / ".beads" / "config.yaml"
        if yaml_body is None:
            config.write_text("# no dolt block\n", encoding="utf-8")
        else:
            config.write_text(yaml_body, encoding="utf-8")
        doc = _run(run)
        row = [w for w in doc["workspaces"] if w["name"] == "alpha"][0]
        assert row["board_mode"] == expected, (yaml_body, row["board_mode"])


# --------------------------------------------------------------------------- #
# the cross-check: the displayed command must be one the CLI accepts
# --------------------------------------------------------------------------- #
def test_the_displayed_command_is_one_the_cli_accepts(monkeypatch):
    """The screen's sentence and the parser's shape must be the same one.

    This asserts BEHAVIOUR, not text: the displayed command is split and fed
    to the real ``cli_beads.init_workspace``. ``board_named`` is replaced with
    a sentinel because it is the first call after the option check — so if the
    sentinel arrives, the command parsed; if a ``BeadsError`` about extra
    options arrives instead, the screen is recommending something the CLI
    refuses. (It was ``_require_br`` until claunch-0p37f moved that check
    below the remote-board refusal.)

    **This test is RED on purpose until claunch-w7s0y lands.**
    ``init_workspace`` currently declares only ``--workspace`` and ``--json``
    and raises ``init --workspace takes no other options`` for anything else,
    so ``--shared-server`` is refused. w7s0y is the change that makes the
    parser accept it; this issue is stacked behind that one, and this test is
    where the order is enforced — a red test instead of a note in a brief.
    """
    import shlex

    from claude_launcher import cli_beads

    class Parsed(Exception):
        """Raised where ``board_named`` sits: proof the argv got that far."""

    def parsed(*_a, **_kw):
        raise Parsed

    monkeypatch.setattr(cli_beads, "board_named", parsed)
    command = api_mod.INIT_WORKSPACE_COMMAND
    words = shlex.split(command)
    # ``claunch beads init ...`` -> the CLI sees ``init ...`` (args[0] is the
    # verb); ``init_workspace`` parses ``args[1:]``.
    assert words[:3] == ["claunch", "beads", "init"], command
    argv = ["init"] + [w if w != "<name>" else "alpha"
                       for w in words[3:]]
    with pytest.raises(Parsed):
        cli_beads.init_workspace(argv)


def test_the_displayed_command_asks_for_a_shared_server_board():
    """The screen must NOT quietly recommend the flagless command.

    The parser cross-check above is one-directional, and this test exists
    because of it: dropping ``--shared-server`` from the constant keeps every
    other test green (the shorter command parses fine — it is what the CLI
    accepts today), so the cross-check catches a command that is too WIDE and
    is blind to one that is too NARROW.

    Too narrow is the failure that matters here. The operator asked for the
    command WITH the flag (th-820326 m-2b329e75) precisely because the
    flagless one is the one that produces an embedded board. A screen that
    recommends it would send every new workspace down the wrong path while all
    tests stayed green.
    """
    assert "--shared-server" in api_mod.INIT_WORKSPACE_COMMAND, (
        "the recommended command omits --shared-server — the flagless command "
        "is the one that creates an embedded board, which is what this screen "
        "exists to prevent")
