/* MCP server selection in the create form and the spawn form (claunch-lbkt6).

   The row is generated from the selected profile's `mcp_servers` (GET
   /api/profiles -> profile_details) with the profile's `mcp_servers_excluded`
   left unticked; the ticks travel as `mcp_servers` only once they differ from
   the seed. A child is seeded from its parent's explicit selection when the
   parent row carries one — and that row comes from the session list, whose
   projection keeps only RAIL_FIELDS, so `mcp_servers` has to be in that
   whitelist or the parent's choice silently reads as undefined and the child
   falls back to the profile default. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);
const apiSrc = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "daemon", "api.py"),
  "utf8"
);
const html = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "index.html"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`cannot locate ${name} in app.js`);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let j = src.indexOf("{", start); j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(head, j + 1); }
  }
  throw new Error(`unbalanced ${name}`);
}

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
    tag, kids: [], textContent: "", className: "", type: "", name: "",
    checked: false, disabled: false,
    appendChild(child) { this.kids.push(child); return child; },
    append(...children) { children.forEach((c) => this.appendChild(c)); },
  };
}
const boxes = {};
function box(id) {
  const el = {
    id, textContent: "", classes: new Set(),
    classList: {
      add: (c) => el.classes.add(c),
      remove: (c) => el.classes.delete(c),
      contains: (c) => el.classes.has(c),
      toggle: (c, on) => (on ? el.classes.add(c) : el.classes.delete(c)),
    },
  };
  boxes[id] = el;
  return el;
}
box("new-mcp-servers-row").classes.add("hidden");
const list = {
  kids: [], appendChild(k) { this.kids.push(k); return k; },
  set innerHTML(v) { if (v === "") this.kids.length = 0; },
};
boxes["new-mcp-servers"] = list;
box("new-mcp-servers-hint");

let detail = { mcp_servers: [], mcp_servers_excluded: [] };
let selector = "sh:claude";
const ctx = {};
new Function(
  "exports", "$", "document", "newProfileSelector", "newProfileDetail",
  [
    slice("mcpServersDefault"), slice("ensureNewMcpServers"),
    slice("newMcpServersChecked"), slice("mcpServersText"),
    slice("seedNewMcpServers"), slice("newMcpServersOverride"),
    slice("renderNewMcpServers"),
  ].join("\n") + `
exports.checked = newMcpServersChecked;
exports.override = newMcpServersOverride;
exports.render = renderNewMcpServers;
`)(ctx,
   (id) => boxes[id] || null,
   { createElement: (tag) => node(tag) },
   () => selector,
   () => detail);

function rawInputs() {
  return list.kids.map((label) =>
    label.kids.find((k) => k.tag === "input"));
}
function inputs() {
  return list.kids.map((label) => {
    const input = label.kids.find((k) => k.tag === "input");
    const strong = label.kids[1] && label.kids[1].kids &&
      label.kids[1].kids.find((k) => k.tag === "strong");
    return { name: input.name, checked: input.checked, disabled: input.disabled,
             label: strong ? strong.textContent : "" };
  });
}
const state = () => inputs().map((i) => [i.name, i.checked]);
const newForm = () => ({ args: { disabled: false } });

/* The whitelists: the row reads a parent's explicit selection off the session
   list row, which is projected through RAIL_FIELDS. */
const railBlock = apiSrc.slice(apiSrc.indexOf("RAIL_FIELDS = {"));
check("RAIL_FIELDS carries the parent's mcp_servers for the spawn form",
      /^RAIL_FIELDS = \{[\s\S]*?"mcp_servers"/.test(railBlock), true);
check("the create form markup has the generated MCP servers row",
      ["new-mcp-servers-row", "new-mcp-servers", "new-mcp-servers-hint"]
        .every((id) => html.includes(`id="${id}"`)), true);

/* The create form: the profile declares both servers and leaves varco-sound
   out by default, so the row opens with only claunch ticked. */
detail = {
  mcp_servers: ["claunch", "varco-sound"],
  mcp_servers_excluded: ["varco-sound"],
};
selector = "sh:claude";
const f1 = newForm();
ctx.render(f1, "claude");
check("the create form draws one box per declared server",
      inputs().map((i) => [i.name, i.label]),
      [["mcp_server_claunch", "claunch"],
       ["mcp_server_varco-sound", "varco-sound"]]);
check("the profile's default exclusion leaves varco-sound unticked",
      state(), [["mcp_server_claunch", true],
                ["mcp_server_varco-sound", false]]);
check("the row is shown for the claude harness",
      boxes["new-mcp-servers-row"].classList.contains("hidden"), false);
check("the hint names the effective servers",
      boxes["new-mcp-servers-hint"].textContent, "MCP servers: claunch");
check("an untouched selection travels as no key",
      ctx.override(f1), undefined);

/* Ticking varco-sound sends the explicit pair; unticking everything sends
   the empty list (a real answer, not a dropped falsy). */
rawInputs()[1].checked = true;
check("ticking the excluded server sends it along",
      ctx.override(f1), ["claunch", "varco-sound"]);
rawInputs()[0].checked = false;
rawInputs()[1].checked = false;
check("no ticks at all is sent as an empty selection",
      ctx.override(f1), []);

/* The spawn form: the parent row carries an explicit selection that differs
   from the profile default; the child seeds from the parent's choice. */
detail = {
  mcp_servers: ["claunch", "varco-sound"],
  mcp_servers_excluded: ["varco-sound"],
};
selector = "sh:claude";
const f2 = newForm();
ctx.render(f2, "claude", {
  name: "lead", harness: "claude", mcp_servers: ["claunch", "varco-sound"],
});
check("a child is seeded from its parent's explicit selection",
      state(), [["mcp_server_claunch", true],
                ["mcp_server_varco-sound", true]]);
check("...and the hint names it",
      boxes["new-mcp-servers-hint"].textContent,
      "MCP servers: claunch, varco-sound");
check("...an untouched child sends no key (it inherits)",
      ctx.override(f2), undefined);
rawInputs()[1].checked = false;
check("a narrowed child selection travels as its own list",
      ctx.override(f2), ["claunch"]);

/* A parent row with no explicit selection (the key is absent for a session
   that kept the profile default) seeds the profile default instead. */
const f3 = newForm();
ctx.render(f3, "claude", {
  name: "plain", harness: "claude",
});
check("a parent with no explicit selection seeds the profile default",
      state(), [["mcp_server_claunch", true],
                ["mcp_server_varco-sound", false]]);
check("...and an untouched child sends no key",
      ctx.override(f3), undefined);

/* A parent with an explicit empty selection passes "no servers" down. */
const f4 = newForm();
ctx.render(f4, "claude", {
  name: "bare", harness: "claude", mcp_servers: [],
});
check("a parent that chose no servers seeds none ticked",
      state(), [["mcp_server_claunch", false],
                ["mcp_server_varco-sound", false]]);
check("...and the child inherits that by sending no key",
      ctx.override(f4), undefined);

/* A parent on another harness has no claude selection to inherit: the child
   falls back to the child profile's default. */
const f5 = newForm();
ctx.render(f5, "claude", {
  name: "pi-lead", harness: "pi", mcp_servers: ["claunch", "varco-sound"],
});
check("another harness's selection is not inherited",
      state(), [["mcp_server_claunch", true],
                ["mcp_server_varco-sound", false]]);

/* spawn.allow_args locked: the boxes are greyed with the Args row, the hint
   says where the values come from, and no key is sent whatever is ticked. */
const f6 = newForm();
f6.args.disabled = true;
ctx.render(f6, "claude", {
  name: "lead", harness: "claude", mcp_servers: ["claunch", "varco-sound"],
});
check("a locked row is disabled and names its source",
      [inputs().map((i) => i.disabled),
       boxes["new-mcp-servers-hint"].textContent.includes(
         "inherited from lead (spawn.allow_args)")],
      [[true, true], true]);
rawInputs()[1].checked = false;
check("a locked row never writes mcp_servers", ctx.override(f6), undefined);

/* Non-claude harness: the row is hidden and sends nothing. */
const f7 = newForm();
ctx.render(f7, "codex");
check("the row is hidden for a non-claude harness",
      boxes["new-mcp-servers-row"].classList.contains("hidden"), true);
check("...and sends nothing", ctx.override(f7), undefined);

/* A profile with no MCP servers: no boxes, the hint says so. */
detail = { mcp_servers: [], mcp_servers_excluded: [] };
const f8 = newForm();
ctx.render(f8, "claude");
check("a profile with no servers draws no boxes and says so",
      [inputs().length, boxes["new-mcp-servers-hint"].textContent],
      [0, "this profile declares no MCP servers"]);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("mcpselect_check: ok");
