"""The page names its assets by version, and a versioned asset is not asked
for again (claunch-lrt95.9).

Every asset answer used to be ``no-cache``, so each page load sent one
conditional GET per asset (77 on the measured load) and got a 304 for each.
Over a relay each was a round trip: at 211 ms and six browser connections a
load that changed nothing took 3.8 s. Now ``index.html`` names each asset
``static/<file>?v=<mtime-size>`` and an answer under the file's current
version is immutable, so a cached load asks for the page alone.
"""

from __future__ import annotations

import asyncio
import os
import re
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api
from claude_launcher.daemon.api import IMMUTABLE_ASSET, build_app, versioned_index
from claude_launcher.daemon.manager import SessionManager


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _client() -> TestClient:
    client = TestClient(TestServer(build_app(_manager(), "sekrit", started_at=time.monotonic())))
    await client.start_server()
    return client


def _refs(html: str) -> list:
    return re.findall(r'(?:src|href)="(static/[^"]+)"', html)


def test_the_page_names_every_asset_by_its_current_version():
    async def run():
        client = await _client()
        try:
            resp = await client.get("/")
            assert resp.status == 200
            assert "no-cache" in resp.headers["Cache-Control"]
            refs = _refs(await resp.text())
            assert len(refs) > 20, refs
            for ref in refs:
                path, _, query = ref.partition("?v=")
                assert query, f"{ref} carries no version"
                st = (api._STATIC_DIR / path[len("static/"):]).stat()
                assert query == f"{st.st_mtime_ns:x}-{st.st_size:x}", ref
        finally:
            await client.close()

    asyncio.run(run())


def test_a_versioned_asset_is_immutable_and_an_unversioned_one_revalidates():
    async def run():
        client = await _client()
        try:
            refs = _refs(await (await client.get("/")).text())
            css = next(r for r in refs if r.startswith("static/style.css?v="))
            resp = await client.get("/" + css)
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == IMMUTABLE_ASSET
            await resp.read()

            # app.js loads files the page does not name; those still revalidate
            plain = await client.get("/static/style.css")
            assert plain.status == 200
            assert plain.headers["Cache-Control"] == "no-cache"
            assert plain.headers.get("ETag")
            await plain.read()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_old_version_is_served_but_not_kept():
    """A tab loaded from an older daemon asks for the version it was given;
    it gets today's file, which must not be cached under the old name."""

    async def run():
        client = await _client()
        try:
            resp = await client.get("/static/style.css?v=0-0")
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == "no-cache"
            await resp.read()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_changed_asset_changes_the_page(tmp_path):
    (tmp_path / "a.js").write_text("one")
    html = '<script src="static/a.js"></script><link href="static/missing.css">'
    first = versioned_index(html, tmp_path)
    assert 'src="static/a.js?v=' in first
    # a file that cannot be read is named as it was
    assert 'href="static/missing.css"' in first
    st = (tmp_path / "a.js").stat()
    (tmp_path / "a.js").write_text("two!")
    os.utime(tmp_path / "a.js", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert versioned_index(html, tmp_path) != first


def test_the_page_answers_a_revalidation_with_304():
    async def run():
        client = await _client()
        try:
            first = await client.get("/")
            etag = first.headers["ETag"]
            await first.read()
            again = await client.get("/", headers={"If-None-Match": etag})
            assert again.status == 304
            assert again.headers["ETag"] == etag
        finally:
            await client.close()

    asyncio.run(run())


def test_a_path_outside_the_static_root_has_no_version(tmp_path):
    (tmp_path / "static").mkdir()
    (tmp_path / "secret.txt").write_text("x")
    assert api.asset_version("../secret.txt", tmp_path / "static") is None
