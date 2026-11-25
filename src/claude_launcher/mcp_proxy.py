"""The stdio server's forwarding half (claunch-2tt2r.1, stage 2).

``claunch mcp`` still runs every tool itself, except the ones in
:data:`mcp_forward.FORWARD`. Those it sends to the daemon
(``daemon/mcp_endpoint.py``) with this session's name, token, working
directory and environment snapshot, and it answers the host with the
daemon's response. A forwarded call falls back to local execution whenever
the daemon did not run it:

* the session has no token (``CLAUNCH_MCP_TOKEN``, set by a daemon that
  supports forwarding), or ``CLAUNCH_MCP_LOCAL=1``;
* the daemon cannot be reached before the request is sent;
* the daemon refuses the envelope -- 403 token, 409 protocol / instance,
  400 not-forwarded, 404 (a daemon older than the route), 503 busy.

Once the request has been sent and the connection drops before the answer,
the daemon may already have run the call. Then only a tool in
:data:`mcp_forward.RETRY_ON_DISCONNECT` is sent once more. Any other tool ends
with :data:`mcp_forward.LOST_MESSAGE` and is not run again here: a second
``send`` would deliver the message twice (REVIEW INPUT 4 (b)).
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
import uuid
from typing import Callable, Optional, Tuple

from claude_launcher import mcp_forward, request_context

#: Seconds a forwarded call may take before the proxy stops waiting. The
#: forwarded tools are short reads and one send.
CALL_TIMEOUT = 120.0
#: Seconds for the small requests (snapshot upload, heartbeat, cancel, close).
SMALL_TIMEOUT = 10.0
#: Answers of the daemon that mean "not run, run it here".
LOCAL_CODES = frozenset({"token", "protocol", "instance", "not-forwarded", "busy"})


class NotSent(Exception):
    """The request never reached the daemon (nothing listening, no daemon)."""


class Lost(Exception):
    """The request was sent; the answer did not come back."""


Transport = Callable[[str, dict, float], Tuple[int, dict]]


def _http_transport() -> Optional[Transport]:
    """POST to the running daemon, or None when no daemon is up."""
    from claude_launcher import daemon_client

    client = daemon_client.connect()
    if client is None:
        return None
    base, token = client.base_url, client.token

    def post(path: str, body: dict, timeout: float) -> Tuple[int, dict]:
        req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"),
                                     method="POST")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            return exc.code, payload if isinstance(payload, dict) else {}
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (ConnectionRefusedError, FileNotFoundError, socket.gaierror)):
                raise NotSent(str(reason)) from exc
            raise Lost(str(reason)) from exc
        except (http.client.HTTPException, ConnectionError, socket.timeout, TimeoutError) as exc:
            raise Lost(str(exc)) from exc

    return post


class Proxy:
    """Forwarding for one stdio server process (one MCP connection)."""

    def __init__(self, transport: Optional[Callable[[], Optional[Transport]]] = None,
                 heartbeat: bool = True) -> None:
        self._make_transport = transport or _http_transport
        self._transport: Optional[Transport] = None
        self._heartbeat = heartbeat
        self.connection_id = "mcpc-" + uuid.uuid4().hex[:16]
        self._lock = threading.Lock()
        self._env_id = ""
        self._env_hash = ""
        self._beating = False
        self._stop = threading.Event()
        self._said: set = set()

    # ------------------------------------------------------------ identity
    @staticmethod
    def _session() -> str:
        return request_context.session()

    @staticmethod
    def _token() -> str:
        return (request_context.getenv(mcp_forward.TOKEN_ENV) or "").strip()

    def enabled(self) -> bool:
        if (request_context.getenv(mcp_forward.LOCAL_ENV) or "").strip() in ("1", "true", "yes"):
            return False
        return bool(self._session() and self._token())

    def _base(self) -> dict:
        return {"protocol": mcp_forward.PROTOCOL, "session": self._session(),
                "token": self._token(), "connection_id": self.connection_id}

    def _note(self, key: str, text: str) -> None:
        """One stderr line per reason per process: the host keeps stderr nowhere
        useful, but a person running ``claunch mcp`` by hand sees it."""
        if key not in self._said:
            self._said.add(key)
            print(f"claunch mcp: {text}", file=sys.stderr)

    # ------------------------------------------------------------ transport
    def _post(self, path: str, body: dict, timeout: float) -> Tuple[int, dict]:
        with self._lock:
            if self._transport is None:
                self._transport = self._make_transport()
            transport = self._transport
        if transport is None:
            raise NotSent("no daemon")
        try:
            return transport(path, body, timeout)
        except NotSent:
            with self._lock:
                self._transport = None  # the daemon may come back elsewhere
            raise

    def _upload_env(self) -> bool:
        env = mcp_forward.plain_env(request_context.environ())
        digest = mcp_forward.env_hash(env)
        if digest == self._env_hash and self._env_id:
            return True
        status, payload = self._post("/api/mcp/env", {**self._base(), "env": env}, SMALL_TIMEOUT)
        if status != 200 or not payload.get("env_id"):
            self._note(f"env-{status}", f"daemon refused the environment snapshot "
                                        f"({status} {payload.get('code', '')}); tools run locally")
            return False
        self._env_id, self._env_hash = str(payload["env_id"]), digest
        return True

    def _start_heartbeat(self) -> None:
        if not self._heartbeat or self._beating:
            return
        self._beating = True

        def beat() -> None:
            while not self._stop.wait(mcp_forward.HEARTBEAT_INTERVAL):
                try:
                    self._post("/api/mcp/beat", self._base(), SMALL_TIMEOUT)
                except (NotSent, Lost):
                    pass

        threading.Thread(target=beat, name="mcp-heartbeat", daemon=True).start()

    # ------------------------------------------------------------ calls
    def forward(self, msg: dict) -> Optional[dict]:
        """The daemon's response to ``msg``, or None to run it locally."""
        tool = str((msg.get("params") or {}).get("name") or "")
        if tool not in mcp_forward.FORWARD or not self.enabled():
            return None
        try:
            if not self._upload_env():
                return None
            self._post("/api/mcp/beat", self._base(), SMALL_TIMEOUT)
        except (NotSent, Lost):
            return None
        self._start_heartbeat()
        body = {**self._base(), "env_id": self._env_id, "cwd": request_context.cwd(),
                "call_id": str(msg.get("id")), "msg": msg}
        for attempt in (1, 2):
            try:
                status, payload = self._post("/api/mcp/call", body, CALL_TIMEOUT)
            except NotSent:
                return None
            except Lost:
                if attempt == 1 and tool in mcp_forward.RETRY_ON_DISCONNECT:
                    continue
                return _lost(msg)
            if status == 200:
                return payload
            code = str(payload.get("code") or "")
            if status == 409 and code == "env" and attempt == 1:
                # The daemon restarted and lost the snapshot; nothing ran.
                self._env_id = self._env_hash = ""
                try:
                    if not self._upload_env():
                        return None
                except (NotSent, Lost):
                    return None
                body["env_id"] = self._env_id
                continue
            if code in LOCAL_CODES or status == 404:
                self._note(f"local-{code or status}",
                           f"daemon did not run {tool} ({status} {code}); running it locally")
                return None
            # A 5xx after the call was accepted: it may have run.
            if tool in mcp_forward.RETRY_ON_DISCONNECT and attempt == 1:
                continue
            return _lost(msg)
        return _lost(msg)

    def cancel(self, request_id: object) -> None:
        """Pass a host's ``notifications/cancelled`` on to the daemon."""
        if not self._beating:
            return
        try:
            self._post("/api/mcp/cancel", {**self._base(), "call_id": str(request_id)},
                       SMALL_TIMEOUT)
        except (NotSent, Lost):
            pass

    def close(self) -> None:
        self._stop.set()
        if not self._beating:
            return
        try:
            self._post("/api/mcp/close", self._base(), SMALL_TIMEOUT)
        except (NotSent, Lost):
            pass


def _lost(msg: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg.get("id"),
            "result": {"content": [{"type": "text", "text": f"error: {mcp_forward.LOST_MESSAGE}"}],
                       "isError": True}}
