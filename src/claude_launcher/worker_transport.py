"""How the test worker reaches a daemon's ``/pool/*`` routes.

Two ways (docs/test-worker-pool.md section 1):

* LAN -- a plain HTTP request to the address the person typed
  (``claunch worker add-daemon <url>``).
* relay -- the worker registers with the relay as backend
  ``claunch-worker-<worker name>`` and opens a ``PEER_OPEN`` stream to the
  daemon's backend for one raw HTTP/1.1 request, as daemons call each other
  (``daemon/relay_uplink.RelayUplink.peer_http``). The relay is not changed.
  Streams other backends open towards the worker are answered 404 by a small
  loopback server, the uplink's ``local_port``.

The relay code is imported only when a relay daemon is configured, so a
worker with LAN daemons alone never loads it.

Every call returns ``(status, body)``; body is ``{}`` for a 204. A daemon
that cannot be reached raises :class:`Unreachable`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

#: One call's ceiling. A lease long-poll waits at most 25 s on the daemon.
CALL_TIMEOUT = 30.0
BACKEND_PREFIX = "claunch-worker-"


class Unreachable(Exception):
    """The daemon could not be reached or its answer could not be read."""


def raw_request(path: str, body: dict, *, token: Optional[str] = None,
                host: str = "peer") -> bytes:
    """A self-delimiting HTTP/1.1 POST (``Connection: close`` +
    ``Content-Length``), the form a relay bridge carries."""
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    lines = [
        f"POST {path} HTTP/1.1",
        f"Host: {quote(host, safe='-._~:')}",
        "Content-Type: application/json",
        f"Content-Length: {len(payload)}",
        "Connection: close",
    ]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + payload


class LanTransport:
    """``<url>/pool/...`` over HTTP."""

    kind = "lan"

    def __init__(self, url: str, *, session_factory=None, verify_tls: bool = True) -> None:
        self.url = url.rstrip("/")
        self._factory = session_factory
        self.verify_tls = verify_tls
        self._session = None

    async def _client(self):
        if self._session is None or self._session.closed:
            import aiohttp

            if self._factory is not None:
                self._session = self._factory()
            elif self.verify_tls:
                self._session = aiohttp.ClientSession()
            else:
                # verify_tls false: an https LAN daemon with a self-signed certificate.
                self._session = aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(ssl=False))
        return self._session

    async def call(self, path: str, body: dict, *, token: Optional[str] = None,
                   timeout: float = CALL_TIMEOUT) -> Tuple[int, Dict[str, Any]]:
        import aiohttp

        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        session = await self._client()
        try:
            async with session.post(self.url + path, data=json.dumps(body), headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise Unreachable(f"{self.url}: {exc or type(exc).__name__}") from None
        return status, _body(status, text)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()


def _body(status: int, text: str) -> Dict[str, Any]:
    if status == 204 or not text:
        return {}
    try:
        doc = json.loads(text)
    except ValueError:
        raise Unreachable(f"HTTP {status} with a body that is not JSON") from None
    return doc if isinstance(doc, dict) else {}


class RelayTransport:
    """``/pool/...`` on daemon backend ``backend`` through a relay uplink."""

    kind = "relay"

    def __init__(self, hub: "RelayHub", relay: dict, backend: str) -> None:
        self._hub = hub
        self._relay = relay
        self.backend = backend

    async def call(self, path: str, body: dict, *, token: Optional[str] = None,
                   timeout: float = CALL_TIMEOUT) -> Tuple[int, Dict[str, Any]]:
        from .daemon import peer_client, relay_uplink

        uplink = await self._hub.uplink(self._relay)
        raw = raw_request(path, body, token=token, host=self.backend)
        try:
            resp = await uplink.peer_http(self.backend, raw, timeout=timeout)
        except relay_uplink.PeerError as exc:
            raise Unreachable(f"relay peer {self.backend!r}: {exc}") from None
        try:
            return peer_client.parse_response(resp)
        except peer_client.PeerHttpError as exc:
            raise Unreachable(f"relay peer {self.backend!r}: {exc}") from None

    async def close(self) -> None:
        return None


class RelayHub:
    """One relay uplink per relay (url, token) the worker's daemons name,
    registered as ``claunch-worker-<worker name>``, and the loopback server
    that answers streams opened towards the worker with 404."""

    #: How long :meth:`uplink` waits for the relay to accept the register.
    CONNECT_WAIT = 15.0

    def __init__(self, worker_name: str) -> None:
        self.backend_name = BACKEND_PREFIX + worker_name
        self._uplinks: Dict[tuple, Any] = {}
        self._tasks: Dict[tuple, asyncio.Task] = {}
        self._server = None
        self._port = 0

    async def _local(self) -> int:
        if self._server is None:
            async def refuse(reader, writer):
                try:
                    with _suppress():
                        await asyncio.wait_for(reader.read(65536), 5.0)
                    body = b'{"error": "a test worker serves nothing", "code": "not_found"}'
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: " + str(len(body)).encode() +
                                 b"\r\nConnection: close\r\n\r\n" + body)
                    with _suppress():
                        await writer.drain()
                finally:
                    writer.close()
            self._server = await asyncio.start_server(refuse, "127.0.0.1", 0)
            self._port = self._server.sockets[0].getsockname()[1]
        return self._port

    async def uplink(self, relay: dict):
        from .daemon.relay_uplink import RelayUplink

        verify = bool(relay.get("verify_tls", True))
        key = (relay.get("url"), relay.get("token"), verify)
        # The same relay with the other verify_tls setting is an old connection:
        # close it (and wait for its task to end) before the new one registers,
        # so the worker never holds two registrations under one name.
        stale = [k for k in self._uplinks if k[:2] == key[:2] and k != key]
        for old in stale:
            self._uplinks.pop(old).stop()
            task = self._tasks.pop(old)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        up = self._uplinks.get(key)
        if up is None:
            port = await self._local()
            up = RelayUplink(url=relay["url"], token=relay["token"], name=self.backend_name,
                             local_host="127.0.0.1", local_port=port,
                             verify_tls=verify)
            self._uplinks[key] = up
            self._tasks[key] = asyncio.ensure_future(up.run())
        deadline = asyncio.get_running_loop().time() + self.CONNECT_WAIT
        while not up.connected:
            if asyncio.get_running_loop().time() >= deadline:
                reason = up.last_error or "not registered"
                raise Unreachable(f"relay {relay.get('url')}: {reason}")
            await asyncio.sleep(0.1)
        return up

    async def close(self) -> None:
        for up in self._uplinks.values():
            up.stop()
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._uplinks.clear()
        self._tasks.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return exc[0] is not None and issubclass(exc[0], (OSError, asyncio.TimeoutError))


def transport_for(entry: dict, hub_factory) -> Any:
    """The transport a daemon entry asks for: ``url`` -> LAN, ``relay`` ->
    relay (``hub_factory()`` builds the shared hub on first use)."""
    from .worker_config import effective_verify_tls

    verify = effective_verify_tls(entry)
    relay = entry.get("relay")
    if isinstance(relay, dict) and relay.get("url"):
        backend = relay.get("backend") or ""
        if not backend:
            raise ValueError("a relay daemon needs its backend name (relay.backend)")
        return RelayTransport(hub_factory(), dict(relay, verify_tls=verify), backend)
    url = entry.get("url")
    if not url:
        raise ValueError("a daemon needs a url or a relay")
    return LanTransport(url, verify_tls=verify)
