"""A lock does not bring a run slot into being (claunch-q5pmp).

``claunch cflow2 -t <scope>`` in a directory with no run for that scope used
to make ``.cflow2/runs/<scope>/`` and its ``.lock`` on the way to failing, so
the *next* command in that directory read the empty slot as a damaged run
("run snapshot .../chart.json is missing"). The one path that creates a run --
``start`` -- still does.
"""

from __future__ import annotations

import pytest

from claude_launcher.cflow2 import frontend, runtime, store

DEF = """\
cflow: 2
name: lock-demo
nodes:
  only: {prompt: do it}
body: only
"""


def test_lock_refuses_a_run_less_path_and_creates_nothing(tmp_path):
    st = store.RunStore(str(tmp_path), "s1")
    with pytest.raises(store.StoreError) as exc:
        with st.lock():
            pass
    assert "no cflow2 run in" in str(exc.value)
    assert not (tmp_path / ".cflow2").exists()


def test_a_start_still_brings_its_slot_into_being(tmp_path):
    chart = frontend.compile_text(DEF)
    payload = runtime.start(chart, cwd=str(tmp_path), scope="s1")
    assert payload["status"] == "running"
    runs = tmp_path / ".cflow2" / "runs"
    assert runs.is_dir()
    assert [p.name for p in runs.iterdir() if p.is_dir()]


def test_a_second_command_in_the_same_run_less_directory_creates_no_slot(tmp_path):
    """Twice refused, twice nothing: the failure does not accumulate slots
    whose files then read as a damaged run packaging (claunch-q5pmp)."""
    for _ in range(2):
        with pytest.raises(store.StoreError):
            with store.RunStore(str(tmp_path), "s1").lock():
                pass
    assert not (tmp_path / ".cflow2").exists()
