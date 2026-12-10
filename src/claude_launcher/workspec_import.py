"""Work spec executor: carries out :func:`workspec.plan`'s actions.

:mod:`claude_launcher.workspec` decides *what* an import does and has no side
effects. This module does it: board writes through ``claunch beads``, the mesh
and the sessions through the daemon API. Every write goes through a
:class:`Backend`, so the order and the idempotence are tested against a fake
one (``tests/test_workspec_import.py``) and the real one stays a thin shim.

A plan action is thin (keys and ids); the text an issue or a session receives
is composed here from the spec document, so the plan stays readable as a
dry run and the wording lives in one place.

Rerunning an import continues it. Every created thing has a fixed identity —
an issue its external ref ``spec:<name>:<key>``, the mesh its name, an agent
its session name (``<mesh>-<spec handle>``, which the session is created
under: a mesh handle is always the session name, claunch-exo1o) — and what already
exists is reused, not recreated.
Dependencies and decision comments are checked against the board before
they are written, so a rerun after a stop anywhere in the board phase writes
the missing ones once and duplicates none.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional

import yaml

from . import workspec

#: Result words of one executed action.
CREATED = "created"
EXISTS = "exists"
DONE = "done"
SKIPPED = "skipped"
#: An issue the spec adopted (``beads:``) rather than created: nothing on
#: the board was written for it here beyond the assignment that follows.
ADOPTED = "adopted"
#: A dependency edge the board has and this spec no longer lists. It is kept
#: (deps are only ever added) and reported.
KEPT = "kept"
#: A new open blocker for a scope someone is already working on: the edge is
#: not written; the issue gets a ``RECONCILE NEEDED`` comment the scheduler
#: acts on.
RECONCILE = "reconcile"
#: A new blocker for a closed scope: not written, reported only.
WARNED = "warned"
#: A ``blocked_by`` line a person left out of this import with
#: ``--drop-edge`` (claunch-8ue0a): not written, reported, and commented on
#: the spec's epic. The import never drops an edge on its own.
DROPPED = "dropped"

#: Body section headings the import writes and reads back on a rerun.
FINGERPRINT_HEADING = "## 명세 지문"
PLANNER_HEADING = "## 계획 도구 연결"
RECONCILE_MARK = "RECONCILE NEEDED"

#: Plan actions :meth:`Importer.run` writes together, in one
#: ``bd create --graph`` and one ``bd batch`` (claunch-g980s).
BULK_ACTIONS = frozenset({"issue", "dep"})


class SpecImportError(Exception):
    """An import stopped. Actions before it are kept (a rerun continues)."""


class SpecRefused(SpecImportError):
    """The rerun checks refused the spec before anything was written: the
    board already holds a different version of it. Rerunning the same spec
    refuses again — the spec (or the board) has to change."""


class SpecCancelled(SpecImportError):
    """The import was cancelled between two actions (``execute``'s
    ``cancelled``). The action that was running finished; what ran is kept and
    a rerun of the same spec continues from it."""


class Backend:
    """The writes an import performs. :class:`DaemonBackend` is the real one."""

    # board
    def find_issues(self, label: str) -> Dict[str, dict]:
        """external_ref -> issue (``id``, ``assignee``) for every issue with
        ``label``, closed ones included."""
        raise NotImplementedError

    def create_issue(self, *, title: str, type: str, priority: int,
                     labels: List[str], description: str,
                     external_ref: str, parent: Optional[str]) -> str:
        raise NotImplementedError

    def add_dep(self, issue: str, blocked_by: str) -> None:
        raise NotImplementedError

    def create_graph(self, nodes: List[dict],
                     edges: List[dict]) -> Dict[str, str]:
        """Create ``nodes`` and the ``blocks`` ``edges`` between them (and to
        issues already on the board) and return node key -> board id.

        A node is ``{"key", "title", "type", "priority", "labels",
        "description", "external_ref"}`` plus ``parent_key`` (a node of this
        call) or ``parent_id`` (an issue on the board). An edge is
        ``{"from_key"|"from_id", "to_key"|"to_id"}``: *from* waits on *to*.
        Nodes come parents-first.

        :class:`DaemonBackend` writes all of it with one ``bd create --graph``
        -- one transaction, so a failure leaves nothing behind. This default
        writes one at a time through :meth:`create_issue` and :meth:`add_dep`
        (what an import did before, claunch-g980s), so a stop part-way keeps
        what came before it."""
        ids: Dict[str, str] = {}

        def ref(edge: dict, side: str) -> str:
            return ids[edge[side + "_key"]] if edge.get(side + "_key") \
                else str(edge[side + "_id"])

        for n in nodes:
            parent = ids[n["parent_key"]] if n.get("parent_key") \
                else n.get("parent_id")
            ids[n["key"]] = self.create_issue(
                title=n["title"], type=n["type"], priority=n["priority"],
                labels=list(n["labels"]), description=n["description"],
                external_ref=n["external_ref"], parent=parent)
        for e in edges:
            self.add_dep(ref(e, "from"), ref(e, "to"))
        return ids

    def add_deps(self, pairs: List[tuple]) -> None:
        """Write ``(issue, blocked_by)`` edges between issues already on the
        board. :class:`DaemonBackend` writes them with one ``bd batch`` (one
        transaction); this default one :meth:`add_dep` at a time."""
        for issue, blocked_by in pairs:
            self.add_dep(issue, blocked_by)

    def comment(self, issue: str, text: str) -> None:
        raise NotImplementedError

    def blockers(self, issue: str) -> set:
        """Ids ``issue`` already depends on with a ``blocks`` edge."""
        raise NotImplementedError

    def comments(self, issue: str) -> List[str]:
        raise NotImplementedError

    def issue_body(self, issue: str) -> str:
        """The issue's description text, as the board holds it. Read only —
        an adopted issue's body is not the import's to write."""
        raise NotImplementedError

    def assignee(self, issue: str) -> str:
        """Who the board currently has on ``issue`` (``""`` for nobody)."""
        raise NotImplementedError

    def status(self, issue: str) -> str:
        """The board status of ``issue`` (``open``, ``in_progress``,
        ``closed`` ...). Read for an adopted blocker, which
        :meth:`find_issues` does not list."""
        raise NotImplementedError

    def assign(self, issue: str, session: str) -> None:
        raise NotImplementedError

    # mesh and sessions
    def get_mesh(self, mesh: str) -> Optional[dict]:
        """The mesh's ``members``/``member_links``/``roles`` view, or None."""
        raise NotImplementedError

    def create_mesh(self, mesh: str) -> None:
        raise NotImplementedError

    def get_roles(self, mesh: str) -> dict:
        """``{"custom": bool, "yaml": str}`` — the mesh's role document."""
        raise NotImplementedError

    def put_roles(self, mesh: str, doc: dict) -> None:
        raise NotImplementedError

    def join(self, mesh: str, session: str, handle: str, role: str) -> None:
        raise NotImplementedError

    def spawn(self, parent: Optional[str], body: dict) -> str:
        """Start a session (a top-level one when ``parent`` is None) and
        return its name."""
        raise NotImplementedError

    def connect(self, mesh: str, a: str, b: str) -> None:
        raise NotImplementedError

    def file_exists(self, path: str) -> bool:
        return Path(path).is_file()


class DaemonBackend(Backend):
    """Board through the ``claunch beads`` CLI (no daemon API creates a
    dependency), everything else through the daemon API."""

    def __init__(self, client, board_cwd: str) -> None:
        self.client = client
        self.board_cwd = board_cwd

    def _beads(self, args: List[str]):
        proc = subprocess.run(
            [sys.executable, "-m", "claude_launcher.cli", "beads", *args,
             "--json"],
            cwd=self.board_cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
        )
        if proc.returncode != 0:
            raise SpecImportError(
                f"claunch beads {args[0]} failed: "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        try:
            return json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            return None

    def find_issues(self, label):
        data = self._beads(["list", "--all", "--limit", "0", "--label", label])
        rows = data if isinstance(data, list) else (data or {}).get("issues", [])
        return {r["external_ref"]: r for r in rows
                if isinstance(r, dict) and r.get("external_ref")}

    def create_issue(self, *, title, type, priority, labels, description,
                     external_ref, parent):
        args = ["create", title, "--type", type, "--priority", str(priority),
                "--labels", ",".join(labels), "--description", description,
                "--external-ref", external_ref]
        if parent:
            args += ["--parent", parent]
        data = self._beads(args)
        if isinstance(data, list) and data:
            data = data[0]
        iid = (data or {}).get("id") if isinstance(data, dict) else None
        if not iid:
            raise SpecImportError(f"br create answered without an id ({title})")
        return str(iid)

    def add_dep(self, issue, blocked_by):
        self._beads(["dep", "add", issue, blocked_by, "-t", "blocks"])

    def _with_file(self, prefix: str, suffix: str, text: str, args):
        """Run ``claunch beads`` with ``text`` in a file of its own: ``args``
        is called with the file's path. The file is per call (``mkstemp``)
        and under the session's scratch directory when there is one."""
        import tempfile
        fd, path = tempfile.mkstemp(
            prefix=prefix, suffix=suffix,
            dir=os.environ.get("CLAUNCH_SCRATCH") or None)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            return self._beads(args(path))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def create_graph(self, nodes, edges):
        # ``bd create --graph`` (bd 1.3.4) creates every node and edge in one
        # transaction and answers ``{"ids": {key: id}}``. Edges name a node
        # of the plan by ``*_key`` and a board issue by ``*_id``; ``from``
        # waits on ``to`` (the same direction as ``dep add from to``).
        plan = {
            "commit_message": f"claunch spec import: {len(nodes)} issue(s), "
                              f"{len(edges)} dependency edge(s)",
            "nodes": [{k: v for k, v in n.items() if v not in (None, "")}
                      for n in nodes],
            "edges": [{**e, "type": "blocks"} for e in edges],
        }
        data = self._with_file(
            "spec-graph-", ".json", json.dumps(plan, ensure_ascii=False),
            lambda path: ["create", "--graph", path])
        ids = (data or {}).get("ids") if isinstance(data, dict) else None
        ids = {str(k): str(v) for k, v in (ids or {}).items()}
        missing = [n["key"] for n in nodes if n["key"] not in ids]
        if missing:
            raise SpecImportError(
                "bd create --graph answered without an id for "
                + ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else ""))
        return ids

    def add_deps(self, pairs):
        if not pairs:
            return
        # ``bd batch``: one transaction and one dolt commit for every line;
        # any failing line rolls the whole batch back (bd batch --help).
        lines = "".join(f"dep add {a} {b} blocks\n" for a, b in pairs)
        self._with_file("spec-deps-", ".txt", lines,
                        lambda path: ["batch", "-f", path])

    def comment(self, issue, text):
        self._beads(["comments", "add", issue, text])

    def blockers(self, issue):
        # ``bd dep list <issue>`` (default direction: what <issue> waits on)
        # prints resolved rows -- ``id`` is the issue waited on and the kind
        # is ``dependency_type``. A stored edge (``issue_id``/``depends_on_id``
        # /``type``, the br shape) names the same target as ``depends_on_id``.
        # Read both, as daemon/beads.py does (claunch-hwtko).
        rows = self._beads(["dep", "list", issue]) or []
        out = set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            kind = r.get("dependency_type") or r.get("type") or ""
            target = r.get("depends_on_id") or r.get("id")
            if kind == "blocks" and target:
                out.add(str(target))
        return out

    def comments(self, issue):
        rows = self._beads(["comments", issue]) or []
        return [str(r.get("text") or "") for r in rows if isinstance(r, dict)]

    def issue_body(self, issue):
        data = self._beads(["show", issue])
        if isinstance(data, list) and data:
            data = data[0]
        return str((data or {}).get("description") or "") \
            if isinstance(data, dict) else ""

    def assignee(self, issue):
        data = self._beads(["show", issue])
        if isinstance(data, list) and data:
            data = data[0]
        return str((data or {}).get("assignee") or "") \
            if isinstance(data, dict) else ""

    def status(self, issue):
        data = self._beads(["show", issue])
        if isinstance(data, list) and data:
            data = data[0]
        return str((data or {}).get("status") or "") \
            if isinstance(data, dict) else ""

    def assign(self, issue, session):
        self._beads(["update", issue, "--assignee", session])

    def get_mesh(self, mesh):
        from .daemon_client import DaemonClientError
        try:
            # Every member, ended ones too: a handle an archived member still
            # holds is taken, and the import must see it (claunch-cj2th made
            # the route's default the current members).
            return self.client.get(f"/api/mesh/{mesh}?state=all")
        except DaemonClientError as exc:
            if "no mesh named" in str(exc):
                return None
            raise

    def create_mesh(self, mesh):
        self.client.post("/api/mesh", {"name": mesh})

    def get_roles(self, mesh):
        return self.client.get(f"/api/mesh/{mesh}/roles")

    def put_roles(self, mesh, doc):
        self.client.put(f"/api/mesh/{mesh}/roles", {"roles": doc})

    def join(self, mesh, session, handle, role):
        # DEPRECATED ``handle`` (claunch-exo1o): the daemon joins the session
        # under its own name, so the handle is not sent.
        self.client.post(f"/api/mesh/{mesh}/members",
                         {"session": session, "role": role})

    def spawn(self, parent, body):
        # The import connects and joins the members it creates next, so each
        # create answers once its session is arranged (claunch-6qhv4).
        body = {**body, "wait": True}
        if parent is None:
            out = self.client.post("/api/sessions", body)
            return str(out.get("name") or (out.get("session") or {}).get("name"))
        out = self.client.post(f"/api/sessions/{parent}/children", body)
        if out.get("pending"):
            # An agent's spawn waits for the person (claunch-iw5i8.16); an
            # import needs each child's name for the next step, so it cannot
            # run from a managed session's shell.
            raise SpecImportError(
                f"the spawn of a child of {parent} is waiting for approval "
                f"({(out.get('request') or {}).get('id')}): run the import from "
                "your own shell, not from a managed session")
        return str((out.get("session") or {}).get("name"))

    def connect(self, mesh, a, b):
        self.client.patch(f"/api/mesh/{mesh}/members/{a}/links/{b}",
                          {"enabled": True})


# --------------------------------------------------------------------------- #
# text composed from the document
# --------------------------------------------------------------------------- #

def _lines(value) -> str:
    if isinstance(value, list):
        return "\n".join(f"- {v}" for v in value)
    return str(value or "").strip()


def _ref_line(ref: dict) -> str:
    kind = ref.get("kind")
    if kind == "text":
        return f"- {ref['id']}:\n" + "\n".join(
            f"  {ln}" for ln in str(ref["text"]).strip().splitlines())
    return f"- {ref['id']} ({kind}): {ref.get(kind)}"


def issue_body(doc: dict, it: dict, ids: Dict[str, str]) -> str:
    """An issue's description: the board's headings, then what the spec
    attaches to it (references, contracts, gds6 fields).

    ``todos`` is written here — as the ``## 할 일`` section — because this
    function composes the body of an issue the import *creates*. An adopted
    issue (``beads:``) never reaches it: its body belongs to whoever wrote
    the board issue, so the import leaves it alone and only checks the todos
    are already in it (:meth:`Importer._do_issue`)."""
    refs = {r["id"]: r for r in workspec._list(doc, "references")}
    out = [f"## 목표\n{_lines(it.get('goal')) or it['title']}"]
    if it.get("scope"):
        out.append(f"## 범위\n{_lines(it['scope'])}")
    done = it.get("done_when") or (it.get("contract") or {}).get("done_when")
    if done:
        out.append(f"## 완료 증거 기준\n{_lines(done)}")
    if it.get("todos"):
        out.append("## 할 일\n" + _lines(it["todos"]))
    # The epic carries every reference; an issue the ones it names.
    names = list(refs) if it.get("type") == "epic" else it.get("refs") or []
    if names:
        out.append("## 참고 자료\n" + "\n".join(_ref_line(refs[n])
                                                for n in names))
    if it.get("contracts"):
        out.append("## 계약\n" + "\n".join(
            f"- {c}: {ids.get('contract:' + c, '?')}" for c in it["contracts"]))
    extra = {k: it[k] for k in ("rule_ids", "size", "changes", "contract")
             if it.get(k) is not None}
    if extra:
        out.append("## 명세 필드\n```yaml\n"
                   + yaml.safe_dump(extra, allow_unicode=True,
                                    sort_keys=False).strip() + "\n```")
    if it.get("fingerprint") is not None:
        out.append(f"{FINGERPRINT_HEADING}\n{str(it['fingerprint']).strip()}")
    if it.get("key") == workspec.MILESTONE_KEY and doc.get("planner"):
        out.append(f"{PLANNER_HEADING}\n" + planner_block(doc["planner"]))
    if it.get("assignee") == "human" and doc.get("human_steps"):
        out.append("## 사람 몫\n" + "\n".join(
            f"- {s.get('file')}: {s.get('what')} ({s.get('why')})"
            if isinstance(s, dict) else f"- {s}"
            for s in doc["human_steps"]))
    gates = [d["key"] for d in workspec._list(doc, "decisions")
             if it["key"] in (d.get("gates") or [])]
    if gates:
        out.append("## 미결 결정\n" + "\n".join(
            f"- {d['key']}: {d['question']} (owner {d.get('owner')}, "
            f"recommended {d.get('recommended')})"
            for d in workspec._list(doc, "decisions") if d["key"] in gates))
    out.append(f"## 출처\nwork spec {doc['name']} · key {it['key']}"
               + (f" · {doc.get('title')}" if doc.get("title") else ""))
    return "\n\n".join(out)


def planner_block(planner: dict) -> str:
    """The ``planner`` block as the milestone epic records it."""
    return ("```yaml\n" + yaml.safe_dump(workspec.planner_record(planner),
                                         allow_unicode=True,
                                         sort_keys=True).strip()
            + "\n```")


def _section(body: str, heading: str) -> Optional[str]:
    """The text of one ``## `` section of ``body``, or None without one."""
    lines = (body or "").splitlines()
    for i, line in enumerate(lines):
        if line.strip() == heading:
            rest = []
            for ln in lines[i + 1:]:
                if ln.startswith("## "):
                    break
                rest.append(ln)
            return "\n".join(rest).strip()
    return None


def recorded_fingerprint(body: str) -> Optional[str]:
    """The fingerprint an issue body records (None: it records none)."""
    return _section(body, FINGERPRINT_HEADING)


def recorded_planner(body: str):
    """The planner block a milestone epic's body records, as a mapping; None
    when the body has no such section; ``""`` when it does but it does not
    parse (compared as different from any spec)."""
    text = _section(body, PLANNER_HEADING)
    if text is None:
        return None
    m = re.search(r"```(?:yaml)?\n(.*?)```", text, re.S)
    try:
        value = yaml.safe_load(m.group(1) if m else text)
    except yaml.YAMLError:
        return ""
    return value if isinstance(value, dict) else ""


def contract_body(doc: dict, c: dict) -> str:
    refs = {r["id"]: r for r in workspec._list(doc, "references")}
    out = [f"## 목표\n{str(c['text']).strip()}"]
    if c.get("parties"):
        out.append("## 당사자\n" + _lines(c["parties"]))
    if c.get("refs"):
        out.append("## 참고 자료\n" + "\n".join(_ref_line(refs[r])
                                                for r in c["refs"]))
    out.append(f"## 출처\nwork spec {doc['name']} · contract {c['id']} "
               f"({c.get('kind')})")
    return "\n\n".join(out)


# --------------------------------------------------------------------------- #
# the executor
# --------------------------------------------------------------------------- #

class Importer:
    """Runs a plan against a :class:`Backend` and records what happened."""

    def __init__(self, doc: dict, backend: Backend, *,
                 profile: str = "", base_dir: str = "") -> None:
        self.doc = doc
        self.b = backend
        self.profile = profile
        self.base_dir = base_dir or os.getcwd()
        self.tag = f"spec:{doc['name']}"
        self.ids: Dict[str, str] = {}       # spec key -> board id
        self.sessions: Dict[str, str] = {}  # agent id -> session name
        self.log: List[dict] = []
        self.agents = {a["id"]: a for a in workspec._list(doc, "agents")}
        self.issues = {i["key"]: i for i in workspec._list(doc, "issues")}
        self._existing: Optional[Dict[str, dict]] = None
        self._members: Dict[str, Dict[str, dict]] = {}
        #: The repository's planner defaults (.claunch/fleet.yaml,
        #: claunch-id8j9), read once, when the milestone epic is created.
        self._defaults: Optional[dict] = None
        #: Spec keys the import adopted (``beads:``) rather than created.
        #: What may still be written on those is the assignee, and nothing
        #: else — bodies, refs and dependency edges stay their owner's.
        self._adopted: set = set()
        #: (issue key, blocked_by key) -> (result word, detail) for the dep
        #: actions the rerun checks decided not to write.
        self._held: Dict[tuple, tuple] = {}
        #: Board ids this run created: they have no comments and no edges
        #: yet, so the checks that read the board for those are skipped.
        self._fresh: set = set()
        #: Board id -> its blockers, as preflight read them.
        self._board_blockers: Dict[str, set] = {}

    # -- helpers --------------------------------------------------------- #

    def _note(self, act: dict, result: str, detail: str = "") -> None:
        self.log.append({"do": act["do"], "what": _what(act),
                         "result": result, "detail": detail})

    def handle(self, agent: str) -> str:
        """The agent's mesh handle -- which is its session name.

        A mesh handle can no longer differ from the session name
        (claunch-exo1o), so an agent the spec spawns is created under a name
        of its own: :meth:`session_name`. A shared leader's is the name of the
        session that leads; an own leader's is its :meth:`session_name` too.
        """
        if agent == workspec.LEADER_ID:
            lead = (self.doc.get("leader") or {})
            return self._leader_handle or (lead.get("shared") or {}).get(
                "handle") or self.session_name(agent)
        return self.session_name(agent)

    def session_name(self, agent: str) -> str:
        """The session name an agent of this spec is spawned under.

        ``<mesh>-<spec handle>`` (the spec handle defaults to the agent id;
        the leader's is ``leader``). Session names are daemon-wide and the
        manager refuses a taken one, exited records included, so the spec's
        own handle alone (``coord``, ``w1``, the fleet templates) would make a
        second import of the same template into another mesh fail with a 409
        (claunch-exo1o review). The mesh name is the spec's fixed identity, so
        the prefix keeps the name unique per mesh and the same on a rerun --
        which finds the member by it and reuses it.
        """
        if agent == workspec.LEADER_ID:
            own = (self.doc.get("leader") or {}).get("own") or {}
            if own.get("name"):
                return str(own["name"])  # the spec names its own leader
            base = "leader"
        else:
            a = self.agents[agent]
            base = str(a.get("handle") or a["id"])
        return f"{workspec.mesh_name(self.doc)}-{base}"

    _leader_handle: str = ""

    def _member_map(self, mesh: str, refresh: bool = False) -> Dict[str, dict]:
        if refresh or mesh not in self._members:
            view = self.b.get_mesh(mesh) or {}
            self._members[mesh] = {
                m["handle"]: m for m in view.get("members") or []
                if m.get("category") != "killed"
            }
            self._members[mesh]["__links__"] = {
                (lk["a"], lk["b"]) for lk in view.get("member_links") or []
                if lk.get("enabled")
            }
        return self._members[mesh]

    # -- actions --------------------------------------------------------- #

    def run(self, actions: List[dict], *,
            progress: Optional[Callable[[int, int, Optional[dict], List[dict]], None]] = None,
            cancelled: Optional[Callable[[], bool]] = None) -> List[dict]:
        """Run ``actions`` in order.

        ``progress(done, total, current, log)`` is called after the rerun
        checks and around every action (``current`` is the action about to
        run, or None between actions and at the end). ``cancelled()`` is asked
        before each action: when it answers true the run stops with
        :class:`SpecCancelled`, so the action already started always finishes
        and what ran stays on the board (a rerun continues).
        """
        total = len(actions)

        def tell(done: int, current: Optional[dict]) -> None:
            if progress is not None:
                progress(done, total, current, self.log)

        def stop_if_cancelled(done: int) -> None:
            if cancelled is not None and cancelled():
                raise SpecCancelled(
                    f"import cancelled after {done} of {total} action(s)")

        self.preflight(actions)
        tell(0, None)
        # The issue and dep actions are written together, at the first of
        # them (claunch-g980s): one ``bd create --graph`` and one ``bd
        # batch`` instead of a board call per issue and per edge.
        board = [a for a in actions if a["do"] in BULK_ACTIONS]
        done = 0
        for act in actions:
            if act["do"] in BULK_ACTIONS:
                if board:
                    stop_if_cancelled(done)
                    self._write_board(board, lambda step: tell(done, step),
                                      lambda: stop_if_cancelled(done))
                    done += len(board)
                    board = []
                continue
            stop_if_cancelled(done)
            tell(done, act)
            getattr(self, "_do_" + act["do"].replace("-", "_"))(act)
            done += 1
        tell(total, None)
        return self.log

    # -- rerun checks ---------------------------------------------------- #

    def _row_body(self, row: dict) -> str:
        body = row.get("description")
        if body is None:
            body = row.get("body")
        if body is None:
            body = self.b.issue_body(str(row["id"]))
        return str(body or "")

    def _status_of(self, key: str, rows: Dict[str, dict]) -> str:
        """A spec key's board status: ``new`` when this import creates it."""
        if key in rows:
            return str(rows[key].get("status") or "open")
        bead = self.issues.get(key, {}).get("beads")
        if bead:
            try:
                return str(self.b.status(str(bead)) or "open")
            except (SpecImportError, NotImplementedError):
                return "open"
        return "new"

    def preflight(self, actions: List[dict]) -> None:
        """Read the board and refuse the spec before the first write.

        A milestone spec is imported again as its generator re-exports it,
        so a rerun must not quietly diverge from what the board already
        holds. Everything here is a read; a problem raises
        :class:`SpecRefused` with every problem found, and nothing is
        written. What is decided but not refused — a dependency the board
        has and the spec dropped, a new blocker on started or closed work —
        is recorded for the actions that follow.
        """
        issue_acts = [a for a in actions if a["do"] == "issue"]
        if not issue_acts:
            return
        existing = self._existing_issues()
        rows: Dict[str, dict] = {}   # spec key -> board row, existing only
        for act in issue_acts:
            if act.get("beads"):
                continue
            row = existing.get(act["external_ref"])
            if row:
                rows[act["key"]] = row
        errs: List[str] = []

        # 0. A milestone epic about to be created reads the repository's
        # planner defaults; a broken .claunch/fleet.yaml refuses before any
        # write (claunch-id8j9).
        if (self.doc.get("planner") and workspec.MILESTONE_KEY not in rows
                and any(a["key"] == workspec.MILESTONE_KEY for a in issue_acts)):
            try:
                self.planner_defaults(self.doc["planner"])
            except SpecImportError as exc:
                errs.append(str(exc))

        # 1. Every parent resolves before its child is created.
        known: set = set()
        for act in issue_acts:
            parent = act.get("parent")
            if (parent and act["key"] not in rows and not act.get("beads")
                    and parent not in known):
                errs.append(
                    f"issues.{act['key']}.parent: {parent!r} is not created "
                    "before it — the issue would have no parent")
            known.add(act["key"])

        # 2. A key already on the board is the same scope.
        planner = self.doc.get("planner")
        for key, row in rows.items():
            it = self.issues.get(key)
            if it is None:
                continue  # a contract doc: no fingerprint
            body = self._row_body(row)
            want = it.get("fingerprint")
            want = None if want is None else str(want).strip()
            have = recorded_fingerprint(body)
            if (want is not None or have is not None) and want != have:
                errs.append(
                    f"issues.{key}.fingerprint: {row['id']} on the board "
                    f"records {have!r}, the spec says {want!r} — the scope "
                    "changed under the same key; give it a new key, or "
                    "reconcile the board issue first")
            if key == workspec.MILESTONE_KEY and planner is not None:
                rec = recorded_planner(body)
                # Compared as records: an epic imported before
                # claunch-2qae0 records ``repo``, which neither side reads.
                # A repository default (excluded_globs, shared_globs) the
                # spec does not set came from .claunch/fleet.yaml or an edit
                # on the board: not the spec's to compare (claunch-id8j9).
                from . import fleet_defaults
                if not isinstance(rec, dict) or (
                        workspec.planner_record(fleet_defaults.comparable(rec, planner))
                        != workspec.planner_record(planner)):
                    errs.append(
                        f"planner: the milestone epic {row['id']} records "
                        + ("no planner block" if rec is None
                           else f"{rec!r}")
                        + " and the spec says "
                        f"{workspec.planner_record(planner)!r} — one "
                        "milestone epic keeps one planner connection")

        # 3. Dependencies: add-only, acyclic with what the board has.
        id_key = {str(r["id"]): k for k, r in rows.items()}
        for k, it in self.issues.items():
            if it.get("beads"):
                id_key[str(it["beads"])] = k
        board_edges: Dict[str, set] = {}
        for key, row in rows.items():
            on_board = row_blockers(row)
            if on_board is None:
                try:
                    on_board = self.b.blockers(str(row["id"]))
                except NotImplementedError:
                    on_board = set()
            # Read once: the dep step checks its edges against this.
            self._board_blockers[str(row["id"])] = set(on_board)
            board_edges[key] = {id_key[i] for i in on_board if i in id_key}
        spec_edges = {(a["issue"], a["blocked_by"]) for a in actions
                      if a["do"] == "dep"}
        graph: Dict[str, List[str]] = {}
        for key, deps in board_edges.items():
            graph.setdefault(key, []).extend(sorted(deps))
        for issue, dep in sorted(spec_edges):
            if dep not in graph.setdefault(issue, []):
                graph[issue].append(dep)
        loop = workspec._cycle(graph)
        cycle: List[dict] = []
        if loop:
            cycle = self._cycle_edges(loop, spec_edges, board_edges, rows)
            errs.append("issues: blocked_by cycle with the board's edges "
                        + " -> ".join(loop) + "; the edges that close it:\n"
                        + "\n".join("    " + e["line"] for e in cycle))
        if errs:
            exc = SpecRefused(
                "refused before any write — the board holds another version "
                "of this spec:\n- " + "\n- ".join(errs))
            exc.cycle = cycle  # type: ignore[attr-defined]
            raise exc

        for key, deps in sorted(board_edges.items()):
            for dep in sorted(deps):
                if (key, dep) not in spec_edges:
                    self.log.append({
                        "do": "dep", "what": key, "result": KEPT,
                        "detail": f"blocked_by {dep} is on the board and no "
                                  "longer in the spec — kept (deps are only "
                                  "added)"})
        for issue, dep in sorted(spec_edges):
            if issue not in rows or dep in board_edges.get(issue, set()):
                continue  # a new issue, or the edge is already there
            if self._status_of(dep, rows) == "closed":
                continue  # a done blocker changes nothing
            row = rows[issue]
            status = str(row.get("status") or "open")
            if status == "closed":
                self._held[(issue, dep)] = (
                    WARNED, f"{row['id']} is closed; new blocker {dep} not "
                            "written")
            elif status == "in_progress" or row.get("assignee"):
                self._held[(issue, dep)] = (
                    RECONCILE, f"{row['id']} is under way "
                               f"({status}, {row.get('assignee') or '-'}); "
                               f"new blocker {dep} not written")

    def _board_id(self, key: str, rows: Dict[str, dict]) -> str:
        if key in rows:
            return str(rows[key]["id"])
        return str(self.issues.get(key, {}).get("beads") or "")

    def _cycle_edges(self, loop: List[str], spec_edges: set,
                     board_edges: Dict[str, set],
                     rows: Dict[str, dict]) -> List[dict]:
        """Each edge of a refused cycle and where it comes from
        (claunch-8ue0a): ``spec`` -- a ``blocked_by`` line of the spec the
        board does not have yet, which ``--drop-edge <from>:<to>`` leaves out
        of this import; ``board`` -- an edge already on the board (the spec
        may list it too), which only an edit of the board removes."""
        out: List[dict] = []
        for a, b in zip(loop, loop[1:]):
            on_board = b in board_edges.get(a, set())
            in_spec = (a, b) in spec_edges
            ida, idb = self._board_id(a, rows), self._board_id(b, rows)
            if on_board:
                line = (f"board: {ida} ({a}) blocked by {idb} ({b})"
                        + (" — also in the spec's issues."
                           f"{a}.blocked_by" if in_spec else ""))
            else:
                line = (f"spec: issues.{a}.blocked_by: {b} — new on the "
                        f"board; leave it out with --drop-edge {a}:{b}")
            out.append({"from": a, "to": b,
                        "source": "board" if on_board else "spec",
                        "in_spec": in_spec, "from_id": ida, "to_id": idb,
                        "line": line})
        return out

    def _do_leader_check(self, act):
        members = self._member_map(act["mesh"], refresh=True)
        if not self.b.get_mesh(act["mesh"]):
            raise SpecImportError(f"mesh {act['mesh']!r} does not exist")
        leaders = [m for h, m in members.items() if h != "__links__"
                   and "leader" in (m.get("roles") or [m.get("role")])]
        if not leaders:
            raise SpecImportError(f"mesh {act['mesh']!r} has no live leader")
        lead = leaders[0]
        if act.get("session") and lead.get("session") != act["session"]:
            raise SpecImportError(
                f"{act['session']!r} is not the leader of {act['mesh']!r} "
                f"(the leader is {lead.get('session')!r})")
        self.sessions[workspec.LEADER_ID] = lead["session"]
        self._leader_handle = lead["handle"]
        self._note(act, DONE, f"leader {lead['session']} ({lead['handle']})")

    def _do_reference(self, act):
        ref = next(r for r in workspec._list(self.doc, "references")
                   if r["id"] == act["id"])
        if act["kind"] == "file":
            path = os.path.join(self.base_dir, ref["file"])
            if not self.b.file_exists(path):
                raise SpecImportError(f"reference {act['id']}: no file {path}")
            self._note(act, DONE, path)
        else:
            self._note(act, SKIPPED, "carried in issue bodies")

    def _existing_issues(self) -> Dict[str, dict]:
        if self._existing is None:
            self._existing = self.b.find_issues(self.tag)
        return self._existing

    def _do_issue(self, act):
        """One issue action on its own (:meth:`_write_board` for one)."""
        self._write_board([act])

    def _do_dep(self, act):
        """One dep action on its own (:meth:`_write_board` for one)."""
        self._write_board([act])

    def planner_defaults(self, planner: dict) -> dict:
        """``planner`` with the defaults of ``<repo>/.claunch/fleet.yaml``
        (the repository of :attr:`base_dir`) it does not set. A file that
        cannot be read stops the import before the epic is created."""
        from . import fleet_defaults
        if self._defaults is None:
            from .worktree import repo_root
            root = repo_root(self.base_dir)
            try:
                self._defaults = fleet_defaults.read(str(root) if root else self.base_dir)
            except fleet_defaults.DefaultsError as exc:
                raise SpecImportError(f"planner defaults: {exc}") from None
        return fleet_defaults.inherit(planner, self._defaults)

    def _new_node(self, act: dict, fresh: Dict[str, dict]) -> dict:
        """The graph node of an issue this import creates. Its body is
        composed now, so the contracts it names must already have ids."""
        node = {"key": act["key"], "type": act["type"],
                "external_ref": act["external_ref"]}
        if act["key"].startswith("contract:"):
            c = next(c for c in workspec._list(self.doc, "contracts")
                     if c["id"] == act["key"].split(":", 1)[1])
            return {**node, "title": f"[계약] {c.get('title') or c['id']}",
                    "priority": 3, "labels": [self.tag, "contract"],
                    "description": contract_body(self.doc, c)}
        it = self.issues[act["key"]]
        doc = self.doc
        if act["key"] == workspec.MILESTONE_KEY and doc.get("planner"):
            # A new milestone epic starts with the repository's defaults for
            # what the spec leaves out (claunch-id8j9).
            doc = {**doc, "planner": self.planner_defaults(doc["planner"])}
        node.update(title=it["title"], priority=act["priority"],
                    labels=list(act["labels"]),
                    description=issue_body(doc, it, self.ids))
        parent = act.get("parent")
        if parent:
            if parent in fresh:
                node["parent_key"] = parent
            elif parent in self.ids:
                node["parent_id"] = self.ids[parent]
            else:
                # preflight() refuses this order; reaching here means a
                # caller ran actions it did not check. Never an orphan.
                raise SpecImportError(
                    f"issue {act['key']}: parent {parent!r} has "
                    "no board id yet — not created without its parent")
        return node

    def _write_board(self, acts: List[dict],
                     tell: Optional[Callable[[dict], None]] = None,
                     check: Optional[Callable[[], None]] = None) -> None:
        """Write the plan's issue and dep actions in as few board calls as
        the board allows (claunch-g980s).

        An import used to make one ``claunch beads`` call per issue and two
        per edge (``dep list`` to check, ``dep add`` to write): ~1,100 calls,
        22 minutes, for a 229-issue milestone spec. Now:

        1. The issues this import creates, and every edge *from* one of them,
           go into one :meth:`Backend.create_graph` -- one ``bd create
           --graph``, one transaction: it fails whole, and leaves nothing.
           New contract issues go into a graph of their own first, because
           an issue body names its contracts' ids.
        2. Edges *from* an issue already on the board (a rerun) keep the
           rerun checks -- adopted: skipped; held by preflight: KEPT/WARNED/
           RECONCILE as before; already on the board: ``exists`` -- and
           what is left goes into one :meth:`Backend.add_deps` (``bd
           batch``, one transaction).

        The two steps are separate transactions: a stop between them keeps
        the issues, and a rerun finds them and writes the missing edges.
        ``tell(step)`` reports each step (a ``board-write`` pseudo action for
        the progress line); ``check()`` raises to cancel between steps.
        """
        tell = tell or (lambda step: None)
        check = check or (lambda: None)
        issue_acts = [a for a in acts if a["do"] == "issue"]
        dep_acts = [a for a in acts if a["do"] == "dep"]
        existing = (self._existing_issues()
                    if any(not a.get("beads") for a in issue_acts) else {})
        fresh: Dict[str, dict] = {}  # key -> act, for issues created here
        for act in issue_acts:
            if act.get("beads"):
                continue
            found = existing.get(act["external_ref"])
            if found:
                self.ids[act["key"]] = str(found["id"])
            else:
                fresh[act["key"]] = act

        contracts = [a for k, a in fresh.items() if k.startswith("contract:")]
        others = [a for k, a in fresh.items() if not k.startswith("contract:")]
        if contracts and others:
            nodes = [self._new_node(a, fresh) for a in contracts]
            tell({"do": "board-write", "step": "graph", "issues": len(nodes),
                  "deps": 0})
            self._created(self.b.create_graph(nodes, []))
            # Logged now: a cancel before the next step reports them.
            for act in issue_acts:
                if act["key"].startswith("contract:"):
                    self._note_issue(act)
            noted = True
            check()
            fresh = {k: a for k, a in fresh.items()
                     if not k.startswith("contract:")}
            graph_acts = others
        else:
            graph_acts = contracts + others
            noted = False
        for act in issue_acts:
            if act.get("beads"):
                # The plan already carries the id an adopted issue is.
                self.ids[act["key"]] = str(act["beads"])
                self._adopted.add(act["key"])

        # Edges: from a new issue -> the graph; from an existing one -> later.
        edges: List[dict] = []
        dep_result: Dict[int, tuple] = {}
        later: List[int] = []
        for i, act in enumerate(dep_acts):
            key, on = act["issue"], act["blocked_by"]
            if key in self._adopted:
                # The dependency graph of an adopted issue is its owner's
                # (gds6's issue-gen, in the case this exists for). Writing an
                # edge here would add one the owner does not know about, on
                # an issue whose ledger lookup the import must not disturb.
                dep_result[i] = (SKIPPED,
                                 "adopted issue: its deps are its owner's")
            elif (key, on) in self._held:
                dep_result[i] = ("held",)
            elif key in fresh:
                edge = {"from_key": key}
                edge.update({"to_key": on} if on in fresh
                            else {"to_id": self.ids[on]})
                edges.append(edge)
                dep_result[i] = (DONE, "")
            else:
                later.append(i)

        nodes = [self._new_node(a, fresh) for a in graph_acts]
        if nodes:
            tell({"do": "board-write", "step": "graph", "issues": len(nodes),
                  "deps": len(edges)})
            self._created(self.b.create_graph(nodes, edges))
        for act in issue_acts:
            if not (noted and act["key"].startswith("contract:")):
                self._note_issue(act)
        if dep_acts:
            check()

        pairs: List[tuple] = []
        on_board: Dict[str, set] = {}
        for i in later:
            act = dep_acts[i]
            iid, dep = self.ids[act["issue"]], self.ids[act["blocked_by"]]
            if dep not in self._fresh:
                if iid not in on_board:
                    on_board[iid] = (self._board_blockers[iid]
                                     if iid in self._board_blockers
                                     else self.b.blockers(iid))
                if dep in on_board[iid]:
                    dep_result[i] = (EXISTS, "")
                    continue
            pairs.append((iid, dep))
            dep_result[i] = (DONE, "")
        if pairs:
            tell({"do": "board-write", "step": "batch", "deps": len(pairs)})
            self.b.add_deps(pairs)

        for i, act in enumerate(dep_acts):
            result = dep_result[i]
            if result[0] == "held":
                self._write_held(act)
            else:
                self._note(act, *result)

    def _note_issue(self, act: dict) -> None:
        if act["key"] in self._adopted:
            self._adopt(act, self.issues[act["key"]], str(act["beads"]))
        elif self.ids[act["key"]] in self._fresh:
            self._note(act, CREATED, self.ids[act["key"]])
        else:
            self._note(act, EXISTS, self.ids[act["key"]])

    def _created(self, ids: Dict[str, str]) -> None:
        self.ids.update(ids)
        self._fresh.update(ids.values())

    def _write_held(self, act: dict) -> None:
        """A dep preflight decided not to write: report it, and for a scope
        under way leave the ``RECONCILE NEEDED`` comment once."""
        iid, dep = self.ids[act["issue"]], self.ids[act["blocked_by"]]
        word, detail = self._held[(act["issue"], act["blocked_by"])]
        if word == RECONCILE:
            text = (f"{RECONCILE_MARK}: blocked_by {dep} "
                    f"(work spec {self.doc['name']} key "
                    f"{act['blocked_by']}) — not written while this "
                    "scope is under way")
            if text not in self.b.comments(iid):
                self.b.comment(iid, text)
        self._note(act, word, detail)

    def _adopt(self, act: dict, it: dict, bead: str) -> None:
        """Take an existing board issue instead of creating one.

        The issue's owner is whoever wrote it on that board (gds6's
        issue-gen, in the case this exists for), so the import writes
        *nothing* about it here: not its body, not its external ref (br keeps
        the ref unique per issue — claunch-7r1qr.1 — and overwriting it
        breaks the owner's ledger lookup), not a dependency edge, and not
        its ``todos``. What it does write is the assignee, later, and only
        because a session has to be pointed at the work
        (:meth:`_do_assign`).

        ``todos`` is still checked: the spec asked for structure to reach the
        session, and on an adopted issue the only honest way for that to
        happen is that the owner already put it in the body. Missing, it is
        a warning — the import does not rewrite a body it does not own.
        """
        self.ids[act["key"]] = bead
        self._adopted.add(act["key"])
        todos = it.get("todos") or []
        if todos:
            try:
                body = self.b.issue_body(bead)
            except (SpecImportError, NotImplementedError):
                body = ""
            missing = [t for t in todos if t not in (body or "")]
            if missing:
                self._note(
                    act, ADOPTED,
                    f"{bead}: todos not in the adopted issue's body "
                    f"({len(missing)} of {len(todos)}) — not written; the "
                    "import does not own that body")
                return
        self._note(act, ADOPTED, bead)

    def _do_drop(self, act):
        """Report one ``--drop-edge`` edge (:func:`with_dropped`)."""
        a, b = act["issue"], act["blocked_by"]
        detail = f"blocked_by {b} left out by --drop-edge {a}:{b}"
        iid, dep = self.ids.get(a), self.ids.get(b)
        if iid and dep and dep in self._board_blockers.get(iid, set()):
            detail += (f" — {iid} is already blocked by {dep} on the board; "
                       "the board keeps it")
        if not act.get("epics"):
            detail += " — the spec has no epic issue: recorded here only"
        self._note(act, DROPPED, detail)

    def _do_comment(self, act):
        iid = self.ids[act["issue"]]
        # An issue created by this run has no comments yet: no read.
        if iid not in self._fresh and act["text"] in self.b.comments(iid):
            self._note(act, EXISTS)
            return
        self.b.comment(iid, act["text"])
        self._note(act, DONE)

    def _do_mesh_create(self, act):
        if self.b.get_mesh(act["mesh"]) is not None:
            self._note(act, EXISTS)
            return
        self.b.create_mesh(act["mesh"])
        self._note(act, CREATED)

    def _do_mesh_roles(self, act):
        current = self.b.get_roles(act["mesh"])
        base = (yaml.safe_load(current.get("yaml") or "") or {}) \
            if current.get("custom") else {}
        spec_roles = self.doc.get("roles") or {}
        roles = dict(base.get("roles") or {})
        roles.update(spec_roles.get("roles") or {})
        for name in act["subroles"]:
            prompt = str(self.doc["subroles"][name]["prompt"]).strip()
            roles[name] = {"stance": prompt}
        doc = {**base, **{k: v for k, v in spec_roles.items() if k != "roles"},
               "roles": roles}
        if base and doc == base:
            self._note(act, EXISTS)
            return
        self.b.put_roles(act["mesh"], doc)
        self._note(act, DONE, ", ".join(sorted(roles)))

    def _do_mesh_join(self, act):
        members = self._member_map(act["mesh"], refresh=True)
        # The spec's ``leader.shared.handle`` is DEPRECATED (claunch-exo1o):
        # the leader joins under its session name.
        self._leader_handle = act["session"]
        self.sessions[workspec.LEADER_ID] = act["session"]
        held = members.get(act["session"])
        if held:
            self._note(act, EXISTS)
            return
        self.b.join(act["mesh"], act["session"], act["handle"], act["role"])
        self._note(act, CREATED, act["session"])

    def _do_spawn(self, act):
        members = self._member_map(act["mesh"])
        leader = act["agent"] == workspec.LEADER_ID
        # The member is looked up by the one name this spec spawns it under,
        # so a rerun reuses its own agent and never adopts another session
        # of the mesh (an older leader, a member some other spec made).
        handle = self.session_name(act["agent"])
        if leader:
            self._leader_handle = handle
        held = members.get(handle)
        if held:
            self.sessions[act["agent"]] = held["session"]
            self._note(act, EXISTS, held["session"])
            return
        body = self._spawn_body(act, handle)
        if act["parent"] is None:
            # A top-level session: an own leader, or an agent with
            # ``parent: none`` (a fleet's coordinator). Its own profile
            # wins over the import's.
            own = self.agents.get(act["agent"]) or {}
            profile = own.get("profile") or self.profile
            if not profile:
                raise SpecImportError(
                    f"{act['agent']} is a new top-level session and needs a "
                    "profile: pass --profile")
            body["profile"] = profile
            parent = None
        else:
            parent = self.sessions[act["parent"]]
        name = self.b.spawn(parent, body)
        self.sessions[act["agent"]] = name
        members[name] = {"handle": name, "session": name}
        self._note(act, CREATED, name)

    def _spawn_body(self, act: dict, handle: str) -> dict:
        body = {"mesh": act["mesh"], "role": act["role"],
                "task": self.task(act)}
        # The session is created under :meth:`session_name`, so its mesh
        # handle -- always the session name (claunch-exo1o) -- is the one the
        # briefings and the links name.
        body["name"] = handle
        # An empty workflow is "none": omitting it would start the parent's
        # paired child workflow instead (a reviewer answers asks, no run).
        body["workflow"] = act.get("workflow") or "-"
        if self.doc.get("workspace"):
            body["workspace"] = self.doc["workspace"]
            if act["parent"] is None:
                # ``POST /api/sessions`` reads no ``workspace`` key: a
                # top-level session named only by it started in the
                # project's default directory, another repository whose
                # board holds none of this spec's issues (claunch-1yeul).
                # The children endpoint resolves ``workspace`` itself.
                body["cwd"] = self.base_dir
        if act["parent"] is None and self.doc.get("project"):
            # A child inherits its parent's project; a top-level session
            # is placed in the spec's.
            body["project"] = self.doc["project"]
        if act.get("inputs"):
            # A v2 run's start inputs (relation: independent | stacked ...),
            # checked against the chart by the daemon's preflight.
            body["cflow_inputs"] = dict(act["inputs"])
        if act["agent"] == workspec.LEADER_ID:
            own = (self.doc.get("leader") or {}).get("own") or {}
            if own.get("name"):
                body["name"] = own["name"]
            body["beads"] = False
            return body
        a = self.agents[act["agent"]]
        if act.get("subroles"):
            body["subroles"] = act["subroles"]
        if a.get("prompt_packs"):
            # The packs a Fleet preset node names (claunch-po8mi), read by
            # every creation path (api._session_prompt_packs).
            body["prompt_packs"] = list(a["prompt_packs"])
        for key in ("profile", "model"):
            if a.get(key):
                body[key] = a[key]
        if a.get("worktree") is not None:
            # auto | none | a name (claunch-ouvjx); spec check refused the rest.
            from . import worktree as worktree_mod
            choice = worktree_mod.spawn_choice(a["worktree"])
            if act["parent"] is None:
                # A top-level create (POST /api/sessions) spells "a new one,
                # name generated" as "" and "none of its own" as no key.
                if choice == worktree_mod.SPAWN_AUTO:
                    body["worktree"] = ""
                elif choice != worktree_mod.SPAWN_NONE:
                    body["worktree"] = choice
            else:
                body["worktree"] = choice
            explicit_tree = True
        else:
            explicit_tree = False
        if act["parent"] is None:
            body.pop("profile", None)  # _do_spawn settles it
        if (not explicit_tree and act["kind"] != "reviewer"
                and self._worktree_keeps_board()):
            # Two code-editing children in one checkout overwrite each other.
            body["worktree"] = f"spec-{self.doc['name']}-{a['id']}"
        if act.get("issue"):
            body["issue"] = self.ids[act["issue"]]
        elif act.get("start_issue") == "pending":
            # No issue yet, and none minted: the parent names one later
            # (the daemon's ISSUE_PENDING answer, claunch-5p2j4).
            body["beads"] = "existing-pending"
        else:
            # The API's spelling. ``no_issue`` is the MCP tool's, renamed to
            # this before it reaches the daemon (mesh_mcp._SPAWN_RENAMED);
            # sent raw it is ignored and the daemon mints a placeholder.
            body["beads"] = False
        return body

    def _worktree_keeps_board(self) -> bool:
        """Whether an automatic worktree still sees the spec's board.

        A worktree is cut at the root of the repository that holds the
        session's directory, and ``claunch beads`` in a worktree reads the
        board of that root. That is the spec's board only when the workspace
        *is* that root. A workspace below it (``gds6/data/workspaces/<ws>``,
        whose ``.beads`` the enclosing repository does not track) would be
        replaced by a checkout of the enclosing repository, and one outside
        any repository has nothing to cut (claunch-1yeul). Then the session
        runs in the workspace itself. A spec without a workspace keeps the
        worktree: the board is the importing directory's.
        """
        return worktree_keeps_board(self.doc, self.base_dir)

    def task(self, act: dict) -> str:
        """The opening task: the assignment. A subrole's prompt is not
        repeated here: it is that role's stance, which the join briefing
        hands over with its text id (``MeshManager._stance_lines``,
        claunch-bwukr)."""
        doc, mesh = self.doc, act["mesh"]
        parts: List[str] = []
        head = (f"work spec {doc['name']}"
                + (f" — {doc['title']}" if doc.get("title") else "")
                + f". 메시 {mesh}.")
        if act["agent"] == workspec.LEADER_ID:
            epics = [self.ids[k] for k, i in self.issues.items()
                     if i.get("type") == "epic" and k in self.ids]
            parts.append(
                f"{head} 너는 이 메시의 리더다. 에이전트와 이슈는 import 가 "
                "만든다. 착지 요청을 받아 통합한다."
                + (f" epic: {', '.join(epics)}." if epics else ""))
            return "\n\n".join(parts)
        a = self.agents[act["agent"]]
        mine = [k for k, i in self.issues.items()
                if i.get("assignee") == a["id"]]
        lines = [f"{head} 너는 에이전트 {a['id']}({act['kind']})다. "
                 + (f"부모: {self.handle(act['parent'])}." if act["parent"]
                    else "최상위 세션이다.")]
        if mine:
            lines.append("큐(우선순위 순서): " + ", ".join(
                f"{self.ids.get(k, k)} {self.issues[k]['title']}"
                for k in sorted(mine,
                                key=lambda k: self.issues[k].get("priority", 2))))
        reviews = sorted({self.issues[k]["review"] for k in mine
                          if self.issues[k].get("review")})
        if reviews:
            lines.append("리뷰어: " + ", ".join(self.handle(r) for r in reviews))
        if act["kind"] == "reviewer":
            mine_r = [k for k, i in self.issues.items() if i.get("review") == a["id"]]
            lines.append("리뷰 대상: " + (", ".join(
                f"{self.ids.get(k, k)} ({self.handle(self.issues[k]['assignee'])})"
                for k in mine_r) or "없음") + ".")
        kids = [x for x in self.agents.values() if x.get("parent") == a["id"]]
        if act["kind"] == "sub-lead":
            names = [self.handle(x["id"]) for x in kids]
            if str(act.get("workflow") or "").endswith("-v2"):
                how = ("첫 stacked 자식이 생겼으므로 stack side 런을 세운다"
                       "(flow_start, side: stack)")
            else:
                how = "첫 회차에 stack 서브 런을 연다(cflow start workflow: stack, sub: stack)"
            lines.append(
                f"너는 2nd leader 다. {how}. 자식"
                + (f"({', '.join(names)})" if names else "")
                + "의 착지 요청은 네가 받아 <너>-stack 브랜치로 모으고, 리더에게는 "
                "그 브랜치 하나를 착지 요청한다. 자식에게 기준 브랜치를 "
                "<너>-stack 으로 알린다.")
        if kids:
            lines.append(self._roster(kids))
        if a.get("start_issue") == "pending" and not mine:
            lines.append(
                "너는 시작 이슈 없이 대기한다. 부모가 일감 이슈 id를 알려 주면 "
                "flow_input(name issue)으로 런의 시작 입력에 적고 그 이슈를 잡는다.")
        if a.get("task"):
            lines.append(str(a["task"]).strip())
        parts.append("\n".join(lines))
        return "\n\n".join(parts)

    def _roster(self, kids: List[dict]) -> str:
        """The members this import already started under an agent: who
        they are, what they hold, and what an idle one is waiting for."""
        rows = []
        for x in kids:
            held = [self.ids.get(k, k) for k, i in self.issues.items()
                    if i.get("assignee") == x["id"]]
            rel = (x.get("inputs") or {}).get("relation")
            what = (f"이슈 {', '.join(held)}" if held
                    else "시작 이슈 대기" if x.get("start_issue") == "pending"
                    else "이슈 없음")
            rows.append(f"- {self.handle(x['id'])} ({x.get('kind', 'worker')}"
                        + (f", relation {rel}" if rel else "") + f"): {what}")
        idle = any(not any(i.get("assignee") == x["id"]
                           for i in self.issues.values())
                   and x.get("start_issue") == "pending" for x in kids)
        out = "import가 미리 띄운 자식:\n" + "\n".join(rows)
        if idle:
            out += ("\n시작 이슈를 기다리는 자식에게는 일감 이슈를 (네 이슈의 "
                    "자식으로) 만들어 배정하고 id를 메시로 알린다. 새 자식을 "
                    "띄우기 전에 이 자식들을 먼저 쓴다.")
        return out

    def _do_assign(self, act):
        """Point a session at an issue it holds but did not start with.

        The issue is read from ``self.ids`` — the map every earlier action
        filled — rather than looked up again by ``<tag>:<key>``. The lookup
        came up empty for an adopted issue (it has no ``spec:`` external ref,
        by design), and the fallback then rewrote the assignee on every
        rerun, overwriting whatever a person had set in between. Going
        through ``self.ids`` makes creation, adoption and resume the same
        path, and the ``assignee == session`` check below keeps a rerun from
        writing at all.
        """
        iid, session = self.ids[act["issue"]], self.sessions[act["agent"]]
        if str(self.b.assignee(iid) or "") == session:
            self._note(act, EXISTS)
            return
        self.b.assign(iid, session)
        self._note(act, DONE, session)

    def _do_stack(self, act):
        self._note(act, SKIPPED, "the sub-lead's opening task opens it")

    def _do_connect(self, act):
        members = self._member_map(act["mesh"], refresh=True)
        a, b = self.handle(act["a"]), self.handle(act["b"])
        if (a, b) in members["__links__"] or (b, a) in members["__links__"]:
            self._note(act, EXISTS)
            return
        self.b.connect(act["mesh"], a, b)
        self._note(act, DONE)


def row_blockers(row: dict) -> Optional[set]:
    """The ``blocks`` targets a board listing row already carries, or None
    when the row cannot say.

    ``bd list --json`` (1.3.4) puts every stored edge of an issue on its row
    -- ``dependencies`` in the stored shape (``issue_id``/``depends_on_id``/
    ``type``), parent-child included -- and ``dependency_count``, which
    counts the edges that are NOT parent-child (measured on the sz-m1
    scratch board: 229 rows, 446 blocks and 228 parent-child edges, every
    row's count equal to its non-parent-child edges). Read from the
    row, a rerun's preflight needs no ``dep list`` per issue (claunch-g980s:
    229 calls, ~4.5 minutes, on the sz-m1 rerun). The row is believed only
    when the two agree; a row without them (br, or a listing that leaves
    them out) answers None and the caller asks the board."""
    deps = row.get("dependencies")
    count = row.get("dependency_count")
    if deps is None:
        if count in (0, "0"):
            return set()
        return None
    if not isinstance(deps, list):
        return None
    if any(not isinstance(d, dict) for d in deps):
        return None
    own = [d for d in deps
           if (d.get("type") or d.get("dependency_type")) != "parent-child"]
    try:
        if count is not None and int(count) != len(own):
            return None
    except (TypeError, ValueError):
        return None
    out = set()
    for d in own:
        kind = d.get("type") or d.get("dependency_type") or ""
        target = d.get("depends_on_id")
        if kind == "blocks" and target:
            out.add(str(target))
    return out


# -- board comparison for ``claunch spec plan`` (claunch-3oipp) ------------ #

#: Board words of a plan's issue and dep actions: what the board already
#: holds of them, read before any write. ``exists`` is :data:`EXISTS`.
NEW = "new"
UNKNOWN = "unknown"


def plan_edges(actions: List[dict]) -> List[tuple]:
    """The dependency edges a plan writes, ``(issue key, blocked_by key)``
    in plan order: one per ``dep`` action. An edge is the unit the board
    comparison (:meth:`BoardView.has_edge`) and a caller that removes an
    edge from the plan work on."""
    return [(a["issue"], a["blocked_by"]) for a in actions if a["do"] == "dep"]


class BoardView:
    """What the board already holds of one spec, read once and never
    written: the issues whose external ref is ``spec:<name>:*`` and the
    ``blocks`` edges of those issues.

    Built by :meth:`read` from a :class:`Backend`'s read methods
    (``find_issues``, ``blockers``) only. A row that carries its edges
    (:func:`row_blockers`) is believed; otherwise the board is asked once
    per issue, and only for an issue a dep action starts from.
    """

    def __init__(self, rows: Dict[str, dict],
                 blockers: Callable[[str], set]) -> None:
        self.rows = rows                # external ref -> board row
        self._by_id = {str(r.get("id")): r for r in rows.values()
                       if isinstance(r, dict) and r.get("id")}
        self._ask = blockers
        self._blockers: Dict[str, set] = {}

    @classmethod
    def read(cls, backend: Backend, doc: dict) -> "BoardView":
        rows = backend.find_issues(f"spec:{doc['name']}")
        return cls(dict(rows), backend.blockers)

    def issue_id(self, act: dict) -> Optional[str]:
        """The board id of a plan ``issue`` action, or None when the board
        has none. An adopted issue (``beads:``) names its id in the plan."""
        if act.get("beads"):
            return str(act["beads"])
        row = self.rows.get(act.get("external_ref") or "")
        return str(row["id"]) if row and row.get("id") else None

    def blockers_of(self, issue_id: str) -> set:
        if issue_id not in self._blockers:
            row = self._by_id.get(issue_id)
            known = row_blockers(row) if row is not None else None
            self._blockers[issue_id] = (
                {str(b) for b in known} if known is not None
                else {str(b) for b in (self._ask(issue_id) or set())})
        return self._blockers[issue_id]

    def has_edge(self, issue_id: Optional[str], on_id: Optional[str]) -> bool:
        """True when the board already has ``issue_id`` blocked by
        ``on_id``. An edge with an end the board lacks is new."""
        if not issue_id or not on_id:
            return False
        return on_id in self.blockers_of(issue_id)


def mark_board(actions: List[dict],
               view: Optional[BoardView]) -> List[dict]:
    """``actions`` with a ``board`` word on each ``issue`` and ``dep``
    action: :data:`NEW` (an import creates it), :data:`EXISTS` (the board
    has it: an issue by its external ref or its ``beads:`` id, an edge by
    the board's ``blocks`` dependency between the two issues), or
    :data:`UNKNOWN` when ``view`` is None (the board could not be read).
    The other actions are returned as they are; nothing is written.

    A dep is ``new`` whenever the board lacks the edge, including when
    both its issues exist. Whether the import then writes it or holds it
    (``kept``/``reconcile``/``warned``, :meth:`Importer.preflight`) is the
    import's decision and not part of this word.
    """
    ids: Dict[str, Optional[str]] = {}
    out: List[dict] = []
    for act in actions:
        if act["do"] == "issue":
            iid = view.issue_id(act) if view is not None else None
            ids[act["key"]] = iid
            word = UNKNOWN if view is None else (EXISTS if iid else NEW)
            out.append({**act, "board": word})
        else:
            out.append(act)
    for i, act in enumerate(out):
        if act["do"] != "dep":
            continue
        if view is None:
            word = UNKNOWN
        else:
            word = EXISTS if view.has_edge(ids.get(act["issue"]),
                                           ids.get(act["blocked_by"])) else NEW
        out[i] = {**act, "board": word}
    return out


def board_summary(actions: List[dict]) -> Dict[str, Dict[str, int]]:
    """Counts of the ``board`` words :func:`mark_board` put on a plan:
    ``{"issues": {"new": n, "exists": m, "unknown": k}, "deps": {...}}``."""
    out = {kind: {NEW: 0, EXISTS: 0, UNKNOWN: 0} for kind in ("issues", "deps")}
    for act in actions:
        kind = {"issue": "issues", "dep": "deps"}.get(act["do"])
        if kind and act.get("board") in out[kind]:
            out[kind][act["board"]] += 1
    return out


def _what(act: dict) -> str:
    for key in ("key", "agent", "issue", "id", "mesh"):
        if act.get(key):
            return str(act[key])
    return ""


def board_dir(doc: dict, default: str = "") -> str:
    """Where the board lives and ``file`` references resolve: the spec's
    registered workspace, or why there is none.

    There is no fallback to the current directory (claunch-e6iew §4). The CLI
    import used to fall through to ``os.getcwd()`` when a spec named no
    workspace, and the web route had already refused the same spec with a 400
    — so the web was closed and the CLI was the way in. A spec has to say
    which workspace it writes to; when it does not, this raises with the two
    ways to say it, and neither surface can drift from the other.

    ``default`` is kept as a parameter only so callers that already resolved
    a directory (the daemon route, after the approval gate registered one)
    can pass it through; a spec with no workspace still refuses without one.
    """
    if not doc.get("workspace"):
        raise workspec.SpecError(
            "this spec names no workspace: register one with "
            "'claunch workspace add DIR' (name it in the spec's "
            "'workspace:') or import it from the dashboard (Fleet page, 명세 import), "
            "where an unregistered name can be approved and registered")
    from .spawn import SpawnDenied, resolve_workspace
    try:
        return resolve_workspace(str(doc["workspace"]))
    except SpawnDenied as exc:
        raise workspec.SpecError(str(exc)) from None


def describe(act: dict) -> str:
    """One dry-run line for ``claunch spec plan``."""
    do = act["do"]
    rest = {k: v for k, v in act.items() if k != "do" and v not in (None, [], "")}
    return f"{do:12} " + " ".join(f"{k}={v}" for k, v in rest.items())


def worktree_keeps_board(doc: dict, base_dir: str) -> bool:
    """:meth:`Importer._worktree_keeps_board` for spec ``doc`` imported in
    ``base_dir`` -- also what a Fleet delegation's members are placed by
    (claunch-rlta1), so a member the scheduler makes later sits where the
    launch would have put it."""
    if not doc.get("workspace"):
        return True
    from . import worktree as worktree_mod
    root = worktree_mod.repo_root(base_dir)
    if root is None:
        return False
    try:
        return Path(base_dir).resolve() == Path(root).resolve()
    except OSError:
        return False


def execute(doc: dict, backend: Backend, *, leader_choice: str = "",
            profile: str = "", base_dir: str = "",
            progress: Optional[Callable[[int, int, Optional[dict], List[dict]], None]] = None,
            cancelled: Optional[Callable[[], bool]] = None,
            drop_edges=()) -> List[dict]:
    """Validate, plan and run. Raises :class:`workspec.SpecError` for an
    invalid spec (nothing written) and :class:`SpecImportError` when a step
    stops the run (what came before it stays, and a rerun continues).

    ``progress`` and ``cancelled`` are :meth:`Importer.run`'s: the dashboard's
    import job (``daemon/spec_api.py``) shows the count and current action and
    stops between actions with :class:`SpecCancelled`. Left out, the run is
    the same as before they existed (the CLI, the milestone queue).

    ``drop_edges`` are a person's ``--drop-edge`` values (claunch-8ue0a):
    those ``blocked_by`` lines are left out of this import
    (:func:`workspec.drop_edges` refuses one the spec does not have), each
    is a ``dropped`` row of the log, and the spec's epic issues get a
    ``DROPPED EDGE:`` comment per edge. The import itself never leaves an
    edge out."""
    doc, dropped = workspec.drop_edges(doc, drop_edges)
    actions = with_dropped(workspec.plan(doc, leader_choice), doc, dropped)
    imp = Importer(doc, backend, profile=profile, base_dir=base_dir)
    try:
        imp.run(actions, progress=progress, cancelled=cancelled)
    except SpecImportError as exc:
        exc.log = imp.log  # type: ignore[attr-defined]
        raise
    return imp.log


#: The comment an import leaves on the spec's epic for each ``--drop-edge``.
DROPPED_MARK = "DROPPED EDGE"


def dropped_comment(doc: dict, edge: tuple) -> str:
    a, b = edge
    return (f"{DROPPED_MARK}: {a} blocked_by {b} — left out of the import of "
            f"work spec {doc['name']} by --drop-edge {a}:{b}")


def with_dropped(actions: List[dict], doc: dict,
                 dropped: List[tuple]) -> List[dict]:
    """``actions`` with the record of the ``dropped`` edges: a ``dropped``
    log row each (:meth:`Importer._do_drop`), placed after the board writes
    so an epic created by this import already has its id, and a comment on
    each epic issue the spec has. A spec without an epic records the edges
    in the log only, and says so."""
    if not dropped:
        return actions
    epics = [str(it["key"]) for it in workspec._list(doc, "issues")
             if isinstance(it, dict) and it.get("type") == "epic"]
    record: List[dict] = []
    for edge in dropped:
        record.append({"do": "drop", "issue": edge[0], "blocked_by": edge[1],
                       "epics": epics})
        for e in epics:
            record.append({"do": "comment", "issue": e,
                           "text": dropped_comment(doc, edge)})
    last = max((i for i, a in enumerate(actions)
                if a["do"] in BULK_ACTIONS), default=-1)
    return actions[:last + 1] + record + actions[last + 1:]
