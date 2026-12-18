"""When a claude session's MCP servers are up, so the opening can go out.

Claude Code sends a positional-prompt first turn before it has connected the
MCP servers it was configured with: the request goes out with ``tools=[]`` and
the model answers in text ``<invoke>`` blocks instead of tool calls
(claunch-xixag; measured by s328 on 16 jobs -- connection first: 6/6 correct,
connection later: 9/9 broken). A session that declares MCP servers therefore
takes its opening typed in (bracketed paste) once they are connected, not on
argv.

Claude Code prints no "MCP ready" marker the daemon can read, so readiness is
assembled from what can be known:

* ``claunch mcp`` announces itself (:func:`announce`, on ``initialized``), and
  the daemon records it on the session;
* every other declared server (the jobs' own ``--mcp-config`` entries, e.g.
  gds6-plane, stdio, about 500 ms to connect) has no such channel, so it gets
  a settle time counted from the spawn of the session.

The wait is bounded (:data:`CAP`): a declared server that never shows up must
not hold the opening back for good.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence
from claude_launcher import request_context

log = logging.getLogger(__name__)

#: The server key ``claunch install`` registers (``install.MCP_NAME``).
CLAUNCH = "claunch"
#: Upper bound on the whole wait, seconds.
CAP = 10.0
#: Seconds after the session's spawn that servers without a ready channel are
#: given to connect (measured about 0.5 s for a stdio server).
SETTLE = 2.0

MCP_FLAG = "--mcp-config"
STRICT_FLAG = "--strict-mcp-config"
#: Profile config key (``profiles.<name>.mcp_servers_exclude``) naming the
#: servers a profile's sessions leave out unless the session opts in.
PROFILE_EXCLUDE_KEY = "mcp_servers_exclude"
#: File name under the session's directory holding the filtered MCP config
#: written for a session whose server selection is active.
SELECTION_FILE = "mcp-config.json"

_JSON_CACHE: Dict[str, tuple] = {}
_JSON_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class Plan:
    """What the opening waits for. An empty plan means: do not wait."""

    servers: tuple = ()
    signal: bool = False  # the claunch server's own announcement
    settle: float = 0.0   # seconds after spawn, for the servers with no channel

    @property
    def waits(self) -> bool:
        return bool(self.servers)


def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _servers_of(doc: dict) -> Dict[str, dict]:
    block = doc.get("mcpServers")
    if not isinstance(block, dict):
        return {}
    return {str(k): v for k, v in block.items() if isinstance(v, dict)}


def _read_json_cached(path: Path) -> dict:
    """``_read_json`` with an mtime+size cache (the profile listing reads
    every profile's ``.claude.json`` on each request)."""
    try:
        st = path.stat()
    except OSError:
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _JSON_CACHE_LOCK:
        hit = _JSON_CACHE.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    doc = _read_json(path)
    with _JSON_CACHE_LOCK:
        _JSON_CACHE[key] = (stamp, doc)
    return doc


def profile_servers(profile_name: str) -> List[str]:
    """Names of the MCP servers declared in a profile's user-scope config."""
    from .. import profile as profile_mod

    try:
        prof = profile_mod.resolve(str(profile_name).split(":", 1)[0])
    except Exception:
        return []
    return sorted(_servers_of(_read_json_cached(prof.config_dir / ".claude.json")))


def profile_default_excluded(
    profile_name: str, doc: Optional[dict] = None
) -> List[str]:
    """Servers a profile leaves out of its sessions unless the session opts in.

    Read from ``profiles.<name>.mcp_servers_exclude`` along the profile's
    inheritance chain (root ancestor first; a name excluded by any entry stays
    excluded). An empty list is the historical behaviour: every declared
    server is attached.
    """
    from .. import lineage, profile as profile_mod, store

    try:
        prof = profile_mod.resolve(str(profile_name).split(":", 1)[0])
    except Exception:
        return []
    try:
        if doc is None:
            doc = store.load()
        entries = [store.profile_entry(p.name, doc) for p in lineage.chain(prof, doc)]
    except Exception:
        return []
    out: List[str] = []
    for entry in entries:
        raw = entry.get(PROFILE_EXCLUDE_KEY)
        if isinstance(raw, str):
            raw = [part.strip() for part in raw.split(",")]
        if not isinstance(raw, (list, tuple)):
            continue
        for name in raw:
            text = str(name).strip()
            if text and text not in out:
                out.append(text)
    return out


def _user_json_for(sdef) -> Optional[Path]:
    from .. import config, profile as profile_mod

    try:
        if getattr(sdef, "profile", None):
            return profile_mod.require_selector(sdef.profile).config_dir / ".claude.json"
        return config.user_claude_json()
    except Exception:  # an unreadable profile is the launch's error to raise
        return None


def _declared_for(sdef) -> Dict[str, dict]:
    return declared_servers(
        tuple(getattr(sdef, "args", ()) or ()),
        getattr(sdef, "cwd", "") or "",
        _user_json_for(sdef),
    )


def _explicit_selection(sdef) -> Optional[tuple]:
    return getattr(sdef, "mcp_servers", None)


def selection_active(sdef) -> bool:
    """Whether this session's MCP servers are filtered rather than left to
    Claude's own reading of the profile and project configs."""
    if _explicit_selection(sdef) is not None:
        return True
    prof = getattr(sdef, "profile", None)
    return bool(prof and profile_default_excluded(prof))


def effective_servers(sdef) -> Dict[str, dict]:
    """The servers a claude session starts with, after its own selection or
    its profile's default exclusion list."""
    servers = _declared_for(sdef)
    selection = _explicit_selection(sdef)
    if selection is None:
        prof = getattr(sdef, "profile", None)
        excluded = set(profile_default_excluded(prof)) if prof else set()
        if not excluded:
            return servers
        selection = tuple(name for name in servers if name not in excluded)
    wanted = set(selection)
    return {k: v for k, v in servers.items() if k in wanted}


def selection_args(sdef) -> List[str]:
    """Claude argv entries pinning a session to its selected MCP servers.

    With ``--strict-mcp-config`` Claude ignores every other MCP config, so the
    selected servers are written to a file under the session's directory and
    handed over with ``--mcp-config``. Empty when neither the session nor its
    profile filters servers: the launch then reads the configs as it always has.
    """
    if not selection_active(sdef):
        return []
    from . import paths

    target = paths.session_dir(str(getattr(sdef, "name", "") or "")) / SELECTION_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        {"mcpServers": effective_servers(sdef)}, ensure_ascii=False, indent=1
    )
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return [MCP_FLAG, str(target), STRICT_FLAG]


def _flag_values(args: Sequence[str]) -> List[str]:
    """Every value given to ``--mcp-config`` (variadic: values run to the next flag)."""
    values: List[str] = []
    i = 0
    while i < len(args):
        arg = str(args[i])
        if arg == MCP_FLAG:
            i += 1
            while i < len(args) and not str(args[i]).startswith("--"):
                values.append(str(args[i]))
                i += 1
            continue
        if arg.startswith(MCP_FLAG + "="):
            values.append(arg[len(MCP_FLAG) + 1:])
        i += 1
    return values


def _flag_servers(args: Sequence[str]) -> Dict[str, dict]:
    found: Dict[str, dict] = {}
    for value in _flag_values(args):
        text = value.strip()
        if text.startswith("{"):
            try:
                doc = json.loads(text)
            except ValueError:
                continue
            doc = doc if isinstance(doc, dict) else {}
        else:
            doc = _read_json(Path(text).expanduser())
        found.update(_servers_of(doc))
    return found


def _project_files(cwd: str) -> Iterable[Path]:
    here = Path(cwd).resolve() if cwd else Path(request_context.cwd())
    for folder in (here, *here.parents):
        yield folder / ".mcp.json"


def declared_servers(
    args: Sequence[str], cwd: str, user_json: Optional[Path]
) -> Dict[str, dict]:
    """The MCP servers a claude session starts with.

    ``--mcp-config`` entries; unless ``--strict-mcp-config`` is given, also the
    project ``.mcp.json`` (the cwd and its parents) and the user scope
    ``.claude.json`` (its top-level and per-project ``mcpServers``).
    """
    servers = _flag_servers(args)
    if STRICT_FLAG in args:
        return servers
    for path in _project_files(cwd):
        servers.update({k: v for k, v in _servers_of(_read_json(path)).items()
                        if k not in servers})
    if user_json is not None:
        doc = _read_json(user_json)
        for k, v in _servers_of(doc).items():
            servers.setdefault(k, v)
        projects = doc.get("projects")
        entry = projects.get(str(Path(cwd).resolve())) if (
            isinstance(projects, dict) and cwd) else None
        if isinstance(entry, dict):
            for k, v in _servers_of(entry).items():
                servers.setdefault(k, v)
    return servers


def plan_for_servers(servers: Dict[str, dict]) -> Plan:
    if not servers:
        return Plan()
    others = [k for k in servers if k != CLAUNCH]
    return Plan(
        servers=tuple(sorted(servers)),
        signal=CLAUNCH in servers,
        settle=SETTLE if others else 0.0,
    )


def plan_for(sdef) -> Plan:
    """The wait for ``sdef``'s claude session; empty when no MCP is attached."""
    return plan_for_servers(effective_servers(sdef))


async def wait(session, plan: Plan, *, cap: float = CAP) -> bool:
    """Wait until ``plan`` is met or ``cap`` seconds have passed.

    Returns whether it was met; the caller delivers either way.
    """
    deadline = time.monotonic() + cap
    if plan.signal:
        try:
            await asyncio.wait_for(session.mcp_ready_event().wait(), cap)
        except asyncio.TimeoutError:
            log.warning(
                "no claunch MCP announcement from %r within %.0fs; "
                "delivering the opening anyway", session.sdef.name, cap,
            )
            return False
    if plan.settle:
        started = getattr(session, "_started_mono", None) or time.monotonic()
        until = min(started + plan.settle, deadline)
        delay = until - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    return True


# --- the claunch mcp process's side ------------------------------------------

def announce() -> None:
    """Tell the daemon this session's ``claunch mcp`` is up (best effort).

    Off the stdio loop: the daemon call must never delay an MCP reply.
    """
    name = request_context.getenv("CLAUNCH_SESSION")
    if not name:
        return

    def post() -> None:
        try:
            from .. import daemon_client

            client = daemon_client.connect()
            if client is not None:
                client.post(f"/api/sessions/{name}/mcp-ready", {})
        except Exception:
            pass  # the opening's wait is bounded; a lost announcement costs the cap

    threading.Thread(target=post, name="mcp-ready", daemon=True).start()
