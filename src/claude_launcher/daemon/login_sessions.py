"""Browser logins the web UI handed out, and how long each one lasts.

``POST /api/auth/session`` mints one of these per successful token paste and
puts its id in the login cookie. Until claunch-vagw7 the set never forgot an
id and the cookie carried no ``Max-Age``, so a login lasted as long as the
browser session and the daemon's own lifetime, and there was no way to ask
for anything else.

What a login's lifetime is comes from ``daemon.web_login_lifetime_days``
(``store.DAEMON_DEFAULTS``), read LIVE here so the Settings page can change it
without a restart:

* a positive number of days: the cookie carries that ``Max-Age`` and this
  registry refuses it once that much wall time has passed -- a daemon that
  stays up for weeks stops honouring a login it handed out weeks ago;
* ``0`` (the default) or less: no expiry. That is what the daemon always did
  -- the cookie is a browser-session cookie, and the only ways a login ends
  are the browser forgetting it or the daemon restarting (the registry lives
  in memory).

The registry answers ``in`` like the plain set it replaces, because that is
how the auth middleware and the local-sync operator check read it; an entry
past its lifetime answers ``False`` and is dropped on the way out.
"""

from __future__ import annotations

import math
import time
from typing import Dict, Iterable, Optional

from .. import store

#: The setting this module reads, named once so the API, the CLI help and the
#: docs point at the same key.
LIFETIME_KEY = "web_login_lifetime_days"

#: A lifetime longer than this is refused by the API (a century), so a typo
#: like ``1e9`` cannot quietly make every login permanent while the operator
#: believes an expiry is set. It is far above any choice the UI offers.
MAX_LIFETIME_DAYS = 36500.0

#: How long a file read of the setting is reused -- see :func:`lifetime_days`.
_MEMO_SECONDS = 2.0
_memo: Optional[float] = None
_memo_at: float = 0.0


def _days(value) -> float:
    """The configured lifetime in days; 0 for anything unusable or negative.

    ``store.daemon_config`` merges the file over the defaults, so a hand-typed
    string, ``None`` or NaN reaches here -- each of them means "no expiry"
    rather than an exception on a login.
    """
    try:
        days = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(days) or days <= 0:
        return 0.0
    return days


def lifetime_days(cfg: Optional[dict] = None) -> float:
    """The configured login lifetime in days (0 = never expires).

    ``cfg`` is what a caller that already read the document passes; without
    it this reads the config file through a short memo. The auth middleware
    asks on every request, and ``store.daemon_config`` deep-copies the whole
    document each time -- cheap on a small file, not on a machine with a
    price table and a relay list per poll. Two seconds is far below the time
    a person takes to change the setting and log in again, and a write the
    daemon itself accepts still lands within it.
    """
    if cfg is not None:
        return _days(cfg.get(LIFETIME_KEY))
    global _memo, _memo_at
    now = time.monotonic()
    if _memo is None or now - _memo_at >= _MEMO_SECONDS:
        try:
            _memo = _days(store.daemon_config().get(LIFETIME_KEY))
        except Exception:  # noqa: BLE001 -- an unreadable config file
            # Answers a login, not a settings read: a malformed document must
            # not lock every browser out of the dashboard that would tell the
            # person about it. The settings routes report the error itself.
            return 0.0
        _memo_at = now
    return _memo


def forget_memo() -> None:
    """Drop the memo, so the next read sees a change at once (tests, and the
    daemon's own settings write)."""
    global _memo
    _memo = None


def policy(cfg: Optional[dict] = None) -> dict:
    """What the login screen and the Settings card need to say about expiry.

    ``days`` is 0 when a login never expires; ``max_age`` is the cookie's
    ``Max-Age`` in seconds, or ``None`` for a browser-session cookie (the
    value the daemon sends, so a page never has to guess).
    """
    days = lifetime_days(cfg)
    return {
        "days": days,
        "max_age": None if days <= 0 else int(round(days * 86400)),
        "setting": LIFETIME_KEY,
    }


class LoginSessions:
    """Login ids this daemon has handed out, with the moment each was issued.

    Wall-clock time is taken from ``clock`` so a test can move it; the
    default is :func:`time.monotonic`, which does not jump when the machine's
    clock is corrected (a login's age is a duration, not a date).
    """

    def __init__(self, clock=None) -> None:
        self._issued: Dict[str, float] = {}
        self.clock = clock or time.monotonic

    def add(self, session_id: str) -> None:
        self._issued[str(session_id)] = self.clock()
        self._prune()

    def forget(self, session_id: str) -> None:
        self._issued.pop(str(session_id), None)

    def alive(self, session_id: Optional[str], *, days: Optional[float] = None) -> bool:
        """Whether this login is still good: issued, and not past its lifetime."""
        if not session_id:
            return False
        issued = self._issued.get(str(session_id))
        if issued is None:
            return False
        if days is None:
            days = lifetime_days()
        if days <= 0:
            return True
        if self.clock() - issued >= days * 86400:
            self.forget(session_id)
            return False
        return True

    def __contains__(self, session_id) -> bool:
        # The set's one operation the daemon and the tests use. A check that
        # needs the policy as of *that* request reads ``alive`` directly.
        return self.alive(session_id)

    def __len__(self) -> int:
        self._prune()
        return len(self._issued)

    def ids(self) -> Iterable[str]:
        self._prune()
        return tuple(self._issued)

    def _prune(self) -> None:
        """Drop everything already past the lifetime -- what a long-lived
        daemon would otherwise accumulate one browser per day."""
        days = lifetime_days()
        if days <= 0 or not self._issued:
            return
        cutoff = days * 86400
        now = self.clock()
        for sid in [s for s, at in self._issued.items() if now - at >= cutoff]:
            self._issued.pop(sid, None)


def cookie_lifetime(days: float) -> Optional[int]:
    """The ``Max-Age`` seconds for a login that lasts ``days`` (None = none)."""
    days = _days(days)
    return None if days <= 0 else int(round(days * 86400))
