"""Pure parts of ``claude_launcher.worktree_clone`` (claunch-t9ska.1, ported
from ue-setup's tests/test_worktree_units.py): spec, exclude patterns, clone
method choice, link rule, post step outcomes. No PowerShell, every OS."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from claude_launcher import worktree_clone as wc
from claude_launcher.worktree_clone import links, method, spec, steps


# --- spec ------------------------------------------------------------------------


def test_spec_defaults_are_empty_and_scalars_become_lists():
    s = wc.CloneSpec.from_mapping({"exclude": ".vs", "junctions": [{"path": ".beads", "if_exists": True}]})
    assert s.exclude == [".vs"]
    # I5: no repository or engine specific default, fallback_exclude included
    assert s.fallback_exclude == [] and s.post_steps == [] and s.plain_copy == []
    assert (s.require_cow, s.allow_full_copy) == (False, False)
    assert s.linked_paths() == [".beads"]
    empty = wc.CloneSpec.from_mapping(None)
    assert empty == wc.CloneSpec() and empty.exclude == [] and empty.fallback_exclude == []


@pytest.mark.parametrize("value, want", [([], []), (None, []), (["Saved"], ["Saved"]), ("Saved", ["Saved"])])
def test_fallback_exclude_null_or_empty_means_nothing_extra(value, want):
    assert wc.CloneSpec.from_mapping({"fallback_exclude": value}).fallback_exclude == want


def test_junction_shorthand_is_a_path():
    s = wc.CloneSpec.from_mapping({"junctions": ["node_modules"], "plain_copy": [{"path": "cfg", "exclude": ["x"]}]})
    assert s.junctions == [{"path": "node_modules"}] and s.linked_paths() == ["node_modules", "cfg"]


@pytest.mark.parametrize("data, match", [
    ({"post_steps": ["shell"]}, "must be a mapping with a 'type'"),
    ({"post_steps": [{"type": "make"}]}, "unknown type 'make'"),
    ({"post_steps": [{"type": "ue5_generate_solution"}]}, "unknown type 'ue5_generate_solution'"),
    ({"post_steps": [{"type": "shell", "command": "x", "required": "yes"}]}, "required must be true or false"),
    ({"require_cow": "yes"}, "require_cow must be true or false"),
    ({"exculde": [".vs"]}, "unknown clone spec key"),
    ({"junctions": [{"target": "x"}]}, r"junctions\[0\] must be a path"),
    (["a", "b"], "must be a mapping"),
])
def test_spec_errors(data, match):
    with pytest.raises(wc.SpecError, match=match):
        wc.CloneSpec.from_mapping(data)


# --- exclude patterns --------------------------------------------------------------


def test_excludes_three_forms():
    ex = spec.Excludes(["Saved", "webcache_*", ".claude/worktrees", "Plugins/Foo/Binaries/"], fold=False)
    assert ex.skips("Saved") and ex.skips("Plugins/Foo/Saved/Logs")       # a name at any depth
    assert ex.skips("webcache_4430") and not ex.skips("mywebcache_1")     # a prefix of a name
    assert ex.skips(".claude/worktrees/x") and not ex.skips(".claude/other")  # a path from the root
    assert ex.skips("Plugins/Foo/Binaries") and not ex.skips("Binaries")
    assert not ex.skips("SavedGames")


def test_excludes_fold_case_only_when_asked():
    assert spec.Excludes(["Saved"], fold=True).skips("saved/x")
    assert not spec.Excludes(["Saved"], fold=False).skips("saved/x")


# --- clone method ------------------------------------------------------------------


def vols(table):
    return lambda p: table[Path(p).name]


def test_method_cow_on_one_refs_volume():
    c = method.choose(Path("src"), Path("dst"), windows=True,
                      volume=vols({"src": method.Volume("F:\\", "ReFS"), "dst": method.Volume("f:\\", "ReFS")}))
    assert (c.method, c.warning, c.ok, c.checkout) == ("cow", "", True, False)


@pytest.mark.parametrize("src, dst, why", [
    (method.Volume("C:\\", "NTFS"), method.Volume("C:\\", "NTFS"), "C:\\ is NTFS, not ReFS"),
    (method.Volume("F:\\", "ReFS"), method.Volume("C:\\", "NTFS"), "different volumes"),
    (method.Volume("", ""), method.Volume("", ""), "unknown file system"),
])
def test_method_git_mode_with_a_warning(src, dst, why):
    c = method.choose(Path("src"), Path("dst"), windows=True, volume=vols({"src": src, "dst": dst}))
    assert c.method == "git" and why in c.why and c.ok and c.checkout
    assert c.warning.startswith("git mode:") and why in c.warning


def test_method_full_copy_when_asked_on_windows():
    v = vols({"src": method.Volume("C:\\", "NTFS"), "dst": method.Volume("C:\\", "NTFS")})
    c = method.choose(Path("src"), Path("dst"), windows=True, allow_full_copy=True, volume=v)
    assert (c.method, c.warning, c.ok) == ("full_copy", "", True)


def test_method_off_windows_is_git_mode():
    c = method.choose(Path("src"), Path("dst"), windows=False, allow_full_copy=True,
                      volume=lambda p: pytest.fail("no volume lookup off Windows"))
    assert c.method == "git" and "not Windows" in c.warning and "full copy" in c.warning


@pytest.mark.parametrize("windows, allow_full_copy, fs, fell_to", [
    (True, False, "NTFS", "git"),
    (True, True, "NTFS", "full_copy"),     # require_cow refuses a full copy too (s1061, m-10fde81c)
    (False, False, "", "git"),
    (False, True, "", "git"),
])
def test_require_cow_refuses_every_full_copy(windows, allow_full_copy, fs, fell_to):
    """I7: under require_cow, no method that makes a full copy is chosen."""
    c = method.choose(Path("src"), Path("dst"), windows=windows, allow_full_copy=allow_full_copy,
                      require_cow=True, volume=lambda p: method.Volume("C:\\", fs))
    assert not c.ok and c.method == fell_to and c.refused.startswith("require_cow:") and c.warning == ""


def test_require_cow_keeps_cow():
    c = method.choose(Path("src"), Path("dst"), windows=True, require_cow=True, allow_full_copy=True,
                      volume=lambda p: method.Volume("F:\\", "ReFS"))
    assert c.ok and c.method == "cow"


def test_clone_under_require_cow_refusal_writes_nothing(tmp_path, monkeypatch):
    """I7 at the entry point: a refused choice returns an error and the
    destination is not created; no git and no engine run."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.txt").write_text("a", encoding="utf-8")
    monkeypatch.setattr(wc, "_git", lambda *a: pytest.fail(f"git ran: {a}"))
    monkeypatch.setattr(wc.engine, "run", lambda *a, **k: pytest.fail("engine ran"))
    s = wc.CloneSpec(require_cow=True)
    res = wc.clone(src, dst, s, choice=wc.choose(src, dst, s, windows=False))
    assert not res.ok and res.error.startswith("require_cow:") and not dst.exists()
    assert res.to_json()["ok"] is False


# --- link rule ---------------------------------------------------------------------


def test_dir_link_is_a_junction_on_windows_else_a_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "t.txt").write_text("t", encoding="utf-8")
    link = tmp_path / "a" / "link"
    links.make_dir_link(target, link)
    assert links.is_link(link) and (link / "t.txt").is_file()
    assert links.is_junction(link) == (os.name == "nt")
    assert Path(links.link_target(link)) == target.absolute()


def test_copy_untracked_keeps_links_and_never_overwrites(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    outside = tmp_path / "outside"
    outside.mkdir()
    (src / "Plugins" / "A" / "Binaries").mkdir(parents=True)
    (src / "Plugins" / "A" / "a.txt").write_text("src", encoding="utf-8")
    (src / "Plugins" / "A" / "Binaries" / "a.dll").write_text("dll", encoding="utf-8")
    links.make_dir_link(outside, src / "Plugins" / "Linked")
    (src / "top.txt").write_text("src", encoding="utf-8")
    (dst / "Plugins" / "A").mkdir(parents=True)
    (dst / "Plugins" / "A" / "a.txt").write_text("checkout", encoding="utf-8")
    ex = spec.Excludes(["Binaries"])
    st = links.copy_untracked(src, dst, ["Plugins/", "top.txt", "Binaries/"], ex)
    assert (dst / "Plugins" / "A" / "a.txt").read_text(encoding="utf-8") == "checkout"
    assert not (dst / "Plugins" / "A" / "Binaries").exists()
    assert links.is_link(dst / "Plugins" / "Linked")
    assert Path(os.path.realpath(dst / "Plugins" / "Linked")) == outside.resolve()
    assert (dst / "top.txt").is_file()
    assert st.skipped == ["Binaries"] and st.errors == []


# --- post steps --------------------------------------------------------------------


def test_post_step_types_are_shell_and_npm_install_only():
    assert set(steps.RUNNERS) == set(spec.POST_STEP_TYPES) == {"shell", "npm_install"}


def test_post_steps_required_failure_stops_the_rest(tmp_path, monkeypatch):
    calls = []

    def fake_shell(step, source, dest, log):
        calls.append(step["command"])
        return ("failed", "exit 1") if step["command"].startswith("bad") else ("ok", "")

    monkeypatch.setitem(steps.RUNNERS, "shell", fake_shell)
    out = wc.run_post_steps([{"type": "shell", "command": "bad-optional"},
                             {"type": "shell", "command": "bad-required", "required": True},
                             {"type": "shell", "command": "never"}], tmp_path, tmp_path)
    assert calls == ["bad-optional", "bad-required"]
    assert [(o.status, o.required) for o in out] == [("failed", False), ("failed", True)]
    assert out[1].label() == "post_steps[1] shell (bad-required)"


def test_npm_install_without_node_modules_is_skipped(tmp_path):
    (tmp_path / "dst" / "web").mkdir(parents=True)
    (tmp_path / "dst" / "web" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "src").mkdir()
    out = wc.run_post_steps([{"type": "npm_install"}], tmp_path / "src", tmp_path / "dst")
    assert out[0].status == "skipped"


def test_shell_post_step_runs_in_dest(tmp_path):
    (tmp_path / "dst").mkdir()
    (tmp_path / "src").mkdir()
    cmd = "Set-Content -LiteralPath made.txt -Value ok" if os.name == "nt" else "echo ok > made.txt"
    out = wc.run_post_steps([{"type": "shell", "command": cmd}], tmp_path / "src", tmp_path / "dst")
    assert out[0].status == "ok", out[0].detail
    assert (tmp_path / "dst" / "made.txt").is_file()


# --- engine cache location ---------------------------------------------------------


def test_engine_cache_is_under_the_launcher_home(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_LAUNCHER_HOME", str(tmp_path / "home"))
    assert wc.engine.default_cache_dir() == tmp_path / "home" / "cache" / "clone-engine"


def test_engine_script_ships_in_the_package():
    text = wc.engine.SCRIPT_PATH.read_text(encoding="utf-8")
    assert "ue-setup" not in text and "UE_SETUP" not in text and "LOCALAPPDATA" not in text
    assert "cache_dir" in text


# --- link classification and removal (s1061 m-a5bdae52/m-e4aee3cc: a delete must
# never go through a link into its target) ------------------------------------------


@pytest.fixture
def marked_target(tmp_path):
    target = tmp_path / "target"
    (target / "deep").mkdir(parents=True)
    (target / "deep" / "MARKER").write_text("keep me", encoding="utf-8")
    return target


def _dir_symlink(target: Path, link: Path) -> None:
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
    except OSError as e:  # Windows without the symlink right (no developer mode, not admin)
        pytest.skip(f"cannot create a directory symlink here: {e}")


def test_classify_kinds(tmp_path, marked_target):
    (tmp_path / "f.txt").write_text("f", encoding="utf-8")
    links.make_dir_link(marked_target, tmp_path / "jl")
    assert links.classify(marked_target) == links.DIR
    assert links.classify(tmp_path / "f.txt") == links.FILE
    assert links.classify(tmp_path / "nope") == links.MISSING
    assert links.classify(tmp_path / "f.txt" / "under") == links.MISSING
    # a junction on Windows (rmdir), a symlink elsewhere (unlink)
    assert links.classify(tmp_path / "jl") == (links.DIR_LINK if os.name == "nt" else links.FILE_LINK)
    assert links.is_link(tmp_path / "jl")


def test_classify_dir_symlink(tmp_path, marked_target):
    _dir_symlink(marked_target, tmp_path / "sl")
    assert links.classify(tmp_path / "sl") == (links.DIR_LINK if os.name == "nt" else links.FILE_LINK)


def test_dangling_link_is_a_link_not_missing(tmp_path, marked_target):
    links.make_dir_link(marked_target, tmp_path / "jl")
    import shutil as _sh
    _sh.rmtree(marked_target)
    assert links.classify(tmp_path / "jl") in (links.DIR_LINK, links.FILE_LINK)


class _FakeLstat:
    def __init__(self, mode, attrs, tag):
        self.st_mode, self.st_file_attributes, self.st_reparse_tag = mode, attrs, tag


@pytest.mark.parametrize("tag", [0xA0000003, 0xA000000C, 0x9000001A, 0x80000013, 0x12345678])
@pytest.mark.parametrize("is_dir, want", [(True, "dir_link"), (False, "file_link")])
def test_every_reparse_tag_is_a_link(tag, is_dir, want):
    """Junction, symlink, OneDrive placeholder, dedup and an unknown tag: all
    links, split by the entry's own directory attribute -- never ``dir``."""
    import stat as st
    mode = (st.S_IFDIR if is_dir else st.S_IFREG) | 0o777
    attrs = links.FILE_ATTRIBUTE_REPARSE_POINT | (links.FILE_ATTRIBUTE_DIRECTORY if is_dir else 0)
    assert links.classify("x", _FakeLstat(mode, attrs, tag)) == want


def test_remove_link_keeps_the_target(tmp_path, marked_target):
    links.make_dir_link(marked_target, tmp_path / "jl")
    links.remove_link(tmp_path / "jl")
    assert not os.path.lexists(tmp_path / "jl")
    assert (marked_target / "deep" / "MARKER").read_text(encoding="utf-8") == "keep me"


def test_remove_link_on_a_dir_symlink_keeps_the_target(tmp_path, marked_target):
    _dir_symlink(marked_target, tmp_path / "sl")
    links.remove_link(tmp_path / "sl")
    assert not os.path.lexists(tmp_path / "sl")
    assert (marked_target / "deep" / "MARKER").is_file()


@pytest.mark.parametrize("what", ["dir", "file", "missing"])
def test_remove_link_refuses_what_is_not_a_link(tmp_path, marked_target, what):
    p = {"dir": marked_target, "file": marked_target / "deep" / "MARKER", "missing": tmp_path / "nope"}[what]
    with pytest.raises(ValueError, match="not a link"):
        links.remove_link(p)
    assert (marked_target / "deep" / "MARKER").is_file()


def test_plain_copy_recreates_links_without_walking_in(tmp_path, marked_target):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.txt").write_text("a", encoding="utf-8")
    links.make_dir_link(marked_target, src / "sub" / "jl")
    links.copy_plain(src, tmp_path / "dst", [])
    got = tmp_path / "dst" / "sub" / "jl"
    assert links.is_link(got) and Path(os.path.realpath(got)) == marked_target.resolve()
    assert (tmp_path / "dst" / "sub" / "a.txt").is_file()


def test_excludes_name_matches_git_at_every_depth():
    # .git is a name pattern: a nested repository's .git dir and a submodule's
    # .git file are left out too, as with ue-setup's default exclude.
    ex = spec.Excludes([".git"], fold=False)
    assert ex.skips(".git") and ex.skips("Plugins/Foo/.git") and ex.skips("lib/sub/.git/HEAD")
    assert not ex.skips("Plugins/Foo/.gitignore")


def test_link_on_path_finds_the_first_link_below_root(tmp_path, marked_target):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    links.make_dir_link(marked_target, root / "a" / "j")
    assert links.link_on_path(root, "a/j/deep/x") == root / "a" / "j"
    assert links.link_on_path(root, "a/j") == root / "a" / "j"
    assert links.link_on_path(root, "a/plain") is None
    assert links.link_on_path(root, ".") is None


def test_copy_plain_does_not_write_through_a_link_at_dst(tmp_path, marked_target):
    src = tmp_path / "src"
    (src / "deep").mkdir(parents=True)
    (src / "deep" / "MARKER").write_text("overwritten", encoding="utf-8")
    (src / "new.txt").write_text("n", encoding="utf-8")
    dst = tmp_path / "dst"
    links.make_dir_link(marked_target, dst)
    links.copy_plain(src, dst, [])
    assert (marked_target / "deep" / "MARKER").read_text(encoding="utf-8") == "keep me"
    assert not (marked_target / "new.txt").exists()


# --- file reparse points from the engine (claunch-83xc9): a file symlink is
# re-created, any other tag is reported, and neither is ever copied ---------------


def _engine_with_file_links(monkeypatch, file_links: dict[str, int]):
    def fake_run(source, dest, exclude, request_file, **kw):
        dest.mkdir(parents=True, exist_ok=True)
        return wc.engine.EngineReport(file_links=dict(file_links))
    monkeypatch.setattr(wc.engine, "run", fake_run)
    monkeypatch.setattr(wc, "_nested_worktrees", lambda source, dest: [])


def _clone_full_copy(src: Path, dst: Path) -> wc.CloneResult:
    return wc.clone(src, dst, wc.CloneSpec(allow_full_copy=True), choice=wc.Choice("full_copy", "test"))


def test_engine_report_reads_file_links():
    rep = wc.engine.EngineReport.from_json({"file_links": {"a/b.lnk": 2684354572, "c": "x"}})
    assert rep.file_links == {"a/b.lnk": links.IO_REPARSE_TAG_SYMLINK, "c": 0}
    assert wc.engine.EngineReport.from_json({}).file_links == {}


def test_file_symlink_is_recreated_through_copy_link(tmp_path, monkeypatch):
    _engine_with_file_links(monkeypatch, {"Plugins/x.lnk": links.IO_REPARSE_TAG_SYMLINK})
    made = []
    monkeypatch.setattr(links, "copy_link", lambda s, d: made.append((s, d)))
    src, dst = tmp_path / "src", tmp_path / "dst"
    (dst / "Plugins").mkdir(parents=True)
    res = _clone_full_copy(src, dst)
    assert made == [(src / "Plugins" / "x.lnk", dst / "Plugins" / "x.lnk")]
    assert res.file_links == ["Plugins/x.lnk"] and res.ok and not res.warnings


@pytest.mark.parametrize("tag", [0x9000001A, 0x80000013, 0x00001234, 0])  # cloud, dedup, third party, unread
def test_other_file_reparse_tags_are_reported_not_copied(tmp_path, monkeypatch, tag):
    _engine_with_file_links(monkeypatch, {"Saved/data.bin": tag})
    monkeypatch.setattr(links, "copy_link", lambda s, d: pytest.fail("copy_link on a non-symlink tag"))
    src, dst = tmp_path / "src", tmp_path / "dst"
    res = _clone_full_copy(src, dst)
    assert res.file_links == [] and "Saved/data.bin" in res.skipped and res.ok
    assert len(res.warnings) == 1 and f"0x{tag:08X}" in res.warnings[0]
    assert "git checkout -- Saved/data.bin" in res.warnings[0]
    assert not os.path.lexists(dst / "Saved" / "data.bin")


def test_file_symlink_that_cannot_be_made_is_reported_not_copied(tmp_path, monkeypatch):
    _engine_with_file_links(monkeypatch, {"x.lnk": links.IO_REPARSE_TAG_SYMLINK})

    def refuse(s, d):
        raise OSError(1314, "A required privilege is not held by the client")
    monkeypatch.setattr(links, "copy_link", refuse)
    src, dst = tmp_path / "src", tmp_path / "dst"
    res = _clone_full_copy(src, dst)
    assert res.file_links == [] and res.skipped == ["x.lnk"] and res.ok
    assert "not re-created" in res.warnings[0] and "git checkout -- x.lnk" in res.warnings[0]
    assert not os.path.lexists(dst / "x.lnk")


def test_file_link_never_overwrites_what_is_there(tmp_path, monkeypatch):
    _engine_with_file_links(monkeypatch, {"x.lnk": links.IO_REPARSE_TAG_SYMLINK, "y.bin": 0x9000001A})
    monkeypatch.setattr(links, "copy_link", lambda s, d: pytest.fail("overwrote"))
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    (dst / "x.lnk").write_text("keep", encoding="utf-8")
    (dst / "y.bin").write_text("keep", encoding="utf-8")
    res = _clone_full_copy(src, dst)
    assert (dst / "x.lnk").read_text(encoding="utf-8") == "keep" and res.file_links == []
    assert (dst / "y.bin").read_text(encoding="utf-8") == "keep" and res.skipped == []
    assert len(res.warnings) == 2 and all("already at the destination" in w for w in res.warnings)


def test_file_symlink_under_a_link_in_dest_is_not_written_through(tmp_path, monkeypatch, marked_target):
    _engine_with_file_links(monkeypatch, {"Shared/x.lnk": links.IO_REPARSE_TAG_SYMLINK})
    monkeypatch.setattr(links, "copy_link", lambda s, d: pytest.fail("wrote through a link"))
    src, dst = tmp_path / "src", tmp_path / "dst"
    dst.mkdir()
    links.make_dir_link(marked_target, dst / "Shared")
    res = _clone_full_copy(src, dst)
    assert res.skipped == ["Shared/x.lnk"] and "is a link" in res.warnings[0]
    assert sorted(p.name for p in marked_target.iterdir()) == ["deep"]
