/* The v2 start-inputs box in the create/spawn form: one line per input, two
   to a row while the form is wide, and each input's help folded behind its
   own "?". A workflow declares a paragraph of help per input, and spent
   inline it made this box the tallest part of the form (claunch-npfyd).

   Measured against the shipped app.js and style.css: this is geometry, so it
   needs a real browser (the same gate as the other *_browser.cjs harnesses). */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

/* The start inputs of improv-worker-v2, cut down to one of each shape: a wide
   textarea, a one-line string, a checkbox, an enum, and the combobox rows
   whose `options` list arrives from the daemon. `group`/`wide` are the
   workflow's own (claunch-qke6g): the reviewer, routing and PR inputs are
   blocks, and the routing switch spans its block. The coding approval switch
   is a block of one (claunch-kzun2). */
const FIELDS = [
  { name: 'goal', type: 'text', label: 'Goal', required: true,
    help: 'This round\u2019s goal.' },
  { name: 'issue', type: 'string', label: 'Issue', default: '' },
  { name: 'max_rounds', type: 'int', label: 'Max rounds',
    help: 'How many rounds this run may take.' },
  { name: 'scope', type: 'list', label: 'Scope' },
  { name: 'require_coding_approval', type: 'bool', label: 'Coding approval',
    group: 'Coding approval',
    help: 'Ask the operator to approve the plan before each implementation.' },
  { name: 'require_merge_approval', type: 'bool', label: 'Merge approval',
    group: 'Merge approval',
    help: 'Ask the operator before the landing request goes up.' },
  { name: 'force_pr', type: 'bool', label: 'PR only', group: 'PR',
    help: 'Land only as a pull request.' },
  { name: 'force_no_pr', type: 'bool', label: 'No pull request', group: 'PR',
    help: 'Only the existing local landing is used; the request explains why.' },
  { name: 'relation', type: 'enum', choices: ['stacked', 'independent'],
    default: 'stacked', label: 'Relation to parent',
    help: 'stacked works on the parent\u2019s stack branch; independent works on master.' },
  { name: 'reviewer_profile', type: 'string', label: 'Reviewer profile',
    placeholder: 'e.g. work', default: '', group: 'Reviewer',
    help: 'The profile of the child reviewer. Empty inherits this session\u2019s.',
    options: { from: 'profiles', empty: 'session' } },
  { name: 'reviewer_harness', type: 'string', label: 'Reviewer harness',
    placeholder: 'e.g. codex', default: '', group: 'Reviewer',
    help: 'The harness of the child reviewer. Empty uses the profile\u2019s own.',
    options: { from: 'harnesses', of: 'reviewer_profile' } },
  { name: 'session_routing', type: 'bool', default: false, group: 'Routing',
    wide: true,
    label: 'Difficulty-based session routing',
    help: 'Each item is rated and easy ones are implemented by a forked child.' },
  { name: 'delegate_profile', type: 'string', label: 'Delegate child profile',
    placeholder: 'e.g. ds4', default: '', group: 'Routing',
    help: 'The profile of the delegated child. Empty uses the daemon setting.',
    options: { from: 'profiles', empty: 'delegate' } },
  { name: 'delegate_model', type: 'string', label: 'Delegate child model preset',
    placeholder: 'e.g. small', default: '', group: 'Routing',
    help: 'The model of the delegated child, as its profile\u2019s harness accepts it.',
    options: { from: 'models', of: 'delegate_profile' } },
];

/* What POST /api/cflow2/inputs/check would answer for those rows. */
const OPTIONS = {
  reviewer_profile: { from: 'profiles', profile: null,
    items: ['codex', 'devin', 'ds4', 'ds4-1m', 'glm-flash', 'glm-flash-1m', 'kimi', 'kimi-small', 'kimyori', 'nc', 'sr'] },
  reviewer_harness: { from: 'harnesses', profile: 'ds4',
    items: ['claude', 'agent', 'codex', 'devin', 'kimi', 'pi'] },
  delegate_profile: { from: 'profiles', profile: null,
    items: ['codex', 'devin', 'ds4', 'kimi', 'nc', 'sr'] },
  delegate_model: { from: 'models', profile: 'ds4',
    items: ['default', 'small', 'large', 'xlarge', 'subagent', 'haiku', 'sonnet', 'opus', 'fable'] },
};

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route('http://session.test/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {} });
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({
        body: content,
        contentType: name.endsWith('.js') ? 'text/javascript'
          : name.endsWith('.css') ? 'text/css' : 'text/html',
      });
    });
    await page.goto('http://session.test/');
    await page.evaluate(() => {
      window.realSyncForkAvailability = syncForkAvailability;
      window.realSyncSpawnMode = syncSpawnMode;
      sessionsCache = [{ name: 'lead', status: 'idle', harness: 'claude',
                         conversation_id: 'c1', cwd: 'F:/repo' }];
      for (const name of ['refreshWorkspaces', 'refreshNewWorktree', 'refreshWorkflowChoices',
        'refreshRoles', 'refreshSpawnPolicy', 'refreshSessionConnect', 'syncSpawnMode',
        'syncOnboardPickers', 'refreshIssueChoices', 'syncForkAvailability', 'refreshSessKids']) {
        window[name] = () => {};
      }
      refreshSessions = async () => {};
      sessMeshes = () => [];
      sessCflowRun = () => null;
      meshCache = [];
      spawnRecall = () => ({});
      const f = document.getElementById('new-session');
      f.profile.add(new Option('ds4', 'ds4'));
      f.harness.add(new Option('claude', 'claude'));
      f.mesh.add(new Option('none', ''));
      f.role.add(new Option('none', ''));
      f.workflow.add(new Option('none', ''));
      f.cwd.add(new Option('repo', 'F:/repo'));
      api = async () => ({ ok: true, json: async () => ({}) });
      showView('new');
      return openNewSession();
    });
    // Draw the box the way syncCflowInputs does, on the visible form.
    await page.evaluate(([fields, options]) => {
      const box = document.getElementById('new-inputs');
      box.innerHTML = '';
      box.classList.remove('hidden');
      cflowInputsForm(box, fields, [
        { assert: 'force_pr && force_no_pr', message: 'PR only and No pull request are exclusive' },
      ]);
      cflowInputsOptions(box, options);
    }, [FIELDS, OPTIONS]);

    const rowOf = (name) => page.locator(`#new-inputs .cf2-input[data-input="${name}"]`);

    /* One measurement pass at the current viewport. */
    async function measure() {
      return page.locator('#new-inputs').evaluate((box) => {
        const rect = (e) => {
          const r = e.getBoundingClientRect();
          return { x: r.x, y: r.y, w: r.width, h: r.height, right: r.right, bottom: r.bottom };
        };
        const row = (name) => box.querySelector(`.cf2-input[data-input="${name}"]`);
        const help = (name) => row(name).querySelector('.cf2-input-help');
        const note = (name) => row(name).querySelector('.cf2-input-options');
        return {
          columns: getComputedStyle(box).gridTemplateColumns.split(/\s+/).filter(Boolean).length,
          overflow: box.scrollWidth > box.clientWidth + 1,
          height: rect(box).h,
          boxWidth: rect(box).w,
          issue: rect(row('issue')),
          maxRounds: rect(row('max_rounds')),
          codingApproval: rect(row('require_coding_approval')),
          forcePr: rect(row('force_pr')),
          forceNoPr: rect(row('force_no_pr')),
          forcePrLabel: rect(row('force_pr').querySelector('.cf2-input-label')),
          relationRow: rect(row('relation')),
          relationLabel: rect(row('relation').querySelector('.cf2-input-label')),
          relationControl: rect(row('relation').querySelector('.cf2-input-control')),
          routing: rect(row('session_routing')),
          routingControl: rect(row('session_routing').querySelector('.cf2-input-control')),
          delegateProfile: rect(row('delegate_profile')),
          delegateModel: rect(row('delegate_model')),
          groups: [...box.querySelectorAll('.cf2-input-group')].map((s) => Object.assign(
            rect(s),
            { title: s.querySelector('.cf2-input-group-title').textContent,
              fields: [...s.querySelectorAll('.cf2-input')].map((r) => r.dataset.input),
              compact: s.classList.contains('cf2-input-group-compact'),
              columns: getComputedStyle(s.querySelector('.cf2-input-group-fields'))
                .gridTemplateColumns.split(/\s+/).filter(Boolean).length })),
          // The compact switch cards, in the order they are drawn.
          compactGroups: [...box.querySelectorAll('.cf2-input-group-compact')].map(rect),
          wrappedCaptions: [...box.querySelectorAll('.cf2-input')]
            .filter((r) => r.querySelector('.cf2-input-label')
              && r.querySelector('.cf2-input-label').getBoundingClientRect().height > 20)
            .map((r) => r.dataset.input),
          scopeRow: rect(row('scope')),
          scopeRows: [...row('scope').querySelectorAll('.cf2-input-row')].map(rect),
          scopeAdd: (() => {
            const b = row('scope').querySelector('.cf2-input-add');
            if (!b) return null;
            return Object.assign(rect(b), {
              hidden: b.classList.contains('cf2-input-add-hidden'),
              inLastRow: !!b.closest('.cf2-input-row')
                && b.closest('.cf2-input-row') === row('scope').querySelector('.cf2-input-row:last-of-type'),
            });
          })(),
          scopeRemove: (() => {
            const r = row('scope').querySelector('.cf2-input-remove');
            return r ? rect(r) : null;
          })(),
          profileRow: rect(row('reviewer_profile')),
          harnessRow: rect(row('reviewer_harness')),
          profileLabel: rect(row('reviewer_profile').querySelector('.cf2-input-label')),
          profileControl: rect(row('reviewer_profile').querySelector('.cf2-input-control')),
          checkbox: rect(row('force_pr').querySelector('input')),
          helpDisplay: getComputedStyle(help('reviewer_profile')).display,
          helpRect: rect(help('reviewer_profile')),
          note: (() => {
            const n = note('reviewer_profile');
            const r = rect(n);
            const cs = getComputedStyle(n);
            return { x: r.x, y: r.y, w: r.width, title: n.title, text: n.textContent,
                     nowrap: cs.whiteSpace, ellipsis: cs.textOverflow,
                     clipped: n.scrollWidth > n.clientWidth + 1 };
          })(),
          toggle: (() => {
            const b = row('reviewer_profile').querySelector('.cf2-input-help-toggle');
            const r = rect(b);
            return { exists: !!b, x: r.x, y: r.y, w: r.w, expanded: b.getAttribute('aria-expanded') };
          })(),
          toggleFree: !!row('issue').querySelector('.cf2-input-help-toggle'),
        };
      });
    }

    // ---- wide: two inputs to a row -------------------------------------
    await page.setViewportSize({ width: 1440, height: 900 });
    const wide = await measure();
    assert.equal(wide.columns, 2, 'a wide form lays the inputs out two to a row');
    assert.ok(Math.abs(wide.profileRow.y - wide.harnessRow.y) < 1,
      `neighbouring inputs share a row (${wide.profileRow.y} vs ${wide.harnessRow.y})`);
    assert.ok(wide.harnessRow.x > wide.profileRow.x + wide.profileRow.w / 2,
      'the second input is to the right of the first');
    assert.ok(Math.abs(wide.issue.y - wide.maxRounds.y) < 1,
      'neighbouring inputs without a group share a row');
    assert.equal(wide.overflow, false, 'the box does not overflow its container');

    // ---- one line per row: no caption wraps ----------------------------
    // The caption track has to be as wide as the longest caption the workflow
    // declares, or a few long rows go two lines tall while the rest stay at
    // one and the control column stops being a column (claunch-zkknn). The
    // fixture's longest label is 'Difficulty-based session routing' (133px),
    // which the old 128px track wrapped; `wrappedCaptions` is measured from
    // the rendered rows, not from the declaration list.
    assert.deepEqual(wide.wrappedCaptions, [],
      `no caption wraps to a second line (${wide.wrappedCaptions.join(', ')})`);

    // ---- a list input's `+ add` rides in the last row (claunch-zkknn) ----
    // It used to take a line of its own under the rows, which cost the box a
    // full row per list input. Now it sits in the last row's trailing slot:
    // inside that row's vertical span, and to the right of the remove button.
    assert.equal(wide.scopeRows.length, 1, 'an empty list draws one row to type into');
    assert.ok(wide.scopeAdd, 'the list carries its add button');
    assert.equal(wide.scopeAdd.hidden, false, 'the last row\u2019s button is the visible one');
    assert.ok(wide.scopeAdd.inLastRow, 'the button lives inside the last row, not under it');
    assert.ok(wide.scopeAdd.y >= wide.scopeRows[0].y - 1
              && wide.scopeAdd.bottom <= wide.scopeRows[0].bottom + 1,
      `the button stays inside its row (${wide.scopeAdd.y}-${wide.scopeAdd.bottom} vs row ${wide.scopeRows[0].y}-${wide.scopeRows[0].bottom})`);
    assert.ok(wide.scopeRemove && wide.scopeAdd.x > wide.scopeRemove.right,
      'the button sits to the right of the row\u2019s remove button');
    assert.ok(wide.scopeRow.h < wide.scopeRows[0].h + 24,
      `the row costs no second line (row ${wide.scopeRow.h}px, list ${wide.scopeRows[0].h}px)`);

    // ---- groups: the single-switch groups are cards, the rest are blocks --
    assert.deepEqual(wide.groups.map((g) => g.title),
      ['Coding approval', 'Merge approval', 'PR', 'Reviewer', 'Routing'],
      'each declared group gets one block, in declaration order');
    assert.deepEqual(wide.groups.map((g) => g.fields),
      [['require_coding_approval'], ['require_merge_approval'],
       ['force_pr', 'force_no_pr'],
       ['reviewer_profile', 'reviewer_harness'],
       ['session_routing', 'delegate_profile', 'delegate_model']],
      'every member of a group is drawn inside that group');
    // A group of ONE switch is a compact card, not a full-width block
    // (claunch-zkknn): four of them cost four rows of the form to say four
    // yes/no answers. The card keeps its own heading and its own grid, and it
    // shares one two-column row with the next such card.
    assert.deepEqual(wide.groups.filter((g) => g.compact).map((g) => g.title),
      ['Coding approval', 'Merge approval'],
      'a group of one switch is a compact card, a multi-input group is not');
    assert.equal(wide.compactGroups.length, 2,
      'two single-switch groups make two cards');
    assert.ok(Math.abs(wide.compactGroups[0].y - wide.compactGroups[1].y) < 1,
      'two consecutive switch cards share one row');
    assert.ok(wide.compactGroups[1].x > wide.compactGroups[0].right,
      'the second switch card is to the right of the first');
    assert.ok(wide.compactGroups[0].w < wide.boxWidth / 2 + 20,
      'a switch card takes one column of the box, not the whole box');
    // The card starts on the box column and keeps the box's caption/control
    // columns inside it, so every checkbox in a card sits on the same x as
    // every other row's control (the card's own padding aside).
    assert.ok(Math.abs(wide.compactGroups[0].x - wide.issue.x) < 2,
      'a switch card starts on the box column, like the rows above it');
    // The pair uses the box's own two columns: the second card starts where
    // the box's second column starts, so the two grids are the same grid.
    assert.equal(wide.columns, 2, 'the box has two columns to pair in');
    assert.ok(wide.compactGroups[1].x > wide.compactGroups[0].right,
      'the second switch card is in the box\'s second column');
    assert.ok(wide.codingApproval.y >= wide.maxRounds.bottom - 1,
      'the switch cards start below the rows before them');
    // A card's row is inset by the card's own border+padding, and by nothing
    // else: it keeps the same caption/control grid as every other row.
    assert.ok(wide.codingApproval.x - wide.compactGroups[0].x >= 8
              && wide.codingApproval.x - wide.compactGroups[0].x <= 20,
      `a card insets its row by its padding (${wide.codingApproval.x - wide.compactGroups[0].x}px)`);
    assert.equal(wide.compactGroups[0].right - wide.codingApproval.right,
      wide.codingApproval.x - wide.compactGroups[0].x,
      'the inset is symmetric, so the card adds no width skew');
    // A group of two or more switches stays a full-width block: it already
    // pairs its own rows, and a `wide` row inside it governs the rest.
    assert.ok(wide.groups[2].w > wide.boxWidth - 40,
      'a block of several inputs spans the box');
    assert.ok(wide.groups[0].y >= wide.maxRounds.bottom - 1,
      'a group starts below the rows before it');
    // The block is what pairs the rows of one concern: without it a field
    // paired with whichever unrelated field happened to come next.
    assert.ok(Math.abs(wide.forcePr.y - wide.forceNoPr.y) < 1,
      'the two rows of the PR block share a line');
    assert.ok(wide.forceNoPr.x > wide.forcePr.right,
      'the second row of the block is to the right of the first');
    assert.ok(Math.abs(wide.delegateProfile.y - wide.delegateModel.y) < 1,
      'the delegate rows line up with each other');
    assert.ok(wide.routing.bottom <= wide.delegateProfile.y + 1,
      'a `wide` row takes the line above the pair it governs');
    // The block now carries its own padding (claunch-zkknn), so the row's
    // right edge — not the block's border box — is what a `wide` row spans.
    assert.ok(Math.abs(wide.routingControl.right - wide.routing.right) < 2
              && wide.routingControl.w > wide.delegateProfile.w,
      'a `wide` row spans both columns of its block');

    // ---- one line per input: the caption, then the control --------------
    assert.ok(Math.abs(wide.profileLabel.y + wide.profileLabel.h / 2
                       - (wide.profileControl.y + wide.profileControl.h / 2)) < 8,
      'a one-line input keeps its caption beside the control');
    assert.ok(wide.profileControl.x > wide.profileLabel.right,
      'the control starts after its caption');
    // A checkbox keeps the same rule as the combobox rows: caption in the
    // caption column, box in the control column (claunch-ngfo3). The two rows
    // compared here sit in different containers — one inside a group card,
    // one loose in the box — and a card carries its own padding, so the
    // comparison is of each row's OWN column offsets: the caption starts at
    // the row's left edge and the control at the same offset in both.
    const inset = (label, row) => Math.round(label.x - row.x);
    const ctlInset = (ctl, row) => Math.round(ctl.x - row.x);
    assert.equal(inset(wide.forcePrLabel, wide.forcePr), 0,
      'a checkbox row keeps its caption in the caption column');
    assert.equal(inset(wide.relationLabel, wide.relationRow), 0,
      '...as the combobox rows do');
    assert.ok(wide.checkbox.x > wide.forcePrLabel.right,
      'the checkbox sits to the right of its caption');
    assert.equal(ctlInset(wide.checkbox, wide.forcePr), ctlInset(wide.relationControl, wide.relationRow),
      'the checkbox aligns with the controls of the neighbouring rows');

    // ---- help is folded until asked for ---------------------------------
    assert.equal(wide.helpDisplay, 'none', 'help is folded on arrival');
    assert.equal(wide.toggle.expanded, 'false', 'the toggle says it is closed');
    assert.ok(wide.toggle.exists && wide.toggle.w >= 14,
      'a field with help carries a visible toggle');
    assert.equal(wide.toggleFree, false, 'a field without help has no toggle');

    await rowOf('reviewer_profile').locator('.cf2-input-help-toggle').click();
    const openedHelp = await page.locator('#new-inputs').evaluate((box) => {
      const row = box.querySelector('.cf2-input[data-input="reviewer_profile"]');
      const h = row.querySelector('.cf2-input-help');
      const b = row.querySelector('.cf2-input-help-toggle');
      return { display: getComputedStyle(h).display, expanded: b.getAttribute('aria-expanded'),
               text: h.textContent.includes('child reviewer') };
    });
    assert.equal(openedHelp.display, 'block', 'the toggle unfolds that row\u2019s help');
    assert.equal(openedHelp.expanded, 'true', 'the toggle records that it is open');
    assert.ok(openedHelp.text, 'the unfolded paragraph is the declared help');
    await rowOf('reviewer_profile').locator('.cf2-input-help-toggle').click();
    assert.equal((await measure()).helpDisplay, 'none', 'a second press folds it again');

    // ---- folding the help is what makes the box short -------------------
    const folded = (await measure()).height;
    await page.evaluate(() => {
      for (const row of document.querySelectorAll('#new-inputs .cf2-input')) {
        row.classList.add('help-open');
      }
    });
    const unfolded = (await measure()).height;
    assert.ok(unfolded - folded >= 80,
      `folded help saves height (${folded} vs ${unfolded})`);
    // The layout the box replaced stacked every input, help and all: ten
    // inputs measured ~1150px at this width. A block layout would cross this
    // bound again without failing anything else here.
    //
    // Measured on THIS fixture (claunch-zkknn): 705px as shipped, 721px with
    // `cflowInputGroupCompact` forced to false — same tree, same browser, the
    // pairing rule off. 710 sits between the two, so this goes red when a
    // single-switch group stops being drawn as a paired card.
    assert.ok(folded < 710, `the folded box stays short (${folded}px)`);
    await page.evaluate(() => {
      for (const row of document.querySelectorAll('#new-inputs .cf2-input')) {
        row.classList.remove('help-open');
      }
    });

    // ---- the `options` list is one line under its own control ----------
    assert.equal(wide.note.nowrap, 'nowrap', 'the options list is one line');
    assert.equal(wide.note.ellipsis, 'ellipsis', 'a longer list ends in an ellipsis');
    assert.ok(Math.abs(wide.note.x - wide.profileControl.x) < 2,
      'the list hangs under its control');
    assert.equal(wide.note.title, wide.note.text, 'the title carries the whole list');

    // ---- 768: still two rows, still inside the box ---------------------
    await page.setViewportSize({ width: 768, height: 900 });
    const mid = await measure();
    assert.equal(mid.columns, 2, 'a 768px form still pairs the inputs');
    assert.equal(mid.overflow, false, '768: no horizontal overflow');

    // ---- narrow: one input to a row, caption above the control ---------
    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      const narrow = await measure();
      assert.equal(narrow.columns, 1, `${width}: one input to a row`);
      assert.deepEqual(narrow.groups.map((g) => g.columns),
        narrow.groups.map(() => 1),
        `${width}: every group block (and switch card) is one column too`);
      assert.ok(narrow.delegateModel.y > narrow.delegateProfile.bottom - 1,
        `${width}: the rows of a group stack`);
      assert.equal(narrow.overflow, false, `${width}: no horizontal overflow`);
      assert.ok(narrow.forcePr.y > narrow.issue.bottom - 1,
        `${width}: the next input starts below the previous one`);
      assert.ok(narrow.profileControl.y >= narrow.profileLabel.bottom - 1,
        `${width}: the control sits below its caption`);
      assert.ok(narrow.checkbox.y >= narrow.forcePrLabel.bottom - 1,
        `${width}: the checkbox sits below its caption`);
      assert.ok(Math.abs(narrow.checkbox.x - narrow.forcePr.x) < 2,
        `${width}: the checkbox aligns with the left edge of its row`);
      assert.equal(narrow.helpDisplay, 'none', `${width}: help stays folded`);
    }

    // ---- the breakpoint: 640px of form width is one column --------------
    // The issue's rule is "640px or narrower -> one column", and a value in
    // ---- the breakpoint: 640px of form width is one column --------------
    // The issue's rule is "640px or narrower -> one column", and a value in
    // style.css that drifts from it is invisible without this: the band it
    // leaves out is a form a few pixels too narrow to hold two controls.
    // The measured side is the form's host, not the form (claunch-1u4zq): a
    // named container carries inline-size containment, which computes its own
    // element's intrinsic width as zero, so `session-form` moved to `#new-view`
    // and the modal box. The form fills its host (page: 100% up to 1100px,
    // dialog: the box), so the two widths cross these breakpoints together;
    // the form's own width is asserted beside the host to keep that honest.
    await page.setViewportSize({ width: 1440, height: 900 });
    for (const [hostWidth, columns] of [[640, 1], [641, 2]]) {
      const got = await page.evaluate((w) => {
        const view = document.getElementById('new-view');
        const viewStyle = getComputedStyle(view);
        // The container query measures the host's content box, so the width
        // it is given is the target plus the padding inside it.
        const padding = parseFloat(viewStyle.paddingLeft) + parseFloat(viewStyle.paddingRight);
        view.style.width = `${w + padding}px`;
        const box = document.getElementById('new-inputs');
        return {
          hostWidth: view.clientWidth
            - parseFloat(viewStyle.paddingLeft) - parseFloat(viewStyle.paddingRight),
          formWidth: document.getElementById('new-session').clientWidth,
          columns: getComputedStyle(box).gridTemplateColumns
            .split(/\s+/).filter(Boolean).length,
        };
      }, hostWidth);
      assert.equal(got.columns, columns,
        `${hostWidth}px of form width is ${columns} column(s)`
        + ` (host ${got.hostWidth}px, form ${got.formWidth}px)`);
    }
    await page.evaluate(() => { document.getElementById('new-view').style.width = ''; });

    // ---- the box's other two hosts (claunch-zkknn) ----------------------
    // This box is drawn in three places: the new-session form, the run page's
    // "Start a workflow" panel (.wf-start, 720px max) and the quick-fork
    // modal (much narrower). Only the first sits inside a `session-form`
    // container, so a rule keyed on that container protects one host and
    // leaves the other two with a 200px caption track inside a 224px row
    // and a control of no width at all. Measured on master: the modal gave
    // every control 66px; with the caption track widened and the guard keyed
    // on the form, the same modal gave 0-13px. So the host is checked here,
    // at its narrowest, by drawing the same box outside any form.
    for (const [hostWidth, label] of [[720, 'start panel'], [560, 'quick-fork modal']]) {
      const host = await page.evaluate(([fields, width]) => {
        const wrap = document.createElement('div');
        wrap.className = 'wf-start';
        wrap.style.maxWidth = `${width}px`;
        const box = document.createElement('div');
        box.className = 'cf2-inputs';
        wrap.appendChild(box);
        document.body.appendChild(wrap);
        cflowInputsForm(box, fields, [], null);
        const rows = [...box.querySelectorAll('.cf2-input')];
        const rect = (e) => { const r = e.getBoundingClientRect();
          return { x: r.x, y: r.y, w: r.width, h: r.height, right: r.right, bottom: r.bottom }; };
        const out = {
          box: rect(box),
          overflow: box.scrollWidth > box.clientWidth + 1,
          columns: getComputedStyle(box).gridTemplateColumns.split(/\s+/).filter(Boolean).length,
          wrappedCaptions: rows
            .filter((r) => r.querySelector('.cf2-input-label').getBoundingClientRect().height > 20)
            .map((r) => r.dataset.input),
          // A control with no room left is the failure this guards: it is not
          // an overflow (the grid squeezes rather than spills).
          squeezed: rows
            .filter((r) => r.dataset.type !== 'bool')
            .map((r) => ({ name: r.dataset.input,
                           w: r.querySelector('.cf2-input-control').getBoundingClientRect().width }))
            .filter((c) => c.w < 80),
        };
        wrap.remove();
        return out;
      }, [FIELDS, hostWidth]);
      assert.equal(host.wrappedCaptions.length, 0,
        `${label}: no caption wraps to a second line (${host.wrappedCaptions.join(', ')})`);
      assert.deepEqual(host.squeezed, [],
        `${label}: every control keeps a usable width (${JSON.stringify(host.squeezed)})`);
      assert.equal(host.overflow, false, `${label}: the box does not overflow`);
    }

    // Use the real create/spawn harness change handlers for fork inputs.
    // Geometry above uses one stable mocked form; these checks exercise the
    // selected harness, including an inherited child's harness with no
    // conversation yet. A transport capability must not require a transcript.
    await page.evaluate(() => {
      syncForkAvailability = window.realSyncForkAvailability;
      syncSpawnMode = window.realSyncSpawnMode;
      harnessDetails = {
        claude: { conversation_fork: true }, codex: { conversation_fork: true },
        pi: { conversation_fork: false },
      };
      newProfileOptions = ['claude', 'codex', 'pi'].map((harness) => ({
        value: `work:${harness}`, profile: 'work', harness, default: harness === 'claude',
        harness_available: true,
      }));
      profileDetails = Object.fromEntries(newProfileOptions.map((o) => [o.value, o]));
      sessionsCache = [
        { name: 'lead', status: 'idle', harness: 'claude', profile: 'work:claude', cwd: 'F:/repo' },
        { name: 'pi-parent', status: 'idle', harness: 'pi', profile: 'work:pi', cwd: 'F:/repo' },
      ];
      const f = document.getElementById('new-session');
      f.parent.replaceChildren(new Option('none', ''), new Option('lead', 'lead'),
        new Option('pi-parent', 'pi-parent'));
      f.parent.value = '';
      f.profile.replaceChildren(new Option('work', 'work'));
      refillNewHarnessOptions(f, 'claude', true);
      workflowsCache = [{ name: 'fork-ui', version: 2, inputs: [
        { name: 'bookkeeping_fork', type: 'bool', default: false, precheck: 'fork',
          label: 'Small procedures fork' },
        { name: 'goal', type: 'text', default: '' },
      ] }];
      f.workflow.replaceChildren(new Option('fork-ui', 'fork-ui'));
      newInputsFor = null;
      syncCflowInputs();
      syncSpawnMode();
    });
    const fork = rowOf('bookkeeping_fork').locator('input');
    assert.equal(await fork.isChecked(), false, 'new sessions default to inline');
    assert.equal(await fork.isDisabled(), false, 'Claude can opt in without a transcript');
    await rowOf('goal').locator('textarea').fill('keep this edit');
    await fork.check();
    await page.locator('#new-session select[name=harness]').selectOption('pi');
    assert.equal(await fork.isDisabled(), true, 'unsupported harness disables editing');
    assert.equal(await fork.isChecked(), false, 'changing to pi clears a true value');
    assert.equal(await page.evaluate(() => cflowInputsValues(
      document.getElementById('new-inputs')).bookkeeping_fork), false,
      'new session input payload carries inline mode on pi');
    await page.locator('#new-session select[name=harness]').selectOption('codex');
    assert.equal(await fork.isDisabled(), false, 'Codex can opt in');
    assert.equal(await fork.isChecked(), false, 'returning to a supported harness stays false');
    assert.equal(await rowOf('goal').locator('textarea').inputValue(), 'keep this edit');
    await fork.check();
    // The actual Spawn Child form shares these rows and inherits its parent.
    await page.evaluate(() => {
      const f = document.getElementById('new-session');
      f.parent.value = 'pi-parent';
      f.profile.value = '';
      syncSpawnMode();
      f.profile.value = '';
      syncSpawnMode();
    });
    assert.equal(await fork.isDisabled(), true, 'child inherits the unsupported pi harness');
    assert.equal(await fork.isChecked(), false);
    await page.evaluate(() => {
      pendingSeedInputs = { bookkeeping_fork: true };
      newInputsFor = null;
      syncCflowInputs();
    });
    assert.equal(await fork.isChecked(), false, 'unsupported child clears a seeded true value');
    assert.equal(await fork.isDisabled(), true);
    await page.evaluate(() => {
      const f = document.getElementById('new-session');
      f.parent.value = 'lead';
      syncSpawnMode();
    });
    assert.equal(await fork.isDisabled(), false, 'child inherits Claude fork support');
    assert.equal(await fork.isChecked(), false);
    await fork.check();
    const submitted = await page.evaluate(() => cflowInputsValues(document.getElementById('new-inputs')));
    assert.equal(submitted.bookkeeping_fork, true, 'spawn input payload carries the opt-in');
    assert.deepEqual(errors, [], `the page ran without errors: ${errors.join('; ')}`);
    console.log('cflow2inputs_browser: ok');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
