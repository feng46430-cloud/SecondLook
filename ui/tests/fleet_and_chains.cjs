// ai-node ui/tests/panel.cjs --fleet. Verifies Batch 2B fleet bar & citation-chain folding.
const assert = require('node:assert/strict');

module.exports = async function fleetAndChains(page, packet) {
  await page.setViewportSize({width: 400, height: 680});
  const state = (opinions = [], opinionLedger = [], fleet = [], id = 'A', status = {}) => packet({
    type: 'state',
    session: {platform: 'Codex', id, bound: true},
    opinions,
    opinion_ledger: opinionLedger,
    status: {focus_label: '核对中', current_turn_id: 't2', window_fleet: fleet, ...status},
  });

  // 1. Single idle window -> fleet bar hidden
  await state([], [], [{
    session_id: 'A', platform: 'Codex', title: '主窗', is_fg: true,
    main_running: false, sl_thinking: false, consec_errors: 0, has_error: false,
    risk_count: 0, unread_risk: false, state: 'idle',
  }]);
  assert.equal(await page.locator('#fleetBar').isHidden(), true);

  // 2. Multi-window fleet bar distinguishes risk, error, main_running, and sl_thinking-only idle
  const fleet = [
    {session_id: 'A', platform: 'Codex', title: '当前主窗', is_fg: true, main_running: false, sl_thinking: true, consec_errors: 0, has_error: false, risk_count: 0, unread_risk: false, state: 'idle'},
    {session_id: 'B', platform: 'AGY', title: '重构任务', is_fg: false, main_running: true, sl_thinking: false, consec_errors: 0, has_error: false, risk_count: 0, unread_risk: false, state: 'running'},
    {session_id: 'C', platform: 'Codex', title: '测试失败', is_fg: false, main_running: false, sl_thinking: false, consec_errors: 2, has_error: true, risk_count: 0, unread_risk: false, state: 'error'},
    {session_id: 'D', platform: 'AGY', title: '高危待看', is_fg: false, main_running: true, sl_thinking: false, consec_errors: 0, has_error: false, risk_count: 1, unread_risk: true, state: 'risk'},
  ];
  await state([], [], fleet);
  await page.waitForTimeout(80);
  const fleetBar = page.locator('#fleetBar');
  assert.equal(await fleetBar.isVisible(), true);
  assert.equal(await page.locator('.fleetPill').count(), 4);
  assert.equal(await page.locator('.fleetPill[data-session-id="A"]').getAttribute('data-state'), 'idle');
  assert.match(await page.locator('.fleetPill[data-session-id="A"]').getAttribute('title'), /另想核对中/);
  assert.equal(await page.locator('.fleetPill[data-session-id="B"]').getAttribute('data-state'), 'running');
  assert.equal(await page.locator('.fleetPill[data-session-id="C"]').getAttribute('data-state'), 'error');
  assert.equal(await page.locator('.fleetPill[data-session-id="D"]').getAttribute('data-state'), 'risk');

  // Hit region must cover visible #fleetBar so WebView2 SetWindowRgn allows clicks
  const fleetHitOk = await page.evaluate(() => {
    const r = document.querySelector('#fleetBar').getBoundingClientRect();
    return (window.hitBoxes || []).some(b =>
      b.x <= r.left + 2 && b.y <= r.top + 2 && b.x + b.w >= r.right - 2 && b.y + b.h >= r.bottom - 2);
  });
  assert.equal(fleetHitOk, true, '#fleetBar must be inside reported hit regions');

  // Clicking non-foreground pill sends focusSession(sid, platform)
  await page.locator('.fleetPill[data-session-id="D"]').click();
  const reqs = await page.evaluate(() => window.requests);
  assert.deepEqual(reqs.at(-1), {focusSession: ['D', 'AGY']});

  // Unmatched focus_session receipt displays gentle notice
  await packet({type: 'receipt', session_id: 'A', action: 'focus_session', ok: false, message: '暂无法确认该会话是否在独立窗口，可能在同一窗口的其他标签页中'});
  assert.match(await page.locator('#notice').textContent(), /暂无法确认该会话是否在独立窗口/);

  // 3. Citation-chain folding: risk card A -> retracted middle card B -> newer note card C referencing B
  const cardA = {
    opinion_id: 'a', turn_id: 't1', revision: 'r1', track: 'observe', origin: 'main',
    audience: 'user', source_track: 'realtime', priority: 'risk',
    summary: '可能写错目标窗口', lead: '未核对窗口编号。', body: '未核对窗口编号。',
    updated_at: 100,
    denies: [{opinion_id: 'd1', source_track: 'handin', reason: '主线已加编号校验', turn_id: 't2', updated_at: 250}],
  };
  const cardBRetracted = {
    opinion_id: 'b', ref_id: 'a', turn_id: 't1', revision: 'r1', track: 'observe', origin: 'main',
    audience: 'user', source_track: 'realtime', priority: 'note',
    summary: '中间误判已撤回', lead: '旧日志看漏了一行。', body: '旧日志看漏了一行。',
    updated_at: 150,
  };
  const cardBDeny = {
    opinion_id: 'd0', kind: 'deny', ref_id: 'b', source_track: 'realtime',
    reason: '日志行数已复核', turn_id: 't1', updated_at: 160,
  };
  const cardC = {
    opinion_id: 'c', ref_id: 'b', turn_id: 't2', revision: 'r1', track: 'observe', origin: 'main',
    audience: 'user', source_track: 'handin', priority: 'note',
    summary: '还要核对触发条件', lead: '切换标签页时要重新验证。', body: '切换标签页时要重新验证。',
    draft_phrasing: '切窗时请确认窗口编号一致。',
    updated_at: 200,
  };
  await state([cardA, cardC], [cardA, cardBRetracted, cardBDeny, cardC], fleet);
  await page.waitForTimeout(100);

  // Risk-First: cardA MUST remain the visible headline even though cardC is newer!
  assert.equal(await page.locator('#headline').textContent(), '可能写错目标窗口');
  // Collapsed into 1 chain, other card count is 0
  assert.equal(await page.locator('#nextSummary button').count(), 0);
  const fold = page.locator('#chainFold');
  assert.equal(await fold.isVisible(), true);
  assert.match(await page.locator('#chainSummary').textContent(), /还有 \d+ 条关联追踪/);
  assert.equal(await fold.evaluate(el => el.open), false);

  // Expand disclosure -> shows retracted middle card with inline reason, NO bogus cross-track deny row, follow-up C, and cross-track deny on A
  await page.locator('#chainSummary').click();
  await page.waitForTimeout(60);
  assert.equal(await fold.evaluate(el => el.open), true);
  const chainText = await page.locator('#chainList').textContent();
  assert.match(chainText, /中间误判已撤回/);
  assert.match(chainText, /已撤回/);
  assert.match(chainText, /撤回原因：日志行数已复核/);
  assert.ok(!/异议：日志行数已复核/.test(chainText), 'Same-track retract must not render as cross-track deny');
  assert.match(chainText, /还要核对触发条件/);
  assert.match(chainText, /含建议措辞/);
  assert.match(chainText, /主线已加编号校验/);
  const visibleText = await page.evaluate(() => document.body.innerText);
  assert.ok(!/\{\{|\}\}/.test(visibleText), 'No unrendered template markers');

  // Clicking follow-up card C opens it so user can adopt its phrasing via existing append button
  await page.locator('#chainList button.chainItem').click();
  await page.waitForTimeout(80);
  assert.equal(await page.locator('#headline').textContent(), '还要核对触发条件');
  assert.equal(await page.locator('#tip').textContent(), '切窗时请确认窗口编号一致。');
  assert.equal(await page.locator('#tip [data-append]').count(), 1);

  // 4. Remote mirrored session carries opinion_ledger across retracted intermediate card
  await packet({
    type: 'state',
    session: {platform: 'AGY', id: 'R', bound: true, remote: true, remote_host: 'OFFICE'},
    opinions: [cardA, cardC],
    opinion_ledger: [cardA, cardBRetracted, cardBDeny, cardC],
    status: {focus_label: '远端镜像 · 核对中', current_turn_id: 't2', window_fleet: []},
  });
  await page.waitForTimeout(100);
  assert.equal(await page.locator('#headline').textContent(), '可能写错目标窗口');
  assert.equal(await fold.isVisible(), true);
  assert.equal(await fold.evaluate(el => el.open), false);
  await page.locator('#chainSummary').click();
  await page.waitForTimeout(60);
  const remoteChainText = await page.locator('#chainList').textContent();
  assert.match(remoteChainText, /中间误判已撤回/);
  assert.match(remoteChainText, /撤回原因：日志行数已复核/);
  assert.match(remoteChainText, /还要核对触发条件/);

  console.log('PASS: fleet bar states, hit regions, focusSession, risk-first chain folding, retracted ledger continuity, follow-up adopt, cross-track denies, remote mirror ledger');
};
