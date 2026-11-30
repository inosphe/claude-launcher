"""A terminal attachment that rides someone else's socket.

A browser counts a WebSocket against its per-server connection ceiling --
six in Firefox -- and the dashboard opened one per session it was looking
at. Visiting three sessions in a tab meant three, and the ceiling is shared
across every tab of the browser, so the count grew with use and the next
upgrade waited in the browser's own connection queue with nothing on this
side to see (claunch-gh4f).

:class:`ChannelSocket` makes that count a constant. It presents the small
part of :class:`aiohttp.web.WebSocketResponse` that a terminal attachment
actually uses -- ``send_str``, ``send_bytes``, ``close``, ``closed``,
``close_code``, ``exception`` and iteration over incoming messages -- and
writes each of them onto one shared socket, tagged with a channel id. The
attachment code does not know the difference, which is the point: the
terminal protocol has one implementation (``daemon/ws.py``) and this adds a
second carrier for it, not a second copy of it.

Framing, on the shared socket:

- Binary, both directions: a two-byte big-endian channel id, then the
  payload verbatim. PTY output is raw bytes and keystrokes are raw bytes;
  base64 would make both 4/3 the size and cost an encode on every chunk, so
  the id goes in front of the bytes instead of around them.
- Text: JSON objects carrying ``"ch": N``. Frames without ``ch`` belong to
  the shared socket itself (its reads, its pings) and never reach a channel.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import Any, Optional

from aiohttp import WSMsgType

from . import sendq

log = logging.getLogger(__name__)

#: Width of the binary channel header. Two bytes because a tab that visits
#: more than 255 sessions without a reload is ordinary and one that visits
#: 65535 is not.
HEADER = 2

# The two refusals a canvas tile tells apart (contract
# `claunch-canvas-view-mode-e6w1s` 2.2). A page shows a stopped tile for
# ``held`` (the session is asleep; a press wakes it) and an ended one for
# ``missing`` (nothing to attach to, no retry) — so these two reach the client
# as reasons, not as prose, and every other refusal keeps its own message.
HELD = "held"
MISSING = "missing"

#: How many channels one shared socket will carry. A tab holds one live
#: terminal and keeps a few parked, so this is generous; it exists so a
#: client cannot make the daemon hold an unbounded number of attachments on
#: a single connection.
MAX_CHANNELS = 16

#: Seconds an ``attach`` waits for a session the boot restore has not adopted
#: yet, and how often it asks again. The daemon binds its port before it brings
#: the fleet back (claunch-9akgh), so a canvas that reconnects right after a
#: restart names sessions the manager does not hold yet; answering ``missing``
#: at once drew an ended tile for a live session (claunch-5qb5u). The MCP
#: endpoint waits the same window out (``mcp_endpoint.RESTORE_WAIT_SECONDS``)
#: instead of answering its 403, and ``manager.restoring`` is true from before
#: the port is bound. Outside that window an unknown name is a fact and is
#: answered at once.
RESTORE_ATTACH_WAIT = 120.0
RESTORE_ATTACH_POLL = 0.2


def pack(ch: int, payload: bytes) -> bytes:
    """One binary frame for the shared socket."""
    return ch.to_bytes(HEADER, "big") + payload


def unpack(data: bytes) -> tuple[Optional[int], bytes]:
    """Channel id and payload, or ``(None, b"")`` for a frame too short to
    carry a header. A truncated frame is dropped rather than guessed at --
    the alternative is writing someone else's keystrokes into a PTY."""
    if len(data) < HEADER:
        return None, b""
    return int.from_bytes(data[:HEADER], "big"), bytes(data[HEADER:])


class _Msg:
    """What ``async for msg in sock`` yields, shaped like aiohttp's."""

    __slots__ = ("type", "data")

    def __init__(self, type_: WSMsgType, data: Any) -> None:
        self.type = type_
        self.data = data


class ChannelSocket:
    """One channel of a shared socket, in the shape of a WebSocketResponse.

    Only the surface ``daemon/ws.py`` uses is implemented. Anything else is
    absent on purpose: a missing attribute is a loud failure at the moment
    the attachment reaches for something this carrier cannot give, which is
    cheaper to find than a silently wrong answer.
    """

    def __init__(self, parent, ch: int) -> None:
        self._parent = parent
        self._ch = ch
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._closed = False
        self._close_code: Optional[int] = None
        self._exception: Optional[BaseException] = None

    # -- what the attachment writes ---------------------------------------

    async def send_str(self, data: str) -> None:
        if self._closed:
            return
        try:
            frame = json.loads(data)
        except (ValueError, TypeError):
            # The attachment only ever sends JSON objects; anything else is
            # a bug there, and forwarding it untagged would deliver it to
            # the page as a control-socket frame.
            return
        if not isinstance(frame, dict):
            return
        frame["ch"] = self._ch
        await self._parent.send_str(json.dumps(frame))

    async def send_bytes(self, data: bytes) -> None:
        if self._closed:
            return
        await self._parent.send_bytes(pack(self._ch, data))

    async def close(self, *, code: int = 1000, message: bytes = b"") -> None:
        """End this channel without touching the socket under it.

        The shared socket outlives every channel on it -- that is the whole
        arrangement -- so a channel's close is a frame to the client and an
        end to this side's loops, never a close of the carrier.
        """
        if self._closed:
            return
        self._closed = True
        self._close_code = code
        await self._parent.channel_ended(self._ch, code)
        # Wake a receive loop that is waiting on an empty inbox.
        self._inbox.put_nowait(_Msg(WSMsgType.CLOSE, None))

    # -- what the attachment reads ----------------------------------------

    @property
    def ch(self) -> int:
        return self._ch

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def close_code(self) -> Optional[int]:
        return self._close_code

    def exception(self) -> Optional[BaseException]:
        return self._exception

    def __aiter__(self) -> "ChannelSocket":
        return self

    async def __anext__(self) -> _Msg:
        msg = await self._inbox.get()
        if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
            raise StopAsyncIteration
        return msg

    # -- what the carrier delivers ----------------------------------------

    def deliver_text(self, frame: dict) -> None:
        self._inbox.put_nowait(_Msg(WSMsgType.TEXT, json.dumps(frame)))

    def deliver_bytes(self, payload: bytes) -> None:
        self._inbox.put_nowait(_Msg(WSMsgType.BINARY, payload))

    def carrier_gone(self, exc: Optional[BaseException] = None) -> None:
        """The shared socket ended, so every channel on it ended with it."""
        self._closed = True
        self._close_code = 1006
        self._exception = exc
        self._inbox.put_nowait(_Msg(WSMsgType.CLOSE, None))


class Carrier:
    """The shared socket, and the channels riding it.

    One of these lives for as long as the page's control socket does. It
    owns the real :class:`~aiohttp.web.WebSocketResponse`, hands each
    attachment a :class:`ChannelSocket` in its place, and is the only writer
    to the socket, so two terminals producing output at once cannot
    interleave a frame.
    """

    def __init__(self, ws, app, request) -> None:
        self._ws = ws
        self._app = app
        self._request = request
        self._channels: dict[int, ChannelSocket] = {}
        self._tasks: dict[int, asyncio.Task] = {}
        #: Attaches waiting on a session the boot restore has not adopted yet,
        #: by channel (claunch-5qb5u). A new attach on the channel, a detach or
        #: the socket ending cancels the wait; the attach that is served puts
        #: the channel in ``_channels``.
        self._waiting: dict[int, asyncio.Task] = {}
        self._urgent: deque = deque()
        self._bulk: deque = deque()
        self._wake = asyncio.Event()
        self._unacked: dict = {}  # (read id, seq) -> characters
        self._in_window = 0
        self._writer: Optional[asyncio.Task] = None
        self._unwaited = 0
        self._gone = False

    @property
    def channels(self) -> dict:
        """The attachments on this socket, by channel id."""
        return self._channels

    # -- the one writer ----------------------------------------------------
    #
    # Every frame leaves through one task. What waits for it sits in two
    # lanes, and the order between the lanes is what the page feels:
    #
    # - the urgent lane: terminal output, pongs, attach/detach bookkeeping --
    #   everything but read answers. In arrival order, as before; a
    #   terminal's pump awaits its send and must go on waiting, because that
    #   wait is the whole of the backpressure between a fast PTY and a page
    #   slow to read it.
    # - the bulk lane: read answers (send_bulk). A rail listing all sessions
    #   is 1.2MB and the Beads queues 1.4MB; written in arrival order, a pong
    #   or a keystroke's echo queued behind one waited for all of it to
    #   reach the page -- through the relay tunnel, seconds (claunch-iss86).
    #   A bulk frame goes only when the urgent lane is empty.
    #
    # A frame handed to the socket goes out behind whatever the transport
    # already buffered, so bulk also waits while the transport holds more than
    # sendq.LOW_WATER. On a direct connection that is enough. Through the
    # relay, the transport is a loopback socket that never fills; the queue
    # builds up at the far end of the tunnel instead. So a page that says it
    # can take a read in parts (``"parts": true`` on the read) gets it in
    # parts of PART_CHARS, acknowledges each (``read_ack``), and no more than
    # BULK_WINDOW characters of parts are unacknowledged at once: that is the
    # most a pong can find ahead of it, wherever the queue is.
    #
    # The receive loop must never wait on any of this: it is the lane every
    # terminal's keystrokes arrive in (see tests/test_control_write_offloop.py).

    #: Frames asked for without waiting that may be outstanding at once.
    #: They are small bookkeeping frames (pong, attached, detached), so this
    #: is generous; it exists so a socket that has stopped draining cannot
    #: make the daemon hold an unbounded queue for it.
    UNWAITED_MAX = 64

    #: Characters of one read answer per part, for a page that takes parts.
    PART_CHARS = 32 * 1024

    #: Characters of parts that may be unacknowledged at once. A pong queued
    #: behind them waits for at most this much to cross the slowest hop; a
    #: read crosses it at BULK_WINDOW per round trip, which over a 700ms
    #: tunnel is a 1.2MB rail in about three seconds.
    BULK_WINDOW = 256 * 1024

    async def send_str(self, data: str) -> None:
        await self._put(("str", data), wait=True)

    async def send_bytes(self, data: bytes) -> None:
        await self._put(("bytes", data), wait=True)

    async def send_soon(self, data) -> None:
        """Queue a frame and return, without waiting for the socket.

        For the receive loop and anything else that must keep reading. The
        frame keeps its place in the urgent lane, so ordering against an
        awaited send is the order they were asked in. ``data`` may be a
        function returning the text, called as the frame is written: for a
        frame that reports how long it waited (the pong).
        """
        await self._put(("str", data), wait=False)

    async def send_bulk(self, frame: dict | str, *, parts: bool = False, key: Any = None) -> None:
        """Queue a read answer in the bulk lane and wait until it is written.

        ``frame`` is the answer, or its JSON text when the caller already has
        it (a control read, built around the routes' own text). ``parts``
        splits that text into ``read_part`` frames the page puts back
        together, each held to the window above; ``key`` is the read's id,
        which every part carries.
        """
        text = frame if isinstance(frame, str) else json.dumps(frame)
        if not parts or len(text) <= self.PART_CHARS:
            await self._put(("str", text), wait=True, bulk=True)
            return
        pieces = [text[i:i + self.PART_CHARS] for i in range(0, len(text), self.PART_CHARS)]
        last = len(pieces) - 1
        for seq, piece in enumerate(pieces):
            part = json.dumps({"type": "read_part", "id": key, "seq": seq,
                               "more": seq < last, "data": piece})
            await self._put(("part", part, (key, seq), len(piece)), wait=True, bulk=True)

    def ack(self, frame: dict) -> None:
        """The page has the part ``(id, seq)``: its characters leave the
        window, and the writer may send the next."""
        size = self._unacked.pop((frame.get("id"), frame.get("seq")), None)
        if size is not None:
            self._in_window -= size
            self._wake.set()

    async def _put(self, payload: tuple, *, wait: bool, bulk: bool = False) -> None:
        if self._gone or self._ws.closed:
            return
        if not wait and self._unwaited >= self.UNWAITED_MAX:
            log.warning("control socket is not draining; dropped a %s frame",
                        payload[0])
            return
        if self._writer is None or self._writer.done():
            self._writer = asyncio.ensure_future(self._pump())
        done = asyncio.get_running_loop().create_future() if wait else None
        if done is None:
            self._unwaited += 1
        (self._bulk if bulk else self._urgent).append((payload, done))
        self._wake.set()
        if done is not None:
            await done

    def _bulk_may_go(self) -> bool:
        if not self._bulk:
            return False
        head = self._bulk[0][0]
        return head[0] != "part" or self._in_window < self.BULK_WINDOW

    async def _pump(self) -> None:
        """Write queued frames, one at a time, for as long as the socket is
        open. A frame that fails is reported to whoever waited for it; the
        socket's own end is handled by the loop that owns it."""
        while True:
            if not self._urgent and self._bulk_may_go():
                if not await sendq.below_low_water(self._ws, lambda: bool(self._urgent)):
                    continue
            if self._urgent:
                payload, done = self._urgent.popleft()
            elif self._bulk_may_go():
                payload, done = self._bulk.popleft()
            else:
                self._wake.clear()
                await self._wake.wait()
                continue
            if done is None:
                self._unwaited -= 1
            kind, data = payload[0], payload[1]
            try:
                if self._gone or self._ws.closed:
                    raise ConnectionResetError("the shared socket is gone")
                if kind == "bytes":
                    await self._ws.send_bytes(data)
                else:
                    if callable(data):
                        data = data()
                    if kind == "part":
                        self._unacked[payload[2]] = payload[3]
                        self._in_window += payload[3]
                    await self._ws.send_str(data)
            except asyncio.CancelledError:
                if done is not None and not done.done():
                    done.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 -- one frame, not the socket
                if done is not None and not done.done():
                    done.set_exception(exc)
                else:
                    log.debug("control socket write failed", exc_info=True)
            else:
                if done is not None and not done.done():
                    done.set_result(None)

    # -- incoming ----------------------------------------------------------

    def deliver_binary(self, data: bytes) -> None:
        """A binary frame from the client: keystrokes and resizes, tagged."""
        ch, payload = unpack(data)
        chan = self._channels.get(ch) if ch is not None else None
        if chan is not None:
            chan.deliver_bytes(payload)

    async def deliver_text(self, frame: dict) -> bool:
        """Route one text frame. ``True`` when it belonged to a channel or
        was channel bookkeeping, so the control socket's own handling of
        reads and pings runs only on frames that are its own."""
        kind = frame.get("type")
        if kind == "attach":
            await self.attach(frame)
            return True
        if kind == "detach":
            await self.detach(frame.get("ch"))
            return True
        ch = frame.get("ch")
        if not isinstance(ch, int):
            return False
        chan = self._channels.get(ch)
        if chan is not None:
            chan.deliver_text(frame)
        return True

    # -- channel lifecycle -------------------------------------------------

    def _restoring(self) -> bool:
        """Whether a boot restore is still to come, or is still adopting."""
        return bool(getattr(self._app["manager"], "restoring", False))

    async def _await_restored(self, name: str):
        """The session ``name`` once a boot restore adopts it, or ``None``.

        Only while the manager says a restore is pending or running: outside
        that window a name it does not know is a fact, and waiting would only
        delay the tile's answer (claunch-5qb5u).
        """
        if not self._restoring():
            return None
        manager = self._app["manager"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RESTORE_ATTACH_WAIT
        while loop.time() < deadline:
            await asyncio.sleep(RESTORE_ATTACH_POLL)
            try:
                return manager.get(name)
            except Exception:  # noqa: BLE001 -- still not adopted
                if not self._restoring():
                    return None
        return None

    def _cancel_waiting(self, ch) -> None:
        """Drop the attach this channel may have waiting on the restore."""
        task = self._waiting.pop(ch, None) if isinstance(ch, int) else None
        if task is not None and not task.done():
            task.cancel()

    async def _attach_after_restore(self, frame: dict, name: str, exc: Exception) -> None:
        """Finish an attach whose session the boot restore had not adopted yet.

        A task of its own, not an ``await`` in the receive loop: that loop is
        the lane every terminal's keystrokes arrive in, and one tile whose
        session is still coming back must not hold the other tiles' attaches
        (or any typing) for the whole window (claunch-5qb5u).
        """
        ch = frame["ch"]
        try:
            session = await self._await_restored(name)
            if session is None:
                # A name the daemon does not know is its own reason on the canvas
                # (contract `claunch-canvas-view-mode-e6w1s` 2.2 「없는 세션」): the
                # tile draws an ended window and does not retry, so it must not
                # have to parse the sentence to tell this apart from any other
                # refusal.
                await self._fail(ch, MISSING)
                log.info("channel %s attach for unknown session %r: %s", ch, name, exc)
                return
            # No longer a wait: from here the attach owns the channel, and a
            # detach reaches it through the channel it puts in ``_channels``
            # rather than by cancelling this task halfway.
            self._waiting.pop(ch, None)
            await self._attach_with(frame, name, session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- one channel's wait ends one channel
            log.exception("channel %d attach wait for %r failed", ch, name)
        finally:
            if self._waiting.get(ch) is asyncio.current_task():
                self._waiting.pop(ch, None)

    async def attach(self, frame: dict) -> None:
        ch = frame.get("ch")
        name = frame.get("session")
        if not isinstance(ch, int) or ch < 0 or ch >= 1 << (HEADER * 8):
            await self._fail(ch, "bad channel id")
            return
        # A second attach on the same channel replaces the wait the first one
        # may have started; two waiters would both attach the channel.
        self._cancel_waiting(ch)
        if ch in self._channels:
            await self._fail(ch, "channel in use")
            return
        if len(self._channels) >= MAX_CHANNELS:
            await self._fail(ch, f"at most {MAX_CHANNELS} channels per socket")
            return
        if not isinstance(name, str) or not name:
            await self._fail(ch, "attach needs a session name")
            return
        try:
            session = self._app["manager"].get(name)
        except Exception as exc:  # noqa: BLE001 -- the client named it, so tell it
            if self._restoring():
                # A session the boot restore has not adopted yet is not a
                # fact -- it is a session still coming back (claunch-5qb5u).
                # Wait that window out before calling it missing.
                self._waiting[ch] = asyncio.create_task(
                    self._attach_after_restore(frame, name, exc),
                    name=f"attach-wait-{ch}-{name}",
                )
                return
            # A name the daemon does not know is its own reason on the canvas
            # (contract `claunch-canvas-view-mode-e6w1s` 2.2 「없는 세션」): the
            # tile draws an ended window and does not retry, so it must not
            # have to parse the sentence to tell this apart from any other
            # refusal.
            await self._fail(ch, MISSING)
            log.info("channel %s attach for unknown session %r: %s", ch, name, exc)
            return
        await self._attach_with(frame, name, session)

    async def _attach_with(self, frame: dict, name: str, session) -> None:
        """The rest of an attach, once the session is in hand -- at once, or
        after the restore the attach waited on adopted it."""
        ch = frame["ch"]
        # Checked again: what the quick path measured was the socket before a
        # wait, and the channels it counted may have moved since.
        if ch in self._channels:
            await self._fail(ch, "channel in use")
            return
        if len(self._channels) >= MAX_CHANNELS:
            await self._fail(ch, f"at most {MAX_CHANNELS} channels per socket")
            return
        from . import ws as ws_mod  # local: ws.py knows nothing of this file

        # A held session wakes when somebody comes to look (claunch-5l35i).
        # A canvas tile passes `wake: false` on every automatic attach (restore,
        # preset switch, budget resume) so that opening a canvas does not
        # resurrect every held session in it; a press on the tile is what asks
        # for the wake (contract 2.2 「hold 세션」, 2.4 「hold 타일 누름」).
        wake = bool(frame.get("wake", True))
        if getattr(session, "held_at", None) and getattr(session, "exited", False) and not wake:
            await self._fail(ch, HELD)
            return
        if wake:
            session = await ws_mod.wake_for_viewer(self._app["manager"], session)
        chan = ChannelSocket(self, ch)
        self._channels[ch] = chan
        await self.send_soon(
            json.dumps({"type": "attached", "ch": ch, "session": name})
        )
        self._tasks[ch] = asyncio.create_task(
            self._serve(
                chan, session,
                bool(frame.get("scrollback")), bool(frame.get("overlay")),
                bool(frame.get("steal")),
                # Absent means "the behaviour every caller had before the
                # canvas": focused, and a visit. Only a canvas tile says
                # otherwise, and only for the tiles the reader is not on.
                focused=bool(frame.get("focused", True)),
                visit=bool(frame.get("visit", True)),
            ),
            name=f"channel-{ch}-{name}",
        )

    async def _serve(
        self, chan: ChannelSocket, session, scrollback: bool, overlay: bool,
        steal: bool = False, *, focused: bool = True, visit: bool = True,
    ) -> None:
        from . import ws as ws_mod  # local: ws.py knows nothing of this file

        try:
            await ws_mod.attach_terminal(
                chan, session, self._app,
                want_scrollback=scrollback,
                overlay=overlay,
                steal=steal,
                focused=focused,
                visit=visit,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- one channel's fault ends one channel
            log.exception("channel %d (%s) failed", chan.ch, session.sdef.name)
        finally:
            await chan.close(code=1000)

    async def detach(self, ch) -> None:
        self._cancel_waiting(ch)
        chan = self._channels.get(ch) if isinstance(ch, int) else None
        if chan is None:
            return
        await chan.close(code=1000)

    async def channel_ended(self, ch: int, code: int) -> None:
        """Called by a :class:`ChannelSocket` as it closes: drop it and say
        so, leaving the socket under it open for every other channel."""
        self._channels.pop(ch, None)
        task = self._tasks.pop(ch, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        await self.send_soon(
            json.dumps({"type": "detached", "ch": ch, "code": code})
        )

    async def _fail(self, ch, error: str) -> None:
        # Said out loud as well as sent: a page whose attach is refused
        # shows a terminal that never fills, and nothing on this side
        # recorded why (s586, 2026-09-20).
        log.info("channel %s refused: %s", ch, error)
        await self.send_soon(
            json.dumps({"type": "attach_error", "ch": ch, "error": error})
        )

    async def shutdown(self, exc: Optional[BaseException] = None) -> None:
        """The shared socket ended. Every attachment on it ends with it."""
        self._gone = True
        for task in list(self._waiting.values()):
            task.cancel()
        self._waiting.clear()
        for chan in list(self._channels.values()):
            chan.carrier_gone(exc)
        self._channels.clear()
        tasks = list(self._tasks.values())
        self._tasks.clear()
        writer, self._writer = self._writer, None
        if writer is not None:
            tasks.append(writer)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        # Whoever was waiting on a frame that will now never be written is
        # told so, rather than left awaiting a future nothing will finish.
        pending = list(self._urgent) + list(self._bulk)
        self._urgent.clear()
        self._bulk.clear()
        for _, done in pending:
            if done is not None and not done.done():
                done.set_exception(ConnectionResetError("the shared socket is gone"))
        self._unwaited = 0
