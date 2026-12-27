// Run with ai-node ui/tests/panel.cjs. Only synthetic state enters this isolated browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

async function check(browser, suite) {
  const page = await browser.newPage({viewport: {width: 400, height: 680}, reducedMotion: 'reduce'});
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  await page.route('**/*', route => route.request().isNavigationRequest()
    ? route.fulfill({contentType: 'text/html;charset=utf-8', body: html}) : route.abort());
  await page.addInitScript(() => {
    window.requests = [];
    window.sent = [];
    window.SecondLookHost = {
      focus(){}, regions(rects){window.hitBoxes=rects},
      focusSession(sid, plat){window.requests.push({focusSession:[sid, plat]})}
    };
    window.WebSocket = class {
      static OPEN = 1;
      readyState = 1;
      constructor(){ window.socket = this; setTimeout(() => { this.onopen(); window.connected = true }, 0) }
      send(data){ window.sent.push(JSON.parse(data)) }
    };
  });
  await page.goto('https://secondlook.ui/index.html?port=1&token=' + 'a'.repeat(64));
  await page.waitForFunction(() => window.connected);

  const packet = data => page.evaluate(p => window.socket.onmessage({data: JSON.stringify(p)}), data);
  if(suite){
    await suite(page,packet);
    assert.deepEqual(errors, []);
    return;
  }
  const sent = () => page.evaluate(() => window.sent);
  const note = {opinion_id:'o', turn_id:'t', revision:'v1', can_adopt:true,
    summary:'超时后，先查支付结果。', body:'请求超时，款项可能已经扣了。先核对订单状态，再决定是否重试。',
    suggested_append:'请先核对订单状态，再决定是否重试。'};
  const focus = '正在核对超时之后的第二次请求是否仍然使用原来的订单号';
  const state = (opinions, status={}, id='A') => packet({type:'state', session:{platform:'Codex', id, bound:true},
    opinions, status:{focus_label:focus, editor_has_text:true, ghost_eligible:true, ...status}});
  const ghost = (seq, changes={}) => packet({type:'ghost_status', session_id:'A', opinion_id:'o',
    revision:'v1', seq, shown:true, reason:'shown', ...changes});
  const receipt = (changes={}) => packet({type:'receipt', session_id:'A', opinion_id:'o',
    action:'adopt', receipt_id:'r1', ok:true, can_undo:true, ...changes});
  const tip = page.locator('#tip');
  const append = page.getByRole('button', {name:'追加到草稿'});
  const undo = page.getByRole('button', {name:/撤回追加/});
  const title = page.locator('#headline');
  const noOverflow = async () => {
    for(const selector of ['#flow','#reading']){
      assert.ok(await page.locator(selector).evaluate(e => e.scrollWidth <= e.clientWidth), selector);
    }
  };

  await state([], {thinking:true});
  await noOverflow();
  assert.equal(await page.locator('#flow').textContent(), focus);
  await state([note]);
  const {opinion_id:id,suggested_append:text,revision:rev}=note, seq=1;
  assert.equal(await tip.textContent(),text);
  await append.waitFor();
  assert.equal(await page.locator('#meta [data-append]').count(),0);
  await page.waitForTimeout(650);
  assert.deepEqual(await page.evaluate(()=>window.requests), []);
  await title.hover();
  await append.waitFor();
  for(const mismatch of [{seq:seq+1},{session_id:'B'},{revision:'v2'},{opinion_id:'other'}]){
    await ghost(seq, mismatch);
    assert.equal(await tip.textContent(), text);
  }
  await ghost(seq, {shown:false, reason:'no_space_or_multiline'});
  await ghost(seq); // late duplicate must not change the rejection
  assert.equal(await tip.textContent(), text);
  await title.click();
  assert.deepEqual(await sent(), []);
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual(await sent(), [{type:'adopt',mode:'append',opinion_id:id,expected_revision:rev,expected_text:text}]);
  await receipt({session_id:'B'});
  assert.equal(await undo.count(), 0);
  await receipt();
  await undo.click();
  assert.deepEqual((await sent()).at(-1), {type:'undo',receipt_id:'r1',opinion_id:id});
  await receipt({action:'undo',receipt_id:'old'});
  assert.match(await page.locator('#draftResult').textContent(), /正在撤回/);
  await receipt({action:'undo',ok:false,message:'请回到原窗口'});
  await undo.click();
  await receipt({action:'undo',ok:false,can_undo:false,message:'原稿已编辑'});
  assert.equal(await undo.count(), 0);
  assert.equal(await append.count(), 0);
  assert.equal(await page.locator('#notice').textContent(), '原稿已编辑');

  await state([], {}, 'B');
  const modern = {...note,draft_phrasing:'我想先复核这笔订单。'};
  await state([modern], {ghost_eligible:false}, 'B');
  await ghost(seq);
  await ghost(seq+1, {session_id:'B'});
  assert.equal(await tip.textContent(), modern.draft_phrasing);
  await title.click();
  assert.equal((await sent()).length, 3);
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual((await sent()).at(-1),{type:'adopt',mode:'append',opinion_id:id,expected_revision:rev,expected_text:modern.draft_phrasing});
  await receipt({session_id:'B',receipt_id:'r2',source:'opinion'});
  await undo.click();
  await receipt({session_id:'B',receipt_id:'r2',action:'undo',can_undo:false});
  assert.equal(await undo.count(), 0);
  assert.ok(await append.isVisible());

  await page.setViewportSize({width:280,height:360});
  await page.emulateMedia({reducedMotion:'no-preference'});
  await state([], {target_theme:'dark'}, 'C');
  await state([note], {}, 'C');
  const prev=3, latest=4, oldButton=await append.elementHandle();
  const updated = {...note,revision:'v2',suggested_append:'查看最近一笔交易。\n' + 'OrderNumber'.repeat(5)};
  await state([updated], {focus_label:focus+'OrderNumber'.repeat(5)}, 'C');
  await oldButton.evaluate(b=>b.click());
  assert.equal((await sent()).length,5);
  await ghost(prev, {session_id:'C'});
  await ghost(latest, {session_id:'C',revision:'v2',shown:false,reason:'no_space_or_multiline'});
  await title.click();
  assert.equal(await tip.textContent(), updated.suggested_append);
  await noOverflow();
  await state([updated], {ime_composing:true}, 'C');
  assert.equal(await append.count(), 0);
  await state([updated], {}, 'C');
  await ghost(5, {session_id:'C',revision:'v2',shown:false,reason:'dismissed'});
  await title.click();
  assert.ok(await append.isVisible());
  await state([updated], {ime_composing:true}, 'C');
  assert.equal(await tip.textContent(),updated.suggested_append);
  await state([updated], {ghost_eligible:false}, 'C');
  assert.ok(await append.isVisible());
  await page.evaluate(() => window.SecondLook.openConsult());
  await page.locator('#question').fill('讨论测试');
  await page.keyboard.press('Escape');
  assert.equal((await sent()).length, 5);
  // Default view: a full quote must survive the label formatter as well as CSS.
  const flow = page.locator('#flow');
  const reading = page.locator('#reading');
  // Stacked focus now gets a full line. Exercise three actual lines even at full width.
  const quote = '我在核对最终交付声明是否有最新版本的复测结果支持，并确认测试记录里标明的版本确实对应最后一次修改。';
  const observation = {...note,can_adopt:false,quotes:[quote]};
  await page.mouse.move(0,0);
  await page.setViewportSize({width:399,height:322});
  await state([observation], {focus_label:''}, 'D');
  assert.equal(await flow.textContent(), '核对「'+quote+'」');
  await noOverflow();
  assert.ok(await flow.evaluate(el => el.clientHeight > 2*parseFloat(getComputedStyle(el).lineHeight)));
  assert.ok(await reading.evaluate(el => el.scrollHeight <= el.clientHeight+1));

  // This sample is deliberately taller than the entire reading viewport.
  const large = quote.repeat(7)+'末行校验';
  await state([], {focus_label:large,thinking:true}, 'E');
  assert.equal(await flow.textContent(), large);
  await page.waitForFunction(() => document.querySelector('#flow').clientHeight > document.querySelector('#reading').clientHeight);
  await noOverflow();
  await page.waitForFunction(() => document.querySelector('#reading').scrollTop > 10, null, {timeout:6000});
  await page.waitForFunction(() => {
    const el = document.querySelector('#reading');
    return el.scrollHeight-el.scrollTop-el.clientHeight <= 1;
  }, null, {timeout:18000});
  assert.ok(await flow.evaluate(el => el.getBoundingClientRect().bottom <= el.closest('#reading').getBoundingClientRect().bottom+1));
  await flow.hover({position:{x:5,y:120}});
  await page.mouse.wheel(0,-40);
  await page.mouse.move(0,0);
  await page.waitForFunction(() => {
    const el = document.querySelector('#reading');
    return el.scrollHeight-el.scrollTop-el.clientHeight > 15;
  });
  await page.waitForTimeout(300);
  const manualTop = await reading.evaluate(el => el.scrollTop);
  await page.waitForTimeout(3200);
  assert.equal(await reading.evaluate(el => el.scrollTop), manualTop);
  await state([], {focus_label:'已核对'}, 'E');
  assert.equal(await reading.evaluate(el => el.scrollTop), 0);
  assert.equal((await sent()).length, 5);
  await page.setViewportSize({width:400,height:680});
  await page.emulateMedia({reducedMotion:'reduce'});
  const candidate = n => ({...note,origin:'draft',revision:'r'+n,turn_id:'turn'+n,
    draft_phrasing:'核对'.repeat(Math.floor(n/2))+(n%2?'。':'')});
  for(const n of [110,111,139,265]){
    const item = candidate(n);
    await state([item], {ghost_eligible:false}, 'E');
    assert.equal(await tip.textContent(),item.draft_phrasing);
    assert.equal(await append.count(),1);
    await noOverflow();
  }
  assert.equal((await sent()).length,5);
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual((await sent()).slice(5),[{type:'adopt',mode:'append',opinion_id:'o',
    expected_revision:'r265',expected_text:candidate(265).draft_phrasing}]);
  await state([], {}, 'F');
  await state([candidate(139)], {thinking:true}, 'F');
  await state([candidate(139)], {editor_has_text:false,ghost_eligible:false}, 'F');
  await page.waitForTimeout(650);
  assert.ok(await append.isVisible());
  assert.deepEqual(await page.evaluate(()=>window.requests), []);
  assert.equal(await page.getByRole('button', {name:'查看草稿建议'}).count(),0);
  assert.deepEqual(errors, []);
  console.log('PASS: wrapping, full quote, scrolling, direct phrasing, append, undo, sessions, revision, IME, ghost isolation, consult');
}

async function run(suite) {
  const browser = await chromium.launch({channel:'chrome', headless:true,
    args:['--disable-background-networking','--disable-sync','--disable-component-update']});
  try { await check(browser,suite) } finally { await browser.close() }
}
module.exports=run;
if(require.main===module){
 const suite = process.argv.includes('--fleet') ? require('./fleet_and_chains.cjs') :
    process.argv.includes('--flow') ? require('./flow.cjs') :
    process.argv.includes('--ime') ? require('./ime.cjs') :
    process.argv.includes('--quiet') ? require('./quiet.cjs') :
    process.argv.includes('--phrase') ? require('./phrase.cjs') :
    process.argv.includes('--rest') ? require('./rest.cjs') :
    process.argv.includes('--handover') ? require('./handover.cjs') :
    process.argv.includes('--glance') ? require('./glance.cjs') :
    process.argv.includes('--model-review') ? require('./model_review.cjs') :
    process.argv.includes('--silk') ? require('./silk.cjs') :
    process.argv.includes('--consult') ? require('./consult.cjs') :
    process.argv.includes('--tone') ? require('./tone.cjs') :
    process.argv.includes('--audience') ? require('./audience.cjs') :
    process.argv.includes('--draft') ? require('./draft.cjs') :
    process.argv.includes('--polish') ? require('./polish.cjs') :
    process.argv.includes('--reading') ? require('./reading.cjs') :
    process.argv.includes('--nudge-bridge') ? require('./nudge_bridge.cjs') :
    process.argv.includes('--nudge') ? require('./nudge.cjs') : null;
  run(suite).catch(error => { console.error(error); process.exitCode = 1 });
}
