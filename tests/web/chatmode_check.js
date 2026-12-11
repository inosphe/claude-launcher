/* Chat mode (chat-mode.js, claunch-w4264): the shared filter, the message
   renderer, and the wiring that puts the pane beside the terminal and the
   checkboxes on the HTML view.

   chat-mode.js is evaluated as shipped in a context with a stub DOM; the
   HTML view's applyTranscriptFilter is sliced out of app.js and driven
   against a stub pane. */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const chatSrc = fs.readFileSync(path.join(STATIC, "chat-mode.js"), "utf8");
const appSrc = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
const toolbar = fs.readFileSync(path.join(STATIC, "toolbar.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "chat-mode.css"), "utf8");

let failures = 0;
let ran = 0;
function check(what, cond, extra) {
  ran += 1;
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${what}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

/* ---- stub DOM ---- */
function mkel(tag) {
  const n = {
    tagName: String(tag).toUpperCase(), children: [], dataset: {}, className: "",
    textContent: "", open: false, listeners: {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); },
      toggle(c, on) { if (on === undefined) on = !this._s.has(c); if (on) this._s.add(c); else this._s.delete(c); return on; },
    },
    append(...kids) { for (const k of kids) this.children.push(k); },
    appendChild(k) { this.children.push(k); return k; },
    replaceChildren(...kids) { this.children = kids; },
    setAttribute() {}, addEventListener(ev, fn) { this.listeners[ev] = fn; },
    querySelectorAll() { return []; },
  };
  return n;
}
function text(n) {
  return [n.textContent || "", ...n.children.map(text)].join(" ");
}
function find(n, pred) {
  if (pred(n)) return n;
  for (const k of n.children) { const f = find(k, pred); if (f) return f; }
  return null;
}

const store = new Map();
const ctx = {
  document: { createElement: mkel, hidden: false },
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
  },
  BASE: "/",
  console,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(chatSrc, ctx);
const F = ctx.ChatFilter;
const M = ctx.ChatMode;

/* ---- ChatFilter ---- */
check("default shows everything", F.shows(F.DEFAULT, "thinking") && F.shows(F.DEFAULT, "tool"));
check("prose is never filtered", F.shows({ thinking: false, tools: false }, "text"));
check("tools group covers both block shapes",
  ["tool", "tool_use", "tool_result"].every((t) => F.groupOf(t) === "tools"));
check("thinking off hides thinking only",
  !F.shows({ thinking: false, tools: true }, "thinking") && F.shows({ thinking: false, tools: true }, "tool_use"));
check("onlyOf: prose present -> ''", F.onlyOf(["text", "tool_use"]) === "");
check("onlyOf: all tools -> tools", F.onlyOf(["tool_use", "tool_result"]) === "tools");
check("onlyOf: thinking only", F.onlyOf(["thinking"]) === "thinking");
check("onlyOf: tools and thinking -> quiet", F.onlyOf(["thinking", "tool_use"]) === "quiet");
check("onlyOf: nothing -> ''", F.onlyOf([]) === "");
check("parse drops junk field by field",
  JSON.stringify(F.parse('{"thinking": "no", "tools": false}')) === JSON.stringify({ thinking: true, tools: false }));
check("parse survives garbage", F.parse("{{{").thinking === true);
F.save("chat", { thinking: false, tools: true });
check("save/load round trip per scope", F.load("chat").thinking === false && F.load("html").thinking === true);
check("keys are per surface", F.keyOf("chat") !== F.keyOf("html"));

/* ---- renderMessage ---- */
const turn = {
  id: "m1-0", role: "assistant", ts: "2026-11-12T00:00:00Z", sidechain: false,
  blocks: [
    { type: "thinking", text: "consider" },
    { type: "tool", name: "Bash", id: "t1",
      input: { text: '{"command": "ls -la"}', clipped: false },
      result: { text: "a.py", clipped: false, error: false } },
    { type: "text", text: "two files" },
  ],
};
const all = M.renderMessage(turn, F.DEFAULT, false);
check("assistant bubble class", all.className.includes("chatm-asst"));
check("all three blocks drawn", all.children.length === 4, all.children.length);  // head + 3
check("tool card names the tool and its command",
  /Bash/.test(text(all)) && /ls -la/.test(text(all)));
check("finished tool card is marked done",
  !!find(all, (n) => /chatm-tool-done/.test(n.className)));
const noTools = M.renderMessage(turn, { thinking: true, tools: false }, false);
check("tools off drops the card, keeps prose",
  !find(noTools, (n) => /chatm-tool/.test(n.className)) && /two files/.test(text(noTools)));
const quiet = { ...turn, blocks: turn.blocks.slice(0, 2) };
check("a message with nothing left to show is not drawn",
  M.renderMessage(quiet, { thinking: false, tools: false }, false) === null);
const pending = { ...turn, blocks: [{ type: "tool", name: "Read", id: "t2", input: { text: "{}" }, result: null }] };
check("a call without its result yet reads as running",
  /running/.test(text(M.renderMessage(pending, F.DEFAULT, false))));
const orphan = { ...turn, blocks: [{ type: "tool", name: "", id: "t3", input: null, orphan: true,
  result: { text: "x", clipped: true, full: 5000, error: true } }] };
const ob = M.renderMessage(orphan, F.DEFAULT, false);
check("orphan result says its call is out of the window", /above what is loaded/.test(text(ob)));
check("clipped result says how much is held back", /4999 more characters/.test(text(ob)));
check("errored card is marked", !!find(ob, (n) => /chatm-tool-error/.test(n.className)));
const user = M.renderMessage({ id: "u", role: "user", blocks: [{ type: "text", text: "hi" }] }, F.DEFAULT, true);
check("user bubble class", user.className.includes("chatm-user"));

/* claunch deliveries and pastes (claunch-w4264.2): a system message is a
   system line naming its channel and sender, never the user's bubble. */
const sys = M.renderMessage({
  id: "s", role: "system", ts: "2026-11-12T00:00:00Z",
  origin: { source: "claunch", family: "mesh", label: "mesh", senders: ["s29", "s6535-rev"], preview: "착수 확인" },
  blocks: [{ type: "text", text: "mesh: claunch\nbatch: ..." }],
}, F.DEFAULT, true);
check("a delivery is drawn as a system line", /chatm-sys/.test(sys.className) && !/chatm-user/.test(sys.className));
check("its family is on the box", /chatm-fam-mesh/.test(sys.className) && sys.dataset.family === "mesh");
check("the head says claunch, the channel and the senders",
  /claunch/.test(text(find(sys, (n) => /chatm-sys-role/.test(n.className))))
  && /mesh/.test(text(find(sys, (n) => /chatm-sys-label/.test(n.className))))
  && /from s29, s6535-rev/.test(text(find(sys, (n) => /chatm-sys-from/.test(n.className)))));
const fold = find(sys, (n) => /chatm-sys-body/.test(n.className));
check("the body is folded under its preview",
  fold && fold.tagName === "DETAILS" && !fold.open && /착수 확인/.test(text(fold.children[0])));
const harness = M.renderMessage({ id: "h", role: "system",
  origin: { source: "harness", family: "harness", label: "compaction summary", senders: [], preview: "continued" },
  blocks: [{ type: "text", text: "continued" }] }, F.DEFAULT, true);
check("a harness input names the harness and no sender",
  /harness/.test(text(find(harness, (n) => /chatm-sys-role/.test(n.className))))
  && !find(harness, (n) => /chatm-sys-from/.test(n.className)));
const odd = M.renderMessage({ id: "o", role: "system", origin: { family: "<b>" }, blocks: [{ type: "text", text: "x" }] }, F.DEFAULT, true);
check("an unknown family falls back to notice", /chatm-fam-notice/.test(odd.className));
const pasted = M.renderMessage({ id: "p", role: "user", blocks: [
  { type: "text", text: "fix this" },
  { type: "pasted", text: "a\nb", lines: 2 },
  { type: "pasted", text: "x\n".repeat(20), lines: 20 },
] }, F.DEFAULT, true);
const pastes = [];
(function walk(n) { if (/(^|\s)chatm-paste(\s|$)/.test(n.className)) pastes.push(n); n.children.forEach(walk); })(pasted);
check("pasted text is a box of its own in the user's bubble",
  /chatm-user/.test(pasted.className) && pastes.length === 2 && /fix this/.test(text(pasted)));
check("the paste box says its size", /pasted · 2 lines/.test(text(pastes[0].children[0])));
check("a short paste is open, a long one folded", pastes[0].open === true && pastes[1].open === false);

check("toolSummary picks the command", M.toolSummary({ input: { text: '{"command":"git  status"}' } }) === "git status");
check("toolSummary falls back to raw input", M.toolSummary({ input: { text: "plain" } }) === "plain");
check("toolSummary caps the line", M.toolSummary({ input: { text: "x".repeat(300) } }).length === 120);

/* ---- the HTML view's filter (applyTranscriptFilter, app.js) ---- */
function slice(name) {
  const start = appSrc.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  let depth = 0;
  for (let j = appSrc.indexOf("{", start); j < appSrc.length; j++) {
    if (appSrc[j] === "{") depth++;
    else if (appSrc[j] === "}") { depth--; if (!depth) return appSrc.slice(start, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}
const pane = mkel("div");
const think = mkel("input"), tools = mkel("input");
const ids = { "term-log-pane": pane, "log-show-thinking": think, "log-show-tools": tools };
let minimap = 0;
const filterCtx = {
  $: (id) => ids[id] || null,
  scheduleTranscriptMinimap: () => { minimap += 1; },
  transcriptFilter: { thinking: true, tools: true },
  globalThis: ctx,
};
vm.createContext(filterCtx);
vm.runInContext(`var transcriptFilter = this.transcriptFilter; ${slice("applyTranscriptFilter")}; this.apply = applyTranscriptFilter; this.get = () => transcriptFilter;`, filterCtx);
filterCtx.apply({ tools: false });
check("tools off puts the class on the pane", pane.classList.contains("log-hide-tools") && !pane.classList.contains("log-hide-thinking"));
check("checkboxes follow the filter", think.checked === true && tools.checked === false);
check("the minimap is redrawn", minimap === 1);
check("the HTML view remembers its own choice", F.load("html").tools === false && F.load("chat").tools !== false);
filterCtx.apply({ thinking: false, tools: true });
check("thinking off, tools on", pane.classList.contains("log-hide-thinking") && !pane.classList.contains("log-hide-tools"));

/* ---- wiring ---- */
check("SPLIT_PANES declares chat with its button",
  /\n  chat: \{\n    btn: "term-chatbtn"/.test(appSrc));
check("chat can float", /const FLOAT_PANE_KINDS = \[[^\]]*"chat"/.test(appSrc));
check("a remembered chat pane is a valid layout", /\["sims",[^\]]*"chat"[^\]]*\]\.includes\(raw\.pane\)/.test(appSrc));
check("openSplit mounts the chat pane", /kind === "chat"\) \{ globalThis\.ChatMode\?\.mount\(body, name\)/.test(appSrc));
check("closeSplitKind unmounts it", /kind === "chat"\) globalThis\.ChatMode\?\.unmount\(\)/.test(appSrc));
// Through the header's pane table (claunch-1ltfz.2).
check("the header button toggles it",
      /\$\("term-chatbtn"\)\.addEventListener\("click", \(\) => openHeaderPane\("term-chatbtn", currentName\)\)/.test(appSrc)
        && /"term-chatbtn": "chat"/.test(appSrc));
check("the header button exists", /<button id="term-chatbtn" class="term-btn split-btn"/.test(html));
check("chat-mode.js loads before app.js",
  html.indexOf('src="static/chat-mode.js"') > 0 && html.indexOf('src="static/chat-mode.js"') < html.indexOf('src="static/app.js"'));
check("its stylesheet is linked", html.includes('href="static/chat-mode.css"'));
check("the HTML view has both filter checkboxes",
  html.includes('id="log-show-thinking"') && html.includes('id="log-show-tools"'));
check("records carry what they hold for the filter", /box\.dataset\.only = only/.test(appSrc));
/* The header's pane buttons are the sources of its one pane list
   (claunch-u7mcb.6): chat is one of them, so the list offers it, and the
   toolbar fits the panes button instead of each pane's. */
check("the pane list carries the button", (() => {
  const box = html.indexOf('<span id="term-pane-src"');
  const end = html.indexOf("</span>", html.indexOf('id="term-fleetbtn"'));
  const at = html.indexOf('<button id="term-chatbtn"');
  return box > 0 && at > box && at < end;
})());
check("the toolbar knows the panes button", toolbar.includes('"term-panesbtn"'));
/* The phone reaches chat by its pane row (claunch-u7mcb.2), so the phone's ⋯
   menu lists no pane button (claunch-u7mcb.6); the pane row lists HEADER_PANES,
   chat included. */
check("the phone menu leaves the panes to the pane row",
  /const MOBILE_HEADER_PANE_BUTTONS = new Set\(\["term-panesbtn"\]\)/.test(appSrc));
check("css hides a tools-only record", css.includes('.log-hide-tools .log-rec[data-only="tools"]'));
/* theme.js derives the light theme by rewriting every colour literal in this
   sheet; a light-only rule's literals are rewritten as well and come out
   dark (claunch-w4264.1.1). The sheet carries the dark palette only. */
check("no light-only colour rule for theme.js to invert back",
  !/data-theme="light"\][^{]*\{[^}]*(#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\()/.test(
    css.replace(/\/\*[\s\S]*?\*\//g, "")));
/* theme.js caps accent text and darkens grey text only for a literal under
   color:; through a custom property the same literal is plainly inverted
   (the tool name fell to contrast 1.98 in light). */
check("text colours are literals under color:, not custom properties",
  !/(^|[;{\s])color:\s*var\(--chatm-/.test(css.replace(/\/\*[\s\S]*?\*\//g, "")));

/* A channel's colour is its stripe only: a saturated literal under color:
   is capped at L 0.40 in light, where gold and orange fall below contrast 3
   (claunch-w4264.1.1), so the family rules set border colours and nothing
   else (claunch-w4264.2). */
{
  const bare = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const famRules = [...bare.matchAll(/\.chatm-fam-[\w-]+\s*\{([^}]*)\}/g)].map((m) => m[1]);
  check("every channel has a family rule",
    ["mesh", "thread", "plan", "qa", "cflow", "harness"].every((f) => bare.includes(`.chatm-fam-${f} `)));
  check("family rules colour the stripe only",
    famRules.length > 0 && famRules.every((body) => body.split(";").map((d) => d.trim()).filter(Boolean)
      .every((d) => /^border-left-(color|style)\s*:/.test(d))), famRules);
}

console.log(`${ran - failures}/${ran} checks passed`);
process.exit(failures ? 1 : 0);
