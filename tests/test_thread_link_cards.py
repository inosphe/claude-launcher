"""The gds6 page link card (claunch-qssy1): the address list, the route
check, the stored card and its text form, the links a read attaches, the
gds6 status adapter and the clock that tells the poster when it is answered.

The HTTP route and the MCP tool are measured in test_threads_api.py and
test_threads_mcp.py; the pane's card in tests/web/threadslinkcard_check.js."""

import io
import json
import urllib.parse

import pytest

from claude_launcher import planner_http, store, thread_link_cards as tlc
from claude_launcher.daemon import link_card_clock as lcc
from claude_launcher.threads import store as S

SERVER = "http://127.0.0.1:8888"
ROUTE = "#/frames/f1?tab=delivery&decision=impl.44b7e02213e3"


# -- the address list ------------------------------------------------------------

def test_a_string_entry_is_one_address_and_a_list_holds_several():
    table = {SERVER: "https://relay.example/t/gds6/"}
    assert planner_http.public_addresses(SERVER, table) == [
        {"name": "relay.example", "url": "https://relay.example/t/gds6"}]
    table = {SERVER: [{"name": "LAN", "url": "https://yusanghyun-d06:8443/t/gds6"},
                      "https://relay.example/t/gds6",
                      {"name": "dup", "url": "https://relay.example/t/gds6/"},
                      {"name": "creds", "url": "https://u:p@relay.example/x"},
                      {"name": "ftp", "url": "ftp://relay.example/x"},
                      42]}
    assert planner_http.public_addresses(SERVER, table) == [
        {"name": "LAN", "url": "https://yusanghyun-d06:8443/t/gds6"},
        {"name": "relay.example", "url": "https://relay.example/t/gds6"}]
    assert planner_http.public_for(SERVER, table) == "https://yusanghyun-d06:8443/t/gds6"


def test_without_an_entry_a_public_server_is_its_own_address_and_a_loopback_one_has_none():
    assert planner_http.public_addresses("https://gds6.example.com", {}) == [
        {"name": "gds6.example.com", "url": "https://gds6.example.com"}]
    assert planner_http.public_addresses(SERVER, {}) == []
    assert planner_http.public_addresses(SERVER, {SERVER: []}) == []
    assert planner_http.public_for(SERVER, {}) == ""


def test_the_live_setting_is_read_and_frame_links_take_its_first_address(monkeypatch):
    from claude_launcher import milestone_gds6
    from claude_launcher.daemon import fleet_status
    monkeypatch.setattr(store, "daemon_config", lambda: {"fleet_planner_public": {
        SERVER: [{"name": "LAN", "url": "https://lan.example/t/gds6"}, {"name": "r", "url": "https://r.example"}]}})
    assert fleet_status._default_public_for(SERVER) == "https://lan.example/t/gds6"
    assert milestone_gds6._public_for(SERVER) == "https://lan.example/t/gds6"
    assert fleet_status.frame_link(fleet_status._default_public_for(SERVER), "ws", "f1") == \
        "https://lan.example/t/gds6/w/ws/plane/#/frames/f1"


def test_a_plane_link_joins_the_address_workspace_and_route():
    assert planner_http.plane_link("https://r.example/t/gds6/", "shelter-zero", ROUTE) == \
        "https://r.example/t/gds6/w/shelter-zero/plane/" + ROUTE
    assert planner_http.plane_link("", "ws", ROUTE) == ""
    assert planner_http.plane_link("https://r.example", "ws", "/frames/x") == ""


# -- the card's form ---------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "https://evil.example/#/x", "//evil.example/#/x", "/w/ws/plane/#/x", "#/frames/../../admin",
    "#/frames/%2e%2e/x", "#//evil", "#/a\\b", "#/a b", "#/a\"b", "#/a<b", "frames/f1", "", "#/a%zz",
    "#/" + "a" * 600])
def test_a_route_that_leaves_the_planner_screen_is_refused(path):
    with pytest.raises(S.ThreadError):
        S.link_route(path)


def test_a_route_keeps_its_query_and_drops_a_plane_prefix():
    assert S.link_route(ROUTE) == ROUTE
    assert S.link_route("/plane/#/frames/f1?tab=delivery") == "#/frames/f1?tab=delivery"
    assert S.link_route(" #/pending-values ") == "#/pending-values"
    assert S.link_route("#/ui-design?draft=d-1") == "#/ui-design?draft=d-1"


def test_the_card_needs_a_workspace_and_names_only_its_fields():
    with pytest.raises(S.ThreadError, match="workspace is required"):
        S.link_card({"path": ROUTE, "title": "t"})
    with pytest.raises(S.ThreadError, match="not a workspace"):
        S.link_card({"workspace": "../x", "path": ROUTE, "title": "t"})
    with pytest.raises(S.ThreadError, match="has no field url"):
        S.link_card({"workspace": "ws", "path": ROUTE, "title": "t", "url": "https://x"})
    with pytest.raises(S.ThreadError, match="waiting_session"):
        S.link_card({"workspace": "ws", "path": ROUTE, "title": "t", "waiting_session": "s1@other"})
    card = S.link_card({"workspace": "ws", "path": ROUTE, "title": " 결정\n하나 ", "question": "앞점 연장?",
                        "decision": "impl.44b7e02213e3", "waiting_session": "s1433-ce", "worker": ""})
    assert card == {"workspace": "ws", "path": ROUTE, "title": "결정 하나", "question": "앞점 연장?",
                    "decision": "impl.44b7e02213e3", "waiting_session": "s1433-ce"}


def test_the_text_form_is_enough_to_answer_from_a_terminal():
    card = S.link_card({"workspace": "shelter-zero", "path": ROUTE, "title": "결정",
                        "question": "앞점 연장?", "recommendation": "extend-front-point",
                        "scope_id": "sc-1", "scope_title": "전투", "waiting": "w3의 cmd 설계가 기다림"})
    body = S.link_card_body("리드", card)
    assert body.startswith("리드\n\n**[gds6 링크] 결정**")
    for want in ("- 범위: sc-1 전투", "- 질문: 앞점 연장?", "- 추천: extend-front-point",
                 "- 대기 중: w3의 cmd 설계가 기다림", "/w/shelter-zero/plane/" + ROUTE):
        assert want in body, want


# -- the store ---------------------------------------------------------------------

def _store(tmp_path):
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    tid = st.open("s1", "s1", "gds6")["thread"]["id"]
    return st, tid


def test_a_posted_card_is_kept_listed_while_open_and_its_state_recorded(tmp_path):
    st, tid = _store(tmp_path)
    res = st.post("s1", tid, "리드", link={"workspace": "ws", "path": ROUTE, "title": "결정"})
    msg = res["message"]
    assert msg["data"] == {"link_card": {"workspace": "ws", "path": ROUTE, "title": "결정", "lead": "리드"}}
    assert "/w/ws/plane/" + ROUTE in msg["body"]
    rows = st.open_link_cards()
    assert [(r["thread"], r["seq"], r["poster"]) for r in rows] == [(tid, msg["seq"], "s1")]
    st.set_link_state(msg["seq"], {"status": "waiting"})
    assert st.open_link_cards()[0]["card"]["state"] == {"status": "waiting"}
    st.set_link_state(msg["seq"], {"status": "answered"})
    assert st.open_link_cards() == [], "a final card is no longer read"
    with pytest.raises(S.ThreadError, match="one card"):
        st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "t"},
                work={"items": [{"title": "x", "state": "todo"}]})


def test_a_card_in_a_closed_thread_is_not_read(tmp_path):
    st, tid = _store(tmp_path)
    st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})
    st.set_status("s1", tid, "closed")
    assert st.open_link_cards() == []


# -- the links a read attaches -------------------------------------------------------

def test_a_read_attaches_every_address_or_says_why_there_is_none(monkeypatch):
    monkeypatch.setattr(tlc, "server_for", lambda ws, wait=0.0: (SERVER, "") if ws == "ws" else (None, "no block"))
    monkeypatch.setattr(store, "daemon_config", lambda: {"fleet_planner_public": {
        SERVER: [{"name": "LAN", "url": "https://lan.example/t/gds6"}, {"name": "relay", "url": "https://r.example"}]}})
    msgs = [{"data": {"link_card": {"workspace": "ws", "path": ROUTE, "title": "t"}}},
            {"data": {"link_card": {"workspace": "other", "path": ROUTE, "title": "t"}}},
            {"data": {"work_report": {"items": []}}}, {"body": "plain"}]
    tlc.attach_links(msgs)
    assert msgs[0]["data"]["link_card"]["links"] == [
        {"name": "LAN", "url": "https://lan.example/t/gds6/w/ws/plane/" + ROUTE},
        {"name": "relay", "url": "https://r.example/w/ws/plane/" + ROUTE}]
    assert msgs[1]["data"]["link_card"]["links"] == [] and msgs[1]["data"]["link_card"]["why"] == "no block"
    assert "links" not in msgs[2]["data"]["work_report"] and msgs[3] == {"body": "plain"}
    monkeypatch.setattr(store, "daemon_config", lambda: {})
    m = [{"data": {"link_card": {"workspace": "ws", "path": ROUTE, "title": "t"}}}]
    tlc.attach_links(m)
    assert m[0]["data"]["link_card"]["links"] == [] and "fleet_planner_public" in m[0]["data"]["link_card"]["why"]


# -- the status adapter --------------------------------------------------------------

class FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def getcode(self):
        return 200


def test_the_status_read_batches_the_routes_and_skips_unknown_cards():
    seen = []

    def opener(req, timeout):
        seen.append(req.full_url)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)["address"]
        cards = [{"ok": True, "address": q[0], "kind": "decision", "status": "answered",
                  "answer": {"option": "extend-front-point", "label": "앞점 연장", "by": "person:u"},
                  "answered_at": "2026-12-18T07:00:00Z", "reason": None},
                 {"ok": True, "address": q[1], "kind": "unknown"},
                 {"ok": True, "address": q[2], "kind": "delivery", "status": "odd"}]
        return FakeResp(json.dumps({"ok": True, "cards": cards}).encode())

    routes = [ROUTE, "#/pending-values", "#/frames/f2?tab=delivery"]
    got = tlc.read_states(SERVER, "ws", routes, opener=opener)
    assert len(seen) == 1 and seen[0].startswith(SERVER + "/w/ws/api/card-state?address=")
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(seen[0]).query)["address"] == [r[1:] for r in routes]
    assert got == {ROUTE: {"status": "answered", "kind": "decision", "answered_at": "2026-12-18T07:00:00Z",
                           "answer": {"option": "extend-front-point", "label": "앞점 연장", "by": "person:u"}}}
    assert tlc.read_states(SERVER, "ws", [], opener=opener) == {}


def test_the_notice_names_the_decision_and_the_answer_or_the_reason():
    card = {"decision": "impl.44b7e02213e3", "workspace": "ws", "path": ROUTE}
    text = tlc.notice_text(card, {"status": "answered", "answer": {"option": "extend-front-point"}}, "th-1")
    assert text.startswith("impl.44b7e02213e3 답함: extend-front-point")
    text = tlc.notice_text(card, {"status": "gone", "reason": "run closed"}, "th-1")
    assert text.startswith("impl.44b7e02213e3 사라짐: run closed") and "th-1" in text


# -- the clock -----------------------------------------------------------------------

def _clock(st, states, *, servers=None, told=None, reads=None, now=None, cfg=None):
    told = [] if told is None else told
    reads = [] if reads is None else reads

    def read(server, ws, routes):
        reads.append((server, ws, list(routes)))
        if isinstance(states, Exception):
            raise states
        return {r: states[r] for r in routes if r in states}

    def notify(session, key, text):
        told.append((session, key, text))
        return session != "gone-session"

    kw = {"clock": now} if now else {}
    return lcc.Clock(threads=st, server_for=lambda ws: ({"ws": SERVER} if servers is None else servers).get(ws), read=read,
                     notify=notify, cfg=cfg or {}, **kw), told, reads


def test_an_answer_is_recorded_and_told_once_to_the_poster_and_the_waiting_session(tmp_path):
    st, tid = _store(tmp_path)
    seq = st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정",
                                       "decision": "impl.44b7e02213e3",
                                       "waiting_session": "s1-w3"})["message"]["seq"]
    clock, told, reads = _clock(st, {ROUTE: {"status": "waiting", "kind": "decision"}})
    rec = clock.pass_once()
    assert rec["changed"] == 1 and told == []
    assert st.open_link_cards()[0]["card"]["state"]["status"] == "waiting"
    assert clock.pass_once()["changed"] == 0 and len(reads) == 2, "an unchanged state is not written again"
    answered = {"status": "answered", "kind": "decision", "answer": {"option": "extend-front-point"}}
    clock.read = lambda server, ws, routes: {ROUTE: answered}
    rec = clock.pass_once()
    assert [t[0] for t in told] == ["s1", "s1-w3"]
    assert told[0][2].startswith("impl.44b7e02213e3 답함: extend-front-point")
    assert rec["notified"] == 2
    entry = st.read(tid, reader="s1")["messages"][-1]
    assert entry["seq"] == seq and entry["data"]["link_card"]["state"]["status"] == "answered"
    assert entry["data"]["link_card"]["state"]["notified"] == ["s1", "s1-w3"]
    clock.pass_once()
    assert len(told) == 2, "an answered card is told once and not read again"


def test_gone_is_told_and_unknown_or_unreachable_changes_nothing(tmp_path):
    st, tid = _store(tmp_path)
    st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})
    clock, told, reads = _clock(st, {})
    assert clock.pass_once()["changed"] == 0 and told == []
    clock, told, reads = _clock(st, OSError("down"))
    rec = clock.pass_once()
    assert rec["unreachable"] == ["ws"] and rec["changed"] == 0
    clock, told, _ = _clock(st, {}, servers={})
    assert clock.pass_once()["read"] == 0, "a workspace with no server is not read"
    clock, told, _ = _clock(st, {ROUTE: {"status": "gone", "kind": "decision", "reason": "run closed"}})
    clock.pass_once()
    assert len(told) == 1 and "사라짐: run closed" in told[0][2]
    assert st.open_link_cards() == []


def test_a_card_older_than_the_give_up_time_is_no_longer_read(tmp_path):
    st, tid = _store(tmp_path)
    st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})
    import time as _t
    clock, told, reads = _clock(st, {}, now=lambda: _t.time() + 8 * 86400)
    rec = clock.pass_once()
    assert rec["gave_up"] == 1 and reads == [] and st.open_link_cards() == []


def test_a_batch_holds_at_most_fifty_routes(tmp_path):
    st, tid = _store(tmp_path)
    for i in range(55):
        st.post("s1", tid, "", link={"workspace": "ws", "path": f"#/frames/f{i}", "title": "t"})
    clock, told, reads = _clock(st, {})
    clock.pass_once()
    assert [len(r[2]) for r in reads] == [50, 5]


def test_the_settings_are_bounded():
    assert lcc.config({}) == {"enabled": True, "interval": 60.0, "give_up": 7 * 86400.0}
    c = lcc.config({"link_card_clock": False, "link_card_interval": 1, "link_card_give_up": 10 ** 9})
    assert c == {"enabled": False, "interval": lcc.MIN_INTERVAL, "give_up": lcc.MAX_GIVE_UP}
    assert lcc.config({"link_card_interval": "x"})["interval"] == lcc.TICK
    for k in ("link_card_clock", "link_card_interval", "link_card_give_up"):
        assert k in store.DAEMON_DEFAULTS
