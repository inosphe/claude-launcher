"""The Windows Defender / Dev Drive guidance of the test output root (claunch-gb7db).

``testout_guide`` builds the commands the Settings card shows and reads
whether the root's drive is a trusted Dev Drive. No test here runs fsutil or
PowerShell: the query takes an injected runner (claunch-t8jv is what calling
the real tools from a test costs).
"""

from __future__ import annotations

import subprocess

import pytest

from claude_launcher import testout_guide as g


def _runner(stdout="", returncode=0, raises=None):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    run.calls = calls
    return run


@pytest.mark.parametrize(
    "resolved, drive",
    [("F:/t", "F:"), ("f:\\t", "F:"), ("C:/t", "C:"), ("\\\\server\\share\\t", None), ("/home/u/x", None)],
)
def test_drive_of(resolved, drive):
    assert g.drive_of(resolved) == drive


def test_ps_quote_keeps_spaces_and_dollar_literal_and_doubles_single_quotes():
    assert g.ps_quote("D:\\my tests") == "'D:\\my tests'"
    assert g.ps_quote("D:\\a$b`c") == "'D:\\a$b`c'"
    assert g.ps_quote("D:\\o'brien") == "'D:\\o''brien'"


def test_commands_fill_the_root_in_windows_form():
    c = g.commands("F:/t", "F:")
    assert c["devdrv_query"] == "fsutil devdrv query F:"
    assert c["devdrv_trust"] == "fsutil devdrv trust F:"
    assert c["perf_get"] == "Get-MpPreference | Select-Object PerformanceModeStatus"
    assert c["perf_set"] == "Set-MpPreference -PerformanceModeStatus Enabled"
    assert c["rtp_get"] == "Get-MpComputerStatus | Select-Object RealTimeProtectionEnabled"
    assert c["config_line"] == 'test_output_dir: "F:/t"'
    assert c["exclusion_add"] == "Add-MpPreference -ExclusionPath 'F:\\t'"
    assert c["exclusion_get"] == "Get-MpPreference | Select-Object -ExpandProperty ExclusionPath"
    assert c["exclusion_remove"] == "Remove-MpPreference -ExclusionPath 'F:\\t'"


def test_commands_escape_a_path_with_a_space_and_a_quote():
    c = g.commands("D:/test out/it's", "D:")
    assert c["exclusion_add"] == "Add-MpPreference -ExclusionPath 'D:\\test out\\it''s'"
    assert c["exclusion_remove"] == "Remove-MpPreference -ExclusionPath 'D:\\test out\\it''s'"


@pytest.mark.parametrize(
    "output, state",
    [
        ("신뢰할 수 있는 개발자 볼륨입니다.\n필터: WdFilter", "trusted"),
        ("This is a trusted developer volume.", "trusted"),
        ("This is not a developer volume.", "no"),
        ("개발자 볼륨이 아닙니다.", "no"),
        ("Ceci est un volume de développement approuvé.", "unknown"),
        ("", "unknown"),
    ],
)
def test_classify(output, state):
    assert g.classify(output) == state


def test_query_reads_fsutil_read_only_with_a_timeout():
    run = _runner("신뢰할 수 있는 개발자 볼륨입니다.\n")
    got = g.query_dev_drive("F:", run)
    assert got == {"state": "trusted", "detail": "신뢰할 수 있는 개발자 볼륨입니다."}
    argv, kw = run.calls[0]
    assert argv == ["fsutil", "devdrv", "query", "F:"]
    assert kw["timeout"] == g.QUERY_TIMEOUT


def test_query_answers_c_without_running_fsutil():
    run = _runner("should not run")
    assert g.query_dev_drive("C:", run)["state"] == "no"
    assert run.calls == []


@pytest.mark.parametrize(
    "run",
    [
        _runner("Access is denied.", returncode=1),
        _runner(raises=subprocess.TimeoutExpired(["fsutil"], 5)),
        _runner(raises=FileNotFoundError("fsutil")),
        _runner("Une phrase inconnue"),
    ],
)
def test_query_failures_are_unknown_never_no(run):
    assert g.query_dev_drive("F:", run)["state"] == "unknown"


def test_query_without_a_drive_letter_is_unknown():
    assert g.query_dev_drive(None, _runner())["state"] == "unknown"


def test_windows_block_shape():
    block = g.windows_block("F:/t", _runner("This is not a developer volume."))
    assert block["path"] == "F:\\t"
    assert block["drive"] == "F:"
    assert block["dev_drive"]["state"] == "no"
    assert block["commands"]["exclusion_add"].endswith("'F:\\t'")
    assert set(block["docs"]) == {"dev_drive", "performance_mode", "exclusion"}
    assert all(u.startswith("https://") for u in block["docs"].values())
