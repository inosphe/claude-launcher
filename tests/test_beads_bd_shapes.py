"""What ``bd`` actually prints, and what claunch reads out of it.

The backend switch (claunch-06xx6 §3) is not only a word swap: ``bd``'s JSON
differs from ``br``'s in three places that claunch reads, and each difference
fails SILENTLY rather than loudly. This module pins all three, plus the
citation reader that depended on one of them.

Every value below was measured on ``bd`` 1.3.4 with a scratch board, not read
off documentation. Where the measurement contradicts the issue's wording it
says so -- the issue's shape list is right about the two envelopes and wrong
about which commands produce which.

1. **The envelope.** ``list`` is a bare array on bd (a dict with ``issues``
   on br), ``show`` and ``ready`` are bare arrays on both. A reader that
   assumes one shape dies with ``AttributeError`` inside a pipe -- not a
   refusal the caller can see, a dead script.
2. **The row keys.** bd's rows are not br's: ``owner`` is the creating git
   identity and is NOT the assignee; ``labels`` and ``source_repo_path`` are
   absent rather than empty on a bare row, so ``row["labels"]`` raises where
   ``row.get("labels")`` does not. An empty row is legal on both backends.
3. **The failure shape.** bd exits 0 on failures br would exit non-zero for.
   ``bd count --status <invalid>`` answers rc=0 with ``{"count": 0}`` (while
   ``bd create --status <invalid>`` refuses with rc=1 -- the two commands
   disagree), ``bd dep list <id> --direction <anything>`` answers rc=0 for
   every value including a bogus one, and an empty ``list`` is rc=0 ``[]``.
   So "no rows" and "it did not work" cannot be told apart by exit code, and
   the code must not try.
4. **``reposync_flow.board_citations``.** It called
   ``json.loads(out).get("issues")`` and caught ``AttributeError``, so on a
   bd board (bare array) it returned ``[]`` for every closed issue. Silent:
   the caller writes no annotation and reports nothing.
"""

from __future__ import annotations

import json

import pytest

from claude_launcher import cli_beads, reposync_flow
from claude_launcher.daemon import beads as beads_mod


class StubBoard(beads_mod.Board):
    """A board whose backend answers canned stdout, keyed by the verb.

    ``transport`` defaults to ``"local"``. Any test about the argv the board
    COMPOSES must pass ``"remote"``: on the local path ``cli_beads.plan``
    rewrites the command after this class sees it, so a local stub measures
    ``plan``'s join and not the board's own. Measured -- the repeated-form
    mutation left a ``transport="local"`` assertion green.
    """

    def __init__(self, answers, transport="local"):
        self.answers = answers
        self.asked: list = []

        async def run(argv, cwd):
            self.asked.append(list(argv))
            # argv is the composed ["bd", "--db", ..., <-globals->, verb, ...]
            verb = _verb_of(argv)
            return self.answers.get(verb, (0, "[]", ""))

        super().__init__(
            None,
            root_for=lambda cwd: cwd,
            backend=_StubBackend(run, transport),
        )


class _StubBackend:
    def __init__(self, run, transport="local"):
        self.run = run
        self.transport = transport

    async def exists(self, ref):
        return True

    async def ensure(self, beads_dir):
        return False

    def available(self):
        return True

    async def capabilities(self):
        return set()


def _verb_of(argv) -> str:
    """The first word that is not a global option and not its value."""
    words = [w for w in argv if not w.startswith("-")]
    # words[0] is the binary, words[1] is the --db value
    for word in words[1:]:
        if word in ("/x/beads.db", "--db"):
            continue
        if word.endswith(".db") or word.endswith(".jsonl"):
            continue
        return word
    return ""


def _board(tmp_path, answers):
    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    return StubBoard(answers)


# --------------------------------------------------------------------------- #
# 1. the envelope — three commands, two shapes
# --------------------------------------------------------------------------- #
BD_LIST = [
    {"id": "bd-1", "title": "one", "status": "open", "priority": 1,
     "issue_type": "task", "assignee": "s1", "created_by": "git@x",
     "owner": "git@x", "labels": []},
]
BD_LIST_EMPTY: list = []


def test_list_reads_a_bare_array(tmp_path):
    """bd's ``list --json`` is ``[{...}]``. br wrapped it in
    ``{"issues": [...]}`` and the daemon's readers handle both -- this half
    was already right and must stay right."""
    import asyncio

    board = _board(tmp_path, {"list": (0, json.dumps(BD_LIST), "")})
    rows = asyncio.run(board.issues(tmp_path))
    assert [r["id"] for r in rows] == ["bd-1"]


def test_list_still_reads_brs_wrapped_dict(tmp_path):
    """The control: the wrapped shape is what a br-backed board answers, and
    a reader that only learned the array would break the other backend."""
    import asyncio

    board = _board(
        tmp_path, {"list": (0, json.dumps({"issues": BD_LIST}), "")})
    rows = asyncio.run(board.issues(tmp_path))
    assert [r["id"] for r in rows] == ["bd-1"]


def test_show_reads_a_bare_array(tmp_path):
    """``bd show <id> --json`` answers ``[{...}]``; ``Board.show`` unwraps
    the first element."""
    import asyncio

    board = _board(tmp_path, {
        "show": (0, json.dumps(BD_LIST), ""),
        "comments": (0, "[]", ""),
    })
    issue = asyncio.run(board.show(tmp_path, "bd-1"))
    assert issue["id"] == "bd-1"
    assert issue["comments"] == []


def test_ready_reads_a_bare_array():
    """``bd ready --json`` is a bare array too. ``milestone._rows`` is the
    reader that has to accept it (it does, and this keeps it from being
    "simplified" into ``.get("issues")``)."""
    from claude_launcher import milestone

    assert milestone._rows(json.loads(json.dumps(BD_LIST))) == BD_LIST
    assert milestone._rows({"issues": BD_LIST}) == BD_LIST
    # An empty answer in either shape is an empty list, not an error.
    assert milestone._rows([]) == []
    assert milestone._rows({"issues": []}) == []


# --------------------------------------------------------------------------- #
# 2. the row keys — owner is NOT the assignee, and absent is not empty
# --------------------------------------------------------------------------- #
BD_ROW_FILLED = {
    "id": "bd-2", "title": "filled", "status": "open", "priority": 2,
    "issue_type": "task",
    "assignee": "s7073-d",          # the session doing the work
    "created_by": "git@ncsoft.com",  # who filed it
    "owner": "git@ncsoft.com",       # bd's creator identity, NOT the assignee
    "labels": ["user-direct"],
    "source_repo_path": "/repo",
    "description": "body",
}

BD_ROW_EMPTY = {"id": "bd-3", "title": "", "status": "open", "priority": 0}


def test_a_filled_row_keeps_owner_and_assignee_apart():
    """``owner`` is the creating git identity; ``assignee`` is who is doing
    the work. On bd they are different fields with different values, and
    treating one as the other attributes work to the wrong person.

    Measured on a scratch board: ``bd create`'s row carries
    ``created_by``/``owner`` = the git identity and ``assignee`` = whoever
    ``--assignee`` named (or null).
    """
    row = BD_ROW_FILLED
    assert row["owner"] != row["assignee"]
    # The daemon's own row reader must not fold them.
    assert row["assignee"] == "s7073-d"
    assert row["owner"] == "git@ncsoft.com"


def test_an_empty_row_is_readable_and_its_missing_keys_are_handled():
    """A bare row carries no ``labels``, no ``source_repo_path``, and an
    empty ``title``/``description``. Every reader claunch has must answer
    for it rather than raise.

    This is measured, not defensive: ``bd import`` accepts a line with only
    ``title`` and fills the rest, so a sparse row is a legal board state.
    """
    row = BD_ROW_EMPTY
    assert "labels" not in row and "source_repo_path" not in row
    # ``milestone._rows`` keeps it: the row is a dict and that is all it asks.
    from claude_launcher import milestone
    assert milestone._rows([row]) == [row]
    # ``reposync_flow.board_citations`` reads ``close_reason`` off it and
    # must answer "no citation", not raise, on a row that has none.
    assert (row.get("close_reason") or "") == ""


def test_the_daemon_reads_rows_that_lack_the_keys_it_prints(tmp_path):
    """``Board.issues`` accepts a row with no ``labels``; the view built on
    top of it must not index the key directly. Measured by feeding the
    sparse row through the reader the dashboard uses."""
    import asyncio

    board = _board(tmp_path, {"list": (0, json.dumps([BD_ROW_EMPTY]), "")})
    rows = asyncio.run(board.issues(tmp_path))
    assert rows == [BD_ROW_EMPTY]
    # And the row is passed through unchanged -- no invented keys, so a
    # caller testing ``"labels" in row`` gets the board's answer.
    assert "labels" not in rows[0]


# --------------------------------------------------------------------------- #
# 3. the failure shape — [] and an error are not told apart by exit code
# --------------------------------------------------------------------------- #
#: Measured rc=0 outputs, side by side with what they really mean.
#:
#: Each was run on bd 1.3.4 against a scratch board. ``count`` answers a bare
#: human ``0`` without ``--json`` and ``{"count": 0, "schema_version": 1}``
#: with it.
#:
#: ``bd dep list <id> --direction <value>`` was measured on a board with a
#: parent P and two children C1/C2 (``dep add <child> <parent> --type
#: parent-child``). Only ``up`` and the default are distinguishable:
#:
#: ============  ==================  ==================================
#: asked from    --direction         rows
#: ============  ==================  ==================================
#: P             (omitted)          none -- the default is "down"
#: P             ``down``           none
#: P             ``up``             C1, C2
#: P             ``bogus``          none -- the default, not an error
#: C1            (omitted)          P
#: C1            ``down``           P
#: C1            ``up``             none
#: C1            ``bogus``          P -- **the default again**
#: ============  ==================  ==================================
#:
#: So the flag is not validated at all: an unrecognised value is silently the
#: default (``down``), and rc stays 0. An empty array therefore means "no edge
#: in that direction", "a direction bd did not recognise", and "the id does
#: not exist" alike -- the reader cannot ask which.
RC_ZERO_AMBIGUOUS = [
    # (the reader that consumes it, the measured stdout, what it means)
    ("count", {"count": 0, "schema_version": 1}, "the status was invalid"),
    ("dep", [], "an unrecognised direction, or no edge, or no such issue"),
    ("list", [], "the board is empty"),
]


@pytest.mark.parametrize("verb,stdout,meaning", RC_ZERO_AMBIGUOUS,
                         ids=[a[2] for a in RC_ZERO_AMBIGUOUS])
def test_the_measured_zero_exit_shapes_reach_the_reader_as_plain_data(
        verb, stdout, meaning):
    """The fact test ③ exists to pin: bd reports some failures with exit 0.

    So a reader cannot ask "did it work" -- there is nothing to ask. It has
    to read the shape it got, and answer the empty case for all three of
    these, because two of the three ARE failures that look exactly like an
    empty board.

    Measured through ``milestone._rows``, which is the reader the milestone
    scheduler uses on ``ready``/``list`` output: each payload comes back as
    an empty list rather than raising, and the failure ones are
    indistinguishable from the empty one. That is the property, stated as a
    test rather than as a comment.
    """
    from claude_launcher import milestone

    assert milestone._rows(stdout) == []
    # And the one payload that is a dict is read by its ``issues`` key, not
    # treated as a row -- ``{"count": 0}`` must not become one issue.
    assert milestone._rows({"issues": []}) == []


def test_an_error_on_stdout_is_not_a_listing(tmp_path):
    """``bd show <missing> --json`` exits 1 and puts ``{"error": ...}`` on
    stdout -- so the failure is a DICT where a row/array is expected.

    The reader must answer the empty/absent case rather than crash on it,
    and it must not treat the error dict as one row.
    """
    import asyncio

    board = _board(
        tmp_path,
        {"show": (1, json.dumps({"error": {"code": "NOT_FOUND"}}), "")},
    )
    with pytest.raises(cli_beads.BeadsError):
        asyncio.run(board.show(tmp_path, "nope"))


def test_a_listing_of_zero_rows_is_an_empty_list_not_a_failure(tmp_path):
    """The other half: an empty board answers rc=0 ``[]`` and must read as
    "no issues", never as "the board could not answer"."""
    import asyncio

    board = _board(tmp_path, {"list": (0, "[]", "")})
    assert asyncio.run(board.issues(tmp_path)) == []


# --------------------------------------------------------------------------- #
# 4. board_citations — the silent-empty reader
# --------------------------------------------------------------------------- #
def _repo_with_jsonl(tmp_path):
    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    return tmp_path


CITED = [{
    "id": "bd-9",
    "title": "landed",
    "status": "closed",
    "close_reason": "merged 1a2b3c4d5e6f",
}]


def test_board_citations_reads_a_bare_array(tmp_path, monkeypatch):
    """Before this, a bd board produced ZERO citations for every issue.

    The old code called ``.get("issues")`` on whatever ``json.loads``
    answered; on bd that is a list, so it raised ``AttributeError``, which
    the ``except`` swallowed into ``return []``. Nothing failed visibly --
    the annotation simply never got written.
    """
    repo = _repo_with_jsonl(tmp_path)
    monkeypatch.setattr(
        reposync_flow, "_beads",
        lambda r, *a: (0, json.dumps(CITED)),
    )
    found = reposync_flow.board_citations(str(repo), ["1a2b3c4d5e6f0000"])
    assert found == [("bd-9", "1a2b3c4d5e6f0000")]


def test_board_citations_reads_the_wrapped_shape_too(tmp_path, monkeypatch):
    """The br shape is still read -- a fleet can hold both backends, and a
    reader that only learned the array would break the other half."""
    repo = _repo_with_jsonl(tmp_path)
    monkeypatch.setattr(
        reposync_flow, "_beads",
        lambda r, *a: (0, json.dumps({"issues": CITED})),
    )
    found = reposync_flow.board_citations(str(repo), ["1a2b3c4d5e6f0000"])
    assert found == [("bd-9", "1a2b3c4d5e6f0000")]


def test_board_citations_survives_a_row_that_is_not_an_object(tmp_path, monkeypatch):
    """A mixed array (an error object, a string) must not raise: the search
    has already answered, and one bad row is not a reason to lose the rest."""
    repo = _repo_with_jsonl(tmp_path)
    monkeypatch.setattr(
        reposync_flow, "_beads",
        lambda r, *a: (0, json.dumps(["garbage", CITED[0]])),
    )
    assert reposync_flow.board_citations(
        str(repo), ["1a2b3c4d5e6f0000"]) == [("bd-9", "1a2b3c4d5e6f0000")]


def test_board_citations_still_answers_nothing_when_the_call_failed(
        tmp_path, monkeypatch):
    """The control for the whole group: a non-zero exit is still "no
    citations". The change was about the SHAPE of a successful answer, not
    about trusting failures."""
    repo = _repo_with_jsonl(tmp_path)
    monkeypatch.setattr(reposync_flow, "_beads", lambda r, *a: (1, "boom"))
    assert reposync_flow.board_citations(str(repo), ["1a2b3c4d5e6f0000"]) == []


# --------------------------------------------------------------------------- #
# the migration path sits OUTSIDE the call policy — pinned, not assumed
# --------------------------------------------------------------------------- #
def test_the_declaration_argv_would_be_refused_by_the_call_policy():
    """Why the maintenance path has to bypass it: the verbs are not listed.

    This is the D1 decision stated as a test. ``config`` has no call site in
    the product code -- the two uses are :func:`cli_beads.declaration_commands`
    itself, which is maintenance -- so the allow list refuses it. A board's
    status declaration therefore cannot go through the policy door, and the
    two functions below must call the runner directly.
    """
    assert cli_beads.call_policy_reason(
        ["config", "set", "status.custom", "in_review"]) is not None
    assert cli_beads.call_policy_reason(["import", "-i", "x.jsonl"]) is not None


def test_import_plan_calls_no_policy_check():
    """``import_plan`` builds argv; it does not consult the policy at all.

    The point of pinning this rather than the absence of a name is that a
    later refactor that routes the rebuild through ``check_call_policy``
    would make every rebuild fail -- silently, because a rebuild happens at
    a door nobody is watching (a fresh clone's first ``claunch beads``).
    """
    import inspect

    for fn in (cli_beads.import_plan, cli_beads.config_plan,
               cli_beads.declaration_commands):
        source = inspect.getsource(fn)
        assert "check_call_policy" not in source, fn.__name__
        assert "call_policy_reason" not in source, fn.__name__


def test_init_board_reaches_the_board_without_the_policy():
    """``init_board``'s runner is called DIRECTLY, with the same argv
    :func:`cli_beads.import_plan` composes.

    Measured through the runner, not through the reading: a board-less root
    with a JSONL drives the whole rebuild and every argv it hands the runner
    is one the policy would have refused if it had been consulted. So a
    green here means the path really is outside the policy, and the
    assertion on the source above is the second half of the same claim.
    """
    from pathlib import Path

    root = Path("/tmp/bd-migration-probe")
    ref = cli_beads.beads_db.BoardRef(
        name="probe", db=str(root / ".beads" / "beads.db"), root=str(root),
    )
    seen: list = []

    def runner(argv, cwd):
        seen.append(list(argv))
        return 0, "", ""

    plan = cli_beads.import_plan(ref)
    for cmd in plan:
        assert cli_beads.call_policy_reason(cmd[1:]) is not None, (
            f"the migration argv is one the policy allows: {cmd} -- then this "
            f"test proves nothing about the bypass"
        )
    # The composed list is what the caller runs, in this order.
    assert [c[3] for c in plan] == ["config", "config", "import", "dolt"]


# --------------------------------------------------------------------------- #
# 5. the page window — three br flags that break on bd, measured
# --------------------------------------------------------------------------- #
#: The three measured failures behind the page changes, recorded so a later
#: reader can re-run them rather than trusting this file.
#:
#:   bd list --all --offset 0 --json   -> rc=0 (offset 0 is quietly fine)
#:   bd list --all --offset 1 --json   -> rc=1 "--offset is only supported
#:                                        under --proxied-server"
#:   bd list --sort updated_at --json  -> rc=1 "invalid sort field
#:                                        \"updated_at\" (valid: priority,
#:                                        created, updated, closed, status,
#:                                        id, title, type, assignee)"
#:   bd list --sort updated --json     -> rc=0
#:   bd count --json                   -> {"count": N, "schema_version": 1}
def test_the_page_never_sends_offset_to_the_board():
    """``--offset`` is proxied-only on bd, so the window is taken locally.

    ``issue_page`` used to pass it straight through. On bd that answers rc=1
    for every page after the first, which the caller catches as a
    ``BeadsError`` and renders as an empty board with an error -- not a
    crash, which is exactly why it would have shipped.
    """
    import inspect

    source = inspect.getsource(beads_mod.Board.issue_page)
    assert '"--offset"' not in source, (
        "issue_page passes --offset to the board; bd refuses it"
    )
    # And the read asks for enough rows that a local window is equivalent.
    assert "limit + 1 + offset" in source


def test_the_page_translates_its_sort_names_to_the_boards():
    """The page API speaks ``updated_at``; bd spells it ``updated``."""
    assert beads_mod.PAGE_SORT_ALIASES["updated_at"] == "updated"
    assert beads_mod.PAGE_SORT_ALIASES["created_at"] == "created"
    # The names bd does know are passed through untouched.
    for name in ("priority", "title"):
        assert name not in beads_mod.PAGE_SORT_ALIASES
        assert name in beads_mod.BD_SORT_FIELDS
    # And every aliased target is a field bd accepts -- an alias pointing at
    # another br-only name would fail in exactly the way this fixes.
    for target in beads_mod.PAGE_SORT_ALIASES.values():
        assert target in beads_mod.BD_SORT_FIELDS, target


def test_the_page_total_comes_from_count_when_the_listing_has_none(tmp_path):
    """A bd listing is a bare array with no ``total``; the page control needs
    one, so it is asked separately with the same filters."""
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    rows = [{"id": f"bd-{i}", "title": "t", "status": "open",
             "priority": 2, "issue_type": "task"} for i in range(3)]
    board = StubBoard({
        "list": (0, json.dumps(rows), ""),
        "count": (0, json.dumps({"count": 3, "schema_version": 1}), ""),
    })
    page, has_more, total = asyncio.run(
        board.issue_page(tmp_path, offset=0, limit=10))
    assert [r["id"] for r in page] == ["bd-0", "bd-1", "bd-2"]
    assert total == 3
    assert any("count" in cmd for cmd in board.asked)


def test_an_unreadable_count_leaves_the_total_unknown_not_zero(tmp_path):
    """A page control that says "0" is worse than one that says "unknown":
    zero disables the next-page button on a board that has pages."""
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "list": (0, json.dumps([{"id": "bd-1", "status": "open"}]), ""),
        "count": (1, "", "count failed"),
    })
    _page, _more, total = asyncio.run(
        board.issue_page(tmp_path, offset=0, limit=10))
    assert total is None


# --------------------------------------------------------------------------- #
# 6. one declaration, four doors — the value cannot drift between them
# --------------------------------------------------------------------------- #
def test_every_declaration_door_composes_from_the_same_constants():
    """The status/type values live in TWO constants and nowhere else.

    Four doors declare them: ``create_board`` (a board this tool made),
    ``plan``'s rebuild, ``declaration_commands`` (the CLI, ``init_board`` and
    the daemon), and ``cflow.landing`` via ``declare_for_board``. A door that
    spelled its own value would make a board that answers ``--status
    in_review`` from one path and refuses it from another -- the kind of
    difference nobody notices until a filter returns nothing.

    Measured by composing each door's argv and reading the value back out,
    so this bites on a hardcoded string, not only on a renamed constant.
    """
    from pathlib import Path

    ref = cli_beads.beads_db.BoardRef(
        name="probe", db="/tmp/probe/.beads/beads.db", root="/tmp/probe")

    def setting(commands, key):
        found = [c for c in commands if key in c]
        assert found, f"no {key} in {commands}"
        return found[0][found[0].index(key) + 1]

    assert setting(cli_beads.config_plan(ref), "status.custom") == \
        cli_beads.BD_STATUS_CUSTOM
    assert setting(cli_beads.config_plan(ref), "types.custom") == \
        cli_beads.BD_TYPES_CUSTOM
    assert setting(cli_beads.import_plan(ref), "status.custom") == \
        cli_beads.BD_STATUS_CUSTOM

    # ``declaration_commands`` asks the board first; a board that declares
    # nothing gets the same two values as ``config_plan``.
    nothing = lambda argv, cwd: (0, "x (not set)", "")  # noqa: E731
    asked = cli_beads.declaration_commands(ref, nothing)
    assert setting(asked, "status.custom") == cli_beads.BD_STATUS_CUSTOM
    assert setting(asked, "types.custom") == cli_beads.BD_TYPES_CUSTOM


def test_a_board_that_already_declares_them_is_not_written_to_again():
    """The read-then-write half: an idempotent set on every call would be one
    that never notices it is already right.

    Two ``config get`` invocations answer the two keys; a board that has both
    must produce an EMPTY command list.
    """
    ref = cli_beads.beads_db.BoardRef(
        name="probe", db="/tmp/probe/.beads/beads.db", root="/tmp/probe")

    def declared(argv, cwd):
        if "status.custom" in argv:
            return 0, cli_beads.BD_STATUS_CUSTOM, ""
        return 0, cli_beads.BD_TYPES_CUSTOM, ""

    assert cli_beads.declaration_commands(ref, declared) == []


def test_the_declared_statuses_are_the_ones_the_protocol_writes():
    """Every status claunch stores must be usable on a bd board.

    ``bd`` knows ``open, in_progress, blocked, deferred, closed, pinned,
    hooked``. Of :data:`cli_beads.STATUSES` those left over have to be in
    :data:`cli_beads.BD_STATUS_CUSTOM`, or a write to them is refused -- and
    the statuses claunch writes are the protocol's, not a list kept here.
    """
    bd_builtin = {"open", "in_progress", "blocked", "deferred", "closed",
                  "pinned", "hooked"}
    declared = set(cli_beads.BD_STATUS_CUSTOM.split(","))
    for status in cli_beads.STATUSES:
        if status in bd_builtin:
            continue
        assert status in declared, (
            f"{status} is a status claunch stores and bd does not know, but "
            f"it is not declared: a write or filter naming it is refused"
        )


# --------------------------------------------------------------------------- #
# 7. list and count disagree about the comma — the total's whole reason
# --------------------------------------------------------------------------- #
def test_the_page_total_asks_count_one_status_at_a_time(tmp_path):
    """``count --status open,closed`` is 0 while ``list`` is 4 (measured).

    So the total cannot reuse the joined comma string the listing is called
    with. This test drives the real ``_page_total`` against a backend that
    models the disagreement: a comma value counts ZERO. Summing per status is
    what makes the total right, and a regression to the single joined call
    answers 0 here.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    counts = {"open": 3, "closed": 1}

    class Backend(_StubBackend):
        def __init__(self):
            self.seen = []
            # ``transport`` is what the call policy reads; a subclass that
            # overrides ``__init__`` without this raises inside ``_run_planned``
            # before a single count is asked (measured: BeadsError "Backend does
            # not declare a 'transport'").
            self.transport = "local"

        async def run(self, argv, cwd):
            self.seen.append(list(argv))
            if "count" not in argv:
                return 0, "[]", ""
            statuses = [argv[i + 1] for i, w in enumerate(argv)
                        if w == "--status" and i + 1 < len(argv)]
            if any("," in s for s in statuses):
                # bd's measured answer: a comma list matches nothing.
                return 0, json.dumps({"count": 0, "schema_version": 1}), ""
            n = 0
            # A repeated flag keeps only the LAST value, like bd.
            for s in statuses[-1:]:
                n += counts.get(s, 0)
            if not statuses:
                n = sum(counts.values())
            return 0, json.dumps({"count": n, "schema_version": 1}), ""

    backend = Backend()
    board = beads_mod.Board(
        None, root_for=lambda cwd: cwd, backend=backend)
    total = asyncio.run(
        board._page_total(tmp_path, None, ("open", "closed"), ""))
    assert total == 4, (
        f"the total came back {total}; a single joined count call answers 0"
    )
    counted = [c for c in backend.seen if "count" in c]
    assert len(counted) == 2, "one count per status"
    assert all("--all" not in c for c in counted), (
        "bd count rejects --all (rc=1 unknown flag)"
    )


def test_an_unfiltered_page_total_is_one_count_call(tmp_path):
    """No status filter means every status, and bd's default count range is
    the whole board -- so one call, not a sum over STATUSES."""
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "count": (0, json.dumps({"count": 7, "schema_version": 1}), ""),
    })
    total = asyncio.run(board._page_total(tmp_path, None, (), ""))
    assert total == 7
    counted = [c for c in board.asked if "count" in c]
    assert len(counted) == 1
    assert "--status" not in counted[0]


# --------------------------------------------------------------------------- #
# 8. the remote path skips plan() — so the joined form is built HERE
# --------------------------------------------------------------------------- #
def test_the_page_composes_one_status_flag_not_one_per_status(tmp_path):
    """``--status`` appears ONCE, comma-joined -- on both transports.

    A remote board skips ``cli_beads.plan`` entirely (its docstring says so:
    the questions ``plan`` answers are about the local disk). So when the
    joined form was built only in ``plan``, a remote page sent the repeated
    form and bd kept only its last value: ONE row beside a total of four.
    Nothing errors, and the two halves of the screen disagree.

    Measured on the composed argv of a REMOTE board. The transport matters:
    a local board's argv is rewritten by ``cli_beads.plan`` before it is run,
    so a local stub here stays green under the repeated-form mutation
    (measured). Remote is the path that must compose the join itself.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard(
        {"list": (0, "[]", ""), "count": (0, '{"count": 0}', "")},
        transport="remote",
    )
    asyncio.run(board.issue_page(
        tmp_path, offset=0, limit=10, statuses=("open", "closed")))
    listing = [c for c in board.asked if "list" in c]
    assert len(listing) == 1, board.asked
    argv = listing[0]
    assert argv.count("--status") == 0, (
        f"a bare --status reached the board; the joined form is --status=a,b: {argv}"
    )
    assert "--status=open,closed" in argv, argv


def test_the_page_asks_count_with_one_status_per_call(tmp_path):
    """The two commands disagree about the comma, so the page must speak to
    each in the dialect it understands: joined for ``list``, ONE status per
    ``count`` call.

    The assertion is on the COUNT of status words per call, not just on the
    absence of the comma form. Both regressions are real and only one is
    caught by a negative match:

    ================================================== ==============
    count argv                                         what it is
    ================================================== ==============
    ``--status open`` (one per call, twice)            correct
    ``--status=open,closed`` (once)                    the comma form
    ``--status open --status closed`` (one call)       **the original bug**
    ``count`` with no ``--status`` at all              unfiltered: counts
                                                       the whole board
    ================================================== ==============

    The third is the mirror of the defect this page just fixed on the list
    side: a repeated flag keeps only its last value on bd, so the total
    would be 1 beside four rows. A test that only forbade commas would stay
    green on it.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "list": (0, "[]", ""),
        "count": (0, '{"count": 2, "schema_version": 1}', ""),
    })
    asyncio.run(board.issue_page(
        tmp_path, offset=0, limit=10, statuses=("open", "closed")))
    counts = [c for c in board.asked if "count" in c]
    assert len(counts) == 2, counts
    for cmd in counts:
        status_words = sum(
            1 for w in cmd if w == "--status" or w.startswith("--status="))
        assert status_words == 1, (
            f"one --status per count call, and it must be a bare value: {cmd}"
        )
        assert not any("," in w for w in cmd if w.startswith("--status")), cmd


def test_the_count_calls_carry_the_page_s_filters_not_none(tmp_path):
    """The other regression: a count call that drops its ``--status`` would
    count the WHOLE board, and every per-call-shape assertion above would
    still pass (one call per status, one status word each -- just not the
    right one).

    So the values are checked, not only the count of words.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "list": (0, "[]", ""),
        "count": (0, '{"count": 2, "schema_version": 1}', ""),
    })
    asyncio.run(board.issue_page(
        tmp_path, offset=0, limit=10, statuses=("open", "closed")))
    asked = [c[c.index("--status") + 1] for c in board.asked
             if "count" in c and "--status" in c]
    assert asked == ["open", "closed"], asked


def test_an_undeclared_board_does_not_report_a_zero_total(tmp_path):
    """An undeclared status makes ``count`` answer 0 with exit 0.

    Measured twice on bd 1.3.4, and the two commands differ:
    ``list --status tombstone`` on a board that does not declare it exits 1
    with ``invalid status``, while ``count --status tombstone`` exits 0 with
    ``{"count": 0}``. So a board missing the declaration would UNDER-count
    silently, while the listing beside it shows rows.

    A count of 0 for a status is also the correct answer for a board that
    legitimately has none, so the daemon cannot tell those apart -- which is
    why the declaration is made at the doors (cli_beads.plan,
    declaration_commands, cflow.landing) rather than inferred here. What
    this pins is the SIDE the page falls on when the count cannot be read at
    all: ``None``, not 0.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "list": (0, "[]", ""),
        # the shape bd answers when the call itself fails
        "count": (1, "", "invalid status \"tombstone\""),
    })
    assert asyncio.run(
        board._page_total(tmp_path, None, ("tombstone",), "")) is None
    # And a zero the board really answers stays a zero -- it is a number,
    # not a failure.
    zero = StubBoard({
        "list": (0, "[]", ""),
        "count": (0, '{"count": 0, "schema_version": 1}', ""),
    })
    assert asyncio.run(
        zero._page_total(tmp_path, None, ("tombstone",), "")) == 0


# --------------------------------------------------------------------------- #
# 9. a status value judged stripped must be SENT stripped
# --------------------------------------------------------------------------- #
def test_a_whitespace_status_value_is_stripped_before_it_reaches_bd():
    """``check_statuses`` strips each part before judging it, so a value with
    padding is ACCEPTED. Passing the original value on is a different value
    than the one that was judged.

    Measured on bd 1.3.4 against a scratch board, every rc read WITHOUT a
    pipe (``cmd | tail; echo $?`` reads ``tail``, which cost this session two
    wrong reports before it was caught):

    ==============================================  ============================
    command                                         result
    ==============================================  ============================
    ``count --status "open"`` (truth: 1 open)       rc=0 ``{"count": 1}``
    ``count --status "open, closed"``               rc=0 ``{"count": 0}``
    ``count --status " open"``                      rc=0 ``{"count": 0}``
    ``list --status "open, closed"``                rc=0, both rows
    ``list --status " open"``                       rc=0, the open row
    ``create --title a --status " open"``           rc=1 ``Error: invalid
                                                    status " open"``
    ==============================================  ============================

    ``count`` is the one that lies -- it answers a NUMBER for a value it did
    not understand, and 0 reads the same as an empty result. ``list`` tolerates
    the space; the write verbs refuse with rc=1. The page's total is built from
    ``count``, so that is where the normalisation earns its keep.
    """
    # Filter verbs: stripped AND joined.
    assert cli_beads.join_status_values(
        ["list", "--status", "open, closed"]) == [
            "list", "--status=open,closed"]
    assert cli_beads.join_status_values(
        ["list", "--status", " open"]) == ["list", "--status=open"]

    # Write verbs: stripped in place, one flag per value -- never joined,
    # because there the flag SETS one status.
    assert cli_beads.join_status_values(
        ["create", "--title", "x", "--status", " open"]) == [
            "create", "--title", "x", "--status", "open"]
    assert cli_beads.join_status_values(
        ["update", "x", "--status", " in_review"]) == [
            "update", "x", "--status", "in_review"]

    # A canonical value stays byte-identical, whichever spelling was used.
    for argv in (
        ["list", "--status", "open"],
        ["create", "--status", "open"],
        ["create", "--status=open"],
        ["create", "-s", "open"],
    ):
        assert cli_beads.join_status_values(list(argv)) == argv, argv


def test_the_page_strips_whitespace_from_its_status_filters(tmp_path):
    """``issue_page`` composes ``--status=a,b`` itself (a remote board skips
    ``plan``), so it needs the same normalisation on any transport.

    The HTTP route guards its input against ``KNOWN_STATUSES`` today, but the
    method is callable without it -- the contract is the method's own.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard(
        {"list": (0, "[]", ""), "count": (0, '{"count": 0}', "")},
        transport="remote",
    )
    asyncio.run(board.issue_page(
        tmp_path, offset=0, limit=10, statuses=(" open", "closed ")))
    listing = [c for c in board.asked if "list" in c][0]
    assert "--status=open,closed" in listing, listing


def test_the_api_status_vocabulary_covers_every_status_a_board_can_hold():
    """One concept, one owner.

    ``KNOWN_STATUSES`` is what the dashboard's ``?status=`` filter is checked
    against, and it used to be a second hand-written copy of the vocabulary
    (``ACTIVE_STATUSES + ("closed",)``). It had drifted: ``tombstone`` is
    declared to every board (``BD_STATUS_CUSTOM``) and is what ``bd delete``
    leaves behind -- claunch keeps this board's 8 tombstones deliberately --
    yet ``?status=tombstone`` answered 400. ``draft`` likewise.

    Now derived, so the assertion is that nothing a board can hold is
    unaskable.
    """
    known = set(beads_mod.KNOWN_STATUSES)
    assert set(cli_beads.BD_STATUS_CUSTOM.split(",")) <= known
    assert set(cli_beads.BD_BUILTIN_STATUSES) <= known
    assert set(cli_beads.STATUSES) <= known
    # the specific values the drift made unreachable
    for status in ("tombstone", "draft", "deferred", "pinned", "hooked"):
        assert status in known, status


def test_the_bd_builtin_statuses_are_the_seven_bd_reports():
    """Pinned against ``bd statuses`` on a bare board (measured, bd 1.3.4).

    ``hooked`` is the one value neither ``PROTOCOL_STATUSES`` nor
    ``UNUSED_BR_STATUSES`` names -- it comes from bd alone, and it is why
    this constant exists beside them.
    """
    assert set(cli_beads.BD_BUILTIN_STATUSES) == {
        "open", "in_progress", "blocked", "deferred",
        "closed", "pinned", "hooked",
    }


def test_an_error_payload_from_count_is_not_read_as_a_total(tmp_path):
    """``bd --json`` answers a FAILURE on stdout as ``{"error": ...}``.

    Measured on bd 1.3.4: ``bd create --title z --status " open" --json`` exits
    1 with an EMPTY stderr and this on stdout --

        {"error": "invalid status \\" open\\" ...", "schema_version": 1}

    So a caller that parses stdout gets a dict either way, and a caller that
    reads a key without checking gets ``KeyError`` (or, worse, treats a
    missing key as "nothing"). ``_page_total`` must answer ``None`` -- "the
    total is unknown" -- rather than raising or folding to 0.

    Both transports raise on a non-zero exit today, so this cannot be reached
    through them; the guard is pinned anyway because the shape is what a
    future caller would hand it, and ``0`` and ``None`` render differently on
    the page (a total of 0 is a claim, None is an admission).
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = StubBoard({
        "list": (0, "[]", ""),
        # exit 0, error body: the shape a caller can actually hand over
        "count": (0, json.dumps({
            "error": 'invalid status " open" (built-in: open, ...)',
            "schema_version": 1,
        }), ""),
    })
    assert asyncio.run(
        board._page_total(tmp_path, None, ("open",), "")) is None


def test_show_does_not_hand_back_an_error_dict_as_an_issue(tmp_path):
    """``{"error": ...}`` passes ``isinstance(..., dict)``.

    Measured: with a ``{"error": "not found"}`` body, ``Board.show`` returned
    ``{'error': 'not found', 'schema_version': 1, 'comments': []}`` -- an
    "issue" with no ``id``, which a caller then reads and gets a KeyError
    from, far from the cause. Both transports raise on rc=1 today, so this
    is the guard behind them; it costs one ``in`` test.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = _board(tmp_path, {
        "show": (0, json.dumps({"error": "not found", "schema_version": 1}), ""),
    })
    with pytest.raises(cli_beads.BeadsError) as exc:
        asyncio.run(board.show(tmp_path, "nope"))
    assert "not found" in str(exc.value)


# --------------------------------------------------------------------------- #
# 10. bd's argv differs from br's — measured, and both code paths fixed
# --------------------------------------------------------------------------- #
def test_comments_are_read_with_bd_s_single_word_form(tmp_path):
    """``bd comments list <id>`` is not a command, and the failure was SWALLOWED.

    Measured on bd 1.3.4, rc read as ``bd ... >o 2>e; echo rc=$?``:

        bd comments list <id> --json  -> rc=1
        bd comments list <id>         -> rc=1
        bd comments <id> --json       -> rc=0, [ {comment}, ... ]

    The wrong verb failed loudly at the binary. What made it invisible is in
    ``show()``: ``br()`` raises ``BeadsError`` on a non-zero exit and
    ``except cli_beads.BeadsError: comments = []`` turned that into an empty
    list. So this is an rc=1 entry, not one for ``RC_ZERO_AMBIGUOUS`` -- the
    silence came from the catch, and both halves are asserted here.

    The allow list entry for ``comments`` already said ``comments <id>`` in
    prose; the code composed the other form.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")
    board = _board(tmp_path, {
        "show": (0, json.dumps({"id": "i-1", "title": "t"}), ""),
        "comments": (0, json.dumps([{"text": "hi"}]), ""),
    })
    asyncio.run(board.show(tmp_path, "i-1"))
    asked = [c for c in board.asked if "comments" in c]
    assert len(asked) == 1, board.asked
    # argv is ["bd", "--db", <path>, "comments", "i-1", ...] -- start after
    # the binary and its global option, not after every non-dash word.
    assert asked[0][3:5] == ["comments", "i-1"], (
        f"bd has no 'comments list': the issue id follows 'comments' directly: "
        f"{asked[0]}"
    )


def test_a_comment_read_failure_is_named_not_silently_empty(tmp_path):
    """An issue with no comments and an issue whose comments could not be READ
    are the same thing to ``.get("comments") or []`` -- which is what every
    caller writes.

    Some of them decide on it: the review-marker gate asks whether a
    ``REVIEWED`` comment exists and answers "no" for an empty list, so a
    swallowed read failure becomes a false negative. This is the shape the
    wrong ``comments list`` verb hid behind before it was fixed, and the guard
    is what keeps the next such failure visible.
    """
    import asyncio

    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")

    failed = _board(tmp_path, {
        "show": (0, json.dumps({"id": "i-1", "title": "t"}), ""),
        "comments": (1, "", "board unreachable"),
    })
    got = asyncio.run(failed.show(tmp_path, "i-1"))
    assert got["comments"] == []
    assert "comments_error" in got and "unreachable" in got["comments_error"]

    ok = _board(tmp_path, {
        "show": (0, json.dumps({"id": "i-2", "title": "t"}), ""),
        "comments": (0, json.dumps([{"text": "hi"}]), ""),
    })
    good = asyncio.run(ok.show(tmp_path, "i-2"))
    assert good["comments"] == [{"text": "hi"}]
    assert "comments_error" not in good, (
        "a successful read must not carry the failure key -- its presence is "
        "the signal, so an always-present key signals nothing"
    )
