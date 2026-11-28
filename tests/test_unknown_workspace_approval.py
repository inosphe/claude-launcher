"""The approval an import waits behind when its ``workspace:`` is unknown
(``daemon/workspace_gate.py`` and the spec route that files it).

Section 4 of claunch-e6iew, in five claims, one test each:

* the card is drawn from the server's own reading of the directory, and no
  card is drawn for a directory that is missing or has no board;
* approving registers and lets the import continue, rejecting registers
  nothing and writes nothing;
* the click re-checks the directory — a board that went away between card
  and click is refused;
* an agent asking gets no card at all, and its import fails;
* the CLI no longer falls back to the current directory when a spec names
  no workspace.

(The file name says "unknown workspace approval" rather than "workspace
gate" because ``tests/test_workspace_gate.py`` already pins the cflow
``workspace-check``/``workspace-ok``/``workspace-gate`` *workflow steps*,
which are a different gate entirely.)
"""

from __future__ import annotations

import asyncio
import os

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import workspaces, workspec
from claude_launcher.daemon import actors, spec_api, workspace_gate
from test_workspec_import import EXAMPLE, FakeBackend

BASE = EXAMPLE.read_text(encoding="utf-8")
AGENT = {actors.HEADER: actors.header_value(actors.AGENT, "s1")}


def _board(tmp_path, name="shelter-zero", *, with_board=True):
    """A directory laid out the way an import's board is: ``<dir>/.beads/``
    holding a database. Unregistered on purpose — that is the case here."""
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    if with_board:
        os.makedirs(d / ".beads", exist_ok=True)
        (d / ".beads" / "beads.db").write_text("", encoding="utf-8")
    return d


def _spec_text(**overrides) -> str:
    """The example spec, pointed at a workspace this machine has not
    registered, with ``workspace_path`` naming the candidate directory."""
    import yaml
    doc = yaml.safe_load(BASE)
    doc["workspace"] = "unregistered-ws"
    if overrides:
        doc.update(overrides)
    return yaml.safe_dump(doc, sort_keys=False)


def _run(scenario, built=None):
    def make(doc, board):
        if built is not None:
            built.append((doc.get("workspace"), board))
        return FakeBackend()

    async def go():
        app = web.Application()
        spec_api.install(app, backend=make)
        async with TestClient(TestServer(app)) as client:
            await scenario(client, app)
    asyncio.run(go())


# --------------------------------------------------------------------------- #
# the server checks the directory itself
# --------------------------------------------------------------------------- #

def test_a_directory_with_a_board_passes_and_one_without_does_not(tmp_path):
    good = _board(tmp_path, "good")
    bare = _board(tmp_path, "bare", with_board=False)
    missing = tmp_path / "gone"

    assert workspace_gate.check_candidate(str(good))["ok"] is True
    got = workspace_gate.check_candidate(str(bare))
    assert got["ok"] is False and "no beads board" in got["why"]
    got = workspace_gate.check_candidate(str(missing))
    assert got["ok"] is False and "no such directory" in got["why"]
    # A file where a directory belongs is refused, not read.
    afile = tmp_path / "afile"
    afile.write_text("", encoding="utf-8")
    got = workspace_gate.check_candidate(str(afile))
    assert got["ok"] is False and "not a directory" in got["why"]


def test_the_import_files_a_card_for_an_unregistered_workspace(home, tmp_path):
    """No card is drawn for a bare directory; one is drawn for a directory
    with a board, and its check is the server's own answer."""
    good = _board(tmp_path, "good")
    bare = _board(tmp_path, "bare", with_board=False)

    async def scenario(client, app):
        # A directory with no board: refused, and no request is filed.
        bad = await client.post("/api/spec/import",
                                json={"yaml": _spec_text(
                                    workspace_path=str(bare)),
                                      "leader": "own"})
        assert bad.status == 400, await bad.text()
        assert (await bad.json())["workspace_error"] is True
        assert app["workspace_gate"].pending() == []

        # A directory with a board: a card, carrying the server's reading.
        ok = await client.post("/api/spec/import",
                               json={"yaml": _spec_text(
                                   workspace_path=str(good)),
                                 "leader": "own"})
        assert ok.status == 202, await ok.text()
        body = await ok.json()
        assert body["pending"] is True
        row = body["request"]
        assert row["workspace"] == "unregistered-ws"
        assert row["candidate"] == str(good)
        assert row["check"]["board"] is True and row["check"]["ok"] is True
    _run(scenario)


def test_an_agent_gets_no_card_and_its_import_fails(home, tmp_path):
    """The card is a question to a person; an agent that could file one would
    be choosing what the person is asked. It is refused outright."""
    good = _board(tmp_path, "good")

    async def scenario(client, app):
        # Open the table for the agent so the workspace rule is isolated
        # from the import-permission rule.
        from claude_launcher import store
        store.update(lambda d: d.__setitem__(
            "permissions", {"spec.import": {"agent": "allow"}}))
        bad = await client.post("/api/spec/import",
                                json={"yaml": _spec_text(
                                    workspace_path=str(good)),
                                      "leader": "own"}, headers=AGENT)
        assert bad.status == 403, await bad.text()
        body = await bad.json()
        assert body["workspace_error"] is True
        assert "person's decision" in body["error"]
        # The point: no request was filed, so there is no card to approve.
        assert app["workspace_gate"].pending() == []
    _run(scenario)


# --------------------------------------------------------------------------- #
# approve / reject
# --------------------------------------------------------------------------- #

def test_approving_registers_and_the_import_continues(home, tmp_path):
    """Approve → the directory is registered under the spec's name, and the
    caller's retry imports exactly as if the name had been known."""
    good = _board(tmp_path, "good")
    built = []

    async def scenario(client, app):
        first = await client.post("/api/spec/import",
                                  json={"yaml": _spec_text(
                                      workspace_path=str(good)),
                                        "leader": "own"})
        rid = (await first.json())["request"]["id"]
        approved = await client.post(f"/api/workspace-requests/{rid}/approve",
                                     json={})
        assert approved.status == 200, await approved.text()
        assert (await approved.json())["request"]["status"] == "approved"
        # Registered, under the spec's own name.
        found = workspaces.get("unregistered-ws")
        assert found is not None and found.path == str(good.resolve())
        # The retry now imports: no card, a real run.
        again = await client.post("/api/spec/import",
                                  json={"yaml": _spec_text(
                                      workspace_path=str(good)),
                                        "leader": "own", "profile": "p"})
        assert again.status == 200, await again.text()
        assert (await again.json())["ok"] is True
        assert built and built[-1][1] == str(good.resolve())
    _run(scenario, built=built)


def test_rejecting_registers_nothing_and_writes_nothing(home, tmp_path):
    good = _board(tmp_path, "good")
    built = []

    async def scenario(client, app):
        first = await client.post("/api/spec/import",
                                  json={"yaml": _spec_text(
                                      workspace_path=str(good)),
                                        "leader": "own"})
        rid = (await first.json())["request"]["id"]
        rejected = await client.post(f"/api/workspace-requests/{rid}/reject",
                                     json={})
        assert rejected.status == 200, await rejected.text()
        assert (await rejected.json())["request"]["status"] == "rejected"
        # Nothing registered, no backend built, no board write, no session.
        assert workspaces.get("unregistered-ws") is None
        assert built == []
        assert app["workspace_gate"].pending() == []
    _run(scenario, built=built)


# --------------------------------------------------------------------------- #
# the click re-checks the directory
# --------------------------------------------------------------------------- #

def test_the_approval_re_checks_and_refuses_a_board_that_went_away(
        home, tmp_path):
    """The card promised a board when it was drawn; the write happens now.
    A board removed between the two is refused, and the request settles
    rejected so the caller is not left waiting on it."""
    good = _board(tmp_path, "good")

    async def scenario(client, app):
        first = await client.post("/api/spec/import",
                                  json={"yaml": _spec_text(
                                      workspace_path=str(good)),
                                        "leader": "own"})
        rid = (await first.json())["request"]["id"]
        # The board disappears after the card was drawn.
        (good / ".beads" / "beads.db").unlink()
        approved = await client.post(f"/api/workspace-requests/{rid}/approve",
                                     json={})
        body = await approved.json()
        assert body["request"]["status"] == "rejected"
        assert "no longer passes" in body["request"]["reason"]
        assert workspaces.get("unregistered-ws") is None
    _run(scenario)


def test_the_approval_re_checks_and_refuses_a_directory_that_went_away(
        home, tmp_path):
    """Same rule for the directory itself: a path that moved is refused."""
    good = _board(tmp_path, "good")

    async def scenario(client, app):
        first = await client.post("/api/spec/import",
                                  json={"yaml": _spec_text(
                                      workspace_path=str(good)),
                                        "leader": "own"})
        rid = (await first.json())["request"]["id"]
        import shutil
        shutil.rmtree(good)
        approved = await client.post(f"/api/workspace-requests/{rid}/approve",
                                     json={})
        body = await approved.json()
        assert body["request"]["status"] == "rejected"
        # The reason must be the re-check's own, not a late failure inside
        # workspaces.add: "registration failed: ..." would mean the click was
        # attempted against a path the gate never looked at again.
        assert "no longer passes" in body["request"]["reason"]
        assert "no such directory" in body["request"]["reason"]
    _run(scenario)


# --------------------------------------------------------------------------- #
# the CLI has no fallback to the current directory
# --------------------------------------------------------------------------- #

def test_board_dir_refuses_a_spec_with_no_workspace_instead_of_cwd(home,
                                                                    tmp_path):
    """The CLI used to fall through to ``os.getcwd()`` here, and the web
    route had already refused the same spec — so the web was closed and the
    CLI was the way in. Both refuse now, with the two ways to say it."""
    import pytest
    from claude_launcher.workspec_import import board_dir
    doc = {"spec": 1, "name": "x"}
    with pytest.raises(workspec.SpecError) as caught:
        board_dir(doc)
    text = str(caught.value)
    assert "names no workspace" in text
    assert "claunch workspace add" in text
    # Even with a default supplied, a spec that names no workspace refuses:
    # the parameter no longer opens a fallback.
    with pytest.raises(workspec.SpecError):
        board_dir(doc, default=str(tmp_path))

def test_the_cli_import_refuses_instead_of_importing_into_the_cwd(home,
                                                                  tmp_path,
                                                                  monkeypatch,
                                                                  capsys):
    """The CLI half of the same rule, at the level a person types.

    ``board_dir`` refusing is not enough on its own: the question is whether
    ``claunch spec import`` gets as far as writing, and the old shape of this
    bug was that it *did* -- the web refused and the shell imported into
    whatever directory it happened to stand in. So this stands in a directory
    that would pass every check the fallback cared about (it is a directory
    and it holds a board) and asserts two things: the import exits non-zero
    with the way to say it, and the daemon was never asked to do anything.
    """
    import argparse

    import yaml

    from claude_launcher import cli_spec, workspec_import

    # A plausible cwd: a real directory holding a real board. If any fallback
    # survives, this is the directory it would silently import into.
    standing = _board(tmp_path, "standing-in")
    monkeypatch.chdir(standing)
    # A person's shell: the permission table is not what refuses here.
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    spec = tmp_path / "no-workspace.yaml"
    doc = yaml.safe_load(_spec_text())
    doc.pop("workspace", None)
    spec.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    asked = []
    monkeypatch.setattr(workspec_import, "DaemonBackend",
                        lambda *a, **k: asked.append((a, k)))
    args = argparse.Namespace(file=str(spec), leader="shared:s29",
                              profile="", json=False)
    assert cli_spec._cmd_import(args) == 2
    err = capsys.readouterr().err
    assert "names no workspace" in err
    assert "claunch workspace add" in err
    # Nothing was handed to the daemon, and the cwd was never adopted.
    assert asked == []
    assert str(standing) not in err



def test_the_deadline_keeps_the_fraction_of_a_sub_second_timeout(home, tmp_path,
                                                                 monkeypatch):
    """A timeout below a second is honored to the millisecond (claunch-wkju9).

    The clock is pinned to a whole second and the gate is built with a 2.5 s
    timeout, so a seconds-truncated deadline is 2.0 s away (red) and a
    millisecond one is exactly 2.5 s (green), wherever in the second the run
    lands.
    """
    from datetime import datetime, timezone

    fixed = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(workspace_gate, "_now", lambda: fixed)
    gate = workspace_gate.WorkspaceGate(web.Application(), timeout=2.5)
    row = gate.submit(workspace="unregistered-ws",
                      candidate=str(_board(tmp_path, "good")))
    created = datetime.fromisoformat(row["created_at"])
    deadline = datetime.fromisoformat(row["deadline"])
    assert (deadline - created).total_seconds() >= 2.5 - 0.05, (
        "the deadline lost the gate's 2.5 s timeout: "
        f"created {row['created_at']}, deadline {row['deadline']}")
