"""claunch-nuxyf: planner.server HTTPS calls verify through the OS trust
store (truststore), falling back to the default context with only
VERIFY_X509_STRICT cleared. No network: urlopen is replaced."""
from __future__ import annotations

import ssl
import urllib.error
import urllib.request

import pytest

from claude_launcher import fleet_preflight, milestone, planner_http, tls, usage


class _FakeTruststore:
    made: list = []

    class SSLContext(ssl.SSLContext):
        def __new__(cls, protocol):
            ctx = super().__new__(cls, protocol)
            _FakeTruststore.made.append(ctx)
            return ctx


@pytest.fixture
def fake_truststore(monkeypatch):
    _FakeTruststore.made = []
    monkeypatch.setattr(tls, "_truststore", _FakeTruststore)
    return _FakeTruststore


def _assert_verifying(ctx):
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_truststore_is_chosen_when_available(fake_truststore):
    ctx = tls.os_trust_context()
    assert isinstance(ctx, _FakeTruststore.SSLContext)
    assert fake_truststore.made == [ctx]
    _assert_verifying(ctx)


def test_without_truststore_only_strict_is_cleared(monkeypatch):
    monkeypatch.setattr(tls, "_truststore", None)
    assert tls.truststore_context() is None
    ctx = tls.os_trust_context()
    _assert_verifying(ctx)
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        assert not ctx.verify_flags & strict
    default = ssl.create_default_context()
    assert ctx.verify_flags | strict == default.verify_flags | strict


def test_real_truststore_context_verifies():
    ctx = tls.truststore_context()
    if ctx is None:
        pytest.skip("truststore not installed")
    _assert_verifying(ctx)


def test_kimi_context_is_the_shared_non_strict_one(monkeypatch):
    sentinel = ssl.create_default_context()
    monkeypatch.setattr(tls, "non_strict_context", lambda: sentinel)
    assert usage._kimi_ssl_context() is sentinel


@pytest.fixture
def captured(monkeypatch):
    sentinel = ssl.create_default_context()
    monkeypatch.setattr(tls, "os_trust_context", lambda: sentinel)
    seen: dict = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        seen["url"] = getattr(req, "full_url", req)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return sentinel, seen


def test_preflight_http_probe_uses_the_shared_context(captured):
    sentinel, seen = captured
    assert fleet_preflight.http_probe("https://planner.test/t/ws") == (True, "HTTP 200")
    assert seen["context"] is sentinel


def test_planner_http_open_uses_the_shared_context(captured):
    sentinel, seen = captured
    planner_http._open(urllib.request.Request("https://planner.test/x"), 1.0)
    assert seen["context"] is sentinel


def test_milestone_post_uses_the_shared_context(captured):
    sentinel, seen = captured
    milestone._post("https://planner.test/w/ws/api/rule-ledger/freeze", {"a": 1}, 1.0)
    assert seen["context"] is sentinel


def test_preflight_names_an_untrusted_certificate(monkeypatch):
    def reject(*_a, **_k):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(
            1, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate"))
    monkeypatch.setattr(urllib.request, "urlopen", reject)
    ok, detail = fleet_preflight.http_probe("https://self.test:8443")
    assert ok is False
    assert detail.startswith("https://self.test:8443: TLS certificate not trusted: ")
    assert "self-signed" in detail


def test_address_of():
    assert tls.address_of("https://Yusanghyun-D06:8443/t/x") == "yusanghyun-d06:8443"
    assert tls.address_of("https://relay.test/t/gds6") == "relay.test:443"
    assert tls.address_of("https://[::1]:8443/") == "[::1]:8443"
    assert tls.address_of("http://yusanghyun-d06:8443/") == ""


def test_store_reads_only_explicit_host_port(home):
    from claude_launcher import store
    assert store.tls_skip_verify_hosts({}) == []
    doc = {"tls_skip_verify_hosts": ["Yusanghyun-D06:8443", "barehost", 5,
                                     "x:notaport", "yusanghyun-d06:8443"]}
    assert store.tls_skip_verify_hosts(doc) == ["yusanghyun-d06:8443"]


def test_listed_address_skips_verification(caplog):
    ctx, skipped = tls.context_for("https://yusanghyun-d06:8443/t/gds6",
                                   ["yusanghyun-d06:8443"])
    assert skipped is True
    assert ctx.verify_mode == ssl.CERT_NONE and ctx.check_hostname is False


def test_unlisted_address_keeps_verifying(monkeypatch):
    sentinel = ssl.create_default_context()
    monkeypatch.setattr(tls, "os_trust_context", lambda: sentinel)
    listed = ["yusanghyun-d06:8443"]
    # same host, other port; other host; plain http
    for url in ("https://yusanghyun-d06:443/", "https://relay.test/t/gds6",
                "http://yusanghyun-d06:8443/"):
        assert tls.context_for(url, listed) == (sentinel, False)
    # the default (empty config in the isolated home) verifies everything
    assert tls.context_for("https://yusanghyun-d06:8443/") == (sentinel, False)


def test_config_list_reaches_the_preflight_probe(monkeypatch):
    from claude_launcher import store
    monkeypatch.setattr(store, "tls_skip_verify_hosts", lambda doc=None: ["self.test:8443"])
    seen = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        return _Resp()
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ok, detail = fleet_preflight.http_probe("https://self.test:8443/t/ws")
    assert ok is True
    assert detail == f"HTTP 200 ({tls.SKIPPED_NOTE})"
    assert seen["context"].verify_mode == ssl.CERT_NONE
    ok, detail = fleet_preflight.http_probe("https://other.test:8443/t/ws")
    assert detail == "HTTP 200"
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED
