"""The refgraph's commit lookup answers a pass in one ``cat-file`` batch.

The scan resolves hashes out of free text one call at a time, and a ``git
rev-parse`` per hash was 96 child processes a minute on a busy daemon
(measured 2026-11-30). ``_CommitLookup.prefetch`` takes the tokens a pass is
about to resolve and asks ``git cat-file --batch-check`` once per repository.
These tests pin the answers to the per-hash path's (first repository wins,
missing is missing), count the processes, and check the fallback when the
batch itself cannot run.
"""
from __future__ import annotations

import asyncio
import subprocess

import pytest

from claude_launcher.daemon import refgraph_extract as rx


def git(*args, cwd):
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q", "-b", "trunk", cwd=root)
    git("config", "user.email", "t@example.invalid", cwd=root)
    git("config", "user.name", "t", cwd=root)
    for name in ("one", "two"):
        (root / f"{name}.txt").write_text(name, encoding="utf-8")
        git("add", "-A", cwd=root)
        git("commit", "-qm", name, cwd=root)
    return root


def commits(repo):
    return git("rev-list", "--all", cwd=repo).split()


def test_commit_tokens_reads_nested_bodies_and_keeps_first_seen_order():
    body = "fixed in 0123abc4 and also 0123abc4 again; notdeadbeefzz is not one"
    tokens = rx.commit_tokens([{"body": body}, ["deadbeef", {"deep": "89abcdef1234"}]])
    assert tokens == ["0123abc4", "deadbeef", "89abcdef1234"]


def test_commit_tokens_stops_at_the_cap():
    many = " ".join(f"{i:07x}0" for i in range(50))
    assert len(rx.commit_tokens([many], limit=10)) == 10


def test_prefetch_answers_what_the_per_hash_path_answers(repo):
    full = commits(repo)[0]
    short = full[:9]
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch([full, short, "deadbeef"])
    assert lookup(full) == full
    assert lookup(short) == full
    assert lookup("deadbeef") is None


def test_one_batch_call_answers_the_whole_pass(repo, monkeypatch):
    full = commits(repo)
    calls = []
    real = subprocess.run

    def spy(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(rx.subprocess, "run", spy)
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch([sha[:11] for sha in full])
    for sha in full:
        assert lookup(sha[:11]) == sha
    batches = [c for c in calls if "cat-file" in c]
    assert len(batches) == 1, calls
    assert not [c for c in calls if "rev-parse" in c], "no per-hash fallback ran"


def test_the_first_repository_that_has_the_hash_answers(tmp_path, repo):
    empty = tmp_path / "empty"
    empty.mkdir()
    git("init", "-q", "-b", "trunk", cwd=empty)
    full = commits(repo)[0]
    lookup = rx.git_lookup([str(empty), str(repo)])
    lookup.prefetch([full])
    assert lookup(full) == full


def test_a_failed_batch_falls_back_to_the_per_hash_path(repo, monkeypatch):
    full = commits(repo)[0]
    real = subprocess.run
    seen = []

    def broken(cmd, *args, **kwargs):
        if "cat-file" in cmd:
            seen.append("batch")
            return subprocess.CompletedProcess(cmd, 128, "", "boom")
        seen.append("rev-parse")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(rx.subprocess, "run", broken)
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch([full])
    assert "batch" in seen
    assert lookup(full) == full
    assert "rev-parse" in seen


def test_a_failed_batch_does_not_memoise_missing(repo, monkeypatch):
    """A batch that could not run says nothing about its hashes: the next ask
    must go out again, not answer "no such commit"."""
    full = commits(repo)[0]
    calls = {"n": 0}
    real = subprocess.run

    def first_batch_fails(cmd, *args, **kwargs):
        if "cat-file" in cmd and calls["n"] == 0:
            calls["n"] += 1
            return subprocess.CompletedProcess(cmd, 128, "", "boom")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(rx.subprocess, "run", first_batch_fails)
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch([full])
    assert lookup(full) == full


def test_prefetch_commits_skips_a_lookup_without_the_hook():
    """Test doubles and repository-less runs have no prefetch; the scan must
    not fail on them."""
    asyncio.run(rx._prefetch_commits(lambda raw: None, [["0123abc4"]]))


def test_prefetch_commits_sends_the_tokens_off_the_loop(repo):
    full = commits(repo)[0]
    lookup = rx.git_lookup([str(repo)])
    asyncio.run(rx._prefetch_commits(lookup, [{"body": f"see {full[:10]} for the fix"}]))
    assert lookup(full[:10]) == full


def test_the_first_repository_in_order_owns_a_hash(monkeypatch):
    """The per-hash loop returned the first repository's answer; the batch
    must too. Two repositories each claim the same hash -- if the order is
    lost (``reversed``, or a dict built from all repos at once), the later
    repository's answer wins and the graph points at a different object."""
    first_sha = "a" * 40
    second_sha = "b" * 40
    lookup = rx.git_lookup(["/repo/one", "/repo/two"])

    def fake_batch(repo, raws):
        return {raw: (first_sha if repo == "/repo/one" else second_sha) for raw in raws}

    monkeypatch.setattr(lookup, "_batch", fake_batch)
    lookup.prefetch(["0123abc4"])
    assert lookup("0123abc4") == first_sha


def test_a_repository_that_misses_does_not_shadow_the_next(monkeypatch):
    """A batch that answers nothing for a hash leaves it for the next
    repository in order, as the loop did."""
    lookup = rx.git_lookup(["/repo/one", "/repo/two"])
    second = "c" * 40
    asked = []

    def fake_batch(repo, raws):
        asked.append((repo, list(raws)))
        return {} if repo == "/repo/one" else {raw: second for raw in raws}

    monkeypatch.setattr(lookup, "_batch", fake_batch)
    lookup.prefetch(["0123abc4"])
    assert lookup("0123abc4") == second
    assert [repo for repo, _ in asked] == ["/repo/one", "/repo/two"]


def test_prefetch_ignores_a_token_that_is_not_hex(monkeypatch):
    """``cat-file --batch-check`` answers one line per input line, so a raw
    carrying a newline would shift every answer after it onto the wrong
    hash. Only hex goes in."""
    lookup = rx.git_lookup(["/repo/one"])
    seen = []

    def fake_batch(repo, raws):
        seen.append(list(raws))
        return {}

    monkeypatch.setattr(lookup, "_batch", fake_batch)
    lookup.prefetch(["0123abc4", "0123ab\nc4", "zzzzzzzz", "0123"])
    assert seen == [["0123abc4"]]


# --------------------------------------------------------------------------- #
# answers outlive a pass, misses included (claunch-0ephi.25)
# --------------------------------------------------------------------------- #
def test_commit_tokens_has_no_cap_by_default():
    """The scan's batches pass no cap: a token left out is a ``rev-parse`` per
    repository later (the board's tokens alone filled the old 4,000 cap)."""
    many = " ".join(f"{i:07x}0" for i in range(5000))
    assert len(rx.commit_tokens([many])) == 5000


def _count_git(monkeypatch):
    calls = []
    real = subprocess.run

    def spy(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(rx.subprocess, "run", spy)
    return calls


def test_a_hash_no_repository_has_is_remembered_missing(repo, monkeypatch):
    """Every repository's batch said "missing": the per-hash loop would say
    None too, so the ask that follows spawns nothing. Hex words in prose are
    most of a pass's tokens; each one asked again cost a ``rev-parse`` per
    repository on every pass."""
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch(["deadbeef1"])
    calls = _count_git(monkeypatch)
    assert lookup("deadbeef1") is None
    assert calls == []


def test_a_short_batch_answer_memoises_nothing_past_its_end(monkeypatch):
    """A raw with no answer line was not reported missing; it is left to the
    per-hash path rather than believed absent."""
    lookup = rx.git_lookup(["/repo/one"])
    monkeypatch.setattr(lookup, "_batch", lambda repo, raws: {raws[0]: None})
    asked = []
    monkeypatch.setattr(rx, "_git", lambda repo, *a: asked.append(a) or None)
    lookup.prefetch(["0123abc4", "4567def8"])
    assert lookup("0123abc4") is None and asked == []
    assert lookup("4567def8") is None and len(asked) == 1


def test_a_failed_repository_batch_keeps_misses_unanswered(monkeypatch):
    """If one repository's batch did not run, "missing in the others" does not
    mean missing everywhere."""
    lookup = rx.git_lookup(["/repo/one", "/repo/two"])
    monkeypatch.setattr(lookup, "_batch",
                        lambda repo, raws: None if repo == "/repo/one" else {r: None for r in raws})
    asked = []
    monkeypatch.setattr(rx, "_git", lambda repo, *a: asked.append(repo) or None)
    lookup.prefetch(["0123abc4"])
    assert lookup("0123abc4") is None
    assert asked == ["/repo/one", "/repo/two"]


def test_a_miss_is_asked_again_after_its_ttl_and_a_find_is_kept(monkeypatch):
    now = [1000.0]
    lookup = rx._CommitLookup(["/repo/one"], clock=lambda: now[0])
    found = "f" * 40
    asked = []

    def fake_batch(repo, raws):
        asked.append(list(raws))
        return {r: (found if r == "0123abc4" else None) for r in raws}

    monkeypatch.setattr(lookup, "_batch", fake_batch)
    lookup.prefetch(["0123abc4", "4567def8"])
    assert asked == [["0123abc4", "4567def8"]]
    lookup.prefetch(["0123abc4", "4567def8"])
    assert len(asked) == 1, "both answers still hold"

    now[0] += rx.COMMIT_MISS_TTL + 1
    lookup.prefetch(["0123abc4", "4567def8"])
    assert asked[1:] == [["4567def8"]], "only the miss is asked again"
    assert lookup("0123abc4") == found


def test_a_long_batch_goes_in_chunks_each_under_the_timeout(repo, monkeypatch):
    """One process for a first pass's ~160,000 tokens ran 32 s and was killed
    by the 30 s timeout, which left the whole pass to ``rev-parse``. Each
    chunk is its own process, and the answers are the same."""
    full = commits(repo)
    monkeypatch.setattr(rx, "COMMIT_BATCH_CHUNK", 2)
    raws = [sha[:10] for sha in full] + ["deadbeef1", "deadbeef2", "deadbeef3"]
    calls = _count_git(monkeypatch)
    lookup = rx.git_lookup([str(repo)])
    lookup.prefetch(raws)
    batches = [c for c in calls if "cat-file" in c]
    assert len(batches) == 3, calls
    for sha in full:
        assert lookup(sha[:10]) == sha
    assert lookup("deadbeef3") is None
    assert not [c for c in calls if "rev-parse" in c], "every hash was answered by a chunk"


def test_a_failed_chunk_leaves_only_its_own_hashes_unanswered(monkeypatch):
    """A chunk that times out says nothing about its hashes; the chunks that
    ran still count, so their misses are remembered."""
    monkeypatch.setattr(rx, "COMMIT_BATCH_CHUNK", 2)
    real = subprocess.run

    def second_chunk_times_out(cmd, *args, input="", **kwargs):
        if "cat-file" in cmd:
            if "0000bbb1" in input:
                raise subprocess.TimeoutExpired(cmd, 30)
            lines = "".join(f"{line.split('^')[0]} missing\n" for line in input.splitlines())
            return subprocess.CompletedProcess(cmd, 0, lines, "")
        return real(cmd, *args, input=input, **kwargs)

    monkeypatch.setattr(rx.subprocess, "run", second_chunk_times_out)
    asked = []
    monkeypatch.setattr(rx, "_git", lambda repo, *a: asked.append(a[-1]) or None)
    lookup = rx.git_lookup(["/repo/one"])
    lookup.prefetch(["0000aaa1", "0000aaa2", "0000bbb1", "0000bbb2", "0000ccc1"])
    for raw in ("0000aaa1", "0000aaa2", "0000ccc1"):
        assert lookup(raw) is None
    assert asked == []
    assert lookup("0000bbb1") is None
    assert asked == ["0000bbb1^{commit}"]


def test_mention_commit_tokens_reads_what_mention_edges_asks_about():
    """The mesh step batches the bodies' hashes only, with the test
    ``ids_in`` applies (a digit and a letter); ids and other fields of the
    record are not asked about, and batching them made a first pass's batch
    four times larger."""
    from claude_launcher.daemon import refgraph as rg
    msgs = [
        {"id": "msg-0123abcd4567", "ts": "deadbeef99", "body": "fixed in 0abc1234 and 12345678"},
        {"id": "msg-89abcdef0123", "body": "see 0abc1234 again, then fedcba98, abcdefab"},
        {"id": "msg-x", "body": None},
    ]
    tokens = rx.mention_commit_tokens(msgs)
    assert tokens == ["0abc1234", "fedcba98"]
    asked = {raw for m in msgs for kind, raw in rg.ids_in(m.get("body")) if kind == "commit"}
    assert asked <= set(tokens)
