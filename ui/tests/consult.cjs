// ai-node ui/tests/panel.cjs --consult. No live sockets, desktop input or clipboard.
const assert=require('node:assert/strict');
module.exports=async function checkConsult(page,packet){
 const el=q=>page.locator(q), open=()=>page.evaluate(()=>window.SecondLook.openConsult());
 const state=(messages=[],thinking=false,id='A',opinions=[])=>packet({type:'state',session:{bound:true,platform:'AGY',id},
  discussions:[{thread_id:'demo',messages}],status:{thinking},opinions});
 const chunk=(delta,done=false)=>packet({type:'stream',track:'consult',thread_id:'demo',opinion_id:'reply',delta,done});
 const sent=()=>page.evaluate(()=>window.sent);
 const top=()=>el('#passage').evaluate(e=>e.scrollTop);
 const input=el('#question');
 async function fit(){
  // Wait for layout and its ResizeObserver, even on a cold graphics startup.
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  const result=await page.evaluate(()=>{
   const get=q=>document.querySelector(q),rect=q=>get(q).getBoundingClientRect();
   const p=rect('#passage'),r=rect('#reading'),a=rect('#askBox'),u=rect('#draftResult');
   const visible=['#turnHome','#question','#draftResult button'].filter(get);
   return {layout:r.bottom<=a.top+1&&a.bottom<=innerHeight+1&&p.height>30&&rect('#turnHome').bottom<=p.top+1&&
     p.bottom<=r.bottom+1&&(!u.height||u.top>=r.bottom-1&&u.bottom<=a.top+1)&&get('#passage').scrollWidth<=p.width+1,
    misses:visible.filter(q=>{
     const {x,y,width:w,height:h}=rect(q),cx=x+w/2,cy=y+h/2;
     return !window.hitBoxes.some(b=>cx>=b.x&&cx<=b.x+b.w&&cy>=b.y&&cy<=b.y+b.h)||
      !get(q).contains(document.elementFromPoint(cx,cy))
    })}
  });
  assert.deepEqual(result,{layout:true,misses:[]});
 }
 await state();await el('#turnHome').click();
 assert.ok(await page.evaluate(()=>{
  const box=document.querySelector('#askBox').getBoundingClientRect();
  return window.hitBoxes.some(r=>r.y===Math.floor(box.top)&&r.y+r.h>=box.bottom)
 }));
 assert.equal(await el('#welcome,#angle,#answerSend,#exit,#latestReply').count(),0);
 assert.equal(await input.getAttribute('placeholder'),' ');
 await input.fill('换车还是直达？');await input.press('Shift+Enter');
 await input.press('End');await input.press('a');
 await input.evaluate(e=>e.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true,bubbles:true})));
 assert.equal((await sent()).length,0);
 const prompt=await input.inputValue();assert.ok(prompt.includes('\n'));
 await input.press('Enter');
 assert.deepEqual(await sent(),[{type:'ask',prompt,angle:'free',thread_id:'demo'}]);
 assert.ok(await el('#waitingReply').isVisible());
 const user={role:'user',content:prompt};
 await state([user],true);await input.fill('下一问');await input.press('Enter');
 assert.equal((await sent()).length,1);await input.fill('');
 await chunk('先看**时');await chunk('间**，再看价格。\n\n### 怎么选\n- 只看 \x60ETA\x60\n- 换乘\n> 先查末班车\n\n');
 assert.equal(await el('#messages .bubble').count(),1);
 assert.equal(await el('#consultStream strong').textContent(),'时间');
 assert.equal(await el('#consultStream li').count(),2);
 assert.equal(await el('#consultStream code').textContent(),'ETA');
 assert.equal(await el('#consultStream blockquote').textContent(),'先查末班车');
 const long=Array.from({length:14},(_,i)=>'第'+(i+1)+'段，换乘站之间要留出步行时间。').join('\n\n');
 await chunk(long);
 await el('#passage').evaluate(e=>{e.dispatchEvent(new WheelEvent('wheel',{deltaY:-100,bubbles:true}));e.scrollTop=84});
 const before=await top();
 assert.ok(before>0);
 await chunk('最后一段');await chunk('',true);
 const raw='## 先看**时间**\n\n'+long+'\n\n<img src="bad"> **保留重点**\n\x60\x60\x60text\n**照抄**\n\x60\x60\x60';
 const reply={role:'assistant',content:raw,opinion_id:'reply'};
 const phrasing={track:'consult',origin:'consult',opinion_id:'reply',revision:'r3',draft_phrasing:'帮我查末班车。'};
 await state([user,reply],false,'A',[phrasing]);
 assert.equal(await top(),before);
 assert.equal(await el('#messages .answer').count(),1);
 assert.equal(await el('#messages img,#consultStream').count(),0);
 assert.equal(await el('#messages pre').textContent(),'**照抄**');
 assert.equal(await el('#tip').textContent(),phrasing.draft_phrasing);
 await packet({type:'receipt',session_id:'A',source:'completion',action:'adopt',ok:true,can_undo:true,receipt_id:'r1'});
 await fit();
 await page.setViewportSize({width:320,height:334});
 await input.fill('自己的草稿\n仍然保留\n还有一行');await fit();
 await page.evaluate(()=>window.SecondLook.setBackdrop({bg_luma:.06}));await fit();
 await el('#passage').press('End');await page.waitForTimeout(320);
 assert.ok(await el('#tip [data-append]').evaluate(el=>{const r=el.getBoundingClientRect();return document.elementFromPoint(r.x+30,r.y+r.height/2)===el}));
 assert.ok(await el('#passage').evaluate(e=>e.scrollHeight-e.clientHeight-e.scrollTop<2));
 await el('#turnHome').click();await open();
 assert.equal(await input.inputValue(),'自己的草稿\n仍然保留\n还有一行');
 await state([],false,'B');await open();
 assert.equal(await el('#messages').textContent(),'');assert.equal(await input.inputValue(),'');
 await state([user,reply],false,'A');await open();
 assert.equal(await input.inputValue(),'自己的草稿\n仍然保留\n还有一行');
 await input.press('Escape');assert.ok(!await input.isVisible());
 // The command and its closing fence can arrive in separate frames. All samples are display text only.
 await page.setViewportSize({width:400,height:680});
 await state([user],true,'commands');await open();
 const fence='\x60'.repeat(3),command='git status --short -- "**/a b"';
 const tail='\r\n\r\n接着**核对**。\r\n- 不要跳过此项';
 const checkCommand=async()=>{
  const box=el('#messages .answer');
  assert.equal(await box.locator('pre').count(),1);
  assert.equal(await box.locator('pre').textContent(),command);
  assert.ok(await box.locator('pre').isVisible());
  assert.equal(await box.locator('p strong').textContent(),'核对');
  assert.equal(await box.locator('li').textContent(),'不要跳过此项');
  assert.equal((await box.textContent()).split(command).length,2);
 };
 await chunk(fence.slice(0,2));await chunk(fence.slice(2)+command);
 await chunk(fence.slice(0,2));
 assert.equal(await el('#consultStream pre').textContent(),command);
 await chunk(fence.slice(2)+tail);await checkCommand();await chunk('',true);
 const showAnswer=content=>state([user,{role:'assistant',content}],false,'commands');
 await showAnswer('你本来是为了**省时间测游戏**，现在却被主 AI 推到了一个新位置。');
 assert.equal(await el('#messages .answer strong').textContent(),'省时间测游戏');
 assert.doesNotMatch(await el('#messages .answer').textContent(),/\*\*/);
 await showAnswer(fence+command+fence+tail);await checkCommand();
 await showAnswer(fence+'whoami'+fence+'，再看 '+fence+'pwd'+fence+'。\n\n**完成**');
 assert.deepEqual(await el('#messages code').allTextContents(),['whoami','pwd']);
 assert.equal(await el('#messages .answer').textContent(),'whoami，再看 pwd。完成');
 await showAnswer(fence+'sh\nprintf "ok"\n'+fence+'\n'+fence+command+fence+'\n### 后续正文');
 assert.deepEqual(await el('#messages pre').allTextContents(),['printf "ok"',command]);
 assert.equal(await el('#messages h3').textContent(),'后续正文');
 assert.equal((await sent()).length,1);
 await el('#turnHome').click();
 console.log('PASS: split fences, standalone and inline commands, multiline code, following prose');
 // The same scroll container alternates between card evidence and discussion history.
 const card={opinion_id:'main',revision:'1',turn_id:'t',origin:'main',summary:'核对末班车。',
   lead:'周末有调整。',body:'周末有调整。\n\n'+('逐项核对沿途的停靠站和时间。\n').repeat(40),
   draft_phrasing:'请先确认末班车。'.repeat(80)};
 const withCard=item=>state([user,reply],false,'return',[item]);
 const seek=async y=>el('#passage').evaluate((p,y)=>{
   p.dispatchEvent(new WheelEvent('wheel',{bubbles:true,deltaY:y}));p.scrollTop=y;return p.scrollTop
 },y);
 await withCard(card);await el('[aria-controls=reason]').click();
 assert.equal(await seek(187),187);
 await el('#turnHome').click();await withCard(card);
 await input.fill('我还要核对返程。');await el('#turnHome').click();
 assert.ok(await el('#reason').isVisible());assert.equal(await top(),187);
 await page.waitForTimeout(3400);
 assert.equal(await top(),187,'manual reading must remain paused after returning');
 await open();assert.equal(await input.inputValue(),'我还要核对返程。');
 await withCard({...card,revision:'2',summary:'末班车已经提前。'});
 await input.press('Escape');
 assert.equal(await el('#headline').textContent(),'末班车已经提前。');
 assert.ok(await el('#reason').isHidden());assert.equal(await top(),0);
 assert.equal(await seek(124),124);await open();await input.press('Escape');
 assert.ok(await el('#reason').isHidden());assert.equal(await top(),124);
 assert.equal((await sent()).length,1);
 console.log('PASS: resume manual reading of evidence or wording, keep discussion draft, reset on revision');
 // Open directly on a new long turn. No wheel input. Check the first and final lines, and all intermediate positions.
 await page.setViewportSize({width:389,height:520});await page.emulateMedia({reducedMotion:'no-preference'});
 const answer={role:'assistant',content:Array.from({length:10},(_,i)=>'第'+(i+1)+'行，逐行核对内容。').join('\n\n')};
 await state([{role:'user',content:'旧问题'},{role:'assistant',content:long},user,answer],false,'C');
 await open();
 const first=await top();assert.ok(first>0);
 const progress=await page.evaluate(async()=>{
  const p=document.querySelector('#passage'),q=[...p.querySelectorAll('.bubble')].at(-1);
  const each=[...p.querySelectorAll('.answer')].at(-1).children,seen=new Set();
  const shown=e=>{const r=e.getBoundingClientRect(),b=p.getBoundingClientRect();return r.top>=b.top+3&&r.bottom<=b.bottom-5};
  const start=shown(q),until=performance.now()+20000;let last=p.scrollTop,step=0;
  do{
   for(const line of each)if(shown(line))seen.add(line);
   step=Math.max(step,Math.abs(p.scrollTop-last));last=p.scrollTop;
   if(p.scrollHeight-p.clientHeight-last<=1)break;
   await new Promise(r=>setTimeout(r,65))
  }while(performance.now()<until);
  return {start,seen:seen.size,step,end:p.scrollHeight-p.clientHeight-p.scrollTop}
 });
 assert.ok(progress.start&&progress.seen===10&&progress.step<10&&progress.end<=1,JSON.stringify(progress));
 await fit();
 console.log('PASS: independent discussion, stream formatting, IME, history, hit regions, draft isolation, automatic reading',progress);
 await require('./discussionEdges.cjs')(page,packet);
 await require('./clearDiscussions.cjs')(page,packet);
};
