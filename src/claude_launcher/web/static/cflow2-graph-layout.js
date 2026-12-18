/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js.

   The cflow v2 chart's node descriptions (cflow2NodeText, cflow2NodeBits)
   and its graph view's geometry: which containers are open
   (cflow2GraphOpen) and where every box and edge goes (cflow2GraphLayout).
   app.js keeps the SVG markup and the view's controls. */

/* One node's line in the tree, without the role prefix. A timeout whose
   seconds names a start input (seconds_input, claunch-jzqu7.2) shows that
   reference, read at the node's entry, without a unit. */
function cflow2NodeText(n) {
  const t = n.type;
  let text;
  if (t === "task") text = n.title && n.title !== n.label
    ? `${n.label || n.id} — ${n.title}` : (n.label || n.title || n.id);
  else if (t === "loop") {
    text = `${n.mode || "loop"} (max ${n.max ?? "?"})`;
    if (n.guard) text += ` ${n.guard}`;
    if (n.items) text += ` in ${n.items}${n.parallel ? " concurrent" : ""}`;
  } else if (t === "choose") text = `choose (${n.chooser || "agent"})`;
  else if (t === "concurrent") text = `concurrent settle=${n.settle || "all"}`;
  else if (t === "group") text = `group${n.name ? " " + n.name : ""} settle=${n.settle || "all"}`;
  else if (t === "scope") text = `call ${n.proc || "?"}`;
  // engine calls (docs/cflow-v2.md 2.17)
  else if (t === "invoke") text = `invoke ${n.procedure || "?"}${n.async ? " async " + n.async : ""}`;
  else if (t === "await") text = `await ${(n.of || []).join(", ")} settle=${n.settle || "allSettled"}`;
  else if (t === "wait") text = `wait ${n.describe || ""}`.trim();
  else if (t === "timeout") text = `timeout ${n.seconds_input ? n.seconds : n.seconds + "s"}`;
  else if (t === "control") text = `${n.op || "control"}${n.outcome ? " " + n.outcome : ""}`;
  else text = t;
  if (t !== "task" && n.label) text += ` [${n.label}]`;
  if ((n.executor || []).length && !(n.executor.length === 1 && n.executor[0] === "inline")) {
    text += ` ⇢ ${n.executor.join("/")}`;
  }
  return text;
}

/* A node drawn in parts (cflow2TreeInto): `head` is what it is called or
   does, `sub` the detail beside it, `executor` where it runs when that is
   not inline. cflow2NodeText above is the same node as one line (tooltips). */
function cflow2NodeBits(n) {
  const t = n.type;
  let head = n.label || "", sub = "";
  if (t === "task") {
    head = n.label || n.title || n.id;
    sub = n.title && n.title !== head ? n.title : "";
  } else if (t === "loop") {
    sub = [`${n.mode || "loop"} ≤ ${n.max ?? "?"}`, n.guard || "",
           n.items ? `in ${n.items}${n.parallel ? " (concurrent)" : ""}` : ""].filter(Boolean).join(" · ");
  } else if (t === "choose") sub = `by ${n.chooser || "agent"}`;
  else if (t === "concurrent") sub = `settle ${n.settle || "all"}`;
  else if (t === "group") { head = head || n.name || ""; sub = `settle ${n.settle || "all"}`; }
  else if (t === "scope") { head = n.proc || "?"; sub = n.label && n.label !== n.proc ? n.label : ""; }
  else if (t === "invoke") {
    head = head || `invoke ${n.procedure || "?"}`;
    sub = [n.mode && n.mode !== "auto" ? n.mode : "", n.async ? `async ${n.async}` : ""].filter(Boolean).join(" · ");
  } else if (t === "await") {
    head = head || "await";
    sub = `${(n.of || []).join(", ")} · settle ${n.settle || "allSettled"}`;
  }
  else if (t === "wait") sub = n.describe || "";
  else if (t === "timeout") sub = `${n.seconds_input ? n.seconds : n.seconds + "s"}`;
  else if (t === "control") head = `${n.op || "control"}${n.outcome ? " " + n.outcome : ""}`;
  const ex = n.executor || [];
  return { head, sub,
           executor: ex.length && !(ex.length === 1 && ex[0] === "inline") ? ex.join("/") : "" };
}

const CF2G_NODE_W = 200;   // one box
const CF2G_NODE_H = 44;
const CF2G_GAP = 32;       // between siblings that run in order
const CF2G_LANE = 18;      // between branches that run at once
const CF2G_PAD = 12;       // a frame's inner margin
const CF2G_HEAD = 30;      // a frame's title band, two lines
const CF2G_CHIP = 16;      // a branch group's caption row
const CF2G_RAIL = 14;      // a branch group's fork and join rails
const CF2G_EDGE = 8;       // the room each rail asks for
const CF2G_MARGIN = 14;    // around the whole drawing
const CF2G_GUTTER = 6;     // where a shared-body reference runs
const CF2G_HANDLE = 16;    // a plain run's band, where its fold control sits
/* The engine completes these from their children; every other type is drawn
   as one box. A box that still has children (`on` outcomes) stacks them. */
const CF2G_ATOMIC = new Set(["task", "wait", "control", "invoke", "await"]);
/* Containers whose children are alternatives or concurrent branches. */
const CF2G_BRANCHES = new Set(["concurrent", "group", "cond", "choose", "try", "timeout"]);
/* How much of the definition the graph draws, as a sub group inside the graph
   view (claunch-g6uma.2.1, thread th-e39112). `Simplified` stands on its own:
   it answers WHERE THE RUN IS and nothing else — the path down to every live
   instance and to the selection, with every other block folded. The levels
   answer how much BLOCK DETAIL is drawn, on a slider of CF2G_LEVELS steps, and
   every kind of block body counts one layer: a loop's, a `call` procedure's, a
   branch's, the same (the person's rule). The steps are not fixed depths —
   the program reads the chart's own block depth when it draws and spreads it
   over the slider (`cflow2GraphCut`), so a deep workflow and a shallow one
   both use the whole slider. The last step opens everything, which is what the
   row's old standalone `All` button drew. A level that leaves a step of the
   run out says so under the picture, with a press that goes to Simplified, so
   neither answer hides anything; what a level folds is reported there too
   (`layout.folded`). */
const CF2G_LEVELS = 10;

/* `lv7` -> 7, the retired `all` -> the last step, anything else -> 0 (Simplified) */
function cflow2GraphLevelOf(preset) {
  if (preset === "all") return CF2G_LEVELS;
  const m = /^lv(\d+)$/.exec(String(preset == null ? "" : preset));
  if (!m) return 0;
  const n = Number(m[1]);
  return n >= 1 && n <= CF2G_LEVELS ? n : 0;
}
/* How deep a step opens, decided when the chart is drawn rather than pinned to
   a number of layers: the chart's own block depth is spread over the slider,
   and the last step opens everything. A chart with no block body to spread has
   nothing to hide, so every step of it is the whole picture. */
function cflow2GraphCut(level, deepest) {
  if (level >= CF2G_LEVELS || !deepest) return Infinity;
  return Math.max(1, Math.round((level * deepest) / CF2G_LEVELS));
}

/* One line, at most `max` characters: an SVG <text> collapses whitespace but
   a newline would still push the rest of a label out of its box. */
function cflow2GraphClip(s, max) {
  s = String(s == null ? "" : s).replace(/\s+/g, " ").trim();
  return s.length > max ? s.slice(0, Math.max(1, max - 1)) + "…" : s;
}

function cflow2GraphLoopText(n) {
  const parts = [`↻ ${n.mode || "loop"}`];
  if (n.max != null) parts.push(`≤ ${n.max}`);
  if (n.guard) parts.push(cflow2GraphClip(n.guard, 48));
  else if (n.items) parts.push(`in ${cflow2GraphClip(n.items, 28)}` + (n.parallel ? " ×concurrent" : ""));
  return parts.join(" ");
}

function cflow2GraphChip(n) {
  const t = n.type;
  if (t === "concurrent") return `∥ concurrent · settle ${n.settle || "all"}`;
  if (t === "group") return `⧉ group${n.name ? " " + n.name : ""} · settle ${n.settle || "all"}`;
  if (t === "choose") return `◇ choose · by ${n.chooser || "agent"}`;
  if (t === "cond") return "? cond · one branch runs";
  if (t === "try") return "⚑ try · a catch joins after the body";
  if (t === "timeout") return `⏱ timeout ${n.seconds_input ? n.seconds : n.seconds + "s"} · else after the wait`;
  return t;
}

/* An id-free signature of one subtree. Two call sites of a procedure compile
   the same body text into different node ids, so this is what tells "the
   same body" apart from "the same procedure called with different blocks" —
   a block parameter is compiled at its call site, and its shape travels
   here. */
function cflow2GraphSig(chart, id, memo, path) {
  memo = memo || {};
  path = path || new Set();
  if (memo[id] !== undefined) return memo[id];
  if (path.has(id)) return "";
  const nodes = (chart && chart.nodes) || {};
  const n = nodes[id];
  if (!n) return "";
  const next = new Set(path);
  next.add(id);
  const parts = [n.type || "", n.label || "", n.title || "", n.proc || "",
                 (n.executor || []).join("/"), (n.roles || []).join(",")];
  for (const c of n.children || []) parts.push(cflow2GraphSig(chart, c, memo, next));
  memo[id] = parts.join(";");
  return memo[id];
}

/* Where a `call` is written: the step's own name, taken from the node id the
   frontend built (`<site>.call`). The call site is what tells two calls of
   one procedure apart — the parameters they differ by are props on the scope
   node, and the body is the same text either way. */
function cflow2GraphSite(id) {
  const parts = String(id == null ? "" : id).split("/").filter(Boolean);
  const tail = (parts.pop() || String(id == null ? "" : id) || "").replace(/\.call$/, "");
  if (!tail) return "";
  /* A bare `0` or `1.2` is a position, not a name: keep one segment of
     context so two call sites never read alike. */
  return /^[0-9.]+$/.test(tail) && parts.length ? `${parts.pop()}/${tail}` : tail;
}

/* Which `call` sites are one body: procedure name plus compiled shape. Which
   of them draws the body is the layout's call, not this one's — a group is
   owned by the first site that is actually on screen (see the drawn set
   below). `first` is only the chart-order first, which is what groups are
   keyed by so the site list survives a re-layout. */
function cflow2GraphProcs(chart) {
  const nodes = (chart && chart.nodes) || {};
  const order = [], seen = new Set();
  const walk = (id) => {
    if (!id || seen.has(id) || !nodes[id]) return;
    seen.add(id);
    order.push(id);
    for (const c of nodes[id].children || []) walk(c);
  };
  walk(chart && chart.root);
  for (const id of Object.keys(nodes)) walk(id);
  const memo = {}, groups = new Map();
  for (const id of order) {
    const n = nodes[id];
    if (!n || n.type !== "scope") continue;
    const body = (n.children || []).find((c) => nodes[c]);
    const key = `${n.proc || "?"}@${body ? cflow2GraphSig(chart, body, memo) : ""}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(id);
  }
  const first = new Map(), sites = new Map(), key = new Map();
  for (const [k, ids] of groups) {
    sites.set(ids[0], ids);
    for (const id of ids) { first.set(id, ids[0]); key.set(id, k); }
  }
  return { first, sites, order, groups, key };
}

/* Which containers the graph draws open. `Simplified` follows the run: the
   path down to every live or awaiting instance and to the selection is open,
   and every other container is folded. The levels answer the other question —
   how much of the structure is drawn — and open the same layers whatever the
   run is doing: a step opens every container whose body sits above its cut,
   and a block body is a loop's, a `call` procedure's or a branch's alike
   (the person's rule in thread th-e39112). The cut comes from the chart
   (`cflow2GraphCut`), and the last step opens every container — the picture
   the row's old standalone `All` drew. A container below the cut is still on
   the picture as one folded line, so the outline above the fold is drawn at
   every step. The person's own folds (`overrides`: id -> open) are laid on
   top of that, and picking a preset again starts the chart over from the
   preset. Pure. */
function cflow2GraphOpen(chart, detail, selected, overrides, preset) {
  const nodes = (chart && chart.nodes) || {};
  const open = new Set();
  if (chart && chart.root && nodes[chart.root]) open.add(chart.root);
  const parent = {};
  for (const [id, n] of Object.entries(nodes)) {
    for (const c of (n && n.children) || []) {
      if (nodes[c] && parent[c] === undefined) parent[c] = id;
    }
  }
  const lift = (id) => { for (let p = parent[id]; p; p = parent[p]) open.add(p); };
  const level = cflow2GraphLevelOf(preset);
  /* Simplified follows the run, so it opens the path down to every live
     instance. A level answers the other question — how much of the structure
     is drawn — and opens the same layers whatever the run is doing; spending
     its first layers on the run's path (which on a deep chart is most of the
     picture) collapsed the low steps and Simplified into one drawing. What a
     level leaves out of the run is reported under the picture with a press
     that goes there (`cflow2GraphHidden`, `Show the run`), so the run is not
     lost silently either way. A selection is a person's own focus and is
     opened at every preset. */
  if (!level) {
    for (const i of (detail && detail.instances) || []) if (nodes[i.node]) lift(i.node);
  }
  if (selected && nodes[selected]) lift(selected);
  if (level) {
    /* how many block bodies a step sits inside, counted from the nearest root
       and from every kind of block alike — a loop, a `call` body and a branch
       are each one layer, which is the person's rule: the level treats them
       the same (thread th-e39112). A plain `seq` is a run, not a block, and
       draws no frame of its own, so it does not spend a level. A step
       reachable by two paths sits at the shallower one, so a level never folds
       a block that another path would have shown. A block at the level's depth
       is drawn as one folded line, so the shape above the fold is on the
       picture at every level. */
    const counts = (n) => !!n && (n.type === "loop" || n.type === "scope" ||
      CF2G_BRANCHES.has(n.type));
    const inside = new Map();
    const roots = [];
    if (chart && chart.root && nodes[chart.root]) roots.push(chart.root);
    else for (const id of Object.keys(nodes)) if (parent[id] === undefined) roots.push(id);
    const queue = roots.map((id) => [id, 0]);
    while (queue.length) {
      const [id, d] = queue.shift();
      if (inside.has(id) && inside.get(id) <= d) continue;
      inside.set(id, d);
      const n = nodes[id];
      /* the chart's own root is the frame of the whole thing, not a body a
         level opens: it always counts none, so `lv1` means the same amount of
         picture whether the definition is wrapped in a `try` or sits in a
         plain `seq` */
      const step = id !== chart.root && counts(n) && (n.children || []).length ? 1 : 0;
      for (const c of (n && n.children) || []) {
        if (nodes[c]) queue.push([c, d + step]);
      }
    }
    /* the bodies, and how deep the deepest of them sits: the level's cut comes
       from that, so ten steps cover this chart whether it is three blocks deep
       or seventeen */
    const bodies = [];
    let deepest = 0;
    for (const [id, d] of inside) {
      const n = nodes[id];
      if (!n || CF2G_ATOMIC.has(n.type) || !(n.children || []).length) continue;
      bodies.push([id, d]);
      if (d > deepest) deepest = d;
    }
    const cut = cflow2GraphCut(level, deepest);
    for (const [id, d] of bodies) if (d < cut) open.add(id);
  }
  for (const [id, on] of Object.entries(overrides || {})) {
    if (on) open.add(id); else open.delete(id);
  }
  return open;
}

/* The chart as boxes and edges. Pure: no DOM, no state — the caller hands in
   which containers are open, and gets back everything the drawing needs. */
function cflow2GraphLayout(chart, detail, opts) {
  opts = opts || {};
  const nodes = (chart && chart.nodes) || {};
  const open = opts.open instanceof Set ? opts.open : new Set(opts.open || []);
  const procs = cflow2GraphProcs(chart);
  const live = {}, awaiting = {};
  for (const i of (detail && detail.instances) || []) {
    live[i.node] = (live[i.node] || 0) + 1;
    if (i.await) awaiting[i.node] = i.await;
  }
  const visits = (detail && detail.visits) || {};
  const at = (id) => nodes[id] || { id, type: "?" };
  const r = (v) => Math.round(v * 10) / 10;

  const roots = [];
  if (chart && chart.root && nodes[chart.root]) roots.push(chart.root);
  else {
    const claimed = new Set();
    for (const id of Object.keys(nodes)) {
      for (const c of nodes[id].children || []) claimed.add(c);
    }
    for (const id of Object.keys(nodes)) if (!claimed.has(id)) roots.push(id);
  }
  const bodyKids = (id) => (at(id).children || []).filter((c) => nodes[c] && c !== id);

  /* Which nodes reach the screen. Ownership has to settle first: a call site
     that does not own its body draws none of it, so the sites written inside
     that body are not on screen either. Picking the owner from the whole
     chart instead leaves a reference node pointing at a body nobody can see
     (s2273-rev, claunch-g6uma: 24 of 24 partially expanded sites drew a ref
     node and no line). Each group is owned once — by the first of its sites
     that is drawn and would show the body, else the first drawn — and frozen
     after the pick, so the drawn set only grows and the loop ends. */
  const drawnSet = (own, set) => {
    const shownHere = set || open;
    const seen = new Set();
    const visit = (id) => {
      if (!id || seen.has(id) || !nodes[id]) return;
      seen.add(id);
      const n = nodes[id];
      if (n.type === "scope" && procs.key.has(id) && own.get(procs.key.get(id)) !== id) return;
      if (!bodyKids(id).length) return;
      if (!(CF2G_ATOMIC.has(n.type) || shownHere.has(id))) return;
      for (const c of n.children || []) visit(c);
    };
    for (const id of roots) visit(id);
    return seen;
  };
  /* One settling, for one open set: ownership and the walk that rewriting it
     changes. Passing a different set asks a different question, so this is a
     function, and every caller below names the set it means. */
  const settle = (set) => {
    const own = new Map();
    let seen = drawnSet(own, set);
    for (let pass = 0; pass < 4; pass++) {
      let changed = false;
      for (const [key, ids] of procs.groups) {
        if (own.has(key)) continue;
        const here = ids.filter((i) => seen.has(i));
        if (!here.length) continue;
        own.set(key, here.find((i) => set.has(i) && bodyKids(i).length) || here[0]);
        changed = true;
      }
      seen = drawnSet(own, set);
      if (!changed) break;
    }
    /* an owner the walk never reached owns nothing after all: its sites read
       as plain calls rather than pointing at an invisible body */
    for (const [key, id] of [...own]) if (!seen.has(id)) own.delete(key);
    return { owners: own, drawn: seen };
  };
  const settled = settle(open);
  const owners = settled.owners;
  const drawn = settled.drawn;

  /* Which steps the drawing could ever reach, so that "not drawn" can be told
     apart from "not drawn because it is folded". A step inside a shared body
     the run happens to be in is never drawn — the body is drawn once, at the
     site that owns it — and that is not something unfolding would fix. One
     more traversal with every container open answers it; no measuring, no
     placing.

     The set is settled against ITSELF, not against the picture on screen
     (s2273-rev2, claunch-g6uma.2). An owner picked from what the picture
     draws is a site the picture draws, so when that site sits inside a
     folded block the body is never drawn even with every container open —
     and the answer then moves with the preset it exists to be independent
     of: the note stayed silent at lv1 and lv2 and spoke at lv3 for the same
     run. Settled against everyOpen it is a function of the chart alone. */
  const everyOpen = new Set();
  for (const id of Object.keys(nodes)) {
    const n = nodes[id];
    if (n && !CF2G_ATOMIC.has(n.type) && (n.children || []).length) everyOpen.add(id);
  }
  const everything = settle(everyOpen).drawn;

  /* A site that is not its body's owner draws no children: the body is the
     shared node, reached by a reference edge. */
  const ownerOf = (id) => at(id).type === "scope" && procs.key.has(id)
    ? owners.get(procs.key.get(id)) || "" : "";
  const shared = (id) => { const o = ownerOf(id); return !!o && o !== id; };
  const kids = (id) => shared(id) ? [] : bodyKids(id);
  const groupOf = (id) => (procs.key.has(id) ? procs.groups.get(procs.key.get(id)) || [] : []);
  const atomic = (id) => CF2G_ATOMIC.has(at(id).type);
  const shown = (id) => kids(id).length > 0 && (atomic(id) || open.has(id));
  const stackH = (boxes) => boxes.reduce((a, b) => a + b.h, 0) +
    CF2G_GAP * Math.max(0, boxes.length - 1);

  const size = new Map();
  const measure = (id) => {
    if (size.has(id)) return size.get(id);
    const n = at(id);
    const k = shown(id) ? kids(id) : [];
    let s;
    if (!k.length) s = { w: CF2G_NODE_W, h: CF2G_NODE_H };
    else if (atomic(id)) {
      const boxes = k.map(measure);
      s = { w: Math.max(CF2G_NODE_W, ...boxes.map((b) => b.w)),
            h: CF2G_NODE_H + CF2G_GAP + stackH(boxes) };
    } else if (n.type === "loop" || n.type === "scope") {
      const boxes = k.map(measure);
      s = { w: Math.max(...boxes.map((b) => b.w)) + 2 * CF2G_PAD,
            h: stackH(boxes) + CF2G_HEAD + CF2G_PAD };
    } else if (CF2G_BRANCHES.has(n.type)) {
      const boxes = k.map(measure);
      s = { w: boxes.reduce((a, b) => a + b.w, 0) + CF2G_LANE * (k.length - 1),
            h: Math.max(...boxes.map((b) => b.h)) + CF2G_CHIP + 2 * CF2G_EDGE + 2 * CF2G_RAIL };
    } else {
      const boxes = k.map(measure);
      s = { w: Math.max(...boxes.map((b) => b.w)), h: stackH(boxes) + CF2G_HANDLE };
    }
    size.set(id, s);
    return s;
  };

  const out = { w: 0, h: 0, nodes: [], edges: [], boxes: [], chips: [], folds: [] };
  const geo = new Map();
  const roleOf = (id, child) => {
    const n = at(id);
    const i = (n.children || []).indexOf(child);
    return i >= 0 ? ((n.roles || [])[i] || "") : "";
  };
  const edge = (from, to, kind, d, label, lx, ly) => {
    out.edges.push({ from, to, kind, d, label: label || "", lx: lx || 0, ly: ly || 0 });
  };
  const vpath = (x1, y1, x2, y2) => {
    if (Math.abs(x1 - x2) < 0.6) return `M${r(x1)} ${r(y1)}L${r(x2)} ${r(y2)}`;
    const my = y1 + Math.max(9, (y2 - y1) / 2);
    return `M${r(x1)} ${r(y1)}L${r(x1)} ${r(my)}L${r(x2)} ${r(my)}L${r(x2)} ${r(y2)}`;
  };

  const box = (id, x, y, w, h, kind) => {
    const n = at(id);
    const bits = cflow2NodeBits(n);
    const ref = shared(id) ? ownerOf(id) : "";
    const count = groupOf(id).length;
    const nkids = kids(id).length;
    /* a call is a call whether its body is drawn inside it or not */
    const head = ref || n.type === "scope" ? `call ${n.proc || "?"}`
      : (bits.head || n.label || n.id);
    const site = n.type === "scope" ? cflow2GraphSite(id) : "";
    let sub = ref ? [site, `shared ×${count}`].filter(Boolean).join(" · ")
      : [bits.sub, n.type === "scope" ? site : ""].filter(Boolean).join(" · ");
    if (!ref && nkids && !shown(id)) sub = [sub, `+${nkids} collapsed`].filter(Boolean).join(" · ");
    out.nodes.push({
      id, type: n.type || "?", x, y, w, h, kind: ref ? "ref" : kind,
      head: cflow2GraphClip(head, 26), sub: cflow2GraphClip(sub, 34),
      full: `${head}${bits.sub ? " · " + bits.sub : ""}${ref ? ` · the same body as ${ref}` : ""}`,
      live: !!live[id], awaiting: awaiting[id] || "",
      visits: Number(visits[n.label || n.id] || 0),
      force: !!n.force_target,
      toggle: !shown(id) && nkids > 0,
      ref,
    });
  };

  const place = (id, x, y) => {
    const n = at(id);
    const s = measure(id);
    const k = shown(id) ? kids(id) : [];
    geo.set(id, { x, y, w: s.w, h: s.h });

    /* one box: a leaf, a collapsed container, or a shared-body call */
    if (!k.length) { box(id, x, y, s.w, s.h, "leaf"); return; }

    /* a task with `on` outcomes: its own box, then the outcomes below */
    if (atomic(id)) {
      box(id, x, y, s.w, CF2G_NODE_H, "leaf");
      let cy = y + CF2G_NODE_H + CF2G_GAP;
      let prev = { id, cx: x + s.w / 2, bottom: y + CF2G_NODE_H };
      for (const c of k) {
        const cs = measure(c);
        const cx = x + (s.w - cs.w) / 2;
        place(c, cx, cy);
        const nx = { id: c, cx: cx + cs.w / 2, bottom: cy + cs.h };
        edge(prev.id, c, "seq", vpath(prev.cx, prev.bottom, nx.cx, cy), roleOf(id, c),
             (prev.cx + nx.cx) / 2 + 4, (prev.bottom + cy) / 2 + 3);
        prev = nx;
        cy += cs.h + CF2G_GAP;
      }
      return;
    }

    /* a loop or a call: a titled frame around the body */
    if (n.type === "loop" || n.type === "scope") {
      const sites = groupOf(id);
      out.boxes.push({
        id, kind: n.type === "loop" ? "loop" : "call", x, y, w: s.w, h: s.h,
        /* a loop's guard can be prose: it is cut to the room left beside the
           fold control rather than running under it */
        text: n.type === "loop"
          ? cflow2GraphClip(cflow2GraphLoopText(n),
                            Math.max(12, Math.floor((s.w - 46) / 6.3)))
          : `call ${n.proc || "?"}${sites.length > 1 ? ` · shared ×${sites.length}` : ""}`,
        sub: n.type === "scope" ? cflow2GraphSite(id) : "",
        shared: sites.length > 1,
      });
      out.folds.push({ id, kind: n.type === "loop" ? "loop" : "call",
                       x: x + s.w - 20, y: y + 5 });
      const inner = x + CF2G_PAD, iw = s.w - 2 * CF2G_PAD;
      let cy = y + CF2G_HEAD, prev = null, first = null;
      for (const c of k) {
        const cs = measure(c);
        const cx = inner + (iw - cs.w) / 2;
        place(c, cx, cy);
        const nx = { id: c, cx: cx + cs.w / 2, top: cy, bottom: cy + cs.h };
        if (!first) first = nx;
        if (prev) {
          edge(prev.id, c, "seq", vpath(prev.cx, prev.bottom, nx.cx, cy), roleOf(id, c),
               (prev.cx + nx.cx) / 2 + 4, (prev.bottom + cy) / 2 + 3);
        }
        prev = nx;
        cy += cs.h + CF2G_GAP;
      }
      /* the retry: the body's bottom runs back up to its top, inside the box */
      if (n.type === "loop" && prev && first) {
        const rx = x + s.w - CF2G_PAD / 2;
        edge(prev.id, first.id, "back",
          `M${r(prev.cx)} ${r(prev.bottom)}L${r(prev.cx)} ${r(prev.bottom + 8)}` +
          `L${r(rx)} ${r(prev.bottom + 8)}L${r(rx)} ${r(first.top - 8)}` +
          `L${r(first.cx)} ${r(first.top - 8)}L${r(first.cx)} ${r(first.top)}`);
      }
      return;
    }

    /* branches: side by side, one fork above and one join below */
    if (CF2G_BRANCHES.has(n.type)) {
      const boxes = k.map(measure);
      const maxH = Math.max(...boxes.map((b) => b.h));
      const topRail = y + CF2G_CHIP + CF2G_EDGE;
      const branchTop = topRail + CF2G_RAIL;
      const botRail = branchTop + maxH + CF2G_RAIL;
      const ax = x + s.w / 2;
      /* a group's caption is cut to the room left beside the fold control, the
         same way a loop's title is: a one-branch group is only one box wide */
      out.chips.push({ id, x, y, w: s.w, type: n.type,
        text: cflow2GraphClip(cflow2GraphChip(n),
                              Math.max(8, Math.floor((s.w - 46) / 6.1))) });
      out.boxes.push({ id, kind: "group", x, y, w: s.w, h: s.h, text: "" });
      out.folds.push({ id, kind: "group", x: x + s.w - 20, y: y + 2 });
      let lx = x;
      k.forEach((c, i) => {
        const cs = boxes[i];
        const by = branchTop + (maxH - cs.h) / 2;
        place(c, lx, by);
        const cxc = lx + cs.w / 2;
        edge(id, c, "fork",
          `M${r(ax)} ${r(y + CF2G_CHIP)}L${r(ax)} ${r(topRail)}` +
          `L${r(cxc)} ${r(topRail)}L${r(cxc)} ${r(by)}`,
          roleOf(id, c), cxc + 5, topRail - 4);
        edge(c, id, "join",
          `M${r(cxc)} ${r(by + cs.h)}L${r(cxc)} ${r(botRail)}` +
          `L${r(ax)} ${r(botRail)}L${r(ax)} ${r(y + s.h)}`);
        lx += cs.w + CF2G_LANE;
      });
      return;
    }

    /* everything else runs in order, top to bottom, under a band of its own:
       a plain run has no frame to title, so the band is the room its fold
       control needs and the only mark that the block starts here */
    out.folds.push({ id, kind: n.type || "seq", x: x + s.w - 20, y: y + 1 });
    let cy = y + CF2G_HANDLE, prev = null;
    for (const c of k) {
      const cs = measure(c);
      const cx = x + (s.w - cs.w) / 2;
      place(c, cx, cy);
      const nx = { id: c, cx: cx + cs.w / 2, bottom: cy + cs.h };
      if (prev) {
        edge(prev.id, c, "seq", vpath(prev.cx, prev.bottom, nx.cx, cy), roleOf(id, c),
             (prev.cx + nx.cx) / 2 + 4, (prev.bottom + cy) / 2 + 3);
      }
      prev = nx;
      cy += cs.h + CF2G_GAP;
    }
  };

  let oy = CF2G_MARGIN;
  for (const id of roots) {
    place(id, CF2G_MARGIN, oy);
    oy += measure(id).h + CF2G_GAP;
  }

  /* Every other site of a shared body points at the one that drew it. The
     lines run in the left gutter, outside the drawing: one procedure called
     in eighteen places is eighteen lines, and drawn over the flow they would
     cross every box between the two sites. Sharing one column is the point —
     the gutter reads as one reference bus, and each box keeps its own site
     name so the reader can tell which call is which. Both ends are on screen
     by construction: an owner that the walk did not reach was dropped above,
     and a site that is drawn has its owner drawn too (it owns this body, so
     it is on the path that showed the site). */
  for (const [key, ownerId] of owners) {
    const b = geo.get(ownerId);
    for (const id of procs.groups.get(key) || []) {
      if (id === ownerId) continue;
      const a = geo.get(id);
      if (!a || !b) continue;
      const y1 = a.y + a.h / 2, y2 = b.y + CF2G_HEAD / 2;
      edge(id, ownerId, "ref",
        `M${r(a.x)} ${r(y1)}L${r(CF2G_GUTTER)} ${r(y1)}` +
        `L${r(CF2G_GUTTER)} ${r(y2)}L${r(b.x)} ${r(y2)}`);
    }
  }

  let maxX = 0, maxY = 0;
  for (const b of out.nodes.concat(out.boxes)) {
    maxX = Math.max(maxX, b.x + b.w);
    maxY = Math.max(maxY, b.y + b.h);
  }
  out.w = Math.ceil(maxX + CF2G_MARGIN);
  out.h = Math.ceil(maxY + CF2G_MARGIN);
  /* Two answers, and they are not the same set. `drawn` is what the walk
     reached with this open set — a plain run has no box of its own, so the
     box lists cannot answer "is this step on screen", while a shared-body
     reference does need a box to point at. `everything` is the same walk with
     every block open: the steps no unfolding would show. */
  out.drawn = drawn;
  out.everything = everything;
  /* Which blocks this open set left folded — a container the walk reached and
     drew as one line (`+n collapsed`). A level folds block bodies of every
     kind the same way, so the count is how much detail the level simplified,
     and the caller says it under the picture. A site that does not own its
     shared body draws none of it, so it is not a folded block. */
  out.folded = [];
  for (const id of drawn) {
    if (shared(id) || !bodyKids(id).length || shown(id)) continue;
    out.folded.push(id);
  }
  return out;
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  cflow2NodeText, cflow2NodeBits, cflow2GraphLevelOf, cflow2GraphCut, cflow2GraphClip,
  cflow2GraphLoopText, cflow2GraphChip, cflow2GraphSig, cflow2GraphSite, cflow2GraphProcs,
  cflow2GraphOpen, cflow2GraphLayout,
};
