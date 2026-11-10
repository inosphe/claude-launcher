"""The timeline's only door into the daemon: the daemon's own HTTP API.

The timeline runs inside the daemon process (claunch-al7b9.3) and still reads
and writes through ``/api/*`` over loopback, the same calls the stand-alone
demo made (claunch-al7b9 D3). That keeps one boundary: the collectors and the
command allow-list see the daemon only as an API, and the timeline can move
out of the process again without changing them.

The address comes from ``daemon.json`` (``paths.daemon_json``, the record the
daemon writes once it listens), and the token is handed in by the daemon.
The token stays in this process; the browser talks to ``/api/timeline/*``
with the dashboard's login cookie and never sees it.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

import aiohttp

LOOPBACK = "127.0.0.1"


class DaemonError(Exception):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.body = body


def _base_from_record() -> str:
    from ..daemon import runtime_state
    doc = runtime_state.read_daemon_json() or {}
    port = int(doc["port"])
    host = str(doc.get("host") or "")
    # a wildcard bind answers on loopback; a specific host is where it listens
    if host in ("", "0.0.0.0", "::", "localhost"):
        host = LOOPBACK
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


class DaemonClient:
    def __init__(self, token: str, base: Optional[Callable[[], str]] = None) -> None:
        self.token = token
        self._base_fn = base or _base_from_record
        self.session: Optional[aiohttp.ClientSession] = None
        self.base = ""

    def _locate(self) -> None:
        self.base = self._base_fn()

    async def start(self) -> None:
        self._locate()
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=40),
            headers={"Authorization": f"Bearer {self.token}"},
        )

    async def close(self) -> None:
        if self.session:
            await self.session.close()
            self.session = None

    async def _call(self, method: str, path: str, *, params=None, body=None,
                    headers: Optional[dict] = None) -> Any:
        if self.session is None:
            await self.start()
        assert self.session is not None
        try:
            async with self.session.request(method, self.base + path, params=params,
                                            json=body, headers=headers) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else None
                except ValueError:
                    data = {"raw": text[:500]}
                if resp.status >= 400:
                    msg = (data or {}).get("error") if isinstance(data, dict) else None
                    raise DaemonError(resp.status, msg or text[:300], data)
                return data
        except aiohttp.ClientConnectionError as exc:
            try:
                self._locate()
            except Exception:  # noqa: BLE001 -- the record may be mid-rewrite
                pass
            raise DaemonError(0, f"daemon unreachable: {exc}") from exc

    async def get(self, path: str, **params) -> Any:
        return await self._call("GET", path, params={k: v for k, v in params.items()
                                                      if v is not None} or None)

    async def post(self, path: str, body: dict, *, headers: Optional[dict] = None) -> Any:
        return await self._call("POST", path, body=body, headers=headers)

    def acting_as(self, actor: str) -> "ActingClient":
        return ActingClient(self, actor)


class ActingClient:
    """The client for one command: its writes declare who asked.

    The daemon reads ``X-Claunch-Actor`` (``daemon/actors.py``); without it a
    Bearer write is recorded as a person's shell. A command sent from the
    timeline page is the dashboard's user, or whatever actor the request to
    ``/api/timeline/cmd`` itself declared, so that is what is passed on.
    """

    def __init__(self, client: DaemonClient, actor: str) -> None:
        self._client = client
        self.actor = actor

    async def get(self, path: str, **params) -> Any:
        return await self._client.get(path, **params)

    async def post(self, path: str, body: dict) -> Any:
        from ..daemon import actors
        return await self._client.post(path, body, headers={actors.HEADER: self.actor})
