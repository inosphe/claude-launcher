/* All threads page (#/threads, claunch-8k02k): every session's thread
   conversations on one screen. The threads pane beside a terminal shows one
   session's threads; this page reads the same store across sessions.
   tree and newest carry a composer under the thread shown (claunch-1qj0b),
   the same post as the session's threads pane: text, and images pasted,
   dropped or picked (🖼), each staged first. feed stays read-only.

   Three view modes (claunch-zny1o), each its own route:
   - tree   (#/threads, #/threads/tree/<thread>): a list panel of sessions,
     each with its threads under it; the thread picked shows on the right.
   - newest (#/threads/newest): the list panel lists every thread, most
     recently active first, and the right side shows only the newest one.
   - feed   (#/threads/feed): every thread with its conversation as cards,
     a page at a time (GET /api/threads/history).
   tree and newest read the list from GET /api/threads/index (no message
   bodies) and one conversation from GET /api/threads/<id>, which reads
   without moving any read position.

   A sent message shows as a draft bubble until the read that follows the
   post brings it back (claunch-gosgd): the composer empties on the answer
   and the conversation is read again after it, so the window between the
   two would otherwise show neither. The draft is kept in localStorage for
   that window, so a reload in it loses nothing, and is dropped as soon as
   the message comes back from the server or after SENT_TTL.

   Every mode keeps itself current (claunch-8vofx): while the page is open
   and its tab is shown, a poll every POLL_MS asks the same route with
   `since=<stamp>`, the store's change stamp from the last answer. Nothing
   changed is a few bytes and no redraw; a change brings the list (or the
   feed page), redrawn only when it differs, and the conversation on the
   right is read again only when its row moved. A poll does not run over a
   read or a post of the page's own, and a redraw keeps the list's scroll
   and the composer's caret. */
(() => {
  const POLL_MS = 3000;
  const VIEWS = [
    ["tree", "Sessions › threads", "Sessions with their threads in a list panel; pick a thread to read it."],
    ["newest", "Newest thread", "Only the most recently active thread, with the thread list beside it."],
    ["feed", "Feed", "Every thread with its conversation, most recently active first, a page at a time."],
  ];
  const isView = (v) => VIEWS.some(([name]) => name === v);
  const state = {
    // `selected` is the tree's pick; `newestPick` is newest's own, and an
    // empty one means "follow the newest thread". They are kept apart so the
    // newest tab does not take the tree's pick away (claunch-8aw16.3).
    open: false, view: "tree", selected: "", newestPick: "", page: 1, session: "", status: "",
    data: null, index: null, detail: null, error: "", detailError: "",
    collapsed: new Set(), seq: 0, detailSeq: 0,
    // How many rows of the list panel are drawn so far, and where the panel
    // was scrolled when it last grew (claunch-jfb6u).
    listShown: 0, listScroll: 0, detailBusy: false,
    // 「안 읽은 것만」 (claunch-8aw16.6): the list keeps the threads the
    // person's stored read position has not reached. The store answers that
    // count per thread (`user_unread`), so the filter recomputes nothing --
    // it only draws fewer rows.
    unreadOnly: false,
    // 「즐겨찾기만」 (claunch-8aw16.12): the list keeps the threads the person
    // marked, across every session. Each index row carries the store's
    // `favorite`, so this too only draws fewer rows. Closed favorites stay
    // (user decision d-closed): the mark leaves only when the person
    // clears it.
    favoriteOnly: false,
    // Favorite marks posted from this page and not yet read back: the row
    // shows the pressed state until the next index answer carries it.
    favoriting: new Map(),
    // Whether the list's folded section of closed threads is open
    // (claunch-8aw16.16). Shut by default; a closed thread with messages
    // since the close is never in it.
    closedOpen: false,
    // Where the conversation on screen starts being unread (claunch-8aw16.6).
    // The first answer for a thread carries `user_read_before` -- where the
    // person stood when they opened it -- and that is what the marks are drawn
    // from. A poll's read moves the cursor, so following the answer would make
    // the marks flash on and off; the value is pinned until another thread is
    // opened (`loadDetail` sets it), and `{tid, seq}` is that pin.
    seenAt: { tid: "", seq: null },
    // The feed's opened conversations (claunch-8aw16.4): a page carries only
    // each thread's newest messages (the server's HISTORY_PREVIEW), so a card
    // whose thread has more offers them behind 「이전 메시지」. What was opened
    // is kept here by thread id and put back on every read, so a poll does not
    // close what the reader opened.
    feedFull: new Map(),
    // The poll: the change stamp of the last answer and what it was asked
    // with (mode, filters, page), the timer, and reads of the page's own
    // still out.
    stamp: "", stampKey: "", timer: null, busy: 0,
    // The composer, per thread: typed text, images waiting to be sent
    // ([{file, src}]), posts still out, and what the last post said.
    drafts: new Map(), attached: new Map(), sending: new Set(), notice: null, refocus: "",
    // The message each thread's next post answers (claunch-vkkmp.1.1), per
    // thread: {id, who, excerpt}. Picking 답장 on a bubble puts it here; the
    // post carries its id as `reply_to` and the composer shows it as a chip.
    replying: new Map(),
    // The message just sent, per thread, until a read shows it come back
    // (claunch-gosgd): the composer empties on the answer and the
    // conversation is read again after it, so without this the sent text is
    // nowhere on screen for that window.
    sent: new Map(),
    // {tid, seq, mid, until}: the ask a jump shows; renders re-scroll to it
    // until the deadline (claunch-8a47v).
    pin: null,
    // {id, mid}: the message the address names (claunch-6t2m1.1.1). Set by
    // open() from the fourth hash segment, cleared when the address names no
    // message. `jumpMiss` holds the mid the read range could not reach, so
    // the page says so once instead of scrolling nowhere.
    jump: null, jumpMiss: "",
    // A conversation opened at its end (claunch-8aw16.5): set by open() when
    // the address names no message, spent by the render the read answers --
    // loadDetail() sets `bottomFresh` to the thread it read. The paints before
    // that answer (the kept copy, the poll's redraw while the read is out)
    // draw the conversation at the height it had when it was last read, and
    // the read can bring newer messages below that, so they must not spend the
    // mark. A redraw after it is spent keeps the reader's place
    // (claunch-br084.1), so the mark and `bottomFresh` go together there.
    bottomNext: false,
    bottomFresh: false,
  };
  // The sent drafts outlive the page (localStorage): a reload during the
  // window above draws them again. A draft is dropped when a read shows a
  // user message after `base` carrying its body, and after SENT_TTL.
  const SENT_KEY = "claunch_threadsent";
  const SENT_TTL = 10 * 60 * 1000;

  function readSent() {
    try {
      const doc = JSON.parse(localStorage.getItem(SENT_KEY) || "{}");
      return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
    } catch {
      return {};   // no storage here, or a copy another version wrote
    }
  }

  function saveSent(doc) {
    try {
      if (Object.keys(doc).length) localStorage.setItem(SENT_KEY, JSON.stringify(doc));
      else localStorage.removeItem(SENT_KEY);
    } catch { /* private mode, quota */ }
  }

  function keepSent(tid, entry) {
    const doc = readSent();
    doc[tid] = entry;
    saveSent(doc);
  }

  function forgetSent(tid) {
    const doc = readSent();
    if (!(tid in doc)) return;
    delete doc[tid];
    saveSent(doc);
  }

  function sentEntry(raw, now = Date.now()) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    const at = Number(raw.at) || 0;
    if (!at || now - at >= SENT_TTL) return null;
    const text = typeof raw.text === "string" ? raw.text : "";
    const imageCount = Number(raw.imageCount) || 0;
    if (!text.trim() && !imageCount) return null;
    const entry = { text, at, base: Number(raw.base) || 0 };
    if (imageCount) entry.imageCount = imageCount;
    // The message the post wrote, when its answer named it: the read that
    // follows settles the draft by this key, not by its words (claunch-3higx).
    if (typeof raw.mid === "string" && raw.mid) entry.mid = raw.mid;
    if (raw.seq !== undefined && raw.seq !== null) entry.seq = Number(raw.seq);
    return entry;
  }

  function restoreSent() {
    const doc = readSent();
    const now = Date.now();
    let changed = false;
    for (const [tid, raw] of Object.entries(doc)) {
      const entry = sentEntry(raw, now);
      if (!entry) { delete doc[tid]; changed = true; continue; }
      if (!state.sent.has(tid)) state.sent.set(tid, entry);
    }
    if (changed) saveSent(doc);
  }

  // A read that brings the message back settles it; the next redraw drops it.
  // The draft is matched by the message the post wrote -- the post's answer
  // carries it (`message`), so the id (or seq) is the key. Matching on the
  // body alone would settle a newer draft with an older message of the same
  // words, and two sends of one text would fold into one (claunch-3higx).
  // A draft restored from localStorage has no key, and a post whose answer
  // carries no message (a relayed one) falls back to the body after `base`.
  // A failed draft is not on its way: only its own key settles it.
  function settleSent(tid, messages) {
    const shown = state.sent.get(tid) || null;
    const entry = sentEntry(readSent()[tid]) || shown;
    if (!entry) { forgetSent(tid); return; }
    const keyed = !!entry.mid || entry.seq !== undefined;
    if (entry.failed && !keyed) return;
    const list = messages || [];
    const landed = keyed
      ? list.some((m) => m && (entry.mid ? m.id === entry.mid : Number(m.seq) === Number(entry.seq)))
      : list.some((m) => m && m.author === "user"
          && Number(m.seq) > entry.base && typeof m.body === "string" && m.body === entry.text);
    if (!landed) return;
    forgetSent(tid);
    // Only the bubble this entry drew goes: a newer post for the same thread
    // keeps its own.
    if (shown && !shown.failed && (shown.text || "") === (entry.text || "")) state.sent.delete(tid);
  }
  // Each conversation last read, kept for this page load (claunch-m793w):
  // picking a thread read before, or coming back to the page, shows it at
  // once while it is read again. Bounded, oldest first out.
  // One conversation is read a page at a time from its end (claunch-jfb6u);
  // the archive keeps a smaller page than the pane, since it is a page a
  // reader scans rather than a conversation they work in.
  const DETAIL_PAGE = 20;
  // A feed card's whole conversation, when its 「이전 메시지」 is pressed
  // (claunch-8aw16.4). The server's ceiling for one thread read is
  // HISTORY_MESSAGES (200); this asks for that, so a card opened once carries
  // the whole conversation its pane would show.
  const FEED_THREAD_PAGE = 200;
  const DETAIL_CACHE = 64;
  const detailCache = new Map();   // thread id -> its last GET /api/threads/<id> answer
  function keepDetail(data) {
    const id = data && data.thread && data.thread.id;
    if (!id) return;
    detailCache.delete(id);   // re-added last, so the oldest goes first
    detailCache.set(id, data);
    while (detailCache.size > DETAIL_CACHE) detailCache.delete(detailCache.keys().next().value);
  }
  // The conversation the right side should show now: the one held when it
  // is the target, else the target's kept one, else none (Loading…).
  function restoreDetail() {
    const id = target();
    if (id && (!state.detail || state.detail.thread.id !== id)) state.detail = detailCache.get(id) || null;
  }
  // The threads pane's helpers (threads-pane.js loads first on the dashboard).
  const pane = () => globalThis.ThreadsPane || {};
  /* Who called a withdrawn ask off, the pane's own words (claunch-8aw16.14);
     the fallback keeps the user's label when the pane is not loaded. */
  function withdrawnLabelOf(withdrawal) {
    if (typeof pane().withdrawnLabel === "function") return pane().withdrawnLabel(withdrawal);
    if (withdrawal.by === "agent") return "에이전트 질문 취소";
    return `사용자 ${withdrawal.kind === "rediscuss" ? "재논의 요청" : "질문 취소"}`;
  }
  const node = (tag, cls, text) => {
    const value = document.createElement(tag);
    if (cls) value.className = cls;
    if (text !== undefined) value.textContent = String(text);
    return value;
  };
  const when = (iso) => {
    const d = new Date(iso);
    return Number.isNaN(d.valueOf()) ? String(iso || "") : d.toLocaleString();
  };
  // app.js's markdown renderer, when it is loaded (it is on the dashboard);
  // plain text otherwise, never HTML.
  const body = (box, text, thread) => {
    if (typeof globalThis.mdInto === "function") {
      return globalThis.mdInto(box, text, thread ? {thread} : undefined);
    }
    box.textContent = text;
    return box;
  };
  const route = (view, id) => "#/threads/" + view + (id ? "/" + encodeURIComponent(id) : "");
  // Moving between modes and threads goes through the address, so Back and a
  // shared link land on the same view; app.js's router calls open() again.
  function go(view, id) {
    const hash = route(view, id);
    if (globalThis.location && globalThis.location.hash !== hash) globalThis.location.hash = hash;
    else open(view, id);
  }
  const filters = () => {
    const q = new URLSearchParams();
    if (state.session) q.set("session", state.session);
    if (state.status) q.set("status", state.status);
    return q;
  };
  // The newest thread of the list as it stands now: the row newest is about.
  const newestId = () => ((state.index && state.index.threads[0]) || {}).id || "";
  // The thread the right side shows: the picked one in tree, the picked one in
  // newest, and the newest one in newest while nothing is picked (claunch-8aw16.3).
  // The pick is what the reader pressed or the address named; until then newest
  // follows the list, so a thread that gets an answer appears without a reload.
  // A pick the list no longer lists (a filter took it out, it was closed) falls
  // back to the newest rather than drawing an empty side.
  const target = () => {
    if (state.view !== "newest") return state.selected;
    if (!state.newestPick) return newestId();
    const listed = (state.index && state.index.threads) || [];
    return listed.some((t) => t.id === state.newestPick) ? state.newestPick : newestId();
  };

  async function fetchJson(url) {
    const resp = await globalThis.api(url);
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  // What a list answer depends on: the mode's route and its query.
  const listQuery = () => (state.view === "feed"
    ? new URLSearchParams([["page", String(state.page)], ...filters()])
    : filters());
  const listUrl = (q) => (state.view === "feed" ? "/api/threads/history" : "/api/threads/index")
    + (q.toString() ? `?${q}` : "");
  const queryKey = () => `${state.view === "feed" ? "feed" : "index"}?${listQuery()}`;
  function keep(data) {
    state.stamp = (data && data.stamp) || "";
    state.stampKey = queryKey();
  }

  async function load() {
    if (state.view === "feed") return loadFeed();
    const seq = ++state.seq;
    state.busy++;
    try {
      const data = await fetchJson(listUrl(listQuery()));
      if (seq !== state.seq || !state.open) return;
      state.index = data;
      keep(data);
      state.error = "";
    } catch (error) {
      if (seq !== state.seq) return;
      state.error = error.message || String(error);
    } finally {
      state.busy--;
    }
    if (!state.open) return;
    render();
    return loadDetail();
  }

  async function loadFeed() {
    const seq = ++state.seq;
    state.busy++;
    try {
      const data = await fetchJson(listUrl(listQuery()));
      if (seq !== state.seq || !state.open) return;
      state.data = keepOpened(data);
      keep(state.data);
      state.error = "";
      // A filter can shrink the result under the page we were on.
      if (data.page > data.pages) { state.page = data.pages; return loadFeed(); }
    } catch (error) {
      if (seq !== state.seq) return;
      state.error = error.message || String(error);
    } finally {
      state.busy--;
    }
    if (state.open) render();
  }

  // Whether the conversation shown is behind its row in the list.
  function detailStale() {
    const id = target();
    if (!id) return !!state.detail;
    const d = state.detail;
    if (!d || d.thread.id !== id) return true;
    const row = ((state.index && state.index.threads) || []).find(t => t.id === id);
    if (!row) return false;     // filtered out of the list: nothing says it moved
    const t = d.thread;
    return row.last_seq !== t.last_seq || row.updated_at !== t.updated_at
      || row.status !== t.status || row.title !== t.title;
  }

  // One poll tick (claunch-8vofx). Skipped while a read or a post of the
  // page's own is out: that one redraws anyway, and the next tick sees it.
  async function poll() {
    if (!state.open || state.busy || state.sending.size) return;
    const seq = state.seq;
    const q = listQuery();
    const key = queryKey();
    if (state.stamp && state.stampKey === key) q.set("since", state.stamp);
    let data;
    try {
      data = await fetchJson(listUrl(q));
    } catch (error) {
      if (seq !== state.seq || !state.open) return;
      const text = error.message || String(error);
      if (text !== state.error) { state.error = text; render(); }
      return;
    }
    // A read of the page's own started meanwhile: its answer is the newer one.
    if (seq !== state.seq || !state.open || key !== queryKey()) return;
    const cleared = !!state.error;
    state.error = "";
    if (data.unchanged) {
      if (cleared) render();
      return;
    }
    const before = state.view === "feed" ? state.data : state.index;
    const same = !!before && JSON.stringify({ ...before, stamp: "" }) === JSON.stringify({ ...data, stamp: "" });
    keep(data);
    if (state.view === "feed") {
      state.data = keepOpened(data);
      if (state.data.page > state.data.pages) { state.page = state.data.pages; return loadFeed(); }
      if (!same || cleared) render();
      return;
    }
    state.index = data;
    if (!same || cleared) render();
    if (detailStale()) return loadDetail();
  }

  function startPoll() {
    if (state.timer || typeof setInterval !== "function") return;
    // app.js's visiblePoll skips a hidden tab and drops a tick that would
    // stack on a read still out; without it, the hidden check alone.
    const tick = typeof globalThis.visiblePoll === "function"
      ? globalThis.visiblePoll(poll, () => state.timer)
      : () => (typeof document !== "undefined" && document.hidden ? undefined : poll());
    state.timer = setInterval(tick, POLL_MS);
  }

  /* A conversation opened while the tab was hidden was never marked read:
     `markSuffix` drops `mark_read` there, so the store still holds it unread,
     and nothing else would correct that -- the poll re-reads the conversation
     only when its row moved, and an unmarked read moves nothing. So the first
     time the tab is shown again the open conversation is read once more, this
     time as the person reading it (claunch-8aw16.6.1).

     Bound once per page, not per open: the handler looks at the state, which
     is always the current one. */
  function readOnShown() {
    if (!state.open || typeof document === "undefined" || !document.addEventListener) return;
    // A read of the page's own is out; it marks, and its answer refreshes the
    // row. Nothing is lost by leaving this one to the next time.
    if (state.busy || state.sending.size) return;
    if (!target()) return;
    loadDetail();
  }

  let shownBound = false;
  function bindShownRead() {
    if (shownBound || typeof document === "undefined" || !document.addEventListener) return;
    shownBound = true;
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) return;
      readOnShown();
    });
  }

  /* A fresh read of the conversation is its LAST page, and older pages are
     read on demand (claunch-jfb6u). A re-read while places are already read
     -- the router opening the page again after a jump, a poll, a re-pick --
     must not throw those pages away: a message never disappears from a
     conversation, so what was read above the newest page is still true
     (claunch-8a47v: a jump to an old ask was undone by the router's re-open,
     which replaced the detail with the newest twenty messages). */
  function withOlderPages(prev, id, data) {
    if (!prev || !prev.thread || prev.thread.id !== id) return data;
    const held = prev.messages || [];
    const fresh = data.messages || [];
    if (!held.length || !fresh.length) return data;
    const oldest = Number(fresh[0].seq) || 0;
    const kept = held.filter((m) => Number(m.seq) < oldest);
    if (!kept.length) return data;
    return {...data, messages: kept.concat(fresh), has_older: prev.has_older === true};
  }

  /* The person reads a thread only while the page is on screen
     (claunch-8aw16.6). A tab in the background keeps polling so its list
     stays current when it comes back, but its reads are looks, not reads:
     without this the page would mark a thread read for a person who never
     saw it. The store only ever moves the position forward, so a stale tab
     cannot walk it back either. */
  const markSuffix = () => (globalThis.document && globalThis.document.hidden ? "" : "&mark_read=1");

  async function loadDetail() {
    const id = target();
    const seq = ++state.detailSeq;
    if (!id) { state.detail = null; state.detailError = ""; if (state.open) render(); return; }
    if (state.detail && state.detail.thread.id !== id) {
      restoreDetail();
      if (state.open) render();
    }
    try {
      // mark_read=1: the person is reading this conversation in the dashboard,
      // so the timeline closes what they have now seen (th-e526d4). The read
      // is the conversation's last page (claunch-jfb6u); older pages come
      // from loadOlderDetail. `before=0` is explicit: without it the route
      // reads forward from the start.
      const data = await fetchJson(
        `/api/threads/${encodeURIComponent(id)}?before=0&limit=${DETAIL_PAGE}${markSuffix()}`);
      if (seq !== state.detailSeq || !state.open) return;
      // Every place that reads `state.detail.thread` assumes a detail has
      // one. A read that answers with no thread (`{}` from a route that was
      // asked for an id it does not know) is an error, not a conversation:
      // storing it left a detail without a thread, and the next open threw
      // on `state.detail.thread.id` (claunch-6djkn.2 rework). Treated like
      // any other failed read, so the next successful one clears the message.
      if (!data || !data.thread) throw new Error("the thread read returned no thread");
      // Pin the position this visit opened at (claunch-8aw16.6). The first
      // answer that marked the thread carries `user_read_before`; later polls
      // return the moved cursor and must not overwrite the pin, or the unread
      // marks would show once and vanish. The pin is per open: `open()` drops
      // it, so opening the thread again (even the one already on screen)
      // takes the new position, and every answer before that one sets it.
      if (state.seenAt.tid !== id) {
        const opened = data.thread.user_read_before !== undefined
          ? data.thread.user_read_before : data.thread.user_read;
        state.seenAt = {tid: id, seq: Number(opened) || 0};
      }
      // The row this answer just cleared: draw it cleared now instead of
      // waiting for the next list poll (the stamp moves too, so other
      // browsers see it on theirs).
      applyReadToRow(id, data.thread);
      state.detail = withOlderPages(state.detail, id, data);
      // This read answered for `id`: the render below is the one a first entry
      // waits for before it lands at the end (claunch-8aw16.5).
      state.bottomFresh = id;
      keepDetail(state.detail);
      settleSent(id, state.detail.messages || []);
      state.detailError = "";
    } catch (error) {
      if (seq !== state.detailSeq) return;
      state.detail = null;
      state.detailError = error.message || String(error);
    }
    if (state.open) render();
  }

  // The page before the one shown (claunch-jfb6u): read first, drawn second,
  // so a second click while one is out costs nothing.
  async function loadOlderDetail() {
    const d = state.detail;
    if (!d || !d.has_older || !(d.messages || []).length || state.detailBusy) return;
    const id = d.thread.id;
    const seq = state.detailSeq;
    state.detailBusy = true;
    try {
      const more = await fetchJson(
        `/api/threads/${encodeURIComponent(id)}?before=${d.messages[0].seq}&limit=${DETAIL_PAGE}${markSuffix()}`);
      if (seq !== state.detailSeq || !state.open || !state.detail || state.detail.thread.id !== id) return;
      const seen = new Set((state.detail.messages || []).map((m) => m.seq));
      const older = (more.messages || []).filter((m) => !seen.has(m.seq));
      state.detail = {...state.detail, messages: older.concat(state.detail.messages || []),
                      has_older: more.has_older};
      keepDetail(state.detail);
      state.detailError = "";
    } catch (error) {
      state.detailError = error.message || String(error);
    } finally {
      state.detailBusy = false;
    }
    if (state.open) render();
  }

  // One image to the staging area (the pane's stage()); its id names it in the post.
  async function stage(file) {
    const resp = await globalThis.api("/api/threads/images", {
      method: "POST", headers: { "Content-Type": pane().imageKind(file) }, body: file,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.id) throw new Error(data.error || `이미지 업로드 실패 (HTTP ${resp.status})`);
    return data.id;
  }

  function dropAttached(tid) {
    for (const a of state.attached.get(tid) || []) {
      try { URL.revokeObjectURL(a.src); } catch { /* no object URLs here */ }
    }
    state.attached.delete(tid);
  }

  // Image files for thread `tid`'s composer; what is not an image is left
  // out. Nothing is added while a post is out: it sends what it took.
  function attach(tid, files) {
    if (state.sending.has(tid)) return;
    const list = Array.from(files || []);
    const pics = list.filter(f => pane().imageKind(f));
    state.notice = list.length > pics.length
      ? { tid, text: `이미지가 아닌 파일 ${list.length - pics.length}개는 첨부하지 않았습니다.` } : null;
    const have = state.attached.get(tid) || [];
    for (const file of pics) {
      let src = "";
      try { src = URL.createObjectURL(file); } catch { /* no object URLs here */ }
      have.push({ file, src });
    }
    if (have.length) state.attached.set(tid, have);
    render();
  }

  // Post what thread `t`'s composer holds. The bubble goes up before the
  // post is answered (claunch-3higx): the composer empties and the message is
  // drawn at once, so a daemon under load cannot leave what was sent nowhere
  // on screen while a slow round trip or upload runs. The pane draws its
  // pending bubble the same way. `retry` is a failed entry this post sends
  // again: it is reused, not replaced, so 재전송 never leaves two bubbles for
  // one message.
  async function send(t, retry = null) {
    const tid = t.id;
    const retrying = !!(retry && retry.failed);
    const text = retrying ? (retry.text || "") : (state.drafts.get(tid) || "").trim();
    const pics = state.attached.get(tid) || [];
    const target = state.replying.get(tid) || null;
    if (state.sending.has(tid) || (!text && !pics.length)) return;
    state.sending.add(tid);
    state.notice = null;
    const held = state.detail && state.detail.thread.id === tid ? state.detail.messages : null;
    const base = held && held.length ? held[held.length - 1].seq : 0;
    // The same object on a retry, a new one on a first send.
    const entry = retrying ? retry : { text, at: Date.now(), base };
    entry.text = text;
    entry.at = Date.now();
    entry.base = base;
    entry.imageCount = pics.length;
    delete entry.failed;
    delete entry.mid;
    delete entry.seq;
    state.sent.set(tid, entry);
    keepSent(tid, entry);     // a reload from here still shows the message
    state.drafts.delete(tid);
    render();
    try {
      const body = { text };
      const ids = [];
      for (const a of pics) ids.push(await stage(a.file));
      if (ids.length) body.images = ids;
      // The quoted message rides the same post the pane makes: `reply_to` is
      // the message's id, and who receives it is the daemon's call.
      if (target) body.reply_to = target.id;
      const resp = await globalThis.api(`/api/threads/${encodeURIComponent(tid)}/messages`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const res = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      // The answer names the message it wrote; that is the key the read that
      // follows settles this bubble by (settleSent).
      const wrote = res && res.message;
      if (wrote && wrote.id) entry.mid = wrote.id;
      if (wrote && wrote.seq !== undefined) entry.seq = Number(wrote.seq);
      if (entry.mid || entry.seq !== undefined) keepSent(tid, entry);
      dropAttached(tid);
      if (target) state.replying.delete(tid);   // the answer is in the thread now
      const said = pane().deliveryNotice ? pane().deliveryNotice(res, t.session) : "";
      state.notice = said ? { tid, text: said } : null;
    } catch (error) {
      // The bubble stays with the reason and the text goes back to the
      // composer for the retry; the entry lives in memory only. A reload must
      // not draw a send that is not on its way (the pane uncaches its draft
      // for the same reason). It is dropped when this thread posts again, by
      // 재전송 or a new send.
      entry.failed = (error && error.message) || String(error);
      forgetSent(tid);
      if (!(state.drafts.get(tid) || "").trim()) state.drafts.set(tid, text);
      state.notice = { tid, text: entry.failed };
    } finally {
      state.sending.delete(tid);
      state.refocus = tid;     // the box was disabled while the post was out
    }
    if (!state.open) return;
    render();
    return loadDetail();
  }

  // 재전송 on a failed bubble: the same entry goes out again (same text, the
  // attachments it kept), so the failure and the retry are one bubble.
  function resendSent(t, entry) {
    if (!entry || !entry.failed || state.sending.has(t.id)) return;
    if (!(state.drafts.get(t.id) || "").trim() && entry.text) state.drafts.set(t.id, entry.text);
    send(t, entry);
  }

  /* Answer or call off an ask from its card (claunch-6djkn.2). The page
     posts the same routes the session's pane posts, and reads the thread
     again afterwards: the answer lands on the entry, and this page has no
     poll of its own to notice it. The kept detail is dropped because it was
     read before the answer. */
  async function answerEntry(tid, seq, decision, text) {
    const key = `ask:${tid}:${seq}`;
    if (state.sending.has(key)) return;
    state.sending.add(key);
    state.notice = null;
    render();
    try {
      const body = decision === undefined ? { text } : { decision, ...(text ? { text } : {}) };
      const resp = await globalThis.api(
        `/api/threads/${encodeURIComponent(tid)}/asks/${seq}/answer`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const res = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      detailCache.delete(tid);
      if (state.detail && state.detail.thread.id === tid) state.detail = null;
    } catch (error) {
      state.notice = { tid, text: error.message || String(error) };
    } finally {
      state.sending.delete(key);
    }
    if (!state.open) return;
    render();
    return loadDetail();
  }

  async function stopNudgeEntry(tid, seq) {
    const key = `nudge:${tid}:${seq}`;
    if (state.sending.has(key)) return;
    state.sending.add(key);
    state.notice = null;
    render();
    try {
      const resp = await globalThis.api(
        `/api/threads/${encodeURIComponent(tid)}/asks/${seq}/nudge-stop`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const res = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      detailCache.delete(tid);
      if (state.detail && state.detail.thread.id === tid) state.detail = null;
    } catch (error) {
      state.notice = { tid, text: error.message || String(error) };
    } finally {
      state.sending.delete(key);
    }
    if (!state.open) return;
    render();
    return loadDetail();
  }

  async function withdrawEntry(tid, seq, text) {
    const key = `ask:${tid}:${seq}`;
    if (state.sending.has(key)) return;
    state.sending.add(key);
    state.notice = null;
    render();
    try {
      const resp = await globalThis.api(
        `/api/threads/${encodeURIComponent(tid)}/asks/${seq}/withdraw`,
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: "cancel", ...(text ? { text } : {}) }) });
      const res = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      detailCache.delete(tid);
      if (state.detail && state.detail.thread.id === tid) state.detail = null;
    } catch (error) {
      state.notice = { tid, text: error.message || String(error) };
    } finally {
      state.sending.delete(key);
    }
    if (!state.open) return;
    render();
    return loadDetail();
  }

  function refilter() {
    state.page = 1;
    load();
  }

  function modes() {
    const bar = node("div", "thh-modes");
    bar.setAttribute?.("role", "tablist");
    for (const [name, label] of VIEWS) {
      const tab = node("button", "thh-mode" + (state.view === name ? " active" : ""), label);
      tab.type = "button";
      tab.dataset.view = name;
      tab.setAttribute?.("role", "tab");
      tab.setAttribute?.("aria-selected", String(state.view === name));
      tab.addEventListener("click", () => go(name, name === "tree" ? state.selected : ""));
      bar.append(tab);
    }
    return bar;
  }

  function controls() {
    const bar = node("div", "stats-controls thh-controls");
    bar.append(node("h2", "", "Threads"), modes());
    const who = node("select", "thh-session");
    who.append(new Option("all sessions", ""));
    // Every session with threads, whatever the filters keep: picking one
    // must not take the others out of the list.
    const all = state.view === "feed"
      ? state.data && state.data.sessions
      : state.index && state.index.all_sessions;
    for (const s of all || []) {
      who.append(new Option(`${s.session} (${s.threads})`, s.session));
    }
    who.value = state.session;
    who.addEventListener("change", () => { state.session = who.value; refilter(); });
    const status = node("select", "thh-status");
    for (const [v, label] of [["", "open + closed"], ["open", "open"], ["closed", "closed"]]) {
      status.append(new Option(label, v));
    }
    status.value = state.status;
    status.addEventListener("change", () => { state.status = status.value; refilter(); });
    const reload = node("button", "wf-btn clear", "Refresh");
    reload.type = "button";
    reload.addEventListener("click", load);
    bar.append(who, status);
    if (state.view !== "feed") {
      // Reading only what is new (claunch-8aw16.6). The filter is a view over
      // the answer the page already has: each thread carries the store's
      // `user_unread`, so switching it costs a redraw, never a read.
      const only = node("button", "wf-btn clear thh-unreadonly" + (state.unreadOnly ? " active" : ""),
        state.unreadOnly ? "안 읽은 것만 ✓" : "안 읽은 것만");
      only.type = "button";
      only.setAttribute?.("aria-pressed", String(state.unreadOnly));
      only.title = "사용자가 아직 열지 않은 메시지가 있는 쓰레드만 보기";
      only.addEventListener("click", () => {
        state.unreadOnly = !state.unreadOnly;
        state.listShown = 0;
        render();
      });
      bar.append(only);
      const favs = node("button", "wf-btn clear thh-favonly" + (state.favoriteOnly ? " active" : ""),
        state.favoriteOnly ? "★ 즐겨찾기만 ✓" : "★ 즐겨찾기만");
      favs.type = "button";
      favs.setAttribute?.("aria-pressed", String(state.favoriteOnly));
      favs.title = "즐겨찾기한 쓰레드만 모든 세션에서 모아 보기(닫힌 쓰레드 포함)";
      favs.addEventListener("click", () => {
        state.favoriteOnly = !state.favoriteOnly;
        state.listShown = 0;
        render();
      });
      bar.append(favs);
    }
    bar.append(reload);
    return bar;
  }

  function pager(data) {
    const nav = node("div", "thh-pager");
    const prev = node("button", "wf-btn clear", "← newer");
    prev.type = "button";
    prev.disabled = data.page <= 1;
    prev.addEventListener("click", () => { state.page = Math.max(1, data.page - 1); loadFeed(); });
    const next = node("button", "wf-btn clear", "older →");
    next.type = "button";
    next.disabled = data.page >= data.pages;
    next.addEventListener("click", () => { state.page = data.page + 1; loadFeed(); });
    nav.append(prev, node("span", "wf-note", `page ${data.page} / ${data.pages} · ${data.total} threads`), next);
    return nav;
  }

  function sessionLink(session) {
    const sess = node("a", "thh-sess", session);
    sess.href = "#/s/" + encodeURIComponent(session);
    sess.title = "open this session";
    return sess;
  }

  // The guest marks of one thread (claunch-br084): nothing when it has fewer
  // than two guests, since a single guest is already unambiguous. The number
  // and colour come from the thread's guest order, the same way the session's
  // pane (threads-pane.js guestTags) draws them, so a guest reads the same on
  // both screens.
  const GUEST_MARKS = 6;
  function guestTags(t) {
    const names = ((t && t.guests) || []).map((g) => g && g.session).filter(Boolean);
    const tags = new Map();
    if (names.length < 2) return tags;
    names.forEach((name, i) => tags.set(name, {
      n: i + 1, name, cls: `th-guest-mark-${(i % GUEST_MARKS) + 1}`,
    }));
    return tags;
  }

  // A message sent whose read has not brought it back yet (claunch-gosgd):
  // drawn where it will land, so the conversation never looks as if nothing
  // was sent. It is up from the moment the post goes out (claunch-3higx), and
  // a post that failed stays here with its reason and 재전송.
  function sentMessage(sent, resend) {
    const failed = !!sent.failed;
    const msg = node("div", "thh-msg thh-user thh-draft" + (failed ? " thh-draft-failed" : ""));
    const meta = node("div", "thh-meta");
    meta.append(node("span", "thh-who", "user"), node("span", "thh-at", when(sent.at)));
    meta.append(node("span", "thh-sending", failed
      ? `전송 실패 — ${sent.failed}`
      : "전송 중… · 서버 응답 전 임시 보관"));
    msg.append(meta);
    const text = sent.text || (sent.imageCount ? `이미지 ${sent.imageCount}장` : "");
    msg.append(body(node("div", "thh-body"), text));
    if (failed) {
      const again = node("button", "term-btn thh-resend", "재전송");
      again.type = "button";
      again.title = "같은 글을 다시 보냅니다 — 실패한 버블을 그대로 씁니다";
      again.addEventListener("click", () => resend && resend(sent));
      msg.append(again);
    }
    return msg;
  }

  /* Who wrote a message, in this page's words (claunch-vkkmp.1): a guest
     writes under its own name (claunch-p9wes), a daemon notice says so rather
     than passing as the session's (claunch-p9wes.1). */
  function whoOf(m, thread) {
    return m.author === "user" ? "user"
      : m.author === "guest" ? `${m.guest || "guest"} (guest)`
        : m.author === "system" ? "daemon" : thread.session;
  }

  /* A one-line preview of a message, as the pane's quote chip shows it. */
  function excerptOf(m) {
    const line = (m && typeof m.body === "string" ? m.body : "").split("\n").map((s) => s.trim()).find(Boolean);
    return line ? (line.length > 90 ? line.slice(0, 89) + "…" : line) : "";
  }

  /* The message id, shown on each bubble (claunch-vkkmp.1): the same badge the
     session pane draws (`.th-msg-id`), so a message on this page can be named
     to a session -- `thread_reply(reply_to=…)` -- without opening the pane. */
  function messageId(m) {
    if (!m.id) return null;
    const id = node("span", "th-msg-id", m.id);
    id.title = "메시지 id — 답장할 때 이 id로 이 메시지를 가리킵니다";
    return id;
  }

  /* A reply names the message it answers (claunch-vkkmp.1). The read may carry
     the origin (`reply_to_message`, as the pane's read does); this page's
     history does not, so the origin is looked up in the thread's own messages
     and, failing that, named by id alone. */
  function quoteOf(m, thread) {
    const origin = m.reply_to_message
      || (thread.messages || []).find((x) => x.id === m.reply_to);
    const box = node("div", "th-quote");
    box.append(node("span", "th-quote-id", m.reply_to));
    const who = origin ? whoOf(origin, thread) : "";
    box.append(node("span", "th-quote-who", who + (who ? " · " : "")));
    box.append(node("span", "th-quote-text",
                    origin ? excerptOf(origin) : "(원문이 이 페이지의 최근 메시지에 없음)"));
    if (origin && origin.seq) {
      const go = node("button", "th-quote-go", "원문");
      go.type = "button";
      go.title = "이 메시지로 이동";
      go.addEventListener("click", () => {
        const el = document.querySelector(`.thh-msg[data-mid="${m.reply_to}"]`);
        if (el && el.scrollIntoView) el.scrollIntoView({ block: "center" });
      });
      box.append(go);
    }
    return box;
  }

  /* Answer one message (claunch-vkkmp.1.1): the pane's own button and chip
     (`.th-reply-actions`, `.th-reply-*`), so the two screens reply the same
     way and in the same words. What it sets is only which message the next
     post names -- the routing that follows a reply (its mentions, or else the
     quoted message's author) is the daemon's (`daemon/threads_api.py`), and
     this page does not decide it again. */
  function replyButton(m, thread) {
    const b = node("button", "th-act th-act-reply", "답장");
    b.type = "button";
    b.title = "이 메시지에 답장합니다 — 보내는 메시지가 이 메시지를 인용하고, 멘션이 없으면 이 메시지 작성자에게 전달됩니다.";
    b.addEventListener("click", () => {
      state.replying.set(m.thread, { id: m.id, who: whoOf(m, thread), excerpt: excerptOf(m) });
      state.refocus = m.thread;   // the chip sits on the composer: put the caret there
      render();
    });
    return b;
  }

  /* Start a new thread from this message (claunch-vkkmp.1.1.1). This page has
     no new-thread form of its own -- the pane beside a terminal does, and two
     copies of the create() path would drift -- so the button hands the quote
     to the pane and moves the address to the thread's session, where the form
     is already open about the message. Nothing is posted here: the thread is
     written when the user presses 시작 there. */
  function quoteButton(m, thread) {
    const b = node("button", "th-act th-act-quote", "인용해서 새 쓰레드로 시작");
    b.type = "button";
    b.title = "이 메시지를 인용해 새 쓰레드를 시작합니다 — 세션 화면의 새 쓰레드 폼이 이 메시지를 인용한 채 열리고, 실제 생성은 「시작」을 누를 때 일어납니다.";
    b.addEventListener("click", () => {
      const session = thread.session || "";
      const compose = pane().composeQuote;
      const asked = typeof compose === "function"
        && compose({session, thread: m.thread, id: m.id, who: whoOf(m, thread), excerpt: excerptOf(m)});
      if (!asked) {
        // No pane module on this page (a harness, or a daemon that did not
        // serve it): say where the form is instead of moving nowhere.
        state.notice = {tid: thread.id, text: "이 화면에서는 새 쓰레드 폼을 열 수 없습니다 — 세션 화면(#/s/"
          + session + ")의 쓰레드 패널에서 여세요."};
        render();
        return;
      }
      if (globalThis.location) globalThis.location.hash = "#/s/" + encodeURIComponent(session);
      else render();
    });
    return b;
  }

  /* The way from a message to where the thread lives: the session page's
     threads pane, opened on that thread and on that message
     (claunch-8aw16.8). The address is the one `app.js`'s router already
     reads (`#/s/<session>?pane=threads&item=<thread>`), extended with
     `mid` so the pane lands on the message itself; the target is the
     session the thread belongs to, not this page again. 8aw16.7's
     `#/threads/tree/<th>/<m>` is the other direction (panel → this page). */
  function paneLink(m, thread) {
    const a = node("a", "thh-pane-link", "세션 패널");
    const query = "?pane=threads&item=" + encodeURIComponent(thread.id)
      + (m.id ? "&mid=" + encodeURIComponent(m.id) : "");
    a.href = "#/s/" + encodeURIComponent(thread.session || "") + query;
    a.title = m.id
      ? "그 세션 페이지의 쓰레드 패널에서 이 메시지로 엽니다"
      : "그 세션 페이지의 쓰레드 패널에서 이 쓰레드를 엽니다";
    return a;
  }

  /* The message thread `t` was started from, as the daemon wrote it onto the
     thread (claunch-vkkmp.1.1.1). It sits above the conversation, not on a
     message, so a thread opened with no first message still shows it. */
  function fromBox(t) {
    const q = t && t.quote;
    if (!q || !q.id) return null;
    const box = node("div", "th-quote th-quote-from");
    box.append(node("span", "th-quote-label", "이 메시지에서 시작됨"));
    box.append(node("span", "th-quote-id", q.id));
    if (q.who) box.append(node("span", "th-quote-who", `${q.who} · `));
    box.append(node("span", "th-quote-text", q.text || "(내용 미리보기 없음)"));
    if (q.thread) {
      const jump = node("button", "th-quote-go", "원문 쓰레드");
      jump.type = "button";
      jump.title = "이 메시지가 있는 쓰레드로 이동";
      jump.addEventListener("click", () => go("tree", q.thread));
      box.append(jump);
    }
    return box;
  }

  /* The answer chip over the composer, as the pane draws it. */
  function replyChip(tid) {
    const target = state.replying.get(tid);
    if (!target) return null;
    const chip = node("div", "th-reply-chip");
    chip.append(node("span", "th-reply-to", `${target.who || target.id}에게 답장`),
                node("span", "th-reply-id", target.id));
    if (target.excerpt) chip.append(node("span", "th-reply-excerpt", target.excerpt));
    const drop = node("button", "th-reply-cancel", "×");
    drop.type = "button";
    drop.title = "답장 취소";
    drop.addEventListener("click", () => { state.replying.delete(tid); render(); });
    chip.append(drop);
    return chip;
  }

  /* Where this conversation's unread marks begin (claunch-8aw16.6): the
     position the visit opened at, not the cursor the last answer carries.
     A poll would otherwise move it on every three-second read and the marks
     the person just earned would go out as fast as they came on. */
  function readFloor(thread) {
    if (thread && state.seenAt.tid === thread.id && state.seenAt.seq !== null) return state.seenAt.seq;
    // An older daemon answers no position at all: then nothing is known to be
    // unread, which is null rather than 0 (0 would mark every agent message).
    return thread && thread.user_read !== undefined ? (Number(thread.user_read) || 0) : null;
  }

  /* A detail answer redraws that thread's row from what it carries
     (claunch-8aw16.6): a read that moved the person's position clears the
     mark now, and the stamp moves as well, so other browsers get the same row
     on their next poll -- the reader should not wait three seconds to see it
     go.

     The count comes from the answer, never from this side's guess. A detail
     read the page does not mark -- a hidden tab sends no `mark_read`, the
     person's read position stays where it was -- answers `user_unread` above
     zero, and writing 0 there made the row say "read" while the conversation
     under it still drew the unread marks and the store still held them.
     Only an older daemon (no `user_unread` on the answer) is judged by
     `user_read_before`, which is present exactly when this read moved the
     cursor. */
  function applyReadToRow(tid, thread) {
    if (!thread || thread.user_read === undefined) return;
    const rows = (state.index && state.index.threads) || [];
    const row = rows.find((t) => t.id === tid);
    if (!row) return;
    row.user_read = thread.user_read;
    row.user_read_at = thread.user_read_at;
    if (thread.user_unread !== undefined) row.user_unread = Number(thread.user_unread) || 0;
    else if (thread.user_read_before !== undefined) row.user_unread = 0;
  }

  function message(m, thread, tags, replyable = false) {
    const msg = node("div", `thh-msg thh-${m.author}`);
    msg.dataset.seq = m.seq;
    if (m.id) msg.dataset.mid = m.id;
    // A message the person has not read (claunch-8aw16.6): past the thread's
    // stored read position, and not the person's own -- the person's messages
    // are never unread to itself. The read that opening the thread makes moves
    // the position, so the mark goes on the next redraw.
    const seen = readFloor(thread);
    if (seen !== null && m.author !== "user" && m.seq > seen) {
      msg.classList.add("thh-unreadmsg");
      msg.dataset.unread = "1";
    }
    const meta = node("div", "thh-meta");
    const who = whoOf(m, thread);
    const tag = m.author === "guest" && tags ? tags.get(m.guest) : null;
    if (tag) {
      const mark = node("span", `th-guest-mark ${tag.cls}`, String(tag.n));
      mark.title = `guest ${tag.n} · ${tag.name}`;
      meta.append(mark);
    }
    meta.append(node("span", "thh-who", who),
      node("span", "thh-at", when(m.at)));
    const mid = messageId(m);
    if (mid) meta.append(mid);
    if (thread && thread.session) meta.append(paneLink(m, thread));
    msg.append(meta);
    if (m.reply_to) msg.append(quoteOf(m, thread));
    // A work report (claunch-z9bx5): the pane's card, from the same module.
    // The body repeats the rows as text for readers without the card, so the
    // card stands in its place and only the author's lead is drawn above it.
    // A shell request (claunch-ontps) is drawn the same way: the pane's card
    // with its accept / reject buttons, the body's text form left out.
    const work = typeof pane().workOf === "function" ? pane().workOf(m) : null;
    const shell = !work && typeof pane().shellOf === "function" ? pane().shellOf(m) : null;
    const lead = work || shell;
    const shown = lead ? (lead.lead || "") : m.body;
    if (shown) msg.append(body(node("div", "thh-body"), shown, thread && thread.id));
    if (lead) {
      const card = work ? pane().workCard(work) : pane().shellCard(shell);
      if (typeof card.addEventListener === "function") {
        card.addEventListener("click", (e) => { if (typeof e.stopPropagation === "function") e.stopPropagation(); });
      }
      msg.append(card);
    }
    // An embedded message (claunch-8aw16.10): the same card the pane draws,
    // from the same module -- one renderer for both screens. Here the card's
    // anchor is the whole click: its address opens the thread (and the message)
    // in this page, so the pane's follow-the-reference branch stays out of it.
    if (m.embed_cards && m.embed_cards.length && typeof pane().embedCards === "function") {
      const cards = pane().embedCards(m.embed_cards, (thread && thread.id) || m.thread, m.id);
      if (typeof cards.addEventListener === "function") {
        cards.addEventListener("click", (e) => { if (typeof e.stopPropagation === "function") e.stopPropagation(); });
      }
      msg.append(cards);
    }
    // An agent's ask (thread_ask, claunch-etw0s): the card shows the answer
    // state, and while the ask waits it carries the same answer controls the
    // pane's bubble has (claunch-6djkn.2 -- the reader answers where the card
    // is read).
    if (m.kind === "ask") {
      const data = m.data || {};
      const gate = data.gate || null;
      const answer = data.answer || {};
      const said = data.type === "approve" ? (answer.decision === "approve" ? "승인" : "거절")
        : data.type === "choice" ? answer.decision : null;
      if (gate) {
        // A parent's card names the child whose run waits, the same chip the
        // threads pane draws (claunch-sfyz8).
        const chip = node("span", "thh-ask-gate", gate.child ? `게이트 · ${gate.child}` : "게이트");
        if (gate.scope) chip.title = `cflow2 런 ${gate.scope}`;
        meta.append(chip);
      }
      // A gate card folds to its question's first lines, as it does in the
      // session's threads pane (claunch-jljmw): settled cards arrive folded,
      // a waiting one opens whole, and the reader's own press is kept in the
      // same localStorage entry the pane writes, so one fold state covers
      // both surfaces. The fold is the card's own control; answering has its
      // own controls below (claunch-6djkn.2).
      if (gate && typeof pane().gateFoldedOnArrival === "function") {
        const foldKey = m.id || `${thread.id}:${m.seq}`;
        const settled = pane().gateSettled(gate, answer, data.withdrawal || null);
        const toggle = node("button", "term-btn thh-ask-foldtoggle", "");
        toggle.type = "button";
        toggle.addEventListener("click", (ev) => {
          if (ev && ev.stopPropagation) ev.stopPropagation();
          const next = !msg.classList.contains("folded");
          pane().gateFoldSet(msg, toggle, next);
          pane().gateFoldRemember(foldKey, next);
        });
        pane().gateFoldSet(msg, toggle, pane().gateFoldedOnArrival(foldKey, settled));
        meta.append(toggle);
      }
      // A gate the run no longer waits on says so instead of "답변 대기"
      // (claunch-1kd6q): the daemon annotates state on every read.
      // An ask the user called off (claunch-c6wtt) is settled too: it says
      // which way the user withdrew it instead of waiting forever.
      const withdrawn = data.withdrawal || null;
      const closed = !answer.at && gate && gate.state && gate.state !== "open";
      meta.append(node("span", answer.at ? "thh-ask-answered" : withdrawn ? "thh-ask-withdrawn" : "thh-ask-waiting",
                       answer.at ? ["사용자 답변", said].filter(Boolean).join(" · ")
                         : withdrawn ? withdrawnLabelOf(withdrawn)
                         : closed ? "게이트 처리됨" : "답변 대기"));
      if (answer.at && answer.text) msg.append(body(node("div", "thh-body thh-answer"), answer.text, thread && thread.id));
      if (withdrawn && withdrawn.text) {
        msg.append(body(node("div", "thh-body thh-answer"), withdrawn.text, thread && thread.id));
      }
      // The answer controls, on the card itself (claunch-6djkn.2): this page
      // used to be read-only here, and the user asked for the buttons where
      // the card is read. The gate's options are on `gate` because
      // `thread_gates.resolve` writes them into the gate dict the store keeps
      // as `data.gate`; a read only adds `state` (`thread_gates.annotate`).
      const closedByGate = !!(gate && gate.state && gate.state !== "open");
      if (!answer.at && !withdrawn && !closedByGate && typeof pane().askControls === "function") {
        const key = `ask:${thread.id}:${m.seq}`;
        // A press here is out while either of its routes is (claunch-5pyem.1
        // rework): answering or calling off (`ask:`) and stopping the
        // reminder (`nudge:`). Both get the pressed button's mark.
        const nudgeKey = `nudge:${thread.id}:${m.seq}`;
        msg.append(pane().askControls({
          type: data.type || "text",
          gate,
          choices: data.choices,
          busy: state.sending.has(key) || state.sending.has(nudgeKey),
          // the pressed button is the pane's, keyed by the ask (claunch-5pyem.1)
          pressKey: `${thread.id}:${m.seq}`,
          onAnswer: (decision, text) => answerEntry(thread.id, m.seq, decision, text),
          onWithdraw: gate ? undefined : (text) => withdrawEntry(thread.id, m.seq, text),
          // The repeated nudge of an unanswered ask stops here as well
          // (claunch-8aw16.2): the card on this page carries the same
          // controls as the pane's, so the stop must not be the one button
          // that is missing where the person is reading.
          nudge: data.nudge || null,
          onStop: () => stopNudgeEntry(thread.id, m.seq),
        }));
      }
    }
    const pics = images(m);
    if (pics) msg.append(pics);
    // The reply action goes wherever a composer is on the page -- the opened
    // thread's detail and the feed card alike (claunch-8aw16.8)
    if (replyable && m.id) {
      const acts = node("div", "th-reply-actions");
      acts.append(replyButton(m, thread), quoteButton(m, thread));
      msg.append(acts);
    }
    return msg;
  }

  // The images the user attached to a message (claunch-shl2r), each a link
  // to the full picture. Served by the daemon with the page's own login.
  function images(m) {
    if (!(m.images || []).length) return null;
    const box = node("div", "th-images");
    for (const img of m.images) {
      const path = `api/threads/${encodeURIComponent(m.thread)}/images/${encodeURIComponent(img.name)}`;
      const link = node("a", "th-image");
      link.href = typeof globalThis.url === "function" ? globalThis.url(path) : path;
      link.target = "_blank";
      link.rel = "noopener";
      const pic = node("img");
      pic.src = link.href;
      pic.alt = "첨부 이미지";
      pic.loading = "lazy";
      link.append(pic);
      box.append(link);
    }
    return box;
  }

  // The thread's own id (th-…), shown on every thread card and list row so
  // the user can name the thread to a session, or find it in the store,
  // without opening it first.
  function threadId(t) {
    const span = node("span", "thh-id", t.id);
    span.title = "thread id";
    return span;
  }

  function card(t) {
    const box = node("section", "window-section thh-thread");
    box.dataset.thread = t.id;
    const head = node("div", "thh-head");
    head.append(sessionLink(t.session), threadId(t), node("strong", "thh-title", t.title),
      node("span", `thh-state thh-${t.status}`, t.status),
      node("span", "wf-note thh-when", when(t.updated_at)));
    box.append(head);
    // A card draws what the page carried and offers the rest (claunch-8aw16.4):
    // the history answer holds each thread's newest messages only, so an old
    // conversation is read one thread at a time, when the reader asks for it.
    // Nothing is asked for until then, which is what keeps a page of 20
    // threads from drawing 4,000 bubbles (and a 1.2 MB answer) every 3 s.
    if (t.more > 0) {
      const more = node("button", "wf-btn clear thh-more",
        `이전 메시지 ${t.more}개 더 보기`);
      more.type = "button";
      more.dataset.thread = t.id;
      more.addEventListener("click", () => openOlder(t.id, more));
      box.append(more);
    } else if (t.omitted > 0) {
      // Older than a single thread read returns: the pane's whole
      // conversation is where those are read.
      box.append(node("p", "wf-note",
        `${t.omitted} older message(s) not shown — the session's threads pane has the whole thread.`));
    }
    if (!t.messages.length) box.append(node("p", "wf-note", "no messages yet"));
    const tags = guestTags(t);
    // The feed answers too (claunch-8aw16.8): the card's messages carry the
    // same reply action the tree side's do, and the card ends in the same
    // composer, so a reply is written where the message is read. That
    // replaces the 「answer it elsewhere」 rule this page carried
    // (claunch-zny1o) -- the user asked for the reply here, in both modes.
    for (const m of t.messages) box.append(message(m, t, tags, true));
    box.append(composer(t));
    return box;
  }

  // One thread row of the list panel. In both reading modes a row picks that
  // thread for the mode it stands in (claunch-8aw16.3): tree's pick and
  // newest's are separate, so the newest tab never takes the tree's away.
  /* The person's favorite mark of a row (claunch-8aw16.12): the index
     answer's `favorite`, or the state a press of this page has posted and
     the next answer has not brought back yet. */
  function isFavorite(t) {
    return state.favoriting.has(t.id) ? state.favoriting.get(t.id) : !!t.favorite;
  }

  async function setFavorite(t, on) {
    if (state.favoriting.has(t.id)) return;
    state.favoriting.set(t.id, on);
    state.notice = null;
    render();
    try {
      const resp = await globalThis.api(
        `/api/threads/${encodeURIComponent(t.id)}/${on ? "favorite" : "unfavorite"}`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const res = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      t.favorite = !!(res.thread && res.thread.favorite);
    } catch (error) {
      state.notice = { tid: t.id, text: error.message || String(error) };
    } finally {
      state.favoriting.delete(t.id);
    }
    if (!state.open) return;
    render();
    return load();
  }

  /* The row's ☆/★. A span with the button role -- the row is a button
     itself, and a button inside a button is invalid markup (the ask chip
     beside it does the same). */
  function favoriteStar(t) {
    const on = isFavorite(t);
    const star = node("span", "thh-fav" + (on ? " on" : ""), on ? "★" : "☆");
    star.setAttribute?.("role", "button");
    star.setAttribute?.("tabindex", "0");
    star.setAttribute?.("aria-pressed", String(on));
    star.title = on ? "즐겨찾기에서 빼기" : "즐겨찾기에 넣기";
    star.dataset.thread = t.id;
    const press = (ev) => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      if (ev && ev.preventDefault) ev.preventDefault();
      setFavorite(t, !on);
    };
    star.addEventListener("click", press);
    star.addEventListener("keydown", (ev) => {
      if (ev && (ev.key === "Enter" || ev.key === " ")) press(ev);
    });
    return star;
  }

  function threadRow(t, { withSession = false, newest = false } = {}) {
    // What the person has not read (claunch-8aw16.6): the store's count over
    // its stored read position, drawn as the row's mark. Two browsers read
    // the same number because it comes from the server, not from this tab.
    const unseen = Number(t.user_unread) || 0;
    const row = node("button", "thh-row thh-trow" + (t.id === target() ? " active" : "")
      + (unseen ? " thh-unread" : ""));
    row.type = "button";
    row.dataset.thread = t.id;
    if (unseen) row.dataset.unread = String(unseen);
    const line = node("div", "thh-rowline");
    line.append(favoriteStar(t));
    if (newest) line.append(node("span", "thh-badge", "newest"));
    if (withSession) line.append(node("span", "thh-sess", t.session));
    line.append(node("span", "thh-title", t.title), node("span", `thh-state thh-${t.status}`, t.status));
    // A closed thread with messages since the close (claunch-8aw16.16) says
    // how many; that is why it is in this list at all -- the quiet ones are
    // folded under it.
    const since = Number(t.new_posts) || 0;
    if (t.status === "closed" && since > 0) {
      const n = node("span", "thh-newposts", `새 글 ${since}`);
      n.title = `닫힌 뒤 ${since}개의 글이 더 들어왔습니다 — 닫힘은 유지됩니다`;
      line.append(n);
    }
    if (unseen) {
      const mark = node("span", "thh-unreadn", `${unseen} 안 읽음`);
      mark.title = "사용자가 아직 열지 않은 메시지";
      line.append(mark);
    }
    row.append(line);
    const sub = node("div", "thh-rowsub wf-note");
    sub.append(threadId(t),
      node("span", "thh-excerpt", t.excerpt || "no messages yet"),
      node("span", "thh-when", when(t.updated_at)));
    row.append(sub);
    // The row opens the thread where the reader already is (claunch-8aw16.3):
    // these rows stand in tree and newest only, so the click keeps the mode,
    // and it names the thread in the address -- a reload, Back and a shared
    // link land on the same pick.
    row.addEventListener("click", () => go(state.view, t.id));
    // An unanswered ask is not always on the conversation's first page
    // (claunch-8a47v): the row says one waits, and its press jumps to the
    // card. A span, not a button -- this row is a button itself and a button
    // inside a button is invalid markup.
    const chip = openAskChip(t);
    if (chip) sub.append(chip);
    return row;
  }

  /* The 「답변 대기 N」 mark for a thread with unanswered asks (claunch-8a47v).
     The session pane's ask tab counts the same cards; this page has no ask
     tab, so the count rides the thread's row and its conversation header and
     the press jumps to the oldest waiting card. */
  function openAskChip(t) {
    const count = Number(t && t.open_asks) || 0;
    if (!count) return null;
    const chip = node("span", "thh-ask-open");
    chip.setAttribute("role", "button");
    chip.setAttribute("tabindex", "0");
    chip.title = "답변을 기다리는 ask 카드로 이동";
    chip.append(node("span", "thh-ask-open-n", `답변 대기 ${count}`));
    const press = (ev) => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      if (ev && ev.preventDefault) ev.preventDefault();
      jumpToAsk(t);
    };
    chip.addEventListener("click", press);
    chip.addEventListener("keydown", (ev) => {
      if (ev && (ev.key === "Enter" || ev.key === " ")) press(ev);
    });
    return chip;
  }

  /* Show the thread's oldest unanswered ask and scroll to its card
     (claunch-8a47v). The conversation is read from its end, so an ask older
     than the first page is not drawn yet: the pages above are read until it
     is, then the row is scrolled into view and marked for a moment. The
     bound matches the session pane's jump (threads-pane.js jumpToAsk). */
  async function jumpToAsk(t) {
    if (!t || !t.id) return;
    const seq = Number(t.open_ask_seq) || 0;
    const mid = t.open_ask_id || "";
    // Select the thread here rather than through go(): the hash change the
    // router acts on arrives a tick later, and the reads below need the
    // thread to be the page's target now. The hash still moves, so the URL
    // names the thread that is open -- and the pin below survives that
    // re-open (withOlderPages keeps the pages read here).
    const hash = route("tree", t.id);
    if (globalThis.location && globalThis.location.hash !== hash) globalThis.location.hash = hash;
    open("tree", t.id);
    if (!state.detail || !state.detail.thread || state.detail.thread.id !== t.id) {
      await loadDetail();
    }
    for (let i = 0; i < 20; i++) {
      const d = state.detail;
      if (!d || !d.thread || d.thread.id !== t.id) return;
      if (seq && (d.messages || []).some((m) => Number(m.seq) === seq)) break;
      if (!d.has_older || !(d.messages || []).length) break;
      await loadOlderDetail();
    }
    if (!state.open) return;
    pinAsk(t.id, seq, mid);
    render();
  }

  /* The ask a jump is showing (claunch-8a47v). Every render that draws that
     card scrolls to it again for a few seconds: the router re-opens the page
     on the hash change the jump itself caused, and its redraw would otherwise
     leave the reader at the top of a conversation they just navigated. The
     deadline stops the pin from fighting a reader who scrolls away. */
  function pinAsk(tid, seq, mid) {
    state.pin = tid ? {tid, seq: Number(seq) || 0, mid: mid || "", until: Date.now() + 5000} : null;
  }

  function settlePin() {
    const pin = state.pin;
    if (!pin) return;
    const box = (typeof document !== "undefined" && document.querySelector)
      ? document.querySelector(".thh-detail .thh-msgs") : null;
    // The mark ends with the pin (claunch-8a47v.1): without this the outline
    // stayed on the card until the page drew a different conversation.
    if (Date.now() > pin.until) {
      state.pin = null;
      if (box && box.querySelectorAll) {
        for (const r of box.querySelectorAll(".th-jump-hit")) r.classList.remove("th-jump-hit");
      }
      return;
    }
    if (!box || !box.querySelectorAll) return;
    const hit = [...box.querySelectorAll(".thh-msg")].find((r) =>
      (pin.mid && r.dataset && r.dataset.mid === pin.mid)
      || (pin.seq && r.dataset && Number(r.dataset.seq) === pin.seq));
    if (!hit) return;   // not drawn yet: a later render tries again
    if (typeof hit.scrollIntoView === "function") hit.scrollIntoView({ block: "center" });
    for (const r of box.querySelectorAll(".th-jump-hit")) {
      if (r !== hit) r.classList.remove("th-jump-hit");
    }
    hit.classList.add("th-jump-hit");
  }

  /* Put a conversation opened without a message address at its end
     (claunch-8aw16.5). The scroller is #threads-view: the conversation grows
     downward inside it, so its bottom is the newest message.

     It waits for the conversation itself -- the read answers asynchronously,
     and a render that drew "Loading…" must not decide the position (the
     harness measures the asynchronous case). An address that names a message
     never gets here: open() marks only an entry without one, because that
     message is what was asked for and settlePin() is what scrolls to it
     (claunch-6t2m1.1.1). */
  function settleBottom() {
    if (!state.bottomNext) return;
    const d = state.detail;
    const id = target();
    if (!id || !d || !d.thread || d.thread.id !== id) return;   // nothing drawn yet
    const view = document.getElementById("threads-view");
    if (view) view.scrollTop = view.scrollHeight;
    // The mark is spent only by the render the read answered: loadDetail() sets
    // bottomFresh to the thread it read, and this checks that it is the thread
    // drawn here. A conversation drawn from the kept copy, or redrawn by the
    // poll while the read is still out, is at the height it had when it was
    // last read -- spending the mark there leaves the newest message under the
    // fold (claunch-8aw16.5, review s7443-c). bottomFresh goes with the mark so
    // a later poll redraw keeps the reader's place (claunch-br084.1).
    if (state.bottomFresh === id) { state.bottomNext = false; state.bottomFresh = false; }
  }

  /* Whether the pages read so far hold message `mid`. */
  function hasMessage(d, mid) {
    return !!(d && (d.messages || []).some((m) => m && m.id && String(m.id).toLowerCase() === mid));
  }

  /* Show the message the address names (claunch-6t2m1.1.1). The conversation
     is read from its end, so the named message is often above the first page:
     read up while it is not there, then scroll to it and mark it for a moment
     with the same pin an ask jump uses. The bound matches jumpToAsk's (20
     pages). A message the thread's read range cannot reach says so instead of
     leaving the reader at the top with no explanation. */
  async function applyJump() {
    const j = state.jump;
    if (!j || !j.mid) return;
    const d = state.detail;
    if (!d || !d.thread || d.thread.id !== j.id) return;   // nothing drawn to jump in
    for (let i = 0; i < 20 && !hasMessage(state.detail, j.mid); i++) {
      if (!state.detail.has_older) break;
      await loadOlderDetail();
      if (!state.open || state.jump !== j) return;   // the address moved meanwhile
    }
    if (!state.open || state.jump !== j) return;
    if (!hasMessage(state.detail, j.mid)) {
      state.jumpMiss = j.mid;
      render();
      return;
    }
    state.jumpMiss = "";
    pinAsk(j.id, 0, j.mid);
    render();
  }

  /* The list panel grows a page at a time as it is scrolled (claunch-jfb6u):
     a store with a thousand threads would otherwise build every row on every
     poll. The order is the store's, unchanged; the thread on screen is
     always drawn so its row and highlight are there. */
  const LIST_PAGE = 20;
  function listPage(threads) {
    const want = Math.max(state.listShown || LIST_PAGE, LIST_PAGE);
    let cut = Math.min(want, threads.length);
    const id = target();
    const at = threads.findIndex((t) => t.id === id);
    if (at >= cut) cut = at + 1;
    return {shown: threads.slice(0, cut), more: cut < threads.length};
  }

  // The list scrolls to its end: draw the next page. `render()` keeps the
  // list's scroll (state.listScroll), so the reader stays where they were.
  function wireListScroll(view) {
    const box = view.querySelector?.(".thh-list");
    if (!box || box._pageWired) return;
    box._pageWired = true;
    box.addEventListener?.("scroll", () => {
      const top = Number(box.scrollTop) || 0;
      const height = Number(box.scrollHeight) || 0;
      const shown = Number(box.clientHeight) || 0;
      if (!height || height <= shown || top + shown < height - 24) return;
      const all = (state.index && state.index.threads) || [];
      if (!listPage(all).more) return;
      state.listShown = (state.listShown || LIST_PAGE) + LIST_PAGE;
      state.listScroll = top;
      render();
    });
  }

  /* Closed threads with nothing said since the close wait under the list,
     counted, behind one toggle (claunch-8aw16.16); a closed thread that took
     messages stays where it is, with its 「새 글 N」 mark. One function for
     both modes, and the same rule as the session pane's list, so the two
     screens cannot drift. A remote thread whose host never sent its seqs has
     new_posts null (claunch-b4myo): unknown is not zero, so it stays in the
     list -- folding it would hide posts nobody counted. */
  function closedQuiet(t) {
    if (!t || t.status !== "closed") return false;
    const np = t.new_posts;
    if (np === null || np === undefined || np === "") return false;
    const n = Number(np);
    return Number.isFinite(n) && n <= 0;
  }

  function splitClosed(threads) {
    const live = [], quiet = [];
    for (const t of threads || []) {
      if (closedQuiet(t)) quiet.push(t);
      else live.push(t);
    }
    return {live, quiet};
  }

  function closedFold(quiet, withSession) {
    const open = !!state.closedOpen;
    const box = node("div", "thh-closed-sec");
    const toggle = node("button", "thh-row thh-closed-toggle",
      open ? `닫힌 쓰레드 ${quiet.length}개 접기` : `닫힌 쓰레드 ${quiet.length}개 펼치기 ▾`);
    toggle.type = "button";
    toggle.setAttribute?.("aria-expanded", String(open));
    toggle.title = "닫힌 쓰레드입니다 — 닫힌 뒤 새 글이 있는 쓰레드는 접히지 않고 목록에 남습니다";
    toggle.addEventListener("click", () => {
      state.closedOpen = !state.closedOpen;
      render();
    });
    box.append(toggle);
    if (open) {
      const kids = node("div", "thh-closed-kids");
      for (const t of quiet) kids.append(threadRow(t, {withSession}));
      box.append(kids);
    }
    return box;
  }

  function treeList(index) {
    const list = node("nav", "thh-list thh-tree");
    const split = splitClosed(index.threads);
    const quiet = split.quiet;
    const bySession = new Map(index.sessions.map(s => [s.session, []]));
    const page = listPage(split.live);
    for (const t of page.shown) bySession.get(t.session)?.push(t);
    for (const s of index.sessions) {
      const drawn = bySession.get(s.session) || [];
      if (!drawn.length) continue;   // a group whose threads are all below the page
      const group = node("div", "thh-group");
      group.dataset.session = s.session;
      const shut = state.collapsed.has(s.session);
      const head = node("button", "thh-row thh-srow" + (shut ? " collapsed" : ""));
      head.type = "button";
      head.setAttribute?.("aria-expanded", String(!shut));
      // Under the unread-only filter the head counts what the reader is
      // looking at (the threads of this session that hold unread messages),
      // not every thread the session has (claunch-8aw16.6).
      const mine = (index.threads || []).filter((t) => t.session === s.session).length;
      const count = state.unreadOnly
        ? `${mine} 안 읽음`
        : state.favoriteOnly
          ? `즐겨찾기 ${mine}`
          : `${s.threads} thread(s) · ${s.open} open`;
      head.append(node("span", "thh-caret", shut ? "▸" : "▾"), node("span", "thh-sess", s.session),
        node("span", "wf-note thh-count", count));
      head.addEventListener("click", () => {
        if (state.collapsed.has(s.session)) state.collapsed.delete(s.session);
        else state.collapsed.add(s.session);
        render();
      });
      group.append(head);
      if (!shut) {
        const kids = node("div", "thh-kids");
        for (const t of drawn) kids.append(threadRow(t));
        group.append(kids);
      }
      list.append(group);
    }
    // Outside the session groups, so each folded row names its session --
    // the group head above it does not cover these.
    if (quiet.length) list.append(closedFold(quiet, true));
    return list;
  }

  function flatList(index) {
    const list = node("nav", "thh-list thh-flat");
    const split = splitClosed(index.threads);
    const page = listPage(split.live);
    page.shown.forEach((t, i) => list.append(threadRow(t, { withSession: true, newest: i === 0 })));
    if (page.more) {
      list.append(node("p", "wf-note thh-more", `Showing ${page.shown.length} of ${split.live.length} threads — scroll for more.`));
    }
    if (split.quiet.length) list.append(closedFold(split.quiet, true));
    return list;
  }

  // The composer under the thread shown: Enter sends, Shift+Enter is a new
  // line; images come in by paste, drop or the 🖼 button.
  function composer(t) {
    const tid = t.id;
    const sending = state.sending.has(tid);
    const box = node("div", "th-compose thh-compose");
    box.dataset.thread = tid;
    const strip = node("div", "th-attach");
    const pics = state.attached.get(tid) || [];
    strip.hidden = !pics.length;
    pics.forEach((a, i) => {
      const item = node("span", "th-attach-item");
      const pic = node("img");
      pic.src = a.src;
      pic.alt = a.file.name || "첨부 이미지";
      const drop = node("button", "th-attach-drop", "×");
      drop.type = "button";
      drop.title = "첨부 취소";
      drop.disabled = sending;
      drop.addEventListener("click", () => {
        const rest = pics.filter((_, j) => j !== i);
        try { URL.revokeObjectURL(a.src); } catch { /* no object URLs here */ }
        if (rest.length) state.attached.set(tid, rest); else state.attached.delete(tid);
        render();
      });
      item.append(pic, drop);
      strip.append(item);
    });
    const text = node("textarea", "th-text");
    text.rows = 2;
    text.placeholder = `${t.session}에게 보내기`;
    text.value = state.drafts.get(tid) || "";
    text.disabled = sending;
    text.addEventListener("input", () => state.drafts.set(tid, text.value));
    text.addEventListener("keydown", (e) => {
      if (pane().sendKey && pane().sendKey(e)) { e.preventDefault(); send(t); }
    });
    text.addEventListener("paste", (e) => {
      const files = pane().imageFiles ? pane().imageFiles(e.clipboardData) : [];
      if (!files.length) return;
      e.preventDefault();
      attach(tid, files);
    });
    box.addEventListener("dragover", (e) => {
      if (!Array.from((e.dataTransfer || {}).types || []).includes("Files")) return;
      e.preventDefault();
      box.classList.add("dragover");
    });
    box.addEventListener("dragleave", () => box.classList.remove("dragover"));
    box.addEventListener("drop", (e) => {
      box.classList.remove("dragover");
      const files = pane().imageFiles ? pane().imageFiles(e.dataTransfer) : [];
      if (!files.length) return;
      e.preventDefault();
      attach(tid, files);
    });
    const input = node("input");
    input.type = "file";
    input.accept = "image/png,image/jpeg,image/gif,image/webp";
    input.multiple = true;
    input.hidden = true;
    input.addEventListener("change", () => { attach(tid, input.files); input.value = ""; });
    const pick = node("button", "term-btn th-pick", "🖼");
    pick.type = "button";
    pick.title = "이미지 첨부 — 입력창에 붙여넣거나(Ctrl+V) 끌어다 놓아도 됩니다";
    pick.disabled = sending;
    pick.addEventListener("click", () => input.click());
    const go = node("button", "term-btn th-send", sending ? "전송 중…" : "보내기");
    go.type = "button";
    go.disabled = sending;
    go.addEventListener("click", () => send(t));
    const foot = node("div", "th-compose-foot");
    foot.append(pick, input, node("span", "th-hint", "Enter 전송 · Shift+Enter 줄바꿈 · markdown 지원 · 이미지 붙여넣기"), go);
    const chip = replyChip(tid);
    box.append(strip, ...(chip ? [chip] : []), text, foot);
    return box;
  }

  function detail() {
    const box = node("section", "thh-detail");
    const id = target();
    if (state.detailError) box.append(node("p", "wf-warning", state.detailError));
    if (!id) {
      box.append(node("p", "wf-note", state.view === "newest"
        ? "No threads." : "Pick a thread in the list to read it."));
      return box;
    }
    const d = state.detail;
    if (!d || d.thread.id !== id) {
      if (!state.detailError) box.append(node("p", "wf-note", "Loading…"));
      return box;
    }
    const t = d.thread;
    box.dataset.thread = t.id;
    const head = node("div", "thh-head");
    // The badge says "the newest thread", so it rides only that one: a thread
    // the reader picked in newest is shown there without claiming to be it
    // (claunch-8aw16.3).
    if (state.view === "newest" && t.id === newestId()) {
      head.append(node("span", "thh-badge", "newest"));
    }
    head.append(sessionLink(t.session), threadId(t), node("strong", "thh-title", t.title),
      node("span", `thh-state thh-${t.status}`, t.status),
      node("span", "wf-note thh-when", when(t.updated_at)));
    // The waiting count rides the index row, not the conversation read
    // (claunch-8a47v): the header says it too, so a reader who opened the
    // thread to look for a card sees that one waits above the shown page.
    const listed = ((state.index && state.index.threads) || []).find((x) => x.id === t.id);
    const askChip = openAskChip(listed || t);
    if (askChip) head.append(askChip);
    box.append(head);
    // Where this thread came from (claunch-vkkmp.1.1.1): the message it was
    // started from, in the same box a reply draws.
    const from = fromBox(t);
    if (from) box.append(from);
    const msgs = node("div", "thh-msgs");
    const sent = state.sent.get(t.id) || null;
    if (!d.messages.length && !sent) msgs.append(node("p", "wf-note", "no messages yet"));
    const tags = guestTags(t);
    for (const m of d.messages) msgs.append(message(m, t, tags, true));
    if (sent) msgs.append(sentMessage(sent, (entry) => resendSent(t, entry)));
    // The conversation is read from its end a page at a time (claunch-jfb6u):
    // the page before what is shown is one button away. The messages run
    // oldest at the top and newest at the bottom, so that button sits above
    // them, where the page it loads would land (claunch-6djkn.2) — the same
    // place the session's threads pane puts its own.
    if (d.has_older) {
      const older = node("button", "term-btn thh-older",
                         state.detailBusy ? "불러오는 중…" : "이전 메시지 더 보기");
      older.type = "button";
      older.disabled = !!state.detailBusy;
      older.addEventListener("click", () => loadOlderDetail());
      box.append(older);
    } else if (d.messages.length) {
      box.append(node("p", "wf-note thh-older-top", "The start of this conversation."));
    }
    box.append(msgs);
    // A reference that named a message this thread's read range does not hold
    // says so once (claunch-6t2m1.1.1) -- the reader followed an address and
    // would otherwise land at the top with no explanation. A message the read
    // did reach scrolls instead; there is no note then.
    if (state.jumpMiss && state.jump && state.jump.id === t.id
        && state.jump.mid === state.jumpMiss) {
      // applyJump already read up to its 20-page bound: only a thread with
      // pages left has a 「이전 메시지」 button to point at. Every page read
      // and still no such message means the address named another thread's
      // message (a cross-thread reference used to be linked with this one).
      const miss = d.has_older
        ? `이 메시지(${state.jumpMiss})는 읽어 온 범위에 없습니다 — 위의 「이전 메시지 더 보기」로 더 읽어 보세요.`
        : `이 메시지(${state.jumpMiss})는 이 스레드에서 찾지 못했습니다 — 다른 스레드의 메시지일 수 있습니다.`;
      box.append(node("p", "wf-note thh-jump-miss", miss));
    }
    if (d.more) {
      box.append(node("p", "wf-note", "Later messages not shown — the session's threads pane has the whole thread."));
    }
    box.append(composer(t));
    if (state.notice && state.notice.tid === t.id) box.append(node("p", "wf-warning thh-notice", state.notice.text));
    return box;
  }

  function render() {
    const view = document.getElementById("threads-view");
    if (!view) return;
    // A redraw rebuilds the composer: whoever was typing in it keeps the
    // focus and the caret; the list panel keeps its scroll.
    const was = view.querySelector?.(".thh-compose textarea");
    const typing = !!was && document.activeElement === was;
    const caret = typing ? [was.selectionStart, was.selectionEnd] : null;
    const scrolled = view.querySelector?.(".thh-list")?.scrollTop || 0;
    view.replaceChildren(controls());
    const [, , note] = VIEWS.find(([name]) => name === state.view);
    view.append(node("p", "wf-note thh-modenote", note));
    if (state.error) view.append(node("p", "wf-warning", state.error));
    if (state.view === "feed") return renderFeed(view);
    const index = state.index;
    if (!index) { view.append(node("p", "wf-note", "Loading…")); return; }
    if (!index.threads.length) { view.append(node("p", "wf-note", "No threads.")); return; }
    if (index.truncated) {
      view.append(node("p", "wf-note", `Showing the ${index.threads.length} most recent of ${index.total} threads.`));
    }
    // 「안 읽은 것만」 draws fewer rows of the same answer (claunch-8aw16.6).
    // The mode's own pick stays as it was: a thread the filter hides is still
    // the one the right side shows, so pressing the filter does not move the
    // reader's place.
    let listed = index;
    if (state.unreadOnly) {
      const kept = index.threads.filter((t) => (Number(t.user_unread) || 0) > 0);
      listed = { ...index, threads: kept };
      view.append(node("p", "wf-note" + (kept.length ? "" : " thh-modenote"),
        kept.length ? `안 읽은 쓰레드 ${kept.length}개만 보는 중입니다.` : "안 읽은 쓰레드가 없습니다."));
    }
    // 「즐겨찾기만」 (claunch-8aw16.12): the same kind of view over the same
    // answer, across sessions; closed threads stay in it. Both filters may
    // be on: then a row has to pass both.
    if (state.favoriteOnly) {
      const kept = listed.threads.filter(isFavorite);
      listed = { ...listed, threads: kept };
      view.append(node("p", "wf-note thh-favnote" + (kept.length ? "" : " thh-modenote"),
        kept.length ? `즐겨찾기한 쓰레드 ${kept.length}개만 보는 중입니다.` : "즐겨찾기한 쓰레드가 없습니다."));
    }
    const split = node("div", `thh-split thh-split-${state.view}`);
    split.append(state.view === "tree" ? treeList(listed) : flatList(listed), detail());
    view.append(split);
    wireListScroll(view);
    const box = view.querySelector?.(".thh-compose textarea");
    if (box && (typing || state.refocus === box.closest?.(".thh-compose")?.dataset.thread)) box.focus();
    if (box && caret && box.value === was.value) {
      try { box.setSelectionRange(caret[0], caret[1]); } catch { /* not a text box here */ }
    }
    state.refocus = "";
    // The list grew a page while the reader was at its end: put the panel
    // back where it was, so the rows they were reading stay under the eye
    // (claunch-jfb6u).
    const list = view.querySelector?.(".thh-list");
    if (list && state.listScroll) { list.scrollTop = state.listScroll; state.listScroll = 0; }
    else if (list && scrolled) list.scrollTop = scrolled;
    // The ask a jump is showing stays under the eye across redraws
    // (claunch-8a47v) -- the router re-opens the page on the hash change the
    // jump itself caused, and that redraw would otherwise reset the scroll.
    settlePin();
    // A conversation opened without a message address lands at its newest
    // message (claunch-8aw16.5). This runs here, after the read that draws
    // the conversation has rendered, so the "Loading…" paint does not decide
    // the position; a redraw keeps the reader's place (claunch-br084.1).
    settleBottom();
    noteBottom(view);
  }

  /* Keep the conversation at its end when the visible area shrinks
     (claunch-q9e00). On a phone the on-screen keyboard shortens the page
     (--app-h follows visualViewport), so #threads-view gets shorter while its
     scrollTop stays where it was: the newest message goes under the fold.

     Whether the reader was at the end is measured, not inferred from events:
     an assignment to scrollTop on a conversation that fits fires no scroll
     event, so a flag kept only by scroll events would never say "at the end"
     for a short thread (review s7528-c). The gap is read after every render,
     on every scroll of the list, and after each size change; a size change
     re-pins the end only when the gap read before it was within STICK_PX.
     A reader scrolled up to an earlier message keeps that place.

     This is apart from settleBottom()'s mark: bottomNext says "open this
     thread at its end" and is spent once; this says "the list was at its end
     just before the box changed size" and is read on every change. */
  const STICK_PX = 24;
  const stick = { gap: Infinity };

  function noteBottom(view) {
    if (!view || !view.clientHeight) return;   // hidden: nothing to measure
    stick.gap = view.scrollHeight - view.clientHeight - view.scrollTop;
  }

  function watchBottom() {
    const view = typeof document !== "undefined" && document.getElementById("threads-view");
    if (!view || typeof ResizeObserver !== "function") return;
    view.addEventListener("scroll", () => noteBottom(view), { passive: true });
    new ResizeObserver(() => {
      if (!view.clientHeight) return;
      if (stick.gap <= STICK_PX) view.scrollTop = view.scrollHeight;
      noteBottom(view);
    }).observe(view);
  }
  watchBottom();

  /* Put back what the reader opened (claunch-8aw16.4): a history page carries
     only each thread's newest messages, so a card whose 「이전 메시지」 was
     pressed would close again on the next read or poll. What was read for it
     stays in `state.feedFull`; a new message that arrived since is appended
     instead of thrown away. */
  function keepOpened(data) {
    if (!data || !data.threads || !state.feedFull.size) return data;
    for (const t of data.threads) {
      const full = state.feedFull.get(t.id);
      if (!full) continue;
      const last = (list) => (list && list.length ? list[list.length - 1].seq || 0 : 0);
      const seen = last(full);
      const theirs = last(t.messages);
      const rest = theirs > seen ? (t.messages || []).filter(m => (m.seq || 0) > seen) : [];
      const merged = full.concat(rest);
      state.feedFull.set(t.id, merged);
      t.messages = merged.slice();
      t.omitted = Math.max(0, (t.total_messages || merged.length) - merged.length);
      t.more = 0;
    }
    return data;
  }

  /* One card's older messages, read when the reader asks for them
     (claunch-8aw16.4). The page carried the thread's newest messages only;
     this reads that one thread's last page (up to the server's 200) and keeps
     it, so a poll does not close the card again. */
  async function openOlder(id, button) {
    const t = ((state.data && state.data.threads) || []).find(x => x.id === id);
    if (!t) return;
    button.disabled = true;
    button.textContent = "읽는 중…";
    try {
      const data = await fetchJson(
        `/api/threads/${encodeURIComponent(id)}?before=0&limit=${FEED_THREAD_PAGE}`);
      const messages = (data && data.messages) || [];
      if (!messages.length) throw new Error("the thread read returned no messages");
      state.feedFull.set(id, messages.slice());
      t.messages = messages;
      t.omitted = Math.max(0, (t.total_messages || messages.length) - messages.length);
      t.more = 0;
      state.error = "";
    } catch (error) {
      state.error = `이전 메시지를 읽지 못했다: ${error.message || String(error)}`;
      button.disabled = false;
      button.textContent = `이전 메시지 ${t.more}개 더 보기`;
    }
    if (state.open) render();
  }

  function renderFeed(view) {
    const data = state.data;
    if (!data) { view.append(node("p", "wf-note", "Loading…")); return; }
    if (!data.threads.length) {
      view.append(node("p", "wf-note", "No threads."));
      return;
    }
    view.append(pager(data));
    for (const t of data.threads) view.append(card(t));
    if (data.pages > 1) view.append(pager(data));
  }

  /* `msg` is the fourth segment of #/threads/tree/<th>/<m-id>
     (claunch-6t2m1.1.1): the message the reader followed a reference to. Both
     loads end having drawn the conversation, so the jump runs after them --
     and a page opened a second time by the router keeps the same target,
     which applyJump re-pins (the pin's own deadline bounds how long a reader
     can be dragged back). */
  function open(view, id, msg) {
    const next = isView(view) ? view : "tree";
    const listed = state.open && next !== "feed" && state.view !== "feed" && state.index;
    state.view = next;
    // Each reading mode keeps its own pick, and the address carries it
    // (claunch-8aw16.3): #/threads/tree/<id> and #/threads/newest/<id> name
    // the thread the right side shows there. The two are separate on purpose:
    // the newest tab opens with no id (follow the newest thread) and must not
    // take away the thread the reader picked in tree -- the tree tab hands
    // that one back.
    if (next === "tree") state.selected = id || state.selected || "";
    else if (next === "newest") state.newestPick = String(id || "");
    state.open = true;
    // Every open takes a new baseline for the unread marks (claunch-8aw16.6):
    // dropping the pin here makes the next detail answer of this thread --
    // whichever read brings it -- stand a fresh one, so leaving and coming
    // back, or picking the thread again from the list, no longer keeps the
    // position of the previous visit. Polls of one open still do not move it.
    state.seenAt = {tid: "", seq: null};
    const mid = next === "tree" && msg ? String(msg).toLowerCase() : "";
    state.jump = mid && state.selected ? {id: state.selected, mid} : null;
    if (!mid) state.jumpMiss = "";
    // An entry that names no message opens the conversation at its end
    // (claunch-8aw16.5): the direct address, a row pressed in the list, a
    // reload, another thread picked while one is open, and a switch between
    // tree and newest all come through here. An address that names a message
    // goes to that message instead (claunch-6t2m1.1.1) -- the message it
    // names is the one the reader asked for.
    state.bottomNext = !mid;
    state.bottomFresh = false;
    startPoll();
    bindShownRead();
    restoreSent();
    restoreDetail();
    if (listed) {
      // Same list, another thread or mode: only the right side changes.
      render();
      loadDetail().then(applyJump);
      return;
    }
    render();
    load().then(applyJump);
  }

  function stop() {
    state.open = false;
    if (state.timer) clearInterval(state.timer);
    state.timer = null;
  }
  globalThis.ThreadsHistoryPage = { open, stop, load, loadDetail, render, poll, state, route };
})();
