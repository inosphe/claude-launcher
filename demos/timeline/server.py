"""Decision timeline demo server (claunch-al7b9).

    python server.py [--port 8391] [--relay relay-nc] [--relay-name claunch-timeline-dev]

Layers, outermost first:

1. relay login cookie (the relay's own gate, when reached through /t/<name>/);
2. this server's password cookie (``TIMELINE_PASSWORD``, default ``1234`` by
   the user's instruction for this short-lived demo);
3. the daemon's Bearer token, held here and never sent to the browser.

Reads (``/api/*``) come from the ledger; writes (``/cmd/<name>``) go through
the allow-list in ``commands.py``. Every URL the page uses is relative, so the
same page works at ``/`` locally and under the relay's ``/t/<name>/`` prefix.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
from pathlib import Path

from aiohttp import web

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import collect  # noqa: E402
import commands  # noqa: E402
from daemon_client import DaemonClient, DaemonError, launcher_home  # noqa: E402
from ledger import Ledger  # noqa: E402
from projection import build_view  # noqa: E402

log = logging.getLogger("timeline")
STATIC = HERE / "static"
COOKIE = "tl_auth"


def state_dir() -> Path:
    base = os.environ.get("CLAUNCH_SCRATCH")
    root = Path(base) if base else launcher_home() / "daemon" / "timeline-demo"
    d = root / "timeline-demo"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cookie_secret(d: Path) -> str:
    f = d / "cookie-secret"
    if f.exists():
        return f.read_text().strip()
    s = secrets.token_hex(24)
    f.write_text(s)
    return s


def static_hash() -> str:
    h = hashlib.sha1()
    for p in sorted(STATIC.rglob("*")):
        if p.is_file():
            h.update(p.name.encode())
            h.update(str(p.stat().st_mtime_ns).encode())
    return h.hexdigest()[:12]


def prefix(request: web.Request) -> str:
    p = request.headers.get("X-Forwarded-Prefix", "").rstrip("/")
    return p if p.startswith("/t/") else ""


LOGIN_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>결정 타임라인 로그인</title>
<style>body{font:15px system-ui,sans-serif;background:#f4f5f7;color:#1d2330;display:grid;place-items:center;height:100vh;margin:0}
form{background:#fff;padding:28px 32px;border-radius:10px;box-shadow:0 2px 12px #0001;min-width:280px}
h1{font-size:17px;margin:0 0 6px}p{margin:0 0 16px;color:#5b6475;font-size:13px}
input{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid #c9ced8;border-radius:6px;font-size:15px}
button{margin-top:12px;width:100%;padding:9px;border:0;border-radius:6px;background:#2357d9;color:#fff;font-size:15px}
.err{color:#b42318;font-size:13px;margin-top:10px}</style></head><body>
<form method="post" action="login"><h1>결정 타임라인 (데모)</h1><p>claunch-al7b9 · 데모 비밀번호</p>
<input type="password" name="password" autofocus placeholder="비밀번호">
<button>들어가기</button>%ERR%</form></body></html>"""


def make_app(args) -> web.Application:
    sdir = state_dir()
    secret = cookie_secret(sdir)
    password = os.environ.get("TIMELINE_PASSWORD", "1234")
    token = hmac.new(secret.encode(), b"timeline-auth", hashlib.sha256).hexdigest()
    client = DaemonClient()
    ledger = Ledger(sdir / "ledger.sqlite3")
    collector = collect.Collector(client, ledger)
    boot_id = secrets.token_hex(4)

    @web.middleware
    async def auth(request: web.Request, handler):
        if request.path in ("/login",):
            return await handler(request)
        if not hmac.compare_digest(request.cookies.get(COOKIE, ""), token):
            if request.path.startswith(("/api/", "/cmd/")):
                return web.json_response({"error": "login required"}, status=401)
            raise web.HTTPFound(prefix(request) + "/login")
        return await handler(request)

    app = web.Application(middlewares=[auth])
    app["state"] = {}  # mutable after startup (uplink, browser address)

    async def login_get(request):
        return web.Response(text=LOGIN_PAGE.replace("%ERR%", ""), content_type="text/html")

    async def login_post(request):
        form = await request.post()
        if not hmac.compare_digest(str(form.get("password", "")), password):
            await asyncio.sleep(0.8)
            return web.Response(text=LOGIN_PAGE.replace("%ERR%", '<div class="err">비밀번호가 틀립니다</div>'),
                                content_type="text/html", status=401)
        resp = web.HTTPFound(prefix(request) + "/")
        resp.set_cookie(COOKIE, token, httponly=True, samesite="Lax", path="/", max_age=7 * 86400)
        raise resp

    async def index(request):
        if not request.path.endswith("/"):
            raise web.HTTPFound(prefix(request) + request.path + "/")
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    async def static(request):
        name = request.match_info["name"]
        p = (STATIC / name).resolve()
        if STATIC not in p.parents or not p.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Cache-Control": "no-store"})

    def relay_info() -> dict:
        r = ledger.ref("relay", {}) or {}
        out = {"daemon_relays": [{k: x.get(k) for k in ("id", "name", "url", "connected")}
                                 for x in r.get("relays") or []]}
        up = app["state"].get("uplink")
        out["demo"] = {"relay": args.relay, "name": args.relay_name,
                       "connected": bool(up and getattr(up, "connected", False)),
                       "browser": app["state"].get("relay_browser") or ""}
        return out

    def dashboard_base() -> str:
        for x in (ledger.ref("relay", {}) or {}).get("relays") or []:
            if x.get("id") == args.relay and x.get("url"):
                from claude_launcher.daemon.relay_uplink import browser_origin
                return f"{browser_origin(x['url'])}/t/{x.get('name')}/"
        return f"{client.base}/"

    async def view(request):
        try:
            hours = float(request.query.get("hours", "24"))
        except ValueError:
            hours = 24.0
        hours = max(0.5, min(24 * 14, hours))
        focus = request.query.get("focus", "1") != "0"
        try:
            active = float(request.query.get("active", "24"))
        except ValueError:
            active = 24.0
        group = "cat" if request.query.get("group") == "cat" else "pm"
        data = await asyncio.to_thread(build_view, ledger, hours, collector.status,
                                       {"relay": relay_info(), "dashboard": dashboard_base(),
                                        "static": static_hash(), "boot": boot_id}, focus, active, group)
        resp = web.Response(text=json.dumps(data, ensure_ascii=False), content_type="application/json")
        resp.enable_compression()
        return resp

    async def version(request):
        return web.json_response({"version": ledger.version, "static": static_hash(), "boot": boot_id})

    async def event(request):
        row = ledger.event(request.match_info["key"])
        if row is None:
            raise web.HTTPNotFound()
        d = dict(row)
        d["payload"] = json.loads(d["payload"] or "{}")
        return web.json_response(d)

    async def lane_feed(request):
        """The latest reports of one session (newest last) for the detail panel."""
        name = request.match_info["name"]
        with ledger.lock:
            rows = ledger.db.execute(
                "SELECT key,kind,source,t,title,body,state FROM events WHERE session=?"
                " ORDER BY t DESC LIMIT 60", (name,)).fetchall()
        return web.json_response({"session": name, "events": [dict(r) for r in reversed(rows)],
                                  "doc": ledger.refs("sessions").get(name)})

    context_cache: dict = {}

    async def session_context(request):
        """Opening task and the daemon's cached briefing of one session.

        The opening as recorded is the prompt packs, the machine-generated
        blocks and then the task typed by the person; the task is the text
        after the last machine block. ``?cached=1`` makes the daemon return its
        saved briefing and compose one only when none exists.
        """
        name = request.match_info["name"]
        hit = context_cache.get(name)
        loop = asyncio.get_running_loop()
        if hit and loop.time() - hit[0] < 120:
            return web.json_response(hit[1])
        out = {"session": name, "task": "", "task_source": "", "briefing": None, "briefing_error": ""}
        # the daemon's own record of the task first; the recorded opening is a
        # fallback because a prompt pack's body has no closing marker, so the
        # text after the last block can start with that pack's body
        try:
            doc = await client.get(f"/api/sessions/{name}")
            out["task"] = (doc.get("task") or "").strip()
            out["task_source"] = "session.task" if out["task"] else ""
            out["opening_at"] = doc.get("created_at")
        except DaemonError as exc:
            out["task_error"] = str(exc)
        if not out["task"]:
            try:
                op = await client.get(f"/api/sessions/{name}/opening")
                out["task"] = opening_task(op.get("text") or "")
                out["task_source"] = "opening" if out["task"] else ""
                out["opening_at"] = op.get("recorded_at")
            except DaemonError as exc:
                out["task_error"] = str(exc)
        try:
            b = await client.get(f"/api/sessions/{name}/briefing", cached="1")
            out["briefing"] = b.get("briefing")
            out["briefing_at"] = b.get("generated_at")
        except DaemonError as exc:
            out["briefing_error"] = str(exc)
        context_cache[name] = (loop.time(), out)
        return web.json_response(out)

    async def thread_read(request):
        tid = request.match_info["tid"]
        try:
            return web.json_response(await client.get(f"/api/threads/{tid}"))
        except DaemonError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status or 502)

    async def cmd(request):
        name = request.match_info["name"]
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "body must be JSON"}, status=400)
        try:
            out = await commands.run(client, ledger, name, body if isinstance(body, dict) else {})
        except commands.CommandError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=exc.status)
        collector.kick.set()  # read-your-writes: re-read the sources now
        return web.json_response(out, status=200 if out["ok"] else 502)

    async def cmd_log(request):
        return web.json_response({"commands": ledger.commands(100)})

    app.router.add_get("/login", login_get)
    app.router.add_post("/login", login_post)
    app.router.add_get("/", index)
    app.router.add_get("/static/{name}", static)
    app.router.add_get("/api/view", view)
    app.router.add_get("/api/version", version)
    app.router.add_get("/api/event/{key}", event)
    app.router.add_get("/api/session/{name}", lane_feed)
    app.router.add_get("/api/thread/{tid}", thread_read)
    app.router.add_get("/api/session/{name}/context", session_context)
    app.router.add_get("/api/commands", cmd_log)
    app.router.add_post("/cmd/{name}", cmd)

    async def on_start(app):
        await client.start()
        app["state"]["collector"] = asyncio.create_task(collector.run())
        if args.relay:
            app["state"]["uplink_task"] = asyncio.create_task(start_uplink(app, args))

    async def on_stop(app):
        for k in ("collector", "uplink_task", "uplink_run"):
            t = app.get(k) or app["state"].get(k)
            if t:
                t.cancel()
        up = app["state"].get("uplink")
        if up:
            up.stop()
        await client.close()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


def opening_task(text: str) -> str:
    """Best-effort task from a recorded opening: what follows the last block.

    Only a fallback: a prompt pack's block is ``---``/header/``---`` and then
    its body with no closing marker, so when a pack is the last block the
    result starts with that body.
    """
    head = text.rfind("\n# claunch")
    if text.startswith("# claunch") and head < 0:
        head = 0
    if head < 0:
        return text.strip()
    close = text.find("\n---\n", head)
    return text[close + 5:].strip() if close >= 0 else ""


async def start_uplink(app, args) -> None:
    """Register this server with the relay as its own backend (not the daemon's)."""
    from claude_launcher import store
    from claude_launcher.daemon.relay_uplink import RelayUplink, browser_origin
    rows = [r for r in store.relays_config() if r.get("id") == args.relay]
    if not rows:
        log.error("relay %r is not in daemon.relays; the demo stays local", args.relay)
        return
    row = rows[0]
    up = RelayUplink(url=row["url"], token=row.get("token") or "", name=args.relay_name,
                     local_host="127.0.0.1", local_port=args.port,
                     verify_tls=bool(row.get("verify_tls", True)), id=f"timeline-{args.relay}")
    app["state"]["uplink"] = up
    app["state"]["relay_browser"] = f"{browser_origin(row['url'])}/t/{args.relay_name}/"
    log.info("relay uplink -> %s as %s (browser %s)", row["url"], args.relay_name,
             app["state"]["relay_browser"])
    app["state"]["uplink_run"] = asyncio.create_task(up.run())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8391)
    ap.add_argument("--relay", default="", help="daemon.relays id to register with (e.g. relay-nc)")
    ap.add_argument("--relay-name", default="claunch-timeline-dev")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    web.run_app(make_app(args), host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
