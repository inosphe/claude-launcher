"""Window guard: refuse a non-pytest test runner started outside the machine's
test window, in a managed session.

pytest takes the window itself (``pytest_window_plugin.py``); ``npm test``,
``node --test``, playwright, vitest, cargo/go test and the like do not unless the
agent wraps them in ``claunch window run``. On 2026-11-17 one session ran five
node+chromium suites side by side outside the window, the machine swapped and the
daemon froze. Advisory text had not stopped it, so this is a PreToolUse hook.

Like :mod:`vm_guard` the module is harness-neutral and the adapter is thin:

* Claude Code: ``harness.REBRIEF_HOOK_SETTINGS`` carries :data:`HOOK_COMMAND` on
  ``Bash``. The shell part starts nothing unless ``$CLAUNCH_SESSION`` is set,
  ``$CLAUNCH_WINDOW_GRANT_ID`` is empty and the payload text contains a runner
  word (a ``case`` match, no extra process). Only then ``claunch window guard``
  reads the payload and calls :func:`hook_response`.
* The switch is the daemon config key ``window_guard`` (default on), read in the
  Python stage only, i.e. only for the few calls that pass the prefilter.
* Every failure allows the call (fail-open). It is a nudge, not a security
  boundary: see :data:`LIMITS`.

The command parser is quote-aware (``shlex`` with punctuation characters), so
``claunch window run -- bash -c "cd web && npm test"`` is one segment whose
inner command is covered by the window; :mod:`vm_guard` splits on operators
inside quotes and would read the inner ``npm test`` as a segment of its own.
The wrapper/option skipping is :func:`vm_guard._skip_options`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from typing import Dict, List, Optional, Tuple

from . import paths, vm_guard

HISTORY = "window-guard-blocks.jsonl"
HISTORY_KEEP = 20
HISTORY_TRIM_BYTES = 64 * 1024
CONFIG_KEY = "window_guard"
DEPTH = 4

LIMITS = ("접두 규칙이므로 스크립트 파일·alias·변수 치환·Makefile 등으로 감싼 러너는 잡지 못한다. "
          "세션이 테스트 창을 쓰도록 유도하는 장치이며 보안 경계가 아니다.")

GRANT_ENV = "CLAUNCH_WINDOW_GRANT_ID"
WORKERS_ENV = "CLAUNCH_WINDOW_ADVISORY_N"

#: Words that put another command after them, with the options that take an
#: argument (short letters, long names). ``timeout`` also takes a duration.
_OPT_ARGS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    **vm_guard._OPT_ARGS,
    "timeout": ("sk", ("--signal", "--kill-after")),
    "setsid": ("", ()),
    "stdbuf": ("ioe", ("--input", "--output", "--error")),
    "ionice": ("cnp", ("--class", "--classdata", "--pid")),
    "xvfb-run": ("nsfe", ("--server-num", "--server-args", "--auth-file", "--error-file")),
}
WRAPPERS = set(vm_guard.WRAPPERS) | {"timeout", "setsid", "stdbuf", "ionice", "xvfb-run"}
#: Shell words that may lead a segment and are not the command.
_KEYWORDS = {"{", "}", "!", "then", "do", "else", "elif", "if", "while", "until"}
_OPERATORS = {";", ";;", "&", "&&", "|", "||", "|&", "(", ")"}

#: The runners matched by name alone (any arguments).
_NAMED = {"vitest", "jest", "mocha", "ctest"}
#: Package managers: ``test``, ``run test*``, a script named ``test*`` (pnpm/yarn/bun
#: run scripts by name) or a named runner as the script.
_PMS = {"npm", "pnpm", "yarn", "bun"}
_PM_OPT_ARGS = {"--prefix", "-C", "--dir", "--filter", "-F", "-w", "--workspace", "--cwd", "--loglevel"}
_PM_EXEC = {"exec", "dlx", "x"}
_NPX = {"npx", "pnpx", "bunx"}
_NPX_OPT_ARGS = {"-p", "--package", "-c", "--call"}
#: ``<tool> test`` (first positional is ``test``).
_SUBCOMMAND_TEST = {"cargo", "go", "dotnet", "deno", "playwright"}
#: Runtimes that run the test runner with ``--test``.
_TEST_FLAG = {"node", "tsx"}
_NODE_OPT_ARGS = {"--import", "-r", "--require", "--loader", "--experimental-loader", "--env-file",
                  "--test-reporter", "--test-reporter-destination", "--test-name-pattern",
                  "--test-concurrency", "--test-timeout", "--conditions", "-C"}


# ---- parsing ------------------------------------------------------------------------------ #
def _lex(command: str) -> Optional[List[str]]:
    """Shell words and operators of ``command``, quotes kept together; None when it
    does not parse (an unclosed quote)."""
    text = command.replace("\\\n", " ").replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _segments(words: List[str]) -> List[List[str]]:
    out: List[List[str]] = [[]]
    for word in words:
        if word in _OPERATORS:
            out.append([])
        else:
            out[-1].append(word)
    return [seg for seg in out if seg]


def _unwrap(toks: List[str]) -> List[str]:
    """Drop leading assignments, shell keywords and wrapper words with their options
    (``FOO=1 timeout -k 5 60 nohup nice -n 5 npm test`` reads as ``npm test``)."""
    while toks:
        head = os.path.basename(toks[0])
        if vm_guard._ASSIGN.match(toks[0]) or toks[0] in _KEYWORDS:
            toks = toks[1:]
        elif head in WRAPPERS:
            toks, split = vm_guard._skip_options(head, toks[1:], _OPT_ARGS)
            if head == "timeout" and toks:
                toks = toks[1:]                   # the duration
            if split:                             # `env -S 'npm test'`
                toks = (_lex(" ".join(split)) or []) + toks
        else:
            break
    return toks


def _positionals(toks: List[str], opt_args) -> List[str]:
    """The words after the options of ``toks[0]``; an option in ``opt_args`` eats the next word."""
    out: List[str] = []
    rest = toks[1:]
    while rest:
        tok = rest[0]
        rest = rest[1:]
        if tok == "--":
            out.extend(rest)
            break
        if tok.startswith("-") and len(tok) > 1 or tok.startswith("+"):
            if tok in opt_args and rest:
                rest = rest[1:]
            continue
        out.append(tok)
        out.extend(rest)
        break
    return out


def _has_test_flag(toks: List[str]) -> bool:
    """``node [options] --test`` (before the script; after it the flag is the script's)."""
    rest = toks[1:]
    while rest:
        tok = rest[0]
        rest = rest[1:]
        if tok == "--test":
            return True
        if not tok.startswith("-"):
            return False
        if tok in _NODE_OPT_ARGS and rest:
            rest = rest[1:]
    return False


def _runner(toks: List[str], depth: int = 0) -> Optional[str]:
    """The rule that ``toks`` (an unwrapped segment) starts a test runner with, or None."""
    if not toks or depth > DEPTH:
        return None
    head = os.path.basename(toks[0])
    if head in _NAMED:
        return head
    if head in _TEST_FLAG:
        return f"{head} --test" if _has_test_flag(toks) else None
    if head in _SUBCOMMAND_TEST:
        pos = _positionals(toks, ())
        if pos and pos[0] in ("test", "nextest"):
            return f"{head} {pos[0]}"
        return None
    if head in _NPX:
        pos = _positionals(toks, _NPX_OPT_ARGS)
        return _runner(_unwrap(pos), depth + 1)
    if head in _PMS:
        pos = _positionals(toks, _PM_OPT_ARGS)
        if not pos:
            return None
        sub = pos[0]
        if sub in ("test", "t", "tst"):
            return f"{head} test"
        if sub in ("run", "run-script") and len(pos) > 1:
            if pos[1].startswith("test") or pos[1] in _NAMED:
                return f"{head} run {pos[1]}"
            return None
        if sub in _PM_EXEC:
            return _runner(_unwrap(pos[1:]), depth + 1)
        if head == "npm":
            return None
        if sub == "workspace" and len(pos) > 2:       # `yarn workspace web test`
            return _runner([head] + pos[2:], depth + 1)
        if sub.startswith("test") or sub in _NAMED:   # pnpm/yarn/bun run a script by its name
            return f"{head} {sub}"
        if sub in _SUBCOMMAND_TEST or sub in _TEST_FLAG:
            return _runner(pos, depth + 1)          # `yarn playwright test`, `pnpm tsx --test`
        return None
    return None


def _is_window_run(toks: List[str]) -> bool:
    return bool(toks) and os.path.basename(toks[0]) == "claunch" and toks[1:3] == ["window", "run"]


def _shell_c(toks: List[str]) -> Optional[str]:
    """The ``-c`` string of ``bash -c '...'`` / ``sh -lc '...'``, or None."""
    if not toks or os.path.basename(toks[0]) not in vm_guard.SHELLS:
        return None
    rest = toks[1:]
    while rest:
        tok, rest = rest[0], rest[1:]
        if not tok.startswith("-"):
            return None
        if tok in ("-o", "-O", "+o", "+O") and rest:
            rest = rest[1:]
        elif not tok.startswith("--") and "c" in tok[1:]:
            return rest[0] if rest else None
    return None


def check(command: str, _depth: int = 0) -> Optional[str]:
    """The rule of the first part of ``command`` that starts a test runner outside
    ``claunch window run``, or None (also for anything that does not parse)."""
    if not isinstance(command, str) or not command.strip() or _depth > DEPTH:
        return None
    words = _lex(command)
    if words is None:
        return None
    for segment in _segments(words):
        toks = _unwrap(segment)
        if _is_window_run(toks):
            continue                              # everything inside runs under a grant
        inner = _shell_c(toks)
        if inner is not None:
            hit = check(inner, _depth + 1)
            if hit:
                return hit
            continue
        hit = _runner(toks)
        if hit:
            return hit
    # `$(...)` / backticks inside double quotes stay one word above; look into them.
    if "$(" in command or "`" in command:
        for a, b in vm_guard._SUBST.findall(command):
            hit = check(a or b, _depth + 1)
            if hit:
                return hit
    return None


# ---- the reason ------------------------------------------------------------------------------- #
def wrapped(command: str, workers: int) -> str:
    """``command`` as it should be run: under ``claunch window run``. A single simple
    command goes in as argv; anything with shell syntax goes in through ``bash -c``
    (window run runs its argv without a shell). A trailing ``&`` is dropped: window
    run must wait for the runner, or it hands the grant back while the runner goes on."""
    text = command.strip()
    while text.endswith("&") and not text.endswith("&&"):
        text = text[:-1].rstrip()
    words = _lex(text) or []
    simple = (words and not any(w in _OPERATORS or w[:1] in "<>" or w[-1:] in "<>" for w in words)
              and not any(ch in text for ch in "$`'\"\\*?~"))
    body = text if simple else "bash -c " + shlex.quote(text)
    return f"claunch window run --workers {workers} -- {body}"


def message(rule: str, command: str, workers: int) -> str:
    return (
        f"테스트 창 가드: 이 명령의 `{rule}` 부분은 머신 테스트 창(claunch window) 밖에서 테스트 러너를 시작합니다. "
        "창 밖의 러너는 다른 세션의 테스트와 동시에 실행되며, 2026-11-17에 이 방식의 병렬 실행이 스왑과 데몬 정지를 "
        "일으켰습니다. 다음 형태로 다시 실행하십시오.\n\n"
        f"    {wrapped(command, workers)}\n\n"
        f"러너의 병렬 옵션(node --test-concurrency, vitest·jest --maxWorkers, playwright --workers, "
        f"go test -p, cargo test -- --test-threads)에는 ${WORKERS_ENV}를 넘기십시오. 이 값은 window run이 "
        "자식 프로세스에 주는 환경변수이므로 bash -c의 작은따옴표 안에서 참조해야 합니다. "
        "백그라운드 실행이 필요하면 Bash 도구의 run_in_background로 window run 전체를 실행하십시오. "
        "setsid·nohup으로 분리한 러너는 세션이 종료된 뒤에도 고아 프로세스로 남습니다. "
        "pytest는 플러그인이 창을 잡으므로 이 가드의 대상에서 제외됩니다."
    )


# ---- the history of blocks ------------------------------------------------------------------- #
def record_block(name: str, rule: str, head: str) -> None:
    path = paths.session_dir(name) / HISTORY
    try:
        if path.exists() and path.stat().st_size > HISTORY_TRIM_BYTES:
            lines = path.read_text(encoding="utf-8").splitlines()[-HISTORY_KEEP:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.time(), "rule": rule, "head": head[:80]}, ensure_ascii=False) + "\n")
    except OSError:
        pass                                       # a missing record never changes the answer


def blocks(name: str) -> List[Dict[str, object]]:
    """The last blocks, newest first."""
    try:
        lines = (paths.session_dir(name) / HISTORY).read_text(encoding="utf-8").splitlines()[-HISTORY_KEEP:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return list(reversed(out))


# ---- the decision ------------------------------------------------------------------------------ #
def _config() -> dict:
    from .. import store
    return store.daemon_config()


def decide(payload, env=None, config=None) -> Optional[dict]:
    """What the PreToolUse hook prints for ``payload``, or None to allow. Never raises.

    ``env`` is the hook's environment (default ``os.environ``): the session's, since
    claude runs the hook. ``config`` is the daemon config (default: read now)."""
    try:
        env = os.environ if env is None else env
        session = env.get("CLAUNCH_SESSION") or ""
        if not session or env.get(GRANT_ENV):
            return None
        if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
            return None
        command = (payload.get("tool_input") or {}).get("command")
        rule = check(command)
        if rule is None:
            return None
        cfg = _config() if config is None else config
        if not cfg.get(CONFIG_KEY, True):
            return None
        try:
            workers = int(cfg.get("window_targeted_width") or 4)
        except (TypeError, ValueError):
            workers = 4
        record_block(session, rule, command.strip())
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": message(rule, command, max(workers, 1))}}
    except Exception:  # noqa: BLE001 - fail-open
        return None


#: ``case`` patterns over the raw payload JSON: a word a runner needs. ``" test"``
#: followed by a non-word character keeps ``pytest`` and ``tests/`` out (they would
#: start Python on most pytest calls for nothing); ``vitest`` is listed by name.
PREFILTER = ('*" test"[!A-Za-z0-9_./]*|*--test[!A-Za-z0-9_-]*|*vitest*|*jest*|*mocha*|*ctest*')

#: ``command`` of the hook. POSIX sh / Git Bash: builtins only until a pattern
#: matches, then one ``cat`` and the claunch CLI. Exit 0 or a failure both allow.
HOOK_COMMAND = (
    'if [ -n "$CLAUNCH_SESSION" ] && [ -z "$CLAUNCH_WINDOW_GRANT_ID" ]; then '
    'p=$(cat); case "$p" in ' + PREFILTER + ') '
    'printf \'%s\' "$p" | claunch window guard;; esac; fi'
)
