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

This module is the transfer half only, kept apart from ``export`` so the
generic peer file transfer that follows (direction, allowed paths, chunking,
authentication -- its own issue) can start from it. It does not decide what
may be produced; the caller of :func:`produce` does.
"""

import base64
import hashlib
import os
import shutil
import tempfile
from typing import Callable, List, Optional, Tuple

#: The word in a producer's argv that :func:`produce` replaces with the
#: host's own temporary output file.
OUT = "{out}"

#: The largest file one answer carries. A board export is about 12 KB a row
#: (claunch board, 2096 rows: 24.9 MB); a file over this is refused rather
#: than sent, and the caller's fallback (milestone's show bundles) answers.
MAX_BYTES = 64 * 1024 * 1024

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
            "sha256": hashlib.sha256(data).hexdigest()}


def unpack(doc) -> bytes:
    """The bytes :func:`pack` carried, checked against its size and digest.

    Raises :class:`CarryError` for an answer that is not a packed file or does
    not match what it says it carries (a cut answer must not be written as if
    it were the whole file)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("content"), str):
        raise CarryError("the answer carries no file content")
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
