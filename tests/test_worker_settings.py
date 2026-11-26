"""The worker's localhost settings page and ``claunch worker`` commands."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from claude_launcher import worker_config as wc, worker_policy as wp, worker_settings as ws


def fake_reading(idle=900.0):
    return lambda: wp.Reading(cpu_pct=10, mem_available_mb=16000, idle_seconds=idle, cpus=8)


@pytest.fixture
def server():
    srv = ws.make_server(ws.State(measure=fake_reading()))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", srv
    srv.shutdown()
    srv.server_close()
    thread.join(5)


def call(base, path, *, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Content-Type": "application/json"} if body is not None else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(base + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_binds_to_loopback_only(server):
    _, srv = server
    assert srv.server_address[0] == "127.0.0.1"


def test_page_is_static_and_has_the_three_sections_without_external_requests(server):
    base, _ = server
    status, body = call(base, "/")
    html = body.decode()
    assert status == 200
    for heading in ("Mode", "Idle Detection", "CPU Utilization"):
        assert f"<h2>{heading}</h2>" in html
    assert "http://" not in html.replace("http://127", "") and "https://" not in html
    for asset in ("/worker-page.js", "/worker-page.css"):
        assert call(base, asset)[0] == 200
        assert b"https://" not in call(base, asset)[1]


def test_state_shows_decision_defaults_and_last_change(server):
    base, _ = server
    state = json.loads(call(base, "/api/state")[1])
    assert state["config"]["mode"] == "workstation"
    assert state["decision"]["accept"] is True
    assert state["config"]["last_change"] is None
    assert set(state["help"]) >= {"mode", "min_free_cpu_pct", "budget"}


def test_save_then_reload_shows_the_new_values_and_who_changed_them(server):
    base, _ = server
    status, _ = call(base, "/api/config", method="PUT",
                     body={"mode": "dedicated", "min_free_cpu_pct": 55, "budget": {"total": 4}})
    assert status == 200
    state = json.loads(call(base, "/api/state")[1])
    assert state["config"]["mode"] == "dedicated"
    assert state["config"]["min_free_cpu_pct"] == 55
    assert state["effective"]["budget"]["total"] == 4
    assert state["config"]["last_change"]["by"] == "local"
    assert wc.load()["min_free_cpu_pct"] == 55  # it is on disk, not only in memory


def test_invalid_input_is_rejected_and_nothing_is_saved(server):
    base, _ = server
    status, body = call(base, "/api/config", method="PUT",
                        body={"mode": "dedicated", "min_free_cpu_pct": 900})
    assert status == 422 and json.loads(body)["errors"]
    assert wc.load()["mode"] == "workstation"


def test_a_non_loopback_host_header_is_refused(server):
    base, _ = server
    assert call(base, "/api/state", headers={"Host": "evil.example:80"})[0] == 403


def test_a_cross_origin_write_is_refused(server):
    base, _ = server
    status, _ = call(base, "/api/config", method="PUT", body={"mode": "disabled"},
                     headers={"Origin": "http://evil.example"})
    assert status == 403 and wc.load()["mode"] == "workstation"


def test_a_write_needs_json(server):
    base, _ = server
    req = urllib.request.Request(base + "/api/config", data=b"mode=disabled", method="PUT",
                                 headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    assert err.value.code == 415


def test_unknown_and_nested_paths_are_404(server):
    base, _ = server
    assert call(base, "/nope")[0] == 404
    assert call(base, "/../worker_settings.py")[0] == 404


def test_state_lists_daemons_with_their_remote_edit_value(server):
    base, _ = server
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"remote_edit": False}
    wc.save(cfg)
    state = json.loads(call(base, "/api/state")[1])
    assert state["config"]["daemons"]["d1"]["remote_edit"] is False


def test_page_without_an_idle_signal_says_so(server):
    base, srv = server
    state = ws.State(measure=fake_reading(idle=None))
    assert state.view()["decision"]["input_idle_signal"] is False


def test_page_toggles_remote_edit_per_daemon(server):
    base, _ = server
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"remote_edit": False}
    wc.save(cfg)
    status, _ = call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": True})
    assert status == 200
    assert wc.load()["daemons"]["d1"]["remote_edit"] is True
    call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": False})
    assert wc.load()["daemons"]["d1"]["remote_edit"] is False


def test_remote_edit_toggle_rejects_bad_input_and_foreign_requests(server):
    base, _ = server
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"remote_edit": False}
    wc.save(cfg)
    assert call(base, "/api/daemons/nobody", method="PUT", body={"remote_edit": True})[0] == 422
    assert call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": "yes"})[0] == 422
    assert call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": True},
                headers={"Origin": "http://evil.example"})[0] == 403
    assert call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": True},
                headers={"Host": "evil.example"})[0] == 403
    assert wc.load()["daemons"]["d1"]["remote_edit"] is False
