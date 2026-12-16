"""Thread embed card kinds, declared in one place (claunch-gi2ru).

A thread message may embed references to other things -- a message, a plan
item, a gds6 design decision -- and the read path draws each as a card
resolved from the original at that moment (claunch-8aw16.10: the user chose a
live reference over a snapshot, so the store keeps references, never copies).

Before this module the two kinds were written out twice: once in the store's
parser (``threads.store._embeds``) and once in the read path's branches
(``daemon.threads_api.resolve_embeds``). A new kind meant editing both and the
web renderer besides. Here a kind is one :class:`CardKind` that declares

* its reference grammar -- :attr:`CardKind.parse_token` for the string form an
  agent writes (``plan:<session>/<item>``), :attr:`CardKind.parse_object` for
  the object form, and :attr:`CardKind.owns` to recognise the stored form;
* its read-time :attr:`CardKind.resolve`, which turns the stored references
  of one thread page into cards in one call (so a kind that asks another
  server can ask for all of them at once, under one deadline);
* an optional :attr:`CardKind.action` -- what a person's click on the card
  records at the original (a gds6 decision's pick);

and the web renderer is registered in ``web/static/threads-pane.js`` under the
same name. :data:`KINDS` is the registry; :func:`register` adds a kind.

The message kind is the fallback: a token no other kind claims is read as a
message reference, which is how ``m-xxxxxxxx`` and ``<th-id>/m-xxxxxxxx`` have
always been written. Every other kind carries a ``<name>:`` prefix.

Card shapes are each kind's own and are not changed by this module: a
message card is ``{thread, id, status, ...}``, a plan card ``{plan: {...},
status, ...}``, a gds6 card ``{gds6: {...}, status, ...}``. The web renderer
tells them apart by that key, the way it already told a plan card from a
message card -- no ``kind`` field is added, because a plan card already uses
``kind`` for the plan item's own kind.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

#: References one message may embed.
EMBED_MAX = 10
#: Characters of an original's text a card carries.
EMBED_EXCERPT = 240


class EmbedError(ValueError):
    """A reference that cannot be stored; the store turns it into a 400."""


@dataclass
class ReadContext:
    """What a kind's resolve may read: the daemon app, the thread store, and
    the reader whose page is being drawn. ``cache`` is per read -- a kind may
    keep what it opened once for the page there (the plan store)."""
    app: Any
    threads: Any
    reader: str
    cache: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CardKind:
    """One kind of embed card. See the module docstring."""
    name: str
    #: How the reference is written, for error messages and tool descriptions.
    syntax: str
    #: The string form -> the stored reference; ``None`` when the token is not
    #: this kind's; :class:`EmbedError` when it is this kind's but malformed.
    parse_token: Callable[[str], Optional[dict]]
    #: The object form -> the stored reference, ``None`` when not this kind's.
    parse_object: Callable[[dict], Optional[dict]]
    #: Whether a stored reference is this kind's.
    owns: Callable[[dict], bool]
    #: Two references with the same key are one card (the later is dropped).
    dedupe: Callable[[dict], tuple]
    #: The stored references of one page -> one card each, same order. It
    #: must not raise for an original it cannot read: that card says so.
    resolve: Callable[[ReadContext, List[dict]], List[dict]]
    #: ``action(app, ref, body, person) -> (http status, answer)``: what a
    #: person's click records at the original. ``None``: the card is read-only.
    action: Optional[Callable[[Any, dict, dict, str], Tuple[int, dict]]] = None
    #: The fallback kind (message) claims tokens no prefixed kind claims.
    fallback: bool = False


KINDS: List[CardKind] = []


def register(kind: CardKind) -> CardKind:
    """Add ``kind`` to the registry (a name registered again replaces the
    old one, so a test may swap a kind). The fallback kind stays last."""
    for i, k in enumerate(KINDS):
        if k.name == kind.name:
            KINDS[i] = kind
            break
    else:
        KINDS.append(kind)
    KINDS.sort(key=lambda k: k.fallback)
    return kind


def kind_named(name: str) -> Optional[CardKind]:
    return next((k for k in KINDS if k.name == name), None)


def kind_of(ref: dict) -> Optional[CardKind]:
    """The kind a stored reference belongs to."""
    if not isinstance(ref, dict):
        return None
    return next((k for k in KINDS if k.owns(ref)), None)


def syntaxes() -> str:
    """Every kind's written form, for an error message."""
    return ", ".join(k.syntax for k in KINDS)


def parse_ref(raw: Any) -> dict:
    """One written reference -> its stored form, or :class:`EmbedError`."""
    if isinstance(raw, dict):
        for k in KINDS:
            got = k.parse_object(raw)
            if got is not None:
                return got
        raise EmbedError(f"embed {raw!r} names nothing to embed: write {syntaxes()}")
    token = str(raw or "").strip()
    for k in KINDS:
        got = k.parse_token(token)
        if got is not None:
            return got
    raise EmbedError(f"embed {raw!r} names nothing to embed: write {syntaxes()}")


def parse_embeds(value: Any) -> Optional[List[dict]]:
    """The references a message embeds, as stored, or ``None`` for none.

    Duplicates (the same key of the same kind) are kept once, in the order
    first written."""
    if value in (None, [], ()):
        return None
    if not isinstance(value, list):
        raise EmbedError(f"embeds must be a list of references: write {syntaxes()}")
    if len(value) > EMBED_MAX:
        raise EmbedError(f"embeds holds at most {EMBED_MAX} references")
    out, seen = [], set()
    for raw in value:
        ref = parse_ref(raw)
        kind = kind_of(ref)
        key = (kind.name if kind else "?", *(kind.dedupe(ref) if kind else (repr(ref),)))
        if key in seen:
            continue
        seen.add(key)
        out.append(ref)
    return out


def resolve_cards(ctx: ReadContext, refs: List[dict]) -> List[dict]:
    """One card per reference, in order. Each kind resolves its own
    references in one call; a kind that fails outright leaves its cards
    ``missing`` rather than failing the read."""
    groups: Dict[str, List[int]] = {}
    for i, ref in enumerate(refs):
        kind = kind_of(ref)
        groups.setdefault(kind.name if kind else "", []).append(i)
    cards: List[Optional[dict]] = [None] * len(refs)
    for name, idx in groups.items():
        kind = kind_named(name) if name else None
        part = [refs[i] for i in idx]
        got: List[dict] = []
        if kind is not None:
            try:
                got = list(kind.resolve(ctx, part))
            except Exception:  # noqa: BLE001 -- a kind's failure is its cards', not the read's
                got = []
        for n, i in enumerate(idx):
            cards[i] = got[n] if n < len(got) else {**refs[i], "status": "missing"}
    return [c or {"status": "missing"} for c in cards]


def resolve_messages(ctx: ReadContext, messages: List[dict]) -> None:
    """Give every message that embeds something its ``embed_cards``.

    All references of the page are resolved together, so a kind that asks
    another server asks once for the page under one deadline instead of once
    per message (claunch-gi2ru, th-684efd m-23557f66)."""
    flat: List[dict] = []
    spans: List[Tuple[dict, int, int]] = []
    for m in messages:
        refs = [r for r in (m.get("embeds") or []) if isinstance(r, dict)]
        if not m.get("embeds"):
            continue
        spans.append((m, len(flat), len(refs)))
        flat.extend(refs)
    if not spans:
        return
    cards = resolve_cards(ctx, flat)
    for m, start, n in spans:
        m["embed_cards"] = cards[start:start + n]


# -- the built-in kinds --------------------------------------------------------

#: A plan item reference (claunch-8aw16.11): ``plan:<session>/<item-id>``. The
#: item id is the plan store's own (``p-read``, ``n-769536``, ...), so it is
#: read as a plain token rather than the store's node grammar.
PLAN_REF_RE = re.compile(r"([A-Za-z0-9_.\-]{1,80})/([A-Za-z0-9_.:\-]{1,120})")
PLAN_SYNTAX = "plan:<session>/<item-id>"
THREAD_ID_RE = re.compile(r"th-[0-9a-f]{6,}")
MID_RE = re.compile(r"m-[0-9a-f]{8}")
MESSAGE_SYNTAX = "m-xxxxxxxx, <th-id>/m-xxxxxxxx"


def _plan_ref(sess: str, item: str, raw: Any) -> dict:
    pair = PLAN_REF_RE.fullmatch(f"{sess}/{item}") if sess and item else None
    if pair is None:
        raise EmbedError(f"embed {raw!r} names no plan item: write {PLAN_SYNTAX}")
    return {"plan": {"session": pair.group(1), "item": pair.group(2)}}


def _plan_token(token: str) -> Optional[dict]:
    if not token.startswith("plan:"):
        return None
    rest = token[len("plan:"):]
    sess, sep, item = rest.partition("/")
    if not sep:
        raise EmbedError(f"embed {token!r} names no plan item: write {PLAN_SYNTAX}")
    pair = PLAN_REF_RE.fullmatch(rest)
    if pair is None:
        raise EmbedError(f"embed {token!r} names no plan item: write {PLAN_SYNTAX}")
    return {"plan": {"session": pair.group(1), "item": pair.group(2)}}


def _plan_object(raw: dict) -> Optional[dict]:
    plan = raw.get("plan")
    if not isinstance(plan, dict):
        return None
    sess = str(plan.get("session") or "").strip()
    item = str(plan.get("item") or plan.get("id") or "").strip()
    return _plan_ref(sess, item, raw)


def _plan_item_card(plans, session: str, item: str) -> dict:
    """The card a plan-item embed resolves to (claunch-8aw16.11).

    A plan item is a live reference too: title, kind, status and the owner
    come from the plan store as it stands now. A plan the daemon cannot read
    (no such session, a store that refuses) is reported ``missing`` with only
    the session the reference names -- the same shape 8aw16.10 gives a
    message it cannot find, so the card still carries its link."""
    card = {"plan": {"session": session, "item": item}, "status": "missing", "session": session}
    if not plans or not session or not item:
        return card
    try:
        doc = plans.get(session)
    except Exception:  # noqa: BLE001 -- a store that refuses is a missing card
        doc = None
    if not doc:
        return card
    found = None
    for key in ("steps", "closure"):
        stack = list(doc.get(key) or [])
        while stack and found is None:
            node = stack.pop(0)
            if str(node.get("id") or "") == item:
                found = node
                break
            stack = list(node.get("children") or []) + stack
        if found is not None:
            break
    if found is None:
        return card
    card.update({"status": "ok", "title": found.get("title") or "", "kind": found.get("kind") or "step",
                 "state": found.get("status") or ""})
    card["detail"] = (found.get("detail") or "")[:EMBED_EXCERPT]
    card["round"] = doc.get("round")
    return card


def _plan_store(ctx: ReadContext):
    if "plans" not in ctx.cache:
        try:
            from .daemon import paths
            from .plan import store as plan_store
            ctx.cache["plans"] = ctx.app.get("plans") or plan_store.PlanStore(paths.plan_db())
        except Exception:  # noqa: BLE001 -- no plan store: cards stay missing
            ctx.cache["plans"] = None
    return ctx.cache["plans"]


def _plan_resolve(ctx: ReadContext, refs: List[dict]) -> List[dict]:
    plans = _plan_store(ctx)
    return [_plan_item_card(plans, str(r["plan"].get("session") or ""), str(r["plan"].get("item") or ""))
            for r in refs]


def _message_ref(tid: str, mid: str, raw: Any) -> dict:
    tid, mid = tid.strip(), mid.strip()
    if not MID_RE.fullmatch(mid):
        raise EmbedError(f"embed {raw!r} names no message: write {syntaxes()}")
    if tid and not THREAD_ID_RE.fullmatch(tid):
        raise EmbedError(f"embed {raw!r} names no thread: {tid!r}")
    return {"thread": tid, "id": mid}


def _message_token(token: str) -> dict:
    tid, sep, mid = token.partition("/")
    if not sep:
        tid, mid = "", token
    return _message_ref(tid, mid, token)


def _message_object(raw: dict) -> Optional[dict]:
    return _message_ref(str(raw.get("thread") or ""), str(raw.get("id") or ""), raw)


def _message_card(ctx: ReadContext, ref: dict) -> dict:
    from .daemon import shadow_threads
    from .threads import store as thread_store
    threads = ctx.threads
    tid = str(ref.get("thread") or "")
    mid = str(ref.get("id") or "")
    src = None
    try:
        src = threads.by_mid(tid, mid) if tid else None
        if src is None and not tid:
            src = threads.message_by_mid(mid)
    except thread_store.ThreadError:
        src = None
    if src is not None:
        owner, title = "", ""
        try:
            t = threads.get(src["thread"])
            owner, title = t.get("session") or "", t.get("title") or ""
        except thread_store.ThreadError:
            pass
        return {"thread": src["thread"], "id": mid, "status": "ok", "author": src.get("author"),
                "session": owner, "title": title, "at": src.get("at"),
                "excerpt": (src.get("body") or "")[:EMBED_EXCERPT]}
    pointer = None
    if tid:
        try:
            pointer = shadow_threads.remote_pointer(ctx.app, ctx.reader, tid)
        except thread_store.ThreadError:
            pointer = None
    if pointer:
        return {"thread": tid, "id": mid, "status": "remote",
                "session": pointer.get("owner") or "", "title": pointer.get("title") or ""}
    return {"thread": tid, "id": mid, "status": "missing"}


register(CardKind(
    name="plan", syntax=PLAN_SYNTAX,
    parse_token=_plan_token, parse_object=_plan_object,
    owns=lambda r: isinstance(r.get("plan"), dict),
    dedupe=lambda r: (r["plan"]["session"], r["plan"]["item"]),
    resolve=_plan_resolve))

register(CardKind(
    name="message", syntax=MESSAGE_SYNTAX,
    parse_token=_message_token, parse_object=_message_object,
    owns=lambda r: "id" in r and "thread" in r,
    # A message is one card whichever thread the reference spells out.
    dedupe=lambda r: (r["id"],),
    resolve=lambda ctx, refs: [_message_card(ctx, r) for r in refs],
    fallback=True))

# The external kinds register themselves on import.
from . import thread_cards_gds6  # noqa: E402,F401  -- registers the gds6 kind
from . import thread_cards_gds6stop  # noqa: E402,F401  -- registers the gds6 stop kind
