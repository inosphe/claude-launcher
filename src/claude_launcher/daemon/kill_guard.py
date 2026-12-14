"""Kill guard: a managed session's ``pkill`` / ``killall`` runs only after a dry run.

On 2026-12-14 17:33:54 a session ran ``pkill -f "python3 -"`` to clean up after the
session memory watch had ended its process. The pattern matched the daemon's own
command line (``.../bin/python3 -m claude_launcher.daemon``) and the daemon ended
(claunch-mcd89). Killing by pattern reaches processes the session never saw.

The rule, per command that kills by pattern:

1. First call: the guard runs the same match with ``pgrep -a`` itself (the dry run),
   denies the call and shows what matched. The pattern and the matched pids are
   recorded for the session.
2. The same command again within :data:`TTL` seconds is allowed when every process it
   matches now was in the dry run. A process that was not shown means a new dry run.
3. A match on the daemon, the PTY host or a session harness under the PTY host is
   always denied, dry run or not: those end every session.

Like :mod:`window_guard` it is a PreToolUse hook on ``Bash`` (``harness`` carries
:data:`HOOK_COMMAND`); the switch is the daemon config key ``kill_guard``; every
failure allows the call (fail-open). It reads the command text only: a ``pkill`` in a
script file, an alias or ``kill $(pgrep ...)`` is not seen (:data:`LIMITS`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from typing import Dict, List, Optional, Set, Tuple

from . import paths, window_guard

CONFIG_KEY = "kill_guard"
HISTORY = "kill-guard-dry-runs.jsonl"
HISTORY_KEEP = 20
HISTORY_TRIM_BYTES = 64 * 1024
#: Seconds a dry run stays good for the same command.
TTL = 600
#: Lines of matches shown in the reason.
SHOW = 30
DRY_RUN_TIMEOUT = 5

LIMITS = ("명령 텍스트만 읽으므로 스크립트 파일·alias·변수 치환 안의 pkill, kill $(pgrep ...) 형태는 "
          "잡지 못한다. 세션이 일치 목록을 확인하도록 유도하는 장치이며 보안 경계가 아니다.")

TOOLS = {"pkill", "killall"}

#: pkill options that take an argument and are pgrep's too (kept for the dry run).
_PKILL_ARG_SHARED = {"-g", "-G", "-P", "-s", "-t", "-u", "-U", "-F", "--pgroup", "--group",
                     "--parent", "--session", "--terminal", "--euid", "--uid", "--pidfile",
                     "-O", "--older", "-r", "--runstates", "--ns", "--nslist", "--cgroup", "--env"}
#: pkill-only options with an argument (dropped for the dry run).
_PKILL_ARG_OWN = {"--signal", "-q", "--queue"}
#: pkill-only flags, and ``-c`` (a count, not a listing): dropped.
_PKILL_FLAG_OWN = {"-e", "--echo", "-H", "--require-handler", "-c", "--count"}
#: POSIX signal names as procps pkill and psmisc killall accept them. A fixed list, not
#: the ``signal`` module: Python on Windows has no SIGKILL, SIGHUP ... and the reading
#: of a command must not depend on where the guard runs.
_SIGNAL_NAMES = {
    "HUP", "INT", "QUIT", "ILL", "TRAP", "ABRT", "IOT", "BUS", "FPE", "KILL", "USR1", "SEGV",
    "USR2", "PIPE", "ALRM", "TERM", "STKFLT", "CHLD", "CLD", "CONT", "STOP", "TSTP", "TTIN",
    "TTOU", "URG", "XCPU", "XFSZ", "VTALRM", "PROF", "WINCH", "IO", "POLL", "PWR", "SYS",
    "RTMIN", "RTMAX",
}


def _is_signal(tok: str) -> bool:
    """``-9``, ``-KILL``, ``-SIGKILL``, ``-RTMIN+3``: a signal option, not ``-P``/``-A``."""
    if not tok.startswith("-") or tok.startswith("--"):
        return False
    name = tok[1:]
    if name.isdigit():
        return True
    name = name[3:] if name.startswith("SIG") else name
    return re.sub(r"[+-]\d+$", "", name) in _SIGNAL_NAMES

#: killall options with an argument.
_KILLALL_ARG = {"-s", "--signal", "-u", "--user", "-o", "--older-than", "-y", "--younger-than",
                "-n", "--ns", "-Z", "--context"}


# ---- finding the kill commands ------------------------------------------------------------- #
def _commands(command: str, depth: int = 0) -> List[List[str]]:
    """The ``pkill``/``killall`` segments of ``command`` (unwrapped argv), also inside
    ``bash -c`` and ``$(...)``."""
    if not isinstance(command, str) or not command.strip() or depth > window_guard.DEPTH:
        return []
    words = window_guard._lex(command)
    if words is None:
        return []
    out: List[List[str]] = []
    for segment in window_guard._segments(words):
        toks = window_guard._unwrap(segment)
        inner = window_guard._shell_c(toks)
        if inner is not None:
            out += _commands(inner, depth + 1)
        elif toks and os.path.basename(toks[0]) in TOOLS:
            out.append([os.path.basename(toks[0])] + _without_redirects(toks[1:]))
    if "$(" in command or "`" in command:
        for a, b in window_guard.vm_guard._SUBST.findall(command):
            out += _commands(a or b, depth + 1)
    return out


def _without_redirects(toks: List[str]) -> List[str]:
    """``toks`` less ``2>/dev/null``, ``>out``, ``2>&1``: the lexer splits them into
    ``2``, ``>``, ``/dev/null`` (an fd number, the operator, its target)."""
    out: List[str] = []
    skip = False
    for tok in toks:
        if skip:
            skip = False
            continue
        if tok[:1] in "<>":
            if out and out[-1].isdigit():
                out.pop()
            skip = True
            continue
        out.append(tok)
    return out


def _pkill_dry(args: List[str]) -> List[str]:
    """``pgrep`` argv matching what ``pkill args`` would signal."""
    out = ["pgrep", "-a"]
    rest = list(args)
    while rest:
        tok, rest = rest[0], rest[1:]
        if tok == "--":
            out += ["--"] + rest
            break
        if tok in _PKILL_ARG_OWN:
            rest = rest[1:]
        elif tok.startswith("--signal=") or tok.startswith("--queue=") or tok in _PKILL_FLAG_OWN:
            continue
        elif _is_signal(tok):
            continue
        elif tok in _PKILL_ARG_SHARED:
            out += [tok] + rest[:1]
            rest = rest[1:]
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            flags = "".join(ch for ch in tok[1:] if ch not in "eHc")   # see _PKILL_FLAG_OWN
            if flags:
                out.append("-" + flags)
        else:
            out.append(tok)
    return out


def _killall_dry(args: List[str]) -> List[List[str]]:
    """``pgrep`` argvs (one per name) matching what ``killall args`` would signal."""
    regex = False
    common: List[str] = []
    names: List[str] = []
    rest = list(args)
    while rest:
        tok, rest = rest[0], rest[1:]
        if tok in ("-u", "--user"):
            common += ["-u"] + rest[:1]
            rest = rest[1:]
        elif tok.startswith("--user="):
            common += ["-u", tok.split("=", 1)[1]]
        elif tok in _KILLALL_ARG:
            rest = rest[1:]
        elif tok in ("-r", "--regexp"):
            regex = True
        elif tok in ("-I", "--ignore-case"):
            common.append("-i")
        elif tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            regex = regex or ("r" in tok[1:] and not _is_signal(tok))
        elif tok.startswith("--"):
            continue
        else:
            names.append(tok)
    return [["pgrep", "-a"] + common + ([] if regex else ["-x"]) + ["--", name] for name in names]


def dry_runs(argv: List[str]) -> List[List[str]]:
    """The ``pgrep`` commands that list what ``argv`` (a pkill/killall segment) matches."""
    if argv[0] == "pkill":
        return [_pkill_dry(argv[1:])]
    return _killall_dry(argv[1:])


def matches(argv: List[str], run=subprocess.run) -> Optional[Dict[int, str]]:
    """pid -> command line of what ``argv`` matches now; None when it cannot tell."""
    found: Dict[int, str] = {}
    for cmd in dry_runs(argv):
        try:
            res = run(cmd, capture_output=True, text=True, timeout=DRY_RUN_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode not in (0, 1):                 # 2: syntax, 3: fatal
            return None
        for line in res.stdout.splitlines():
            pid, _, rest = line.strip().partition(" ")
            if pid.isdigit():
                found[int(pid)] = rest
    found.pop(os.getpid(), None)        # this hook and the shell that runs it: gone by
    found.pop(os.getppid(), None)       # the retry, they would make every retry "new"
    return found


# ---- what is never killed by pattern ------------------------------------------------------- #
def _read_pid(path) -> Optional[int]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _children(pid: int) -> Set[int]:
    try:
        text = open(f"/proc/{pid}/task/{pid}/children", encoding="utf-8").read()
    except OSError:
        return set()
    return {int(p) for p in text.split() if p.isdigit()}


def protected() -> Dict[int, str]:
    """pid -> what it is: the daemon, the PTY host and the harnesses under it."""
    from . import runtime_state

    out: Dict[int, str] = {}
    doc = runtime_state.read_daemon_json() or {}
    if isinstance(doc.get("pid"), int):
        out[doc["pid"]] = "claunch daemon"
    host = _read_pid(paths.ptyhost_dir() / "ptyhost.pid")
    if host:
        out[host] = "claunch PTY host"
        for child in _children(host):
            out.setdefault(child, "session harness (PTY host child)")
    return out


# ---- the dry-run record -------------------------------------------------------------------- #
def key(argv: List[str]) -> str:
    return hashlib.sha256("\0".join(argv).encode("utf-8")).hexdigest()[:16]


def record(name: str, argv: List[str], pids: Set[int], now: float) -> None:
    path = paths.session_dir(name) / HISTORY
    try:
        if path.exists() and path.stat().st_size > HISTORY_TRIM_BYTES:
            lines = path.read_text(encoding="utf-8").splitlines()[-HISTORY_KEEP:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now, "key": key(argv), "command": shlex.join(argv)[:200],
                                 "pids": sorted(pids)}) + "\n")
    except OSError:
        pass


def shown(name: str, argv: List[str], now: float) -> Optional[Set[int]]:
    """The pids of the newest dry run of ``argv`` within :data:`TTL`, or None."""
    try:
        lines = (paths.session_dir(name) / HISTORY).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    want = key(argv)
    for line in reversed(lines[-HISTORY_KEEP:]):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("key") == want:
            if now - float(row.get("at") or 0) > TTL:
                return None
            return {int(p) for p in row.get("pids") or []}
    return None


# ---- the decision -------------------------------------------------------------------------- #
def _listing(found: Dict[int, str]) -> str:
    if not found:
        return "    (일치하는 프로세스 없음)"
    lines = [f"    {pid} {cmd[:160]}" for pid, cmd in sorted(found.items())[:SHOW]]
    if len(found) > SHOW:
        lines.append(f"    ... 외 {len(found) - SHOW}개")
    return "\n".join(lines)


def message_protected(argv: List[str], hits: Dict[int, Tuple[str, str]]) -> str:
    rows = "\n".join(f"    {pid} [{what}] {cmd[:160]}" for pid, (what, cmd) in sorted(hits.items()))
    return (
        f"kill 가드: `{shlex.join(argv)}`의 패턴이 claunch의 핵심 프로세스와 일치합니다. 이 명령은 실행하지 "
        "않습니다. 이 프로세스가 종료되면 모든 세션이 함께 종료됩니다. 2026-12-14에 "
        "`pkill -f \"python3 -\"`가 데몬 명령줄(`.../bin/python3 -m claude_launcher.daemon`)과 일치해 "
        f"데몬이 종료되었습니다.\n\n{rows}\n\n"
        "종료할 프로세스는 `ps`로 pid를 확인한 뒤 `kill <pid>`로 지정해 종료하십시오."
    )


def message_dry_run(argv: List[str], found: Dict[int, str], new: bool) -> str:
    head = ("kill 가드: 이 명령이 지금 일치하는 프로세스 중에 앞선 dry run 목록에 없던 것이 있습니다. "
            if new else
            "kill 가드: 패턴으로 프로세스를 종료하는 명령은 먼저 dry run 목록을 확인해야 합니다. ")
    return (
        head + f"`{shlex.join(argv)}`가 지금 일치하는 프로세스입니다(가드가 `pgrep -a`로 확인).\n\n"
        f"{_listing(found)}\n\n"
        f"모두 종료해도 되는 프로세스이면 같은 명령을 {TTL // 60}분 안에 다시 실행하십시오. 그때 일치하는 "
        "프로세스가 이 목록 안에 있으면 실행됩니다. 다른 세션의 프로세스가 섞여 있으면 패턴 대신 "
        "`kill <pid>`로 대상만 종료하십시오."
    )


def _config() -> dict:
    from .. import store
    return store.daemon_config()


def decide(payload, env=None, config=None, now=None, run=subprocess.run,
           guarded=None) -> Optional[dict]:
    """What the PreToolUse hook prints for ``payload``, or None to allow. Never raises."""
    try:
        env = os.environ if env is None else env
        session = env.get("CLAUNCH_SESSION") or ""
        if not session or not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
            return None
        argvs = _commands((payload.get("tool_input") or {}).get("command"))
        if not argvs:
            return None
        cfg = _config() if config is None else config
        if not cfg.get(CONFIG_KEY, True):
            return None
        now = time.time() if now is None else now
        guarded = protected() if guarded is None else guarded
        pending: List[Tuple[List[str], Dict[int, str], bool]] = []
        for argv in argvs:
            found = matches(argv, run=run)
            if found is None:
                continue                                  # cannot tell: allow (fail-open)
            hits = {pid: (guarded[pid], cmd) for pid, cmd in found.items() if pid in guarded}
            if hits:
                return _deny(message_protected(argv, hits))
            before = shown(session, argv, now)
            if before is not None and set(found) <= before:
                continue
            pending.append((argv, found, before is not None))
        if not pending:
            return None
        for argv, found, _ in pending:
            record(session, argv, set(found), now)
        return _deny("\n\n".join(message_dry_run(a, f, n) for a, f, n in pending))
    except Exception:  # noqa: BLE001 - fail-open
        return None


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


#: ``case`` patterns over the raw payload JSON: the two command names.
PREFILTER = "*pkill*|*killall*"

#: ``command`` of the hook: builtins only until a name matches.
HOOK_COMMAND = (
    'if [ -n "$CLAUNCH_SESSION" ]; then p=$(cat); case "$p" in ' + PREFILTER + ') '
    'printf \'%s\' "$p" | claunch window kill-guard;; esac; fi'
)
