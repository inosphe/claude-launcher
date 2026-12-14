"""Semantic search over the board and the fleet: an embedding index plus an
optional reranker, behind ``GET /api/search`` and ``claunch search``.

Two corpora are indexed. The **board** (one index per board, and a board is
a workspace's):
every issue's title, labels and description, chunked so a long write-up
matches on any of its parts. The **fleet** (one index per daemon): every
session's opening task, identity, linked issue and the cached briefing, so
"which session is working on X" is a query rather than a scroll.

The pipeline is retrieve-then-rerank. Unified search also retrieves BM25
title/body hits and fuses source ranks before optional reranking. An issue's
description and comments consume one candidate and one displayed result.
A query is embedded once, ranked by
cosine against every stored vector (they are unit vectors, so a dot product
is the cosine), the top ``candidates`` are widened with lexical hits (an id
or title containing every query word — the one thing an embedding is worse
at than ``grep``), and the best ``rerank_top`` of those are handed to the
reranker when one is configured. Vector ranking alone answers in one
embeddings call; the reranker costs about a quarter second per document on
the measured endpoint, which is why it scores a dozen and not the board.

Indexes are machine-local derived data under ``<daemon dir>/rag/`` — the same
rule the briefing cache (``sessions/<name>/briefing.json``) follows: ``~/.claude-launcher/.claunch.yaml`` carries configuration and
is synced, this directory carries what a reindex can rebuild and is not. Each
corpus is a zvec collection (``<key>.zvec/``, or ``<key>.<model-key>.zvec/``
while a preset is active) beside a small sidecar
(``<key>.meta.json``) holding the model, width and signature it was built
under. The ``model-key`` half is the store's identity: two presets that reach
the same real model through different providers or name aliases share one
collection by sharing one ``model_key``, so switching between them reuses the
vectors instead of embedding the corpus again (claunch-7m5v8). Which model
answers is recorded in ``active.json`` under the same directory, rewritten
whenever the resolved selection changes. Each entry remembers a content hash,
so a sync embeds only what changed
since the last one; a full first index of a 778-issue board was measured at
10-12 minutes and an incremental one at a second or two per changed issue,
which is why syncing is a background task and a search reports how much of the
corpus it covered rather than waiting for all of it. Backfill requests are
paced by ``rate_limit`` — a sliding window of five minutes the configured
number of embedding requests may carry — so a corpus catch-up does not land
on the endpoint as one burst (query embeddings are never delayed by it).

A collection holds an exclusive lock on its directory — it refuses a second
open even for reading — so one process at a time owns an index. That is the
daemon; ``claunch search`` reaches the same index through the daemon's API
rather than opening it. Anything else that needs the files (the migration in
``tools/migrate_rag_index.py``) runs with the daemon stopped.

The index follows its corpora rather than waiting for a search. Producers
call :meth:`RagService.enqueue` when something changed — the daemon's own
board writes (``Board.br``, through its write hooks), a watcher that stats
each known board's database and exported JSONL for the writes ``claunch
beads`` makes without the daemon, and the session registry and briefing cache whenever they
persist — and one consumer task drains the queue, one corpus at a time. A key
already waiting is joined, not queued twice; a key that arrives while its own
sync is running is queued for one more pass, so a change that landed mid-sync
is not lost. Every pass is the same content-hash diff, so a corpus synced five
times over embeds each changed document once.

Configuration is the ``rag:`` block (``store.rag_config``); its ``source``
says whether the endpoint and key are typed into the block (``custom``) or
come from a claunch profile's backend (``profile``). A block may instead point
``preset:`` at one of its ``presets:`` — saved connections under an id —
and the named preset's fields are then the connection in force; its
``model_key``, explicit or derived from its ``embedding_model``, decides
which store a corpus opens. An empty api key
means the feature is off: every producer is a no-op and the queue stays empty
until the block is filled in, at which point the watcher's next tick catches
up. The key leaves this module only as the ``Authorization`` header of the
endpoint call — never in an error message, never in status.

A ``profile`` source also carries that profile's provider name, so the calls
follow the provider's request-header rules (:func:`request_headers`, the same
:mod:`claude_launcher.routing` functions the shim and the briefing call use):
the indexer reaches the upstream with no shim in its path, and an upstream
that refuses a request without its own session header rejects every sync.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
from array import array
from collections import OrderedDict
from datetime import datetime, timezone
from itertools import compress
from operator import attrgetter, is_not
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

import aiohttp

from .. import atomic, beads_db, cli_beads, routing, store
from . import llm_usage, paths, pools, search_keywords

from .. import tls as _tls

#: An SSL context that verifies against the OS's own trust store (Windows
#: SChannel, macOS Security framework, OpenSSL's default store on Linux)
#: instead of OpenSSL's own chain validation. A corporate TLS-inspection
#: root already trusted by the OS can still fail OpenSSL's stricter X.509
#: checks (observed: "Basic Constraints of CA cert not marked critical") even
#: after ``ssl.create_default_context()`` loads that same root from the OS
#: store — loading the cert is not the same as using the OS's own validator.
#: ``None`` when ``truststore`` is unavailable, in which case callers fall
#: back to aiohttp's default (``ssl.create_default_context()``).
_OS_TRUST_CONTEXT = _tls.truststore_context()

log = logging.getLogger("claunch.daemon.rag")

#: Text handed to the embedder per chunk, in characters. About 1000-1500
#: tokens of mixed Korean and English, well under the endpoint's 40960-token
#: window; small enough that a 30 KB issue is eight chunks, not one vector
#: that averages everything it said.
CHUNK_CHARS = 3000
#: A document contributes at most this many chunks. The board's longest
#: description was 32037 characters; past this cap the tail is a merge log
#: nobody searches for.
MAX_CHUNKS = 8
#: What the reranker reads per candidate: the title and this much of the
#: body. Its cost is per token, and the vector stage already decided the
#: candidate is about the query; the reranker settles the order.
RERANK_CHARS = 600
#: What a search result carries as its excerpt.
EXCERPT_CHARS = 240
#: Query embeddings kept for reuse. The endpoint measured 6-11 s to embed one
#: query, and the same text under the same endpoint and model always returns
#: the same vector, so a repeated search (a re-opened modal, a refined filter,
#: the same question from two sessions) skips that call. Small on purpose: the
#: entry is a vector per query, and the corpus's own vectors live in the index.
QUERY_CACHE = 64
#: Index file format version; a file of another version is rebuilt.
FORMAT = 1

#: zvec refuses a write batch larger than this.
WRITE_BATCH = 1000

#: The name every collection carries inside its own directory.
COLLECTION = "index"

#: How many segment directories a collection may carry before a pass merges
#: them.
#:
#: zvec writes into one segment at a time and only merges segments when
#: ``Collection.optimize`` asks it to; the daemon never asked, so the live
#: indexes had grown to 122 (sessions), 104 (unified), 62 and 24 segments on
#: 2026-11-12 while the sessions corpus held 3,426 documents (claunch-4rie4).
#: Every segment reserves its vector files at a fixed size, so the count is
#: what an open, a close and a backup actually pay for: that sessions
#: collection measured 4.7 GB apparent / 2.3 GB on disk and merged to 2
#: segments / 38 MB in 3.9 s. A merge starts only past this many segments so
#: a small corpus never pays for one.
COMPACT_AT_SEGMENTS = 24

#: How many files a collection's segments may hold before a pass merges them.
#:
#: Every flush adds two files to the segment being written
#: (``scalar.<n>.ipc`` and ``embedding.index.<n>.proxima``), and an open
#: collection keeps each of them open. The segment count does not see that:
#: on 2026-12-14 the unified collection carried 21 segments, under
#: ``COMPACT_AT_SEGMENTS``, with 16,522 files in them, and the daemon held
#: 19,244 descriptors, all but about 200 of them these files. A descriptor
#: past 1023 is what ``select()`` refuses (claunch-qc7oq). A merge leaves a
#: segment with a handful of files, and the unified collection added about
#: 440 files in 2.5 hours, so this bound asks for a merge a few times a day.
#:
#: Measured on zvec 0.7.0 (claunch-a90re, a scratch collection of 16-wide
#: vectors): ``optimize`` on the collection object the daemon keeps open
#: closes the descriptors of the files it merges away -- 610 descriptors to
#: 210 with no reopen. It merges only when two or more segments hold rows:
#: with every row in the one segment being written, ``optimize`` starts a new
#: empty segment and leaves the full one as it was (400 files before and
#: after, three calls in a row and a reopen alike). The next flush lands in
#: the new segment, so the next pass merges both. The ``idmap.0`` directory
#: also gained a descriptor per flush there and ``optimize`` left it alone; it
#: is not counted here, and on the live daemon it held about 17 files.
COMPACT_AT_FILES = 2000

#: How long shutdown lets a cancelled pass, an in-flight open and a
#: collection close finish before it abandons them.
#:
#: Each of the three can sit in disk I/O, and on 2026-11-12 one restart spent
#: 121.3 s in this hook while the disk was 100% busy (claunch-4rie4). The
#: successor is spawned only after the hook returns, so the wait is the
#: restart's outage; the budgets bound it. Anything abandoned is logged with
#: the stage that took the time, and the process exits anyway -- a lock a
#: close did not release is released when the process ends.
SHUTDOWN_TASK_WAIT = 5.0
SHUTDOWN_OPEN_WAIT = 10.0
SHUTDOWN_CLOSE_WAIT = 15.0

#: A shutdown at least this long is named in the log with each stage's time.
#: Without it the hook's 121.3 s was one line and the stage stayed unknown.
SHUTDOWN_LOG_AT = 1.0


def _zvec():
    """The zvec module, or a RagError naming what is missing.

    The import is deferred rather than top-level so a daemon whose
    environment predates this dependency still starts, answers everything
    else, and fails only where a vector index is actually touched.
    """
    try:
        import zvec
    except ImportError as exc:  # pragma: no cover - dependency present in CI
        raise RagError(
            "rag: zvec is not installed (pip install zvec, or reinstall this package)"
        ) from exc
    return zvec


class RagError(Exception):
    """The endpoint call failed (transport, HTTP status, or an unusable body)."""


# --------------------------------------------------------------------------- #
# vectors
# --------------------------------------------------------------------------- #
def unit(values: Iterable[float]) -> array:
    """The vector as a unit-length float32 array (a zero vector stays zero)."""
    vec = array("f", values)
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0 and abs(norm - 1.0) > 1e-4:
        vec = array("f", (x / norm for x in vec))
    return vec


def _decode(text: str) -> array:
    """One vector out of the JSON layout the index used before zvec.

    Nothing in the search path calls this any more. It stays because
    ``tools/migrate_rag_index.py`` reads those old files, and it is the only
    thing that knows how they were written.
    """
    vec = array("f")
    vec.frombytes(base64.b64decode(text))
    if sys.byteorder != "little":
        vec.byteswap()
    return vec


# --------------------------------------------------------------------------- #
# the endpoint
# --------------------------------------------------------------------------- #
#: The session id this caller sends a provider's required session header
#: under: a fixed mark for the semantic-search feature, not the name of any
#: session whose text is being indexed. Shaped like
#: :data:`routing.SESSION_HEADER_FALLBACK`,
#: :data:`daemon.briefing.BRIEFING_SESSION_ID` and
#: :data:`daemon.observer.OBSERVER_SESSION_ID`, so the daemon's own callers
#: read as the same kind of value at the upstream (2026-10-25, claunch-acy2f).
RAG_SESSION_ID = "claunch-rag"


def request_headers(cfg: dict) -> Dict[str, str]:
    """The request headers one embedding or rerank call goes out with.

    The OpenAI-compatible shape (``Accept``, ``Content-Type``, the bearer) plus
    whatever per-provider rule :mod:`claude_launcher.routing` declares for the
    provider this endpoint belongs to. The indexer talks to the upstream
    directly — no shim in its path — so a provider that refuses a request
    without its own session header (OpenCode Go answers ``400 MissingSessionID``,
    measured 2026-10-25 on the briefing's ``chat/completions`` call) rejects
    every sync.

    ``cfg["provider"]`` is set only when the block's ``source`` is ``profile``
    (``store.rag_config`` derives it). A typed ``base_url`` belongs to no
    provider entry, so no rule applies to it and the plain headers go out.

    Only the session header applies here. ``routing.apply_anthropic_auth`` is
    deliberately **not** called: it fires on any path containing ``/messages``,
    and the paths this caller uses are ``/embeddings`` and ``/rerank`` under a
    base URL nobody constrains. A base URL that happens to contain ``/messages``
    would then lose the bearer — a regression against the bearer-only headers
    this call sent before the session rule existed. The two protocols are fixed
    here, so "this call is not on a Messages path" is a fact about the caller,
    not a guess about a string; passing a path in would make the rule's own
    substring test the only thing standing between the pool and a 401.

    A malformed provider value raises :class:`RagError` naming the config key.
    The shim can degrade to log-and-skip because traffic must keep flowing;
    here the upstream refuses the request regardless, and a silent skip would
    surface as an unexplained endpoint error.
    """
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.get('api_key', '')}",
    }
    provider = str(cfg.get("provider") or "")
    if not provider:
        return headers
    try:
        routing.apply_session_header(headers, provider, session=RAG_SESSION_ID)
    except routing.RoutingError as exc:
        raise RagError(str(exc)) from exc
    return headers


class RagClient:
    """The OpenAI-compatible embeddings call and the Cohere-shaped rerank call.

    ``base_url`` is the ``/v1`` root; ``/embeddings`` and ``/rerank`` hang off
    it (the measured endpoint answers exactly those two; ``/reranking`` is a
    404 there). ``verify_tls`` false hands aiohttp ``ssl=False`` — the
    endpoint this was built against serves a chain Python refuses.

    When ``verify_tls`` is true (the default) and ``truststore`` is
    installed, verification runs through :data:`_OS_TRUST_CONTEXT` — the
    OS's own certificate validator — rather than OpenSSL's, so a corporate
    TLS-inspection root the OS already trusts (but OpenSSL's stricter X.509
    checks reject) still verifies. Without ``truststore`` this falls back to
    aiohttp's own default (``ssl.create_default_context()``), unchanged from
    before.
    """

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.base = str(cfg.get("base_url") or "").rstrip("/")
        self.timeout = float(cfg.get("timeout") or store.RAG_DEFAULTS["timeout"])
        self.batch = max(1, int(cfg.get("batch") or store.RAG_DEFAULTS["batch"]))

    def _session(self) -> aiohttp.ClientSession:
        headers = request_headers(self.cfg)
        if self.cfg.get("verify_tls") is False:
            connector = aiohttp.TCPConnector(ssl=False)
        elif _OS_TRUST_CONTEXT is not None:
            connector = aiohttp.TCPConnector(ssl=_OS_TRUST_CONTEXT)
        else:
            connector = None
        return aiohttp.ClientSession(
            headers=headers,
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
        )

    async def _post(self, http: aiohttp.ClientSession, path: str, body: dict,
                    meter: Optional[Callable[..., None]] = None) -> Any:
        started = time.monotonic()

        async def done(data=None, error: str = "") -> None:
            # The ledger write is a file append: in a worker thread, awaited so
            # the lines land in the order the requests finished (claunch-0ephi.4).
            if meter is not None:
                await asyncio.to_thread(
                    meter, usage=(data.get("usage") if isinstance(data, dict) else None),
                    ok=not error, error=error, seconds=time.monotonic() - started)

        try:
            async with http.post(self.base + path, json=body) as resp:
                if resp.status != 200:
                    snippet = (await resp.text())[:300]
                    await done(error=f"HTTP {resp.status}")
                    raise RagError(f"rag endpoint answered {resp.status} on {path}: {snippet}")
                try:
                    data = await resp.json(content_type=None)
                except ValueError as exc:
                    await done(error="response is not JSON")
                    raise RagError(f"rag response on {path} is not JSON: {exc}") from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            await done(error=type(exc).__name__)
            raise RagError(f"rag call failed on {path}: {exc}") from exc
        await done(data)
        return data

    def _meter(self, feature: str, model: str, purpose: str,
               owners: Optional[List[str]] = None,
               weights: Optional[List[int]] = None) -> Callable[..., None]:
        """The ledger write for one request (claunch-60y0d): a request whose
        inputs belong to several sessions is shared out over them by length."""
        common = {"provider": str(self.cfg.get("provider") or ""), "endpoint": self.base,
                  "model": model, "purpose": purpose}

        def meter(usage=None, **kw) -> None:
            if owners and weights:
                llm_usage.record_shared(feature, owners, weights, usage, **common, **kw)
            else:
                llm_usage.record(feature, usage=usage, **common, **kw)
        return meter

    async def embed(self, texts: List[str], *, owners: Optional[List[str]] = None,
                    purpose: str = "index") -> List[array]:
        """One unit vector per text, in order; batched by ``batch``.

        ``owners`` names, per text, the session it belongs to (``""`` for
        none); the call's tokens are metered against them."""
        if not texts:
            return []
        out: List[array] = []
        async with self._session() as http:
            for start in range(0, len(texts), self.batch):
                chunk = texts[start:start + self.batch]
                body: dict = {"model": self.cfg["embedding_model"], "input": chunk}
                dims = int(self.cfg.get("dimensions") or 0)
                if dims > 0:
                    body["dimensions"] = dims
                meter = self._meter(
                    "embedding", str(self.cfg["embedding_model"]), purpose,
                    owners[start:start + self.batch] if owners else None,
                    [len(t) for t in chunk])
                data = await self._post(http, "/embeddings", body, meter)
                try:
                    rows = sorted(data["data"], key=lambda r: int(r.get("index", 0)))
                    vecs = [unit(r["embedding"]) for r in rows]
                except (KeyError, TypeError, ValueError):
                    raise RagError("rag embeddings response has no data[].embedding") from None
                if len(vecs) != len(chunk):
                    raise RagError(
                        f"rag embeddings response carried {len(vecs)} vectors for {len(chunk)} inputs"
                    )
                out.extend(vecs)
        return out

    async def rerank(self, query: str, documents: List[str], top_n: int) -> List[Tuple[int, float]]:
        """``(index, relevance)`` pairs, best first, for the top ``top_n`` documents."""
        if not documents or not self.cfg.get("rerank_model"):
            return []
        body = {
            "model": self.cfg["rerank_model"],
            "query": query,
            "documents": documents,
            "top_n": max(1, min(top_n, len(documents))),
        }
        meter = self._meter("rerank", str(self.cfg["rerank_model"]), "query")
        async with self._session() as http:
            data = await self._post(http, "/rerank", body, meter)
        # Cohere and Jina answer in ``results``; Fireworks answers the same rows
        # in ``data`` (measured 2026-10-22, claunch-gm0b9).
        try:
            rows = data["results"] if "results" in data else data["data"]
            out = [(int(r["index"]), float(r["relevance_score"])) for r in rows]
        except (KeyError, TypeError, ValueError):
            raise RagError("rag rerank response has no results[]/data[].relevance_score") from None
        out.sort(key=lambda p: -p[1])
        return out


# --------------------------------------------------------------------------- #
# documents and chunks
# --------------------------------------------------------------------------- #
class Doc(NamedTuple):
    id: str
    hash: str
    chunks: List[str]
    meta: dict


def doc_session(doc: Doc) -> str:
    """The session a document is about, for metering its embedding.

    A session document names it (``name``); a record or an issue lists the
    sessions it belongs to (``sessions``) and the first is taken; an issue no
    session matched falls back to its assignee. ``""`` when none applies.
    """
    meta = doc.meta if isinstance(doc.meta, dict) else {}
    owners = meta.get("sessions")
    if isinstance(owners, list):
        for owner in owners:
            if isinstance(owner, dict) and owner.get("name"):
                return str(owner["name"])
    if meta.get("kind") in (None, "session") and meta.get("name"):
        return str(meta["name"])
    return str(meta.get("assignee") or "")


def content_hash(*parts: Optional[str]) -> str:
    h = hashlib.sha1()
    for part in parts:
        h.update((part or "").encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()


def chunk_text(head: str, body: str, *, size: int = CHUNK_CHARS, cap: int = MAX_CHUNKS) -> List[str]:
    """Split ``body`` into paragraph-aligned windows, each prefixed by ``head``.

    The head (a title line) rides on every chunk so a chunk from deep in a
    description still says which issue it belongs to. An empty body gives the
    head alone.
    """
    head = (head or "").strip()
    body = (body or "").strip()
    if not body:
        return [head] if head else []
    budget = max(200, size - len(head) - 1)
    chunks: List[str] = []
    current: List[str] = []
    used = 0
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        while len(para) > budget:
            if current:
                chunks.append("\n\n".join(current))
                current, used = [], 0
            chunks.append(para[:budget])
            para = para[budget:]
        if used + len(para) + 2 > budget and current:
            chunks.append("\n\n".join(current))
            current, used = [], 0
        current.append(para)
        used += len(para) + 2
    if current:
        chunks.append("\n\n".join(current))
    chunks = chunks[:cap]
    return [f"{head}\n{c}" if head else c for c in chunks]


def _excerpt(text: Optional[str], limit: int = EXCERPT_CHARS) -> str:
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"


def issue_doc(issue: dict) -> Doc:
    """A board issue as a document: title + labels on every chunk, the
    description split behind them. The hash covers what the text is built
    from, so a comment added elsewhere does not re-embed the issue."""
    title = str(issue.get("title") or "").strip()
    labels = [str(l) for l in (issue.get("labels") or []) if l]
    head = title
    if labels:
        head = f"{title}\n[{' '.join(labels)}]"
    description = str(issue.get("description") or "")
    return Doc(
        id=str(issue.get("id") or ""),
        hash=content_hash(title, " ".join(labels), description),
        chunks=chunk_text(head, description) or [str(issue.get("id") or "")],
        meta={
            "title": title,
            "status": issue.get("status"),
            "priority": issue.get("priority"),
            "issue_type": issue.get("issue_type"),
            "assignee": issue.get("assignee"),
            "labels": labels,
            "updated_at": issue.get("updated_at"),
            "excerpt": _excerpt(description),
        },
    )


def _session_doc_key(info: dict, briefing: Optional[dict]) -> tuple:
    """Everything ``session_doc`` reads, as one hashable tuple.

    The document build is the expensive half of a sessions pass -- two regex
    walks over every session's text (``chunk_text`` splits the task by
    paragraph, ``_excerpt`` flattens it) on the event loop, ~1.05 s a pass on
    this fleet (claunch-5pn8w). Most sessions do not change between passes,
    so :meth:`RagService._docs` rebuilds only the ones whose key moved. The
    key must name every field ``session_doc`` reads -- a field left out means
    a change to it answers the old document.
    """
    brief = briefing if isinstance(briefing, dict) else {}
    return (
        info.get("name"), info.get("task"), info.get("identity"),
        info.get("note"), info.get("role"), info.get("issue"),
        info.get("cwd"), info.get("status"),
        tuple(info.get("past_one_lines") or ()),
        brief.get("one-line-job-description"), brief.get("goal"),
        brief.get("now"), brief.get("progress"), brief.get("state"),
    )


def session_doc(info: dict, briefing: Optional[dict] = None) -> Doc:
    """A session as a document: what it was asked to do, who it is, what the
    reader called it, what the briefing says it is doing. ``info`` is the
    session's definition fields; ``briefing`` the cached briefing dict when
    one exists.

    ``info["past_one_lines"]`` -- the one-lines this session showed before
    the current one -- is also part of its searchable text. The rail's
    substring search reads them (claunch-pnwwn); a session whose summary was
    rewritten has to stay findable by the words it used to describe itself,
    and Enter's semantic search is the other way people look for it."""
    name = str(info.get("name") or "")
    task = str(info.get("task") or "").strip()
    identity = str(info.get("identity") or info.get("role") or "").strip()
    note = str(info.get("note") or "").strip()
    issue = str(info.get("issue") or "").strip()
    cwd = str(info.get("cwd") or "").strip()
    brief = briefing if isinstance(briefing, dict) else {}
    lines = [f"session {name}"]
    # The reader's own words for this session, ahead of the record's own
    # fields: a note is a person saying what this terminal is, which is the
    # strongest thing to match on. This corpus and the unified one
    # (search_anything.Corpus) are two hand-written copies of "what makes up
    # a session's searchable text", so the note has to be in both or a
    # session is findable by its note in Search anything and not in the
    # rail's semantic search. The opening task is the one field the two no
    # longer share: the unified corpus archives it as a record of its own
    # (search_records.capture_task) so that it survives the session leaving
    # the registry, which this index, rebuilt from the registry, cannot do.
    if note:
        lines.append(f"note: {note}")
    if identity:
        lines.append(f"identity: {identity}")
    if issue:
        lines.append(f"issue: {issue}")
    if cwd:
        lines.append(f"directory: {cwd}")
    body_parts = []
    if task:
        body_parts.append(f"task:\n{task}")
    for key in ("one-line-job-description", "goal", "now", "progress"):
        value = str(brief.get(key) or "").strip()
        if value:
            body_parts.append(f"{key}: {value}")
    # Earlier one-lines, newest first. They go in as one labelled block rather
    # than one entry each: a reader searching for a phrase that spans two of
    # them is not served by splitting the text, and the label keeps the block
    # from being read as the session's current summary. The list is already
    # bounded and deduplicated by ``briefing.past_one_lines``.
    past = [str(line or "").strip() for line in (info.get("past_one_lines") or [])]
    past = [line for line in past if line]
    if past:
        body_parts.append("earlier-one-lines:\n" + "\n".join(past))
    body = "\n\n".join(body_parts)
    head = "\n".join(lines)
    return Doc(
        id=name,
        hash=content_hash(head, body),
        chunks=chunk_text(head, body) or [head],
        meta={
            "name": name,
            "status": info.get("status"),
            "identity": identity,
            "issue": issue,
            "cwd": cwd,
            "one_line": str(brief.get("one-line-job-description") or "").strip(),
            "state": str(brief.get("state") or "").strip(),
            "excerpt": _excerpt(task),
        },
    )


def _build_session_docs(items):
    """Build the documents for the sessions whose cache key moved.

    ``_docs`` hands the whole miss list here in one ``asyncio.to_thread``
    (claunch-cfvwg.4): a cold pass rebuilds every session in the fleet, which
    used to hold the event loop for seconds. Each item is a snapshot --
    ``(name, key, info, brief)`` -- taken on the loop, so nothing this thread
    touches is shared with a running coroutine.
    """
    return [(name, key, session_doc(info, brief))
            for name, key, info, brief in items]


# --------------------------------------------------------------------------- #
# the index
# --------------------------------------------------------------------------- #
_DOC_ID = attrgetter("id")


class Entry(NamedTuple):
    hash: str
    chunks: int
    meta: dict


def vector_id(doc_id: str, chunk: int) -> str:
    """The id one chunk carries inside the collection.

    zvec accepts only ``[A-Za-z0-9._-]`` in a document id, and every id in
    these corpora is built from colon-joined parts (``beads:<board>:<issue>
    :<chunk>``), so the id it stores is a digest of the real one. The digest
    is derived, not looked up: an update or a delete recomputes it from the
    document id it already holds, which is why no reverse table is kept. The
    document id itself rides along as a field and comes back on every hit.
    """
    key = f"{doc_id}#{chunk}".encode("utf-8")
    return hashlib.blake2b(key, digest_size=16).hexdigest()


def _writing(fn):
    """Run a VectorIndex method that writes or releases the collection under ``_write``."""
    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        with self._write:
            return fn(self, *args, **kwargs)
    return run


async def _await_bounded(tasks: List["asyncio.Task"], budget: float) -> int:
    """Wait up to ``budget`` seconds for ``tasks``; return how many did not end.

    A task still running is cancelled and left alone: the work behind it (a
    zvec write, a collection open, a close flushing to disk) cannot be stopped
    from here, and waiting for it without a bound is what a shutdown must not
    do -- one restart spent 121.3 s in this hook (claunch-4rie4).
    """
    pending = [task for task in tasks if task is not None and not task.done()]
    if not pending:
        return 0
    _done, pending = await asyncio.wait(pending, timeout=budget)
    for task in pending:
        task.cancel()
    return len(pending)


def _collection_dims(col) -> int:
    """The vector width the collection itself was created with, or 0.

    The sidecar beside a collection records a width, but it is a file a later
    run can rewrite; the collection's schema is fixed when its vectors are
    written. Asking the engine is what keeps a rewritten sidecar from making a
    query of another width look compatible (claunch-rzepk.1).
    """
    try:
        vectors = col.schema.vectors
    except Exception:  # pragma: no cover - a collection we cannot describe
        return 0
    for vector in vectors or []:
        try:
            width = int(getattr(vector, "dimension", 0) or 0)
        except (TypeError, ValueError):  # pragma: no cover - unexpected schema
            continue
        if width:
            return width
    return 0


#: A collection that finished creating holds a ``manifest.*`` file; a create
#: that failed in the id map (below) leaves ``idmap.0`` and nothing else.
_MANIFEST_GLOB = "manifest.*"
#: Attempts at ``create_and_open`` and the pause before each retry. On Windows
#: the engine's id map (RocksDB) renames ``000005.dbtmp`` to ``CURRENT`` in the
#: new directory, and that rename fails with "access denied" (code 5) when
#: another process holds a handle on the file for a moment, which happens
#: under parallel load (claunch-etcs6: 3 failures in 1200 creates with 8
#: processes, each on its own path, none in 600 creates in one process).
_CREATE_ATTEMPTS = 5
_CREATE_BACKOFF = 0.05


def _is_partial_collection(path: Path) -> bool:
    """A directory a failed ``create_and_open`` left behind."""
    try:
        return path.is_dir() and not any(path.glob(_MANIFEST_GLOB))
    except OSError:
        return False


def _remove_partial_collection(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _create_collection(zvec, path: Path, schema):
    """``zvec.create_and_open``, retried when the engine fails transiently.

    A failed create leaves the directory behind, and the engine then refuses
    both another create (the path exists) and an open (no version file), so
    each retry starts from a removed directory.
    """
    last: Optional[RuntimeError] = None
    for attempt in range(_CREATE_ATTEMPTS):
        if attempt:
            time.sleep(_CREATE_BACKOFF * attempt)
        try:
            return zvec.create_and_open(path=str(path), schema=schema)
        except RuntimeError as exc:
            last = exc
            _remove_partial_collection(path)
            log.warning("rag: create of %s failed (attempt %d/%d): %s", path.name, attempt + 1, _CREATE_ATTEMPTS, exc)
    assert last is not None
    raise last



class VectorIndex:
    """One corpus's vectors, held in a zvec collection.

    Keyed by document id; each entry keeps the content hash it was embedded
    from, how many chunks it has, and the display metadata a result needs, so
    a search answers from the index alone. ``model``/``model_key``/``dims``
    are recorded in a sidecar and a collection made under another identity is
    discarded rather than mixed.

    The vectors themselves stay in the collection. Ranking is a matrix
    operation inside zvec rather than a Python loop over every stored vector:
    on the live daemon's 31k-document corpus the loop measured 4.6 s per
    search against 0.04 s here, and the process no longer holds 314 MB of
    float arrays to do it. ``entries`` therefore carries no vectors --
    :meth:`neighbors` fetches the one vector it needs (0.3 ms).
    """

    def __init__(self, path: Path, *, model: str, dims: int, signature: str = "",
                 model_key: str = "") -> None:
        self.signature = signature
        self.path = path
        self.model = model
        #: The store identity (``rag.model_key``): which collection a model
        #: opens is decided by this, so two aliases of one real model -- same
        #: key through different providers or names -- keep using the vectors
        #: they already have instead of re-embedding the corpus.
        self.model_key = model_key
        self.dims = dims
        #: The width the collection on disk actually holds, learned when it is
        #: opened (:meth:`load`). ``dims`` is the configured width (0 means the
        #: model's own); this is what the stored vectors were written with, and
        #: the value a query or a write is checked against.
        self.index_dims = 0
        #: Why this collection cannot serve the configured model, when the
        #: vectors on disk were written at another width. Empty while the index
        #: is usable; a query or a write raises it instead of letting the
        #: storage engine answer with its own error (claunch-rzepk.1).
        self.stale_reason = ""
        self.entries: Dict[str, Entry] = {}
        #: Document id -> the very :class:`Doc` object the last
        #: :meth:`reconcile` found its row in line with (same hash, same
        #: meta). The corpora hand the same object back for a document that
        #: did not change (``search_anything._IssueDocs``/``_RecordDocs``, the
        #: session caches), so a pass compares only the documents whose
        #: object moved -- on 259,305 documents with none changed, the full
        #: compare and one ``refresh_meta`` per document cost 0.87 s a pass
        #: (claunch-lrt95.19). Sound only because a Doc is never changed in
        #: place: a changed document is a new object. Every writer of a row
        #: forgets that row's entry here; written under ``_write``.
        self._verified: Dict[str, Doc] = {}
        #: What the last :meth:`reconcile` did, for status and tests:
        #: ``docs`` handed in, ``checked`` compared (the ones whose object
        #: moved), ``refreshed`` meta rewrites, ``stale`` and ``gone``.
        self.last_reconcile: Dict[str, int] = {}
        self.keywords = search_keywords.KeywordIndex()
        self.updated_at: Optional[str] = None
        self._loaded = False
        #: Set by :meth:`close` and never cleared: a closed index is finished.
        #: A sync's worker thread outlives the task cancelled at shutdown, so
        #: a ``put`` or ``load`` that reaches the index after ``close`` would
        #: otherwise reopen the collection and hold its directory lock again.
        #: Read and written under ``_mutex``.
        self._closed = False
        # The segment layout a merge left without removing a file (see
        # ``compaction_due``); ``None`` until such a merge.
        self._merge_settled: Optional[Tuple[Tuple[str, int], ...]] = None
        self._lock: Optional[asyncio.Lock] = None
        self._col = None
        #: Guards ``entries``, ``updated_at`` and the collection handle swap. A sync writes from a
        #: worker thread (``put``/``drop``/``refresh_meta``) while the event
        #: loop and other workers read, and on a free-threaded build those
        #: run in parallel. Held only around Python-side state, never across
        #: a zvec call that does I/O, except the one-time open.
        self._mutex = threading.RLock()
        #: Serialises everything that writes, flushes or closes the collection
        #: (``put``/``drop``/``refresh_meta``/``clear``/``save``/``close``).
        #: A sync writes from a worker thread that a cancelled task cannot
        #: stop, so shutdown's ``save``/``close`` wait here for the write in
        #: flight rather than run beside a zvec upsert. Readers do not take it.
        self._write = threading.RLock()

    # -- readers that are safe beside a writer ------------------------------ #
    def ids(self) -> Set[str]:
        """A copy of the document ids, taken in one step."""
        with self._mutex:
            return set(self.entries)

    def items(self) -> List[Tuple[str, "Entry"]]:
        """A copy of ``(id, entry)`` pairs, taken in one step."""
        with self._mutex:
            return list(self.entries.items())

    def size(self) -> int:
        return len(self.entries)

    # -- persistence ---------------------------------------------------- #
    @property
    def meta_path(self) -> Path:
        """Where the corpus-level fields live (model, dims, signature).

        The collection stores documents; these four values describe the
        collection itself, and they are small enough that a JSON file beside
        it is simpler than a document reserved to hold them.
        """
        return self.path.with_suffix(".meta.json")

    def _open(self, *, create: bool):
        """The zvec collection, opened once per index object."""
        if self._col is not None:
            return self._col
        with self._mutex:
            return self._open_locked(create=create)

    def _open_locked(self, *, create: bool):
        if self._col is not None:
            return self._col
        if self._closed:
            return None
        zvec = _zvec()
        if self.path.is_dir() and _is_partial_collection(self.path):
            # A create that died part-way (see ``_create_collection``) leaves
            # the directory behind without the files ``open`` needs, and
            # ``create_and_open`` refuses an existing path: the directory is
            # neither openable nor creatable until it is removed.
            _remove_partial_collection(self.path)
        if self.path.is_dir():
            try:
                self._col = zvec.open(path=str(self.path))
            except RuntimeError as exc:
                # The lock is exclusive and covers read-only opens too, so a
                # second holder of this directory is not a corrupt index: it
                # is another process (a daemon that has not finished exiting,
                # a migration run) still holding it.
                raise RagError(
                    f"rag: index {self.path.name} is held by another process ({exc})"
                ) from exc
            return self._col
        if not create:
            return None
        if not self.dims:
            return None
        schema = zvec.CollectionSchema(
            # A fixed name, not the path's: zvec validates it against a
            # pattern that rejects anything under three characters and every
            # colon, and a corpus key is neither guaranteed. The directory
            # already identifies the collection -- there is one per path.
            name=COLLECTION,
            fields=[
                zvec.FieldSchema("doc_id", zvec.DataType.STRING),
                zvec.FieldSchema("hash", zvec.DataType.STRING),
                zvec.FieldSchema("chunk", zvec.DataType.INT32),
                zvec.FieldSchema("meta", zvec.DataType.STRING),
            ],
            vectors=zvec.VectorSchema("embedding", zvec.DataType.VECTOR_FP32, self.dims),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._col = _create_collection(zvec, self.path, schema)
        return self._col

    def _learn_index_dims(self, col) -> int:
        """The width the open collection actually holds.

        Read from the engine's schema, not from the sidecar: the sidecar is a
        file a later model's ``save`` can rewrite beside vectors it did not
        write, and the collection's width is fixed when those vectors were
        written.
        """
        with self._mutex:
            if not self.index_dims and col is not None:
                self.index_dims = _collection_dims(col)
            return self.index_dims

    def _width_conflict(self, produced: int) -> RagError:
        """The collection's width against the width this model produces."""
        built = self.index_dims or self.dims
        return RagError(
            f"rag: index {self.path.name} holds {built}-dimension vectors but this "
            f"model embeds at {produced} dimensions — the embedding model changed "
            f"under the collection; rebuild the index (`claunch rag reindex`) or "
            f"point the preset at a DB this model built"
        )

    def load(self) -> None:
        with self._mutex:
            if self._loaded or self._closed:
                return
            self._loaded = True
        # The rest reads the collection, which is zvec I/O, so it runs outside
        # the mutex; ``_open`` takes it again and refuses once ``close`` ran.
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8")) if self.meta_path.is_file() else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            return
        file_dims = int(data.get("dims") or 0)
        # dims 0 means "the model's own width": adopt whatever the file was
        # made with. A configured width that differs is another index.
        # Files written before model keys existed carry none; their identity
        # is the model name's slug, which is exactly what a preset without an
        # explicit key derives -- so a pre-preset collection reads as the
        # same identity the first preset names.
        file_key = str(data.get("model_key") or "") or store.rag_model_key_slug(
            str(data.get("model") or ""))
        # Identity first, from the sidecar alone: a collection of another
        # model is another index, and opening it here would take its exclusive
        # lock (a switch to a new model re-embeds into it instead).
        if self.model_key:
            if file_key != self.model_key:
                return
        elif (data.get("model") != self.model
              or (self.signature and data.get("signature") != self.signature)):
            return
        if self.dims and file_dims != self.dims:
            return
        # The collection's own width, asked of the engine rather than taken
        # from the sidecar: a width is fixed when the vectors are written, and
        # a later model's save can rewrite the sidecar beside vectors it did
        # not make. That disagreement is what let a 768-dimension query reach
        # a 4096-dimension collection and come back as the engine's raw
        # "dimension mismatch" (claunch-rzepk.1). Both facts are in hand
        # before anything is answered, so the search names the disagreement
        # instead of returning an empty list for it.
        col = self._open(create=False)
        built_dims = self._learn_index_dims(col)
        if built_dims and self.dims and built_dims != self.dims:
            self.stale_reason = str(self._width_conflict(self.dims))
            return
        if not self.dims:
            self.dims = built_dims or file_dims
        if col is None:
            return
        # One pass over the collection's fields rebuilds what a search needs
        # besides the vectors. Measured at 0.077 s for 31k documents, which
        # is why the hashes a sync diffs against need no file of their own.
        try:
            rows = col.iter_docs(include_vector=False,
                                 output_fields=["doc_id", "hash", "chunk", "meta"])
        except Exception:  # pragma: no cover - a collection we cannot read
            return
        self._verified.clear()
        seen: Dict[str, int] = {}
        for row in rows:
            fields = row.fields or {}
            doc_id = str(fields.get("doc_id") or "")
            if not doc_id:
                continue
            seen[doc_id] = max(seen.get(doc_id, 0), int(fields.get("chunk") or 0) + 1)
            if doc_id in self.entries:
                continue
            try:
                meta = json.loads(fields.get("meta") or "{}")
            except ValueError:
                meta = {}
            self.entries[doc_id] = Entry(str(fields.get("hash") or ""), 0, dict(meta))
        for doc_id, chunks in seen.items():
            entry = self.entries[doc_id]
            self.entries[doc_id] = Entry(entry.hash, chunks, entry.meta)
            self.keywords.put(doc_id, entry.meta)
        self.updated_at = data.get("updated_at")

    @_writing
    def save(self) -> None:
        """Write the sidecar and flush the collection.

        The vectors were already durable when :meth:`put` wrote them, so this
        is four fields and a flush -- not the whole corpus. The JSON index it
        replaced re-serialised every vector on every pass, which is why the
        old sync saved once per pass instead of once per document.
        """
        data = {
            "format": FORMAT,
            "model": self.model,
            "model_key": self.model_key,
            # The collection's width, when it has been opened: the sidecar
            # describes the vectors beside it, and those were written at the
            # width the collection was created with. Writing the configured
            # width instead let a later model claim a collection it could not
            # query, and the engine answered the mismatch itself
            # (claunch-rzepk.1).
            "dims": self.index_dims or self.dims,
            "signature": self.signature,
            "updated_at": self.updated_at,
        }
        try:
            self.meta_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.meta_path) as tmp:
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                atomic.replace(tmp, self.meta_path)
        except OSError:
            pass
        if self._col is not None:
            with contextlib.suppress(Exception):
                self._col.flush()

    @_writing
    def close(self) -> None:
        """Release the collection's lock on its directory.

        zvec holds a read-write lock per collection path, so a second
        ``open`` of the same directory raises while the first object still
        holds it. Anything that replaces an index (a changed model, a test
        reading back what it wrote) closes the old one first. Closing is final:
        a later ``put`` raises :class:`RagError` and a later ``load`` does
        nothing, so a worker that was cancelled mid-pass cannot reopen it.
        """
        with self._mutex:
            col, self._col = self._col, None
            self._loaded = False
            self._closed = True
        if col is not None:
            with contextlib.suppress(Exception):
                col.close()

    async def save_soon(self) -> None:
        """:meth:`save`, in a worker thread.

        The daemon runs one event loop and the terminal sockets are on it, so
        a caller that is a coroutine uses this one. Two flushes of the same
        collection queue behind one lock per index.
        """
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            await asyncio.to_thread(self.save)

    # -- maintenance ---------------------------------------------------- #
    def segment_count(self) -> int:
        """How many segment directories the collection carries.

        Counted from the directory rather than read from zvec: the engine
        exposes no count, and these directories are what an open, a close and
        a merge walk. Every other child of a collection is ``idmap.0`` or a
        ``manifest.*``/``del.*``/``LOCK`` file.
        """
        try:
            return sum(1 for child in self.path.iterdir()
                       if child.is_dir() and child.name.isdigit())
        except OSError:
            return 0

    def _segment_layout(self) -> Tuple[Tuple[str, int], ...]:
        """Each segment directory's name and file count, in name order."""
        layout = []
        try:
            for child in self.path.iterdir():
                if child.is_dir() and child.name.isdigit():
                    with os.scandir(child) as entries:
                        layout.append((child.name, sum(1 for _ in entries)))
        except OSError:
            pass
        return tuple(sorted(layout))

    def segment_file_count(self) -> int:
        """How many files the collection's segment directories hold.

        Each one is a descriptor the open collection keeps
        (see ``COMPACT_AT_FILES``).
        """
        return sum(count for _, count in self._segment_layout())

    def compaction_due(self, threshold: int = COMPACT_AT_SEGMENTS) -> bool:
        """Whether the segments, or the files in them, have piled up.

        Not when the last merge removed no file and the segments are as it
        left them: with every row in one segment ``optimize`` only starts an
        empty one (see ``COMPACT_AT_FILES``), and a collection nobody writes
        to would take the write lock for that every pass (claunch-a90re
        review). The next flush changes the layout and makes it due again.
        """
        layout = self._segment_layout()
        if self._merge_settled is not None and layout == self._merge_settled:
            return False
        return (len(layout) >= threshold
                or sum(count for _, count in layout) >= COMPACT_AT_FILES)

    @_writing
    def compact(self, threshold: int = COMPACT_AT_SEGMENTS) -> bool:
        """Merge the collection's segments when it carries ``threshold`` or
        more, or when they hold ``COMPACT_AT_FILES`` files or more.

        ``threshold`` <= 0 merges regardless -- the manual ``claunch rag
        compact`` path. The merge is zvec's own ``optimize``: it rewrites the
        live documents into a few segments and drops the rest. Returns whether
        a merge ran.

        A failure is logged and reported as no merge: compaction is
        maintenance, and an index that cannot be merged this pass serves
        exactly as it did before.
        """
        if self._closed:
            return False
        before = self.segment_count()
        files_before = self.segment_file_count()
        if threshold > 0 and not self.compaction_due(threshold):
            return False
        col = self._open(create=False)
        if col is None:
            return False
        began = time.monotonic()
        try:
            col.optimize(_zvec().OptimizeOption())
        except Exception as exc:  # noqa: BLE001 -- maintenance never fails a pass
            log.warning("rag: compaction of %s failed: %s", self.path.name, exc)
            return False
        layout = self._segment_layout()
        files_after = sum(count for _, count in layout)
        self._merge_settled = layout if files_after >= files_before else None
        log.info("rag: compacted %s: %d segments -> %d, %d files -> %d in %.1fs",
                 self.path.name, before, len(layout), files_before,
                 files_after, time.monotonic() - began)
        return True

    @_writing
    def reconcile(self, docs: List[Doc]) -> Tuple[List[Doc], List[str]]:
        """Bring the rows in line with ``docs`` short of embedding: drop the
        ids no document names, carry changed display fields onto rows whose
        text did not change, and answer ``(stale, gone)`` -- the documents to
        (re)embed, in ``docs`` order, and the ids dropped.

        A document that is the very object this index verified last pass is
        skipped without a look (see ``_verified``); the per-document work is
        for the rest. The scans over all of ``docs`` are ``map``/``compress``
        in C. ``gone`` needs a walk of the rows only when there are more rows
        than wanted ids found among them.
        """
        wanted = dict(zip(map(_DOC_ID, docs), docs))
        wanted.pop("", None)
        wanted.pop(None, None)
        verified = self._verified
        moved = list(compress(wanted.values(),
                              map(is_not, wanted.values(), map(verified.get, wanted.keys()))))
        stale: List[Doc] = []
        refreshed = 0
        # Every verified id has a row (each writer of a row forgets its
        # entry), so the wanted ids with a row are the unmoved ones plus the
        # moved ones found below.
        held = len(wanted) - len(moved)
        for doc in moved:
            entry = self.entries.get(doc.id)
            if entry is None:
                stale.append(doc)
                continue
            held += 1
            # A stale document with a row still takes its new display fields
            # now, as the full compare did: an embedding that fails leaves
            # the row's meta current, only its vectors old.
            if entry.meta != doc.meta:
                self.refresh_meta(doc)
                refreshed += 1
            if entry.hash != doc.hash:
                stale.append(doc)
                continue
            verified[doc.id] = doc
        gone: List[str] = []
        if len(self.entries) > held:
            with self._mutex:
                rows = list(self.entries)
            gone = [doc_id for doc_id in rows if doc_id not in wanted]
            for doc_id in gone:
                self.drop(doc_id)
        self.last_reconcile = {"docs": len(wanted), "checked": len(moved), "refreshed": refreshed,
                               "stale": len(stale), "gone": len(gone)}
        return stale, gone

    @_writing
    def clear(self) -> None:
        """Drop every document -- what a forced reindex starts from."""
        col = self._open(create=False)
        if col is not None:
            with self._mutex:
                self._col = None
            with contextlib.suppress(Exception):
                col.destroy()
        self._verified.clear()
        with self._mutex:
            self.entries.clear()
            self.keywords = search_keywords.KeywordIndex()
            self._loaded = True
            # The collection is gone, so its width and the refusal it raised
            # are gone with it: a reindex creates it again at whatever width
            # the current model produces.
            self.index_dims = 0
            self.stale_reason = ""
            self.updated_at = _now_iso()

    @_writing
    def put(self, doc: Doc, vecs: List[array]) -> None:
        if not vecs:
            return
        if self._closed:
            raise RagError("rag: index is closed")
        if not self.dims:
            self.dims = len(vecs[0])
        if any(len(v) != self.dims for v in vecs):
            raise RagError("embedding dimensions changed; rebuild the index")
        col = self._open(create=True)
        if col is None:
            raise RagError("rag: index unavailable")
        # An upsert into a collection of another width fails inside zvec and
        # leaves the sync reporting the engine's sentence. Refused here, with
        # what to do about it (claunch-rzepk.1).
        built = self._learn_index_dims(col)
        if self.stale_reason:
            raise RagError(self.stale_reason)
        if built and len(vecs[0]) != built:
            raise self._width_conflict(len(vecs[0]))
        zvec = _zvec()
        meta = dict(doc.meta)
        text = json.dumps(meta, ensure_ascii=False)
        rows = [
            zvec.Doc(
                id=vector_id(doc.id, i),
                vectors={"embedding": list(v)},
                fields={"doc_id": doc.id, "hash": doc.hash, "chunk": i, "meta": text},
            )
            for i, v in enumerate(vecs)
        ]
        # A document that shrank leaves its tail behind: the ids past the new
        # chunk count are still in the collection and would keep matching.
        previous = self.entries.get(doc.id)  # one dict read; atomic on either build
        if previous is not None and previous.chunks > len(vecs):
            with contextlib.suppress(Exception):
                col.delete([vector_id(doc.id, i) for i in range(len(vecs), previous.chunks)])
        for start in range(0, len(rows), WRITE_BATCH):
            col.upsert(rows[start:start + WRITE_BATCH])
        self._verified.pop(doc.id, None)
        with self._mutex:
            self.entries[doc.id] = Entry(doc.hash, len(vecs), meta)
            self.updated_at = _now_iso()
        self.keywords.put(doc.id, meta)

    @_writing
    def refresh_meta(self, doc: Doc) -> None:
        """Carry changed display fields (status, assignee) for an entry whose
        text -- and so whose vectors -- did not change."""
        entry = self.entries.get(doc.id)
        if entry is None or entry.meta == doc.meta:
            return
        col = self._open(create=False)
        if col is not None:
            text = json.dumps(doc.meta, ensure_ascii=False)
            with contextlib.suppress(Exception):
                col.update([
                    _zvec().Doc(id=vector_id(doc.id, i), fields={"meta": text})
                    for i in range(entry.chunks)
                ])
        self._verified.pop(doc.id, None)
        with self._mutex:
            self.entries[doc.id] = Entry(entry.hash, entry.chunks, dict(doc.meta))
        self.keywords.put(doc.id, doc.meta)

    @_writing
    def drop(self, doc_id: str) -> None:
        entry = self.entries.get(doc_id)
        if entry is None:
            return
        col = self._open(create=False)
        if col is not None:
            with contextlib.suppress(Exception):
                col.delete([vector_id(doc_id, i) for i in range(entry.chunks)])
        self._verified.pop(doc_id, None)
        with self._mutex:
            self.entries.pop(doc_id, None)
            self.updated_at = _now_iso()
        self.keywords.drop(doc_id)

    # -- queries -------------------------------------------------------- #
    def rank(self, qvec: array, k: int, *, exclude: Iterable[str] = (),
             include: Optional[Iterable[str]] = None) -> List[Tuple[str, float]]:
        """The ``k`` best documents by their best chunk, best first."""
        col = self._open(create=False)
        built = self._learn_index_dims(col)
        # A collection this model cannot use is named before the search runs:
        # an empty list would read as "nothing matched" and the cause would
        # stay hidden (claunch-rzepk.1).
        if self.stale_reason:
            raise RagError(self.stale_reason)
        if built and len(qvec) != built:
            raise self._width_conflict(len(qvec))
        if self.dims and len(qvec) != self.dims:
            raise RagError("embedding dimensions changed; rebuild the index")
        if col is None or not self.entries:
            return []
        skip = set(exclude)
        # Hits are per chunk and a document can own several, so ask for more
        # than ``k`` and fold them down. The excluded ids cost their own room
        # on top: neighbors() excludes the document it started from.
        want = min(len(self.entries) * 2 + len(skip), max(k * 4, k + len(skip) + 16))
        query_args = {}
        if include is not None:
            allowed = set(include) - skip
            if not allowed:
                return []
            # Filter in the engine so historical hits do not consume the
            # candidate window or require an unbounded result transfer.
            query_args["filter"] = "doc_id in (" + ",".join(json.dumps(d) for d in sorted(allowed)) + ")"
        try:
            hits = col.query(
                _zvec().Query(field_name="embedding", vector=list(qvec)),
                topk=want,
                output_fields=["doc_id"],
                **query_args,
            )
        except Exception as exc:  # pragma: no cover - endpoint-free failure
            raise RagError(f"rag: index query failed ({exc})") from exc
        best: Dict[str, float] = {}
        for hit in hits:
            doc_id = str((hit.fields or {}).get("doc_id") or "")
            if not doc_id or doc_id in skip:
                continue
            score = float(hit.score or 0.0)
            if score > best.get(doc_id, -1.0):
                best[doc_id] = score
        scored = sorted(best.items(), key=lambda p: -p[1])
        return scored[:k]

    def neighbors(self, doc_id: str, k: int) -> List[Tuple[str, float]]:
        """Documents nearest to one already in the index (its first chunk)."""
        entry = self.entries.get(doc_id)
        if entry is None or not entry.chunks:
            return []
        col = self._open(create=False)
        if col is None:
            return []
        try:
            got = col.fetch(vector_id(doc_id, 0), include_vector=True)
        except Exception:  # pragma: no cover - a vector that went missing
            return []
        row = got.get(vector_id(doc_id, 0)) if isinstance(got, dict) else None
        if row is None:
            return []
        vec = array("f", row.vectors["embedding"])
        return self.rank(vec, k, exclude=(doc_id,))

    def lexical(self, query: str, k: int, *, exclude: Iterable[str] = ()) -> List[str]:
        """Ids whose id or title contains every query word -- the exact-match
        half a vector stage is weakest at (an issue id, a rare token)."""
        terms = [t for t in query.lower().split() if t]
        if not terms:
            return []
        hits = []
        skip = set(exclude)
        for doc_id, entry in self.items():
            if doc_id in skip:
                continue
            hay = f"{doc_id} {entry.meta.get('title') or entry.meta.get('name') or ''}".lower()
            if all(t in hay for t in terms):
                hits.append(doc_id)
                if len(hits) >= k:
                    break
        return hits


def _index_fits(index: Optional[VectorIndex], model: str, dims: int, signature: str,
                model_key: str = "") -> bool:
    """Whether an open index was made under the settings now configured.

    With a ``model_key`` the identity decides: aliases of one real model
    share a key and one collection, so the raw model name and endpoint are
    allowed to differ. Without one, the pre-preset comparison stands.
    """
    if index is None:
        return False
    if model_key:
        return index.model_key == model_key and not (dims and index.dims != dims)
    return index.model == model and index.signature == signature and not (dims and index.dims != dims)


def _stored_meta(path: Path) -> Optional[dict]:
    """The sidecar of a collection directory, when it is one of ours."""
    try:
        data = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None


def _previous_name(name: str) -> str:
    """The name ``name`` had before the unified rename, or ``""`` if unchanged.

    The combined corpus was stored as ``all`` (claunch-7aujp): ``unified.zvec``
    was ``all.zvec``, and a preset collection keeps the ``.<slug>`` suffix it
    was created with (``all.<slug>.zvec`` for ``unified.<slug>.zvec``). The
    rename moved the directories in the operator's stop window; a store still
    under the old name is read through this mapping.
    """
    head, dot, rest = name.partition(".")
    if head != "unified":
        return ""
    return LEGACY_STORAGE_NAME + dot + rest


def _path_identity(path: Path) -> str:
    """The DB a collection directory belongs to: ``<corpus>.<db>.zvec`` -> ``db``.

    A pre-preset ``<corpus>.zvec`` has no identity; it is in no named DB and
    is read only through the legacy adoption rule. Empty, never a guess.
    """
    stem = path.name[: -len(".zvec")] if path.name.endswith(".zvec") else path.name
    _corpus, _, identity = stem.partition(".")
    return identity


def rag_stores(base: Path, *, sizes: bool = True) -> List[dict]:
    """Every collection directory under ``base``, as the DB panel reads them.

    A store is ``<corpus>.<name>.zvec``, or ``<corpus>.zvec`` for one built
    before presets existed. Its sidecar carries the width and the model the
    vectors were made with — the two facts a preset has to match before it
    can use the collection (claunch-fhs7f.1). ``identity`` is the part a
    preset's ``db`` names; it is empty for a pre-preset collection, which is
    adopted by a preset whose key matches its model.

    ``sizes`` walks every collection to total its files, which is what the
    DB panel shows and what a caller that draws a listing on a timer cannot
    afford: the search card reads this every time it looks for collections
    no index has opened yet (claunch-c7vjm). With ``sizes=False`` every row
    still carries ``bytes``, as 0.
    """
    rows: List[dict] = []
    try:
        dirs = sorted(p for p in base.glob("*.zvec") if p.is_dir())
    except OSError:
        return rows
    for path in dirs:
        meta = _stored_meta(path) or {}
        name = path.name[: -len(".zvec")]
        corpus, _, identity = name.partition(".")
        total = 0
        if sizes:
            try:
                for child in path.rglob("*"):
                    if child.is_file():
                        total += child.stat().st_size
            except OSError:
                total = 0
        rows.append({
            "name": name,
            "corpus": corpus,
            "identity": identity,
            "path": str(path),
            "dims": int(meta.get("dims") or 0),
            "model": str(meta.get("model") or ""),
            "model_key": str(meta.get("model_key") or ""),
            "updated_at": meta.get("updated_at"),
            "bytes": total,
        })
    return rows


class _RateLimiter:
    """A sliding window on embedding requests (see ``rag.rate_limit``).

    One consumer task drains the sync queue, so a single uncorrelated
    limiter inside the service is enough: each ``acquire`` waits until the
    window has room for the caller's requests, then records them. A limit
    of 0 disables the cap. The window is fixed at five minutes -- the unit
    the configuration speaks in.
    """

    WINDOW = 300.0

    def __init__(self) -> None:
        self._times: List[float] = []

    async def acquire(self, n: int, limit: int) -> None:
        if limit <= 0 or n <= 0:
            return
        # A group larger than the cap can never fit the window as one
        # admission (``len + n <= limit`` stays false even on an empty
        # window), and the wait-index math below assumes ``n <= limit`` --
        # slice oversized groups so each slice is admissible.
        remaining = n
        while remaining > 0:
            step = min(remaining, limit)
            await self._acquire(step, limit)
            remaining -= step

    async def _acquire(self, n: int, limit: int) -> None:
        while True:
            now = time.monotonic()
            cutoff = now - self.WINDOW
            self._times = [t for t in self._times if t > cutoff]
            if len(self._times) + n <= limit:
                self._times.extend([now] * n)
                return
            # Admitting n needs len + n - limit of the oldest stamps to age
            # out; wait for the newest of those. n <= limit keeps the index
            # inside the list.
            k = len(self._times) + n - limit - 1
            wait = self._times[k] + self.WINDOW - now
            await asyncio.sleep(max(wait, 0.05))

    def view(self) -> dict:
        now = time.monotonic()
        cutoff = now - self.WINDOW
        return {"window_s": int(self.WINDOW), "recent": sum(1 for t in self._times if t > cutoff)}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# the service
# --------------------------------------------------------------------------- #
class Progress:
    """One corpus's sync state, read by status and by every search answer."""

    def __init__(self) -> None:
        self.total = 0
        self.indexed = 0
        self.pending = 0
        self.task: Optional[asyncio.Task] = None
        self.error: Optional[str] = None
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        #: How many sync passes ran for this corpus — the number the queue's
        #: coalescing is measured by (five enqueues of one key is one run).
        self.runs = 0
        #: A forced request that arrived while a pass was running. It is not
        #: dropped: the pass that is running finishes, and one more pass with
        #: ``force`` follows it (claunch-i2i95). Before this flag a Rebuild
        #: clicked mid-sync returned the running progress and was lost.
        self.force_pending = False
        #: Cooperative cancellation: the running pass stops at its next group
        #: boundary and keeps what it already embedded. A rebuild has no other
        #: stop — there was no route for it at all (claunch-i2i95).
        self.cancel_requested = False
        #: Which stage of the pass is running, and how far the corpus read has
        #: gone: ``total``/``pending``/``indexed`` are only known once the
        #: documents are gathered, so a pass whose ``_docs`` reads every board
        #: showed 0/0 for minutes and read as "no progress" (claunch-cfvwg.3).
        #: ``phase`` names that stage — ``docs``, ``reconcile`` or ``embed`` —
        #: and ``boards_done``/``boards_total`` move inside ``docs``.
        self.phase: Optional[str] = None
        self.boards_done = 0
        self.boards_total = 0
        #: Empty sessions passes skipped while the boot restore was still
        #: adopting the fleet (claunch-cfvwg.1). A pass that finds the fleet
        #: whole clears it; ``view`` carries it so a row that keeps
        #: ``finished_at`` null says why.
        self.boot_retries = 0

    def view(self) -> dict:
        return {
            "total": self.total,
            "indexed": self.indexed,
            "pending": self.pending,
            "phase": self.phase,
            "boards_done": self.boards_done,
            "boards_total": self.boards_total,
            "boot_retries": self.boot_retries,
            "syncing": bool(self.task is not None and not self.task.done()),
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "runs": self.runs,
            "force_pending": self.force_pending,
            "cancel_requested": self.cancel_requested,
        }


#: The corpora, under the names they are read and written by now. ``unified``
#: is the combined one (issues and their comments plus every session's
#: records); it was called ``all`` before the rename (claunch-7aujp).
KINDS = ("beads", "sessions", "unified")

#: The combined corpus's name on disk before the rename (claunch-7aujp.1). A
#: collection still under it is opened as ``unified`` — see
#: :meth:`RagService._index_path` — so an installation that has not moved the
#: directory yet keeps answering from the vectors it already has. The name is
#: read, never written: nothing here creates a collection under it.
LEGACY_STORAGE_NAME = "all"

#: The watcher's sleep while the feature is off or ``watch_interval`` is 0:
#: it still ticks, because a ``rag:`` block filled in later is noticed by
#: exactly this tick, but it stats nothing until then.
WATCH_IDLE = 30.0


def _watch_interval_of(cfg: dict) -> float:
    """The watcher's sleep for a settings document already in hand.

    Split out so the loop's tick uses the document its worker read rather than
    calling :meth:`RagService.config` a second time (claunch-k655s).
    """
    try:
        return max(0.0, float(cfg.get("watch_interval") or 0.0))
    except (TypeError, ValueError):
        return float(store.RAG_DEFAULTS["watch_interval"])

#: How long a pass that has to enumerate sessions waits for the boot restore
#: before it gives up and finishes honestly empty. The watcher's first tick
#: can run while the fleet is still being adopted; a pass that read the
#: registry then saw no sessions and marked itself finished, and no later
#: pass ran until some session changed (claunch-cfvwg.1: a 2 s pass at boot
#: left the sessions corpus at 0 documents for 18 minutes). One more pass
#: follows each unfinished attempt, ``SESSION_BOOT_RETRY_DELAY`` apart, and
#: the budget caps the wait so a registry that never restores cannot loop.
SESSION_BOOT_RETRY_MAX = 15
SESSION_BOOT_RETRY_DELAY = 2.0

def board_stamp(root: Path, doc: Optional[dict] = None) -> Tuple:
    """``(mtime_ns, size)`` per board file for ``root`` — ``None`` for a file
    that is not there. Equal stamps mean nothing wrote the board.

    The database is asked for by board rather than assembled from ``root``: a
    board can be pointed at a ``.db`` anywhere (:mod:`claude_launcher.beads_db`),
    and a watcher that kept stating ``<root>/.beads/beads.db`` would find
    nothing there and report the board as never written — the index would
    then stay at whatever it held when the path was changed. The exported
    JSONL stays beside the root, which is where ``br`` writes it.

    ``doc`` is the settings document when the caller already holds one read in
    a worker: ``ref_for_root`` otherwise loads it itself, which is a settings
    read on whatever thread called this. The watcher's catch-up calls here on
    the loop (claunch-k655s).
    """
    ref = beads_db.ref_for_root(root, doc)
    paths = [
        Path(ref.db) if ref is not None else root / cli_beads.BEADS_DIR / cli_beads.DB_NAME,
        root / cli_beads.BEADS_DIR / cli_beads.JSONL_NAME,
    ]
    out = []
    for path in paths:
        try:
            st = path.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


class RagService:
    """Indexes per corpus and the search over them.

    ``board`` is the daemon's :class:`daemon.beads.Board` (issues per
    repository root), ``manager`` its session registry. ``config`` is read on
    every call so an edit to ``~/.claude-launcher/.claunch.yaml`` takes effect without a
    restart; ``client_factory`` and ``root_dir`` are the test seams.
    """

    def __init__(
        self,
        *,
        board=None,
        manager=None,
        config: Callable[[], dict] = store.rag_config,
        client_factory: Callable[[dict], RagClient] = RagClient,
        root_dir: Optional[Path] = None,
        briefing_for: Optional[Callable[[str], Optional[dict]]] = None,
    ) -> None:
        self.board = board
        self.manager = manager
        self._config = config
        self._client_factory = client_factory
        self._root_dir = root_dir
        self._briefing_for = briefing_for or _cached_briefing
        self.all_docs = None
        #: Session name -> (the key :func:`_session_doc_key` built last time,
        #: the document it produced). ``_docs`` rebuilds a session's document
        #: only when the key moved (claunch-5pn8w); entries for sessions that
        #: left the registry are dropped by the pass that stops seeing them.
        self._session_docs: Dict[str, Tuple[tuple, Doc]] = {}
        self._indexes: Dict[str, VectorIndex] = {}
        #: Corpus key -> the task opening that key's index in a worker thread,
        #: while it runs (see ``_index``).
        self._loading: Dict[str, asyncio.Task] = {}
        self._progress: Dict[str, Progress] = {}
        #: Query text -> its embedding, newest last (see ``QUERY_CACHE``). The
        #: endpoint and model are part of the key, so changed settings answer
        #: from a fresh vector rather than a stale one.
        self._qvecs: "OrderedDict[Tuple[str, str, str], array]" = OrderedDict()
        self._roots: Dict[str, Optional[Path]] = {}
        # -- the queue (see the module docstring) --
        #: Keys waiting for the consumer, in arrival order; ``_pending`` is
        #: the same set with what each key names, so a second enqueue of a
        #: waiting key joins it instead of queueing it again.
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        #: The key the consumer is working on, cleared after its counters.
        self._in_flight: Optional[str] = None
        self._pending: Dict[str, Tuple[str, Optional[Path]]] = {}
        self._consumer: Optional[asyncio.Task] = None
        # Backfill pause (claunch-fhs7f): while cleared, the consumer holds
        # before dequeuing — queued keys and in-progress bookkeeping stay
        # untouched, and a resume drains from where it stopped. Runtime
        # state only: a daemon restart comes back unpaused.
        self._backfill_paused: bool = False
        self._resume: "asyncio.Event" = asyncio.Event()
        self._resume.set()
        self._watcher: Optional[asyncio.Task] = None
        #: Board roots the watcher stats: every root a producer or a search
        #: ever named, plus the ones the board resolved for a session.
        self._watched: Dict[str, Path] = {}
        self._stamps: Dict[str, Tuple] = {}
        #: Whether the last watcher tick saw the feature configured — the edge
        #: a later-filled ``rag:`` block is caught on.
        self._armed = False
        #: Paces document backfills against ``rag.rate_limit`` (see the class).
        self._limiter = _RateLimiter()
        #: The last selection written to ``active.json`` -- compared to skip
        #: rewriting a file whose content already matches.
        self._active_recorded: Optional[dict] = None
        #: Serialises :meth:`_record_active`, which runs in worker threads.
        self._active_lock = threading.Lock()
        #: Set by :meth:`shutdown`; a hook that fires after it (a late board
        #: write) must not start a consumer on a loop that is closing.
        self._closed = False
        self.consumed = 0
        #: Per producer: keys it queued and requests that joined a waiting
        #: key (see :meth:`enqueue`).
        self.enqueue_sources: Dict[str, Dict[str, int]] = {}
        self.last_consumed_at: Optional[str] = None
        self.last_consumed_key: Optional[str] = None

    # -- config --------------------------------------------------------- #
    def config(self) -> dict:
        try:
            return self._config()
        except store.StoreError:
            return dict(store.RAG_DEFAULTS)

    async def _config_off_loop(self) -> dict:
        """``config()``, with the settings read in a worker (claunch-k655s).

        ``_watch_loop``, ``catch_up`` and ``_consume`` run on the event loop
        and every one of them asked ``config()`` first, so the boot path opened
        the settings file on the loop: eleven calls on a fresh daemon, all of
        them this line (the review measured ``_watch_loop/configured`` 5,
        ``_watch_loop/watch_interval`` 5, ``_consume/ensure_sync`` 1). The
        loop's read stalls every request the daemon is serving, so these three
        callers read it through here instead.

        The read is the whole of what moves: the values then travel down as
        arguments (``cfg`` into ``ensure_sync``, ``configured`` and the
        interval into the tick). Nothing here decides anything from the store's
        cache, so there is no "``None`` means unknown" branch to fold — the
        answer is the file's own, as current as any mutating command's.
        """
        return await asyncio.to_thread(self.config)

    def configured(self) -> bool:
        return store.rag_configured(self.config())

    def _loop_safe_configured(self) -> bool:
        """``configured()`` for a caller that may be on the event loop.

        ``enqueue`` is the one caller left: the search-records change hooks fire
        it straight from a request handler, so ``POST /api/sessions/<name>/
        status-checks/reports`` reached ``store.load`` — a stat and a read of
        the settings file — on the loop (claunch-67um8; the same class as
        claunch-0ephi). It cannot hop to a worker because its answer decides
        whether to queue *now*; a stale one only costs a pass, and the watcher's
        catch-up queues every known board when the ``rag:`` block turns up
        filled in.

        Three cases, in this order:

        · the config does not come from the settings file (a caller passed its
          own ``config``) — the ordinary read is already loop-safe;
        · off the loop — the ordinary read, unchanged;
        · on the loop with the file-backed config — the store's cache, which
          hands out the last parse any thread made without reading. A cache
          with nothing in it, or one read under another home, answers "not
          configured" — ``None`` here means *unknown*, not *off*, and this
          branch folds it into that answer. **That fold is the decision
          claunch-k655s asked for, and it is taken deliberately**: the branch
          keeps ``False`` rather than reverting to an off-loop ``store.load()``
          (which would put the read back on the request path), because the
          request this drops is recovered by the catch-up named above. The
          test ``test_a_cold_cache_drops_the_request_and_catch_up_covers_it``
          pins both halves of that claim.

        The boot path no longer comes through here: ``_watch_loop``,
        ``catch_up`` and ``_consume`` read the document in a worker
        (``_config_off_loop``) and pass it down, which is what removed the
        eleven loop-thread ``store.load`` calls claunch-tcbh5's review
        measured.
        """
        if self._config is not store.rag_config or not store._on_loop_thread():
            return self.configured()
        cached = store.cached()
        return cached is not None and store.rag_configured(store.rag_config(cached))

    def _client(self, cfg: dict) -> RagClient:
        return self._client_factory(cfg)

    # -- corpora -------------------------------------------------------- #
    def _key(self, kind: str, root: Optional[Path]) -> str:
        if kind == "beads":
            digest = hashlib.sha1(str(root or "").encode("utf-8", "replace")).hexdigest()[:12]
            return f"beads-{digest}"
        return kind

    @staticmethod
    def _kind_of_key(key: str) -> str:
        """The corpus a collection key belongs to, under its current name.

        A board key carries a hash; a collection opened under the pre-rename
        on-disk name (``all``) is the combined corpus, ``unified``.
        """
        if key.startswith("beads-"):
            return "beads"
        if key == LEGACY_STORAGE_NAME:
            return "unified"
        return key

    async def _index(self, kind: str, root: Optional[Path], cfg: dict) -> VectorIndex:
        """The corpus's index, opened and loaded in a worker thread.

        Opening a collection is ``zvec.open`` plus one pass over its fields.
        On the live daemon's corpora that held the event loop for 3.8 s after
        a restart (claunch-fh8u1.1, py-spy of pid 67196), and every terminal
        socket waits on that loop. zvec releases the GIL while it opens: on a
        copy of the live ``sessions`` collection the open took 0.6-0.9 s in a
        thread and the main thread's longest gap meanwhile was 3.3 ms.

        One key is opened once: a second caller waits for the first open
        rather than opening the directory again, which its exclusive lock
        would refuse. The open runs as its own task, so a caller cancelled
        while it waits does not leave a loaded collection nobody registered.
        """
        key = self._key(kind, root)
        model = str(cfg.get("embedding_model") or "")
        model_key = str(cfg.get("model_key") or "")
        # The collection's identity: the preset's ``db`` when it names one,
        # else the model key (claunch-fhs7f.1).
        store_key = str(cfg.get("db") or "") or model_key
        dims = int(cfg.get("dimensions") or 0)
        signature = content_hash(str(cfg.get("base_url") or ""), model, str(dims))
        self._roots[key] = root
        # A file read and an atomic write: off the loop (claunch-0ephi.4).
        await asyncio.to_thread(self._record_active, cfg)
        while True:
            index = self._indexes.get(key)
            if _index_fits(index, model, dims, signature, store_key):
                return index
            task = self._loading.get(key)
            if task is None:
                base = self._root_dir if self._root_dir is not None else paths.rag_dir()
                fresh = VectorIndex(
                    self._index_path(base, key, cfg),
                    model=model, dims=dims, signature=signature, model_key=store_key)
                # Out of the table before the thread starts: the old
                # collection is closed there, and nothing should pick it up
                # meanwhile.
                self._indexes.pop(key, None)
                task = asyncio.ensure_future(self._swap_index(key, index, fresh))
                self._loading[key] = task
                task.add_done_callback(lambda done, key=key: self._loading.pop(key, None))
            # An open started under other settings is waited for and then
            # checked again, like the table above.
            await asyncio.shield(task)

    def _index_path(self, base: Path, key: str, cfg: dict) -> Path:
        """The collection directory for this corpus under the resolved model.

        Without a preset the path is what it always was (``<key>.zvec``) —
        existing collections keep serving. With one, the store's identity is
        the preset's ``db`` when it names one and its ``model_key`` otherwise:
        same key, same directory, so presets that reach the same real model
        through different providers or name aliases reuse one collection
        instead of embedding the corpus again, and a preset whose ``db``
        outlives a model swap keeps reading the vectors it already has
        (claunch-fhs7f.1). A preset whose key matches the collection built
        before presets existed adopts that directory rather than starting a
        second copy of the same model's vectors.
        """
        legacy = base / f"{key}.zvec"
        previous = _previous_name(key)
        if previous:
            # The directory was not moved yet (the rename lands in a window the
            # operator opens): read the vectors under the old name rather than
            # creating a second, empty collection beside it (claunch-7aujp.1).
            previous_legacy = base / f"{previous}.zvec"
            if not legacy.is_dir() and previous_legacy.is_dir():
                legacy = previous_legacy
        slug = str(cfg.get("db") or cfg.get("model_key") or "").strip()
        if not slug:
            return legacy
        slugged = base / f"{key}.{slug}.zvec"
        if slugged.is_dir():
            return slugged
        if previous:
            previous_slugged = base / f"{previous}.{slug}.zvec"
            if previous_slugged.is_dir():
                return previous_slugged
        dims = int(cfg.get("dimensions") or 0)
        meta = _stored_meta(legacy)
        meta_key = ""
        if meta is not None:
            meta_key = str(meta.get("model_key") or "") or store.rag_model_key_slug(
                str(meta.get("model") or ""))
        if meta_key == slug and (not dims or int(meta.get("dims") or 0) == dims):
            return legacy
        return slugged

    def _record_active(self, cfg: dict) -> None:
        """Remember which model answers, in ``<rag dir>/active.json``.

        Written whenever the resolved selection changes (and once per boot):
        which preset is in force, which embedding model and store identity it
        resolved to, and through which connection. The record is how a switch
        is read back later — the index files show a model name, this file
        shows the selection that put it there.
        """
        if not store.rag_configured(cfg):
            return
        with self._active_lock:
            self._write_active(cfg)

    def _write_active(self, cfg: dict) -> None:
        record = {
            "model_key": str(cfg.get("model_key") or ""),
            "db": str(cfg.get("db") or ""),
            "preset": str(cfg.get("preset") or ""),
            "embedding_model": str(cfg.get("embedding_model") or ""),
            "source": str(cfg.get("source") or "custom"),
            "connection": str(cfg.get("profile") or cfg.get("base_url") or ""),
            "recorded_at": _now_iso(),
        }
        if record == self._active_recorded:
            return
        base = self._root_dir if self._root_dir is not None else paths.rag_dir()
        path = base / "active.json"
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        stale = {
            "model_key": str(existing.get("model_key") or ""),
            "db": str(existing.get("db") or ""),
            "preset": str(existing.get("preset") or ""),
            "embedding_model": str(existing.get("embedding_model") or ""),
            "source": str(existing.get("source") or "custom"),
            "connection": str(existing.get("connection") or ""),
            "recorded_at": str(existing.get("recorded_at") or ""),
        } if isinstance(existing, dict) else None
        if stale is not None and all(stale[k] == record[k] for k in (
            "model_key", "db", "preset", "embedding_model", "source", "connection"
        )):
            record["recorded_at"] = stale["recorded_at"]
        try:
            base.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(path) as tmp:
                tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
                atomic.replace(tmp, path)
            self._active_recorded = record
        except OSError:
            pass

    def active_record(self) -> dict:
        """The last selection this daemon wrote, or ``{}`` before the first."""
        base = self._root_dir if self._root_dir is not None else paths.rag_dir()
        try:
            data = json.loads((base / "active.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    async def _swap_index(self, key: str, old: Optional[VectorIndex], fresh: VectorIndex) -> VectorIndex:
        def work() -> None:
            if old is not None:
                # The collection locks its directory, so the replacement
                # cannot open it until this one lets go.
                old.close()
            fresh.load()
            # Opening is where a corpus that has been synced for days meets
            # its segment pile: merge before the index starts answering, in
            # this worker thread (see ``VectorIndex.compact``).
            fresh.compact()

        await asyncio.to_thread(work)
        if self._closed:
            fresh.close()
            raise RagError("rag: service is shutting down")
        self._indexes[key] = fresh
        return fresh

    def _progress_of(self, key: str) -> Progress:
        prog = self._progress.get(key)
        if prog is None:
            prog = Progress()
            self._progress[key] = prog
        return prog

    async def _docs(self, kind: str, root: Optional[Path],
                    prog: Optional["Progress"] = None) -> List[Doc]:
        """The corpus's documents, reporting how far the read has gone into
        ``prog`` when a sync pass is the caller (claunch-cfvwg.3)."""
        if kind == "unified":
            return await self.all_docs(prog) if self.all_docs else []
        if kind == "beads":
            if self.board is None or root is None:
                return []
            if prog is not None:
                prog.boards_total = 1
                prog.boards_done = 0
            issues = await self.board.issues(root)
            if prog is not None:
                prog.boards_done = 1
            return [issue_doc(i) for i in issues if i.get("id")]
        if kind == "sessions":
            if self.manager is None:
                return []
            infos = []
            for session in self.manager.list():
                sdef = getattr(session, "sdef", None)
                if sdef is None:
                    continue
                infos.append({
                    "name": getattr(sdef, "name", ""),
                    "task": getattr(sdef, "task", None),
                    "identity": getattr(sdef, "identity", None),
                    "note": getattr(sdef, "note", None),
                    "role": getattr(sdef, "role", None),
                    "issue": getattr(sdef, "issue", None),
                    "cwd": getattr(sdef, "cwd", None),
                    "status": _status_of(session),
                })
            # One batched read of the archive for the whole list, not one read
            # per session, and off the event loop: it opens SQLite and walks a
            # few hundred rows, and ``_docs`` runs on the loop. It answers {}
            # when the archive cannot be read (its own guard), which leaves
            # every document exactly as it was before this field existed.
            # Imported here for the same reason ``_cached_briefing`` below does
            # it: this module is loaded early and briefing is the heavy one.
            from . import briefing

            history = await asyncio.to_thread(
                briefing.past_one_lines, [info["name"] for info in infos])
            seen: set = set()
            held: Dict[str, Doc] = {}
            stale: List[Tuple[str, tuple, dict, Optional[dict]]] = []
            for info in infos:
                info["past_one_lines"] = history.get(info["name"]) or []
                brief = self._briefing_for(info["name"])
                # Rebuild only what moved: the document build (two regex
                # walks and a paragraph split per session) is what made a
                # pass cost ~1 s of loop time (claunch-5pn8w).
                key = _session_doc_key(info, brief)
                seen.add(info["name"])
                hit = self._session_docs.get(info["name"])
                if hit is not None and hit[0] == key:
                    held[info["name"]] = hit[1]
                    continue
                stale.append((info["name"], key, info, brief))
            if stale:
                # The build is pure work over a snapshot of the registry row
                # and its briefing, and a cold pass builds every session in
                # the fleet -- seconds of loop time at once (claunch-cfvwg.4,
                # 3.5 s on 3,991 sessions). Hand the whole miss list to one
                # worker thread and keep the cache update here on the loop.
                built = await asyncio.to_thread(_build_session_docs, stale)
                for name, key, doc in built:
                    self._session_docs[name] = (key, doc)
                    held[name] = doc
            docs = [held[info["name"]] for info in infos]
            for name in [n for n in self._session_docs if n not in seen]:
                del self._session_docs[name]
            return docs
        raise ValueError(f"unknown corpus {kind!r}")

    async def resolve_root(self, cwd: Optional[str],
                           verdicts: Optional[Dict[str, bool]] = None) -> Optional[Path]:
        """The board root ``cwd`` belongs to, or ``None`` when it has none.

        ``verdicts`` is a caller's per-pass memo of :meth:`Board.has_board` by
        root. The corpus pass resolves every registered session -- 3,325 on
        this machine, in 553 directories under a handful of roots -- and asked
        ``has_board`` (a settings load and a stat or three) for each one:
        73,222 calls and 38 s of CPU in ten minutes (claunch-lrt95.8). The
        answer is the root's, so one pass asks it once per root.
        """
        if self.board is None or not cwd:
            return None
        root = await self.board.root_for(cwd)
        if root is None:
            return None
        key = str(root)
        if verdicts is not None and key in verdicts:
            ok = verdicts[key]
        else:
            ok = await self.board.has_board_async(root)
            if verdicts is not None:
                verdicts[key] = ok
        return root if ok else None

    # -- syncing -------------------------------------------------------- #
    def ensure_sync(
        self, kind: str, root: Optional[Path], *, force: bool = False,
        cfg: Optional[dict] = None,
    ) -> Progress:
        """Start a sync for the corpus unless one is running; return its progress.

        ``cfg`` is the settings document when the caller is on the event loop
        and has read it in a worker already (``_watch_loop`` and ``_consume``
        do, through ``_config_off_loop``); without it this reads the file
        itself, which is what an off-loop caller can do.

        A forced request that arrives while a pass is running is remembered on
        the progress (``force_pending``) and runs as one more pass when the
        current one ends — returning the running progress unchanged was how a
        Rebuild clicked mid-sync disappeared without a trace (claunch-i2i95).
        """
        if cfg is None:
            cfg = self.config()
        key = self._key(kind, root)
        prog = self._progress_of(key)
        if prog.task is not None and not prog.task.done():
            if force:
                prog.force_pending = True
            return prog
        if not store.rag_configured(cfg):
            prog.error = "rag: block not configured"
            return prog
        prog.force_pending = False
        prog.cancel_requested = False
        prog.task = asyncio.create_task(self._sync(kind, root, cfg, prog, force))
        return prog

    def progress(self, kind: str, root: Optional[Path] = None) -> Progress:
        """The progress object a route reads before and after asking for a pass."""
        return self._progress_of(self._key(kind, root))

    def cancel_sync(self, kind: str, root: Optional[Path] = None) -> dict:
        """Stop the pass a corpus is running, at its next group boundary.

        A rebuild could not be stopped before this: the only pause route holds
        the *next* corpus and the running pass finishes (claunch-i2i95). What
        was embedded so far is kept — the pass saves before it returns — and
        the collection may be partial, which the status row shows.
        """
        key = self._key(kind, root)
        prog = self._progress_of(key)
        if prog.task is None or prog.task.done():
            return {"key": key, "running": False, "cancelled": False}
        prog.cancel_requested = True
        prog.force_pending = False
        return {"key": key, "running": True, "cancelled": True}

    async def _sync(self, kind: str, root: Optional[Path], cfg: dict, prog: Progress, force: bool) -> None:
        prog.error = None
        prog.started_at = _now_iso()
        prog.finished_at = None
        prog.runs += 1
        # Set when this pass gave up on a fleet that was still restoring; the
        # ``finally`` below leaves ``finished_at`` null and queues one more.
        boot_retry = False
        try:
            index = await self._index(kind, root, cfg)
            # The corpus read is the long, silent stage (board listings and
            # ``bd show``); the stage and its board counters are published
            # before it starts so status tells a slow pass from a stuck one
            # (claunch-cfvwg.3).
            prog.phase = "docs"
            prog.boards_done = 0
            prog.boards_total = 0
            docs = await self._docs(kind, root, prog)
            # A pass over sessions cannot be trusted while the boot restore
            # is still adopting the fleet: the registry answers with the part
            # it has adopted so far (often none), and finishing on that both
            # records "synced" for a corpus that is missing the fleet and,
            # worse, lets ``_reconcile`` drop the rows a previous daemon
            # indexed (claunch-cfvwg.1). The pass is not finished -- no
            # reconcile, no ``finished_at`` -- and one more follows shortly,
            # bounded by ``SESSION_BOOT_RETRY_MAX`` so a registry that never
            # restores ends honestly empty.
            if self._reads_sessions(kind) and self._fleet_restoring():
                if prog.boot_retries < SESSION_BOOT_RETRY_MAX:
                    prog.boot_retries += 1
                    boot_retry = True
                    prog.phase = None
                    return
            prog.boot_retries = 0
            prog.phase = "reconcile"
            # Writes go to a worker: each is a zvec call (a destroy, deletes,
            # one update per changed document) and ran on the event loop.
            stale = await pools.background(
                self._reconcile, index, docs, force, int(cfg.get("dimensions") or 0))
            prog.total = len(docs)
            prog.pending = len(stale)
            prog.indexed = prog.total - prog.pending
            if not stale:
                await index.save_soon()
                await self._compact_if_due(index)
                return
            prog.phase = "embed"
            client = self._client(cfg)
            batch = max(1, int(cfg.get("batch") or 1))
            # Embed document by document in groups whose chunk count fits one
            # request. The file is written once for the pass, not once per
            # group: a save serialises the whole index, so on a large corpus
            # a per-group save rewrote hundreds of megabytes hundreds of
            # times. What an interrupted pass had embedded is still kept --
            # the error paths below write it.
            group: List[Doc] = []
            chunks = 0
            limit = int(cfg.get("rate_limit") or 0)
            for doc in stale:
                # The cancel is cooperative: a group already embedding is not
                # torn mid-request, the pass stops before the next one and
                # keeps what it wrote (claunch-i2i95).
                if prog.cancel_requested:
                    break
                if group and chunks + len(doc.chunks) > batch:
                    await self._embed_group(client, index, group, prog, limit)
                    group, chunks = [], 0
                group.append(doc)
                chunks += len(doc.chunks)
            if group and not prog.cancel_requested:
                await self._embed_group(client, index, group, prog, limit)
            await index.save_soon()
            await self._compact_if_due(index)
        except RagError as exc:
            prog.error = str(exc)
            index = self._indexes.get(self._key(kind, root))
            if index is not None:
                await index.save_soon()
        except asyncio.CancelledError:
            # Shutdown is the only caller that cancels a pass. What was
            # embedded is written here rather than left to the next daemon:
            # an embedding pass costs minutes of endpoint calls that would
            # otherwise be repeated.
            index = self._indexes.get(self._key(kind, root))
            if index is not None:
                if self._closed:
                    # A merge this pass started may still hold the index's
                    # write lock in a worker thread, and ``save()`` waits for
                    # that lock. Waiting here stops the loop, and with it the
                    # budgets ``shutdown`` just set: measured 28.7 s of a 5 s
                    # budget with one loop tick when the merge was gated
                    # (claunch-4rie4 review). The save gets the pass's own
                    # budget, off the loop -- what it does not get is the
                    # right to delay the successor.
                    saves = [asyncio.ensure_future(asyncio.to_thread(index.save))]
                    await _await_bounded(saves, SHUTDOWN_TASK_WAIT)
                else:
                    index.save()
            raise
        except Exception as exc:  # a corpus read failed; say so, keep the daemon
            prog.error = f"{type(exc).__name__}: {exc}"
            index = self._indexes.get(self._key(kind, root))
            if index is not None:
                await index.save_soon()
        finally:
            # No stage outlives its pass: a stale ``phase`` would make an
            # idle row read as still working (claunch-cfvwg.3).
            prog.phase = None
            if boot_retry and not prog.cancel_requested and not self._closed:
                # Not finished: the row must not read as a completed sync,
                # and the next attempt is queued a wait away so the fleet
                # restore can land in between (claunch-cfvwg.1).
                prog.finished_at = None
                prog.task = asyncio.create_task(
                    self._boot_retry_pass(prog, kind, root))
            else:
                # A canceled retry chain ends here instead of re-arming: the
                # user stopped this row, and a pass they cancelled must not
                # be started again behind their back (review of
                # claunch-cfvwg.1).
                prog.finished_at = _now_iso()
                # A forced request that arrived during this pass is not dropped:
                # it runs as one more pass now that this one is over. The flag is
                # cleared first so the follow-up pass cannot re-arm itself. A
                # cancel discards a forced pass queued behind the one it stopped
                # — the two requests are opposite, and leaving the flag set would
                # draw "재색인 예약" on a row no pass is going to visit.
                if prog.cancel_requested:
                    prog.force_pending = False
                elif prog.force_pending and not self._closed:
                    prog.force_pending = False
                    cfg_now = self.config()
                    if store.rag_configured(cfg_now):
                        prog.task = asyncio.create_task(
                            self._sync(kind, root, cfg_now, prog, True))

    def _reads_sessions(self, kind: str) -> bool:
        """Whether a corpus's documents come from the session registry."""
        return kind == "sessions" or (kind == "unified" and self.all_docs is not None)

    def _fleet_restoring(self) -> bool:
        """Whether the boot restore is still adopting the previous fleet.

        ``Manager.restoring`` is up from before the port binds until the last
        record is adopted; a manager without it (a test double, a daemon that
        never restores) reads as done.
        """
        return bool(self.manager is not None and getattr(self.manager, "restoring", False))

    async def _boot_retry_pass(self, prog: Progress, kind: str,
                               root: Optional[Path]) -> None:
        """One more pass over the same corpus after the fleet was restoring.

        The delay lets the restore land between passes; the pass itself is
        the ordinary one, so a second look at a still-restoring fleet retries
        again until ``SESSION_BOOT_RETRY_MAX`` (claunch-cfvwg.1). ``kind`` and
        ``root`` are carried over: a unified pass has to retry the unified
        corpus, not the sessions one, or its counts land on the wrong row
        (review of claunch-cfvwg.1).
        """
        try:
            await asyncio.sleep(SESSION_BOOT_RETRY_DELAY)
            if self._closed:
                return
            # A producer (an enqueue from the watcher or a change hook) may
            # have started a pass during the wait; that one reads the fleet
            # as it is now, so this retry is redundant.
            pending = prog.task
            if pending is not None and pending is not asyncio.current_task() and not pending.done():
                return
            if prog.cancel_requested:
                # The row was stopped while we waited: end the chain here
                # rather than start the pass the user cancelled (review of
                # claunch-cfvwg.1).
                prog.force_pending = False
                prog.finished_at = _now_iso()
                return
            cfg_now = self.config()
            if store.rag_configured(cfg_now):
                prog.task = asyncio.create_task(
                    self._sync(kind, root, cfg_now, prog, False))
        except asyncio.CancelledError:
            raise

    async def _compact_if_due(self, index: VectorIndex) -> None:
        """Merge an index whose segments have piled up, on the background pool.

        The check is a directory listing on the loop; the merge is zvec's
        ``optimize`` in a worker thread -- 3.9 s and several GB rewritten on
        the live sessions collection (claunch-4rie4).

        No merge starts once shutdown has begun: a cancelled pass writes what
        it embedded under the index's write lock, and a merge holding that
        lock would keep the shutdown waiting on it (claunch-4rie4 review).
        """
        if self._closed or not index.compaction_due():
            return
        await pools.background(index.compact)

    async def compact(self, *, force: bool = False) -> List[Dict[str, Any]]:
        """Merge the segments of every open index; what each one looked like.

        ``force`` merges regardless of the threshold -- the manual path behind
        ``POST /api/rag/compact`` and ``claunch rag compact``. Each merge runs
        in a worker thread, one index at a time: a collection's own merge is
        I/O-bound, and a daemon that merges three at once would starve the
        loop's disk for the rest of its work.
        """
        results: List[Dict[str, Any]] = []
        for key, index in list(self._indexes.items()):
            before = index.segment_count()
            merged = await pools.background(index.compact, 0 if force else COMPACT_AT_SEGMENTS)
            results.append({
                "key": key,
                "segments_before": before,
                "segments_after": index.segment_count(),
                "compacted": merged,
            })
        return results

    @staticmethod
    def _reconcile(index: VectorIndex, docs: List[Doc], force: bool, dims: int) -> List[Doc]:
        """Bring the index's rows in line with ``docs``; return what to embed.

        Runs in a worker thread (see :meth:`_sync`).
        """
        if force:
            index.clear()
            index.dims = dims
        stale, _gone = index.reconcile(docs)
        return stale

    @staticmethod
    def _put_group(index: VectorIndex, group: List[Doc], vecs: List[array]) -> None:
        """Write a group's vectors; runs in a worker thread."""
        pos = 0
        for doc in group:
            n = len(doc.chunks)
            index.put(doc, vecs[pos:pos + n])
            pos += n

    async def _embed_group(self, client: RagClient, index: VectorIndex, group: List[Doc], prog: Progress, limit: int = 0) -> None:
        texts = [c for d in group for c in d.chunks]
        # One client.embed is one HTTP request per batch slice; the limiter
        # counts requests, not texts, so a group pays for the calls it makes.
        await self._limiter.acquire(math.ceil(len(texts) / max(1, int(client.batch or 1))), limit)
        owners = [doc_session(d) for d in group for _ in d.chunks]
        vecs = await client.embed(texts, owners=owners)
        await pools.background(self._put_group, index, group, vecs)
        prog.indexed += len(group)
        prog.pending = max(0, prog.pending - len(group))

    async def wait_sync(self, prog: Progress, budget: float) -> None:
        """Give a running sync up to ``budget`` seconds to finish."""
        task = prog.task
        if task is None or task.done() or budget <= 0:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=budget)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return
        except Exception:
            return

    # -- the queue: producers ------------------------------------------- #
    def enqueue(self, kind: str, root: Optional[Path] = None, *, source: str = "other") -> bool:
        """Ask for a sync of one corpus; ``True`` when it was queued.

        ``False`` means nothing happened: the feature is off (the queue must
        not grow for a daemon nobody configured search on), no event loop is
        running to consume it, or the same key is already waiting — the
        request joins that one. A key whose sync is *running* is not
        waiting, so it queues again and runs once more after the current
        pass: a change that landed mid-sync gets its own pass.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown corpus {kind!r}")
        if kind in ("sessions", "unified"):
            root = None
        elif root is None:
            return False
        if root is not None:
            # Remembered even while the feature is off: the catch-up that
            # runs when the block is filled in should cover this board too.
            self._watched[str(root)] = root
        if self._closed or not self._loop_safe_configured():
            return False
        key = self._key(kind, root)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        # Who asks for passes, and how often a request finds its key already
        # waiting: a pass ran every 3-13 s and the producers could only be
        # told apart by inference (claunch-lrt95.19).
        counts = self.enqueue_sources.setdefault(source, {"queued": 0, "joined": 0})
        if key in self._pending:
            counts["joined"] += 1
            return False
        counts["queued"] += 1
        self._pending[key] = (kind, root)
        self._queue.put_nowait(key)
        self._ensure_consumer()
        return True

    def on_board_write(self, root: Path) -> None:
        """The board's write hook: the daemon just wrote ``root``'s board
        through ``br``. Re-stamp the files first so the watcher does not
        queue the same write a second time on its next tick.

        The board runs its write hooks on whatever thread performed the write,
        and on this daemon that is the event loop. So the settings load that
        ``beads_db.ref_for_root`` makes when it is handed no document has to be
        replaced by one document handed in from here (claunch-k655s).

        ``store.cached()`` is not that document: an empty cache is ``None``,
        and ``ref_for_root`` reads ``None`` as "no document was handed to me"
        and loads the file itself — the loop read this hook exists to avoid
        (review of ca3f05cdf). ``store.load()`` is: inside ``_DISK_TTL`` it
        answers from the parse ``cached()`` just missed, so a daemon whose
        settings are already parsed reads no file here at all. The first write
        after a boot still parses once, on the loop, and that residue is stated
        rather than hidden.
        """
        try:
            self._stamps[str(root)] = board_stamp(root, store.load())
        except Exception:
            pass
        self.enqueue("beads", root, source="board-write")
        if self.all_docs:
            self.enqueue("unified", source="board-write")

    def on_sessions_changed(self, *_args) -> None:
        """The registry's change hook."""
        self._sessions_changed("registry")

    def on_session_exit(self, *_args) -> None:
        """The registry's exit hook (called with the session)."""
        self._sessions_changed("session-exit")

    def on_briefing_persisted(self, *_args) -> None:
        """The briefing cache's persist hook."""
        self._sessions_changed("briefing")

    def _sessions_changed(self, source: str) -> None:
        self.enqueue("sessions", source=source)
        if self.all_docs:
            self.enqueue("unified", source=source)

    def watch(self, root: Optional[Path]) -> None:
        """Have the watcher stat ``root``'s board from now on."""
        if root is not None and self.board is not None and self.board.has_board(root):
            self._watched[str(root)] = root

    def known_roots(self) -> List[Path]:
        """Every board root this daemon knows: the ones a session's directory
        resolved to, the ones a search or a producer named."""
        roots: Dict[str, Path] = dict(self._watched)
        if self.board is not None:
            # A copy: the board resolves roots from other threads (a session's
            # directory, a search), and iterating the live table raised
            # "dictionary changed size during iteration" out of the watcher
            # tick (claunch-4rie4: 19:53:57, one tick skipped).
            for root in dict(getattr(self.board, "_roots", {})).values():
                if root is not None and self.board.has_board(root):
                    roots.setdefault(str(root), root)
        for key, root in self._roots.items():
            if key != "sessions" and root is not None:
                roots.setdefault(str(root), root)
        return list(roots.values())

    async def catch_up(self, cfg: Optional[dict] = None) -> int:
        """Queue every known board and the fleet — at boot, and when the
        ``rag:`` block turns up filled in. The number of keys queued.

        ``cfg`` is the settings document read in a worker by a loop caller
        (``_watch_loop``); without it this reads the file itself.
        """
        if cfg is None:
            cfg = await self._config_off_loop()
        if not store.rag_configured(cfg):
            return 0
        if self.board is not None and self.manager is not None:
            cwds = []
            for session in self.manager.list():
                sdef = getattr(session, "sdef", None)
                cwd = getattr(sdef, "cwd", None)
                if cwd:
                    cwds.append(str(cwd))
            resolve = getattr(self.board, "_resolve_roots", None)
            if resolve is not None and cwds:
                try:
                    await resolve(cwds)
                except Exception:
                    pass
        queued = 0
        for root in self.known_roots():
            self._stamps.setdefault(str(root), board_stamp(root, cfg))
            if self.enqueue("beads", root, source="catch-up"):
                queued += 1
        if self.enqueue("sessions", source="catch-up"):
            queued += 1
        if self.all_docs and self.enqueue("unified", source="catch-up"):
            queued += 1
        return queued

    # -- the queue: consumer and watcher -------------------------------- #
    def start(self) -> None:
        """Start the watcher (and, at once, the boot catch-up). The consumer
        starts itself on the first enqueue, so a service that never sees one
        never runs a task."""
        self._closed = False
        if self._watcher is None:
            self._watcher = asyncio.get_running_loop().create_task(self._watch_loop())

    async def shutdown(self) -> None:
        """Cancel the watcher, the consumer and any sync in flight, then close.

        A cancelled pass writes what it embedded before it re-raises, so the
        next daemon resumes from there rather than embedding it again.

        Every wait is bounded (claunch-4rie4). A pass writing through a
        cancelled worker, an open that cannot be stopped, and a collection
        close that flushes to disk all sit in I/O; on 2026-11-12 the disk was
        100% busy at every slow restart and this hook held one of them for
        121.3 s. The successor is spawned only after this returns, so that
        wait was the whole outage. What a budget abandons is named in the log
        with its stage, and the process ends anyway -- a collection lock a
        close did not release goes with the process.
        """
        began = time.monotonic()
        self._closed = True
        tasks = [self._watcher, self._consumer]
        self._watcher = self._consumer = None
        tasks.extend(p.task for p in self._progress.values() if p.task is not None)
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        task_left = await _await_bounded([t for t in tasks if t is not None],
                                         SHUTDOWN_TASK_WAIT)
        tasks_took = time.monotonic() - began

        # An open in a worker thread cannot be stopped, and cancelling the
        # task waiting on it would leave the collection it opens unclosed.
        # Seeing ``_closed``, it closes that collection itself.
        open_began = time.monotonic()
        open_left = await _await_bounded(list(self._loading.values()), SHUTDOWN_OPEN_WAIT)
        open_took = time.monotonic() - open_began

        self._pending.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
        # Each collection holds an exclusive lock on its directory, and the
        # lock outlives the process only if the handle is never released. A
        # daemon restart starts the next process while this one is still
        # unwinding, so the indexes let go here rather than at exit. They let
        # go concurrently and off the loop: a close flushes to disk, and
        # running that on the loop starved the very tasks this shutdown had
        # just cancelled (the ``_stop_loop_lag`` hook once reported the
        # 100.7 s the loop spent blocked here, claunch-4rie4).
        close_began = time.monotonic()
        indexes = list(self._indexes.values())
        self._indexes.clear()
        closers = [asyncio.ensure_future(asyncio.to_thread(index.close))
                   for index in indexes]
        close_left = await _await_bounded(closers, SHUTDOWN_CLOSE_WAIT)
        close_took = time.monotonic() - close_began

        took = time.monotonic() - began
        if took >= SHUTDOWN_LOG_AT:
            log.info(
                "rag shutdown took %.1fs; tasks %.1fs%s, opens %.1fs%s, closes %.1fs%s",
                took, tasks_took, f" ({task_left} abandoned)" if task_left else "",
                open_took, f" ({open_left} abandoned)" if open_left else "",
                close_took, f" ({close_left} abandoned)" if close_left else "",
            )

    def _ensure_consumer(self) -> None:
        if self._consumer is None or self._consumer.done():
            self._consumer = asyncio.get_running_loop().create_task(self._consume_loop())

    def pause_backfill(self) -> bool:
        """Hold the consumer before it dequeues the next key.

        Keys already queued keep their order and wait; the key a pass is
        mid-flight on finishes its pass. Returns the resulting paused state
        (always ``True``).
        """
        self._backfill_paused = True
        self._resume.clear()
        return True

    def resume_backfill(self) -> bool:
        """Let the consumer drain the queue again; returns the resulting
        paused state (always ``False``)."""
        self._backfill_paused = False
        self._resume.set()
        return False

    def backfill_paused(self) -> bool:
        return self._backfill_paused

    async def _consume_loop(self) -> None:
        while True:
            # Held here, not mid-pass: a pause never cancels embedding work
            # in flight, it only stops the next key from starting.
            await self._resume.wait()
            key = await self._queue.get()
            # Re-check after dequeue: an idle consumer parks inside get(),
            # so a pause that arrives in that window has already let this
            # key through the gate above. Without this second wait the pass
            # would start while paused — measured live by the claunch-fhs7f
            # peer review (enqueue on a paused, parked consumer ran
            # immediately). The key stays held here, keeping its order,
            # until a resume lets the loop proceed.
            await self._resume.wait()
            # Out of pending BEFORE the pass runs: an enqueue that lands while
            # this pass reads the corpus queues the key again, behind it.
            kind, root = self._pending.pop(key, (None, None))
            if kind is None:
                continue
            # Held from here until the counters below are written, so
            # ``drain`` does not report a settled queue while this key's
            # bookkeeping is still owed. A pass ends on a thread hop (the
            # index write), so "the pass task is done" arrives a turn before
            # the consumer resumes.
            self._in_flight = key
            try:
                await self._consume(kind, root)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("rag: sync of %s failed", key)
            finally:
                self.consumed += 1
                self.last_consumed_at = _now_iso()
                self.last_consumed_key = key
                self._in_flight = None

    async def _consume(self, kind: str, root: Optional[Path]) -> None:
        prog = self._progress_of(self._key(kind, root))
        # A pass a search started may be mid-flight; it read the corpus before
        # this key was queued, so wait it out and run one of our own after.
        task = prog.task
        if task is not None and not task.done():
            with contextlib.suppress(Exception):
                await asyncio.shield(task)
        cfg = await self._config_off_loop()
        if not store.rag_configured(cfg):
            return
        prog = self.ensure_sync(kind, root, cfg=cfg)
        task = prog.task
        if task is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(task)

    async def drain(self, budget: float = 30.0) -> None:
        """Wait until the queue is empty and no pass is running (tests, and
        the reindex route's callers that want a settled index)."""
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            busy = bool(self._pending) or not self._queue.empty()
            busy = busy or self._in_flight is not None
            busy = busy or any(p.task is not None and not p.task.done() for p in self._progress.values())
            if not busy:
                return
            await asyncio.sleep(0.01)

    def watch_interval(self) -> float:
        return _watch_interval_of(self.config())

    async def _watch_loop(self) -> None:
        # The boot catch-up rides the watcher's first tick so a daemon that
        # restarted fills the gap the previous one left.
        first = True
        while True:
            try:
                # One worker read per tick, and the values travel down from it:
                # the loop used to ask ``config()`` twice here (claunch-k655s).
                cfg = await self._config_off_loop()
                interval = _watch_interval_of(cfg)
                configured = store.rag_configured(cfg)
                if configured and (first or not self._armed):
                    await self.catch_up(cfg)
                self._armed = configured
                first = False
                if configured and interval > 0:
                    for root in await asyncio.to_thread(self._watch_tick, cfg):
                        self._board_moved(root)
                    await asyncio.sleep(interval)
                else:
                    await asyncio.sleep(interval if interval > 0 else WATCH_IDLE)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("rag: board watcher tick failed")
                await asyncio.sleep(WATCH_IDLE)

    def _watch_tick(self, cfg: Optional[dict] = None) -> List[Path]:
        """One pass over the watched boards; the roots whose files moved.
        Blocking on stat only — call it in a thread. A root seen for the
        first time is stamped, not reported: the boot catch-up queued it.

        ``cfg`` is the document the loop's tick read in a worker; without it
        every :func:`board_stamp` loads the settings itself, in whatever thread
        this runs (handy off the loop, wasteful on it)."""
        moved: List[Path] = []
        for root in self.known_roots():
            key = str(root)
            stamp = board_stamp(root, cfg)
            before = self._stamps.get(key)
            self._stamps[key] = stamp
            if before is not None and stamp != before:
                moved.append(root)
        return moved

    def _board_moved(self, root: Path) -> None:
        """A write the daemon did not make: its listing cache is stale too."""
        if self.board is not None:
            invalidate = getattr(self.board, "invalidate", None)
            if invalidate is not None:
                invalidate(root)
        self.enqueue("beads", root, source="board-watch")
        if self.all_docs:
            self.enqueue("unified", source="board-watch")

    def queue_view(self) -> dict:
        return {
            "depth": self._queue.qsize(),
            "pending": sorted(self._pending),
            "consumer": bool(self._consumer is not None and not self._consumer.done()),
            "watcher": bool(self._watcher is not None and not self._watcher.done()),
            "watch_interval": self.watch_interval(),
            "watched": sorted(self._watched),
            "consumed": self.consumed,
            "last_consumed_at": self.last_consumed_at,
            "last_consumed_key": self.last_consumed_key or None,
            # source -> {"queued": new keys, "joined": requests that found
            # their key already waiting}, since this service started.
            "sources": {name: dict(c) for name, c in sorted(self.enqueue_sources.items())},
        }

    # -- search --------------------------------------------------------- #
    async def _query_vector(self, client: RagClient, cfg: dict, query: str) -> Tuple[array, bool]:
        """The query's embedding, and whether it came from the cache.

        Embedding the query is one endpoint round trip per search, measured at
        6-11 s on this endpoint while the whole search was 30 s. The vector
        depends only on the text, the endpoint and the model, all three of
        which are the key here, so a repeat of the same query skips the call.
        """
        key = (str(cfg.get("base_url") or ""), str(cfg.get("embedding_model") or ""), query)
        hit = self._qvecs.get(key)
        if hit is not None:
            self._qvecs.move_to_end(key)
            return hit, True
        vec = (await client.embed([query], purpose="query"))[0]
        self._qvecs[key] = vec
        while len(self._qvecs) > QUERY_CACHE:
            self._qvecs.popitem(last=False)
        return vec, False

    async def search_stream(
        self,
        kind: str,
        query: str,
        *,
        root: Optional[Path] = None,
        limit: int = 10,
        rerank: bool = True,
        wait: float = 2.0,
        mode: str = "general",
    ) -> AsyncIterator[Tuple[str, dict]]:
        """Answer ``query`` in two stages, as ``(event, view)`` pairs.

        ``ranked`` comes first: the vector ranking with the exact-match head,
        which the zvec index answers in tens of milliseconds. ``reranked``
        follows when the reranker has scored the head of that list -- 1-11 s
        on the measured endpoint, which serves several models at once, so the
        wait is not something the daemon can shorten. A reranker that fails
        after ``ranked`` went out yields ``error`` carrying the same ranked
        view plus the message: the first answer stays usable.

        ``ranked`` says whether a second event is coming (``rerank_pending``),
        so a reader knows whether to keep listening.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown corpus {kind!r}")
        if mode not in ("general", "active") or (mode == "active" and kind != "unified"):
            raise ValueError("mode must be general, or active with kind=unified")
        cfg = self.config()
        if not store.rag_configured(cfg):
            raise RagError("rag: block not configured (base_url, api_key, embedding_model)")
        query = (query or "").strip()
        if not query:
            raise ValueError("empty query")
        prog = self.ensure_sync(kind, root)
        index = await self._index(kind, root, cfg)
        # An index that already holds documents answers now. Waiting on the
        # running sync would add up to ``wait`` seconds to every search for a
        # coverage the answer reports anyway (``index`` below). An empty index
        # has nothing to answer from, so that case still waits.
        if not index.entries:
            await self.wait_sync(prog, wait)
            index = await self._index(kind, root, cfg)
        client = self._client(cfg)
        started = time.monotonic()
        qvec, embed_cached = await self._query_vector(client, cfg, query)
        embed_ms = int((time.monotonic() - started) * 1000)
        candidates = max(limit, int(cfg.get("candidates") or limit))
        excluded = (
            await asyncio.to_thread(self._inactive_from, index, self._live_names())
            if mode == "active" else set()
        )
        rank_args = {"include": index.ids() - excluded} if mode == "active" else {}
        # Retrieve enough passages to avoid spending the candidate budget on
        # one issue's comments. Bound widening to keep vector lookup predictable.
        passages = {}
        if kind == "unified":
            window = candidates
            while True:
                ranked = await asyncio.to_thread(index.rank, qvec, window, **rank_args)
                groups = set()
                for d, _ in ranked:
                    held = index.entries.get(d)
                    if held is not None:
                        groups.add(search_keywords.group_key(d, held.meta))
                if len(groups) >= candidates or len(ranked) < window or window >= candidates * 16:
                    break
                window *= 2
            keywords = await asyncio.to_thread(index.keywords.rank, query, len(index.entries), exclude=excluded)
            exact = await asyncio.to_thread(index.lexical, query, index.size(), exclude=excluded)
            order, scores, passages = await asyncio.to_thread(
                search_keywords.fuse, index, ranked, keywords, exact, candidates)
            # ``keywords`` can name every document in the index (the rank is
            # asked for as many hits as there are entries); building this set
            # on the loop was part of a 3.251 s stall (claunch-6ackf).
            lexical = await asyncio.to_thread(self._lexical_ids, keywords, exact)
        else:
            ranked = await asyncio.to_thread(index.rank, qvec, candidates, **rank_args)
            scores = dict(ranked)
            order = [doc_id for doc_id, _ in ranked]
            lexical = set()
            for doc_id in await asyncio.to_thread(index.lexical, query, limit, exclude=excluded):
                lexical.add(doc_id)
                scores.setdefault(doc_id, 0.0)
                if doc_id in order:
                    order.remove(doc_id)
                order.insert(0, doc_id)
        timing = {"embed_ms": embed_ms, "rerank_ms": None, "embed_cached": embed_cached}
        pending = bool(rerank and cfg.get("rerank_model") and order)
        first = self._search_view(
            kind, query, root, index, prog, order, scores, lexical, {},
            limit=limit, timing=timing, pending=pending,
            passages=passages,
        )
        yield "ranked", first
        if not pending:
            return
        # ``rerank_top`` is the reranker's budget, not a floor under the
        # page size: a screen that asks for 30 results must not silently
        # widen a 12-document rerank to 30 (0.2-0.35 s each on the
        # measured endpoint). Candidates past it keep their vector order
        # behind the reranked head.
        top = [d for d in order if d in index.entries][: max(1, int(cfg.get("rerank_top") or limit))]
        texts = [self._rerank_group_text(index, doc_id, passages.get(doc_id, [])) for doc_id in top]
        started = time.monotonic()
        try:
            pairs = await client.rerank(query, texts, len(top))
        except RagError as exc:
            timing = {**timing, "rerank_ms": int((time.monotonic() - started) * 1000)}
            failed = {**first, "rerank_pending": False, "timing": timing, "error": str(exc)}
            failed["warnings"] = first["warnings"] + [
                "Rerank unavailable; showing embedding and exact-match results."
            ]
            yield "error", failed
            return
        timing = {**timing, "rerank_ms": int((time.monotonic() - started) * 1000)}
        rerank_scores: Dict[str, float] = {}
        for idx, score in pairs:
            if 0 <= idx < len(top):
                rerank_scores[top[idx]] = score
        if rerank_scores:
            head = set(top)
            order = sorted(top, key=lambda d: -rerank_scores.get(d, -1.0)) + [
                d for d in order if d not in head
            ]
        if mode == "active":
            # A session may exit while the reranker is running. The same pass
            # the first call already runs in a worker thread -- one walk of
            # the index, 151,560 documents on the measured one -- is re-run
            # here; running it on the loop stalled the daemon for 3.251 s
            # (claunch-6ackf).
            excluded = await asyncio.to_thread(self._inactive_from, index, self._live_names())
            order = [doc_id for doc_id in order if doc_id not in excluded]
        yield "reranked", self._search_view(
            kind, query, root, index, prog, order, scores, lexical, rerank_scores,
            limit=limit, timing=timing, pending=False,
            passages=passages,
        )

    async def search(
        self,
        kind: str,
        query: str,
        *,
        root: Optional[Path] = None,
        limit: int = 10,
        rerank: bool = True,
        wait: float = 2.0,
        mode: str = "general",
    ) -> dict:
        """Rank the corpus for ``query``; the answer names its own coverage.

        The last value :meth:`search_stream` yields, for a caller that wants
        one answer. A reranker failure raises for a corpus of one kind and
        falls back to the ranked list for ``unified``, which mixes kinds and so
        has an exact-match head worth showing on its own.
        """
        last: Optional[dict] = None
        async for event, view in self.search_stream(
            kind, query, root=root, limit=limit, rerank=rerank, wait=wait, mode=mode,
        ):
            if event == "error":
                if kind != "unified":
                    raise RagError(view["error"])
                view = {k: v for k, v in view.items() if k != "error"}
            last = view
        assert last is not None  # search_stream always yields ``ranked`` first
        return last

    def _live_names(self) -> set:
        """Names of the live sessions. Reads the manager, so call it on the loop."""
        return {
            session.sdef.name for session in (self.manager.list() if self.manager else [])
            if not getattr(session, "exited", True)
            and not getattr(session, "paused_at", None)
            and not getattr(session, "archived_at", None)
        }

    @staticmethod
    def _lexical_ids(keywords, exact) -> set:
        """The ids keyword or exact matching found, as the answer's ``lexical`` set.

        Pure over its arguments: ``keywords`` is the rank's hit list (up to
        the index size) and ``exact`` its lexical hits, so a worker thread
        builds this set rather than the loop (claunch-6ackf).
        """
        return {doc_id for doc_id, _ in keywords} | set(exact)

    @staticmethod
    def _inactive_from(index: "VectorIndex", live: set) -> set:
        """The ids whose records name no live session: one pass over the index.

        Beads and their comments require a live assignee or issue creator.
        Mere session links and task references do not qualify. Unknown names
        fail closed: old metadata cannot establish that a removed process is
        still alive.

        Pure over its arguments, so a worker thread runs it: the pass is
        O(documents) (151,560 on the measured index) and both call sites in
        ``search_stream`` hand it to ``asyncio.to_thread`` -- on the loop it
        stalled the daemon for 3.251 s (claunch-6ackf).
        """
        excluded = set()
        for doc_id, entry in index.items():
            meta = entry.meta
            if meta.get("kind") in ("beads", "comment"):
                names = {meta.get("assignee"), meta.get("created_by")}
            else:
                names = {s.get("name") for s in meta.get("sessions", [])}
                names.add(meta.get("name"))
            if not live.intersection(names):
                excluded.add(doc_id)
        return excluded

    def _search_view(
        self,
        kind: str,
        query: str,
        root: Optional[Path],
        index: "VectorIndex",
        prog: "Progress",
        order: List[str],
        scores: Dict[str, float],
        lexical: set,
        rerank_scores: Dict[str, float],
        *,
        limit: int,
        timing: dict,
        pending: bool,
        passages: Optional[dict] = None,
    ) -> dict:
        """One answer to a search, from an ordering of the index's ids."""
        results = []
        for doc_id in order[:limit]:
            entry = index.entries.get(doc_id)
            if entry is None:
                continue
            row = {
                "id": doc_id,
                "score": round(scores.get(doc_id, 0.0), 4),
                "lexical": doc_id in lexical,
            }
            if doc_id in rerank_scores:
                row["rerank_score"] = round(rerank_scores[doc_id], 4)
            row.update(entry.meta)
            matches = (passages or {}).get(doc_id, [])
            if len(matches) > 1:
                held = {m: index.entries.get(m) for m in matches if m != doc_id}
                row["matches"] = [
                    {"id": match, "kind": got.meta.get("kind"),
                     "excerpt": got.meta.get("excerpt", ""),
                     "source_url": got.meta.get("source_url")}
                    for match, got in held.items() if got is not None
                ]
            results.append(row)
        # A search answer is asked for *now*, so the session state on it is
        # read now: the index is embedded in the background, and a status
        # stored in a document's metadata is only as fresh as its last sync.
        self._live_states(results)
        return {
            "kind": kind,
            "query": query,
            "root": str(root) if root else None,
            "results": results,
            "reranked": bool(rerank_scores),
            "rerank_pending": pending,
            "warnings": [],
            "index": prog.view(),
            "timing": dict(timing),
        }

    def _rerank_group_text(self, index, doc_id, matches):
        held = [e for e in (index.entries.get(m) for m in matches) if e is not None]
        if len(held) <= 1:
            return self._rerank_text(index, doc_id)
        entry = index.entries.get(doc_id)
        meta = entry.meta if entry is not None else {}
        width = RERANK_CHARS // len(held)
        body = "\n".join(str(e.meta.get("excerpt") or "")[:width] for e in held)
        return str(meta.get("title") or meta.get("name") or doc_id) + "\n" + body[:RERANK_CHARS]

    def _live_states(self, rows: List[dict]) -> None:
        """Put the fleet's *current* session state on each result row, in place.

        Two places on a row can name a session: the row itself, when the
        corpus that produced it is the sessions one (its metadata carries
        ``name``), and the ``sessions`` list any corpus may attach to a
        record. Both are refreshed here, because the state written into the
        index is as old as the last sync while the question was asked now.

        The fields are the ones the web readers compose a state from --
        ``status`` beside the ``paused``/``archived`` markers that turn an
        exited process into what a person is actually looking at (see
        ``session.session_category`` for the same partition). A name the
        registry does not know is left exactly as the index had it: a session
        dropped from the fleet has no live state to report.
        """
        if self.manager is None or not rows:
            return
        registry = {}
        for session in self.manager.list():
            name = getattr(getattr(session, "sdef", None), "name", None)
            if name:
                registry[str(name)] = session
        for row in rows:
            own = registry.get(str(row.get("name") or ""))
            if own is not None:
                row.update(_session_state(own))
            linked = row.get("sessions")
            if not linked:
                continue
            named = []
            for entry in linked:
                session = registry.get(str(entry.get("name") or ""))
                named.append({**entry, **_session_state(session)} if session is not None else entry)
            row["sessions"] = named

    def _rerank_text(self, index: VectorIndex, doc_id: str) -> str:
        entry = index.entries.get(doc_id)
        meta = entry.meta if entry is not None else {}
        title = meta.get("title") or meta.get("name") or doc_id
        excerpt = meta.get("excerpt") or meta.get("one_line") or ""
        # Every candidate is cut to RERANK_CHARS. The unified corpus stores
        # a whole chunk as its excerpt (up to CHUNK_CHARS, five times this),
        # so leaving those uncut sent the reranker five times its intended
        # budget per document -- the cost the module docstring says it bounds.
        return f"{title}\n{excerpt[:RERANK_CHARS]}"

    async def related(self, root: Path, issue_id: str, *, limit: int = 8, wait: float = 2.0) -> dict:
        """The issues nearest to one — the dedup question, asked of the index."""
        cfg = self.config()
        if not store.rag_configured(cfg):
            raise RagError("rag: block not configured (base_url, api_key, embedding_model)")
        prog = self.ensure_sync("beads", root)
        await self.wait_sync(prog, wait)
        index = await self._index("beads", root, cfg)
        if issue_id not in index.entries:
            # Not indexed yet (a sync in flight, or a brand-new issue): embed it
            # now from the board rather than answering nothing.
            issues = await self.board.issues(root) if self.board is not None else []
            match = next((i for i in issues if str(i.get("id")) == issue_id), None)
            if match is None:
                return {"id": issue_id, "results": [], "index": prog.view(), "indexed": False}
            doc = issue_doc(match)
            vecs = await self._client(cfg).embed(
                doc.chunks, owners=[doc_session(doc)] * len(doc.chunks))
            index.put(doc, vecs)
            await index.save_soon()
        pairs = await asyncio.to_thread(index.neighbors, issue_id, limit)
        results = []
        for doc_id, score in pairs:
            entry = index.entries.get(doc_id)
            if entry is None:
                continue
            row = {"id": doc_id, "score": round(score, 4)}
            row.update(entry.meta)
            results.append(row)
        return {"id": issue_id, "results": results, "index": prog.view(), "indexed": True}

    # -- self test -------------------------------------------------------- #
    async def self_test(self, kind: str, root: Optional[Path] = None, *,
                        sample: int = 20, threshold: float = 0.5,
                        top_k: int = 5) -> dict:
        """Sample the corpus and check each picked entry retrieves itself
        within ``top_k`` at a similarity of at least ``threshold``.

        The question this answers: does the store the active model opened
        actually retrieve its own entries with confident similarity — the
        check to run after switching presets, when the vectors came from a
        backfill under a model whose quality is being compared. Each sampled
        document's first chunk is embedded as a query (the query path, which
        the rate limiter never delays) and ranked; the pass criterion is the
        document itself appearing in the top ``top_k`` at ``threshold`` or
        above. Identical text embeds to (near) the unit vector, so a healthy
        index scores self-hits close to 1.0 — a collapse toward the threshold
        says the store and the model disagree.

        Raises :class:`RagError` when the feature is unconfigured or the
        corpus has nothing to sample.
        """
        cfg = self.config()
        if not store.rag_configured(cfg):
            raise RagError("rag: block not configured (base_url, api_key, embedding_model)")
        if kind not in KINDS:
            raise ValueError(f"unknown corpus {kind!r}")
        try:
            sample = max(1, min(int(sample), 200))
        except (TypeError, ValueError):
            sample = 20
        try:
            threshold = float(threshold)
        except (TypeError, ValueError):
            threshold = 0.5
        if not -1.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between -1 and 1")
        try:
            top_k = max(1, min(int(top_k), 50))
        except (TypeError, ValueError):
            top_k = 5
        index = await self._index(kind, root, cfg)
        docs = [d for d in await self._docs(kind, root) if d.chunks and d.chunks[0].strip()]
        if not docs:
            raise RagError(f"rag: corpus {self._key(kind, root)} has no documents to sample")
        # A deterministic spread over the corpus rather than a random pick:
        # re-running the test over the same index measures the same entries.
        step = len(docs) / sample
        picked = [docs[int(i * step)] for i in range(min(sample, len(docs)))]
        client = self._client(cfg)
        scores: List[float] = []
        failures = []
        for doc in picked:
            qvec = (await client.embed([doc.chunks[0]], purpose="self-test"))[0]
            hits = index.rank(qvec, top_k)
            hit_scores = dict(hits)
            score = hit_scores.get(doc.id)
            scores.append(score if score is not None else 0.0)
            if score is None or score < threshold:
                failures.append({
                    "id": doc.id,
                    "score": None if score is None else round(score, 4),
                    "top": [{"id": d, "score": round(s, 4)} for d, s in hits[:3]],
                })
        ordered = sorted(scores)
        return {
            "key": self._key(kind, root),
            "model_key": str(cfg.get("model_key") or ""),
            "preset": str(cfg.get("preset") or ""),
            "embedding_model": str(cfg.get("embedding_model") or ""),
            "sampled": len(picked),
            "passed": len(picked) - len(failures),
            "failed": len(failures),
            "threshold": threshold,
            "top_k": top_k,
            "similarity": {
                "min": round(ordered[0], 4),
                "median": round(ordered[len(ordered) // 2], 4),
                "max": round(ordered[-1], 4),
            },
            "failures": failures,
            "tested_at": _now_iso(),
        }

    # -- status --------------------------------------------------------- #
    def status(self) -> dict:
        cfg = self.config()
        host = ""
        base = str(cfg.get("base_url") or "")
        m = re.match(r"^[a-z]+://([^/]+)", base)
        if m:
            host = m.group(1)
        indexes = []
        for key, index in self._indexes.items():
            prog = self._progress_of(key)
            row = {
                "key": key,
                "kind": self._kind_of_key(key),
                "root": str(self._roots.get(key)) if self._roots.get(key) else None,
                "documents": len(index.entries),
                "dims": index.dims,
                "updated_at": index.updated_at,
                "path": str(index.path),
                # The store this row is physically in: ``<corpus>.<db>.zvec``
                # gives ``db``, a pre-preset ``<corpus>.zvec`` gives "". The
                # card groups rows under this, so a reader never has to infer
                # the DB from a path (claunch-i2i95).
                "db": _path_identity(index.path),
                # The DB the preset resolves to. A row whose path has no
                # identity is being read through the legacy adoption rule, and
                # that difference is the one the two screens disagreed about.
                "db_configured": str(cfg.get("db") or ""),
                "legacy": not _path_identity(index.path),
                # The last pass's per-document work (claunch-lrt95.19).
                "last_reconcile": dict(index.last_reconcile),
            }
            row.update(prog.view())
            indexes.append(row)
        return {
            "configured": store.rag_configured(cfg),
            "source": cfg.get("source") or "custom",
            "profile": cfg.get("profile") or "",
            "host": host,
            "embedding_model": cfg.get("embedding_model") or "",
            "rerank_model": cfg.get("rerank_model") or "",
            "verify_tls": bool(cfg.get("verify_tls", True)),
            "dimensions": int(cfg.get("dimensions") or 0),
            "rate_limit": int(cfg.get("rate_limit") or 0),
            "preset": cfg.get("preset") or "",
            "model_key": cfg.get("model_key") or "",
            "db": cfg.get("db") or "",
            "active": self.active_record(),
            "rate": self._limiter.view(),
            "indexes": indexes,
            "queue": self.queue_view(),
            "backfill_paused": self._backfill_paused,
        }


def _session_state(session) -> dict:
    """A live session's state in the flat form a JSON payload carries.

    ``status`` is the heuristic's own word (``starting``/``busy``/``idle``/
    ``exited``); ``paused`` and ``archived`` are the two markers that turn an
    exited process into the state a person is looking at, since a record kept
    aside or moved out of the fleet reports ``exited`` from its process just
    like one that was killed. This is ``session.session_category``'s partition
    written out as fields rather than as one word, because a reader draws the
    status and the marker in different places.
    """
    return {
        "status": _status_of(session),
        "paused": bool(getattr(session, "paused_at", None)),
        # A held session (claunch-5l35i) is asleep, not ended: it wakes on use.
        "hold": bool(getattr(session, "held_at", None)),
        "archived": bool(getattr(session, "archived_at", None)),
    }


def _status_of(session) -> Optional[str]:
    status = getattr(session, "status", None)
    try:
        return status() if callable(status) else status
    except Exception:
        return None


def _cached_briefing(name: str) -> Optional[dict]:
    """The cached briefing dict for a session, without composing one."""
    try:
        from . import briefing
    except Exception:
        return None
    try:
        briefing._restore_cache()
        hit = briefing._cache.get(name)
    except Exception:
        return None
    if not hit:
        return None
    brief = (hit[1] or {}).get("briefing")
    return brief if isinstance(brief, dict) else None
