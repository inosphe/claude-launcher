"""The demo's only door into the claunch daemon: its loopback HTTP API.

The daemon's address and Bearer token are read from the launcher home the
daemon itself writes (``<home>/daemon/daemon.json`` and ``<home>/daemon/token``).
The token stays in this process. Nothing here is served to a browser: the
browser talks to the demo server, never to the daemon (claunch-al7b9 D3).

The daemon has one all-powerful token (``daemon/api.py`` Bearer check); a
narrower token is claunch-al7b9.4. Until then the command allow-list in
``commands.py`` is the only restriction on what this process writes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import aiohttp


def launcher_home() -> Path:
    env = os.environ.get("CLAUDE_LAUNCHER_HOME")
    return Path(env) if env else Path.home() / ".claude-launcher"


class DaemonError(Exception):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.body = body


class DaemonClient:
    def __init__(self, home: Optional[Path] = None) -> None:
        self.home = home or launcher_home()
        self.session: Optional[aiohttp.ClientSession] = None
        self.base = ""
        self.token = ""

    def _locate(self) -> None:
        ddir = self.home / "daemon"
        info = json.loads((ddir / "daemon.json").read_text(encoding="utf-8"))
        port = int(info["port"])
        self.base = f"http://127.0.0.1:{port}"
        self.token = (ddir / "token").read_text(encoding="utf-8").strip()

    async def start(self) -> None:
        self._locate()
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=40),
            headers={"Authorization": f"Bearer {self.token}"},
        )

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    async def _call(self, method: str, path: str, *, params=None, body=None) -> Any:
        assert self.session is not None
        try:
            async with self.session.request(method, self.base + path, params=params,
                                            json=body) as resp:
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
            # The daemon restarts with a new port sometimes; re-read on failure.
            try:
                self._locate()
                self.session.headers["Authorization"] = f"Bearer {self.token}"
            except Exception:
                pass
            raise DaemonError(0, f"daemon unreachable: {exc}") from exc

    async def get(self, path: str, **params) -> Any:
        return await self._call("GET", path, params={k: v for k, v in params.items()
                                                      if v is not None} or None)

    async def post(self, path: str, body: dict) -> Any:
        return await self._call("POST", path, body=body)
