// ai-node ui/tests/panel.cjs --ime. Browser-native composition in an isolated renderer.
// No desktop keyboard, clipboard, foreground app or user draft is involved.
const assert=require('node:assert/strict');
module.exports=async function inputMethod(page,packet){
 const cdp=await page.context().newCDPSession(page);
 const note={opinion_id:'old',origin:'main',revision:'1',turn_id:'t',summary:'先核实旧存档。',lead:'新角色通过了。',
  body:'新角色通过了。\n\n'+('对照首次载入、保存、再次读取的角色位置和背包数量。\n').repeat(17),
  draft_phrasing:'再用旧档验证一次。'};
 const state=(active,id='A',n=note)=>packet({type:'state',session:{platform:'Codex',id,bound:true},
  status:{focus_label:'复核测试',ime_composing:active,editor_has_text:true},opinions:[n],
  discussions:[{thread_id:'thread',messages:[]}]});
 const compose=text=>cdp.send('Input.imeSetComposition',{text,selectionStart:text.length,selectionEnd:text.length});
 const commit=text=>cdp.send('Input.insertText',{text});
 const presence=ime_composing=>page.evaluate(ime_composing=>window.SecondLook.setPresence({ime_composing}),ime_composing);
 const boxes=()=>page.evaluate(()=>window.hitBoxes);
 const read=()=>page.evaluate(()=>{
  const e=document.activeElement;
  return {id:e.id,value:e.value,caret:e.selectionStart,end:e.selectionEnd,top:e.getBoundingClientRect().top}
 });
 const checkSilent=async()=>{
  assert.deepEqual(await boxes(),[]);
  assert.deepEqual(await page.evaluate(()=>[window.sent,window.requests,window.focusCalls]),[[],[],[]])
 };
 await page.emulateMedia({reducedMotion:'no-preference'});
 await page.evaluate(()=>{
  const ctx=document.querySelector('#silk').getContext('2d'),clear=ctx.clearRect;
  window.silkPaints=0;
  ctx.clearRect=function(...args){window.silkPaints++;return clear.apply(this,args)}
 });
 await state(false);
 await page.waitForFunction(()=>window.silkPaints>=2);
 await page.click('[aria-controls=reason]');
 const scroll=await page.evaluate(()=>{
  const p=document.querySelector('#passage');p.scrollTop=67;
  window.focusCalls=[];window.SecondLookHost.focus=on=>window.focusCalls.push(on);
  // Represent the main editor as a separate sibling outside #stage, never as #question.
  const input=document.createElement('textarea');input.id='external';input.value='先查再说';
  document.body.append(input);input.focus();input.setSelectionRange(2,2);return p.scrollTop
 });
 assert(scroll>0);
 await compose('pin');await state(true);
 await checkSilent();
 const stopped=await page.evaluate(()=>window.silkPaints);
 await compose('pinyin');await state(true);
 const blocked='正在输入拼音/选字，请确认上屏后再审阅草稿';
 await packet({type:'receipt',action:'review_draft',ok:false,session_id:'A',reason:'ime_composing',message:blocked});
 await page.waitForTimeout(2750);await checkSilent();
 assert.equal(await page.locator('#notice').textContent(),'');
 await page.evaluate(()=>{
  document.querySelector('#turnHome').click();
  window.SecondLook.setPresence({pointer_near:true});
  window.SecondLook.openConsult()
 });
 await page.setViewportSize({width:400,height:668});
 await page.waitForTimeout(100);
 await checkSilent();
 assert.equal((await read()).value,'先查pinyin再说');
 await commit('拼音');await state(false);
 await page.waitForTimeout(210);await checkSilent();
 await compose('xuan');await state(true);
 await page.waitForTimeout(530);await checkSilent();
 assert.equal(await page.evaluate(()=>window.silkPaints),stopped,'presence, state and resize must not wake hidden silk');
 await commit('选');await state(false);
 await page.waitForFunction(()=>window.hitBoxes.length>0);
 await page.waitForFunction(count=>window.silkPaints>count+1,stopped);
 assert.equal(await page.locator('#notice').textContent(),blocked);
 assert.ok(await page.locator('#notice').evaluate(n=>{
  const r=n.getBoundingClientRect();
  return r.height>0&&r.top>=0&&r.bottom<=innerHeight&&getComputedStyle(n).opacity==='1'&&
   window.hitBoxes.some(h=>h.x<=r.left&&h.x+h.w>=r.right&&h.y<=r.top&&h.y+h.h>=r.bottom)
 }));
 const final=await read();assert.equal(final.id,'external');assert.equal(final.value,'先查拼音选再说');
 assert.equal(final.caret,5);assert.equal(final.end,5);
 assert.deepEqual(await page.evaluate(()=>window.focusCalls),[]);
 assert.equal(await page.locator('[aria-controls=reason]').getAttribute('aria-expanded'),'true');
 assert.equal(await page.locator('#passage').evaluate(p=>p.scrollTop),scroll);
 await presence(true);await state(false);await checkSilent();
 await presence(false);await state(true);await checkSilent();
 await page.waitForFunction(()=>window.hitBoxes.length>0);
 assert.ok(await page.locator('[data-append]').isVisible(),'a late composing snapshot cannot latch the panel off');
 await presence(true);await state(false);await page.waitForTimeout(710);await checkSilent();
 await presence(false);
 await state(false);await state(false,'B');
 await page.waitForFunction(()=>window.hitBoxes.length>0);
 assert.equal(await page.locator('#notice').textContent(),'','do not replay a receipt from session A');
 await page.click('#turnHome');
 const checkDiscussion=async()=>{
  // The Windows host clips paint to the reported regions even when CSS is visible.
  const missing=await page.evaluate(()=>['#silk','#reading','#question','#askBox'].filter(q=>{
   const el=document.querySelector(q),r=el.getBoundingClientRect();
   const x=r.left+r.width/2,y=r.top+r.height/2;
   return !el.checkVisibility({opacityProperty:true,visibilityProperty:true})||
    !window.hitBoxes.some(b=>x>=b.x&&x<b.x+b.w&&y>=b.y&&y<b.y+b.h)
  }));
  assert.deepEqual(missing,[],'local composition must preserve discussion, backdrop and native paint regions')
 };
 await page.fill('#question','先查再说');await page.locator('#question').evaluate(q=>q.setSelectionRange(2,2));
 const original=await read();
 assert.equal(original.caret,2);
 await checkDiscussion();
 await page.evaluate(()=>window.focusCalls=[]);
 await compose('pin');await compose('pinyin');await state(false,'B');
 await checkDiscussion();
 await page.locator('#question').evaluate(q=>q.dispatchEvent(new FocusEvent('blur')));
 assert.equal(await page.evaluate(()=>document.activeElement.id),'question');
 await checkDiscussion();
 await presence(true);await checkDiscussion();await presence(false);
 await page.evaluate(()=>{
  for(const key of ['Enter','Escape'])document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true}));
  if(document.querySelector('#answerSend'))throw Error('obsolete submit button')
 });
 assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 assert.equal((await read()).value,'先查pinyin再说');
 await commit('拼音');await page.waitForTimeout(160);
 await checkDiscussion();
 assert.deepEqual(await read(),{...original,value:'先查拼音再说',caret:4,end:4});
 await compose('quxiao');await checkDiscussion();await compose('');
 await checkDiscussion();
 assert.deepEqual(await read(),{...original,value:'先查拼音再说',caret:4,end:4});
 assert.deepEqual(await page.evaluate(()=>[window.focusCalls,window.sent]),[[],[]]);
 await page.locator('#question').press('Enter');
 assert.deepEqual(await page.evaluate(()=>window.sent.map(m=>m.prompt)),['先查拼音再说']);
 await presence(true);await state(true,'C');
 assert.deepEqual(await page.evaluate(()=>window.focusCalls),[],'never re-activate a previous editor on a composing session switch');
 assert.deepEqual(await boxes(),[]);
 console.log('PASS: IME click-through, bursts, cancel, caret, evidence, direct host hint, no focus requests or accidental sends')
};
