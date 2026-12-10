"""The work spec executor (``workspec_import``) against a fake backend.

Covers the example spec end to end (shared and own leader), a rerun that
creates nothing, the attach leader check, and the CLI's dry-run commands.
"""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path

import pytest
import yaml

from claude_launcher import cli_spec, workspec, workspec_import as wi

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / \
    "work-spec.example.yaml"


def example() -> dict:
    return workspec.load(EXAMPLE.read_text(encoding="utf-8"))


class FakeBackend(wi.Backend):
    """An in-memory board and daemon; ``calls`` records every write."""

    def __init__(self) -> None:
        self.issues: dict = {}      # id -> issue
        self.meshes: dict = {}      # name -> {"members": {...}, "links": set, "roles": doc}
        self.calls: list = []
        self.files: set = {"Source/Game/Systems/Sense.h"}
        self.n = 0

    def _w(self, *call):
        self.calls.append(call)

    def find_issues(self, label):
        return {i["external_ref"]: i for i in self.issues.values()
                if label in i["labels"]}

    def create_issue(self, **kw):
        self.n += 1
        iid = f"t-{self.n}"
        self.issues[iid] = {"id": iid, "assignee": None, "deps": [],
                            "comments": [], **kw}
        self._w("create_issue", kw["external_ref"])
        return iid

    def add_dep(self, issue, blocked_by):
        self.issues[issue]["deps"].append(blocked_by)
        self._w("add_dep", issue, blocked_by)

    def comment(self, issue, text):
        self.issues[issue]["comments"].append(text)
        self._w("comment", issue, text)

    def blockers(self, issue):
        return set(self.issues[issue]["deps"])

    def comments(self, issue):
        return list(self.issues[issue]["comments"])

    def assign(self, issue, session):
        self.issues[issue]["assignee"] = session
        self._w("assign", issue, session)

    def assignee(self, issue):
        return str(self.issues[issue].get("assignee") or "")

    def issue_body(self, issue):
        # The fake's issues carry their body under ``description`` (what
        # ``create_issue`` receives), which is what br ``show`` returns.
        return str(self.issues[issue].get("description")
                   or self.issues[issue].get("body") or "")

    def get_mesh(self, mesh):
        m = self.meshes.get(mesh)
        if m is None:
            return None
        return {"members": list(m["members"].values()),
                "member_links": [{"a": a, "b": b, "enabled": True}
                                 for a, b in m["links"]]}

    def create_mesh(self, mesh):
        self.meshes[mesh] = {"members": {}, "links": set(), "roles": None}
        self._w("create_mesh", mesh)

    def get_roles(self, mesh):
        doc = self.meshes[mesh]["roles"]
        return {"custom": doc is not None,
                "yaml": yaml.safe_dump(doc) if doc else ""}

    def put_roles(self, mesh, doc):
        self.meshes[mesh]["roles"] = copy.deepcopy(doc)
        self._w("put_roles", mesh)

    def _add(self, mesh, session, handle, role):
        self.meshes[mesh]["members"][handle] = {
            "handle": handle, "session": session, "role": role,
            "roles": [role], "category": "running"}

    def join(self, mesh, session, handle, role):
        # The daemon joins a session under its own name (claunch-exo1o).
        self._add(mesh, session, session, role)
        self._w("join", mesh, session, session)

    def spawn(self, parent, body):
        self.n += 1
        assert "handle" not in body  # claunch-exo1o: never sent
        name = body.get("name") or f"s-auto{self.n}"
        # Session names are daemon-wide: the manager refuses a taken one,
        # exited records included (daemon/manager._check_name).
        taken = {m["session"] for mesh in self.meshes.values()
                 for m in mesh["members"].values()}
        if name in taken:
            raise wi.SpecImportError(f"session {name!r} already exists")
        self._add(body["mesh"], name, name, body["role"])
        self._w("spawn", parent, copy.deepcopy(body))
        return name

    def connect(self, mesh, a, b):
        self.meshes[mesh]["links"].add((a, b))
        self._w("connect", mesh, a, b)

    def file_exists(self, path):
        return any(path.endswith(f) for f in self.files)


MESH = "spec-night-sense"


def _spawns(fb):
    # Keyed by the spec handle: the session is created as ``<mesh>-<handle>``
    # (claunch-exo1o); a new leader is keyed "leader".
    return {("leader" if c[2].get("role") == "leader"
             else c[2]["name"].removeprefix(c[2]["mesh"] + "-")):
            (c[1], c[2]) for c in fb.calls if c[0] == "spawn"}


def test_shared_import_builds_board_mesh_and_agents(tmp_path):
    fb = FakeBackend()
    # The workspace is a repository root, so its sessions still get their
    # own worktrees (a workspace below a root does not: claunch-1yeul,
    # tests/test_workspec_workspace_cwd.py).
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    log = wi.execute(example(), fb, leader_choice="shared:s29",
                     base_dir=str(tmp_path))
    by_ref = {i["external_ref"]: i for i in fb.issues.values()}
    assert len(by_ref) == 6  # 2 contracts + frame + W1 + W2 + human
    frame, w1, w2 = (by_ref[f"spec:night-sense:{k}"] for k in ("frame", "W1", "W2"))
    human = by_ref["spec:night-sense:human"]
    # epic first, children point at it; deps and the decision comment land
    assert w1["parent"] == frame["id"] and frame["parent"] is None
    assert w2["deps"] == [w1["id"]] and human["deps"] == [w1["id"]]
    assert w2["comments"] == ["BLOCKED: decision impl.night-source"]
    assert human["labels"] == ["spec:night-sense", "human"]
    # bodies: the board's headings, references and contracts filled in
    assert frame["description"].startswith("## 목표\n야간에")
    assert "R2 야간 계수는" in frame["description"]  # epic carries every reference
    assert "## 완료 증거 기준\n- rescan" in w1["description"]
    contract_id = by_ref["spec:night-sense:contract:C.store.night-multiplier"]["id"]
    assert f"C.store.night-multiplier: {contract_id}" in w1["description"]
    assert "## 미결 결정\n- impl.night-source" in w2["description"]
    assert "## 사람 몫\n- Source/AllComponents.h" in human["description"]
    # mesh: created, subrole uploaded as a role whose stance is its prompt
    mesh = fb.meshes["spec-night-sense"]
    assert mesh["roles"]["roles"]["shader"]["stance"].startswith("너는 셰이더")
    # The shared leader joins under its session name, not the spec's
    # ``leader.shared.handle`` (claunch-exo1o).
    assert mesh["members"]["s29"]["session"] == "s29"
    assert "lead" not in mesh["members"]
    # agents: parents first, under the right parent session, with the issue
    sp = _spawns(fb)
    assert list(sp) == ["worker-lead2", "worker-ue1", "worker-sys1", "reviewer-1"]
    assert sp["worker-lead2"][0] == "s29"
    assert sp["worker-ue1"][0] == f"{MESH}-worker-lead2"
    assert sp["worker-lead2"][1]["issue"] == frame["id"]
    assert "stack 서브 런" in sp["worker-lead2"][1]["task"]
    ue1 = sp["worker-ue1"][1]
    assert ue1["subroles"] == ["shader"] and ue1["issue"] == w1["id"]
    # The prompt is the subrole's stance, handed over by the join briefing
    # (claunch-bwukr) — not repeated in the opening task.
    assert "너는 셰이더" not in ue1["task"]
    assert ue1["worktree"] == "spec-night-sense-ue1"
    assert ue1["workspace"] == "shelter-zero"
    rv = sp["reviewer-1"][1]
    # the API's key (no_issue is the MCP tool's and the daemon ignores it)
    assert rv["beads"] is False and "no_issue" not in rv
    assert rv["workflow"] == "-" and "worktree" not in rv
    assert all("beads" not in b for h, (_, b) in sp.items() if h != "reviewer-1")
    assert w1["id"] in rv["task"]
    assert (MESH, f"{MESH}-worker-sys1", f"{MESH}-worker-ue1") in \
        [c[1:] for c in fb.calls if c[0] == "connect"]
    assert all(r["result"] in (wi.CREATED, wi.DONE, wi.SKIPPED) for r in log)


def test_rerun_writes_nothing():
    fb = FakeBackend()
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    before = len(fb.calls)
    log = wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.calls[before:] == []
    assert {r["result"] for r in log} <= {wi.EXISTS, wi.SKIPPED, wi.DONE}
    assert not [r for r in log if r["result"] == wi.DONE and r["do"] != "reference"]


def test_the_same_spec_imports_into_a_second_mesh_without_a_name_clash():
    """Session names are daemon-wide, so an agent is named after its mesh
    too: the same spec (or fleet template -- coord, w1) imported a second
    time into another mesh creates its own sessions instead of a 409, and
    neither import adopts the other's leader (claunch-exo1o review)."""
    fb = FakeBackend()
    wi.execute(example(), fb, leader_choice="own", profile="p1", base_dir="/ws")
    second = example()
    second["mesh"] = {**(second.get("mesh") or {}), "name": "night-b"}
    second.setdefault("leader", {}).setdefault("own", {}).pop("name", None)
    log = wi.execute(second, fb, leader_choice="own", profile="p1",
                     base_dir="/ws")
    spawned = [c[2] for c in fb.calls if c[0] == "spawn"]
    b_names = [b["name"] for b in spawned if b["mesh"] == "night-b"]
    assert "night-b-leader" in b_names
    assert "night-b-worker-ue1" in b_names
    assert not set(b_names) & {b["name"] for b in spawned
                               if b["mesh"] == MESH}
    assert all(r["result"] != wi.EXISTS for r in log if r["do"] == "spawn")


def test_rerun_after_a_stop_continues():
    fb = FakeBackend()
    fb.files = set()  # the file reference is missing: stops before any write
    with pytest.raises(wi.SpecImportError, match="no file"):
        wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.calls == []
    fb.files = {"Source/Game/Systems/Sense.h"}
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert len(fb.issues) == 6


def test_progress_reports_every_action_and_the_growing_log():
    """The dashboard job's count: (done, total, current) around every
    action, with the log as it stands (claunch-9rjap)."""
    seen = []
    log = wi.execute(example(), FakeBackend(), leader_choice="shared:s29",
                     base_dir="/ws",
                     progress=lambda d, t, cur, lg: seen.append(
                         (d, t, cur and cur["do"], len(lg))))
    acts = workspec.plan(example(), "shared:s29")
    total = len(acts)
    assert seen[0] == (0, total, None, 0)
    assert seen[-1] == (total, total, None, len(log))
    starts = [s for s in seen if s[2] is not None]
    # The issue and dep actions are one board step (claunch-g980s): it is
    # reported per board write -- a graph for the contracts, one for the
    # issues and their edges -- at the count of the first of them, and the
    # count then moves past all of them.
    first = next(i for i, a in enumerate(acts) if a["do"] in wi.BULK_ACTIONS)
    board = [s for s in starts if s[2] == "board-write"]
    assert [s[0] for s in board] == [first, first]
    assert [s[0] for s in starts if s[2] != "board-write"] == [
        i for i, a in enumerate(acts) if a["do"] not in wi.BULK_ACTIONS]
    assert all(a[0] <= b[0] and a[3] <= b[3] for a, b in zip(seen, seen[1:]))


def test_cancel_stops_before_the_next_action_and_a_rerun_continues():
    fb = FakeBackend()
    asked = []

    def cancelled():
        asked.append(1)
        return len(asked) > 3      # three actions run, the fourth is not

    with pytest.raises(wi.SpecCancelled, match="after 3 of") as stop:
        wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws",
                   cancelled=cancelled)
    assert isinstance(stop.value, wi.SpecImportError)
    assert len(stop.value.log) == 3
    full = wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    # What the cancelled run made is found, not made again.
    assert len(fb.issues) == 6
    assert all(r["result"] != wi.CREATED for r in full[:3])


def test_own_leader_is_a_top_level_session_and_needs_a_profile():
    with pytest.raises(wi.SpecImportError, match="--profile"):
        wi.execute(example(), FakeBackend(), leader_choice="own", base_dir="/ws")
    fb = FakeBackend()
    wi.execute(example(), fb, leader_choice="own", profile="p1", base_dir="/ws")
    parent, body = _spawns(fb)["leader"]
    assert parent is None and body["profile"] == "p1"
    assert body["name"] == "lead-night-sense" and body["role"] == "leader"
    assert body["workflow"] == "improv-leader" and body["beads"] is False
    assert _spawns(fb)["worker-lead2"][0] == "lead-night-sense"


def test_attach_checks_the_live_leader_before_writing():
    doc = example()
    doc["mesh"] = {"mode": "attach", "name": "team"}
    fb = FakeBackend()
    fb.create_mesh("team")
    fb._add("team", "s29", "boss", "leader")
    fb.calls.clear()
    with pytest.raises(wi.SpecImportError, match="not the leader"):
        wi.execute(doc, fb, leader_choice="shared:s7", base_dir="/ws")
    assert fb.calls == []
    wi.execute(doc, fb, base_dir="/ws")
    assert _spawns(fb)["worker-lead2"][0] == "s29"
    assert "부모: boss" in _spawns(fb)["reviewer-1"][1]["task"]


def test_roles_merge_into_an_existing_custom_set():
    doc = example()
    doc["mesh"] = {"mode": "attach", "name": "team"}
    fb = FakeBackend()
    fb.create_mesh("team")
    fb._add("team", "s29", "boss", "leader")
    fb.meshes["team"]["roles"] = {"version": 1, "roles": {"qa": {"stance": "x"}}}
    wi.execute(doc, fb, base_dir="/ws")
    assert set(fb.meshes["team"]["roles"]["roles"]) == {"qa", "shader"}


def test_cli_check_and_plan(capsys):
    import argparse
    ns = argparse.Namespace(file=str(EXAMPLE), leader="shared:s29", json=False)
    assert cli_spec._cmd_check(ns) == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert cli_spec._cmd_plan(ns) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("reference")
    assert "mesh-join" in out and "session=s29" in out
    ns.leader = ""
    assert cli_spec._cmd_plan(ns) == 2  # leader.mode ask needs a choice
    assert "own or shared" in capsys.readouterr().err


def test_queue_beyond_the_first_issue_is_assigned_once():
    doc = example()
    doc["issues"].append({"key": "W3", "type": "task", "parent": "frame",
                          "priority": 3, "title": "후속", "assignee": "ue1"})
    fb = FakeBackend()
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    w3 = next(i for i in fb.issues.values()
              if i["external_ref"] == "spec:night-sense:W3")
    assert w3["assignee"] == f"{MESH}-worker-ue1"
    assert _spawns(fb)["worker-ue1"][1]["issue"] != w3["id"]  # W1 (P2) first
    before = len(fb.calls)
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.calls[before:] == []


def test_rerun_after_a_stop_mid_board_writes_missing_deps_and_comments_once():
    class Flaky(FakeBackend):
        fail_at = 5  # the 5th create: contracts 2 + frame + W1 exist, W2 fails

        def create_issue(self, **kw):
            if self.n + 1 == self.fail_at:
                self.fail_at = 0
                raise wi.SpecImportError("br create failed")
            return super().create_issue(**kw)

    fb = Flaky()
    with pytest.raises(wi.SpecImportError, match="br create failed"):
        wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert len(fb.issues) == 4
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    by_ref = {i["external_ref"]: i for i in fb.issues.values()}
    w1 = by_ref["spec:night-sense:W1"]["id"]
    assert by_ref["spec:night-sense:W2"]["deps"] == [w1]
    assert by_ref["spec:night-sense:human"]["deps"] == [w1]
    assert by_ref["spec:night-sense:W2"]["comments"] == [
        "BLOCKED: decision impl.night-source"]
    before = len(fb.calls)
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.calls[before:] == []


def test_rerun_after_a_stop_mid_deps_completes_them():
    class Flaky(FakeBackend):
        armed = True

        def add_dep(self, issue, blocked_by):
            if self.armed and self.issues[issue]["external_ref"].endswith(":human"):
                self.armed = False
                raise wi.SpecImportError("dep failed")
            super().add_dep(issue, blocked_by)

    fb = Flaky()
    with pytest.raises(wi.SpecImportError, match="dep failed"):
        wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    by_ref = {i["external_ref"]: i for i in fb.issues.values()}
    w1 = by_ref["spec:night-sense:W1"]["id"]
    assert by_ref["spec:night-sense:W2"]["deps"] == [w1]  # not written twice
    assert by_ref["spec:night-sense:human"]["deps"] == [w1]
    assert len(by_ref["spec:night-sense:W2"]["comments"]) == 1


def test_cli_check_names_the_line_and_preview_shows_the_tree(tmp_path, capsys):
    import argparse
    bad = tmp_path / "bad.yaml"
    bad.write_text(EXAMPLE.read_text(encoding="utf-8").replace(
        "    kind: reviewer", "    kind: reviewr"), encoding="utf-8")
    assert cli_spec._cmd_check(argparse.Namespace(file=str(bad))) == 1
    out = capsys.readouterr().out.splitlines()[0]  # rv1's issue errs too
    assert out.startswith(f"{bad}:") and out.endswith(
        ": agents.rv1.kind: one of sub-lead, worker, reviewer, coordinator")
    line = int(out[len(str(bad)) + 1:].split(":", 1)[0])
    assert "kind: reviewr" in bad.read_text(encoding="utf-8").splitlines()[line - 1]

    ns = argparse.Namespace(file=str(EXAMPLE), json=False)
    assert cli_spec._cmd_preview(ns) == 0
    out = capsys.readouterr().out
    assert "sessions:" in out and "tasks (wave" in out
    assert "      ue1" in out  # depth 2 under lead2
    ns.json = True
    assert cli_spec._cmd_preview(ns) == 0
    import json
    assert json.loads(capsys.readouterr().out)["sessions"][0]["id"] == "leader"
    assert cli_spec._cmd_preview(argparse.Namespace(file=str(bad), json=False)) == 2


def test_contract_checks_survive_into_the_issue_body():
    """A work contract's ``checks`` passes the spec check and reaches the
    created issue's body verbatim, in the ``## 명세 필드`` block next to the
    other contract keys (claunch-982f3)."""
    doc = example()
    w1 = next(i for i in doc["issues"] if i["key"] == "W1")
    w1["contract"]["checks"] = [{"id": "chk.rescan", "run": "rescan"}]
    assert workspec.validate(doc) == []
    body = wi.issue_body(doc, w1, {})
    block = body.split("## 명세 필드\n```yaml\n", 1)[1].split("\n```", 1)[0]
    assert yaml.safe_load(block)["contract"]["checks"] == \
        [{"id": "chk.rescan", "run": "rescan"}]



# ``bd dep list <A> --json`` (bd 1.3.4, default direction) on a scratch board
# where ``bd dep add A B -t blocks`` and ``bd dep add A C -t related`` were
# written: ``id`` is the issue A waits on, the kind is ``dependency_type``,
# and there is no ``depends_on_id`` or ``type`` (claunch-hwtko MEASURED).
# Only the owner fields are neutralised; the shape is the measured row.
BD_DEP_ROW_BLOCKS = {
    "id": "hw-v00", "title": "blocker B", "status": "open", "priority": 2,
    "issue_type": "task", "owner": "someone@example.com",
    "created_at": "2026-11-22T13:56:31Z", "created_by": "someone",
    "updated_at": "2026-11-22T13:56:31Z", "dependency_type": "blocks"}
BD_DEP_ROW_RELATED = {
    "id": "hw-1j7", "title": "related C", "status": "open", "priority": 2,
    "issue_type": "task", "owner": "someone@example.com",
    "created_at": "2026-11-22T13:56:32Z", "created_by": "someone",
    "updated_at": "2026-11-22T13:56:32Z", "dependency_type": "related"}
# The stored-edge shape br printed (and an unresolved bd row looks like).
BR_DEP_ROW_BLOCKS = {"issue_id": "hw-21d", "depends_on_id": "hw-b0r",
                     "type": "blocks"}


def _daemon_backend(rows):
    backend = wi.DaemonBackend.__new__(wi.DaemonBackend)
    seen = []

    def _beads(args):
        seen.append(args)
        return rows
    backend._beads = _beads
    return backend, seen


def test_blockers_reads_the_bd_dep_list_row():
    """The bd row's ``id`` is the issue waited on: it is a blocker when its
    ``dependency_type`` is ``blocks``, and a related row is not."""
    backend, seen = _daemon_backend([BD_DEP_ROW_RELATED, BD_DEP_ROW_BLOCKS])
    assert backend.blockers("hw-21d") == {"hw-v00"}
    assert seen == [["dep", "list", "hw-21d"]]


def test_blockers_still_reads_the_stored_edge_row():
    """A stored edge names the target as ``depends_on_id`` (not its own
    ``issue_id``), and its kind is ``type``."""
    backend, _ = _daemon_backend([BR_DEP_ROW_BLOCKS, "noise", None])
    assert backend.blockers("hw-21d") == {"hw-b0r"}


def test_blockers_of_an_issue_with_no_dependencies_is_empty():
    backend, _ = _daemon_backend(None)
    assert backend.blockers("hw-v00") == set()


class BdShapeBackend(FakeBackend):
    """The fake board, but ``blockers`` is DaemonBackend's reading of what
    ``bd dep list`` prints for the edges the fake holds."""

    def _beads(self, args):
        assert args[:2] == ["dep", "list"]
        return [{**BD_DEP_ROW_BLOCKS, "id": dep}
                for dep in self.issues[args[2]]["deps"]]

    def blockers(self, issue):
        return wi.DaemonBackend.blockers(self, issue)


def test_rerun_on_the_bd_shape_reports_existing_deps_and_adds_none():
    """A rerun over a bd board sees the blocks edges it wrote: every dep
    action is ``exists`` and no ``dep add`` goes out again (claunch-hwtko:
    it used to read an empty set, re-add each edge and report ``done``)."""
    fb = BdShapeBackend()
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    first = [c for c in fb.calls if c[0] == "add_dep"]
    assert first, "the example spec writes at least one blocks edge"
    before = len(fb.calls)
    log = wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert [c for c in fb.calls[before:] if c[0] == "add_dep"] == []
    deps = [r for r in log if r["do"] == "dep"]
    assert deps and {r["result"] for r in deps} == {wi.EXISTS}


def test_an_agents_worktree_words_reach_the_spawn_as_the_api_reads_them(tmp_path):
    """claunch-ouvjx: `auto`/`none` on a child agent travel as typed (the
    spawn field reads them); `none` also stops the automatic
    `spec-<name>-<id>` checkout."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    doc = example()
    for a in doc["agents"]:
        if a["id"] == "ue1":
            a["worktree"] = "Auto"
        if a["id"] == "sys1":
            a["worktree"] = "none"
    fb = FakeBackend()
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir=str(tmp_path))
    sp = _spawns(fb)
    assert sp["worker-ue1"][1]["worktree"] == "auto"
    assert sp["worker-sys1"][1]["worktree"] == "none"


@pytest.mark.parametrize("typed, sent", [("auto", ""), ("none", None), ("top-tree", "top-tree")])
def test_a_top_level_agents_worktree_is_spelled_for_the_create_route(tmp_path, typed, sent):
    """A `parent: none` agent goes to POST /api/sessions, whose body spells
    "a new checkout, name generated" as "" and "none of its own" as no key.
    The spec keeps one vocabulary (auto | none | a name) for both."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    doc = example()
    for a in doc["agents"]:
        if a["id"] == "sys1":
            a["parent"] = "none"
            a["worktree"] = typed
    fb = FakeBackend()
    wi.execute(doc, fb, leader_choice="shared:s29", profile="p",
               base_dir=str(tmp_path))
    parent, body = _spawns(fb)["worker-sys1"]
    assert parent is None
    if sent is None:
        assert "worktree" not in body
    else:
        assert body["worktree"] == sent


# --------------------------------------------------------------------------- #
# the board written in bulk (claunch-g980s)
# --------------------------------------------------------------------------- #

class GraphBackend(FakeBackend):
    """The fake board with the bulk writes ``bd`` has: ``create_graph`` and
    ``add_deps`` are each one call, and all-or-nothing, as ``bd create
    --graph`` and ``bd batch`` are (one dolt transaction each)."""

    fail_graph = False
    fail_batch = False

    def __init__(self) -> None:
        super().__init__()
        self.reads: list = []

    def create_graph(self, nodes, edges):
        self._w("create_graph", [n["key"] for n in nodes],
                copy.deepcopy(edges))
        if self.fail_graph:
            self.fail_graph = False
            raise wi.SpecImportError("graph refused")
        ids = {}
        for n in nodes:
            self.n += 1
            iid = f"t-{self.n}"
            ids[n["key"]] = iid
            parent = ids.get(n.get("parent_key")) or n.get("parent_id")
            self.issues[iid] = {
                "id": iid, "assignee": None, "deps": [], "comments": [],
                "parent": parent,
                **{k: n[k] for k in ("title", "type", "priority", "labels",
                                     "description", "external_ref")}}
        for e in edges:
            src = ids[e["from_key"]] if "from_key" in e else e["from_id"]
            dst = ids[e["to_key"]] if "to_key" in e else e["to_id"]
            self.issues[src]["deps"].append(dst)
        return ids

    def add_deps(self, pairs):
        self._w("add_deps", list(pairs))
        if self.fail_batch:
            self.fail_batch = False
            raise wi.SpecImportError("batch refused")
        for a, b in pairs:
            self.issues[a]["deps"].append(b)

    def create_issue(self, **kw):  # pragma: no cover - must not be reached
        raise AssertionError("a one-at-a-time create on the bulk path")

    def add_dep(self, issue, blocked_by):  # pragma: no cover
        raise AssertionError("a one-at-a-time dep add on the bulk path")

    def blockers(self, issue):
        self.reads.append(("blockers", issue))
        return super().blockers(issue)

    def comments(self, issue):
        self.reads.append(("comments", issue))
        return super().comments(issue)


def test_a_first_import_writes_the_board_in_two_graph_calls():
    """Contracts first (an issue body names their ids), then every issue
    with its parent and its blocks edges: no per-issue create, no per-edge
    dep add, and no read of edges or comments on issues just made."""
    fb = GraphBackend()
    log = wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    graphs = [c for c in fb.calls if c[0] == "create_graph"]
    assert [c[1] for c in graphs] == [
        ["contract:C.store.night-multiplier", "contract:C.seam.sense-update"],
        ["frame", "W1", "W2", "human"]]
    assert graphs[0][2] == []
    assert graphs[1][2] == [{"from_key": "W2", "to_key": "W1"},
                            {"from_key": "human", "to_key": "W1"}]
    assert not [c for c in fb.calls if c[0] == "add_deps"]
    assert fb.reads == []
    by_ref = {i["external_ref"]: i for i in fb.issues.values()}
    frame = by_ref["spec:night-sense:frame"]["id"]
    w1 = by_ref["spec:night-sense:W1"]
    assert w1["parent"] == frame
    assert by_ref["spec:night-sense:W2"]["deps"] == [w1["id"]]
    # The body was composed after the contracts had ids.
    c_id = by_ref["spec:night-sense:contract:C.store.night-multiplier"]["id"]
    assert any(f": {c_id}" in i["description"] for i in fb.issues.values()
               if not i["external_ref"].split(":")[-2] == "contract")
    # The log still has one line per plan action, in plan order.
    board = [r for r in log if r["do"] in ("issue", "dep")]
    assert [r["result"] for r in board] == [wi.CREATED] * 6 + [wi.DONE] * 2
    # The decision comment on a fresh issue is written without a read.
    assert by_ref["spec:night-sense:W2"]["comments"] == [
        "BLOCKED: decision impl.night-source"]
    before = len(fb.calls)
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.calls[before:] == []


def test_a_refused_graph_leaves_nothing_and_a_rerun_makes_it_all():
    """``bd create --graph`` is one transaction: a refusal writes no issue,
    so the error comes with nothing half-made and the rerun starts over."""
    fb = GraphBackend()
    fb.fail_graph = True
    with pytest.raises(wi.SpecImportError, match="graph refused"):
        wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert fb.issues == {}
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert len(fb.issues) == 6


def test_a_new_edge_on_an_existing_issue_goes_in_one_batch():
    """A rerun whose spec gained blockers on issues already on the board:
    the edges are checked against the board once per issue and written
    together in one ``bd batch``."""
    fb = GraphBackend()
    doc = example()
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    for it in doc["issues"]:
        if it["key"] == "human":
            it["blocked_by"] = ["W1", "W2"]
        if it["key"] == "W2":
            it["blocked_by"] = ["W1", "frame"]
    fb.reads.clear()
    before = len(fb.calls)
    log = wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    by_ref = {i["external_ref"]: i["id"] for i in fb.issues.values()}
    ref = lambda k: by_ref[f"spec:night-sense:{k}"]  # noqa: E731
    writes = [c for c in fb.calls[before:]
              if c[0] in ("create_graph", "add_deps")]
    assert writes == [("add_deps", [(ref("W2"), ref("frame")),
                                    (ref("human"), ref("W2"))])]
    deps = {(r["what"], r["result"]) for r in log if r["do"] == "dep"}
    assert ("W2", wi.EXISTS) in deps and ("W2", wi.DONE) in deps
    # Preflight reads each existing issue's edges once; the dep step uses
    # that reading instead of asking again.
    blocker_reads = [r for r in fb.reads if r[0] == "blockers"]
    assert len(blocker_reads) == len(set(blocker_reads)) == 6


def test_a_refused_batch_keeps_the_issues_and_a_rerun_adds_the_edges():
    fb = GraphBackend()
    doc = example()
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    for it in doc["issues"]:
        if it["key"] == "human":
            it["blocked_by"] = ["W1", "W2"]
    fb.fail_batch = True
    with pytest.raises(wi.SpecImportError, match="batch refused"):
        wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    wi.execute(doc, fb, leader_choice="shared:s29", base_dir="/ws")
    by_ref = {i["external_ref"]: i for i in fb.issues.values()}
    assert sorted(by_ref["spec:night-sense:human"]["deps"]) == sorted(
        [by_ref["spec:night-sense:W1"]["id"],
         by_ref["spec:night-sense:W2"]["id"]])


def test_the_daemon_backend_sends_one_graph_and_one_batch(tmp_path,
                                                          monkeypatch):
    """The argv and file contents ``claunch beads`` receives: ``create
    --graph <plan.json>`` with ``*_key``/``*_id`` edges of type blocks, and
    ``batch -f <ops>`` with one ``dep add`` line per edge. Each file is the
    call's own, under the session scratch directory, and gone after."""
    tmp_path = tmp_path / "scratch"
    tmp_path.mkdir()
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    backend = wi.DaemonBackend.__new__(wi.DaemonBackend)
    seen = []

    def _beads(args):
        path = Path(args[-1])
        assert path.parent == tmp_path
        seen.append((args[:-1], path.read_text(encoding="utf-8")))
        if args[0] == "create":
            return {"ids": {"a": "x-1", "b": "x-2"}, "schema_version": 1}
        return {"status": "ok"}
    backend._beads = _beads
    ids = backend.create_graph(
        [{"key": "a", "title": "A", "type": "epic", "priority": 1,
          "labels": ["spec:s"], "description": "본문", "external_ref": "spec:s:a"},
         {"key": "b", "title": "B", "type": "task", "priority": 2,
          "labels": ["spec:s"], "description": "", "external_ref": "spec:s:b",
          "parent_key": "a"}],
        [{"from_key": "b", "to_key": "a"}, {"from_key": "b", "to_id": "x-0"}])
    assert ids == {"a": "x-1", "b": "x-2"}
    backend.add_deps([("x-2", "x-0"), ("x-1", "x-0")])
    (g_args, g_text), (b_args, b_text) = seen
    assert g_args == ["create", "--graph"]
    plan = __import__("json").loads(g_text)
    assert plan["nodes"][0]["description"] == "본문"
    assert "description" not in plan["nodes"][1]  # bd: empty is no field
    assert plan["nodes"][1]["parent_key"] == "a"
    assert plan["edges"] == [
        {"from_key": "b", "to_key": "a", "type": "blocks"},
        {"from_key": "b", "to_id": "x-0", "type": "blocks"}]
    assert b_args == ["batch", "-f"]
    assert b_text == "dep add x-2 x-0 blocks\ndep add x-1 x-0 blocks\n"
    assert list(tmp_path.iterdir()) == []
    backend.add_deps([])
    assert len(seen) == 2  # nothing to write is no call


def test_a_graph_answer_missing_an_id_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path))
    backend = wi.DaemonBackend.__new__(wi.DaemonBackend)
    backend._beads = lambda args: {"ids": {"a": "x-1"}}
    with pytest.raises(wi.SpecImportError, match="without an id for b"):
        backend.create_graph(
            [{"key": k, "title": k, "type": "task", "priority": 2,
              "labels": [], "description": "d", "external_ref": f"r:{k}"}
             for k in ("a", "b")], [])


# The row ``bd list --json`` (1.3.4) prints for an issue with edges: the
# stored edges ride on it, and ``dependency_count`` leaves the parent-child
# edge out (measured on a scratch board, claunch-g980s).
BD_LIST_ROW = {
    "id": "m-2j0", "external_ref": "spec:s:a", "status": "open",
    "dependency_count": 1,
    "dependencies": [
        {"issue_id": "m-2j0", "depends_on_id": "m-6pe", "type": "blocks"},
        {"issue_id": "m-2j0", "depends_on_id": "m-6d1",
         "type": "parent-child"}]}


def test_a_listing_row_that_carries_its_edges_answers_for_them():
    assert wi.row_blockers(BD_LIST_ROW) == {"m-6pe"}
    assert wi.row_blockers({"id": "x", "dependency_count": 0}) == set()
    # A child with no blockers: its only edge is the parent's, uncounted.
    assert wi.row_blockers({"id": "x", "dependency_count": 0, "dependencies": [
        BD_LIST_ROW["dependencies"][1]]}) == set()


@pytest.mark.parametrize("row", [
    {"id": "x"},                                     # br: says nothing
    {"id": "x", "dependency_count": 2,
     "dependencies": BD_LIST_ROW["dependencies"]},   # disagrees: not believed
    {"id": "x", "dependencies": "?"},
])
def test_a_row_that_cannot_say_sends_the_caller_to_the_board(row):
    assert wi.row_blockers(row) is None


def test_a_rerun_reads_existing_edges_off_the_listing_not_per_issue():
    """Preflight takes the edges ``bd list`` already printed: a rerun of a
    229-issue spec made 229 ``dep list`` calls before (claunch-g980s)."""
    class Listing(GraphBackend):
        def find_issues(self, label):
            rows = super().find_issues(label)
            return {ref: {**r, "dependency_count": len(r["deps"]),
                          "dependencies": [
                              {"issue_id": r["id"], "depends_on_id": d,
                               "type": "blocks"} for d in r["deps"]]}
                    for ref, r in rows.items()}

    fb = Listing()
    wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    fb.reads.clear()
    before = len(fb.calls)
    log = wi.execute(example(), fb, leader_choice="shared:s29", base_dir="/ws")
    assert [r for r in fb.reads if r[0] == "blockers"] == []
    assert fb.calls[before:] == []
    assert {r["result"] for r in log if r["do"] == "dep"} == {wi.EXISTS}


# -- spec plan: what the board already holds (claunch-3oipp) --------------- #

TAG = "spec:night-sense"


def _board(fb: FakeBackend, keys, deps=()):
    """Put the example spec's ``keys`` on the fake board (as an earlier
    import left them) with ``deps`` = [(issue key, blocked_by key)]."""
    ids = {}
    for k in keys:
        iid = f"b-{k}"
        ids[k] = iid
        fb.issues[iid] = {"id": iid, "external_ref": f"{TAG}:{k}",
                          "labels": [TAG], "deps": [], "comments": []}
    for k, on in deps:
        fb.issues[ids[k]]["deps"].append(ids[on])
    return ids


def _marked(fb):
    acts = workspec.plan(example(), "shared:s29")
    marked = wi.mark_board(acts, wi.BoardView.read(fb, example()))
    issues = {a["key"]: a["board"] for a in marked if a["do"] == "issue"}
    deps = {(a["issue"], a["blocked_by"]): a["board"]
            for a in marked if a["do"] == "dep"}
    return issues, deps, marked


def test_plan_marks_each_issue_and_edge_new_or_existing():
    fb = FakeBackend()
    _board(fb, ["frame", "W1", "W2"], deps=[("W2", "W1")])
    issues, deps, marked = _marked(fb)
    assert issues == {"contract:C.store.night-multiplier": "new",
                      "contract:C.seam.sense-update": "new",
                      "frame": "exists", "W1": "exists", "W2": "exists",
                      "human": "new"}
    assert deps == {("W2", "W1"): "exists", ("human", "W1"): "new"}
    # Only issue and dep actions carry the word.
    assert all("board" not in a for a in marked
               if a["do"] not in ("issue", "dep"))
    assert wi.board_summary(marked) == {
        "issues": {"new": 3, "exists": 3, "unknown": 0},
        "deps": {"new": 1, "exists": 1, "unknown": 0}}


def test_an_edge_between_two_existing_issues_is_new():
    fb = FakeBackend()
    _board(fb, ["frame", "W1", "W2", "human"])  # no edges on the board
    issues, deps, _ = _marked(fb)
    assert issues["W1"] == issues["W2"] == "exists"
    assert deps[("W2", "W1")] == "new"
    assert deps[("human", "W1")] == "new"


def test_an_edge_to_an_issue_the_board_lacks_is_new_with_the_issue():
    fb = FakeBackend()
    _board(fb, ["frame", "W2", "human"])  # W1 is not on the board
    issues, deps, _ = _marked(fb)
    assert issues["W1"] == "new"
    assert deps[("W2", "W1")] == "new"
    assert deps[("human", "W1")] == "new"


def test_an_adopted_issue_exists_by_its_id():
    doc = example()
    w1 = next(i for i in doc["issues"] if i["key"] == "W1")
    w1["beads"] = "x-77"
    for k in ("fingerprint",):
        w1.pop(k, None)
    fb = FakeBackend()
    ids = _board(fb, ["W2"])
    fb.issues["x-77"] = {"id": "x-77", "external_ref": "", "labels": [],
                         "deps": [], "comments": []}
    fb.issues[ids["W2"]]["deps"].append("x-77")
    acts = workspec.plan(doc, "shared:s29")
    marked = wi.mark_board(acts, wi.BoardView.read(fb, doc))
    assert next(a for a in marked if a.get("key") == "W1")["board"] == "exists"
    assert next(a for a in marked if a["do"] == "dep"
                and a["issue"] == "W2")["board"] == "exists"


def test_edges_carried_on_the_listing_row_are_believed():
    fb = FakeBackend()
    ids = _board(fb, ["W1", "W2"])
    fb.issues[ids["W2"]].update(
        dependencies=[{"issue_id": ids["W2"], "depends_on_id": ids["W1"],
                       "type": "blocks"}], dependency_count=1)

    def no_ask(issue):  # pragma: no cover - must not be reached
        pytest.fail(f"asked the board for {issue}'s blockers")
    fb.blockers = no_ask
    _, deps, _ = _marked(fb)
    assert deps[("W2", "W1")] == "exists"


def test_plan_edges_lists_one_edge_per_dep_action():
    acts = workspec.plan(example(), "shared:s29")
    assert wi.plan_edges(acts) == [("W2", "W1"), ("human", "W1")]


def _plan_args(**kw):
    import argparse
    return argparse.Namespace(**{"file": str(EXAMPLE), "leader": "shared:s29",
                                 "json": False, "diff": False, **kw})


class ReadOnlyBackend(FakeBackend):
    """A board that fails the test on any write."""

    def _w(self, *call):
        pytest.fail(f"spec plan wrote to the board or daemon: {call}")

    def create_graph(self, nodes, edges):
        pytest.fail("spec plan called create_graph")

    def add_deps(self, pairs):
        pytest.fail("spec plan called add_deps")


@pytest.fixture
def board(monkeypatch):
    fb = ReadOnlyBackend()
    monkeypatch.setattr(cli_spec, "_board_backend", lambda doc: fb)
    return fb


def test_cli_plan_marks_lines_and_writes_nothing(board, capsys):
    _board(board, ["frame", "W1", "W2"], deps=[("W2", "W1")])
    assert cli_spec._cmd_plan(_plan_args()) == 0
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith("issue") and "key=W1 " in line
               and line.endswith("board=exists") for line in out)
    assert any(line.startswith("dep") and "issue=human" in line
               and line.endswith("board=new") for line in out)
    assert any(line.startswith("mesh-join") for line in out)
    assert board.calls == []


def test_cli_plan_diff_prints_only_new_lines_and_the_count(board, capsys):
    _board(board, ["frame", "W1", "W2"], deps=[("W2", "W1")])
    assert cli_spec._cmd_plan(_plan_args(diff=True)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == ("new: 3 issue(s), 1 dependency edge(s); "
                       "exists: 3 issue(s), 1 dependency edge(s)")
    body = out[:-1]
    assert len(body) == 4 and all(line.endswith("board=new") for line in body)
    assert not any("key=W1 " in line for line in body)
    assert any("issue=human" in line for line in body)
    assert board.calls == []


def test_cli_plan_json_carries_the_board_word(board, capsys):
    _board(board, ["frame", "W1", "W2"], deps=[("W2", "W1")])
    import json
    assert cli_spec._cmd_plan(_plan_args(json=True)) == 0
    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list)
    assert {r["board"] for r in rows if r["do"] in ("issue", "dep")} == \
        {"new", "exists"}
    assert cli_spec._cmd_plan(_plan_args(json=True, diff=True)) == 0
    body = json.loads(capsys.readouterr().out)
    assert [a["board"] for a in body["actions"]] == ["new"] * 4
    assert body["summary"]["issues"] == {"new": 3, "exists": 3, "unknown": 0}
    assert body["summary"]["deps"] == {"new": 1, "exists": 1, "unknown": 0}
    assert board.calls == []


def test_cli_plan_without_the_board_marks_unknown_and_diff_exits_4(
        monkeypatch, capsys):
    def unread(doc):
        raise workspec.SpecError("this spec names no workspace")
    monkeypatch.setattr(cli_spec, "_board_backend", unread)
    assert cli_spec._cmd_plan(_plan_args()) == 0
    cap = capsys.readouterr()
    assert "board was not read" in cap.err and "names no workspace" in cap.err
    marked = [line for line in cap.out.splitlines()
              if line.startswith(("issue", "dep"))]
    assert marked and all(line.endswith("board=unknown") for line in marked)
    assert cli_spec._cmd_plan(_plan_args(diff=True)) == cli_spec.EXIT_BOARD_UNREAD == 4
    assert "--diff needs the board" in capsys.readouterr().err
