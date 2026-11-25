"""Per-instance manifests (daemon/instance_manifest.py): a named daemon
instance declares its own launcher home (which holds its config file) and
port once, and ``claunch -L NAME`` applies them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from claude_launcher import cli, cli_sessions, config
from claude_launcher.daemon import instance_manifest as im
from claude_launcher.daemon import paths


#: Every variable ``apply()`` or ``claunch -L`` may write.
_ENV_VARS = (paths.INSTANCE_ENV, *im.ENV_VARS)
#: The one of them the ``home`` fixture owns (set per test, restored by it).
_HOME_VARS = (config.LAUNCHER_HOME_ENV,)
#: What the instance variables held when this module was imported. Every
#: test checks, before touching anything, that the test before it left them
#: that way -- a leak shows up at the very next test, in this module, instead
#: of as an unrelated failure in whichever module is collected after it.
_ENV_AT_IMPORT = {v: os.environ.get(v) for v in _ENV_VARS if v not in _HOME_VARS}


@pytest.fixture(autouse=True)
def clean_env(home):
    """Start each test with no instance selected and no manifest applied, and
    put every variable back exactly as it was when the test ends -- present
    values restored, absent ones deleted.

    This is a snapshot and restore, not monkeypatch, on purpose:
    ``monkeypatch.delenv(var, raising=False)`` on a variable that is ABSENT
    records nothing, so a value the code under test then writes into
    ``os.environ`` directly (``apply()`` sets CLAUNCH_INSTANCE_APPLIED, the
    CLI's ``-L`` sets CLAUNCH_DAEMON) outlives the test. That is how this
    module leaked an instance into ``test_loops.py`` and broke seven of its
    tests in the same process (claunch-50qrv). The home variable the
    ``home`` fixture set is kept, never deleted: deleting them sends the
    test to the developer's real ~/.claude-launcher.
    """
    before = {v: os.environ.get(v) for v in _ENV_VARS}
    left_over = {v: before[v] for v in _ENV_AT_IMPORT if before[v] != _ENV_AT_IMPORT[v]}
    assert not left_over, f"a previous test left instance state in os.environ: {left_over}"
    for var in _ENV_VARS:
        if var not in _HOME_VARS:
            os.environ.pop(var, None)
    assert config.launcher_home() == home
    yield
    for var, value in before.items():
        if value is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = value


def _manifest(base: Path, name: str, doc: dict) -> Path:
    p = base / "daemons" / name / "instance.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return p


def test_no_manifest_changes_nothing(home, monkeypatch):
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    assert im.apply() is None
    assert config.launcher_home() == home
    assert im.APPLIED_ENV not in os.environ


def test_manifest_moves_home_config_and_port(home, tmp_path, monkeypatch):
    team_home = tmp_path / "team-home"
    team_cfg = team_home / ".claunch.yaml"
    _manifest(home, "team", {"home": str(team_home), "port": 8390})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")

    m = im.apply()

    assert m is not None and m.name == "team"
    assert config.launcher_home() == team_home
    assert config.profiles_dir() == team_home / "profiles"
    assert config.sync_file() == team_cfg
    assert os.environ["CLAUNCH_DAEMON_PORT"] == "8390"
    # The instance's state stays next to its manifest, under the base home.
    assert paths.base_home() == home
    assert paths.daemon_dir() == home / "daemons" / "team"
    assert paths.known_instances() == ["team"]


def test_omitted_keys_stay_shared(home, monkeypatch):
    _manifest(home, "team", {"port": 8391})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()
    assert config.launcher_home() == home
    assert config.sync_file() == home / ".claunch.yaml"
    assert os.environ["CLAUNCH_DAEMON_PORT"] == "8391"


def test_apply_is_idempotent_within_a_process_tree(home, tmp_path, monkeypatch):
    _manifest(home, "team", {"home": str(tmp_path / "t")})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    assert im.apply() is not None
    # A daemon or session the CLI started inherits the env and must not
    # re-resolve the manifest against the moved home.
    assert im.apply() is None
    assert config.launcher_home() == tmp_path / "t"


def test_a_session_of_an_instance_reaches_it_without_L(home, tmp_path, monkeypatch):
    """An agent in a session of ``claunch -L team`` runs ``claunch cflow ...``
    with no ``-L``, and the command still resolves the team instance
    (claunch-d55af).

    The chain is environment inheritance: the daemon holds CLAUNCH_DAEMON and
    the manifest's variables in ``os.environ``, :func:`harness.build_command`
    starts the session's env from it, and the CLI started from that env finds
    the manifest already applied. This pins the middle link; the two ends are
    ``test_apply_is_idempotent_within_a_process_tree`` and
    ``test_real_daemon_process_runs_under_its_manifest``.
    """
    from claude_launcher import profile
    from claude_launcher.daemon import harness

    team_home = tmp_path / "team-home"
    _manifest(home, "team", {"home": str(team_home), "port": 8394})
    # What `claunch -L team` / `claunch-daemon --name team` do to the daemon.
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()
    profile.create("work")

    sdef = harness.normalize(
        harness.SessionDef(name="sx", profile="work", cwd=str(tmp_path))
    )
    _, env, _ = harness.build_command(sdef)

    assert env[paths.INSTANCE_ENV] == "team"
    assert env[im.APPLIED_ENV] == "team"
    assert env[config.LAUNCHER_HOME_ENV] == str(team_home)

    # The session's own `claunch ...`: a process whose environment is the
    # session's and nothing else, going through what cli.main does first.
    saved = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        assert im.apply() is None
        assert paths.instance() == "team"
        assert paths.daemon_dir() == home / "daemons" / "team"
        assert config.launcher_home() == team_home
    finally:
        os.environ.clear()
        os.environ.update(saved)


@pytest.mark.parametrize("origin", ["handoff", "manifest"])
def test_a_session_does_not_carry_its_daemons_port(home, tmp_path, monkeypatch, origin):
    """The port is the daemon's setting, whatever put it in the daemon's
    environment, and a session launched without it cannot hand it to the
    other instance its ``claunch -L other`` auto-starts (claunch-d55af).

    ``handoff`` is the transition: a named instance restarted by code from
    before ``SUCCESSOR_PORT_ENV`` hands its successor CLAUNCH_DAEMON_PORT,
    and the successor, now running this code, cannot tell that from a pin --
    so it keeps it through every later restart, and only the session side
    can drop it.
    """
    from claude_launcher import profile
    from claude_launcher.daemon import harness

    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    if origin == "handoff":
        monkeypatch.setenv(im.PORT_ENV, "45671")
    else:
        _manifest(home, "team", {"port": 45671})
        im.apply()
    assert os.environ[im.PORT_ENV] == "45671"
    profile.create("work")

    sdef = harness.normalize(
        harness.SessionDef(name="sx", profile="work", cwd=str(tmp_path))
    )
    _, env, _ = harness.build_command(sdef)

    assert env[paths.INSTANCE_ENV] == "team"
    assert im.PORT_ENV not in env

    # The session's `claunch -L other ...`: what cli.main does before the
    # command auto-starts the other instance with this environment.
    saved = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        os.environ[paths.INSTANCE_ENV] = "other"
        im.apply()
        assert im.PORT_ENV not in os.environ
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_a_session_does_not_carry_its_daemons_interpreter_settings(
    home, tmp_path, monkeypatch
):
    """``PYTHON_GIL=0`` is how a free-threading daemon was started, and a
    ``claunch`` from the ordinary tool venv refuses it during preinit --
    before any of our code runs, so the session cannot recover (claunch-t9xko:
    its CLI and its MCP server both died that way). The session's environment
    must not carry the daemon's setting.
    """
    from claude_launcher import profile
    from claude_launcher.daemon import harness

    monkeypatch.setenv("PYTHON_GIL", "0")
    profile.create("work")

    sdef = harness.normalize(
        harness.SessionDef(name="sx", profile="work", cwd=str(tmp_path))
    )
    _, env, _ = harness.build_command(sdef)

    assert "PYTHON_GIL" not in env
    assert im.INTERPRETER_ONLY_ENV == ("PYTHON_GIL",)


def test_engine_env_drops_the_daemons_interpreter_settings(home):
    """The engine runs gates and probes on a session's behalf, and one that
    inherits ``PYTHON_GIL=0`` never starts at all: the wait it backs polls a
    command that dies in preinit (claunch-t9xko: a landed-wait polled seven
    times without firing). Everything else in the environment is left as it
    was -- the engine's own variables still reach the command.
    """
    env = im.engine_env({"PYTHON_GIL": "0", "PATH": "/usr/bin"}, None)

    assert "PYTHON_GIL" not in env
    assert env["PATH"] == "/usr/bin"


def test_a_daemon_started_from_a_session_binds_its_manifests_port(
    home, tmp_path, monkeypatch
):
    """The port a session's shell lacks is still the one its own instance
    binds when that shell starts the daemon (``claunch daemon restart --all``
    typed in a session). The shell has the manifest applied, so ``apply()``
    skips it, and the daemon reads the port from the manifest instead
    (claunch-d55af).
    """
    from claude_launcher import profile
    from claude_launcher.daemon import __main__ as daemon_main
    from claude_launcher.daemon import harness

    _manifest(home, "team", {"port": 45671})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()
    profile.create("work")
    sdef = harness.normalize(
        harness.SessionDef(name="sx", profile="work", cwd=str(tmp_path))
    )
    _, env, _ = harness.build_command(sdef)
    assert im.PORT_ENV not in env

    seen = {}

    async def fake_serve(host, port, cfg, bound=None, plan=None):
        seen["port"] = port
        return 0

    monkeypatch.setattr(daemon_main, "_setup_logging", lambda foreground: None)
    monkeypatch.setattr(daemon_main, "_serve", fake_serve)
    saved = os.environ.copy()
    os.environ.clear()
    os.environ.update(env)
    try:
        assert daemon_main.main([]) == 0
        assert im.PORT_ENV not in os.environ
    finally:
        os.environ.clear()
        os.environ.update(saved)

    assert seen["port"] == 45671


def test_switching_instance_undoes_the_previous_manifest(home, tmp_path, monkeypatch):
    _manifest(home, "team", {"home": str(tmp_path / "t")})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()

    monkeypatch.setenv(paths.INSTANCE_ENV, "other")  # no manifest
    assert im.apply() is None
    assert config.launcher_home() == home
    assert config.sync_file() == home / ".claunch.yaml"
    assert im.APPLIED_ENV not in os.environ

    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()
    monkeypatch.delenv(paths.INSTANCE_ENV)  # back to the default instance
    im.apply()
    assert config.launcher_home() == home
    assert paths.daemon_dir() == home / "daemon"


def test_manifest_wins_over_a_preset_home(home, tmp_path, monkeypatch):
    # CLAUDE_LAUNCHER_HOME is set (the fixture does it, as a user with a
    # custom base home would); it is the base, and the manifest still applies.
    assert os.environ[config.LAUNCHER_HOME_ENV] == str(home)
    _manifest(home, "team", {"home": str(tmp_path / "t")})
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    im.apply()
    assert config.launcher_home() == tmp_path / "t"


def test_two_instances_on_one_home_are_refused(home, tmp_path, monkeypatch):
    shared = tmp_path / "same"
    _manifest(home, "a", {"home": str(shared)})
    _manifest(home, "b", {"home": str(shared)})
    monkeypatch.setenv(paths.INSTANCE_ENV, "b")
    with pytest.raises(im.InstanceManifestError, match="already the home of instance 'a'"):
        im.apply()
    assert config.launcher_home() == home


@pytest.mark.parametrize("doc, match", [
    ({"hmoe": "/x"}, "unknown key"),
    ({"home": "/x", "config": "/x.yaml"}, "'config' is no longer supported"),
    ({"home": "relative/dir"}, "absolute path"),
    ({"port": 0}, "1-65535"),
    ({"port": "8390"}, "1-65535"),
    (["home"], "expected a mapping"),
])
def test_bad_manifest_is_refused(home, monkeypatch, doc, match):
    _manifest(home, "team", doc)
    monkeypatch.setenv(paths.INSTANCE_ENV, "team")
    with pytest.raises(im.InstanceManifestError, match=match):
        im.apply()


def test_cli_refuses_to_run_on_a_bad_manifest(home, capsys):
    _manifest(home, "team", {"home": "relative"})
    assert cli.main(["-L", "team", "daemon", "instance", "ls"]) == 2
    assert "absolute path" in capsys.readouterr().err


def test_cli_create_show_ls_and_apply(home, tmp_path, capsys):
    (home / ".claunch.yaml").write_text(yaml.safe_dump({
        "version": 1,
        "profiles": {"work": {"env": {"A": "1"}}},
        "sync": {"url": "https://sync.example", "namespace": "me"},
    }), encoding="utf-8")
    team_home = tmp_path / "team-home"
    team_cfg = team_home / ".claunch.yaml"

    rc = cli.main(["daemon", "instance", "create", "team", "--home", str(team_home),
                   "--port", "8392", "--seed"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"config  {team_cfg}" in out
    manifest = yaml.safe_load((home / "daemons" / "team" / "instance.yaml").read_text())
    assert manifest == {"home": str(team_home), "port": 8392}
    seeded = yaml.safe_load(team_cfg.read_text(encoding="utf-8"))
    assert seeded["profiles"] == {"work": {"env": {"A": "1"}}}
    assert "sync" not in seeded
    assert team_home.is_dir()

    # A second create does not overwrite the manifest by accident.
    assert cli.main(["daemon", "instance", "create", "team"]) == 1
    capsys.readouterr()

    assert cli.main(["daemon", "instance", "ls"]) == 0
    assert f"team: home={team_home}" in capsys.readouterr().out

    # With -L, the command itself runs under the instance's home and config.
    assert cli.main(["-L", "team", "daemon", "instance", "show"]) == 0
    out = capsys.readouterr().out
    assert "instance 'team'" in out and "8392" in out
    assert config.launcher_home() == team_home
    assert config.sync_file() == team_cfg


def test_seed_needs_home_and_never_overwrites(home, tmp_path, capsys):
    assert cli.main(["daemon", "instance", "create", "x", "--seed"]) == 2
    assert "--seed needs --home" in capsys.readouterr().err
    x_home = tmp_path / "x-home"
    x_home.mkdir()
    target = x_home / ".claunch.yaml"
    target.write_text("version: 1\n", encoding="utf-8")
    assert cli.main(["daemon", "instance", "create", "x", "--home", str(x_home), "--seed"]) == 0
    assert "not seeded" in capsys.readouterr().out
    assert target.read_text(encoding="utf-8") == "version: 1\n"


def test_create_has_no_config_option(home, tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli.main(["daemon", "instance", "create", "x", "--config", str(tmp_path / "x.yaml")])
    assert not (home / "daemons" / "x" / "instance.yaml").exists()


def test_create_refuses_a_home_another_instance_owns(home, tmp_path, capsys):
    shared = tmp_path / "same"
    assert cli.main(["daemon", "instance", "create", "a", "--home", str(shared)]) == 0
    assert cli.main(["daemon", "instance", "create", "b", "--home", str(shared)]) == 2
    assert "already the home of instance 'a'" in capsys.readouterr().err
    assert not (home / "daemons" / "b" / "instance.yaml").exists()


def test_show_without_manifest(home, capsys):
    assert cli.main(["daemon", "instance", "show", "solo"]) == 0
    assert "has no manifest" in capsys.readouterr().out


def test_restart_all_applies_each_instance_and_restores_env(home, tmp_path, monkeypatch):
    (home / "daemon").mkdir()
    _manifest(home, "team", {"home": str(tmp_path / "t"), "port": 8393})
    (home / "daemons" / "plain").mkdir(parents=True)
    seen = []

    def fake_connect():
        seen.append((paths.instance(), str(config.launcher_home()),
                     os.environ.get("CLAUNCH_DAEMON_PORT")))
        return None  # "not running": nothing is stopped or started

    monkeypatch.setattr(cli_sessions.daemon_client, "connect", fake_connect)
    before = {v: os.environ.get(v) for v in (paths.INSTANCE_ENV, *im.ENV_VARS)}

    assert cli_sessions._restart_all_instances() == 0

    assert seen == [
        ("", str(home), None),
        ("plain", str(home), None),
        ("team", str(tmp_path / "t"), "8393"),
    ]
    assert {v: os.environ.get(v) for v in before} == before


def test_real_daemon_process_runs_under_its_manifest(home, tmp_path):
    """A daemon started as ``--name team`` (no CLI in front of it) binds the
    manifest's port, keeps its state under the base home, and serves the
    profiles of the manifest's home -- not the base home's."""
    import json
    import socket
    import subprocess
    import sys
    import time

    import claude_launcher
    from claude_launcher.daemon_client import DaemonClient

    team_home = tmp_path / "team-home"
    (team_home / "profiles" / "teamonly").mkdir(parents=True)
    (home / "profiles" / "baseonly").mkdir(parents=True)
    (team_home / ".claunch.yaml").write_text("version: 1\n", encoding="utf-8")

    env = os.environ.copy()
    for var in (paths.INSTANCE_ENV, *im.ENV_VARS):
        if var != config.LAUNCHER_HOME_ENV:
            env.pop(var, None)
    src = str(Path(claude_launcher.__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    log_path = tmp_path / "daemon.out"
    inst_dir = home / "daemons" / "team"

    def start():
        # The port is probed free and released before the daemon binds it, so
        # another process can take it in between (claunch-nh42j). The daemon
        # then exits 1 with "cannot bind" -- in its own daemon.log, not on
        # stderr -- and the caller retries on a fresh port.
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        _manifest(home, "team", {"home": str(team_home), "port": port})
        with open(log_path, "wb") as log:
            return port, subprocess.Popen(
                [sys.executable, "-m", "claude_launcher.daemon", "--name", "team"],
                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )

    def died_report():
        parts = [log_path.read_text(errors="replace")]
        inst_log = inst_dir / "daemon.log"
        if inst_log.is_file():
            parts.append(inst_log.read_text(errors="replace"))
        return "\n".join(parts)

    port, proc = start()
    for _ in range(4):
        deadline = time.monotonic() + 30
        while proc.poll() is None and not (inst_dir / "daemon.json").is_file():
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if proc.poll() is None or "cannot bind" not in died_report():
            break
        port, proc = start()
    try:
        deadline = time.monotonic() + 30
        while not (inst_dir / "daemon.json").is_file():
            assert proc.poll() is None, died_report()
            assert time.monotonic() < deadline, "daemon did not come up"
            time.sleep(0.05)
        doc = json.loads((inst_dir / "daemon.json").read_text(encoding="utf-8"))
        assert doc["port"] == port
        assert not (team_home / "daemons").exists()
        token = (inst_dir / "token").read_text(encoding="utf-8").strip()
        client = DaemonClient(f"http://127.0.0.1:{port}", token)
        body = client.get("/api/profiles")
        names = set(body["profiles"])
        assert "teamonly" in names and "baseonly" not in names
        client.post("/api/daemon/shutdown", timeout=5.0)
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)



# -- the config file goes with the home (claunch-edy0w) ----------------------
def _team(base, tmp_path):
    team_home = tmp_path / "team-home"
    team_home.mkdir()
    (team_home / ".claunch.yaml").write_text(
        yaml.safe_dump({"version": 1, "profiles": {"teamonly": {}}}), encoding="utf-8")
    _manifest(base, "team", {"home": str(team_home)})
    return team_home


def test_each_instance_reads_the_config_file_in_its_own_home(home, tmp_path, capsys):
    team_home = _team(home, tmp_path)
    # The default instance, next to a named one with its own home.
    assert cli.main(["list"]) == 0
    assert not (home / "profiles" / "teamonly").exists()
    # The named instance through its manifest.
    assert cli.main(["-L", "team", "list"]) == 0
    assert (team_home / "profiles" / "teamonly").is_dir()
    assert "teamonly" in capsys.readouterr().out


def test_the_old_config_variable_cannot_pair_a_config_with_another_home(
    home, tmp_path, monkeypatch, capsys
):
    """The delayed-sweep runner of 2026-10-18 ran the default instance's home
    with kimyori's config file. The variable that made that possible is
    ignored now: the default home reads its own config file."""
    team_home = _team(home, tmp_path)
    before = (team_home / ".claunch.yaml").read_bytes()
    monkeypatch.setenv("CLAUDE_LAUNCHER_SYNC_FILE", str(team_home / ".claunch.yaml"))
    assert cli.main(["list"]) == 0
    assert not (home / "profiles" / "teamonly").exists()
    assert (team_home / ".claunch.yaml").read_bytes() == before


def test_cli_and_daemon_refuse_a_manifest_that_still_names_a_config(home, tmp_path, capsys):
    from claude_launcher.daemon import __main__ as daemon_main

    _manifest(home, "team", {"home": str(tmp_path / "t"), "config": str(tmp_path / "t.yaml")})
    assert cli.main(["-L", "team", "list"]) == 2
    err = capsys.readouterr().err
    assert "'config' is no longer supported" in err and ".claunch.yaml" in err
    assert daemon_main.main(["--name", "team"]) == 2
    assert not (home / "daemons" / "team" / "daemon.json").exists()
