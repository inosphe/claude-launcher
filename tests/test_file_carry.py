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


# --------------------------------------------------------------------------- #
# the shared shape's version and chunked fetch (claunch-xd5bn.1)
# --------------------------------------------------------------------------- #
import asyncio  # noqa: E402
import hashlib  # noqa: E402


def test_pack_names_its_format_and_an_answer_without_one_still_reads():
    doc = file_carry.pack(b"rows\n")
    assert doc["format"] == file_carry.FORMAT
    old = dict(doc)
    old.pop("format")           # what a claunch-xd5bn host answers
    assert file_carry.unpack(old) == b"rows\n"


def test_an_answer_from_a_newer_format_is_refused():
    doc = file_carry.pack(b"rows\n")
    doc["format"] = file_carry.FORMAT + 1
    with pytest.raises(file_carry.CarryError, match="newer"):
        file_carry.unpack(doc)


def _file(tmp_path, data: bytes):
    path = tmp_path / "src.bin"
    path.write_bytes(data)
    return path


def _local_fetch(path, calls=None, before=None):
    async def fetch(offset, length, size, mtime_ns):
        if calls is not None:
            calls.append((offset, length, size, mtime_ns))
        if before is not None:
            before(offset, length)
        return file_carry.read_chunk(str(path), offset, length,
                                     size=size, mtime_ns=mtime_ns)
    return fetch


def _dest_dir(tmp_path):
    where = tmp_path / "dest"
    where.mkdir()
    return where


def test_chunked_fetch_joins_pieces_into_the_same_file(tmp_path):
    data = bytes(range(256)) * 40 + b"\xff tail"     # binary, 10246 bytes
    src = _file(tmp_path, data)
    dest_dir = _dest_dir(tmp_path)
    calls: list = []
    got = asyncio.run(file_carry.fetch_to(
        str(dest_dir / "out.bin"), _local_fetch(src, calls), chunk=4096))
    assert (dest_dir / "out.bin").read_bytes() == data
    assert got == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                   "chunks": 3}
    # first a metadata request with no content, then the pieces, each
    # repeating the size and mtime the first answer gave
    assert calls[0] == (0, 0, None, None)
    assert [c[:2] for c in calls[1:]] == [(0, 4096), (4096, 4096), (8192, 2054)]
    assert {c[2] for c in calls[1:]} == {len(data)}
    assert [p.name for p in dest_dir.iterdir()] == ["out.bin"]


def test_an_empty_file_fetches_as_an_empty_file(tmp_path):
    src = _file(tmp_path, b"")
    dest = _dest_dir(tmp_path) / "empty"
    got = asyncio.run(file_carry.fetch_to(str(dest), _local_fetch(src)))
    assert dest.read_bytes() == b"" and got["chunks"] == 0


@pytest.mark.parametrize("change", ["size", "mtime"])
def test_a_file_that_changes_between_pieces_is_refused_and_leaves_nothing(tmp_path, change):
    data = b"a" * 9000
    src = _file(tmp_path, data)
    dest_dir = _dest_dir(tmp_path)

    def before(offset, length):
        if offset == 4096:
            if change == "size":
                src.write_bytes(data + b"more")
            else:   # same size, only the modification time moves
                st = os.stat(src)
                src.write_bytes(b"b" * len(data))
                os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    with pytest.raises(file_carry.CarryError, match="changed during the transfer"):
        asyncio.run(file_carry.fetch_to(
            str(dest_dir / "out"), _local_fetch(src, before=before), chunk=4096))
    assert list(dest_dir.iterdir()) == []


def test_a_change_mtime_cannot_see_is_caught_by_the_whole_file_sha256(tmp_path):
    """A same-size rewrite on a filesystem whose mtime does not move: the
    pieces pass their size/mtime check and the final digest refuses them."""
    data = b"a" * 9000
    src = _file(tmp_path, data)
    dest_dir = _dest_dir(tmp_path)
    st = os.stat(src)

    def before(offset, length):
        if offset == 4096:
            src.write_bytes(b"b" * len(data))
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))

    with pytest.raises(file_carry.CarryError, match="do not match the file's sha256"):
        asyncio.run(file_carry.fetch_to(
            str(dest_dir / "out"), _local_fetch(src, before=before), chunk=4096))
    assert list(dest_dir.iterdir()) == []


@pytest.mark.parametrize("failure", [
    file_carry.CarryError("piece refused"), asyncio.TimeoutError(), OSError("relay gone"),
])
def test_a_failed_piece_removes_the_temporary_file(tmp_path, failure):
    src = _file(tmp_path, b"x" * 9000)
    dest_dir = _dest_dir(tmp_path)
    (dest_dir / "out").write_bytes(b"previous")
    inner = _local_fetch(src)

    async def fetch(offset, length, size, mtime_ns):
        if offset == 4096:
            raise failure
        return await inner(offset, length, size, mtime_ns)

    with pytest.raises(type(failure)):
        asyncio.run(file_carry.fetch_to(str(dest_dir / "out"), fetch, chunk=4096))
    assert [p.name for p in dest_dir.iterdir()] == ["out"]
    assert (dest_dir / "out").read_bytes() == b"previous"


def test_a_file_over_the_total_cap_is_refused_before_any_piece(tmp_path):
    src = _file(tmp_path, b"x" * 100)
    dest_dir = _dest_dir(tmp_path)
    calls: list = []
    with pytest.raises(file_carry.CarryError, match="100 bytes, over the 99-byte limit"):
        asyncio.run(file_carry.fetch_to(str(dest_dir / "out"), _local_fetch(src, calls),
                                        total_max=99))
    assert calls == [(0, 0, None, None)]
    assert list(dest_dir.iterdir()) == []


def test_a_host_without_chunked_reads_is_named_as_needing_an_upgrade(tmp_path):
    dest_dir = _dest_dir(tmp_path)

    async def old_host(offset, length, size, mtime_ns):
        # mesh_ops.read_file before claunch-xd5bn.1: no offset, cut content
        return {"path": "a", "size": 5_000_000, "content": "x", "truncated": True,
                "sha256": "0" * 64, "encoding": "utf-8"}

    with pytest.raises(file_carry.CarryError, match="upgrade the host"):
        asyncio.run(file_carry.fetch_to(str(dest_dir / "out"), old_host))
    assert list(dest_dir.iterdir()) == []


@pytest.mark.parametrize("offset, length, said", [
    (-1, 10, "negative"),
    (0, -1, "negative"),
    (101, 0, "past the end"),
    (0, 51, "over the 50-byte limit"),
    ("x", 1, "integers"),
])
def test_read_chunk_refuses_positions_out_of_range(tmp_path, offset, length, said):
    src = _file(tmp_path, b"x" * 100)
    with pytest.raises(file_carry.CarryError, match=said):
        file_carry.read_chunk(str(src), offset, length, chunk_max=50)


def test_read_chunk_answers_the_whole_file_digest_only_at_offset_zero(tmp_path):
    data = b"0123456789"
    src = _file(tmp_path, data)
    head = file_carry.read_chunk(str(src), 0, 0)
    assert head["file_sha256"] == hashlib.sha256(data).hexdigest()
    assert head["bytes"] == 0 and head["size"] == 10 and head["offset"] == 0
    piece = file_carry.read_chunk(str(src), 4, 3, size=10, mtime_ns=head["mtime_ns"])
    assert "file_sha256" not in piece
    assert file_carry.unpack(piece) == b"456"


def test_the_first_data_piece_does_not_answer_the_whole_file_digest(tmp_path):
    """Offset 0 with content is a data piece, not the head request: only the
    head (length 0) answers ``file_sha256`` (claunch-xd5bn.1.2)."""
    src = _file(tmp_path, b"0123456789")
    head = file_carry.read_chunk(str(src), 0, 0)
    first = file_carry.read_chunk(str(src), 0, 4, size=10, mtime_ns=head["mtime_ns"])
    assert "file_sha256" not in first
    assert file_carry.unpack(first) == b"0123"


def test_one_fetch_reads_the_whole_file_for_its_digest_once(tmp_path, monkeypatch):
    """The host hashes the whole file once per transfer, at the head request,
    however many pieces follow (claunch-xd5bn.1.2)."""
    data = bytes(range(256)) * 40
    src = _file(tmp_path, data)
    hashed: list = []
    real = file_carry._whole_sha256

    def counting(fh):
        hashed.append(1)
        return real(fh)

    monkeypatch.setattr(file_carry, "_whole_sha256", counting)
    got = asyncio.run(file_carry.fetch_to(
        str(_dest_dir(tmp_path) / "out.bin"), _local_fetch(src), chunk=4096))
    assert got["chunks"] == 3 and got["sha256"] == hashlib.sha256(data).hexdigest()
    assert len(hashed) == 1


def test_a_host_that_still_hashes_at_the_first_piece_is_read_the_same(tmp_path):
    """A host from before claunch-xd5bn.1.2 also answers ``file_sha256`` on the
    first data piece; the caller checks against the head's digest only, so the
    fetch is unchanged (inv-peer-file-compat)."""
    data = b"y" * 9000
    src = _file(tmp_path, data)
    inner = _local_fetch(src)

    async def old_host(offset, length, size, mtime_ns):
        doc = await inner(offset, length, size, mtime_ns)
        if offset == 0:
            doc["file_sha256"] = hashlib.sha256(data).hexdigest()
        return doc

    dest = _dest_dir(tmp_path) / "out.bin"
    got = asyncio.run(file_carry.fetch_to(str(dest), old_host, chunk=4096))
    assert dest.read_bytes() == data and got["chunks"] == 3


@pytest.mark.parametrize("size, mtime_ns", [
    ("ten", None),
    (None, "later"),
    ([10], None),
    (None, {"ns": 1}),
])
def test_read_chunk_refuses_a_size_or_mtime_that_is_not_an_integer(tmp_path, size, mtime_ns):
    """A malformed ``size``/``mtime_ns`` is a refused request, not an uncaught
    ``ValueError``/``TypeError`` (claunch-xd5bn.1.1)."""
    src = _file(tmp_path, b"x" * 10)
    with pytest.raises(file_carry.CarryError, match="'size' and 'mtime_ns' must be integers"):
        file_carry.read_chunk(str(src), 0, 4, size=size, mtime_ns=mtime_ns)


def test_a_malformed_request_is_refused_before_the_file_is_opened(tmp_path):
    """The argument checks come first: a missing path does not turn a
    malformed request into an ``OSError``."""
    with pytest.raises(file_carry.CarryError, match="must be integers"):
        file_carry.read_chunk(str(tmp_path / "absent"), 0, 4, size="ten")
