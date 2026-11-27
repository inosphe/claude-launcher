"""The agent's two-step spawn (claunch-lrdva), from the MCP tool's side.

The rule the person's form enforces with a ``confirm()`` has to hold for an
agent too, and the tool cannot lean on a dialog: an agent that is handed a
warning and then creates anyway is indistinguishable, in the record, from one
that never looked. So ``spawn`` runs the check itself before every create and
carries three obligations these tests pin:

* an **error** is refused outright — there is nothing to acknowledge, because
  "the receiver could not be checked" is not a fact an operator can accept;
* a **warning** needs ``ignore_warnings`` to create through, and the answer
  echoes what was overridden so the record says so;
* with nothing to report, the create goes through in one call — the extra
  check costs a round trip, never a second step the caller must remember.

``validate`` exists for the caller that wants to see the grades before any of
that: it creates nothing and says what the create would say.
"""

from __future__ import annotations

import pytest

from claude_launcher import mesh_mcp


class _FakeClient:
    """Records every path the tool reaches, and answers the check route the
    way the daemon does for the grades a test is about."""

    def __init__(self, *, errors=(), warnings=()):
        self.errors = list(errors)
        self.warnings = list(warnings)
        self.calls: list = []

    def post(self, path, body=None, **kw):
        self.calls.append((path, body or {}))
        if path == "/api/sessions/check":
            return {
                "ok": not self.errors,
                "name": (body or {}).get("name") or "kid",
                "warnings": list(self.warnings),
                "errors": list(self.errors),
                "meshes": list((body or {}).get("meshes") or ()),
                "landing": {"applicable": False},
            }
        if path.endswith("/children"):
            return {"name": "kid", "session": {"name": "kid"}}
        raise AssertionError(f"unexpected path {path!r}")


@pytest.fixture(autouse=True)
def _as_agent(monkeypatch):
    monkeypatch.setattr(mesh_mcp, "_session", lambda: "boss")


def _tool(monkeypatch, client):
    monkeypatch.setattr(mesh_mcp, "_client", lambda: client)
    return mesh_mcp._spawn


def _paths(client):
    return [p for p, _ in client.calls]


# ── validate: step 1 creates nothing ──


def test_validate_answers_the_check_and_creates_nothing(monkeypatch):
    client = _FakeClient(warnings=["no session would take a landing request"])
    out = _tool(monkeypatch, client)({"task": "go", "validate": True})
    assert _paths(client) == ["/api/sessions/check"]
    assert out["step"] == "validate"
    assert out["warnings"] == ["no session would take a landing request"]
    # And says what step 2 is, because an agent reading only the lists has no
    # other place to learn the acknowledgement's name.
    assert "ignore_warnings" in out["next"]


def test_validate_names_the_fix_when_it_found_errors(monkeypatch):
    client = _FakeClient(errors=["no mesh named 'nope' on this daemon"])
    out = _tool(monkeypatch, client)({"task": "go", "validate": True})
    assert _paths(client) == ["/api/sessions/check"]
    assert "ignore_warnings" not in out["next"]


# ── step 2: the check that cannot be skipped ──


def test_a_clean_request_is_created_in_one_call(monkeypatch):
    """The ordinary case, and the reason the check is not a step the caller
    has to remember: it runs, finds nothing, and the create follows."""
    client = _FakeClient()
    out = _tool(monkeypatch, client)({"task": "go"})
    assert _paths(client) == ["/api/sessions/check", "/api/sessions/boss/children"]
    assert out["name"] == "kid"


def test_an_error_refuses_the_create_even_with_ignore_warnings(monkeypatch):
    """The whole asymmetry: ``ignore_warnings`` exempts warnings. An error is
    a request that could not be checked, and overriding it would be creating
    a session on a guess."""
    client = _FakeClient(errors=["landing receiver could not be checked"])
    with pytest.raises(mesh_mcp.MeshMcpError) as excinfo:
        _tool(monkeypatch, client)({"task": "go", "ignore_warnings": True})
    assert "cannot be overridden" in str(excinfo.value)
    assert "/api/sessions/boss/children" not in _paths(client)


def test_a_warning_without_the_acknowledgement_creates_nothing(monkeypatch):
    """Step 2 asked for early returns what step 1 would have said, rather than
    creating a session over a warning the caller never saw."""
    client = _FakeClient(warnings=["no session would take a landing request"])
    out = _tool(monkeypatch, client)({"task": "go"})
    assert "/api/sessions/boss/children" not in _paths(client)
    assert out["step"] == "validate" and out["created"] is False
    assert out["warnings"] == ["no session would take a landing request"]
    assert "ignore_warnings" in out["next"]


def test_a_warning_with_the_acknowledgement_creates_and_records_it(monkeypatch):
    client = _FakeClient(warnings=["no session would take a landing request"])
    out = _tool(monkeypatch, client)({"task": "go", "ignore_warnings": True})
    assert _paths(client)[-1] == "/api/sessions/boss/children"
    # The record says the warning was seen and overridden — that is what makes
    # the acknowledgement worth requiring.
    assert out["warnings_ignored"] == ["no session would take a landing request"]


# ── the check asks the same question the create will ──


def test_the_check_carries_the_secondary_meshes_and_the_parent(monkeypatch):
    client = _FakeClient()
    _tool(monkeypatch, client)(
        {"task": "go", "mesh": "team", "meshes": ["second"]})
    check = next(b for p, b in client.calls if p == "/api/sessions/check")
    assert check["meshes"] == ["second"]
    assert check["parent"] == "boss"


def test_a_root_ask_refuses_the_secondary_meshes_it_cannot_carry(monkeypatch):
    """``root`` + ``meshes`` used to be a silent drop: the check body popped
    the list, and an approved root built its spec from ``ROOT_SPEC_KEYS``,
    which carries no ``meshes`` — so a two-team request became a one-team
    session with nothing said. The tool refuses it now, before any POST."""
    client = _FakeClient()
    with pytest.raises(mesh_mcp.MeshMcpError) as excinfo:
        _tool(monkeypatch, client)({"task": "go", "root": True, "meshes": ["second"]})
    assert "meshes" in str(excinfo.value) and "root" in str(excinfo.value)
    assert client.calls == [], "nothing is checked or created"


def test_a_root_ask_without_meshes_is_still_checked_as_a_top_level_create(monkeypatch):
    """The refusal must not close the plain root path: a root ask with no
    secondary teams is checked with no parent and no child-only keys."""
    client = _FakeClient()
    _tool(monkeypatch, client)({"task": "go", "root": True})
    check = next(b for p, b in client.calls if p == "/api/sessions/check")
    assert "parent" not in check
    assert "meshes" not in check
    assert check["task"] == "go"


# ── 'meshes' may not repeat the main mesh (claunch-lrdva.1) ──


def test_meshes_naming_the_main_mesh_is_refused_not_dropped(monkeypatch):
    """The daemon DROPS a repeat of the main mesh (``onboard._extra_meshes``:
    a session joins a mesh once), so ``mesh='team', meshes=['team']`` would
    create the session and answer as if both had landed. That is the silent
    no-op class the ``root``+``meshes`` refusal closed one layer up, so the
    tool refuses here too: nothing is checked, nothing is created."""
    client = _FakeClient()
    with pytest.raises(mesh_mcp.MeshMcpError) as excinfo:
        _tool(monkeypatch, client)(
            {"task": "go", "mesh": "team", "meshes": ["team"]})
    assert "'team'" in str(excinfo.value) and "meshes" in str(excinfo.value)
    assert client.calls == [], "nothing is checked or created"


def test_meshes_naming_the_main_mesh_among_other_names_is_still_refused(monkeypatch):
    """The refusal is not "meshes carries only the main mesh": one repeat in a
    longer list is the same silent drop for that entry, and a caller reading
    the answer would believe all three joined."""
    client = _FakeClient()
    with pytest.raises(mesh_mcp.MeshMcpError):
        _tool(monkeypatch, client)(
            {"task": "go", "mesh": "team", "meshes": ["a", "team", "b"]})
    assert client.calls == []


def test_meshes_that_do_not_name_the_main_mesh_still_pass(monkeypatch):
    """The guard must not close the ordinary path — the row this round
    rewrote sends every team EXCEPT the main one."""
    client = _FakeClient()
    _tool(monkeypatch, client)(
        {"task": "go", "mesh": "team", "meshes": ["a", "b"]})
    create = next(b for p, b in client.calls if p.endswith("/children"))
    assert create["meshes"] == ["a", "b"]
    assert create["mesh"] == "team"


def test_meshes_without_a_main_mesh_is_left_to_the_daemon(monkeypatch):
    """With no ``mesh`` there is no main name to collide with; that request's
    refusal ("no main team to take the handle from") belongs to the daemon,
    and the tool must not pre-empt it with a comparison against ''."""
    client = _FakeClient()
    _tool(monkeypatch, client)({"task": "go", "meshes": ["a"]})
    check = next(b for p, b in client.calls if p == "/api/sessions/check")
    assert check["meshes"] == ["a"]


def test_the_two_step_switches_never_reach_the_create_body(monkeypatch):
    """``validate``/``ignore_warnings`` shape the CALL, not the child. Sent to
    the daemon they would be body keys the create ignores — the silent no-op
    ``test_mesh.py``'s forwarded-field test exists to catch, so the tool's own
    switches are declared apart from the forwarded keys and dropped."""
    client = _FakeClient()
    _tool(monkeypatch, client)({"task": "go", "ignore_warnings": True})
    create = next(b for p, b in client.calls if p.endswith("/children"))
    assert "ignore_warnings" not in create
    assert "validate" not in create



# ── worktree: the reserved words travel as typed (claunch-ouvjx) ──


@pytest.mark.parametrize("value", ["auto", "none", "s1-kid", "", "true", True])
def test_the_worktree_field_reaches_the_daemon_as_typed(monkeypatch, value):
    """The tool forwards the worktree answer unchanged -- the empty string
    too, which it used to drop, so that `spawn.check` (the one reading every
    entry point shares) refuses it with the right spelling instead of the
    child silently landing in the parent's directory."""
    client = _FakeClient()
    _tool(monkeypatch, client)({"task": "go", "worktree": value})
    sent = [b for p, b in client.calls if p.endswith("/children")]
    assert sent and sent[0]["worktree"] == value


def test_the_worktree_schema_names_the_reserved_words():
    schema = next(t for t in mesh_mcp.TOOLS if t["name"] == "spawn")
    text = schema["inputSchema"]["properties"]["worktree"]["description"]
    for word in ("'auto'", "'none'", "true/false", "Refused"):
        assert word in text, word
