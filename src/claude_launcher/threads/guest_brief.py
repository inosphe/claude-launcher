"""A thread guest's role brief and its built-in presets (claunch-c6uni).

A guest used to be a reviewer and advisor and nothing else: every block
typed into it said so in the same fixed words, and a guest asked to take part
in the work refused, quoting them. The person (or the thread's owner) now
gives each guest a brief when inviting it and may rewrite it later; the guest
is told the new brief when it changes.

The brief is the guest's role paragraph only. What the store enforces for
every guest stays the same whatever the brief says: a guest may not close,
rename or invite into the thread, and may not ask the person through it
(thread_ask). Those lines are not part of a preset.

An empty brief is the reviewer preset -- the role guests always had -- so a
thread written before briefs existed reads exactly as before.

Presets are the daemon's one list: the threads pane reads them from
``GET /api/threads/guest-presets`` and the MCP tool names their ids, so the
web form and an agent's invite pick from the same words. A preset's text
names the owner as ``{owner}``; :func:`render` fills it in.
"""
from __future__ import annotations

from typing import Optional

#: Longest brief kept, in characters. A brief is typed into the guest with
#: every block that carries its role, so it is a paragraph, not a document.
MAX_BRIEF = 4000

REVIEWER = "reviewer"
INVESTIGATOR = "investigator"
COLLABORATOR = "collaborator"
CUSTOM = "custom"

#: The built-in presets, in the order the pane offers them. ``label`` is what
#: the person reads (Korean), ``text`` what the guest reads.
PRESETS: tuple[dict, ...] = (
    {
        "id": REVIEWER,
        "label": "리뷰·조언",
        "summary": "대화를 읽고 리뷰 의견과 조언만 쓴다. 작업은 소유 세션이 한다.",
        "text": ("Your role here is reviewer and advisor only: read the conversation and give review "
                 "comments and advice in this thread. Do not carry out the thread's work yourself -- no "
                 "edits, commits, commands or child sessions for it; {owner} does the work. Do not use the "
                 "QA tools (qa_*) for this thread: a question for the user goes into your reply here."),
    },
    {
        "id": INVESTIGATOR,
        "label": "조사·측정",
        "summary": "명령 실행·측정·코드 읽기로 근거를 모아 보고한다. 코드는 고치지 않는다.",
        "text": ("Your role here is investigator: answer the thread's questions with evidence you gather "
                 "yourself -- read code and logs, run read-only commands and measurements, reproduce in a "
                 "scratch directory -- and report what you found, with the commands and files it stands on, "
                 "in this thread. Do not edit {owner}'s checkout, commit, or take over its work; {owner} "
                 "decides what to change. A question for the user goes into your reply here."),
    },
    {
        "id": COLLABORATOR,
        "label": "협업(직접 작업)",
        "summary": "요청받은 부분을 자기 워크트리·브랜치에서 직접 구현·커밋한다. 소유 세션과 조율한다.",
        "text": ("Your role here is collaborator: take part in the work this thread is about, not only "
                 "advise on it. When the user or {owner} asks you to do a piece of it, do it -- edit, run "
                 "commands and tests, commit, and spawn child sessions if the piece needs them -- in your own "
                 "worktree and branch, never in {owner}'s checkout. Say in this thread what you are taking "
                 "before you start and report what you did (branch, commit hashes, test results) when it is "
                 "done, so {owner} can merge or build on it. Agree with {owner} who touches which files. "
                 "A question for the user goes into your reply here."),
    },
    {
        "id": CUSTOM,
        "label": "직접 입력",
        "summary": "역할 지시문을 직접 쓴다.",
        "text": "",
    },
)

_BY_ID = {p["id"]: p for p in PRESETS}


class BriefError(ValueError):
    """A brief or preset the store refuses."""


def preset(pid: Optional[str]) -> Optional[dict]:
    """The preset named ``pid`` (None for an unknown or empty id)."""
    return _BY_ID.get(str(pid or "").strip())


def normalise(brief, preset_id) -> tuple[str, str]:
    """``(brief, preset)`` as the store keeps them.

    ``preset_id`` must be a known id or empty. A brief given without a preset
    is ``custom``; a preset given without a brief takes the preset's text
    (with ``{owner}`` left for :func:`render`). An empty pair is the default:
    ``("", "")``, read as the reviewer preset."""
    pid = str(preset_id or "").strip()
    if pid and pid not in _BY_ID:
        raise BriefError(f"unknown guest preset {pid!r}; known: {', '.join(_BY_ID)}")
    if brief is None:
        text = ""
    elif isinstance(brief, str):
        text = brief.strip()
    else:
        raise BriefError("brief must be a string")
    if len(text) > MAX_BRIEF:
        raise BriefError(f"brief is {len(text)} characters; at most {MAX_BRIEF}")
    if not text and pid:
        text = _BY_ID[pid]["text"]
        if not text:
            raise BriefError("the custom preset needs a brief: write the guest's role")
    if text and not pid:
        pid = CUSTOM
    return text, pid


def render(brief: Optional[str], owner: str) -> str:
    """The role paragraph a guest reads: its brief, or the reviewer preset
    when it has none, with ``{owner}`` named."""
    text = str(brief or "").strip() or _BY_ID[REVIEWER]["text"]
    return text.replace("{owner}", owner or "the owner")


def label(preset_id: Optional[str], brief: Optional[str] = None) -> str:
    """A short name of the role for the person and for the owner's blocks."""
    p = preset(preset_id)
    if p:
        return p["label"]
    return _BY_ID[REVIEWER]["label"] if not str(brief or "").strip() else _BY_ID[CUSTOM]["label"]


def role_name(preset_id: Optional[str], brief: Optional[str] = None) -> str:
    """The role in English, for the blocks typed into sessions."""
    pid = preset_id if preset(preset_id) else (REVIEWER if not str(brief or "").strip() else CUSTOM)
    return {REVIEWER: "reviewer and advisor", INVESTIGATOR: "investigator",
            COLLABORATOR: "collaborator", CUSTOM: "custom role"}[pid]


def catalogue() -> list[dict]:
    """The presets as the pane reads them."""
    return [dict(p) for p in PRESETS]
