"""The non-pytest-project pack reaches sessions of non-pytest workspaces.

2026-11-17: a gds6 session (root ``package.json``, node:test suites) ran its
tests outside the machine test window. The pack that says how to take the
window for such commands was opt-in and was in no opening. The daemon now
adds it when the workspace's root says it tests without pytest.
"""

from __future__ import annotations

from claude_launcher import prompt_packs
from claude_launcher.daemon import session_reminder


def _ws(tmp_path, *files):
    ws = tmp_path / "ws"
    ws.mkdir()
    for name in files:
        (ws / name).write_text("{}\n", encoding="utf-8")
    return ws


def test_root_marker_detects_a_non_pytest_workspace(tmp_path):
    assert prompt_packs.non_pytest_marker(None) is None
    assert prompt_packs.non_pytest_marker(_ws(tmp_path)) is None
    ws = tmp_path / "ws"
    (ws / "package.json").write_text("{}", encoding="utf-8")
    assert prompt_packs.non_pytest_marker(ws) == "package.json"


def test_a_glob_marker_counts(tmp_path):
    ws = _ws(tmp_path)
    (ws / "Game.uproject").write_text("{}", encoding="utf-8")
    assert prompt_packs.non_pytest_marker(ws) == "Game.uproject"


def test_a_nested_marker_does_not_count(tmp_path):
    ws = _ws(tmp_path)
    (ws / "tests" / "fixtures").mkdir(parents=True)
    (ws / "tests" / "fixtures" / "package.json").write_text("{}", encoding="utf-8")
    assert prompt_packs.non_pytest_marker(ws) is None


def test_detected_for_names_the_marker(tmp_path):
    ws = _ws(tmp_path, "Cargo.toml")
    found = prompt_packs.detected_for(ws, doc={})
    assert list(found) == [prompt_packs.NON_PYTEST]
    assert "Cargo.toml" in found[prompt_packs.NON_PYTEST]


def test_config_stating_the_pack_false_turns_the_rule_off(tmp_path):
    ws = _ws(tmp_path, "package.json")
    doc = {"prompt_packs": {"default_packs": {prompt_packs.NON_PYTEST: False}}}
    assert prompt_packs.detected_for(ws, doc=doc) == {}


def test_choose_adds_the_detected_pack_with_its_reason(tmp_path):
    ws = _ws(tmp_path, "package.json")
    detected = prompt_packs.detected_for(ws, doc={})
    recs, required = prompt_packs.choose(
        ws, [], ["worker"], mapping={"worker": ["role-worker"]}, detected=detected)
    assert [r["id"] for r in recs] == ["role-worker", prompt_packs.NON_PYTEST]
    assert required == {"role-worker": ["worker"]}
    rec = recs[1]
    assert rec["source"] == prompt_packs.PACKAGE
    assert "package.json" in rec["detected"]
    assert "required_by" not in rec and "ticked" not in rec
    header = prompt_packs.opening([rec]).splitlines()[1]
    assert header.startswith(f"# claunch prompt pack: {prompt_packs.NON_PYTEST} -- ")
    assert "package.json at its root" in header


def test_a_ticked_pack_keeps_its_tick_reason(tmp_path):
    ws = _ws(tmp_path, "package.json")
    detected = prompt_packs.detected_for(ws, doc={})
    recs, _ = prompt_packs.choose(ws, [prompt_packs.NON_PYTEST], [], detected=detected)
    assert len(recs) == 1
    assert recs[0]["ticked"] is True
    assert "detected" not in recs[0]


def test_an_installed_copy_wins_and_carries_no_package_reason(tmp_path):
    ws = _ws(tmp_path, "package.json")
    prompt_packs.install(ws, prompt_packs.NON_PYTEST)
    detected = prompt_packs.detected_for(ws, doc={})
    recs, _ = prompt_packs.choose(ws, [], [], detected=detected)
    assert [r["id"] for r in recs] == [prompt_packs.NON_PYTEST]
    assert "source" not in recs[0] and "detected" not in recs[0]


def test_reminder_line_says_why(tmp_path):
    ws = _ws(tmp_path, "go.mod")
    recs, _ = prompt_packs.choose(ws, [], [], detected=prompt_packs.detected_for(ws, doc={}))

    class Sdef:
        name = ""
        prompt_packs = recs

    entries = session_reminder.pack_entries(Sdef())
    assert entries[0]["detected"].endswith("go.mod at its root")
