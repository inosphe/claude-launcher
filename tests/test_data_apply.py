"""claunch-owigz: the standard procedure for applying changes to real data.

Every database here is a temp file under tmp_path; nothing reaches real data.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import apply_run, cli_data_apply
from claude_launcher.apply_run import ApplyError


def _make_db(path: Path) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE rules(id TEXT PRIMARY KEY, state TEXT);
        INSERT INTO rules VALUES ('r1','new'),('r2','new'),('r3','done');
        """
    )
    conn.commit()
    conn.close()
    return path


def _write_def(tmp_path: Path, body: str, name: str = "apply.yaml") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


BASIC = """\
    apply: 1
    title: 규칙 원장 적용
    db: real.db
    issue: test-1
    steps:
      - id: ledger
        title: 원장 표 만들기
        sql: |
          CREATE TABLE ledger(rule TEXT, at TEXT);
          INSERT INTO ledger SELECT id, 'x' FROM rules WHERE state='new';
        checks:
          ledger_rows: SELECT count(*) FROM ledger
      - id: mark
        title: 상태 갱신
        sql: UPDATE rules SET state='queued' WHERE state='new';
        checks:
          queued: SELECT id FROM rules WHERE state='queued' ORDER BY id
"""


def _rows(db: Path, sql: str):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.fixture
def setup(tmp_path):
    db = _make_db(tmp_path / "real.db")
    d = _write_def(tmp_path, BASIC)
    return tmp_path, db, d


def test_measure_runs_on_a_copy_and_leaves_the_target_untouched(setup):
    tmp_path, db, d = setup
    before = db.read_bytes()
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    assert db.read_bytes() == before
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []
    assert m["target_untouched"] is True and m["copy_integrity"] == "ok"
    assert [s["id"] for s in m["steps"]] == ["ledger", "mark"]
    assert m["steps"][0]["expected"]["checks"]["ledger_rows"] == [[2]]
    assert m["steps"][0]["written"] == 2          # two new ledger rows
    assert m["steps"][1]["written"] == 4          # two updated rows, before and after
    assert m["written_total"] == 6
    assert m["initial"]["tables"] == {"rules": 3}


def test_run_passes_every_step_and_keeps_a_good_backup(setup):
    tmp_path, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    backup = tmp_path / "real.db.bak"
    r = apply_run.apply(defn, m, backup, "user (카드 sh-1 수락)")
    assert r["status"] == "PASS" and r["restored"] is False
    assert [s["status"] for s in r["steps"]] == ["PASS", "PASS"]
    assert r["backup_integrity"] == "ok" and r["target_integrity_after"] == "ok"
    assert _rows(db, "SELECT count(*) FROM ledger") == [(2,)]
    assert _rows(backup, "SELECT name FROM sqlite_master WHERE name='ledger'") == []
    text = apply_run.result_comment(r)
    assert text.startswith("APPLY RESULT: PASS")
    assert "실행자: user (카드 sh-1 수락)" in text
    assert "- ledger (원장 표 만들기): PASS" in text and "복원: 아니오" in text


def test_a_mismatch_stops_and_restores_the_backup(setup, tmp_path):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    m["steps"][1]["expected"]["checks"]["queued"] = [["r1"]]   # copy said something else
    r = apply_run.apply(defn, m, tmp_path / "b.bak", "user")
    assert r["status"] == "STOPPED" and r["restored"] is True
    assert [s["status"] for s in r["steps"]] == ["PASS", "FAIL"]
    assert r["restore_check"] == {"integrity": "ok", "matches_initial": True, "diff": []}
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []
    assert _rows(db, "SELECT state FROM rules ORDER BY id") == [("new",), ("new",), ("done",)]
    text = apply_run.result_comment(r)
    assert text.startswith("APPLY RESULT: STOPPED (복원함)")
    assert "checks.queued" in text and "측정 전 상태와 일치 예" in text


def test_a_failing_step_stops_and_restores(tmp_path):
    db = _make_db(tmp_path / "real.db")
    d = _write_def(tmp_path, """\
        apply: 1
        db: real.db
        steps:
          - id: one
            sql: INSERT INTO rules VALUES ('r9','new');
          - id: two
            run: ["%s", "-c", "import sys; sys.exit(3)"]
    """ % sys.executable.replace("\\", "/"))
    defn = apply_run.load_definition(d)
    m = {"initial": apply_run.observe(db, {}, "counts", full=True),
         "steps": [{"id": "one", "expected": {"tables": {"rules": 4}}},
                   {"id": "two", "expected": {"tables": {"rules": 4}}}]}
    r = apply_run.apply(defn, m, tmp_path / "b.bak", "user")
    assert [s["status"] for s in r["steps"]] == ["PASS", "ERROR"]
    assert "종료 코드 3" in r["stop_reason"]
    assert r["restored"] and _rows(db, "SELECT count(*) FROM rules") == [(3,)]


def test_command_steps_get_the_copy_path_during_measure(tmp_path):
    db = _make_db(tmp_path / "real.db")
    script = tmp_path / "step.py"
    script.write_text(
        "import sqlite3,sys\nc=sqlite3.connect(sys.argv[1])\n"
        "c.execute(\"DELETE FROM rules WHERE id='r3'\")\nc.commit()\n", encoding="utf-8")
    d = _write_def(tmp_path, """\
        apply: 1
        db: real.db
        compare: content
        steps:
          - id: prune
            run: ["%s", "step.py", "{db}"]
    """ % sys.executable.replace("\\", "/"))
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "w")
    assert _rows(db, "SELECT count(*) FROM rules") == [(3,)]
    assert m["steps"][0]["written"] == 1
    assert "content" in m["steps"][0]["expected"]
    r = apply_run.apply(defn, m, tmp_path / "b.bak", "user")
    assert r["status"] == "PASS" and _rows(db, "SELECT count(*) FROM rules") == [(2,)]


def test_measure_fails_when_a_step_writes_the_real_target(tmp_path):
    db = _make_db(tmp_path / "real.db")
    d = _write_def(tmp_path, """\
        apply: 1
        db: real.db
        steps:
          - id: wrong
            run: ["%s", "-c", "import sqlite3; c=sqlite3.connect('real.db'); c.execute('DELETE FROM rules'); c.commit()"]
    """ % sys.executable.replace("\\", "/"))
    with pytest.raises(ApplyError, match="측정 중에 대상 DB 가 바뀌었다"):
        apply_run.measure(apply_run.load_definition(d), tmp_path / "w")


def test_run_refuses_a_target_changed_since_measurement(setup, tmp_path):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE rules SET state='done' WHERE id='r1'")
    conn.commit()
    conn.close()
    backup = tmp_path / "b.bak"
    with pytest.raises(ApplyError, match="측정 이후 대상 DB 가 바뀌었다"):
        apply_run.apply(defn, m, backup, "user")
    assert not backup.exists()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_run_refuses_a_corrupt_target_before_writing(setup, tmp_path, monkeypatch):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    monkeypatch.setattr(apply_run, "integrity_check", lambda p: "row 3 missing from index")
    with pytest.raises(ApplyError, match="integrity_check"):
        apply_run.apply(defn, m, tmp_path / "b.bak", "user")
    assert not (tmp_path / "b.bak").exists()


def test_a_failing_final_integrity_check_restores(setup, tmp_path, monkeypatch):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    real = apply_run.integrity_check
    calls = []

    def fake(p):
        calls.append(Path(p))
        # target before, backup, then target after the last step
        return "page 7 corrupt" if len(calls) == 3 else real(p)

    monkeypatch.setattr(apply_run, "integrity_check", fake)
    r = apply_run.apply(defn, m, tmp_path / "b.bak", "user")
    assert r["restored"] and "integrity_check" in r["stop_reason"]
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_run_refuses_an_existing_backup_path(setup, tmp_path):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    backup = tmp_path / "b.bak"
    backup.write_text("keep me")
    with pytest.raises(ApplyError, match="이미 파일"):
        apply_run.apply(defn, m, backup, "user")
    assert backup.read_text() == "keep me"


@pytest.mark.parametrize("body,msg", [
    ("apply: 2\ndb: x.db\nsteps: [{sql: 'select 1'}]\n", "apply: 1"),
    ("apply: 1\nsteps: [{sql: 'select 1'}]\n", "db:"),
    ("apply: 1\ndb: x.db\nsteps: []\n", "steps:"),
    ("apply: 1\ndb: x.db\nsteps: [{sql: 'a', run: 'b'}]\n", "정확히 하나"),
    ("apply: 1\ndb: x.db\ncompare: checks\nsteps: [{sql: 'a'}]\n", "checks"),
    ("apply: 1\ndb: x.db\nsteps: [{id: a, sql: 'x'}, {id: a, sql: 'y'}]\n", "겹친다"),
])
def test_definition_errors(tmp_path, body, msg):
    p = tmp_path / "d.yaml"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(ApplyError, match=msg):
        apply_run.load_definition(p)


def test_measurement_must_match_the_definition(setup, tmp_path):
    _, db, d = setup
    defn = apply_run.load_definition(d)
    m = apply_run.measure(defn, tmp_path / "work")
    mp = tmp_path / "m.json"
    mp.write_text(json.dumps(m), encoding="utf-8")
    assert apply_run.load_measurement(mp, defn)["title"] == "규칙 원장 적용"
    d.write_text(d.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    with pytest.raises(ApplyError, match="측정 뒤에 바뀌었다"):
        apply_run.load_measurement(mp, apply_run.load_definition(d))


def test_card_names_target_rows_and_backup(setup, tmp_path):
    _, db, d = setup
    m = apply_run.measure(apply_run.load_definition(d), tmp_path / "work")
    backup = Path("/b/real.db.bak")
    text = apply_run.card_text(m, backup)
    assert text.splitlines()[0] == "[적용/보류] 규칙 원장 적용"
    assert f"대상: {db.resolve()}" in text
    assert "쓰는 줄 수: 6 (단계 2개" in text
    assert f"백업 경로: {backup}" in text      # the host's own separator
    assert len(text) <= 1000      # clipty.SUGGESTION_MAX_WHY


# --------------------------------------------------------------------- #
# CLI: card → accepted → run, with the daemon and board replaced
# --------------------------------------------------------------------- #
class FakeDaemon:
    def __init__(self):
        self.rows = {}
        self.comments = []

    def post(self, session, text, why):
        row = {"id": "sh-abc123", "session": session, "text": text, "why": why,
               "state": "pending", "created_at": "t0", "decided_at": None, "decided_by": None}
        self.rows[row["id"]] = row
        return dict(row)

    def get(self, session):
        return [dict(r) for r in self.rows.values()]

    def comment(self, issue, body, actor):
        self.comments.append((issue, body, actor))
        return "ok"


@pytest.fixture
def fake(monkeypatch):
    f = FakeDaemon()
    monkeypatch.setattr(cli_data_apply, "_post_suggestion", f.post)
    monkeypatch.setattr(cli_data_apply, "_get_suggestions", f.get)
    monkeypatch.setattr(cli_data_apply, "_post_comment", f.comment)
    return f


def _ns(**kw):
    base = dict(measurement=None, proposal=None, approved_by=None, backup=None,
                measurement_sha256=None, issue=None, json=False, work_dir=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _run_card(text: str) -> int:
    """Run exactly what an accepted card types: parse its command text."""
    from claude_launcher import cli

    argv = shlex.split(text)
    assert argv[:3] == ["claunch", "data-apply", "run"]
    return cli_data_apply._cmd_run(cli.build_parser().parse_args(argv[1:]))


def test_cli_card_accept_run_comment(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    monkeypatch.setenv("CLAUNCH_SESSION", "s-test")
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    assert cli_data_apply._cmd_measure(_ns(definition=str(d))) == 0
    assert cli_data_apply._cmd_propose(_ns(definition=str(d), backup=str(tmp_path / "bk.bak"))) == 0
    row = fake.rows["sh-abc123"]
    assert row["text"].startswith("claunch data-apply run ")
    assert "--proposal" in row["text"] and "백업 경로: " in row["why"]

    # not accepted yet: refused, nothing written
    assert _run_card(row["text"]) == 1
    assert "수락되지 않았다" in capsys.readouterr().err
    assert not (tmp_path / "bk.bak").exists()

    row.update(state="accepted", decided_by="user", decided_at="t1")
    monkeypatch.delenv("CLAUNCH_SESSION")          # the user's shell runs it
    rc = _run_card(row["text"])
    assert rc == 0
    assert (tmp_path / "bk.bak").exists()
    assert _rows(db, "SELECT count(*) FROM ledger") == [(2,)]
    [(issue, body, actor)] = fake.comments
    assert issue == "test-1" and actor == "user"
    assert "실행자: user (카드 sh-abc123 수락 t1)" in body
    result = json.loads((tmp_path / "apply.result.json").read_text(encoding="utf-8"))
    assert result["status"] == "PASS"

    # the same card does not run twice
    assert _run_card(row["text"]) == 1
    assert "이미" in capsys.readouterr().err


def test_cli_refuses_approved_by_inside_a_session(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    assert cli_data_apply._cmd_measure(_ns(definition=str(d))) == 0
    monkeypatch.setenv("CLAUNCH_SESSION", "s-agent")
    rc = cli_data_apply._cmd_run(_ns(definition=str(d), approved_by="s-agent"))
    assert rc == 1 and "--approved-by" in capsys.readouterr().err
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_cli_without_approval_refuses(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    assert cli_data_apply._cmd_measure(_ns(definition=str(d))) == 0
    assert cli_data_apply._cmd_run(_ns(definition=str(d))) == 1
    assert "승인이 없다" in capsys.readouterr().err


def test_cli_registers_data_apply():
    from claude_launcher import cli

    parser = cli.build_parser()
    args = parser.parse_args(["data-apply", "run", "x.yaml", "--proposal", "p.json"])
    assert args.func is cli_data_apply._cmd_run


# --------------------------------------------------------------------- #
# claunch-muovd: multiset row count, card bound to backup and measurement
# --------------------------------------------------------------------- #
def _db_with(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(str(path))
    conn.executescript(sql)
    conn.commit()
    conn.close()
    return path


def test_rows_written_counts_a_duplicate_row_in_a_table_without_a_key(tmp_path):
    base = "CREATE TABLE log(rule TEXT, n INTEGER); INSERT INTO log VALUES ('r1', 1), ('r2', NULL);"
    before = _db_with(tmp_path / "before.db", base)
    after = _db_with(tmp_path / "after.db",
                     base + "INSERT INTO log VALUES ('r1', 1), ('r2', NULL);")
    assert apply_run.rows_written(before, after) == 2
    assert apply_run.rows_written(after, before) == 2


def test_rows_written_counts_an_update_twice_and_no_change_as_zero(tmp_path):
    base = "CREATE TABLE t(a TEXT, b TEXT); INSERT INTO t VALUES ('x', 'y'), ('x', 'y');"
    before = _db_with(tmp_path / "before.db", base)
    same = _db_with(tmp_path / "same.db", base)
    upd = _db_with(tmp_path / "upd.db", base + "UPDATE t SET b='z' WHERE rowid=1;")
    assert apply_run.rows_written(before, same) == 0
    assert apply_run.rows_written(before, upd) == 2


def _propose(setup, fake, monkeypatch):
    tmp_path, db, d = setup
    monkeypatch.setenv("CLAUNCH_SESSION", "s-test")
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    assert cli_data_apply._cmd_measure(_ns(definition=str(d))) == 0
    assert cli_data_apply._cmd_propose(_ns(definition=str(d), backup=str(tmp_path / "bk.bak"))) == 0
    row = fake.rows["sh-abc123"]
    row.update(state="accepted", decided_by="user", decided_at="t1")
    monkeypatch.delenv("CLAUNCH_SESSION")
    return row


def test_card_command_carries_backup_and_measurement_hash(setup, fake, monkeypatch):
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    argv = shlex.split(row["text"])
    msha = apply_run._sha256_file(tmp_path / "apply.measure.json")
    assert argv[argv.index("--backup") + 1] == str((tmp_path / "bk.bak").resolve())
    assert argv[argv.index("--measurement-sha256") + 1] == msha
    p = json.loads((tmp_path / "apply.proposal.json").read_text(encoding="utf-8"))
    assert p["measurement_sha256"] == msha


def test_run_refuses_a_proposal_whose_backup_changed_after_acceptance(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    ppath = tmp_path / "apply.proposal.json"
    p = json.loads(ppath.read_text(encoding="utf-8"))
    p["backup"] = str(tmp_path / "elsewhere.bak")
    ppath.write_text(json.dumps(p), encoding="utf-8")
    assert _run_card(row["text"]) == 1
    assert "백업 경로" in capsys.readouterr().err
    assert not (tmp_path / "bk.bak").exists() and not (tmp_path / "elsewhere.bak").exists()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_run_refuses_a_measurement_changed_after_the_card(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    mpath = tmp_path / "apply.measure.json"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["written_total"] = 0          # e.g. a re-measure that changed the card's numbers
    mpath.write_text(json.dumps(m), encoding="utf-8")
    assert _run_card(row["text"]) == 1
    assert "측정 기록이 카드를 올린 뒤에 바뀌었다" in capsys.readouterr().err
    assert not (tmp_path / "bk.bak").exists()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_run_refuses_a_card_command_without_the_bound_values(setup, fake, monkeypatch, capsys):
    tmp_path, db, d = setup
    _propose(setup, fake, monkeypatch)
    rc = cli_data_apply._cmd_run(_ns(definition=str(d),
                                     proposal=str(tmp_path / "apply.proposal.json")))
    assert rc == 1 and "--measurement-sha256" in capsys.readouterr().err


def test_a_card_is_claimed_once_even_by_two_shells_at_once(setup, fake, monkeypatch, capsys):
    """Two shells start the same accepted card: both pass the used_at read,
    only one may get past the claim. Simulated by claiming between them."""
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    ppath = tmp_path / "apply.proposal.json"
    real = cli_data_apply._approval

    def approval_then_other_shell_claims(*a, **kw):
        out = real(*a, **kw)                 # this shell read used_at: empty
        cli_data_apply._claim_card(ppath)    # the other shell claims first
        return out

    monkeypatch.setattr(cli_data_apply, "_approval", approval_then_other_shell_claims)
    assert _run_card(row["text"]) == 1
    assert "이미 실행됐다" in capsys.readouterr().err
    assert not (tmp_path / "bk.bak").exists()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_a_card_refused_before_writing_is_still_spent(setup, fake, monkeypatch, capsys):
    """claunch-muovd decision: the card is spent before the target is checked."""
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO rules VALUES ('r9','new')")   # drift after measure
    conn.commit()
    conn.close()
    assert _run_card(row["text"]) == 1
    capsys.readouterr()
    assert (tmp_path / "apply.proposal.json.used").exists()
    assert _run_card(row["text"]) == 1
    assert "이미" in capsys.readouterr().err


# --------------------------------------------------------------------- #
# claunch-wvu7a: alias collision in rows_written, args bound to the card text
# --------------------------------------------------------------------- #
@pytest.mark.parametrize("col", ["apply_run_sign", "APPLY_RUN_SIGN"])
def test_rows_written_is_not_fooled_by_a_column_named_like_the_alias(tmp_path, col):
    base = (f"CREATE TABLE t(k TEXT, {col} INTEGER, apply_run_sign_1 INTEGER);"
            "INSERT INTO t VALUES ('a', 7, 0), ('b', 3, 0);")
    before = _db_with(tmp_path / "before.db", base)
    after = _db_with(tmp_path / "after.db", base + "DELETE FROM t WHERE k='a';")
    assert apply_run.rows_written(before, after) == 1
    assert apply_run.rows_written(after, before) == 1


def test_run_refuses_args_that_match_an_edited_proposal_but_not_the_card(setup, fake, monkeypatch, capsys):
    """The record's backup and run's --backup are both changed to the same
    other path; only the accepted card text still says bk.bak."""
    tmp_path, db, d = setup
    row = _propose(setup, fake, monkeypatch)
    ppath = tmp_path / "apply.proposal.json"
    other = str((tmp_path / "elsewhere.bak").resolve())
    p = json.loads(ppath.read_text(encoding="utf-8"))
    p["backup"] = other
    ppath.write_text(json.dumps(p), encoding="utf-8")
    argv = shlex.split(row["text"])
    argv[argv.index("--backup") + 1] = other
    assert _run_card(shlex.join(argv)) == 1
    assert "수락된 카드의 값" in capsys.readouterr().err
    assert not (tmp_path / "bk.bak").exists() and not Path(other).exists()
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


@pytest.mark.parametrize("flag", ["--measurement", "definition"])
def test_run_refuses_a_measurement_or_definition_path_other_than_the_card(setup, fake, monkeypatch, capsys, flag):
    """Same bytes at another path: the hashes match, the accepted text does not."""
    tmp_path, db, d = setup
    # An absolute db path, so a byte copy elsewhere still names the same target.
    d.write_text(textwrap.dedent(BASIC).replace("db: real.db", f"db: {db}"), encoding="utf-8")
    row = _propose(setup, fake, monkeypatch)
    argv = shlex.split(row["text"])
    if flag == "definition":
        copy = tmp_path / "copy" / "apply.yaml"
        copy.parent.mkdir()
        copy.write_bytes(d.read_bytes())
        argv[3] = str(copy)
    else:
        copy = tmp_path / "copy.measure.json"
        copy.write_bytes((tmp_path / "apply.measure.json").read_bytes())
        argv[argv.index("--measurement") + 1] = str(copy)
    assert _run_card(shlex.join(argv)) == 1
    assert "수락된 카드의 값" in capsys.readouterr().err
    assert _rows(db, "SELECT name FROM sqlite_master WHERE name='ledger'") == []


def test_card_flags_reads_the_values_the_card_types():
    text = shlex.join(["claunch", "data-apply", "run", "/a b/apply.yaml", "--backup", "/x y.bak",
                       "--measurement-sha256", "abc"])
    assert cli_data_apply._card_flags(text) == {"--backup": "/x y.bak", "--measurement-sha256": "abc"}
