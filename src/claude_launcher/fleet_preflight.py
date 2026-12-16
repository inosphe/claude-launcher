"""What a Fleet preset's own declaration asks of the world (claunch-85vet):
the candidates of its ``choice`` inputs and its preflight checks.

A preset (:mod:`claude_launcher.fleet`) may declare ``inputs`` -- a value it
needs beyond the common launch fields, possibly picked from candidates on the
chosen workspace's board -- and ``preflight`` checks the launch must pass
before anything is made. This module answers both against a board and the
local machine; the daemon's ``/api/fleet/inputs``, ``/api/fleet/preflight``
and ``/api/fleet/launch`` call it, and the #/fleet launch tab and a
proposal's modal draw what it returns.

A check is one of :data:`fleet.CHECKS`, measured here. There is no check that
runs a command from the preset: a preset file is anyone's to write, and the
daemon would run it as the person.

The board is anything with :class:`milestone.CliBoard`'s ``run`` /
``list_label`` / ``show``; tests pass a fake.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

import yaml

from . import (fleet, milestone, planner_http, planner_token, pool_setup, request_context,
               tls, workspec, workspec_import)

_EPIC_REF = re.compile(r"^spec:(.+):" + re.escape(workspec.MILESTONE_KEY) + r"$")
#: Seconds the ``http`` check waits for an answer.
HTTP_TIMEOUT = 3.0

#: Whether this host is Windows. Tests patch this seam instead of ``os.name``:
#: changing ``os.name`` makes :class:`pathlib.Path` build the other platform's
#: concrete class, which raises on this host.
IS_WINDOWS = os.name == "nt"

HttpProbe = Callable[[str], Tuple[bool, str]]
#: The ``planner`` check's request: the epic's planner block in, ``(ok,
#: detail)`` out (:func:`planner_probe`; tests pass a fake).
PlannerProbe = Callable[[dict], Tuple[bool, str]]


def _rows(data) -> List[dict]:
    return milestone._rows(data)


def milestone_epics(board) -> List[dict]:
    """The milestone epics on ``board`` that are not closed, as candidates:
    ``value`` (the spec name), ``label``, ``issue`` and the epic's recorded
    ``planner`` block (``{}`` when it records none readable)."""
    out: List[dict] = []
    for row in _rows(board.run(["list", "--type", "epic", "--limit", "0"])):
        m = _EPIC_REF.match(str(row.get("external_ref") or ""))
        if not m or row.get("status") == "closed":
            continue
        try:
            planner = milestone.planner_of(board, row["id"])
        except milestone.MilestoneError:
            planner = {}
        title = str(row.get("title") or "")
        out.append({"value": m.group(1), "issue": row.get("id"),
                    "label": f"{m.group(1)} — {title}" if title else m.group(1),
                    "planner": planner})
    return sorted(out, key=lambda c: c["value"])


SOURCES = {"milestone-epics": milestone_epics}


def _shown_value(value) -> str:
    """A planner value as the epic manager's field shows it: ``""`` for
    none, the text for a scalar, flow YAML for a list or mapping (a value
    left as shown is not sent back, so this is read-only formatting)."""
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return yaml.safe_dump(value, default_flow_style=True, allow_unicode=True).strip()
    return str(value)


def epic_rows(board) -> List[dict]:
    """The open milestone epics on ``board`` for the Fleet page's epic
    manager (claunch-ej2vw), sorted by spec name. Per epic: ``spec`` (the
    spec name ``claunch milestone planner`` takes), ``issue``, ``title``,
    ``status``, ``planner`` -- one value per :data:`milestone.PLANNER_EDITABLE`
    key, ``""`` when the epic records none -- ``planner_error`` (the epic
    records no readable planner block, so nothing can be changed), and the
    counts of its children (``children``, ``open_children``) the close
    confirmation names. One epic that cannot be read is that row's
    ``planner_error``, not the list's."""
    out: List[dict] = []
    for row in _rows(board.run(["list", "--type", "epic", "--limit", "0"])):
        m = _EPIC_REF.match(str(row.get("external_ref") or ""))
        if not m or row.get("status") == "closed":
            continue
        error = ""
        try:
            shown = board.show(row["id"])
        except milestone.MilestoneError as exc:
            shown, error = {}, str(exc)
        rec = workspec_import.recorded_planner(shown.get("description") or "")
        if not error and not isinstance(rec, dict):
            error = f"{row['id']}: the epic records no readable planner block"
        planner = rec if isinstance(rec, dict) else {}
        kids = [d for d in shown.get("dependents") or []
                if d.get("dependency_type") == "parent-child"]
        out.append({
            "spec": m.group(1), "issue": row.get("id"),
            "title": str(row.get("title") or ""), "status": str(row.get("status") or ""),
            "planner": {k: _shown_value(planner.get(k)) for k in milestone.PLANNER_EDITABLE},
            "planner_error": error,
            "children": len(kids),
            "open_children": sum(1 for d in kids if d.get("status") != "closed"),
        })
    return sorted(out, key=lambda r: r["spec"])


def defaults_of(doc: dict, planner: dict) -> Dict[str, str]:
    """The input values a candidate's planner fills: one per input whose
    ``default`` is ``{from: planner, key}`` and the planner has that key."""
    out: Dict[str, str] = {}
    for it in fleet.declared_inputs(doc):
        d = it.get("default")
        if isinstance(d, dict) and d.get("from") == "planner":
            value = (planner or {}).get(d.get("key"))
            if value is not None and str(value).strip():
                out[it["name"]] = str(value)
        elif isinstance(d, str) and d.strip():
            out[it["name"]] = d
    return out


def summary_of(planner: dict) -> List[dict]:
    """The epic's work values a pick shows read-only (claunch-dwwyx):
    ``{key, label, value}`` per :data:`fleet.PLANNER_SHOWN` field, ``value``
    ``""`` when the epic records none -- shown as missing, not hidden, so a
    person sees what the launch will read before it is made."""
    planner = planner or {}
    # ``None`` is the only absent value: a count of 0 (a milestone of no
    # scope, claunch-ih80s) is shown as 0, not as missing.
    out = [{"key": key, "label": label,
            "value": "" if planner.get(key) is None else str(planner.get(key)).strip()}
           for key, label in fleet.PLANNER_SHOWN]
    for row in out:
        # A missing landing value is not missing: it reads as local
        # (claunch-mrfkg, gds6-4e7m CONTRACT v1) -- say what will be used.
        if row["key"] == "landing" and row["value"] not in milestone.LANDING_MODES:
            row["value"] = (f"{milestone.DEFAULT_LANDING} (기본값"
                            + (f", {row['value']!r} 는 읽지 않음" if row["value"] else "")
                            + ")")
    return out


def candidates(doc: dict, board) -> Dict[str, dict]:
    """Per declared ``choice`` input: ``{"candidates": [...], "error": ""}``.
    Each candidate carries ``defaults`` -- the other inputs its pick fills --
    and ``summary``, the epic's own values shown beside it.
    A board that cannot be read is that input's ``error``, not an exception."""
    out: Dict[str, dict] = {}
    for it in fleet.declared_inputs(doc):
        src = it.get("candidates")
        if not src:
            continue
        try:
            rows = SOURCES[src](board)
        except (milestone.MilestoneError, KeyError, OSError) as exc:
            out[it["name"]] = {"candidates": [], "error": str(exc)}
            continue
        for c in rows:
            c["defaults"] = defaults_of(doc, c.get("planner") or {})
            c["summary"] = summary_of(c.get("planner") or {})
        out[it["name"]] = {"candidates": rows, "error": ""}
    return out


def resolve_choices(doc: dict, launch: dict, board) -> Tuple[dict, List[dict], List[str]]:
    """``launch`` with each filled ``choice`` input checked against its
    candidates on ``board`` (claunch-ijzb9): ``(launch, resolved, errors)``.

    A value that is a candidate's ``value`` stands. A value that is a
    candidate's ``issue`` -- the epic id an agent reads off the board, where
    the input wants the spec name -- is replaced by that candidate's value
    and listed in ``resolved`` as ``{input, given, value}``. Anything else is
    an error naming the candidates, as is a board whose candidates cannot be
    read: a proposal that cannot start is refused when it is made, not first
    seen at the start button. An empty value is left to
    :func:`fleet.check_launch`, which owns "required"."""
    launch = fleet.normalize_inputs(doc, launch)
    given = dict(launch.get("inputs") or {})
    resolved: List[dict] = []
    errors: List[str] = []
    for name, one in candidates(doc, board).items():
        value = str(given.get(name) or "").strip()
        if not value:
            continue
        if one["error"]:
            errors.append(f"inputs.{name}: cannot read its candidates: {one['error']}")
            continue
        rows = one["candidates"]
        if any(c["value"] == value for c in rows):
            continue
        hit = [c for c in rows if c.get("issue") == value]
        if len(hit) == 1:
            given[name] = hit[0]["value"]
            resolved.append({"input": name, "given": value, "value": hit[0]["value"]})
            continue
        listed = ", ".join(f"{c['value']} ({c.get('issue')})" for c in rows) or "none"
        errors.append(f"inputs.{name}: {value!r} is not a candidate on this board; "
                      f"give one of: {listed}")
    return {**launch, "inputs": given}, resolved, errors


def planner_for(doc: dict, launch: dict, board) -> Tuple[Optional[dict], str]:
    """The planner block the launch's ``milestone-epics`` input chose, or
    (None, why)."""
    name = fleet.planner_source(doc)
    if not name:
        return None, ""
    spec = str((launch.get("inputs") or {}).get(name) or "").strip()
    if not spec:
        return None, f"{name} is empty"
    try:
        epic = milestone.find_epic(board, spec)
        return milestone.planner_of(board, epic["id"]), ""
    except milestone.MilestoneError as exc:
        return None, str(exc)


def _render(text: str, inputs: dict, planner: Optional[dict]) -> Tuple[str, List[str]]:
    missing: List[str] = []

    def one(m):
        scope, key = m.group(1), m.group(2)
        value = (inputs if scope == "inputs" else (planner or {})).get(key)
        if value is None or not str(value).strip():
            missing.append(f"{scope}.{key}")
            return ""
        return str(value)

    return fleet.PLACEHOLDER.sub(one, text or ""), missing


def _which(command: str, cwd: str) -> Tuple[bool, str]:
    # POSIX splitting eats the backslashes of a Windows path
    # (C:\t\repo-test -> C:trepo-test), so on Windows split the way the
    # rest of claunch does and drop the quotes a non-POSIX split keeps.
    try:
        words = shlex.split(command, posix=not IS_WINDOWS)
    except ValueError as exc:
        return False, f"cannot read the command line: {exc}"
    if not words:
        return False, "empty command"
    exe = words[0]
    if IS_WINDOWS and len(exe) >= 2 and exe[0] == exe[-1] and exe[0] in "\"'":
        exe = exe[1:-1]
    exe = os.path.expanduser(exe)
    if os.sep in exe or (os.altsep and os.altsep in exe):
        path = os.path.normpath(exe if os.path.isabs(exe) else os.path.join(cwd or request_context.cwd(), exe))
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return True, path
        return False, f"{path}: no executable file there"
    found = shutil.which(exe)
    return (True, found) if found else (False, f"{exe}: not found on PATH")


def _pool_test_text(repo: str, refs: List[str]) -> Tuple[str, str]:
    """``(ref, text)`` of the first ref of ``repo`` that holds the pool file."""
    for ref in refs:
        got = subprocess.run(["git", "-C", repo, "show", f"{ref}:{pool_setup.FILE}"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", check=False)
        if got.returncode == 0:
            return ref, got.stdout
    return "", ""


def _candidate_test(planner: Optional[dict], planner_error: str, *, spec: str,
                    base_dir: str) -> Tuple[bool, str]:
    """The ``candidate-test`` check (claunch-nb3vu). The epic's
    ``candidate_test`` wins and must start; without it the repository's
    ``.claunch/pool.yaml`` ``test`` block must name a command (or a default)
    for some platform. This host may not be the machine integrate runs on, so
    its own platform is not the criterion.

    The repository is ``base_dir``, the chosen workspace's registered
    directory (claunch-2qae0); ``planner.repo`` is read only when there is
    none."""
    planner = planner or {}
    epic_test = str(planner.get("candidate_test") or "").strip()
    repo = base_dir or os.path.expanduser(str(planner.get("repo") or ""))
    if epic_test:
        return _which(epic_test, repo)
    if not repo:
        why = "no workspace directory to read .claunch/pool.yaml from"
        return False, why + (f" ({planner_error})" if planner_error else "")
    refs = [r for r in (str(planner.get("integration_branch") or ""),
                        str(planner.get("base_branch") or ""), "HEAD") if r]
    ref, text = _pool_test_text(repo, refs)
    guide = (f"저장소의 {pool_setup.FILE} 에 test 블록을 두는 것이 기본이다"
             "(test: steps: - linux: <명령> windows: <명령> / default: <명령>). 한 번만 다른 "
             f"명령을 쓰려면 claunch milestone planner --spec {spec or '<명세>'} "
             "--set candidate_test='<명령>' 으로 에픽을 고친다(보드에 코멘트가 남는다)")
    if not ref:
        return False, (f"병합 후보 시험 명령이 없다: 에픽의 planner.candidate_test 도 비었고 "
                       f"{repo} 의 {', '.join(refs)} 에 {pool_setup.FILE} 도 없다. {guide}")
    try:
        plan = pool_setup.read_test_text(text, "linux", 1.0)
    except pool_setup.SetupError as exc:
        return False, f"{exc} ({repo} @ {ref})"
    if plan is None:
        return False, (f"병합 후보 시험 명령이 없다: 에픽의 planner.candidate_test 가 비었고 "
                       f"{repo} @ {ref} 의 {pool_setup.FILE} 에 test 블록이 없다. {guide}")
    return True, f"{pool_setup.FILE} test: {len(plan.steps)} step(s) @ {ref}"


def http_probe(url: str) -> Tuple[bool, str]:
    """Any HTTP answer counts (a 401 or 404 is a server that answers);
    refused, unresolvable or timed out does not. An https address the user
    listed in ``tls_skip_verify_hosts`` is probed without certificate
    verification and the detail says so."""
    context, skipped = tls.context_for(url)
    note = f" ({tls.SKIPPED_NOTE})" if skipped else ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"),
                                    timeout=HTTP_TIMEOUT, context=context) as r:
            return True, f"HTTP {r.status}{note}"
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}{note}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        if tls.is_cert_failure(exc):
            return False, f"{url}: TLS certificate not trusted: {reason}"
        return False, f"{url}: {reason}{note}"


#: The read the ``planner`` check makes: ``/api/health``, which needs the
#: machine token like every other call (gds6 machineGuard runs before routing
#: and judges the Bearer header alone: right token 200, wrong token 401). The
#: milestone-progress read was used before (claunch-571cs) and took 25-90 s on
#: a cold call, which stopped launches whose setup was right (claunch-ck617).
PLANNER_PROBE_PATH = planner_http.HEALTH_PATH
#: Where a person puts the token (claunch-vmll8: the dashboard's Settings page
#: stores it in the daemon's directory; the variable wins over it).
#: Seconds the ``planner`` check waits for the planner's answer -- its own,
#: not :data:`HTTP_TIMEOUT`: the relay hop to a gds6 on another host answers
#: a cold call slower than 3 s (measured D09 -> D06 through the relay: 4.16 s
#: on the first call, 0.66 s on the next), and a probe that gives up first
#: stops a launch whose setup is right. Running out is reported as a delay
#: (``응답 지연``), apart from a server that cannot be reached.
PLANNER_TIMEOUT = 15.0
TOKEN_GUIDE = (f"claunch Settings 의 planner 토큰에 gds6 기계 토큰(GDS6_MACHINE_TOKEN)을 "
               f"넣는다 (또는 {planner_token.TOKEN_ENV})")


def _json_of(body: bytes):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def _timed_out(exc: BaseException) -> bool:
    """True when ``exc`` (or the ``reason`` a ``URLError`` wraps) is the
    socket giving up waiting -- on connect or on read."""
    reason = getattr(exc, "reason", None)
    return any(isinstance(e, (TimeoutError, socket.timeout)) for e in (exc, reason)) or (
        "timed out" in str(reason if reason is not None else exc).lower())


def planner_probe(planner: dict, *, opener: Optional[planner_http.Opener] = None,
                  environ=None, timeout: float = PLANNER_TIMEOUT) -> Tuple[bool, str]:
    """Whether the scheduler's first planner call will get an answer
    (claunch-571cs): ``GET <server>/w/<workspace>`` :data:`PLANNER_PROBE_PATH`
    with the machine token the scheduler sends (:func:`planner_token.resolve`),
    passed only on a JSON 2xx.

    A relay in front of gds6 answers a call without a token with its login
    page -- HTTP 200 ``text/html`` -- which the old ``http`` check counted as
    an answer, and the scheduler then failed at its first scan with "the
    answer is not JSON". The detail starts with the reason, one of:
    ``planner 토큰 미설정`` (no token source; the call was made anyway, so a
    same-host gds6 that lets loopback through without one still passes),
    ``planner 토큰을 읽을 수 없다`` (a source is set but unusable),
    ``relay 로그인 관문`` (an HTML page or ``X-Relay-Auth`` with a token),
    ``gds6 가 planner 토큰을 거절했다`` (401 without ``X-Relay-Auth``),
    ``응답 지연`` (no answer within ``timeout``, :data:`PLANNER_TIMEOUT`),
    ``연결 불가`` (refused, unresolvable, a relay 502/504), ``TLS`` (the
    certificate is not trusted) -- or the HTTP status of any other refusal.
    The token itself is never in a detail."""
    server = str((planner or {}).get("server") or "")
    workspace = str((planner or {}).get("workspace") or "")
    try:
        url = planner_http._base(server, workspace) + PLANNER_PROBE_PATH
    except ValueError as exc:
        return False, str(exc)
    try:
        token, source = planner_token.resolve(environ)
    except planner_token.TokenError as exc:
        return False, f"planner 토큰을 읽을 수 없다: {exc} — {TOKEN_GUIDE}"
    _context, skipped = tls.context_for(url)
    note = f" ({tls.SKIPPED_NOTE})" if skipped else ""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    # The one gds6 header gateway (claunch-px83d): the token from the same
    # sources read above, and no session header -- a probe is the daemon's
    # or a preflight's, not a session's call.
    planner_http.prepare(req, environ=environ)
    try:
        with (opener or planner_http._open)(req, timeout) as res:  # type: ignore[attr-defined]
            status, headers, body = getattr(res, "status", 200), res.headers, res.read()
    except urllib.error.HTTPError as exc:
        status, headers = exc.code, exc.headers
        body = exc.read() if exc.fp else b""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        if tls.is_cert_failure(exc):
            return False, (f"TLS: {url} 의 인증서를 신뢰할 수 없다: {reason} — 사내 자체 서명이면 "
                           f".claunch.yaml 의 tls_skip_verify_hosts 에 주소를 넣는다")
        if _timed_out(exc):
            return False, f"응답 지연(시간 초과 {timeout:g}s): {url}{note}"
        return False, f"연결 불가: {url}: {reason}{note}"
    get = (headers.get if headers is not None else (lambda _k, _d=None: None))
    ctype = str(get("Content-Type") or "").split(";")[0].strip().lower()
    relay = get("X-Relay-Auth")
    data = _json_of(body)
    markup = body.decode("utf-8", "replace").lstrip().startswith("<")
    html = ctype == "text/html" or (data is None and markup)
    sent = f"planner 토큰: {source}" if token else "planner 토큰 없음"
    if 200 <= status < 300 and data is not None and not relay:
        how = sent if token else "planner 토큰 없이 통과(같은 호스트)"
        return True, f"HTTP {status} JSON ({how}){note}"
    msg = data.get("error") if isinstance(data, dict) else ""
    msg = f": {msg}" if msg else ""
    if not token and (relay or html or status == 401):
        what = ("relay 로그인 관문이 답했다" if relay or html
                else "gds6 가 토큰 없는 요청을 거절했다")
        return False, (f"planner 토큰 미설정: {what} (HTTP {status} {ctype or '?'}{msg}). "
                       f"다른 호스트의 gds6 는 기계 토큰이 있어야 답한다 — {TOKEN_GUIDE}{note}")
    if relay or html:
        return False, (f"relay 로그인 관문: 토큰을 실은 요청도 relay 의 로그인 페이지로 돌아왔다 "
                       f"(HTTP {status} {ctype or '?'}{', X-Relay-Auth' if relay else ''}). "
                       f"relay 가 Bearer 요청을 gds6 로 넘기는지(bearer_passthrough) 확인한다{note}")
    if status == 401:
        return False, (f"gds6 가 planner 토큰을 거절했다 (HTTP 401{msg}, {sent}). "
                       f"Settings 의 planner 토큰을 gds6 의 GDS6_MACHINE_TOKEN 과 맞춘다{note}")
    if status in (502, 504) and not msg:
        return False, f"연결 불가: relay 가 gds6 에 닿지 못했다 (HTTP {status}){note}"
    if 200 <= status < 300:
        return False, (f"JSON 이 아닌 응답 (HTTP {status} {ctype or '?'}): planner.server 가 "
                       f"gds6 주소인지 확인한다{note}")
    return False, f"HTTP {status}{msg} ({url}, {sent}){note}"


def scopes_check(board, spec: str, *, state_of=None) -> Tuple[bool, str]:
    """``(ok, detail)`` of the ``scopes`` check (claunch-rlta1): the milestone's
    ready scopes now and its clerk waits by reason. ``ok`` is false when no
    scope is ready -- a warning: the scheduler starts and waits. ``state_of``
    replaces :func:`claude_launcher.milestone.state` (tests)."""
    if not spec:
        return False, "epic is empty"
    try:
        st = (state_of or milestone.state)(board, spec)
    except milestone.MilestoneError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 -- a warning row says what it could not read
        return False, f"범위를 읽지 못했다: {exc}"
    ready = len(st.get("ready") or [])
    waits = st.get("clerk_wait") or []
    detail = f"ready {ready} · 서기 확인 대기 {len(waits)}"
    counts = (st.get("clerk") or {}).get("reason_counts") or {}
    why = ", ".join(f"{milestone.CLERK_REASON_WORDS.get(k, k)} {counts[k]}"
                    for k in milestone.CLERK_REASONS if counts.get(k))
    if why:
        detail += f"({why})"
    others = [f"{word} {len(st.get(key) or [])}" for key, word in (
        ("active", "진행 중"), ("decision", "결정 대기"), ("held", "hold"),
        ("deferred", "미룸"), ("blocked", "선행 대기")) if st.get(key)]
    if others:
        detail += " · " + " · ".join(others)
    if not ready:
        detail += " — 지금 배정할 범위가 없다: 스케줄러는 시작해서 기다린다"
    return bool(ready), detail


def excluded_globs_check(planner: Optional[dict], planner_error: str, *,
                         spec: str) -> Tuple[bool, str]:
    """``(ok, detail)`` of the ``excluded-globs`` check (claunch-rlta1, s1433
    msg-994369e0fa4b): the epic's planner records ``excluded_globs``
    (``none`` -- an empty set -- counts). Without it, the first scope that must
    touch a file outside its allowed set gets a ``milestone outside`` warning
    and no excluded-file check (claunch-5yo74); the detail carries the command
    that records it."""
    if planner is None:
        why = "no planner block on the epic"
        return False, f"{why} ({planner_error})" if planner_error else why
    if "excluded_globs" in planner:
        value = planner.get("excluded_globs")
        shown = ", ".join(value) if isinstance(value, list) else str(value or "")
        return True, f"excluded_globs: {shown or 'none'}"
    return False, ("에픽 planner 에 excluded_globs 가 없다 — 허용 파일 밖 수정이 처음 필요한 "
                   "범위에서 milestone outside 가 경고만 내고 고치지 않는 파일을 가려내지 못한다. 기록: "
                   f"claunch milestone planner --spec {spec or '<spec>'} "
                   "--set excluded_globs=<globs|none> --by <사람>")


def blocking(rows: List[dict]) -> List[dict]:
    """The rows that keep a launch from starting: failed and not a
    ``warning`` (claunch-2qae0)."""
    return [r for r in rows if not r.get("ok") and r.get("severity") != "warning"]


def preflight(doc: dict, launch: dict, board, *, http: Optional[HttpProbe] = None,
              planner_check: Optional[PlannerProbe] = None,
              base_dir: str = "", state_of=None) -> List[dict]:
    """Each declared check, measured: ``{id, label, check, severity, ok,
    detail}``. A value whose placeholder has nothing to fill (no epic, so no
    planner) fails with what was missing -- a check never passes on an empty
    value. A failed ``warning`` row does not stop the launch (:func:`blocking`)."""
    http = http or http_probe
    planner_check = planner_check or planner_probe
    launch = fleet.normalize_inputs(doc, launch)
    inputs = {k: str(v) for k, v in (launch.get("inputs") or {}).items()}
    planner, planner_error = planner_for(doc, launch, board)
    out: List[dict] = []
    for c in doc.get("preflight") or []:
        row = {"id": c.get("id"), "label": c.get("label") or c.get("id"),
               "check": c.get("check"), "severity": c.get("severity") or "error",
               "ok": False, "detail": ""}
        kind = c.get("check")
        if kind == "epic":
            spec = inputs.get(str(c.get("input") or ""), "").strip()
            if not spec:
                row["detail"] = f"{c.get('input')} is empty"
            else:
                try:
                    epic = milestone.find_epic(board, spec)
                    row.update(ok=True, detail=f"{epic['id']} {epic.get('title') or ''}".strip())
                except milestone.MilestoneError as exc:
                    row["detail"] = str(exc)
            out.append(row)
            continue
        if kind == "candidate-test":
            row["ok"], row["detail"] = _candidate_test(planner, planner_error, spec=inputs.get("epic", ""),
                                                       base_dir=base_dir)
            out.append(row)
            continue
        if kind == "scopes":
            row["ok"], row["detail"] = scopes_check(board, inputs.get("epic", "").strip(),
                                                    state_of=state_of)
            out.append(row)
            continue
        if kind == "excluded-globs":
            row["ok"], row["detail"] = excluded_globs_check(
                planner, planner_error, spec=inputs.get("epic", "").strip())
            out.append(row)
            continue
        if kind == "planner":
            if planner is None:
                why = "no value for planner.server, planner.workspace"
                row["detail"] = f"{why} ({planner_error})" if planner_error else why
            else:
                row["ok"], row["detail"] = planner_check(planner)
            out.append(row)
            continue
        value, missing = _render(str(c.get("value") or ""), inputs, planner)
        cwd, missing_cwd = _render(str(c.get("cwd") or ""), inputs, planner)
        missing += missing_cwd
        if missing:
            why = f"no value for {', '.join(missing)}"
            if any(m.startswith("planner.") for m in missing) and planner_error:
                why += f" ({planner_error})"
            elif c.get("help"):
                # How to fix it on the board (claunch-dwwyx: a work value is
                # the epic's, so the fix is an edit there, not a form field).
                hint, _ = _render(str(c["help"]), inputs, planner)
                why += f" — {hint.strip()}"
            row["detail"] = why
        elif kind == "which":
            row["ok"], row["detail"] = _which(value, os.path.expanduser(cwd) or base_dir)
        elif kind == "http":
            row["ok"], row["detail"] = http(value)
        elif kind == "path":
            path = os.path.expanduser(value)
            row["ok"] = os.path.exists(path)
            row["detail"] = path if row["ok"] else f"{path}: does not exist"
        else:
            row["detail"] = f"unknown check {kind!r}"
        out.append(row)
    return out
