"""Windows guidance for the test output root (claunch-gb7db).

The Settings card for ``daemon.test_output_dir`` shows, on a Windows daemon
only, the commands that make Microsoft Defender cost less on that root:

* **A (recommended)** -- put the root on a trusted Dev Drive and let Defender
  run in performance mode there (scans become asynchronous instead of being
  switched off).
* **B (fallback)** -- exclude the root from Defender scanning.

This module builds those commands with the resolved root's drive and path
filled in, and asks ``fsutil devdrv query`` whether that drive is a trusted
Dev Drive. The daemon only *reads*: it never runs a command that changes a
setting -- the card shows them for the user to copy.

Sources (checked 2026-11-26):

* https://learn.microsoft.com/windows/dev-drive/ -- ``fsutil devdrv query``
  / ``trust`` (trust needs an elevated prompt), C: cannot be a Dev Drive,
  an existing volume cannot be converted without formatting, Windows 11
  build 10.0.22621.2338 or later.
* https://learn.microsoft.com/defender-endpoint/microsoft-defender-endpoint-antivirus-performance-mode
  -- performance mode runs only on a trusted Dev Drive and needs real-time
  protection on; ``Set-MpPreference -PerformanceModeStatus Enabled``;
  ``Get-MpPreference`` reports ``PerformanceModeStatus`` as ``1`` when
  enabled and ``0`` when disabled (the reverse of the Intune value).
  Measured on the user's PC as well (claunch-gb7db FACT comment):
  ``Get-MpComputerStatus`` has no such value.

``fsutil devdrv query`` prints localized prose, not a code. One sentence is
confirmed from a real machine: the Korean "신뢰할 수 있는 개발자 볼륨입니다"
(the user's PC, a trusted Dev Drive). The English sentences and the Korean
"not a developer volume" sentence are unconfirmed -- the documentation shows
no sample output. Anything that matches none of them is ``unknown`` with the
first output line, so an unrecognized wording never reads as "no".
"""

from __future__ import annotations

import locale
import os
import re
import subprocess
from pathlib import PureWindowsPath
from typing import Callable, Optional

#: Seconds the read-only ``fsutil`` query may take before it counts as unknown.
QUERY_TIMEOUT = 5.0

#: The encodings fsutil's piped output is tried in, in order. A Windows
#: console program writes a pipe in the console code page (CP949 on a Korean
#: Windows), not UTF-8 (claunch-gb7db review). UTF-8 goes first because a
#: CP949 Hangul byte sequence almost never decodes as strict UTF-8; ``oem``
#: exists only on Windows and is skipped where it is unknown.
DECODE_CANDIDATES = ("utf-8", "oem", None)  # None: the locale's preferred encoding

DEV_DRIVE_DOC = "https://learn.microsoft.com/windows/dev-drive/"
PERFORMANCE_MODE_DOC = (
    "https://learn.microsoft.com/defender-endpoint/"
    "microsoft-defender-endpoint-antivirus-performance-mode"
)
EXCLUSION_DOC = (
    "https://support.microsoft.com/windows/"
    "add-an-exclusion-to-windows-security-811816c0-4dfd-af4a-47e4-c301afe13b26"
)

#: Output sentences of ``fsutil devdrv query <X>:`` meaning a trusted Dev Drive.
_TRUSTED = (
    re.compile(r"\bis a trusted developer volume\b", re.IGNORECASE),
    re.compile(r"신뢰할 수 있는 개발자 볼륨입니다"),
)
#: ... meaning the volume is not a Dev Drive at all.
_NOT_DEV_DRIVE = (
    re.compile(r"\bis not a developer volume\b", re.IGNORECASE),
    re.compile(r"개발자 볼륨이 아닙니다"),
)


def windows() -> bool:
    """The host test, alone so a test can take either branch on any host."""
    return os.name == "nt"


def drive_of(resolved: str) -> Optional[str]:
    """``"F:"`` for a root on drive F, or ``None`` (UNC share, no drive)."""
    drive = PureWindowsPath(resolved).drive
    if len(drive) == 2 and drive[1] == ":" and drive[0].isalpha():
        return drive[0].upper() + ":"
    return None


def ps_quote(text: str) -> str:
    """``text`` as a PowerShell single-quoted literal.

    Inside single quotes PowerShell expands nothing (``$``, backtick, spaces
    stay literal); the one character that needs care is ``'`` itself, which
    is written twice.
    """
    return "'" + text.replace("'", "''") + "'"


def windows_path(resolved: str) -> str:
    """``resolved`` in backslash form, the way the Windows tools print it."""
    return str(PureWindowsPath(resolved))


def classify(output: str) -> str:
    """``trusted`` / ``no`` / ``unknown`` from ``fsutil devdrv query`` text."""
    if any(p.search(output) for p in _TRUSTED):
        return "trusted"
    if any(p.search(output) for p in _NOT_DEV_DRIVE):
        return "no"
    return "unknown"


Runner = Callable[..., subprocess.CompletedProcess]


def decode_output(raw, candidates=None) -> str:
    """``raw`` (fsutil's stdout or stderr bytes) as text.

    ``candidates`` defaults to :data:`DECODE_CANDIDATES`, read at call time.
    Each candidate is tried strictly; ``None`` stands for
    ``locale.getpreferredencoding(False)``, and a codec this host does not
    have (``oem`` off Windows) is skipped. When none decodes, UTF-8 with
    replacement characters -- the sentence then matches nothing and the
    state is ``unknown``, never ``no``.
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for name in DECODE_CANDIDATES if candidates is None else candidates:
        try:
            return raw.decode(name or locale.getpreferredencoding(False))
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def query_dev_drive(drive: Optional[str], run: Optional[Runner] = None) -> dict:
    """Whether ``drive`` is a trusted Dev Drive, read with ``fsutil devdrv query``.

    Answers ``{"state": "trusted" | "no" | "unknown", "detail": str}``.
    C: is answered without asking: the documentation says it cannot be a
    Dev Drive. A failure to run, a timeout, a non-zero exit (the query may
    need an elevated prompt on some machines) and unrecognized output are
    all ``unknown`` -- never ``no``.
    """
    if drive is None:
        return {"state": "unknown", "detail": "the root has no drive letter"}
    if drive == "C:":
        return {"state": "no", "detail": "C: cannot be a Dev Drive"}
    run = run or subprocess.run
    try:
        proc = run(
            ["fsutil", "devdrv", "query", drive],
            capture_output=True,
            timeout=QUERY_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unknown", "detail": f"fsutil did not run: {exc}"}
    output = decode_output(proc.stdout) + decode_output(proc.stderr)
    first = next((line.strip() for line in output.splitlines() if line.strip()), "")
    if proc.returncode != 0:
        return {"state": "unknown", "detail": f"fsutil exit {proc.returncode}: {first}"}
    return {"state": classify(output), "detail": first}


def commands(resolved: str, drive: Optional[str]) -> dict:
    """Every command the card shows, with the root filled in.

    When the root has no drive letter, the drive-letter commands carry the
    placeholder ``<drive>:`` for the user to fill in.
    """
    path = ps_quote(windows_path(resolved))
    letter = drive or "<drive>:"
    return {
        "devdrv_query": f"fsutil devdrv query {letter}",
        "devdrv_trust": f"fsutil devdrv trust {letter}",
        "perf_get": "Get-MpPreference | Select-Object PerformanceModeStatus",
        "perf_set": "Set-MpPreference -PerformanceModeStatus Enabled",
        "rtp_get": "Get-MpComputerStatus | Select-Object RealTimeProtectionEnabled",
        "config_line": f'test_output_dir: "{letter}/t"',
        "exclusion_add": f"Add-MpPreference -ExclusionPath {path}",
        "exclusion_get": "Get-MpPreference | Select-Object -ExpandProperty ExclusionPath",
        "exclusion_remove": f"Remove-MpPreference -ExclusionPath {path}",
    }


def windows_block(resolved: str, run: Optional[Runner] = None) -> dict:
    """The ``windows`` field of GET /api/test-output-dir for root ``resolved``."""
    drive = drive_of(resolved)
    return {
        "path": windows_path(resolved),
        "drive": drive,
        "dev_drive": query_dev_drive(drive, run),
        "commands": commands(resolved, drive),
        "docs": {
            "dev_drive": DEV_DRIVE_DOC,
            "performance_mode": PERFORMANCE_MODE_DOC,
            "exclusion": EXCLUSION_DOC,
        },
    }
