"""``daemon/kept_table.KeptTable``: a bounded table that sheds only the
entries no read asked for since it last filled (claunch-zb4uy)."""

from __future__ import annotations

from claude_launcher.daemon.kept_table import KeptTable


def test_a_full_table_whose_entries_are_all_in_use_grows_instead_of_emptying():
    table = KeptTable(3)
    for name in "abcde":
        table.keep(name, name.upper())
    assert dict(table) == {n: n.upper() for n in "abcde"}
    assert table.bound >= 5


def test_a_full_table_sheds_what_was_not_read_since_it_last_filled():
    table = KeptTable(2)
    table.keep("a", 1)
    table.keep("b", 2)
    table.keep("c", 3)   # full: nothing is unread yet, the bound grows to 4
    assert table.get("b") == 2 and table.get("c") == 3
    table.keep("d", 4)
    table.keep("e", 5)   # full again: "a" was not read since the last fill
    assert "a" not in table
    assert set(table) == {"b", "c", "d", "e"}


def test_membership_and_item_access_do_not_count_as_a_read():
    table = KeptTable(1)
    table.keep("a", 1)
    table.keep("b", 2)   # first fill: nothing shed
    assert "a" in table and table["a"] == 1
    table.keep("c", 3)   # bound 2 reached: "a" was only looked at, so it goes
    assert "a" not in table


def test_clear_and_pop_forget_the_reads_too():
    table = KeptTable(2)
    table.keep("a", 1)
    assert table.pop("a") == 1 and table.pop("a", None) is None
    table.keep("b", 2)
    table.clear()
    assert len(table) == 0 and table.bound == 2
    assert table.get("b", "gone") == "gone"


def test_superseded_records_past_the_bound_are_not_read_off_the_disk_again(
        home, monkeypatch):
    """``rail_superseded`` emptied its table at ``MAX_ROWS`` like the exited
    rows' caches: past it, every list build read each record file again."""
    from claude_launcher.daemon import rail_superseded

    monkeypatch.setattr(rail_superseded, "MAX_ROWS", 3)
    rail_superseded.forget()
    try:
        names = [f"n{i}" for i in range(5)]
        for name in names:
            rail_superseded.mark(name, lambda record: ({"v": 1}, True))
        loads = []
        real = rail_superseded._load
        monkeypatch.setattr(rail_superseded, "_load",
                            lambda name: loads.append(name) or real(name))
        for name in names:
            rail_superseded.mark(name, lambda record: (record, False))
        assert loads == []
    finally:
        rail_superseded.forget()
