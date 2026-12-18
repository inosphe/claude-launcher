/* Settings ▸ Milestone (#/settings/milestone, claunch-4iggu): which
   milestone.* actions an agent may take on its own, from the permissions
   table in ~/.claude-launcher/.claunch.yaml (permissions.py).

   GET /api/permissions/milestone gives one row per action: the value in
   force (allow/deny), the shipped default, and where the value comes from --
   the default, the config's row, or a malformed row (read as deny).
   POST /api/permissions/milestone {action, agent} writes that one value. The
   daemon takes it from a dashboard login only (a token request or an agent
   actor is refused with 403), and every caller reads the table fresh, so the
   change applies without a daemon restart.

   The worktree permissions (who may write which tree) are the Permissions
   page's (#/permissions, permissions-page.js); this tab links there and
   draws none of it.

   app.js draws the tab strip and calls panel() from renderWorkspaces() and
   refresh() from openSettings("milestone").
*/
globalThis.MilestoneSettings = (() => {
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  };

  const ACTION_TEXT = {
    "milestone.reject": "설계 회차를 gds6로 되돌린다 (milestone gds6 reject --apply)",
    "milestone.decision.answer": "gds6 결정 카드에 답을 쓴다 (milestone gds6 decision answer)",
    "milestone.run.stop.agent": "gds6 배달 실행을 직접 중단하고 보고한다 (milestone unlock stop --apply)",
    "milestone.decision.new": "gds6에 새 결정 카드를 만든다 (milestone gds6 decision new)",
    "milestone.export": "마일스톤을 gds6로 내보낸다 (milestone gds6 export)",
    "milestone.verify.waive": "verify 항목을 실행하지 않고 면제한다 (milestone verify waive)",
  };
  const SOURCE_TEXT = {
    default: "기본값",
    config: "설정 파일",
    malformed: "잘못 적힌 줄 — deny로 읽음",
  };

  const state = { doc: null, error: "", busy: "", notice: "", noticeError: "" };

  function rerender() {
    // Only while this tab is up: an answer that lands after the person left
    // Settings must not redraw a view they are not on.
    if (typeof renderWorkspaces !== "function") return;
    if (typeof wsOpen !== "undefined" && !wsOpen) return;
    if (typeof wsSection !== "undefined" && wsSection !== "milestone") return;
    renderWorkspaces();
  }

  async function refresh() {
    try {
      const resp = await api("/api/permissions/milestone");
      const doc = await resp.json().catch(() => null);
      if (!resp.ok) throw new Error((doc && doc.error) || `HTTP ${resp.status}`);
      state.doc = doc;
      state.error = "";
    } catch (err) {
      state.error = err && err.message ? err.message : String(err);
    }
    rerender();
  }

  async function save(action, agent) {
    state.busy = action;
    state.notice = "";
    state.noticeError = "";
    rerender();
    try {
      const resp = await api("/api/permissions/milestone", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, agent }),
      });
      const doc = await resp.json().catch(() => null);
      if (!resp.ok) throw new Error((doc && doc.error) || `HTTP ${resp.status}`);
      state.doc = doc;
      state.notice = `${action}: agent ${agent} 저장됨 — 재시작 없이 적용됩니다`;
    } catch (err) {
      state.noticeError = `${action}: 저장하지 못했습니다 (${err && err.message ? err.message : err})`;
    } finally {
      state.busy = "";
    }
    rerender();
  }

  function row(r) {
    const line = node("div", "ms-perm-row");
    line.dataset.action = r.action;
    const name = node("div", "ms-perm-name");
    name.appendChild(node("code", null, r.action));
    name.appendChild(node("div", "ms-perm-desc", ACTION_TEXT[r.action] || ""));
    line.appendChild(name);

    const pick = document.createElement("select");
    pick.className = "ms-perm-pick";
    pick.setAttribute("aria-label", `${r.action} agent`);
    for (const v of (state.doc && state.doc.values) || ["allow", "deny"]) {
      pick.appendChild(new Option(v, v));
    }
    pick.value = r.value;
    pick.disabled = !!state.busy;
    pick.addEventListener("change", () => save(r.action, pick.value));
    line.appendChild(pick);

    const src = node("span", "ms-perm-source ms-perm-source-" + r.source,
      SOURCE_TEXT[r.source] || r.source);
    if (r.source === "malformed") src.title = `설정 파일의 값: ${JSON.stringify(r.raw)}`;
    else if (r.source === "default") src.title = `기본값 ${r.default}`;
    line.appendChild(src);
    return line;
  }

  function panel() {
    const card = node("div", "card ms-perm-card");
    card.appendChild(node("h3", null, "Milestone 에이전트 권한"));
    card.appendChild(node("p", "ms-perm-note",
      "에이전트가 스스로 할 수 있는 milestone 동작이다. 사람은 이 표와 관계없이 " +
      "언제나 할 수 있다. 값은 바로 적용되며 데몬을 재시작하지 않아도 된다."));
    card.appendChild(node("p", "ms-perm-note",
      "바꾸는 것은 대시보드에 로그인한 사람만 할 수 있다. 토큰으로 인증한 요청과 " +
      "에이전트 세션의 요청은 거절된다. 이 판정은 요청이 밝힌 액터를 믿는 정책이고 " +
      "보안 경계가 아니다. 저장하면 설정 파일 전체가 다시 쓰여 YAML 주석은 남지 않는다."));
    const link = node("p", "ms-perm-note");
    link.appendChild(document.createTextNode("워크트리 쓰기 권한(소유자·공동 작성자)은 "));
    const a = node("a", "ms-perm-link", "Permissions 페이지");
    a.href = "#/permissions";
    link.appendChild(a);
    link.appendChild(document.createTextNode("에서 다룬다."));
    card.appendChild(link);

    if (state.error) card.appendChild(node("p", "ms-perm-error", `읽지 못했습니다: ${state.error}`));
    const doc = state.doc;
    if (!doc) {
      if (!state.error) card.appendChild(node("p", "ms-perm-empty", "읽는 중…"));
      return card;
    }
    const list = node("div", "ms-perm-list");
    for (const r of doc.rows || []) list.appendChild(row(r));
    card.appendChild(list);
    if ((doc.problems || []).length) {
      const box = node("div", "ms-perm-problems");
      box.appendChild(node("p", "ms-perm-error",
        "설정 파일에 잘못 적힌 줄이 있다. 그 동작은 deny로 읽힌다. 여기서 값을 저장하면 그 줄이 고쳐진다."));
      for (const p of doc.problems) box.appendChild(node("code", "ms-perm-problem", p));
      card.appendChild(box);
    }
    if (state.notice) card.appendChild(node("p", "ms-perm-ok", state.notice));
    if (state.noticeError) card.appendChild(node("p", "ms-perm-error", state.noticeError));
    if (doc.config) card.appendChild(node("p", "ms-perm-path", `설정 파일: ${doc.config}`));
    return card;
  }

  return { panel, refresh, save, state };
})();
