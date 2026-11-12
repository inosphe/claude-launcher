/* The mesh send box must say which NAMESPACE its `from` is in.

   claunch-k1a10: a mesh handle and a session name can be the same string on
   one daemon, and the daemon resolves the token by which namespace the
   caller meant. The dashboard's sender picker lists HANDLES, so it must say
   so; the "operator (you)" row is not a handle at all and must not claim to
   be one. A payload that says either thing unconditionally sends the wrong
   member's words as somebody else's.

   Driven through the real `meshSendPayload` sliced out of app.js, not a
   re-implementation — a harness that recomputed the rule would keep passing
   after the rule changed. */
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(path.join(
  __dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"
), "utf8");
const a = src.indexOf("function meshSendPayload(");
const b = src.indexOf("function renderMeshMessageLog(", a);
if (a < 0 || b <= a) throw new Error("cannot locate meshSendPayload");

const ctx = {};
new Function("exports", src.slice(a, b) + "\nexports.payload = meshSendPayload;")(ctx);
const payload = ctx.payload;

let failures = 0;
function check(name, got, want) {
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    console.error(`FAIL ${name}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
    failures++;
  }
}

// 1. The picker listed a HANDLE: the body says so, and it is not external.
check("a picked handle is marked as a handle", payload({
  from: "w1", to: "w2", body: "hi", type: "say",
}), { from: "w1", to: "w2", body: "hi", external: false,
     sender_is_handle: true, type: "say" });

// 2. "operator (you)" — empty value — speaks as a non-member and must NOT
//    claim the handle namespace, or a session named `operator` would take it.
const op = payload({ from: "", to: "*", body: "hi", type: "say" });
check("the operator row is external", op.external, true);
check("the operator row does not claim a handle", "sender_is_handle" in op, false);
check("the operator row keeps the literal sender", op.from, "operator");
check("a '*' address stays '*'", op.to, "*");

// 3. The hint tracks the SELECTION, not the payload's other fields — an
//    unconditional `true` passes check 1 and fails here.
check("a body with no picker value carries no hint",
  "sender_is_handle" in payload({ from: undefined, to: "w2", body: "x", type: "fyi" }),
  false);

if (failures) {
  console.error(`${failures} failure(s) in meshsender_check.js`);
  process.exit(1);
}
console.log("meshsender_check.js: ok");
