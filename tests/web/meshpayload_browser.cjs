/* The create form really SENDS the secondary meshes (claunch-lrdva review).

   The row and the payload config were already pinned, and neither of them
   says the value reaches the wire: `sessionFormConfig(...).payload` is a list
   of names, and a name in that list survives deleting the line that puts the
   value on the body. The reviewer measured exactly that -- with
   `if (extraMeshes.length) body.meshes = extraMeshes;` deleted, every harness
   stayed green -- so the picker could have been a box the operator fills in
   for no effect, and nothing would have said so.

   What is held here is the submit itself: the real form, the real
   `syncOnboardPickers` filling the row from the mesh poll, an operator
   selecting a second team, and the two POSTs it produces. Both tabs are
   driven, because the row stands on both -- and for each, both bodies are
   read: step 1 (`/api/sessions/check`) must ask about the same teams the
   create will join, or the check would grade a request nobody made.

   The harness runs the shipped app.js with only its trailing `boot();`
   stripped, so the function under test is the one that ships. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

(async () => {
 const browser = budgeted(await chromium.launch({headless:true}));
 try {
  const page = await browser.newPage({viewport:{width:1280,height:900}});
  const errors=[]; page.on('pageerror', e=>errors.push(e.message));
  await page.addInitScript(() => { window.setInterval = () => 0; });
  await page.route('http://session.test/**', async route => {
   const url=new URL(route.request().url());
   if(url.pathname.startsWith('/api/')) return route.fulfill({json:{}});
   const name=url.pathname==='/'?'index.html':url.pathname.replace('/static/','');
   let content=fs.readFileSync(path.join(root,name));
   if(name==='app.js') content=content.toString().replace(/^boot\(\);$/m, '');
   await route.fulfill({body:content,contentType:name.endsWith('.js')?'text/javascript':name.endsWith('.css')?'text/css':'text/html'});
  });
  await page.goto('http://session.test/');
  await page.evaluate(async () => {
   sessionsCache=[{name:'lead',status:'idle',harness:'claude',conversation_id:'c1',cwd:'F:/repo',args:[]}];
   harnessDetails={claude:{skip_permissions_args:['--dangerously-skip-permissions']}};
   profileDetails={'work:claude':{profile:'work',harness:'claude'},
                   'work':{profile:'work',harness:'claude'}};
   // The mesh poll, as the daemon would answer it: two local teams, neither a
   // parent channel, so both are offerable as a main pick AND as an extra.
   meshCache=[{name:'team-a'},{name:'team-b'}];
   // Everything that would read the daemon is stubbed EXCEPT the picker sync:
   // that function is what fills the row under test, so it stays the shipped
   // one and runs against the poll above.
   for(const name of ['refreshWorkspaces','refreshNewWorktree','refreshWorkflowChoices','refreshRoles',
    'refreshSpawnPolicy','refreshSessionConnect','refreshIssueChoices',
    'syncForkAvailability','refreshSessKids','refreshMeshList','loadRemoteMeshes',
    'maybeLoadRemoteMeshes','refreshProjects']) window[name]=()=>{};
   refreshSessions=async()=>{};
   sessMeshes=()=>[];
   sessCflowRun=()=>null;
   spawnRecall=()=>({});
   // The skip-permissions question is a different harness's subject
   // (skipconfirm_browser.cjs); here it would park the submit behind a modal
   // before anything is sent, so it is answered "yes" up front.
   if (typeof confirmStartWithoutSkipPermissions === 'function')
     window.confirmStartWithoutSkipPermissions = async () => true;
   // Same for the empty-opening-task question (claunch-1g84z): these checks
   // are about the mesh answers a submit carries, and they submit without a
   // task, so the question would hold the submit before anything is sent.
   if (typeof confirmEmptyOpeningTask === 'function')
     window.confirmEmptyOpeningTask = async () => true;
   window.posts=[];
   api=async(url,opts)=>{
     if(opts?.method==='POST'&&url==='/api/sessions/check'){
       posts.push({url,body:JSON.parse(opts.body)});
       return {ok:true,status:200,json:async()=>({warnings:[],errors:[]})};
     }
     if(opts?.method==='POST'&&url==='/api/batch') return {ok:true,json:async()=>({answers:{},errors:{},statuses:{}})};
     if(opts?.method==='POST'){ posts.push({url,body:JSON.parse(opts.body)}); return {ok:false,status:400,json:async()=>({error:'test refusal'})}; }
     return {ok:true,json:async()=>({})};
   };
   const f=document.getElementById('new-session');
   if (![...f.profile.options].some(o=>o.value==='work:claude'))
     f.profile.add(new Option('work claude','work:claude'));
   showView('new');
   await openSessionModal({tab:'new', parent:'lead', modes:['spawn','new'],
                           seed:null, newSeed:{cwd:'F:/repo'}});
   setSessionModalTab('new');
   f.profile.value='work:claude';
   f.profile.dispatchEvent(new Event('change'));
   f.task.dispatchEvent(new Event('input', {bubbles:true}));
  });

  /* --- the New session tab: a main team plus a second one ----------------- */
  const newTab = await page.evaluate(async () => {
   const f=document.getElementById('new-session');
   const mesh=f.mesh;
   // The operator picks the main team, then the picker is re-synced the way
   // the page does it on every mesh change (the extras row is built from the
   // same poll).
   mesh.value='team-a';
   syncOnboardPickers();
   // The row is one checkbox per team, and the MAIN team stands in it ticked
   // and disabled — it is joined already, and the row says so.
   const boxes=[...document.querySelectorAll('#new-meshes-list input[name="meshes"]')];
   const offered=boxes.map(b=>b.value);
   const mainBox=boxes.find(b=>b.value==='team-a');
   const mainState=mainBox?{checked:mainBox.checked,disabled:mainBox.disabled}:null;
   const second=boxes.find(b=>b.value==='team-b');
   if(second) second.checked=true;
   const picked=boxes.filter(b=>b.checked&&!b.disabled).map(b=>b.value);
   posts.length=0;
   f.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
   await new Promise(r=>setTimeout(r,80));
   return {offered, mainState, picked, urls: posts.map(p=>p.url),
           check: (posts.find(p=>p.url==='/api/sessions/check')||{}).body,
           create: (posts.find(p=>p.url==='/api/sessions')||{}).body};
  });
  assert.deepEqual(newTab.offered, ['team-a', 'team-b'],
    'the extras row lists every non-channel team, including the main one');
  assert.deepEqual(newTab.mainState, {checked: true, disabled: true},
    'the main team stands in the row ticked and disabled (checked-no-editable)');
  assert.deepEqual(newTab.picked, ['team-b'],
    'the disabled main box is not counted as a pick');
  assert.deepEqual(newTab.urls, ['/api/sessions/check', '/api/sessions'],
    'the create is checked and then made, once each');
  assert.deepEqual(newTab.check.meshes, ['team-b'],
    'step 1 asks about the same second team the create will join');
  assert.equal(newTab.check.parent, undefined,
    'a top-level create is checked with no parent');
  assert.deepEqual(newTab.create.meshes, ['team-b'],
    'the CREATE carries the picked second team — the assertion whose absence let the '
    + 'line that sends it be deleted with every harness green');
  assert.equal(newTab.create.mesh, 'team-a', '...beside the main team it was picked with');

  /* --- 0 picks: the key is left off entirely ------------------------------ */
  const zero = await page.evaluate(async () => {
   const f=document.getElementById('new-session');
   setSessionModalTab('new');
   f.mesh.value='team-a';
   f.task.dispatchEvent(new Event('input', {bubbles:true}));
   syncOnboardPickers();
   for(const b of document.querySelectorAll('#new-meshes-list input[name="meshes"]'))
     if(!b.disabled) b.checked=false;
   posts.length=0;
   f.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
   await new Promise(r=>setTimeout(r,80));
   const create=(posts.find(p=>p.url==='/api/sessions')||{}).body||{};
   return {has: Object.prototype.hasOwnProperty.call(create,'meshes'), create};
  });
  assert.equal(zero.has, false,
    'with every extra box unticked the create omits "meshes" — the daemon reads a '
    + 'missing key as "just the one team", and an empty list would say it longer');
  assert.equal(zero.create.mesh, 'team-a', '...and still names the main team');

  /* --- n picks, and one taken back before the submit ---------------------- */
  const many = await page.evaluate(async () => {
   const f=document.getElementById('new-session');
   meshCache=[{name:'team-a'},{name:'team-b'},{name:'team-c'},{name:'team-d'}];
   setSessionModalTab('new');
   f.mesh.value='team-a';
   f.task.dispatchEvent(new Event('input', {bubbles:true}));
   syncOnboardPickers();
   const boxes=()=>[...document.querySelectorAll('#new-meshes-list input[name="meshes"]')];
   for(const b of boxes()) if(!b.disabled) b.checked=true;
   const allPicked=boxes().filter(b=>b.checked&&!b.disabled).map(b=>b.value);
   // Untick one, exactly as a click does it, and re-sync the way the page
   // does on the next poll: the untick has to SURVIVE the rebuild.
   boxes().find(b=>b.value==='team-c').checked=false;
   syncOnboardPickers();
   const afterResync=boxes().filter(b=>b.checked&&!b.disabled).map(b=>b.value);
   posts.length=0;
   f.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
   await new Promise(r=>setTimeout(r,80));
   const create=(posts.find(p=>p.url==='/api/sessions')||{}).body||{};
   return {allPicked, afterResync, sent: create.meshes};
  });
  assert.deepEqual(many.allPicked, ['team-b', 'team-c', 'team-d'],
    '0..n: three extras can be ticked at once (the disabled main box is excluded)');
  assert.deepEqual(many.afterResync, ['team-b', 'team-d'],
    'an unticked box stays unticked across a poll rebuild — this is the '
    + '"the pick cannot be released" report, and a rebuild that re-ticked it would '
    + 'put the membership back without a word');
  assert.deepEqual(many.sent, ['team-b', 'team-d'],
    '...and the untick reaches the wire: the released team is not joined');

  /* --- the Spawn child tab: the same row, the same wire -------------------- */
  const childTab = await page.evaluate(async () => {
   const f=document.getElementById('new-session');
   meshCache=[{name:'team-a'},{name:'team-b'}];
   setSessionModalTab('spawn');
   f.task.value='child task';
   f.task.dispatchEvent(new Event('input', {bubbles:true}));
   f.mesh.value='team-a';
   syncOnboardPickers();
   const boxes=[...document.querySelectorAll('#new-meshes-list input[name="meshes"]')];
   const second=boxes.find(b=>b.value==='team-b');
   if(second) second.checked=true;
   const picked=boxes.filter(b=>b.checked&&!b.disabled).map(b=>b.value);
   posts.length=0;
   f.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
   await new Promise(r=>setTimeout(r,80));
   return {mode: sessionFormView().mode, picked, urls: posts.map(p=>p.url),
           check: (posts.find(p=>p.url==='/api/sessions/check')||{}).body,
           create: (posts.find(p=>p.url==='/api/sessions/lead/children')||{}).body};
  });
  assert.equal(childTab.mode, 'spawn');
  assert.deepEqual(childTab.picked, ['team-b'], 'the row stands on the child tab too');
  assert.deepEqual(childTab.urls,
    ['/api/sessions/check', '/api/sessions/lead/children'],
    'a child is checked and then made, once each');
  assert.deepEqual(childTab.check.meshes, ['team-b'],
    'the child check carries the second team as well');
  assert.equal(childTab.check.parent, 'lead',
    '...and names the parent, because a child body inherits its mesh');
  assert.deepEqual(childTab.create.meshes, ['team-b'],
    'the CHILD create carries it too — the row is not a New-session-only idea');


  assert.deepEqual(errors, []);
  console.log('mesh payload browser: both tabs send the picked second team to the check and the create');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
