// ai-node ui/tests/panel.cjs --model-review. Uses the same isolated host as --draft.
const assert=require('node:assert/strict');
module.exports=async function tools(page,packet){
 const model_catalog={AGY:[{id:'a',name:'ModelAlpha',efforts:['medium','high']},{id:'b',name:'Basic',efforts:[]}],
  Codex:[{id:'x',name:'CodexAlpha',efforts:['low','high','xhigh']},{id:'y',name:'Lite',efforts:['low']}]};
 const baseline={agy_model:'follow',agy_effort:'follow',codex_model:'follow',codex_effort:'follow'};
 const opinion={opinion_id:'o',turn_id:'t',revision:'1',origin:'main',track:'observe',
  summary:'请核对存档。',lead:'还缺旧版本。',body:'还缺旧版本。\n\n只测了新存档。',draft_phrasing:'请核对旧版本存档。'};
 const state=(config=baseline,id='A',more={})=>packet({type:'state',session:{platform:'AGY',id,bound:!!id},
  status:{target_theme:'light',model_config:{...config,effective_model:'ModelAlpha',effective_effort:'medium'},model_catalog,...more},opinions:[opinion]});
 const receipt=(reason,message,session_id='A')=>packet({type:'receipt',action:'review_draft',reason,message,session_id,
  ok:['started','queued'].includes(reason),can_undo:false,receipt_id:'',opinion_id:''});
 const at=s=>page.locator(s),sent=()=>page.evaluate(()=>window.sent);
 const notice=()=>at('#notice').textContent();
 const verify=async()=>{
  assert.equal(await at('#modelToggle,#modelPanel,#modelActual,#agy_model,#agy_effort,#codex_model,#codex_effort,#commands,#reviewDraft,#tone,#autoTone').count(),0);
  assert.doesNotMatch(await at('#side').innerText(),/审阅当前草稿|切换明暗|模型|思考深度|ModelAlpha|CodexAlpha/);
 };
 await state();await verify();
 await state({...baseline,agy_model:'a',agy_effort:'high',codex_model:'x',codex_effort:'xhigh'});
 await page.setViewportSize({width:320,height:480});await verify();
 assert.deepEqual(await sent(),[]);
 await receipt('queued','');assert.equal(await notice(),'草稿审阅已排队');
 await receipt('started','');assert.equal(await notice(),'正在审阅当前草稿');
 await require('./clickPhrase.cjs')(page);
 for(const reason of ['started','queued','paused','empty_draft','mention_active']){
  const message='回执 '+reason;
  await receipt(reason,message);assert.equal(await notice(),message);
  await receipt('started','旧会话','B');assert.equal(await notice(),message)
 }
 await packet({type:'receipt',session_id:'A',action:'adopt',reason:'completion_removed',source:'completion',ok:false});
 assert.equal(await notice(),'回执 mention_active');
 await packet({type:'receipt',session_id:'A',action:'adopt',opinion_id:'o',source:'opinion',ok:true,receipt_id:'w1',can_undo:true});
 await receipt('started','快捷键发起的审阅');await at('#draftResult button').click();
 assert.deepEqual((await sent()).at(-1),{type:'undo',opinion_id:'o',receipt_id:'w1'});
 const presence=ime_composing=>page.evaluate(ime_composing=>window.SecondLook.setPresence({ime_composing}),ime_composing);
 // A host receipt may also beat the IME notification.
 await receipt('ime_composing','先完成选字');await presence(true);
 assert.equal(await notice(),'');
 await presence(false);await at('#notice').waitFor();
 assert.equal(await notice(),'先完成选字');
 await page.waitForFunction(()=>!document.querySelector('#notice').textContent);
 await presence(true);await receipt('ime_composing','会话 A 的提示');await state(baseline,'B');await presence(false);
 await page.waitForFunction(()=>window.hitBoxes.length>0);assert.equal(await notice(),'');
 await state(baseline,'');await receipt('unbound','请先切到对话','unbound');assert.equal(await notice(),'请先切到对话');
 await state(baseline,'C',{model_config:null,model_catalog:null});
 await verify();
 assert.deepEqual((await sent()).map(m=>m.type),['adopt','undo']);
 assert.deepEqual(await page.evaluate(()=>window.requests),[]);
 console.log('PASS: no model controls or writes, host updates, tray/hotkey receipts, IME recovery and expiry, undo and legacy states');
};
