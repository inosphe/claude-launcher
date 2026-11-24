"""``claunch thread mute|unmute`` (claunch-1a6ol)."""

from __future__ import annotations

import argparse

from claude_launcher import cli_threads, daemon_client


class _Client:
    def __init__(self, refuse=None):
        self.calls = []
        self.refuse = refuse

    def post(self, path, body=None, **_kw):
        self.calls.append((path, body))
        if self.refuse:
            raise daemon_client.DaemonClientError(self.refuse, status=403)
        return {"thread": {"id": "th-1", "muted": path.endswith("/mute")}}


def _parse(argv):
    parser = argparse.ArgumentParser()
    cli_threads.register(parser.add_subparsers(dest="command"))
    return parser.parse_args(argv)


def test_the_persons_shell_mutes_and_unmutes(monkeypatch, capsys):
    client = _Client()
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda: (client, None))
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    args = _parse(["thread", "mute", "th-1"])
    assert args.func(args) == 0
    assert client.calls[-1] == ("/api/threads/th-1/mute", {})
    assert "th-1: muted" in capsys.readouterr().out
    args = _parse(["thread", "unmute", "th-1"])
    assert args.func(args) == 0
    assert client.calls[-1] == ("/api/threads/th-1/unmute", {})
    assert "th-1: not muted" in capsys.readouterr().out


def test_a_managed_session_acts_as_itself_and_a_refusal_exits_1(monkeypatch, capsys):
    client = _Client(refuse="session s2 may not change thread th-1")
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda: (client, None))
    monkeypatch.setenv("CLAUNCH_SESSION", "s2")
    args = _parse(["thread", "mute", "th-1"])
    assert args.func(args) == 1
    assert client.calls[-1] == ("/api/threads/th-1/mute", {"session": "s2"})
    assert "refused" in capsys.readouterr().err


def test_no_daemon_exits_2(monkeypatch):
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda: (None, {}))
    monkeypatch.setattr(daemon_client, "unreachable_reason", lambda report: "not running")
    args = _parse(["thread", "mute", "th-1"])
    assert args.func(args) == 2


def test_claunch_registers_the_thread_command():
    from claude_launcher import cli
    args = cli.build_parser().parse_args(["thread", "unmute", "th-9"])
    assert args.func is cli_threads._cmd_mute and args.id == "th-9"
