"""Session reminder backoff and reduced body: ``daemon/reminder_cadence.py``.

Both rules are opt-in (claunch-2ybw3.2). Without their settings -- and that
includes the shape the delivery strategy resolver of claunch-2ybw3.1 puts in
the defaults -- the reminder repeats at its fixed interval with its full
body, exactly as before. On, a source's interval doubles per unchanged
repeat up to 3000 s, a reminder restates only the sections that changed, and
a compaction verdict (``compaction_state``) restarts both.
"""

from __future__ import annotations

import asyncio

import pytest

from claude_launcher import store
from claude_launcher.daemon import compaction_state, delivery_strategy, mesh_roles, reminder_cadence, session_reminder
from claude_launcher.daemon.harness import SessionDef

BACKOFF = {
    "notice_delivery": {
        "enabled": True,
        "kinds": {"session_reminder": {"mode": "immediate",
                                       "backoff": {"factor": 2, "max": 3000}}},
    }
}


@pytest.fixture(autouse=True)
def fresh_tracker():
    compaction_state.TRACKER.reset()
    yield
    compaction_state.TRACKER.reset()


def _set_daemon(**keys):
    store.update(lambda doc: doc.setdefault("daemon", {}).update(keys))


# --------------------------------------------------------------------------- #
# policy
# --------------------------------------------------------------------------- #
def test_everything_is_off_without_settings():
    for cfg in (
        None,
        {},
        store.daemon_config(),
        # claunch-2ybw3.1's default block: no session_reminder backoff in it.
        {"notice_delivery": {"enabled": True, "attach_max_delay": 3000,
                             "kinds": {"default": {"mode": "immediate"}}}},
        # A backoff on a disabled block, or in observe mode, does not apply.
        {"notice_delivery": dict(BACKOFF["notice_delivery"], enabled=False)},
        {"notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
            "mode": "observe", "backoff": {"factor": 2}}}}},
    ):
        pol = reminder_cadence.policy(cfg)
        assert pol["backoff"] is False and pol["reduce"] is False, cfg
        assert reminder_cadence.active(cfg) is False
        assert reminder_cadence.interval(600.0, {"backoff": 5}, cfg) == 600.0


def test_the_defaults_name_the_reduce_switch_off():
    assert store.DAEMON_DEFAULTS["session_reminder_reduce"] is False
    assert store.DAEMON_DEFAULTS["session_reminder_full_every"] == 8
    assert "notice_delivery" not in store.DAEMON_DEFAULTS or not reminder_cadence.policy(
        store.DAEMON_DEFAULTS)["backoff"]


def test_the_interval_doubles_to_the_cap_and_restarts():
    entry: dict = {}
    seen = []
    for _ in range(6):
        seen.append(reminder_cadence.interval(600.0, entry, BACKOFF))
        reminder_cadence.delivered(entry)
    assert seen == [600.0, 1200.0, 2400.0, 3000.0, 3000.0, 3000.0]
    reminder_cadence.reset(entry)
    assert reminder_cadence.interval(600.0, entry, BACKOFF) == 600.0
    # A key change: the delivery that carries it is the start of the count.
    reminder_cadence.changed(entry)
    assert reminder_cadence.interval(600.0, entry, BACKOFF) == 600.0
    reminder_cadence.delivered(entry)
    assert reminder_cadence.interval(600.0, entry, BACKOFF) == 600.0
    reminder_cadence.delivered(entry)
    assert reminder_cadence.interval(600.0, entry, BACKOFF) == 1200.0
    # A source switched off (interval 0) stays off.
    assert reminder_cadence.interval(0.0, entry, BACKOFF) == 0.0


def test_a_configured_base_replaces_the_source_interval():
    cfg = {"notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
        "backoff": {"base": 900, "factor": 2, "max": 3000}}}}}
    assert reminder_cadence.interval(600.0, {}, cfg) == 900.0
    assert reminder_cadence.interval(600.0, {"backoff": 1}, cfg) == 1800.0
    assert reminder_cadence.interval(600.0, {"backoff": 2}, cfg) == 3000.0


def test_whether_the_backoff_applies_is_the_resolver_s_answer():
    """claunch-2ybw3.2.1: the block is read through delivery_strategy's
    normalize_notice_delivery + resolve_notice, so a block the resolver
    would refuse or call a fallback backs nothing off, and a ``default``
    entry the resolver hands session_reminder does."""
    via_default = {"notice_delivery": {"enabled": True, "kinds": {"default": {
        "mode": "immediate", "backoff": {"factor": 2, "max": 3000}}}}}
    assert reminder_cadence.policy(via_default)["backoff"] is True
    assert reminder_cadence.interval(600.0, {"backoff": 1}, via_default) == 1200.0
    for cfg in (
        # window is not applied: the resolver records a fallback.
        {"notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
            "mode": "window", "window_secs": 60, "backoff": {"factor": 2}}}}},
        # does not validate (max below the default base): the default block.
        {"notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
            "backoff": {"factor": 2, "max": 300}}}}},
        {"notice_delivery": {"enabled": True, "kinds": {"no_such_kind": {
            "backoff": {"factor": 2}}}}},
        # session_reminder's own immediate entry wins over a default backoff.
        {"notice_delivery": {"enabled": True, "kinds": {
            "default": {"mode": "immediate", "backoff": {"factor": 2}},
            "session_reminder": {"mode": "immediate"}}}},
    ):
        assert reminder_cadence.policy(cfg)["backoff"] is False, cfg


def test_a_misspelt_kind_key_backs_nothing_off_on_either_side():
    """claunch-2ybw3.2.2 (b): kind keys are exact. The normalizer refuses a
    ``Session_Reminder`` key as an unknown kind, so the resolver treats the
    block as the default and the cadence backs nothing off -- the two agree.
    The exact key is read, base included."""
    for key in ("Session_Reminder", " session_reminder ", "DEFAULT"):
        cfg = {"notice_delivery": {"enabled": True, "kinds": {key: {
            "mode": "immediate", "backoff": {"factor": 2, "max": 3000}}}}}
        with pytest.raises(delivery_strategy.StrategyError):
            delivery_strategy.normalize_notice_delivery(cfg["notice_delivery"])
        assert reminder_cadence.policy(cfg)["backoff"] is False, key
    cfg = {"notice_delivery": {"enabled": True, "kinds": {"session_reminder": {
        "mode": "immediate", "backoff": {"base": 900, "factor": 2, "max": 3000}}}}}
    pol = reminder_cadence.policy(cfg)
    assert pol["backoff"] is True and pol["base"] == 900.0
    assert reminder_cadence.interval(600.0, {"backoff": 1}, cfg) == 1800.0


# --------------------------------------------------------------------------- #
# the service
# --------------------------------------------------------------------------- #
class _Session:
    def __init__(self, name: str, harness: str = "claude") -> None:
        self.exited = False
        self.sdef = SessionDef(name=name, cwd="/nowhere", harness=harness)
        self.delivered: list = []

    def status(self, threshold=None):
        return "busy"

    async def deliver(self, text: str) -> bool:
        self.delivered.append(text)
        return True

    def reminders_paused(self) -> bool:
        return False


class _Manager:
    def __init__(self, sessions: dict) -> None:
        self._sessions = sessions

    def get(self, name):
        return self._sessions[name]

    def list(self):
        return list(self._sessions.values())

    def persist(self):
        return None

    def live_children(self, name):
        return []


class _Mesh:
    name = "m"
    roleset = mesh_roles.resolve()

    def owed(self, handle):
        return 0


class _MeshMgr:
    def meshes_for_session(self, name):
        return [{"mesh": "m"}]

    def get(self, name):
        return _Mesh()

    def member_for_session(self, mesh, name):
        return type("M", (), {"handle": name, "role": "worker"})()


def _service(harness="claude"):
    sess = _Session("w1", harness)
    service = session_reminder.SessionReminderService(_Manager({"w1": sess}), _MeshMgr())
    return sess, service


def _fire_times(service, sess, until, step=60.0, start=1000.0):
    """Tick every ``step`` seconds; return the times a reminder landed."""
    fired = []
    now = start
    while now <= until:
        before = len(sess.delivered)
        asyncio.run(service.tick(now))
        if len(sess.delivered) > before:
            fired.append(now)
        now += step
    return fired


def test_default_settings_keep_the_fixed_interval_and_the_full_body(home):
    sess, service = _service()
    fired = _fire_times(service, sess, 1000.0 + 4 * 600 + 60)
    gaps = [b - a for a, b in zip(fired, fired[1:])]
    assert len(fired) == 4 and set(gaps) == {600.0}
    for block in sess.delivered:
        assert "stance text id:" in block and "## Unchanged" not in block
    # The opt-in counter is never written either.
    assert "backoff" not in service._roles["w1"]


def test_backoff_spaces_unchanged_reminders_and_a_compaction_resets_it(home):
    _set_daemon(**BACKOFF)
    sess, service = _service()
    fired = _fire_times(service, sess, 1000.0 + 600 + 1200 + 2400 + 3000 + 60)
    gaps = [b - a for a, b in zip(fired, fired[1:])]
    assert gaps == [1200.0, 2400.0, 3000.0], fired
    last = fired[-1]
    # A compaction verdict: the next reminder is due at the base interval.
    compaction_state.TRACKER.record("w1", "hook", detail="SessionStart:compact")
    fired = _fire_times(service, sess, last + 700, start=last + 60)
    assert fired == [last + 600.0]


def test_a_role_change_restarts_the_backoff(home):
    _set_daemon(**BACKOFF)
    sess, service = _service()
    cfg = store.daemon_config()
    service._cfg = cfg
    assert service.scan_roles(1000.0, cfg) == []
    entry = service._roles["w1"]
    entry["backoff"] = 3
    entry["key"] = ("stale",)
    due = service.scan_roles(1001.0, cfg)
    assert due and entry["backoff"] == -1
    asyncio.run(service._deliver_session("w1", roles=due[0][1], role_due=True, now=1001.0))
    assert entry["backoff"] == 0


def test_reduced_body_states_changes_and_goes_full_every_eighth_and_after_compaction(home):
    _set_daemon(session_reminder_reduce=True)
    sess, service = _service()
    _fire_times(service, sess, 1000.0 + 10 * 600 + 60, step=600.0)
    blocks = sess.delivered
    assert len(blocks) == 10
    # The first is full, the next eight reduced, the tenth full again.
    assert "stance text id:" in blocks[0] and "## Unchanged" not in blocks[0]
    for block in blocks[1:9]:
        assert "## Unchanged" in block and "stance text id:" not in block
        assert "not restated, unchanged since the last reminder: Role" in block
    assert "stance text id:" in blocks[9] and "## Unchanged" not in blocks[9]

    # A compaction verdict makes the next reminder full.
    asyncio.run(service.tick(1000.0 + 11 * 600))
    assert "## Unchanged" in sess.delivered[-1]
    compaction_state.TRACKER.record("w1", "hook", detail="SessionStart:clear")
    asyncio.run(service.tick(1000.0 + 12 * 600))
    assert "stance text id:" in sess.delivered[-1]
    assert "## Unchanged" not in sess.delivered[-1]
    asyncio.run(service.tick(1000.0 + 13 * 600))
    assert "## Unchanged" in sess.delivered[-1]


def test_a_session_no_signal_watches_always_hears_the_full_body(home):
    _set_daemon(session_reminder_reduce=True)
    sess, service = _service(harness="codex")
    _fire_times(service, sess, 1000.0 + 3 * 600 + 60, step=600.0)
    assert len(sess.delivered) == 3
    for block in sess.delivered:
        assert "stance text id:" in block and "## Unchanged" not in block


def test_a_changed_role_is_restated_in_a_reduced_reminder(home):
    _set_daemon(session_reminder_reduce=True)
    sess, service = _service()
    service._cfg = store.daemon_config()
    roles = session_reminder.role_entries("w1", service.manager, service.mesh)
    service._roles["w1"] = {"key": session_reminder.role_key(roles), "at": 0.0,
                            "held_at": None}
    asyncio.run(service._deliver_session("w1", roles=roles, role_due=True, now=10.0))
    asyncio.run(service._deliver_session("w1", roles=roles, role_due=True, now=20.0))
    assert "## Unchanged" in sess.delivered[-1]
    changed = [dict(roles[0], digest="0123456789ab")]
    asyncio.run(service._deliver_session("w1", roles=changed, role_due=True, now=30.0))
    assert "stance text id: 0123456789ab" in sess.delivered[-1]


def test_a_session_s_end_drops_its_body_memory_and_compaction_row(home):
    """claunch-2ybw3.2.2 (c): the exit hook drops the reduced-body memory and
    the session's compaction row, so nothing of an ended session stays in
    memory and a session that comes back hears its first reminder in full."""
    _set_daemon(session_reminder_reduce=True)
    sess, service = _service()
    _fire_times(service, sess, 1000.0 + 2 * 600 + 60, step=600.0)
    assert "## Unchanged" in sess.delivered[-1]
    assert "w1" in service._bodies
    assert compaction_state.TRACKER.state("w1")
    service.session_exited(sess)
    assert "w1" not in service._bodies
    assert compaction_state.TRACKER.state("w1") == {}
    assert compaction_state.TRACKER.snapshot() == {}
    # The session comes back: its next reminder is stated in full.
    asyncio.run(service.tick(1000.0 + 4 * 600))
    assert "stance text id:" in sess.delivered[-1]
    assert "## Unchanged" not in sess.delivered[-1]
    # A record with no name is ignored.
    service.session_exited(object())


def test_the_daemon_wires_the_reminder_exit_hook():
    """The hook is registered where the service is built (daemon/__main__)."""
    import inspect
    from claude_launcher.daemon import __main__ as daemon_main
    src = inspect.getsource(daemon_main)
    assert "manager.exit_hooks.append(reminder_clock.session_exited)" in src
