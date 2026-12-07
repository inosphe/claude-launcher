/* The work board (#/work, claunch-29dda): every task tree and what it waits
   on. Replaces the decision timeline (#/timeline) and the context page
   (#/context); docs/workboard.md records why.

   One read, GET /api/workboard (daemon/workboard.py), built on demand from
   the daemon's own records. The page draws, top to bottom:

   1. 응답 대기 -- the person's one queue: every open decision that holds up a
      running session, urgent first, then oldest first. Each row names the
      tree it belongs to and links to the session that waits.
   2. 작업 트리 -- one card per tree with a running session: the root (what
      the person asked for), its issue, and the sessions spawned under it,
      indented. Ended sessions of a live tree are folded behind one toggle.
   3. 쉬는 트리 / 정리 대기 -- folded: trees with no running session, and the
      decisions of sessions that are no longer running (mostly the
      release-decision asks of held sessions). Answering those moves no
      running work, so they are kept off the queue.

   Issue titles come from GET /api/beads/issues after the board is drawn;
   until they arrive the id stands alone. */
globalThis.WorkboardPage = (() => {
  const POLL_MS = 15000;
  const ISSUE_BATCH = 100;

  let data = null;
  let error = "";
  let loading = false;
  let sequence = 0;
  let pollTimer = null;
  let project = "";
  const showEnded = new Set();      // tree roots whose ended sessions are shown
  const issues = new Map();         // id -> {title, status} | null (asked, none)
  const issueAsked = new Set();

  const view = () => (typeof document !== "undefined" && document.getElementById
    ? document.getElementById("work-view") : null);

  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  /* Seconds as the shortest reading: "45초", "12분", "3시간", "2일". */
  function span(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return `${s}초`;
    if (s < 3600) return `${Math.floor(s / 60)}분`;
    if (s < 86400) return `${Math.floor(s / 3600)}시간`;
    return `${Math.floor(s / 86400)}일`;
  }

  /* How long ago an epoch-seconds stamp was; "" for none. */
  function ago(epoch, nowS) {
    if (!Number.isFinite(epoch)) return "";
    return `${span(nowS - epoch)} 전`;
  }

  /* When a window closes, read from now; "" for none. */
  function deadline(epoch, nowS) {
    if (!Number.isFinite(epoch)) return "";
    const left = epoch - nowS;
    return left <= 0 ? "마감 지남" : `${span(left)} 후 마감`;
  }

  /* The rows of a tree the card draws: every live session, and the ended
     ones only when the reader unfolded them. An ended session that still has
     a live descendant stays, so the indentation never loses a parent. */
  function visibleNodes(tree, showAll) {
    const nodes = tree.nodes || [];
    if (showAll) return nodes.slice();
    const keep = new Array(nodes.length).fill(false);
    // walk bottom-up: a node is kept when it is live or a later, deeper row
    // under it is kept (rows are in depth-first order)
    for (let i = nodes.length - 1; i >= 0; i--) {
      if (nodes[i].live || i === 0) { keep[i] = true; continue; }
      for (let j = i + 1; j < nodes.length && nodes[j].depth > nodes[i].depth; j++) {
        if (keep[j]) { keep[i] = true; break; }
      }
    }
    return nodes.filter((_, i) => keep[i]);
  }

  /* Every issue id the board names, in order of first appearance. */
  function issueIds(board) {
    const out = [];
    const seen = new Set();
    for (const group of [board.trees || [], board.resting || []]) {
      for (const t of group) {
        for (const n of t.nodes || []) {
          if (n.issue && !seen.has(n.issue)) { seen.add(n.issue); out.push(n.issue); }
        }
      }
    }
    return out;
  }

  /* The chain from the tree's root down to `name`, for a queue row. */
  function pathTo(board, root, name) {
    const tree = [...(board.trees || []), ...(board.resting || [])].find(t => t.root === root);
    if (!tree) return [name];
    const byName = new Map((tree.nodes || []).map(n => [n.name, n]));
    const chain = [];
    let cur = byName.get(name);
    const guard = new Set();
    while (cur && !guard.has(cur.name)) {
      guard.add(cur.name);
      chain.unshift(cur.name);
      cur = cur.parent ? byName.get(cur.parent) : null;
    }
    return chain.length ? chain : [name];
  }

  function stateOf(n) {
    if (!n.live) {
      return { cls: "ended", text: { hold: "보류", paused: "일시정지", delayed: "지연",
        failed: "실패" }[n.category] || n.category };
    }
    if (n.status === "busy") return { cls: "busy", text: "작업 중" };
    if (n.status === "starting") return { cls: "starting", text: "시작 중" };
    return { cls: "idle", text: "대기" };
  }

  function sessionLink(name, cls) {
    const a = node("a", cls || "wb-session", name);
    a.href = `#/s/${encodeURIComponent(name)}`;
    return a;
  }

  function issueLink(id) {
    const wrap = node("span", "wb-issue");
    const a = node("a", "wb-issue-id", id);
    a.href = `#/beads/${encodeURIComponent(id)}`;
    wrap.appendChild(a);
    const info = issues.get(id);
    if (info && info.title) {
      wrap.appendChild(node("span", "wb-issue-title", info.title));
      if (info.status) wrap.appendChild(node("span", `wb-issue-status s-${info.status}`, info.status));
    }
    return wrap;
  }

  function decisionRow(d, nowS, board) {
    const row = node("div", "wb-decision" + (d.urgent ? " urgent" : ""));
    const head = node("div", "wb-decision-head");
    head.appendChild(node("span", `wb-kind k-${d.kind}`, d.kind_label || d.kind));
    head.appendChild(node("span", "wb-decision-title", d.title));
    const when = node("span", "wb-when", ago(d.opened_at, nowS));
    when.title = Number.isFinite(d.opened_at) ? new Date(d.opened_at * 1000).toLocaleString() : "";
    head.appendChild(when);
    const close = deadline(d.closes_at, nowS);
    if (close) head.appendChild(node("span", "wb-deadline", close));
    row.appendChild(head);
    const where = node("div", "wb-decision-where");
    const chain = pathTo(board, d.root, d.session);
    chain.forEach((name, i) => {
      if (i) where.appendChild(node("span", "wb-sep", "›"));
      where.appendChild(sessionLink(name, i === chain.length - 1 ? "wb-session wb-target" : "wb-session"));
    });
    if (d.options && d.options.length) {
      where.appendChild(node("span", "wb-options", "선택지: " + d.options.join(" / ")));
    }
    row.appendChild(where);
    if (d.detail) row.appendChild(node("div", "wb-detail", d.detail));
    return row;
  }

  function treeCard(t, nowS) {
    const card = node("section", "wb-tree" + (t.needs ? " has-needs" : ""));
    const head = node("div", "wb-tree-head");
    head.appendChild(sessionLink(t.root, "wb-session wb-root"));
    if (t.issue) head.appendChild(issueLink(t.issue));
    head.appendChild(node("span", "wb-project", t.project));
    const counts = [`실행 ${t.live}`];
    if (t.busy) counts.push(`작업 중 ${t.busy}`);
    if (t.ended) counts.push(`종료 ${t.ended}`);
    head.appendChild(node("span", "wb-counts", counts.join(" · ")));
    if (t.needs) head.appendChild(node("span", "wb-badge needs", `응답 대기 ${t.needs}`));
    if (t.last_activity_at) head.appendChild(node("span", "wb-when", `활동 ${ago(t.last_activity_at, nowS)}`));
    card.appendChild(head);
    if (t.task_line) card.appendChild(node("div", "wb-task", t.task_line));

    const showAll = showEnded.has(t.root);
    const rows = visibleNodes(t, showAll);
    if (rows.length > 1 || showAll) {
      const list = node("div", "wb-nodes");
      for (const n of rows) {
        if (n.depth === 0) continue;
        const st = stateOf(n);
        const r = node("div", `wb-node st-${st.cls}`);
        r.style.paddingLeft = `${(n.depth - 1) * 18 + 6}px`;
        r.appendChild(node("span", `wb-dot st-${st.cls}`));
        r.lastChild.title = st.text;
        r.appendChild(sessionLink(n.name));
        r.appendChild(node("span", "wb-state", st.text));
        if (n.role) r.appendChild(node("span", "wb-role", n.role));
        if (n.issue) r.appendChild(issueLink(n.issue));
        else if (n.task_line) r.appendChild(node("span", "wb-node-task", n.task_line));
        if (n.needs) r.appendChild(node("span", "wb-badge needs", `대기 ${n.needs}`));
        if (n.parent_waits) {
          const b = node("span", "wb-badge parent", `부모 대기 ${n.parent_waits}`);
          b.title = "부모 세션이 답하는 게이트";
          r.appendChild(b);
        }
        if (n.parked) r.appendChild(node("span", "wb-badge parked", `정리 ${n.parked}`));
        if (n.last_activity_at) r.appendChild(node("span", "wb-when", ago(n.last_activity_at, nowS)));
        list.appendChild(r);
      }
      card.appendChild(list);
    }
    const hidden = (t.nodes || []).length - rows.length;
    if (hidden > 0 || showAll) {
      const toggle = node("button", "wb-fold",
        showAll ? "종료된 세션 접기" : `종료된 세션 ${hidden}개 보기`);
      toggle.type = "button";
      toggle.addEventListener("click", () => {
        if (showEnded.has(t.root)) showEnded.delete(t.root); else showEnded.add(t.root);
        render();
      });
      card.appendChild(toggle);
    }
    return card;
  }

  function restingRow(t, nowS) {
    const row = node("div", "wb-resting");
    row.appendChild(sessionLink(t.root, "wb-session wb-root"));
    if (t.issue) row.appendChild(issueLink(t.issue));
    else if (t.task_line) row.appendChild(node("span", "wb-node-task", t.task_line));
    row.appendChild(node("span", "wb-project", t.project));
    row.appendChild(node("span", "wb-counts", `세션 ${t.sessions}`));
    if (t.parked) row.appendChild(node("span", "wb-badge parked", `정리 ${t.parked}`));
    if (t.last_activity_at) row.appendChild(node("span", "wb-when", `활동 ${ago(t.last_activity_at, nowS)}`));
    return row;
  }

  function section(title, count, body, { folded = false, hint = "" } = {}) {
    const box = folded ? node("details", "wb-section") : node("section", "wb-section");
    const head = node(folded ? "summary" : "h3", "wb-section-head");
    head.appendChild(node("span", "wb-section-title", title));
    head.appendChild(node("span", "wb-section-count", String(count)));
    if (hint) head.appendChild(node("span", "wb-hint", hint));
    box.appendChild(head);
    box.appendChild(body);
    return box;
  }

  function render() {
    const host = view();
    if (!host) return;
    const scroll = host.scrollTop;
    host.replaceChildren();
    const top = node("div", "wb-top");
    top.appendChild(node("h2", "wb-title", "Work"));
    const c = data && data.counts;
    if (c) {
      top.appendChild(node("span", "wb-summary",
        `응답 대기 ${c.needs} · 작업 트리 ${c.active_trees} (실행 세션 ${c.live_sessions}, ` +
        `작업 중 ${c.busy_sessions}) · 쉬는 트리 ${c.resting_trees} · 정리 대기 ${c.parked}`));
    }
    const pick = node("select", "wb-project-pick");
    pick.appendChild(new Option("모든 프로젝트", ""));
    for (const p of (data && data.projects) || []) pick.appendChild(new Option(p, p));
    pick.value = project;
    pick.addEventListener("change", () => { project = pick.value; load(); });
    top.appendChild(pick);
    const again = node("button", "wb-refresh", loading ? "읽는 중…" : "새로 읽기");
    again.type = "button";
    again.disabled = loading;
    again.addEventListener("click", () => load());
    top.appendChild(again);
    if (data) {
      const when = node("span", "wb-when", `${new Date(data.generated_at * 1000).toLocaleTimeString()} 기준`);
      top.appendChild(when);
    }
    host.appendChild(top);
    if (error) host.appendChild(node("div", "wb-error", `읽기 실패: ${error}`));
    if (!data) {
      if (!error) host.appendChild(node("div", "wb-empty", "읽는 중…"));
      return;
    }
    const nowS = Date.now() / 1000;
    const broken = Object.entries(data.sources || {}).filter(([, v]) => v !== "ok");
    if (broken.length) {
      host.appendChild(node("div", "wb-error",
        "일부 출처를 읽지 못함: " + broken.map(([k, v]) => `${k} (${v})`).join(", ")));
    }

    const needs = node("div", "wb-list");
    for (const d of data.needs || []) needs.appendChild(decisionRow(d, nowS, data));
    if (!(data.needs || []).length) needs.appendChild(node("div", "wb-empty", "실행 중인 세션이 기다리는 결정이 없습니다."));
    host.appendChild(section("응답 대기", (data.needs || []).length, needs,
      { hint: "실행 중인 세션을 멈추고 있는 결정 · 긴급, 오래된 순" }));

    const trees = node("div", "wb-trees");
    for (const t of data.trees || []) trees.appendChild(treeCard(t, nowS));
    if (!(data.trees || []).length) trees.appendChild(node("div", "wb-empty", "실행 중인 세션이 없습니다."));
    host.appendChild(section("작업 트리", (data.trees || []).length, trees,
      { hint: "루트 세션과 그 아래 spawn된 세션 · 응답 대기 → 작업 중 → 최근 활동 순" }));

    const resting = node("div", "wb-list");
    for (const t of data.resting || []) resting.appendChild(restingRow(t, nowS));
    host.appendChild(section("쉬는 트리", (data.resting || []).length, resting,
      { folded: true, hint: "실행 중인 세션이 없는 트리(보류·일시정지·실패)" }));

    const parked = node("div", "wb-list");
    for (const d of data.parked || []) parked.appendChild(decisionRow(d, nowS, data));
    host.appendChild(section("정리 대기 결정", (data.parked || []).length, parked,
      { folded: true, hint: "실행 중이 아닌 세션의 결정 — 대부분 보류된 세션의 release-decision" }));
    host.scrollTop = scroll;
  }

  async function loadIssues(board) {
    const want = issueIds(board).filter(id => !issueAsked.has(id));
    if (!want.length) return;
    for (const id of want) issueAsked.add(id);
    for (let i = 0; i < want.length; i += ISSUE_BATCH) {
      const chunk = want.slice(i, i + ISSUE_BATCH);
      try {
        const response = await api(`/api/beads/issues?ids=${chunk.map(encodeURIComponent).join(",")}`);
        const body = await response.json();
        if (!response.ok) throw Error(body.error || `HTTP ${response.status}`);
        for (const it of body.issues || []) issues.set(it.id, { title: it.title || "", status: it.status || "" });
        for (const id of body.unread || []) issueAsked.delete(id);   // ask again next poll
      } catch {
        for (const id of chunk) issueAsked.delete(id);
      }
    }
    if (view() && !view().classList.contains("hidden")) render();
  }

  async function load() {
    const host = view();
    if (!host || host.classList.contains("hidden")) return;
    const seq = ++sequence;
    loading = true; render();
    try {
      const q = project ? `?project=${encodeURIComponent(project)}` : "";
      const response = await api(`/api/workboard${q}`);
      const body = await response.json();
      if (seq !== sequence) return;
      if (!response.ok) throw Error(body.error || `HTTP ${response.status}`);
      data = body; error = "";
    } catch (exc) {
      if (seq !== sequence) return;
      error = String(exc.message || exc);
    } finally {
      if (seq === sequence) {
        loading = false; render();
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(load, POLL_MS);
      }
    }
    if (seq === sequence && data) loadIssues(data);
  }

  function open() {
    render();
    load();
  }

  function stop() {
    sequence++;
    loading = false;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  }

  return { open, stop, span, ago, deadline, visibleNodes, issueIds, pathTo, stateOf };
})();
