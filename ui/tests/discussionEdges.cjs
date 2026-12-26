// Called by --consult. Verify the production entry points with no real drafts.
const assert=require('node:assert/strict');
module.exports=async function discussionEdges(page,packet){
 await page.reload();await page.waitForFunction(()=>window.connected);
 await page.evaluate(()=>{window.focusCalls=[];SecondLookHost.focus=x=>focusCalls.push(x)});
 const local='本机未发送的草稿',home=page.locator('#turnHome'),q=page.locator('#question');
 const state=remote=>packet({type:'state',session:{bound:true,id:'same',platform:'AGY',remote,remote_host:remote?'peer':''},
  status:{},opinions:[{opinion_id:'note',revision:'1',turn_id:'t',origin:'main',priority:'normal',
   summary:'核对资料',body:'确认版本。',draft_phrasing:'先确认版本。'}],discussions:[]});
 await state(false);await home.click();await q.fill(local);
 await state(true);
 assert(await q.isHidden());assert.equal(await q.inputValue(),'');
 await page.evaluate(()=>{focusCalls.length=0});
 await home.click();
 assert.match(await page.locator('#notice').textContent(),/远端镜像只读/);
 assert.deepEqual(await page.evaluate(()=>focusCalls),[]);
 await page.evaluate(()=>window.SecondLook.openConsult());
 assert.deepEqual(await page.evaluate(()=>focusCalls),[false]);
 assert(await q.isHidden());assert.equal(await page.locator('#waitingReply').count(),0);
 assert.equal(await page.locator('#tip [data-append]').count(),1);
 assert.deepEqual(await page.evaluate(()=>sent),[]);
 await state(false);await home.click();assert.equal(await q.inputValue(),local);
 const result=await page.evaluate(()=>{
  const bytes=s=>new TextEncoder().encode(s).byteLength,limit=4*1024*1024;
  const prompt='中🙂"\\\n'.repeat(1000);
  const msg={type:'ask',prompt,angle:'free',thread_id:N.thread};
  const exact=prompt+'x'.repeat(limit-bytes(JSON.stringify(msg)));
  const sizes=[];window.socket.send=s=>sizes.push(bytes(s));
  const above=exact+'a';
  question.value=above;liveAsk();
  const preserved=question.value===above&&!consultBusy()&&!sizes.length&&document.querySelector('#notice').textContent.includes('分段');
  // Exercise both boundaries without rendering 4 MiB of synthetic text.
  sendLive({...msg,prompt:exact.slice(0,-1)});
  sendLive({...msg,prompt:exact});
  question.value='短消息';liveAsk();
  return {preserved,sizes,asked:consultBusy()&&question.value===''}
 });
 assert.ok(result.preserved&&result.asked);
 assert.equal(result.sizes.length,3);assert.deepEqual(result.sizes.slice(0,2),[4194303,4194304]);
 assert.ok(result.sizes[2]<200);
 console.log('PASS: mirror read-only, local draft restored, UTF-8 limit -1/0/+1, shorter retry');
};
