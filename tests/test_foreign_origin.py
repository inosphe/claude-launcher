"""The login cookie, and pages the browser only shows (claunch-17ewk).

The daemon refuses a cookie-authenticated request whose ``Sec-Fetch-Site``
names another page (claunch-dsb28): a page on the same site -- another port of
the dashboard's host -- would otherwise get the cookie onto its POSTs and its
WebSockets, which CORS does not cover. That gate is about the response the
*initiating page* can read, and a browser navigation or a ``no-cors``
subresource is not one of those: the page that caused it cannot read a byte
(an image taints a canvas, a frame is not same-origin). Refusing those broke
every report and opening image whose link was followed from another origin,
which a relay tunnel makes ordinary -- the dashboard sits under ``/t/<name>/``
and a pasted report URL is followed from wherever the reader clicked it.

The app here is the daemon's own auth middleware in front of two handlers, so
a request that passes or is refused here is passed or refused the same way by
the running daemon.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api

TOKEN = "daemon-bearer-token"
COOKIE = "logged-in-session"


def _app(cookies=(COOKIE,)):
    app = web.Application(
        middlewares=[api.build_auth_middleware(TOKEN, set(cookies))])
    app.router.add_get("/api/sessions/{name}/reports/{file}", _report)
    app.router.add_post("/api/sessions/{name}/reports/{file}", _write)
    return app


async def _report(request: web.Request) -> web.Response:
    return web.Response(
        text="<!doctype html><title>report</title>ok", content_type="text/html")


async def _write(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def call(method, url="/api/sessions/s7317/reports/r.html", *, headers=None,
         cookies=None, app_cookies=(COOKIE,)):
    """``(status, body)`` of one request through the middleware and router."""

    async def run():
        client = TestClient(TestServer(_app(app_cookies)), cookies=cookies)
        await client.start_server()
        try:
            resp = await client.request(method, url, headers=headers or {})
            return resp.status, await resp.text()
        finally:
            await client.close()

    return asyncio.run(run())


def login(**headers):
    """The headers a logged-in browser sends, plus ``headers``."""
    return {**headers, **{"Cookie": f"{api.cookie_name(TOKEN)}={COOKIE}"}}


# --------------------------------------------------------------------------- #
# what the browser shows rather than hands to a page: let through
# --------------------------------------------------------------------------- #
# One rule -- a cross-site request the browser shows rather than hands to a
# page is let through -- so the destinations are cases, not tests. The image
# has no route here: anything but the gate's 403 (a 404 from the router) is
# the pass, and what the case names is that the gate did not refuse it.
@pytest.mark.parametrize("method, url, mode, dest, status, body_has", [
    pytest.param("GET", "/api/sessions/s7317/reports/r.html", "navigate",
                 "document", 200, "report",
                 id="cross_site_report_navigation_is_served"),
    pytest.param("GET", "/api/sessions/s7317/opening/images/i.png", "no-cors",
                 "image", 404, None, id="cross_site_image_is_served"),
    pytest.param("GET", "/api/sessions/s7317/reports/r.html", "navigate",
                 "iframe", 200, None, id="cross_site_frame_load_is_served"),
    pytest.param("HEAD", "/api/sessions/s7317/reports/r.html", "navigate",
                 "document", 200, None, id="cross_site_head_is_served"),
])
def test_a_request_the_browser_shows_rather_than_hands_to_a_page_is_served(
        home, method, url, mode, dest, status, body_has):
    got, body = call(method, url, headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": mode,
        "Sec-Fetch-Dest": dest,
    }))
    assert got == status
    if body_has is not None:
        assert body_has in body


def test_a_same_origin_navigation_is_served(home):
    status, _ = call("GET", headers=login(**{
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }))
    assert status == 200


def test_a_typed_url_is_served(home):
    status, _ = call("GET", headers=login(**{
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }))
    assert status == 200


@pytest.mark.parametrize("dest,extra", [
    ("document", {}),
    ("image", {"Sec-Fetch-Mode": "no-cors"}),
    ("frame", {"Sec-Fetch-Mode": "navigate"}),
])
def test_the_report_route_serves_what_the_browser_shows(home, dest, extra):
    """End to end through the real handler: the page arrives, still sandboxed."""
    from claude_launcher import reports

    path = reports.target("s7317", "claunch-17ewk")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Big enough to be a write-up rather than the placeholder reports refuses
    # (reports.MIN_BYTES), and it must carry an ``<html`` tag.
    path.write_text(
        "<html><title>r</title><body>" + "<p>round report</p>" * 200 + "</body></html>",
        encoding="utf-8")

    async def run():
        app = web.Application(
            middlewares=[api.build_auth_middleware(TOKEN, {COOKIE})])
        app.router.add_get(
            "/api/sessions/{name}/reports/{file}", api.h_session_report_file)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get(
                f"/api/sessions/s7317/reports/{path.name}",
                headers=login(**{
                    "Sec-Fetch-Site": "cross-site",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Dest": dest,
                    **extra,
                }))
            assert resp.status == 200
            assert "round report" in await resp.text()
            assert "sandbox" in resp.headers["Content-Security-Policy"]
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# what can change something, or whose response a page could read: still refused
# --------------------------------------------------------------------------- #
def test_a_cross_site_write_is_refused(home):
    status, body = call("POST", headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }))
    assert status == 403
    assert "cross-origin request refused" in body


def test_a_cross_site_fetch_is_refused(home):
    """``Sec-Fetch-Dest: empty`` is a fetch/XHR, which reads its response."""
    status, _ = call("GET", headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }))
    assert status == 403


def test_a_cross_site_cors_read_of_a_document_is_refused(home):
    """A shown destination is not enough: ``mode: cors`` reads the response.

    ``Sec-Fetch-Dest: document`` is in ``_SHOWN_DESTS``, so this request is
    let through unless ``_shown_not_fetched`` also refuses
    ``Sec-Fetch-Mode: cors``. The gate exists to stop what the initiating page
    can read, and a CORS request hands it the body; without that line this
    request is a 200 (claunch-17ewk.1).
    """
    status, body = call("GET", headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "document",
    }))
    assert status == 403
    assert "cross-origin request refused" in body


def test_a_cross_site_script_subresource_is_refused(home):
    """A ``<script src>`` executes the body in the initiator's page."""
    status, _ = call("GET", headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Dest": "script",
    }))
    assert status == 403


def test_a_cross_site_websocket_is_refused(home):
    """claunch-dsb28's original case: an upgrade is not covered by CORS."""
    status, _ = call("GET", headers=login(**{
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "websocket",
        "Sec-Fetch-Dest": "websocket",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
    }))
    assert status == 403


def test_a_foreign_origin_without_fetch_metadata_is_refused(home):
    """A browser that sends Origin and no Sec-Fetch-* is still gated."""
    status, _ = call("GET", headers=login(**{
        "Origin": "https://elsewhere.example",
        "Sec-Fetch-Mode": "navigate",
    }))
    assert status == 403


def test_a_same_site_other_port_write_is_refused(home):
    """The claunch-dsb28 case: same site (another port), another page."""
    status, _ = call("POST", headers=login(**{
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }))
    assert status == 403


# --------------------------------------------------------------------------- #
# authentication itself is untouched
# --------------------------------------------------------------------------- #
def test_no_credential_is_401(home):
    status, _ = call("GET", headers={
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Dest": "document",
    })
    assert status == 401


def test_a_bearer_caller_is_not_gated(home):
    status, _ = call("POST", headers={
        "Authorization": f"Bearer {TOKEN}",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Dest": "document",
    })
    assert status == 200


# --------------------------------------------------------------------------- #
# the refusal says which page; the report page's case had no such record
# --------------------------------------------------------------------------- #
def test_the_refusal_log_names_the_initiator(home, caplog):
    with caplog.at_level("INFO", logger="claunch.daemon.api"):
        status, _ = call("POST", headers=login(**{
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Referer": "https://elsewhere.example/board",
        }))
    assert status == 403
    line = [r.getMessage() for r in caplog.records
            if "cookie from another page" in r.getMessage()]
    assert line, "the refusal was not logged"
    assert "dest=document" in line[-1]
    assert "referer=https://elsewhere.example/board" in line[-1]
