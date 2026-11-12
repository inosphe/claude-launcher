/* Chat mode (claunch-w4264): the session's conversation as chat, in a split
   pane beside its terminal (app.js SPLIT_PANES.chat, the 💬 chat button).

   An optional second rendering of the same stream, in the manner of orca's
   terminal-backed chat: the agent keeps running in its terminal, and this
   pane draws what the agent recorded -- user turns, assistant turns made of
   text, thinking and tool cards -- from GET /api/sessions/<name>/chat. The
   daemon reads the transcript and assembles the turns through the session's
   provider strategy (daemon/chat_stream.py), so a provider the daemon has no
   strategy for answers `supported: false` and the pane says so. Typing here
   hands the text to the session (POST /deliver), as if typed in its terminal.

   ChatFilter is the one rule for "show thinking / show tool calls", shared
   with the HTML view's checkboxes (app.js applyTranscriptFilter). Nothing is
   dropped by it: hidden blocks are not drawn, and a message with nothing left
   to show is not drawn at all. Each surface remembers its own choice.

   Everything from the daemon goes in through textContent. */

globalThis.ChatFilter = (() => {
  "use strict";
  const DEFAULT = Object.freeze({ thinking: true, tools: true });
  const keyOf = (scope) => {
    const base = typeof BASE === "string" ? BASE : "";
    return `claunch_chat_filter:${scope}:${base}`;
  };
  /* A stored filter, field by field: junk falls back to "shown". */
  function parse(raw) {
    let doc = null;
    try { doc = JSON.parse(raw || "null"); } catch {}
    const out = { ...DEFAULT };
    if (doc && typeof doc === "object") {
      for (const k of Object.keys(DEFAULT)) if (typeof doc[k] === "boolean") out[k] = doc[k];
    }
    return out;
  }
  function load(scope) {
    try { return parse(localStorage.getItem(keyOf(scope))); } catch { return { ...DEFAULT }; }
  }
  function save(scope, filter) {
    try { localStorage.setItem(keyOf(scope), JSON.stringify(parse(JSON.stringify(filter)))); } catch {}
  }
  /* Which filter group a block belongs to: "thinking", "tools", or "" for
     prose, which no filter hides. Takes both shapes -- the HTML view's
     transcript blocks (tool_use / tool_result) and the chat's (tool). */
  function groupOf(type) {
    if (type === "thinking") return "thinking";
    if (type === "tool" || type === "tool_use" || type === "tool_result") return "tools";
    return "";
  }
  function shows(filter, type) {
    const g = groupOf(type);
    return !g || (filter ? filter[g] !== false : true);
  }
  /* What a record holds besides prose: "thinking", "tools", "quiet" (both,
     no prose), or "" when it has prose. The HTML view puts it on the record
     so its CSS can hide a record once every block in it is hidden. */
  function onlyOf(types) {
    const groups = new Set((types || []).map(groupOf));
    if (!groups.size || groups.has("")) return "";
    if (groups.size === 2) return "quiet";
    return [...groups][0];
  }
  function visibleBlocks(filter, blocks) {
    return (blocks || []).filter((b) => shows(filter, b && b.type));
  }
  return { DEFAULT, parse, load, save, groupOf, shows, onlyOf, visibleBlocks, keyOf };
})();

globalThis.ChatMode = (() => {
  "use strict";
  const POLL_MS = 1500;
  const LIMIT_START = 300;     // records read from the end; the daemon's RECORDS_DEFAULT
  const LIMIT_MAX = 2000;      // the daemon's RECORDS_MAX
  const NEAR_END = 40;         // px from the bottom that still counts as following

  const node = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };

  /* One line saying what a tool was handed: the command, the path, else the
     JSON squeezed onto a line. */
  function toolSummary(block) {
    const raw = block && block.input ? String(block.input.text || "") : "";
    let doc = null;
    try { doc = JSON.parse(raw); } catch {}
    let line = "";
    if (doc && typeof doc === "object") {
      for (const k of ["command", "file_path", "path", "pattern", "url", "query", "description"]) {
        if (typeof doc[k] === "string" && doc[k]) { line = doc[k]; break; }
      }
    }
    if (!line) line = raw;
    line = line.replace(/\s+/g, " ").trim();
    return line.length > 120 ? line.slice(0, 119) + "…" : line;
  }

  function clipped(doc) {
    if (!doc) return "";
    const text = String(doc.text || "");
    if (!doc.clipped) return text;
    const rest = Math.max(0, (doc.full || 0) - text.length);
    return `${text}\n… ${rest} more characters (open the HTML view for the record)`;
  }

  function prose(text, markdown) {
    if (markdown && typeof globalThis.mdInto === "function") {
      return globalThis.mdInto(node("div", null, "chatm-md md"), text || "");
    }
    return node("div", text || "", "chatm-text");
  }

  function renderBlock(b) {
    if (b.type === "text") return null;   // drawn by the bubble itself
    if (b.type === "thinking") {
      const d = node("details", null, "chatm-think");
      d.append(node("summary", "thinking"));
      d.append(node("div", b.text || "", "chatm-text"));
      return d;
    }
    if (b.type === "tool") {
      const res = b.result;
      const state = !res ? "pending" : res.error ? "error" : "done";
      const d = node("details", null, `chatm-tool chatm-tool-${state}`);
      const sum = node("summary");
      sum.append(node("span", b.orphan ? "◂ result" : `▸ ${b.name || "tool"}`, "chatm-tool-name"));
      const what = b.orphan ? "its call is above what is loaded" : toolSummary(b);
      if (what) sum.append(node("span", what, "chatm-tool-arg"));
      sum.append(node("span", state === "pending" ? "running…" : state === "error" ? "error" : "", "chatm-tool-state"));
      d.append(sum);
      if (b.input) {
        d.append(node("div", "input", "chatm-kind"));
        d.append(node("pre", clipped(b.input), "chatm-pre"));
      }
      if (res) {
        d.append(node("div", res.error ? "error" : "result", "chatm-kind"));
        d.append(node("pre", clipped(res), "chatm-pre"));
      }
      return d;
    }
    return null;
  }

  /* One message as a bubble, or null when the filter leaves nothing of it.
     Prose runs between the cards in the order the agent wrote them. */
  function renderMessage(m, filter, markdown) {
    const blocks = globalThis.ChatFilter.visibleBlocks(filter, m.blocks);
    if (!blocks.length) return null;
    const box = node("div", null, `chatm-msg chatm-${m.role === "user" ? "user" : "asst"}${m.sidechain ? " chatm-side" : ""}`);
    box.dataset.id = m.id;
    const head = node("div", null, "chatm-head");
    head.append(node("span", m.role === "user" ? "you" : m.sidechain ? "subagent" : "assistant", "chatm-role"));
    if (m.ts) {
      const t = Date.parse(m.ts);
      if (Number.isFinite(t)) {
        const when = node("span", new Date(t).toLocaleTimeString(), "chatm-ts");
        when.title = m.ts;
        head.append(when);
      }
    }
    box.append(head);
    for (const b of blocks) {
      const piece = b.type === "text" ? prose(b.text, markdown && m.role !== "user") : renderBlock(b);
      if (piece) box.append(piece);
    }
    return box;
  }

  function makePane({ root, session }) {
    const base = "/api/sessions/" + encodeURIComponent(session);
    let filter = globalThis.ChatFilter.load("chat");
    let markdown = true;
    let limit = LIMIT_START;
    let doc = null, error = "", notice = "", busy = false, sending = false;
    let total = null, timer = null, gen = 0;
    let list = null, status = null, more = null, input = null, sendBtn = null;
    const openDetails = new Set();   // tool/thinking cards the reader opened, kept across redraws

    async function fetchChat(force) {
      if (busy) return;
      busy = true;
      const mine = gen;
      try {
        const q = new URLSearchParams({ limit: String(limit) });
        if (!force && total != null) q.set("known_total", String(total));
        const r = await api(`${base}/chat?${q}`);
        const out = await r.json().catch(() => ({}));
        if (mine !== gen) return;
        if (!r.ok) throw Error(out.error || `HTTP ${r.status}`);
        error = "";
        if (out.unchanged) { drawStatus(); return; }
        doc = out; total = out.total;
        draw();
      } catch (exc) {
        if (mine === gen) { error = exc.message; drawStatus(); }
      } finally { busy = false; }
    }

    function atEnd() {
      return !list || list.scrollHeight - list.scrollTop - list.clientHeight <= NEAR_END;
    }

    function drawStatus() {
      if (!status) return;
      const bits = [];
      if (error) bits.push(error);
      else if (notice) bits.push(notice);
      else if (doc && doc.supported === false) bits.push(doc.reason || "chat mode is not available for this harness");
      else if (doc) bits.push(`${doc.messages.length} messages · ${doc.strategy || ""} stream · records ${doc.start || 0}–${doc.total}`);
      else bits.push("loading…");
      status.textContent = bits.join(" · ");
      status.classList.toggle("chatm-error", !!error);
      if (more) more.classList.toggle("hidden", !(doc && doc.has_more && limit < LIMIT_MAX));
    }

    function draw() {
      if (!list) return;
      const follow = atEnd();
      const keep = list.scrollTop;
      list.querySelectorAll("details[open]").forEach((d) => {
        const key = d.dataset.key; if (key) openDetails.add(key);
      });
      list.replaceChildren();
      const msgs = (doc && doc.messages) || [];
      let shown = 0;
      for (const m of msgs) {
        const box = renderMessage(m, filter, markdown);
        if (!box) continue;
        box.querySelectorAll("details").forEach((d, i) => {
          const key = `${m.id}:${i}`;
          d.dataset.key = key;
          if (openDetails.has(key)) d.open = true;
          d.addEventListener("toggle", () => { if (d.open) openDetails.add(key); else openDetails.delete(key); });
        });
        list.append(box); shown += 1;
      }
      if (!shown) {
        list.append(node("p", doc && doc.supported === false ? "" : "nothing to show yet" +
          (msgs.length ? " with this filter" : ""), "chatm-empty"));
      }
      if (follow) list.scrollTop = list.scrollHeight; else list.scrollTop = keep;
      drawStatus();
      if (input) input.disabled = sendBtn.disabled = sending || !!(doc && doc.supported === false);
    }

    async function send() {
      const text = (input.value || "").trim();
      if (!text || sending) return;
      sending = true; notice = ""; draw();
      try {
        const r = await api(`${base}/deliver`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text }),
        });
        const out = await r.json().catch(() => ({}));
        if (!r.ok) throw Error(out.error || `HTTP ${r.status}`);
        if (out.delivered === false) notice = "the session did not take it: it is not running or not reading input";
        else { input.value = ""; notice = "sent"; }
      } catch (exc) { error = exc.message; }
      finally { sending = false; draw(); input.focus(); fetchChat(true); }
    }

    function checkbox(label, key, title) {
      const lab = node("label", null, "chatm-filter");
      lab.title = title;
      const box = node("input");
      box.type = "checkbox";
      box.checked = key === "markdown" ? markdown : filter[key] !== false;
      box.addEventListener("change", () => {
        if (key === "markdown") markdown = box.checked;
        else { filter = { ...filter, [key]: box.checked }; globalThis.ChatFilter.save("chat", filter); }
        draw();
      });
      lab.append(box, node("span", label));
      return lab;
    }

    function build() {
      const el = root(); if (!el) return;
      const shell = node("div", null, "chatm-pane");
      const bar = node("div", null, "chatm-bar");
      bar.append(
        checkbox("thinking", "thinking", "show the assistant's thinking blocks"),
        checkbox("tool calls", "tools", "show tool calls and their results"),
        checkbox("markdown", "markdown", "draw assistant text as markdown"),
      );
      status = node("span", "loading…", "chatm-status");
      status.setAttribute("aria-live", "polite");
      more = node("button", "load older", "wf-btn chatm-more hidden");
      more.type = "button";
      more.title = "read further back in the conversation";
      more.onclick = () => { limit = Math.min(LIMIT_MAX, limit * 2); fetchChat(true); };
      bar.append(status, more);
      list = node("div", null, "chatm-list");
      const form = node("form", null, "chatm-compose");
      input = node("textarea", null, "chatm-input");
      input.rows = 2;
      input.placeholder = `message ${session} — Enter sends, Shift+Enter breaks the line`;
      input.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
      });
      sendBtn = node("button", "send", "wf-btn chatm-send");
      sendBtn.type = "submit";
      form.addEventListener("submit", (ev) => { ev.preventDefault(); send(); });
      form.append(input, sendBtn);
      shell.append(bar, list, form);
      el.replaceChildren(shell);
    }

    function open() {
      build();
      fetchChat(true);
      timer = setInterval(() => {
        if (typeof document !== "undefined" && document.hidden) return;
        fetchChat(false);
      }, POLL_MS);
    }
    function stop() { gen += 1; if (timer) clearInterval(timer); timer = null; }
    return { open, stop };
  }

  let view = null, el = null, host = null, name = "";
  function mount(target, session) {
    if (view && host === target && name === session && target.contains(el)) return;
    unmount();
    el = document.createElement("div"); el.className = "chatm-host";
    target.replaceChildren(el); name = session; host = target;
    view = makePane({ root: () => el, session }); view.open();
  }
  function unmount() { if (view) view.stop(); view = null; if (el) el.remove(); el = host = null; name = ""; }
  return { mount, unmount, renderMessage, toolSummary };
})();
