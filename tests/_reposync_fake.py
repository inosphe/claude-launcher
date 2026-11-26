"""A stand-in for the git under ``claude_launcher.reposync`` (claunch-cyglq).

The Sync routes decide things -- which plan is shown, whether a push waits for
a card, whether a moved plan is refused, what the history line says -- from
what git reports. Those decisions are what most route tests check; git itself
is checked by the tests that keep real clones (``tests/test_reposync_*``, and
``reposync.plan``/``execute`` against real repositories). This fake answers
the git questions the routes ask from an in-memory model, so a decision test
does not start a git process per answer.

The model is a commit graph (each commit has at most one parent) shared by
one bare remote and any number of checkouts of it:

* :class:`FakeRemote` holds the remote's branches (``refs/heads/*`` there).
* :class:`FakeCheckout` is one clone: its local branches, its remote-tracking
  refs (what the last fetch left), its config.
* :func:`install` patches the reposync functions that start git -- the
  ``git``/``_ok`` primitives and the composite functions built on them that a
  route calls (``plan``, ``execute``, ``publish_branch``, ``receive_branch``,
  ``fetch``, ``remotes``, ``toplevel``, ``default_branch``, ``_counts``) --
  and returns the :class:`Fake`.

Every call the patched functions receive is appended to :attr:`Fake.calls`
as a tuple, in order (``("plan", repo, remote, branch, do_fetch)``,
``("git", cwd, *args)``...), so a test can assert which git operations a
route asked for and with what arguments, and that a refused request asked
for none. A git command the model does not know raises ``AssertionError``
naming it: a route that starts asking git something new fails loudly here
instead of reading an empty answer.

Other modules whose tests stand on reposync routes (``test_merge_ready``,
``test_window_borrow``) can reuse it; it imports nothing from them.
"""

from __future__ import annotations

import itertools
import os
from typing import Dict, List, Optional, Tuple

from claude_launcher import reposync

_seq = itertools.count(1)


def _sha() -> str:
    return f"{next(_seq):040x}"


def _key(path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


class Graph:
    """Commits by sha, each with at most one parent."""

    def __init__(self) -> None:
        self.parent: Dict[str, Optional[str]] = {}

    def commit(self, parent: Optional[str]) -> str:
        sha = _sha()
        self.parent[sha] = parent
        return sha

    def ancestry(self, sha: Optional[str]) -> List[str]:
        """``sha`` and its ancestors, newest first."""
        out = []
        while sha:
            out.append(sha)
            sha = self.parent.get(sha)
        return out

    def counts(self, left: str, right: str) -> Tuple[int, int]:
        """(commits only in ``left``, commits only in ``right``)."""
        a, b = set(self.ancestry(left)), set(self.ancestry(right))
        return len(a - b), len(b - a)

    def merge_base(self, left: str, right: str) -> str:
        theirs = set(self.ancestry(right))
        return next((c for c in self.ancestry(left) if c in theirs), "")

    def only_in(self, left: str, right: str) -> List[str]:
        """Commits of ``left`` that ``right`` lacks, oldest first."""
        theirs = set(self.ancestry(right))
        return [c for c in reversed(self.ancestry(left)) if c not in theirs]


class FakeRemote:
    def __init__(self, graph: Graph, url: str) -> None:
        self.graph = graph
        self.url = url
        self.heads: Dict[str, str] = {}


class FakeCheckout:
    def __init__(self, fake: "Fake", path: str, remote: FakeRemote, name: str) -> None:
        self.fake = fake
        self.path = path
        self.remote = remote
        self.remote_name = name
        self.heads: Dict[str, str] = dict(remote.heads)
        self.tracking: Dict[str, str] = dict(remote.heads)
        self.config: Dict[str, str] = {}

    def commit(self, branch: str = "master") -> str:
        """A new commit on the local ``branch`` (created at the current
        ``master`` tip when it does not exist yet)."""
        tip = self.heads.get(branch) or self.heads.get("master")
        self.heads[branch] = self.remote.graph.commit(tip)
        return self.heads[branch]

    def push(self, branch: str = "master") -> None:
        """What ``git push origin <branch>`` from this clone leaves (no
        call is recorded: this is a test's own setup, not the route's)."""
        self.remote.heads[branch] = self.heads[branch]
        self.tracking[branch] = self.heads[branch]

    def fetch(self) -> None:
        self.tracking = dict(self.remote.heads)

    def pull(self, branch: str = "master") -> None:
        """What ``git pull origin <branch>`` leaves when it fast-forwards."""
        self.fetch()
        self.heads[branch] = self.tracking[branch]


class Fake:
    def __init__(self) -> None:
        self.graph = Graph()
        self.calls: List[tuple] = []
        self.checkouts: Dict[str, FakeCheckout] = {}

    # ------------------------------------------------------------------ #
    # building the world
    # ------------------------------------------------------------------ #
    def remote(self, url: str) -> FakeRemote:
        remote = FakeRemote(self.graph, url)
        remote.heads["master"] = self.graph.commit(None)
        return remote

    def clone(self, remote: FakeRemote, path: str, name: str = "origin") -> FakeCheckout:
        os.makedirs(path, exist_ok=True)
        key = _key(path)
        checkout = FakeCheckout(self, key, remote, name)
        self.checkouts[key] = checkout
        return checkout

    def ran(self, name: str) -> List[tuple]:
        """The recorded calls of one kind (``"plan"``, ``"execute"``...)."""
        return [c for c in self.calls if c[0] == name]

    # ------------------------------------------------------------------ #
    # lookups
    # ------------------------------------------------------------------ #
    def at(self, path: str) -> FakeCheckout:
        key = _key(path)
        for root, checkout in self.checkouts.items():
            if key == root or key.startswith(root + os.sep):
                return checkout
        raise reposync.SyncError(f"not a git repository: {path}")

    def _of(self, repo: str, remote: str) -> FakeCheckout:
        checkout = self.at(repo)
        if remote != checkout.remote_name:
            raise reposync.SyncError(f"no remote named {remote!r}")
        return checkout

    # ------------------------------------------------------------------ #
    # the patched reposync functions
    # ------------------------------------------------------------------ #
    def toplevel(self, path: str) -> str:
        self.calls.append(("toplevel", path))
        return self.at(path).path

    def remotes(self, repo: str) -> Dict[str, str]:
        checkout = self.at(repo)
        return {checkout.remote_name: checkout.remote.url}

    def default_branch(self, repo: str, remote: str) -> str:
        return "master"

    def fetch(self, repo: str, remote: str) -> None:
        self.calls.append(("fetch", repo, remote))
        self._of(repo, remote).fetch()

    def counts(self, repo: str, left: str, right: str) -> Optional[Tuple[int, int]]:
        return self.graph.counts(left, right)

    def plan(self, repo: str, remote: str, branch: Optional[str] = None, *,
             do_fetch: bool = True) -> reposync.Plan:
        self.calls.append(("plan", repo, remote, branch, do_fetch))
        checkout = self._of(repo, remote)
        if do_fetch:
            self.fetch(repo, remote)
        branch = branch or "master"
        local = checkout.heads.get(branch)
        if not local:
            raise reposync.SyncError(f"no local branch {branch!r}")
        upstream = checkout.tracking.get(branch)
        if not upstream:
            raise reposync.SyncError(f"{remote} has no branch {branch!r} (fetched)")
        ahead, behind = self.graph.counts(local, upstream)
        action = (reposync.UP_TO_DATE if not ahead and not behind
                  else reposync.FAST_FORWARD if not ahead
                  else reposync.PUSH if not behind else reposync.REBASE)
        return reposync.Plan(
            repo=checkout.path, remote=remote, branch=branch, local=local,
            upstream=upstream, action=action, ahead=ahead, behind=behind,
            unpushed=self.graph.only_in(local, upstream), merges=[],
            checkout=checkout.path if branch == "master" else None,
        )

    def execute(self, p: reposync.Plan, *, scratch: str) -> reposync.Result:
        """A push, fast-forward or rebase-and-push of ``p``, refusing as
        ``reposync.execute`` does when a tip moved after the plan."""
        self.calls.append(("execute", p.repo, p.remote, p.branch, p.action, p.local, p.upstream))
        checkout = self._of(p.repo, p.remote)
        remote_tip = checkout.remote.heads.get(p.branch)
        if checkout.heads.get(p.branch) != p.local or remote_tip != p.upstream:
            raise reposync.SyncError(f"{p.branch} moved since the plan; nothing was pushed")
        new, rewritten = p.local, {}
        if p.action == reposync.FAST_FORWARD:
            new = p.upstream
        elif p.action == reposync.REBASE:
            new = p.upstream
            for old in self.graph.only_in(p.local, p.upstream):
                new = self.graph.commit(new)
                rewritten[old] = new
        checkout.heads[p.branch] = new
        if p.pushes:
            checkout.remote.heads[p.branch] = new
            checkout.tracking[p.branch] = new
        return reposync.Result(plan=p, new=new, pushed=p.pushes, rewritten=rewritten)

    def publish_branch(self, repo: str, remote: str, branch: str, machine: str, *,
                       force_with_lease: bool = False) -> str:
        self.calls.append(("publish", repo, remote, branch, machine, force_with_lease))
        checkout = self._of(repo, remote)
        sha = checkout.heads.get(branch)
        if not sha:
            raise reposync.SyncError(f"no local branch {branch!r}")
        ref = reposync.shared_ref(machine, branch)
        checkout.remote.heads[ref] = sha
        checkout.tracking[ref] = sha
        return ref

    def receive_branch(self, repo: str, remote: str, machine: str,
                       branch: str) -> Tuple[str, str]:
        self.calls.append(("receive", repo, remote, machine, branch))
        checkout = self._of(repo, remote)
        ref = reposync.shared_ref(machine, branch)
        sha = checkout.remote.heads.get(ref)
        if not sha:
            raise reposync.SyncError(f"git fetch {remote} {ref}: couldn't find remote ref {ref}")
        checkout.tracking[ref] = sha
        checkout.heads[ref] = sha
        return ref, sha

    def git(self, cwd: str, *args: str, check: bool = True,
            timeout: Optional[float] = None) -> str:
        self.calls.append(("git", cwd, *args))
        checkout = self.at(cwd)
        if args[:1] == ("config",):
            if args[1:2] == ("--get",):
                return checkout.config.get(args[2], "")
            checkout.config[args[1]] = args[2]
            return ""
        if args[:3] == ("rev-parse", "--verify", "-q"):
            ref = args[3]
            for prefix, refs in (("refs/heads/", checkout.heads),
                                 (f"refs/remotes/{checkout.remote_name}/", checkout.tracking)):
                if ref.startswith(prefix):
                    return refs.get(ref[len(prefix):], "")
            return ""
        if args == ("rev-parse", "--show-toplevel"):
            return checkout.path
        if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
            return os.path.join(checkout.path, ".git")
        if args[:1] == ("for-each-ref",):
            if args[-1] == "refs/heads" and "--format=%(refname:short)" in args \
                    and not any(a.startswith("--no-merged") for a in args):
                return "\n".join(sorted(checkout.heads))
            # shared and unmerged branches: the model publishes none it is not
            # told about, so these lists read empty
            return ""
        if args[:1] == ("merge-base",) and len(args) == 3:
            return self.graph.merge_base(args[1], args[2])
        if args == ("worktree", "list", "--porcelain"):
            head = checkout.heads.get("master", "")
            return f"worktree {checkout.path}\nHEAD {head}\nbranch refs/heads/master\n"
        raise AssertionError(f"the git fake has no answer for: git -C {cwd} {' '.join(args)}")

    def ok(self, cwd: str, *args: str, timeout: Optional[float] = None) -> bool:
        self.calls.append(("ok", cwd, *args))
        raise AssertionError(f"the git fake has no answer for: git -C {cwd} {' '.join(args)}")


def install(monkeypatch) -> Fake:
    """Patch reposync's git-running functions with a fresh :class:`Fake`."""
    fake = Fake()
    for name, fn in (
        ("git", fake.git), ("_ok", fake.ok), ("toplevel", fake.toplevel),
        ("remotes", fake.remotes), ("default_branch", fake.default_branch),
        ("fetch", fake.fetch), ("_counts", fake.counts), ("plan", fake.plan),
        ("execute", fake.execute), ("publish_branch", fake.publish_branch),
        ("receive_branch", fake.receive_branch),
    ):
        monkeypatch.setattr(reposync, name, fn)
    return fake
