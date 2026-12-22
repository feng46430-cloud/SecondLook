// ai-node ui/tests/panel.cjs --draft. Simulate the host, never an actual draft or clipboard.
const assert = require('node:assert/strict');

module.exports = async function checkDraft(page,packet) {
  const opinion={track:'observe',origin:'draft',opinion_id:'a',turn_id:'t',revision:'v1',
    summary:'别漏了第二次退款。',body:'核对退款流水。',draft_phrasing:'我想先核对这两笔退款。\n请分开列出时间和金额。'};
  const state=(opinions=[opinion],status={},id='A',discussions=[])=>packet({type:'state',
    session:{platform:'AGY',bound:true,id},opinions,discussions,status:{ghost_eligible:false,editor_has_text:true,...status}});
  const completion={type:'draft_completion',session_id:'A',draft_seq:7,base_text:'未发草稿样本',text:' 轻浮窗专用内容',cleared:false};
  const receipt=(changes={})=>packet({type:'receipt',action:'adopt',session_id:'A',source:'completion',
    opinion_id:'',receipt_id:'c1',ok:true,can_undo:true,...changes});
  const sent=()=>page.evaluate(()=>window.sent);
  const tip=page.locator('#tip'),append=page.locator('[data-append]'),result=page.locator('#draftResult');
  const undoCompletion=page.getByRole('button',{name:'撤回补写'});
  const undoOpinion=page.getByRole('button',{name:'撤回追加'});
  const noGhost=async()=>assert.deepEqual(await page.evaluate(()=>window.requests),[]);
  const adopted={type:'adopt',mode:'append',opinion_id:'a',expected_revision:'v1',expected_text:opinion.draft_phrasing};
  await page.mouse.move(0,0);
  await state();
  assert.equal(await tip.textContent(),opinion.draft_phrasing);
  assert.ok(await append.isVisible());
  assert.equal(await page.evaluate(()=>document.body.classList.contains('expanded')),false);
  for(const event of [completion,{...completion,cleared:true,text:'',base_text:''},{...completion,session_id:'B'}]){
    await packet(event);
    assert.equal(await tip.textContent(),opinion.draft_phrasing);
    const html=await page.content();
    assert.ok(!html.includes(completion.base_text)&&!html.includes(completion.text));
  }
  await receipt({session_id:'B'});
  await receipt({ok:false,receipt_id:'',can_undo:false,reason:'stale_completion',message:'补写已过期'});
  assert.equal(await page.locator('#notice').textContent(),'补写已过期');
  assert.equal(await result.textContent(),'');
  assert.deepEqual(await sent(),[]);
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual(await sent(),[adopted]);
  // A Tab receipt can arrive while an unrelated opinion append is still pending.
  await receipt();
  assert.ok(await undoCompletion.isDisabled());
  assert.equal(await tip.getAttribute('aria-busy'),'true');
  await receipt({source:'opinion',opinion_id:'a',receipt_id:'o1'});
  await receipt(); // a replay must not replace the newer undo target
  await state([{...opinion,revision:'v2',draft_phrasing:'我想先看到账记录。'}]);
  assert.ok(await append.isVisible());
  await undoOpinion.click();
  assert.deepEqual((await sent()).at(-1),{type:'undo',opinion_id:'a',receipt_id:'o1'});
  await receipt({action:'undo',source:undefined,receipt_id:'o1',opinion_id:'a',can_undo:false});
  assert.ok(await undoCompletion.isVisible());
  await state([], {ime_composing:true});
  assert.ok(await undoCompletion.isDisabled());
  await state([]);
  await undoCompletion.click();
  assert.deepEqual((await sent()).at(-1),{type:'undo',opinion_id:'',receipt_id:'c1'});
  await receipt({action:'undo',source:undefined,receipt_id:'bad'});
  assert.match(await result.textContent(),/正在撤回/);
  await receipt({action:'undo',source:undefined,ok:false,message:'请回到原窗口'});
  await undoCompletion.click();
  await receipt({action:'undo',source:undefined,can_undo:false});
  await receipt();
  assert.equal(await result.textContent(),'');
  await receipt({receipt_id:'c2'});
  await state([opinion],{},'B');
  await receipt({receipt_id:'c3'});
  assert.equal(await result.textContent(),'');
  await state([{...opinion,draft_phrasing:'',suggested_append:'旧话术'}],{},'B');
  assert.equal(await tip.textContent(),'');
  await state([opinion],{quiet:true},'B');
  assert.equal(await append.count(),0);
  await state([opinion],{paused:true},'B');
  assert.equal(await append.count(),0);
  const consult={...opinion,opinion_id:'ask',track:'consult',origin:'consult',draft_phrasing:'我想再看看时间线。'};
  const threads=[{thread_id:'thread',messages:[{role:'assistant',content:'有两笔记录。',opinion_id:'ask'}]}];
  await state([opinion,consult],{},'B',threads);
  await page.evaluate(()=>window.SecondLook.openConsult());
  assert.equal(await tip.textContent(),consult.draft_phrasing);
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual((await sent()).at(-1),{...adopted,opinion_id:'ask',expected_text:consult.draft_phrasing});
  await receipt({source:'opinion',session_id:undefined,opinion_id:'ask',receipt_id:'',ok:false,can_undo:false,
    reason:'stale_opinion',message:'请核对最新内容'});
  assert.equal(await page.locator('#notice').textContent(),'请核对最新内容');
  await page.keyboard.press('Escape');
  await state([opinion],{ghost_eligible:true},'B');
  await page.waitForTimeout(650);
  assert.equal(await tip.textContent(),opinion.draft_phrasing);
  assert.equal((await sent()).length,5);
  await noGhost();
  console.log('PASS: phrasing, independent completion, overlapping receipts, undo IDs, session reset, consult, no ghost calls');
};
