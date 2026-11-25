/* The Workspaces page's pull-request remotes card (claunch-5xqhd), run against
   the real ghRemotesCard from app.js.

   The Settings card answered "which remote lands your pull requests" with
   `git config claunch.pr.remote <remote name>` -- a placeholder the reader had
   to translate into one of their own remotes. The daemon now spells the line
   with the repository's path and a remote it actually has (/api/tools/gh's
   `repositories[].pr.command`), and the same answer is drawn per workspace on
   the Workspaces page. What has to hold:

   * a repository whose key is set draws no command at all;
   * an unset one draws THE DAEMON'S command text, not a copy of it here, and
     the copy button copies exactly that string -- a second spelling in app.js
     would pass a test that only looked for "git config";
   * no placeholder survives anywhere in the card;
   * a key that names a missing or local remote is drawn as the problem it is,
     with its own command;
   * the page actually appends the card (a card nobody draws is a card nobody
     sees). */
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("node:assert/strict");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.search(new RegExp(`(async )?function ${name}\\(`));
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

function el(tag, cls, text) {
  const node = {
    tag,
    cls: cls || "",
    text: text === undefined ? "" : String(text),
    textContent: "",
    title: "",
    type: "",
    disabled: false,
    children: [],
    handlers: {},
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); },
  };
  node.classList = { add(c) { node.cls = node.cls ? node.cls + " " + c : c; } };
  return node;
}

function flat(n, out = []) {
  out.push(n);
  for (const c of n.children || []) flat(c, out);
  return out;
}
const deepText = (n) => n.text + n.textContent +
  (n.children || []).map(deepText).join("");
const textOf = (n) => flat(n).map(deepText).join(" ");

const ctx = {
  el,
  tx: (key) => `tx:${key}`,
  navigator: { clipboard: { writeText: (t) => { ctx.copied = t; } } },
};
vm.createContext(ctx);
vm.runInContext(
  "let ghStatus = null;\nlet ghError = '';\nlet ghChecking = false;\n" +
  "function refreshGhStatus() { this.refreshed = (this.refreshed || 0) + 1; }\n" +
  slice("ghRemotesCard") +
  "\nthis.card = ghRemotesCard;" +
  "\nthis.set = (st, err) => { ghStatus = st; ghError = err || ''; };" +
  "\nthis.setChecking = (v) => { ghChecking = v; };",
  ctx
);

const HOST = { host: "github.ncsoft.com", authenticated: true, account: "me",
               detail: "ok", repositories: ["alpha"] };

function payload(pr, remotes) {
  return {
    client: { installed: true, path: "C:/bin/gh.exe", version: "2.103.3" },
    hosts: [HOST],
    repositories: [{ name: "alpha", path: "/r/alpha", remotes,
                     pr }],
    guide: [],
    ready: false,
  };
}

/* ---- 1. a configured repository draws the remote, and no command -------- */
ctx.set(payload(
  { configured: true, remote: "origin", suggest: null, command: null,
    remotes: ["origin"], error: null, path: "/r/alpha" },
  [{ host: "github.ncsoft.com", remote: "origin", slug: "o/r",
     configured: true, base: "master" }],
));
let card = ctx.card();
let text = textOf(card);
assert.ok(/origin → github\.ncsoft\.com\/o\/r/.test(text),
  `the configured remote is not named: ${text}`);
assert.ok(/claunch\.pr\.remote, base master/.test(text),
  `the configured row does not say the key is set: ${text}`);
assert.ok(!text.includes("git -C"),
  `a configured repository offered a git config command: ${text}`);

/* ---- 2. an unset one draws the daemon's own command, and copies it ----- */
const COMMAND = "git -C F:/works/alpha config claunch.pr.remote origin";
ctx.set(payload(
  { configured: false, remote: null, suggest: "origin", command: COMMAND,
    remotes: ["ghe", "origin"], error: null, path: "F:/works/alpha" },
  [{ host: "ghe.example.com", remote: "ghe", slug: "t/r", configured: false, base: "master" },
   { host: "github.com", remote: "origin", slug: "o/r", configured: false, base: "master" }],
));
card = ctx.card();
text = textOf(card);
assert.ok(text.includes(COMMAND),
  `the daemon's command is not on the card; drew: ${text}`);
assert.ok(!/<\s*remote name\s*>|<an existing remote>/.test(text),
  `a placeholder is still drawn: ${text}`);
assert.ok(/GitHub remotes here: ghe, origin/.test(text),
  `the alternatives were not named: ${text}`);
const code = flat(card).find((n) => n.text === COMMAND);
assert.ok(code && code.tag === "code", "the command is not drawn as a code line");
const copy = flat(card).find((n) => n.text === "copy");
assert.ok(copy, "the command has no copy button");
copy.handlers.click[0]();
assert.equal(ctx.copied, COMMAND, "copy did not use the daemon's command");

/* ---- 3. a key naming a missing remote is drawn as the problem ---------- */
ctx.set(payload(
  { configured: false, remote: null, suggest: "origin",
    command: "git -C /r/alpha config claunch.pr.remote origin",
    remotes: ["origin"],
    error: "claunch.pr.remote = 'gone', but this repository has no GitHub remote of that name",
    path: "/r/alpha" },
  [{ host: null, remote: "gone", slug: null, configured: true, base: "master",
     error: "claunch.pr.remote = 'gone', but this repository has no GitHub remote of that name",
     remotes: ["origin"] }],
));
text = textOf(ctx.card());
assert.ok(/does not name a usable remote/.test(text),
  `a broken key is drawn as merely unset: ${text}`);
assert.ok(text.includes("git -C /r/alpha config claunch.pr.remote origin"),
  `a broken key has no repair line: ${text}`);

/* ---- 4. no repository: the card says why it is empty ------------------- */
ctx.set({ client: { installed: true, version: "2.103.3" }, hosts: [], repositories: [],
          guide: [], ready: false });
text = textOf(ctx.card());
assert.ok(text.includes("tx:settings.ghCard.nothing-to-run-yet"),
  `an empty card drew no explanation: ${text}`);

/* ---- 5. the daemon unreachable is said, not swallowed ------------------ */
ctx.set(null, "HTTP 502");
assert.ok(textOf(ctx.card()).includes("HTTP 502"),
  "a failed /api/tools/gh was drawn as an empty card");

/* ---- 6. the Workspaces page appends the card --------------------------- */
const page = slice("workspacesPanel");
assert.ok(/ghRemotesCard\(\)/.test(page),
  "workspacesPanel no longer draws the pull-request remotes card");

console.log("workspaceremote_check: ok");
