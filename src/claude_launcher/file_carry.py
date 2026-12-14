"""Carry one file's bytes inside a peer answer (claunch-xd5bn).

A command that can only write its result to a file (``bd export -o <file>``)
cannot be run for a caller on another machine as-is: the path the caller
names is on the caller's disk, not the host's. The shape chosen for that
(claunch-xd5bn, decisions d-export-shape (a) and d-transfer-scope "split") is:

* the HOST runs a producer whose argv is fixed in its own code, with the
  output path replaced by a fresh temporary file of its own
  (:func:`produce`), and answers with that file's bytes (:func:`pack`);
* the CALLER checks what arrived (:func:`unpack`) and writes it to the path
  it chose itself (:func:`write_to`).

No path crosses the wire in either direction: the caller never names a file
on the host, and the host never learns where the caller writes. That keeps
the relay's rule that the host's argv is fixed in code and the caller sends
no paths or flags (beads_relay.CLI_OPERATIONS).

This module is the transfer half only. It does not decide what may be
produced or read; the caller of :func:`produce` and :func:`read_chunk` does.

The same answer shape carries ``peer_file``'s reads (claunch-xd5bn.1). A file
too large for one answer is fetched in pieces: the host answers
:func:`read_chunk` for one ``(offset, length)`` at a time, and the caller
joins them with :func:`fetch_to`. The first request (length 0) answers the
file's size, mtime and whole-file sha256 and no content; every later request
repeats the size and mtime, and the host refuses it when the file no longer
has them. The caller writes the pieces to a temporary file beside the target
and renames it over the target only when the whole-file sha256 matches, so a
file that changed between pieces, a refused piece or a timed-out round trip
leaves nothing behind. Offset and length are positions the host reads at;
they are never a command's argument.
"""

import base64
import hashlib
import os
import shutil
import tempfile
from typing import Awaitable, Callable, List, Optional, Tuple

#: The word in a producer's argv that :func:`produce` replaces with the
#: host's own temporary output file.
OUT = "{out}"

#: The largest file one answer carries. A board export is about 12 KB a row
#: (claunch board, 2096 rows: 24.9 MB); a file over this is refused rather
#: than sent, and the caller's fallback (milestone's show bundles) answers.
MAX_BYTES = 64 * 1024 * 1024

#: The answer shape's version. An answer without it is the first shape
#: (claunch-xd5bn) and is read the same way.
FORMAT = 1

#: The largest piece one chunk answer carries. Chosen to fit the relay's
#: 30 s round trip (peer_http); base64 makes it about 10.7 MB on the wire
#: for bytes that are not text. Measuring it is claunch-xd5bn.2.
CHUNK_MAX = 8 * 1024 * 1024

#: The largest file a chunked fetch accepts: checked against the size the
#: first request answers, before any piece is fetched or written.
TOTAL_MAX = 1024 * 1024 * 1024

Runner = Callable[[List[str], str], Tuple[int, str, str]]


class CarryError(Exception):
    """A file could not be produced, packed or accepted."""


def _scratch() -> Optional[str]:
    where = os.environ.get("CLAUNCH_SCRATCH") or None
    return where if where and os.path.isdir(where) else None


def produce(argv: List[str], cwd: str, runner: Runner,
            *, max_bytes: Optional[int] = None) -> Tuple[int, str, str, bytes]:
    """Run ``argv`` with :data:`OUT` replaced by a fresh temporary file and
    answer ``(code, stdout, stderr, the file's bytes)``.

    The file lives in a directory made for this one call (under
    ``$CLAUNCH_SCRATCH`` when the process has one) and is removed whatever
    happened. A producer that exits non-zero answers ``b""``; one that wrote
    more than ``max_bytes`` (default :data:`MAX_BYTES`) raises :class:`CarryError`.
    """
    limit = MAX_BYTES if max_bytes is None else max_bytes
    if argv.count(OUT) != 1:
        raise CarryError(f"a producer's argv names {OUT} exactly once")
    folder = tempfile.mkdtemp(prefix="carry-", dir=_scratch())
    target = os.path.join(folder, "out")
    try:
        code, out, err = runner([target if w == OUT else w for w in argv], cwd)
        if code != 0:
            return code, out, err, b""
        try:
            size = os.path.getsize(target)
        except OSError:
            return code, out, err, b""
        if size > limit:
            raise CarryError(f"the produced file is {size} bytes, over the "
                             f"{limit}-byte limit of one answer")
        with open(target, "rb") as fh:
            return code, out, err, fh.read()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def pack(data: bytes) -> dict:
    """The answer that carries ``data``: ``content`` (UTF-8 text, or base64
    when the bytes are not UTF-8), ``encoding``, ``bytes`` and ``sha256``."""
    try:
        content, encoding = data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        content, encoding = base64.b64encode(data).decode("ascii"), "base64"
    return {"content": content, "encoding": encoding, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "format": FORMAT}


def unpack(doc) -> bytes:
    """The bytes :func:`pack` carried, checked against its size and digest.

    Raises :class:`CarryError` for an answer that is not a packed file or does
    not match what it says it carries (a cut answer must not be written as if
    it were the whole file)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("content"), str):
        raise CarryError("the answer carries no file content")
    version = doc.get("format", FORMAT)
    if not isinstance(version, int) or version > FORMAT:
        raise CarryError(f"the answer's format {version!r} is newer than this "
                         f"daemon reads ({FORMAT}) -- upgrade this daemon")
    encoding = doc.get("encoding")
    if encoding == "utf-8":
        data = doc["content"].encode("utf-8")
    elif encoding == "base64":
        try:
            data = base64.b64decode(doc["content"], validate=True)
        except ValueError as exc:
            raise CarryError(f"the answer's base64 content is broken: {exc}") from None
    else:
        raise CarryError(f"the answer's encoding {encoding!r} is unknown")
    if doc.get("bytes") != len(data):
        raise CarryError(f"the answer says {doc.get('bytes')!r} bytes and carries {len(data)}")
    if doc.get("sha256") != hashlib.sha256(data).hexdigest():
        raise CarryError("the answer's content does not match its sha256")
    return data


def write_to(path: str, data: bytes) -> None:
    """Write ``data`` to ``path`` on this machine, whole or not at all: a
    temporary file beside it, then a rename over it."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".carry-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# chunked transfer (claunch-xd5bn.1)
# --------------------------------------------------------------------------- #
def _whole_sha256(fh) -> str:
    digest = hashlib.sha256()
    fh.seek(0)
    for block in iter(lambda: fh.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def read_chunk(path: str, offset, length, *, size=None, mtime_ns=None,
               chunk_max: Optional[int] = None) -> dict:
    """One piece of the file at ``path``, as the HOST answers it.

    ``offset`` and ``length`` are positions to read at, nothing more. A
    negative value, an offset past the end of the file and a length over
    ``chunk_max`` (default :data:`CHUNK_MAX`) are refused. When ``size`` and
    ``mtime_ns`` are given (every request after the first) and the file no
    longer has them, the piece is refused: the file changed during the
    transfer. The head request -- ``offset`` 0 and ``length`` 0 -- also
    answers ``file_sha256``, the whole file's digest, which the caller checks
    the joined pieces against; no other request reads the whole file
    (claunch-xd5bn.1.2).

    Every argument is checked before the file is opened: a value that is not
    an integer is a :class:`CarryError` like any other refused request,
    never an uncaught ``ValueError`` (claunch-xd5bn.1.1).

    Answers :func:`pack` of the piece plus ``size``, ``mtime_ns``, ``offset``.
    """
    cap = CHUNK_MAX if chunk_max is None else chunk_max
    try:
        offset, length = int(offset), int(length)
    except (TypeError, ValueError):
        raise CarryError("'offset' and 'length' must be integers") from None
    try:
        size = None if size is None else int(size)
        mtime_ns = None if mtime_ns is None else int(mtime_ns)
    except (TypeError, ValueError):
        raise CarryError("'size' and 'mtime_ns' must be integers") from None
    if offset < 0 or length < 0:
        raise CarryError("'offset' and 'length' must not be negative")
    if length > cap:
        raise CarryError(f"'length' {length} is over the {cap}-byte limit of one piece")
    with open(path, "rb") as fh:
        st = os.fstat(fh.fileno())
        if size is not None and size != st.st_size:
            raise CarryError(f"the file changed during the transfer: it is "
                             f"{st.st_size} bytes, the transfer began at {size}")
        if mtime_ns is not None and mtime_ns != st.st_mtime_ns:
            raise CarryError("the file changed during the transfer: its "
                             "modification time moved")
        if offset > st.st_size:
            raise CarryError(f"'offset' {offset} is past the end of the "
                             f"{st.st_size}-byte file")
        answer = {}
        if offset == 0 and length == 0:
            answer["file_sha256"] = _whole_sha256(fh)
        fh.seek(offset)
        data = fh.read(length)
    answer.update(pack(data))
    answer.update({"size": st.st_size, "mtime_ns": st.st_mtime_ns, "offset": offset})
    return answer


#: ``fetch(offset, length, size, mtime_ns)`` -> the host's :func:`read_chunk`
#: answer, however it travels (a local call, a relay round trip).
Fetch = Callable[[int, int, Optional[int], Optional[int]], Awaitable[dict]]


def _chunk_answer(doc) -> dict:
    """``doc`` if it is a chunk answer; an old host's answer is not."""
    if not isinstance(doc, dict) or "offset" not in doc or "mtime_ns" not in doc:
        raise CarryError("the host does not know chunked reads (its answer "
                         "has no offset) -- upgrade the host's daemon")
    return doc


async def fetch_to(dest: str, fetch: Fetch, *, chunk: Optional[int] = None,
                   total_max: Optional[int] = None) -> dict:
    """Fetch a whole file piece by piece and write it to ``dest``.

    The first request (length 0) learns the size, mtime and whole-file
    sha256; a size over ``total_max`` (default :data:`TOTAL_MAX`) is refused
    before anything is fetched or written. Pieces go to a temporary file
    beside ``dest``; the rename over ``dest`` happens only when the joined
    bytes have the whole-file sha256. Any failure -- a refused piece, a
    mismatch, a round trip that timed out or was cancelled -- removes the
    temporary file and leaves ``dest`` as it was.

    Answers ``{bytes, sha256, chunks}``.
    """
    step = CHUNK_MAX if chunk is None else chunk
    cap = TOTAL_MAX if total_max is None else total_max
    head = _chunk_answer(await fetch(0, 0, None, None))
    size, mtime_ns, want = head.get("size"), head.get("mtime_ns"), head.get("file_sha256")
    if not isinstance(size, int) or size < 0 or not isinstance(want, str):
        raise CarryError("the host's first answer has no size or whole-file sha256")
    if size > cap:
        raise CarryError(f"the file is {size} bytes, over the {cap}-byte limit "
                         f"of a chunked transfer")
    folder = os.path.dirname(os.path.abspath(dest)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".carry-", dir=folder)
    digest = hashlib.sha256()
    pieces = 0
    try:
        with os.fdopen(fd, "wb") as fh:
            offset = 0
            while offset < size:
                doc = _chunk_answer(await fetch(offset, min(step, size - offset),
                                                size, mtime_ns))
                if doc.get("offset") != offset:
                    raise CarryError(f"asked for offset {offset}, the host "
                                     f"answered {doc.get('offset')!r}")
                data = unpack(doc)
                if not data:
                    raise CarryError(f"the host answered no bytes at offset {offset}")
                fh.write(data)
                digest.update(data)
                offset += len(data)
                pieces += 1
        if offset != size:
            raise CarryError(f"received {offset} bytes of a {size}-byte file")
        if digest.hexdigest() != want:
            raise CarryError("the joined pieces do not match the file's sha256 "
                             "-- it changed during the transfer")
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {"bytes": size, "sha256": want, "chunks": pieces}
