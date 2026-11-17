"""The reference graph (claunch-5cijd.15): which record points at which.

Sessions, issues, thread messages, QA questions, gates, commits, PRs,
reports, files and mesh messages refer to each other. This module turns
those references into edges of an append-only graph
(:mod:`refgraph_store`), which the context page (claunch-5cijd.12/.13) reads
for a stretch's references, edges between lanes, and reverse lookups.

Nodes are ``kind:id`` strings:

==========  ================================  ==========================
kind        id                                example
==========  ================================  ==========================
session     session name                      ``session:s7341-h``
issue       board id                          ``issue:claunch-5cijd.15``
thread      thread id                         ``thread:th-6b1831``
tmsg        thread message id                 ``tmsg:m-61fe899b``
qa          QA question id                    ``qa:qa-1a2b3c4d``
gate        cflow2 ask id                     ``gate:ask2-...``
mesh        mesh message id                   ``mesh:msg-392af4ef7845``
commit      full commit sha                   ``commit:212c1964e8e9...``
pr          ``<repo slug>#<n>``               ``pr:RnIAgentDev/claunch#1230``
knowledge   knowledge record id               ``knowledge:k-...``
segment     ctxsum segment id                 ``segment:42``
file        repository path                   ``file:src/claude_launcher/...``
report      report id                         ``report:...``
==========  ================================  ==========================

Two sources (``src``), told apart on every row:

- ``code`` -- deterministic extractors (:mod:`refgraph_extract`): spawn
  parents, the board's assignee/dependency fields, ``Claunch-Session``
  commit trailers, mesh and thread ``reply_to``, thread/QA links
  (:mod:`talk_links`), knowledge ``refs``, and ids written in text.
- ``model`` -- relations the context summary's segment pass proposes in the
  same call that writes the segment summary (:func:`model_candidates`). Each
  carries a quote of the source text and a confidence.

Existence. An edge is recorded only when both ends exist in their own
store (the board, the thread store, git, the session records): a
:class:`Resolver` answers that per kind. A string that does not resolve is
not an edge; it is counted per kind (``refgraph_store.Graph.
count_unresolved``). A board id picks its board by prefix; a commit hash
must be at least :data:`MIN_SHA` characters and exist in the repository.

Titles and states are not copied into the graph: the read API looks them up
in the source at answer time (:meth:`Resolver.describe`).
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .refgraph_store import SRC_CODE, SRC_MODEL

KINDS = ("session", "issue", "thread", "tmsg", "qa", "gate", "mesh", "commit",
         "pr", "knowledge", "segment", "file", "report")

#: Shortest commit hash accepted (issue body: "7자 이상").
MIN_SHA = 7

#: Relations an extractor writes. Model candidates may use :data:`MODEL_RELS`.
REL_SPAWNED = "spawned"        # session -> child session
REL_ASSIGNED = "assigned"      # issue -> session
REL_PARENT = "parent_of"       # issue -> child issue
REL_BLOCKS = "blocks"          # blocker issue -> blocked issue
REL_RELATED = "related"        # issue -> issue (other dependency types)
REL_COMMITTED = "committed"    # session -> commit (Claunch-Session trailer)
REL_REPLY = "reply_to"         # message -> the message it answers
REL_IN = "in"                  # message -> its thread
REL_SUBJECT = "subject"        # thread -> the QA question it discusses
REL_FILED = "filed_from"       # QA question -> the thread it was filed from
REL_REFS = "refs"              # knowledge record -> what it cites
REL_MENTIONS = "mentions"      # record -> an id written in its text
REL_AUTHORED = "authored"      # session -> message it sent

#: Relations a model candidate may carry (MODEL SAMPLE JUDGMENT, rule 1: a
#: person judged 20 samples; ``mentions``, ``answers`` and ``implements``
#: repeated the deterministic edges or named the wrong relation).
MODEL_RELS = ("decides", "blocks", "fixes", "follows", "caused-by")
#: Lowest confidence a model edge is recorded with (rule 3).
MODEL_MIN_CONF = 0.6

# --------------------------------------------------------------------------- #
# ids in text
# --------------------------------------------------------------------------- #
_EDGE_L = r"(?<![\w-])"
_EDGE_R = r"(?![\w-])"
#: Fixed-shape ids, per kind (the mints: qa/store.py, threads/store.py,
#: cflow2 asks, the mesh queue).
ID_PATTERNS: Dict[str, re.Pattern] = {
    "qa": re.compile(_EDGE_L + r"qa-[0-9a-f]{8}" + _EDGE_R, re.I),
    "thread": re.compile(_EDGE_L + r"th-[0-9a-f]{6,12}" + _EDGE_R, re.I),
    "tmsg": re.compile(_EDGE_L + r"m-[0-9a-f]{8,12}" + _EDGE_R, re.I),
    "gate": re.compile(_EDGE_L + r"ask2-[0-9a-z][0-9a-z-]{3,40}[0-9a-z]" + _EDGE_R, re.I),
    "mesh": re.compile(_EDGE_L + r"msg-[0-9a-f]{8,16}" + _EDGE_R, re.I),
}
#: A run of hex characters that may be a commit hash; it must hold a digit
#: and a letter so English words (``defaced``) and numbers are not read as one.
SHA_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{%d,40}(?![0-9A-Za-z])" % MIN_SHA)
_SHA_DIGIT = re.compile(r"[0-9]")
_SHA_ALPHA = re.compile(r"[a-f]")
#: ``<prefix>-<hash>[.<n>...]`` -- a board id; the prefix decides the board.
BOARD_TAIL = r"-[0-9a-z]{3,8}(?:\.[0-9]+)*"
#: ``Claunch-Session: <name>`` trailer line.
TRAILER_RE = re.compile(r"^Claunch-Session:\s*(\S+)", re.M)


def node(kind: str, ident: Any) -> str:
    return f"{kind}:{ident}"


def split(node_id: str) -> Tuple[str, str]:
    kind, _, ident = str(node_id).partition(":")
    return kind, ident


def board_pattern(prefixes: Iterable[str]) -> Optional[re.Pattern]:
    """The regex that finds board ids of the boards whose prefixes are given,
    longest prefix first (``gds6`` before ``gds``)."""
    pfx = sorted({p for p in prefixes if p}, key=len, reverse=True)
    if not pfx:
        return None
    alt = "|".join(re.escape(p) for p in pfx)
    return re.compile(_EDGE_L + r"(?:" + alt + r")" + BOARD_TAIL + _EDGE_R)


def ids_in(text: Any, *, board_prefixes: Iterable[str] = (),
           sessions: Optional[Callable[[str], bool]] = None) -> List[Tuple[str, str]]:
    """``(kind, raw id)`` pairs written in ``text``, first mention first,
    each once. Nothing is checked here: :class:`Resolver` decides which
    exist. Commit hashes are lowercase hex of :data:`MIN_SHA` or more
    characters holding both a digit and a letter."""
    if not isinstance(text, str) or not text:
        return []
    found: List[Tuple[int, str, str]] = []
    taken: List[Tuple[int, int]] = []

    def free(span: Tuple[int, int]) -> bool:
        return all(span[1] <= a or span[0] >= b for a, b in taken)

    pat = board_pattern(board_prefixes)
    if pat is not None:
        for m in pat.finditer(text):
            found.append((m.start(), "issue", m.group(0)))
            taken.append(m.span())
    for kind, rx in ID_PATTERNS.items():
        for m in rx.finditer(text):
            if free(m.span()):
                found.append((m.start(), kind, m.group(0).lower()))
                taken.append(m.span())
    for m in SHA_RE.finditer(text):
        raw = m.group(0)
        if free(m.span()) and _SHA_DIGIT.search(raw) and _SHA_ALPHA.search(raw):
            found.append((m.start(), "commit", raw))
            taken.append(m.span())
    found.sort()
    out: List[Tuple[str, str]] = []
    for _, kind, raw in found:
        if (kind, raw) not in out:
            out.append((kind, raw))
    return out


# --------------------------------------------------------------------------- #
# existence
# --------------------------------------------------------------------------- #
#: A lookup answers one kind: the raw id -> the canonical id when it exists
#: (a short sha -> the full sha), ``None`` when it does not. It may raise;
#: the resolver then treats the id as unresolved.
Lookup = Callable[[str], Optional[str]]


class Resolver:
    """Existence checks per node kind, cached for one pass.

    ``lookups`` maps a kind to its :data:`Lookup`. ``boards`` maps a board
    prefix to the lookup of that board: an issue id goes to the board its
    prefix names, and an id whose prefix no board has does not resolve.
    ``describers`` (optional, per kind) return ``{title, status}`` for the
    read API. A kind with no lookup resolves nothing."""

    def __init__(self, lookups: Optional[Dict[str, Lookup]] = None, *,
                 boards: Optional[Dict[str, Lookup]] = None,
                 describers: Optional[Dict[str, Callable[[str], Optional[Dict[str, Any]]]]] = None
                 ) -> None:
        self.lookups = dict(lookups or {})
        self.boards = dict(boards or {})
        self.describers = dict(describers or {})
        self._cache: Dict[Tuple[str, str], Optional[str]] = {}

    @property
    def board_prefixes(self) -> List[str]:
        return list(self.boards)

    def board_of(self, issue_id: str) -> Optional[str]:
        """The prefix of the board ``issue_id`` belongs to (longest match)."""
        for prefix in sorted(self.boards, key=len, reverse=True):
            if issue_id.startswith(prefix + "-"):
                return prefix
        return None

    def _lookup(self, kind: str, raw: str) -> Optional[str]:
        if kind == "issue":
            prefix = self.board_of(raw)
            fn = self.boards.get(prefix) if prefix else None
        elif kind == "commit":
            if len(raw) < MIN_SHA or not re.fullmatch(r"[0-9a-f]+", raw):
                return None
            fn = self.lookups.get(kind)
        else:
            fn = self.lookups.get(kind)
        if fn is None:
            return None
        try:
            got = fn(raw)
        except Exception:  # noqa: BLE001 -- an unreadable store confirms nothing
            return None
        return str(got) if got else None

    def resolve(self, kind: str, raw: Any) -> Optional[str]:
        """The node string of ``raw`` as a ``kind``, or ``None`` when it does
        not exist in its store."""
        raw = str(raw or "").strip()
        if not raw or kind not in KINDS:
            return None
        key = (kind, raw)
        if key not in self._cache:
            self._cache[key] = self._lookup(kind, raw)
        got = self._cache[key]
        return None if got is None else node(kind, got)

    def resolve_node(self, node_id: Any) -> Optional[str]:
        kind, ident = split(str(node_id or ""))
        return self.resolve(kind, ident)

    def resolve_any(self, raw: Any, *, sessions_too: bool = True) -> Optional[str]:
        """A bare id of unknown kind (a model candidate's end): the kind its
        shape says, or a session name."""
        raw = str(raw or "").strip()
        if ":" in raw and split(raw)[0] in KINDS:
            return self.resolve_node(raw)
        hits = ids_in(raw, board_prefixes=self.board_prefixes)
        if len(hits) == 1 and hits[0][1] in (raw, raw.lower()):
            return self.resolve(*hits[0])
        if sessions_too and re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", raw):
            return self.resolve("session", raw)
        return None

    def describe(self, node_id: str) -> Dict[str, Any]:
        """``{title, status}`` read from the source now, or ``{}``."""
        kind, ident = split(node_id)
        fn = self.describers.get(kind)
        if fn is None:
            return {}
        try:
            return dict(fn(ident) or {})
        except Exception:  # noqa: BLE001
            return {}


class Tally:
    """Unresolved strings of one pass: the distinct raw strings per kind
    (``raws``), how many that is (``counts``) and one sample each. The
    store counts a string once per day (:meth:`Graph.count_unresolved`),
    so a pass that reads a source whole again adds nothing it saw before."""

    def __init__(self) -> None:
        self.raws: Dict[str, set] = {}
        self.samples: Dict[str, str] = {}

    @property
    def counts(self) -> Dict[str, int]:
        return {k: len(v) for k, v in self.raws.items()}

    def miss(self, kind: str, raw: str) -> None:
        self.raws.setdefault(kind, set()).add(str(raw))
        self.samples.setdefault(kind, str(raw))

    def merge(self, other: "Tally") -> None:
        for k, v in other.raws.items():
            self.raws.setdefault(k, set()).update(v)
            self.samples.setdefault(k, other.samples.get(k, ""))


def edge(src_node: str, rel: str, dst_node: str, *, at: float, evidence: str = "",
         src: str = SRC_CODE, conf: Optional[float] = None, quote: str = "") -> Dict[str, Any]:
    return {"from": src_node, "rel": rel, "to": dst_node, "at": at, "src": src,
            "evidence": evidence, "conf": conf, "quote": quote}


def checked(resolver: Resolver, tally: Tally, src_kind: str, src_raw: Any, rel: str,
            dst_kind: str, dst_raw: Any, *, at: float, evidence: str = ""
            ) -> Optional[Dict[str, Any]]:
    """An edge between two raw ids when both resolve; the end that does not
    is counted in ``tally`` and no edge comes back."""
    a = resolver.resolve(src_kind, src_raw)
    if a is None:
        tally.miss(src_kind, str(src_raw))
    b = resolver.resolve(dst_kind, dst_raw)
    if b is None:
        tally.miss(dst_kind, str(dst_raw))
    if a is None or b is None or a == b:
        return None
    return edge(a, rel, b, at=at, evidence=evidence)


def mention_edges(resolver: Resolver, tally: Tally, from_node: str, text: Any, *,
                  at: float, evidence: str = "") -> List[Dict[str, Any]]:
    """``mentions`` edges from ``from_node`` (already confirmed) to every id
    written in ``text`` that exists. The ids that do not are counted."""
    out = []
    for kind, raw in ids_in(text, board_prefixes=resolver.board_prefixes):
        target = resolver.resolve(kind, raw)
        if target is None:
            tally.miss(kind, raw)
        elif target != from_node:
            out.append(edge(from_node, REL_MENTIONS, target, at=at, evidence=evidence))
    return out


# --------------------------------------------------------------------------- #
# model candidates (the segment summary's "relations")
# --------------------------------------------------------------------------- #
#: Candidates read from one segment summary.
MODEL_MAX = 8
QUOTE_MAX = 200

#: The output-format line the segment prompt adds (``ctxsum.segment_parts``).
MODEL_FORMAT = (
    '"relations": [{"from": "id", "rel": "' + "|".join(MODEL_RELS) + '", '
    '"to": "id", "quote": "그 관계를 보여 주는 원문 인용, 200자 이내", '
    '"conf": 0.0~1.0}] (최대 8개)'
)
MODEL_RULE = (
    "- relations에는 이 구간에 원문으로 적힌 id(이슈 id, m-…, qa-…, ask2-…, msg-…, "
    "th-…, 커밋 해시, 세션 이름) 사이의 관계만 적는다. 이 세션 자신은 \"self\"로 적는다. "
    "quote는 그 관계가 드러난 원문을 그대로 옮긴다. 근거가 없으면 빈 목록으로 둔다.\n"
    "- rel은 decides(결정), blocks(막음), fixes(고침), follows(뒤따름), caused-by(원인) "
    "가운데 하나다. 단순 언급·스폰·작성·소속처럼 원문의 형식에서 바로 읽히는 관계는 적지 않는다. "
    "decides의 to는 그 결정이 답한 질문·이슈가 있으면 그 id를 쓴다.\n"
)


def model_candidates(doc: Any) -> List[Dict[str, Any]]:
    """The relation candidates of a parsed segment answer, as the model gave
    them: dicts with ``from``, ``rel``, ``to``, ``quote`` and ``conf``
    (0..1). A candidate missing an end, a relation, a quote or a confidence
    is dropped; at most :data:`MODEL_MAX`. Which become edges is
    :func:`model_edges`' rule."""
    raw = doc.get("relations") if isinstance(doc, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        a, b = str(item.get("from") or "").strip(), str(item.get("to") or "").strip()
        rel = str(item.get("rel") or "").strip().lower().replace("_", "-")
        quote = re.sub(r"\s+", " ", str(item.get("quote") or "")).strip()[:QUOTE_MAX]
        try:
            conf = float(item.get("conf"))
        except (TypeError, ValueError):
            conf = None
        if not (a and b and quote and rel) or conf is None:
            continue
        out.append({"from": a, "rel": rel, "to": b, "quote": quote,
                    "conf": max(0.0, min(1.0, conf))})
        if len(out) >= MODEL_MAX:
            break
    return out


#: Tally kinds of the candidates the rules drop (counted with the
#: unresolved ends, ``src=model``).
DROP_REL, DROP_CONF, DROP_CODE = "drop:rel", "drop:conf", "drop:code"


def model_edges(candidates: Sequence[Dict[str, Any]], resolver: Resolver, tally: Tally, *,
                session: str, segment_id: Any, at: float,
                has_code: Optional[Callable[[str, str], bool]] = None) -> List[Dict[str, Any]]:
    """Edges of the candidates that pass the rules, with ``src=model`` and
    the segment as evidence (MODEL SAMPLE JUDGMENT):

    1. ``rel`` is one of :data:`MODEL_RELS` -- else counted ``drop:rel``;
    2. ``conf`` is at least :data:`MODEL_MIN_CONF` -- else ``drop:conf``;
    3. both ends exist (``self`` is the session) -- an end that does not is
       counted under its kind;
    4. no ``src=code`` edge joins the two nodes, either way (``has_code``)
       -- else ``drop:code``."""
    out = []
    for c in candidates:
        if c["rel"] not in MODEL_RELS:
            tally.miss(DROP_REL, c["rel"])
            continue
        if c["conf"] < MODEL_MIN_CONF:
            tally.miss(DROP_CONF, f"{c['rel']} {c['conf']}")
            continue
        ends = []
        for raw in (c["from"], c["to"]):
            if raw.lower() == "self":
                got = resolver.resolve("session", session)
            else:
                got = resolver.resolve_any(raw)
            if got is None:
                kinds = ids_in(raw, board_prefixes=resolver.board_prefixes)
                tally.miss(kinds[0][0] if kinds else "unknown", raw)
            ends.append(got)
        if None in ends or ends[0] == ends[1]:
            continue
        if has_code is not None and has_code(ends[0], ends[1]):
            tally.miss(DROP_CODE, f"{ends[0]} {ends[1]}")
            continue
        out.append(edge(ends[0], c["rel"], ends[1], at=at, src=SRC_MODEL,
                        evidence=node("segment", segment_id), conf=c["conf"],
                        quote=c["quote"]))
    return out
