"""``timeout.seconds`` / ``wait.seconds`` read a start input (claunch-jzqu7.2).

``seconds: "$data.inputs.<name>"`` names a declared ``int`` input. The run
reads it once, when the node is entered, and keeps the value on the
instance's frame: a later change of the input does not move a deadline
already running. A value that is not a non-negative number takes the
input's default (journaled ``seconds_fallback``); with no default the node
ends ``fail`` -- it never becomes 0 seconds, which would end the wait at
once (an approval window that ends at once is an approval nobody gave).
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import check, frontend, inputs, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _chart(text: str):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(text))


class Run:
    def __init__(self, tmp_path, text, values=None):
        self.cwd = str(tmp_path)
        self.st = runtime.start(_chart(text), cwd=self.cwd, scope="t", caps={},
                                driver="drv", inputs=values or {}, now=T0)

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": "t", "now": now}

    def status(self, now=T0):
        self.st = runtime.status(**self.kw(now))
        return self.st

    def tick(self, now):
        self.st = runtime.wait_tick(now, None, cwd=self.cwd, scope="t")
        return self.st

    def tasks(self):
        return [t["label"] for t in self.st.get("tasks", [])]

    def do(self, label, outcome="ok"):
        iid = [t["instance"] for t in self.st["tasks"] if t["label"] == label][0]
        self.st = runtime.report(iid, outcome, None, **self.kw())
        return self.st

    def person(self, name, value, now=T0):
        return runtime.set_input(name, value, caller=runtime.CALLER_USER,
                                 cwd=self.cwd, scope="t", now=now)

    def events(self, name):
        return [e for e in runtime.journal(cwd=self.cwd, scope="t") if e["event"] == name]

    def state(self):
        return RunStore(self.cwd, "t").load_state()


TIMEOUT = """
inputs:
  win: {type: int, default: 300, set_by: [user]}
nodes:
  a: {prompt: A}
  b: {prompt: B}
  c: {prompt: C}
body:
  seq:
    - c
    - timeout: {do: a, seconds: "$data.inputs.win", else: b}
"""

WAIT = """
inputs:
  win: {type: int, set_by: [user]}
nodes:
  a: {prompt: A}
  c: {prompt: C}
body:
  seq:
    - c
    - wait: {seconds: "$data.inputs.win"}
    - a
"""


# -- compile -----------------------------------------------------------------


def test_literal_seconds_compile_as_before():
    chart = _chart("""
        nodes: {a: {prompt: A}}
        body:
          seq:
            - timeout: {do: a, seconds: 30}
            - wait: {seconds: 5}
    """)
    kinds = {n.type: n for n in chart.nodes.values()}
    assert kinds["timeout"].get("seconds") == 30
    assert kinds["wait"].get("seconds") == 5
    assert kinds["timeout"].get("seconds_input") is None
    assert kinds["wait"].get("seconds_input") is None


def test_input_reference_compiles_to_the_input_name():
    chart = _chart(TIMEOUT)
    node = [n for n in chart.nodes.values() if n.type == "timeout"][0]
    assert node.get("seconds") is None
    assert node.get("seconds_input") == "win"
    chart = _chart(WAIT)
    node = [n for n in chart.nodes.values() if n.type == "wait"][0]
    assert node.get("seconds_input") == "win"


@pytest.mark.parametrize("where", ["timeout", "wait"])
def test_an_undeclared_input_is_a_compile_error(where):
    body = ('timeout: {do: a, seconds: "$data.inputs.nope"}' if where == "timeout"
            else 'wait: {seconds: "$data.inputs.nope"}')
    with pytest.raises(frontend.FrontendError, match="does not declare"):
        _chart(f"""
            inputs:
              win: {{type: int, default: 3}}
            nodes: {{a: {{prompt: A}}}}
            body:
              {body}
        """)


@pytest.mark.parametrize("typ", ["string", "bool", "text", "list"])
def test_an_input_that_is_not_int_is_a_compile_error(typ):
    with pytest.raises(frontend.FrontendError, match="must be 'int'"):
        _chart(f"""
            inputs:
              win: {{type: {typ}}}
            nodes: {{a: {{prompt: A}}}}
            body:
              timeout: {{do: a, seconds: "$data.inputs.win"}}
        """)


@pytest.mark.parametrize("default", ["-5"])
def test_a_negative_declared_default_is_a_compile_error(default):
    with pytest.raises(frontend.FrontendError, match="not a non-negative number"):
        _chart(f"""
            inputs:
              win: {{type: int, default: {default}}}
            nodes: {{a: {{prompt: A}}}}
            body:
              wait: {{seconds: "$data.inputs.win"}}
        """)


@pytest.mark.parametrize("text", ["$data.x", "$data.inputs.win + 1", "$result.a.value",
                                  "$data.inputs.win.n"])
def test_only_a_single_start_input_reference_is_accepted(text):
    with pytest.raises(frontend.FrontendError, match="start input reference"):
        _chart(f"""
            inputs:
              win: {{type: int, default: 3}}
            nodes: {{a: {{prompt: A}}}}
            body:
              timeout: {{do: a, seconds: "{text}"}}
        """)


def test_fibonacci_and_backoff_need_a_number():
    with pytest.raises(frontend.FrontendError, match="fibonacci needs a number"):
        _chart("""
            inputs:
              win: {type: int, default: 3}
            body:
              wait: {probe: [x], seconds: {seconds: "$data.inputs.win", strategy: fibonacci,
                                           max: 60}}
        """)
    with pytest.raises(frontend.FrontendError, match="backoff needs a number"):
        _chart("""
            inputs:
              win: {type: int, default: 3}
            body:
              wait: {seconds: "$data.inputs.win", backoff: {same: "1", max: 60}}
        """)


def test_check_counts_the_reference_as_a_read():
    # set-by-unread: an input with set_by that nothing reads (check.py)
    chart = _chart(TIMEOUT)
    assert inputs.dependencies(chart)["win"]["nodes"]
    codes = [f.code for f in check.check(chart)]
    assert "set-by-unread" not in codes
    unread = _chart("""
        inputs:
          win: {type: int, default: 300, set_by: [user]}
        nodes: {a: {prompt: A}}
        body:
          timeout: {do: a, seconds: 30}
    """)
    assert "set-by-unread" in [f.code for f in check.check(unread)]


def test_seconds_value_ok_refuses_bool_and_negatives():
    ok = frontend.seconds_value_ok
    assert ok(0) and ok(0.5) and ok(300)
    assert not ok(True) and not ok(False)
    assert not ok(-1) and not ok(None) and not ok("") and not ok("30")
    assert not ok(float("nan")) and not ok(float("inf"))


# -- runtime -----------------------------------------------------------------


def test_timeout_reads_the_input_at_entry(tmp_path):
    r = Run(tmp_path, TIMEOUT, {"win": 40})
    r.do("c")
    assert r.tasks() == ["a"]
    r.tick(T0 + 39)
    assert r.tasks() == ["a"]
    r.tick(T0 + 41)
    assert r.tasks() == ["b"]


def test_a_change_after_entry_keeps_the_running_deadline(tmp_path):
    r = Run(tmp_path, TIMEOUT, {"win": 40})
    r.do("c")
    r.person("win", 5)
    # every call reloads the run from disk, as after a daemon restart: the
    # deadline is the one decided at entry, from the frame
    r.tick(T0 + 10)
    assert r.tasks() == ["a"]
    frames = [i.get("frame") or {} for i in r.state()["inst"].values()]
    assert [f.get("seconds_at_entry") for f in frames if "deadline" in f] == [40]
    assert [f["deadline"] for f in frames if "deadline" in f] == [T0 + 40]
    r.tick(T0 + 41)
    assert r.tasks() == ["b"]


def test_a_change_before_entry_is_what_the_node_reads(tmp_path):
    r = Run(tmp_path, TIMEOUT, {"win": 40})
    r.person("win", 5)
    r.do("c")
    r.tick(T0 + 6)
    assert r.tasks() == ["b"]


def test_wait_reads_the_input_and_status_shows_the_value(tmp_path):
    r = Run(tmp_path, WAIT, {"win": 20})
    r.do("c")
    waits = r.status()["waits"]
    assert waits[0]["seconds"] == 20
    assert waits[0]["due"] == T0 + 20
    r.person("win", 1000)
    assert r.status()["waits"][0]["seconds"] == 20
    r.tick(T0 + 21)
    assert r.tasks() == ["a"]


def test_an_explicit_zero_is_a_valid_value(tmp_path):
    r = Run(tmp_path, WAIT, {"win": 0})
    r.do("c")
    r.tick(T0)
    assert r.tasks() == ["a"]
    assert not r.events("seconds_fallback")


def test_an_empty_value_takes_the_default_and_journals_it(tmp_path):
    r = Run(tmp_path, TIMEOUT, {"win": 40})
    # a person empties the input: the default (300) is used, not 0
    r.person("win", None)
    r.do("c")
    r.tick(T0 + 100)
    assert r.tasks() == ["a"]
    r.tick(T0 + 301)
    assert r.tasks() == ["b"]
    fell = r.events("seconds_fallback")
    assert len(fell) == 1
    assert fell[0]["input"] == "win" and fell[0]["got"] is None and fell[0]["used"] == 300


def test_a_negative_value_takes_the_default(tmp_path):
    r = Run(tmp_path, TIMEOUT, {"win": -5})
    r.do("c")
    r.tick(T0 + 1)
    assert r.tasks() == ["a"]
    assert r.events("seconds_fallback")[0]["got"] == -5


def test_no_default_and_no_usable_value_fails_the_node(tmp_path):
    r = Run(tmp_path, WAIT)  # win declared without a default, not given
    r.do("c")
    st = r.status()
    assert st["status"] == "failed"
    assert not st.get("waits")
    done = r.events("done")[-1]
    assert done["outcome"] == "fail"
    assert "wait.seconds: input 'win' is None" in done["value"]["reason"]


def test_a_bool_value_is_not_a_number(tmp_path):
    r = Run(tmp_path, WAIT, {"win": 5})
    # an int input holds no bool through the start checks; the engine still
    # refuses one that reaches the run data
    store = RunStore(str(tmp_path), "t")
    state = store.load_state()
    state["data"]["inputs"]["win"] = True
    store.save_state(state)
    r.do("c")
    assert r.status()["status"] == "failed"


def test_timeout_without_a_usable_value_does_not_start_its_body(tmp_path):
    r = Run(tmp_path, """
        inputs:
          win: {type: int}
        nodes:
          a: {prompt: A}
          b: {prompt: B}
        body:
          try: {timeout: {do: a, seconds: "$data.inputs.win"}}
          catch: {fail: b}
    """)
    assert r.tasks() == ["b"]


FORCED = """
inputs:
  win: {type: int, set_by: [user]}
nodes:
  c: {prompt: C}
  a: {prompt: A, force_target: true}
  b: {prompt: B}
body:
  seq:
    - c
    - timeout: {do: a, seconds: "$data.inputs.win", else: b}
"""


def test_a_forced_move_into_the_timeout_reads_the_input_then(tmp_path):
    r = Run(tmp_path, FORCED, {"win": 30})
    r.st = runtime.force_move("a", "skip c", **r.kw(T0 + 5))
    assert r.tasks() == ["a"]
    frames = [i.get("frame") or {} for i in r.state()["inst"].values()]
    assert [f["deadline"] for f in frames if "deadline" in f] == [T0 + 35]
    r.tick(T0 + 36)
    assert r.tasks() == ["b"]


def test_a_forced_move_refuses_a_timeout_without_a_usable_value(tmp_path):
    r = Run(tmp_path, FORCED)
    with pytest.raises(runtime.FlowError, match="input 'win' is None"):
        runtime.force_move("a", "skip c", **r.kw())
    assert r.status()["tasks"][0]["label"] == "c"


# -- display -----------------------------------------------------------------


def test_the_chart_views_show_the_reference(tmp_path):
    from claude_launcher import cli_cflow2
    from claude_launcher.daemon import cflow2_web

    chart = _chart(TIMEOUT)
    node = [n for n in chart.nodes.values() if n.type == "timeout"][0]
    view = cflow2_web.node_view(node)
    assert view["seconds"] == "$data.inputs.win" and view["seconds_input"] == "win"
    lines = "\n".join(cli_cflow2._tree_lines(chart, chart.root))
    assert "timeout $data.inputs.win" in lines and "Nones" not in lines
    chart = _chart(WAIT)
    node = [n for n in chart.nodes.values() if n.type == "wait"][0]
    view = cflow2_web.node_view(node)
    assert view["describe"] == "$data.inputs.win" and view["seconds_input"] == "win"
    assert "wait $data.inputs.win" in "\n".join(cli_cflow2._tree_lines(chart, chart.root))


def test_literal_seconds_display_as_before():
    from claude_launcher.daemon import cflow2_web

    chart = _chart("""
        nodes: {a: {prompt: A}}
        body:
          seq:
            - timeout: {do: a, seconds: 30}
            - wait: {seconds: 5}
    """)
    views = {n.type: cflow2_web.node_view(n) for n in chart.nodes.values()}
    assert views["timeout"]["seconds"] == 30 and "seconds_input" not in views["timeout"]
    assert views["wait"]["describe"] == "5s"
