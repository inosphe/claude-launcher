"""A session's test run prepares its work tree first (claunch-fdb2r).

``tree_setup.ensure`` compares the tree with the stamp the last setup left in
its git directory and, when they differ, runs the tree's ``.claunch/pool.yaml``
setup (else the lockfile rule) before the window is asked for. Pinned here:

* off by default, and off by ``--no-setup`` / ``CLAUNCH_WINDOW_SETUP=0``:
  nothing runs and no lock is taken;
* a fresh stamp skips the setup; a changed input file, a changed pool.yaml or
  a recorded environment directory that is gone prepares again;
* a failed step raises and leaves no stamp, so the next run tries again;
* a setup waits while a test in the same tree holds the lock shared, and the
  run keeps the lock shared after it is prepared;
* a tree changed between the setup and the shared lock is prepared again;
* the running daemon's own checkout is not prepared;
* ``ensure_external`` (changed_tests in an empty .venv) goes through
  ``claunch window setup`` and then holds the lock itself;
* ``window run`` does not run its command when the setup failed, and the
  setting's API saves into the ``daemon`` block.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import time
from argparse import Namespace
from pathlib import Path

import pytest

from claude_launcher import store, tree_setup

ON = {"window_setup": True}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A git work tree whose pool.yaml setup counts its runs and makes .venv."""
    root = tmp_path / "tree"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".claunch").mkdir()
    (root / ".claunch" / "pool.yaml").write_text(textwrap.dedent("""\
        setup:
          timeout: 60
          steps:
            - default: mkdir -p .venv && echo run >> runs.log
        """), encoding="utf-8")
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    # Set (empty, which is "not off") so the "0" a holder writes for its
    # children is undone at teardown.
    monkeypatch.setenv(tree_setup.ENV, "")
    monkeypatch.setattr(tree_setup, "daemon_checkout", lambda: None)
    yield root
    tree_setup.release_all()


def _runs(root: Path) -> int:
    log = root / "runs.log"
    return len(log.read_text().splitlines()) if log.exists() else 0


def _stamp(root: Path) -> Path:
    return Path(_git(root, "rev-parse", "--absolute-git-dir")) / tree_setup.STAMP


def _ensure(root, lines=None, **kw):
    out = (lines.append if lines is not None else (lambda _l: None))
    result = tree_setup.ensure(root, cfg=kw.pop("cfg", ON), out=out, **kw)
    tree_setup.release_all()
    # The env flag the holder sets for its children would switch the next
    # ensure in this same process off.
    os.environ.pop(tree_setup.ENV, None)
    return result


@pytest.mark.skipif(os.name == "nt", reason="the steps are sh commands")
class TestEnsure:
    def test_off_by_default_runs_nothing(self, tree):
        assert store.DAEMON_DEFAULTS["window_setup"] is False
        result = _ensure(tree, cfg={})
        assert result.status == "off" and _runs(tree) == 0
        assert not _stamp(tree).exists()

    def test_no_setup_flag_and_env_turn_it_off(self, tree, monkeypatch):
        assert _ensure(tree, no_setup=True).status == "off"
        monkeypatch.setenv(tree_setup.ENV, "0")
        assert tree_setup.ensure(tree, cfg=ON).status == "off"
        assert _runs(tree) == 0

    def test_first_run_prepares_and_the_second_skips(self, tree):
        lines: list = []
        assert _ensure(tree, lines).status == "prepared"
        assert _runs(tree) == 1
        stamp = json.loads(_stamp(tree).read_text())
        assert stamp["env_dirs"] == [".venv"]
        assert stamp["plan"]["source"] == "file"
        assert any("preparing" in line and "no stamp" in line for line in lines), lines
        assert _ensure(tree).status == "fresh"
        assert _runs(tree) == 1

    @pytest.mark.parametrize("name", ["package-lock.json", ".claunch/pool.yaml"])
    def test_a_changed_input_file_prepares_again(self, tree, name):
        _ensure(tree)
        with (tree / name).open("a", encoding="utf-8") as fh:
            fh.write("\n# changed\n")
        lines: list = []
        assert _ensure(tree, lines).status == "prepared"
        assert _runs(tree) == 2
        assert any("files changed" in line for line in lines), lines

    def test_a_removed_environment_directory_prepares_again(self, tree):
        _ensure(tree)
        (tree / ".venv").rmdir()
        lines: list = []
        assert _ensure(tree, lines).status == "prepared"
        assert _runs(tree) == 2 and (tree / ".venv").is_dir()
        assert any(".venv is gone" in line for line in lines), lines

    def test_a_failed_step_raises_and_leaves_no_stamp(self, tree):
        _ensure(tree)
        (tree / ".claunch" / "pool.yaml").write_text(
            "setup:\n  steps:\n    - default: echo broken >&2; exit 3\n", encoding="utf-8")
        with pytest.raises(tree_setup.SetupFailed) as err:
            _ensure(tree)
        assert "exit 3" in str(err.value) and "broken" in str(err.value)
        assert not _stamp(tree).exists()
        # The next run tries again instead of trusting the old stamp.
        with pytest.raises(tree_setup.SetupFailed):
            _ensure(tree)

    def test_the_daemons_own_checkout_is_not_prepared(self, tree, monkeypatch):
        monkeypatch.setattr(tree_setup, "daemon_checkout", lambda: tree.resolve())
        lines: list = []
        assert _ensure(tree, lines).status == "daemon"
        assert _runs(tree) == 0
        assert any("running daemon" in line for line in lines), lines

    def test_a_tree_outside_git_is_skipped(self, tmp_path):
        bare = tmp_path / "plain"
        bare.mkdir()
        assert _ensure(bare).status == "no-git"

    def test_the_run_keeps_the_lock_shared_and_children_skip(self, tree, monkeypatch):
        result = tree_setup.ensure(tree, cfg=ON, out=lambda _l: None)
        try:
            assert result.status == "prepared"
            assert len(tree_setup._held) == 1
            assert os.environ.get(tree_setup.ENV) == "0"
            lock = Path(_git(tree, "rev-parse", "--absolute-git-dir")) / tree_setup.LOCK
            probe = subprocess.run([sys.executable, "-c", textwrap.dedent(f"""\
                import fcntl, sys
                h = open({str(lock)!r}, "a+b")
                try:
                    fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    sys.exit(7)
                """)])
            assert probe.returncode == 7, "an exclusive lock was granted under a test run"
        finally:
            tree_setup.release_all()
            monkeypatch.delenv(tree_setup.ENV, raising=False)

    def test_a_setup_waits_for_a_test_holding_the_lock_shared(self, tree):
        lock = Path(_git(tree, "rev-parse", "--absolute-git-dir")) / tree_setup.LOCK
        holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""\
            import fcntl, sys, time
            h = open({str(lock)!r}, "a+b")
            fcntl.flock(h.fileno(), fcntl.LOCK_SH)
            print("held", flush=True)
            time.sleep(1.5)
            """)], stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline().strip() == "held"
            lines: list = []
            started = time.monotonic()
            assert _ensure(tree, lines).status == "prepared"
            assert time.monotonic() - started >= 1.0
            assert any("waiting for the tests running in this tree" in line for line in lines)
        finally:
            holder.wait(10)

    def test_a_tree_changed_before_the_shared_lock_is_prepared_again(self, tree, monkeypatch):
        real_take = tree_setup.take
        state = {"changed": False}

        def take(path, exclusive, out):
            handle = real_take(path, exclusive, out)
            if not exclusive and not state["changed"]:
                # Another process rewrote the lockfile between our setup and
                # our shared lock.
                state["changed"] = True
                (tree / "package-lock.json").write_text('{"x": 1}', encoding="utf-8")
            return handle

        monkeypatch.setattr(tree_setup, "take", take)
        assert _ensure(tree).status == "prepared"
        assert _runs(tree) == 2
        assert tree_setup.stale(tree_setup.read_stamp(_stamp(tree)),
                                tree_setup.fingerprint(tree.resolve(), tree_setup.os_name()),
                                tree.resolve()) is None

    def test_a_file_the_setup_writes_does_not_make_the_stamp_stale(self, tree):
        """``uv sync`` writes ``uv.lock`` where none is committed: the stamp
        is hashed after the steps."""
        (tree / ".claunch" / "pool.yaml").write_text(
            "setup:\n  steps:\n    - default: mkdir -p .venv && echo lock > uv.lock "
            "&& echo run >> runs.log\n", encoding="utf-8")
        assert _ensure(tree).status == "prepared"
        assert _ensure(tree).status == "fresh"
        assert _runs(tree) == 1


@pytest.mark.skipif(os.name == "nt", reason="the fake claunch is an sh script")
class TestEnsureExternal:
    def _fake(self, tmp_path, body: str) -> str:
        path = tmp_path / "fake-claunch"
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def test_the_status_of_window_setup_is_followed(self, tree, tmp_path):
        claunch = self._fake(tmp_path, 'echo \'{"status": "off", "reason": "x"}\'\n')
        assert tree_setup.ensure_external(tree, claunch=claunch).status == "off"
        assert tree_setup._held == []

    def test_an_old_cli_without_window_setup_is_skipped(self, tree, tmp_path):
        claunch = self._fake(tmp_path, "echo usage >&2; exit 2\n")
        lines: list = []
        result = tree_setup.ensure_external(tree, claunch=claunch, out=lines.append)
        assert result.status == "unavailable" and lines

    def test_a_failed_setup_raises(self, tree, tmp_path):
        claunch = self._fake(tmp_path, "exit 1\n")
        with pytest.raises(tree_setup.SetupFailed):
            tree_setup.ensure_external(tree, claunch=claunch)

    def test_no_claunch_on_path_is_skipped(self, tree):
        result = tree_setup.ensure_external(tree, claunch="/nonexistent/claunch",
                                            out=lambda _l: None)
        assert result.status == "unavailable"

    def test_through_the_real_cli_the_tree_is_prepared_and_held(self, tree, tmp_path,
                                                                 monkeypatch):
        store.update(lambda doc: doc.setdefault("daemon", {}).update(window_setup=True))
        claunch = self._fake(
            tmp_path,
            f'exec {sys.executable} -c "import sys; from claude_launcher.cli import main; '
            f'sys.exit(main())" "$@"\n')
        try:
            result = tree_setup.ensure_external(tree, claunch=claunch, out=lambda _l: None)
            assert result.status == "prepared" and _runs(tree) == 1
            assert len(tree_setup._held) == 1
        finally:
            tree_setup.release_all()
            monkeypatch.delenv(tree_setup.ENV, raising=False)
        again = tree_setup.ensure_external(tree, claunch=claunch, out=lambda _l: None)
        tree_setup.release_all()
        assert again.status == "fresh" and _runs(tree) == 1

    def test_no_setup_never_starts_the_cli(self, tree, tmp_path):
        claunch = self._fake(tmp_path, "exit 1\n")
        assert tree_setup.ensure_external(tree, no_setup=True, claunch=claunch).status == "off"


def test_window_run_does_not_run_the_command_when_the_setup_failed(tmp_path, monkeypatch):
    from claude_launcher import cli_window, test_window

    def fail(*_a, **_k):
        raise tree_setup.SetupFailed("step 1/1 npm ci exit 1")

    def no_window(*_a, **_k):
        raise AssertionError("the window was asked for")

    monkeypatch.setattr(tree_setup, "ensure", fail)
    monkeypatch.setattr(test_window, "acquire", no_window)
    marker = tmp_path / "ran"
    args = Namespace(command=["--", "touch", str(marker)], cls="targeted", wait=1.0,
                     workers=None, label=None, no_setup=False)
    assert cli_window._cmd_run(args) == 1
    assert not marker.exists()


def test_window_run_passes_no_setup_through(monkeypatch):
    from claude_launcher import cli_window, test_window

    seen = {}

    def record(tree, *, no_setup=False, **_k):
        seen["no_setup"] = no_setup
        raise tree_setup.SetupFailed("stop here")

    monkeypatch.setattr(tree_setup, "ensure", record)
    monkeypatch.setattr(test_window, "acquire", lambda *a, **k: None)
    args = Namespace(command=["--", "true"], cls="targeted", wait=1.0, workers=None,
                     label=None, no_setup=True)
    cli_window._cmd_run(args)
    assert seen == {"no_setup": True}


def test_the_setting_api_saves_into_the_daemon_block(home, monkeypatch):
    monkeypatch.delenv(tree_setup.ENV, raising=False)
    import time as _time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    bearer = {"Authorization": "Bearer sekrit"}
    route = "/api/window-setup-setting"

    async def go():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=_time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            first = await (await client.get(route, headers=bearer)).json()
            assert first == {"enabled": False, "default": False}
            resp = await client.put(route, json={"enabled": True}, headers=bearer)
            assert resp.status == 200 and (await resp.json())["enabled"] is True
            assert (store.load().get("daemon") or {})["window_setup"] is True
            assert tree_setup.enabled(cfg=None) == (True, "daemon.window_setup")
            bad = await client.put(route, json={"enabled": "yes"}, headers=bearer)
            assert bad.status == 400
            assert (store.load().get("daemon") or {})["window_setup"] is True
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(go())
