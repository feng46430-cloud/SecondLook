// ai-node ui/tests/panel.cjs --tone. Use the actual reported native crop rectangles.
const assert=require('node:assert/strict');
module.exports=async function checkTone(page,packet){
 const note={opinion_id:'tone',turn_id:'turn',revision:'v2',track:'observe',origin:'main',audience:'user',
  summary:'核对交卷后的回执和采纳状态',lead:'先核对投递记录。',body:'先核对投递记录。\n确认「已发出」对应真实回执。',draft_phrasing:'请核对两边的记录。'};
 const send=(dark,full)=>packet({type:'state',session:{platform:'Codex',id:dark?'D':'L',bound:true},
  opinions:full?[note]:[],status:{focus_label:'正在核对升级前后的状态和回执是否对应。',target_theme:dark?'dark':'light',bg_luma:dark?.06:.97}});
 const tick=()=>page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())))));
 const backdrop=p=>page.evaluate(p=>window.SecondLook.setBackdrop(p),p);
 const check=async dark=>{
  await tick();
  const r=await page.evaluate(()=>{
   const rect=id=>document.getElementById(id).getBoundingClientRect();
   const card=rect('reading'),side=document.getElementById('side');
   const mist=getComputedStyle(side,'::after');
   const top=side.getBoundingClientRect().top+parseFloat(mist.top);
   const bottom=top+parseFloat(mist.height);
   const covered=id=>{const b=rect(id);return window.hitBoxes.some(h=>h.x<=b.left&&h.y<=b.top&&h.x+h.w>=b.right&&h.y+h.h>=b.bottom)};
   const outside=[30,innerWidth-30].every(x=>!window.hitBoxes.some(h=>h.x<=x&&x<h.x+h.w&&h.y<=40&&40<h.y+h.h));
   const path=window.hitBoxes.map(({x,y,w,h})=>'M'+x+' '+y+'h'+w+'v'+h+'h-'+w+'Z').join(' ');
   document.body.style.clipPath='path("'+path+'")';
   return {mode:document.body.dataset.tone,outside,
    top:top-card.top,bottom:card.bottom-bottom,
    covered:['reading','historyMark','turnHome'].every(covered),button:[rect('historyMark').left,rect('historyMark').width],
    flow:rect('flow').top>=top&&rect('flow').bottom<=bottom};
  });
  assert.equal(r.mode,dark?'dark':'light');
  assert.ok(r.covered&&r.outside&&r.flow&&r.top>=-.6&&r.bottom>=-.6,JSON.stringify(r));
  return r.button;
 };
 for(const [dark,full] of [[false,false],[true,true],[false,true],[true,false]]){
  await send(dark,full);
  await page.evaluate(d=>document.documentElement.style.background=d?'#212121':'#fff',dark);
  const before=await check(dark);
  // A physical sample takes priority even if the application's theme disagrees.
  await backdrop({bg_luma:dark?245:15,target_theme:dark?'dark':'light'});
  assert.deepEqual(await check(!dark),before);
  await backdrop({backdrop_luma:.50});await check(!dark);
  await backdrop({bg_luma:dark?.06:.97});assert.deepEqual(await check(dark),before);
  await backdrop({bg_luma:null,target_theme:dark?'light':'dark'});await check(!dark);
 }
 assert.equal(await page.locator('#tone,#autoTone,#commands').count(),0);
 console.log('PASS automatic tones, theme fallback, mid-tone stability, short focus and expanded panel, native bounds, fixed star, follow backdrop');
};
