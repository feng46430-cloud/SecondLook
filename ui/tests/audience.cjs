// ai-node ui/tests/panel.cjs --audience. Only the isolated browser receives these packets.
const assert=require('node:assert/strict');
module.exports=async function checkAudience(page,packet){
 const ai={track:'observe',origin:'main',audience:'ai',opinion_id:'ping',turn_id:'t2',revision:'a',
  priority:'risk',summary:'核对第二笔退款。',lead:'查账单。',body:'查账单。\n第二笔退款还没有对应流水。',
  quotes:['第二笔已完成'],can_adopt:true,draft_phrasing:'不可追加',suggested_append:'旧版也不可追加'};
 const old={track:'observe',origin:'main',audience:'user',opinion_id:'o',turn_id:'t1',revision:'o1',
  priority:'normal',summary:'上一轮的判断。',lead:'旧要点。',body:'旧要点。\n旧证据。',draft_phrasing:'请保留旧建议。'};
 const upgrade={...old,opinion_id:ai.opinion_id,revision:'u',turn_id:'t2',summary:'再查一次退款。',
  lead:'查账单。',body:'查账单。\n核对「第二笔」到账时间。',draft_phrasing:'请分别核对两笔退款的流水。'};
 const ack=(phase,revision='a')=>({...ai,nudge_status:{revision,phase}});
 const status={current_turn_id:'t2',focus_label:'正在核对第二笔退款的时间和金额是否与订单上的两笔记录对应。'};
 const state=(opinions,id='S',extra={})=>packet({type:'state',session:{bound:true,id,platform:'Codex'},opinions,status:{...status,...extra}});
 const delta=(delta,done=false,patch={})=>packet({type:'stream',track:'observe',origin:'main',turn_id:'t2',
  audience:'ai',priority:'risk',opinion_id:'ping',delta,done,...patch});
 const el=sel=>page.locator(sel),title=el('#headline'),signal=el('#tapSignal');
 const line=async s=>assert.equal(await title.textContent(),s);
 const waitForLine=async (summary,timeout=6500)=>page.waitForFunction(s=>document.querySelector('#headline').textContent===s,summary,{timeout});
 const wait=ms=>page.waitForTimeout(ms);
 const neutral=async()=>{assert.equal(await signal.textContent(),'');assert.doesNotMatch(await el('#reading').innerText(),/已发出|已向主 AI|已收到|正在核查/)};
 const light=async()=>{
  for(const sel of ['#actions','#meta','#other','#lead','#reason','#tip','[data-append]'])assert.ok(!await el(sel).isVisible(),sel);
  assert.ok(await el('#tapHistory[role=button]').isVisible());
 };
 const coords=()=>page.evaluate(()=>['#flow','#headline'].map(s=>{const r=document.querySelector(s).getBoundingClientRect();return [r.x,r.y,r.width,r.height]}));
 await page.mouse.move(0,0);
 // A committed light note needs no receipt to retire. Repeated state must not restart the clock.
 await state([old]);await state([old,ai]);
 await line(ai.summary);await neutral();await light();
 const start=Date.now();
 await wait(2220);await state([old,ack('sent','wrong')]);await neutral();await wait(1970);await line(ai.summary);
 await waitForLine(old.summary,1600);
 const ms=Date.now()-start;assert.ok(ms>=4350&&ms<5800,'neutral dwell '+ms);
 await el('#tapHistory[role=button]').click();
 assert.equal(await el('#tapRows small').innerText(),'面向主 AI');
 await state([old,ack('sent')]);
 assert.equal(await el('#tapRows small').innerText(),'已向主 AI 发出轻拍');
 await state([old,ack('checking')]);await state([old,ack('received')]);
 assert.equal(await el('#tapRows small').innerText(),'主 AI 正在核查');
 await el('#tapBack').click();await line(old.summary);
 await state([old,ack('sent')]);await line(old.summary);
 await state([upgrade]);await line(upgrade.summary);
 assert.equal(await el('#tip').innerText(),upgrade.draft_phrasing);
 await require('./clickPhrase.cjs')(page);
 assert.deepEqual(await page.evaluate(()=>window.sent),[{type:'adopt',mode:'append',opinion_id:'ping',expected_revision:'u',expected_text:upgrade.draft_phrasing}]);
 console.log('PASS neutral '+ms+'ms, late receipt, no replay, same-ID user upgrade and append');
 // A stream can open directly into history, and the same row must survive finalization.
 await state([old],'stream',{thinking:true});await delta('核对第二笔');
 await line('核对第二笔');await light();await neutral();
 await delta('退款。\n查账单。');await line(ai.summary);
 await title.click();assert.ok(await el('#tapRows details[open]').isVisible());
 await delta('\n第二笔退款还没有对应流水。',true);
 await state([old,ai],'stream');
 assert.equal(await el('#tapRows details').count(),1);
 assert.equal(await el('#tapRows details[open] p').innerText(),ai.body+'\n\n「第二笔已完成」');
 assert.equal(await el('#tapLog [data-append]').count(),0);
 await wait(4650);await el('#tapBack').click();await page.mouse.move(0,0);
 await line(ai.summary);await neutral();
 const initial=await coords();
 await state([old,ack('sent')],'stream');
 assert.equal(await signal.innerText(),'已向主 AI 发出轻拍');assert.deepEqual(await coords(),initial);
 await wait(1050);await title.hover();await wait(1550);
 await title.evaluate(e=>getSelection().selectAllChildren(e));await page.mouse.move(0,0);
 await wait(3300);await line(ai.summary);
 await title.evaluate(()=>getSelection().removeAllRanges());await waitForLine(old.summary,4050);
 console.log('PASS stream, targeted live drawer, hover/selection/review pause and resume');
 // Exercise both entry paths, including a high priority AI frame during user interaction.
 for(const [id,base] of [['detail',old],['draft',{...old,origin:'draft'}],['risk',{...old,turn_id:'t2',priority:'risk'}],['talk',old],['drawer',old]]){
  const list=id==='drawer'?[base,{...ai,opinion_id:'other',turn_id:'t1'}]:[base];
  await state(list,id,{thinking:true});
  if(id==='detail')await el('[aria-controls=reason]').click();
  if(id==='talk')await el('#turnHome').click();
  if(id==='drawer')await el('#tapHistory[role=button]').click();
  await delta(ai.summary+'\n'+ai.body);
  if(id!=='talk')await line(base.summary);
  await delta('',true);await state([...list,ai],id);
  if(id==='talk'){assert.ok(await el('#question').isVisible());await el('#turnHome').click()}
  if(id==='drawer'){assert.equal(await el('#tapRows details').count(),2);await el('#tapBack').click()}
  if(id==='detail'){assert.ok(await el('#reason').isVisible());await el('[aria-controls=reason]').click()}
  await state([...list,ack('sent')],id);await line(base.summary);
  await el('#tapHistory[role=button]').click();assert.match(await el('#tapRows').innerText(),/核对第二笔退款/);
  await el('#tapBack').click()
 }
 await state([{...old,priority:'risk'},ai],'past');await line(ai.summary);
 await packet({type:'receipt',session_id:'past',source:'completion',action:'adopt',ok:true,can_undo:true,receipt_id:'c1',opinion_id:''});
 await light();assert.ok(await el('#draftResult button').isVisible());
 await state([upgrade],'past');await line(upgrade.summary);
 await state([], 'switch');assert.ok(!await el('#tapHistory[role=button]').isVisible());
 await state([ai],'past');await line('');
 console.log('PASS protected interactions, previous turn, independent undo, isolation');
 await page.mouse.move(0,0);await page.emulateMedia({reducedMotion:'no-preference'});
 await state([old],'update',{thinking:true});await delta('等待');
 await wait(4600);await line('等待');
 await delta('回复。\n正在确认。',true);await state([ai],'update');
 await wait(600);await state([upgrade],'update');await line(upgrade.summary);
 await wait(5000);await line(upgrade.summary);
 assert.ok(await el('[data-append]').isVisible());
 assert.equal(await el('#tip').innerText(),upgrade.draft_phrasing);
 console.log('PASS incomplete stream not timed out, upgraded card survives old timer');
 const later={...ai,opinion_id:'later',summary:'确认发票抬头。',updated_at:20};
 const middle={...ai,opinion_id:'mid',summary:'复核到账日期。',updated_at:10};
 await state([ai],'burst');
 await wait(350);await state([ai,middle,later],'burst');
 await line(ai.summary);
 await waitForLine(later.summary);
 await title.click();
 assert.equal(await el('#tapRows details').count(),3);
 assert.equal(await el('#tapRows details[open] summary span').textContent(),later.summary);
 await el('#tapBack').click();await page.mouse.move(0,0);
 await state([ai,middle,later],'burst',{current_turn_id:'t3'});
 await waitForLine('');
 await delta('过期标题',false,{turn_id:'t2'});await line('');
 console.log('PASS burst coalescing, targeted review, authoritative turn change');
};
