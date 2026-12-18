/* The Fleet page (#/fleet): start a whole agent tree from a preset, and
   write the presets, and see what a launched fleet is doing. Three tabs.

   Launch: pick a preset, the project (which fills its default workspace and
   mesh), the mesh, the root's opening task and the counts; each level -- and
   each member, if wanted -- gets a profile. The tree on the right is the
   daemon's expansion (POST /api/fleet/expand): the very work spec the
   import runs, so what is drawn is what starts. 「명세 import로 열기」 hands
   that spec to the 명세 import modal to edit by hand. Launch is
   POST /api/fleet/launch -- the spec's import, run as the person.

   Beside the tabs, two buttons open one modal with two panes
   (claunch-ej2vw): 「명세 import」 -- the work spec import (spec-page.js,
   POST /api/spec/*), which was the page #/spec; that address opens it now --
   and 「에픽 관리」: a workspace board's open milestone epics, their planner
   values changed (POST /api/fleet/epics/<spec>/planner, the same
   milestone.set_planner `claunch milestone planner --set` runs) and an epic
   closed after a confirmation (POST /api/fleet/epics/<spec>/close), or
   deleted with every issue of its spec (claunch-0h6d4): 「에픽 삭제」 asks
   POST /api/fleet/epics/<spec>/delete-preview, shows the counts, the
   issues outside the set that depend on it and the refusals, and runs
   POST .../delete only after the spec name is typed back.

   Presets: the list, and a structured editor of the selected preset -- its
   groups as a tree (kind, count, handle, workflow, relation, board issue,
   profile, tier, opening text), its count params and its meta -- with a
   live check (POST /api/fleet/check) that answers the members it would
   start, and the YAML the daemon saves. The YAML can be edited directly
   too; it is parsed by the daemon, never in the page.

   The format is docs/fleet.md; the model is claude_launcher/fleet.py. */
globalThis.FleetPage = (() => {
  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const button = (label, onclick, cls = "", disabled = false) => {
    const b = node("button", `wf-btn${cls ? " " + cls : ""}`, label);
    b.type = "button"; b.disabled = disabled; b.onclick = onclick;
    return b;
  };
  const field = (label, control, hint) => {
    const box = node("label", "fl-field");
    box.appendChild(node("span", "fl-label", label));
    box.appendChild(control);
    if (hint) box.appendChild(node("span", "fl-hint", hint));
    return box;
  };
  const select = (aria, options, value, onchange) => {
    const s = node("select");
    s.setAttribute("aria-label", aria);
    for (const opt of options) {
      const [v, label] = Array.isArray(opt) ? opt : [opt, opt];
      const o = node("option", null, label); o.value = v;
      s.appendChild(o);
    }
    s.value = value == null ? "" : value;
    s.onchange = () => onchange(s.value);
    return s;
  };
  const input = (aria, value, oninput, placeholder = "", type = "text") => {
    const i = node("input");
    i.type = type;
    i.setAttribute("aria-label", aria);
    i.value = value == null ? "" : String(value);
    if (placeholder) i.placeholder = placeholder;
    i.oninput = () => oninput(i.value);
    return i;
  };
  const clone = v => JSON.parse(JSON.stringify(v));
  /* A <details> whose open state survives the redraws (every input
     redraws the page). */
  const opened = new Set();
  const fold = (key, summary) => {
    const d = node("details", "fl-adv");
    d.open = opened.has(key);
    d.ontoggle = () => { if (d.open) opened.add(key); else opened.delete(key); };
    d.appendChild(node("summary", null, summary));
    return d;
  };

  async function call(path, method = "GET", body) {
    const opts = { method };
    if (body !== undefined) {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const response = await api(path, opts);
    let out = {};
    try { out = await response.json(); } catch { out = {}; }
    return { ok: response.ok, status: response.status, body: out };
  }

  const KIND_LABEL = { coordinator: "coordinator", "sub-lead": "sub-lead", worker: "worker", reviewer: "reviewer" };
  const ISSUE_LABEL = { lane: "lane 이슈", pending: "시작 이슈 대기", none: "이슈 없음" };
  /* The import's result words (workspec_import.CREATED ...), as the started
     panel reads them back. */
  const RESULT_LABEL = { created: "생성", exists: "기존", done: "완료", adopted: "채택", skipped: "건너뜀", held: "보류" };
  const RELATIONS = [["", "relation 없음"], ["independent", "independent → 리더 큐"], ["stacked", "stacked → 부모 스택"]];

  // ----------------------------------------------------------------- state
  let meta = null;             // /api/fleet/presets
  let catalog = { profiles: [], projects: [], workspaces: [], meshes: [], packs: [] };
  let tab = "launch";
  let loadError = "";
  let sequence = 0, timer = null;
  const DELAY = 450;

  // Launch tab.
  const L = {
    preset: "", project: "", workspace: "", mesh: "", task: "", params: {},
    profiles: {}, defaultProfile: "", name: "", prefix: "",
    shape: null, expanded: null, error: "", notice: "", log: null, busy: false,
    launching: false, showYaml: false, perMember: false,
    // The preset's declared inputs (claunch-85vet): their values, the
    // candidates read off the workspace's board (keyed by preset+workspace),
    // the values a candidate pick filled, and the preflight answer.
    inputs: {}, choices: null, choicesFor: "", auto: {}, preflight: null,
    // What the last launch did, as the panel beside the tree says it back:
    // null until a launch has run, back to null once an input moves.
    started: null,
  };
  // Presets tab.
  const E = {
    name: "", doc: null, original: "", selected: "", errors: [], shape: null, yaml: "",
    yamlMode: false, yamlText: "", dirty: false, error: "", notice: "", busy: false,
  };

  function view() { return document.getElementById("fleet-view"); }
  function presetRow(name) { return (meta?.presets || []).find(p => p.name === name) || null; }

  // ------------------------------------------------------------- loading
  /* `quiet`: the catalog only, for a proposal's modal over another page --
     the tab's own preset pick and redraw wait for the tab. */
  async function load({ quiet = false } = {}) {
    loadError = "";
    try {
      const [presets, profiles, projects, workspaces, meshes, packs] = await Promise.all([
        call("/api/fleet/presets"), call("/api/profiles"), call("/api/projects"),
        call("/api/workspaces"), call("/api/mesh?view=rail"), call("/api/prompt-packs"),
      ]);
      if (!presets.ok) throw new Error(presets.body.error || `HTTP ${presets.status}`);
      meta = presets.body;
      catalog = {
        profiles: profiles.body.profiles || [],
        projects: (projects.body.projects || []).filter(p => !p.is_default || p.default_workspace),
        workspaces: (workspaces.body.workspaces || []).map(w => w.name),
        meshes: (meshes.body.meshes || []).map(m => m.name),
        packs: offerablePacks(packs.ok ? packs.body : {}),
      };
      if (quiet) return;
      if (!presetRow(L.preset)) tabForm.pickPreset(presetRow(meta.default) ? meta.default : (meta.presets[0] || {}).name || "");
      if (!E.doc && meta.presets.length) editPreset(L.preset || meta.presets[0].name);
    } catch (exc) {
      loadError = String(exc.message || exc);
    }
    render();
  }

  /* The packs a preset node may name (claunch-po8mi): the shipped catalog
     less the on-demand ones -- fleet.offerable_packs, which the check
     enforces. */
  function offerablePacks(doc) {
    const later = new Set(doc.on_demand_packs || []);
    return (doc.catalog || []).filter(p => p && p.id && !later.has(p.id))
      .map(p => ({ id: p.id, title: p.title || "" }));
  }

  /* One checkbox per offerable pack; a pack the node names that is not on
     offer stays listed (checked) so it can be cleared -- the check names it
     as unknown. */
  function packPicker(n, set) {
    const box = node("div", "fl-packs");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "prompt pack 선택");
    const chosen = Array.isArray(n.prompt_packs) ? n.prompt_packs.slice() : [];
    const offered = catalog.packs.map(p => p.id);
    const rows = [...catalog.packs, ...chosen.filter(id => !offered.includes(id)).map(id => ({ id, title: "", unknown: true }))];
    if (!rows.length) box.appendChild(node("span", "fl-hint", "팩 목록을 읽지 못했다"));
    for (const p of rows) {
      const label = node("label", `fl-pack${p.unknown ? " fl-pack-unknown" : ""}`);
      const c = node("input");
      c.type = "checkbox";
      c.checked = chosen.includes(p.id);
      c.setAttribute("aria-label", `팩 ${p.id}`);
      c.onchange = () => {
        const now = new Set(Array.isArray(n.prompt_packs) ? n.prompt_packs : []);
        if (c.checked) now.add(p.id); else now.delete(p.id);
        const order = [...offered, ...chosen.filter(id => !offered.includes(id))];
        const list = order.filter(id => now.has(id));
        set("prompt_packs", list.length ? list : "");
      };
      label.appendChild(c);
      label.appendChild(node("span", null, p.id));
      if (p.title) label.title = p.title;
      box.appendChild(label);
    }
    return box;
  }

  // ----------------------------------------------------------- the tree
  /* Rows (handle, parent, ...) -> nested {row, kids}. */
  function nest(rows) {
    const by = new Map(), roots = [];
    for (const r of rows) by.set(r.handle, { row: r, kids: [] });
    for (const r of rows) {
      const parent = r.parent && by.get(rows.find(x => (x.id || x.handle) === r.parent)?.handle || r.parent);
      if (parent) parent.kids.push(by.get(r.handle)); else roots.push(by.get(r.handle));
    }
    return roots;
  }

  function chip(text, cls) { return node("span", `fl-chip ${cls || ""}`, text); }

  function card(r, editable, F) {
    const c = node("div", `fl-card fl-kind-${r.kind}`);
    const head = node("div", "fl-card-head");
    head.appendChild(node("span", "fl-dot"));
    head.appendChild(node("strong", "fl-handle", r.handle));
    head.appendChild(node("span", "fl-kind", KIND_LABEL[r.kind] || r.kind));
    c.appendChild(head);
    const chips = node("div", "fl-chips");
    chips.appendChild(chip(r.workflow || "워크플로 없음", "fl-wf"));
    if (r.relation) chips.appendChild(chip(r.relation, `fl-rel-${r.relation}`));
    chips.appendChild(chip(ISSUE_LABEL[r.issue] || r.issue, `fl-issue-${r.issue}`));
    if ((r.prompt_packs || []).length) chips.appendChild(chip(`팩 ${r.prompt_packs.join(", ")}`, "fl-packs-chip"));
    c.appendChild(chips);
    if (editable) {
      const opts = [["", r.depth ? "레벨 값·상속" : "레벨 값·기본"], ...catalog.profiles.map(p => [p, p])];
      const pick = select(`${r.handle} 프로필`, opts, F.L.profiles[r.id || r.handle] || "", v => {
        F.L.profiles[r.id || r.handle] = v; F.changed();
      });
      pick.className = "fl-card-profile";
      const line = node("div", "fl-card-foot");
      line.appendChild(node("span", "fl-muted", r.profile ? `→ ${r.profile}${r.model ? " · " + r.model : ""}` : "부모 프로필 상속"));
      if (F.L.perMember) line.appendChild(pick);
      c.appendChild(line);
    } else if (r.profile !== undefined && r.profile) {
      c.appendChild(node("div", "fl-muted", `→ ${r.profile}`));
    }
    return c;
  }

  function treeOf(items, editable, F) {
    const box = node("div", "fl-kids");
    for (const it of items) box.appendChild(branch(it, editable, F));
    return box;
  }

  function branch(it, editable, F) {
    const b = node("div", "fl-node");
    b.appendChild(card(it.row, editable, F));
    if (it.kids.length) b.appendChild(treeOf(it.kids, editable, F));
    return b;
  }

  function tree(rows, editable, F) {
    const box = node("div", "fl-tree");
    for (const it of nest(rows)) box.appendChild(branch(it, editable, F));
    return box;
  }

  function counts(rows) {
    const by = {};
    for (const r of rows) by[r.kind] = (by[r.kind] || 0) + 1;
    return Object.entries(by).map(([k, n]) => `${KIND_LABEL[k] || k} ${n}`).join(" · ");
  }

  // ------------------------------------------------------------- launch
  /* The launch form, over one state object: the #/fleet tab runs it on L,
     and a proposal's modal (openProposal) on a state of its own filled from
     the proposal's values (claunch-9t953, decision d4). `redraw` draws
     whichever surface holds it. `opts.proposal` is the proposal record: the
     preset is fixed to it, the launch names it, and Decline is offered. */
  function launchForm(L, redraw, opts = {}) {
  let sequence = 0, timer = null;
  const proposal = opts.proposal || null;

  /* The preset's own inputs (launch_inputs rows that name one), the
     required ones still empty, and its declared preflight checks. */
  const declared = () => (presetRow(L.preset)?.inputs || []).filter(r => r.input);
  const missing = () => declared().filter(r => r.required && !String(L.inputs[r.input] || "").trim());
  const checksOf = () => presetRow(L.preset)?.preflight || [];
  /* Expand once there is something to expand: a task, or every required
     declared input of a preset that declares some. */
  const ready = () => !!L.task.trim() || (declared().length > 0 && !missing().length);
  const preflightRed = () => checksOf().length > 0 && !(L.preflight && L.preflight.ok);

  function inputValues() {
    const out = {};
    for (const r of declared()) {
      const v = String(L.inputs[r.input] ?? "");
      if (v.trim()) out[r.input] = v;
    }
    return out;
  }

  function launchBody() {
    const profiles = {};
    for (const [k, v] of Object.entries(L.profiles)) if (v) profiles[k] = v;
    const inputs = inputValues();
    return {
      preset: L.preset,
      launch: {
        task: L.task, project: L.project, workspace: L.workspace, mesh: L.mesh.trim(),
        params: L.params, profiles, default_profile: L.defaultProfile,
        ...(Object.keys(inputs).length ? { inputs } : {}),
        ...(L.name.trim() ? { name: L.name.trim() } : {}),
        ...(L.prefix.trim() ? { prefix: L.prefix.trim() } : {}),
      },
    };
  }

  function pickPreset(name) {
    L.preset = name; L.params = {}; L.profiles = {}; L.expanded = null; L.log = null;
    L.inputs = {}; L.auto = {}; L.choices = null; L.choicesFor = ""; L.preflight = null;
    const row = presetRow(name);
    for (const [k, p] of Object.entries(row?.params || {})) L.params[k] = p.default;
    for (const r of (row?.inputs || []).filter(r => r.input))
      if (typeof r.default === "string") L.inputs[r.input] = r.default;
    L.shape = row?.shape || null;
    changed();
  }

  function pickProject(name) {
    L.project = name;
    const p = catalog.projects.find(x => x.name === name);
    if (p) {
      if (p.default_workspace) L.workspace = p.default_workspace;
      if (p.default_mesh) L.mesh = p.default_mesh;
    }
    changed();
  }

  /* Any launch input moved: the old expansion no longer describes it, and
     the started panel would be describing a fleet these inputs no longer
     name. */
  function changed() {
    sequence++;
    L.expanded = null; L.error = ""; L.notice = ""; L.started = null; L.log = null;
    L.preflight = null;
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
    if (typeof setTimeout === "function") timer = setTimeout(() => { timer = null; refresh(); }, DELAY);
    redraw();
  }

  /* A declared input moved. Picking a candidate also fills the inputs its
     planner names (``defaults``) -- the empty ones, and the ones an earlier
     pick filled; a value the person typed stays. */
  function setInput(name, value) {
    L.inputs[name] = value;
    delete L.auto[name];
    const pick = (L.choices?.[name]?.choices || []).find(c => c.value === value);
    for (const [k, v] of Object.entries(pick?.defaults || {})) {
      if (k === name) continue;
      const now = String(L.inputs[k] ?? "");
      if (!now.trim() || L.auto[k] === now) { L.inputs[k] = v; L.auto[k] = v; }
    }
    changed();
  }

  /* The candidates of the preset's choice inputs on this workspace's board
     (POST /api/fleet/inputs), once per preset and workspace. */
  async function loadChoices(seq) {
    if (!declared().some(r => r.candidates)) { L.choices = null; return true; }
    const key = `${L.preset}\u0000${L.workspace}`;
    if (L.choicesFor === key) return true;
    const { ok, body } = await call("/api/fleet/inputs", "POST", { preset: L.preset, workspace: L.workspace });
    if (seq !== sequence) return false;
    const got = {};
    for (const r of (ok ? body.inputs : []) || [])
      if (r.candidates) got[r.input] = { choices: r.choices || [], error: r.error || "" };
    if (!ok) for (const r of declared()) if (r.candidates)
      got[r.input] = { choices: [], error: body.error || "후보를 읽지 못했다" };
    L.choices = got; L.choicesFor = key;
    return true;
  }

  /* The tree: the daemon's expansion once there is a task (or the
     preset's declared inputs), else the preset's shape for these counts.
     A preset that declares preflight checks has them measured
     (POST /api/fleet/preflight) for the expansion drawn. */
  async function refresh() {
    if (!L.preset) return;
    const seq = ++sequence;
    L.busy = true; redraw();
    try {
      if (!(await loadChoices(seq))) return;
      if (ready()) {
        const { ok, body } = await call("/api/fleet/expand", "POST", launchBody());
        if (seq !== sequence) return;
        if (ok) { L.expanded = body; L.shape = null; L.name = L.name || ""; L.error = ""; }
        else { L.expanded = null; L.error = body.error || "전개 실패"; }
      }
      if (L.expanded && checksOf().length) {
        const { ok, body } = await call("/api/fleet/preflight", "POST", launchBody());
        if (seq !== sequence) return;
        L.preflight = ok ? body : { checks: [], ok: false, error: body.error || "점검 실패" };
      }
      if (!L.expanded) {
        const { ok, body } = await call("/api/fleet/check", "POST", { preset: L.preset, params: L.params });
        if (seq !== sequence) return;
        L.shape = ok && !(body.errors || []).length ? body.shape : null;
        if (ok && (body.errors || []).length) L.error = body.errors.join("\n");
      }
    } catch (exc) {
      if (seq === sequence) L.error = String(exc.message || exc);
    } finally {
      if (seq === sequence) { L.busy = false; redraw(); }
    }
  }

  async function launch() {
    const x = L.expanded;
    if (!x || L.launching || missing().length || preflightRed()) return;
    const what = `${x.agents.length}개 세션 · 메시 ${x.mesh} (${x.mesh_mode === "attach" ? "기존 메시에 합류" : "새 메시"}) · 보드 ${x.board_dir}`;
    // A lazy group's delegation is part of what the person approves here
    // (claunch-rlta1): the daemon's sentence, word for word.
    const delegated = (x.delegations || []).map(d => `\n위임: ${d.sentence}`).join("");
    if (!confirm(`fleet을 띄운다: ${what}\n이슈를 만들고 세션을 시작한다.${delegated}`)) return;
    // Pin the clock-derived name and prefix to the ones previewed.
    const body = launchBody();
    if (proposal) body.proposal = proposal.id;
    body.launch.name = x.name;
    if (x.prefix) body.launch.prefix = x.prefix;
    L.launching = true; L.error = ""; L.notice = ""; L.started = null; redraw();
    try {
      const { ok, status, body: out } = await call("/api/fleet/launch", "POST", body);
      L.log = out.log || [];
      if (ok) {
        L.started = startedFrom(out, x, false);
        if (out.proposal && opts.onSettled) opts.onSettled(out.proposal);
      } else if (status === 409 && out.proposal && out.proposal.status !== "pending") {
        // Settled elsewhere (the card, the thread, another tab): nothing ran.
        L.error = out.error || `HTTP ${status}`;
        if (opts.onSettled) opts.onSettled(out.proposal);
      }
      else if (out.preflight_error) {
        // The daemon measured again and a check is red: nothing ran.
        L.error = out.error || `HTTP ${status}`;
        L.preflight = { checks: out.preflight || [], ok: false };
      }
      else {
        L.error = out.error || `HTTP ${status}`;
        // Only when something ran (or a rerun would continue it): a refusal
        // that wrote nothing is the error alone.
        if (out.resumable || L.log.length) L.started = startedFrom(out, x, true);
        if (out.resumable) {
          L.notice = "그 전에 실행된 action은 남아 있다. 원인을 고친 뒤 같은 버튼을 누르면 이어서 진행된다(같은 이름·접두사).";
          L.name = out.name || L.name; L.prefix = out.prefix || L.prefix;
        }
      }
    } catch (exc) {
      L.error = String(exc.message || exc);
    } finally {
      L.launching = false; redraw();
    }
  }

  /* The launch's answer, read back as what actually started: the log is
     the import's own account (one row per action), so the sessions and
     board issues below are the ones the daemon created or reused -- not a
     restatement of the preview. */
  function summarizeStart(log, agents) {
    const byId = new Map((agents || []).map(a => [a.id, a]));
    const issueId = new Map();
    for (const r of log) if (r.do === "issue" && r.what && r.detail) issueId.set(r.what, r.detail);
    const sessions = [];
    for (const r of log) {
      if (r.do !== "spawn") continue;
      const a = byId.get(r.what) || {};
      sessions.push({
        key: r.what, handle: a.handle || r.what, kind: a.kind || "",
        profile: a.profile || "", session: r.detail || "",
        created: r.result === "created",
        issue: issueId.get(a.issue_key || "") || "",
      });
    }
    const issueRows = log.filter(r => r.do === "issue" && r.detail && r.result !== "skipped");
    return {
      sessions,
      made: sessions.filter(s => s.created).length,
      reused: sessions.filter(s => !s.created).length,
      issues: issueRows.length,
      issues_created: issueRows.filter(r => r.result === "created").length,
      skipped: log.filter(r => r.result === "skipped").length,
    };
  }

  function startedFrom(out, x, partial) {
    const log = out.log || [];
    return {
      name: out.name || x?.name || "", prefix: out.prefix || x?.prefix || "",
      mesh: out.mesh || x?.mesh || "", attach: x?.mesh_mode === "attach",
      board: x?.board_dir || "", at: clock(), partial, log,
      ...summarizeStart(log, x?.agents || []),
    };
  }

  /* Local wall clock, for the panel's "시작" line. */
  function clock() {
    try { return new Date().toLocaleString("ko-KR", { hour12: false }); }
    catch { return ""; }
  }

  function resetStarted() {
    L.started = null; L.log = null; L.notice = ""; L.error = "";
    redraw();
  }

  function openInSpec() {
    const x = L.expanded;
    if (!x || !globalThis.SpecPage?.load) return;
    openSpec("import");
    globalThis.SpecPage.load(x.yaml, { workspace: L.workspace, profile: L.defaultProfile });
  }

  // ------------------------------------------------------ launch render
  function launchTab() {
    const grid = node("div", "fl-grid");
    const form = node("section", "fl-panel fl-form");
    const row = presetRow(L.preset);

    // Preset cards: the choice, with what each starts.
    form.appendChild(node("h3", "fl-step", "1 · 프리셋"));
    const cards = node("div", "fl-presets");
    for (const p of meta.presets.filter(p => !proposal || p.name === proposal.preset)) {
      const c = node("button", `wf-btn fl-preset${p.name === L.preset ? " fl-on" : ""}${p.errors.length ? " fl-bad" : ""}`);
      c.type = "button";
      c.setAttribute("aria-label", `프리셋 ${p.name}`);
      c.appendChild(node("strong", null, p.title || p.name));
      c.appendChild(node("span", "fl-muted", `${p.name} · ${p.source}${p.errors.length ? " · 오류" : ""}`));
      c.disabled = !!p.errors.length;
      c.onclick = () => pickPreset(p.name);
      cards.appendChild(c);
    }
    form.appendChild(cards);
    if (row?.description) form.appendChild(node("p", "fl-desc", row.description));

    form.appendChild(node("h3", "fl-step", "2 · 위치"));
    const where = node("div", "fl-row");
    where.appendChild(field("Project", select("project", [["", "선택…"], ...catalog.projects.map(p => [p.name, p.name])], L.project, pickProject)));
    where.appendChild(field("Workspace", select("workspace", [["", "선택…"], ...catalog.workspaces.map(w => [w, w])], L.workspace, v => { L.workspace = v; changed(); })));
    const meshInput = input("mesh", L.mesh, v => { L.mesh = v; changed(); }, "비우면 spec-<이름> 새 메시");
    const exists = L.mesh.trim() && catalog.meshes.includes(L.mesh.trim());
    where.appendChild(field("Mesh", meshInput, L.mesh.trim() ? (exists ? "기존 메시에 합류 — independent 리드는 그 메시의 리더 큐로 착지" : "새 메시를 만든다") : ""));
    form.appendChild(where);
    if (catalog.meshes.length) {
      const pills = node("div", "fl-pills");
      for (const m of catalog.meshes.slice(0, 12)) {
        const p = button(m, () => { L.mesh = m; changed(); }, `fl-pill${m === L.mesh ? " fl-on" : ""}`);
        pills.appendChild(p);
      }
      form.appendChild(pills);
    }

    const decl = declared();
    let step = 3;
    if (decl.length) {
      form.appendChild(node("h3", "fl-step", `${step++} · 입력`));
      form.appendChild(inputFields(decl));
    }
    form.appendChild(node("h3", "fl-step", `${step++} · 루트의 오프닝 태스크${decl.length ? " (선택)" : ""}`));
    const task = node("textarea", "fl-task");
    task.setAttribute("aria-label", "오프닝 태스크");
    task.rows = decl.length ? 3 : 6; task.value = L.task;
    task.placeholder = decl.length
      ? "비우면 프리셋 제목과 위 입력으로 오프닝 태스크를 만든다."
      : "코디네이터가 사용자와 조율할 목표. 첫 줄이 상위 epic의 제목이 된다.";
    task.oninput = () => { L.task = task.value; changed(); };
    form.appendChild(task);

    form.appendChild(node("h3", "fl-step", `${step++} · 규모와 프로필`));
    const params = Object.entries(row?.params || {});
    if (params.length) {
      const pr = node("div", "fl-row");
      for (const [k, p] of params) {
        const i = input(p.label || k, L.params[k], v => { L.params[k] = v === "" ? p.default : Number(v); changed(); }, "", "number");
        i.min = String(p.min ?? 0); i.max = String(p.max ?? meta.max_count);
        pr.appendChild(field(p.label || k, i, `${p.min ?? 0}–${p.max ?? meta.max_count}`));
      }
      form.appendChild(pr);
    }
    const levels = node("div", "fl-levels");
    levels.appendChild(field("기본 프로필(루트)", select("기본 프로필", [["", "선택…"], ...catalog.profiles.map(p => [p, p])], L.defaultProfile, v => { L.defaultProfile = v; changed(); })));
    for (const g of row?.groups || []) {
      const label = `${"  ".repeat(g.depth)}${g.label} (${g.kind}${g.depth ? ` ×${g.count}` : ""})`;
      const hint = g.tier ? `tier ${g.tier}` : g.profile ? `프리셋 기본 ${g.profile}` : g.depth ? "비우면 부모 상속" : "비우면 기본 프로필";
      levels.appendChild(field(label, select(`${g.id} 레벨 프로필`, [["", g.depth ? "상속" : "기본"], ...catalog.profiles.map(p => [p, p])], L.profiles[g.id] || "", v => { L.profiles[g.id] = v; changed(); }), hint));
    }
    form.appendChild(levels);
    const per = node("label", "fl-check");
    const box = node("input"); box.type = "checkbox"; box.checked = L.perMember;
    box.setAttribute("aria-label", "멤버별 프로필");
    box.onchange = () => { L.perMember = !!box.checked; redraw(); };
    per.appendChild(box); per.appendChild(node("span", null, "멤버별로 프로필을 따로 고른다(트리 카드)"));
    form.appendChild(per);

    const adv = fold("adv", "고급: 이름 · 핸들 접두사");
    const ar = node("div", "fl-row");
    ar.appendChild(field("spec 이름", input("spec 이름", L.name, v => { L.name = v; changed(); }, L.expanded?.name || "fleet-<프리셋>-<시각>")));
    ar.appendChild(field("핸들 접두사", input("핸들 접두사", L.prefix, v => { L.prefix = v; changed(); }, L.expanded?.prefix || "기존 메시면 f<시각>"),
      "기존 메시에서는 남의 핸들과 겹치지 않도록 접두사가 붙는다"));
    adv.appendChild(ar);
    form.appendChild(adv);
    grid.appendChild(form);

    // The tree and what the launch does.
    const side = node("section", "fl-panel fl-side");
    const x = L.expanded;
    const rows = x ? x.agents : (L.shape || []);
    const started = L.started;
    const headline = node("div", "fl-side-head");
    headline.appendChild(node("h3", null,
      started && !started.partial ? "시작한 fleet" : x ? "시작할 fleet" : "구성 미리보기"));
    headline.appendChild(node("span", "fl-muted", rows.length ? `${rows.length}개 세션 · ${counts(rows)}` : ""));
    side.appendChild(headline);
    if (started) side.appendChild(startedPanel(started));
    side.appendChild(legend());
    if (L.busy) side.appendChild(node("p", "fl-muted", "계산 중…"));
    if (rows.length) side.appendChild(tree(rows, !!x && !started, { L, changed }));
    if (!x && rows.length) side.appendChild(node("p", "fl-muted", declared().length
      ? (missing().length ? `필수 입력 ${missing().map(r => r.label).join(", ")}을(를) 채우면 daemon이 work spec으로 전개하고 사전 점검을 한다.` : "")
      : "오프닝 태스크를 적으면 daemon이 work spec으로 전개하고 각 멤버의 프로필·이슈를 채운다."));
    if (!x && L.preflight && !L.preflight.ok && L.preflight.checks?.length) side.appendChild(preflightPanel());
    if (x && !started) {
      const facts = node("div", "fl-facts");
      facts.appendChild(node("div", null, `spec ${x.name}`));
      facts.appendChild(node("div", null, `메시 ${x.mesh} (${x.mesh_mode === "attach" ? "합류" : "새로 만듦"})${x.prefix ? ` · 핸들 접두사 ${x.prefix}` : ""}`));
      facts.appendChild(node("div", x.board_error ? "wt-error" : null, x.board_error || `보드 ${x.board_dir}`));
      const tasks = (x.preview?.tasks || []);
      facts.appendChild(node("div", null, `보드 이슈 ${tasks.length}개: ${tasks.map(t => `${t.key}(${t.type})`).join(", ")}`));
      for (const d of (x.delegations || [])) facts.appendChild(node("div", "fl-delegation", `위임: ${d.sentence}`));
      side.appendChild(facts);
      if (checksOf().length) side.appendChild(preflightPanel());
      const plan = fold("plan", `plan — action ${x.lines.length}개`);
      const ol = node("ol", "fl-plan");
      for (const ln of x.lines) ol.appendChild(node("li", null, ln));
      plan.appendChild(ol);
      side.appendChild(plan);
    }
    if (x) {
      // The spec that ran (or would run) is the record either way.
      const yamlBox = fold("spec-yaml", "work spec YAML");
      yamlBox.appendChild(node("pre", "fl-yaml", x.yaml));
      side.appendChild(yamlBox);
    }
    if (L.error) side.appendChild(node("pre", "wt-error fl-err", L.error));
    if (L.notice) side.appendChild(node("p", "wt-notice", L.notice));
    const act = node("div", "fl-actions");
    if (!proposal) act.appendChild(button("명세 import로 열기", openInSpec, "", !x));
    const settled = proposal && proposal.status !== "pending";
    if (proposal && opts.actions) for (const b of opts.actions(L)) act.appendChild(b);
    if (settled) {
      // Launched, declined, withdrawn or replaced: the form only shows it.
    } else if (started && !started.partial && proposal) {
      // The proposal's fleet is up; the modal's own Close is the way out.
    } else if (started && !started.partial) {
      // The fleet is up: the primary action is no longer "start it".
      act.appendChild(button("새 fleet 시작", resetStarted, "fl-primary"));
    } else {
      act.appendChild(button(L.launching ? "시작 중…" : (started ? "이어서 실행" : "Fleet 시작"), launch, "fl-primary",
        !x || L.launching || !!x.board_error || missing().length > 0 || preflightRed()));
    }
    side.appendChild(act);
    grid.appendChild(side);
    return grid;
  }

  /* The preset's declared inputs: a choice is a select over the board's
     candidates (a value the board no longer lists stays selectable), a
     text a field; a required one still empty is marked. */
  function inputFields(decl) {
    const box = node("div", "fl-inputs");
    for (const r of decl) {
      const name = r.input;
      const value = String(L.inputs[name] ?? "");
      const empty = r.required && !value.trim();
      let control, hint = r.help || "";
      if (r.kind === "choice") {
        const got = L.choices?.[name];
        const list = (got?.choices || []).map(c => [c.value, c.label || c.value]);
        if (value && !list.some(([v]) => v === value)) list.push([value, `${value} (보드 후보에 없음)`]);
        const first = !L.workspace ? "workspace를 먼저 고른다" : !got ? "후보를 읽는 중…"
          : got.error ? "후보를 읽지 못했다" : list.length ? "선택…" : "후보 없음";
        control = select(r.label, [["", first], ...list], value, v => setInput(name, v));
        if (got?.error) hint = got.error;
        else if (got && !got.choices.length && L.workspace) hint = "이 workspace의 보드에 열린 마일스톤 epic이 없다";
      } else {
        control = input(r.label, value, v => setInput(name, v), r.help || "");
        if (L.auto[name] && L.auto[name] === value) hint = "선택한 후보의 계획 도구 연결에서 채움";
      }
      const f = field(`${r.label}${r.required ? " *" : ""}`, control, empty ? "필수 입력" : hint);
      if (empty || (r.kind === "choice" && L.choices?.[name]?.error)) f.classList.add("fl-missing");
      if (empty) control.setAttribute("aria-invalid", "true");
      box.appendChild(f);
      if (r.kind === "choice") {
        const pick = (L.choices?.[name]?.choices || []).find(c => c.value === value);
        if (pick?.summary?.length) box.appendChild(epicSummary(pick));
      }
    }
    return box;
  }

  /* The chosen epic's own work values, read-only (claunch-dwwyx): a Fleet
     launch points at the epic and sets only its running resources, so the
     candidate test, the planner connection and the branches are shown here
     and changed on the board (claunch milestone planner), not typed. */
  function epicSummary(pick) {
    const box = node("div", "fl-epic-summary");
    box.setAttribute("aria-label", "에픽에서 읽은 값");
    const head = node("div", "fl-epic-head");
    head.appendChild(node("strong", null, "에픽에서 읽은 값"));
    head.appendChild(node("span", "fl-muted", `${pick.issue || ""} · 바꾸려면 보드의 에픽을 고친다`));
    box.appendChild(head);
    const dl = node("dl", "fl-epic-list");
    for (const row of pick.summary) {
      const dt = node("dt", null, row.label);
      const dd = node("dd", row.value ? "fl-epic-value" : "fl-epic-value fl-epic-empty", row.value || "기록 없음");
      dd.dataset.key = row.key;
      dl.appendChild(dt); dl.appendChild(dd);
    }
    box.appendChild(dl);
    return box;
  }

  /* The preset's preflight, as the daemon measured it for this expansion. */
  function preflightPanel() {
    const pf = L.preflight;
    const box = node("div", `fl-preflight${pf && !pf.ok ? " fl-pf-red" : ""}`);
    box.setAttribute("aria-label", "사전 점검");
    const head = node("div", "fl-pf-head");
    head.appendChild(node("strong", null, "사전 점검"));
    // A failed warning row (claunch-2qae0) is shown and does not stop the launch.
    const warnOf = c => !c.ok && c.severity === "warning";
    const bad = pf ? (pf.checks || []).filter(c => !c.ok && !warnOf(c)).length : 0;
    const warned = pf ? (pf.checks || []).filter(warnOf).length : 0;
    head.appendChild(node("span", "fl-muted", !pf ? "점검 중…"
      : !pf.ok ? `${bad ? bad + "건 " : ""}실패 — 고치기 전에는 시작할 수 없다`
      : warned ? `경고 ${warned}건 — 시작할 수 있다` : "모두 통과"));
    box.appendChild(head);
    if (pf?.error) box.appendChild(node("div", "wt-error", pf.error));
    const ul = node("ul", "fl-pf-list");
    for (const c of pf ? pf.checks || [] : checksOf()) {
      const li = node("li", `fl-pf-row ${!pf ? "" : c.ok ? "fl-pf-ok" : warnOf(c) ? "fl-pf-warn" : "fl-pf-bad"}`);
      li.setAttribute("aria-label", `점검 ${c.label}`);
      li.dataset.ok = !pf ? "" : String(!!c.ok);
      if (pf && warnOf(c)) li.dataset.severity = "warning";
      li.appendChild(node("span", "fl-pf-mark", !pf ? "…" : c.ok ? "✓" : warnOf(c) ? "!" : "✗"));
      li.appendChild(node("span", "fl-pf-label", c.label));
      if (c.detail) li.appendChild(node("span", "fl-pf-detail", c.detail));
      ul.appendChild(li);
    }
    box.appendChild(ul);
    return box;
  }

  function stop() {
    sequence++;
    statusStop();
    L.busy = false;
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
  }

  return { view: launchTab, pickPreset, pickProject, changed, refresh, launch, stop, body: launchBody };
  }

  const tabForm = launchForm(L, () => render());

  /* What the launch started, said in full: the sessions it created (with
     the name each one is known by and a way into it), the board issues
     those sessions were pointed at, the mesh and the board. `partial` is a
     launch that stopped mid-way -- the rows are what ran before the stop. */
  function startedPanel(s) {
    const box = node("div", `fl-started${s.partial ? " fl-partial" : ""}`);
    const head = node("div", "fl-started-head");
    head.appendChild(node("span", "fl-started-mark", s.partial ? "!" : "✓"));
    head.appendChild(node("strong", null, s.partial ? "fleet 시작 중단" : "fleet 시작됨"));
    if (s.at) head.appendChild(node("span", "fl-muted", s.at));
    box.appendChild(head);
    const facts = node("div", "fl-facts");
    facts.appendChild(node("div", null, `spec ${s.name || "(이름 없음)"}`));
    facts.appendChild(node("div", "fl-started-count",
      s.sessions.length
        ? `세션 ${s.sessions.length}개 — 새로 만듦 ${s.made}${s.reused ? ` · 기존 재사용 ${s.reused}` : ""}`
        : "세션 없음 — 아직 하나도 시작되지 않았다"));
    facts.appendChild(node("div", "fl-started-count",
      s.issues
        ? `보드 이슈 ${s.issues}개 — 새로 만듦 ${s.issues_created}${s.issues - s.issues_created ? ` · 기존 ${s.issues - s.issues_created}` : ""}`
        : "보드 이슈 없음"));
    facts.appendChild(node("div", null,
      `메시 ${s.mesh || "(이름 없음)"} (${s.attach ? "기존 메시에 합류" : "새로 만듦"})${s.prefix ? ` · 핸들 접두사 ${s.prefix}` : ""}`));
    if (s.board) facts.appendChild(node("div", null, `보드 ${s.board}`));
    if (s.skipped) facts.appendChild(node("div", "fl-muted", `건너뛴 action ${s.skipped}개 — 로그에 이유가 있다`));
    box.appendChild(facts);
    if (s.sessions.length) {
      const t = node("table", "spec-table fl-started-table");
      const h = node("tr");
      for (const c of ["핸들", "종류", "프로필", "세션", "보드 이슈"]) h.appendChild(node("th", null, c));
      t.appendChild(h);
      for (const r of s.sessions) {
        const tr = node("tr");
        tr.appendChild(node("td", null, r.handle));
        tr.appendChild(node("td", null, KIND_LABEL[r.kind] || r.kind || ""));
        tr.appendChild(node("td", null, r.profile || "상속"));
        const sess = node("td");
        if (r.session) {
          const a = node("a", "fl-link", r.session);
          a.setAttribute("href", `#/s/${encodeURIComponent(r.session)}`);
          sess.appendChild(a);
          if (!r.created) sess.appendChild(node("span", "fl-muted", " 기존"));
        } else sess.appendChild(node("span", "fl-muted", "—"));
        tr.appendChild(sess);
        const issue = node("td");
        if (r.issue) {
          const a = node("a", "fl-link", r.issue);
          a.setAttribute("href", `#/beads/${encodeURIComponent(r.issue)}`);
          issue.appendChild(a);
        } else issue.appendChild(node("span", "fl-muted", r.kind === "reviewer" ? "없음(리뷰어)" : "—"));
        tr.appendChild(issue);
        t.appendChild(tr);
      }
      box.appendChild(t);
    }
    const links = node("div", "fl-actions");
    const board = node("a", "wf-btn", "보드 열기");
    board.setAttribute("href", "#/beads");
    links.appendChild(board);
    box.appendChild(links);
    if (s.log.length) {
      const logBox = fold("started-log", `action 로그 ${s.log.length}개`);
      const t = node("table", "spec-table");
      const h = node("tr");
      for (const c of ["action", "대상", "결과", "내용"]) h.appendChild(node("th", null, c));
      t.appendChild(h);
      for (const r of s.log) {
        const tr = node("tr");
        for (const c of [r.do, r.what, RESULT_LABEL[r.result] || r.result, r.detail || ""]) {
          tr.appendChild(node("td", null, c));
        }
        t.appendChild(tr);
      }
      logBox.appendChild(t);
      box.appendChild(logBox);
    }
    return box;
  }

  function legend() {
    const l = node("div", "fl-legend");
    for (const k of ["coordinator", "sub-lead", "worker", "reviewer"]) {
      const s = node("span", `fl-key fl-kind-${k}`);
      s.appendChild(node("span", "fl-dot"));
      s.appendChild(node("span", null, k));
      l.appendChild(s);
    }
    l.appendChild(chip("independent", "fl-rel-independent"));
    l.appendChild(chip("stacked", "fl-rel-stacked"));
    return l;
  }

  // ------------------------------------------------------------ editor
  function editPreset(name) {
    const row = presetRow(name);
    if (!row) return;
    E.name = name; E.original = name; E.dirty = false; E.error = ""; E.notice = "";
    E.yamlMode = false; E.selected = "";
    check({ yaml: row.yaml }, true);
  }

  function newPreset(from) {
    const base = from ? clone(from) : { fleet: 1, name: "my-fleet", title: "", description: "", params: {},
      root: { id: "coord", kind: "coordinator", label: "코디네이터", handle: "coord", workflow: "improv-coordinator-v2", children: [] } };
    const taken = new Set(meta.presets.map(p => p.name));
    let name = from ? `${base.name}-copy` : base.name, k = 2;
    while (taken.has(name)) name = `${from ? base.name + "-copy" : base.name}-${k++}`;
    base.name = name.slice(0, 32);
    E.original = ""; E.name = base.name; E.doc = base; E.selected = base.root.id;
    E.dirty = true; E.error = ""; E.notice = ""; E.yamlMode = false;
    check({ doc: E.doc });
  }

  /* POST /api/fleet/check: the parsed doc, its YAML, errors, shape. */
  async function check(body, adopt = false) {
    const seq = ++sequence;
    E.busy = true; render();
    try {
      const { ok, body: out } = await call("/api/fleet/check", "POST", body);
      if (seq !== sequence) return;
      if (!ok) { E.errors = out.errors || [out.error || "읽을 수 없음"]; E.shape = null; return; }
      if (adopt || E.yamlMode || !E.doc) E.doc = out.doc;
      if (!E.selected || !findNode(E.selected)) E.selected = E.doc?.root?.id || "";
      E.errors = out.errors || [];
      E.shape = out.shape || null;
      E.yaml = out.yaml || "";
      if (!E.yamlMode) E.yamlText = E.yaml;
    } catch (exc) {
      if (seq === sequence) E.error = String(exc.message || exc);
    } finally {
      if (seq === sequence) { E.busy = false; render(); }
    }
  }

  function edited() {
    E.dirty = true; E.notice = "";
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
    const go = () => { timer = null; check(E.yamlMode ? { yaml: E.yamlText } : { doc: E.doc }); };
    if (typeof setTimeout === "function") timer = setTimeout(go, DELAY);
    render();
  }

  function walk(fn, n = E.doc?.root, parent = null) {
    if (!n) return null;
    const hit = fn(n, parent);
    if (hit) return hit;
    for (const c of n.children || []) {
      const got = walk(fn, c, n);
      if (got) return got;
    }
    return null;
  }
  const findNode = id => walk(n => (n.id === id ? n : null));
  const parentOf = id => walk((n, p) => (n.id === id ? (p || "root") : null));

  function depthOf(id) {
    let d = 0, p = parentOf(id);
    while (p && p !== "root") { d++; p = parentOf(p.id); }
    return d;
  }

  function freshId(base) {
    let i = 1;
    while (findNode(`${base}${i}`)) i++;
    return `${base}${i}`;
  }

  function addChild(id) {
    const n = findNode(id);
    if (!n) return;
    const depth = depthOf(id) + 1;
    const child = depth === 1
      ? { id: freshId("lead"), kind: "sub-lead", label: "리드", count: 1, workflow: "improv-worker-v2", inputs: { relation: "independent" }, issue: "lane", children: [] }
      : { id: freshId("w"), kind: "worker", label: "워커", count: 1, workflow: "improv-worker-v2", inputs: { relation: "stacked" }, issue: "pending" };
    n.children = [...(n.children || []), child];
    E.selected = child.id;
    edited();
  }

  function removeNode(id) {
    const p = parentOf(id);
    if (!p || p === "root") return;
    p.children = p.children.filter(c => c.id !== id);
    E.selected = p.id;
    edited();
  }

  function moveNode(id, delta) {
    const p = parentOf(id);
    if (!p || p === "root") return;
    const i = p.children.findIndex(c => c.id === id), j = i + delta;
    if (j < 0 || j >= p.children.length) return;
    const list = [...p.children];
    [list[i], list[j]] = [list[j], list[i]];
    p.children = list;
    edited();
  }

  async function save() {
    if (!E.doc) return;
    E.busy = true; E.error = ""; render();
    try {
      const body = E.yamlMode ? { yaml: E.yamlText } : { doc: E.doc };
      const name = E.yamlMode ? (E.doc?.name || E.name) : E.doc.name;
      const { ok, status, body: out } = await call(`/api/fleet/presets/${encodeURIComponent(name)}`, "PUT", body);
      if (!ok) { E.error = out.error || `HTTP ${status}`; E.errors = out.errors || E.errors; return; }
      E.dirty = false; E.original = name; E.name = name;
      E.notice = `저장됨 — ${name}${out.preset?.overrides ? " (내장 프리셋을 대신한다)" : ""}`;
      await load();
    } catch (exc) {
      E.error = String(exc.message || exc);
    } finally {
      E.busy = false; render();
    }
  }

  async function remove() {
    const row = presetRow(E.original);
    if (!row || row.source !== "user") return;
    if (!confirm(`프리셋 ${row.name}을 지운다.${row.overrides ? " 같은 이름의 내장 프리셋이 다시 보인다." : ""}`)) return;
    const { ok, body } = await call(`/api/fleet/presets/${encodeURIComponent(row.name)}`, "DELETE");
    if (!ok) { E.error = body.error || "삭제 실패"; render(); return; }
    E.doc = null; E.notice = `지움 — ${row.name}`;
    await load();
  }

  function groupForm(n) {
    const box = node("div", "fl-group-form");
    const depth = depthOf(n.id);
    const set = (key, v) => { if (v === "" || v == null) delete n[key]; else n[key] = v; edited(); };
    const head = node("div", "fl-row");
    head.appendChild(field("그룹 id", input("그룹 id", n.id, v => { n.id = v.trim(); E.selected = n.id; edited(); })));
    head.appendChild(field("이름(표시)", input("그룹 이름", n.label, v => set("label", v))));
    head.appendChild(field("kind", select("kind", meta.kinds, n.kind || "worker", v => set("kind", v))));
    box.appendChild(head);
    const shape = node("div", "fl-row");
    if (depth) {
      const params = Object.keys(E.doc.params || {});
      const isParam = typeof n.count === "string";
      shape.appendChild(field("개수", select("개수 방식", [["fixed", "고정"], ...params.map(p => [`param:${p}`, `param ${p}`])],
        isParam ? `param:${n.count}` : "fixed", v => set("count", v === "fixed" ? 1 : v.slice(6)))));
      if (!isParam) shape.appendChild(field("고정 개수", input("고정 개수", n.count ?? 1, v => set("count", Number(v)), "", "number")));
    }
    // The template names the SESSION: a mesh handle is always the session
    // name (claunch-exo1o), and the import creates it as `<mesh>-<template>`
    // so the same template fits more than one mesh.
    shape.appendChild(field("세션 이름", input("세션 이름 템플릿", n.handle, v => set("handle", v),
      depth === 0 ? "{id}" : depth === 1 ? "{id}{n}" : "{parent}-{id}{n}"), "{n} 순번 · {parent} 부모 이름 · {id} 그룹 id — 세션은 <메시>-<이름>으로 생성"));
    box.appendChild(shape);
    const run = node("div", "fl-row");
    run.appendChild(field("workflow", input("workflow", n.workflow, v => set("workflow", v), "improv-worker-v2")));
    run.appendChild(field("relation", select("relation", RELATIONS, n.inputs?.relation || "", v => {
      const inputs = { ...(n.inputs || {}) };
      if (v) inputs.relation = v; else delete inputs.relation;
      set("inputs", Object.keys(inputs).length ? inputs : "");
    }), "independent: master 기준, 리더 큐 착지 · stacked: 부모 스택 위"));
    if (depth) run.appendChild(field("보드 이슈", select("보드 이슈", meta.issue_modes.map(m => [m, ISSUE_LABEL[m]]), n.issue || "pending", v => set("issue", v)),
      "lane: 부모 이슈 아래 자기 이슈 · 대기: 부모가 일감을 준다"));
    box.appendChild(run);
    const who = node("div", "fl-row");
    who.appendChild(field("기본 프로필", select("그룹 프로필", [["", "없음(실행 시 선택·상속)"], ...catalog.profiles.map(p => [p, p])], n.profile || "", v => set("profile", v))));
    who.appendChild(field("tier", select("tier", [["", "없음"], ...(meta.tiers || []).map(t => [t, t])], n.tier || "", v => set("tier", v)),
      "Settings의 model tier가 정한 프로필·모델"));
    who.appendChild(field("model", input("model", n.model, v => set("model", v), "비우면 프로필 기본")));
    box.appendChild(who);
    const t = node("textarea", "fl-task");
    t.setAttribute("aria-label", "그룹 오프닝 추가 문구");
    t.rows = 3; t.value = n.task || "";
    t.placeholder = depth ? "이 그룹 멤버의 오프닝 태스크에 덧붙일 문구" : "루트 오프닝 태스크 뒤에 덧붙일 문구";
    t.oninput = () => set("task", t.value);
    box.appendChild(field("오프닝 추가 문구", t));
    box.appendChild(field("prompt pack", packPicker(n, set),
      "이 그룹 세션의 오프닝에 실을 지침 팩 — workspace·역할이 주는 팩에 더해진다"));
    const ops = node("div", "fl-actions");
    const holds = (meta.holders || []).includes(n.kind || "worker");
    ops.appendChild(button("+ 하위 그룹", () => addChild(n.id), "", !holds || depth >= 3));
    if (depth) {
      ops.appendChild(button("↑", () => moveNode(n.id, -1)));
      ops.appendChild(button("↓", () => moveNode(n.id, 1)));
      ops.appendChild(button("그룹 삭제", () => removeNode(n.id), "fl-danger"));
    }
    box.appendChild(ops);
    return box;
  }

  function groupTree() {
    const box = node("div", "fl-gtree");
    const rec = (n, depth) => {
      const b = button("", () => { E.selected = n.id; render(); },
        `fl-gnode fl-kind-${n.kind || "worker"}${n.id === E.selected ? " fl-on" : ""}`);
      b.setAttribute("aria-label", `그룹 ${n.id}`);
      b.style && (b.style.marginLeft = `${depth * 18}px`);
      b.appendChild(node("span", "fl-dot"));
      b.appendChild(node("strong", null, n.label || n.id));
      const count = depth ? (typeof n.count === "string" ? `×${n.count}` : `×${n.count ?? 1}`) : "";
      b.appendChild(node("span", "fl-muted", `${n.kind || "worker"} ${count}`));
      box.appendChild(b);
      for (const c of n.children || []) rec(c, depth + 1);
    };
    if (E.doc?.root) rec(E.doc.root, 0);
    return box;
  }

  function paramsForm() {
    const box = node("div", "fl-params");
    const params = E.doc.params || (E.doc.params = {});
    Object.entries(params).forEach(([k, p], i) => {
      const r = node("div", "fl-row");
      // Labelled by position: the name itself is what is being typed.
      r.appendChild(field("param", input(`param ${i + 1} 이름`, k, v => {
        const next = {};
        for (const [kk, vv] of Object.entries(params)) next[kk === k ? v : kk] = vv;
        E.doc.params = next;
        walk(n => { if (n.count === k) n.count = v; return null; });
        edited();
      })));
      r.appendChild(field("표시", input(`param ${i + 1} 표시`, p.label, v => { p.label = v; edited(); })));
      for (const key of ["default", "min", "max"]) {
        r.appendChild(field(key, input(`param ${i + 1} ${key}`, p[key], v => { p[key] = Number(v); edited(); }, "", "number")));
      }
      r.appendChild(button("삭제", () => { delete params[k]; edited(); }, "fl-danger"));
      box.appendChild(r);
    });
    box.appendChild(button("+ 개수 param", () => {
      let i = 1; while (params[`n${i}`]) i++;
      params[`n${i}`] = { label: `개수 ${i}`, default: 1, min: 0, max: 4 };
      edited();
    }));
    return box;
  }

  function editTab() {
    const grid = node("div", "fl-grid fl-grid-edit");
    const list = node("section", "fl-panel fl-list");
    list.appendChild(node("h3", null, "프리셋"));
    for (const p of meta.presets) {
      const b = button("", () => {
        if (E.dirty && !confirm("저장하지 않은 편집을 버린다.")) return;
        editPreset(p.name);
      }, `fl-preset${p.name === E.original ? " fl-on" : ""}${p.errors.length ? " fl-bad" : ""}`);
      b.appendChild(node("strong", null, p.title || p.name));
      b.appendChild(node("span", "fl-muted", `${p.name} · ${p.source}${p.overrides ? " (내장 대체)" : ""}`));
      list.appendChild(b);
    }
    const ops = node("div", "fl-actions");
    ops.appendChild(button("+ 새 프리셋", () => newPreset(null)));
    ops.appendChild(button("복제", () => E.doc && newPreset(E.doc), "", !E.doc));
    const row = presetRow(E.original);
    ops.appendChild(button("삭제", remove, "fl-danger", !row || row.source !== "user"));
    list.appendChild(ops);
    if (meta.dir) list.appendChild(node("p", "fl-muted", `저장 위치: ${meta.dir}`));
    grid.appendChild(list);

    const main = node("section", "fl-panel fl-editor");
    if (!E.doc) {
      main.appendChild(node("p", "fl-muted", E.busy ? "읽는 중…" : "프리셋을 고른다."));
    } else {
      const head = node("div", "fl-side-head");
      head.appendChild(node("h3", null, `${E.doc.name || "(이름 없음)"}${E.dirty ? " · 저장 안 됨" : ""}`));
      const modes = node("div", "fl-seg");
      modes.appendChild(button("구조", () => { E.yamlMode = false; render(); }, E.yamlMode ? "" : "fl-on"));
      modes.appendChild(button("YAML", () => { E.yamlMode = true; E.yamlText = E.yaml; render(); }, E.yamlMode ? "fl-on" : ""));
      head.appendChild(modes);
      main.appendChild(head);
      if (E.yamlMode) {
        const t = node("textarea", "fl-yaml-edit");
        t.setAttribute("aria-label", "프리셋 YAML");
        t.rows = 24; t.spellcheck = false; t.value = E.yamlText;
        t.oninput = () => { E.yamlText = t.value; edited(); };
        main.appendChild(t);
      } else {
        const m = node("div", "fl-row");
        m.appendChild(field("이름", input("프리셋 이름", E.doc.name, v => { E.doc.name = v.trim(); edited(); }), "파일 이름이 된다"));
        m.appendChild(field("제목", input("프리셋 제목", E.doc.title, v => { E.doc.title = v; edited(); })));
        main.appendChild(m);
        const d = node("textarea", "fl-task");
        d.setAttribute("aria-label", "프리셋 설명"); d.rows = 3; d.value = E.doc.description || "";
        d.oninput = () => { E.doc.description = d.value; edited(); };
        main.appendChild(field("설명", d));
        main.appendChild(node("h4", "fl-step", "개수 param"));
        main.appendChild(paramsForm());
        main.appendChild(node("h4", "fl-step", "그룹 트리"));
        const split = node("div", "fl-split");
        split.appendChild(groupTree());
        const sel = findNode(E.selected);
        split.appendChild(sel ? groupForm(sel) : node("p", "fl-muted", "그룹을 고른다."));
        main.appendChild(split);
      }
      if (E.errors.length) {
        const ul = node("ul", "spec-errors");
        for (const e of E.errors) ul.appendChild(node("li", null, e));
        main.appendChild(ul);
      }
      if (E.error) main.appendChild(node("p", "wt-error", E.error));
      if (E.notice) main.appendChild(node("p", "wt-notice", E.notice));
      const act = node("div", "fl-actions");
      act.appendChild(button(E.busy ? "확인 중…" : "저장", save, "fl-primary", E.busy || !E.dirty || !!E.errors.length));
      main.appendChild(act);
    }
    grid.appendChild(main);

    const side = node("section", "fl-panel fl-side");
    const rows = E.shape || [];
    const sh = node("div", "fl-side-head");
    sh.appendChild(node("h3", null, "기본 개수로 띄우면"));
    sh.appendChild(node("span", "fl-muted", rows.length ? `${rows.length}개 세션 · ${counts(rows)}` : ""));
    side.appendChild(sh);
    side.appendChild(legend());
    if (rows.length) side.appendChild(tree(rows, false));
    else side.appendChild(node("p", "fl-muted", E.errors.length ? "오류를 고치면 구성이 보인다." : ""));
    if (!E.yamlMode && E.yaml) {
      const y = fold("preset-yaml", "저장될 YAML");
      y.appendChild(node("pre", "fl-yaml", E.yaml));
      side.appendChild(y);
    }
    grid.appendChild(side);
    return grid;
  }

  // ------------------------------------------------------------ render
  /* The control being typed in, so a redraw can give it back its focus and
     caret: controls are found again by their aria-label. */
  function focused(root) {
    const a = typeof document.activeElement !== "undefined" ? document.activeElement : null;
    if (!a || !a.getAttribute || !root.contains || !root.contains(a)) return null;
    const key = a.getAttribute("aria-label");
    if (!key) return null;
    let start = null, end = null;
    try { start = a.selectionStart; end = a.selectionEnd; } catch { /* number inputs */ }
    return { key, start, end };
  }

  function refocus(root, f) {
    if (!f || !root.querySelectorAll) return;
    const hit = [...root.querySelectorAll("[aria-label]")].find(n => n.getAttribute("aria-label") === f.key);
    if (!hit) return;
    hit.focus();
    try { if (f.start != null) hit.setSelectionRange(f.start, f.end); } catch { /* not a text control */ }
  }

  function render() {
    const root = view();
    if (!root) return;
    const f = focused(root);
    const shell = node("div", "fl-shell");
    const head = node("header", "fl-head");
    const titles = node("div");
    titles.appendChild(node("span", "fl-eyebrow", "AGENT FLEET"));
    titles.appendChild(node("h2", null, "Fleet"));
    titles.appendChild(node("p", "fl-muted", "프리셋 하나로 코디네이터 · 리드 · 워커 트리를 한 번에 띄운다. 프리셋은 work spec으로 전개되어 같은 import로 실행된다."));
    head.appendChild(titles);
    const tabs = node("div", "fl-seg fl-tabs");
    tabs.appendChild(button("Launch", () => { tab = "launch"; render(); }, tab === "launch" ? "fl-on" : ""));
    tabs.appendChild(button("Presets", () => { tab = "edit"; render(); }, tab === "edit" ? "fl-on" : ""));
    tabs.appendChild(button("현황", () => { tab = "status"; ST.launches = null; render(); }, tab === "status" ? "fl-on" : ""));
    const tools = node("div", "fl-head-tools");
    tools.appendChild(button("명세 import", () => openSpec("import")));
    tools.appendChild(button("에픽 관리", () => openSpec("epics")));
    tools.appendChild(tabs);
    head.appendChild(tools);
    shell.appendChild(head);
    if (loadError) shell.appendChild(node("p", "wt-error", loadError));
    else if (!meta) shell.appendChild(node("p", "fl-muted", "읽는 중…"));
    else shell.appendChild(tab === "launch" ? tabForm.view() : tab === "status" ? statusTab() : editTab());
    root.replaceChildren(shell);
    refocus(root, f);
  }

  // ------------------------------------------------------------ status tab
  /* A launched fleet now (claunch-n5fvj): the launch records on the left
     (GET /api/fleet/launches), the picked one's status on the right
     (GET /api/fleet/launches/<id>/status) -- what its preset declares:
     the milestone's scopes, the planner panel, the sessions and the
     actions. Read again every 30 s while the tab shows. An action is a
     person's: it asks for a confirmation before it posts. */
  const ST = { launches: null, selected: "", status: null, error: "", notice: "", busy: "",
    loading: false, timer: null, seq: 0 };
  const SCOPE_STATE = { waiting: "대기", active: "진행", decision: "결정 대기", candidate: "병합 후보",
    merged: "통합됨", failed: "실패(미룸)" };
  const POLL_MS = 30000;
  const short = (sha) => (sha ? String(sha).slice(0, 12) : "");

  function statusPoll() {
    if (ST.timer !== null || typeof setInterval !== "function") return;
    ST.timer = setInterval(() => { if (tab === "status") { loadStatus({ quiet: true }); loadQueue(); } }, POLL_MS);
  }

  // ------------------------------------------------- the milestone queue
  /* Milestone specs waiting their turn (claunch-ptgkg,
     daemon/milestone_queue.py): a spec file is read here, checked with
     POST /api/spec/check and queued with POST /api/fleet/milestone-queue.
     The daemon imports the head when the running milestone is done and
     files its Fleet proposal; launching stays the person's. */
  const Q = { rows: null, wait: "", file: null, workspace: "", profile: "", check: null,
    errors: [], error: "", notice: "", busy: false, seq: 0 };
  const QUEUE_STATE = { queued: "대기", starting: "import 중", running: "실행 중", done: "끝남", failed: "실패" };

  async function loadQueue() {
    const mine = ++Q.seq;
    const got = await call("/api/fleet/milestone-queue");
    if (mine !== Q.seq) return;
    if (!got.ok) Q.error = got.body.error || `HTTP ${got.status}`;
    else { Q.rows = got.body.rows || []; Q.wait = got.body.wait || ""; }
    if (tab === "status") render();
  }

  function queueAnswer(got, done) {
    Q.busy = false;
    if (got.ok) {
      Q.rows = got.body.rows || Q.rows; Q.wait = got.body.wait || "";
      Q.error = ""; Q.errors = []; Q.notice = done;
    } else {
      Q.error = got.body.error || `HTTP ${got.status}`; Q.errors = got.body.errors || []; Q.notice = "";
    }
    render();
    return got.ok;
  }

  async function pickFile(files) {
    const f = files && files[0];
    if (!f) return;
    const text = typeof f.text === "function" ? await f.text()
      : await new Promise((ok, no) => { const r = new FileReader(); r.onload = () => ok(String(r.result)); r.onerror = no; r.readAsText(f); });
    Q.file = { name: f.name || "", text }; Q.check = null; Q.notice = ""; Q.error = ""; Q.errors = [];
    await checkFile();
  }

  async function checkFile() {
    if (!Q.file) return;
    const got = await call("/api/spec/check", "POST", { yaml: Q.file.text, workspace: Q.workspace || undefined });
    if (got.ok) { Q.check = got.body.spec || {}; Q.errors = []; Q.error = ""; }
    else { Q.check = null; Q.error = got.body.error || `HTTP ${got.status}`; Q.errors = got.body.errors || []; }
    render();
  }

  async function enqueue() {
    if (!Q.file || Q.busy) return;
    Q.busy = true; render();
    const got = await call("/api/fleet/milestone-queue", "POST", { yaml: Q.file.text,
      workspace: Q.workspace || undefined, profile: Q.profile || undefined, filename: Q.file.name });
    const name = (Q.check || {}).name || Q.file.name;
    if (queueAnswer(got, `대기열에 넣었다 — ${name}`)) { Q.file = null; Q.check = null; }
  }

  async function moveRow(r, to) {
    Q.busy = true; render();
    queueAnswer(await call(`/api/fleet/milestone-queue/${encodeURIComponent(r.id)}/move`, "POST", { to }),
      `${r.name} 순서를 옮겼다`);
  }

  async function removeRow(r) {
    if (typeof confirm === "function" && !confirm(`${r.name} 을 대기열에서 뺄까?\n보드에는 아무것도 쓰지 않는다.`)) return;
    Q.busy = true; render();
    queueAnswer(await call(`/api/fleet/milestone-queue/${encodeURIComponent(r.id)}`, "DELETE"), `${r.name} 을 뺐다`);
  }

  async function nextTurn() {
    const cur = (Q.rows || []).find(r => r.status === "running");
    const q = cur ? `${cur.name} 을 끝난 것으로 보고 다음 마일스톤을 시작할까?\n(실행 중인 스케줄러는 멈추지 않는다)`
      : "다음 마일스톤을 시작할까?";
    if (typeof confirm === "function" && !confirm(q)) return;
    Q.busy = true; render();
    queueAnswer(await call("/api/fleet/milestone-queue/next", "POST", {}), "다음 차례를 진행했다");
  }

  function queueBlock() {
    const box = node("section", "fl-panel fl-queue");
    box.setAttribute("aria-label", "마일스톤 대기열");
    const head = node("div", "fl-row");
    head.appendChild(node("h3", "fl-step", "마일스톤 대기열"));
    const running = (Q.rows || []).some(r => r.status === "running");
    const waiting = (Q.rows || []).some(r => r.status === "queued");
    const nb = button("다음 시작", nextTurn, "fl-queue-next", Q.busy || !(running || waiting));
    nb.title = "실행 중인 마일스톤을 끝난 것으로 보고 다음 명세를 import·제안한다";
    head.appendChild(nb);
    box.appendChild(head);
    box.appendChild(node("p", "fl-muted",
      "gds6 에서 내보낸 마일스톤 명세를 올리면 차례대로 import 되고 Fleet 실행 제안이 올라온다. 실행은 제안 카드에서 사람이 한다."));
    if (Q.wait) {
      const w = node("p", "fl-st-alert fl-queue-wait", `대기: ${Q.wait}`);
      w.setAttribute("role", "status");
      box.appendChild(w);
    }
    // Upload.
    const up = node("div", "fl-row fl-queue-upload");
    const file = node("input");
    file.type = "file"; file.accept = ".yaml,.yml,text/yaml";
    file.setAttribute("aria-label", "명세 파일");
    file.onchange = () => pickFile(file.files);
    up.appendChild(file);
    up.appendChild(select("대기열 workspace", [["", "명세의 workspace"], ...catalog.workspaces.map(w => [w, w])],
      Q.workspace, v => { Q.workspace = v; checkFile(); }));
    up.appendChild(select("대기열 기본 프로필", [["", "기본 프로필 없음"], ...catalog.profiles.map(p => [p, p])],
      Q.profile, v => { Q.profile = v; }));
    up.appendChild(button(Q.busy ? "넣는 중…" : "대기열에 넣기", enqueue, "fl-queue-add", Q.busy || !Q.file || !Q.check));
    box.appendChild(up);
    if (Q.file) {
      const c = Q.check;
      box.appendChild(node("p", c ? "fl-muted fl-queue-check" : "fl-muted",
        c ? `${Q.file.name} — 명세 ${c.name} · 일감 ${c.issues}개 · workspace ${c.workspace || "?"}`
          : `${Q.file.name} — 검사 중…`));
    }
    if (Q.error) box.appendChild(node("p", "wt-error", Q.error));
    if (Q.errors.length > 1 || (Q.errors.length === 1 && Q.errors[0] !== Q.error)) {
      const ul = node("ul", "wt-error");
      for (const e of Q.errors) ul.appendChild(node("li", null, e));
      box.appendChild(ul);
    }
    if (Q.notice) box.appendChild(node("p", "wt-notice", Q.notice));
    // Rows.
    if (Q.rows === null) { box.appendChild(node("p", "fl-muted", "읽는 중…")); return box; }
    if (!Q.rows.length) { box.appendChild(node("p", "fl-muted", "대기열이 비어 있다")); return box; }
    const t = node("table", "fl-st-table fl-queue-table");
    const hr = node("tr");
    for (const h of ["순서", "명세", "상태", "에픽 · 제안", "올린 시각", ""]) hr.appendChild(node("th", null, h));
    t.appendChild(hr);
    const queued = Q.rows.filter(r => r.status === "queued");
    Q.rows.forEach((r, i) => {
      const tr = node("tr", `fl-queue-row fl-queue-${r.status}`);
      tr.dataset.state = r.status;
      tr.setAttribute("aria-label", `대기열 ${r.name}`);
      tr.appendChild(node("td", "fl-mono", String(i + 1)));
      const name = node("td");
      name.appendChild(node("strong", null, r.name));
      name.appendChild(node("div", "fl-muted", [r.title, r.workspace && `workspace ${r.workspace}`, r.filename].filter(Boolean).join(" · ")));
      tr.appendChild(name);
      const st = node("td");
      st.appendChild(node("span", `fl-chip fl-qst-${r.status}`, QUEUE_STATE[r.status] || r.status));
      if (r.error) st.appendChild(node("div", "wt-error", r.error));
      if (r.note) st.appendChild(node("div", "fl-muted", r.note));
      tr.appendChild(st);
      const ep = node("td", "fl-mono");
      ep.textContent = [r.epic, r.proposal].filter(Boolean).join(" · ") || "—";
      if (r.proposal && r.status === "running") {
        const b = button("제안 열기", () => openProposal(r.proposal), "fl-queue-proposal");
        b.setAttribute("aria-label", `${r.name} 제안 열기`);
        ep.appendChild(b);
      }
      tr.appendChild(ep);
      tr.appendChild(node("td", "fl-muted", (r.queued_at || "").replace("T", " ").replace("+00:00", "Z")));
      const act = node("td", "fl-row");
      if (r.status === "queued") {
        const at = queued.indexOf(r);
        const up_ = button("▲", () => moveRow(r, "up"), "fl-queue-up", Q.busy || at === 0);
        up_.setAttribute("aria-label", `${r.name} 위로`);
        const dn = button("▼", () => moveRow(r, "down"), "fl-queue-down", Q.busy || at === queued.length - 1);
        dn.setAttribute("aria-label", `${r.name} 아래로`);
        act.append(up_, dn);
      }
      if (r.status !== "running" && r.status !== "starting") {
        const rm = button("빼기", () => removeRow(r), "fl-queue-remove", Q.busy);
        rm.setAttribute("aria-label", `${r.name} 빼기`);
        act.appendChild(rm);
      }
      tr.appendChild(act);
      t.appendChild(tr);
    });
    box.appendChild(t);
    return box;
  }
  function statusStop() {
    ST.seq++;
    if (ST.timer !== null && typeof clearInterval === "function") clearInterval(ST.timer);
    ST.timer = null;
  }

  async function loadLaunches() {
    const got = await call("/api/fleet/launches?limit=50");
    if (!got.ok) { ST.error = got.body.error || `HTTP ${got.status}`; render(); return; }
    ST.launches = got.body.launches || [];
    if (!ST.selected && ST.launches.length) ST.selected = ST.launches[0].id;
    render();
    loadQueue();
    if (ST.selected) await loadStatus();
  }

  async function loadStatus({ quiet = false } = {}) {
    if (!ST.selected) return;
    const mine = ++ST.seq, id = ST.selected;
    if (!quiet) { ST.loading = true; render(); }
    const got = await call(`/api/fleet/launches/${encodeURIComponent(id)}/status`);
    if (mine !== ST.seq || id !== ST.selected) return;
    ST.loading = false;
    if (!got.ok) { ST.status = null; ST.error = got.body.error || `HTTP ${got.status}`; }
    else { ST.status = got.body; ST.error = ""; }
    if (tab === "status") render();
  }

  function pickLaunch(id) {
    ST.selected = id; ST.status = null; ST.notice = ""; ST.error = "";
    loadStatus();
  }

  /* One press of a declared action, wherever the status is drawn (the
     #/fleet status tab and the session's Fleet pane, claunch-zjbjs): a
     confirmation first, then the POST. `onBusy(id)` marks the button while
     it runs; the answer is the notice line to show, or null when the person
     said no.

     claunch-rlta1: an `input` action asks for the new value instead (the
     current one prefilled); a value over the workers cap comes back 409
     `needs_cap`, and the person is asked whether to raise the cap with it
     (the user's decision D1) before the same press goes again with
     `cap: true`. A `reap` press carries `extra.session`, the worker row's.

     claunch-q2f9b: a `cap` press asks for the new workers cap (the current
     one prefilled); a value under the concurrency comes back 409
     `needs_confirm` and goes again with `confirm: true` only when the person
     agrees. An `attach` press first asks the server what it would write --
     409 `needs_confirm` lists every delegation row (group, workflow, cap,
     the workers it enrols and the ones it leaves out) -- and sends
     `confirm: true` only after the person read that list. */
  function attachQuestion(a, need) {
    const lines = [`${a.label} — 루트 ${need.holder} 가 들 위임:`];
    for (const r of need.rows || []) {
      lines.push(`· ${r.label || r.group} (${r.group}) · ${r.workflow} · 상한 ${r.max}`);
      lines.push(`  편입할 워커: ${(r.members || []).length ? r.members.join(", ") : "없음"}`);
      for (const k of r.skipped || []) lines.push(`  제외: ${k.session} — ${k.why}`);
    }
    lines.push("", "이 위임을 붙일까?");
    return lines.join("\n");
  }

  /* The line for a press whose request threw. A deadline (apiFetch's
     TimeoutError) does not mean the daemon did nothing: the write may have
     gone through after the page stopped waiting, so the line says to check
     the status -- read again right after -- before pressing again. */
  function pressFailed(a, err) {
    const why = String((err && err.message) || err || "요청 실패");
    if (err && err.name === "TimeoutError")
      return `${a.label}: 응답 시간 초과 — 데몬이 이미 반영했을 수 있다. 다시 읽은 현황을 확인한 뒤 누른다 (${why})`;
    return `${a.label}: 요청 실패 — ${why}`;
  }

  async function pressAction(launchId, a, onBusy = () => {}, extra = {}) {
    const url = `/api/fleet/launches/${encodeURIComponent(launchId)}/actions/${encodeURIComponent(a.id)}`;
    let body = { ...extra };
    if (a.verb === "cap") {
      if (typeof prompt !== "function") return null;
      const raw = prompt(`${a.label}\n${a.help || ""}\n\n지금 값: ${a.value ?? "-"}`, String(a.value ?? ""));
      if (raw === null || raw.trim() === "") return null;
      if (!/^\d+$/.test(raw.trim())) return `${a.label}: 정수가 아니다 — ${raw.trim()}`;
      body.value = Number(raw.trim());
    } else if (a.verb === "attach") {
      // the server's 409 needs_confirm below is the question
    } else if (a.verb === "input") {
      if (typeof prompt !== "function") return null;
      const raw = prompt(`${a.label}\n${a.help || ""}\n\n지금 값: ${a.value ?? "-"}`, String(a.value ?? ""));
      if (raw === null || raw.trim() === "") return null;
      const text = raw.trim();
      body.value = /^-?\d+$/.test(text) ? Number(text) : text;
    } else {
      const who = a.verb === "reap" ? ` (${extra.session || "-"})` : "";
      const q = `${a.label}${who}\n${a.help || ""}\n\n지금 실행할까?`;
      if (typeof confirm === "function" && !confirm(q)) return null;
    }
    // claunch-3gvfu: whatever the request does -- answers, fails, or is
    // aborted at its deadline -- the button is let go and the person gets a
    // line. A thrown call used to skip `onBusy("")`, and the button stayed
    // busy with nothing said. The line is a notice (not null), so both
    // callers read the status again: a press that timed out may have been
    // written by the daemon, and the redrawn status is what the person
    // checks before pressing again.
    onBusy(a.id);
    let got;
    try {
      got = await call(url, "POST", body);
      const need = !got.ok && got.status === 409 && got.body.needs_cap;
      if (need) {
        const q = `${a.label} ${need.wanted} 은 워커 상한 ${need.max} 보다 크다.\n`
          + `워커 상한도 ${need.wanted} 로 함께 올릴까? (최대 ${need.ceiling ?? "-"})`;
        if (typeof confirm === "function" && confirm(q)) got = await call(url, "POST", { ...body, cap: true });
        else return `${a.label}: 바꾸지 않음 — 워커 상한 ${need.max}`;
      }
      const sure = !got.ok && got.status === 409 && got.body.needs_confirm;
      if (sure) {
        const q = sure.kind === "attach" ? attachQuestion(a, sure)
          : `워커 상한 ${sure.value} 은 동시 진행 ${sure.concurrency} 보다 낮다.\n`
            + `동시 진행 범위를 받을 워커가 모자라면 새 워커는 승인 카드로 간다. 그래도 ${sure.value} 로 바꿀까?`;
        if (typeof confirm === "function" && confirm(q)) got = await call(url, "POST", { ...body, confirm: true });
        else return `${a.label}: 바꾸지 않음`;
      }
    } catch (err) {
      return pressFailed(a, err);
    } finally {
      onBusy("");
    }
    if (!got.ok) return `${a.label}: ${got.body.error || `HTTP ${got.status}`}`;
    if (a.verb === "cap" && got.body.cap) {
      const c = got.body.cap;
      return `${a.label}: ${c.max}` + (c.over ? ` · 살아 있는 워커 ${c.live} 은 그대로(초과 ${c.over}) — 새 워커는 승인 카드` : "");
    }
    if (a.verb === "attach") {
      const made = got.body.delegations || [];
      return `${a.label}: ${made.map(d => `${d.group} 상한 ${d.max} · 편입 ${(d.created || []).length}`).join(", ") || "붙인 위임 없음"}`;
    }
    if (got.body.cap) return `${a.label}: 반영됨 · 워커 상한 ${got.body.cap.max}`;
    if (a.verb === "reap") return `${a.label}: ${extra.session} ${got.body.winding_down ? "정리 요청 뒤 종료" : "종료"}`;
    return `${a.label}: 반영됨`;
  }

  async function press(a, extra = {}) {
    const notice = await pressAction(ST.selected, a, (id) => { ST.busy = id; if (id) { ST.notice = ""; render(); } }, extra);
    if (notice === null) return;
    ST.notice = notice;
    await loadStatus({ quiet: true });
    render();
  }

  /* `me`: the worker session the table is drawn for (the session's Fleet
     pane on a worker, claunch-zjbjs). The scopes milestone.state assigns it
     go first, marked, under a line that names them. */
  /* claunch-qssy1.3: where a waiting scope's decision opens. The scope's
     DECISION WAIT comment names the decision card itself (decision_url, an
     http(s) address only -- it comes from a board comment); else the
     planner panel's design run row (the frame's delivery screen, r.link);
     else the scope row's gds6 frame; else nothing (no public address). */
  function decisionLink(r, pl) {
    if (/^https?:\/\//.test(r.decision_url || "")) return r.decision_url;
    const run = ((pl && pl.runs) || []).find(x => x.scope === r.id && x.link);
    return (run && run.link) || r.frame_link || "";
  }

  function scopeTable(ms, me = "", pl = null) {
    const box = node("section", "fl-st-block");
    box.setAttribute("aria-label", "범위 현황");
    box.appendChild(node("h3", "fl-step", "범위 현황"));
    if (ms.error) { box.appendChild(node("p", "wt-error", ms.error)); return box; }
    const st = ms.state || {};
    box.appendChild(node("p", "fl-muted",
      `${ms.spec} · 에픽 ${ms.epic || "?"} · 통합 브랜치 ${ms.integration_branch || "?"} (기준 ${ms.base_branch || "?"}) · next ${st.next || "?"}`));
    const waiting = (ms.rows || []).filter(r => r.state === "decision");
    /* The rows drawn below, by scope id: the banner's 「행으로」 scrolls to one
       (no hash link -- the app's router owns the hash). */
    const rowOf = {};
    if (waiting.length) {
      const b = node("p", "fl-st-alert", `결정 대기 ${waiting.length}건 — `);
      b.setAttribute("role", "status");
      waiting.forEach((r, i) => {
        if (i) b.appendChild(node("span", null, ", "));
        const item = b.appendChild(node("span", "fl-st-wait"));
        item.setAttribute("aria-label", `결정 대기 ${r.id}`);
        item.dataset.scope = r.id;
        item.appendChild(node("span", "fl-mono", r.id));
        const link = decisionLink(r, pl);
        if (link) {
          const a = item.appendChild(node("a", "fl-decision-link", " 결정 열기"));
          a.href = link; a.target = "_blank"; a.rel = "noopener noreferrer";
          a.setAttribute("aria-label", `범위 ${r.id} 결정 열기`);
        } else {
          item.appendChild(node("span", "fl-muted", " 공개 주소 미설정"));
        }
        const go = item.appendChild(node("button", "fl-st-goto", "행으로"));
        go.type = "button";
        go.setAttribute("aria-label", `범위 ${r.id} 행으로`);
        go.onclick = () => {
          const tr = rowOf[r.id];
          if (!tr) return;
          if (typeof tr.scrollIntoView === "function") tr.scrollIntoView({ block: "center" });
          if (tr.classList) {
            tr.classList.add("fl-flash");
            setTimeout(() => tr.classList.remove("fl-flash"), 1500);
          }
        };
      });
      box.appendChild(b);
    }
    const mine = me ? ((st.assignments || {})[me] || []) : [];
    if (me) {
      const p = node("p", "fl-st-mine", mine.length
        ? `${me} 이 맡은 범위: ${mine.join(", ")}`
        : `${me} 에게 지금 배정된 범위가 없다`);
      p.setAttribute("aria-label", "내 범위");
      box.appendChild(p);
    }
    const rows = (ms.rows || []).slice();
    if (mine.length) rows.sort((a, b) => (mine.includes(b.id) ? 1 : 0) - (mine.includes(a.id) ? 1 : 0));
    const t = node("table", "fl-st-table");
    const head = node("tr");
    for (const h of ["범위", "상태", "담당 워커", "브랜치", "설계 기준 SHA", "설계 run"]) head.appendChild(node("th", null, h));
    t.appendChild(head);
    for (const r of rows) {
      const tr = node("tr", `fl-scope fl-scope-${r.state}${mine.includes(r.id) ? " fl-mine" : ""}`);
      if (mine.includes(r.id)) tr.dataset.mine = "true";
      tr.dataset.state = r.state;
      tr.dataset.scope = r.id;
      rowOf[r.id] = tr;
      tr.setAttribute("aria-label", `범위 ${r.id}`);
      const name = node("td");
      /* claunch-9xahu: the scope's board issue, and its gds6 frame when the
         planner has a public address. */
      const idEl = name.appendChild(linkTo(r.id, r.issue_link || "", "fl-scope-issue"));
      if (idEl.tagName === "A") idEl.setAttribute("aria-label", `이슈 ${r.id}`);
      if (r.frame_link) {
        const fa = name.appendChild(linkTo(" gds6 frame", r.frame_link, "fl-scope-frame"));
        fa.setAttribute("aria-label", `gds6 frame ${r.frame || r.id}`);
      }
      name.appendChild(node("div", "fl-muted", r.title));
      tr.appendChild(name);
      const state = node("td");
      state.appendChild(node("span", `fl-chip fl-st-${r.state}`, SCOPE_STATE[r.state] || r.state));
      if (r.held) state.appendChild(node("span", "fl-chip fl-st-held", "보류(hold)"));
      if (r.reconcile) state.appendChild(node("span", "fl-chip fl-st-held", "재조정"));
      /* gds6-0qw1.9.1 (claunch-rlta1): the clerk passed lines before any
         design job applied -- a pass all the same, marked so a person can
         tell it from a pass on a design. */
      const markers = (r.clerk && r.clerk.pass_markers) || [];
      if (markers.length) {
        const chip = state.appendChild(node("span", "fl-chip fl-st-predesign", "설계 전 통과"));
        chip.title = markers.map(m => m.reason || m.line).join("\n");
        chip.setAttribute("aria-label", `범위 ${r.id} 설계 전 통과`);
      }
      if (r.failures && r.failures.counted) state.appendChild(node("span", "fl-muted", ` 실패 ${r.failures.counted}`));
      tr.appendChild(state);
      tr.appendChild(node("td", null, r.worker || "—"));
      tr.appendChild(node("td", "fl-mono", r.branch || "—"));
      tr.appendChild(node("td", "fl-mono", short(r.base_sha) || "—"));
      tr.appendChild(node("td", "fl-mono", r.design || "—"));
      t.appendChild(tr);
      const note = scopeNote(r);
      if (note) t.appendChild(note);
    }
    box.appendChild(t);
    const asg = Object.entries(st.assignments || {});
    box.appendChild(node("p", "fl-muted", asg.length
      ? "배정: " + asg.map(([w, ids]) => `${w} → ${ids.join(", ")}`).join(" · ")
      : "배정: 없음"));
    return box;
  }

  /* What a person has to look at under a scope: why it is held (the HOLD
     reason as the scheduler wrote it) and the open threads of the root
     whose title names the scope -- the questions put to the user. */
  function scopeNote(r) {
    const threads = r.threads || [];
    const clerk = r.clerk && r.clerk.text ? r.clerk : null;
    if (!(r.held && r.hold_reason) && !threads.length && !clerk) return null;
    const tr = node("tr", "fl-scope-note");
    tr.setAttribute("aria-label", `범위 ${r.id} 보류와 스레드`);
    const td = node("td");
    td.colSpan = 6;
    if (r.held && r.hold_reason) {
      const p = node("p", "fl-hold-reason", `보류 사유: ${r.hold_reason}`);
      if (r.hold_by) p.appendChild(node("span", "fl-muted", ` — ${r.hold_by}`));
      td.appendChild(p);
    }
    if (clerk) {
      const p = node("p", clerk.landed ? "fl-muted fl-clerk-landed" : "fl-hold-reason fl-clerk-wait",
        `서기: ${clerk.text}`);
      if (clerk.landed) p.dataset.landed = "true";
      if (clerk.unlock) p.appendChild(node("span", "fl-muted", ` — 해제: ${clerk.unlock}`));
      td.appendChild(p);
    }
    for (const th of threads) {
      const a = node("a", "fl-thread-link", `스레드 ${th.id} · ${th.title}`);
      a.href = `#/s/${encodeURIComponent(th.session)}`;
      a.dataset.thread = th.id;
      a.addEventListener("click", (ev) => {
        const go = globalThis.claunchOpenThread;
        if (typeof go !== "function") return;
        ev.preventDefault();
        Promise.resolve().then(() => go(th.session, th.id)).catch(() => { location.hash = a.getAttribute("href"); });
      });
      td.appendChild(a);
    }
    tr.appendChild(td);
    return tr;
  }

  function plannerPanel(pl) {
    const box = node("section", "fl-st-block fl-planner");
    box.setAttribute("aria-label", "계획 도구 패널");
    box.appendChild(node("h3", "fl-step", `계획 도구${pl.kind ? ` (${pl.kind})` : ""}`));
    if (!pl.reachable) {
      const p = node("p", "wt-error fl-planner-down", `닿지 않음 — ${pl.error || "응답 없음"}`);
      box.dataset.reachable = "false";
      box.appendChild(p);
      return box;
    }
    box.dataset.reachable = "true";
    if (!pl.public) box.appendChild(node("p", "fl-muted fl-public-unset",
      "공개 주소 없음 — planner.server 가 공개 https 주소가 아니고 daemon.fleet_planner_public 에도 없어 gds6 링크를 내지 않는다"));
    if (!(pl.runs || []).length) box.appendChild(node("p", "fl-muted", "진행 중인 설계가 없다"));
    for (const r of pl.runs || []) {
      const row = node("div", `fl-prun${r.decision ? " fl-decision" : ""}`);
      row.dataset.decision = r.decision ? "true" : "false";
      row.setAttribute("aria-label", `설계 ${r.scope}`);
      const line = r.run
        ? `${r.scope} · ${r.run} · ${r.stage || "?"} 단계 · ${r.phase || "?"} · 질문 ${r.questions}개`
        : `${r.scope} · 설계 run 을 찾지 못했다`;
      row.appendChild(node("span", null, line));
      if (r.error) row.appendChild(node("span", "wt-error", ` ${r.error}`));
      if (r.decision) {
        row.appendChild(node("strong", "fl-decision-tag", "결정 대기"));
        if (r.link) {
          const a = node("a", "fl-decision-link", "설계 진행 화면 열기");
          a.href = r.link; a.target = "_blank"; a.rel = "noopener noreferrer";
          row.appendChild(a);
        } else {
          row.appendChild(node("span", "fl-muted", "공개 주소 미설정"));
        }
      } else if (r.link) {
        // claunch-9xahu: every run row links its frame, not only a decision.
        const a = node("a", "fl-frame-link", "gds6 frame 열기");
        a.href = r.link; a.target = "_blank"; a.rel = "noopener noreferrer";
        row.appendChild(a);
      }
      box.appendChild(row);
    }
    return box;
  }

  function sessionList(rows) {
    const box = node("section", "fl-st-block");
    box.setAttribute("aria-label", "세션");
    box.appendChild(node("h3", "fl-step", "세션"));
    for (const s of rows || []) {
      const row = node("div", "fl-st-session");
      row.setAttribute("aria-label", `세션 ${s.session}`);
      const nm = node("a", "fl-sess-link");
      nm.href = `#/s/${encodeURIComponent(s.session)}`;
      nm.appendChild(node("strong", null, s.session));
      row.appendChild(nm);
      row.appendChild(node("span", `fl-chip fl-sess-${s.status}`, s.root ? `${s.status} · 루트` : s.status));
      // claunch-9xahu: a session the fleet made after the launch.
      if (s.late) row.appendChild(node("span", "fl-chip fl-sess-late", "나중에 생성"));
      const cur = (s.runs || []).flatMap(r => r.current || []);
      row.appendChild(node("span", "fl-muted", cur.length ? `지금: ${cur.join(" · ")}` : (s.known ? "진행 중인 런 없음" : "세션 기록 없음")));
      box.appendChild(row);
    }
    return box;
  }

  /* The delegated workers (claunch-rlta1): one row per worker the
     scheduler's delegation made, its class, the scopes it holds, and the
     reap press -- disabled with the reason when it holds an open scope. No
     add button: workers are the scheduler's to make under the cap (the
     user's decision th-cfea91). */
  /* claunch-einu7 item 2a: a worker whose result is in and waits for the
     scheduler's merge is 「병합 대기」 -- "진행 중" said the opposite. */
  const WORKER_CLASS = { idle: "idle · 배정 가능", active: "진행 중",
    merging: "병합 대기", parked: "결정 대기·hold 범위를 쥠" };

  function workersBlock(W, actions, ctx) {
    const box = node("section", "fl-st-block");
    box.setAttribute("aria-label", "워커");
    box.appendChild(node("h3", "fl-step", "워커"));
    // claunch-q2f9b: the cap line stands on its own -- with the reason when
    // there is no cap -- and the concurrency is the next line.
    // claunch-einu7 item 2c: when a launch has no delegation the cap line
    // says so, and the per-worker 「위임 없음」 chip said the same thing a
    // second time. The line keeps it; the chip is gone.
    const room = W.over ? `여유 0(초과 ${W.over})` : `여유 ${W.room ?? "-"}`;
    const capLine = (W.delegations || []).length
      ? `워커 상한 ${W.max} · 살아 있음 ${W.live} · ${room}`
      : `워커 상한: 없음(위임 없음) — ${W.why || "이 launch 에는 위임이 없어 새 워커는 모두 승인 카드"}`;
    const cl = node("p", W.over ? "fl-st-alert" : "fl-muted", capLine);
    cl.setAttribute("aria-label", "워커 상한");
    box.appendChild(cl);
    box.appendChild(node("p", "fl-muted", `동시 진행 ${W.concurrency ?? "-"}`));
    const reaps = (actions || []).filter(a => a.verb === "reap");
    for (const w of W.rows || []) {
      const row = node("div", "fl-st-session");
      row.setAttribute("aria-label", `워커 ${w.session}`);
      row.appendChild(node("strong", null, w.session));
      row.appendChild(node("span", `fl-chip fl-worker-${w["class"]}`, WORKER_CLASS[w["class"]] || w["class"]));
      // claunch-einu7 item 2c: with no delegation at all the cap line above
      // already says 「위임 없음」 for the whole block, so the row chip would
      // say it once per worker. It stays only where it says something the
      // cap line does not: this worker is not one of a delegation that exists.
      if (w.delegated === false && (W.delegations || []).length)
        row.appendChild(node("span", "fl-chip fl-worker-undelegated", "위임 없음"));
      row.appendChild(node("span", "fl-muted", (w.scopes || []).length ? `범위 ${w.scopes.join(", ")}` : "범위 없음"));
      const reap = reaps.find(a => a.target === w.group);
      if (reap) {
        const off = !reap.available || !w.reapable || !!ctx.busy;
        const b = button(ctx.busy === reap.id ? `${reap.label}…` : reap.label,
          () => ctx.press(reap, { session: w.session }), "fl-action", off);
        b.setAttribute("aria-label", `정리 ${w.session}`);
        b.title = w.reapable ? (reap.help || "") : (w.why || reap.why || "");
        row.appendChild(b);
        if (!w.reapable && w.why) row.appendChild(node("span", "fl-muted", w.why));
      }
      box.appendChild(row);
    }
    if (!(W.rows || []).length) box.appendChild(node("p", "fl-muted", "워커 없음 — fleet 에 살아 있는 워커 세션이 없다"));
    return box;
  }

  function actionBar(actions, ctx) {
    const box = node("section", "fl-st-block");
    box.setAttribute("aria-label", "동작");
    box.appendChild(node("h3", "fl-step", "동작"));
    const bar = node("div", "fl-row");
    for (const a of actions || []) {
      if (a.verb === "reap") continue;  // pressed from its worker row (workersBlock)
      const b = button(ctx.busy === a.id ? `${a.label}…` : a.label, () => ctx.press(a), "fl-action",
        !a.available || !!ctx.busy);
      b.setAttribute("aria-label", `동작 ${a.id}`);
      b.title = a.available ? (a.help || "") : (a.why || "");
      bar.appendChild(b);
      if (!a.available && a.why) bar.appendChild(node("span", "fl-muted", a.why));
    }
    box.appendChild(bar);
    if (ctx.notice) box.appendChild(node("p", "wt-notice", ctx.notice));
    return box;
  }

  // ------------------------------------------------------- human steps
  /* A person's step of the launch (claunch-f92qg) -- today the milestone's
     「한 판 확인」: the record GET /api/fleet/launches/{id}/human-steps
     answers (the MCP tools read the same one), drawn as one card. The
     approval is bound to the HEADs the card shows: the press sends them and
     the server refuses (409, with the new HEADs) when either moved. The
     merge is the scheduler's land, so after a press the card says
     「승인됨 · 병합 대기」 until the board records CONFIRM LANDED. `HS` keeps
     each card's notice, busy flag and problem text across the redraws. */
  const HS = { notice: {}, busy: "", text: {} };
  const STEP_STATE = {
    awaiting: "확인 대기", approved: "승인됨 · 병합 대기", landed: "병합됨",
    "land-failed": "LAND FAILED", "closed-unapproved": "승인 기록 없음",
    "scopes-open": "범위 진행 중", "not-requested": "확인 요청 전", unreadable: "읽지 못함",
  };
  const sha12 = (sha) => short(sha) || "-";

  function approveLabel(step) {
    return step.landing_mode === "pr" ? "확인 완료 · master 반영 승인 (PR)"
      : "확인 완료 · 로컬 master 반영 승인";
  }

  async function stepPress(launchId, step, verb, ctx) {
    const base = `/api/fleet/launches/${encodeURIComponent(launchId)}/human-steps/${encodeURIComponent(step.check)}`;
    const has = typeof confirm === "function";
    let body;
    if (verb === "approve") {
      const q = `${approveLabel(step)}\n통합 ${step.integration_branch} @ ${sha12(step.integration_head)}\nmaster @ ${sha12(step.master_head)}\n${step.effect}\n\n이 HEAD 에서 확인을 마쳤고 반영을 승인할까?`;
      if (has && !confirm(q)) return;
      const notRun = step.build.state !== "passed";
      if (notRun && has && !confirm(`엔진 빌드 결과가 없다 (${step.build.line || "build not run"}).\n빌드 없이 승인할까?`)) return;
      body = { head: step.integration_head, master: step.master_head, build_not_run_ok: notRun };
    } else {
      const text = (HS.text[step.id] || "").trim();
      if (!text) { HS.notice[step.id] = "문제 내용을 적는다"; ctx.rerender(); return; }
      if (has && !confirm(`문제를 남긴다 — 후속 범위를 만들고 「한 판 확인」이 그것을 기다린다.\n\n${text}`)) return;
      body = { text };
    }
    HS.busy = step.id; HS.notice[step.id] = ""; ctx.rerender();
    const got = await call(`${base}/${verb}`, "POST", body);
    HS.busy = "";
    if (got.ok) {
      HS.notice[step.id] = verb === "approve"
        ? (got.body.again ? `이미 승인됨 (${got.body.approval})` : `승인됨 (${got.body.approval}) — 스케줄러의 병합을 기다린다`)
        : `후속 범위 ${got.body.scope} 를 만들었다`;
      if (verb === "problem") HS.text[step.id] = "";
    } else if (got.body.stale) {
      const c = got.body.current || {};
      HS.notice[step.id] = `HEAD 가 움직였다 — 통합 ${sha12(c.integration_head)} · master ${sha12(c.master_head)}. 다시 확인해 주세요`;
    } else {
      HS.notice[step.id] = got.body.error || `HTTP ${got.status}`;
    }
    await ctx.refresh();
  }

  function humanStepCard(step, launchId, ctx) {
    const box = node("section", "fl-st-block fl-hstep");
    if (step.check) box.id = `fl-hstep-${step.check}`;
    box.setAttribute("aria-label", `사람 단계 ${step.check || step.kind}`);
    const head = node("div", "fl-row");
    head.appendChild(node("h3", "fl-step", `「한 판 확인」 ${step.check || ""}`));
    head.appendChild(node("span", `fl-chip fl-hs-${step.state}`, STEP_STATE[step.state] || step.state));
    box.appendChild(head);
    if (step.error) { box.appendChild(node("p", "wt-error", step.error)); return box; }
    const facts = node("div", "fl-hs-facts");
    const fact = (k, v) => { const r = node("div", "fl-hs-fact"); r.appendChild(node("span", "fl-muted", k)); r.appendChild(node("code", null, v)); facts.appendChild(r); };
    fact("마일스톤", `${step.milestone || step.spec} (${step.epic})`);
    fact("통합 브랜치", `${step.integration_branch} @ ${sha12(step.integration_head)}`);
    fact("master", `${step.base_branch} @ ${sha12(step.master_head)}`);
    if (step.requested_head && step.request_stale)
      fact("요청 HEAD", `${sha12(step.requested_head)} (이후 통합 HEAD 가 움직였다)`);
    fact("범위", `닫힘 ${step.scopes.closed.length}/${step.scopes.total}` +
      (step.scopes.split.length ? ` · 분할 ${step.scopes.split.join(", ")}` : "") +
      (step.scopes.open.length ? ` · 열림 ${step.scopes.open.join(", ")}` : ""));
    fact("빌드", step.build.state === "passed" ? step.build.line
      : step.build.state === "stale" ? `요청 HEAD 의 결과(지금 HEAD 의 것이 아니다) — ${step.build.line || "기록 없음"}`
      : `실행 안 됨 — ${step.build.line || "기록 없음"}`);
    fact("반영 방식", `${step.landing_mode} — ${step.effect}`);
    box.appendChild(facts);
    if (step.heads_error) box.appendChild(node("p", "wt-error", `HEAD 를 읽지 못했다: ${step.heads_error}`));
    const ck = step.clerk || {};
    if ((ck.scopes || []).length) {
      const ul = node("ul", "fl-hs-items fl-clerk");
      ul.appendChild(node("li", "fl-muted", `서기 확인 기록 (판 r${ck.plan_revision})`));
      for (const row of ck.scopes) ul.appendChild(node("li", null, `${row.frame}: ${row.text}`));
      box.appendChild(ul);
    } else if (ck.state && ck.state !== "ok") {
      box.appendChild(node("p", "wt-error",
        `서기 확인 기록을 읽지 못했다(${ck.state}) — 기록 없이 승인하게 된다.`));
    }
    if ((step.items || []).length) {
      const ul = node("ul", "fl-hs-items");
      for (const it of step.items) ul.appendChild(node("li", null, it));
      box.appendChild(ul);
    }
    const ap = step.approval;
    if (step.state === "landed")
      box.appendChild(node("p", "fl-hs-result", `병합됨 ${step.result.landed}` + (ap ? ` (승인 ${ap.id})` : "")));
    else if (step.state === "land-failed")
      box.appendChild(node("p", "wt-error", `LAND FAILED (승인 ${ap.id}): ${step.result.failed}`));
    else if (step.state === "approved")
      box.appendChild(node("p", "fl-hs-result", `승인됨 · 병합 대기 — 승인 ${ap.id}, ${ap.by}`));
    else if (step.state === "closed-unapproved")
      box.appendChild(node("p", "wt-error", "확인 chore 가 승인 기록 없이 닫혔다 — 병합하지 않았다. 확인했다면 아래에서 승인한다."));
    else if (step.request_stale)
      box.appendChild(node("p", "wt-error", `확인 요청 뒤 통합 HEAD 가 ${sha12(step.integration_head)} 로 움직였다 — 새 HEAD 의 빌드와 확인 요청을 기다린다. 승인할 수 없다.`));
    if (step.stale && ap)
      box.appendChild(node("p", "wt-error", `승인(${ap.id}) 뒤 HEAD 가 움직였다 — 통합 ${sha12(step.integration_head)} · master ${sha12(step.master_head)}. 다시 확인해 주세요`));
    const canAct = ["awaiting", "closed-unapproved"].includes(step.state) && !step.heads_error;
    if (canAct || step.state === "land-failed" || step.state === "approved") {
      const bar = node("div", "fl-row");
      const busy = HS.busy === step.id;
      if (canAct) {
        const b = button(busy ? `${approveLabel(step)}…` : approveLabel(step),
          () => stepPress(launchId, step, "approve", ctx), "fl-action fl-hs-approve", busy);
        b.setAttribute("aria-label", "확인 완료 승인");
        bar.appendChild(b);
        if (step.build.state !== "passed")
          bar.appendChild(node("span", "fl-hs-warn", "⚠ 엔진 빌드가 돌지 않았다 — 승인 때 한 번 더 묻는다"));
      }
      const ta = node("textarea", "fl-hs-text");
      ta.setAttribute("aria-label", "문제 내용");
      ta.placeholder = "문제 있음: 무엇이 잘못됐는지";
      ta.value = HS.text[step.id] || "";
      ta.oninput = () => { HS.text[step.id] = ta.value; };
      const pb = button("문제 있음", () => stepPress(launchId, step, "problem", ctx), "fl-action fl-hs-problem", busy);
      pb.setAttribute("aria-label", "문제 있음");
      box.appendChild(bar);
      const prow = node("div", "fl-row");
      prow.appendChild(ta);
      prow.appendChild(pb);
      box.appendChild(prow);
    }
    if (HS.notice[step.id]) box.appendChild(node("p", "wt-notice", HS.notice[step.id]));
    return box;
  }

  // ------------------------------------------------------ progress bar
  /* The milestone's progress (claunch-t9sda): four cells -- 설계 and 구현
     from gds6's milestone-progress (gds6-8mndu CONTRACT v1), 착지 and 확인
     from the board -- each with its count and the screen it comes from, and
     the one thing holding the milestone with whose turn it is. When gds6
     does not answer, its two cells say why (no answer, token refused) and
     the board's two are drawn regardless. Reads only: nothing here presses. */
  const TURN_LABEL = { human: "사람 차례", agent: "에이전트 차례" };

  function goTo(link) {
    if (!link) return;
    if (link.startsWith("#fl-hstep-")) {
      const el = document.getElementById(link.slice(1));
      if (el) {
        if (typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "center" });
        el.classList.add("fl-flash");
        setTimeout(() => el.classList.remove("fl-flash"), 1500);
      }
      return;
    }
    location.hash = link;
  }

  function linkTo(text, link, cls) {
    if (!link) return node("span", cls, text);
    const a = node("a", cls, text);
    a.href = link;
    if (/^https?:/.test(link)) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
    else if (link.startsWith("#fl-hstep-")) a.addEventListener("click", ev => { ev.preventDefault(); goTo(link); });
    return a;
  }

  function progressCell(c) {
    const cell = node("div", `fl-pg-cell fl-pg-${c.state}`);
    cell.dataset.key = c.key;
    cell.dataset.state = c.state;
    cell.setAttribute("aria-label", `진행률 ${c.label}`);
    /* claunch-qy01e: what the cell counts, as a one-sentence tooltip; an
       answer without it (an older daemon) draws no title. */
    if (c.title) cell.title = c.title;
    const known = c.done !== null && c.done !== undefined && c.total !== null && c.total !== undefined;
    const pct = known && c.total > 0 ? Math.round((100 * c.done) / c.total) : 0;
    const head = node("div", "fl-pg-head");
    head.appendChild(node("strong", null, c.label));
    head.appendChild(linkTo(known ? `${c.done}/${c.total}${c.unit ? ` ${c.unit}` : ""}` : (c.note || "—"), c.link, "fl-pg-count"));
    cell.appendChild(head);
    const track = node("div", "fl-pg-track");
    const fill = node("div", "fl-pg-fill");
    fill.style.width = `${pct}%`;
    track.appendChild(fill);
    track.setAttribute("role", "progressbar");
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", "100");
    track.setAttribute("aria-valuenow", String(pct));
    cell.appendChild(track);
    const line = [known && c.note ? c.note : "", c.sub || ""].filter(Boolean).join(" · ");
    if (line) cell.appendChild(node("span", "fl-muted fl-pg-sub", line));
    return cell;
  }

  /* One blocker line (claunch-einu7): the turn chip, the message with its
     link, and the scopes it names -- each as its board issue and (with a
     public address) its gds6 frame, so a failed run is one press from the
     line that names it. */
  function blockerLine(b, label, cls) {
    const why = node("p", `fl-pg-blocker${b ? ` fl-turn-${b.turn}` : ""}${cls ? ` ${cls}` : ""}`);
    why.setAttribute("aria-label", label);
    if (!b) { why.textContent = "막힌 것 없음"; return why; }
    why.dataset.code = b.code;
    why.appendChild(node("span", `fl-chip fl-turn-chip`, `${TURN_LABEL[b.turn] || b.turn}${b.who && b.turn === "agent" ? ` · ${b.who}` : ""}`));
    why.appendChild(linkTo(` ${b.message}`, b.link, "fl-pg-why"));
    /* claunch-9xahu: each scope the blocker names, as its board issue and
       (with a public address) its gds6 frame. */
    if ((b.scopes || []).length) {
      const list = node("span", "fl-pg-scopes");
      list.setAttribute("aria-label", "막힌 범위");
      for (const sc of b.scopes) {
        list.appendChild(document.createTextNode(" "));
        list.appendChild(linkTo(sc.id, sc.link, "fl-pg-scope"));
        if (sc.frame_link) list.appendChild(linkTo("(frame)", sc.frame_link, "fl-pg-scope-frame"));
      }
      why.appendChild(list);
    }
    return why;
  }

  function progressBlock(pg) {
    const box = node("section", "fl-st-block fl-progress");
    box.setAttribute("aria-label", "마일스톤 진행률");
    box.appendChild(node("h3", "fl-step", `진행률${pg.milestone ? ` — ${pg.milestone}` : ""}`));
    const bar = node("div", "fl-pg-bar");
    for (const c of pg.cells || []) bar.appendChild(progressCell(c));
    box.appendChild(bar);
    box.appendChild(blockerLine(pg.blocker, "막힌 이유"));
    /* claunch-einu7 item 2b: the scope blocker behind gds6's own is drawn
       too ("뒤에 막힌 것"), rather than hidden by it -- a run_failed line
       and the landing_wait it stands in front of are both true at once. */
    for (const b of pg.blocker && pg.blocker.also || [])
      box.appendChild(blockerLine(b, "뒤에 막힌 것", "fl-pg-blocker-also"));
    return box;
  }

  // ------------------------------------------------------- to press
  /* 「누를 것 N건」 (claunch-t9sda): what a person must press for this
     launch, gathered at the top -- the dashboard's waiting spawn and kill
     requests and run gates (questions, picks, loop limits, move requests)
     of this launch's sessions, and the launch's play check while it waits
     on a person. Each item goes to its card (the notice panel's row; the
     play check card on this screen); none is pressed from here. The gate
     records are the page's own (app.js gatePending), so a page without them
     (the reduced harnesses) lists the play check only. */
  const PRESS_KINDS = { spawn: "spawn 승인", kill: "kill 승인", ask: "런 게이트" };
  const ASK_WORD = { loop_limit: "연장", visit_limit: "연장", ask: "답", choose: "선택", move: "이동 요청",
    halt: "멈춤 해제", acceptance: "수락 확인", "plan-wait": "계획 결정", "closure-wait": "계획 마무리" };
  const STEP_WAITS = ["awaiting", "closed-unapproved", "land-failed"];

  function pressables(S) {
    const names = new Set((S.sessions || []).map(s => s.session));
    for (const n of (S.launch || {}).sessions || []) names.add(n);
    const out = [];
    for (const st of S.human_steps || []) {
      if (!STEP_WAITS.includes(st.state)) continue;
      out.push({ kind: "check", id: st.check, label: `「한 판 확인」 ${STEP_STATE[st.state] || st.state}`,
        who: st.milestone || st.spec || "", go: () => goTo(`#fl-hstep-${st.check}`) });
    }
    const pending = typeof globalThis.FleetGates === "function" ? globalThis.FleetGates() : {};
    for (const type of Object.keys(PRESS_KINDS)) {
      for (const rec of pending[type] || []) {
        const mine = names.has(rec.session) || (type === "kill" && names.has(rec.target));
        if (!mine) continue;
        const what = type === "ask" ? (ASK_WORD[rec.kind] || "게이트") + (rec.label ? `: ${rec.label}` : "")
          : type === "kill" ? `${rec.target || "?"} 종료` : (rec.target || rec.handle || "새 세션");
        out.push({ kind: type, id: String(rec.id), label: `${PRESS_KINDS[type]} — ${what}`, who: rec.session || "",
          go: () => typeof globalThis.gateGoTo === "function" && globalThis.gateGoTo(type, String(rec.id)) });
      }
    }
    return out;
  }

  function pressBlock(S) {
    const items = pressables(S);
    const box = node("section", `fl-st-block fl-press${items.length ? " fl-press-on" : ""}`);
    box.setAttribute("aria-label", "누를 것");
    box.dataset.count = String(items.length);
    box.appendChild(node("h3", "fl-step", items.length ? `누를 것 ${items.length}건` : "누를 것 없음"));
    if (!items.length) return box;
    const ul = node("ul", "fl-press-list");
    for (const it of items) {
      const li = node("li", "fl-press-item");
      li.dataset.kind = it.kind;
      li.dataset.id = it.id;
      const b = button(it.label, it.go, "fl-press-go");
      b.setAttribute("aria-label", `카드로: ${it.label}`);
      li.appendChild(b);
      if (it.who) li.appendChild(node("span", "fl-muted", ` ${it.who}`));
      ul.appendChild(li);
    }
    box.appendChild(ul);
    return box;
  }

  /* A launch's status as one column (claunch-zjbjs): the head, the
     milestone's scopes, the planner panel, the sessions and the actions.
     The #/fleet status tab and the session's Fleet pane both draw it, so
     the two cannot drift. `ctx`: { press(a), refresh(), busy, notice, me }. */
  function statusView(S, ctx) {
    const out = [];
    const L = S.launch || {};
    if (S.milestone) out.push(pressBlock(S));
    const head = node("div", "fl-row");
    head.appendChild(node("h3", "fl-step", `${L.preset} · ${L.id}`));
    head.appendChild(button("새로 읽기", () => ctx.refresh(), "fl-refresh"));
    out.push(head);
    out.push(node("p", "fl-muted", `${L.at} · mesh ${L.mesh || "-"} · workspace ${L.workspace || "-"} · 읽은 시각 ${S.at}`));
    if (!S.preset_found) out.push(node("p", "wt-error", `프리셋 ${L.preset}이 없다 — 선언된 현황을 그릴 수 없다`));
    if (S.progress) out.push(progressBlock(S.progress));
    for (const step of S.human_steps || [])
      out.push(humanStepCard(step, L.id, { refresh: ctx.refresh, rerender: ctx.rerender || (() => {}) }));
    if (S.milestone) out.push(scopeTable(S.milestone, ctx.me || "", S.planner));
    if (S.planner) out.push(plannerPanel(S.planner));
    if (S.workers) out.push(workersBlock(S.workers, S.actions, ctx));
    out.push(sessionList(S.sessions));
    if ((S.actions || []).length) out.push(actionBar(S.actions, ctx));
    return out;
  }

  function statusTab() {
    statusPoll();
    if (ST.launches === null) { loadLaunches(); return node("p", "fl-muted", "읽는 중…"); }
    const page = node("div", "fl-status-page");
    page.appendChild(queueBlock());
    const grid = node("div", "fl-grid fl-grid-status");
    page.appendChild(grid);
    const list = node("section", "fl-panel");
    list.appendChild(node("h3", "fl-step", "실행 기록"));
    if (!ST.launches.length) list.appendChild(node("p", "fl-muted", "기록된 실행이 없다"));
    for (const r of ST.launches) {
      const b = button("", () => pickLaunch(r.id), `fl-launch-row${r.id === ST.selected ? " fl-on" : ""}${r.ok ? "" : " fl-bad"}`);
      b.setAttribute("aria-label", `실행 기록 ${r.id}`);
      b.appendChild(node("strong", null, `${r.preset} · ${(r.inputs || {}).epic || (r.inputs || {}).spec || r.spec || ""}`));
      b.appendChild(node("span", "fl-muted", `${r.at} · ${r.mesh || "-"} · ${(r.sessions || []).join(", ") || "세션 없음"}`));
      list.appendChild(b);
    }
    grid.appendChild(list);
    const side = node("section", "fl-panel fl-status");
    side.setAttribute("aria-label", "현황");
    const S = ST.status;
    if (ST.error) side.appendChild(node("p", "wt-error", ST.error));
    if (!S) side.appendChild(node("p", "fl-muted", ST.loading ? "읽는 중…" : "실행 기록을 고른다"));
    else {
      for (const n of statusView(S, { press, refresh: () => loadStatus(), rerender: render, busy: ST.busy, notice: ST.notice }))
        side.appendChild(n);
    }
    grid.appendChild(side);
    return page;
  }

  // ------------------------------------------------------ proposal modal
  /* An agent's launch proposal (claunch-9t953), opened from its card or its
     thread message: the launch form above, on a state of its own (M) filled
     from the proposal's values, in a modal over whatever page is showing.
     The proposal's status is read from the daemon each time it opens; a
     settled one shows what happened and offers no Launch. */
  const STATUS_LABEL = { pending: "대기 중", launching: "실행 중", launched: "실행됨",
    declined: "거절됨", withdrawn: "철회됨", superseded: "새 제안으로 교체됨" };
  let modal = null;   // { S, form, back, rec }

  function freshState() {
    return { preset: "", project: "", workspace: "", mesh: "", task: "", params: {},
      profiles: {}, defaultProfile: "", name: "", prefix: "",
      shape: null, expanded: null, error: "", notice: "", log: null, busy: false,
      launching: false, showYaml: false, perMember: false, started: null,
      inputs: {}, choices: null, choicesFor: "", auto: {}, preflight: null };
  }

  /* The proposal's launch body as the form's state: what the agent named,
     the preset's defaults for the rest. */
  function stateFrom(rec) {
    const S = freshState();
    const v = rec.launch || {};
    const row = presetRow(rec.preset);
    S.preset = rec.preset;
    for (const [k, p] of Object.entries(row?.params || {})) S.params[k] = p.default;
    Object.assign(S.params, v.params || {});
    S.shape = row?.shape || null;
    for (const k of ["project", "workspace", "mesh", "task", "name", "prefix"]) S[k] = String(v[k] || "");
    S.defaultProfile = String(v.default_profile || "");
    S.profiles = { ...(v.profiles || {}) };
    for (const r of (row?.inputs || []).filter(r => r.input))
      if (typeof r.default === "string") S.inputs[r.input] = r.default;
    for (const [k, x] of Object.entries(v.inputs || {})) S.inputs[k] = String(x ?? "");
    // A proposal made before claunch-dwwyx names the run input (spec) where
    // the form's field is now the epic: read it under the field's name.
    for (const r of (row?.inputs || []).filter(r => r.input && r.as))
      if (S.inputs[r.as] !== undefined && !(row.inputs || []).some(x => x.input === r.as)) {
        if (!String(S.inputs[r.input] || "").trim()) S.inputs[r.input] = S.inputs[r.as];
        delete S.inputs[r.as];
      }
    const groups = new Set((row?.groups || []).map(g => g.id));
    S.perMember = Object.keys(S.profiles).some(k => !groups.has(k));
    return S;
  }

  function closeProposal() {
    if (!modal) return;
    // A proposal that could not be read has no form.
    if (modal.form) modal.form.stop();
    if (modal.back.parentNode) modal.back.parentNode.removeChild(modal.back);
    modal = null;
  }

  async function decline(rec) {
    const why = typeof prompt === "function" ? prompt("거절 이유(선택) — 제안한 세션에 전달된다", "") : "";
    if (why === null) return;
    const { ok, status, body } = await call(`/api/fleet/proposals/${encodeURIComponent(rec.id)}/decline`,
      "POST", { reason: why || "" });
    if (body.proposal) settle(body.proposal);
    if (!ok && modal) { modal.S.error = body.error || `HTTP ${status}`; drawModal(); }
  }

  /* The proposal moved (here or elsewhere): the modal shows the new status
     and the card and the thread message read it on their next pass. */
  function settle(rec) {
    if (modal && modal.rec.id === rec.id) { modal.rec = rec; modal.proposal.status = rec.status; drawModal(); }
    try { globalThis.dispatchEvent?.(new CustomEvent("claunch:fleet-proposal", { detail: rec })); }
    catch { /* no window events (harness) */ }
  }

  function drawModal() {
    if (!modal) return;
    const { rec, S, form } = modal;
    const box = node("div", "fl-modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", `Fleet 실행 제안 ${rec.id}`);
    const head = node("header", "fl-modal-head");
    const titles = node("div");
    titles.appendChild(node("span", "fl-eyebrow", "FLEET 실행 제안"));
    titles.appendChild(node("h2", null, `${rec.session || "?"}의 제안 · ${rec.preset}`));
    const facts = node("p", "fl-muted fl-proposal-facts");
    facts.textContent = `${rec.id} · ${STATUS_LABEL[rec.status] || rec.status}` +
      (rec.status === "pending" ? " · 시한 없음 — 실행하기 전에는 아무것도 만들어지지 않는다" : "");
    titles.appendChild(facts);
    head.appendChild(titles);
    head.appendChild(button("닫기", closeProposal, "fl-modal-close"));
    box.appendChild(head);
    if (rec.reason) box.appendChild(node("p", "fl-proposal-reason", `이유: ${rec.reason}`));
    if (rec.status === "launched") {
      const names = (rec.result || {}).sessions || [];
      box.appendChild(node("p", "wt-notice", `실행됨${names.length ? ` — 세션 ${names.join(", ")}` : ""}`));
    } else if (rec.status === "declined") {
      box.appendChild(node("p", "wt-notice", `거절됨${rec.decline_reason ? `: ${rec.decline_reason}` : ""}`));
    } else if (rec.status === "superseded") {
      box.appendChild(node("p", "wt-notice", `새 제안 ${rec.superseded_by}으로 교체됐다`));
    } else if (rec.status !== "pending") {
      box.appendChild(node("p", "wt-notice", STATUS_LABEL[rec.status] || rec.status));
    }
    if (rec.last_error) box.appendChild(node("pre", "wt-error fl-err", `지난 실행 실패: ${rec.last_error}`));
    if (loadError) box.appendChild(node("p", "wt-error", loadError));
    else if (!meta) box.appendChild(node("p", "fl-muted", "읽는 중…"));
    else if (!presetRow(rec.preset)) box.appendChild(node("p", "wt-error", `프리셋 ${rec.preset}이 없다`));
    else box.appendChild(form.view());
    const f = focused(modal.back);
    modal.back.replaceChildren(box);
    refocus(modal.back, f);
  }

  /* Open proposal `rid` in the modal. Resolves once it is drawn. */
  async function openProposal(rid) {
    closeProposal();
    // One modal at a time: the import result's 「제안 열기」 replaces the
    // spec modal (its job is picked up again when that modal reopens).
    closeSpec();
    const back = node("div", "fl-modal-back");
    back.onclick = ev => { if (ev.target === back) closeProposal(); };
    modal = { S: freshState(), back, rec: { id: rid, status: "", preset: "" }, proposal: null, form: null };
    const mine = modal;
    (document.body || document.documentElement).appendChild(back);
    back.replaceChildren(node("div", "fl-modal", "읽는 중…"));
    const got = await call(`/api/fleet/proposals/${encodeURIComponent(rid)}`);
    if (modal !== mine) return;
    if (!meta) await load({ quiet: true });
    if (modal !== mine) return;
    if (!got.ok) {
      back.replaceChildren(node("div", "fl-modal wt-error", got.body.error || `HTTP ${got.status}`));
      return;
    }
    const rec = got.body.proposal;
    const S = stateFrom(rec);
    const proposal = { id: rec.id, preset: rec.preset, status: rec.status };
    Object.assign(mine, { S, rec, proposal });
    mine.form = launchForm(S, drawModal, {
      proposal,
      onSettled: settle,
      actions: () => proposal.status === "pending"
        ? [button("거절", () => decline(mine.rec), "fl-decline", S.launching)] : [],
    });
    drawModal();
    if (rec.status === "pending") await mine.form.refresh();
  }

  // ------------------------------------------------ spec & epic modal
  /* 「명세 import」 and 「에픽 관리」 (claunch-ej2vw): one modal, two panes.
     The import pane is spec-page.js drawn into a box kept for the modal's
     life (its editor keeps the caret across redraws); the epic pane reads
     GET /api/fleet/epics for the chosen workspace. */
  const EP = { workspace: "", rows: null, editable: [], boardDir: "", error: "", notice: "",
    busy: "", edits: {}, seq: 0, del: {} };
  let specModal = null;   // { back, pane, host }

  function openSpec(pane = "import") {
    closeProposal();
    if (!specModal) {
      const back = node("div", "fl-modal-back fl-spec-back");
      back.onclick = ev => { if (ev.target === back) closeSpec(); };
      specModal = { back, pane, host: node("div", "spec-host") };
      (document.body || document.documentElement).appendChild(back);
      if (!meta) load({ quiet: true }).then(() => drawSpec());
    }
    specModal.pane = pane === "epics" ? "epics" : "import";
    if (specModal.pane === "epics") {
      if (!EP.workspace && L.workspace) EP.workspace = L.workspace;
      if (EP.workspace && !EP.rows && !EP.busy) { loadEpics(); return; }
    }
    drawSpec();
  }

  function closeSpec() {
    if (!specModal) return;
    globalThis.SpecPage?.stop();
    if (specModal.back.parentNode) specModal.back.parentNode.removeChild(specModal.back);
    specModal = null;
  }

  function drawSpec() {
    if (!specModal) return;
    const { back, pane, host } = specModal;
    const box = node("div", "fl-modal fl-spec-modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-label", "명세 import · 에픽 관리");
    const head = node("header", "fl-modal-head");
    const titles = node("div");
    titles.appendChild(node("span", "fl-eyebrow", "WORK SPEC"));
    titles.appendChild(node("h2", null, pane === "epics" ? "에픽 관리" : "명세 import"));
    titles.appendChild(node("p", "fl-muted", pane === "epics"
      ? "고른 workspace 보드의 열린 마일스톤 에픽이다. planner 값을 고치거나(보드에 PLANNER CHANGED 코멘트가 남는다) 에픽을 닫거나, 에픽과 하위 이슈를 삭제해 같은 이름으로 다시 import할 수 있게 한다."
      : "마일스톤 명세를 import하면 Fleet 실행 제안이 올라온다. 일반 작업 명세(spec: 1)의 import는 명세의 세션을 바로 만든다."));
    head.appendChild(titles);
    const tools = node("div", "fl-head-tools");
    const seg = node("div", "fl-seg");
    seg.appendChild(button("명세 import", () => openSpec("import"), pane === "import" ? "fl-on" : ""));
    seg.appendChild(button("에픽 관리", () => openSpec("epics"), pane === "epics" ? "fl-on" : ""));
    tools.appendChild(seg);
    tools.appendChild(button("닫기", closeSpec, "fl-modal-close"));
    head.appendChild(tools);
    box.appendChild(head);
    box.appendChild(pane === "epics" ? epicPane() : host);
    const f = focused(back);
    back.replaceChildren(box);
    refocus(back, f);
    if (pane === "import") globalThis.SpecPage?.open(host);
    else globalThis.SpecPage?.stop();
  }

  async function loadEpics(keepNotice = false) {
    const seq = ++EP.seq;
    EP.rows = null; EP.boardDir = ""; EP.error = "";
    if (!keepNotice) EP.notice = "";
    if (!EP.workspace) { EP.busy = ""; drawSpec(); return; }
    EP.busy = "list";
    drawSpec();
    const got = await call(`/api/fleet/epics?workspace=${encodeURIComponent(EP.workspace)}`);
    if (seq !== EP.seq) return;
    EP.busy = "";
    if (!got.ok) EP.error = got.body.error || `HTTP ${got.status}`;
    else {
      EP.rows = got.body.epics || [];
      EP.editable = got.body.editable || [];
      EP.boardDir = got.body.board_dir || "";
    }
    drawSpec();
  }

  function epicPane() {
    const box = node("div", "fl-epics");
    const row = node("div", "fl-epics-head");
    row.appendChild(field("Workspace", select("에픽 workspace",
      [["", "선택…"], ...catalog.workspaces.map(w => [w, w])], EP.workspace,
      v => { EP.workspace = v; EP.edits = {}; loadEpics(); })));
    row.appendChild(button(EP.busy === "list" ? "읽는 중…" : "다시 읽기", () => loadEpics(), "",
      !EP.workspace || !!EP.busy));
    box.appendChild(row);
    if (EP.boardDir) box.appendChild(node("p", "fl-muted", `보드: ${EP.boardDir}`));
    if (EP.error) box.appendChild(node("p", "wt-error", EP.error));
    if (EP.notice) box.appendChild(node("p", "wt-notice", EP.notice));
    if (!EP.workspace) {
      box.appendChild(node("p", "fl-muted", "workspace를 고르면 그 보드의 열린 마일스톤 에픽을 읽는다."));
    } else if (!EP.rows) {
      if (!EP.error) box.appendChild(node("p", "fl-muted", "읽는 중…"));
    } else if (!EP.rows.length) {
      box.appendChild(node("p", "fl-muted",
        "이 workspace의 보드에 열린 마일스톤 에픽이 없다. 「명세 import」에서 마일스톤 명세를 import하면 에픽이 생긴다."));
    } else {
      for (const r of EP.rows) box.appendChild(epicCard(r));
    }
    return box;
  }

  function epicCard(r) {
    const card = node("section", "fl-panel fl-epic-card");
    card.setAttribute("aria-label", `에픽 ${r.spec}`);
    const head = node("div", "fl-epic-head");
    head.appendChild(node("strong", null, r.spec));
    head.appendChild(node("span", "fl-muted", `${r.issue} · ${r.status} · 하위 이슈 ${r.children}개(열림 ${r.open_children}개)`
      + (r.title ? ` · ${r.title}` : "")));
    card.appendChild(head);
    if (r.planner_error) {
      card.appendChild(node("p", "wt-error", r.planner_error));
    } else {
      const edits = EP.edits[r.spec] || (EP.edits[r.spec] = {});
      const grid = node("div", "fl-epic-fields");
      for (const key of EP.editable) {
        const now = String(r.planner?.[key] ?? "");
        grid.appendChild(field(key, input(`${r.spec} ${key}`, key in edits ? edits[key] : now,
          v => { edits[key] = v; }, "기록 없음")));
      }
      card.appendChild(grid);
    }
    const act = node("div", "fl-actions");
    if (!r.planner_error) {
      act.appendChild(button(EP.busy === `planner:${r.spec}` ? "저장 중…" : "planner 저장",
        () => savePlanner(r), "fl-primary", !!EP.busy));
    }
    act.appendChild(button(EP.busy === `close:${r.spec}` ? "닫는 중…" : "에픽 닫기",
      () => closeEpic(r), "fl-danger", !!EP.busy));
    act.appendChild(button(EP.busy === `preview:${r.spec}` ? "읽는 중…" : "에픽 삭제",
      () => previewDelete(r), "fl-danger", !!EP.busy));
    card.appendChild(act);
    if (EP.del[r.spec]) card.appendChild(deletePanel(r, EP.del[r.spec]));
    return card;
  }

  /* 「에픽 삭제」: the preview the daemon answers (spec_delete.preview plus
     the Fleet state), then the typed confirmation. The page decides
     nothing: a refusal is shown as the daemon words it, and the deletion
     route checks the same reasons again. */
  async function previewDelete(r, allowOutside = false) {
    EP.busy = `preview:${r.spec}`; EP.error = ""; EP.notice = "";
    drawSpec();
    const got = await call(`/api/fleet/epics/${encodeURIComponent(r.spec)}/delete-preview`, "POST",
      { workspace: EP.workspace, allow_outside: allowOutside });
    EP.busy = "";
    if (!got.ok) { EP.error = `${r.spec}: ${got.body.error || `HTTP ${got.status}`}`; drawSpec(); return; }
    EP.del[r.spec] = { preview: got.body.preview, allowOutside, confirm: "" };
    drawSpec();
  }

  function deletePanel(r, D) {
    const p = D.preview || {};
    const box = node("div", "fl-epic-delete");
    box.setAttribute("aria-label", `${r.spec} 삭제 미리보기`);
    const st = p.by_status || {};
    box.appendChild(node("p", null,
      `external_ref가 spec:${r.spec}: 로 시작하는 이슈 ${p.count}개(에픽 포함)를 보드에서 영구 삭제한다 — `
      + `open ${st.open || 0} · in_progress ${st.in_progress || 0} · closed ${st.closed || 0}, `
      + `의존성 ${p.dependencies}개`
      + (p.dry_run && p.dry_run.would_delete != null ? ` (bd dry-run: 삭제 ${p.dry_run.would_delete}, 의존성 ${p.dry_run.would_remove_dependencies})` : "")));
    if ((p.outside || []).length) {
      box.appendChild(node("p", null, `세트 밖에서 이 이슈들에 의존하는 이슈 ${p.outside.length}개:`));
      const ul = node("ul", "fl-epic-outside");
      for (const o of p.outside) ul.appendChild(node("li", null, `${o.id} (${o.status}) ${o.title} → ${o.on.join(", ")}`));
      box.appendChild(ul);
      const lab = node("label", "fl-check");
      const cb = node("input"); cb.type = "checkbox"; cb.checked = !!D.allowOutside;
      cb.setAttribute("aria-label", `${r.spec} 세트 밖 의존 끊기`);
      cb.onchange = () => previewDelete(r, !!cb.checked);
      lab.appendChild(cb); lab.appendChild(node("span", null, "세트 밖 이슈의 의존을 끊고 삭제한다"));
      box.appendChild(lab);
    }
    const fl = p.fleet || {};
    if ((fl.proposals || []).length)
      box.appendChild(node("p", "fl-muted", `대기 중인 실행 제안 ${fl.proposals.map(x => x.id).join(", ")}은 삭제 후 거절(declined)로 정리된다.`));
    for (const why of [...(p.refusals || []).map(x => x.why), ...(fl.blocking || [])])
      box.appendChild(node("p", "wt-error", why));
    const act = node("div", "fl-actions");
    const go = button(EP.busy === `delete:${r.spec}` ? "삭제 중…" : "삭제 실행",
      () => runDelete(r), "fl-danger", true);
    const ready = () => !!p.ok && !EP.busy && D.confirm === r.spec;
    go.disabled = !ready();
    if (p.ok) {
      box.appendChild(field("확인", input(`${r.spec} 삭제 확인`, D.confirm,
        v => { D.confirm = v; go.disabled = !ready(); }, r.spec),
        `되돌릴 수 없다. 실행하려면 명세 이름 ${r.spec}을 그대로 입력한다.`));
    }
    act.appendChild(go);
    act.appendChild(button("취소", () => { delete EP.del[r.spec]; drawSpec(); }, "", !!EP.busy));
    box.appendChild(act);
    return box;
  }

  async function runDelete(r) {
    const D = EP.del[r.spec];
    if (!D || D.confirm !== r.spec) return;
    EP.busy = `delete:${r.spec}`; EP.error = ""; EP.notice = "";
    drawSpec();
    const got = await call(`/api/fleet/epics/${encodeURIComponent(r.spec)}/delete`, "POST",
      { workspace: EP.workspace, confirm: D.confirm, allow_outside: !!D.allowOutside });
    EP.busy = "";
    if (!got.ok) { EP.error = `${r.spec}: ${got.body.error || `HTTP ${got.status}`}`; drawSpec(); return; }
    delete EP.del[r.spec];
    delete EP.edits[r.spec];
    const b = got.body;
    EP.notice = `${r.spec}: 이슈 ${b.count}개를 삭제했다(기록 ${b.record})`
      + ((b.remaining || []).length ? ` — 남은 이슈 ${b.remaining.length}개: ${b.remaining.join(", ")}` : "")
      + ((b.fleet?.declined || []).length ? ` · 실행 제안 ${b.fleet.declined.join(", ")} 거절` : "")
      + ((b.fleet?.queue_ended || []).length ? ` · 대기열 ${b.fleet.queue_ended.join(", ")} 실패 처리` : "");
    await loadEpics(true);
  }

  /* The fields whose text differs from the epic's value go to
     milestone.set_planner; it refuses an empty value and a key it does not
     edit, and its refusal is shown as it says it. */
  async function savePlanner(r) {
    const set = {};
    for (const [k, v] of Object.entries(EP.edits[r.spec] || {}))
      if (v !== String(r.planner?.[k] ?? "")) set[k] = v;
    EP.error = "";
    if (!Object.keys(set).length) { EP.notice = `${r.spec}: 바뀐 값이 없다`; drawSpec(); return; }
    EP.busy = `planner:${r.spec}`; EP.notice = "";
    drawSpec();
    const got = await call(`/api/fleet/epics/${encodeURIComponent(r.spec)}/planner`, "POST",
      { workspace: EP.workspace, set });
    EP.busy = "";
    if (!got.ok) { EP.error = `${r.spec}: ${got.body.error || `HTTP ${got.status}`}`; drawSpec(); return; }
    delete EP.edits[r.spec];
    const changed = got.body.changed || [];
    EP.notice = changed.length
      ? `${r.spec}: ${changed.map(c => c.key).join(", ")} 값을 바꿨다(${got.body.epic}에 PLANNER CHANGED 코멘트)`
      : `${r.spec}: 바뀐 값이 없다`;
    await loadEpics(true);
  }

  async function closeEpic(r) {
    const open = r.open_children
      ? `\n열린 하위 이슈 ${r.open_children}개는 닫히지 않고 그대로 남는다.` : "";
    if (!confirm(`에픽 ${r.issue}(${r.spec})을 닫는다.${open}\n닫은 에픽은 이 목록과 Fleet 실행 탭의 에픽 후보에서 빠진다.`)) return;
    EP.busy = `close:${r.spec}`; EP.error = ""; EP.notice = "";
    drawSpec();
    const got = await call(`/api/fleet/epics/${encodeURIComponent(r.spec)}/close`, "POST",
      { workspace: EP.workspace });
    EP.busy = "";
    if (!got.ok) { EP.error = `${r.spec}: ${got.body.error || `HTTP ${got.status}`}`; drawSpec(); return; }
    delete EP.edits[r.spec];
    EP.notice = `에픽 ${got.body.epic}(${r.spec})을 닫았다`;
    await loadEpics(true);
  }

  function open(which) {
    if (which === "presets") tab = "edit";
    else if (which === "launch") tab = "launch";
    else if (which === "status") { tab = "status"; ST.launches = null; }
    render();
    load();
  }

  function stop() {
    sequence++;
    statusStop();
    tabForm.stop();
    E.busy = false;
    if (timer !== null && typeof clearTimeout === "function") clearTimeout(timer);
    timer = null;
  }

  return { open, stop, openProposal, openSpec, closeSpec, statusView, pressAction, _state: () => ({ L, E, tab, M: modal && modal.S, ST, EP, specPane: specModal && specModal.pane }), _refresh: () => tabForm.refresh(),
    _status: () => loadStatus({ quiet: true }) };
})();
