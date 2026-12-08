"""SSL contexts for outbound HTTPS that must pass a corporate TLS-inspection CA.

The machine this runs on may sit behind a TLS-inspection proxy whose root
(observed: ``O=NCSOFT, CN=SSLVACERT_ECC``) is in the OS trust store. Python
3.13+ turns on ``VERIFY_X509_STRICT`` by default, and OpenSSL then rejects
that root ("Basic Constraints of CA cert not marked critical") even though
``ssl.create_default_context()`` loaded it from the OS store (claunch-nuxyf).

:func:`os_trust_context` is the one context for such calls: verification
through the OS's own validator (``truststore``) when it is installed, else
the default context with only ``VERIFY_X509_STRICT`` cleared. Both keep
``CERT_REQUIRED`` and hostname checking -- a self-signed certificate the OS
does not trust still fails.

The one exception is an address the user names in the config file:
``tls_skip_verify_hosts`` (a list of ``host:port``, empty by default,
:func:`claude_launcher.store.tls_skip_verify_hosts`). :func:`context_for`
gives https requests to exactly those addresses a context without
certificate or hostname verification and reports that it did, so callers
can show it (scope added to claunch-nuxyf with the user's approval; case:
a mux-relay self-signed certificate whose SAN is only localhost/127.0.0.1).
Every other address keeps :func:`os_trust_context`.
"""
from __future__ import annotations

import logging
import ssl
import urllib.parse
from typing import Iterable, Optional, Set, Tuple

log = logging.getLogger("claunch.tls")

try:
    import truststore as _truststore
except ImportError:  # Python < 3.10, or truststore not installed
    _truststore = None


def truststore_context() -> Optional[ssl.SSLContext]:
    """A context verifying through the OS validator (Windows SChannel, macOS
    Security framework, OpenSSL's default store on Linux); ``None`` when
    ``truststore`` is unavailable."""
    if _truststore is None:
        return None
    return _truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def non_strict_context() -> ssl.SSLContext:
    """``ssl.create_default_context()`` with only ``VERIFY_X509_STRICT``
    cleared (Python's 3.13 compatibility guidance); ``CERT_REQUIRED`` and
    ``check_hostname`` stay on."""
    context = ssl.create_default_context()
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        context.verify_flags &= ~strict
    return context


def os_trust_context() -> ssl.SSLContext:
    """truststore first, else :func:`non_strict_context`. Built per call so
    the choice follows the module state (tests swap ``_truststore``)."""
    return truststore_context() or non_strict_context()


def is_cert_failure(exc: BaseException) -> bool:
    """True when ``exc`` (or the ``reason`` a ``URLError`` wraps) is a
    certificate verification failure."""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, ssl.SSLCertVerificationError) or isinstance(
        exc, ssl.SSLCertVerificationError)


def address_of(url: str) -> str:
    """``host:port`` (lowercased) of an https URL, the port defaulted to 443;
    ``""`` for anything that is not https or has no host."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or 443
    except ValueError:
        return ""
    if parts.scheme.lower() != "https" or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def unverified_context() -> ssl.SSLContext:
    """A client context that checks neither the certificate nor the host
    name. Only :func:`context_for` hands it out, and only for listed
    addresses."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


_warned: Set[str] = set()


def context_for(url: str, skip_hosts: Optional[Iterable[str]] = None
                ) -> Tuple[ssl.SSLContext, bool]:
    """``(context, skipped)`` for a request to ``url``. ``skipped`` is true
    when the URL's ``host:port`` is listed in ``tls_skip_verify_hosts``
    (``skip_hosts`` overrides the config read, for tests) -- the context then
    verifies nothing, and a warning is logged once per address per process.
    Otherwise it is :func:`os_trust_context`."""
    address = address_of(url)
    if address:
        if skip_hosts is None:
            from . import store
            skip_hosts = store.tls_skip_verify_hosts()
        if address in {h.strip().lower() for h in skip_hosts}:
            if address not in _warned:
                _warned.add(address)
                log.warning("TLS verification skipped for %s (listed in "
                            "tls_skip_verify_hosts)", address)
            return unverified_context(), True
    return os_trust_context(), False


SKIPPED_NOTE = "TLS verification skipped: listed in tls_skip_verify_hosts"
