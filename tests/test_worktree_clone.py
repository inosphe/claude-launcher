"""``worktree_clone.clone`` on real checkouts (claunch-t9ska.1, ported from
ue-setup's tests/test_worktree_create.py).

Each test plays the caller (a2): ``git worktree add`` (``--no-checkout``
unless git mode), :func:`clone`, then for cow/full_copy the index copy and
``git read-tree -mu HEAD``. clone() itself runs none of those (I1).

git mode runs on every OS and needs no PowerShell. The engine tests need
Windows PowerShell or pwsh. The ReFS tests need ``CLAUNCH_REFS_TMP``, a
directory on a ReFS volume; without it they skip and say why (I13).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from claude_launcher import worktree_clone as wc
from claude_launcher.worktree_clone import engine, links, method

WINDOWS = os.name == "nt"
PWSH = shutil.which("pwsh") or shutil.which("powershell")
REFS_ENV = "CLAUNCH_REFS_TMP"

needs_engine = pytest.mark.skipif(not WINDOWS or not PWSH,
                                  reason="the block-clone engine needs Windows PowerShell or pwsh")


def git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                         encoding="utf-8", errors="replace")
    return out.stdout.strip()


def commit(root: Path, msg: str, *args: str) -> None:
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
        "commit", "-q", *args, "-m", msg)


def make_repo(root: Path) -> Path:
    (root / "Source").mkdir(parents=True)
    (root / "Game.uproject").write_text('{"EngineAssociation": "5.7"}\n', encoding="utf-8")
    (root / "Source" / "a.txt").write_text("one\n", encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    commit(root, "one")
    return root


def add_untracked(root: Path) -> None:
    """An installed plugin (ignored) with its own build products, the
    project's build products, an untracked note."""
    (root / ".gitignore").write_text("Plugins/\nBinaries/\nSaved/\n", encoding="utf-8")
    git(root, "add", ".gitignore")
    commit(root, "ignore")
    plugin = root / "Plugins" / "Foo"
    (plugin / "Source").mkdir(parents=True)
    (plugin / "Foo.uplugin").write_text("{}\n", encoding="utf-8")
    (plugin / "Source" / "Foo.cpp").write_text("// foo\n", encoding="utf-8")
    (plugin / "Binaries" / "Win64").mkdir(parents=True)
    (plugin / "Binaries" / "Win64" / "Foo.dll").write_text("dll\n", encoding="utf-8")
    (root / "Binaries").mkdir()
    (root / "Binaries" / "Game.exe").write_text("exe\n", encoding="utf-8")
    (root / "Saved" / "Logs").mkdir(parents=True)
    (root / "Saved" / "Logs" / "x.log").write_text("log\n", encoding="utf-8")
    (root / "notes.txt").write_text("note\n", encoding="utf-8")


UE_FALLBACK = ["Binaries", "Intermediate", "DerivedDataCache", "Saved"]  # ue-setup's old default


def _is_refs(path: Path) -> bool:
    return method.volume_of(path).fs == "ReFS"


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "Game")


@pytest.fixture
def gitmode(tmp_path):
    """A destination where no block cloning happens."""
    if WINDOWS and _is_refs(tmp_path):
        pytest.skip("tmp_path is on ReFS: git mode needs a non-ReFS destination (set --basetemp elsewhere)")
    return tmp_path


def _rmtree(path: Path) -> None:
    """rmtree that also removes git's read-only object files."""
    def onexc(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.exists():
        shutil.rmtree(path, onexc=onexc)


@pytest.fixture
def refs_root():
    """A fresh directory on ReFS under $CLAUNCH_REFS_TMP, removed afterwards.
    Skips (visibly, I13) when the variable is unset or not on ReFS."""
    if not WINDOWS:
        pytest.skip("block cloning is Windows only")
    if not PWSH:
        pytest.skip("no PowerShell for the block-clone engine")
    base = os.environ.get(REFS_ENV)
    if not base:
        pytest.skip(f"{REFS_ENV} is not set: no ReFS directory to clone on (not counted as a pass)")
    base_p = Path(base)
    base_p.mkdir(parents=True, exist_ok=True)
    if not _is_refs(base_p):
        pytest.skip(f"{REFS_ENV}={base} is on {method.volume_of(base_p).fs or 'an unknown file system'}, not ReFS")
    root = base_p / f"t-{uuid.uuid4().hex[:10]}"
    root.mkdir()
    yield root
    _rmtree(root)


# --- the caller's side (what a2 runs around clone) -------------------------------


def create(source: Path, dest: Path, spec: wc.CloneSpec, *, branch: str = "", copy_index: bool = True,
           **kw) -> wc.CloneResult:
    choice = wc.choose(source, dest, spec)
    if not choice.ok:
        return wc.clone(source, dest, spec, choice=choice, **kw)
    add = ["worktree", "add", "-q"]
    if not choice.checkout:
        add.append("--no-checkout")
    add += ["-b", branch, str(dest)] if branch else ["--detach", str(dest), "HEAD"]
    git(source, *add)
    res = wc.clone(source, dest, spec, choice=choice, **kw)
    assert res.ok, res.error
    if not choice.checkout:
        new_gitdir = Path(git(dest, "rev-parse", "--absolute-git-dir"))
        if copy_index:
            shutil.copyfile(Path(git(source, "rev-parse", "--absolute-git-dir")) / "index", new_gitdir / "index")
        rt = subprocess.run(["git", "-C", str(dest), "read-tree", "-mu", "HEAD"], capture_output=True, text=True)
        if rt.returncode != 0:              # what the docstring tells the caller to do then
            git(dest, "checkout", "-f")
    return res


# --- git mode ----------------------------------------------------------------------


def test_git_mode_copies_untracked_and_ignored_minus_fallback_exclude(repo, gitmode):
    add_untracked(repo)
    dest = gitmode / "wt" / "g"
    res = create(repo, dest, wc.CloneSpec(fallback_exclude=UE_FALLBACK), branch="g")
    assert res.method == "git" and res.warnings and res.warnings[0].startswith("git mode:")
    assert (dest / "Plugins" / "Foo" / "Foo.uplugin").is_file()
    assert (dest / "Plugins" / "Foo" / "Source" / "Foo.cpp").is_file()
    assert (dest / "notes.txt").is_file()
    assert not (dest / "Plugins" / "Foo" / "Binaries").exists()
    assert not (dest / "Binaries").exists() and not (dest / "Saved").exists()
    assert git(dest, "status", "--porcelain", "--untracked-files=no") == ""
    assert res.errors == 0 and res.copied >= 2 and "Binaries" in res.skipped and ".git" in res.skipped


def test_fallback_exclude_default_is_empty(repo, gitmode):
    """I5: with no fallback_exclude the build products come over too
    (ue-setup excluded Binaries/Intermediate/DerivedDataCache/Saved by default)."""
    add_untracked(repo)
    dest = gitmode / "wt" / "fx"
    create(repo, dest, wc.CloneSpec(), branch="fx")
    assert (dest / "Binaries" / "Game.exe").is_file()
    assert (dest / "Plugins" / "Foo" / "Binaries" / "Win64" / "Foo.dll").is_file()
    assert (dest / "Saved" / "Logs" / "x.log").is_file()


def test_fallback_exclude_key_is_what_git_mode_leaves_out(repo, gitmode):
    add_untracked(repo)
    dest = gitmode / "wt" / "fs"
    create(repo, dest, wc.CloneSpec(fallback_exclude=["Saved"]), branch="fs")
    assert (dest / "Binaries" / "Game.exe").is_file()
    assert not (dest / "Saved").exists()


def test_git_mode_copies_ignored_files_not_only_untracked(repo, gitmode):
    """ls-files runs without --exclude-standard: an ignored-only tree (no
    plain untracked file) still reaches the destination."""
    add_untracked(repo)
    (repo / "notes.txt").unlink()
    assert "Plugins" not in git(repo, "ls-files", "--others", "--exclude-standard")
    dest = gitmode / "wt" / "ign"
    create(repo, dest, wc.CloneSpec(), branch="ign")
    assert (dest / "Plugins" / "Foo" / "Source" / "Foo.cpp").is_file()


def test_git_mode_applies_spec_junctions_and_plain_copy(repo, gitmode):
    add_untracked(repo)
    (repo / "Shared").mkdir()
    (repo / "Shared" / "s.txt").write_text("s\n", encoding="utf-8")
    (repo / "Cfg" / "drop").mkdir(parents=True)
    (repo / "Cfg" / "c.ini").write_text("c\n", encoding="utf-8")
    (repo / "Cfg" / "drop" / "d.txt").write_text("d\n", encoding="utf-8")
    spec = wc.CloneSpec.from_mapping({"junctions": ["Shared", {"path": "Gone", "if_exists": True}],
                                      "plain_copy": [{"path": "Cfg", "exclude": ["drop"]}]})
    dest = gitmode / "wt" / "jn"
    res = create(repo, dest, spec, branch="jn")
    shared = dest / "Shared"
    assert links.is_link(shared) and (shared / "s.txt").is_file()
    assert Path(os.path.realpath(shared)) == (repo / "Shared").resolve()
    assert links.is_junction(shared) == WINDOWS
    assert list(res.junctions) == ["Shared"] and res.plain_copied == ["Cfg"]
    assert (dest / "Cfg" / "c.ini").is_file() and not (dest / "Cfg" / "drop").exists()
    assert not any("Gone" in w for w in res.warnings)          # if_exists: a missing target is quiet


def test_git_mode_keeps_links_found_in_the_source(repo, gitmode, tmp_path):
    """A junction (Windows) or symlink in an ignored directory comes over as a
    link to the same target, not as a copy of what it points at."""
    add_untracked(repo)
    outside = tmp_path / "Outside"
    (outside / "Deep").mkdir(parents=True)
    (outside / "Deep" / "o.txt").write_text("o\n", encoding="utf-8")
    links.make_dir_link(outside, repo / "Plugins" / "Linked")
    dest = gitmode / "wt" / "lk"
    create(repo, dest, wc.CloneSpec(), branch="lk")
    got = dest / "Plugins" / "Linked"
    assert links.is_link(got)
    assert Path(os.path.realpath(got)) == outside.resolve()
    assert (got / "Deep" / "o.txt").is_file()


def test_git_mode_skips_other_worktrees_inside_source(repo, gitmode):
    """A registered worktree under the source (another session's checkout),
    and the destination itself when it is inside, are not copied even when
    the spec does not exclude them; skipped names them."""
    add_untracked(repo)
    inner = repo / "nested" / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(inner))
    (inner / "Plugins" / "Bar").mkdir(parents=True)
    (inner / "Plugins" / "Bar" / "Bar.uplugin").write_text("{}\n", encoding="utf-8")
    dest = repo / ".claude" / "worktrees" / "nest"
    res = create(repo, dest, wc.CloneSpec(), branch="nest")
    assert not (dest / "nested" / "other").exists()
    assert not (dest / ".claude" / "worktrees" / "nest").exists()
    assert (dest / "Plugins" / "Foo" / "Foo.uplugin").is_file()
    assert "nested/other" in res.skipped


def test_clone_never_overwrites_what_the_checkout_wrote(repo, gitmode):
    add_untracked(repo)
    dest = gitmode / "wt" / "ow"
    git(repo, "worktree", "add", "-q", "-b", "ow", str(dest))
    (dest / "notes.txt").write_text("mine\n", encoding="utf-8")
    wc.clone(repo, dest, wc.CloneSpec(), choice=wc.choose(repo, dest, wc.CloneSpec(), windows=False))
    assert (dest / "notes.txt").read_text(encoding="utf-8") == "mine\n"


def test_clone_runs_no_git_worktree_command(repo, gitmode, monkeypatch):
    """I1: the only git commands clone() runs are read-only ones in the source."""
    add_untracked(repo)
    dest = gitmode / "wt" / "i1"
    git(repo, "worktree", "add", "-q", "-b", "i1", str(dest))
    seen: list[tuple[str, ...]] = []
    real = wc._git

    def spy(cwd, *args):
        seen.append(args)
        return real(cwd, *args)

    monkeypatch.setattr(wc, "_git", spy)
    real_run = subprocess.run

    def no_other_git(argv, *a, **k):
        if argv and Path(str(argv[0])).stem.lower() == "git":
            assert any(argv[3:3 + len(s)] == list(s) for s in seen), f"git ran outside _git: {argv}"
        return real_run(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", no_other_git)
    s = wc.CloneSpec(post_steps=[{"type": "shell", "command": "exit 0"}])
    res = wc.clone(repo, dest, s, choice=wc.choose(repo, dest, s, windows=False))
    assert res.ok
    assert sorted(a[0] for a in seen) == ["ls-files", "worktree"]
    assert ("worktree", "list", "--porcelain") in seen
    assert not any(a[0] in ("read-tree", "checkout", "reset") or a[:2] in (("worktree", "add"),
               ("worktree", "remove"), ("worktree", "move")) for a in seen)


def test_clone_does_not_run_post_steps(repo, gitmode):
    dest = gitmode / "wt" / "ps"
    marker = "ran.txt"
    cmd = f"Set-Content -LiteralPath {marker} -Value x" if WINDOWS else f"echo x > {marker}"
    s = wc.CloneSpec(post_steps=[{"type": "shell", "command": cmd}])
    create(repo, dest, s, branch="ps")
    assert not (dest / marker).exists()
    out = wc.run_post_steps(s.post_steps, repo, dest)
    assert out[0].status == "ok" and (dest / marker).exists()


def test_git_ls_files_failure_raises_before_copying(tmp_path, gitmode):
    src = tmp_path / "notgit"
    src.mkdir()
    (src / "a.txt").write_text("a", encoding="utf-8")
    dest = tmp_path / "d"
    dest.mkdir()
    with pytest.raises(wc.CloneError, match="git ls-files --others failed"):
        wc.clone(src, dest, wc.CloneSpec(), choice=wc.choose(src, dest, wc.CloneSpec(), windows=False))
    assert list(dest.iterdir()) == []


# --- full copy (engine without block cloning) ------------------------------------


@needs_engine
def test_full_copy_off_refs_copies_everything(repo, gitmode):
    add_untracked(repo)
    (repo / "Source" / "a.txt").write_text("dirty\n", encoding="utf-8")   # uncommitted change comes over
    dest = gitmode / "wt" / "fc"
    s = wc.CloneSpec(allow_full_copy=True, fallback_exclude=UE_FALLBACK)
    res = create(repo, dest, s, branch="fc", cache_dir=gitmode / "engine-cache")
    assert res.method == "full_copy" and res.cow == 0 and res.errors == 0
    assert res.fallback == res.total > 0                                  # I8: every file counted
    assert (dest / "Binaries" / "Game.exe").is_file()                     # fallback_exclude is git mode's
    assert (dest / "Source" / "a.txt").read_text(encoding="utf-8") == "dirty\n"
    assert (dest / ".git").is_file() and ".git" in res.skipped            # the destination's own .git kept
    assert git(dest, "branch", "--show-current") == "fc"
    assert git(dest, "status", "--porcelain", "--untracked-files=no") == "M Source/a.txt"


@needs_engine
def test_full_copy_from_a_linked_worktree_keeps_the_new_git_file(repo, gitmode):
    """A linked worktree's .git is a file naming its gitdir: the engine never
    copies it over the destination's own (ue-setup copied it)."""
    src = gitmode / "src-wt"
    git(repo, "worktree", "add", "-q", "-b", "srcwt", str(src))
    dest = gitmode / "wt" / "fromlinked"
    res = create(src, dest, wc.CloneSpec(allow_full_copy=True), branch="fl", cache_dir=gitmode / "engine-cache")
    assert ".git" in res.skipped
    assert git(dest, "branch", "--show-current") == "fl"
    assert git(src, "branch", "--show-current") == "srcwt"


@needs_engine
def test_engine_failure_is_reported_in_the_result(repo, gitmode, monkeypatch):
    dest = gitmode / "wt" / "ef"
    s = wc.CloneSpec(allow_full_copy=True)
    res = wc.clone(repo / "missing", dest, s, choice=wc.Choice("full_copy", "test"),
                   cache_dir=gitmode / "engine-cache")
    assert not res.ok and "source is not a directory" in res.error


# --- cow on ReFS ------------------------------------------------------------------


def _shared_clusters(path: Path) -> int:
    """Clusters of ``path`` whose reference count is above 1 (shared with
    another file), from ``fsutil file queryExtentsAndRefCounts``."""
    out = subprocess.run(["fsutil", "file", "queryExtentsAndRefCounts", str(path)], capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
    assert out.returncode == 0, out.stdout + out.stderr
    # one line per extent: VCN, clusters, LCN, reference count -- the labels
    # are localised ("Clusters:" / "클러스터:"), so read the 4 numbers by position
    shared = 0
    for ln in out.stdout.splitlines():
        nums = re.findall(r"0x([0-9a-fA-F]+)", ln)
        if len(nums) == 4 and int(nums[3], 16) > 1:
            shared += int(nums[1], 16)
    return shared


BIG = 8 * 1024 * 1024


def _big_repo(root: Path) -> Path:
    repo = make_repo(root / "Game")
    add_untracked(repo)
    (repo / "Content").mkdir()
    (repo / "Content" / "big.uasset").write_bytes(os.urandom(BIG))       # tracked
    git(repo, "add", "Content")
    commit(repo, "big")
    (repo / "Plugins" / "Foo" / "big.bin").write_bytes(os.urandom(BIG))  # ignored
    return repo


def test_cow_on_refs_shares_blocks(refs_root):
    repo = _big_repo(refs_root)
    dest = refs_root / "wt-cow"
    s = wc.CloneSpec(require_cow=True)
    res = create(repo, dest, s, branch="cow-1", cache_dir=refs_root / "engine-cache")
    assert res.method == "cow" and res.warnings == [] and res.errors == 0
    assert res.cow == res.total > 0 and res.fallback == 0
    assert git(dest, "branch", "--show-current") == "cow-1"
    assert git(dest, "status", "--porcelain", "--untracked-files=no") == ""
    assert (dest / "Plugins" / "Foo" / "Binaries" / "Win64" / "Foo.dll").is_file()   # everything not excluded
    # I14: after the caller's index copy + read-tree, tracked and ignored files still share blocks
    assert _shared_clusters(dest / "Content" / "big.uasset") > 0
    assert _shared_clusters(dest / "Plugins" / "Foo" / "big.bin") > 0


def test_cow_without_the_index_copy_loses_tracked_block_sharing(refs_root):
    """The control for I14 (s1061, m-10fde81c): read-tree without the
    source's index rewrites the tracked files, so their blocks are no longer
    shared; ignored files are untouched."""
    repo = _big_repo(refs_root)
    dest = refs_root / "wt-noindex"
    res = create(repo, dest, wc.CloneSpec(), branch="noidx", copy_index=False,
                 cache_dir=refs_root / "engine-cache")
    assert res.method == "cow"
    assert _shared_clusters(dest / "Content" / "big.uasset") == 0
    assert _shared_clusters(dest / "Plugins" / "Foo" / "big.bin") > 0


def test_cow_engine_dll_cache_is_reused(refs_root):
    repo = _big_repo(refs_root)
    cache = refs_root / "engine-cache"
    first = create(repo, refs_root / "wt-1", wc.CloneSpec(), branch="c1", cache_dir=cache)
    second = create(repo, refs_root / "wt-2", wc.CloneSpec(), branch="c2", cache_dir=cache)
    assert (first.cache_hit, second.cache_hit) == (False, True)
    assert len(list(cache.glob("cow-engine-*.dll"))) == 1


# --- the engine on its own -------------------------------------------------------


def run_engine(request: dict | None, tmp_path: Path, *args: str, script: Path = engine.SCRIPT_PATH):
    argv = [PWSH, "-NoProfile", "-NonInteractive", "-File", str(script), *args]
    if request is not None:
        request.setdefault("cache_dir", str(tmp_path / "cache"))
        req = tmp_path / "req.json"
        req.write_text(json.dumps(request), encoding="utf-8")
        argv += ["-Engine", "-RequestFile", str(req)]
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300, env=dict(os.environ))


def log(out) -> str:
    return out.stdout + out.stderr


@needs_engine
def test_engine_copies_and_reports_one_json_line(tmp_path):
    src = tmp_path / "src"
    (src / "a" / "skip").mkdir(parents=True)
    (src / "a" / "f.txt").write_text("f\n", encoding="utf-8")
    (src / "a" / "skip" / "g.txt").write_text("g\n", encoding="utf-8")
    (src / "한글.txt").write_text("k\n", encoding="utf-8")
    (src / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    out = run_engine({"source": str(src), "destination": str(tmp_path / "dst"), "exclude": ["skip"],
                      "parallelism": 2}, tmp_path)
    assert out.returncode == 0, log(out)
    lines = out.stdout.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert set(data) == {"total", "cow", "fallback", "errors", "error", "junctions", "file_links", "skipped", "cache_hit"}
    assert data["total"] == 2 and data["errors"] == 0 and data["error"] is None
    assert sorted(data["skipped"]) == [".git", "a/skip"]
    assert (tmp_path / "dst" / "a" / "f.txt").is_file() and (tmp_path / "dst" / "한글.txt").is_file()
    assert not (tmp_path / "dst" / "a" / "skip").exists() and not (tmp_path / "dst" / ".git").exists()


@needs_engine
def test_engine_bad_request_exits_2(tmp_path):
    out = run_engine({"source": str(tmp_path / "nowhere"), "destination": str(tmp_path / "d")}, tmp_path)
    assert out.returncode == 2
    assert "source is not a directory" in json.loads(out.stdout.strip().splitlines()[-1])["error"]


@needs_engine
def test_engine_without_cache_dir_exits_2(tmp_path):
    (tmp_path / "src").mkdir()
    req = tmp_path / "r.json"
    req.write_text(json.dumps({"source": str(tmp_path / "src"), "destination": str(tmp_path / "d")}),
                   encoding="utf-8")
    out = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(engine.SCRIPT_PATH), "-Engine",
                          "-RequestFile", str(req)], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=300)
    assert out.returncode == 2 and "no cache_dir" in json.loads(out.stdout.strip().splitlines()[-1])["error"]


@needs_engine
def test_engine_refuses_to_run_by_hand(tmp_path):
    before = sorted(tmp_path.iterdir())
    out = run_engine(None, tmp_path, "my-feature", "-NewBranch", "x")
    assert out.returncode != 0
    assert "not run by hand" in out.stderr
    assert sorted(tmp_path.iterdir()) == before


def engine_once(tmp_path: Path, name: str, script: Path, cache: Path) -> dict:
    src = tmp_path / "src"
    if not src.exists():
        (src / "a").mkdir(parents=True)
        (src / "a" / "f.txt").write_text("f\n", encoding="utf-8")
    out = run_engine({"source": str(src), "destination": str(tmp_path / name), "cache_dir": str(cache)},
                     tmp_path, script=script)
    assert out.returncode == 0, log(out)
    return json.loads(out.stdout.strip().splitlines()[-1])


def dlls(cache: Path) -> list[str]:
    return sorted(p.name for p in cache.glob("cow-engine-*.dll"))


@needs_engine
def test_engine_dll_is_cached_and_reused(tmp_path):
    cache = tmp_path / "cache"
    assert engine_once(tmp_path, "d1", engine.SCRIPT_PATH, cache)["cache_hit"] is False
    first = dlls(cache)
    assert len(first) == 1 and not list(cache.glob("*.tmp"))
    assert engine_once(tmp_path, "d2", engine.SCRIPT_PATH, cache)["cache_hit"] is True
    assert dlls(cache) == first


@needs_engine
def test_engine_source_change_gives_a_new_key(tmp_path):
    cache = tmp_path / "cache"
    engine_once(tmp_path, "d1", engine.SCRIPT_PATH, cache)
    edited = tmp_path / "edited" / engine.SCRIPT
    edited.parent.mkdir()
    text = engine.SCRIPT_PATH.read_text(encoding="utf-8")
    assert text.count("public static class RefsBlockClone") == 1
    edited.write_text(text.replace("public static class RefsBlockClone",
                                   "// edited\npublic static class RefsBlockClone"), encoding="utf-8")
    assert engine_once(tmp_path, "d2", edited, cache)["cache_hit"] is False   # no stale DLL
    assert len(dlls(cache)) == 2


@needs_engine
def test_engine_unloadable_dll_is_rebuilt(tmp_path):
    cache = tmp_path / "cache"
    engine_once(tmp_path, "d1", engine.SCRIPT_PATH, cache)
    [name] = dlls(cache)
    (cache / name).write_bytes(b"not a dll")
    data = engine_once(tmp_path, "d2", engine.SCRIPT_PATH, cache)
    assert data["cache_hit"] is False and data["errors"] == 0
    assert (cache / name).stat().st_size > 1000                            # compiled again
    assert engine_once(tmp_path, "d3", engine.SCRIPT_PATH, cache)["cache_hit"] is True


# --- links are never walked into (s1061 m-a5bdae52: the user's first condition
# for the epic is that handling a junction never deletes what it points at) --------


def _source_with_a_junction(repo: Path, outside: Path) -> Path:
    """An ignored directory holding a link to ``outside``, which has a marker."""
    add_untracked(repo)
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "MARKER").write_text("keep me", encoding="utf-8")
    link = repo / "Plugins" / "Shared"
    links.make_dir_link(outside, link)
    assert links.is_link(link)
    return link


def _assert_link_recreated_not_copied(dest: Path, outside: Path) -> None:
    got = dest / "Plugins" / "Shared"
    assert links.is_link(got), f"{got} is {links.classify(got)}, not a link"
    assert Path(os.path.realpath(got)) == outside.resolve()
    links.remove_link(got)                         # the new checkout's link goes ...
    assert (outside / "deep" / "MARKER").read_text(encoding="utf-8") == "keep me"   # ... the target stays


def test_git_mode_does_not_walk_into_a_junction(repo, gitmode, tmp_path):
    outside = tmp_path / "Outside"
    _source_with_a_junction(repo, outside)
    dest = gitmode / "wt" / "jgit"
    create(repo, dest, wc.CloneSpec(), branch="jgit")
    _assert_link_recreated_not_copied(dest, outside)


@needs_engine
def test_engine_does_not_walk_into_a_junction(repo, gitmode, tmp_path):
    outside = tmp_path / "Outside"
    _source_with_a_junction(repo, outside)
    dest = gitmode / "wt" / "jfc"
    res = create(repo, dest, wc.CloneSpec(allow_full_copy=True), branch="jfc", cache_dir=gitmode / "engine-cache")
    assert res.method == "full_copy" and "Plugins/Shared" in res.junctions
    _assert_link_recreated_not_copied(dest, outside)


def test_cow_does_not_walk_into_a_junction(refs_root):
    repo = make_repo(refs_root / "Game")
    outside = refs_root / "Outside"
    _source_with_a_junction(repo, outside)
    dest = refs_root / "wt-j"
    res = create(repo, dest, wc.CloneSpec(), branch="jcow", cache_dir=refs_root / "engine-cache")
    assert res.method == "cow" and "Plugins/Shared" in res.junctions
    _assert_link_recreated_not_copied(dest, outside)


def test_plain_copy_and_junctions_under_a_recreated_junction_leave_its_target_alone(repo, gitmode, tmp_path):
    # The copy re-creates Plugins/Shared as a link to Outside; plain_copy and
    # spec junctions run after it, so a path below that link must not be
    # written through it (CHANGES REQUESTED @ a2c4b7e84, claunch-t9ska.1).
    outside = tmp_path / "Outside"
    _source_with_a_junction(repo, outside)
    before = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))
    spec = wc.CloneSpec.from_mapping({"plain_copy": ["Plugins/Shared/deep"],
                                      "junctions": [{"path": "Plugins/Shared/extra", "target": str(repo / "Plugins")}]})
    dest = gitmode / "wt" / "jpc"
    res = create(repo, dest, spec, branch="jpc")
    assert res.plain_copied == [] and "Plugins/Shared/extra" not in res.junctions
    assert any("plain_copy Plugins/Shared/deep skipped" in w for w in res.warnings), res.warnings
    assert any("junction Plugins/Shared/extra skipped" in w for w in res.warnings), res.warnings
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")) == before
    assert (outside / "deep" / "MARKER").read_text(encoding="utf-8") == "keep me"


# --- file reparse points (claunch-83xc9): the engine never opens them; clone()
# re-creates a file symlink and reports every other tag without copying it --------

THIRD_PARTY_TAG = 0x00001234  # no filter driver owns it: opening the file fails


def _third_party_reparse_point(path: Path, content: str = "secret\n") -> None:
    """Put a reparse point with a third-party tag on the file ``path``. Unlike
    a symlink this needs no privilege, and with no filter driver for the tag
    the file cannot be opened for its data -- the engine must not try."""
    import ctypes
    import ctypes.wintypes as w
    import struct

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = w.HANDLE
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD,
                                  ctypes.POINTER(w.DWORD), w.LPVOID]
    k.CloseHandle.argtypes = [w.HANDLE]
    # GENERIC_WRITE | FILE_WRITE_ATTRIBUTES, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    h = k.CreateFileW(str(path), 0x40000000 | 0x100, 0, None, 3, 0x02000000 | 0x00200000, None)
    if h in (None, w.HANDLE(-1).value):
        pytest.skip(f"cannot open {path} to set a reparse point: WinError {ctypes.get_last_error()}")
    data = b"t"
    buf = (struct.pack("<IHH", THIRD_PARTY_TAG, len(data), 0)
           + uuid.UUID("6f9b0c1e-3a5d-4b8e-9c71-2d4e5f6a7b8c").bytes_le + data)
    n = w.DWORD()
    try:
        ok = k.DeviceIoControl(h, 0x000900A4, buf, len(buf), None, 0, ctypes.byref(n), None)  # FSCTL_SET_REPARSE_POINT
        err = ctypes.get_last_error()
    finally:
        k.CloseHandle(h)
    if not ok:
        pytest.skip(f"cannot set a third-party reparse point on {path}: WinError {err}")
    assert os.lstat(path).st_reparse_tag == THIRD_PARTY_TAG


def _file_symlink(target: Path, link: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(target), str(link))
    except OSError as e:  # Windows without the symlink right (WinError 1314): visible, not a pass (I13)
        pytest.skip(f"cannot create a file symlink here (needs the symlink right or developer mode): {e}")


def _source_with_file_reparse_points(repo: Path) -> None:
    """An ignored third-party-tag file (untracked) and the tracked
    Source/a.txt turned into one."""
    add_untracked(repo)
    _third_party_reparse_point(repo / "Saved" / "tagged.bin")
    os.unlink(repo / "Source" / "a.txt")
    _third_party_reparse_point(repo / "Source" / "a.txt", "one\n")


def _assert_file_reparse_points_reported(res: wc.CloneResult, dest: Path) -> None:
    assert res.errors == 0, res                                         # nothing was opened
    for rel in ("Saved/tagged.bin", "Source/a.txt"):
        assert rel in res.skipped, res.skipped
        assert any(rel in w and "0x00001234" in w and f"git checkout -- {rel}" in w for w in res.warnings), \
            res.warnings
    assert not os.path.lexists(dest / "Saved" / "tagged.bin")           # untracked: missing
    # tracked: the copied index matches HEAD, so read-tree -mu HEAD leaves it
    # deleted (measured, claunch-83xc9); the warning's remedy brings it back
    assert not os.path.lexists(dest / "Source" / "a.txt")
    assert git(dest, "status", "--porcelain", "--untracked-files=no") == "D Source/a.txt"
    git(dest, "checkout", "--", "Source/a.txt")
    assert links.classify(dest / "Source" / "a.txt") == links.FILE
    assert (dest / "Source" / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert (dest / "Binaries" / "Game.exe").is_file()                   # the rest was copied


@pytest.mark.skipif(not WINDOWS, reason="reparse points are Windows only")
@needs_engine
def test_engine_leaves_other_file_reparse_tags_uncopied(repo, gitmode):
    _source_with_file_reparse_points(repo)
    dest = gitmode / "wt" / "rp"
    res = create(repo, dest, wc.CloneSpec(allow_full_copy=True), branch="rp", cache_dir=gitmode / "engine-cache")
    assert res.method == "full_copy" and res.file_links == []
    _assert_file_reparse_points_reported(res, dest)


def test_cow_leaves_other_file_reparse_tags_uncopied(refs_root):
    repo = make_repo(refs_root / "Game")
    _source_with_file_reparse_points(repo)
    dest = refs_root / "wt-rp"
    res = create(repo, dest, wc.CloneSpec(), branch="rpcow", cache_dir=refs_root / "engine-cache")
    assert res.method == "cow" and res.file_links == []
    _assert_file_reparse_points_reported(res, dest)


def _source_with_a_file_symlink(repo: Path, outside: Path) -> Path:
    add_untracked(repo)
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "big.pak").write_text("target data\n", encoding="utf-8")
    link = repo / "Plugins" / "big.pak"
    _file_symlink(outside / "big.pak", link)
    return link


def _assert_file_symlink_recreated(res: wc.CloneResult, dest: Path, outside: Path) -> None:
    got = dest / "Plugins" / "big.pak"
    assert res.file_links == ["Plugins/big.pak"] and res.errors == 0
    assert links.classify(got) == links.FILE_LINK, links.classify(got)
    assert Path(os.path.realpath(got)) == (outside / "big.pak").resolve()
    links.remove_link(got)                                              # the new checkout's link goes ...
    assert (outside / "big.pak").read_text(encoding="utf-8") == "target data\n"  # ... the target stays


@pytest.mark.skipif(not WINDOWS, reason="the engine and its file-link listing are Windows only")
@needs_engine
def test_engine_recreates_a_file_symlink(repo, gitmode, tmp_path):
    outside = tmp_path / "Outside"
    _source_with_a_file_symlink(repo, outside)
    dest = gitmode / "wt" / "fl"
    res = create(repo, dest, wc.CloneSpec(allow_full_copy=True), branch="fl", cache_dir=gitmode / "engine-cache")
    _assert_file_symlink_recreated(res, dest, outside)


def test_cow_recreates_a_file_symlink(refs_root):
    repo = make_repo(refs_root / "Game")
    outside = refs_root / "Outside"
    _source_with_a_file_symlink(repo, outside)
    dest = refs_root / "wt-fl"
    res = create(repo, dest, wc.CloneSpec(), branch="flcow", cache_dir=refs_root / "engine-cache")
    assert res.method == "cow"
    _assert_file_symlink_recreated(res, dest, outside)


@pytest.mark.skipif(not WINDOWS, reason="reparse points are Windows only")
@needs_engine
def test_engine_reads_the_reparse_tag_past_max_path(tmp_path):
    """FindFirstFile gets the \\\\?\\ form: past 260 characters the tag is still
    read (a failed read would report a symlink as tag 0, not re-created)."""
    src = tmp_path / "src"
    deep = src
    while len(str(deep)) < 280:
        deep = deep / ("d" * 40)
    os.makedirs("\\\\?\\" + str(deep))
    target = Path("\\\\?\\" + str(deep / "tagged.bin"))
    _third_party_reparse_point(target)
    rep = engine.run(src, tmp_path / "dst", [], tmp_path / "req.json", cache_dir=tmp_path / "engine-cache")
    rel = deep.relative_to(src).as_posix() + "/tagged.bin"
    assert len(str(src / rel)) > 260
    assert rep.file_links == {rel: THIRD_PARTY_TAG} and rep.errors == 0
