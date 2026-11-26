/* The Settings card for daemon.test_output_dir (claunch-pyv3d.1), run
   against stub nodes.

   GET /api/test-output-dir answers the saved setting ("" when unset) and
   the root it resolves to now; there is no PUT — the card is read-only.
   What is checked: the card reads "reading…" before the first answer; an
   empty setting shows the default-root note, a set value shows the saved
   line, both show the resolved "Root now:" line; a failed GET shows the
   error; the card never writes.
   claunch-gb7db: a Windows answer (platform "windows" with a `windows`
   block) adds the collapsible Defender / Dev Drive guidance -- A then B,
   every command as given with the root filled in, the Dev Drive state in
   its three forms -- and a POSIX answer shows none of it. */
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "app.js"),
  "utf8");

let failures = 0;
function check(name, cond, extra) {
  if (cond) return;
  failures += 1;
  console.log(`FAIL ${name}${extra === undefined ? "" : ` — ${JSON.stringify(extra)}`}`);
}

function slice(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

function node(tag, cls, text) {
  return {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], on: {}, checked: false, disabled: false, id: "", type: "",
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { for (const c of cs) this.children.push(c); },
    addEventListener(ev, fn) { (this.on[ev] = this.on[ev] || []).push(fn); },
  };
}

function texts(card) {
  return card.children.filter((c) => c.tag === "p").map((c) => c.text);
}

function build(answers) {
  const calls = [];
  let renders = 0;
  const api = async (url, opts) => {
    calls.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
    const next = answers.shift();
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const code = slice("/* Test output directory (claunch-pyv3d.1)",
                     "/* Browser login lifetime (claunch-vagw7)");  // the delegate card was removed in claunch-cvife.1
  const w = new Function(
    "el", "document", "api", "renderWorkspaces", "wsOpen",
    code + "\nreturn { testOutputDir, testOutputDirCard, refreshTestOutputDir };")(
    node, { createElement: (tag) => node(tag) }, api, () => { renders += 1; }, true);
  return { w, calls, renders: () => renders };
}

(async () => {
  {
    const { w } = build([]);
    const card = w.testOutputDirCard();
    check("before the first answer the card is reading", texts(card).includes("reading…"), texts(card));
    check("before the first answer no root line", !texts(card).some((t) => t.startsWith("Root now:")), texts(card));
  }

  {
    const { w, calls } = build([
      { status: 200, body: { configured: "", resolved: "/home/u/.claude-launcher/basetemp" } },
    ]);
    await w.refreshTestOutputDir();
    check("refresh is a GET of the setting", calls[0].url === "/api/test-output-dir" && calls[0].method === "GET", calls);
    const card = w.testOutputDirCard();
    check("unset: the card says the default root is in use",
          texts(card).includes("daemon.test_output_dir: (not set — the built-in default root)"), texts(card));
    check("unset: the Root now line shows the resolved default",
          texts(card).includes("Root now: /home/u/.claude-launcher/basetemp"), texts(card));
  }

  {
    const { w, calls } = build([
      { status: 200, body: { configured: "/data/test-output", resolved: "/data/test-output" } },
    ]);
    await w.refreshTestOutputDir();
    const card = w.testOutputDirCard();
    check("set: the card shows the saved value",
          texts(card).includes("daemon.test_output_dir: /data/test-output"), texts(card));
    check("set: the Root now line shows the resolved root",
          texts(card).includes("Root now: /data/test-output"), texts(card));
    check("the card never writes", calls.every((c) => c.method === "GET"), calls);
  }

  {
    const { w } = build([{ status: 500, body: { error: "config unreadable" } }]);
    await w.refreshTestOutputDir();
    const card = w.testOutputDirCard();
    check("a failed GET shows the error",
          card.children.some((c) => c.cls === "error" && c.text.includes("config unreadable")),
          card.children.map((c) => c.text));
    check("a failed GET shows no root line", !texts(card).some((t) => t.startsWith("Root now:")), texts(card));
  }

  function walk(n, out) {
    out.push(n);
    for (const c of n.children || []) walk(c, out);
    return out;
  }
  const winBlock = (state, detail) => ({
    path: "F:\\t", drive: "F:",
    dev_drive: { state, detail },
    commands: {
      devdrv_query: "fsutil devdrv query F:", devdrv_trust: "fsutil devdrv trust F:",
      perf_get: "Get-MpPreference | Select-Object PerformanceModeStatus",
      perf_set: "Set-MpPreference -PerformanceModeStatus Enabled",
      rtp_get: "Get-MpComputerStatus | Select-Object RealTimeProtectionEnabled",
      config_line: 'test_output_dir: "F:/t"',
      exclusion_add: "Add-MpPreference -ExclusionPath 'F:\\my t''s'",
      exclusion_get: "Get-MpPreference | Select-Object -ExpandProperty ExclusionPath",
      exclusion_remove: "Remove-MpPreference -ExclusionPath 'F:\\my t''s'",
    },
    docs: { dev_drive: "https://learn.microsoft.com/windows/dev-drive/",
            performance_mode: "https://learn.microsoft.com/defender-endpoint/x",
            exclusion: "https://support.microsoft.com/y" },
  });

  {
    const win = winBlock("trusted", "신뢰할 수 있는 개발자 볼륨입니다.");
    const { w } = build([{ status: 200, body: { configured: "F:/t", resolved: "F:/t",
                                                 platform: "windows", windows: win } }]);
    await w.refreshTestOutputDir();
    const card = w.testOutputDirCard();
    const box = card.children.find((c) => c.tag === "details");
    check("windows: the guidance is a collapsible block", !!box, card.children.map((c) => c.tag));
    const all = walk(box, []);
    const codes = all.filter((n) => n.tag === "code").map((n) => n.text);
    for (const cmd of Object.values(win.commands)) {
      check(`windows: command shown verbatim: ${cmd}`, codes.includes(cmd), codes);
    }
    const heads = all.filter((n) => n.tag === "h4").map((n) => n.text);
    check("windows: A comes before B", heads.length === 2 && heads[0].startsWith("A.") && heads[1].startsWith("B."), heads);
    const qIdx = codes.indexOf(win.commands.devdrv_query);
    const xIdx = codes.indexOf(win.commands.exclusion_add);
    check("windows: A's commands precede B's", qIdx >= 0 && xIdx > qIdx, codes);
    check("windows: every command has a Copy button",
          all.filter((n) => n.tag === "button").length === codes.length, all.filter((n) => n.tag === "button").length);
    const state = all.find((n) => (n.cls || "").includes("testout-devdrive"));
    check("windows: trusted state line", state && state.cls.includes("testout-devdrive-trusted")
          && state.text.includes("F:") && state.text.includes("trusted Dev Drive"), state && state.text);
    const links = all.filter((n) => n.tag === "a").map((n) => n.href);
    check("windows: the three Microsoft links", links.length === 3 && links.every((h) => h.startsWith("https://")), links);
    check("windows: the B intro names the path", all.some((n) => n.tag === "p" && n.text.includes("F:\\t")),
          all.filter((n) => n.tag === "p").map((n) => n.text));
  }

  for (const [state, want] of [["no", "is not a Dev Drive"], ["unknown", "could not be determined"]]) {
    const { w } = build([{ status: 200, body: { configured: "", resolved: "C:/t",
                                                 platform: "windows", windows: winBlock(state, "") } }]);
    await w.refreshTestOutputDir();
    const all = walk(w.testOutputDirCard(), []);
    const line = all.find((n) => (n.cls || "").includes("testout-devdrive"));
    check(`windows: ${state} state line`, line && line.cls.includes(`testout-devdrive-${state}`)
          && line.text.includes(want), line && line.text);
  }

  {
    const { w } = build([{ status: 200, body: { configured: "", resolved: "/home/u/.claude-launcher/basetemp",
                                                 platform: "posix", windows: winBlock("no", "") } }]);
    await w.refreshTestOutputDir();
    const all = walk(w.testOutputDirCard(), []);
    check("posix: no Windows guidance", !all.some((n) => n.tag === "details" || n.tag === "code"),
          all.map((n) => n.tag));
  }

  if (failures) {
    console.log(`testoutputdir_check: ${failures} failure(s)`);
    process.exit(1);
  }
  console.log("testoutputdir_check ok");
})().catch((err) => { console.error(err); process.exit(1); });
