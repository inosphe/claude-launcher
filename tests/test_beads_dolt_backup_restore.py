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
from pathlib import Path

import pytest

from claude_launcher import beads_service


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
        cfg.write_text("")
    return {
        "HOME": str(home),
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
    p = subprocess.run(argv, cwd=cwd, env=_child_env(env),
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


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


@pytest.fixture
def backup_rig(tmp_path):
    """An isolated home, a bare git remote, and a board with a known shape."""
    import shutil
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    if shutil.which("git") is None:
        pytest.skip("git is not installed here")

    home = tmp_path / "home"
    (home / ".beads" / "shared-server").mkdir(parents=True)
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

    pid_file = home / ".beads" / "shared-server" / "dolt-server.pid"
    try:
        import os
        os.kill(int(pid_file.read_text().strip()), 9)
    except (OSError, ValueError):
        pass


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
                                     f"file://{rig['remote']}"],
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
                      f"file://{rig['remote']}"], rig["root"], rig["env"])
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
                      f"file://{rig['remote']}"], rig["root"], rig["env"])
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
                      f"file://{rig['remote']}"], rig["root"], rig["env"])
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


def test_the_fixture_never_reaches_the_machines_gitconfig(backup_rig):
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
    """
    machine_gitconfig = os.environ.get("GIT_CONFIG_GLOBAL") or ""
    assert machine_gitconfig, (
        "this pin needs the machine's GIT_CONFIG_GLOBAL set for the session; "
        "without it there is nothing to prove")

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

    # Name the specific one the incident was about, when it is still set.
    assert handed.get("GIT_CONFIG_GLOBAL") != machine_gitconfig, (
        "the child env still carries the MACHINE's GIT_CONFIG_GLOBAL")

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
