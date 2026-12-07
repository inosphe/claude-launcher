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


# ---- claunch-i5bqz.2 / .7 ---------------------------------------------------- #

def test_a_broken_settings_file_on_the_daemon_toggle_is_a_json_500(server):
    """claunch-i5bqz.7: PUT /api/daemons/<name> answered with a dropped
    connection when the file could not be read."""
    base, _ = server
    wc.path().parent.mkdir(parents=True, exist_ok=True)
    wc.path().write_text("{nope", encoding="utf-8")
    status, body = call(base, "/api/daemons/d1", method="PUT", body={"remote_edit": True})
    assert status == 500
    assert json.loads(body)["errors"]
    assert wc.path().read_text(encoding="utf-8") == "{nope"


def test_state_never_carries_daemon_secrets(server):
    base, _ = server
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"url": "http://h:1", "token": "tok-123", "enroll_secret": "sec-456"}
    wc.save(cfg)
    _, body = call(base, "/api/state")
    assert b"tok-123" not in body and b"sec-456" not in body
    assert json.loads(body)["config"]["daemons"]["d1"]["token"] == "set"


def test_state_shows_the_running_workers_decision_when_it_is_fresh():
    running = {"pid": 1, "written_at": 0, "active_workers": 2,
               "budget": {"total": 2, "sweep_width": 2, "targeted_width": 1},
               "decision": {"accept": False, "code": "budget_full", "reason": "budget full",
                            "input_idle_signal": True, "running_leases": "finish"},
               "daemons": {"d1": {"status": "approved"}}, "leases": [{"lease_id": "l-1"}]}
    view = ws.State(measure=fake_reading(), status=lambda: running).view()
    assert view["decision"]["code"] == "budget_full"
    assert view["worker"]["running"] is True and view["worker"]["active_workers"] == 2
    alone = ws.State(measure=fake_reading(), status=lambda: None).view()
    assert alone["worker"] == {"running": False}
    assert alone["decision"]["code"] != "budget_full"


def test_two_writers_through_the_page_and_the_worker_keep_both_fields(server):
    """The page's save goes through the settings lock and re-reads the file,
    so a token the worker process saved meanwhile stays."""
    base, _ = server
    cfg = wc.load()
    cfg["daemons"]["d1"] = {"url": "http://h:1", "remote_edit": True}
    wc.save(cfg)
    call(base, "/api/state")
    wc.update(lambda c: (c["daemons"]["d1"].update(token="t-9") or c))
    status, _ = call(base, "/api/config", method="PUT", body={"mode": "dedicated"})
    assert status == 200
    after = wc.load()
    assert after["mode"] == "dedicated" and after["daemons"]["d1"]["token"] == "t-9"


def test_the_page_saves_uv_system_certs_and_refuses_a_number(server):
    base, _ = server
    html = call(base, "/")[1].decode()
    assert 'id="uv_system_certs"' in html and 'data-help="uv_system_certs"' in html
    state = json.loads(call(base, "/api/state")[1])
    assert state["config"]["uv_system_certs"] is False and "uv_system_certs" in state["help"]
    assert "UV_SYSTEM_CERTS" in state["help"]["uv_system_certs"]
    status, _ = call(base, "/api/config", method="PUT", body={"uv_system_certs": True})
    assert status == 200 and wc.load()["uv_system_certs"] is True
    status, body = call(base, "/api/config", method="PUT", body={"uv_system_certs": 1})
    assert status == 422 and json.loads(body)["errors"]
    assert wc.load()["uv_system_certs"] is True


def test_the_page_saves_command_workspaces_and_refuses_a_bad_name(server):
    """claunch-i5bqz.32: the person ticks which workspaces run commands."""
    base, _ = server
    html = call(base, "/")[1].decode()
    assert 'id="command_workspaces"' in html and 'data-help="command_workspaces"' in html
    state = json.loads(call(base, "/api/state")[1])
    assert state["config"]["command_workspaces"] == []
    assert "pool.yaml" in state["help"]["command_workspaces"]
    status, _ = call(base, "/api/config", method="PUT", body={"command_workspaces": ["gds6"]})
    assert status == 200 and wc.load()["command_workspaces"] == ["gds6"]
    status, body = call(base, "/api/config", method="PUT", body={"command_workspaces": ["a b"]})
    assert status == 422 and json.loads(body)["errors"]
    assert wc.load()["command_workspaces"] == ["gds6"]
