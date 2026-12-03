"""Masking credentials in text a test worker sends to a daemon
(claunch-i5bqz.26): a lease's output and the worker's own log.

The worker masks before it sends and the daemon masks again before it
stores, so a worker that does not mask (or masks less) still leaves nothing
behind on the daemon. What is masked:

* the userinfo of a URL (``https://user:secret@host`` -> ``https://***@host``);
* an ``Authorization`` header's value, and ``Bearer <token>`` anywhere;
* ``name=value`` / ``name: value`` where the name says token, secret,
  password, passwd, api key, credential or auth;
* the values of the given secrets (the worker passes the values of its own
  environment variables whose names say so, and its daemon tokens).
"""

from __future__ import annotations

import os
import re
from typing import Iterable, List, Mapping, Optional

MASK = "***"

#: A secret shorter than this is not masked by value: masking ``1`` or
#: ``true`` everywhere would ruin the log and protect nothing.
MIN_SECRET = 6

_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@:]+(?::[^/\s@]*)?@")
_AUTH_HEADER = re.compile(r"(?i)(\bauthorization\s*[:=]\s*)(?:(bearer|basic|token)\s+)?\S+")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|credential|auth(?!or))[A-Za-z0-9_.-]*"
# ``=`` or ``: `` (a colon then space), not ``::``: a pytest node id such as
# ``tests/test_auth.py::test_x`` is not a name and a value. An optional quote
# before the separator covers JSON (``"token": "..."``).
# Not the scheme word of an Authorization header, nor a value already masked:
# _AUTH_HEADER has handled those.
_NAMED = re.compile(r"(?i)\b(" + _SECRET_NAME + r")(\"?(?:\s*=\s*|:\s+))"
                    r"(?!(?:bearer|basic|token)\s)(?!\*\*\*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)")
_SECRET_ENV = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|credential|auth(?!or))")


def secret_env_values(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """The values of the environment variables whose names say they hold a
    secret, long enough to mask by value."""
    env = os.environ if environ is None else environ
    return [v for k, v in env.items() if _SECRET_ENV.search(k) and len(v or "") >= MIN_SECRET]


class Redactor:
    """``redact(text)`` with a fixed set of secret values."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        values = {s for s in secrets if isinstance(s, str) and len(s) >= MIN_SECRET}
        # Longest first: a secret that contains another is masked whole.
        self._values = sorted(values, key=len, reverse=True)

    def add(self, *secrets: str) -> None:
        self.__init__([*self._values, *secrets])

    def __call__(self, text: str) -> str:
        if not text:
            return text
        for value in self._values:
            if value in text:
                text = text.replace(value, MASK)
        return redact(text)


def redact(text: str) -> str:
    """Mask the credential shapes this module names (no secret values)."""
    if not text:
        return text
    text = _URL_USERINFO.sub(lambda m: m.group(1) + MASK + "@", text)
    text = _AUTH_HEADER.sub(lambda m: m.group(1) + (m.group(2) + " " if m.group(2) else "") + MASK, text)
    text = _BEARER.sub(lambda m: m.group(1) + MASK, text)
    text = _NAMED.sub(lambda m: m.group(1) + m.group(2) + MASK, text)
    return text
