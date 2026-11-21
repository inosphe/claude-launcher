"""No daemon-owned child is left holding a pipe nobody reads.

**Why this file exists.** ``bd serve`` was started with ``stderr=PIPE`` and
nothing read that pipe while the child ran (claunch-k4trz). A pipe holds
about 64 KB; once it is full the writer blocks INSIDE ``write()``. The result
is a process that is alive, holds the board's store open, and answers
nothing — the failure looks exactly like a hung server and the process table
looks exactly like a healthy one. Measured 2026-11-21: a thread parked in
``anon_pipe_write``, CLOSE-WAIT 408, board reads dead for about 120 s.

The fix (``bd_serve.ServeDrain``) reads that pipe for the child's whole life,
and its own test floods 1 MiB through it. This file is about the NEXT one:
the same shape written into another daemon module, where nobody is looking.

**What this can and cannot prove.** It is an audit of the source, not a
proof of behaviour: it finds spawn sites that open a pipe and cannot find a
reader in the same function. That misses a reader in another function (three
of those are listed below) and it cannot tell a correct reader from a broken
one. What it does catch is the shape that actually occurred — ``PIPE`` plus
nothing at all — and it makes every exception a written-down decision rather
than an omission.

**Scope: ``daemon/`` only.** ``src/claude_launcher/usage.py`` has the same
shape in ``_fetch_codex``/``_fetch_kimi`` (stderr is read only after the
child is gone) and is not covered here, because that module also spawns on
the CLI's behalf where the same rule is not obviously right. Reported on the
round's issue rather than fixed here.
"""

from __future__ import annotations

import ast
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent / "src" / "claude_launcher" / "daemon"

#: Every call that starts a child process.
SPAWNERS = (
    "Popen", "run", "check_output", "check_call",
    "create_subprocess_exec", "create_subprocess_shell",
)

#: The pipes whose writer blocks when nobody reads them. ``stdin`` is not one
#: of these: it blocks the CHILD waiting for input, which is a different
#: failure (``_popen_serve`` passes ``DEVNULL`` for exactly that reason).
OUTPUT_PIPES = ("stdout", "stderr")

#: Sites whose reader lives in ANOTHER function. Each entry is
#: ``(module, enclosing function)`` and the reason is below it, because an
#: allowlist without a reason is how a real defect gets re-introduced
#: quietly: the next author sees an entry and copies it.
READ_ELSEWHERE = {
    # The pipes are read for the child's whole life by
    # ``ServeManager._await_address`` (stdout, on a thread) and
    # ``ServeManager._drain`` -> ``ServeDrain`` (stderr, on a thread). This
    # module cannot start a serve any other way, and the flood test in
    # tests/test_beads_bd_serve.py drives the stderr half past 64 KB.
    ("bd_serve.py", "_popen_serve"),
    # stdout is consumed by ``StatsWorker.call`` -> ``proc.stdout.readline()``
    # under a timeout. stderr is DEVNULL, so there is no second pipe.
    ("statsworker.py", "_ensure"),
    # ``Channel`` reads ``proc.stdout.readline()``; stderr goes to a log FILE
    # opened by this function, not to a pipe.
    ("vm_channel.py", "open_process"),
}


def _is_pipe(node: ast.AST) -> bool:
    """Whether an expression is a PIPE constant, plain or ``asyncio``'s.

    Both spellings are here because the daemon owns children of both kinds:
    ``subprocess.PIPE`` for a thread-read child and ``asyncio.subprocess.PIPE``
    for a coroutine's. A module that imported it directly
    (``from subprocess import PIPE``) reads as a bare Name, and is accepted
    too — the AST cannot tell that Name from any other constant, and a spawn
    site that mentions it is worth looking at either way.
    """
    if isinstance(node, ast.Attribute) and node.attr == "PIPE":
        return True
    return isinstance(node, ast.Name) and node.id == "PIPE"


def _dict_literals(func_node) -> dict:
    """``name -> {kwarg: node}`` for dict literals assigned inside ``func``.

    ``_popen_serve`` cannot be read otherwise: it builds a ``kwargs`` dict and
    calls ``subprocess.Popen(argv, **kwargs)``, which the call site alone
    shows as one ``**`` with no keys. Reading only the call would report the
    daemon's most dangerous spawn as having no pipes at all.
    """
    found = {}
    for node in ast.walk(func_node):
        if isinstance(node, ast.AnnAssign):
            # ``kwargs: dict = {...}`` is an AnnAssign; reading only Assign
            # misses the annotated spelling, which is the one _popen_serve
            # uses.
            assignments = [(node.target, node.value)]
        elif isinstance(node, ast.Assign):
            assignments = [(target, node.value) for target in node.targets]
        else:
            continue
        for target, value in assignments:
            if not isinstance(value, ast.Dict) or not isinstance(target, ast.Name):
                continue
            keys = {}
            for key, item in zip(value.keys, value.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    keys[key.value] = item
            if keys:
                found[target.id] = keys
    return found


def _spawn_sites(path: Path):
    """Every spawn call in ``path`` that opens an output pipe.

    Yields ``(lineno, enclosing_function_name, [pipes])``.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def walk(node, chain, literals):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from walk(child, chain + [child.name],
                                _dict_literals(child))
                continue
            if isinstance(child, ast.Call):
                name = ""
                if isinstance(child.func, ast.Attribute):
                    name = child.func.attr
                elif isinstance(child.func, ast.Name):
                    name = child.func.id
                if name in SPAWNERS:
                    kw = {k.arg: k.value for k in child.keywords
                          if k.arg is not None}
                    # ``**kwargs``: read the dict literal it names, if one
                    # was assigned in this function.
                    for keyword in child.keywords:
                        if keyword.arg is None and isinstance(keyword.value, ast.Name):
                            kw.update(literals.get(keyword.value.id) or {})
                    pipes = [p for p in OUTPUT_PIPES
                             if p in kw and _is_pipe(kw[p])]
                    if pipes:
                        yield child.lineno, (chain[-1] if chain else "<module>"), pipes
            yield from walk(child, chain, literals)

    yield from walk(tree, [], {})


def _body_of(path: Path, func: str) -> str:
    """The source of ``func`` in ``path``, or ``""``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
            return ast.unparse(node)
    return ""


#: What a reader looks like from the source alone. Deliberately generous:
#: a false "drained" here is caught by the behaviour test in
#: tests/test_beads_bd_serve.py, while a false "not drained" would make this
#: file cry wolf on every module and get deleted.
READER_TOKENS = ("communicate(", "readline(", ".read(", "for line in", "Thread(")


def _unread_sites():
    """Spawn sites with an output pipe and no reader in their own function."""
    out = []
    for path in sorted(DAEMON.glob("*.py")):
        for lineno, func, pipes in _spawn_sites(path):
            if any(tok in _body_of(path, func) for tok in READER_TOKENS):
                continue
            out.append((path.name, func, pipes))
    return out


def test_every_output_pipe_in_the_daemon_has_a_reader():
    """The defect's shape: ``PIPE`` and nothing that reads it."""
    unread = _unread_sites()
    offenders = [row for row in unread if (row[0], row[1]) not in READ_ELSEWHERE]
    assert offenders == [], (
        "these daemon spawn sites open a pipe whose writer can block for ever "
        "with nobody reading it; add a reader in the same function, or list "
        "the site in READ_ELSEWHERE with the reason it is read elsewhere: "
        f"{offenders}"
    )


def test_the_allowlist_does_not_outlive_the_sites_it_excuses():
    """A stale excuse is how the next real defect hides.

    An entry whose spawn site no longer opens a pipe is dead weight, and one
    whose function was renamed points nowhere. Both leave a future reader
    believing a site is accounted for when it is not.
    """
    live = {row[:2] for row in _unread_sites()}
    # ``live - READ_ELSEWHERE`` is the failure the test above reports; what is
    # left here is the excuse with nothing behind it.
    assert READ_ELSEWHERE <= live, (
        "READ_ELSEWHERE excuses sites that no longer open an unread pipe "
        f"(or never did): {sorted(READ_ELSEWHERE - live)}"
    )


def test_the_bd_serve_spawn_is_the_one_this_file_was_written_for():
    """The regression this file exists for, stated as its own assertion.

    If ``_popen_serve`` ever stops piping stderr — say someone switches it to
    ``DEVNULL`` to "fix" the block — the drain has nothing to read, upstream's
    refusal sentence is lost, and the allowlist entry above goes stale. The
    three facts belong together, so they are pinned together.
    """
    sites = {(func, tuple(pipes))
             for _lineno, func, pipes in _spawn_sites(DAEMON / "bd_serve.py")}
    assert ("_popen_serve", ("stdout", "stderr")) in sites, (
        "the serve spawn no longer pipes stdout and stderr; ServeDrain reads "
        "stderr and _await_address reads stdout, and the failed-start message "
        "comes from the drain")
    assert ("bd_serve.py", "_popen_serve") in READ_ELSEWHERE, (
        "the allowlist entry that makes the site above pass is gone")
    assert _body_of(DAEMON / "bd_serve.py", "_popen_serve").strip(), (
        "_popen_serve no longer exists under that name; READ_ELSEWHERE's "
        "entry points at nothing")
