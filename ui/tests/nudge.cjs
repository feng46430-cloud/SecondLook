// Synthetic state only. Run from SecondLook-v2 with ai-node ui/tests/panel.cjs --nudge.
const assert = require('node:assert/strict');

module.exports = async function checkNudges(page,packet) {
  const first = {track:'observe',origin:'draft',opinion_id:'o1',turn_id:'t1',revision:'r1',priority:'risk',
    summary:'还有一笔方向取舍需要确认。',body:'现有路径代价偏高。\n建议先换更简方案。'};
  const next = {...first,opinion_id:'o2',priority:'normal',summary:'再看另一个思路。',body:'也能省掉一半步骤。'};
  const aiCard = {track:'observe',origin:'main',audience:'ai',opinion_id:'a1',turn_id:'t1',revision:'r1',
    priority:'risk',summary:'内部工程纠偏不得上屏。',body:'内部细节。'};
  const state = (opinions,id='A',status={}) => packet({type:'state',session:{platform:'AGY',id,bound:true},
    status:{focus_label:'梳理思路',...status},opinions});
  const headline = page.locator('#headline');
  const line = async text => assert.equal(await headline.textContent(),text);

  await page.mouse.move(0,0);
  // 1. Tap drawer & button are completely removed from UI.
  assert.equal(await page.locator('#tapHistory').count(),0);
  assert.equal(await page.locator('#tapLog').count(),0);

  // 2. Draft idea cards render normally; AI cards never leak regardless of nudge_status.
  await state([first,next,aiCard]);
  await line(first.summary);
  assert.ok(!(await page.evaluate(()=>document.body.innerText)).includes('内部工程纠偏不得上屏'));
  await state([{...first,nudge_status:{phase:'sent',revision:'r1'}},next,aiCard]);
  await line(first.summary);
  await state([{...first,revision:'r2',summary:'新版本思路建议。'},next]);
  await line('新版本思路建议。');
  await page.locator('#other').click();
  await page.waitForFunction(s=>document.querySelector('#headline').textContent===s,next.summary);
  assert.deepEqual(await page.evaluate(()=>window.sent),[]);
  console.log('PASS: zero tap drawer, ai cards hidden, draft idea cards cycle and update cleanly');
};
