"""``claunch data-apply`` -- the standard procedure for writing to real data.

  claunch data-apply measure DEF [--work-dir DIR] [--measurement OUT]
      run the steps on a copy (the target is read-only) and record the
      expected values per step
  claunch data-apply propose DEF [--measurement M] [--backup PATH]
      put one 적용/보류 card in front of the user: a shell suggestion in
      this session's CLI pane (accept = apply, reject = hold) that names the
      target, the rows written and the backup path
  claunch data-apply run DEF --proposal P | --approved-by NAME
      the real run: integrity_check, state check against the measurement,
      backup + integrity_check, steps compared one by one, stop and restore
      on the first difference, result comment on the issue

The engine is ``apply_run.py``; the definition format is in
``docs/apply-run.md``. ``run`` is meant to be typed by the accepted card,
so the executor it records is the person who accepted it. Inside a managed
session (``CLAUNCH_SESSION`` set) ``--approved-by`` is refused: an agent
does not approve its own write.

Exit codes: ``0`` done (run: every step PASS), ``1`` refused or the run
stopped and restored, ``2`` the daemon could not be asked.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

from . import apply_run
from .apply_run import ApplyError


def _sidecar(defn: apply_run.Definition, kind: str) -> Path:
    return defn.path.with_name(f"{defn.path.stem}.{kind}.json")


def _write_json(path: Path, value) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _err(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


# --------------------------------------------------------------------- #
# daemon / board seams (tests replace these)
# --------------------------------------------------------------------- #
def _daemon_call(method: str, path: str, body=None):
    from . import daemon_client

    client, report = daemon_client.connect_with_diagnosis()
    if client is None:
        raise ConnectionError(daemon_client.unreachable_reason(report))
    return client.request(method, path, body)


def _post_suggestion(session: str, text: str, why: str) -> dict:
    data = _daemon_call("POST", f"/api/sessions/{urllib.parse.quote(session, safe='')}/shell/suggestions",
                        {"session": session, "text": text, "why": why})
    return data.get("suggestion") or {}


def _get_suggestions(session: str) -> list:
    data = _daemon_call("GET", f"/api/sessions/{urllib.parse.quote(session, safe='')}/shell/suggestions")
    return data.get("suggestions") or []


def _post_comment(issue: str, body: str, actor: str) -> str:
    exe = shutil.which("claunch")
    argv = ([exe] if exe else [sys.executable, "-m", "claude_launcher.cli"])
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(body)
        name = fh.name
    try:
        proc = subprocess.run(argv + ["beads", "comments", "add", issue, "-f", name,
                                      "--author", actor, "--actor", actor],
                              capture_output=True, text=True)
    finally:
        os.unlink(name)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip())
    return proc.stdout.strip()


# --------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------- #
def _cmd_measure(args) -> int:
    try:
        defn = apply_run.load_definition(args.definition)
        if args.work_dir:
            work = Path(args.work_dir)
        else:
            root = os.environ.get("CLAUNCH_SCRATCH") or tempfile.gettempdir()
            sess = os.environ.get("CLAUNCH_SESSION") or "nosession"
            work = Path(root) / f"apply-{sess}-{defn.path.stem}-{apply_run.stamp()}"
        m = apply_run.measure(defn, work)
    except ApplyError as exc:
        return _err(str(exc))
    out = Path(args.measurement) if args.measurement else _sidecar(defn, "measure")
    _write_json(out, m)
    if args.json:
        print(json.dumps(m, ensure_ascii=False, indent=1))
        return 0
    print(f"사본 측정: {m['title']}")
    print(f"대상: {m['target']} (sha256 {m['target_sha256'][:12]}, 변경 없음)")
    print(f"사본: {m['copy']} (integrity_check {m['copy_integrity']})")
    for s in m["steps"]:
        print(f"- {s['id']}: {s['written']}줄")
    print(f"쓰는 줄 수 합계: {m['written_total']}")
    print(f"측정 기록: {out}")
    return 0


def _cmd_propose(args) -> int:
    session = os.environ.get("CLAUNCH_SESSION")
    if not session:
        return _err("propose 는 관리 세션 안에서 돈다 (CLAUNCH_SESSION 없음) — "
                    "사람의 터미널이면 run --approved-by 로 직접 실행한다")
    try:
        defn = apply_run.load_definition(args.definition)
        mpath = Path(args.measurement) if args.measurement else _sidecar(defn, "measure")
        m = apply_run.load_measurement(mpath, defn)
    except ApplyError as exc:
        return _err(str(exc))
    backup = Path(args.backup).resolve() if args.backup else apply_run.default_backup_path(defn.db)
    ppath = _sidecar(defn, "proposal")
    msha = apply_run._sha256_file(mpath)
    # The card's command carries the backup path and the measurement's hash, so
    # what the user accepted is what run checks: a later edit of the proposal
    # record or of the measurement file no longer matches the accepted text.
    cmd = ["claunch", "data-apply", "run", str(defn.path), "--measurement", str(mpath.resolve()),
           "--measurement-sha256", msha, "--backup", str(backup), "--proposal", str(ppath)]
    text = shlex.join(cmd)
    why = apply_run.card_text(m, backup)
    try:
        row = _post_suggestion(session, text, why)
    except Exception as exc:  # noqa: BLE001 -- daemon refusal or unreachable
        print(f"error: 카드를 올리지 못했다: {exc}", file=sys.stderr)
        return 2
    proposal = {
        "apply_proposal": 1,
        "suggestion": row.get("id"),
        "session": session,
        "text": text,
        "backup": str(backup),
        "definition_sha256": defn.sha256,
        "measurement_sha256": msha,
        "created_at": row.get("created_at"),
        "used_at": None,
    }
    _write_json(ppath, proposal)
    print(why)
    print(f"카드: {row.get('id')} (세션 {session} 의 CLI 패널) — 제안 기록 {ppath}")
    return 0


def _used_marker(ppath: Path) -> Path:
    return ppath.with_name(ppath.name + ".used")


def _claim_card(ppath: Path) -> None:
    """Spend the card atomically: create ``<proposal>.used`` with O_EXCL."""
    marker = _used_marker(ppath)
    try:
        fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise ApplyError(f"이 카드는 이미 실행됐다 ({marker}) — 다시 propose 한다") from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(apply_run._now() + "\n")


def _card_flags(text: str) -> "dict[str, str]":
    """``{--flag: value}`` from the accepted card's command text."""
    argv = shlex.split(text)
    return {a: argv[i + 1] for i, a in enumerate(argv[:-1]) if a.startswith("--")}


def _check_args_match_card(args, text: str, defn, backup: Path, mpath: Path, ppath: Path) -> None:
    """The values run checks are the ones in the text the user accepted, not
    only the ones in the proposal record (claunch-wvu7a): a record whose
    ``backup`` was edited together with run's ``--backup`` must not pass."""
    card = _card_flags(text)
    argv = shlex.split(text)
    if len(argv) < 4 or Path(argv[3]).resolve() != Path(defn.path).resolve():
        raise ApplyError(f"적용 정의 파일({defn.path})이 수락된 카드의 값과 다르다")
    if card.get("--backup") is None or Path(card["--backup"]).resolve() != backup:
        raise ApplyError(f"백업 경로({backup})가 수락된 카드의 값({card.get('--backup')})과 다르다")
    if card.get("--measurement-sha256") != args.measurement_sha256:
        raise ApplyError("측정 해시가 수락된 카드의 값과 다르다 — 다시 propose 한다")
    if card.get("--measurement") is None or Path(card["--measurement"]).resolve() != mpath.resolve():
        raise ApplyError(f"측정 기록({mpath})이 수락된 카드의 값({card.get('--measurement')})과 다르다")
    if card.get("--proposal") is None or Path(card["--proposal"]).resolve() != ppath.resolve():
        raise ApplyError(f"제안 기록({ppath})이 수락된 카드의 값({card.get('--proposal')})과 다르다")


def _approval(args, defn, mpath: Path) -> "tuple[str, Path, Path | None]":
    """``(executor, backup, proposal path)`` or ApplyError."""
    if args.proposal:
        ppath = Path(args.proposal)
        try:
            p = json.loads(ppath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ApplyError(f"제안 기록을 읽을 수 없다: {ppath}: {exc}") from exc
        if p.get("used_at"):
            raise ApplyError(f"이 카드는 이미 {p['used_at']} 에 실행됐다 — 다시 propose 한다")
        if _used_marker(ppath).exists():
            raise ApplyError(f"이 카드는 이미 실행됐다 ({_used_marker(ppath)}) — 다시 propose 한다")
        if p.get("definition_sha256") != defn.sha256:
            raise ApplyError("적용 정의 파일이 카드를 올린 뒤에 바뀌었다 — 다시 measure·propose 한다")
        if not args.backup or not args.measurement_sha256:
            raise ApplyError("카드 명령에 --backup·--measurement-sha256 이 없다 — 다시 propose 한다")
        backup = Path(args.backup).resolve()
        if str(backup) != p.get("backup"):
            raise ApplyError(f"수락된 카드의 백업 경로({backup})가 제안 기록({p.get('backup')})과 다르다")
        if args.measurement_sha256 != p.get("measurement_sha256"):
            raise ApplyError("수락된 카드의 측정 해시가 제안 기록과 다르다 — 다시 propose 한다")
        if apply_run._sha256_file(mpath) != args.measurement_sha256:
            raise ApplyError("측정 기록이 카드를 올린 뒤에 바뀌었다 — 다시 measure·propose 한다")
        try:
            rows = _get_suggestions(p["session"])
        except Exception as exc:  # noqa: BLE001
            raise ConnectionError(str(exc)) from exc
        row = next((r for r in rows if r.get("id") == p.get("suggestion")), None)
        if row is None:
            raise ApplyError(f"카드 {p.get('suggestion')} 를 세션 {p['session']} 에서 찾을 수 없다")
        if row.get("state") != "accepted" or not row.get("decided_by"):
            raise ApplyError(f"카드 {row.get('id')} 가 수락되지 않았다 (상태 {row.get('state')})")
        if row.get("text") != p.get("text"):
            raise ApplyError("수락된 카드의 명령이 제안 기록과 다르다")
        _check_args_match_card(args, row["text"], defn, backup, mpath, ppath)
        executor = f"{row['decided_by']} (카드 {row['id']} 수락 {row.get('decided_at')})"
        return executor, backup, ppath
    if args.approved_by:
        if os.environ.get("CLAUNCH_SESSION"):
            raise ApplyError("관리 세션 안에서는 --approved-by 를 받지 않는다 — "
                             "propose 로 카드를 올리고 사용자가 수락한다")
        backup = Path(args.backup).resolve() if args.backup else apply_run.default_backup_path(defn.db)
        return f"{args.approved_by} (직접 실행)", backup, None
    raise ApplyError("승인이 없다: --proposal(수락된 카드) 이나 --approved-by 가 필요하다")


def _cmd_run(args) -> int:
    try:
        defn = apply_run.load_definition(args.definition)
        mpath = Path(args.measurement) if args.measurement else _sidecar(defn, "measure")
        m = apply_run.load_measurement(mpath, defn)
        executor, backup, ppath = _approval(args, defn, mpath)
    except ApplyError as exc:
        return _err(str(exc))
    except ConnectionError as exc:
        print(f"error: 카드 상태를 데몬에 물을 수 없다: {exc}", file=sys.stderr)
        return 2
    if ppath is not None:
        # The card is spent here, before the target is checked: one accepted
        # card is one run attempt, refused or not (claunch-muovd). The marker
        # is created exclusively, so two shells starting the same card at once
        # cannot both get past this line -- reading used_at alone could not
        # promise that.
        try:
            _claim_card(ppath)
        except ApplyError as exc:
            return _err(str(exc))
        p = json.loads(ppath.read_text(encoding="utf-8"))
        p["used_at"] = apply_run._now()
        _write_json(ppath, p)
    try:
        result = apply_run.apply(defn, m, backup, executor, on_event=print)
    except ApplyError as exc:
        return _err(f"{exc} (대상에 쓰지 않았다)")
    rpath = _sidecar(defn, "result")
    _write_json(rpath, result)
    body = apply_run.result_comment(result)
    print(body)
    issue = args.issue or defn.issue
    if issue:
        try:
            _post_comment(issue, body, executor.split(" ", 1)[0])
            print(f"결과 코멘트: {issue}")
        except Exception as exc:  # noqa: BLE001 -- the run is done; say so and keep the record
            print(f"warning: 결과 코멘트를 남기지 못했다 ({exc}); 기록 {rpath}", file=sys.stderr)
    print(f"결과 기록: {rpath}")
    return 0 if result["status"] == "PASS" else 1


def register(sub) -> None:
    p = sub.add_parser("data-apply", help="apply changes to real data: measure on a copy, "
                                     "one 적용/보류 card, backup, per-step compare, restore")
    asub = p.add_subparsers(dest="apply_cmd", required=True)

    ms = asub.add_parser("measure", help="run the steps on a copy and record the expected values")
    ms.add_argument("definition")
    ms.add_argument("--work-dir", help="where the copy goes (default: $CLAUNCH_SCRATCH)")
    ms.add_argument("--measurement", help="output (default: <def>.measure.json beside the definition)")
    ms.add_argument("--json", action="store_true")
    ms.set_defaults(func=_cmd_measure)

    pr = asub.add_parser("propose", help="put the one 적용/보류 card in front of the user")
    pr.add_argument("definition")
    pr.add_argument("--measurement")
    pr.add_argument("--backup", help="backup path (default: <db>.pre-apply-<UTC>.bak beside the target)")
    pr.set_defaults(func=_cmd_propose)

    rn = asub.add_parser("run", help="the real run (typed by the accepted card)")
    rn.add_argument("definition")
    rn.add_argument("--measurement")
    rn.add_argument("--proposal", help="the proposal record propose wrote")
    rn.add_argument("--approved-by", help="a person's own terminal only: who approved")
    rn.add_argument("--backup", help="backup path (the card's command carries it; "
                                     "with --approved-by: optional)")
    rn.add_argument("--measurement-sha256", help="sha256 of the measurement file the card was "
                                                 "proposed on (the card's command carries it)")
    rn.add_argument("--issue", help="result comment target (default: the definition's issue)")
    rn.set_defaults(func=_cmd_run)
