"""The connection an asset was served on, returned when the asset is.

A browser holds a connection open after the answer arrives -- Firefox for
115 seconds by default -- and counts it against a per-server ceiling of six.
The dashboard asks for twelve assets on a load, so the load by itself fills
that pool, and the terminal's WebSocket upgrade that follows waits in the
browser's own connection queue, never sent, until an idle connection
expires. Nothing arrives here to record, which is why three rounds of this
failure had only a person's account to go on (claunch-6j09).

Closing each asset's connection with its response returns the slot at
delivery instead of two minutes later. These pin that, and pin where it
stops: the API keeps its connections, because the reads that use them are
budgeted elsewhere and a socket per read is the thing being avoided.

The header is the signal, not the contract -- a test that only reads
``Connection: close`` would pass against a server that sent it and then held
the socket anyway. So these speak HTTP over a raw socket and watch what the
server does with it.
"""

from __future__ import annotations

import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon.api import (
    STATIC_IDLE_CLOSE_SECONDS,
    _STATIC_DIR,
    _busy,
    build_app,
)
from claude_launcher.daemon.manager import SessionManager

BEARER = {"Authorization": "Bearer sekrit"}

#: Long enough that a server which intends to keep the connection has
#: finished answering, short enough that a whole suite is not paying for it.
LINGER = 1.0


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _serve(app) -> TestClient:
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def _raw_get(port: int, path: str, *, auth: bool = False,
                   linger: float = LINGER) -> tuple[bytes, bool]:
    """One HTTP/1.1 GET on a socket of our own, kept open afterwards.

    Returns the response head and whether the server closed the connection,
    which is the question these tests are actually asking.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: keep-alive"]
    if auth:
        lines.append("Authorization: Bearer sekrit")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()

    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    # Drain the body, then see whether the peer goes away on its own. EOF
    # here is the server closing; a timeout is the server holding.
    try:
        await asyncio.wait_for(reader.read(), linger)
        closed = reader.at_eof()
    except asyncio.TimeoutError:
        closed = False
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionResetError, OSError):
        pass
    return head, closed


async def _read_one(reader) -> bytes:
    """Read one answer off a shared connection and drain exactly its body.

    ``readuntil`` on a second request would otherwise scan through the
    previous answer's body (app.js is megabytes) and trip the stream's
    line limit, so the length header says how much to take.
    """
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
            break
    if length:
        await asyncio.wait_for(reader.readexactly(length), 10)
    return head

def test_an_asset_does_not_leave_its_connection_in_the_pool(home, tmp_path):
    """The load is what fills the browser's pool, so the load is where the
    connections have to come back — within a bound the server names.

    The first answer to this was to close each asset's connection with its
    response (claunch-6j09). At eighty assets a load (claunch-d5yp4.1.1:
    80 requests, 2.27 MB of bodies) that is eighty handshakes for a page
    the browser could have carried over six connections, so the connection
    now stays up between assets and is closed once the connection has been
    idle for ``STATIC_IDLE_CLOSE_SECONDS``. What this test pins is the
    guarantee, not the mechanism: a load's connections come back inside
    that bound. It also pins that they are NOT closed with each answer any
    more — one socket answers several assets, which is the whole point.
    """

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            for path in ("/", "/static/app.js", "/static/style.css"):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write(
                        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Connection: keep-alive\r\n\r\n".encode()
                    )
                    await writer.drain()
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                    assert b" 200 " in head, (path, head[:80])
                    assert b"connection: close" not in head.lower(), (
                        f"{path} still closes with its answer", head[:200]
                    )
                    # The bound: the server closes the idle connection itself
                    # inside STATIC_IDLE_CLOSE_SECONDS (plus scheduling slack).
                    await asyncio.wait_for(
                        reader.read(), STATIC_IDLE_CLOSE_SECONDS + 3.0
                    )
                    assert reader.at_eof(), f"{path} left its connection open"
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except (ConnectionResetError, OSError):
                        pass
        finally:
            await client.close()

    asyncio.run(run())


def test_one_connection_carries_several_assets(home, tmp_path):
    """What the idle window buys: the six sockets the browser will open
    serve the whole load, instead of one handshake per asset."""

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                for path in ("/static/style.css", "/static/app.js", "/"):
                    writer.write(
                        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        f"Connection: keep-alive\r\n\r\n".encode()
                    )
                    await writer.drain()
                    head = await _read_one(reader)
                    assert b" 200 " in head, (path, head[:80])
                    assert not reader.at_eof(), f"{path} closed the shared connection"
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, OSError):
                    pass
        finally:
            await client.close()

    asyncio.run(run())


def test_the_idle_close_does_not_cut_a_reused_connection(home, tmp_path, monkeypatch):
    """A request arriving inside the idle window keeps the connection: the
    pending close is dropped when the next request starts, so an answer is
    never cut mid-flight."""

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                for _ in range(2):
                    writer.write(
                        b"GET /static/style.css HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                    await writer.drain()
                    head = await _read_one(reader)
                    assert b" 200 " in head, head[:80]
                    # Sleep most of the idle window between requests: a
                    # timer that is not cancelled would fire inside this
                    # gap and take the next answer with it.
                    await asyncio.sleep(STATIC_IDLE_CLOSE_SECONDS * 0.6)
                assert not reader.at_eof(), "a reused connection was closed early"
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, OSError):
                    pass
        finally:
            await client.close()

    asyncio.run(run())


def test_the_api_keeps_its_connections(home, tmp_path):
    """Where this stops. The page's reads ride one socket precisely so they
    do not spend a connection each; closing their connections would undo
    that and make every read pay a handshake."""

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            head, closed = await _raw_get(port, "/api/health", auth=True)
            assert b" 200 " in head, head[:80]
            assert b"connection: close" not in head.lower(), head[:200]
            assert not closed, "an API response gave up its connection"
        finally:
            await client.close()

    asyncio.run(run())


def test_releasing_the_connection_did_not_cost_the_revalidation(home, tmp_path):
    """The same middleware carries both, and the older one is what keeps an
    upgraded daemon from serving the UI it just replaced."""

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            for path in ("/", "/static/app.js", "/static/style.css"):
                resp = await client.get(path)
                assert resp.status == 200, path
                assert "no-cache" in resp.headers.get("Cache-Control", ""), path
                if path != "/":
                    assert resp.headers.get("ETag") or resp.headers.get(
                        "Last-Modified"
                    ), path
                await resp.read()
        finally:
            await client.close()

    asyncio.run(run())


def test_text_assets_are_gzipped_when_the_client_accepts_them(home, tmp_path):
    """app.js is a 2.9 MB bundle served over relays as well as localhost,
    and the relay path pays the full weight on every cold load. A client
    that sends Accept-Encoding: gzip gets the encoded body (the test client
    transparently decodes it back); one that does not gets identity. The
    revalidating load still answers 304 untouched."""

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            want = (_STATIC_DIR / "style.css").read_bytes()
            resp = await client.get(
                "/static/style.css", headers={"Accept-Encoding": "gzip, deflate"}
            )
            assert resp.status == 200, await resp.text()
            assert resp.headers.get("Content-Encoding") == "gzip", resp.headers
            assert await resp.read() == want
            # The revalidation machinery is untouched: same validator, same
            # 304 to a conditional GET.
            assert resp.headers.get("ETag") or resp.headers.get("Last-Modified")
            stamp = resp.headers.get("Last-Modified")
            if stamp:
                again = await client.get(
                    "/static/style.css",
                    headers={
                        "Accept-Encoding": "gzip",
                        "If-Modified-Since": "Wed, 21 Oct 2099 07:28:00 GMT",
                    },
                )
                assert again.status == 304, again.status
                assert again.headers.get("Content-Encoding") is None
            plain = await client.get(
                "/static/style.css", headers={"Accept-Encoding": "identity"}
            )
            assert plain.headers.get("Content-Encoding") is None
            assert await plain.read() == want
        finally:
            await client.close()

    asyncio.run(run())


def test_the_compression_gate(home):
    """What qualifies, decided before a body is spent on it: only 200
    answers to GET of a text content type, only with gzip offered."""

    from types import SimpleNamespace

    from claude_launcher.daemon.api import _wants_gzip

    def req(method="GET", accept="gzip", path="/static/style.css", extra=None):
        headers = {"Accept-Encoding": accept}
        headers.update(extra or {})
        return SimpleNamespace(method=method, headers=headers, path=path)

    def resp(status=200):
        return SimpleNamespace(status=status)

    assert _wants_gzip(req(), resp()) is True
    assert _wants_gzip(req(accept="GZIP"), resp()) is True
    assert _wants_gzip(req(accept="br, gzip;q=0.8"), resp()) is True
    assert _wants_gzip(req(path="/"), resp()) is True
    assert _wants_gzip(req(path="/static/app.js"), resp()) is True
    # A coding we did not encode must not be claimed.
    assert _wants_gzip(req(accept="br"), resp()) is False
    assert _wants_gzip(req(accept="identity"), resp()) is False
    # Binary assets and error answers stay as they are.
    assert _wants_gzip(req(path="/static/vendor/xterm.woff2"), resp()) is False
    assert _wants_gzip(req(path="/static/logo.png"), resp()) is False
    assert _wants_gzip(req(), resp(status=304)) is False
    assert _wants_gzip(req(method="POST"), resp()) is False
    # HEAD has no body to encode, and an encoded HEAD leaks the compressor's
    # flush onto the connection (claunch-lrt95.9.1).
    assert _wants_gzip(req(method="HEAD"), resp()) is False
    # A revalidating load answers 304 with no body; it must not carry a
    # Content-Encoding promise either (the 304 stamps whatever coding is
    # enabled, body or no body).
    assert _wants_gzip(req(extra={"If-Modified-Since": "Wed, 21 Oct 2099 07:28:00 GMT"}), resp()) is False
    assert _wants_gzip(req(extra={"If-None-Match": '"abc"'}), resp()) is False


def test_a_whole_load_gives_its_connections_back(home, tmp_path):
    """The whole point, at the size the failure has.

    A dozen assets against a browser ceiling of six, the terminal's upgrade
    queued behind them. This walks that load on separate sockets and checks
    the far side: every one of them is closed by the server's idle window,
    so the upgrade finds a slot — later than with the old close-per-answer,
    but seconds later rather than the browser's two minutes (claunch-6j09,
    claunch-d5yp4.1.1).
    """

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            load = [
                "/",
                "/static/vendor/xterm.css",
                "/static/style.css",
                "/static/observer.css",
                "/static/vendor/xterm.js",
                "/static/vendor/addon-fit.js",
                "/static/observer.js",
                "/static/diagram-viewport.js",
                "/static/app.js",
            ]
            results = await asyncio.gather(
                *(_raw_get(port, p, linger=STATIC_IDLE_CLOSE_SECONDS + 3.0) for p in load)
            )
            held = [p for p, (_, closed) in zip(load, results) if not closed]
            assert not held, f"still holding after the load: {held}"
        finally:
            await client.close()

    asyncio.run(run())


def test_a_body_slower_than_the_window_still_ends_in_a_close(home, tmp_path):
    """The window measures idleness, so a body in flight must not eat it.

    ``_current_request`` is cleared before ``finish_response`` writes the
    body, so a timer that only looked at it fired "idle" in the middle of a
    large asset, closed nothing, and left the connection to aiohttp's own
    3630 s keep-alive — the pool exhaustion claunch-6j09 removed, back
    through one slow client (claunch-d5yp4.1.1 review). The client here
    stops reading for longer than the window, exactly as a slow relay
    would, and the connection still has to come back.
    """

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    b"GET /static/app.js HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                assert b" 200 " in head, head[:80]
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1].strip())
                assert length > 0, head[:200]
                # Stop reading past the idle window: the timer fires while
                # the server is still writing this body.
                await asyncio.sleep(STATIC_IDLE_CLOSE_SECONDS + 1.0)
                await asyncio.wait_for(reader.readexactly(length), 30)
                await asyncio.wait_for(
                    reader.read(), STATIC_IDLE_CLOSE_SECONDS + 3.0
                )
                assert reader.at_eof(), (
                    "the window dropped its timer during a body write and "
                    "never came back for the connection"
                )
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, OSError):
                    pass
        finally:
            await client.close()

    asyncio.run(run())


def test_an_api_answer_bound_with_a_static_one_still_returns(home, tmp_path):
    """An /api/ answer must not leave the connection without its window.

    A connection that carried ``/static/style.css`` and then ``/api/health``
    used to end with no timer: the request entry cancelled the asset's
    timer and only static answers armed a new one. When both answers arrive
    together (one socket, pipelined), the same hole shows on a single
    response pair, and the connection lives until aiohttp's 3630 s
    keep-alive (claunch-d5yp4.1.1 review).
    """

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    b"GET /static/style.css HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                head = await _read_one(reader)
                assert b" 200 " in head, head[:80]
                writer.write(
                    b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Authorization: Bearer sekrit\r\nConnection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                head = await _read_one(reader)
                assert b" 200 " in head, head[:80]
                await asyncio.wait_for(
                    reader.read(), STATIC_IDLE_CLOSE_SECONDS + 3.0
                )
                assert reader.at_eof(), (
                    "a static+api connection was left with no idle timer"
                )
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, OSError):
                    pass
        finally:
            await client.close()

    asyncio.run(run())


class _PendingWaiter:
    """aiohttp's ``_waiter`` while ``start()`` waits for the next request."""

    def __init__(self, done: bool = False):
        self._done = done

    def done(self) -> bool:
        return self._done


class _Aiohttp3100Protocol:
    """The attributes aiohttp 3.10.0's RequestHandler actually has.

    Before 3.10.6 there is no ``_request_in_progress``, and
    ``_handler_waiter`` only arrived in 3.10.2 -- and this repository's pin
    allows any of them. Two earlier revisions probed those and folded a
    missing attribute to "busy", which on 3.10.0-3.10.5 meant no static
    connection ever closed. Measured with this module on real aiohttp
    3.10.0, four of its ten tests went red (claunch-d5yp4.1.1, review).

    ``_waiter`` is the whole answer and it exists on every version:
    ``start()`` holds a pending future only while waiting for the next
    request line, and ``None`` for the handler and the body write.
    """

    def __init__(self, *, waiting_for_request: bool, cancelled: bool = False):
        self._current_request = None
        self._messages = ()
        if waiting_for_request:
            self._waiter = _PendingWaiter(done=cancelled)
        else:
            # inside start(): handler running, or its body being written
            self._waiter = None


def test_the_idle_judgement_needs_no_version_specific_attribute(home, tmp_path):
    """``_busy`` is decided by ``_waiter``, which every aiohttp has.

    A connection waiting for its next request line must read as idle, or
    the window never closes on aiohttp before 3.10.6. One inside
    ``start()`` -- handler running or body being written -- must read as
    busy, or the window closes mid-answer.
    """

    assert _busy(_Aiohttp3100Protocol(waiting_for_request=True)) is False, (
        "a 3.10.0-shaped connection waiting for its next request was judged "
        "busy: its window would never fire and the socket would live to the "
        "3630 s keep-alive"
    )
    assert _busy(_Aiohttp3100Protocol(waiting_for_request=False)) is True, (
        "a 3.10.0-shaped connection inside start() -- handler or body write "
        "-- was judged idle: a timer could close it mid-answer"
    )
    assert _busy(
        _Aiohttp3100Protocol(waiting_for_request=True, cancelled=True)
    ) is True, "a consumed waiter is not idle"


def test_a_head_answer_carries_no_body_when_gzip_is_offered(home, tmp_path):
    """A HEAD answer is headers alone, gzip offered or not
    (claunch-lrt95.9.1).

    With compression enabled, aiohttp finishes a HEAD answer by flushing its
    compressor: an empty gzip stream, 20 bytes, goes out after the headers.
    A client that reuses the connection then reads ``1f 8b ...`` where the
    next status line should be ("Bad status line"). Two HEADs on one socket
    show it: everything after the first head must be the second head.
    """

    async def run():
        client = await _serve(build_app(_manager(), "sekrit", started_at=time.monotonic()))
        try:
            port = client.server.port
            for path in ("/static/style.css", "/static/app.js", "/"):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    one = (f"HEAD {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                           f"Accept-Encoding: gzip\r\n")
                    writer.write((one + "\r\n" + one + "Connection: close\r\n\r\n").encode())
                    await writer.drain()
                    data = await asyncio.wait_for(reader.read(), 5)
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except (ConnectionResetError, OSError):
                        pass
                first, sep, rest = data.partition(b"\r\n\r\n")
                assert sep and first.startswith(b"HTTP/1.1 200"), (path, data[:200])
                assert rest.startswith(b"HTTP/1.1 200"), (path, rest[:40])
                assert rest.endswith(b"\r\n\r\n") and rest.count(b"\r\n\r\n") == 1, (
                    path, rest[-40:])
        finally:
            await client.close()

    asyncio.run(run())
