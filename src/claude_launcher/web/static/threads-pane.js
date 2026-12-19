/* Session threads in the terminal's split pane (🗪 threads) --
   daemon/threads_api.py, claunch-doj98.

   One session, several sub-topic conversations: the list of threads on the
   left, the chosen thread's messages and a composer on the right. What the
   user sends is typed into the session as a "[claunch thread <id>]" block;
   the agent answers into the same thread with the thread_* MCP tools, so
   each topic keeps its own history instead of interleaving in the
   terminal's scrollback.

   The pane polls on its own (3s): the list every tick, the open thread only
   for messages after the last one it holds. A draft is kept per thread for
   the page's lifetime. Which agent messages this browser has seen is kept
   per thread in localStorage, so a thread with an unseen reply carries a
   dot. Both sides' messages go through the page's markdown renderer
   (mdInto, app.js), which builds nodes and never parses HTML; without it a
   message is shown as plain text (claunch-5usj6).

   Sending (claunch-5usj6): Enter empties the composer at once and shows the
   message in the conversation as a pending bubble ("전송 중…") until the
   daemon answers; a failed post marks the bubble "전송 실패" and puts the text
   back in the composer. One post per thread is out at a time (claunch-7xp0f).
   The sent text is also written to localStorage before the request goes out
   (the draft cache below): a reload or a pane unmount between the send and
   the answer draws it again as a draft bubble until the server's read brings
   the message back, so the conversation never looks as if nothing was sent.

   QA links (claunch-78dpm, daemon/talk_links.py): each thread carries
   `links` to the QA questions it touches. The conversation head shows them
   as chips that call opts.onQuestion(id) (talk-pane.js moves to the card);
   "QA로 정리 요청" posts a message with ask_qa, asking the session to file
   the thread's open decision as a question linked back here. compose()
   opens the new-thread form prefilled for a question (QA card's "쓰레드로
   논의", closed questions too); the title starts with the question id and
   the thread is opened with `qa` set. A title typed by hand that names one
   of the session's question ids is linked by the daemon the same way
   (claunch-236ei).

   Resend & revert (claunch-tpbqz): acceptance by the daemon is not
   typing into the harness -- a message can be lost to a hung process
   or a daemon restart between the two. The head\u2019s top-right 「재전송」
   re-types the latest user message; each user bubble\u2019s hover actions
   (\uc7ac전송\u00b7revert) do it for that message. revert marks the
   message reverted and resends it with a note to disregard the earlier
   copy; the marks render on the entries.

   Renaming (claunch-6st9p): the topic is edited in place -- a click on the
   conversation's title (or its ✎, or a double click on the thread in the
   list) turns the title into a box; Enter or 저장 posts it to
   /api/threads/<id>/title, Esc or 취소 puts the title back. A title that
   names one of the session's question ids is linked as at opening. What is
   typed survives a poll's redraw (it is kept in `drafts`).

   Images (claunch-shl2r): a picture pasted (Ctrl+V), dropped or picked
   (🖼 button) in a composer waits under it as a thumbnail until the message
   is sent; then each one is uploaded (POST /api/threads/images, the
   opening-image staging) and the post names the returned ids in `images`.
   A message may be images alone. Messages show their images from
   GET /api/threads/<id>/images/<name>, so the conversation keeps them.

   Files (claunch-5gpcf): a file of any other kind (a profiling capture)
   dropped, pasted or picked (📎 button) waits under the composer as a chip
   with its name and size; it is uploaded with POST /api/uploads and the post
   names the ids in `files`. The daemon keeps it 30 days; a message lists its
   files as download links (GET /api/threads/<id>/files/<fid>/<name>), and
   as "만료됨" once the daemon reports one `expired`.

   Space (claunch-1n081): "◂ 목록" in the head folds the thread list away
   while a conversation is open, so the bubbles take the pane's whole
   width; the fold is kept in localStorage (FOLD_KEY) for every session.

   Width (claunch-46lbf): the bar between the two halves (.th-split) is
   #rail-split's mirror inside the pane. Dragging it sets the list column's
   width (--th-side-w on .th-pane), applied live while the hand moves and
   written down once at release (SIDE_W_KEY, every session); a double click
   forgets it. With nothing stored the stylesheet's width holds (220px, 170px
   beside the QA column). The bar is hidden while the pane has one half
   (.th-solo, .th-folded) and on a phone.

   Guests (claunch-p9wes): "게스트 초대" in the conversation head opens a box
   for a session name; 초대 posts {guest} to /api/threads/<id>/guests, and
   each guest is a chip whose × posts to .../guests/<name>/remove. A guest's
   role is its brief (claunch-c6uni): the box offers the daemon's presets
   (GET /api/threads/guest-presets) and the words they fill, which the
   person may rewrite; each chip shows the role and opens the same editor,
   whose 저장 posts .../guests/<name>/brief and the daemon tells the guest.
   Its messages show under its own name. The
   threads another session invited this one into (`guest_threads` of the
   list) are listed apart, under 「초대된 쓰레드」, each with the session it
   belongs to; choosing one opens it like any other thread.

   Paging and the kept conversation (claunch-jfb6u): a conversation is read
   a page at a time from its end (GET /api/threads/<id>?limit=, then
   ?before=<seq>), so a thread of hundreds of messages costs one page to
   open, and the page before it is one scroll (or 「이전 메시지 더 보기」)
   away. The sort does not change -- newest stays at the bottom. What was
   read is written to localStorage (CONVO_KEEP_THREADS / CONVO_KEEP_BYTES),
   so a reload, a new tab or the next day draws the conversation before the
   daemon answers, and the read that follows is only what came after it. The
   thread list is drawn a page at a time too (PAGE_THREADS), growing as the
   column is scrolled or by 「쓰레드 더 보기」. */
/* One instance per call (claunch-canvas-implement-lntx1.5): the page's
   own panes use the default instance below, and a canvas panel window
   asks `ThreadsPane.create()` for one of its own, so two windows of this
   kind never share a view, a poll or a selection. */
function ThreadsPaneModule(deps) {
  "use strict";
  const POLL_MS = 3000;
  const REMEMBER = 64;       // sessions whose last-shown thread is kept
  let host = null, name = "", api = null, onChange = null, onQuestion = null, storageKey = "";
  /* {machine, session} while the pane shows a member of another daemon (the
     remote-shadow view, claunch-zh0l8): reads and replies go through
     /api/shadows/<machine>/<session>/threads, and what does not cross --
     a new thread, title, guests, close/reopen, resend/revert, asks,
     attachments, forks -- is hidden (.th-remote) and refused here. */
  let remote = null;
  const REMOTE_REFUSED = "다른 데몬의 쓰레드에서는 읽기와 답글만 할 수 있습니다";
  let timer = null, seq = 0, wrote = 0, list = null, error = "";
  let current = "";          // the selected thread id
  // A thread a link asked for by id (focus, claunch-5cijd.21) until the next
  // list read says whether the session has it; `missing` is one it did not
  // have. While `missing` is set nothing is picked in its place: another
  // thread on screen would read as the one the link named. The reader's own
  // pick clears it.
  let asked = "";
  let missing = "";
  // {id, thread, messages, older}: the conversation on screen. `older` is
  // the store's has_older -- whether a page precedes the first message held.
  let convo = null;
  let composing = false;     // the new-thread form is open
  // What the left column lists: "threads" (the default) or "asks" -- the
  // session's unanswered thread asks, one card each (claunch-6djkn). The ask
  // cards are what the 50-card bound counts, so this is where a session that
  // ran out of ask slots finds the cards to clear.
  let sideMode = "threads";
  // {tid, mid, seq}: the message the pane must scroll to once its thread is
  // drawn. A card's click sets it; the older pages it needs are read first.
  let jumpTo = null;
  let seenJump = null;       // the ask card last jumped to, drawn as the active one

  let composeQa = null;      // {id, title}: the question the new thread is about
  // {thread, id, who, excerpt}: the message the new thread is started from
  // (claunch-vkkmp.1.1.1). Picking 「인용해서 새 쓰레드로 시작」 sets it; the
  // form shows it as a chip and 「시작」 sends it as `from`.
  let quotedFrom = null;
  let renaming = "";         // the thread whose title is being edited
  let inviting = "";         // the thread whose guest box is open
  let briefing = "";         // "<thread>\u0000<guest>": the guest whose role editor is open (claunch-c6uni)
  const briefDrafts = new Map(); // INVITE or briefing key -> {preset, text}: the role being written
  let notice = "";
  // {kind, who, text, extra?}: a hold note kept against the session's live
  // hold instead of the post's one-time answer (claunch-pb2gk). It follows
  // the list read's `hold` and goes when nothing is in the way any more.
  let holdNote = null;
  let wanted = null;         // {session, tid}: the thread to show at the next mount there
  // {session, quote}: the new-thread form to open, about a message, at the
  // next mount on that session (the archive page's quote button lands here
  // after it moves the address to the session).
  let wantedQuote = null;
  let focusCompose = false;  // a thread was just opened: its composer takes the focus
  let forkCap = null;        // {ok, why}: can a new thread be started in a fork? null = asking
  let forkOn = false;        // the new-thread form's fork checkbox (claunch-uaxp8)
  let muteOn = false;        // the new-thread form's mute checkbox (claunch-1a6ol)
  let forkOwner = "copy";    // who owns a forked thread: "copy" (A) or "origin" (B), claunch-x0q1f
  let forkTurn = 0;          // the latest fork-capability question (a stale answer is dropped)
  const drafts = new Map();  // thread id ("" = new thread) -> text
  const inflight = new Set(); // thread ids ("" = new thread) with a post still out
  const pending = new Map();  // thread id -> {text, images, failed?: error}: the message being sent
  const composers = new WeakMap(); // composer textarea -> its draft key
  const attached = new Map(); // thread id ("" = new thread) -> [{file, src, isFile?}]: attachments waiting to be sent
  const unfolded = new Set(); // thread ids whose closed question chips are shown
  // The list's folded section of closed threads (claunch-8aw16.16): shut by
  // default, so a tidied list stays short. A closed thread with messages
  // posted after it was closed is never folded -- it stays in the list with
  // its count, because closing is not "hide what came next".
  let closedListOpen = false;
  const drawn = {side: "", main: ""};   // what each half last drew
  // The last answers, kept across mounts for this page load (claunch-m793w):
  // coming back to a session's pane draws its list and the thread it shows
  // from these at once, and the first read then asks only for what came
  // after (loadThread's `after`). Bounded, oldest first out: a dashboard
  // left open for days must not keep every conversation it ever showed.
  const CACHE_SESSIONS = 32, CACHE_THREADS = 64;
  const listCache = new Map();   // session -> its last list answer
  const convoCache = new Map();  // thread id -> {id, thread, messages}
  function cacheKeep(map, key, value, max) {
    map.delete(key);   // re-added last, so the oldest goes first
    map.set(key, value);
    while (map.size > max) map.delete(map.keys().next().value);
  }
  // What was last read of a thread, from this page load's memory cache or --
  // after a reload, a new tab, or the next day -- from the copy kept in
  // localStorage (claunch-jfb6u). A stored copy moves into the memory cache
  // so the read that follows updates one object.
  const cachedConvo = (tid) => {
    if (!tid) return null;
    const held = convoCache.get(tid);
    if (held) return held;
    const stored = storedConvo(tid);
    if (!stored) return null;
    cacheKeep(convoCache, tid, stored, CACHE_THREADS);
    return stored;
  };

  /* Paging (claunch-jfb6u): a long conversation is read a page at a time
     from its end and walked back, and the thread list likewise, instead of
     every message and every thread in one answer and one batch of nodes.
     The sort does not change -- newest still sits at the bottom. */
  const PAGE_MSGS = 30;      // messages per read
  const PAGE_THREADS = 20;   // list rows drawn at a time
  // The conversation is also kept past the page load (localStorage): a
  // reload, a new tab or a return the next day draws what was read last
  // before the daemon answers. Bounded twice -- threads kept, and bytes in
  // all -- because the store is small and shared (claunch-h7zge).
  const CONVO_KEEP_THREADS = 24;
  const CONVO_KEEP_BYTES = 2 * 1024 * 1024;
  const convoStoreKey = () => `${storageKey}:convo`;

  /* The conversations kept in localStorage: {"<tid>": {id, thread,
     messages, older, at}}, oldest first. Each entry carries `older` --
     whether the store has messages before the first one held -- so a
     restored conversation knows where its top is without asking. */
  function readConvoStore() {
    if (!storageKey) return {};
    try {
      const doc = JSON.parse(localStorage.getItem(convoStoreKey()) || "{}");
      return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
    } catch {
      return {};   // private mode, or a copy another version wrote
    }
  }

  /* Nothing is stored when it cannot be written: a full or barred store is
     not an error the pane reports -- the memory cache still serves this
     page load, and the next read is exactly what this change made cheap. */
  function saveConvo(tid, entry) {
    if (!storageKey || !tid || !entry) return;
    try {
      const doc = readConvoStore();
      const keep = {...entry, at: Date.now()};
      delete doc[tid];
      doc[tid] = keep;
      // Oldest first out, then by size: a conversation is dropped whole.
      const ids = Object.keys(doc);
      for (const old of ids.slice(0, Math.max(0, ids.length - CONVO_KEEP_THREADS))) delete doc[old];
      let total = 0;
      for (const id of Object.keys(doc).reverse()) {
        total += JSON.stringify(doc[id]).length;
        if (total > CONVO_KEEP_BYTES) delete doc[id];
      }
      const text = JSON.stringify(doc);
      if (text.length > CONVO_KEEP_BYTES) return;   // one conversation over the whole budget
      localStorage.setItem(convoStoreKey(), text);
    } catch { /* private mode, quota */ }
  }

  function forgetConvo(tid) {
    if (!storageKey || !tid) return;
    try {
      const doc = readConvoStore();
      if (!(tid in doc)) return;
      delete doc[tid];
      if (Object.keys(doc).length) localStorage.setItem(convoStoreKey(), JSON.stringify(doc));
      else localStorage.removeItem(convoStoreKey());
    } catch { /* private mode */ }
  }

  function storedConvo(tid) {
    if (!tid) return null;
    const doc = readConvoStore();
    const got = doc[tid];
    return got && got.id === tid && Array.isArray(got.messages) ? got : null;
  }
  const FOLD_KEY = "claunch_threadfold";  // localStorage: the list column is folded away
  const GATE_FOLD_KEY = "claunch_gatefold"; // localStorage: which gate cards the reader folded
  const SIDE_W_KEY = "claunch_threadsidew"; // localStorage: the list column's width in px
  const SIDE_W_MIN = 140;    // narrower and every title is ellipsis
  const MAIN_W_MIN = 240;    // the conversation keeps at least this much

  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  /* ---- pure helpers (tests/web/threadspane_check.js) ---- */

  /* The media types the daemon keeps (daemon/opening_images.TYPES), by
     extension for a picked file whose browser left `type` empty. */
  const IMAGE_KINDS = {png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp"};

  function imageKind(file) {
    const kind = String((file && file.type) || "").toLowerCase();
    if (kind) return Object.values(IMAGE_KINDS).includes(kind) ? kind : "";
    const m = /\.([a-z0-9]+)$/i.exec(String((file && file.name) || ""));
    return (m && IMAGE_KINDS[m[1].toLowerCase()]) || "";
  }

  /* The image files of a paste or a drop. `items` is where a screenshot
     arrives; `files` (a drop, a file manager copy) is read only when `items`
     had none, because the two can list the same file twice. */
  function imageFiles(data) {
    if (!data) return [];
    const out = [];
    for (const it of Array.from(data.items || [])) {
      if (it.kind !== "file" || !imageKind({type: it.type})) continue;
      const f = it.getAsFile && it.getAsFile();
      if (f) out.push(f);
    }
    if (out.length) return out;
    return Array.from(data.files || []).filter((f) => imageKind(f));
  }

  /* Where the daemon serves image `name` of thread `tid`, through the
     page's base (app.js url()) when it is loaded. */
  function imageSrc(tid, name) {
    const path = `api/threads/${encodeURIComponent(tid)}/images/${encodeURIComponent(name)}`;
    return typeof globalThis.url === "function" ? globalThis.url(path) : path;
  }

  /* Where the daemon serves file `f` ({id, name}) of thread `tid`. */
  function fileSrc(tid, f) {
    const path = `api/threads/${encodeURIComponent(tid)}/files/${encodeURIComponent(f.id)}/${encodeURIComponent(f.name)}`;
    return typeof globalThis.url === "function" ? globalThis.url(path) : path;
  }

  /* A byte count for people (daemon/uploads.human_size). */
  function sizeOf(n) {
    let size = Number(n) || 0;
    for (const unit of ["B", "KiB", "MiB", "GiB"]) {
      if (size < 1024 || unit === "GiB") return unit === "B" ? `${size} B` : `${size.toFixed(1)} ${unit}`;
      size /= 1024;
    }
    return `${n} B`;
  }

  /* What the list says of a message: its first line, or that it is images
     or files (the same wording as the daemon's rail excerpt). */
  function lastLine(m) {
    let text = excerpt(m && m.body);
    const n = ((m && m.images) || []).length;
    const k = ((m && m.files) || []).length;
    if (n) text = text ? `${text} 🖼${n}` : `🖼 이미지 ${n}장`;
    if (k) text = text ? `${text} 📎${k}` : `📎 파일 ${k}개`;
    return text;
  }

  /* The first line of a message, shortened for the list. */
  function excerpt(text, max = 80) {
    const line = String(text || "").split("\n").find((l) => l.trim()) || "";
    return line.length > max ? line.slice(0, max - 1) + "…" : line;
  }

  /* Threads whose last message is the agent's and newer than what this
     browser has seen in them. A thread this session is a guest in (it
     carries `guest`, claunch-v8plo) counts when the guest has messages of
     the others it has not read and the last one is not the user's own. */
  function unseen(threads, read = {}) {
    const out = new Set();
    for (const t of threads || []) {
      // The dot comes from the store's count now (claunch-8aw16.6): it is
      // counted from the person's stored read position on the server, so a
      // second browser, or this one after a reload, shows the same dot. The
      // localStorage entry this used to read (the `read` map below) is left
      // where it is and simply no longer consulted -- an older daemon that
      // does not answer `user_unread` still falls back to it.
      if (!t.guest && t.user_unread !== undefined) {
        if ((Number(t.user_unread) || 0) > 0) out.add(t.id);
        continue;
      }
      if (!t.last || t.last_seq <= (read[t.id] || 0)) continue;
      const fresh = t.guest
        ? t.guest.unread > 0 && t.last.author !== "user"
        : t.last.author === "agent" || t.last.author === "guest";
      if (fresh) out.add(t.id);
    }
    return out;
  }

  /* Who wrote message `m` of a thread of session `owner`: the owner, a
     guest by its name (claunch-p9wes), the daemon (a system notice, such as
     a guest's departure, claunch-p9wes.1), or the user ("나"). */
  function speaker(m, owner) {
    if (m && m.author === "system") return "알림";
    if (m && m.author === "agent") return owner;
    if (m && m.author === "guest") return `${m.guest || "게스트"} (게스트)`;
    return "나";
  }

  /* The extra marker that keeps guests apart when a thread has more than one
     (claunch-br084). Every guest keeps the same bubble background; each one
     also gets a number by its place in the thread's guest list and a colour
     that cycles through GUEST_MARKS, so two guests are told apart by the mark
     rather than by re-reading the name. A thread with one guest (or none) is
     already unambiguous: the map is empty and nothing is drawn. */
  const GUEST_MARKS = 6;
  function guestTags(t) {
    const names = ((t && t.guests) || []).map((g) => g && g.session).filter(Boolean);
    const out = new Map();
    if (names.length < 2) return out;
    names.forEach((name, i) => out.set(name, {
      n: i + 1, name, cls: `th-guest-mark-${(i % GUEST_MARKS) + 1}`,
    }));
    return out;
  }

  /* Every thread the pane can show: the session's own, then the ones it
     is a guest in. */
  function allThreads(doc) {
    return ((doc && doc.threads) || []).concat((doc && doc.guest_threads) || []);
  }

  /* Who the daemon must read a thread as, for the rows that need it
     (claunch-98u4y).

     A remote guest thread -- one of another daemon's, held here only as a
     ``remote_guests`` pointer -- has no row in this daemon's store, so a read
     that names no reader falls back to the person and the store answers
     ``no thread``: the pane sat at 「불러오는 중…」 for a thread it was
     looking straight at. Naming the session makes the route resolve the
     pointer and relay to the host, where the session is the guest.

     Every other row reads as the person: the session's own threads and its
     local guest threads both live in this store, and the person's read mark
     is what their unread counts are counted from. */
  function readerOf(tid) {
    const row = allThreads(list).find((t) => t.id === tid);
    return row && row.remote ? name : "";
  }

  /* ``&reader=<session>`` for a row that needs one, ``""`` otherwise
     (:func:`readerOf`). */
  function readerQuery(tid) {
    const who = readerOf(tid);
    return who ? `&reader=${encodeURIComponent(who)}` : "";
  }

  /* Enter sends, Shift+Enter is a new line; an IME composition is never
     a send. */
  function sendKey(e) {
    return e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229;
  }

  /* Ctrl+J is a new line too, as in the session's own composer (app.js
     isCtrlJ, claunch-e7z8z): "j" or "J", keyCode 74 for a layout that labels
     the key otherwise, "\n" from a terminal-style keymap. */
  function newlineKey(e) {
    if (!e.ctrlKey || e.altKey || e.metaKey || e.isComposing || e.keyCode === 229) return false;
    return e.key === "j" || e.key === "J" || e.key === "\n" || e.keyCode === 74;
  }

  /* Put a line break at the caret of composer `box` (draft `key`), the
     caret after it. A box that reports no selection is appended to. */
  function breakLine(box, key) {
    const start = Number.isInteger(box.selectionStart) ? box.selectionStart : box.value.length;
    const end = Number.isInteger(box.selectionEnd) ? box.selectionEnd : start;
    box.value = box.value.slice(0, start) + "\n" + box.value.slice(end);
    if (typeof box.setSelectionRange === "function") box.setSelectionRange(start + 1, start + 1);
    drafts.set(key, box.value);
    fit(box);
  }

  /* Does `text` already mention session `who`? A handle ends at anything that
     cannot be part of one, so "@s2" is not read inside "@s22" (claunch-4jub5). */
  function hasMention(text, who) {
    const hay = String(text || "");
    const needle = "@" + who;
    const tail = /^[A-Za-z0-9_-]/;
    const head = /[\s(\[,;:]/;
    for (let at = hay.indexOf(needle); at >= 0; at = hay.indexOf(needle, at + 1)) {
      const before = hay.slice(0, at);
      if (tail.test(hay.slice(at + needle.length))) continue;
      if (at === 0 || head.test(before.slice(-1))) return true;
    }
    return false;
  }

  /* Name a session without typing its handle: put "@<who> " at the caret of
     this thread's composer, the caret after it, and give the box the focus
     back (claunch-4jub5). A mention already in the box is not written twice;
     the click then only returns the caret to the composer. A pane drawn
     without a composer (a reduced harness, a thread with no conversation)
     changes nothing and says so. */
  function mentionAtCaret(main, who) {
    if (!who) return false;
    const box = main && typeof main.querySelector === "function"
      ? main.querySelector(".th-compose textarea") : null;
    if (!box) return false;
    const text = `@${who} `;
    const start = Number.isInteger(box.selectionStart) ? box.selectionStart : box.value.length;
    const end = Number.isInteger(box.selectionEnd) ? box.selectionEnd : start;
    const changed = !hasMention(box.value, who);
    if (changed) {
      box.value = box.value.slice(0, start) + text + box.value.slice(end);
      const caret = start + text.length;
      if (typeof box.setSelectionRange === "function") box.setSelectionRange(caret, caret);
      const key = composers.get(box);
      if (key != null) drafts.set(key, box.value);
      fit(box);
    }
    if (typeof box.focus === "function") box.focus();
    return changed;
  }

  /* Who is in the thread, the owner first and then its guests — each name a
     button that writes its mention into the composer (claunch-4jub5). The
     guest keeps its mark and its × ; only the name is the button. */
  function partyName(main, who, guest) {
    const button = node("button", guest ? "th-guest-name th-party-name" : "th-owner-chip th-party-name", who);
    button.type = "button";
    button.title = `클릭하면 입력창에 @${who} 을 넣습니다`;
    button.setAttribute("aria-label", button.title);
    button.addEventListener("click", () => mentionAtCaret(main, who));
    return button;
  }

  /* Ctrl+J, taken before the browser gets to it. Chrome and Firefox open
     the downloads panel on Ctrl+J, and a listener on the box alone does not
     stop that in Firefox (see onWindowCtrlJ in app.js), so the key is
     claimed in the capture phase at the window -- only while one of this
     pane's composers holds the focus; anywhere else it stays the
     browser's. */
  function onWindowCtrlJ(e) {
    if (!newlineKey(e) || !host) return;
    const box = typeof document !== "undefined" ? document.activeElement : null;
    if (!box || !composers.has(box) || !host.contains(box)) return;
    e.preventDefault();
    e.stopPropagation();
    breakLine(box, composers.get(box));
  }
  if (typeof globalThis.addEventListener === "function") globalThis.addEventListener("keydown", onWindowCtrlJ, true);

  /* The thread to show: the remembered one if it still exists, else the
     first open one, else the first. */
  function pick(threads, want) {
    const ts = threads || [];
    if (want && ts.some((t) => t.id === want)) return want;
    const open = ts.find((t) => t.status === "open");
    return (open || ts[0] || {}).id || "";
  }

  /* A message's time for its bubble: the clock for today, else the date
     and the clock. */
  function stamp(at, now = new Date()) {
    const d = new Date(at);
    if (isNaN(d)) return String(at || "");
    const hm = d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    return d.toDateString() === now.toDateString() ? hm : `${d.toLocaleDateString()} ${hm}`;
  }

  /* What a link chip says: the relation, the question id and its title. */
  function linkLabel(link) {
    const rel = link.rel === "subject" ? "다루는 질문" : "여기서 만든 질문";
    const title = link.status === "deleted" ? "(삭제됨)" : excerpt(link.title, 40);
    return `${rel} · ${link.id} ${title}`;
  }

  /* A thread's link chips to draw: the closed questions' only when `open`,
     and how many closed ones there are (0: no fold toggle). */
  function splitLinks(links, open) {
    const all = links || [];
    const folded = all.filter((l) => l.status === "closed").length;
    return {shown: open ? all : all.filter((l) => l.status !== "closed"), folded};
  }

  /* The default text of a "QA로 정리 요청" post when the composer is empty. */
  const ASK_QA_TEXT = "이 쓰레드에서 내가 결정해야 할 것을 QA 질문으로 올려 주세요.";

  /* ---- read positions ---- */

  function loadRead() {
    try {
      const doc = JSON.parse(localStorage.getItem(storageKey) || "{}");
      return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
    } catch {
      return {};
    }
  }

  /* The thread last shown for each session, so the next open of the pane
     can read it beside the list (load). */
  function remembered(session) {
    try {
      const doc = JSON.parse(localStorage.getItem(`${storageKey}:open`) || "{}");
      return doc && typeof doc[session] === "string" ? doc[session] : "";
    } catch {
      return "";
    }
  }

  function remember(tid) {
    if (!tid || !storageKey || remembered(name) === tid) return;
    try {
      const doc = JSON.parse(localStorage.getItem(`${storageKey}:open`) || "{}");
      const out = doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
      delete out[name];   // re-added last, so the oldest session goes first
      out[name] = tid;
      for (const key of Object.keys(out).slice(0, -REMEMBER)) delete out[key];
      localStorage.setItem(`${storageKey}:open`, JSON.stringify(out));
    } catch { /* private mode */ }
  }

  function markRead(tid, upto) {
    if (!tid || !upto || !storageKey) return;
    const read = loadRead();
    if ((read[tid] || 0) >= upto) return;
    read[tid] = upto;
    try { localStorage.setItem(storageKey, JSON.stringify(read)); } catch { /* private mode */ }
  }

  /* ---- the draft cache: a message that was sent but not yet confirmed ---- */

  /* A post is typed into the session by the daemon, and the client only sees
     the message again when an answer (or the next poll) brings it back. In
     between the pane held it in memory alone, so a reload, a pane unmount
     (a tab press, a session switch) or a slow answer lost it from the
     screen -- the conversation looked as if the user's message had never
     been written. The sent text is therefore written to localStorage before
     the request goes out and drawn as a draft bubble until the daemon's
     answer arrives; the entry is removed on that answer, on the read that
     shows the message come back from the server, and after PENDING_TTL.
     Images cannot be recovered here: their object URLs die with the page,
     so a restored draft keeps only a count of them. */
  const PENDING_TTL = 10 * 60 * 1000;   // ms a sent message stays cached

  function draftCacheKey() { return `${storageKey}:pending`; }

  function readDraftCache() {
    try {
      const doc = JSON.parse(localStorage.getItem(draftCacheKey()) || "{}");
      return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
    } catch {
      return {};   // private mode, or a copy another version wrote
    }
  }

  function saveDraftCache(doc) {
    try {
      if (Object.keys(doc).length) localStorage.setItem(draftCacheKey(), JSON.stringify(doc));
      else localStorage.removeItem(draftCacheKey());
    } catch { /* private mode, quota */ }
  }

  function cacheDraft(tid, entry) {
    if (!storageKey) return;
    const doc = readDraftCache();
    doc[tid] = entry;
    saveDraftCache(doc);
  }

  function uncacheDraft(tid) {
    if (!storageKey) return;
    const doc = readDraftCache();
    if (!(tid in doc)) return;
    delete doc[tid];
    saveDraftCache(doc);
  }

  /* What a cached entry is worth drawing: text, files and an image count,
     all of which survive the page. Entries past PENDING_TTL, empty ones and
     copies this version cannot read are dropped on the way out. */
  function cachedDraft(e, now) {
    if (!e || typeof e !== "object" || Array.isArray(e)) return null;
    const at = Number(e.at) || 0;
    if (!at || now - at >= PENDING_TTL) return null;
    const entry = {
      text: typeof e.text === "string" ? e.text : "",
      files: Array.isArray(e.files) ? e.files.filter((f) => f && typeof f.name === "string") : [],
      imageCount: Number(e.imageCount) || 0,
    };
    if (!entry.text.trim() && !entry.files.length && !entry.imageCount) return null;
    return {text: entry.text, files: entry.files, imageCount: entry.imageCount, at, base: Number(e.base) || 0};
  }

  /* Put the cached drafts back on screen at mount: a send whose answer has
     not arrived (or arrived into a page that is gone) still shows. */
  function restoreDrafts() {
    if (!storageKey) return;
    const doc = readDraftCache();
    const now = Date.now();
    let changed = false;
    for (const [tid, raw] of Object.entries(doc)) {
      const entry = cachedDraft(raw, now);
      if (!entry) { delete doc[tid]; changed = true; continue; }
      if (pending.has(tid)) continue;
      pending.set(tid, {text: entry.text, images: [], files: entry.files,
                        imageCount: entry.imageCount, restored: true});
    }
    if (changed) saveDraftCache(doc);
  }

  /* The read that brings a cached message back from the server settles it:
     a user entry after the seq the client had at send time, with the same
     body, is the post that was in the cache. */
  function settleDrafts(tid, messages) {
    if (!storageKey || !messages || !messages.length) return;
    const shown = pending.get(tid);
    // The cache is the source; the bubble in memory stands in when storage
    // is not available (private mode), so a read still settles it.
    const entry = cachedDraft(readDraftCache()[tid], Date.now())
      || (shown && !shown.failed && shown.base !== undefined
          ? {text: shown.text || "", files: shown.files || [], imageCount: shown.imageCount || 0,
             at: 0, base: Number(shown.base) || 0}
          : null);
    if (!shown && !entry) return;
    // Only the bubble this entry drew (or an old one with its text) goes:
    // a newer post out for the same thread keeps its own bubble.
    const mine = !!shown && (shown.restored || (shown.text || "") === (entry ? entry.text : ""));
    if (!entry) {
      uncacheDraft(tid);
      if (mine) pending.delete(tid);
      return;
    }
    const landed = messages.some((m) => m && m.author === "user" && Number(m.seq) > entry.base
      && typeof m.body === "string" && m.body === entry.text);
    if (!landed) return;
    uncacheDraft(tid);
    if (mine) pending.delete(tid);
  }

  /* ---- the list column folded away (claunch-1n081) ---- */

  /* Folding hides the thread list so the conversation takes the pane's
     whole width; the choice is this browser's, for every session. */
  function loadFold() {
    try { return localStorage.getItem(FOLD_KEY) === "1"; } catch { return false; }
  }

  function saveFold(on) {
    try { localStorage.setItem(FOLD_KEY, on ? "1" : "0"); } catch { /* private mode */ }
  }

  /* ---- the list column's width (claunch-46lbf) ---- */

  /* The list column's width, held between SIDE_W_MIN and what leaves the
     conversation MAIN_W_MIN of a `room`px body (no ceiling while the body's
     width is unknown). NaN in, NaN out: nothing stored means the stylesheet's. */
  function clampSideW(px, room = 0) {
    if (!Number.isFinite(px) || px <= 0) return NaN;
    const max = room > 0 ? Math.max(SIDE_W_MIN, room - MAIN_W_MIN) : Infinity;
    return Math.min(max, Math.max(SIDE_W_MIN, Math.round(px)));
  }

  function loadSideW() {
    try { return clampSideW(Number(localStorage.getItem(SIDE_W_KEY))); } catch { return NaN; }
  }

  function saveSideW(px) {
    try {
      if (Number.isFinite(px)) localStorage.setItem(SIDE_W_KEY, String(px));
      else localStorage.removeItem(SIDE_W_KEY);
    } catch { /* private mode */ }
  }

  function applySideW(root, px) {
    if (Number.isFinite(px)) root.style.setProperty("--th-side-w", `${px}px`);
    else root.style.removeProperty("--th-side-w");
  }

  /* The bar's drag: the list's left edge stays put, the bar follows the hand. */
  function wireSplit(root, bar) {
    let dragW = null;   // non-null only mid-drag
    bar.addEventListener("pointerdown", (e) => {
      e.preventDefault();   // a drag must not start selecting list text
      bar.setPointerCapture?.(e.pointerId);
      bar.classList.add("dragging");
      dragW = root.querySelector(".th-side").getBoundingClientRect().width;
    });
    bar.addEventListener("pointermove", (e) => {
      if (dragW === null) return;
      const side = root.querySelector(".th-side").getBoundingClientRect();
      const room = root.querySelector(".th-body").getBoundingClientRect().width;
      dragW = clampSideW(e.clientX - side.left, room);
      applySideW(root, dragW);
    });
    const end = () => {
      if (dragW === null) return;
      bar.classList.remove("dragging");
      saveSideW(dragW);
      dragW = null;
    };
    bar.addEventListener("pointerup", end);
    bar.addEventListener("pointercancel", end);
    bar.addEventListener("dblclick", () => { saveSideW(NaN); applySideW(root, NaN); });
  }

  /* ---- talking to the daemon ---- */

  /* The invite box's candidates from other daemons: each linked mesh
     member as `<session>@<machine>` (GET /api/shadows, claunch-zh0l8). Read
     once per page; null until asked, [] when there is none or it failed. */
  let remoteCands = null;
  async function loadRemoteCands() {
    if (!api || remote) { remoteCands = []; return; }
    remoteCands = [];
    try {
      const resp = await api("/api/shadows");
      const doc = await resp.json().catch(() => ({}));
      remoteCands = ((resp.ok && doc.shadows) || [])
        .filter((r) => r && r.session && r.machine && (r.meshes || []).some((m) => m.linked))
        .map((r) => `${r.session}@${r.machine}`);
    } catch { remoteCands = []; }
    if (host && inviting) { drawn.main = ""; render(); }
  }

  /* The guest role presets (claunch-c6uni): GET /api/threads/guest-presets,
     read once per page. null until asked, [] when it failed or the pane
     shows another daemon's member (roles are not set across daemons). */
  let guestPresets = null;
  async function loadGuestPresets() {
    if (!api || remote) { guestPresets = []; return; }
    guestPresets = [];
    try {
      const resp = await api("/api/threads/guest-presets");
      const doc = await resp.json().catch(() => ({}));
      guestPresets = (resp.ok && doc.presets) || [];
    } catch { guestPresets = []; }
    // An editor opened before the list arrived made its draft from an empty
    // list: give a preset draft nobody has typed into the preset's words now,
    // or the first editor of the page shows the reviewer selected over an
    // empty brief (claunch-c6uni review).
    for (const d of briefDrafts.values()) {
      if (d && d.auto && !d.text && d.preset && d.preset !== "custom") d.text = presetText(d.preset, d.owner);
    }
    // The editor on screen, filled in place: render() leaves the guests row
    // alone while the invite box holds the focus (typingIn), and the box is
    // open exactly then (claunch-w5i49).
    fillPresetSelects();
    if (host && (inviting || briefing)) { drawn.main = ""; render(); }
  }

  /* A preset's words as the guest reads them, the owner named. */
  function presetText(pid, owner, list = guestPresets) {
    const p = (list || []).find((x) => x && x.id === pid);
    return p && p.text ? p.text.split("{owner}").join(owner || "the owner") : "";
  }

  /* What a role editor posts: nothing for the reviewer preset in its own
     words (the default role, stored as no brief), the preset alone while
     its words are the preset's own, `custom` with the words once they were
     changed, and nothing when both are empty. */
  function briefBody(draft, owner, list = guestPresets) {
    const pid = (draft && draft.preset) || "";
    const text = ((draft && draft.text) || "").trim();
    const own = presetText(pid, owner, list).trim();
    // A chip editor shows a stored brief with its {owner} filled in; saved
    // unchanged it posts the stored words, not the filled ones, so the guest
    // is not told of a change that is none.
    if (draft && draft.stored && pid === draft.storedPreset && text === (draft.shown || "").trim()) return {preset: pid, brief: draft.stored};
    if (pid && pid !== "custom" && (!text || text === own)) return pid === "reviewer" ? {} : {preset: pid};
    if (!text) return {};
    return {preset: "custom", brief: text};
  }

  /* Fill a role editor's select from the presets it was built without
     (claunch-w5i49). The first editor of a page opens before
     /api/threads/guest-presets answers, so it is built from an empty list and
     the person sees a select with no options until the pane is redrawn -- and
     the redraw is held back while the invite box holds the focus (typingIn).
     This writes the options into the select that is on screen, in place, so
     the list lands as soon as it is read. */
  function fillPresetSelect(sel) {
    if (!sel || !sel.classList || !sel.classList.contains("th-brief-preset")) return false;
    const list = guestPresets || [];
    if (!list.length) return false;
    const key = sel.dataset ? sel.dataset.key : "";
    const draft = briefDrafts.get(key);
    const want = (draft && draft.preset) || "reviewer";
    sel.replaceChildren(...list.map((p) => {
      const o = node("option", "", p.label);
      o.value = p.id;
      if (p.summary) o.title = p.summary;
      if (p.id === want) o.selected = true;
      return o;
    }));
    sel.value = want;
    sel.disabled = false;
    return true;
  }

  /* Every role editor on screen that the presets can now fill. */
  function fillPresetSelects() {
    if (!host || !host.querySelectorAll) return;
    for (const sel of host.querySelectorAll(".th-brief-preset")) fillPresetSelect(sel);
  }

  /* The role editor under the invite box or a guest chip: a preset select
     and the brief it fills, which the person may rewrite. */
  function briefEditor(key, owner) {
    if (guestPresets === null) loadGuestPresets();
    const draft = briefDrafts.get(key) || {preset: "reviewer", text: presetText("reviewer", owner), owner, auto: true};
    if (!briefDrafts.has(key)) briefDrafts.set(key, draft);
    const wrap = node("div", "th-brief");
    const sel = node("select", "th-brief-preset");
    sel.dataset.key = key;
    sel.title = "게스트의 역할 프리셋 — 고르면 아래 지시문이 그 문구로 바뀌고, 문구는 고칠 수 있습니다";
    // Built from a list that may still be in flight; fillPresetSelect writes
    // the options into this very node once it is read (claunch-w5i49).
    for (const p of guestPresets || []) {
      const o = node("option", "", p.label);
      o.value = p.id;
      o.title = p.summary || "";
      if (p.id === draft.preset) o.selected = true;
      sel.append(o);
    }
    if (!(guestPresets || []).length) {
      const o = node("option", "", "불러오는 중…");
      o.value = draft.preset || "reviewer";
      o.selected = true;
      o.disabled = true;
      sel.append(o);
      sel.disabled = true;
    }
    const area = node("textarea", "th-brief-text");
    // Its key, so a redraw puts the focus back in this editor and not in
    // another role editor that is open at the same time (claunch-w5i49).
    area.dataset.key = key;
    area.rows = 4;
    area.placeholder = "게스트에게 줄 역할 지시문 (비우면 기본 역할: 리뷰·조언)";
    area.value = draft.text || "";
    sel.addEventListener("change", () => {
      draft.preset = sel.value;
      draft.auto = false;
      if (sel.value !== "custom") draft.text = presetText(sel.value, owner);
      area.value = draft.text || "";
    });
    area.addEventListener("input", () => { draft.text = area.value; draft.auto = false; });
    wrap.append(sel, area);
    return wrap;
  }

  /* A local /api/threads path as the remote-shadow route that serves it,
     or null when the action does not cross to another daemon. */
  function remotePath(path, body) {
    const base = `/api/shadows/${encodeURIComponent(remote.machine)}/${encodeURIComponent(remote.session)}/threads`;
    const [route, query = ""] = path.split("?");
    if (route === "/api/threads" && body === undefined) return query.includes("closed=0") ? `${base}?closed=0` : base;
    const m = /^\/api\/threads\/([^/]+)(\/messages)?$/.exec(route);
    if (!m || m[1] === "images" || m[1] === "forkable") return null;
    if (m[2]) return body !== undefined ? `${base}/${m[1]}/messages` : null;
    if (body !== undefined) return null;
    // The person's read mark stays on its own daemon: it is not sent.
    const q = query.split("&").filter((kv) => kv && !kv.startsWith("mark_read=")).join("&");
    return `${base}/${m[1]}${q ? `?${q}` : ""}`;
  }

  /* `urgent`: the read goes out on its own instead of joining the page's
     read batch (claunch-az31y). app.js gathers a tick's reads into one batch
     and the daemon answers it whole, path after path, so a read that joins
     the batch of a page being entered waits for every other read of that
     page. The first refresh of a pane that has just come into view is the
     one a person is looking at; the polls after it stay in the batch, which
     is what keeps the page inside its connection budget (app.js
     HTTP_BUDGET). */
  async function request(path, body, urgent = false) {
    if (remote) {
      const to = remotePath(path, body);
      if (!to) throw Error(REMOTE_REFUSED);
      if (body !== undefined) {
        if ((body.images || []).length || (body.files || []).length) throw Error("첨부는 다른 데몬의 쓰레드로 보낼 수 없습니다");
        body = {text: body.text, ...(body.reply_to ? {reply_to: body.reply_to} : {})};
      }
      path = to;
    }
    const opts = body === undefined ? (urgent ? {noBatch: true, urgent: true} : {}) : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    };
    const resp = await api(path, opts);
    // A 304 says the copy the caller holds is current -- the daemon's answer
    // to a revalidation, or a proxy's (claunch-8aw16.9 review). It carries no
    // body and is not a failure: the list poll reads it as "unchanged" and
    // keeps what it has, cursor included.
    if (resp && resp.status === 304) return {unchanged: true};
    const doc = await resp.json().catch(() => ({}));
    if (!resp.ok) throw Error(doc.error || `HTTP ${resp.status}`);
    return doc;
  }

  /* Whether a new thread may be started in a quick-fork of this session
     (claunch-uaxp8). Asked once when the form opens -- the answer reads the
     session's transcript on disk, which is not something to poll -- and the
     checkbox is drawn from it. A failed or unreadable answer disables the
     box with the reason instead of hiding the feature. */
  async function loadForkCap() {
    if (!api || remote) return;
    const asked = name;          // the pane may be on another session by the answer
    const turn = ++forkTurn;
    forkCap = null;
    let cap;
    try {
      const resp = await api(`/api/threads/forkable?session=${encodeURIComponent(asked)}`);
      const doc = await resp.json().catch(() => ({}));
      cap = {ok: resp.ok && doc.ok === true, why: String(doc.why || "")};
    } catch (e) {
      cap = {ok: false, why: (e && e.message) || String(e)};
    }
    if (!cap.ok && !cap.why) cap.why = "이 세션은 포크할 수 없습니다.";
    if (!host || name !== asked || turn !== forkTurn) return;
    forkCap = cap;
    if (!cap.ok && forkOn) forkOn = false;
    // The form is what is on screen while this answer lands, and its title
    // holds the focus -- so the row is repainted here, not left to render().
    syncForkRow();
    render();
  }

  /* Leave this pane for the copy that now owns the thread (claunch-uaxp8).
     app.js refreshes the rail and routes there with this thread open
     (threadNoticeOpen); a page without that hook still gets the route. */
  function openFork(session, tid) {
    const go = globalThis.claunchOpenThread;
    if (typeof go === "function") {
      Promise.resolve()
        .then(() => go(session, tid))
        .catch(() => { if (typeof location !== "undefined" && location) location.hash = "#/s/" + encodeURIComponent(session); });
      return;
    }
    notice = `새 쓰레드는 포크 세션 ${session}이(가) 맡았습니다. 그 세션 화면에서 이어갑니다.`;
    if (typeof location !== "undefined" && location) location.hash = "#/s/" + encodeURIComponent(session);
  }

  /* Upload one image to the staging area; its id names it in the post. */
  async function stage(file) {
    const resp = await api("/api/threads/images", {
      method: "POST", headers: {"Content-Type": imageKind(file)}, body: file,
    });
    const doc = await resp.json().catch(() => ({}));
    if (!resp.ok || !doc.id) throw Error(doc.error || `이미지 업로드 실패 (HTTP ${resp.status})`);
    return doc.id;
  }

  /* Upload one file of any kind to the staging area (POST /api/uploads). */
  async function stageFile(file) {
    const path = `/api/uploads?name=${encodeURIComponent(file.name || "upload")}`;
    const resp = await api(path, {
      method: "POST", headers: {"Content-Type": "application/octet-stream"}, body: file,
    });
    const doc = await resp.json().catch(() => ({}));
    if (!resp.ok || !doc.id) throw Error(doc.error || `파일 업로드 실패: ${file.name} (HTTP ${resp.status})`);
    return doc.id;
  }

  /* The ids of the attachments waiting for `key`, uploaded in order, put on
     the post `body` as `images` and `files`. */
  async function stageAll(key, body) {
    const images = [], files = [];
    for (const a of attached.get(key) || []) {
      if (a.isFile) files.push(await stageFile(a.file));
      else images.push(await stage(a.file));
    }
    if (images.length) body.images = images;
    if (files.length) body.files = files;
    return body;
  }

  function dropAttached(key) {
    for (const a of attached.get(key) || []) {
      try { URL.revokeObjectURL(a.src); } catch { /* no object URLs here */ }
    }
    attached.delete(key);
  }

  /* Add files to what `key`'s composer will send: images as pictures,
     anything else (or everything, `asFiles`, from the 📎 button) as files. */
  function attach(key, files, asFiles = false) {
    const list = Array.from(files || []);
    if (!list.length) { render(); return; }
    const have = attached.get(key) || [];
    for (const file of list) {
      if (asFiles || !imageKind(file)) { have.push({file, src: "", isFile: true}); continue; }
      let src = "";
      try { src = URL.createObjectURL(file); } catch { /* no object URLs here */ }
      have.push({file, src});
    }
    attached.set(key, have);
    drawStrips();
    render();
  }

  /* `urgent`: this load is the pane coming into view -- a mount, or the
     browser tab shown again -- rather than a poll. Its reads skip the batch
     (request), and a conversation already held is read past its last
     message beside the list instead of after it, so what is new since the
     copy on screen arrives in one round trip (claunch-az31y). */
  async function load(retried, urgent = false, pre = null) {
    const mine = ++seq;
    const era = wrote;
    const want = name;
    try {
      // A thread with nothing on screen yet is read beside the list rather
      // than after it: the two go out together, so opening the pane costs
      // one round trip to the daemon instead of two (claunch-8utpv). A poll
      // of a thread already shown still waits for the list, which says
      // whether there is anything new to read; a pane coming into view does
      // not wait for it (claunch-az31y).
      const held = current && convo && convo.id === current ? convo : null;
      // `pre`: a push's read of this thread, already out (onPushed).
      const early = !current ? null
        : !held ? readLastPage(current, 0, urgent)
        : pre && pre.tid === current && pre.after === lastSeq(held) ? pre
        : urgent ? readThread(current, lastSeq(held), true) : null;
      // The cursor of the copy this pane holds (claunch-8aw16.9): the daemon
      // answers `unchanged` when nothing since it moved, which is most polls.
      const known = list && list.rev;
      const doc = await request(`/api/threads?session=${encodeURIComponent(want)}`
        + (known ? `&since=${encodeURIComponent(known)}` : ""), undefined, urgent);
      if (mine !== seq || want !== name) return;
      error = "";
      // An unchanged answer leaves the list on screen and in the cache alone.
      // A full one replaces it whole -- that is also how a thread the store
      // deleted leaves the pane, which a row merge would need tombstones for.
      //
      // "Unchanged" is only usable against a copy this pane holds: one that
      // arrives with no copy in hand (a proxy or a stub answering short)
      // describes nothing the pane can draw, so the list is read once more.
      // The retry carries no cursor, and a cursor-less read is answered whole.
      const short = !!(doc && doc.unchanged);
      if (short && !(known && list) && !retried) {
        await load(true, urgent);
        return;
      }
      if (!short) {
        list = doc;
        syncHoldNote(doc);
        cacheKeep(listCache, listKey(want), doc, CACHE_SESSIONS);
      }
      const all = allThreads(list);
      if (asked && current === asked && !all.some((t) => t.id === asked)) {
        missing = asked;
        current = "";
        convo = null;
      }
      asked = "";
      if (!missing) current = pick(all, current);
      remember(current);
      await loadThread(early, urgent, era);
    } catch (e) {
      if (mine !== seq || want !== name) return;
      if (e && e.message && !/fetch/i.test(e.message)) error = e.message;
    }
    if (mine === seq && want === name) render();
  }

  /* A conversation read from its end (claunch-jfb6u): the newest page when
     the thread is opened, the page before it when the reader scrolls up.
     mark_read=1 -- this is the person reading the thread on screen, and the
     timeline closes what they have now seen (th-e526d4). The pane polls
     only while it is mounted and the tab is visible, so a read sent from
     here means the conversation is in front of them. */
  function readLastPage(tid, before = 0, urgent = false) {
    // `before=0` is explicit, not implied: the route without it reads
    // forward from the start, which is the whole answer this replaces.
    const query = `before=${before || 0}&limit=${PAGE_MSGS}`;
    const promise = request(`/api/threads/${encodeURIComponent(tid)}?${query}&mark_read=1${readerQuery(tid)}`, undefined, urgent);
    promise.catch(() => {});   // an early read the list made moot is not an error
    return {tid, before, promise};
  }

  /* The messages after the last one held: a poll's read. */
  function readThread(tid, after, urgent = false) {
    const promise = request(`/api/threads/${encodeURIComponent(tid)}?after=${after}&mark_read=1${readerQuery(tid)}`, undefined, urgent);
    promise.catch(() => {});
    return {tid, after, promise};
  }

  /* The seq of the last message held, the cursor of an incremental read. */
  function lastSeq(entry) {
    return entry && entry.messages.length ? entry.messages[entry.messages.length - 1].seq : 0;
  }

  function convEntry(tid, doc, messages, older) {
    return {id: tid, thread: doc.thread, messages, older: !!older};
  }

  function keepConvo(entry) {
    cacheKeep(convoCache, entry.id, entry, CACHE_THREADS);
    saveConvo(entry.id, entry);
  }

  /* `era`: the count of writes answered (`wrote`) when this read's load
     began. A write answered since makes the answer stale: it describes the
     thread as it was, so it is not kept and the next redraw cannot show it.
     A newer poll tick does not: the poll does not wait for its answers, and
     dropping on every tick would keep a slow pane from ever showing new
     messages (th-b9635a m-ebb231f2). */
  async function loadThread(early = null, urgent = false, era = wrote) {
    const tid = current;
    const stale = () => tid !== current || era !== wrote;
    if (!tid) { convo = null; return; }
    const have = convo && convo.id === tid ? convo : null;
    const after = lastSeq(have);
    const row = allThreads(list).find((t) => t.id === tid);
    if (have) settleDrafts(tid, have.messages);   // a cached draft already on screen
    if (have && row && row.last_seq <= after && row.updated_at === have.thread.updated_at) {
      have.thread = row;
      return;
    }
    // last_seq moved: new messages to append. It did not but updated_at did:
    // an entry changed in place (an ask answered, claunch-etw0s) -- the
    // whole conversation is read again so the change shows. A thread with
    // nothing held is read from its end, not from its start (claunch-jfb6u).
    const fresh = !!(have && row && row.last_seq <= after);
    if (!have) {
      const page = early && early.tid === tid && early.before === 0;
      const doc = await (page ? early.promise : readLastPage(tid, 0, urgent).promise);
      if (stale()) return;
      convo = convEntry(tid, doc, doc.messages || [], doc.has_older);
      keepConvo(convo);
      settleDrafts(tid, convo.messages);
      return;
    }
    // The read sent beside the list stands for this one when it asked for
    // the same messages: past the same last message of the same thread.
    const ahead = !fresh && early && early.tid === tid && early.after === after;
    const doc = await (ahead ? early
      : fresh ? readLastPage(tid, 0, urgent) : readThread(tid, after, urgent)).promise;
    if (stale()) return;
    const added = doc.messages || [];
    // A proposal settlement updates its original message and appends a result
    // in the same transaction sequence. An incremental read only returns the
    // result, so apply its status to the held proposal before rendering.
    const settled = new Map(added.filter(m => m.data?.fleet_proposal_result && m.data?.status)
      .map(m => [m.data.fleet_proposal_result, m.data.status]));
    const held = have.messages.map(m => settled.has(m.data?.fleet_proposal)
      ? {...m, data: {...m.data, status: settled.get(m.data.fleet_proposal)}} : m);
    convo = fresh
      ? convEntry(tid, doc, added, doc.has_older)
      : convEntry(tid, doc, held.concat(added), have.older);
    keepConvo(convo);
    settleDrafts(tid, convo.messages);
  }

  /* The page before the top of the conversation on screen (claunch-jfb6u):
     what a reader scrolling up asks for. Read first, drawn second -- the
     message list is only touched when the answer is in, so a scroll that
     fires again while one read is out costs nothing (loadingOlder). */
  let loadingOlder = false;
  // {tid, height, top}: where the reader was before an older page landed, so
  // the redraw can put them back on the message they were reading rather
  // than at the new top or the bottom.
  let scrollAnchor = null;
  async function loadOlder() {
    const tid = current;
    if (!tid || loadingOlder) return false;
    const have = convo && convo.id === tid ? convo : null;
    if (!have || !have.older || !have.messages.length) return false;
    loadingOlder = true;
    try {
      const doc = await readLastPage(tid, have.messages[0].seq).promise;
      if (tid !== current) return false;
      const held = convo && convo.id === tid ? convo : null;
      if (!held || !held.messages.length) return false;
      const seen = new Set(held.messages.map((m) => m.seq));
      const older = (doc.messages || []).filter((m) => !seen.has(m.seq));
      convo = convEntry(tid, doc.thread ? doc : held, older.concat(held.messages), doc.has_older);
      keepConvo(convo);
      const box = host && host.querySelector(".th-messages");
      if (box) scrollAnchor = {tid, height: Number(box.scrollHeight) || 0, top: Number(box.scrollTop) || 0};
      drawn.main = "";     // the list is rebuilt whole: the rows above are new
      return true;
    } catch (e) {
      notice = (e && e.message) || String(e);
      return false;
    } finally {
      loadingOlder = false;
    }
  }

  /* A write, then the pane brought up to date (claunch-u03er). The write's
     answer carries the thread as the daemon now holds it, and the pane draws
     that at once (adopt); the reread after it goes out on its own rather
     than in the page's read batch, whose other reads it otherwise waits for
     -- 0.5-38 s on the live daemon against a 5-252 ms write. */
  async function act(fn) {
    let res;
    try {
      notice = "";
      res = await fn();
    } catch (e) {
      notice = (e && e.message) || String(e);
    }
    wrote += 1;
    if (res && res.thread) adopt(res.thread);
    await load(false, true);
    if (onChange) onChange();
  }

  /* What a write's answer says about the thread, drawn before any read
     confirms it. Only the fields a write moves; the reread that follows
     replaces the whole row. act() starts that reread at once, and counts
     the write (`wrote`) first, which drops every conversation read sent
     before the write answered (loadThread): such an answer describes the
     thread as it was, and keeping it would put the head back at the next
     redraw (th-931fae m-45166657). */
  const ADOPTED = ["status", "muted", "title", "guests", "updated_at", "typed_seq", "typed_skipped_to"];
  function adopt(t) {
    const patch = (row) => { for (const k of ADOPTED) if (k in t) row[k] = t[k]; };
    for (const row of allThreads(list)) if (row.id === t.id) patch(row);
    if (convo && convo.id === t.id) patch(convo.thread);
    render();
  }

  /* One post per target at a time: a double click (or Enter pressed twice)
     before the first answer would otherwise open two threads or send the
     message twice (claunch-7xp0f). The button shows it as disabled. */
  async function once(key, fn) {
    if (inflight.has(key)) return;
    inflight.add(key);
    paintBriefButtons();
    render();
    try {
      await fn();
    } finally {
      inflight.delete(key);
      // In place, not by a render: the invite box still holds the focus,
      // and render() leaves the guests row alone while a field in it is
      // typing -- which kept the button at 초대 중… / 저장 중… until the
      // focus left (claunch-w5i49). Same shape as fillPresetSelect.
      paintBriefButtons();
      render();
    }
  }

  /* The buttons that show a role write as out: the invite box's 초대 (key
     INVITE) and each guest chip editor's 역할 저장 (key `<tid>\0<guest>`).
     Repainted in place, so the state moves whether or not a redraw is
     allowed right now (claunch-w5i49). */
  function paintBriefButtons() {
    if (!host || !host.querySelectorAll) return;
    const go = host.querySelector(".th-invite-go");
    if (go) {
      const busy = inflight.has(INVITE);
      const want = busy ? "초대 중…" : "초대";
      if (go.textContent !== want) go.textContent = want;
      go.disabled = busy;
    }
    for (const save of host.querySelectorAll(".th-brief-save")) {
      const key = (save.dataset && save.dataset.key) || "";
      const busy = !!key && inflight.has(key);
      const want = busy ? "저장 중…" : "역할 저장";
      if (save.textContent !== want) save.textContent = want;
      save.disabled = busy;
    }
  }

  /* What the post's answer says about the message reaching the terminal.
     delivered=true only means the session accepted it; `hold` names what
     is keeping it out of the terminal right now (claunch-a41i5), and
     without saying so a held message looks like a lost one. `who` is the
     session the thread belongs to (the all-threads page posts too).
     A name the thread does not have (@s9 of another conversation) reaches
     nobody: the daemon returns it in `unknown_mentions` (claunch-p9wes.1.1),
     and the message that named only such names is typed into no session. */
  function deliveryNotice(res, who = name) {
    if ((res.unknown_mentions || []).length) {
      const names = res.unknown_mentions.map((n) => "@" + n).join(", ");
      return `${names} — 이 쓰레드의 참여자가 아니라 그 세션에는 전달하지 않았습니다. 메시지는 쓰레드에 남았습니다.`;
    }
    // A message its mentions routed to guests alone has no owner `hold`; a
    // guest that cannot take it yet says so here (claunch-p9wes.1.1).
    const guestHolds = Object.entries(res.guests_hold || {});
    if (guestHolds.length) {
      return guestHolds.map(([n, why]) => deliveryNotice({ hold: why }, "@" + n + " ")).join(" ");
    }
    if (res.delivered === false) return `${who} 세션에 전달하지 못했습니다. 메시지는 쓰레드에 남았습니다.`;
    if (res.hold === "exited-unqueued") return `${who} 세션이 종료 상태인데 전달 대기열에도 들어가지 못했습니다. 다시 보내기를 시도해 주세요. 메시지는 쓰레드에 남아 있습니다.`;
    if (res.hold === "exited") return `${who} 세션이 종료 상태라 전달을 보류했습니다. 세션을 다시 시작(respawn/restore)하면 그때 전달됩니다. 메시지는 쓰레드에 남아 있습니다.`;
    if (res.hold === "draft") return `${who} 터미널 입력창에 보내지 않은 입력이 있어 전달 대기 중입니다. 그 입력을 보내거나(Enter) 지우면(Ctrl-C) 이어서 전달됩니다.`;
    if (res.hold === "typing") return `${who} 터미널에 키보드 입력이 이어지고 있어 전달 대기 중입니다. 입력이 멈추면 전달됩니다.`;
    if (res.hold === "asleep") return `${who} 세션을 깨우는 중입니다. 깨어나면 전달됩니다.`;
    return "";
  }

  /* The hold a post answers with is a snapshot at accept time (claunch-a41i5),
     so a session that wakes and takes the message left the note standing for
     ever (claunch-pb2gk). A hold that came from the post is kept against the
     session instead, and syncHoldNote follows the live `hold` the list read
     carries. Anything else the answer says (a lost message, a name with no
     participant) stays the one-time notice it was. */
  function showDelivery(res, who = name) {
    const text = deliveryNotice(res, who);
    const live = res && res.hold;
    if (!text || !live || (res.unknown_mentions || []).length || Object.keys(res.guests_hold || {}).length) {
      notice = text;
      holdNote = null;
      return;
    }
    notice = "";
    holdNote = {kind: live, who, text};
  }

  function holdText(h) {
    return h.extra ? `${h.extra} ${h.text}`.trim() : h.text;
  }

  function syncHoldNote(doc) {
    if (!holdNote || !doc || !("hold" in doc)) return;   // an older daemon: leave it as the post said
    const live = doc.hold || null;
    if (live === holdNote.kind) return;
    // A message the queue could not take says so in its own words, and no
    // live hold can repeat that: resuming a session does not deliver it
    // (claunch-pb2gk.2). Kept until a new send replaces the note, so the
    // "send it again" instruction outlives the resume that hid it.
    if (holdNote.kind === "exited-unqueued") return;
    holdNote = live
      ? {kind: live, who: holdNote.who, text: deliveryNotice({hold: live}, holdNote.who)}
      : null;
  }

  function send(tid, text, askQa = false) {
    if (inflight.has(tid)) return undefined;
    // The composer empties now, before the answer: what was sent shows as a
    // pending bubble, so nothing is left in the box to send a second time.
    // Attached images stay attached until the post is in: a failure keeps
    // them for the next try.
    drafts.delete(tid);
    const pics = (attached.get(tid) || []).filter((a) => !a.isFile).map((a) => a.src);
    const docs = (attached.get(tid) || []).filter((a) => a.isFile).map((a) => ({name: a.file.name, bytes: a.file.size}));
    // The last seq the client holds: a message after it with this body is
    // this post coming back (settleDrafts).
    const base = convo && convo.id === tid && convo.messages.length
      ? convo.messages[convo.messages.length - 1].seq : 0;
    pending.set(tid, {text, images: pics, files: docs, base});
    // Written down before the request: a reload from here until the answer
    // still shows the message (restoreDrafts).
    cacheDraft(tid, {text, files: docs, imageCount: pics.length, at: Date.now(), base});
    const replyTo = replying.get(tid);
    return once(tid, () => act(async () => {
      const body = {text};
      if (askQa) body.ask_qa = true;
      if (replyTo) body.reply_to = replyTo.id;
      let res;
      try {
        await stageAll(tid, body);
        res = await request(`/api/threads/${encodeURIComponent(tid)}/messages`, body);
      } catch (e) {
        pending.set(tid, {text, images: pics, files: docs, base, failed: (e && e.message) || String(e)});
        // The answer was a refusal: the message is not on its way, and the
        // bubble plus the composer hold it here. A cache entry would show it
        // as still going out after a reload.
        uncacheDraft(tid);
        if (!(drafts.get(tid) || "").trim()) drafts.set(tid, text);
        throw e;
      }
      pending.delete(tid);
      uncacheDraft(tid);   // the daemon answered: the message is its own now
      dropAttached(tid);
      if (replyTo) replying.delete(tid);   // the reply is in the thread now
      showDelivery(res);
    }));
  }

  function create(title, text) {
    const run = once("", () => act(async () => {
      const forking = forkOn && !composeQa && !!(forkCap && forkCap.ok);
      const body = {to: name, title};
      if (text) body.text = text;
      if (composeQa) body.qa = composeQa.id;
      // The message this thread starts from: the daemon writes the copy of
      // what it said onto the thread, and both screens draw the box from it.
      if (quotedFrom) body.from = {thread: quotedFrom.thread, message: quotedFrom.id};
      if (forking) {
        body.fork = true;
        body.fork_owner = forkOwner;
      }
      if (muteOn) body.muted = true;
      await stageAll("", body);
      const res = await request("/api/threads", body);
      dropAttached("");
      drafts.delete("");
      drafts.delete("\u0000title");
      composing = false;
      composeQa = null;
      quotedFrom = null;
      forkOn = false;
      forkOwner = "copy";
      muteOn = false;
      if (res.fork && res.fork.session && res.fork.owner !== "origin") {
        // The thread belongs to the copy now: follow it there.
        openFork(res.fork.session, res.thread.id);
        return;
      }
      missing = "";
      current = res.thread.id;
      focusCompose = true;
      showDelivery(res);
      if (res.fork && res.fork.session) {
        // B (claunch-x0q1f): this session keeps the thread, so the pane stays;
        // say who joined it.
        const joined = `사본 ${res.fork.session}이(가) 이 쓰레드에 게스트로 합류했습니다. 조사·리뷰 의견은 쓰레드에 올라옵니다.`;
        if (holdNote) holdNote = {...holdNote, extra: joined};
        else notice = `${joined} ${notice || ""}`.trim();
      }
    }));
    // A refused post leaves the form up (composing is cleared only on
    // success) and the button off, and the render() that would put it back
    // is the one typingIn() skips while the title holds the focus -- which
    // it does from the form's first moment. Repaint the button in place.
    if (run && run.then) run.then(syncForkRow, syncForkRow);
    return run;
  }

  function setStatus(tid, verb) {
    return act(() => request(`/api/threads/${encodeURIComponent(tid)}/${verb}`, {}));
  }

  /* The person's ↻ (claunch-f9q9z.1): ask this thread's session to rewrite
     its topic summary. The daemon types the request into the owner and
     writes no message, so the conversation gains no line and no read
     position moves; the summary itself arrives on the normal list poll --
     `rev` is a hash of what the answer draws (the store stamp, `list_stamp`
     for the fields that leave `updated_at` alone -- muted, the topic
     fields, `agent_read`, guest read positions, nudge state -- the gate
     signatures, the QA links, the remote guest rows and `hold`), so a topic
     change -- a write to the thread -- moves it like any other change, and
     the head is drawn again with the new summary.
     What the answer said (`delivered`, `again`) is held for a moment so the
     head can tell "요청 보냄" from a request the session never took. */
  const topicAskKey = (tid) => `topic-refresh:${tid}`;
  const TOPIC_ASKED_MS = 90000;
  const topicAsked = new Map();
  function refreshTopic(tid) {
    return once(topicAskKey(tid), () => act(async () => {
      const res = await request(`/api/threads/${encodeURIComponent(tid)}/topic-refresh`, {});
      topicAsked.set(tid, {at: Date.now(), delivered: !!(res && res.delivered), again: !!(res && res.again)});
    }));
  }
  /* The line beside the button: what became of the last press, for as long
     as that is news. Empty afterwards -- a refusal is also drawn as a
     notice by act(). */
  function topicAskedText(tid) {
    const held = topicAsked.get(tid);
    if (!held) return "";
    if (Date.now() - held.at > TOPIC_ASKED_MS) { topicAsked.delete(tid); return ""; }
    if (held.again) return "이미 요청했습니다";
    return held.delivered ? "요청 보냄" : "요청을 전달하지 못했습니다";
  }

  /* The person's favorite mark (claunch-8aw16.12). It is kept by this
     daemon under the thread id, so it always goes to the local route --
     a remote guest thread is marked here too -- and never through
     `request`'s remote mapping (the remote-shadow view hides the button). */
  function setFavorite(tid, on) {
    return act(async () => {
      const resp = await api(`/api/threads/${encodeURIComponent(tid)}/${on ? "favorite" : "unfavorite"}`, {
        method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
      });
      if (!resp.ok) {
        const res = await resp.json().catch(() => ({}));
        throw Error(res.error || `HTTP ${resp.status}`);
      }
    });
  }

  /* A user message re-typed into the sessions its mentions name
     (claunch-tpbqz). The pane offers this when the daemon accepted a
     message but the harness never got it -- a hung process or a daemon
     restart between acceptance and typing -- because the post's answer
     said delivered and the loss leaves no other trace. revert is the same
     resend with the message marked "reverted by the user": the words
     already typed somewhere cannot be un-typed, so the mark plus a note in
     the re-sent block (disregard the earlier copy) is the whole revert. */
  function resendMessage(tid, seq, revert = false) {
    const key = `${revert ? "revert" : "resend"}:${tid}:${seq}`;
    return once(key, () => act(async () => {
      const res = await request(`/api/threads/${encodeURIComponent(tid)}/messages/${seq}/${revert ? "revert" : "resend"}`, {});
      notice = (revert ? "메시지를 revert했습니다 — 이전 전달분은 무시하라고 안내하고 다시 보냈습니다. "
                       : "메시지를 다시 보냈습니다. ")
        + (deliveryNotice(res) || "");
      convo = null;            // the resend/revert marks landed on the entry
      convoCache.delete(tid);
      forgetConvo(tid);   // the kept copy predates this change to the entry
    }));
  }

  const RENAME = "\u0000rename";   // drafts key of the title being edited
  const INVITE = "\u0000invite";   // drafts key of the guest being invited
  // The guest's first request, as typed in the invite box (claunch-8aw16.13):
  // posted as a message naming the guest once it is seated.
  const requestDrafts = new Map();

  function invite(tid, guest, owner = "") {
    if (!guest) { inviting = ""; drafts.delete(INVITE); briefDrafts.delete(INVITE); render(); return undefined; }
    // The box lets go of the focus, so the redraw after the answer is not
    // held back for a box that is still being typed in.
    if (typeof document !== "undefined" && document.activeElement && document.activeElement.blur) document.activeElement.blur();
    // The role written in the box (claunch-c6uni); none is the reviewer role.
    const role = briefBody(briefDrafts.get(INVITE), owner);
    // The first request (claunch-8aw16.13): empty sends nothing and the
    // invite behaves as before.
    const ask = (requestDrafts.get(INVITE) || "").trim();
    return once(INVITE, () => act(async () => {
      const res = await request(`/api/threads/${encodeURIComponent(tid)}/guests`,
                                {guest, ...role, ...(ask ? {first_request: ask} : {})});
      if (inviting === tid) {
        inviting = ""; drafts.delete(INVITE); briefDrafts.delete(INVITE); requestDrafts.delete(INVITE);
      }
      // The first request is not posted for an invite that seats nobody, and
      // the person is told that here rather than left to wonder
      // (claunch-8aw16.13).
      notice = res.added === false
        ? (res.first_request_skipped
            ? `${guest}는 이미 이 쓰레드의 게스트입니다. 첫 요청은 보내지 않았습니다.`
            : `${guest}는 이미 이 쓰레드의 게스트입니다.`)
        : deliveryNotice(res, guest);
      return res;
    }));
  }

  /* [["parent"|"child", session], ...] the owner's kin that can still be
     invited: app.js's sessions list (globalThis.threadGuestKin) minus the
     owner and the thread's current guests. Empty when app.js is absent. */
  function kinCandidates(t) {
    const fn = globalThis.threadGuestKin;
    if (!t || !t.session || typeof fn !== "function") return [];
    const kin = fn(t.session) || {};
    const taken = new Set([t.session, ...(t.guests || []).map((g) => g.session)]);
    const out = [];
    if (kin.parent && !taken.has(kin.parent)) { out.push(["parent", kin.parent]); taken.add(kin.parent); }
    for (const c of kin.children || []) {
      if (c && !taken.has(c)) { out.push(["child", c]); taken.add(c); }
    }
    return out;
  }

  /* Rewrite a guest's role (claunch-c6uni): the daemon types the new brief
     into the guest, and into the owner as one block since the person made
     the change. */
  function saveBrief(tid, guest, owner) {
    const key = `${tid}\u0000${guest}`;
    const role = briefBody(briefDrafts.get(key), owner);
    if (typeof document !== "undefined" && document.activeElement && document.activeElement.blur) document.activeElement.blur();
    return once(key, () => act(async () => {
      const res = await request(`/api/threads/${encodeURIComponent(tid)}/guests/${encodeURIComponent(guest)}/brief`, role);
      if (briefing === key) { briefing = ""; briefDrafts.delete(key); }
      notice = res.changed === false ? `${guest}의 역할은 그대로입니다.`
        : res.delivered === false ? `${guest}의 역할을 바꿨지만 그 세션에 알리지 못했습니다. 세션이 다시 열리면 thread_list에서 새 역할을 읽습니다.`
        : `${guest}의 역할을 바꾸고 그 세션에 알렸습니다.`;
      return res;
    }));
  }

  function uninvite(tid, guest) {
    return act(() => request(`/api/threads/${encodeURIComponent(tid)}/guests/${encodeURIComponent(guest)}/remove`, {}));
  }

  function startRename(tid) {
    if (renaming !== tid) drafts.delete(RENAME);
    renaming = tid;
    render();
  }

  function stopRename() {
    renaming = "";
    drafts.delete(RENAME);
    render();
  }

  /* A blank or unchanged title closes the box without a post; a failed post
     keeps the box and what was typed, and the head says why. */
  function rename(tid, title, was) {
    if (!title || title === was) { stopRename(); return undefined; }
    return once(RENAME, () => act(async () => {
      const res = await request(`/api/threads/${encodeURIComponent(tid)}/title`, {title});
      if (renaming === tid) { renaming = ""; drafts.delete(RENAME); }
      return res;
    }));
  }

  /* ---- drawing ---- */

  function typingIn(n) {
    const a = document.activeElement;
    return !!a && !!n && n.contains(a) && (a.tagName === "TEXTAREA" || a.tagName === "INPUT");
  }

  /* The box grows with what is typed, up to a cap, then scrolls.

     A textarea's scrollHeight is its content height, so reading it needs no
     reset first -- except when the box is taller than its text, where it only
     ever reports the box's own height. Writing height:"auto" to clear that
     made the browser recalculate style for the whole document on every
     keystroke (claunch-xi94z.1: 6,880ms over 69 keystrokes, max 302.5ms), so
     the reset is kept for the one case that needs it: the content getting
     shorter. Shorter text is not the only way that happens -- a same-length
     edit can drop a line ("a\nb" typed over as "ab "), which shrinks the
     content without changing the length -- so the line count is tracked
     too (claunch-xi94z.1.1). At the cap more text can only keep the box at
     the cap, so that costs no measurement at all.

     Three corrections keep the box from shrinking and from twitching while
     it is typed into (claunch-762gl):
     - scrollHeight leaves the border out, and the boxes are border-box, so
       the border is added back. Without it the new-thread box (1px border)
       lost 2px on every keystroke until it fit its text.
     - the height the box had before fit() first touched it (its rows) is the
       floor: the box never gets smaller than it was drawn.
     - the content height is rounded to whole lines. Glyphs from a fallback
       font (Korean next to Latin) move the content height by a pixel or two;
       rounded, the box changes only when a line is added or removed.
     The three values are read once per box, on its first fit, while its
     height is still the stylesheet's; typing reads nothing more. */
  const BOX_MAX_H = 220;

  function boxMetrics(box) {
    const total = box.offsetHeight;
    if (!(total > 0)) return null;   // not laid out (hidden pane, harness stub)
    const inner = typeof box.clientHeight === "number" ? box.clientHeight : total;
    const m = {border: Math.max(0, total - inner), floor: total, line: 0, pad: 0};
    const cs = typeof getComputedStyle === "function" ? getComputedStyle(box) : null;
    if (cs) {
      const lh = parseFloat(cs.lineHeight);
      if (lh > 0) m.line = lh;
      m.pad = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
    }
    return m;
  }

  function fit(box) {
    if (!box.style) return;
    if (!box.fitM && (!box.style.height || box.style.height === "auto")) box.fitM = boxMetrics(box);
    const m = box.fitM || {border: 0, floor: 0, line: 0, pad: 0};
    const text = box.value || "";
    const before = box.fittedLen;
    let lines = 1;
    for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) lines++;
    const fewerLines = before != null && lines < box.fittedLines;
    box.fittedLen = text.length;
    box.fittedLines = lines;
    if (box.fittedH === BOX_MAX_H && before != null && text.length >= before && !fewerLines) return;
    // Only a height this function set has to be cleared; a fresh box is already auto.
    const reset = before != null && (text.length < before || fewerLines);
    if (reset) box.style.height = "auto";
    let content = box.scrollHeight || 0;
    if (m.line > 0 && content > m.pad) {
      content = m.pad + Math.max(1, Math.round((content - m.pad) / m.line)) * m.line;
    }
    const h = Math.min(Math.max(Math.ceil(content + m.border), m.floor), BOX_MAX_H);
    if (h === box.fittedH && !reset) return;
    box.fittedH = h;
    box.style.height = `${h}px`;
  }

  function textBox(cls, key, placeholder, onSend, rows = 3) {
    const box = node("textarea", cls);
    box.rows = rows;
    box.placeholder = placeholder;
    box.value = drafts.get(key) || "";
    box.addEventListener("input", () => { drafts.set(key, box.value); fit(box); });
    composers.set(box, key);
    box.addEventListener("keydown", (e) => { if (newlineKey(e)) { e.preventDefault(); breakLine(box, key); } });
    if (onSend) box.addEventListener("keydown", (e) => { if (sendKey(e)) { e.preventDefault(); onSend(); } });
    // A paste carrying images: the images are attached, the text of a mixed
    // paste is left to the browser.
    box.addEventListener("paste", (e) => {
      const files = imageFiles(e.clipboardData);
      if (!files.length) return;
      e.preventDefault();
      attach(key, files);
    });
    return box;
  }

  /* The thumbnails waiting under composer `key`, each with a remove button. */
  function fillStrip(strip) {
    const key = strip.dataset.key;
    const list = attached.get(key) || [];
    strip.replaceChildren();
    strip.hidden = !list.length;
    list.forEach((a, i) => {
      const item = node("span", a.isFile ? "th-attach-item th-attach-file" : "th-attach-item");
      let pic;
      if (a.isFile) {
        pic = node("span", "th-attach-name", `📎 ${a.file.name || "파일"} · ${sizeOf(a.file.size)}`);
      } else {
        pic = node("img");
        pic.src = a.src;
        pic.alt = a.file.name || "첨부 이미지";
      }
      const drop = node("button", "th-attach-drop", "×");
      drop.type = "button";
      drop.title = "첨부 취소";
      drop.addEventListener("click", () => {
        const rest = (attached.get(key) || []).filter((_, j) => j !== i);
        try { URL.revokeObjectURL(a.src); } catch { /* no object URLs here */ }
        if (rest.length) attached.set(key, rest); else attached.delete(key);
        drawStrips();
        render();
      });
      item.append(pic, drop);
      strip.append(item);
    });
  }

  function strip(key) {
    const box = node("div", "th-attach");
    box.dataset.key = key;
    fillStrip(box);
    return box;
  }

  /* Redraw every strip in place: a paste into a focused composer must show
     at once, and the list half is not redrawn while someone types in it. */
  function drawStrips() {
    if (!host || !host.querySelectorAll) return;
    for (const box of host.querySelectorAll(".th-attach")) fillStrip(box);
  }

  /* The 🖼 button and its hidden file input: several images at once. */
  function pickButton(key) {
    const input = node("input");
    input.type = "file";
    input.accept = Object.values(IMAGE_KINDS).join(",");
    input.multiple = true;
    input.hidden = true;
    input.addEventListener("change", () => { attach(key, input.files); input.value = ""; });
    const pick = node("button", "term-btn th-pick", "🖼");
    pick.type = "button";
    pick.title = "이미지 첨부 — 입력창에 붙여넣거나(Ctrl+V) 끌어다 놓아도 됩니다";
    pick.addEventListener("click", () => input.click());
    const fileInput = node("input");
    fileInput.type = "file";
    fileInput.multiple = true;
    fileInput.hidden = true;
    fileInput.addEventListener("change", () => { attach(key, fileInput.files, true); fileInput.value = ""; });
    const filePick = node("button", "term-btn th-pick", "📎");
    filePick.type = "button";
    filePick.title = "파일 첨부(종류 무관, 예: 프로파일링 파일) — 데몬에 30일 보관됩니다";
    filePick.addEventListener("click", () => fileInput.click());
    return [pick, input, filePick, fileInput];
  }

  /* Images dropped anywhere on `area` go to composer `key`. */
  function dropTarget(area, key) {
    area.addEventListener("dragover", (e) => {
      if (!Array.from((e.dataTransfer || {}).types || []).includes("Files")) return;
      e.preventDefault();
      area.classList.add("dragover");
    });
    area.addEventListener("dragleave", () => area.classList.remove("dragover"));
    area.addEventListener("drop", (e) => {
      area.classList.remove("dragover");
      const files = Array.from((e.dataTransfer || {}).files || []);
      if (!files.length) return;
      e.preventDefault();
      attach(key, files);
    });
  }

  /* ---- References inside the panel (claunch-8aw16.7) ----
     A `th-…` or `m-…` reference in a message body is drawn by the page's
     markdown renderer as a link to the all-threads page. Inside this pane
     that destination is wrong: the reader is in one session's conversation,
     and the click took them off it. The two cases the issue names are handled
     here:
       same session  the pane opens that thread, and for `m-…` scrolls to the
                     message, without leaving the page;
       other session a floating window over the pane shows the thread, and
                     its 확대 button goes to the all-threads page with the
                     project in the address (`?project=…`).
     A click the pane cannot place (no host, an unreadable read) keeps the
     link's own navigation -- the page it named is still reachable.

     Closed threads need no branch of their own: the list this pane reads is
     `/api/threads?session=…`, whose `closed` default is 1, so a closed thread
     of this session is in it and takes the same-session path like any other. */
  const THREAD_HREF = /^#\/threads\/tree\/([^/?#]+)(?:\/([^/?#]+))?/;
  let floatWin = null;                 // {tid, mid, loading, error, thread, messages, session, project}
  const projectOf = new Map();         // session -> project, for this page's lifetime

  /* The thread and message a link names, from its `#/threads/tree/…` href. */
  function threadHrefTarget(a) {
    const href = a && typeof a.getAttribute === "function" ? a.getAttribute("href") || "" : "";
    const m = THREAD_HREF.exec(href);
    if (!m) return null;
    let tid = m[1];
    let mid = m[2] || "";
    try { tid = decodeURIComponent(tid); } catch { /* the id as written */ }
    try { if (mid) mid = decodeURIComponent(mid); } catch { /* as written */ }
    return {tid, mid};
  }

  /* A click the reader aimed past the pane: Ctrl/Shift/Alt/Meta is how the
     page has always opened a link in a tab or a window of its own, and the
     pane does not take those (claunch-8aw16.7 rework). */
  function plainClick(e) {
    return !!e && !e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey;
  }

  /* Follow a reference the panel drew: same session in place, else floating. */
  async function followThreadLink(tid, mid) {
    if (!host || !tid) return;
    if (ownThread(tid)) {
      if (mid) await jumpToMessage(tid, mid);
      else select(tid);
      return;
    }
    openThreadFloat(tid, mid);
  }

  function ownThread(tid) {
    return allThreads(list).some((t) => t && t.id === tid);
  }

  /* Show `tid` and scroll to `mid` (the same walk jumpToAsk makes: the
     conversation is read from its end, so an older message is not drawn
     until its page is read). */
  async function jumpToMessage(tid, mid) {
    if (!host || !tid || !mid) return;
    composing = false;
    quotedFrom = null;
    missing = "";
    current = tid;
    convo = cachedConvo(tid);
    seenJump = null;
    jumpTo = {tid, mid, seq: 0};
    drawn.main = "";
    render();
    await load();
    const target = jumpTo;
    if (!target || target.tid !== tid) return;
    for (let i = 0; i < 20; i++) {
      if (!convo || convo.id !== tid) break;
      if (convo.messages.some((m) => m.id === mid)) break;
      if (!convo.older) break;
      const got = await loadOlder();
      if (!got) break;
      drawn.main = "";
      render();
    }
    if (jumpTo !== target) return;
    jumpTo = null;
    render();
    const hit = bubbleAt(0, mid);
    if (!hit) return;
    if (typeof hit.scrollIntoView === "function") hit.scrollIntoView({block: "center"});
    hit.classList.add("th-jump-hit");
    if (typeof setTimeout === "function") setTimeout(() => hit.classList.remove("th-jump-hit"), 1800);
  }

  /* The all-threads page for a thread (and message), with the project the
     thread's session is filed under. */
  function expandHref(tid, mid, project) {
    let href = "#/threads/tree/" + encodeURIComponent(tid);
    if (mid) href += "/" + encodeURIComponent(mid);
    return href + "?project=" + encodeURIComponent(project || "default");
  }

  /* The project a session is filed under -- the address the expanded page
     carries. Asked once per session; a read that fails leaves "default",
     which is how the daemon spells a record that never named one.
     One session by name, not the whole list: this wants one field of one
     record, and reading `/api/sessions` for it pulled every row through the
     daemon and the browser (claunch-0ephi.9). */
  async function sessionProject(session) {
    if (!session) return "default";
    if (projectOf.has(session)) return projectOf.get(session);
    let project = "default";
    try {
      const resp = await api(`/api/sessions/${encodeURIComponent(session)}`);
      if (resp && resp.ok) {
        const rec = await resp.json().catch(() => ({}));
        project = String((rec && rec.project) || "").trim() || "default";
      }
    } catch { /* the page still opens without it */ }
    projectOf.set(session, project);
    return project;
  }

  /* Another session's thread, in a window over the pane rather than a route:
     the reader keeps the conversation they were in. */
  async function openThreadFloat(tid, mid) {
    floatWin = {tid, mid, loading: true, error: "", thread: null, messages: [], session: "", project: ""};
    drawFloat();
    let doc = null;
    try {
      const resp = await api(`/api/threads/${encodeURIComponent(tid)}?limit=40`);
      doc = await resp.json().catch(() => ({}));
      if (!resp.ok) throw Error(doc.error || `HTTP ${resp.status}`);
    } catch (e) {
      if (!floatWin || floatWin.tid !== tid) return;
      floatWin.loading = false;
      floatWin.error = (e && e.message) || String(e);
      drawFloat();
      return;
    }
    if (!floatWin || floatWin.tid !== tid) return;
    const thread = (doc && doc.thread) || null;
    const session = (thread && thread.session) || "";
    floatWin.loading = false;
    floatWin.thread = thread;
    floatWin.messages = (doc && doc.messages) || [];
    floatWin.session = session;
    floatWin.project = await sessionProject(session);
    drawFloat();
  }

  function closeFloat() {
    floatWin = null;
    drawFloat();
  }

  /* Draw (or take down) the floating window. It hangs off `host`, beside the
     `.th-pane` the rest of the drawing owns, so a poll's redraw of the
     conversation never takes it with it. */
  function drawFloat() {
    if (!host) return;
    let box = host.querySelector(".th-float");
    if (!floatWin) {
      if (box) box.remove();
      return;
    }
    if (!box) {
      box = node("div", "th-float");
      if (box.setAttribute) box.setAttribute("role", "dialog");
      // The window hangs over the pane it was opened from: a host that is not
      // already a positioning context gets one, so the window belongs to the
      // pane's box and not to the page's corner.
      if (host.style && !host.style.position) host.style.position = "relative";
      host.append(box);
    }
    const w = floatWin;
    const thread = w.thread;
    const head = node("div", "th-float-head");
    head.append(node("span", "th-float-title",
                     (thread && thread.title) || ("쓰레드 " + w.tid)));
    if (w.session) head.append(node("span", "th-float-session", w.session));
    const grow = node("a", "th-float-expand", "확대");
    grow.href = expandHref(w.tid, w.mid, w.project || "default");
    grow.title = "이 쓰레드를 전체 쓰레드 페이지에서 엽니다";
    const shut = node("button", "term-btn th-float-close", "닫기");
    shut.type = "button";
    shut.addEventListener("click", closeFloat);
    head.append(grow, shut);
    const body = node("div", "th-float-body");
    if (w.loading) body.append(skeletonBubbles("대화를 불러오는 중…", "th-skel-float"));
    else if (w.error) body.append(node("p", "wf-warning", w.error));
    else if (!w.messages.length) body.append(node("p", "wf-note", "메시지가 없습니다."));
    else {
      for (const m of w.messages) {
        const row = node("div", "th-msg th-float-msg");
        if (m.id && row.setAttribute) row.setAttribute("data-mid", m.id);
        if (w.mid && m.id === w.mid) row.classList.add("th-jump-hit");
        const meta = node("div", "th-msg-meta");
        meta.append(node("span", "th-msg-who", speaker(m, w.session)),
                    node("span", "th-msg-at", stamp(m.at)));
        row.append(meta, bodyOf(m.body, w.tid));
        body.append(row);
      }
    }
    box.replaceChildren(head, body);
  }

  /* A message body: markdown for both authors when the renderer is on the
     page, plain text otherwise. A `th-…`/`m-…` link the renderer drew is
     followed by the pane (above) instead of the browser. */
  function bodyOf(text, thread) {
    const body = node("div", "th-msg-body");
    if (typeof globalThis.mdInto === "function") {
      body.classList.add("md");
      globalThis.mdInto(body, text, thread ? {thread} : undefined);
    } else {
      body.classList.add("plain");
      body.textContent = text;
    }
    if (typeof body.addEventListener === "function") {
      body.addEventListener("click", (e) => {
        if (!plainClick(e)) return;
        const a = e && e.target && e.target.closest ? e.target.closest("a[href]") : null;
        const target = a ? threadHrefTarget(a) : null;
        if (!target) return;
        if (typeof e.preventDefault === "function") e.preventDefault();
        followThreadLink(target.tid, target.mid);
      });
    }
    return body;
  }

  /* A message's images as thumbnails, each a link to the full picture. */
  function picturesOf(srcs) {
    const box = node("div", "th-images");
    for (const src of srcs) {
      const link = node("a", "th-image");
      link.href = src;
      link.target = "_blank";
      link.rel = "noopener";
      const pic = node("img");
      pic.src = src;
      pic.alt = "첨부 이미지";
      pic.loading = "lazy";
      link.append(pic);
      box.append(link);
    }
    return box;
  }

  /* A message's files as download links; an expired one is named only. */
  function filesOf(tid, files) {
    const box = node("div", "th-files");
    for (const f of files) {
      const label = `📎 ${f.name} · ${sizeOf(f.bytes)}`;
      if (f.expired || !tid || !f.id) {
        box.append(node("span", "th-file th-file-expired", f.expired ? `${label} · 만료됨` : label));
        continue;
      }
      const link = node("a", "th-file", label);
      link.href = fileSrc(tid, f);
      link.download = f.name;
      box.append(link);
    }
    return box;
  }

  /* The hover actions and flag of one stored message (claunch-tpbqz).
     A user message can be resent (re-typed into the sessions its mentions
     name) and reverted (the same resend with the message marked reverted);
     a reverted message shows its mark, a resent one the count. Anything
     not the user's has neither: nobody is typed into a session for it. */
  function msgFlag(m) {
    const d = m.data || {};
    if (d.reverted_at) return "reverted";
    const n = (d.resent_at || []).length;
    return n ? `재전송 ${n}회` : "";
  }

  /* Reply targets (claunch-vkkmp): the message the composer is answering, per
     thread. `thread_reply`'s counterpart in the pane -- a message sent with
     `reply_to` quotes the message it answers, and a reply that names no
     session is delivered to that message's author. */
  const replying = new Map();   // tid -> {id, who, excerpt}

  function excerptOf(m) {
    const line = (m && typeof m.body === "string" ? m.body : "").split("\n").map((s) => s.trim()).find(Boolean);
    return line ? (line.length > 90 ? line.slice(0, 89) + "…" : line) : "";
  }

  function quoteOf(reply) {
    const box = node("div", "th-quote");
    box.append(node("span", "th-quote-id", reply.id || ""));
    box.append(node("span", "th-quote-who", (reply.who || "") + (reply.who ? " · " : "")));
    box.append(node("span", "th-quote-text", reply.excerpt || "(내용 미리보기 없음)"));
    if (reply.seq) {
      const go = node("button", "th-quote-go", "원문");
      go.type = "button";
      go.title = "이 메시지로 이동";
      go.addEventListener("click", () => {
        const el = host && host.querySelector(`.th-msg[data-mid="${reply.id}"]`);
        if (el && el.scrollIntoView) el.scrollIntoView({block: "center"});
      });
      box.append(go);
    }
    return box;
  }

  function whoOf(m, t) {
    if (m.author === "guest") return m.guest || "게스트";
    return m.author === "agent" ? (t && t.session) || name : "나";
  }

  /* What a stored message contributes to its bubble: its id (always) and,
     for a reply, the message it answers -- resolved here when the read
     carried it, else named by id alone. */
  function msgExtra(t, m) {
    // The entry's own seq rides along so a jump (an ask card's click,
    // claunch-6djkn) can find the bubble even before the daemon gives it an
    // id; `data-mid` stays the message's name for replies.
    const extra = {id: m.id || "", seq: m.seq};
    if (m.embed_cards && m.embed_cards.length) extra.cards = m.embed_cards;
    const work = workOf(m);
    if (work) extra.work = work;
    const shell = shellOf(m);
    if (shell) extra.shell = shell;
    const link = linkOf(m);
    if (link) extra.link = link;
    if (m.reply_to) {
      const origin = m.reply_to_message
        || (convo && convo.messages || []).find((x) => x.id === m.reply_to);
      extra.reply = {
        id: m.reply_to,
        seq: origin ? origin.seq : null,
        who: origin ? whoOf(origin, t) : "",
        excerpt: origin ? excerptOf(origin) : "",
      };
    }
    return extra;
  }

  function replyButton(tid, m, t) {
    const b = node("button", "th-act th-act-reply", "답장");
    b.type = "button";
    b.title = "이 메시지에 답장합니다 — 보내는 메시지가 이 메시지를 인용하고, 멘션이 없으면 이 메시지 작성자에게 전달됩니다.";
    b.addEventListener("click", () => {
      replying.set(tid, {id: m.id, who: whoOf(m, t), excerpt: excerptOf(m)});
      render();
    });
    return b;
  }

  /* The message thread `t` was started from, as the daemon wrote it onto the
     thread (claunch-vkkmp.1.1.1). The same `.th-quote` box a reply draws, so
     a reader sees one shape for "this came from there". Its 「원문」 opens the
     source thread on the all-threads page, where that message is. */
  function quoteBox(t) {
    const q = t && t.quote;
    if (!q || !q.id) return null;
    const box = node("div", "th-quote th-quote-from");
    box.append(node("span", "th-quote-label", "이 메시지에서 시작됨"));
    box.append(node("span", "th-quote-id", q.id));
    if (q.who) box.append(node("span", "th-quote-who", `${q.who} · `));
    box.append(node("span", "th-quote-text", q.text || "(내용 미리보기 없음)"));
    if (q.thread) {
      const go = node("a", "th-quote-go", "원문 쓰레드");
      go.href = "#/threads/tree/" + encodeURIComponent(q.thread);
      go.title = "이 메시지가 있는 쓰레드로 이동";
      // The same rule as a reference in a message body (claunch-8aw16.7):
      // this session's thread opens here, another session's floats over it.
      go.addEventListener("click", (e) => {
        if (!plainClick(e)) return;
        if (typeof e.preventDefault === "function") e.preventDefault();
        followThreadLink(q.thread, "");
      });
      box.append(go);
    }
    return box;
  }

  /* Start a new thread from this message (claunch-vkkmp.1.1.1). It opens the
     form about the message and stops there: nothing is posted until the user
     presses 시작, which is what keeps a stray click from writing a thread. */
  function quoteButton(tid, m, t) {
    const b = node("button", "th-act th-act-quote", "인용해서 새 쓰레드로 시작");
    b.type = "button";
    b.title = "이 메시지를 인용해 새 쓰레드를 시작합니다 — 새 쓰레드 폼이 열릴 뿐이고, 실제 생성은 「시작」을 누를 때 일어납니다.";
    b.addEventListener("click", () => {
      openQuoteForm({thread: tid, id: m.id, who: whoOf(m, t), excerpt: excerptOf(m), session: name});
    });
    return b;
  }

  /* The new-thread form, about `quote` ({thread, id, who, excerpt}). */
  function openQuoteForm(quote) {
    if (!host || !quote || !quote.thread || !quote.id) return false;
    composing = true;
    composeQa = null;      // one subject per form: the quote took the slot
    quotedFrom = {thread: quote.thread, id: quote.id, who: quote.who || "", excerpt: quote.excerpt || ""};
    forkOn = false;
    forkOwner = "copy";
    loadForkCap();
    drawn.side = "";
    render();
    return true;
  }

  function msgActions(tid, m) {
    if (m.author !== "user") return [];
    const again = node("button", "th-act th-act-resend", "재전송");
    again.type = "button";
    again.title = "이 메시지를 세션에 다시 전달합니다 — daemon에 도착했으나 하네스에 전달되지 못해 유실된 경우에 쓰세요.";
    again.disabled = inflight.has(`resend:${tid}:${m.seq}`);
    again.addEventListener("click", () => resendMessage(tid, m.seq));
    const back = node("button", "th-act th-act-revert", "revert");
    back.type = "button";
    back.title = "이 메시지를 revert합니다 — 삭제 대신 「사용자가 revert함」을 기록하고, 이전 전달분은 무시하라고 안내해 다시 보냈습니다.";
    back.disabled = !!((m.data || {}).reverted_at) || inflight.has(`revert:${tid}:${m.seq}`);
    back.addEventListener("click", () => resendMessage(tid, m.seq, true));
    return [again, back];
  }

  /* One guest's mark (`tag` from guestTags): the number first, so the eye
     can follow one guest down the conversation without reading names. */
  function guestMark(tag) {
    if (!tag) return null;
    const mark = node("span", `th-guest-mark ${tag.cls}`, String(tag.n));
    mark.title = `게스트 ${tag.n} · ${tag.name}`;
    return mark;
  }

  /* An embedded message (claunch-8aw16.10): the card a stored reference
     resolves to on the read. The user chose a live reference over a snapshot,
     so the text here is the original's as it stands now; the expanded card
     says so and a deleted one says that too. A card that cannot be resolved
     -- another daemon's thread (title and session only) or a reference whose
     original is gone -- still carries the link to its place (사용자 지시:
     「실패하는 경우에도 이동 가능한 링크는 만들어줘」). The link goes through
     the same rules as a body reference (claunch-8aw16.7): a thread of this
     pane's session opens in place, another one floats; on the threads page
     the anchor's address does the work. */
  function embedCards(cards, tid, mid) {
    const box = node("div", "th-embeds");
    (cards || []).forEach((c, i) => {
      const kind = cardKindOf(c);
      if (kind) { box.append(kind(c, {tid, mid: mid || "", index: i})); return; }
      const plan = c.plan && typeof c.plan === "object" ? c.plan : null;
      const proj = c.session ? projectOf.get(c.session) : "";
      const link = node("a", `th-embed th-embed-${c.status || "ok"}${plan ? " th-embed-plan" : ""}`);
      if (plan) {
        // A plan item (claunch-8aw16.11): the card is the item, and its link
        // is the session page's plan pane on that item. The address does the
        // work on every surface (the pane and the threads page alike), so the
        // click is not intercepted below -- the hash router opens the pane and
        // focuses the item (app.js openSessionPane -> PlanPane.focus).
        link.href = `#/s/${encodeURIComponent(plan.session || "")}`
          + `?pane=plan&item=${encodeURIComponent(plan.item || "")}`
          + (proj ? `&project=${encodeURIComponent(proj)}` : "");
      } else {
        link.href = `#/threads/tree/${c.thread || ""}${c.id ? "/" + c.id : ""}`
          + (proj ? `?project=${encodeURIComponent(proj)}` : "");
      }
      const head = node("div", "th-embed-head");
      const who = [c.session, c.author].filter(Boolean).join(" · ");
      head.append(node("span", "th-embed-who", who || c.thread || "?"));
      if (c.title) head.append(node("span", "th-embed-title", c.title));
      if (plan) {
        // The item's kind and state stand where a message's stamp does
        // (제목·상태·종류, claunch-8aw16.11). A card that could not be
        // resolved has neither, and shows only the session it names.
        const chip = [planKindLabel(c.kind), planStateLabel(c.kind, c.state)].filter(Boolean).join(" · ");
        if (chip) head.append(node("span", "th-embed-at", chip));
      } else if (c.at) {
        head.append(node("span", "th-embed-at", stamp(c.at)));
      }
      link.append(head);
      if (c.status === "ok") {
        link.append(node("div", "th-embed-body", (plan ? c.detail : c.excerpt) || ""));
        link.title = plan ? "인용한 계획 항목 — 클릭하면 그 항목으로 갑니다" : "인용한 메시지 — 클릭하면 원문으로 갑니다";
      } else if (c.status === "remote") {
        link.append(node("div", "th-embed-body", "다른 데몬의 쓰레드입니다 — 제목만 보입니다."));
        link.title = "클릭하면 원문 자리로 갑니다";
      } else if (plan) {
        link.append(node("div", "th-embed-body", "계획 항목을 찾을 수 없습니다 — 세션만 보입니다."));
        link.title = "클릭하면 그 세션의 계획 패널로 갑니다";
      } else {
        link.append(node("div", "th-embed-body", "원문을 찾을 수 없습니다."));
        link.title = "클릭하면 그 자리로 갑니다";
      }
      if (!plan && typeof link.addEventListener === "function") {
        link.addEventListener("click", (e) => {
          if (!plainClick(e) || !host) return;   // the threads page: the address does it
          if (typeof e.preventDefault === "function") e.preventDefault();
          followThreadLink(c.thread || tid, c.id || "");
        });
      }
      box.append(link);
    });
    return box;
  }

  /* Card kinds beyond the built-in message and plan cards (claunch-gi2ru).
     The daemon declares each kind in thread_cards.py and a card names its
     kind by its top-level key (`gds6: {...}`), the way a plan card is told
     from a message card by `plan` -- a card's `kind` field is a plan item's
     own kind, so it is not the discriminator. A renderer here is registered
     under the same name; a card no renderer claims is drawn as a message. */
  const CARD_KINDS = {};
  function registerCardKind(name, render) { CARD_KINDS[name] = render; }
  function cardKindOf(c) {
    for (const name of Object.keys(CARD_KINDS)) {
      if (c && c[name] && typeof c[name] === "object") return CARD_KINDS[name];
    }
    return null;
  }

  /* A card action goes to the daemon as the person (the dashboard's
     cookie); an agent cannot press it (403). The pane's `api` is the
     page's fetch wrapper when mounted; the history page may draw cards
     without mounting the pane, so plain fetch stands in there. */
  async function cardAction(where, body) {
    const path = `/api/threads/${encodeURIComponent(where.tid)}/messages/`
      + `${encodeURIComponent(where.mid)}/cards/${where.index}`;
    const opts = {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
    const resp = api ? await api(path, opts) : await fetch(path, {...opts, credentials: "same-origin"});
    const doc = await resp.json().catch(() => ({}));
    return {status: resp.status, doc};
  }

  /* A gds6 design decision (claunch-gi2ru): the question, its options and
     the recommended one as gds6 holds them at the read, and the pick
     recorded there. Pressing an option records the pick at gds6 (the
     confirmation stays on the gds6 delivery tab), and the card is redrawn
     from the answer: the new pick, a round that moved on (409), or the
     reason gds6 refused. A closed decision draws its options without
     buttons. A card gds6 could not answer says why and keeps its link.

     The card reads top to bottom (claunch-sohgx): a head (the kind, the
     state as a chip, the round, the link to gds6), the question on its own
     line, the rationale as secondary text, one row per option, then what
     was recorded. An option row is one block -- its label, its marks as
     badges (권장 / 선택됨 / 확정) and its consequence under them -- and an
     open decision makes the whole row the button. The button's accessible
     name is the label alone (aria-labelledby), so a screen reader does not
     read the consequence as part of the name; the consequence is its
     description (aria-describedby). A closed or confirmed decision draws
     the same rows without a button. While a pick is on its way every row
     button is disabled and the pressed one is aria-busy; a failure gives
     them back. */
  const GDS6_STATE_LABEL = {open: "답 대기", answered: "확정됨", closed: "닫힘", proposing: "제안 대기"};
  let gds6Seq = 0;
  // An option as a person reads it: its label, or its id when it has none
  // (or is not among the options any more).
  function optionLabel(options, id) {
    const o = (options || []).find((x) => x.id === id);
    return o && o.label ? o.label : id;
  }
  function gds6Card(c, where) {
    const g = c.gds6 || {};
    const card = node("div", `th-embed th-embed-gds6 th-embed-${c.status || "ok"}`);
    card.dataset.gds6 = `${g.ws || ""}/${g.run || ""}/${g.key || ""}`;
    const head = node("div", "th-embed-head th-gds6-head");
    head.append(node("span", "th-embed-who th-gds6-kind", "gds6 설계 결정"));
    if (c.status === "ok") {
      const label = GDS6_STATE_LABEL[c.state] || c.state || "";
      if (label) {
        const chip = node("span", "th-gds6-state", label);
        chip.dataset.state = c.state || "";
        head.append(chip);
      }
      if (c.round !== undefined && c.round !== null) head.append(node("span", "th-gds6-round", `회차 ${c.round}`));
    } else {
      head.append(node("span", "th-embed-title", `${g.run || ""} / ${g.key || ""}`));
    }
    if (c.link) {
      const a = node("a", "th-embed-link th-gds6-link", "gds6에서 열기 ↗");
      a.href = c.link;
      a.setAttribute("target", "_blank");
      a.setAttribute("rel", "noopener");
      head.append(a);
    }
    card.append(head);
    if (c.status !== "ok") {
      // A failed card names its question when the read carries one (the
      // daemon's failed_card does not today, so the head's run/key stays).
      if (c.question) card.append(node("div", "th-gds6-question", c.question));
      const lead = c.status === "remote" ? "gds6가 지금 답하지 않습니다" : "gds6 결정을 읽지 못했습니다";
      card.append(node("div", "th-embed-body", c.why ? `${lead}: ${c.why}` : `${lead}.`));
      card.title = "링크가 있으면 gds6 배달 화면으로 갑니다";
      return card;
    }
    if (c.question) card.append(node("div", "th-gds6-question", c.question));
    if (c.rationale) card.append(node("div", "th-gds6-rationale", c.rationale));
    if (c.state === "proposing") {
      card.append(node("div", "th-gds6-rationale", "gds6가 아직 선택지를 제안하지 않았습니다."));
      return card;
    }
    const picked = c.pick && c.pick.option ? c.pick : null;
    const chosen = c.chosen && c.chosen.option ? c.chosen : null;
    // A confirmed (answered) or closed decision takes no pick: gds6 answers
    // 409 for both, so the card draws no buttons for them.
    const closed = c.state === "closed" || c.state === "answered";
    const opts = node("div", "th-gds6-options");
    const note = node("div", "th-gds6-result");
    const buttons = [];
    const labelOf = (id) => optionLabel(c.options, id);
    let busy = false;
    for (const o of c.options || []) {
      const row = node("div", "th-gds6-option");
      const marks = [];
      if (o.id === c.recommended) marks.push(["권장", "recommended"]);
      if (picked && o.id === picked.option) marks.push(["선택됨", "picked"]);
      if (chosen && o.id === chosen.option) marks.push(["확정", "chosen"]);
      for (const [, cls] of marks) row.classList.add(`th-gds6-${cls}`);
      const seq = ++gds6Seq;
      const line = node("span", "th-gds6-line");
      line.append(node("span", "th-gds6-mark"));
      const label = node("span", "th-gds6-label", o.label || o.id);
      label.id = `th-gds6-l${seq}`;
      line.append(label);
      for (const [text, cls] of marks) line.append(node("span", `th-gds6-badge th-gds6-badge-${cls}`, text));
      const desc = o.consequence ? node("span", "th-gds6-desc", o.consequence) : null;
      if (desc) desc.id = `th-gds6-d${seq}`;
      if (closed || !where.mid) {
        const body = node("div", "th-gds6-static");
        body.append(line);
        if (desc) body.append(desc);
        row.append(body);
      } else {
        const b = node("button", "th-gds6-pick");
        b.type = "button";
        b.dataset.option = o.id;
        b.setAttribute("aria-labelledby", label.id);
        if (desc) b.setAttribute("aria-describedby", desc.id);
        b.append(line);
        if (desc) b.append(desc);
        buttons.push(b);
        b.addEventListener("click", async (e) => {
          if (e && typeof e.stopPropagation === "function") e.stopPropagation();
          if (busy) return;
          busy = true;
          for (const x of buttons) x.disabled = true;
          b.setAttribute("aria-busy", "true");
          opts.classList.add("th-gds6-busy");
          note.classList.remove("th-gds6-result-err");
          note.textContent = "gds6에 기록하는 중…";
          let res;
          try {
            res = await cardAction(where, {action: "pick", option: o.id, round: c.round});
          } catch (err) {
            res = {status: 0, doc: {error: String(err && err.message || err)}};
          }
          const doc = res.doc || {};
          if (doc.card && doc.card.gds6) {
            const fresh = gds6Card(doc.card, where);
            const msg = res.status === 200 ? `기록했습니다: ${o.label || o.id}`
              + (doc.previous && doc.previous.option ? ` (이전 선택 ${optionLabel(doc.card.options, doc.previous.option)}을 바꿈)` : "")
              : res.status === 409 ? (doc.state === "answered" ? "이미 확정된 결정입니다."
                : doc.state === "closed" ? "닫힌 결정입니다."
                : `회차가 바뀌었습니다 (지금 회차 ${doc.round ?? "없음"}). 다시 고르세요.`)
              : (doc.error || `HTTP ${res.status}`);
            const r = fresh.querySelectorAll(".th-gds6-result")[0];
            if (r) {
              r.textContent = msg;
              if (res.status !== 200) r.classList.add("th-gds6-result-err");
            }
            if (typeof card.replaceWith === "function") card.replaceWith(fresh);
            else { card.replaceChildren(...fresh.children); }
            return;
          }
          note.textContent = res.status === 403 ? "에이전트 세션은 이 카드를 누를 수 없습니다."
            : `기록하지 못했습니다: ${doc.error || `HTTP ${res.status}`}`;
          note.classList.add("th-gds6-result-err");
          for (const x of buttons) x.disabled = false;
          if (typeof b.removeAttribute === "function") b.removeAttribute("aria-busy");
          else b.setAttribute("aria-busy", "false");
          opts.classList.remove("th-gds6-busy");
          busy = false;
        });
        row.append(b);
      }
      opts.append(row);
    }
    card.append(opts);
    const foot = node("div", "th-gds6-foot");
    if (picked) {
      foot.append(node("div", "th-gds6-picked-by",
        `고른 값: ${labelOf(picked.option)}${picked.by ? ` — ${picked.by}` : ""}${picked.at ? ` · ${stamp(picked.at)}` : ""}`));
    }
    if (chosen) foot.append(node("div", "th-gds6-picked-by", `확정: ${labelOf(chosen.option)}${chosen.source ? ` (${chosen.source})` : ""}`));
    if (closed) {
      foot.append(node("div", "th-gds6-closed", c.state === "answered"
        ? "확정된 결정입니다. 바꾸려면 gds6 배달 탭에서 하세요." : "닫힌 결정입니다. 고를 수 없습니다."));
    }
    foot.append(note);
    card.append(foot);
    return card;
  }
  registerCardKind("gds6", gds6Card);

  /* A gds6 stop card (claunch-px83d): the scheduler asked gds6 whether a
     delivery run may be stopped, and the person decides here. The card is
     the decision card's layout -- head, question, reason, one option row,
     what was recorded -- with the evidence the stop will be checked against
     (run, stage, round, scan, commit) and a "되돌릴 수 없음" badge: a stop is
     not revertible. The press is two steps (the first arms the row, the
     second sends) because it cannot be undone. The daemon sends it to gds6
     as the person; a run that moved on since the judgement comes back as a
     new judgement (409 stale) and the card is redrawn from it, a run that
     ended draws no button. */
  const GDS6STOP_STATE = {open: ["확인 대기", "open"], ended: ["이미 끝남", "closed"], stopped: ["중단됨", "answered"]};
  function gds6stopCard(c, where) {
    const g = c.gds6stop || {};
    const ev = c.evidence || {};
    const card = node("div", `th-embed th-embed-gds6 th-embed-gds6stop th-embed-${c.status || "ok"}`);
    card.dataset.gds6stop = `${g.ws || ""}/${g.run || ""}`;
    const head = node("div", "th-embed-head th-gds6-head");
    head.append(node("span", "th-embed-who th-gds6-kind", "gds6 실행 중단"));
    if (c.status === "ok") {
      const [label, tone] = GDS6STOP_STATE[c.state] || [c.state || "", "closed"];
      const chip = node("span", "th-gds6-state", label);
      chip.dataset.state = tone;
      head.append(chip);
      if (ev.round !== undefined && ev.round !== null) head.append(node("span", "th-gds6-round", `회차 ${ev.round}`));
    }
    if (c.link) {
      const a = node("a", "th-embed-link th-gds6-link", "gds6에서 열기 ↗");
      a.href = c.link;
      a.setAttribute("target", "_blank");
      a.setAttribute("rel", "noopener");
      head.append(a);
    }
    card.append(head);
    if (c.question) card.append(node("div", "th-gds6-question", c.question));
    if (c.status !== "ok") {
      const lead = c.status === "remote" ? "gds6가 지금 답하지 않습니다" : "gds6 판정을 읽지 못했습니다";
      card.append(node("div", "th-embed-body", c.why_not ? `${lead}: ${c.why_not}` : `${lead}.`));
      return card;
    }
    if (c.why) card.append(node("div", "th-gds6-rationale", c.why));
    const facts = [`실행 ${g.run || ev.run_id || "?"}`,
                   ev.round_stage ? `${ev.round_stage} 단계` : "",
                   ev.round !== undefined && ev.round !== null ? `${ev.round}회차` : "",
                   ev.scan_id ? `scan ${ev.scan_id}` : "",
                   ev.commit_sha ? `commit ${String(ev.commit_sha).slice(0, 12)}` : ""].filter(Boolean);
    card.append(node("div", "th-gds6-evidence", facts.join(" · ")));
    if (c.state === "open" && c.moved && c.live) {
      const lv = c.live;
      card.append(node("div", "th-gds6-moved",
        `판정 뒤 실행이 바뀌었습니다(지금 ${lv.round_stage || "?"} 단계 ${lv.round ?? "?"}회차). `
        + "누르면 gds6가 새 판정을 돌려주고 카드가 다시 그려집니다."));
    }
    const opts = node("div", "th-gds6-options");
    const row = node("div", "th-gds6-option th-gds6-stop");
    if (c.state === "stopped") row.classList.add("th-gds6-chosen");
    const line = node("span", "th-gds6-line");
    line.append(node("span", "th-gds6-mark"));
    const seq = ++gds6Seq;
    const label = node("span", "th-gds6-label", c.state === "stopped" ? "이 실행을 중단했습니다"
      : c.state === "ended" ? "중단할 실행이 없습니다" : "이 실행을 중단합니다");
    label.id = `th-gds6-l${seq}`;
    line.append(label);
    line.append(node("span", "th-gds6-badge th-gds6-badge-irrev", "되돌릴 수 없음"));
    if (c.state === "stopped") line.append(node("span", "th-gds6-badge th-gds6-badge-chosen", "중단됨"));
    const desc = node("span", "th-gds6-desc", "gds6 배달 실행을 멈춥니다. 멈춘 실행은 다시 열 수 없습니다.");
    desc.id = `th-gds6-d${seq}`;
    const note = node("div", "th-gds6-result");
    if (c.state !== "open" || !where.mid) {
      const body = node("div", "th-gds6-static");
      body.append(line, desc);
      row.append(body);
    } else {
      const b = node("button", "th-gds6-pick");
      b.type = "button";
      b.dataset.action = "stop";
      b.setAttribute("aria-labelledby", label.id);
      b.setAttribute("aria-describedby", desc.id);
      b.append(line, desc);
      let busy = false;
      b.addEventListener("click", async (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        if (busy) return;
        // The first press arms the row; only the second sends.
        if (b.dataset.armed !== "true") {
          b.dataset.armed = "true";
          row.classList.add("th-gds6-armed");
          label.textContent = "한 번 더 누르면 중단합니다";
          note.classList.remove("th-gds6-result-err");
          note.textContent = "되돌릴 수 없습니다. 확인했으면 한 번 더 누르세요.";
          return;
        }
        busy = true;
        b.disabled = true;
        b.setAttribute("aria-busy", "true");
        note.classList.remove("th-gds6-result-err");
        note.textContent = "gds6에 중단을 보내는 중…";
        let res;
        try {
          res = await cardAction(where, {action: "stop"});
        } catch (err) {
          res = {status: 0, doc: {error: String(err && err.message || err)}};
        }
        const doc = res.doc || {};
        if (doc.card && doc.card.gds6stop) {
          const fresh = gds6stopCard(doc.card, where);
          const ok = res.status === 200;
          const msg = ok ? `중단했습니다${doc.answer && doc.answer.action_id ? ` (${doc.answer.action_id})` : ""}.`
            : doc.result === "stale" ? "판정 뒤 실행이 바뀌었습니다. 새 판정을 확인하고 다시 누르세요."
            : doc.result === "ended" ? "이미 끝난 실행입니다."
            : (doc.error || `HTTP ${res.status}`);
          const r = fresh.querySelectorAll(".th-gds6-result")[0];
          if (r) {
            r.textContent = msg;
            if (!ok) r.classList.add("th-gds6-result-err");
          }
          if (typeof card.replaceWith === "function") card.replaceWith(fresh);
          else { card.replaceChildren(...fresh.children); }
          return;
        }
        note.textContent = res.status === 403 ? "에이전트 세션은 이 카드를 누를 수 없습니다."
          : `중단하지 못했습니다: ${doc.error || `HTTP ${res.status}`}`;
        note.classList.add("th-gds6-result-err");
        b.disabled = false;
        if (typeof b.removeAttribute === "function") b.removeAttribute("aria-busy");
        else b.setAttribute("aria-busy", "false");
        busy = false;
      });
      row.append(b);
    }
    opts.append(row);
    card.append(opts);
    const foot = node("div", "th-gds6-foot");
    if (c.state === "stopped") {
      foot.append(node("div", "th-gds6-picked-by",
        `중단: ${c.action_id || ""}${c.person ? ` — ${c.person}` : ""}${c.at ? ` · ${stamp(c.at)}` : ""}`));
    } else if (c.state === "ended") {
      foot.append(node("div", "th-gds6-closed", "이미 끝난 실행입니다. 중단할 것이 없습니다."));
    }
    foot.append(note);
    card.append(foot);
    return card;
  }
  registerCardKind("gds6stop", gds6stopCard);

  /* A plan item's kind and state as the card's chip (claunch-8aw16.11): the
     plan store's own words, so the card says what the pane would say. An
     unknown or absent value draws nothing rather than a guess. */
  const PLAN_KIND_LABEL = {step: "단계", decision: "결정", verify: "사람 확인", followup: "후속 후보", note: "메모"};
  const PLAN_STATE_LABEL = {todo: "예정", doing: "진행 중", done: "완료", skipped: "건너뜀", blocked: "막힘"};
  function planKindLabel(kind) { return PLAN_KIND_LABEL[kind] || ""; }
  function planStateLabel(kind, state) {
    if (kind === "verify") return state === "done" ? "확인됨" : state === "skipped" ? "보류" : "확인 대기";
    if (kind === "followup") return state === "done" ? "처리됨" : "처분 대기";
    return PLAN_STATE_LABEL[state] || "";
  }

  /* A work report (thread_work_report, claunch-z9bx5): the list of work a
     session is watching and the sessions on each item, drawn as one card.
     The message's body carries the same rows as text for readers that draw
     no card, so here the card stands in place of that text and only the
     author's own lead (`lead`) is drawn above it. The rows are the state the
     author saw when it wrote the report: nothing is resolved on the read. An
     issue id links to the board and a session name to its page, so the
     current state is one click away. */
  const WORK_STATE_LABEL = {todo: "예정", doing: "진행 중", review: "리뷰 중", waiting: "대기", blocked: "막힘",
                            landed: "착지됨", done: "완료", stopped: "중단"};
  function workOf(m) {
    const w = m && m.data && m.data.work_report;
    return w && Array.isArray(w.items) && w.items.length ? w : null;
  }
  function workCard(work) {
    const box = node("div", "th-work");
    const head = node("div", "th-work-head");
    head.append(node("span", "th-work-title", work.heading || "작업 현황"),
                node("span", "th-work-count", `${work.items.length}건`));
    box.append(head);
    const list = node("ul", "th-work-items");
    for (const it of work.items) {
      const state = WORK_STATE_LABEL[it.state] ? it.state : "todo";
      const row = node("li", `th-work-item th-work-${state}`);
      const main = node("div", "th-work-main");
      main.append(node("span", `th-work-state th-work-state-${state}`, WORK_STATE_LABEL[state]),
                  node("span", "th-work-what", it.title || ""));
      row.append(main);
      const refs = node("div", "th-work-refs");
      if (it.issue) {
        const a = node("a", "th-work-issue", it.issue);
        a.href = "#/beads/" + encodeURIComponent(it.issue);
        a.title = "이슈 — 클릭하면 보드에서 엽니다";
        refs.append(a);
      }
      for (const s of it.sessions || []) {
        // A session of another daemon (`<session>@<daemon>`) has no page here.
        const remote = String(s).includes("@");
        const a = node(remote ? "span" : "a", "th-work-session", s);
        if (!remote) {
          const proj = projectOf.get(s);
          a.href = "#/s/" + encodeURIComponent(s) + (proj ? `?project=${encodeURIComponent(proj)}` : "");
          a.title = "세션 — 클릭하면 그 세션으로 갑니다";
        }
        refs.append(a);
      }
      if (it.issue || (it.sessions || []).length) row.append(refs);
      if (it.note) row.append(node("div", "th-work-note", it.note));
      list.append(row);
    }
    box.append(list);
    return box;
  }

  /* A gds6 page link card (thread_link_card, claunch-qssy1): one planner
     screen of a gds6 workspace, with the fields the user needs to answer
     without opening it first. The poster wrote only the workspace and a hash
     route; the daemon's read attached `links` -- the screen at every public
     address it is set with (LAN, relays), in that order -- so the card
     never builds a URL itself. With two or more addresses a list offers
     them, and the browser keeps the last choice (LINK_ADDR_KEY, by address
     name). `state` is what gds6 last said about the screen. */
  const LINK_ADDR_KEY = "claunch.threads.linkAddress";
  const LINK_FIELD_LABEL = {scope: "범위", milestone: "마일스톤", worker: "작업자", question: "질문",
                            recommendation: "추천", waiting: "대기 중", decision: "결정"};
  function linkOf(m) {
    const c = m && m.data && m.data.link_card;
    return c && typeof c.workspace === "string" && typeof c.path === "string" ? c : null;
  }
  function linkUrlOk(url) {
    try {
      const u = new URL(String(url));
      return (u.protocol === "https:" || u.protocol === "http:") && !u.username && !u.password;
    } catch (_e) {
      return false;
    }
  }
  function linkAddrPick() {
    try { return localStorage.getItem(LINK_ADDR_KEY) || ""; } catch (_e) { return ""; }
  }
  function linkAddrKeep(name) {
    try { localStorage.setItem(LINK_ADDR_KEY, name); } catch (_e) { /* storage off: not kept */ }
  }
  function linkStateText(st) {
    if (!st || typeof st !== "object") return "";
    if (st.gave_up) return "상태 확인 중단";
    const a = st.answer || {};
    if (st.status === "answered") return "답함" + (a.option || a.label ? `: ${a.label || a.option}` : "");
    if (st.status === "gone") return "사라짐" + (st.reason ? `: ${st.reason}` : "");
    if (st.status === "waiting") return "답 대기";
    return "";
  }
  /* 「다시 확인」 (claunch-qssy1.2): the person asks the daemon to read this
     card's gds6 status now instead of waiting for the clock's next pass.
     The card is redrawn from the answer at once; the thread's own re-read
     shows the same state later. The button stays off while the read is out
     and for LINK_RECHECK_GAP after, the daemon's own limit per card. */
  const LINK_RECHECK_GAP = 10000;
  async function linkRecheck(where) {
    const path = `/api/threads/${encodeURIComponent(where.tid)}/messages/`
      + `${encodeURIComponent(where.mid)}/link-recheck`;
    const opts = {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"};
    const resp = api ? await api(path, opts) : await fetch(path, {...opts, credentials: "same-origin"});
    const doc = await resp.json().catch(() => ({}));
    return {status: resp.status, doc};
  }
  function linkRecheckNote(res) {
    const doc = res.doc || {};
    const at = String(doc.checked_at || new Date().toISOString());
    const hms = (at.match(/T(\d\d:\d\d:\d\d)/) || [])[1] || "";
    if (res.status === 200) {
      if (doc.result === "changed") return {text: `상태가 바뀌었습니다 ${hms}`, err: false};
      if (doc.result === "unknown") return {text: `gds6가 이 화면을 모릅니다 ${hms}`, err: false};
      return {text: `변화 없음 ${hms}`, err: false};
    }
    if (res.status === 403) return {text: "에이전트 세션은 이 카드를 누를 수 없습니다.", err: true};
    return {text: `확인하지 못했습니다: ${doc.error || `HTTP ${res.status}`}`, err: true};
  }
  function linkCard(card, where) {
    const box = node("div", "th-link");
    const head = node("div", "th-link-head");
    head.append(node("span", "th-link-title", card.title || card.path),
                node("span", "th-link-where", `gds6 ${card.workspace}`));
    const stateText = linkStateText(card.state);
    if (stateText) {
      const st = node("span", `th-link-state th-link-state-${(card.state && card.state.status) || "none"}`, stateText);
      head.append(st);
    }
    box.append(head);
    const fields = node("dl", "th-link-fields");
    const scope = [card.scope_id, card.scope_title].filter(Boolean).join(" ");
    const rows = [["scope", scope], ["milestone", card.milestone], ["worker", card.worker],
                  ["question", card.question], ["recommendation", card.recommendation],
                  ["waiting", card.waiting], ["decision", card.decision]];
    for (const [k, v] of rows) {
      if (!v) continue;
      fields.append(node("dt", "th-link-key", LINK_FIELD_LABEL[k]), node("dd", `th-link-val th-link-${k}`, v));
    }
    if (fields.children.length) box.append(fields);
    const links = (Array.isArray(card.links) ? card.links : [])
      .filter((x) => x && typeof x.url === "string" && linkUrlOk(x.url));
    const actions = node("div", "th-link-actions");
    const open = node("a", "th-link-open", "열기");
    open.target = "_blank";
    open.rel = "noopener noreferrer";
    actions.append(open);
    let select = null;
    const point = (i) => {
      const l = links[i];
      open.href = l.url;
      open.title = l.url;
    };
    if (links.length) {
      const kept = linkAddrPick();
      let at = Math.max(0, links.findIndex((x) => x.name === kept));
      if (links.length >= 2) {
        select = node("select", "th-link-addr");
        select.title = "주소 — LAN 또는 릴레이";
        links.forEach((l, i) => {
          const o = node("option", "", l.name || l.url);
          o.value = String(i);
          select.append(o);
        });
        select.value = String(at);
        select.addEventListener("change", () => {
          const i = Number(select.value) || 0;
          point(i);
          linkAddrKeep(links[i].name || "");
        });
        actions.append(select);
      }
      point(at);
    } else {
      open.classList.add("th-link-off");
      actions.append(node("span", "th-link-why", card.why || "열 주소가 없습니다"));
    }
    if (where && where.tid && where.mid) {
      const again = node("button", "th-link-recheck", "다시 확인");
      again.type = "button";
      again.title = "gds6에서 이 카드의 상태를 지금 다시 읽습니다";
      const note = node("span", "th-link-note", "");
      again.addEventListener("click", async () => {
        if (again.disabled) return;
        again.disabled = true;
        again.setAttribute("aria-busy", "true");
        note.classList.remove("th-link-note-err");
        note.textContent = "확인하는 중…";
        let res;
        try {
          res = await linkRecheck(where);
        } catch (err) {
          res = {status: 0, doc: {error: String(err && err.message || err)}};
        }
        const said = linkRecheckNote(res);
        const doc = res.doc || {};
        const wait = res.status === 429 && doc.retry_after ? Number(doc.retry_after) * 1000 : LINK_RECHECK_GAP;
        if (res.status === 200 && linkOf({data: {link_card: doc.card}})) {
          const fresh = linkCard(doc.card, where);
          const b = fresh.querySelectorAll(".th-link-recheck")[0];
          const n = fresh.querySelectorAll(".th-link-note")[0];
          if (n) n.textContent = said.text;
          if (b) {
            b.disabled = true;
            setTimeout(() => { b.disabled = false; }, wait);
          }
          if (typeof box.replaceWith === "function") box.replaceWith(fresh);
          else box.replaceChildren(...fresh.children);
          return;
        }
        note.textContent = said.text;
        if (said.err) note.classList.add("th-link-note-err");
        if (typeof again.removeAttribute === "function") again.removeAttribute("aria-busy");
        else again.setAttribute("aria-busy", "false");
        setTimeout(() => { again.disabled = false; }, res.status === 403 ? 0 : wait);
      });
      actions.append(again, note);
    }
    box.append(actions);
    box.append(node("div", "th-link-path", `/w/${card.workspace}/plane/${card.path}`));
    return box;
  }

  /* A shell request (thread_shell_request, claunch-ontps): input a session
     proposed for its own shell, posted here so the user sees it where they
     read the session. The input and reason are the daemon's proposal record,
     copied when the message was posted; whether it still waits is read from
     the shell's queue when the card is drawn, so a proposal decided in the
     cli pane reads as decided here too. Accept and reject are the same
     user requests the cli pane makes (cli-pane.js decide); only they type
     the input into the shell.

     A proposal can make the shell's record before any child runs: the child
     starts with the cli pane's first viewer, and the daemon refuses an
     accept until then (409). So the card also reads the shell's status and,
     while no child runs, keeps accept disabled and says to open the cli pane
     first. It reads both again every SHELL_RECHECK ms while the proposal
     waits on a stopped shell, so accept comes on once the pane has started
     the shell. */
  const SHELL_STATE_LABEL = {pending: "수락 대기", accepted: "수락됨", rejected: "거절됨",
                             withdrawn: "철회됨", expired: "만료됨"};
  const SHELL_QUEUE_TTL = 5000;
  const SHELL_RECHECK = 3000;
  const SHELL_STOPPED_NOTE = "셸이 실행 중이 아닙니다. 「cli 창 열기」로 셸을 시작하면 수락할 수 있습니다.";
  const shellQueues = new Map();       // session -> {at, rows: Promise<{rows, running}>}
  function shellOf(m) {
    const r = m && m.data && m.data.shell_request;
    return r && r.suggestion && r.session && typeof r.text === "string" ? r : null;
  }
  function shellBase(session) { return `/api/sessions/${encodeURIComponent(session)}/shell`; }
  const shellJson = (url) => api(url, {noBatch: true})
    .then((resp) => (resp && resp.ok ? resp.json() : null))
    .catch(() => null);
  /* {rows, running}: rows is the queue (null: unreadable); running is true
     while a child runs, false when none does, null when the status is
     unreadable -- then the card offers accept and the daemon decides. */
  // fresh: true reads now; a number is the oldest answer (ms) to reuse, so
  // cards of one session rechecking together share one read.
  function shellQueue(session, fresh) {
    const held = shellQueues.get(session);
    const ttl = fresh === true ? 0 : typeof fresh === "number" ? fresh : SHELL_QUEUE_TTL;
    if (held && Date.now() - held.at < ttl) return held.rows;
    const base = shellBase(session);
    const rows = Promise.all([shellJson(`${base}/suggestions`), shellJson(base)])
      .then(([queue, status]) => ({
        rows: queue && Array.isArray(queue.suggestions) ? queue.suggestions : null,
        running: status && typeof status.exited === "boolean" ? !status.exited : null,
      }));
    shellQueues.set(session, {at: Date.now(), rows});
    return rows;
  }
  function openShellPane(session) {
    if (typeof openTalkFromRail === "function") openTalkFromRail(session, "cli");
    else location.hash = "#/s/" + encodeURIComponent(session);
  }
  function shellCard(req) {
    const box = node("div", "th-shell");
    box.dataset.suggestion = req.suggestion;
    const head = node("div", "th-shell-head");
    head.append(node("span", "th-shell-title", "실행 요청"),
                node("span", "th-shell-where", `${req.session} 세션의 셸`));
    const state = node("span", "th-shell-state", "상태 확인 중");
    head.append(state);
    box.append(head);
    box.append(node("pre", "th-shell-text", req.text));
    if (req.why) box.append(node("div", "th-shell-why", "이유: " + req.why));
    const actions = node("div", "th-shell-actions");
    const accept = node("button", "th-shell-accept", "수락·실행");
    const reject = node("button", "th-shell-reject", "거절");
    const open = node("button", "th-shell-open", "cli 창 열기");
    for (const b of [accept, reject, open]) b.type = "button";
    accept.title = "이 입력을 세션의 셸에 입력해 실행합니다";
    open.title = "세션의 ❯ cli 창을 엽니다";
    const note = node("div", "th-shell-note", "");
    actions.append(accept, reject, open);
    box.append(actions, note);
    let recheck = 0;
    const paint = (row, running) => {
      const st = row ? row.state : (row === null ? "" : "gone");
      box.dataset.state = st || "unknown";
      state.textContent = st === "gone" ? "대기열에 없음"
        : st ? (SHELL_STATE_LABEL[st] || st) : "상태를 읽지 못함";
      state.className = `th-shell-state th-shell-state-${st || "unknown"}`;
      const waiting = st === "pending";
      accept.hidden = !waiting;
      reject.hidden = !waiting;
      const stopped = waiting && running === false;
      box.dataset.shell = running === null ? "unknown" : running ? "running" : "stopped";
      accept.disabled = stopped;
      if (stopped) note.textContent = SHELL_STOPPED_NOTE;
      else if (note.textContent === SHELL_STOPPED_NOTE) note.textContent = "";
      return stopped;
    };
    const refresh = (fresh) => shellQueue(req.session, fresh).then(({rows, running}) => {
      const stopped = paint(rows === null ? null : (rows.find((r) => r.id === req.suggestion) || undefined),
                            running);
      // Read again while the proposal waits on a stopped shell; a card taken
      // off the page stops reading.
      if (stopped && !recheck && typeof setTimeout === "function") {
        recheck = setTimeout(() => {
          recheck = 0;
          if (box.isConnected !== false) refresh(SHELL_RECHECK / 2);
        }, SHELL_RECHECK) || -1;
      }
    });
    const decide = async (verb) => {
      accept.disabled = reject.disabled = true;
      note.textContent = "";
      try {
        const resp = await api(`${shellBase(req.session)}/suggestions/${encodeURIComponent(req.suggestion)}/${verb}`,
                               {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
        if (!resp || !resp.ok) {
          const doc = resp ? await resp.json().catch(() => ({})) : {};
          note.textContent = (doc.error || `요청 실패 (${resp ? resp.status : "응답 없음"})`)
            + (verb === "accept" && resp && resp.status === 409 ? " — cli 창을 열면 셸이 시작됩니다" : "");
        }
      } catch (e) {
        note.textContent = String(e && e.message || e);
      } finally {
        accept.disabled = reject.disabled = false;
        await refresh(true);
      }
    };
    accept.addEventListener("click", () => decide("accept"));
    reject.addEventListener("click", () => decide("reject"));
    open.addEventListener("click", () => openShellPane(req.session));
    // Until the queue answers, the card offers no decision: a button drawn
    // before the state is known could act on a proposal already decided.
    accept.hidden = reject.hidden = true;
    refresh(false);
    return box;
  }

  /* An embedded message's cards, if any (bullets only need the one entry). */
  function cardsOf(extra) {
    return extra && extra.cards && extra.cards.length ? extra.cards : null;
  }

  /* Where each session's delivery stopped, as markers between messages
     (claunch-lzqdw.1). The cursor is one number per session -- ``typed_seq``,
     how far messages were typed into it -- and not a state per message: a
     marker sits under the newest drawn message at or before that number.
     ``typed_skipped_to`` is the newest message the carry window left out when
     the session was last typed; the cursor moved past it, so it gets its own
     marker saying the session has to read it with thread_read and does not
     count as delivered. A session with no recorded cursor (None) draws
     nothing, and so does one whose cursor is older than the oldest message on
     screen. Returns a Map of message seq -> [{name, skipped}]. */
  function cursorMarks(t, messages) {
    const marks = new Map();
    if (!t || !(messages || []).length) return marks;
    const seqs = messages.map((m) => Number(m.seq)).filter((n) => Number.isFinite(n));
    const anchor = (upto) => {
      let at = null;
      for (const q of seqs) if (q <= upto && (at === null || q > at)) at = q;
      return at;
    };
    const readers = [{name: t.session, typed: t.typed_seq, skipped: t.typed_skipped_to},
                     ...(t.guests || []).map((g) => ({name: g && g.session, typed: g && g.typed_seq,
                                                     skipped: g && g.typed_skipped_to}))];
    const put = (seq, entry) => {
      if (!marks.has(seq)) marks.set(seq, []);
      marks.get(seq).push(entry);
    };
    for (const r of readers) {
      if (!r.name || r.typed === null || r.typed === undefined) continue;
      const at = anchor(Number(r.typed));
      if (at !== null) put(at, {name: r.name, skipped: false});
      if (r.skipped !== null && r.skipped !== undefined) {
        const skipAt = anchor(Number(r.skipped));
        if (skipAt !== null) put(skipAt, {name: r.name, skipped: true});
      }
    }
    return marks;
  }

  function cursorSig(t) {
    // The window the tooltip quotes is part of what is drawn: without it a
    // changed `carry_max` would leave the old wording on screen.
    return [t && t.typed_seq, t && t.typed_skipped_to, list && list.carry_max,
            ((t && t.guests) || []).map((g) => [g && g.session, g && g.typed_seq, g && g.typed_skipped_to])];
  }

  /* The size of the carry window, as the daemon states it (claunch-lzqdw.1.1).
     A daemon older than the field sends none: the number is left out then,
     because a copy of it here would go stale the day the constant moves. */
  function carryLimit() {
    const n = list && Number(list.carry_max);
    return n > 0 ? `최신 ${n}건` : "최신 건수";
  }

  function cursorStrip(entries) {
    const strip = node("div", "th-cursors");
    for (const e of entries) {
      const chip = node("span", e.skipped ? "th-cursor th-cursor-skipped" : "th-cursor",
                        e.skipped ? `${e.name} 건너뜀` : `▸ ${e.name}`);
      chip.title = e.skipped
        ? `${e.name}에게는 이 메시지까지 중 일부가 터미널에 전달되지 않았습니다(${carryLimit()} 제한). thread_read로 읽어야 합니다.`
        : `${e.name}에게 여기까지 전달됨`;
      strip.append(chip);
    }
    return strip;
  }

  function bubble(author, text, when, state, images = [], files = [], tid = "", who = "", actions = [], flag = "", tag = null, extra = null, reply = null) {
    const row = node("div", `th-msg th-${author}`);
    if (state) row.classList.add(`th-${state}`);
    if (extra && extra.id && row.setAttribute) row.setAttribute("data-mid", extra.id);
    if (extra && extra.seq != null && row.dataset) row.dataset.seq = String(extra.seq);
    const meta = node("div", "th-msg-meta");
    const mark = guestMark(tag);
    if (mark) meta.append(mark);
    meta.append(node("span", "th-msg-who", who || (author === "agent" ? name : "나")));
    if (when) meta.append(node("span", "th-msg-at", when));
    if (extra && extra.id) {
      const id = node("span", "th-msg-id", extra.id);
      id.title = "메시지 id — 답장할 때 이 id로 이 메시지를 가리킵니다";
      meta.append(id);
    }
    if (flag) {
      const f = node("span", "th-msg-flag", flag);
      if (flag === "reverted") f.title = "사용자가 이 메시지를 revert함 — 이전 전달분은 무시하라는 안내와 함께 다시 보냈습니다";
      meta.append(f);
    }
    if (state === "sending") meta.append(node("span", "th-msg-state", "전송 중…"));
    if (state === "draft") meta.append(node("span", "th-msg-state", "전송 중… · 서버 응답 전 임시 보관"));
    if (state === "failed") meta.append(node("span", "th-msg-state", "전송 실패 — 입력창에 되돌렸습니다"));
    if (reply) {
      // One action or a row of them (답장, then 인용해서 새 쓰레드로 시작).
      const box = node("span", "th-reply-actions");
      box.append(...(Array.isArray(reply) ? reply : [reply]));
      meta.append(box);
    }
    if (actions.length) {
      const box = node("span", "th-msg-actions");
      box.append(...actions);
      meta.append(box);
    }
    row.append(meta);
    if (extra && extra.reply) row.append(quoteOf(extra.reply));
    const work = extra && extra.work ? extra.work : null;
    const shell = extra && extra.shell ? extra.shell : null;
    const link = extra && extra.link ? extra.link : null;
    const card = work || shell || link;
    const shown = card ? (card.lead || "") : text;
    if (shown || !(images.length || files.length || card)) row.append(bodyOf(shown, tid));
    if (work) row.append(workCard(work));
    if (shell) row.append(shellCard(shell));
    if (link) row.append(linkCard(link, {tid, mid: extra && extra.id}));
    const cards = cardsOf(extra);
    if (cards) row.append(embedCards(cards, tid, extra && extra.id));
    if (images.length) row.append(picturesOf(images));
    if (files.length) row.append(filesOf(tid, files));
    return row;
  }

  /* A fleet launch proposal (claunch-9t953): the daemon's message for it,
     with the proposal's id and a copy of its status in `data`. While it is
     pending the bubble offers 열기 (the launch form as a modal, the same
     one the notification card opens) and 거절; the daemon's proposal store
     is the one state, so a proposal settled on the card shows settled here
     on the next read, and a press here on a settled one is a 409. */
  const FLEET_STATUS = {pending: "대기 중", launching: "실행 중", launched: "실행됨", declined: "거절됨",
                        withdrawn: "철회됨", superseded: "교체됨"};
  function proposalBubble(t, m) {
    const d = m.data || {};
    const row = bubble(m.author, m.body, stamp(m.at), "", [], [], t.id, speaker(m, t.session));
    row.classList.add("th-fleet-proposal");
    row.dataset.fleetProposal = d.fleet_proposal;
    const box = node("div", "th-ask-answer");
    const open = d.status === "pending" || d.status === "launching";
    box.append(node("small", open ? "th-ask-waiting" : "th-ask-said",
                    `Fleet 제안 ${d.fleet_proposal} · ${FLEET_STATUS[d.status] || d.status || "?"}`));
    if (open) {
      const go = node("button", "term-btn th-fleet-open", "열기");
      go.type = "button";
      go.title = "Fleet 실행 폼을 제안 값으로 열어 수정·실행하거나 거절한다";
      go.addEventListener("click", () => globalThis.FleetPage?.openProposal?.(d.fleet_proposal));
      const no = node("button", "term-btn th-fleet-decline", "거절");
      no.type = "button";
      no.title = "실행하지 않는다; 제안한 세션에 전달된다";
      no.addEventListener("click", async () => {
        const why = typeof prompt === "function" ? prompt("거절 이유(선택)", "") : "";
        if (why === null) return;
        no.disabled = true;
        try {
          await request(`/api/fleet/proposals/${encodeURIComponent(d.fleet_proposal)}/decline`, {reason: why || ""});
        } catch (e) {
          error = e.message || String(e);
        }
        try { globalThis.dispatchEvent?.(new CustomEvent("claunch:fleet-proposal", {detail: {id: d.fleet_proposal}})); }
        catch { /* no window events */ }
        load();
      });
      box.append(go, no);
    }
    row.append(box);
    return row;
  }

  /* An agent's ask (thread_ask, claunch-etw0s): the question with its answer
     state. The thread's owner answers here (approve/deny buttons, choice
     buttons, or a free-text field); a guest of the thread and the all-
     threads page see the question read-only. The answer is recorded on the
     entry and typed into the asking session as one thread block.

     A gate ask (claunch-1kd6q) is a cflow2 run's own gate: the daemon writes
     its description, and the buttons are the run's options -- pressing one
     answers the run, exactly as the run panel's buttons do. `gate.state`
     (annotated on every read) says whether the run still waits on it, so a
     gate the user answered elsewhere stops offering buttons. */
  const askDrafts = new Map();   // `${tid}:${seq}` -> the note being typed
  /* The button an ask's press went through last (`${tid}:${seq}` -> its id:
     "text", a decision, "cancel" or "rediscuss"), and the message of its last
     failed press. While the press is out only that button reads 「전송 중…」;
     the others are disabled. A failed press keeps the note in askDrafts, so
     the redrawn box still holds what was typed. */
  const askPressed = new Map();
  const askErrors = new Map();
  /* A press on an ask is out while either of its routes is: `ask:` answers or
     calls it off, `nudge:` stops its reminder (claunch-5pyem.1 rework). Both
     mark the pressed button the same way, so 「nudge 끄기」 reads the way its
     neighbours do instead of going grey with no sign of which button went. */
  const pressOut = (dkey) => inflight.has(`ask:${dkey}`) || inflight.has(`nudge:${dkey}`);
  const pressLabel = (dkey, id, label) =>
    pressOut(dkey) && askPressed.get(dkey) === id ? "전송 중…" : label;
  const ASK_TYPE_LABEL = {approve: "승인 요청", choice: "선택", text: "질문"};
  const GATE_DECISION_LABEL = {approve: "승인", deny: "거절", decline: "거절"};

  function answerAsk(tid, seq, decision) {
    const key = `ask:${tid}:${seq}`;
    const dkey = `${tid}:${seq}`;
    const text = (askDrafts.get(dkey) || "").trim();
    if (decision === undefined && !text) return undefined;
    askPressed.set(dkey, decision === undefined ? "text" : decision);
    askErrors.delete(dkey);
    return once(key, () => act(async () => {
      const body = decision === undefined ? {text} : {decision, ...(text ? {text} : {})};
      try {
        await request(`/api/threads/${encodeURIComponent(tid)}/asks/${seq}/answer`, body);
      } catch (e) {
        askErrors.set(dkey, (e && e.message) || String(e));
        throw e;
      }
      askDrafts.delete(dkey);
      convo = null;   // the answer landed on the entry in place: a fresh read redraws it
      convoCache.delete(tid);
      forgetConvo(tid);   // the kept copy predates this change to the entry
    }));
  }

  /* Call off an ask instead of answering it (claunch-c6wtt): `cancel` drops
     the question, `rediscuss` drops it and asks the asking session to rework
     it with the user -- which takes the comment, so the button stays disabled
     until the note box has one. The withdrawal lands on the entry in place,
     so a fresh read redraws the bubble with what was recorded. */
  function withdrawAsk(tid, seq, kind) {
    const text = (askDrafts.get(`${tid}:${seq}`) || "").trim();
    if (kind === "rediscuss" && !text) return undefined;
    askPressed.set(`${tid}:${seq}`, kind);
    askErrors.delete(`${tid}:${seq}`);
    return once(`ask:${tid}:${seq}`, () => act(async () => {
      try {
        await request(`/api/threads/${encodeURIComponent(tid)}/asks/${seq}/withdraw`,
                      {kind, ...(text ? {text} : {})});
      } catch (e) {
        askErrors.set(`${tid}:${seq}`, (e && e.message) || String(e));
        throw e;
      }
      askDrafts.delete(`${tid}:${seq}`);
      convo = null;
      convoCache.delete(tid);
      forgetConvo(tid);   // the kept copy predates this change to the entry
    }));
  }

  /* Stop the nudges of an ask (claunch-8aw16.2). The question keeps waiting;
     only the repeated announcement stops. It lands on the entry in place, so
     a fresh read redraws the bubble with 「nudge 꺼짐」 instead of the button. */
  function stopNudge(tid, seq) {
    return once(`nudge:${tid}:${seq}`, () => act(async () => {
      await request(`/api/threads/${encodeURIComponent(tid)}/asks/${seq}/nudge-stop`, {});
      convo = null;
      convoCache.delete(tid);
      forgetConvo(tid);
    }));
  }

  /* The in-place state of a conversation's entries: an ask's answer, a
     message's resend/revert marks (claunch-etw0s, claunch-tpbqz) and a link
     card's status (claunch-f2vpy). All
     land on existing entries without a new message, so a kept list whose
     signature misses them would never redraw them. Plain new messages
     contribute nothing -- the kept-list check already watches the count
     and the last seq. */
  function entrySig(messages) {
    return messages.map((m) => {
      const d = m.data || {};
      if (m.kind === "ask") return `${m.seq}:${(d.answer || {}).at || ""}:${(d.gate || {}).state || ""}:${(d.withdrawal || {}).kind || ""}${(d.withdrawal || {}).by || ""}:${(d.nudge || {}).stopped_at || ""}`;
      if (d.fleet_proposal) return `${m.seq}:fp:${d.status || ""}`;
      // A link card's status, recorded in place by the daemon (claunch-f2vpy).
      if (d.link_card) {
        const st = d.link_card.state || {};
        return `${m.seq}:lc:${st.status || ""}:${st.gave_up ? 1 : 0}`;
      }
      if (d.reverted_at) return `${m.seq}:r:${d.reverted_at}`;
      const n = (d.resent_at || []).length;
      return n ? `${m.seq}:s:${n}` : "";
    }).filter(Boolean).join(",");
  }

  /* ---- folding a gate card (claunch-jljmw) ---- */

  /* A cflow gate the run no longer waits on is settled: the user answered it
     in the card or in the run panel (`answer.at`), called the question off
     (`withdrawal`), or the run moved past it (`gate.state` is no longer
     "open", which the daemon annotates on every read -- claunch-1kd6q). */
  /* The one-line label of a withdrawn ask, shared with #/threads
     (threads-history.js): who called it off, and which way. The asking
     session only cancels (claunch-8aw16.14). */
  function withdrawnLabel(withdrawal) {
    if (withdrawal && withdrawal.by === "agent") return "에이전트 질문 취소";
    return `사용자 ${withdrawal && withdrawal.kind === "rediscuss" ? "재논의 요청" : "질문 취소"}`;
  }

  function gateSettled(gate, answer, withdrawal) {
    if (answer && answer.at) return true;
    if (withdrawal) return true;
    return !!(gate && gate.state && gate.state !== "open");
  }

  /* Which gate cards the reader folded, by the entry's own name so the two
     surfaces that draw the same entry (this pane and #/threads) fold it
     together. Kept per browser: it describes the reader, not the visit. */
  function gateFoldMap() {
    try {
      const doc = JSON.parse(localStorage.getItem(GATE_FOLD_KEY) || "{}");
      return doc && typeof doc === "object" && !Array.isArray(doc) ? doc : {};
    } catch {
      return {};
    }
  }

  function gateFoldRemember(key, folded) {
    if (!key) return;
    try {
      const doc = gateFoldMap();
      doc[key] = folded ? "folded" : "open";
      localStorage.setItem(GATE_FOLD_KEY, JSON.stringify(doc));
    } catch { /* private mode: the choice holds for this page only */ }
  }

  /* Folded on arrival when the card is settled and the reader has not said
     otherwise here before; a card the run still waits on opens whole, so the
     question and its presses are read without a press first. */
  function gateFoldedOnArrival(key, settled) {
    const said = gateFoldMap()[key];
    if (said === "folded") return true;
    if (said === "open") return false;
    return !!settled;
  }

  /* One card's fold, and the toggle that says what the next press does. The
     question body folds; the meta line, the chip, the answer receipt and the
     presses stay up -- a settled card is still the record of what was asked,
     and a waiting one still answers from its folded state. */
  function gateFoldSet(row, toggle, folded) {
    row.classList.toggle("folded", !!folded);
    toggle.textContent = folded ? "▸ 자세히" : "▾ 접기";
    toggle.title = folded ? "질문 전문을 펼칩니다" : "질문을 접습니다";
    toggle.setAttribute("aria-expanded", folded ? "false" : "true");
  }

  function gateFoldToggle(row, key, settled) {
    const toggle = node("button", "term-btn th-ask-foldtoggle", "");
    toggle.type = "button";
    toggle.addEventListener("click", (ev) => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      const next = !row.classList.contains("folded");
      gateFoldSet(row, toggle, next);
      gateFoldRemember(key, next);
    });
    gateFoldSet(row, toggle, gateFoldedOnArrival(key, settled));
    return toggle;
  }

  function askBubble(t, m) {
    const data = m.data || {};
    const type = data.type || "text";
    const gate = data.gate || null;
    const answer = data.answer || null;
    const withdrawal = data.withdrawal || null;
    const mine = t.session === name;   // the owner's pane answers; a guest's watches
    const row = node("div", "th-msg th-ask th-agent");
    // The ask card's landing spot (claunch-6djkn): the side column's ask
    // list scrolls to this row by seq, and by mid when the daemon gave one.
    if (row.dataset) row.dataset.seq = String(m.seq);
    if (m.id && row.setAttribute) row.setAttribute("data-mid", m.id);
    const meta = node("div", "th-msg-meta");
    meta.append(node("span", "th-msg-who", speaker(m, t.session)));
    /* A parent's gate card names the child whose run waits (claunch-sfyz8):
       the pane shows several threads' worth of cards, and "which session is
       waiting" is the first thing the person needs. */
    if (gate) meta.append(node("span", "th-ask-gate", gate.child ? `게이트 · ${gate.child}` : "게이트"));
    if (m.id) {
      const id = node("span", "th-msg-id", m.id);
      id.title = "메시지 id — 답장할 때 이 id로 이 메시지를 가리킵니다";
      meta.append(id);
    }
    meta.append(node("span", "th-ask-type",
                     gate ? (type === "approve" ? "승인 요청" : "선택") : (ASK_TYPE_LABEL[type] || type)),
                node("span", "th-msg-at", stamp(m.at)));
    /* The ask card answers like any other message (claunch-xo3bu): 답장 and
       인용해서 새 쓰레드로 시작 stand on it in the same strip a plain bubble
       carries. An ask is a message of its thread, and both routes take its
       id -- `reply_to` for the reply, `from` for the new thread -- so the
       card needs no route of its own. The answer, withdrawal and nudge
       controls below are the ask's own and keep their meaning. */
    if (m.id) {
      const acts = node("span", "th-reply-actions");
      acts.append(replyButton(t.id, m, t), quoteButton(t.id, m, t));
      meta.append(acts);
    }
    row.append(meta);
    row.append(bodyOf(m.body, t.id));
    /* A gate card folds to its question's first lines (claunch-jljmw): the
       meta line, the chip, the receipt and the presses stay, so a settled
       card still says what was asked and answered, and a waiting one still
       answers. Its name is the entry's own id, which #/threads draws too. */
    if (gate) meta.append(gateFoldToggle(row, m.id || `${t.id}:${m.seq}`,
                                         gateSettled(gate, answer, withdrawal)));
    const box = node("div", "th-ask-answer");
    if (answer && answer.at) {
      const receipt = (gate && gate.result) || null;
      const said = type === "approve" ? (answer.decision === "approve" ? "승인" : "거절")
        : (type === "choice" ? answer.decision : null);
      box.append(node("small", "th-ask-said", ["사용자 답변", said].filter(Boolean).join(" · ")));
      if (answer.text) box.append(bodyOf(answer.text, t.id));
      if (receipt) {
        box.append(node("small", "th-ask-said",
                        `런 반영됨 · ${gate.scope || ""}${receipt.run_status ? ` · ${receipt.run_status}` : ""}`));
      }
      row.append(box);
      return row;
    }
    /* The ask was called off instead of answered: by the user (claunch-c6wtt;
       the entry says which way, and the session was told so) or by the
       session that asked it (claunch-8aw16.14; `by` is "agent" and the text
       is its reason). No answer and no buttons -- there is nothing left to
       press. */
    if (withdrawal) {
      box.append(node("small", "th-ask-withdrawn", withdrawnLabel(withdrawal)));
      if (withdrawal.text) box.append(bodyOf(withdrawal.text, t.id));
      row.append(box);
      return row;
    }
    if (gate && gate.state && gate.state !== "open") {
      box.append(node("small", "th-ask-waiting",
                      gate.state === "closed"
                        ? "이 게이트는 이미 처리되었습니다 — 런이 더 기다리지 않습니다"
                        : "게이트 상태를 읽지 못했습니다 — 런 패널에서 확인하세요"));
      row.append(box);
      return row;
    }
    box.append(node("small", "th-ask-waiting", mine ? "답변 대기" : "답변 대기 — 소유 세션의 창에서 답합니다"));
    if (!mine) { row.append(box); return row; }
    const draftKey = `${t.id}:${m.seq}`;
    const busy = pressOut(draftKey);
    const field = node("textarea", "th-ask-note");
    field.rows = 1;
    /* A gate option that declares `input: required` (claunch-9wghc) sends
       this box as the run's reason, and the run refuses it empty: the
       placeholder names what to type, and a press on such an option with
       the box empty sends nothing and points at the box instead. */
    const required = gate ? (gate.options || []).filter((o) => o.input === "required") : [];
    // `input: optional` (claunch-wulwa) reads the box too, and may be sent empty.
    const optional = gate ? (gate.options || []).filter((o) => o.input === "optional") : [];
    field.placeholder = type === "text" ? "답변을 입력하세요"
      : required.length || optional.length
        ? `${[...required.map((o) => `${o.name}: ${o.input_label || "입력 필요"}`),
             ...optional.map((o) => `${o.name}(선택): ${o.input_label || "입력 선택"}`)].join(" · ")} (그 밖의 선택은 덧붙일 말, 선택)`
        : "덧붙일 말 (선택)";
    field.value = askDrafts.get(draftKey) || "";
    field.setAttribute("aria-label", "질문에 대한 답변");
    field.addEventListener("input", () => {
      askDrafts.set(draftKey, field.value);
      const empty = !field.value.trim();
      const rediscuss = buttons.querySelector(".th-ask-rediscuss");
      if (rediscuss) rediscuss.disabled = busy || empty;
      const send = type === "text" && buttons.querySelector(".th-ask-btn");
      if (send) send.disabled = busy || empty;
    });
    field.addEventListener("keydown", (e) => {
      if (sendKey(e) && type === "text" && field.value.trim()) {
        e.preventDefault();
        answerAsk(t.id, m.seq, undefined);
      }
    });
    const buttons = node("div", "th-ask-buttons");
    const hint = node("small", "th-ask-need hidden", "");
    const button = (labelText, decision, title, need) => {
      const id = decision === undefined ? "text" : decision;
      const pressed = busy && askPressed.get(draftKey) === id;
      const b = node("button", "term-btn th-ask-btn" + (pressed ? " th-ask-btn-pressed" : ""),
                     pressed ? "전송 중…" : labelText);
      b.type = "button";
      b.disabled = busy || (decision === undefined && !(askDrafts.get(draftKey) || "").trim());
      if (title) b.title = title;
      if (need) b.dataset.input = "required";
      b.addEventListener("click", () => {
        if (need && !(askDrafts.get(draftKey) || "").trim()) {
          hint.textContent = `'${labelText}'은(는) 입력이 필요합니다 — 위 칸에 적은 뒤 다시 누르세요: ${need}`;
          hint.classList.remove("hidden");
          field.classList.add("th-ask-note-need");
          if (field.focus) field.focus();
          return;
        }
        answerAsk(t.id, m.seq, decision);
      });
      buttons.append(b);
    };
    if (gate) {
      // The run's own options: an option the run marks unavailable stays
      // visible but cannot be pressed (the run would refuse it). The thread
      // ask's reject decision is "deny", the run's option name "decline".
      for (const o of gate.options || []) {
        const decision = type === "approve" && o.name === "decline" ? "deny" : o.name;
        if (o.unavailable) {
          button(GATE_DECISION_LABEL[o.name] || o.name, decision, "지금은 선택할 수 없습니다");
          buttons.lastChild.disabled = true;
          continue;
        }
        button(GATE_DECISION_LABEL[o.name] || o.name, decision, o.description || "",
               o.input === "required" ? (o.input_label || "입력 필요") : "");
      }
    } else if (type === "approve") { button("승인", "approve"); button("거절", "deny"); }
    else if (type === "choice") for (const c of data.choices || []) button(c, c);
    else button("답변 전송", undefined);
    if (!gate) {
      /* Calling the question off instead of answering it (claunch-c6wtt).
         Both land on the entry as a withdrawal: 취소 drops the question, and
         재논의 drops it and asks the session to rework it with the user --
         which is what the comment box is for, so that button needs one. */
      const cancelPressed = busy && askPressed.get(draftKey) === "cancel";
      const cancel = node("button", "term-btn th-ask-withdraw th-ask-cancel" + (cancelPressed ? " th-ask-btn-pressed" : ""),
                          pressLabel(draftKey, "cancel", "질문 취소"));
      cancel.type = "button";
      cancel.disabled = busy;
      cancel.title = "이 질문에 답하지 않고 취소합니다. 세션에 취소 사실이 전달됩니다.";
      cancel.addEventListener("click", () => withdrawAsk(t.id, m.seq, "cancel"));
      const rediscussPressed = busy && askPressed.get(draftKey) === "rediscuss";
      const rediscuss = node("button", "term-btn th-ask-withdraw th-ask-rediscuss" + (rediscussPressed ? " th-ask-btn-pressed" : ""),
                             pressLabel(draftKey, "rediscuss", "재논의 요청"));
      rediscuss.type = "button";
      rediscuss.disabled = busy || !(askDrafts.get(draftKey) || "").trim();
      rediscuss.title = "질문을 취소하고 세션이 이 주제를 다시 논의하도록 요청합니다. 위 칸에 이유나 다시 논의할 내용을 적어야 합니다.";
      rediscuss.addEventListener("click", () => withdrawAsk(t.id, m.seq, "rediscuss"));
      buttons.append(cancel, rediscuss);
    }
    /* Stopping the nudges of this ask (claunch-8aw16.2): an unanswered ask is
       re-announced every 30, 30, 60, 90 ... minutes; this stops that and
       leaves the question itself waiting. The mark is on the entry, so it
       survives a daemon restart, and a stopped ask says so instead of
       offering the button again. */
    const nudge = data.nudge || null;
    if (nudge && nudge.stopped_at) {
      box.append(node("small", "th-ask-nudge-off", "nudge 꺼짐 — 이 질문의 알림을 다시 보내지 않습니다"));
    } else if (nudge) {
      // The reminder is a press like any other on this card (claunch-5pyem.1
      // rework): its own button reads 「전송 중…」 and is marked while its
      // `nudge:` route is out, and the answer buttons are disabled beside it.
      const stopPressed = busy && askPressed.get(draftKey) === "nudge";
      const stop = node("button", "term-btn th-ask-nudge-stop" + (stopPressed ? " th-ask-btn-pressed" : ""),
                        pressLabel(draftKey, "nudge", "nudge 끄기"));
      stop.type = "button";
      stop.disabled = busy;
      stop.title = "이 질문이 답을 기다리는 동안 반복되는 알림을 끕니다. 질문 자체는 그대로 남습니다.";
      stop.addEventListener("click", () => {
        askPressed.set(draftKey, "nudge");
        askErrors.delete(draftKey);
        stopNudge(t.id, m.seq);
      });
      buttons.append(stop);
    }
    box.append(field, hint, buttons);
    // The failed press's message, one line under the buttons (the same line the
    // ask tab and the full page show); the next press clears it.
    const failed = !busy ? askErrors.get(draftKey) : null;
    if (failed) box.append(node("small", "th-ask-error", `전송하지 못했습니다: ${failed}`));
    row.append(box);
    return row;
  }

  /* The form's fork mode row (claunch-uaxp8): the thread is started in a
     copy of this session's conversation. Enabled only where a quick-fork is
     possible -- the answer comes from /api/threads/forkable (loadForkCap) --
     and never for a thread tied to a QA question, which belongs to this
     session and cannot move to the copy. A disabled box says why instead of
     disappearing.

     Ticked, it unfolds the two ways to seat the pair (claunch-x0q1f), each
     card saying who works, who advises and where the pane goes, so the
     choice is read off its effect rather than off the words owner/guest:
       A (copy)   -- the copy owns the thread and does its work, this session
                     sits in it as a guest; the pane follows the copy.
       B (origin) -- this session keeps the thread and the work, the copy sits
                     in it as a guest to investigate and review; the pane
                     stays here. */
  const FORK_OWNERS = [
    {side: "copy", mark: "A", title: "사본이 맡음",
     seats: [["작업", "사본"], ["게스트", "이 세션"]],
     effects: ["이 주제의 작업·커밋을 사본이 맡습니다", "이 세션의 대화에는 이 주제가 쌓이지 않습니다",
               "이 세션은 게스트로 검토·조언합니다", "시작하면 사본 세션 화면으로 이동합니다"]},
    {side: "origin", mark: "B", title: "원본이 맡음",
     seats: [["작업", "이 세션"], ["게스트", "사본"]],
     effects: ["작업은 이 세션이 계속 맡습니다", "사본이 같은 맥락으로 조사·리뷰 의견을 냅니다",
               "사본은 수정·커밋을 하지 않습니다", "패널은 이 세션에 머무릅니다"]},
  ];

  /* The new-thread form's mute checkbox (claunch-1a6ol): the thread opens
     muted -- its messages put up no notice card (a question and a message
     naming @user still do). The header's 🔕 turns it back on later. */
  function muteRow() {
    const row = node("label", "th-mute");
    const box = node("input", "th-mute-box");
    box.type = "checkbox";
    box.checked = muteOn;
    box.addEventListener("change", () => { muteOn = box.checked; });
    row.append(box, node("span", "th-mute-label",
      "알림 끄기 — 이 쓰레드의 메시지로 알림 카드를 띄우지 않습니다(질문과 @user 메시지는 예외)"));
    return row;
  }

  function forkRow() {
    const row = node("div", "th-fork");
    const toggle = node("label", "th-fork-toggle");
    const box = node("input", "th-fork-box");
    box.type = "checkbox";
    box.addEventListener("change", () => {
      forkOn = box.checked;
      syncForkRow();
      render();
    });
    toggle.append(box, node("span", "th-fork-label", "포크 모드 — 이 세션의 대화 사본을 만들어 이 쓰레드에 함께 앉힙니다"));
    const owners = node("div", "th-fork-owners");
    owners.setAttribute("role", "radiogroup");
    owners.setAttribute("aria-label", "쓰레드를 누가 맡을지");
    for (const o of FORK_OWNERS) {
      const card = node("button", "th-fork-owner");
      card.type = "button";
      card.dataset.side = o.side;
      card.setAttribute("role", "radio");
      const head = node("span", "th-fork-owner-head");
      head.append(node("span", "th-fork-owner-mark", o.mark), node("span", "th-fork-owner-title", o.title));
      const seats = node("span", "th-fork-seats");
      for (const [role, who] of o.seats) {
        const seat = node("span", "th-fork-seat");
        seat.append(node("span", "th-fork-seat-role", role), node("span", "th-fork-seat-who", who));
        seats.append(seat);
      }
      const effects = node("ul", "th-fork-effects");
      for (const e of o.effects) effects.append(node("li", null, e));
      card.append(head, seats, node("span", "th-fork-effects-cap", "기대 효과"), effects);
      card.addEventListener("click", () => {
        forkOwner = o.side;
        syncForkRow();
      });
      owners.append(card);
    }
    row.append(toggle, owners);
    fillForkRow(row);
    return row;
  }

  /* The row's state from forkCap/forkOn/forkOwner, written onto a row
     already in the document: the first draw and a repaint read the same
     facts here, so the two cannot drift. Only attributes and text are
     touched -- the box is an INPUT somebody may be sitting on. */
  function fillForkRow(row) {
    const qaBound = !!composeQa;
    const can = !qaBound && !!(forkCap && forkCap.ok);
    const box = row.querySelector(".th-fork-box");
    if (box) {
      box.disabled = !can;
      box.checked = can && forkOn;
    }
    row.classList.toggle("th-fork-off", !can);
    const owners = row.querySelector(".th-fork-owners");
    if (owners) owners.classList.toggle("th-fork-folded", !(can && forkOn));
    for (const card of row.querySelectorAll(".th-fork-owner")) {
      const on = card.dataset.side === forkOwner;
      card.classList.toggle("on", on);
      card.setAttribute("aria-checked", on ? "true" : "false");
      card.disabled = !(can && forkOn);
    }
    const why = qaBound ? "QA 질문에 연결된 쓰레드는 포크할 수 없습니다."
                        : (forkCap && !forkCap.ok ? forkCap.why : "");
    const text = why || (forkCap ? "" : "확인 중…");
    const hint = row.querySelector(".th-fork-why");
    if (!text) {
      if (hint) row.removeChild(hint);
    } else if (hint) {
      hint.textContent = text;
    } else {
      // Between the toggle and the cards: the reason belongs to the box.
      row.insertBefore(node("span", "th-fork-why", text), owners);
    }
  }

  /* The form's two flags, in one place (claunch-x5n0r.1): renderList paints
     the button when the form is built, syncForkRow repaints it in place while
     a field holds the focus. Two copies of this expression drift apart with
     nothing to say so, and a label written without the disabled state leaves
     the button off. */
  function startButton() {
    const busy = inflight.has("");
    const label = !forkOn ? "시작" : (forkOwner === "origin" ? "사본을 게스트로 두고 시작" : "포크하고 시작");
    return {label: busy ? "여는 중…" : label, disabled: busy};
  }

  /* The one place that writes the start button's state, whichever copy of the
     button is in hand (renderList's own, or the live one syncForkRow finds). */
  function paintStart(go) {
    if (!go) return;
    const start = startButton();
    go.textContent = start.label;
    go.disabled = start.disabled;
  }

  /* Repaint the fork row and the button it renames in place (claunch-x5n0r).
     render() leaves the whole side alone while a field in it has the focus
     (typingIn, so a poll cannot eat what is being typed), and the answer
     lands exactly then: the title takes the focus as the form opens. Without
     this the row said 확인 중… until the focus left the form, which is the
     next poll at the earliest (POLL_MS). Nothing here moves focus or caret. */
  function syncForkRow() {
    if (!host) return;
    const row = host.querySelector(".th-newform .th-fork");
    if (row) fillForkRow(row);
    paintStart(host.querySelector(".th-newform .th-send"));
  }

  /* The thread rows drawn so far (claunch-jfb6u): the list is drawn a page
     at a time as the reader scrolls, so a session with dozens of threads
     does not build every row on each poll. It only grows; the sort order is
     the store's, unchanged. */
  let listShown = PAGE_THREADS;
  // Where the list column was scrolled to when it last grew: a redraw after
  // that drops the scroll, so it is put back (claunch-jfb6u).
  let sideScroll = 0;
  function listPage(threads) {
    const want = Math.max(listShown, PAGE_THREADS);
    let cut = Math.min(want, threads.length);
    // The thread on screen is always drawn: its row carries the highlight,
    // and a reader sent to a thread far down the list must find it there.
    const at = threads.findIndex((t) => t.id === current);
    if (at >= cut) cut = at + 1;
    return {shown: threads.slice(0, cut), more: cut < threads.length};
  }

  /* The session's unanswered thread asks (GET /api/threads` `asks`,
     claunch-6djkn): one card per ask, oldest first -- the store's order, and
     a reader looking for what is still waiting reads it as a queue. The count
     is the same number the daemon's 50-card bound counts, so a session that
     ran out of ask slots sees exactly what holds them. */
  /* The answer controls of one ask, drawn outside its bubble too
     (claunch-6djkn.2): the ask tab and the all-threads page show the same
     buttons the bubble has, so an ask can be answered where it is read.
     `text` sends the box, `approve` sends 승인/거절, `choice` sends the picked
     choice, and a gate sends its run's option names -- those are on the gate
     object because `thread_gates.resolve` writes them into the gate dict it
     returns, which the store keeps as `data.gate`; a read only adds `state`
     (`thread_gates.annotate`). So a caller whose gate carries no `options`
     must not call this for it.
     `onAnswer(decision, text)` takes `decision` undefined for a text answer;
     `onWithdraw(text)` is offered only where the ask can be called off (a
     gate ask cannot -- the run owns the question). */
  function askControls(opts) {
    const {type, gate, choices, onAnswer, onWithdraw, onStop, nudge, busy, pressKey} = opts || {};
    const wrap = node("div", "th-ask-controls");
    const field = node("textarea", "th-ask-note");
    field.rows = 1;
    // `pressKey` is `${thread}:${seq}`: the note box starts from the draft kept
    // for it, so a redraw during or after a press does not empty the box.
    if (pressKey) {
      field.value = askDrafts.get(pressKey) || "";
      // Kept on every keystroke, so a redraw after a press (success or failure)
      // starts from what was typed (inv-drafts). The full thread page's
      // onAnswer does not write the draft itself.
      field.addEventListener("input", () => askDrafts.set(pressKey, field.value));
    }
    // The button pressed last for this ask, while its press is out.
    const pressedId = busy && pressKey ? askPressed.get(pressKey) : undefined;
    const press = (id, click) => () => {
      if (pressKey) { askPressed.set(pressKey, id); askErrors.delete(pressKey); }
      click();
    };
    const required = gate ? (gate.options || []).filter((o) => o.input === "required") : [];
    // `input: optional` (claunch-wulwa) reads the box too, and may be sent empty.
    const optional = gate ? (gate.options || []).filter((o) => o.input === "optional") : [];
    field.placeholder = type === "text" ? "답변을 입력하세요"
      : required.length || optional.length
        ? `${[...required.map((o) => `${o.name}: ${o.input_label || "입력 필요"}`),
             ...optional.map((o) => `${o.name}(선택): ${o.input_label || "입력 선택"}`)].join(" · ")} (그 밖의 선택은 덧붙일 말, 선택)`
        : "덧붙일 말 (선택)";
    field.setAttribute("aria-label", "질문에 대한 답변");
    const row = node("div", "th-ask-buttons");
    const hint = node("small", "th-ask-need hidden", "");
    const send = (label, decision, need) => {
      const text = String(field.value || "").trim();
      if (need && !text) {
        hint.textContent = `'${label}'은(는) 입력이 필요합니다 — 위 칸에 적은 뒤 다시 누르세요: ${need}`;
        hint.classList.remove("hidden");
        field.classList.add("th-ask-note-need");
        if (field.focus) field.focus();
        return;
      }
      hint.classList.add("hidden");
      onAnswer(decision, text);
    };
    const button = (label, decision, title, need) => {
      const id = decision === undefined ? "text" : decision;
      const pressed = !!busy && pressedId === id;
      const b = node("button", "term-btn th-ask-btn" + (pressed ? " th-ask-btn-pressed" : ""),
                     pressed ? "전송 중…" : label);
      b.type = "button";
      b.disabled = !!busy || (decision === undefined && !String(field.value || "").trim());
      if (title) b.title = title;
      if (decision === undefined) {
        field.addEventListener("input", () => { b.disabled = !!busy || !String(field.value || "").trim(); });
      }
      b.addEventListener("click", press(id, () => send(label, decision, need)));
      row.append(b);
      return b;
    };
    if (gate) {
      // The run's own options: an option the run marks unavailable stays
      // visible but cannot be pressed. The thread ask's reject decision is
      // "deny", the run's option name "decline".
      for (const o of gate.options || []) {
        const decision = type === "approve" && o.name === "decline" ? "deny" : o.name;
        const b = button(GATE_DECISION_LABEL[o.name] || o.name, decision, o.description || "",
                         o.input === "required" ? (o.input_label || "입력 필요") : "");
        if (o.unavailable) b.disabled = true;
      }
    } else if (type === "approve") { button("승인", "approve"); button("거절", "deny"); }
    else if (type === "choice") for (const c of choices || []) button(c, c);
    else button("답변 전송", undefined);
    if (!gate && onWithdraw) {
      const cancelPressed = !!busy && pressedId === "cancel";
      const cancel = node("button", "term-btn th-ask-withdraw th-ask-cancel" + (cancelPressed ? " th-ask-btn-pressed" : ""),
                          cancelPressed ? "전송 중…" : "질문 취소");
      cancel.type = "button";
      cancel.disabled = !!busy;
      cancel.title = "이 질문에 답하지 않고 취소합니다. 세션에 취소 사실이 전달됩니다.";
      cancel.addEventListener("click", press("cancel", () => onWithdraw(String(field.value || "").trim())));
      row.append(cancel);
    }
    /* Stopping this ask's repeated nudge (claunch-8aw16.2), on the ask tab's
       card as well as in the thread: a stopped ask says so instead of
       offering the press again. It is a press like the others (claunch-5pyem.1
       rework): `pressOut` counts its `nudge:` route too, so only this button
       reads 「전송 중…」 and the answer buttons are disabled beside it. */
    if (nudge && nudge.stopped_at) {
      wrap.append(node("small", "th-ask-nudge-off", "nudge 꺼짐 — 이 질문의 알림을 다시 보내지 않습니다"));
    } else if (nudge && onStop) {
      const stopPressed = !!busy && pressedId === "nudge";
      const stop = node("button", "term-btn th-ask-nudge-stop" + (stopPressed ? " th-ask-btn-pressed" : ""),
                        stopPressed ? "전송 중…" : "nudge 끄기");
      stop.type = "button";
      stop.disabled = !!busy;
      stop.title = "이 질문이 답을 기다리는 동안 반복되는 알림을 끕니다. 질문 자체는 그대로 남습니다.";
      stop.addEventListener("click", press("nudge", () => onStop()));
      row.append(stop);
    }
    wrap.append(field, row, hint);
    // The message of the last failed press, one line under the buttons; the
    // next press clears it.
    const failed = pressKey && !busy ? askErrors.get(pressKey) : null;
    if (failed) wrap.append(node("small", "th-ask-error", `전송하지 못했습니다: ${failed}`));
    // A click inside these controls answers the ask; it must not reach a
    // caller's row handler. The ask tab's card jumps to the thread on click
    // (below), and without this a press in its text box re-rendered the card
    // and took the box -- typing an answer there was impossible
    // (claunch-6djkn.2 rework; the node harness does not bubble, so its green
    // did not see this).
    wrap.addEventListener("click", (ev) => { if (ev && ev.stopPropagation) ev.stopPropagation(); });
    return wrap;
  }

  function askCards(asks) {
    const wrap = node("div", "th-asks");
    if (!asks.length) {
      wrap.append(node("p", "wf-note", "답변을 기다리는 ask 카드가 없습니다."));
      return wrap;
    }
    const ul = node("ul", "th-ask-list");
    for (const a of asks) {
      const li = node("li", "th-askitem");
      li.dataset.thread = a.thread;
      li.dataset.seq = String(a.seq);
      li.classList.toggle("on", !!seenJump && seenJump.thread === a.thread
                            && Number(seenJump.seq) === Number(a.seq));
      const top = node("div", "th-askitem-top");
      top.append(node("span", "th-askitem-thread", a.title || a.thread));
      const gate = a.gate || null;
      const kind = gate ? "게이트" : (ASK_TYPE_LABEL[a.type] || a.type);
      const chip = node("span", "th-chip th-askitem-type", kind);
      if (gate && gate.child) chip.title = `게이트 · ${gate.child}`;
      else if (gate && gate.scope) chip.title = `cflow2 런 ${gate.scope}`;
      top.append(chip, node("span", "th-askitem-at", stamp(a.at)));
      li.append(top);
      li.append(node("div", "th-askitem-body", a.text || a.body || "(질문 본문 없음)"));
      // The buttons this ask is answered with, on the card itself
      // (claunch-6djkn.2). A gate's options are the run's -- `thread_gates.resolve`
      // writes them into the gate dict the store keeps as `data.gate` -- and
      // this list, which rides the pane's poll, carries only the gate's
      // identity (its `kind`, `scope`, `child`) because reading a run's
      // status per scope every three seconds is not what the poll is worth.
      // So for a gate the card offers the jump to the message that carries
      // its buttons.
      const acts = node("div", "th-askitem-acts");
      if (gate) {
        const go = node("button", "term-btn th-askitem-go", "카드로 이동해 답하기");
        go.type = "button";
        go.title = "게이트의 선택지는 런에서 온다 — 메시지 카드에 그 선택지가 있다";
        go.addEventListener("click", (ev) => {
          if (ev && ev.stopPropagation) ev.stopPropagation();
          jumpToAsk(a);
        });
        acts.append(go);
        /* A gate ask is the run's to settle, but its REMINDER is the person's
           to stop (claunch-8aw16.2): the same stop the thread bubble offers,
           so the three surfaces agree and a long-waiting gate keeps an off
           switch. Stopping does not answer or close anything. */
        if (a.nudge && a.nudge.stopped_at) {
          acts.append(node("small", "th-ask-nudge-off", "nudge 꺼짐"));
        } else if (a.nudge) {
          // The gate card's stop is marked exactly as the bubble's and the
          // answer cards' are (claunch-5pyem.1 rework): without the pressed
          // class the shared `:disabled { opacity: .55 }` leaves the button
          // greyed, which reads as unavailable rather than as sent.
          const gateKey = `${a.thread}:${a.seq}`;
          const gateStopPressed = pressOut(gateKey) && askPressed.get(gateKey) === "nudge";
          const stop = node("button", "term-btn th-ask-nudge-stop"
                            + (gateStopPressed ? " th-ask-btn-pressed" : ""),
                            pressLabel(gateKey, "nudge", "nudge 끄기"));
          stop.type = "button";
          stop.disabled = pressOut(gateKey);
          stop.title = "이 게이트 질문이 답을 기다리는 동안 반복되는 알림만 끕니다. 런의 게이트는 그대로입니다.";
          stop.addEventListener("click", (ev) => {
            if (ev && ev.stopPropagation) ev.stopPropagation();
            askPressed.set(gateKey, "nudge");
            askErrors.delete(gateKey);
            stopNudge(a.thread, a.seq);
          });
          acts.append(stop);
        }
      } else {
        acts.append(askControls({
          type: a.type,
          choices: a.choices,
          pressKey: `${a.thread}:${a.seq}`,
          busy: pressOut(`${a.thread}:${a.seq}`),
          onAnswer: (decision, text) => {
            askDrafts.set(`${a.thread}:${a.seq}`, text || "");
            answerAsk(a.thread, a.seq, decision);
          },
          onWithdraw: (text) => {
            askDrafts.set(`${a.thread}:${a.seq}`, text || "");
            withdrawAsk(a.thread, a.seq, "cancel");
          },
          onStop: () => stopNudge(a.thread, a.seq),
          nudge: a.nudge || null,
        }));
      }
      li.append(acts);
      /* 답장·인용 on the card (claunch-xo3bu): the ask's message bubble carries
         the same two actions, and a reader working the ask list should not
         have to find the bubble first. Both land on the bubble (the card's
         jump, which reads the pages above until the ask is drawn) and then
         set what the next step is about: the reply target, or the new-thread
         form opened about this question. `jumpToAsk` clears both as it
         starts, so they are set after it answers, not before. */
      const acts2 = node("div", "th-askitem-acts th-askitem-reply");
      const target = a.id ? {id: a.id, excerpt: a.text || a.body || ""} : null;
      const reply = node("button", "term-btn th-askitem-reply-btn", "답장");
      reply.type = "button";
      reply.disabled = !target;
      if (!target) reply.title = "이 카드에는 메시지 id가 아직 없습니다 — 본문 카드에서 답장하세요";
      else reply.title = "이 질문 메시지에 답장합니다 — 보내는 메시지가 그 메시지를 인용합니다";
      reply.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        if (!target) return;
        Promise.resolve(jumpToAsk(a)).then(() => {
          replying.set(a.thread, {...target, who: name});
          focusCompose = true;   // the next thing typed is the reply
          drawn.main = "";
          render();
        });
      });
      const quote = node("button", "term-btn th-askitem-reply-btn th-askitem-quote-btn", "인용해서 새 쓰레드로 시작");
      quote.type = "button";
      quote.disabled = !target;
      if (!target) quote.title = "이 카드에는 메시지 id가 아직 없습니다 — 본문 카드에서 인용하세요";
      else quote.title = "이 질문을 인용해 새 쓰레드를 시작합니다 — 새 쓰레드 폼이 열릴 뿐이고, 실제 생성은 「시작」을 누를 때 일어납니다";
      quote.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        if (!target) return;
        Promise.resolve(jumpToAsk(a)).then(() => {
          openQuoteForm({thread: a.thread, id: target.id, who: name, excerpt: target.excerpt, session: name});
        });
      });
      acts2.append(reply, quote);
      li.append(acts2);
      li.title = `${a.thread} · ${a.title || ""}\n누르면 이 쓰레드로 이동해 카드 위치까지 스크롤합니다`;
      li.addEventListener("click", () => jumpToAsk(a));
      ul.append(li);
    }
    wrap.append(ul);
    return wrap;
  }

  /* Loading skeletons (claunch-dxodu): while a half is being read it draws
     quiet shapes of what is coming -- thread rows on the left, bubbles and a
     composer on the right -- rather than a bare line of text. The hidden
     status line keeps the read announced to assistive tech. */
  function skelBar(cls) {
    const b = node("span", "th-skel " + cls);
    b.setAttribute?.("aria-hidden", "true");
    return b;
  }

  function skelStatus(text) {
    return node("span", "th-sr", text);
  }

  function skelBubble(own, lines) {
    const box = node("div", own ? "th-skel-bubble th-skel-own" : "th-skel-bubble");
    box.append(skelBar("th-skel-who"));
    for (let i = 0; i < lines; i++) box.append(skelBar(i ? "th-skel-line th-skel-short" : "th-skel-line"));
    return box;
  }

  function skeletonRows(status) {
    const box = node("div", "th-skeleton th-list-loading");
    box.setAttribute?.("role", "status");
    box.setAttribute?.("aria-busy", "true");
    box.append(skelStatus(status));
    for (let i = 0; i < 5; i++) {
      const row = node("div", "th-skel-row");
      row.append(skelBar("th-skel-title"), skelBar("th-skel-line"));
      box.append(row);
    }
    return box;
  }

  function skeletonBubbles(status, extra) {
    const box = node("div", "th-skeleton th-skel-msgs" + (extra ? " " + extra : ""));
    box.setAttribute?.("role", "status");
    box.setAttribute?.("aria-busy", "true");
    box.append(skelStatus(status));
    box.append(skelBubble(false, 2), skelBubble(true, 1), skelBubble(false, 2), skelBubble(true, 1));
    return box;
  }

  function skeletonConvo() {
    const box = node("div", "th-skeleton th-convo-loading");
    box.setAttribute?.("role", "status");
    box.setAttribute?.("aria-busy", "true");
    box.append(skelStatus("대화를 불러오는 중…"));
    const head = node("div", "th-skel-head");
    head.append(skelBar("th-skel-head-title"), skelBar("th-skel-chip"));
    const msgs = node("div", "th-skel-msgs");
    msgs.append(skelBubble(false, 2), skelBubble(true, 1), skelBubble(false, 2), skelBubble(true, 1));
    const compose = node("div", "th-skel-compose");
    compose.append(skelBar("th-skel-input"), skelBar("th-skel-btn"));
    box.append(head, msgs, compose);
    return box;
  }

  /* The two lists the left column can show. `ask N` is drawn only while
     something waits on the user; the thread list is always there, so a pane
     with no ask never grows a dead tab. While the list has not answered the
     count is unknown, not zero: the tab says so with an ellipsis. */
  function sideTabs(threads, asks) {
    const bar = node("div", "th-side-tabs");
    bar.setAttribute?.("role", "tablist");
    const tab = (mode, label, cls) => {
      const b = node("button", "term-btn th-side-tab" + (cls || "") + (sideMode === mode ? " on" : ""), label);
      b.type = "button";
      b.setAttribute?.("role", "tab");
      b.setAttribute?.("aria-selected", String(sideMode === mode));
      b.addEventListener("click", () => {
        if (sideMode === mode) return;
        sideMode = mode;
        drawn.side = "";
        render();
      });
      return b;
    };
    bar.append(tab("threads", list ? `쓰레드 ${threads.length}` : "쓰레드 …"));
    if (asks.length) bar.append(tab("asks", `답변 대기 ${asks.length}`, " th-side-tab-asks"));
    return bar;
  }

  /* Draw the conversation's bubble for `seq` (its `mid` first, claunch-6djkn).
     Walked rather than queried by attribute: the pane's own DOM stub
     (tests/web/threadspane_check.js) understands class and tag selectors
     only, and this lookup is cheaper than teaching it attributes. */
  function bubbleAt(seq, mid) {
    const box = host && host.querySelector(".th-messages");
    if (!box || typeof box.querySelectorAll !== "function") return null;
    const rows = [...box.querySelectorAll(".th-msg")];
    const want = Number(seq) || 0;
    if (mid) {
      const byId = rows.find((r) => r.dataset && r.dataset.mid === mid);
      if (byId) return byId;
    }
    return rows.find((r) => r.dataset && Number(r.dataset.seq) === want) || null;
  }

  /* Show the ask's thread and scroll to its message (claunch-6djkn). The
     conversation is read from its end, so an ask older than the first page
     is not drawn yet: the pages above are read until it is, then the row is
     scrolled into view and marked for a moment. */
  async function jumpToAsk(a) {
    if (!host || !a || !a.thread) return;
    composing = false;
    quotedFrom = null;
    sideMode = "asks";
    current = a.thread;
    convo = cachedConvo(a.thread);
    jumpTo = {tid: a.thread, mid: a.id || "", seq: Number(a.seq) || 0};
    drawn.side = "";
    render();
    await load();
    const target = jumpTo;
    if (!target || target.tid !== a.thread) return;
    for (let i = 0; i < 20; i++) {
      if (!convo || convo.id !== target.tid) break;
      if (convo.messages.some((m) => Number(m.seq) === target.seq)) break;
      if (!convo.older) break;
      const got = await loadOlder();
      if (!got) break;
      drawn.main = "";
      render();
    }
    if (jumpTo !== target) return;
    jumpTo = null;
    seenJump = a;
    drawn.side = "";       // the card's highlight moves to this one
    render();
    const hit = bubbleAt(target.seq, target.mid);
    if (!hit) return;
    if (typeof hit.scrollIntoView === "function") hit.scrollIntoView({block: "center"});
    hit.classList.add("th-jump-hit");
    if (typeof setTimeout === "function") setTimeout(() => hit.classList.remove("th-jump-hit"), 1800);
  }

  /* A closed thread with nothing said since the close is "quiet" and waits
     under the list (claunch-8aw16.16). The count can also be *unknown*: a
     remote thread's host older than claunch-b4myo sends no seqs, and the
     store answers new_posts null. Null is not zero -- folding an unknown
     row would hide posts nobody counted -- so only a known count of zero
     makes a row quiet. The threads page uses the same rule (splitClosed in
     threads-history.js). */
  function closedQuiet(t) {
    if (!t || t.status !== "closed") return false;
    const np = t.new_posts;
    if (np === null || np === undefined || np === "") return false;
    const n = Number(np);
    return Number.isFinite(n) && n <= 0;
  }

  function renderList(side, threads, read) {
    const guestOf = (list && list.guest_threads) || [];
    const fresh = unseen(threads.concat(guestOf), read);
    side.replaceChildren();
    const add = node("button", "term-btn th-new", composing ? "취소" : "+ 새 쓰레드");
    add.type = "button";
    add.addEventListener("click", () => {
      composing = !composing;
      composeQa = null;
      quotedFrom = null;
      forkOn = false;
      forkOwner = "copy";
      if (composing) loadForkCap();
      render();
    });
    side.append(add);
    if (composing) {
      const form = node("div", "th-newform");
      const title = node("input", "th-title-input");
      title.placeholder = "주제(선택) — 비우면 Thread #N, qa-xxxxxxxx를 넣으면 그 QA 질문과 연결";
      title.value = drafts.get("\u0000title") || "";
      title.addEventListener("input", () => drafts.set("\u0000title", title.value));
      let about = null;
      if (composeQa) {
        about = node("div", "th-about");
        about.append(node("span", "th-link-chip", `다루는 질문 · ${composeQa.id} ${excerpt(composeQa.title, 40)}`));
        const drop = node("button", "term-btn th-about-drop", "연결 해제");
        drop.type = "button";
        drop.addEventListener("click", () => { composeQa = null; render(); });
        about.append(drop);
      }
      // The message this thread is started from (claunch-vkkmp.1.1.1): the
      // same chip as the QA link above -- what the form is about, with a way
      // to take it back off. It clears only the quote; the form stays open,
      // because a thread about nothing is still a thread the user may want.
      let quoteChip = null;
      if (quotedFrom) {
        quoteChip = node("div", "th-about th-about-from");
        const said = quotedFrom.excerpt ? ` ${excerpt(quotedFrom.excerpt, 40)}` : "";
        quoteChip.append(node("span", "th-link-chip", `인용한 메시지 · ${quotedFrom.id}${said}`));
        const drop = node("button", "term-btn th-about-drop", "연결 해제");
        drop.type = "button";
        drop.title = "이 메시지를 인용하지 않고 새 쓰레드를 시작합니다";
        drop.addEventListener("click", () => { quotedFrom = null; render(); });
        quoteChip.append(drop);
      }
      const go = node("button", "term-btn th-send");
      go.type = "button";
      paintStart(go);
      const submit = () => {
        if (inflight.has("")) return;
        create(title.value.trim(), first.value.trim());
        paintStart(go);   // off and 여는 중… while the post is out
      };
      go.addEventListener("click", submit);
      // Enter sends and Shift+Enter/Ctrl+J break the line, as in a thread's
      // own composer (claunch-3y0px).
      const first = textBox("th-text", "", "첫 메시지(선택) — 세션에 전달됩니다. 이미지는 붙여넣기·끌어다 놓기", submit);
      title.addEventListener("keydown", (e) => { if (sendKey(e)) { e.preventDefault(); first.focus(); } });
      dropTarget(form, "");
      // One row for the form's buttons (claunch-o1wg6): the two attach
      // buttons lead it, 시작 sits at the right end.
      const foot = node("div", "th-newform-foot");
      foot.append(...pickButton(""), go);
      form.append(title, ...(about ? [about] : []), ...(quoteChip ? [quoteChip] : []),
                  first, strip(""), muteRow(), forkRow(), foot);
      side.append(form);
      if (!title.value) setTimeout(() => title.focus(), 0);
    }
    // The ask cards only while something waits (claunch-6djkn): the tab is
    // offered by count, and a mode left on with nothing in it falls back to
    // the thread list rather than showing an empty column nobody asked for.
    const asks = (list && list.asks) || [];
    if (sideMode === "asks" && !asks.length) sideMode = "threads";
    side.append(sideTabs(threads, asks));
    if (sideMode === "asks") {
      side.append(askCards(asks));
      return;
    }
    // Closed threads nothing was said in since the close (claunch-8aw16.16)
    // are not part of the list: they wait under it, counted, behind one
    // toggle. A closed thread that did take messages stays in the list with
    // 「닫힘 · 새 글 N」 -- the person asked for that case to stay visible.
    // A remote thread whose host never sent its seqs has no count at all
    // (new_posts null, claunch-b4myo): unknown is not zero, so it is not
    // folded -- folding it would hide posts nobody counted.
    const quietClosed = threads.filter(closedQuiet);
    const live = threads.filter((t) => !closedQuiet(t));
    if (!list) {
      // The pane is up before its list (claunch-az31y): unread is not empty.
      side.append(skeletonRows("쓰레드 목록을 불러오는 중…"));
    } else if (!live.length && !quietClosed.length) {
      side.append(node("p", "wf-note", "쓰레드가 없습니다. 주제별로 쓰레드를 열면 세션과 따로 대화할 수 있습니다. 주제와 첫 메시지는 비워 두어도 됩니다."));
    } else {
      const page = listPage(live);
      if (live.length) {
        side.append(listOf(page.shown, fresh));
      } else {
        side.append(node("p", "wf-note", "열린 쓰레드가 없습니다 — 아래 「닫힌 쓰레드」에 있습니다."));
      }
      if (page.more) {
        // Counted over `live`, like the page: the folded closed ones are not
        // rows this button would add (claunch-8aw16.16 review finding).
        const more = node("button", "term-btn th-more", `쓰레드 더 보기 (${live.length - page.shown.length}개)`);
        more.type = "button";
        // The button and the scroll both grow the page: whichever the reader
        // reaches first (claunch-jfb6u).
        const grow = () => {
          listShown += PAGE_THREADS;
          const box = host && host.querySelector(".th-side");
          if (box) sideScroll = Number(box.scrollTop) || 0;
          drawn.side = "";
          render();
          const after = host && host.querySelector(".th-side");
          if (after) after.scrollTop = sideScroll;
        };
        more.addEventListener("click", grow);
        side.append(more);
      }
      // The folded section (claunch-8aw16.16). Shut by default: the point of
      // closing a thread is a shorter list. Its rows are the same rows, so a
      // press opens one as it always did; the toggle redraws only this list.
      if (quietClosed.length) {
        const open = closedListOpen;
        const toggle = node("button", "term-btn th-closed-toggle",
          open ? `닫힌 쓰레드 ${quietClosed.length}개 접기` : `닫힌 쓰레드 ${quietClosed.length}개 펼치기 ▾`);
        toggle.type = "button";
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
        toggle.title = "닫힌 쓰레드입니다. 닫힌 뒤 새 글이 있는 쓰레드는 여기 접히지 않고 위 목록에 남습니다";
        toggle.addEventListener("click", () => {
          closedListOpen = !closedListOpen;
          drawn.side = "";
          render();
          const box = host && host.querySelector(".th-side");
          if (box) box.scrollTop = sideScroll;
        });
        side.append(toggle);
        if (open) {
          const sec = node("div", "th-closed-sec");
          sec.append(listOf(quietClosed, fresh));
          side.append(sec);
        }
      }
      // The column scrolls to its end: draw the next page. Wired once per
      // column node -- replaceChildren leaves the node itself in the page,
      // so a listener added here on every redraw would stack.
      if (!side._pageWired && typeof side.addEventListener === "function") {
        side._pageWired = true;
        side.addEventListener("scroll", () => {
          const top = Number(side.scrollTop) || 0;
          const height = Number(side.scrollHeight) || 0;
          const seen = Number(side.clientHeight) || 0;
          // The page grows over the rows this list draws -- the folded
          // closed ones are not among them (claunch-8aw16.16).
          const all = live;
          if (!height || height <= seen || top + seen < height - SCROLL_SLACK) return;
          if (!listPage(all).more) return;
          listShown += PAGE_THREADS;
          sideScroll = top;
          drawn.side = "";
          render();
        });
      }
    }
    if (guestOf.length) {
      const sec = node("div", "th-guest-sec");
      sec.append(node("h4", "th-guest-head", `초대된 쓰레드 ${guestOf.length}`));
      sec.append(node("p", "th-guest-note", "다른 세션이 이 세션을 게스트로 초대한 쓰레드입니다. 역할은 각 쓰레드의 지시문을 따릅니다."));
      sec.append(listOf(guestOf, fresh, true));
      side.append(sec);
    }
  }

  /* The header's ☆/★ (claunch-8aw16.12): one press marks or unmarks the
     thread as the person's favorite. The list row is the answer: this
     daemon keeps the mark, and the list is read again after every press.
     The conversation's own read is the fallback only -- a remote guest
     thread's read comes from its host, whose `favorite` is that host's
     person's, not this one's. */
  function favoriteOf(t) {
    const row = allThreads(list).find((x) => x.id === (t && t.id));
    if (row) return !!row.favorite;
    return !!(t && t.favorite);
  }

  function favoriteButton(t) {
    const on = favoriteOf(t);
    const fav = node("button", "term-btn th-fav-toggle", on ? "★" : "☆");
    fav.type = "button";
    fav.setAttribute("aria-label", "즐겨찾기");
    fav.title = on
      ? "즐겨찾기한 쓰레드입니다. 누르면 즐겨찾기에서 뺍니다"
      : "누르면 즐겨찾기에 넣습니다 — 쓰레드 페이지의 「즐겨찾기만」에서 모아 봅니다";
    fav.setAttribute("aria-pressed", on ? "true" : "false");
    fav.disabled = inflight.has(`fav:${t.id}`);
    fav.addEventListener("click", () => {
      const key = `fav:${t.id}`;
      if (inflight.has(key)) return;
      inflight.add(key);
      render();
      setFavorite(t.id, !on).finally(() => { inflight.delete(key); render(); });
    });
    return fav;
  }

  function listOf(threads, fresh, guest = false) {
    const ul = node("ul", guest ? "th-list th-list-guest" : "th-list");
    for (const t of threads) {
      const li = node("li", "th-item");
      li.classList.toggle("on", t.id === current);
      li.classList.toggle("closed", t.status === "closed");
      li.classList.toggle("unseen", fresh.has(t.id));
      li.dataset.id = t.id;
      const top = node("div", "th-item-top");
      if (t.favorite) {
        const f = node("span", "th-fav-mark", "★");
        f.title = "즐겨찾기 — 쓰레드 페이지의 「즐겨찾기만」에서 모아 봅니다";
        top.append(f);
      }
      top.append(node("span", "th-item-title", t.title));
      if (t.status === "closed") {
        // A closed thread that took messages after the close says so
        // (claunch-8aw16.16): it is in this list for that reason, and the
        // number is what the person would otherwise have to open it to find.
        const n = Number(t.new_posts) || 0;
        if (n > 0) {
          const c = node("span", "th-chip th-chip-newposts", `닫힘 · 새 글 ${n}`);
          c.title = `닫힌 뒤 ${n}개의 글이 더 들어왔습니다 — 닫힘은 유지됩니다(사용자가 답하면 다시 열립니다)`;
          top.append(c);
        } else {
          top.append(node("span", "th-chip", "닫힘"));
        }
      }
      if (t.muted) {
        const m = node("span", "th-chip th-chip-muted", "🔕");
        m.title = "알림 끔 — 이 쓰레드의 메시지는 알림 카드를 띄우지 않습니다";
        top.append(m);
      }
      if (guest) {
        top.append(node("span", "th-chip th-chip-owner", t.session));
        /* How much the owner wrote since the guest last read (claunch-p9wes.1):
           the owner's replies are not typed into the guest, so this is its
           cue to read the thread again. */
        const n = (t.guest && t.guest.owner_unread) || 0;
        if (n > 0) {
          const c = node("span", "th-chip th-chip-unread", `답글 ${n}`);
          c.title = `마지막으로 읽은 뒤 ${t.session}이(가) 쓴 글 ${n}개`;
          top.append(c);
        }
      } else if ((t.guests || []).length) {
        const g = node("span", "th-chip th-chip-guests", `게스트 ${t.guests.length}`);
        g.title = t.guests.map((x) => x.session).join("\n");
        top.append(g);
      }
      if ((t.links || []).length) {
        const q = node("span", "th-chip th-chip-qa", `QA ${t.links.length}`);
        q.title = t.links.map(linkLabel).join("\n");
        top.append(q);
      }
      if (fresh.has(t.id)) top.append(node("span", "th-dot", "●"));
      li.append(top);
      // The session's own summary of what the thread is about now
      // (claunch-f9q9z), under the title it never rewrites.
      if (t.topic_summary) {
        const sum = node("div", "th-item-topic", t.topic_summary);
        sum.title = (t.topic_by === "user" ? "사용자 요약" : "세션 요약") + (t.topic_at ? ` · ${t.topic_at}` : "");
        li.append(sum);
      }
      if (t.last) {
        li.append(node("div", "th-item-last", `${speaker(t.last, t.session)}: ` + lastLine(t.last)));
      }
      li.title = guest
        ? `${t.id} · ${t.session}의 쓰레드 · 게스트로 초대됨` + (t.guest && t.guest.invited_by ? ` (${t.guest.invited_by === "user" ? "사용자" : t.guest.invited_by})` : "")
        : `${t.id} · ${t.opened_by === "agent" ? "세션이 연 쓰레드" : "내가 연 쓰레드"}`;
      li.addEventListener("click", () => {
        if (current === t.id) return;
        if (renaming) { renaming = ""; drafts.delete(RENAME); }
        seenJump = null;       // the highlight belongs to the ask card, not this row
        missing = "";
        current = t.id;
        convo = cachedConvo(t.id);
        // Drawn now, not when the read answers: the row is marked and the
        // right half shows what was read last or that it is being read
        // (claunch-az31y).
        render();
        load(false, true);     // a thread the person opened: not behind the page's batch
      });
      li.addEventListener("dblclick", () => {
        missing = "";
        if (current !== t.id) { current = t.id; convo = cachedConvo(t.id); load(); }
        startRename(t.id);
      });
      ul.append(li);
    }
    return ul;
  }

  /* Is the message list scrolled to its end? The slack keeps a reader who is
     a few pixels short of the floor following new messages (claunch-br084.1).
     A box the harness stubs without a clientHeight reads as "at the end",
     which is the behaviour a fresh conversation has. */
  const SCROLL_SLACK = 24;
  // How close to the top counts as "scrolled up to ask for more"
  // (claunch-jfb6u). Kept small: the list starts at its end, so a reader who
  // has not scrolled is nowhere near it.
  const SCROLL_TOP_SLACK = 8;
  function nearBottom(box) {
    if (!box) return true;
    const height = typeof box.scrollHeight === "number" ? box.scrollHeight : 0;
    const shown = typeof box.clientHeight === "number" ? box.clientHeight : 0;
    const top = typeof box.scrollTop === "number" ? box.scrollTop : 0;
    return top + shown >= height - SCROLL_SLACK;
  }

  function renderConvo(main, holdRow) {
    if (!convo) {
      // A chosen thread on its way, or a list not read yet: the half is
      // held with a skeleton of the conversation rather than an invitation
      // to choose.
      const waiting = !!current || !list;
      main.replaceChildren(waiting ? skeletonConvo()
                                   : node("p", "wf-note", "왼쪽에서 쓰레드를 고르거나 새 쓰레드를 여세요."));
      return;
    }
    const t = convo.thread;
    const tags = guestTags(t);
    const head = node("div", "th-convo-head");
    if (renaming === t.id) {
      const box = node("input", "th-rename-input");
      box.value = drafts.has(RENAME) ? drafts.get(RENAME) : t.title;
      box.placeholder = "쓰레드 주제";
      box.title = "Enter 저장 · Esc 취소 · qa-xxxxxxxx를 넣으면 그 QA 질문과 연결";
      box.addEventListener("input", () => drafts.set(RENAME, box.value));
      const save = () => rename(t.id, box.value.trim(), t.title);
      box.addEventListener("keydown", (e) => {
        if (sendKey(e)) { e.preventDefault(); save(); }
        else if (e.key === "Escape") { e.preventDefault(); stopRename(); }
      });
      const ok = node("button", "term-btn th-rename-save", inflight.has(RENAME) ? "저장 중…" : "저장");
      ok.type = "button";
      ok.disabled = inflight.has(RENAME);
      ok.addEventListener("click", save);
      const no = node("button", "term-btn th-rename-cancel", "취소");
      no.type = "button";
      no.addEventListener("click", stopRename);
      head.append(box, ok, no);
    } else {
      const title = node("h3", "th-convo-title", t.title);
      title.title = "눌러서 주제 수정";
      title.addEventListener("click", () => startRename(t.id));
      const edit = node("button", "th-rename-btn", "✎");
      edit.type = "button";
      edit.title = "주제 수정";
      edit.setAttribute("aria-label", "주제 수정");
      edit.addEventListener("click", () => startRename(t.id));
      // The person's own refresh of the summary (claunch-f9q9z.1): the
      // session rewrites what the thread is about, and the pane says the
      // request went out. Drawn whether or not a summary exists yet -- the
      // threads that need it most are the ones with nothing written, and
      // this is the only way to ask for a first one. A remote guest's
      // thread keeps its session on the other daemon, so the button is
      // hidden there with the rest (style.css's `.th-pane.th-remote` rule).
      const refresh = node("button", "th-topic-refresh", "↻");
      refresh.type = "button";
      refresh.title = "주제 요약을 다시 쓰라고 이 쓰레드의 세션에 요청합니다";
      refresh.setAttribute("aria-label", "주제 요약 갱신 요청");
      refresh.disabled = inflight.has(topicAskKey(t.id));
      refresh.addEventListener("click", () => refreshTopic(t.id));
      const asked = topicAskedText(t.id);
      head.append(title, edit, refresh, node("span", "th-meta", t.id));
      if (asked) head.append(node("span", "th-topic-asked", asked));
      // What the thread is about now, as its session wrote it (claunch-f9q9z).
      // A field of its own: the title above is the name the person (or the
      // opener) gave it and the session never rewrites it, so the two are
      // drawn side by side and the label says which is which.
      if (t.topic_summary) {
        const topic = node("div", "th-topic");
        const who = t.topic_by === "user" ? "사용자 요약" : "세션 요약";
        topic.append(node("span", "th-topic-label", who + " ·"), node("span", "th-topic-text", " " + t.topic_summary));
        topic.title = who + " (제목은 그대로 둡니다)" + (t.topic_at ? ` · ${t.topic_at}` : "");
        head.append(topic);
      }
    }
    // The head's actions are glyphs with their names in title and aria-label
    // (claunch-8aw16.12.1.1): the labels were what squeezed the title to
    // 277px at 1200px. Each glyph stays distinct from the two quiet marks
    // beside the title (✎ rename, ↻ topic refresh) — resend is ↪ and asks
    // for the last user message again, a different request from ↻.
    // Close sits last in the group: a bare ✕ next to the title would read as
    // a delete, and its undo (↺) only stands there once the thread is closed.
    const toggle = node("button", "term-btn th-status-toggle", t.status === "closed" ? "↺" : "✕");
    toggle.type = "button";
    toggle.title = t.status === "closed"
      ? "닫힌 쓰레드를 다시 엽니다"
      : "이 쓰레드를 닫습니다 — 새 메시지가 오면 다시 열립니다";
    toggle.setAttribute("aria-label", t.status === "closed" ? "쓰레드 다시 열기" : "쓰레드 닫기");
    toggle.addEventListener("click", () => setStatus(t.id, t.status === "closed" ? "reopen" : "close"));
    // One press mutes or unmutes the thread's notice cards (claunch-1a6ol).
    // The bell keeps one accessible name and reports its state through
    // aria-pressed, the way a toggle is read out.
    const mute = node("button", "term-btn th-mute-toggle", t.muted ? "🔕" : "🔔");
    mute.type = "button";
    mute.setAttribute("aria-label", "쓰레드 알림");
    mute.title = t.muted
      ? "알림 카드가 꺼져 있습니다(질문과 @user 메시지는 예외). 누르면 다시 켭니다"
      : "누르면 이 쓰레드의 메시지로 알림 카드를 띄우지 않습니다(질문과 @user 메시지는 예외)";
    mute.setAttribute("aria-pressed", t.muted ? "true" : "false");
    mute.addEventListener("click", () => setStatus(t.id, t.muted ? "unmute" : "mute"));
    const fav = favoriteButton(t);
    const askQa = node("button", "term-btn th-ask-qa", "❓");
    askQa.type = "button";
    askQa.setAttribute("aria-label", "QA로 정리 요청");
    askQa.title = "세션에게 이 쓰레드에서 결정할 것을 QA 질문으로 올리라고 요청합니다. " +
      "입력창에 쓴 내용이 있으면 그 내용을 함께 보냅니다.";
    askQa.disabled = inflight.has(t.id);
    askQa.addEventListener("click", () => {
      const box = main.querySelector(".th-compose textarea");
      const v = ((box && box.value) || "").trim();
      send(t.id, v || ASK_QA_TEXT, true);
    });
    const inv = node("button", "term-btn th-invite", "👤+");
    inv.type = "button";
    inv.setAttribute("aria-label", "게스트 초대");
    inv.title = "다른 세션을 이 쓰레드에 게스트로 초대합니다. 게스트는 리뷰와 조언만 하고 작업을 직접 하거나 QA 도구를 쓰지 않습니다.";
    inv.addEventListener("click", () => { inviting = inviting === t.id ? "" : t.id; drafts.delete(INVITE); render(); });
    // The top-right resend (claunch-tpbqz): the thread's latest user message
    // re-typed into the sessions it names. For the loss it exists for --
    // accepted by the daemon, never typed into a hung or restarted harness --
    // the lost one is almost always the last one; any older message gets
    // the same action from its bubble's hover buttons.
    const lastUserMsg = [...(convo.messages || [])].reverse().find((m) => m.author === "user");
    const again = node("button", "term-btn th-resend", "↪");
    again.type = "button";
    again.setAttribute("aria-label", "재전송");
    again.title = "마지막 사용자 메시지를 세션에 다시 전달합니다 — daemon에 도착했으나 하네스에 전달되지 못해 유실된 경우에 쓰세요.";
    again.disabled = !lastUserMsg || inflight.has(`resend:${t.id}:${lastUserMsg.seq}`);
    again.addEventListener("click", () => lastUserMsg && resendMessage(t.id, lastUserMsg.seq));
    // The actions are one group (claunch-tcofp): the head wraps as a
    // whole at a narrow width, and a group wraps and right-aligns as a unit
    // instead of each button finding its own line.
    const acts = node("div", "th-convo-acts");
    const child = node("button", "term-btn th-child-guest", "🤖+");
    child.type = "button";
    child.setAttribute("aria-label", "child guest 생성");
    child.title = "Spawn child 폼에서 자식을 생성하고 이 쓰레드에 게스트로 초대합니다.";
    child.disabled = typeof globalThis.openThreadChildGuest !== "function";
    child.addEventListener("click", () => globalThis.openThreadChildGuest(t));
    acts.append(mute, fav, askQa, inv, child, again, toggle);
    head.append(acts);

    let guests = null;
    // What the row shows, so a held row is dropped the moment it would be
    // stale (a guest arrived, a role was saved, the invite box opened or
    // closed). Without this the row would wait for the focus to move too --
    // the same staleness the panel-wide skip caused, one node down.
    const rowSig = JSON.stringify([t.guests || [], t.session, inviting === t.id, briefing,
                                   (guestPresets || []).length, remoteCands, !!remote]);
    // A focused select holds its row, not the panel (review, claunch-w5i49):
    // the row that is on screen stays the very node, so the popup it owns is
    // not closed by a redraw, and everything else still draws.
    const heldRow = holdRow && main.querySelector ? main.querySelector(".th-guests") : null;
    if (heldRow && heldRow._rowSig === rowSig) guests = heldRow;
    else if ((t.guests || []).length || inviting === t.id || t.session !== name) {
      guests = node("div", "th-guests");
      // The owner is named first, ahead of every guest (claunch-4jub5): the
      // reader sees whose thread this is before the sessions it invited, and
      // each name is a button that writes its mention into the composer.
      if (t.session) guests.append(partyName(main, t.session, false));
      if (t.session !== name) {
        const me = (t.guests || []).find((g) => g && g.session === name);
        const role = node("span", "th-guest-role", `${t.session}의 쓰레드 · ${name}는 게스트(${(me && me.role) || "리뷰·조언"})`);
        if (me && me.brief) role.title = me.brief;
        guests.append(role);
      }
      let editing = null;   // the guest whose role editor is open in this thread
      for (const g of t.guests || []) {
        const chip = node("span", "th-guest-chip");
        const mark = guestMark(tags.get(g.session));
        if (mark) chip.append(mark);
        chip.append(partyName(main, g.session, true));
        chip.title = `게스트 · ${g.invited_by === "user" ? "사용자가" : g.invited_by + "가"} 초대`;
        // Its role (claunch-c6uni): the preset's name, the brief on hover,
        // and a click opens the editor that rewrites it.
        const roleKey = `${t.id}\u0000${g.session}`;
        const rb = node("button", "th-guest-role-btn", g.role || "리뷰·조언");
        rb.type = "button";
        rb.title = (g.brief ? g.brief + "\n\n" : "기본 역할(리뷰·조언)\n\n") + "눌러서 이 게스트의 역할 지시문을 바꿉니다 — 바꾸면 게스트 세션에 새 지시문이 전달됩니다";
        rb.disabled = !!remote;
        rb.addEventListener("click", () => {
          if (briefing === roleKey) { briefing = ""; briefDrafts.delete(roleKey); }
          else {
            briefing = roleKey;
            const pid = g.preset || "reviewer";
            const shown = g.brief ? g.brief.split("{owner}").join(t.session) : presetText(pid, t.session);
            briefDrafts.set(roleKey, g.brief
              ? {preset: pid, text: shown, owner: t.session, stored: g.brief, storedPreset: pid, shown}
              : {preset: pid, text: shown, owner: t.session, auto: true});
          }
          render();
        });
        chip.append(rb);
        if (briefing === roleKey) editing = g;
        const x = node("button", "th-guest-x", "×");
        x.type = "button";
        x.title = `${g.session}를 게스트에서 뺍니다`;
        x.setAttribute("aria-label", x.title);
        x.addEventListener("click", () => uninvite(t.id, g.session));
        chip.append(x);
        guests.append(chip);
      }
      if (editing) {
        const key = `${t.id}\u0000${editing.session}`;
        const row = node("div", "th-brief-row");
        row.append(node("span", "th-brief-head", `${editing.session}의 역할`), briefEditor(key, t.session));
        const save = node("button", "term-btn th-brief-save", inflight.has(key) ? "저장 중…" : "역할 저장");
        save.type = "button";
        save.disabled = inflight.has(key);
        save.dataset.key = key;
        save.addEventListener("click", () => saveBrief(t.id, editing.session, t.session));
        const cancel = node("button", "term-btn th-brief-cancel", "취소");
        cancel.type = "button";
        cancel.addEventListener("click", () => { briefing = ""; briefDrafts.delete(key); render(); });
        row.append(save, cancel);
        guests.append(row);
      }
      if (inviting === t.id) {
        const box = node("input", "th-invite-input");
        box.placeholder = "초대할 세션 이름 (다른 데몬: 세션@데몬)";
        box.title = "이 데몬의 세션 이름, 또는 메시로 연결된 다른 데몬의 세션을 세션@데몬으로 적습니다";
        // Members of linked daemons, as `<session>@<machine>` (claunch-zh0l8).
        const cands = node("datalist", "th-invite-cands");
        cands.id = "th-invite-cands";
        for (const c of remoteCands || []) {
          const o = node("option");
          o.value = c;
          cands.append(o);
        }
        box.setAttribute("list", cands.id);
        if (remoteCands === null) loadRemoteCands();
        box.value = drafts.get(INVITE) || "";
        box.addEventListener("input", () => drafts.set(INVITE, box.value));
        const go = () => invite(t.id, box.value.trim(), t.session);
        box.addEventListener("keydown", (e) => {
          if (sendKey(e)) { e.preventDefault(); go(); }
          else if (e.key === "Escape") { e.preventDefault(); inviting = ""; drafts.delete(INVITE); render(); }
        });
        const ok = node("button", "term-btn th-invite-go", inflight.has(INVITE) ? "초대 중…" : "초대");
        ok.type = "button";
        ok.disabled = inflight.has(INVITE);
        ok.addEventListener("click", go);
        guests.append(box, ok, cands);
        // The guest's first request (claunch-8aw16.13): what it is asked to
        // do, posted as a message naming it once it is seated. Optional --
        // empty invites as before.
        const ask = node("textarea", "th-invite-request");
        ask.rows = 2;
        ask.placeholder = "첫 요청 (선택) — 초대와 함께 게스트에게 전합니다";
        ask.title = "적으면 게스트를 초대한 뒤 그 문구를 @게스트 멘션 메시지로 남깁니다";
        ask.value = requestDrafts.get(INVITE) || "";
        ask.addEventListener("input", () => requestDrafts.set(INVITE, ask.value));
        guests.append(ask);
        // The guest's role (claunch-c6uni): a preset and its editable words.
        // Not offered for another daemon's member -- roles stay on this one.
        if (!remote) guests.append(briefEditor(INVITE, t.session));
        // The owner's parent and children, one click each (claunch-y8fxa).
        for (const [rel, who] of kinCandidates(t)) {
          const b = node("button", "term-btn th-kin-invite", `${rel === "parent" ? "부모" : "자식"} · ${who}`);
          b.type = "button";
          b.dataset.session = who;
          b.title = `${t.session}의 ${rel === "parent" ? "부모" : "자식"} 세션 ${who}를 게스트로 초대합니다`;
          b.disabled = inflight.has(INVITE);
          b.addEventListener("click", () => invite(t.id, who, t.session));
          guests.append(b);
        }
        // The name box takes the focus as the invite opens, and keeps it
        // through a redraw of the row while it is typed into (claunch-w5i49).
        // A person already in one of the row's fields is not moved: the row
        // on screen is the previous one (this `guests` node is not attached
        // yet), so the check reads the active element's class, not this node
        // (review, claunch-w5i49). A box that holds a name and is not being
        // typed in leaves the focus alone (the button it waits on says what
        // is out).
        const someoneIn = typeof document !== "undefined" && guestFieldName(main);
        if (!box.value.trim() && !someoneIn) setTimeout(() => box.focus(), 0);
      }
    }

    // Closed questions stay folded behind a toggle until it is pressed
    // (claunch-cedjc); the box scrolls inside a capped height in the
    // stylesheet. The toggle redraws only this box, so the conversation
    // keeps its scroll position.
    let links = null;
    if ((t.links || []).length) {
      links = node("div", "th-links");
      const drawLinks = () => {
        const open = unfolded.has(t.id);
        const {shown, folded} = splitLinks(t.links, open);
        const chips = shown.map((link) => {
          const chip = node("button", `th-link-chip qa-st-${link.status}`, linkLabel(link));
          chip.type = "button";
          chip.disabled = link.status === "deleted" || !onQuestion;
          chip.title = link.status === "deleted" ? "삭제된 질문" : "QA 카드로 이동";
          chip.addEventListener("click", () => onQuestion && onQuestion(link.id));
          return chip;
        });
        if (folded) {
          const more = node("button", "th-links-fold", open ? `닫힌 질문 ${folded}개 접기 ▴` : `닫힌 질문 ${folded}개 펼치기 ▾`);
          more.type = "button";
          more.setAttribute("aria-expanded", open ? "true" : "false");
          more.addEventListener("click", () => {
            if (open) unfolded.delete(t.id);
            else unfolded.add(t.id);
            drawLinks();
          });
          chips.push(more);
        }
        links.replaceChildren(...chips);
      };
      drawLinks();
    }

    // A redraw of the thread already on screen keeps its message list in
    // the page and appends only the messages it has not drawn yet
    // (claunch-a69sl). Rebuilding every bubble -- markdown included -- and
    // reading scrollHeight over the fresh list laid the whole conversation
    // out again on each new message or send: 30ms of forced layout and a
    // 41ms commit in the trace. A thread's messages only grow at the end,
    // so the drawn ones stay valid while the last of them is still there.
    // Reduced harnesses whose stub DOM cannot move a node rebuild as before.
    const kept = main.querySelector(".th-messages");
    const n = convo.messages.length;
    const sig = JSON.stringify([entrySig(convo.messages), askInflightSig(convo), cursorSig(t)]);
    const keep = !!kept && kept._thread === t.id && kept._drawn <= n
      && (!kept._drawn || convo.messages[kept._drawn - 1].seq === kept._lastSeq)
      && kept._entrySig === sig
      && typeof main.insertBefore === "function" && typeof kept.removeChild === "function";
    // A redraw keeps the reader's place (claunch-br084.1): someone reading
    // further up should not be pulled to the bottom because a guest or
    // another session wrote. Only a reader already at the bottom follows the
    // new message; a thread opened or switched to still starts at the end.
    const follow = keep ? nearBottom(kept) : true;
    const msgs = keep ? kept : node("div", "th-messages");
    const from = keep ? kept._drawn : 0;
    // The page before what is held (claunch-jfb6u). The bar sits above the
    // list, outside it: the list's own append-only bookkeeping counts its
    // children (_drawn), so anything added there would be read as a message.
    // Scrolling the list to its top asks for the page too; the scroll
    // listener is attached once per list node, not once per redraw.
    // `older` is the store's answer (has_older); a copy kept before this
    // existed carries none and draws no bar until it is read again.
    let olderBar = null;
    if (convo.older === true) {
      olderBar = node("button", "th-older term-btn", "이전 메시지 더 보기");
      olderBar.type = "button";
      olderBar.addEventListener("click", () => { loadOlder().then(() => render()); });
    }
    if (!msgs._scrollWired && typeof msgs.addEventListener === "function") {
      msgs._scrollWired = true;
      // Throttled by loadOlder itself: one read out at a time.
      msgs.addEventListener("scroll", () => {
        if (!msgs.scrollTop || Number(msgs.scrollTop) > SCROLL_TOP_SLACK) return;
        loadOlder().then((got) => { if (got) render(); });
      });
    }
    // The pending bubble and the empty note always sit after the messages.
    if (keep) while (msgs.childNodes.length > from) msgs.removeChild(msgs.lastChild);
    // The strips go inside the message's own row, under it, and not as rows of
    // their own: the list is append-only and counts its children as messages
    // (_drawn). A cursor change redraws the list through ``sig`` above.
    const cursors = cursorMarks(t, convo.messages);
    const marked = (row, m) => {
      const here = cursors.get(Number(m.seq));
      if (here && row && typeof row.append === "function") {
        row.classList.add("th-has-cursor");
        row.append(cursorStrip(here));
      }
      return row;
    };
    for (const m of convo.messages.slice(from)) {
      if (m.kind === "ask") { msgs.append(marked(askBubble(t, m), m)); continue; }
      if ((m.data || {}).fleet_proposal) { msgs.append(marked(proposalBubble(t, m), m)); continue; }
      const tag = m.author === "guest" ? tags.get(m.guest) : null;
      msgs.append(marked(bubble(m.author, m.body, stamp(m.at), "", (m.images || []).map((i) => imageSrc(t.id, i.name)),
                         m.files || [], t.id, speaker(m, t.session), msgActions(t.id, m), msgFlag(m), tag,
                         msgExtra(t, m),
                         m.id ? [replyButton(t.id, m, t), quoteButton(t.id, m, t)] : null), m));
    }
    msgs._thread = t.id;
    msgs._drawn = n;
    msgs._lastSeq = n ? convo.messages[n - 1].seq : null;
    msgs._entrySig = sig;
    const out = pending.get(t.id);
    if (out) {
      // A restored draft has no object URLs for its images; the count says
      // one was there and that the message itself is not lost.
      const text = out.text || (out.imageCount ? `이미지 ${out.imageCount}장` : "");
      const state = out.failed ? "failed" : out.restored ? "draft" : "sending";
      msgs.append(bubble("user", text, "", state, out.images || [], out.files || []));
    }
    if (!n && !out) {
      msgs.append(node("p", "th-empty", "아직 메시지가 없습니다. 아래 입력창에 첫 메시지를 쓰세요."));
    }

    const sending = inflight.has(t.id);
    const compose = node("div", "th-compose");
    const submit = () => {
      const v = box.value.trim();
      if (v || (attached.get(t.id) || []).length) send(t.id, v);
    };
    const nGuests = (t.guests || []).length;
    const box = textBox("th-text", t.id, nGuests ? `${t.session}와 게스트 ${nGuests}명에게 보내기` : `${t.session || name}에게 보내기`,
                        submit, 1);
    const target = replying.get(t.id);
    if (target) {
      const chip = node("div", "th-reply-chip");
      chip.append(node("span", "th-reply-to", `${target.who || target.id}에게 답장`),
                  node("span", "th-reply-id", target.id));
      if (target.excerpt) chip.append(node("span", "th-reply-excerpt", target.excerpt));
      const drop = node("button", "th-reply-cancel", "×");
      drop.type = "button";
      drop.title = "답장 취소";
      drop.addEventListener("click", () => { replying.delete(t.id); render(); });
      chip.append(drop);
      compose.append(chip);
    }
    const foot = node("div", "th-compose-foot");
    foot.append(...pickButton(t.id), node("span", "th-hint", "Enter 전송 · Shift+Enter/Ctrl+J 줄바꿈 · markdown 지원 · 이미지 붙여넣기 · 📎 파일 첨부"));
    const go = node("button", "term-btn th-send", sending ? "전송 중…" : "보내기");
    go.type = "button";
    go.disabled = sending;
    go.addEventListener("click", submit);
    foot.append(go);
    dropTarget(compose, t.id);
    compose.append(strip(t.id), box, foot);

    // Where this thread came from (claunch-vkkmp.1.1.1): the message it was
    // started from, above the conversation and outside the message list, so
    // a thread opened with no first message still shows it.
    const fromBox = quoteBox(t);
    // Stamp what this row shows, so the next redraw can tell whether the row
    // it is holding is still current.
    if (guests) guests._rowSig = rowSig;
    // A held row is attached already, and a browser drops the focus the
    // moment a node leaves the document: neither branch below may take it
    // out of the page -- not through `removeChild` and not through
    // `replaceChildren` (review, claunch-w5i49, found with playwright: the
    // harness's DOM has no focus loss, so it could not see this).
    const held = !!guests && guests.parentNode === main;
    if (held) {
      // Everything but the held row (and the kept list, when it is kept) is
      // replaced. Both are already in the page and must stay there, and the
      // row is never moved -- only the head goes in front of it. The rest is
      // put back in the same order the other branches use: links, quote and
      // the older bar ABOVE the list, the composer below it (review,
      // claunch-w5i49: appending them after a kept list put the links under
      // the messages). `compose` is detached by the loop above, so it is
      // re-attached first and then used as the anchor -- anchoring on it
      // before that throws NotFoundError.
      const stay = keep ? msgs : null;
      for (const c of Array.from(main.childNodes)) if (c !== guests && c !== stay) main.removeChild(c);
      main.insertBefore(head, guests);
      main.append(compose);
      if (!keep) main.insertBefore(msgs, compose);
      for (const n of [links, fromBox, olderBar]) if (n) main.insertBefore(n, msgs);
    } else if (keep) {
      // The kept list is never taken out of the page: a node that leaves
      // and comes back is laid out again whole.
      for (const c of Array.from(main.childNodes)) if (c !== msgs) main.removeChild(c);
      main.insertBefore(head, msgs);
      if (guests) main.insertBefore(guests, msgs);
      if (links) main.insertBefore(links, msgs);
      if (fromBox) main.insertBefore(fromBox, msgs);
      if (olderBar) main.insertBefore(olderBar, msgs);
      main.append(compose);
    } else {
      main.replaceChildren(head, ...(guests ? [guests] : []), ...(links ? [links] : []),
                           ...(fromBox ? [fromBox] : []), ...(olderBar ? [olderBar] : []), msgs, compose);
    }
    // Where the reader was when an older page landed above them
    // (claunch-jfb6u): the list grew by what was prepended, so the same
    // message stays under the eye at the same offset.
    const anchor = scrollAnchor && scrollAnchor.tid === t.id ? scrollAnchor : null;
    if (anchor) scrollAnchor = null;
    if (anchor && msgs.scrollHeight > anchor.height) {
      msgs.scrollTop = anchor.top + (Number(msgs.scrollHeight) - anchor.height);
    } else if (follow) msgs.scrollTop = msgs.scrollHeight;
    else if (typeof kept.scrollTop === "number") msgs.scrollTop = kept.scrollTop;
    const last = convo.messages[convo.messages.length - 1];
    if (last) markRead(t.id, last.seq);
  }

  function askInflightSig(thread) {
    return thread.messages.filter((m) => m.kind === "ask")
      .map((m) => pressOut(`${thread.id}:${m.seq}`));
  }

  function render() {
    if (!host) return;
    let root = host.querySelector(".th-pane");
    if (!root) {
      root = node("div", remote ? "th-pane th-remote" : "th-pane");
      root.append(node("div", "th-head"), node("div", "th-body"));
      const bar = node("div", "th-split");
      bar.title = "끌어서 목록 폭을 바꿉니다 · 두 번 누르면 기본 폭";
      root.lastChild.append(node("div", "th-side"), bar, node("div", "th-main"));
      wireSplit(root, bar);
      host.replaceChildren(root);
    }
    applySideW(root, loadSideW());
    // With no thread on screen there is no conversation to hold the right
    // half for: the list (and the new-thread form) takes the whole width.
    // A thread chosen whose conversation is still being read keeps both
    // halves, its half saying so, and so does a pane whose list has not
    // come yet: the layout stands before the slowest answer (claunch-az31y).
    root.classList.toggle("th-solo", !convo && !current && !!list);
    const head = root.querySelector(".th-head");
    const side = root.querySelector(".th-side");
    const main = root.querySelector(".th-main");
    const threads = (list && list.threads) || [];
    // The list folds only while a conversation is on screen: without one
    // the list is the only thing the pane has to show.
    const folded = loadFold();
    root.classList.toggle("th-folded", folded && !!convo);
    const fold = node("button", "term-btn th-fold", folded ? "▸ 목록" : "◂ 목록");
    fold.type = "button";
    fold.title = folded ? "쓰레드 목록을 다시 펼칩니다" : "쓰레드 목록을 접어 대화에 폭 전체를 씁니다";
    fold.setAttribute("aria-pressed", folded ? "true" : "false");
    fold.disabled = !convo;
    fold.addEventListener("click", () => { saveFold(!loadFold()); render(); });
    let meta;
    if (list) {
      meta = node("span", "th-meta", `열림 ${list.open} · 전체 ${threads.length}`);
    } else {
      meta = node("span", "th-meta th-meta-loading");
      meta.append(skelBar("th-skel-meta"), skelStatus("목록을 불러오는 중…"));
    }
    head.replaceChildren(
      fold,
      node("h2", null, `${name} — 쓰레드`),
      meta,
    );
    if (error) head.append(node("p", "wf-warning", error));
    if (notice) head.append(node("p", "wf-warning", notice));
    if (holdNote) head.append(node("p", "wf-warning th-hold", holdText(holdNote)));
    if (missing) head.append(node("p", "wf-warning th-missing", `쓰레드 ${missing}을(를) 이 세션에서 찾을 수 없습니다. 목록에서 쓰레드를 고르십시오.`));
    // Redraw only what changed, so a poll neither scrolls the reader back
    // to the bottom nor rebuilds what they are typing in.
    const read = loadRead();
    const sideSig = JSON.stringify([!!list, threads, (list && list.guest_threads) || [], (list && list.asks) || [],
                                    current, sideMode, seenJump, composing, composeQa,
                                    quotedFrom, [...unseen(allThreads(list), read)], inflight.has(""),
                                    // a press on an ask card (its pressed button, claunch-5pyem.1) and a
                                    // nudge stop change the card while they are out: the list redraws them
                                    [...inflight].filter((k) => /^(ask|nudge):/.test(k)).sort(),
                                    // both routes, so the gate card's held stop redraws with its mark
                                    [...askPressed].filter(([k]) => pressOut(k)),
                                    (attached.get("") || []).length, forkOn, forkOwner, forkCap]);
    if (!typingIn(side) && (sideSig !== drawn.side || !side.firstChild)) {
      drawn.side = sideSig;
      renderList(side, threads, read);
      // A redraw drops the column's scroll; growing it a page keeps the
      // reader at the rows they were reading, not back at the top
      // (claunch-jfb6u).
      if (sideScroll) { side.scrollTop = sideScroll; sideScroll = 0; }
    }
    const t = convo && convo.thread;
    const editing = !!convo && renaming === convo.id;
    const lastUser = convo && [...convo.messages].reverse().find((m) => m.author === "user");
    const mainSig = JSON.stringify(convo ? [convo.id, t.title, t.status, !!t.muted, favoriteOf(t), t.links || [], t.guests || [],
                                            // the summary the session keeps (claunch-f9q9z) and what
                                            // the pane said about its own refresh (claunch-f9q9z.1):
                                            // both draw in the head, neither moves a message
                                            t.topic_summary || "", t.topic_by || "", t.topic_at || "",
                                            topicAskedText(convo.id),
                                            inviting === convo.id, inflight.has(INVITE), convo.messages.length,
                                            // the bubble's pressed ask button and its failure line (claunch-5pyem.1):
                                            // both routes count, `ask:` answers and `nudge:` stops its reminder
                                            [...inflight].filter((k) => /^(ask|nudge):/.test(k)).sort(),
                                            [...askPressed].filter(([k]) => k.startsWith(`${convo.id}:`)),
                                            [...askErrors].filter(([k]) => k.startsWith(`${convo.id}:`)),
                                            inviting === convo.id ? kinCandidates(t) : null,
                                            // the open role editor and the presets it lists (claunch-c6uni)
                                            briefing.startsWith(convo.id + "\u0000") ? briefing : "",
                                            briefing ? inflight.has(briefing) : false,
                                            (guestPresets || []).length,
                                            entrySig(convo.messages),
                                            askInflightSig(convo),
                                            // the delivery markers and the window their tooltip quotes
                                            // (claunch-lzqdw.1.1): the owner's cursor and `carry_max` are
                                            // not in `t.guests`, so a change of either alone drew nothing
                                            cursorSig(t),
                                            inflight.has(convo.id), pending.get(convo.id) || null,
                                            (attached.get(convo.id) || []).length,
                                            editing, inflight.has(RENAME),
                                            lastUser ? inflight.has(`resend:${convo.id}:${lastUser.seq}`) : false,
                                            replying.get(convo.id) || null]
                                           : ["none", current, !!list]);
    if (mainSig === drawn.main && main.firstChild) return;
    // The guests row is redrawn too (claunch-w5i49): a blanket skip here kept
    // the chips and the role select frozen until the focus left the invite
    // box, which for a person filling it in is a long time. A focused
    // <select> is the exception, and only for the row -- the browser's own
    // popup belongs to the node, and rebuilding it would close the list
    // mid-pick. The rest of the panel draws: a select keeps the focus after
    // its popup closes, so skipping the whole of render() here left the
    // panel frozen for everyone who had just picked a role (review,
    // claunch-w5i49: new messages stopped drawing until the focus moved).
    // Text fields are redrawn and given their focus and caret back after.
    const holdGuests = selectInGuests(main);
    const guestsFocus = typingIn(main.querySelector(".th-guests")) ? guestFieldOf(main) : null;
    const oldTitleBox = main.querySelector(".th-rename-input");
    const titleFocused = !!oldTitleBox && document.activeElement === oldTitleBox;
    drawn.main = mainSig;
    const keep = main.querySelector(".th-compose textarea");
    const focused = keep && document.activeElement === keep;
    renderConvo(main, holdGuests);
    const box = main.querySelector(".th-compose textarea");
    if (box) fit(box);
    // The title box takes the focus when it opens and keeps it through a
    // redraw; the composer keeps it the same way when the focus went there.
    const titleBox = main.querySelector(".th-rename-input");
    if (titleBox && !oldTitleBox) {
      titleBox.focus();
      titleBox.select?.();
    } else if (titleBox && titleFocused) titleBox.focus();
    else if (focused || (focusCompose && convo)) box?.focus();
    else if (guestsFocus) restoreGuestField(main, guestsFocus);
    if (convo) focusCompose = false;
  }

  /* Whether the guests row's focused field is a select: a native popup is the
     node's own, so the row is left alone while one has the focus. Reads the
     row on screen -- during a redraw the new row is not attached yet. */
  function selectInGuests(main) {
    const a = typeof document !== "undefined" ? document.activeElement : null;
    const row = main && main.querySelector ? main.querySelector(".th-guests") : null;
    return !!a && !!row && row.contains(a) && a.tagName === "SELECT";
  }

  /* The class name of the guests-row field that has the focus, or "". The
     row on screen is the previous one while a redraw is being prepared, so
     this reads it from the DOM rather than from the node being built
     (review, claunch-w5i49: `guests.contains()` saw false every time). */
  function guestFieldName(main) {
    const a = typeof document !== "undefined" ? document.activeElement : null;
    const row = main && main.querySelector ? main.querySelector(".th-guests") : null;
    if (!a || !row || !row.contains(a)) return "";
    return String(a.className || "").trim();
  }

  /* What the person had in the guests row when a redraw began: the focused
     field's class names and its draft key (the field's identity when two
     editors are open -- the chip's and the invite box's), and its caret.
     The DOM node itself is replaced by the redraw, so the node is not kept
     (claunch-w5i49). */
  function guestFieldOf(main) {
    const a = typeof document !== "undefined" ? document.activeElement : null;
    const row = main && main.querySelector ? main.querySelector(".th-guests") : null;
    if (!a || !row || !row.contains(a)) return null;
    const cls = String(a.className || "").trim();
    if (!cls) return null;
    let caret = null;
    try { caret = [a.selectionStart, a.selectionEnd]; } catch { caret = null; }
    return {cls, key: (a.dataset && a.dataset.key) || "", carets: caret};
  }

  /* The node under `root` whose dataset.key is `key`, by walking children
     (class names are not enough: two role editors can be open). */
  function findByKey(root, key) {
    const stack = [root];
    let guard = 0;
    while (stack.length) {
      if (++guard > 4000) return null;
      const n = stack.pop();
      if (!n) continue;
      if (n.dataset && n.dataset.key === key) return n;
      for (const c of n.childNodes || n.children || []) stack.push(c);
    }
    return null;
  }

  /* Put the focus and the caret back into the field the redraw rebuilt. The
     box was built from the drafts, which hold what was typed, so the text is
     there already. A keyed field is found by its key first: two role editors
     can be open (a guest chip's and the invite box's), and a class-name
     lookup returns the first one in the document (review, claunch-w5i49). */
  function restoreGuestField(main, was) {
    const row = main.querySelector(".th-guests");
    if (!row) return;
    let to = null;
    if (was.key) {
      // Walk the row rather than use an attribute selector: the pane's keys
      // hold a NUL (\u0000invite), and the harness's querySelector cannot
      // take it.
      to = findByKey(row, was.key);
    }
    if (!to) {
      for (const cls of was.cls.split(/\s+/).filter(Boolean)) {
        to = row.querySelector("." + cls);
        if (to) break;
      }
    }
    if (!to || typeof to.focus !== "function") return;
    // The box was given its text from the drafts when it was built, so a
    // redraw after an input event already carries what was typed.
    if (document.activeElement !== to) to.focus();
    if (was.carets && typeof to.setSelectionRange === "function" && Number.isInteger(was.carets[0])) {
      const at = Math.min(was.carets[0], (to.value || "").length);
      const end = Math.min(was.carets[1] ?? at, (to.value || "").length);
      to.setSelectionRange(at, end);
    }
  }

  /* The list cache's key: a remote member is filed under its daemon too, so
     a local session of the same name never shows its list. */
  function listKey(session) {
    return remote ? `${remote.machine}/${session}` : session;
  }

  function mount(target, session, opts = {}) {
    const wantRemote = opts.remote && opts.remote.machine ? {machine: opts.remote.machine, session} : null;
    const same = (remote && remote.machine) === (wantRemote && wantRemote.machine);
    if (host === target && name === session && same && target.querySelector(".th-pane")) return;
    unmount();
    host = target;
    name = session;
    remote = wantRemote;
    api = opts.api || globalThis.api;
    onChange = opts.onChange || null;
    onQuestion = opts.onQuestion || null;
    storageKey = opts.storageKey || "claunch_threadread";
    // A message sent before this mount whose answer has not landed is drawn
    // again from the cache (the in-memory pending map died with the pane).
    restoreDrafts();
    current = remembered(session);
    asked = missing = "";
    if (wanted && wanted.session === session) {
      const w = wanted;
      current = asked = w.tid;
      wanted = null;
      // A request that named a message (the All-threads page's per-message
      // link, claunch-8aw16.8) lands on it once this mount has read the
      // thread; the walk is the same one a mounted focus makes.
      if (w.mid) jumpToMessage(w.tid, w.mid);
    }
    if (wantedQuote && wantedQuote.session === session) {
      // The all-threads page asked for the form about a message: it could not
      // draw the form itself, so it left the request here.
      const quote = wantedQuote.quote;
      wantedQuote = null;
      openQuoteForm(quote);
    }
    // Back on a session shown before: its last list and thread at once,
    // brought up to date by the load below (claunch-m793w).
    list = listCache.get(listKey(session)) || null;
    if (list) {
      // A thread asked for by id stays asked for even when the kept list
      // predates it: the load below picks from the fresh list.
      if (!current) current = pick(allThreads(list), "");
      // asked for by id and not in the kept list: nothing is drawn in its
      // place while the load below says whether it is there
      convo = asked && !allThreads(list).some((t) => t.id === asked) ? null : cachedConvo(current);
    }
    // Both halves stand before any answer: the list's and the
    // conversation's loading lines fill them (claunch-az31y).
    render();
    // The pane has just come into view: read now, outside the page's batch
    // (claunch-az31y), and poll from here on.
    load(false, true);
    timer = setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      load();
    }, POLL_MS);
    ThreadsPaneModule.pushed.add(onPushed);
    if (typeof document !== "undefined" && document.addEventListener) {
      document.addEventListener("visibilitychange", onVisible);
    }
  }

  /* The browser tab shown again: the poll skipped every tick while it was
     hidden, so what arrived meanwhile is read now rather than at the next
     tick, up to POLL_MS later (claunch-az31y). */
  function onVisible() {
    if (!host || (typeof document !== "undefined" && document.hidden)) return;
    load(false, true);
  }

  /* The daemon stored a message in thread `id` (claunch-b3038, app.js
     controlMessage -> ThreadsPane.push). The thread on screen is read now,
     outside the batch, instead of at the next poll; the poll stays as it is
     and is what carries the pane while the control socket is down. Frames
     that arrive while that read is out are folded into exactly one more
     read once it is answered. */
  let pushRun = null, pushAgain = false;

  /* The pushed thread's new messages, drawn without waiting for the list.
     load() draws only after the list answers, and a new message moves the
     list's rev, so that answer is the whole list -- 0.45-0.89 s median on
     the live daemon (claunch-b3038). This read goes past the last message
     held and is appended the moment it answers; load() goes out beside it
     and takes it as its own read of the conversation (`pre`), so a push
     costs the same two requests a pane coming into view does. An answer
     that arrives after the conversation changed under it (another read
     replaced it, a write was answered) is dropped, and one carrying a
     proposal settlement is left to loadThread, which also updates the
     proposal it settles. */
  function pushRead(tid) {
    const have = convo && convo.id === tid ? convo : null;
    if (!have) return null;
    const era = wrote;
    const read = readThread(tid, lastSeq(have), true);
    read.drawn = read.promise.then((doc) => {
      if (tid !== current || era !== wrote || convo !== have) return;
      const added = (doc.messages || []).filter((m) => m.seq > read.after);
      if (!added.length || added.some((m) => m.data && m.data.fleet_proposal_result)) return;
      convo = convEntry(tid, doc, have.messages.concat(added), have.older);
      keepConvo(convo);
      settleDrafts(tid, convo.messages);
      render();
    }, () => {});
    return read;
  }

  function onPushed(frame) {
    const id = frame && frame.id;
    if (!host || remote || !id || id !== current) return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (convo && convo.id === id && lastSeq(convo) >= Number(frame.seq)) return;
    if (pushRun) { pushAgain = true; return; }
    pushRun = (async () => {
      try {
        do {
          pushAgain = false;
          const read = pushRead(id);
          await Promise.all([read && read.drawn, load(false, true, read)]);
        } while (pushAgain && host);
      } finally {
        pushRun = null;
      }
    })();
  }

  function unmount() {
    if (timer) clearInterval(timer);
    timer = null;
    ThreadsPaneModule.pushed.delete(onPushed);
    pushAgain = false;
    if (typeof document !== "undefined" && document.removeEventListener) {
      document.removeEventListener("visibilitychange", onVisible);
    }
    seq++;
    if (host) host.replaceChildren();
    host = null;
    name = "";
    remote = null;
    list = null;
    convo = null;
    current = "";
    asked = missing = "";
    composing = false;
    composeQa = null;
    quotedFrom = null;
    inviting = "";
    focusCompose = false;
    sideMode = "threads";
    jumpTo = null;
    seenJump = null;
    floatWin = null;          // a window over the pane goes with the pane
    forkCap = null;
    forkOn = false;
    forkOwner = "copy";
    inflight.clear();
    pending.clear();
    for (const key of [...attached.keys()]) dropAttached(key);
    notice = error = "";
    holdNote = null;
    drawn.side = drawn.main = "";
    // A fresh mount starts the list column at its first page again
    // (claunch-jfb6u); what was read of a conversation is still kept.
    listShown = PAGE_THREADS;
    sideScroll = 0;
  }

  /* Show thread `tid` (a link from a QA card). */
  function select(tid) {
    if (!host || !tid) return;
    composing = false;
    quotedFrom = null;
    missing = "";
    if (current !== tid) { current = tid; convo = cachedConvo(tid); seenJump = null; }
    render();
    load(false, true);
  }

  /* Show thread `tid` of `session` (a notice card about its reply), and --
     when the caller names a message -- bring that message into view
     (claunch-8aw16.8): the All-threads page's per-message link opens this
     pane at `#/s/<session>?pane=threads&item=<th>&mid=<m>` and this is the
     half that reaches the message. Now if the pane is on that session, else
     as soon as it is mounted there. */
  function focus(session, tid, mid) {
    if (!session || !tid) return;
    if (host && name === session) { wanted = null; select(tid); asked = tid; if (mid) jumpToMessage(tid, mid); return; }
    wanted = {session, tid, mid: mid || ""};
  }

  /* Show thread `tid` and land on message `mid`. The conversation is read
     from its end, so a message older than the first page is not drawn yet:
     the pages above are read until it is, then the row is scrolled into
     view and lit for a moment -- the same walk jumpToAsk makes for an ask
     card, without touching that card's pin (jumpTo/seenJump). */
  async function jumpToMessage(tid, mid) {
    if (!host || !tid || !mid) return;
    composing = false;
    quotedFrom = null;
    if (current !== tid || (convo && convo.id !== tid)) { current = tid; convo = cachedConvo(tid); }
    seenJump = null;
    drawn.main = "";
    render();
    await load();
    if (!convo || convo.id !== tid) convo = cachedConvo(tid);
    for (let i = 0; i < 20; i++) {
      if (!convo || convo.id !== tid) break;
      if ((convo.messages || []).some((m) => m.id === mid)) break;
      if (!convo.older) break;
      const got = await loadOlder();
      if (!got) break;
      drawn.main = "";
      render();
    }
    if (!convo || convo.id !== tid) convo = cachedConvo(tid);
    if (!convo) return;
    const m = (convo.messages || []).find((x) => x.id === mid);
    if (!m) return;
    const hit = bubbleAt(m.seq, mid);
    if (!hit) return;
    if (typeof hit.scrollIntoView === "function") hit.scrollIntoView({block: "center"});
    if (hit.classList && hit.classList.add) {
      hit.classList.add("th-jump-hit");
      if (typeof setTimeout === "function") setTimeout(() => hit.classList.remove("th-jump-hit"), 1800);
    }
  }

  /* The new-thread form about message `quote` ({session, thread, id, who,
     excerpt}) -- the all-threads page's 「인용해서 새 쓰레드로 시작」. It opens
     here when the pane is already on that session, and otherwise at the next
     mount there: the caller moves the address to `#/s/<session>`, and the
     form is open, about the message, by the time that page draws.
     Returns false when there is nothing to act on, so the caller can say so
     instead of moving the address for nothing. */
  function composeFrom(quote) {
    if (!quote || !quote.thread || !quote.id) return false;
    if (host && name === quote.session) return openQuoteForm(quote);
    wantedQuote = {session: quote.session || name, quote};
    return true;
  }

  /* Open the new-thread form about question `q` ({id, title}), its title
     prefilled; a title already typed for this question is kept. */
  function compose(q) {
    if (!host || !q) return;
    if (!composeQa || composeQa.id !== q.id) drafts.set("\u0000title", `${q.id}: ${q.title}`);
    composing = true;
    composeQa = {id: q.id, title: q.title};
    quotedFrom = null;   // one subject per form: the question took the slot
    forkOn = false;
    loadForkCap();   // the box is drawn disabled about a question, but shows why
    drawn.side = "";
    render();
  }

  return {mount, unmount, remotePath: (path, body, where) => { const was = remote; remote = where; try { return remotePath(path, body); } finally { remote = was; } }, refresh: () => host && load(), select, focus, compose, composeQuote: composeFrom, excerpt, unseen, speaker, guestTags, presetText, briefBody, allThreads, sendKey, newlineKey, pick, linkLabel, splitLinks, stamp,
          imageKind, imageFiles, imageSrc, fileSrc, sizeOf, lastLine, clampSideW, deliveryNotice, hasMention, fit, FOLD_KEY, SIDE_W_KEY,
          GATE_FOLD_KEY, gateSettled, withdrawnLabel, gateFoldedOnArrival, gateFoldSet, gateFoldRemember, askControls, embedCards, workCard, workOf, shellCard, shellOf};
}
/* The mounted panes of every instance, told of a thread's new seq. */
ThreadsPaneModule.pushed = new Set();
globalThis.ThreadsPane = ThreadsPaneModule();
globalThis.ThreadsPane.create = (deps) => ThreadsPaneModule(deps);
/* A control-socket `thread` frame ({id, seq}, daemon/thread_push.py). */
globalThis.ThreadsPane.push = (frame) => {
  for (const fn of [...ThreadsPaneModule.pushed]) {
    try { fn(frame); } catch { /* one pane's failure is not the others' */ }
  }
};
