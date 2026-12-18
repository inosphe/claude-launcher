"""Thread images across daemons (claunch-kkcy8, daemon/shadow_threads.py).

The two-daemon rig of test_shadow_threads (pcA keeps sa and its thread, sb on
pcB is the remote guest ``sb@pcB``). A path on pcA opens nothing on pcB, so
the guest's daemon pulls each image's bytes across the peer link and keeps
its own copy; a reply's images go the other way.
"""

from __future__ import annotations

from pathlib import Path

from claude_launcher.daemon import opening_images, shadow_threads, thread_images, threads_api
from claude_launcher.daemon.mesh import PeerUnreachable

from test_mesh_ops import _linked_pair, _manager, _register_py_harness
from test_shadow import _wait_for
from test_shadow_threads import BEARER_A, BEARER_B, USER_A, _apps, _run, _screen

PNG = bytes.fromhex("89504e470d0a1a0a") + b"a pretend png body for the guest"
JPEG = bytes.fromhex("ffd8ffe0") + b"the guest's own picture"


def _paste_stub(monkeypatch, steps: list) -> None:
    """Every harness takes images; the paste step records what it was given.
    Installed once the sessions run: launching one reads the real registry."""
    from claude_launcher import harnesses
    from claude_launcher.daemon import api as api_mod

    real = harnesses.registry

    class Entry:
        def __init__(self, entry):
            self._entry = entry

        takes_images = True

        def __getattr__(self, name):
            return getattr(self._entry, name)

    class Registry:
        def __init__(self, inner):
            self._inner = inner

        def get(self, name, default=None):
            entry = self._inner.get(name, default)
            return Entry(entry) if entry is not None else entry

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(harnesses, "registry", lambda doc=None: Registry(real(doc)))

    def fake_step(session, images, text, *, what="opening images"):
        async def step():
            pass
        steps.append((session.sdef.name, [str(i.path) for i in images], what))
        return step, lambda: text

    monkeypatch.setattr(api_mod, "_opening_image_step", fake_step)


async def _invite(client_a, sb, tid):
    resp = await client_a.post(f"/api/threads/{tid}/guests", json={"guest": "sb@pcB"}, headers=BEARER_A)
    assert resp.status == 200, await resp.text()
    assert await _wait_for(lambda: tid in _screen(sb))


def test_an_image_reaches_the_remote_guest_and_its_read(home, tmp_path, monkeypatch):
    _register_py_harness()
    steps: list = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        try:
            sa, sb = mgr.get("sa"), mgr.get("sb")
            assert await _wait_for(lambda: "READY" in _screen(sa) and "READY" in _screen(sb))
            tid = app_a["threads"].open("sa", "sa", "a picture", "the plan")["thread"]["id"]
            await _invite(client_a, sb, tid)
            _paste_stub(monkeypatch, steps)

            name = opening_images.stage([PNG], "image/png")
            resp = await client_a.post(f"/api/threads/{tid}/messages",
                                       json={"text": "look @all", "images": [name]}, headers=USER_A)
            assert resp.status == 200, await resp.text()
            assert (await resp.json())["guests_delivered"] == {"sb@pcB": True}

            # pcB kept a copy under sb's own folder, keyed by daemon and thread
            local = thread_images.remote_path("sb", "pcA", tid, name)
            assert local.read_bytes() == PNG
            assert local != thread_images.folder() / name
            # ...pasted it for an image-taking harness, and named it in the block
            assert ("sb", [str(local)], "thread images") in steps
            assert await _wait_for(lambda: "look @all" in _screen(sb))
            # the screen wraps long lines, so it is compared without whitespace
            flat = "".join(_screen(sb).split())
            assert "copiesareonthismachine" in flat
            # pcA's own path does not reach the guest
            assert "".join(str(thread_images.folder() / name).split()) not in flat

            # the guest's thread_read gives the local copy's path; the bytes match
            local.unlink()   # a cache miss is pulled again on read
            resp = await client_b.get(f"/api/threads/{tid}?reader=sb", headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            images = [img for m in doc["messages"] for img in m.get("images") or []]
            assert [img["name"] for img in images] == [name]
            assert images[0]["path"] == str(local)
            assert Path(images[0]["path"]).read_bytes() == PNG
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())


def test_the_remote_guests_reply_carries_its_image_to_the_owner(home, tmp_path, monkeypatch):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        try:
            sa, sb = mgr.get("sa"), mgr.get("sb")
            assert await _wait_for(lambda: "READY" in _screen(sa) and "READY" in _screen(sb))
            threads_a = app_a["threads"]
            tid = threads_a.open("sa", "sa", "a picture", "the plan")["thread"]["id"]
            await _invite(client_a, sb, tid)

            # sb attaches an image staged on its own daemon, without text
            name = opening_images.stage([JPEG], "image/jpeg")
            resp = await client_b.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sb", "images": [name]}, headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            res = await resp.json()
            assert res["message"]["guest"] == "sb@pcB"
            got = res["message"]["images"]
            assert len(got) == 1 and got[0]["type"] == "image/jpeg"
            # the owner kept the bytes in its own folder, under a name of its own
            owner_name = got[0]["name"]
            assert threads_a.has_image(tid, owner_name)
            assert (thread_images.folder() / owner_name).read_bytes() == JPEG
            # the answer names the guest's local copy, which it reads back
            assert Path(got[0]["path"]).read_bytes() == JPEG
            # the offer was withdrawn once the post was done
            assert not shadow_threads._offers

            # the owner's own read serves the image to its pane
            resp = await client_a.get(f"/api/threads/{tid}/images/{owner_name}", headers=BEARER_A)
            assert resp.status == 200 and await resp.read() == JPEG

            # files still do not cross
            resp = await client_b.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sb", "text": "x", "files": ["f"]}, headers=BEARER_B)
            assert resp.status == 400
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())


def test_an_older_host_without_the_image_route_still_delivers_the_text(home, tmp_path, monkeypatch):
    """Note (5) of the plan review: a host that answers 404 for
    ``/peer/shadow/guest/image`` leaves the block's text delivered, with a
    line that the image could not be fetched; the read keeps no path."""
    _register_py_harness()
    steps: list = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        real = mm_b.guest_call

        async def old_host(machine, session, path, body):
            if path == "/peer/shadow/guest/image":
                raise PeerUnreachable("404: Not Found", status=404)
            return await real(machine, session, path, body)

        mm_b.guest_call = old_host
        try:
            sa, sb = mgr.get("sa"), mgr.get("sb")
            assert await _wait_for(lambda: "READY" in _screen(sa) and "READY" in _screen(sb))
            tid = app_a["threads"].open("sa", "sa", "a picture", "the plan")["thread"]["id"]
            await _invite(client_a, sb, tid)
            _paste_stub(monkeypatch, steps)

            name = opening_images.stage([PNG], "image/png")
            resp = await client_a.post(f"/api/threads/{tid}/messages",
                                       json={"text": "old-host @all", "images": [name]}, headers=USER_A)
            assert (await resp.json())["guests_delivered"] == {"sb@pcB": True}
            assert await _wait_for(lambda: "old-host" in _screen(sb))
            assert await _wait_for(lambda: "couldnotbefetched" in "".join(_screen(sb).split()))
            assert not [s for s in steps if s[0] == "sb"]       # nothing to paste
            assert not thread_images.remote_path("sb", "pcA", tid, name).exists()

            resp = await client_b.get(f"/api/threads/{tid}?reader=sb", headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            images = [img for m in (await resp.json())["messages"] for img in m.get("images") or []]
            assert [img["name"] for img in images] == [name] and "path" not in images[0]
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())


async def _refused(call) -> bool:
    """Whether a peer call was refused: it raised, or answered no image."""
    try:
        res = await call
    except Exception:   # noqa: BLE001 -- a refusal, as any shape
        return True
    return "data" not in (res or {})


def _rig(tmp_path, scenario):
    """Run ``scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b)``
    on the two-daemon rig with sa and sb running."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        try:
            sa, sb = mgr.get("sa"), mgr.get("sb")
            assert await _wait_for(lambda: "READY" in _screen(sa) and "READY" in _screen(sb))
            await scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b)
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())


def _kept_image() -> list:
    return thread_images.keep([opening_images.stage([PNG], "image/png")])


def test_the_image_route_refuses_an_image_of_another_thread(home, tmp_path):
    """``h_guest_image``'s ``has_image`` check, alone: sb is a guest of
    ``tid``, and the image is kept by a message of another thread. The kept
    folder is shared by every thread, so without the check a guest of one
    thread reads any thread's image by its name."""
    async def scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b):
        threads_a = app_a["threads"]
        tid = threads_a.open("sa", "sa", "yours", "x")["thread"]["id"]
        other = threads_a.open("sa", "sa", "not yours", "y")["thread"]["id"]
        kept = _kept_image()
        name = kept[0]["name"]
        threads_a.post("user", other, "pic", images=kept)
        await _invite(client_a, mgr.get("sb"), tid)
        assert (thread_images.folder() / name).is_file()
        assert await _refused(mm_b.guest_call("pcA", "sb", "/peer/shadow/guest/image",
                                              {"thread": tid, "name": name}))
        # the control: the same image in sb's own thread is served
        threads_a.post("user", tid, "pic", images=kept)
        doc = await mm_b.guest_call("pcA", "sb", "/peer/shadow/guest/image", {"thread": tid, "name": name})
        assert thread_images.decode(doc, name) == PNG

    _rig(tmp_path, scenario)


def test_the_image_route_refuses_a_thread_the_session_is_no_guest_of(home, tmp_path):
    """``h_guest_image``'s ``guest_row`` check, alone: the image is in both
    threads, so ``has_image`` passes for ``other``; only the guest check
    refuses it, sb being no guest there."""
    async def scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b):
        threads_a = app_a["threads"]
        tid = threads_a.open("sa", "sa", "yours", "x")["thread"]["id"]
        other = threads_a.open("sa", "sa", "not yours", "y")["thread"]["id"]
        kept = _kept_image()
        name = kept[0]["name"]
        threads_a.post("user", tid, "pic", images=kept)
        threads_a.post("user", other, "pic", images=kept)
        await _invite(client_a, mgr.get("sb"), tid)
        assert threads_a.has_image(other, name)
        assert await _refused(mm_b.guest_call("pcA", "sb", "/peer/shadow/guest/image",
                                              {"thread": other, "name": name}))
        doc = await mm_b.guest_call("pcA", "sb", "/peer/shadow/guest/image", {"thread": tid, "name": name})
        assert thread_images.decode(doc, name) == PNG

    _rig(tmp_path, scenario)


def test_the_offered_route_serves_only_what_is_offered_to_that_daemon(home, tmp_path):
    """``h_guest_offered``'s ``_offers`` check, alone: a file is at the
    guest's path, so only the offer decides. Not offered: refused; offered
    to another daemon: refused; offered to the caller: served."""
    async def scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b):
        tid = app_a["threads"].open("sa", "sa", "yours", "x")["thread"]["id"]
        await _invite(client_a, mgr.get("sb"), tid)
        name = "0123456789abcdef0123.png"
        dest = thread_images.remote_path("sb", "pcA", tid, name)
        thread_images.write_remote(dest, PNG)

        def ask():
            return mm_a.shadow_call("pcB", "sb", "/peer/shadow/guest/offered", {"thread": tid, "name": name})

        assert await _refused(ask())
        shadow_threads._offers.add(("sb", "pcX", tid, name))
        try:
            assert await _refused(ask())
            shadow_threads._offers.add(("sb", "pcA", tid, name))
            assert thread_images.decode(await ask(), name) == PNG
        finally:
            shadow_threads._offers.clear()

    _rig(tmp_path, scenario)


def test_a_guest_reply_whose_image_cannot_be_pulled_lands_with_a_note(home, tmp_path):
    """Focus (3) on the reply side: the host's pull from the guest's
    ``/peer/shadow/guest/offered`` fails; the reply still lands, with its
    text and a line that the image could not be fetched, and no image."""
    async def scenario(mgr, mm_a, mm_b, app_a, app_b, client_a, client_b):
        threads_a = app_a["threads"]
        tid = threads_a.open("sa", "sa", "yours", "x")["thread"]["id"]
        await _invite(client_a, mgr.get("sb"), tid)
        real = mm_a.shadow_call

        async def failing(machine, session, path, body):
            if path == "/peer/shadow/guest/offered":
                raise PeerUnreachable("404: Not Found", status=404)
            return await real(machine, session, path, body)

        mm_a.shadow_call = failing
        name = opening_images.stage([JPEG], "image/jpeg")
        resp = await client_b.post(f"/api/threads/{tid}/messages",
                                   json={"session": "sb", "text": "see this", "images": [name]},
                                   headers=BEARER_B)
        assert resp.status == 200, await resp.text()
        msg = (await resp.json())["message"]
        assert msg["guest"] == "sb@pcB" and not msg.get("images")
        assert msg["body"].startswith("see this\n")
        assert "could not be fetched from daemon pcB" in msg["body"]
        stored = threads_a.read(tid)["messages"][-1]
        assert stored["body"] == msg["body"] and not stored.get("images")

    _rig(tmp_path, scenario)


def test_remote_path_refuses_what_a_peer_could_use_to_walk_out(home):
    good = ("sb", "pcA", "th-abc123", "0123456789abcdef0123.png")
    assert thread_images.remote_path(*good).name == good[3]
    for bad in (("sb", "..", "th-abc123", good[3]),
                ("sb", "pcA/x", "th-abc123", good[3]),
                ("sb", "pcA", "../th-abc123", good[3]),
                ("sb", "pcA", "th-abc123", "../x.png"),
                ("../sb", "pcA", "th-abc123", good[3])):
        try:
            thread_images.remote_path(*bad)
        except thread_images.ThreadImageError:
            continue
        raise AssertionError(f"accepted {bad}")


def test_decode_refuses_a_wrong_name_type_or_size():
    import base64

    name = "0123456789abcdef0123.png"
    ok = {"name": name, "type": "image/png", "data": base64.b64encode(PNG).decode()}
    assert thread_images.decode(ok, name) == PNG
    for doc in ({**ok, "name": "x"}, {**ok, "type": "image/jpeg"}, {**ok, "data": "!!"},
                {**ok, "data": ""}, None):
        try:
            thread_images.decode(doc, name)
        except thread_images.ThreadImageError:
            continue
        raise AssertionError(f"accepted {doc}")


def test_the_owner_image_lines_are_the_path_lines_and_their_header():
    images = [{"path": "/a/x.png"}, {"path": "/a/y.png"}]
    text = "\n".join(["[claunch thread th-1]", "  > hi",
                      *threads_api._image_lines({"images": images}), "tail"])
    lines = threads_api._owner_image_lines(text, images)
    assert lines == threads_api._image_lines({"images": images})
    assert shadow_threads._drop_lines(text, lines) == "[claunch thread th-1]\n  > hi\ntail"
    assert threads_api._owner_image_lines(text, []) == []
