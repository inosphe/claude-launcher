"""The ``fields=`` presets the roster clients read (claunch-pxir7.4).

A preset is a projection of the full row: for each preset, the row it
answers must be the full row of the same read cut to the preset's keys.
The keys ``info()`` lacks (``work_cwd``, ``work_cwd_error``, ``branch``) are
derived by the route; for a live session they come from the call the full
row makes (``work_checkout.attach``), so an occupancy judgement over live
rows reads the same value either way.

The one known difference is an exited session the list has not kept a row
for yet: the preset reads its ``work_cwd`` without the branch inference
(``work_checkout.of(..., infer=False)``, as the ``?cwd=`` filter does). The
occupancy readers (cflow/checkout.py, workspace_check.py) count live
sessions only, and this file pins that difference down rather than hiding it.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api, session_listing
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager, _register_py_harness, _wait_screen

T0 = "2026-11-01T00:00:00+00:00"

#: Keys a live row may change between two reads of the same fixture: the
#: idle tracker's status and the activity stamps move on their own clock.
VOLATILE = {"status", "last_activity_at", "last_output_at"}


def _dead(mgr, name, **kw):
    sdef_kw = {k: kw.pop(k) for k in ("parent", "project", "cwd") if k in kw}
    sdef_kw.setdefault("cwd", "/w")
    mgr._sessions[name] = DeadSession(SessionDef(name=name, harness="claude", **sdef_kw),
                                      exit_code=0, **kw)


async def _client(mgr):
    client = TestClient(TestServer(build_app(mgr, "sekrit", started_at=0.0)))
    await client.start_server()

    async def get(path):
        response = await client.get(path, headers={"Authorization": "Bearer sekrit"})
        assert response.status == 200, (path, response.status)
        return await response.json()
    return client, get


def _by_name(doc):
    return {r["name"]: r for r in doc["sessions"]}


@pytest.mark.parametrize("preset", sorted(session_listing.FIELD_PRESETS))
def test_each_preset_row_is_the_full_row_cut_to_its_keys(home, tmp_path, monkeypatch, preset):
    _register_py_harness()
    moved = str(tmp_path / "wt")
    # Every session reads as moved into ``moved``; the live one through the
    # full row's own ``work_checkout.attach``.
    monkeypatch.setattr(api.work_checkout, "of", lambda sdef, infer=True: moved)

    async def run():
        mgr = _manager()
        live = mgr.create(SessionDef(name="live", harness="py", cwd=str(tmp_path),
                                     parent="gone", project="claunch", role="worker",
                                     task="\n  first line\nsecond line\n" + "y" * 300))
        try:
            await _wait_screen(live, "READY")
            await live.wait_for("idle", timeout=10.0, threshold=0.5)
            _dead(mgr, "ended", parent="live", project="claunch")
            _dead(mgr, "retired", archived_at=T0)
            client, get = await _client(mgr)
            try:
                full = _by_name(await get("/api/sessions?state=all"))
                cut = _by_name(await get(f"/api/sessions?fields={preset}&state=all"))
            finally:
                await client.close()
        finally:
            mgr.kill("live")
        keys = session_listing.FIELD_PRESETS[preset]
        assert sorted(cut) == sorted(full) == ["ended", "live", "retired"]
        for name, row in cut.items():
            assert sorted(row) == sorted(keys), name
            skip = VOLATILE if name == "live" else set()
            expected = {k: full[name].get(k) for k in keys if k not in skip}
            if "task_line" in expected:
                # the one key that is a cut of a full-row key's value
                expected["task_line"] = session_listing.task_line(full[name].get("task"))
            assert {k: v for k, v in row.items() if k not in skip} == expected, name
        if "task_line" in keys:
            assert cut["live"]["task_line"] == "first line"
            assert cut["ended"]["task_line"] == ""
        if "work_cwd" in keys:
            # constants of the fixture, not read back from the answer
            assert cut["live"]["work_cwd"] == moved
            assert cut["ended"]["work_cwd"] == moved
            assert cut["retired"]["work_cwd"] is None

    asyncio.run(run())


def test_an_exited_row_not_yet_kept_has_no_branch_inference_in_the_preset(home, monkeypatch):
    """The documented difference: before the full list has kept an exited
    session's row, the preset asks ``of(infer=False)``; once kept, it carries
    the kept value -- the full row's."""
    asked = []

    def of(sdef, infer=True):
        asked.append(infer)
        return "/by-branch" if infer else None

    monkeypatch.setattr(api.work_checkout, "of", of)
    api.exited_rows._rows.clear()

    async def run():
        mgr = _manager()
        _dead(mgr, "ended", cwd="/main")
        client, get = await _client(mgr)
        try:
            before = _by_name(await get("/api/sessions?fields=occupancy"))["ended"]
            full = _by_name(await get("/api/sessions"))["ended"]
            after = _by_name(await get("/api/sessions?fields=occupancy"))["ended"]
        finally:
            await client.close()
        return before, full, after

    before, full, after = asyncio.run(run())
    assert asked[0] is False
    assert before["work_cwd"] is None
    assert full["work_cwd"] == "/by-branch"
    assert after["work_cwd"] == "/by-branch"


def test_a_preset_without_derived_keys_reads_no_checkout(home, monkeypatch):
    """``worktree`` and ``picker`` name no derived key: answering them must
    not walk anyone's checkout."""
    monkeypatch.setattr(api.work_checkout, "of",
                        lambda *a, **k: pytest.fail("no checkout read for this preset"))

    async def run():
        mgr = _manager()
        _dead(mgr, "ended")
        client, get = await _client(mgr)
        try:
            for preset in ("worktree", "picker"):
                assert not session_listing.DERIVED_FIELDS.intersection(
                    session_listing.FIELD_PRESETS[preset])
                assert [r["name"] for r in (await get(f"/api/sessions?fields={preset}"))
                        ["sessions"]] == ["ended"]
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("task,line", [
    (None, ""), ("", ""), ("  \n\n  one\ntwo", "one"), ("z" * 250, "z" * 200)])
def test_task_line_is_the_timelines_first_line(task, line):
    from claude_launcher.timeline.collect import first_line

    assert session_listing.task_line(task) == line == first_line(task, 200)


# --------------------------------------------------------------------------- #
# an ended row's aggregates (claunch-0ephi.9)
# --------------------------------------------------------------------------- #
def test_an_ended_row_drops_the_aggregates_a_live_row_keeps(home, tmp_path, monkeypatch):
    """The list stops sending a session's aggregates once it has exited.

    A session that exited is not spending anything any more, so its
    ``token_usage``, ``context``, ``tps``, ``status_checks``,
    ``session_reminder``, ``watch`` and ``storage`` are frozen -- yet every
    poll carried them, 2,252 of a row's 2,712 bytes (83%) over 2,780 exited
    rows (claunch-0ephi.9). A live row keeps all seven; the detail panel
    keeps reading an ended session's numbers from its own request.

    The attachments are stubbed here so the two rows differ in nothing else:
    what this holds is the projection, not the readers.
    """
    _register_py_harness()
    aggregates = {
        "tps": {"value": 12.5}, "watch": [{"id": "run-1"}],
        "token_usage": {"total": 509}, "context": {"pct": 42},
        "session_reminder": {"paused": False}, "storage": {"bytes": 2048},
        "status_checks": [{"id": "tests", "answer": "yes"}],
    }
    monkeypatch.setattr(api.ctxsize, "attach",
                        lambda s: {"name": s.sdef.name, **aggregates})
    monkeypatch.setattr(api.metering, "attach",
                        lambda info, *a, **k: info.update(tps=aggregates["tps"]))
    monkeypatch.setattr(api.tokenusage, "attach",
                        lambda info, *a, **k: info.update(
                            token_usage=aggregates["token_usage"]))
    monkeypatch.setattr(api.exited_rows, "attach",
                        lambda s, *a, **k: {"name": s.sdef.name, "status": "exited",
                                            **aggregates})
    monkeypatch.setattr(api.work_checkout, "attach", lambda *a, **k: None)
    monkeypatch.setattr(api.storage_mod, "attach", lambda *a, **k: None)
    asked: list[str] = []

    def _digests(names):
        asked.extend(names)
        return {n: list(aggregates["status_checks"]) for n in names}

    monkeypatch.setattr(api.status_checks, "digests", _digests)

    async def run():
        mgr = _manager()
        live = mgr.create(SessionDef(name="live", harness="py", cwd=str(tmp_path)))
        try:
            await _wait_screen(live, "READY")
            await live.wait_for("idle", timeout=10.0, threshold=0.5)
            _dead(mgr, "ended", cwd=str(tmp_path))
            _dead(mgr, "archived", cwd=str(tmp_path), archived_at=T0)
            # The archived record was the one partition that still carried
            # ``status_checks`` and ``session_reminder`` before this change.
            # Hand them to its row here, so the projection is the only thing
            # that can take them away: reverting it to
            # ``if s.exited and not archived`` leaves them in place and the
            # archived assertion below goes red.
            real_info = DeadSession.info

            def _carried_info(self):
                info = real_info(self)
                if self.sdef.name == "archived":
                    info["status_checks"] = list(aggregates["status_checks"])
                    info["session_reminder"] = aggregates["session_reminder"]
                return info

            monkeypatch.setattr(DeadSession, "info", _carried_info)
            client, get = await _client(mgr)
            try:
                rows = _by_name(await get("/api/sessions"))
                # state=all: the rail's live poll leaves ended rows out now
                # (claunch-9d4ll); this check is about the row's projection.
                railed = _by_name(await get("/api/sessions?view=rail&state=all"))
                every = _by_name(await get("/api/sessions?state=all"))
            finally:
                await client.close()
        finally:
            mgr.kill("live")
        return rows, railed, every, asked

    rows, railed, every, asked = asyncio.run(run())
    live_row, ended_row = rows["live"], rows["ended"]
    assert ended_row["status"] == "exited"
    # (b) the live row keeps every aggregate: the card's cost lines, the
    # context gauge and the status chips are drawn from this poll.
    assert set(aggregates) <= set(live_row)
    # (a) the ended row carries none of them, in the full list or the rail.
    assert not (set(api.EXITED_ROW_AGGREGATES) & set(ended_row))
    assert not (set(api.EXITED_ROW_AGGREGATES) & set(railed["ended"]))
    # (c) an archived record is an ended record too. Before claunch-0ephi.9
    # it still carried status_checks and session_reminder; it now drops all
    # seven like any other exit, and the status-check read is not even asked
    # for its name.
    archived_row = every["archived"]
    assert archived_row["status"] == "exited"
    assert not (set(api.EXITED_ROW_AGGREGATES) & set(archived_row))
    assert "archived" not in asked and "ended" not in asked
    assert "live" in asked
    # And the row keeps saying what it is -- this is a thinner row, not a
    # missing one.
    assert ended_row["name"] == "ended"
    assert railed["live"]["token_usage"] == aggregates["token_usage"]
