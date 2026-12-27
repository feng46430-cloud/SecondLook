// ai-node ui/tests/panel.cjs --audience. Verifies AI-only cards/streams are completely absent from UI.
const assert=require('node:assert/strict');
module.exports=async function checkAudience(page,packet){
 const ai={track:'observe',origin:'main',audience:'ai',opinion_id:'ping',turn_id:'t2',revision:'a',
  priority:'risk',summary:'核对第二笔退款。',lead:'查账单。',body:'查账单。\n第二笔退款还没有对应流水。',
  quotes:['第二笔已完成'],can_adopt:true,draft_phrasing:'不可追加',suggested_append:'旧版也不可追加'};
 const old={track:'observe',origin:'draft',audience:'user',opinion_id:'o',turn_id:'t1',revision:'o1',
  priority:'normal',summary:'上一轮的思路建议。',lead:'旧要点。',body:'旧要点。\n旧证据。',draft_phrasing:'请保留旧建议。'};
 const upgrade={...old,opinion_id:ai.opinion_id,revision:'u',turn_id:'t2',summary:'再查一次退款方向。',
  lead:'查账单。',body:'查账单。\n核对「第二笔」到账时间。',draft_phrasing:'请分别核对两笔退款的流水。'};
 const status={current_turn_id:'t2',focus_label:'正在梳理退款方向'};
 const state=(opinions,id='S',extra={})=>packet({type:'state',session:{bound:true,id,platform:'Codex'},opinions,status:{...status,...extra}});
 const delta=(delta,done=false,patch={})=>packet({type:'stream',track:'observe',origin:'main',turn_id:'t2',
  audience:'ai',priority:'risk',opinion_id:'ping',delta,done,...patch});
 const el=sel=>page.locator(sel),title=el('#headline');
 const line=async s=>assert.equal(await title.textContent(),s);

 await page.mouse.move(0,0);
 assert.equal(await el('#tapHistory').count(),0);
 assert.equal(await el('#tapLog').count(),0);

 // 1. Committed audience:'ai' card never enters #headline or exposes [data-append].
 await state([old]);
 await line(old.summary);
 await state([old,ai]);
 await line(old.summary);
 assert.equal(await el('#tip [data-append]').count(),1);
 await state([ai],'aiOnly');
 await line('');
 assert.equal(await el('[data-append]').count(),0);
 console.log('PASS: ai card completely hidden from UI');

 // 2. Streaming audience:'ai' never enters #headline or creates any hidden drawer text.
 await state([old],'stream',{thinking:true});
 await line(old.summary);
 await delta('核对第二笔');
 await delta('退款。\n查账单。\n第二笔退款还没有对应流水。',true);
 await state([old,ai],'stream');
 await line(old.summary);
 assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('核对第二笔'));
 console.log('PASS: streaming ai card silently ignored');

 // 3. Upgrading same opinion_id to draft/user enters #headline with #tip and working adopt.
 await state([upgrade],'stream');
 await line(upgrade.summary);
 assert.equal(await el('#tip').innerText(),upgrade.draft_phrasing);
 await require('./clickPhrase.cjs')(page);
 assert.deepEqual(await page.evaluate(()=>window.sent),[{type:'adopt',mode:'append',opinion_id:'ping',expected_revision:'u',expected_text:upgrade.draft_phrasing}]);
 console.log('PASS: draft/user card enters reading surface with adopt');

 // 4. Protected interactive states remain undisturbed by incoming audience:'ai' frames.
 await state([old],'talk',{thinking:true});
 await el('#turnHome').click();
 await delta(ai.summary+'\n'+ai.body,true);
 await state([old,ai],'talk');
 assert.ok(await el('#question').isVisible());
 await el('#turnHome').click();
 console.log('PASS: protected talk view undisturbed by ai frames');
};
