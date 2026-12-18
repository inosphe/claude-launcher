"""Threads across daemons (claunch-zh0l8).

Two features over the same peer link the remote-shadow view uses
(daemon/shadow.py):

**A. A person reads another daemon's member's threads.** The remote-shadow
view's thread panel lists, reads and answers the threads of a mesh member of
a linked daemon. The host serves ``/peer/shadow/threads``,
``/peer/shadow/thread`` and ``/peer/shadow/thread/post``; this daemon's page
asks its own ``/api/shadows/{machine}/{session}/threads[...]``, which relays.
Only the member's own threads and the threads it is a guest in are read; a
reply goes only into a thread the member owns. The reply is written as the
user, with ``data.via = "peer:<machine>"`` on the message, and typed into the
sessions its mentions name, as a reply from the local pane is.

**B. A session of another daemon is a guest of a thread here.** Inviting
``<session>@<machine>`` (``thread_store.remote_name``) checks that session is
a mesh member of a linked daemon and stores the qualified name in the guest
row. A block for that guest goes to its daemon's
``/peer/shadow/guest/deliver``, which records a pointer
(``remote_guests``) and types the block into the session. The guest's own
``thread_list`` merges the pointers in, and its ``thread_read`` /
``thread_reply`` on such a thread are relayed to the host's
``/peer/shadow/guest/read`` and ``/peer/shadow/guest/post``, where it reads
and writes as the qualified guest.

Both are switched by ``daemon.shadow_threads`` (on unless false) on the
daemon that keeps the thread and on the daemon that hosts the guest.
``daemon.shadow_input`` does not gate them (claunch-e3j7m): that switch is
for the session line a peer types unframed (``/peer/shadow/line``), while a
thread block is framed. The guest's daemon builds the frame itself
(:func:`framed_block`): its own head line naming the thread and the daemon
the block came from, and the peer's text below it only as quoted lines, so
nothing a peer sends can open a block of its own in the session.

**Images cross to a remote guest (claunch-kkcy8).** A path on this machine
means nothing on another, so ``shadow.thread_cut`` still cuts every
attachment's ``path``; the image itself is pulled by the daemon that needs it,
in a peer *answer* -- an inbound peer request is loopback HTTP under the
app's request-size ceiling, an answer has none. The guest's daemon pulls the
images of a delivered block from the host's ``/peer/shadow/guest/image``,
keeps them under the guest session's state directory
(``thread_images.remote_path``), names those copies under the framed block and
pastes them in as a local delivery does; its ``thread_read`` gets each image's
local copy the same way (pulled once, then kept). A guest's reply with images
goes the other way: the guest's daemon offers the staged files, and the
host pulls each from the guest's ``/peer/shadow/guest/offered`` while it
posts the reply. An image that cannot be pulled leaves the block or the post
with a line that says so; it never stops the text. A daemon without these
routes answers 404, which reads as "not fetched".

Not crossing: creating a thread, answering a thread_ask, non-image
attachments (their ``path`` is cut, ``shadow.thread_cut``), the person's read
mark, closing, renaming, inviting and removing guests from the viewing side.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Optional

from aiohttp import web

from ..threads import store as thread_store
from . import opening_images, shadow as shadow_mod, thread_images
from .mesh import MeshError, PeerUnreachable

log = logging.getLogger(__name__)

#: How long a worker thread waits for a remote guest's daemon to take a
#: block before reporting it as not delivered.
DELIVER_TIMEOUT = 15.0

#: How long one image pull may take, and how long all the pulls of one
#: delivery or read may take together (claunch-kkcy8). The host's call that
#: carries a block waits on the guest's daemon, which pulls the block's
#: images before it answers; the budget keeps that answer inside the relay's
#: 30 s request window. An image the budget cut short is pulled again by the
#: guest's next thread_read.
PULL_TIMEOUT = 10.0
PULL_BUDGET = 20.0

_tasks: set = set()

#: The images a local guest's reply offers to the thread's daemon while that
#: reply is being posted: ``(session, machine, thread, name)``. The host pulls
#: only these from ``/peer/shadow/guest/offered``.
_offers: set = set()


def _cfg():
    from .. import store

    try:
        return store.daemon_config()
    except store.StoreError:
        return None


def enabled() -> bool:
    return shadow_mod.threads_enabled(_cfg())


def _off_text() -> str:
    return "this daemon does not share threads with peers (daemon.shadow_threads is off)"


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _forbidden(message: str) -> web.HTTPForbidden:
    return web.HTTPForbidden(text=json.dumps({"error": message}), content_type="application/json")


def _page_args(body: dict) -> dict:
    """``after``/``before``/``limit`` of a read, and the guest's default
    window (``unread``/``context``/``tail``, claunch-2ybw3.10), as
    ``ThreadStore.read`` takes them; anything else is dropped."""
    out: dict = {}
    if body.get("unread") is True:
        out["unread"] = True
    for key in ("context", "tail"):
        n = body.get(key)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            out[key] = min(n, thread_store.PAGE)
    after = body.get("after")
    if isinstance(after, (int, str)) and not isinstance(after, bool) and after != "":
        out["after"] = after
    before = body.get("before")
    if isinstance(before, (int, str)) and not isinstance(before, bool) and before != "":
        out["before"] = before
    limit = body.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        out["limit"] = min(limit, thread_store.PAGE)
    return out


def _text_of(body: dict) -> Optional[str]:
    text = body.get("text")
    return text if isinstance(text, str) and text.strip() else None


def _reply_to(body: dict) -> Optional[str]:
    r = body.get("reply_to")
    return str(r).strip() if isinstance(r, str) and r.strip() else None


#: The prefix of every line of a peer's block as the guest's daemon types
#: it (:func:`framed_block`).
RELAY_QUOTE = "  | "


#: C0 controls but tab and newline, DEL, and the C1 controls -- what a peer
#: could put in a block to move the cursor or recolour the guest's terminal
#: (an ESC starts an ANSI sequence; U+009B is a one-character CSI).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _visible(text: str) -> str:
    """``text`` with every control character but tab and newline spelled
    out as ``\\xNN`` text (claunch-e3j7m.1): a guest's daemon types the
    block into a terminal, so a peer's ESC must arrive as four characters
    the reader sees, not as a sequence the terminal runs."""
    return _CONTROL.sub(lambda m: "\\x%02x" % ord(m.group()), text)


def _one_line(value, limit: int = thread_store.MAX_TITLE) -> str:
    # Split first: whitespace controls (CR, VT, FF, US...) fold to one space
    # as before; what is left of the controls is spelled out.
    return " ".join(_visible(w) for w in str(value or "").split())[:limit]


def _seq(value):
    """One of a thread's seq numbers as an int, or None when the value is not
    one. Used on both ends of the peer meta (claunch-b4myo)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _seq_pair(source: dict):
    """The ``(closed_seq, last_seq)`` pair a peer sent, or ``(None, None)``.

    Both keys must be present and numeric: a guest counts from a pair, never
    from one of them, and a key the peer left out (an older daemon) means
    "unknown", which the store keeps apart from zero (claunch-b4myo)."""
    if "closed_seq" not in source or "last_seq" not in source:
        return None, None
    closed, last = _seq(source.get("closed_seq")), _seq(source.get("last_seq"))
    if closed is None or last is None:
        return None, None
    return closed, last


def framed_block(machine: str, meta: dict, text: str, *, removed: bool = False) -> str:
    """The block a guest's daemon types for a thread of daemon ``machine``
    (claunch-e3j7m). The head line is this daemon's -- the thread id, title
    and owner from the peer are folded onto one line -- and every line the
    peer sent is quoted under it, so a peer cannot type a line that starts a
    ``[claunch ...]`` block of its own."""
    tid = _one_line(meta.get("id"), 80)
    title = _one_line(meta.get("title")).replace('"', "'")
    owner = _one_line(meta.get("session"), 80)
    what = ("says you were removed as a guest" if removed
            else "sent this for you as a guest")
    head = (f"[claunch thread {tid} \"{title}\"] (relayed from daemon {_one_line(machine, 80)}) "
            f"Daemon {_one_line(machine, 80)}, which keeps this thread"
            + (f" of session {owner}" if owner else "") + f", {what}:")
    lines = (text or "").splitlines() or ["(empty)"]
    return "\n".join([head, *(RELAY_QUOTE + _visible(line) for line in lines)])


def known_machines(app) -> set[str]:
    """Every other daemon this one knows on any mesh: a link's far end or the
    daemon a member runs on. A qualified mention ``@<s>@<machine>`` names a
    remote session only when ``machine`` is one of these (claunch-e3j7m) --
    ``@bob@example.com`` is an e-mail address, not a mention."""
    mm = app.get("mesh")
    if mm is None:
        return set()
    out: set[str] = set()
    try:
        for mesh in mm.list():
            out.update(str(m) for m in (mesh.links or {}))
            for member in mesh.members.values():
                machine = mm.host_machine(mesh, member)
                if machine:
                    out.add(machine)
    except Exception:  # noqa: BLE001 -- a roster that cannot be read knows nobody
        log.info("threads: could not read the mesh roster for mentions", exc_info=True)
    return out


def remote_guests(thread: dict) -> list[str]:
    return [g["session"] for g in thread.get("guests") or []
            if thread_store.split_remote(g.get("session"))]


# -- delivering to a remote guest ------------------------------------------- #

def deliver_remote(app, session: str, machine: str, text: str, tid: str = "", *,
                   removed: bool = False, images: Optional[list] = None,
                   image_lines: Optional[list] = None) -> bool:
    """Send a thread block for ``session`` of daemon ``machine`` to that
    daemon (``/peer/shadow/guest/deliver``). Sync, like the local
    ``deliver``: from a worker thread it waits for the answer on the app's
    loop; on the loop itself it can only schedule the call, and reports True
    (the callers in threads_api move off the loop when a thread has a remote
    guest, so that branch is the exception).

    ``images`` are the message's image records (claunch-kkcy8): their names
    travel, never their paths, and the guest's daemon pulls the bytes.
    ``image_lines`` are the lines of ``text`` that name this machine's paths;
    a guest daemon that pulls the images drops them and names its own copies,
    an older one ignores both keys and types the block as before."""
    mm = app.get("mesh")
    if mm is None or not tid:
        return False
    threads = app["threads"]
    try:
        row = threads.get(tid)
        meta = {"id": row["id"], "title": row.get("title") or "", "session": row["session"],
                "status": row.get("status") or "open",
                # What the thread is about right now (claunch-xf9wv), so the
                # guest daemon's list can show it next to the title. A peer
                # that does not know these keys ignores them.
                "topic_summary": row.get("topic_summary") or "",
                "topic_by": row.get("topic_by") or "",
                # The seqs the guest needs to count what arrived after the
                # close (claunch-b4myo). Both travel together: the guest
                # counts only from a pair, and a peer that does not know the
                # keys ignores them.
                "closed_seq": _seq(row.get("closed_seq")),
                "last_seq": _seq(row.get("last_seq"))}
    except thread_store.ThreadError:
        meta = {"id": tid}
    body = {"thread": meta, "text": text, "removed": bool(removed)}
    carried = [{"name": str(i.get("name")), "type": str(i.get("type") or ""),
                "bytes": i.get("bytes")}
               for i in images or [] if isinstance(i, dict) and i.get("name")]
    if carried:
        body["images"] = carried[:opening_images.MAX_IMAGES]
        body["image_lines"] = [str(line) for line in image_lines or []]

    async def send() -> bool:
        try:
            res = await mm.shadow_call(machine, session, "/peer/shadow/guest/deliver", body)
        except (MeshError, PeerUnreachable) as exc:
            log.info("threads: could not deliver to remote guest %s@%s: %s", session, machine, exc)
            return False
        return bool(isinstance(res, dict) and res.get("delivered"))

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        task = running.create_task(send())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return True
    loop = app.get("threads_loop")
    if loop is None or loop.is_closed():
        return False
    try:
        wait = DELIVER_TIMEOUT + (PULL_BUDGET if carried else 0.0)
        return asyncio.run_coroutine_threadsafe(send(), loop).result(timeout=wait)
    except Exception:  # noqa: BLE001 -- timeout or a closed loop: not delivered
        log.info("threads: delivering to remote guest %s@%s timed out", session, machine)
        return False


# -- images across daemons (claunch-kkcy8) ---------------------------------- #

async def pull_image(app, session: str, machine: str, tid: str, name: str) -> Optional[dict]:
    """The local copy of image ``name`` of thread ``tid`` on daemon
    ``machine``, for the local guest ``session``: kept from before, or pulled
    now from the host's ``/peer/shadow/guest/image``. None when the name is
    not valid or the pull fails (an older host answers 404)."""
    try:
        dest = thread_images.remote_path(session, machine, tid, name)
    except thread_images.ThreadImageError as exc:
        log.info("threads: not pulling an image from %s: %s", machine, exc)
        return None
    have = await asyncio.to_thread(thread_images.cached, dest)
    if have:
        return have
    mm = app.get("mesh")
    if mm is None:
        return None
    try:
        doc = await asyncio.wait_for(
            mm.guest_call(machine, session, "/peer/shadow/guest/image", {"thread": tid, "name": name}),
            PULL_TIMEOUT)
        data = thread_images.decode(doc, name)
        return await asyncio.to_thread(thread_images.write_remote, dest, data)
    except (asyncio.TimeoutError, MeshError, thread_images.ThreadImageError, OSError) as exc:
        log.info("threads: could not pull image %s of %s from %s for %s: %s",
                 name, tid, machine, session, exc)
        return None


async def pull_images(app, session: str, machine: str, tid: str, names: list) -> dict:
    """``{name: record or None}`` for every name, pulled together within
    :data:`PULL_BUDGET`; a pull the budget cut short is None."""
    names = list(dict.fromkeys(str(n) for n in names))[:opening_images.MAX_IMAGES * 4]
    if not names:
        return {}
    tasks = {n: asyncio.ensure_future(pull_image(app, session, machine, tid, n)) for n in names}
    done, pending = await asyncio.wait(tasks.values(), timeout=PULL_BUDGET)
    for task in pending:
        task.cancel()
    out: dict = {}
    for name, task in tasks.items():
        out[name] = task.result() if task in done and not task.cancelled() and task.exception() is None \
            else None
    return out


def _messages_of(res) -> list:
    if not isinstance(res, dict):
        return []
    out = [m for m in [res.get("message"), *(res.get("messages") or [])] if isinstance(m, dict)]
    out += [m["reply_to_message"] for m in list(out) if isinstance(m.get("reply_to_message"), dict)]
    return out


async def localize(app, session: str, machine: str, tid: str, res) -> None:
    """Give each image of a relayed answer the path of its copy on this
    machine (pulled when missing); an image that could not be pulled stays
    without a path."""
    messages = _messages_of(res)
    names = [img.get("name") for m in messages for img in (m.get("images") or [])
             if isinstance(img, dict) and img.get("name")]
    got = await pull_images(app, session, machine, tid, names)
    for m in messages:
        for img in m.get("images") or []:
            if isinstance(img, dict):
                rec = got.get(str(img.get("name")))
                if rec:
                    img["path"] = rec["path"]
                else:
                    img.pop("path", None)


def image_block_lines(machine: str, records: list, missing: list) -> list:
    """The lines a guest's daemon writes under a framed block for the
    message's images: the local copies, and the ones it could not pull."""
    if not records and not missing:
        return []
    lines = [f"The message carries {len(records) + len(missing)} image(s) from daemon "
             f"{_one_line(machine, 80)}; the copies are on this machine (open them to see what is meant):"]
    lines += [f"  - {r['path']}" for r in records]
    lines += [f"  - {n}: could not be fetched from daemon {_one_line(machine, 80)} "
              "(thread_read tries again)" for n in missing]
    return lines


def _drop_lines(text: str, lines: list) -> str:
    """``text`` without each of ``lines`` (one occurrence each)."""
    if not lines:
        return text
    want = [str(x) for x in lines]
    out = []
    for line in (text or "").split("\n"):
        if line in want:
            want.remove(line)
            continue
        out.append(line)
    return "\n".join(out)


def _valid_names(raw) -> list:
    """The image names of a peer's ``images`` list that this module writes."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and opening_images._ID.match(name) and name not in out:
            out.append(name)
    return out[:opening_images.MAX_IMAGES]


def check_remote_invite(app, guest: str) -> Optional[str]:
    """Why ``<session>@<machine>`` cannot be invited here, or None."""
    parts = thread_store.split_remote(guest)
    if not parts:
        return None
    session, machine = parts
    if not enabled():
        return _off_text()
    mm = app.get("mesh")
    if mm is None:
        return "no mesh on this daemon: a remote session cannot be invited"
    try:
        mm.shadow_route(machine, session)
    except MeshError as exc:
        return str(exc)
    return None


# -- the guest daemon's side: relaying its session's read and reply -------- #

def remote_pointer(app, actor: str, tid: str) -> Optional[dict]:
    """The remote thread ``tid`` the local session ``actor`` is a guest of,
    when ``tid`` is no thread of this daemon; otherwise None."""
    if not actor or actor == thread_store.USER:
        return None
    threads = app["threads"]
    try:
        threads.get(tid)
        return None
    except thread_store.ThreadError:
        pass
    return threads.remote_guest_get(actor, tid)


def _refresh_pointer(app, actor: str, pointer: dict, res) -> None:
    t = res.get("thread") if isinstance(res, dict) else None
    if not isinstance(t, dict):
        return
    try:
        app["threads"].remote_guest_put(actor, pointer["machine"], pointer["thread"],
                                        owner=str(t.get("session") or ""),
                                        title=str(t.get("title") or ""),
                                        status=str(t.get("status") or "open"),
                                        # A key the host did not send is None --
                                        # an older daemon, keep what is stored.
                                        # A key it sent with an empty value is
                                        # the host clearing its summary, and the
                                        # clear travels (claunch-xf9wv rework).
                                        topic_summary=(str(t.get("topic_summary") or "")
                                                       if "topic_summary" in t else None),
                                        topic_by=(str(t.get("topic_by") or "")
                                                  if "topic_by" in t else None),
                                        # The seqs behind a closed thread's
                                        # "new posts" (claunch-b4myo); a host
                                        # that sends neither leaves the stored
                                        # pair alone, and the count stays
                                        # unknown rather than becoming zero.
                                        closed_seq=_seq_pair(t)[0],
                                        last_seq=_seq_pair(t)[1])
    except thread_store.ThreadError:
        pass


async def relay_guest(app, actor: str, pointer: dict, path: str, body: dict) -> web.Response:
    """``path`` on the host of ``pointer`` for the local guest ``actor``."""
    machine = pointer["machine"]
    if not enabled():
        return _json_error(403, _off_text())
    mm = app.get("mesh")
    if mm is None:
        return _json_error(502, "no mesh on this daemon")
    try:
        res = await mm.guest_call(machine, actor, path, {"thread": pointer["thread"], **body})
    except PeerUnreachable as exc:
        if exc.status == 404:
            return _json_error(502, f"daemon {machine!r} does not take remote thread guests -- "
                                    "it runs an older claunch")
        return _json_error(502, f"daemon {machine!r} is unreachable: {exc}")
    except MeshError as exc:
        return _json_error(403, str(exc))
    await asyncio.to_thread(_refresh_pointer, app, actor, pointer, res)
    if isinstance(res, dict):
        res = dict(res)
        res["remote"] = machine
        # Each image's copy on this machine (claunch-kkcy8): the host cut its
        # own paths, and a path there opens nothing here.
        await localize(app, actor, machine, pointer["thread"], res)
    return web.json_response(res)


async def relay_guest_post(app, actor: str, pointer: dict, body: dict, ids: list) -> web.Response:
    """A local guest's reply with images ``ids`` (staged) to the host of
    ``pointer``: the files move to the guest's folder for that thread and are
    offered to the host, which pulls them while it posts (claunch-kkcy8)."""
    machine, tid = pointer["machine"], pointer["thread"]
    try:
        records = await asyncio.to_thread(thread_images.offer, ids, actor, machine, tid)
    except (thread_images.ThreadImageError, OSError) as exc:
        return _json_error(400, str(exc))
    keys = {(actor, machine, tid, r["name"]) for r in records}
    _offers.update(keys)
    try:
        return await relay_guest(app, actor, pointer, "/peer/shadow/guest/post",
                                 {**body, "images": records})
    finally:
        _offers.difference_update(keys)


def merge_remote_list(app, res: dict, session: str, *, closed: bool) -> None:
    """Add ``session``'s remote guest threads to a ``thread_list`` answer."""
    try:
        rows = app["threads"].remote_guest_threads(session, closed=closed)
    except thread_store.ThreadError:
        return
    if rows:
        res["guest_threads"] = [*(res.get("guest_threads") or []), *rows]


# -- peer routes ------------------------------------------------------------ #

def install(app, core: dict) -> None:
    """Register the peer routes. ``core`` is threads_api's set of helpers
    (``threads``, ``call``, ``link``, ``deliver``, ``tell``,
    ``tell_user_message``, ``mention_delivery``, ``session_mentions``,
    ``guest_wrote_text``, ``recipients_line``, ``with_recipients``)."""
    threads: thread_store.ThreadStore = core["threads"]

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}',
                                     content_type="application/json")
        return body

    def member_session(request, body: dict) -> str:
        """The local member a viewer's call names (token and mesh checked)."""
        from . import api as api_mod

        session, _member = api_mod._peer_shadow_member(request, body)
        return session.sdef.name

    def remote_guest(request, body: dict) -> str:
        """The qualified guest a guest daemon's call speaks for."""
        mm = request.app["mesh"]
        machine = str(body.get("machine") or "")
        session = str(body.get("session") or "")
        try:
            mm.peer_remote_member(str(body.get("mesh") or ""), machine,
                                  str(body.get("token") or ""), session)
        except MeshError as exc:
            raise _forbidden(str(exc)) from None
        return thread_store.remote_name(session, machine)

    def _status(exc: thread_store.ThreadError):
        cls = {403: web.HTTPForbidden, 404: web.HTTPNotFound, 409: web.HTTPConflict}.get(
            exc.status, web.HTTPBadRequest)
        return cls(text=json.dumps({"error": str(exc)}), content_type="application/json")

    def get_row(tid: str) -> dict:
        try:
            return threads.get(tid)
        except thread_store.ThreadError as exc:
            raise _status(exc) from None

    def tid_of(body: dict) -> str:
        tid = body.get("thread")
        if not isinstance(tid, str) or not tid:
            raise web.HTTPBadRequest(text='{"error": "thread is required"}',
                                     content_type="application/json")
        return tid

    def check_on():
        if not enabled():
            raise _forbidden(_off_text())

    def operator(row: dict) -> bool:
        return str(row["session"]).startswith(thread_store.OPERATOR_PREFIX)

    async def off_loop(thread: dict, fn, *args, **kw):
        if remote_guests(thread):
            return await asyncio.to_thread(fn, *args, **kw)
        return fn(*args, **kw)

    # A. the member's threads, for a person on the calling daemon --------- #

    async def h_threads(request):
        body = await body_of(request)
        session = member_session(request, body)
        check_on()
        closed = body.get("closed", True) is not False
        res, err = await core["call"](threads.list, session, closed=closed)
        if err:
            return err
        res["threads"] = [t for t in res["threads"] if not operator(t)]
        return web.json_response(shadow_mod.thread_cut(res))

    def viewable(row: dict, session: str) -> bool:
        if operator(row):
            return False
        return row["session"] == session or any(
            g.get("session") == session for g in row.get("guests") or [])

    async def h_thread(request):
        body = await body_of(request)
        session = member_session(request, body)
        check_on()
        tid = tid_of(body)
        row = await asyncio.to_thread(get_row, tid)
        if not viewable(row, session):
            raise _forbidden(f"thread {tid} is not a thread of {session}")
        res, err = await core["call"](threads.read, tid, **_page_args(body))
        if err:
            return err
        return web.json_response(shadow_mod.thread_cut(res))

    async def h_thread_post(request):
        body = await body_of(request)
        session = member_session(request, body)
        check_on()
        tid = tid_of(body)
        text = _text_of(body)
        if text is None:
            return _json_error(400, "'text' must be a non-empty string")
        row = await asyncio.to_thread(get_row, tid)
        if operator(row) or row["session"] != session:
            raise _forbidden(f"thread {tid} is not {session}'s own: a reply from another daemon "
                             "goes only into the member's own threads")
        machine = str(body.get("machine") or "")
        res, err = await core["call"](threads.post, thread_store.USER, tid, text,
                                      data={"via": f"peer:{machine}"}, reply_to=_reply_to(body))
        if err:
            return err
        t = res["thread"]
        await asyncio.to_thread(core["link"], [t], t["session"])
        await off_loop(t, core["tell_user_message"], res, t)
        return web.json_response(shadow_mod.thread_cut(res))

    # B. host side: a remote guest reads and writes ------------------------ #

    def guest_row(tid: str, qualified: str) -> dict:
        row = get_row(tid)
        if qualified not in [g.get("session") for g in row.get("guests") or []]:
            raise _forbidden(f"{qualified} is not a guest of thread {tid}")
        return row

    async def h_guest_read(request):
        body = await body_of(request)
        qualified = remote_guest(request, body)
        check_on()
        tid = tid_of(body)
        await asyncio.to_thread(guest_row, tid, qualified)
        res, err = await core["call"](threads.read, tid, reader=qualified, **_page_args(body))
        if err:
            return err
        return web.json_response(shadow_mod.thread_cut(res))

    async def pull_offered(mm, machine: str, session: str, tid: str, names: list):
        """Stage the images a guest's reply offers, pulled from its daemon's
        ``/peer/shadow/guest/offered``; ``(staged ids, names not pulled)``."""

        async def one(name: str) -> Optional[str]:
            try:
                doc = await asyncio.wait_for(
                    mm.shadow_call(machine, session, "/peer/shadow/guest/offered",
                                   {"thread": tid, "name": name}), PULL_TIMEOUT)
                data = thread_images.decode(doc, name)
                return await asyncio.to_thread(thread_images.stage_bytes, name, data)
            except (asyncio.TimeoutError, MeshError, thread_images.ThreadImageError,
                    opening_images.OpeningImageError, OSError) as exc:
                log.info("threads: could not pull image %s of %s's reply from %s: %s",
                         name, session, machine, exc)
                return None

        tasks = [asyncio.ensure_future(one(n)) for n in names]
        done, pending = await asyncio.wait(tasks, timeout=PULL_BUDGET) if tasks else (set(), set())
        for task in pending:
            task.cancel()
        staged, missing = [], []
        for name, task in zip(names, tasks):
            got = task.result() if task in done and not task.cancelled() and task.exception() is None \
                else None
            (staged if got else missing).append(got or name)
        return staged, missing

    async def h_guest_post(request):
        body = await body_of(request)
        qualified = remote_guest(request, body)
        check_on()
        tid = tid_of(body)
        text = _text_of(body)
        names = _valid_names(body.get("images"))
        if text is None and not names:
            return _json_error(400, "'text' must be a non-empty string")
        await asyncio.to_thread(guest_row, tid, qualified)
        kept: list = []
        if names:
            # The reply's images (claunch-kkcy8), pulled from the guest's own
            # daemon; one that does not come leaves a line, not a refusal.
            session, machine = thread_store.split_remote(qualified)
            staged, missing = await pull_offered(request.app["mesh"], machine, session, tid, names)
            kept = await asyncio.to_thread(thread_images.keep, staged)
            if missing:
                note = (f"({len(missing)} image(s) of this reply could not be fetched from daemon "
                        f"{_one_line(machine, 80)})")
                text = f"{text}\n{note}" if text else note
        res, err = await core["call"](threads.post, qualified, tid, text or "",
                                      images=kept or None, reply_to=_reply_to(body))
        if err:
            await asyncio.to_thread(thread_images.unkeep, kept)
            return err
        t = res["thread"]
        await asyncio.to_thread(core["link"], [t], t["session"])
        route = await asyncio.to_thread(core["session_mentions"], t, res["message"], qualified)
        if t["session"] in route["targets"]:
            text = core["with_recipients"](
                core["guest_wrote_text"](t, res["message"], qualified),
                core["recipients_line"](t, route["targets"], t["session"], qualified))
            await asyncio.to_thread(core["tell"], res, t["session"], text)
        await asyncio.to_thread(core["mention_delivery"], res, t, qualified, guest=True, route=route)
        return web.json_response(shadow_mod.thread_cut(res))

    async def h_guest_image(request):
        """One image of a thread, for a remote guest's daemon to keep a copy
        of (claunch-kkcy8): the guest's own thread only, an image a message
        of that thread carries."""
        body = await body_of(request)
        qualified = remote_guest(request, body)
        check_on()
        tid = tid_of(body)
        await asyncio.to_thread(guest_row, tid, qualified)
        name = str(body.get("name") or "")
        try:
            path = thread_images.path_of(name)
        except thread_images.ThreadImageError as exc:
            return _json_error(404, str(exc))
        if not (await asyncio.to_thread(threads.has_image, tid, name)) or not path.is_file():
            return _json_error(404, f"thread {tid} has no image {name}")
        return web.json_response(await asyncio.to_thread(thread_images.encode, path))

    # B. guest side: a block for a local session, from a thread's host ----- #

    async def h_guest_offered(request):
        """An image a local guest's reply offers, for the thread's daemon
        that is posting the reply (claunch-kkcy8). Only while the reply is
        being relayed, and only to the daemon it is relayed to."""
        body = await body_of(request)
        session = member_session(request, body)
        check_on()
        machine = str(body.get("machine") or "")
        tid = tid_of(body)
        name = str(body.get("name") or "")
        if (session, machine, tid, name) not in _offers:
            return _json_error(404, f"no image {name!r} is offered to daemon {machine!r}")
        try:
            path = thread_images.remote_path(session, machine, tid, name)
        except thread_images.ThreadImageError as exc:
            return _json_error(404, str(exc))
        if not path.is_file():
            return _json_error(404, f"image {name!r} is gone")
        return web.json_response(await asyncio.to_thread(thread_images.encode, path))

    async def h_guest_deliver(request):
        body = await body_of(request)
        session = member_session(request, body)
        check_on()
        machine = str(body.get("machine") or "")
        meta = body.get("thread") if isinstance(body.get("thread"), dict) else {}
        tid = str(meta.get("id") or "")
        text = body.get("text")
        if not tid or not isinstance(text, str):
            return _json_error(400, "thread.id and text are required")
        if body.get("removed") is True:
            await asyncio.to_thread(threads.remote_guest_drop, session, machine, tid)
        else:
            try:
                seqs = _seq_pair(meta)
                await asyncio.to_thread(threads.remote_guest_put, session, machine, tid,
                                        owner=str(meta.get("session") or ""),
                                        title=str(meta.get("title") or ""),
                                        status=str(meta.get("status") or "open"),
                                        # The host's summary, when it sends one
                                        # (claunch-xf9wv). A key it left out is
                                        # None -- keep what the pointer holds; a
                                        # key it sent empty is a clear.
                                        topic_summary=(str(meta.get("topic_summary") or "")
                                                       if "topic_summary" in meta else None),
                                        topic_by=(str(meta.get("topic_by") or "")
                                                  if "topic_by" in meta else None),
                                        # Same rule for the seq pair behind the
                                        # closed thread's new-post count
                                        # (claunch-b4myo).
                                        closed_seq=seqs[0], last_seq=seqs[1])
            except thread_store.ThreadError as exc:
                return _json_error(400, str(exc))
        names = [] if body.get("removed") is True else _valid_names(body.get("images"))
        local: list = []
        if names:
            # The message's images (claunch-kkcy8): pulled from the host and
            # named under the block as this machine's copies, in place of the
            # host's paths.
            got = await pull_images(request.app, session, machine, tid, names)
            local = [got[n] for n in names if got.get(n)]
            missing = [n for n in names if not got.get(n)]
            lines = body.get("image_lines") if isinstance(body.get("image_lines"), list) else []
            text = _drop_lines(text, lines)
        block = framed_block(machine, meta, text, removed=body.get("removed") is True)
        if names:
            block = "\n".join([block, *image_block_lines(machine, local, missing)])
        delivered = await asyncio.to_thread(core["deliver"], session, block, local or None)
        return web.json_response({"delivered": bool(delivered)})

    r = app.router
    r.add_post("/peer/shadow/threads", h_threads)
    r.add_post("/peer/shadow/thread", h_thread)
    r.add_post("/peer/shadow/thread/post", h_thread_post)
    r.add_post("/peer/shadow/guest/deliver", h_guest_deliver)
    r.add_post("/peer/shadow/guest/read", h_guest_read)
    r.add_post("/peer/shadow/guest/post", h_guest_post)
    r.add_post("/peer/shadow/guest/image", h_guest_image)
    r.add_post("/peer/shadow/guest/offered", h_guest_offered)

    # This daemon's page, about another daemon's member (feature A) -------- #

    async def relay(request, path: str, body: dict) -> web.Response:
        machine = request.match_info["machine"]
        try:
            res = await request.app["mesh"].shadow_call(
                machine, request.match_info["session"], path, body)
        except PeerUnreachable as exc:
            if exc.status == 404:
                return _json_error(502, f"daemon {machine!r} serves no threads to peers -- "
                                        "it runs a claunch older than the shadow threads")
            return _json_error(502, str(exc))
        return web.json_response(shadow_mod.thread_cut(res))

    async def h_shadow_threads(request):
        closed = request.query.get("closed", "1") not in ("0", "false", "no")
        return await relay(request, "/peer/shadow/threads", {"closed": closed})

    async def h_shadow_thread(request):
        q = request.query
        body: dict = {"thread": request.match_info["id"]}
        for key in ("after", "before"):
            if q.get(key):
                body[key] = q[key]
        if q.get("limit"):
            try:
                body["limit"] = int(q["limit"])
            except ValueError:
                return _json_error(400, "limit must be a number")
        return await relay(request, "/peer/shadow/thread", body)

    async def h_shadow_thread_post(request):
        body = await body_of(request)
        text = _text_of(body)
        if text is None:
            return _json_error(400, "'text' must be a non-empty string")
        out = {"thread": request.match_info["id"], "text": text}
        if _reply_to(body):
            out["reply_to"] = _reply_to(body)
        return await relay(request, "/peer/shadow/thread/post", out)

    r.add_get("/api/shadows/{machine}/{session}/threads", h_shadow_threads)
    r.add_get("/api/shadows/{machine}/{session}/threads/{id}", h_shadow_thread)
    r.add_post("/api/shadows/{machine}/{session}/threads/{id}/messages", h_shadow_thread_post)
