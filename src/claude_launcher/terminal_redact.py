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

from . import log_redact
from .log_redact import MASK, Redactor

_GITHUB = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")

#: An unfinished line longer than this is masked and sent in part: a
#: command that prints no newline must not hold its output forever.
MAX_PENDING = 8 * 1024
#: How much of such a line stays held for the next chunk, so a credential
#: near the cut is masked whole once the rest of it arrives.
KEEP_TAIL = 256
#: Where a long line may be cut: after a separator, so a credential is not
#: split between the part sent and the part held.
_SEPARATORS = " \t,;\"'&"
#: A lead-in whose value follows it (``Authorization: Bearer <token>``,
#: ``password = ``, ``"api_key": "``): a cut right after one would send the
#: name without the value it masks. The names and separators are
#: :mod:`log_redact`'s own (``_SECRET_NAME``, the ``=`` / ``: `` of ``_NAMED``).
_LEAD_IN = re.compile(r"(?i)(?:\bauthorization\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?"
                      r"|\b(?:bearer|basic|token)\s+"
                      r"|\b" + log_redact._SECRET_NAME + r"\"?(?:\s*=\s*|:\s+)[\"']?)$")
#: The shapes a cut must not fall inside: a match that starts before the cut
#: and ends after it would be sent as a name and a value in two parts, and
#: the part with the value alone matches nothing (sched re-review 2).
_WHOLE = (log_redact._AUTH_HEADER, log_redact._BEARER, log_redact._NAMED,
          log_redact._URL_USERINFO, _GITHUB)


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
            size = _long_cut(text, min(KEEP_TAIL, self._max // 4), 2 * self._max)
            if size <= 0:
                self._pending = text
                return ""
            cut = size - 1
        done, self._pending = text[:cut + 1], text[cut + 1:]
        return redact(done, self._redactor)

    def flush(self) -> str:
        rest, self._pending = self._pending, ""
        return redact(rest, self._redactor)


def _long_cut(text: str, keep: int = KEEP_TAIL, hard: int = 2 * MAX_PENDING) -> int:
    """Where to cut a line with no line end that grew past the limit: the
    length of the part to send now.

    At least ``keep`` characters (:data:`KEEP_TAIL` for the default limit) stay held; the cut moves back to
    the last separator before that point and then before a lead-in such as
    ``Bearer`` that it would part from its value. A line with no separator
    at all (a long base64 blob) is cut at the fixed point -- a credential
    that crosses it there is masked only in part (docs/remote-terminal.md
    section 5)."""
    limit = max(1, len(text) - keep)
    sep = max(text.rfind(ch, 0, limit) for ch in _SEPARATORS)
    cut = sep + 1 if sep >= 0 else limit
    while True:
        moved = cut
        lead = _LEAD_IN.search(text, 0, moved)
        if lead is not None:
            moved = lead.start()
        for pattern in _WHOLE:
            for m in pattern.finditer(text):
                if m.start() < moved < m.end():
                    moved = m.start()
        if moved == cut:
            break
        cut = moved
    # The whole line is one credential's shape so far: send nothing yet.
    # Past ``hard`` characters the hold ends and the line is cut at the
    # fixed point, so the memory a line can hold stays bounded.
    if cut <= 0:
        return limit if len(text) > hard else 0
    return cut
