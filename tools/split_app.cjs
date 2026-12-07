#!/usr/bin/env node
/* Move top-level declarations out of web/static/app.js into a classic-script
   module that node can require, and check the invariants that keep the move
   a pure move. The pattern and the procedure are in docs/web-modules.md.

     node tools/split_app.cjs move --to <name>.js NAME [NAME ...]
     node tools/split_app.cjs check [--against REV]

   `move` cuts each named top-level `function` or single `const` out of
   app.js with the comment block directly above it, appends it unchanged to
   static/<name>.js (created with the module header when absent) and rewrites
   that file's export line. A name already in the module is left alone, so a
   rerun is a no-op. `let`, `var`, classes and multi-name declarations are
   refused: a module owns no mutable state that app.js also writes.

   `check` holds every module (a static/*.js file carrying MODULE_MARK):
     - its top level is `function`s, `const`s and the export line, nothing
       else, and the export line names exactly its top-level functions;
     - no top-level name it declares is declared again in app.js or in any
       script index.html loads (a second declaration would win silently);
     - it uses no top-level name of app.js or of another loaded script, so
       `require` gives working functions without a browser;
     - every page that loads static/app.js loads it earlier, and earlier than
       any other script that names one of its declarations;
     - `require` returns exactly those functions.
   With --against REV it also compares to REV: the multiset of top-level
   names over app.js and the modules is unchanged, and each declaration that
   now sits in a module has the same text it had in app.js.

   Parsing uses the acorn copy bundled inside node (`--expose-internals`); the
   script re-runs itself with that flag. No package.json, no install. */
"use strict";
const fs = require("fs");
const path = require("path");
const { spawnSync, execFileSync } = require("child_process");

if (!process.execArgv.includes("--expose-internals")) {
  const r = spawnSync(process.execPath, ["--expose-internals", __filename, ...process.argv.slice(2)],
                      { stdio: "inherit" });
  process.exit(r.status === null ? 1 : r.status);
}
const acorn = require("internal/deps/acorn/acorn/dist/acorn");

const REPO = path.resolve(__dirname, "..");
const MODULE_MARK = "Moved out of app.js by tools/split_app.cjs";
const EXPORT_HEAD = 'if (typeof module !== "undefined" && module.exports) ';

class Refusal extends Error {}

/* Text is handled with LF line ends. A Windows checkout (core.autocrlf) has
   CRLF in the working tree while `git show` gives the LF blob, and every
   offset and pattern below counts "\n"; a file written back keeps the line
   ends it was read with. */
const lf = (text) => text.replace(/\r\n/g, "\n");
function readText(file) { return lf(fs.readFileSync(file, "utf8")); }
function isCrlf(file) { return fs.existsSync(file) && fs.readFileSync(file, "utf8").includes("\r\n"); }
function writeText(file, text, crlf) { fs.writeFileSync(file, crlf ? text.replace(/\n/g, "\r\n") : text); }

function parse(src, file) {
  const comments = [];
  try {
    const ast = acorn.parse(src, { ecmaVersion: "latest", sourceType: "script", onComment: comments });
    return { ast, comments };
  } catch (e) {
    throw new Refusal(`${file}: does not parse: ${e.message}`);
  }
}

function patternNames(p, out = []) {
  if (!p) return out;
  if (p.type === "Identifier") out.push(p.name);
  else if (p.type === "ObjectPattern") for (const q of p.properties) patternNames(q.type === "RestElement" ? q.argument : q.value, out);
  else if (p.type === "ArrayPattern") for (const q of p.elements) patternNames(q, out);
  else if (p.type === "RestElement") patternNames(p.argument, out);
  else if (p.type === "AssignmentPattern") patternNames(p.left, out);
  return out;
}

/* [{name, kind, node}] for each name a top-level statement declares. */
function topLevel(ast) {
  const out = [];
  for (const node of ast.body) {
    if (node.type === "FunctionDeclaration") out.push({ name: node.id.name, kind: "function", node });
    else if (node.type === "ClassDeclaration") out.push({ name: node.id.name, kind: "class", node });
    else if (node.type === "VariableDeclaration") {
      for (const d of node.declarations) for (const name of patternNames(d.id)) out.push({ name, kind: node.kind, node });
    }
  }
  return out;
}

/* The span a declaration moves with: from the start of the line of the first
   comment directly above it (no blank line between) to the end of its last
   line, newline included. Refused when the lines hold anything else. */
function spanOf(src, node, comments, file) {
  let start = node.start;
  for (let i = comments.length - 1; i >= 0; i--) {
    const c = comments[i];
    if (c.end > start) continue;
    const gap = src.slice(c.end, start);
    if (!/^[ \t]*\n?[ \t]*$/.test(gap)) break;
    const lineStart = src.lastIndexOf("\n", c.start - 1) + 1;
    if (src.slice(lineStart, c.start).trim()) break;
    start = c.start;
  }
  const a = src.lastIndexOf("\n", start - 1) + 1;
  if (src.slice(a, start).trim()) throw new Refusal(`${file}: something precedes ${nameOf(node)} on its line`);
  let b = src.indexOf("\n", node.end);
  b = b < 0 ? src.length : b + 1;
  const rest = src.slice(node.end, b);
  if (!/^\s*(\/\/.*|\/\*.*\*\/\s*)?\s*$/.test(rest)) throw new Refusal(`${file}: something follows ${nameOf(node)} on its line`);
  return [a, b];
}
const nameOf = (node) => (node.id ? node.id.name : node.declarations.map((d) => patternNames(d.id).join(",")).join(","));

/* ---- free names: what a module reads that it does not declare ---------- */
function declaredIn(body, out) {
  // names a function body declares, not crossing into nested functions
  const visit = (n) => {
    if (!n || typeof n.type !== "string") return;
    if (n.type === "FunctionDeclaration") { out.add(n.id.name); return; }
    if (n.type === "FunctionExpression" || n.type === "ArrowFunctionExpression") return;
    if (n.type === "ClassDeclaration") out.add(n.id.name);
    if (n.type === "VariableDeclaration") for (const d of n.declarations) for (const x of patternNames(d.id)) out.add(x);
    if (n.type === "CatchClause" && n.param) for (const x of patternNames(n.param)) out.add(x);
    for (const k of Object.keys(n)) {
      const v = n[k];
      if (Array.isArray(v)) v.forEach(visit); else if (v && typeof v.type === "string") visit(v);
    }
  };
  visit(body);
  return out;
}

function freeNames(ast) {
  const free = new Set();
  const scopes = [declaredIn(ast, new Set())];
  const bound = (name) => scopes.some((s) => s.has(name));
  const walk = (n, parent, key) => {
    if (!n || typeof n.type !== "string") return;
    switch (n.type) {
      case "Identifier":
        if (!bound(n.name)) free.add(n.name);
        return;
      case "MemberExpression":
        walk(n.object);
        if (n.computed) walk(n.property);
        return;
      case "Property": case "MethodDefinition": case "PropertyDefinition":
        if (n.computed) walk(n.key);
        walk(n.value);
        return;
      case "LabeledStatement": walk(n.body); return;
      case "BreakStatement": case "ContinueStatement": case "MetaProperty": return;
      case "FunctionDeclaration": case "FunctionExpression": case "ArrowFunctionExpression": {
        const scope = new Set();
        if (n.id && n.type === "FunctionExpression") scope.add(n.id.name);
        for (const p of n.params) for (const x of patternNames(p)) scope.add(x);
        declaredIn(n.body, scope);
        if (n.type !== "ArrowFunctionExpression") scope.add("arguments");
        scopes.push(scope);
        for (const p of n.params) walkPattern(p);
        walk(n.body);
        scopes.pop();
        return;
      }
      case "VariableDeclarator": walkPattern(n.id); walk(n.init); return;
      case "CatchClause": if (n.param) walkPattern(n.param); walk(n.body); return;
      case "ClassDeclaration": case "ClassExpression": walk(n.superClass); walk(n.body); return;
    }
    for (const k of Object.keys(n)) {
      const v = n[k];
      if (Array.isArray(v)) v.forEach((c) => walk(c)); else if (v && typeof v.type === "string") walk(v);
    }
  };
  // a pattern's names are declarations; its defaults and computed keys are reads
  const walkPattern = (p) => {
    if (!p) return;
    if (p.type === "AssignmentPattern") { walkPattern(p.left); walk(p.right); }
    else if (p.type === "ObjectPattern") for (const q of p.properties) {
      if (q.type === "RestElement") walkPattern(q.argument);
      else { if (q.computed) walk(q.key); walkPattern(q.value); }
    }
    else if (p.type === "ArrayPattern") p.elements.forEach(walkPattern);
    else if (p.type === "RestElement") walkPattern(p.argument);
    else if (p.type !== "Identifier") walk(p);
  };
  for (const stmt of ast.body) walk(stmt);
  return free;
}

/* ---- files ------------------------------------------------------------- */
function staticDir(opts) { return opts.static || path.join(REPO, "src", "claude_launcher", "web", "static"); }

function moduleFiles(dir) {
  return fs.readdirSync(dir).filter((f) => f.endsWith(".js") && f !== "app.js")
    .filter((f) => readText(path.join(dir, f)).includes(MODULE_MARK)).sort();
}

/* the html pages in `dir` that load static/app.js, with their script list */
function pages(dir) {
  return fs.readdirSync(dir).filter((f) => f.endsWith(".html")).map((f) => {
    const html = readText(path.join(dir, f));
    const scripts = [...html.matchAll(/<script\b[^>]*\bsrc="([^"]+)"/g)].map((m) => m[1]);
    return { file: f, scripts };
  }).filter((p) => p.scripts.includes("static/app.js"));
}

function exportLine(names) {
  const one = `${EXPORT_HEAD}module.exports = { ${names.join(", ")} };`;
  if (one.length <= 100) return one + "\n";
  const rows = [];
  let row = "";
  for (const n of names) {
    const next = row ? `${row} ${n},` : `${n},`;
    if (next.length > 94 && row) { rows.push(row); row = `${n},`; } else row = next;
  }
  if (row) rows.push(row);
  return `${EXPORT_HEAD}module.exports = {\n${rows.map((r) => "  " + r).join("\n")}\n};\n`;
}

function moduleHeader() {
  return `/* ${MODULE_MARK} (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */
`;
}

/* ---- move -------------------------------------------------------------- */
function move(opts, names) {
  const dir = staticDir(opts);
  if (!opts.to || !/^[\w.-]+\.js$/.test(opts.to) || opts.to === "app.js") throw new Refusal("--to <name>.js is required");
  const appPath = path.join(dir, "app.js"), modPath = path.join(dir, opts.to);
  const appCrlf = isCrlf(appPath), modCrlf = isCrlf(modPath);
  let app = readText(appPath);
  const exists = fs.existsSync(modPath);
  let mod = exists ? readText(modPath) : moduleHeader();
  if (exists && !mod.includes(MODULE_MARK)) throw new Refusal(`${opts.to} exists and is not a module (no "${MODULE_MARK}")`);
  const modDecl = new Set(exists ? topLevel(parse(mod, opts.to).ast).map((d) => d.name) : []);

  const { ast, comments } = parse(app, "app.js");
  const decls = new Map();
  for (const d of topLevel(ast)) {
    if (decls.has(d.name)) throw new Refusal(`app.js declares ${d.name} twice`);
    decls.set(d.name, d);
  }
  const todo = [];
  for (const name of new Set(names)) {
    const d = decls.get(name);
    if (!d) {
      if (modDecl.has(name)) { console.log(`${name}: already in ${opts.to}`); continue; }
      throw new Refusal(`app.js has no top-level ${name}`);
    }
    if (modDecl.has(name)) throw new Refusal(`${name} is declared in both app.js and ${opts.to}`);
    if (d.kind !== "function" && d.kind !== "const") throw new Refusal(`${name} is a ${d.kind}; only functions and consts move`);
    if (d.kind === "const" && d.node.declarations.length !== 1) throw new Refusal(`${name} shares its const statement with other names`);
    todo.push({ name, node: d.node, span: spanOf(app, d.node, comments, "app.js") });
  }
  if (!todo.length) { console.log("nothing to move"); return; }
  todo.sort((x, y) => x.span[0] - y.span[0]);

  // declarations that sat next to each other in app.js stay next to each other
  const moved = todo.map((t, i) => (i && todo[i - 1].span[1] !== t.span[0] ? "\n" : "")
                                   + app.slice(t.span[0], t.span[1])).join("");
  for (const t of [...todo].reverse()) {
    let [a, b] = t.span;
    // a removed block between two blank lines leaves one blank line, not two
    if ((a < 2 || app[a - 2] === "\n") && app[b] === "\n") b += 1;
    app = app.slice(0, a) + app.slice(b);
  }

  // the module: header and existing items, then the new items, then the export line
  if (exists) {
    const exp = mod.lastIndexOf(EXPORT_HEAD);
    if (exp < 0) throw new Refusal(`${opts.to} has no export line`);
    mod = mod.slice(0, exp).replace(/\s*$/, "\n");
  }
  mod += "\n" + moved.replace(/\n*$/, "\n") + "\n";
  const fnNames = topLevel(parse(mod, opts.to).ast).filter((d) => d.kind === "function").map((d) => d.name);
  mod += exportLine(fnNames);

  writeText(modPath, mod, exists ? modCrlf : appCrlf);
  writeText(appPath, app, appCrlf);
  console.log(`moved ${todo.length} declaration(s), ${moved.split("\n").length - 1} lines, to ${opts.to}`);
}

/* ---- check ------------------------------------------------------------- */
function check(opts) {
  const dir = staticDir(opts);
  const problems = [];
  const app = readText(path.join(dir, "app.js"));
  const appTop = topLevel(parse(app, "app.js").ast);
  const modules = moduleFiles(dir);
  const loaders = pages(dir);
  if (!loaders.length) problems.push(`no page in ${dir} loads static/app.js`);

  // every other script a page loads, by name (vendor code excluded)
  const others = new Map();
  for (const p of loaders) for (const s of p.scripts) {
    if (!s.startsWith("static/") || s.startsWith("static/vendor/")) continue;
    const rel = s.slice("static/".length);
    if (rel === "app.js" || modules.includes(rel) || others.has(rel)) continue;
    const file = path.join(dir, rel);
    if (!fs.existsSync(file)) continue;
    const text = readText(file);
    others.set(rel, { text, top: topLevel(parse(text, rel).ast) });
  }
  const parsed = new Map();  // module -> {text, ast, top}
  for (const rel of modules) {
    const text = readText(path.join(dir, rel));
    try {
      const { ast } = parse(text, rel);
      parsed.set(rel, { text, ast, top: topLevel(ast) });
    } catch (e) { problems.push(e.message); }
  }
  const declaredBy = new Map();  // name -> [file, ...], one entry per declaration
  const add = (name, file) => declaredBy.set(name, [...(declaredBy.get(name) || []), file]);
  for (const d of appTop) add(d.name, "app.js");
  for (const [rel, o] of others) for (const d of o.top) add(d.name, rel);
  for (const [rel, o] of parsed) for (const d of o.top) add(d.name, rel);
  const elsewhere = (name, rel) => {
    const files = [...(declaredBy.get(name) || [])];
    files.splice(files.indexOf(rel), 1);
    return files;
  };

  for (const [rel, { text, ast, top }] of parsed) {
    const fns = top.filter((d) => d.kind === "function").map((d) => d.name);
    const last = ast.body[ast.body.length - 1];
    for (const stmt of ast.body) {
      if (stmt === last) continue;
      const ok = stmt.type === "FunctionDeclaration" || (stmt.type === "VariableDeclaration" && stmt.kind === "const");
      if (!ok) problems.push(`${rel}: top-level ${stmt.type}${stmt.kind ? " " + stmt.kind : ""} at offset ${stmt.start}; a module holds functions and consts only`);
    }
    const lastText = last ? text.slice(last.start, last.end) : "";
    if (!lastText.startsWith(EXPORT_HEAD)) problems.push(`${rel}: does not end with the export line`);
    else {
      const m = /module\.exports\s*=\s*\{([^}]*)\}/.exec(lastText);
      const exported = m ? m[1].split(",").map((s) => s.trim()).filter(Boolean) : [];
      if (JSON.stringify([...exported].sort()) !== JSON.stringify([...fns].sort())) {
        problems.push(`${rel}: exports ${exported.join(", ")} but declares functions ${fns.join(", ")}`);
      }
    }
    for (const d of top) {
      for (const where of elsewhere(d.name, rel)) problems.push(`${d.name} is declared in ${rel} and again in ${where}`);
    }
    const own = new Set(top.map((d) => d.name));
    for (const name of freeNames(ast)) {
      if (own.has(name) || !declaredBy.has(name)) continue;
      problems.push(`${rel}: reads ${name}, which ${declaredBy.get(name).join(", ")} declares; a module is self-contained`);
    }
    for (const p of loaders) {
      const at = p.scripts.indexOf(`static/${rel}`);
      if (at < 0) { problems.push(`${p.file} loads static/app.js but not static/${rel}`); continue; }
      p.scripts.forEach((s, i) => {
        if (i >= at || !s.startsWith("static/") || s.startsWith("static/vendor/")) return;
        const srel = s.slice("static/".length);
        const stext = srel === "app.js" ? app : (others.get(srel) || {}).text;
        if (srel === "app.js") { problems.push(`${p.file}: static/${rel} must load before static/app.js`); return; }
        const used = stext && [...own].find((n) => new RegExp(`(^|[^\\w$.])${n.replace(/\$/g, "\\$")}(?![\\w$])`).test(stext));
        if (used) problems.push(`${p.file}: ${s} names ${used} but loads before static/${rel}`);
      });
    }
    try {
      const file = path.join(dir, rel);
      delete require.cache[require.resolve(file)];
      const got = require(file);
      const keys = Object.keys(got).sort();
      if (JSON.stringify(keys) !== JSON.stringify([...fns].sort())) problems.push(`${rel}: require() gives ${keys.join(", ")}`);
      for (const k of keys) if (typeof got[k] !== "function") problems.push(`${rel}: require().${k} is not a function`);
    } catch (e) {
      problems.push(`${rel}: require() throws: ${e.message}`);
    }
  }
  if (opts.against) problems.push(...against(opts.against, dir, app, modules));
  for (const p of problems) console.error(p);
  console.log(`${modules.length} module(s): ${modules.join(", ") || "none"}; ${problems.length} problem(s)`);
  return problems.length ? 1 : 0;
}

/* the file at REV, or null when REV has no such file */
function gitShow(rev, file) {
  const opts = { cwd: path.dirname(file), encoding: "utf8", maxBuffer: 1 << 28, stdio: ["ignore", "pipe", "ignore"] };
  try { return lf(execFileSync("git", ["show", `${rev}:./${path.basename(file)}`], opts)); }
  catch { return null; }
}

/* top-level names over app.js and the modules at REV against now, and the
   text of each moved declaration against its text at REV */
function against(rev, dir, app, modules) {
  const problems = [];
  const baseApp = gitShow(rev, path.join(dir, "app.js"));
  if (baseApp === null) return [`--against ${rev}: cannot read app.js at ${rev}`];
  const baseParsed = parse(baseApp, `${rev}:app.js`);
  const baseText = new Map(topLevel(baseParsed.ast).map((d) => [d.name, baseApp.slice(d.node.start, d.node.end)]));
  const count = (map, name) => map.set(name, (map.get(name) || 0) + 1);
  const before = new Map(), after = new Map();
  for (const d of topLevel(baseParsed.ast)) count(before, d.name);
  for (const d of topLevel(parse(app, "app.js").ast)) count(after, d.name);
  for (const f of fs.readdirSync(dir).filter((f) => f.endsWith(".js") && f !== "app.js")) {
    const base = gitShow(rev, path.join(dir, f));
    if (base !== null && base.includes(MODULE_MARK)) for (const d of topLevel(parse(base, `${rev}:${f}`).ast)) count(before, d.name);
  }
  for (const rel of modules) {
    const text = readText(path.join(dir, rel));
    for (const d of topLevel(parse(text, rel).ast)) {
      count(after, d.name);
      const was = baseText.get(d.name);
      if (was !== undefined && was !== text.slice(d.node.start, d.node.end)) problems.push(`${d.name}: its text in ${rel} differs from app.js at ${rev}`);
    }
  }
  for (const name of new Set([...before.keys(), ...after.keys()])) {
    const b = before.get(name) || 0, a = after.get(name) || 0;
    if (a !== b) problems.push(`${name}: declared ${b} time(s) at ${rev}, ${a} now (app.js and modules)`);
  }
  console.log(`--against ${rev}: ${before.size} names before, ${after.size} now`);
  return problems;
}

function main(argv) {
  const opts = {}, rest = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--to" || argv[i] === "--against" || argv[i] === "--static") opts[argv[i].slice(2)] = argv[++i];
    else rest.push(argv[i]);
  }
  const cmd = rest.shift();
  try {
    if (cmd === "move") { if (!rest.length) throw new Refusal("move: name at least one declaration"); move(opts, rest); return 0; }
    if (cmd === "check") return check(opts);
    console.error("usage: split_app.cjs move --to <name>.js NAME... | check [--against REV]");
    return 2;
  } catch (e) {
    if (e instanceof Refusal) { console.error(`refused: ${e.message}`); return 3; }
    throw e;
  }
}
process.exit(main(process.argv.slice(2)));
