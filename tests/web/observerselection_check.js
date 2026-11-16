/* How often the observer's 대상 select is rebuilt, run against the real
   options/selections from observer.js (claunch-onbcl).

   The select holds one option per session, exited ones included. What has
   to hold:
   - in the global scope the select is hidden and holds no options;
   - a snapshot whose names are unchanged does not rebuild the options
     (the measured page rebuilt 4,408 of them on every changed snapshot);
   - a changed name list, or a scope change, rebuilds them, keeps the
     selected value when it is still listed, and the route's name wins. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "observer.js"),
  "utf8");
function cut(from, to) {
  const a = src.indexOf(from), b = src.indexOf(to, a);
  if (a < 0 || b < a) throw new Error(`cannot locate ${from}`);
  return src.slice(a, b);
}
const optionsSrc = cut("function options(select, values, placeholder) {", "function chooseTarget(");
const start = src.indexOf("let selectionKey=null;");
const selectionsSrc = start < 0 ? cut("function selections() {", "/* Whether this read needs exited")
  : src.slice(start, src.indexOf("/* Whether this read needs exited", start));

function harness() {
  const select = {
    kids: [], picked: "", rebuilds: 0,
    replaceChildren() { this.kids = []; this.picked = ""; this.rebuilds++; },
    append(o) { this.kids.push(o); if (this.kids.length === 1) this.picked = o.value; },
    get value() { return this.picked; },
    set value(v) { if (this.kids.some((o) => o.value === v)) this.picked = v; },
  };
  const els = { scope: { value: "global" }, "selection-label": { hidden: false }, selection: select };
  const env = { $: (id) => els[id], node: (tag, text) => ({ tag, text, value: text }) };
  const api = new Function("env", `
    const {$, node} = env;
    let snapshot = {sessions: []}, routeScope = "global", routeName = "";
    ${optionsSrc}
    ${selectionsSrc}
    return {
      selections,
      snap: (sessions) => { snapshot = {sessions}; },
      route: (scope, name) => { routeScope = scope; routeName = name; },
    };
  `)(env);
  return { ...api, els, select, names: () => select.kids.map((o) => o.value) };
}

let failures = 0;
function check(what, got, want) {
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    console.error(`FAIL ${what}\n  got  ${JSON.stringify(got)}\n  want ${JSON.stringify(want)}`);
    failures++;
  }
}
const S = (name, ...meshes) => ({ name, meshes });

const h = harness();
h.snap([S("s1", "m1"), S("s2", "m1", "m2")]);
h.selections();
check("global: label hidden", h.els["selection-label"].hidden, true);
check("global: no options", h.names(), []);

h.els.scope.value = "session"; h.selections();
check("session: label shown", h.els["selection-label"].hidden, false);
check("session: one option per session", h.names(), ["s1", "s2"]);
check("session: first option selected", h.select.value, "s1");

h.select.value = "s2";
let before = h.select.rebuilds;
h.snap([S("s1", "m1"), S("s2", "m1", "m2")]);     // a new snapshot, same names
h.selections(); h.selections();
check("same names: no rebuild", h.select.rebuilds - before, 0);
check("same names: selection kept", h.select.value, "s2");

before = h.select.rebuilds;
h.snap([S("s1", "m1"), S("s2", "m1", "m2"), S("s3")]);
h.selections();
check("new name: one rebuild", h.select.rebuilds - before, 1);
check("new name: listed", h.names(), ["s1", "s2", "s3"]);
check("new name: selection kept", h.select.value, "s2");

h.snap([S("s1", "m1"), S("s3")]);
h.selections();
check("selected name gone: falls to the first", h.select.value, "s1");

h.els.scope.value = "mesh"; h.selections();
check("mesh: sorted distinct meshes", h.names(), ["m1"]);
h.snap([S("s1", "m2"), S("s3", "m1")]); h.selections();
check("mesh: list follows the snapshot", h.names(), ["m1", "m2"]);
h.route("mesh", "m2"); h.selections();
check("route name wins", h.select.value, "m2");

h.els.scope.value = "global"; h.selections();
check("back to global: emptied", h.names(), []);
h.els.scope.value = "session"; h.selections();
check("session again: refilled", h.names(), ["s1", "s3"]);

if (failures) { console.error(`observerselection_check: ${failures} failure(s)`); process.exit(1); }
console.log("observerselection_check: ok");
