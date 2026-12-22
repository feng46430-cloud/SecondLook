// ai-node ui/tests/panel.cjs --phrase. Use the actual visible text rectangles, no automatic test scrolling.
const assert=require('node:assert/strict');
module.exports=async(page,packet)=>{
 const sample={opinion_id:'ferry',turn_id:'t',revision:'1',track:'observe',origin:'main',audience:'user',
  summary:'明天的船提前开。',lead:'先核对船票。',body:'先核对船票。\n\n临时调整。',
  quotes:['周末的末班船'],draft_phrasing:'核实明天末班船的出发时间，再订票。\n谢谢。'};
 const state=(o=sample,id='A')=>packet({type:'state',session:{platform:'AGY',bound:true,id},
  status:{current_turn_id:'t',focus_label:'核对船班'},opinions:[o]});
 const wait=t=>page.waitForTimeout(t),q=page.locator('#tip [data-append]');
 await page.evaluate(()=>{window.SecondLookHost.highlightQuote=()=>window.requests.push('highlight');
  window.SecondLookHost.focus=()=>window.requests.push('focus')});
 const silent=async()=>assert.deepEqual(await page.evaluate(()=>window.sent),[]);
 await page.mouse.move(0,640);await state();await wait(480);
 assert.equal(await page.locator('#meta [data-append],#tip [title]').count(),0);
 const paint=()=>q.evaluate(el=>{
  const s=getComputedStyle(el);
  return {color:s.color,cursor:s.cursor,size:s.backgroundSize,
   rects:[...el.getClientRects()].filter(r=>r.width>1).map(r=>[r.x+r.width/2,r.y+r.height/2])}
 });
 const a=await paint(),[x,y]=a.rects[0],tail=a.rects.at(-1);
 assert.equal(a.rects.length,2);assert.notEqual(a.cursor,'pointer');
 await page.mouse.move(x,tail[1]);await wait(350);assert.deepEqual(await paint(),a);
 await page.mouse.click(x,tail[1]);await wait(610);await silent();
 await page.mouse.move(x,y);await wait(450);const b=await paint();
 assert.equal(a.cursor,b.cursor);assert.deepEqual(b.rects,a.rects);
 assert.notEqual(a.color,b.color);assert.notEqual(a.size,b.size);
 assert.deepEqual(await page.evaluate(()=>window.requests),[]);
 const noSelection=async()=>assert.equal(await page.evaluate(()=>getSelection().toString()),'');
 await page.mouse.down();await wait(640);await noSelection();await page.mouse.up();await silent();
 await page.mouse.move(x-36,y);await page.mouse.down();await page.mouse.move(x+28,y,{steps:8});await noSelection();
 await page.mouse.up();await noSelection();await silent();
 await page.mouse.move(x,y);await page.mouse.down();await page.mouse.move(0,50);await page.mouse.move(x,y);await page.mouse.up();await silent();
 await page.mouse.down();await state({...sample,revision:'2'});await page.mouse.up();await silent();
 await page.mouse.down();await state(sample,'B');await page.mouse.up();await silent();
 await page.mouse.down();await page.evaluate(()=>window.SecondLook.setPresence({ime_composing:true}));await page.mouse.up();
 await page.evaluate(()=>window.SecondLook.setPresence({ime_composing:false}));await wait(900);await silent();
 console.log('PASS: no text selection, hold, drag, leave, revision, session, IME');
 await page.evaluate(()=>{
  document.addEventListener('click',()=>window.sentAtClick=window.sent.length,{once:true})
 });
 await page.mouse.click(...tail);
 assert.equal(await page.evaluate(()=>window.sentAtClick),1,'same click dispatch');
 await page.mouse.click(...tail,{clickCount:2});await noSelection();
 const expected={type:'adopt',mode:'append',opinion_id:'ferry',expected_text:sample.draft_phrasing,expected_revision:'1'};
 assert.deepEqual(await page.evaluate(()=>window.sent),[expected]);
 assert.equal(await q.count(),0);
 await packet({type:'receipt',source:'opinion',session_id:'B',action:'adopt',opinion_id:'ferry',
  ok:true,can_undo:true,receipt_id:'written'});
 await page.mouse.click(x,y);await wait(600);assert.deepEqual(await page.evaluate(()=>window.sent),[expected]);
 await page.locator('#draftResult button').click();
 await packet({type:'receipt',session_id:'B',action:'undo',opinion_id:'ferry',receipt_id:'written',ok:true});
 await page.emulateMedia({reducedMotion:'no-preference'});
 await page.mouse.dblclick(x,y);await noSelection();
 assert.equal(await page.locator('#tip').getAttribute('aria-busy'),'true');
 assert.ok(await page.locator('.inkTrail').count()>0);
 await packet({type:'receipt',source:'opinion',session_id:'B',action:'adopt',opinion_id:'ferry',ok:false,message:'原稿已改变'});
 assert.equal(await page.locator('.inkTrail').count(),0);
 assert.equal(await page.locator('#draftResult button').count(),0);
 assert.equal(await page.locator('#notice').textContent(),'原稿已改变');
 await q.press('Enter');
 assert.deepEqual(await page.evaluate(()=>window.sent),[expected,{type:'undo',opinion_id:'ferry',receipt_id:'written'},expected,expected]);
 console.log('PASS: short final line appends full text once, confirmed receipt, undo and keyboard retry')
};
