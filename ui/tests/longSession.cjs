// Host clock persists across switches. A reverse-moving highlight only appears
// while entering or leaving a diverging judgement, including its fade-out.
module.exports=async function longSession(page,packet){
 const assert=require('node:assert/strict');
 await page.evaluate(()=>{
  window.observerErrors=[];
  addEventListener('error',e=>{if(e.message?.startsWith('ResizeObserver'))observerErrors.push(e.message)})
 });
 const turns=await page.evaluate(()=>{
  const saved={...motion},samples=[];
  try{
   for(const time of [-14400000,11370000,14400000,43200000,86400000,604800000,2592000000,Number.MAX_SAFE_INTEGER]){
    for(const divide of [0,1,.002]){
     motion.divide=divide;drawSilk(time);
     samples.push(silkVertices.every(Number.isFinite))
    }
   }
   Object.assign(motion,{divide:1,sync:1,background:1});
   const ctx=document.querySelector('#silk').getContext('2d');
   const pixels=()=>{
    const {width,height}=ctx.canvas;
    const data=ctx.getImageData(0,0,width,height).data;
    let hash=0;
    for(let i=3;i<data.length;i+=68)hash=(Math.imul(31,hash)+data[i])>>>0;
    return hash
   };
   window.silkPixels=pixels;
   const frames=new Set();
   for(let frame=0;frame<12;frame++){
    drawSilk(5000/.00032+frame*16.67);
    frames.add(pixels())
   }
   const last=pixels();
   for(const bad of [NaN,Infinity,-Infinity])drawSilk(bad);
   samples.push(frames.size===12&&last===pixels())
  }finally{Object.assign(motion,saved)}
  return samples
 });
 assert.equal(turns.length,25);assert.ok(turns.every(Boolean));
 const state=(opinions=[],id='long')=>packet({type:'state',session:{id,bound:true,platform:'AGY'},
  opinions,status:{focus_label:'需要核对'.repeat(12)}});
 const note={opinion_id:'check',origin:'main',turn_id:'t',revision:'1',track:'observe',
  stance:'diverge',priority:'risk',summary:'正文核验。'.repeat(12),body:'测试。'.repeat(36),draft_phrasing:'建议再看看。'.repeat(6)};
 await state();
 await page.evaluate(()=>{clock=14400000});
 await page.emulateMedia({reducedMotion:'no-preference'});
 await state([note]);
 await page.waitForFunction(()=>motion.divide>.1&&clock>14400200);
 // A different session can wake the previous animation mid-fade.
 await state([{...note,opinion_id:'next',revision:'2',stance:'aligned'}],'other');
 const fade=await page.evaluate(async()=>{
  const frames=new Set();
  for(let i=0;i<20&&motion.divide>.001&&frames.size<3;i++){
   await new Promise(requestAnimationFrame);
   const hash=silkPixels();
   if(!N.divided&&motion.divide>.001&&hash)frames.add(hash)
  }
  delete window.silkPixels;
  return frames.size
 });
 assert.equal(fade,3,'expected distinct visible frames during cross-session fade');
 await page.waitForFunction(()=>!N.divided&&motion.divide<.001&&clock>14400600);
 await page.emulateMedia({reducedMotion:'reduce'});
 const frame=()=>page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
 for(const [width,height] of [[400,680],[340,410],[326,420],[400,680],[400,380],[400,660],[300,510],[380,510],[335,680],[400,680]]){
  await page.setViewportSize({width,height});await frame()
 }
 await page.locator('#turnHome').click();await frame();
 await page.locator('#question').fill('短句');await frame();
 await page.locator('#turnHome').click();await frame();
 assert.deepEqual(await page.evaluate(()=>observerErrors),[]);
 console.log('PASS: long-session reverse phase, 12 moving frames, 3 distinct cross-session fade frames, resize and discussion')
};
