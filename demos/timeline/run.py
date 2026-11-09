"""Dev supervisor: run server.py and restart it when a .py file here changes.

    python run.py [server.py args...]

Static files (static/*) need no restart: the page polls /api/version and
reloads itself when their hash changes. A crashing server is restarted after
a short pause, so a syntax error while editing does not end the loop.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def snapshot() -> dict:
    return {p: p.stat().st_mtime_ns for p in HERE.glob("*.py") if p.name != "run.py"}


def main() -> None:
    cmd = [sys.executable, str(HERE / "server.py"), *sys.argv[1:]]
    while True:
        seen = snapshot()
        proc = subprocess.Popen(cmd, cwd=str(HERE))
        print(f"[run] started pid {proc.pid}", flush=True)
        try:
            while True:
                time.sleep(1.0)
                if proc.poll() is not None:
                    print(f"[run] server exited {proc.returncode}; restarting in 2s", flush=True)
                    time.sleep(2.0)
                    break
                now = snapshot()
                if now != seen:
                    changed = [p.name for p in now if now.get(p) != seen.get(p)]
                    print(f"[run] changed {changed}; restarting", flush=True)
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
        except KeyboardInterrupt:
            proc.terminate()
            return


if __name__ == "__main__":
    main()
