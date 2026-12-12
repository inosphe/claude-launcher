"""One file's bytes carried inside a peer answer (claunch-xd5bn).

``file_carry`` is the transfer half of the remote board export: the host runs
a producer into a temporary file of its own and packs the bytes; the caller
checks them and writes its own path. No path crosses in either direction.
"""
from __future__ import annotations

import os

import pytest

from claude_launcher import file_carry


def _writer(content: bytes, code: int = 0, seen=None):
    def runner(argv, cwd):
        out = argv[argv.index("-o") + 1]
        if seen is not None:
            seen.append((list(argv), out))
        with open(out, "wb") as fh:
            fh.write(content)
        return code, "", "boom" if code else ""
    return runner


@pytest.fixture()
def scratch(tmp_path, monkeypatch):
    """An empty ``$CLAUNCH_SCRATCH`` (``tmp_path`` itself holds the isolated
    home the conftest made)."""
    where = tmp_path / "scratch"
    where.mkdir()
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(where))
    return where


def test_produce_runs_into_a_fresh_file_and_removes_it(scratch):
    seen: list = []
    code, _, _, data = file_carry.produce(
        ["bd", "export", "-o", file_carry.OUT, "--json"], ".", _writer(b'{"id":"a"}\n', seen=seen))
    assert (code, data) == (0, b'{"id":"a"}\n')
    ((argv, out),) = seen
    assert file_carry.OUT not in argv
    assert os.path.dirname(os.path.dirname(out)) == str(scratch)
    assert not os.path.exists(out) and list(scratch.iterdir()) == []


def test_produce_needs_the_placeholder_exactly_once():
    with pytest.raises(file_carry.CarryError, match="exactly once"):
        file_carry.produce(["bd", "export", "-o", "x"], ".", _writer(b""))


def test_a_failed_producer_answers_no_bytes(scratch):
    code, _, err, data = file_carry.produce(
        ["bd", "-o", file_carry.OUT], ".", _writer(b"partial", code=3))
    assert (code, err, data) == (3, "boom", b"")
    assert list(scratch.iterdir()) == []


def test_a_file_over_the_limit_is_refused(scratch, monkeypatch):
    monkeypatch.setattr(file_carry, "MAX_BYTES", 4)
    with pytest.raises(file_carry.CarryError, match="5 bytes, over the 4-byte limit"):
        file_carry.produce(["bd", "-o", file_carry.OUT], ".", _writer(b"12345"))
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("data, encoding", [
    ('{"title": "한글"}\n'.encode("utf-8"), "utf-8"),
    (b"\xff\xfe\x00binary", "base64"),
])
def test_pack_and_unpack_round_trip(data, encoding):
    doc = file_carry.pack(data)
    assert doc["encoding"] == encoding and doc["bytes"] == len(data)
    assert file_carry.unpack(doc) == data


@pytest.mark.parametrize("change, said", [
    (lambda d: d.update(content=d["content"][:-1]), "says"),
    (lambda d: d.update(sha256="0" * 64), "sha256"),
    (lambda d: d.update(encoding="zip"), "unknown"),
    (lambda d: d.pop("content"), "no file content"),
])
def test_unpack_refuses_an_answer_that_does_not_match_itself(change, said):
    doc = file_carry.pack(b"line one\nline two\n")
    change(doc)
    with pytest.raises(file_carry.CarryError, match=said):
        file_carry.unpack(doc)


def test_write_to_replaces_the_file_whole(tmp_path):
    (tmp_path / "out").mkdir()
    target = tmp_path / "out" / "out.jsonl"
    target.write_bytes(b"old")
    file_carry.write_to(str(target), b"new rows\n")
    assert target.read_bytes() == b"new rows\n"
    assert [p.name for p in target.parent.iterdir()] == ["out.jsonl"]
