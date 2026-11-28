"""``ask.invite``: the responder a question is routed to becomes a guest of the
run's thread when it is asked (claunch-kvh4l).

The rule under test. An ask that declares ``invite: <thread id>`` (a literal
or a ``${...}`` reference rendered when the ask opens) invites every session
a routing asks into that thread at that routing -- before it answers -- so
the reviewer and the run's session can discuss the question there before the
verdict goes to the board and ``answer``. A responder that takes the question
over after an abstention is invited at its own routing. A member this daemon
does not host is not invited (user decision th-885c2d), a refused invite is
journaled and the question stands, and an ask with no thread (unresolved
reference, or no ``invite`` at all) invites nobody.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, frontend, runtime

T0 = 1_000_000.0
SCOPE = "w1"

SRC = """
data:
  thread: {id: th-abc123}
nodes:
  a:
    prompt: a
    ask:
      prompt: "pass or changes?"
      from: [{role: reviewer}]
      otherwise: "self:pass"
      timeout: 900
      invite: "${data.thread.id}"
      options:
        pass: {description: ship it}
        changes: {description: fix it}
  b: {prompt: b}
body: [a, b]
"""

NO_THREAD = SRC.replace("  thread: {id: th-abc123}\n", "  thread: {id: null}\n")
PLAIN = SRC.replace('      invite: "${data.thread.id}"\n', "")


def _compile(src):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


def _member(handle, role, local=True):
    return responders.Responder(session=f"s-{handle}", handle=handle, role=role,
                                local=local, reachability="idle")


def _pool(members, remote=()):
    base = dict(mesh="m", me="w1",
                members={h: _member(h, r, local=h not in remote) for h, r in members.items()},
                reachable=set(members), ancestors=[], siblings=set())
    return lambda **_: responders.Pool(**base)


class Drv:
    def __init__(self, tmp_path, monkeypatch, src=SRC, refuse=()):
        self.cwd = str(tmp_path / "repo")
        (tmp_path / "repo").mkdir()
        runtime.start(_compile(src), cwd=self.cwd, scope=SCOPE, caps={}, now=T0,
                      driver="w1", mesh="m")
        self.invites = []
        self.delivered = []

        def invite(thread, *, owner, guest):
            self.invites.append((thread, owner, guest))
            if guest in refuse:
                return False, f"no session {guest!r} on this daemon"
            return True, None

        monkeypatch.setattr(asks, "INVITE_FN", invite)
        monkeypatch.setattr(runtime, "WITHDRAW_FN", lambda item, sender: None)

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": SCOPE, "now": now}

    def route(self, members, now=T0, remote=()):
        asks.route(pool_fn=_pool(members, remote),
                   deliver_fn=lambda rec, ctx: self.delivered.append(rec["asked"]),
                   nudge_fn=lambda *a, **k: [], **self.kw(now))

    def rec(self):
        st = runtime.RunStore(self.cwd, SCOPE)
        return next(iter(st.load_state()["asks"].values()))

    def events(self, kind):
        return [e for e in runtime.journal(cwd=self.cwd, scope=SCOPE)
                if e.get("event") == kind]


def _ask_of(chart):
    return [n for n in chart.nodes.values() if isinstance(n.get("ask"), dict)
            and n.get("ask")][0].get("ask")


# -- the declaration -----------------------------------------------------------


def test_invite_compiles_and_is_absent_when_undeclared():
    assert _ask_of(_compile(SRC))["invite"] == "${data.thread.id}"
    assert "invite" not in _ask_of(_compile(PLAIN))


@pytest.mark.parametrize("value", ['""', "3", "[th-1]"])
def test_a_bad_invite_is_refused(value):
    with pytest.raises(Exception) as exc:
        _compile(SRC.replace('"${data.thread.id}"', value))
    assert "ask.invite" in str(exc.value)


def test_the_record_carries_the_rendered_thread(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    assert d.rec()["invite"] == "th-abc123"


# -- invited when asked --------------------------------------------------------


def test_the_asked_reviewer_is_invited_at_routing_before_it_answers(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    d.route({"rev": "reviewer"})
    assert d.invites == [("th-abc123", "w1", "s-rev")]
    assert d.rec()["status"] == "open"  # nobody answered yet
    ev = d.events("ask_invited")
    assert len(ev) == 1 and ev[0]["guest"] == "s-rev" and ev[0]["thread"] == "th-abc123"
    assert ev[0]["added"] is True


def test_an_abstention_hands_it_on_and_the_next_reviewer_is_invited(tmp_path, monkeypatch):
    d = Drv(tmp_path, monkeypatch)
    members = {"rev": "reviewer", "rev2": "reviewer"}
    d.route(members)
    first = d.rec()["asked"][0]["session"]
    runtime.answer(d.rec()["id"], "abstain", "no basis", by_session=first, **d.kw(T0 + 10))
    d.route(members, now=T0 + 11)
    second = d.rec()["asked"][0]["session"]
    assert second != first
    assert [g for _, _, g in d.invites] == [first, second]
    assert [e["guest"] for e in d.events("ask_invited")] == [first, second]


def test_a_refused_invite_is_journaled_and_the_question_stands(tmp_path, monkeypatch):
    """The other-daemon fallback: no guest, the board and ``answer`` carry on."""
    d = Drv(tmp_path, monkeypatch, refuse=("s-rev",))
    d.route({"rev": "reviewer"})
    fail = d.events("ask_invite_failed")
    assert len(fail) == 1 and "on this daemon" in fail[0]["reason"]
    assert d.events("ask_invited") == []
    assert d.delivered and d.rec()["status"] == "open"
    runtime.answer(d.rec()["id"], "pass", "read it", by_session="s-rev", **d.kw(T0 + 5))
    assert d.rec()["status"] != "open"


def test_a_member_not_hosted_here_is_neither_asked_nor_invited(tmp_path, monkeypatch):
    """th-885c2d: routing never asks a member this daemon does not host
    (``responders.answerable`` needs ``local``), so it is never invited."""
    d = Drv(tmp_path, monkeypatch)
    d.route({"rev": "reviewer"}, remote=("rev",))
    assert all(e.get("session") != "s-rev" for e in d.rec().get("asked") or [])
    assert d.invites == []
    assert d.events("ask_invited") == [] and d.events("ask_invite_failed") == []


@pytest.mark.parametrize("src", [NO_THREAD, PLAIN], ids=["unresolved", "undeclared"])
def test_no_thread_or_no_invite_invites_nobody(tmp_path, monkeypatch, src):
    d = Drv(tmp_path, monkeypatch, src=src)
    d.route({"rev": "reviewer"})
    assert d.rec()["invite"] is None
    assert d.invites == [] and d.events("ask_invite_failed") == []


def test_the_canonical_peer_review_invites_into_the_review_thread():
    from pathlib import Path

    import claude_launcher

    path = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
    a = frontend.compile_file(path).node("round/land/peer-review").get("ask")
    assert a["invite"] == "${data.review_thread.thread_id}"


def test_the_invite_declares_the_thread_owner_as_its_actor(monkeypatch):
    """claunch-ra1vt: the daemon judges an actor by its header before a body
    ``session``. The invite is the thread owner's, so the client must declare
    the owner even when the routing runs in another session's process (a
    parent driving its child's run), or the write is judged as that other
    session and refused."""
    from claude_launcher import daemon_client

    class FakeClient:
        def __init__(self):
            self.actor = "agent:some-other-session"
            self.posted = []

        def post(self, path, body, **kw):
            self.posted.append((path, body))
            return {"added": True}

    fake = FakeClient()
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda **kw: (fake, {}))

    added, why = asks.default_invite("th-1", owner="s7", guest="s9")

    assert (added, why) == (True, None)
    assert fake.actor == "agent:s7"
    assert fake.posted == [("/api/threads/th-1/guests", {"session": "s7", "guest": "s9"})]
