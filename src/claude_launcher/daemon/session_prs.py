"""Recorded PRs belonging to one session, without network calls during polling."""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .. import atomic
from ..cflow2.store import RunStore, StoreError, utcnow
from . import paths, pr_stamps

_cache: dict = {}
_lock = threading.RLock()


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
    if st is None and cwd:
        st = RunStore(cwd, name)
    path = paths.session_dir(name) / "prs.json"
    # The title cache is a source too: the background fill writes titles that
    # these rows show, and a stale copy would keep hiding them.
    return [path, pr_stamps.path()] + ([st.state_path, st.checkpoint_path] if st else [])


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
            if hit and time.monotonic() - hit[2] < ttl:
                return copy.deepcopy(hit[1])
    st = RunStore(cwd, name) if cwd else None
    files = sources(cwd, name, st)
    stamps = []
    for file in files:
        try:
            stat = file.stat()
            stamps.append((str(file), stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append((str(file), None, None))
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] == stamps:
            _cache[key] = (hit[0], hit[1], time.monotonic())
            return copy.deepcopy(hit[1])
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
    # Fill what the record does not carry from the local sidecar cache: the
    # date a journal backfill recovered, and a title a background ``gh`` pass
    # learned. Local read only — polling never waits on the forge for this.
    for row in merged.values():
        for field, value in pr_stamps.stamp(row["url"]).items():
            row.setdefault(field, value)
    # Newest recorded first: rows that carry a collection `at` sort by it,
    # and rows written before the stamp existed keep the old reversed order
    # after them (the PR page puts those under "date unknown").
    rows = list(reversed(list(merged.values())))
    dated = [r for r in rows if r.get("at")]
    undated = [r for r in rows if not r.get("at")]
    dated.sort(key=lambda r: r["at"], reverse=True)
    rows = dated + undated
    with _lock:
        # Bound the cache when sessions are removed from the daemon.
        if len(_cache) >= 1024:
            _cache.clear()
        _cache[key] = (stamps, rows, time.monotonic())
    return copy.deepcopy(rows)
