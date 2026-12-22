// Real single click. The original click must send the packet before the next task.
module.exports=async function clickPhrase(page){
 const before=await page.evaluate(()=>window.sent.length);
 const text=await page.locator('#tip').textContent();
 const phrase=page.locator('#tip [data-append]');
 await page.waitForFunction(()=>{
  const p=document.querySelector('#passage').getBoundingClientRect();
  return [...document.querySelector('#tip [data-append]').getClientRects()].some(r=>
   r.width>0&&r.y+r.height/2>p.top+1&&r.y+r.height/2<p.bottom-1)
 },null,{timeout:15000});
 const point=await phrase.evaluate(el=>{
  const p=document.querySelector('#passage').getBoundingClientRect();
  for(const row of el.getClientRects()){
   const x=row.x+row.width/2,y=row.y+row.height/2;
   if(row.width>0&&y>=p.top&&y<p.bottom&&el.contains(document.elementFromPoint(x,y)))return {x,y}
  }
 });
 if(!point)throw Error('No visible line of the phrase is reachable');
 await page.mouse.click(point.x,point.y);
 await page.waitForFunction(({before,text})=>window.sent.slice(before).some(m=>
  m.type==='adopt'&&m.mode==='append'&&m.expected_text===text),{before,text},{timeout:1800});
};
