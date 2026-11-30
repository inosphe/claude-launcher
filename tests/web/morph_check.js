/* morph.js: a repaint from the same answer touches nothing (claunch-t3v77).

   The pages a poll rebuilt from scratch now (1) skip the build when what
   they draw from has not moved and (2) otherwise reconcile the live view
   against a detached build one component at a time. This drives the real
   morph.js against a small DOM and checks what the conversion promises:
     1. `same` answers true for equal parts, false for moved ones; any
        event inside the view, and any write to the view since the last
        commit, makes the next call draw;
     2. a second render of the same build removes and inserts nothing, and
        every live node is the node that was there before;
     3. one component that changed is replaced alone, the others are the
        same objects;
     4. every live listener reads live nodes: a kept component's button
        still reads its own textarea, a replaced one's reads the new one;
     5. keyed rows in a `data-morph="children"` container are moved, not
        rebuilt, and a row that left removes that row only;
     6. a change other code made to a live component (a wrapper, an inline
        size) neither forces a replacement nor is undone;
     7. a replaced component keeps its inner scroll offsets, and one marked
        data-morph="replace" is drawn again on every commit;
     7c. a keyed component marked data-morph="keep" is left as the live one
        is for that draw (claunch-i5bqz.16);
     8. the build closures reachable from the page are at most one per
        component, however many polls ran (claunch-1aayg.1.1.1);
     9. a component with a declared signature (`Morph.sign`) is compared
        by those values alone (claunch-t3v77.3). */
const assert = require("node:assert/strict");
const path = require("node:path");
const v8 = require("node:v8");
const vm = require("node:vm");
v8.setFlagsFromString("--expose-gc");
const gc = vm.runInNewContext("gc");

/* ---- a DOM just large enough for morph.js ---------------------------- */
let mut = { removed: 0, inserted: 0 };
const zero = () => { mut = { removed: 0, inserted: 0 }; };
class N {
  constructor(type, doc) { this.nodeType = type; this.ownerDocument = doc; this.parentNode = null; this.childNodes = []; this.scrollTop = 0; this.scrollLeft = 0; }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const s = this.parentNode.childNodes;
    return s[s.indexOf(this) + 1] || null;
  }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === this.ownerDocument.root; }
  insertBefore(n, ref) {
    if (n.parentNode) n.parentNode._detach(n);
    const i = ref ? this.childNodes.indexOf(ref) : this.childNodes.length;
    if (ref && i < 0) throw new Error("ref is not a child");
    this.childNodes.splice(i, 0, n);
    n.parentNode = this;
    if (this.isConnected) mut.inserted++;
    return n;
  }
  appendChild(n) { return this.insertBefore(n, null); }
  _detach(n) {
    this.childNodes.splice(this.childNodes.indexOf(n), 1);
    if (this.isConnected) mut.removed++;
    n.parentNode = null;
    return n;
  }
  removeChild(n) { return this._detach(n); }
  replaceChild(n, old) { this.insertBefore(n, old); return this._detach(old); }
  addEventListener(type, fn) { (this._l = this._l || []).push([type, fn]); }
  dispatch(type, ev) { for (const [t, f] of this._l || []) if (t === type) f(ev || {}); }
}
class T extends N {
  constructor(v, doc) { super(3, doc); this.nodeValue = String(v); this.nodeName = "#text"; }
}
class E extends N {
  constructor(tag, doc) { super(1, doc); this.nodeName = tag.toUpperCase(); this.attributes = []; }
  getAttribute(n) { const a = this.attributes.find((x) => x.name === n); return a ? a.value : null; }
  hasAttribute(n) { return this.attributes.some((x) => x.name === n); }
  setAttribute(n, v) { const a = this.attributes.find((x) => x.name === n); if (a) a.value = String(v); else this.attributes.push({ name: n, value: String(v) }); }
  removeAttribute(n) { this.attributes = this.attributes.filter((x) => x.name !== n); }
}
const doc = { createElement: (t) => new E(t, doc), createTextNode: (v) => new T(v, doc) };
doc.root = new E("html", doc);

const { installMorph } = require(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "morph.js"));
const g = { document: doc };
const Morph = installMorph(g);
assert.ok(Morph && g.Morph === Morph, "installMorph leaves Morph on the global");

const h = (tag, attrs, ...kids) => {
  const e = doc.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  for (const k of kids) e.appendChild(typeof k === "string" ? doc.createTextNode(k) : k);
  return e;
};
const all = (n, out = []) => { out.push(n); n.childNodes.forEach((c) => all(c, out)); return out; };

// 1. same()
const view0 = new E("div", doc);
doc.root.appendChild(view0);
// The renderer's order: ask, and draw (commit) when the answer is no.
const ask = (parts) => { const r = Morph.same(view0, parts); if (!r) Morph.commit(view0, Morph.stage(view0)); return r; };
assert.equal(ask([{ a: [1, 2] }, "x"]), false, "the first call draws");
assert.equal(ask([{ a: [1, 2] }, "x"]), true, "equal parts draw nothing");
assert.equal(ask([{ a: [1, 3] }, "x"]), false, "a moved part draws");
assert.equal(ask([{ a: [1, 3] }, "x"]), true);
view0.dispatch("pointerdown");
assert.equal(ask([{ a: [1, 3] }, "x"]), false, "an event in the view makes the next call draw");
Morph.invalidate(view0);
assert.equal(ask([{ a: [1, 3] }, "x"]), false, "invalidate makes the next call draw");
// Equal parts draw again when other code wrote the view since the last
// commit (openTrace's "loading…" line on a reopened page).
Morph.commit(view0, Morph.stage(view0));
assert.equal(Morph.same(view0, [{ a: [1, 3] }, "y"]), false);
Morph.commit(view0, Morph.stage(view0));
assert.equal(Morph.same(view0, [{ a: [1, 3] }, "y"]), true, "parts and children as committed: nothing to draw");
view0.appendChild(doc.createTextNode("loading…"));
assert.equal(Morph.same(view0, [{ a: [1, 3] }, "y"]), false, "a view written since the commit draws again");

// A build in the shape of a converted renderer: a header, a send box whose
// button reads its own textarea, and a keyed list. Every closure captures
// `token`, this build's stand-in for the poll environment.
const live = new E("div", doc);
doc.root.appendChild(live);
const tokens = [];
let sent = [];
function build(view, data) {
  const token = { poll: data.gen, big: new Array(1000).fill(data.gen) };
  tokens.push(new WeakRef(token));
  view.appendChild(h("h2", null, `mesh ${data.title}`));
  const box = h("div", { class: "send" });
  const text = h("textarea");
  text.value = "";
  const btn = h("button", null, "Send");
  btn.addEventListener("click", () => { sent.push([text.value, token.poll]); });
  box.appendChild(text); box.appendChild(btn);
  view.appendChild(box);
  const list = h("ul", { "data-morph": "children" });
  for (const r of data.rows) {
    const li = h("li", { "data-key": r.key }, r.label);
    li.addEventListener("click", () => token.poll);
    list.appendChild(li);
  }
  view.appendChild(list);
  const panel = h("div", { class: "scroll" }, h("p", null, data.panel));
  view.appendChild(panel);
}
let gen = 0;
const data = (over) => ({ title: "claunch", rows: [{ key: "a", label: "A" }, { key: "b", label: "B" }, { key: "c", label: "C" }], panel: "p", ...over, gen: ++gen });

Morph.render(live, (v) => build(v, data()));
const first = all(live);
assert.equal(live.childNodes.length, 4);

// 2. same build again: nothing moves, the same nodes
zero();
Morph.render(live, (v) => build(v, data()));
assert.deepEqual(mut, { removed: 0, inserted: 0 }, "a repaint of the same build is no mutation");
all(live).forEach((n, i) => assert.equal(n, first[i], "every live node is the one painted before"));

// 4a. the kept send box reads its own (live) textarea
const liveText = live.childNodes[1].childNodes[0];
const liveBtn = live.childNodes[1].childNodes[1];
liveText.value = "hello";
sent = [];
liveBtn.dispatch("click");
assert.deepEqual(sent.map((s) => s[0]), ["hello"], "a kept button reads the textarea beside it on the page");

// 3. one component changes: that one is replaced, the rest are the same objects
const [h2, box, list, panel] = live.childNodes;
zero();
Morph.render(live, (v) => build(v, data({ title: "other" })));
assert.deepEqual(mut, { removed: 1, inserted: 1 }, "one changed component is one replacement");
assert.notEqual(live.childNodes[0], h2);
assert.equal(live.childNodes[1], box);
assert.equal(live.childNodes[2], list);
assert.equal(live.childNodes[3], panel);

// 5. keyed rows: reorder moves, a dropped row removes that row only
const liByKey = Object.fromEntries(list.childNodes.map((li) => [li.getAttribute("data-key"), li]));
Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "a", label: "A" }, { key: "b", label: "B" }] })));
assert.equal(live.childNodes[2], list, "the list container is kept");
assert.deepEqual(list.childNodes.map((li) => li.getAttribute("data-key")), ["c", "a", "b"]);
list.childNodes.forEach((li) => assert.equal(li, liByKey[li.getAttribute("data-key")], "a reordered row is the same node"));
zero();
Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B" }] })));
assert.deepEqual(mut, { removed: 1, inserted: 0 }, "a row that left removes that row only");
zero();
Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B2" }] })));
assert.deepEqual(mut, { removed: 1, inserted: 1 }, "a changed row is that row replaced");
assert.equal(list.childNodes[0], liByKey.c);

// 4b. a replaced send box reads its new textarea
Morph.render(live, (v) => { build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B2" }] })); v.childNodes[1].setAttribute("class", "send busy"); });
const newBox = live.childNodes[1];
assert.notEqual(newBox, box, "the send box changed and was replaced");
newBox.childNodes[0].value = "again";
sent = [];
newBox.childNodes[1].dispatch("click");
assert.deepEqual(sent.map((s) => s[0]), ["again"], "the new button reads the new textarea");

// 6. a wrapper other code put inside a live component stays when the build is equal
const keepPanel = live.childNodes[3];
const wrap = h("div", { class: "diagram-viewer", style: "width:10px" });
const inner = keepPanel.childNodes[0];
keepPanel.insertBefore(wrap, inner); wrap.appendChild(inner);
zero();
Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B2" }] })));
assert.equal(live.childNodes[3], keepPanel, "an unchanged component is kept with what other code did to it");
assert.equal(keepPanel.childNodes[0], wrap);
assert.equal(mut.removed + mut.inserted, 2, "only the send box (class back to plain) moved");

// 7. a replaced component keeps its inner scroll offsets
keepPanel.scrollTop = 120;
Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B2" }], panel: "q" })));
assert.notEqual(live.childNodes[3], keepPanel);
assert.equal(live.childNodes[3].scrollTop, 120, "a replaced component takes the old one's scroll offset");

// 7a. the offsets are read before the commit changes anything: a scrollTop
//     read after a DOM change makes the browser recompute style and layout
//     inside the commit (claunch-t3v77.3.1: the mesh page's commit 114-147 ms
//     against 24 ms). Rows change ahead of the panel, so a read taken when
//     the panel is replaced would come after those changes.
{
  const panel = live.childNodes[3];
  const reads = [];
  let top = 80;
  Object.defineProperty(panel, "scrollTop", {
    configurable: true,
    get() { reads.push(mut.removed + mut.inserted); return top; },
    set(v) { top = v; },
  });
  zero();
  Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "b", label: "B3" }, { key: "c", label: "C" }], panel: "r" })));
  assert.notEqual(live.childNodes[3], panel, "the panel was replaced");
  assert.ok(mut.removed + mut.inserted > 2, "the rows changed too, ahead of the panel");
  assert.ok(reads.length > 0, "the panel's offset was read");
  assert.deepEqual(reads.filter((c) => c > 0), [], "every scrollTop read came before the first DOM change");
  assert.equal(live.childNodes[3].scrollTop, 80, "and the new panel still takes the offset");
}

// 7b. a component marked data-morph="replace" is replaced on every commit;
//     its neighbours are kept as before
{
  const v = new E("div", doc);
  doc.root.appendChild(v);
  const draw = () => Morph.render(v, (s) => {
    s.appendChild(h("h3", null, "head"));
    s.appendChild(h("div", { "data-morph": "replace" }, h("svg", null, "ring")));
  });
  draw();
  const [head, ring] = v.childNodes;
  zero();
  draw();
  assert.equal(v.childNodes[0], head, "the neighbour is kept");
  assert.notEqual(v.childNodes[1], ring, "the replace component is drawn again");
  assert.deepEqual(mut, { removed: 1, inserted: 1 }, "only the replace component moved");
}

// 7c. a keyed component marked data-morph="keep" stands for the live one
//     (claunch-i5bqz.16): that one is left as it is, whatever the fresh copy
//     says, and its neighbours reconcile as before. The next draw without the
//     mark replaces it. Nothing changes for a component that is not marked.
{
  const v = new E("div", doc);
  doc.root.appendChild(v);
  const draw = (label, keep) => Morph.render(v, (s) => {
    s.appendChild(h("h3", null, label));
    const pool = h("section", keep ? { "data-key": "pool", "data-morph": "keep" } : { "data-key": "pool" }, h("p", null, label));
    s.appendChild(pool);
  });
  draw("one", false);
  const [head, pool] = v.childNodes;
  zero();
  draw("two", true);
  assert.notEqual(v.childNodes[0], head, "the neighbour that changed is replaced");
  assert.equal(v.childNodes[1], pool, "the kept component is the same node");
  assert.equal(pool.childNodes[0].childNodes[0].nodeValue, "one", "and still shows what it showed");
  assert.deepEqual(mut, { removed: 1, inserted: 1 }, "only the neighbour moved");
  draw("two", false);
  assert.notEqual(v.childNodes[1], pool, "the next draw without the mark replaces it");
  assert.equal(v.childNodes[1].childNodes[0].childNodes[0].nodeValue, "two");
  // With no live match the marked component is placed like any other.
  const w = new E("div", doc);
  doc.root.appendChild(w);
  Morph.render(w, (s) => s.appendChild(h("section", { "data-key": "pool", "data-morph": "keep" }, "new")));
  assert.equal(w.childNodes.length, 1, "a kept component with nothing to keep is placed");
}

// 9. a declared signature (claunch-t3v77.3): the reconcile compares the
//    values the builder named, never the subtree. One value moved replaces
//    that component alone; the same values keep it even when the build
//    differs -- which is why a declaration must name every value it reads.
{
  // Morph.sig: equal values, equal signature; every kind kept apart
  const S = Morph.sig;
  assert.equal(S("a", 1, [1, 2], { x: null }), S("a", 1, [1, 2], { x: null }));
  const distinct = [S(1), S("1"), S(true), S(null), S(undefined), S([]), S({}),
    S([[]]), S([], []), S("ab"), S("a", "b"), S({ a: 1 }), S({ a: 2 }), S({ b: 1 }),
    S(0), S(-0), S(NaN), S(1.5), S([1, 2]), S([2, 1]), S({ a: [1] }), S({ a: 1, b: 2 })];
  assert.equal(new Set(distinct).size, distinct.length, "sig keeps kinds and orders apart");
  assert.notEqual(S(), S(undefined), "argument count is part of the signature");
  assert.throws(() => S(() => 1), /cannot sign a function/);
  assert.throws(() => S(new Set([1])), /cannot sign a Set/);
  assert.throws(() => S({ m: new Map() }), /cannot sign a Map/);
  assert.equal(S(Object.create(null)), S({}), "a null-prototype object is plain");
  assert.ok(S("x") < 0 && Morph._hash({ nodeType: 3, nodeValue: "x" }) >= 0, "a declared signature cannot equal a subtree hash");


  // The 16-bit-half lanes are the Math.imul FNV-1a they replace, value for
  // value: the subtree hash of a text node is that hash over "#3" + text.
  const imul = (str) => {
    let a = 0x811c9dc5, b = 0x01000193 ^ 0x5bd1e995;
    for (let i = 0; i < str.length; i++) {
      const c = str.charCodeAt(i);
      a = Math.imul(a ^ c, 0x01000193);
      b = Math.imul(b ^ c, 0x01000193) ^ (b >>> 13);
    }
    return (a >>> 0) * 2097152 + ((b >>> 0) & 0x1fffff);
  };
  let seed = 7;
  const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648);
  for (let t = 0; t < 300; t++) {
    let text = "";
    for (let i = rnd() % 80; i > 0; i--) text += String.fromCharCode(rnd() % 3 ? rnd() % 128 : rnd() % 65536);
    assert.equal(Morph._hash({ nodeType: 3, nodeValue: text }), imul("#3" + text), `hash of ${JSON.stringify(text)}`);
  }

  const v = doc.createElement("div");
  doc.root.appendChild(v);
  const card = (key, data, text) => {
    const n = h("div", { "data-key": key }, text === undefined ? data.label : text);
    return Morph.sign(n, data.label, data.n);
  };
  const draw = (rows, texts = {}) => Morph.render(v, (s) => {
    const list = h("div", { "data-morph": "children" });
    for (const r of rows) list.appendChild(card(r.key, r, texts[r.key]));
    s.appendChild(list);
  });
  draw([{ key: "a", label: "A", n: 1 }, { key: "b", label: "B", n: 1 }]);
  const [a, b] = v.childNodes[0].childNodes;
  zero();
  draw([{ key: "a", label: "A", n: 1 }, { key: "b", label: "B", n: 2 }]);
  const [a2, b2] = v.childNodes[0].childNodes;
  assert.equal(a2, a, "a card whose declared values are equal is kept");
  assert.notEqual(b2, b, "one declared value moved: that card is replaced");
  assert.deepEqual(mut, { removed: 1, inserted: 1 }, "only the moved card moved");
  // the declared values decide, not the subtree: a text the declaration
  // left out does not reach the page (what the static check exists for)
  zero();
  draw([{ key: "a", label: "A", n: 1 }, { key: "b", label: "B", n: 2 }], { a: "unsigned text" });
  assert.equal(v.childNodes[0].childNodes[0], a, "an undeclared input keeps the stale copy");
  assert.equal(a.childNodes[0].nodeValue, "A");
  assert.deepEqual(mut, { removed: 0, inserted: 0 });
  // a value written in place between two builds (round 2's wsRefreshAll,
  // a sync panel's state): sign hashes the values when it is called, so the
  // write is seen though the object is the same one -- unlike same(), which
  // keeps its parts by reference and needs them copied
  const st = { active: true, state: { done: 1 } };
  const panel = () => Morph.render(v, (s) => {
    s.appendChild(Morph.sign(h("div", { "data-key": "p" }, st.active ? "Refreshing…" : "Refresh all"), st));
  });
  panel();
  const p1 = v.childNodes[0];
  st.state.done = 2;   // two levels down, in place
  zero();
  panel();
  assert.notEqual(v.childNodes[0], p1, "a nested write in place moves the signature");
  const p2 = v.childNodes[0];
  st.active = false;
  panel();
  assert.notEqual(v.childNodes[0], p2);
  assert.equal(v.childNodes[0].childNodes[0].nodeValue, "Refresh all", "the write is drawn");
  // an unsigned sibling still goes by its subtree hash
  zero();
  Morph.render(v, (s) => {
    const list = h("div", { "data-morph": "children" });
    list.appendChild(card("a", { label: "A", n: 1 }));
    list.appendChild(h("div", { "data-key": "u" }, "plain"));
    s.appendChild(list);
  });
  const u = v.childNodes[0].childNodes[1];
  zero();
  Morph.render(v, (s) => {
    const list = h("div", { "data-morph": "children" });
    list.appendChild(card("a", { label: "A", n: 1 }));
    list.appendChild(h("div", { "data-key": "u" }, "plain"));
    s.appendChild(list);
  });
  assert.equal(v.childNodes[0].childNodes[1], u, "an unsigned component is kept by its hash");
  assert.deepEqual(mut, { removed: 0, inserted: 0 });
  doc.root.removeChild(v);
}

// 10. a signed container (claunch-t3v77.6): a `data-morph="children"`
//     container whose builder declared a signature is not planned inside
//     while the live one was last reconciled to the same signature; another
//     signature reconciles its children one by one, keeping the container.
{
  const v = doc.createElement("div");
  doc.root.appendChild(v);
  const item = (k) => h("i", { "data-key": k }, k);
  const draw = (keys, ...declared) => Morph.render(v, (s) => {
    const list = h("ul", { "data-morph": "children" });
    for (const k of keys) list.appendChild(item(k));
    s.appendChild(declared.length ? Morph.sign(list, ...declared) : list);
  });
  draw(["a", "b"], "list", ["a", "b"]);
  const ul = v.childNodes[0];
  const [a, b] = ul.childNodes;
  // placed whole, the container already carries its signature: the same
  // signature keeps it and its children, even over a different build
  zero();
  draw(["a", "b", "z"], "list", ["a", "b"]);
  assert.deepEqual(mut, { removed: 0, inserted: 0 }, "the same signature plans nothing inside");
  assert.deepEqual(v.childNodes[0].childNodes, [a, b], "and the children are the ones drawn before");
  // another signature: the container stays, the kept children stay, one is new
  zero();
  draw(["a", "c", "b"], "list", ["a", "c", "b"]);
  assert.equal(v.childNodes[0], ul, "another signature keeps the container");
  assert.equal(ul.childNodes.length, 3);
  assert.ok(ul.childNodes[0] === a && ul.childNodes[2] === b, "and the children both builds share");
  assert.deepEqual(mut, { removed: 0, inserted: 1 }, "inserting only the new child");
  // the reconcile recorded the new signature
  zero();
  draw(["a", "c", "b"], "list", ["a", "c", "b"]);
  assert.deepEqual(mut, { removed: 0, inserted: 0 }, "the signature it was reconciled to is kept");
  // an unsigned build of the same container reconciles as before
  zero();
  draw(["a", "b"]);
  assert.equal(v.childNodes[0], ul, "unsigned, the container is kept");
  assert.deepEqual(ul.childNodes, [a, b], "and its children reconciled");
  assert.deepEqual(mut, { removed: 1, inserted: 0 });
  // and having been drawn unsigned, a signature equal to an old one plans again
  zero();
  draw(["a", "c", "b"], "list", ["a", "c", "b"]);
  assert.equal(ul.childNodes.length, 3, "a container drawn unsigned forgets its signature");
  doc.root.removeChild(v);
}

// 8. closures reachable from the page: at most one build per component
for (let i = 0; i < 40; i++) {
  // the panel moves every poll; everything else stays
  Morph.render(live, (v) => build(v, data({ title: "other", rows: [{ key: "c", label: "C" }, { key: "b", label: "B2" }], panel: `p${i}` })));
}
// A WeakRef keeps its target for the rest of the job that made it: collect
// from a later turn.
(async () => {
await new Promise((r) => setImmediate(r));
gc();
const alive = new Set(tokens.map((w) => w.deref()).filter(Boolean).map((t) => t.poll));
// components: h2, send box, two rows, panel (holds no listener)
assert.ok(alive.size >= 1, "the builds on screen are still reachable");
assert.ok(alive.size <= 4, `build environments still reachable: ${[...alive].join(",")} (want at most one per component)`);
assert.ok(tokens.length > 40);

console.log("morph_check: ok");
})().catch((e) => { console.error(e); process.exit(1); });
