// ai-node ui/tests/panel.cjs --quiet. Check the real reading surface, without a toolbar or context menu.
const assert=require('node:assert/strict');
module.exports=async(page,packet)=>{
 const card={opinion_id:'ship',turn_id:'t',revision:'a',origin:'draft',track:'observe',audience:'user',
  summary:'测试通过了，线上还没用上修复。',lead:'线上版本发布于 14:30，修复在 15:10 才合入。',
  body:'线上版本发布于 14:30，修复在 15:10 才合入。\n\n通过测试的是开发版。',draft_phrasing:'先核对线上版本，再确认修复是否生效。'};
 const ai={...card,opinion_id:'ping',origin:'main',audience:'ai',draft_phrasing:'',summary:'核对构建号。'};
 const state=o=>packet({type:'state',session:{bound:true,platform:'AGY',id:'S'},opinions:[o,ai],
   status:{current_turn_id:'t',focus_label:'核对这次修复的发布记录',model_catalog:{AGY:[],Codex:[]},model_config:{}}});
 const el=s=>page.locator(s),wait=ms=>page.waitForTimeout(ms);
 const presence=pointer_near=>page.evaluate(pointer_near=>window.SecondLook.setPresence({pointer_near}),pointer_near);
 await page.evaluate(()=>{
  window.drags=[];
  Object.assign(window.SecondLookHost,{startDrag:()=>window.drags.push('move'),resetPosition:()=>window.drags.push('reset')})
 });
 await state(card);await presence(false);await wait(530);
 const verify=async()=>{
  const sample=await page.evaluate(()=>({
   buttons:[...document.querySelectorAll('#side button')].filter(b=>b.getClientRects().length).map(b=>b.id),
   boxes:window.hitBoxes,bar:document.querySelector('#actions').offsetHeight
  }));
  assert.deepEqual(sample.buttons,['turnHome']);assert.equal(sample.bar,0);
  assert.equal(sample.boxes.length,2);
  for(const x of [15,29,60,341,374,382]){
   assert.ok(!sample.boxes.some(b=>x>=b.x&&x<b.x+b.w&&146>=b.y&&146<b.y+b.h),'old hit surface '+x)
  }
  return sample.boxes
 };
 const first=await verify();
 await presence(true);
 for(const sel of ['#artboard','#flow','#headline','#tip .phrase']){
  await el(sel).hover();await wait(510);assert.deepEqual(await verify(),first)
 }
 assert.deepEqual(await page.evaluate(()=>[window.sent,window.drags]),[[],[]]);
 await el('#headline').click();assert.ok(await el('#reason').isVisible());
 await el('#headline').click();assert.ok(await el('#reason').isHidden());
 await el('#tapHistory').click();assert.match(await el('#tapRows').innerText(),/核对构建号/);
 await el('#tapBack').click();await wait(300);await verify();
 await page.emulateMedia({reducedMotion:'no-preference'});
 const hit=sel=>el(sel).evaluate(n=>{
  const r=n.getBoundingClientRect(),x=r.left+r.width/2,y=r.top+r.height/2;
  return document.querySelector('#turnHome').contains(document.elementFromPoint(x,y))&&
   window.hitBoxes.some(b=>x>=b.x&&x<b.x+b.w&&y>=b.y&&y<b.y+b.h)
 });
 const pos=()=>el('#turnHome').evaluate(e=>e.getBoundingClientRect().top);
 const y=await pos();
 for(const part of ['#historyMark','#turnHome b','#turnHome .div']){
  assert.ok(await hit(part),part);assert.equal(await hit('#flow'),false);
  await el(part).click();
  assert.equal(await page.evaluate(()=>document.activeElement.id),'question');
  assert.equal(await el('#turnHome').getAttribute('aria-expanded'),'true');
  assert.ok(await el('#question').isVisible()&&await el('#tapLog').isHidden());
  assert.ok(Math.abs((await pos())-y)<2);
  if(part==='#historyMark')await el('#question').fill('先别发，我还没写完。');
  else assert.equal(await el('#question').inputValue(),'先别发，我还没写完。');
  await el(part==='#turnHome b'?'#exit':part).click();
  assert.ok(await el('#question').isHidden());
  assert.equal(await el('#turnHome').getAttribute('aria-expanded'),'false');
  assert.ok(await el('#headline').isVisible());
 }
 await wait(430);await page.emulateMedia({reducedMotion:'reduce'});
 assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 await page.mouse.move(191,80);await page.mouse.down();await page.mouse.move(193,81);
 assert.deepEqual(await page.evaluate(()=>window.drags),[]);
 await page.mouse.move(212,76);await page.mouse.up();await el('#artboard').dblclick();
 assert.deepEqual(await page.evaluate(()=>window.drags),['move','reset']);
 await page.evaluate(()=>{
  window.contextChecks=[];
  window.addEventListener('contextmenu',e=>window.contextChecks.push(e.defaultPrevented))
 });
 await el('#artboard').click({button:'right'});
 await state({...card,revision:'b'});
 await el('#headline').click({button:'right'});
 await el('#turnHome').focus();await page.keyboard.press('Shift+F10');
 assert.deepEqual(await page.evaluate(()=>window.contextChecks),[true,true,true]);
 assert.equal(await el('#commands,#dismissCurrent,#reviewDraft,#tone,#autoTone,[role=menu]').count(),0);
 assert.equal(await page.evaluate(()=>document.activeElement.id),'turnHome');
 assert.ok(await el('#reason').isHidden());
 await el('#turnHome').evaluate(e=>e.blur());await verify();
 assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 console.log('PASS: no toolbar, empty action row, ghost hits or dismissal command; inline evidence/history/discussion, drag and reset');
 await page.mouse.move(0,630);await presence(false);
 const draft={...card,summary:'草稿里少了日期。',lead:'核对日期。',body:'核对日期。',draft_phrasing:'请确认日期。',updated_at:20};
 const main={...draft,origin:'main',opinion_id:'check',summary:'还差一次复验。',updated_at:10};
 const mixed=(o=draft)=>packet({type:'state',session:{bound:true,id:'mixed',platform:'AGY'},
   status:{current_turn_id:'t',editor_has_text:true},opinions:[o,main,ai]});
 await mixed();
 assert.equal(await el('#headline').textContent(),draft.summary);
 const see=summary=>page.waitForFunction(s=>document.querySelector('#headline').textContent===s,summary,{timeout:10500});
 await see(main.summary);await mixed();
 assert.doesNotMatch(await el('#reading').innerText(),/草稿里少了日期/);
 await see('');await mixed();await wait(600);
 assert.equal(await el('#headline').textContent(),'');
 await mixed({...draft,revision:'new',summary:'日期改到了周日。'});await see('日期改到了周日。');
 assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 console.log('PASS: unattended draft + main handover, no replay, new revision shown without a write or rejection')
};
