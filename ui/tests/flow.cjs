// The real overlay document with a bounded host and scripted backend packets.
const assert=require('node:assert/strict');
module.exports=async function flow(page,packet){
 const el=q=>page.locator(q), input=el('#question'), wait=t=>page.waitForTimeout(t);
 const sent=()=>page.evaluate(()=>window.sent);
 const state=(messages=[],opinions=[],id='A',thinking=false)=>packet({type:'state',
  session:{bound:true,platform:'AGY',id},opinions,discussions:[{thread_id:'t',messages}],
  status:{focus_label:'在核对旧存档的升级路径',thinking}});
 const q={role:'user',content:'那今晚能不能发？'};
 const answer={role:'assistant',content:'先拿旧档做一次保存和重读。',opinion_id:'first'};
 const phrase={track:'consult',origin:'consult',opinion_id:'first',revision:'a',draft_phrasing:'先拿旧档副本试一次。'};
 const next={...phrase,opinion_id:'second',revision:'b',draft_phrasing:'核对背包和任务进度。'};
 const receipt=(action,extra={})=>packet({type:'receipt',session_id:'A',opinion_id:'first',receipt_id:'R',
  source:'opinion',action,ok:true,can_undo:action==='adopt',...extra});
 await page.evaluate(()=>{
  window.activations=[];window.SecondLookHost.focus=v=>activations.push(v);
  window.SecondLookHost.resetPosition=()=>activations.push('reset')
 });
 await state();
 const silk=el('#artboard');
 await silk.dblclick();await wait(380);assert.ok(await input.isHidden());
 await silk.click();await input.waitFor();
 assert.equal(await page.evaluate(()=>document.activeElement.id),'question');
 await input.fill(q.content);await input.press('Enter');
 assert.deepEqual(await sent(),[{type:'ask',prompt:q.content,angle:'free',thread_id:'t'}]);
 await state([q,answer],[phrase]);
 assert.equal(await el('#askBox button,#dialog button,#askBox select').count(),0);
 assert.equal(await el('#tip .phrase').evaluate(e=>getComputedStyle(e,'::before').content),'none');
 await el('#tip [data-append]').click();
 assert.deepEqual((await sent()).at(-1),{type:'adopt',mode:'append',opinion_id:'first',expected_revision:'a',expected_text:phrase.draft_phrasing});
 await input.fill('还有什么？');await input.press('Enter');
 const history=[q,answer,{...q,content:'还有什么？'},{...answer,opinion_id:'second',content:'背包和任务状态最容易漏。'}];
 await state(history,[phrase,next]);await receipt('adopt');
 assert.equal(await el('.priorPhrase [data-undo]').textContent(),phrase.draft_phrasing);
 assert.equal(await el('#tip [data-append]').textContent(),next.draft_phrasing);
 assert.equal(await el('#draftResult').textContent(),'');
 await el('.priorPhrase [data-undo]').click();
 assert.deepEqual((await sent()).at(-1),{type:'undo',receipt_id:'R',opinion_id:'first'});
 await receipt('undo',{ok:false,can_undo:false,message:'草稿已修改'});
 assert.equal(await el('[data-undo]').count(),0);
 assert.equal(await el('#notice').textContent(),'草稿已修改');
 await input.fill('还没写完');
 await page.mouse.move(0,640);await page.evaluate(()=>window.dispatchEvent(new Event('blur')));
 await wait(820);assert.ok(await input.isHidden());
 await state(history,[phrase,next]);assert.ok(await input.isHidden());
 await silk.hover();await wait(600);assert.ok(await input.isVisible());
 assert.deepEqual(await page.evaluate(()=>activations),['reset',true]);
 assert.equal(await input.inputValue(),'还没写完');
 await page.mouse.move(0,640);await wait(850);assert.ok(await input.isHidden());
 assert.equal((await sent()).length,4);
 console.log('PASS: empty start, silk click vs reset, delayed receipt on first phrase, guarded undo, passive recall without focus');
 const card={origin:'main',opinion_id:'card',revision:'one',turn_id:'turn',summary:'先别覆盖旧档。',lead:'先备份。',body:'先备份。'};
 await state([],[card],'B');
 await el('#turnHome').click();
 assert.equal(await el('#threadTitle').textContent(),card.summary);
 assert.equal(await el('#threadOrigin').textContent(),card.lead);
 await input.press('Escape');await page.mouse.move(0,640);
 await page.waitForFunction(()=>document.body.classList.contains('resting'),null,{timeout:12000});
 await wait(550);await silk.click();await input.waitFor();
 assert.equal(await el('#threadOrigin').textContent(),'');assert.equal(await el('#threadTitle').textContent(),'');
 await input.press('Escape');
 console.log('PASS: continue a reminder in place, then start fresh from silk after natural retirement');

 // Simulate two work-area bottom positions. Only the native integration test can verify actual HWND resizing.
 const base=680;
 let cap=1220;
 const requests=[];
 await page.exposeFunction('resizeFromHost',async h=>{
  requests.push(h);
  await page.setViewportSize({width:400,height:Math.min(cap,Math.max(base,h))})
 });
 await page.evaluate(()=>window.SecondLookHost.requestReadingHeight=h=>window.resizeFromHost(h));
 const y=()=>silk.evaluate(e=>e.getBoundingClientRect().bottom);
 const anchor=await y();
 await state([],[{...card,draft_phrasing:'确认存档。\n'.repeat(24)}],'G');
 await page.waitForFunction(()=>innerHeight>760);
 await wait(360);
 assert.ok(Math.abs(await y()-anchor)<1);
 assert.ok(await el('#passage').evaluate(e=>e.clientHeight>=e.scrollHeight-1));
 await state([],[],'H');await page.waitForFunction(()=>innerHeight===680);
 assert.equal(requests.at(-1),0);
 assert.ok(requests.length<6,JSON.stringify(requests));
 console.log('PASS: room below, full reminder without clipping or scroll, original height restored',requests);
 await page.emulateMedia({reducedMotion:'no-preference'});
 for(const limit of [833,680]){
  cap=limit;
  const id='limited'+cap;
  await state([q],[card],id,true);await page.evaluate(()=>window.SecondLook.openConsult());
  const count=limit===680?13:17;
  const fixed=await page.evaluate(()=>['#artboard','#flow','#threadTitle'].map(q=>document.querySelector(q).getBoundingClientRect().top));
  const lines=Array.from({length:count},(_,i)=>'第'+(i+1)+'行，核对一次保存和重读。');
  const send=delta=>packet({type:'stream',thread_id:'t',opinion_id:'o',track:'consult',delta,done:!delta});
  await send(lines.slice(0,4).join('\n\n'));
  await wait(160);assert.equal(await page.evaluate(()=>innerHeight),680);
  await send('\n\n'+lines.slice(4).join('\n\n'));await send('');
  await state([q,{role:'assistant',content:lines.join('\n\n')}],[card],id);
  await wait(450);
  assert.equal(await page.evaluate(()=>innerHeight),cap);
  assert.ok(Math.abs(await y()-anchor)<1);
  const track=await page.evaluate(async fixed=>{
   const p=document.querySelector('#passage'),rows=p.querySelectorAll('.answer p');
   const seen=new Set(),deadline=performance.now()+20000;
   let prev=p.scrollTop,step=0,shift=0;const start=prev;
   do{
    const frame=p.getBoundingClientRect();
    ['#artboard','#flow','#threadTitle'].forEach((q,i)=>{
     const r=document.querySelector(q).getBoundingClientRect();
     if(!r.height||r.bottom>frame.top+.5)throw Error('missing or clipped '+q);
     shift=Math.max(shift,Math.abs(fixed[i]-r.top))
    });
    if(document.querySelector('#askBox').getBoundingClientRect().bottom>innerHeight+1)throw Error('composer clipped');
    rows.forEach((row,i)=>{const r=row.getBoundingClientRect();if(r.top>=frame.top+3&&r.bottom<=frame.bottom-4)seen.add(i)});
    step=Math.max(step,Math.abs(p.scrollTop-prev));prev=p.scrollTop;
    if(p.scrollHeight-p.clientHeight-prev<=1)break;
    await new Promise(r=>setTimeout(r,55))
   }while(performance.now()<deadline);
   return {start,seen:seen.size,step,shift,end:p.scrollHeight-p.clientHeight-p.scrollTop}
  },fixed);
  assert.ok(track.shift<1&&track.start===0&&track.seen===count&&track.step>0&&track.step<10&&track.end<=1,JSON.stringify(track));
  console.log('PASS: streamed burst, no wheel, every row readable, height',cap,track);
  await input.press('Escape');await page.waitForFunction(()=>innerHeight===680)
 }
};
