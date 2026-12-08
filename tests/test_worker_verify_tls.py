"""TLS certificate verification for a worker's daemon connections (claunch-i5bqz.47).

``verify_tls`` is set by ``claunch worker add-daemon --no-verify-tls`` and by
the local settings (CLI, localhost page). It is read in one place,
``worker_config.effective_verify_tls``; the transport, ``worker daemons`` and
the settings page all go through it. A daemon's remote change can never set it.
"""

import asyncio
import json
import ssl

import pytest

from claude_launcher import cli, worker_config as wc, worker_settings as wset
from claude_launcher import worker_policy as wp
from claude_launcher import worker_transport as wt
from claude_launcher import worker_process as wproc
from claude_launcher.daemon import relay_uplink


def run(capsys, *argv):
    rc = cli.main(["worker", *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


# ---- (a) (b) the flag writes the field; the default verifies ---------------- #

def test_no_verify_tls_on_a_lan_entry_writes_verify_tls_false(capsys):
    assert run(capsys, "add-daemon", "https://10.0.0.5:8765", "--no-verify-tls")[0] == 0
    entry = wc.load()["daemons"]["10.0.0.5-8765"]
    assert entry["verify_tls"] is False and "relay" not in entry
    assert wc.effective_verify_tls(entry) is False


def test_no_verify_tls_on_a_relay_entry_writes_relay_verify_tls_false(capsys):
    rc, _, _ = run(capsys, "add-daemon", "--relay", "wss://relay-nc:8443/", "--relay-token", "t",
                   "--backend", "office-pc", "--no-verify-tls")
    assert rc == 0
    entry = wc.load()["daemons"]["office-pc"]
    assert entry["relay"]["verify_tls"] is False and "verify_tls" not in entry
    assert wc.effective_verify_tls(entry) is False


def test_without_the_flag_the_entry_verifies_and_writes_no_key(capsys):
    assert run(capsys, "add-daemon", "https://10.0.0.5:8765")[0] == 0
    assert run(capsys, "add-daemon", "--relay", "wss://relay.example/", "--relay-token", "t",
               "--backend", "b")[0] == 0
    daemons = wc.load()["daemons"]
    assert "verify_tls" not in daemons["10.0.0.5-8765"]
    assert "verify_tls" not in daemons["b"]["relay"]
    assert wc.effective_verify_tls(daemons["10.0.0.5-8765"]) is True
    assert wc.effective_verify_tls(daemons["b"]) is True


def test_the_flag_prints_a_warning_naming_the_risk(capsys):
    _, _, err = run(capsys, "add-daemon", "https://10.0.0.5:8765", "--no-verify-tls")
    assert "TLS certificate verification is OFF" in err and "man-in-the-middle" in err


# ---- (c) --replace applies the option value ---------------------------------- #

def test_replace_sets_the_value_the_option_gives(capsys):
    run(capsys, "add-daemon", "https://10.0.0.5:8765", "--no-verify-tls")
    assert run(capsys, "add-daemon", "https://10.0.0.5:8765", "--replace", "--no-verify-tls")[0] == 0
    assert wc.load()["daemons"]["10.0.0.5-8765"]["verify_tls"] is False
    assert run(capsys, "add-daemon", "https://10.0.0.5:8765", "--replace")[0] == 0
    assert "verify_tls" not in wc.load()["daemons"]["10.0.0.5-8765"]


# ---- one reader ------------------------------------------------------------ #

@pytest.mark.parametrize("entry, want", [
    ({"relay": {"url": "u", "token": "t", "backend": "b", "verify_tls": False}, "verify_tls": True}, False),
    ({"relay": {"url": "u", "token": "t", "backend": "b", "verify_tls": True}, "verify_tls": False}, True),
    ({"relay": {"url": "u", "token": "t", "backend": "b"}, "verify_tls": False}, False),
    ({"url": "https://h:1", "verify_tls": False}, False),
    ({"url": "https://h:1"}, True),
])
def test_effective_verify_tls_reads_the_relay_position_first(entry, want):
    assert wc.effective_verify_tls(entry) is want


def test_a_non_boolean_verify_tls_is_refused_at_load(tmp_path):
    raw = {"daemons": {"d": {"url": "https://h:1", "verify_tls": "false"}}}
    with pytest.raises(wc.ConfigError, match="verify_tls"):
        wc.normalize(raw)


def test_the_daemon_list_marks_an_unverified_entry(capsys):
    run(capsys, "add-daemon", "https://10.0.0.5:8765", "--no-verify-tls")
    run(capsys, "add-daemon", "https://10.0.0.6:8765")
    rc, out, _ = run(capsys, "daemons", "--json")
    rows = {r["name"]: r for r in json.loads(out)["daemons"]}
    assert rows["10.0.0.5-8765"]["verify_tls"] is False and rows["10.0.0.6-8765"]["verify_tls"] is True
    _, text, _ = run(capsys, "daemons")
    assert "10.0.0.5-8765" in text and "TLS NOT VERIFIED" in text
    assert "10.0.0.6-8765" in text and text.count("TLS NOT VERIFIED") == 1


def test_local_setter_writes_where_the_reader_looks(capsys):
    run(capsys, "add-daemon", "https://10.0.0.5:8765")
    run(capsys, "add-daemon", "--relay", "wss://r/", "--relay-token", "t", "--backend", "b")
    assert run(capsys, "config", "daemon-verify-tls", "10.0.0.5-8765", "off")[0] == 0
    assert run(capsys, "config", "daemon-verify-tls", "b", "off")[0] == 0
    daemons = wc.load()["daemons"]
    assert daemons["10.0.0.5-8765"]["verify_tls"] is False
    assert daemons["b"]["relay"]["verify_tls"] is False and "verify_tls" not in daemons["b"]
    assert run(capsys, "config", "daemon-verify-tls", "ghost", "on")[0] == 2


# ---- remote change cannot set it --------------------------------------------- #

def test_a_remote_change_naming_verify_tls_is_refused_and_changes_nothing():
    cfg = wc.normalize({"daemons": {"d1": {"url": "https://h:1"}}})
    before = json.dumps(cfg, sort_keys=True)
    for request in (
        {"daemon": "d1", "set": {"verify_tls": False}},
        {"daemon": "d1", "set": {"daemons": {"d1": {"verify_tls": False}}}},
    ):
        new, rejections = wc.apply_remote_change(cfg, request)
        assert rejections, request
        assert new is cfg and json.dumps(new, sort_keys=True) == before
    _, rejections = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"verify_tls": False}})
    assert rejections[0]["code"] == "unknown_field"


# ---- settings page -------------------------------------------------------- #

def test_settings_page_sets_and_shows_the_value(tmp_path):
    file = tmp_path / "config.json"
    wc.save(wc.normalize({"daemons": {"lan": {"url": "https://h:1"},
                                      "rel": {"relay": {"url": "u", "token": "t", "backend": "b"}}}}), file)
    reading = wp.Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=900, cpus=8)
    state = wset.State(file=file, measure=lambda: reading, status=lambda: None)
    assert state.set_daemon_verify("lan", False) == {"ok": True}
    assert state.set_daemon_verify("rel", False) == {"ok": True}
    assert state.set_daemon_verify("lan", "no") == {"ok": False, "errors": ["verify_tls must be true or false"]}
    assert state.set_daemon_verify("ghost", True)["ok"] is False
    view = state.view()
    assert view["tls"] == {"lan": False, "rel": False}
    assert "verify_tls" in view["config"]["daemons"]["lan"]


def test_two_daemons_on_one_relay_token_must_agree_on_verify_tls():
    """Relay daemons sharing (url, token) share one uplink keyed by verify_tls;
    different values would replace each other's uplink on every call."""
    relay = {"url": "wss://r/", "token": "t"}
    apart = {"daemons": {"a": {"relay": dict(relay, backend="a", verify_tls=False)},
                         "b": {"relay": dict(relay, backend="b", verify_tls=True)}}}
    with pytest.raises(wc.ConfigError, match="same relay and token"):
        wc.normalize(apart)
    agree = {"daemons": {"a": {"relay": dict(relay, backend="a", verify_tls=False)},
                         "b": {"relay": dict(relay, backend="b", verify_tls=False)}}}
    assert wc.normalize(agree)["daemons"]["b"]["relay"]["verify_tls"] is False
    cfg = wc.normalize({"daemons": {"a": {"relay": dict(relay, backend="a")},
                                    "b": {"relay": dict(relay, backend="b")}}})
    with pytest.raises(wc.ConfigError, match="same relay and token"):
        wc.set_verify_tls(cfg, "a", False)


def test_a_clash_at_add_daemon_is_an_error_line_and_writes_nothing(capsys):
    run(capsys, "add-daemon", "--relay", "wss://r/", "--relay-token", "t", "--backend", "a",
        "--no-verify-tls")
    before = wc.path().read_text()
    rc, out, err = run(capsys, "add-daemon", "--relay", "wss://r/", "--relay-token", "t", "--backend", "b")
    assert rc == 2
    assert err.startswith("error: ") and "same relay and token" in err
    assert "Traceback" not in err and out == ""
    assert wc.path().read_text() == before
    assert "b" not in wc.load()["daemons"]


def test_a_clash_at_daemon_verify_tls_is_an_error_line_and_keeps_the_value(capsys):
    run(capsys, "add-daemon", "--relay", "wss://r/", "--relay-token", "t", "--backend", "a")
    run(capsys, "add-daemon", "--relay", "wss://r/", "--relay-token", "t", "--backend", "b")
    rc, _, err = run(capsys, "config", "daemon-verify-tls", "a", "off")
    assert rc == 2
    assert err.startswith("error: ") and "same relay and token" in err and "Traceback" not in err
    assert wc.effective_verify_tls(wc.load()["daemons"]["a"]) is True


def test_a_settings_page_clash_is_refused_as_input_not_raised(tmp_path):
    file = tmp_path / "config.json"
    wc.save(wc.normalize({"daemons": {"a": {"relay": {"url": "u", "token": "t", "backend": "a"}},
                                      "b": {"relay": {"url": "u", "token": "t", "backend": "b"}}}}), file)
    reading = wp.Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=900, cpus=8)
    state = wset.State(file=file, measure=lambda: reading, status=lambda: None)
    result = state.set_daemon_verify("a", False)
    assert result["ok"] is False and "same relay and token" in result["errors"][0]


# ---- (d) uplink rebuild and certificate failure text --------------------- #

class FakeUplink:
    """Stands in for RelayUplink: connected at once, ends when stopped."""
    made = []

    def __init__(self, *, url, token, name, local_host, local_port, verify_tls):
        self.url, self.verify_tls = url, verify_tls
        self.connected = False
        self.last_error = ""
        self.stopped = False
        self._stop = asyncio.Event()
        FakeUplink.made.append(self)

    async def run(self):
        self.connected = True
        await self._stop.wait()
        self.connected = False

    def stop(self):
        self.stopped = True
        self._stop.set()

    async def peer_http(self, peer, request, *, timeout=30.0):
        return b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"


def _hub(monkeypatch):
    FakeUplink.made = []
    monkeypatch.setattr(relay_uplink, "RelayUplink", FakeUplink)
    hub = wt.RelayHub("w1")

    async def local():
        return 1

    monkeypatch.setattr(hub, "_local", local)
    return hub


def test_a_changed_verify_tls_closes_the_old_uplink_and_makes_a_new_one(monkeypatch):
    async def scenario():
        hub = _hub(monkeypatch)
        relay = {"url": "wss://r/", "token": "t", "backend": "b"}
        old = await hub.uplink(dict(relay, verify_tls=True))
        new = await hub.uplink(dict(relay, verify_tls=False))
        assert old is not new and old.stopped and not new.stopped
        assert old.verify_tls is True and new.verify_tls is False
        assert len(hub._uplinks) == 1 and len(hub._tasks) == 1
        assert [u.verify_tls for u in FakeUplink.made] == [True, False]
        await hub.close()
    asyncio.run(scenario())


def test_a_settings_change_reaches_the_next_call_and_keeps_the_connection(tmp_path, monkeypatch):
    """config.json change -> reload -> the next call uses the new verify_tls.
    The connection object (and what it holds) is kept, and the old uplink is stopped."""
    FakeUplink.made = []
    monkeypatch.setattr(relay_uplink, "RelayUplink", FakeUplink)

    async def local(self):
        return 1

    monkeypatch.setattr(wt.RelayHub, "_local", local)
    file = tmp_path / "config.json"
    relay = {"url": "wss://r/", "token": "t", "backend": "b"}
    wc.save(wc.normalize({"daemons": {"rel": {"relay": dict(relay)}}}), file)
    reading = wp.Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=900, cpus=8)
    proc = wproc.WorkerProcess("w1", config_file=file, status_file=tmp_path / "status.json",
                               measure=lambda: reading)
    proc.reload(force=True)

    async def scenario():
        conn = proc.conns["rel"]
        conn.status = "connected"
        await conn.transport.call("/pool/ping", {})
        assert [u.verify_tls for u in FakeUplink.made] == [True]

        wc.save(wc.normalize({"daemons": {"rel": {"relay": dict(relay, verify_tls=False)}}}), file)
        assert proc.reload(force=True) is True
        await asyncio.sleep(0)  # let the closing of the old transport run

        assert proc.conns["rel"] is conn and conn.status == "connected"
        assert wc.effective_verify_tls(conn.entry) is False
        await conn.transport.call("/pool/ping", {})
        assert [u.verify_tls for u in FakeUplink.made] == [True, False]
        assert FakeUplink.made[0].stopped and not FakeUplink.made[1].stopped
        await conn.transport._hub.close()
    asyncio.run(scenario())


def test_the_same_setting_reuses_the_uplink(monkeypatch):
    async def scenario():
        hub = _hub(monkeypatch)
        relay = {"url": "wss://r/", "token": "t", "backend": "b", "verify_tls": True}
        first = await hub.uplink(relay)
        assert await hub.uplink(relay) is first and len(FakeUplink.made) == 1
        await hub.close()
    asyncio.run(scenario())


def test_an_unreachable_relay_names_the_certificate_failure(monkeypatch):
    class Refused(FakeUplink):
        async def run(self):
            self.last_error = relay_uplink.describe_failure(
                ssl.SSLCertVerificationError("certificate verify failed: self-signed"))

    monkeypatch.setattr(relay_uplink, "RelayUplink", Refused)
    monkeypatch.setattr(wt.RelayHub, "CONNECT_WAIT", 0.3)

    async def scenario():
        hub = wt.RelayHub("w1")

        async def local():
            return 1

        monkeypatch.setattr(hub, "_local", local)
        with pytest.raises(wt.Unreachable) as info:
            await hub.uplink({"url": "wss://r/", "token": "t", "backend": "b"})
        assert "TLS certificate verification failed" in str(info.value)
        assert "--no-verify-tls" in str(info.value)
        await hub.close()
    asyncio.run(scenario())


def test_describe_failure_keeps_other_errors_as_they_are():
    assert relay_uplink.describe_failure(OSError("connection refused")) == "connection refused"


def test_a_lan_https_transport_skips_verification_only_when_asked():
    async def scenario():
        verifying = wt.LanTransport("https://10.0.0.5:8765")
        skipping = wt.LanTransport("https://10.0.0.5:8765", verify_tls=False)
        try:
            assert (await verifying._client()).connector._ssl is True
            assert (await skipping._client()).connector._ssl is False
        finally:
            await verifying.close()
            await skipping.close()
    asyncio.run(scenario())
