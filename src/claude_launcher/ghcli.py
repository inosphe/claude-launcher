"""Is the GitHub CLI here, and is it signed in to the hosts this fleet pushes to?

``improv-worker-remote`` lands a round as a pull request, and the whole of
its remote step is three facts about the machine the daemon runs on: ``gh``
resolves on the daemon's PATH (a session's child is spawned with that same
environment, so a miss here is a miss in every worker), ``gh auth status``
succeeds for the host each repository's ``claunch.pr.remote`` points at, and
that config key is set at all. A worker that finds any of the three missing
stops and asks the user -- it cannot install a client or sit through an
interactive login. This module is the same three questions asked *before* a
worker is spawned, so the Settings page can show the answer and the user can
act on it once instead of once per blocked round.

Everything here is a read: no install, no login, no config write. The guide
it returns is the list of commands the user runs themselves, chosen from what
is actually missing -- a machine that has ``gh`` and is signed in to every
host it needs gets an empty guide, and a card with nothing to say.

Hosts are not guessed from ``origin``. A repository with two remotes (the
public mirror and the enterprise host is the common shape) says which one
lands its pull requests through ``git config claunch.pr.remote``; when that
key is unset every remote's host is listed with ``configured: false`` so the
user sees the choice they still have to make, and the guide spells the
``git config`` line for it -- with that repository's own path and a remote
name it actually has (``origin`` first), never a placeholder the reader has
to fill in (claunch-5xqhd).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from claude_launcher import request_context

#: The executable, resolved on the daemon's PATH (``shutil.which`` honours
#: PATHEXT, so ``gh.exe`` on Windows resolves from the bare name).
BINARY = "gh"

#: The git config keys ``improv-worker-remote`` reads; spelled once here and
#: once in the workflow's prose. A drift between the two is a worker asking
#: the user for a remote the card said was configured.
REMOTE_KEY = "claunch.pr.remote"
BASE_KEY = "claunch.pr.base"

#: Seconds a single ``gh``/``git`` call may take. ``gh auth status`` talks to
#: the host, and a host that is down must not hold the Settings page.
TIMEOUT = 8.0


def install_command(platform: Optional[str] = None) -> str:
    """The one-line install for this platform, as the guide prints it."""
    plat = platform or sys.platform
    if plat == "win32":
        return "winget install --id GitHub.cli"
    if plat == "darwin":
        return "brew install gh"
    return "https://github.com/cli/cli/blob/trunk/docs/install_linux.md"


def _run(
    argv: Sequence[str], cwd: Optional[str] = None, env: Optional[dict] = None
) -> Tuple[int, str, str]:
    """Run one command; a missing binary or a hang is a failure, not a crash."""
    try:
        proc = subprocess.run(
            list(argv), cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TIMEOUT, env=env,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {TIMEOUT:g}s: {' '.join(argv)}"
    except OSError as exc:
        return 126, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #
def client(which=shutil.which) -> dict:
    """Whether ``gh`` resolves, where, and which version."""
    path = which(BINARY)
    if not path:
        return {"installed": False, "path": None, "version": None}
    code, out, err = _run([path, "--version"])
    first = (out or err).strip().splitlines()
    line = first[0].strip() if first else ""
    if code != 0:
        return {
            "installed": True, "path": path, "version": line or None,
            "error": (err or out).strip() or f"gh --version exited {code}",
        }
    m = re.search(r"\bversion\s+(\S+)", line)
    return {"installed": True, "path": path, "version": m.group(1) if m else (line or None)}


# --------------------------------------------------------------------------- #
# the hosts
# --------------------------------------------------------------------------- #
_URL = re.compile(r"^([a-z][a-z0-9+.-]*)://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)(?:\.git)?/?$", re.I)
_SCP = re.compile(r"^(?:[^@/]+@)?([^:/]+):([^/].*?)(?:\.git)?/?$")


def parse_remote_url(url: str) -> Tuple[Optional[str], Optional[str]]:
    """``(host, owner/repo)`` from a remote URL in any of git's spellings.

    Returns ``(None, None)`` for a local path remote (``file://``, an
    absolute path, a Windows drive) -- there is no host to sign in to, and
    the card should not list one.
    """
    url = (url or "").strip()
    m = _URL.match(url)
    if m:
        scheme, host, path = m.group(1).lower(), m.group(2).lower(), m.group(3)
        if scheme == "file" or host == "localhost":
            return None, None
        return host, path
    if re.match(r"^[A-Za-z]:[\\/]", url) or url.startswith(("/", ".", "\\")):
        return None, None
    m = _SCP.match(url)
    if m:
        return m.group(1).lower(), m.group(2)
    return None, None


def _git(cwd: str, *args: str) -> Tuple[int, str]:
    code, out, _ = _run(["git", "-C", cwd, *args])
    return code, out.strip()


def repository_hosts(cwd: str) -> List[dict]:
    """The GitHub hosts one repository could open pull requests on.

    With ``claunch.pr.remote`` set, exactly that remote's host, marked
    ``configured``. Without it, every remote that has a host, none marked --
    the choice is the user's, and the guide says how to record it. A
    directory that is not a repository contributes nothing.
    """
    code, _ = _git(cwd, "rev-parse", "--is-inside-work-tree")
    if code != 0:
        return []
    _, chosen = _git(cwd, "config", "--get", REMOTE_KEY)
    _, base = _git(cwd, "config", "--get", BASE_KEY)
    code, listing = _git(cwd, "remote")
    if code != 0:
        return []
    remotes = [r.strip() for r in listing.splitlines() if r.strip()]
    # Every remote is resolved, not just the chosen one: the error row below
    # has to name a remote the fix could actually write, and that name is
    # only known from the ones that have a host (claunch-5xqhd).
    resolved: List[Tuple[str, str, Optional[str]]] = []
    for remote in remotes:
        _, url = _git(cwd, "remote", "get-url", remote)
        host, slug = parse_remote_url(url)
        if host:
            resolved.append((remote, host, slug))
    rows: List[dict] = [
        {
            "host": host, "remote": remote, "slug": slug,
            "configured": bool(chosen), "base": base or "master",
        }
        for remote, host, slug in resolved
        if not chosen or remote == chosen
    ]
    if chosen and not rows:
        # The key names a remote this repository does not have (renamed,
        # removed, or a local path): the worker fails on exactly this line,
        # so the card says it first.
        rows.append({
            "host": None, "remote": chosen, "slug": None,
            "configured": True, "base": base or "master",
            # the remotes a fix could name -- the ones with a GitHub host
            "remotes": [remote for remote, _host, _slug in resolved],
            "error": (
                f"{REMOTE_KEY} = {chosen!r}, but this repository has no GitHub "
                f"remote of that name (remotes: {', '.join(remotes) or 'none'})"
            ),
        })
    return rows


# A character a POSIX shell still acts on *inside double quotes*: `$` and a
# backtick expand there, `"` ends the word, and a backslash escapes the
# character after it (so `\$`, ``\ ``, `\"`, `\\`, and a backslash at the end,
# which would escape the closing quote). Only those paths need POSIX single
# quotes. `&` `;` `|` `<` `>` `( )` `'` and whitespace are literal inside
# double quotes, and cmd.exe reads double quotes while it reads nothing of
# single quotes -- so sending such a path to single quotes broke a path that
# used to work on Windows (claunch-5xqhd.2).
_SINGLE_QUOTE_SPECIAL = re.compile(r'[$`"]|\\["$`\\]|\\$')

# A bare word one of the shells would split or eat: whitespace and `& ; | < >`
# on sh, quotes ending the word, and an unquoted backslash escaping the
# character after it -- which a Windows path is made of. All of them are
# literal inside double quotes on sh and cmd alike, so double quotes are the
# form to reach for (claunch-5xqhd.2).
_NEEDS_DOUBLE_QUOTES = re.compile(r'[\s\\&;|<>()\']')


def _quote(path: str) -> str:
    """One path as a single shell word.

    A path the shell would leave alone is printed as it is. One with
    whitespace or a backslash gets double quotes -- the one form sh and cmd
    read the same way. A path holding a character that still expands inside
    double quotes gets POSIX single quotes instead: nothing there expands,
    and an embedded ``'`` becomes ``'\\''`` (close, an escaped quote, reopen).
    cmd.exe does not read single quotes, so such a path stays broken there;
    those characters are shell syntax, and a Windows reader pasting an
    ordinary drive path never meets them (claunch-5xqhd.2).
    """
    path = str(path or "")
    if _SINGLE_QUOTE_SPECIAL.search(path):
        return "'" + path.replace("'", "'\\''") + "'"
    return f'"{path}"' if _NEEDS_DOUBLE_QUOTES.search(path) else path


def _suggest_remote(names: Iterable[str]) -> Optional[str]:
    """Which remote the guide should name for ``claunch.pr.remote``.

    ``origin`` when the repository has one -- the remote a worker and the
    operator both reach for -- else the first name ``git remote`` lists.
    The guide used to print ``<remote name>`` and left the reader to work
    out which of their remotes the fleet lands through (claunch-5xqhd).
    """
    names = [n for n in names if n]
    if "origin" in names:
        return "origin"
    return names[0] if names else None


def pr_hint(rows: List[dict], path: str) -> dict:
    """What one repository's pull-request remote needs, in the words the
    user acts on.

    ``command`` is the ``git config`` line for this repository, spelled with
    its own path and remote name -- ``None`` when nothing is missing. A
    repository whose ``claunch.pr.remote`` names a missing or local remote
    is as unconfigured as one with no key at all: the worker stops on the
    same line either way. ``error`` carries the reason the key is unusable.
    """
    existing: List[str] = [r["remote"] for r in rows if not r.get("error")]
    if not existing:
        for r in rows:
            existing.extend(r.get("remotes") or [])
    errored = next((r for r in rows if r.get("error")), None)
    configured = errored is None and any(r.get("configured") for r in rows)
    suggest = None if configured else _suggest_remote(existing)
    if configured:
        command = None
    elif suggest:
        command = f"git -C {_quote(path)} config {REMOTE_KEY} {suggest}"
    else:
        # nothing here has a GitHub host: the honest next step is reading
        # what the repository does have, not naming a remote that is not there
        command = f"git -C {_quote(path)} remote -v"
    return {
        "configured": configured,
        "remote": next(
            (r["remote"] for r in rows
             if r.get("configured") and not r.get("error")), None),
        "suggest": suggest,
        "command": command,
        "remotes": existing,
        "error": (errored or {}).get("error"),
        "path": str(path),
    }


def pr_note(hint: dict) -> str:
    """The line under a hint's command: which remotes the name could have
    been, and the other key a worker reads."""
    names = hint.get("remotes") or []
    if not names:
        note = ("No remote of this repository has a GitHub host, so there is "
                f"no name to write yet -- `git -C {_quote(hint.get('path'))} "
                "remote -v` lists the remotes it has.")
    elif len(names) == 1:
        note = f"{names[0]} is the only remote here with a GitHub host."
    else:
        note = (f"GitHub remotes here: {', '.join(names)}. The line names "
                f"{hint['suggest']}; put another in its place when that is the "
                "one your pull requests go to.")
    return note + f" Set {BASE_KEY} too when the base branch is not master."


_ACCOUNT = re.compile(r"[Ll]ogged in to \S+ (?:account|as) (\S+)")


def auth_status(gh_path: str, host: str) -> dict:
    """``gh auth status --hostname <host>``, read for the two things that
    matter: did it succeed, and as whom."""
    env = request_context.environ()
    env.setdefault("GH_NO_UPDATE_NOTIFIER", "1")
    env.setdefault("NO_COLOR", "1")
    code, out, err = _run([gh_path, "auth", "status", "--hostname", host], env=env)
    text = "\n".join(s for s in (out, err) if s).strip()
    m = _ACCOUNT.search(text)
    account = m.group(1).rstrip(".") if m else None
    # gh prints one verdict line per host, decorated with a check or a cross;
    # keep the line that names the host, without the decoration.
    lines = [ln.strip().lstrip("✓✗X- ").strip() for ln in text.splitlines() if ln.strip()]
    detail = next((ln for ln in lines if host in ln), lines[0] if lines else "")
    return {"authenticated": code == 0, "account": account, "detail": detail[:300]}


# --------------------------------------------------------------------------- #
# the whole answer
# --------------------------------------------------------------------------- #
def token_env_set() -> bool:
    """Whether a non-interactive token is in the daemon's environment. Only
    the fact; the value never leaves the process."""
    return bool(request_context.getenv("GH_ENTERPRISE_TOKEN") or request_context.getenv("GH_TOKEN"))


def status(
    repositories: Iterable[Tuple[str, str]],
    *,
    which=shutil.which,
    auth=auth_status,
    hosts_of=repository_hosts,
    platform: Optional[str] = None,
) -> dict:
    """The card's whole payload.

    ``repositories`` is ``(label, path)`` pairs -- the registered workspaces
    and the daemon's own directory, which is what the create form offers.
    The three probes are injectable so the tests can describe a machine
    without having one.
    """
    cli = client(which)
    repos: List[dict] = []
    by_host: Dict[str, dict] = {}
    unconfigured: List[Tuple[str, dict]] = []
    broken: List[Tuple[str, dict, dict]] = []
    for label, path in repositories:
        rows = hosts_of(path)
        if not rows:
            continue
        hint = pr_hint(rows, path)
        repos.append({"name": label, "path": path, "remotes": rows, "pr": hint})
        if not any(r.get("configured") for r in rows):
            unconfigured.append((label, hint))
        for r in rows:
            if r.get("error"):
                broken.append((label, r, hint))
                continue
            entry = by_host.setdefault(r["host"], {"host": r["host"], "repositories": []})
            entry["repositories"].append(label)
    hosts: List[dict] = []
    for host, entry in sorted(by_host.items()):
        if cli["installed"]:
            entry.update(auth(cli["path"], host))
        else:
            entry.update({"authenticated": False, "account": None,
                          "detail": "gh is not installed"})
        hosts.append(entry)

    guide: List[dict] = []
    if not cli["installed"]:
        guide.append({
            "why": "gh is not on the daemon's PATH, so every improv-worker-remote "
                   "round stops at remote-setup until it is.",
            "run": install_command(platform),
            "note": "Restart the daemon afterwards so its PATH sees the new binary.",
        })
    for h in hosts:
        if h["authenticated"] or not cli["installed"]:
            # a login guide before the install guide is noise: gh is what
            # does the logging in
            continue
        guide.append({
            "why": f"{h['host']}: not signed in ({h['detail'] or 'no session'}).",
            "run": f"gh auth login --hostname {h['host']}",
            "note": "Interactive, once, in your own shell. For a daemon that runs "
                    "unattended, GH_ENTERPRISE_TOKEN (GH_TOKEN for github.com) in "
                    "its environment does the same without a prompt.",
        })
    for label, hint in unconfigured:
        guide.append({
            "why": f"{label}: {REMOTE_KEY} is unset, so a remote worker there has to "
                   "ask which remote its pull requests go to.",
            "run": hint["command"],
            "note": pr_note(hint),
        })
    for label, row, hint in broken:
        guide.append({
            "why": f"{label}: {row['error']}",
            "run": hint["command"],
            "note": pr_note(hint),
        })
    ready = (
        cli["installed"] and bool(hosts)
        and all(h["authenticated"] for h in hosts)
        and not unconfigured and not broken
    )
    return {
        "client": cli,
        "platform": platform or sys.platform,
        "token_env": token_env_set(),
        "hosts": hosts,
        "repositories": repos,
        "guide": guide,
        "ready": ready,
    }


def daemon_repositories() -> List[Tuple[str, str]]:
    """What the daemon itself would list: its own directory (the create
    form's only offer when nothing is registered) and the registered
    workspaces that exist right now."""
    from . import workspaces

    seen: Dict[str, str] = {}
    own = str(Path(request_context.cwd()).resolve())
    seen[own] = "(daemon directory)"
    for w in workspaces.list_all():
        key = str(Path(w.path).resolve())
        if key not in seen and w.exists():
            seen[key] = w.name
    return [(label, path) for path, label in seen.items()]
