// Synthetic state only. Run from SecondLook-v2 with ai-node ui/tests/panel.cjs --nudge.
const assert = require('node:assert/strict');

module.exports = async function checkNudges(page,packet) {
  const first = {track:'observe',origin:'main',opinion_id:'o1',turn_id:'t1',revision:'r1',priority:'risk',
    summary:'还有一笔退款未核对。',body:'订单已经取消。\n退款到账时间还需核对。'};
  const next = {...first,opinion_id:'o2',priority:'normal',summary:'再看另一笔订单。',body:'金额也有差异。'};
  const phase = (name,patch={}) => ({...first,nudge_status:{phase:name,revision:'r1'},...patch});
  const state = (opinions,id='A',status={}) => packet({type:'state',session:{platform:'AGY',id,bound:true},
    status:{focus_label:'核对订单',...status},opinions});
  const headline = page.locator('#headline'), trace = page.locator('#tapHistory[role=button]');
  const signal = page.locator('#tapSignal'), rows = page.locator('#tapRows');
  const flow = page.locator('#flow'), reading = page.locator('#reading');
  const waitFor = (selector,text,timeout=5500) => page.waitForFunction(
    ([selector,expected])=>document.querySelector(selector).textContent===expected,[selector,text],{timeout});
  const line = async text => assert.equal(await headline.textContent(),text);
  const absent = async () => assert.equal(await trace.isVisible(),false);
  await page.mouse.move(0,0);
  await state([first,next]);
  for(const item of [first,phase('queued'),phase('failed'),phase('sent',{origin:'draft'}),
    phase('sent',{revision:'r2'}),phase('sent',{origin:'consult'})]){
    await state([item,next]);
    await line(first.summary);
    await absent();
  }
  await state([first,next]);
  await headline.hover();
  await page.waitForTimeout(450);
  assert.equal(await page.locator('#reason').isVisible(),false);
  await headline.click();
  assert.equal(await page.locator('#reason').isVisible(),true);
  await state([phase('sent'),next]);
  assert.equal(await signal.textContent(),'已向主 AI 发出轻拍');
  await page.waitForTimeout(2450);
  await line(first.summary);
  await state([phase('received'),next]);
  assert.equal(await signal.textContent(),'主 AI 已收到提醒');
  await state([phase('sent'),next]);
  assert.equal(await signal.textContent(),'主 AI 已收到提醒');
  await state([phase('checking'),next]);
  assert.equal(await signal.textContent(),'主 AI 正在核查');
  await page.mouse.move(0,0);
  await waitFor('#flow','主 AI 正在核查');
  await state([phase('checking'),next]);
  await waitFor('#headline',next.summary);
  await state([first,next]); // full state can be repeated without the optional field
  await line(next.summary);
  await trace.click();
  assert.equal(await rows.locator('details').count(),1);
  await rows.locator('summary').click();
  assert.ok(await rows.locator('p').isVisible());
  assert.equal(await rows.locator('p').textContent(),first.body);
  await page.keyboard.press('Escape');
  await line(next.summary);
  await state([{...first,revision:'r2'},next]);
  await line(first.summary);
  await state([first],'B');
  await absent();
  await state([phase('sent')],'B');
  await state([next],'C');
  await page.waitForTimeout(2400);
  await absent();
  await line(next.summary);
  await state([phase('sent')],'B');
  await line('');
  assert.equal(await flow.textContent(),'在你身边');
  await trace.click();
  await page.locator('#tapBack').click();
  await page.mouse.move(0,0);

  // Reduced motion still needs hands-free reading, with no continuous animation.
  await page.setViewportSize({width:300,height:310});
  const long = {...first,summary:'需要逐项核对的记录。'.repeat(12)};
  await state([long,next],'D');
  await state([{...long,nudge_status:{phase:'sent',revision:'r1'}},next],'D');
  assert.ok(await page.locator('#passage').evaluate(r=>r.scrollHeight>r.clientHeight));
  await page.waitForTimeout(6800);
  await line(long.summary);
  await page.waitForFunction(()=>{
    const header=document.querySelector('#overview'),body=document.querySelector('#passage');
    return header.scrollTop===0&&body.scrollTop>0&&body.scrollHeight-body.scrollTop-body.clientHeight<=1;
  },null,{timeout:25000});
  await line(long.summary);
  await waitFor('#flow','已向主 AI 发出轻拍',8500);
  await waitFor('#headline',next.summary);
  await page.setViewportSize({width:400,height:680});
  await page.emulateMedia({reducedMotion:'no-preference'});
  await state([first],'E');
  await state([phase('sent')],'E');
  await headline.evaluate(e=>window.getSelection().selectAllChildren(e));
  await page.waitForTimeout(2400);
  await line(first.summary);
  await headline.evaluate(()=>window.getSelection().removeAllRanges());
  await waitFor('#flow','已向主 AI 发出轻拍');
  await waitFor('#flow','在你身边');
  await line('');
  await state([phase('sent'),{...next,body:next.body.repeat(100)}],'F');
  await page.locator('[aria-controls=reason]').click();
  await page.waitForFunction(()=>document.querySelector('#passage').scrollTop>33,null,{timeout:9500});
  const pos=()=>page.locator('#passage').evaluate(el=>el.scrollTop);
  const before=await pos();
  await trace.click();
  await page.locator('#tapBack').click();
  assert.ok(await pos()>=before-1,'Review lost reading position');
  assert.deepEqual(await page.evaluate(()=>window.sent),[]);
  console.log('PASS: receipt evidence, hover, selection, long text, retirement, next item, history, revision and session isolation');
};
