"""``claunch milestone gds6`` -- planner contract v2 over HTTP (claunch-n73rk).

A fake gds6 server answers each contract path from a script; the tests read
what was asked and the exit code, row by row of the contract's judgment
table (gds6 notes/planner-contract-v2.md 「판정」) and both design 409s.
Nothing here reaches a real planner.
"""
from __future__ import annotations

import http.server
import json
import threading
import urllib.error

import pytest

from claude_launcher import milestone_gds6, planner_http, planner_scheduler

FRAME = "fr-1"


class Fake:
    """``routes[(method, path)]`` is a list of ``(status, body)``; each call
    takes the next one and the last repeats. ``seen`` records
    ``(method, path, json body)``."""

    def __init__(self):
        self.routes = {}
        self.seen = []
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self):
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                fake.seen.append((self.command, self.path, json.loads(raw) if raw else None))
                script = (fake.routes.get((self.command, self.path))
                          or fake.routes.get((self.command, self.path.split("?")[0])))
                if not script:
                    status, body = 404, {"error": "no such route"}
                else:
                    status, body = script[0] if len(script) == 1 else script.pop(0)
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def on(self, method, path, *answers):
        self.routes[(method, "/w/ws%20one" + path)] = list(answers)

    def paths(self):
        return [(m, p.replace("/w/ws%20one", "")) for m, p, _ in self.seen]


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.httpd.shutdown()


def _planner(url, **over):
    p = {"kind": "gds6", "server": url, "workspace": "ws one", "milestone": "M1"}
    p.update(over)
    return p


def _go(op, planner, **opts):
    out, err = [], []
    code = milestone_gds6.run(op, planner, opts, out.append, err.append)
    return code, out, err


def _run(**over):
    r = {"run_id": "run.a", "frame_id": FRAME, "stage": "wiring", "status": "running",
         "phase": "designing", "questions": 0, "branch": "b", "root": "/r", "job": None}
    r.update(over)
    return r


BASE = {"run_id": "run.a", "frame_id": FRAME, "frame_revision": 3, "stage": "wiring",
        "status": "running", "scan_id": "scan.1", "branch": "b", "root": "/r",
        "commit_sha": "abc123", "created_at": "2026-11-16T00:00:00Z"}


# --------------------------------------------------------------- judgment table


@pytest.mark.parametrize("run,code,final", [
    (_run(status="done", phase="failed"), 0, True),         # done wins over failed
    (_run(phase="failed"), 1, True),
    (_run(status="stopped", phase="reviewing", questions=2), 1, True),  # stopped before decision
    (_run(phase="reviewing", questions=2), 3, True),
    (_run(phase="reviewing", questions=0), 0, False),
    (_run(), 0, False),
])
def test_judge_reads_the_contract_table_first_match_wins(run, code, final):
    assert planner_http.judge(run) == (code, final)


def test_status_prints_the_base_line_and_the_decision_screen(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(phase="reviewing", questions=2), "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert ("설계 기준 — 실측 scan.1 · 브랜치 b · 커밋 abc123 · 루트 /r · 프레임 판 3") in out
    assert out[-1] == ("결정 대기 — 사람이 답할 질문 2개. 설계 진행 화면: "
                       f"{fake.url}/w/ws%20one/plane/#/frames/{FRAME}?tab=delivery")


def test_a_stopped_run_shows_the_job_error(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(status="stopped", job={"error": "LLM quota"}),
                   "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 1 and out[-1].startswith("멈췄다: LLM quota — ")


def test_wait_reads_until_a_final_answer(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(), "base": BASE}),
            (200, {"ok": True, "run": _run(phase="building"), "base": BASE}),
            (200, {"ok": True, "run": _run(status="done", phase="done"), "base": BASE}))
    code, out, _ = _go("wait", _planner(fake.url), run="run.a", poll=0.01)
    assert code == 0
    assert len([p for p in fake.paths() if p == ("GET", "/api/delivery/run.a")]) == 3
    assert out[-1] == "끝 — 패킷: claunch milestone gds6 packet --run run.a"


def test_wait_times_out_with_exit_5(fake):
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": _run(), "base": BASE}))
    code, out, _ = _go("wait", _planner(fake.url), run="run.a", timeout=0.0, poll=0.01)
    assert code == 5 and out[-1].startswith("기다림 시간 초과")


# --------------------------------------------------------------- reachability


def _closed_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_unanswered_server_is_exit_2():
    planner = _planner(f"http://127.0.0.1:{_closed_port()}")
    code, _, err = _go("status", planner, run="run.a")
    assert code == 2 and err[0].startswith("gds6 서버에 닿지 못했다")


def test_a_relay_502_without_error_is_unreachable_but_with_error_is_refused(fake):
    fake.on("GET", "/api/delivery/run.a", (502, b"bad gateway"))
    assert _go("status", _planner(fake.url), run="run.a")[0] == 2
    fake.on("GET", "/api/delivery/run.a", (502, {"error": "planner says no"}))
    assert _go("status", _planner(fake.url), run="run.a")[0] == 1


def test_a_server_with_credentials_or_another_kind_is_a_usage_error():
    assert _go("status", _planner("http://u:p@127.0.0.1:1"), run="r")[0] == 64
    assert _go("status", _planner("http://127.0.0.1:1", kind="jira"), run="r")[0] == 64
    assert _go("design", _planner("http://127.0.0.1:1"), frame=FRAME)[0] == 64  # no --branch/--root


def test_only_contract_calls_can_be_made():
    for method, path in (("POST", "/api/delivery/run.a/answer"),
                         ("POST", "/api/delivery/run.a/approve"),
                         ("GET", "/api/rule-ledger"), ("DELETE", "/api/delivery/run.a")):
        with pytest.raises(ValueError):
            milestone_gds6.call("http://127.0.0.1:1", "w", method, path)


# --------------------------------------------------------------- design


def _milestone(fake, *frames):
    fake.on("GET", "/api/milestones/M1",
            (200, {"ok": True, "scopes": [{"frame_id": f} for f in frames]}))


def test_design_starts_a_run_with_the_contract_body(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (201, {"ok": True, "run": {"run_id": "run.a", "scan_id": "scan.1", "branch": "b"},
                   "reused": False, "base": BASE}))
    code, out, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 0
    post = [b for m, p, b in fake.seen if m == "POST"]
    assert post == [{"frame_id": FRAME, "stage": "wiring", "branch": "b", "root": "/r",
                     "source": "queue", "policy": "auto_until_question", "reuse": "same_base"}]
    assert out[0] == "설계 시작 — 실행 run.a · 실측 scan.1 · 브랜치 b"
    assert out[1].startswith("설계 기준 — 실측 scan.1")


def test_a_frame_outside_the_milestone_is_exit_4_and_nothing_starts(fake):
    _milestone(fake, "fr-other")
    code, out, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 4 and "준비 상태 화면" in out[0]
    assert ("POST", "/api/delivery") not in fake.paths()


def test_a_409_with_open_run_is_exit_6_and_prints_the_old_base(fake):
    _milestone(fake, FRAME)
    old = dict(BASE, run_id="run.old", commit_sha="old999")
    fake.on("POST", "/api/delivery", (409, {"error": "another base is open", "open_run": old}))
    code, out, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 6
    assert out[0] == "열린 옛 실행 — another base is open"
    assert "옛 실행의 설계 기준 — 실측 scan.1 · 브랜치 b · 커밋 old999" in out[2]
    assert [p for p in fake.paths() if p[0] == "POST"] == [("POST", "/api/delivery")]


def test_a_409_without_open_run_scans_once_and_asks_again(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (409, {"error": "no scan for this branch"}),
            (201, {"ok": True, "run": {"run_id": "run.a", "scan_id": "scan.2", "branch": "b"},
                   "reused": False, "base": BASE}))
    fake.on("POST", "/api/scan",
            (201, {"ok": True, "scan_id": "scan.2", "branch": "b", "commit_sha": "c", "root": "/r"}))
    code, _, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 0
    assert [p for p in fake.paths() if p[0] == "POST"] == [
        ("POST", "/api/delivery"), ("POST", "/api/scan"), ("POST", "/api/delivery")]
    assert [b for m, p, b in fake.seen if p.endswith("/api/scan")] == [{"root": "/r", "branch": "b"}]


def test_a_second_409_without_open_run_after_the_scan_is_refused(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery", (409, {"error": "no scan for this branch"}))
    fake.on("POST", "/api/scan",
            (201, {"ok": True, "scan_id": "scan.2", "branch": "b", "commit_sha": "c", "root": "/r"}))
    code, _, err = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 1 and "no scan for this branch" in err[0]
    assert len([p for p in fake.paths() if p == ("POST", "/api/scan")]) == 1


def test_packet_prints_the_pinned_text(fake):
    fake.on("GET", "/api/delivery/run.a/packet", (200, {"ok": True, "text": "# packet\nbody"}))
    code, out, _ = _go("packet", _planner(fake.url), run="run.a")
    assert (code, out) == (0, ["# packet\nbody"])


def test_the_cli_reads_the_connection_from_the_epic(fake, monkeypatch, capsys):
    from claude_launcher import cli_milestone, milestone
    planner = _planner(fake.url)
    monkeypatch.setattr(milestone, "CliBoard", lambda root: object())
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "e1"})
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: planner)
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(status="done"), "base": BASE}))
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", "sz", "status", "--run", "run.a"])
    assert args.func(args) == 0
    assert "설계 기준 — 실측 scan.1" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# planner contract v3 (gds6-cvgj CONTRACT comment 10670, claunch-u5ql1):
# a worker on another host names the pushed commit, never its own path.
# --------------------------------------------------------------------------- #

SHA = "a" * 40


def test_v3_scan_sends_remote_branch_and_sha_and_no_root(fake):
    fake.on("POST", "/api/scan",
            (201, {"ok": True, "scan_id": "scan.3", "branch": "b", "commit_sha": SHA,
                   "root": "/gds6/code", "remote": "origin", "remote_ref": "origin/b"}))
    code, out, _ = _go("scan", _planner(fake.url), branch="b", remote="origin", sha=SHA)
    assert code == 0
    assert [b for m, p, b in fake.seen] == [{"remote": "origin", "sha": SHA, "branch": "b"}]
    assert out == [f"실측 scan.3 · 브랜치 b · 커밋 {SHA} · 루트 /gds6/code · 원격 origin/b"]


def test_v3_design_carries_the_same_shape_and_rescans_it_on_a_409(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (409, {"error": "no scan for this branch and sha"}),
            (201, {"ok": True, "run": {"run_id": "run.a", "scan_id": "scan.3", "branch": "b"},
                   "reused": False, "base": BASE}))
    fake.on("POST", "/api/scan",
            (201, {"ok": True, "scan_id": "scan.3", "branch": "b", "commit_sha": SHA,
                   "root": "/gds6/code", "remote_ref": "origin/b"}))
    code, _, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b",
                     remote="origin", sha=SHA)
    assert code == 0
    posts = [b for m, p, b in fake.seen if m == "POST"]
    assert posts[0] == {"frame_id": FRAME, "stage": "wiring", "branch": "b",
                        "remote": "origin", "sha": SHA, "source": "queue",
                        "policy": "auto_until_question", "reuse": "same_base"}
    assert posts[1] == {"remote": "origin", "sha": SHA, "branch": "b"}
    assert posts[2] == posts[0]
    assert not any("root" in b for b in posts)


@pytest.mark.parametrize("opts, why", [
    ({"root": "/r", "remote": "origin", "sha": SHA}, "two request shapes"),
    ({"remote": "origin"}, "both --remote and --sha"),
    ({"sha": SHA}, "both --remote and --sha"),
    ({"remote": "origin", "sha": "abc1234"}, "full 40-hex"),
    ({"remote": "origin", "sha": SHA.upper()}, "full 40-hex"),
    ({}, "needs --root"),
])
def test_v3_shapes_the_server_refuses_are_usage_errors_before_any_call(fake, opts, why):
    code, _, err = _go("scan", _planner(fake.url), branch="b", **opts)
    assert code == planner_http.EXIT["usage"] and why in err[0]
    assert fake.seen == []


def test_v3_sha_mismatch_says_push_first_and_is_a_refusal(fake):
    fake.on("POST", "/api/scan",
            (409, {"error": "sha mismatch", "remote_sha": "b" * 40}))
    code, out, err = _go("scan", _planner(fake.url), branch="b", remote="origin", sha=SHA)
    assert code == planner_http.EXIT["refused"]
    assert out == [f"원격 끝 불일치 — origin/b 는 {'b' * 40}, 요청은 {SHA}: push 한 뒤 다시 부른다"]


def test_v3_a_failed_fetch_on_gds6_is_retryable_like_unreachable(fake):
    fake.on("POST", "/api/scan", (503, {"error": "fetch failed: auth"}))
    code, _, err = _go("scan", _planner(fake.url), branch="b", remote="origin", sha=SHA)
    assert code == planner_http.EXIT["unreachable"] and "fetch failed: auth" in err[0]


def test_v2_root_requests_are_unchanged(fake):
    fake.on("POST", "/api/scan",
            (201, {"ok": True, "scan_id": "scan.1", "branch": "b", "commit_sha": "c", "root": "/r"}))
    code, out, _ = _go("scan", _planner(fake.url), branch="b", root="/r")
    assert code == 0 and [b for m, p, b in fake.seen] == [{"root": "/r", "branch": "b"}]
    assert out == ["실측 scan.1 · 브랜치 b · 커밋 c · 루트 /r"]


# --------------------------------------------------------------------------- #
# machine token (gds6-dypt, claunch-u5ql1): from the caller's environment,
# as a Bearer header; never in the URL, never from the epic.
# --------------------------------------------------------------------------- #

class _Seen:
    def __init__(self):
        self.reqs = []

    def __call__(self, req, timeout):
        import io
        self.reqs.append(req)

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R(json.dumps({"ok": True, "text": "p"}).encode())


def test_the_token_env_is_sent_as_a_bearer_header(monkeypatch):
    monkeypatch.setenv(planner_http.TOKEN_ENV, " tok-1 ")
    monkeypatch.delenv(planner_http.TOKEN_FILE_ENV, raising=False)
    seen = _Seen()
    out, err = [], []
    code = milestone_gds6.run("packet", _planner("http://gds6.invalid"), {"run": "run.a"},
                              out.append, err.append, opener=seen)
    assert code == 0
    assert seen.reqs[0].get_header("Authorization") == "Bearer tok-1"
    assert "tok-1" not in seen.reqs[0].full_url


def test_the_token_file_contents_trimmed_are_used_when_the_env_is_empty(monkeypatch, tmp_path):
    # dypt-1 (gds6-dypt comment 10687): file contents, trimmed; the value wins.
    f = tmp_path / "token"
    f.write_text("  tok-file \n\n", encoding="utf-8")
    monkeypatch.delenv(planner_http.TOKEN_ENV, raising=False)
    monkeypatch.setenv(planner_http.TOKEN_FILE_ENV, str(f))
    assert planner_http.auth_headers() == {"authorization": "Bearer tok-file"}
    monkeypatch.setenv(planner_http.TOKEN_ENV, "tok-env")
    assert planner_http.auth_headers() == {"authorization": "Bearer tok-env"}


@pytest.mark.parametrize("content", ["tok-a\ntok-b\n", "tok a", "tok\tb"])
def test_a_token_file_holding_whitespace_is_refused_not_cut(monkeypatch, tmp_path, content):
    f = tmp_path / "token"
    f.write_text(content, encoding="utf-8")
    monkeypatch.delenv(planner_http.TOKEN_ENV, raising=False)
    monkeypatch.setenv(planner_http.TOKEN_FILE_ENV, str(f))
    with pytest.raises(planner_http.TokenError, match="whitespace or spans more than one line"):
        planner_http.auth_headers()


def _deny_401(headers):
    import email.message
    import io
    import urllib.error

    def opener(req, timeout):
        h = email.message.Message()
        for k, v in headers.items():
            h[k] = v
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", h,
                                     io.BytesIO(b'{"ok": false, "error": "bad token"}'))
    return opener


def test_a_401_from_gds6_is_a_token_failure_and_is_not_retried(monkeypatch):
    monkeypatch.setenv(planner_http.TOKEN_ENV, "tok-x")
    calls = []
    deny = _deny_401({"WWW-Authenticate": 'Bearer realm="gds6"'})

    def opener(req, timeout):
        calls.append(req)
        return deny(req, timeout)
    with pytest.raises(planner_http.Refused, match="refused the machine token") as e:
        planner_http.get("http://gds6.invalid", "ws", "/api/delivery", opener=opener)
    assert e.value.status == 401 and len(calls) == 1


def test_a_401_with_x_relay_auth_is_the_relay_gate_not_the_token(monkeypatch):
    monkeypatch.setenv(planner_http.TOKEN_ENV, "tok-x")
    with pytest.raises(planner_http.Refused, match="relay login gate") as e:
        planner_http.get("http://gds6.invalid", "ws", "/api/delivery",
                         opener=_deny_401({"X-Relay-Auth": "required"}))
    assert "machine token" not in str(e.value)


def test_no_token_sends_no_header(monkeypatch):
    monkeypatch.delenv(planner_http.TOKEN_ENV, raising=False)
    monkeypatch.delenv(planner_http.TOKEN_FILE_ENV, raising=False)
    seen = _Seen()
    milestone_gds6.run("packet", _planner("http://gds6.invalid"), {"run": "run.a"},
                       [].append, [].append, opener=seen)
    assert seen.reqs[0].get_header("Authorization") is None


@pytest.mark.parametrize("content", [None, "", "\n"])
def test_an_unreadable_or_empty_token_file_is_a_usage_error_and_nothing_is_sent(
        monkeypatch, tmp_path, content):
    f = tmp_path / "token"
    if content is not None:
        f.write_text(content, encoding="utf-8")
    monkeypatch.delenv(planner_http.TOKEN_ENV, raising=False)
    monkeypatch.setenv(planner_http.TOKEN_FILE_ENV, str(f))
    seen = _Seen()
    err = []
    code = milestone_gds6.run("packet", _planner("http://gds6.invalid"), {"run": "run.a"},
                              [].append, err.append, opener=seen)
    assert code == planner_http.EXIT["usage"] and planner_http.TOKEN_FILE_ENV in err[0]
    assert seen.reqs == []


def test_the_fleet_panel_reads_also_carry_the_token(monkeypatch):
    monkeypatch.setenv(planner_http.TOKEN_ENV, "tok-2")
    seen = _Seen()
    planner_http.get("http://gds6.invalid", "ws", "/api/delivery", opener=seen)
    assert seen.reqs[0].get_header("Authorization") == "Bearer tok-2"


# --------------------------------------------------------------- retry (claunch-mameo)


def test_design_that_reuses_a_failed_run_is_exit_7_with_the_retry_line_first(fake):
    _milestone(fake, FRAME)
    failed = _run(phase="failed", job={"error": "LLM quota"})
    fake.on("POST", "/api/delivery",
            (200, {"ok": True, "run": failed, "reused": True, "base": BASE}))
    code, out, err = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 7 and err == []
    assert out[0] == "claunch milestone gds6 retry --run run.a"
    assert out[1] == "재시도 필요 — 같은 기준의 열린 실행 run.a 의 마지막 회차가 실패했다"
    assert out[2] == "실패 회차 — wiring · job ? ? · 사유: LLM quota"
    assert "설계 시작" not in "\n".join(out) and "이어 씀" not in "\n".join(out)
    assert [p for p in fake.paths() if p[0] == "POST"] == [("POST", "/api/delivery")]


def test_design_that_reuses_a_running_run_is_still_exit_0(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (200, {"ok": True, "run": _run(), "reused": True, "base": BASE}))
    code, out, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 0 and out[0].startswith("이어 씀 — 같은 기준의 열린 실행 run.a")


def test_retry_posts_to_the_retry_path_for_a_failed_run(fake):
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": _run(phase="failed"), "base": BASE}))
    fake.on("POST", "/api/delivery/run.a/retry", (200, {"ok": True}))
    code, out, err = _go("retry", _planner(fake.url), run="run.a")
    assert (code, err) == (0, [])
    assert out == ["재시도 — 실행 run.a 의 회차를 다시 세웠다",
                   "기다림: claunch milestone gds6 wait --run run.a"]
    assert [p for p in fake.paths() if p[0] == "POST"] == [("POST", "/api/delivery/run.a/retry")]


@pytest.mark.parametrize("phase", ["designing", "reviewing", "done"])
def test_retry_of_a_run_that_is_not_failed_is_refused_and_posts_nothing(fake, phase):
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": _run(phase=phase), "base": BASE}))
    code, out, err = _go("retry", _planner(fake.url), run="run.a")
    assert code == 1 and out == [] and "다시 세우지 않는다" in err[0]
    assert [p for p in fake.paths() if p[0] == "POST"] == []


def test_retry_is_the_only_new_contract_path_and_only_post_is_allowed():
    assert milestone_gds6.call  # the contract entry point
    with pytest.raises(ValueError):
        milestone_gds6.call("http://127.0.0.1:1", "w", "POST", "/api/delivery/run.a/retry/now")
    with pytest.raises(ValueError):
        milestone_gds6.call("http://127.0.0.1:1", "w", "DELETE", "/api/delivery/run.a/retry")
    with pytest.raises(ValueError):
        milestone_gds6.call("http://127.0.0.1:1", "w", "GET", "/api/delivery/run.a/retry")


class _Res:
    def __init__(self, url, status=200, body=b"<html>login</html>"):
        self._url, self.status, self._body = url, status, body

    def geturl(self):
        return self._url

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_redirect_to_a_login_page_is_refused_with_the_login_guidance(monkeypatch):
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {"Authorization": "Bearer t"})
    with pytest.raises(planner_http.Refused) as exc:
        milestone_gds6.call("http://gds6.invalid", "ws", "GET", "/api/delivery/run.a",
                            opener=lambda r, t: _Res("http://gds6.invalid/login"))
    assert "로그인으로 돌려보냈다" in str(exc.value) and "bearer_passthrough" in str(exc.value)


def test_a_bare_3xx_error_is_the_login_guidance_too(monkeypatch):
    import urllib.error
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {"Authorization": "Bearer t"})

    def opener(r, t):
        raise urllib.error.HTTPError(r.full_url, 302, "Found", {}, None)

    with pytest.raises(planner_http.Refused) as exc:
        milestone_gds6.call("http://gds6.invalid", "ws", "GET", "/api/delivery/run.a", opener=opener)
    assert exc.value.status == 302 and "로그인으로 돌려보냈다" in str(exc.value)


def test_the_login_guidance_says_whether_a_token_was_configured(monkeypatch):
    def refuse_login():
        with pytest.raises(planner_http.Refused) as exc:
            milestone_gds6.call("http://gds6.invalid", "ws", "GET", "/api/delivery/run.a",
                                opener=lambda r, t: _Res("http://gds6.invalid/login"))
        return str(exc.value)

    monkeypatch.setattr(planner_http, "auth_headers", lambda: {})
    assert "토큰이 설정되지 않았다" in refuse_login()
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {"Authorization": "Bearer t"})
    assert "설정된 토큰이 relay·서버의 인증을 통과하지 못했다" in refuse_login()


def test_the_shared_request_still_follows_a_redirect_outside_the_wrapper(monkeypatch):
    # The daemon's fleet, scheduler and preflight paths call the shared
    # request without the flag: a redirect is followed as before, not refused.
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {})
    req = planner_http.urllib.request.Request("http://gds6.invalid/w/ws/api/delivery/run.a", method="GET")
    body = planner_http._request(req, 1, lambda r, t: _Res("http://gds6.invalid/moved", body=b'{"ok": 1}'))
    assert body == {"ok": 1}


def test_the_scheduler_request_path_follows_a_redirect_without_the_wrapper_flag(monkeypatch):
    # planner_scheduler.call is the scheduler request path (the daemon
    # scheduler reads go through the shared request with no
    # flag): a redirect there is followed, as it was before the wrapper flag.
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {})
    out = planner_scheduler.call("http://gds6.invalid", "ws", "GET", "/api/scheduler/actions",
                                 opener=lambda r, t: _Res("http://gds6.invalid/moved", body=b'{"actions": []}'))
    assert out == {"actions": []}


# --------------------------------------------- status/wait: failed turn and decisions


def test_status_of_a_failed_run_is_exit_7_with_the_retry_line_first(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(phase="failed", job={"error": "LLM quota"}), "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 7
    assert out[0] == "claunch milestone gds6 retry --run run.a"
    assert out[1].startswith("실행 run.a")


def test_wait_of_a_failed_run_is_exit_7_with_the_retry_line_before_the_verdict(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(phase="failed"), "base": BASE}))
    code, out, _ = _go("wait", _planner(fake.url), run="run.a", poll=0.01)
    assert code == 7
    assert out[-3] == "claunch milestone gds6 retry --run run.a"
    assert out[-2].startswith("재시도 필요 — 설계 진행 화면: ")
    assert out[-1] == "실패 회차 — wiring · 사유: 사유를 읽을 수 없음"


# --------------------------- exit 7: the failed turn's reason (claunch-7pbgz)
#
# Four answer shapes (th-636741 m-902cffc1, m-3732062a, m-cdf71455). Reason
# order: job.last_rejection -> job.error after " — 마지막 거절: " -> job.error
# -> the last round's failures[-1].error -> "사유를 읽을 수 없음".


def _failed_wait(fake, run):
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": run, "base": BASE}))
    code, out, _ = _go("wait", _planner(fake.url), run="run.a", poll=0.01)
    assert code == 7 and out[-2].startswith("재시도 필요 — 설계 진행 화면: ")
    return out[-1]


#: job and rounds[-1] as yqc run.8e95b82dbe77 answered (th-636741 m-902cffc1).
#: That run's real phase is "stopped" (exit 1); only phase is changed to
#: "failed" here so the answer takes the exit-7 path -- it is not a real
#: exit-7 answer.
YQC_JOB = {"job_id": "ff877e551954", "kind": "impact_design", "status": "abandoned",
           "attempts": 3, "error": "세션이 끝났다: job-shelter-zero-ff877e551954"}
YQC_ROUND = {"stage": "design", "round": 2, "job_id": "ff877e551954", "outcome": "stopped"}


def test_exit_7_today_shape_prints_job_error_with_the_overwritten_note(fake):
    line = _failed_wait(fake, _run(phase="failed", stage="design", job=dict(YQC_JOB),
                                   rounds=[dict(YQC_ROUND)]))
    assert line == ("실패 회차 — design round 2 · job impact_design abandoned · 시도 3 · "
                    "사유: 세션이 끝났다: job-shelter-zero-ff877e551954 "
                    "(세션 종료로 덮인 값일 수 있음 — 시도별 사유는 아직 API에 없다)")


def test_exit_7_0qw1_53_error_shows_the_last_rejection_and_no_note(fake):
    job = dict(YQC_JOB, error="세션이 끝났다: job-shelter-zero-ff877e551954"
                              " — 마지막 거절: W2.contract.stores: 저장소 누락")
    line = _failed_wait(fake, _run(phase="failed", job=job, rounds=[dict(YQC_ROUND)]))
    assert line == ("실패 회차 — design round 2 · job impact_design abandoned · 시도 3 · "
                    "사유: W2.contract.stores: 저장소 누락")


def test_exit_7_last_rejection_comes_before_job_error(fake):
    job = dict(YQC_JOB, last_rejection={"attempt": 3, "rule": "W2.contract.stores",
                                        "reason": "저장소 누락", "at": "2026-12-11T04:40:00Z"})
    line = _failed_wait(fake, _run(phase="failed", job=job, rounds=[dict(YQC_ROUND)]))
    assert line == ("실패 회차 — design round 2 · job impact_design abandoned · 시도 3 · "
                    "사유: 저장소 누락 (규칙 W2.contract.stores)")
    assert "덮인 값" not in line


def test_exit_7_after_retry_reads_the_round_failures_when_job_error_is_null(fake):
    job = {"job_id": "da1090e8244d", "kind": "impact_design", "status": "failed",
           "attempts": 0, "error": None, "last_rejection": None}
    rnd = dict(YQC_ROUND, job_id="da1090e8244d", failures=[
        {"job_id": "da1090e8244d", "status": "rejected", "error": "coverage: 규칙 6개 누락",
         "attempts": 3, "at": "2026-12-11T04:40:00Z"}])
    line = _failed_wait(fake, _run(phase="failed", job=job, rounds=[rnd]))
    assert line == ("실패 회차 — design round 2 · job impact_design failed · 시도 0 · "
                    "사유: coverage: 규칙 6개 누락 (retry 전 실패 job da1090e8244d)")


def test_status_of_a_failed_run_prints_the_same_failed_turn_line(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(phase="failed", job=dict(YQC_JOB),
                                           rounds=[dict(YQC_ROUND)]), "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 7 and out[-1].startswith("실패 회차 — design round 2 · ")


def test_a_done_run_with_a_failed_phase_stays_exit_0_in_status(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(status="done", phase="failed"), "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 0 and not any("retry" in line for line in out)


def test_status_of_a_reviewing_run_prints_each_decision_body(fake):
    decisions = [{"key": "D1", "question": "어느 열을 읽나?",
                  "options": [{"id": "a", "label": "F열", "consequence": "값이 F열만 든다"},
                              {"id": "b", "label": "G열", "consequence": "단위가 다르다"}],
                  "recommended": "a", "rationale": "기존 표가 F열이다"}]
    proposal = {"works": [], "decisions": decisions,
                "uncovered": [{"rule_id": "R-7", "reason": "E열 규칙이 없다"}]}
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True,
                   "run": _run(phase="reviewing", questions=1, proposal=proposal,
                               blocking=["D1"]),
                   "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert "결정 D1 — 어느 열을 읽나?" in out
    assert "  선택지 a · F열 — 값이 F열만 든다" in out
    assert "  선택지 b · G열 — 단위가 다르다" in out
    assert "  권장 a — 기존 표가 F열이다" in out
    assert "미정 — R-7 · E열 규칙이 없다" in out


def test_status_of_a_reviewing_run_prints_a_blocking_impl_gate_that_has_no_body(fake):
    proposal = {"works": [], "decisions": [], "uncovered": []}
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True,
                   "run": _run(phase="reviewing", questions=1, proposal=proposal,
                               blocking=["impl.cell-format"]),
                   "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert "결정 impl.cell-format · 계약 게이트가 기다리는 구현 결정" in out


def test_status_of_a_reviewing_run_prints_only_the_blocking_decisions(fake):
    decisions = [{"key": "D1", "question": "답한 결정", "options": [], "recommended": None},
                 {"key": "D2", "question": "아직 기다리는 결정", "options": [], "recommended": None}]
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True,
                   "run": _run(phase="reviewing", questions=1,
                               proposal={"works": [], "decisions": decisions, "uncovered": []},
                               blocking=["D2"]),
                   "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert "결정 D2 — 아직 기다리는 결정" in out
    assert not any(line.startswith("결정 D1 —") for line in out)


def test_status_of_a_wiring_proposal_prints_no_decision_lines(fake):
    proposal = {"wires": [{"id": "W1"}], "unmatched": [{"rule_id": "R-2"}]}
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True,
                   "run": _run(phase="reviewing", questions=1, proposal=proposal),
                   "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert not any((line.startswith("결정 ") and not line.startswith("결정 대기"))
                   or line.startswith("미정") for line in out)


def test_status_of_a_reviewing_run_with_no_decision_body_prints_no_decision_lines(fake):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(phase="reviewing", questions=1), "base": BASE}))
    code, out, _ = _go("status", _planner(fake.url), run="run.a")
    assert code == 3
    assert not any(line.startswith("결정 ") and not line.startswith("결정 대기") for line in out)


# ------------------------------------------------------------- milestone export

# gds6's ?format=json answer (s6451 msg-a90af65c3a4b is the contract).
SPEC_YAML = "milestone: M1\nscopes:\n  - id: s-1\n"
EXPORT_200 = {"ok": True, "milestone": "M1", "file": "M1.yaml", "yaml": SPEC_YAML,
              "full": True, "adopted": [{"frame_id": "f-7", "beads": "b-7"}], "warnings": ["w-1"],
              "dropped": [{"frame_id": "f-9", "needed_by": ["s-2"]}], "excluded": [],
              "spec": {"planner": {"server": "https://gds6.example"}}}


def test_export_prints_the_yaml_and_the_summary_with_the_sha256_of_its_bytes(fake):
    import hashlib
    fake.on("GET", "/api/milestone-spec/M1", (200, EXPORT_200))
    code, out, err = _go("export", _planner(fake.url))
    assert code == 0
    assert out == ["milestone: M1\nscopes:\n  - id: s-1"]
    raw = SPEC_YAML.encode("utf-8")
    assert f"sha256: {hashlib.sha256(raw).hexdigest()}" in err
    assert f"bytes: {len(raw)}" in err
    assert "file: M1.yaml" in err and "server: https://gds6.example" in err
    assert "adopted: 1 (f-7)" in err
    assert "dropped: 1 (f-9)" in err and "excluded: 0" in err and "warnings: w-1" in err
    method, path, _ = fake.seen[-1]
    assert (method, path) == ("GET", "/w/ws%20one/api/milestone-spec/M1?format=json")


def test_export_with_out_writes_exactly_the_hashed_bytes_and_reports_it(fake, tmp_path):
    fake.on("GET", "/api/milestone-spec/M1", (200, EXPORT_200))
    dest = tmp_path / "m1.yaml"
    code, out, err = _go("export", _planner(fake.url), out=str(dest))
    assert code == 0 and dest.read_bytes() == SPEC_YAML.encode("utf-8")
    assert out[0] == f"명세 M1 를 {dest} 에 썼다"
    assert "bytes: " + str(len(SPEC_YAML.encode("utf-8"))) in out


def test_export_passes_server_frames_and_drop_unincluded_as_query(fake):
    fake.on("GET", "/api/milestone-spec/M1", (200, EXPORT_200))
    code, _, _ = _go("export", _planner(fake.url), server="https://a.example",
                     frames="f-1,f-2", drop_unincluded=True)
    assert code == 0
    _, path, _ = fake.seen[-1]
    assert "server=https%3A%2F%2Fa.example" in path
    assert "frames=f-1%2Cf-2" in path and "drop_unincluded=1" in path


PENDING = [{"decision_id": "dec-7", "revision": 2, "question": "범위?", "options": ["a", "b"]}]


def test_export_prints_the_envelope_pending_decisions_and_makes_one_request(fake):
    fake.on("GET", "/api/milestone-spec/M1",
            (200, {**EXPORT_200, "pending_decisions": PENDING}))
    code, out, err = _go("export", _planner(fake.url))
    assert code == 0
    assert out == ["milestone: M1\nscopes:\n  - id: s-1"]
    line = next(x for x in err if x.startswith("pending_decisions: "))
    assert json.loads(line[len("pending_decisions: "):]) == PENDING
    assert not any(x.startswith("pending_decisions_error") for x in err)
    assert fake.paths() == [("GET", "/api/milestone-spec/M1?format=json")]


def test_export_prints_pending_decisions_error_even_with_an_empty_list(fake):
    fake.on("GET", "/api/milestone-spec/M1",
            (200, {**EXPORT_200, "pending_decisions": [],
                   "pending_decisions_error": "plane unreadable"}))
    code, _, err = _go("export", _planner(fake.url))
    assert code == 0
    assert "pending_decisions: []" in err
    assert "pending_decisions_error: plane unreadable" in err


def test_export_from_an_older_gds6_prints_pending_decisions_as_absent(fake):
    fake.on("GET", "/api/milestone-spec/M1", (200, EXPORT_200))
    code, _, err = _go("export", _planner(fake.url))
    assert code == 0
    assert "pending_decisions: (absent from the answer)" in err
    assert not any(x.startswith("pending_decisions_error") for x in err)


def test_spec_409_prints_gds6_error_and_exits_8(fake):
    fake.on("GET", "/api/milestone-spec/M1",
            (409, {"error": "predecessor scope s-0 is not included"}))
    code, out, err = _go("export", _planner(fake.url), milestone="M1")
    assert code == milestone_gds6.EXIT_SPEC_CONFLICT == 8
    assert out == []
    assert len(err) == 1 and "predecessor scope s-0 is not included" in err[0]


def test_spec_302_login_answer_is_refused_with_the_login_guidance(monkeypatch):
    import urllib.error
    monkeypatch.setattr(planner_http, "auth_headers", lambda: {"Authorization": "Bearer t"})

    def opener(r, t):
        raise urllib.error.HTTPError(r.full_url, 302, "Found", {}, None)

    out, err = [], []
    code = milestone_gds6.run("export", _planner("http://gds6.invalid"), {"milestone": "M1"},
                              out.append, err.append, opener=opener)
    assert code == milestone_gds6.EXIT["refused"] == 1
    assert out == [] and "로그인으로 돌려보냈다" in err[0]


# --------------------------------------------------------------------------- #
# decision answer / decision new (claunch-by2wu.1): the two gds6 card writes.
# The fake server answers gds6's routes; each test reads the request body gds6
# received and the exit code. gds6 answers 409 for a moved card; that exit is
# exactly EXIT_DECISION_CONFLICT (10), and nothing is sent twice.
# --------------------------------------------------------------------------- #

ANSWER = "/api/plane/decisions/d-1/resolve"
NEW = "/api/plane/decisions/external"
DEC_OK = {"ok": True, "ref_sync": None, "message": "ok",
          "decision": {"decision_id": "d-1", "revision": 6, "status": "answered"}}


def _posts(fake, path):
    return [(p, b) for m, p, b in fake.seen if m == "POST" and p.endswith(path)]


def test_decision_answer_sends_ordinal_revision_request_id_and_source(fake):
    fake.on("POST", ANSWER, (200, DEC_OK))
    code, out, _ = _go("decision", _planner(fake.url), sub="answer", decision="d-1",
                       chosen=2, revision=5, ref="thr-1", session="s6451-hx")
    assert code == 0
    ((path, body),) = _posts(fake, ANSWER)
    assert path == "/w/ws%20one" + ANSWER
    assert body["chosen"] == 2
    assert body["expected_revision"] == 5
    assert body["source"] == {"session": "s6451-hx", "ref": "thr-1"}
    assert len(body["request_id"]) == 32
    # chosen=2 is gds6's ordinal; the card shows that option as 3, and the
    # success line must print what the person sees.
    assert "answered: option 3, revision 6" in out[0]


def test_decision_answer_usage_names_the_card_number_and_sends_nothing(fake):
    code, out, err = _go("decision", _planner(fake.url), sub="answer", decision="d-1",
                         chosen=None, revision=5, ref="thr-1", session="s6451-hx")
    assert code == 64
    assert fake.seen == [], "a usage error sends no request"
    assert "--option <number>" in " ".join(err)
    assert "ordinal" not in " ".join(err)


def test_decision_answer_409_exits_10_once_and_sends_nothing_more(fake):
    fake.on("POST", ANSWER, (409, {"ok": False, "error": "선택 상태가 변경되었습니다.",
                                   "revision": 6, "chosen": 1}))
    code, out, err = _go("decision", _planner(fake.url), sub="answer", decision="d-1",
                         chosen=2, revision=5, ref="thr-1", session="s6451-hx")
    assert code == milestone_gds6.EXIT_DECISION_CONFLICT == 10
    assert len(_posts(fake, ANSWER)) == 1, "a 409 is not retried"
    assert out == [], "a 409 prints to stderr only, as export's 409 does"
    assert "current:" in err[1] and '"revision": 6' in err[1]


def test_decision_answer_same_inputs_give_the_same_request_id(fake):
    fake.on("POST", ANSWER, (200, DEC_OK))
    for _ in range(2):
        _go("decision", _planner(fake.url), sub="answer", decision="d-1",
            chosen=2, revision=5, ref="thr-1", session="s6451-hx")
    first, second = [b["request_id"] for _, b in _posts(fake, ANSWER)]
    assert first == second, "a retried answer must replay, not make a new one"


def test_decision_new_sends_the_scheduler_card_and_prints_the_id(fake):
    fake.on("POST", NEW, (201, {"ok": True, "decision": {"decision_id": "d-9", "revision": 1}}))
    code, out, _ = _go("decision", _planner(fake.url), sub="new", question="어느 순서로 열까?",
                       options=[("A", "앞부터"), ("B", "뒤부터")], rules=["L-1"],
                       ref="msg-7", session="s6451-hx")
    assert code == 0
    ((_, body),) = _posts(fake, NEW)
    assert body["source"] == "스케줄러"
    assert body["question"] == "어느 순서로 열까?"
    assert body["options"] == [{"label": "A", "proposal": "앞부터"},
                               {"label": "B", "proposal": "뒤부터"}]
    assert body["refs"] == ["L-1"]
    assert body["evidence"] == "msg-7" and body["reporter"] == "s6451-hx"
    assert body["source_session"] == "s6451-hx"
    assert "decision d-9 revision 1" in out[0]


def test_decision_new_replay_is_200_and_keeps_the_same_request_id(fake):
    fake.on("POST", NEW, (201, {"ok": True, "decision": {"decision_id": "d-9", "revision": 1}}),
            (200, {"ok": True, "replayed": True,
                   "decision": {"decision_id": "d-9", "revision": 1}}))
    kw = dict(sub="new", question="q?", options=[("A", "a"), ("B", "b")], rules=["L-1"],
              ref="msg-7", session="s6451-hx")
    _, first_out, _ = _go("decision", _planner(fake.url), **kw)
    code, second_out, _ = _go("decision", _planner(fake.url), **kw)
    bodies = [b for _, b in _posts(fake, NEW)]
    assert bodies[0]["create_request_id"] == bodies[1]["create_request_id"]
    assert code == 0 and "(replayed)" in second_out[0] and "(replayed)" not in first_out[0]


def test_decision_new_409_exits_10(fake):
    fake.on("POST", NEW, (409, {"ok": False, "error": "같은 질문이 열려 있습니다."}))
    code, out, err = _go("decision", _planner(fake.url), sub="new", question="q?",
                         options=[("A", "a"), ("B", "b")], rules=["L-1"],
                         ref="msg-7", session="s6451-hx")
    assert code == milestone_gds6.EXIT_DECISION_CONFLICT
    assert out == [] and "같은 질문이 열려 있습니다." in err[0]


def _person_cli(argv, monkeypatch):
    """Runs the real ``claunch milestone gds6`` parser and handler with the
    permission gate live and no ``CLAUNCH_SESSION`` -- a person's shell. Only the
    board lookups are stubbed; the gds6 request goes to the fake server."""
    import argparse
    from claude_launcher import cli_milestone, milestone
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(milestone, "CliBoard", lambda root: object())
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "e1"})
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", "sz"] + argv)
    return args


def test_a_person_answer_without_a_session_sends_the_named_scheduler_session(fake, monkeypatch):
    """A person runs the printed command from a shell with no CLAUNCH_SESSION.
    ``--session`` names the scheduler; the gate passes for a person and the
    request reaches gds6 with that name in ``source.session`` (review th-b0bd38)."""
    from claude_launcher import milestone
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    fake.on("POST", ANSWER, (200, DEC_OK))
    args = _person_cli(["decision", "answer", "--decision", "d-1", "--option", "1",
                        "--revision", "5", "--ref", "th-b0bd38",
                        "--session", "s6451-hx"], monkeypatch)
    assert args.func(args) == 0
    ((_, body),) = _posts(fake, ANSWER)
    assert body["source"] == {"session": "s6451-hx", "ref": "th-b0bd38"}
    assert body["chosen"] == 0, "--option 1 is the card's first option, ordinal 0"


@pytest.mark.parametrize("number,ordinal", [("1", 0), ("2", 1), ("4", 3)])
def test_option_number_is_sent_as_the_ordinal_gds6_counts(fake, monkeypatch, number, ordinal):
    """The card shows options from 1; gds6 stores ordinals from 0 (gds6
    decisions.ts forEach((o, i) => insOpt.run(id, i, ...)). The CLI converts."""
    from claude_launcher import milestone
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    fake.on("POST", ANSWER, (200, DEC_OK))
    args = _person_cli(["decision", "answer", "--decision", "d-1", "--option", number,
                        "--revision", "5", "--ref", "th-b0bd38",
                        "--session", "s6451-hx"], monkeypatch)
    assert args.func(args) == 0
    ((_, body),) = _posts(fake, ANSWER)
    assert body["chosen"] == ordinal


@pytest.mark.parametrize("number", ["0", "x"])
def test_option_zero_or_a_word_is_a_usage_error_and_sends_nothing(fake, monkeypatch, number):
    from claude_launcher import milestone
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    args = _person_cli(["decision", "answer", "--decision", "d-1", "--option", number,
                        "--revision", "5", "--ref", "th-b0bd38",
                        "--session", "s6451-hx"], monkeypatch)
    assert args.func(args) == 64
    assert fake.seen == []


def test_a_person_new_card_without_a_session_sends_the_named_reporter(fake, monkeypatch):
    from claude_launcher import milestone
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    fake.on("POST", NEW, (200, {"ok": True, "decision": {"decision_id": "d-9", "revision": 1}}))
    args = _person_cli(["decision", "new", "--question", "q?", "--option", "A=a",
                        "--option", "B=b", "--rule", "L-1", "--ref", "th-b0bd38",
                        "--session", "s6451-hx"], monkeypatch)
    assert args.func(args) == 0
    ((_, body),) = _posts(fake, NEW)
    assert body["reporter"] == "s6451-hx" and body["source_session"] == "s6451-hx"
    assert body["source"] == "스케줄러"


def test_a_person_with_no_session_at_all_is_a_usage_error_and_sends_nothing(fake, monkeypatch):
    from claude_launcher import milestone
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    args = _person_cli(["decision", "answer", "--decision", "d-1", "--option", "1",
                        "--revision", "5", "--ref", "th-b0bd38"], monkeypatch)
    assert args.func(args) == 64
    assert fake.seen == []


@pytest.mark.parametrize("sub,opts", [
    ("answer", dict(decision="d-1", chosen=2, ref="thr-1", session="s")),          # no revision
    ("answer", dict(decision="d-1", revision=5, ref="thr-1", session="s")),       # no option
    ("answer", dict(decision="d-1", chosen=2, revision=5, session="s")),          # no ref
    ("new", dict(options=[("A", "a"), ("B", "b")], rules=["L-1"], ref="m", session="s")),
    ("new", dict(question="q?", options=[("A", "a"), ("B", "b")], ref="m", session="s")),
    ("new", dict(question="q?", rules=["L-1"], options=[("A", "a")], ref="m", session="s")),
    ("new", dict(question="q?", options=[("A", "a"), ("B", "b")], rules=["L-1"], session="s")),
    ("answer", dict(decision="d-1", chosen=2, revision=5, ref="thr-1")),          # no session
    ("bogus", dict(ref="m", session="s")),
])
def test_decision_usage_errors_send_nothing(fake, sub, opts):
    code, _, err = _go("decision", _planner(fake.url), sub=sub, **opts)
    assert code == 64
    assert fake.seen == []


def test_the_contract_admits_only_the_two_decision_writes():
    assert milestone_gds6.call  # the write client is the module under test
    assert any(m == "POST" and p.match(NEW) for m, p in milestone_gds6.CONTRACT)
    assert any(m == "POST" and p.match(ANSWER) for m, p in milestone_gds6.CONTRACT)
    with pytest.raises(ValueError):
        milestone_gds6.call("http://gds6.invalid", "ws", "GET", ANSWER)
    with pytest.raises(ValueError):
        milestone_gds6.call("http://gds6.invalid", "ws", "POST", "/api/plane/decisions/d-1")


def test_decision_verb_parses_and_runs_through_the_cli(fake, monkeypatch, capsys):
    from claude_launcher import cli_milestone, milestone, permissions
    # CLAUNCH_SESSION makes this shell an agent; the permission gate is tested in
    # test_permissions_cli. Here the gate is allowed so the parse and the request run.
    monkeypatch.setattr(permissions, "allows", lambda action, actor, doc=None: (True, ""))
    monkeypatch.setattr(milestone, "CliBoard", lambda root: object())
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "e1"})
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    monkeypatch.setenv("CLAUNCH_SESSION", "s6451-hx")
    fake.on("POST", ANSWER, (200, DEC_OK))
    fake.on("POST", NEW, (201, {"ok": True, "decision": {"decision_id": "d-9", "revision": 1}}))
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", "sz", "decision", "answer",
                         "--decision", "d-1", "--option", "2", "--revision", "5",
                         "--ref", "thr-1"])
    assert args.func(args) == 0
    args = p.parse_args(["milestone", "gds6", "--spec", "sz", "decision", "new",
                         "--question", "q?", "--option", "A=a", "--option", "B=b",
                         "--rule", "L-1", "--ref", "msg-7"])
    assert args.func(args) == 0
    assert "decision d-9 revision 1" in capsys.readouterr().out
    args = p.parse_args(["milestone", "gds6", "--spec", "sz", "decision", "new",
                         "--question", "q?", "--option", "no-equals", "--rule", "L-1",
                         "--ref", "msg-7"])
    assert args.func(args) == 64


def test_decision_new_option_without_a_proposal_is_a_usage_error(fake, monkeypatch):
    from claude_launcher import cli_milestone, milestone
    monkeypatch.setattr(milestone, "CliBoard", lambda root: object())
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "e1"})
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: _planner(fake.url))
    monkeypatch.setenv("CLAUNCH_SESSION", "s6451-hx")
    import argparse
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["milestone", "gds6", "--spec", "sz", "decision", "new",
                         "--question", "q?", "--option", "A=", "--option", "B=b",
                         "--rule", "L-1", "--ref", "msg-7"])
    assert args.func(args) == 64
    assert fake.seen == []


# ------------- design reusing a failed run: the same reason line (claunch-v1o9n)
#
# design() takes up an open run of the same base; when its last turn failed it
# prints the failed turn's line that wait and status print on exit 7, with the
# same reason order and the same overwritten note (_failed_turn_line).


def _reused_failed_design(fake, run):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery", (200, {"ok": True, "run": run, "reused": True, "base": BASE}))
    code, out, err = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 7 and err == []
    assert out[0] == "claunch milestone gds6 retry --run run.a"
    assert out[1] == "재시도 필요 — 같은 기준의 열린 실행 run.a 의 마지막 회차가 실패했다"
    return out[2]


def test_design_reusing_a_failed_run_prints_the_overwritten_note_like_wait(fake):
    run = _run(phase="failed", stage="design", job=dict(YQC_JOB), rounds=[dict(YQC_ROUND)])
    line = _reused_failed_design(fake, run)
    assert line == milestone_gds6._failed_turn_line(run)
    assert line.endswith(milestone_gds6.OVERWRITTEN_NOTE)


def test_design_reusing_a_failed_run_reads_the_last_rejection_first(fake):
    job = dict(YQC_JOB, last_rejection={"attempt": 3, "rule": "W2.contract.stores",
                                        "reason": "저장소 누락", "at": "2026-12-11T04:40:00Z"})
    line = _reused_failed_design(fake, _run(phase="failed", job=job, rounds=[dict(YQC_ROUND)]))
    assert line == ("실패 회차 — design round 2 · job impact_design abandoned · 시도 3 · "
                    "사유: 저장소 누락 (규칙 W2.contract.stores)")


def test_design_reusing_a_failed_run_reads_the_mark_and_the_round_failures(fake):
    job = dict(YQC_JOB, error="세션이 끝났다: x — 마지막 거절: W2.contract.stores: 저장소 누락")
    line = _reused_failed_design(fake, _run(phase="failed", job=job, rounds=[dict(YQC_ROUND)]))
    assert line.endswith("사유: W2.contract.stores: 저장소 누락")
    fake.routes.clear()
    job = {"job_id": "da1090e8244d", "kind": "impact_design", "status": "failed",
           "attempts": 0, "error": None}
    rnd = dict(YQC_ROUND, failures=[{"job_id": "da1090e8244d", "error": "coverage: 규칙 6개 누락"}])
    line = _reused_failed_design(fake, _run(phase="failed", job=job, rounds=[rnd]))
    assert line.endswith("사유: coverage: 규칙 6개 누락 (retry 전 실패 job da1090e8244d)")


# ------------------------------- the CLI call record (claunch-ovb96.3)


def _rows():
    path = milestone_gds6.cli_calls_path()
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_design_wait_and_retry_record_one_line_each_in_the_daemon_dir(fake, monkeypatch, home):
    monkeypatch.setenv("CLAUNCH_SESSION", "w2")
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (201, {"ok": True, "run": {"run_id": "run.a", "scan_id": "scan.1", "branch": "b"},
                   "reused": False, "base": BASE}))
    assert _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")[0] == 0
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(status="done", phase="done"), "base": BASE}))
    assert _go("wait", _planner(fake.url), run="run.a", poll=0.01, session="s-opt")[0] == 0
    assert str(milestone_gds6.cli_calls_path()).startswith(str(home))
    design, wait = _rows()
    assert {k: design[k] for k in ("run", "session", "milestone", "frame", "op", "exit")} == \
        {"run": "run.a", "session": "w2", "milestone": "M1", "frame": FRAME, "op": "design", "exit": 0}
    assert design["ts"].endswith("Z") and design["cwd"]
    assert (wait["op"], wait["session"], wait["frame"]) == ("wait", "s-opt", None)


def test_a_design_refused_for_an_open_run_of_another_base_records_nothing(fake):
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery", (409, {"error": "기준이 다르다", "open_run": dict(BASE)}))
    code, _, _ = _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    assert code == 6 and not milestone_gds6.cli_calls_path().exists()


def test_a_record_that_cannot_be_written_keeps_the_exit_code(fake, tmp_path):
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _run(status="done", phase="done"), "base": BASE}))
    out, err = [], []
    code = milestone_gds6.run("wait", _planner(fake.url), {"run": "run.a", "poll": 0.01},
                              out.append, err.append, calls_path=tmp_path)  # a directory
    assert code == 0 and len(err) == 1 and "gds6 호출 기록을 남기지 못했다" in err[0]


def test_cflow2_find_names_the_session_and_milestone_of_a_cli_design(fake, monkeypatch):
    from claude_launcher import cflow_watch

    monkeypatch.setenv("CLAUNCH_SESSION", "w2")
    _milestone(fake, FRAME)
    fake.on("POST", "/api/delivery",
            (201, {"ok": True, "run": {"run_id": "run.713a54e3c5ce", "scan_id": "scan.1",
                                       "branch": "b"}, "reused": False, "base": BASE}))
    _go("design", _planner(fake.url), frame=FRAME, branch="b", root="/r")
    answer = cflow_watch.find_runs([], "run.713a54e3c5ce")
    [row] = answer["matches"]
    assert row["matched"] == ["gds6-cli"] and row["session"] == "w2"
    assert (row["milestone"], row["frame"], row["calls"]) == ("M1", FRAME, 1)
    assert row["last"]["event"] == "gds6 design" and answer["searched"]["cli_calls"] == 1


# ------------------------------------------------------ reject (claunch-ncqpn)


def _open_run(round_=2, **over):
    """A run whose ``round_`` is open (outcome pending)."""
    rounds = [{"round": n, "outcome": "rejected", "job_id": f"job.{n}"} for n in range(1, round_)]
    rounds.append({"round": round_, "outcome": "pending", "job_id": f"job.{round_}"})
    return _run(phase="reviewing", round=round_, rounds=rounds, **over)


def _after_reject(old, new):
    """What gds6 answers a reject with: the same run one round further."""
    rounds = [{"round": n, "outcome": "rejected", "job_id": f"job.{n}"} for n in range(1, new)]
    rounds.append({"round": new, "outcome": "pending", "job_id": f"job.{new}"})
    return {"ok": True, "run": _run(phase="designing", round=new, rounds=rounds)}


def _reject(fake, calls, **opts):
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": _open_run(), "base": BASE}))
    out, err = [], []
    code = milestone_gds6.run("reject", _planner(fake.url), {"run": "run.a", **opts},
                              out.append, err.append, calls_path=calls)
    return code, out, err


def _reject_posts(fake):
    return [s for s in fake.seen if s[0] == "POST"]


def test_reject_without_apply_is_a_preview_that_sends_nothing(fake, tmp_path):
    calls = tmp_path / "calls.jsonl"
    code, out, err = _reject(fake, calls, feedback="이름이 틀렸다", session="sched")
    assert (code, err) == (0, [])
    doc = json.loads(out[0])
    assert doc["applied"] is False and doc["preview"] is True
    assert (doc["round"], doc["would_open_round"], doc["keep"]) == (2, 3, False)
    assert doc["phase"] == "reviewing" and doc["feedback"] == "이름이 틀렸다"
    assert _reject_posts(fake) == [] and not calls.exists()


def test_reject_apply_posts_the_reason_with_keep_false_by_default(fake, tmp_path):
    calls = tmp_path / "calls.jsonl"
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    code, out, err = _reject(fake, calls, feedback=" 이름이 틀렸다 ", apply=True, round=2,
                             ref="th-1#m-2", session="sched")
    assert (code, err) == (0, [])
    assert [(m, p, b) for m, p, b in fake.seen if m == "POST"] == [
        ("POST", "/w/ws%20one/api/delivery/run.a/reject",
         {"feedback": "이름이 틀렸다", "keep": False})]
    doc = json.loads(out[0])
    assert (doc["applied"], doc["replayed"], doc["rejected_round"], doc["outcome"],
            doc["new_round"], doc["job_id"]) == (True, False, 2, "rejected", 3, "job.3")
    assert doc["wait"] == "claunch milestone gds6 wait --run run.a"
    rows = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    assert [(r["op"], r["session"], r["ref"], r["round"], r["apply"], r["exit"]) for r in rows] == [
        ("reject", "sched", "th-1#m-2", 2, True, None), ("reject", "sched", "th-1#m-2", 2, True, 0)]


def test_reject_keep_is_sent_only_when_asked(fake, tmp_path):
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    _reject(fake, tmp_path / "c.jsonl", feedback="x", apply=True, round=2, ref="r", keep=True)
    assert _reject_posts(fake)[0][2] == {"feedback": "x", "keep": True}


@pytest.mark.parametrize("opts,why", [
    ({"feedback": ""}, "--feedback"),
    ({"feedback": "   "}, "--feedback"),
    ({"feedback": "가" * 2001}, "2000"),
    ({"feedback": "x", "apply": True, "round": 2}, "--ref"),
    ({"feedback": "x", "apply": True, "ref": "r"}, "--round"),
])
def test_reject_usage_errors_send_nothing(fake, tmp_path, opts, why):
    code, out, err = _reject(fake, tmp_path / "c.jsonl", **opts)
    assert code == 64 and out == [] and why in err[0]
    assert fake.seen == []


def test_reject_apply_after_the_round_moved_posts_nothing_and_says_so(fake, tmp_path):
    """The preview named round 2; auto-approval moved the run to round 3 in between."""
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": _open_run(3), "base": BASE}))
    out, err = [], []
    code = milestone_gds6.run("reject", _planner(fake.url),
                              {"run": "run.a", "feedback": "x", "apply": True, "round": 2, "ref": "r"},
                              out.append, err.append, calls_path=tmp_path / "c.jsonl")
    assert code == milestone_gds6.EXIT_DECISION_CONFLICT == 10
    assert out == [] and "3회차" in err[0] and "2회차" in err[0]
    assert _reject_posts(fake) == []


def test_reject_of_a_run_with_no_open_round_is_refused_and_posts_nothing(fake, tmp_path):
    closed = _run(phase="done", status="done", round=2,
                  rounds=[{"round": 2, "outcome": "approved", "job_id": "job.2"}])
    fake.on("GET", "/api/delivery/run.a", (200, {"ok": True, "run": closed, "base": BASE}))
    for opts in ({}, {"apply": True, "round": 2, "ref": "r"}):
        out, err = [], []
        code = milestone_gds6.run("reject", _planner(fake.url), {"run": "run.a", "feedback": "x", **opts},
                                  out.append, err.append, calls_path=tmp_path / "c.jsonl")
        assert code == 1 and out == [] and "열려 있지 않다" in err[0]
    assert _reject_posts(fake) == []


def test_the_same_ref_on_the_same_run_is_applied_once(fake, tmp_path):
    """gds6's reject has no request id, so the second call must not reject round 3."""
    calls = tmp_path / "calls.jsonl"
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    opts = dict(feedback="x", apply=True, round=2, ref="th-1#m-2")
    assert _reject(fake, calls, **opts)[0] == 0
    # gds6 is on round 3 now; the caller repeats the same call.
    fake.on("GET", "/api/delivery/run.a",
            (200, {"ok": True, "run": _after_reject(2, 3)["run"], "base": BASE}))
    out, err = [], []
    code = milestone_gds6.run("reject", _planner(fake.url), {"run": "run.a", **opts},
                              out.append, err.append, calls_path=calls)
    assert (code, err) == (0, [])
    doc = json.loads(out[0])
    assert (doc["applied"], doc["replayed"], doc["rejected_round"], doc["new_round"]) == (
        False, True, 2, 3)
    assert len(_reject_posts(fake)) == 1


def test_an_intent_whose_post_never_landed_does_not_block_the_retry(fake, tmp_path):
    """A call that died after writing its record but before gds6 closed the round:
    the round is still pending, so the same --ref goes through."""
    calls = tmp_path / "calls.jsonl"
    calls.write_text(json.dumps({"op": "reject", "run": "run.a", "ref": "r", "round": 2,
                                 "apply": True, "exit": None}) + "\n", encoding="utf-8")
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    code, out, _ = _reject(fake, calls, feedback="x", apply=True, round=2, ref="r")
    assert code == 0 and json.loads(out[0])["applied"] is True and len(_reject_posts(fake)) == 1


def test_another_ref_or_run_is_not_a_replay(fake, tmp_path):
    calls = tmp_path / "calls.jsonl"
    calls.write_text(json.dumps({"op": "reject", "run": "run.a", "ref": "other", "round": 1,
                                 "apply": True, "exit": 0}) + "\n", encoding="utf-8")
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    code, out, _ = _reject(fake, calls, feedback="x", apply=True, round=2, ref="r")
    assert code == 0 and json.loads(out[0])["replayed"] is False


def test_the_call_record_lands_in_the_calling_machines_daemon_dir(home, fake, monkeypatch):
    """No calls_path: the record goes to this machine's daemon directory, where
    ``cflow2 find`` reads it, whatever machine the gds6 server is on."""
    from claude_launcher.daemon import paths
    fake.on("POST", "/api/delivery/run.a/reject", (200, _after_reject(2, 3)))
    code, _, _ = _reject(fake, None, feedback="x", apply=True, round=2, ref="r")
    assert code == 0
    assert milestone_gds6.cli_calls_path() == paths.daemon_dir() / milestone_gds6.CLI_CALLS_FILE
    assert milestone_gds6.cli_calls_path().exists()


def test_a_gds6_refusal_of_the_reject_is_exit_1(fake, tmp_path):
    fake.on("POST", "/api/delivery/run.a/reject",
            (409, {"ok": False, "error": "열린 회차가 없다 — 승인·반려할 제안이 없다"}))
    code, out, err = _reject(fake, tmp_path / "c.jsonl", feedback="x", apply=True, round=2, ref="r")
    assert code == 1 and out == [] and "열린 회차가 없다" in err[0]


def test_reject_is_a_contract_path_for_post_only():
    for method, path, ok in (("POST", "/api/delivery/run.a/reject", True),
                             ("GET", "/api/delivery/run.a/reject", False),
                             ("POST", "/api/delivery/run.a/approve", False)):
        if ok:
            continue
        with pytest.raises(ValueError):
            milestone_gds6.call("http://127.0.0.1:1", "w", method, path)


def test_there_is_no_approve_op():
    from claude_launcher import cli_milestone
    assert "approve" not in milestone_gds6.RECORDED_OPS
    import inspect
    assert '"approve"' not in inspect.getsource(milestone_gds6._run_op)


# ------------------------------------------------- ui-drafts (claunch-ztjcy)
# The fake answers in the shape gds6 a1775aa4 sends for GET /api/plane/ui-designs
# (plane/src/ui-design.ts UiDesignDraft; server.ts builds url from the request Host).

def _draft(ui_id, title, blocked_by, kinds=("scope",)):
    path = f"/w/ws%20one/plane/#/ui-design?draft={ui_id}"
    return {"ui_id": ui_id, "title": title, "kind": "판 중", "purpose": "p", "evidence": [],
            "blocked_by": blocked_by, "source_kinds": list(kinds), "path": path,
            "url": "http://127.0.0.1:8888" + path}


UI_DESIGNS = {"ok": True, "requests": [], "ui_missing": [], "procedure": {},
              "drafts": [_draft("lobby", "로비", ["s1", "s2"]),
                         _draft("doc-only", "문서 줄만", [], kinds=("doc",)),
                         _draft("sim-only", "sim 출처", ["s3"], kinds=("scope", "doc"))]}


def test_ui_drafts_lists_only_blocked_drafts_with_public_links(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, UI_DESIGNS))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="https://relay.example/t")
    assert code == 0 and err == []
    got = json.loads(out[0])
    assert got["count"] == 2 and got["unblocked_skipped"] == 1
    assert got["drafts"][0] == {
        "ui_id": "lobby", "draft_id": "lobby", "title": "로비", "blocked_by": ["s1", "s2"],
        "url": "https://relay.example/t/w/ws%20one/plane/#/ui-design?draft=lobby"}
    assert [d["ui_id"] for d in got["drafts"]] == ["lobby", "sim-only"]


def test_ui_drafts_never_passes_on_the_servers_own_url(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, UI_DESIGNS))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="")
    assert code == 0 and "공개 주소 미설정" in err[0]
    assert all(d["url"] == "" for d in json.loads(out[0])["drafts"])
    assert "127.0.0.1" not in out[0]


def test_ui_drafts_with_nothing_blocked_is_an_empty_list(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, {"ok": True, "drafts": [_draft("a", "A", [])]}))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="")
    assert (code, err) == (0, [])
    assert json.loads(out[0])["drafts"] == []


def test_ui_drafts_only_reads(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, UI_DESIGNS))
    _go("ui-drafts", _planner(fake.url), public="")
    assert fake.paths() == [("GET", "/api/plane/ui-designs")]


def test_ui_drafts_maps_gds6_errors_to_the_exit_codes(fake):
    fake.on("GET", "/api/plane/ui-designs", (500, {"error": "boom"}))
    assert _go("ui-drafts", _planner(fake.url), public="")[0] == 1
    assert _go("ui-drafts", _planner("http://127.0.0.1:1"), public="")[0] == 2


def test_ui_drafts_reads_the_public_address_from_the_daemon_table(fake, monkeypatch):
    from claude_launcher import store
    monkeypatch.setattr(store, "daemon_config",
                        lambda: {"fleet_planner_public": {fake.url: "https://relay.example/t"}})
    fake.on("GET", "/api/plane/ui-designs", (200, UI_DESIGNS))
    code, out, _ = _go("ui-drafts", _planner(fake.url))
    assert json.loads(out[0])["drafts"][0]["url"].startswith("https://relay.example/t/w/")


@pytest.mark.parametrize("server,public", [
    ("https://gds6.example.com", "https://gds6.example.com"),
    ("https://gds6.example.com/", "https://gds6.example.com"),
    ("https://8.8.8.8:8443", "https://8.8.8.8:8443"),
    ("http://gds6.example.com", ""),
    ("https://127.0.0.1:8888", ""),
    ("https://localhost", ""),
    ("https://10.1.2.3", ""),
    ("https://192.168.0.5", ""),
    ("https://169.254.1.1", ""),
    ("https://user:pw@gds6.example.com", ""),
    ("https://user@gds6.example.com", ""),
    ("", ""),
])
def test_a_public_https_server_is_its_own_public_address(server, public):
    assert milestone_gds6._server_public(server) == public


def test_the_public_table_wins_over_the_servers_own_address(monkeypatch):
    from claude_launcher import store
    server = "https://gds6.example.com"
    monkeypatch.setattr(store, "daemon_config", lambda: {"fleet_planner_public": {server: "https://relay.example/t"}})
    assert milestone_gds6._public_for(server) == "https://relay.example/t"
    monkeypatch.setattr(store, "daemon_config", lambda: {})
    assert milestone_gds6._public_for(server) == server
    assert milestone_gds6._public_for("http://127.0.0.1:8888") == ""


def _mounted(mount):
    d = _draft("lobby", "로비", ["s1"])
    d["path"] = mount + d["path"]
    d["url"] = "https://relay.example" + d["path"]
    return {"ok": True, "drafts": [d]}


def test_ui_drafts_with_a_relay_mount_puts_it_once_under_a_public_that_has_it(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, _mounted("/t/gds6")))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="https://relay.example/t/gds6")
    assert (code, err) == (0, [])
    assert json.loads(out[0])["drafts"][0]["url"] == \
        "https://relay.example/t/gds6/w/ws%20one/plane/#/ui-design?draft=lobby"


def test_ui_drafts_with_a_relay_mount_keeps_it_under_a_public_without_it(fake):
    fake.on("GET", "/api/plane/ui-designs", (200, _mounted("/t/gds6")))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="https://relay.example")
    assert (code, err) == (0, [])
    assert json.loads(out[0])["drafts"][0]["url"] == \
        "https://relay.example/t/gds6/w/ws%20one/plane/#/ui-design?draft=lobby"


def test_ui_drafts_names_an_unreadable_path_apart_from_a_missing_public(fake):
    d = _draft("lobby", "로비", ["s1"])
    d["path"] = "/plane/#/ui-design?draft=lobby"
    fake.on("GET", "/api/plane/ui-designs", (200, {"ok": True, "drafts": [d]}))
    code, out, err = _go("ui-drafts", _planner(fake.url), public="https://relay.example")
    assert code == 0 and json.loads(out[0])["drafts"][0]["url"] == ""
    assert len(err) == 1 and "공개 주소 미설정" not in err[0] and "path" in err[0]


# ------------------------------------------------- resources (claunch-ucx1y)
# The fake answers in the shape gds6-0qw1.64 gives GET /api/resource-needs/unsecured.

def _need(need_id, kind, subject, uses, tried=()):
    return {"need_id": need_id, "row_id": need_id, "engine_kind": kind, "subject": subject,
            "status": "missing", "weak_only": all(u["strength"] == "weak" for u in uses),
            "content": {"found": False, "tried": list(tried), "reason": "r", "ref": "master",
                        "sha": "a" * 40, "checked_at": "2026-12-15T01:00:00Z", "checked_refs": []},
            "uses": uses}


def _use(frame, via, strength, place=None):
    u = {"frame_id": frame, "milestone": "M1", "position": 1, "work_id": "w", "work_title": "t",
         "via": via, "strength": strength, "evidence": "e"}
    if place:
        u["place"] = place
    return u


MEASURED = {"catalog_id": "c1", "ref": "master", "sha": "b" * 40,
            "checked_at": "2026-12-15T01:00:00Z"}
RESOURCES = {
    "ok": True, "measured": MEASURED,
    "counts": {"measured": 3, "found": 1, "missing": 2, "unmeasured": 0, "unsecured": 2},
    "unsecured": [
        _need("n1", "table", "items",
              [_use("fr-a", "field", "strong", {"file": "data/items.csv", "fields": ["id", "name"]})],
              tried=["items.csv", "items.json"]),
        _need("n2", "sound", "bgm", [_use("fr-a", "future-via", "weak")]),
    ],
    "by_scope": [{"frame_id": "fr-a", "milestone": "M1", "position": 1,
                  "rows": [{"need_id": "n1", "place": {"file": "data/items.csv",
                                                        "fields": ["id", "name"]}},
                           {"need_id": "n2"}]}],
    "weak_only": False,
}


def test_resources_prints_meta_counts_and_rows_per_scope(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, RESOURCES))
    code, out, err = _go("resources", _planner(fake.url))
    assert (code, err) == (0, [])
    text = "\n".join(out)
    assert "master@" + "b" * 12 in text and "2026-12-15T01:00:00Z" in text
    assert "counts: measured=3 found=1 missing=2 unmeasured=0 unsecured=2" in text
    assert "M1 #1 fr-a" in text
    assert "table:items" in text and "data/items.csv (id, name)" in text
    assert "tried: items.csv, items.json" in text
    assert fake.paths() == [("GET", "/api/resource-needs/unsecured")]


def test_resources_shows_a_weak_row_as_linked_by_name_only_and_keeps_an_unknown_via(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, RESOURCES))
    _, out, _ = _go("resources", _planner(fake.url))
    weak = [line for line in out if "sound:bgm" in line][0]
    assert "글에서 이름으로만 이어짐" in weak and "future-via" in weak
    strong = [line for line in out if "table:items" in line][0]
    assert "via field" in strong and "글에서 이름으로만" not in strong


@pytest.mark.parametrize("answer", [
    {"ok": True, "measured": None, "counts": {"measured": 0, "found": 0, "missing": 0,
                                               "unmeasured": 211, "unsecured": 0},
     "unsecured": [], "by_scope": []},
    {"ok": True, "measured": MEASURED, "counts": {"measured": 0, "found": 0, "missing": 0,
                                                   "unmeasured": 5, "unsecured": 0},
     "unsecured": [], "by_scope": []},
])
def test_resources_before_a_measurement_says_so_and_exits_0(fake, answer):
    fake.on("GET", "/api/resource-needs/unsecured", (200, answer))
    code, out, err = _go("resources", _planner(fake.url))
    assert (code, err) == (0, [])
    assert out[-1] == milestone_gds6.RESOURCES_UNMEASURED
    assert "카탈로그 다시 읽기 필요(사람 몫)" in out[-1]


def test_resources_json_is_the_servers_answer_as_it_is(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, RESOURCES))
    code, out, err = _go("resources", _planner(fake.url), json=True)
    assert (code, err) == (0, []) and len(out) == 1
    assert json.loads(out[0]) == RESOURCES


def test_resources_never_posts_and_the_path_is_get_only(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, RESOURCES))
    _go("resources", _planner(fake.url))
    assert all(m == "GET" for m, _ in fake.paths())
    for method in ("POST", "DELETE"):
        with pytest.raises(ValueError):
            milestone_gds6.call("http://127.0.0.1:1", "w", method, "/api/resource-needs/unsecured")
    with pytest.raises(ValueError):
        milestone_gds6.call("http://127.0.0.1:1", "w", "POST", "/api/catalog")


def test_resources_404_names_an_older_gds6_and_a_server_error_is_refused(fake):
    code, out, err = _go("resources", _planner(fake.url))  # fake answers 404 for an unknown route
    assert code == 1 and out == [] and "옛 gds6" in err[0] and "404" in err[0]
    fake.on("GET", "/api/resource-needs/unsecured", (500, {"error": "boom"}))
    code, out, err = _go("resources", _planner(fake.url))
    assert code == 1 and "boom" in err[0] and "옛 gds6" not in err[0]


def test_resources_unreachable_server_is_exit_2():
    assert _go("resources", _planner("http://127.0.0.1:1"))[0] == 2


def test_resources_sends_the_same_bearer_header_as_the_other_ops(monkeypatch):
    monkeypatch.setenv(planner_http.TOKEN_ENV, " tok-1 ")
    monkeypatch.delenv(planner_http.TOKEN_FILE_ENV, raising=False)
    seen = _Seen()
    out, err = [], []
    code = milestone_gds6.run("resources", _planner("http://gds6.invalid"), {},
                              out.append, err.append, opener=seen)
    assert code == 0
    assert seen.reqs[0].get_header("Authorization") == "Bearer tok-1"
    assert seen.reqs[0].full_url.endswith("/w/ws%20one/api/resource-needs/unsecured")


# ------------------------------------------- resources --ensure (claunch-0136j)
# The fake answers in the shapes of gds6 7521e10e: POST /api/catalog/ensure
# (server.ts; fresh 200, started/joined 202, skipped 200) and GET
# /api/catalog/status (last, measuring, last_error).

def _unsecured(n):
    return {**RESOURCES, "counts": {**RESOURCES["counts"], "unsecured": n}}


JOB = {"started_at": "2026-12-16T05:00:00.000Z", "triggers": ["scheduler"], "measure": "full"}
LAST = {"catalog_id": "c2", "finished_at": "2026-12-16T05:20:00.000Z",
        "measured_ref": "milestone/M1", "measured_sha": "c" * 40}


def _ensure(fake, **opts):
    return _go("resources", _planner(fake.url), ensure=True, **opts)


def test_ensure_fresh_measures_nothing_and_says_so(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (200, {"ok": True, "state": "fresh", "measuring": None,
                                                  "last_error": None}))
    code, out, err = _ensure(fake, json=True)
    rec = json.loads(out[0])
    assert (code, err) == (0, [])
    assert rec["state"] == "fresh" and rec["fresh"] is True and rec["result"] == "fresh"
    assert rec["unsecured"] == {"before": 2, "after": None}
    assert [p for p in fake.paths() if p[0] == "POST"] == [("POST", "/api/catalog/ensure")]
    assert fake.seen[1][2] == {"trigger": "scheduler"}


def test_ensure_without_waiting_leaves_the_result_unconfirmed(fake):
    """s1433: a run that did not wait prints 'started, result unconfirmed' and
    no after value -- the count before is never shown as the count after."""
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": JOB,
                                                  "last_error": None}))
    code, out, err = _ensure(fake)
    assert (code, err) == (0, [])
    assert out[-1] == milestone_gds6.ENSURE_UNCONFIRMED == "실측 시작됨 — 결과 미확인"
    assert not any("→" in line for line in out)
    code, out, _ = _ensure(fake, json=True)
    rec = json.loads(out[0])
    assert rec["result"] == "unconfirmed" and rec["waited"] is False
    assert rec["unsecured"] == {"before": 2, "after": None}
    assert rec["finished_at"] is None and rec["measured_sha"] is None
    assert ("GET", "/api/catalog/status") not in fake.paths()


def test_ensure_waits_for_the_measurement_and_reports_before_and_after(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(5)), (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "joined", "measuring": JOB,
                                                  "last_error": None}))
    fake.on("GET", "/api/catalog/status",
            (200, {"ok": True, "measuring": JOB, "last": None, "last_error": None}),
            (200, {"ok": True, "measuring": None, "last": LAST, "last_error": None}))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0)
    assert (code, err) == (0, [])
    text = "\n".join(out)
    assert "합류(joined)" in text and "2026-12-16T05:20:00.000Z" in text
    assert "milestone/M1@" + "c" * 12 in text and "미확보 5 → 2" in text
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(5)), (200, _unsecured(2)))
    fake.on("GET", "/api/catalog/status",
            (200, {"ok": True, "measuring": None, "last": LAST, "last_error": None}))
    rec = json.loads(_ensure(fake, ensure_wait=60, poll=0, json=True)[1][0])
    assert rec["result"] == "measured" and rec["unsecured"] == {"before": 5, "after": 2}
    assert rec["measured_sha"] == "c" * 40 and rec["catalog_id"] == "c2"


def test_ensure_a_wait_that_runs_out_is_exit_5_and_unconfirmed(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": JOB}))
    fake.on("GET", "/api/catalog/status", (200, {"ok": True, "measuring": JOB, "last": LAST}))
    # The clock is resources_ensure's own argument: patching time.monotonic
    # would move every timeout in the process, the HTTP calls' included.
    ticks = iter(range(0, 1000, 10))
    out, err, slept = [], [], []
    conn = milestone_gds6.connection(_planner(fake.url))
    code = milestone_gds6.resources_ensure(conn, out.append, err.append, as_json=True,
                                           wait_timeout=25, poll=1, clock=lambda: next(ticks),
                                           sleep=slept.append)
    assert slept and set(slept) == {1}
    rec = json.loads(out[0])
    assert code == planner_http.EXIT["timeout"] == 5
    assert rec["result"] == "timeout" and rec["unsecured"]["after"] is None
    assert rec["finished_at"] is None   # the last measurement is an older one


def test_ensure_a_measurement_that_failed_is_exit_1_with_the_reason(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": JOB}))
    fake.on("GET", "/api/catalog/status", (200, {
        "ok": True, "measuring": None, "last": LAST,
        "last_error": {"at": "2026-12-16T05:03:00.000Z", "triggers": ["scheduler"],
                       "message": "commandlet exited 3"}}))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0)
    assert code == 1 and "commandlet exited 3" in err[0]


def test_ensure_skipped_is_exit_1_with_gds6s_reason(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (200, {"ok": True, "state": "skipped",
                                                  "reason": "no engine root"}))
    code, out, err = _ensure(fake)
    assert code == 1 and "no engine root" in err[0]


def test_ensure_tells_4xx_5xx_and_no_answer_apart(fake):
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (403, {"error": "no"}))
    assert _ensure(fake)[0] == 1
    fake.on("POST", "/api/catalog/ensure", (500, {"error": "boom"}))
    code, out, err = _ensure(fake, json=True)
    assert code == milestone_gds6.EXIT_SERVER_ERROR == 12
    assert "boom" in err[0] and json.loads(out[0])["result"] == "server_error"
    assert _go("resources", _planner("http://127.0.0.1:1"), ensure=True)[0] == 2


def test_ensure_exit_12_is_no_other_milestone_commands_code():
    from claude_launcher import milestone
    others = set(planner_http.EXIT.values()) | {
        milestone_gds6.EXIT_SPEC_CONFLICT, 9, milestone_gds6.EXIT_DECISION_CONFLICT,
        milestone.EXIT_PREREQ_MISMATCH}
    assert milestone_gds6.EXIT_SERVER_ERROR not in others


def test_ensure_an_older_gds6_without_the_unsecured_list_still_measures(fake):
    fake.on("POST", "/api/catalog/ensure", (200, {"ok": True, "state": "fresh"}))
    code, out, _ = _ensure(fake, json=True)
    assert code == 0 and json.loads(out[0])["unsecured"] == {"before": None, "after": None}


def test_ensure_carries_the_sessions_header_equal_to_the_scheduler_caller(monkeypatch):
    """The px83d gateway: a session's --ensure sends X-Gds6-Session equal to
    the caller string the scheduler writes with; a person's shell sends none."""
    seen = []

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url,
                     req.get_header(planner_http.SESSION_HEADER.capitalize())))
        raise urllib.error.URLError("stop here")
    for session in ("s9", ""):
        out, err = [], []
        milestone_gds6.run("resources", _planner("http://gds6.invalid"), {"ensure": True},
                           out.append, err.append, opener=opener, session=session)
    assert seen[0][2] == planner_scheduler.caller_name("s9") == "claunch:s9"
    assert seen[-1][2] is None


def test_ensure_has_no_forced_measurement():
    """forced (measure even when current) is a person's button in gds6."""
    from claude_launcher import cli
    parser = cli.build_parser()
    ok = parser.parse_args(["milestone", "gds6", "resources", "--spec", "s", "--ensure", "--wait", "1800"])
    assert (ok.ensure, ok.ensure_wait) == (True, 1800.0)
    with pytest.raises(SystemExit):
        parser.parse_args(["milestone", "gds6", "resources", "--spec", "s", "--ensure", "--force"])
    with pytest.raises(SystemExit):
        parser.parse_args(["milestone", "gds6", "resources", "--spec", "s", "--ensure", "--forced"])
    with pytest.raises(ValueError):
        milestone_gds6.call("http://127.0.0.1:1", "w", "POST", "/api/catalog")


def test_ensure_and_wait_belong_to_resources(fake):
    assert _go("status", _planner(fake.url), run="r", ensure=True)[0] == 64
    assert _go("resources", _planner(fake.url), ensure_wait=5)[0] == 64


# ------------------------- --ensure: timestamps and 4xx counts (claunch-v8hpq)

def _status_with(last_error, last=LAST):
    return (200, {"ok": True, "measuring": None, "last": last, "last_error": last_error})


def _ensure_started(fake, started_at="2026-12-16T05:00:00.000Z", **job_extra):
    job = {"triggers": ["scheduler"], "measure": "full", **job_extra}
    if started_at is not None:
        job["started_at"] = started_at
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": job}))


@pytest.mark.parametrize("started, at", [
    # the same instant in different spellings: still this run's failure
    ("2026-12-16T05:00:00.000Z", "2026-12-16T05:00:00Z"),
    ("2026-12-16T05:00:00.000Z", "2026-12-16T05:00:00+00:00"),
    ("2026-12-16T05:00:00Z", "2026-12-16T05:00:00.000Z"),
    ("2026-12-16T05:00:00+00:00", "2026-12-16T05:00:00.1Z"),
    ("2026-12-16T05:00:00", "2026-12-16T05:00:00Z"),          # no zone reads as UTC
    ("2026-12-16T05:00:00Z", "2026-12-16T14:00:00+09:00"),    # another offset, same instant
])
def test_ensure_compares_the_error_time_as_an_instant_not_a_string(fake, started, at):
    _ensure_started(fake, started)
    fake.on("GET", "/api/catalog/status", _status_with({"at": at, "message": "이번 실패"}))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0, json=True)
    rec = json.loads(out[0])
    assert code == 1 and rec["result"] == "failed" and "이번 실패" in err[0]


@pytest.mark.parametrize("started, at", [
    ("2026-12-16T05:00:00.000Z", "2026-12-16T04:59:59Z"),
    ("2026-12-16T05:00:00Z", "2026-12-16T05:00:00+09:00"),
])
def test_ensure_an_older_error_is_ignored_when_both_times_parse(fake, started, at):
    # an older error in another spelling: with a string compare the +09:00
    # one (04:00Z) or the earlier bare one could sort the other way
    _ensure_started(fake, started)
    fake.on("GET", "/api/catalog/status", _status_with({"at": at, "message": "지난 실패"}))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0, json=True)
    rec = json.loads(out[0])
    assert code == 0 and rec["result"] == "measured" and rec["last_error"] is None


@pytest.mark.parametrize("started, at", [
    (None, "2026-12-16T05:03:00.000Z"),                  # no started_at at all
    ("", "2026-12-16T05:03:00.000Z"),
    ("not a time", "2026-12-16T05:03:00.000Z"),
    ("2026-12-16T05:00:00.000Z", None),                  # error has no at
    ("2026-12-16T05:00:00.000Z", "yesterday"),
])
def test_ensure_a_failure_it_cannot_place_in_time_is_unconfirmed(fake, started, at):
    # Not this run's failure, and not a confirmed measurement either: result
    # unconfirmed, exit like a run that did not wait, the error kept as it
    # is, and no after count read (claunch-v8hpq, s1433 decision).
    _ensure_started(fake, started)
    failure = {"at": at, "message": "오류 원문", "triggers": ["scheduler"]}
    fake.on("GET", "/api/catalog/status", _status_with(failure))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0, json=True)
    rec = json.loads(out[0])
    assert code == 0 and rec["result"] == "unconfirmed"
    assert rec["last_error"] == failure
    assert rec["last_error_attribution"] == "unknown"
    assert rec["unsecured"] == {"before": 2, "after": None}
    assert "오류 원문" in err[0] and "알 수 없음" in err[0]
    assert str(at) in err[0] if at else True
    assert fake.paths().count(("GET", "/api/resource-needs/unsecured")) == 1   # after not read
    # the human output says the same
    _ensure_started(fake, started)
    fake.on("GET", "/api/catalog/status", _status_with(failure))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0)
    assert code == 0
    text = "\n".join(out + err)
    assert milestone_gds6.ENSURE_UNCONFIRMED in text and "오류 원문" in text and "→" not in text


@pytest.mark.parametrize("status", [400, 401, 403, 422])
def test_ensure_a_4xx_reading_the_unsecured_count_leaves_it_unknown_and_measures(fake, status):
    # the after read succeeds (2): only the before read was refused
    fake.on("GET", "/api/resource-needs/unsecured", (status, {"error": "no"}), (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": JOB}))
    fake.on("GET", "/api/catalog/status", _status_with(None))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0, json=True)
    rec = json.loads(out[0])
    assert code == 0 and rec["result"] == "measured"
    assert rec["unsecured"] == {"before": None, "after": 2, "before_note": f"HTTP {status}"}
    assert ("POST", "/api/catalog/ensure") in fake.paths()
    fake.on("GET", "/api/resource-needs/unsecured", (status, {"error": "no"}), (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (202, {"ok": True, "state": "started", "measuring": JOB}))
    fake.on("GET", "/api/catalog/status", _status_with(None))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0)
    assert code == 0 and f"미확보 알 수 없음(HTTP {status}) → 2" in "\n".join(out)


def test_ensure_a_4xx_reading_the_after_count_is_noted_too(fake):
    _ensure_started(fake)
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)), (403, {"error": "no"}))
    fake.on("GET", "/api/catalog/status", _status_with(None))
    code, out, err = _ensure(fake, ensure_wait=60, poll=0, json=True)
    rec = json.loads(out[0])
    assert code == 0 and rec["result"] == "measured"
    assert rec["unsecured"] == {"before": 2, "after": None, "after_note": "HTTP 403"}


@pytest.mark.parametrize("status, want", [(400, 1), (403, 1), (404, 1), (500, 12)])
def test_ensure_a_4xx_of_the_ensure_post_itself_still_decides_the_exit(fake, status, want):
    # (c): the count read is optional; the ensure POST is not -- its 4xx is
    # not swallowed (and 5xx is still 12).
    fake.on("GET", "/api/resource-needs/unsecured", (200, _unsecured(2)))
    fake.on("POST", "/api/catalog/ensure", (status, {"error": "refused"}))
    code, out, err = _ensure(fake, json=True)
    assert code == want
    if want == 12:
        assert json.loads(out[0])["result"] == "server_error"
    else:
        assert "gds6 서버가 거절했다" in err[0]
