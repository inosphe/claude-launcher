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
from claude_launcher.terminal_process import shell_argv as _REAL_SHELL_ARGV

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
    # Past the limit the line is sent but for a held tail (a quarter of the
    # limit at most, KEEP_TAIL for the default one).
    assert red.feed("y" * 60) == "x" * 50 + "y" * 35
    assert red.flush() == "y" * 25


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


def test_claim_skips_a_job_whose_grant_ended_in_the_queue(tmp_path):
    """Review 3: the grant is judged again when the terminal takes the job."""
    clock = Clock()
    hub = _hub(tmp_path, clock)
    rec = _enrolled(hub)
    _granted(hub, expiry="1h")

    async def run():
        jid = hub.exec("s1", "pc1", "hostname")["job_id"]
        clock.now += 3601          # no expire() call between: claim must see it
        return jid, await hub.claim(rec, 0)

    jid, claimed = asyncio.run(run())
    assert claimed is None
    assert hub.jobs[jid]["state"] == "cancelled"


def test_claim_skips_a_job_of_a_revoked_grant_left_in_the_queue(tmp_path):
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    grant = _granted(hub)

    async def run():
        jid = hub.exec("s1", "pc1", "hostname")["job_id"]
        hub.grants[grant["id"]]["state"] = "revoked"   # ended without cancelling the job
        return jid, await hub.claim(rec, 0)

    jid, claimed = asyncio.run(run())
    assert claimed is None and hub.jobs[jid]["state"] == "cancelled"
    assert "grant ended" in hub.jobs[jid]["error"]


def test_command_and_remote_error_are_masked_where_kept(tmp_path):
    """Review 6: the runner gets the command as written; the state file, the
    audit log and the job view keep the masked text."""
    hub = _hub(tmp_path)
    rec = _enrolled(hub)
    _granted(hub)
    command = f"git push https://bot:{TOKEN}@github.com/x.git"

    async def run():
        jid = hub.exec("s1", "pc1", command)["job_id"]
        claimed = await hub.claim(rec, 0)
        hub.done(rec, jid, {"protocol": 1, "exit_code": None,
                            "error": f"fatal: Authorization: Bearer {TOKEN}"})
        return jid, claimed

    jid, claimed = asyncio.run(run())
    assert claimed["command"] == command
    view = hub.job_view(jid)
    assert TOKEN not in view["command"] and TOKEN not in view["error"]
    assert TOKEN not in hub.state_path.read_text(encoding="utf-8")
    assert TOKEN not in hub.audit_path.read_text(encoding="utf-8")


def test_lease_mark_is_taken_again_when_the_job_runs_and_ends(tmp_path):
    """Review 7: a lease that starts after exec still marks the job."""
    lease = {"on": False}
    hub = _hub(tmp_path, pool_lease=lambda name: lease["on"])
    rec = _enrolled(hub)
    hub.heartbeat(rec, {"protocol": 1, "pool_worker": "horde-uba-1"})
    _granted(hub)

    async def run():
        jid = hub.exec("s1", "pc1", "x")["job_id"]
        assert not hub.jobs[jid]["pool_lease_active"]
        lease["on"] = True
        await hub.claim(rec, 0)
        assert hub.jobs[jid]["pool_lease_active"]
        lease["on"] = False
        hub.done(rec, jid, {"protocol": 1, "exit_code": 0})
        return jid

    jid = asyncio.run(run())
    assert hub.jobs[jid]["pool_lease_active"] is True       # OR: once seen, kept


def test_line_redactor_holds_a_tail_when_it_cuts_a_long_line():
    """Review 5: a token near the forced cut is held and masked whole."""
    red = terminal_redact.LineRedactor(max_pending=100)
    filler = "x" * 95
    out = red.feed(filler + " Bearer ") + red.feed(TOKEN + " more") + red.flush()
    assert TOKEN not in out and TOKEN[:10] not in out
    assert out.startswith(filler) and "***" in out


def test_line_redactor_cut_keeps_the_lead_in_with_its_value():
    red = terminal_redact.LineRedactor(max_pending=300)
    head = "a " * 200
    first = red.feed(head + "Authorization: Bearer ")
    assert not first.endswith("Bearer ") and "Authorization" not in first
    out = first + red.feed(TOKEN + "\n") + red.flush()
    assert TOKEN not in out and out.endswith("***\n")


@pytest.mark.parametrize("lead", ["password = ", '"api_key": "', "client_secret: ", "token="])
def test_line_redactor_cut_keeps_a_named_value_with_its_name(lead):
    """sched re-review 2: a log_redact._NAMED pair at the forced cut (a one-line
    JSON over the limit) is sent whole, so its value is masked."""
    red = terminal_redact.LineRedactor(max_pending=300)
    head = '{"a": 1, ' * 40
    first = red.feed(head + lead)
    assert lead.strip(' "') not in first
    out = first + red.feed('hunter2hunter2xyz", "b": 2}\n') + red.flush()
    assert "hunter2" not in out and "***" in out


def test_line_redactor_cut_never_splits_a_whole_match():
    red = terminal_redact.LineRedactor(max_pending=300)
    head = "a " * 140
    # The default cut would fall inside the quoted value; it moves before the name.
    line = head + 'password="x1 x2 x3 x4 x5 x6 x7 x8 x9 x10 x11 x12 x13 x14 x15 x16 x17"'
    out = red.feed(line) + red.flush()
    assert "x1 " not in out and "x17" not in out


def test_line_redactor_hold_stays_bounded():
    """A line that is one credential shape from its start is held, but only
    up to twice the limit; then it is cut at the fixed point."""
    red = terminal_redact.LineRedactor(max_pending=100)
    assert red.feed("password=" + "v" * 150) == ""
    out = red.feed("v" * 100)
    assert out and len(out) < 260


def test_runner_hands_cmd_its_own_command_line(tmp_path, monkeypatch):
    """sched re-review 1: cmd gets the quotes as written (no list2cmdline
    backslash), on the subprocess module's shell path."""
    from claude_launcher import terminal_process as tp

    seen = {}

    async def fake_shell(line, **kw):
        seen["line"] = line
        raise OSError("not started in this test")

    async def fake_exec(*argv, **kw):
        seen["argv"] = argv
        raise OSError("not started in this test")

    monkeypatch.setattr(tp.asyncio, "create_subprocess_shell", fake_shell)
    monkeypatch.setattr(tp.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(tp, "shell_argv", lambda shell, command, **kw:
                        _REAL_SHELL_ARGV(shell, command, os_name="windows"))
    transport = FakeTransport()
    cfg = {"name": "pc1", "daemons": {"d1": {"url": "http://x", "token": "tok-" + "z" * 20}}}
    proc = tp.TerminalProcess(cfg, cfg_file=tmp_path / "t.json",
                              transport_factory=lambda key, entry: transport, say=lambda s: None)
    asyncio.run(proc.run_job(proc.conns["d1"], {"job_id": "tj-9", "command": 'echo "a b" & ver',
                                                "shell": "cmd", "cwd": str(tmp_path), "timeout": 5}))
    assert seen == {"line": 'chcp 65001 >nul & echo "a b" & ver'}


@pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")
def test_cmd_quotes_reach_cmd_unchanged(tmp_path):
    """The real round trip on Windows: the same spawn the runner makes."""
    from claude_launcher.terminal_process import shell_argv

    async def run():
        line = shell_argv("cmd", 'echo "a b"', os_name="windows")
        p = await asyncio.create_subprocess_shell(line, stdout=asyncio.subprocess.PIPE,
                                                  stderr=asyncio.subprocess.STDOUT,
                                                  stdin=asyncio.subprocess.DEVNULL, cwd=str(tmp_path))
        out, _ = await p.communicate()
        return p.returncode, out.decode("utf-8", errors="replace")

    code, out = asyncio.run(run())
    assert code == 0 and out.strip() == '"a b"', out


def test_powershell_gets_an_encoded_command():
    """Review 9: quotes and backslashes reach PowerShell unchanged."""
    import base64

    from claude_launcher.terminal_process import shell_argv

    which = {"pwsh": None}.get
    command = 'Write-Output "a\\"b" \'c\''
    argv = shell_argv("powershell", command, os_name="windows", which=which)
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = base64.b64decode(argv[4]).decode("utf-16-le")
    assert script.endswith(command)
    assert set(argv[4]) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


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
    assert ps[0] == "powershell.exe" and ps[-2] == "-EncodedCommand"
    assert shell_argv("cmd", 'echo "a b"', os_name="windows", which=which) == 'chcp 65001 >nul & echo "a b"'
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
        app["cookie_sessions"].add("dash-cookie")
        # The person decides in the dashboard only (d-approve-path): the login
        # cookie, no actor header. The bearer token is every shell's.
        person = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        shell = {"Authorization": "Bearer secret"}
        agent = {**shell, actors.HEADER: "agent:s1"}
        try:
            reg = await client.post("/terminal/register", json={
                "protocol": 1, "name": "pc1", "platform": WIN, "version": "0.1",
                "enroll_secret": SECRET})
            assert reg.status == 202
            tid = (await reg.json())["terminal_id"]
            resp = await client.post(f"/api/terminals/{tid}/approve", headers=agent)
            assert resp.status == 403 and (await resp.json())["code"] == "dashboard_only"
            assert (await client.post(f"/api/terminals/{tid}/approve")).status == 401
            resp = await client.post(f"/api/terminals/{tid}/approve", headers=shell)
            assert resp.status == 403 and (await resp.json())["code"] == "dashboard_only"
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
            resp = await client.post("/api/terminal-requests", headers=shell, json={"terminal": "pc1"})
            assert resp.status == 403
            resp = await client.post("/api/terminal-requests", headers=agent,
                                     json={"session": "s2", "terminal": "pc1"})
            assert (await resp.json())["code"] == "session_mismatch"
            resp = await client.post("/api/terminal-requests", headers=agent,
                                     json={"session": "s1", "terminal": "pc1", "reason": "lfs"})
            assert resp.status == 202
            rid = (await resp.json())["request"]["id"]
            view = await (await client.get("/api/sessions/s1/terminal", headers=shell)).json()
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
            other = {**shell, actors.HEADER: "agent:s2"}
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


def test_http_only_the_dashboard_decides_and_headers_name_the_session(tmp_path):
    """Review 1-2 (claunch-supqt): a session cannot approve its own request by
    any header it can send, and a body ``session`` never makes a request that
    session's."""
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        cookie = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        bearer = {"Authorization": "Bearer secret"}
        hub = app["terminal_hub"]
        try:
            rec = _enrolled(hub)
            rid = hub.request_access("s1", "pc1", "lfs")["request"]["id"]
            approve = f"/api/terminal-requests/{rid}/approve"
            refused = (
                (bearer, "dashboard_only"),                                  # env -u CLAUNCH_SESSION
                ({**bearer, actors.SESSION_HEADER: "s1"}, "dashboard_only"),  # session header only
                ({**bearer, actors.HEADER: "user"}, "dashboard_only"),
                ({**cookie, actors.SESSION_HEADER: "s1"}, "agent_refused"),
                ({**cookie, actors.HEADER: "agent:s1"}, "agent_refused"),
            )
            for headers, code in refused:
                resp = await client.post(approve, headers=headers, json={"expiry": "1h"})
                assert resp.status == 403, headers
                assert (await resp.json())["code"] == code, headers
            assert hub.requests[rid]["status"] == "pending"
            resp = await client.post(f"/api/terminals/{rec['terminal_id']}/revoke", headers=bearer)
            assert resp.status == 403

            # A body session alone is no session.
            resp = await client.post("/api/terminal-requests", headers=bearer,
                                     json={"session": "s1", "terminal": "pc1"})
            assert resp.status == 403 and (await resp.json())["code"] == "session_only"
            resp = await client.post(approve, headers=cookie, json={"expiry": "1h"})
            assert resp.status == 200
            resp = await client.post(f"/api/terminals/{rec['terminal_id']}/exec", headers=bearer,
                                     json={"session": "s1", "command": "hostname", "wait": 0})
            assert resp.status == 403 and (await resp.json())["code"] == "session_only"
            assert hub.jobs == {}
            # The session header names it; a body naming another is refused.
            s1 = {**bearer, actors.SESSION_HEADER: "s1"}
            resp = await client.post(f"/api/terminals/{rec['terminal_id']}/exec", headers=s1,
                                     json={"command": "hostname", "wait": 0})
            assert resp.status == 200
            jid = (await resp.json())["job"]["job_id"]
            resp = await client.get(f"/api/terminal-jobs/{jid}?session=s1", headers=bearer)
            assert resp.status == 403
            resp = await client.get(f"/api/terminal-jobs/{jid}?session=s1",
                                    headers={**bearer, actors.SESSION_HEADER: "s2"})
            assert resp.status == 403
            assert (await client.get(f"/api/terminal-jobs/{jid}", headers=s1)).status == 200
            # sched re-review 3: a bad wait is refused before anything is queued.
            before = set(hub.jobs)
            resp = await client.post(f"/api/terminals/{rec['terminal_id']}/exec", headers=s1,
                                     json={"command": "hostname", "wait": "soon"})
            assert resp.status == 400 and set(hub.jobs) == before

        finally:
            await client.close()

    asyncio.run(run())


def test_http_poll_with_a_bad_wait_is_400(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        hub = app["terminal_hub"]
        try:
            tid = hub.register({"protocol": 1, "name": "pc1", "platform": dict(WIN),
                                "version": "0.1", "enroll_secret": SECRET})["terminal_id"]
            hub.approve_terminal(tid)
            token = hub.register_status({"protocol": 1, "terminal_id": tid,
                                         "enroll_secret": SECRET})["token"]
            resp = await client.post("/terminal/poll", headers={"Authorization": f"Bearer {token}"},
                                     json={"protocol": 1, "wait": "soon"})
            assert resp.status == 400 and (await resp.json())["code"] == "bad_request"
        finally:
            await client.close()

    asyncio.run(run())


def test_exit_hook_ends_session_grants_and_keeps_forever(tmp_path):
    """Review 8 / d-grant-life: the exit hook calls session_ended -- an
    "until the session ends" grant and a pending request end with it; a
    "forever" grant stays bound to the name."""
    from types import SimpleNamespace

    from claude_launcher.daemon import terminal_api

    told = Told()
    hub = _hub(tmp_path, notify=told, session_alive=lambda n: True)
    _enrolled(hub)
    _enrolled(hub, name="pc2")
    ending = _granted(hub, session="s1", expiry="session")
    kept = _granted(hub, session="s1", expiry="forever", name="pc2")
    rid = hub.request_access("s2", "pc1")["request"]["id"]
    pending = _hub_request_pending(hub, "s1")
    queued = hub.exec("s1", "pc1", "whoami")["job_id"]

    hook = terminal_api.exit_hook({"terminal_hub": hub})
    hook(SimpleNamespace(sdef=SimpleNamespace(name="s1")))
    assert hub.grants[ending["id"]]["state"] == "expired"
    assert hub.grants[ending["id"]]["ended_reason"] == "the session ended"
    assert hub.grants[kept["id"]]["state"] == "active"
    assert hub.jobs[queued]["state"] == "cancelled"
    assert hub.requests[rid]["status"] == "pending"          # another session's
    assert hub.requests[pending]["status"] == "withdrawn"
    # A session that runs again under the name keeps the forever grant only.
    with pytest.raises(TerminalError):
        hub.exec("s1", "pc1", "whoami")
    assert hub.exec("s1", "pc2", "whoami")["state"] == "queued"


def _hub_request_pending(hub, session):
    """A pending request of ``session`` on a terminal it has no grant on."""
    hub.register({"protocol": 1, "name": "pc3", "platform": dict(WIN),
                  "version": "0.1", "enroll_secret": SECRET})
    tid = next(t for t, r in hub.terminals.items() if r["name"] == "pc3")
    hub.approve_terminal(tid)
    return hub.request_access(session, "pc3")["request"]["id"]


# ---- CLI ----------------------------------------------------------------- #

@pytest.mark.parametrize("session", ["s1", None])
def test_cli_person_verbs_point_to_the_dashboard_and_send_nothing(monkeypatch, capsys, session):
    """d-approve-path: no CLI verb decides -- in a session's shell or outside
    one (``env -u CLAUNCH_SESSION``), nothing is sent to the daemon."""
    from claude_launcher import cli, cli_terminal

    if session:
        monkeypatch.setenv("CLAUNCH_SESSION", session)
    else:
        monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    sent = []
    monkeypatch.setattr(cli_terminal, "_send", lambda *a, **k: sent.append(a) or (0, {}))
    for argv in (["grant", "tr-1", "--for", "1h"], ["deny", "tr-1"], ["revoke-grant", "tg-1"],
                 ["approve", "tm-1"], ["reject", "tm-1"], ["revoke", "tm-1"]):
        assert cli.main(["terminal", *argv]) == 1, argv
        assert "dashboard only" in capsys.readouterr().err
    assert sent == []


def test_cli_add_daemon_writes_the_terminal_config(monkeypatch, capsys):
    from claude_launcher import cli
    from claude_launcher import terminal_config as tc

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert cli.main(["terminal", "add-daemon", "http://daemon.lan:8765"]) == 0
    cfg = tc.load()
    assert cfg["daemons"] == {"daemon.lan-8765": {"url": "http://daemon.lan:8765"}}
    assert cli.main(["terminal", "add-daemon", "http://daemon.lan:8765"]) == 2
    assert cli.main(["terminal", "daemons", "--json"]) == 0


# ---- the dashboard's command history (claunch-supqt.2) ------------------- #

def _ran(hub, rec, command, session="s1", exit_code=0):
    async def run():
        job = hub.exec(session, "pc1", command, timeout=60)
        await hub.claim(rec, 0)
        hub.output(rec, job["job_id"], {"protocol": 1, "data": f"Bearer {TOKEN}\nout\n"})
        hub.done(rec, job["job_id"], {"protocol": 1, "exit_code": exit_code})
        return job["job_id"]
    return asyncio.run(run())


def test_audit_view_lists_running_then_ended_newest_first(tmp_path):
    clock = Clock()
    hub = _hub(tmp_path, clock=clock)
    rec = _enrolled(hub)
    _granted(hub)
    _granted(hub, session="s2")
    first = _ran(hub, rec, "hostname")
    clock.now += 1
    second = _ran(hub, rec, f"echo {TOKEN}", session="s2", exit_code=3)
    clock.now += 1
    queued = hub.exec("s1", "pc1", "git lfs env")["job_id"]

    view = hub.audit_view()
    assert [j["job_id"] for j in view["active"]] == [queued]
    assert view["active"][0]["terminal"] == "pc1" and view["active"][0]["ended_at"] is None
    assert [j["job_id"] for j in view["ended"]] == [second, first]
    assert view["ended"][0]["exit_code"] == 3
    # The log's own masked text: neither the command nor the head holds the token.
    assert TOKEN not in json.dumps(view)
    assert view["truncated"] is False

    assert [j["job_id"] for j in hub.audit_view(limit=1)["ended"]] == [second]
    assert [j["job_id"] for j in hub.audit_view(session="s1")["ended"]] == [first]
    assert [j["job_id"] for j in hub.audit_view(terminal=rec["terminal_id"])["ended"]] == [second, first]
    assert hub.audit_view(terminal="other")["ended"] == []
    assert hub.audit_view(limit=10_000)["limit"] == terminal_hub.AUDIT_LIST_MAX


def test_audit_view_reads_a_bounded_tail(tmp_path, monkeypatch):
    hub = _hub(tmp_path)
    assert hub.audit_view() == {"active": [], "ended": [], "limit": terminal_hub.AUDIT_LIST,
                                "truncated": False}
    hub.root.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"job_id": f"j{i}", "session": "s1", "command": "x" * 50}) for i in range(40)]
    hub.audit_path.write_text("\n".join(lines) + "\nnot json\n", encoding="utf-8")
    monkeypatch.setattr(terminal_hub, "AUDIT_TAIL", 500)
    view = hub.audit_view()
    assert view["truncated"] is True
    ids = [j["job_id"] for j in view["ended"]]
    assert ids and ids[0] == "j39" and "j0" not in ids
    assert all(i.startswith("j") for i in ids)  # the cut first line and the bad line are skipped


def test_http_audit_is_the_dashboards(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        cookie = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        bearer = {"Authorization": "Bearer secret"}
        try:
            hub = app["terminal_hub"]
            rec = _enrolled(hub)
            _granted(hub)
            hub.exec("s1", "pc1", "hostname")
            for headers, code in ((bearer, "dashboard_only"),
                                  ({**bearer, actors.HEADER: "agent:s1"}, "dashboard_only"),
                                  ({**cookie, actors.SESSION_HEADER: "s1"}, "agent_refused")):
                resp = await client.get("/api/terminal-audit", headers=headers)
                assert resp.status == 403 and (await resp.json())["code"] == code, headers
            resp = await client.get("/api/terminal-audit?limit=5", headers=cookie)
            assert resp.status == 200
            body = await resp.json()
            assert body["limit"] == 5 and [j["command"] for j in body["active"]] == ["hostname"]
            resp = await client.get("/api/terminal-audit?limit=x", headers=cookie)
            assert resp.status == 400
            assert rec["terminal_id"]
        finally:
            await client.close()

    asyncio.run(run())


# ---- extending a grant (th-f92092: Extend, Forever on/off) --------------- #

def test_extend_moves_an_hour_grant_and_forever_toggles_back(tmp_path):
    clock = Clock()
    told = Told()
    hub = _hub(tmp_path, clock=clock, notify=told)
    _enrolled(hub)
    gid = _granted(hub)["id"]
    clock.now += 3000
    g = hub.extend_grant(gid, "1h", by="user")
    assert g["expiry"] == "1h" and g["expires_at"] == clock.now + 3600
    assert "now runs until" in told.lines[-1][1] and told.lines[-1][0] == "s1"

    g = hub.extend_grant(gid, "forever")
    assert g["expiry"] == "forever" and g["expires_at"] is None and g["before_forever"] == "1h"
    clock.now += 10 * 3600
    hub.expire()
    assert hub.grants[gid]["state"] == "active", "no limit while forever is on"
    g = hub.extend_grant(gid, "1h")
    assert g["expires_at"] == clock.now + 3600 and "before_forever" not in g
    clock.now += 3601
    hub.expire()
    assert hub.grants[gid]["state"] == "expired"
    with pytest.raises(TerminalError) as err:
        hub.extend_grant(gid, "1h")
    assert err.value.code == "grant_ended"


def test_forever_on_a_session_grant_turns_back_to_the_session(tmp_path):
    hub = _hub(tmp_path)
    _enrolled(hub)
    gid = _granted(hub, expiry="session")["id"]
    g = hub.extend_grant(gid, "forever")
    assert g["before_forever"] == "session"
    hub.session_ended("s1")
    assert hub.grants[gid]["state"] == "active", "a forever grant outlives the session"
    g = hub.extend_grant(gid, "session")
    assert g["expiry"] == "session" and g["expires_at"] is None
    with pytest.raises(TerminalError) as err:
        hub.extend_grant(gid, "2h")
    assert err.value.code == "bad_request"
    with pytest.raises(TerminalError) as err:
        hub.extend_grant("tg-none", "1h")
    assert err.value.code == "grant_unknown"


def test_http_extend_is_the_dashboards(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        cookie = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        bearer = {"Authorization": "Bearer secret"}
        try:
            hub = app["terminal_hub"]
            _enrolled(hub)
            gid = _granted(hub)["id"]
            path = f"/api/terminal-grants/{gid}/extend"
            for headers, code in ((bearer, "dashboard_only"),
                                  ({**bearer, actors.HEADER: "agent:s1"}, "dashboard_only"),
                                  ({**cookie, actors.HEADER: "agent:s1"}, "agent_refused")):
                resp = await client.post(path, headers=headers, json={"expiry": "forever"})
                assert resp.status == 403 and (await resp.json())["code"] == code, headers
            assert hub.grants[gid]["expiry"] == "1h"
            resp = await client.post(path, headers=cookie, json={"expiry": "forever"})
            assert resp.status == 200 and (await resp.json())["grant"]["expiry"] == "forever"
        finally:
            await client.close()

    asyncio.run(run())
