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
    """Commits by sha, each with at most one parent, a subject and the
    ``Claunch-Session`` trailer when it was stamped. A later commit has a
    larger sha, which is also its commit-date order."""

    def __init__(self) -> None:
        self.parent: Dict[str, Optional[str]] = {}
        self.subject: Dict[str, str] = {}
        self.session: Dict[str, str] = {}

    def commit(self, parent: Optional[str], subject: str = "",
               session: Optional[str] = None) -> str:
        sha = _sha()
        self.parent[sha] = parent
        self.subject[sha] = subject or f"commit {int(sha, 16)}"
        if session:
            self.session[sha] = session
        return sha

    def date(self, sha: str) -> str:
        """An ISO commit date; later commits are later."""
        return f"2026-01-01T00:00:{int(sha, 16) % 60:02d}+00:00"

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
        #: set to a message to make every fetch from this remote fail
        self.fail: str = ""


class FakeCheckout:
    """One clone: local branches, remotes by name with the remote-tracking
    refs each last fetch left, and config. ``remote``/``remote_name``/
    ``tracking`` are the remote it was cloned from."""

    def __init__(self, fake: "Fake", path: str, remote: FakeRemote, name: str) -> None:
        self.fake = fake
        self.path = path
        self.remote = remote
        self.remote_name = name
        self.remotes: Dict[str, FakeRemote] = {name: remote}
        self.tracked: Dict[str, Dict[str, str]] = {name: dict(remote.heads)}
        self.heads: Dict[str, str] = dict(remote.heads)
        self.config: Dict[str, str] = {}

    @property
    def tracking(self) -> Dict[str, str]:
        return self.tracked[self.remote_name]

    def add_remote(self, name: str, remote: FakeRemote, *, fetch: bool = True) -> None:
        """``git remote add <name>`` (and ``git fetch <name>``)."""
        self.remotes[name] = remote
        self.tracked[name] = dict(remote.heads) if fetch else {}

    def commit(self, branch: str = "master", subject: str = "", *,
               session: Optional[str] = None, at: Optional[str] = None) -> str:
        """A new commit on the local ``branch``, created at ``at`` (default:
        the current ``master`` tip) when it does not exist yet."""
        tip = self.heads.get(branch) or at or self.heads.get("master")
        self.heads[branch] = self.remote.graph.commit(tip, subject, session)
        return self.heads[branch]

    def push(self, branch: str = "master", to: Optional[str] = None, *,
             ref: Optional[str] = None, sha: Optional[str] = None) -> None:
        """What ``git push <to> <sha or branch>:refs/heads/<ref or branch>``
        from this clone leaves (no call is recorded: this is a test's own
        setup, not the route's)."""
        to = to or self.remote_name
        sha = sha or self.heads[branch]
        self.remotes[to].heads[ref or branch] = sha
        self.tracked[to][ref or branch] = sha

    def fetch(self, name: Optional[str] = None) -> None:
        name = name or self.remote_name
        self.tracked[name] = dict(self.remotes[name].heads)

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
        remote.heads["master"] = self.graph.commit(None, "add base.txt")
        return remote

    def unreachable(self, url: str) -> FakeRemote:
        """A remote whose every fetch fails (a network URL in a test)."""
        remote = FakeRemote(self.graph, url)
        remote.fail = "could not resolve host"
        return remote

    def mirror(self, remote: FakeRemote, url: str) -> FakeRemote:
        """A second bare remote holding the same branches (``git clone --bare``)."""
        out = FakeRemote(self.graph, url)
        out.heads = dict(remote.heads)
        return out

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

    def _of(self, repo: str, remote: str) -> Tuple[FakeCheckout, FakeRemote, Dict[str, str]]:
        """The checkout at ``repo``, its remote ``remote`` and that remote's
        tracking refs."""
        checkout = self.at(repo)
        if remote not in checkout.remotes:
            raise reposync.SyncError(f"no remote named {remote!r}")
        return checkout, checkout.remotes[remote], checkout.tracked[remote]

    # ------------------------------------------------------------------ #
    # the patched reposync functions
    # ------------------------------------------------------------------ #
    def toplevel(self, path: str) -> str:
        self.calls.append(("toplevel", path))
        return self.at(path).path

    def common_dir(self, repo: str) -> Optional[str]:
        self.calls.append(("common_dir", repo))
        try:
            return os.path.join(self.at(repo).path, ".git")
        except reposync.SyncError:
            return None

    def remotes(self, repo: str) -> Dict[str, str]:
        return {name: r.url for name, r in self.at(repo).remotes.items()}

    def default_branch(self, repo: str, remote: str) -> str:
        return "master"

    def fetch(self, repo: str, remote: str) -> None:
        self.calls.append(("fetch", repo, remote))
        checkout, origin, _ = self._of(repo, remote)
        if origin.fail:
            raise reposync.SyncError(f"git fetch {remote}: {origin.fail}")
        checkout.fetch(remote)

    def counts(self, repo: str, left: str, right: str) -> Optional[Tuple[int, int]]:
        return self.graph.counts(left, right)

    def plan(self, repo: str, remote: str, branch: Optional[str] = None, *,
             do_fetch: bool = True) -> reposync.Plan:
        self.calls.append(("plan", repo, remote, branch, do_fetch))
        checkout, _, _ = self._of(repo, remote)
        if do_fetch:
            # through the module, as ``reposync.plan`` does, so a test that
            # replaces ``reposync.fetch`` sees the plan's fetch too
            reposync.fetch(repo, remote)
        tracking = checkout.tracked[remote]
        branch = branch or "master"
        local = checkout.heads.get(branch)
        if not local:
            raise reposync.SyncError(f"no local branch {branch!r}")
        upstream = tracking.get(branch)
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
        checkout, origin, tracking = self._of(p.repo, p.remote)
        remote_tip = origin.heads.get(p.branch)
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
            origin.heads[p.branch] = new
            tracking[p.branch] = new
        return reposync.Result(plan=p, new=new, pushed=p.pushes, rewritten=rewritten)

    def publish_branch(self, repo: str, remote: str, branch: str, machine: str, *,
                       force_with_lease: bool = False) -> str:
        self.calls.append(("publish", repo, remote, branch, machine, force_with_lease))
        checkout, origin, tracking = self._of(repo, remote)
        sha = checkout.heads.get(branch)
        if not sha:
            raise reposync.SyncError(f"no local branch {branch!r}")
        ref = reposync.shared_ref(machine, branch)
        origin.heads[ref] = sha
        tracking[ref] = sha
        return ref

    def receive_branch(self, repo: str, remote: str, machine: str,
                       branch: str) -> Tuple[str, str]:
        self.calls.append(("receive", repo, remote, machine, branch))
        checkout, origin, tracking = self._of(repo, remote)
        ref = reposync.shared_ref(machine, branch)
        sha = origin.heads.get(ref)
        if not sha:
            raise reposync.SyncError(f"git fetch {remote} {ref}: couldn't find remote ref {ref}")
        tracking[ref] = sha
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
            if ref.startswith("refs/heads/"):
                return checkout.heads.get(ref[len("refs/heads/"):], "")
            for name, refs in checkout.tracked.items():
                prefix = f"refs/remotes/{name}/"
                if ref.startswith(prefix):
                    return refs.get(ref[len(prefix):], "")
            return ""
        if args == ("rev-parse", "--show-toplevel"):
            return checkout.path
        if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
            return os.path.join(checkout.path, ".git")
        if args[:1] == ("for-each-ref",):
            return self._for_each_ref(checkout, args[1:])
        if args[:2] == ("rev-list", "--count") and len(args) == 3 and ".." in args[2]:
            base, _, tip = args[2].partition("..")
            return str(len(self.graph.only_in(tip, base)))
        if args[:3] == ("rev-list", "--left-right", "--count") and "..." in args[3]:
            left, _, right = args[3].partition("...")
            return "%d\t%d" % self.graph.counts(left, right)
        if args[:1] == ("merge-base",) and len(args) == 3:
            return self.graph.merge_base(args[1], args[2])
        if args == ("worktree", "list", "--porcelain"):
            head = checkout.heads.get("master", "")
            return f"worktree {checkout.path}\nHEAD {head}\nbranch refs/heads/master\n"
        raise AssertionError(f"the git fake has no answer for: git -C {cwd} {' '.join(args)}")

    def has(self, checkout: FakeCheckout, sha: str) -> bool:
        """Whether the clone holds ``sha``: reachable from one of its local
        branches or remote-tracking refs. A commit another clone made is
        not here until a fetch brings a ref to it."""
        tips = list(checkout.heads.values())
        for refs in checkout.tracked.values():
            tips.extend(refs.values())
        return any(sha in self.graph.ancestry(t) for t in tips)

    _SHARED = "--format=%(refname)%00%(objectname)%00%(committerdate:iso-strict)%00%(subject)"
    _UNMERGED = ("--format=%(refname:short)%00%(objectname)%00%(committerdate:iso-strict)%00"
                 "%(subject)%00%(trailers:key=Claunch-Session,valueonly,separator=%x2C)")

    def _for_each_ref(self, checkout: FakeCheckout, args: Tuple[str, ...]) -> str:
        """The four ref listings the Sync status reads: local branch names,
        local branches with their tips, the remote-tracking refs newest first
        (shared branches) and the local branches a base lacks (unmerged)."""
        g = self.graph
        newest = sorted(checkout.heads.items(), key=lambda kv: kv[1], reverse=True)
        if args == ("--format=%(refname:short)", "refs/heads"):
            return "\n".join(sorted(checkout.heads))
        if args == ("--format=%(refname)%00%(objectname)", "refs/heads"):
            return "\n".join(f"refs/heads/{n}\0{sha}" for n, sha in sorted(checkout.heads.items()))
        if (len(args) == 3 and args[0] == "--sort=-committerdate" and args[1] == self._SHARED
                and args[2].startswith("refs/remotes/")):
            name = args[2][len("refs/remotes/"):].rstrip("/")
            refs = sorted(checkout.tracked.get(name, {}).items(), key=lambda kv: kv[1], reverse=True)
            return "\n".join(f"refs/remotes/{name}/{n}\0{sha}\0{g.date(sha)}\0{g.subject[sha]}"
                             for n, sha in refs)
        if (len(args) == 4 and args[0] == "--sort=-committerdate"
                and args[1].startswith("--no-merged=") and args[2] == self._UNMERGED
                and args[3] == "refs/heads"):
            base = set(g.ancestry(args[1][len("--no-merged="):]))
            return "\n".join(
                f"{n}\0{sha}\0{g.date(sha)}\0{g.subject[sha]}\0{g.session.get(sha, '')}"
                for n, sha in newest if sha not in base)
        raise AssertionError(f"the git fake has no answer for: git for-each-ref {' '.join(args)}")

    def ok(self, cwd: str, *args: str, timeout: Optional[float] = None) -> bool:
        self.calls.append(("ok", cwd, *args))
        self.at(cwd)
        if args[:2] == ("merge-base", "--is-ancestor") and len(args) == 4:
            return args[2] in self.graph.ancestry(args[3])
        if args[:2] == ("cat-file", "-e") and args[2].endswith("^{commit}"):
            return self.has(self.at(cwd), args[2][:-len("^{commit}")])
        raise AssertionError(f"the git fake has no answer for: git -C {cwd} {' '.join(args)}")


def install(monkeypatch) -> Fake:
    """Patch reposync's git-running functions with a fresh :class:`Fake`.
    ``cflow.landing.common_dir`` (which repository a session's cwd is, for
    the sync agent's parent candidates) is answered from the same model."""
    from claude_launcher.cflow import landing

    fake = Fake()
    monkeypatch.setattr(landing, "common_dir", fake.common_dir)
    for name, fn in (
        ("git", fake.git), ("_ok", fake.ok), ("toplevel", fake.toplevel),
        ("remotes", fake.remotes), ("default_branch", fake.default_branch),
        ("fetch", fake.fetch), ("_counts", fake.counts), ("plan", fake.plan),
        ("execute", fake.execute), ("publish_branch", fake.publish_branch),
        ("receive_branch", fake.receive_branch),
    ):
        monkeypatch.setattr(reposync, name, fn)
    return fake
