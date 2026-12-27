// Run with ai-node ui/tests/panel.cjs --handover. All clocks here are real.
const assert=require('node:assert/strict');
module.exports=async function handover(page,packet){
 const a={opinion_id:'port',turn_id:'t',origin:'main',audience:'user',track:'observe',revision:'a',
  summary:'确认出发码头。',lead:'新港有临时班次。',body:'新港有临时班次。\n\n周末改了时刻表。',draft_phrasing:'查一下检票时间。'};
 const b={...a,opinion_id:'bus',summary:'靠岸后有接驳车。',draft_phrasing:'查一下公交时间。',updated_at:20};
 const state=(opinions,id='A')=>packet({type:'state',session:{bound:true,id,platform:'Codex'},opinions,
  status:{current_turn_id:'t',focus_label:'核对周末的船班',model_catalog:{AGY:[],Codex:[]},model_config:{}}});
 const wait=t=>page.waitForTimeout(t),el=s=>page.locator(s);
 const line=async note=>assert.equal(await el('#headline').textContent(),note.summary);
 const present=p=>page.evaluate(p=>window.SecondLook.setPresence(p),p);
 const visible=v=>page.evaluate(v=>window.SecondLook.setVisible(v),v);
 const silent=async()=>assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 const toolHit=()=>page.evaluate(()=>{
  const r={left:48,top:document.querySelector('#artboard').getBoundingClientRect().bottom-27,width:27,height:26};
  return window.hitBoxes.some(h=>r.left+r.width/2>=h.x&&r.left+r.width/2<h.x+h.w&&r.top+r.height/2>=h.y&&r.top+r.height/2<h.y+h.h)
 });
 const waitLine=(o,timeout=9000)=>page.waitForFunction(s=>document.querySelector('#headline').textContent===s,o.summary,{timeout});
 await page.emulateMedia({reducedMotion:'no-preference'});
 await state([a]);await present({pointer_near:false});await wait(450);
 assert.equal(await toolHit(),false);
 const top=()=>el('#headline').evaluate(e=>e.getBoundingClientRect().top);
 const y=await top();
 await present({pointer_near:true});await wait(260);assert.equal(await toolHit(),false);assert.equal(await top(),y);
 await el('#turnHome').focus();assert.equal(await top(),y);assert.equal(await toolHit(),false);
 await el('#turnHome').evaluate(e=>e.blur());await page.mouse.move(0,640);
 await present({pointer_near:false});await state([b,a]);await line(a);
 await wait(1700);await state([b,a]);await visible(false);await wait(5200);
 await visible(true);await state([b,a]);await line(a);await wait(1400);await line(a);
 await page.waitForFunction(()=>document.querySelector('#reading').classList.contains('yielding'),null,{timeout:5300});
 await wait(135);
 assert.ok(await el('#reading').evaluate(r=>getComputedStyle(r).opacity==='1'&&getComputedStyle(r.querySelector('#flow')).opacity==='1'));
 await waitLine(b);await state([b,a]);await wait(5000);await line(b);
 await waitLine({summary:''},3500);await state([b,a]);await line({summary:''});await silent();
 console.log('PASS: distant tools release their hit regions, keyboard and proximity restore, one pass without looping, no blank focus');
 // Long AI titles keep their first lines pinned and roll only excess text, then get a full dwell. Interrupt the first mid-scroll.
 await page.setViewportSize({width:320,height:340});
 const first={...a,audience:'user',lead:'',body:'',draft_phrasing:'',summary:'第一条，'+('核对出发码头和当天的检票时刻。').repeat(8)+'末行。'};
 const second={...first,opinion_id:'next',summary:'第二条，'+('确认接驳车和周末最后一班船。').repeat(11)+'末行。'};
 await state([first],'long');await state([first,second],'long');
 const scroll=()=>el('#passage').evaluate(e=>e.scrollTop);
 const end=()=>page.waitForFunction(()=>{
  const r=document.querySelector('#passage');return r.scrollTop>0&&r.scrollHeight-r.scrollTop-r.clientHeight<=1
 },null,{timeout:45000});
 await page.waitForFunction(()=>document.querySelector('#artboard').getBoundingClientRect().height===80&&document.querySelector('#titleRest').textContent.endsWith('末行。'));
 const pinned=await top();
 await page.waitForFunction(()=>document.querySelector('#passage').scrollTop>6,null,{timeout:7600});
 await present({ime_composing:true});const freeze=await scroll();
 await wait(1150);await state([first,second],'long');assert.equal(await scroll(),freeze);
 assert.deepEqual(await page.evaluate(()=>window.hitBoxes),[]);
 await present({ime_composing:false});await wait(900);assert.equal(await scroll(),freeze);await line(first);
 const verifyTail=async item=>{
  await end();await line(item);
  assert.equal(await top(),pinned);
  assert.equal(await el('#overview').evaluate(e=>e.scrollTop),0);
  const clear=()=>el('#passage').evaluate(vp=>{
   const target=vp.querySelector('#nextSummary button:last-child')||vp.querySelector('#titleRest');
   const range=document.createRange();range.selectNodeContents(target);
   const row=Array.from(range.getClientRects()).at(-1),viewport=vp.getBoundingClientRect();
   return row.top>=viewport.top&&row.bottom<=viewport.bottom&&row.bottom<innerHeight
  });
  assert.ok(await clear());await wait(4250);await line(item);assert.ok(await clear())
 };
 await verifyTail(first);await waitLine(second,16000);
 await verifyTail(second);
 await waitLine({summary:''},20000);assert.equal(await el('#flow').textContent(),'核对周末的船班');
 await silent();
 console.log('PASS: two long titles, composition midway, full tail dwell, restore to quiet with no actions');
 await page.setViewportSize({width:400,height:680});
 await state([a,{...b,updated_at:0}],'press');
 await present({pointer_near:true});
 await el('[data-append]').hover();await page.mouse.down();
 await state([{...b,priority:'risk'},a],'press');await page.mouse.up();
 await line(b);await silent();
 await wait(7050);await line(b);
 console.log('PASS: risk priority and no cross-card adoption on pointer release');
};
