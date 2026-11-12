/* The daemon card's "Restart with profiling" button (claunch-1owdq).

   A restart asked for from the page can put the successor under py-spy, so
   the boot's stalls are recorded from its first instruction -- the capture an
   outside `py-spy dump` cannot make, because ptrace_scope refuses a
   stranger. What is checked here is the card's half of that contract:

   - the button exists beside Restart daemon / Restart with PTY host, and it
     asks for a keep restart with `profiling: true` (the PTY host question and
     the profiling question are separate; profiling must not silently change
     how sessions come back);
   - the daemon's own pre-flight answer decides whether it can be pressed: a
     host that cannot run py-spy (another platform, or no py-spy) disables it
     and says why on the button;
   - a refusal that arrives anyway is shown and re-enables the button, and no
     restart is announced for it;
   - a boot that IS the profiled one says so, with the capture's path.

   The card itself is a slice of app.js, driven here with a minimal stub
   world: it is the button's behaviour, not the dashboard around it. */
const fs = require("fs");
const path = require("path");

const root = path.join(__dirname, "..", "..");
const src = fs.readFileSync(path.join(
  root, "src", "claude_launcher", "web", "static", "app.js"), "utf8")
  .replace(/\r\n/g, "\n");

function slice(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + from.length);
  if (a < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function el(tag, cls, text) {
  const node = {
    tag, className: cls || "", textContent: text === undefined ? "" : text,
    title: "", disabled: false, children: [], on: {},
    appendChild(c) { node.children.push(c); return c; },
    addEventListener(ev, fn) { node.on[ev] = fn; },
    click(ev) { return node.on.click && node.on.click(ev || {}); },
  };
  return node;
}

function build(opts) {
  const o = opts || {};
  const posts = [];
  const announced = [];
  const alerted = [];
  const ctx = new Function(
    "el", "sessionsCache", "daemonCache", "daemonStartedAt", "plural",
    "api", "confirm", "announceRestartAsked", "noticeClock", "alert",
    slice("function daemonCard()", "/* ------------------------------------------------------------------ */\n/* workspaces page")
      + "\nreturn { daemonCard, restartClicked };"
  )(
    el,
    o.sessions || [{ status: "idle" }],
    o.daemon || { version: "9.9", profiling: { available: true } },
    null,
    (n, one, many) => `${n} ${n === 1 ? one : many}`,
    async (p, init) => {
      posts.push([p, init && init.body ? JSON.parse(init.body) : null]);
      if (o.refuse) {
        return { ok: false, status: 409,
                 json: async () => o.refuse };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
    () => true,                       // confirm
    (sub) => announced.push(sub),
    () => "20:00:00",
    (msg) => alerted.push(String(msg)),
  );
  return { ctx, posts, announced, alerted };
}

const buttons = (card) => card.children.filter((c) => c.tag === "button");

async function main() {
/* --- the button exists and asks for profiling -------------------------- */
{
  const { ctx, posts, announced } = build();
  const card = ctx.daemonCard();
  const labels = buttons(card).map((b) => b.textContent);
  check("three restart buttons on the card", labels.length === 3, labels);
  check("the profiling variant is there",
        labels.includes("Restart with profiling"), labels);
  const btn = buttons(card).find((b) => b.textContent === "Restart with profiling");
  check("and it is enabled on a host that can run py-spy", btn.disabled === false, btn.disabled);
  await btn.click();
  check("it posts to the restart door", posts.length === 1 && posts[0][0] === "/api/daemon/restart", posts);
  // A keep restart: profiling must not change how the sessions come back.
  check("asking for a keep restart with profiling",
        JSON.stringify(posts[0][1]) === JSON.stringify({ mode: "keep", profiling: true }), posts);
  check("and the outage is announced", announced.length === 1, announced);
}

/* --- an ordinary restart carries no profiling -------------------------- */
{
  const { ctx, posts } = build();
  const card = ctx.daemonCard();
  const btn = buttons(card).find((b) => b.textContent === "Restart daemon");
  await btn.click();
  check("the plain button asks for the plain restart",
        JSON.stringify(posts[0][1]) === JSON.stringify({ mode: "keep" }), posts);
}

/* --- the host's answer decides whether it can be pressed --------------- */
{
  const { ctx } = build({ daemon: { version: "9.9", profiling: {
    available: false, supported: false,
    reason: "profiled restarts are supported on Linux only (this daemon runs on win32)",
  } } });
  const btn = buttons(ctx.daemonCard()).find((b) => b.textContent === "Restart with profiling");
  check("a host that cannot run py-spy disables the button", btn.disabled === true, btn.disabled);
  check("and says why", /Linux only/.test(btn.title), btn.title);
  const plain = buttons(ctx.daemonCard()).find((b) => b.textContent === "Restart daemon");
  check("the ordinary restart stays available", plain.disabled === false, plain.disabled);
}
{
  // A daemon older than the field reports no profiling object at all: the
  // button must not be presented as if it worked.
  const { ctx } = build({ daemon: { version: "9.9" } });
  const btn = buttons(ctx.daemonCard()).find((b) => b.textContent === "Restart with profiling");
  check("an unknown host answer leaves the button disabled", btn.disabled === true, btn.disabled);
}

/* --- a refusal that arrives anyway is shown, and nothing restarts ------ */
{
  const refusal = { error: "py-spy was not found (looked on PATH and in ~/.local/bin)",
                    profiling: { available: false, reason: "py-spy was not found" } };
  const { ctx, alerted, announced } = build({ refuse: refusal });
  const btn = buttons(ctx.daemonCard()).find((b) => b.textContent === "Restart with profiling");
  await btn.click();
  check("the refusal is told to the reader", alerted.some((m) => /py-spy was not found/.test(m)), alerted);
  check("no restart is announced", announced.length === 0, announced);
  check("and the button is available again", btn.disabled === false, btn.disabled);
}

/* --- a boot that IS the profiled one says so --------------------------- */
{
  const { ctx } = build({ daemon: { version: "9.9", profiling: {
    available: true, active: true,
    output: "/home/x/.claude-launcher/daemon/profiles/daemon-20261112T110000Z.raw",
  } } });
  const text = ctx.daemonCard().children.map((c) => c.textContent).join(" | ");
  check("the card names the running capture", /daemon-20261112T110000Z\.raw/.test(text), text);
}
{
  const { ctx } = build();
  const text = ctx.daemonCard().children.map((c) => c.textContent).join(" | ");
  check("an unprofiled boot says nothing about a capture",
        !/py-spy/.test(text), text);
}

}

main().then(() => {
  if (failures) { console.log(`${failures} check(s) failed`); process.exitCode = 1; }
  else console.log("restart-profile: ok");
});
