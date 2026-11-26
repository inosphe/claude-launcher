"""The Dolt git backup path, rehearsed against the real bd (claunch-v9bpb).

**Why this file exists.** A backup nobody has restored is not a backup. This
rehearses the whole path in the repo's own isolated home -- register a remote,
write, push, destroy the board, restore, compare the four axes -- and it exists
because five hand-assembled shell rehearsals failed for five different
scaffolding reasons. The scaffolding WAS the variable; the fixture here already
runs a private bd shared server, so the measurement is of bd and not of the
harness.

The three obstacles an earlier hand-built rehearsal observed are re-measured
here one at a time, so each is attributed either to bd or to that scaffold:

1. deleting a shared-server board's ``.beads`` does not delete its data
   (it lives in the server's data root);
2. dropping the database alone leaves a ``git-remote-cache`` that blocks the
   clone;
3. removing the data directory lets the clone finish, then reports a
   post-clone schema-skew warning and an empty read.

Nothing here touches a real board: every remote is a ``file://`` bare repo in
``tmp_path``.
"""
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from _dolt_reaper import ServerReaper, kill_servers, server_pids

from claude_launcher import beads_service


def _rmtree(path: Path) -> None:
    """``shutil.rmtree`` that also removes read-only files.

    The rig holds a bare git remote, and git writes its object files
    read-only. On Windows ``os.unlink`` refuses a read-only file with
    WinError 5, so a plain ``rmtree`` of the rig fails on the first object
    (measured: sweep e68b502d, every ``backup_rig`` setup). Clearing the
    read-only bit and retrying is what removing the file needs there; on
    POSIX the bit does not stop an unlink and the handler never runs.
    """
    import shutil
    import stat

    def clear_and_retry(func, name, exc):
        if not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=clear_and_retry)


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


#: Hereditary variables that would point a run at the REAL machine. Each is
#: removed rather than blanked: an empty ``BEADS_DIR`` is not the same as no
#: ``BEADS_DIR`` (bd treats "" as a path), and ``GIT_DIR`` set at all changes
#: what git considers the repository. The list is the incident's list
#: (claunch-v9bpb INCIDENT comment): a fixture that isolated only HOME wrote
#: to the machine-wide gitconfig, because ``git config --global`` follows
#: ``GIT_CONFIG_GLOBAL`` and not ``HOME``.
HEREDITARY = (
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "BEADS_DIR",
    "CLAUNCH_LAUNCHER_HOME",
    "CLAUNCH_SESSION",
    "CLAUNCH_LAUNCHER",
)


def _env(home: Path, port: int) -> dict:
    """The env for a run, with every machine-reaching variable redirected.

    ``GIT_CONFIG_GLOBAL``/``GIT_CONFIG_SYSTEM`` point INTO the throwaway home
    and ``GIT_CONFIG_NOSYSTEM=1`` stops git reading the system file at all --
    belt and braces, because either one alone would still let a ``git config
    --global`` reach something outside the test.
    """
    cfg = home / "gitconfig"
    if not cfg.exists():
        # dolt pushes a git remote through a cache under
        # ``.dolt/git-remote-cache/<64 hex>/repo.git/refs/dolt/blobstore/...``,
        # 176 characters below the server directory. Past Windows' 260-character
        # limit git fails with "Filename too long"; core.longpaths lifts that
        # (measured with git 2.48.1.windows.1: a 263-character ref lock then
        # works, a 278-character one still fails with "couldn't set", cause
        # unknown). backup_rig keeps the prefix short as well.
        cfg.write_text("[core]\n\tlongpaths = true\n" if os.name == "nt" else "")
    return {
        "HOME": str(home),
        # Windows resolves ``~`` from USERPROFILE, not HOME: without this bd
        # reads the machine's ~/.beads/shared-server (its real server on 3308).
        "USERPROFILE": str(home),
        "BEADS_SHARED_SERVER_DIR": str(home / ".beads" / "shared-server"),
        "BEADS_DOLT_PORT": str(port),
        "BD_NON_INTERACTIVE": "1",
        "GIT_CONFIG_GLOBAL": str(cfg),
        "GIT_CONFIG_SYSTEM": str(home / "gitconfig-system"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _leaked_keys(env: dict) -> tuple:
    """Names of hereditary vars whose MACHINE value survives into the child.

    Returns names rather than the values so a failing assertion can be read
    without printing credentials.
    """
    child = _child_env(env)
    leaked = []
    for key in HEREDITARY:
        parent = os.environ.get(key)
        if parent is not None and child.get(key) == parent:
            leaked.append(key)
    return tuple(leaked)


def _child_env(env: dict) -> dict:
    """``os.environ`` minus the hereditary set, plus ``env``."""
    import os
    base = {k: v for k, v in os.environ.items() if k not in HEREDITARY}
    return {**base, **env}


def _run(argv, cwd, env, timeout=300):
    # bd and dolt write UTF-8; the locale codec (cp949 on a Korean Windows)
    # fails in the reader thread and leaves stdout as None.
    p = subprocess.run(argv, cwd=cwd, env=_child_env(env),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def _url(path: Path) -> str:
    """A ``file://`` URL dolt can parse on every OS.

    ``f"file://{path}"`` is ``file://C:\t\...`` on Windows, which dolt reads
    as host ``C`` and port ``\t\...`` and refuses ("invalid port").
    """
    return Path(path).as_uri()


def _axes(export_jsonl: Path) -> dict:
    rows = [json.loads(line) for line in
            export_jsonl.read_text().splitlines() if line.strip()]
    tomb = {r["id"] for r in rows
            if (r.get("status") or "").lower() == "tombstone"}
    edges = sum(1 for r in rows if r["id"] not in tomb
                for d in (r.get("dependencies") or [])
                if d.get("issue_id") not in tomb
                and d.get("depends_on_id") not in tomb)
    return {"issues": len(rows),
            "comments": sum(len(r.get("comments") or []) for r in rows),
            "edges": edges, "tombstones": len(tomb)}


def _stop_server(rig) -> None:
    """Stop the rig's server and wait for it, so its files can be copied.

    ``bd dolt stop`` first (a clean shutdown, and the only stop that also
    works on Windows, where an open file cannot be replaced); then SIGKILL
    whatever is still listed for this config, which is the reaper's own
    rule (claunch-7qowo).
    """
    _run(rig["db"] + ["dolt", "stop"], rig["root"], rig["env"], timeout=60)
    shared = rig["home"] / ".beads" / "shared-server"
    kill_servers(shared)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(
            _alive(pid) for pid in server_pids(shared)):
        time.sleep(0.05)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        # A zombie still answers signal 0 but holds no files.
        return stat.read_text().split()[2] != "Z"
    except (OSError, IndexError):
        return True


#: The files of a built rig that name where it was built, or its port.
#: Measured (claunch-pfqla): after ``_backup_rig_body`` and a stop, a byte
#: search of the whole rig finds the build directory only in the board's git
#: config (the ``origin`` url) and the server config (``cfg_dir``), and the
#: port only in the server config, ``metadata.json`` and the server log.
#: The git-remote cache, which also holds a path, appears only after a push,
#: and every push is a test's, after the relocation.
_LOCATED = ("board/.git/config",
            "home/.beads/shared-server/dolt-server-config.yaml")
_METADATA = "board/.beads/metadata.json"


def _build_rig(staging: Path) -> None:
    """Build the rig in ``staging``, stopped, and record where and on which
    port it was built (``rig.json``) so a copy can be moved."""
    home = staging / "home"
    shared = home / ".beads" / "shared-server"
    shared.mkdir(parents=True)
    # Before anything can start a server (claunch-7qowo).
    reaper = ServerReaper(shared).start()
    try:
        rig = next(_backup_rig_body(staging, home))
        _stop_server(rig)
    finally:
        reaper.close()
    (staging / "rig.json").write_text(
        json.dumps({"root": str(staging), "port": rig["port"]}),
        encoding="utf-8")


def _relocate(tree: Path, built: dict, root: Path, port: int) -> None:
    """Rewrite a copied rig at ``tree`` so it names ``root`` and ``port``.

    Then assert that no file under ``tree`` still names the build
    directory: a path this list missed would point a test's bd at another
    worker's rig, and this check is what says the list is complete."""
    olds = {built["root"], Path(built["root"]).as_posix()}
    for rel in _LOCATED:
        path = tree / rel
        text = path.read_text(encoding="utf-8")
        for old in olds:
            text = text.replace(old, str(root))
        text = text.replace(f"port: {built['port']}\n", f"port: {port}\n")
        path.write_text(text, encoding="utf-8")
    meta = tree / _METADATA
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["dolt_server_port"] = port
    meta.write_text(json.dumps(data, indent=2), encoding="utf-8")
    (tree / "rig.json").unlink()
    needles = [old.encode() for old in olds]
    stale = [str(f.relative_to(tree)) for f in tree.rglob("*")
             if f.is_file() and not f.name.endswith(".log")
             and any(n in f.read_bytes() for n in needles)]
    assert not stale, f"files still naming the build directory: {stale}"


@pytest.fixture(scope="module")
def _rig_template(tmp_path_factory):
    """The run's rig, moved into this worker's directory, plus a pristine
    copy of it.

    Measured (claunch-pfqla, on /dev/shm): building the rig is ~17 s of CPU,
    ``bd init`` 14 s of it, while restoring a copy and restarting the
    server is ~1.5 s. A live server cannot be shared instead: the tests drop
    its database, delete its data directory and re-init over it, so every
    test needs a board nobody else has touched.

    **Built once per run** (claunch-pfqla). A module-scoped fixture runs once
    per xdist worker the module's tests land on, and the sweep's ``-n 8``
    spreads this module's ten rig tests over up to eight workers, each of
    which built its own rig. The rig is now built once, with the lock
    ``tests/_bd_template.py`` uses for the board template (``_obtain``),
    and each worker copies it and rewrites the build directory and port in
    the files that hold them (``_LOCATED``, ``_METADATA``). Each worker's
    copy keeps a port of its own, so the workers' servers do not collide.

    Each test's restore is then at the SAME absolute path as this worker's
    pristine copy names, which keeps every path bd writes during a test
    valid.
    """
    import shutil
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    if shutil.which("git") is None:
        pytest.skip("git is not installed here")

    # ``<basetemp>/d<N>`` instead of ``tmp_path`` (``<basetemp>/<test name
    # truncated to 30>0``): dolt's git-remote cache adds 176 characters below
    # the server directory, and with a gate basetemp
    # (``C:/t/<session>c<MMDDHHMMSS>/popen-gwN``) the test-name segment pushed
    # the ref lock to 278 characters on Windows, where git refuses it.
    # On ``/dev/shm`` where ``tests/_bd_template.py`` puts boards
    # (claunch-jkpmf); off Linux these are the two ``mktemp`` as before.
    from _bd_template import _obtain, board_dir, board_root, release
    shared_root = board_root(tmp_path_factory) / "dolt-rig"
    shared_root.mkdir(exist_ok=True)
    try:
        built_dir = _obtain(shared_root, build=_build_rig)
    except (RuntimeError, TimeoutError) as exc:
        pytest.fail(f"the shared dolt rig failed to build: {exc}")
    built = json.loads((built_dir / "rig.json").read_text(encoding="utf-8"))

    tmp_path = board_dir(tmp_path_factory, "d")
    pristine = board_dir(tmp_path_factory, "p")
    port = _free_port()
    _rmtree(pristine)
    shutil.copytree(built_dir, pristine, symlinks=True)
    _relocate(pristine, built, tmp_path, port)

    home = tmp_path / "home"
    shared = home / ".beads" / "shared-server"
    shared.mkdir(parents=True, exist_ok=True)
    # Before anything can start a server: the reaper kills it at teardown,
    # when this fixture fails before its yield, and when pytest itself is
    # killed and no teardown runs at all (claunch-7qowo). It covers every
    # server the per-test restores start, since they run on the same config.
    reaper = ServerReaper(shared).start()
    root = tmp_path / "board"
    db = ["bd", "--db", str(root / ".beads" / "beads.db")]
    rig = {"home": home, "env": _env(home, port), "port": port,
           "remote": tmp_path / "remote.git", "root": root, "db": db}
    try:
        yield tmp_path, pristine, rig
    finally:
        reaper.close()
        release(tmp_path)
        release(pristine)


@pytest.fixture
def backup_rig(_rig_template):
    """An isolated home, a bare git remote, and a board with a known shape.

    Each test gets the module's board restored from the pristine copy --
    home, server data root, remote and board alike -- with its server
    started, and the server is stopped again when the test ends.
    """
    import shutil
    work, pristine, rig = _rig_template
    kill_servers(rig["home"] / ".beads" / "shared-server")
    _rmtree(work)
    shutil.copytree(pristine, work, symlinks=True)
    # A clean stop removes ``dolt-server.port``, and ``bd dolt start`` then
    # ignores ``BEADS_DOLT_PORT`` and the board's metadata and takes 3308 --
    # the machine's own server's port (measured: "port 3308 is busy").
    # Name the rig's port where start reads it, and check it took.
    port_file = rig["home"] / ".beads" / "shared-server" / "dolt-server.port"
    port_file.write_text(str(rig["port"]))
    rc, out, err = _run(rig["db"] + ["dolt", "start"], rig["root"], rig["env"])
    assert rc == 0, (out, err)
    assert port_file.read_text().strip() == str(rig["port"]), (out, err)
    try:
        yield {**rig, "env": dict(rig["env"]), "db": list(rig["db"])}
    finally:
        _stop_server(rig)


def _backup_rig_body(tmp_path, home):
    port = _free_port()
    env = _env(home, port)

    # A bare remote WITH a branch: measured, Dolt refuses to push to a git
    # remote that has no branches yet.
    seed = tmp_path / "seed"
    seed.mkdir()
    _run(["git", "init", "-q"], seed, env)
    (seed / "s.txt").write_text("s\n")
    _run(["git", "add", "-A"], seed, env)
    _run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm",
          "seed"], seed, env)
    remote = tmp_path / "remote.git"
    _run(["git", "init", "-q", "--bare", str(remote)], tmp_path, env)
    _run(["git", "push", "-q", str(remote), "HEAD:refs/heads/main"], seed, env)

    root = tmp_path / "board"
    root.mkdir()
    _run(["git", "init", "-q"], root, env)
    _run(["git", "remote", "add", "origin", str(remote)], root, env)
    (root / ".beads" / "hooks").mkdir(parents=True)
    rc, out, err = _run(
        ["bd", "--db", str(root / ".beads" / "beads.db"), "init",
         "--non-interactive", "--shared-server", "--server-port", str(port),
         "--prefix", "rb", "--skip-agents", "--skip-hooks", "--stealth"],
        root, env)
    assert rc == 0, (out, err)

    db = ["bd", "--db", str(root / ".beads" / "beads.db")]
    a = json.loads(_run(db + ["create", "--title", "alpha", "-t", "task",
                              "-p", "2", "--json"], root, env)[1])["id"]
    b = json.loads(_run(db + ["create", "--title", "beta", "-t", "task",
                              "-p", "2", "--json"], root, env)[1])["id"]
    _run(db + ["comments", "add", a, "a comment"], root, env)
    _run(db + ["dep", "add", b, a], root, env)

    yield {"home": home, "env": env, "port": port, "remote": remote,
           "root": root, "db": db}


def _export(rig, name):
    path = rig["root"].parent / name
    rc, out, err = _run(rig["db"] + ["export", "--all"], rig["root"],
                        rig["env"])
    assert rc == 0, err
    path.write_text(out)
    return _axes(path)


def test_register_write_push_carries_the_four_axes(backup_rig):
    """Obstacle-free half: register, write, push, and read it back remotely."""
    rig = backup_rig
    before = _export(rig, "before.jsonl")
    assert before == {"issues": 2, "comments": 1, "edges": 1, "tombstones": 0}

    # dolt.auto-commit defaults to on, so no explicit commit is needed --
    # but assert it rather than assume, because push only sends commits.
    rc, out, _ = _run(rig["db"] + ["config", "get", "dolt.auto-commit"],
                      rig["root"], rig["env"])
    assert "on" in out, out

    rc, out, err = _run(rig["db"] + ["dolt", "remote", "add", "origin",
                                     _url(rig['remote'])],
                        rig["root"], rig["env"])
    assert rc == 0, err
    rc, out, err = _run(rig["db"] + ["dolt", "push", "--no-adopt",
                                     "--remote", "origin"],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)

    refs = _run(["git", "-C", str(rig["remote"]), "for-each-ref",
                 "--format=%(refname)"], rig["root"], rig["env"])[1]
    assert "refs/dolt/data" in refs, refs


def test_obstacle_1_board_dot_beads_deletion_does_not_delete_the_data(backup_rig):
    """OBSERVATION 1, re-measured: the data lives in the server's data root.

    Deleting ``.beads`` and re-initialising therefore occupies the same
    database NAME and blocks a clone. Attribution: bd's storage model, not a
    scaffold artifact -- the assertion is on the name collision.
    """
    rig = backup_rig
    _run(rig["db"] + ["dolt", "remote", "add", "origin",
                      _url(rig['remote'])], rig["root"], rig["env"])
    _run(rig["db"] + ["dolt", "push", "--no-adopt", "--remote", "origin"],
         rig["root"], rig["env"])

    data_root = (rig["home"] / ".beads" / "shared-server" / "dolt")
    assert (data_root / "rb").exists(), "the database is not in the board dir"

    import shutil
    shutil.rmtree(rig["root"] / ".beads")
    (rig["root"] / ".beads" / "hooks").mkdir(parents=True)
    _run(rig["db"] + ["init", "--non-interactive", "--shared-server",
                      "--server-port", str(rig["port"]), "--prefix", "rb",
                      "--skip-agents", "--skip-hooks", "--stealth"],
         rig["root"], rig["env"])
    rc, out, err = _run(rig["db"] + ["bootstrap"], rig["root"], rig["env"])
    assert rc != 0 or "exists" in (out + err).lower(), (
        "if re-init then bootstrap works, obstacle 1 does not reproduce")


def test_obstacle_2_dropping_the_database_alone_leaves_a_stale_cache(backup_rig):
    """OBSERVATION 2, re-measured in the fixture.

    ``DROP DATABASE`` removes the store but not the ``git-remote-cache`` the
    server keeps beside it, and the clone then fails naming a cache path.
    """
    rig = backup_rig
    _run(rig["db"] + ["dolt", "remote", "add", "origin",
                      _url(rig['remote'])], rig["root"], rig["env"])
    _run(rig["db"] + ["dolt", "push", "--no-adopt", "--remote", "origin"],
         rig["root"], rig["env"])

    data_root = rig["home"] / ".beads" / "shared-server" / "dolt"
    cache = data_root / "rb" / ".dolt" / "git-remote-cache"
    assert cache.exists(), (
        "no cache to stale: if bd keeps none, obstacle 2 is a scaffold "
        "artifact and this test says so")

    _run(rig["db"] + ["sql", "DROP DATABASE IF EXISTS rb"],
         rig["root"], rig["env"])
    rc, out, err = _run(rig["db"] + ["bootstrap"], rig["root"], rig["env"])
    blob = (out + err)
    # Either bd handles it (obstacle not real) or it names the cache.
    assert rc == 0 or "git-remote-cache" in blob, (
        f"neither clean nor the measured failure: {blob[:400]}")


@pytest.mark.xfail(
    strict=False,
    reason=(
        "DELIBERATELY RED, not a defect in this branch: it measures whether "
        "bd's own post-clone bootstrap can open a restored store, and the "
        "measurement says it cannot. The working restore path (dolt CLI clone "
        "placed in <shared>/dolt/<db>) is pinned green by "
        "test_obstacle_3_answer_cli_clone_lands_where_the_server_expects. "
        "Restore implementation is HELD pending the user's decision -- see "
        "claunch-v9bpb comment 9, 'Restore procedure (awaiting the user's "
        "decision)' and comment 8 '(나)(가)(라) results'. strict=False on "
        "purpose: if bd is fixed upstream this test goes green and that is "
        "news, not a broken branch."))
def test_obstacle_3_clearing_the_data_root_clones_but_reads_empty(backup_rig):
    """OBSERVATION 3, re-measured in the fixture -- the one that decides.

    A hand-built rehearsal saw the clone complete, a post-clone schema-skew
    warning, and then an empty read. This test says which of those survives
    when the harness is the repo's own fixture, and it asserts on the OUTCOME
    (does the restored board carry the rows?) rather than on the wording.
    """
    rig = backup_rig
    before = _export(rig, "before.jsonl")
    _run(rig["db"] + ["dolt", "remote", "add", "origin",
                      _url(rig['remote'])], rig["root"], rig["env"])
    rc, out, err = _run(rig["db"] + ["dolt", "push", "--no-adopt",
                                     "--remote", "origin"],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)

    import shutil
    data_root = rig["home"] / ".beads" / "shared-server" / "dolt"
    shutil.rmtree(data_root / "rb", ignore_errors=True)
    shutil.rmtree(rig["root"] / ".beads", ignore_errors=True)
    (rig["root"] / ".beads" / "hooks").mkdir(parents=True)

    rc, out, err = _run(rig["db"] + ["bootstrap"], rig["root"], rig["env"])
    after = _export(rig, "after.jsonl")

    # The completion condition: the four axes must match after a restore.
    assert after == before, (
        f"restore did not carry the board. bootstrap rc={rc}\n"
        f"bootstrap said: {(out + err)[:600]}\nbefore={before} after={after}")


def test_the_fixture_never_reaches_the_machines_gitconfig(backup_rig, monkeypatch,
                                                          tmp_path):
    """The incident pin (claunch-v9bpb).

    A fixture that isolated only HOME wrote ``[user] name=t email=t@t`` into
    the machine-wide gitconfig, because ``git config --global`` follows
    ``GIT_CONFIG_GLOBAL`` and not ``HOME``.

    **What this must assert, and why the obvious version failed.** My first
    two drafts hashed the real file across a fixture run and stayed GREEN with
    the leak reintroduced. The reason is not mysterious once the layers are
    read: ``_env()`` already puts a temp ``GIT_CONFIG_GLOBAL`` into the dict it
    returns, so ``{**inherited, **env}`` lets ``env`` win and the real path
    never reaches git. The leak lived in ``_child_env`` -- the INHERITING
    layer -- and a file-hash test driven through ``_env()`` cannot see it.

    So the assertion is on the merge itself: the dict that will be handed to
    ``subprocess`` must not carry the machine's value for any hereditary key.
    That is the layer where the incident happened, and it is what a future
    fixture changes.

    **The inherited environment is set by the test itself (claunch-g3ht8).**
    This pin used to read the session's own ``GIT_CONFIG_GLOBAL`` and assert
    it was there. Every claunch session inherits one, so session-run sweeps
    passed, but the leader's queue sweep runs without it and failed at that
    first assert -- the pin measured who launched it, not the fixture.

    Planting ``GIT_CONFIG_GLOBAL`` instead does not work either (review of
    ee9355b29): ``_env()`` sets that same key, and ``{**base, **env}`` lets
    ``env`` win, so a planted value can never reach the handed dict and the
    assertions on it cannot fail. The mutation only died in a session because
    other hereditary keys (``CLAUNCH_SESSION`` ...) happened to be inherited.

    So the test first clears every hereditary key -- the starting state is
    the same whoever launches it -- and then plants keys ``_env()`` does NOT
    set (``GIT_DIR``, ``BEADS_DIR``), as paths under ``tmp_path`` that are
    never created or written (the no-real-write rule below still holds).
    ``_child_env`` reads ``os.environ`` at call time, so those are exactly
    what an inheriting layer would leak, and nothing in ``env`` masks them.
    """
    for key in HEREDITARY:
        monkeypatch.delenv(key, raising=False)
    planted = {
        "GIT_DIR": str(tmp_path / "machine-git-dir-never-created"),
        "BEADS_DIR": str(tmp_path / "machine-beads-dir-never-created"),
    }
    for key, value in planted.items():
        assert key not in backup_rig["env"], (
            f"{key} is set by _env(), so a planted value would be masked")
        monkeypatch.setenv(key, value)

    # The exact composition subprocess will receive.
    handed = _child_env(backup_rig["env"])
    leaked = [key for key in HEREDITARY
              if os.environ.get(key) is not None
              and handed.get(key) == os.environ.get(key)]
    # `not leaked` rather than `leaked == ()`: the comprehension builds a
    # LIST, and an empty list is not an empty tuple. My first version compared
    # them and failed on a clean fixture while listing nothing -- a test that
    # reds for its own typing is worse than no test.
    assert not leaked, (
        "the child env carries the machine's value for: " + ", ".join(leaked))

    # The planted keys must be GONE from the child, not merely different:
    # `env` does not set them, so anything present came through inheritance.
    for key in planted:
        assert key not in handed, (
            f"the child env still carries the inherited {key}")

    # Deliberately NOT proved by writing: a "control" that writes the real
    # gitconfig is how this incident happened twice. The rule that came out of
    # it (claunch-v9bpb INCIDENT) is that no run -- control included -- may
    # have a real-home path as a write target. The merge assertion above is
    # therefore the whole pin: it is on the layer that leaked, and it needs no
    # write anywhere.


def test_a_hereditary_path_does_not_survive_into_the_child_env(backup_rig):
    """``BEADS_DIR`` and friends must be GONE, not blanked.

    An empty ``BEADS_DIR`` is a path to bd, and ``GIT_DIR`` set at all changes
    which repository git sees -- so the fixture removes them rather than
    setting them to "".
    """
    # Deliberately NOT "env = _child_env(...)" here: a failing assertion in
    # this frame would make pytest render that dict, and it holds credentials.
    # Every value below is a scalar.
    leaked = _leaked_keys(backup_rig["env"])
    assert leaked == (), (
        "hereditary variables carried into the child env: "
        + ", ".join(leaked))
    assert _child_env(backup_rig["env"]).get("GIT_CONFIG_NOSYSTEM") == "1"
    assert _child_env(backup_rig["env"]).get("HOME") != os.environ.get("HOME")


def _dolt(*args, cwd, env, timeout=300):
    """Run the dolt CLI (not bd) under the fixture's isolated env."""
    return _run(["dolt", *args], cwd, env, timeout=timeout)


def test_obstacle_3_answer_the_dolt_cli_reads_the_SAME_ref_fine(backup_rig):
    """(나): which LAYER fails -- bd, or dolt, or the data?

    This is the cheapest axis that separates them: clone the same
    ``refs/dolt/data`` with the dolt CLI, no bd involved, and read it. If the
    data is whole here, the corruption is in bd's post-clone store init and a
    wrapper can route around it. If it is broken here too, the fault is in
    what Dolt wrote and no ordering saves it.
    """
    rig = backup_rig
    before = _export(rig, "before.jsonl")
    _run(rig["db"] + ["dolt", "remote", "add", "origin",
                      _url(rig['remote'])], rig["root"], rig["env"])
    rc, out, err = _run(rig["db"] + ["dolt", "push", "--no-adopt",
                                     "--remote", "origin"],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)

    clone_dir = rig["root"].parent / "dolt-clone"
    rc, out, err = _dolt("clone", _url(rig['remote']),
                         str(clone_dir), cwd=rig["root"], env=rig["env"])
    assert rc == 0, (out, err)

    rc, out, err = _dolt("sql", "-q", "SELECT COUNT(*) AS n FROM issues",
                         cwd=clone_dir, env=rig["env"])
    assert rc == 0, (out, err)
    assert str(before["issues"]) in out, (
        f"the dolt CLI clone does not carry the rows that were pushed; "
        f"before={before}, sql said {out!r}")

    # The schema bookkeeping is what bd's post-clone init complained about, so
    # read it here: rows present and readable means the DATA is fine.
    rc, out, err = _dolt("sql", "-q", "SELECT version FROM schema_migrations",
                         cwd=clone_dir, env=rig["env"])
    assert rc == 0, (out, err)
    assert "1" in out, out


def test_obstacle_3_answer_cli_clone_lands_where_the_server_expects(backup_rig):
    """(가): can a dolt-CLI clone BE the restored board?

    (나) showed the CLI reads the pushed ref fine while bd's own post-clone
    init does not. So the wrapper's route would be: clone with the CLI into
    the server's data directory, then let bd open it. This test asks whether
    that placement is enough -- i.e. whether bd then reads the rows without
    running its broken store init.

    It asserts on the OUTCOME (the four axes), not on which command was used.
    """
    rig = backup_rig
    before = _export(rig, "before.jsonl")
    _run(rig["db"] + ["dolt", "remote", "add", "origin",
                      _url(rig['remote'])], rig["root"], rig["env"])
    rc, out, err = _run(rig["db"] + ["dolt", "push", "--no-adopt",
                                     "--remote", "origin"],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)

    data_root = rig["home"] / ".beads" / "shared-server" / "dolt"
    server_db = data_root / "rb"
    assert server_db.exists(), "the server's data dir is not where expected"

    import shutil
    shutil.rmtree(server_db, ignore_errors=True)
    rc, out, err = _dolt("clone", _url(rig['remote']), str(server_db),
                         cwd=rig["root"], env=rig["env"])
    assert rc == 0, (out, err)

    after = _export(rig, "after.jsonl")
    assert after == before, (
        f"a CLI clone placed in the server's data dir did not give bd a "
        f"readable board: before={before} after={after}\n"
        f"export said: {after}")


@pytest.mark.xfail(
    strict=False,
    reason=(
        "DELIBERATELY RED, not a defect in this branch: (라) asks whether bd "
        "backup/restore is the alternative to offer the user, and it is not "
        "-- restore succeeds and leaves a store bd cannot open "
        "('schema_migrations ... no root value found'). The route that "
        "works is the dolt CLI clone. Restore implementation is HELD pending "
        "the user's decision -- claunch-v9bpb comment 9, and comment 8 for "
        "the measurement. strict=False: an upstream bd fix should turn this "
        "green, which is news and not a broken branch."))
def test_obstacle_3_answer_bd_backup_round_trips_the_four_axes(backup_rig):
    """(라): does bd's OWN backup/restore path carry the board?

    Compared with the push/clone route because it is the alternative to offer
    the user: ``bd backup`` is Dolt-native and separate from git push, so it
    may not share the post-clone store-init defect (나)/(가) isolated.

    The restore target needs an initialised database -- bd says so itself
    ("To initialize and restore in one step, use: bd init && bd backup
    restore") -- so this drops the server's store, keeps ``.beads`` (whose
    metadata names the database), and restores.
    """
    rig = backup_rig
    before = _export(rig, "before.jsonl")

    backup_dir = rig["root"].parent / "backupdir"
    rc, out, err = _run(rig["db"] + ["backup", "init", str(backup_dir)],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)
    rc, out, err = _run(rig["db"] + ["backup", "sync"], rig["root"], rig["env"])
    assert rc == 0, (out, err)

    data_root = rig["home"] / ".beads" / "shared-server" / "dolt"
    import shutil
    shutil.rmtree(data_root / "rb", ignore_errors=True)

    rc, out, err = _run(rig["db"] + ["backup", "restore", str(backup_dir),
                                     "--force"], rig["root"], rig["env"])
    after = _export(rig, "after.jsonl")
    assert after == before, (
        f"bd backup/restore did not carry the board (rc={rc}).\n"
        f"restore said: {(out + err)[:500]}\nbefore={before} after={after}")


# --------------------------------------------------------------------------- #
# the runbook a person follows (claunch-v9bpb.1) is the procedure measured here
# --------------------------------------------------------------------------- #
RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "beads-board-restore.md"


def _runbook() -> str:
    assert RUNBOOK.exists(), f"the restore runbook is missing: {RUNBOOK}"
    return RUNBOOK.read_text(encoding="utf-8")


def _runbook_shell() -> list:
    import re
    return re.findall(r"```sh\n(.*?)```", _runbook(), re.S)


def test_the_runbook_names_every_step_the_user_decided():
    """The six steps are the user's decision (Thread #15 m-4a87d96d).

    A runbook that lost a step still reads plausibly, which is why the steps
    are named here instead of trusted. ``2a`` is included because it was
    added after review for a reason that still holds: a backup nobody has
    read is not yet a backup.
    """
    text = _runbook()
    for step in ("1단계", "2a", "2단계", "3단계", "4단계", "5단계"):
        assert step in text, f"the runbook no longer states {step}"


def test_the_runbook_uses_no_fixed_tmp_path():
    """CLAUDE.md: ``/tmp/<fixed name>`` is machine-global between sessions.
    The probe path has to come from the session scratch dir or ``mktemp``."""
    import re
    for block in _runbook_shell():
        for line in block.splitlines():
            assert not re.search(r"/tmp/[A-Za-z0-9_.-]+", line), (
                f"a fixed /tmp path in the runbook: {line!r}")


def test_the_runbook_names_the_four_axes_it_tells_the_operator_to_compare():
    """Steps 2a and 5 compare four axes. A runbook naming a different set
    than ``_axes`` measures here would let an operator pass its own check
    while rows were lost."""
    text = _runbook()
    for axis in ("이슈", "코멘트", "엣지", "tombstone"):
        assert axis in text, f"the runbook no longer names the {axis} axis"


def test_the_clone_command_in_the_runbook_restores_a_board(backup_rig):
    """The one measured fact this runbook rests on, RUN FROM the document.

    Grepping for "dolt clone" would stay green while dolt's syntax moved out
    from under the document. So the document's OWN step-3 line is extracted,
    its placeholders filled, and that literal command is handed to bash. If
    the verb or a flag in the document stops working, this fails here.
    """
    import re
    blocks = _runbook_shell()
    dolt_lines = [ln.strip() for block in blocks for ln in block.splitlines()
                  if ln.strip().startswith("dolt ")]
    # Step 3 is the clone that PLACES the store: it is the one naming the
    # server's data dir. Selecting by that placeholder keeps the test tied to
    # what the line is FOR, not to its position in the document.
    placing = [ln for ln in dolt_lines if "$SHARED/<db>" in ln]
    assert len(placing) == 1, (
        "the runbook should have exactly one clone into the server's data "
        f"dir ($SHARED/<db>); found {placing} among {dolt_lines}")
    command = placing[0]
    assert "file://" in command, (
        f"the runbook's clone no longer names a file:// source: {command!r}")

    rig = backup_rig
    before = _export(rig, "doc-before.jsonl")
    rc, out, err = _run(rig["db"] + ["dolt", "remote", "add", "origin",
                                     _url(rig['remote'])],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)
    rc, out, err = _run(rig["db"] + ["dolt", "push", "--no-adopt",
                                     "--remote", "origin"],
                        rig["root"], rig["env"])
    assert rc == 0, (out, err)

    data_root = rig["home"] / ".beads" / "shared-server" / "dolt"
    server_db = data_root / "rb"
    assert server_db.exists(), "the server's data dir is not where expected"

    # Step 2 is mv, not rm -- the runbook promises the aside copy survives.
    kept = data_root / "rb.before-restore-test"
    server_db.rename(kept)
    assert kept.exists(), "the aside copy must survive; the runbook says mv"

    # Fill the document's placeholders and run ITS command, unaltered.
    script = command.replace("file://<repo>.git", _url(rig['remote']))
    script = script.replace("$SHARED/<db>", server_db.as_posix())
    assert "<" not in script, (
        f"a placeholder the test does not know survived: {script!r}")
    # The bash on PATH, resolved here: Windows' CreateProcess looks in
    # System32 before PATH, and System32\bash.exe is WSL's, whose PATH has no
    # ``dolt`` (exit 127) and whose paths are not this checkout's.
    import shutil
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed here")
    rc, out, err = _run([bash, "-lc", script], rig["root"], rig["env"])
    assert rc == 0, (
        f"the runbook's own command failed: {script}\n{out}\n{err}")

    after = _export(rig, "doc-after.jsonl")
    assert after == before, (
        "following the runbook's clone command did not restore the board:\n"
        f"before={before} after={after}")


# --------------------------------------------------------------------------- #
# the two held measurements are xfail, and stay so on purpose
# --------------------------------------------------------------------------- #
def test_the_two_held_measurements_are_xfail_not_deleted():
    """A deleted test releases the guard its NAME describes.

    Both of these measure a real, still-true fact about bd (it leaves a store
    it cannot open). Landing had to stop them being red, and the wrong way to
    do that is to delete them: the next person would rebuild the defence
    without the measurement. So the assertion is on the MARKER -- a branch
    that removes the test, or drops the reason naming where the held decision
    lives, goes red here.
    """
    import inspect
    here = globals()
    for name in ("test_obstacle_3_clearing_the_data_root_clones_but_reads_empty",
                 "test_obstacle_3_answer_bd_backup_round_trips_the_four_axes"):
        fn = here.get(name)
        assert fn is not None, (
            f"{name} is gone; the measurement it pins is still true and the "
            "held restore decision is recorded in claunch-v9bpb")
        marks = [m for m in getattr(fn, "pytestmark", [])
                 if getattr(m, "name", "") == "xfail"]
        assert marks, f"{name} is not marked xfail"
        reason = str(marks[0].kwargs.get("reason", ""))
        assert "claunch-v9bpb" in reason, (
            f"{name}'s xfail reason does not say where the decision lives: "
            f"{reason!r}")
        assert marks[0].kwargs.get("strict") is False, (
            f"{name} must be strict=False: an upstream bd fix going green is "
            "news about bd, not a failure of this branch")
