"""Verify items of a milestone (claunch-hj97k.1).

``integrate --verify`` writes the items on ``MILESTONE MERGED``; an old
``- unverified:`` text reads as one visual item; ``verify list|record|waive``
read and close them. The item id is ``<scope>:<merge sha, 7>:v<n>`` and does
not move when a second ``MILESTONE MERGED`` lands on the scope.
"""
from __future__ import annotations

import argparse
import json

import pytest

from claude_launcher import cli_milestone, milestone
from test_milestone import (BOTH_PASS, NAME, FakeBoard, _integrate,  # noqa: F401
                            git, milestone_board, repo)

M1 = "a" * 40
M2 = "b" * 40
HEAD = "c" * 40


def _merged(merge, *, unverified="", verify=()):
    return milestone._merged_text(base="d" * 40, worker="e" * 40, merge=merge,
                                  branch="milestone/shelter-M1", was="f" * 40,
                                  assignee="w1", unverified=unverified,
                                  verify=[milestone.parse_verify(v) for v in verify])


def merged_board(**kw):
    """s1 closed with one MILESTONE MERGED (two verify items); s2 open."""
    b = milestone_board(scopes=("s1", "s2"))
    b.rows["s1"]["status"] = "closed"
    b.comment("s1", "허용 파일: ignored, not a DESIGN comment")
    b.comment("s1", "DESIGN run1 @ base\n허용 파일: Source/Foo.cpp, Source/Bar/")
    b.comment("s1", _merged(M1, **(kw or {"verify": (
        "PIE 시작 화면 :: automation:Proj.Smoke.Boot",
        "적 스폰 수::dump:ue-dump spawns")})))
    return b


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #

def test_a_verify_value_parses_into_what_kind_and_arg():
    assert milestone.parse_verify("PIE 시작 :: automation:Proj.Smoke.Boot") == {
        "what": "PIE 시작", "kind": "automation", "arg": "Proj.Smoke.Boot"}
    assert milestone.parse_verify("UI 배치::visual") == {
        "what": "UI 배치", "kind": "visual", "arg": ""}
    # The first '::' before a known kind splits: a command's own '::' stays.
    assert milestone.parse_verify("덤프::dump:ue Foo::Bar")["arg"] == "ue Foo::Bar"


@pytest.mark.parametrize("bad", ["no separator", "::visual", "x::automation",
                                 "x::dump:", "x::visual:extra", "x::screenshot"])
def test_a_malformed_verify_value_is_refused(bad):
    with pytest.raises(milestone.MilestoneError):
        milestone.parse_verify(bad)


def test_integrate_refuses_a_malformed_item_before_writing(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    before = len(b.writes())
    with pytest.raises(milestone.MilestoneError, match="--verify"):
        _integrate(b, repo, BOTH_PASS, verify=["no separator"])
    assert len(b.writes()) == before
    assert b.rows["s1"]["status"] == "open"


def test_integrate_writes_the_items_on_milestone_merged(repo):
    b = milestone_board()
    milestone.assign(b, NAME, "s1", "w1")
    out = _integrate(b, repo, BOTH_PASS,
                     verify=["PIE 시작 :: automation:Proj.Smoke.Boot", "HUD::visual"])
    assert out["result"] == "merged"
    assert out["verify"] == ["PIE 시작 :: automation:Proj.Smoke.Boot", "HUD :: visual"]
    note = b.rows["s1"]["comments"][-1]
    assert note.startswith("MILESTONE MERGED")
    assert "- verify: PIE 시작 :: automation:Proj.Smoke.Boot" in note
    assert "- verify: HUD :: visual" in note
    items = milestone.verify_items(b, NAME)
    assert [i["id"] for i in items] == [f"s1:{out['merge'][:7]}:v1",
                                        f"s1:{out['merge'][:7]}:v2"]
    assert items[0]["merge"] == out["merge"] and items[0]["state"] == "open"


# --------------------------------------------------------------------------- #
# reading: ids, the old --unverified text
# --------------------------------------------------------------------------- #

def test_an_unverified_text_reads_as_one_visual_item():
    # A comment written before verify items existed (sz-m1's), multi-line.
    b = merged_board(unverified="컴파일 — 이 머신에 cmake 없음\n셰이더 확인 못 함")
    [item] = milestone.verify_items(b, NAME)
    assert item["id"] == f"s1:{M1[:7]}:v1"
    assert item["kind"] == "visual" and item["source"] == "unverified"
    assert item["what"] == "컴파일 — 이 머신에 cmake 없음 셰이더 확인 못 함"


def test_item_ids_stay_put_when_a_second_merged_comment_lands():
    b = merged_board()
    first = [i["id"] for i in milestone.verify_items(b, NAME)]
    assert first == [f"s1:{M1[:7]}:v1", f"s1:{M1[:7]}:v2"]
    milestone.record_verify(b, NAME, first[0], "passed", head=HEAD, evidence="ok")
    # A re-integration (or a _recover re-call) writes another record.
    b.comment("s1", _merged(M2, unverified="새 화면", verify=("다른 것::visual",)))
    items = {i["id"]: i for i in milestone.verify_items(b, NAME, everything=True)}
    assert set(items) == {*first, f"s1:{M2[:7]}:v1", f"s1:{M2[:7]}:v2"}
    assert items[first[0]]["state"] == "verified"
    assert items[first[1]]["what"] == "적 스폰 수"


def test_list_shows_open_items_only_unless_all():
    b = merged_board()
    ids = [i["id"] for i in milestone.verify_items(b, NAME)]
    milestone.record_verify(b, NAME, ids[0], "passed", head=HEAD, evidence="ok")
    assert [i["id"] for i in milestone.verify_items(b, NAME)] == [ids[1]]
    assert len(milestone.verify_items(b, NAME, everything=True)) == 2


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #

def test_a_passed_check_closes_the_item_once():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    out = milestone.record_verify(b, NAME, item, "passed", head=HEAD, evidence="green")
    assert out["state"] == "verified" and not out["repeat"]
    assert b.rows["s1"]["comments"][-1].startswith(f"PLAY VERIFIED @ {HEAD}: {item}")
    n = len(b.writes())
    again = milestone.record_verify(b, NAME, item, "passed", head=HEAD[:12], evidence="x")
    assert again["repeat"] and len(b.writes()) == n


def test_a_failed_check_records_play_uncounted_and_makes_a_follow_up():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[1]
    out = milestone.record_verify(b, NAME, item["id"], "failed", head=HEAD,
                                  evidence="spawns=0 (expected 4)")
    fu = out["followup"]
    assert out["state"] == "failed" and out["counted"] == 0 and out["deferred"] is False
    row = b.rows[fu]
    assert row["parent"] == "E"
    assert milestone.LABEL_DIRECT in row["labels"]
    assert f"play-of:{item['id']}" in row["labels"]
    for text in (item["id"], "s1", "spawns=0 (expected 4)", "적 스폰 수", HEAD):
        assert text in row["description"]
    # The scope's allowlist is the follow-up's, read by integrate.
    assert milestone.allowlist_of(b, fu) == ["Source/Foo.cpp", "Source/Bar/"]
    assert fu in b.rows["check"]["blocked_by"]
    note = b.rows["s1"]["comments"][-1]
    assert note.startswith(f"PLAY FAILED: @ {HEAD} {item['id']}")
    assert f"- followup: {fu}" in note
    assert milestone.failures(b, "s1") == {"counted": 0, "unreachable": 0, "play": 1,
                                           "repeated": 0, "retracted": 0}
    [listed] = [i for i in milestone.verify_items(b, NAME) if i["id"] == item["id"]]
    assert listed["state"] == "failed" and listed["open"] and listed["followups"] == [fu]


def test_play_failures_never_defer_the_scope():
    b = merged_board()
    b.rows["s1"]["status"] = "closed"
    for i in range(4):
        out = milestone.record_failure(b, NAME, "s1", "play", f"@ {i}", limit=2)
        assert out["deferred"] is False
    assert b.rows["s1"]["status"] == "closed"


def test_the_same_failure_at_the_same_head_makes_nothing_new():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    first = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    n = len(b.writes())
    again = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    assert again["repeat"] and again["followup"] == first["followup"]
    assert len(b.writes()) == n
    milestone.record_verify(b, NAME, item, "passed", head="2" * 40, evidence="green")
    assert item not in [i["id"] for i in milestone.verify_items(b, NAME)]


def test_a_failure_at_another_head_reuses_the_open_follow_up():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    first = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red 1")
    made = [c for c in b.calls if c[0] == "create"]
    again = milestone.record_verify(b, NAME, item, "failed", head="1" * 40, evidence="red 2")
    assert again["reused"] is True and again["repeat"] is False
    assert again["followup"] == first["followup"]
    assert [c for c in b.calls if c[0] == "create"] == made
    note = b.rows[first["followup"]]["comments"][-1]
    assert note.startswith(f"PLAY FAILED again @ {'1' * 40}: {item}") and "red 2" in note
    assert b.rows["s1"]["comments"][-1].startswith(f"PLAY FAILED: @ {'1' * 40} {item}")
    assert milestone.failures(b, "s1")["play"] == 2
    assert b.rows["check"]["blocked_by"].count(first["followup"]) == 1


def test_a_failure_on_a_landed_milestone_is_refused():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    b.comment("E", f"{milestone.ON_MASTER}\n- master: {'9' * 40}")
    before = len(b.writes())
    with pytest.raises(milestone.MilestoneError, match="on master already"):
        milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    assert len(b.writes()) == before
    # Recording a pass is still allowed: it only writes on the item's scope.
    out = milestone.record_verify(b, NAME, item, "passed", head=HEAD, evidence="ok")
    assert out["state"] == "verified"


def test_a_retry_after_a_partial_failure_reuses_the_labelled_follow_up(monkeypatch):
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]

    def broken(*a, **k):
        raise milestone.MilestoneError("board went away")
    real = milestone.record_failure
    monkeypatch.setattr(milestone, "record_failure", broken)
    with pytest.raises(milestone.MilestoneError, match="went away"):
        milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    made = [c for c in b.calls if c[0] == "create"]
    assert len(made) == 1
    monkeypatch.setattr(milestone, "record_failure", real)
    again = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    assert again["reused"] is True
    assert [c for c in b.calls if c[0] == "create"] == made
    assert b.rows["s1"]["comments"][-1].endswith(f"- followup: {again['followup']}")


def test_a_failure_after_the_follow_up_closed_makes_a_new_one():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    first = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red 1")
    b.rows[first["followup"]]["status"] = "closed"
    again = milestone.record_verify(b, NAME, item, "failed", head="1" * 40, evidence="red 2")
    assert again["reused"] is False and again["followup"] != first["followup"]
    assert b.rows[again["followup"]]["status"] == "open"
    [listed] = [i for i in milestone.verify_items(b, NAME) if i["id"] == item]
    assert listed["followups"] == [first["followup"], again["followup"]]


def test_a_failure_with_no_allowlist_needs_paths_and_writes_nothing_first():
    b = merged_board()
    b.rows["s1"]["comments"] = [c for c in b.rows["s1"]["comments"]
                                if not c.startswith("DESIGN")]
    item = milestone.verify_items(b, NAME)[0]["id"]
    n = len(b.writes())
    with pytest.raises(milestone.MilestoneError, match="--paths"):
        milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red")
    assert len(b.writes()) == n
    out = milestone.record_verify(b, NAME, item, "failed", head=HEAD, evidence="red",
                                  paths=["Source/Baz.cpp"])
    assert milestone.allowlist_of(b, out["followup"]) == ["Source/Baz.cpp"]


@pytest.mark.parametrize("kw,match", [
    ({"result": "missing"}, "passed or failed"),
    ({"head": "not-a-sha"}, "--head"),
    ({"evidence": "  "}, "--evidence"),
])
def test_record_refuses_what_it_cannot_record(kw, match):
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    args = {"result": "passed", "head": HEAD, "evidence": "ok", **kw}
    n = len(b.writes())
    with pytest.raises(milestone.MilestoneError, match=match):
        milestone.record_verify(b, NAME, item, args.pop("result"), **args)
    assert len(b.writes()) == n


def test_an_unknown_item_is_refused():
    b = merged_board()
    for bad in ("s1:v1", f"s1:{M2[:7]}:v1", f"s2:{M1[:7]}:v1"):
        with pytest.raises(milestone.MilestoneError):
            milestone.record_verify(b, NAME, bad, "passed", head=HEAD, evidence="ok")


def test_evidence_from_a_file_is_its_tail(tmp_path):
    f = tmp_path / "play.log"
    f.write_text("\n".join(f"line {i}" for i in range(100)), encoding="utf-8")
    text = milestone.evidence_text(str(f))
    assert "line 99" in text and "line 59" not in text and str(f) in text
    assert milestone.evidence_text("just words") == "just words"


# --------------------------------------------------------------------------- #
# waive and the CLI
# --------------------------------------------------------------------------- #

def test_a_waived_item_is_closed_and_cannot_be_recorded():
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    out = milestone.waive_verify(b, NAME, item, why="화면 없이 확인됨", by="yu")
    assert out["waived"]
    assert b.rows["s1"]["comments"][-1] == f"PLAY WAIVED: {item} (by yu): 화면 없이 확인됨"
    assert item not in [i["id"] for i in milestone.verify_items(b, NAME)]
    assert milestone.waive_verify(b, NAME, item, why="x", by="yu")["waived"] is False
    with pytest.raises(milestone.MilestoneError, match="waived"):
        milestone.record_verify(b, NAME, item, "passed", head=HEAD, evidence="ok")
    with pytest.raises(milestone.MilestoneError, match="--why"):
        milestone.waive_verify(b, NAME, item, why=" ", by="yu")


def _cli(argv, monkeypatch, board):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: board)
    parser = argparse.ArgumentParser()
    cli_milestone.register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["milestone", *argv])
    return args.func(args)


def test_waive_is_refused_to_an_agent_by_the_permissions_table(monkeypatch, capsys):
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    monkeypatch.setenv("CLAUNCH_SESSION", "s1433-ab")
    n = len(b.writes())
    code = _cli(["verify", "waive", item, "--spec", NAME, "--why", "x", "--by", "yu",
                 "--json"], monkeypatch, b)
    assert code == cli_milestone.WAIVE_REFUSED == 9
    assert len(b.writes()) == n
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "milestone.verify.waive" in out["error"]


def test_waive_from_a_persons_shell_writes(monkeypatch, capsys):
    b = merged_board()
    item = milestone.verify_items(b, NAME)[0]["id"]
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    code = _cli(["verify", "waive", item, "--spec", NAME, "--why", "x", "--by", "yu"],
                monkeypatch, b)
    assert code == 0 and b.rows["s1"]["comments"][-1].startswith("PLAY WAIVED")


def test_record_and_list_are_open_to_an_agent(monkeypatch, capsys):
    b = merged_board()
    monkeypatch.setenv("CLAUNCH_SESSION", "s1433-ab")
    assert _cli(["verify", "list", "--spec", NAME, "--json"], monkeypatch, b) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["open"] == 2
    item = listed["items"][0]["id"]
    assert _cli(["verify", "record", item, "--spec", NAME, "--result", "passed",
                 "--head", HEAD, "--evidence", "green", "--json"], monkeypatch, b) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["state"] == "verified"
    assert f"(by s1433-ab)" in b.rows["s1"]["comments"][-1].splitlines()[0]


# --------------------------------------------------------------------------- #
# confirm warns about open items and never refuses (claunch-hj97k.2)
# --------------------------------------------------------------------------- #

def confirm_board(**kw):
    """merged_board with every scope closed: the check can be requested."""
    b = merged_board(**kw)
    b.rows["s2"]["status"] = "closed"
    return b


def _requests(b):
    return [t for t in b.rows["check"]["comments"] if t.startswith("CONFIRM REQUESTED")]


def test_open_items_warn_on_the_request_and_do_not_refuse_it():
    b = confirm_board()
    ids = [i["id"] for i in milestone.verify_items(b, NAME)]
    out = milestone.request_confirm(b, NAME, HEAD)
    assert out["requested"] is True
    play = out["play"]
    assert set(play) == {"state", "open", "items", "scopes", "heads", "line"}
    assert (play["state"], play["open"], play["scopes"], play["heads"]) == \
        ("open", 2, ["s1"], [])
    assert [i["id"] for i in play["items"]] == ids
    assert play["items"][0] == {"id": ids[0], "scope": "s1", "what": "PIE 시작 화면",
                                "method": "automation:Proj.Smoke.Boot", "state": "open"}
    assert play["line"] == (f"- play: open 2 (s1) {ids[0]} PIE 시작 화면 "
                            f"[automation:Proj.Smoke.Boot]; {ids[1]} 적 스폰 수 "
                            "[dump:ue-dump spawns]")
    assert _requests(b)[-1].split("\n")[2] == play["line"]


def test_a_waived_item_leaves_the_warning_and_a_failed_one_stays_in_it():
    b = confirm_board()
    ids = [i["id"] for i in milestone.verify_items(b, NAME)]
    milestone.waive_verify(b, NAME, ids[0], why="화면 없이 확인됨", by="yu")
    milestone.record_verify(b, NAME, ids[1], "failed", head=HEAD, evidence="red",
                            paths=["Source/Foo.cpp"])
    # The failure made a follow-up scope; close it so the check can be asked.
    for r in b.rows.values():
        if r.get("parent") == "E" and r["id"] not in ("s1", "s2", "check"):
            r["status"] = "closed"
    play = milestone.request_confirm(b, NAME, HEAD)["play"]
    assert (play["state"], play["open"]) == ("open", 1)
    assert [(i["id"], i["state"]) for i in play["items"]] == [(ids[1], "failed")]
    assert play["line"].endswith("[dump:ue-dump spawns] (failed)")


def test_every_item_passed_names_the_heads_it_passed_on():
    b = confirm_board()
    ids = [i["id"] for i in milestone.verify_items(b, NAME)]
    milestone.record_verify(b, NAME, ids[0], "passed", head=M2, evidence="ok")
    milestone.record_verify(b, NAME, ids[1], "passed", head=HEAD, evidence="ok")
    play = milestone.request_confirm(b, NAME, HEAD)["play"]
    assert (play["state"], play["open"], play["items"], play["heads"]) == \
        ("passed", 0, [], [M2, HEAD])
    assert play["line"] == f"- play: passed @ {M2}, {HEAD}"


@pytest.mark.parametrize("waive_all", [False, True])
def test_no_item_or_only_waived_ones_reads_not_run(waive_all):
    b = confirm_board(unverified="") if not waive_all else confirm_board()
    if not waive_all:
        b.rows["s1"]["comments"] = [t for t in b.rows["s1"]["comments"]
                                    if not t.startswith("MILESTONE MERGED")]
    for i in milestone.verify_items(b, NAME):
        milestone.waive_verify(b, NAME, i["id"], why="x", by="yu")
    play = milestone.request_confirm(b, NAME, HEAD)["play"]
    assert (play["state"], play["open"], play["line"]) == ("not-run", 0, "- play: not-run")


def test_a_long_item_list_is_cut_on_the_line_and_whole_in_the_object():
    b = confirm_board(verify=[f"동작 {n} :: visual" for n in range(5)])
    play = milestone.request_confirm(b, NAME, HEAD)["play"]
    assert play["open"] == 5 and len(play["items"]) == 5
    assert play["line"].count(":: ") == 0 and play["line"].count("[visual]") == 3
    assert play["line"].endswith("; 외 2개")


def _card(b):
    return milestone.check_request(b, NAME, read_heads=lambda planner, mode: {
        "integration_head": HEAD, "master_head": M2, "error": ""})


def test_the_card_shows_the_request_time_play_and_the_play_now():
    b = confirm_board()
    ids = [i["id"] for i in milestone.verify_items(b, NAME)]
    milestone.request_confirm(b, NAME, HEAD)
    for item in ids:  # the verifier passes both at the same HEAD after the request
        milestone.record_verify(b, NAME, item, "passed", head=HEAD, evidence="ok")
    assert milestone.request_confirm(b, NAME, HEAD)["requested"] is False
    rec = _card(b)
    assert rec["requested_play"]["state"] == "open"
    assert rec["requested_play"]["line"].startswith("open 2 (s1) ")
    assert (rec["play_now"]["state"], rec["play_now"]["heads"]) == ("passed", [HEAD])


def test_a_request_made_before_play_lines_reads_no_state():
    b = confirm_board()
    b.comment("check", f"CONFIRM REQUESTED @ {HEAD}\n- build: build not run (x)")
    rec = _card(b)
    assert rec["requested_play"] == {"state": "", "line": ""}
    assert rec["play_now"]["state"] == "open"


def test_confirm_cli_warns_and_carries_the_play_object(monkeypatch, capsys):
    b = confirm_board()
    assert _cli(["confirm", "--spec", NAME, "--head", HEAD], monkeypatch, b) == 0
    text = capsys.readouterr().out
    assert "- play: open 2 (s1)" in text and "warning: 2 verify item(s) still open" in text
    assert _cli(["confirm", "--spec", NAME, "--head", HEAD, "--json"], monkeypatch, b) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["requested"] is False
    assert (out["play"]["state"], out["play"]["open"]) == ("open", 2)
