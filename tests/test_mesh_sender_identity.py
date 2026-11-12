"""Who a send is FROM — the session's own member, not a handle of that name.

claunch-k1a10: ``claunch mesh send`` supplies ``$CLAUNCH_SESSION`` (a
session NAME, see ``cli_mesh._cmd_send``), and ``_send_core`` resolved it
through ``resolve_sender``, which tries the token as a HANDLE first. A
session whose name equals a *different* member's handle was therefore
recorded — and authorized — as that member, silently: the send succeeds, so
the sender has no reason to look.

The rule pinned here (option (a) of the issue): a **locally issued** send
resolves the token as a session name first and falls back to the handle
reading. Two doors issue one — ``_send_core`` (the authority) and
``_send_from_mirror`` (a mirror) — and each decides for itself what "local"
means, because the two differ. ``resolve_sender`` itself is untouched, so
the wire path (a peer daemon's handle) and the daemon's own
``POLICY_SENDER`` voice keep the handle-first rule they need.

The axes, each named in its test:
  * 충돌 재현 — a colliding session name resolves to the session's member
    (authority door, the public ``send`` path, and the mirror door);
  * ``--from`` 핸들 유지 — a handle is still resolved as a handle;
  * 와이어 불변 — a send that arrived over the wire resolves as before;
  * 미러 와이어 불변 — the mirror door's one carve-out is its own;
  * 내부 발행 불변 — the policy engine's voice is unchanged.

The collision cannot be built by accident outside a test — it needs one
daemon whose session name matches another member's handle — so every test
here constructs it explicitly rather than relying on a live roster.
"""

from __future__ import annotations

import pytest

from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon import mesh_policy
from claude_launcher.daemon.mesh import MeshError

from test_mesh_wire import _Manager, _connect, _member, _mesh, _sent


def _colliding_mesh():
    """A review session named ``sX`` beside a worker whose HANDLE is ``sX``.

    The shape measured on the gds6 daemon (issue comment, s7110-rev): the
    reviewer's session is ``sX`` and the worker wears ``sX`` as its handle.
    A third member ``peer`` is the recipient, connected to both.
    """
    mgr = _Manager()
    for session in ("sX", "s-worker", "s-peer"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    # the worker: handle 'sX', session 's-worker' — the collision source
    _member(mesh, "sX", "s-worker", role="worker")
    # the reviewer: session 'sX', handle 'sX-rev'
    _member(mesh, "sX-rev", "sX", role="reviewer")
    _member(mesh, "peer", "s-peer", role="worker")
    _connect(mesh, "sX-rev", "peer")
    _connect(mesh, "sX", "peer")
    return mm, mesh


def _from_of(mesh, msg_id):
    return next(m["from"] for m in mesh.messages if m["id"] == msg_id)


# --------------------------------------------------------------------------- #
# axis 1: 충돌 재현 — the session name wins for a local send
# --------------------------------------------------------------------------- #
def test_colliding_local_send_resolves_the_session_not_the_handle(home):
    """``$CLAUNCH_SESSION = sX`` must be recorded as the reviewer, not the worker.

    Before the fix the recorded ``from`` was ``sX`` — the worker's handle —
    which is the whole defect: a verdict attributed to a member that did not
    write it. Assert the member's session AND handle, never the role: a fix
    that landed on the right role but the wrong member would pass a role
    assertion (issue comment, s7110-rev).
    """
    mm, mesh = _colliding_mesh()

    result = mm._send_core(mesh, "sX", "peer", "verdict: changes requested")

    assert _from_of(mesh, result["id"]) == "sX-rev"
    sender = mesh.members[result["from"]]
    assert sender.session == "sX"
    assert sender.handle == "sX-rev"


def test_the_public_send_path_resolves_the_session_too(home):
    """``mm.send`` — the path ``POST /api/mesh/{mesh}/messages`` takes — too.

    The CLI endpoint calls the public ``send``, not ``_send_core``; a fix made
    only on the inner function would be right here for the wrong reason, so
    this runs the outer one.
    """
    import asyncio

    mm, mesh = _colliding_mesh()

    async def run():
        result = await mm.send("m", "sX", "peer", "verdict: approved")
        await mm.shutdown()
        return result

    result = asyncio.run(run())
    assert result["from"] == "sX-rev"


def test_a_session_name_that_is_no_handle_still_resolves(home):
    """The ordinary case: a session name nobody wears as a handle.

    This is the common path (``s7073``, ``s7103``) and the reason the defect
    stayed invisible — both spellings land on the same member. It must keep
    working, and it exercises the fallback rather than the new first attempt.
    """
    mgr = _Manager()
    for session in ("s-worker", "s-peer"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    _member(mesh, "worker", "s-worker", role="worker")
    _member(mesh, "peer", "s-peer", role="worker")
    _connect(mesh, "worker", "peer")

    result = mm._send_core(mesh, "s-worker", "peer", "hello")
    assert result["from"] == "worker"


# --------------------------------------------------------------------------- #
# axis 1b: the mirror door resolves the session too
# --------------------------------------------------------------------------- #
def _mirror_with_collision(tmp_path, *, local="pcB", authority="pcA"):
    """A mirror daemon (``local``) whose roster holds the collision.

    The worker wears handle ``sX``, the reviewer is session ``sX``; both live
    on this mirror. ``peer`` is the recipient. The authority is
    ``authority``, so ``mesh.primary`` is truthy and :meth:`send` takes the
    mirror door.
    """
    mgr = _Manager()
    for session in ("sX", "s-worker", "s-peer"):
        mgr.add(session)
    mm = mesh_mod.MeshManager(mgr, settle=0.01, root=tmp_path / "mesh")
    mm.machine = local
    mesh = mm.create("m")
    mesh.me = local
    mesh.peers = [authority]
    mesh.members["sX"] = mesh_mod.Member(
        "sX", "s-worker", role="worker", wired=False, machine=local,
    )
    mesh.members["sX-rev"] = mesh_mod.Member(
        "sX-rev", "sX", role="reviewer", wired=False, machine=local,
    )
    mesh.members["peer"] = mesh_mod.Member(
        "peer", "s-peer", role="worker", wired=False, machine=local,
    )
    _connect(mesh, "sX-rev", "peer")
    _connect(mesh, "sX", "peer")
    return mm, mesh


def _unreachable_authority(mm):
    """Make the mirror queue into its outbox instead of calling the peer."""
    from claude_launcher.daemon.mesh import PeerUnreachable

    async def broken(machine, path, body):
        raise PeerUnreachable("relay down")

    mm.peer_transport = broken
    mm.relay_connected = lambda: False


def test_a_mirror_side_send_resolves_the_session_not_the_handle(home, tmp_path):
    """축 「충돌 재현 · 미러 세션 우선」 — the same collision at the mirror door.

    :meth:`MeshManager.send` forwards through :meth:`_send_from_mirror` when
    this daemon does not hold authority, and that door resolved the token
    handle-first too. The measured symptom on gds6 was exactly this refusal
    ("'sX' has no connection to ..."), correct for the worker whose handle
    the reviewer's session name spelled. The entry must be queued as the
    reviewer.
    """
    import asyncio

    mm, mesh = _mirror_with_collision(tmp_path)
    _unreachable_authority(mm)

    async def run():
        return await mm._send_from_mirror(
            mesh, "sX", "peer", "verdict: changes requested",
            external=False, type="say", reply_to=None, sections=None,
        )

    result = asyncio.run(run())

    assert result["queued"] is True
    assert mesh.outbox[-1]["from"] == "sX-rev"
    assert mesh.members[mesh.outbox[-1]["from"]].session == "sX"


def test_a_mirror_side_send_public_path_resolves_the_session(home, tmp_path):
    """The outer :meth:`send` on a mirror, not only the inner door."""
    import asyncio

    mm, mesh = _mirror_with_collision(tmp_path)
    _unreachable_authority(mm)

    async def run():
        return await mm.send("m", "sX", "peer", "verdict: approved")

    result = asyncio.run(run())
    assert result.get("from", mesh.outbox[-1]["from"]) == "sX-rev"


def test_a_mirror_side_external_send_is_not_a_session_lookup(home, tmp_path):
    """축 「미러 와이어 불변」 — the mirror door's own carve-out.

    ``external`` is the only thing this door may carve out: nothing that
    arrived over the wire reaches it (a peer's send is sequenced on the
    authority through :meth:`peer_send_accept`), so the token under
    ``external=True`` is an operator/policy voice and is resolved by
    :meth:`resolve_sender` exactly as before — even when a session is named
    exactly that.

    The assertion is EQUALITY with ``resolve_sender``, not a fixed string.
    That matters here: ``resolve_sender`` itself falls back to a session
    name, so with a member whose session is ``policy`` it answers that
    member, and a hardcoded ``"policy"`` would be asserting the wrong thing
    about a function this change must not touch. A leak of the session-first
    branch into this path would show up as a mismatch only if the two rules
    can disagree — and they do not, because both end up at the same member
    here. So the pin is on WHICH rule was used, via the helper's contract,
    and the next test supplies a case where the two rules disagree.
    """
    import asyncio

    mm, mesh = _mirror_with_collision(tmp_path)
    _unreachable_authority(mm)
    # a session named exactly the policy sender's token, and NO handle by it
    mesh.members["engine"] = mesh_mod.Member(
        "engine", "policy", role="worker", wired=False, machine="pcB",
    )

    async def run():
        return await mm._send_from_mirror(
            mesh, "policy", "peer", "a policy notice",
            external=True, type="fyi", reply_to=None, sections=None,
        )

    asyncio.run(run())
    expected = mm.resolve_sender(mesh.name, "policy")
    assert mesh.outbox[-1]["from"] == (
        expected.handle if expected is not None else "policy"
    )
    assert mesh.outbox[-1]["from"] == "engine"


def test_a_mirror_side_external_send_prefers_the_handle_over_a_session(home, tmp_path):
    """축 「미러 와이어 불변」 — where the two rules disagree, the wire rule wins.

    ``sX`` is BOTH the worker's handle and the reviewer's session name. Under
    ``external=True`` the handle reading must win (as it does on the
    authority), so the mirror door's carve-out is doing real work rather than
    merely agreeing with the other branch by coincidence. Without the
    carve-out the entry would be queued from ``sX-rev``.
    """
    import asyncio

    mm, mesh = _mirror_with_collision(tmp_path)
    _unreachable_authority(mm)

    async def run():
        return await mm._send_from_mirror(
            mesh, "sX", "peer", "an operator says this",
            external=True, type="fyi", reply_to=None, sections=None,
        )

    asyncio.run(run())
    assert mesh.outbox[-1]["from"] == "sX"
    assert mesh.members[mesh.outbox[-1]["from"]].session == "s-worker"


# --------------------------------------------------------------------------- #
# axis 2: --from 핸들 유지 — a handle is still a handle
# --------------------------------------------------------------------------- #
def test_from_handle_still_resolves_to_that_handle(home):
    """축 「--from 핸들 유지」 — ``--from`` NAMES A HANDLE and is read as one.

    This is the documented capability of ``send`` that must survive the fix
    (``mesh.py`` send docstring: "a member handle or a local session name"),
    and it is the second half of the acceptance criteria: the default
    invocation must become correct WITHOUT the handle spelling breaking.

    The handle here is ``sX`` — the same string as another member's session
    name. Under the default (session-first) reading that token means the
    reviewer; under ``--from`` it means the worker. The caller says which by
    passing ``sender_is_handle`` (the CLI sets it whenever ``--from`` was
    given, ``cli_mesh._cmd_send``).
    """
    mm, mesh = _colliding_mesh()

    # 'sX-rev' is a handle and no session is named that — resolves either way
    result = mm._send_core(mesh, "sX-rev", "peer", "from my handle")
    assert result["from"] == "sX-rev"

    # the colliding token, NAMED AS A HANDLE: the worker, not the reviewer
    result = mm._send_core(
        mesh, "sX", "peer", "from my handle", sender_is_handle=True,
    )
    assert result["from"] == "sX"
    assert mesh.members[result["from"]].session == "s-worker"

    # the same token under the DEFAULT reading is the reviewer (axis 1)
    result = mm._send_core(mesh, "sX", "peer", "the session spelling")
    assert result["from"] == "sX-rev"
    assert mesh.members[result["from"]].session == "sX"


def test_the_handle_reading_is_reached_when_no_session_wears_the_token(home):
    """A handle whose string is nobody's session name resolves as a handle."""
    mgr = _Manager()
    for session in ("s1", "s2"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    _member(mesh, "alpha", "s1", role="worker")
    _member(mesh, "beta", "s2", role="worker")
    _connect(mesh, "alpha", "beta")

    result = mm._send_core(mesh, "alpha", "beta", "handle spelling")
    assert result["from"] == "alpha"


def test_the_api_payload_carries_the_namespace(home):
    """`POST /api/mesh/{mesh}/messages` forwards ``sender_is_handle``.

    Behavioural, not a source-text check: the route is driven with a manager
    that records what it was called with. A route that DROPS the flag
    re-introduces the misattribution for the one caller that always names a
    handle (the dashboard) — so the assertion is on the argument the manager
    received, and it fails if the route forgets to pass it.
    """
    import asyncio

    from aiohttp.test_utils import make_mocked_request

    from claude_launcher.daemon import api

    seen = {}

    class _Mgr:
        async def send(self, mesh, sender, to, body, **kw):
            seen.update({"mesh": mesh, "sender": sender, "kw": kw})
            return {"id": "msg-x", "recipients": [], "queued": False}

    async def run(flag):
        doc = {
            "from": "w1", "to": "w2", "body": "hi",
            **({"sender_is_handle": True} if flag else {}),
        }

        async def _body(_request):
            return doc

        request = make_mocked_request("POST", "/api/mesh/m/messages")
        request.match_info["mesh"] = "m"
        request.app["mesh"] = _Mgr()
        request.app["relay_state"] = lambda: {}
        original = api._json_body
        api._json_body = _body
        try:
            return await api.h_mesh_send(request)
        finally:
            api._json_body = original

    asyncio.run(run(True))
    assert seen["kw"].get("sender_is_handle") is True

    seen.clear()
    asyncio.run(run(False))
    assert seen["kw"].get("sender_is_handle") is False


def test_the_cli_names_a_handle_only_when_from_was_given(home, monkeypatch):
    """``--from`` sets the hint; the ``$CLAUNCH_SESSION`` default does not.

    This is the line that keeps the fix's two halves from collapsing into
    each other: the CLI's default token IS a session name, and ``--from`` IS
    a handle. A hint set unconditionally would make the default path
    handle-first again (the exact defect); a hint never set would make
    ``--from``  session-first, breaking acceptance criterion 2.

    Driven through the real parser and ``_cmd_send``, against a recording
    client — not a source-text match, so a rewrite that keeps the behaviour
    stays green and one that drops it goes red.
    """
    from claude_launcher import cli, cli_mesh

    payloads = []

    class _Client:
        def post(self, path, payload):
            payloads.append(payload)
            return {"id": "msg-x", "recipients": [], "queued": False}

    monkeypatch.setattr(
        cli_mesh.daemon_client, "ensure_running", lambda *a, **k: _Client()
    )

    monkeypatch.setenv("CLAUNCH_SESSION", "sX")
    assert cli.main(["mesh", "send", "m", "w2", "hello"]) == 0
    assert payloads[-1]["from"] == "sX"
    assert not payloads[-1].get("sender_is_handle"), (
        "the $CLAUNCH_SESSION default is a SESSION NAME and must not be "
        "marked as a handle"
    )

    assert cli.main(["mesh", "send", "m", "w2", "hello", "--from", "w1"]) == 0
    assert payloads[-1]["from"] == "w1"
    assert payloads[-1]["sender_is_handle"] is True


# --------------------------------------------------------------------------- #
# axis 3: 와이어 불변 — a send that arrived over the wire
# --------------------------------------------------------------------------- #
def test_a_peer_forwarded_send_still_resolves_handle_first(home):
    """``sender_machine`` pins a peer send to that peer's member of that handle.

    If the session-first rule leaked onto the wire, the token ``sX`` would
    resolve to the local reviewer (machine "") and the sender_machine check
    would refuse the message — or worse, admit it as the wrong member. The
    wire carries the peer daemon's handle, which is exactly why that path
    keeps ``resolve_sender``.
    """
    mgr = _Manager()
    for session in ("sX", "s-remote", "s-peer"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    # the remote worker: handle 'sX' on pcB
    _member(mesh, "sX", "s-remote", role="worker", machine="pcB")
    # a local session that happens to bear the same string
    _member(mesh, "reviewer", "sX", role="reviewer")
    _member(mesh, "peer", "s-peer", role="worker")
    _connect(mesh, "sX", "peer")

    result = mm._send_core(
        mesh, "sX", "peer", "forwarded by pcB", sender_machine="pcB",
    )

    assert result["from"] == "sX"
    assert mesh.members[result["from"]].machine == "pcB"


def test_an_external_send_is_not_read_as_a_session_name(home):
    """``external=True`` is the operator/policy voice, never a session lookup.

    A non-member sender keeps its token verbatim; this is the same branch the
    ``sender_machine`` test above takes.
    """
    mgr = _Manager()
    mgr.add("s-peer")
    mm, mesh = _mesh(mgr)
    _member(mesh, "peer", "s-peer", role="worker")
    _connect(mesh, "operator", "peer")  # unknown handle: connected to all

    result = mm._send_core(mesh, "operator", "peer", "a person typed this", external=True)
    assert result["from"] == "operator"


# --------------------------------------------------------------------------- #
# axis 4: 내부 발행 불변 — the policy engine's voice
# --------------------------------------------------------------------------- #
def test_the_policy_sender_keeps_resolve_sender(home):
    """축 「내부 발행 불변」 — the daemon's voice resolves as ``resolve_sender`` does.

    ``mesh_policy`` and the stall/stranded notices call ``_send_core`` with
    ``external=True``. That carve-out is what keeps the fix off the internal
    path: the assertion is EQUALITY with the untouched function, not a
    constant, so a later change that let the session-first rule reach the
    policy voice goes red here even if its own expected value moved.

    The roster is built so the two rules DISAGREE — a member wears ``policy``
    as its HANDLE while a different session is named ``policy``. Equality
    with ``resolve_sender`` is only evidence when the alternative answer
    differs; with a session-only roster both rules land on the same member
    and the assertion would pass whichever rule ran.
    """
    mgr = _Manager()
    for session in ("policy", "s-engine", "s-peer"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    # handle 'policy' -> session 's-engine'; session 'policy' -> handle 'engine'
    _member(mesh, "policy", "s-engine", role="worker")
    _member(mesh, "engine", "policy", role="worker")
    _member(mesh, "peer", "s-peer", role="leader")
    _connect(mesh, "policy", "peer")
    _connect(mesh, "engine", "peer")

    result = mm._send_core(
        mesh, mesh_policy.POLICY_SENDER, ["peer"], "stall warning",
        external=True, type="fyi",
    )

    expected = mm.resolve_sender(mesh.name, mesh_policy.POLICY_SENDER)
    assert expected is not None and expected.handle == "policy"
    assert result["from"] == "policy"
    assert mesh.members[result["from"]].session == "s-engine"
    # the session-first reading, which the fix must NOT apply here
    assert mm.member_for_session(mesh, mesh_policy.POLICY_SENDER).handle == "engine"


def test_the_policy_voice_is_no_member_when_nobody_wears_the_name(home):
    """The ordinary case: ``policy`` is not a handle and not a session name."""
    mgr = _Manager()
    for session in ("s-peer", "s-lead"):
        mgr.add(session)
    mm, mesh = _mesh(mgr)
    _member(mesh, "peer", "s-peer", role="worker")
    _member(mesh, "lead", "s-lead", role="leader")
    _connect(mesh, "lead", "peer")

    result = mm._send_core(
        mesh, mesh_policy.POLICY_SENDER, ["peer"], "stall warning",
        external=True, type="fyi",
    )
    assert result["from"] == "policy"


# --------------------------------------------------------------------------- #
# axis 5: 스풀 재생 — a send queued while the daemon was down keeps its namespace
# --------------------------------------------------------------------------- #
def _spool_apply(tmp_path, body: dict, session: str = "sX"):
    """Queue one mesh-send request on disk and let the drain replay it.

    This is the door that runs LATER: ``daemon_client`` writes the request
    body verbatim to ``request_spool`` when no daemon answers, and
    ``spool_drain._apply`` rebuilds the ``send()`` call from that dict. A
    field the replay forgets is a field the original call had — so a fix
    that only covers the live route leaves ``--from`` misattributed exactly
    when the daemon was down (found by the round-2 reviewer,
    ``CHANGES REQUESTED @ 9164640e``).
    """
    import asyncio

    from claude_launcher import request_spool
    from claude_launcher.daemon import spool_drain

    mm, mesh = _colliding_mesh()
    rid = request_spool.new_request_id()
    request_spool.put(
        session, "POST", "/api/mesh/m/messages", dict(body, **{}), rid,
    )
    app = {
        "mesh": mm, "manager": None,
        "spool_seen": request_spool.SeenIds(), "spool_inflight": set(),
    }
    assert asyncio.run(spool_drain.drain_once(app)) == 1
    return mesh, mesh.messages[-1]


def test_a_spooled_from_handle_replay_keeps_the_handle(home, tmp_path):
    """축 「스풀 재생 핸들 유지」 — ``--from <handle>`` replayed late is the handle.

    The daemon was down, so the CLI wrote its body to the spool. Replaying
    it must resolve ``from`` exactly as the live call would have: the token
    ``sX`` is the WORKER's handle, and the worker is who gets recorded. The
    pre-fix replay fell to the session-first rule and recorded the reviewer
    — the same defect, arriving through the door that runs after the caller
    has moved on.
    """
    mesh, message = _spool_apply(tmp_path, {
        "from": "sX", "to": "peer", "body": "replayed from my handle",
        "sender_is_handle": True,
    })
    assert message["from"] == "sX"
    assert mesh.members[message["from"]].session == "s-worker"


def test_a_spooled_default_send_replays_as_the_session(home, tmp_path):
    """The other half of the axis: no flag means the SESSION reading.

    ``$CLAUNCH_SESSION`` is a session name, so a spooled default send must
    still land on the reviewer. Writing the flag unconditionally would turn
    every replay into a handle lookup and re-break the default path — this
    test is what makes the first one meaningful rather than satisfied by a
    blanket ``sender_is_handle=True``.
    """
    mesh, message = _spool_apply(tmp_path, {
        "from": "sX", "to": "peer", "body": "replayed default spelling",
    })
    assert message["from"] == "sX-rev"
    assert mesh.members[message["from"]].session == "sX"
