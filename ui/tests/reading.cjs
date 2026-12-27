// ai-node ui/tests/panel.cjs --reading. Only toggle evidence, never drive scrolling.
const assert = require('node:assert/strict');
const sample={track:'observe',origin:'main',opinion_id:'route-test',turn_id:'trip',revision:'a',priority:'risk',
 summary:'两座码头的末班船相差四十分钟，先确认出发地点和最后一班接驳车的时间，再订今晚从岛上回旅馆的返程票。',
 lead:'先核对船票上的码头。\n算上绕行时间。\n再看末班车能不能接上。',
 body:'先核对船票上的码头。\n算上绕行时间。\n再看末班车能不能接上。\n旧港的末班船在傍晚六点开，新港则提前了四十分钟。两地的站牌都写着「渡口」，地图上看起来只隔着一条小河。\n步行需要先绕到北桥，带着行李大约要走半小时。就算刚好赶到，临近开船也可能已经停止检票。\n还要确认返程票上的到达时间。码头外面那班公交周末会提早收车，错过了就得沿海边走很远。\n周末的接驳车从新港西侧发车，旧港则要到街对面等车。雨天临时调整站点时，售票处会在门口贴出通知。\n同行的人如果带着大件行李，还得在入口先办托运。行李柜台会比登船口更早关闭，最后一班船尤其要留意。',
 draft_phrasing:'我想把最后一段路也算进来。请先对照今天的船票和码头公告，确认具体从哪个入口上船，最晚几点可以检票。再从旅馆出发，按带行李的步行速度估算要留多少时间。\n如果需要换乘，请把下车的站名和步行方向写清楚。我更想留出十分钟坐在岸边休息，不想拖着箱子一路小跑。\n最后帮我核对两件事。天黑之后，码头还有没有公交车能到旅馆？如果遇上大风停航，能不能在出发前免费改签？\n也请写明两个码头分别在哪边候车，万一下雨，我想知道最近的避雨地点。等这两件事都有了答案，我们再决定买哪张票。'};
const label='我在核对两座码头的末班船和返程公交是否衔接。';

module.exports=async function checkReading(page,packet){
  const next={...sample,opinion_id:'next',priority:'normal',summary:'返程公交还有一班。',lead:'',body:'从新港出来往右走，过街后就是车站。',draft_phrasing:''};
  const state=(item,focus=label)=>packet({type:'state',session:{platform:'Codex',id:'reading',bound:true},
    status:{focus_label:focus,thinking:true},opinions:[item,next]});
  await page.setViewportSize({width:400,height:680});
  await page.emulateMedia({reducedMotion:'no-preference'});
  const box=page.locator('#passage');
  const toggleEvidence=async()=>page.locator('[aria-controls=reason]').evaluate(el=>el.click());
  const brief={...sample,draft_phrasing:'请确认周末班次。'};
  const checkPhrasing=async text=>{
    assert.equal(await page.locator('[aria-controls=tip]').count(),0);
    assert.ok(await page.locator('#tip').isVisible());
    assert.equal(await page.locator('#tip').innerText(),text);
  };
  const still=async()=>{
    assert.equal(await page.locator('#reason').isVisible(),false);
    await checkPhrasing(brief.draft_phrasing);
    for(const sel of ['#overview','#passage','#reading']){
      assert.ok(await page.locator(sel).evaluate(e=>e.scrollHeight<=e.clientHeight+1&&e.scrollTop===0),sel);
    }
  };
  await state({...brief,revision:'old',body:sample.body+'\n'+('log 2026-12-21 src/app.js abcdef123456 '.repeat(50))});
  await page.waitForTimeout(3500);
  await still();
  assert.equal(await page.locator('#lead').innerText(),sample.lead);
  await toggleEvidence();
  await checkPhrasing(brief.draft_phrasing);
  assert.ok((await page.locator('#reason').textContent()).endsWith('abcdef123456'));
  await toggleEvidence();
  await still();
  const extra='请核对末班船。\n'+('一整段没有标点的旧记录'.repeat(20));
  await state({...brief,revision:'legacy',lead:extra,body:extra+'\n末行证据'});
  await still();
  assert.equal(await page.locator('#lead').innerText(),'请核对末班船。');
  await toggleEvidence();
  assert.equal(await page.locator('#reason').textContent(),extra.split('\n')[1]+'\n末行证据');
  await state({...brief,revision:'brief',body:sample.lead});
  await still();
  assert.equal(await page.locator('[aria-controls=reason]').count(),0);
  for(const id of ['reason','tip']){
    const item=id==='tip'?sample:{...brief,revision:'detail'};
    await state(item);
    if(id==='reason')await toggleEvidence();
    else assert.equal(await page.locator('#reason').isVisible(),false);
    await checkPhrasing(item.draft_phrasing);
    await page.waitForTimeout(600);
    await page.waitForFunction(()=>window.hitBoxes?.some(r=>r.y>100&&r.h>300));
    await page.evaluate(async ({label,sample,id})=>{
      await document.fonts.ready;
      const box=document.querySelector('#passage');
      const hit=(x,y)=>window.hitBoxes.some(r=>x>=r.x&&x<r.x+r.w&&y>=r.y&&y<r.y+r.h);
      if(hit(30,40)||hit(370,40)||hit(200,679)||!hit(200,90))throw Error('Incorrect native region');
      const pinned=['#flow','#headline','#historyMark','#turnHome','#other'].map(sel=>{
        const el=document.querySelector(sel),r=el.getBoundingClientRect();
        return {sel,el,top:r.top};
      });
      const content={'#flow':label,'#headline':sample.summary,'#lead':sample.lead,
        '#tip .phrase':sample.draft_phrasing};
      if(id==='reason')content['#reason']=sample.body.slice(sample.lead.length).trimStart();
      const rows=[];
      for(const [selector,text] of Object.entries(content)){
        const el=document.querySelector(selector);
        if(el?.textContent!==text)throw Error('Missing content in '+selector);
        const range=document.createRange();
        range.selectNodeContents(el);
        for(const rect of range.getClientRects()){
          if(!rect.width||!rect.height)continue;
          rows.push({el,selector,at:rect.top-el.getBoundingClientRect().top,h:rect.height,ms:0,best:0});
        }
      }
      const audit=window.readingAudit={maxStep:0,backward:0,previous:0,first:box.scrollTop,
        overflow:box.scrollHeight-box.clientHeight,clipped:false,rows};
      let previousTime=performance.now();
      function frame(now){
        const viewport=box.getBoundingClientRect(),style=getComputedStyle(box);
        const top=viewport.top+(parseFloat(style.getPropertyValue('--fade-in'))||0);
        const bottom=viewport.bottom-(parseFloat(style.getPropertyValue('--fade-out'))||0);
        for(const {sel,el,top:y0} of pinned){
          const rect=el.getBoundingClientRect();
          const x=rect.x+rect.width/2,y=rect.y+rect.height/2;
          if(!rect.width||rect.top<0||rect.bottom>innerHeight||Math.abs(rect.top-y0)>1||
            !hit(x,y)||Number(getComputedStyle(el).opacity)<.35||
            (el.tagName==='BUTTON'&&!el.contains(document.elementFromPoint(x,y))))audit.moved=sel;
        }
        const step=box.scrollTop-audit.previous;
        audit.maxStep=Math.max(audit.maxStep,step);
        audit.backward=Math.min(audit.backward,step);
        audit.previous=box.scrollTop;
        audit.clipped ||= box.scrollWidth>box.clientWidth+1;
        for(const row of rows){
          const y=row.el.getBoundingClientRect().top+row.at;
          const visible=row.el.checkVisibility({opacityProperty:true})&&Number(getComputedStyle(row.el).opacity)>.99;
          const clear=visible&&(box.contains(row.el)?y>=top&&y+row.h<=bottom:y>=0&&y+row.h<=innerHeight);
          row.ms=clear?row.ms+Math.min(100,now-previousTime):0;
          row.best=Math.max(row.best,row.ms);
        }
        previousTime=now;
        if(!audit.done)requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
    },{sample:item,label,id});
    await page.waitForTimeout(4400);
    if(id==='tip')await state({...sample,nudge_status:{phase:'sent',revision:sample.revision}});
    await page.waitForFunction(()=>{
      const el=document.querySelector('#passage');
      return el.scrollTop>0&&el.scrollHeight-el.clientHeight-el.scrollTop<=1;
    },null,{timeout:41000});
    await page.waitForTimeout(3000);
    const result=await page.evaluate(()=>{
      const a=window.readingAudit;
      a.done=true;
      return {...a,rows:a.rows.map(r=>[r.selector,Math.floor(r.best)])};
    });
    assert.equal(result.first,0);
    assert.equal(result.moved,undefined,'Moved, invisible or blocked control: '+result.moved);
    assert.ok(result.overflow>50);
    assert.ok(!result.clipped&&result.backward>=0&&result.maxStep<=3,JSON.stringify(result));
    assert.ok(result.rows.length>15&&result.rows.every(([,ms])=>ms>=2000),JSON.stringify(result.rows));
    assert.ok(result.rows.filter(r=>r[0]==='#headline').length>=3);
    console.log('PASS '+id+' hands-free',result.rows.length,'lines, shortest clear view',Math.min(...result.rows.map(r=>r[1])),'ms, max step',result.maxStep,'px, scrolled',result.previous,'px');
  }
  assert.equal(await page.locator('#tapHistory').count(),0);
  assert.equal(await page.locator('#tapLog').count(),0);
  assert.equal(await page.locator('#headline').textContent(),sample.summary);
  await page.locator('#other').click();
  await page.waitForFunction(s=>document.querySelector('#headline').textContent===s,next.summary);
  assert.equal(await page.locator('#tip').isVisible(),false);
  await page.locator('#nextSummary button').first().click();
  await page.waitForFunction(s=>document.querySelector('#headline').textContent===s,sample.summary);
  await page.setViewportSize({width:300,height:365});
  const narrow={...sample,revision:'b',summary:'核对返程',lead:'',body:'本周末船班有调整。',
    draft_phrasing:'请先确认接驳车和末班船的时间。'.repeat(7)+'最后一行。'};
  await state(narrow,'正在核对返程班次');
  await checkPhrasing(narrow.draft_phrasing);
  for(let i=0;i<10;i++){
    await state(narrow,i%2?'正在核对返程日期':'正在核对返程班次');
    await page.waitForTimeout(500);
  }
  assert.ok(await box.evaluate(el=>el.scrollTop>5),'Status changes stalled automatic reading');
  await page.waitForFunction(()=>{
    const el=document.querySelector('#passage');
    return el.scrollHeight-el.scrollTop-el.clientHeight<=1;
  },null,{timeout:20000});
  const short={...narrow,revision:'c',draft_phrasing:brief.draft_phrasing};
  await state(short,'核对班次');
  await page.waitForTimeout(3500);
  assert.ok(await box.evaluate(el=>el.scrollHeight<=el.clientHeight+1&&el.scrollTop===0));
  await still();
  await require('./clickPhrase.cjs')(page);
  assert.deepEqual(await page.evaluate(()=>window.sent),[{type:'adopt',mode:'append',opinion_id:short.opinion_id,expected_revision:'c',expected_text:short.draft_phrasing}]);
  console.log('PASS: narrow window, repeated updates, short message stays still');
};
if(require.main===module){
  require('./panel.cjs')(module.exports).catch(error=>{console.error(error);process.exitCode=1});
}
