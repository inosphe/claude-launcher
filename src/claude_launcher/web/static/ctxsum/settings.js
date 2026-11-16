/* The settings line of the context page (claunch-5cijd.8): the summary
   switch, the LLM preset the summary calls use, the scope with the number of
   sessions it covers, the 24-hour budget with its use and cache hit ratio,
   the call time limit, and everything else under 「고급」.

   It fills #llm-select and nothing else; the page module (app.js) leaves
   that element empty and first. It reads GET /api/ctxsum and writes with PUT
   /api/ctxsum, sending only the fields the person changed. The daemon checks
   every field before writing any and answers a refusal with a Korean
   sentence, which is shown as it is (docs/context-summary.md, 「HTTP」).
   The write goes through store.update, so a /api/config/doc page opened
   before it is refused with 409 on its next save (base_hash). */
"use strict";

(function () {
  const root = document.getElementById("llm-select");
  if (!root) return;
  const API = "../../api/ctxsum";
  const DASH = new URL("../../", location.href);
  const POLL_MS = 15000;
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (n) => (n == null ? "—" : Number(n).toLocaleString("ko-KR"));

  const SCOPE_LABEL = { all: "모든 세션", listed: "지정한 세션", user_origin: "사용자가 연 세션" };
  const OPENERS_LABEL = { person: "사람이 연 교환", user: "사용자가 연 교환", all: "모든 교환" };
  const BACKFILL_LABEL = { none: "지금 이후만", tail: "최근 300레코드" };
  const LENGTH_LABEL = { short: "짧게", default: "기본", long: "길게" };
  /* the cache state of a backend (settings.llm_cache, llm_presets[].cache),
     docs/context-summary.md 「요청 구성과 프롬프트 캐시」 */
  const CACHE_LABEL = { measured: "자동 캐시 실측", unknown: "미확인", no_marker: "캐시 표시 미전송" };
  const CACHE_TITLE = {
    measured: "이 provider는 같은 접두부를 자동으로 캐시하며 적중을 실측했습니다",
    unknown: "이 provider의 캐시 동작은 확인하지 않았습니다",
    no_marker: "Anthropic 계열은 cache_control 표시가 있어야 캐시하는데, 요약 호출은 그 표시를 보내지 않으므로 캐시가 적용되지 않습니다",
  };
  const BOUNDARY_LABEL = { before: "앞에서 닫기", after: "뒤에서 닫기" };

  const st = { data: null, error: "", note: "", dirty: new Set(), busy: false, open: false, adv: false };

  async function relogin() {
    try {
      const token = localStorage.getItem(`claunch_token:${DASH.pathname}`);
      if (!token) return false;
      const r = await fetch(new URL("api/auth/session", DASH).href, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }) });
      return r.ok;
    } catch { return false; }
  }
  async function call(method, body) {
    const opts = { method, credentials: "same-origin", headers: {} };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    let r = await fetch(API, opts);
    if (r.status === 401 && await relogin()) r = await fetch(API, opts);
    let doc = null;
    try { doc = await r.json(); } catch { doc = null; }
    if (!r.ok) throw new Error((doc && doc.error) || `요청이 실패했습니다 (HTTP ${r.status})`);
    return doc;
  }

  function style() {
    if (document.getElementById("ctxsum-settings-style")) return;
    const el = document.createElement("style");
    el.id = "ctxsum-settings-style";
    el.textContent = `
#llm-select { padding: 8px 12px; border-bottom: 1px solid var(--line, #8884); font-size: 13px; }
#llm-select .cs-line { display: flex; flex-wrap: nowrap; gap: 0 12px; align-items: center; white-space: nowrap; overflow: hidden; }
#llm-select .cs-line > * { flex: 0 0 auto; }
#llm-select .cs-line > [data-k=budget], #llm-select .cs-line > .cs-err { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
#llm-select .cs-line > .cs-more { margin-left: auto; }
#llm-select .cs-line select { max-width: 22em; }
#llm-select .cs-detail { margin-top: 6px; }
#llm-select .cs-row { display: flex; flex-wrap: wrap; gap: 6px 16px; align-items: center; margin-top: 6px; }
#llm-select label { display: inline-flex; gap: 6px; align-items: center; }
#llm-select input[type=number] { width: 9em; }
#llm-select .cs-muted { opacity: .7; }
#llm-select .cs-warn { color: var(--warn, #b45309); }
#llm-select .cs-err { color: var(--bad, #b91c1c); }
#llm-select .cs-ok { color: var(--good, #15803d); }
#llm-select details { margin-top: 6px; }
#llm-select details .cs-row { margin: 6px 0 0 12px; }
#llm-select textarea { width: min(36em, 100%); height: 3.2em; }
#llm-select .cs-meter { display: inline-block; width: 5em; height: 6px; background: #8883; border-radius: 3px; vertical-align: middle; }
#llm-select .cs-meter > i { display: block; height: 100%; border-radius: 3px; background: var(--accent, #2563eb); }
#llm-select select, #llm-select input[type=text] { max-width: 100%; min-width: 0; }
@media (max-width: 640px) {
  #llm-select .cs-line { flex-wrap: wrap; white-space: normal; gap: 4px 10px; }
  #llm-select .cs-line > [data-k=budget], #llm-select .cs-line > [data-k=targets], #llm-select .cs-line > .cs-muted:not([data-k=cache]) { display: none; }
  #llm-select .cs-row { flex-direction: column; align-items: stretch; }
  #llm-select label { display: flex; flex-wrap: wrap; width: 100%; }
  #llm-select label > select, #llm-select label > input[type=text] { flex: 1 1 12em; }
}`;
    document.head.appendChild(el);
  }

  function select(field, labels, value) {
    return `<select data-f="${field}">${Object.entries(labels).map(([v, t]) =>
      `<option value="${esc(v)}"${v === value ? " selected" : ""}>${esc(t)}</option>`).join("")}</select>`;
  }
  function number(field, value, attrs) {
    return `<input type="number" data-f="${field}" value="${esc(value)}" ${attrs || ""}>`;
  }

  function targetsText(t) {
    if (!t) return "";
    let s = `대상 ${num(t.sessions)}/${num(t.live)}개`;
    if (t.pending) s += `, 판정 전 ${num(t.pending)}개`;
    return s;
  }
  function budgetText(b) {
    if (!b) return "";
    const used = b.used_tokens || 0;
    const limit = b.limit_tokens || 0;
    const pct = limit ? Math.min(100, Math.round((used / limit) * 100)) : 0;
    const cache = b.cache || {};
    const ratio = cache.hit_ratio == null ? "모름" : `${Math.round(cache.hit_ratio * 1000) / 10}%`;
    const state = b.exceeded ? ` <span class="cs-warn">요약 보류 중</span>`
      : b.jev_exceeded ? ` <span class="cs-warn">Jev 판정 중지</span>` : "";
    return `24시간 ${num(used)}${limit ? ` / ${num(limit)} 토큰 <span class="cs-meter"><i style="width:${pct}%"></i></span> ${pct}%` : " 토큰(상한 없음)"}`
      + ` · 캐시 적중 ${ratio}${state}`;
  }

  function presetSelect(s) {
    const rows = s.llm_presets || [];
    const opts = [`<option value=""${!s.llm_preset ? " selected" : ""}>briefing 설정 따름</option>`]
      .concat(rows.map((p) => `<option value="${esc(p.id)}"${p.id === s.llm_preset ? " selected" : ""}>${esc(p.id)} · ${esc(p.model || "모델 없음")} · ${esc(CACHE_LABEL[p.cache] || "미확인")}${p.usable ? "" : " (사용 불가)"}</option>`));
    if (s.llm_preset && !rows.some((p) => p.id === s.llm_preset)) {
      opts.push(`<option value="${esc(s.llm_preset)}" selected>${esc(s.llm_preset)} (삭제됨)</option>`);
    }
    return `<select data-f="llm_preset">${opts.join("")}</select>`;
  }

  function render() {
    const d = st.data;
    if (!d) { root.innerHTML = st.error ? `<div class="cs-err">${esc(st.error)}</div>` : ""; return; }
    const s = d.settings || {};
    const using = s.llm_configured
      ? `<span class="${s.llm_cache === "no_marker" ? "cs-warn" : "cs-muted"}" data-k="cache" title="${esc(`사용 중: ${s.llm_resolved_preset || "LLM 카드 직접 입력"} · ${s.llm_model}. ${CACHE_TITLE[s.llm_cache] || ""}`)}">캐시: ${esc(CACHE_LABEL[s.llm_cache] || "미확인")}</span>`
      : `<span class="cs-warn">요약에 쓸 LLM이 설정되어 있지 않습니다</span>`;
    const missing = s.llm_preset_missing
      ? `<span class="cs-warn">preset '${esc(s.llm_preset)}'이 없어 briefing 설정을 씁니다</span>` : "";
    /* One line by default (claunch-5cijd.8 COORDINATION: the tree's first row
       stays in view at 1400x900 under the page's own areas); the rest opens
       below it with 「설정」. */
    root.innerHTML = `
<div class="cs-line">
  <label title="켜면 턴이 끝날 때마다 세션 대화를 구간으로 나누고 요약합니다. 바꾸면 바로 저장합니다"><input type="checkbox" data-f="enabled" data-now="1"${s.enabled ? " checked" : ""}> 요약 생성</label>
  <label title="요약 호출이 쓰는 LLM. 바꾸면 바로 저장하고 다음 호출부터 적용합니다">요약 LLM ${presetSelect(s)}</label>
  ${using} ${missing}
  <span class="cs-muted" data-k="targets" title="실행 중인 세션 가운데 지금 범위에 드는 세션 수">${esc(targetsText(d.targets))}</span>
  <span class="cs-muted" data-k="budget">${budgetText(d.budget)}</span>
  <span class="cs-ok" data-k="note">${esc(st.note)}</span>
  ${st.error ? `<span class="cs-err" role="alert" title="${esc(st.error)}">${esc(st.error)}</span>` : ""}
  <button class="cs-more" data-k="more" aria-expanded="${st.open}">${st.open ? "설정 접기" : "설정"}</button>
</div>
<div class="cs-detail"${st.open ? "" : " hidden"}>
  <div class="cs-row">
    <label>범위 ${select("scope", SCOPE_LABEL, s.scope)}</label>
    <label title="0이면 상한이 없습니다">24시간 예산(토큰) ${number("budget_tokens", s.budget_tokens, 'min="0" step="100000"')}</label>
    <label>요약 호출 제한 시간(초) ${number("llm_timeout", s.llm_timeout, 'min="10" max="1800" step="10"')}</label>
  </div>
  ${s.scope === "listed" ? `<div class="cs-row"><label>대상 세션 목록 <textarea data-f="scope_sessions" placeholder="세션 이름, 줄마다 하나">${esc((s.scope_sessions || []).join("\n"))}</textarea></label></div>` : ""}
  <details${st.adv ? " open" : ""}>
    <summary>고급</summary>
    <div class="cs-row">
      <span>첫 읽기 범위</span>
      ${Object.entries(BACKFILL_LABEL).map(([v, t]) => `<label><input type="radio" name="ctxsum-backfill" data-f="backfill" value="${v}"${s.backfill === v ? " checked" : ""}> ${t}</label>`).join("")}
      <span class="cs-muted">처음 읽는 세션에만 적용됩니다</span>
    </div>
    <div class="cs-row">
      <label>Jev 판정 대상 ${select("jev_openers", OPENERS_LABEL, s.jev_openers)}</label>
      <label>Jev 예산 비율 ${number("budget_jev_share", s.budget_jev_share, 'min="0" max="1" step="0.05"')}</label>
      <label>Jev 모델 <input type="text" data-f="jev_model" value="${esc(s.jev_model_pin)}" placeholder="${esc(s.jev_model)}"></label>
    </div>
    <div class="cs-row">
      <label>요약 길이 ${select("summary_length", LENGTH_LABEL, s.summary_length)}</label>
      <label>Jev 경계 ${select("jev_boundary", BOUNDARY_LABEL, s.jev_boundary)}</label>
      <label>Jev 최소 확신도 ${number("jev_min_confidence", s.jev_min_confidence, 'min="0" max="1" step="0.05"')}</label>
    </div>
    <div class="cs-row">
      <label>구간 최대 교환 수 ${number("segment_max_exchanges", s.segment_max_exchanges, 'min="1" max="200"')}</label>
      <label>구간 최대 글자 수 ${number("segment_max_chars", s.segment_max_chars, 'min="1000" max="200000" step="1000"')}</label>
      <label>구간 유휴 기준(초) ${number("segment_idle", s.segment_idle, 'min="30" step="30"')}</label>
      <label>구간 최대 시간(초) ${number("segment_max_age", s.segment_max_age, 'min="60" step="60"')}</label>
    </div>
  </details>
  <div class="cs-row">
    <button data-k="save"${st.dirty.size && !st.busy ? "" : " disabled"}>저장</button>
    <button data-k="reset"${st.dirty.size && !st.busy ? "" : " disabled"}>되돌리기</button>
  </div>
</div>`;
  }

  function valueOf(el) {
    const f = el.dataset.f;
    if (f === "enabled") return el.checked;
    if (f === "scope_sessions") return el.value.split(/[\s,]+/).filter(Boolean);
    if (el.type === "number") return el.value === "" ? null : Number(el.value);
    return el.value;
  }
  function changes() {
    const body = {};
    for (const f of st.dirty) {
      const el = f === "backfill" ? root.querySelector('[data-f="backfill"]:checked') : root.querySelector(`[data-f="${f}"]`);
      if (el) body[f] = valueOf(el);
    }
    return body;
  }

  async function load() {
    if (st.dirty.size || st.busy) return;           // keep what the person is typing
    try {
      st.data = await call("GET");
      st.error = "";
    } catch (e) { st.error = e.message; }
    render();
  }
  async function save() {
    const body = changes();
    if (!Object.keys(body).length) return;
    st.busy = true; st.note = ""; render();
    try {
      const doc = await call("PUT", body);
      st.dirty.clear(); st.error = ""; st.note = "저장했습니다. 다음 호출부터 적용됩니다";
      // the page module draws its own notice from the switch: read it again
      if ("enabled" in body && window.ctxsumPage && typeof window.ctxsumPage.load === "function") {
        try { window.ctxsumPage.load(true); } catch { /* the page reads it on its next poll */ }
      }
      st.data = { ...st.data, settings: doc.settings };
    } catch (e) { st.error = e.message; }
    st.busy = false;
    render();
    if (!st.error) { await load(); }
  }

  root.addEventListener("change", (ev) => {
    const el = ev.target.closest("[data-f]");
    if (!el) return;
    st.dirty.add(el.dataset.f); st.note = "";
    if (el.dataset.now || el.dataset.f === "llm_preset") { save(); return; }
    if (el.dataset.f === "scope" && st.data) {   // show the list field for "listed" right away
      const body = changes();
      st.data = { ...st.data, settings: { ...st.data.settings, ...body } };
      render();
    } else {
      root.querySelectorAll("[data-k=save],[data-k=reset]").forEach((b) => { b.disabled = false; });
    }
  });
  root.addEventListener("toggle", (ev) => { if (ev.target.tagName === "DETAILS") st.adv = ev.target.open; }, true);
  root.addEventListener("click", (ev) => {
    const k = ev.target.closest("[data-k]");
    if (!k) return;
    if (k.dataset.k === "more") { st.open = !st.open; render(); return; }
    if (k.dataset.k === "save") save();
    if (k.dataset.k === "reset") { st.dirty.clear(); st.error = ""; st.note = ""; load(); }
  });

  style();
  load();
  setInterval(load, POLL_MS);
  window.ctxsumSettings = { st, load };
})();
