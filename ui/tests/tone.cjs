// node ui/tests/panel.cjs --tone. Use the actual reported native crop rectangles.
const assert=require('node:assert/strict');
module.exports=async function checkTone(page,packet){
 const note={opinion_id:'tone',turn_id:'turn',revision:'v2',track:'observe',origin:'main',audience:'user',
  summary:'核对交卷后的回执和采纳状态',lead:'先核对投递记录。',body:'先核对投递记录。\n确认「已发出」对应真实回执。',draft_phrasing:'请核对两边的记录。'};
 const send=(dark,full)=>packet({type:'state',session:{platform:'Codex',id:dark?'D':'L',bound:true},
  opinions:full?[note]:[],status:{focus_label:'正在核对升级前后的状态和回执是否对应。',target_theme:dark?'dark':'light',bg_luma:dark?.06:.97}});
 const tick=()=>page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())))));
 const button=page.locator('#tone');
 const check=async(dark,contrast)=>{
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
   return {mode:document.body.dataset.tone,contrast:document.body.hasAttribute('data-contrast'),outside,
    top:top-card.top,bottom:card.bottom-bottom,
    covered:['reading','tone','life'].every(covered),button:[rect('tone').left,rect('tone').width],
    flow:rect('flow').top>=top&&rect('flow').bottom<=bottom,rounded:parseFloat(mist.borderRadius)>0};
  });
  assert.equal(r.mode,dark?'dark':'light');
  assert.equal(r.contrast,contrast);
  assert.ok(r.covered&&r.outside&&r.flow&&r.top>=-.6&&r.bottom>=-.6,JSON.stringify(r));
  if(contrast)assert.ok(r.top>=5&&r.bottom>=5&&r.rounded,JSON.stringify(r));
  return r.button;
 };
 for(const [dark,full] of [[false,false],[true,true],[false,true],[true,false]]){
  await send(dark,full);
  await page.evaluate(d=>document.documentElement.style.background=d?'#212121':'#fff',dark);
  const before=await check(dark,false);
  await button.click();
  assert.deepEqual(await check(!dark,true),before);
  // Sampling can change while an override is active, without changing the text or button dimensions.
  await page.evaluate(d=>window.SecondLook.setBackdrop({bg_luma:d?.97:.06}),dark);
  await check(!dark,false);
  await page.evaluate(d=>window.SecondLook.setBackdrop({bg_luma:d?.06:.97}),dark);
  await check(!dark,true);
  await button.dblclick();await check(dark,false);
 }
 console.log('PASS opposite tones, short focus and expanded panel, native bounds, fixed button, follow backdrop');
};
