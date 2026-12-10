"""Fleet presets: a reusable shape of agent tree, expanded into a work spec.

A *fleet preset* names a tree of agent groups -- a root (usually an
``improv-coordinator-v2`` coordinator) and, under it, groups that repeat
``count`` times, each instance carrying its own copy of the groups below it.
The pattern it was made for::

    coordinator (improv-coordinator-v2)
      lead x n   (improv-worker-v2, relation independent)  -- a sub-lead each
        worker x m (improv-worker-v2, relation stacked)    -- under every lead

A preset holds no session, workspace or task. The dashboard's Fleet page
(``#/fleet``) asks for those at launch -- project, workspace, mesh, the
coordinator's opening task, the counts and each member's profile -- and
:func:`expand` turns preset + launch into a **work spec** document
(:mod:`claude_launcher.workspec`). Launching is that spec's import, so a fleet
is checked, previewed and planned by the code that runs ``claunch spec``, and
the same document can be opened in the Fleet page's 명세 import modal to edit by hand.

Board alignment (``issue`` of a group): the root gets an epic from the
opening task (or nothing, with ``issue: none`` on the root: the milestone
preset's scheduler works an epic the spec import already made). ``lane``
gives each instance an issue under its parent's issue
(an epic for a group that holds children), so the board's parent-child tree
mirrors the fleet from the first minute. ``pending`` starts the member with
no issue: its parent creates the real job under its own issue and names it
(``existing-pending``, claunch-5p2j4). ``none`` starts it with no issue at all.

Presets live as YAML files in ``<launcher home>/fleet-presets/<name>.yaml``;
:data:`BUILTIN` ships the one above. A user file of the same name replaces
the built-in. The format is ``docs/fleet.md``.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import yaml

from . import workspec

FLEET_VERSION = 1
#: Agent kinds a group may have: the work spec's.
KINDS = tuple(workspec.KINDS)
#: How a non-root member starts on the board (see the module docstring).
ISSUE_MODES = ("lane", "pending", "none")
#: Upper bounds that keep one launch from flooding the daemon by a typo.
MAX_COUNT = 12
MAX_AGENTS = 40
#: spawn.max_depth's default -- the root is depth 0.
MAX_DEPTH = workspec.MAX_DEPTH

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_PARAM = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
_TOP = {"fleet", "name", "title", "description", "params", "root",
        "inputs", "preflight", "status", "actions"}
_NODE = {"id", "kind", "label", "count", "handle", "workflow", "inputs",
         "issue", "profile", "tier", "model", "task", "task_input", "children",
         "spawn", "max", "prompt_packs"}
#: How a child group's members come to exist (claunch-rlta1). ``lazy``: the
#: launch starts none of them. The group's parent -- the root -- holds a spawn
#: delegation instead: it may make up to ``max`` members of the group's
#: workflow itself, on the profile and model the launch picked, with no
#: approval card each, and end the ones that hold no work
#: (:mod:`claude_launcher.daemon.spawn_delegation`). The person's approval of
#: the launch is the approval of that delegation; the launch preview and its
#: confirmation say so in :func:`delegation_sentence`'s words.
SPAWN_MODES = ("lazy",)
#: How the root starts on the board: an epic from the opening task (``lane``,
#: the default) or no issue (``none``) -- a root whose work already lives on
#: the board, like the milestone scheduler's epic.
ROOT_ISSUE_MODES = ("lane", "none")
_PARAM_KEYS = {"label", "default", "min", "max"}
_HANDLE_VARS = re.compile(r"\{(\w*)\}")

# --- the declaration a preset may carry beside its tree (claunch-85vet) ---
#: An input the preset asks for at launch, beyond the common ones. Its value
#: is a start input of the root's run under the same name, or under ``as``
#: when it names another (the milestone preset's ``epic`` is the scheduler's
#: ``spec``: claunch-dwwyx renamed the field the person sees and kept the run
#: input a running scheduler already reads).
_INPUT_KEYS = {"name", "label", "kind", "required", "candidates", "default", "help", "as"}
INPUT_KINDS = ("text", "choice")
#: Where a ``choice`` input's candidates come from. ``milestone-epics``: the
#: milestone epics (external ref ``spec:<name>:milestone``) on the chosen
#: workspace's board; a candidate's value is the spec name and it carries the
#: epic's recorded ``planner`` block.
CANDIDATE_SOURCES = ("milestone-epics",)
#: A default read off the board: ``{from: planner, key: <planner field>}`` --
#: the planner block of the epic the ``milestone-epics`` input chose.
DEFAULT_FROM = ("planner",)
#: The planner fields a ``milestone-epics`` candidate shows read-only beside
#: the pick (claunch-dwwyx): work values live on the epic, and a Fleet launch
#: only points at it. Label per field, in display order.
PLANNER_SHOWN = (
    ("candidate_test", "병합 후보 시험 명령"),
    ("workspace", "계획 도구 워크스페이스"),
    ("server", "계획 도구 서버"),
    # claunch-2qae0: the workspace's registered directory, not a spec value.
    ("repo", "저장소 (workspace 경로)"),
    ("base_branch", "시작 브랜치"),
    ("integration_branch", "통합 브랜치"),
    # claunch-mrfkg: how the integration branch reaches master, and the
    # engine build after integration. Shown, never a launch input.
    ("landing", "master 반영 모드"),
    ("build_command", "엔진 빌드 명령"),
    # claunch-ih80s: the milestone's size as the planner counted it at import
    # (gds6-szil.24.18): scopes, and the distinct rules they implement. An
    # epic imported before the keys existed has neither -- shown as missing.
    ("scope_count", "범위 수"),
    ("rule_count", "구현할 규칙 수"),
)
#: Preflight checks are kinds the daemon measures itself, not shell commands
#: (claunch-85vet d1: a preset file is anyone's to write, and a command in it
#: would run as the person). ``epic``: the milestone epic of input ``input``
#: is on the board exactly once. ``which``: the executable that starts
#: ``value`` (a command line) resolves -- on PATH, or relative to ``cwd``.
#: ``http``: ``value`` (a URL) answers at all. ``path``: ``value`` exists.
#: ``candidate-test`` (claunch-nb3vu): the milestone has a candidate test --
#: the epic's ``planner.candidate_test`` (then ``which`` on it) or, when that
#: is empty, a ``test`` block in the repository's ``.claunch/pool.yaml`` at the
#: integration/base branch of the chosen workspace's repository (its
#: registered directory, claunch-2qae0) that names a command or a default for
#: some platform (the platform is chosen where integrate runs).
#: ``planner`` (claunch-571cs): the epic's planner server answers a contract
#: GET with the machine token the scheduler will send -- a JSON 2xx, not any
#: answer: a relay's login page (HTTP 200 HTML) or gds6 refusing the token
#: (401) fails, and the detail says which, so a missing token stops the launch
#: instead of the scheduler's first scan (``fleet_preflight.planner_probe``).
#: ``scopes`` (claunch-rlta1): the milestone's ready scopes and its clerk
#: waits by reason, read now -- a launch onto zero ready scopes starts a
#: scheduler with nothing to hand out. ``excluded-globs`` (claunch-rlta1,
#: s1433 msg-994369e0fa4b, the user's case th-6d7a4d m-5603cf8a): the epic's
#: planner records ``excluded_globs`` (``none`` counts) -- without it
#: ``milestone outside`` cannot tell an excluded file from an ordinary one, so
#: it records the edit with a warning that excluded_globs is unset (claunch-5yo74).
#: Both read the board and the planner themselves.
CHECKS = ("epic", "which", "http", "path", "candidate-test", "planner", "scopes",
          "excluded-globs")
#: The checks that read the epic (and its planner) themselves: no value.
_SELF_CHECKS = ("candidate-test", "planner", "scopes", "excluded-globs")
#: What a failed check does to the launch (claunch-2qae0). ``error`` (the
#: default): the launch cannot start. ``warning``: the row is shown failed and
#: the launch starts anyway -- for a value the run can do without at start
#: (the milestone's candidate test is first needed at the first merge).
SEVERITIES = ("error", "warning")
_CHECK_KEYS = {"id", "label", "check", "input", "value", "cwd", "help", "severity"}
#: ``status`` blocks and ``actions`` (claunch-n5fvj draws them). Like the
#: preflight checks they are kinds the daemon carries out itself, not shell
#: commands (85vet d1). A status ``run`` is one of :data:`STATUS_KINDS`:
#: ``milestone`` -- the milestone's scopes (state, worker, branch, design
#: base) read off the board for the ``milestone-epics`` input's spec;
#: ``planner`` -- the panel of that milestone's ``planner.kind`` (gds6: the
#: design runs, read with GETs only). An action ``run`` is ``report <task>``
#: (a person reports that open task of the root session's run ``ok``) or
#: ``select <option>`` (a person picks that option of an open choice there).
#: claunch-rlta1 adds the Fleet management screen: a status ``workers`` (the
#: root's delegated workers, idle/active/parked, and the delegation's room),
#: an action ``input <run input>`` (a person writes that start input of the
#: root run, one whose ``set_by`` names ``user``) and ``reap <lazy group>``
#: (a person ends one worker of that group that holds no open scope).
#: claunch-q2f9b adds ``cap <lazy group>`` (a person sets that group's workers
#: cap, the delegation row's ``max``) and ``attach <lazy group | all>`` (a
#: person gives a launch that has no delegation one -- a launch from before
#: claunch-rlta1 -- and enrols the workers it already made).
_COMMAND_KEYS = {"id", "label", "run", "help"}
STATUS_KINDS = ("milestone", "planner", "workers")
ACTION_VERBS = ("report", "select", "input", "reap", "cap", "attach")
_ACTION_RUN = re.compile(r"^(report|select|input|reap|cap|attach) ([a-z0-9][a-z0-9_.-]{0,47})$")
#: ``attach all``: every lazy group of root that holds no live delegation.
ATTACH_ALL = "all"
#: ``{inputs.<name>}`` and ``{planner.<key>}`` in a check's value or cwd.
PLACEHOLDER = re.compile(r"\{(inputs|planner)\.([a-z][a-z0-9_]*)\}")


class FleetError(Exception):
    """A preset that cannot be read or saved, or a launch that cannot expand."""


DEFAULT_NAME = "coordinator-leads-workers"
MILESTONE_NAME = "milestone"

#: The built-in preset: the coordinator over independent leads, each with
#: stacked workers. ``tests/test_fleet.py`` holds it valid.
BUILTIN: Dict[str, str] = {DEFAULT_NAME: """\
fleet: 1
name: coordinator-leads-workers
title: 코디네이터 → 독립 리드 n → 스택 워커 n×m
description: |
  improv-coordinator-v2가 사용자와 요구를 조율하고, 리드(improv-worker-v2,
  relation independent)마다 lane epic을 맡긴다. 리드는 자기 아래 워커
  (improv-worker-v2, relation stacked)의 결과를 <리드>-stack으로 모아
  리더의 착지 큐에 올린다. 워커는 리드가 일감 이슈를 줄 때까지 대기한다.
params:
  leads: {label: 리드 수, default: 2, min: 1, max: 6}
  workers: {label: 리드당 워커 수, default: 2, min: 0, max: 6}
root:
  id: coord
  kind: coordinator
  label: 코디네이터
  handle: coord
  workflow: improv-coordinator-v2
  children:
    - id: lead
      kind: sub-lead
      label: 리드
      count: leads
      handle: "lead{n}"
      workflow: improv-worker-v2
      inputs: {relation: independent}
      issue: lane
      children:
        - id: w
          kind: worker
          label: 워커
          count: workers
          handle: "{parent}-w{n}"
          workflow: improv-worker-v2
          inputs: {relation: stacked}
          issue: pending
""",
#: The milestone preset (docs/milestone.md): one scheduler for one imported
#: milestone epic, holding a delegation to make up to ``workers`` workers
#: itself (claunch-rlta1: the launch starts the scheduler only). The cap is
#: the ``workers`` param, kept apart from the scheduler's ``concurrency`` run
#: input (the user's decision D1, th-cfea91 m-5cbb8540, option A): a worker
#: parked on a decision-wait or held scope takes no room under concurrency but
#: stays a session, so a cap equal to concurrency would let parked workers
#: block a new one (sz-m1). Default concurrency + 2 -- a param default cannot
#: be computed from a run input, so it is 3 (concurrency's default is 1);
#: at most 6. The boundary (claunch-dwwyx, the user's
#: sentence): a spec holds only the work definition written on the board, and
#: a Fleet launch points at one epic on the board and sets only the running
#: resources. So the one input is the epic (its value the spec name, given to
#: the scheduler as its ``spec`` start input); the candidate test, the
#: planner connection and the branches are read off the epic and shown, never
#: typed here. The root makes no epic, so a launch run again for the same
#: epic works the same milestone.
MILESTONE_NAME: """\
fleet: 1
name: milestone
title: 마일스톤 스케줄러 → 워커(필요할 때)
description: |
  보드의 마일스톤 에픽 하나를 진행한다. 에픽은 고른 workspace 보드의 마일스톤
  에픽(spec:<이름>:milestone) 가운데 고른다. 스케줄러(milestone-scheduler-v2)가 그
  에픽의 범위를 선행 순서대로 워커(milestone-worker-v2)에게 주고, 병합 후보가
  에픽에 기록된 시험을 통과할 때만 통합 브랜치에 넣는다. Fleet 은 에픽과 실행
  자원(워커 상한·프로필)만 정한다. 시험 명령·계획 도구 연결·브랜치는 에픽의 값이고,
  바꾸려면 보드의 에픽을 고친다(claunch milestone planner). 루트는 이슈를 만들지 않는다.
  launch 는 스케줄러만 만든다. 워커는 스케줄러가 배정할 범위가 있을 때 상한까지 직접
  만들고, 일을 쥐지 않은 워커는 정리한다 — 시작 승인이 이 위임을 포함한다(claunch-rlta1).
  verifier(milestone-verify-v2, 하나)는 엔진 빌드 뒤 스케줄러가 직접 만들어 열린 확인 항목을
  실행 확인하게 하고, 확인이 끝나면 끝낸다(claunch-hj97k.3).
params:
  workers: {label: 워커 상한, default: 3, min: 1, max: 6}
inputs:
  - name: epic
    as: spec
    label: 마일스톤 에픽
    required: true
    candidates: milestone-epics
    help: 고른 workspace 보드의 마일스톤 에픽. 없으면 명세를 먼저 import 한다(Fleet 의 「명세 import」)
preflight:
  - id: epic
    label: workspace 보드에서 마일스톤 에픽이 1개 찾아진다
    check: epic
    input: epic
  - id: planner-server
    label: planner.server 가 planner 토큰으로 응답한다(JSON)
    check: planner
  - id: candidate-test
    label: 병합 후보 시험 명령이 있다 (저장소 .claunch/pool.yaml 의 test, 또는 에픽의 candidate_test)
    check: candidate-test
    severity: warning
  - id: scopes
    label: 지금 배정할 수 있는 범위가 있다 (ready 수 · 서기 확인 대기 사유별)
    check: scopes
    severity: warning
  - id: excluded-globs
    label: 에픽 planner 에 excluded_globs(허용 파일 밖 판정 기준)가 기록돼 있다
    check: excluded-globs
    severity: warning
status:
  - id: scopes
    label: 범위 현황
    run: milestone
    help: 범위마다 상태·담당 워커·브랜치·설계 기준 SHA
  - id: planner
    label: 계획 도구(gds6) 설계 진행
    run: planner
    help: 설계 run 의 단계·질문 수. 결정 대기면 설계 진행 화면 링크
  - id: workers
    label: 워커
    run: workers
    help: 스케줄러가 위임으로 만든 워커 — idle(배정 가능)·active(진행 중)·parked(결정 대기·hold 범위를 쥠)와 위임 여유
actions:
  - id: wake
    label: 스케줄러 깨우기
    run: report woke
    help: 다음 재조회(600~3000초 backoff, 완전 보류면 타이머 없음)를 기다리지 않고 지금 쌓인 사건을 처리하게 한다
  - id: stop
    label: 스케줄러 정지
    run: select stop
    help: 배정과 병합을 멈추고 정지를 기록한다. 진행 중 범위와 배정은 그대로 남는다
  - id: concurrency
    label: 동시 진행 범위 수
    run: input concurrency
    help: 결정 대기·hold 범위는 이 수에 들지 않는다. 워커 상한을 넘기면 상한도 함께 올릴지 묻는다
  - id: fail-limit
    label: 범위당 실패 한도
    run: input fail_limit
    help: 워커 실패와 병합 후보 실패를 합친 수가 이 값에 닿으면 범위를 미룬다
  - id: reap
    label: 워커 정리
    run: reap w
    help: 열린 범위를 쥐지 않은 워커만 끝낸다. 결정 대기·hold 범위를 쥔 워커는 그 범위가 풀릴 때까지 남는다
  - id: cap
    label: 워커 상한
    run: cap w
    help: 위임이 승인 카드 없이 만들 수 있는 워커 수(1 이상, 워커 상한 param 의 최대값 이하). 동시 진행보다 낮추면 확인을 묻는다. 살아 있는 워커보다 낮춰도 워커를 끝내지 않고 새 워커만 승인 카드로 간다
  - id: attach
    label: 워커 위임 붙이기
    run: attach all
    help: 위임 없이 launch 된 기록(위임 방식 이전)에 지금 프리셋의 위임을 붙이고, launch 가 만든 워커(부모가 스케줄러인 세션)를 그 위임의 워커로 편입한다. 생길 위임을 보여 주고 확인을 받는다
root:
  id: sched
  kind: coordinator
  label: 스케줄러
  handle: sched
  workflow: milestone-scheduler-v2
  issue: none
  prompt_packs: [beads]
  children:
    - id: w
      kind: worker
      label: 워커
      spawn: lazy
      max: workers
      handle: "w{n}"
      workflow: milestone-worker-v2
      issue: pending
      prompt_packs: [beads]
    - id: v
      kind: worker
      label: verifier
      spawn: lazy
      max: 1
      handle: verify
      workflow: milestone-verify-v2
      issue: pending
      prompt_packs: [beads]
"""}


# --------------------------------------------------------------------------- #
# reading and validating
# --------------------------------------------------------------------------- #

def load(text: str) -> dict:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise FleetError(f"not valid YAML: {exc}") from None
    if not isinstance(doc, dict):
        raise FleetError("a fleet preset must be a mapping")
    return doc


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(doc: dict) -> List[str]:
    """Every problem in ``doc``; an empty list means it can expand."""
    if not isinstance(doc, dict):
        return ["preset: must be a mapping"]
    errs: List[str] = []
    extra = sorted(set(doc) - _TOP)
    if extra:
        errs.append(f"preset: unknown key(s) {', '.join(extra)}")
    if doc.get("fleet") != FLEET_VERSION:
        errs.append(f"fleet: version must be {FLEET_VERSION}")
    if not _SLUG.match(str(doc.get("name") or "")):
        errs.append("name: lowercase slug [a-z0-9-] required (32 chars at most)")
    for key in ("title", "description"):
        if doc.get(key) is not None and not isinstance(doc[key], str):
            errs.append(f"{key}: must be a string")

    params = doc.get("params") or {}
    if not isinstance(params, dict):
        errs.append("params: must be a mapping name -> {label, default, min, max}")
        params = {}
    for name, p in params.items():
        where = f"params.{name}"
        if not _PARAM.match(str(name)):
            errs.append(f"{where}: name must be [a-z][a-z0-9_]*")
        if not isinstance(p, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        bad = sorted(set(p) - _PARAM_KEYS)
        if bad:
            errs.append(f"{where}: unknown key(s) {', '.join(bad)}")
        lo, hi = p.get("min", 0), p.get("max", MAX_COUNT)
        if not (_is_int(p.get("default")) and _is_int(lo) and _is_int(hi)):
            errs.append(f"{where}: default, min and max must be integers")
        elif not 0 <= lo <= p["default"] <= hi <= MAX_COUNT:
            errs.append(f"{where}: needs 0 <= min <= default <= max <= {MAX_COUNT}")

    errs.extend(_declaration_errors(doc))

    root = doc.get("root")
    if not isinstance(root, dict):
        errs.append("root: the tree's root group is required")
        return errs
    ids: set = set()
    known: List[str] = []

    def walk(node, path: str, depth: int, parent_kind: str,
             parent_issue: bool) -> None:
        if not isinstance(node, dict):
            errs.append(f"{path}: must be a mapping")
            return
        nid = str(node.get("id") or "")
        where = f"{path}({nid})" if nid else path
        bad = sorted(set(node) - _NODE)
        if bad:
            errs.append(f"{where}: unknown key(s) {', '.join(bad)}")
        if not _SLUG.match(nid):
            errs.append(f"{where}.id: lowercase slug required")
        elif nid in ids:
            errs.append(f"{where}.id: duplicate group id {nid!r}")
        ids.add(nid)
        for key in ("label", "handle", "workflow", "profile", "tier", "model", "task"):
            if node.get(key) is not None and not isinstance(node[key], str):
                errs.append(f"{where}.{key}: must be a string")
        if node.get("prompt_packs") is not None:
            if not known:
                known.extend(offerable_packs())
            errs.extend(_pack_errors(node, where, known))
        kind = node.get("kind", "worker")
        if kind not in KINDS:
            errs.append(f"{where}.kind: one of {', '.join(KINDS)}")
            kind = "worker"
        if node.get("task_input") is not None:
            if depth:
                errs.append(f"{where}.task_input: only the root has an opening task")
            elif not _PARAM.match(str(node["task_input"])):
                errs.append(f"{where}.task_input: an input name [a-z][a-z0-9_]*")
        if depth == 0:
            if node.get("spawn") is not None or node.get("max") is not None:
                errs.append(f"{where}.spawn: the root is started by the launch itself")
            if node.get("issue", "lane") not in ROOT_ISSUE_MODES:
                errs.append(f"{where}.issue: the root is one of "
                            f"{', '.join(ROOT_ISSUE_MODES)}")
            if kind == "reviewer":
                errs.append(f"{where}.kind: the root cannot be a reviewer")
            if node.get("count") not in (None, 1):
                errs.append(f"{where}.count: the root is one session")
        else:
            if parent_kind not in workspec.HOLDERS:
                errs.append(f"{where}: a {parent_kind} holds no children "
                            f"(only {', '.join(k for k in workspec.HOLDERS if k != 'leader')})")
            if node.get("spawn") is not None:
                errs.extend(_lazy_errors(node, where, depth, params))
            else:
                if node.get("max") is not None:
                    errs.append(f"{where}.max: only a spawn: lazy group has a max")
                count = node.get("count", 1)
                if isinstance(count, str):
                    if count not in params:
                        errs.append(f"{where}.count: unknown param {count!r}")
                elif not (_is_int(count) and 0 <= count <= MAX_COUNT):
                    errs.append(f"{where}.count: an integer 0-{MAX_COUNT} or a param name")
        if depth > MAX_DEPTH:
            errs.append(f"{where}: depth {depth} exceeds spawn.max_depth {MAX_DEPTH}")
        if node.get("inputs") is not None and not isinstance(node["inputs"], dict):
            errs.append(f"{where}.inputs: must be a mapping")
        mode = node.get("issue", "pending" if depth else "lane")
        if depth and mode not in ISSUE_MODES:
            errs.append(f"{where}.issue: one of {', '.join(ISSUE_MODES)}")
        if depth and mode == "lane" and not parent_issue:
            errs.append(f"{where}.issue: lane needs its parent to hold an issue "
                        "(the root, or a lane group)")
        if kind == "reviewer" and depth and mode != "none" and "issue" in node:
            errs.append(f"{where}.issue: a reviewer holds no issue (use none)")
        handle = node.get("handle")
        if isinstance(handle, str):
            for var in _HANDLE_VARS.findall(handle):
                if var not in ("n", "parent", "id"):
                    errs.append(f"{where}.handle: unknown placeholder {{{var}}} "
                                "(use {n}, {parent}, {id})")
        kids = node.get("children") or []
        if not isinstance(kids, list):
            errs.append(f"{where}.children: must be a list")
            return
        holds = mode == "lane"
        for i, child in enumerate(kids):
            walk(child, f"{where}.children[{i}]", depth + 1, kind, holds)

    walk(root, "root", 0, "", True)
    if not errs:
        try:
            n = len(_instances(doc, {})) + sum(d["max"] for d in delegations(doc, {}))
        except FleetError as exc:
            errs.append(str(exc))
        else:
            if n > MAX_AGENTS:
                errs.append(f"root: the defaults start {n} sessions, more than "
                            f"{MAX_AGENTS}")
    return errs


def offerable_packs() -> List[str]:
    """The pack ids a node's ``prompt_packs`` may name (claunch-po8mi): the
    packs claunch ships that an opening may carry -- not the on-demand ones.
    A preset belongs to no workspace, so a pack only a workspace holds is not
    one; such a pack reaches its sessions by the workspace's own delivery."""
    from . import prompt_packs
    return [p.id for p in prompt_packs.catalog() if not p.on_demand]


def _pack_errors(node: dict, where: str, known: List[str]) -> List[str]:
    """The problems of a node's ``prompt_packs`` (claunch-po8mi)."""
    packs = node.get("prompt_packs")
    if packs is None:
        return []
    if not isinstance(packs, list) or not all(isinstance(p, str) for p in packs):
        return [f"{where}.prompt_packs: a list of prompt pack ids"]
    errs: List[str] = []
    unknown = [p for p in packs if p not in known]
    if unknown:
        errs.append(f"{where}.prompt_packs: unknown prompt pack(s) {', '.join(unknown)} "
                    "(the offerable ids are GET /api/prompt-packs' catalog less on_demand_packs)")
    dup = sorted({p for p in packs if packs.count(p) > 1})
    if dup:
        errs.append(f"{where}.prompt_packs: {', '.join(dup)} named twice")
    return errs


def node_packs(node: dict) -> List[str]:
    """A node's ``prompt_packs``, as a list (empty when it names none)."""
    packs = node.get("prompt_packs")
    return [str(p) for p in packs] if isinstance(packs, list) else []


def _lazy_errors(node: dict, where: str, depth: int, params: dict) -> List[str]:
    """The problems of a ``spawn: lazy`` group (claunch-rlta1)."""
    errs: List[str] = []
    if node.get("spawn") not in SPAWN_MODES:
        errs.append(f"{where}.spawn: one of {', '.join(SPAWN_MODES)}")
    if depth != 1:
        errs.append(f"{where}.spawn: a lazy group sits right under the root "
                    "(the root holds the delegation)")
    if "count" in node:
        errs.append(f"{where}.count: a lazy group has no count -- its max is "
                    "how many its parent may make")
    cap = node.get("max")
    if cap is None:
        errs.append(f"{where}.max: required -- a param name or an integer 1-{MAX_COUNT}")
    elif isinstance(cap, str):
        if cap not in params:
            errs.append(f"{where}.max: unknown param {cap!r}")
    elif not (_is_int(cap) and 1 <= cap <= MAX_COUNT):
        errs.append(f"{where}.max: a param name or an integer 1-{MAX_COUNT}")
    if not str(node.get("workflow") or "").strip():
        errs.append(f"{where}.workflow: a lazy group names the workflow it delegates")
    if node.get("children"):
        errs.append(f"{where}.children: a lazy group holds no children")
    if node.get("kind", "worker") == "reviewer":
        errs.append(f"{where}.kind: a reviewer is never delegated")
    return errs


def is_lazy(node: dict) -> bool:
    return isinstance(node, dict) and node.get("spawn") in SPAWN_MODES


def delegations(doc: dict, given: Optional[dict] = None) -> List[dict]:
    """The spawn delegations a launch of ``doc`` carries: one per lazy group,
    ``{group, label, kind, workflow, max, handle, root_workflow, max_param}``.
    ``max`` is the param's value for these counts (the one place the cap is
    read from: the group's ``max``)."""
    params = params_of(doc, given)
    root = doc.get("root") or {}
    out: List[dict] = []
    for node in root.get("children") or []:
        if not is_lazy(node):
            continue
        cap = node.get("max")
        out.append({"group": node["id"], "label": node.get("label") or node["id"],
                    "kind": node.get("kind", "worker"),
                    "workflow": str(node.get("workflow") or ""),
                    "max": params[cap] if isinstance(cap, str) else int(cap or 0),
                    "max_param": cap if isinstance(cap, str) else "",
                    "handle": node.get("handle") or "{id}{n}",
                    "prompt_packs": node_packs(node),
                    "root_workflow": str(root.get("workflow") or
                                         workspec.KINDS[root.get("kind", "worker")][1])})
    return out


def delegation_sentence(row: dict, holder: str = "") -> str:
    """The sentence the launch preview and its confirmation show for one
    delegation: what the person's approval lets the holder do."""
    who = holder or "루트"
    return (f"{who} 는 {row['workflow']} {row.get('label') or row['group']}를 최대 "
            f"{row['max']}개까지 승인 카드 없이 자식으로 만들고, 일을 쥐지 않은 것은 "
            "카드 없이 정리할 수 있다(시작 승인이 이 위임을 포함한다). 다른 워크플로·상한 "
            "초과는 기존 승인 규칙을 따른다.")


def declared_inputs(doc: dict) -> List[dict]:
    """The preset's own inputs (``inputs:``), each normalised: ``kind`` is
    ``choice`` when it has candidates, ``required`` a bool."""
    out: List[dict] = []
    for it in doc.get("inputs") or []:
        if not isinstance(it, dict) or not it.get("name"):
            continue
        row = {"name": str(it["name"]), "label": str(it.get("label") or it["name"]),
               "kind": str(it.get("kind") or ("choice" if it.get("candidates") else "text")),
               "required": bool(it.get("required", False))}
        if it.get("candidates"):
            row["candidates"] = str(it["candidates"])
        if it.get("default") is not None:
            row["default"] = it["default"]
        if it.get("help"):
            row["help"] = str(it["help"])
        if it.get("as") and it["as"] != it["name"]:
            row["as"] = str(it["as"])
        out.append(row)
    return out


def run_input(it: dict) -> str:
    """The root run's start input a declared input fills: its ``as``, else
    its own name."""
    return str(it.get("as") or it["name"])


def normalize_inputs(doc: dict, launch):
    """``launch`` with values given under a declared input's ``as`` (the run
    input's name, which a launch body used before claunch-dwwyx renamed the
    field -- a pending proposal ``{spec: sz-371}``) moved to the input's own
    name. A value already under the name wins; anything else is left for
    :func:`check_launch` to judge."""
    if not isinstance(launch, dict) or not isinstance(launch.get("inputs"), dict):
        return launch
    given = dict(launch["inputs"])
    names = {it["name"] for it in declared_inputs(doc)}
    for it in declared_inputs(doc):
        alias = it.get("as")
        if alias and alias not in names and alias in given:
            value = given.pop(alias)
            if not str(given.get(it["name"]) or "").strip():
                given[it["name"]] = value
    return {**launch, "inputs": given}


def planner_source(doc: dict) -> str:
    """The input whose chosen candidate gives the ``planner`` context
    (the first ``milestone-epics`` input), or ``""``."""
    return next((i["name"] for i in declared_inputs(doc)
                 if i.get("candidates") == "milestone-epics"), "")


def _declaration_errors(doc: dict) -> List[str]:
    errs: List[str] = []
    inputs = doc.get("inputs")
    names: List[str] = []
    if inputs is not None and not isinstance(inputs, list):
        errs.append("inputs: must be a list of {name, label, kind, required, candidates, default}")
        inputs = []
    for i, it in enumerate(inputs or []):
        where = f"inputs[{i}]"
        if not isinstance(it, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        bad = sorted(set(it) - _INPUT_KEYS)
        if bad:
            errs.append(f"{where}: unknown key(s) {', '.join(bad)}")
        name = str(it.get("name") or "")
        if not _PARAM.match(name):
            errs.append(f"{where}.name: an input name [a-z][a-z0-9_]* is required")
        elif name in names:
            errs.append(f"{where}.name: duplicate input {name!r}")
        names.append(name)
        for key in ("label", "help"):
            if it.get(key) is not None and not isinstance(it[key], str):
                errs.append(f"{where}.{key}: must be a string")
        if it.get("as") is not None and not _PARAM.match(str(it["as"])):
            errs.append(f"{where}.as: the root run's input name [a-z][a-z0-9_]*")
        if it.get("required") is not None and not isinstance(it["required"], bool):
            errs.append(f"{where}.required: true or false")
        kind = it.get("kind")
        if kind is not None and kind not in INPUT_KINDS:
            errs.append(f"{where}.kind: one of {', '.join(INPUT_KINDS)}")
        src = it.get("candidates")
        if src is not None and src not in CANDIDATE_SOURCES:
            errs.append(f"{where}.candidates: one of {', '.join(CANDIDATE_SOURCES)}")
        if kind == "choice" and src is None:
            errs.append(f"{where}.candidates: a choice input names where its candidates come from")
        default = it.get("default")
        if isinstance(default, dict):
            if default.get("from") not in DEFAULT_FROM or not _PARAM.match(str(default.get("key") or "")) \
                    or set(default) - {"from", "key"}:
                errs.append(f"{where}.default: a string, or {{from: planner, key: <field>}}")
        elif default is not None and not isinstance(default, str):
            errs.append(f"{where}.default: a string, or {{from: planner, key: <field>}}")
    has_planner = any(isinstance(it, dict) and it.get("candidates") == "milestone-epics"
                      for it in inputs or [])
    for i, it in enumerate(inputs or []):
        if isinstance(it, dict) and isinstance(it.get("default"), dict) and not has_planner:
            errs.append(f"inputs[{i}].default: a planner default needs a "
                        "milestone-epics input to read the planner from")

    def placeholders(where: str, text) -> None:
        if text is None:
            return
        if not isinstance(text, str):
            errs.append(f"{where}: must be a string")
            return
        for scope, key in PLACEHOLDER.findall(text):
            if scope == "inputs" and key not in names:
                errs.append(f"{where}: {{inputs.{key}}} names no declared input")
            if scope == "planner" and not has_planner:
                errs.append(f"{where}: {{planner.{key}}} needs a milestone-epics input")

    checks = doc.get("preflight")
    if checks is not None and not isinstance(checks, list):
        errs.append("preflight: must be a list of {id, label, check, ...}")
        checks = []
    ids: set = set()
    for i, c in enumerate(checks or []):
        where = f"preflight[{i}]"
        if not isinstance(c, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        bad = sorted(set(c) - _CHECK_KEYS)
        if bad:
            errs.append(f"{where}: unknown key(s) {', '.join(bad)}")
        cid = str(c.get("id") or "")
        if not _SLUG.match(cid):
            errs.append(f"{where}.id: lowercase slug required")
        elif cid in ids:
            errs.append(f"{where}.id: duplicate check {cid!r}")
        ids.add(cid)
        kind = c.get("check")
        if kind not in CHECKS:
            errs.append(f"{where}.check: one of {', '.join(CHECKS)} (a preflight is a "
                        "check the daemon makes, not a command)")
        elif kind == "epic":
            if c.get("input") not in names:
                errs.append(f"{where}.input: the declared input that holds the spec name")
        elif kind in _SELF_CHECKS:
            pass  # reads the epic / planner block itself: no value
        elif not isinstance(c.get("value"), str) or not c["value"].strip():
            errs.append(f"{where}.value: required for a {kind} check")
        placeholders(f"{where}.value", c.get("value"))
        placeholders(f"{where}.cwd", c.get("cwd"))
        for key in ("label", "help"):
            if c.get(key) is not None and not isinstance(c[key], str):
                errs.append(f"{where}.{key}: must be a string")
        if c.get("severity") is not None and c["severity"] not in SEVERITIES:
            errs.append(f"{where}.severity: one of {', '.join(SEVERITIES)}")

    lazy_groups = {str(n.get("id")) for n in ((doc.get("root") or {}).get("children") or [])
                   if is_lazy(n)}
    for block in ("status", "actions"):
        rows = doc.get(block)
        if rows is None:
            continue
        if not isinstance(rows, list):
            errs.append(f"{block}: must be a list of {{id, label, run}}")
            continue
        seen: set = set()
        for i, r in enumerate(rows):
            where = f"{block}[{i}]"
            if not isinstance(r, dict):
                errs.append(f"{where}: must be a mapping")
                continue
            bad = sorted(set(r) - _COMMAND_KEYS)
            if bad:
                errs.append(f"{where}: unknown key(s) {', '.join(bad)}")
            rid = str(r.get("id") or "")
            if not _SLUG.match(rid):
                errs.append(f"{where}.id: lowercase slug required")
            elif rid in seen:
                errs.append(f"{where}.id: duplicate {rid!r}")
            seen.add(rid)
            run = r.get("run")
            if block == "status" and run not in STATUS_KINDS:
                errs.append(f"{where}.run: one of {', '.join(STATUS_KINDS)}")
            elif block == "actions" and not (isinstance(run, str) and _ACTION_RUN.match(run)):
                errs.append(f"{where}.run: 'report <task>', 'select <option>', "
                            "'input <run input>', 'reap <lazy group>', 'cap <lazy group>' "
                            "or 'attach <lazy group | all>'")
            elif block == "actions" and action_verb(run)[0] in ("reap", "cap") \
                    and action_verb(run)[1] not in lazy_groups:
                errs.append(f"{where}.run: {action_verb(run)[0]} names a spawn: lazy group "
                            f"of root ({', '.join(sorted(lazy_groups)) or 'none declared'})")
            elif block == "actions" and action_verb(run)[0] == "attach" \
                    and action_verb(run)[1] not in lazy_groups | {ATTACH_ALL}:
                errs.append(f"{where}.run: attach names a spawn: lazy group of root or "
                            f"{ATTACH_ALL!r} ({', '.join(sorted(lazy_groups)) or 'none declared'})")
            elif block == "status" and run == "workers" and not lazy_groups:
                errs.append(f"{where}.run: workers needs a spawn: lazy group under root")
            elif block == "status" and not has_planner:
                errs.append(f"{where}.run: {run} needs a milestone-epics input "
                            "to read the milestone from")
            for key in ("label", "help"):
                if r.get(key) is not None and not isinstance(r[key], str):
                    errs.append(f"{where}.{key}: must be a string")
    return errs


def action_verb(run: str) -> Tuple[str, str]:
    """``("report", "woke")`` for ``"report woke"``; ``("", "")`` otherwise."""
    m = _ACTION_RUN.match(str(run or ""))
    return (m.group(1), m.group(2)) if m else ("", "")


def status_declaration(doc: dict) -> dict:
    """The preset's ``status`` and ``actions`` lists, the well-formed rows only."""
    out: dict = {"status": [], "actions": []}
    for r in doc.get("status") or []:
        if isinstance(r, dict) and r.get("run") in STATUS_KINDS:
            out["status"].append({k: r.get(k) for k in ("id", "label", "run", "help")})
    for r in doc.get("actions") or []:
        if isinstance(r, dict) and action_verb(r.get("run") or "")[0]:
            out["actions"].append({k: r.get(k) for k in ("id", "label", "run", "help")})
    return out


def params_of(doc: dict, given: Optional[dict] = None) -> Dict[str, int]:
    """The launch's counts: each param's default, overridden by ``given``
    (clamped to the param's min..max; a non-integer is refused)."""
    out: Dict[str, int] = {}
    given = given or {}
    for name, p in (doc.get("params") or {}).items():
        value = given.get(name, p.get("default", 0))
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            value = int(value)
        if not _is_int(value):
            raise FleetError(f"param {name}: an integer is required")
        out[name] = max(p.get("min", 0), min(p.get("max", MAX_COUNT), value))
    unknown = sorted(set(given) - set(out))
    if unknown:
        raise FleetError(f"unknown param(s) {', '.join(unknown)}")
    return out


def _default_handle(depth: int) -> str:
    return "{id}" if depth == 0 else "{id}{n}" if depth == 1 else "{parent}-{id}{n}"


def _instances(doc: dict, given: dict) -> List[dict]:
    """The members a launch starts, parents first: each a concrete agent
    with its group, index and parent handle."""
    params = params_of(doc, given)
    out: List[dict] = []
    seen: set = set()

    def walk(node: dict, depth: int, parent: Optional[dict]) -> None:
        count = node.get("count", 1) if depth else 1
        if isinstance(count, str):
            count = params[count]
        for n in range(1, count + 1):
            template = node.get("handle") or _default_handle(depth)
            handle = template.format(n=n, id=node["id"],
                                     parent=parent["handle"] if parent else "")
            if not _SLUG.match(handle):
                raise FleetError(f"group {node['id']}: handle {handle!r} is not a "
                                 "lowercase slug -- fix the handle template")
            if handle in seen:
                raise FleetError(f"group {node['id']}: handle {handle!r} repeats -- "
                                 "put {n} (and {parent} below the first level) in "
                                 "the handle template")
            seen.add(handle)
            me = {"handle": handle, "group": node["id"], "n": n, "depth": depth,
                  "node": node, "parent": parent["handle"] if parent else None}
            out.append(me)
            for child in node.get("children") or []:
                if not is_lazy(child):  # a lazy group starts no member here
                    walk(child, depth + 1, me)

    walk(doc["root"], 0, None)
    return out


def shape(doc: dict, given: Optional[dict] = None) -> List[dict]:
    """The members a valid preset starts for these counts, without a task or
    profiles: what the editor draws while a preset is being written."""
    return [{"handle": m["handle"], "group": m["group"], "n": m["n"],
             "depth": m["depth"], "parent": m["parent"],
             "kind": m["node"].get("kind", "worker"),
             "label": m["node"].get("label") or m["group"],
             "workflow": m["node"].get("workflow")
             or workspec.KINDS[m["node"].get("kind", "worker")][1],
             "relation": str((m["node"].get("inputs") or {}).get("relation") or ""),
             "prompt_packs": node_packs(m["node"]),
             "issue": m["node"].get("issue", "lane") if m["depth"] == 0 else
             ("none" if m["node"].get("kind") == "reviewer"
              else m["node"].get("issue", "pending"))}
            for m in _instances(doc, given or {})]


def groups(doc: dict) -> List[dict]:
    """The preset's groups (one per node, depth-first): the rows a launch's
    per-level profile choice is made on."""
    out: List[dict] = []

    def walk(node: dict, depth: int, parent: str) -> None:
        out.append({"id": node["id"], "depth": depth, "parent": parent,
                    "kind": node.get("kind", "worker"),
                    "label": node.get("label") or node["id"],
                    "count": (node.get("max") if is_lazy(node) else node.get("count", 1))
                    if depth else 1,
                    "lazy": is_lazy(node),
                    "profile": node.get("profile") or "",
                    "tier": node.get("tier") or "", "model": node.get("model") or "",
                    "prompt_packs": node_packs(node)})
        for child in node.get("children") or []:
            walk(child, depth + 1, node["id"])

    walk(doc["root"], 0, "")
    return out


# --------------------------------------------------------------------------- #
# launch inputs: the one definition every launch form reads
# --------------------------------------------------------------------------- #

#: The keys of a launch body (:func:`expand`'s ``launch``) a person or a
#: proposal may give. ``mesh_exists`` is not one: the daemon sets it from
#: the meshes it knows.
LAUNCH_KEYS = ("task", "project", "workspace", "mesh", "name", "prefix",
               "params", "profiles", "models", "default_profile", "inputs")
_TEXT_KEYS = ("task", "project", "workspace", "mesh", "name", "prefix",
              "default_profile")
_MAP_KEYS = ("profiles", "models")


def launch_inputs(doc: dict) -> List[dict]:
    """The inputs a launch of preset ``doc`` asks for, in form order.

    This is the single definition the #/fleet launch tab and a proposal's
    modal render from, and the one :func:`check_launch` holds a launch body
    to (claunch-9t953). Each row has ``key`` (its place in the launch body:
    a top key, or ``params.<name>`` / ``profiles.<group>``), ``kind``
    (``project`` | ``workspace`` | ``mesh`` | ``text`` | ``count`` |
    ``profile``), ``label`` and ``required``; a ``count`` row adds
    ``default``, ``min`` and ``max``, a ``profile`` row its ``group`` and
    ``depth``, the task row the run input its first line fills
    (``task_input``) when the root declares one.
    """
    root = doc.get("root") or {}
    own = declared_inputs(doc)
    rows: List[dict] = [
        {"key": "project", "kind": "project", "label": "Project", "required": False},
        {"key": "workspace", "kind": "workspace", "label": "Workspace", "required": True},
        {"key": "mesh", "kind": "mesh", "label": "Mesh", "required": False},
    ]
    # The preset's own inputs (claunch-85vet): each a start input of the
    # root's run. ``kind`` is the input's (text | choice), ``input`` its name.
    for it in own:
        rows.append({"key": f"inputs.{it['name']}", "input": it["name"],
                     **{k: v for k, v in it.items() if k != "name"}})
    # With its own inputs a preset's opening task may be left empty: the
    # daemon writes one from the inputs (:func:`opening_task`).
    rows.append({"key": "task", "kind": "text", "label": "루트의 오프닝 태스크",
                 "required": not own,
                 **({"task_input": str(root["task_input"])} if root.get("task_input") else {})})
    for name, p in (doc.get("params") or {}).items():
        rows.append({"key": f"params.{name}", "kind": "count",
                     "label": p.get("label") or name, "required": False,
                     "default": p.get("default", 0), "min": p.get("min", 0),
                     "max": p.get("max", MAX_COUNT)})
    rows.append({"key": "default_profile", "kind": "profile",
                 "label": "기본 프로필(루트)", "required": False})
    for g in groups(doc):
        rows.append({"key": f"profiles.{g['id']}", "kind": "profile",
                     "label": g["label"], "required": False,
                     "group": g["id"], "depth": g["depth"]})
    return rows


def check_launch(doc: dict, launch) -> List[str]:
    """Every problem in ``launch`` as a launch of ``doc``, before anything
    expands: unknown keys, wrong types, a missing task, counts out of
    range, a profile for a group the preset does not have. Empty: the body
    has the shape :func:`launch_inputs` declares (whether it expands --
    handles, the root's profile -- is still :func:`expand`'s answer)."""
    if not isinstance(launch, dict):
        return ["launch: must be an object"]
    launch = normalize_inputs(doc, launch) if isinstance(doc, dict) else launch
    errs: List[str] = []
    extra = sorted(set(launch) - set(LAUNCH_KEYS) - {"mesh_exists"})
    if extra:
        errs.append(f"launch: unknown key(s) {', '.join(extra)}")
    for key in _TEXT_KEYS:
        if launch.get(key) is not None and not isinstance(launch[key], str):
            errs.append(f"{key}: must be a string")
    own = declared_inputs(doc) if isinstance(doc, dict) else []
    if not own and not str(launch.get("task") or "").strip():
        errs.append("task: the opening task of the root is required")
    given = launch.get("inputs")
    if given is not None and (not isinstance(given, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in given.items())):
        errs.append("inputs: must be a mapping input name -> text")
        given = {}
    given = given or {}
    known = {i["name"] for i in own}
    for name in sorted(set(given) - known):
        errs.append(f"inputs.{name}: the preset declares no such input")
    for it in own:
        if it["required"] and not str(given.get(it["name"]) or "").strip():
            errs.append(f"inputs.{it['name']}: {it['label']} is required")
    params = launch.get("params")
    if params is not None and not isinstance(params, dict):
        errs.append("params: must be a mapping name -> count")
    elif params:
        declared = doc.get("params") or {}
        for name, value in params.items():
            p = declared.get(name)
            if p is None:
                errs.append(f"params.{name}: the preset has no such param")
                continue
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value)
            if not _is_int(value):
                errs.append(f"params.{name}: an integer is required")
            elif not p.get("min", 0) <= value <= p.get("max", MAX_COUNT):
                errs.append(f"params.{name}: {value} is outside "
                            f"{p.get('min', 0)}..{p.get('max', MAX_COUNT)}")
    group_ids = {g["id"] for g in groups(doc)} if isinstance(doc.get("root"), dict) else set()
    try:
        handles = {m["handle"] for m in _instances(
            doc, params if isinstance(params, dict) and not errs else {})}
    except (FleetError, KeyError, TypeError):
        handles = set()
    for key in _MAP_KEYS:
        value = launch.get(key)
        if value is None:
            continue
        if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            errs.append(f"{key}: must be a mapping group (or member handle) -> name")
            continue
        # A member handle (lead1) is a key too, as expand() reads it.
        for k in value:
            if k not in group_ids and k not in handles:
                errs.append(f"{key}.{k}: the preset has no group or member {k!r}")
    return errs


# --------------------------------------------------------------------------- #
# expansion into a work spec
# --------------------------------------------------------------------------- #

def opening_task(doc: dict, launch: dict) -> str:
    """The root's opening task: the one given, or -- for a preset with its
    own inputs -- one written from them (a line ``<label>: <value>`` each)."""
    task = str(launch.get("task") or "").strip()
    if task:
        return task
    given = launch.get("inputs") or {}
    lines = [f"{it['label']}: {str(given.get(it['name']) or '').strip()}"
             for it in declared_inputs(doc) if str(given.get(it["name"]) or "").strip()]
    if not lines:
        return ""
    return "\n".join([f"{doc.get('title') or doc.get('name')} — "
                      f"{str(given.get(declared_inputs(doc)[0]['name']) or '').strip()}",
                      "", *lines])


def _title_of(task: str, fallback: str) -> str:
    first = next((ln.strip() for ln in (task or "").splitlines() if ln.strip()), "")
    first = first or fallback
    return first if len(first) <= 80 else first[:79] + "…"


def run_name(preset: str, stamp: Optional[float] = None) -> str:
    """A spec name for one launch: ``fleet-<preset>-<MMDDHHMM>``."""
    when = time.strftime("%m%d%H%M", time.localtime(stamp))
    head = preset[: 48 - len("fleet--") - len(when)].rstrip("-")
    return f"fleet-{head}-{when}"


def handle_prefix(launch: dict, attach: bool) -> str:
    """The prefix every member's mesh handle gets. An import reuses the
    session that already holds a handle in the mesh (that is how a rerun
    continues), so in an existing mesh a bare ``coord`` or ``lead1`` could
    adopt somebody else's session. ``launch['prefix']`` names it; empty
    there means none in a new mesh and ``f<MMDDHHMM>`` in an existing one."""
    given = launch.get("prefix")
    if given is not None and str(given).strip():
        p = str(given).strip()
        if not _SLUG.match(p) or len(p) > 16:
            raise FleetError(f"prefix {p!r}: a short lowercase slug (16 chars at most)")
        return p
    return "f" + time.strftime("%m%d%H%M") if attach else ""


TierLookup = Callable[[str], Optional[Tuple[str, str]]]


def expand(doc: dict, launch: dict, *, tiers: Optional[TierLookup] = None) -> dict:
    """Preset ``doc`` + ``launch`` -> ``{"spec": <work spec>, "yaml": <its
    text>, "agents": [<one row per member>]}``.

    ``launch`` keys: ``task`` (the root's opening task, required),
    ``workspace``, ``project``, ``mesh`` (a name; empty: ``spec-<name>``),
    ``mesh_exists`` (attach instead of creating it), ``name`` (the spec's;
    empty: :func:`run_name`), ``params`` (counts), ``profiles`` (group id or
    member handle -> profile; a handle wins over its group), ``models``
    (same keys -> model) and ``default_profile`` (the root's when nothing
    else names one). ``tiers(tier_id)`` answers ``(profile, model)`` for a
    group's ``tier`` -- the daemon passes the ``model_tiers`` resolver.

    A child with no profile chosen inherits its parent's, the way any spawn
    does; only the root must end up with one.
    """
    errs = validate(doc)
    if errs:
        raise FleetError("invalid preset:\n- " + "\n- ".join(errs))
    launch = normalize_inputs(doc, launch)
    task = opening_task(doc, launch)
    if not task:
        raise FleetError("the opening task of the root is required")
    own_inputs = {run_input(it): str((launch.get("inputs") or {}).get(it["name"]) or "").strip()
                  for it in declared_inputs(doc)}
    members = _instances(doc, launch.get("params") or {})
    profiles = {str(k): str(v) for k, v in (launch.get("profiles") or {}).items() if v}
    models = {str(k): str(v) for k, v in (launch.get("models") or {}).items() if v}
    name = str(launch.get("name") or "").strip() or run_name(doc["name"])
    if not workspec._SLUG.match(name):
        raise FleetError(f"name {name!r}: lowercase slug [a-z0-9-] required")
    mesh = str(launch.get("mesh") or "").strip()
    attach = bool(mesh and launch.get("mesh_exists"))
    prefix = handle_prefix(launch, attach)
    title = _title_of(task, doc.get("title") or doc["name"])

    rows: List[dict] = []
    agents: List[dict] = []
    issues: List[dict] = []
    issue_of: Dict[str, str] = {}
    for m in members:
        node = m["node"]
        kind = node.get("kind", "worker")
        tier = node.get("tier") or ""
        tier_profile = tier_model = ""
        if tier and tiers:
            got = tiers(tier)
            if got:
                tier_profile, tier_model = got[0] or "", got[1] or ""
        profile = (profiles.get(m["handle"]) or profiles.get(m["group"])
                   or node.get("profile") or tier_profile
                   or (str(launch.get("default_profile") or "") if m["depth"] == 0 else ""))
        model = (models.get(m["handle"]) or models.get(m["group"])
                 or node.get("model") or tier_model)
        if m["depth"] == 0 and not profile:
            raise FleetError(f"{m['handle']}: the root is a new top-level session "
                             "and needs a profile")
        agent = {"id": m["handle"], "kind": kind,
                 "parent": workspec.TOP if m["depth"] == 0 else m["parent"]}
        if prefix:
            agent["handle"] = f"{prefix}-{m['handle']}"
        if node.get("workflow"):
            agent["workflow"] = node["workflow"]
        if profile:
            agent["profile"] = profile
        if model:
            agent["model"] = model
        if node.get("inputs"):
            agent["inputs"] = dict(node["inputs"])
        if node_packs(node):
            agent["prompt_packs"] = node_packs(node)
        if m["depth"] == 0 and node.get("task_input"):
            # The opening task's first line is a start input of the root's run
            # (the milestone preset: the spec name).
            first = next((ln.strip() for ln in task.splitlines() if ln.strip()), "")
            agent.setdefault("inputs", {})[node["task_input"]] = first
        if m["depth"] == 0:
            # The preset's own inputs, one start input each (claunch-85vet:
            # task_input reads only the first line, so a second value was
            # lost). A declared input wins over the task's first line.
            for key, value in own_inputs.items():
                if value:
                    agent.setdefault("inputs", {})[key] = value
        extra = str(node.get("task") or "").strip()
        if m["depth"] == 0:
            agent["task"] = task + (f"\n\n{extra}" if extra else "")
        elif extra:
            agent["task"] = extra
        mode = (node.get("issue", "lane") if m["depth"] == 0
                else node.get("issue", "pending"))
        if kind == "reviewer":
            mode = "none"
        if mode == "lane":
            key = "root" if m["depth"] == 0 else f"lane-{m['handle']}"
            # An epic is what a holder keeps (the spec allows a sub-lead or
            # a coordinator to hold one); anyone else's lane is a task.
            it = {"key": key,
                  "type": "epic" if kind in ("coordinator", "sub-lead") else "task",
                  "title": title if m["depth"] == 0 else
                  f"[{node.get('label') or m['group']} {m['n']}] {title}",
                  "assignee": m["handle"], "labels": ["fleet"]}
            if m["depth"] == 0:
                it["goal"] = task
            else:
                it["parent"] = issue_of[m["parent"]]
                it["goal"] = (f"{m['handle']}이 맡는 lane이다. 범위와 일감은 "
                              f"부모 {m['parent']}가 이 이슈에 적고 자식 이슈로 "
                              "나눈다. 상위 목표는 부모 이슈에 있다.")
            issues.append(it)
            issue_of[m["handle"]] = key
        elif mode == "pending":
            agent["start_issue"] = "pending"
        agents.append(agent)
        rows.append({"handle": agent.get("handle") or m["handle"], "id": m["handle"],
                     "group": m["group"], "n": m["n"],
                     "depth": m["depth"], "parent": m["parent"], "kind": kind,
                     "label": node.get("label") or m["group"],
                     "workflow": agent.get("workflow") or workspec.KINDS[kind][1],
                     "relation": str((node.get("inputs") or {}).get("relation") or ""),
                     "prompt_packs": node_packs(node),
                     "profile": profile, "model": model,
                     "inherits": not profile and m["depth"] > 0,
                     "tier": tier, "issue": mode,
                     "issue_key": issue_of.get(m["handle"], "")})
    spec: dict = {"spec": workspec.SPEC_VERSION, "name": name, "title": title,
                  "source": {"generator": "claunch fleet", "preset": doc["name"]}}
    if launch.get("workspace"):
        spec["workspace"] = str(launch["workspace"])
    if launch.get("project"):
        spec["project"] = str(launch["project"])
    spec["mesh"] = ({"mode": "attach", "name": mesh} if attach
                    else {"mode": "new", **({"name": mesh} if mesh else {})})
    spec["leader"] = {"mode": "none"}
    spec["agents"] = agents
    spec["issues"] = issues
    problems = workspec.validate(spec)
    if problems:  # a preset validate() let through, expanded into a bad spec
        raise FleetError("the expanded spec does not validate:\n- "
                         + "\n- ".join(problems))
    text = yaml.safe_dump(spec, allow_unicode=True, sort_keys=False, width=100)
    # The lazy groups (claunch-rlta1): no agent in the spec, a delegation the
    # root holds instead, with the placement the launch would have given the
    # members it no longer starts (profile, model, mesh, role, workspace).
    # The daemon records them once the root exists (``fleet_api.launch``).
    dels: List[dict] = []
    nodes = {n["id"]: n for n in doc["root"].get("children") or [] if is_lazy(n)}
    root_handle = (rows[0]["handle"] if rows else "")
    for d in delegations(doc, launch.get("params") or {}):
        node = nodes[d["group"]]
        tier = node.get("tier") or ""
        tier_profile = tier_model = ""
        if tier and tiers:
            got = tiers(tier)
            if got:
                tier_profile, tier_model = got[0] or "", got[1] or ""
        dels.append({**d,
                     "handle": f"{prefix}-{d['handle']}" if prefix else d["handle"],
                     "profile": profiles.get(d["group"]) or node.get("profile") or tier_profile,
                     "model": models.get(d["group"]) or node.get("model") or tier_model,
                     "mesh": workspec.mesh_name(spec),
                     "role": workspec.KINDS[d["kind"]][0],
                     "workspace": str(spec.get("workspace") or ""),
                     "holder_handle": root_handle,
                     "sentence": delegation_sentence(d, root_handle)})
    # name and prefix are echoed: both default from the clock, and a launch
    # that sends them back gets the very document it previewed.
    return {"spec": spec, "yaml": text, "agents": rows, "name": name,
            "prefix": prefix, "delegations": dels}


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def presets_dir() -> Path:
    from . import config
    return config.launcher_home() / "fleet-presets"


def _summary(doc: dict, text: str, source: str) -> dict:
    return {"name": doc.get("name"), "title": doc.get("title") or "",
            "description": doc.get("description") or "", "source": source,
            "params": doc.get("params") or {}, "yaml": text,
            "preflight": [{"id": c.get("id"), "label": c.get("label") or c.get("id"),
                           "check": c.get("check")}
                          for c in doc.get("preflight") or [] if isinstance(c, dict)],
            "errors": validate(doc)}


def list_presets() -> List[dict]:
    """Every preset, built-ins first; a user file named like a built-in
    replaces it (``source: user``, ``overrides: builtin``)."""
    found: Dict[str, dict] = {}
    for name, text in BUILTIN.items():
        found[name] = _summary(load(text), text, "builtin")
    folder = presets_dir()
    if folder.is_dir():
        for path in sorted(folder.glob("*.yaml")):
            try:
                text = path.read_text(encoding="utf-8")
                doc = load(text)
            except (OSError, FleetError) as exc:
                found[path.stem] = {"name": path.stem, "title": "", "description": "",
                                    "source": "user", "params": {}, "yaml": "",
                                    "errors": [str(exc)]}
                continue
            row = _summary(doc, text, "user")
            if path.stem in BUILTIN:
                row["overrides"] = "builtin"
            if doc.get("name") != path.stem:
                row["errors"] = [*row["errors"],
                                 f"name: {doc.get('name')!r} differs from the file name {path.stem!r}"]
            found[path.stem] = row
    return list(found.values())


def get_preset(name: str) -> Tuple[dict, str]:
    for row in list_presets():
        if row["name"] == name:
            if not row["yaml"]:
                raise FleetError("; ".join(row["errors"]) or f"preset {name!r} is unreadable")
            return load(row["yaml"]), row["yaml"]
    raise FleetError(f"no fleet preset named {name!r}")


def save_preset(text: str) -> dict:
    """Validate and write a user preset; answers its summary."""
    doc = load(text)
    errs = validate(doc)
    if errs:
        raise FleetError("invalid preset:\n- " + "\n- ".join(errs))
    folder = presets_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{doc['name']}.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    tmp.replace(path)
    row = _summary(doc, path.read_text(encoding="utf-8"), "user")
    if doc["name"] in BUILTIN:
        row["overrides"] = "builtin"
    return row


def delete_preset(name: str) -> None:
    """Remove a user preset (a built-in comes back if it was overridden)."""
    if not _SLUG.match(name or ""):
        raise FleetError(f"bad preset name {name!r}")
    path = presets_dir() / f"{name}.yaml"
    if not path.is_file():
        raise FleetError(f"no user preset named {name!r}"
                         + (" (a built-in cannot be deleted)" if name in BUILTIN else ""))
    path.unlink()
