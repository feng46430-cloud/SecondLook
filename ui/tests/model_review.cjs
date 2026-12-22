// node ui/tests/panel.cjs --model-review. Uses the same isolated host as --draft.
const assert=require('node:assert/strict');
module.exports=async function tools(page,packet){
 const model_catalog={AGY:[{id:'a',name:'Neon',efforts:['medium','high']},{id:'b',name:'Basic',efforts:[]}],
  Codex:[{id:'x',name:'Astra',efforts:['low','high','xhigh']},{id:'y',name:'Lite',efforts:['low']}]};
 const baseline={agy_model:'follow',agy_effort:'follow',codex_model:'follow',codex_effort:'follow'};
 const opinion={opinion_id:'o',turn_id:'t',revision:'1',origin:'main',track:'observe',
  summary:'请核对存档。',lead:'还缺旧版本。',body:'还缺旧版本。\n\n只测了新存档。',draft_phrasing:'请核对旧版本存档。'};
 const state=(config=baseline,id='A',more={})=>packet({type:'state',session:{platform:'AGY',id,bound:!!id},
  status:{target_theme:'light',model_config:{...config,effective_model:'Neon',effective_effort:'medium'},model_catalog,...more},opinions:[opinion]});
 const receipt=(reason,message,session_id='A')=>packet({type:'receipt',action:'review_draft',reason,message,session_id,
  ok:['started','queued'].includes(reason),can_undo:false,receipt_id:'',opinion_id:''});
 const at=s=>page.locator(s),sent=()=>page.evaluate(()=>window.sent);
 const click=s=>at(s).click(),options=s=>at(s+' option').evaluateAll(els=>els.map(el=>el.value));
 const notice=()=>at('#notice').textContent();
 const geometry=async()=>{
  // Hit regions are committed at the next render pass, including after a resize.
  await page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(done)))));
  const bad=await page.evaluate(()=>{
   const problems=[];
   const dialog=document.querySelector('#modelPanel');
   if(!dialog.hidden){
    const r=document.querySelector('#reading').getBoundingClientRect();
    if(window.hitBoxes.some(b=>b.x===Math.floor(r.left)&&b.y===Math.floor(r.top)))problems.push('hidden reading surface still active');
   }
   for(const sel of ['#reviewDraft','#modelToggle','#modelPanel','#modelDone','#agy_model','#codex_effort']){
    const el=document.querySelector(sel),r=el.getBoundingClientRect();if(!r.width)continue;
    const x=r.left+r.width/2,y=r.top+r.height/2;
    if(!window.hitBoxes.some(b=>x>=b.x&&y>=b.y&&x<b.x+b.w&&y<b.y+b.h))problems.push('not reported '+sel);
    if(!el.contains(document.elementFromPoint(x,y)))problems.push('covered '+sel);
    if(r.right>innerWidth||r.bottom>innerHeight)problems.push('clipped '+sel)
   }
   if([30,innerWidth-30].some(x=>window.hitBoxes.some(b=>x>=b.x&&x<b.x+b.w&&b.y<=40&&b.y+b.h>40)))problems.push('blocked corners');
   return problems
  });
  assert.deepEqual(bad,[])
 };
 await state();await geometry();await click('#modelToggle');await geometry();
 for(const key of Object.keys(baseline)){
  assert.equal(await at('#'+key).inputValue(),'follow');
  assert.equal(await at('#'+key+' option').first().textContent(),key.endsWith('model')?'跟随主模型':'跟随主会话')
 }
 assert.match(await at('#modelActual').innerText(),/Neon/);assert.deepEqual(await sent(),[]);
 const change=async(key,value,expected)=>{
  await at('#'+key).selectOption(value);assert.deepEqual((await sent()).at(-1),{type:'control',...expected})
 };
 const one={...baseline,agy_model:'a'},two={...one,agy_effort:'high'},three={...two,codex_model:'x'},four={...three,codex_effort:'xhigh'};
 await change('agy_model','a',one);
 assert.deepEqual(await options('#agy_effort'),['follow','medium','high']);
 await change('agy_effort','high',two);
 await state(one);assert.equal(await at('#agy_effort').inputValue(),'high');
 await state(two);await change('codex_model','x',three);await state(three);
 await change('codex_effort','xhigh',four);await state(four);
 const five={...four,agy_model:'b',agy_effort:'follow'};
 await change('agy_model','b',five);await state(five);
 assert.ok(await at('#agy_effort').isDisabled());
 await change('codex_model','y',{...five,codex_model:'y',codex_effort:'follow'});
 await state({...five,codex_model:'y',codex_effort:'follow'});
 await state(baseline,'A',{target_theme:'dark'}); // tray echo
 assert.equal(await at('#agy_model').inputValue(),'follow');
 assert.equal((await sent()).length,6);
 await page.setViewportSize({width:320,height:480});await geometry();
 await page.keyboard.press('Escape');assert.ok(await at('#modelPanel').isHidden());
 await click('[data-append]');await click('#reviewDraft');
 assert.deepEqual((await sent()).at(-1),{type:'review_draft'});
 for(const reason of ['started','queued','paused','empty_draft','mention_active']){
  const message='回执 '+reason;
  await receipt(reason,message);assert.equal(await notice(),message);
  await receipt('started','旧会话','B');assert.equal(await notice(),message)
 }
 await packet({type:'receipt',session_id:'A',action:'adopt',reason:'completion_removed',source:'completion',ok:false});
 assert.equal(await notice(),'回执 mention_active');
 await packet({type:'receipt',session_id:'A',action:'adopt',opinion_id:'o',source:'opinion',ok:true,receipt_id:'w1',can_undo:true});
 await receipt('started','快捷键发起的审阅');await click('#draftResult button');
 assert.deepEqual((await sent()).at(-1),{type:'undo',opinion_id:'o',receipt_id:'w1'});
 await click('#modelToggle');await state(baseline,'B');
 assert.ok(await at('#modelPanel').isHidden());assert.equal(await notice(),'');
 await state(baseline,'');await receipt('unbound','请先切到对话','unbound');assert.equal(await notice(),'请先切到对话');
 await state(baseline,'C',{model_config:null,model_catalog:null});
 assert.ok(await at('#modelToggle').isHidden());
 assert.deepEqual(await page.evaluate(()=>window.requests),[]);
 console.log('PASS: settings, effort limits, rapid changes, tray echo, hit regions, review receipts, undo isolation and old hosts');
};
