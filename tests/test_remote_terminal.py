"""Remote terminals (claunch-supqt, docs/remote-terminal.md): enrolment,
grants judged per command, expiry and revocation, the job round trip,
masking across chunk boundaries, the remote runner and the CLI's person-only
verbs."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from claude_launcher import terminal_redact
from claude_launcher.daemon import terminal_hub
from claude_launcher.daemon.terminal_hub import TerminalError, TerminalHub

SECRET = "s" * 40
WIN = {"os": "windows", "arch": "amd64", "release": "11"}
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Told:
    def __init__(self) -> None:
        self.lines = []

    def __call__(self, session, message) -> bool:
        self.lines.append((session, message))
        return True


def _hub(tmp_path, clock=None, **kw) -> TerminalHub:
    kw.setdefault("notify", Told())
    return TerminalHub(tmp_path / "terminal", clock=clock or Clock(), **kw)


def _enrolled(hub, name="pc1", platform=WIN) -> dict:
    tid = hub.register({"protocol": 1, "name": name, "platform": dict(platform),
                        "version": "0.1", "enroll_secret": SECRET})["terminal_id"]
    hub.approve_terminal(tid)
    token = hub.register_status({"protocol": 1, "terminal_id": tid,
                                 "enroll_secret": SECRET})["token"]
    return hub.authenticate(f"Bearer {token}")


def _granted(hub, session="s1", expiry="1h", name="pc1"):
    rid = hub.request_access(session, name, "lfs check")["request"]["id"]
    return hub.approve_request(rid, expiry)


# ---- masking ------------------------------------------------------------- #

def test_line_redactor_masks_a_token_split_across_chunks():
    red = terminal_redact.LineRedactor()
    line = f"remote: Authorization: Bearer {TOKEN}\n"
    out = red.feed(line[:25]) + red.feed(line[25:40]) + red.feed(line[40:]) + red.flush()
    assert TOKEN not in out and TOKEN[:12] not in out
    assert out.startswith("remote: Authorization: ") and out.endswith("***\n")


def test_line_redactor_masks_github_tokens_and_url_userinfo():
    red = terminal_redact.LineRedactor()
    text = f"push https://bot:{TOKEN}@github.com/x.git\nGH_TOKEN={TOKEN}\nplain {TOKEN} end"
    out = "".join(red.feed(text[i:i + 7]) for i in range(0, len(text), 7)) + red.flush()
    assert TOKEN not in out
    assert "https://***@github.com/x.git" in out and "plain *** end" in out


def test_line_redactor_sends_a_long_line_without_newline():
    red = terminal_redact.LineRedactor(max_pending=100)
    assert red.feed("x" * 50) == ""
    assert red.feed("y" * 60) == "x" * 50 + "y" * 60
    assert red.flush() == ""


def test_line_redactor_masks_given_secret_values():
    red = terminal_redact.LineRedactor(["hunter2-secret"])
    assert red.feed("pw is hunter2-secret\n") == "pw is ***\n"


# ---- enrolment and grants ------------------------------------------------- #

def test_enrolment_hands_the_token_until_first_use(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    assert rec["status"] == "approved" and "token_plain" not in rec
    st = hub.register_status({"protocol": 1, "terminal_id": rec["terminal_id"],
                              "enroll_secret": SECRET})
    assert "token" not in st
    with pytest.raises(TerminalError) as exc:
        hub.register_status({"protocol": 1, "terminal_id": rec["terminal_id"],
                             "enroll_secret": "x" * 40})
    assert exc.value.code == "token_mismatch"


def test_a_command_without_a_grant_is_refused_and_never_queued(tmp_path):
    hub = _hub(tmp_path)
    _enrolled(hub)
    with pytest.raises(TerminalError) as exc:
        hub.exec("s1", "pc1", "git lfs env")
    assert exc.value.status == 403 and exc.value.code == "terminal_no_grant"
    assert hub.jobs == {} and not any(hub._queues.values())


def test_request_is_one_per_session_and_terminal(tmp_path):
    hub = _hub(tmp_path)
    _enrolled(hub)
    first = hub.request_access("s1", "pc1", "why")
    again = hub.request_access("s1", "pc1", "why again")
    assert first["request"]["id"] == again["request"]["id"]
    hub.approve_request(first["request"]["id"], "forever")
    assert hub.request_access("s1", "pc1")["status"] == "granted"
    # Another session's grant is not this one's.
    with pytest.raises(TerminalError):
        hub.exec("s2", "pc1", "dir")


def test_grant_for_an_hour_expires_and_tells_the_session(tmp_path):
    clock, told = Clock(), Told()
    hub = _hub(tmp_path, clock, notify=told)
    _enrolled(hub)
    grant = _granted(hub, expiry="1h")
    assert grant["expires_at"] == clock.now + 3600
    assert "approved until" in told.lines[-1][1]
    hub.exec("s1", "pc1", "hostname")
    clock.now += 3601
    with pytest.raises(TerminalError) as exc:
        hub.exec("s1", "pc1", "hostname")
    assert exc.value.code == "terminal_no_grant"
    assert hub.grants[grant["id"]]["state"] == "expired"
    assert told.lines[-1][0] == "s1" and "ended" in told.lines[-1][1]
    # The queued job of the ended grant was stopped.
    assert [j["state"] for j in hub.jobs.values()] == ["cancelled"]


def test_session_grant_ends_with_the_session(tmp_path):
    alive = {"s1": True}
    hub = _hub(tmp_path, session_alive=lambda n: alive.get(n, False))
    _enrolled(hub)
    grant = _granted(hub, expiry="session")
    assert grant["expires_at"] is None
    hub.exec("s1", "pc1", "whoami")
    alive["s1"] = False
    with pytest.raises(TerminalError):
        hub.exec("s1", "pc1", "whoami")
    assert hub.grants[grant["id"]]["ended_reason"] == "the session ended"


def test_reject_tells_the_session(tmp_path):
    told = Told()
    hub = _hub(tmp_path, notify=told)
    _enrolled(hub)
    rid = hub.request_access("s1", "pc1")["request"]["id"]
    hub.reject_request(rid)
    assert "rejected" in told.lines[-1][1]
    with pytest.raises(TerminalError) as exc:
        hub.approve_request(rid, "1h")
    assert exc.value.code == "request_decided"


def test_revoking_a_terminal_ends_its_grants(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    grant = _granted(hub)
    hub.revoke_terminal(rec["terminal_id"])
    assert hub.grants[grant["id"]]["state"] == "revoked"
    with pytest.raises(TerminalError) as exc:
        hub.authenticate("Bearer nope")
    assert exc.value.code == "token_mismatch"


def test_bad_expiry_and_shell_are_refused(tmp_path):
    hub = _hub(tmp_path)
    _enrolled(hub)
    rid = hub.request_access("s1", "pc1")["request"]["id"]
    with pytest.raises(TerminalError):
        hub.approve_request(rid, "2h")
    hub.approve_request(rid, "1h")
    with pytest.raises(TerminalError):
        hub.exec("s1", "pc1", "ls", shell="bash")   # a Windows terminal
    assert hub.exec("s1", "pc1", "dir")["shell"] == "powershell"
    assert hub.exec("s1", "pc1", "dir", shell="cmd")["shell"] == "cmd"


# ---- the job round trip --------------------------------------------------- #

def test_job_round_trip_masks_output_on_the_daemon(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    _granted(hub)

    async def run():
        job = hub.exec("s1", "pc1", "git lfs env", timeout=60)
        assert job["state"] == "queued"
        claimed = await hub.claim(rec, 0)
        assert claimed["job_id"] == job["job_id"] and claimed["shell"] == "powershell"
        line = f"Authorization: Bearer {TOKEN}\nok\n"
        # A runner that does not mask: the daemon still masks, across chunks.
        for part in (line[:20], line[20:31], line[31:]):
            assert hub.output(rec, job["job_id"], {"protocol": 1, "data": part}) == {"cancel": False}
        hub.done(rec, job["job_id"], {"protocol": 1, "exit_code": 0})
        return await hub.wait_job(job["job_id"], 1)

    view = asyncio.run(run())
    assert view["state"] == "done" and view["exit_code"] == 0 and view["finished"]
    assert TOKEN not in view["output"] and view["output"].endswith("ok\n")
    stored = hub.output_path(view["job_id"]).read_text(encoding="utf-8")
    assert TOKEN not in stored
    audit = [json.loads(x) for x in hub.audit_path.read_text(encoding="utf-8").splitlines()]
    assert audit[-1]["command"] == "git lfs env" and audit[-1]["session"] == "s1"
    assert audit[-1]["terminal"] == "pc1" and TOKEN not in audit[-1]["output_head"]


def test_output_reads_on_from_an_offset(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    _granted(hub)

    async def run():
        jid = hub.exec("s1", "pc1", "x")["job_id"]
        await hub.claim(rec, 0)
        hub.output(rec, jid, {"protocol": 1, "data": "한글 line one\n"})
        first = hub.job_view(jid)
        hub.output(rec, jid, {"protocol": 1, "data": "line two\n"})
        return first, hub.job_view(jid, first["next_offset"])

    first, second = asyncio.run(run())
    assert first["output"] == "한글 line one\n" and not first["finished"]
    assert second["output"] == "line two\n"


def test_revoke_while_running_asks_the_runner_to_stop(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    grant = _granted(hub)

    async def run():
        jid = hub.exec("s1", "pc1", "sleep")["job_id"]
        await hub.claim(rec, 0)
        hub.revoke_grant(grant["id"])
        assert hub.output(rec, jid, {"protocol": 1, "data": "tick\n"})["cancel"] is True
        assert hub.heartbeat(rec, {"protocol": 1, "running": [jid]})["cancel"] == [jid]
        hub.done(rec, jid, {"protocol": 1, "exit_code": None})
        return hub.job_view(jid)

    assert asyncio.run(run())["state"] == "cancelled"


def test_a_session_cancels_only_its_own_job(tmp_path):
    hub = _hub(tmp_path)
    _enrolled(hub)
    _granted(hub)
    jid = hub.exec("s1", "pc1", "x")["job_id"]
    with pytest.raises(TerminalError):
        hub.cancel_job(jid, "s2")
    assert hub.cancel_job(jid, "s1")["state"] == "cancelled"


def test_a_restart_marks_running_jobs_lost(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    grant = _granted(hub)

    async def run():
        jid = hub.exec("s1", "pc1", "x")["job_id"]
        await hub.claim(rec, 0)
        return jid

    jid = asyncio.run(run())
    again = _hub(tmp_path)
    assert again.jobs[jid]["state"] == "lost"
    assert again.grants[grant["id"]]["state"] == "active"


def test_lease_and_slot_marks(tmp_path):
    hub = _hub(tmp_path, pool_lease=lambda name: name == "horde-uba-1")
    rec = _enrolled(hub)
    hub.heartbeat(rec, {"protocol": 1, "home": "C:\\Users\\me", "pool_worker": "horde-uba-1",
                        "slot_root": "C:\\Users\\me\\.claude-launcher\\worker\\slots"})
    _granted(hub)
    outside = hub.exec("s1", "pc1", "git lfs env")
    inside = hub.exec("s1", "pc1", "git status",
                      cwd="c:\\users\\me\\.claude-launcher\\worker\\slots\\claunch-1")
    assert outside["pool_lease_active"] and not outside["in_lease_slot"]
    assert inside["in_lease_slot"]
    rows = hub.session_view("s1")["rows"]
    assert rows[0]["kind"] == "grant" and rows[0]["pool_lease_active"]


def test_in_slot_on_posix():
    assert terminal_hub.in_slot("/home/u/.claude-launcher/worker/slots/a", "/home/u/.claude-launcher/worker/slots", "linux")
    assert not terminal_hub.in_slot("/home/u/.claude-launcher/worker/slotsx", "/home/u/.claude-launcher/worker/slots", "linux")
    assert not terminal_hub.in_slot(None, "/x", "linux")


# ---- the runner ------------------------------------------------------------ #

class FakeTransport:
    kind = "lan"

    def __init__(self) -> None:
        self.calls = []

    async def call(self, path, body, *, token=None, timeout=30.0):
        self.calls.append((path, body))
        return 200, {}


def _runner(tmp_path, monkeypatch, code):
    from claude_launcher import terminal_process as tp

    monkeypatch.setattr(tp, "shell_argv", lambda shell, command, **kw: [sys.executable, "-c", code])
    transport = FakeTransport()
    cfg = {"name": "pc1", "daemons": {"d1": {"url": "http://x", "token": "tok-" + "z" * 20}}}
    proc = tp.TerminalProcess(cfg, cfg_file=tmp_path / "t.json",
                              transport_factory=lambda key, entry: transport, say=lambda s: None)
    return proc, transport


def test_runner_streams_masked_output_and_the_exit_code(tmp_path, monkeypatch):
    code = (f"import sys; sys.stdout.write('auth: Bearer {TOKEN}\\n'); "
            "sys.stdout.write('tok-' + 'z'*20 + '\\n'); sys.exit(3)")
    proc, transport = _runner(tmp_path, monkeypatch, code)
    conn = proc.conns["d1"]
    asyncio.run(proc.run_job(conn, {"job_id": "tj-1", "command": "x", "shell": "bash",
                                    "cwd": str(tmp_path), "timeout": 60}))
    sent = "".join(b["data"] for p, b in transport.calls if p.endswith("/output"))
    assert TOKEN not in sent and "z" * 20 not in sent and sent.count("***") == 2
    done = [b for p, b in transport.calls if p.endswith("/done")]
    assert done == [{"exit_code": 3, "timed_out": False, "protocol": 1}]
    assert proc.running == {}


def test_runner_kills_a_job_past_its_timeout(tmp_path, monkeypatch):
    proc, transport = _runner(tmp_path, monkeypatch, "import time; time.sleep(60)")
    started = time.monotonic()
    asyncio.run(proc.run_job(proc.conns["d1"], {"job_id": "tj-2", "command": "x", "shell": "bash",
                                                "cwd": str(tmp_path), "timeout": 1}))
    assert time.monotonic() - started < 30
    done = [b for p, b in transport.calls if p.endswith("/done")]
    assert done[0]["timed_out"] is True


def test_runner_reports_a_missing_cwd(tmp_path, monkeypatch):
    proc, transport = _runner(tmp_path, monkeypatch, "print(1)")
    asyncio.run(proc.run_job(proc.conns["d1"], {"job_id": "tj-3", "command": "x", "shell": "bash",
                                                "cwd": str(tmp_path / "nope"), "timeout": 5}))
    done = [b for p, b in transport.calls if p.endswith("/done")]
    assert "not a directory" in done[0]["error"]


def test_shell_argv_per_os():
    from claude_launcher.terminal_process import shell_argv

    which = {"pwsh": None, "bash": "/bin/bash", "sh": "/bin/sh"}.get
    ps = shell_argv("powershell", "git lfs env", os_name="windows", which=which)
    assert ps[0] == "powershell.exe" and ps[-1].endswith("git lfs env")
    assert shell_argv("cmd", "ver", os_name="windows", which=which)[:4] == ["cmd.exe", "/d", "/s", "/c"]
    assert shell_argv("bash", "ls", os_name="linux", which=which) == ["/bin/bash", "-c", "ls"]
    with pytest.raises(RuntimeError):
        shell_argv("zsh", "ls", os_name="macos", which=which)


# ---- HTTP: the daemon app -------------------------------------------------- #

def test_http_person_grants_and_session_runs(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            reg = await client.post("/terminal/register", json={
                "protocol": 1, "name": "pc1", "platform": WIN, "version": "0.1",
                "enroll_secret": SECRET})
            assert reg.status == 202
            tid = (await reg.json())["terminal_id"]
            resp = await client.post(f"/api/terminals/{tid}/approve", headers=agent)
            assert resp.status == 403 and (await resp.json())["code"] == "agent_refused"
            assert (await client.post(f"/api/terminals/{tid}/approve")).status == 401
            assert (await client.post(f"/api/terminals/{tid}/approve", headers=person)).status == 200
            token = (await (await client.post("/terminal/register/status", json={
                "protocol": 1, "terminal_id": tid, "enroll_secret": SECRET})).json())["token"]
            auth = {"Authorization": f"Bearer {token}"}
            assert (await client.post("/terminal/heartbeat", headers=auth,
                                      json={"protocol": 1})).status == 200

            # No grant: refused, nothing queued.
            resp = await client.post(f"/api/terminals/{tid}/exec", headers=agent,
                                     json={"session": "s1", "command": "hostname", "wait": 0})
            assert resp.status == 403 and (await resp.json())["code"] == "terminal_no_grant"
            # A person's shell is not a session.
            resp = await client.post("/api/terminal-requests", headers=person, json={"terminal": "pc1"})
            assert resp.status == 403
            resp = await client.post("/api/terminal-requests", headers=agent,
                                     json={"session": "s2", "terminal": "pc1"})
            assert (await resp.json())["code"] == "session_mismatch"
            resp = await client.post("/api/terminal-requests", headers=agent,
                                     json={"session": "s1", "terminal": "pc1", "reason": "lfs"})
            assert resp.status == 202
            rid = (await resp.json())["request"]["id"]
            view = await (await client.get("/api/sessions/s1/terminal", headers=person)).json()
            assert [r["kind"] for r in view["rows"]] == ["request"]
            # A session never grants: not its own request, not another's.
            resp = await client.post(f"/api/terminal-requests/{rid}/approve", headers=agent,
                                     json={"expiry": "1h"})
            assert resp.status == 403
            resp = await client.post(f"/api/terminal-requests/{rid}/approve", headers=person,
                                     json={"expiry": "1h"})
            assert resp.status == 200
            gid = (await resp.json())["grant"]["id"]

            async def runner():
                poll = await client.post("/terminal/poll", headers=auth, json={"protocol": 1, "wait": 5})
                job = (await poll.json())["job"]
                await client.post(f"/terminal/job/{job['job_id']}/output", headers=auth,
                                  json={"protocol": 1, "data": f"Bearer {TOKEN}\nHOST\n"})
                await client.post(f"/terminal/job/{job['job_id']}/done", headers=auth,
                                  json={"protocol": 1, "exit_code": 0})

            side = asyncio.ensure_future(runner())
            resp = await client.post(f"/api/terminals/{tid}/exec", headers=agent,
                                     json={"session": "s1", "command": "hostname", "wait": 10})
            await side
            job = (await resp.json())["job"]
            assert job["state"] == "done" and job["exit_code"] == 0
            assert "HOST" in job["output"] and TOKEN not in job["output"]
            # Another session cannot read it.
            other = {**person, actors.HEADER: "agent:s2"}
            resp = await client.get(f"/api/terminal-jobs/{job['job_id']}?session=s2", headers=other)
            assert resp.status == 403
            # Revoked: refused again.
            assert (await client.post(f"/api/terminal-grants/{gid}/revoke", headers=agent)).status == 403
            assert (await client.post(f"/api/terminal-grants/{gid}/revoke", headers=person)).status == 200
            resp = await client.post(f"/api/terminals/{tid}/exec", headers=agent,
                                     json={"session": "s1", "command": "hostname", "wait": 0})
            assert resp.status == 403
        finally:
            await client.close()

    asyncio.run(run())


# ---- CLI ----------------------------------------------------------------- #

def test_cli_person_verbs_refused_in_a_session_shell(monkeypatch, capsys):
    from claude_launcher import cli

    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    assert cli.main(["terminal", "grant", "tr-1", "--for", "1h"]) == 1
    assert "user's to do" in capsys.readouterr().err
    assert cli.main(["terminal", "revoke-grant", "tg-1"]) == 1


def test_cli_add_daemon_writes_the_terminal_config(monkeypatch, capsys):
    from claude_launcher import cli
    from claude_launcher import terminal_config as tc

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert cli.main(["terminal", "add-daemon", "http://daemon.lan:8765"]) == 0
    cfg = tc.load()
    assert cfg["daemons"] == {"daemon.lan-8765": {"url": "http://daemon.lan:8765"}}
    assert cli.main(["terminal", "add-daemon", "http://daemon.lan:8765"]) == 2
    assert cli.main(["terminal", "daemons", "--json"]) == 0
