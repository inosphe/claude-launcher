"""Masking credentials in a remote terminal job's output (claunch-supqt,
docs/remote-terminal.md section 5).

The shapes are :mod:`log_redact`'s (URL userinfo, ``Authorization`` values,
``Bearer`` tokens, ``name=value`` where the name says secret) plus GitHub
token shapes, which a ``GIT_TRACE`` or ``gh`` run prints. They are added here
and not in :mod:`log_redact` so the pool worker's logs keep the masking they
have (the pool's behaviour does not change).

Output arrives in chunks. :class:`LineRedactor` masks whole lines only and
holds the unfinished tail of a chunk until the next one, so a token split
across two chunks is masked like any other.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

from .log_redact import MASK, Redactor

_GITHUB = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")

#: An unfinished line longer than this is masked and sent as it is: a
#: command that prints no newline must not hold its output forever.
MAX_PENDING = 8 * 1024


def redact(text: str, redactor: Optional[Redactor] = None) -> str:
    """``text`` with every known credential shape (and the redactor's secret
    values) masked."""
    if not text:
        return text
    text = (redactor or Redactor())(text)
    return _GITHUB.sub(MASK, text)


class LineRedactor:
    """Masks a stream of chunks a line at a time.

    ``feed(chunk)`` returns the masked text of every line the chunk finished
    (with the line ends); ``flush()`` returns the masked rest at the stream's
    end. Joined, the outputs are ``redact`` of the whole stream line by line.
    """

    def __init__(self, secrets: Iterable[str] = (), *, max_pending: int = MAX_PENDING) -> None:
        self._redactor = Redactor(secrets)
        self._pending = ""
        self._max = max_pending

    def add_secret(self, *values: str) -> None:
        self._redactor.add(*values)

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        text = self._pending + chunk
        cut = max(text.rfind("\n"), text.rfind("\r"))
        if cut < 0:
            if len(text) <= self._max:
                self._pending = text
                return ""
            cut = len(text) - 1
        done, self._pending = text[:cut + 1], text[cut + 1:]
        return redact(done, self._redactor)

    def flush(self) -> str:
        rest, self._pending = self._pending, ""
        return redact(rest, self._redactor)
