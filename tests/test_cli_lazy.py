"""The CLI imports only what the selected command needs (claunch-618ra).

``claude_launcher.cli`` used to import every subcommand module and every
module a built-in handler uses at the top, so each ``claunch`` process paid
~0.25 s of a ~0.4 s start for code it never ran. These tests hold the lazy
form in place: the command table matches what the modules register, a plain
import leaves the heavy modules out, and a command loads its own module only.
"""

from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys

import pytest

from claude_launcher import cli


def _registered(module_name: str) -> list:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    importlib.import_module(f"claude_launcher.{module_name}").register(sub)
    return sorted(sub.choices)


def test_the_table_names_what_each_module_registers():
    """Every case runs in one loop and every failing case is reported
    (claunch-ucp1l: the cases take the same branch and differ only in input)."""
    cases = list(cli.SUBCOMMAND_MODULES)
    assert cases, "no cases collected -- did the source move?"
    failures = []
    for module_name, commands in cases:
        try:
            _check_the_table_names_what_each_module_registers(module_name, commands)
        except AssertionError as exc:
            failures.append(f"{module_name!r}: {exc}")
    assert not failures, "\n\n".join(failures)


def _check_the_table_names_what_each_module_registers(module_name, commands):
    assert sorted(commands) == _registered(module_name)


def test_no_command_belongs_to_two_modules():
    names = [c for _, commands in cli.SUBCOMMAND_MODULES for c in commands]
    assert len(names) == len(set(names))


def test_the_full_parser_offers_every_table_command():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    for _, commands in cli.SUBCOMMAND_MODULES:
        for command in commands:
            assert command in sub.choices


def _child(code: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_DEFERRED = (
    "claude_launcher.cflow.engine",
    "claude_launcher.cflow.model",
    "claude_launcher.daemon.harness",
    "claude_launcher.runner",
    "claude_launcher.routing",
    "claude_launcher.wizard",
    "claude_launcher.daemon_client",
)


def test_importing_the_cli_loads_no_subcommand_or_deferred_module():
    loaded = _child(
        "import json, sys; import claude_launcher.cli; "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('claude_launcher.'))))"
    )
    assert [m for m in loaded if m.startswith("claude_launcher.cli_")] == []
    assert [m for m in _DEFERRED if m in loaded] == []


def test_a_module_command_loads_that_module_alone():
    loaded = _child(
        "import json, sys; from claude_launcher import cli; "
        "cli.build_parser(['-L', 'x', 'beads', 'list']); "
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('claude_launcher.cli_'))))"
    )
    assert loaded == ["claude_launcher.cli_beads"]


@pytest.mark.parametrize(
    "argv,command",
    [
        (["beads", "list"], "beads"),
        (["-L", "dev", "gate", "x"], "gate"),
        (["--instance", "dev", "mesh"], "mesh"),
        (["--instance=dev", "window", "status"], "window"),
        (["-Ldev", "ws"], "ws"),
        (["--help"], None),
        (["--version"], None),
        (["--inst", "dev", "beads"], None),
        (["-L"], None),
        ([], None),
        (None, None),
    ],
)
def test_the_selected_command_skips_only_the_instance_option(argv, command):
    assert cli._selected_command(argv) == command


@pytest.mark.parametrize("argv", [["run", "p"], ["--help"], ["no-such-command"], []])
def test_anything_but_a_module_command_registers_every_module(argv):
    assert cli._modules_to_register(argv) == [m for m, _ in cli.SUBCOMMAND_MODULES]


def test_a_lazy_name_reads_and_writes_the_real_module(monkeypatch):
    from claude_launcher import runner

    monkeypatch.setattr(cli.runner, "_claunch_618ra_probe", 7, raising=False)
    assert runner._claunch_618ra_probe == 7
    assert cli.runner.RunnerError is runner.RunnerError


def test_the_old_exception_names_stay_readable():
    from claude_launcher.cflow.engine import CflowError
    from claude_launcher.lineage import LineageError

    assert cli.CflowError is CflowError
    assert cli.LineageError is LineageError
    with pytest.raises(AttributeError):
        cli.NoSuchName  # noqa: B018


def test_a_handled_error_still_prints_one_line(monkeypatch, capsys):
    from claude_launcher import lineage

    def boom(_args):
        raise lineage.LineageError("broken lineage")

    monkeypatch.setattr(cli, "_cmd_list", boom)
    assert cli.main(["list"]) == 1
    assert capsys.readouterr().err.strip() == "error: broken lineage"


# claunch-lrt95.2: ``claunch --version`` printed one line after importing every
# subcommand module and the profile store (~0.5 s under load). It now parses
# with no subcommand module and loads bootstrap only for a command that runs.

_STARTUP_ONLY_FOR_COMMANDS = (
    "claude_launcher.bootstrap",
    "claude_launcher.daemon.instance_manifest",
    "claude_launcher.store",
    "yaml",
)


def test_version_loads_no_subcommand_module_and_no_bootstrap():
    loaded = _child(
        "import json, sys, contextlib, io; from claude_launcher import cli\n"
        "out = io.StringIO()\n"
        "with contextlib.redirect_stdout(out):\n"
        "    try: cli.main(['-L', 'dev', '--version'])\n"
        "    except SystemExit as e: code = e.code\n"
        "print(json.dumps({'out': out.getvalue(), 'code': code, 'loaded': sorted("
        "m for m in sys.modules if m.startswith(('claude_launcher.', 'yaml')))}))"
    )
    assert loaded["code"] == 0
    assert loaded["out"].startswith("claude-launcher ")
    assert [m for m in loaded["loaded"] if m.startswith("claude_launcher.cli_")] == []
    assert [m for m in _STARTUP_ONLY_FOR_COMMANDS if m in loaded["loaded"]] == []


@pytest.mark.parametrize(
    "argv", [["--version"], ["-L", "dev", "--version"], ["--version", "beads", "list"]]
)
def test_a_plain_version_registers_no_module(argv):
    assert cli._modules_to_register(argv) == []


@pytest.mark.parametrize("argv", [["--vers"], ["--help", "--version"], ["-L", "--version"]])
def test_anything_but_the_plain_version_keeps_its_old_modules(argv):
    """An abbreviation, an option ahead of it, or ``-L`` swallowing it is
    argparse's to answer: the parser is built as before."""
    assert cli._modules_to_register(argv) != []


def test_a_broken_startup_import_still_fails_every_command(monkeypatch, capsys):
    """The deferred imports run before any command's work: a module that
    cannot import fails the command at once, and only ``--version`` (which
    never needed it) gets through."""
    import claude_launcher

    monkeypatch.delattr(claude_launcher, "bootstrap", raising=False)
    monkeypatch.setitem(sys.modules, "claude_launcher.bootstrap", None)
    with pytest.raises(ImportError):
        cli.main(["list"])
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.startswith("claude-launcher ")
