"""Deterministic extractors of the reference graph (claunch-5cijd.15).

Each ``*_edges`` function is pure: store rows in, ``src=code`` edges out,
with a :class:`refgraph.Resolver` deciding which ends exist and a
:class:`refgraph.Tally` counting the ones that do not. :class:`Scanner`
reads the daemon's stores, builds the resolver from them, runs the
extractors and appends the result (:mod:`refgraph_store`).

==================  =============================================  ============
source              edge                                           evidence
==================  =============================================  ============
session records     ``session:<parent> spawned session:<child>``   session
board               ``issue assigned session``,                    issue id
                    ``issue parent_of issue``, ``issue blocks
                    issue``, ``issue related issue``, ``issue
                    mentions *`` (description)
git                 ``session committed commit``                   commit sha
                    (``Claunch-Session`` trailer), ``commit
                    mentions *`` (message)
mesh log            ``session authored mesh``, ``mesh reply_to     message id
                    mesh``, ``mesh mentions *`` (body)
thread store        ``tmsg in thread``, ``tmsg reply_to tmsg``,    message id /
                    ``thread subject qa``, ``tmsg mentions *``     thread id
QA store            ``qa filed_from thread``, ``qa mentions *``    question id
knowledge           ``knowledge refs *``                           record id
==================  =============================================  ============

A pass is idempotent: the store's unique index drops an edge already
recorded from the same evidence, so every pass may read a whole source again.
Thread messages and commits, the two sources that grow without bound, are
read from a cursor.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import refgraph as rg
from . import refgraph_store
from .ctxsum_events import to_epoch

log = logging.getLogger(__name__)

#: Seconds between two scans of the clock (:meth:`Scanner.run`).
SCAN_EVERY = 600.0
#: Thread messages read per pass.
THREAD_BATCH = 5000
GIT_TIMEOUT = 30.0
_FS, _RS = "\x1f", "\x1e"


def _at(value: Any, default: float) -> float:
    got = to_epoch(value)
    return default if got is None else got


# --------------------------------------------------------------------------- #
# extractors (pure)
# --------------------------------------------------------------------------- #
def spawn_edges(sessions: Iterable[Dict[str, Any]], resolver: rg.Resolver,
                tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """``sessions``: ``{name, parent, created_at}``."""
    out = []
    for s in sessions:
        parent = s.get("parent")
        if not parent or not s.get("name"):
            continue
        e = rg.checked(resolver, tally, "session", parent, rg.REL_SPAWNED, "session",
                       s["name"], at=_at(s.get("created_at"), now),
                       evidence=rg.node("session", s["name"]))
        if e:
            out.append(e)
    return out


def board_edges(issues: Iterable[Dict[str, Any]], deps: Iterable[Dict[str, Any]],
                resolver: rg.Resolver, tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """``issues``: ``br list`` rows; ``deps``: ``{from, to, type}`` with the
    depending issue as ``from`` (:meth:`beads.Board.edges`)."""
    out: List[Dict[str, Any]] = []
    when: Dict[str, float] = {}
    for i in issues:
        iid = str(i.get("id") or "")
        if not iid:
            continue
        at = _at(i.get("created_at"), now)
        when[iid] = at
        me = resolver.resolve("issue", iid)
        if me is None:
            tally.miss("issue", iid)
            continue
        if i.get("assignee"):
            e = rg.checked(resolver, tally, "issue", iid, rg.REL_ASSIGNED, "session",
                           i["assignee"], at=_at(i.get("updated_at"), at), evidence=me)
            if e:
                out.append(e)
        out += rg.mention_edges(resolver, tally, me, i.get("description"), at=at,
                                evidence=me)
    for d in deps:
        child, other, kind = str(d.get("from") or ""), str(d.get("to") or ""), str(d.get("type") or "")
        at = when.get(child, now)
        if kind == "parent-child":
            e = rg.checked(resolver, tally, "issue", other, rg.REL_PARENT, "issue", child,
                           at=at, evidence=rg.node("issue", child))
        elif kind == "blocks":
            e = rg.checked(resolver, tally, "issue", other, rg.REL_BLOCKS, "issue", child,
                           at=at, evidence=rg.node("issue", child))
        else:
            e = rg.checked(resolver, tally, "issue", child, rg.REL_RELATED, "issue", other,
                           at=at, evidence=rg.node("issue", child))
        if e:
            out.append(e)
    return out


def commit_edges(commits: Iterable[Dict[str, Any]], resolver: rg.Resolver,
                 tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """``commits``: ``{sha, at, session, body}`` (``session`` from the
    ``Claunch-Session`` trailer, may be empty)."""
    out = []
    for c in commits:
        sha = str(c.get("sha") or "")
        me = resolver.resolve("commit", sha)
        if me is None:
            tally.miss("commit", sha)
            continue
        at = float(c.get("at") or now)
        if c.get("session"):
            s = resolver.resolve("session", c["session"])
            if s is None:
                tally.miss("session", c["session"])
            else:
                out.append(rg.edge(s, rg.REL_COMMITTED, me, at=at, evidence=me))
        out += rg.mention_edges(resolver, tally, me, c.get("body"), at=at, evidence=me)
    return out


def mesh_edges(messages: Iterable[Dict[str, Any]], member_session: Callable[[str], Optional[str]],
               resolver: rg.Resolver, tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """One mesh's log records; ``member_session`` maps a handle to the
    session behind it."""
    out = []
    for m in messages:
        mid = str(m.get("id") or "")
        if not mid:
            continue
        me = resolver.resolve("mesh", mid)
        if me is None:
            tally.miss("mesh", mid)
            continue
        at = _at(m.get("ts"), now)
        who = member_session(str(m.get("from") or "")) if m.get("from") else None
        if who:
            s = resolver.resolve("session", who)
            if s is None:
                tally.miss("session", who)
            else:
                out.append(rg.edge(s, rg.REL_AUTHORED, me, at=at, evidence=me))
        if m.get("reply_to"):
            e = rg.checked(resolver, tally, "mesh", mid, rg.REL_REPLY, "mesh", m["reply_to"],
                           at=at, evidence=me)
            if e:
                out.append(e)
        out += rg.mention_edges(resolver, tally, me, m.get("body"), at=at, evidence=me)
    return out


#: The graph cursor holding, per mesh name, ``[messages read, id of the last
#: one]`` -- how far :func:`_record_meshes` got in each mesh's log.
MESH_CURSOR = "mesh"


def _mesh_tail(messages: List[dict], mark: Any) -> int:
    """Where to resume in ``messages``: past ``mark`` when the record at that
    position still carries the id it had, else 0.

    A mesh's log only grows by appending (its delivery cursors are positions
    into the same list), so a matching id at ``mark[0] - 1`` means everything
    before it was read. Any other shape -- the log was cut or rewritten, the
    mark is from an older format -- reads the mesh again from the start;
    :meth:`refgraph_store.Graph.add` skips the edges already recorded."""
    if not (isinstance(mark, list) and len(mark) == 2 and isinstance(mark[0], int)):
        return 0
    n, last = mark
    if 0 < n <= len(messages) and str(messages[n - 1].get("id") or "") == str(last):
        return n
    return 0


#: How long a mesh message stays in the retry window: each pass hands the
#: messages of the last week to :func:`mesh_edges` again, so a reference that
#: did not resolve on its first pass (an issue, commit or session not yet
#: known) becomes an edge on a later one. Live refgraph, read-only
#: (claunch-hh38g review): of 23,381 mesh edges recorded 120 s or more after
#: their message's first edges, 93.1% came within an hour, 95.0% within a day
#: and 99.9% within a week. The week held 10,640 of 119,491 messages, so a
#: pass reads about 9% of the logs again. References that resolve later than
#: this are not retried.
#:
#: Retrying only the messages that had an unresolved reference was weighed
#: and not taken: 65,395 of the 119,491 messages (54.7%) carry a reference
#: that never resolves (mostly hex words read as commits), so without an
#: expiry it reads half the logs on every pass, and a member handle that maps
#: to no session leaves no miss to remember.
MESH_RETRY_SECONDS = 7 * 86400.0


def _mesh_retry_start(messages: List[dict], start: int, now: float) -> int:
    """Pull ``start`` back over the messages whose ``ts`` is inside the retry
    window, reading backwards from it and stopping at the first older one.

    A ``ts`` that does not parse counts as old, so a broken stamp never keeps
    a message in the window for ever. The walk assumes the log is in ``ts``
    order; a clock skew between machines can stop it early, which misses a
    retry and never records an edge twice (:meth:`refgraph_store.Graph.add`
    skips known edges). A mesh with no recent message costs one compare."""
    cutoff = now - MESH_RETRY_SECONDS
    while start > 0:
        at = to_epoch(messages[start - 1].get("ts"))
        if at is None or at < cutoff:
            break
        start -= 1
    return start


def _record_meshes(graph: refgraph_store.Graph, meshes: List[Tuple[Any, List[dict]]],
                   resolver: rg.Resolver, tally: rg.Tally, *, now: float) -> int:
    """Record the edges of every mesh message not read by an earlier pass,
    and move the mesh cursor past them. Returns how many edges were new.

    One call for all meshes: with 2,865 meshes a pass made two thread hops
    per mesh and handed every message of every log to :func:`mesh_edges`
    again (376.6 s of CPU in 36 min on the live daemon, claunch-hh38g).
    Telling a mesh with nothing new costs a length and one id compare, and
    the messages of the last :data:`MESH_RETRY_SECONDS` are read again so
    late-resolving references still become edges."""
    marks = graph.cursor(MESH_CURSOR)
    marks = marks if isinstance(marks, dict) else {}
    edges: List[Dict[str, Any]] = []
    fresh: Dict[str, Any] = {}
    todo: List[Tuple[Any, List[dict]]] = []
    for mesh, messages in meshes:
        name = getattr(mesh, "name", None)
        if not name:
            continue
        start = _mesh_retry_start(messages, _mesh_tail(messages, marks.get(name)), now)
        if messages:
            fresh[name] = [len(messages), str(messages[-1].get("id") or "")]
        if start < len(messages):
            todo.append((mesh, messages[start:]))
    # The hashes of exactly the messages read below, in one batch per
    # repository, before mesh_edges resolves them one at a time.
    prefetch = getattr(resolver.lookups.get("commit"), "prefetch", None)
    if prefetch is not None and todo:
        tokens = mention_commit_tokens(m for _, part in todo for m in part)
        if tokens:
            prefetch(tokens)
    for mesh, part in todo:
        def member(handle: str, m=mesh) -> Optional[str]:
            mem = (getattr(m, "members", None) or {}).get(handle)
            return getattr(mem, "session", None)
        edges += mesh_edges(part, member, resolver, tally, now=now)
    added = graph.add(edges, now=now) if edges else 0
    if fresh != marks:
        graph.set_cursor(MESH_CURSOR, fresh, now=now)
    return added


def thread_edges(threads: Iterable[Dict[str, Any]], messages: Iterable[Dict[str, Any]],
                 resolver: rg.Resolver, tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """``threads``: rows with ``id``, ``qa``, ``created_at``; ``messages``:
    rows with ``mid``/``id``, ``thread``, ``reply_to``, ``body``, ``at``."""
    out = []
    for t in threads:
        if t.get("qa"):
            e = rg.checked(resolver, tally, "thread", t["id"], rg.REL_SUBJECT, "qa", t["qa"],
                           at=_at(t.get("created_at"), now), evidence=rg.node("thread", t["id"]))
            if e:
                out.append(e)
    for m in messages:
        mid = str(m.get("mid") or m.get("id") or "")
        if not mid:
            continue
        me = resolver.resolve("tmsg", mid)
        if me is None:
            tally.miss("tmsg", mid)
            continue
        at = _at(m.get("at"), now)
        th = resolver.resolve("thread", m.get("thread"))
        if th is not None:
            out.append(rg.edge(me, rg.REL_IN, th, at=at, evidence=me))
        if m.get("reply_to"):
            e = rg.checked(resolver, tally, "tmsg", mid, rg.REL_REPLY, "tmsg", m["reply_to"],
                           at=at, evidence=me)
            if e:
                out.append(e)
        out += rg.mention_edges(resolver, tally, me, m.get("body"), at=at, evidence=me)
    return out


def qa_edges(questions: Iterable[Dict[str, Any]], resolver: rg.Resolver, tally: rg.Tally,
             *, now: float) -> List[Dict[str, Any]]:
    out = []
    for q in questions:
        qid = str(q.get("id") or "")
        me = resolver.resolve("qa", qid)
        if me is None:
            tally.miss("qa", qid)
            continue
        at = _at(q.get("created_at"), now)
        if q.get("thread"):
            e = rg.checked(resolver, tally, "qa", qid, rg.REL_FILED, "thread", q["thread"],
                           at=at, evidence=me)
            if e:
                out.append(e)
        text = "\n".join(str(q.get(k) or "") for k in ("title", "body"))
        out += rg.mention_edges(resolver, tally, me, text, at=at, evidence=me)
    return out


def knowledge_edges(records: Iterable[Dict[str, Any]], resolver: rg.Resolver,
                    tally: rg.Tally, *, now: float) -> List[Dict[str, Any]]:
    """``records``: knowledge rows whose ``refs`` is a list of strings
    (issue ids, sessions, paths: ``docs/knowledge.md``)."""
    out = []
    for r in records:
        rid = str(r.get("id") or "")
        me = resolver.resolve("knowledge", rid)
        if me is None:
            tally.miss("knowledge", rid)
            continue
        at = _at(r.get("created_at"), now)
        for ref in r.get("refs") or []:
            target = resolver.resolve_any(ref) or resolver.resolve("file", ref)
            if target is None:
                tally.miss("ref", str(ref))
            elif target != me:
                out.append(rg.edge(me, rg.REL_REFS, target, at=at, evidence=me))
    return out


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #
def _git(repo: str, *args: str) -> Optional[str]:
    try:
        cp = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                            timeout=GIT_TIMEOUT, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return cp.stdout if cp.returncode == 0 else None


def git_commits(repo: str, since: Optional[float] = None) -> List[Dict[str, Any]]:
    """Commits on every ref of ``repo`` (committed after ``since``): sha,
    commit time, ``Claunch-Session`` trailer and the message."""
    args = ["log", "--all", "--no-notes",
            f"--format=%H{_FS}%ct{_FS}%(trailers:key=Claunch-Session,valueonly,separator=%x2C){_FS}%B{_RS}"]
    if since:
        args.insert(1, f"--since=@{int(since)}")
    out = _git(repo, *args)
    if out is None:
        return []
    rows = []
    for record in out.split(_RS):
        fields = record.strip("\n").split(_FS)
        if len(fields) < 4:
            continue
        sha, ct, stamped, body = fields[:4]
        try:
            at = float(ct)
        except ValueError:
            continue
        rows.append({"sha": sha, "at": at,
                     "session": stamped.split(",")[0].strip(), "body": body})
    return rows


#: A sha-shaped token in free text, bounded so a longer hex run is not cut
#: into a false one. Seven characters is git's own shortest abbreviation
#: (:data:`refgraph.MIN_SHA`).
_SHA_TOKEN = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{7,40}(?![0-9a-fA-F])")

#: A hash a git command may be asked about: hex, nothing else.
_HEX = re.compile(r"[0-9a-f]+")


def commit_tokens(objs: Iterable[Any], *, limit: Optional[int] = None) -> List[str]:
    """Every sha-shaped token in ``objs`` (nested dicts, lists and strings),
    in first-seen order, capped at ``limit`` when one is given.

    This is what a pass hands to :meth:`_CommitLookup.prefetch`: the readers
    that resolve a hash out of a body (:func:`..refgraph.mention_edges`) would
    otherwise ask for them one at a time, and each ask is a child process.
    The scan passes no cap: a token the batch did not see is a ``rev-parse``
    per repository later. With a cap of 4,000 the board's own 7,382 tokens
    filled it and none of the mesh retry window's 55,740 got in -- 9,785
    ``rev-parse`` lookups and 204 s of the mesh step's 225 s wall
    (claunch-0ephi.25).
    """
    seen: Dict[str, None] = {}
    full = (lambda: False) if limit is None else (lambda: len(seen) >= limit)

    def walk(obj: Any) -> None:
        if full():
            return
        if isinstance(obj, str):
            for token in _SHA_TOKEN.findall(obj):
                if full():
                    return
                seen.setdefault(token, None)
        elif isinstance(obj, dict):
            for value in obj.values():
                walk(value)
        elif isinstance(obj, (list, tuple, set)):
            for value in obj:
                walk(value)

    walk(objs)
    return list(seen)


def mention_commit_tokens(messages: Iterable[Dict[str, Any]]) -> List[str]:
    """The commit raws :func:`mesh_edges` may ask about, in first-seen order.

    It resolves hashes only out of a message's ``body``
    (:func:`..refgraph.mention_edges` over :func:`..refgraph.ids_in`), and
    only tokens :data:`..refgraph.SHA_RE` matches that hold both a digit and
    a letter. Scanning the whole record instead (ids, timestamps, delivery
    fields) batched 159,553 tokens for the 33,597 asked about on a first pass
    over every log, and the batch outran :data:`GIT_TIMEOUT`
    (claunch-0ephi.25). This is a superset of what ``ids_in`` yields: it skips
    ``ids_in``'s test that the span is not part of another id, which only
    removes candidates.
    """
    seen: Dict[str, None] = {}
    for m in messages:
        body = m.get("body") if isinstance(m, dict) else None
        if not isinstance(body, str):
            continue
        for found in rg.SHA_RE.finditer(body):
            raw = found.group(0)
            if raw not in seen and rg._SHA_DIGIT.search(raw) and rg._SHA_ALPHA.search(raw):
                seen[raw] = None
    return list(seen)


#: How long "no repository has this hash as a commit" is believed before the
#: next batch asks again. A found commit is believed for as long as the lookup
#: lives (a commit does not stop existing). Most misses never resolve -- hex
#: words in prose: 50,194 of the mesh retry window's 55,740 tokens -- and a
#: batch over all of them took 60 s of wall on the live repositories, so a
#: pass that asked every time paid that again. A commit that appears later (a
#: hash written before its commit was fetched) becomes an edge within this
#: time, inside the mesh retry window (:data:`MESH_RETRY_SECONDS`).
COMMIT_MISS_TTL = 3600.0
#: Answers a lookup holds before it starts over: a bound on memory for a
#: daemon that runs for weeks, far above one pass's tokens (~60,000).
COMMIT_MEMO_MAX = 400_000
#: Hashes one ``cat-file --batch-check`` process is given. The batch costs
#: 0.1-0.2 ms a hash per repository on this machine (claunch-0ephi.25), so a
#: chunk stays near a second, far inside :data:`GIT_TIMEOUT`; one process for
#: a first pass's ~160,000 tokens ran 32 s and was killed by it, which left
#: every hash of the pass to ``rev-parse``.
COMMIT_BATCH_CHUNK = 5_000


class _CommitLookup:
    """A commit lookup over ``repos``: the full sha of the first repository
    that has the hash as a commit.

    ``prefetch`` is the reason this is a class. A scan resolves hashes out of
    free text, one call at a time, and a ``git rev-parse`` per hash was 96
    spawns a minute on a busy daemon (measured 2026-11-30). ``git
    cat-file --batch-check`` answers a whole list in one process -- 200
    lookups in 0.048 s measured on this machine -- so a pass collects the
    tokens it is about to resolve and resolves them in one call per
    repository. Anything the batch did not answer (an unreadable repository)
    still goes through ``rev-parse`` when it is asked for, which is the
    answer path this had before.

    The answers outlive a pass: :class:`Scanner` keeps one lookup for as long
    as its repositories stay the same, so a pass asks git only about tokens
    it has not seen. A hash every repository's batch reported missing is
    remembered as missing for :data:`COMMIT_MISS_TTL` seconds, then asked
    again; a found one is kept (claunch-0ephi.25).
    """

    def __init__(self, repos: Sequence[str], *,
                 clock: Callable[[], float] = time.time) -> None:
        self.repos = list(repos)
        self._clock = clock
        self._memo: Dict[str, Optional[str]] = {}
        self._missed_at: Dict[str, float] = {}

    def _known(self, raw: str) -> bool:
        """``raw`` has an answer that still holds."""
        if raw not in self._memo:
            return False
        at = self._missed_at.get(raw)
        if at is not None and self._clock() - at > COMMIT_MISS_TTL:
            self._memo.pop(raw, None)
            self._missed_at.pop(raw, None)
            return False
        return True

    def _remember(self, raw: str, sha: Optional[str]) -> None:
        if len(self._memo) >= COMMIT_MEMO_MAX:
            self._memo.clear()
            self._missed_at.clear()
        self._memo[raw] = sha
        if sha is None:
            self._missed_at[raw] = self._clock()
        else:
            self._missed_at.pop(raw, None)

    def __call__(self, raw: str) -> Optional[str]:
        if self._known(raw):
            return self._memo.get(raw)
        for repo in self.repos:
            out = _git(repo, "rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}")
            if out and out.strip():
                self._remember(raw, out.strip())
                return out.strip()
        self._remember(raw, None)
        return None

    def prefetch(self, raws: Sequence[str]) -> None:
        """Resolve ``raws`` in one ``cat-file`` per repository, in order.

        The first repository that has a hash owns it, exactly as the
        per-hash loop does. A hash every repository answered "missing" for is
        remembered as missing, as the per-hash loop would conclude. A batch
        that fails says nothing about its hashes -- the ones still unfound
        are left unanswered (not memoised as missing) and the next ask falls
        back to ``rev-parse``.
        """
        # Hex only, and no newlines: ``cat-file --batch-check`` answers one
        # line per input line, so a raw that split into two would shift every
        # answer after it onto the wrong hash. ``Resolver._lookup`` applies
        # the same test before it asks.
        pending = [raw for raw in dict.fromkeys(raws)
                   if not self._known(raw) and len(raw) >= rg.MIN_SHA
                   and _HEX.fullmatch(raw)]
        every_repo_said = True
        unsaid: set = set()
        for repo in self.repos:
            if not pending:
                return
            answered = self._batch(repo, pending)
            if answered is None:
                every_repo_said = False
                continue
            for raw, sha in answered.items():
                if sha:
                    self._remember(raw, sha)
            unsaid.update(raw for raw in pending if raw not in answered)
            pending = [raw for raw in pending if not answered.get(raw)]
        if every_repo_said:
            for raw in pending:
                if raw not in unsaid:
                    self._remember(raw, None)

    def _batch(self, repo: str, raws: Sequence[str]) -> Optional[Dict[str, Optional[str]]]:
        """``{raw: full sha}`` for the hashes ``repo`` has as commits and
        ``{raw: None}`` for the ones it reported missing (or ambiguous, or not
        a commit), or None when no chunk of the batch could run. A raw past
        the end of a short answer, or in a chunk that failed, is in neither.

        The hashes go in chunks of :data:`COMMIT_BATCH_CHUNK`, one process
        each, so the timeout bounds a chunk, not the pass."""
        out: Dict[str, Optional[str]] = {}
        ran = False
        for at in range(0, len(raws), COMMIT_BATCH_CHUNK):
            chunk = raws[at:at + COMMIT_BATCH_CHUNK]
            payload = "".join(f"{raw}^{{commit}}\n" for raw in chunk)
            try:
                done = subprocess.run(
                    ["git", "-C", repo, "cat-file", "--batch-check"],
                    input=payload, capture_output=True, text=True,
                    timeout=GIT_TIMEOUT, encoding="utf-8", errors="replace",
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if done.returncode != 0:
                continue
            ran = True
            for raw, line in zip(chunk, (done.stdout or "").splitlines()):
                fields = line.split(" ")
                # ``<sha> commit <size>`` for a commit; ``<raw> missing`` (or
                # ``ambiguous``) for anything this repository cannot answer.
                out[raw] = fields[0] if len(fields) >= 2 and fields[1] == "commit" else None
        return out if ran else None


def git_lookup(repos: Sequence[str]) -> rg.Lookup:
    """A commit lookup over ``repos`` (see :class:`_CommitLookup`)."""
    return _CommitLookup(repos)


async def _prefetch_commits(lookup: Any, objs: Sequence[Any]) -> None:
    """Collect the sha-shaped tokens of ``objs`` and batch them, off the loop.

    A lookup that has no ``prefetch`` (a test double, or a run with no
    repository) is simply skipped: the per-hash path answers as before.

    The token scan runs in the thread with the batch. It is a regex walk over
    every string of every row -- 0.35 s for 4.8 MB, measured 2026-11-30 --
    and a scan is an async caller's step, so leaving it on the loop would be
    the same stall the batch was moved off for, smaller.
    """
    if getattr(lookup, "prefetch", None) is None:
        return
    await asyncio.to_thread(_collect_and_prefetch, lookup, objs)


def _collect_and_prefetch(lookup: Any, objs: Sequence[Any]) -> None:
    """The thread half of :func:`_prefetch_commits`."""
    tokens = commit_tokens(objs)
    if tokens:
        lookup.prefetch(tokens)


# --------------------------------------------------------------------------- #
# the scanner
# --------------------------------------------------------------------------- #
def _safe(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 -- one unreadable store skips its source
        log.debug("refgraph: source unreadable", exc_info=True)
        return default


class Scanner:
    """Reads the stores of a daemon app and records their edges.

    Every store is looked up at each pass (``app.get``): their routes may be
    installed after this one, and a daemon without one of them has no such
    edges. ``ledger`` is the context summary's ledger (segments, gate
    events)."""

    def __init__(self, app: Any, graph: Optional[refgraph_store.Graph] = None) -> None:
        self.app = app
        self._graph = graph
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._commits: Optional[_CommitLookup] = None

    @property
    def graph(self) -> refgraph_store.Graph:
        if self._graph is None:
            self._graph = refgraph_store.Graph()
        return self._graph

    # stores ---------------------------------------------------------- #
    def _sessions(self) -> List[Any]:
        mgr = self.app.get("manager")
        return list(mgr.list()) if mgr is not None else []

    async def _boards(self) -> Dict[str, Tuple[Path, List[dict]]]:
        """Board prefix -> (root, issues)."""
        board = self.app.get("beads")
        if board is None:
            return {}
        try:
            view = await board.boards_view(self._sessions())
        except Exception:  # noqa: BLE001
            log.debug("refgraph: boards unreadable", exc_info=True)
            return {}
        out: Dict[str, Tuple[Path, List[dict]]] = {}
        for head in view.get("boards") or []:
            prefix, root = head.get("issue_prefix"), head.get("root")
            if not prefix or not root or prefix in out:
                continue
            try:
                rows = await board.issues(Path(root))
            except Exception:  # noqa: BLE001
                continue
            out[prefix] = (Path(root), rows)
        return out

    def _repos(self, boards: Dict[str, Tuple[Path, List[dict]]]) -> List[str]:
        repos: List[str] = []
        for root, _ in boards.values():
            top = _git(str(root), "rev-parse", "--show-toplevel")
            if top and top.strip() not in repos:
                repos.append(top.strip())
        return repos

    def _mesh_logs(self) -> List[Tuple[Any, List[dict]]]:
        mm = self.app.get("mesh")
        if mm is None:
            return []
        out = []
        for mesh in _safe(mm.list, []):
            out.append((mesh, list(_safe(lambda m=mesh: mm.history(m.name, limit=0), []))))
        return out

    def _knowledge(self) -> List[dict]:
        from .. import knowledge
        rows: List[dict] = []
        seen = set()
        # One lookup per distinct directory: the registry holds every session
        # ever made (thousands) over a few hundred directories, and each
        # lookup resolves every registered workspace path on disk.
        cwds = {getattr(s.sdef, "cwd", None) for s in self._sessions()}
        for cwd in sorted(cwds, key=str):
            ws = _safe(lambda c=cwd: knowledge.workspace(cwd=c), None)
            key = str(ws) if ws is not None else None
            if ws is None or key in seen:
                continue
            seen.add(key)
            rows += _safe(lambda w=ws: knowledge.entries(w, "", "all"), []) or []
        return rows

    def _thread_rows(self, after: int) -> Tuple[List[dict], List[dict]]:
        store = self.app.get("threads")
        if store is None:
            return [], []
        with store._connect() as db:
            threads = [dict(r) for r in db.execute("SELECT id, qa, created_at FROM threads")]
            msgs = [dict(r) for r in db.execute(
                "SELECT seq, mid, thread, reply_to, body, at FROM messages WHERE seq > ? "
                "ORDER BY seq LIMIT ?", (int(after), THREAD_BATCH))]
        return threads, msgs

    def _qa_rows(self) -> List[dict]:
        store = self.app.get("qa")
        if store is None:
            return []
        with store._connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, title, body, thread, created_at FROM questions")]

    def _commit_lookup(self, repos: List[str]) -> rg.Lookup:
        """The commit lookup of these repositories, kept across passes so a
        hash is asked of git once (see :class:`_CommitLookup`); a different
        set of repositories starts a new one."""
        held = self._commits
        if held is None or held.repos != list(repos):
            held = self._commits = _CommitLookup(repos)
        return held

    # resolver -------------------------------------------------------- #
    async def resolver(self) -> Tuple[rg.Resolver, Dict[str, Any]]:
        """A resolver over the stores as they are now, and what was read for
        it (reused by :meth:`scan`)."""
        boards = await self._boards()
        sessions = self._sessions()
        names = {s.sdef.name for s in sessions}
        meshes = await asyncio.to_thread(self._mesh_logs)
        mesh_ids = {str(m.get("id")) for _, log_ in meshes for m in log_ if m.get("id")}
        repos = await asyncio.to_thread(self._repos, boards)
        threads = self.app.get("threads")
        qa = self.app.get("qa")
        ctx = self.app.get("ctxsum")
        ledger = getattr(ctx, "ledger", None) if ctx is not None else None
        knowledge_rows = await asyncio.to_thread(self._knowledge)
        knowledge_ids = {str(r.get("id")) for r in knowledge_rows}

        def board_lookup(rows: List[dict]) -> rg.Lookup:
            ids = {str(r.get("id")) for r in rows}
            return lambda raw: raw if raw in ids else None

        def thread_lookup(raw: str) -> Optional[str]:
            if threads is None:
                return None
            try:
                return raw if threads.get(raw) else None
            except Exception:  # noqa: BLE001 -- ThreadStore.get raises on unknown ids
                return None

        def tmsg_lookup(raw: str) -> Optional[str]:
            if threads is None:
                return None
            with threads._connect() as db:
                hit = db.execute("SELECT 1 FROM messages WHERE mid = ?", (raw,)).fetchone()
            return raw if hit else None

        def qa_lookup(raw: str) -> Optional[str]:
            if qa is None:
                return None
            try:
                return raw if qa.get(raw) else None
            except Exception:  # noqa: BLE001 -- QaStore.get raises on unknown ids
                return None

        def gate_lookup(raw: str) -> Optional[str]:
            from ..cflow2 import asks
            if asks._index_read(raw) is not None:
                return raw
            # An answered ask drops its index file; the context summary's
            # ledger still holds it as a gate event.
            if ledger is not None:
                with ledger._db.use() as db:
                    if db.execute("SELECT 1 FROM events WHERE kind = 'gate' AND key = ?",
                                  (raw,)).fetchone():
                        return raw
            return None

        def segment_lookup(raw: str) -> Optional[str]:
            if ledger is None or not raw.isdigit():
                return None
            return raw if ledger.segment(int(raw)) else None

        def file_lookup(raw: str) -> Optional[str]:
            raw = raw.strip().lstrip("./")
            if not raw or ".." in raw.split("/"):
                return None
            for repo in repos:
                if os.path.exists(os.path.join(repo, raw)):
                    return raw
            return None

        # One ``cat-file`` batch per repository for the hashes these rows
        # carry, before any edge builder asks for one at a time. The token
        # scan and the batch both run in the thread: a full pass costs 0.35 s
        # to scan 4.8 MB (measured 2026-11-30), and this is an async function
        # -- on the loop that is a stall the daemon's own watchdog reports.
        # The mesh logs are not in this batch: the mesh step reads only the
        # messages past its cursor and in its retry window, and prefetches
        # those itself (:func:`_record_meshes`).
        commit_lookup = self._commit_lookup(repos)
        await _prefetch_commits(commit_lookup,
                                [rows for _, rows in boards.values()] + list(knowledge_rows))
        resolver = rg.Resolver(
            {"session": lambda raw: raw if raw in names else None,
             "mesh": lambda raw: raw if raw in mesh_ids else None,
             "commit": commit_lookup, "thread": thread_lookup, "tmsg": tmsg_lookup,
             "qa": qa_lookup, "gate": gate_lookup, "segment": segment_lookup,
             "knowledge": lambda raw: raw if raw in knowledge_ids else None,
             "file": file_lookup},
            boards={p: board_lookup(rows) for p, (_, rows) in boards.items()},
            describers=self._describers(boards, threads, qa, sessions))
        return resolver, {"boards": boards, "sessions": sessions, "meshes": meshes,
                          "repos": repos, "knowledge": knowledge_rows,
                          "commit_lookup": commit_lookup}

    def _describers(self, boards, threads, qa, sessions) -> Dict[str, Callable[[str], Any]]:
        by_issue = {str(r.get("id")): r for _, rows in boards.values() for r in rows}
        by_session = {s.sdef.name: s for s in sessions}

        def issue(ident: str) -> Dict[str, Any]:
            r = by_issue.get(ident) or {}
            return {"title": r.get("title"), "status": r.get("status")}

        def session(ident: str) -> Dict[str, Any]:
            s = by_session.get(ident)
            return {"status": s.status()} if s is not None else {}

        def thread(ident: str) -> Dict[str, Any]:
            t = threads.get(ident) if threads is not None else None
            return {"title": t.get("title"), "status": t.get("status")} if t else {}

        def question(ident: str) -> Dict[str, Any]:
            q = qa.get(ident) if qa is not None else None
            return {"title": q.get("title"), "status": q.get("status")} if q else {}

        return {"issue": issue, "session": session, "thread": thread, "qa": question}

    # the pass -------------------------------------------------------- #
    async def _edges_for_board(self, boards) -> List[Tuple[List[dict], List[dict]]]:
        board = self.app.get("beads")
        out = []
        for root, rows in boards.values():
            try:
                deps = await board.edges(root, rows)
            except Exception:  # noqa: BLE001
                deps = []
            out.append((rows, deps))
        return out

    async def scan(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """One pass over every source. Returns the counts it recorded."""
        async with self._lock:
            now = time.time() if now is None else now
            resolver, read = await self.resolver()
            graph = self.graph
            tally = rg.Tally()
            added: Dict[str, int] = {}

            # Every graph read and write runs in a worker thread: on
            # 2026-11-20 graph.add on the loop was about 20% of the event
            # loop's stall samples (thousands of INSERTs per pass). The
            # connection is shared across threads (sqlite_shared), as
            # record_model already relies on.
            async def put(name: str, edges: List[dict]) -> None:
                n = await asyncio.to_thread(graph.add, edges, now=now)
                added[name] = added.get(name, 0) + n

            sessions = [{"name": s.sdef.name, "parent": getattr(s.sdef, "parent", None),
                         "created_at": getattr(s, "created_at", None)}
                        for s in read["sessions"]]
            await put("spawn", await asyncio.to_thread(spawn_edges, sessions, resolver, tally, now=now))
            for rows, deps in await self._edges_for_board(read["boards"]):
                await put("board", await asyncio.to_thread(board_edges, rows, deps, resolver, tally,
                                                     now=now))
            for repo in read["repos"]:
                key = "git:" + repo
                since = await asyncio.to_thread(graph.cursor, key)
                commits = await asyncio.to_thread(git_commits, repo, since)
                # Each row's own sha is resolved as a commit, and its body can
                # name others: both go into the batch, or every commit in this
                # repository's history costs a ``rev-parse`` of its own.
                await _prefetch_commits(read.get("commit_lookup"), [commits])
                await put("git", await asyncio.to_thread(commit_edges, commits, resolver, tally,
                                                   now=now))
                if commits:
                    await asyncio.to_thread(graph.set_cursor, key,
                                            max(c["at"] for c in commits), now=now)
            n = await asyncio.to_thread(_record_meshes, graph, read["meshes"], resolver, tally,
                                        now=now)
            added["mesh"] = added.get("mesh", 0) + n
            after = (await asyncio.to_thread(graph.cursor, "threads")) or 0
            threads, msgs = await asyncio.to_thread(_safe, lambda: self._thread_rows(after),
                                                    ([], []))
            # The thread and question bodies are read after the resolver was
            # built, so their hashes go into a second batch ahead of the
            # builders that pull them out one at a time.
            await _prefetch_commits(read.get("commit_lookup"), [threads, msgs])
            await put("thread", await asyncio.to_thread(thread_edges, threads, msgs, resolver, tally,
                                                  now=now))
            if msgs:
                await asyncio.to_thread(graph.set_cursor, "threads",
                                        max(int(m["seq"]) for m in msgs), now=now)
            questions = await asyncio.to_thread(_safe, self._qa_rows, [])
            await _prefetch_commits(read.get("commit_lookup"), [questions])
            await put("qa", await asyncio.to_thread(qa_edges, questions, resolver, tally, now=now))
            await put("knowledge", await asyncio.to_thread(knowledge_edges, read["knowledge"],
                                                     resolver, tally, now=now))
            await asyncio.to_thread(graph.count_unresolved, tally.raws,
                                    src=refgraph_store.SRC_CODE, now=now,
                                    samples=tally.samples)
            return {"added": added, "unresolved": tally.counts}

    async def record_model(self, session: str, segment_id: Any,
                           candidates: Sequence[Dict[str, Any]], *,
                           now: Optional[float] = None) -> Dict[str, Any]:
        """The segment pass's relation candidates: the ones whose two ends
        exist become ``src=model`` edges, the rest are counted."""
        now = time.time() if now is None else now
        if not candidates:
            return {"added": 0, "unresolved": {}}
        resolver, _ = await self.resolver()
        tally = rg.Tally()
        # Off the loop, like every other edge pass here: resolving a candidate
        # reads SQLite (gate_lookup waits on the ctxsum ledger's lock,
        # ``has_code`` reads the graph), and on the loop thread that wait held
        # the daemon for 68 s and 102 s after a boot (claunch-8o41a).
        edges = await asyncio.to_thread(
            rg.model_edges, candidates, resolver, tally, session=session,
            segment_id=segment_id, at=now, has_code=self.graph.joined)
        added = await asyncio.to_thread(self.graph.add, edges, now=now)
        await asyncio.to_thread(self.graph.count_unresolved, tally.raws,
                                src=refgraph_store.SRC_MODEL, now=now, samples=tally.samples)
        return {"added": added, "unresolved": tally.counts}

    # the clock ------------------------------------------------------- #
    def start(self, every: float = SCAN_EVERY) -> None:
        if self._task is None:
            self._task = asyncio.get_event_loop().create_task(self._run(every))

    async def _run(self, every: float) -> None:
        """Scans while the context summary feature is on (``daemon.ctxsum``,
        the feature the graph serves); ``POST /api/refgraph/scan`` works
        either way."""
        from .. import store
        while True:
            try:
                cfg = await asyncio.to_thread(store.daemon_config)
                if cfg.get("ctxsum"):
                    await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- the next pass tries again
                log.warning("refgraph scan failed", exc_info=True)
            await asyncio.sleep(every)

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        if self._graph is not None:
            self._graph.close()
