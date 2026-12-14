"""The worker's :class:`RemoteBackend` carries every argv claunch calls
(claunch-6hhbz.1).

Step 3 (claunch-mfovj) mapped ``list``/``show``/``stats`` and refused the
rest with :class:`RemoteUnsupported`; claunch-0rz8h taught the board host's
relay the five writes. What was left was the worker side: turning the argv
the daemon's call sites compose into the operation and body ``bd serve``
declares. The gap table is a comment on claunch-6hhbz.1 (measured on
origin/master 93e896362 against a throwaway ``bd serve`` 1.3.4).

Each test here names the call site the argv comes from, and the fake host
below records every request, so "no request was made" is a count, not an
assumption. Four of these shapes used to NARROW SILENTLY -- an answer that
looked complete and was not -- and each has a test that fails on the
narrowed answer: ``show`` with several ids, ``count`` with a comma status,
``list --sort updated`` with a limit, and a flag the mapping did not know.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import beads_db, cli_beads
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_relay


BD = cli_beads.BINARY


class _Host:
    """The board host as the worker sees it: ``(machine, path, body) -> doc``.

    ``answers`` maps an operation name to a doc or to a callable taking the
    payload. Every request is recorded in ``calls`` as ``(op, payload)``.
    """

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    async def __call__(self, machine, path, body):
        op, payload = body["op"], body["payload"]
        self.calls.append((op, payload))
        answer = self.answers.get(op, {})
        return answer(payload) if callable(answer) else answer

    def ops(self):
        return [op for op, _ in self.calls]


def _backend(**answers):
    host = _Host(**answers)
    return beads_mod.RemoteBackend("host", "board", transport=host), host


def _run(backend, *argv):
    code, out, err = asyncio.run(backend.run([BD, "--db", "/x/b.db", *argv,
                                              "--json"], "/x"))
    assert code == 0 and err == ""
    return json.loads(out)


# --------------------------------------------------------------------------- #
# writes -- the call sites the gap table lists, one argv each
# --------------------------------------------------------------------------- #
def test_create_as_the_detail_panel_composes_it():
    """``Board.create_issue`` (beads.py create_issue): every flag lands in
    the field bd serve's ``CreateIssueRequest`` names."""
    backend, host = _backend(create={"id": "sz-1", "title": "t"})
    doc = _run(backend, "create", "Fix it", "--type", "bug", "--priority", "1",
               "--labels", "user,found", "--description", "body",
               "--status", "in_review", "--parent", "sz-0", "--assignee", "s1")
    assert doc["id"] == "sz-1"
    assert host.calls == [("create", {
        "title": "Fix it", "issue_type": "bug", "priority": 1,
        "labels": ["user", "found"], "description": "body",
        "status": "in_review", "parent_id": "sz-0", "assignee": "s1",
    })]


def test_create_without_a_type_sends_bd_s_own_default():
    """bd serve answers 400 ``invalid issue type: `` for a create with no
    type (measured); the bd CLI's default is ``task``."""
    op, payload = beads_mod.RemoteBackend("h", "b")._operation(
        [BD, "create", "t"])
    assert (op, payload) == ("create", {"title": "t", "issue_type": "task"})


@pytest.mark.parametrize("argv, patch", [
    # Board.assign / not_settled
    (["update", "sz-1", "--assignee", "s9"], {"assignee": "s9"}),
    # sweep_plan: release to the pool
    (["update", "sz-1", "--assignee", ""], {"assignee": ""}),
    # sweep_plan: back to open
    (["update", "sz-1", "--status", "open"], {"status": "open"}),
    # sweep_plan: delegation released
    (["update", "sz-1", "--assignee", "", "--remove-label", "delegated"],
     {"assignee": "", "remove_labels": ["delegated"]}),
])
def test_update_shapes_become_one_patch(argv, patch):
    op, payload = beads_mod.RemoteBackend("h", "b")._operation([BD, *argv])
    assert op == "update"
    assert payload == {"id": "sz-1", "patch": patch}


def test_update_force_is_carried_as_bd_serves_two_overrides():
    """``Board.set_workspace`` sends ``--force``. It is not dropped: bd's
    ``update --force`` overrides a foreign live claim and the close policy,
    and bd serve names those ``force_assignee_transfer`` /
    ``force_close_policy`` (measured: a claim transfer is 400
    ``already_claimed`` without the first and 200 with it)."""
    backend = beads_mod.RemoteBackend("h", "b")
    op, payload = backend._operation(
        [BD, "update", "sz-1", "--assignee", "s2", "--force"])
    assert op == "update"
    assert payload == {"id": "sz-1", "patch": {"assignee": "s2"},
                       "force_assignee_transfer": True,
                       "force_close_policy": True}
    # Without an assignee in the patch there is no transfer, and bd serve
    # refuses force_assignee_transfer alone (400, measured) -- only the
    # close-policy override travels.
    op, payload = backend._operation(
        [BD, "update", "sz-1", "--description", "short", "--force"])
    assert payload == {"id": "sz-1", "patch": {"description": "short"},
                       "force_close_policy": True}


def test_a_refused_claim_transfer_is_loud_and_force_carries_it():
    """The two branches, against a host that fences a live foreign claim the
    way bd serve does (409 ``already_claimed`` without the override, the
    message measured on a throwaway serve): without ``--force`` the call
    fails loudly, with it the transfer is sent with the override."""
    def update(payload):
        if "force_assignee_transfer" not in payload:
            raise beads_relay.RelayError(
                "refused", "bd serve answered 409: `patch.assignee` transfers "
                "work away from a live foreign owner")
        return {"changed": True, "issue": {"id": payload["id"]}}
    backend, host = _backend(update=update)
    with pytest.raises(cli_beads.BeadsError):
        _run(backend, "update", "sz-1", "--assignee", "s2")
    doc = _run(backend, "update", "sz-1", "--assignee", "s2", "--force")
    assert doc["changed"] is True
    assert host.calls[-1][1]["force_assignee_transfer"] is True


def test_close_as_the_exit_sweep_composes_it():
    op, payload = beads_mod.RemoteBackend("h", "b")._operation(
        [BD, "close", "sz-1", "--reason", "session s1 ended"])
    assert (op, payload) == ("close", {"id": "sz-1",
                                       "reason": "session s1 ended"})


def test_comments_add_sends_text_and_leaves_the_author_to_the_relay():
    """``AddCommentRequest`` is ``{author, text}`` and the relay stamps the
    author with the machine it admitted (``beads_relay.ACTOR_FIELD``); a name
    sent from here would only be overwritten."""
    op, payload = beads_mod.RemoteBackend("h", "b")._operation(
        [BD, "comments", "add", "sz-1", "QUEUED by user: --not-a-flag?"])
    assert op == "comment.add"
    assert payload == {"id": "sz-1", "text": "QUEUED by user: --not-a-flag?"}


def test_comments_add_text_starting_with_dashes_is_refused_not_misread():
    """A text that is spelled like a flag would be read as one; the parser
    refuses it instead of sending a comment with the text missing."""
    with pytest.raises(beads_mod.RemoteUnsupported):
        beads_mod.RemoteBackend("h", "b")._operation(
            [BD, "comments", "add", "sz-1", "--weird"])


@pytest.mark.parametrize("argv", [
    ["update", "sz-1", "--external-ref", "r/1"],     # a flag outside the set
    ["create", "t", "--deps", "sz-2"],
    ["close", "sz-1", "--session", "x"],
    ["update", "sz-1", "--status", "open", "--status", "closed"],  # twice
    ["update", "sz-1"],                              # nothing to change
])
def test_a_flag_the_mapping_does_not_carry_is_refused_not_dropped(argv):
    """The silent-narrowing case for writes: a flag left behind is a smaller
    write than the caller asked for, and rc=0 would say it landed."""
    with pytest.raises(beads_mod.RemoteUnsupported):
        beads_mod.RemoteBackend("h", "b")._operation([BD, *argv])


# --------------------------------------------------------------------------- #
# create argv boundaries (claunch-1p62i)
# --------------------------------------------------------------------------- #
TITLE = "좀비 상태 정의 표와 상태별 눈 색"
DESC = "## 목표\n공백 든 설명  두 칸"


def _create(*argv):
    return beads_mod.RemoteBackend("h", "b")._operation([BD, "create", *argv])


@pytest.mark.parametrize("argv", [
    [TITLE, "--parent", "sz-0", "-p", "2", "--description", DESC],
    ["--title", TITLE, "-p", "2", "--parent", "sz-0", "--description", DESC],
    ["--title=" + TITLE, "-p", "2", "--parent", "sz-0", "--description", DESC],
    [TITLE, "-p", "2", "--parent", "sz-0", "-d", DESC],
])
def test_create_keeps_a_spaced_title_and_description_with_a_short_priority(argv):
    """The three D09 repros: a title with spaces plus ``-p 2`` was refused as
    three titles (``-p`` and ``2`` read as positionals)."""
    op, payload = _create(*argv)
    assert op == "create"
    assert payload == {"title": TITLE, "issue_type": "task", "priority": 2,
                       "parent_id": "sz-0", "description": DESC}


def test_create_reads_every_short_spelling_bd_create_has():
    op, payload = _create("t", "-t", "bug", "-p", "1", "-l", "a,b", "-d", "x y",
                          "-a", "s1", "-s", "in_review")
    assert payload == {"title": "t", "issue_type": "bug", "priority": 1,
                       "labels": ["a", "b"], "description": "x y",
                       "assignee": "s1", "status": "in_review"}


@pytest.mark.parametrize("argv", [
    ["one", "two"],                                  # really two titles
    ["one", "--title", "two"],
    ["one", "-p", "2", "two"],
    [],
])
def test_create_with_other_than_one_title_is_still_refused(argv):
    with pytest.raises(beads_mod.RemoteUnsupported, match="exactly one title"):
        _create(*argv)


def test_an_unknown_short_flag_is_refused_not_counted_as_a_title():
    with pytest.raises(beads_mod.RemoteUnsupported, match="-z is not a flag"):
        _create("t", "-z", "1")


def test_a_refusal_shows_the_whole_command_line_or_says_it_was_cut():
    """The 60-character cut hid ``--description`` behind ``-p 2 `` and read
    as a description lost in transit."""
    with pytest.raises(beads_mod.RemoteUnsupported) as whole:
        _create("a", "b", "--description", DESC)
    assert DESC in str(whole.value)
    with pytest.raises(beads_mod.RemoteUnsupported) as cut:
        _create("a", "b", "--description", "x" * 600)
    assert "(cut)" in str(cut.value)


def test_a_write_reaches_the_host_through_run():
    backend, host = _backend(**{"comment.add": {"id": "c-1"}})
    _run(backend, "comments", "add", "sz-1", "hello")
    assert host.calls == [("comment.add", {"id": "sz-1", "text": "hello"})]


# --------------------------------------------------------------------------- #
# count -- shape, comma status, capability gate
# --------------------------------------------------------------------------- #
CAPS = {"capabilities": ["issues.list", "issues.count", "issues.get"]}


def test_count_is_normalised_to_the_local_shape():
    """bd serve answers ``{"total": N}``; ``bd count --json`` (what
    ``_page_total`` and the board card read) answers ``{"count": N}``."""
    backend, host = _backend(context=CAPS, count={"total": 7})
    assert _run(backend, "count", "--status", "open") == {"count": 7}
    assert host.calls[-1] == ("count", {"status": "open"})


def test_a_comma_status_is_split_and_summed_not_counted_as_zero():
    """bd serve counts ``status=open,closed`` as 0 (measured). One request
    per status, summed."""
    per = {"open": 3, "closed": 4}
    backend, host = _backend(
        context=CAPS, count=lambda p: {"total": per[p["status"]]})
    assert _run(backend, "count", "--status", "open,closed") == {"count": 7}
    assert [p for op, p in host.calls if op == "count"] == [
        {"status": "open"}, {"status": "closed"}]


def test_count_is_not_requested_when_the_host_does_not_advertise_it():
    """No ``count`` request is built at all; the only call is the capability
    read. The caller (``_page_total``) folds the refusal into "unknown"."""
    backend, host = _backend(context={"capabilities": ["issues.list"]},
                             count={"total": 1})
    with pytest.raises(beads_mod.RemoteUnsupported):
        _run(backend, "count")
    assert "count" not in host.ops()
    assert host.ops() == ["context"]


def test_the_capability_read_is_cached_across_counts():
    backend, host = _backend(context=CAPS, count={"total": 1})
    for status in ("open", "closed", "in_review"):
        _run(backend, "count", "--status", status)
    assert host.ops().count("context") == 1


def test_a_count_with_no_number_is_a_failure_not_zero():
    backend, _host = _backend(context=CAPS, count={"oops": True})
    with pytest.raises(beads_mod.RemoteUnavailable):
        _run(backend, "count")


# --------------------------------------------------------------------------- #
# show with several ids -- used to carry the first and drop the rest
# --------------------------------------------------------------------------- #
def test_show_with_several_ids_answers_every_one():
    """``search_anything`` shows 40 ids per call. One ``get`` per id."""
    backend, host = _backend(get=lambda p: {"id": p["id"], "title": p["id"]})
    doc = _run(backend, "show", "sz-1", "sz-2", "sz-3")
    assert [d["id"] for d in doc] == ["sz-1", "sz-2", "sz-3"]
    assert host.calls == [("get", {"id": "sz-1"}), ("get", {"id": "sz-2"}),
                          ("get", {"id": "sz-3"})]


def test_operation_refuses_several_ids_instead_of_taking_the_first():
    with pytest.raises(beads_mod.RemoteUnsupported):
        beads_mod.RemoteBackend("h", "b")._operation([BD, "show", "a", "b"])


# --------------------------------------------------------------------------- #
# list --sort updated with a limit
# --------------------------------------------------------------------------- #
#: Created order a<b<c<d<e; updated order the reverse of it for three rows.
ROWS = [
    {"id": "a", "created_at": "2026-01-01", "updated_at": "2026-05-05"},
    {"id": "b", "created_at": "2026-01-02", "updated_at": "2026-05-04"},
    {"id": "c", "created_at": "2026-01-03", "updated_at": "2026-05-03"},
    {"id": "d", "created_at": "2026-01-04", "updated_at": "2026-01-04"},
    {"id": "e", "created_at": "2026-01-05", "updated_at": "2026-01-05"},
]


def _list_host(rows):
    """A host that honours ``limit`` the way bd serve does (0 = all, absent
    = a page of 50) and sorts by created, newest first, as its default."""
    def answer(payload):
        ordered = sorted(rows, key=lambda r: r["created_at"], reverse=True)
        limit = payload.get("limit", 50)
        cut = ordered if limit == 0 else ordered[:limit]
        return {"items": cut, "has_more": len(cut) < len(ordered)}
    return answer


def test_sort_updated_with_a_limit_is_the_local_top_n():
    """The condition the parent set: the host must not cut N rows in its own
    order before this side sorts. The request carries ``limit=0`` and no
    sort; the answer is the top 2 by ``updated_at`` -- what a local board
    answers -- not the top 2 by created re-sorted (which would be e, d)."""
    backend, host = _backend(list=_list_host(ROWS))
    doc = _run(backend, "list", "--all", "--limit", "2", "--sort", "updated")
    assert [r["id"] for r in doc["items"]] == ["a", "b"]
    assert doc["has_more"] is True
    (op, payload), = host.calls
    assert op == "list" and payload["limit"] == 0 and "sort" not in payload


def test_sort_updated_reversed_is_oldest_first():
    backend, _host = _backend(list=_list_host(ROWS))
    doc = _run(backend, "list", "--all", "--limit", "3", "--sort", "updated",
               "--reverse")
    assert [r["id"] for r in doc["items"]] == ["d", "e", "c"]


def test_the_page_paints_the_local_order(tmp_path, monkeypatch):
    """End to end through ``Board.issue_page``: it composes ``--sort
    updated`` (``PAGE_SORT_ALIASES``) with ``--limit limit+1+offset``."""
    board, host = _remote_board(tmp_path, monkeypatch,
                                _Host(list=_list_host(ROWS)))
    page, has_more, _total = asyncio.run(
        board.issue_page(tmp_path, limit=2, sort="updated_at"))
    assert [r["id"] for r in page] == ["a", "b"]
    assert has_more is True
    assert all(p.get("limit") == 0 for op, p in host.calls if op == "list")


def test_a_sort_bd_serve_knows_still_goes_to_the_host():
    backend, host = _backend(list={"items": [], "has_more": False})
    _run(backend, "list", "--limit", "5", "--sort", "priority")
    assert host.calls == [("list", {"limit": 5, "sort": "priority"})]


def test_operation_refuses_a_sort_one_request_cannot_carry():
    with pytest.raises(beads_mod.RemoteUnsupported):
        beads_mod.RemoteBackend("h", "b")._operation(
            [BD, "list", "--limit", "2", "--sort", "updated"])


# --------------------------------------------------------------------------- #
# dep list -- both directions through get
# --------------------------------------------------------------------------- #
ISSUE = {
    "id": "sz-1",
    "dependencies": [
        {"id": "sz-0", "dependency_type": "parent-child", "title": "epic"},
        {"id": "sz-9", "dependency_type": "blocks"},
    ],
    "dependents": [
        {"id": "sz-2", "dependency_type": "parent-child", "title": "child"},
    ],
}


def test_dep_list_down_reads_dependencies():
    backend, host = _backend(get=ISSUE)
    rows = _run(backend, "dep", "list", "sz-1")
    assert [(r["id"], r["dependency_type"]) for r in rows] == [
        ("sz-0", "parent-child"), ("sz-9", "blocks")]
    assert host.calls == [("get", {"id": "sz-1"})]


def test_dep_list_up_asks_for_dependents_and_filters_the_type():
    backend, host = _backend(get=ISSUE)
    rows = _run(backend, "dep", "list", "sz-1", "--direction", "up",
                "--type", "parent-child")
    assert [r["id"] for r in rows] == ["sz-2"]
    assert host.calls == [("get", {"id": "sz-1", "include_dependents": True})]


def test_the_family_pane_reads_both_ends(tmp_path, monkeypatch):
    """``Board._family_edges`` -- the call site of ``--direction``."""
    board, _host = _remote_board(tmp_path, monkeypatch, _Host(get=ISSUE))
    down = asyncio.run(board._family_edges(tmp_path, "sz-1", "down"))
    up = asyncio.run(board._family_edges(tmp_path, "sz-1", "up"))
    assert [other for other, _row in down] == ["sz-0"]
    assert [other for other, _row in up] == ["sz-2"]


# --------------------------------------------------------------------------- #
# still refused, by design
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("argv", [
    ["search", "q", "--all", "--limit", "5"],
    # ``comments <id>`` is carried since claunch-6hhbz.3 (the host answers it
    # from its CLI); several ids or a flag still have no remote form.
    ["comments", "sz-1", "sz-2"],
    ["comments", "sz-1", "--limit", "5"],
    ["dep", "list", "sz-1", "--direction", "sideways"],
    ["dep", "add", "sz-1"],
    ["dep", "add", "sz-1", "sz-2", "--weight", "3"],
])
def test_what_bd_serve_cannot_answer_stays_refused(argv):
    backend, host = _backend()
    with pytest.raises(beads_mod.RemoteUnsupported):
        _run(backend, *argv)
    assert host.calls == []


# --------------------------------------------------------------------------- #
# the relay: count route, and GET-on-a-path query keys by name
# --------------------------------------------------------------------------- #
def test_the_relay_carries_count_as_a_read():
    method, path, body = beads_relay._compose("count", {"status": "open"})
    assert (method, path, body) == ("GET", "/v0/beads/issues:count?status=open",
                                    {})
    assert not beads_relay.is_write("count")
    assert cli_beads.call_policy_operation_reason("count") is None


def test_get_carries_include_dependents_in_the_query():
    method, path, body = beads_relay._compose(
        "get", {"id": "sz-1", "include_dependents": True})
    assert method == "GET" and body == {}
    assert path == "/v0/beads/issues/sz-1?include_dependents=true"


@pytest.mark.parametrize("key", ["status", "include_comments", "actor"])
def test_get_refuses_any_other_query_key(key):
    """The query string of a path GET is opened by name. A key nobody named
    is refused before a socket is opened, rather than reaching bd on a read
    (the read/write gate's boundary, claunch-0rz8h)."""
    with pytest.raises(beads_relay.RelayError) as caught:
        beads_relay._compose("get", {"id": "sz-1", key: "x"})
    assert caught.value.reason == "refused"
    assert key in str(caught.value)


def test_a_path_get_without_extras_is_unchanged():
    assert beads_relay._compose("get", {"id": "x-1"}) == (
        "GET", "/v0/beads/issues/x-1", {})


# --------------------------------------------------------------------------- #
# fixture
# --------------------------------------------------------------------------- #
class _LocalStub:
    transport = "local"

    async def run(self, argv, cwd):
        return 0, "[]", ""

    async def exists(self, ref):
        return True

    async def ensure(self, beads_dir):
        return False

    def available(self):
        return True

    async def capabilities(self):
        return set()


def _remote_board(tmp_path, monkeypatch, host):
    """A Board whose one board is remote and answered by ``host``
    (the same construction as ``tests/test_beads_envelope.py``)."""
    monkeypatch.setattr(
        beads_db, "configured",
        lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"))
    monkeypatch.setattr(
        beads_db, "ref_for_root",
        lambda root, doc=None: beads_db.BoardRef(
            name="probe-board", db=str(tmp_path / ".beads" / "beads.db"),
            root=str(tmp_path), workspace="", configured=True))
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        backend=_LocalStub(), remote_for=lambda name: "host",
        remote_transport=host,
    )
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    return board, host
