"""The daemon's own LLM calls, metered: briefing, observer, search, Jev.

The Stats page's overview reads :mod:`metering`'s ledger, which holds one line
per request the routing shim forwarded -- a *session's* turns. The daemon also
calls models itself, outside any session and outside the shim (claunch-60y0d):

* ``briefing`` -- :func:`daemon.briefing.call_llm`, a session's dashboard card
  (and ``probe``, the Settings page's connection test);
* ``observer`` -- :func:`daemon.observer.complete`, one pass over a session;
* ``embedding`` / ``rerank`` -- :class:`daemon.rag.RagClient`, the search
  index (``index``) and a search's query (``query``);
* ``jev`` -- :func:`daemon.jev.system_one`, the QA nudge and megathread
  routing.

None of these reach the shim, so none of them are in the metering ledger, and
before this module nothing kept their counts except the observer's own
per-row meter. Each call now appends one line here: when, which feature and
purpose, which provider and model answered, which session it was about, and
the token counts the provider reported.

A call whose provider reported no usage (a Cohere rerank answers in search
units, a failed call answers nothing) is kept with ``reported: false`` and
no token figure. It counts as a call, never as zero tokens.

Files are one per local month (``llm-usage/YYYY-MM.jsonl``) so the widest
window the page offers (30 days) reads at most two files.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlsplit

from . import paths

log = logging.getLogger(__name__)

#: The features that write here, in the order the page lists them. ``ctxsum``
#: (the context summaries) was removed in claunch-29dda; it stays so the
#: ledger rows it wrote are still listed under their own name.
FEATURES = ("briefing", "observer", "embedding", "rerank", "jev", "ctxsum")

#: The windows the page offers, the same as :data:`statsboard.WINDOWS`.
WINDOWS: Dict[str, int] = {"today": 1, "week": 7, "month": 30}

#: The token parts kept per line, the same four the overview reports.
PARTS = ("input", "cache_read", "cache_write", "output")

_lock = threading.Lock()


def ledger_dir() -> Path:
    return paths.daemon_dir() / "llm-usage"


def _month_file(at: datetime) -> Path:
    return ledger_dir() / f"{at.strftime('%Y-%m')}.jsonl"


def _int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def parts_of(usage) -> Optional[Dict[str, int]]:
    """The four token parts out of a provider's ``usage`` object, or ``None``
    when it carries no token count at all.

    OpenAI counts the prompt whole with the cached part inside it
    (``prompt_tokens_details.cached_tokens``, or DeepSeek's
    ``prompt_cache_hit_tokens``), so the cached part is taken out of
    ``input``. Anthropic counts the three input-side quantities apart. An
    embeddings or rerank answer that reports only ``total_tokens`` is all
    input.
    """
    if not isinstance(usage, dict):
        return None
    if "input_tokens" in usage or "output_tokens" in usage:
        fresh = _int(usage.get("input_tokens"))
        cached = _int(usage.get("cache_read_input_tokens"))
        written = _int(usage.get("cache_creation_input_tokens"))
        output = _int(usage.get("output_tokens"))
    else:
        prompt = _int(usage.get("prompt_tokens"))
        details = usage.get("prompt_tokens_details")
        cached = _int(usage.get("prompt_cache_hit_tokens"))
        if cached is None and isinstance(details, dict):
            cached = _int(details.get("cached_tokens"))
        output = _int(usage.get("completion_tokens"))
        written = None
        fresh = None if prompt is None else max(0, prompt - (cached or 0))
        if prompt is None and output is None:
            fresh = _int(usage.get("total_tokens"))
    if fresh is None and output is None and cached is None and written is None:
        return None
    return {"input": fresh or 0, "cache_read": cached or 0,
            "cache_write": written or 0, "output": output or 0}


def host_of(url: str) -> str:
    try:
        return urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


def record(feature: str, *, provider: str = "", endpoint: str = "", model: str = "",
           session: str = "", purpose: str = "", usage=None, ok: bool = True,
           error: str = "", seconds: Optional[float] = None,
           at: Optional[float] = None, extra: bool = False) -> Optional[dict]:
    """Append one call to the ledger and return the line, never raising.

    ``provider`` is the provider name behind the profile the feature is
    configured with; a typed endpoint belongs to no provider, and its host
    names it instead. ``session`` is the session the call was about, empty
    when it was about none (an index pass over issues nobody owns, a
    connection test). ``extra`` marks a second or later share of one
    request (``record_shared``): it carries tokens but is not another call.
    """
    try:
        at = time.time() if at is None else float(at)
        parts = parts_of(usage)
        line = {
            # Floored: a rounded-up stamp could land after a "now" read a
            # moment later and fall outside a window that should hold it.
            "ts": math.floor(at * 1000) / 1000,
            "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
            "feature": str(feature),
            "purpose": str(purpose or ""),
            "provider": str(provider or "") or host_of(endpoint) or "unknown",
            "model": str(model or ""),
            "session": str(session or ""),
            "ok": bool(ok),
            "reported": parts is not None,
        }
        if extra:
            line["extra"] = True
        if parts is not None:
            line.update(parts)
            line["total"] = sum(parts.values())
        if error:
            line["error"] = str(error)[:200]
        if seconds is not None:
            line["ms"] = int(seconds * 1000)
        path = _month_file(datetime.fromtimestamp(at).astimezone())
        text = json.dumps(line, ensure_ascii=False) + "\n"
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(text)
        return line
    except Exception:  # metering must never fail the call it meters
        log.warning("llm usage record failed", exc_info=True)
        return None


def split_usage(usage, weights: List[int]) -> List[Optional[dict]]:
    """One request's ``usage`` shared out over its inputs by ``weights``.

    An embeddings request carries many documents, often of different
    sessions, and the provider reports one count for the request. Each
    input's share is proportional to its weight (its length in characters);
    the remainder of the integer division goes to the last share so the
    shares sum to the reported count.
    """
    parts = parts_of(usage)
    if parts is None:
        return [None for _ in weights]
    ws = [max(0, w) for w in weights]
    if not sum(ws):
        ws = [1 for _ in weights]
    whole = sum(ws)
    out: List[dict] = []
    spent = {k: 0 for k in PARTS}
    for i, w in enumerate(ws):
        share = {}
        for k in PARTS:
            if i == len(ws) - 1:
                share[k] = parts[k] - spent[k]
            else:
                share[k] = parts[k] * w // whole
                spent[k] += share[k]
        out.append({"input_tokens": share["input"], "output_tokens": share["output"],
                    "cache_read_input_tokens": share["cache_read"],
                    "cache_creation_input_tokens": share["cache_write"]})
    return out


def record_shared(feature: str, owners: List[str], weights: List[int], usage, **kw) -> None:
    """Record one request whose inputs belong to several sessions: one line
    per owner, carrying that owner's share of ``usage``. Inputs of the same
    owner are summed first, so a request is at most one line per session.
    Every line after the first is marked ``extra`` so the request still
    counts as one call (and one error) everywhere but in its sessions' rows."""
    grouped: Dict[str, int] = {}
    for owner, w in zip(owners, weights):
        grouped[owner or ""] = grouped.get(owner or "", 0) + max(0, w)
    names = list(grouped)
    shares = split_usage(usage, [grouped[n] for n in names])
    for i, (name, share) in enumerate(zip(names, shares)):
        record(feature, session=name, usage=share, extra=i > 0, **kw)


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #
def _months(start: datetime, end: datetime) -> List[str]:
    out, cur = [], start.replace(day=1)
    while cur <= end:
        out.append(cur.strftime("%Y-%m"))
        cur = (cur + timedelta(days=32)).replace(day=1)
    return out


def load(start: float, end: float, zone: Optional[tzinfo] = None) -> List[dict]:
    """Every line stamped in ``[start, end]``, oldest file first."""
    lo = datetime.fromtimestamp(start, zone).astimezone()
    hi = datetime.fromtimestamp(end, zone).astimezone()
    out: List[dict] = []
    for month in _months(lo, hi):
        path = ledger_dir() / f"{month}.jsonl"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue  # a torn write at the tail
            ts = line.get("ts") if isinstance(line, dict) else None
            if isinstance(ts, (int, float)) and start <= ts <= end:
                out.append(line)
    return out


def ledger_since() -> str:
    """The first day the ledger holds, or ``""`` when it holds nothing."""
    try:
        files = sorted(p for p in ledger_dir().glob("*.jsonl"))
    except OSError:
        return ""
    for path in files:
        try:
            with path.open(encoding="utf-8") as fh:
                first = json.loads(fh.readline() or "null")
        except (OSError, ValueError):
            continue
        if isinstance(first, dict) and first.get("at"):
            return str(first["at"])[:10]
    return ""


# --------------------------------------------------------------------------- #
# summing
#
# A window's figures are sums over its lines, so they are summed once per
# distinct (day, feature, purpose, provider, model, session) -- a *cell* --
# and every row of the page (a feature, a provider's model, a session, a day)
# is a sum of cells. Before claunch-cuc7d each session row re-read every line
# of the window: with 4,571 sessions and 28,925 lines in one day that was 24 s
# of the request's 42 s, and the 30-day window did not finish.
# --------------------------------------------------------------------------- #
#: A cell's slots. ``*_ONE`` count a request once (an ``extra`` share of it is
#: not another call); ``*_ALL`` count every line, which is what a session's row
#: counts (each session took part in that one request).
(_CALLS_ONE, _CALLS_ALL, _ERR_ONE, _ERR_ALL, _UNREP_ONE, _UNREP_ALL,
 _IN, _CR, _CW, _OUT, _TOTAL, _LAST) = range(12)


def _cell() -> list:
    return [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ""]


def _fold_line(cell: list, line: dict) -> None:
    extra = bool(line.get("extra"))
    failed = not line.get("ok", True)
    reported = bool(line.get("reported"))
    cell[_CALLS_ALL] += 1
    if failed:
        cell[_ERR_ALL] += 1
    if not reported:
        cell[_UNREP_ALL] += 1
    if not extra:
        cell[_CALLS_ONE] += 1
        if failed:
            cell[_ERR_ONE] += 1
        if not reported:
            cell[_UNREP_ONE] += 1
    if reported:
        cell[_IN] += int(line.get("input") or 0)
        cell[_CR] += int(line.get("cache_read") or 0)
        cell[_CW] += int(line.get("cache_write") or 0)
        cell[_OUT] += int(line.get("output") or 0)
        cell[_TOTAL] += int(line.get("total") or 0)
    at = str(line.get("at") or "")
    if at > cell[_LAST]:
        cell[_LAST] = at


def _key(line: dict, day: str) -> tuple:
    return (day, str(line.get("feature") or ""), str(line.get("purpose") or ""),
            str(line.get("provider") or ""), str(line.get("model") or ""),
            str(line.get("session") or ""))


class _Days:
    """The local date of a stamp, remembering the last day's bounds: ledger
    lines come in time order, so nearly every line falls in the day before
    it and costs no ``datetime`` call."""

    def __init__(self, zone: Optional[tzinfo] = None):
        self.zone = zone
        self.lo = self.hi = 0.0
        self.label = ""

    def __call__(self, ts: float) -> str:
        if not (self.lo <= ts < self.hi):
            day = datetime.fromtimestamp(ts, self.zone).date()
            # Both bounds come from the calendar date. Shifting the instant's
            # own offset to midnight is wrong on a DST change day: with
            # zone=None astimezone() yields a fixed offset, so the change day's
            # midnight was placed an hour off (review of claunch-cuc7d).
            self.lo = self._midnight(day)
            self.hi = self._midnight(day + timedelta(days=1))
            self.label = day.strftime("%Y-%m-%d")
        return self.label

    def _midnight(self, day) -> float:
        if self.zone is None:
            return time.mktime((day.year, day.month, day.day, 0, 0, 0, 0, 0, -1))
        return datetime(day.year, day.month, day.day, tzinfo=self.zone).timestamp()


def fold(lines: Iterable[dict], zone: Optional[tzinfo] = None) -> Dict[tuple, list]:
    """``lines`` summed into cells keyed by (day, feature, purpose, provider,
    model, session)."""
    cells: Dict[tuple, list] = {}
    day_of = _Days(zone)
    for line in lines:
        ts = line.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        key = _key(line, day_of(ts))
        cell = cells.get(key)
        if cell is None:
            cell = cells[key] = _cell()
        _fold_line(cell, line)
    return cells


class _Ledger:
    """One month file read incrementally into cells (claunch-cuc7d).

    The ledger is append-only, so a read keeps the byte offset it reached and
    the next read parses only what was appended since. A line not yet ended by
    a newline (a write in progress) is left for the next read. A file that got
    shorter or was replaced (another inode) is read again from the start."""

    def __init__(self, path: Path, zone: Optional[tzinfo] = None):
        self.path = path
        self.zone = zone
        self.ino: Optional[int] = None
        self.offset = 0
        self.max_ts = 0.0
        self.cells: Dict[tuple, list] = {}
        self._days = _Days(zone)

    def _reset(self, ino: Optional[int]) -> None:
        self.ino, self.offset, self.max_ts, self.cells = ino, 0, 0.0, {}

    def refresh(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self._reset(None)
            return
        if st.st_ino != self.ino or st.st_size < self.offset:
            self._reset(st.st_ino)
        if st.st_size == self.offset:
            return
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        cells, day_of = self.cells, self._days
        for raw in chunk[:end].split(b"\n"):
            try:
                line = json.loads(raw)
            except ValueError:
                continue  # a torn write in the middle of the file
            if not isinstance(line, dict):
                continue
            ts = line.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            if ts > self.max_ts:
                self.max_ts = ts
            key = _key(line, day_of(ts))
            cell = cells.get(key)
            if cell is None:
                cell = cells[key] = _cell()
            _fold_line(cell, line)


_ledgers: Dict[str, _Ledger] = {}
_ledgers_lock = threading.Lock()


def _cached_cells(start: float, end: float, days: List[str]) -> Optional[Dict[tuple, list]]:
    """The cells of the days ``days`` from the incremental reader, or
    ``None`` when the window cannot be answered from whole days: a line
    stamped after ``end`` (``now`` set in the past) would be counted."""
    lo = datetime.fromtimestamp(start).astimezone()
    hi = datetime.fromtimestamp(end).astimezone()
    wanted = set(days)
    out: Dict[tuple, list] = {}
    for month in _months(lo, hi):
        path = ledger_dir() / f"{month}.jsonl"
        name = str(path)
        ledger = _ledgers.get(name)
        if ledger is None:
            ledger = _ledgers[name] = _Ledger(path)
        ledger.refresh()
        if ledger.max_ts > end:
            return None
        for key, cell in ledger.cells.items():
            if key[0] in wanted:
                out[key] = cell
    return out



class _ProviderTail:
    """One month file read incrementally, keeping only one provider's lines
    (claunch-8jcu5.1).

    A usage card reads a single account's calls line by line -- it splits them
    into its own windows, counts refused statuses and prices each model -- so
    the per-day cells of :class:`_Ledger` cannot answer it, and reading the
    whole month with :func:`load` parses every feature's lines (embedding
    calls are nearly all of them) on every read. This keeps the byte offset it
    reached, as :class:`_Ledger` does, and looks for the provider's name in the
    raw bytes before parsing a line: :func:`record` writes ``json.dumps`` with
    its default separators, so a line of that provider carries the exact bytes
    ``"provider": "<name>"`` (the closing quote keeps ``og`` from matching
    ``og-2``; a quote inside another field's value is escaped, so it cannot
    form those bytes). A parsed line is still checked by value."""

    def __init__(self, path: Path, provider: str):
        self.path = path
        self.provider = provider
        self.needle = ('"provider": ' + json.dumps(provider, ensure_ascii=False)).encode("utf-8")
        self.ino: Optional[int] = None
        self.offset = 0
        self.lines: List[dict] = []

    def _reset(self, ino: Optional[int]) -> None:
        self.ino, self.offset, self.lines = ino, 0, []

    def refresh(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self._reset(None)
            return
        if st.st_ino != self.ino or st.st_size < self.offset:
            self._reset(st.st_ino)
        if st.st_size == self.offset:
            return
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        needle, provider = self.needle, self.provider
        for raw in chunk[:end].split(b"\n"):
            if needle not in raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue  # a torn write in the middle of the file
            if not isinstance(line, dict) or str(line.get("provider") or "") != provider:
                continue
            if isinstance(line.get("ts"), (int, float)):
                self.lines.append(line)


_tails: Dict[tuple, _ProviderTail] = {}
_tails_lock = threading.Lock()


def provider_lines(provider: str, start: float, end: float) -> List[dict]:
    """The lines of ``provider`` stamped in ``[start, end]``, oldest file
    first -- :func:`load` narrowed to one provider, read incrementally.

    The lines are the reader's own dicts; a caller does not change them."""
    lo = datetime.fromtimestamp(start).astimezone()
    hi = datetime.fromtimestamp(end).astimezone()
    out: List[dict] = []
    with _tails_lock:
        for month in _months(lo, hi):
            path = ledger_dir() / f"{month}.jsonl"
            key = (str(path), provider)
            tail = _tails.get(key)
            if tail is None:
                tail = _tails[key] = _ProviderTail(path, provider)
            tail.refresh()
            out.extend(line for line in tail.lines if start <= line["ts"] <= end)
    return out

def _blank() -> dict:
    return {"calls": 0, "errors": 0, "unreported": 0, "total": 0,
            **{k: 0 for k in PARTS},
            "cost": 0.0, "priced_tokens": 0, "unpriced_tokens": 0}


def _rate_row(rates) -> Optional[dict]:
    return rates if isinstance(rates, dict) and not any(
        isinstance(v, dict) for v in rates.values()) else None


def rate_for(prices, provider: str, model: str) -> Optional[dict]:
    """The per-1M-token rates for ``model`` from the Settings price table
    (``daemon.model_prices``), or ``None`` when the table has no row for it.

    The same order as ``model_prices.rate_for`` (claunch-grs01.2 CONTRACT):
    the provider's row (``{provider: {model: {input, ...}}}``), then the
    ``'*'`` row, then a row keyed by model id at the top -- the older flat
    form, which that contract reads as ``'*'``."""
    if not isinstance(prices, dict) or not model:
        return None
    for key in ([provider] if provider else []) + ["*"]:
        nested = prices.get(key)
        if isinstance(nested, dict) and _rate_row(nested) is None:
            row = _rate_row(nested.get(model))
            if row is not None:
                return row
    return _rate_row(prices.get(model))


def _rate(rates: dict, key: str) -> float:
    try:
        v = float(rates.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v >= 0 else 0.0


def line_cost(line: dict, rates: Optional[dict]) -> Optional[float]:
    """What one ledger line costs at ``rates``, the same sum as the
    dashboard's ``readingCost``: a rate left unset counts as 0, except cache
    write, which falls back to the input rate (most providers bill a cache
    write as plain input)."""
    if rates is None or not line.get("reported"):
        return None
    write = rates.get("cache_write")
    write_rate = _rate(rates, "input") if write is None or write == "" else _rate(rates, "cache_write")
    return (_rate(rates, "input") * int(line.get("input") or 0)
            + _rate(rates, "cache_read") * int(line.get("cache_read") or 0)
            + write_rate * int(line.get("cache_write") or 0)
            + _rate(rates, "output") * int(line.get("output") or 0)) / 1e6


def _cell_cost(cell: list, rates: Optional[dict]) -> Optional[float]:
    """A cell's cost at ``rates``: :func:`line_cost` is linear in the token
    parts, so the cost of a cell's summed parts is the sum of its lines'."""
    if rates is None:
        return None
    return line_cost({"reported": True, "input": cell[_IN], "cache_read": cell[_CR],
                      "cache_write": cell[_CW], "output": cell[_OUT]}, rates)


def _add_cell(acc: dict, cell: list, cost: Optional[float], every: bool) -> None:
    """Add ``cell`` to ``acc``. An ``extra`` share of a request adds its
    tokens but not another call, unless ``every`` (a per-session row, where
    each of the request's sessions took part in that one call)."""
    if every:
        acc["calls"] += cell[_CALLS_ALL]
        acc["errors"] += cell[_ERR_ALL]
        acc["unreported"] += cell[_UNREP_ALL]
    else:
        acc["calls"] += cell[_CALLS_ONE]
        acc["errors"] += cell[_ERR_ONE]
        acc["unreported"] += cell[_UNREP_ONE]
    acc["input"] += cell[_IN]
    acc["cache_read"] += cell[_CR]
    acc["cache_write"] += cell[_CW]
    acc["output"] += cell[_OUT]
    total = cell[_TOTAL]
    acc["total"] += total
    if cost is None:
        acc["unpriced_tokens"] += total
    else:
        acc["cost"] += cost
        acc["priced_tokens"] += total


def _ordered(groups: Dict[str, dict], name: str, order=None) -> List[dict]:
    rows = [{name: k, **v} for k, v in groups.items()]
    if order:
        rank = {f: i for i, f in enumerate(order)}
        rows.sort(key=lambda r: (rank.get(r[name], len(rank)), r[name]))
    else:
        rows.sort(key=lambda r: (-r["total"], -r["calls"], r[name]))
    return rows


def priced(lines: List[dict], prices) -> List[dict]:
    """``lines`` with each one's ``cost`` at the Settings price table
    (``None`` where its model has no row there, or it reported no tokens)."""
    return [{**l, "cost": line_cost(l, rate_for(prices, str(l.get("provider") or ""),
                                                str(l.get("model") or "")))}
            for l in lines]


#: The most session rows one answer carries (claunch-cuc7d): a day of search
#: indexing touches thousands of sessions, and the page drew every one of them
#: on each 30-second poll. ``sessions_total`` keeps the full count.
SESSION_ROWS = 200


def _summarize_cells(cells: Dict[tuple, list], days: List[str], prices=None,
                     every_all: bool = False) -> dict:
    """The window's sums from its cells: overall, per feature (with its
    purposes), per provider (with its models and features), per session
    (with its features and providers) and per day. ``every_all`` counts every
    line as a call everywhere -- one session's view, where each shared
    request it took part in is a call."""
    totals = _blank()
    features: Dict[str, dict] = {}
    purposes: Dict[str, Dict[str, dict]] = {}
    providers: Dict[str, dict] = {}
    models: Dict[str, Dict[str, dict]] = {}
    prov_features: Dict[str, Dict[str, dict]] = {}
    sessions: Dict[str, dict] = {}
    sess_features: Dict[str, Dict[str, dict]] = {}
    sess_providers: Dict[str, set] = {}
    sess_last: Dict[str, str] = {}
    by_day: Dict[str, dict] = {d: {"day": d, **_blank(), "features": {}} for d in days}
    rates_of: Dict[tuple, Optional[dict]] = {}
    for key, cell in cells.items():
        day, feat, purpose, prov, model, sess = key
        pm = (prov, model)
        if pm not in rates_of:
            rates_of[pm] = rate_for(prices, prov, model)
        cost = _cell_cost(cell, rates_of[pm])
        one = every_all
        _add_cell(totals, cell, cost, one)
        _add_cell(features.get(feat) or features.setdefault(feat, _blank()), cell, cost, one)
        bucket = purposes.setdefault(feat, {})
        _add_cell(bucket.get(purpose) or bucket.setdefault(purpose, _blank()), cell, cost, one)
        _add_cell(providers.get(prov) or providers.setdefault(prov, _blank()), cell, cost, one)
        bucket = models.setdefault(prov, {})
        _add_cell(bucket.get(model) or bucket.setdefault(model, _blank()), cell, cost, one)
        bucket = prov_features.setdefault(prov, {})
        _add_cell(bucket.get(feat) or bucket.setdefault(feat, _blank()), cell, cost, one)
        _add_cell(sessions.get(sess) or sessions.setdefault(sess, _blank()), cell, cost, True)
        bucket = sess_features.setdefault(sess, {})
        _add_cell(bucket.get(feat) or bucket.setdefault(feat, _blank()), cell, cost, True)
        sess_providers.setdefault(sess, set()).add(prov)
        if cell[_LAST] > sess_last.get(sess, ""):
            sess_last[sess] = cell[_LAST]
        row = by_day.get(day)
        if row is not None:
            _add_cell(row, cell, cost, one)
            row["features"][feat] = row["features"].get(feat, 0) + cell[_TOTAL]
    feature_rows = _ordered(features, "feature", FEATURES)
    for row in feature_rows:
        row["purposes"] = _ordered(purposes[row["feature"]], "purpose")
    provider_rows = _ordered(providers, "provider")
    for row in provider_rows:
        row["models"] = _ordered(models[row["provider"]], "model")
        row["features"] = _ordered(prov_features[row["provider"]], "feature", FEATURES)
    session_rows = _ordered(sessions, "session")
    for row in session_rows:
        name = row["session"]
        row["features"] = _ordered(sess_features[name], "feature", FEATURES)
        row["providers"] = sorted(sess_providers[name])
        row["last_at"] = sess_last.get(name, "")
    return {"totals": totals, "features": feature_rows, "providers": provider_rows,
            "sessions": session_rows, "days": list(by_day.values())}


def summarize(lines: List[dict], days: List[str], zone: Optional[tzinfo] = None,
              prices=None) -> dict:
    """The window's sums over ``lines``: overall, per feature (with its
    purposes), per provider (with its models and features), per session (with
    its features and providers) and per day. Each row's ``cost`` is estimated
    from ``prices`` (the Settings price table); ``priced_tokens`` /
    ``unpriced_tokens`` say how much of a row's total the cost covers."""
    return _summarize_cells(fold(lines, zone), days, prices)


def window_bounds(window: str, now: Optional[float] = None,
                  zone: Optional[tzinfo] = None):
    """``(start, end, days)``: local midnight ``days - 1`` ago, now, and the
    local dates between them -- the same whole-day windows as the overview."""
    if window not in WINDOWS:
        raise ValueError(f"window must be one of: {', '.join(WINDOWS)}")
    now = time.time() if now is None else now
    here = datetime.fromtimestamp(now, zone).astimezone(zone)
    first = (here - timedelta(days=WINDOWS[window] - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    days = []
    cur = first.date()
    while cur <= here.date():
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return first.timestamp(), now, days


def _narrow(cells: Dict[tuple, list], provider: str, session: str) -> Dict[tuple, list]:
    if provider:
        cells = {k: c for k, c in cells.items() if k[3] == provider}
    if session:
        cells = {k: c for k, c in cells.items() if k[5] == session}
    return cells


def overview(window: str = "today", *, provider: str = "", session: str = "",
             now: Optional[float] = None, zone: Optional[tzinfo] = None,
             prices=None, currency: str = "$") -> dict:
    """The Stats page's embedded-LLM section for one window.

    ``provider`` / ``session`` narrow every figure to that provider's or that
    session's calls; ``all_providers`` keeps the unnarrowed provider list so
    the page's strip still offers the others. ``prices`` is the Settings
    price table (``daemon.model_prices``): each row's ``cost`` is estimated
    from it, in ``currency``. ``sessions`` holds the first
    :data:`SESSION_ROWS` session rows; ``sessions_total`` counts them all.

    The local-zone answer (``zone`` left out, the daemon's case) is summed
    from the incremental reader's cells, so a poll parses only the lines
    written since the last one. A ``now`` earlier than the ledger's last
    line, or an explicit ``zone``, reads the window's lines afresh.
    """
    start, end, days = window_bounds(window, now, zone)
    cells = None
    if zone is None:
        with _ledgers_lock:
            cells = _cached_cells(start, end, days)
            if cells is not None:
                # Copied: the summing below runs outside the lock while
                # another poll may be adding to these cells.
                cells = {k: list(c) for k, c in cells.items()}
    if cells is None:
        cells = fold(load(start, end, zone), zone)
    every = _summarize_cells(cells, [], prices)["providers"]
    summary = _summarize_cells(_narrow(cells, provider, session), days, prices,
                               every_all=bool(session))
    rows = summary["sessions"]
    summary["sessions_total"] = len(rows)
    summary["sessions"] = rows[:SESSION_ROWS]
    zone_name = datetime.fromtimestamp(end, zone).astimezone(zone).tzname() or ""
    return {
        "window": window,
        "provider": provider,
        "session": session,
        "since": datetime.fromtimestamp(start, zone).astimezone(zone).isoformat(timespec="seconds"),
        "until": datetime.fromtimestamp(end, zone).astimezone(zone).isoformat(timespec="seconds"),
        "zone": zone_name,
        "ledger_since": ledger_since(),
        "currency": currency or "$",
        "all_providers": [{"provider": r["provider"], "total": r["total"],
                           "calls": r["calls"]} for r in every],
        **summary,
    }
