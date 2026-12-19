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


RELAYS = [{"id": "relay1", "url": "wss://relay.inosphe.work", "token": "SECRET-1"},
          {"id": "relay-nc", "name": "", "url": "wss://yusanghyun-d06:8443/", "token": "SECRET-2"}]
RELAY_SERVER = "https://yusanghyun-d06:8443/t/gds6"


def test_a_relay_page_server_is_offered_at_every_configured_relay():
    got = planner_http.public_addresses(RELAY_SERVER, {}, RELAYS)
    assert got == [{"name": "yusanghyun-d06", "url": "https://yusanghyun-d06:8443/t/gds6"},
                   {"name": "relay.inosphe.work", "url": "https://relay.inosphe.work/t/gds6"}]
    assert "SECRET" not in json.dumps(got)
    assert planner_http.public_for(RELAY_SERVER, {}) == RELAY_SERVER
    ws = [{"url": "ws://lan.example:8080"}, {"url": "wss://relay.inosphe.work/"}]
    assert planner_http.public_addresses("http://lan.example:8080/t/gds6", {}, ws) == [
        {"name": "lan.example", "url": "http://lan.example:8080/t/gds6"},
        {"name": "relay.inosphe.work", "url": "https://relay.inosphe.work/t/gds6"}]
    assert [a["url"] for a in planner_http.public_addresses(
        "https://relay.inosphe.work:443/t/gds6", {}, RELAYS)][1:] == [
        "https://relay.inosphe.work/t/gds6", "https://yusanghyun-d06:8443/t/gds6"]


def test_table_entries_come_first_and_a_relay_url_already_listed_is_not_repeated():
    table = {RELAY_SERVER: [{"name": "LAN", "url": "https://10.0.0.5:8443/t/gds6"},
                            {"name": "outside", "url": "https://relay.inosphe.work/t/gds6/"}]}
    assert planner_http.public_addresses(RELAY_SERVER, table, RELAYS) == [
        {"name": "LAN", "url": "https://10.0.0.5:8443/t/gds6"},
        {"name": "outside", "url": "https://relay.inosphe.work/t/gds6"},
        {"name": "yusanghyun-d06", "url": "https://yusanghyun-d06:8443/t/gds6"}]


@pytest.mark.parametrize("server", [SERVER, "https://gds6.example.com", "https://other.example/t/gds6",
                                    "https://yusanghyun-d06:8443/x/gds6", "https://yusanghyun-d06:8443/t/"])
def test_a_server_that_is_no_relay_page_keeps_its_addresses(server):
    assert planner_http.public_addresses(server, {}, RELAYS) == planner_http.public_addresses(server, {}, [])


def test_the_live_relays_are_read_with_the_table(monkeypatch):
    monkeypatch.setattr(store, "daemon_config", lambda: {"relays": RELAYS})
    assert [a["url"] for a in planner_http.public_addresses(RELAY_SERVER)] == [
        RELAY_SERVER, "https://relay.inosphe.work/t/gds6"]
    monkeypatch.setattr(store, "daemon_config", lambda: {"relay": RELAYS[0]})
    assert [a["url"] for a in planner_http.public_addresses("https://relay.inosphe.work/t/gds6")] == [
        "https://relay.inosphe.work/t/gds6"]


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


# -- the cold server table (claunch-5ms4g) ------------------------------------------

import threading as _threading
import time as _time

from claude_launcher import thread_cards_gds6 as G


def test_a_cold_lookup_waits_for_the_first_build_and_a_built_table_answers_at_once():
    gate = _threading.Event()
    calls = []

    def build():
        calls.append(1)
        gate.wait(5)
        return {"ws": [SERVER]}

    table = G.ServerTable(build)
    assert table.cold
    _threading.Timer(0.3, gate.set).start()
    t0 = _time.monotonic()
    assert table.lookup("ws", wait=10) == (SERVER, "")
    assert 0.2 < _time.monotonic() - t0 < 5, "the cold lookup waited for the running build"
    t0 = _time.monotonic()
    assert table.lookup("ws", wait=10) == (SERVER, "")
    assert _time.monotonic() - t0 < 0.1 and len(calls) == 1, "a built table answers without a build"


def test_warm_starts_one_build_without_waiting_and_a_lookup_joins_it():
    gate = _threading.Event()
    calls = []

    def build():
        calls.append(1)
        gate.wait(5)
        return {"ws": [SERVER]}

    table = G.ServerTable(build)
    t0 = _time.monotonic()
    table.warm()
    table.warm()
    assert _time.monotonic() - t0 < 0.2, "warm does not wait for the build"
    _threading.Timer(0.2, gate.set).start()
    assert table.lookup("ws", wait=10) == (SERVER, "")
    assert len(calls) == 1, "the warm build and the lookup are one build"


def test_after_a_build_that_raised_the_next_cold_lookup_waits_for_the_new_build(caplog):
    outcomes = [RuntimeError("board unreadable"), "slow"]
    gate = _threading.Event()
    now = [1000.0]
    builds = []

    def build():
        builds.append(now[0])
        what = outcomes.pop(0)
        if isinstance(what, Exception):
            raise what
        gate.wait(5)
        return {"ws": [SERVER]}

    table = G.ServerTable(build, clock=lambda: now[0], backoff=30.0)
    with caplog.at_level("WARNING", logger="claunch.thread_cards_gds6"):
        server, why = table.lookup("ws", wait=5)
        assert server is None and "아직 읽지 못했다" in why and "다시 시도" in why
        _deadline = _time.monotonic() + 5
        while table._running is not None and _time.monotonic() < _deadline:
            _time.sleep(0.01)
        # within the backoff no build starts, and a cold lookup answers at once
        now[0] += 29
        t0 = _time.monotonic()
        assert table.lookup("ws", wait=5)[0] is None and _time.monotonic() - t0 < 1
        assert len(builds) == 1 and table._running is None, "no new build within the backoff"
    assert [r.getMessage() for r in caplog.records] == [
        "gds6 card server table: build failed: board unreadable"], "one line per failed build"
    now[0] += 2
    _threading.Timer(0.3, gate.set).start()
    assert table.lookup("ws", wait=10) == (SERVER, ""), "after the backoff a cold lookup waits for its build"
    assert len(builds) == 2


def test_warm_skips_a_daemon_with_no_registered_workspace(monkeypatch):
    kicked = []
    monkeypatch.setattr(G, "_board_dirs", lambda: [])
    monkeypatch.setattr(G.SERVERS, "warm", lambda: kicked.append(1))
    assert tlc.warm() is False and kicked == []
    monkeypatch.setattr(G, "_board_dirs", lambda: ["F:/repo"])
    assert tlc.warm() is True and kicked == [1]


def test_the_post_waits_longer_than_a_cold_build_and_the_client_longer_than_the_post():
    assert tlc.POST_COLD_WAIT >= 30, "a cold build measured 18.8 s for 12 boards"
    assert tlc.POST_CLIENT_TIMEOUT > tlc.POST_COLD_WAIT


def test_the_clock_warms_the_table_once_after_its_delay_even_when_disabled(tmp_path):
    import asyncio
    st, _tid = _store(tmp_path)
    warmed = []
    clock = lcc.Clock(threads=st, server_for=lambda ws: None, read=lambda *a: {}, notify=lambda *a: True,
                      cfg={"link_card_clock": False, "link_card_interval": 15}, initial=0.01,
                      warm=lambda: warmed.append(_time.monotonic()))

    async def go():
        clock.start()
        await asyncio.sleep(0.3)
        await clock.shutdown()

    asyncio.run(go())
    assert len(warmed) == 1
    assert lcc.INITIAL >= 20, "the warm-up waits for session restore"


def test_a_warm_that_raises_is_logged_and_the_clock_goes_on(tmp_path, caplog):
    import asyncio
    st, _tid = _store(tmp_path)
    passes = []

    class Threads:
        def open_link_cards(self):
            passes.append(1)
            return []

    def warm():
        raise RuntimeError("boards gone")

    clock = lcc.Clock(threads=Threads(), server_for=lambda ws: None, read=lambda *a: {},
                      notify=lambda *a: True, cfg={"link_card_clock": True}, initial=0.01, warm=warm)

    async def go():
        clock.start()
        await asyncio.sleep(0.3)
        await clock.shutdown()

    with caplog.at_level("WARNING", logger="claunch.daemon.link_card_clock"):
        asyncio.run(go())
    assert passes, "the first pass ran after the warm-up raised"
    assert [r.getMessage() for r in caplog.records] == [
        "link card: warming the gds6 server table failed: boards gone"]


# -- an open pane sees the new status (claunch-f2vpy) ---------------------------------

def test_a_status_change_moves_updated_at_and_a_same_status_write_does_not(tmp_path, monkeypatch):
    st, tid = _store(tmp_path)
    seq = st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})["message"]["seq"]
    stamps = iter(["2026-12-18T10:00:0%d+00:00" % i for i in range(1, 9)])
    monkeypatch.setattr(S, "_now", lambda: next(stamps))

    def row():
        t = st.read(tid, reader="s1")["thread"]
        return t["updated_at"], t["last_seq"]

    before = row()
    st.set_link_state(seq, {"status": "waiting"})
    waiting = row()
    assert waiting[0] != before[0] and waiting[1] == before[1], "a new status moves updated_at, not last_seq"
    st.set_link_state(seq, {"status": "waiting", "checked_at": "later"})
    assert row() == waiting, "the same status does not move it"
    st.set_link_state(seq, {"status": "answered", "answer": {"option": "x"}})
    answered = row()
    assert answered[0] != waiting[0] and answered[1] == before[1]
    st.set_link_state(seq, {"status": "answered", "answer": {"option": "x"}, "gave_up": True})
    assert row()[0] != answered[0], "giving up shows on the card too"


# -- a person's recheck (claunch-qssy1.2) --------------------------------------------

def test_a_recheck_reads_one_card_now_and_records_it_as_a_pass_does(tmp_path):
    st, tid = _store(tmp_path)
    mid = st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정",
                                       "decision": "impl.44b7e02213e3",
                                       "waiting_session": "s1-w3"})["message"]["id"]
    plain = st.post("s1", tid, "그냥 글")["message"]["id"]
    assert st.link_card_row(tid, plain) is None and st.link_card_row(tid, "m-nope") is None
    clock, told, reads = _clock(st, {ROUTE: {"status": "waiting", "kind": "decision"}})
    row = st.link_card_row(tid, mid)
    assert row["poster"] == "s1" and row["card"]["path"] == ROUTE
    assert clock.check_one(row, SERVER)["result"] == "changed"
    assert reads == [(SERVER, "ws", [ROUTE])], "one card, one read"
    assert clock.check_one(st.link_card_row(tid, mid), SERVER)["result"] == "unchanged"
    clock.read = lambda server, ws, routes: {ROUTE: {"status": "answered", "kind": "decision",
                                                     "answer": {"option": "extend-front-point"}}}
    out = clock.check_one(st.link_card_row(tid, mid), SERVER)
    assert out == {"result": "changed", "notified": 2}
    assert [t[0] for t in told] == ["s1", "s1-w3"], "the same notice a pass sends"
    assert st.open_link_cards() == []
    assert clock.check_one(st.link_card_row(tid, mid), SERVER)["result"] == "unchanged", \
        "a final card is still read on a press, and nothing is told again"
    assert len(told) == 2
    # an answered card that gds6 now calls gone: the status is recorded, and
    # the one-time notice is not sent again (s1433-bl's review of #2535)
    clock.read = lambda server, ws, routes: {ROUTE: {"status": "gone", "kind": "decision", "reason": "closed"}}
    out = clock.check_one(st.link_card_row(tid, mid), SERVER)
    assert out == {"result": "changed", "notified": 0}
    assert len(told) == 2
    state = st.link_card_row(tid, mid)["card"]["state"]
    assert state["status"] == "gone" and state["notified"] == ["s1", "s1-w3"]


def test_a_recheck_of_an_unknown_screen_or_an_unreachable_gds6_leaves_the_card(tmp_path):
    st, tid = _store(tmp_path)
    mid = st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})["message"]["id"]
    clock, told, _ = _clock(st, {})
    assert clock.check_one(st.link_card_row(tid, mid), SERVER) == {"result": "unknown"}
    clock, told, _ = _clock(st, OSError("down"))
    assert clock.check_one(st.link_card_row(tid, mid), SERVER) == {"result": "unreachable", "why": "down"}
    assert "state" not in st.link_card_row(tid, mid)["card"] and told == []


def test_a_given_up_card_stays_given_up_while_it_waits_and_an_answer_ends_it(tmp_path):
    st, tid = _store(tmp_path)
    msg = st.post("s1", tid, "", link={"workspace": "ws", "path": ROUTE, "title": "결정"})["message"]
    st.set_link_state(msg["seq"], {"status": "waiting", "kind": "decision", "gave_up": True,
                                   "gave_up_at": "2026-12-25T00:00:00Z"})
    clock, told, _ = _clock(st, {ROUTE: {"status": "waiting", "kind": "decision"}})
    assert clock.check_one(st.link_card_row(tid, msg["id"]), SERVER)["result"] == "unchanged"
    assert st.link_card_row(tid, msg["id"])["card"]["state"]["gave_up"] is True
    clock.read = lambda server, ws, routes: {ROUTE: {"status": "answered", "kind": "decision"}}
    assert clock.check_one(st.link_card_row(tid, msg["id"]), SERVER)["result"] == "changed"
    state = st.link_card_row(tid, msg["id"])["card"]["state"]
    assert state["status"] == "answered" and "gave_up" not in state and len(told) == 1


def test_rechecks_of_one_card_are_at_least_the_gap_apart(tmp_path):
    st, _ = _store(tmp_path)
    t = [1000.0]
    clock, _, _ = _clock(st, {}, now=lambda: t[0])
    assert lcc.RECHECK_GAP == 10.0
    assert clock.claim_recheck("th/a") == 0.0
    assert clock.claim_recheck("th/a") == 10.0, "a second press at once waits the whole gap"
    t[0] += 4
    assert clock.claim_recheck("th/a") == 6.0
    assert clock.claim_recheck("th/b") == 0.0, "another card has its own gap"
    t[0] += 6
    assert clock.claim_recheck("th/a") == 0.0
    t[0] -= 100
    assert clock.claim_recheck("th/a") == 0.0, "a wall clock that stepped back does not lock the card"
