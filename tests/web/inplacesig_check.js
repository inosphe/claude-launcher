/* A signed component declares every value its builder reads
   (claunch-t3v77.3).

   `morphSign(builder(args), ...values)` hands the reconcile the values a
   component was built from, and morph.js keeps or replaces the component by
   their hash alone -- the subtree is never read back. A value the builder
   reads and the declaration leaves out is a change the page does not show:
   the old copy stays while only that value moves (morph_check part 9 pins
   that behaviour). This check reads every `morphSign(` call off app.js and
   holds it to two rules:
     1. every argument of the builder call is among the declared values,
        written the same way;
     2. every piece of module state the builder reads, directly or through
        the functions it calls, is named in the declared values. Module
        state is what inplacefields_check calls it: a module-level `let`, a
        `const` Set or Map, and a `const` object or array literal some
        function writes in place (SEQ, whose `lane` the trace draw sets);
     3. a builder that reads the clock (Date.now(), new Date(),
        performance.now()) declares a value named for it (`now`, `clock`):
        a relative time moves while no other input does.
   The functions a builder reaches are followed through every call to a
   function app.js defines, with listener bodies (`addEventListener(...)`)
   left out: a listener reads state when it fires, and what it read at draw
   time is in the closure's locals, which rule 1 covers.

   Part 3 runs both rules on copies of the source with one declared value
   taken out and expects each to be reported -- a check that cannot fail
   would pass a missing input as well. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
/* app.js plus the modules whose names its functions read (docs/web-modules.md):
   the audit follows a builder's reads into them */
const SRC = ["app.js", "seq-helpers.js"]
  .map((f) => fs.readFileSync(path.join(STATIC, f), "utf8")).join("\n");

// A body with its string text and comments blanked, so a class name or a
// label does not read as a variable of that name. ${...} stay code.
/* audit() blanks the whole of app.js once per call and is called eight
   times, so this loop was most of the script's CPU and nearly all of its
   garbage while it appended one character at a time. It now appends runs:
   plain code outside any template literal is copied a slice at a time, and
   a stretch of template text becomes one run of spaces (an escape still
   blanks both of its characters). The state machine and its output are the
   original's, character for character (claunch-lefli). */
function codeOf(body) {
  let out = "", i = 0;
  const tpl = [];
  const n = body.length;
  while (i < n) {
    const c = body[i];
    if (!tpl.length && c !== "`" && c !== '"' && c !== "'" && c !== "/") {
      let j = i + 1;
      while (j < n) {
        const d = body[j];
        if (d === "`" || d === '"' || d === "'" || d === "/") break;
        j++;
      }
      out += body.slice(i, j); i = j; continue;
    }
    if (tpl.length && tpl[tpl.length - 1] === 0 && c !== "`" && !(c === "$" && body[i + 1] === "{")) {
      let j = i;
      while (j < n) {
        const d = body[j];
        if (d === "`" || (d === "$" && body[j + 1] === "{")) break;
        j += d === "\\" ? 2 : 1;
      }
      out += " ".repeat(j - i); i = j; continue;
    }
    if (c === "`") {
      if (tpl.length && tpl[tpl.length - 1] === 0) tpl.pop(); else tpl.push(0);
      out += " "; i++; continue;
    }
    if (c === "$" && body[i + 1] === "{" && tpl.length && tpl[tpl.length - 1] === 0) {
      tpl.push(1); out += " ("; i += 2; continue;
    }
    if (tpl.length && tpl[tpl.length - 1] > 0) {
      if (c === "{") tpl[tpl.length - 1]++;
      else if (c === "}") {
        if (--tpl[tpl.length - 1] === 0) { tpl.pop(); out += ") "; i++; continue; }
      }
    }
    if (c === '"' || c === "'") {
      let j = i + 1;
      while (j < n && body[j] !== c && body[j] !== "\n") j += body[j] === "\\" ? 2 : 1;
      out += " ".repeat(j - i + 1); i = j + 1; continue;
    }
    if (c === "/" && body[i + 1] === "/") {
      const end = body.indexOf("\n", i);
      const stop = end < 0 ? n : end;
      out += " ".repeat(stop - i); i = stop;
      continue;
    }
    if (c === "/" && body[i + 1] === "*") {
      const end = body.indexOf("*/", i + 2);
      const stop = end < 0 ? n : end + 2;
      out += " ".repeat(stop - i); i = stop; continue;
    }
    out += c; i++;
  }
  return out;
}

// The index just past the bracket that closes the one at `i`.
function close(text, i) {
  const open = text[i], shut = { "(": ")", "[": "]", "{": "}" }[open];
  let d = 0;
  for (let j = i; j < text.length; j++) {
    if (text[j] === open) d++;
    else if (text[j] === shut && --d === 0) return j + 1;
  }
  throw new Error(`unclosed ${open} at ${i}`);
}

// Top-level comma-separated pieces of an argument list's inside.
function args(inside) {
  const out = [];
  let d = 0, from = 0;
  for (let j = 0; j < inside.length; j++) {
    const c = inside[j];
    if ("([{".includes(c)) d++;
    else if (")]}".includes(c)) d--;
    else if (c === "," && !d) { out.push(inside.slice(from, j).trim()); from = j + 1; }
  }
  const last = inside.slice(from).trim();
  if (last) out.push(last);
  return out;
}

// Listener bodies blanked: what a handler reads, it reads when it fires.
/* The same function bodies go through here once per site that reaches them
   and again for each report, on every one of audit()'s eight calls; a
   mutant changes one body, so the rest are kept by their text. */
const drawTimeKept = new Map();
function drawTime(code) {
  let hit = drawTimeKept.get(code);
  if (hit === undefined) { hit = blankListeners(code); drawTimeKept.set(code, hit); }
  return hit;
}
function blankListeners(code) {
  let out = code;
  for (let at = out.indexOf(".addEventListener("); at >= 0; at = out.indexOf(".addEventListener(", at + 1)) {
    const open = at + ".addEventListener".length;
    const end = close(out, open);
    out = out.slice(0, open + 1) + " ".repeat(end - open - 2) + out.slice(end - 1);
  }
  return out;
}

function audit(src) {
  const code = codeOf(src);
  const defs = new Map();
  const re = /^(?:async )?function (\w+)\(/gm;
  let m;
  while ((m = re.exec(code))) {
    const params = close(code, m.index + m[0].length - 1);
    const body = code.indexOf("{", params);
    defs.set(m[1], code.slice(m.index, close(code, body)));
  }
  const containers = [...code.matchAll(/^(?:const|let) (\w+) = new (?:Set|Map)\(/gm)].map((x) => x[1]);
  const ACC = String.raw`(?:\.\w+|\[[^\]\n]*\])`;
  const writtenInPlace = (v) => {
    const w = new RegExp(String.raw`(?<![\w$.])${v}${ACC}+\s*(?:=(?![=>])|\+=|-=|\|\|=|&&=|\?\?=|\+\+|--)|(?<![\w$.])${v}${ACC}*\.(?:push|splice|pop|shift|unshift|sort|reverse|set|add|delete|clear|fill)\(|delete\s+${v}${ACC}`);
    // every alternative of `w` spells `v` out, so a body without it cannot match
    for (const body of defs.values()) if (body.includes(v) && w.test(body)) return true;
    return false;
  };
  const literals = [...code.matchAll(/^const (\w+) = [{[]/gm)].map((x) => x[1]).filter(writtenInPlace);
  const state = [...new Set([...code.matchAll(/^let (\w+)/gm)].map((x) => x[1]).concat(containers, literals))];

  const sites = [];
  const problems = [];
  for (const c of code.matchAll(/(?<![\w$.])morphSign\(/g)) {
    const open = c.index + c[0].length - 1;
    if (/function\s+$/.test(code.slice(Math.max(0, c.index - 12), c.index))) continue;   // the definition
    const all = args(code.slice(open + 1, close(code, open) - 1));
    const where = `morphSign at line ${code.slice(0, c.index).split("\n").length}`;
    const call = all[0] && all[0].match(/^(\w+)\(([\s\S]*)\)$/);
    if (!call || !defs.has(call[1])) {
      problems.push(`${where}: the first argument must be a call to a builder app.js defines`);
      continue;
    }
    const builder = call[1];
    const declared = all.slice(1);
    const text = declared.join(" , ");
    const site = { where, builder, declared, reach: new Set(), reads: new Set() };
    sites.push(site);
    // 1. the builder's own arguments
    for (const a of args(call[2])) {
      if (declared.includes(a)) continue;
      // or a signature of it taken beforehand: `const x = morphSig(a)`
      const pre = declared.some((d) => /^\w+$/.test(d) && new RegExp(
        String.raw`\b(?:const|let)\s+${d}\s*=\s*morphSig\(\s*${a.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\s*\)`).test(code));
      if (!pre) problems.push(`${where}: ${builder}'s argument \`${a}\` is not declared`);
    }
    // 2. module state read on the way
    const q = [builder];
    while (q.length) {
      const f = q.shift();
      if (site.reach.has(f) || !defs.has(f)) continue;
      site.reach.add(f);
      const body = drawTime(defs.get(f));
      for (const id of body.match(/\b[A-Za-z_]\w*(?=\s*\()/g) || []) {
        if (defs.has(id) && !site.reach.has(id)) q.push(id);
      }
      for (const v of state) {
        if (!body.includes(v)) continue;   // the pattern below spells `v` out
        if (!new RegExp(`(?<![.\\w$])${v}\\b`).test(body)) continue;
        if (new RegExp(`\\b(?:const|let|var)\\s+${v}\\b|[(,]\\s*${v}\\s*[,)=]`).test(body.slice(0, body.indexOf("{") + 1))) continue;
        if (new RegExp(`\\b(?:const|let|var)\\s+${v}\\b`).test(body)) continue;   // a local of that name
        site.reads.add(v);
      }
    }
    // 3. the clock: a row that says "3m ago" moves while no input does
    const clocked = [...site.reach].filter((f) => /\bDate\.now\(|\bnew Date\(\s*\)|\bperformance\.now\(/.test(drawTime(defs.get(f))));
    if (clocked.length && !declared.some((d) => /\b(?:now|clock)\w*\b/i.test(d))) {
      problems.push(`${where}: ${builder} reads the clock (through ${clocked.join(", ")}) and declares no time value`);
    }
    for (const v of site.reads) {
      if (!new RegExp(`(?<![.\\w$])${v}\\b`).test(text)) {
        problems.push(`${where}: ${builder} reads module state \`${v}\` (through ${[...site.reach].filter((f) => new RegExp(`(?<![.\\w$])${v}\\b`).test(drawTime(defs.get(f)))).join(", ")}) that is not declared`);
      }
    }
  }
  return { sites, problems };
}

/* ---- 1./2. the shipped source -------------------------------------- */
const { sites, problems } = audit(SRC);
assert.deepEqual(problems, [], "a signed component leaves out a value its builder reads -- "
  + "declare it in the morphSign call, or the page keeps the stale copy while it moves");
// The sites this check was written for, so a rename that leaves the check
// reading nothing does not pass by saying nothing.
const byBuilder = new Map(sites.map((s) => [s.builder, s]));
for (const b of ["seqRow", "seqHeadSvg", "reportsRow"]) assert.ok(byBuilder.has(b), `app.js signs ${b}`);
assert.ok(byBuilder.get("seqRow").reach.has("seqMsgRow"), "the walk reaches seqMsgRow");
assert.deepEqual([...byBuilder.get("seqRow").reads].sort(), ["SEQ", "traceOpen"],
  "what seqRow reads besides its arguments");

/* ---- 3. a missing value is reported -------------------------------- */
// Each mutant drops one declared value from one site; both rules must see it.
const mutants = [
  ["const laneSig = morphSig(lanes);", "const laneSig = morphSig(events);", /argument `lanes` is not declared/],
  ["SEQ.lane, !!(ev.msg && traceOpen.has(ev.msg.id)));", "SEQ.lane);", /reads module state `traceOpen`/],
  ["ev, laneSig, rowWidth,\n      SEQ.lane", "ev, laneSig,\n      SEQ.lane", /argument `rowWidth` is not declared/],
  ["ev, laneSig, rowWidth,\n      SEQ.lane", "laneSig, rowWidth,\n      SEQ.lane", /argument `ev` is not declared/],
  ["morphSign(seqHeadSvg(lanes), lanes, SEQ.lane)", "morphSign(seqHeadSvg(lanes), lanes)", /seqHeadSvg reads module state `SEQ`/],
];
for (const [from, to, want] of mutants) {
  assert.ok(SRC.includes(from), `mutant anchor is in app.js: ${JSON.stringify(from)}`);
  const found = audit(SRC.replace(from, to)).problems;
  assert.ok(found.some((p) => want.test(p)), `dropping a declared value is reported (${want}); got ${JSON.stringify(found)}`);
}

// Round 1 and 2's misses, put through a signed builder: the invite ticket
// (a module `let` the renderer read and its inputs left out) and the
// Workspaces refresh state (a `const` literal written in place).
const extra = `
function probeInvite(x) { return el("span", null, meshInviteCodes[x] || ""); }
function probeRefresh(x) { return el("span", null, wsRefreshAll.active ? x : ""); }
function probeDraw(x) {
  morphSign(probeInvite(x), x);
  morphSign(probeRefresh(x), x);
  morphSign(probeInvite(x), x, meshInviteCodes[x]);
  morphSign(probeRefresh(x), x, wsRefreshAll.active);
}
`;
const clockProbe = `
function probeAge(x) { return el("span", null, String(Date.now() - x)); }
function probeAgeDraw(x, nowMs) { morphSign(probeAge(x), x); morphSign(probeAge(x), x, nowMs); }
`;
const clockHits = audit(SRC + clockProbe).problems.filter((p) => /probeAge/.test(p));
assert.equal(clockHits.length, 1, `a clock read with no time value is reported once: ${JSON.stringify(clockHits)}`);
assert.match(clockHits[0], /reads the clock/);
const probe = audit(SRC + extra).problems.filter((p) => /probe/.test(p));
assert.equal(probe.length, 2, `the two undeclared reads are reported, the declared ones are not: ${JSON.stringify(probe)}`);
assert.ok(probe.some((p) => /probeInvite reads module state `meshInviteCodes`/.test(p)));
assert.ok(probe.some((p) => /probeRefresh reads module state `wsRefreshAll`/.test(p)));

console.log(`inplacesig_check: ok (${sites.length} signed sites)`);
