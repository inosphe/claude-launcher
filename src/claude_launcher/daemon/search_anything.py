"""Unified search corpus and editable endpoint configuration."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit
from aiohttp import web
from .. import store, workspaces
from . import beads, rag, search_records

log = logging.getLogger(__name__)

#: A changed set at least this large on a local board is read with one
#: ``bd export`` instead of 40-id ``bd show`` batches (claunch-lrt95.11).
#: Measured on the live claunch board after a restart (4,659 issues, 54,731
#: comments): the first pass forked ``show <40 ids> --include-comments`` 117
#: times for about 280 s of bd CPU and ran over 20 minutes, while one
#: ``bd export`` read the same rows in 3.8 s of CPU. Under this many the
#: batches stay: five ``show`` calls cost about what one export does.
EXPORT_MIN = 200


def documents(key, title, text, **meta):
    # Each chunk is a result: long comments and evidence remain searchable.
    chunks = rag.chunk_text(title, text, cap=max(1, len(text) + 1))
    return [rag.Doc(f"{key}:{i}", rag.content_hash(chunk), [chunk],
                    {"title": title, "excerpt": chunk, **meta}) for i, chunk in enumerate(chunks)]


class Corpus:
    def __init__(self, service, observer):
        self.service, self.observer = service, observer
        #: board root -> :class:`_Details`: (shape, {issue id: (updated_at,
        #: comment_count, record)}, the listing they were read for, the records
        #: answered for it).
        #: ``bd show`` costs about 0.09 s per issue and a pass re-read every
        #: issue of every board; the listing already carries what tells an
        #: unchanged row, so only those are read again (claunch-cfvwg.2).
        #: The records of one board are of one shape -- with the comments or
        #: without -- and the shape rides that board's entry, because it is
        #: decided per board (a board reached over the relay never takes the
        #: flag). A board whose shape changed drops its own records and
        #: re-reads; the other boards keep theirs (claunch-cfvwg.5).
        self._details = {}
        #: The previous pass's archived-record documents and the archive's
        #: change cursor at that read; see :func:`_build`.
        self._event_docs = _RecordDocs()
        #: The previous pass's issue and comment documents; see :class:`_IssueDocs`.
        self._issue_docs = _IssueDocs()
        #: The previous pass's session documents; see :class:`_SessionDocs`.
        self._session_docs = _SessionDocs()
        #: session name -> the previous pass's :class:`_Kept` for it: the
        #: snapshot it handed the build and the stamps it wrote the session's
        #: records under; see :class:`_MarkReader`.
        self._kept = {}
        #: The previous pass's registry as :meth:`_reuse` compares it; see
        #: :class:`_Pass`. None until a pass has finished.
        self._last = None

    async def docs(self, progress=None):
        """Every board's corpus documents, plus every session's records.

        ``progress`` (a ``rag.Progress``) is told how many boards the pass
        will read and how many it has finished, so status shows the read it
        used to report only as ``0/0`` for its whole length (claunch-cfvwg.3).
        """
        service = self.service
        sessions = service.manager.list() if service.manager else []
        roots = {str(p): p for p in service.known_roots()}
        # One board verdict per root for the whole pass (claunch-lrt95.8).
        verdicts = {}
        for cwd in [os.getcwd(), *[w.path for w in workspaces.list_all()]]:
            root = await service.resolve_root(cwd, verdicts)
            if root:
                roots[str(root)] = root
                if hasattr(service, "watch"):
                    service.watch(root)
        # Each session's board, resolved once per directory: the owner
        # matching below used to resolve every session again for every board,
        # and resolving every session awaited 11,711 times a pass for 1,663
        # directories (claunch-lrt95.23.1).
        session_roots = []
        by_cwd = {}
        for session in sessions:
            cwd = session.sdef.cwd
            if cwd in by_cwd:
                root = by_cwd[cwd]
            else:
                root = by_cwd[cwd] = await service.resolve_root(cwd, verdicts)
                if root:
                    roots[str(root)] = root
            session_roots.append(root)
        boards = []
        if progress is not None:
            progress.boards_total = len(roots)
            progress.boards_done = 0
        # Read once per pass, not once per board and not once per 40-id
        # batch: the setting is the same for every board, and a save mid-pass
        # must not split one pass between two shapes. A board reached over
        # the relay never takes the flag -- ``bd serve`` has no
        # ``include_comments`` query key and the remote backend REFUSES
        # ``show`` with flags, so asking would turn its whole corpus pass
        # into an error. Such a board reads the way it always did and its
        # comments stay out of the corpus (they come back as
        # ``comments_omitted``).
        want_comments = service.config().get("index_comments", True) is not False
        for root in roots.values():
            issues = await service.board.issues(root)
            boards.append((root, await self._details_for(root, issues, want_comments)))
            if progress is not None:
                progress.boards_done += 1
        # A board that left the corpus leaves its cache entry with it, the
        # way an issue that left a listing leaves the board's entry
        # (claunch-cfvwg.5 review; claunch-cfvwg.2).
        known = {str(root) for root in roots.values()}
        for stale in set(self._details) - known:
            del self._details[stale]
        # The one-time pre-upgrade import asks 2,684 pairs through SQLite and
        # writes what is missing: 1.5-2.4 s on the loop on this machine, and
        # the first unified pass after every daemon start pays it
        # (claunch-0ephi.18). It runs in a worker, and its flag is the
        # process's rather than this object's, so a second Corpus in the same
        # process does not repeat it.
        await asyncio.to_thread(search_records.import_current_once)
        snaps, stale, fresh, current = self._reuse(sessions, session_roots)
        # What the rest of the pass needs from live objects, copied here on
        # the loop: the observer's caches and the sessions' definitions are
        # the loop's, and the build below runs on a worker thread. Each event
        # is copied one level deep so a record the loop updates in place is
        # not serialised half-changed. Only the sessions :meth:`_reuse` could
        # not answer from the previous pass are read (claunch-lrt95.23.1).
        session_events = getattr(self.observer, "session_events", None)
        if session_events is not None and stale:
            # Read the event files a cold cache does not hold yet on a worker
            # first (claunch-1o4bz.1): after a restart the cache is empty, and
            # the loop below read one file per session -- 2742 of them, an
            # 18.5s stall of the event loop. ``rows`` caches under its own
            # lock, so the loop's reads below are then cache hits.
            await asyncio.to_thread(
                lambda: [session_events.rows(s) for _, s, _ in stale]
            )
        kept = self._kept
        reader = _MarkReader(self.observer)
        for index, session, root in stale:
            name = session.sdef.name
            row = self.observer.load_session(name)
            reports = self.observer.reports.rows(name)
            rows = None
            if hasattr(self.observer, "session_events"):
                rows = self.observer.session_events.rows(session)
            created_at = getattr(session, "created_at", "") or ""
            # The stamps are read after the reads above (which stamp a list
            # they load) and before the copies below: a write landing between
            # the two is in the copy but not in the stamp kept, so the next
            # pass writes the session again rather than missing it.
            mark = reader.read(session, name, session.sdef.task, created_at)
            hit = kept.get(name)
            write = mark is None or hit is None or hit.mark != mark
            events = extra = None
            if write:
                events = [dict(e) for e in row.get("events", []) + reports]
                if rows is not None:
                    extra = [dict(e) for e in rows]
            snap = _Snap(name, root, session.sdef.issue, events, extra, session.sdef.task,
                         created_at,
                         getattr(session.sdef, "identity", ""),
                         getattr(session.sdef, "note", ""), row.get("summary"), write)
            snaps[index] = snap
            if mark is not None:
                fresh[name] = _Kept(session, session.sdef, created_at, mark, snap)
        # Everything from here on is CPU and disk -- matching every session
        # against every issue, a sha1 per chunk of every issue, comment and
        # record, and a SQLite write per session -- and the event loop is the
        # one every terminal's keystrokes wait on. On the loop, one pass over
        # 2000 issues and 735 sessions held it for 20 s without a break
        # (claunch-lol7h).
        docs, self._event_docs = await asyncio.to_thread(_build, boards, snaps, self._event_docs,
                                                         self._issue_docs, self._session_docs)
        # Kept only once the records are written: a pass that raised before
        # then leaves the old stamps, so the next one writes those sessions.
        # A kept snapshot is handed to the next pass as it is, so it drops the
        # copies it carried: its records are in the archive now.
        for index, _, _ in stale:
            snap = snaps[index]
            snap.write = False
            snap.events = snap.extra = None
        self._kept = fresh
        self._last = current.done(snaps, stale, fresh)
        return docs

    def _reuse(self, sessions, session_roots):
        """The previous pass's snapshot for every session nothing has moved
        since, and ``(index, session, root)`` for the rest.

        A snapshot is built from the session's definition (its name, task,
        issue, identity and note), its creation stamp, its board root, and
        what its three record writers hold (the observer row's events and
        summary, the reports, the session events). Every edit of a definition
        replaces the object (``dataclasses.replace``; the registry's persist
        cache relies on the same, see ``manager._same_registry_stamp``), and
        every writer stamps a session whenever it loads or saves its list
        (:class:`_MarkReader`). So the same session object holding the same
        definition object, the same creation stamp, the same root and the
        same stamps reads the same as last pass, and its snapshot is reused
        without the reads, the copies and the object.

        Building every snapshot again cost the event loop 44 ms a pass over
        11,700 sessions when nothing had changed, and asking every session for
        its stamps alone still cost 14 ms (claunch-lrt95.23.1). So when the
        registry holds the same session objects in the same order as last
        pass, only these sessions are looked at: the ones whose definition,
        creation stamp or root differs from last pass's (compared by identity
        in one sweep of the lists), the ones the stamp log names
        (:func:`search_records.marked_since`), and the ones last pass could
        not keep. Any other registry, or a stamp log that no longer reaches
        back, looks at every session.

        A session whose writers keep no stamp is never reused, the same way
        :class:`_MarkReader` makes it written every pass. Also returns the
        :class:`_Kept` map the pass carries forward (the stale sessions'
        entries still to be added) and the :class:`_Pass` to finish with
        :meth:`_Pass.done` once the build has written the records."""
        last = self._last
        names, cursor = search_records.marked_since(last.cursor if last else 0)
        current = _Pass(sessions, [s.sdef for s in sessions],
                        [getattr(s, "created_at", "") or "" for s in sessions],
                        session_roots, cursor)
        kept = self._kept
        if names is None or last is None or last.sessions != sessions:
            check = range(len(sessions))
            fresh = {}
            snaps = [None] * len(sessions)
        else:
            check = {i for i, (a, b, c, d, e, f) in enumerate(zip(
                current.sdefs, last.sdefs, current.created, last.created,
                session_roots, last.roots)) if a is not b or c != d or e != f}
            check.update(last.unkept)
            check.update(last.position[n] for n in names if n in last.position)
            current.position = last.position
            current.unkept = last.unkept
            fresh = dict(kept)
            snaps = list(last.snaps)
        stale = []
        reader = _MarkReader(self.observer)
        for i in check:
            session, sdef, root = sessions[i], current.sdefs[i], session_roots[i]
            name = sdef.name
            hit = kept.get(name)
            if (hit is not None and hit.session is session and hit.sdef is sdef
                    and hit.snap.root == root and hit.created_at == current.created[i]
                    and hit.mark == reader.read(session, name, sdef.task, hit.created_at)):
                fresh[name] = hit
                snaps[i] = hit.snap
                continue
            fresh.pop(name, None)
            stale.append((i, session, root))
            snaps[i] = None
        current.checked = check
        return snaps, stale, fresh, current

    async def _details_for(self, root, issues, want_comments=True):
        """One board's ``bd show`` records, read only where the listing moved.

        ``bd show`` costs about 0.09 s per issue -- 40 ids took 3.55 s, 100
        10.2 s, 200 22.9 s and 400 75.8 s on 2026-12-02 -- while a pass over
        every board re-read every issue long before the next change. The
        listing carries ``updated_at`` and ``comment_count``, so a row whose
        stamps are unchanged takes the record the previous pass read; an
        issue that left the listing leaves the corpus (claunch-cfvwg.2).

        ``bd show`` omits the comments unless ``--include-comments`` is
        given, and the unified corpus wants them: a comment is a passage of
        its own, and this repository keeps its verdicts and evidence in
        comments. So the flag rides this call and only this one -- the
        board's other ``show`` readers (the issue detail API, sessions,
        milestone) keep the plain argv, and a test pins that. ``rag.index_comments``
        turns it off again without a code change; the stamp above already
        follows a comment-only write through ``comment_count``
        (claunch-cfvwg.5, user decision d-enable).

        The board's records are of one shape -- with the comments or without
        -- and the shape is stored beside them: a board whose shape moved
        drops its own records and re-reads, and the other boards keep theirs.
        The shape is per board because it is decided per board (a board
        reached over the relay never takes the flag).
        """
        # A board reached over the relay never takes the flag -- ``bd serve``
        # has no ``include_comments`` query key and the remote backend
        # REFUSES ``show`` with flags, so asking would turn its whole corpus
        # pass into an error. Such a board reads the way it always did and
        # its comments stay out of the corpus (they come back as
        # ``comments_omitted``). ``want_comments`` is the switch, read once
        # per pass by the caller so a save mid-pass cannot split one pass
        # between two shapes.
        transport = getattr(self.service.board, "transport_for", None)
        local = transport is None or transport(root) == "local"
        comments = local and want_comments is not False
        key = str(root)
        held = self._details.get(key)
        if held is not None and held.listing is issues and held.shape == comments:
            # The board answered the very listing object of the previous
            # pass: :meth:`beads.Board.issues` hands back its cached rows
            # only while nothing was written to the board since they were
            # read (CACHE_TTL, or the store marker unchanged). Comparing
            # every row's stamps again cost 5.7-6.8 ms of the loop a pass
            # over 4,720 issues for the same answer (claunch-lrt95.23.1.1),
            # and the build below takes the same ``full`` as its cue to
            # reuse the board's documents whole.
            return held.full
        shape, cached = (held.shape, held.records) if held is not None else (comments, {})
        # The stamps alone cannot tell a record read with comments from one
        # read without (an unchanged issue carries the same stamps either
        # way), so a shape that moved drops THIS board's records before the
        # changed set is computed and the pass re-reads them.
        if shape != comments:
            cached = {}
        changed = []
        for issue in issues:
            iid = issue.get("id")
            stamp = (issue.get("updated_at"), issue.get("comment_count"))
            hit = cached.get(iid)
            if hit is None or (hit[0], hit[1]) != stamp:
                changed.append(iid)
        tail = ["--include-comments"] if comments else []
        fetched = {}
        if local and len(changed) >= EXPORT_MIN:
            fetched = await self._export_rows(root, set(changed), comments)
        rest = [iid for iid in changed if iid not in fetched]
        for offset in range(0, len(rest), 40):
            ids = rest[offset:offset + 40]
            data = await self.service.board.br(root, ["show", *ids, *tail])
            for row in data if isinstance(data, list) else [data]:
                if isinstance(row, dict) and row.get("id"):
                    fetched[row["id"]] = row
        fresh, full = {}, []
        for issue in issues:
            iid = issue.get("id")
            stamp = (issue.get("updated_at"), issue.get("comment_count"))
            row = fetched.get(iid)
            if row is not None:
                fresh[iid] = (stamp[0], stamp[1], row)
                full.append(row)
                continue
            hit = cached.get(iid)
            if hit is not None and (hit[0], hit[1]) == stamp:
                fresh[iid] = hit
                full.append(hit[2])
        # A row the reads did not answer is asked for again next pass, so the
        # shortcut above is kept only for a listing every row of which has a
        # record here.
        whole = all(issue.get("id") in fresh for issue in issues if issue.get("id"))
        self._details[key] = _Details(comments, fresh, issues if whole else None, full)
        return full

    async def _export_rows(self, root, wanted, comments):
        """The rows of ``wanted`` from one ``bd export`` of ``root``'s board,
        keyed by id; ``{}`` when the export could not be read.

        ``bd export`` writes every issue with its labels, dependencies and
        comments as one JSON line each -- the fields ``show --include-comments``
        answers, less ``revision``, which the corpus does not read. The file
        goes under this service's index directory (never a fixed ``/tmp``
        name), is read a line at a time on a worker thread so only the wanted
        rows are held, and is removed whatever happened. The fork itself is an
        ordinary :meth:`Board.br` call, so it runs where the ``show`` batches
        ran. A row the export does not carry (``bd export`` leaves out
        infrastructure records that ``list --all`` may name) is read by the
        batches after it, and a failed export falls back to them entirely.
        """
        folder = Path(_rag_base(self.service)) / "export"

        def make() -> str:
            folder.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="corpus-", suffix=".jsonl", dir=str(folder))
            os.close(fd)
            return name

        try:
            name = await asyncio.to_thread(make)
        except OSError:
            log.warning("search: no place to export %s to; reading it with show", root,
                        exc_info=True)
            return {}
        try:
            await self.service.board.br(root, ["export", "-o", name])
            return await asyncio.to_thread(_read_export, name, wanted, comments)
        except Exception:  # noqa: BLE001 -- the batches still read every row
            log.warning("search: bd export of %s failed; reading it with show", root,
                        exc_info=True)
            return {}
        finally:
            await asyncio.to_thread(_unlink_quietly, name)


def _read_export(name, wanted, comments):
    """The rows of ``wanted`` in the ``bd export`` file ``name``, streamed.

    A board read without comments (``rag.index_comments`` off) keeps that
    shape: the export always carries them, so they are dropped here."""
    out = {}
    with open(name, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            iid = row.get("id") if isinstance(row, dict) else None
            if iid not in wanted:
                continue
            row.pop("_type", None)
            if not comments:
                row.pop("comments", None)
            out[iid] = row
    return out


def _unlink_quietly(name):
    try:
        os.unlink(name)
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("search: could not remove %s", name, exc_info=True)


class _MarkReader:
    """What says a session's records are the ones the last pass wrote: the
    stamps its three record writers took when they last loaded or saved them
    (observer rows, observer reports, session events), with the opening task
    the pass archives beside them. :meth:`read` answers None when a writer
    keeps no stamp, which makes the pass write that session every time, as it
    always did. The writers are looked up once, when the reader is made, so a
    pass asks each session only for its own stamps.

    Rewriting every registered session's records each pass serialised every
    event to JSON only for SQLite to find the payload unchanged: 2.5 s for
    the 143,417 records of the replayed archive, 68% of it ``json.dumps``
    (claunch-lrt95.8.2). The writers stamp at their save points because
    each of them saves after every change it makes to a list, and no other
    process writes these lists: the daemon reads their files once and keeps
    them (the observer's rows, the reports, the session events)."""

    __slots__ = ("obs", "rep", "events", "usable")

    def __init__(self, observer):
        self.obs = getattr(observer, "marks", None)
        self.rep = getattr(getattr(observer, "reports", None), "marks", None)
        events = getattr(observer, "session_events", None)
        self.events = None if events is None else getattr(events, "mark", None)
        self.usable = (isinstance(self.obs, dict) and isinstance(self.rep, dict)
                       and (events is None or self.events is not None))

    def read(self, session, name, task, created_at):
        if not self.usable:
            return None
        ev = None if self.events is None else self.events(session)
        return (self.obs.get(name), self.rep.get(name), ev, str(task or ""), created_at)


class _Pass:
    """One pass's registry as :meth:`Corpus._reuse` compares the next one with
    it: the session, definition and creation-stamp lists, the roots, the
    snapshots handed to the build, each name's position, the positions of the
    sessions not kept (their writers keep no stamp), and the stamp-log cursor
    taken before any stamp was read."""

    __slots__ = ("sessions", "sdefs", "created", "roots", "cursor", "snaps", "position",
                 "unkept", "checked")

    def __init__(self, sessions, sdefs, created, roots, cursor):
        self.sessions, self.sdefs, self.created = sessions, sdefs, created
        self.roots, self.cursor = roots, cursor
        self.snaps = self.position = self.unkept = self.checked = None

    def done(self, snaps, stale, fresh):
        """This pass, finished: what the next one compares with."""
        self.snaps = snaps
        if self.position is None:
            self.position = {sdef.name: i for i, sdef in enumerate(self.sdefs)}
            self.unkept = {i for i, sdef in enumerate(self.sdefs) if sdef.name not in fresh}
        else:
            self.unkept = {i for i in self.unkept | set(self.checked)
                           if self.sdefs[i].name not in fresh}
        return self


class _Kept:
    """A session's snapshot as one pass built it, with what it was built
    from: the session and definition objects, the creation stamp and the
    writers' stamps (see :meth:`Corpus._reuse`)."""

    __slots__ = ("session", "sdef", "created_at", "mark", "snap")

    def __init__(self, session, sdef, created_at, mark, snap):
        self.session, self.sdef, self.created_at = session, sdef, created_at
        self.mark, self.snap = mark, snap


class _Snap:
    """One registered session as the corpus build reads it. ``write`` is
    false for a session whose records the previous pass already wrote under
    the same stamps; ``events`` and ``extra`` are then not copied."""

    __slots__ = ("name", "root", "issue", "events", "extra", "task", "created_at",
                 "identity", "note", "summary", "write")

    def __init__(self, name, root, issue, events, extra, task, created_at, identity, note, summary,
                 write=True):
        self.name, self.root, self.issue = name, root, issue
        self.events, self.extra, self.task = events, extra, task
        self.created_at, self.identity, self.note, self.summary = created_at, identity, note, summary
        self.write = write


class _Details:
    """One board's ``show`` records as :meth:`Corpus._details_for` keeps them.

    ``shape`` says whether they were read with comments; ``records`` is
    ``{issue id: (updated_at, comment_count, record)}``; ``listing`` is the
    listing object they answer (``None`` when some of its rows went
    unanswered, so the next pass asks again) and ``full`` the records answered
    for it, in listing order."""

    __slots__ = ("shape", "records", "listing", "full")

    def __init__(self, shape, records, listing, full):
        self.shape, self.records, self.listing, self.full = shape, records, listing, full


class _BoardDocs:
    """One board's documents as one pass built them; see :class:`_IssueDocs`."""

    __slots__ = ("root", "full", "index", "owners", "issues", "docs")

    def __init__(self, root, full, index, owners, issues, docs):
        self.root, self.full, self.index = root, full, index
        self.owners, self.issues, self.docs = owners, issues, docs


class _IssueDocs:
    """One pass's issue and comment documents, kept for the next.

    A board row is read again only when its listing stamps move
    (``updated_at``, ``comment_count`` -- :meth:`Corpus._details_for`), so a
    row with the same stamps carries the same text; its documents also carry
    the board and the sessions that own the issue. Chunking and hashing every
    issue and comment again was 0.5-0.7 s of CPU a pass over 3,391 issues and
    40,007 comments for documents that had not changed (claunch-lrt95.8.1).

    A board whose records are the very list the previous pass built from
    (:meth:`Corpus._details_for` hands it back while the board's listing has
    not been read again) and whose owners are the same answers the previous
    pass's documents whole, and keeps the owner index it built over them: the
    per-issue stamps above still cost one pass over every issue and comment
    (claunch-lrt95.23.1.1). Only the last pass's boards are kept, so an issue
    that left every board leaves this too."""

    def __init__(self):
        self._kept = {}
        self._fresh = {}

    def board(self, board_key, root, full, snaps):
        """The documents of every issue in ``full`` and of its comments, with
        the sessions in ``snaps`` that own each issue."""
        prev = self._kept.get(board_key)
        same = prev is not None and prev.full is full and prev.root == str(root)
        index = prev.index if same else beads.MatchIndex(full)
        owners = {}
        for snap in snaps:
            if snap.root != root:
                continue
            for iid, via in index.owned(snap.name, issue=snap.issue, task=snap.task):
                owners.setdefault(iid, []).append({"name": snap.name, "via": via})
        if same and prev.owners == owners:
            self._fresh[board_key] = prev
            return prev.docs
        kept = prev.issues if prev is not None else {}
        issues, docs = {}, []
        for issue in full:
            iid = issue["id"]
            mine = owners.get(iid, [])
            comments = issue.get("comments") or []
            stamp = (str(root), issue.get("updated_at"), issue.get("comment_count"),
                     tuple(c.get("id") for c in comments),
                     tuple((o["name"], o["via"]) for o in mine))
            hit = kept.get(iid)
            if hit is None or hit[0] != stamp:
                hit = (stamp, _issue_documents(board_key, root, issue, mine))
            issues[iid] = hit
            docs.extend(hit[1])
        self._fresh[board_key] = _BoardDocs(str(root), full, index, owners, issues, docs)
        return docs

    def begin(self):
        self._fresh = {}

    def end(self):
        self._kept, self._fresh = self._fresh, {}


def _issue_documents(board_key, root, issue, owners):
    """An issue's document and one per comment, as the corpus carries them."""
    iid = issue["id"]
    common = {"kind": "beads", "issue": iid, "root": str(root),
              "assignee": issue.get("assignee"), "created_by": issue.get("created_by"),
              "sessions": owners, "at": issue.get("updated_at"),
              "href": "#/beads/" + quote(iid, safe=""),
              "source_url": "api/beads/" + quote(iid, safe="") + "?cwd=" + quote(str(root), safe="")}
    title = iid + " · " + issue.get("title", "")
    text = "\n".join(str(issue.get(k) or "") for k in ("description", "design", "acceptance_criteria", "notes"))
    text += "\n" + " ".join(issue.get("labels") or [])
    out = documents(f"beads:{board_key}:{iid}", title, text, **common)
    for comment in issue.get("comments", []):
        out.extend(documents(f"comment:{board_key}:{iid}:{comment['id']}", title + " · comment",
                             comment.get("text", ""), **{**common, "kind": "comment", "at": comment.get("created_at")}))
    return out


class _SessionDocs:
    """One pass's session documents, kept for the next.

    A session's document was built again on every pass -- some 11,700 new
    objects a pass on this machine -- so the index's sync compared each of
    them although almost none had changed (claunch-lrt95.19). The cache key
    is the whole argument list of :func:`_session_documents`, so no input of
    the document can change without missing it. Only the last pass's entries
    are kept, so a session that left the registry leaves this too."""

    def __init__(self):
        self._kept = {}
        self._fresh = {}

    def documents(self, name, text):
        key = (name, text)
        hit = self._kept.get(name)
        out = hit[1] if hit is not None and hit[0] == key else _session_documents(name, text)
        self._fresh[name] = (key, out)
        return out

    def begin(self):
        self._fresh = {}

    def end(self):
        self._kept, self._fresh = self._fresh, {}


def _session_text(snap):
    """A session document's text: who it is, the reader's note, the summary."""
    return "\n".join(str(v or "") for v in (snap.identity, snap.note, snap.summary))


def _session_documents(name, text):
    """A session's documents, from its name and :func:`_session_text` alone."""
    return documents("session:" + name, name, text,
                     kind="session", name=name, sessions=[{"name": name}],
                     href="#/s/" + quote(name, safe=""))


def _build(boards, snaps, event_docs=None, issue_docs=None, session_docs=None):
    """The corpus from what :meth:`Corpus.docs` gathered, and the per-record
    documents to hand back as ``event_docs`` on the next pass. Runs on a
    worker thread: it touches no live object, only the copies it was handed
    and the record archive.

    The pass runs every couple of minutes and almost all of its input is what
    the previous pass saw (claunch-1jy63.4: a live pass moved 0-8 of 236,000
    documents and cost 35 s of CPU). Two parts no longer pay for that again:
    the owners come from one :class:`beads.MatchIndex` per board instead of
    :func:`beads.match` walking every issue for every session (12-16 s of the
    25-31 s replayed), and a record whose stored payload is unchanged reuses
    its documents instead of being decoded and chunked again."""
    docs = []
    issue_docs = issue_docs if isinstance(issue_docs, _IssueDocs) else _IssueDocs()
    issue_docs.begin()
    for root, full in boards:
        board_key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        docs.extend(issue_docs.board(board_key, root, full, snaps))
    issue_docs.end()
    # Every session's records in one transaction, in the order the per-session
    # calls used to make them. The opening task is archived rather than
    # inlined below. Archived, it survives the session leaving the registry,
    # and it comes back in the loop underneath as its own result -- one
    # carrying a source_url, so a reader can open the whole task instead of
    # the passage that matched. Inlining it here as well would put the same
    # text on screen twice for one match.
    batch = []
    for snap in snaps:
        if not snap.write:
            continue
        batch.append((snap.name, snap.events))
        if snap.extra is not None:
            batch.append((snap.name, snap.extra))
        task = search_records.task_event(snap.task, snap.created_at)
        if task is not None:
            batch.append((snap.name, [task]))
    # No change hook for these writes: they are read back just below, so this
    # pass already covers them (see search_records.remember_many).
    search_records.remember_many(batch, notify=False)
    session_docs = session_docs if isinstance(session_docs, _SessionDocs) else _SessionDocs()
    session_docs.begin()
    for snap in snaps:
        # The note is the reader's own word for why this terminal exists,
        # so it belongs in the session's searchable text rather than only
        # on the row: it is how somebody finds the session they annotated
        # a fortnight ago and can no longer name. Read through getattr for
        # the same reason ``identity`` is -- a record written by an older
        # daemon has no such key and must not cost the corpus the session.
        # ``name`` is carried as well as ``sessions``: a result row that
        # *is* a session has to be able to say which one, so that the
        # answer can carry that session's state on the row itself rather
        # than only on a link beside it (see RagService._live_states).
        docs.extend(session_docs.documents(snap.name, _session_text(snap)))
    session_docs.end()
    state = event_docs if isinstance(event_docs, _RecordDocs) else _RecordDocs()
    docs.extend(state.refresh())
    return docs, state


class _RecordDocs:
    """The archived records' documents, kept between passes and refreshed from
    the archive's change log (:func:`search_records.changed_rows`).

    A pass used to fetch every stored payload -- 142,268 records, 103 MB --
    and hash each one to find the few that moved: 1.7-3.2 s of CPU a pass
    (claunch-lrt95.8, after claunch-1jy63.4 had already stopped re-decoding
    the unchanged ones). Now it reads the record keys in order and only the
    payloads logged since its cursor. One generation is held: ``refresh``
    replaces the map rather than adding to it, so a record that left the
    archive leaves the map.

    Reading every key in order still cost 0.16 s of the 0.21-0.25 s a pass
    spent here when nothing had moved (148,141 records, claunch-lrt95.23). So
    the map is kept in the archive's order with each record's sort key, and a
    pass reads only the logged records and the count: a record that changed
    in place keeps its slot, a new one that sorts after every kept one is
    appended, and anything else -- a record that moved in the order, a new one
    sorting earlier, a count the log does not explain -- reads the order
    again as before. A pass where nothing moved answers the previous list."""

    __slots__ = ("cursor", "docs", "sort", "out")

    def __init__(self):
        self.cursor = None
        self.docs = {}
        self.sort = {}
        self.out = []

    def refresh(self):
        since, logged = self.cursor, {}
        moved = search_records.changes_since(since)
        if moved is not None:
            if self._patch(*moved):
                return self.out
            # The log up to its cursor is trimmed now: read the order from
            # there, carrying the payloads it named.
            since = moved[0]
            logged = {(name, rid): payload for name, rid, _, _, payload in moved[2]}
        cursor, order, payloads, full, sort = search_records.changed_rows(since)
        if not full:
            payloads = {**logged, **payloads}
        previous = {} if full else self.docs
        if not full and any(key not in payloads and key not in previous for key in order):
            # A key this reader never saw and the log does not name: the
            # cursor cannot be trusted, so read everything once.
            cursor, order, payloads, full, sort = search_records.changed_rows(None)
            previous = {}
        current, out = {}, []
        for key in order:
            payload = payloads.get(key)
            if payload is not None:
                made = _event_documents({**json.loads(payload), "session": key[0]})
            else:
                made = previous[key]
            current[key] = made
            out.extend(made)
        self.cursor, self.docs, self.sort, self.out = cursor, current, sort, out
        return out

    def _patch(self, cursor, count, rows):
        """Apply the logged ``rows`` to the kept map, keeping the archive's
        order; False when they cannot be placed without reading the order."""
        docs, sort = self.docs, self.sort
        if not rows:
            if count != len(docs):
                return False
            self.cursor = cursor
            return True
        last = sort[next(reversed(docs))] if docs else None
        added = []
        for name, rid, at, rowid, payload in rows:
            key = (name, rid)
            if key in docs:
                if sort[key] != (at, rowid):
                    return False
            else:
                added.append(((at, rowid), key, payload))
        if count != len(docs) + len(added):
            return False
        added.sort()
        if added and last is not None and not last < added[0][0]:
            return False
        for name, rid, at, rowid, payload in rows:
            key = (name, rid)
            if key in docs:
                docs[key] = _event_documents({**json.loads(payload), "session": name})
        for skey, key, payload in added:
            docs[key] = _event_documents({**json.loads(payload), "session": key[0]})
            sort[key] = skey
        self.out = [doc for made in docs.values() for doc in made]
        self.cursor = cursor
        return True


def _event_documents(event):
    """One archived record's documents."""
    name, eid = event["session"], event["id"]
    text = event.get("text", "")
    if event.get("evidence"):
        text += "\n" + json.dumps(event["evidence"], ensure_ascii=False)
    if event.get("details"):
        text += "\n" + json.dumps(event["details"], ensure_ascii=False)
    if event.get("answer"):
        text += "\n" + event["answer"].get("text", "")
    kind = event.get("kind", "observer")
    # An opening task belongs to the session rather than to its
    # Observer stream, so its result opens the session page the way
    # the session's own document does.
    href = "#/s/" if kind == "opening-task" else "#/observer/session/"
    return documents(f"event:{name}:{eid}", f"{name} · {kind}", text,
                     kind=kind, event=eid, at=event.get("at"),
                     sessions=[{"name": name}], href=href + quote(name, safe=""),
                     source_url=f"api/search/records/{quote(name, safe='')}/{quote(eid, safe='')}")


EDITABLE = {"source", "sources", "profile", "base_url", "api_key", "embedding_model", "rerank_model", "verify_tls", "timeout", "batch", "candidates", "rerank_top", "watch_interval", "rate_limit", "preset", "presets", "root_serving", "index_comments"}
SOURCES = ("custom", "profile")


def _check_source_row(source, row):
    """Validate one connection path's stored values; return them cleaned."""
    if not isinstance(row, dict):
        raise ValueError(f"sources.{source} must be an object")
    unknown = set(row) - set(store.RAG_SOURCE_FIELDS[source])
    if unknown:
        raise ValueError(f"unsupported setting for the {source} connection: {sorted(unknown)[0]}")
    clean = {}
    for key, value in row.items():
        if not isinstance(value, str):
            raise ValueError(f"{source}.{key} must be text")
        clean[key] = value.strip()
    return clean


def proposed(body):
    """The config document a save (or a test) would write.

    Both connection paths stay in the block, each with its own endpoint and
    model ids (claunch-pxxn4): ``sources.custom`` holds the typed
    ``base_url``/``api_key``/models and ``sources.profile`` the profile name
    and the models that path uses. Choosing one leaves the other untouched,
    so switching the radio back restores that path's model ids instead of
    borrowing the ones that were just in force.

    Two body shapes reach here. The form sends ``sources`` with both rows. A
    caller that knows only the flat fields (``source`` plus
    ``base_url``/``api_key``/``embedding_model``/``rerank_model``/``profile``)
    still works: those land in the row ``source`` names. Only the chosen path
    is validated, so a profile-backed block needs no typed address.

    ``presets`` replaces the block's saved preset list and ``preset`` points
    at one of them (empty = the block's own rows). A preset carries its own
    connection, so the validation below checks the connection in force -- the
    active preset's fields when one resolves, else the legacy rows.
    """
    if not isinstance(body, dict) or set(body) - EDITABLE:
        raise ValueError("unsupported search setting")
    doc = store.load()
    block = dict(doc.get("rag") or {})
    rows = store.rag_source_rows(block)
    if "presets" in body:
        submitted = body["presets"]
        if not isinstance(submitted, list):
            raise ValueError("presets must be a list")
        if len(submitted) > store.RAG_MAX_PRESETS:
            raise ValueError(f"presets holds at most {store.RAG_MAX_PRESETS}")
        saved_by_id = {p["id"]: p for p in store.rag_presets(doc)}
        cleaned = []
        seen = set()
        for raw in submitted:
            preset = store.clean_rag_preset(raw)
            if preset is None:
                raise ValueError(
                    "each preset needs an id of lowercase letters, digits and hyphens"
                )
            if preset["id"] in seen:
                raise ValueError(f"duplicate preset id {preset['id']!r}")
            seen.add(preset["id"])
            # ``renamed_from`` is the card saying "this row is the preset that
            # used to be called X": the secret stays with the connection, not
            # with the name. It is a save-time hint only — dropping it here is
            # what keeps it out of the settings file (claunch-fhs7f.1).
            renamed_from = preset.pop("renamed_from", "")
            # An empty api_key field preserves the secret saved under this id,
            # the same rule the connection rows use.
            if not preset.get("api_key"):
                saved = saved_by_id.get(preset["id"]) or (
                    saved_by_id.get(renamed_from) if renamed_from else None)
                if saved and saved.get("api_key"):
                    preset["api_key"] = saved["api_key"]
            cleaned.append(preset)
        block["presets"] = cleaned
    merged_presets = store._rag_preset_rows(
        block.get("presets") if "presets" in body else (doc.get("rag") or {}).get("presets")
    )
    if "preset" in body:
        wanted = body["preset"]
        if not isinstance(wanted, str):
            raise ValueError("preset must be text")
        wanted = wanted.strip()
        if wanted and wanted not in {p["id"] for p in merged_presets}:
            raise ValueError(f"preset {wanted!r} is not one of the saved presets")
        block["preset"] = wanted
    # The connection the in-force path describes: the active preset's fields
    # when one resolves (submitted or already saved), else the legacy rows.
    # Flat keys keep writing the legacy rows either way -- they are the
    # fallback a dangling preset pointer falls back to.
    wanted_now = str(block.get("preset") or "").strip()
    preset_row = next((p for p in merged_presets if p["id"] == wanted_now), None)
    if preset_row is not None:
        check_source = "profile" if preset_row.get("source") == "profile" else "custom"
        check_rows = {
            "custom": {
                "base_url": preset_row.get("base_url", ""),
                "api_key": preset_row.get("api_key", ""),
                "embedding_model": preset_row.get("embedding_model", ""),
                "rerank_model": preset_row.get("rerank_model", ""),
            },
            "profile": {
                "profile": preset_row.get("profile", ""),
                "embedding_model": preset_row.get("embedding_model", ""),
                "rerank_model": preset_row.get("rerank_model", ""),
            },
        }
    else:
        check_source = ""
        check_rows = rows
    if "sources" in body:
        submitted = body["sources"]
        if not isinstance(submitted, dict):
            raise ValueError("sources must be an object")
        for source, row in submitted.items():
            if source not in SOURCES:
                raise ValueError(f"unknown connection: {source}")
            clean = _check_source_row(source, row)
            # An empty password field preserves the saved secret.
            if not clean.get("api_key"):
                clean.pop("api_key", None)
            rows[source].update(clean)
    if "source" in body and body["source"] not in SOURCES:
        raise ValueError("source must be custom or profile")
    # The path a flat body writes into. ``source`` in this same body wins, so
    # one request can switch the connection and set that path's models.
    pending = body.get("source") or block.get("source")
    active = "profile" if pending == "profile" else "custom"
    for key, value in body.items():
        if key in ("source", "sources", "preset", "presets"):
            continue
        if key in ("profile", "base_url", "api_key", "embedding_model", "rerank_model"):
            if not isinstance(value, str):
                raise ValueError(f"{key} must be text")
            if key == "api_key" and not value:
                continue  # An empty password field preserves the saved secret.
            value = value.strip()
            # A flat value belongs to the path it describes: ``profile`` and
            # ``base_url``/``api_key`` each to their own row, and the model ids
            # to the row this body's ``source`` picks.
            chosen = "profile" if key == "profile" else (
                "custom" if key in ("base_url", "api_key") else active
            )
            rows[chosen][key] = value
            continue
        elif key == "verify_tls":
            if not isinstance(value, bool):
                raise ValueError("verify_tls must be boolean")
        elif key == "root_serving":
            # The /v1 correction's opt-out for root-serving endpoints (TEI):
            # the block-level flag the legacy custom row and the test probe
            # read, while a preset row carries its own (claunch-rag-preset-
            # always-hn5bc.1).
            if not isinstance(value, bool):
                raise ValueError("root_serving must be boolean")
            block[key] = value is True
        elif key == "index_comments":
            # The corpus's comment switch (claunch-cfvwg.5). Block-level, not
            # per preset: it decides what a whole corpus pass asks each
            # board for, and a preset names a connection, not a corpus.
            if not isinstance(value, bool):
                raise ValueError("index_comments must be boolean")
            block[key] = value is True
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{key} must be a number")
            if value < (0 if key in ("watch_interval", "rate_limit") else 1) or value > 10000:
                raise ValueError(f"{key} is out of range")
            if key in ("batch", "candidates", "rerank_top", "rate_limit") and int(value) != value:
                raise ValueError(f"{key} must be an integer")
        block[key] = value
    if "source" in body:
        block["source"] = body["source"]
    source = check_source or active
    check = check_rows
    # Only the path in force is validated. The card sends both rows on every
    # save, so "this request carried the profile row" says nothing about
    # whether the profile path is the one being chosen -- and a stale profile
    # name left in the row out of force (the card keeps it, so switching back
    # restores it) would block a custom save the reader meant to make
    # (claunch-pxxn4, found in review). The stale name is kept and diagnosed
    # by ``profile_error`` when that path is chosen. With a preset in force
    # the same rule covers the preset's own rows.
    profile_name = check["profile"].get("profile", "")
    if source == "profile":
        if not profile_name:
            raise ValueError("choose a profile for the profile connection")
        store.rag_profile_backend(profile_name, doc)
    if source == "custom" and not check["custom"].get("base_url"):
        raise ValueError("base_url must be an HTTP(S) endpoint without credentials, query or fragment")
    if check["custom"].get("base_url"):
        # Well-formedness of the stored address is checked even while the
        # profile path is in force: the row is written either way, and an
        # address that cannot be parsed is refused at the moment it is given
        # rather than at the switch that would trust it.
        address = urlsplit(check["custom"]["base_url"])
        if address.scheme not in ("http", "https") or not address.hostname or address.username or address.password or address.query or address.fragment:
            raise ValueError("base_url must be an HTTP(S) endpoint without credentials, query or fragment")
    block.pop("dimensions", None)  # Output width is learned from model responses.
    # The per-path values now live in their rows. Leaving a copy at the block
    # root would be a second place they can disagree from, and the copy would
    # be the one that goes stale -- ``rag_config`` reads the rows whenever they
    # are there, so a stale root key would look saved and change nothing.
    for key in ("profile", "base_url", "api_key", "embedding_model", "rerank_model"):
        block.pop(key, None)
    block["sources"] = rows
    doc["rag"] = block
    return doc


def profile_rows(doc=None):
    """Every profile semantic search could call: name, endpoint, whether it has a key.

    A profile whose provider has no OpenAI-compatible endpoint is left out:
    this list is a picker. The configured one is still diagnosed by
    ``profile_error`` when it cannot be resolved.
    """
    from .. import profile as profile_mod

    doc = store.load() if doc is None else doc
    rows = []
    for prof in profile_mod.list_all():
        try:
            base, key, _provider = store.rag_profile_backend(prof.name, doc)
        except ValueError:
            continue
        rows.append({"name": prof.name, "base_url": base, "has_key": bool(key)})
    return rows


def _rag_base(service):
    """The directory the collections live in for this service."""
    root = getattr(service, "_root_dir", None)
    return root if root is not None else rag.paths.rag_dir()


def _read_paths(service, base, cfg):
    """Which collection each reading config resolves to, keyed by preset id.

    The pairing has to be the runtime's own ``rag.RagService._index_path``.
    A name-based pairing misses the pre-preset ``<corpus>.zvec``: it carries
    no ``identity`` and its sidecar may carry no ``model_key``, while
    ``_index_path`` adopts it whenever the sidecar's key matches the model —
    so a preset (or a direct config) reading that collection had no entry
    beside its name and the delete guard let it go (claunch-fhs7f.1 review).
    ``""`` is the active config.

    The board corpora are keyed by root (``beads-<hash>``), so asking for the
    three ``KINDS`` keys alone attributed no board collection to any preset:
    the table said ``없음`` beside a collection search was actually reading
    (claunch-i2i95). The roots the watcher holds are the keys a board corpus
    can have, so they are added to the set.
    """
    try:
        doc = store.load()
    except (OSError, ValueError):
        doc = {}
    block = dict(doc.get("rag") or {}) if isinstance(doc, dict) else {}
    keys = list(rag.KINDS)
    for root in list(getattr(service, "_watched", {}).values()):
        try:
            keys.append(service._key("beads", root))
        except Exception:  # pragma: no cover - a root the key builder refuses
            continue

    def paths(conf):
        return {service._index_path(base, key, conf) for key in keys}

    out = {"": paths(cfg)}
    for preset in store.rag_presets(doc):
        conf = store.rag_config({"rag": {**block, "preset": preset["id"]}})
        out[preset["id"]] = paths(conf)
    return out


def _store_rows(service, base, *, sizes=True):
    """Every collection on disk, marked with who reads it.

    ``rag.rag_stores`` answers what exists; this adds the two facts the DB
    panel's delete rule needs: which presets read the store, and whether the
    running config is the one reading it. Both are answered by the path the
    runtime would open — ``_index_path`` — so a collection adopted under the
    pre-preset rule is attributed to its reader like any other
    (claunch-fhs7f.1). ``sizes`` is passed through: the search card lists
    these to find unopened collections and does not need the size walk
    (claunch-c7vjm).
    """
    cfg = service.config()
    rows = rag.rag_stores(base, sizes=sizes)
    readers = _read_paths(service, base, cfg)
    active = readers.get("", set())
    for row in rows:
        path = Path(row["path"])
        row["presets"] = [pid for pid, paths in readers.items() if pid and path in paths]
        row["in_use"] = path in active
    return rows


def _preset_db(preset):
    """The store identity a saved preset reads: ``db``, else its model key.

    The same rule ``store.rag_config`` applies to the preset in force, so
    the DB panel's rename and delete see a preset that never named a ``db``
    reading the collection its model built (claunch-r4796).
    """
    named = store.rag_model_key_slug(str(preset.get("db") or ""))
    if named:
        return named
    return store.rag_model_key_slug(
        str(preset.get("model_key") or "") or str(preset.get("embedding_model") or ""))


def _db_files(base, identity):
    """Every collection directory and sidecar of one named DB.

    A DB is a store identity shared by one collection per corpus
    (``<corpus>.<identity>.zvec`` with its ``.meta.json``). A sidecar can
    exist without its directory -- the corpus was configured but never
    embedded -- and it still names the DB, so it moves and goes with it.
    """
    out = []
    if not identity:
        return out
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return out
    for path in entries:
        name = path.name
        if name.endswith(".zvec") and path.is_dir():
            stem = name[: -len(".zvec")]
        elif name.endswith(".meta.json") and path.is_file():
            stem = name[: -len(".meta.json")]
        else:
            continue
        _corpus, _, ident = stem.partition(".")
        if ident == identity:
            out.append(path)
    return out


def _db_width_conflict(doc, base, probe_dims=0):
    """Why the active preset's DB cannot hold this model's vectors.

    A preset that names its own ``db`` keeps that collection across a model
    swap, which is the point of the field (claunch-fhs7f.1) — but a
    collection's width is fixed when its vectors are written. Pointing a
    4096-dimension model at a 768-dimension store fails at the first query
    with ``dimension mismatch``, far from the save that caused it, so the
    save is where it is refused.

    The DB checked is the one the preset resolves to, which is its stored
    ``db`` or, when it names none, the identity derived from its model
    (``store.rag_config``). Before, only a stored ``db`` was checked, so the
    common preset — no ``db`` at all — saved a model of a new width over a
    collection of the old one and failed at the first query instead
    (claunch-i2i95).

    The width the model produces comes from the connection test the card ran
    plain (``probe_dims``) when it sent one; without it, from the sidecar of a
    collection this same model built. That fallback can be stale — a server
    that changed its output width under the same model name leaves a sidecar
    that says the old number — so a probe, when there is one, wins.
    """
    cfg = store.rag_config(doc)
    active = cfg.get("preset") or ""
    row = next((p for p in store.rag_presets(doc) if p["id"] == active), None)
    named = (store.rag_model_key_slug(str((row or {}).get("db") or ""))
             or store.rag_model_key_slug(str(cfg.get("db") or "")))
    if not named:
        return None
    model_slug = store.rag_model_key_slug(str(cfg.get("embedding_model") or ""))
    rows = rag.rag_stores(base)
    target = next((r["dims"] for r in rows if r["identity"] == named and r["dims"]), 0)
    known = int(probe_dims or 0) or next((
        r["dims"] for r in rows
        if r["dims"] and r["identity"] != named
        and (r["model_key"] == model_slug or store.rag_model_key_slug(r["model"]) == model_slug)
    ), 0)
    if not target or not known or target == known:
        return None
    return (
        f"DB {named!r} holds {target}-dimension vectors and "
        f"{cfg.get('embedding_model')!r} produces {known} — point the preset at a DB "
        f"this model built, or give it a new DB name"
    )


def public_settings():
    """What the Settings card draws. No secret crosses this boundary.

    ``base_url`` is the typed custom address (what the form field holds);
    ``resolved`` is what a call would use under the chosen ``source``.
    ``sources`` carries both rows so the card can fill each path's own model
    ids when the reader switches the radio (claunch-pxxn4) — the row not in
    force would otherwise be invisible, and a switch would look like it had
    changed models.
    """
    doc = store.load()
    # Preset-only card (claunch-rag-preset-always-hn5bc): a pointer that
    # resolves to nothing is migrated here, on the read the card opens with
    # — legacy direct settings become a preset named after their model, and
    # the picker never shows an unowned connection.
    migrated = store.rag_migrate_legacy_preset(doc)
    if migrated is not None:
        store.save(migrated)
        doc = migrated
    block = doc.get("rag") if isinstance(doc.get("rag"), dict) else {}
    cfg = store.rag_config(doc)
    custom = store.rag_config({"rag": {**block, "source": "custom"}})
    stored = store.rag_source_rows(block)
    rows = {
        source: {k: stored[source].get(k, "") for k in store.RAG_SOURCE_FIELDS[source]}
        for source in SOURCES
    }
    # The secret never leaves the daemon, and each row keeps exactly the keys a
    # save accepts -- the card posts these rows straight back, and one carrying
    # an extra key would be refused by ``_check_source_row``. Whether a key is
    # on file is the top-level ``api_key_set``.
    rows["custom"].pop("api_key", None)
    out = {k: cfg[k] for k in EDITABLE - {"api_key", "base_url", "sources", "presets"}}
    # The secret never leaves the daemon here either: a preset row reports
    # whether a key is on file, never the key -- the card posts these rows
    # straight back and an empty api_key field preserves the saved secret.
    # ``api_key_set`` answers the card's field placeholder: does the row the
    # reader is editing carry a key. With a preset in force that is the
    # preset row; the resolved custom config cannot answer it for a
    # profile-source preset, whose backend lives outside the synthetic
    # custom-spelled document (claunch-rag-preset-always-hn5bc).
    stored = store.rag_source_rows(block)
    active_row = next((p for p in store.rag_presets(doc) if p["id"] == cfg["preset"]), None)
    key_on_file = bool((active_row or stored["custom"]).get("api_key"))
    out.update({
        "base_url": custom["base_url"],
        "api_key_set": key_on_file,
        "configured": store.rag_configured(cfg),
        "profile_error": cfg["profile_error"],
        "model_key": cfg.get("model_key") or "",
        # The collection the active preset reads. Equal to ``model_key``
        # unless the preset names one (claunch-fhs7f.1).
        "db": cfg.get("db") or "",
        # The saved-list ceiling the daemon enforces on the settings PUT, so
        # the card can show "N/20" and pre-empt the server's refusal instead
        # of erroring after the fact (claunch-rag-preset-always-hn5bc.2).
        "preset_max": store.RAG_MAX_PRESETS,
        "resolved": {"base_url": cfg["base_url"], "has_key": bool(cfg["api_key"])},
        "profiles": profile_rows(doc),
        "sources": rows,
        "presets": [
            {**{k: v for k, v in p.items() if k != "api_key"},
             "api_key_set": bool(p.get("api_key"))}
            for p in store.rag_presets(doc)
        ],
    })
    return out


def install(app):
    service = app["rag"]
    service.all_docs = Corpus(service, app["observer"]).docs
    changed = lambda: service.enqueue("unified", source="records")
    search_records.change_hooks.append(changed)

    async def cleanup(_app):
        search_records.change_hooks.remove(changed)
    app.on_shutdown.append(cleanup)

    async def settings(request):
        if request.method == "GET":
            return web.json_response(public_settings())
        try:
            body = await request.json()
            # The width the card's last connection test measured, when it sent
            # one: the live number beats a sidecar that may predate a server
            # changing its output width under the same model name. Taken out
            # of the body before ``proposed`` reads it — that walk treats an
            # unknown key as a numeric setting and would write it to the file.
            try:
                probe_dims = int((body or {}).get("probe_dims") or 0) if isinstance(body, dict) else 0
            except (TypeError, ValueError):
                probe_dims = 0
            if isinstance(body, dict):
                body.pop("probe_dims", None)
            doc = proposed(body)
            # A named DB outlives a model swap, so a width the store cannot
            # hold is refused here rather than at the first query
            # (claunch-fhs7f.1). The DB checked is the one the preset resolves
            # to, derived identity included (claunch-i2i95).
            conflict = _db_width_conflict(doc, _rag_base(service), probe_dims=probe_dims)
            if conflict:
                raise ValueError(conflict)
            # Stop old-model syncs before changing their endpoint or vectors.
            await service.shutdown()
            store.save(doc)
            service._indexes.clear()
            service._progress.clear()
            service.start()
            await service.catch_up()
            service.enqueue("unified", source="settings")
            return web.json_response(public_settings())
        except (ValueError, store.StoreError) as exc:
            service.start()
            return web.json_response({"error": str(exc)}, status=400)

    async def test(request):
        stage, dimensions = "embedding", None
        try:
            body = await request.json()
            # The probe tests what is on screen, not what is saved: the card
            # posts the field values as the legacy rows, and a saved preset
            # pointer would make proposed()/rag_config resolve the preset's
            # stored connection instead — the exact values the reader is
            # about to change (claunch-rag-preset-always-hn5bc). Pointing the
            # body at no preset leaves the submitted rows as the connection
            # the probe validates and calls.
            if isinstance(body, dict):
                body["preset"] = ""
            cfg = store.rag_config(proposed(body))
            if not store.rag_configured(cfg):
                if cfg["profile_error"]:
                    return web.json_response({"error": f"Profile connection unavailable: {cfg['profile_error']}", "stage": "config"}, status=400)
                raise ValueError("API address, key and embedding model are required")
            client = service._client(cfg)
            vectors = await client.embed(["search connection test"], purpose="probe")
            dimensions = len(vectors[0])
            if cfg.get("rerank_model"):
                stage = "rerank"
                scores = await client.rerank("search", ["search connection test"], 1)
                if not scores:
                    raise ValueError("rerank returned no results")
            return web.json_response({"ok": True, "dimensions": len(vectors[0]), "rerank": bool(cfg.get("rerank_model"))})
        except (ValueError, rag.RagError, store.StoreError):
            # Endpoint errors can echo credentials or private provider output.
            message = (f"Embedding succeeded ({dimensions} dimensions); rerank failed. Check the rerank model and endpoint."
                       if stage == "rerank" else "Embedding connection test failed. Check endpoint, credentials and model ID.")
            return web.json_response({"error": message, "stage": stage, "dimensions": dimensions}, status=400)

    async def record(request):
        event = search_records.find(request.match_info["name"], request.match_info["event"])
        if event is None:
            raise web.HTTPNotFound()
        return web.json_response(event)

    async def backfill_pause(request):
        """Hold the backfill consumer; queued corpora keep their order."""
        return web.json_response({"paused": service.pause_backfill()})

    async def backfill_resume(request):
        """Let the consumer drain the queue from where the pause left it."""
        return web.json_response({"paused": service.resume_backfill()})

    async def selftest(request):
        """Sample a corpus and check its entries retrieve at threshold.

        The check to run after switching presets: does the store the active
        model opened answer its own entries within ``top_k`` at a similarity
        of at least ``threshold``. Never rate-limited -- the embeddings are
        the query path, which the limiter never delays.
        """
        try:
            body = await request.json() if request.can_read_body else {}
            if not isinstance(body, dict):
                raise ValueError("body must be an object")
            kind = str(body.get("kind") or "sessions")
            if kind not in rag.KINDS:
                raise ValueError(f"unknown corpus {kind!r}")
            root = None
            if kind == "beads":
                root = await service.resolve_root(str(body.get("cwd") or ""))
                if root is None:
                    raise ValueError("cwd does not resolve to a known board")
            result = await service.self_test(
                kind, root,
                sample=int(body.get("sample") or 20),
                threshold=(body.get("threshold") if body.get("threshold") is not None else 0.5),
                top_k=int(body.get("top_k") or 5),
            )
            return web.json_response(result)
        except (ValueError, rag.RagError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def dbs(request):
        """Every collection on disk, with the presets that read it.

        The DB panel's source. A preset names a collection with ``db`` and
        falls back to its model identity; either way this lists what is
        there — name, width, model, size — so the reader can point a preset
        at a store it already has before a model swap (claunch-fhs7f.1).

        ``?sizes=0`` skips the per-collection walk that totals the files.
        The search card asks for the list to find collections no index has
        opened yet, and it asks on a timer; the size it does not draw there
        is the expensive part (claunch-c7vjm).
        """
        cfg = service.config()
        sizes = request.query.get("sizes", "1") not in ("0", "false", "no")
        rows = _store_rows(service, _rag_base(service), sizes=sizes)
        return web.json_response({
            "dbs": rows,
            "active": cfg.get("db") or "",
            "model": cfg.get("embedding_model") or "",
        })

    async def dbs_delete(request):
        """Remove one collection and its sidecar.

        A store a preset reads is refused, and so is the one the active
        config reads: the vectors cannot be rebuilt without asking the
        provider again, and the row already names its readers, so the
        reader clears the pointer first. Deleting a collection nobody
        reads is the only case where nothing downstream changes
        (claunch-fhs7f.1).
        """
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        db = str(body.get("db") or "").strip()
        if db:
            return await _delete_db(db)
        name = str(body.get("name") or "").strip()
        row = next((r for r in _store_rows(service, _rag_base(service)) if r["name"] == name), None)
        if row is None:
            return web.json_response(
                {"error": f"DB {name or '(이름 없음)'}을 찾지 못했습니다."}, status=400)
        identity = row["identity"] or row["model_key"]
        if row["presets"] or row["in_use"]:
            readers = ", ".join(row["presets"]) if row["presets"] else "현재 활성 설정"
            return web.json_response(
                {"error": f"DB {identity or name}을 쓰는 곳이 있습니다: {readers} — "
                          f"그 프리셓의 DB 이름을 먼저 바꾼 뒤 삭제하세요."}, status=400)
        path = Path(row["path"])
        # An open collection holds an exclusive lock on its directory, so it
        # is closed before the directory goes -- and dropped from the table
        # so a later open builds a fresh one rather than reusing a handle
        # whose files are gone.
        for key, index in list(service._indexes.items()):
            if getattr(index, "path", None) == path:
                service._indexes.pop(key, None)
                index.close()
        try:
            shutil.rmtree(path)
            sidecar = path.with_suffix(".meta.json")
            if sidecar.exists():
                sidecar.unlink()
        except OSError as exc:
            return web.json_response({"error": f"삭제하지 못했습니다: {exc}"}, status=400)
        return web.json_response({"deleted": name, "dbs": _store_rows(service, _rag_base(service))})

    def _db_readers(base, identity):
        """The presets (and the running config) reading one named DB."""
        try:
            doc = store.load()
        except (OSError, ValueError, store.StoreError):
            doc = {}
        names = [p["id"] for p in store.rag_presets(doc) if _preset_db(p) == identity]
        in_use = False
        for row in _store_rows(service, base):
            if row["identity"] != identity:
                continue
            names.extend(pid for pid in row["presets"] if pid not in names)
            in_use = in_use or row["in_use"]
        return names, in_use

    async def _delete_db(identity):
        """Remove every collection of one named DB, sidecars included.

        The panel lists a DB once however many corpora it holds, so its
        delete takes the whole DB. The reader rule is the per-collection
        one: a DB a preset reads stays until that preset points elsewhere
        (claunch-r4796).
        """
        base = _rag_base(service)
        files = _db_files(base, identity)
        if not files:
            return web.json_response({"error": f"DB {identity}을 찾지 못했습니다."}, status=400)
        readers, in_use = _db_readers(base, identity)
        if readers or in_use:
            who = ", ".join(readers) if readers else "현재 활성 설정"
            return web.json_response(
                {"error": f"DB {identity}을 쓰는 프리셋이 있습니다: {who} — "
                          f"그 프리셋의 DB를 다른 DB로 바꾼 뒤 삭제하세요."}, status=400)
        for key, index in list(service._indexes.items()):
            if getattr(index, "path", None) in files:
                service._indexes.pop(key, None)
                index.close()
        try:
            for path in files:
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.exists():
                    path.unlink()
        except OSError as exc:
            return web.json_response({"error": f"삭제하지 못했습니다: {exc}"}, status=400)
        return web.json_response({"deleted": identity, "dbs": _store_rows(service, base)})

    async def dbs_rename(request):
        """Rename one named DB: its collections, sidecars and every reader.

        A DB's name is the middle part of ``<corpus>.<identity>.zvec``, so a
        rename moves each corpus's directory and sidecar to the new name and
        rewrites ``db`` on every preset that read the old one -- a preset
        that never named a ``db`` and read the store through its model key
        gets the new name written down, or it would go on looking for the
        old directory and embed the corpus again. The vectors do not change.
        The service is stopped first (an open collection holds a lock on
        its directory) and started again whatever happens; a move that
        fails part-way is undone (claunch-r4796).
        """
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        old = str(body.get("from") or "").strip()
        new = store.rag_model_key_slug(str(body.get("to") or ""))
        base = _rag_base(service)
        if not old:
            return web.json_response({"error": "이름을 바꿀 DB를 지정하세요."}, status=400)
        if not new:
            return web.json_response(
                {"error": "새 DB 이름에 쓸 수 있는 글자가 없습니다 — 영문 소문자·숫자·하이픈을 쓰세요."},
                status=400)
        if new == old:
            return web.json_response({"error": f"DB 이름이 이미 {old}입니다."}, status=400)
        files = _db_files(base, old)
        if not files:
            return web.json_response({"error": f"DB {old}을 찾지 못했습니다."}, status=400)
        if _db_files(base, new):
            return web.json_response(
                {"error": f"DB {new}이 이미 있습니다 — 다른 이름을 쓰세요."}, status=400)
        try:
            doc = store.load()
        except (OSError, ValueError, store.StoreError) as exc:
            return web.json_response({"error": f"설정 파일을 읽지 못했습니다: {exc}"}, status=400)
        block = doc.get("rag") if isinstance(doc, dict) else None
        moved_presets = []
        if isinstance(block, dict) and isinstance(block.get("presets"), list):
            for raw in block["presets"]:
                clean = store.clean_rag_preset(raw)
                if clean is not None and _preset_db(clean) == old:
                    raw["db"] = new
                    moved_presets.append(clean["id"])
            # A preset that already names the new DB but has not built it yet
            # would, after the move, read vectors another model made.
            claimed = [
                clean["id"]
                for clean in map(store.clean_rag_preset, block["presets"])
                if clean is not None and clean["id"] not in moved_presets
                and _preset_db(clean) == new
            ]
            if claimed:
                return web.json_response(
                    {"error": f"프리셋 {', '.join(claimed)}이 이미 DB 이름 {new}을 씁니다 — 다른 이름을 쓰세요."},
                    status=400)
        await service.shutdown()
        moved = []
        try:
            for path in files:
                suffix = ".zvec" if path.name.endswith(".zvec") else ".meta.json"
                corpus = path.name[: -len(suffix)].partition(".")[0]
                target = base / f"{corpus}.{new}{suffix}"
                os.replace(path, target)
                moved.append((path, target))
            if moved_presets:
                store.save(doc)
        except (OSError, store.StoreError) as exc:
            for source, target in reversed(moved):
                try:
                    os.replace(target, source)
                except OSError:
                    pass
            service.start()
            return web.json_response({"error": f"이름을 바꾸지 못했습니다: {exc}"}, status=400)
        service._indexes.clear()
        service._progress.clear()
        service.start()
        await service.catch_up()
        return web.json_response({
            "renamed": old, "db": new, "presets": moved_presets,
            "dbs": _store_rows(service, base),
        })

    app.router.add_get("/api/rag/settings", settings)
    app.router.add_put("/api/rag/settings", settings)
    app.router.add_get("/api/rag/dbs", dbs)
    app.router.add_post("/api/rag/dbs/delete", dbs_delete)
    app.router.add_post("/api/rag/dbs/rename", dbs_rename)
    app.router.add_post("/api/rag/backfill/pause", backfill_pause)
    app.router.add_post("/api/rag/backfill/resume", backfill_resume)
    app.router.add_post("/api/rag/test", test)
    app.router.add_post("/api/rag/selftest", selftest)
    app.router.add_get("/api/search/records/{name}/{event}", record)
