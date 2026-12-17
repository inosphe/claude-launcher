from __future__ import annotations

import io
import os
import sys

import pytest

from claude_launcher import test_window, window_enforce, window_task


@pytest.fixture(autouse=True)
def no_parent_window_grant(monkeypatch):
    monkeypatch.delenv(test_window.WINDOW_GRANT_ENV, raising=False)
    monkeypatch.delenv(test_window.WINDOW_CLASS_ENV, raising=False)
    monkeypatch.delenv(test_window.WINDOW_WORKERS_ENV, raising=False)


class _Client:
    def __init__(self):
        self.calls = []

    def post(self, path, body, **kwargs):
        self.calls.append((path, body, kwargs))
        if path.endswith("/acquire"):
            return {"granted": True, "grant_id": "g-1", "advisory_n": 6}
        return {"released": 1}


def test_daemon_grant_is_passed_to_the_child_and_released(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")

    grant = test_window.acquire("targeted", label="pytest tests/test_x.py")
    assert grant.advisory_n == 6
    assert grant.receipt()["source"] == "daemon"
    assert grant.child_env()[test_window.WINDOW_GRANT_ENV] == "g-1"
    grant.release()

    assert client.calls[0][0] == "/api/window/acquire"
    assert client.calls[0][1]["session"] == "s9"
    assert client.calls[-1][0] == "/api/window/release"


def test_an_inherited_grant_does_not_contact_the_daemon(monkeypatch):
    monkeypatch.setenv(test_window.WINDOW_GRANT_ENV, "parent")
    monkeypatch.setenv(test_window.WINDOW_CLASS_ENV, "sweep")
    monkeypatch.setenv(test_window.WINDOW_WORKERS_ENV, "7")
    monkeypatch.setattr(
        test_window.daemon_client,
        "connect",
        lambda: (_ for _ in ()).throw(AssertionError("daemon contacted")),
    )

    grant = test_window.acquire("sweep")
    assert grant.source == "inherited"
    assert grant.advisory_n == 7
    grant.release()


def test_a_targeted_parent_grant_cannot_cover_a_sweep(monkeypatch):
    monkeypatch.setenv(test_window.WINDOW_GRANT_ENV, "parent")
    monkeypatch.setenv(test_window.WINDOW_CLASS_ENV, "targeted")
    with pytest.raises(test_window.WindowUnavailable, match="exclusive sweep"):
        test_window.acquire("sweep")


def test_the_requested_width_travels_to_the_daemon(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("targeted", workers=2).release()
    assert client.calls[0][1]["workers"] == 2
    client.calls.clear()
    test_window.acquire("targeted").release()
    assert "workers" not in client.calls[0][1]  # 0 = the class ceiling


def test_a_sessionless_run_sends_who_it_works_for(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setenv(test_window.WINDOW_REQUESTED_BY_ENV, "s29")
    test_window.acquire("sweep").release()
    assert client.calls[0][1]["requested_by"] == "s29"
    assert client.calls[0][1]["session"] is None
    client.calls.clear()
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    test_window.acquire("targeted").release()
    assert "requested_by" not in client.calls[0][1]  # an owner needs no proxy


def test_background_priority_travels_to_the_daemon_and_never_uses_fallback(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("sweep", priority=-1).release()
    assert client.calls[0][1]["priority"] == -1
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: None)
    with pytest.raises(test_window.WindowUnavailable, match="priority queue"):
        test_window.acquire("sweep", priority=-1, wait=0)


def test_background_priority_cannot_inherit_a_normal_grant(monkeypatch):
    monkeypatch.setenv(test_window.WINDOW_GRANT_ENV, "normal-parent")
    monkeypatch.setenv(test_window.WINDOW_CLASS_ENV, "sweep")
    with pytest.raises(test_window.WindowUnavailable, match="background"):
        test_window.acquire("sweep", priority=-1)


@pytest.fixture
def request_defaults(monkeypatch):
    """The merge train's request defaults (claunch-i5bqz.19.1)."""
    monkeypatch.setenv(test_window.WINDOW_PRIORITY_ENV, "-1")
    monkeypatch.setenv(test_window.WINDOW_WAIT_ENV, "900")
    monkeypatch.setenv(test_window.WINDOW_MAX_WORKERS_ENV, "1")


def test_request_defaults_of_the_environment_fill_what_the_caller_left_out(
        monkeypatch, request_defaults):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("targeted", workers=4, min_workers=3).release()
    body = client.calls[0][1]
    assert (body["priority"], body["wait"], body["workers"]) == (-1, 900.0, 1)
    assert body["min_workers"] == 1  # a floor above the cap would never be granted
    client.calls.clear()
    test_window.acquire("targeted").release()
    assert client.calls[0][1]["workers"] == 1  # the cap also answers "the class ceiling"


def test_a_callers_own_priority_wait_and_narrower_width_win(monkeypatch, request_defaults):
    monkeypatch.setenv(test_window.WINDOW_MAX_WORKERS_ENV, "4")
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("targeted", priority=2, wait=30.0, workers=2).release()
    body = client.calls[0][1]
    assert (body["priority"], body["wait"], body["workers"]) == (2, 30.0, 2)


def test_no_request_defaults_leave_acquire_as_it_was(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("targeted").release()
    body = client.calls[0][1]
    assert "priority" not in body and "workers" not in body
    assert body["wait"] == test_window.DEFAULT_WAIT


def test_an_unreadable_request_default_is_ignored(monkeypatch):
    monkeypatch.setenv(test_window.WINDOW_PRIORITY_ENV, "background")
    monkeypatch.setenv(test_window.WINDOW_WAIT_ENV, "nan")
    monkeypatch.setenv(test_window.WINDOW_MAX_WORKERS_ENV, "0")
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    test_window.acquire("targeted").release()
    body = client.calls[0][1]
    assert "priority" not in body and "workers" not in body
    assert body["wait"] == test_window.DEFAULT_WAIT


def test_a_request_default_priority_does_not_refuse_an_inherited_grant(
        monkeypatch, request_defaults):
    # the defaults are for requests that queue; an inherited grant queues for nothing
    monkeypatch.setenv(test_window.WINDOW_GRANT_ENV, "parent")
    monkeypatch.setenv(test_window.WINDOW_CLASS_ENV, "targeted")
    assert test_window.acquire("targeted").source == "inherited"


def test_the_request_defaults_stop_at_the_pytest_a_grant_covers(monkeypatch, request_defaults):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    grant = test_window.acquire("targeted")
    env = grant.child_env()
    grant.release()
    for name in test_window.REQUEST_DEFAULT_ENVS:
        assert name not in env
    assert env[test_window.WINDOW_GRANT_ENV] == "g-1"
    # a base the caller passes is not read back from the process environment
    assert test_window.WINDOW_PRIORITY_ENV not in grant.child_env(
        {test_window.WINDOW_PRIORITY_ENV: "-1"})


def test_a_refusal_reason_reaches_the_caller(monkeypatch):
    class _Refusing(_Client):
        def post(self, path, body, **kwargs):
            return {"granted": False, "position": 1, "reason": "the targeted cap (3) is reached"}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Refusing())
    with pytest.raises(test_window.WindowUnavailable, match=r"targeted cap \(3\)"):
        test_window.acquire("targeted", wait=0)


def test_daemon_unavailable_does_not_start_a_fallback(monkeypatch):
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: None)
    for cls in ("targeted", "sweep"):
        with pytest.raises(test_window.WindowUnavailable, match="daemon test window unavailable"):
            test_window.acquire(cls, wait=0)


def test_acquire_failure_does_not_start_a_fallback(monkeypatch):
    class Failed(_Client):
        def post(self, path, body, **kwargs):
            raise test_window.daemon_client.DaemonClientError("offline")
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: Failed())
    with pytest.raises(test_window.WindowUnavailable, match="offline"):
        test_window.acquire("targeted", wait=0)


def test_a_broken_long_poll_asks_again_with_the_same_request(monkeypatch, capsys):
    """A daemon restart breaks the long-poll; the client reconnects (a new
    daemon, a new client) and sends the same request_id."""
    bodies = []

    class Broken(_Client):
        def post(self, path, body, **kwargs):
            bodies.append(dict(body))
            raise test_window.daemon_client.DaemonClientError("connection reset")

    class Fresh(_Client):
        def post(self, path, body, **kwargs):
            bodies.append(dict(body))
            return super().post(path, body, **kwargs)

    clients = iter([Broken(), Fresh()])
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: next(clients))
    monkeypatch.setattr(test_window.time, "sleep", lambda _: None)
    grant = test_window.acquire("targeted", wait=600)
    assert grant.grant_id == "g-1" and isinstance(grant._client, Fresh)
    assert len(bodies) == 2
    assert bodies[0]["request_id"] == bodies[1]["request_id"]
    assert len(bodies[0]["request_id"]) == 12
    assert 0 < bodies[1]["wait"] <= 600
    assert "asking again with the same request" in capsys.readouterr().err


def test_the_rejoin_gives_up_after_its_grace(monkeypatch):
    class Broken(_Client):
        def post(self, path, body, **kwargs):
            raise test_window.daemon_client.DaemonClientError("offline")

    clock = {"t": 0.0}
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: Broken())
    monkeypatch.setattr(test_window.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(test_window.time, "sleep",
                        lambda s: clock.__setitem__("t", clock["t"] + s))
    with pytest.raises(test_window.WindowUnavailable, match="offline"):
        test_window.acquire("targeted", wait=1800)
    assert test_window.REJOIN_GRACE <= clock["t"] < test_window.REJOIN_GRACE + 2 * test_window.REJOIN_POLL


def test_await_failure_does_not_start_a_fallback(monkeypatch):
    class Failed(_Client):
        def post(self, path, body, **kwargs):
            raise test_window.daemon_client.DaemonClientError("offline")
    monkeypatch.setattr(test_window.time, "sleep", lambda _: None)
    with pytest.raises(test_window.WindowUnavailable, match="while waiting"):
        test_window._await_borrowed(Failed(), {"grant_id": "g"}, "targeted", None, 0, 10, 0)


def test_operator_override_is_reported(monkeypatch, capsys):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setenv(test_window.WINDOW_MODE_ENV, "off")
    grant = test_window.acquire("sweep")
    assert grant.source == "disabled"
    assert "no concurrency guard" in capsys.readouterr().err


def test_a_managed_session_cannot_switch_the_window_off(monkeypatch, capsys):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setenv(test_window.WINDOW_MODE_ENV, "off")
    grant = test_window.acquire("targeted")
    assert grant.source == "daemon"
    assert "ignored inside managed session 's9'" in capsys.readouterr().err
    grant.release()


def test_the_direct_child_is_told_to_report_into_the_grant():
    grant = test_window.WindowGrant("targeted", "g-9", 2, "daemon", 0.0, "s1")
    env = grant.child_env({})
    assert env[test_window.WINDOW_REPORT_ENV] == "1"
    assert env[test_window.WINDOW_GRANT_ENV] == "g-9"


def test_the_child_env_keeps_the_runner_guard_when_the_caller_replaces_pythonpath(
    tmp_path,
):
    """A caller's own ``PYTHONPATH`` must not cost the child its pytest guard.

    ``PYTHONPATH=<worktree>/src`` is how a worker tests a worktree's code. The
    session environment carries ``PYTEST_PLUGINS=claunch_window_guard`` and a
    ``PYTHONPATH`` ending in the guard's directory; replacing the path alone
    left the plugin named but unimportable and the child pytest ended at start
    (s7458-d, 2026-11-27). The caller's path stays first, so the worktree's
    code still wins.
    """
    grant = test_window.WindowGrant("targeted", "g-9", 2, "daemon", 0.0, "s1")
    worktree_src = str(tmp_path / "src")
    env = grant.child_env(
        {
            "PYTHONPATH": worktree_src,
            "PYTEST_PLUGINS": "claunch_window_guard,uds_plugin",
            "NODE_OPTIONS": "",
        }
    )
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == worktree_src
    assert str(window_enforce.INJECT_DIR) in parts
    assert env["PYTEST_PLUGINS"].split(",") == [
        "claunch_window_guard",
        "uds_plugin",
    ]
    assert window_enforce.require_option() in env["NODE_OPTIONS"]


def test_a_child_env_carries_the_guard_outside_a_managed_session(monkeypatch):
    """``window run`` is claunch's own wrapper: its child carries the guard
    whether or not the caller stands in a managed session.

    That is the wider of the two repairs. A narrow one -- restore only when
    ``PYTEST_PLUGINS`` still names the guard and ``PYTHONPATH`` lost its
    directory -- would change nothing outside a session, but a caller that
    dropped the name outright would run an unguarded pytest, which is what
    the guard exists to refuse. The measured cost of the wider rule: an
    operator's own ``claunch window run pytest`` child gets the two
    variables too, and the grant it just took covers them.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    grant = test_window.WindowGrant("targeted", "g-4", 1, "daemon", 0.0, None)
    env = grant.child_env({})
    assert window_enforce.GUARD_MODULE in env["PYTEST_PLUGINS"].split(",")
    assert str(window_enforce.INJECT_DIR) in env["PYTHONPATH"].split(os.pathsep)


def test_the_deferred_runner_starts_with_the_guard_too(monkeypatch, tmp_path):
    """``--defer-aware`` runs the caller's command from a second process.

    Its environment is built from ``os.environ`` (``_start_runner``), so the
    same replaced ``PYTHONPATH`` that cost the direct child its guard would
    cost the runner's pytest the same import (s7458-d).
    """
    seen = {}

    class _Proc:
        pid = 1234

    def fake_popen(argv, **kwargs):
        seen["env"] = kwargs.get("env")
        return _Proc()

    monkeypatch.setattr(test_window.subprocess, "Popen", fake_popen)
    worktree_src = str(tmp_path / "src")
    monkeypatch.setenv("PYTHONPATH", worktree_src)
    monkeypatch.setenv("PYTEST_PLUGINS", "claunch_window_guard")
    grant = test_window.WindowGrant("targeted", "g-3", 1, "daemon", 0.0, "s1")
    test_window._start_runner(grant, ["true"], tmp_path)

    parts = seen["env"]["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == worktree_src
    assert str(window_enforce.INJECT_DIR) in parts
    assert seen["env"][test_window.WINDOW_DEFER_RUNNER_ENV]


def test_a_result_is_reported_only_for_a_daemon_grant(monkeypatch):
    client = _Client()
    client_calls = client.calls

    def post(path, body, **kwargs):
        client_calls.append((path, body, kwargs))
        return {"reported": True}

    client.post = post
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    for skipped in ("disabled", "sweep-fallback", "targeted-fallback", ""):
        assert not test_window.report_result(skipped, {"outcome": "passed"})
    assert client_calls == []
    assert test_window.report_result("g-1", {"outcome": "passed"})
    assert client_calls[0][:2] == (
        "/api/window/report", {"grant_id": "g-1", "result": {"outcome": "passed"}}
    )


def test_a_report_that_cannot_reach_the_daemon_costs_nothing(monkeypatch):
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: None)
    assert not test_window.report_result("g-1", {"outcome": "passed"})

    class _Old(_Client):
        def post(self, path, body, **kwargs):
            raise test_window.daemon_client.DaemonClientError("404")

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Old())
    assert not test_window.report_result("g-1", {"outcome": "passed"})


def test_the_wait_is_announced_before_the_call_that_blocks(monkeypatch, capsys):
    """A run killed while it queues must still say what it was waiting for.

    The POST blocks until the grant or the budget runs out, and a caller's
    shell ``timeout`` can expire while it sits in that queue — in which case
    nothing after the POST ever runs. So the line has to be out before it.
    Measured 2026-10-06: a six-module run queued 1187s for its grant under an
    800s timeout and left no output at all, and the session that ran it read
    that as a stalled checkout and wrote it into a round report.
    """
    class _Killed(_Client):
        def post(self, path, body, **kwargs):
            # Where a shell timeout lands: this never returns.
            raise KeyboardInterrupt

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Killed())
    with pytest.raises(KeyboardInterrupt):
        test_window.acquire("targeted", wait=800)
    assert (
        "waiting for the targeted test window (up to 800s)"
        in capsys.readouterr().err
    )

    # No budget means nothing blocks, so there is nothing to announce.
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Client())
    test_window.acquire("targeted", wait=0).release()
    assert "waiting for the" not in capsys.readouterr().err


def test_a_refusal_says_how_long_it_waited(monkeypatch):
    """A refusal that came back at once and one that spent the budget queued
    are different events; without the elapsed half they read the same."""
    class _Refusing(_Client):
        def post(self, path, body, **kwargs):
            return {"granted": False, "reason": "the targeted cap (3) is reached"}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Refusing())
    with pytest.raises(test_window.WindowUnavailable) as caught:
        test_window.acquire("targeted", wait=0)
    assert "targeted cap (3)" in str(caught.value)
    assert "after 0s" in str(caught.value)


def test_a_pytest_session_maps_to_the_result_fields():
    stats = {"passed": [1, 2, 3], "failed": [1], "error": [], "skipped": [1, 2]}
    result = test_window.pytest_result(1, stats, 6, 12.34)
    assert result == {
        "outcome": "failed", "exit_code": 1, "passed": 3, "failed": 1,
        "errors": 0, "skipped": 2, "collected": 6, "duration": 12.3,
        "timeouts": 0,
    }
    assert test_window.pytest_result(0, {}, 0, 0)["outcome"] == "passed"
    assert test_window.pytest_result(2, {}, 0, 0)["outcome"] == "interrupted"
    assert test_window.pytest_result(5, {}, 0, 0)["outcome"] == "no_tests"
    assert test_window.pytest_result(4, {}, 0, 0)["outcome"] == "error"


def test_xdist_width_is_read_and_cut_to_the_grant():
    from types import SimpleNamespace

    option = SimpleNamespace(tx=["popen"] * 16, numprocesses=16)
    assert test_window.requested_xdist_width(option) == 16
    assert test_window.clamp_xdist_width(option, 4) == (16, 4)
    assert option.tx == ["popen"] * 4 and option.numprocesses == 4
    assert test_window.clamp_xdist_width(option, 4) is None  # already within

    starred = SimpleNamespace(tx=["6*popen"])
    assert test_window.requested_xdist_width(starred) == 6
    assert test_window.clamp_xdist_width(starred, 2) == (6, 2)

    serial = SimpleNamespace(tx=[])
    assert test_window.requested_xdist_width(serial) == 1
    assert test_window.clamp_xdist_width(serial, 1) is None

    remote = SimpleNamespace(tx=["ssh=host//python=python3"] * 3)
    assert test_window.clamp_xdist_width(remote, 1) is None  # not ours to edit


class _Borrowing:
    """A daemon that answers ``borrowed`` and then the remote result."""

    def __init__(self, final):
        self.calls = []
        self.final = final

    def post(self, path, body, **kwargs):
        self.calls.append((path, body))
        if path.endswith("/acquire"):
            return {"granted": False, "grant_id": "g-9",
                    "borrowed": {"machine": "b", "phase": "claimed"}}
        if len([c for c in self.calls if c[0].endswith("/await")]) == 1:
            return {"granted": False, "pending": True, "grant_id": "g-9",
                    "borrowed": {"machine": "b", "phase": "testing"}}
        return self.final


def test_a_borrowed_request_raises_the_remote_result(monkeypatch, tmp_path, capsys):
    client = _Borrowing({"granted": False, "remote": {"exit_code": 0, "machine": "b"}})
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setattr(test_window, "borrow_info", lambda args, cwd=None: {"v": 1, "x": args})
    with pytest.raises(test_window.RemoteResult) as caught:
        test_window.acquire("targeted", borrow_args=["tests/test_x.py"])
    assert caught.value.exit_code == 0
    assert client.calls[0][1]["borrow"] == {"v": 1, "x": ["tests/test_x.py"]}
    assert [c[0] for c in client.calls[1:]] == ["/api/window/await"] * 2
    err = capsys.readouterr().err
    assert "borrowed by b (claimed)" in err and "borrowed by b (testing)" in err


def test_a_gate_run_marks_its_borrow_for_judging(monkeypatch):
    """claunch-i5bqz.9: ``borrow_judge`` travels in the borrow info; without
    it the info carries no ``judge`` (a hand-run pytest keeps every failure)."""
    for judge, expected in ((True, True), (False, None)):
        client = _Client()
        monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
        monkeypatch.setattr(test_window, "borrow_info", lambda args, cwd=None: {"v": 1})
        test_window.acquire("targeted", borrow_args=["tests"], borrow_judge=judge).release()
        assert client.calls[0][1]["borrow"].get("judge") is expected


def test_a_revoked_borrow_ends_in_a_grant_here(monkeypatch):
    client = _Borrowing({"granted": True, "grant_id": "g-9", "advisory_n": 3})
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setattr(test_window, "borrow_info", lambda args, cwd=None: {"v": 1})
    grant = test_window.acquire("targeted", borrow_args=[])
    assert (grant.grant_id, grant.advisory_n, grant.source) == ("g-9", 3, "daemon")


def test_borrowing_can_be_switched_off(monkeypatch):
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setenv(test_window.WINDOW_BORROW_ENV, "0")
    test_window.acquire("targeted", borrow_args=["tests"]).release()
    assert "borrow" not in client.calls[0][1]


def test_replay_remote_writes_junit_and_result_and_exits_with_the_code(tmp_path, capsys):
    import argparse

    class _PM:
        def get_plugin(self, name):
            return None

        def unregister(self, plugin):
            pass

    config = argparse.Namespace(
        option=argparse.Namespace(xmlpath=str(tmp_path / "out" / "j.xml")),
        pluginmanager=_PM(), stash=pytest.Stash())
    remote = {"exit_code": 1, "output": "FAILED t.py::x\n1 failed in 1s", "machine": "b",
              "junit": "<testsuite/>", "window_result": {"outcome": "failed"}}
    result = tmp_path / "r.json"
    with pytest.raises(pytest.exit.Exception) as caught:
        test_window.replay_remote(config, remote, result_file=str(result))
    assert caught.value.returncode == 1
    assert (tmp_path / "out" / "j.xml").read_text() == "<testsuite/>"
    assert '"failed"' in result.read_text()
    assert "1 failed in 1s" in capsys.readouterr().out


def test_replay_remote_does_not_crash_on_characters_the_console_cannot_encode(
        tmp_path, monkeypatch):
    import argparse

    class _PM:
        def get_plugin(self, name):
            return None

        def unregister(self, plugin):
            pass

    config = argparse.Namespace(
        option=argparse.Namespace(xmlpath=None),
        pluginmanager=_PM(), stash=pytest.Stash())
    remote = {"exit_code": 1, "output": "prefix \ufffd FAILED t.py::x\n", "machine": "b"}
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp949", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    with pytest.raises(pytest.exit.Exception) as caught:
        test_window.replay_remote(config, remote)
    stream.flush()
    written = raw.getvalue().decode("cp949")
    assert caught.value.returncode == 1
    assert "borrowed and ran on b" in written
    assert "prefix ? FAILED t.py::x" in written


# ---- a person's verdict (claunch-az237.8) ---------------------------------- #

def test_a_verdict_while_waiting_raises_human_verdict(monkeypatch):
    class _Judged(_Client):
        def post(self, path, body, **kwargs):
            self.calls.append((path, body, kwargs))
            return {"granted": False, "grant_id": "g-1",
                    "verdict": {"verdict": "skip", "by": "user (web)", "reason": "slow"}}

    client = _Judged()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    with pytest.raises(test_window.HumanVerdict) as caught:
        test_window.acquire("targeted", wait=5, verdict_signal=True)
    assert caught.value.exit_code == 0
    assert caught.value.verdict["reason"] == "slow"
    assert "the tests did not run" in str(caught.value)
    # A caller that knows only WindowUnavailable still stops.
    assert isinstance(caught.value, test_window.WindowUnavailable)
    assert client.calls[0][1]["verdict_signal"] is True
    assert test_window.HumanVerdict({"verdict": "reject"}).exit_code == 1


def test_a_held_grant_reads_its_verdict_once_and_keeps_it(monkeypatch):
    class _Reading(_Client):
        def get(self, path, **kwargs):
            self.calls.append((path, None, kwargs))
            return {"verdict": {"verdict": "reject", "by": "user (web)"}}

    client = _Reading()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    grant = test_window.acquire("targeted")
    assert grant.verdict()["verdict"] == "reject"
    assert grant.verdict()["verdict"] == "reject"
    gets = [c for c in client.calls if c[0].startswith("/api/window/verdict")]
    assert gets == [("/api/window/verdict?grant_id=g-1", None, {"timeout": 5.0})]


def test_no_verdict_and_an_unreachable_daemon_read_as_none(monkeypatch):
    class _Empty(_Client):
        def get(self, path, **kwargs):
            return {"verdict": None}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Empty())
    assert test_window.acquire("targeted").verdict() is None

    class _Broken(_Client):
        def get(self, path, **kwargs):
            raise test_window.daemon_client.DaemonClientError("gone")

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: _Broken())
    assert test_window.acquire("targeted").verdict() is None
    assert test_window.inherited_grant() is None


def test_apply_verdict_sets_the_exit_status(monkeypatch, capsys):
    session = type("S", (), {"exitstatus": 1})()
    grant = test_window.WindowGrant("targeted", "g-1", 2, "daemon", 0.0, "s1")
    assert test_window.apply_verdict(session, None) is None
    grant._verdict = {"verdict": "skip", "by": "user (web)"}
    assert test_window.apply_verdict(session, grant)["verdict"] == "skip"
    assert session.exitstatus == 0
    assert "HUMAN VERDICT: skip" in capsys.readouterr().err


def _ref_repo(tmp_path):
    import subprocess

    top = tmp_path / "repo"
    top.mkdir()
    run = lambda *a: subprocess.run(  # noqa: E731
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(top), *a],
        check=True, capture_output=True, text=True).stdout.strip()
    run("init", "-q")
    (top / "a.py").write_text("a = 1\n", encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "first")
    return top, run


def test_the_local_measuring_ref_is_deleted_when_the_grant_is_released(monkeypatch, tmp_path):
    """claunch-i5bqz.19 (review F1): a request granted at once is no waiting
    request the daemon follows, so its client deletes its own ref."""
    top, run = _ref_repo(tmp_path)
    (top / "a.py").write_text("a = 2\n", encoding="utf-8")
    client = _Client()
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setattr(test_window, "borrow_info",
                        lambda args, cwd=None: {"v": 1, "toplevel": str(top)})
    grant = test_window.acquire("targeted", borrow_args=["tests"])
    sent = client.calls[0][1]["borrow"]["ref"]
    assert sent["snapshot"] is True and run("rev-parse", sent["name"]) == sent["commit"]
    grant.release()
    assert run("for-each-ref", "refs/claunch/window/") == ""


def test_the_local_measuring_ref_is_deleted_when_the_remote_result_comes(monkeypatch, tmp_path):
    top, run = _ref_repo(tmp_path)
    client = _Borrowing({"granted": False, "remote": {"exit_code": 0, "machine": "b"}})
    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: client)
    monkeypatch.setattr(test_window, "borrow_info",
                        lambda args, cwd=None: {"v": 1, "toplevel": str(top)})
    with pytest.raises(test_window.RemoteResult):
        test_window.acquire("targeted", borrow_args=["tests"])
    assert run("for-each-ref", "refs/claunch/window/") == ""


def test_a_refused_request_leaves_no_local_measuring_ref(monkeypatch, tmp_path):
    top, run = _ref_repo(tmp_path)

    class Refusing:
        def post(self, path, body, **kwargs):
            return {"granted": False, "timeout": True}

    monkeypatch.setattr(test_window.daemon_client, "connect", lambda: Refusing())
    monkeypatch.setattr(test_window, "borrow_info",
                        lambda args, cwd=None: {"v": 1, "toplevel": str(top)})
    with pytest.raises(test_window.WindowUnavailable):
        test_window.acquire("targeted", borrow_args=["tests"])
    assert run("for-each-ref", "refs/claunch/window/") == ""


@pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW is Windows'")
def test_a_detached_run_starts_its_command_without_a_console(monkeypatch):
    """A console command under ``CLAUNCH_WINDOW_TASK`` gets CREATE_NO_WINDOW.

    The task process is DETACHED_PROCESS (no console); a console child started
    without the flag gets a new console whose Windows Terminal host fails with
    ERROR_NO_DATA (0x800700e8). A session run keeps its inherited console."""
    import subprocess

    from claude_launcher.daemon import win_job

    seen = []

    class _Proc:
        pid = 4242

        def wait(self):
            return 0

    def fake_popen(argv, **kw):
        seen.append(kw)
        return _Proc()

    monkeypatch.setattr(test_window.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(win_job.ProcessJob, "create", staticmethod(lambda: None))
    for marker, want in (("wd-0123456789ab", True), (None, False)):
        if marker is None:
            monkeypatch.delenv(window_task.TASK_ENV, raising=False)
        else:
            monkeypatch.setenv(window_task.TASK_ENV, marker)
        seen.clear()
        code, info = test_window.run_command_report([sys.executable, "-c", "pass"])
        assert (code, info) == (0, {})
        flags = seen[0].get("creationflags", 0)
        assert bool(flags & subprocess.CREATE_NO_WINDOW) is want
        assert (seen[0].get("stdout"), seen[0].get("stderr")) == \
            ((1, 2) if want else (None, None))


@pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW is Windows'")
def test_a_detached_runner_and_git_call_get_no_console(monkeypatch, tmp_path):
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    seen = []

    class _Proc:
        pid = 4242

    def fake_popen(argv, **kw):
        seen.append(kw)
        return _Proc()

    def fake_run(argv, **kw):
        seen.append(kw)
        return SimpleNamespace(stdout="abc\n", returncode=0)

    monkeypatch.setattr(test_window.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(test_window.subprocess, "run", fake_run)
    monkeypatch.setenv(window_task.TASK_ENV, "wd-0123456789ab")
    grant = test_window.WindowGrant("targeted", "g-3", 1, "daemon", 0.0, "s1")
    test_window._start_runner(grant, ["true"], tmp_path)
    assert seen[-1]["creationflags"] & subprocess.CREATE_NO_WINDOW
    # CREATE_NO_WINDOW leaves a console child without handles unless named:
    # the inherited stdout/stderr must be passed on explicitly.
    assert (seen[-1].get("stdout"), seen[-1].get("stderr")) == (1, 2)
    assert test_window._git_out(Path("."), "rev-parse", "HEAD") == "abc"
    assert seen[-1]["creationflags"] & subprocess.CREATE_NO_WINDOW

    monkeypatch.delenv(window_task.TASK_ENV, raising=False)
    test_window._start_runner(grant, ["true"], tmp_path)
    assert not seen[-1]["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert "stdout" not in seen[-1]
    test_window._git_out(Path("."), "rev-parse", "HEAD")
    assert "creationflags" not in seen[-1]
