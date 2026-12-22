// ai-node ui/tests/panel.cjs --rest. Exercise the final card with real timers and a synthetic host.
const assert=require('node:assert/strict');
module.exports=async function rest(page,packet){
 const card={opinion_id:'port',turn_id:'t',revision:'a',track:'observe',origin:'main',audience:'user',
  summary:'回程去新港。',lead:'周末改了。',body:'周末改了。\n\n看新的时刻表。',draft_phrasing:'帮我核实登船时间。'};
 const state=(items,id='A',turn='t',last_event)=>packet({type:'state',session:{bound:!!id,id,platform:'AGY'},
  opinions:items,status:{current_turn_id:turn,focus_label:'核对出发港',model_catalog:{},model_config:{}},last_event});
 const el=s=>page.locator(s),wait=t=>page.waitForTimeout(t);
 const line=async text=>assert.equal(await el('#headline').textContent(),text);
 const quiet=async(ms=6000)=>{
  await page.waitForFunction(()=>document.body.classList.contains('resting'),null,{timeout:ms});await wait(520);
  await line('');assert.ok(!await el('#actions button:visible').count());
  assert.equal(await el('#flow').textContent(),'核对出发港')
 };
 const presence=p=>page.evaluate(p=>window.SecondLook.setPresence(p),p);
 const silent=async()=>assert.deepEqual(await page.evaluate(()=>[window.sent,window.requests,window.focusCalls]),[[],[],[]]);
 await page.evaluate(()=>{window.focusCalls=[];window.SecondLookHost.focus=v=>window.focusCalls.push(v)});
 await page.emulateMedia({reducedMotion:'no-preference'});
 // (0,0) is inside the DOM artboard but outside the actual native silk region.
 const away=async()=>{await page.mouse.move(0,650);await presence({pointer_near:false})};
 await away();await state([card]);
 await wait(620);const point=await el('[data-append]').evaluate(b=>{
  const r=b.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]
 });
 const hit=()=>page.evaluate(([x,y])=>hitBoxes.some(r=>x>=r.x&&y>=r.y&&x<r.x+r.w&&y<r.y+r.h),point);
 assert.ok(await hit());await wait(4750);await line(card.summary);
 await quiet();assert.equal(await hit(),false);
 const small=await page.evaluate(()=>window.hitBoxes);
 assert.equal(small.length,2);assert.ok(small[1].h<70);
 await page.keyboard.press('Tab');await wait(350);
 assert.ok(await page.evaluate(()=>{
  const active=document.activeElement,r=active.getBoundingClientRect();
  return active!==document.body&&getComputedStyle(active).opacity>0&&active.checkVisibility({opacityProperty:true})&&
   hitBoxes.some(b=>r.left+r.width/2>=b.x&&r.left+r.width/2<b.x+b.w&&r.top+r.height/2>=b.y&&r.top+r.height/2<b.y+b.h)
 }),'tab focus must reveal a real, visible native target');
 await page.evaluate(()=>document.activeElement.blur());
 await state([card]);await state([], '');await state([card]);await quiet();
 await presence({pointer_near:true});await page.mouse.move(200,80);await wait(90);
 await presence({pointer_near:false});await wait(560);await line('');await away();
 await presence({pointer_near:true});await page.mouse.move(200,80);await wait(90);await away();await wait(600);await line('');
 await presence({pointer_near:true});await page.mouse.move(200,80);await wait(620);await line(card.summary);
 await presence({pointer_near:false});await wait(120);await presence({pointer_near:true});
 await wait(3550);await line(card.summary);
 await page.mouse.move(20,106);await wait(300);await presence({pointer_near:false});
 await wait(120);await el('#tip').hover();await presence({pointer_near:true});
 await wait(3400);await line(card.summary);assert.ok(!await el('#reading').evaluate(r=>r.classList.contains('yielding')));
 await el('[aria-controls=reason]').click();await el('#reason').hover();await state([card]);
 await wait(3450);await line(card.summary);
 assert.ok(await el('#reason').isVisible());
 assert.equal(await el('#tip').textContent(),card.draft_phrasing);
 await away();await quiet();await silent();
 console.log('PASS: final card, dedup after rebind, native region shrank, fly-by, linger, crossing the gap and return');
 await page.emulateMedia({reducedMotion:'reduce'});
 await state([], 'A','t2');await presence({pointer_near:true});await el('#flow').hover();await wait(570);await line(card.summary);
 assert.equal(await el('#tip').textContent(),card.draft_phrasing);
 assert.match(await el('#flow').innerText(),/回看/);
 assert.equal(await el('[data-append],[data-secondary]').count(),0);
 await state([], 'A','t2');await line(card.summary);
 await state([], 'B','t2');await wait(200);await line('');
 assert.equal(await el('#flow').getAttribute('role'),null);
 await state([], 'A','t2');await el('#flow').press('Enter');await line(card.summary);
 await state([], 'A','t2',{kind:'retracted',opinion_id:'port',reason:'self_corrected'});
 await line('');assert.equal(await el('#flow').getAttribute('role'),null);
 await away();
 const revision={...card,revision:'b',turn_id:'t2',summary:'改回旧港。',draft_phrasing:'只查旧港。'};
 await state([revision],'A','t2');await line(revision.summary);
 await quiet(8500);await presence({pointer_near:true});await el('#flow').hover();await wait(600);await line(revision.summary);
 await silent();await require('./clickPhrase.cjs')(page);
 assert.deepEqual(await page.evaluate(()=>window.sent),[{type:'adopt',opinion_id:'port',mode:'append',expected_revision:'b',expected_text:'只查旧港。'}]);
 console.log('PASS: read-only after pruning, session isolation, retraction, new revision and exact adoption');
};
