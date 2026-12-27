// Run with node/ai-node ui/tests/panel.cjs --polish. Synthetic state only.
const assert = require('node:assert/strict');

module.exports = async function checkPolish(page, packet) {
  const opinion = {
    track: 'observe', origin: 'draft', opinion_id: 'idea1', turn_id: 't1', revision: 'v1',
    summary: '先核对支付状态再决定是否重试。',
    body: '从旁观角度看，这笔请求可能已经扣款。',
    draft_phrasing: '我想先查一下这笔订单的实际状态。',
  };
  const state = (opinions = [opinion], status = {}, id = 'A', extra = {}) => packet({
    type: 'state',
    session: {platform: 'AGY', bound: true, id, ...extra.session},
    opinions,
    status: {ghost_eligible: false, editor_has_text: false, focus_label: '核对收口状态', ...status},
  });
  const sent = () => page.evaluate(() => window.sent);
  const btn = page.locator('#polishDraft');
  const notice = page.locator('#notice');
  const undo = page.getByRole('button', {name: '撤回追加'});
  const tip = page.locator('#tip');

  // 1. Hidden when editor_has_text is false, paused, quiet, or remote mirror.
  await state([opinion], {editor_has_text: false});
  assert.equal(await btn.isVisible(), false);
  await state([opinion], {editor_has_text: true, paused: true});
  assert.equal(await btn.isVisible(), false);
  await state([opinion], {editor_has_text: true, quiet: true});
  assert.equal(await btn.isVisible(), false);
  await state([opinion], {editor_has_text: true}, 'R', {session: {remote: true}});
  assert.equal(await btn.isVisible(), false);

  // 2. Visible and covered by native hitBoxes when editor_has_text is true; Idea Partner card untouched.
  await state([opinion], {editor_has_text: true}, 'A');
  await btn.waitFor({state: 'visible'});
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await btn.isEnabled(), true);
  assert.equal(await tip.textContent(), opinion.draft_phrasing);
  await page.waitForFunction(() => Array.isArray(window.hitBoxes) && window.hitBoxes.length > 0);
  const insideHitBox = await page.evaluate(() => {
    const r = document.querySelector('#polishDraft').getBoundingClientRect();
    const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
    return window.hitBoxes.some(b => cx >= b.x && cx <= b.x + b.w && cy >= b.y && cy <= b.y + b.h);
  });
  assert.equal(insideHitBox, true, '#polishDraft must stay inside reported hitBoxes');

  // 3. Disabled during IME composing; re-enabled once cleared.
  await state([opinion], {editor_has_text: true, ime_composing: true}, 'A');
  assert.equal(await btn.isDisabled(), true);
  await state([opinion], {editor_has_text: true, ime_composing: false}, 'A');
  await page.waitForFunction(() => !document.querySelector('#polishDraft').disabled);

  // 4. Click sends polish_draft with request_id, switches to 理清中…, ignores mismatched receipt/session.
  await btn.click();
  const s1 = await sent();
  assert.equal(s1.length, 1);
  assert.equal(s1[0].type, 'polish_draft');
  assert.equal(s1[0].session_id, 'A');
  assert.ok(typeof s1[0].request_id === 'string' && s1[0].request_id.length > 0);
  const req1 = s1[0].request_id;
  assert.equal(await btn.textContent(), '理清中…');
  assert.equal(await btn.isDisabled(), true);

  await packet({type: 'receipt', action: 'polish_draft', session_id: 'B', ok: true, reason: 'clear', request_id: req1, message: '跨会话串号'});
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: false, reason: 'error', request_id: 'old-req', message: '旧请求'});
  assert.equal(await btn.textContent(), '理清中…');

  // 5. Started keeps busy; empty_response resets button and displays notice without touching Idea card.
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: true, reason: 'started', request_id: req1});
  assert.equal(await btn.textContent(), '理清中…');
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: false, reason: 'empty_response', request_id: req1, message: '润色结果为空，未自动追加，请重试'});
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await btn.isEnabled(), true);
  assert.equal(await notice.textContent(), '润色结果为空，未自动追加，请重试');
  assert.equal(await tip.textContent(), opinion.draft_phrasing);

  // 5b. Always-rewrite appending notice without misread line.
  await btn.click();
  const req1b = (await sent()).at(-1).request_id;
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: true, reason: 'appending', request_id: req1b, message: '已生成完整改写，正在追加'});
  assert.equal(await notice.textContent(), '已生成完整改写，正在追加');
  assert.equal(await btn.textContent(), '理清原话');

  // 6. Rewrite flow: appending notice -> adopt(source='polish') receipt -> atomic undo -> undo receipt.
  await btn.click();
  const req2 = (await sent()).at(-1).request_id;
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: true, reason: 'appending', request_id: req2, message: '主 AI 可能误解为直接部署'});
  assert.equal(await notice.textContent(), '主 AI 可能误解为直接部署');
  assert.equal(await btn.textContent(), '理清原话');
  await packet({type: 'receipt', action: 'adopt', source: 'polish', session_id: 'A', opinion_id: '', receipt_id: 'p1', client_req_id: req2, ok: true, can_undo: true});
  await undo.waitFor({state: 'visible'});
  assert.equal(await tip.textContent(), opinion.draft_phrasing);
  assert.equal(await notice.textContent(), '主 AI 可能误解为直接部署');
  await undo.click();
  assert.deepEqual((await sent()).at(-1), {type: 'undo', receipt_id: 'p1', opinion_id: ''});
  await packet({type: 'receipt', action: 'undo', session_id: 'A', opinion_id: '', receipt_id: 'p1', ok: true, can_undo: false});
  assert.equal(await undo.count(), 0);

  // 7. Error receipts (invalid_format / draft_changed) + client_req_id matching from host IME block.
  await btn.click();
  const req3 = (await sent()).at(-1).request_id;
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: false, reason: 'ime_composing', client_req_id: req3, message: '正在输入拼音/选字，请确认上屏后再理清原话'});
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await notice.textContent(), '正在输入拼音/选字，请确认上屏后再理清原话');

  await btn.click();
  const req4 = (await sent()).at(-1).request_id;
  await packet({type: 'receipt', action: 'adopt', source: 'polish', session_id: 'A', opinion_id: '', receipt_id: 'p2', client_req_id: req4, ok: false, can_undo: false, reason: 'draft_changed', message: '草稿已继续编辑，未自动追加'});
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await undo.count(), 0);
  assert.equal(await notice.textContent(), '草稿已继续编辑，未自动追加');

  await btn.click();
  const req5 = (await sent()).at(-1).request_id;
  await packet({type: 'receipt', action: 'polish_draft', session_id: 'A', ok: false, reason: 'invalid_format', request_id: req5, message: '润色结果格式异常，未自动追加，请重试'});
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await notice.textContent(), '润色结果格式异常，未自动追加，请重试');

  // 8. Session switch resets in-flight pending state cleanly.
  await btn.click();
  assert.equal(await btn.textContent(), '理清中…');
  await state([opinion], {editor_has_text: true}, 'B');
  assert.equal(await btn.textContent(), '理清原话');
  assert.equal(await btn.isEnabled(), true);

  console.log('PASS: polish visibility, hitBox, IME, clear, appending+undo, host client_req_id, draft_changed, invalid_format, session switch');
};
