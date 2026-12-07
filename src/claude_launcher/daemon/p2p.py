"""The page's control socket over a WebRTC DataChannel (claunch-mhzt4).

Through the relay a page's every read and keystroke crosses the Cloudflare
edge twice: 454-761ms per round trip measured from the user's network, where
a DataChannel straight to this host answered in 11-13ms. This module is the
daemon's end of that DataChannel. It changes nothing about what the control
socket carries -- it gives the same socket a shorter road:

- **Signalling** rides the control socket the page already holds through the
  relay, as ``p2p_offer`` / ``p2p_ice`` / ``p2p_bye`` frames (see
  :func:`api.h_control_ws`). That socket is authenticated, so the answer --
  and the DTLS fingerprint inside it -- only ever reaches a page that could
  already read everything.
- **Transport**: each authenticated DataChannel is bridged to a loopback
  ``/api/control/ws`` of this daemon. Reads, read parts and their acks,
  pongs and terminal channels are served by the exact code that serves the
  relay socket; nothing is duplicated. The loopback socket is opened with
  the daemon token, which grants what the page's cookie grants -- the auth
  middleware accepts the two interchangeably -- and nothing more.
- **Auth** of the DataChannel itself: the answer carries a single-use nonce
  and the channel's first message must be it; anything else closes the
  peer. The DTLS fingerprint pins the peer to the browser that made the
  offer; the nonce pins the channel to a signalling exchange this daemon
  answered.
- **Candidates**: aiortc's own (host, STUN srflx), plus the ports
  :mod:`.p2p_nat` predicts for this NAT, appended to the answer.

aiortc is an optional extra (``claunch[p2p]``) and is imported only when an
offer arrives; without it :func:`available` is false, the page is never told
P2P exists, and the daemon runs exactly as before.

DataChannel framing: every message is binary, one header byte then at most
:data:`FRAGMENT` bytes. Bit 0 set = the control-socket frame is binary (else
UTF-8 text); bit 1 set = more fragments follow. Reliable ordered delivery
makes reassembly a concatenation.
"""

from __future__ import annotations

import asyncio
import collections
import hmac
import json
import logging
import secrets
import time
import warnings
from typing import Callable, Dict, List, Optional, Tuple

import aiohttp

from . import p2p_nat

log = logging.getLogger("claunch.daemon.p2p")

#: Largest payload in one DataChannel message. Browsers and aiortc agree on
#: 16 KiB without negotiating anything larger.
FRAGMENT = 16 * 1024
FLAG_BINARY = 0x01
FLAG_MORE = 0x02
#: Stop reading the loopback socket while this much is queued in the
#: DataChannel; resume when it drains below LOW_WATER. The loopback socket's
#: own TCP buffer then fills and the Carrier's bulk lane waits, which is the
#: same backpressure the relay path has. Nothing is dropped.
HIGH_WATER = 1024 * 1024
LOW_WATER = 256 * 1024
#: A peer whose DataChannel has not presented its nonce by then is closed.
AUTH_TIMEOUT = 30.0
MAX_PEERS = 16
CLOSE_TIMEOUT = 5.0
#: How many finished attempts :meth:`Hub.status` keeps.
RECENT_ATTEMPTS = 20
#: A browser's reason in its ``p2p_bye`` is logged up to this many characters.
REASON_MAX = 200
#: What the bridge sends the loopback socket so its pongs say ``via: p2p``.
VIA_HEADER = "X-Claunch-Via"

_AIORTC: Optional[bool] = None


def available() -> bool:
    """Whether aiortc can be imported here (checked once)."""
    global _AIORTC
    if _AIORTC is None:
        try:
            import aiortc  # noqa: F401
            _AIORTC = True
        except Exception:  # noqa: BLE001 -- any import failure means "not here"
            _AIORTC = False
    return _AIORTC


def fit_checksum() -> Optional[Tuple[int, str]]:
    """Give aiortc's SCTP transport a C CRC32C when google-crc32c is the
    pure-Python build; return the (log level, line) saying what was found.

    aiortc checksums every SCTP packet with ``google_crc32c.value`` on the
    event loop (``rtcsctptransport.py`` binds it as its module name
    ``crc32c``). google-crc32c ships no free-threaded wheel and its source
    build falls back to pure Python without libcrc32c, which cost 31-1,580 us
    a packet and 6.2% of the loop's CPU (claunch-5dhev). The ``crc32c``
    package (the ``p2p`` extra) has free-threaded wheels and gives the same
    value; the module name is pointed at it. None when google-crc32c is the
    C build or not there at all -- nothing to say."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            import google_crc32c
    except Exception:  # noqa: BLE001 -- no aiortc checksum module, nothing to say
        return None
    if getattr(google_crc32c, "implementation", None) != "python":
        return None
    why = ""
    try:
        import crc32c
        from aiortc import rtcsctptransport
    except Exception as exc:  # noqa: BLE001 -- any import failure leaves the slow path
        why = f"crc32c not importable ({exc})"
    else:
        fast = crc32c.crc32c
        probe = b"123456789"
        if getattr(rtcsctptransport, "crc32c", None) is None:
            why = "aiortc's SCTP transport no longer names crc32c"
        elif fast(probe) != google_crc32c.value(probe):
            why = "crc32c disagrees with google-crc32c"
        else:
            rtcsctptransport.crc32c = fast
            return (logging.INFO, "P2P: SCTP checksums use crc32c (C) in place of "
                    "the pure-Python google-crc32c (claunch-5dhev)")
    return (logging.WARNING,
            f"P2P: google-crc32c is the pure-Python build and {why} -- every SCTP "
            "packet's checksum runs in Python on the event loop (claunch-5dhev); "
            "reinstall with tools/install_freethreaded.sh (.ps1 on Windows)")


# ------------------------------------------------------------------ framing
def encode(data) -> List[bytes]:
    """One control-socket frame as DataChannel messages."""
    if isinstance(data, str):
        body, flag = data.encode("utf-8"), 0
    else:
        body, flag = bytes(data), FLAG_BINARY
    if not body:
        return [bytes([flag])]
    out = []
    for at in range(0, len(body), FRAGMENT):
        chunk = body[at:at + FRAGMENT]
        more = FLAG_MORE if at + FRAGMENT < len(body) else 0
        out.append(bytes([flag | more]) + chunk)
    return out


class Reassembler:
    """DataChannel messages back into control-socket frames."""

    def __init__(self) -> None:
        self._parts: List[bytes] = []
        self._binary: Optional[bool] = None

    def feed(self, message) -> Optional[Tuple[bool, object]]:
        """``(is_binary, str|bytes)`` when ``message`` completes a frame."""
        if isinstance(message, str):
            raise ValueError("DataChannel frames are binary")
        if not message:
            raise ValueError("empty DataChannel message")
        head, body = message[0], bytes(message[1:])
        binary = bool(head & FLAG_BINARY)
        if self._binary is not None and binary != self._binary:
            raise ValueError("fragment kind changed mid-frame")
        self._binary = binary
        self._parts.append(body)
        if head & FLAG_MORE:
            return None
        whole = b"".join(self._parts)
        self._parts, self._binary = [], None
        return (True, whole) if binary else (False, whole.decode("utf-8"))


# ------------------------------------------------------------------ peers
class _Peer:
    def __init__(self, key: str, pc, nonce: str, created: float) -> None:
        self.key = key
        self.pc = pc
        self.nonce = nonce
        self.created = created
        self.remote_set = False
        self.pending_ice: List[Optional[dict]] = []
        self.authed = False
        self.dc = None
        self.bridge: Optional[asyncio.Task] = None
        self.closed = False
        # What one attempt did, for its log lines and Hub.status (claunch-0ephi.27).
        self.answer_ms: Optional[int] = None
        self.connect_ms: Optional[int] = None
        self.nat: Optional[str] = None
        self.predicted = 0
        self.browser: List[str] = []
        self.reason: Optional[str] = None

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.created) * 1000)

    def note_browser(self, cand: Optional[dict]) -> None:
        if isinstance(cand, dict) and cand.get("candidate"):
            self.browser.append(candidate_summary(str(cand["candidate"])))


class Hub:
    """Every P2P peer of this daemon.

    ``local_port`` / ``token`` address and authenticate the loopback control
    socket each DataChannel is bridged to. ``bridge_key`` is a per-process
    secret the bridge sends in :data:`VIA_HEADER`; the control socket marks
    its pongs ``via: p2p`` only when the header carries it (see
    :func:`via_p2p`), so no other client can switch the page's tunnel badge.
    """

    def __init__(self, *, local_port: int, token: str, stun: List[str],
                 probe_stun: List[str], predict: int = 16,
                 profiler: Optional[p2p_nat.NatProfiler] = None) -> None:
        self.local_port = local_port
        self.token = token
        self.stun = [s for s in stun if isinstance(s, str)]
        self.predict = max(0, int(predict or 0))
        self.profiler = profiler or p2p_nat.NatProfiler(
            [s for s in probe_stun if isinstance(s, str)])
        self.bridge_key = secrets.token_hex(16)
        self._peers: Dict[str, _Peer] = {}
        #: Candidates that arrived before their offer was registered: the
        #: offer is answered on a task of its own, so the socket's next frame
        #: (the first trickled candidate) can be read before it runs.
        self._early: Dict[str, List[Optional[dict]]] = {}
        self._tasks: set = set()
        self._http: Optional[aiohttp.ClientSession] = None
        self._stopped = False
        self.counts = {"offers": 0, "connected": 0, "failed": 0}
        self.recent: collections.deque = collections.deque(maxlen=RECENT_ATTEMPTS)

    # What the page is told in the control socket's init frame.
    def browser_info(self) -> dict:
        return {"stun": list(self.stun)}

    def status(self) -> dict:
        prof = self.profiler.profile
        return {
            "peers": sum(1 for p in self._peers.values() if p.authed and not p.closed),
            "pending": sum(1 for p in self._peers.values() if not p.authed and not p.closed),
            "nat": prof.as_dict() if prof else None,
            "attempts": dict(self.counts),
            "recent": list(self.recent),
        }

    def warm(self) -> None:
        """Measure the NAT now, so the first offer does not wait for it."""
        if self.predict and self.profiler.servers:
            self._spawn(self.profiler.get())

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -------------------------------------------------------------- signalling
    async def offer(self, owner: str, frame: dict,
                    send: Callable[[dict], "asyncio.Future"]) -> None:
        """Answer one ``p2p_offer``. ``owner`` names the signalling socket
        (peer keys are per socket, so two tabs cannot address each other's
        peers); ``send`` puts a frame on it."""
        pid = str(frame.get("id") or "")
        sdp = frame.get("sdp")
        if not pid or not isinstance(sdp, str) or self._stopped:
            await send({"type": "p2p_error", "id": pid, "error": "bad offer"})
            return
        if not available():
            await send({"type": "p2p_error", "id": pid, "error": "p2p unavailable"})
            return
        live = [p for p in self._peers.values() if not p.closed]
        if len(live) >= MAX_PEERS:
            await send({"type": "p2p_error", "id": pid, "error": "too many peers"})
            return
        from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                            RTCSessionDescription)

        key = f"{owner}/{pid}"
        old = self._peers.get(key)
        if old is not None:
            await self._close(old, "replaced by a new offer with the same id")
        self.counts["offers"] += 1
        pc = RTCPeerConnection(RTCConfiguration(
            iceServers=[RTCIceServer(urls=u) for u in self.stun]))
        peer = _Peer(key, pc, secrets.token_urlsafe(24), time.monotonic())
        self._peers[key] = peer
        peer.pending_ice.extend(self._early.pop(key, []))
        for line in sdp.splitlines():
            if line.startswith("a=candidate:"):
                peer.browser.append(candidate_summary(line[2:]))
        for cand in peer.pending_ice:
            peer.note_browser(cand)
        self._wire(peer)
        try:
            nat = self._spawn(self.profiler.get()) if self.predict else None
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            peer.remote_set = True
            for cand in peer.pending_ice:
                await self._add_ice(peer, cand)
            peer.pending_ice = []
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)  # gathers (aiortc does not trickle)
            profile = await nat if nat is not None else None
            recent = 0
            # The offer's SDP holds the browser's srflx only when it waited
            # for gathering; a trickled one arrives as p2p_ice, which
            # note_browser has summarised by now (claunch-0ephi.27.1).
            browser_ip = _first_srflx_ip(sdp) or _summary_srflx_ip(peer.browser)
            if browser_ip:
                recent = self.profiler.note_attempt(browser_ip)
            predicted = p2p_nat.predict(profile, self.predict, recent)
            text = add_candidates(pc.localDescription.sdp, predicted)
        except Exception as exc:  # noqa: BLE001 -- one offer, not the socket
            # The usual cause is the browser's bye arriving first: it gave up
            # waiting for this answer, and its reason is already on the peer.
            log.info("P2P offer %s failed after %d ms: %s", key, peer.elapsed_ms(), exc)
            await self._close(peer, f"offer failed: {exc}")
            await send({"type": "p2p_error", "id": pid, "error": str(exc) or "offer failed"})
            return
        peer.answer_ms = peer.elapsed_ms()
        peer.nat = _nat_text(profile)
        peer.predicted = len(predicted)
        log.info("P2P %s: answered in %d ms (nat %s, %d predicted candidate(s), "
                 "browser candidates so far: %s)", key, peer.answer_ms, peer.nat,
                 peer.predicted, ", ".join(peer.browser) or "none")
        self._spawn(self._expire(peer))
        await send({"type": "p2p_answer", "id": pid, "sdp": text, "nonce": peer.nonce,
                    "nat": peer.nat, "predicted": peer.predicted,
                    "answer_ms": peer.answer_ms})

    async def ice(self, owner: str, frame: dict) -> None:
        """A trickled browser candidate (``candidate: null`` = no more)."""
        key = f"{owner}/{frame.get('id')}"
        cand = frame.get("candidate")
        if cand is not None and not isinstance(cand, dict):
            return
        peer = self._peers.get(key)
        if peer is None:
            if len(self._early) < 4 * MAX_PEERS:
                held = self._early.setdefault(key, [])
                if len(held) < 64:
                    held.append(cand)
            return
        if peer.closed:
            return
        peer.note_browser(cand)
        if not peer.remote_set:
            peer.pending_ice.append(cand)
            return
        await self._add_ice(peer, cand)

    async def bye(self, owner: str, frame: dict) -> None:
        """The page ended the attempt. Its ``reason`` and ``phases`` (ms
        from its start to offer / answer / open) say where it stopped."""
        peer = self._peers.get(f"{owner}/{frame.get('id')}")
        if peer is not None:
            await self._close(peer, "browser: " + _bye_text(frame))

    async def socket_gone(self, owner: str) -> None:
        """The signalling socket closed: peers still negotiating on it lose
        the only road their candidates had. Authenticated peers stay -- the
        page moves off the relay socket on purpose once the DataChannel is
        up."""
        for key in [k for k in self._early if k.startswith(owner + "/")]:
            del self._early[key]
        for peer in [p for p in self._peers.values()
                     if p.key.startswith(owner + "/") and not p.authed]:
            await self._close(peer, "signalling socket closed")

    async def _add_ice(self, peer: _Peer, cand: Optional[dict]) -> None:
        from aiortc.sdp import candidate_from_sdp

        try:
            if cand is None or not cand.get("candidate"):
                await peer.pc.addIceCandidate(None)
                return
            line = str(cand["candidate"])
            if line.startswith("candidate:"):
                line = line[len("candidate:"):]
            ice = candidate_from_sdp(line)
            ice.sdpMid = cand.get("sdpMid")
            ice.sdpMLineIndex = cand.get("sdpMLineIndex")
            if ice.sdpMid is None and ice.sdpMLineIndex is None:
                ice.sdpMLineIndex = 0
            await peer.pc.addIceCandidate(ice)
        except Exception:  # noqa: BLE001 -- one bad candidate, not the peer
            log.debug("P2P %s: candidate refused", peer.key, exc_info=True)

    async def _expire(self, peer: _Peer) -> None:
        await asyncio.sleep(AUTH_TIMEOUT)
        if not peer.authed and not peer.closed:
            await self._close(peer, f"no authenticated channel in {AUTH_TIMEOUT:.0f}s")

    # ------------------------------------------------------------ the channel
    def _wire(self, peer: _Peer) -> None:
        pc = peer.pc

        @pc.on("connectionstatechange")
        async def _state() -> None:
            if pc.connectionState in ("failed", "closed"):
                await self._close(peer, f"ice {pc.connectionState}")

        @pc.on("datachannel")
        def _channel(dc) -> None:
            if peer.dc is not None:  # one channel per peer
                dc.close()
                return
            peer.dc = dc
            inbox: asyncio.Queue = asyncio.Queue()
            asm = Reassembler()

            @dc.on("message")
            def _message(message) -> None:
                try:
                    frame = asm.feed(message)
                except ValueError as exc:
                    self._spawn(self._close(peer, f"bad frame ({exc})"))
                    return
                if frame is None:
                    return
                if not peer.authed:
                    is_binary, data = frame
                    if (not is_binary and isinstance(data, str) and peer.nonce
                            and hmac.compare_digest(data, peer.nonce)):
                        peer.authed = True
                        peer.nonce = ""  # single use
                        self._connected(peer)
                        peer.bridge = self._spawn(self._bridge(peer, inbox))
                    else:
                        self._spawn(self._close(peer, "channel did not authenticate"))
                    return
                inbox.put_nowait(frame)

            @dc.on("close")
            def _closed() -> None:
                self._spawn(self._close(peer, "channel closed"))

    async def _bridge(self, peer: _Peer, inbox: asyncio.Queue) -> None:
        """Carry frames between the DataChannel and a loopback control socket
        until either side ends."""
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        url = f"http://127.0.0.1:{self.local_port}/api/control/ws"
        headers = {"Authorization": f"Bearer {self.token}",
                   VIA_HEADER: f"p2p {self.bridge_key}"}
        dc = peer.dc
        drained = asyncio.Event()
        drained.set()
        dc.bufferedAmountLowThreshold = LOW_WATER

        @dc.on("bufferedamountlow")
        def _low() -> None:
            drained.set()

        try:
            async with self._http.ws_connect(url, headers=headers, max_msg_size=0,
                                             autoping=True) as ws:
                async def upstream() -> None:  # page -> daemon
                    while True:
                        is_binary, data = await inbox.get()
                        if is_binary:
                            await ws.send_bytes(data)
                        else:
                            await ws.send_str(data)

                async def downstream() -> None:  # daemon -> page
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            parts = encode(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            parts = encode(msg.data)
                        else:
                            break
                        for part in parts:
                            if dc.readyState != "open":
                                return
                            dc.send(part)
                        if dc.bufferedAmount > HIGH_WATER:
                            drained.clear()
                            await drained.wait()

                up = asyncio.ensure_future(upstream())
                down = asyncio.ensure_future(downstream())
                try:
                    await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    up.cancel()
                    down.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- the peer ends, the daemon does not
            await self._close(peer, f"bridge ended: {exc}")
        finally:
            await self._close(peer, "bridge ended")

    def _connected(self, peer: _Peer) -> None:
        peer.connect_ms = peer.elapsed_ms()
        self.counts["connected"] += 1
        log.info("P2P %s: connected in %d ms (answer %s ms, nat %s, browser candidates: %s)",
                 peer.key, peer.connect_ms, peer.answer_ms, peer.nat,
                 ", ".join(peer.browser) or "none")
        self.recent.append(self._record(peer, "connected"))

    def _record(self, peer: _Peer, outcome: str) -> dict:
        return {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "key": peer.key,
                "outcome": outcome, "reason": peer.reason,
                "answer_ms": peer.answer_ms, "connect_ms": peer.connect_ms,
                "elapsed_ms": peer.elapsed_ms(), "nat": peer.nat,
                "predicted": peer.predicted, "browser": list(peer.browser)}

    async def _close(self, peer: _Peer, reason: str = "closed") -> None:
        if peer.closed:
            return
        peer.closed = True
        peer.reason = reason
        if peer.authed:
            log.info("P2P %s: connection ended after %d ms: %s",
                     peer.key, peer.elapsed_ms(), reason)
        else:
            # One line per attempt that never connected: what the browser
            # offered and where it stopped is what tells the NATs apart.
            self.counts["failed"] += 1
            log.info("P2P %s: failed after %d ms: %s (answer %s ms, nat %s, "
                     "%d predicted, browser candidates: %s)", peer.key,
                     peer.elapsed_ms(), reason, peer.answer_ms, peer.nat,
                     peer.predicted, ", ".join(peer.browser) or "none")
            self.recent.append(self._record(peer, "failed"))
        peer.nonce = ""
        if self._peers.get(peer.key) is peer:
            del self._peers[peer.key]
        if peer.bridge is not None and peer.bridge is not asyncio.current_task():
            peer.bridge.cancel()
        try:
            # Bounded: aiortc's close was seen to wait forever for an SCTP
            # shutdown in the loopback tests (cause unknown), and whoever
            # awaits this -- a bridge's finally, stop() -- must not.
            await asyncio.wait_for(peer.pc.close(), CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            log.info("P2P %s: close did not finish in %.0fs", peer.key, CLOSE_TIMEOUT)
        except Exception:  # noqa: BLE001
            log.debug("P2P %s: close failed", peer.key, exc_info=True)

    async def stop(self) -> None:
        self._stopped = True
        for peer in list(self._peers.values()):
            await self._close(peer, "daemon stopping")
        for task in list(self._tasks):
            task.cancel()
        if self._http is not None:
            await self._http.close()


def via_p2p(request, hub: Optional[Hub]) -> bool:
    """Whether this control socket is a P2P bridge: the header must carry
    this process's bridge key, which only :meth:`Hub._bridge` knows."""
    if hub is None:
        return False
    value = request.headers.get(VIA_HEADER, "")
    expected = f"p2p {hub.bridge_key}"
    return bool(value) and hmac.compare_digest(value, expected)


def add_candidates(sdp: str, addrs) -> str:
    """``sdp`` with srflx candidate lines for ``addrs`` appended after its
    own. Their related address is the first host candidate, whose socket is
    the one aiortc checks from."""
    addrs = list(addrs)
    if not addrs:
        return sdp
    nl = "\r\n" if "\r\n" in sdp else "\n"
    lines = sdp.split(nl)
    at = [i for i, line in enumerate(lines) if line.startswith("a=candidate:")]
    if not at:
        return sdp
    host = next((lines[i].split() for i in at if " typ host" in lines[i]), None)
    if host is None or len(host) < 6:
        return sdp
    have = {(lines[i].split()[4], lines[i].split()[5]) for i in at}
    extra = []
    for n, (ip, port) in enumerate(addrs):
        if (ip, str(port)) in have:
            continue
        # Below aiortc's own srflx (1694498815), so a real mapping wins a tie.
        prio = 1694498815 - 1 - n
        extra.append(f"a=candidate:pred{n} 1 udp {prio} {ip} {port} typ srflx "
                     f"raddr {host[4]} rport {host[5]}")
    last = at[-1] + 1
    return nl.join(lines[:last] + extra + lines[last:])


def candidate_summary(line: str) -> str:
    """One ICE candidate as ``<type>`` or, for a reflexive one,
    ``<type> <ip>:<port>`` -- the public address its NAT gave it. Two srflx
    ports from one browser for two STUN servers mean the browser's own NAT
    maps per destination too (claunch-0ephi.27)."""
    parts = line.split()
    if len(parts) < 8 or "typ" not in parts:
        return "?"
    kind = parts[parts.index("typ") + 1] if parts.index("typ") + 1 < len(parts) else "?"
    proto = parts[2].lower()
    if kind in ("srflx", "prflx", "relay"):
        return f"{kind} {parts[4]}:{parts[5]}" + ("" if proto == "udp" else f"/{proto}")
    return kind if proto == "udp" else f"{kind}/{proto}"


def _nat_text(profile) -> str:
    if profile is None:
        return "unmeasured"
    if profile.kind == "sequential":
        stale = f" (reused: probe read {profile.stale})" if profile.stale else ""
        return f"sequential base {profile.base}{stale}"
    return str(profile.kind)


def _printable(text: str) -> str:
    """``text`` with every control character (newlines included) replaced by
    a space, so a browser-sent value cannot start a forged log line."""
    return "".join(" " if not ch.isprintable() else ch for ch in text)


def _bye_text(frame: dict) -> str:
    reason = frame.get("reason")
    text = (_printable(reason[:REASON_MAX]) if isinstance(reason, str) and reason
            else "closed")
    phases = frame.get("phases")
    if isinstance(phases, dict):
        shown = [f"{_printable(k)} {v}" for k, v in phases.items()
                 if isinstance(k, str) and isinstance(v, (int, float))
                 and not isinstance(v, bool) and len(k) <= 16][:8]
        if shown:
            text += " (ms: " + ", ".join(shown) + ")"
    return text


def _summary_srflx_ip(summaries: List[str]) -> Optional[str]:
    """The address of the first ``srflx <ip>:<port>`` in
    :func:`candidate_summary` output."""
    for item in summaries:
        if item.startswith("srflx "):
            return item[len("srflx "):].rsplit(":", 1)[0]
    return None


def _first_srflx_ip(sdp: str) -> Optional[str]:
    for line in sdp.splitlines():
        if line.startswith("a=candidate:") and " typ srflx" in line:
            parts = line.split()
            if len(parts) > 4:
                return parts[4]
    return None
