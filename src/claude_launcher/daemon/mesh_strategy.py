"""Who inside a mesh may message whom: the mesh's link strategy.

A mesh used to answer that question from a stored table of member pairs
(``member_edges``), written at every join by the ``auto_link`` rules. On the
claunch mesh that table reached 881,391 entries (3,715 members): every edge
edit rewrote a 27 MB ``mesh.json`` and every guest sync copied the whole table,
and a burst of 682 edits on 2026-11-24 held the daemon's event loop until it
stopped answering (claunch-noib2).

The answer is now *computed* from facts the daemon already has -- the spawn
tree and the roster's roles -- by a strategy object the mesh owns. Only the
exceptions are stored: a whitelist of pairs connected beyond the strategy's
rule and a blacklist of pairs cut. Both are expected to stay small.

Strategies are registered by name (:data:`STRATEGIES`); a mesh persists
``link_strategy: {"name": ..., ...}`` and :func:`strategy_from_dict` reads it
back. :class:`DefaultStrategy` is the only one shipped.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple, Type

log = logging.getLogger("claunch.daemon.mesh")


def pair_key(a: str, b: str) -> str:
    """The canonical key for a member pair -- sorted, so one pair has one key
    whichever end asks (the same shape ``Mesh.member_key`` always had)."""
    return "|".join(sorted((a, b)))


@dataclass(frozen=True)
class MemberFacts:
    """What a strategy may know about one member.

    ``parent`` is the member's nearest *enrolled* ancestor's handle (the
    lineage the dashboard draws), None for a member with no parent in the
    roster. ``orphan_of`` tells the two kinds of None apart, exactly as
    ``cflow/responders.py`` does: empty for a root the operator started, the
    lost parent's session name for a member whose spawner is not in the
    roster (claunch-u3hmg).
    """

    parent: Optional[str] = None
    orphan_of: Optional[str] = None
    roles: Tuple[str, ...] = ()


#: ``handle -> MemberFacts`` for the members a question is about; None for a
#: handle that is not a member.
FactsLookup = Callable[[str], Optional[MemberFacts]]
#: Direct parent/child pair by the session tree (``Mesh.kin``).
KinLookup = Callable[[str, str], bool]


class LinkStrategy:
    """The interface every strategy implements.

    ``connected`` is the whole question. ``set_pair`` records an operator's or
    agent's explicit decision about one pair, and ``forget`` drops the
    decisions naming a member that left. The rest is persistence.
    """

    name: str = ""

    def connected(
        self, a: str, b: str, facts: FactsLookup, kin: Optional[KinLookup] = None
    ) -> bool:
        raise NotImplementedError

    def set_pair(
        self,
        a: str,
        b: str,
        *,
        enabled: bool,
        facts: FactsLookup,
        kin: Optional[KinLookup] = None,
        meta: Optional[dict] = None,
    ) -> bool:
        """Record a decision; True when the stored state changed."""
        raise NotImplementedError

    def forget(self, members: Iterable[str]) -> int:
        """Drop entries naming a handle outside ``members``; returns how many."""
        raise NotImplementedError

    def entry(self, a: str, b: str) -> Optional[Tuple[str, dict]]:
        """``("whitelist"|"blacklist", meta)`` for a recorded pair, else None."""
        return None

    def lonely(
        self,
        handles: Iterable[str],
        members: Iterable[str],
        facts: Dict[str, MemberFacts],
        kin: Optional[KinLookup] = None,
    ) -> Set[str]:
        """Which of ``handles`` reach no other member of ``members``.

        The generic answer asks every pair; a strategy that knows its rule
        answers from structure instead (:meth:`DefaultStrategy.lonely`)."""
        roster = list(members)
        return {
            h for h in handles
            if not any(
                o != h and self.connected(h, o, facts.get, kin) for o in roster
            )
        }

    def to_dict(self) -> dict:
        raise NotImplementedError

    @classmethod
    def from_dict(cls, doc: dict) -> "LinkStrategy":
        raise NotImplementedError

    def summary(self) -> dict:
        return {"name": self.name}


def _read_list(raw) -> Dict[str, dict]:
    """A whitelist/blacklist as stored: ``{pair_key: meta}``. A list of keys is
    accepted too (a hand-written document), each with empty metadata."""
    out: Dict[str, dict] = {}
    if isinstance(raw, dict):
        for key, meta in raw.items():
            ends = str(key).split("|")
            if len(ends) != 2 or not all(ends) or ends[0] == ends[1]:
                continue
            out[pair_key(*ends)] = dict(meta) if isinstance(meta, dict) else {}
    elif isinstance(raw, list):
        for key in raw:
            ends = str(key).split("|")
            if len(ends) == 2 and all(ends) and ends[0] != ends[1]:
                out[pair_key(*ends)] = {}
    return out


@dataclass
class DefaultStrategy(LinkStrategy):
    """Lineage and siblings, the leader reaches everyone, exceptions stored.

    In order, the first rule that answers wins:

    1. a member reaches itself;
    2. a direct parent/child pair always connects -- by the session tree
       (``kin``, claunch-mz09h) or by the roster's lineage (``parent``). A
       child that cannot report to its parent is a broken spawn, and no
       blacklist entry overrides it;
    3. a blacklisted pair is cut;
    4. a member whose mesh role is ``leader`` (``MemberFacts.roles``, the
       role the member joined with; never inferred from a handle) reaches,
       and is reached by, every member it is not blacklisted with;
    5. a whitelisted pair is connected;
    6. siblings connect: two members with the same parent, the roots the
       operator started (no parent, no ``orphan_of``) among themselves, and
       orphans of the same lost parent among themselves. An orphan is not a
       root's sibling (the ``cflow/responders.py`` reading, claunch-u3hmg);
    7. anything else is not connected.

    A handle that is not a member is connected to everyone: it is not in this
    graph to be cut from it (the operator at a CLI, the policy engine).

    Lineage is one generation: a grandparent is not reached by rule 2 or 6.
    """

    name: str = "default"
    whitelist: Dict[str, dict] = field(default_factory=dict)
    blacklist: Dict[str, dict] = field(default_factory=dict)
    #: Bumped by every write to either list (:meth:`set_pair`, :meth:`forget`,
    #: :meth:`touch`). A caller that caches :meth:`connected` keys its cache on
    #: this, because none of the mesh's other invalidation counters sees a
    #: link-table write: ``Mesh.isolate`` calls :meth:`set_pair` directly,
    #: without the ``_persist_def`` that raises ``def_rev`` (claunch-fq9uj).
    rev: int = 0

    LEADER = "leader"

    # -- the question ---------------------------------------------------- #
    def structural(
        self, a: str, b: str, fa: MemberFacts, fb: MemberFacts,
        kin: Optional[KinLookup] = None,
    ) -> Optional[bool]:
        """Rule 2 for two members: True when they are direct parent/child
        (by ``parent`` or ``kin``) -- the pairs no list overrides. None
        otherwise; the blacklist, the leader rule, the whitelist and the
        sibling rule decide those, in that order."""
        if fa.parent == b or fb.parent == a:
            return True
        if kin is not None and kin(a, b):
            return True
        return None

    def _leads(self, fa: MemberFacts, fb: MemberFacts) -> bool:
        return self.LEADER in fa.roles or self.LEADER in fb.roles

    @staticmethod
    def _siblings(fa: MemberFacts, fb: MemberFacts) -> bool:
        if fa.parent or fb.parent:
            return bool(fa.parent) and fa.parent == fb.parent
        # Neither has a parent in the roster: roots with roots, orphans of
        # one lost parent with each other, and never a root with an orphan.
        return (fa.orphan_of or None) == (fb.orphan_of or None)

    def connected(
        self, a: str, b: str, facts: FactsLookup, kin: Optional[KinLookup] = None
    ) -> bool:
        if a == b:
            return True
        fa, fb = facts(a), facts(b)
        if fa is None or fb is None:
            return True
        return self.connected_facts(a, b, fa, fb, kin)

    def connected_facts(
        self, a: str, b: str, fa: MemberFacts, fb: MemberFacts,
        kin: Optional[KinLookup] = None,
    ) -> bool:
        """:meth:`connected` with both members' facts already read -- the form
        a whole-roster table uses."""
        forced = self.structural(a, b, fa, fb, kin)
        if forced is not None:
            return forced
        key = pair_key(a, b)
        if key in self.blacklist:
            return False
        if self._leads(fa, fb):
            return True
        if key in self.whitelist:
            return True
        return self._siblings(fa, fb)

    def default_connected(
        self, a: str, b: str, facts: FactsLookup, kin: Optional[KinLookup] = None
    ) -> bool:
        """What the rule alone answers, ignoring both lists."""
        if a == b:
            return True
        fa, fb = facts(a), facts(b)
        if fa is None or fb is None:
            return True
        forced = self.structural(a, b, fa, fb, kin)
        if forced is not None:
            return forced
        return self._leads(fa, fb) or self._siblings(fa, fb)

    def forced(
        self, a: str, b: str, facts: FactsLookup, kin: Optional[KinLookup] = None
    ) -> bool:
        """Whether rules 1-2 connect the pair, which no blacklist entry can
        undo."""
        if a == b:
            return True
        fa, fb = facts(a), facts(b)
        if fa is None or fb is None:
            return True
        return bool(self.structural(a, b, fa, fb, kin))

    def lonely(
        self,
        handles: Iterable[str],
        members: Iterable[str],
        facts: Dict[str, MemberFacts],
        kin: Optional[KinLookup] = None,
    ) -> Set[str]:
        """:meth:`LinkStrategy.lonely` from the rule's structure: a member
        with a parent or a child in the roster, a leader to reach, a sibling,
        or a whitelist entry is not alone. Only a member none of those clears
        is checked pair by pair — so a roster of thousands costs one pass, not
        one pass per member (the join and sync paths ask this every time)."""
        roster = [h for h in members if h in facts]
        parents = {f.parent for f in facts.values() if f.parent}
        leaders = [h for h in roster if self.LEADER in facts[h].roles]
        groups: Dict[tuple, int] = {}

        def group(f: MemberFacts) -> tuple:
            return ("p", f.parent) if f.parent else ("o", f.orphan_of or None)

        for h in roster:
            g = group(facts[h])
            groups[g] = groups.get(g, 0) + 1
        listed: Dict[str, Set[str]] = {}
        for key in self.whitelist:
            a, b = key.split("|")
            listed.setdefault(a, set()).add(b)
            listed.setdefault(b, set()).add(a)
        cut: Dict[str, int] = {}
        for key in self.blacklist:
            for h in key.split("|"):
                cut[h] = cut.get(h, 0) + 1
        siblings_rule = type(self)._siblings is DefaultStrategy._siblings
        out: Set[str] = set()
        for h in handles:
            f = facts.get(h)
            if f is None:
                continue
            if f.parent in facts or h in parents:
                continue
            if any(x != h and pair_key(h, x) not in self.blacklist for x in leaders):
                continue
            if self.LEADER in f.roles and len(roster) - 1 > cut.get(h, 0):
                continue
            if any(o in facts for o in listed.get(h, ())):
                continue
            # More siblings than cuts naming h: at least one sibling is open.
            # (Only for this class's sibling rule; a subclass that changes it
            # gets the pair-by-pair check below.)
            if siblings_rule and groups.get(group(f), 0) - 1 > cut.get(h, 0):
                continue
            if not any(
                o != h and self.connected_facts(h, o, f, facts[o], kin)
                for o in roster
            ):
                out.add(h)
        return out

    # -- decisions ------------------------------------------------------- #
    def set_pair(
        self,
        a: str,
        b: str,
        *,
        enabled: bool,
        facts: FactsLookup,
        kin: Optional[KinLookup] = None,
        meta: Optional[dict] = None,
    ) -> bool:
        key = pair_key(a, b)
        record = dict(meta or {})
        record.setdefault("at", time.time())
        before = (key in self.whitelist, key in self.blacklist)
        if enabled:
            self.blacklist.pop(key, None)
            if self.default_connected(a, b, facts, kin):
                # The rule already connects it: an entry would say nothing,
                # and would outlive the lineage that made it redundant.
                self.whitelist.pop(key, None)
            else:
                self.whitelist[key] = record
        else:
            self.whitelist.pop(key, None)
            self.blacklist[key] = record
        changed = before != (key in self.whitelist, key in self.blacklist)
        if changed:
            self.rev += 1
        return changed

    def forget(self, members: Iterable[str]) -> int:
        keep = set(members)
        dropped = 0
        for table in (self.whitelist, self.blacklist):
            for key in [k for k in table if any(h not in keep for h in k.split("|"))]:
                del table[key]
                dropped += 1
        if dropped:
            self.rev += 1
        return dropped

    def touch(self) -> None:
        """Say that this strategy's answer may have changed.

        The escape hatch for a write that does not go through :meth:`set_pair`
        or :meth:`forget` — a caller that edits ``whitelist``/``blacklist``
        directly, or one that swaps the strategy under a cache keyed on
        :attr:`rev`. ``rev`` is process-local and monotonic per object, so a
        replacement object starting at 0 cannot collide with the one it
        replaced as long as the reader also keys on the object's identity.
        """
        self.rev += 1

    def entry(self, a: str, b: str) -> Optional[Tuple[str, dict]]:
        key = pair_key(a, b)
        if key in self.blacklist:
            return "blacklist", self.blacklist[key]
        if key in self.whitelist:
            return "whitelist", self.whitelist[key]
        return None

    # -- persistence ----------------------------------------------------- #
    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "whitelist": {k: dict(v) for k, v in sorted(self.whitelist.items())},
            "blacklist": {k: dict(v) for k, v in sorted(self.blacklist.items())},
        }

    @classmethod
    def from_dict(cls, doc: dict) -> "DefaultStrategy":
        doc = doc if isinstance(doc, dict) else {}
        return cls(
            whitelist=_read_list(doc.get("whitelist")),
            blacklist=_read_list(doc.get("blacklist")),
        )

    def summary(self) -> dict:
        return {
            "name": self.name,
            "whitelist": len(self.whitelist),
            "blacklist": len(self.blacklist),
        }


def blacklist_note(a: str, b: str, mesh: str, meta: Optional[dict]) -> str:
    """The sentence a refusal gives for a blacklisted pair: who cut it, when,
    and why -- the entry's own record, so the sender can see the decision it
    is up against rather than only that it cannot send."""
    meta = meta or {}
    reason = str(meta.get("reason") or "").strip() or "none given"
    by = str(meta.get("by") or "").strip() or "an operator"
    at = meta.get("at")
    when = ""
    if isinstance(at, (int, float)):
        when = " at " + datetime.fromtimestamp(float(at), timezone.utc).isoformat(
            timespec="seconds")
    return (
        f"{a} cannot message {b} in mesh {mesh}: the pair is blacklisted "
        f"(reason: {reason}; by {by}{when})"
    )


#: Every strategy a mesh may name, by ``name``.
STRATEGIES: Dict[str, Type[LinkStrategy]] = {DefaultStrategy.name: DefaultStrategy}


def default_strategy() -> LinkStrategy:
    return DefaultStrategy()


def strategy_from_dict(doc) -> LinkStrategy:
    """Read a persisted or relayed ``link_strategy``. An unknown name falls
    back to the default with a log line rather than refusing the mesh."""
    if not isinstance(doc, dict):
        return default_strategy()
    name = str(doc.get("name") or DefaultStrategy.name)
    cls = STRATEGIES.get(name)
    if cls is None:
        log.warning("unknown mesh link strategy %r; using %r", name, DefaultStrategy.name)
        cls = DefaultStrategy
    return cls.from_dict(doc)


# ---------------------------------------------------------------------- #
# migration from the stored member table
# ---------------------------------------------------------------------- #
def used_pairs_from_log(path: Path) -> Dict[str, int]:
    """Member pairs that exchanged at least one message in a mesh log
    (``log.jsonl``: ``from``, and ``to`` a handle or a list of them), with
    the message count."""
    used: Dict[str, int] = {}
    try:
        handle = open(path, encoding="utf-8")
    except OSError:
        return used
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            sender = row.get("from")
            to = row.get("to")
            targets = to if isinstance(to, list) else [to]
            if not isinstance(sender, str) or not sender:
                continue
            for target in targets:
                if isinstance(target, str) and target and target != sender:
                    key = pair_key(sender, target)
                    used[key] = used.get(key, 0) + 1
    return used


@dataclass
class Migration:
    """What :func:`migrate_member_edges` decided, for the log and the dry run."""

    strategy: DefaultStrategy
    stored_true: int = 0
    stored_false: int = 0
    used_true: int = 0
    granted: int = 0
    dropped_default: int = 0
    stale: int = 0

    def summary(self) -> dict:
        return {
            "stored_true": self.stored_true,
            "stored_false": self.stored_false,
            "used_true": self.used_true,
            "granted": self.granted,
            "dropped_default": self.dropped_default,
            "stale": self.stale,
            "whitelist": len(self.strategy.whitelist),
            "blacklist": len(self.strategy.blacklist),
        }


def migrate_member_edges(
    member_edges: Dict[str, bool],
    *,
    members: Iterable[str],
    wire_requests: Optional[Dict[str, dict]] = None,
    used: Optional[Dict[str, int]] = None,
    facts: Optional[FactsLookup] = None,
    kin: Optional[KinLookup] = None,
) -> Migration:
    """Turn a stored member table into a :class:`DefaultStrategy`.

    The table cannot say who made an edge -- the ``auto_link`` rules wrote
    nearly all of it -- so the exceptions are taken from what was *used*: a
    connected pair that exchanged at least one message (``used``) is kept on
    the whitelist, and so is every granted wire request (somebody asked for
    it and somebody approved it). Every other stored edge is dropped. The
    cuts are not carried over: on the mesh this was written for, 681 of 682
    were the landing channel's own isolation loop (claunch-noib2).

    With ``facts`` the pairs the default rule already connects are left off
    the whitelist; without it (no lineage at hand) they are kept, which is
    redundant but connects nothing the old table did not.
    """
    roster = set(members)
    used = used or {}
    strategy = DefaultStrategy()
    out = Migration(strategy=strategy)

    def keep(key: str, meta: dict) -> None:
        a, b = key.split("|")
        if facts is not None and strategy.default_connected(a, b, facts, kin):
            out.dropped_default += 1
            return
        strategy.whitelist[key] = meta

    for raw_key, value in member_edges.items():
        ends = str(raw_key).split("|")
        if len(ends) != 2 or ends[0] == ends[1]:
            continue
        if value:
            out.stored_true += 1
        else:
            out.stored_false += 1
            continue
        if not all(h in roster for h in ends):
            out.stale += 1
            continue
        key = pair_key(*ends)
        if key in used:
            out.used_true += 1
            keep(key, {"by": "migration", "reason": "used", "messages": used[key]})
    for raw_key, request in (wire_requests or {}).items():
        if not isinstance(request, dict) or request.get("state") != "granted":
            continue
        ends = str(raw_key).split("|")
        if len(ends) != 2 or not all(h in roster for h in ends):
            continue
        key = pair_key(*ends)
        out.granted += 1
        if key not in strategy.whitelist:
            keep(key, {
                "by": str(request.get("decided_by") or "migration"),
                "reason": "granted wire request",
            })
    return out


__all__ = [
    "DefaultStrategy",
    "FactsLookup",
    "KinLookup",
    "LinkStrategy",
    "MemberFacts",
    "Migration",
    "STRATEGIES",
    "default_strategy",
    "migrate_member_edges",
    "pair_key",
    "strategy_from_dict",
    "used_pairs_from_log",
]
