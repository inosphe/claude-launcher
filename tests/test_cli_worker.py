"""``claunch worker`` commands."""

import json
import sys

import pytest

from claude_launcher import cli, worker_config as wc


def run(capsys, *argv):
    rc = cli.main(["worker", *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_set_then_show(capsys):
    assert run(capsys, "config", "set", "mode", "dedicated", "budget.total", "3")[0] == 0
    rc, out, _ = run(capsys, "config", "--json")
    data = json.loads(out)
    assert rc == 0 and data["config"]["mode"] == "dedicated" and data["budget"]["total"] == 3


def test_cli_rejects_a_bad_value_and_changes_nothing(capsys):
    rc, _, err = run(capsys, "config", "set", "min_free_cpu_pct", "101")
    assert rc == 2 and "min_free_cpu_pct" in err
    assert wc.load()["min_free_cpu_pct"] == 70


def test_cli_rejects_an_odd_argument_list(capsys):
    assert run(capsys, "config", "set", "mode")[0] == 2


def test_cli_daemon_edit_switch(capsys):
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"remote_edit": True}
    wc.save(cfg)
    assert run(capsys, "config", "daemon-edit", "d1", "off")[0] == 0
    assert wc.load()["daemons"]["d1"]["remote_edit"] is False
    assert run(capsys, "config", "daemon-edit", "ghost", "off")[0] == 2


def test_cli_show_names_the_missing_idle_signal_on_linux(capsys):
    if sys.platform in ("win32", "darwin"):
        pytest.skip("platform has an input signal")
    _, out, _ = run(capsys, "config")
    assert "no input-idle signal" in out


# ---- connections and workspaces (claunch-i5bqz.2) ------------------------- #

def test_cli_add_list_and_remove_a_lan_daemon(capsys):
    assert run(capsys, "add-daemon", "http://10.0.0.5:8765/")[0] == 0
    cfg = wc.load()
    assert cfg["daemons"]["10.0.0.5-8765"] == {"url": "http://10.0.0.5:8765", "remote_edit": True}
    # A second add of the same key is refused unless --replace.
    rc, _, err = run(capsys, "add-daemon", "http://10.0.0.5:8765")
    assert rc == 2 and "already" in err
    assert run(capsys, "add-daemon", "http://10.0.0.5:8765", "--replace")[0] == 0
    rc, out, _ = run(capsys, "daemons", "--json")
    data = json.loads(out)
    assert data["running"] is False and data["daemons"][0]["name"] == "10.0.0.5-8765"
    assert run(capsys, "remove-daemon", "10.0.0.5-8765")[0] == 0
    assert wc.load()["daemons"] == {}
    assert run(capsys, "remove-daemon", "10.0.0.5-8765")[0] == 2


def test_cli_add_a_relay_daemon_and_keep_its_token_out_of_listings(capsys):
    rc, _, _ = run(capsys, "add-daemon", "--relay", "wss://relay.example/", "--relay-token", "s3cret",
                   "--backend", "office-pc")
    assert rc == 0
    entry = wc.load()["daemons"]["office-pc"]
    assert entry["relay"] == {"url": "wss://relay.example/", "token": "s3cret", "backend": "office-pc"}
    for argv in (("daemons", "--json"), ("config", "--json"), ("daemons",)):
        assert "s3cret" not in run(capsys, *argv)[1]


@pytest.mark.parametrize("argv", [
    (),                                                 # neither URL nor relay
    ("ftp://x",),                                       # not http
    ("--relay", "wss://r/"),                            # relay without token/backend
    ("http://h:1", "--relay", "wss://r/", "--relay-token", "t", "--backend", "b"),  # both
    ("http://h:1", "--name", "bad name"),               # name outside the protocol's set
])
def test_cli_add_daemon_refuses_bad_input(capsys, argv):
    assert run(capsys, "add-daemon", *argv)[0] == 2
    assert wc.load()["daemons"] == {}


def test_cli_workspace_add_list_remove(capsys, tmp_path):
    import subprocess

    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    rc, _, _ = run(capsys, "workspace", "add", "claunch", str(clone),
                   "--setup", "uv sync --extra test", "--python", sys.executable)
    assert rc == 0
    entry = wc.load()["workspaces"]["claunch"]
    assert entry["path"] == str(clone.resolve())
    assert entry["setup"] == ["uv", "sync", "--extra", "test"] and entry["python"] == sys.executable
    assert json.loads(run(capsys, "workspace", "list", "--json")[1])["claunch"]["path"]
    assert run(capsys, "workspace", "remove", "claunch")[0] == 0
    assert run(capsys, "workspace", "remove", "claunch")[0] == 2
    # A path that is missing, or is not a git clone, is refused.
    assert run(capsys, "workspace", "add", "x", str(tmp_path / "nope"))[0] == 2
    (tmp_path / "plain").mkdir()
    assert run(capsys, "workspace", "add", "x", str(tmp_path / "plain"))[0] == 2
    assert wc.load()["workspaces"] == {}


def test_cli_workspace_remove_removes_its_checkout_slots(capsys, tmp_path):
    """claunch-i5bqz.41: the slots of a forgotten workspace go with it."""
    import subprocess

    from claude_launcher import worker_slots

    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "-c", "user.email=t@e.invalid", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    sha = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    assert run(capsys, "workspace", "add", "claunch", str(clone))[0] == 0
    worker_slots.release(worker_slots.acquire("claunch", str(clone), sha, print), print)
    assert (worker_slots.slots_root() / "claunch" / "1").is_dir()
    rc, out, _ = run(capsys, "workspace", "remove", "claunch")
    assert rc == 0 and "removed 1 checkout slot(s)" in out
    assert not (worker_slots.slots_root() / "claunch").exists()


def test_cli_workspace_add_clones_when_asked(capsys, tmp_path):
    import subprocess

    src = tmp_path / "src"
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@x", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "i"], check=True)
    dest = tmp_path / "dest"
    assert run(capsys, "workspace", "add", "w", str(dest), "--clone", str(src))[0] == 0
    assert (dest / ".git").exists()
    assert wc.load()["workspaces"]["w"]["clone_url"] == str(src)


def test_cli_show_uses_the_running_workers_status(capsys):
    import os
    import time

    from claude_launcher import worker_status

    worker_status.write({"pid": os.getpid(), "written_at": time.time(), "interval": 15,
                         "worker": "w9", "active_workers": 2,
                         "decision": {"accept": False, "code": "budget_full",
                                      "reason": "budget full: 2 of 2 workers in use",
                                      "input_idle_signal": False, "running_leases": "finish"},
                         "daemons": {}, "leases": []})
    rc, out, _ = run(capsys, "config")
    assert rc == 0 and "budget full" in out and "worker run:" in out


def test_cli_sets_uv_system_certs_and_refuses_anything_but_true_or_false(capsys):
    assert run(capsys, "config", "set", "uv_system_certs", "true")[0] == 0
    assert wc.load()["uv_system_certs"] is True
    for bad in ("1", "0", "yes"):
        rc, _, err = run(capsys, "config", "set", "uv_system_certs", bad)
        assert rc == 2 and "uv_system_certs" in err
    assert wc.load()["uv_system_certs"] is True
    rc, out, _ = run(capsys, "config")
    assert rc == 0 and "uv_system_certs: True" in out
    assert "UV_SYSTEM_CERTS already in the worker's environment takes precedence" in out
