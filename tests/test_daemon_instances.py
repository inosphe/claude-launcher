"""Named daemon instances (tmux ``-L`` style): path isolation and selection."""

from __future__ import annotations

import pytest

from claude_launcher import cli
from claude_launcher.daemon import paths, runtime_state


def test_default_instance_paths(home, monkeypatch):
    monkeypatch.delenv(paths.INSTANCE_ENV, raising=False)
    assert paths.instance() == ""
    assert paths.daemon_dir() == home / "daemon"
    assert paths.mesh_root() == home / "daemon" / "mesh"


def test_named_instance_paths(home, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_ENV, "alpha")
    assert paths.instance() == "alpha"
    assert paths.daemon_dir() == home / "daemons" / "alpha"
    assert paths.daemon_json() == home / "daemons" / "alpha" / "daemon.json"
    assert paths.mesh_root() == home / "daemons" / "alpha" / "mesh"
    # sibling instances never share a directory
    monkeypatch.setenv(paths.INSTANCE_ENV, "beta")
    assert paths.daemon_dir() == home / "daemons" / "beta"


@pytest.mark.parametrize(
    "bad",
    ["../evil", "a/b", "a\\b", ".hidden", "-lead", "spa ce", "x" * 65],
)
def test_invalid_instance_names_rejected(home, monkeypatch, bad):
    with pytest.raises(ValueError):
        paths.validate_instance(bad)
    monkeypatch.setenv(paths.INSTANCE_ENV, bad)
    with pytest.raises(ValueError):
        paths.instance()


def test_daemon_json_records_instance(home, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_ENV, "alpha")
    runtime_state.write_daemon_json("127.0.0.1", 12345)
    doc = runtime_state.read_daemon_json()
    assert doc["instance"] == "alpha"
    assert doc["port"] == 12345
    # the default instance sees nothing — separate discovery files
    monkeypatch.delenv(paths.INSTANCE_ENV)
    assert runtime_state.read_daemon_json() is None
    runtime_state.write_daemon_json("127.0.0.1", 1)
    assert runtime_state.read_daemon_json()["instance"] is None


def test_instance_locks_are_independent(home, monkeypatch):
    monkeypatch.delenv(paths.INSTANCE_ENV, raising=False)
    default_lock = runtime_state.SingletonLock()
    monkeypatch.setenv(paths.INSTANCE_ENV, "alpha")
    alpha_lock = runtime_state.SingletonLock()
    alpha_lock2 = runtime_state.SingletonLock()
    try:
        assert default_lock.acquire()
        assert alpha_lock.acquire()  # different instance -> different lock file
        assert not alpha_lock2.acquire()  # same instance -> excluded
    finally:
        alpha_lock.release()
        default_lock.release()


def test_known_instances_enumeration(home):
    assert paths.known_instances() == []
    (home / "daemon").mkdir()
    (home / "daemons" / "beta").mkdir(parents=True)
    (home / "daemons" / "alpha").mkdir()
    (home / "daemons" / ".not-an-instance").mkdir()  # invalid name: ignored
    assert paths.known_instances() == ["", "alpha", "beta"]


def test_restart_all_skips_stopped_instances(home, capsys, monkeypatch):
    # state dirs exist but no server answers -> everything skipped, exit 0.
    # ``_restart_refusal`` refuses any restart while CLAUNCH_SESSION is set
    # (AGENTS.md: restart is the operator's), so a run inside a managed
    # session would measure that refusal (exit 3) instead of the skip path.
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    (home / "daemon").mkdir()
    (home / "daemons" / "alpha").mkdir(parents=True)
    from claude_launcher import cli

    assert cli.main(["daemon", "restart", "--all"]) == 0
    out = capsys.readouterr().out
    assert "default: not running -- skipped" in out
    assert "alpha: not running -- skipped" in out
    assert "0 daemon(s) restarted" in out


def test_restart_all_is_refused_inside_a_managed_session(home, capsys,
                                                          monkeypatch):
    """The other side of the test above: with CLAUNCH_SESSION set, the same
    ``restart --all`` stops nothing and says why. Without this, removing the
    guard leaves the skip test green (it clears the variable)."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s-test")
    monkeypatch.delenv("CLAUNCH_RESTART_CLOCK", raising=False)
    (home / "daemon").mkdir()
    (home / "daemons" / "alpha").mkdir(parents=True)
    from claude_launcher import cli, cli_sessions

    assert cli.main(["daemon", "restart", "--all"]) == cli_sessions.RESTART_REFUSED
    captured = capsys.readouterr()
    assert "cannot run inside a managed session" in captured.err
    assert "nothing was stopped" in captured.err
    assert "skipped" not in captured.out


@pytest.mark.parametrize("action,done", [("stop", "stopped"), ("start", "started")])
def test_stop_and_start_are_refused_inside_a_managed_session(
        home, capsys, monkeypatch, action, done):
    """A session's shell neither stops nor starts the daemon (claunch-5hjjt):
    a backtick span in a ``claunch spawn --task "..."`` argument ran
    ``claunch daemon stop`` as a command substitution and took the daemon
    and 37 sessions down. The refusal comes before the client is touched and
    before the stop is recorded as a request."""
    from claude_launcher import cli, cli_sessions, daemon_client
    from claude_launcher.daemon import restart_notice

    monkeypatch.setenv("CLAUNCH_SESSION", "s-test")
    reached = []
    for name in ("stop", "connect", "connect_or_start"):
        monkeypatch.setattr(daemon_client, name,
                            lambda *a, _n=name, **k: reached.append(_n))
    monkeypatch.setattr(restart_notice, "record_request_from_env",
                        lambda *a, **k: reached.append("record"))

    assert cli.main(["daemon", action]) == cli_sessions.RESTART_REFUSED
    err = capsys.readouterr().err
    assert f"daemon {action} cannot run inside a managed session" in err
    assert f"nothing was {done}" in err and "s-test" in err
    assert reached == []


def test_stop_and_start_run_from_the_operators_shell(home, capsys, monkeypatch):
    """The other side: with no CLAUNCH_SESSION the immediate path stays."""
    from claude_launcher import cli, daemon_client
    from claude_launcher.daemon import restart_notice

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(daemon_client, "stop", lambda *a, **k: True)
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: object())
    monkeypatch.setattr(restart_notice, "record_request_from_env",
                        lambda *a, **k: None)

    assert cli.main(["daemon", "stop"]) == 0
    assert cli.main(["daemon", "start"]) == 0
    out = capsys.readouterr().out
    assert "daemon stopped" in out and "daemon is already running" in out


def test_cli_rejects_bad_instance_flag(home, monkeypatch, capsys):
    monkeypatch.setenv(paths.INSTANCE_ENV, "placeholder")  # so teardown restores
    assert cli.main(["-L", "bad/name", "daemon", "status"]) == 2
    assert "bad daemon instance name" in capsys.readouterr().err


def test_cli_instance_flag_sets_env(home, monkeypatch, capsys):
    import os

    monkeypatch.setenv(paths.INSTANCE_ENV, "placeholder")  # so teardown restores
    # daemon isn't running: status exits 1, but the env must be switched first
    assert cli.main(["-L", "alpha", "daemon", "status"]) == 1
    assert os.environ[paths.INSTANCE_ENV] == "alpha"
    assert "not running" in capsys.readouterr().out


def test_main_selects_default_instance(home, monkeypatch):
    """claunch-xliqf: ``main`` is the default daemon's id, so naming it lands on
    the default instance's paths and config file, not a ``daemons/main``."""
    from claude_launcher import config

    monkeypatch.delenv(paths.INSTANCE_ENV, raising=False)
    default = (paths.daemon_dir(), config.sync_file())
    assert paths.select_instance("main") == ""
    assert paths.select_instance(" main ") == ""
    assert paths.select_instance("alpha") == "alpha"
    monkeypatch.setenv(paths.INSTANCE_ENV, "main")
    assert paths.instance() == ""
    assert (paths.daemon_dir(), config.sync_file()) == default
    assert default == (home / "daemon", home / config.CONFIG_NAME)


def test_default_is_not_an_instance_name(home, monkeypatch):
    with pytest.raises(ValueError, match="'main'"):
        paths.select_instance("default")
    with pytest.raises(ValueError):
        paths.validate_instance("default")
    monkeypatch.setenv(paths.INSTANCE_ENV, "default")
    with pytest.raises(ValueError):
        paths.instance()


def test_known_instances_skip_a_default_directory(home):
    (home / "daemon").mkdir()
    for name in ("default", "alpha"):
        (home / "daemons" / name).mkdir(parents=True)
    assert paths.known_instances() == ["", "alpha"]


def test_cli_main_flag_clears_inherited_instance(home, monkeypatch, capsys):
    import os

    monkeypatch.setenv(paths.INSTANCE_ENV, "alpha")  # a shell of another instance
    assert cli.main(["-L", "main", "daemon", "status"]) == 1
    assert paths.INSTANCE_ENV not in os.environ
    assert paths.daemon_dir() == home / "daemon"
    assert "not running" in capsys.readouterr().out


def test_cli_rejects_default_flag(home, monkeypatch, capsys):
    monkeypatch.setenv(paths.INSTANCE_ENV, "placeholder")  # so teardown restores
    assert cli.main(["-L", "default", "daemon", "status"]) == 2
    err = capsys.readouterr().err
    assert "default daemon's id is 'main'" in err
