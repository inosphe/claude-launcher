"""A start whose run nothing would scan must not report success.

Two causes, one symptom (claunch-18tlr, claunch-miiov). The slot's ``@`` names
another daemon, so this daemon's clock skips it -- or the daemon answered the
slot announcement and refused the directory (no slot it drives there, or the
scan set is full). Either way the start used to print a running run and the
run never moved; the two halves tested here are the refusal before anything
is written and the announced answer read back after.
"""

from __future__ import annotations

import argparse
import textwrap

import pytest

from claude_launcher import cli_cflow2, daemon_client, mcp_server
from claude_launcher.cflow2 import runtime, store

DEF = textwrap.dedent("""
    cflow: 2
    name: admit
    nodes:
      a: {prompt: A}
    body: a
""")


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "v2" / "admit.yaml").write_text(DEF, encoding="utf-8")
    monkeypatch.chdir(d)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_DAEMON", raising=False)
    return d


def run(*argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    cli_cflow2.register(sub)
    args = parser.parse_args(["cflow2", *argv])
    return args.func(args)


class Daemon:
    """The answers a daemon gives ``POST /api/cflow2/slot``."""

    def __init__(self, answer):
        self.answer = answer
        self.posts = []

    def post(self, path, body):
        self.posts.append((path, body))
        return self.answer


# -- the slot names a daemon this process is not ---------------------------- #


def test_foreign_daemon_reads_the_qualifier():
    assert store.foreign_daemon("s1@s7458-checkpoint-cache") == "s7458-checkpoint-cache"
    assert store.foreign_daemon("s1@main") is None
    assert store.foreign_daemon("s1") is None
    assert store.foreign_daemon(None) is None


def test_a_start_in_another_daemons_slot_is_refused(project, capsys):
    assert run("start", "admit", "--scope", "s1@s7458-checkpoint-cache") == 1
    err = capsys.readouterr().err
    assert "s7458-checkpoint-cache" in err
    assert "'@' 뒤는 데몬 이름입니다. 워크트리·브랜치는 세션 이름에 넣지 않습니다." in err
    assert "--foreign-daemon" in err
    # Nothing was written: the run that would never move does not exist.
    assert not store.RunStore(str(project), "s1@s7458-checkpoint-cache").exists()


def test_the_foreign_daemon_flag_starts_it_and_says_it_will_not_scan(project, capsys):
    assert run("start", "admit", "--scope", "s1@s7458-checkpoint-cache",
               "--foreign-daemon") == 0
    err = capsys.readouterr().err
    assert "이 데몬은 이 런을 스캔하지 않는다" in err
    assert store.RunStore(str(project), "s1@s7458-checkpoint-cache").exists()


def test_a_slot_on_this_daemon_is_started_quietly(project, capsys):
    assert run("start", "admit", "--scope", "s1@main") == 0
    assert "이 데몬은 이 런을 스캔하지 않는다" not in capsys.readouterr().err


# -- the daemon reads the announcement and says no -------------------------- #


def test_a_refused_directory_fails_the_start(project, capsys, monkeypatch):
    client = Daemon({"remembered": False, "why": "the scan set is full: 64 outer "
                                                "directories are already remembered"})
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: client)
    assert run("start", "admit") == 1
    err = capsys.readouterr().err
    assert "the scan set is full" in err
    assert "nothing will tick it" in err
    assert [p for p, _ in client.posts] == ["/api/cflow2/slot"]


def test_no_daemon_warns_and_the_start_stands(project, capsys, monkeypatch):
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: None)
    assert run("start", "admit") == 0
    err = capsys.readouterr().err
    assert "not announced to a daemon" in err


def test_a_taken_directory_says_nothing(project, capsys, monkeypatch):
    client = Daemon({"remembered": True, "why": ""})
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: client)
    assert run("start", "admit") == 0
    assert capsys.readouterr().err == ""


# -- the MCP half carries the answer back ---------------------------------- #


def _call(name, args):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    return (None, text) if result["isError"] else (text, None)


def test_flow_start_reports_a_refused_announcement(project, monkeypatch):
    import json

    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    client = Daemon({"remembered": False, "why": "no slot in /p is one this daemon drives"})
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: client)
    text, err = _call("flow_start", {"workflow": "admit"})
    assert err is None
    payload = json.loads(text)
    assert payload["status"] == "running"
    assert payload["slot_announce"]["state"] == runtime.ANNOUNCE_REFUSED
    assert "no slot" in payload["slot_announce"]["why"]


def test_flow_start_keeps_the_payload_plain_when_the_slot_is_taken(project, monkeypatch):
    import json

    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    client = Daemon({"remembered": True, "why": ""})
    monkeypatch.setattr(daemon_client, "connect", lambda *a, **k: client)
    text, err = _call("flow_start", {"workflow": "admit"})
    assert err is None
    assert "slot_announce" not in json.loads(text)
