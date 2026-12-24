// ai-node ui/tests/panel.cjs --silk. Sample the same animation phases at fixed times.
const assert=require('node:assert/strict');
module.exports=async function checkSilk(page,packet){
 await packet({type:'state',session:{platform:'AGY',id:'silk',bound:true},opinions:[],status:{}});
 for(const [width,height] of [[400,680],[340,420],[400,780]]){
  await page.setViewportSize({width,height});
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  const result=await page.evaluate(()=>{
   const canvas=document.querySelector('#silk'),ctx=canvas.getContext('2d');
   const box=canvas.getBoundingClientRect(),art=document.querySelector('#artboard').getBoundingClientRect();
   const region=window.hitBoxes[0],focus=document.querySelector('#flow').getBoundingClientRect();
   const fixed=()=>JSON.stringify(['#reading','#flow','#historyMark','#turnHome'].map(q=>document.querySelector(q).getBoundingClientRect()));
   const before=fixed(),rest={...motion};
   let frames=0,minTop=Infinity,minBottom=Infinity,minSide=Infinity,minGap=Infinity,scaleError=0;
   for(const pose of [{},{found:1},{found:1,read:1},{found:1,divide:1},{found:1,side:-1,lift:1},
    {found:1,near:1,py:.95},{found:1,light:1}]){
    Object.assign(motion,rest,pose);
    // Include the low and high extremes that clipped under the former mask.
    for(const ms of [0,8440,21840,53280,53690,91464,135590,173810]){
     drawSilk(ms);frames++;
     const {a,b,c,d,e,f}=ctx.getTransform();
     const ratio=Math.min(2,devicePixelRatio*1.25);
     const t=ms*.00032,r=Math.min(canvas.clientWidth/5.16,canvas.clientHeight/4.12,61);
     const breath=1+.066*Math.sin(t*2.62-.45)+.014*Math.sin(t*5.24-.21)+.125*motion.light;
     const expected=r*breath*(.71+.135*motion.found+.012*motion.read+.055*motion.near);
     scaleError=Math.max(scaleError,Math.abs(Math.hypot(b,d)/ratio-expected));
     let top=Infinity,bottom=-Infinity,left=Infinity,right=-Infinity;
     for(let i=0;i<silkVertices.length;i+=2){
      const x=silkVertices[i],y=silkVertices[i+1];
      const sx=box.left+(a*x+c*y+e)*box.width/canvas.width;
      const sy=box.top+(b*x+d*y+f)*box.height/canvas.height;
      top=Math.min(top,sy);bottom=Math.max(bottom,sy);left=Math.min(left,sx);right=Math.max(right,sx)
     }
     const spill=parseFloat(canvas.style.getPropertyValue('--silk-tail'));
     minTop=Math.min(minTop,top-art.top);
     minBottom=Math.min(minBottom,art.bottom+spill-bottom);
     minSide=Math.min(minSide,left-region.x,region.x+region.w-right);
     if(!motion.found)minGap=Math.min(minGap,focus.top-bottom)
    }
   }
   Object.assign(motion,rest);
   return {frames,minTop,minBottom,minSide,minGap,scaleError,fixed:before===fixed(),
    corners:region.x>30&&region.x+region.w<innerWidth-30}
  });
  assert.ok(result.fixed&&result.corners&&result.scaleError<.001,JSON.stringify(result));
  assert.ok(result.minTop>0&&result.minBottom>0&&result.minSide>0&&Number.isFinite(result.minGap)&&result.minGap>12,JSON.stringify(result));
  console.log('PASS',width,height,result.frames,'poses, fixed text/buttons, scale preserved, min idle gap',result.minGap.toFixed(1),'px')
 }
 await require('./longSession.cjs')(page,packet);
};
