/* The work spec import (the Fleet page's 「명세 import」 modal, claunch-ej2vw;
   until then its own page #/spec, whose address now opens that modal):
   paste or load a work spec YAML -- a milestone spec or a plain work spec
   (spec: 1) alike -- check it,
   choose the leader, preview the plan and run the import. The three verbs
   are POST /api/spec/check · plan · import (daemon/spec_api.py) — the same
   code `claunch spec` runs. The format is docs/work-spec.md.
   The board an import writes to is the spec's registered workspace; a spec
   without one gets it from the choice here (the daemon's own directory is
   not the user's checkout, so the API refuses an import with neither).
   While the text is edited the page checks it by itself (a pause in typing
   sends /check), points each error at its YAML line (/check's `lines`) and,
   once the spec is valid, previews the sessions it starts and the work it
   files (/check's `preview`) before any leader is chosen. The editor is
   built once and kept: redrawing it on every keystroke would drop the
   caret.
   An import is a job on the daemon (POST /api/spec/import-jobs, claunch-9rjap):
   the page polls GET /api/spec/import-jobs/{id}?since=N for the count, the
   action running and the new result rows, offers a cancel (POST .../cancel:
   the action running finishes, the next one does not start, what ran stays),
   and on open finds a job still running (?state=active), so a reload or a
   reopened modal shows it again.
   open(host) draws into `host` (the modal's box) and keeps it; nothing is
   drawn before the first open(host). */
globalThis.SpecPage = (() => {
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const button = (label, onclick, disabled = false) => {
    const b = node("button", "wf-btn", label);
    b.type = "button"; b.disabled = disabled; b.onclick = onclick;
    return b;
  };

  // text: the spec; spec: /check's summary of it (null until it passes);
  // errors: the validator's lines, lines: the YAML line of each (or null);
  // shown: /check's preview of a valid spec; planner: /check's planner view
  // (the spec's block and the board epic's, null without one); plan/log: the
  // last answers.
  let text = "", spec = null, errors = [], lines = [], shown = null, plan = null, log = null;
  let planner = null;
  let leaderKind = "", leaderSession = "", profile = "", workspace = "";
  let notice = "", error = "", leaderError = "", busy = false;
  // pending: the approval the import is waiting behind. A spec whose
  // `workspace:` this machine does not know answers 202 with `pending: true`
  // and the request it filed (daemon/spec_api.py, workspace_gate); the
  // request is shown here and answered on the notification panel, which is
  // where the card and its Approve/Reject buttons live.
  let pending = null;
  let sequence = 0;
  // importing: an import is in flight. It is not cancelled by an edit the
  // way a check or plan is: its answer is the log of what it already did,
  // and dropping it would also free the button for a second import.
  let importing = false;
  // job: the daemon's view of the import job shown (null when none);
  // jobSeq invalidates a poll answer after the route was left; pollTimer is
  // the next poll. Without timers (the node harness) nothing polls by itself
  // and refresh() is called instead.
  let job = null, jobSeq = 0, pollTimer = null;
  const POLL_DELAY = 1000;
  const ACTIVE = ["running", "cancelling"];
  // auto: check after a pause in typing; timer: the pending one.
  let auto = true, timer = null;
  const AUTO_DELAY = 600;
  // The parts drawn once per root: the editor and its buttons, and the
  // box everything else is redrawn into.
  let frame = null;

  // host: the element open() was given (the Fleet modal's box).
  let host = null;
  function view() { return host; }

  /* The --leader value the choice spells, as `claunch spec` takes it. */
  function leaderChoice() {
    const s = leaderSession.trim();
    if (spec && spec.leader_mode === "none") return "";
    if (spec && spec.mesh_mode === "attach") return s ? `shared:${s}` : "";
    if (leaderKind === "own") return "own";
    if (leaderKind === "shared") return s ? `shared:${s}` : "shared";
    return "";
  }

  async function post(verb, extra = {}) {
    const response = await api(`/api/spec/${verb}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ yaml: text, ...(workspace ? { workspace } : {}), ...extra }),
    });
    let body = {};
    try { body = await response.json(); } catch { body = {}; }
    return { ok: response.ok, status: response.status, body };
  }

  async function run(verb, extra, apply) {
    if (busy) return;
    const seq = ++sequence;
    busy = true; error = ""; leaderError = ""; notice = ""; pending = null; render();
    try {
      const answer = await post(verb, extra);
      if (seq !== sequence) return;
      apply(answer);
    } catch (exc) {
      if (seq === sequence) error = String(exc.message || exc);
    } finally {
      if (seq === sequence) { busy = false; render(); }
    }
  }

  function check() {
    return run("check", {}, ({ ok, body }) => {
      plan = null; log = null;
      if (!importing) job = null;
      errors = body.errors || [];
      lines = body.lines || [];
      spec = ok ? body.spec : null;
      shown = ok ? body.preview || null : null;
      planner = ok ? body.planner || null : null;
      if (!ok && !errors.length) error = body.error || "검증 실패";
      if (!ok && body.workspace_error) workspace = "";
      if (spec) {
        // The spec's own leader.mode is the default choice; ask leaves it open.
        if (!leaderKind && ["own", "shared"].includes(spec.leader_mode)) leaderKind = spec.leader_mode;
        if (!leaderSession && spec.candidates.length === 1) leaderSession = spec.candidates[0];
      }
    });
  }

  function preview() {
    return run("plan", { leader: leaderChoice() }, ({ ok, body }) => {
      if (ok) { plan = body.actions.map((a, i) => ({ action: a, line: body.lines[i] })); return; }
      plan = null;
      if (body.leader_error) leaderError = body.error;
      else { errors = body.errors || []; error = body.error || "plan 실패"; }
    });
  }

  async function runImport() {
    if (busy || importing) return;
    const choice = leaderChoice();
    const what = `${spec.name} → 메시 ${spec.mesh}, 리더 ${choice || "(메시의 현 리더)"}, 보드 ${spec.board_dir}`;
    if (!confirm(`import 를 실행한다: ${what}\n이슈를 만들고 세션을 띄운다.`)) return;
    const seq = ++sequence;
    busy = true; importing = true;
    error = ""; leaderError = ""; notice = ""; pending = null; log = null; job = null;
    render();
    let answer;
    try {
      answer = await post("import-jobs", { leader: choice, profile: profile.trim() });
    } catch (exc) {
      if (seq === sequence) { error = String(exc.message || exc); busy = false; importing = false; render(); }
      return;
    }
    if (seq !== sequence) return;
    busy = false; importing = false;
    const { status, body } = answer;
    if (status === 202 && body.job) { attach(body.job); return; }
    // The same spec is already being imported (this page before a reload,
    // another tab, the one-request route): show that job instead.
    if (status === 409 && body.already_running && body.job) {
      attach(body.job);
      notice = "이 명세의 import가 이미 실행 중이어서 그 실행에 연결했다.";
      render();
      return;
    }
    importRefused(answer);
    render();
  }

  /* An import start that did not start a job: refused, stopped before it
     began, or waiting on the workspace approval card. */
  function importRefused({ status, body }) {
    log = body.log || null;
    if (body.leader_error) { leaderError = body.error; return; }
    // 202 `pending: true` is not a failure: the import stopped to ask a
    // person whether to register the spec's workspace. It carries the
    // request the server filed, whose `check` is the server's own reading
    // of the directory — that is what the card shows, not the YAML.
    if (status === 202 && body.pending && body.request) {
      pending = body.request;
      // The import-permission refusal is also a `workspace_error` and must
      // keep reading as an error; only the card case takes this branch.
      notice = "";
      error = "";
      return;
    }
    if (body.workspace_error) { error = body.error; return; }
    error = body.error || `HTTP ${status}`;
    if (body.resumable) notice = "그 전에 실행된 action은 남아 있다. 원인을 고친 뒤 같은 버튼으로 다시 실행하면 이어서 진행된다.";
  }

  /* Show `j` and follow it while it runs. A job from the list carries no
     log: its rows are read from the first one. */
  function attach(j) {
    job = j;
    log = j.log_from === 0 && Array.isArray(j.log) ? [...j.log] : [];
    importing = ACTIVE.includes(j.state);
    if (importing) refresh(); else ended();
    render();
  }

  function later() {
    if (pollTimer !== null && typeof clearTimeout === "function") clearTimeout(pollTimer);
    pollTimer = null;
    if (typeof setTimeout === "function") pollTimer = setTimeout(() => { pollTimer = null; refresh(); }, POLL_DELAY);
  }

  /* One poll: the job's state and the log rows after the ones shown. */
  async function refresh() {
    if (!job) return;
    const seq = jobSeq, id = job.id;
    let response, body = {};
    try {
      response = await api(`/api/spec/import-jobs/${encodeURIComponent(id)}?since=${(log || []).length}`);
      try { body = await response.json(); } catch { body = {}; }
    } catch (exc) {
      if (seq !== jobSeq) return;
      notice = `진행 상황을 읽지 못했다(${String(exc.message || exc)}). 다시 시도한다.`;
      later(); render();
      return;
    }
    if (seq !== jobSeq || !job || job.id !== id) return;
    if (!response.ok || !body.job) {
      importing = false;
      error = body.error || `HTTP ${response.status}`;
      render();
      return;
    }
    const j = body.job;
    log = (log || []).slice(0, j.log_from || 0).concat(j.log || []);
    job = j;
    importing = ACTIVE.includes(j.state);
    if (importing) later(); else ended();
    render();
  }

  /* The job ended: say how, as the one-request import did. */
  function ended() {
    importing = false;
    if (!job) return;
    const ran = (log || []).length;
    if (job.state === "done") { notice = `import 완료 — ${ran}개 action`; error = ""; return; }
    if (job.state === "cancelled") {
      error = "";
      notice = `import를 취소했다 — 실행된 action ${ran}개는 남아 있다. 같은 명세로 다시 실행하면 이어서 진행된다.`;
      return;
    }
    error = job.error || "import 실패";
    notice = job.resumable ? "그 전에 실행된 action은 남아 있다. 원인을 고친 뒤 같은 버튼으로 다시 실행하면 이어서 진행된다." : "";
  }

  async function cancelImport() {
    if (!job || job.state !== "running") return;
    if (!confirm("실행 중인 import를 취소한다. 지금 실행 중인 action 하나는 끝까지 실행되고, 이미 실행된 것은 남는다.")) return;
    const id = job.id;
    try {
      const response = await api(`/api/spec/import-jobs/${encodeURIComponent(id)}/cancel`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      let body = {};
      try { body = await response.json(); } catch { body = {}; }
      if (!job || job.id !== id) return;
      if (!response.ok) error = body.error || `HTTP ${response.status}`;
      else if (body.job) job = { ...job, state: body.job.state };
    } catch (exc) {
      error = String(exc.message || exc);
    }
    render();
    // Without timers nothing else would read the end of the job.
    if (typeof setTimeout !== "function") return;
    later();
  }

  /* A job still running when the page opens (a reload, a return to the
     route, another tab): show it. */
  async function findRunning() {
    const seq = jobSeq;
    let body = {};
    try {
      const response = await api("/api/spec/import-jobs?state=active");
      if (!response.ok) return;
      body = await response.json();
    } catch { return; }
    if (seq !== jobSeq || job) return;
    const running = (body.jobs || [])[0];
    if (running) attach(running);
  }

  /* The Fleet launch proposal a milestone spec's import ends with
     (fleet_api.import_proposal, docs/fleet.md 7a): filed, skipped or
     refused, why, and the preflight rows a refusal carries. Before this the
     page drew none of it, and an import whose proposal was refused read as
     an import with no result. A filed proposal (or the pending one a skip
     points at) opens in the Fleet page's modal, as the milestone queue's
     「제안 열기」 does. */
  function proposalBlock(fp) {
    const box = node("div", `spec-leader spec-proposal spec-proposal-${fp.status || "unknown"}`);
    box.appendChild(node("h3", null, "Fleet 실행 제안"));
    const words = { filed: "제안을 올렸다", skipped: "제안하지 않았다(건너뜀)", refused: "제안이 거절되었다" };
    const rows = [["결과", words[fp.status] || String(fp.status || "?")]];
    if (fp.why) rows.push(["사유", String(fp.why)]);
    if (fp.epic) rows.push(["에픽", String(fp.epic)]);
    if (fp.running && fp.running.root) rows.push(["실행 중인 스케줄러", String(fp.running.root)]);
    box.appendChild(table(["항목", "값"], rows));
    const checks = Array.isArray(fp.preflight) ? fp.preflight : [];
    if (checks.length) {
      const warned = c => !c.ok && c.severity === "warning";
      box.appendChild(node("h3", null, `사전 점검 — 실패 ${checks.filter(c => !c.ok && !warned(c)).length}건`
        + (checks.some(warned) ? `, 경고 ${checks.filter(warned).length}건` : "") + ` / ${checks.length}건`));
      box.appendChild(table(["점검", "결과", "내용"],
        checks.map(c => [String(c.label || c.id || "?"), c.ok ? "통과" : warned(c) ? "경고" : "실패", String(c.detail || "")])));
    }
    const rid = fp.proposal && fp.proposal.id;
    if (rid && (fp.status === "filed" || fp.status === "skipped")) {
      const row = node("div", "spec-row");
      const open = button("제안 열기", () => {
        if (globalThis.FleetPage && typeof globalThis.FleetPage.openProposal === "function") globalThis.FleetPage.openProposal(rid);
        else if (typeof location !== "undefined") location.hash = "#/fleet";
      });
      open.setAttribute("aria-label", `제안 ${rid} 열기`);
      row.appendChild(open);
      row.appendChild(node("span", "wt-muted", `제안 ${rid}`));
      box.appendChild(row);
    }
    return box;
  }

  function jobBlock() {
    const box = node("div", "spec-leader spec-job");
    const total = job.total || 0, done = job.done || 0;
    const words = { running: "실행 중", cancelling: "취소 요청됨 — 실행 중인 action이 끝나면 멈춘다",
      done: "완료", cancelled: "취소됨", failed: "중단됨" };
    box.appendChild(node("h3", null, `import 진행 — ${job.spec}`));
    const row = node("div", "spec-row");
    const bar = node("progress");
    bar.max = Math.max(total, 1); bar.value = done;
    bar.setAttribute("aria-label", "import 진행");
    row.appendChild(bar);
    row.appendChild(node("span", "spec-job-count", total ? `${done} / ${total} action` : "준비 중(보드 확인)"));
    row.appendChild(node("span", "wt-muted", words[job.state] || job.state));
    if (ACTIVE.includes(job.state)) {
      row.appendChild(button(job.state === "cancelling" ? "취소 요청됨" : "import 취소",
        cancelImport, job.state !== "running"));
    }
    box.appendChild(row);
    if (job.current) box.appendChild(node("p", "spec-summary", `실행 중: ${job.current}`));
    return box;
  }

  function onText(value) {
    // The text an import is running stays put until it answers (the editor
    // is read-only then; this is the guard for any other way in).
    if (importing) { render(); return; }
    text = value;
    // A changed spec is an unchecked spec: nothing below it describes it any
    // more, the workspace chosen for the old text included -- nor does an
    // answer still on its way about the old text.
    sequence++; busy = false;
    workspace = ""; spec = null; errors = []; lines = []; shown = null; planner = null;
    plan = null; log = null; notice = ""; error = "";
    pending = null; job = null;
    schedule();
    render();
  }

  /* A pause in typing checks the text. The page module also runs where
     there are no timers (the node harness), and there it waits for the
     button. */
  function schedule() {
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
    if (!auto || !text.trim() || typeof setTimeout !== "function") return;
    timer = setTimeout(() => { timer = null; check(); }, AUTO_DELAY);
  }

  async function insertTemplate() {
    if (importing) return;
    if (text.trim() && !confirm("지금 입력한 명세를 예시 템플릿으로 바꾼다.")) return;
    try {
      const response = await api("/api/spec/template");
      const body = await response.json();
      if (!response.ok || typeof body.yaml !== "string") throw new Error(body.error || `HTTP ${response.status}`);
      onText(body.yaml);
    } catch (exc) {
      error = String(exc.message || exc); render();
    }
  }

  /* Select line `n` (1-based) of the editor and bring it into view. */
  function jump(n) {
    const editor = frame && frame.editor;
    if (!editor) return;
    const rows = text.split("\n");
    let start = 0;
    for (let i = 0; i < n - 1 && i < rows.length; i++) start += rows[i].length + 1;
    const end = start + (rows[n - 1] || "").length;
    if (typeof editor.focus === "function") editor.focus();
    if (typeof editor.setSelectionRange === "function") editor.setSelectionRange(start, end);
    if (editor.scrollHeight && rows.length) {
      editor.scrollTop = Math.max(0, (n - 3) * (editor.scrollHeight / rows.length));
    }
  }

  function leaderBlock() {
    const box = node("div", "spec-leader");
    box.appendChild(node("h3", null, "리더"));
    const row = node("div", "spec-row");
    if (spec.leader_mode === "none") {
      // A fleet's spec: no leader of its own, the tree's root is a
      // top-level agent (parent: none). Its profile is the agent's, or
      // this one when the agent names none.
      row.appendChild(node("span", "wt-muted",
        "리더 없음 — parent: none 인 최상위 에이전트가 트리의 뿌리다. 프로필이 없는 최상위 에이전트는 아래 프로필로 시작한다."));
      const p = node("input");
      p.setAttribute("aria-label", "프로필");
      p.placeholder = "프로필(프로필 없는 최상위 에이전트에 쓴다)";
      p.value = profile;
      p.oninput = () => { profile = p.value; };
      row.appendChild(p);
      box.appendChild(row);
      if (leaderError) box.appendChild(node("p", "wt-error", leaderError));
      return box;
    }
    if (spec.mesh_mode === "attach") {
      row.appendChild(node("span", "wt-muted",
        `attach — 메시 ${spec.mesh}의 현 리더를 쓴다. 세션을 적으면 그 세션이 현 리더인지 확인한다.`));
    } else {
      const kind = node("select");
      kind.setAttribute("aria-label", "리더");
      for (const [value, label] of [["", "선택…"], ["own", "own — 이 명세 전용 리더를 새로 띄운다"],
        ["shared", "shared — 기존 리더 세션을 합류시킨다"]]) {
        const o = node("option", null, label); o.value = value;
        kind.appendChild(o);
      }
      kind.value = leaderKind;
      kind.onchange = () => { leaderKind = kind.value; plan = null; render(); };
      row.appendChild(kind);
    }
    if (spec.mesh_mode === "attach" || leaderKind === "shared") {
      const session = node("input");
      session.setAttribute("aria-label", "리더 세션");
      session.placeholder = spec.candidates.length ? spec.candidates.join(", ") : "세션 이름";
      session.value = leaderSession;
      session.oninput = () => { leaderSession = session.value; plan = null; };
      row.appendChild(session);
    }
    if (leaderKind === "own" && spec.mesh_mode !== "attach") {
      const p = node("input");
      p.setAttribute("aria-label", "프로필");
      p.placeholder = "프로필(새 최상위 세션에 필요)";
      p.value = profile;
      p.oninput = () => { profile = p.value; };
      row.appendChild(p);
    }
    box.appendChild(row);
    if (leaderError) box.appendChild(node("p", "wt-error", leaderError));
    return box;
  }

  /* Where the import writes: the board directory, and the choice of
     workspace when the spec names none. Choosing re-checks, so the
     directory shown is the one the daemon resolved. */
  function boardBlock() {
    const box = node("div", "spec-leader");
    box.appendChild(node("h3", null, "보드"));
    if (!spec.workspace || workspace) {
      const row = node("div", "spec-row");
      const pick = node("select");
      pick.setAttribute("aria-label", "워크스페이스");
      for (const name of ["", ...spec.workspaces]) {
        const o = node("option", null, name || "워크스페이스 선택…"); o.value = name;
        pick.appendChild(o);
      }
      pick.value = workspace;
      pick.onchange = () => { workspace = pick.value; plan = null; check(); };
      row.appendChild(pick);
      box.appendChild(row);
    }
    if (spec.board_dir) box.appendChild(node("p", "spec-summary", `import가 쓰는 보드: ${spec.board_dir}`));
    if (spec.board_error) box.appendChild(node("p", "wt-error", spec.board_error));
    return box;
  }

  /* cols: a class per column (claunch-nau1i), on its header and cells:
     spec-c-short keeps a short value on one line, spec-c-key also cuts a
     long key with an ellipsis and keeps it whole in the tooltip,
     spec-c-wide takes the width the others leave, spec-c-list wraps only
     between the items of a list. rowClass(cells, i) adds a class to a row. */
  function table(head, rows, cols = [], rowClass = null) {
    const t = node("table", "spec-table");
    const tr = node("tr");
    head.forEach((h, i) => tr.appendChild(node("th", cols[i] || null, h)));
    t.appendChild(tr);
    rows.forEach((cells, i) => {
      const r = node("tr", rowClass ? rowClass(cells, i) || null : null);
      cells.forEach((c, j) => {
        const td = node("td", cols[j] || null, c);
        if (cols[j] === "spec-c-key" && c) td.title = c;
        r.appendChild(td);
      });
      t.appendChild(r);
    });
    return t;
  }

  // A long table scrolls inside the modal, both ways, with its header kept.
  function scroller(t) {
    const box = node("div", "spec-scroll");
    box.appendChild(t);
    return box;
  }

  /* The planner fields a milestone spec carries (workspec.PLANNER_REQUIRED,
     then milestone.PLANNER_EDITABLE), always listed; other keys the spec or
     the board epic records follow. */
  const PLANNER_FIELDS = ["format", "kind", "server", "workspace", "project", "milestone", "repo",
    "base_branch", "integration_branch", "command", "candidate_test", "landing", "build_command",
    "remote", "excluded_globs", "shared_globs", "play_check_command"];
  const NONE = "기록 없음";
  function plannerValue(v) {
    if (v === undefined || v === null || v === "") return NONE;
    if (Array.isArray(v)) return v.length ? v.map(x => typeof x === "object" ? JSON.stringify(x) : String(x)).join(", ") : NONE;
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }

  function plannerBlock() {
    const box = node("div", "spec-planner");
    if (!planner) {
      box.appendChild(node("h3", null, "planner"));
      box.appendChild(node("p", "wt-muted", `${NONE}: 이 명세에는 planner 블록이 없다(일반 작업 명세).`));
      return box;
    }
    const mine = planner.spec || {}, theirs = planner.board;
    const keys = [...PLANNER_FIELDS];
    for (const k of [...Object.keys(mine), ...Object.keys(theirs || {})]) if (!keys.includes(k)) keys.push(k);
    const differ = k => theirs && JSON.stringify(mine[k] ?? null) !== JSON.stringify(theirs[k] ?? null);
    const changed = keys.filter(differ);
    box.appendChild(node("h3", null, theirs
      ? `planner — 보드 에픽 ${planner.epic}과 다른 값 ${changed.length}개` : "planner"));
    if (!theirs) {
      box.appendChild(node("p", planner.board_error ? "wt-error" : "wt-muted",
        planner.board_error ? `보드 에픽과 대조하지 못했다: ${planner.board_error}`
          : spec && spec.board_dir ? "보드에 이 명세의 마일스톤 에픽이 없다(첫 import)."
            : "보드가 정해지지 않아 보드 에픽과 대조하지 않았다."));
    } else if (changed.length) {
      box.appendChild(node("p", "wt-error",
        `값이 다른 항목: ${changed.join(", ")}. 한 마일스톤 에픽은 planner 연결 하나를 유지하므로 이대로 import하면 거절된다.`));
    }
    const head = theirs ? ["항목", "명세", `보드 에픽 ${planner.epic}`, "비교"] : ["항목", "명세"];
    const cols = theirs ? ["spec-c-short", "spec-c-wide", "spec-c-wide", "spec-c-short"] : ["spec-c-short", "spec-c-wide"];
    box.appendChild(scroller(table(head,
      keys.map(k => theirs
        ? [k, plannerValue(mine[k]), plannerValue(theirs[k]), differ(k) ? "다름" : "같음"]
        : [k, plannerValue(mine[k])]),
      cols, cells => theirs && cells[3] === "다름" ? "spec-diff" : null)));
    return box;
  }

  function errorList() {
    const list = node("ul", "spec-errors");
    errors.forEach((e, i) => {
      const at = lines[i];
      if (!at) { list.appendChild(node("li", null, e)); return; }
      // An error with a known line leads with a button that selects it.
      const item = node("li");
      const go = node("button", "spec-line", `줄 ${at}`);
      go.type = "button";
      go.setAttribute("aria-label", `줄 ${at}로 이동`);
      go.onclick = () => jump(at);
      item.appendChild(go);
      item.appendChild(node("span", null, e));
      list.appendChild(item);
    });
    return list;
  }

  /* The sessions an import starts, as a tree under the leader, and the work
     it files in the order it can begin. Shown as soon as the spec is valid. */
  function previewBlock() {
    const box = node("div", "spec-preview");
    const sessions = shown.sessions || [];
    box.appendChild(plannerBlock());
    box.appendChild(node("h3", null, `세션 미리보기 — ${sessions.length}개`));
    box.appendChild(scroller(table(["에이전트", "kind", "역할", "워크플로", "큐(첫 이슈로 spawn)", "리뷰", "연결"],
      sessions.map(s => [
        "  ".repeat(Math.max(0, s.depth - 1)) + (s.depth ? "└ " : "") + s.id +
          (s.kind === "leader" ? ` (${s.mode})` : ""),
        s.kind,
        [s.role, ...(s.subroles || [])].join(" + "),
        s.workflow || "—",
        (s.queue || []).join(", "),
        (s.reviews || []).join(", "),
        (s.connect || []).join(", "),
      ]),
      ["spec-c-tree", "spec-c-short", "spec-c-short", "spec-c-short", "spec-c-wide", "spec-c-list", "spec-c-list"])));
    const tasks = [...(shown.tasks || [])].sort((a, b) => a.wave - b.wave || a.priority - b.priority);
    box.appendChild(node("h3", null, `작업 미리보기 — 이슈 ${tasks.length}개`));
    box.appendChild(node("p", "wt-muted",
      "단계: 선행 이슈(blocked_by)로 계산한 착수 순서(0부터). 결정 대기가 있는 이슈는 그 결정에 답이 날 때까지 착수하지 않는다."));
    box.appendChild(scroller(table(["단계", "key", "type", "P", "제목", "부모", "선행", "담당", "리뷰", "결정 대기"],
      tasks.map(t => [String(t.wave), t.key, t.type, String(t.priority), t.title, t.parent || "",
        t.blocked_by.join(", "), t.assignee, t.review, t.gated_by.join(", ")]),
      ["spec-c-short", "spec-c-key", "spec-c-short", "spec-c-short", "spec-c-wide", "spec-c-key",
        "spec-c-list", "spec-c-short", "spec-c-short", "spec-c-list"])));
    const contracts = shown.contracts || [];
    if (contracts.length) {
      box.appendChild(node("h3", null, `계약 — doc 이슈 ${contracts.length}개`));
      box.appendChild(scroller(table(["id", "kind", "제목", "당사자"],
        contracts.map(c => [c.id, c.kind || "", c.title, c.parties.join(", ")]),
        ["spec-c-key", "spec-c-short", "spec-c-wide", "spec-c-list"])));
    }
    const decisions = shown.decisions || [];
    if (decisions.length) {
      box.appendChild(node("h3", null, `미결 결정 ${decisions.length}건`));
      box.appendChild(scroller(table(["key", "질문", "권장", "막는 이슈"],
        decisions.map(d => [d.key, d.question, d.recommended, d.gates.join(", ")]),
        ["spec-c-key", "spec-c-wide", "spec-c-wide", "spec-c-list"])));
    }
    return box;
  }

  /* The editor and its controls, built once per root and kept across
     redraws so typing keeps its caret. */
  function build(root) {
    const intro = node("p", "wt-muted",
      "명세 YAML을 붙여넣거나 파일로 읽고, 검증 → 미리보기 → 리더 선택 → plan → import 순서로 진행한다. 마일스톤 명세와 일반 작업 명세(spec: 1)를 모두 받는다. 일반 작업 명세의 import는 명세의 세션을 바로 만든다. 형식은 docs/work-spec.md, 작성 안내는 work-spec skill.");

    const source = node("div", "spec-row");
    const file = node("input");
    file.type = "file"; file.accept = ".yaml,.yml,text/yaml";
    file.setAttribute("aria-label", "명세 파일");
    file.onchange = async () => {
      const f = file.files && file.files[0];
      if (f) onText(await f.text());
    };
    source.appendChild(file);
    const templateButton = button("예시 템플릿", insertTemplate);
    source.appendChild(templateButton);
    const toggle = node("label", "spec-auto");
    const box = node("input");
    box.type = "checkbox"; box.checked = auto;
    box.setAttribute("aria-label", "입력 중 자동 검증");
    box.onchange = () => { auto = !!box.checked; schedule(); };
    toggle.appendChild(box);
    toggle.appendChild(node("span", null, "입력 중 자동 검증"));
    source.appendChild(toggle);

    const editor = node("textarea", "spec-text");
    editor.setAttribute("aria-label", "명세 YAML");
    editor.rows = 18; editor.spellcheck = false;
    editor.value = text;
    editor.oninput = () => onText(editor.value);

    const actions = node("div", "spec-row");
    const checkButton = button("검증", check);
    actions.appendChild(checkButton);
    const status = node("span", "wt-muted");
    actions.appendChild(status);

    const body = node("div", "spec-body");
    root.replaceChildren(intro, source, editor, actions, body);
    return { root, file, templateButton, editor, checkButton, status, body };
  }

  /* The import is waiting on a person to say whether this machine may
     register the spec's workspace. The card itself — with Approve, Reject
     and +15 min — is on the notification panel (app.js's `workspace` gate
     kind); this block says which request it is and what the server found, so
     the reader can match the card to the import they just ran. The path and
     the verdict are `request.check`, the server's own reading of the
     directory, because trusting the YAML's `workspace_path` is exactly what
     that gate refuses to do. */
  function pendingBlock() {
    const box = node("div", "spec-leader");
    box.appendChild(node("h3", null, "workspace 승인 대기"));
    box.appendChild(node("p", "spec-row",
      `워크스페이스 '${pending.workspace}' 은(는) 이 머신에 등록되어 있지 않다. ` +
      "알림 패널의 카드에서 승인하면 등록한 뒤 import 를 계속하고, " +
      "거부하면 아무것도 등록하거나 쓰지 않는다."));
    const check = pending.check || {};
    box.appendChild(table(["항목", "값"], [
      ["워크스페이스", pending.workspace || "?"],
      ["후보 경로", pending.candidate || "?"],
      ["서버 확인", check.ok
        ? (check.board ? "beads 보드 있음" : "beads 보드 없음")
        : (check.why || "확인 실패")],
      ["요청 id", pending.id || "?"],
    ]));
    return box;
  }

  function render() {
    const root = view();
    if (!root) return;
    if (!frame || frame.root !== root) frame = build(root);
    if (frame.editor.value !== text) frame.editor.value = text;
    frame.editor.readOnly = importing;
    frame.file.disabled = importing;
    frame.templateButton.disabled = importing;
    frame.checkButton.textContent = busy ? "처리 중…" : "검증";
    frame.checkButton.disabled = busy || importing || !text.trim();
    frame.status.textContent = !text.trim() ? "" : importing ? "import 실행 중…" : busy ? "검증 중…"
      : spec ? "형식 오류 없음" : errors.length ? `오류 ${errors.length}건` : "";

    const parts = [];
    if (error) parts.push(node("p", "wt-error", error));
    if (pending) parts.push(pendingBlock());
    if (errors.length) {
      parts.push(node("h3", null, `오류 ${errors.length}건`));
      parts.push(errorList());
    }
    if (spec) {
      parts.push(node("p", "spec-summary",
        `${spec.name}${spec.title ? ` — ${spec.title}` : ""} · 메시 ${spec.mesh} (${spec.mesh_mode})` +
        ` · 에이전트 ${spec.agents} · 이슈 ${spec.issues}` +
        (spec.workspace ? ` · workspace ${spec.workspace}` : "")));
      if (shown) parts.push(previewBlock());
      parts.push(boardBlock());
      parts.push(leaderBlock());
      const next = node("div", "spec-row");
      next.appendChild(button("plan 미리보기", preview, busy));
      next.appendChild(button("import 실행", runImport, busy || importing || !plan || !!spec.board_error));
      parts.push(next);
    }
    if (plan) {
      parts.push(node("h3", null, `plan — action ${plan.length}개`));
      parts.push(table(["#", "action"], plan.map((p, i) => [String(i + 1), p.line])));
    }
    if (job) parts.push(jobBlock());
    if (job && job.fleet_proposal) parts.push(proposalBlock(job.fleet_proposal));
    if (notice) parts.push(node("p", "wt-notice", notice));
    if (log && log.length) {
      parts.push(node("h3", null, "import 결과"));
      parts.push(table(["action", "대상", "결과", "내용"],
        log.map(r => [r.do, r.what, r.result, r.detail || ""])));
    }
    frame.body.replaceChildren(...parts);
  }

  function open(el) {
    if (el) host = el;
    render();
    if (job && importing) refresh();
    else if (!job) findRunning();
  }

  /* Another view hands a spec over (the Fleet launch tab's 「명세 import로 열기」):
     it replaces the text, keeps the workspace and profile it was made for,
     and is checked at once. */
  function load(yamlText, opts = {}) {
    if (importing) return false;
    onText(String(yamlText || ""));
    if (opts.workspace) workspace = String(opts.workspace);
    if (opts.profile) profile = String(opts.profile);
    check();
    return true;
  }

  /* Closing the modal: an answer still in flight no longer draws, and the
     job is no longer polled (open() picks it up again). */
  function stop() {
    sequence++; jobSeq++; busy = false;
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
    if (pollTimer !== null && typeof clearTimeout === "function") clearTimeout(pollTimer);
    pollTimer = null;
  }

  return { open, stop, leaderChoice, load, refresh };
})();
