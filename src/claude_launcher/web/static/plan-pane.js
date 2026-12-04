/* Session plan (claunch-7jzp8): the terminal's split pane (app.js openSplit
   "plan") over /api/plan. The session writes its plan with the plan_* MCP
   tools -- steps of one to a few lines, decisions whose options each carry
   an expected effect and a risk, and the closure items (checks a person
   makes by hand, followup candidates) that keep it open. Here the user reads
   it, picks a branch, checks an item, disposes of a followup or comments;
   each is typed into the session (daemon/plan_api.py). Section headings,
   chips and one-line titles use textContent; the body lines a session writes
   (a step's detail, the plan's goal, an option's effect and risk) draw
   through the page's markdown renderer (app.js mdInto / mdInline, which
   build nodes and never parse HTML) and fall back to textContent where that
   renderer is not loaded (claunch-ok72g.2).

   Every decision names the node's rev the pane last read; a 409 means the
   session reworded it, and the pane reloads so the user decides on what it
   says now. A note being typed is kept per node across polls.

   The 5 s poll redraws the pane from scratch (claunch-nerp0). That redraw no
   longer takes the user's focus with it: a poll that arrives while a field of
   this pane is focused draws nothing (the next one after the field is left
   does), and the control the user was on is found again by its
   data-plan-key after a redraw, so buttons and toggles keep the focus. The
   pane's own scroll position comes back the same way.

   A poll that brings the same plan draws nothing (claunch-jw1v2, th-437508):
   the pane keeps a fingerprint of what it last drew and a poll whose
   fingerprint matches leaves the DOM alone, so a text selection the user is
   dragging survives the 5 s tick. A poll that brings a change while the user
   holds a selection in the pane waits like a focused field does, and draws
   when the selection is let go (mouseup) or the next poll finds none.

   Every item shows its node id (j-d2, v1): the session names nodes by id in
   threads and terminal text, and the user matches them here.

   Joint view (claunch-7jzp8.1): when the session's joint tree
   (/api/plan/joint, plan/joint.py) holds another planned session, a toggle
   lists the tree -- spawn children, sessions on the same issue or a
   sub-issue -- each with its progress line, and opens any of them as a
   nested pane of its own, where the user decides on that session's plan.

   Rounds (claunch-r3j1o.1): a session that runs round after round seals
   each round's plan (/api/plan/rounds). A row of round buttons switches the
   pane to a sealed round, drawn read-only (no choice, check, note or
   comment controls); the current plan is the default. A closure item carried
   over from an earlier round names that round.

   Invariants and stance (claunch-sq0g4.2, contract in claunch-sq0g4.1): two
   sections above the steps. An invariant is a statement the work must keep
   true, with the session's class (obvious / judgment) and the user's ruling
   (agree / revise / exclude, POST /node/{id}/decide). A ruling can be changed
   later: the store takes another ruling on a decided item, and a revise on an
   agreed or excluded one sets the ruling aside. An obvious item the user
   asks to revise turns into a judgment item and keeps `class_was`, which the
   class chip says. The stance is three axes at one of three levels each
   (POST /stance/{axis}); `by` tells a level the session proposed from one the
   user set, and pressing the level already shown confirms it. A pending
   judgment item and an item under revision wait on the user; the plan's
   `summary.waiting` already counts them, so the rail's plan button
   (app.js planRailCache) needs no code of its own. */

const PLAN_STEP_STATUS = {todo: "예정", doing: "진행 중", done: "완료", skipped: "건너뜀", blocked: "막힘"};
const PLAN_VERDICT = {passed: "통과", failed: "실패", deferred: "보류"};
const PLAN_ACTIONS = [
  {id: "here", label: "여기서 진행"},
  {id: "issue", label: "이슈로 넘김"},
  {id: "drop", label: "버림"},
];
const NOTE_ACTIONS = ["here", "issue"];   // a note's optional picks (claunch-i0whx)
/* The store's own choice on every decision (claunch-fiv0g, plan/store.py
   REDISCUSS). It settles nothing: the pane sends it, the decision stays
   unchosen, and the session reworks it. */
const PLAN_REDISCUSS = "결정 불가 - 재논의 요망";
const PLAN_ACTION_LABEL =Object.fromEntries(PLAN_ACTIONS.map(a => [a.id, a.label]));
const INV_STATE = {adopted: "채택됨", pending: "판단 대기", revision_requested: "수정 요청 중", agree: "동의함", exclude: "제외함"};
const INV_CLASS = {obvious: "자명", judgment: "판단 필요"};
const INV_RULING = {agree: "동의", revise: "수정 요청", exclude: "제외"};
const STANCE_AXES = [
  {id: "risk", label: "리스크 감수"},
  {id: "exploration", label: "기존 설계 탐색·테스트 깊이"},
  {id: "refactor", label: "리팩토링 범위"},
];
const STANCE_LEVELS = [
  {id: "conservative", label: "보수"},
  {id: "standard", label: "표준"},
  {id: "aggressive", label: "적극"},
];
/* What each level makes the session do, per axis: a one-line summary of the
   worker rule plan-stance. Standard is the procedure as it already was. */
const STANCE_HELP = {
  risk: {
    conservative: "구현 중 plan에 없던 갈림을 만나면 갈림마다 기본안 없는 결정으로 올리고, 그 아래 단계만 멈춥니다.",
    standard: "현행 절차입니다. 사용자가 정할 갈래만 결정으로 두고, 분명한 권장안은 기본안으로 씁니다.",
    aggressive: "방식 갈림은 권장안을 스스로 택해 진행하고 택한 안과 배제한 안을 남깁니다. 결정은 범위 변경·불변식 충돌·되돌릴 수 없는 영향에만 올립니다.",
  },
  exploration: {
    conservative: "바꿀 파일과 그것을 직접 검증하는 테스트만 읽습니다. 시그니처·계약을 바꿀 때만 호출자와 다른 모듈을 읽습니다.",
    standard: "현행 절차입니다. 이슈와 관련 코드를 읽어 바꿀 파일, 접근 방법, 검증 방법을 정합니다.",
    aggressive: "호출자·관련 모듈·기존 테스트를 읽고 관련 테스트를 실행해 결과를 계획에 싣습니다. 검증하는 테스트가 없으면 현재 동작을 고정하는 테스트를 먼저 추가합니다.",
  },
  refactor: {
    conservative: "목표에 필요한 줄만 바꿉니다. 발견한 정리 후보는 이슈로 넘깁니다.",
    standard: "현행 절차입니다. 목표에 직접 필요한 구조 변경만 하고 범위 밖 정리는 이슈로 넘깁니다.",
    aggressive: "같은 모듈 또는 호출 경로의 정리는 범위 밖이어도 같은 회차에서 합니다. 동작 불변 변경은 별도 단계·별도 커밋으로 냅니다. 관계없는 코드는 이슈로 넘깁니다.",
  },
};
const STANCE_BY = {session: "세션 제안", user: "사용자 변경"};
const PLAN_VIA = {spawn: "자식 세션", same: "같은 이슈", issue: "하위 이슈"};

function planNode(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

/* A node id, pressed to copy (claunch-f13k7): the session names items by id
   in threads and terminal text, and the user quotes one back. The copy goes
   through app.js copyToBrowserClipboard (navigator.clipboard, or a selected
   textarea where the page is plain http); a page without app.js leaves the
   id selectable by hand (user-select: all). A notice reports the result,
   since the id itself does not change; a copy that worked drops the
   selection the press made, which would otherwise hold back the next redraw. */
function planIdChip(id) {
  const c = planNode("code", id, "plan-id");
  c.setAttribute("title", "클릭하면 id를 복사합니다");
  c.onclick = (ev) => {
    if (ev && ev.stopPropagation) ev.stopPropagation();
    return planCopyId(id);
  };
  return c;
}
async function planCopyId(id) {
  const copy = globalThis.copyToBrowserClipboard;
  if (typeof copy !== "function") return false;
  const ok = await copy(id, document.body);
  const notify = globalThis.notify;
  if (ok) {
    const sel = typeof globalThis.getSelection === "function" ? globalThis.getSelection() : null;
    if (sel && sel.removeAllRanges) sel.removeAllRanges();
    if (typeof notify === "function")
      notify("plan id 복사됨", id, {source: "page", key: "plan-id-copy", ms: 1500, routine: true});
  } else if (typeof notify === "function") {
    notify("복사 실패", "브라우저가 거부했습니다 — id를 선택해 직접 복사해 주세요.", {source: "page", key: "plan-id-copy"});
  }
  return ok;
}

/* A body line of the plan, drawn as markdown (claunch-ok72g.2). The page's
   renderer (app.js mdInto) builds nodes and never parses HTML, so a session's
   own words are shown as markdown and nothing else runs. A page that loads
   this module without app.js keeps the text as it is, which is what this pane
   showed before.
   `cls` carries the plan-* body class; `md` gives the renderer's own block
   spacing (.md > :first-child / :last-child in style.css). */
function planBody(text, cls) {
  const n = planNode("div", null, cls + " md");
  const src = text == null ? "" : String(text);
  if (typeof globalThis.mdInto === "function") return globalThis.mdInto(n, src);
  n.append(src);
  return n;
}

/* The same for a line that keeps a label in front of it (an option's
   기대 효과 / 리스크): the label stays as the line's first text, the value
   draws inline, and a line break the session wrote stays a break. */
function planInline(parent, text) {
  const src = String(text == null ? "" : text).replace(/\r\n?/g, "\n");
  if (typeof globalThis.mdInline !== "function") { parent.append(src); return parent; }
  src.split("\n").forEach((line, k) => {
    if (k) parent.append(document.createElement("br"));
    for (const part of globalThis.mdInline(line)) parent.append(part);
  });
  return parent;
}

/* The state word of an invariant: the API's computed `state`, or the same
   rule read from the node when an older payload lacks it. */
function planInvState(n) {
  if (n.state) return n.state;
  const ruling = n.result && n.result.ruling;
  if (ruling) return ruling;
  if (n.revision_requested) return "revision_requested";
  return n.class === "judgment" ? "pending" : "adopted";
}
/* A pending judgment item or one under revision waits on the user. */
function planInvWaits(n) {
  const st = planInvState(n);
  return st === "pending" || st === "revision_requested";
}

/* One line saying what the user decided on a node, or null. */
function planResultText(n) {
  if (n.kind === "invariant") {
    const r = n.result, rq = n.revision_requested;
    if (r && r.ruling) return `판정: ${INV_RULING[r.ruling] || r.ruling}`;
    if (rq) return "수정 요청 중 — 세션이 문장을 고치면 다시 판정합니다" + (rq.note ? ` — ${rq.note}` : "");
    return null;
  }
  const r = n.result;
  if (!r) {
    if (n.kind === "decision" && n.rediscussed) {
      return "재논의 요망 — 세션이 이 결정을 다시 설계하는 중입니다" + (n.rediscussed.note ? ` — ${n.rediscussed.note}` : "");
    }
    return n.kind === "followup" && n.status === "done" ? "세션이 처리함" : null;
  }
  if (n.kind === "decision") return `선택: ${r.choice}` + (r.by === "agent" ? " (자동 선택됨 · 다른 안을 고르면 세션에 전달됩니다)" : "");
  if (n.kind === "verify") return `확인: ${PLAN_VERDICT[r.verdict] || r.verdict}`;
  if (!r.action) return null;
  return `처분: ${PLAN_ACTION_LABEL[r.action] || r.action}` + (n.status === "done" ? " · 처리됨" : "");
}

/* Focus across a redraw (claunch-nerp0). Every control a user can land on
   carries a data-plan-key -- a string that names it within this pane -- so
   the control that replaces it in the next redraw can be found again. */
function planKey(el) {
  if (!el) return null;
  if (el.getAttribute) {
    const v = el.getAttribute("data-plan-key");
    if (v) return v;
  }
  const a = el.attributes && el.attributes["data-plan-key"];
  return typeof a === "string" ? a : (a && a.value) || null;
}
function keyedPlanNode(el, key) {
  el.setAttribute("data-plan-key", key);
  return el;
}
function planByKey(root, key) {
  if (!root) return null;
  if (planKey(root) === key) return root;
  for (const child of root.children || []) {
    const hit = planByKey(child, key);
    if (hit) return hit;
  }
  return null;
}
/* The element of this pane that holds the focus, or null. */
function planFocused(root) {
  const active = typeof document === "undefined" ? null : document.activeElement;
  if (!root || !active || active === root) return null;
  return root.contains && root.contains(active) ? active : null;
}
/* A field the user is typing into: redrawing it would end an IME
   composition mid-word, so the poll waits for the field to be left. */
function planIsField(el) {
  if (!el) return false;
  const tag = String(el.tagName || el.tag || "").toLowerCase();
  return tag === "textarea" || tag === "input";
}
/* The user holds a non-empty text selection inside the pane: a redraw would
   replace the nodes it spans and drop it. */
function planSelecting(root) {
  if (!root || typeof document === "undefined" || !document.getSelection) return false;
  const sel = document.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) return false;
  const anchor = sel.anchorNode;
  return !!(anchor && root.contains && root.contains(anchor));
}

function makePlanPane({root, session, request, onChange, nested}) {
  const node = planNode;
  const base = "/api/plan";
  let data = null, error = "", busy = false, seq = 0, timer = null, feedback = "";
  let joint = null, jointOpen = false, deferred = false, drawn = null;
  let rounds = null, viewing = "", readOnly = false;   // viewing: a sealed round's key, "" = current
  const members = {};    // session -> {el, view} of an opened joint member
  const notes = {};      // node id -> the note being typed
  const told = {};       // node id -> the last write's message
  let focusWanted = "";  // the plan item an address asked for (claunch-8aw16.11)
  let focusMiss = "";
  let opening = true;    // the first load is out: a link's item waits for it (a kept copy may be drawn)
  let focusAgain = false;  // a miss was decided during this draw: paint the message now

  /* `urgent` is a read someone is waiting on (the pane was opened, a round
     was picked): it goes outside the page's read batch, which otherwise
     holds it behind whatever else the page asked for in the same window
     (claunch-az31y.2). The 5 s poll stays batched. The plan is drawn as soon
     as it arrives; the round list and the joint group follow and redraw. */
  async function load(urgent) {
    const mine = ++seq;
    const sess = encodeURIComponent(session);
    const opts = urgent === true ? {noBatch: true, urgent: true} : undefined;
    const side = nested ? null : Promise.all([
      request(`${base}/rounds?session=${sess}`).then((out) => out, () => null),
      request(`${base}/joint?session=${sess}`).then((out) => out.group, () => null),
    ]);
    try {
      const q = `session=${sess}` + (viewing ? `&round=${encodeURIComponent(viewing)}` : "");
      const out = await request(`${base}?${q}`, "GET", undefined, opts);
      if (mine !== seq) return;
      data = out; error = "";
    } catch (exc) { if (mine === seq) error = exc.message; }
    if (mine !== seq) return;
    if (side) {
      redraw();
      const [r, j] = await side;
      if (mine !== seq) return;
      rounds = r; joint = j;
      if (!viewing) planKeep(session, {data, rounds, joint});
    }
    if (opening) { opening = false; if (focusWanted) drawn = null; }   // the waiting link lands now
    redraw();
    schedule();
  }
  function redraw() {
    const el = root();
    if (fingerprint() === drawn) deferred = false;   // same plan: leave the DOM alone
    else if (planIsField(planFocused(el)) || planSelecting(el)) deferred = true;
    else { deferred = false; render(); }
  }
  function schedule() { clearTimeout(timer); timer = setTimeout(load, 5000); }

  /* A poll that arrived while a field was focused drew nothing; draw once
     the field is left, so the user's own blur is what updates the screen.
     The draw waits for the next task: a click that takes the focus away from
     a field would otherwise find the button it pressed already replaced. */
  function settle() {
    if (!deferred || typeof setTimeout !== "function") return;
    setTimeout(() => {
      const el = root();
      if (!planIsField(planFocused(el)) && !planSelecting(el)) { deferred = false; render(); }
    }, 0);
  }
  { const el = root();
    if (el && el.addEventListener) { el.addEventListener("focusout", settle); el.addEventListener("mouseup", settle); } }

  /* What a draw depends on. Equal fingerprints draw the same DOM. */
  function fingerprint() {
    return JSON.stringify([data, joint, rounds, error, busy, jointOpen, told, Object.keys(members).sort()]);
  }

  /* What the redraw must put back: the focus and its control, and how far
     down the pane was scrolled. */
  function viewState() {
    const el = root();
    const active = planFocused(el);
    return {scrollTop: el ? el.scrollTop || 0 : 0, key: planKey(active)};
  }
  function restoreView(state) {
    const el = root();
    if (!el) return;
    if (state.scrollTop) el.scrollTop = state.scrollTop;
    const target = state.key ? planByKey(el, state.key) : null;
    if (target && target.focus) target.focus();
  }

  async function act(id, body, done, path) {
    if (busy) return;
    busy = true; told[id] = ""; render();
    try {
      await request(path || `${base}/node/${encodeURIComponent(id)}/decide`, "POST", {session, note: notes[id] || "", ...body});
      told[id] = done; delete notes[id];
      if (onChange) onChange();
    } catch (exc) {
      told[id] = exc.status === 409 ? "세션이 이 항목을 고쳤습니다. 바뀐 내용을 보고 다시 결정하세요." : exc.message;
    } finally { busy = false; await load(); }
  }

  async function send() {
    const text = feedback.trim();
    if (busy || !text) return;
    busy = true; error = ""; render();
    try {
      await request(`${base}/feedback`, "POST", {session, text});
      feedback = ""; told._feedback = "세션에 전달했습니다";
    } catch (exc) { error = exc.message; }
    finally { busy = false; await load(); }
  }

  function showRound(key) {
    if (viewing === key) return;
    viewing = key; data = null; render(); load(true);
  }

  /* The row that switches between the current plan and the sealed rounds,
     newest first; shown only once a round was sealed. */
  function roundBar() {
    const sealed = (rounds && rounds.rounds) || [];
    if (!sealed.length) return null;
    const row = node("div", null, "plan-round-bar");
    row.append(node("span", "회차", "plan-muted"));
    const cur = rounds.current;
    const curLabel = "현재" + (cur && cur.round != null ? ` (${cur.round}회차)` : "");
    row.append(button(curLabel, () => showRound(""), viewing ? null : "plan-round-on", "round:"));
    for (const r of sealed.slice().reverse().slice(0, 12)) {
      const text = r.round == null ? "이전(회차 미상)" : `${r.round}회차`;
      row.append(button(text, () => showRound(r.key), viewing === r.key ? "plan-round-on" : null, "round:" + r.key));
    }
    return row;
  }

  function fromChip(n) {
    const f = n.from;
    if (!f) return null;
    return node("span", f.round == null ? "이전 회차에서 넘어옴" : `${f.round}회차에서 넘어옴`, "plan-chip plan-from");
  }

  function noteBox(n, placeholder) {
    const t = node("textarea", null, "plan-note");
    t.value = notes[n.id] || ""; t.placeholder = placeholder; t.rows = 1; t.disabled = busy;
    t.setAttribute("aria-label", placeholder);
    t.oninput = () => { notes[n.id] = t.value; };
    return keyedPlanNode(t, "note:" + n.id);
  }
  function button(label, fn, cls, key) {
    const b = node("button", label, "wf-btn" + (cls ? " " + cls : ""));
    b.type = "button"; b.disabled = busy; b.onclick = fn;
    if (key) keyedPlanNode(b, key);
    return b;
  }
  function tail(n, box) {
    const res = planResultText(n);
    if (res) box.append(node("p", res + (n.result && n.result.note ? ` — ${n.result.note}` : ""), "plan-result"));
    else if (n.reopened) box.append(node("p", `세션이 다시 확인을 요청했습니다: ${n.reopened.reason}`, "plan-stale"));
    else if (n.previous) box.append(node("p", "세션이 내용을 고쳐 이전 결정이 보류되었습니다. 다시 결정하세요.", "plan-stale"));
    if (told[n.id]) box.append(node("p", told[n.id], "plan-told"));
  }

  // The plan drawn as a tree (claunch-7jzp8.5.2), in #/plan's shape
  // (plan-page.js stepBranch, the ptree-* rules in style.css): each step a
  // branch with its status mark, a decision forking into one branch per
  // option (effect, risk, recommended, the one taken) before its own steps.
  // Here the branches also carry the pane's controls.
  const STEP_MARK = {todo: "○", doing: "◐", done: "●", skipped: "–", blocked: "✕"};

  function label(mark, chip, title, id) {
    const l = node("div", null, "ptree-label");
    l.append(node("span", mark, "ptree-mark"));
    if (id) l.append(planIdChip(id));
    l.append(node("span", title, "plan-title"), node("span", chip, "plan-chip"));
    return l;
  }

  // An option the session ruled out shows struck through with its reason
  // and cannot be picked; the nodes that sit `under` an option hang below
  // it, faded while it is not the path taken (claunch-vmcg7).
  function optionBranch(n, o, inactive) {
    const decided = !!(n.result && n.result.choice);
    const chosen = decided && n.result.choice === o.label;
    const auto = chosen && n.result.by === "agent";
    const li = node("li", null, "ptree-node ptree-option" + (chosen ? " ptree-chosen" : decided ? " ptree-unchosen" : "")
      + (o.recommended ? " ptree-recommended" : "") + (o.rejected ? " ptree-rejected" : ""));
    const card = node("div", null, "ptree-opt");
    const head = node("div", null, "plan-option-head");
    head.append(node("strong", o.label));
    if (o.rejected) head.append(node("span", "배제", "plan-chip plan-chip-rejected"));
    if (o.recommended) head.append(node("span", "권장", "plan-chip"));
    if (chosen) head.append(node("span", auto ? "자동 선택됨" : "선택됨", "plan-chip" + (auto ? " plan-chip-auto" : "")));
    card.append(head,
      planInline(node("p", "기대 효과: ", "plan-effect"), o.effect),
      planInline(node("p", "리스크: ", "plan-risk"), o.risk));
    if (o.rejected) card.append(planInline(node("p", "배제 이유: ", "plan-rejected"), o.rejected));
    else if (!chosen && !inactive && !readOnly) card.append(button("이 안 선택", () => act(n.id, {rev: n.rev, choice: o.label}, `「${o.label}」을 선택해 세션에 전달했습니다`), null, `opt:${n.id}:${o.label}`));
    li.append(card);
    const sub = (n.children || []).filter(c => c.under === o.label);
    if (sub.length) {
      const tree = stepTree(sub, inactive || !chosen);
      if (!chosen) tree.append(node("li", decided ? "선택되지 않은 안의 하위 항목 (집계하지 않음)" : "이 안을 고르면 열리는 하위 항목", "ptree-branch-note"));
      li.append(tree);
    }
    return li;
  }

  function stepBranch(n, inactive) {
    const isDecision = n.kind === "decision";
    const auto = isDecision && n.result && n.result.by === "agent";
    const state = isDecision ? (n.result ? "ptree-decided" : "ptree-undecided") : `ptree-st-${n.status || "todo"}`;
    const li = node("li", null, `ptree-node ptree-${n.kind} ${state} plan-item plan-${n.kind}` + (inactive ? " ptree-inactive" : ""));
    li.append(isDecision
      ? label("◆", n.result ? (auto ? "자동 선택됨" : "결정됨")
              : inactive ? "대기 (상위 안 미선택)" : n.rediscussed ? "재논의 요청됨" : "결정 필요", n.title, n.id)
      : label(STEP_MARK[n.status] || STEP_MARK.todo, PLAN_STEP_STATUS[n.status] || n.status || "예정", n.title, n.id));
    if (n.detail) li.append(planBody(n.detail, "plan-detail"));
    if (isDecision) {
      const opts = node("ul", null, "ptree plan-options-tree");
      for (const o of n.options || []) opts.append(optionBranch(n, o, inactive));
      li.append(opts);
      if (!inactive) {
        const box = node("div", null, "plan-decision-box");
        // The user cannot pick any branch: the store's own choice, which
        // settles nothing and asks the session to rework the decision
        // (claunch-fiv0g). Hidden once sent, until the session rewrites it.
        const rd = n.rediscuss || {};
        if (!readOnly && !n.rediscussed) {
          const row = node("div", null, "plan-rediscuss");
          row.append(button(rd.label || PLAN_REDISCUSS,
            () => act(n.id, {rev: n.rev, choice: rd.label || PLAN_REDISCUSS},
                      "재논의를 세션에 전달했습니다 — 결정은 열린 채로 남습니다"),
            "plan-rediscuss-btn", `rediscuss:${n.id}`));
          if (rd.description) row.append(node("span", rd.description, "plan-rediscuss-note"));
          box.append(row);
        }
        if (!readOnly) box.append(noteBox(n, "선택에 붙일 메모 (선택 사항)"));
        tail(n, box);
        li.append(box);
      }
    }
    const common = (n.children || []).filter(c => !(isDecision && c.under));
    if (common.length) li.append(stepTree(common, inactive));
    return li;
  }

  function stepTree(nodes, inactive) {
    const ul = node("ul", null, "ptree ptree-steps");
    for (const n of nodes) ul.append(stepBranch(n, inactive));
    return ul;
  }

  function closureItem(n) {
    const verify = n.kind === "verify";
    const VERIFY_ST = {passed: "done", deferred: "skipped"};
    const res = n.result ? (verify ? `ptree-st-${VERIFY_ST[n.result.verdict] || "blocked"}` : "ptree-st-done") : "ptree-st-todo";
    const li = node("li", null, `ptree-node ptree-closure ${res} plan-item plan-${n.kind}`);
    li.append(label(n.result ? (verify && n.result.verdict === "deferred" ? "–" : "●") : "○", verify ? "사람 확인" : "후속 후보", n.title, n.id));
    const from = fromChip(n);
    if (from) li.append(from);
    if (n.detail) li.append(planBody(n.detail, "plan-detail"));
    const row = node("div", null, "plan-actions");
    if (readOnly) {
      // a sealed round: what was decided, no controls
    } else if (verify) {
      row.append(button("통과", () => act(n.id, {rev: n.rev, verdict: "passed"}, "통과로 전달했습니다"), null, `verdict:${n.id}:passed`),
                 button("실패", () => act(n.id, {rev: n.rev, verdict: "failed"}, "실패로 전달했습니다"), null, `verdict:${n.id}:failed`),
                 button("보류", () => act(n.id, {rev: n.rev, verdict: "deferred"}, "보류로 전달했습니다 — 세션이 이슈로 넘깁니다"), null, `verdict:${n.id}:deferred`));
      li.append(noteBox(n, "확인 메모 (실패면 필수: 무엇이 잘못됐는지 · 보류는 지금 확인할 수 없는 항목)"), row);
    } else if (!n.result && n.status === "done") {
      // the session disposed of it itself (th-62379d): nothing to decide
    } else {
      for (const a of PLAN_ACTIONS) row.append(button(a.label, () => act(n.id, {rev: n.rev, action: a.id}, `「${a.label}」로 전달했습니다`), null, `act:${n.id}:${a.id}`));
      li.append(noteBox(n, "메모 (선택 사항)"), row);
    }
    tail(n, li);
    return li;
  }

  /* A note (th-62379d): for the record, read once at the end; it waits on
     nobody. The user may still take it into this round or hand it over as
     an issue (claunch-i0whx) -- optional buttons, no "버림": leaving it
     alone already does nothing. */
  function noteItem(n) {
    const li = node("li", null, "ptree-node ptree-closure ptree-st-skipped plan-item plan-note-item");
    li.append(label("·", "참고", n.title, n.id));
    if (n.detail) li.append(planBody(n.detail, "plan-detail"));
    if (readOnly) { tail(n, li); return li; }   // a sealed round: no controls
    const row = node("div", null, "plan-actions");
    for (const a of PLAN_ACTIONS.filter(a => NOTE_ACTIONS.includes(a.id)))
      row.append(button(a.label, () => act(n.id, {rev: n.rev, action: a.id}, `「${a.label}」로 전달했습니다`), null, `act:${n.id}:${a.id}`));
    li.append(noteBox(n, "메모 (선택 사항 · 누르지 않아도 종료를 막지 않습니다)"), row);
    tail(n, li);
    return li;
  }


  /* Invariants (claunch-sq0g4.2): one row per statement, its class and state
     chips, the session's grounds, and the rulings the user can still give.
     A revise needs a note, so the click with an empty note says so and sends
     nothing. */
  function invariantItem(n) {
    const st = planInvState(n);
    const li = node("li", null, `ptree-node ptree-invariant plan-item plan-invariant plan-inv-${st}`
      + (planInvWaits(n) ? " ptree-undecided" : " ptree-decided"));
    const l = node("div", null, "ptree-label");
    l.append(node("span", planInvWaits(n) ? "◆" : st === "exclude" ? "–" : "●", "ptree-mark"), planIdChip(n.id),
             node("span", INV_STATE[st] || st, "plan-chip plan-inv-state"));
    const cls = node("span", (INV_CLASS[n.class] || n.class || "") + (n.class_was ? " (자명에서 전환)" : ""),
                     "plan-chip plan-inv-class" + (n.class_was ? " plan-inv-converted" : ""));
    if (n.class_was) cls.setAttribute("title", "자명 항목에 수정 요청이 들어와 판단 필요로 바뀌었습니다");
    l.append(cls);
    li.append(l, planBody(n.title, "plan-title plan-inv-title"));
    if (n.detail) li.append(planBody(n.detail, "plan-detail"));
    if (n.revised_from) li.append(node("p", `세션이 수정 요청에 따라 문장을 고쳤습니다 — 요청: ${n.revised_from.note}`, "plan-stale"));
    if (!readOnly) {
      const row = node("div", null, "plan-actions");
      for (const ruling of ["agree", "revise", "exclude"]) {
        if (ruling === "agree" && st === "adopted") continue;   // already taken as proposed
        if (ruling === st || (ruling === "revise" && st === "revision_requested")) continue;
        const again = st === "agree" || st === "exclude";
        const label = INV_RULING[ruling] + (again && ruling !== "revise" ? "로 바꾸기" : "");
        row.append(button(label, () => {
          if (ruling === "revise" && !(notes[n.id] || "").trim()) {
            told[n.id] = "수정 요청에는 의견이 필요합니다: 문장이 어떻게 바뀌어야 하는지 적어 주세요.";
            render(); return;
          }
          act(n.id, {rev: n.rev, ruling}, ruling === "revise" ? "수정 요청을 세션에 전달했습니다 — 세션이 문장을 고칠 때까지 대기합니다"
            : `「${INV_RULING[ruling]}」을 세션에 전달했습니다`);
        }, null, `inv:${n.id}:${ruling}`));
      }
      li.append(noteBox(n, "의견 (수정 요청이면 필수 · 문장이 어떻게 바뀌어야 하는지)"), row);
    }
    tail(n, li);
    return li;
  }

  /* Stance (claunch-sq0g4.2): three axes, each at one level. `by` says who
     set it; the level the user sets stays theirs, so a row the user set reads
     differently from a proposal. Pressing the level already shown confirms it. */
  /* The memo a level click sends (claunch-sq0g4.4). The store drops the
     stored note when the posted one is empty, so pressing the level already
     shown with nothing typed sends the stored note back; a change with
     nothing typed carries no memo, since the memo is the reason for a change. */
  function stanceNote(axis, item, confirming) {
    const typed = notes[`stance:${axis.id}`] || "";
    return typed.trim() || !confirming ? typed : item.note || "";
  }
  function stanceRow(axis, item) {
    const li = node("li", null, `ptree-node plan-stance plan-stance-${axis.id}`);
    const l = node("div", null, "ptree-label");
    l.append(node("strong", axis.label, "plan-title"),
             node("span", STANCE_BY[item.by] || item.by || "", "plan-chip plan-stance-by" + (item.by === "user" ? " plan-stance-user" : "")));
    li.append(l);
    if (item.why) li.append(planBody(item.why, "plan-detail plan-stance-why"));
    const row = node("div", null, "plan-actions plan-levels");
    for (const lv of STANCE_LEVELS) {
      const on = item.level === lv.id;
      const b = readOnly ? node("span", lv.label, "plan-chip" + (on ? " plan-level-on" : ""))
        : button(lv.label, () => act(`stance:${axis.id}`, {rev: item.rev, level: lv.id, note: stanceNote(axis, item, on)},
            on ? `「${lv.label}」을 확정해 세션에 전달했습니다` : `「${lv.label}」로 바꿔 세션에 전달했습니다`,
            `${base}/stance/${encodeURIComponent(axis.id)}`), on ? "plan-level-on" : null, `level:${axis.id}:${lv.id}`);
      if (on) b.setAttribute("aria-pressed", "true");
      const help = (STANCE_HELP[axis.id] || {})[lv.id] || "";
      b.setAttribute("title", on && !readOnly
        ? `${help} (지금 수준입니다 — ${item.by === "user" ? "사용자 변경" : "다시 누르면 확정합니다"})` : help);
      row.append(b);
    }
    if (!readOnly) li.append(noteBox({id: `stance:${axis.id}`}, "메모 (수준을 바꾸는 이유 · 비우고 바꾸면 메모 없음, 현재 수준을 다시 누르면 기존 메모 유지)"));
    li.append(row);
    const cur = (STANCE_HELP[axis.id] || {})[item.level];
    if (cur) li.append(node("p", cur, "plan-detail plan-stance-help"));
    if (item.note) li.append(node("p", `내 메모: ${item.note}`, "plan-result"));
    if (item.previous && item.by === "session") li.append(node("p", "세션이 수준을 다시 제안했습니다.", "plan-stale"));
    if (told[`stance:${axis.id}`]) li.append(node("p", told[`stance:${axis.id}`], "plan-told"));
    return li;
  }

  function sectionsOf(p, shell) {
    const inv = p.invariants || [];
    const stance = p.stance || {};
    const axes = STANCE_AXES.filter(a => stance[a.id]);
    if (inv.length) {
      const waiting = inv.filter(planInvWaits).length;
      shell.append(node("h4", "불변식" + (waiting ? ` (내 판정 대기 ${waiting}건)` : ""), "plan-section"));
      const ul = node("ul", null, "ptree ptree-invariants");
      for (const n of inv) ul.append(invariantItem(n));
      shell.append(ul);
    }
    if (axes.length) {
      shell.append(node("h4", "적극성", "plan-section"));
      const ul = node("ul", null, "ptree ptree-stance");
      for (const a of axes) ul.append(stanceRow(a, stance[a.id]));
      shell.append(ul);
    }
  }

  function toggleMember(name) {
    if (members[name]) { members[name].view.stop(); delete members[name]; render(); return; }
    const el = node("div", null, "plan-joint-pane");
    members[name] = {el, view: makePlanPane({root: () => el, session: name, request, onChange, nested: true})};
    render(); members[name].view.open();
  }

  function jointTree() {
    const ul = node("ul", null, "plan-joint");
    for (const m of joint.members) {
      const li = node("li", null, "plan-joint-member" + (m.session === session ? " plan-joint-self" : ""));
      li.setAttribute("style", `margin-left: ${m.depth * 1.2}em`);
      const head = node("div", null, "plan-item-head");
      if (m.via) head.append(node("span", PLAN_VIA[m.via] || m.via, "plan-chip"));
      head.append(node("strong", m.session), node("span", m.title || "", "plan-title"));
      li.append(head);
      if (!m.has_plan) {
        li.append(node("p", "계획 없음", "plan-muted"));
      } else {
        const line = `단계 ${m.done || 0}/${m.steps || 0} 완료` + (m.current ? ` · 지금: ${m.current}` : "")
          + ` · 내 결정 대기 ${m.waiting || 0}건 · ` + (m.closable ? "닫아도 됨" : "닫을 수 없음");
        li.append(node("p", line, m.closable ? "plan-closable" : "plan-progress"));
        if (m.session !== session) {
          li.append(button(members[m.session] ? "접기" : "계획 펼치기", () => toggleMember(m.session), null, `joint:${m.session}`));
          if (members[m.session]) li.append(members[m.session].el);
        }
      }
      ul.append(li);
    }
    return ul;
  }

  function verdictLine(s) {
    if (s.closable) return node("p", "닫아도 됨: 남은 단계·결정·확인 항목이 없습니다.", "plan-closable");
    const mine = s.blockers.filter(b => b.who === "user").length;
    const theirs = s.blockers.length - mine;
    return node("p", `닫을 수 없음: 내 결정 대기 ${mine}건 · 세션 작업 남음 ${theirs}건`, "plan-open");
  }

  function render() {
    const el = root(); if (!el) return;
    const state = viewState();
    el.replaceChildren();
    draw(el);
    settleFocus(el);
    if (focusAgain) {
      // The miss is decided after draw() has run (settleFocus reads the tree it
      // drew): one more pass paints the message instead of waiting for the poll.
      focusAgain = false;
      el.replaceChildren();
      draw(el);
    }
    drawn = fingerprint();
    restoreView(state);
  }

  /* Land on one plan item (claunch-8aw16.11): a link's address
     (`#/s/<session>?pane=plan&item=<id>`) names the item, and the pane
     scrolls to it and lights it for a moment -- the same shape the threads
     pane's jump gives a message (jumpToMessage / .th-jump-hit). An id the
     plan does not have is said out loud: a quiet no-op would read as a broken
     link (사용자 지시: 실패해도 이동은 되게, 그리고 왜 못 갔는지는 보이게). */
  function focus(id) {
    if (!id) return;
    focusWanted = id;
    focusMiss = "";
    // settleFocus resolves it against the tree this draw produced: it lands,
    // keeps the request armed while the plan is still loading, or reports the
    // item as missing once the plan is here.
    render();
  }

  /* The classes as a list, without assuming classList: the node harnesses
     slice this file into a stub DOM that carries className only. */
  function classes(el) { return String((el && el.className) || "").split(/\s+/).filter(Boolean); }
  function byClass(root, name, out) {
    out = out || [];
    if (!root || typeof root !== "object") return out;
    if (classes(root).includes(name)) out.push(root);
    for (const child of root.children || []) byClass(child, name, out);
    return out;
  }
  function light(el) {
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add("plan-item-hit");
      return () => el.classList.remove("plan-item-hit");
    }
    const before = String(el.className || "");
    el.className = (before ? before + " " : "") + "plan-item-hit";
    return () => { el.className = before; };
  }

  function settleFocus(el) {
    // Before the first load is in, the draw may be the page's copy or lack the
    // round row: the load's last draw lands or misses, once.
    if (!focusWanted || !el || opening) return;
    const want = focusWanted;
    let hit = null;
    for (const item of byClass(el, "plan-item")) {
      const code = byClass(item, "plan-id")[0];
      if (code && code.textContent === want) { hit = item; break; }
    }
    if (!hit) {
      // Still loading: the request stays armed and lands on the draw that has
      // the plan (a link pressed before the poll answered is not a miss).
      if (!(data && data.plan)) return;
      // The plan is here and has no such item: say it, once.
      focusWanted = "";
      focusMiss = `계획에서 그 항목을 찾지 못했습니다: ${want}`;
      focusAgain = true;
      return;
    }
    // One landing, not one per draw: the pane re-renders on every poll, and a
    // request left armed would scroll the reader back to the item each time.
    focusWanted = "";
    focusMiss = "";
    if (typeof hit.scrollIntoView === "function") {
      try { hit.scrollIntoView({ block: "center" }); } catch (_exc) { hit.scrollIntoView(); }
    }
    const unlight = light(hit);
    if (typeof setTimeout === "function") setTimeout(unlight, 1800);
  }

  function draw(el) {
    const shell = node("div", null, "plan-pane");
    if (error) { const a = node("p", error, "plan-error"); a.setAttribute("role", "alert"); shell.append(a); }
    if (focusMiss && !error) { const a = node("p", focusMiss, "plan-stale"); a.setAttribute("role", "status"); shell.append(a); }
    if (!data) { shell.append(node("p", error ? "" : "loading…", "wf-note")); el.append(shell); return; }
    const p = data.plan;
    readOnly = !!(p && p.sealed);
    const bar = nested ? null : roundBar();
    if (bar) shell.append(bar);
    if (!p && viewing) {
      shell.append(node("p", "이 회차의 기록을 찾지 못했습니다.", "plan-empty"));
      el.append(shell); return;
    }
    if (!p) {
      shell.append(node("p", "이 세션은 아직 계획을 쓰지 않았습니다 (plan_set).", "plan-empty"));
      // a parent without a plan of its own still shows its children's
      if (joint && joint.sessions > 0) shell.append(node("h4", "연관 세션", "plan-section"), jointTree());
      el.append(shell); return;
    }
    const s = p.summary;
    const head = node("div", null, "plan-pane-head");
    head.append(node("strong", p.title), node("span", `rev ${p.revision}` + (p.issue ? ` · ${p.issue}` : ""), "plan-muted"));
    shell.append(head);
    if (readOnly) {
      shell.append(node("p", `지난 회차 ${p.round == null ? "(회차 미상)" : p.round + "회차"} · 봉인 ${p.closed_at || ""} · 읽기 전용`, "plan-sealed"));
    }
    if (!readOnly && joint && joint.sessions > 1) {
      const row = node("div", null, "plan-joint-bar");
      row.append(node("span", `연관 세션 ${joint.sessions}개 · 내 결정 대기 ${joint.waiting}건`, "plan-muted"),
                 button(jointOpen ? "이 세션만 보기" : "연관 세션 함께 보기", () => { jointOpen = !jointOpen; render(); }, null, "joint-toggle"));
      shell.append(row);
      if (jointOpen) {
        shell.append(node("h4", "연관 세션", "plan-section"), jointTree());
        el.append(shell); return;
      }
    }
    if (p.goal) shell.append(planBody(p.goal, "plan-goal"));
    shell.append(node("p", `단계 ${s.done}/${s.steps} 완료` + (s.current ? ` · 지금: ${s.current}` : ""), "plan-progress"), verdictLine(s));

    sectionsOf(p, shell);

    shell.append(node("h4", "계획", "plan-section"));
    if ((p.steps || []).length) shell.append(stepTree(p.steps));
    else shell.append(node("p", "단계가 없습니다.", "plan-muted"));

    const gated = (p.closure || []).filter(n => n.kind !== "note");
    const notes = (p.closure || []).filter(n => n.kind === "note");
    shell.append(node("h4", "종료 조건", "plan-section"));
    if (gated.length) {
      const ul = node("ul", null, "ptree ptree-closures");
      for (const n of gated) ul.append(closureItem(n));
      shell.append(ul);
    } else shell.append(node("p", "사람 확인 항목·후속 후보가 없습니다.", "plan-muted"));
    if (notes.length) {
      shell.append(node("h4", "참고 (최종 확인용 · 게이트 없음)", "plan-section"));
      const ul = node("ul", null, "ptree ptree-notes");
      for (const n of notes) ul.append(noteItem(n));
      shell.append(ul);
    }

    if (!s.closable && s.blockers.length) {
      const det = node("details", null, "plan-blockers");
      det.append(node("summary", `닫을 수 없는 이유 ${s.blockers.length}건`));
      const ul = node("ul");
      for (const b of s.blockers) ul.append(node("li", `${b.who === "user" ? "[내 차례]" : "[세션]"} ${b.id ? b.id + " " : ""}${b.title} — ${b.why}`));
      det.append(ul);
      shell.append(det);
    }

    if (readOnly) { el.append(shell); return; }
    const fb = node("div", null, "plan-feedback");
    const t = node("textarea"); t.rows = 2; t.value = feedback; t.disabled = busy;
    t.placeholder = "계획에 대한 의견 (방향 수정, 빠진 단계 등) — 세션 터미널로 전달됩니다";
    t.setAttribute("aria-label", "계획에 대한 의견");
    t.oninput = () => { feedback = t.value; };
    fb.append(keyedPlanNode(t, "feedback"), button("의견 보내기", send, null, "feedback-send"));
    if (told._feedback) fb.append(node("p", told._feedback, "plan-told"));
    shell.append(fb);
    el.append(shell);
  }

  function stop() {
    ++seq; clearTimeout(timer); timer = null;
    for (const name of Object.keys(members)) { members[name].view.stop(); delete members[name]; }
  }
  /* Opening shows the session's last plan from this page at once, then
     reads the current one. */
  function open() {
    const last = nested ? null : planKept.get(session);
    if (last && !data) { ({data, rounds, joint} = last); render(); }
    return load(true);
  }
  return {open, stop, focus, _state: () => ({data, notes, joint, rounds, viewing})};
}

/* The last plan each session's pane read on this page (current round only),
   newest last; a reopened pane draws it while its first read is out. */
const PLAN_KEPT_MAX = 32;
const planKept = new Map();
function planKeep(session, entry) {
  planKept.delete(session);
  planKept.set(session, entry);
  while (planKept.size > PLAN_KEPT_MAX) planKept.delete(planKept.keys().next().value);
}

async function planRequest(path, method = "GET", body, opts) {
  const response = await api(path, {method, ...(opts || {}), ...(body ? {headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {})});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(Error(result.error || `HTTP ${response.status}`), {status: response.status, body: result});
  return result;
}

/* One instance per call (claunch-canvas-implement-lntx1.5): the page's
   own panes use the default instance below, and a canvas panel window
   asks `PlanPane.create()` for one of its own, so two windows of this
   kind never share a view, a poll or a selection. */
function PlanPaneModule(deps) {
  let view = null, el = null, host = null, name = "";
  let wanted = null;   // {session, id} asked for before the pane was mounted
  function mount(target, session, opts = {}) {
    if (view && host === target && name === session && target.contains(el)) return;
    unmount();
    el = document.createElement("div"); el.className = "plan-host";
    target.replaceChildren(el); name = session; host = target;
    view = makePlanPane({root: () => el, session, request: opts.request || planRequest, onChange: opts.onChange});
    view.open();
    // A link's address may be read before the pane is mounted (the session
    // screen mounts it after the address is consumed): the request waits here
    // and lands on the first open of its own session (claunch-8aw16.11).
    if (wanted && wanted.session === session) {
      const id = wanted.id;
      wanted = null;
      view.focus(id);
    }
  }
  function focus(session, id) {
    if (!session || !id) return;
    if (view && name === session) { wanted = null; view.focus(id); return; }
    wanted = {session, id};
  }
  function unmount() { if (view) view.stop(); view = null; if (el) el.remove(); el = host = null; name = ""; }
  return {mount, unmount, focus, _view: () => view};
}
globalThis.PlanPane = PlanPaneModule();
globalThis.PlanPane.create = (deps) => PlanPaneModule(deps);
