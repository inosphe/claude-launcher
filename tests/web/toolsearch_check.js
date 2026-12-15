/* ENABLE_TOOL_SEARCH as the create form, the spawn form and the detail panel
   speak it, plus the MCP surface reads shown beside it. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let i = body; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") {
      depth--;
      if (!depth) return src.slice(head, i + 1);
    }
  }
  throw new Error("unbalanced " + name);
}
const constLine = (name) => src.match(new RegExp(`const ${name} = [^\\n]*;`))[0];

let failures = 0;
function check(what, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) {
    console.error(`FAIL ${what}\n  got  ${g}\n  want ${w}`);
    failures++;
  }
}

function node(tag) {
  return {
    tag, kids: [], textContent: "", className: "", handlers: {}, dataset: {},
    value: "", checked: false, disabled: false, title: "", type: "",
    appendChild(child) { this.kids.push(child); return child; },
    append(...children) { children.forEach((c) => this.appendChild(c)); },
    addEventListener(kind, fn) { (this.handlers[kind] ||= []).push(fn); },
  };
}
function all(n, out = []) {
  out.push(n);
  (n.kids || []).forEach((k) => all(k, out));
  return out;
}
const text = (n) => all(n).map((k) => k.textContent).join(" ");

const posts = [];
let reply = { ok: true, status: 200, doc: {} };
const events = [];
const boxes = { "new-claude-toolsearch-hint": node("p") };
let profileDetail = { enable_tool_search: "false" };
const ctx = {};
new Function(
  "exports", "document", "$", "api", "detach", "refreshSessions", "attach",
  "carried", "newProfileDetail", "newProfileSelector",
  [
    "let sessToolSearchBox = null;",
    "let currentName = 's1';",
    constLine("TOOL_SEARCH_ENV"),
    slice("el"), slice("envToolSearchValue"),
    slice("newClaudeToolSearchValue"), slice("newClaudeToolSearchEnv"),
    slice("newClaudeToolSearchOverride"), slice("newClaudeToolSearchHint"),
    slice("profileToolSearchDefault"), slice("renderNewClaudeToolSearch"),
    slice("toolSearchSentence"), slice("mcpSurfaceSentence"),
    slice("sessToolSearch"),
  ].join("\n") + `
exports.read = envToolSearchValue;
exports.createEnv = newClaudeToolSearchEnv;
exports.override = newClaudeToolSearchOverride;
exports.render = renderNewClaudeToolSearch;
exports.hint = newClaudeToolSearchHint;
exports.sentence = toolSearchSentence;
exports.surfaceSentence = mcpSurfaceSentence;
exports.panel = sessToolSearch;
`)(
  ctx,
  { createElement: node },
  (id) => boxes[id] || null,
  async (url, init) => {
    posts.push({ url, body: JSON.parse(init.body) });
    return { ok: reply.ok, status: reply.status, json: async () => reply.doc };
  },
  () => events.push("detach"),
  async () => events.push("refresh"),
  (name) => events.push(`attach:${name}`),
  (n) => n,
  () => profileDetail,
  () => "p1",
);

check("ENABLE_TOOL_SEARCH reads trimmed lowercase, empty when unset",
      [ctx.read({ ENABLE_TOOL_SEARCH: " FALSE " }), ctx.read({ ENABLE_TOOL_SEARCH: "auto:5" }),
       ctx.read({}), ctx.read(undefined)],
      ["false", "auto:5", "", ""]);

const f = { enable_tool_search: node("select") };
check("profile default sends nothing", ctx.createEnv(f), {});
f.enable_tool_search.value = "false";
check("false is sent as the session env",
      ctx.createEnv(f), { ENABLE_TOOL_SEARCH: "false" });
check("...and as the child's tool_search override", ctx.override(f), "false");
f.enable_tool_search.value = "true";
check("true is sent too", ctx.createEnv(f), { ENABLE_TOOL_SEARCH: "true" });
f.enable_tool_search.value = "";
check("empty sends nothing and no override",
      [ctx.createEnv(f), ctx.override(f)], [{}, undefined]);

/* ---- new-session render: standalone and child ---- */
const parent = { name: "lead", harness: "claude",
                 env: { ENABLE_TOOL_SEARCH: "false" } };
const child = { enable_tool_search: node("select") };
ctx.render(child, "claude", parent);
check("a child starts on inheritance and its hint names the parent",
      [child.enable_tool_search.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("inherited from lead"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: eco")],
      ["", true, true]);
child.enable_tool_search.value = "true";
ctx.render(child, "claude", parent);
check("a child's own pick is kept and predicts the legacy surface",
      [child.enable_tool_search.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("session setting"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy")],
      ["true", true, true]);
const solo = { enable_tool_search: node("select") };
ctx.render(solo, "claude", null);
check("standalone inherits the profile env and predicts eco",
      [solo.enable_tool_search.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("profile env"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: eco")],
      ["", true, true]);
profileDetail = {};
check("without profile or session value the hint says Claude default auto",
      ctx.hint(solo, "claude", null), "ENABLE_TOOL_SEARCH=auto (Claude default (auto)) — MCP surface: legacy");
profileDetail = { enable_tool_search: "false" };

/* ---- detail panel ---- */
async function main() {
  const data = {
    session: { name: "s1", harness: "claude", env: { ENABLE_TOOL_SEARCH: "false" } },
    tool_search: { override: "false", profile: "false", effective: "false",
                   source: "session", surface: "eco" },
    mcp_surface: { connected: true, mode: "eco", tools: 2, chars: 926,
                   tokens: 232, listings: 1, invalidations: 0 },
  };
  check("the sentence names override, source and surface",
        ctx.sentence(data),
        "false (session env) — MCP surface: eco");
  check("the surface sentence names mode, counts and invalidations",
        ctx.surfaceSentence(data.mcp_surface),
        "eco · 2 tools · 926 chars · ~232 tokens · cache invalidations 0");
  check("with no observation yet the sentence says so",
        ctx.surfaceSentence(null),
        "not observed yet — no tools/list on this session's HTTP MCP connection");

  const panel = ctx.panel(data);
  check("the panel names the override, source, surface and last tools/list",
        [text(panel).includes("false (session env) — MCP surface: eco"),
         text(panel).includes("Last MCP tools/list: eco · 2 tools"),
         text(panel).includes("cache invalidations 0")],
        [true, true, true]);
  const select = all(panel).find((n) => n.tag === "select");
  check("the select starts on the session's own override", select.value, "false");
  check("the panel is kept across a poll that changes nothing",
        ctx.panel(data).kids[1], panel.kids[1]);

  select.value = "";
  const btn = all(panel).find((n) => n.tag === "button");
  reply = { ok: true, status: 200, doc: { env: {} } };
  await btn.handlers.click[0]();
  check("applying posts the value to the restart route",
        posts, [{ url: "/api/sessions/s1/tool-search", body: { value: null } }]);
  check("...reattaches the relaunched session",
        events, ["detach", "refresh", "attach:s1"]);
  check("...and says it now inherits the profile's value",
        text(panel).includes("inheriting the profile's ENABLE_TOOL_SEARCH"), true);

  select.value = "true";
  reply = { ok: true, status: 200, doc: { env: { ENABLE_TOOL_SEARCH: "true" } } };
  await btn.handlers.click[0]();
  check("a pin posts the picked value and reports it",
        [posts[1].body, text(panel).includes("ENABLE_TOOL_SEARCH=true")],
        [{ value: "true" }, true]);

  reply = { ok: false, status: 400,
            doc: { error: "session 's1' already runs with that ENABLE_TOOL_SEARCH setting" } };
  await btn.handlers.click[0]();
  check("a refusal is shown as the daemon worded it",
        text(panel).includes("already runs with that ENABLE_TOOL_SEARCH setting"), true);

  const inherited = ctx.panel({
    session: { name: "s2", harness: "claude", env: {} },
    tool_search: { override: null, profile: "false", effective: "false",
                   source: "profile", surface: "eco" },
    mcp_surface: null,
  });
  check("with no override the panel says where the value came from",
        [text(inherited).includes("false (profile env) → MCP surface: eco"),
         text(inherited).includes("Last MCP tools/list")],
        [true, false]);

  const codex = ctx.panel({
    session: { name: "c1", harness: "codex", env: {} },
    tool_search: { override: null, profile: null, effective: null,
                   source: "default", surface: "legacy" },
    mcp_surface: { connected: true, mode: "legacy", tools: 191, chars: 1,
                   tokens: 1, listings: 1, invalidations: 0 },
  });
  check("another harness is told ENABLE_TOOL_SEARCH is claude's switch",
        [text(codex).includes("ENABLE_TOOL_SEARCH is claude's switch; this session runs codex"),
         all(codex).some((n) => n.tag === "select" || n.tag === "button")],
        [true, false]);
  check("...and the overview sentence is not applicable",
        ctx.sentence({ session: { name: "c1", harness: "codex" },
                       tool_search: { surface: "legacy" } }),
        "not applicable — claude's switch (this session runs codex)");

  if (failures) {
    console.error(`${failures} check(s) failed`);
    process.exit(1);
  }
  console.log("toolsearch_check: ok");
}
main();
