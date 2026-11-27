"""Delivery strategies (claunch-2ybw3.1): configuration, validation, the
change history and its revert, the delivery log, the observe estimates and
the statistics read back from them.

What these hold on to first is the default: every block reads ``immediate``,
so a daemon with no configuration delivers exactly as before -- the existing
delivery tests are the other half of that claim.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import cflow_watch, store
from claude_launcher.daemon import delivery_strategy as ds
from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon import mesh_policy
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon import sessionstats
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshError, MeshManager

SRC = Path(__file__).resolve().parents[1] / "src" / "claude_launcher"


@pytest.fixture(autouse=True)
def _fresh_state():
    ds.reset_cache()
    ds.ESTIMATOR.reset()
    yield
    ds.reset_cache()
    ds.ESTIMATOR.reset()


# --------------------------------------------------------------------- #
# defaults
# --------------------------------------------------------------------- #
def test_every_default_is_immediate():
    pol = mesh_policy.default_policy()
    assert pol["delivery"]["enabled"] is True
    assert pol["delivery"]["strategies"] == {"default": {"mode": "immediate"}}
    assert store.DAEMON_DEFAULTS["notice_delivery"] == ds.default_notice_delivery()
    for types in (["say"], ["fyi"], ["ack", "fyi"], ["nudge"], ["ask"]):
        res = ds.resolve_mesh(pol, types)
        assert (res.strategy, res.applied, res.fallback) == ("immediate", "immediate", False)
    for kind in ("session_reminder", "cflow2_renudge", "unclassified:notice:x"):
        res = ds.resolve_notice(kind, ds.default_notice_delivery())
        assert (res.strategy, res.applied, res.fallback) == ("immediate", "immediate", False)


def test_the_reply_block_defaults_to_the_mesh_constant():
    """The copy in delivery_strategy is the mesh's set; they must not drift."""
    assert set(ds.REPLY_OPTIONAL_DEFAULT) == set(mesh_mod.REPLY_OPTIONAL_TYPES)
    assert ds.reply_optional(mesh_policy.default_policy()) == mesh_mod.REPLY_OPTIONAL_TYPES


def test_an_old_persisted_policy_gains_the_blocks():
    doc = {"heartbeat": {"enabled": True}}
    pol = mesh_policy.load_policy(doc)
    assert pol["heartbeat"]["enabled"] is True
    assert pol["delivery"] == ds.default_mesh_delivery()
    assert pol["reply"] == ds.default_reply()


# --------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------- #
@pytest.mark.parametrize("mtype", ["ask", "decide"])
@pytest.mark.parametrize("mode", ["window", "attach", "receipt", "observe"])
def test_a_question_or_decision_may_only_be_immediate(mtype, mode):
    entry = {"mode": mode}
    if mode == "observe":
        entry["as"] = "window"
    with pytest.raises(mesh_policy.PolicyError, match="immediately only"):
        mesh_policy.merge_policy(mesh_policy.default_policy(),
                                 {"delivery": {"strategies": {mtype: entry}}})
    with pytest.raises(mesh_policy.PolicyError, match="immediately only"):
        mesh_policy.merge_policy(mesh_policy.default_policy(),
                                 {"delivery": {"by_role": {"leader": {mtype: entry}}}})


def test_a_parent_gate_notice_may_only_be_immediate():
    with pytest.raises(ds.StrategyError, match="immediately only"):
        ds.normalize_notice_delivery({"kinds": {"parent_gate": {"mode": "attach"}}})
    with pytest.raises(ds.StrategyError, match="immediately only"):
        ds.normalize_notice_delivery({"kinds": {"parent_gate": {
            "mode": "immediate", "backoff": {"base": 60}}}})


def test_ask_cannot_be_made_reply_optional():
    with pytest.raises(mesh_policy.PolicyError, match="ask"):
        mesh_policy.merge_policy(mesh_policy.default_policy(),
                                 {"reply": {"optional": ["fyi", "ask"]}})


@pytest.mark.parametrize("bad", [
    {"strategies": {"say": {"mode": "later"}}},
    {"strategies": {"say": {"mode": "observe"}}},              # no "as"
    {"strategies": {"say": {"mode": "observe", "as": "observe"}}},
    {"strategies": {"say": {"mode": "immediate", "window_secs": 60}}},
    {"strategies": {"say": {"mode": "window", "max_delay": 60}}},
    {"strategies": {"say": {"mode": "window", "colour": 1}}},
    {"strategies": {"say": {"mode": "immediate", "backoff": {"base": 600, "max": 60}}}},
    {"strategies": {"say": {"mode": "window", "window_secs": 0}}},
    {"surprise": True},
])
def test_a_malformed_delivery_block_is_refused(bad):
    with pytest.raises(mesh_policy.PolicyError):
        mesh_policy.merge_policy(mesh_policy.default_policy(), {"delivery": bad})


def test_an_unknown_notice_kind_is_refused():
    with pytest.raises(ds.StrategyError, match="unknown kind"):
        ds.normalize_notice_delivery({"kinds": {"sesion_reminder": {"mode": "immediate"}}})


@pytest.mark.parametrize("entry,where", [
    ({"mode": "window", "window_secs": 3600}, "window_secs"),
    ({"mode": "attach", "max_delay": 4000}, "max_delay"),
    ({"mode": "immediate", "backoff": {"base": 600, "factor": 2, "max": 3600}}, "backoff.max"),
    # observe checks the estimated strategy's arguments by the same rules
    ({"mode": "observe", "as": "attach", "max_delay": 3600}, "max_delay"),
    ({"mode": "observe", "as": "window", "window_secs": 7200}, "window_secs"),
])
def test_a_delay_at_the_cache_lifetime_draws_a_warning(entry, where):
    warnings: list = []
    ds.normalize_entry(entry, "x", warnings=warnings)
    assert any(where in w and "cache" in w for w in warnings), warnings


def test_a_strategy_not_applied_yet_warns_and_records_fallback():
    warnings: list = []
    ds.normalize_entry({"mode": "window", "window_secs": 60}, "x", warnings=warnings)
    assert any("not applied yet" in w for w in warnings)
    pol = mesh_policy.merge_policy(
        mesh_policy.default_policy(),
        {"delivery": {"strategies": {"fyi": {"mode": "attach"}}}})
    assert any("attach is not applied yet" in w for w in ds.mesh_warnings(pol))
    res = ds.resolve_mesh(pol, ["fyi"])
    assert (res.strategy, res.applied, res.fallback) == ("attach", "immediate", True)
    # observe is applied: no fallback, no warning
    pol = mesh_policy.merge_policy(
        mesh_policy.default_policy(),
        {"delivery": {"strategies": {"fyi": {"mode": "observe", "as": "attach"}}}})
    assert not any("not applied" in w for w in ds.mesh_warnings(pol))
    assert ds.resolve_mesh(pol, ["fyi"]).fallback is False


def test_the_session_reminder_backoff_is_applied_and_no_other_kind_s_is():
    """claunch-2ybw3.2: the reminder service spaces its own repeats, so an
    immediate session_reminder entry with a backoff neither warns nor records
    a fallback; the same entry on another kind still does both."""
    entry = {"mode": "immediate", "backoff": {"factor": 2, "max": 3000}}
    warnings: list = []
    block = ds.normalize_notice_delivery({"kinds": {"session_reminder": entry}}, warnings)
    assert warnings == []
    res = ds.resolve_notice("session_reminder", block)
    assert (res.strategy, res.applied, res.fallback) == ("immediate", "immediate", False)
    warnings = []
    block = ds.normalize_notice_delivery({"kinds": {"cflow_watch": entry}}, warnings)
    assert any("backoff is not applied yet" in w for w in warnings)
    assert ds.resolve_notice("cflow_watch", block).fallback is True
    # The cflow2 re-nudge spaces its own repeats too (claunch-2ybw3.7).
    warnings = []
    block = ds.normalize_notice_delivery({"kinds": {"cflow2_renudge": entry}}, warnings)
    assert warnings == []
    assert ds.resolve_notice("cflow2_renudge", block).fallback is False
    # Applied only on top of immediate: a window entry is still a fallback.
    warnings = []
    block = ds.normalize_notice_delivery({"kinds": {"session_reminder": {
        "mode": "window", "window_secs": 60, "backoff": {"factor": 2}}}}, warnings)
    assert any("window is not applied yet" in w for w in warnings)
    assert ds.resolve_notice("session_reminder", block).fallback is True


def test_a_default_backoff_warns_only_for_the_kinds_it_does_not_reach():
    """claunch-2ybw3.2.2 (a): a backoff under ``kinds.default`` is carried
    out for session_reminder when that kind has no entry of its own, so the
    warning names it as the one kind the backoff applies to instead of
    saying the backoff is not applied at all."""
    entry = {"mode": "immediate", "backoff": {"factor": 2, "max": 3000}}
    warnings: list = []
    block = ds.normalize_notice_delivery({"kinds": {"default": entry}}, warnings)
    assert not any("backoff is not applied yet" in w for w in warnings), warnings
    assert any("backoff is applied only to cflow2_renudge, session_reminder" in w
               for w in warnings), warnings
    assert ds.resolve_notice("session_reminder", block).fallback is False
    assert ds.resolve_notice("cflow2_renudge", block).fallback is False
    assert ds.resolve_notice("cflow_watch", block).fallback is True
    # Their own entries take them out of the default's reach: the default
    # backoff then reaches no applied kind, as before.
    warnings = []
    ds.normalize_notice_delivery(
        {"kinds": {"default": entry, "session_reminder": {"mode": "immediate"},
                   "cflow2_renudge": {"mode": "immediate"}}},
        warnings)
    assert any("notice_delivery.kinds.default: backoff is not applied yet" in w
               for w in warnings), warnings
    # Without a backoff, a default entry warns about nothing.
    warnings = []
    ds.normalize_notice_delivery({"kinds": {"default": {"mode": "immediate"}}}, warnings)
    assert warnings == []


def test_a_mode_change_replaces_the_entry_so_one_key_undoes_it():
    pol = mesh_policy.merge_policy(
        mesh_policy.default_policy(),
        {"delivery": {"strategies": {"ack": {"mode": "attach", "max_delay": 1200}}}})
    pol = mesh_policy.merge_policy(
        pol, {"delivery": {"strategies": {"ack": {"mode": "immediate"}}}})
    assert pol["delivery"]["strategies"]["ack"] == {"mode": "immediate"}
    pol = mesh_policy.merge_policy(pol, {"delivery": {"strategies": {"ack": None}}})
    assert "ack" not in pol["delivery"]["strategies"]


# --------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------- #
def _policy(**delivery):
    return mesh_policy.merge_policy(mesh_policy.default_policy(), {"delivery": delivery})


def test_a_block_takes_its_most_immediate_message_and_a_forced_type_wins():
    pol = _policy(strategies={"fyi": {"mode": "attach"}, "say": {"mode": "window"}})
    assert ds.resolve_mesh(pol, ["fyi"]).strategy == "attach"
    assert ds.resolve_mesh(pol, ["fyi", "say"]).strategy == "window"
    assert ds.resolve_mesh(pol, ["fyi", "nudge"]).strategy == "immediate"   # default
    res = ds.resolve_mesh(pol, ["fyi", "ask"])
    assert (res.strategy, res.forced) == ("immediate", True)


def test_the_switch_and_the_role_override():
    pol = _policy(strategies={"say": {"mode": "window"}},
                  by_role={"leader": {"say": {"mode": "observe", "as": "window",
                                              "window_secs": 120}}})
    assert ds.resolve_mesh(pol, ["say"], "worker").strategy == "window"
    res = ds.resolve_mesh(pol, ["say"], "leader")
    assert res.strategy == "observe" and res.observe[0][1]["window_secs"] == 120
    off = mesh_policy.merge_policy(pol, {"delivery": {"enabled": False}})
    assert ds.resolve_mesh(off, ["say"], "leader").strategy == "immediate"


def test_the_notice_switch():
    cfg = ds.normalize_notice_delivery({"enabled": False,
                                        "kinds": {"cflow2_renudge": {"mode": "attach"}}})
    assert ds.resolve_notice("cflow2_renudge", cfg).strategy == "immediate"
    cfg["enabled"] = True
    assert ds.resolve_notice("cflow2_renudge", cfg).strategy == "attach"


def test_the_notice_config_is_read_live_from_the_config_file():
    assert ds.notice_config()["kinds"] == {"default": {"mode": "immediate"}}
    store.set_daemon_field("notice_delivery", {
        "kinds": {"session_resume": {"mode": "observe", "as": "attach"}}})
    ds.reset_cache()     # the TTL; a real daemon waits CONFIG_TTL seconds
    assert ds.resolve_notice("session_resume").strategy == "observe"
    store.set_daemon_field("notice_delivery", {"kinds": {"parent_gate": {"mode": "window"}}})
    ds.reset_cache()
    # an invalid block is ignored, never a failed delivery
    assert ds.notice_config() == ds.default_notice_delivery()


# --------------------------------------------------------------------- #
# the notice kind table
# --------------------------------------------------------------------- #
def test_each_table_header_is_still_written_by_its_sender():
    """A reworded header would leave its notices ``unclassified`` and its
    configured strategy unread, silently -- so the table is held against the
    sender's source.

    Every case runs in one loop and every failing case is reported
    (claunch-ucp1l: the cases take the same branch and differ only in input)."""
    cases = list(ds.NOTICE_KINDS)
    assert cases, "no cases collected -- did the source move?"
    failures = []
    for prefix, kind, module in cases:
        try:
            _check_each_table_header_is_still_written_by_its_sender(prefix, kind, module)
        except AssertionError as exc:
            failures.append(f"{prefix!r}: {exc}")
    assert not failures, "\n\n".join(failures)


def _check_each_table_header_is_still_written_by_its_sender(prefix, kind, module):
    text = (SRC / module).read_text(encoding="utf-8")
    assert prefix in text, f"{module} no longer writes {prefix!r} ({kind})"


def test_kinds_are_read_from_the_senders_output():
    block = cflow_watch.compose_block("s1", ["run x moved"])
    assert ds.notice_kind(block) == "cflow_watch"
    body = mesh_policy.format_nudge("team", "heartbeat", "w1", "hello")
    assert ds.notice_kind(body) == "mesh_policy_nudge"
    # the longest prefix wins
    assert ds.notice_kind("---\n# claunch cflow2: restart result -- x") == "cflow2_restart_result"
    assert ds.notice_kind("---\n# claunch cflow2: restart -- x") == "cflow2_restart"


def test_an_unknown_header_is_counted_unclassified():
    assert ds.notice_kind("---\n# claunch brand new: thing -- machine", "notice") == \
        "unclassified:notice:# claunch brand new: thing"
    res = ds.resolve_current(lambda: "x", "cflow")
    assert res.kind == "unclassified:cflow:factory"


# --------------------------------------------------------------------- #
# the log and the observe estimates
# --------------------------------------------------------------------- #
def test_record_writes_one_line_per_delivery(home):
    res = ds.resolve_notice("session_reminder", ds.default_notice_delivery())
    row = ds.record("s1", res, text="hello", started=100.0, now=103.5, wake="notice")
    assert row["strategy"] == "immediate" and row["delay"] == 3.5
    rows = ds.read_log(0.0)
    assert [r["id"] for r in rows] == [row["id"]]
    assert rows[0]["kind"] == "session_reminder" and rows[0]["observe"] is None


def test_window_estimate_batches_inside_the_window(home):
    pol = _policy(strategies={"fyi": {"mode": "observe", "as": "window", "window_secs": 60}})
    with ds.delivery_context(source="mesh", policy=pol, types=["fyi"]):
        res = ds.resolve_current("x")
        a = ds.record("s1", res, text="x", started=0, now=1000.0)
        b = ds.record("s1", res, text="x", started=0, now=1030.0)
        c = ds.record("s1", res, text="x", started=0, now=1070.0)
    assert [r["observe"][0]["turn"] for r in (a, b, c)] == [1, 0, 1]
    assert b["observe"][0]["delay"] == 30.0
    assert a["applied"] == "immediate"


def test_attach_estimate_settles_on_the_next_turn_or_hits_its_cap(home):
    cfg = ds.normalize_notice_delivery({"kinds": {"cflow2_renudge": {
        "mode": "observe", "as": "attach", "max_delay": 100}}})
    attach = ds.resolve_notice("cflow2_renudge", cfg)
    plain = ds.resolve_notice("session_reminder", cfg)
    first = ds.record("s1", attach, text="x", started=0, now=1000.0)
    ds.record("s1", plain, text="y", started=0, now=1040.0)       # carries it
    late = ds.record("s1", attach, text="x", started=0, now=2000.0)
    ds.record("s1", plain, text="y", started=0, now=2500.0)       # too late
    rows = ds.read_log(0.0)
    settles = {r["ref"]: r for r in rows if r["type"] == "observe-settle"}
    assert settles[first["id"]]["turn"] == 0 and settles[first["id"]]["delay"] == 40.0
    assert settles[late["id"]]["cap_hit"] is True and settles[late["id"]]["turn"] == 1


def test_backoff_estimate_suppresses_repeats_inside_the_interval(home):
    cfg = ds.normalize_notice_delivery({"kinds": {"cflow2_renudge": {
        "mode": "observe", "as": "immediate",
        "backoff": {"base": 600, "factor": 2, "max": 1200}}}})
    res = ds.resolve_notice("cflow2_renudge", cfg)
    turns = [ds.record("s1", res, text="x", started=0, now=t)["observe"][0]
             for t in (0.0, 300.0, 700.0, 1500.0, 2000.0)]
    assert [e["turn"] for e in turns] == [1, 0, 1, 0, 1]
    assert turns[3]["cap_hit"] is True     # interval reached its max


def test_a_log_write_failure_never_fails_the_delivery(home, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(ds, "_append", boom)
    res = ds.resolve_notice("timer", ds.default_notice_delivery())
    assert ds.record("s1", res, text="x", started=0) is None


# --------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------- #
def test_overview_counts_strategies_kinds_and_estimates(home):
    cfg = ds.normalize_notice_delivery({"kinds": {
        "cflow2_renudge": {"mode": "observe", "as": "window", "window_secs": 60},
        # The fallback example is a kind outside APPLIED_ATTACH_KINDS; the
        # assertion below names the cause if that kind ever joins the set.
        "session_reminder": {"mode": "attach"},
        # claunch-2ybw3.7: attach is applied to session_resume now.
        "session_resume": {"mode": "attach"}}})
    assert "session_reminder" not in ds.APPLIED_ATTACH_KINDS, \
        "pick a fallback example outside APPLIED_ATTACH_KINDS"
    assert "session_resume" in ds.APPLIED_ATTACH_KINDS
    for t in (1000.0, 1010.0, 1020.0):
        ds.record("s1", ds.resolve_notice("cflow2_renudge", cfg), text="x", started=t - 2, now=t)
    ds.record("s1", ds.resolve_notice("session_reminder", cfg), text="x", started=1100,
              now=1100.0)
    resumed = ds.resolve_notice("session_resume", cfg)
    assert (resumed.applied, resumed.fallback) == ("attach", False)
    ds.record("s1", resumed, text="x", started=1150, now=1150.0)
    ds.record("s1", ds.resolve_notice("unclassified:notice:z", cfg), text="x",
              started=1200, now=1200.0)
    turns = {"s1": [(1000.5, 5000), (1010.4, 3000), (1100.2, 1000)]}
    out = ds.overview(0.0, until=2000.0, turn_tokens=turns, now=2000.0)
    assert out["deliveries"] == 6 and out["unclassified"] == 1
    assert out["strategies"]["observe"]["deliveries"] == 3
    assert out["strategies"]["observe"]["tokens_per_turn"] == 4000
    # two attach entries: the reminder's falls back, session_resume's is applied
    assert out["strategies"]["attach"]["deliveries"] == 2
    assert out["strategies"]["attach"]["fallback"] == 1
    assert out["strategies"]["observe"]["delay_median"] == 2.0
    (obs,) = out["observed"]
    assert (obs["kind"], obs["strategy"], obs["turns"], obs["turns_saved"]) == \
        ("notice:cflow2_renudge", "window", 1, 2)
    assert obs["delay_p90"] is not None


def test_turn_tokens_follow_the_triggered_attribution():
    reader = sessionstats.StatsReader()
    reader.user_text(100.0, "[claunch delivered x]\n---\n# claunch session: reminder -- m\n")
    reader.request(101.0, 10, 100, 0, 5)
    reader.request(102.0, 10, 100, 0, 5)
    reader.user_text(200.0, "typed by a person")
    reader.request(201.0, 1, 1, 1, 1)
    assert sessionstats.turn_tokens(reader, []) == [(100.0, 230), (200.0, 4)]


# --------------------------------------------------------------------- #
# history and revert
# --------------------------------------------------------------------- #
def test_mesh_policy_changes_are_recorded_and_revert(home, tmp_path):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        mm.set_policy("team", {"heartbeat": {"enabled": True}})   # not a delivery change
        assert mm.policy_history("team") == []
        with pytest.raises(MeshError, match="no recorded"):
            mm.revert_policy("team")
        mm.set_policy("team", {"delivery": {"strategies": {"fyi": {
            "mode": "observe", "as": "attach"}}}})
        mm.set_policy("team", {"delivery": {"enabled": False}})
        hist = mm.policy_history("team")
        assert len(hist) == 2
        assert hist[-1]["before"]["delivery"]["enabled"] is True
        assert hist[-1]["after"]["delivery"]["enabled"] is False
        assert hist[-1]["at"] and hist[-1]["scope"] == "mesh:team"
        pol = mm.revert_policy("team")
        assert pol["delivery"]["enabled"] is True
        assert pol["delivery"]["strategies"]["fyi"]["mode"] == "observe"
        assert pol["heartbeat"]["enabled"] is True                # untouched
        assert len(mm.policy_history("team")) == 3                # the revert is a change
        await mgr.shutdown_all()

    asyncio.run(run())


def test_notice_delivery_cli_sets_reverts_and_warns(home, capsys):
    from claude_launcher import cli_sessions
    import argparse

    def run(**kw):
        ns = argparse.Namespace(set=None, revert=False, history=False, kinds=False)
        for k, v in kw.items():
            setattr(ns, k, v)
        return cli_sessions._cmd_daemon_notice_delivery(ns)

    assert run(set=["kinds.cflow2_renudge.mode=window",
                    "kinds.cflow2_renudge.window_secs=4000"]) == 0
    err = capsys.readouterr().err
    assert "not applied yet" in err and "cache" in err
    assert store.daemon_config()["notice_delivery"]["kinds"]["cflow2_renudge"]["mode"] == "window"
    assert run(set=["kinds.parent_gate.mode=attach"]) == 1
    assert "immediately only" in capsys.readouterr().err
    assert run(set=["enabled=false"]) == 0
    assert store.daemon_config()["notice_delivery"]["enabled"] is False
    assert run(revert=True) == 0
    assert store.daemon_config()["notice_delivery"]["enabled"] is True
    capsys.readouterr()
    assert run(history=True) == 0
    assert len(json.loads(capsys.readouterr().out)) == 3


def test_daemon_config_refuses_the_nested_block(home, capsys):
    from claude_launcher import cli_sessions
    import argparse

    ns = argparse.Namespace(key="notice_delivery", value="window")
    assert cli_sessions._cmd_daemon_config(ns) == 1
    assert "notice-delivery" in capsys.readouterr().err


def test_mesh_cli_builds_deep_patches():
    from claude_launcher.cli_mesh import _dotted_patch

    patch, err = _dotted_patch([
        "delivery.strategies.fyi.mode=observe", "delivery.strategies.fyi.as=window",
        "delivery.strategies.fyi.window_secs=120", "task_poll.bodies.worker=42",
        "heartbeat.enabled=true", "delivery.strategies.ack=null"])
    assert err is None
    assert patch == {
        "delivery": {"strategies": {"fyi": {"mode": "observe", "as": "window",
                                            "window_secs": 120.0}, "ack": None}},
        "task_poll": {"bodies": {"worker": "42"}},
        "heartbeat": {"enabled": True}}
    assert _dotted_patch(["nokey=1"])[1]


# --------------------------------------------------------------------- #
# the delivery path end to end
# --------------------------------------------------------------------- #
CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def test_a_mesh_delivery_is_recorded_with_its_types_and_estimate(home, tmp_path):
    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}))

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        try:
            mm.create("team")
            for name in ("s1", "s2"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
            await mm.join("team", "s1", handle="lead")
            await mm.join("team", "s2", handle="w1")
            mm.set_policy("team", {"backpressure": {"min_gap": 0.0},
                                   "delivery": {"strategies": {"fyi": {
                                       "mode": "observe", "as": "window"}}}})
            mesh = mm.get("team")
            lead = mgr.get("s1")
            await lead.wait_for("idle", timeout=10.0, threshold=0.5)
            lead.status = lambda threshold=None: session_mod.STATUS_IDLE
            await mm.send("team", "w1", "lead", "one", type="fyi")
            await mm._deliver_to(mesh, mesh.members["lead"])
            assert mesh.pending("lead") == []
            rows = [r for r in ds.read_log(0.0) if r.get("source") == "mesh"]
            assert len(rows) == 1
            (row,) = rows
            assert row["session"] == "s1" and row["types"] == ["fyi"]
            assert row["strategy"] == "observe" and row["applied"] == "immediate"
            assert row["observe"][0]["as"] == "window"
            assert row["delay"] >= 0
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_stats_route_answers_a_window_and_refuses_an_unknown_one(home):
    from aiohttp.test_utils import make_mocked_request
    from aiohttp import web
    from claude_launcher.daemon import api

    class _NoSessions:
        def get(self, name):
            raise KeyError(name)

    ds.record("gone", ds.resolve_notice("timer", ds.default_notice_delivery()),
              text="x", started=time.time())
    app = web.Application()
    app["manager"] = _NoSessions()

    async def run():
        ok = await api.h_stats_delivery(make_mocked_request(
            "GET", "/api/stats/delivery?window=week", app=app))
        bad = await api.h_stats_delivery(make_mocked_request(
            "GET", "/api/stats/delivery?window=year", app=app))
        return ok, bad

    ok, bad = asyncio.run(run())
    assert ok.status == 200 and bad.status == 400
    body = json.loads(ok.text)
    assert body["window"] == "week" and body["deliveries"] == 1
    assert body["kinds"]["timer"]["deliveries"] == 1
    assert body["transcripts"] == {"read": 0, "sessions": 1, "cap": api.DELIVERY_STATS_MAX_TRANSCRIPTS}
    assert body["config"]["notice_delivery"] == ds.default_notice_delivery()
