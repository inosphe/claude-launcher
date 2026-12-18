"""Images the user attaches to a thread message (claunch-shl2r).

A thread post is one JSON body, so an image travels the way an opening
task's does (daemon/opening_images.py): the browser uploads each one first
as a raw body and gets back a staged id, and the post names those ids in
``images``. This module takes them from there.

* **kept** -- moved out of the staging area into
  ``<daemon dir>/thread-images/<id><ext>``. The thread record names the file
  (threads/store.py ``messages.images``), and the conversation is the record
  of what was said, so the file stays as long as the thread database does:
  the threads pane and the threads page show it again on every read
  (``GET /api/threads/{id}/images/{name}``). Not in the session's state
  directory -- a thread outlives the session it was with.
* **handed over** -- the route types the message into the session with each
  file's path in the block, and on a live session whose harness takes
  images it first pastes them into the composer the way the session line's
  image paste does (api._deliver_pasted_image).
* **carried to another daemon** (claunch-kkcy8) -- a guest session of
  another daemon cannot open a path on this machine, so the guest's daemon
  pulls each image's bytes across the peer link and keeps a copy under the
  guest session's state directory
  (``<session dir>/remote-thread-images/<machine>/<thread>/<name>``,
  :func:`remote_path`). The same folder holds the images the guest attaches
  to its own reply until the thread's daemon has pulled them. Every name,
  machine and thread id in such a path came from a peer, so each is checked
  here and the path is built here.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
from pathlib import Path
from typing import List, Optional

from . import opening_images, paths

TYPES = opening_images.TYPES
_EXT_TYPES = {ext: kind for kind, ext in TYPES.items()}

#: The largest image one peer pull carries: the upload ceiling of the paste
#: and staging route (api.PASTE_IMAGE_MAX_BYTES), so nothing the owner could
#: take is refused on the way across.
MAX_BYTES = 24 * 1024 * 1024

#: The folder name under a session's state directory.
REMOTE_FOLDER = "remote-thread-images"

#: A daemon name and a thread id as they may name a folder: what the mesh
#: and the thread store write, and never ``.``/``..`` or a separator.
_MACHINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_THREAD = re.compile(r"^th-[0-9a-f]{6,32}$")


class ThreadImageError(ValueError):
    """A post named images that cannot be used."""


def folder() -> Path:
    return paths.daemon_dir() / "thread-images"


def path_of(name: str) -> Path:
    """The kept file ``name``; raises when the name is not one this module
    writes (so a request cannot walk out of the folder)."""
    if not opening_images._ID.match(str(name or "")):
        raise ThreadImageError(f"{name!r} is not a thread image")
    return folder() / name


def media_type(name: str) -> str:
    return _EXT_TYPES.get(Path(name).suffix, "application/octet-stream")


def check(raw) -> List[str]:
    """``images`` of a post, as staged ids (see opening_images.check_ids)."""
    try:
        return opening_images.check_ids(raw, field="images", what="a thread message")
    except opening_images.OpeningImageError as exc:
        raise ThreadImageError(str(exc)) from None


def keep(ids: List[str]) -> List[dict]:
    """Move staged images into the kept folder, in order, as the records the
    thread store takes: ``[{name, type, bytes}]``."""
    if not ids:
        return []
    target = folder()
    target.mkdir(parents=True, exist_ok=True)
    out: List[dict] = []
    for image_id in ids:
        dest = target / image_id
        (opening_images.stage_dir() / image_id).replace(dest)
        out.append({"name": image_id, "type": media_type(image_id), "bytes": dest.stat().st_size})
    return out


def unkeep(images: List[dict]) -> None:
    """Put kept images back in the staging area: the post that took them was
    refused, and the browser may send them again (the stage sweep removes
    them if it does not)."""
    for img in images:
        try:
            (folder() / img["name"]).replace(opening_images.stage_dir() / img["name"])
        except OSError:
            continue


def attach(message: dict) -> dict:
    """Give each image of ``message`` its file ``path`` on this machine, so
    the agent reading the thread (thread_read) can open it."""
    for img in message.get("images") or []:
        img["path"] = str(folder() / img["name"])
    return message


# -- images carried across daemons (claunch-kkcy8) -------------------------- #

def remote_path(session: str, machine: str, thread: str, name: str) -> Path:
    """Where the guest daemon keeps image ``name`` of thread ``thread`` of
    daemon ``machine`` for its session ``session``. Raises when any part is
    not one this module writes: every one of them came from a peer."""
    if not opening_images._ID.match(str(name or "")):
        raise ThreadImageError(f"{name!r} is not a thread image")
    if not _MACHINE.match(str(machine or "")) or str(machine) in (".", ".."):
        raise ThreadImageError(f"{machine!r} is not a daemon name")
    if not _THREAD.match(str(thread or "")):
        raise ThreadImageError(f"{thread!r} is not a thread id")
    if not _MACHINE.match(str(session or "")):
        raise ThreadImageError(f"{session!r} is not a session name")
    return paths.session_dir(session) / REMOTE_FOLDER / machine / thread / name


def encode(path: Path) -> dict:
    """The JSON a peer pull answers for the file at ``path``."""
    data = path.read_bytes()
    return {"name": path.name, "type": media_type(path.name), "bytes": len(data),
            "data": base64.b64encode(data).decode("ascii")}


def decode(doc, name: str) -> bytes:
    """The bytes of a peer's answer for image ``name``; raises when the
    answer is not that image or breaks the type and size limits."""
    if not isinstance(doc, dict) or doc.get("name") != name:
        raise ThreadImageError(f"the peer did not answer with image {name!r}")
    if doc.get("type") != media_type(name) or doc.get("type") not in TYPES:
        raise ThreadImageError(f"image {name!r} came with type {doc.get('type')!r}")
    raw = doc.get("data")
    if not isinstance(raw, str) or len(raw) > (MAX_BYTES * 4) // 3 + 4:
        raise ThreadImageError(f"image {name!r} is missing or larger than {MAX_BYTES} bytes")
    try:
        data = base64.b64decode(raw.encode("ascii"), validate=True)
    except (ValueError, UnicodeError):
        raise ThreadImageError(f"image {name!r} is not base64") from None
    if not data or len(data) > MAX_BYTES:
        raise ThreadImageError(f"image {name!r} is empty or larger than {MAX_BYTES} bytes")
    return data


def write_remote(dest: Path, data: bytes) -> dict:
    """Write ``data`` to ``dest`` (a :func:`remote_path`) through a temporary
    file, so a reader never opens half an image; the record with its path."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(4)}.part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return {"name": dest.name, "type": media_type(dest.name), "bytes": len(data), "path": str(dest)}


def cached(dest: Path) -> Optional[dict]:
    """The record of a copy already kept at ``dest``, or None."""
    try:
        size = dest.stat().st_size
    except OSError:
        return None
    if not size:
        return None
    return {"name": dest.name, "type": media_type(dest.name), "bytes": size, "path": str(dest)}


def offer(ids: List[str], session: str, machine: str, thread: str) -> List[dict]:
    """Move staged images of a guest's reply into the guest's folder for that
    thread, where the thread's daemon pulls them from; the records the post
    names (``[{name, type, bytes}]``). Raises before moving anything when a
    part of the path is not valid."""
    dests = [remote_path(session, machine, thread, image_id) for image_id in ids]
    out: List[dict] = []
    for image_id, dest in zip(ids, dests):
        dest.parent.mkdir(parents=True, exist_ok=True)
        (opening_images.stage_dir() / image_id).replace(dest)
        out.append({"name": image_id, "type": media_type(image_id), "bytes": dest.stat().st_size})
    return out


def stage_bytes(name: str, data: bytes) -> str:
    """Stage pulled bytes as an upload would (opening_images.stage) and give
    the staged id, so :func:`keep` takes them like any other post's images."""
    return opening_images.stage([data], media_type(name))
