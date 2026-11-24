"""Cross-repo federation e2e: two in-process daemons linked through a real
psmux-relay backend bridge (PEER_OPEN), exchanging a mesh over the wire.

Covers the full remote path the unit tests fake: invite minted on daemon A,
redeemed on daemon B — the link handshake, member push and message forward all
travel as raw HTTP over relay-bridged streams — and the message physically
lands in A's recipient terminal via paste injection.

The relay tests are skipped unless a peering-capable psmux-relay binary is
available (build the mux-relay ``backend-peering`` branch where
``_relay_exe.relay_roots`` looks, or point ``PSMUX_RELAY_EXE`` at one).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aiohttp import web

from claude_launcher import store
from claude_launcher.daemon.__main__ import _wire_federation
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager, PeerUnreachable
from claude_launcher.daemon.relay_uplink import RelayPool, RelayUplink

from _relay_exe import find_relay_exe, skip_reason

PASSWORD = "fed-pw"
BACKEND_TOKEN = "fed-backend-token"

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


RELAY_EXE = find_relay_exe()
requires_relay = pytest.mark.skipif(RELAY_EXE is None, reason=skip_reason())


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Daemon:
    """One in-process claunch daemon: app + manager + mesh + relay uplink."""

    def __init__(self, name: str, relay_port: int, mesh_root: Path) -> None:
        self.name = name
        self.manager = SessionManager(
            idle_threshold=0.5, scrollback=200, restore_default=False
        )
        self.mesh = MeshManager(self.manager, settle=0.05, root=mesh_root)
        self.app = build_app(
            self.manager, f"token-{name}", started_at=time.monotonic(),
            mesh=self.mesh,
        )
        self.relay_port = relay_port
        self.runner: web.AppRunner | None = None
        self.uplink: RelayUplink | None = None
        #: The daemon wires federation to a RelayPool, not to a bare uplink,
        #: so the test drives the same object the daemon does — with one
        #: relay in it here.
        self.pool: RelayPool | None = None
        self.uplink_task: asyncio.Task | None = None

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        port = _free_port()
        self.port = port
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.uplink = RelayUplink(
            url=f"ws://127.0.0.1:{self.relay_port}/",
            token=BACKEND_TOKEN,
            name=self.name,
            local_host="127.0.0.1",
            local_port=port,
        )
        self.pool = RelayPool([self.uplink])
        self.uplink_task = asyncio.ensure_future(self.pool.run())
        _wire_federation(self.mesh, self.pool)
        self.mesh.start()

    async def stop(self) -> None:
        if self.pool is not None:
            self.pool.stop()
        if self.uplink_task is not None:
            self.uplink_task.cancel()
            try:
                await self.uplink_task
            except (asyncio.CancelledError, Exception):
                pass
        await self.mesh.shutdown()
        await self.manager.shutdown_all()
        if self.runner is not None:
            await self.runner.cleanup()


def _terminal_text(session) -> str:
    """Everything the session has printed — scrollback AND the visible grid.

    The 30-row viewport alone is not evidence of delivery: a delivery block
    is 16 lines, the echo harness prints every one of them back, and the
    message body sits a third of the way down. So the body is on screen for
    only the few milliseconds it takes the rest of the block to drain, and a
    poll that looks at the visible grid is racing that scroll. `capture()`
    and `capture(history=True)` are disjoint — the second returns only what
    has scrolled OFF — so the question "did it ever reach the terminal" is
    the two of them together.
    """
    return "\n".join(session.capture(history=True) + session.capture())


async def _wait(cond, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


@requires_relay
def test_mesh_federation_over_real_relay(home, tmp_path):
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        relay_port = _free_port()
        cfg_dir = tmp_path / "relay"
        cfg_dir.mkdir()
        relay = subprocess.Popen(
            [
                str(RELAY_EXE),
                "--ws-plain",
                "--ws-addr", f"127.0.0.1:{relay_port}",
                "--config", str(cfg_dir / "relay.toml"),
                "--password", PASSWORD,
                "--backend-token", BACKEND_TOKEN,
                "--allow-backend-peering",
                "--web-dir", str(cfg_dir / "noweb"),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        a = _Daemon("pca", relay_port, tmp_path / "meshA")
        b = _Daemon("pcb", relay_port, tmp_path / "meshB")
        try:
            await a.start()
            await b.start()
            await _wait(
                lambda: a.uplink.connected and b.uplink.connected,
                "both uplinks to register",
            )
            if not a.uplink.peering:
                pytest.skip("relay binary lacks CAP_PEERING — rebuild mux-relay")

            # daemon A is the mesh's PRIMARY and hosts a recipient session
            a.manager.create(SessionDef(name="sa", harness="py", cwd=str(tmp_path)))
            a.mesh.create("fedmesh")
            await a.mesh.join("fedmesh", "sa", handle="alice")
            code = a.mesh.invite("fedmesh")["code"]

            # a session on daemon B joins by address, redeeming the ticket:
            # one call over the relay creates the MIRROR and the member
            b.manager.create(SessionDef(name="sb", harness="py", cwd=str(tmp_path)))
            member = await b.mesh.join(
                "fedmesh@pca", "sb", code=code
            )
            assert member.handle == "sb"  # claunch-exo1o: the handle is the session name
            mesh_b = b.mesh.get("fedmesh")
            assert mesh_b.primary == "pca"
            # absolute roster: every member names its own daemon
            assert mesh_b.members["alice"].machine == "pca"
            # the join was decided by the primary (authoritative roster)
            assert a.mesh.get("fedmesh").members["sb"].machine == "pcb"

            # a message from sb is sequenced by the primary over the bridge
            # and typed into alice's terminal by A's worker
            sent = await b.mesh.send("fedmesh", "sb", "alice", "hello over relay")
            assert sent["queued"] is False  # the primary answered live
            assert sent["recipients"] == ["alice"]
            session_a = a.manager.get("sa")
            await _wait(
                lambda: "hello over relay" in _terminal_text(session_a),
                "cross-machine delivery into the recipient terminal",
                timeout=25.0,
            )
            # the fanout converges the mirror's log with the primary's
            await _wait(
                lambda: [m["id"] for m in b.mesh.get("fedmesh").messages]
                == [m["id"] for m in a.mesh.get("fedmesh").messages],
                "mirror log to converge",
            )
            assert mesh_b.outbox == []
        finally:
            await b.stop()
            await a.stop()
            relay.terminate()
            try:
                relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                relay.kill()

    asyncio.run(run())


def _start_relay(tmp_path: Path, relay_port: int) -> subprocess.Popen:
    cfg_dir = tmp_path / "relay"
    cfg_dir.mkdir()
    return subprocess.Popen(
        [
            str(RELAY_EXE),
            "--ws-plain",
            "--ws-addr", f"127.0.0.1:{relay_port}",
            "--config", str(cfg_dir / "relay.toml"),
            "--password", PASSWORD,
            "--backend-token", BACKEND_TOKEN,
            "--allow-backend-peering",
            "--web-dir", str(cfg_dir / "noweb"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@requires_relay
def test_daemon_attach_over_real_relay_through_the_web_api(home, tmp_path):
    """Daemon attach end to end, driven through the HTTP routes the web UI
    calls: publish and offer on the owners, discover and attach on a guest,
    a session join with no approval, an approved public attach, detach."""
    import aiohttp

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        relay_port = _free_port()
        relay = _start_relay(tmp_path, relay_port)
        a = _Daemon("pca", relay_port, tmp_path / "meshA")
        b = _Daemon("pcb", relay_port, tmp_path / "meshB")
        c = _Daemon("pcc", relay_port, tmp_path / "meshC")
        http = aiohttp.ClientSession()

        async def call(d, method, path, body=None):
            async with http.request(
                method, f"http://127.0.0.1:{d.port}{path}", json=body,
                headers={"Authorization": f"Bearer token-{d.name}"},
            ) as resp:
                return resp.status, await resp.json()

        try:
            for d in (a, b, c):
                await d.start()
            await _wait(
                lambda: all(d.uplink.connected for d in (a, b, c)),
                "three uplinks to register",
            )
            if not a.uplink.listing:
                pytest.skip("relay binary lacks CAP_PEER_LIST — rebuild mux-relay")

            a.mesh.create("pub")
            a.mesh.create("hidden")
            c.mesh.create("inv")
            status, doc = await call(a, "PUT", "/api/mesh/pub/visibility",
                                     {"visibility": "public"})
            assert status == 200, doc
            status, doc = await call(c, "POST", "/api/mesh/inv/offers",
                                     {"machine": "pcb"})
            assert status == 201 and doc["visibility"] == "invited", doc

            # B sees the union over the relay: A's public mesh, C's offer
            status, doc = await call(b, "GET", "/api/relay/meshes")
            assert status == 200, doc
            rows = {(r["mesh"], r["machine"]): r for r in doc["meshes"]}
            assert set(rows) == {("pub", "pca"), ("inv", "pcc")}, doc
            assert rows[("inv", "pcc")]["access"] == "offer"
            assert rows[("pub", "pca")]["access"] == "approval"
            assert doc["errors"] == {}, doc

            # the offered mesh attaches in one call, no approval
            status, doc = await call(b, "POST", "/api/mesh/inv@pcc/attach", {})
            assert status == 201 and doc["attached"], doc
            assert b.mesh.get("inv@pcc").primary == "pcc"
            assert doc["mesh"] == "inv@pcc"
            assert "pcb" in c.mesh.get("inv").links

            # a session on B then joins by the bare name, no approval
            b.manager.create(SessionDef(name="sb", harness="py", cwd=str(tmp_path)))
            status, doc = await call(b, "POST", "/api/mesh/inv@pcc/members",
                                     {"session": "sb", "handle": "bob"})
            assert status == 201, doc
            # the sent handle is dropped (claunch-exo1o)
            assert c.mesh.get("inv").members["sb"].machine == "pcb"

            # one hop: A does not see C's mesh through B's mirror
            status, doc = await call(a, "GET", "/api/relay/meshes")
            assert [(r["mesh"], r["machine"]) for r in doc["meshes"]] == [], doc

            # the public mesh waits for its owner
            status, doc = await call(b, "POST", "/api/mesh/pub@pca/attach", {})
            assert status == 202 and doc["pending"], doc
            rid = doc["request_id"]
            status, info = await call(a, "GET", "/api/mesh/pub")
            assert [r["attach"] for r in info["requests"]] == [True], info
            status, doc = await call(
                a, "POST", f"/api/mesh/pub/requests/{rid}/approve", {}
            )
            assert status == 200 and doc["delivered"], doc
            await _wait(lambda: "pub@pca" in [m.name for m in b.mesh.list()],
                        "the grant to land on B")

            # detach: the owner drops B and its member, the mirror goes
            status, doc = await call(b, "DELETE", "/api/mesh/inv@pcc/attach")
            assert status == 200 and doc["notified"], doc
            assert "pcb" not in c.mesh.get("inv").links
            assert "sb" not in c.mesh.get("inv").members
            assert "inv@pcc" not in [m.name for m in b.mesh.list()]
        finally:
            await http.close()
            for d in (c, b, a):
                await d.stop()
            relay.terminate()
            try:
                relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                relay.kill()

    asyncio.run(run())


@requires_relay
def test_renamed_daemon_migrates_its_peers_over_real_relay(home, tmp_path):
    """A guest daemon re-registers on the relay under a new name: the owner
    learns it from the guest's rename notice (sent over the link it holds
    for the old name) and moves the link and the guest's member."""
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        relay_port = _free_port()
        relay = _start_relay(tmp_path, relay_port)
        a = _Daemon("pca", relay_port, tmp_path / "meshA")
        b = _Daemon("pcb", relay_port, tmp_path / "meshB")
        try:
            await a.start()
            await b.start()
            await _wait(lambda: a.uplink.connected and b.uplink.connected,
                        "both uplinks to register")
            if not a.uplink.peering:
                pytest.skip("relay binary lacks CAP_PEERING — rebuild mux-relay")
            a.mesh.create("m")
            # pcb asks pca back (/peer/mesh/offer/check) while pca's push is
            # still waiting on the relay, and stores the offer on its yes
            await a.mesh.offer_mesh("m", "pcb")
            assert [o["mesh"] for o in b.mesh.offers_received()] == ["m"]
            # what a daemon from before the check answers for its route: a
            # plain 404, which reaches the transport as status 404
            with pytest.raises(PeerUnreachable) as old:
                await b.mesh.peer_transport("pca", "/peer/mesh/nosuch", {})
            assert old.value.status == 404
            await b.mesh.attach("m@pca")
            b.manager.create(SessionDef(name="sb", harness="py", cwd=str(tmp_path)))
            await b.mesh.join("m@pca", "sb")
            assert a.mesh.get("m").members["sb"].machine == "pcb"

            # B comes back under a new relay name
            b.pool.stop()
            b.uplink_task.cancel()
            try:
                await b.uplink_task
            except (asyncio.CancelledError, Exception):
                pass
            b.uplink = RelayUplink(
                url=f"ws://127.0.0.1:{relay_port}/", token=BACKEND_TOKEN,
                name="pcb2", local_host="127.0.0.1", local_port=b.port,
            )
            b.pool = RelayPool([b.uplink])
            b.uplink_task = asyncio.ensure_future(b.pool.run())
            _wire_federation(b.mesh, b.pool)  # sets mesh.machine = "pcb2"
            await _wait(lambda: b.uplink.connected, "B to re-register")

            mesh_a = a.mesh.get("m")
            await _wait(lambda: "pcb2" in mesh_a.links,
                        "the owner to move the link to the new name",
                        timeout=25.0)
            assert "pcb" not in mesh_a.links
            assert mesh_a.members["sb"].machine == "pcb2"
            # the owner moves the link while it handles /peer/mesh/renamed;
            # the guest clears its notice only once that call's answer is
            # back, so under load the two land a moment apart
            await _wait(lambda: b.mesh.get("m@pca").rename_notice is None,
                        "the guest to clear its rename notice")
            # and the link works under the new name: another session there
            # joins with no approval
            b.manager.create(SessionDef(name="sb2", harness="py", cwd=str(tmp_path)))
            member = await b.mesh.join("m@pca", "sb2")
            assert member.handle == "sb2"
            assert mesh_a.members["sb2"].machine == "pcb2"
        finally:
            await b.stop()
            await a.stop()
            relay.terminate()
            try:
                relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                relay.kill()

    asyncio.run(run())


@requires_relay
def test_remote_shadow_over_real_relay(home, tmp_path):
    """Daemon B looks at daemon A's mesh member through the real relay: the
    card, the output-only terminal on a live PEER_OPEN bridge, and the
    session line (daemon/shadow.py)."""
    import json

    import aiohttp

    from claude_launcher.daemon import shadow as shadow_mod

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )

    async def run():
        relay_port = _free_port()
        relay = _start_relay(tmp_path, relay_port)
        a = _Daemon("pca", relay_port, tmp_path / "meshA")
        b = _Daemon("pcb", relay_port, tmp_path / "meshB")
        try:
            await a.start()
            await b.start()
            await _wait(
                lambda: a.uplink.connected and b.uplink.connected,
                "both uplinks to register",
            )
            if not a.uplink.peering:
                pytest.skip("relay binary lacks CAP_PEERING — rebuild mux-relay")
            a.manager.create(SessionDef(name="sa", harness="py", cwd=str(tmp_path)))
            a.mesh.create("fedmesh")
            await a.mesh.join("fedmesh", "sa", handle="alice")
            a.manager.set_note("sa", "seen from pcb")
            b.manager.create(SessionDef(name="sb", harness="py", cwd=str(tmp_path)))
            await b.mesh.join(
                "fedmesh@pca", "sb", code=a.mesh.invite("fedmesh")["code"]
            )
            session_a = a.manager.get("sa")
            await _wait(lambda: "READY" in _terminal_text(session_a), "sa to start")

            base = f"http://127.0.0.1:{b.port}"
            auth = {"Authorization": "Bearer token-pcb"}
            async with aiohttp.ClientSession(headers=auth) as http:
                async with http.get(base + "/api/shadows") as resp:
                    doc = await resp.json()
                rows = doc["shadows"]
                assert [(r["machine"], r["session"]) for r in rows] == [("pca", "sa")]
                assert rows[0]["card"]["note"] == "seen from pcb"
                assert rows[0]["card"]["handle"] == "alice"

                async with http.ws_connect(base + "/api/shadows/pca/sa/ws") as ws:
                    init = json.loads((await asyncio.wait_for(ws.receive(), 15)).data)
                    assert init["type"] == "init"
                    repaint = await asyncio.wait_for(ws.receive(), 15)
                    # The repaint is sa's current 30-row screen. The join
                    # briefing is typed into sa after READY and echoed back,
                    # so depending on when it lands the screen shows READY or
                    # the tail of that echo (claunch-6deos.1) -- either way it
                    # is sa's terminal, which is what the bridge must carry.
                    assert b"READY" in repaint.data or b"echo:" in repaint.data
                    # more output than one relay frame (64 KiB) carries: 25
                    # lines of ~3000 characters (under a tty's 4095-byte
                    # canonical line), each typed and echoed back. macOS caps
                    # a canonical line at 1024 bytes (MAX_CANON), so there the
                    # lines are shorter and more numerous for the same volume.
                    n_lines, line_fill = (25, 3000) if sys.platform != "darwin" else (80, 900)
                    for i in range(n_lines):
                        async with http.post(
                            base + "/api/shadows/pca/sa/line",
                            json={"text": f"line{i:02d}-" + "x" * line_fill,
                                  "input_id": f"relay-{i}"},
                        ) as resp:
                            assert resp.status == 200, await resp.text()
                    seen = b""
                    deadline = time.monotonic() + 30
                    last = f"echo:line{n_lines - 1:02d}-".encode()
                    while last not in seen and time.monotonic() < deadline:
                        msg = await asyncio.wait_for(ws.receive(), 30)
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            seen += msg.data
                    assert len(seen) > 2 * 65536
                    for i in range(n_lines):
                        assert f"echo:line{i:02d}-".encode() in seen, i

                    # one line near shadow.MAX_LINE (claunch-an4fd): the host
                    # types all of it -- ``bytes`` is what it wrote, the text
                    # and its Enter -- and the child's answer comes back on
                    # the stream. The child reads only what fits a tty's
                    # canonical line, so the answer is checked by its head.
                    long_line = "long-" + "y" * 18000
                    assert len(long_line) <= shadow_mod.MAX_LINE
                    async with http.post(
                        base + "/api/shadows/pca/sa/line",
                        json={"text": long_line, "input_id": "relay-long"},
                    ) as resp:
                        assert resp.status == 200, await resp.text()
                        assert (await resp.json())["bytes"] == len(long_line) + 1
                    if sys.platform == "darwin":
                        # the tty discards a canonical line over 1024 bytes,
                        # so the child never answers; ``bytes`` above is the
                        # check that the host typed all of it
                        return
                    seen = b""
                    deadline = time.monotonic() + 30
                    while b"echo:long-" not in seen and time.monotonic() < deadline:
                        msg = await asyncio.wait_for(ws.receive(), 30)
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            seen += msg.data
                    assert b"echo:long-yyyy" in seen
        finally:
            await b.stop()
            await a.stop()
            relay.terminate()
            try:
                relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                relay.kill()

    asyncio.run(run())
