/* The loop-limit question names the landing request it waits on
   (claunch-az237.16.1): on the queued landing path that card is the one
   human signal (claunch-az237.16 DECISION A), so it carries who holds the
   request and where it stands in their queue. An unknown position reads
   "unknown" and is never shown as 0. Slice the real functions out of app.js. */
const fs = require("fs");
const path = require("path");
const assert = require("assert");
const src = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher",
  "web", "static", "app.js"), "utf8");

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}

const { cf2LandingText, termCflow2Question } = new Function(
  `${slice("cf2LandingText")}\n${slice("termCflow2Question")}\n` +
  "return { cf2LandingText, termCflow2Question };")();

// No landing request: the question is what it was.
assert.strictEqual(termCflow2Question({ kind: "loop_limit", count: 3, max: 3 }),
  "loop reached its max (3/3)");

// Known owner and position.
assert.strictEqual(
  termCflow2Question({ kind: "loop_limit", count: 3, max: 3,
    landing: { owner: "s29", position: 2, total: 4 } }),
  "loop reached its max (3/3) — landing owner s29 · queue position 2/4 (1 ahead)");

// First in line: 0 ahead.
assert.strictEqual(cf2LandingText({ owner: "s29", position: 1, total: 1 }),
  "landing owner s29 · queue position 1/1 (0 ahead)");

// Unknown position stays unknown -- never 0.
for (const position of [null, undefined]) {
  const text = cf2LandingText({ owner: "s29", position, total: null });
  assert.strictEqual(text, "landing owner s29 · queue position unknown");
  assert.ok(!/\b0\b/.test(text), text);
}

// Unknown owner.
assert.strictEqual(cf2LandingText({ owner: null, position: null }),
  "landing owner unknown · queue position unknown");

// Other limits are untouched.
assert.strictEqual(
  termCflow2Question({ kind: "visit_limit", count: 1, max: 2, landing: { owner: "s29" } }),
  "reached the run's visit limit (1/2)");

console.log("cf2landing_check ok");
