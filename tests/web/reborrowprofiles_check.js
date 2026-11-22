/* Restart settings changes three answers in one stop — and never the harness.

   claunch-nt1u0: the detail panel's Restart settings now also says which
   profile's config the session reads and which model it starts on, in the
   same restart as the auth answer. The operator's rule beside it (2026-11-22)
   is that a restart cannot change the *harness*: a conversation belongs to
   the program that wrote it. That rule is what most of this harness measures,
   because a picker that silently offers a harness swap is the failure the
   daemon's refusal cannot prevent — the person learns it from a 400 instead
   of from the row.

   The checks that matter:
   - the profile row offers every profile, but another harness's profile is
     disabled and says why (a picker that hides them teaches nothing);
   - the session's own profile is always selectable and preselected;
   - the model row lists the harness's aliases with the backend id each
     reaches for THAT profile, and "(harness default)" is always there;
   - pressing Restart sends `profile` and `model` in the *same* body as the
     auth answer when they changed, and omits them when they did not — three
     restarts for one decision was the bug;
   - the body never carries `harness`, because the route refuses it. */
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

/* Two profiles this session could move to and one it could not: `work` and
   `solo` run claude like the session does; `ds4` runs pi. */
const PROFILES = {
  profile_options: [
    { value: "work:claude", label: "work/claude", profile: "work",
      harness: "claude", default: true, harness_available: true },
    { value: "solo:claude", label: "solo/claude", profile: "solo",
      harness: "claude", default: true, harness_available: true },
    { value: "ds4:pi", label: "ds4/pi", profile: "ds4",
      harness: "pi", default: true, harness_available: true },
  ],
  profile_details: [
    { name: "work:claude", profile: "work", harness: "claude",
      model_ids: { opus: "claude-opus-5-5", sonnet: "claude-sonnet-5-5" } },
    { name: "solo:claude", profile: "solo", harness: "claude",
      model_ids: { opus: "solo-opus-id" } },
  ],
};

const posted = [];
const api = async (url, init) => {
  if (url.startsWith("/api/profiles")) {
    return { ok: true, status: 200, json: async () => PROFILES };
  }
  if (url.endsWith("/reborrow")) {
    posted.push({ url, body: JSON.parse(init.body) });
    return {
      ok: true, status: 200,
      json: async () => ({
        borrow: null, null_token: false, profile: "solo:claude",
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
// harness is about the other two rows, and a pool here would put a fourth
// select in the counts below.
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
  /* --- the two rows are drawn ------------------------------------------- */
  ctx.drop();
  const box = ctx.render(CLAUDE_SESSION);
  await settle();
  const selects = tags(box, "select");
  check("three pickers: auth, profile, model", selects.length === 3, selects.length);
  const authSel = selects[0];
  const profileSel = selects[1];
  const modelSel = selects[2];

  /* --- the profile row offers every profile, and only same-harness is pickable */
  const opts = profileSel.options;
  check("every listed profile is present", opts.length === 3,
    opts.map((o) => o.value));
  const ds4 = opts.find((o) => o.value === "ds4:pi");
  check("another harness's profile is drawn, not hidden", !!ds4);
  check("...and is disabled", !!ds4 && ds4.disabled === true);
  check("...saying which harness it runs and the rule",
    !!ds4 && /pi/.test(ds4.title) && /cannot change the harness/.test(ds4.title),
    ds4 && ds4.title);
  const solo = opts.find((o) => o.value === "solo:claude");
  check("a same-harness profile is selectable", !!solo && solo.disabled === false);
  check("the session's own profile is preselected",
    profileSel.value === "work:claude", profileSel.value);
  check("and the session's own profile is selectable",
    opts.some((o) => o.value === "work:claude" && o.disabled === false));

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

  /* --- picking a profile re-reads that profile's model ids --------------- */
  profileSel.value = "solo:claude";
  await profileSel.fire("change");
  const movedOpus = modelSel.options.find((o) => o.value === "opus");
  check("the model row follows the profile's own model_ids",
    !!movedOpus && /solo-opus-id/.test(movedOpus.textContent),
    movedOpus && movedOpus.textContent);

  /* --- no change: the button is dead ------------------------------------ */
  await settle();
  const goBtn = walk(box).find((n) => n.tag === "button" && n.text === "Restart");
  check("Restart is present", !!goBtn);
  // back to the state the session is already in
  profileSel.value = "work:claude";
  await profileSel.fire("change");
  modelSel.value = "sonnet";
  await modelSel.fire("change");
  await settle();
  check("with nothing changed the button is disabled", goBtn.disabled === true,
    goBtn.disabled);

  /* --- one press carries profile+model+auth together -------------------- */
  profileSel.value = "solo:claude";
  await profileSel.fire("change");
  modelSel.value = "opus";
  await modelSel.fire("change");
  await settle();
  check("a changed profile or model enables the button", goBtn.disabled === false,
    goBtn.disabled);
  posted.length = 0;
  await goBtn.fire("click");
  await settle();
  check("one request, not three", posted.length === 1, posted.length);
  const body = (posted[0] || {}).body || {};
  check("the body names the picked profile", body.profile === "solo:claude", body);
  check("the body names the picked model", body.model === "opus", body);
  check("the body carries the auth answer in the same call",
    "borrow" in body, body);
  check("the body never carries 'harness'", !("harness" in body), body);

  /* --- only what changed is sent --------------------------------------- */
  ctx.drop();
  const clean = ctx.render(CLAUDE_SESSION);
  await settle();
  const cleanSels = tags(clean, "select");
  const cleanGo = walk(clean).find((n) => n.tag === "button" && n.text === "Restart");
  // move only the model
  cleanSels[2].value = "opus";
  await cleanSels[2].fire("change");
  await settle();
  posted.length = 0;
  await cleanGo.fire("click");
  await settle();
  const onlyModel = (posted[0] || {}).body || {};
  check("an unchanged profile is not sent", !("profile" in onlyModel), onlyModel);
  check("the changed model is sent", onlyModel.model === "opus", onlyModel);

  /* --- a stored model the harness no longer lists ---------------------- */
  // claunch-k3m8i. The harness still declares models, but none of them is the
  // one this session stores: a profile whose `model_choices` alias was taken
  // out after the session started. The row used to fall back to
  // "(harness default)", so the select held "" while the session held
  // "gpt-old" — and touching only the auth answer posted `model: ""`, which
  // the daemon accepts and which erases the stored model. The profile row
  // already answers this with `(current …)`; the model row did not. The
  // option must carry the stored value itself, so "unchanged" reads as
  // unchanged to both the button and the body.
  {
    ctx.drop();
    const stale = ctx.render({
      session: { name: "c", profile: "work:claude", harness: "claude",
                 model: "gpt-old" },
      harness: { name: "claude", auth: "claude", borrowable: true,
                 borrow_mode: "provider-token", models: ["haiku", "sonnet", "opus"] },
    });
    await settle();
    const staleSels = tags(stale, "select");
    const staleModel = staleSels[2];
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
    staleSels[0].value = "null";
    await staleSels[0].fire("change");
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
    const movedSels = tags(moved, "select");
    movedSels[2].value = "opus";
    await movedSels[2].fire("change");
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
    const clearedSels = tags(cleared, "select");
    clearedSels[2].value = "";
    await clearedSels[2].fire("change");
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

  /* --- a harness that declares no models still gets a usable profile row - */
  ctx.drop();
  const pi = ctx.render({
    session: { name: "p", profile: "work:pi", harness: "pi" },
    harness: { name: "pi", auth: "api-key", borrowable: true, borrow_mode: "token" },
  });
  await settle();
  const piSels = tags(pi, "select");
  check("a model-less harness leaves the model row disabled",
    piSels[2].disabled === true, piSels[2].disabled);
  check("...and says why", /no selectable models/.test(piSels[2].title),
    piSels[2].title);
  // The harness row must still offer profiles — and the ds4:pi one is now the
  // same harness, so it is pickable here.
  const piDs4 = piSels[1].options.find((o) => o.value === "ds4:pi");
  check("the same-harness rule follows the session's harness",
    !!piDs4 && piDs4.disabled === false, piDs4 && piDs4.disabled);

  /* --- an older daemon: the profile row cannot be filled ---------------- */
  {
    ctx.drop();
    const saved = PROFILES.profile_options;
    PROFILES.profile_options = [];
    PROFILES.profile_details = [];
    const old = ctx.render(CLAUDE_SESSION);
    await settle();
    const oldSels = tags(old, "select");
    check("an unfillable profile row is disabled", oldSels[1].disabled === true,
      oldSels[1].disabled);
    // The model row does not depend on /api/profiles: the harness's own
    // declaration (`data.harness.models`) is enough, so it still offers the
    // session's choices — only the backend-id labels are missing.
    check("...and the model row still offers the harness's choices",
      oldSels[2].options.some((o) => o.value === "opus"),
      oldSels[2].options.map((o) => o.value));
    const oldGo = walk(old).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    check("...and an empty row is not read as a change",
      oldGo.disabled === true, oldGo.disabled);
    // The auth row still enables it, and that body carries no empty profile.
    oldSels[0].value = "null";
    await oldSels[0].fire("change");
    await settle();
    check("the auth row still enables the button", oldGo.disabled === false,
      oldGo.disabled);
    posted.length = 0;
    await oldGo.fire("click");
    await settle();
    check("and the body omits the profile it could not answer",
      !("profile" in ((posted[0] || {}).body || {})), posted[0] && posted[0].body);
    PROFILES.profile_options = saved;
    PROFILES.profile_details = [
      { name: "work:claude", profile: "work", harness: "claude",
        model_ids: { opus: "claude-opus-5-5", sonnet: "claude-sonnet-5-5" } },
      { name: "solo:claude", profile: "solo", harness: "claude",
        model_ids: { opus: "solo-opus-id" } },
    ];
  }

  /* --- an older daemon: BOTH rows cannot be filled --------------------- */
  // The guard above only covered the profile row, because CLAUDE_SESSION's
  // harness declares models. A daemon that answers neither /api/profiles nor
  // data.harness.models leaves the model row disabled and empty too, and the
  // raw-value comparison read that as "the model changed to nothing": a
  // session whose stored model is sonnet posted {"model": ""} when only its
  // auth was touched, and the restart erased the model.
  {
    ctx.drop();
    const saved = PROFILES.profile_options;
    PROFILES.profile_options = [];
    PROFILES.profile_details = [];
    const noModels = {
      session: { name: "c", profile: "work:claude", harness: "claude", model: "sonnet" },
      harness: { name: "claude", auth: "claude", borrowable: true,
                 borrow_mode: "provider-token" },
    };
    const bare = ctx.render(noModels);
    await settle();
    const bareSels = tags(bare, "select");
    check("an unfillable model row is disabled", bareSels[2].disabled === true,
      bareSels[2].disabled);
    const bareGo = walk(bare).find((n) => n.tag === "button" && n.text === "Restart");
    await settle();
    check("...and an empty model row is not read as a change",
      bareGo.disabled === true, bareGo.disabled);
    bareSels[0].value = "null";
    await bareSels[0].fire("change");
    await settle();
    check("the auth row still enables the button with an empty model row",
      bareGo.disabled === false, bareGo.disabled);
    posted.length = 0;
    await bareGo.fire("click");
    await settle();
    const bareBody = (posted[0] || {}).body || {};
    check("and the body omits the model it could not answer",
      !("model" in bareBody), bareBody);
    check("...so an untouched model is not erased",
      bareBody.model !== "", bareBody);
    PROFILES.profile_options = saved;
    PROFILES.profile_details = [
      { name: "work:claude", profile: "work", harness: "claude",
        model_ids: { opus: "claude-opus-5-5", sonnet: "claude-sonnet-5-5" } },
      { name: "solo:claude", profile: "solo", harness: "claude",
        model_ids: { opus: "solo-opus-id" } },
    ];
  }

  console.log("reborrowprofiles_check: " + (failures ? `${failures} failing` : "ok"));
  process.exitCode = failures ? 1 : 0;
}
main().catch((err) => { console.error(err); process.exitCode = 1; });
