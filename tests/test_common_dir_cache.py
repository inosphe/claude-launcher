"""``cflow.landing.common_dir_cached`` (claunch-9hb8z): the landing Router
asks the same directories many times per probe; one git spawn per directory
per TTL is the bound."""

from claude_launcher.cflow import landing


def test_one_spawn_per_directory_within_the_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(landing, "common_dir", lambda r: calls.append(r) or "/repo/.git")
    for _ in range(50):
        assert landing.common_dir_cached("C:/w/a", now=100.0) == "/repo/.git"
        assert landing.common_dir_cached("C:/w/b", now=100.0) == "/repo/.git"
    assert calls == ["C:/w/a", "C:/w/b"]


def test_a_reading_older_than_the_ttl_is_taken_again(monkeypatch):
    answers = iter(["/old/.git", "/new/.git"])
    monkeypatch.setattr(landing, "common_dir", lambda r: next(answers))
    assert landing.common_dir_cached("C:/w/a", now=0.0) == "/old/.git"
    assert landing.common_dir_cached("C:/w/a", now=landing.COMMON_DIR_TTL - 0.1) == "/old/.git"
    assert landing.common_dir_cached("C:/w/a", now=landing.COMMON_DIR_TTL + 0.1) == "/new/.git"


def test_none_is_never_kept(monkeypatch):
    # common_dir answers None on a timeout too: one slow spawn under memory
    # pressure must not drop the directory from routing for the TTL.
    answers = iter([None, "/repo/.git"])
    monkeypatch.setattr(landing, "common_dir", lambda r: next(answers))
    assert landing.common_dir_cached("C:/w/a", now=5.0) is None
    assert landing.common_dir_cached("C:/w/a", now=6.0) == "/repo/.git"


def test_the_landing_slot_reader_uses_the_cached_reading():
    import inspect

    from claude_launcher.daemon import cflow2_triggers, landing_route

    src = inspect.getsource(cflow2_triggers.landing_slots) + inspect.getsource(
        cflow2_triggers.landing_holders)
    assert "common_dir_cached(" in src
    assert "common_dir(" not in src.replace("common_dir_cached(", "")
    assert "common_dir_cached(" in inspect.getsource(landing_route.Router._elsewhere)
