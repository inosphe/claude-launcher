"""The Fleet status view (claunch-n5fvj): what a launched fleet is doing now.

claunch-85vet let a preset declare ``status`` and ``actions`` and recorded
every launch (:mod:`.fleet_launches`); this module draws them. Given one
launch record it answers the preset's declared status blocks and actions:

- ``milestone``: the milestone's scopes, one row each (state, worker,
  branch, design base) from :func:`claude_launcher.milestone.scope_rows`,
  and the per-worker assignments of ``milestone.state``.
- ``planner``: the planner panel of the milestone's ``planner.kind``
  (:mod:`claude_launcher.planner_http`, GET only). An unreachable server
  makes that panel say so; the scope table above is drawn regardless.
- the fleet's sessions: status, parent and the active work of their runs
  (a worker waiting in the background shows as a waiting task, not as an
  idle session that "stopped" -- R2, th-1a6429 m-f9497b6c).
- ``actions``: ``report <task>`` and ``select <option>`` on the root
  session's run, each with whether it can be pressed now and why not.

Nothing here runs a command a preset names (85vet decision d1): the
declared ``run`` values are the kinds above, checked by ``fleet.validate``.
Reads only; :func:`apply_action` is the one write, and the HTTP route lets
only a person through.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import urllib.parse
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from .. import fleet, milestone, planner_http

LOG = logging.getLogger("claunch.daemon.fleet_status")

#: A build at least this long writes one daemon.log line with its stages
#: (claunch-hu9f6). An open Fleet pane rebuilds every ~10 s, so a line per
#: build would grow the log by itself; the answer's ``timings`` has the
#: stages of every build.
SLOW_BUILD_LOG_S = 5.0


class _Timings:
    """Seconds per stage of one :func:`build` (claunch-hu9f6): the answer's
    ``timings``, ``{stage: s, ..., "total": s}``, each rounded to 10 ms."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()
        self.stages: Dict[str, float] = {}

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t = time.perf_counter()
        try:
            yield
        finally:
            self.stages[name] = round(self.stages.get(name, 0.0) + time.perf_counter() - t, 3)

    def done(self) -> Dict[str, float]:
        out = {k: round(v, 2) for k, v in self.stages.items()}
        out["total"] = round(time.perf_counter() - self._t0, 2)
        return out


def _settled(fut: "Future", what: str) -> dict:
    """A prefetched gds6 read's answer; a read that raised is that read
    ``refused`` (its cell says so), not a failed build (claunch-hu9f6)."""
    try:
        return fut.result()
    except Exception as exc:  # noqa: BLE001 -- one read's failure stays in its cell
        return {"state": "refused", "error": f"{what}: {exc!r}"}


def _session_rows(names: List[str], lookup: Callable[[str], Optional[dict]],
                  runs_of: Callable[[str, str], List[dict]]) -> List[dict]:
    rows = []
    for name in names:
        info = lookup(name) or {}
        cwd = str(info.get("cwd") or "")
        runs = runs_of(cwd, name) if cwd else []
        rows.append({"session": name, "status": str(info.get("status") or "unknown"),
                     "parent": str(info.get("parent") or ""), "cwd": cwd,
                     "known": bool(info),
                     "runs": [{"scope": r.get("scope"), "workflow": r.get("workflow"),
                               "status": r.get("status"), "current": list(r.get("current") or [])}
                              for r in runs if r.get("status") not in ("done", "aborted")]})
    names_set = set(names)
    for r in rows:
        r["root"] = r["parent"] not in names_set
    return rows


def _preset_workflows(node) -> set:
    """Every ``workflow`` value a preset declares (its root and groups)."""
    out: set = set()
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "workflow" and isinstance(v, str) and v.strip():
                out.add(v.strip())
            else:
                out |= _preset_workflows(v)
    elif isinstance(node, list):
        for v in node:
            out |= _preset_workflows(v)
    return out


def fleet_sessions(rec: dict, preset: Optional[dict],
                   lookup: Callable[[str], Optional[dict]],
                   runs_of: Callable[[str, str], List[dict]],
                   children_of: Optional[Callable[[str], List[str]]] = None) -> List[dict]:
    """The launch's sessions (its record's ``sessions``) and, after them, the
    sessions the fleet made later (claunch-9xahu: the scheduler's worker
    ``-w3`` spawned after the launch was not on the panel). A later one is a
    live descendant of a launch session that runs a fleet workflow -- one the
    preset declares, or one a launch session runs; a reviewer or a one-off
    child with no such run is not the fleet's and is left out. Rows of later
    sessions carry ``late: True``."""
    names = [str(n) for n in rec.get("sessions") or [] if n]
    rows = _session_rows(names, lookup, runs_of)
    if children_of is None:
        return rows
    flows = _preset_workflows(preset or {})
    for r in rows:
        flows |= {str(x.get("workflow") or "") for x in r.get("runs") or []} - {""}
    seen = set(names)
    queue = list(names)
    late: List[str] = []
    while queue:
        name = queue.pop(0)
        try:
            kids = list(children_of(name) or [])
        except Exception:  # noqa: BLE001 -- an unreadable tree adds nobody
            kids = []
        for kid in kids:
            kid = str(kid or "")
            if not kid or kid in seen:
                continue
            seen.add(kid)
            queue.append(kid)
            late.append(kid)
    extra = []
    for row in _session_rows(late, lookup, runs_of):
        if row["status"] in ("exited", "unknown") or not row["known"]:
            continue
        if not any(str(x.get("workflow") or "") in flows for x in row.get("runs") or []):
            continue
        extra.append({**row, "late": True})
    every = rows + extra
    names_set = {r["session"] for r in every}
    for r in every:
        r["root"] = r["parent"] not in names_set
    return every


def _scope_session(scope: str) -> str:
    """The session a run slot belongs to: ``<session>@<run>`` -> session."""
    return str(scope or "").split("@", 1)[0]


def root_session(sessions: List[dict]) -> Optional[dict]:
    """The fleet's root: the first session whose parent is not in the fleet
    (a launch spawns the root first, so it is also the first one)."""
    return next((s for s in sessions if s.get("root")), None)


def main_slot(session: Optional[dict]) -> Optional[Dict[str, str]]:
    """The session's own main run ({cwd, scope}): its live run whose scope
    is neither a nested call (``~``) nor a side run (``+``)."""
    if not session or not session.get("cwd"):
        return None
    for r in session.get("runs") or []:
        scope = str(r.get("scope") or "")
        if scope and "~" not in scope and "+" not in scope:
            return {"cwd": session["cwd"], "scope": scope}
    return None


def _action_state(action: dict, run: Optional[dict], workers: Optional[dict] = None) -> dict:
    """Whether ``action`` can be pressed against the root run ``run``
    (``runtime.status`` payload, tick off) and what it would answer.
    ``workers`` (:func:`workers_status`) decides the delegation actions
    ``cap`` and ``attach`` (claunch-q2f9b)."""
    verb, target = fleet.action_verb(action.get("run") or "")
    out = {"id": action.get("id"), "label": action.get("label") or action.get("id"),
           "help": action.get("help") or "", "run": action.get("run"),
           "verb": verb, "target": target, "available": False, "why": "", "node": ""}
    if not run or run.get("status") in (None, "idle"):
        out["why"] = "루트 세션의 런이 없다"
        return out
    if run.get("status") != "running":
        out["why"] = f"루트 런이 {run.get('status')} 상태다"
        return out
    if verb == "report":
        task = next((t for t in run.get("tasks") or [] if t.get("label") == target), None)
        if task is None:
            out["why"] = f"지금 {target} 작업이 열려 있지 않다"
        else:
            out.update(available=True, node=task.get("instance") or target)
    elif verb == "input":
        # claunch-rlta1: a person writes this start input of the root run
        # (runtime.set_input, caller user: the engine checks set_by and type).
        values = run.get("inputs") or {}
        if target not in values:
            out["why"] = f"루트 런에 {target} 입력이 없다"
        else:
            out.update(available=True, value=values.get(target))
    elif verb == "reap":
        # Per worker row (the ``workers`` status says which may go); the
        # action itself is there while the run is.
        out.update(available=True, group=target)
    elif verb == "cap":
        # claunch-q2f9b: a person sets the group's workers cap. Only a launch
        # with a live delegation for the group has a cap to set.
        d = next((x for x in (workers or {}).get("delegations") or []
                  if x.get("group") == target), None)
        if d is None:
            out["why"] = f"{target} 위임이 없다 — 먼저 「워커 위임 붙이기」로 위임을 붙인다"
        else:
            out.update(available=True, group=target, value=d.get("max"), delegation=d.get("id"))
    elif verb == "attach":
        # claunch-q2f9b: a person attaches a delegation to a launch that has
        # none (a launch from before claunch-rlta1).
        have = sorted({str(x.get("group")) for x in (workers or {}).get("delegations") or []})
        if target != fleet.ATTACH_ALL and target in have:
            out["why"] = f"{target} 위임이 이미 있다"
        elif target == fleet.ATTACH_ALL and have:
            out["why"] = f"위임이 이미 있다({', '.join(have)})"
        else:
            out.update(available=True, group=target)
    elif verb == "select":
        choice = next((c for c in run.get("choices") or []
                       if any(o.get("name") == target for o in c.get("options") or [])), None)
        if choice is None:
            out["why"] = f"지금 {target} 을 고를 수 있는 선택이 열려 있지 않다"
        elif "user" not in (choice.get("choosers") or [choice.get("chooser")]):
            out["why"] = "사람이 고를 수 있는 선택이 아니다"
        else:
            out.update(available=True, node=choice.get("instance") or "")
    else:
        out["why"] = "알 수 없는 동작"
    return out


def _names(scope: str) -> "re.Pattern[str]":
    """``scope`` as a whole token: ``sz-371.1`` is not found in ``sz-371.10``."""
    return re.compile(r"(?<![\w.-])" + re.escape(scope) + r"(?![\w-]|\.\w)")


def attach_threads(rows: List[dict], threads: List[dict], session: str) -> None:
    """Give each scope row the open threads of ``session`` whose title names
    the scope (``threads``: ``[{id, title, status, updated_at}]``), newest
    first. The scheduler titles the question it opens with the scope id
    (R2: th-613e9f 「sz-371.1 부분 결과 — 등록 두 곳을 누가 하나」)."""
    open_ = [t for t in threads if isinstance(t, dict) and t.get("status", "open") == "open"]
    open_.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)
    for row in rows:
        pat = _names(str(row["id"]))
        row["threads"] = [{"id": str(t.get("id") or ""), "title": str(t.get("title") or ""),
                           "session": session, "updated_at": str(t.get("updated_at") or "")}
                          for t in open_ if pat.search(str(t.get("title") or ""))]


def build(rec: dict, *, preset: Optional[dict], board: Callable[[str], object],
          lookup: Callable[[str], Optional[dict]],
          runs_of: Callable[[str, str], List[dict]],
          run_status: Callable[[str, str], Optional[dict]],
          public_for: Callable[[str], str],
          threads_of: Optional[Callable[[str], List[dict]]] = None,
          opener: planner_http.Opener = planner_http._open,
          heads: Optional[Callable[[dict, str], dict]] = None,
          progress_of: Optional[Callable[[dict], dict]] = None,
          children_of: Optional[Callable[[str], List[str]]] = None) -> dict:
    """The status payload of launch record ``rec``. ``preset`` is the parsed
    preset document (``None`` when it no longer exists). ``board(dir)`` makes
    a milestone board, ``lookup(name)`` answers a session's info,
    ``runs_of(cwd, session)`` its v2 run summaries, ``run_status(cwd,
    scope)`` a run's status payload, ``public_for(server)`` the public
    address configured for a planner server, ``threads_of(session)`` the
    session's open threads (the root's: the questions the scheduler put to
    the user, each titled with the scope it is about). ``heads(planner,
    mode)`` replaces :func:`claude_launcher.milestone.heads` (tests).

    ``human_steps`` lists the person's steps of the launch -- today the
    milestone's play check (:func:`human_steps`), the record the Fleet card
    and the MCP tools both read (claunch-f92qg).

    ``progress`` is the milestone's progress bar and the one thing holding
    it (:func:`progress`, claunch-t9sda); ``progress_of(planner)`` replaces
    :func:`claude_launcher.planner_http.milestone_progress` (tests).
    ``children_of(name)`` lists a session's children: with it the sessions
    the fleet made after the launch are drawn too (:func:`fleet_sessions`).

    ``timings`` is the seconds each stage took and ``total`` (claunch-hu9f6);
    a build of :data:`SLOW_BUILD_LOG_S` or more also writes them to the log."""
    tm = _Timings()
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fleet-status-gds6")
    try:
        out = _build(rec, tm, pool, preset=preset, board=board, lookup=lookup,
                     runs_of=runs_of, run_status=run_status, public_for=public_for,
                     threads_of=threads_of, opener=opener, heads=heads,
                     progress_of=progress_of, children_of=children_of)
    finally:
        # A prefetch still asking gds6 when the build is done (an error
        # above) finishes on its own and fills the cache; nobody waits on it.
        pool.shutdown(wait=False, cancel_futures=True)
    out["timings"] = timings = tm.done()
    if timings["total"] >= SLOW_BUILD_LOG_S:
        LOG.warning("slow fleet status build %s: %.1fs %s", rec.get("id"), timings["total"],
                    " ".join(f"{k}={v}" for k, v in timings.items() if k != "total"))
    return out


def _gds6_planner(planner: dict) -> bool:
    """The planner block names a gds6 server to ask (:func:`progress`'s test)."""
    return str(planner.get("kind") or "") == "gds6" and bool(planner.get("server"))


def _build(rec: dict, tm: _Timings, pool: ThreadPoolExecutor, *, preset, board, lookup,
           runs_of, run_status, public_for, threads_of, opener, heads, progress_of,
           children_of) -> dict:
    """:func:`build`'s body, each stage timed in ``tm``. The gds6 reads that
    need only the planner block -- the progress summary and the clerk's
    records -- start on ``pool`` as soon as the planner is read, so they wait
    on gds6 while the board is read (claunch-hu9f6: 3.4-3.7 s and 1.1 s of a
    7.5-8.6 s first build, measured one after the other). Each has its own
    per-key lock and cache in :mod:`claude_launcher.planner_http`; the reader
    that needs the answer takes it from the cache or waits on that lock. The
    board snapshot is read on this thread only."""
    decl = fleet.status_declaration(preset or {})
    out: Dict[str, object] = {
        "launch": {k: rec.get(k) for k in ("id", "at", "by", "preset", "spec", "mesh",
                                            "workspace", "board", "sessions", "ok", "inputs")},
        "preset_found": preset is not None, "status": decl["status"],
        "milestone": None, "planner": None, "sessions": [], "actions": [],
        "human_steps": [], "progress": None,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    with tm.stage("sessions"):
        sessions = fleet_sessions(rec, preset, lookup, runs_of, children_of)
    out["sessions"] = sessions
    kinds = {s["run"] for s in decl["status"]}
    planner: dict = {}
    rows: List[dict] = []
    st: dict = {}
    public = ""
    read_progress = progress_of or (lambda p: planner_http.milestone_progress(p, opener=opener))
    # claunch-9xahu: the root run is read once, before the state, so the
    # state's ``next`` is decided under the run's own concurrency input and
    # the actions below show the same run (no second read).
    with tm.stage("root_run"):
        root_run = read_root_run(sessions, run_status)
    conc = run_concurrency(root_run)
    if kinds & {"milestone", "planner", "workers"}:
        # A record from before claunch-dwwyx keeps the value under the run
        # input's name (``spec``); normalize_inputs moves it to ``epic``.
        given = fleet.normalize_inputs(preset or {}, {"inputs": dict(rec.get("inputs") or {})})
        spec = str(given["inputs"].get(fleet.planner_source(preset or {}) or "spec") or "")
        ms: Dict[str, object] = {"spec": spec, "error": "", "rows": [], "state": None}
        try:
            if not spec:
                raise milestone.MilestoneError("이 실행 기록에 명세 이름이 없다")
            # One snapshot for the whole status read (claunch-44l5z): every
            # reader below -- the epic, planner, scope rows, state, human
            # steps -- is read-only, and asking each its own copy of the same
            # issues was a board process per question.
            b = milestone._snapshot(board(str(rec.get("board") or "")))
            # One export answers all of them (claunch-nczcp): the scope rows
            # alone were 30 s of chunked ``show`` on a 255-scope milestone,
            # the export of its whole board 1.8 s. A board without one (a
            # board beads.remote hosts) is read as before.
            load = getattr(b, "load_board", None)
            with tm.stage("board_export"):
                if callable(load):
                    load()
            with tm.stage("planner_of"):
                epic = milestone.find_epic(b, spec)
                planner = milestone.planner_of(b, epic["id"])
            prefetch: Dict[str, Future] = {}
            if "milestone" in kinds and _gds6_planner(planner):
                prefetch["progress"] = pool.submit(read_progress, dict(planner))
                prefetch["clerk"] = pool.submit(milestone._read_clerk, dict(planner))
            if prefetch:
                read_progress = (lambda fut: lambda p: _settled(fut, "진행률 읽기 실패"))(
                    prefetch["progress"])
            with tm.stage("scope_rows"):
                rows = milestone.scope_rows(b, spec)
            with tm.stage("state"):
                st = milestone.state(
                    b, spec, prereq=milestone.PREREQ_NOT_READ,
                    concurrency=conc if conc is not None else milestone.DEFAULT_CONCURRENCY)
            ms.update(epic=epic["id"], rows=rows, state={k: st.get(k) for k in (
                "next", "scopes", "concurrency", "assignments", "check", "check_status")},
                integration_branch=planner.get("integration_branch") or "",
                base_branch=planner.get("base_branch") or "")
        except (milestone.MilestoneError, OSError) as exc:
            ms["error"] = str(exc)
        public = public_for(str(planner.get("server") or "")) if planner else ""
        rows[:] = scope_links(mark_landed(rows), planner, public)
        if "milestone" in kinds:
            out["milestone"] = ms
            if not ms["error"]:
                with tm.stage("human_steps"):
                    out["human_steps"] = human_steps(rec, b, spec, heads=heads)
                with tm.stage("progress"):
                    out["progress"] = progress(
                        planner, epic=str(ms.get("epic") or ""), state=st, rows=rows,
                        steps=out["human_steps"],
                        public=public,
                        read=read_progress)
    if "planner" in kinds:
        kind = str(planner.get("kind") or "")
        if not planner:
            out["planner"] = {"kind": "", "reachable": False, "error": "planner 블록을 읽지 못했다",
                              "runs": []}
        elif kind not in planner_http.KINDS:
            out["planner"] = {"kind": kind, "reachable": False,
                              "error": f"planner.kind {kind!r} 의 패널은 없다", "runs": []}
        else:
            with tm.stage("planner_panel"):
                out["planner"] = planner_http.gds6_panel(
                    planner, rows, public=public, opener=opener)
    # claunch-einu7 item 1: a run_failed line carries one link per failed
    # delivery run, read from the planner panel -- the last gds6 read of the
    # build, so the links are attached here.
    if out.get("progress") and isinstance(out["progress"].get("blocker"), dict):
        out["progress"]["blocker"] = _failed_runs_on(
            out["progress"]["blocker"], out.get("planner"),
            str(planner.get("workspace") or ""), public)
    root = root_session(sessions)
    if out["progress"] and out["progress"].get("blocker") and root:
        stack = [out["progress"]["blocker"]] + list(out["progress"]["blocker"].get("also") or [])
        for b_ in stack:
            if b_.get("turn") == "agent" and b_.get("stage") in ("landing", "confirm"):
                b_["who"] = root["session"]
    if rows and root and threads_of is not None:
        with tm.stage("threads"):
            try:
                threads = list(threads_of(root["session"]) or [])
            except Exception:  # noqa: BLE001 -- unreadable threads leave the rows without links
                threads = []
            attach_threads(rows, threads, root["session"])
    with tm.stage("actions"):
        out.update(actions_of(rec, decl, sessions, st=st, lookup=lookup,
                              run_status=run_status, run=root_run,
                              candidate=[r["id"] for r in rows if r.get("state") == "candidate"]))
    # claunch-9xahu: the state above was computed under the run's
    # concurrency input; the workers block shows that same value.
    if conc is not None and isinstance(out.get("workers"), dict):
        out["workers"]["concurrency"] = conc
    return out


#: ``actions_of`` was not handed the root run: it reads it itself.
_UNREAD = object()


def read_root_run(sessions: List[dict],
                  run_status: Callable[[str, str], Optional[dict]]) -> Optional[dict]:
    """The root session's main run (``runtime.status`` payload), or ``None``
    when there is none or it cannot be read -- an unreadable run is "no
    run", not a 500."""
    slot = main_slot(root_session(sessions))
    if not slot:
        return None
    try:
        return run_status(slot["cwd"], slot["scope"])
    except Exception:  # noqa: BLE001 -- an unreadable run is "no run", not a 500
        return None


def run_concurrency(run: Optional[dict]) -> Optional[int]:
    """The root run's :data:`CAPPED_INPUT` input while the run is running
    (the value the ``input concurrency`` action shows, :func:`_action_state`),
    else ``None``: the panel then computes the state under
    :data:`claude_launcher.milestone.DEFAULT_CONCURRENCY` as before."""
    if not run or run.get("status") != "running":
        return None
    v = (run.get("inputs") or {}).get(CAPPED_INPUT)
    if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
        return v
    return None


def concurrency_of(actions: List[dict], fallback=None):
    """The root run's concurrency input as the ``input concurrency`` action
    carries it (:func:`_action_state` ``value``), else ``fallback``. The one
    reading the panel and the cap press share."""
    for a in actions or []:
        if a.get("verb") == "input" and a.get("target") == CAPPED_INPUT \
                and isinstance(a.get("value"), int) and not isinstance(a.get("value"), bool):
            return a["value"]
    return fallback


def mark_landed(rows: List[dict]) -> List[dict]:
    """Rows whose scope issue is closed keep their clerk line but no longer
    wait (claunch-9xahu: 43 of 44 held clerk records on fl-7614f04462 were
    closed scopes). Display only: the scheduler's own reading
    (:func:`claude_launcher.milestone.state`) is not this."""
    out = []
    for r in rows:
        ck = r.get("clerk") or {}
        if r.get("status") == "closed" and ck.get("wait"):
            ck = {**ck, "wait": False, "landed": True, "stale_wait": False,
                  "text": "이미 착지됨 — " + str(ck.get("text") or ""), "unlock": ""}
            r = {**r, "clerk": ck}
        out.append(r)
    return out


def frame_link(public: str, ws: str, frame: str) -> str:
    """The gds6 frame screen of ``frame`` under the public address, or ``""``."""
    if not frame or not ws:
        return ""
    return planner_http.public_path(
        public, f"/w/{urllib.parse.quote(ws, safe='')}/plane/#/frames/"
        f"{urllib.parse.quote(frame, safe='')}")


def scope_links(rows: List[dict], planner: dict, public: str) -> List[dict]:
    """Each scope row with its board issue link (``issue_link``) and its gds6
    frame link (``frame_link``, empty without a public address)."""
    ws = str((planner or {}).get("workspace") or "")
    return [{**r, "issue_link": f"#/beads/{urllib.parse.quote(str(r.get('id') or ''), safe='')}",
             "frame_link": frame_link(public, ws, str(r.get("frame") or ""))} for r in rows]


def actions_of(rec: dict, decl: dict, sessions: List[dict], *, st: dict,
               lookup: Callable[[str], Optional[dict]],
               run_status: Callable[[str, str], Optional[dict]],
               run: object = _UNREAD,
               candidate: Optional[List[str]] = None) -> dict:
    """``{root, root_run, actions[, workers]}`` of launch ``rec``: whether
    each declared action can be pressed now, read from the root session's
    main run and (a preset with a ``workers`` status) the launch's
    delegations against the milestone state ``st``. The one reading of
    "can be pressed" that :func:`build` shows and :func:`action_view`
    presses (claunch-3gvfu): two copies of it would let the button the
    screen offers and the press the server takes disagree.

    ``candidate`` names the scopes whose row says ``candidate``; the workers
    block uses it to say 「병합 대기」 rather than 「진행 중」 for a worker that
    handed its result in (claunch-einu7 item 2a). It decides no press: a
    merging worker is not idle either way, so it is never reapable."""
    out: dict = {}
    root = root_session(sessions)
    slot = main_slot(root)
    if run is _UNREAD:
        run = read_root_run(sessions, run_status)
    if any(r.get("run") == "workers" for r in decl["status"]):
        out["workers"] = workers_status(rec, st, lookup, others=[
            s for s in sessions if not s.get("root")], candidate=candidate)
    out["root"] = root["session"] if root else ""
    out["root_run"] = slot
    out["actions"] = [_action_state(a, run, out.get("workers")) for a in decl["actions"]]
    return out


#: The action verbs whose press reads the milestone state: ``reap`` ends only
#: a worker the state shows holding no open scope, and ``cap`` falls back to
#: the state's concurrency. The others are decided by the root run and the
#: delegation records alone.
STATE_VERBS = ("reap", "cap")


def action_view(rec: dict, *, preset: Optional[dict], aid: str,
                board: Callable[[str], object],
                lookup: Callable[[str], Optional[dict]],
                runs_of: Callable[[str, str], List[dict]],
                run_status: Callable[[str, str], Optional[dict]],
                **_ignored) -> dict:
    """What a press of action ``aid`` on launch ``rec`` needs, read now
    (claunch-3gvfu): the launch, its sessions and :func:`actions_of`. A
    press used to run the whole :func:`build` -- the scope rows, the human
    steps, the progress bar and the planner panel, 28 s for a 227-scope
    milestone, 20 s of it the scope rows -- and the page gave up on it at
    30 s. None of that decides a press. The milestone state (one board
    process) is read only for the verbs that look at it
    (:data:`STATE_VERBS`); an unreadable state reaps no worker
    (:func:`workers_status`). Every fact is read here, not taken from the
    status cache, so a write is never decided on a stale answer."""
    decl = fleet.status_declaration(preset or {})
    out: Dict[str, object] = {
        "launch": {k: rec.get(k) for k in ("id", "preset", "board", "sessions")},
        "preset_found": preset is not None,
    }
    sessions = _session_rows(list(rec.get("sessions") or []), lookup, runs_of)
    out["sessions"] = sessions
    st: dict = {}
    want = next((a for a in decl["actions"] if a.get("id") == aid), None)
    verb = fleet.action_verb((want or {}).get("run") or "")[0]
    kinds = {r["run"] for r in decl["status"]}
    if verb in STATE_VERBS and "workers" in kinds:
        given = fleet.normalize_inputs(preset or {}, {"inputs": dict(rec.get("inputs") or {})})
        spec = str(given["inputs"].get(fleet.planner_source(preset or {}) or "spec") or "")
        try:
            if spec:
                b = milestone._snapshot(board(str(rec.get("board") or "")))
                st = milestone.state(b, spec, prereq=milestone.PREREQ_NOT_READ)
        except (milestone.MilestoneError, OSError):
            st = {}
    out.update(actions_of(rec, decl, sessions, st=st, lookup=lookup, run_status=run_status))
    return out


# --------------------------------------------------------------------------- #
# the progress bar (claunch-t9sda)
# --------------------------------------------------------------------------- #

#: What the gds6 cells say when they could not be read: an unreachable server
#: and a refused token are different fixes, so they are different words.
GDS6_DOWN = {"unreachable": "gds6 응답 없음", "timeout": "gds6 응답 느림", "auth": "gds6 인증 거절",
             "refused": "gds6 응답 오류", "missing": "gds6 에 이 마일스톤 없음",
             "unset": "gds6 연결 없음"}
#: The play check's state words (the card's own, fleet-page.js STEP_STATE).
CHECK_WORD = {"awaiting": "확인 대기", "approved": "승인됨 · 병합 대기", "landed": "병합됨",
              "land-failed": "LAND FAILED", "closed-unapproved": "승인 기록 없음",
              "scopes-open": "범위 진행 중", "not-requested": "확인 요청 전",
              "unreadable": "읽지 못함"}


#: What each progress cell counts (claunch-qy01e, th-16de28 m-de3a1f0c: the
#: implementation and landing cells count different things, and the screen
#: did not say so). ``unit`` follows the count; ``title`` is the cell's
#: one-sentence tooltip.
CELL_UNIT = {"implementation": "전달 실행", "landing": "보드 범위"}
CELL_TITLE = {
    "design": "설계: gds6 기능 가운데 설계가 덮었거나 제외된 기능 / 전체 기능",
    "implementation": "구현: gds6 frame마다 생기는 전달 실행 가운데 끝난 것 / 전체 전달 실행",
    "landing": ("착지: 보드의 범위 이슈 가운데 닫힌 것 / 전체 범위 이슈. gds6 범위는 gds6 frame이 "
                "있는 범위, 직접 작업은 frame 없이 만든 scope:direct 범위, 그 밖은 둘 다 아닌 "
                "범위이고, 다른 milestone으로 이동한 범위는 수에 들지 않는다"),
    "confirm": "확인: 사람 확인의 두 단계(승인, 병합) 가운데 끝난 단계 / 2",
}


def _cell(key: str, label: str, done=None, total=None, *, state: str = "ok",
          note: str = "", link: str = "", sub: str = "") -> dict:
    return {"key": key, "label": label, "done": done, "total": total, "state": state,
            "note": note, "link": link, "sub": sub, "unit": CELL_UNIT.get(key, ""),
            "title": CELL_TITLE.get(key, "")}


def _landing_split(state: dict, rows: List[dict]) -> Optional[str]:
    """The landing cell's three kinds, ``C/T`` each (claunch-qy01e): gds6
    scopes (a ``frame.*`` frame from ``spec:<name>:frame.*``), direct work
    (``scope:direct``, no frame) and the rest (shown when there is any), so
    the three closed counts add up to the cell's own. ``None`` when the rows
    and the state do not describe the same scopes (no ``direct`` list, a
    row count that is not ``scopes``): the cell keeps its old line."""
    if not isinstance(state.get("direct"), list) or len(rows) != int(state.get("scopes") or 0):
        return None
    direct = set(state["direct"])
    split = {"gds6": [0, 0], "direct": [0, 0], "other": [0, 0]}
    for r in rows:
        kind = ("gds6" if str(r.get("frame") or "").startswith("frame.")
                else "direct" if r.get("id") in direct else "other")
        split[kind][1] += 1
        split[kind][0] += r.get("status") == "closed"
    parts = [f"gds6 범위 {split['gds6'][0]}/{split['gds6'][1]}",
             f"직접 작업 {split['direct'][0]}/{split['direct'][1]}"]
    if split["other"][1]:
        parts.append(f"그 밖 {split['other'][0]}/{split['other'][1]}")
    return " · ".join(parts)


def _gds6_cells(got: dict, ws: str, name: str, public: str) -> List[dict]:
    """The design and implementation cells from one milestone-progress row
    (gds6-8mndu CONTRACT v1). Design = (covered + excluded) / features;
    implementation = delivery runs done / all runs (the issue's rule, plan
    d1), with the rules implemented beside it as a sub line."""
    if got.get("state") == "timeout":
        # claunch-9xahu: slow is not down -- the server answered too late for
        # the read's limit, and says so with the limit it missed.
        limit = got.get("timeout")
        word = (f"gds6 응답 느림(시간 초과 {limit:g}s)" if isinstance(limit, (int, float))
                else GDS6_DOWN["timeout"])
        return [_cell(k, lbl, state="slow", note=word, sub=str(got.get("error") or ""))
                for k, lbl in (("design", "설계"), ("implementation", "구현"))]
    if got.get("state") != "ok" or not isinstance(got.get("row"), dict):
        word = GDS6_DOWN.get(str(got.get("state")), "gds6 응답 오류")
        return [_cell(k, lbl, state="down", note=word, sub=str(got.get("error") or ""))
                for k, lbl in (("design", "설계"), ("implementation", "구현"))]
    row = got["row"]
    link = planner_http.public_path(
        public, f"/w/{urllib.parse.quote(ws, safe='')}/plane/#/frames/saved?items=rules&milestone="
        f"{urllib.parse.quote(name, safe='')}")
    d = row.get("design") if isinstance(row.get("design"), dict) else {}
    counts = d.get("counts") if isinstance(d.get("counts"), dict) else None
    if counts is None:
        design = _cell("design", "설계", state="unknown", link=link,
                       note="기능 수 없음" + (f" (stages {got.get('stages')})"
                                            if got.get("stages") not in (None, "ok") else ""),
                       sub=f"범위 {int(d.get('scopes') or 0)}개")
    else:
        design = _cell("design", "설계",
                       int(counts.get("covered") or 0) + int(counts.get("excluded") or 0),
                       int(counts.get("features") or 0), link=link,
                       sub=f"남음 {int(counts.get('remaining') or 0)} · 제외 {int(counts.get('excluded') or 0)}")
    im = row.get("implementation") if isinstance(row.get("implementation"), dict) else {}
    runs = im.get("runs") if isinstance(im.get("runs"), dict) else {}
    total = sum(int(v or 0) for v in runs.values())
    status = im.get("status") if isinstance(im.get("status"), dict) else {}
    done_rules, rules = int(status.get('implemented') or 0), int(im.get('rules') or 0)
    # claunch-hu9f6 (the user, th-37579e m-c3377187): the rules in progress
    # are said apart, also when there are none; an answer without the field
    # keeps the old 「규칙 구현 I/R」.
    sub = (f"규칙 구현 {done_rules} · 진행 중 {int(status.get('in_progress') or 0)} / {rules}"
           if "in_progress" in status else f"규칙 구현 {done_rules}/{rules}")
    if im.get("off_master"):
        sub += f" · master 밖 {int(im['off_master'])}"
    if got.get("board_error"):
        sub += " · 원장 읽기 실패"
    impl = _cell("implementation", "구현", int(runs.get("done") or 0), total, link=link,
                 note="" if total else "전달 실행 없음", sub=sub)
    return [design, impl]


def _step_of(steps: List[dict]) -> Optional[dict]:
    return next((s for s in steps if s.get("kind") == milestone.KIND_CHECK), None)


def _confirm_cell(step: Optional[dict]) -> dict:
    """승인 then 병합: 2 steps of the play check (claunch-f92qg records)."""
    if step is None:
        return _cell("confirm", "확인", state="none", note="확인 chore 없음")
    if step.get("error"):
        return _cell("confirm", "확인", state="down", note="읽지 못함", sub=str(step["error"]))
    st = str(step.get("state") or "")
    done = 2 if st == "landed" else 1 if st in ("approved", "land-failed") else 0
    return _cell("confirm", "확인", done, 2, note=CHECK_WORD.get(st, st),
                 link=f"#fl-hstep-{step.get('check') or ''}",
                 state="error" if st in ("land-failed", "closed-unapproved") else "ok")


def _scope_refs(rows: List[dict]) -> List[dict]:
    """``[{id, link, frame_link}]`` of the scopes a blocker names: the board
    issue and the gds6 frame of each (claunch-9xahu)."""
    return [{"id": r["id"],
             "link": r.get("issue_link") or f"#/beads/{urllib.parse.quote(str(r['id']), safe='')}",
             "frame_link": r.get("frame_link") or ""} for r in rows]


def _failed_run_refs(runs: Optional[List[dict]], ws: str, public: str) -> List[dict]:
    """``[{id, link, frame_link}]`` of the delivery runs that failed
    (claunch-einu7 item 1): the run's scope as the id, the run's delivery
    screen as the link and its frame screen as ``frame_link``. A failed run
    is :func:`planner_http.judge`'s refusing, final verdict (phase
    ``failed`` or status ``stopped``), the same reading the ``run_failed``
    blocker counts from the other side."""
    out: List[dict] = []
    for r in runs or []:
        if not isinstance(r, dict):
            continue
        if planner_http.judge(r)[0] != planner_http.EXIT["refused"]:
            continue
        frame = str(r.get("frame") or "")
        out.append({"id": str(r.get("scope") or ""),
                    "link": str(r.get("link") or "") or frame_link(public, ws, frame),
                    "frame_link": frame_link(public, ws, frame)})
    return out


def _failed_runs_on(blocker: Optional[dict], panel: Optional[dict], ws: str,
                    public: str) -> Optional[dict]:
    """A ``run_failed`` blocker with one ``{id, link, frame_link}`` per failed
    delivery run of ``panel`` (claunch-einu7 item 1). The panel is read after
    the progress bar (its stage is the last gds6 read of a build), so the
    links are attached here instead of inside :func:`_blocker`; ``count`` is
    then the list's length, taken from the same read as the links so the line
    and the links cannot disagree."""
    if not isinstance(blocker, dict) or blocker.get("code") != "run_failed":
        return blocker
    failed = _failed_run_refs((panel or {}).get("runs"), ws, public)
    blocker["scopes"] = failed
    if failed:
        blocker["count"] = len(failed)
    return blocker


def _blocker(got: dict, ws: str, public: str, rows: List[dict], step: Optional[dict],
             state: dict) -> Optional[dict]:
    """The one thing holding the milestone, front first: gds6's own blocker
    (design and delivery), then the scopes (a decision, a failure, a hold, a
    result the scheduler has to merge), then the play check. ``turn`` is
    ``human`` or ``agent``; ``who`` names the agent when known (the caller
    fills the scheduler's session).

    claunch-einu7: a gds6 blocker no longer hides the scope blocker behind
    it. The gds6 one is still ``blocker`` itself (its fields are unchanged);
    the scope one stands beside it as ``also``, so a ``run_failed`` line with
    a ``landing_wait`` behind it says both. A ``run_failed`` blocker also
    carries ``scopes``: one ``{id, link, frame_link}`` per failed delivery
    run of the panel's own read, so a person goes to the run from the line.
    """
    row = got.get("row") if got.get("state") == "ok" else None
    gb = row.get("blocker") if isinstance(row, dict) else None
    front: Optional[dict] = None
    if isinstance(gb, dict) and gb.get("code"):
        code = str(gb["code"])
        stage = "design" if code in ("no_scopes", "all_excluded", "unassigned_rules") \
            else "implementation"
        front = {"stage": stage, "code": code, "turn": str(gb.get("turn") or "human"),
                 "who": "사람" if gb.get("turn") != "agent" else "에이전트",
                 "message": str(gb.get("message") or gb["code"]),
                 "count": int(gb.get("count") or 0),
                 "link": planner_http.public_path(public, str(gb.get("path") or ""))}

    def scopes(pred) -> List[dict]:
        return [r for r in rows if pred(r)]
    behind: Optional[dict] = None
    for code, pred, turn, word in (
            ("scope_decision", lambda r: r.get("state") == "decision", "human", "결정 대기"),
            ("scope_failed", lambda r: r.get("state") == "failed", "human", "범위 실패 — 다시 시작"),
            ("scope_held", lambda r: r.get("held") and r.get("state") != "merged", "human", "보류"),
            ("landing_wait", lambda r: r.get("state") == "candidate", "agent",
             "착지 대기 — 스케줄러가 범위 결과를 병합한다")):
        hit = scopes(pred)
        if hit:
            first = hit[0]
            behind = {"stage": "landing", "code": code, "turn": turn,
                      "who": "사람" if turn == "human" else "에이전트",
                      "message": f"{word}: {', '.join(r['id'] for r in hit)}",
                      "count": len(hit), "scopes": _scope_refs(hit),
                      "link": str(first.get("decision_url") or "") if code == "scope_decision" else ""}
            break
    if front is not None:
        return {**front, "also": [behind]} if behind is not None else front
    if behind is not None:
        return behind
    # The clerk's records (claunch-bf53p): a scope waiting on them is a wait
    # with a named unlocker, so it is its own blocker rather than a silent
    # ready scope. A wait left open a day, or a clerk that is stopped or
    # absent, is the person's to clear; otherwise the clerk's next record
    # clears it.
    waiting = [r for r in rows if (r.get("clerk") or {}).get("wait")]
    if waiting:
        stale = any((r.get("clerk") or {}).get("stale_wait") for r in waiting)
        # A clerk that is stopped or gone cannot record again on its own: the
        # wait is the person's to clear even before it has been a day.
        down = any(str((r.get("clerk") or {}).get("clerk_state") or "") in ("stopped", "absent")
                   for r in waiting)
        # A clerk whose live state could not be read is not "gone": the row
        # (and its generation) is there, only the live read failed. It is
        # still the person's to look at, but the word must say what happened.
        unread = any(str((r.get("clerk") or {}).get("clerk_state") or "") == "unknown"
                     for r in waiting)
        # Why each waits (claunch-rlta1, D2): a frame the server lists as
        # blocked, or one stopped in the design stage, is not the clerk's to
        # clear -- the wait is the person's whatever the clerk's state.
        reasons: Dict[str, int] = {}
        for r in waiting:
            why = str((r.get("clerk") or {}).get("reason") or milestone.CLERK_REASON_UNKNOWN)
            reasons[why] = reasons.get(why, 0) + 1
        not_clerks = {milestone.CLERK_REASON_SERVER, milestone.CLERK_REASON_DESIGN}
        persons = bool(set(reasons) & not_clerks)
        turn = "human" if (stale or down or unread or persons) else "agent"
        word = ("서기 확인 대기" if set(reasons) - not_clerks
                else "확인 기록 대기 — 서기가 기록할 차례가 아니다")
        if stale:
            word += " — 하루 넘게 재확인 없음"
        elif unread:
            word += " — 서기 상태를 읽지 못했다(사람이 확인)"
        elif down:
            word += " — 서기가 멈춰 있거나 세대가 없다"
        why_line = ", ".join(f"{milestone.CLERK_REASON_WORDS.get(k, k)} {reasons[k]}"
                             for k in milestone.CLERK_REASONS if reasons.get(k))
        errors = sorted({str((r.get("clerk") or {}).get("server_error") or "")
                         for r in waiting} - {""})
        message = f"{word}: " + ", ".join(
            f"{r['id']}({(r.get('clerk') or {}).get('kind') or '?'})" for r in waiting)
        if why_line:
            message += f" · 사유: {why_line}"
        if errors:
            message += f" · 서버: {errors[0]}"
        return {"stage": "landing", "code": "clerk_wait", "turn": turn,
                "who": "사람" if turn == "human" else "에이전트",
                "message": message, "reasons": reasons,
                "count": len(waiting), "link": "", "scopes": _scope_refs(waiting)}
    unchecked = [r for r in rows if (r.get("clerk") or {}).get("unchecked")]
    if unchecked:
        return {"stage": "landing", "code": "clerk_unchecked", "turn": "human",
                "who": "사람",
                "message": "서기 확인 없이 배정됨(GDS6 UNREACHABLE): "
                           + ", ".join(r["id"] for r in unchecked),
                "count": len(unchecked), "link": "", "scopes": _scope_refs(unchecked)}
    if step is None or step.get("error"):
        return None
    st = str(step.get("state") or "")
    link = f"#fl-hstep-{step.get('check') or ''}"
    table = {
        "awaiting": ("confirm_wait", "human", "확인 대기 — 「한 판 확인」을 승인하거나 문제를 남긴다"),
        "closed-unapproved": ("confirm_wait", "human", "확인 chore 가 승인 없이 닫혔다 — 승인이 필요하다"),
        "land-failed": ("land_failed", "human", "LAND FAILED — 병합이 실패했다"),
        "approved": ("land_wait", "agent", "승인됨 — 스케줄러의 병합을 기다린다"),
        "not-requested": ("confirm_request", "agent", "확인 요청 대기 — 스케줄러가 확인을 요청한다"),
    }
    if st not in table or (st == "not-requested" and state.get("next") != "confirm"):
        return None
    code, turn, msg = table[st]
    return {"stage": "confirm", "code": code, "turn": turn,
            "who": "사람" if turn == "human" else "에이전트", "message": msg, "count": 1,
            "link": link}


def progress(planner: dict, *, epic: str, state: dict, rows: List[dict], steps: List[dict],
             public: str, read: Callable[[dict], dict]) -> dict:
    """The milestone's progress bar: four cells (설계 · 구현 · 착지 · 확인),
    each with its count and the screen it comes from, and the one thing
    holding it. The design and implementation cells are gds6's
    (:func:`planner_http.milestone_progress`); when gds6 does not answer
    they say so and the board's two cells are drawn regardless."""
    ws, name = str(planner.get("workspace") or ""), str(planner.get("milestone") or "")
    if str(planner.get("kind") or "") != "gds6" or not planner.get("server"):
        got = {"state": "unset", "error": "planner 가 gds6 이 아니거나 server 가 없다"}
    else:
        got = read(planner)
    closed = len(state.get("closed") or [])
    total = int(state.get("scopes") or 0)
    split = _landing_split(state, rows)
    active = f"진행 {len(state.get('active') or [])}" if state.get("active") else ""
    # Moved away (LABEL_MOVED, claunch-zgrbz) is outside the count; the words
    # say so (s1433, claunch-qy01e PLAN approval).
    moved = (f"다른 milestone으로 이동 {len(state['moved'])}(제외)"
             if isinstance(state.get("moved"), list) and state["moved"] else "")
    head = [split] if split else []
    landing = _cell("landing", "착지", closed, total,
                    link=f"#/beads/{urllib.parse.quote(epic, safe='')}" if epic else "",
                    note="" if total else "범위 없음",
                    sub=" · ".join(x for x in (*head, active, moved, f"에픽 {epic}") if x)
                    if split is not None else
                    f"에픽 {epic}" + (f" · {active}" if active else ""))
    step = _step_of(steps)
    cells = _gds6_cells(got, ws, name, public) + [landing, _confirm_cell(step)]
    blocker = None if step is not None and step.get("state") == "landed" else \
        _blocker(got, ws, public, rows, step, state)
    return {"milestone": name, "gds6": {k: got.get(k) for k in (
                "state", "error", "computed_at", "cached", "timeout")},
            "cells": cells, "blocker": blocker}


def human_steps(rec: dict, b, spec: str, *, heads=None) -> List[dict]:
    """The human steps of launch ``rec`` on board ``b``: the play check of
    milestone ``spec`` (:func:`claude_launcher.milestone.check_request`), as
    one record with the launch id. A board that cannot be read gives one row
    with ``error`` (the card says so; nothing is shown as approvable)."""
    try:
        step = milestone.check_request(b, spec, read_heads=heads)
    except (milestone.MilestoneError, OSError) as exc:
        return [{"kind": milestone.KIND_CHECK, "launch": rec.get("id"), "spec": spec,
                 "error": str(exc), "state": "unreadable"}]
    return [] if step is None else [{**step, "launch": rec.get("id"), "error": ""}]


#: The approver/reporter a dashboard press is recorded as. The server names
#: it; a request body cannot.
DASHBOARD_PERSON = "user (dashboard login)"


def card_text(step: dict) -> str:
    """The thread message an approval card is posted as (markdown): the
    request record and where a person approves. It carries no button -- the
    press is the Fleet card's, behind the dashboard login."""
    sc = step.get("scopes") or {}
    b = step.get("build") or {}
    lines = [
        f"**「한 판 확인」 승인 요청** — 마일스톤 {step.get('milestone') or step.get('spec')} "
        f"(에픽 {step.get('epic')}, 확인 chore {step.get('check')})",
        "",
        f"- 통합 브랜치: `{step.get('integration_branch')}` @ `{step.get('integration_head')}`",
        f"- master: `{step.get('base_branch')}` @ `{step.get('master_head')}`",
        f"- 범위: 닫힘 {len(sc.get('closed') or [])}/{sc.get('total', 0)}"
        + (f", 분할 {', '.join(sc['split'])}" if sc.get("split") else ""),
        f"- 빌드: {b.get('line') or '-'}" + ("" if b.get("state") == "passed"
                                              else " — **빌드 결과 없음**"),
        f"- 반영 방식: {step.get('landing_mode')} — {step.get('effect')}",
    ]
    if step.get("items"):
        lines += ["", "확인 항목:"] + [f"- {it}" for it in step["items"]]
    ck = step.get("clerk") or {}
    if ck.get("scopes"):
        lines += ["", "서기 확인 기록:"]
        lines += [f"- {row['frame']}: {row['text']}" for row in ck["scopes"]]
    elif ck and str(ck.get("state") or "") != "ok":
        lines += ["", f"서기 확인 기록을 읽지 못했다({ck.get('state') or 'unknown'}) — "
                      "기록 없이 승인하게 된다."]
    lines += ["", f"{milestone.APPROVE_WHERE}: 실행 기록 `{step.get('launch')}` 의 현황 "
                  "(#/fleet 현황 탭 또는 스케줄러 세션의 Fleet 창). 승인은 위 두 HEAD 에 묶인다."]
    return "\n".join(lines)


def person_refusal(request) -> Optional[str]:
    """Why ``request`` may not approve or report a human step, or None.
    Only the dashboard's login cookie is a person: the bearer token is what
    every session, MCP server and shell holds, and a request that declares
    an agent or a cflow actor is refused even with the cookie."""
    from . import actors
    declared = actors.from_request(request).get("kind")
    if declared in (actors.AGENT, actors.CFLOW):
        return f"a human step is a person's; a {declared} caller may not press it — " \
               + milestone.APPROVE_WHERE
    try:
        via = request.get(actors.AUTH_VIA_KEY)
    except Exception:  # noqa: BLE001 -- a test double without a mapping
        via = None
    if via != actors.AUTH_COOKIE:
        return "a token-authenticated request (a shell, an MCP server or an agent session) " \
               "cannot approve — " + milestone.APPROVE_WHERE
    return None


def members(records: List[dict], *, preset_of: Callable[[dict], Optional[dict]],
            lookup: Callable[[str], Optional[dict]]) -> Dict[str, dict]:
    """Which milestone fleet each session belongs to (claunch-zjbjs): the
    session's Fleet pane is offered only to a session a launch named, and it
    draws that launch. ``records`` newest first (:func:`fleet_launches.
    list_records`); a session in two launches answers the newer. Only a
    launch whose preset declares the ``milestone`` status counts. The role
    is ``scheduler`` for the launch's root (its parent is outside the
    launch, as :func:`root_session` reads it) and ``worker`` for the rest."""
    out: Dict[str, dict] = {}
    kinds_of: Dict[str, bool] = {}
    for rec in records:
        names = [str(n) for n in rec.get("sessions") or [] if n]
        if not names or all(n in out for n in names):
            continue
        pname = str(rec.get("preset") or "")
        if pname not in kinds_of:
            decl = fleet.status_declaration(preset_of(rec) or {})
            kinds_of[pname] = any(s.get("run") == "milestone" for s in decl["status"])
        if not kinds_of[pname]:
            continue
        names_set = set(names)
        parents = {n: str((lookup(n) or {}).get("parent") or "") for n in names}
        # A session gone from the registry has no parent and reads as outside
        # the launch; the launch order breaks the tie (the root is spawned
        # first), so a record with no registry left answers its first name.
        root = next((n for n in names if parents[n] not in names_set), names[0])
        for n in names:
            if n in out:
                continue
            out[n] = {"launch": str(rec.get("id") or ""), "preset": pname,
                      "role": "scheduler" if n == root else "worker",
                      "root": root, "at": rec.get("at")}
    return out


#: The run input a delegation's cap bounds (claunch-rlta1, D1 th-cfea91
#: m-5cbb8540): a concurrency set above the workers cap asks the person to
#: raise the cap with it -- workers beyond the cap would be cards.
CAPPED_INPUT = "concurrency"

#: A worker class of the panel's own (claunch-einu7 item 2a): every scope it
#: holds is a candidate -- the result is in and the scheduler has to merge it,
#: so the worker is not running. :func:`claude_launcher.milestone.workers`
#: knows only idle / active / parked (the dispatch's classes); this one is
#: what the screen says, and it decides no press.
WORKER_MERGING = "merging"


def workers_status(rec: dict, st: dict, lookup: Callable[[str], Optional[dict]],
                   others: Optional[List[dict]] = None,
                   candidate: Optional[List[str]] = None) -> dict:
    """The ``workers`` status of launch ``rec`` (claunch-rlta1): every worker
    its delegations made that is still a session, classed by
    :func:`claude_launcher.milestone.workers` (idle / active / parked) against
    the milestone state ``st``, and whether a person may end it now
    (``reapable``: idle -- assignee of no open scope). ``delegations`` carries
    each row's cap and live count; ``room`` the members still allowed with no
    card. A state that could not be read makes no worker reapable.

    ``others`` are the fleet's other non-root sessions (:func:`fleet_sessions`
    rows): one that no delegation made is a worker all the same (the launch's
    own workers, one the scheduler made on a card -- claunch-9xahu) and gets a
    row with ``delegated: False``. It is not reaped from here.

    ``candidate`` names the scopes whose scope row says ``candidate`` (the
    worker's ``SCOPE REPORT`` is in and the scheduler has a result to try).
    A worker holding one of them is not "running" -- it handed the result in
    and waits for the merge -- so its ``class`` is ``merging`` and the panel's
    chip says 「병합 대기」 (claunch-einu7 item 2a). A worker holding both a
    candidate and a running scope stays ``active``: it is working on one."""
    from . import spawn_delegation
    every = spawn_delegation.of_launch(str(rec.get("id") or ""))
    dels = [d for d in every if not d.get("revoked")]
    sessions: List[dict] = []
    summary: List[dict] = []
    for d in dels:
        live = 0
        for name in d.get("created") or []:
            info = lookup(name) or {}
            status = str(info.get("status") or "unknown")
            if status not in ("exited", "unknown"):
                live += 1
            sessions.append({"name": name, "status": status, "workflow": d.get("workflow"),
                             "group": d.get("group")})
        summary.append({"id": d.get("id"), "group": d.get("group"), "label": d.get("label"),
                        "holder": d.get("holder"), "max": int(d.get("max") or 0),
                        "live": live, "workflow": d.get("workflow")})
    made = {s["name"] for s in sessions}
    for o in others or []:
        name = str(o.get("session") or "")
        if not name or name in made:
            continue
        flow = next((str(r.get("workflow") or "") for r in o.get("runs") or []
                     if r.get("workflow")), "")
        sessions.append({"name": name, "status": str(o.get("status") or "unknown"),
                         "workflow": flow, "group": "", "delegated": False})
    got = milestone.workers(st or {}, sessions, summary)
    group_of = {s["name"]: s["group"] for s in sessions}
    undelegated = {s["name"] for s in sessions if s.get("delegated") is False}
    waiting = set((st or {}).get("decision") or []) | set((st or {}).get("held") or [])
    merging = set(candidate or ())
    rows = []
    for w in got["workers"]:
        row = {**w, "group": group_of.get(w["session"], ""), "reapable": False, "why": "",
               "delegated": w["session"] not in undelegated}
        # claunch-einu7 item 2a: a worker whose every held scope is a
        # candidate handed its result in and waits for the merge -- it is not
        # running. One holding any other scope is still working on that one.
        if row["class"] == milestone.WORKER_ACTIVE and w["scopes"] and \
                all(x in merging for x in w["scopes"]):
            row["class"] = WORKER_MERGING
        if not row["delegated"]:
            row["why"] = "위임으로 만든 워커가 아니어서 여기서 정리하지 않는다"
        elif not st:
            row["why"] = "범위 현황을 읽지 못해 정리할 수 있는지 판단하지 않는다"
        elif w["class"] == milestone.WORKER_IDLE:
            row["reapable"] = True
        elif row["class"] == WORKER_MERGING:
            row["why"] = "범위를 쥐고 있다: " + ", ".join(
                f"{x}({'결정 대기·hold' if x in waiting else '병합 대기'})" for x in w["scopes"])
        else:
            row["why"] = "범위를 쥐고 있다: " + ", ".join(
                f"{x}({'결정 대기·hold' if x in waiting else '진행 중'})" for x in w["scopes"])
        rows.append(row)
    # claunch-q2f9b: why there is no cap to show, and how far the live
    # workers stand over a cap a person lowered below them (none is ended:
    # only a new spawn goes to the card).
    if summary:
        why = ""
    elif every:
        why = "위임이 해지됐다(" + "; ".join(sorted({str(d.get("revoked")) for d in every})) + \
              ") — 새 워커는 모두 승인 카드"
    else:
        why = "이 launch 에는 위임이 없어 새 워커는 모두 승인 카드"
    return {"rows": rows, "delegations": summary, "room": got["room"],
            "max": sum(d["max"] for d in summary), "live": sum(d["live"] for d in summary),
            "over": sum(max(0, d["live"] - d["max"]) for d in summary), "why": why,
            "concurrency": (st or {}).get("concurrency")}


def cap_need(action: dict, value, out: dict) -> Optional[dict]:
    """``{max, wanted, ceiling, delegation}`` when pressing ``action`` with
    ``value`` would set :data:`CAPPED_INPUT` above the launch's workers cap;
    ``None`` otherwise. ``ceiling`` is the preset param's ``max`` (6 for the
    built-in milestone): the cap is never raised past it."""
    if action.get("verb") != "input" or action.get("target") != CAPPED_INPUT:
        return None
    dels = ((out.get("workers") or {}).get("delegations") or [])
    if not dels:
        return None
    try:
        wanted = int(value)
    except (TypeError, ValueError):
        return None
    d = dels[0]
    if wanted <= int(d.get("max") or 0):
        return None
    return {"max": int(d.get("max") or 0), "wanted": wanted, "delegation": d.get("id"),
            "group": d.get("group")}


def cap_ceiling(preset: Optional[dict], group: str) -> Optional[int]:
    """The preset param's ``max`` bounding lazy group ``group``'s cap."""
    for node in ((preset or {}).get("root") or {}).get("children") or []:
        if node.get("id") == group and isinstance(node.get("max"), str):
            spec = ((preset or {}).get("params") or {}).get(node["max"]) or {}
            return int(spec["max"]) if isinstance(spec.get("max"), int) else None
        if node.get("id") == group:
            return int(node.get("max") or 0) or None
    return None


def _member_pattern(row: dict) -> "re.Pattern[str]":
    """The session names a delegation row's members carry:
    ``<mesh>-<handle>`` with ``{n}`` any number (:func:`spawn_delegation.
    member_name`)."""
    template = row.get("handle") or (str(row.get("group") or "w") + "{n}")
    template = template.replace("{id}", str(row.get("group") or ""))
    base = f"{row['mesh']}-" if row.get("mesh") else ""
    body = re.escape(base + template).replace(re.escape("{n}"), r"[0-9]+")
    return re.compile("^" + body + "$")


def attach_plan(rec: dict, preset: Optional[dict], *, root: str, target: str,
                lookup: Callable[[str], Optional[dict]],
                tiers: Optional[Callable[[str], object]] = None) -> dict:
    """What attaching a delegation to launch ``rec`` would write
    (claunch-q2f9b): ``{holder, rows, error}``. Each row is the delegation
    a launch of the *current* preset would carry for one lazy group (its
    ``fleet.expand`` row, re-run on the launch body the record kept, plus
    the worktree template the launch would have given) and ``members``: the
    sessions of the record that the launch made for that group -- a name of
    the group's handle rule *and* a parent that is the launch's root -- with
    ``skipped`` naming the others and why. ``target`` is a lazy group or
    :data:`fleet.ATTACH_ALL`. A group that already holds a live delegation
    is left out. Writes nothing."""
    from . import spawn_delegation
    from .. import workspec
    out: dict = {"holder": root, "rows": [], "error": ""}
    if preset is None:
        out["error"] = f"프리셋 {rec.get('preset')!r} 을 읽지 못했다"
        return out
    if not root:
        out["error"] = "launch 의 루트 세션(스케줄러)을 찾지 못했다"
        return out
    body = dict(rec.get("launch") or {})
    if not body:
        out["error"] = "이 실행 기록에 launch 값이 없어 위임을 다시 만들 수 없다"
        return out
    try:
        got = fleet.expand(preset, {**body, "mesh_exists": True}, tiers=tiers)
    except fleet.FleetError as exc:
        out["error"] = f"지금 프리셋으로 이 launch 를 다시 펼치지 못했다: {exc}"
        return out
    live = {str(d.get("group")) for d in spawn_delegation.of_launch(str(rec.get("id") or ""))
            if not d.get("revoked")}
    spec = got["spec"]
    holder = f"{workspec.mesh_name(spec)}-{got['delegations'][0]['holder_handle']}" \
        if got["delegations"] else root
    if holder != root:
        out["error"] = (f"지금 프리셋이 정하는 루트({holder})가 이 launch 의 루트({root})와 "
                        "다르다")
        return out
    keeps = _keeps_board(spec, str(rec.get("board") or ""))
    names = [str(n) for n in rec.get("sessions") or [] if n and n != root]
    for d in got["delegations"]:
        group = str(d.get("group") or "")
        if target != fleet.ATTACH_ALL and group != target:
            continue
        if group in live:
            continue
        pat = _member_pattern(d)
        members, skipped = [], []
        for name in names:
            if not pat.match(name):
                continue
            info = lookup(name)
            if info is None:
                skipped.append({"session": name, "why": "세션 기록이 없어 부모를 확인하지 못했다"})
            elif str(info.get("parent") or "") != root:
                skipped.append({"session": name,
                                "why": f"부모가 루트({root})가 아니다({info.get('parent') or '없음'})"})
            else:
                members.append(name)
        # The same row the launch path records (fleet_api.delegate).
        out["rows"].append({**d, "worktree": spawn_delegation.worktree_template(spec["name"], keeps),
                            "members": members, "skipped": skipped})
    if not out["rows"]:
        out["error"] = ("붙일 위임이 없다 — 지금 프리셋에 spawn: lazy 그룹이 없거나 "
                        "모든 그룹에 이미 위임이 있다")
    return out


def _keeps_board(spec: dict, board: str) -> bool:
    from .. import workspec_import
    try:
        return bool(workspec_import.worktree_keeps_board(spec, board))
    except Exception:  # noqa: BLE001 -- unknown: no automatic worktree (the safe side)
        return False


def apply_attach(rec: dict, plan: dict, *, by: str, by_actor: Optional[dict] = None) -> List[dict]:
    """Write ``plan`` (:func:`attach_plan`): one delegation per row held by
    the plan's holder, its members enrolled as ``created``."""
    from . import spawn_delegation
    made = []
    for row in plan["rows"]:
        group = {k: v for k, v in row.items() if k not in ("members", "skipped")}
        d = spawn_delegation.record(launch=str(rec.get("id") or ""), holder=plan["holder"],
                                    group=group, by=by, by_actor=by_actor)
        for name in row["members"]:
            d = spawn_delegation.add_created(d["id"], name) or d
        made.append(d)
    return made


def apply_action(action: dict, run_slot: Dict[str, str], *, by: str = "",
                 value=None) -> dict:
    """Press ``action`` (an entry of :func:`build`'s ``actions`` that is
    ``available``) on the root run ``run_slot`` ({cwd, scope}) as a person.
    ``value`` is an ``input`` action's new value."""
    from ..cflow2 import runtime as rt
    cwd, scope = run_slot["cwd"], run_slot["scope"]
    note = f"Fleet 현황 화면에서 사람이 눌렀다({action['id']})" + (f" — {by}" if by else "")
    if action["verb"] == "input":
        return rt.set_input(action["target"], value, caller=rt.CALLER_USER,
                            cwd=cwd, scope=scope)
    if action["verb"] == "report":
        return rt.report(action["node"], "ok", {"event": note}, note,
                         cwd=cwd, scope=scope, by=rt.CALLER_USER)
    return rt.select(action["node"] or None, action["target"], note,
                     caller=rt.CALLER_USER, cwd=cwd, scope=scope)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def _default_lookup(app) -> Callable[[str], Optional[dict]]:
    def lookup(name: str) -> Optional[dict]:
        manager = app.get("manager")
        if manager is None:
            return None
        try:
            s = manager.get(name)
        except Exception:  # noqa: BLE001 -- a session gone from the registry is unknown
            return None
        from ..cflow import state as cflow_state
        raw = getattr(s.sdef, "cwd", "") or ""
        return {"status": s.status(), "parent": getattr(s.sdef, "parent", None) or "",
                "cwd": cflow_state.resolve_cwd(raw) if raw else ""}
    return lookup


def _default_runs_of(cwd: str, session: str) -> List[dict]:
    from . import cflow2_web
    return [r for r in cflow2_web.list_runs([cwd]) if r.get("session") == session]


def _default_run_status(cwd: str, scope: str) -> Optional[dict]:
    from ..cflow2 import runtime as rt
    return rt.status(cwd=cwd, scope=scope, tick=False)


def _default_threads_of(app) -> Callable[[str], List[dict]]:
    def threads_of(session: str) -> List[dict]:
        store = app.get("threads")
        if store is None:
            from ..threads import store as thread_store
            from . import paths
            store = thread_store.ThreadStore(paths.threads_db())
        return list(store.list(session, closed=False).get("threads") or [])
    return threads_of


def _default_public_for(server: str) -> str:
    from .. import store
    table = store.daemon_config().get("fleet_planner_public") or {}
    if isinstance(table, dict):
        named = str(table.get(server) or table.get(server.rstrip("/")) or "")
        if named:
            return named
    # claunch-9xahu, the user's decision ①: a planner.server that is already
    # a public https address (not loopback, not private) is its own public
    # address; the table above, when it names one, wins.
    return planner_http.server_public(server)


def _default_children_of(app) -> Callable[[str], List[str]]:
    def children_of(name: str) -> List[str]:
        manager = app.get("manager")
        if manager is None:
            return []
        try:
            return list(manager.children(name))
        except Exception:  # noqa: BLE001 -- an unknown session has no children here
            return []
    return children_of


def _steps_of(rec: dict, preset: Optional[dict], d: dict):
    """``(steps, board, spec)`` of launch ``rec``: no planner HTTP, no run
    reads -- only the board and the git HEADs."""
    decl = fleet.status_declaration(preset or {})
    if "milestone" not in {s["run"] for s in decl["status"]}:
        return [], None, ""
    given = fleet.normalize_inputs(preset or {}, {"inputs": dict(rec.get("inputs") or {})})
    spec = str(given["inputs"].get(fleet.planner_source(preset or {}) or "spec") or "")
    if not spec:
        return [], None, ""
    b = d["board"](str(rec.get("board") or ""))
    return human_steps(rec, b, spec, heads=d.get("heads")), b, spec


#: How long a launch's status answer is reused by the next read
#: (claunch-wg1xf). Shorter than the Fleet card's poll, so one card still sees
#: a new answer each poll; several cards and tabs share one build. An older
#: answer is still the one a read gets at once, while a new build runs behind
#: it (claunch-nczcp): the answer carries ``cache: {age_s, refreshing}``.
STATUS_TTL = 10.0


def _aged(out: dict, at: float, refreshing: bool) -> dict:
    """``out`` with how old it is and whether a newer one is being built
    (claunch-nczcp). A copy: the kept answer is shared by every reader."""
    if not isinstance(out, dict):
        return out
    age = max(0.0, time.monotonic() - at)
    return {**out, "cache": {"age_s": round(age, 1), "refreshing": bool(refreshing)}}


def install(app, *, board: Callable[[str], object]) -> None:
    """``GET /api/fleet/launches/{lid}/status``, ``POST
    /api/fleet/launches/{lid}/actions/{aid}`` and the human steps
    (claunch-f92qg): ``GET /api/fleet/human-steps`` (every launch), ``GET
    .../launches/{lid}/human-steps[/{check}]``, and the two presses ``POST
    .../human-steps/{check}/approve`` (``{head, master, build_not_run_ok}``)
    and ``.../problem`` (``{text}``) -- a person's only
    (:func:`person_refusal`) -- and ``.../card`` (``{session}``), which posts
    the record into a session's thread for anyone (the MCP tool's write). Tests replace the readers
    with ``app["fleet_status_deps"]`` (keys of :func:`build`)."""
    from aiohttp import web
    from . import actors, fleet_launches

    def deps() -> dict:
        d = {"board": board, "lookup": _default_lookup(app), "runs_of": _default_runs_of,
             "run_status": _default_run_status, "public_for": _default_public_for,
             "threads_of": _default_threads_of(app), "children_of": _default_children_of(app)}
        d.update(app.get("fleet_status_deps") or {})
        return d

    def preset_of(rec: dict) -> Optional[dict]:
        try:
            return fleet.get_preset(str(rec.get("preset") or ""))[0]
        except fleet.FleetError:
            return None

    # lid -> the build in flight, and lid -> (monotonic time, the last answer)
    # (claunch-wg1xf). The Fleet card polls this status every ~15 s; a build
    # of a large milestone ran longer than that, and every poll started its
    # own, until 29 of them held the interactive pool's 32 workers and every
    # other request of the daemon waited in its queue.
    in_flight: Dict[str, "asyncio.Future"] = {}
    answers: Dict[str, Tuple[float, dict]] = {}

    async def payload(lid: str, *, fresh: bool = False):
        """The launch's status. ``fresh`` (an action's press) builds its own
        answer; a read takes an answer younger than :data:`STATUS_TTL`, or
        an older one at once while a build for ``lid`` runs behind it
        (claunch-nczcp: the first build of a large milestone was 30 s, and
        every later read past the TTL waited for its own), and waits for
        the build only when there is no answer yet. A failed build keeps
        the last answer."""
        rec = await asyncio.to_thread(fleet_launches.get, lid)
        if rec is None:
            return None, web.json_response({"error": f"no fleet launch {lid!r}"}, status=404)
        d = deps()
        if fresh:
            out = await asyncio.to_thread(build, rec, preset=preset_of(rec), **d)
            return out, None
        hit = answers.get(lid)
        if hit is not None and time.monotonic() - hit[0] < STATUS_TTL:
            return _aged(hit[1], hit[0], lid in in_flight), None
        fut = in_flight.get(lid)
        if fut is None:
            fut = asyncio.ensure_future(
                asyncio.to_thread(build, rec, preset=preset_of(rec), **d))
            in_flight[lid] = fut

            def settle(done, lid=lid):
                if in_flight.get(lid) is done:
                    in_flight.pop(lid, None)
                if not done.cancelled() and done.exception() is None:
                    answers[lid] = (time.monotonic(), done.result())

            fut.add_done_callback(settle)
        if hit is not None:
            return _aged(hit[1], hit[0], True), None
        # shield: a reader that goes away must not cancel the build the
        # other readers are waiting on.
        out = await asyncio.shield(fut)
        return _aged(out, time.monotonic(), False), None

    async def status(request):
        out, err = await payload(request.match_info["lid"])
        return err or web.json_response(out)

    async def act(request):
        actor = actors.from_request(request)
        if actor.get("kind") == actors.AGENT:
            return web.json_response(
                {"error": "a Fleet action is a person's; an agent session may not press it"},
                status=403)
        # claunch-3gvfu: the body first -- a press whose connection is gone
        # ends here, not after the reads below -- then only what the press
        # needs, read now (action_view), not the whole status build.
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            return web.json_response({"error": "the body is not JSON"}, status=400)
        body = body if isinstance(body, dict) else {}
        lid, aid = request.match_info["lid"], request.match_info["aid"]
        rec = await asyncio.to_thread(fleet_launches.get, lid)
        if rec is None:
            return web.json_response({"error": f"no fleet launch {lid!r}"}, status=404)
        out = await asyncio.to_thread(action_view, rec, preset=preset_of(rec), aid=aid, **deps())
        action = next((a for a in out["actions"] if a["id"] == aid), None)
        if action is None:
            return web.json_response({"error": f"the preset declares no action {aid!r}"},
                                     status=404)
        if not action["available"] or not out.get("root_run"):
            return web.json_response({"error": action["why"] or "not available now",
                                      "action": action}, status=409)
        who = str(actor.get("name") or "web")
        if action["verb"] == "reap":
            return await reap(request, out, action, body, actor)
        if action["verb"] in ("cap", "attach"):
            # claunch-q2f9b: both move how many sessions an agent may make
            # with no card -- a person's only (the dashboard's login cookie),
            # as the human steps are.
            why = person_refusal(request)
            if why:
                return web.json_response({"error": why, "action": action}, status=403)
            if action["verb"] == "cap":
                return await cap(request, out, action, body, who)
            return await attach(request, out, action, body, actor, who)
        slot = out["root_run"]
        need = None
        if action["verb"] == "input":
            if "value" not in body:
                return web.json_response({"error": "an input action needs {value}",
                                          "action": action}, status=400)
            need = cap_need(action, body["value"], out)
            if need is not None:
                rec = await asyncio.to_thread(fleet_launches.get, request.match_info["lid"])
                need["ceiling"] = cap_ceiling(preset_of(rec or {}), str(need.get("group") or ""))
                if need["ceiling"] is None:
                    # No declared max to bound the raise (s469's review of
                    # #2265): the cap is not raised at all, so the press is
                    # refused rather than lifting it without a limit.
                    return web.json_response(
                        {"error": f"{CAPPED_INPUT} {need['wanted']} 이 워커 상한 {need['max']} 을 "
                                  "넘는데, 프리셋이 상한의 최대값을 선언하지 않아 상한을 올리지 "
                                  "않는다", "cap": need, "action": action}, status=409)
                if need["wanted"] > need["ceiling"]:
                    return web.json_response(
                        {"error": f"{CAPPED_INPUT} {need['wanted']} 은 워커 상한의 최대값 "
                                  f"{need['ceiling']} 을 넘는다", "cap": need,
                         "action": action}, status=409)
                if body.get("cap") is not True:
                    # D1: the screen asks, then sends the same press with cap: true.
                    return web.json_response(
                        {"error": f"{CAPPED_INPUT} {need['wanted']} 이 워커 상한 {need['max']} 을 "
                                  "넘는다 — 상한도 함께 올릴지 확인이 필요하다",
                         "needs_cap": need, "action": action}, status=409)
        try:
            result = await asyncio.to_thread(apply_action, action, slot, by=who,
                                             value=body.get("value"))
        except Exception as exc:  # noqa: BLE001 -- the engine's refusal, said back
            return web.json_response({"error": str(exc), "action": action}, status=409)
        raised = None
        if need is not None:
            from . import spawn_delegation
            raised = await asyncio.to_thread(spawn_delegation.set_max, need["delegation"],
                                             need["wanted"], by=who)
        # the press changed the run: the next read builds anew
        answers.pop(request.match_info["lid"], None)
        nudged: list = []
        manager = app.get("manager")
        if manager is not None:
            from . import api as _api
            from ..cflow2 import runtime as rt
            if action["verb"] == "input":
                msg = _api.NUDGE_CFLOW2_INPUT_SET.format(
                    name=action["target"],
                    value=(result.get("inputs") or {}).get(action["target"], body.get("value")))
            elif action["verb"] == "report":
                msg = _api.NUDGE_CFLOW2_REPORTED
            else:
                msg = _api.NUDGE_CFLOW2_PICKED.format(
                    option=action["target"],
                    **rt.person_pick_words(result, action["target"]))
            try:
                nudged = await _api._nudge_sessions(manager, slot["cwd"], slot["scope"], msg)
            except Exception:  # noqa: BLE001 -- the move stands; a missed nudge is the timer's
                nudged = []
        # set_input answers the run's status payload itself; report/select
        # wrap it under ``status``.
        reply = {"ok": True, "action": action,
                 "status": result if action["verb"] == "input" else result.get("status"),
                 "nudge_scheduled_sessions": nudged}
        if raised is not None:
            reply["cap"] = {"delegation": raised.get("id"), "max": raised.get("max")}
        return web.json_response(reply)

    async def cap(request, out: dict, action: dict, body: dict, who: str):
        """A person sets a lazy group's workers cap (claunch-q2f9b): ``{value}``,
        1 up to the preset param's ``max``. A value under the concurrency is
        answered 409 ``needs_confirm`` until the press comes again with
        ``confirm: true``; a value under the live workers ends none of them
        (``over`` says by how many they stand over it -- only a new spawn goes
        to the card, :func:`spawn_delegation.match`)."""
        lid = request.match_info["lid"]
        group = str(action.get("target") or "")
        W = out.get("workers") or {}
        d = next((x for x in W.get("delegations") or [] if x.get("group") == group), None)
        if d is None:
            return web.json_response({"error": f"{group} 위임이 없다", "action": action},
                                     status=409)
        try:
            value = int(body.get("value"))
        except (TypeError, ValueError):
            return web.json_response({"error": "a cap action needs {value}: a whole number",
                                      "action": action}, status=400)
        rec = await asyncio.to_thread(fleet_launches.get, lid)
        ceiling = cap_ceiling(preset_of(rec or {}), group)
        if ceiling is None:
            return web.json_response(
                {"error": "프리셋이 워커 상한의 최대값을 선언하지 않아 상한을 바꾸지 않는다",
                 "action": action}, status=409)
        if not 1 <= value <= ceiling:
            return web.json_response(
                {"error": f"워커 상한은 1 이상 {ceiling} 이하다({value})", "ceiling": ceiling,
                 "action": action}, status=409)
        # The concurrency the run uses: its input (what the 「동시 진행」 action
        # shows and sets), else the one the milestone state recorded.
        concurrency = concurrency_of(out.get("actions") or [], W.get("concurrency"))
        if isinstance(concurrency, int) and value < concurrency and body.get("confirm") is not True:
            return web.json_response(
                {"error": f"워커 상한 {value} 이 동시 진행 {concurrency} 보다 낮다 — 확인이 필요하다",
                 "needs_confirm": {"kind": "below_concurrency", "value": value,
                                   "concurrency": concurrency, "max": d.get("max"),
                                   "live": d.get("live"), "ceiling": ceiling},
                 "action": action}, status=409)
        from . import spawn_delegation
        raised = await asyncio.to_thread(spawn_delegation.set_max, d["id"], value, by=who)
        answers.pop(lid, None)
        if raised is None:
            return web.json_response({"error": f"위임 {d['id']} 이 없어졌다", "action": action},
                                     status=409)
        live = int(d.get("live") or 0)
        return web.json_response({"ok": True, "action": action,
                                  "cap": {"delegation": raised.get("id"), "max": raised.get("max"),
                                          "live": live, "over": max(0, live - value)}})

    async def attach(request, out: dict, action: dict, body: dict, actor: dict, who: str):
        """A person attaches the current preset's delegations to a launch that
        has none (claunch-q2f9b). The first press writes nothing and answers
        409 ``needs_confirm`` with every row it would write (group, workflow,
        cap, the members it would enrol and the sessions it leaves out);
        the press with ``confirm: true`` writes them."""
        lid = request.match_info["lid"]
        rec = await asyncio.to_thread(fleet_launches.get, lid)
        if rec is None:
            return web.json_response({"error": f"no fleet launch {lid!r}"}, status=404)
        from .fleet_api import _tiers
        plan = await asyncio.to_thread(
            attach_plan, rec, preset_of(rec), root=str(out.get("root") or ""),
            target=str(action.get("target") or ""), lookup=deps()["lookup"], tiers=_tiers)
        if plan["error"]:
            return web.json_response({"error": plan["error"], "action": action}, status=409)
        if body.get("confirm") is not True:
            return web.json_response(
                {"error": "붙일 위임을 확인해야 한다",
                 "needs_confirm": {"kind": "attach", "holder": plan["holder"],
                                   "rows": plan["rows"]},
                 "action": action}, status=409)
        made = await asyncio.to_thread(apply_attach, rec, plan, by=who, by_actor=actor)
        answers.pop(lid, None)
        return web.json_response({"ok": True, "action": action, "holder": plan["holder"],
                                  "delegations": made})

    async def reap(request, out: dict, action: dict, body: dict, actor: dict):
        """A person ends one worker of the action's lazy group (claunch-rlta1):
        only a row the ``workers`` status marks ``reapable`` (assignee of no
        open scope), through the daemon's kill -- the wind-down of a session
        holding an active issue included."""
        name = str(body.get("session") or "")
        rows = (out.get("workers") or {}).get("rows") or []
        row = next((r for r in rows if r.get("session") == name), None)
        if row is None or row.get("group") != action.get("target"):
            return web.json_response(
                {"error": f"{name or '(session 없음)'} 은 이 launch 의 "
                          f"{action.get('target')} 워커가 아니다", "action": action}, status=409)
        if not row.get("reapable"):
            return web.json_response({"error": row.get("why") or "지금 정리할 수 없다",
                                      "action": action, "worker": row}, status=409)
        manager = app.get("manager")
        if manager is None:
            return web.json_response({"error": "no session manager"}, status=503)
        from . import api as _api
        session = manager.get(name)
        if await _api._winding_down(request, session, force=False, by=actor):
            answers.pop(request.match_info["lid"], None)
            return web.json_response({"ok": True, "action": action, "session": name,
                                      "winding_down": True})
        manager.kill(name, force=False, by=actor)
        answers.pop(request.match_info["lid"], None)
        return web.json_response({"ok": True, "action": action, "session": name,
                                  "killed": True})

    async def step_of(request):
        """The launch payload and its human step ``{check}`` (or an error)."""
        lid = request.match_info["lid"]
        rec = await asyncio.to_thread(fleet_launches.get, lid)
        if rec is None:
            return None, None, web.json_response({"error": f"no fleet launch {lid!r}"},
                                                 status=404)
        d = deps()
        steps, b, spec = await asyncio.to_thread(_steps_of, rec, preset_of(rec), d)
        check = request.match_info.get("check")
        if check is None:
            return rec, {"steps": steps, "board": b, "spec": spec}, None
        step = next((s for s in steps if s.get("check") == check), None)
        if step is None:
            return rec, None, web.json_response(
                {"error": f"launch {lid} has no human step on {check!r}"}, status=404)
        return rec, {"step": step, "board": b, "spec": spec}, None

    async def steps_list(request):
        _rec, got, err = await step_of(request)
        return err or web.json_response({"steps": got["steps"]})

    async def step_detail(request):
        _rec, got, err = await step_of(request)
        return err or web.json_response({"step": got["step"]})

    async def all_steps(_request):
        d = deps()

        def read() -> List[dict]:
            out: List[dict] = []
            for rec in fleet_launches.list_records(fleet_launches.MAX_LIST):
                out.extend(_steps_of(rec, preset_of(rec), d)[0])
            return out
        return web.json_response({"steps": await asyncio.to_thread(read)})

    async def wake_root(rec, text: str) -> list:
        """Type ``text`` into the scheduler (the launch's root run): the
        merge itself is the scheduler's ``land`` (claunch-f92qg d1)."""
        manager = app.get("manager")
        if manager is None:
            return []
        d = deps()
        try:
            out = await asyncio.to_thread(build, rec, preset=preset_of(rec), **d)
            slot = out.get("root_run")
            if not slot:
                return []
            from . import api as _api
            return await _api._nudge_sessions(manager, slot["cwd"], slot["scope"], text)
        except Exception:  # noqa: BLE001 -- the record stands; the scheduler's timer re-reads
            return []

    async def approve(request):
        why = person_refusal(request)
        if why:
            return web.json_response({"error": why}, status=403)
        rec, got, err = await step_of(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        head, master = str(body.get("head") or ""), str(body.get("master") or "")
        if not (head and master):
            return web.json_response({"error": "approve names the integration HEAD and the "
                                               "master HEAD the person checked"}, status=400)
        d = deps()
        try:
            res = await asyncio.to_thread(
                milestone.approve_check, got["board"], got["spec"], head=head, master=master,
                by=DASHBOARD_PERSON, build_not_run_ok=bool(body.get("build_not_run_ok")),
                read_heads=d.get("heads"))
        except milestone.StaleHeads as exc:
            return web.json_response({"error": str(exc), "stale": True,
                                      "current": exc.current}, status=409)
        except milestone.MilestoneError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        nudged: list = []
        if not res["again"]:
            nudged = await wake_root(rec, (
                f"[claunch fleet] 사람이 Fleet 창에서 「한 판 확인」({res['check']})을 승인했다 — "
                f"승인 {res['approval']}, 통합 HEAD {head[:12]}, master {master[:12]}. "
                f"land 를 다시 부른다(`claunch milestone land --spec {got['spec']} ...`)."))
        step = await asyncio.to_thread(milestone.check_request, got["board"], got["spec"],
                                       read_heads=d.get("heads"))
        return web.json_response({"ok": True, **res, "step": step,
                                  "nudge_scheduled_sessions": nudged})

    async def problem(request):
        why = person_refusal(request)
        if why:
            return web.json_response({"error": why}, status=403)
        rec, got, err = await step_of(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        d = deps()
        try:
            res = await asyncio.to_thread(
                milestone.report_problem, got["board"], got["spec"],
                text=str(body.get("text") or ""), by=DASHBOARD_PERSON,
                read_heads=d.get("heads"))
        except milestone.MilestoneError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        nudged = await wake_root(rec, (
            f"[claunch fleet] 사람이 Fleet 창에서 「한 판 확인」({res['check']})에 문제를 남겼다 — "
            f"후속 범위 {res['scope']} 를 만들었고 확인 chore 가 그것을 기다린다. "
            f"state 를 다시 읽고 그 범위를 배정한다."))
        return web.json_response({"ok": True, **res, "nudge_scheduled_sessions": nudged})

    async def post_card(request):
        """Post the approval card into a session's thread (the MCP tool's
        write): the record as a message, once per (step, HEADs). Any caller
        may post it; nothing about the check changes."""
        rec, got, err = await step_of(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        session = str(body.get("session") or actors.from_request(request).get("name") or "")
        store = app.get("threads")
        if not session or store is None:
            return web.json_response({"error": "posting a card needs a session and the "
                                               "daemon's thread store"}, status=400)
        step = got["step"]
        if step.get("state") not in ("awaiting", "closed-unapproved"):
            return web.json_response({"error": f"the step is {step.get('state')}: there is "
                                               "nothing for a person to approve now",
                                      "step": step}, status=409)
        ref = f"human-step:{step['id']}:{step.get('integration_head')}:{step.get('master_head')}"

        def post() -> dict:
            if store.by_ref(session, ref) is not None:
                return {"posted": False, "again": True}
            opened = store.open(session, session, f"「한 판 확인」 승인 요청 {step['check']}")
            tid = opened["thread"]["id"]
            store.post(session, tid, card_text(step), kind="system", ref=ref, system=True,
                       data={"human_step": step["id"], "launch": rec.get("id"),
                             "integration_head": step.get("integration_head"),
                             "master_head": step.get("master_head")})
            return {"posted": True, "thread": tid}
        try:
            out = await asyncio.to_thread(post)
        except Exception as exc:  # noqa: BLE001 -- the store's refusal, said back
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"ok": True, **out, "step": step,
                                  "note": milestone.APPROVE_WHERE})

    def spec_of(rec: dict, preset: Optional[dict]) -> str:
        """The milestone spec a launch record runs (as :func:`build` reads it)."""
        given = fleet.normalize_inputs(preset or {}, {"inputs": dict(rec.get("inputs") or {})})
        return str(given["inputs"].get(fleet.planner_source(preset or {}) or "spec") or "")

    async def milestone_wake(request):
        """``POST /api/milestone/wake`` ``{spec, text}`` (claunch-2ybw3.3):
        type ``text`` into the scheduler of milestone ``spec`` -- the root run
        of the newest Fleet launch of that spec, as the Fleet approval does
        (:func:`wake_root`). ``claunch milestone decision --clear`` and ``hold
        --release`` call it after they changed the board, so a scheduler whose
        wait is parked (no timer) looks again. Answers the sessions nudged;
        none (no launch, no live root run) is an answer, not an error."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        spec, text = str(body.get("spec") or ""), str(body.get("text") or "")
        if not spec or not text:
            return web.json_response({"error": "wake names the spec and the text"},
                                     status=400)
        d = deps()

        def find() -> Optional[Tuple[dict, Optional[Dict[str, str]]]]:
            for rec in fleet_launches.list_records(fleet_launches.MAX_LIST):
                if spec_of(rec, preset_of(rec)) != spec:
                    continue
                rows = _session_rows(list(rec.get("sessions") or []), d["lookup"],
                                     d["runs_of"])
                return rec, main_slot(root_session(rows))
            return None

        got = await asyncio.to_thread(find)
        if got is None:
            return web.json_response({"ok": True, "launch": None, "nudged": [],
                                      "why": f"no Fleet launch runs spec {spec!r}"})
        rec, slot = got
        if not slot:
            return web.json_response({"ok": True, "launch": rec.get("id"), "nudged": [],
                                      "why": "the launch's root session has no live run"})
        caller = str(actors.from_request(request).get("name") or "")
        if caller and caller == _scope_session(slot["scope"]):
            # the scheduler released it itself: it is awake and reads state next
            return web.json_response({"ok": True, "launch": rec.get("id"), "nudged": [],
                                      "self": True, "why": "the caller is the scheduler"})
        manager = app.get("manager")
        nudged: list = []
        if manager is not None:
            from . import api as _api
            try:
                nudged = await _api._nudge_sessions(manager, slot["cwd"], slot["scope"], text)
            except Exception:  # noqa: BLE001 -- the board write stands; the caller warns
                nudged = []
        return web.json_response({"ok": True, "launch": rec.get("id"), "nudged": nudged,
                                  "why": "" if nudged else "no session took the nudge"})

    async def member_map(_request):
        d = deps()

        def read() -> Dict[str, dict]:
            return members(fleet_launches.list_records(fleet_launches.MAX_LIST),
                           preset_of=preset_of, lookup=d["lookup"])
        return web.json_response({"members": await asyncio.to_thread(read)})

    app.router.add_get("/api/fleet/members", member_map)
    app.router.add_post("/api/milestone/wake", milestone_wake)
    app.router.add_get("/api/fleet/launches/{lid}/status", status)
    app.router.add_post("/api/fleet/launches/{lid}/actions/{aid}", act)
    app.router.add_get("/api/fleet/human-steps", all_steps)
    app.router.add_get("/api/fleet/launches/{lid}/human-steps", steps_list)
    app.router.add_get("/api/fleet/launches/{lid}/human-steps/{check}", step_detail)
    app.router.add_post("/api/fleet/launches/{lid}/human-steps/{check}/approve", approve)
    app.router.add_post("/api/fleet/launches/{lid}/human-steps/{check}/problem", problem)
    app.router.add_post("/api/fleet/launches/{lid}/human-steps/{check}/card", post_card)
