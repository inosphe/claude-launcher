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
