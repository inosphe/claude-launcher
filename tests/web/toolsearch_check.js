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
    constLine("TOOL_SEARCH_ENV"), constLine("MCP_SURFACE_ENV"),
    slice("el"), slice("envToolSearchValue"), slice("envMcpSurfaceValue"),
    slice("newClaudeToolSearchValue"), slice("newClaudeMcpSurfaceValue"),
    slice("newClaudeToolSearchEnv"), slice("newClaudeMcpSurfaceEnv"),
    slice("newClaudeToolSearchOverride"), slice("newClaudeMcpSurfaceOverride"),
    slice("toolSearchDisabledValue"), slice("newClaudeToolSearchHint"),
    slice("profileToolSearchDefault"), slice("profileToolSearchSource"),
    slice("profileMcpSurfaceDefault"), slice("profileMcpSurfaceSource"),
    slice("renderNewClaudeToolSearch"), slice("renderNewClaudeMcpSurface"),
    slice("toolSearchSentence"), slice("mcpSurfaceSentence"),
    slice("sessToolSearch"),
  ].join("\n") + `
exports.read = envToolSearchValue;
exports.readSurface = envMcpSurfaceValue;
exports.createEnv = newClaudeToolSearchEnv;
exports.createSurfaceEnv = newClaudeMcpSurfaceEnv;
exports.override = newClaudeToolSearchOverride;
exports.surfaceOverride = newClaudeMcpSurfaceOverride;
exports.render = renderNewClaudeToolSearch;
exports.renderSurface = renderNewClaudeMcpSurface;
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
check("CLAUNCH_MCP_SURFACE reads only legacy or eco, trimmed lowercase",
      [ctx.readSurface({ CLAUNCH_MCP_SURFACE: " ECO " }),
       ctx.readSurface({ CLAUNCH_MCP_SURFACE: "Legacy" }),
       ctx.readSurface({ CLAUNCH_MCP_SURFACE: "both" }),
       ctx.readSurface({}), ctx.readSurface(undefined)],
      ["eco", "legacy", "", "", ""]);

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

f.mcp_surface = node("select");
check("a standalone surface pick sends CLAUNCH_MCP_SURFACE",
      [ctx.createSurfaceEnv(f), ctx.surfaceOverride(f)], [{}, undefined]);
f.mcp_surface.value = "eco";
check("...and travels as the spawn mcp_surface field too",
      [ctx.createSurfaceEnv(f), ctx.surfaceOverride(f)],
      [{ CLAUNCH_MCP_SURFACE: "eco" }, "eco"]);
f.mcp_surface.value = "legacy";
check("legacy is sent explicitly too",
      ctx.createSurfaceEnv(f), { CLAUNCH_MCP_SURFACE: "legacy" });
f.mcp_surface.value = "";
check("profile default surface sends nothing",
      [ctx.createSurfaceEnv(f), ctx.surfaceOverride(f)], [{}, undefined]);

/* ---- new-session render: standalone and child ---- */
const parent = { name: "lead", harness: "claude",
                 env: { ENABLE_TOOL_SEARCH: "false" } };
const child = { enable_tool_search: node("select"), mcp_surface: node("select") };
ctx.render(child, "claude", parent);
ctx.renderSurface(child, "claude", parent);
check("a child starts on inheritance and its hint names the parent",
      [child.enable_tool_search.value, child.mcp_surface.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("inherited from lead"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: eco")],
      ["", "", true, true]);
child.enable_tool_search.value = "true";
ctx.render(child, "claude", parent);
check("a child's own pick is kept and predicts the legacy surface",
      [child.enable_tool_search.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("session setting"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy")],
      ["true", true, true]);
const solo = { enable_tool_search: node("select"), mcp_surface: node("select") };
ctx.render(solo, "claude", null);
ctx.renderSurface(solo, "claude", null);
check("standalone inherits the profile env and predicts eco",
      [solo.enable_tool_search.value,
       boxes["new-claude-toolsearch-hint"].textContent.includes("profile env"),
       boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: eco")],
      ["", true, true]);
solo.mcp_surface.value = "legacy";
ctx.render(solo, "claude", null);
ctx.renderSurface(solo, "claude", null);
check("an explicit legacy surface wins over ENABLE_TOOL_SEARCH=false",
      [boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy"),
       boxes["new-claude-toolsearch-hint"].textContent.includes(
         "CLAUNCH_MCP_SURFACE=legacy, session setting")],
      [true, true]);
solo.mcp_surface.value = "";
profileDetail = { enable_tool_search: "true", mcp_surface: "eco" };
ctx.render(solo, "claude", null);
check("a profile surface default picks eco even with tool search on",
      [boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: eco"),
       boxes["new-claude-toolsearch-hint"].textContent.includes(
         "CLAUNCH_MCP_SURFACE=eco, profile env")],
      [true, true]);
profileDetail = { enable_tool_search: "false", mcp_surface: "legacy" };
check("a profile legacy default wins over ENABLE_TOOL_SEARCH=false",
      boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy")
        || (ctx.render(solo, "claude", null),
            boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy")),
      true);
const inheritedSurfaceChild = { enable_tool_search: node("select"),
                                mcp_surface: node("select") };
ctx.render(inheritedSurfaceChild, "claude",
           { name: "lead", harness: "claude",
             env: { ENABLE_TOOL_SEARCH: "false", CLAUNCH_MCP_SURFACE: "legacy" } });
ctx.renderSurface(inheritedSurfaceChild, "claude",
                  { name: "lead", harness: "claude",
                    env: { ENABLE_TOOL_SEARCH: "false", CLAUNCH_MCP_SURFACE: "legacy" } });
check("a child inherits an explicit parent surface",
      [boxes["new-claude-toolsearch-hint"].textContent.includes("MCP surface: legacy"),
       boxes["new-claude-toolsearch-hint"].textContent.includes(
         "CLAUNCH_MCP_SURFACE=legacy, inherited from lead")],
      [true, true]);
profileDetail = {};
ctx.render(solo, "claude", null);
check("without profile or session value the hint says Claude default auto",
      ctx.hint(solo, "claude", null),
      "ENABLE_TOOL_SEARCH=auto (Claude default (auto)) · MCP surface: legacy (derived from ENABLE_TOOL_SEARCH)");
profileDetail = {
  enable_tool_search: "false", enable_tool_search_source: "template",
  mcp_surface: "eco", mcp_surface_source: "template",
};
ctx.render(solo, "claude", null);
check("a template default is named template env in the hint",
      [ctx.hint(solo, "claude", null).includes(
         "ENABLE_TOOL_SEARCH=false (template env)"),
       ctx.hint(solo, "claude", null).includes(
         "CLAUNCH_MCP_SURFACE=eco, template env")],
      [true, true]);
profileDetail = { enable_tool_search: "false" };

/* ---- detail panel ---- */
async function main() {
  const data = {
    session: { name: "s1", harness: "claude", env: { ENABLE_TOOL_SEARCH: "false" } },
    tool_search: { override: "false", profile: "false", effective: "false",
                   source: "session", surface: "eco",
                   surface_override: null, surface_profile: null,
                   surface_source: "tool-search" },
    mcp_surface: { connected: true, mode: "eco", tools: 2, chars: 926,
                   tokens: 232, listings: 1, invalidations: 0 },
  };
  check("the sentence names both settings, source and surface",
        ctx.sentence(data),
        "ENABLE_TOOL_SEARCH=false (session env) · MCP surface: eco " +
        "(CLAUNCH_MCP_SURFACE not set — derived from ENABLE_TOOL_SEARCH)");
  check("the sentence names a template value and source",
        ctx.sentence({
          session: { name: "s1", harness: "claude", env: {} },
          tool_search: { override: null, profile: null, template: "false",
                         effective: "false", source: "template",
                         surface: "eco", surface_override: null,
                         surface_profile: null, surface_template: "eco",
                         surface_source: "template" },
          mcp_surface: null,
        }),
        "ENABLE_TOOL_SEARCH=false (template env) · MCP surface: eco " +
        "(CLAUNCH_MCP_SURFACE=eco (template env))");
  check("the surface sentence names mode, counts and invalidations",
        ctx.surfaceSentence(data.mcp_surface),
        "eco · 2 tools · 926 chars · ~232 tokens · cache invalidations 0");
  check("with no observation yet the sentence says so",
        ctx.surfaceSentence(null),
        "not observed yet — no tools/list on this session's HTTP MCP connection");

  const panel = ctx.panel(data);
  check("the panel names the override, source, surface and last tools/list",
        [text(panel).includes("ENABLE_TOOL_SEARCH=false (session env) · MCP surface: eco"),
         text(panel).includes("CLAUNCH_MCP_SURFACE not set — derived from ENABLE_TOOL_SEARCH"),
         text(panel).includes("Last MCP tools/list: eco · 2 tools"),
         text(panel).includes("cache invalidations 0")],
        [true, true, true, true]);
  const selects = all(panel).filter((n) => n.tag === "select");
  check("there are separate tool-search and surface selects", selects.length, 2);
  const select = selects[0];
  const surfaceSelect = selects[1];
  check("the selects start on the session's own answers",
        [select.value, surfaceSelect.value], ["false", ""]);
  check("the panel is kept across a poll that changes nothing",
        ctx.panel(data).kids[1], panel.kids[1]);

  select.value = "";
  const btn = all(panel).find((n) => n.tag === "button");
  reply = { ok: true, status: 200, doc: { env: {} } };
  await btn.handlers.click[0]();
  check("applying posts both settings to the one restart route",
        posts, [{ url: "/api/sessions/s1/tool-search",
                  body: { value: null, surface: null } }]);
  check("...reattaches the relaunched session",
        events, ["detach", "refresh", "attach:s1"]);
  check("...and says it now inherits the profile's value",
        text(panel).includes("inheriting the profile's ENABLE_TOOL_SEARCH"), true);

  select.value = "true";
  reply = { ok: true, status: 200, doc: { env: { ENABLE_TOOL_SEARCH: "true" } } };
  await btn.handlers.click[0]();
  check("a pin posts the picked value and reports it",
        [posts[1].body, text(panel).includes("ENABLE_TOOL_SEARCH=true")],
        [{ value: "true", surface: null }, true]);

  surfaceSelect.value = "legacy";
  reply = { ok: true, status: 200,
            doc: { env: { ENABLE_TOOL_SEARCH: "true", CLAUNCH_MCP_SURFACE: "legacy" } } };
  await btn.handlers.click[0]();
  check("an explicit surface posts with tool-search and is reported",
        [posts[2].body, text(panel).includes("CLAUNCH_MCP_SURFACE=legacy")],
        [{ value: "true", surface: "legacy" }, true]);

  reply = { ok: false, status: 400,
            doc: { error: "session 's1' already runs with that ENABLE_TOOL_SEARCH setting" } };
  await btn.handlers.click[0]();
  check("a refusal is shown as the daemon worded it",
        text(panel).includes("already runs with that ENABLE_TOOL_SEARCH setting"), true);

  const inherited = ctx.panel({
    session: { name: "s2", harness: "claude", env: {} },
    tool_search: { override: null, profile: "false", effective: "false",
                   source: "profile", surface: "eco",
                   surface_override: null, surface_profile: null,
                   surface_source: "tool-search" },
    mcp_surface: null,
  });
  check("with no override the panel says where the value came from",
        [text(inherited).includes(
           "ENABLE_TOOL_SEARCH=false (profile env) · MCP surface: eco"),
         text(inherited).includes("Last MCP tools/list")],
        [true, false]);

  const shown = ctx.panel({
    session: { name: "s3", harness: "claude",
               env: { ENABLE_TOOL_SEARCH: "false", CLAUNCH_MCP_SURFACE: "legacy" } },
    tool_search: { override: "false", profile: null, effective: "false",
                   source: "session", surface: "legacy",
                   surface_override: "legacy", surface_profile: null,
                   surface_source: "session" },
    mcp_surface: null,
  });
  check("the selected surface is shown and editable",
        [text(shown).includes(
           "MCP surface: legacy (CLAUNCH_MCP_SURFACE=legacy (session env))"),
         all(shown).filter((n) => n.tag === "select")[1].value],
        [true, "legacy"]);

  const codex = ctx.panel({
    session: { name: "c1", harness: "codex", env: {} },
    tool_search: { override: null, profile: null, effective: null,
                   source: "default", surface: "legacy",
                   surface_override: null, surface_profile: null,
                   surface_source: "tool-search" },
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
