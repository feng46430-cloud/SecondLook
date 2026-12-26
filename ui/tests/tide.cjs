// Real panel via the public WebView bridge. All positions and conversations are fixtures.
const assert=require('node:assert/strict');
module.exports=async function tide(page,packet){
 await page.emulateMedia({reducedMotion:'no-preference'});
 await page.setViewportSize({width:400,height:680});
 await page.evaluate(()=>{
  window.bridges=[];
  for(const name of ['registerQuoteMark','unregisterQuoteMark','playCrossThread','cancelCrossThread'])
   window.SecondLookHost[name]=payload=>window.bridges.push({name,payload})
 });
 const all=name=>page.evaluate(name=>bridges.filter(x=>x.name===name).map(x=>x.payload),name);
 const played=()=>all('playCrossThread'),registered=()=>all('registerQuoteMark');
 const note={opinion_id:'risk',origin:'main',track:'observe',turn_id:'t',revision:'1',summary:'旧存档还没验',
  priority:'risk',quotes:['存档兼容性已验证。'],body:'这次只验了新档。',draft_phrasing:'请补验旧存档。'};
 const state=(opinions=[],id='A',event='')=>packet({type:'state',session:{bound:true,platform:'Codex',id},
  opinions,status:{},last_event:event?{kind:'opinion',opinion_id:event,ts:opinions[0].revision}:null});
 await state();await page.waitForFunction(()=>!!silkPose);
 const others=['draft','consult','main'].map((origin,i)=>({...note,origin,opinion_id:'exclude'+i,
  track:origin==='consult'?'consult':'observe',quotes:i===2?[]:note.quotes,priority:'note'}));
 await state([note,...others],'A','risk');
 const [mark]=await registered();assert.equal((await registered()).length,1);
 assert.equal(mark.quote,note.quotes[0]);assert.equal(mark.play_outgoing,false);
 const rect={left:-620,top:440,right:-315,bottom:465};
 const presence=(spec,extra={})=>page.evaluate(info=>SecondLook.setQuotePresence(info),
  {...spec,visible:true,rects:[rect],reverified:false,dpi_scale:1.5,...extra});
 await presence(mark,{bind_gen:'old'});await presence(mark,{session_id:'other'});
 assert.equal((await played()).length,0);
 await presence(mark);await presence(mark);
 let [out]=await played();assert.equal(out.kind,'outgoing');assert.equal(out.from_screen.y,465);
 assert(out.to_panel_css.x>0&&out.to_panel_css.x<400&&out.to_panel_css.y>0&&out.to_panel_css.y<165);
 await page.waitForFunction(()=>!!attention?.fold);
 await presence(mark,{visible:false,scrolling:true});
 assert((await all('cancelCrossThread')).includes('source_hidden'));
 await presence(mark,{reverified:true});await presence(mark);
 assert.equal((await played()).length,1);
 await state([note]);assert.equal((await registered()).length,1);
 await page.evaluate(()=>SecondLook.setPresence({ime_composing:true}));
 assert.equal((await all('unregisterQuoteMark')).at(-1).opinion_id,'risk');
 await page.evaluate(()=>SecondLook.setPresence({ime_composing:false}));
 await page.waitForFunction(()=>bridges.filter(x=>x.name==='registerQuoteMark').length===2);
 const second=(await registered()).at(-1);
 assert.notEqual(second.bind_gen,mark.bind_gen);
 await presence(second);assert.equal((await played()).length,1);
 // A brief pass over another mark must not switch the reading card.
 const next={...note,opinion_id:'other',summary:'旧版存档还缺一次回读',priority:'note',quotes:['确认后即可发版']};
 await state([note,next]);
 const other=(await registered()).at(-1);
 await presence(other,{hovered:true});await presence(other,{hovered:false});
 await page.waitForTimeout(400);
 assert.equal(await page.evaluate(()=>N.item.opinion_id),'risk');
 await page.locator('#turnHome').click();
 await page.locator('#question').fill('讨论中的草稿');
 await presence(other,{hovered:true});await page.waitForTimeout(420);
 assert.deepEqual(await page.evaluate(()=>[N.item.opinion_id,has('talking'),question.value]),['risk',true,'讨论中的草稿']);
 await presence(other,{hovered:false});await page.locator('#turnHome').click();
 await presence(other,{hovered:true});
 await page.waitForFunction(()=>N.item?.opinion_id==='other');
 await presence(other,{visible:false,scrolling:true});
 assert.equal(await page.evaluate(()=>!!quoteZone?.hovered),false);
 await state([note]);
 await state([note],'B','risk');await presence((await registered()).at(-1));
 await presence(mark,{hovered:true});assert.equal((await played()).length,1);
 await state([],'B');assert.equal((await all('unregisterQuoteMark')).at(-1).session_id,'B');
 console.log('PASS: native mark identity, arrival, receiving fold, scroll/IME, rebind without replay, removal');
 let n=0;
 const apply=async()=>{
  n++;
  const id='S'+n;
  await state([note],id);
  const row=page.locator('#tip .phrase');
  await row.waitFor();await row.click();
  const cmd=await page.evaluate(()=>sent.at(-1));
  assert.equal(cmd.type,'adopt');assert.equal(cmd.expected_text,note.draft_phrasing);
  assert.match(cmd.client_req_id,/^[a-f0-9-]{36}$/);assert(cmd.origin_click.row_right>cmd.origin_click.row_left);
  const ticket={session_id:id,revision:'1',opinion_id:'risk',receipt_id:'receipt'+n,
   draft_version:'112233445566',client_req_id:cmd.client_req_id};
  return {
   ack:extra=>packet({type:'receipt',action:'adopt',ok:true,can_undo:true,...ticket,...extra}),
   land:extra=>packet({type:'adopt_landing',...ticket,precision:'lines',line_rects:[rect],dpi_scale:1.5,...extra})
  }
 };
 let op=await apply();await op.land();assert.equal((await played()).length,1);
 await op.ack({client_req_id:'old'});assert.equal((await played()).length,1);
 await op.ack();let back=(await played()).at(-1);
 assert.equal(back.kind,'return');assert.equal(back.to_screen.y,465);
 await op.land();assert.equal((await played()).length,2);
 await op.land({cancelled:true});assert((await all('cancelCrossThread')).includes('landing_cancelled'));
 op=await apply();await op.ack();await op.land({draft_version:'old'});
 assert.equal((await played()).length,2);
 await op.land({precision:'composer',line_rects:[],composer_rect:rect});
 assert.equal((await played()).length,3);
 assert([rect.left,rect.right].includes((await played()).at(-1).to_screen.x));
 op=await apply();await op.ack();await op.land({precision:'none',line_rects:[]});
 op=await apply();await op.ack({ok:false,can_undo:false,reason:'写后校验未确认一致'});await op.land();
 assert.match(await page.locator('#notice').textContent(),/未能确认.*先查看输入框/);
 assert.equal(await page.locator('#draftResult button').count(),0);
 op=await apply();await op.ack();await page.waitForTimeout(1250);await op.land();
 op=await apply();await op.ack();await page.locator('#draftResult button').click();await op.land();
 op=await apply();await op.ack();await state([],'switched');await op.land();
 await page.emulateMedia({reducedMotion:'reduce'});
 op=await apply();await op.ack();await op.land();
 assert.equal((await played()).length,3);
 const writes=await page.evaluate(()=>sent.filter(x=>x.type==='adopt').map(x=>x.client_req_id));
 assert.equal(writes.length,n);assert.equal(new Set(writes).size,n);
 console.log('PASS: confirmed line/composer/none, one write each, failed/late/undo/cancel/switch/reduced prevent false flight')
};
