"""An agent stops a gds6 run itself and reports it (claunch-5snza).

``claunch milestone unlock stop <scope> --apply`` sends the stop as the
calling agent session -- ``caller_kind: "agent"`` with the session in the
``x-gds6-session`` header (gds6-0qw1.78) -- with no person's card. Once gds6
has written it: a one-line report into ``--thread``, ``STOPPED`` on the
scope's issue, a notice to the waiting sessions (the scope issue's assignee,
the sessions JOINED to it, ``--notify``). A refusal posts nothing.

gds6 is a fake HTTP server speaking the shape of gds6-0qw1.78 (s6451
th-16de28 m-4314a3c6, the GDS6 AGENT STOP SHAPE comment on claunch-5snza):
``201 {written, stopped_by, lost: {open_questions: int, chosen_answers:
[{key, option, by}], last_job: {job_id, status, attempts} | null},
action_id, ...}``; the same request id again ``200 replayed: true``;
refusals 400 agent_needs_session/caller_mismatch/bad_reason, 404 no_run,
409 run_ended/job_active/request_id_reused. Only
``planner_scheduler.agent_stop_result`` reads the answer. The permission
``milestone.run.stop.agent`` is claunch's (gds6 cannot read it): denied, the
CLI exits 9 without calling gds6.
"""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import (cli_milestone, daemon_client, milestone, milestone_gds6,
                             milestone_unlock as mu, planner_http, planner_scheduler as ps)

LOST = {"open_questions": 2, "chosen_answers": [{"key": "k1", "option": "A", "by": "user"}],
        "last_job": {"job_id": "job-7", "status": "abandoned", "attempts": "3/3"}}
WRITTEN = {"ok": True, "written": True, "needs_person": False, "action_id": "act-1",
           "kind": "stop_run", "run_id": "run.5a1", "frame_id": "fr-7", "revertible": False,
           "stopped_by": {"kind": "agent", "session": "claunch:s9", "reason": "r", "at": "t"},
           "lost": LOST}


class FakeGds6:
    """Answers ``POST .../runs/<run>/stop`` with ``self.answer``."""

    def __init__(self):
        self.calls = []
        self.answer = (201, WRITTEN)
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


def test_the_reader_takes_the_posted_shape():
    full = ps.agent_stop_result(WRITTEN)
    assert full["written"] and full["action_id"] == "act-1" and not full["replayed"]
    assert full["stopped_by"]["kind"] == "agent"
    assert {k: full["lost"][k] for k in ps.LOST_KEYS} == LOST
    out = {"run": "run.5a1", "scope": "", "frame": "", "result": full}
    assert mu.agent_stop_report(out, "sched", "선행이 없다") == (
        "run.run.5a1 중단(agent: sched, 이유: 선행이 없다) -- 열린 질문 2, 고른 답 1, "
        "마지막 job abandoned 3/3")


def test_a_replayed_answer_is_a_written_stop():
    again = ps.agent_stop_result({"ok": True, "replayed": True, "action_id": "act-1", "lost": LOST})
    assert again["written"] and again["replayed"] and again["action_id"] == "act-1"


def test_a_key_gds6_did_not_send_is_unknown_and_a_null_job_is_none():
    sent_null = ps.agent_stop_result({"written": True, "lost": {"open_questions": 0,
                                                                "chosen_answers": [],
                                                                "last_job": None}})
    out = {"run": "r1", "scope": "", "frame": "", "result": sent_null}
    assert mu.agent_stop_report(out, "s9", "x").endswith("열린 질문 0, 고른 답 0, 마지막 job 없음")
    unsent = ps.agent_stop_result({"written": True})
    out = {"run": "r1", "scope": "", "frame": "", "result": unsent}
    assert mu.agent_stop_report(out, "s9", "x").endswith(
        "열린 질문 알 수 없음, 고른 답 알 수 없음, 마지막 job 알 수 없음")


# -- the CLI ---------------------------------------------------------------------

def test_a_written_stop_is_reported_noted_and_told(gds6, monkeypatch, capsys):
    board, daemon = Board(), Daemon()
    assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--notify", "w3", "s9", "w1",
                "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "stopped" and out["run"] == "run.5a1"
    # the raw gds6 answer travels in --json (with the request id the call sent)
    assert {k: v for k, v in out["answer"].items() if k != "request_id"} == WRITTEN
    assert out["answer"]["request_id"].startswith("claunch:s9:")
    assert out["stop"]["action_id"] == "act-1"
    # (a) the report, as the session, naming scope and frame and what was lost
    path, body = daemon.posts[0]
    assert path == "/api/threads/th-abc123/messages" and body["session"] == "s9"
    assert "embeds" not in body
    text = body["text"]
    assert text == ("run.run.5a1 중단(agent: s9, 이유: 선행 범위가 사라졌다) "
                    "[scope claunch-s3, frame fr-7] -- 열린 질문 2, 고른 답 1, 마지막 job abandoned 3/3")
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
    for status, code, exit_ in ((409, "job_active", 1), (409, "run_ended", 1),
                                (409, "request_id_reused", 1), (404, "no_run", 1),
                                (400, "bad_reason", 64), (400, "caller_mismatch", 64),
                                (400, "agent_needs_session", 64)):
        body = {"ok": False, "error": "no", "code": code}
        if code == "job_active":
            body["lost"] = LOST
        gds6.answer = (status, body)
        board, daemon = Board(), Daemon()
        assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--json") == exit_, code
        out = json.loads(capsys.readouterr().out)
        assert out["code"] == code and out["result"] == ("usage" if exit_ == 64 else "refused")
        assert daemon.posts == [] and board.comments == []
        if code == "job_active":
            assert out["lost"]["last_job"]["status"] == "abandoned"


def test_a_replayed_stop_is_reported_like_a_written_one(gds6, monkeypatch, capsys):
    gds6.answer = (200, {**WRITTEN, "replayed": True})
    daemon = Daemon()
    assert _cli(monkeypatch, gds6, Board(), daemon, *STOP, "--json") == 0
    assert json.loads(capsys.readouterr().out)["stop"]["replayed"] is True
    assert daemon.posts[0][0] == "/api/threads/th-abc123/messages"


def test_a_denied_permission_exits_9_without_calling_gds6(gds6, monkeypatch, capsys):
    from claude_launcher import cli_spec, store
    store.update(lambda doc: doc.setdefault("permissions", {}).update(
        {"milestone.run.stop.agent": {"agent": "deny"}}))
    monkeypatch.setattr(cli_spec, "_actor", lambda: {"kind": "agent", "name": "s9"})
    daemon = Daemon()
    assert _cli(monkeypatch, gds6, Board(), daemon, *STOP) == 9
    assert "milestone.run.stop.agent" in capsys.readouterr().err
    assert gds6.calls == [] and daemon.posts == []
    # the shipped default lets the agent through
    store.update(lambda doc: doc["permissions"].pop("milestone.run.stop.agent"))
    assert _cli(monkeypatch, gds6, Board(), Daemon(), *STOP) == 0


def test_apply_outside_a_session_sends_nothing(gds6, monkeypatch):
    daemon = Daemon()
    assert _cli(monkeypatch, gds6, Board(), daemon, *STOP, session="") == 64
    assert gds6.calls == [] and daemon.posts == []


def test_stop_apply_without_a_session_reads_nothing_from_gds6(gds6, monkeypatch):
    # claunch-5snza review: the session is checked before the run is
    # resolved against gds6, not only inside stop_by_agent.
    looked = []
    monkeypatch.setattr(mu, "stop_run_of", lambda *a, **k: looked.append(a) or {
        "run": "run.5a1", "scope": "", "frame": ""})
    with pytest.raises(ValueError, match="session"):
        mu.stop_apply(Board(), "m1", "claunch-s3", reason="r", conn=conn(gds6, ""),
                      caller="claunch:s9")
    assert looked == [] and gds6.calls == []


def test_an_answer_that_did_not_write_is_a_refusal(gds6, monkeypatch, capsys):
    # claunch-5snza review: a 2xx answer without written: true (and not
    # replayed) is no stop -- nothing is reported, commented or notified.
    gds6.answer = (201, {"ok": True, "written": False, "action_id": ""})
    board, daemon = Board(), Daemon()
    assert _cli(monkeypatch, gds6, board, daemon, *STOP, "--json") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "refused"
    assert daemon.posts == [] and board.comments == []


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
