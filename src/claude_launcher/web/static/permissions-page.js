/* Who may write which worktree, and what waits on a person for it
   (claunch-bxqxw). Two places draw with this file:

   - the 권한 section of a session's detail panel, under Flags
     (`section(s)`, read from GET /api/sessions/<name>/permissions);
   - the Permissions page, #/permissions (`open()`, GET /api/permissions):
     every recorded worktree and every pending request.

   Both list what waits on a person in two separate groups, because the user
   asked for them apart: (1) worktree permission requests -- filed when a
   cflow v2 node was refused for not owning the tree (daemon/tree_requests.py)
   -- and (2) run gates waiting on a person, drawn from the run polls'
   records (runGateLast) and answered by app.js's own runGateButtons, which
   post to the existing approve/select routes. This file adds no way to
   answer a gate.

   Every change here is a dashboard login's: POST /api/trees/action and
   /api/tree-requests/<id>/<verb> refuse a token (a session or a shell), so
   a session cannot grant itself a tree. The notice card of a tree request
   (app.js, kind "treereq") draws its title, body and buttons from here too.
*/
globalThis.PermissionsPage = (() => {
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  };

  const STATE_WORD = { live: "실행 중", exited: "종료됨", unknown: "기록 없음" };
  const ROLE_WORD = { owner: "소유자", "co-writer": "공동 작성자", none: "권한 없음" };
  const REASON_WORD = {
    "not-owner": "소유자도 공동 작성자도 아닌 세션이 작업 트리를 쓰는 노드에 들어가려 했다",
    "co-writer": "공동 작성자가 커밋 또는 브랜치를 바꾸는 노드에 들어가려 했다(소유자만 커밋한다, D6)",
  };
  const ACTION_LABEL = { "take-over": "소유자로 넘기기", "co-writer": "공동 작성자 허용" };
  const ACTION_TITLE = {
    "take-over": "이 세션을 이 워크트리의 소유자로 기록한다. 이전 소유자는 기록에 남는다. " +
      "세션에는 거절된 노드를 다시 실행하라는 알림이 간다",
    "co-writer": "이 세션을 이 워크트리의 공동 작성자로 기록한다. 커밋과 브랜치 변경은 " +
      "소유자만 한다. 세션에는 거절된 노드를 다시 실행하라는 알림이 간다",
  };

  /* The last part of a worktree path, which is what tells one from another
     (the folders above it are the same on every row). */
  function shortTree(path) {
    const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : String(path || "?");
  }

  function stateText(name, state) {
    return name ? `${name} (${STATE_WORD[state] || STATE_WORD.unknown})` : "없음";
  }

  // ---------------------------------------------------------------- posts

  async function post(path, body, what) {
    try {
      const resp = await api(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        await modalInfo(`${what}에 실패했습니다`, data.error || `HTTP ${resp.status}`);
        return null;
      }
      return data;
    } catch (err) {
      await modalInfo(`${what}에 실패했습니다`, err && err.message ? err.message : "request failed");
      return null;
    }
  }

  /* Redraw every place that shows this data: the detail panel, the page and
     the notice cards. */
  function changed(name) {
    if (name) cache.delete(name);
    else cache.clear();
    if (typeof refreshSession === "function") refreshSession();
    if (pageOpen) load();
    if (typeof refreshTreeRequestGate === "function") refreshTreeRequestGate();
  }

  async function treeAction(path, action, session) {
    const word = { "take-over": `${session}을(를) 소유자로 기록`,
      grant: `${session}을(를) 공동 작성자로 기록`,
      revoke: `${session}의 공동 작성자 권한 회수` }[action] || action;
    const ok = await modalConfirm(`${shortTree(path)}: ${word}?`,
      `${path}\n대시보드 로그인에서만 바꿀 수 있습니다.`, "바꾸기", action === "revoke");
    if (!ok) return false;
    const data = await post("/api/trees/action", { path, action, session }, word);
    if (data) changed(session);
    return !!data;
  }

  /* Approve or reject one request. Whether the session was told comes back
     with the answer; an exited session is said so, never shown as told. */
  async function settle(rec, verb, action) {
    const what = verb === "approve" ? `${rec.session}의 요청 승인(${ACTION_LABEL[action]})`
      : `${rec.session}의 요청 거절`;
    const data = await post(`/api/tree-requests/${encodeURIComponent(rec.id)}/${verb}`,
      verb === "approve" ? { action } : {}, what);
    if (!data) return false;
    const out = data.request || {};
    const told = out.told
      ? "세션에 알림을 보냈습니다."
      : `통지 안 됨(세션 종료): ${out.told_why || "알림을 보내지 못했습니다"}`;
    if (typeof notify === "function") {
      notify(`${what}: 완료`, told, { source: "page", level: out.told ? "info" : "warn" });
    }
    changed(rec.session);
    return true;
  }

  // ---------------------------------------------------------------- requests

  function requestTitle(rec) {
    return `워크트리 쓰기 권한 요청: ${rec.session || "?"} → ${shortTree(rec.tree)}`;
  }

  function requestBody(rec) {
    const box = node("div", "notice-sub gate-reason perm-req-body");
    box.appendChild(node("div", null, REASON_WORD[rec.reason] || rec.reason || ""));
    box.appendChild(node("div", null,
      `노드: ${rec.label || rec.node || "?"} · 워크트리: ${rec.tree || "?"}`));
    box.appendChild(node("div", null,
      `현재 소유자: ${stateText(rec.owner, rec.owner_state)}` +
      (rec.session_state === "exited" ? " · 요청한 세션은 종료됨(승인해도 통지되지 않는다)" : "")));
    box.appendChild(node("div", "perm-req-note",
      "노드는 이미 실패했다. 승인하면 기록이 바뀌고 세션에 다시 실행하라는 알림이 간다."));
    return box;
  }

  function requestButtons(rec, after) {
    const out = [];
    const press = (label, cls, title, run) => {
      const b = node("button", `wf-btn ${cls}`.trim(), label);
      b.type = "button";
      b.title = title;
      b.addEventListener("click", async (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        b.disabled = true;
        const done = await run();
        b.disabled = false;
        if (done && after) after();
      });
      return b;
    };
    for (const action of rec.actions || ["take-over", "co-writer"]) {
      out.push(press(ACTION_LABEL[action] || action, "approve perm-approve",
        ACTION_TITLE[action] || "", () => settle(rec, "approve", action)));
    }
    out.push(press("거절", "clear perm-reject",
      "기록을 바꾸지 않고 요청을 닫는다. 세션에는 거절되었다는 알림이 간다",
      () => settle(rec, "reject")));
    return out;
  }

  function requestRow(rec) {
    const row = node("div", "perm-req");
    row.dataset.request = rec.id;
    row.appendChild(node("div", "perm-req-title", requestTitle(rec)));
    row.appendChild(requestBody(rec));
    const actions = node("div", "perm-actions");
    for (const b of requestButtons(rec)) actions.appendChild(b);
    row.appendChild(actions);
    return row;
  }

  // ---------------------------------------------------------------- run gates

  /* The run gates waiting on a person, from the same records the notice
     panel draws (app.js runGateLast); `session` narrows them to one. */
  function runGates(session) {
    let pending = [];
    try { pending = (runGateLast && runGateLast.pending) || []; } catch { pending = []; }
    return pending.filter((rec) => !session || rec.session === session);
  }

  function gateRow(rec) {
    const row = node("div", "perm-gate");
    row.dataset.gate = rec.id;
    const title = typeof runGateTitle === "function" ? runGateTitle(rec) : (rec.label || rec.id);
    row.appendChild(node("div", "perm-gate-title", `${rec.session}: ${title}`));
    if (rec.prompt) row.appendChild(node("div", "perm-gate-prompt", rec.prompt));
    const actions = node("div", "perm-actions");
    if (typeof runGateButtons === "function") {
      for (const b of runGateButtons(rec, () => changed(rec.session))) actions.appendChild(b);
    }
    if (typeof runGateShortfall === "function") {
      const short = runGateShortfall(rec);
      if (short) row.appendChild(node("div", "perm-gate-note", short));
    }
    row.appendChild(actions);
    return row;
  }

  // ---------------------------------------------------------------- groups

  function group(cls, title, hint, rows) {
    const box = node("div", `perm-group ${cls}`);
    const head = node("h4", "perm-group-title", `${title} · ${rows.length}`);
    head.title = hint;
    box.appendChild(head);
    if (!rows.length) box.appendChild(node("p", "perm-empty", "없음"));
    for (const r of rows) box.appendChild(r);
    return box;
  }

  function requestsGroup(recs) {
    return group("perm-group-requests", "① 워크트리 권한 요청",
      "소유자가 아니라는 이유로 거절된 cflow 노드가 남긴 요청. 승인하면 워크트리 기록이 바뀐다",
      recs.map(requestRow));
  }

  function gatesGroup(recs, oneSession) {
    return group("perm-group-gates",
      oneSession ? "② 이 세션 런의 사람 대기 게이트" : "② 런의 사람 대기 게이트",
      "런이 사람의 답을 기다리는 질문·선택. 답은 알림 패널과 같은 경로로 간다",
      recs.map(gateRow));
  }

  // ---------------------------------------------------------------- trees

  function treeRow(tree, session) {
    const row = node("div", "perm-tree" + (tree.here ? " here" : ""));
    row.dataset.tree = tree.path;
    const head = node("div", "perm-tree-head");
    const name = node("span", "perm-tree-name", shortTree(tree.path));
    name.title = tree.path;
    head.appendChild(name);
    if (session) head.appendChild(node("span", `perm-chip role-${tree.role}`, ROLE_WORD[tree.role] || tree.role));
    if (tree.here) head.appendChild(node("span", "perm-chip", "현재 디렉터리"));
    row.appendChild(head);
    const owner = node("div", "perm-tree-owner" + (tree.owner_state === "exited" ? " gone" : ""),
      `소유자: ${stateText(tree.owner, tree.owner_state)}` +
      (tree.taken_over_from ? ` · 이전 소유자 ${tree.taken_over_from}` : ""));
    row.appendChild(owner);
    const writers = node("div", "perm-tree-writers");
    const list = tree.co_writers || [];
    writers.appendChild(node("span", null, list.length ? "공동 작성자: " : "공동 작성자: 없음"));
    for (const w of list) {
      const item = node("span", "perm-writer", stateText(w.session, w.state));
      const revoke = node("button", "wf-btn clear perm-revoke", "회수");
      revoke.type = "button";
      revoke.title = `${w.session}의 공동 작성자 권한을 회수한다`;
      revoke.addEventListener("click", () => treeAction(tree.path, "revoke", w.session));
      item.appendChild(revoke);
      writers.appendChild(item);
    }
    row.appendChild(writers);
    if (session && tree.role !== "owner") {
      const actions = node("div", "perm-actions");
      const take = node("button", "wf-btn approve perm-take", "이 세션을 소유자로");
      take.type = "button";
      take.title = ACTION_TITLE["take-over"];
      take.addEventListener("click", () => treeAction(tree.path, "take-over", session));
      actions.appendChild(take);
      if (tree.role === "none") {
        const grant = node("button", "wf-btn perm-grant", "공동 작성자로 지정");
        grant.type = "button";
        grant.title = ACTION_TITLE["co-writer"];
        grant.addEventListener("click", () => treeAction(tree.path, "grant", session));
        actions.appendChild(grant);
      }
      row.appendChild(actions);
    }
    return row;
  }

  // ---------------------------------------------------------------- the detail panel section

  /* Per session, the last answer, asked again at most every 10 s; a redraw
     draws the held answer at once, as the ro/rw button does. */
  const cache = new Map();

  async function loadSession(name) {
    const held = cache.get(name);
    if (held && (held.loading || Date.now() - held.at < 10000)) return;
    cache.set(name, { ...(held || {}), loading: true, at: Date.now() });
    let doc = null;
    let error = "";
    try {
      const resp = await api(`/api/sessions/${encodeURIComponent(name)}/permissions`);
      if (resp.ok) doc = await resp.json().catch(() => null);
      else error = `HTTP ${resp.status}`;
      if (resp.ok && !doc) error = "unreadable answer";
    } catch (err) {
      doc = null;
      error = err && err.message ? err.message : "request failed";
    }
    const before = held && held.doc ? JSON.stringify(held.doc) : "";
    cache.set(name, { doc, error, at: Date.now(), loading: false });
    if (doc && JSON.stringify(doc) !== before && typeof refreshSession === "function") {
      refreshSession();
    }
  }

  function section(s) {
    const name = s.name || "";
    // `sess-perms` is the card rule every detail section shares (style.css);
    // `sess-tree-perms` tells this one from the Claude permission-mode box.
    const box = node("div", "sess-perms sess-tree-perms");
    const head = node("h3", null, "권한");
    head.title = "이 세션의 ro/rw, 이 세션이 쓰는 워크트리의 소유자·공동 작성자, " +
      "사람을 기다리는 요청. 바꾸는 것은 대시보드 로그인만 할 수 있다";
    box.appendChild(head);
    loadSession(name);
    const held = cache.get(name);
    const doc = held && held.doc;
    if (!doc) {
      box.appendChild(node("p", "perm-empty", held && !held.loading
        ? `읽지 못했습니다${held.error ? `: ${held.error}` : ""}` : "읽는 중…"));
      box.appendChild(gatesGroup(runGates(name).map((r) => r), true));
      return box;
    }
    const access = doc.access || {};
    box.appendChild(node("div", "perm-access",
      `세션 쓰기 권한: ${access.access || "?"} (${access.reason || access.source || "기본"}) — ` +
      "위 Flags의 ro/rw 버튼으로 바꾼다. 이 값은 워크트리 소유 기록과 별개다"));
    const trees = doc.trees || [];
    const treeBox = node("div", "perm-group perm-group-trees");
    treeBox.appendChild(node("h4", "perm-group-title", `워크트리 · ${trees.length}`));
    if (!trees.length) {
      treeBox.appendChild(node("p", "perm-empty",
        doc.cwd_tree && !doc.cwd_linked
          ? "메인 체크아웃이다. 소유 기록이 없다(D9)"
          : "소유 기록이 있는 워크트리가 없습니다"));
    }
    for (const t of trees) treeBox.appendChild(treeRow(t, name));
    box.appendChild(treeBox);
    box.appendChild(requestsGroup(doc.requests || []));
    box.appendChild(gatesGroup(runGates(name), true));
    return box;
  }

  // ---------------------------------------------------------------- the page

  let pageOpen = false;
  let sequence = 0;
  let timer = null;

  function host() { return document.getElementById("permissions-view"); }

  async function load() {
    const mine = ++sequence;
    let doc = null;
    let error = "";
    try {
      const resp = await api("/api/permissions");
      doc = await resp.json().catch(() => null);
      if (!resp.ok) error = (doc && doc.error) || `HTTP ${resp.status}`;
    } catch (err) {
      error = err && err.message ? err.message : "request failed";
    }
    if (mine !== sequence || !pageOpen) return;
    draw(doc || {}, error);
  }

  function draw(doc, error) {
    const view = host();
    if (!view) return;
    const page = node("div", "perm-page");
    page.appendChild(node("h2", null, "권한"));
    page.appendChild(node("p", "perm-note",
      "워크트리를 쓸 수 있는 세션과 사람을 기다리는 요청. 소유자·공동 작성자 기록은 " +
      "세션의 ro/rw와 별개다. 바꾸는 것은 대시보드 로그인만 할 수 있다."));
    // The milestone.* agent permissions are Settings ▸ Milestone's
    // (milestone-settings.js, claunch-4iggu): linked, not drawn here.
    const msLink = node("p", "perm-note perm-milestone-link");
    msLink.appendChild(document.createTextNode("에이전트가 할 수 있는 milestone 동작은 "));
    const msA = node("a", null, "Settings ▸ Milestone");
    msA.href = "#/settings/milestone";
    msLink.appendChild(msA);
    msLink.appendChild(document.createTextNode("에서 켜고 끈다."));
    page.appendChild(msLink);
    if (error) page.appendChild(node("p", "perm-error", `읽지 못했습니다: ${error}`));
    page.appendChild(requestsGroup(doc.requests || []));
    page.appendChild(gatesGroup(runGates(""), false));
    const trees = doc.trees || [];
    const treeBox = node("div", "perm-group perm-group-trees");
    treeBox.appendChild(node("h4", "perm-group-title", `워크트리 소유 기록 · ${trees.length}`));
    treeBox.appendChild(node("p", "perm-note",
      "소유자 넘기기와 공동 작성자 지정은 그 세션의 상세 패널 권한 절에서 한다. " +
      "소유자가 종료된 워크트리가 먼저 온다."));
    if (!trees.length) treeBox.appendChild(node("p", "perm-empty", "없음"));
    for (const t of trees) treeBox.appendChild(treeRow(t, ""));
    page.appendChild(treeBox);
    view.replaceChildren(page);
  }

  function open() {
    pageOpen = true;
    load();
    if (timer) clearInterval(timer);
    timer = setInterval(load, 10000);
  }

  function stop() {
    pageOpen = false;
    sequence++;
    if (timer) clearInterval(timer);
    timer = null;
  }

  return { open, stop, section, requestTitle, requestBody, requestButtons, requestRow,
    treeRow, treeAction, settle, shortTree, cache };
})();
