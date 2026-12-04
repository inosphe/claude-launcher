/* Restart settings changes the auth answer and the model — and nothing else.

   claunch-nt1u0 added a profile row and a model row beside the auth picker;
   claunch-credy took the profile row back out. A conversation is filed under
   the profile's CLAUDE_CONFIG_DIR, so a restart that moved the profile could
   not resume the transcript it pins — it came back on a fresh conversation.

   What this harness measures, in the shipped function's own DOM:
   - two pickers, auth and model; there is no profile picker at all;
   - the model row lists the harness's aliases with the backend id each
     reaches for the session's own profile, and "(harness default)" is
     always there;
   - pressing Restart sends `model` (only when it changed) in the *same*
     body as the auth answer, and the body never carries `profile` or
     `harness`;
   - a stored model the harness no longer lists keeps a `(current — …)` row,
     so an untouched row is not sent as `model: ""` and does not erase it. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  // `async function` — the header, and therefore the slice, starts six
  // characters earlier.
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

/* A DOM node strict enough to catch a real call the fake cannot serve: the
   earlier `insertBefore` was missing from this fake and only failed at
   runtime, which is exactly the kind of gap a stub must not hide. */
function node(tag) {
  return {
    tag, kids: [], text: "", classes: new Set(), handlers: {}, dataset: {},
    value: undefined, disabled: false, title: "", attrs: {},
    appendChild(child) {
      this.kids.push(child);
      if (this.tag === "select" && child.tag === "option" && this.value === undefined) {
        this.value = child.value;
      }
      return child;
    },
    append(...children) { children.forEach((c) => this.appendChild(c)); },
    insertBefore(child, ref) {
      const at = this.kids.indexOf(ref);
      if (at < 0) this.kids.unshift(child); else this.kids.splice(at, 0, child);
      return child;
    },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return this.attrs[name]; },
    addEventListener(kind, fn) { (this.handlers[kind] ||= []).push(fn); },
    fire(kind) { return Promise.all((this.handlers[kind] || []).map((fn) => fn())); },
    set innerHTML(value) { this.kids = []; this.value = undefined; },
    get innerHTML() { return ""; },
    get options() { return this.kids.filter((child) => child.tag === "option"); },
    get firstChild() { return this.kids[0]; },
    get textContent() { return this.text; },
    set textContent(value) { this.text = String(value); },
    get className() { return [...this.classes].join(" "); },
    set className(value) {
      this.classes = new Set(String(value).split(/\s+/).filter(Boolean));
    },
  };
}

function el(tag, cls, text) {
  const n = node(tag);
  if (cls) String(cls).split(/\s+/).forEach((c) => c && n.classes.add(c));
  if (text !== undefined) n.text = String(text);
  return n;
}
const document = { createElement: (tag) => node(tag) };
function walk(n, out = []) {
  for (const child of n.kids) { out.push(child); walk(child, out); }
  return out;
}
const tags = (n, tag) => walk(n).filter((x) => x.tag === tag);
const text = (n) => walk(n).map((x) => x.text).join(" | ");
const settle = () => new Promise((resolve) => setImmediate(resolve));

/* The per-selector snapshot the model row labels itself from. */
const PROFILES = {
  profile_details: [
    { name: "work:claude", profile: "work", harness: "claude",
      model_ids: { opus: "claude-opus-5-5", sonnet: "claude-sonnet-5-5" } },
  ],
};

const posted = [];
const reads = [];
let holdProfiles = null;   // a gate: /api/profiles answers when it opens
const api = async (url, init) => {
  reads.push({ url, urgent: !!(init && init.urgent && init.noBatch) });
  if (url.startsWith("/api/profiles")) {
    if (holdProfiles) await holdProfiles;
    return { ok: true, status: 200, json: async () => PROFILES };
  }
  if (url.endsWith("/reborrow")) {
    posted.push({ url, body: JSON.parse(init.body) });
    return {
      ok: true, status: 200,
      json: async () => ({
        borrow: null, null_token: false, profile: "work:claude",
        model: "opus", harness: "claude", disable_artifact_tool: false,
      }),
    };
  }
  return {
    ok: true, status: 200,
    json: async () => ({ options: [
      { name: "work", label: "work", selectable: true, valid: true, message: "ready" },
    ] }),
  };
};

const stubs = `
let sessReborrowBox = null;
let currentName = null;
let harnessDetails = {};
let profileDetails = {};
function detach() {}
async function refreshSessions() {}
function attach() {}
// The key section is a separate surface (tests/web/reborrow_check.js): this
// harness is about the other rows, and a pool here would put a third select
// in the counts below.
function sessKeySection() { return null; }
function fetchKeyPool() { return Promise.resolve(null); }
function openKeyPicker() {}
`;
const ctx = {};
new Function(
  "exports", "document", "el", "api",
  stubs
  + slice("baseProfileName") + slice("modelChoiceLabel") + slice("readBorrowOptions")
  + slice("sessReborrow") + `
Object.assign(exports, { render: sessReborrow, drop: () => { sessReborrowBox = null; } });`
)(ctx, document, el, api);

let failures = 0;
function check(label, condition, extra) {
  if (condition) return;
  failures++;
  console.error(`FAIL ${label}${extra === undefined ? "" : " — " + JSON.stringify(extra)}`);
}

const CLAUDE_SESSION = {
  session: {
    name: "c", profile: "work:claude", harness: "claude", model: "sonnet",
  },
  harness: { name: "claude", auth: "claude", borrowable: true,
             borrow_mode: "provider-token", models: ["haiku", "sonnet", "opus"] },
};

async function main() {
  /* --- the rows that are drawn ------------------------------------------ */
  ctx.drop();
  const box = ctx.render(CLAUDE_SESSION);
  await settle();
  const selects = tags(box, "select");
  check("two pickers: auth and model — no profile row",
    selects.length === 2, selects.length);
  const authSel = selects[0];
  const modelSel = selects[1];
  check("there is no profile picker",
    !/^profile/.test(String(text(selects[1])).trim()) &&
    selects.every((sel) => sel !== undefined) &&
    tags(box, "label").every((l) => !/^profile/.test(String(l.text).trim())),
    tags(box, "label").map((l) => l.text));
  check("the form names the profile it keeps, in the note",
    /running on work's own token/.test(text(box)), text(box));

  /* --- the model row: aliases plus the resolved id, and a default -------- */
  const modelOpts = modelSel.options;
  check("(harness default) heads the model row",
    modelOpts[0] && modelOpts[0].value === "" &&
    /harness default/.test(modelOpts[0].textContent), modelOpts[0] && modelOpts[0].textContent);
  const opus = modelOpts.find((o) => o.value === "opus");
  check("an alias shows the backend id it reaches",
    !!opus && /claude-opus-5-5/.test(opus.textContent), opus && opus.textContent);
  check("the session's current model is preselected",
    modelSel.value === "sonnet", modelSel.value);

  /* --- no change: the button is dead ------------------------------------ */
  const goBtn = walk(box).find((n) => n.tag === "button" && n.text === "Restart");
  check("Restart is present", !!goBtn);
  await settle();
  check("with nothing changed the button is disabled", goBtn.disabled === true,
    goBtn.disabled);

  /* --- one press carries model+auth together, never profile ------------- */
  modelSel.value = "opus";
  await modelSel.fire("change");
  await settle();
  check("a changed model enables the button", goBtn.disabled === false,
    goBtn.disabled);
  posted.length = 0;
  await goBtn.fire("click");
  await settle();
  check("one request, not two", posted.length === 1, posted.length);
  const body = (posted[0] || {}).body || {};
  check("the body names the picked model", body.model === "opus", body);
  check("the body carries the auth answer in the same call",
    "borrow" in body, body);
  check("the body never carries 'profile'", !("profile" in body), body);
  check("the body never carries 'harness'", !("harness" in body), body);

  /* --- only what changed is sent --------------------------------------- */
  ctx.drop();
  const clean = ctx.render(CLAUDE_SESSION);
  await settle();
  const cleanSels = tags(clean, "select");
  const cleanGo = walk(clean).find((n) => n.tag === "button" && n.text === "Restart");
  // move only the auth answer
  cleanSels[0].value = "null";
  await cleanSels[0].fire("change");
  await settle();
  posted.length = 0;
  await cleanGo.fire("click");
  await settle();
  const onlyAuth = (posted[0] || {}).body || {};
  check("an unchanged model is not sent", !("model" in onlyAuth), onlyAuth);
  check("the auth answer is sent", onlyAuth.null_token === true, onlyAuth);
  check("...and no profile rides along", !("profile" in onlyAuth), onlyAuth);

  /* --- a stored model the harness no longer lists ---------------------- */
  // claunch-k3m8i. The harness still declares models, but none of them is the
  // one this session stores: a profile whose `model_choices` alias was taken
  // out after the session started. The row used to fall back to
  // "(harness default)", so the select held "" while the session held
  // "gpt-old" — and touching only the auth answer posted `model: ""`, which
  // the daemon accepts and which erases the stored model. The option must
  // carry the stored value itself, so "unchanged" reads as unchanged to both
  // the button and the body.
  {
    ctx.drop();
    const stale = ctx.render({
      session: { name: "c", profile: "work:claude", harness: "claude",
                 model: "gpt-old" },
      harness: { name: "claude", auth: "claude", borrowable: true,
                 borrow_mode: "provider-token", models: ["haiku", "sonnet", "opus"] },
    });
    await settle();
    const staleModel = tags(stale, "select")[1];
    check("a stored model the harness does not list keeps its own option",
      staleModel.options.some((o) => o.value === "gpt-old"),
      staleModel.options.map((o) => o.value));
    const kept = staleModel.options.find((o) => o.value === "gpt-old");
    check("...drawn as (current — <stored>)",
      !!kept && /current/.test(kept.textContent) && /gpt-old/.test(kept.textContent),
      kept && kept.textContent);
    check("...and says keeping it is refused, not silently accepted",
      !!kept && /refuse/.test(kept.title), kept && kept.title);
    check("...and preselected, so the row names where the session already is",
      staleModel.value === "gpt-old", staleModel.value);
    const staleGo = walk(stale).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    check("...so the untouched row is not a change", staleGo.disabled === true,
      staleGo.disabled);
    // Only the auth answer moves. The body must not carry `model` at all.
    tags(stale, "select")[0].value = "null";
    await tags(stale, "select")[0].fire("change");
    await settle();
    check("...and the auth row alone still enables the button",
      staleGo.disabled === false, staleGo.disabled);
    posted.length = 0;
    await staleGo.fire("click");
    await settle();
    const staleBody = (posted[0] || {}).body || {};
    check("an unchanged stored model is not sent", !("model" in staleBody), staleBody);
    check("...so it is not erased by an empty string", staleBody.model !== "", staleBody);
    // Picking a listed model from that row IS a change and travels.
    ctx.drop();
    const moved = ctx.render({
      session: { name: "c", profile: "work:claude", harness: "claude",
                 model: "gpt-old" },
      harness: { name: "claude", auth: "claude", borrowable: true,
                 borrow_mode: "provider-token", models: ["haiku", "sonnet", "opus"] },
    });
    await settle();
    const movedModel = tags(moved, "select")[1];
    movedModel.value = "opus";
    await movedModel.fire("change");
    await settle();
    const movedGo = walk(moved).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    posted.length = 0;
    await movedGo.fire("click");
    await settle();
    const movedBody = (posted[0] || {}).body || {};
    check("picking a listed model over the stored one is sent",
      movedBody.model === "opus", movedBody);
    // The other direction must still work: "(harness default)" picked ON
    // PURPOSE sends `model: ""`. The fix must not turn the row into one that
    // can never clear a model — only one that never clears it by accident.
    ctx.drop();
    const cleared = ctx.render({
      session: { name: "c", profile: "work:claude", harness: "claude",
                 model: "gpt-old" },
      harness: { name: "claude", auth: "claude", borrowable: true,
                 borrow_mode: "provider-token", models: ["haiku", "sonnet", "opus"] },
    });
    await settle();
    const clearedModel = tags(cleared, "select")[1];
    clearedModel.value = "";
    await clearedModel.fire("change");
    await settle();
    const clearedGo = walk(cleared).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    check("picking (harness default) is a change", clearedGo.disabled === false,
      clearedGo.disabled);
    posted.length = 0;
    await clearedGo.fire("click");
    await settle();
    const clearedBody = (posted[0] || {}).body || {};
    check("...and it is sent as an explicit empty answer",
      clearedBody.model === "", clearedBody);
  }

  /* --- a harness that declares no models still gets a usable auth row --- */
  ctx.drop();
  const pi = ctx.render({
    session: { name: "p", profile: "work:pi", harness: "pi" },
    harness: { name: "pi", auth: "api-key", borrowable: true, borrow_mode: "token" },
  });
  await settle();
  const piSels = tags(pi, "select");
  check("a model-less harness leaves the model row disabled",
    piSels[1].disabled === true, piSels[1].disabled);
  check("...and says why", /no selectable models/.test(piSels[1].title),
    piSels[1].title);

  /* --- an older daemon: no profile details ------------------------------ */
  {
    ctx.drop();
    const saved = PROFILES.profile_details;
    PROFILES.profile_details = [];
    const old = ctx.render(CLAUDE_SESSION);
    await settle();
    const oldSels = tags(old, "select");
    // The model row does not depend on /api/profiles: the harness's own
    // declaration (`data.harness.models`) is enough, so it still offers the
    // session's choices — only the backend-id labels are missing.
    check("...and the model row still offers the harness's choices",
      oldSels[1].options.some((o) => o.value === "opus"),
      oldSels[1].options.map((o) => o.value));
    const oldGo = walk(old).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    check("...and no row is read as a change",
      oldGo.disabled === true, oldGo.disabled);
    // The auth row still enables it, and that body carries no model.
    oldSels[0].value = "null";
    await oldSels[0].fire("change");
    await settle();
    check("the auth row still enables the button", oldGo.disabled === false,
      oldGo.disabled);
    posted.length = 0;
    await oldGo.fire("click");
    await settle();
    const oldBody = (posted[0] || {}).body || {};
    check("and the body carries no model and no profile",
      !("model" in oldBody) && !("profile" in oldBody), oldBody);
    PROFILES.profile_details = saved;
  }

  /* --- the form's opening reads (claunch-az31y.2.1) ------------------- */
  {
    ctx.drop();
    reads.length = 0;
    let open = null;
    holdProfiles = new Promise((resolve) => { open = resolve; });
    const form = ctx.render(CLAUDE_SESSION);
    await settle();
    const sels = tags(form, "select");
    check("the model row is drawn before /api/profiles answers",
      sels[1].options.some((o) => o.value === "opus"), sels[1].options.map((o) => o.value));
    const urgentOf = (prefix) => reads.filter((r) => r.url.startsWith(prefix)).map((r) => r.urgent);
    check("/api/profiles is read outside the batch", urgentOf("/api/profiles").join() === "true",
      urgentOf("/api/profiles"));
    check("/api/borrow-options is read outside the batch", urgentOf("/api/borrow-options").join() === "true",
      urgentOf("/api/borrow-options"));
    // A model picked while the read is out survives the redraw it brings.
    sels[1].value = "opus";
    await sels[1].fire("change");
    open();
    holdProfiles = null;
    await settle();
    check("a model picked meanwhile is kept", sels[1].value === "opus", sels[1].value);
  }

  console.log("reborrowprofiles_check: " + (failures ? `${failures} failing` : "ok"));
  process.exitCode = failures ? 1 : 0;
}
main().catch((err) => { console.error(err); process.exitCode = 1; });
