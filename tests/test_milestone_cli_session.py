"""Every milestone CLI entry point that talks to gds6 names its caller's
session (claunch-px83d review a, claunch-0136j).

The gds6 clients only carry the session they are given
(planner_http.prepare never reads the environment); the CLI is where a
session's call is told apart from a person's. These pin that each entry
passes ``CLAUNCH_SESSION`` to the connection it makes -- the source of the
``X-Gds6-Session`` header -- and that a person's shell passes none. A
mutation that drops the session at one entry turns its case red.
"""
import pytest

from claude_launcher import cli, cli_milestone, milestone, milestone_gds6, milestone_unlock, planner_http


class Stop(Exception):
    pass


@pytest.fixture
def entry(monkeypatch):
    """Board and epic stand-ins, and the session each gds6 connection was
    made for (the call stops right after it is made)."""
    seen = {}
    monkeypatch.setattr(cli_milestone, "_board", lambda args: {})
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of",
                        lambda board, epic: {"kind": "gds6", "server": "http://gds6.invalid",
                                             "workspace": "ws", "milestone": "M1"})

    def connection(planner, session=""):
        seen.setdefault("sessions", []).append(session)
        raise milestone_gds6.Usage("stop here")
    monkeypatch.setattr(milestone_gds6, "connection", connection)

    def run(op, planner, opts, out, err, *, session="", **k):
        seen.setdefault("sessions", []).append(session)
        return 0
    monkeypatch.setattr(milestone_gds6, "run", run)

    def freeze(board, name, *, by, session="", **k):
        seen.setdefault("sessions", []).append(session)
        raise Stop()
    monkeypatch.setattr(milestone, "freeze", freeze)
    return seen


ARGV = {
    "gds6": ["milestone", "gds6", "resources", "--spec", "m", "--ensure"],
    "freeze": ["milestone", "freeze", "--spec", "m"],
    "pred-override": ["milestone", "gds6", "pred-override", "--spec", "m", "--frame", "fr-1",
                      "--pred", "fr-0", "--mode", "flip", "--reason", "r"],
    "unlock": ["milestone", "unlock", "actions", "--spec", "m"],
    "dep": ["milestone", "dep", "add", "--spec", "m", "claunch-a", "claunch-b", "--reason", "r"],
    "reconcile": ["milestone", "reconcile", "--spec", "m"],
}


def _call(argv):
    args = cli.build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Stop:
        return None


@pytest.mark.parametrize("name", sorted(ARGV))
def test_each_entry_names_the_callers_session_and_a_person_names_none(entry, monkeypatch, name):
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    _call(ARGV[name])
    assert entry["sessions"] == ["s9"], f"{name} did not pass the caller's session"
    entry.clear()
    monkeypatch.delenv("CLAUNCH_SESSION")
    _call(ARGV[name])
    assert entry["sessions"] == [""], f"{name} invented a session for a person's shell"


def test_dep_writes_with_the_caller_the_header_carries(monkeypatch):
    """The caller gds6 records and the header come from one session: a
    caller read from anywhere else would be refused 400 caller_mismatch."""
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(cli_milestone, "_board", lambda args: {})
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of",
                        lambda board, epic: {"kind": "gds6", "server": "http://gds6.invalid",
                                             "workspace": "ws", "milestone": "M1"})
    got = {}

    def record(board, spec, scope, blockers, *, reason, conn, caller, request_id):
        got.update(session=conn["session"], caller=caller)
        raise milestone.MilestoneError("stop here")
    monkeypatch.setattr(milestone_unlock, "record_prereqs", record)
    _call(ARGV["dep"])
    assert got["caller"] == planner_http.session_value(got["session"]) == "claunch:s9"
