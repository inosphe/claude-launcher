"""An agent stops a gds6 run itself and reports it (claunch-5snza).

``claunch milestone unlock stop <scope> --apply`` sends the stop as the
calling agent session -- ``caller_kind: "agent"`` with the session in the
``x-gds6-session`` header (gds6-0qw1.78) -- with no person's card. Once gds6
has written it: a one-line report into ``--thread``, ``STOPPED`` on the
scope's issue, a notice to the waiting sessions (the scope issue's assignee,
the sessions JOINED to it, ``--notify``). A refusal posts nothing.

gds6 is a fake HTTP server speaking the draft answer of gds6-0qw1.78:
``201 {written, action_id, lost: {open_questions, chosen_answers,
last_job}}``; ``409 job_running``/``job_queued``; ``403`` when the
permission is off. The answer's exact shape is not final; only
``planner_scheduler.agent_stop_result`` reads it.
"""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import (cli_milestone, daemon_client, milestone, milestone_gds6,
                             milestone_unlock as mu, planner_http, planner_scheduler as ps)

LOST = {"open_questions": [{"id": "q1"}, {"id": "q2"}], "chosen_answers": [{"id": "a1"}],
        "last_job": {"job_id": "job-7", "kind": "review", "status": "done"}}


class FakeGds6:
    """Answers ``POST .../runs/<run>/stop`` with ``self.answer``."""

    def __init__(self):
        self.calls = []
        self.answer = (201, {"ok": True, "written": True, "action_id": "act-1", "lost": LOST})
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.calls.append({"path": self.path, "body": body,
                                    "session": self.headers.get(planner_http.SESSION_HEADER)})
                status, doc = outer.answer
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gds6():
    fake = FakeGds6()
    yield fake
    fake.close()


class Board:
    """The scope's issue: an assignee and a JOINED session."""

    def __init__(self, fail_comment=False):
        self.comments = []
        self.fail_comment = fail_comment

    def show(self, issue):
        return {"id": issue, "assignee": "w1",
                "comments": [{"text": "JOINED: session w2 was created on this issue while w1 holds it"},
                             {"text": "an unrelated note"}]}

    def comment(self, issue, text):
        if self.fail_comment:
            raise milestone.MilestoneError("board is read-only")
        self.comments.append((issue, text))


class Daemon:
    """The claunch daemon as the CLI reaches it."""

    def __init__(self, fail=()):
        self.posts = []
        self.fail = fail

    def post(self, path, body):
        if any(f in path for f in self.fail):
            raise daemon_client.DaemonClientError(f"refused {path}")
        self.posts.append((path, body))
        return {"message": {"id": "m-1"}} if path.endswith("/messages") else {"ok": True}


def conn(fake, session="s9"):
    return {"server": fake.url, "workspace": "ws1", "milestone": "", "session": session}


def _cli(monkeypatch, gds6, board, daemon, *argv, session="s9", scope="claunch-s3"):
    monkeypatch.setattr(cli_milestone, "_board", lambda args: board)
    monkeypatch.setattr(cli_milestone, "_caller_session", lambda: session)
    monkeypatch.setattr(milestone, "find_epic", lambda b, spec: {"id": "e1"})
    monkeypatch.setattr(milestone, "planner_of", lambda b, epic: {})
    monkeypatch.setattr(milestone_gds6, "connection", lambda planner, sess: conn(gds6, sess))
    monkeypatch.setattr(mu, "stop_run_of", lambda *a, **k: {"run": "run.5a1", "scope": scope,
                                                           "frame": "fr-7"})
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda **k: (daemon, {}))
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "unlock", "--spec", "m1", *argv])
    return args.func(args)


STOP = ("stop", "claunch-s3", "--reason", "선행 범위가 사라졌다", "--thread", "th-abc123", "--apply")


# -- the gds6 call ---------------------------------------------------------------

def test_the_agent_stop_carries_caller_kind_agent_and_the_sessions_header(gds6):
    ans = ps.stop_by_agent(conn(gds6), "run.5a1", caller="claunch:s9", reason="r", request_id="rid-1")
    call = gds6.calls[-1]
    assert call["path"].endswith("/api/scheduler/runs/run.5a1/stop")
    assert call["session"] == "claunch:s9"
    assert call["body"]["caller_kind"] == "agent" and call["body"]["caller"] == "claunch:s9"
    assert call["body"]["request_id"] == "rid-1" and "dry_run" not in call["body"]
    assert "person" not in call["body"] and "expect" not in call["body"]
    assert ans["action_id"] == "act-1"


def test_the_agent_stop_needs_a_session_and_takes_no_dry_run(gds6):
    with pytest.raises(ValueError, match="names its session"):
        ps.stop_by_agent(conn(gds6, session=""), "run.5a1", caller="claunch:s9", reason="r")
    with pytest.raises(ValueError, match="judgement"):
        ps.stop_by_agent(conn(gds6), "run.5a1", caller="claunch:s9", reason="r", dry_run=True)
    assert gds6.calls == []


def test_the_reader_takes_the_draft_shape_and_leaves_missing_keys_unknown():
    full = ps.agent_stop_result({"written": True, "action_id": "act-1", "lost": LOST})
    assert full["written"] and full["action_id"] == "act-1" and full["lost"] == LOST
    flat = ps.agent_stop_result({"written": True, "action_id": "a", "open_questions": 3})
    assert flat["lost"] == {"open_questions": 3, "chosen_answers": None, "last_job": None}
    assert ps.agent_stop_result(None) == {"written": False, "action_id": "", "replayed": False,
                                          "lost": {k: None for k in ps.LOST_KEYS}}
    out = {"run": "run.5a1", "scope": "", "frame": "", "result": flat}
    line = mu.agent_stop_report(out, "s9", "r")
    assert "열린 질문 3" in line and "고른 답 알 수 없음" in line and "마지막 작업 알 수 없음" in line


# -- the CLI ---------------------------------------------------------------------

def test_a_written_stop_is_reported_noted_and_told(gds6, monkeypatch, capsys):
    board, daemon = Board(), Daemon()
    assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--notify", "w3", "s9", "w1",
                "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "stopped" and out["run"] == "run.5a1"
    assert out["answer"]["lost"] == LOST          # the raw gds6 answer travels in --json
    assert out["stop"]["action_id"] == "act-1"
    # (a) the report, as the session, naming scope and frame and what was lost
    path, body = daemon.posts[0]
    assert path == "/api/threads/th-abc123/messages" and body["session"] == "s9"
    assert "embeds" not in body
    text = body["text"]
    assert text.startswith("run.run.5a1 중단됨 (agent: s9) [scope claunch-s3, frame fr-7]")
    assert "선행 범위가 사라졌다" in text
    assert "열린 질문 2" in text and "고른 답 1" in text and "job-7 review done" in text
    assert out["thread"] == "th-abc123" and out["report"] == text
    assert out["thread_post"] == "posted m-1" and out["board"] == "written"
    # (b) STOPPED on the scope's issue, in the person path's form
    assert board.comments == [("claunch-s3", "STOPPED: run run.5a1 action act-1 by agent:s9 — "
                                              "선행 범위가 사라졌다")]
    # (c) assignee, JOINED, --notify; never the caller, never twice
    told = [(p, b) for p, b in daemon.posts if p.endswith("/deliver")]
    assert [p for p, _ in told] == ["/api/sessions/w1/deliver", "/api/sessions/w2/deliver",
                                    "/api/sessions/w3/deliver"]
    assert all(b == {"text": "run.run.5a1 중단됨 (agent: s9)", "defer": True} for _, b in told)
    assert out["notified"] == ["w1", "w2", "w3"]


def test_the_plain_output_says_who_was_told(gds6, monkeypatch, capsys):
    assert _cli(monkeypatch, gds6, Board(), Daemon(fail=("/sessions/w2/",)), *STOP) == 0
    text = capsys.readouterr().out
    assert "notified: w1" in text and "not notified: w2" in text


def test_a_refused_stop_posts_nothing(gds6, monkeypatch, capsys):
    for status, code in ((409, "job_running"), (409, "job_queued"), (403, "agent_not_allowed")):
        gds6.answer = (status, {"ok": False, "error": "no", "code": code})
        board, daemon = Board(), Daemon()
        assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--json") == 1
        out = json.loads(capsys.readouterr().out)
        assert out["result"] == "refused" and out["code"] == code
        assert daemon.posts == [] and board.comments == []


def test_apply_outside_a_session_sends_nothing(gds6, monkeypatch):
    daemon = Daemon()
    assert _cli(monkeypatch, gds6, Board(), daemon, *STOP, session="") == 64
    assert gds6.calls == [] and daemon.posts == []


def test_notify_without_apply_is_a_usage_error(gds6, monkeypatch):
    argv = [a for a in STOP if a != "--apply"]
    assert _cli(monkeypatch, gds6, Board(), Daemon(), *argv, "--notify", "w3") == 64
    assert gds6.calls == []


def test_steps_after_a_written_stop_fail_without_changing_the_exit(gds6, monkeypatch, capsys):
    board, daemon = Board(fail_comment=True), Daemon(fail=("/messages",))
    assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["thread"] == "th-abc123" and out["result"] == "stopped"
    assert out["thread_post"].startswith("failed:")
    assert out["board"].startswith("failed:")
    assert out["notified"] == ["w1", "w2"]


def test_a_run_without_a_scope_tells_only_the_named_sessions(gds6, monkeypatch, capsys):
    board, daemon = Board(), Daemon()
    assert _cli(monkeypatch, gds6, board, daemon, "stop", "fr-7", "--reason", "r",
                "--thread", "th-abc123", "--apply", "--notify", "w9", "--json", scope="") == 0
    out = json.loads(capsys.readouterr().out)
    assert board.comments == [] and out["notified"] == ["w9"]
    assert "[frame fr-7]" in out["report"]
