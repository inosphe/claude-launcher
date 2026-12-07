"""Recorded PRs belonging to one session, without network calls during polling."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .. import atomic
from ..cflow2.store import RunStore, StoreError, utcnow
from . import paths, pr_stamps

#: Merged rows per ``(prs.json, cwd, name)``, least recently used first.
_cache: OrderedDict = OrderedDict()
_lock = threading.RLock()
#: The most sessions :data:`_cache` keeps. A full list pass reads every
#: session in the registry (11,719 on 2026-12-07), so the bound sits above
#: that, and a full cache drops one entry, never all of them: the old
#: ``clear()`` at 1,024 emptied the cache over and over inside one
#: ``state=all`` pass, and every archived row re-read its run state
#: (``prs.archived`` 21.6 of 26.3 s, claunch-xc4af).
CACHE_MAX = 32768


def clean(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    url = value.get("url") or value.get("pr_url")
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
        match = re.fullmatch(r"/([^/]+/[^/]+)/pull/([1-9][0-9]*)/?", parsed.path)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or not match:
            return None
        if parsed.username or parsed.password:
            return None
    except ValueError:
        return None
    out = {"url": url, "number": int(match[2]), "repo": f"{parsed.netloc}/{match[1]}"}
    for field in ("title", "branch", "base", "status", "source"):
        if isinstance(value.get(field), str) and value[field]:
            out[field] = value[field]
    draft = value.get("isDraft", value.get("draft"))
    if isinstance(draft, bool):
        out["draft"] = draft
    if isinstance(value.get("issues"), list):
        out["issues"] = [v for v in value["issues"] if isinstance(v, str)]
    # A v2 collection record stamps the push time (`at`) and its sequence
    # (`seq`); the PR page's date timeline reads `at`. Records written before
    # this kept neither, and the page shows those under "date unknown" rather
    # than inventing one.
    at = value.get("at")
    if isinstance(at, str) and at:
        out["at"] = at
    elif isinstance(at, (int, float)) and not isinstance(at, bool):
        # A v2 collection stamps its push time as epoch seconds (a float), and
        # the PR page reads `at` as a string (`at.slice(0, 10)`). Normalise the
        # number here to the same ISO-8601 UTC form ``utcnow()`` writes, so a
        # collection row and a wizard row sort and group together
        # (claunch-ijkge.4.1).
        try:
            out["at"] = datetime.fromtimestamp(at, timezone.utc).isoformat(
                timespec="seconds")
        except (OverflowError, OSError, ValueError):
            pass
    seq = value.get("seq")
    if isinstance(seq, int) and not isinstance(seq, bool):
        out["seq"] = seq
    return out


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def record(name: str, result: dict, request: dict) -> None:
    """Keep successful wizard results even when terminal delivery is disabled."""
    if not result.get("ok"):
        return
    row = clean({**(result.get("pr") or {}), "branch": result.get("branch"),
                 "base": result.get("base"), "title": request.get("title"),
                 "source": "PR wizard", "at": utcnow()})
    if row is None:
        return
    path = paths.session_dir(name) / "prs.json"
    with _lock:
        # A TTL read must not hide the row just written (claunch-yv8xm).
        for k in [k for k in _cache if k[2] == name]:
            _cache.pop(k, None)
        old = _read(path)
        rows = old if isinstance(old, list) else []
        rows = [r for r in rows if isinstance(r, dict) and r.get("url") != row["url"]]
        rows.append(row)
        with atomic.scratch(path) as tmp:
            tmp.write_text(json.dumps(rows), encoding="utf-8")
            atomic.replace(tmp, path)
    # The wizard already holds the title and the time. Copy them into the
    # shared cache so a poll reads them locally instead of asking ``gh`` for a
    # value that was in hand when the PR was opened. Best effort: the record
    # above is what this function promises.
    try:
        pr_stamps.record(row["url"], at=row.get("at"), title=row.get("title"))
    except OSError:
        pass


def sources(cwd: str, name: str, st: RunStore | None = None) -> list:
    """The files :func:`for_session` reads: a change to any of them is a
    change to its answer."""
    # The title cache is a source too: the background fill writes titles that
    # these rows show. :func:`for_session` applies it on every read instead
    # of signing its cache with it, so a write there re-reads no session.
    own = _record_files(cwd, name, st)
    return own[:1] + [pr_stamps.path()] + own[1:]


def _record_files(cwd: str, name: str, st: RunStore | None = None) -> list:
    """This session's own record files: the signature of a cached answer."""
    if st is None and cwd:
        st = RunStore(cwd, name)
    path = paths.session_dir(name) / "prs.json"
    return [path] + ([st.state_path, st.checkpoint_path] if st else [])


def _stamped(rows: list) -> list[dict]:
    """A fresh copy of ``rows`` with the title cache's values filled in,
    newest recorded first.

    Rows that carry an ``at`` sort by it, and rows written before the stamp
    existed keep their recorded order after them (the PR page puts those
    under "date unknown"). Local read only: polling never waits on the forge.
    """
    out = []
    for row in rows:
        row = dict(row)
        if "issues" in row:
            row["issues"] = list(row["issues"])
        for field, value in pr_stamps.stamp(row["url"]).items():
            row.setdefault(field, value)
        out.append(row)
    dated = [r for r in out if r.get("at")]
    undated = [r for r in out if not r.get("at")]
    dated.sort(key=lambda r: r["at"], reverse=True)
    return dated + undated


def for_session(cwd: str, name: str, ttl: float = 0.0) -> list[dict]:
    """Merge the wizard record and this session's own v2 PR collection.

    The signature includes the authoritative checkpoint, not just state.json
    (which is only a projection). Cache only the small public rows.

    ``ttl`` > 0 trusts a cached answer whose signature was verified less than
    ``ttl`` seconds ago and returns it without a stat (claunch-yv8xm): an
    archived row's record hardly changes, and the 4-5 stats cost 4.4 ms a row
    in the session list. An empty cache, and ``ttl`` 0, take the verified path.
    """
    path = paths.session_dir(name) / "prs.json"
    key = (str(path), cwd, name)
    if ttl > 0:
        with _lock:
            hit = _cache.get(key)
            fresh = hit and time.monotonic() - hit[2] < ttl
            if fresh:
                _cache.move_to_end(key)
        if fresh:
            return _stamped(hit[1])
    st = RunStore(cwd, name) if cwd else None
    # The files are fixed by the key, so the signature keeps only what moves.
    stamps = []
    for file in _record_files(cwd, name, st):
        try:
            stat = file.stat()
            stamps.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append(None)
    with _lock:
        hit = _cache.get(key)
        same = hit and hit[0] == stamps
        if same:
            _cache[key] = (hit[0], hit[1], time.monotonic())
            _cache.move_to_end(key)
    if same:
        # A cached list is never changed in place; _stamped copies it.
        return _stamped(hit[1])
    saved = _read(path)
    candidates = saved if isinstance(saved, list) else []
    try:
        state = st.load_state() if st and st.exists() else {}
    except (OSError, ValueError, StoreError):
        state = {}
    data = state.get("data") or {}
    landing = data.get("landing") or {}
    if isinstance(landing, dict):
        candidates.append({**landing, "source": "workflow"})
    collection = (state.get("collections") or {}).get("prs") or {}
    for row in collection.get("items") or []:
        if isinstance(row, dict):
            candidates.append({**row, "source": "workflow"})
    merged = {}
    for candidate in candidates:
        row = clean(candidate)
        if row:
            merged[row["url"]] = {**merged.get(row["url"], {}), **row}
    # Recorded order, latest first; :func:`_stamped` fills what the record
    # does not carry (a backfilled date, a title a ``gh`` pass learned) and
    # sorts, on every read, so the cache holds only this session's own rows.
    rows = list(reversed(list(merged.values())))
    with _lock:
        _cache[key] = (stamps, rows, time.monotonic())
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return _stamped(rows)
