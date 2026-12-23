// ai-node ui/tests/panel.cjs --glance. No live editor or desktop input.
const assert=require('node:assert/strict');
module.exports=async function glance(page,packet){
 const el=s=>page.locator(s);
 const note={opinion_id:'port',turn_id:'t',revision:'a',origin:'main',audience:'user',track:'observe',
  summary:'回程要去新港。',lead:'末班船提前了。',body:'末班船提前了。\n\n周末改用了新时刻表。',draft_phrasing:'核实新港的检票时间。'};
 const bus={...note,opinion_id:'bus',summary:'靠岸后还有接驳车。',draft_phrasing:'查公交。'};
 const rain={...note,opinion_id:'rain',summary:'大风停航可以改签。',draft_phrasing:'请查改签规则。'};
 const state=(opinions,id='A',focus_label='核对周末的船班和返程时间')=>packet({type:'state',
  session:{bound:true,id,platform:'Codex'},status:{current_turn_id:'t',focus_label},opinions});
 const hit=async(requirePhrase=true)=>{
  await page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(done)))));
  const errors=await page.evaluate(requirePhrase=>{
   const bad=[];
   const phrase=document.querySelector('#tip [data-append]');
   const clip=document.querySelector('#passage').getBoundingClientRect();
   const rows=[...phrase.getClientRects()].filter(r=>r.width&&r.top+r.height/2>clip.top+1&&r.top+r.height/2<clip.bottom-1);
   if(requirePhrase&&!rows.length)bad.push('missing phrase');
   for(const r of rows){
    const px=r.x+r.width/2,py=r.y+r.height/2;
    if(!phrase.contains(document.elementFromPoint(px,py))||
       !window.hitBoxes.some(h=>h.x<=px&&px<h.x+h.w&&h.y<=py&&py<h.y+h.h))bad.push('visible phrase')
   }
   for(const sel of ['#other','[aria-controls=reason]']){
    const b=document.querySelector(sel),r=b.getBoundingClientRect(),x=r.left+r.width/2,y=r.top+r.height/2;
    if(sel==='#other'&&!r.width){
     if(!document.querySelector('#nextSummary button'))bad.push('missing direct alternative');
     continue
    }
    const overview=document.querySelector('#overview');
    if(b===document.querySelector('#headline')&&overview.scrollHeight>overview.clientHeight){
     const v=overview.getBoundingClientRect();
     if(y<v.top||y>=v.bottom)continue
    }
    if(!r.width||r.left<0||r.right>innerWidth||r.top<0||r.bottom>innerHeight||!b.contains(document.elementFromPoint(x,y))||
       !window.hitBoxes.some(h=>h.x<=x&&x<h.x+h.w&&h.y<=y&&y<h.y+h.h))bad.push(sel)
   }
   for(const sel of ['#reading','#actions','#passage','#other','#overview']){
    const e=document.querySelector(sel);if(e.scrollWidth>e.clientWidth+1)bad.push('overflow '+sel)
   }
   return bad
  },requirePhrase);
  assert.deepEqual(errors,[])
 };
 const summaries=()=>el('#nextSummary > *').allTextContents();
 const sent=()=>page.evaluate(()=>window.sent);
 const numbering=async n=>{
  for(const sel of ['#headline','[data-append]']){
   const mark=await el(sel).evaluate(e=>getComputedStyle(e,'::before').content);
   assert.ok(mark.includes(n),mark)
  }
 };
 await state([note,bus]);await hit();
 assert.deepEqual(await summaries(),[bus.summary]);
 assert.ok(await el('#other #nextSummary').isVisible());
 assert.equal(await el('.stackFocus').count(),0);
 await page.emulateMedia({reducedMotion:'no-preference'});
 await state([note]);
 await state([note,bus,rain,{...rain,track:'consult',opinion_id:'private',summary:'讨论内容'}]);
 await hit();assert.deepEqual(await summaries(),[bus.summary,rain.summary]);
 assert.equal(await el('#actions #nextSummary button').count(),2);
 assert.ok(await el('#nextSummary').evaluate(async list=>{
  const row=list.lastElementChild,y=row.getBoundingClientRect().top;
  for(let frame=0;frame<30;frame++){
   const r=row.getBoundingClientRect();
   // The button has rounded corners. Probe each straight edge, one pixel inside.
   const cx=r.left+r.width/2,cy=r.top+r.height/2;
   const edges=[[r.left+1,cy],[r.right-1,cy],[cx,r.top+1],[cx,r.bottom-1]];
   if(Math.abs(r.top-y)>.1||edges.some(([x,y])=>!row.contains(document.elementFromPoint(x,y))))return false;
   await new Promise(requestAnimationFrame)
  }
  return true
 }),'preview buttons must stay still during entry');
 await page.emulateMedia({reducedMotion:'reduce'});
 await el('#nextSummary button').last().click();
 assert.equal(await el('#headline').textContent(),rain.summary);
 await page.mouse.move(0,0);
 await page.setViewportSize({width:320,height:350});
 const revised={...rain,revision:'b',draft_phrasing:'这张船票能否改到明早？'};
 const newCard={...note,opinion_id:'boat',summary:'有加班船。',draft_phrasing:'核对加班船时刻。'};
 await state([newCard,note,bus,revised]);await hit();await numbering('04');
 assert.equal(await el('#headline').textContent(),rain.summary);
 assert.equal(await el('#tip').textContent(),revised.draft_phrasing);
 const pos=await el('#passage').evaluate(p=>[p.scrollTop,p.scrollHeight-p.clientHeight]);
 assert.equal(pos[0],0);assert.ok(pos[1]>0);
 await page.waitForFunction(()=>{
  const p=document.querySelector('#passage');return p.scrollHeight-p.scrollTop-p.clientHeight<=1
 },null,{timeout:21000});
 await hit(false);await numbering('04');
 // Return to this card in a fresh session. Use the naturally visible text before the other summaries pass.
 await state([revised,newCard,note,bus],'fresh');await hit();await numbering('01');
 assert.deepEqual(await sent(),[]);
 await require('./clickPhrase.cjs')(page);
 assert.deepEqual(await sent(),[{type:'adopt',mode:'append',expected_revision:'b',opinion_id:'rain',expected_text:revised.draft_phrasing}]);
 const many={...note,draft_phrasing:'先核对旧码头和新码头的周末检票时间。'.repeat(30)};
 const extra={...bus,summary:'路径名'+('abcdefghij').repeat(20)};
 for(const [width,height] of [[320,480],[320,340],[390,540],[400,680]]){
  await page.setViewportSize({width,height});
  await state([many,extra,rain],'stress','核对船票上的出发港是否与周末临时公告一致。'.repeat(5));
  if(await el('#focusRest').isVisible()){
   const fixed=await el('#headline').evaluate(e=>e.getBoundingClientRect().top);
   await page.waitForFunction(()=>{
    const p=document.querySelector('#passage'),r=document.querySelector('#tip .phrase').getClientRects()[0];
    return p.scrollTop>0&&r.bottom<=p.getBoundingClientRect().bottom-6
   },null,{timeout:13000});
   assert.equal(await el('#headline').evaluate(e=>e.getBoundingClientRect().top),fixed)
  }
  await hit();assert.deepEqual(await summaries(),[extra.summary,rain.summary]);
  assert.equal(await el('#tip').textContent(),many.draft_phrasing)
 }
 await state([note],'single');assert.ok(await el('#other').isHidden());
 assert.deepEqual(await summaries(),[]);assert.equal(await el('[data-append]').getAttribute('data-order'),null);
 console.log('PASS: passive summaries, hands-free overflow, direct selection, reorder, append identity and narrow controls');
};
