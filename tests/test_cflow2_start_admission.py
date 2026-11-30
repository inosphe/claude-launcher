"""A start must not claim success for a run nothing will scan.

claunch-18tlr: the slot's ``@`` names another daemon, so this daemon's clock
skips it. The start used to report a running run and the run never moved --
s7458-l spent fifteen minutes on it before the cause was found. Now the start
is refused before anything is written, unless the slot really is another
daemon's (``--foreign-daemon``), and then the warning says what will happen.
"""

from __future__ import annotations

import argparse
import textwrap

import pytest

from claude_launcher import cli_cflow2
from claude_launcher.cflow2 import store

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
