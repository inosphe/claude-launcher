// The quick-fork merge press reads GET /merge-check first and, when the
// reading found something or could not check, shows a separate popup that
// only confirms or cancels (claunch-fnu6g.5). Display only: the reading is
// the daemon's (tests/test_fork_merge_check.py).
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const root = path.join(__dirname, '../../src/claude_launcher/web/static');
(async()=>{
 const browser = budgeted(await chromium.launch({headless:true}));
 try {
  const page = await browser.newPage({viewport:{width:1280,height:800}});
  await page.route('http://fmc.test/**', async route=>{
   const u = new URL(route.request().url());
   if(u.pathname.startsWith('/api/')) return route.fulfill({json:{}});
   const file = u.pathname==='/'?'index.html':u.pathname.replace('/static/','');
   let body = fs.readFileSync(path.join(root,file));
   if(file==='app.js') body=body.toString().replace(/^boot\(\);$/m, '');
   return route.fulfill({body,contentType:file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html'});
  });
  await page.goto('http://fmc.test/');
  await page.evaluate(()=>{
   window.__calls=[];
   window.__check={checked:true,findings:true,head:'abcdef0123456789',
     lines:['복사본(a-qf1)이 만든 커밋 1개: 1111111 work','원본 트리에 커밋되지 않은 변경 2개(작성자 구분 불가): x.py, y.py']};
   sessionsCache=[{name:'a-qf1',quick_fork_of:'a',status:'idle'}];
   window.api=async(url,opts)=>{
    if(String(url).includes('a-qf1')) window.__calls.push([url,(opts||{}).method||'GET']);
    if(url.endsWith('/merge-check')) return {ok:true,json:async()=>window.__check};
    return {ok:true,json:async()=>({kind:'merge',target:'a',requested_at:'t',sessions:[]})};
   };
   window.refreshSessions=async()=>{};
   window.syncSessionHandoffControls=()=>{};
  });
  // findings: the popup shows the daemon's lines and the two answers
  let pending = page.evaluate(()=>requestHandoff('a-qf1','','merge'));
  await page.waitForSelector('#modal-overlay:not(.hidden)');
  assert.equal(await page.locator('#modal-title').textContent(),'Merge a-qf1: 머지 전 확인');
  const body = await page.locator('#modal-body').textContent();
  assert(body.includes('• 복사본(a-qf1)이 만든 커밋 1개'),body);
  assert(body.includes('원본 트리에 커밋되지 않은 변경 2개(작성자 구분 불가)'),body);
  assert(body.includes('검사한 HEAD: abcdef012345'),body);
  assert.deepEqual(await page.locator('#modal-actions button').allTextContents(),['취소','확인하고 계속']);
  await page.locator('#modal-actions button',{hasText:'취소'}).click();
  assert.equal(await pending,null);
  const afterCancel=await page.evaluate(()=>window.__calls);
  assert.deepEqual(afterCancel,[['/api/sessions/a-qf1/merge-check','GET']],JSON.stringify(afterCancel));
  // confirmed: the press goes on
  pending = page.evaluate(()=>requestHandoff('a-qf1','','merge'));
  await page.waitForSelector('#modal-overlay:not(.hidden)');
  await page.locator('#modal-actions button',{hasText:'확인하고 계속'}).click();
  await pending;
  assert.deepEqual((await page.evaluate(()=>window.__calls)).slice(1).map(c=>c[1]),['GET','POST']);
  // nothing found: no popup, straight to the request
  await page.evaluate(()=>{window.__calls=[];window.__check={checked:true,findings:false,lines:['fork 뒤 변경 없음']};});
  await page.evaluate(()=>requestHandoff('a-qf1','','merge'));
  assert(await page.locator('#modal-overlay.hidden').count()===1);
  assert.deepEqual((await page.evaluate(()=>window.__calls)).map(c=>c[1]),['GET','POST']);
  // no record: the skip is shown, then confirm/cancel
  await page.evaluate(()=>{window.__check={checked:false,findings:false,lines:['fork 시점 기록 없음, 검사 생략']};});
  pending = page.evaluate(()=>requestHandoff('a-qf1','','merge'));
  await page.waitForSelector('#modal-overlay:not(.hidden)');
  assert((await page.locator('#modal-body').textContent()).includes('fork 시점 기록 없음, 검사 생략'));
  await page.locator('#modal-actions button',{hasText:'취소'}).click();
  assert.equal(await pending,null);
  console.log('quick-fork merge check popup: passed');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
