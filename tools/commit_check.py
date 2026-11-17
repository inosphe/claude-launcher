"""Does this commit exist on the remote, at the ref it was named with?

In a remote formation (leader and worker on different machines) the two
sessions share no object store. A message that says "landed 1a7b9dd" or "rebase
onto master" assumes the reader has that commit and that "master" means the
same thing on both sides; neither holds across machines. The protocol
(``docs/remote-commit-protocol.md``, claunch-yq80p.7) therefore names every
commit that crosses a machine as a pair -- the full 40-hex SHA and the remote
ref that holds it, written ``<sha> @ <remote>/<ref>`` -- and both ends check
the pair before acting on it. This script is that check, in one command.

Receiving side (default): fetch ``<ref>`` from ``<remote>``, then

* ``git cat-file -e <sha>^{commit}`` must succeed, and
* ``--exact``: ``<remote>/<ref>`` must equal ``<sha>``;
  ``--contains``: ``<sha>`` must be an ancestor of (or equal to) ``<remote>/<ref>``;
* ``--parent-of <tip>`` (optional): ``<sha>`` must list ``<tip>`` among its
  parents -- the merge-notice check, where ``<sha>`` is the leader's merge
  commit and ``<tip>`` the worker's own branch tip.

Sending side (``--pushed``): ``git ls-remote <remote> refs/heads/<ref>`` must
print ``<sha>``. Run after the push and before the message goes out; nothing is
fetched, because the question is what the remote holds, not what this clone
holds.

Exit codes (the interface the workflow probes read):

* 0 -- confirmed. stdout: ``OK <sha> @ <remote>/<ref> (<mode>)``; that line is
  the acknowledgement, and it repeats the SHA the checker saw.
* 1 -- the SHA exists here, but the ref points elsewhere (or, with
  ``--parent-of``, the commit does not have that parent).
* 2 -- the SHA is not present after the fetch (or, with ``--pushed``, the ref
  is absent on the remote).
* 3 -- the fetch / ls-remote failed, so nothing could be checked.
* 4 -- the arguments are not a valid cross-machine reference (a short hash,
  ``HEAD``, a missing mode). Kept apart from 2 so that a typo is never
  reported as "the commit is missing".

On 1 and 2 stdout carries the reply line the protocol prescribes,
``NOT FOUND <sha> @ <remote>/<ref> (fetched <current sha or ->)``, followed by
one line saying which check failed. The script never substitutes a nearby
commit for the one named.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

# Every gate script under tools/ puts this checkout first; this one imports
# nothing from the package, but keeps the rule so a later import cannot
# silently resolve against an installed copy (tests/test_gates_run_this_checkout.py).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# The checks live in the package (claunch-u5ql1): ``claunch milestone`` runs
# them in a milestone's target repository, where this tools/ directory is not.
from claude_launcher.commit_ref import (  # noqa: E402
    BAD_ARGS, CONFIRMED, FETCH_FAILED, REF_ELSEWHERE, SHA_MISSING, _FULL_SHA,
    _git, _not_found, check_pushed, check_received, normalize_ref,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse would exit 2 = "missing"
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        sys.exit(BAD_ARGS)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _Parser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--remote", required=True)
    parser.add_argument("--ref", required=True, help="branch on the remote (name or refs/heads/<name>)")
    parser.add_argument("--sha", required=True, help="full 40-hex commit SHA")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--exact", action="store_true", help="receiver: the ref must equal the SHA")
    mode.add_argument("--contains", action="store_true", help="receiver: the ref must contain the SHA")
    mode.add_argument("--pushed", action="store_true", help="sender: ls-remote must show the SHA at the ref")
    parser.add_argument("--parent-of", metavar="TIP",
                        help="receiver: the SHA must list this full SHA among its parents")
    parser.add_argument("--repo", default=".", help="the clone to check in (default: cwd)")
    args = parser.parse_args(argv)

    sha = args.sha.strip().lower()
    if not _FULL_SHA.match(sha):
        parser.error(f"--sha must be a full 40-hex SHA, got {args.sha!r}")
    parent_of = None
    if args.parent_of is not None:
        if args.pushed:
            parser.error("--parent-of is a receiving-side check; it cannot be combined with --pushed")
        parent_of = args.parent_of.strip().lower()
        if not _FULL_SHA.match(parent_of):
            parser.error(f"--parent-of must be a full 40-hex SHA, got {args.parent_of!r}")
    ref = normalize_ref(args.ref)
    if ref is None:
        parser.error(f"--ref must name a branch on the remote, got {args.ref!r}")
    remote = args.remote.strip()
    if not remote or remote.startswith("-"):
        parser.error(f"--remote must name a remote, got {args.remote!r}")
    repo = Path(args.repo).resolve()

    if args.pushed:
        code, lines = check_pushed(repo, remote, ref, sha)
    else:
        code, lines = check_received(repo, remote, ref, sha, "exact" if args.exact else "contains", parent_of)
    stream = sys.stdout if code in (CONFIRMED, REF_ELSEWHERE, SHA_MISSING) else sys.stderr
    for line in lines:
        print(line, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
