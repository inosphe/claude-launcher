"""The Fleet ``planner`` preflight check (claunch-571cs).

The milestone preset's ``planner-server`` row used to be an ``http`` check:
any HTTP answer passed, so a relay's login page (HTTP 200 ``text/html``) on a
host with no gds6 machine token passed, and the scheduler failed 16 minutes
later at its first scan ("the answer is not JSON"). The check now makes the
scheduler's own call -- a contract GET with the planner token -- and passes a
JSON 2xx only; each way it can fail is pinned here with a fake opener.
"""
from __future__ import annotations

import io
import socket
import ssl
import urllib.error
from email.message import Message

import pytest

from claude_launcher import fleet, fleet_preflight, planner_http, planner_token

PLANNER = {"server": "https://relay.test:8443/t/gds6", "workspace": "shelter-zero",
           "kind": "gds6"}
URL = "https://relay.test:8443/t/gds6/w/shelter-zero/api/health"
TOKEN = "machine-token-571cs-abcdef"
WITH_TOKEN = {planner_token.TOKEN_ENV: TOKEN}
NO_TOKEN: dict = {}


def _headers(ctype="application/json", **extra):
    h = Message()
    if ctype:
        h["Content-Type"] = ctype
    for k, v in extra.items():
        h[k.replace("_", "-")] = v
    return h


class _Res:
    def __init__(self, status, body, headers):
        self.status, self._body, self.headers = status, body, headers

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class Opener:
    """Answers every request the same way and keeps the requests it saw."""

    def __init__(self, status=200, body=b'{"ok": true, "milestones": []}', headers=None,
                 raise_=None):
        self.status, self.body = status, body
        self.headers = _headers() if headers is None else headers
        self.raise_ = raise_
        self.seen = []
        self.timeouts = []

    def __call__(self, req, timeout):
        self.seen.append(req)
        self.timeouts.append(timeout)
        if self.raise_ is not None:
            raise self.raise_
        if self.status >= 400:
            raise urllib.error.HTTPError(req.full_url, self.status, "x", self.headers,
                                         io.BytesIO(self.body))
        return _Res(self.status, self.body, self.headers)


def _probe(opener, environ):
    return fleet_preflight.planner_probe(PLANNER, opener=opener, environ=environ)


RELAY_LOGIN = b"<!doctype html><html><title>relay login</title></html>"


def test_a_json_answer_to_the_tokened_call_passes():
    op = Opener()
    ok, detail = _probe(op, WITH_TOKEN)
    assert ok is True, detail
    assert detail.startswith("HTTP 200 JSON") and "planner 토큰: env" in detail
    (req,) = op.seen
    assert req.full_url == URL and req.get_method() == "GET"
    assert req.get_header("Authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in detail


def test_without_a_token_the_relay_login_page_is_a_missing_token():
    """The observed case (sz-m1, D09): 200 text/html relay login, no token."""
    op = Opener(body=RELAY_LOGIN, headers=_headers("text/html; charset=utf-8"))
    ok, detail = _probe(op, NO_TOKEN)
    assert ok is False
    assert detail.startswith("planner 토큰 미설정: relay 로그인 관문이 답했다 (HTTP 200 text/html)")
    assert "claunch Settings 의 planner 토큰" in detail
    # The call was still made, and without a header.
    assert op.seen and op.seen[0].get_header("Authorization") is None


def test_without_a_token_a_same_host_gds6_that_answers_json_passes():
    """gds6 lets loopback through without a token: kept."""
    ok, detail = _probe(Opener(), NO_TOKEN)
    assert ok is True and "planner 토큰 없이 통과(같은 호스트)" in detail


def test_without_a_token_a_401_is_a_missing_token():
    op = Opener(status=401, body=b'{"error": "token required"}')
    ok, detail = _probe(op, NO_TOKEN)
    assert ok is False
    assert detail.startswith("planner 토큰 미설정: gds6 가 토큰 없는 요청을 거절했다 (HTTP 401")
    assert "token required" in detail


def test_gds6_refusing_the_token_is_named_as_such():
    """Bearer anything -> relay bearer_passthrough -> gds6 401 JSON."""
    op = Opener(status=401, body='{"error": "기계 토큰이 맞지 않는다"}'.encode())
    ok, detail = _probe(op, WITH_TOKEN)
    assert ok is False
    assert detail.startswith("gds6 가 planner 토큰을 거절했다 (HTTP 401: 기계 토큰이 맞지 않는다")
    assert "GDS6_MACHINE_TOKEN" in detail and TOKEN not in detail


@pytest.mark.parametrize("opener", [
    Opener(status=401, body=b"login", headers=_headers("text/plain", X_Relay_Auth="login")),
    Opener(body=RELAY_LOGIN, headers=_headers("text/html")),
    Opener(body=RELAY_LOGIN, headers=_headers(None)),
], ids=["401-x-relay-auth", "200-html", "200-markup-no-type"])
def test_the_relay_gate_with_a_token_is_the_relay_not_the_token(opener):
    ok, detail = _probe(opener, WITH_TOKEN)
    assert ok is False and detail.startswith("relay 로그인 관문: "), detail
    assert "bearer_passthrough" in detail


def test_a_refused_connection_is_unreachable():
    ok, detail = _probe(Opener(raise_=urllib.error.URLError("refused")), WITH_TOKEN)
    assert (ok, detail) == (False, f"연결 불가: {URL}: refused")


def test_the_check_waits_longer_than_the_http_check():
    """s1433 measured D09 -> D06 through the relay: 4.16 s on a cold call,
    over HTTP_TIMEOUT (3 s). The planner check has its own, longer wait."""
    op = Opener()
    assert _probe(op, WITH_TOKEN)[0] is True
    assert op.timeouts == [fleet_preflight.PLANNER_TIMEOUT]
    assert fleet_preflight.PLANNER_TIMEOUT >= 15 > fleet_preflight.HTTP_TIMEOUT


@pytest.mark.parametrize("exc", [
    urllib.error.URLError(socket.timeout("timed out")),
    TimeoutError("The read operation timed out"),
    urllib.error.URLError("The read operation timed out"),
], ids=["connect-timeout", "read-timeout", "urlerror-text"])
def test_running_out_of_time_is_a_delay_not_unreachable(exc):
    ok, detail = _probe(Opener(raise_=exc), WITH_TOKEN)
    assert ok is False
    assert detail == f"응답 지연(시간 초과 {fleet_preflight.PLANNER_TIMEOUT:g}s): {URL}"


def test_a_relay_502_without_a_planner_body_is_unreachable():
    ok, detail = _probe(Opener(status=502, body=b"bad gateway", headers=_headers("text/plain")),
                        WITH_TOKEN)
    assert ok is False and detail.startswith("연결 불가: relay 가 gds6 에 닿지 못했다 (HTTP 502)")


def test_an_untrusted_certificate_is_tls():
    exc = urllib.error.URLError(ssl.SSLCertVerificationError("self signed certificate"))
    ok, detail = _probe(Opener(raise_=exc), WITH_TOKEN)
    assert ok is False and detail.startswith("TLS: ") and "tls_skip_verify_hosts" in detail


def test_a_non_json_answer_that_is_not_a_login_page_fails():
    ok, detail = _probe(Opener(body=b"hello", headers=_headers("text/plain")), WITH_TOKEN)
    assert ok is False and detail.startswith("JSON 이 아닌 응답 (HTTP 200 text/plain)")


def test_any_other_refusal_carries_its_status():
    ok, detail = _probe(Opener(status=404, body=b'{"error": "no such workspace"}'), WITH_TOKEN)
    assert ok is False and detail.startswith("HTTP 404: no such workspace")


def test_an_unusable_token_source_fails_before_any_call(tmp_path):
    op = Opener()
    ok, detail = _probe(op, {planner_token.TOKEN_FILE_ENV: str(tmp_path / "missing")})
    assert ok is False and detail.startswith("planner 토큰을 읽을 수 없다: ")
    assert op.seen == []


def test_a_server_that_is_not_an_http_address_fails_before_any_call():
    op = Opener()
    ok, detail = fleet_preflight.planner_probe({**PLANNER, "server": "relay.test"}, opener=op,
                                               environ=WITH_TOKEN)
    assert ok is False and "not an http(s) address" in detail and op.seen == []


# ------------------------------------------------------------- the preset row


def test_the_milestone_presets_server_row_is_the_planner_check_and_blocks():
    milestone = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])
    row = {c["id"]: c for c in milestone["preflight"]}["planner-server"]
    assert row["check"] == "planner" and "value" not in row
    assert row.get("severity", "error") == "error"
    assert "planner 토큰" in row["label"]
    assert fleet.validate(milestone) == []


def test_the_probe_reads_health_not_the_slow_progress_summary():
    """claunch-ck617: milestone-progress answered a cold call in 25-90 s."""
    assert fleet_preflight.PLANNER_PROBE_PATH == "/api/health"
    assert fleet_preflight.PLANNER_PROBE_PATH != planner_http.PROGRESS_PATH
