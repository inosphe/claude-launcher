"""improv-worker-v2's round report (claunch-1uvx5.6).

User decisions: the report is written by a quick-fork of the driver (it keeps
the driver's conversation) instead of a freshly spawned child; it is written
while the round waits for its landing; and the landing-status line is filled
after the round closes by a mechanical step that never rewrites the page.

These tests pin the three halves: the definition's shape (where the two
``invoke`` calls and the stamp stand), the procedure itself, and
``claunch report stamp``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_launcher import cli, reports
from claude_launcher.cflow2 import layers


def _chart():
    return layers.load("improv-worker-v2", None)


def _by_label(chart, label):
    found = [n for n in chart.nodes.values() if n.label == label]
    assert len(found) == 1, (label, [n.id for n in found])
    return found[0]


def _siblings(chart, node):
    parent = chart.node(node.parent)
    return [chart.node(k).label or chart.node(k).id for k in parent.get("children")]


# -- the definition ----------------------------------------------------------


def test_the_report_starts_right_after_the_landing_request_and_does_not_block():
    chart = _chart()
    early = _by_label(chart, "round-report-early")
    assert early.type == "invoke"
    assert early.get("procedure") == "improv-round-report-v2"
    assert early.get("async") == "round_report_job"
    assert early.get("mode") == "auto"  # a quick-fork when one can stand
    assert early.bind == "round_report"
    assert early.get("with_")["phase"] == {"lit": "landing-wait"}
    order = _siblings(chart, early)
    i = order.index("round-report-early")
    # after the request went out and the leader was nudged, before the wait
    assert order[i - 1] == "landing-nudge"
    assert order[i + 1] == "landing-watch-loop"


def test_the_round_awaits_the_report_only_after_the_landing_is_confirmed():
    chart = _chart()
    wait = _by_label(chart, "round-report-early-wait")
    assert wait.type == "await"
    assert wait.get("of") == ["round_report_job"]
    assert wait.get("seconds") == 1800
    assert "timeout" in wait.on  # a slow report never fails the round
    early = _by_label(chart, "round-report-early")
    assert wait.parent == early.parent  # the handle's own block
    order = [chart.node(k) for k in chart.node(wait.parent).get("children")]
    labels = [n.label or n.id for n in order]
    j = labels.index("round-report-early-wait")
    assert labels.index("landing-watch-loop") < j
    # confirm-landed and landing-status are calls (scopes) right before it
    assert [n.get("proc") for n in order[j - 2:j]] == ["confirm-landed", "landing-status"]


def test_a_round_without_a_page_writes_one_after_wrapup_then_stamps_it():
    chart = _chart()
    write = _by_label(chart, "round-report-write")
    assert write.type == "cond"
    fallback = _by_label(chart, "round-report")
    assert fallback.type == "invoke" and fallback.get("async") is None
    assert fallback.get("procedure") == "improv-round-report-v2"
    assert fallback.get("with_")["phase"] == {"lit": "after-wrapup"}
    stamp = _by_label(chart, "round-report-stamp")
    assert stamp.type == "wait"
    assert stamp.get("probe") == ["claunch", "report", "stamp", "--from-run"]
    assert stamp.get("undecided_max") == 1
    assert {"undecidable", "timeout"} <= set(stamp.on)
    order = _siblings(chart, write)
    # claunch-smufv: the report stands before the three wrapup calls and the
    # stamp follows them.
    assert order.index("round-report-write") + 1 == order.index("category-refresh")
    assert order.index("round-report-stamp") - 1 == order.index("glossary-post")


def test_each_round_starts_with_an_empty_page_path_and_its_start_time():
    chart = _chart()
    reset = _by_label(chart, "round-report-reset")
    start = _by_label(chart, "round-start-mark")
    assert (reset.bind, start.bind) == ("round_report", "round_start")
    assert reset.get("proc") == start.get("proc") == "round-report-mark"
    order = _siblings(chart, reset)
    assert order.index("round-blocked-reset") < order.index("round-report-reset")


def test_the_wrapup_report_is_kept_for_the_stamp():
    import yaml

    from claude_launcher.cflow2 import frontend

    path = Path(frontend.__file__).parent.parent / "workflows" / "v2" / "improv-worker-v2.yaml"
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader=frontend._Loader)
    body = doc["procedures"]["worker-round"]["body"]
    assert {"seq": ["wrapup"], "bind": "round_close"} in body
    assert "report" not in (doc.get("routing_slots") or {})


def test_the_report_procedure_is_forkable_and_returns_the_page():
    chart = layers.load("improv-round-report-v2", None)
    assert chart.kind == "procedure"
    assert (chart.meta or {}).get("forkable") is True or getattr(chart, "forkable", False)
    write = _by_label(chart, "write")
    text = " ".join(write.get("prompt").split())
    assert "`round-report` 스킬을 연다" in text
    assert "--session <원세션>" in text  # a fork files under the driver's name
    assert "data-claunch-landing" in text
    assert "다시 돌리지 않는다" in text


# -- claunch report stamp ----------------------------------------------------

PAGE = (
    "<!doctype html><html><head><title>r</title></head><body>"
    "<h1>판정</h1><p data-claunch-landing>착지 상태: 확인 전</p>"
    + "<p>본문.</p>" * 40
    + "</body></html>"
)


def _page(session="s1", body=PAGE) -> Path:
    path = reports.target(session, "claunch-x1")
    path.write_text(body, encoding="utf-8")
    return path


def test_stamp_replaces_only_the_marked_element(home):
    path = _page()
    before = path.read_text(encoding="utf-8")
    assert reports.stamp_landing(path, "착지 상태: master에 머지됨 (abc123def456)") == "replaced"
    after = path.read_text(encoding="utf-8")
    assert "<p data-claunch-landing>착지 상태: master에 머지됨 (abc123def456)</p>" in after
    assert after.replace("master에 머지됨 (abc123def456)", "확인 전") == before
    # again: the same element, overwritten, never a second line
    reports.stamp_landing(path, "착지 상태: 보류")
    assert path.read_text(encoding="utf-8").count("data-claunch-landing") == 1


def test_stamp_inserts_the_line_into_a_page_without_the_element(home):
    path = _page(body=PAGE.replace("<p data-claunch-landing>착지 상태: 확인 전</p>", ""))
    assert reports.stamp_landing(path, "착지 상태: <차단>") == "inserted"
    text = path.read_text(encoding="utf-8")
    assert "<body><p data-claunch-landing>착지 상태: &lt;차단&gt;</p>" in text.replace("\n", "")


def test_stamp_refuses_a_file_outside_the_report_store(home, tmp_path):
    stray = tmp_path / "20261130T000000Z-claunch-x1.html"
    stray.write_text(PAGE, encoding="utf-8")
    with pytest.raises(reports.ReportError, match="not in the report store"):
        reports.stamp_landing(stray, "착지 상태: x")


def test_stamp_from_run_reads_the_probe_environment(home, monkeypatch, capsys):
    path = _page()
    monkeypatch.setenv("CFLOW_DATA_ROUND_REPORT", json.dumps({"path": str(path), "bytes": 1}))
    monkeypatch.setenv("CFLOW_DATA_ROUND_CLOSE", json.dumps(
        {"summary": "s", "issues": [], "landing": "master에 머지됨 (0123456789ab)"}))
    assert cli.main(["report", "stamp", "--from-run"]) == 0
    assert "착지 상태: master에 머지됨 (0123456789ab)" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("report_env, close_env", [
    ({"path": ""}, {"landing": "x"}),           # the round wrote no page
    ({"ok": False, "reason": "r"}, {"landing": "x"}),  # the callee failed
    (None, {"landing": "x"}),
    ({"path": "/nonexistent/20261130T000000Z-a.html"}, {"landing": "x"}),
])
def test_stamp_with_nothing_to_stamp_exits_3_never_1(home, monkeypatch, report_env, close_env):
    # 1 is "not yet" to a wait probe and would poll the same answer again
    if report_env is None:
        monkeypatch.delenv("CFLOW_DATA_ROUND_REPORT", raising=False)
    else:
        monkeypatch.setenv("CFLOW_DATA_ROUND_REPORT", json.dumps(report_env))
    monkeypatch.setenv("CFLOW_DATA_ROUND_CLOSE", json.dumps(close_env))
    assert cli.main(["report", "stamp", "--from-run"]) == 3


def test_stamp_without_a_landing_sentence_exits_3(home, monkeypatch):
    path = _page()
    monkeypatch.setenv("CFLOW_DATA_ROUND_REPORT", json.dumps({"path": str(path)}))
    monkeypatch.setenv("CFLOW_DATA_ROUND_CLOSE", json.dumps({"summary": "s"}))
    assert cli.main(["report", "stamp", "--from-run"]) == 3
