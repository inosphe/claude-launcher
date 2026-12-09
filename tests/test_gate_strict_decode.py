"""The gates read git's output as strict UTF-8 (claunch-sw8kg).

``errors="replace"`` turned bytes that are not UTF-8 into U+FFFD, and the
result parsed: a ref, a path or a SHA list with a replacement character in it
went on to be compared and judged as if git had said it. Strict decoding has
two failure shapes, and both must come back as "could not ask", never as an
answer:

* Windows: ``communicate()`` decodes in a reader thread; the thread dies on
  the bytes and ``run`` returns with ``stdout`` None and the real exit code.
* POSIX: ``communicate()`` decodes after reading and ``run`` raises
  :class:`UnicodeDecodeError`.

Each test replaces ``subprocess.run`` in the gate module with one shape and
reads what the gate's own wrapper returns.
"""

from __future__ import annotations

import subprocess as sp
from pathlib import Path

import pytest

from claude_launcher.gates import integration_target, landed_check, merge_ready
from claude_launcher.gates import review_marker

_DECODE = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


def _dead_reader(argv, **kwargs):
    return sp.CompletedProcess(argv, 0, stdout=None, stderr="fatal: last line\n")


def _raises(argv, **kwargs):
    raise _DECODE


def _strict(seen):
    def run(argv, **kwargs):
        seen.append(kwargs)
        return sp.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    return run


GIT_WRAPPERS = [
    pytest.param(landed_check, lambda: landed_check._git(Path("."), "rev-parse", "HEAD"),
                 id="landed_check"),
    pytest.param(merge_ready, lambda: merge_ready._git(Path("."), "rev-parse", "HEAD"),
                 id="merge_ready"),
    pytest.param(review_marker, lambda: review_marker._git(".", "rev-parse", "HEAD"),
                 id="review_marker"),
]


@pytest.mark.parametrize("module, call", GIT_WRAPPERS)
def test_the_git_wrapper_decodes_strict_utf8(monkeypatch, module, call):
    seen = []
    monkeypatch.setattr(module.subprocess, "run", _strict(seen))
    call()
    assert seen[0].get("encoding") == "utf-8"
    assert "errors" not in seen[0]


@pytest.mark.parametrize("module, call", GIT_WRAPPERS)
@pytest.mark.parametrize("shape", [_dead_reader, _raises], ids=["stdout-none", "raises"])
def test_undecodable_output_is_a_failed_call(monkeypatch, module, call, shape):
    monkeypatch.setattr(module.subprocess, "run", shape)
    proc = call()
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "not utf-8" in proc.stderr


def test_the_dead_reader_reason_names_the_exit_and_stderr(monkeypatch):
    monkeypatch.setattr(merge_ready.subprocess, "run", _dead_reader)
    proc = merge_ready._git(Path("."), "log")
    assert "exit 0" in proc.stderr and "fatal: last line" in proc.stderr


def test_review_marker_ancestry_is_not_answered_from_unreadable_output(monkeypatch):
    # 127 is neither "is an ancestor" (0) nor "is not" (1): the runner raises.
    monkeypatch.setattr(review_marker.subprocess, "run", _raises)
    with pytest.raises(LookupError):
        review_marker.ancestor_runner(".")("a", "b")


def test_merge_ready_resolve_is_none_on_unreadable_output(monkeypatch):
    monkeypatch.setattr(merge_ready.subprocess, "run", _dead_reader)
    assert merge_ready._resolve(Path("."), "HEAD") is None


def test_merge_ready_toplevel_is_none_on_unreadable_output(monkeypatch):
    seen = []
    monkeypatch.setattr(merge_ready.subprocess, "run", _strict(seen))
    merge_ready._cwd_toplevel()
    assert seen[0].get("encoding") == "utf-8" and "errors" not in seen[0]
    monkeypatch.setattr(merge_ready.subprocess, "run", _dead_reader)
    assert merge_ready._cwd_toplevel() is None


@pytest.mark.parametrize("shape", [_dead_reader, _raises], ids=["stdout-none", "raises"])
def test_an_unreadable_upstream_is_not_the_default_target(monkeypatch, shape):
    monkeypatch.setattr(integration_target.subprocess, "run", shape)
    with pytest.raises(integration_target.UnreadableUpstream):
        integration_target.integration_target(".", "feature")


def test_integration_target_decodes_strict_utf8(monkeypatch):
    seen = []
    monkeypatch.setattr(integration_target.subprocess, "run", _strict(seen))
    assert integration_target.integration_target(".", "feature") == ("ok", "upstream")
    assert seen[0].get("encoding") == "utf-8" and "errors" not in seen[0]


def test_a_missing_upstream_is_still_the_default(monkeypatch):
    def none(argv, **kwargs):
        return sp.CompletedProcess(argv, 128, stdout="", stderr="fatal: no upstream\n")
    monkeypatch.setattr(integration_target.subprocess, "run", none)
    assert integration_target.integration_target(".", "feature") == (
        integration_target.DEFAULT_TARGET, integration_target.DEFAULT)


def test_merge_ready_reports_an_unreadable_upstream_as_cannot_tell(monkeypatch, capsys):
    def unreadable(repo, branch):
        raise integration_target.UnreadableUpstream("not utf-8")
    monkeypatch.setattr(merge_ready, "_target", unreadable)
    monkeypatch.setattr(merge_ready, "_resolve_repo", lambda *a, **k: (Path("."), "named"))
    monkeypatch.setattr(merge_ready, "_resolve", lambda repo, rev: "a" * 40)
    code = merge_ready.main(["--branch", "HEAD"])
    assert code == merge_ready.CANNOT_TELL
    assert "cannot tell: not utf-8" in capsys.readouterr().err
