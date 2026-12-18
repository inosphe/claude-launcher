"""Worker settings file and the remote change rules."""

import json

import pytest

from claude_launcher import worker_config as wc


def with_daemon(cfg, name="d1", remote_edit=True):
    cfg["daemons"][name] = {"remote_edit": remote_edit}
    return cfg


def test_defaults_work_straight_after_install():
    cfg = wc.load()
    assert cfg["mode"] == "workstation" and cfg["min_free_cpu_pct"] == 70
    assert cfg["cpu_count"] >= 1 and cfg["last_change"] is None
    assert wc.path().parent.name == "worker"


def test_save_and_reload_round_trip(home):
    cfg = wc.load()
    new, errors = wc.apply_local_change(cfg, {"mode": "dedicated", "budget": {"total": 3}},
                                        now="2026-01-01T00:00:00Z")
    assert errors == []
    wc.save(new)
    again = wc.load()
    assert again["mode"] == "dedicated" and again["budget"]["total"] == 3
    assert again["last_change"] == {"by": "local", "at": "2026-01-01T00:00:00Z"}
    assert str(wc.path()).startswith(str(home))


def test_a_corrupt_file_is_reported_not_replaced():
    wc.path().parent.mkdir(parents=True)
    wc.path().write_text("{nope", encoding="utf-8")
    with pytest.raises(wc.ConfigError):
        wc.load()
    assert wc.path().read_text(encoding="utf-8") == "{nope"


def test_an_invalid_value_in_the_file_is_rejected():
    wc.path().parent.mkdir(parents=True)
    wc.path().write_text(json.dumps({"min_free_cpu_pct": 500}), encoding="utf-8")
    with pytest.raises(wc.ConfigError, match="min_free_cpu_pct"):
        wc.load()


@pytest.mark.parametrize("name,value", [
    ("mode", "turbo"), ("mode", None),
    ("min_idle_seconds", -1), ("min_idle_seconds", "5"), ("min_idle_seconds", True),
    ("min_free_memory_mb", -0.1),
    ("min_free_disk_mb", -1), ("min_free_disk_mb", "15360"), ("slot_idle_days", -0.5),
    ("slot_idle_days", True),
    ("min_free_cpu_pct", 100.1), ("min_free_cpu_pct", -1), ("min_free_cpu_pct", float("nan")),
    ("cpu_count", 0), ("cpu_count", 2.5),
    ("cpu_multiplier", 0), ("cpu_multiplier", 17),
    ("budget", {"total": 0}), ("budget", {"bogus": 1}), ("budget", 3),
])
def test_out_of_range_values_are_refused(name, value):
    with pytest.raises(ValueError):
        wc.validate_field(name, value)


@pytest.mark.parametrize("name,value", [
    ("mode", "disabled"), ("min_idle_seconds", 0), ("min_free_cpu_pct", 100),
    ("min_free_disk_mb", 0), ("min_free_disk_mb", 15360), ("slot_idle_days", 0),
    ("slot_idle_days", 7),
    ("min_free_cpu_pct", 0), ("cpu_count", None), ("cpu_multiplier", 16),
    ("budget", {"total": None, "sweep_width": 2}),
])
def test_range_edges_are_accepted(name, value):
    assert wc.validate_field(name, value) == value


def test_remote_change_applies_and_records_the_daemon():
    cfg = with_daemon(wc.defaults())
    new, errors = wc.apply_remote_change(
        cfg, {"daemon": "d1", "set": {"mode": "dedicated", "cpu_count": 4}},
        now="2026-02-02T02:02:02Z")
    assert errors == []
    assert new["mode"] == "dedicated" and new["cpu_count"] == 4
    assert new["last_change"] == {"by": "d1", "at": "2026-02-02T02:02:02Z"}
    assert wc.remote_view(new)["mode"] == "dedicated"
    assert "daemons" not in wc.remote_view(new)


def test_one_bad_field_rejects_the_whole_request():
    cfg = with_daemon(wc.defaults())
    new, errors = wc.apply_remote_change(
        cfg, {"daemon": "d1", "set": {"mode": "dedicated", "min_free_cpu_pct": 900}})
    assert [e["code"] for e in errors] == ["out_of_range"]
    assert errors[0]["field"] == "min_free_cpu_pct" and errors[0]["detail"]
    assert new == cfg


@pytest.mark.parametrize("field,code", [
    ("daemons", "not_remote_editable"), ("last_change", "not_remote_editable"),
    ("nonsense", "unknown_field"),
])
def test_remote_cannot_set_non_policy_fields(field, code):
    cfg = with_daemon(wc.defaults())
    new, errors = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {field: {}}})
    assert [(e["code"], e["field"]) for e in errors] == [(code, field)] and new == cfg


def test_an_unregistered_daemon_is_refused():
    cfg = wc.defaults()
    new, errors = wc.apply_remote_change(cfg, {"daemon": "ghost", "set": {"mode": "disabled"}})
    assert errors[0]["code"] == "daemon_not_registered" and new == cfg


def test_remote_edit_off_refuses_the_daemon():
    cfg = with_daemon(wc.defaults(), remote_edit=False)
    new, errors = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"mode": "disabled"}})
    assert errors[0]["code"] == "remote_edit_disabled" and new == cfg


def test_remote_edit_defaults_to_allowed_for_a_daemon_entry_without_the_key():
    cfg = wc.normalize({"daemons": {"d1": {"url": "http://x"}}})
    assert cfg["daemons"]["d1"] == {"url": "http://x", "remote_edit": True}


def test_local_switch_turns_remote_edit_off_and_keeps_other_keys():
    cfg = wc.normalize({"daemons": {"d1": {"url": "http://x"}}})
    off = wc.set_remote_edit(cfg, "d1", False)
    assert off["daemons"]["d1"] == {"url": "http://x", "remote_edit": False}
    with pytest.raises(KeyError):
        wc.set_remote_edit(cfg, "nobody", False)


@pytest.mark.parametrize("request_", [None, [], {}, {"daemon": "d1"}, {"daemon": "d1", "set": {}},
                                      {"daemon": "local", "set": {"mode": "disabled"}},
                                      {"daemon": "", "set": {"mode": "disabled"}}])
def test_malformed_requests_are_refused(request_):
    cfg = with_daemon(wc.defaults())
    errors = wc.apply_remote_change(cfg, request_)[1]
    assert errors and all(set(e) == {"code", "field", "detail"} for e in errors)


def test_last_applied_value_wins_across_writers():
    cfg = with_daemon(with_daemon(wc.defaults()), "d2")
    cfg, _ = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"mode": "dedicated"}}, now="t1")
    cfg, _ = wc.apply_remote_change(cfg, {"daemon": "d2", "set": {"mode": "disabled"}}, now="t2")
    cfg, _ = wc.apply_local_change(cfg, {"mode": "workstation"}, now="t3")
    assert cfg["mode"] == "workstation" and cfg["last_change"] == {"by": "local", "at": "t3"}


def test_a_change_that_changes_nothing_keeps_the_last_change():
    cfg = with_daemon(wc.defaults())
    cfg, _ = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"mode": "disabled"}}, now="t1")
    cfg, _ = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"mode": "disabled"}}, now="t2")
    assert cfg["last_change"]["at"] == "t1"


def test_to_policy_carries_every_field():
    cfg = wc.normalize({"mode": "dedicated", "cpu_count": 3, "budget": {"total": 2}})
    p = wc.to_policy(cfg)
    assert (p.mode, p.cpu_count, p.budget.total) == ("dedicated", 3, 2)


# ---- concurrent writers, secrets, workspaces (claunch-i5bqz.2) ------------- #

def test_update_keeps_a_field_another_writer_saved_in_between(tmp_path):
    f = tmp_path / "config.json"
    wc.save(wc.defaults(), f)
    stale = wc.load(f)  # a caller read the file earlier...
    # ...another process writes a daemon token meanwhile...
    cfg = wc.load(f)
    cfg["daemons"]["d1"] = {"url": "http://h:1", "token": "t1", "remote_edit": True}
    wc.save(cfg, f)
    # ...and the first caller changes the mode through update, not save(stale).
    assert stale["daemons"] == {}
    wc.update(lambda c: {**c, "mode": "dedicated"}, f)
    after = wc.load(f)
    assert after["mode"] == "dedicated" and after["daemons"]["d1"]["token"] == "t1"


def test_update_returning_none_writes_nothing(tmp_path):
    f = tmp_path / "config.json"
    assert wc.update(lambda c: None, f) == wc.defaults()
    assert not f.exists()


_WRITER = """
import sys
from claude_launcher import worker_config as wc
f, who, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
from pathlib import Path
for i in range(n):
    def change(cfg, i=i):
        cfg["daemons"].setdefault(who, {"url": "http://h:1"})["count"] = i + 1
        return cfg
    wc.update(change, Path(f))
"""


def test_two_processes_writing_at_once_lose_nothing(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    f = tmp_path / "config.json"
    env = dict(os.environ)
    src = str(Path(wc.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join([src] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    procs = [subprocess.Popen([sys.executable, "-c", _WRITER, str(f), who, "40"], env=env)
             for who in ("a", "b", "c")]
    assert [p.wait(60) for p in procs] == [0, 0, 0]
    daemons = wc.load(f)["daemons"]
    assert {k: v["count"] for k, v in daemons.items()} == {"a": 40, "b": 40, "c": 40}


def test_a_held_lock_times_out_as_a_config_error(tmp_path):
    f = tmp_path / "config.json"
    with wc.locked(f):
        import threading

        errors = []

        def other():
            try:
                with wc.locked(f, timeout=0.3):
                    pass
            except wc.ConfigError as exc:
                errors.append(exc)

        t = threading.Thread(target=other)
        t.start()
        t.join(10)
    assert errors


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX file modes")
def test_the_file_holding_tokens_is_private(tmp_path):
    f = tmp_path / "config.json"
    wc.save(wc.defaults(), f)
    assert f.stat().st_mode & 0o777 == 0o600


def test_public_hides_secrets():
    cfg = wc.defaults()
    cfg["daemons"]["d1"] = {"url": "http://h:1", "token": "TOKEN-1", "enroll_secret": "SECRET-2"}
    cfg["daemons"]["d2"] = {"relay": {"url": "wss://r/", "token": "RELAY-3", "backend": "b"}}
    out = json.dumps(wc.public(cfg))
    assert "TOKEN-1" not in out and "SECRET-2" not in out and "RELAY-3" not in out
    assert wc.public(cfg)["daemons"]["d1"]["token"] == "set"
    assert cfg["daemons"]["d1"]["token"] == "TOKEN-1"  # the input is untouched


def test_workspaces_and_name_are_validated(tmp_path):
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"name": "box-1", "workspaces": {
        "claunch": {"path": "/src/claunch", "setup": ["uv", "sync"], "remote": "up", "junk": 1}}}))
    cfg = wc.load(f)
    assert cfg["name"] == "box-1"
    assert cfg["workspaces"]["claunch"] == {"path": "/src/claunch", "setup": ["uv", "sync"], "remote": "up"}
    for bad in ({"name": "has space"}, {"workspaces": {"w": {}}},
                {"workspaces": {"w": {"path": "/x", "setup": []}}},
                {"workspaces": {"w": {"path": "/x", "python": 3}}}):
        f.write_text(json.dumps(bad))
        with pytest.raises(wc.ConfigError):
            wc.load(f)


def test_worker_name_falls_back_to_a_protocol_safe_host_name(monkeypatch):
    monkeypatch.setattr(wc.socket, "gethostname", lambda: "my host!")
    assert wc.worker_name(wc.defaults()) == "my-host-"
    assert wc.worker_name({**wc.defaults(), "name": "n1"}) == "n1"


# ------------------------------------------------ uv system certificates (claunch-i5bqz.21)


def test_an_old_settings_file_without_the_field_loads_with_it_off():
    wc.path().parent.mkdir(parents=True)
    wc.path().write_text(json.dumps({"mode": "dedicated"}), encoding="utf-8")
    cfg = wc.load()
    assert cfg["mode"] == "dedicated" and cfg["uv_system_certs"] is False


@pytest.mark.parametrize("value", [1, 0, "true", "yes", None, 1.0])
def test_uv_system_certs_takes_true_or_false_only(value):
    # The one rule every entrance goes through: the file, a local edit
    # (CLI, settings page) and a remote request.
    with pytest.raises(ValueError, match="uv_system_certs"):
        wc.validate_field("uv_system_certs", value)
    cfg = with_daemon(wc.defaults())
    _, errors = wc.apply_local_change(cfg, {"uv_system_certs": value})
    assert [(e["code"], e["field"]) for e in errors] == [("out_of_range", "uv_system_certs")]
    new, errors = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"uv_system_certs": value}})
    assert [(e["code"], e["field"]) for e in errors] == [("out_of_range", "uv_system_certs")]
    assert new == cfg
    wc.path().parent.mkdir(parents=True, exist_ok=True)
    wc.path().write_text(json.dumps({"uv_system_certs": value}), encoding="utf-8")
    with pytest.raises(wc.ConfigError, match="uv_system_certs"):
        wc.load()


def test_uv_system_certs_remote_round_trip_and_the_daemon_switch():
    cfg = with_daemon(wc.defaults())
    new, errors = wc.apply_remote_change(
        cfg, {"daemon": "d1", "set": {"uv_system_certs": True}}, now="2026-03-03T03:03:03Z")
    assert errors == [] and new["uv_system_certs"] is True
    assert new["last_change"] == {"by": "d1", "at": "2026-03-03T03:03:03Z"}
    assert wc.remote_view(new)["uv_system_certs"] is True
    wc.save(new)
    assert wc.load()["uv_system_certs"] is True
    off = with_daemon(wc.defaults(), remote_edit=False)
    same, errors = wc.apply_remote_change(off, {"daemon": "d1", "set": {"uv_system_certs": True}})
    assert errors[0]["code"] == "remote_edit_disabled" and same == off


# ------------------------------------------- allow_commands (claunch-i5bqz.32, .38)


def test_allow_commands_defaults_to_true_and_an_old_file_loads_without_it():
    assert wc.defaults()["allow_commands"] is True
    wc.path().parent.mkdir(parents=True, exist_ok=True)
    wc.path().write_text(json.dumps({"mode": "dedicated"}), encoding="utf-8")
    assert wc.load()["allow_commands"] is True


@pytest.mark.parametrize("old", [[], ["gds6"], ["a", "b"], "gds6", None])
def test_an_old_command_workspaces_value_is_ignored_and_not_written_again(old):
    """The old list (an empty one was the default, so it says nothing the
    person chose) never turns the new switch off, and is gone after a save."""
    wc.path().parent.mkdir(parents=True, exist_ok=True)
    wc.path().write_text(json.dumps({"mode": "dedicated", "command_workspaces": old}),
                         encoding="utf-8")
    cfg = wc.load()
    assert cfg["allow_commands"] is True and "command_workspaces" not in cfg
    wc.save(cfg)
    assert "command_workspaces" not in json.loads(wc.path().read_text(encoding="utf-8"))


@pytest.mark.parametrize("value", [True, False])
def test_allow_commands_takes_a_bool(value):
    assert wc.validate_field("allow_commands", value) is value


@pytest.mark.parametrize("value", [None, 1, 0, "true", ["gds6"], {}])
def test_allow_commands_refuses_what_is_not_a_bool(value):
    with pytest.raises(ValueError, match="allow_commands"):
        wc.validate_field("allow_commands", value)


def test_allow_commands_remote_round_trip_and_the_daemon_switch():
    """The setting can be changed remotely (user decision allow-edit-path),
    and only while the worker lets that daemon edit (remote_edit)."""
    cfg = with_daemon(wc.defaults())
    new, errors = wc.apply_remote_change(
        cfg, {"daemon": "d1", "set": {"allow_commands": False}}, now="2026-12-07T00:00:00Z")
    assert errors == [] and new["allow_commands"] is False
    assert new["last_change"] == {"by": "d1", "at": "2026-12-07T00:00:00Z"}
    assert wc.remote_view(new)["allow_commands"] is False
    wc.save(new)
    assert wc.load()["allow_commands"] is False
    off = with_daemon(wc.defaults(), remote_edit=False)
    same, errors = wc.apply_remote_change(
        off, {"daemon": "d1", "set": {"allow_commands": False}})
    assert errors[0]["code"] == "remote_edit_disabled" and same == off
    # The old name is not a setting any more.
    _, errors = wc.apply_remote_change(cfg, {"daemon": "d1", "set": {"command_workspaces": ["gds6"]}})
    assert errors[0]["code"] == "unknown_field"


def test_the_disk_settings_default_and_reach_the_policy_and_a_daemon():
    """claunch-f4ucp: min_free_disk_mb 15 GB and slot_idle_days 7 by default,
    both in the policy, the remote view and a daemon's change request."""
    cfg = wc.defaults()
    assert (cfg["min_free_disk_mb"], cfg["slot_idle_days"]) == (15360, 7)
    assert wc.to_policy(cfg).min_free_disk_mb == 15360
    view = wc.remote_view(cfg)
    assert (view["min_free_disk_mb"], view["slot_idle_days"]) == (15360, 7)
    new, errors = wc.apply_remote_change(
        with_daemon(cfg), {"daemon": "d1", "set": {"min_free_disk_mb": 20480, "slot_idle_days": 3}})
    assert errors == []
    assert (new["min_free_disk_mb"], new["slot_idle_days"]) == (20480, 3)
