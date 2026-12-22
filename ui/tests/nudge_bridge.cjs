// Run with ai-node ui/tests/panel.cjs --nudge-bridge. No live sessions or host.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');

module.exports = async function checkBridge(page, packet) {
  const fixtures = JSON.parse(execFileSync('python', [
    '-I', '-B', '-X', 'utf8', path.join(__dirname, 'nudge_bridge.py')
  ], {encoding:'utf8', windowsHide:true, timeout:60000}));
  const failures = [];
  const headline = page.locator('#headline'), signal = page.locator('#tapSignal');
  const sentLabel = '已向主 AI 发出轻拍';
  await page.mouse.move(0,0);
  for(const f of fixtures){
    const item = f.before.opinions[0];
    assert.equal(item.audience,'ai');
    assert.equal(item.turn_id,f.before.status.current_turn_id);
    const check = (ok, message) => {
      if(!ok) failures.push(f.platform + ' ' + f.case + ' — ' + message);
    };
    await packet(f.before);
    assert.equal(await headline.textContent(),item.summary);
    assert.equal(await signal.isVisible(),false);
    for(const event of f.sent) await packet(event);
    if(f.case === 'other_platform'){
      check(!f.injected, 'wrong platform injected this reminder');
      check(!await signal.isVisible() && !f.latest.opinions.some(o=>o.nudge_status),
        'wrong platform acknowledged this reminder');
      continue;
    }
    check(f.injected === 1, 'expected exactly one copy in hook output');
    const acknowledged = f.sent.some(event=>event.opinions?.some(o=>
      o.opinion_id===item.opinion_id && o.revision===item.revision &&
      o.nudge_status?.revision===item.revision && o.nudge_status.phase==='sent'));
    check(acknowledged, 'no sent receipt for the displayed revision');
    check(await signal.isVisible() && await signal.textContent()===sentLabel, 'missing sent indicator');
    if(!acknowledged || f.case!=='normal')continue;
    await page.waitForFunction(()=>!document.querySelector('#headline').getBoundingClientRect().height,null,{timeout:7000});
    assert.equal(await signal.isVisible(),false);
    assert.equal(await headline.isVisible(),false);
    await page.locator('#tapHistory[role=button]').click();
    assert.equal(await page.locator('#tapRows small').textContent(),sentLabel);
    assert.equal(await page.locator('#tapRows p').textContent(),item.body);
    await page.locator('#tapBack').click();
    await page.mouse.move(0,0);
    console.log('PASS',f.platform,'hook -> sent -> progress -> retirement -> history');
    for(const event of f.changed) await packet(event);
    const returned = async () => await headline.isVisible() && await headline.textContent()===item.summary;
    const poppedUp = await returned();
    await packet(f.latest);
    check(!poppedUp && !await returned(),'retired risk returned on turn change or snapshot replay');
    // Replay the same hook evidence as an older host without the audience extension.
    for(const frame of [f.before,...f.sent]){
      const copy=structuredClone(frame);
      if(copy.session)copy.session.id+='-legacy';
      for(const entry of copy.opinions||[])delete entry.audience;
      await packet(copy);
    }
    assert.equal(await signal.innerText(),sentLabel);
    await page.waitForFunction(label=>document.querySelector('#flow').textContent===label,sentLabel,{timeout:7000});
    await page.waitForFunction(label=>document.querySelector('#flow').textContent!==label,sentLabel);
    assert.equal(await headline.isVisible(),false);
    console.log('PASS',f.platform,'legacy progress and retirement');
  }
  assert.deepEqual(failures, []);
};
