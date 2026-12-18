"""The worker's localhost settings page (``claunch worker settings``).

A small HTTP server bound to 127.0.0.1 that serves one static page and a JSON
API over ``worker_config``. Three sections (Mode, Idle Detection, CPU
Utilization), the current decision with its reason, the connected daemons and
who changed the settings last. Everything is served from this package: no CDN,
no external request.

The server accepts requests for a loopback ``Host`` only (a page on another
site cannot reach it through DNS rebinding) and rejects a cross-origin write.
"""

from __future__ import annotations

import json
import urllib.parse
import mimetypes
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import worker_config as wc
from . import worker_measure as wm
from . import worker_policy as wp
from . import worker_status as ws

STATIC = Path(__file__).with_name("worker_settings_static")
MEASURE_TTL = 2.0
MAX_BODY = 64 * 1024

#: Help text per setting, served to the page so the wording has one home.
HELP = {
    "mode": "Dedicated takes work whether or not the machine is in use. "
            "Workstation takes work only while the machine is idle. "
            "Disabled takes no work.",
    "min_idle_seconds": "Workstation: no keyboard or mouse input for at least this long.",
    "min_free_memory_mb": "Workstation: at least this much memory must be available.",
    "min_free_cpu_pct": "Workstation: at least this share of the CPU must be unused.",
    "min_free_disk_mb": "Every mode: at least this much disk must be free on the volume holding the "
                        "checkout slots before a lease. Below it the worker first removes unused "
                        "slots, oldest first, then takes no lease. 0 turns the check off.",
    "slot_idle_days": "A checkout slot no lease has used for this many days is removed when the "
                      "worker starts and after a lease ends. 0 keeps slots forever.",
    "cpu_count": "Most CPUs the worker may use. The default is every logical CPU.",
    "cpu_multiplier": "Scales the CPU count (for example 0.5 uses half of it).",
    "uv_system_certs": "Run the setup command (uv sync) with UV_SYSTEM_CERTS=1, for a network whose "
                       "HTTPS goes through a proxy with its own certificate authority. A "
                       "UV_SYSTEM_CERTS already in the worker's environment takes precedence. "
                       "Applies from the next lease.",
    "allow_commands": "Run the test requests that are not pytest (claunch window run with any "
                      "other command) that a daemon sends for the workspaces this worker serves. "
                      "The worker prepares the checkout (workspace setup, else the repository's "
                      ".claunch/pool.yaml, else its lockfile) and runs the command the requester "
                      "sent, as the requester's own code. Files the command writes stay in this "
                      "worker's checkout; only its output and exit go back to the requester. "
                      "Pytest commands run as pytest jobs whatever this says. Turn it off unless "
                      "you trust every commit that may be sent to this worker. Applies from the "
                      "next lease.",
    "budget": "Total pytest workers and the width of one sweep or targeted run. "
              "Empty fields are derived from the CPU allowance.",
}


class State:
    """Settings plus a cached measurement; shared by the request threads."""

    def __init__(self, *, file: Optional[Path] = None,
                 measure: Callable[[], wp.Reading] = wm.measure,
                 clock: Callable[[], float] = time.monotonic,
                 status: Callable[[], Optional[Dict[str, Any]]] = ws.fresh) -> None:
        self.file = file
        self._status = status
        self._measure = measure
        self._clock = clock
        self._lock = threading.Lock()
        self._reading: Optional[wp.Reading] = None
        self._at = 0.0

    def reading(self) -> wp.Reading:
        with self._lock:
            if self._reading is None or self._clock() - self._at > MEASURE_TTL:
                self._reading = self._measure()
                self._at = self._clock()
            return self._reading

    def view(self) -> Dict[str, Any]:
        cfg = wc.load(self.file)
        policy = wc.to_policy(cfg)
        reading = self.reading()
        # A running ``claunch worker run`` knows its own leases and load;
        # this process does not, so its decision is shown when it is fresh
        # (worker_status), and this page's own only when no worker runs.
        running = self._status()
        if running and isinstance(running.get("decision"), dict):
            decision_doc = running["decision"]
        else:
            decision_doc = wp.evaluate(policy, reading).to_dict()
        budget = wp.resolve_budget(policy, reading.cpus)
        return {
            "config": wc.public(cfg),
            # The TLS setting each daemon uses, read the one way the uplink reads it.
            "tls": {name: wc.effective_verify_tls(entry) for name, entry in cfg["daemons"].items()},
            "worker": _worker_view(running),
            "effective": {
                "cpu_allowance": wp.cpu_allowance(policy, reading.cpus),
                "budget": {"total": budget.total, "sweep_width": budget.sweep_width,
                           "targeted_width": budget.targeted_width},
            },
            "defaults": wc.defaults(),
            "decision": decision_doc,
            "reading": {
                "cpu_pct": reading.cpu_pct, "mem_available_mb": reading.mem_available_mb,
                "idle_seconds": reading.idle_seconds, "cpus": reading.cpus,
            },
            "platform": sys.platform,
            "help": HELP,
            "modes": list(wp.MODES),
        }

    def set_daemon_edit(self, name: str, allowed: Any) -> Dict[str, Any]:
        if not isinstance(allowed, bool):
            return {"ok": False, "errors": ["remote_edit must be true or false"]}
        missing = []

        def edit(cfg):
            try:
                return wc.set_remote_edit(cfg, name, allowed)
            except KeyError:
                missing.append(name)
                return None

        wc.update(edit, self.file)
        if missing:
            return {"ok": False, "errors": [f"unknown daemon {name!r}"]}
        return {"ok": True}

    def set_daemon_verify(self, name: str, verify: Any) -> Dict[str, Any]:
        if not isinstance(verify, bool):
            return {"ok": False, "errors": ["verify_tls must be true or false"]}
        missing: list = []
        refused: list = []

        def edit(cfg):
            # A clash with another daemon's verify_tls is the user's input, so
            # it is refused here (422 at the caller), not raised as a 500.
            try:
                return wc.set_verify_tls(cfg, name, verify)
            except KeyError:
                missing.append(name)
                return None
            except wc.ConfigError as exc:
                refused.append(str(exc))
                return None

        wc.update(edit, self.file)
        if missing:
            return {"ok": False, "errors": [f"unknown daemon {name!r}"]}
        if refused:
            return {"ok": False, "errors": refused}
        return {"ok": True}

    def change(self, values: Any) -> Dict[str, Any]:
        errors: list = []

        def edit(cfg):
            new, refused = wc.apply_local_change(cfg, values)
            errors.extend(refused)
            return None if refused else new

        wc.update(edit, self.file)
        if errors:
            return {"ok": False, "errors": [e["detail"] for e in errors], "rejections": errors}
        return {"ok": True}


def _worker_view(status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What the page shows about ``claunch worker run``: whether it runs,
    and then its budget use, daemons and leases (worker_status)."""
    if not status:
        return {"running": False}
    return {
        "running": True,
        "pid": status.get("pid"),
        "written_at": status.get("written_at"),
        "active_workers": status.get("active_workers"),
        "budget": status.get("budget"),
        "daemons": status.get("daemons") or {},
        "leases": status.get("leases") or [],
    }


def _loopback_host(header: str) -> bool:
    host = header or ""
    if host.startswith("["):
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host in ("127.0.0.1", "localhost", "[::1]")


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        server_version = "claunch-worker-settings"

        def log_message(self, *args) -> None:  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: Any) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _guard(self) -> bool:
            if not _loopback_host(self.headers.get("Host", "")):
                self._json(403, {"ok": False, "errors": ["forbidden host"]})
                return False
            return True

        def do_GET(self) -> None:
            if not self._guard():
                return
            route = self.path.split("?", 1)[0]
            if route == "/api/state":
                try:
                    self._json(200, state.view())
                except wc.ConfigError as exc:
                    self._json(500, {"ok": False, "errors": [str(exc)]})
                return
            name = "page.html" if route in ("/", "/page.html") else route.lstrip("/")
            if "/" in name or name.startswith("."):
                self._json(404, {"ok": False, "errors": ["not found"]})
                return
            file = STATIC / name
            if not file.is_file():
                self._json(404, {"ok": False, "errors": ["not found"]})
                return
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, file.read_bytes(), ctype)

        def do_PUT(self) -> None:
            if not self._guard():
                return
            route = self.path.split("?", 1)[0]
            daemon = None
            verify_route = False
            if route.startswith("/api/daemons/"):
                rest = route[len("/api/daemons/"):]
                verify_route = rest.endswith("/verify_tls")
                if verify_route:
                    rest = rest[:-len("/verify_tls")]
                daemon = urllib.parse.unquote(rest)
            elif route != "/api/config":
                self._json(404, {"ok": False, "errors": ["not found"]})
                return
            origin = self.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != self.headers.get("Host"):
                self._json(403, {"ok": False, "errors": ["cross-origin write refused"]})
                return
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                self._json(415, {"ok": False, "errors": ["expected application/json"]})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BODY:
                self._json(400, {"ok": False, "errors": ["bad body size"]})
                return
            try:
                values = json.loads(self.rfile.read(length))
            except ValueError:
                self._json(400, {"ok": False, "errors": ["body is not valid JSON"]})
                return
            if daemon is not None and verify_route:
                verify = values.get("verify_tls") if isinstance(values, dict) else None
                try:
                    result = state.set_daemon_verify(daemon, verify)
                except wc.ConfigError as exc:
                    self._json(500, {"ok": False, "errors": [str(exc)]})
                    return
                self._json(200 if result["ok"] else 422, result)
                return
            if daemon is not None:
                allowed = values.get("remote_edit") if isinstance(values, dict) else None
                # Same as /api/config below: an unusable settings file is a
                # 500 with a JSON body, not a dropped connection
                # (claunch-i5bqz.7).
                try:
                    result = state.set_daemon_edit(daemon, allowed)
                except wc.ConfigError as exc:
                    self._json(500, {"ok": False, "errors": [str(exc)]})
                    return
                self._json(200 if result["ok"] else 422, result)
                return
            try:
                result = state.change(values)
            except wc.ConfigError as exc:
                self._json(500, {"ok": False, "errors": [str(exc)]})
                return
            self._json(200 if result["ok"] else 422, result)

    return Handler


def make_server(state: Optional[State] = None, *, port: int = 0) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1 (port 0 picks a free one)."""
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(state or State()))
