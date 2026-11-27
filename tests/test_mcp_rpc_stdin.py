"""``Server.serve`` keeps the host's request pipe away from the subprocesses
its tools start (claunch-jtiaw.1).

A child started without ``stdin=`` inherits fd 0. While ``serve`` reads
requests from that pipe, such a child on Windows did not exit (``git
rev-parse`` ran into its timeout, claunch-jtiaw), and on any platform a child
that reads stdin would wait on, or take, the host's requests.
:func:`mcp_rpc.detach_stdin` moves the pipe to a private descriptor and points
fd 0 at the null device.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

from claude_launcher import mcp_rpc


def test_a_stand_in_stdin_is_read_as_it_is():
    reader = object()
    stand_in = types.SimpleNamespace(buffer=reader)
    original = sys.stdin
    sys.stdin = stand_in
    try:
        assert mcp_rpc.detach_stdin() is reader
    finally:
        sys.stdin = original


def test_a_missing_stdin_is_returned_unchanged():
    original = sys.stdin
    sys.stdin = None
    try:
        assert mcp_rpc.detach_stdin() is None
    finally:
        sys.stdin = original


# A server whose tools start children without ``stdin=``, as most call sites
# in the ``claunch mcp`` process do.
_SERVER = textwrap.dedent("""
    import subprocess, sys, time
    from claude_launcher import mcp_rpc

    def dispatch(name, args):
        if name == "git":
            cmd = ["git", "--version"]
        else:
            cmd = [sys.executable, "-c",
                   "import sys; print(repr(sys.stdin.read()))"]
        started = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            return {"timeout": True}
        return {"timeout": False, "seconds": time.monotonic() - started,
                "code": proc.returncode,
                "out": proc.stdout.decode(errors="replace").strip()}

    mcp_rpc.Server(name="stdin", tools=({"name": "git"}, {"name": "read"}),
                   dispatch=dispatch, errors=(KeyError,)).serve()
""")


def _call(msg_id: int, tool: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                       "params": {"name": tool, "arguments": {}}}).encode() + b"\n"


def _result(line: bytes) -> dict:
    response = json.loads(line)
    return json.loads(response["result"]["content"][0]["text"])


def test_children_of_a_serving_process_do_not_inherit_the_request_pipe():
    env = dict(os.environ)
    src = str(Path(mcp_rpc.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (src, env.get("PYTHONPATH", "")) if p)
    host = subprocess.Popen([sys.executable, "-c", _SERVER],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env)
    try:
        # The pipe stays open between the calls: serve has a read pending on
        # it while each tool runs, which is the condition of claunch-jtiaw.
        host.stdin.write(_call(1, "git"))
        host.stdin.flush()
        git = _result(host.stdout.readline())
        host.stdin.write(_call(2, "read"))
        host.stdin.flush()
        read = _result(host.stdout.readline())
        # The requests after the move still reach serve.
        host.stdin.write(_call(3, "git"))
        host.stdin.flush()
        again = _result(host.stdout.readline())
    finally:
        host.stdin.close()
        host.wait(30)
        err = host.stderr.read().decode(errors="replace")
        host.stderr.close()
        host.stdout.close()
    assert host.returncode == 0, err
    assert git["timeout"] is False and git["code"] == 0, git
    assert git["seconds"] < 5, git
    # The child's stdin is the null device: an immediate empty read.
    assert read["timeout"] is False and read["out"] == "''", read
    assert again["timeout"] is False and again["code"] == 0, again
