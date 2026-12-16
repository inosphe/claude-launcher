"""claunch-ef0q8: ``claunch archive-session <name>`` re-judges the directory
an already archived session left behind (archive's clean, run again through
the daemon route). It refuses a record that is not archived: filing a live or
merely exited session is the web UI's verb."""

from __future__ import annotations

from claude_launcher import cli, daemon_client


def test_archive_session_re_files_an_archived_record(monkeypatch, capsys):
    posts = []
    gets = []

    class FakeClient:
        def get(self, path):
            gets.append(path)
            return {"name": "old", "archived_at": "2026-12-16T11:02:37+00:00"}

        def post(self, path, payload=None):
            posts.append((path, payload))
            return {"name": "old"}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: FakeClient())

    assert cli.main(["archive-session", "old"]) == 0
    assert gets == ["/api/sessions/old"]
    assert posts == [("/api/sessions/old/archive", None)]
    assert "archived again" in capsys.readouterr().out


def test_archive_session_refuses_a_record_that_is_not_archived(monkeypatch, capsys):
    posts = []

    class FakeClient:
        def get(self, path):
            return {"name": "live", "archived_at": None}

        def post(self, path, payload=None):
            posts.append((path, payload))
            return {}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: FakeClient())

    assert cli.main(["archive-session", "live"]) == 1
    assert posts == [], "a live or exited record is never filed by this verb"
    assert "is not archived" in capsys.readouterr().err
