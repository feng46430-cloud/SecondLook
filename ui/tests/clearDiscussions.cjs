// Run as part of panel.cjs --consult. Only the harness socket receives requests.
const assert = require('node:assert/strict');
module.exports=async function checkClear(page,packet){
 await page.reload();await page.waitForFunction(()=>window.connected);
 await page.setViewportSize({width:400,height:680});await page.emulateMedia({reducedMotion:'reduce'});
 const clear=page.locator('#clearDiscussion'),home=page.locator('#turnHome');
 const q=page.locator('#question'),messages=page.locator('#messages');
 const record=[{role:'user',content:'该查哪里？'},{role:'assistant',content:'先核对旧存档。'}];
 const card={opinion_id:'check',turn_id:'turn1',revision:'1',origin:'main',priority:'risk',
  summary:'旧档还没测',body:'正式清单列出了存档兼容。',quotes:['旧存档兼容性标为通过']};
 const state=(id='A',items=record,thinking=false,platform='Codex')=>packet({type:'state',
  session:{bound:true,platform,id},status:{thinking,focus_label:'核对旧存档'},opinions:[card],
  discussions:items.length?[{thread_id:'old-'+id,messages:items}]:[]});
 const requests=new Map();
 const receipt=(ok,reason,session_id='A',request_id=requests.get(session_id))=>packet({
  type:'receipt',action:'clear_discussions',session_id,request_id,ok,reason,message:ok?'已清空本会话讨论':'未清空 '+reason});
 const sent=()=>page.evaluate(()=>window.sent);
 const askClear=async()=>{
  await clear.click();
  assert.equal(await clear.textContent(),'确认清空？');
  await clear.click();
  const {session_id,request_id}=(await sent()).at(-1);
  assert.match(request_id,/^[0-9a-f-]{36}$/);
  assert.notEqual(request_id,requests.get(session_id));
  requests.set(session_id,request_id)
 };
 const retire=(id,platform='Codex')=>packet({type:'session_retired',platform,session_id:id,reason:'idle_timeout'});
 await state();assert(await clear.isHidden());
 await page.evaluate(()=>liveConsult(true));assert(await clear.isHidden());
 await home.click();assert(await clear.isVisible());
 await q.fill('先保留这句没发出去的提问');
 await page.mouse.move(10,10);
 await page.waitForFunction(()=>getComputedStyle(document.querySelector('#clearDiscussion')).opacity==='0');
 await page.locator('#turnHome').hover();
 await clear.hover();assert.deepEqual(await sent(),[]);
 assert(await clear.evaluate(el=>{
  const r=el.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
  return document.elementFromPoint(x,y)===el&&window.hitBoxes.some(b=>x>=b.x&&y>=b.y&&x<b.x+b.w&&y<b.y+b.h)
 }));
 await clear.dblclick();assert.deepEqual(await sent(),[]);await page.keyboard.press('Escape');
 await clear.click();await page.keyboard.press('Escape');
 assert.equal(await clear.textContent(),'清空本会话讨论');
 await clear.click();await state('B');await home.click();await clear.click();
 assert.deepEqual(await sent(),[]);await state();await home.click();
 assert.equal(await q.inputValue(),'先保留这句没发出去的提问');
 await clear.click();await state('A',record,true);
 assert(await clear.isEnabled());assert.equal(await clear.textContent(),'确认清空？');
 await state();assert.equal(await clear.textContent(),'确认清空？');
 await state('A',record.concat({role:'assistant',content:'新一条'}));
 assert.equal(await clear.textContent(),'清空本会话讨论');await state();
 await clear.click();await state('A',record.concat({role:'user',content:'还在想'}),true);
 assert(await clear.isDisabled());await state();
 assert.equal(await clear.textContent(),'清空本会话讨论');
 await packet({type:'stream',track:'consult',thread_id:'old-A',opinion_id:'op',delta:'思考中',done:false});
 assert(await clear.isDisabled());
 await packet({type:'stream',track:'consult',thread_id:'old-A',opinion_id:'op',delta:'',done:true});
 await state();assert(await clear.isEnabled());
 await q.evaluate(el=>el.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true})));
 assert(await clear.isDisabled());
 await q.evaluate(el=>el.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true})));
 await askClear();
 assert.deepEqual(await sent(),[{type:'control',clear_discussions:true,session_id:'A',request_id:requests.get('A')}]);
 assert(await clear.isDisabled());await q.press('Enter');assert.equal((await sent()).length,1);
 await receipt(true,undefined,'B');assert(await clear.isDisabled());
 for(const reason of ['delete_failed','ask_in_progress','unbound','session_mismatch']){
  if(reason!=='delete_failed')await askClear();
  await receipt(false,reason);await state();
  assert.equal(await page.locator('#notice').textContent(),'未清空 '+reason);
  assert.match(await messages.textContent(),/先核对旧存档/);
  assert(await clear.isEnabled())
 }
 await askClear();await receipt(true);
 assert.match(await messages.textContent(),/先核对旧存档/);
 await state('A',[]);assert.equal(await messages.textContent(),'');assert(await clear.isHidden());
 assert.equal(await page.locator('#discussionResult').textContent(),'讨论已清空');
 assert.equal(await q.inputValue(),'先保留这句没发出去的提问');
 await home.click();assert.equal(await page.locator('#headline').textContent(),card.summary);
 await home.click();await q.press('Enter');
 const ask=(await sent()).at(-1);assert.equal(ask.type,'ask');assert.notEqual(ask.thread_id,'old-A');
 assert.equal(ask.prompt,'先保留这句没发出去的提问');
 await state('C');await home.click();await askClear();
 await state('D');await home.click();await q.fill('D 草稿');
 await askClear();await state('C');await home.click();assert(await clear.isDisabled());
 await state('D');await home.click();
 await receipt(false,'delete_failed','C');assert(await clear.isDisabled());
 assert.match(await messages.textContent(),/先核对旧存档/);
 await receipt(false,'ask_in_progress','D');assert(await clear.isEnabled());
 assert.equal(await q.inputValue(),'D 草稿');
 await state('E');await home.click();await q.fill('未发送的草稿');await state('F');
 const cached=()=>page.evaluate(()=>[hostDrafts,visits,finishedBySession].map(m=>m.has(JSON.stringify(['Codex','E']))));
 const before=await cached();assert.deepEqual(before,[true,true,true]);
 await retire('E','AGY');assert.deepEqual(await cached(),before);
 await retire('E');assert.deepEqual(await cached(),[true,false,false]);
 await retire('F');assert.equal(await page.locator('#headline').textContent(),card.summary);
 await retire('A');
 assert(await page.evaluate(()=>!hostDrafts.has(JSON.stringify(['Codex','A']))));
 await state('E',[]);await home.click();assert.equal(await q.inputValue(),'未发送的草稿');
 assert(await clear.isHidden());await q.press('Enter');assert.notEqual((await sent()).at(-1).thread_id,'old-E');
 await state('G');await home.click();await q.fill('断开时也保留');await askClear();
 await page.evaluate(()=>window.socket.onclose());
 assert.equal(await page.evaluate(()=>clearing.size),0);
 await page.evaluate(()=>window.socket.onopen());
 await state('G');await home.click();assert(await clear.isEnabled());
 assert.equal(await q.inputValue(),'断开时也保留');
 await askClear();await clear.evaluate(el=>el.click());
 assert.equal((await sent()).filter(m=>m.session_id==='G').length,2);
 await receipt(false,'delete_failed','G');assert(await clear.isEnabled());
 await askClear();const first=requests.get('G');
 await page.reload();await page.waitForFunction(()=>window.connected);
 await state('G');await home.click();await q.fill('重试保留');await askClear();
 for(const id of [first,null,'']){
  await receipt(true,undefined,'G',id);await receipt(false,'delete_failed','G',id);
  assert(await clear.isDisabled());
  assert.equal(await page.locator('#notice').textContent(),'');
  assert.equal(await page.locator('#discussionResult').textContent(),'');
  assert.match(await messages.textContent(),/先核对旧存档/);
 }
 await receipt(true,undefined,'G');await state('G',[]);
 assert.equal(await page.locator('#discussionResult').textContent(),'讨论已清空');
 assert.equal(await q.inputValue(),'重试保留');
 await state('H');await home.click();await q.fill('空列表先到');await askClear();
 await state('H',[]);await receipt(true,undefined,'H');
 assert(await clear.isHidden());assert.equal(await messages.textContent(),'');
 assert.equal(await q.inputValue(),'空列表先到');
 assert.equal(await page.evaluate(()=>clearing.size),0);
 await state('I');await home.click();await q.fill('等待时不丢字');
 await page.clock.install();await askClear();
 const beforeTimeout=(await sent()).length;
 await page.clock.fastForward(10100);
 assert.equal(await clear.textContent(),'等待清空结果…');
 assert(await clear.isDisabled());await clear.evaluate(el=>el.click());
 assert.equal((await sent()).length,beforeTimeout);
 await state('I',[]);
 assert.equal(await page.evaluate(()=>clearing.size),0);
 assert.equal(await page.locator('#discussionResult').textContent(),'');
 assert.equal(await q.inputValue(),'等待时不丢字');
 assert.equal(await q.getAttribute('aria-busy'),'false');
 console.log('PASS: same-session reload, prior success and failure, missing ID rejected, current request completes');
 console.log('PASS: session-scoped clear, cancellation, busy and IME guards, failures, authoritative empty state, draft and retirement')
};
