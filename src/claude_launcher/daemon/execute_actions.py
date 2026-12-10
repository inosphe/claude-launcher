"""The actions registered with the execute gate (:mod:`.execute_gate`).

``milestone.export`` -- ``claunch milestone gds6 export`` (claunch-y1m97):
gds6 returns the milestone's spec yaml, reopens the milestone's ended scopes
and records the export. The ``permissions`` table denies it to an agent, so
an agent asks for it here. The agent names the spec, the milestone, the
server URL gds6 names in the export, the frames and whether to drop the rest;
the board is the asking session's directory and the output file is the
daemon's (``execute-results/<id>/spec.yaml``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

from .execute_gate import PYTHON, Action, GateRefused, register

#: Five minutes: an export that hits gds6's gateway timeout (504) has failed
#: long before this; the limit only stops a run that hangs.
EXPORT_TIMEOUT = 300.0

EXPORT_FILE = "spec.yaml"

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("", "0", "false", "no", "off")


def _name(field: str, value, *, required: bool) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        if required:
            raise GateRefused(400, f"{field} is required")
        return ""
    if len(text) > 200 or not _NAME.match(text):
        raise GateRefused(400, f"{field}: letters, digits and _ . : - only, "
                               f"not starting with a sign (got {text!r})")
    return text


def _server(value) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if len(text) > 500 or not re.match(r"^https?://[^\s@/]+(/[^\s]*)?$", text):
        raise GateRefused(400, "server: an http(s) URL without credentials "
                               f"(got {text!r})")
    return text


def _frames(value) -> str:
    if isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value]
    else:
        items = [p.strip() for p in str(value if value is not None else "").split(",")]
    items = [i for i in items if i]
    for item in items:
        _name("frames", item, required=True)
    return ",".join(items)


def _flag(field: str, value) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value if value is not None else "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise GateRefused(400, f"{field}: true or false (got {value!r})")


def check_export(args: Dict[str, object]) -> Dict[str, object]:
    return {
        "spec": _name("spec", args.get("spec"), required=True),
        "milestone": _name("milestone", args.get("milestone"), required=False),
        "server": _server(args.get("server")),
        "frames": _frames(args.get("frames")),
        "drop_unincluded": _flag("drop_unincluded", args.get("drop_unincluded")),
    }


def export_command(args: Dict[str, object], board: str, out_dir: Path) -> List[str]:
    argv = [PYTHON, "-m", "claude_launcher.cli", "milestone", "gds6", "export",
            f"--spec={args['spec']}"]
    if board:
        argv.append(f"--board={board}")
    if args.get("milestone"):
        argv.append(f"--milestone={args['milestone']}")
    if args.get("server"):
        argv.append(f"--server={args['server']}")
    if args.get("frames"):
        argv.append(f"--frames={args['frames']}")
    if args.get("drop_unincluded"):
        argv.append("--drop-unincluded")
    argv.append(f"--out={out_dir / EXPORT_FILE}")
    return argv


MILESTONE_EXPORT = register(Action(
    id="milestone.export",
    title="gds6 milestone spec export",
    effects=("gds6 returns the milestone's spec yaml, reopens the milestone's ended "
             "scopes and records the export; the yaml is written under the daemon's "
             "execute-results directory"),
    fields=("spec", "milestone", "server", "frames", "drop_unincluded"),
    check=check_export,
    command=export_command,
    timeout=EXPORT_TIMEOUT,
    outputs=(EXPORT_FILE,),
))
