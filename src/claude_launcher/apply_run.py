"""Standard procedure for applying changes to real data (claunch-owigz).

One apply-definition file names a target sqlite database, a list of steps
and, per step, the checks whose values must come out the same on the real
run as they did on a copy. The procedure (principle P-7 of gds6-dw04, first
done by hand in gds6-szil.24.14.4):

1. ``measure`` -- copy the target with the sqlite backup API (the target is
   opened read-only), run every step on the copy and record what each step
   produced: its checks, the row count of every table and, with
   ``compare: content``, a hash of every table. The target's sha256 before
   and after proves it was not touched.
2. ``propose`` -- one card for the user (a shell suggestion: accept = apply,
   reject = hold) naming the target, the rows the steps write and the backup
   path.
3. ``run`` -- only after that card was accepted: integrity_check the target,
   check its state is still the one measured, back it up with the backup API
   and integrity_check the backup, then run the steps on the target and
   compare each step with the copy. The first difference (or a failing step,
   or a failing final integrity_check) stops the run and restores the
   backup. The result goes to the issue as a comment, written as the person
   who approved.

This module is the engine and has no daemon or board calls of its own; the
CLI (``cli_data_apply.py``) supplies those.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

import yaml

DEFINITION_VERSION = 1
MEASUREMENT_VERSION = 1
COMPARE_MODES = ("counts", "content", "checks")
DEFAULT_STEP_TIMEOUT = 600


class ApplyError(Exception):
    """A definition, measurement or precondition the procedure refuses."""


# --------------------------------------------------------------------- #
# definition
# --------------------------------------------------------------------- #
@dataclass
class Step:
    id: str
    title: str
    sql: Optional[str] = None
    run: Optional[List[str]] = None
    checks: Dict[str, str] = field(default_factory=dict)
    timeout: int = DEFAULT_STEP_TIMEOUT


@dataclass
class Definition:
    path: Path
    sha256: str
    title: str
    db: Path
    issue: Optional[str]
    compare: str
    steps: List[Step]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_definition(path) -> Definition:
    path = Path(path).resolve()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ApplyError(f"적용 정의 파일을 읽을 수 없다: {path}: {exc}") from exc
    try:
        doc = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ApplyError(f"적용 정의 파일이 YAML이 아니다: {exc}") from exc
    if not isinstance(doc, dict):
        raise ApplyError("적용 정의 파일의 최상위는 매핑이어야 한다")
    if doc.get("apply") != DEFINITION_VERSION:
        raise ApplyError(f"apply: {DEFINITION_VERSION} 이 필요하다 (지금 {doc.get('apply')!r})")
    db = doc.get("db")
    if not isinstance(db, str) or not db.strip():
        raise ApplyError("db: 대상 sqlite 파일 경로가 필요하다")
    db_path = Path(os.path.expanduser(db))
    if not db_path.is_absolute():
        db_path = path.parent / db_path
    compare = doc.get("compare", "counts")
    if compare not in COMPARE_MODES:
        raise ApplyError(f"compare 는 {'|'.join(COMPARE_MODES)} 중 하나다 (지금 {compare!r})")
    raw_steps = doc.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ApplyError("steps: 단계가 하나 이상 필요하다")
    steps: List[Step] = []
    seen = set()
    for i, s in enumerate(raw_steps, 1):
        if not isinstance(s, dict):
            raise ApplyError(f"단계 {i}: 매핑이어야 한다")
        sid = str(s.get("id") or f"step-{i}")
        if sid in seen:
            raise ApplyError(f"단계 id 가 겹친다: {sid}")
        seen.add(sid)
        sql, run = s.get("sql"), s.get("run")
        if (sql is None) == (run is None):
            raise ApplyError(f"단계 {sid}: sql 과 run 가운데 정확히 하나가 필요하다")
        if run is not None:
            if isinstance(run, str):
                run = shlex.split(run)
            if not isinstance(run, list) or not run or not all(isinstance(a, str) for a in run):
                raise ApplyError(f"단계 {sid}: run 은 명령 문자열이나 문자열 목록이다")
        elif not isinstance(sql, str) or not sql.strip():
            raise ApplyError(f"단계 {sid}: sql 이 비어 있다")
        checks = s.get("checks") or {}
        if not isinstance(checks, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in checks.items()
        ):
            raise ApplyError(f"단계 {sid}: checks 는 이름: SELECT 문 매핑이다")
        if compare == "checks" and not checks:
            raise ApplyError(f"단계 {sid}: compare: checks 에서는 단계마다 checks 가 필요하다")
        timeout = s.get("timeout", DEFAULT_STEP_TIMEOUT)
        if not isinstance(timeout, int) or timeout <= 0:
            raise ApplyError(f"단계 {sid}: timeout 은 양의 정수(초)다")
        steps.append(Step(id=sid, title=str(s.get("title") or sid), sql=sql,
                          run=run, checks=dict(checks), timeout=timeout))
    issue = doc.get("issue")
    return Definition(
        path=path,
        sha256=hashlib.sha256(raw).hexdigest(),
        title=str(doc.get("title") or path.stem),
        db=db_path.resolve(),
        issue=str(issue) if issue else None,
        compare=compare,
        steps=steps,
    )


# --------------------------------------------------------------------- #
# sqlite helpers
# --------------------------------------------------------------------- #
def _connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)
    return sqlite3.connect(str(path))


def backup_db(src: Path, dst: Path, *, src_readonly: bool = True) -> None:
    """Copy ``src`` into ``dst`` with the sqlite backup API (consistent even
    while another connection holds the source)."""
    s = _connect(src, readonly=src_readonly)
    try:
        d = sqlite3.connect(str(dst))
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()


def integrity_check(path: Path) -> str:
    """``"ok"`` or the first lines sqlite reports."""
    conn = _connect(path, readonly=True)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as exc:
        return f"error: {exc}"
    finally:
        conn.close()
    lines = [str(r[0]) for r in rows]
    return "ok" if lines == ["ok"] else "; ".join(lines[:5])


def _tables(conn: sqlite3.Connection, schema: str = "main") -> List[str]:
    return [r[0] for r in conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _jsonable(v):
    if isinstance(v, bytes):
        return {"hex": v.hex()}
    return v


def _table_hash(conn: sqlite3.Connection, table: str) -> str:
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({_q(table)})")]
    h = hashlib.sha256(json.dumps(cols).encode())
    order = ", ".join(str(i) for i in range(1, len(cols) + 1)) or "1"
    for row in conn.execute(f"SELECT * FROM {_q(table)} ORDER BY {order}"):
        h.update(json.dumps([_jsonable(v) for v in row], default=str).encode())
        h.update(b"\n")
    return h.hexdigest()


def observe(path: Path, checks: Dict[str, str], compare: str, *, full: bool = False) -> dict:
    """What a step produced: its checks and, by ``compare``, the tables.

    ``full`` always takes counts and content (the state fingerprint the run
    compares before it writes anything)."""
    conn = _connect(path, readonly=True)
    try:
        out: dict = {}
        if checks:
            out["checks"] = {
                name: [[_jsonable(v) for v in row] for row in conn.execute(sql).fetchall()]
                for name, sql in checks.items()
            }
        if full or compare in ("counts", "content"):
            out["tables"] = {t: conn.execute(f"SELECT count(*) FROM {_q(t)}").fetchone()[0]
                             for t in _tables(conn)}
        if full or compare == "content":
            out["content"] = {t: _table_hash(conn, t) for t in _tables(conn)}
        return out
    finally:
        conn.close()


def _unused_name(base: str, columns: List[str]) -> str:
    """``base`` or ``base_<n>``, whichever no column already uses. sqlite
    column names are case-insensitive, so the comparison is too -- a table
    with a column of the alias's name would otherwise have its data summed
    (claunch-wvu7a)."""
    taken = {c.lower() for c in columns}
    name, n = base, 1
    while name.lower() in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def rows_written(before: Path, after: Path) -> int:
    """Rows that differ between two copies: rows only in ``after`` plus rows
    only in ``before`` (an updated row counts twice). Rows are compared as a
    multiset -- each distinct row's count in ``after`` minus its count in
    ``before`` -- so inserting a duplicate of an existing row into a table
    without a primary key counts as one row (``EXCEPT`` would count it as 0)."""
    conn = sqlite3.connect(str(after))
    try:
        conn.execute("ATTACH DATABASE ? AS prev", (str(before),))
        cur, prev = set(_tables(conn)), set(_tables(conn, "prev"))
        total = 0
        for t in sorted(cur | prev):
            if t not in prev:
                total += conn.execute(f"SELECT count(*) FROM main.{_q(t)}").fetchone()[0]
                continue
            if t not in cur:
                total += conn.execute(f"SELECT count(*) FROM prev.{_q(t)}").fetchone()[0]
                continue
            ca = [r[1] for r in conn.execute(f"PRAGMA main.table_info({_q(t)})")]
            cb = [r[1] for r in conn.execute(f"PRAGMA prev.table_info({_q(t)})")]
            if ca != cb:
                total += conn.execute(f"SELECT count(*) FROM main.{_q(t)}").fetchone()[0]
                total += conn.execute(f"SELECT count(*) FROM prev.{_q(t)}").fetchone()[0]
                continue
            cols = ", ".join(_q(c) for c in ca)
            sign = _unused_name("apply_run_sign", ca)
            total += conn.execute(
                f"SELECT coalesce(sum(abs(d)), 0) FROM ("
                f"SELECT sum({_q(sign)}) AS d FROM ("
                f"SELECT {cols}, 1 AS {_q(sign)} FROM main.{_q(t)} "
                f"UNION ALL SELECT {cols}, -1 FROM prev.{_q(t)}) "
                f"GROUP BY {cols})").fetchone()[0]
        return total
    finally:
        conn.close()


def diff_observation(expected: dict, observed: dict) -> List[str]:
    """Human lines for every value that differs (empty list = PASS)."""
    out: List[str] = []
    for kind in ("checks", "tables", "content"):
        e, o = expected.get(kind) or {}, observed.get(kind) or {}
        for key in sorted(set(e) | set(o)):
            if e.get(key) != o.get(key):
                out.append(f"{kind}.{key}: 사본 {json.dumps(e.get(key), ensure_ascii=False)}"
                           f" / 실제 {json.dumps(o.get(key), ensure_ascii=False)}")
    return out


# --------------------------------------------------------------------- #
# steps
# --------------------------------------------------------------------- #
def run_step(step: Step, db: Path, cwd: Path) -> None:
    """Execute one step against ``db``; raise ApplyError when it fails."""
    if step.sql is not None:
        conn = sqlite3.connect(str(db))
        try:
            conn.executescript(step.sql)
            conn.commit()
        except sqlite3.Error as exc:
            raise ApplyError(f"단계 {step.id}: SQL 실패: {exc}") from exc
        finally:
            conn.close()
        return
    argv = [a.replace("{db}", str(db)) for a in step.run or []]
    env = dict(os.environ)
    env["APPLY_DB"] = str(db)
    try:
        proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True,
                              text=True, timeout=step.timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApplyError(f"단계 {step.id}: 명령 실행 실패: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise ApplyError(f"단계 {step.id}: 명령 종료 코드 {proc.returncode}: {' | '.join(tail)}")


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------- #
# measure
# --------------------------------------------------------------------- #
def measure(defn: Definition, work_dir: Path) -> dict:
    """Run every step on a copy of the target and record the expected values.

    The target is opened read-only; its sha256 before and after is part of
    the record, and a changed target fails the measurement."""
    if not defn.db.is_file():
        raise ApplyError(f"대상 DB 가 없다: {defn.db}")
    work_dir.mkdir(parents=True, exist_ok=True)
    sha_before = _sha256_file(defn.db)
    copy = work_dir / "copy.db"
    prev = work_dir / "prev.db"
    for p in (copy, prev):
        if p.exists():
            p.unlink()
    backup_db(defn.db, copy)
    initial = observe(copy, {}, defn.compare, full=True)
    steps_out = []
    for step in defn.steps:
        if prev.exists():
            prev.unlink()
        backup_db(copy, prev, src_readonly=False)
        run_step(step, copy, defn.path.parent)
        steps_out.append({
            "id": step.id,
            "title": step.title,
            "written": rows_written(prev, copy),
            "expected": observe(copy, step.checks, defn.compare),
        })
    if prev.exists():
        prev.unlink()
    sha_after = _sha256_file(defn.db)
    if sha_after != sha_before:
        raise ApplyError(
            f"측정 중에 대상 DB 가 바뀌었다 (sha256 {sha_before[:12]} → {sha_after[:12]}). "
            "단계가 {db} 대신 실제 경로에 썼거나 다른 프로세스가 쓰고 있다")
    final_ic = integrity_check(copy)
    return {
        "apply_measure": MEASUREMENT_VERSION,
        "definition": str(defn.path),
        "definition_sha256": defn.sha256,
        "title": defn.title,
        "target": str(defn.db),
        "target_sha256": sha_before,
        "target_untouched": True,
        "compare": defn.compare,
        "measured_at": _now(),
        "copy": str(copy),
        "copy_integrity": final_ic,
        "initial": initial,
        "steps": steps_out,
        "written_total": sum(s["written"] for s in steps_out),
    }


def load_measurement(path: Path, defn: Definition) -> dict:
    try:
        m = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApplyError(f"측정 기록을 읽을 수 없다: {path}: {exc}") from exc
    if m.get("apply_measure") != MEASUREMENT_VERSION:
        raise ApplyError(f"측정 기록 형식이 다르다: {path}")
    if m.get("definition_sha256") != defn.sha256:
        raise ApplyError("적용 정의 파일이 측정 뒤에 바뀌었다 — measure 를 다시 돌린다")
    if m.get("target") != str(defn.db):
        raise ApplyError(f"측정 기록의 대상({m.get('target')})이 정의의 대상({defn.db})과 다르다")
    if [s["id"] for s in m.get("steps", [])] != [s.id for s in defn.steps]:
        raise ApplyError("측정 기록의 단계 목록이 정의와 다르다")
    if m.get("copy_integrity") != "ok":
        raise ApplyError(f"사본 측정 결과의 integrity_check 가 ok 가 아니다: {m.get('copy_integrity')}")
    return m


# --------------------------------------------------------------------- #
# card
# --------------------------------------------------------------------- #
def default_backup_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.pre-apply-{stamp()}.bak")


def card_text(m: dict, backup: Path) -> str:
    """The one 적용/보류 card: target, rows written, backup path."""
    steps = m.get("steps") or []
    lines = [
        f"[적용/보류] {m.get('title')}",
        f"대상: {m.get('target')}",
        f"쓰는 줄 수: {m.get('written_total')} (단계 {len(steps)}개, 사본 측정 {m.get('measured_at')})",
        f"백업 경로: {backup}",
        "수락하면 적용, 거절하면 보류. 단계마다 사본 값과 대조하고 다르면 멈추고 백업으로 복원한다.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------- #
def apply(defn: Definition, m: dict, backup: Path, executor: str,
          on_event: Optional[Callable[[str], None]] = None) -> dict:
    """The real run. Returns the result record; never raises for a step
    failure (that is a stop-and-restore), only for a refused precondition
    before anything was written."""
    say = on_event or (lambda _line: None)
    target = defn.db
    result: dict = {
        "apply_result": 1,
        "title": defn.title,
        "target": str(target),
        "backup": str(backup),
        "executor": executor,
        "started_at": _now(),
        "steps": [],
        "status": None,
        "restored": False,
        "restore_check": None,
        "stop_reason": None,
    }
    if not target.is_file():
        raise ApplyError(f"대상 DB 가 없다: {target}")
    if backup.exists():
        raise ApplyError(f"백업 경로에 이미 파일이 있다: {backup}")
    ic = integrity_check(target)
    result["target_integrity_before"] = ic
    if ic != "ok":
        raise ApplyError(f"대상 DB integrity_check 가 ok 가 아니다: {ic}")
    now = observe(target, {}, defn.compare, full=True)
    drift = diff_observation(m["initial"], now)
    if drift:
        raise ApplyError("측정 이후 대상 DB 가 바뀌었다 — measure 를 다시 돌린다: "
                         + "; ".join(drift[:5]))
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup_db(target, backup)
    bic = integrity_check(backup)
    result["backup_integrity"] = bic
    if bic != "ok":
        raise ApplyError(f"백업 integrity_check 가 ok 가 아니다: {bic} — 아무것도 쓰지 않았다")
    say(f"백업 {backup} (integrity_check ok)")

    def restore(reason: str) -> None:
        result["stop_reason"] = reason
        say(f"정지: {reason} — 백업으로 복원한다")
        src = sqlite3.connect(str(backup))
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        result["restored"] = True
        ric = integrity_check(target)
        back = diff_observation(m["initial"], observe(target, {}, defn.compare, full=True))
        result["restore_check"] = {"integrity": ric, "matches_initial": not back,
                                   "diff": back[:10]}

    expected = {s["id"]: s for s in m["steps"]}
    for step in defn.steps:
        entry = {"id": step.id, "title": step.title, "status": None, "diff": []}
        result["steps"].append(entry)
        try:
            run_step(step, target, defn.path.parent)
        except ApplyError as exc:
            entry["status"] = "ERROR"
            entry["diff"] = [str(exc)]
            restore(str(exc))
            break
        got = observe(target, step.checks, defn.compare)
        diff = diff_observation(expected[step.id]["expected"], got)
        entry["status"] = "PASS" if not diff else "FAIL"
        entry["diff"] = diff[:10]
        say(f"{step.id}: {entry['status']}")
        if diff:
            restore(f"단계 {step.id} 값이 사본과 다르다")
            break
    if not result["restored"]:
        fic = integrity_check(target)
        result["target_integrity_after"] = fic
        if fic != "ok":
            restore(f"적용 뒤 integrity_check 가 ok 가 아니다: {fic}")
    result["status"] = "STOPPED" if result["restored"] else "PASS"
    result["finished_at"] = _now()
    return result


def result_comment(result: dict) -> str:
    """The issue comment: per-step PASS and whether the backup was restored."""
    head = "APPLY RESULT: PASS" if result["status"] == "PASS" else "APPLY RESULT: STOPPED (복원함)"
    lines = [
        head,
        f"제목: {result['title']}",
        f"대상: {result['target']}",
        f"실행자: {result['executor']}",
        f"백업: {result['backup']} (integrity_check {result.get('backup_integrity')})",
        f"시각: {result['started_at']} → {result.get('finished_at')}",
        "단계:",
    ]
    for s in result["steps"]:
        lines.append(f"- {s['id']} ({s['title']}): {s['status']}")
        for d in s.get("diff") or []:
            lines.append(f"  - {d}")
    if result["restored"]:
        rc = result.get("restore_check") or {}
        lines.append(f"정지 사유: {result.get('stop_reason')}")
        lines.append(f"복원: 예 — integrity_check {rc.get('integrity')}, "
                     f"측정 전 상태와 일치 {'예' if rc.get('matches_initial') else '아니오'}")
    else:
        lines.append("복원: 아니오")
        lines.append(f"적용 뒤 integrity_check: {result.get('target_integrity_after')}")
    return "\n".join(lines)
