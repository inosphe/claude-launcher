"""Drive a ``dsh-acp`` session over Agent Client Protocol stdio JSON-RPC.

The ``dsh-acp`` harness runs ``dsh --profile acp``.  Unlike the TUI harnesses
that claunch runs behind a pseudo terminal, ACP is a newline-delimited JSON-RPC
conversation on the child's stdin/stdout: one long-lived process per session,
with ``initialize`` -> ``session/new`` (or ``session/resume``) and then
``session/prompt`` turns.  Server notifications (``session/update``) are
rendered into the session's transcript and screen as readable text so the
existing session API, log and reader see the conversation.

Supported here: session create/resume/close, prompts and cancellation, model
and reasoning-effort selection through ``session/set_config_option``, MCP
servers on ``session/new``, and one-shot permission requests.

Not supported by the ACP surface (and deliberately not emulated): session
fork, ``session/load``, transcript replay, slash commands, plans/terminals and
raw interactive terminal typing.  Native ``session/request_permission`` asks
are answered ``cancelled`` unless a caller supplies an allow policy; a
profile's full-access preset (a later work item) decides whether tools ever
need an ask in the first place.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import shutil
import sys
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional

from .. import dsh_provider, provider_spec
from .harness import SessionDef
from .session import (
    STATUS_BUSY,
    STATUS_EXITED,
    STATUS_IDLE,
    STATUS_STARTING,
    Session,
)

log = logging.getLogger("claunch.daemon.dsh_acp")

PROTOCOL_VERSION = 1
_CLIENT_NAME = "claunch"


class AcpError(Exception):
    """A failed ACP request, a closed connection, or a protocol error."""


def _command_argv(argv) -> list[str]:
    """Resolve argv[0], wrapping Windows .cmd/.bat shims through cmd.exe."""
    argv = [str(part) for part in argv]
    if not argv:
        raise AcpError("empty ACP command")
    exe = shutil.which(argv[0]) or argv[0]
    if sys.platform == "win32" and exe.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", exe, *argv[1:]]
    return [exe, *argv[1:]]


def acp_mcp_servers(env: dict) -> list[dict]:
    """The ``mcpServers`` entries for ``session/new``/``session/resume``.

    The claunch stdio bridge is handed the same allow-listed session variables
    the other harnesses receive (``install.MCP_SESSION_ENV``); the server runs
    through the same ``install.mcp_server_def`` command.
    """
    from .. import install

    server = install.mcp_server_def()
    variables = []
    for name in install.MCP_SESSION_ENV:
        value = env.get(name)
        if value is not None:
            variables.append({"name": name, "value": str(value)})
    return [
        {
            "name": install.MCP_NAME,
            "command": str(server["command"]),
            "args": [str(a) for a in server.get("args", [])],
            "env": variables,
        }
    ]


def format_update(update: dict) -> str:
    """Render one ACP ``session/update`` payload as transcript text."""
    if not isinstance(update, dict):
        return ""
    kind = update.get("sessionUpdate")
    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        content = update.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            return str(content.get("text") or "")
        return ""
    if kind == "tool_call":
        title = update.get("title") or update.get("toolCallId") or "tool"
        return f"\n[tool] {title}\n"
    if kind == "tool_call_update":
        status = str(update.get("status") or "")
        pieces = []
        for item in update.get("content") or []:
            if isinstance(item, dict):
                inner = item.get("content")
                if isinstance(inner, dict) and inner.get("type") == "text":
                    pieces.append(str(inner.get("text") or ""))
        body = "".join(pieces)
        if body:
            return f"\n[tool {status}] {body}\n"
        return f"\n[tool {status}]\n" if status else ""
    return ""


def _option_choices(option: Optional[dict]):
    """Yield ``(value, name)`` pairs from an ACP select config option.

    dsh-acp returns grouped options (``[{group, options: [...]}]``) while
    simple ACP agents return a flat list of ``{value, name}``; both shapes
    and a further nested ``options`` are walked here.
    """
    if not isinstance(option, dict):
        return
    stack = list(option.get("options") or [])
    while stack:
        item = stack.pop(0)
        if not isinstance(item, dict):
            continue
        if "value" in item:
            yield item.get("value"), item.get("name")
        nested = item.get("options")
        if isinstance(nested, list):
            stack.extend(nested)


def model_option_value(
    config_options: list[dict],
    model_id: str,
    *,
    provider: str = dsh_provider.ROUTE_PROVIDER,
) -> Optional[str]:
    """The ACP model option value selecting ``model_id`` on ``provider``.

    dsh-acp's option values are opaque JSON route pairs
    (``["provider","model"]``); a simpler ACP server may use the bare model
    id. Prefer the claunch route's pair, then any route naming the model,
    then a bare id match.
    """
    option = None
    for candidate in config_options or []:
        if isinstance(candidate, dict) and (
            candidate.get("id") == "model" or candidate.get("category") == "model"
        ):
            option = candidate
            break
    wanted = str(model_id or "").strip()
    if option is None or not wanted:
        return None
    fallback = None
    for value, _name in _option_choices(option):
        if not isinstance(value, str):
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        if isinstance(decoded, (list, tuple)) and len(decoded) == 2:
            chosen_provider, chosen_model = str(decoded[0]), str(decoded[1])
            if chosen_provider == provider and chosen_model == wanted:
                return value
            if fallback is None and chosen_model == wanted:
                fallback = value
        elif fallback is None and value == wanted:
            fallback = value
    return fallback


def effort_option_value(
    config_options: list[dict], wanted: str
) -> Optional[str]:
    """The ACP reasoning-effort option value for ``wanted`` (or ``None``)."""
    wanted = str(wanted or "").strip()
    if not wanted:
        return None
    option = None
    for candidate in config_options or []:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("id") in ("reasoning_effort", "effort") or (
            candidate.get("category") in ("thought_level", "effort")
        ):
            option = candidate
            break
    if option is None:
        return None
    for value, name in _option_choices(option):
        if str(value) == wanted:
            return str(value)
    return None


class AcpClient:
    """One ACP child process and its JSON-RPC connection."""

    def __init__(
        self,
        argv,
        env: dict,
        cwd: str,
        *,
        on_update: Optional[Callable[[dict], Any]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
        on_permission: Optional[Callable[[dict], Optional[dict]]] = None,
    ) -> None:
        self.argv = [str(a) for a in argv]
        self.env = dict(env)
        self.cwd = str(cwd)
        self.on_update = on_update
        self.on_exit = on_exit
        self.on_permission = on_permission
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self.session_id: Optional[str] = None
        self.config_options: list[dict] = []
        self.last_usage: Optional[dict] = None
        self.exit_code: Optional[int] = None
        self._closed = False

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *_command_argv(self.argv),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            env=self.env,
        )
        self._tasks = [
            asyncio.create_task(self._read_stdout(), name="dsh-acp-stdout"),
            asyncio.create_task(self._read_stderr(), name="dsh-acp-stderr"),
            asyncio.create_task(self._wait(), name="dsh-acp-wait"),
        ]

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                log.debug("dsh-acp stderr: %s", text)

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                log.debug("dsh-acp non-JSON stdout line: %s", text[:200])
                continue
            if isinstance(message, dict):
                await self._dispatch(message)

    async def _dispatch(self, message: dict) -> None:
        if "id" in message and ("result" in message or "error" in message) and "method" not in message:
            future = self._pending.pop(message.get("id"), None)
            if future is None or future.done():
                return
            if "error" in message:
                error = message.get("error") or {}
                future.set_exception(
                    AcpError(f"ACP error {error.get('code')}: {error.get('message')}")
                )
            else:
                future.set_result(message.get("result"))
            return
        method = str(message.get("method") or "")
        if not method:
            return
        if "id" in message:
            asyncio.create_task(self._answer_request(message))
            return
        if method == "session/update":
            params = message.get("params") or {}
            update = params.get("update") if isinstance(params, dict) else None
            if not isinstance(update, dict):
                return
            if update.get("sessionUpdate") == "config_option_update":
                self.config_options = list(update.get("configOptions") or [])
            elif update.get("sessionUpdate") == "usage_update":
                self.last_usage = update
            if self.on_update is not None:
                try:
                    result = self.on_update(update)
                    if inspect.isawaitable(result):
                        await result
                except Exception:  # noqa: BLE001 - an update renderer never breaks the stream
                    log.debug("dsh-acp update callback failed", exc_info=True)
            return
        log.debug("dsh-acp ignored notification %s", method)

    async def _answer_request(self, message: dict) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") or {}
        if method == "session/request_permission":
            outcome = None
            if self.on_permission is not None:
                try:
                    outcome = self.on_permission(params if isinstance(params, dict) else {})
                except Exception:  # noqa: BLE001 - a bad policy falls back to cancel
                    log.debug("dsh-acp permission policy failed", exc_info=True)
            if not isinstance(outcome, dict):
                outcome = {"outcome": "cancelled"}
            result = {"outcome": outcome}
        else:
            try:
                await self._write({
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": -32601, "message": f"method not found: {method}"},
                })
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            await self._write({
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": result,
            })
        except Exception:  # noqa: BLE001
            log.debug("dsh-acp permission reply failed", exc_info=True)

    async def _wait(self) -> None:
        assert self._proc is not None
        code = await self._proc.wait()
        self.exit_code = int(code)
        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(AcpError(f"dsh-acp exited with code {code}"))
        self._pending.clear()
        if self.on_exit is not None:
            try:
                self.on_exit(int(code))
            except Exception:  # noqa: BLE001
                log.debug("dsh-acp exit callback failed", exc_info=True)

    async def _write(self, message: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise AcpError("dsh-acp process is not running")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()

    async def _request(self, method: str, params: dict) -> Any:
        if self._closed:
            raise AcpError("dsh-acp connection is closed")
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            })
        except BaseException:
            self._pending.pop(request_id, None)
            raise
        return await future

    async def _notify(self, method: str, params: dict) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def initialize(self) -> dict:
        result = await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {},
                "clientInfo": {"name": _CLIENT_NAME, "version": "0"},
            },
        )
        return result if isinstance(result, dict) else {}

    async def new_session(self, cwd: str, mcp_servers: Optional[list[dict]] = None) -> dict:
        result = await self._request(
            "session/new",
            {"cwd": str(cwd), "mcpServers": list(mcp_servers or [])},
        )
        if isinstance(result, dict):
            self.session_id = str(result.get("sessionId") or "") or None
            self.config_options = list(result.get("configOptions") or [])
            return result
        raise AcpError("session/new returned a non-object result")

    async def resume_session(
        self, session_id: str, cwd: str, mcp_servers: Optional[list[dict]] = None
    ) -> dict:
        result = await self._request(
            "session/resume",
            {
                "sessionId": str(session_id),
                "cwd": str(cwd),
                "mcpServers": list(mcp_servers or []),
            },
        )
        if isinstance(result, dict):
            self.session_id = str(session_id)
            self.config_options = list(result.get("configOptions") or [])
            return result
        raise AcpError("session/resume returned a non-object result")

    async def close_session(self) -> None:
        if not self.session_id or self._closed:
            return
        try:
            await asyncio.wait_for(
                self._request("session/close", {"sessionId": self.session_id}),
                timeout=5.0,
            )
        except Exception:  # noqa: BLE001 - close is best effort
            log.debug("dsh-acp session/close failed", exc_info=True)

    async def prompt(self, text: str) -> dict:
        if not self.session_id:
            raise AcpError("no ACP session is active")
        result = await self._request(
            "session/prompt",
            {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": str(text)}],
            },
        )
        return result if isinstance(result, dict) else {"stopReason": result}

    async def cancel(self) -> None:
        if self.session_id and not self._closed:
            await self._notify("session/cancel", {"sessionId": self.session_id})

    async def set_config_option(self, config_id: str, value: Any) -> dict:
        if not self.session_id:
            raise AcpError("no ACP session is active")
        result = await self._request(
            "session/set_config_option",
            {
                "sessionId": self.session_id,
                "configId": str(config_id),
                "value": value,
            },
        )
        if isinstance(result, dict):
            if "configOptions" in result:
                self.config_options = list(result.get("configOptions") or [])
            return result
        return {}

    def config_option(self, config_id: str) -> Optional[dict]:
        for option in self.config_options:
            if isinstance(option, dict) and option.get("id") == config_id:
                return option
        return None

    def select_option(self, category: str) -> Optional[dict]:
        """Find a select config option by category (``model``/``thought_level``)
        or by its id."""
        aliases = {
            "model": ("model",),
            "effort": ("reasoning_effort", "thought_level", "effort"),
        }.get(category, (category,))
        for option in self.config_options:
            if not isinstance(option, dict):
                continue
            if option.get("category") in aliases or option.get("id") in aliases:
                return option
        return None

    async def select_model(self, value: str) -> dict:
        option = self.select_option("model")
        if option is None:
            raise AcpError("this ACP session offers no model config option")
        return await self.set_config_option(str(option["id"]), str(value))

    async def select_effort(self, value: str) -> dict:
        option = self.select_option("effort")
        if option is None:
            raise AcpError("this ACP session offers no reasoning-effort config option")
        return await self.set_config_option(str(option["id"]), str(value))

    def terminate(self, force: bool = False) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def aclose(self) -> None:
        if self.alive:
            await self.close_session()
        self.terminate()
        tasks = [t for t in self._tasks if not t.done()]
        if tasks:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self._closed = True


class _AcpHandle:
    """The small PTY-shaped handle Session uses for liveness and shutdown."""

    host_ended = False

    def __init__(self, client: AcpClient) -> None:
        self.client = client

    @property
    def pid(self) -> int:
        return int(self.client.pid or 0)

    def read(self) -> bytes:
        # Output is pumped by the AcpClient reader, not a PTY read thread.
        return b""

    def write(self, data: bytes) -> None:
        # Raw terminal typing is not part of the ACP surface.
        return None

    def resize(self, cols: int, rows: int) -> None:
        return None

    def terminate(self, force: bool = False) -> None:
        self.client.terminate(force=force)

    def reap(self) -> Optional[int]:
        return self.client.exit_code

    def exit_code(self) -> Optional[int]:
        return self.client.exit_code

    def isalive(self) -> bool:
        return self.client.alive

    def close(self) -> None:
        self.client.terminate(force=True)


class DshAcpSession(Session):
    """A claunch session whose child is ``dsh --profile acp``."""

    def __init__(self, sdef: SessionDef, **kwargs) -> None:
        super().__init__(sdef, **kwargs)
        self._acp: Optional[AcpClient] = None
        self._acp_ready = False
        self._acp_busy = False
        self._prompt_queue: Optional[asyncio.Queue] = None
        self._prompt_worker: Optional[asyncio.Task] = None
        self.last_stop_reason: Optional[str] = None
        self.last_acp_error: Optional[str] = None
        self.permission_requests: list[dict] = []
        # Full auto (claunch's sentinel in args) means dsh's overlay already
        # carries danger-full-access/never; any permission ask that still
        # reaches ACP is approved. Without it an ask is cancelled.
        self.permission_policy = (
            "allow" if dsh_provider.full_access(sdef.args) else "cancel"
        )
        self.selection_warnings: list[str] = []

    # -- launch ---------------------------------------------------------
    def start(self, argv: list[str], env: dict, cwd: str) -> None:
        self.argv = list(argv)
        self._started_mono = time.monotonic()
        if self._loop.is_running():
            self._start_task = self._loop.create_task(
                self.start_async(argv, env, cwd)
            )
            return
        self._loop.run_until_complete(self.start_async(argv, env, cwd))

    async def start_async(self, argv: list[str], env: dict, cwd: str) -> None:
        self.argv = list(argv)
        self._started_mono = time.monotonic()
        client = AcpClient(
            argv,
            env,
            cwd,
            on_update=self._on_acp_update,
            on_exit=self._on_acp_exit,
            on_permission=self._on_permission_request,
        )
        self._acp = client
        try:
            await client.start()
            await client.initialize()
            mcp_servers = acp_mcp_servers(env)
            conversation = getattr(self.sdef, "conversation_id", None)
            if conversation:
                await client.resume_session(str(conversation), cwd, mcp_servers)
            else:
                result = await client.new_session(cwd, mcp_servers)
                session_id = str(result.get("sessionId") or "")
                if session_id:
                    self.sdef = replace(self.sdef, conversation_id=session_id)
            await self._apply_selection(client)
        except BaseException:
            await client.aclose()
            self._acp = None
            raise
        self.pty = _AcpHandle(client)
        self.pid = client.pid
        self._input_ready = True
        self._acp_ready = True
        self._prompt_queue = asyncio.Queue()
        self._prompt_worker = self._loop.create_task(
            self._run_prompts(), name=f"dsh-acp-prompts-{self.sdef.name}"
        )
        self._sampler = self._loop.create_task(self._sample_loop())
        self._deliver_owed_ending()

    # -- ACP callbacks --------------------------------------------------
    def _on_acp_update(self, update: dict) -> None:
        text = format_update(update)
        if not text:
            return
        data = text.encode("utf-8")
        try:
            self._append_log(data)
        except Exception:  # noqa: BLE001
            pass
        if self._loop.is_running():
            self._on_output(data)

    def _on_permission_request(self, params: dict) -> dict:
        self.permission_requests.append(params)
        if self.permission_policy == "allow":
            options = params.get("options") if isinstance(params, dict) else None
            if isinstance(options, list):
                for option in options:
                    if isinstance(option, dict) and option.get("kind") == "allow_once":
                        return {
                            "outcome": "selected",
                            "optionId": option.get("optionId"),
                        }
        return {"outcome": "cancelled"}

    def _on_acp_exit(self, code: int) -> None:
        self.exit_code = int(code)
        if self._prompt_queue is not None:
            try:
                self._prompt_queue.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        if not self.exited and not self._detaching:
            self._on_eof()

    # -- status / input -------------------------------------------------
    def _compute_status(self, threshold: float) -> str:
        if self.exited:
            return STATUS_EXITED
        if not self._acp_ready:
            return STATUS_STARTING
        if self._acp_busy:
            return STATUS_BUSY
        return STATUS_IDLE

    async def deliver(
        self,
        text,
        *,
        force: bool = False,
        wait_for_draft: bool = False,
        before: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> bool:
        if self.exited or getattr(self, "held_at", None):
            return False
        body = text() if callable(text) else text
        if not body:
            return False
        if before is not None:
            await before()
        if self._prompt_queue is None:
            return False
        await self._prompt_queue.put(str(body))
        return True

    async def _run_prompts(self) -> None:
        try:
            while True:
                text = await self._prompt_queue.get()
                if text is None:
                    return
                if self.exited or self._acp is None:
                    return
                self._acp_busy = True
                self._last_output_mono = time.monotonic()
                try:
                    result = await self._acp.prompt(str(text))
                    self.last_stop_reason = str(
                        (result or {}).get("stopReason") or ""
                    ) or None
                    self.last_acp_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a failed turn leaves the session alive
                    self.last_acp_error = str(exc)
                    log.warning("dsh-acp prompt failed for %r: %s", self.sdef.name, exc)
                finally:
                    self._acp_busy = False
                    self._last_output_mono = time.monotonic()
        except asyncio.CancelledError:
            pass

    async def cancel_turn(self) -> None:
        if self._acp is not None and self._acp_busy:
            try:
                await self._acp.cancel()
            except Exception:  # noqa: BLE001
                log.debug("dsh-acp cancel failed", exc_info=True)

    async def _apply_selection(self, client: AcpClient) -> None:
        """Apply the session's model/effort after new or resume.

        The overlay already sets the launch default, but ACP exposes the
        session's model and reasoning_effort as config options and a resumed
        session may carry an older selection. Matching is by the provider
        table's role word: the role becomes the backend id and then the
        server's opaque option value. A missing option is recorded as a
        warning rather than failing the session startup.
        """
        role = str(getattr(self.sdef, "model", "") or "").strip()
        if role:
            model_id = (
                dsh_provider.model_for_role(self.sdef, role)
                if role in provider_spec.MODEL_ROLES
                else role
            )
            if model_id:
                value = model_option_value(client.config_options, model_id)
                if value is not None:
                    try:
                        await client.select_model(value)
                    except Exception as exc:  # noqa: BLE001
                        self.selection_warnings.append(
                            f"model {role!r}: {exc}"
                        )
                        log.warning(
                            "dsh-acp model selection failed for %r: %s",
                            self.sdef.name, exc,
                        )
                else:
                    self.selection_warnings.append(
                        f"model {role!r}: option {model_id!r} is not offered"
                    )
            else:
                self.selection_warnings.append(
                    f"model {role!r}: no backend id for this role"
                )
        effort = str(dsh_provider.effort_for_session(self.sdef) or "").strip()
        if effort:
            value = effort_option_value(client.config_options, effort)
            if value is not None:
                try:
                    await client.select_effort(value)
                except Exception as exc:  # noqa: BLE001
                    self.selection_warnings.append(
                        f"effort {effort!r}: {exc}"
                    )
                    log.warning(
                        "dsh-acp effort selection failed for %r: %s",
                        self.sdef.name, exc,
                    )
            else:
                self.selection_warnings.append(
                    f"effort {effort!r}: not offered"
                )

    async def select_model(self, value: str) -> dict:
        if self._acp is None:
            raise AcpError("dsh-acp session is not started")
        return await self._acp.select_model(value)

    async def select_effort(self, value: str) -> dict:
        if self._acp is None:
            raise AcpError("dsh-acp session is not started")
        return await self._acp.select_effort(value)

    async def set_config_option(self, config_id: str, value: Any) -> dict:
        if self._acp is None:
            raise AcpError("dsh-acp session is not started")
        return await self._acp.set_config_option(config_id, value)

    @property
    def config_options(self) -> list[dict]:
        return list(self._acp.config_options) if self._acp is not None else []

    async def _teardown_after_exit(self) -> None:
        if self._prompt_worker is not None and not self._prompt_worker.done():
            self._prompt_worker.cancel()
        if self._acp is not None:
            try:
                await self._acp.aclose()
            except Exception:  # noqa: BLE001
                log.debug("dsh-acp close failed", exc_info=True)
        await super()._teardown_after_exit()
