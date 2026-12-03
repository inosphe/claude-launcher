"""tools/pending_verdict.py -- the engine's green path at the round boundary.

The command is the whole judgement a ``do: run`` step needs to move a
finished ``pending_tests`` row to green without an agent turn
(claunch-vrlus). These tests fix the verdicts it must never confuse:

* a receipt whose tree is the row's tip and whose ``new_failures`` is empty
  is green -- including the common case of a *nonzero* exit code, because
  the exit code alone is not the verdict (a run that fails only on
  preexisting failures exits 1 and is green);
* new failures are red;
* ``ran: false`` or a human skip is skip -- not a measurement, never green;
* a receipt for another tree is stale (the row is relaunched, not trusted);
* no receipt, unreadable receipt, or an unreadable tip is unknown, and every
  one of those still exits 0 so the agent's fallback branch can stand.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import pending_verdict as pv  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A one-commit repository; the tip's tree is what a receipt must record."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "one")
    return repo


def _tip(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _tip_tree(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD^{tree}")


def _receipt(tmp_path: Path, **fields) -> str:
    body = {"kind": "changed_tests", "tree": fields.pop("tree", None),
            "counts": fields.pop("counts", {"passed": 10, "failed": 0}),
            "new_failures": fields.pop("new_failures", []),
            "exit_code": fields.pop("exit_code", 0)}
    body.update(fields)
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def _done(tmp_path: Path, code: int) -> str:
    path = tmp_path / "run.exit"
    path.write_text(f"{code}\n", encoding="utf-8")
    return str(path)


def _judge(repo: Path, tmp_path: Path, **kw):
    args = {"branch": "s1-x", "done": _done(tmp_path, kw.pop("code", 0)),
            "receipt": "", "tip": _tip(repo), "cwd": str(repo)}
    args.update(kw)
    return pv.judge(**args)


def test_a_green_receipt_on_the_tips_tree_is_green_even_with_exit_one(repo, tmp_path):
    """A run that failed only on preexisting failures exits 1 and is green."""
    receipt = _receipt(tmp_path, tree=_tip_tree(repo), exit_code=1,
                       counts={"passed": 2400, "failed": 2})
    out = _judge(repo, tmp_path, receipt=receipt, code=1)
    assert (out["verdict"], out["new_failed"], out["tip_match"]) == ("green", 0, True)
    assert out["branch"] == "s1-x", "the queue key must ride along (parent condition 1)"
    assert out["receipt"] == receipt


def test_new_failures_are_red(repo, tmp_path):
    receipt = _receipt(tmp_path, tree=_tip_tree(repo), new_failures=["a", "b"])
    out = _judge(repo, tmp_path, receipt=receipt, code=1)
    assert (out["verdict"], out["new_failed"]) == ("red", 2)


def test_counts_without_a_new_failures_key_are_read_conservatively(repo, tmp_path):
    """No ``new_failures`` in the receipt: a failing count is not green."""
    receipt = _receipt(tmp_path, tree=_tip_tree(repo), new_failures=None,
                       counts={"passed": 3, "failed": 4})
    # new_failures: None is a JSON null -- not a list, so the count decides
    out = _judge(repo, tmp_path, receipt=receipt, code=1)
    assert out["verdict"] == "red" and out["new_failed"] == 4


def test_a_human_skip_is_skip_not_green(repo, tmp_path):
    receipt = _receipt(tmp_path, tree=_tip_tree(repo), ran=False,
                       human_verdict={"verdict": "skip", "by": "user"})
    out = _judge(repo, tmp_path, receipt=receipt)
    assert (out["verdict"], out["human_verdict"]) == ("skip", "skip")


def test_ran_false_is_skip_even_without_a_verdict(repo, tmp_path):
    receipt = _receipt(tmp_path, tree=_tip_tree(repo), ran=False)
    assert _judge(repo, tmp_path, receipt=receipt)["verdict"] == "skip"


def test_a_receipt_for_another_tree_is_stale(repo, tmp_path):
    other = "0" * 40
    receipt = _receipt(tmp_path, tree=other)
    out = _judge(repo, tmp_path, receipt=receipt)
    assert out["verdict"] == "stale" and out["tip_match"] is False
    assert out["tree"] == other and out["tip_tree"] == _tip_tree(repo)


def test_no_receipt_or_no_done_is_unknown(repo, tmp_path):
    out = _judge(repo, tmp_path)
    assert (out["verdict"], out["code"]) == ("unknown", 0)
    assert "no receipt" in out["why"]


def test_an_unreadable_receipt_is_unknown(repo, tmp_path):
    bad = tmp_path / "receipt.json"
    bad.write_text("{not json", encoding="utf-8")
    out = _judge(repo, tmp_path, receipt=str(bad))
    assert out["verdict"] == "unknown" and "not JSON" in out["why"]


def test_an_unknown_tip_leaves_the_judgement_to_the_agent(repo, tmp_path):
    receipt = _receipt(tmp_path, tree=_tip_tree(repo))
    out = _judge(repo, tmp_path, receipt=receipt, tip="deadbeef")
    assert (out["verdict"], out["tip_match"]) == ("unknown", None)


def test_the_absent_field_the_engine_prints_reads_as_missing(repo, tmp_path):
    """``str(None)`` reaches argv as "None" -- it must not be a path."""
    out = _judge(repo, tmp_path, receipt="None", done="None", code=0)
    assert out["verdict"] == "unknown" and out["receipt"] == "None"


def test_the_command_always_exits_zero(tmp_path, repo, capsys):
    """Parent condition 3: a fallback branch needs the step to survive."""
    assert pv.main(["--branch", "b", "--receipt", str(tmp_path / "missing.json")]) == 0
    line = capsys.readouterr().out.strip()
    assert json.loads(line)["verdict"] == "unknown"


# -- receipts as changed_tests actually writes them (claunch-vrlus) -----------
#
# These fixtures are copied verbatim from real runs under
# ~/.claude-launcher/sweeps/<job>/changed/: hand-built dicts hid the defect
# below, because the shapes differ in ways nobody guessed --
#
#   sampling   failures: []   counts: {"passed": 970}   (no new_failures,
#                                                        no counts.failed)
#   partial    failures: [<already failing on the base>]  new_failures: []
#   sampling   failures: [...]  new_failures: [...]      (a red run)
#
# The sampling shape made every receipt read ``unknown`` (the tree matched,
# the run was green, but there was no failure count to read), and an unknown
# is a fallback -- silently quiet. So the green path could never have stood.

DATA = Path(__file__).resolve().parent / "data" / "pending_verdict"


def _real_receipt(name: str) -> dict:
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


def _judge_real(repo, tmp_path, name: str, monkeypatch):
    """Judge a real receipt against its own tree.

    The git side is stubbed: these tests are about reading the receipt, and
    the trees it names belong to commits this repository does not have.
    """
    receipt = _real_receipt(name)
    monkeypatch.setattr(pv, "_tip_tree", lambda tip, cwd: receipt["tree"])
    return pv.judge(branch="s1-x", done=_done(tmp_path, receipt.get("exit_code", 0)),
                    receipt=str(DATA / f"{name}.json"), tip="0" * 40,
                    cwd=str(repo))


def test_a_real_sampling_receipt_is_green(repo, tmp_path, monkeypatch):
    """The shape on disk: ``failures: []`` and no failure count at all."""
    out = _judge_real(repo, tmp_path, "sampling-green", monkeypatch)
    assert (out["verdict"], out["new_failed"], out["tip_match"]) == ("green", 0, True)


def test_a_real_partial_receipt_with_only_preexisting_failures_is_green(repo, tmp_path, monkeypatch):
    """``new_failures: []`` with a failing count: the failures are the base's."""
    out = _judge_real(repo, tmp_path, "partial-preexisting", monkeypatch)
    assert (out["verdict"], out["new_failed"]) == ("green", 0)


def test_a_real_receipt_with_new_failures_is_red(repo, tmp_path, monkeypatch):
    out = _judge_real(repo, tmp_path, "sampling-red", monkeypatch)
    assert out["verdict"] == "red" and out["new_failed"] == 1


# -- measure: a preview receipt is fresh by its base (claunch-dkoie) ---------
#
# ``tools/preview_land.py`` measures the *landing tree*: the merge of the
# row's tip onto its target, in a scratch worktree. That tree is a merge
# result, so the targeted rule (receipt tree == row tip tree) would call every
# preview stale. Freshness is the target instead: the entry calculation
# recorded the target tip it measured against, the receipt records the base
# it merged onto, and a moved target between them makes the preview stale.

BASE_TIP = "b" * 40
OTHER_TIP = "c" * 40


def _preview_receipt(tmp_path, **fields) -> str:
    """The shape ``preview_land`` files: a landing merge tree plus ``base``."""
    body = {"kind": "preview_land", "tree": "a" * 40, "base": BASE_TIP,
            "counts": {"passed": 10, "failed": 0}, "new_failures": []}
    body.update(fields)
    path = tmp_path / "preview.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def test_a_preview_receipt_is_green_by_its_base_not_its_tree(repo, tmp_path):
    """The merge tree differs from the tip's tree -- and that is fine."""
    receipt = _preview_receipt(tmp_path)
    out = pv.judge(branch="b", done=_done(tmp_path, 0), receipt=receipt,
                   tip=_tip(repo), cwd=str(repo), measure="preview",
                   target_tip=BASE_TIP)
    assert (out["verdict"], out["measure"]) == ("green", "preview")
    assert out["tip_match"] is None, "preview must not compare tip trees"
    assert out["tree"] == "a" * 40


def test_a_preview_whose_target_moved_is_stale(repo, tmp_path):
    receipt = _preview_receipt(tmp_path)
    out = pv.judge(branch="b", done=_done(tmp_path, 0), receipt=receipt,
                   tip=_tip(repo), cwd=str(repo), measure="preview",
                   target_tip=OTHER_TIP)
    assert out["verdict"] == "stale"
    assert "target moved" in out["why"] and BASE_TIP[:12] in out["why"]


def test_a_preview_without_its_freshness_axis_is_unknown(repo, tmp_path):
    receipt = _preview_receipt(tmp_path)
    # the row lost the target tip (an entry calculation that failed)
    out = pv.judge(branch="b", done=_done(tmp_path, 0), receipt=receipt,
                   tip=_tip(repo), cwd=str(repo), measure="preview", target_tip="")
    assert out["verdict"] == "unknown" and "target_tip" in out["why"]
    # the receipt carried no base
    no_base = _preview_receipt(tmp_path, base="")
    out = pv.judge(branch="b", done=_done(tmp_path, 0), receipt=no_base,
                   tip=_tip(repo), cwd=str(repo), measure="preview",
                   target_tip=BASE_TIP)
    assert out["verdict"] == "unknown" and "no base" in out["why"]


def test_a_preview_with_new_failures_is_red(repo, tmp_path):
    receipt = _preview_receipt(tmp_path, new_failures=["t::a"])
    out = pv.judge(branch="b", done=_done(tmp_path, 0), receipt=receipt,
                   tip=_tip(repo), cwd=str(repo), measure="preview",
                   target_tip=BASE_TIP)
    assert (out["verdict"], out["new_failed"]) == ("red", 1)


def _receipts_dir(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "receipts"
    directory.mkdir(exist_ok=True)
    import changed_tests  # noqa: PLC0415 - the tool's directory, as pv reads it
    monkeypatch.setattr(changed_tests, "receipts_dir", lambda repo: directory)
    return directory


def _filed(directory: Path, tree: str, **fields) -> Path:
    body = {"tree": tree, "base": BASE_TIP, "counts": {"passed": 3, "failed": 0},
            "new_failures": [], "finished_at": "2026-12-02T00:00:00Z"}
    body.update(fields)
    path = directory / f"{tree}-1.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_a_preview_receipt_is_found_from_the_logs_landing_tree(repo, tmp_path, monkeypatch):
    """A deferred row carries no receipt yet; the runner's log names the
    tree it measured, and the receipt is filed under that tree."""
    tree = "d" * 40
    directory = _receipts_dir(tmp_path, monkeypatch)
    filed = _filed(directory, tree)
    done = tmp_path / "preview-launch.exit"
    done.write_text("0\n", encoding="utf-8")
    (tmp_path / "preview-launch.log").write_text(
        "landing tree: " + "e" * 40 + "\n... rerun ...\nlanding tree: " + tree + "\n",
        encoding="utf-8")
    out = pv.judge(branch="b", done=str(done), receipt="", tip=_tip(repo),
                   cwd=str(repo), measure="preview", target_tip=BASE_TIP)
    assert out["receipt"] == str(filed)
    assert out["verdict"] == "green"


@pytest.mark.parametrize("new_failures,verdict", [([], "green"), (["t::x"], "red")])
def test_a_deferred_previews_receipt_is_found_from_the_tree_beside_the_runner_done(
    repo, tmp_path, monkeypatch, new_failures, verdict
):
    """claunch-az237.8.4: a deferred preview's done file is the runner's
    ``window-defer/<grant>.done`` with no launch log beside it, and the
    workflow's rows measure with ``--worktree`` (no ref). The finish step names
    the landing tree beside the done file, for a green and a red run alike, and
    a ref an earlier measurement left is not consulted."""
    tree = "f" * 40
    directory = _receipts_dir(tmp_path, monkeypatch)
    body = {"new_failures": new_failures, "counts": {"passed": 3, "failed": len(new_failures)}}
    filed = _filed(directory, tree, **body)
    _git(repo, "update-ref", "refs/claunch/preview/b", _tip(repo))
    done = tmp_path / "window-defer" / "grant-1.done"
    done.parent.mkdir()
    done.write_text("0\n" if not new_failures else "1\n", encoding="utf-8")
    kw = dict(branch="b", done=str(done), receipt="", tip=_tip(repo), cwd=str(repo),
              measure="preview", target_tip=BASE_TIP)
    assert pv.judge(**kw)["verdict"] == "unknown"
    Path(str(done) + ".tree").write_text(tree + "\n", encoding="ascii")
    out = pv.judge(**kw)
    assert out["receipt"] == str(filed)
    assert out["verdict"] == verdict


def test_a_targeted_receipt_is_found_by_the_tip_tree(repo, tmp_path, monkeypatch):
    """The direct path's receipt is filed under the tip tree; with no measure
    (an old row) the same lookup keeps the previous behaviour."""
    tree = _tip_tree(repo)
    directory = _receipts_dir(tmp_path, monkeypatch)
    filed = _filed(directory, tree, base="")
    done = tmp_path / "targeted-launch.exit"
    done.write_text("0\n", encoding="utf-8")
    for measure in ("targeted", ""):
        out = pv.judge(branch="b", done=str(done), receipt="", tip=_tip(repo),
                       cwd=str(repo), measure=measure)
        assert out["receipt"] == str(filed), measure
        assert (out["verdict"], out["tip_match"]) == ("green", True), measure
