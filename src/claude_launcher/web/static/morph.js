/* In-place repaint for views a poll rebuilt from scratch (claunch-t3v77).

   Many dashboard pages repaint by teardown: `view.innerHTML = ""` and every
   node built again, whether or not the answer moved. Measured on the live
   dashboard with the same answer replayed (32 s, headless Chromium): the
   mesh topology removed 1.6 M elements, its flow view 1.2 M, the mesh
   message page 0.68 M. A Firefox profile of the dashboard (16 s) spent 58%
   of the main thread in GC/CC, behind 6,897 accessibility
   `ContentRemovedNode` markers; the JS that made the change cost 0.05 s. A
   scroll container inside the view, an open <details>, a focused field --
   each went with the node that held it.

   Two steps, in this order:

   1. `same(view, parts)` -- the renderer hands over what it is about to
      draw from (the parsed answers and the UI state it reads). When every
      part equals the last call's, nothing is built at all: no nodes, no
      closures, no allocation beyond the comparison. A poll that brought the
      same answer stops here. Any pointer or key event inside the view, and
      `invalidate(view)`, forget the last parts, so a click that changed
      what the view shows always draws.

   2. `render(view, build)` -- when something moved, the renderer builds
      into a detached element and the live view is reconciled against it
      one COMPONENT at a time. A component is a child of the view (or of a
      container marked `data-morph="children"`, recursively), matched by
      `data-key` when it has one and by position otherwise. A component
      whose content hashes the same as the live one's is kept untouched; any
      other is replaced whole by its new copy.

   Why whole components, not nodes. A renderer's listeners close over the
   nodes of their own build: the mesh page's Send button reads the textarea
   it was built beside. Keeping an old node and handing it the new build's
   listener (or keeping the old listener on a patched node) leaves one of
   them reading a node that is not on the page. A component is kept or
   replaced with its listeners and the nodes they read together, so every
   live closure reads live nodes. A kept component keeps the closure of the
   build that made it; the closures still reachable from the page are at
   most one per component, never one per poll (claunch-1aayg.1.1.1: rail
   cards outliving their poll held 592 poll environments, ~2.75 GB).
   A container marked `data-morph="children"` is itself kept while its
   children are reconciled, so it must not carry listeners that read them.
   Such a container may also declare a signature (app.js morphSign): when
   the live one was last reconciled to the same signature, its children are
   not planned at all -- a long list whose inputs did not move costs one
   hash, not one key lookup per child (claunch-t3v77.6).

   The hash is taken over what was built (tag, attributes, text), never over
   the live node, so changes other code makes to a live component -- the
   diagram viewport wrapping an SVG and sizing it, a <details> the reader
   opened -- neither force a replacement nor get undone by one that does not
   happen. A replaced component hands its scroll offsets to the new copy
   (matched by position in the tree), so a list that moved keeps its place.

   installMorph takes the global object so a node check can hand it a fake
   DOM; on the page it runs once and leaves `Morph` on the global. A renderer
   reaches it as `globalThis.Morph` and keeps its old path (clear and build)
   when it is absent: the node harnesses slice renderers out of app.js and run
   them without this file. */
function installMorph(g) {
  if (!g || !g.document) return null;
  if (g.Morph) return g.Morph;

  const sigOf = new WeakMap();     // live component -> hash of what was built
  const lastParts = new WeakMap(); // view -> parts of the last drawn call
  const watched = new WeakSet();   // views whose events invalidate
  const drawn = new WeakMap();     // view -> its children as the last commit left them
  const declared = new WeakMap();  // built component -> the signature its builder declared
  const listSig = new WeakMap();   // live signed container -> the signature it was last reconciled to

  /* ---- 1. the same input draws nothing ------------------------------- */

  // Structural equality of JSON-shaped values (and primitives), building
  // nothing: the rail's lesson was that `JSON.stringify(a) === last` is a
  // multi-megabyte string per poll (claunch-1aayg).
  function deepSame(a, b) {
    if (a === b) return true;
    if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) {
      return typeof a === "number" && typeof b === "number" && a !== a && b !== b;
    }
    const arr = Array.isArray(a);
    if (arr !== Array.isArray(b)) return false;
    if (arr) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (!deepSame(a[i], b[i])) return false;
      return true;
    }
    let n = 0;
    for (const k in a) {
      if (!Object.prototype.hasOwnProperty.call(a, k)) continue;
      if (!Object.prototype.hasOwnProperty.call(b, k) || !deepSame(a[k], b[k])) return false;
      n++;
    }
    for (const k in b) if (Object.prototype.hasOwnProperty.call(b, k)) n--;
    return n === 0;
  }

  const INVALIDATING = ["pointerdown", "keydown", "input", "change"];
  function watch(view) {
    if (watched.has(view) || typeof view.addEventListener !== "function") return;
    watched.add(view);
    const forget = () => { lastParts.delete(view); };
    for (const t of INVALIDATING) view.addEventListener(t, forget, true);
  }

  /* True when `parts` equal the last call's for this view: draw nothing.
     Otherwise remembers them and answers false. The parts are kept by
     reference, so a renderer must not mutate what it passes afterwards --
     pass the answers as parsed, before anything decorates them.
     Equal parts still draw when the view's children are not the ones the
     last commit left: other code wrote the view in between (a "loading…"
     line on reopening the page), and the same answer must draw over it. */
  function same(view, parts) {
    if (!view) return false;
    watch(view);
    const prev = lastParts.get(view);
    lastParts.set(view, parts);
    return !!prev && deepSame(prev, parts) && keptSince(view);
  }

  function keptSince(view) {
    const kids = drawn.get(view);
    if (!kids || kids.length !== view.childNodes.length) return false;
    let i = 0;
    for (let c = view.firstChild; c; c = c.nextSibling, i++) if (kids[i] !== c) return false;
    return true;
  }

  function invalidate(view) { if (view) lastParts.delete(view); }

  /* ---- 2. reconcile by component ------------------------------------- */

  // The hash both signatures take: two 32-bit FNV-1a lanes (different
  // offsets, the second folded with its own shift) over 16-bit steps.
  // Each lane is held as two 16-bit halves, and x * 0x01000193 mod 2^32 is
  // computed as x * 403 + (x << 24) on them, so no intermediate reaches
  // 2^26. With the lanes as whole 32-bit values (Math.imul) every step on
  // a value past 2^30 left a boxed number behind in Chromium: 465 row
  // signatures allocated 60 MB and a 2 M-character hash 25 MB, warm
  // (claunch-t3v77.3). The halves give the same values as Math.imul.
  let al = 0, ah = 0, bl = 0, bh = 0;
  function hstart() { al = 0x9dc5; ah = 0x811c; bl = 0x0193 ^ 0xe995; bh = 0x0100 ^ 0x5bd1; }
  function hstep(c) {   // c: 0 .. 0xffff
    al ^= c;
    let lo = al * 403;
    let hi = ah * 403 + (lo >>> 16) + ((al & 0xff) << 8);
    al = lo & 0xffff; ah = hi & 0xffff;
    const sl = ((bh << 3) & 0xffff) | (bl >>> 13), sh = bh >>> 13;   // b >>> 13, before the step
    bl ^= c;
    lo = bl * 403;
    hi = bh * 403 + (lo >>> 16) + ((bl & 0xff) << 8);
    bl = (lo & 0xffff) ^ sl; bh = (hi & 0xffff) ^ sh;
  }
  function hcount(n) { hstep(n & 0xffff); hstep((n >>> 16) & 0xffff); }
  // One number per signature, not a string: lane a whole and 21 bits of
  // lane b (53 bits, exact in a double). A subtree hash is >= 0 and a
  // declared one < 0, so the two never equal each other. Three strings a
  // component (two toString and the join) were most of what signing a
  // reports row still allocated (claunch-t3v77.3).
  function hdone(declared) {
    const v = (ah * 65536 + al) * 2097152 + (bl | ((bh & 0x1f) << 16));
    return declared ? -1 - v : v;
  }

  // A built subtree's hash: tag, attributes, text.
  // On a page the subtree is read as one `outerHTML` string, serialized
  // natively, plus the field values no attribute reflects. A walk from JS
  // (firstChild/nextSibling, an Attr object per attribute read, a string
  // per tag) measured slower than the teardown it replaces on the message
  // page -- 284 ms against 185 ms a draw, and 874 MB allocated in 32 s
  // against 253 MB (claunch-t3v77). The walk below is kept for a DOM with
  // no serializer (the node check's).
  function hashTree(node) {
    hstart();
    const mix = (s) => { for (let i = 0; i < s.length; i++) hstep(s.charCodeAt(i)); };
    const fields = (n) => {
      if (n.nodeName === "INPUT" || n.nodeName === "TEXTAREA" || n.nodeName === "SELECT") {
        mix("~"); mix(String(n.value === undefined ? "" : n.value)); if (n.checked) mix("+");
      }
    };
    if (node.nodeType === 1 && typeof node.outerHTML === "string") {
      mix(node.outerHTML);
      fields(node);
      const inner = node.querySelectorAll("input, textarea, select");
      for (let i = 0; i < inner.length; i++) fields(inner[i]);
      return hdone(false);
    }
    if (node.nodeType === 3 || node.nodeType === 8) {
      mix(node.nodeType === 3 ? "#3" : "#8"); mix(node.nodeValue);
      return hdone(false);
    }
    const walk = (n) => {
      if (n.nodeType === 3 || n.nodeType === 8) { mix("#" + n.nodeType); mix(n.nodeValue); return; }
      if (n.nodeType !== 1) return;
      mix("<"); mix(n.nodeName);
      const attrs = n.attributes;
      for (let i = 0; i < attrs.length; i++) { mix(" "); mix(attrs[i].name); mix("="); mix(attrs[i].value); }
      // Properties a build sets that no attribute reflects.
      if (n.nodeName === "INPUT" || n.nodeName === "TEXTAREA" || n.nodeName === "SELECT") {
        mix("~"); mix(String(n.value === undefined ? "" : n.value)); if (n.checked) mix("+");
      }
      mix(">");
      for (let c = n.firstChild; c; c = c.nextSibling) walk(c);
      mix("</>");
    };
    walk(node);
    return hdone(false);
  }

  /* A signature from the values a component is built from (claunch-t3v77.3).
     hashTree reads the built subtree back as one outerHTML string; on the
     message page that string is most of a changed poll's allocation. A
     builder that knows what it read declares it instead: `sign(node, ...v)`
     and the reconcile compares those values' hash, never the subtree.
     The declaration must name EVERY value the build reads -- one left out
     is a change that keeps the stale copy on the page.
     The walk builds no strings: numbers go in by their bits, strings by
     their code units, objects by own keys in their order (JSON-parsed
     answers keep it). A tag per kind keeps 1 and "1", [] and {} apart. */
  const f64 = new Float64Array(1);
  const u16 = new Uint16Array(f64.buffer);
  const step = hstep;
  function str(s) { hcount(s.length); for (let i = 0; i < s.length; i++) hstep(s.charCodeAt(i)); }
  function walk(v) {
    switch (typeof v) {
      case "string": step(1); str(v); return;
      case "number": step(2); f64[0] = v; step(u16[0]); step(u16[1]); step(u16[2]); step(u16[3]); return;
      case "boolean": step(v ? 3 : 4); return;
      case "undefined": step(5); return;
      case "bigint": step(6); str(v.toString()); return;
      case "object":
        if (v === null) { step(7); return; }
        if (Array.isArray(v)) {
          step(8); hcount(v.length);
          for (let i = 0; i < v.length; i++) walk(v[i]);
          return;
        }
        {
          // A Set, a Map, a Date hold their contents off their own keys:
          // walked as plain objects they would all sign as {}.
          const proto = Object.getPrototypeOf(v);
          if (proto !== Object.prototype && proto !== null) {
            throw new TypeError("Morph.sig: cannot sign a " + ((v.constructor && v.constructor.name) || "non-plain object"));
          }
        }
        step(9);
        for (const k in v) {
          if (!Object.prototype.hasOwnProperty.call(v, k)) continue;
          str(k); walk(v[k]);
        }
        step(10);
        return;
      default:
        // A function or symbol is not a render input a build can read
        // back from; refusing it keeps a closure from passing as a value.
        throw new TypeError("Morph.sig: cannot sign a " + typeof v);
    }
  }
  function sigOfList(values) {
    hstart();
    hcount(values.length);
    for (let i = 0; i < values.length; i++) walk(values[i]);
    return hdone(true);
  }
  function sig(...values) { return sigOfList(values); }
  function sign(node, ...values) { return signList(node, values); }
  // sign with the values as one array: a caller that already holds them
  // as rest arguments (app.js morphSign) passes that array on, not a copy.
  function signList(node, values) {
    if (node && typeof node === "object") declared.set(node, sigOfList(values));
    return node;
  }
  function sigFor(n) {
    const d = declared.get(n);
    return d === undefined ? hashTree(n) : d;
  }

  function keyOf(n) { return n.nodeType === 1 ? n.getAttribute("data-key") : null; }
  function recursive(n) { return n.nodeType === 1 && n.getAttribute("data-morph") === "children"; }
  // A component marked data-morph="replace" is never hashed and never kept:
  // for one so large, and so often changed, that finding out it changed
  // costs more than drawing it again (a diagram that moves with any input).
  function always(n) { return n.nodeType === 1 && n.getAttribute("data-morph") === "replace"; }
  const REPLACE = {};   // the signature of an `always` component: equal to nothing
  // A component marked data-morph="keep" stands in for a live one that must
  // not be touched this draw -- a focused field inside it would go with it.
  // It needs a data-key; the live component with that key stays as it is
  // (listeners, focus, caret, typed text) and the fresh copy is dropped. With
  // no live match it is placed like any other.
  function keeps(n) { return n.nodeType === 1 && n.getAttribute("data-morph") === "keep"; }

  // Offsets of every scrolled element under `root`, by child-index path.
  // An SVG subtree is not walked: nothing inside one scrolls, and reading
  // scrollTop on each of the mesh ring's ~66 k elements made a live poll's
  // commit 269 ms against the teardown's 121 (claunch-t3v77).
  function scrolls(root) {
    const out = [];
    const walk = (n, path) => {
      if (n.nodeType !== 1) return;
      if (n.nodeName === "svg" || n.nodeName === "SVG") return;
      if (n.scrollTop || n.scrollLeft) out.push([path, n.scrollTop, n.scrollLeft]);
      let i = 0;
      for (let c = n.firstChild; c; c = c.nextSibling, i++) walk(c, path + "/" + i);
    };
    walk(root, "");
    return out;
  }
  function restoreScrolls(root, saved) {
    for (const [path, top, left] of saved) {
      let n = root;
      for (const step of path.split("/").slice(1)) {
        n = n && n.childNodes ? n.childNodes[Number(step)] : null;
      }
      if (n && n.nodeType === 1) {
        if (top) n.scrollTop = top;
        if (left) n.scrollLeft = left;
      }
    }
  }

  /* A commit decides first and changes the DOM after (claunch-t3v77.3.1).
     Reading scrollTop after a DOM change forces the browser to recompute
     style and layout on the spot. replace() used to read the old component's
     offsets in the middle of the reconcile, after earlier insertions and
     replacements: on the mesh page (two topology components of ~68 k
     elements) the commit took 114-147 ms, against 24 ms without the read.
     So plan() matches the fresh children against the live ones and reads
     the offsets of every component it will replace -- nested containers
     included -- before apply() touches anything; those reads come from the
     layout the last frame already did. Only replaced components are
     walked: walking the whole view on each commit made the reports page's
     commit 32-34 ms against 7.5-8.4. */
  function replace(live, old, fresh, saved) {
    live.replaceChild(fresh, old);
    if (saved && saved.length) restoreScrolls(fresh, saved);
  }

  function plan(live, fresh) {
    const want = Array.from(fresh.childNodes);
    const sigs = want.map((n) => (recursive(n) ? null : always(n) ? REPLACE : keeps(n) ? null : sigFor(n)));
    const wantedKeys = new Set();
    for (const n of want) { const k = keyOf(n); if (k !== null) wantedKeys.add(k); }
    // Live components that cannot be matched go first, so nothing after them
    // is moved past them (a move is a removal and an insertion to anything
    // watching the tree, assistive technology included). Foreign nodes --
    // ones no reconcile placed -- go too: the view is the renderer's.
    const drop = [];
    const byKey = new Map();
    const unkeyed = [];
    for (let c = live.firstChild; c; c = c.nextSibling) {
      const k = keyOf(c);
      const placed = sigOf.has(c) || recursive(c);
      if (!placed || (k !== null && (!wantedKeys.has(k) || byKey.has(k)))) drop.push(c);
      else if (k !== null) byKey.set(k, c);
      else unkeyed.push(c);
    }
    let u = 0;
    const steps = want.map((n, i) => {
      const k = keyOf(n);
      let match = null;
      if (k !== null) {
        match = byKey.get(k) || null;
        byKey.delete(k);
      } else if (u < unkeyed.length) {
        match = unkeyed[u++];
      }
      if (!match) return { n, sig: sigs[i], match: null };
      if (match.nodeName !== n.nodeName) return { n, sig: sigs[i], match: null, stale: match };
      const step = { n, sig: sigs[i], match };
      if (keeps(n) && k !== null && sigOf.has(match)) {
        step.keep = true;
      } else if (sigs[i] === null && recursive(match)) {
        // A container whose builder declared a signature, and the live one
        // was last reconciled to the same: its children are what that
        // signature drew, so nothing inside is planned (claunch-t3v77.6).
        const d = declared.get(n);
        if (d === undefined || listSig.get(match) !== d) {
          step.inner = plan(match, n);
          step.list = d;
        }
      }
      else if (sigs[i] === null || sigs[i] === REPLACE || sigOf.get(match) !== sigs[i]) {
        step.replace = true;
        if (typeof match.scrollTop === "number") step.saved = scrolls(match);
      }
      return step;
    });
    return { drop, steps };
  }

  function apply(live, p) {
    for (const c of p.drop) live.removeChild(c);
    let cursor = live.firstChild;
    for (const s of p.steps) {
      const { n, sig } = s;
      let match = s.match;
      if (s.stale) {
        if (s.stale.parentNode === live) live.removeChild(s.stale);
        if (cursor === s.stale) cursor = s.stale.nextSibling;
      }
      if (!match) {
        live.insertBefore(n, cursor);
        if (sig !== null) sigOf.set(n, sig);
        else adopt(n);
        continue;
      }
      if (match !== cursor) live.insertBefore(match, cursor);
      else cursor = cursor.nextSibling;
      if (s.inner) {
        // A container whose children are the components: keep it, take the
        // new attributes, reconcile inside.
        syncAttributes(match, n);
        apply(match, s.inner);
        if (s.list === undefined) listSig.delete(match);
        else listSig.set(match, s.list);
        continue;
      }
      if (s.keep || !s.replace) continue;   // the same component: untouched
      replace(live, match, n, s.saved);
      if (sig === null) adopt(n);
      else sigOf.set(n, sig);
    }
    while (cursor) {
      const next = cursor.nextSibling;
      live.removeChild(cursor);
      cursor = next;
    }
  }

  // Reconcile live.childNodes against fresh.childNodes. Fresh nodes are moved
  // into the live tree, so `fresh` is emptied as a side effect.
  function children(live, fresh) { apply(live, plan(live, fresh)); }

  // A container placed whole: its children become components of their own.
  function adopt(n) {
    if (always(n)) { sigOf.set(n, REPLACE); return; }
    if (!recursive(n)) { sigOf.set(n, sigFor(n)); return; }
    const d = declared.get(n);
    if (d !== undefined) listSig.set(n, d);
    for (let c = n.firstChild; c; c = c.nextSibling) adopt(c);
  }

  function syncAttributes(keep, fresh) {
    for (let i = keep.attributes.length - 1; i >= 0; i--) {
      const name = keep.attributes[i].name;
      if (!fresh.hasAttribute(name)) keep.removeAttribute(name);
    }
    for (let i = 0; i < fresh.attributes.length; i++) {
      const { name, value } = fresh.attributes[i];
      if (keep.getAttribute(name) !== value) keep.setAttribute(name, value);
    }
  }

  /* A detached element of the view's kind to build into, and the reconcile
     of the live view against it. Nothing is held between the two, so a
     renderer that returns early after `stage` leaves nothing behind. */
  function stage(view) { return view.ownerDocument.createElement(view.nodeName); }
  function commit(view, staged) {
    if (staged && staged !== view) {
      children(view, staged);
    }
    drawn.set(view, Array.from(view.childNodes));
    return view;
  }

  /* stage, build, commit. Returns the live view. */
  function render(view, build) {
    const staged = stage(view);
    build(staged);
    return commit(view, staged);
  }

  const api = { same, invalidate, stage, commit, render, deepSame, sig, sign, signList, _hash: hashTree };
  g.Morph = api;
  return api;
}

if (typeof window !== "undefined") installMorph(window);
if (typeof module !== "undefined" && module.exports) module.exports = { installMorph };
