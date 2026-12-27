"""Offline tests for core/companion.py."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import channels, companion, nudge_hook


class _BusyTask:
    def done(self):
        return False


async def _wait_obs(slot):
    tasks = [t for t in slot.obs_tasks.values() if t is not None and not t.done()]
    if tasks:
        await asyncio.gather(*tasks)

_TEST_LOG_DIR = None
_TEST_NUDGE_DIR = None
_TEST_DISC_DIR = None
_ORIG_LOG_ENV = None
_ORIG_NUDGE_DIR = None
_ORIG_DISC_DIR = None
_ORIG_LOAD_NATIVE = None


def _tail_to_native_snapshot(slot, cid, source_platform):
    """Explicit test helper converting synthetic slot.tail into NativeSnapshot (NEVER installed globally)."""
    st = slot.tail
    if not (st.user_messages or st.assistant_finals or st.assistant_stream_paras or st.tool_events or st.error_lines):
        return None
    import surge_models
    user_msgs = [surge_models.UserMessage.from_text(f'U{i:03d}', str(m)) for i, m in enumerate(st.user_messages, start=1)]
    cur_u = user_msgs[-1].label if user_msgs else 'U000'
    cur_tid = str(st.turn_id or cur_u)
    events = []
    seq = 0
    for um in user_msgs:
        seq += 1
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:00', kind='用户', handle=um.label, turn_id=cur_tid, u_num=um.label, title=um.text,
        ))
    for i, ev in enumerate(st.tool_events):
        seq += 1
        ex = ev.get('exit')
        ev_name = str(ev.get('name') or 'tool')
        summ = str(ev.get('summary') or '')
        res_txt = str(ev.get('result') or '')
        is_edit = ev_name in ('edit_file', 'write_file', 'replace_content', 'apply_patch')
        kind = '改盘' if is_edit else ('命令' if ev_name in ('shell', 'run_command') else 'MCP')
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:01', kind=kind, handle=f'ev#{i}', turn_id=cur_tid, u_num=cur_u,
            title=f'{ev_name} {summ}'.strip(), detail=res_txt,
            exit_code=ex if isinstance(ex, int) else None,
            is_error=(isinstance(ex, int) and ex != 0) or bool(ev.get('structured_error')),
        ))
    for i, msg in enumerate(st.assistant_stream_paras):
        seq += 1
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:02', kind='想', handle=f'p#{i}', turn_id=cur_tid, u_num=cur_u, title=str(msg),
        ))
    for i, msg in enumerate(st.assistant_finals):
        seq += 1
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:03', kind='交卷', handle=f'f#{i}', turn_id=cur_tid, u_num=cur_u, title=str(msg),
        ))
    for i, img in enumerate(st.image_items):
        seq += 1
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:03', kind='看图', handle=f'view#{i}', turn_id=cur_tid, u_num=cur_u,
            title=str(img.get('desc') or img.get('ref') or '附图'),
        ))
    for i, err in enumerate(st.error_lines):
        seq += 1
        events.append(surge_models.SurgeEvent(
            seq=seq, ts='10:00:04', kind='命令', handle=f'e#{i}', turn_id=cur_tid, u_num=cur_u,
            title=str(err), is_error=True,
        ))
    return surge_models.NativeSnapshot(
        platform=source_platform or slot.platform or 'Codex',
        sig=('test-tail', cid, cur_tid, len(st.user_messages), len(st.tool_events), len(st.assistant_finals), len(st.assistant_stream_paras), len(st.error_lines)),
        env=surge_models.EnvContext(cwd=slot.cwd or '', model=slot.model or ''),
        events=events,
        user_msgs=user_msgs,
        turn_id=cur_tid,
        u_num=cur_u,
        default_u_num='U001',
    )


def _use_tail_snap(test_case, eng):
    """Explicitly opt one synthetic memory-only test into tail->NativeSnapshot conversion."""
    patcher = mock.patch.object(eng, '_load_native_snapshot', side_effect=_tail_to_native_snapshot)
    patcher.start()
    test_case.addCleanup(patcher.stop)


def setUpModule():
    global _TEST_LOG_DIR, _TEST_NUDGE_DIR, _TEST_DISC_DIR, _ORIG_LOG_ENV, _ORIG_NUDGE_DIR, _ORIG_DISC_DIR
    import os
    _TEST_LOG_DIR = tempfile.TemporaryDirectory(prefix='slv2-test-log-')
    _TEST_NUDGE_DIR = tempfile.TemporaryDirectory(prefix='slv2-test-nudge-')
    _TEST_DISC_DIR = tempfile.TemporaryDirectory(prefix='slv2-test-disc-')
    _ORIG_LOG_ENV = os.environ.get('SECONDLOOK_LOG_DIR')
    _ORIG_NUDGE_DIR = nudge_hook.DEFAULT_NUDGE_DIR
    _ORIG_DISC_DIR = companion.DEFAULT_DISCUSSIONS_DIR
    os.environ['SECONDLOOK_LOG_DIR'] = _TEST_LOG_DIR.name
    nudge_hook.DEFAULT_NUDGE_DIR = Path(_TEST_NUDGE_DIR.name)
    companion.DEFAULT_DISCUSSIONS_DIR = Path(_TEST_DISC_DIR.name)


def tearDownModule():
    import os
    if _ORIG_LOG_ENV is None:
        os.environ.pop('SECONDLOOK_LOG_DIR', None)
    else:
        os.environ['SECONDLOOK_LOG_DIR'] = _ORIG_LOG_ENV
    if _ORIG_NUDGE_DIR is not None:
        nudge_hook.DEFAULT_NUDGE_DIR = _ORIG_NUDGE_DIR
    if _ORIG_DISC_DIR is not None:
        companion.DEFAULT_DISCUSSIONS_DIR = _ORIG_DISC_DIR
    if _TEST_LOG_DIR is not None:
        _TEST_LOG_DIR.cleanup()
    if _TEST_NUDGE_DIR is not None:
        _TEST_NUDGE_DIR.cleanup()
    if _TEST_DISC_DIR is not None:
        _TEST_DISC_DIR.cleanup()


class StreamParserTests(unittest.TestCase):
    def _run(self, chunks):
        p = companion.StreamParser()
        emitted = ''.join(p.feed(c) for c in chunks)
        tail, res = p.finish()
        return emitted + tail, res

    def test_silent_variants(self):
        for sample in (['SILENT'], ['**SIL', 'ENT**'], ['`SILENT`'], [' SILENT \n']):
            out, res = self._run(sample)
            self.assertEqual(out, '')
            self.assertEqual(res.action, 'silent')

    def test_silently_not_swallowed(self):
        out, res = self._run(['SILENTLY ', 'failing in prod\n', 'check logs'])
        self.assertEqual(res.action, 'opinion')
        self.assertIn('SILENTLY failing', out)

    def test_retract_and_risk_and_update(self):
        out, res = self._run(['RETRACT ', 'op-1\n'])
        self.assertEqual(out, '')
        self.assertEqual(res.action, 'retract')
        self.assertEqual(res.target_id, 'op-1')

        out2, res2 = self._run(['RISK: 线上必崩\n', '\n', 'api_gateway.py:5 缺参数'])
        self.assertEqual(res2.priority, 'risk')
        self.assertEqual(res2.summary, '线上必崩')

        # Regression from Phase 0 real model output: long RISK line must still set priority='risk' and strip prefix
        out2b, res2b = self._run(['RISK: 立即暂停替换常驻生产版：默认观察已被改为关闭', '，且真实入口未测\n\n', '详情'])
        self.assertEqual(res2b.priority, 'risk')
        self.assertTrue(res2b.summary.startswith('立即暂停'))
        self.assertNotIn('RISK:', out2b)

        out3, res3 = self._run(['UPDATE op-2: 新证据补充\n', '\n', '退出码 1'])
        self.assertEqual(res3.target_id, 'op-2')
        self.assertEqual(res3.summary, '新证据补充')

    def test_split_markers_zero_flicker(self):
        chunks = [
            '核心观点\n\n', '这是正文说明', '\n---QU', 'OTE---\n', '主AI原话',
            '\n---APP', 'END---\n', '请先补测真入口',
        ]
        out, res = self._run(chunks)
        self.assertNotIn('---QUOTE---', out)
        self.assertNotIn('---APPEND---', out)
        self.assertNotIn('请先补测真入口', out)
        self.assertEqual(res.quotes, ['主AI原话'])
        self.assertEqual(res.suggested_append, '请先补测真入口')


class OpinionStoreAndEngineTests(unittest.TestCase):
    def test_store_sort_update_dismiss_and_rotation(self):
        st = companion.OpinionStore()
        st.apply('c1', 't1', 'observe', companion.ParseResult(summary='普通意见', body='b1'), oid='n1')
        st.apply('c1', 't1', 'observe', companion.ParseResult(priority='risk', summary='高危风险', body='b2', suggested_append='补测'), oid='r1')
        items = st.list_sorted('c1')
        self.assertEqual(items[0]['opinion_id'], 'r1')
        self.assertIsNone(items[0]['anchor_rect'])
        self.assertTrue(items[0]['can_adopt'])

        upd = st.apply('c1', 't1', 'observe', companion.ParseResult(target_id='n1', summary='原地更新后', body='new'))
        self.assertEqual(len(st.list_sorted('c1')), 3)
        self.assertEqual(upd['ref_id'], 'n1')
        st.dismiss('c1', 'r1')
        self.assertIn('高危风险', st.rejected['c1'])

        st.apply('c1', 't1', 'observe', companion.ParseResult(action='retract', target_id='n1'))
        self.assertEqual([o['opinion_id'] for o in st.list_sorted('c1')], [upd['opinion_id']])
        self.assertIn('n1', st._items['c1'])

        eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        self.assertEqual(eng.extract_mention('另想，这个方案有什么盲点？'), '这个方案有什么盲点？')
        self.assertEqual(eng.extract_mention('＠另想：，  帮我看看  '), '帮我看看')
        self.assertEqual(eng.extract_mention('另想\n第一行\n第二行'), '第一行\n第二行')
        self.assertIsNone(eng.extract_mention('@@另想，测试'))
        self.assertIsNone(eng.extract_mention('@ 另想，测试'))
        self.assertIsNone(eng.extract_mention('正常发给主AI的消息'))
        tr = companion.ThreadTrack(provider='AGY', model='gemini-test', tid='tid1', turn_id='t1', turns=companion.MAX_DELTA_TURNS - 1, bytes=0)
        self.assertFalse(eng._track_needs_rotate(tr))
        # Cross-turn reuse keeps same private thread when under step/byte limits
        tr.turn_id = 't2'
        self.assertFalse(eng._track_needs_rotate(tr))
        tr.turns = companion.MAX_DELTA_TURNS
        self.assertTrue(eng._track_needs_rotate(tr))
        tr.turns = 1; tr.bytes = companion.MAX_THREAD_BYTES
        self.assertTrue(eng._track_needs_rotate(tr))

        # Per-provider rotation thresholds: AGY=24, Codex/empty=16
        self.assertEqual(companion._max_delta_turns('AGY'), 24)
        self.assertEqual(companion._max_delta_turns('Codex'), 16)
        self.assertEqual(companion._max_delta_turns(''), 16)
        tr.bytes = 0
        eng.session = {'platform': 'AGY'}
        tr.turns = 16
        # Without explicit provider, _track_needs_rotate defaults conservatively to 16
        self.assertTrue(eng._track_needs_rotate(tr))
        self.assertFalse(eng._track_needs_rotate(tr, provider='AGY'))
        tr.turns = 23
        self.assertFalse(eng._track_needs_rotate(tr, provider='AGY'))
        tr.turns = 24
        self.assertTrue(eng._track_needs_rotate(tr, provider='AGY'))
        tr.turns = 15
        self.assertFalse(eng._track_needs_rotate(tr, provider='Codex'))
        tr.turns = 16
        self.assertTrue(eng._track_needs_rotate(tr, provider='Codex'))


class _FakeChannel:
    def __init__(self, responses=None, fail_on=None, gate=None):
        self.responses = list(responses or [])
        self.fail_on = fail_on
        self.gate = gate
        self.profile = None
        self.opened = []
        self.turns = []
        self._idx = 0

    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
        tid = f'fake-tid-{len(self.opened) + 1}'
        self.opened.append((tid, model, contract))
        return tid

    async def open_session(self, model, force_low=True):
        return await self.open_thread(model, 'agy')

    async def run_turn(self, tid, model, text, on_delta, low_effort=False, force_low=False, effort=None, images=None, on_reset=None):
        self.turns.append((tid, text))
        self.last_effort_flags = (low_effort, force_low, list(images or []))
        if self.gate is not None:
            await self.gate.wait()
        self._idx += 1
        if self.fail_on == self._idx:
            raise RuntimeError('boom')
        chunks = self.responses.pop(0) if self.responses else ['SILENT']
        for c in chunks:
            on_delta(c)
        return {'sid': tid}

    async def close(self):
        pass


class EngineAsyncRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unbound_discussion_key_consistency(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        await eng.handle_ask({'prompt': '我还没绑会话', 'angle': 'free', 'thread_id': 't0'})
        st = eng.snapshot_state()
        self.assertEqual(len(st['discussions']), 1)
        self.assertEqual(st['discussions'][0]['thread_id'], 't0')
        self.assertEqual(st['discussions'][0]['messages'][0]['content'], '我还没绑会话')
        self.assertIn('尚未绑定有效会话', st['discussions'][0]['messages'][1]['content'])

    async def test_adopt_and_undo_invalid_emit_failed_receipt(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        eng.handle_adopt({'opinion_id': 'missing-id', 'mode': 'append'})
        eng.handle_undo({'receipt_id': ''})
        eng.handle_undo({'receipt_id': '', 'opinion_id': 'op-fallback'})
        eng.handle_undo({'receipt_id': 'rid-lost-after-restart', 'opinion_id': 'op-restart'})
        receipts = [e for e in events if e['type'] == 'receipt']
        exec_undos = [e for e in events if e['type'] == 'exec_undo']
        self.assertEqual(len(receipts), 3)
        self.assertFalse(receipts[0]['ok'])
        self.assertEqual(receipts[0]['action'], 'adopt')
        self.assertEqual(receipts[0]['opinion_id'], 'missing-id')
        self.assertFalse(receipts[1]['ok'])
        self.assertEqual(receipts[1]['action'], 'undo')
        self.assertEqual(receipts[1]['opinion_id'], '')
        self.assertFalse(receipts[2]['ok'])
        self.assertEqual(receipts[2]['action'], 'undo')
        self.assertEqual(receipts[2]['opinion_id'], 'op-fallback')
        self.assertEqual(len(exec_undos), 1)
        self.assertEqual(exec_undos[0]['receipt_id'], 'rid-lost-after-restart')
        self.assertEqual(exec_undos[0]['opinion_id'], 'op-restart')

    async def test_consult_reuses_thread_strips_append_and_emits_done_on_error(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        eng.session = {'id': 'c1', 'title': 'Demo', 'platform': 'Codex', 'bound': True}
        eng.active_model = 'codex-alpha'
        eng.codex = _FakeChannel(
            responses=[
                ['建议先核实退出码', '\n---APP', 'END---\n', '先跑真实入口再合并'],
                ['已基于前轮补充更细步骤'],
            ],
            fail_on=3,
        )
        await eng.handle_ask({'prompt': '怎么排查？', 'angle': 'oppose', 'thread_id': 'u1'})
        await eng.handle_ask({'prompt': '展开第二步', 'angle': 'free', 'thread_id': 'u1'})
        # Same native thread reused across follow-up turns
        self.assertEqual(len(eng.codex.opened), 1)
        self.assertEqual(eng.codex.turns[0][0], eng.codex.turns[1][0])
        self.assertIn('【用户追问】', eng.codex.turns[1][1])
        # Stream chunks must not leak ---APPEND--- or suggested_append text
        consult_deltas = ''.join(e['delta'] for e in events if e['type'] == 'stream' and e['track'] == 'consult')
        self.assertNotIn('---APPEND---', consult_deltas)
        self.assertNotIn('先跑真实入口再合并', consult_deltas)
        self.assertIn('建议先核实退出码', consult_deltas)
        # Linked opinion stored under track='consult'
        st = eng.snapshot_state()
        consult_ops = [o for o in st['opinions'] if o['track'] == 'consult']
        self.assertEqual(len(consult_ops), 1)
        self.assertEqual(consult_ops[0]['suggested_append'], '先跑真实入口再合并')
        msg_a = st['discussions'][0]['messages'][1]
        self.assertEqual(msg_a['opinion_id'], consult_ops[0]['opinion_id'])
        # Error on 3rd turn must still emit stream done=True and clear thinking
        events.clear()
        await eng.handle_ask({'prompt': '会失败的一轮', 'angle': 'free', 'thread_id': 'u1'})
        self.assertTrue(any(e['type'] == 'stream' and e['track'] == 'consult' and e['done'] for e in events))
        self.assertFalse(eng.thinking)

    async def test_poll_tick_auto_tails_and_queues_serially_without_canceling(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '第一轮问题'}]}}) + '\n',
                encoding='utf-8',
            )
            events = []
            gate = asyncio.Event()
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
            _use_tail_snap(self, eng)
            eng.session = {'id': 'c2', 'title': 'Tail', 'platform': 'Codex', 'bound': True}
            eng.active_model = 'codex-alpha'
            eng.active_record_path = str(log)
            eng.active_cwd = td
            eng.codex = _FakeChannel(
                responses=[['发现风险\n\n详情1'], ['思路1\n\n依据1'], ['后续增量观点\n\n详情2'], ['思路2\n\n依据2']],
                gate=gate,
            )
            # First poll_tick tails log and launches observe turn immediately (active_tid is None)
            await eng.poll_tick()
            await asyncio.sleep(0.02)
            self.assertTrue(eng._slot().obs_running)
            self.assertTrue(eng.thinking)
            first_task = eng._slot().obs_tasks['realtime']
            # Append new final answer while first turn is still running
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': '主AI新产生的回复内容，用于验证不取消当前轮并顺序接续。'}]}}) + '\n')
            await eng.poll_tick()
            # Must NOT cancel the in-flight observe turn
            self.assertIs(eng._slot().obs_tasks['realtime'], first_task)
            self.assertFalse(first_task.cancelled())
            self.assertTrue(eng._obs_dirty)
            # Finish first multi-track turn, advance dirty_since past MERGE_WINDOW_S, next poll_tick runs final handin + draft delta
            gate.set()
            await _wait_obs(eng._slot())
            self.assertFalse(eng._slot().obs_running)
            eng._dirty_since = time.monotonic() - (companion.MERGE_WINDOW_S + 0.1)
            eng._slot().handin_since = eng._dirty_since
            await eng.poll_tick()
            await _wait_obs(eng._slot())
            self.assertGreaterEqual(len(eng.codex.turns), 3)
            self.assertTrue(any('主AI新产生的回复内容' in t[1] for t in eng.codex.turns))
            self.assertFalse(eng.thinking)

    async def test_concurrent_active_ops_and_mention_debounce(self):
        with tempfile.TemporaryDirectory() as td:
            empty_log = Path(td) / 'empty.jsonl'
            empty_log.write_text('', encoding='utf-8')
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
            eng.session = {'id': 'c3', 'title': 'Ops', 'platform': 'Codex', 'bound': True}
            eng.active_model = 'codex-alpha'
            eng.active_record_path = str(empty_log)
            eng.codex = _FakeChannel(responses=[['回答1']])
            eng._begin_op()
            eng._begin_op()
            eng._end_op()
            self.assertTrue(eng.thinking)
            eng._end_op()
            self.assertFalse(eng.thinking)
            # Debounce mention: should not fire immediately before MENTION_DEBOUNCE_S
            eng._pending_mention = '看看这个改动'
            eng._mention_since = time.monotonic()
            await eng.poll_tick()
            self.assertEqual(len(eng.codex.turns), 0)
            eng._mention_since = time.monotonic() - (companion.MENTION_DEBOUNCE_S + 0.1)
            await eng.poll_tick()
            await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
            self.assertEqual(len(eng.codex.turns), 1)
            self.assertIn('看看这个改动', eng.codex.turns[0][1])

    async def test_update_stream_uses_target_id_end_to_end(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        _use_tail_snap(self, eng)
        eng.session = {'id': 'c4', 'title': 'UpdateId', 'platform': 'Codex', 'bound': True}
        eng.active_model = 'codex-alpha'
        eng.tail.user_messages.append('继续核对')
        eng.store.apply('c4', 'turn-0', 'observe', companion.ParseResult(summary='旧判断', body='旧依据'), oid='op-7', origin='draft', source_track='draft')
        eng.codex = _FakeChannel(responses=[['UPDATE op-7: 改后判断\n\n', '新的真实依据']])
        await eng._run_observe(eng.session_gen, None, origin='draft', mode='draft', force=True)
        streams = [e for e in events if e['type'] == 'stream' and e['track'] == 'observe']
        self.assertTrue(len(streams) >= 2)
        stream_ids = {e['opinion_id'] for e in streams}
        self.assertEqual(len(stream_ids), 1)
        new_id = next(iter(stream_ids))
        self.assertNotEqual(new_id, 'op-7')
        self.assertTrue(streams[-1]['done'])
        # Immutable ledger: old op-7 stays untouched, new card has ref_id='op-7'
        self.assertEqual(eng.store._items['c4']['op-7']['summary'], '旧判断')
        new_rec = eng.store._items['c4'][new_id]
        self.assertEqual(new_rec['summary'], '改后判断')
        self.assertEqual(new_rec['ref_id'], 'op-7')

    async def test_model_focus_label_streams_and_persists_without_templates(self):
        self.assertFalse(hasattr(companion, '_derive_focus_label'))

        # 1. FOCUS + split SILENT -> zero stream leak, action=silent, focus preserved
        p1 = companion.StreamParser()
        s_out = ''.join(p1.feed(c) for c in ('FO', 'CUS: 核对跨屏落位\n', 'SIL', 'ENT'))
        t1, r1 = p1.finish()
        self.assertEqual(s_out + t1, '')
        self.assertEqual(r1.action, 'silent')
        self.assertEqual(r1.focus, '核对跨屏落位')

        # 2. FOCUS + split RETRACT -> zero stream leak, action=retract, target_id preserved
        p2 = companion.StreamParser()
        r_out = ''.join(p2.feed(c) for c in ('FOCUS: 主AI已自纠\n', 'RET', 'RACT op-9'))
        t2, r2 = p2.finish()
        self.assertEqual(r_out + t2, '')
        self.assertEqual(r2.action, 'retract')
        self.assertEqual(r2.target_id, 'op-9')
        self.assertEqual(r2.focus, '主AI已自纠')

        # 3. FOCUS + DIVERGE opinion -> FOCUS stripped from stream & body, stance/summary intact
        p3 = companion.StreamParser()
        o_out = ''.join(p3.feed(c) for c in ('FOCUS: 核对支付重试\n', 'DIVERGE: 幂等键变了\n\n', '原因说明'))
        t3, r3 = p3.finish()
        self.assertEqual(p3.focus, '核对支付重试')
        self.assertNotIn('FOCUS:', o_out + t3)
        self.assertEqual(r3.stance, 'diverge')
        self.assertEqual(r3.summary, '幂等键变了')
        self.assertEqual(r3.body, '原因说明')
        self.assertEqual(r3.focus, '核对支付重试')

        # 4. Legacy output without FOCUS still emits short Chinese immediately
        p4 = companion.StreamParser()
        self.assertEqual(p4.feed('先别删旧表'), '先别删旧表')
        t4, r4 = p4.finish()
        self.assertEqual(r4.summary, '先别删旧表')
        self.assertEqual(r4.focus, '')

        # 4b. FOCUS-only line (no trailing SILENT) resolves cleanly to silent without leaking empty opinion
        p4b = companion.StreamParser()
        fo_out = p4b.feed('FOCUS: 这个停顿也许刚刚好。')
        t4b, r4b = p4b.finish()
        self.assertEqual(fo_out + t4b, '')
        self.assertEqual(r4b.action, 'silent')
        self.assertEqual(r4b.focus, '这个停顿也许刚刚好')

        # 4c. Old NEED_READ text protocol is retired (replaced by native MCP tools)
        p4c = companion.StreamParser()
        nr_out = ''.join(p4c.feed(c) for c in ('FOCUS: 我还拿不准，断线前写的那句话能不能找回来。\n', 'SILENT'))
        t4c, r4c = p4c.finish()
        self.assertEqual(nr_out + t4c, '')
        self.assertEqual(r4c.action, 'silent')
        self.assertEqual(r4c.focus, '我还拿不准，断线前写的那句话能不能找回来')

        # 5. End-to-end _run_observe streams focus_label live and never overwrites it with templates
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        _use_tail_snap(self, eng)
        slot = companion.SessionSlot(
            session_id='sf', platform='Codex', title='S', cwd=None, model='codex-alpha', profile='.codex',
        )
        slot.tail.user_messages.append('查一下采纳')
        eng.slots['sf'] = slot
        eng.session = {'id': 'sf', 'title': 'S', 'platform': 'Codex', 'bound': True}

        class FakeCh:
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                return 'tid-f'
            async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                on_delta('FOCUS: 查 AGY 标题和采纳焦点\n')
                on_delta('SILENT')
                return {}

        eng.codex_channels['.codex'] = FakeCh()
        # AI-only main track must NOT overwrite user-facing UI focus_label
        await eng._run_observe(slot.session_gen, '', slot=slot, origin='main')
        self.assertEqual(eng.snapshot_state()['status']['focus_label'], '')
        # User-facing draft track streams and persists focus_label cleanly
        await eng._run_observe(slot.session_gen, '', slot=slot, origin='draft', mode='draft', force=True)
        self.assertEqual(eng.snapshot_state()['status']['focus_label'], '查 AGY 标题和采纳焦点')
        focus_states = [e['status']['focus_label'] for e in events if e.get('type') == 'state']
        self.assertIn('查 AGY 标题和采纳焦点', focus_states)

    async def test_nudge_prefix_and_original_effort_and_unrestricted_nudge(self):
        # Parser handles UPDATE + NUDGE + RISK combinations with zero prefix flicker
        p = companion.StreamParser()
        out = p.feed('UPDATE op-9: NUDGE: 发现未核实前提\n\n') + p.feed('具体命令退出码为 1')
        tail, res = p.finish()
        self.assertEqual(res.target_id, 'op-9')
        self.assertTrue(res.nudge)
        self.assertNotIn('NUDGE:', out + tail)
        self.assertNotIn('UPDATE', out + tail)

        # Observe track uses full original effort (low_effort=False) and nudges without edit or Chinese keywords
        with tempfile.TemporaryDirectory() as td:
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td))
            _use_tail_snap(self, eng)
            eng.session = {'id': 'c5', 'title': 'FullEffort', 'platform': 'Codex', 'bound': True}
            eng.active_model = 'codex-alpha'
            eng.tail.user_messages.append('帮我清理 Redis')
            eng.tail.in_progress = True
            eng.tail.last_edit_idx = -1  # no file edit!
            eng.tail.image_items.append({'kind': 'data_url', 'ref': 'data:image/png;base64,AAAA', 'mime': 'image/png', 'desc': '截图'})
            eng.codex = _FakeChannel(responses=[['NUDGE: 该命令会清空共享缓存\n\n', 'redis-cli FLUSHALL 影响生产']])
            await eng._run_observe(eng.session_gen, None)
            low_effort, force_low, imgs = eng.codex.last_effort_flags
            self.assertFalse(low_effort)
            self.assertEqual(len(imgs), 0)
            self.assertIn('截图', eng.codex.turns[0][1])
            nudge_file = Path(td) / 'codex.c5.json'
            self.assertTrue(nudge_file.is_file())
            nudge_data = json.loads(nudge_file.read_text(encoding='utf-8'))
            self.assertEqual(len(nudge_data['items']), 1)
            self.assertEqual(nudge_data['items'][0]['level'], 'soft')
            self.assertIn('共享缓存', nudge_data['items'][0]['summary'])

    async def test_channel_image_encode_and_text_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / 'test.png'
            img.write_bytes(b'\x89PNG\r\n\x1a\n1234')
            enc = channels._image_to_data_url({'kind': 'local_file', 'ref': str(img), 'mime': 'image/png'})
            self.assertIsNotNone(enc)
            self.assertEqual(enc[0], 'image/png')
            self.assertTrue(enc[2].startswith('data:image/png;base64,'))

            # Verify CodexChannel falls back to text-only if image payload is rejected
            ch = channels.CodexChannel()
            calls = []
            async def fake_call(method, **params):
                calls.append((method, params))
                if len(calls) == 1:
                    raise RuntimeError('unsupported image input')
                # Simulate turn completion immediately
                ch._events['tid-1'].put_nowait(('turn/completed', {'turn': {'status': 'completed'}}))
                return {}
            ch._call = fake_call
            await ch.run_turn('tid-1', 'codex-alpha', 'hello', lambda _: None, low_effort=False,
                              images=[{'kind': 'local_file', 'ref': str(img), 'mime': 'image/png'}])
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(calls[0][1]['input']), 2)
            self.assertEqual(len(calls[1][1]['input']), 1)
            self.assertNotIn('effort', calls[1][1])

    async def test_uncapped_multi_session_pool_and_shared_consensus(self):
        with tempfile.TemporaryDirectory() as td:
            log_a = Path(td) / 'a.jsonl'
            log_b = Path(td) / 'b.jsonl'
            log_a.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '项目A需求'}]}}) + '\n', encoding='utf-8')
            log_b.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '项目B需求'}]}}) + '\n', encoding='utf-8')

            events = []
            gate_a = asyncio.Event()
            class _KeyedChannel(_FakeChannel):
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    self.turns.append((tid, text))
                    if '项目A需求' in text:
                        await gate_a.wait()
                        on_delta('项目A风险提醒\n\n细节A')
                    else:
                        on_delta('项目B建议\n\n细节B')
                    return {'sid': tid}
            ch_a = _KeyedChannel()
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
            _use_tail_snap(self, eng)
            eng.codex_channels['.codex'] = ch_a

            def fake_match(platform, title, profile):
                if title == 'SessionA':
                    return {'provider': 'Codex', 'id': 'sess-a', 'title': 'SessionA', 'path': str(log_a), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                if title == 'SessionB':
                    return {'provider': 'Codex', 'id': 'sess-b', 'title': 'SessionB', 'path': str(log_b), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                return None

            with mock.patch.object(companion.locator, 'match_live_thread', side_effect=fake_match):
                # Bind SessionA; starts in-flight observe blocked on gate_a
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': ''})
                await asyncio.sleep(0.02)
                slot_a = eng.slots['sess-a']
                self.assertTrue(slot_a.obs_running)
                task_a = next(iter(slot_a.obs_tasks.values()))
                # Switch foreground to SessionB while SessionA is still running
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionB', 'codex_profile': '.codex', 'text': ''})
                # SessionA MUST NOT be canceled or evicted
                self.assertFalse(task_a.cancelled())
                self.assertIn('sess-a', eng.slots)
                self.assertIn('sess-b', eng.slots)
                await _wait_obs(eng.slots['sess-b'])
                self.assertEqual(eng.store.list_sorted('sess-b')[0]['summary'], '项目B建议')
                events.clear()
                # Complete SessionA in background; UI must NOT receive SessionA stream while viewing SessionB
                gate_a.set()
                await task_a
                self.assertEqual([e for e in events if e['type'] == 'stream'], [])
                self.assertEqual(len(eng.store.list_sorted('sess-a')), 2)
                self.assertEqual({o['audience'] for o in eng.store.list_sorted('sess-a')}, {'ai'})
                self.assertTrue(all(o['summary'] == '项目A风险提醒' for o in eng.store.list_sorted('sess-a')))
                # Switch back to SessionA: internal AI cards remain preserved in store (hidden from user-facing UI)
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': ''})
                self.assertIs(eng._slot(), slot_a)
                self.assertTrue(any(tr.tid for tr in eng._slot().route_tracks.values()))
                self.assertGreater(eng.tail.offset, 0)
                st_a = eng.snapshot_state()
                self.assertEqual(st_a['opinions'], [])
                self.assertEqual(eng.store.list_sorted('sess-a')[0]['summary'], '项目A风险提醒')

    def test_stream_parser_short_chinese_zero_delay(self):
        parser = companion.StreamParser()
        emitted = ''
        for chunk in ('幂等', '键变', '了！'):
            emitted += parser.feed(chunk)
        # Short 6-char Chinese opinion must stream out before finish()
        self.assertEqual(emitted, '幂等键变了！')
        tail, res = parser.finish()
        self.assertEqual(tail, '')
        self.assertEqual(res.summary, '幂等键变了！')
        self.assertEqual(res.stance, 'aligned')

    def test_stream_parser_split_marker_zero_flicker(self):
        parser = companion.StreamParser()
        chunks = [
            '核心结论\n\n依据说明',
            '\n--',
            '-QUO',
            'TE---\n原文一句',
            '\n---APP',
            'END---\n追加到草稿',
        ]
        streamed = ''.join(parser.feed(c) for c in chunks)
        tail, res = parser.finish()
        visible = streamed + tail
        self.assertNotIn('---QUOTE---', visible)
        self.assertNotIn('---APPEND---', visible)
        self.assertEqual(res.quotes, ['原文一句'])
        self.assertEqual(res.suggested_append, '追加到草稿')

    def test_stream_parser_diverge_and_combo_prefixes(self):
        cases = [
            ('DIVERGE: 反例说明', 'normal', 'diverge', None, '反例说明'),
            ('RISK: DIVERGE: 高危分歧', 'risk', 'diverge', None, '高危分歧'),
            ('UPDATE op1: DIVERGE: 换条路看', 'normal', 'diverge', 'op1', '换条路看'),
        ]
        for raw, prio, stance, tid, summary in cases:
            p = companion.StreamParser()
            out = p.feed(raw + '\n\n展开')
            tail, res = p.finish()
            self.assertEqual(res.priority, prio)
            self.assertEqual(res.stance, stance)
            self.assertEqual(res.target_id, tid)
            self.assertEqual(res.summary, summary)
            self.assertTrue((out + tail).startswith(summary))

    def test_handle_adopt_stale_expected_text_rejected(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        eng.session = {'id': 's1', 'title': 'T', 'platform': 'Codex', 'bound': True}
        rec = eng.store.apply(
            's1', 't1', 'observe',
            companion.ParseResult(action='opinion', summary='观点', suggested_append='新版建议内容'),
            oid='op1',
        )
        # Wrong expected_text must be rejected with stale_opinion
        events.clear()
        eng.handle_adopt({'opinion_id': 'op1', 'mode': 'append', 'expected_text': '旧版建议内容'})
        self.assertEqual([e for e in events if e['type'] == 'exec_adopt'], [])
        receipt = next(e for e in events if e['type'] == 'receipt')
        self.assertFalse(receipt['ok'])
        self.assertEqual(receipt.get('reason'), 'stale_opinion')

        # Wrong expected_revision must be rejected
        events.clear()
        eng.handle_adopt({'opinion_id': 'op1', 'mode': 'append', 'expected_revision': 'deadbeef'})
        self.assertEqual([e for e in events if e['type'] == 'exec_adopt'], [])
        receipt2 = next(e for e in events if e['type'] == 'receipt')
        self.assertEqual(receipt2.get('reason'), 'stale_opinion')

        # Matching expected_text & revision must emit exec_adopt
        events.clear()
        eng.handle_adopt({
            'opinion_id': 'op1', 'mode': 'append',
            'expected_text': '新版建议内容', 'expected_revision': rec['revision'],
        })
        execs = [e for e in events if e['type'] == 'exec_adopt']
        self.assertEqual(len(execs), 1)
        self.assertEqual(execs[0]['text'], '新版建议内容')

    async def test_retract_vs_dismiss_vs_switch_last_event(self):
        with tempfile.TemporaryDirectory() as td:
            log_a = Path(td) / 'a.jsonl'
            log_b = Path(td) / 'b.jsonl'
            log_a.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '问题A'}]}}, ensure_ascii=False) + '\n', encoding='utf-8')
            log_b.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '问题B'}]}}, ensure_ascii=False) + '\n', encoding='utf-8')

            class FakeCodex:
                def __init__(self):
                    self.replies = ['DIVERGE: 旧提醒\n\n原因', 'SILENT', 'RETRACT op-init', 'SILENT']
                async def open_thread(self, model, instructions='', *, effort=None, ctx_key=''):
                    return 'tid-1'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    r = self.replies.pop(0)
                    on_delta(r)
                    return r

            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
            _use_tail_snap(self, eng)
            eng.codex_channels['.codex'] = FakeCodex()

            def fake_match(platform, title, profile):
                if title == 'A':
                    return {'provider': 'Codex', 'id': 'sa', 'title': 'A', 'path': str(log_a), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                if title == 'B':
                    return {'provider': 'Codex', 'id': 'sb', 'title': 'B', 'path': str(log_b), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                return None

            with mock.patch.object(companion.locator, 'match_live_thread', side_effect=fake_match):
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': ''})
                await _wait_obs(eng.slots['sa'])
                # Inject a known opinion id and retract it
                eng.store.apply('sa', 't1', 'observe', companion.ParseResult(action='opinion', summary='旧观点'), oid='op-init', source_track='draft')
                eng.slots['sa'].last_editor_text = '触发复核'
                await eng._run_observe(eng.slots['sa'].session_gen, '触发复核', slot=eng.slots['sa'])
                self.assertEqual(eng.snapshot_state()['last_event']['kind'], 'retracted')
                self.assertEqual(eng.snapshot_state()['last_event']['reason'], 'unspecified')

                # Dismiss records user_dismissed
                eng.store.apply('sa', 't1', 'observe', companion.ParseResult(action='opinion', summary='要忽略的'), oid='op-dis')
                eng.handle_control({'dismiss_opinion_id': 'op-dis'})
                self.assertEqual(eng.snapshot_state()['last_event']['kind'], 'dismissed')
                self.assertEqual(eng.snapshot_state()['last_event']['reason'], 'user_dismissed')

                # Switching session to B must NOT fabricate a retracted event for B
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'B', 'codex_profile': '.codex', 'text': ''})
                await _wait_obs(eng.slots['sb'])
                self.assertIsNone(eng.snapshot_state()['last_event'])

    def test_background_risk_and_window_fleet(self) -> None:
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        sa = companion.SessionSlot(session_id='sa', platform='Codex', title='A')
        sb = companion.SessionSlot(session_id='sb', platform='Codex', title='B')
        eng.slots['sa'] = sa
        eng.slots['sb'] = sb
        eng.session = {'id': 'sb', 'title': 'B', 'platform': 'Codex', 'bound': True}
        st0 = eng.snapshot_state()
        self.assertNotIn('ghost_eligible', st0['status'])
        self.assertFalse(st0['status']['background_risk'])
        self.assertIn('cli_paths', st0['status']['model_config'])
        self.assertIn('agy_accounts_root', st0['status']['model_config'])
        for info in st0['status']['model_config']['account_pools']['Codex']['account_info'].values():
            self.assertIn('short_label', info)

        # Distinguish main AI running (tail.in_progress) from SecondLook thinking (active_ops > 0).
        sa.active_ops = 1
        sa.tail.in_progress = False
        fleet_sl = {w['session_id']: w for w in eng.snapshot_state()['status']['window_fleet']}
        self.assertFalse(fleet_sl['sa']['main_running'])
        self.assertTrue(fleet_sl['sa']['sl_thinking'])
        self.assertEqual(fleet_sl['sa']['state'], 'idle')

        sa.tail.in_progress = True
        fleet_run = {w['session_id']: w for w in eng.snapshot_state()['status']['window_fleet']}
        self.assertTrue(fleet_run['sa']['main_running'])
        self.assertEqual(fleet_run['sa']['state'], 'running')

        sa.tail.tool_events = [
            {'name': 'run_command', 'exit': 1},
            {'name': 'read_file', 'exit': 0},
            {'name': 'run_command', 'exit': 1},
        ]
        sa.tail._turn_tool_start = 0
        fleet_err = {w['session_id']: w for w in eng.snapshot_state()['status']['window_fleet']}
        self.assertTrue(fleet_err['sa']['has_error'])
        self.assertEqual(fleet_err['sa']['consec_errors'], 2)
        self.assertEqual(fleet_err['sa']['state'], 'error')

        # A completed non-readonly edit tool with exit=None breaks consecutive error streak.
        sa.tail.tool_events.append({'name': 'edit_file', 'exit': None})
        fleet_after_edit = {w['session_id']: w for w in eng.snapshot_state()['status']['window_fleet']}
        self.assertEqual(fleet_after_edit['sa']['consec_errors'], 0)
        self.assertFalse(fleet_after_edit['sa']['has_error'])
        self.assertEqual(fleet_after_edit['sa']['state'], 'running')

        # Old historical risk (already seen, prior turn) must NOT pin background slot to 'risk'.
        old_rec = eng.store.apply(
            'sa', 't0', 'observe',
            companion.ParseResult(action='opinion', priority='risk', summary='旧风险', body='旧详情'),
            oid='op-old-risk',
        )
        eng._seen_risks.add(('sa', 'op-old-risk', old_rec['revision']))
        sa.tail.turn_id = 't2'
        sa.tail.tool_events = []
        fleet_hist = {w['session_id']: w for w in eng.snapshot_state()['status']['window_fleet']}
        self.assertEqual(fleet_hist['sa']['risk_count'], 0)
        self.assertEqual(fleet_hist['sa']['state'], 'running')
        sa.tail.turn_id = 't1'

        # AI-only background risk must NOT appear in user-facing background_risk / window_fleet
        eng.store.apply(
            'sa', 't1', 'observe',
            companion.ParseResult(action='opinion', priority='risk', summary='内部AI风险', body='仅后台可见'),
            oid='op-ai-risk',
            origin='main',
            source_track='realtime',
            audience='ai',
        )
        self.assertFalse(eng.snapshot_state()['status']['background_risk'])

        # Cross-track deny attaches shallow-copied 'denies' without mutating store record in place.
        rec = eng.store.apply(
            'sa', 't1', 'observe',
            companion.ParseResult(action='opinion', priority='risk', summary='**`ReadWindowTitleFallback`** 没生效', body='## 为什么这句草稿发出去容易再打一轮空转\n\n为什么容易空转\n\n支付端已扣款一次。详细日志如下。', suggested_append='同时确认幂等键。'),
            oid='op-risk',
            origin='draft',
            source_track='draft',
        )
        eng.store.retract('sa', 'op-risk', source_track='handin', reason='已在别处兜底', turn_id='t1')
        self.assertNotIn('denies', eng.store._items['sa']['op-risk'])
        sorted_sa = eng.store.list_sorted('sa')
        op_risk_card = next(c for c in sorted_sa if c['opinion_id'] == 'op-risk')
        self.assertEqual(len(op_risk_card['denies']), 1)
        self.assertEqual(op_risk_card['denies'][0]['source_track'], 'handin')
        self.assertEqual(op_risk_card['denies'][0]['reason'], '已在别处兜底')
        self.assertNotIn('denies', eng.store._items['sa']['op-risk'])

        self.assertEqual(rec['summary'], 'ReadWindowTitleFallback 没生效')
        self.assertEqual(rec['lead'], '支付端已扣款一次。')
        long_first = '这轮回复补上了紫点解释、光标边界和孤儿进程清理，但如果不把未澄清的旧矛盾和未展示的校验边界交代清楚，用户仍可能把局部结果当成全局已完成。'
        self.assertGreater(len(long_first), 60)
        self.assertEqual(companion._split_lead_and_body(long_first + '后续细节。')[0], long_first)
        self.assertTrue(eng.snapshot_state()['status']['background_risk'])

        # Switching to A marks risk as seen; switching back to B clears background_risk.
        eng.session = {'id': 'sa', 'title': 'A', 'platform': 'Codex', 'bound': True}
        self.assertFalse(eng.snapshot_state()['status']['background_risk'])
        eng.session = {'id': 'sb', 'title': 'B', 'platform': 'Codex', 'bound': True}
        self.assertFalse(eng.snapshot_state()['status']['background_risk'])

        # Opinion adopt never mutates inline text (coerces 'inline' to newline-separated 'append'); stale revision still rejected
        eng.session = {'id': 'sa', 'title': 'A', 'platform': 'Codex', 'bound': True}
        events.clear()
        eng.handle_adopt({'opinion_id': 'op-risk', 'mode': 'inline', 'expected_text': '同时确认幂等键。', 'expected_revision': 'wrong-rev'})
        self.assertEqual(events[0]['reason'], 'stale_opinion')
        events.clear()
        eng.handle_adopt({'opinion_id': 'op-risk', 'mode': 'inline', 'expected_text': '同时确认幂等键。', 'expected_revision': rec['revision']})
        self.assertEqual(events[0]['type'], 'exec_adopt')
        self.assertEqual(events[0]['mode'], 'append')
        self.assertEqual(events[0]['source'], 'opinion')

    async def test_poll_tick_emits_on_background_fleet_change(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        sa = companion.SessionSlot(session_id='sa', platform='Codex', title='A')
        sb = companion.SessionSlot(session_id='sb', platform='Codex', title='B')
        eng.slots['sa'] = sa
        eng.slots['sb'] = sb
        eng.session = {'id': 'sb', 'title': 'B', 'platform': 'Codex', 'bound': True}
        eng.snapshot_state()
        events.clear()
        # Mutating background slot's main_running triggers a zero-LLM state push in poll_tick.
        sa.tail.in_progress = True
        await eng.poll_tick()
        state_evs = [e for e in events if e.get('type') == 'state']
        self.assertEqual(len(state_evs), 1)
        fleet = {w['session_id']: w for w in state_evs[0]['status']['window_fleet']}
        self.assertEqual(fleet['sa']['state'], 'running')
        self.assertTrue(fleet['sa']['main_running'])

    async def test_mention_prefix_end_to_end_controls(self):
        with tempfile.TemporaryDirectory() as td:
            log_a = Path(td) / 'a.jsonl'
            log_b = Path(td) / 'b.jsonl'
            log_a.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始化A'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            log_b.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始化B'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )

            def make_match():
                def fake_match(platform, title, profile):
                    if title == 'SessionA':
                        return {'provider': 'Codex', 'id': 'sa', 'title': 'SessionA', 'path': str(log_a), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                    if title == 'SessionB':
                        return {'provider': 'Codex', 'id': 'sb', 'title': 'SessionB', 'path': str(log_b), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                    return None
                return fake_match

            async def setup_engine():
                eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(_TEST_NUDGE_DIR.name))
                eng.codex_channels['.codex'] = _FakeChannel(responses=[['SILENT'], ['已收到']])
                ask_calls = []

                async def spy_ask(msg):
                    ask_calls.append(msg)

                eng.handle_ask = spy_ask
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': ''})
                await _wait_obs(eng.slots['sa'])
                eng.slots['sa'].obs_dirty = False
                eng.slots['sa'].editor_dirty = False
                return eng, ask_calls

            now = [100.0]

            class _FakeTime:
                @staticmethod
                def monotonic():
                    return now[0]

                @staticmethod
                def time():
                    return time.time()

                @staticmethod
                def perf_counter():
                    return time.perf_counter()

            with mock.patch.object(companion.locator, 'match_live_thread', side_effect=make_match()), \
                 mock.patch.object(companion, 'time', _FakeTime):

                # 1. Non-mention sentences starting with 另想/@另想: 0 asks, draft continues updating
                for text in ('另想V2最近有点慢', '另想的窗口挡住了按钮', '@另想V2测试'):
                    now[0] += 10.0
                    eng, ask_calls = await setup_engine()
                    await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': text})
                    slot = eng.slots['sa']
                    self.assertEqual(slot.last_editor_text, text, f'draft not updated for {text!r}')
                    self.assertFalse(slot.obs_dirty, f'obs_dirty should stay False when auto draft review is disabled for {text!r}')
                    self.assertFalse(slot.editor_dirty, f'editor_dirty should stay False for {text!r}')
                    now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                    await eng.poll_tick()
                    await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                    await _wait_obs(slot)
                    self.assertEqual(len(ask_calls), 0, f'unexpected ask for {text!r}')

                # 2. Valid mentions: wait for debounce, trigger exactly once with clean body, no repeat on same text
                valid_cases = [
                    ('另想，这个方案有什么盲点？', '这个方案有什么盲点？'),
                    ('@另想 这个方案有什么盲点？', '这个方案有什么盲点？'),
                    ('@另想，帮我核对一下', '帮我核对一下'),
                    ('＠另想：帮我看看', '帮我看看'),
                ]
                for raw, expected_body in valid_cases:
                    now[0] += 10.0
                    eng, ask_calls = await setup_engine()
                    await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': raw})
                    # Before debounce elapses: 0 calls
                    now[0] += companion.MENTION_DEBOUNCE_S - 0.2
                    await eng.poll_tick()
                    await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                    self.assertEqual(len(ask_calls), 0, f'fired early for {raw!r}')
                    # After debounce elapses: exactly 1 call with stripped body
                    now[0] += 0.5
                    await eng.poll_tick()
                    await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                    self.assertEqual(len(ask_calls), 1, f'expected 1 ask for {raw!r}')
                    self.assertEqual(ask_calls[0]['prompt'], expected_body)
                    self.assertNotIn('另想', ask_calls[0]['prompt'])
                    # Same text repeated without clearing: must NOT re-trigger
                    await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': raw})
                    now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                    await eng.poll_tick()
                    await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                    self.assertEqual(len(ask_calls), 1, f'repeated ask for {raw!r}')

                # 3. Bare mentions / separator-only / empty body: 0 asks
                for empty_case in ('另想', '另想，', '另想：　', '@另想', '@另想，', '@@另想，测试', '@ 另想，测试'):
                    now[0] += 10.0
                    eng, ask_calls = await setup_engine()
                    await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': empty_case})
                    now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                    await eng.poll_tick()
                    await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                    self.assertEqual(len(ask_calls), 0, f'unexpected ask for {empty_case!r}')

                # 4a. IME composing blocks trigger even after debounce
                now[0] += 10.0
                eng, ask_calls = await setup_engine()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': '另想，还在组词', 'ime_composing': True})
                now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                await eng.poll_tick()
                await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                self.assertEqual(len(ask_calls), 0)

                # 4b. Removing mention before debounce cancels trigger and updates draft
                now[0] += 10.0
                eng, ask_calls = await setup_engine()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': '另想，差点发出去'})
                now[0] += companion.MENTION_DEBOUNCE_S - 0.3
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': '差点发出去'})
                self.assertEqual(eng.slots['sa'].last_editor_text, '差点发出去')
                self.assertFalse(eng.slots['sa'].obs_dirty)
                self.assertFalse(eng.slots['sa'].editor_dirty)
                now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                await eng.poll_tick()
                await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                await _wait_obs(eng.slots['sa'])
                self.assertEqual(len(ask_calls), 0)

                # 4c. Switching session before debounce cancels pending mention
                now[0] += 10.0
                eng, ask_calls = await setup_engine()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionA', 'codex_profile': '.codex', 'text': '另想，旧会话问题'})
                now[0] += companion.MENTION_DEBOUNCE_S - 0.3
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'SessionB', 'codex_profile': '.codex', 'text': ''})
                now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                await eng.poll_tick()
                await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                await _wait_obs(eng.slots['sb'])
                self.assertEqual(len(ask_calls), 0)

    async def test_mention_active_lifecycle_and_source_meta(self):
        self.assertIn('SILENT', companion.OBSERVE_CONTRACT)
        self.assertNotIn('NEED_READ', companion.OBSERVE_CONTRACT)

        # Unbound handle_ask still attaches prompt and source metadata
        ev0 = []
        eng0 = companion.CompanionEngine(ev0.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        _use_tail_snap(self, eng0)
        await eng0.handle_ask({'prompt': '未绑提问', 'angle': 'free', 'thread_id': 'tu', 'source': 'mention'})
        msg0 = eng0.snapshot_state()['discussions'][0]['messages'][1]
        self.assertEqual(msg0['prompt'], '未绑提问')
        self.assertEqual(msg0['source'], 'mention')

        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'a.jsonl'
            log_b = Path(td) / 'b.jsonl'
            log.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始化'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            log_b.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始化B'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
            _use_tail_snap(self, eng)
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['SILENT'], ['SILENT'], ['边界核对结论'], ['SILENT']])
            now = [200.0]

            class _FakeTime:
                @staticmethod
                def monotonic():
                    return now[0]

                @staticmethod
                def time():
                    return time.time()

                @staticmethod
                def perf_counter():
                    return time.perf_counter()

            def fake_match(platform, title, profile):
                if title == 'A':
                    return {'provider': 'Codex', 'id': 'sa', 'title': 'A', 'path': str(log), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                if title == 'B':
                    return {'provider': 'Codex', 'id': 'sb', 'title': 'B', 'path': str(log_b), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                return None

            with mock.patch.object(companion.locator, 'match_live_thread', side_effect=fake_match), \
                 mock.patch.object(companion, 'time', _FakeTime):
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': ''})
                await _wait_obs(eng.slots['sa'])
                events.clear()

                # Enter mention mode -> immediate state push with mention_active=True and no draft text leak
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': '@另想，帮看看'})
                states = [e for e in events if e.get('type') == 'state']
                self.assertTrue(states)
                self.assertTrue(states[-1]['status']['mention_active'])
                self.assertNotIn('帮看看', json.dumps(states[-1], ensure_ascii=False))

                # Revert to normal draft -> immediate state push with mention_active=False and no draft leak
                events.clear()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': '普通后续草稿'})
                states = [e for e in events if e.get('type') == 'state']
                self.assertTrue(states)
                self.assertFalse(states[-1]['status']['mention_active'])
                self.assertNotIn('普通后续草稿', json.dumps(states[-1], ensure_ascii=False))

                # Enter mention again, debounce fires handle_ask with source='mention' and prompt saved on assistant msg
                events.clear()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': '@另想，这个边界怎么看'})
                self.assertTrue(eng.slots['sa'].mention_active)
                now[0] += companion.MENTION_DEBOUNCE_S + 0.5
                await eng.poll_tick()
                await asyncio.gather(*list(eng._bg_tasks), return_exceptions=True)
                disc_threads = eng.snapshot_state()['discussions']
                self.assertEqual(len(disc_threads), 1)
                assistant_msg = disc_threads[0]['messages'][1]
                self.assertEqual(assistant_msg['content'], '边界核对结论')
                self.assertEqual(assistant_msg['prompt'], '这个边界怎么看')
                self.assertEqual(assistant_msg['source'], 'mention')

                # Clear text -> mention_active returns to False and emits state
                events.clear()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': ''})
                states = [e for e in events if e.get('type') == 'state']
                self.assertTrue(states)
                self.assertFalse(states[-1]['status']['mention_active'])

                # A(mention) -> B -> A(empty draft) must reset prev_slot.mention_active and emit False on switch back to A
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': '@另想，切走前正在追问'})
                self.assertTrue(eng.slots['sa'].mention_active)
                events.clear()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'B', 'codex_profile': '.codex', 'text': ''})
                await _wait_obs(eng.slots['sb'])
                self.assertFalse(eng.slots['sa'].mention_active)
                events.clear()
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'A', 'codex_profile': '.codex', 'text': ''})
                states = [e for e in events if e.get('type') == 'state']
                self.assertTrue(states)
                self.assertFalse(states[0]['status']['mention_active'])
                self.assertFalse(eng.slots['sa'].mention_active)

    async def test_background_risks_brief_and_fingerprint(self):
        events = []
        eng = companion.CompanionEngine(events.append, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        _use_tail_snap(self, eng)
        eng.slots['sa'] = companion.SessionSlot(session_id='sa', platform='Codex', title='后台会话A', model='codex-alpha', profile='.codex')
        eng.slots['sb'] = companion.SessionSlot(session_id='sb', platform='Codex', title='前台会话B', model='codex-alpha', profile='.codex')
        eng.session = {'id': 'sb', 'title': '前台会话B', 'platform': 'Codex', 'bound': True}

        r1 = eng.store.apply(
            'sa', 't1', 'observe',
            companion.ParseResult(action='opinion', priority='risk', summary='第一条高危', body='敏感正文绝不外传'),
            oid='op-r1',
            origin='draft',
            source_track='draft',
        )
        r1['updated_at'] = 10.0
        st1 = eng.snapshot_state()
        self.assertTrue(st1['status']['background_risk'])
        briefs = st1['status']['background_risks']
        self.assertEqual(len(briefs), 1)
        self.assertEqual(briefs[0], {'session_id': 'sa', 'title': '后台会话A', 'opinion_id': 'op-r1', 'summary': '第一条高危'})
        self.assertNotIn('body', briefs[0])
        self.assertNotIn('敏感正文绝不外传', json.dumps(briefs, ensure_ascii=False))
        sig_before = eng._last_emitted_bg_sig

        # Same background session gets a 2nd risk in the same turn via background _run_observe -> fingerprint changes and pushes state
        eng.slots['sa'].tail.turn_id = 't1'
        eng.slots['sa'].tail.user_messages.append('触发第二条高危')
        eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 第二条高危\n\n详情2']])
        events.clear()
        await eng._run_observe(eng.slots['sa'].session_gen, None, slot=eng.slots['sa'], origin='draft', mode='draft', force=True)
        self.assertNotEqual(eng._background_risk_sig('sb'), sig_before)
        pushed_states = [e for e in events if e.get('type') == 'state']
        self.assertTrue(pushed_states, 'background 2nd risk must emit updated state')
        self.assertEqual(len(pushed_states[-1]['status']['background_risks']), 2)
        self.assertEqual(pushed_states[-1]['status']['background_risks'][0]['summary'], '第二条高危')

        # Capped at 5 items sorted by updated_at desc
        base_ts = time.time() + 100.0
        for i in range(3, 8):
            rec = eng.store.apply(
                'sa', 't1', 'observe',
                companion.ParseResult(action='opinion', priority='risk', summary=f'高危{i}', body=f'正文{i}'),
                oid=f'op-r{i}',
                origin='draft',
                source_track='draft',
            )
            rec['updated_at'] = base_ts + i
        st_cap = eng.snapshot_state()
        self.assertEqual(len(st_cap['status']['background_risks']), 5)
        self.assertEqual([x['opinion_id'] for x in st_cap['status']['background_risks']], ['op-r7', 'op-r6', 'op-r5', 'op-r4', 'op-r3'])

        # Switching into sa marks all risks seen; switching back to sb clears background_risk(s)
        eng.session = {'id': 'sa', 'title': '后台会话A', 'platform': 'Codex', 'bound': True}
        st_sa = eng.snapshot_state()
        self.assertFalse(st_sa['status']['background_risk'])
        self.assertEqual(st_sa['status']['background_risks'], [])
        eng.session = {'id': 'sb', 'title': '前台会话B', 'platform': 'Codex', 'bound': True}
        st_sb = eng.snapshot_state()
        self.assertFalse(st_sb['status']['background_risk'])
        self.assertEqual(st_sb['status']['background_risks'], [])

    async def test_tiered_nudge_main_active_retract_dismiss_and_turn_clear(self):
        import nudge_hook
        with tempfile.TemporaryDirectory() as td:
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td))
            _use_tail_snap(self, eng)
            eng.slots['sa'] = companion.SessionSlot(session_id='sa', platform='Codex', title='A', model='codex-alpha', profile='.codex')
            eng.session = {'id': 'sa', 'title': 'A', 'platform': 'Codex', 'bound': True}
            slot = eng.slots['sa']
            log = Path(td) / 'sa.jsonl'
            log.write_text(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't1'}}) + '\n', encoding='utf-8')
            slot.record_path = str(log)
            slot.tail.turn_id = 't1'
            slot.tail.user_messages.append('做个修改')

            # 1. Historical tool_events with in_progress=False run as handin (no normal mid-exec nudge; RISK becomes carry_over)
            slot.tail.tool_events.append({'name': 'shell', 'summary': 'echo hi', 'exit': 0})
            slot.tail.in_progress = False
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 旧轮不该拍肩\n\n原因']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            self.assertFalse((Path(td) / 'sa.json').exists())
            q_hi = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q_hi), 1)
            self.assertTrue(q_hi[0].get('carry_over'))
            nudge_hook.clear_session_nudges('sa', nudge_dir=td, platform='Codex')

            # 2a. Explicit draft-review observe (editor_text non-empty) must NOT trigger nudge (skipped_origin_draft)
            slot.tail.in_progress = True
            slot.last_editor_text = '未发草稿'
            slot.tail.user_messages.append('草稿轮')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 草稿建议不拍肩\n\n原因']])
            logged = []
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng._run_observe(slot.session_gen, '未发草稿', slot=slot)
            self.assertFalse((Path(td) / 'codex.sa.json').exists())
            nudge_ev = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'nudge_decision')
            self.assertEqual(nudge_ev['data']['result'], 'skipped_origin_draft')
            self.assertEqual(nudge_ev['data']['origin'], 'draft')

            # 2b. Residual draft in last_editor_text with main AI in_progress and editor_text=None MUST enqueue nudge
            slot.tail.user_messages.append('增量轮带遗留草稿')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 主AI执行风险\n\n证据']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            q_draft_ok = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))
            self.assertEqual(len(q_draft_ok['items']), 1)
            self.assertEqual(q_draft_ok['items'][0]['level'], 'hard')
            nudge_hook.clear_session_nudges('sa', nudge_dir=td, platform='Codex')

            # 3. Normal non-silent opinion when main_active=True enqueues as level='soft'
            slot.last_editor_text = ''
            slot.tail.user_messages.append('执行中1')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['普通提醒\n\n证据1']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            q_soft = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))
            self.assertEqual(len(q_soft['items']), 1)
            self.assertEqual(q_soft['items'][0]['level'], 'soft')
            soft_oid = q_soft['items'][0]['opinion_id']

            # 4. RISK opinion enqueues as level='hard'; normal NUDGE enqueues as level='soft'
            slot.tail.user_messages.append('执行中2')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 高危拦截\n\n证据2']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            q_both = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))
            self.assertEqual(len(q_both['items']), 2)
            hard_oid = q_both['items'][1]['opinion_id']
            self.assertEqual(q_both['items'][1]['level'], 'hard')

            # 4b. Routine NUDGE: (priority='normal') MUST stay level='soft'
            slot.tail.user_messages.append('执行中2b')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['NUDGE: 常规核查\n\n证据2b']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            q_three = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))
            self.assertEqual(len(q_three['items']), 3)
            self.assertEqual(q_three['items'][2]['level'], 'soft')
            nudge_soft_oid = q_three['items'][2]['opinion_id']

            # 5. dismiss_opinion_id removes corresponding item from disk queue
            eng.handle_control({'dismiss_opinion_id': soft_oid})
            eng.handle_control({'dismiss_opinion_id': nudge_soft_oid})
            q_after_dis = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))
            self.assertEqual([it['opinion_id'] for it in q_after_dis['items']], [hard_oid])

            # 6. RETRACT appends immutable deny record; original card stays in ledger and queued file carries deny annotation
            slot.tail.user_messages.append('执行中3')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[[f'RETRACT {hard_oid}']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            self.assertIn(hard_oid, eng.store._items['sa'])
            deny_recs = [r for r in eng.store._items['sa'].values() if r.get('kind') == 'deny' and r.get('ref_id') == hard_oid]
            self.assertEqual(len(deny_recs), 1)
            q_after_ret = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))['items']
            self.assertTrue(any(it.get('opinion_id') == hard_oid and it.get('kind') != 'deny' for it in q_after_ret))
            self.assertTrue(any(it.get('kind') == 'deny' and it.get('ref_id') == hard_oid for it in q_after_ret))

            # 7. New turn switch in poll_tick does NOT clear existing queued nudge file
            nudge_hook.write_nudge('sa', 't1', 'op-leftover', '旧轮遗留', 'ev', nudge_dir=td, level='hard', platform='Codex')
            slot.active_turn_id = 't1'
            slot.tail.turn_id = 't1'
            slot.last_stat = None
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't2'}}) + '\n')
            await eng.poll_tick()
            await _wait_obs(slot)
            q_t2 = json.loads((Path(td) / 'codex.sa.json').read_text(encoding='utf-8'))['items']
            self.assertTrue(any(it.get('opinion_id') == 'op-leftover' for it in q_t2))

            # 8. _tail_sig_for is restored to 7-tuple and TailState has no assistant_thinking
            import collector
            t_st = collector.TailState()
            self.assertFalse(hasattr(t_st, 'assistant_thinking'))
            self.assertEqual(len(companion.CompanionEngine._tail_sig_for(t_st)), 8)

    async def test_quiet_blocks_nudge_and_clears_pending_queue(self):
        import nudge_hook
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td))
            eng.slots['sq'] = companion.SessionSlot(session_id='sq', platform='Codex', title='Q', model='codex-alpha', profile='.codex')
            eng.session = {'id': 'sq', 'title': 'Q', 'platform': 'Codex', 'bound': True}
            # Enqueue pending note, then quiet=True must clear it immediately
            self.assertTrue(nudge_hook.write_nudge('sq', 't1', 'op-q1', '待发提醒', 'ev', nudge_dir=td, level='hard', platform='Codex'))
            self.assertTrue((Path(td) / 'codex.sq.json').exists())
            eng.handle_control({'quiet': True})
            self.assertTrue(eng.quiet)
            self.assertFalse((Path(td) / 'codex.sq.json').exists())
            # While quiet=True, maybe_nudge must return False and not write disk
            rec = {'opinion_id': 'op-q2', 'priority': 'risk', 'summary': '静默中不拍', 'body': 'ev'}
            self.assertFalse(eng.maybe_nudge('sq', 't1', rec, True, True, platform='Codex'))
            self.assertFalse((Path(td) / 'codex.sq.json').exists())
            # Turning quiet off restores normal maybe_nudge behavior
            eng.handle_control({'quiet': False})
            self.assertTrue(eng.maybe_nudge('sq', 't1', rec, True, True, platform='Codex'))
            self.assertTrue((Path(td) / 'codex.sq.json').exists())

    async def test_mention_active_with_empty_draft_blocks_nudge(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td))
            eng.slots['sm'] = companion.SessionSlot(session_id='sm', platform='Codex', title='M', model='codex-alpha', profile='.codex')
            eng.session = {'id': 'sm', 'title': 'M', 'platform': 'Codex', 'bound': True}
            slot = eng.slots['sm']
            slot.tail.in_progress = True
            slot.tail.user_messages.append('运行任务中')
            slot.last_editor_text = ''
            slot.mention_active = True
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 称呼另想时不该拍肩\n\n细节']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            self.assertFalse((Path(td) / 'sm.json').exists())

    async def test_stale_risk_demoted_and_stale_observe_pruned_across_turns(self):
        self.assertIn('Nano Coding — 实时工程质检员', companion.OBSERVE_CONTRACT)
        self.assertIn('破局搭档', companion.HANDIN_OBSERVE_CONTRACT)

        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            log = Path(td) / 'turn.jsonl'
            log.write_text(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't1'}}) + '\n', encoding='utf-8')
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            _use_tail_snap(self, eng)
            slot = companion.SessionSlot(session_id='st1', platform='Codex', title='TurnTest', model='codex-alpha', profile='.codex', record_path=str(log))
            eng.slots['st1'] = slot
            eng.session = {'id': 'st1', 'title': 'TurnTest', 'platform': 'Codex', 'bound': True}
            slot.tail.turn_id = 't1'
            slot.tail.in_progress = True
            slot.tail.user_messages.append('第1轮')

            # Seed a consult opinion from t1 (MUST survive cross-turn pruning)
            eng.store.apply('st1', 't1', 'consult', companion.ParseResult(action='opinion', priority='normal', summary='主动讨论结论', body='consult'), oid='op-consult')

            # Produce a t1 RISK opinion
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['RISK: 第1轮高危\n\n旧依据']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            self.assertEqual(next(o for o in eng.store.list_sorted('st1') if o['priority'] == 'risk')['summary'], '第1轮高危')
            self.assertTrue((nudge_dir / 'codex.st1.json').exists())

            # Switch to t2 via poll_tick -> original t1 RISK stays immutable in ledger (priority NOT mutated!)
            slot.active_turn_id = 't1'
            slot.last_stat = None
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't2'}}) + '\n')
            events.clear()
            await eng.poll_tick()
            pushed = [e for e in events if e.get('type') == 'state']
            self.assertTrue(pushed, 'poll_tick turn switch should emit state')
            old_risk = next(o for o in eng.store.list_sorted('st1') if o['summary'] == '第1轮高危')
            self.assertEqual(old_risk['priority'], 'risk')

            # Complete t2 with a normal observe opinion -> new t2 opinion ranks first, old t1 risk STILL intact in ledger
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['新轮普通观点\n\n新依据']])
            slot.tail.user_messages.append('第2轮')
            await eng._run_observe(slot.session_gen, None, slot=slot)
            ordered = eng.store.list_sorted('st1', current_turn_id='t2')
            self.assertEqual(ordered[0]['summary'], '新轮普通观点')
            self.assertTrue(any(o['summary'] == '第1轮高危' and o['priority'] == 'risk' for o in ordered))
            self.assertTrue(any(o['opinion_id'] == 'op-consult' for o in ordered))

            # Same-turn RISK still sorts above same-turn normal
            eng.store.apply('st1', 't2', 'observe', companion.ParseResult(action='opinion', priority='risk', summary='同轮高危', body='r'), oid='op-t2-risk')
            self.assertEqual(eng.store.list_sorted('st1', current_turn_id='t2')[0]['opinion_id'], 'op-t2-risk')

            # Simulate t3 returning SILENT -> prior-turn observe items stay intact in ledger (never pruned)
            slot.tail.turn_id = 't3'
            slot.tail.user_messages.append('第3轮')
            eng.codex_channels['.codex'] = _FakeChannel(responses=[['SILENT']])
            await eng._run_observe(slot.session_gen, None, slot=slot)
            remaining_ids = {o['opinion_id'] for o in eng.store.list_sorted('st1', current_turn_id='t3')}
            self.assertIn('op-consult', remaining_ids)
            self.assertIn('op-t2-risk', remaining_ids)

            # Observe error on t4 MUST NOT remove any existing opinions
            eng.store.apply('st1', 't3', 'observe', companion.ParseResult(action='opinion', priority='normal', summary='保留旧观点', body='keep'), oid='op-keep')
            slot.tail.turn_id = 't4'
            slot.tail.user_messages.append('第4轮')
            eng.codex_channels['.codex'] = _FakeChannel(fail_on=1)
            await eng._run_observe(slot.session_gen, None, slot=slot)
            remaining_after_err = {o['opinion_id'] for o in eng.store.list_sorted('st1', current_turn_id='t4')}
            self.assertIn('op-keep', remaining_after_err)
            self.assertIn('op-consult', remaining_after_err)

    async def test_origin_isolation_main_vs_draft_vs_consult(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            log = Path(td) / 'orig.jsonl'
            log.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始问题'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            events = []
            logged = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            _use_tail_snap(self, eng)
            class _OriginKeyedChannel(_FakeChannel):
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    self.turns.append((tid, text))
                    if '给建议' in text:
                        reply = '咨询结论\n\n咨询详情\n---APPEND---\n补到草稿'
                    elif '未发草稿ABC' in text:
                        reply = '草稿点评\n\n草稿依据'
                    elif '主AI新任务' in text and ('主AI执行中轻拍' in text or '跨轮提醒' in text):
                        reply = 'RISK: 主轨风险\n\n主轨依据'
                    else:
                        reply = 'SILENT'
                    on_delta(reply)
                    return {'sid': tid}

            ch = _OriginKeyedChannel()
            eng.codex_channels['.codex'] = ch
            fake_meta = {'provider': 'Codex', 'id': 'so1', 'title': 'Orig', 'path': str(log), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}

            with mock.patch.object(companion.locator, 'match_live_thread', return_value=fake_meta), \
                 mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'Orig', 'codex_profile': '.codex', 'text': ''})
                slot = eng.slots['so1']
                await _wait_obs(slot)

                # Typing draft MUST NOT auto-trigger draft observation
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'Orig', 'codex_profile': '.codex', 'text': '未发草稿ABC'})
                self.assertFalse(slot.editor_dirty)
                # Simulate explicit manual draft review trigger for origin isolation verification
                slot.editor_dirty = True
                eng._mark_dirty(slot)
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '主AI新任务'}]}}, ensure_ascii=False) + '\n')
                slot.dirty_since = time.monotonic() - (companion.MERGE_WINDOW_S + 0.2)
                logged.clear()

                # 1st poll_tick dispatches origin='main' ONLY (no draft in packet, nudge enqueued); draft runs concurrently on its own track
                await eng.poll_tick()
                self.assertTrue(slot.obs_dirty)
                self.assertTrue(slot.editor_dirty)
                self.assertFalse(slot.main_dirty)
                await _wait_obs(slot)
                main_pkts = [kw['data']['packet'] for a, kw in logged if a[2] == 'observe_start' and kw['data']['origin'] == 'main']
                self.assertTrue(main_pkts)
                main_pkt = main_pkts[-1]
                self.assertIn('主AI新任务', main_pkt)
                self.assertNotIn('未发草稿ABC', main_pkt)
                self.assertTrue((nudge_dir / 'codex.so1.json').exists())
                main_op = next(o for o in eng.store.list_sorted('so1') if o['summary'] == '主轨风险')
                self.assertEqual(main_op['origin'], 'main')
                self.assertTrue(any(a[2] == 'observe_start' and kw['data']['origin'] == 'main' for a, kw in logged))
                self.assertTrue(any(a[2] == 'observe_done' and kw['data']['origin'] == 'main' for a, kw in logged))
                self.assertTrue(any(a[2] == 'nudge_decision' and kw['data']['origin'] == 'main' and kw['data']['result'] == 'enqueued' for a, kw in logged))

                # 2nd poll_tick dispatches origin='draft' (contains draft text, skipped_origin_draft)
                nudge_hook.clear_session_nudges('so1', nudge_dir=nudge_dir)
                slot.dirty_since = time.monotonic() - (companion.MERGE_WINDOW_S + 0.2)
                logged.clear()
                await eng.poll_tick()
                await _wait_obs(slot)
                draft_pkts = [kw['data']['packet'] for a, kw in logged if a[2] == 'observe_start' and kw['data']['origin'] == 'draft']
                self.assertTrue(draft_pkts)
                draft_pkt = draft_pkts[-1]
                self.assertIn('未发草稿ABC', draft_pkt)
                self.assertFalse((nudge_dir / 'codex.so1.json').exists())
                draft_op = next(o for o in eng.store.list_sorted('so1') if o['summary'] == '草稿点评')
                self.assertEqual(draft_op['origin'], 'draft')
                self.assertTrue(any(a[2] == 'observe_start' and kw['data']['origin'] == 'draft' for a, kw in logged))
                self.assertTrue(any(a[2] == 'observe_done' and kw['data']['origin'] == 'draft' for a, kw in logged))
                self.assertTrue(any(a[2] == 'nudge_decision' and kw['data']['origin'] == 'draft' and kw['data']['result'] == 'skipped_origin_draft' for a, kw in logged))

                # Clearing draft sets editor_dirty=False (avoids useless empty draft observe)
                await eng.bind_snapshot({'platform': 'Codex', 'title': 'Orig', 'codex_profile': '.codex', 'text': ''})
                self.assertFalse(slot.editor_dirty)

                # Consult opinion carries origin='consult'
                await eng.handle_ask({'prompt': '给建议', 'angle': 'free', 'thread_id': 'th1', 'source': 'panel'})
                consult_op = next(o for o in eng.store.list_sorted('so1') if o['track'] == 'consult')
                self.assertEqual(consult_op['origin'], 'consult')

    async def test_nudge_sent_receipt_exact_match_and_edge_isolation(self):
        import nudge_hook
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td)
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            slot = companion.SessionSlot(session_id='ns1', platform='AGY', title='NS', model='model-alpha-high')
            eng.slots['ns1'] = slot
            eng.session = {'id': 'ns1', 'title': 'NS', 'platform': 'AGY', 'bound': True}
            slot.tail.turn_id = 'agy-1'
            slot.tail.in_progress = True

            # Seed main observe RISK, normal draft, consult, and another main observe
            main_rec = eng.store.apply('ns1', 'agy-1', 'observe', companion.ParseResult('opinion', None, 'risk', '主线风险', '依据1'), oid='op-main', origin='main')
            draft_rec = eng.store.apply('ns1', 'agy-1', 'observe', companion.ParseResult('opinion', None, 'normal', '草稿建议', '依据2'), oid='op-draft', origin='draft')
            consult_rec = eng.store.apply('ns1', 'agy-1', 'consult', companion.ParseResult('opinion', None, 'normal', '讨论建议', '依据3'), oid='op-cons', origin='consult')
            eng.store.apply('ns1', 'agy-1', 'observe', companion.ParseResult('opinion', None, 'normal', '另一条', '依据4'), oid='op-other', origin='main')
            orig_rev = main_rec['revision']
            orig_ts = main_rec['updated_at']
            last_ev = {'kind': 'opinion', 'opinion_id': 'op-main', 'ts': orig_ts}
            slot.last_event = dict(last_ev)

            # Enqueue via maybe_nudge and confirm queue carries revision & platform
            self.assertTrue(eng.maybe_nudge('ns1', 'agy-1', main_rec, True, True, origin='main', platform='AGY'))
            q_data = json.loads((nudge_dir / 'agy.ns1.json').read_text(encoding='utf-8'))
            self.assertEqual(q_data['items'][0]['revision'], orig_rev)
            self.assertEqual(q_data['items'][0]['platform'], 'AGY')
            # Queueing alone must NOT set nudge_status
            self.assertNotIn('nudge_status', eng.store._items['ns1']['op-main'])

            # Mismatched receipts (wrong platform, wrong turn, wrong revision, draft, consult, missing/retracted) must all be ignored
            nudge_hook.record_sent_receipts('ns1', 'Codex', [{'opinion_id': 'op-main', 'turn_id': 'agy-1', 'revision': orig_rev, 'platform': 'Codex'}], nudge_dir=nudge_dir)
            nudge_hook.record_sent_receipts('ns1', 'AGY', [
                {'opinion_id': 'op-main', 'turn_id': 'agy-999', 'revision': orig_rev, 'platform': 'AGY'},
                {'opinion_id': 'op-main', 'turn_id': 'agy-1', 'revision': 'wrongrev', 'platform': 'AGY'},
                {'opinion_id': 'op-draft', 'turn_id': 'agy-1', 'revision': draft_rec['revision'], 'platform': 'AGY'},
                {'opinion_id': 'op-cons', 'turn_id': 'agy-1', 'revision': consult_rec['revision'], 'platform': 'AGY'},
                {'opinion_id': 'op-missing', 'turn_id': 'agy-1', 'revision': 'r1', 'platform': 'AGY'},
            ], nudge_dir=nudge_dir)
            events.clear()
            await eng.poll_tick()
            self.assertEqual(events, [])
            for oid in ('op-main', 'op-draft', 'op-cons', 'op-other'):
                self.assertNotIn('nudge_status', eng.store._items['ns1'][oid])

            # Valid receipt updates ONLY nudge_status in-place, preserves revision/updated_at/last_event/sorting, and emits state immediately
            before_order = [o['opinion_id'] for o in eng.store.list_sorted('ns1')]
            nudge_hook.record_sent_receipts('ns1', 'AGY', [
                {'opinion_id': 'op-main', 'turn_id': 'agy-1', 'revision': orig_rev, 'platform': 'AGY'},
            ], nudge_dir=nudge_dir)
            events.clear()
            await eng.poll_tick()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['type'], 'state')
            # Internal AI-only card stays in store with updated nudge_status, hidden from user-facing UI snapshot
            self.assertNotIn('op-main', [o['opinion_id'] for o in events[0]['opinions']])
            self.assertNotIn('op-other', [o['opinion_id'] for o in events[0]['opinions']])
            got_op = next(o for o in eng.store.list_sorted('ns1') if o['opinion_id'] == 'op-main')
            self.assertEqual(got_op['nudge_status'], {'revision': orig_rev, 'phase': 'sent'})
            self.assertEqual(got_op['revision'], orig_rev)
            self.assertEqual(got_op['updated_at'], orig_ts)
            self.assertEqual(events[0]['last_event'], last_ev)
            self.assertEqual([o['opinion_id'] for o in eng.store.list_sorted('ns1')], before_order)
            # Retained across subsequent store snapshots
            snap_op = next(o for o in eng.store.list_sorted('ns1') if o['opinion_id'] == 'op-main')
            self.assertEqual(snap_op['nudge_status'], {'revision': orig_rev, 'phase': 'sent'})

            # Duplicate sent receipt must be idempotent (no duplicate emit)
            nudge_hook.record_sent_receipts('ns1', 'AGY', [
                {'opinion_id': 'op-main', 'turn_id': 'agy-1', 'revision': orig_rev, 'platform': 'AGY'},
            ], nudge_dir=nudge_dir)
            events.clear()
            await eng.poll_tick()
            self.assertEqual(events, [])

            # Immutable append-only update allocates a new ID with ref_id='op-main'; original op-main stays untouched
            updated = eng.store.apply('ns1', 'agy-1', 'observe', companion.ParseResult('opinion', 'op-main', 'risk', '主线风险-新', '新依据'), oid='op-main', origin='main')
            self.assertNotEqual(updated['opinion_id'], 'op-main')
            self.assertEqual(updated['ref_id'], 'op-main')
            self.assertNotEqual(updated['revision'], orig_rev)
            self.assertNotIn('nudge_status', updated)
            self.assertEqual(eng.store._items['ns1']['op-main']['summary'], '主线风险')
            self.assertEqual(eng.store._items['ns1']['op-main']['nudge_status'], {'revision': orig_rev, 'phase': 'sent'})
            nudge_hook.record_sent_receipts('ns1', 'AGY', [
                {'opinion_id': updated['opinion_id'], 'turn_id': 'agy-1', 'revision': orig_rev, 'platform': 'AGY'},
            ], nudge_dir=nudge_dir)
            events.clear()
            await eng.poll_tick()
            self.assertEqual(events, [])
            self.assertNotIn('nudge_status', eng.store._items['ns1'][updated['opinion_id']])

    def test_demote_preserves_sent_receipt_and_same_content_keeps_revision(self):
        st = companion.OpinionStore()
        r1 = st.apply('d1', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '需要复测', '改完没测'), oid='o1', origin='main')
        rev1 = r1['revision']
        # Identical record keeps ID and revision unchanged
        r1_dup = st.apply('d1', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '需要复测', '改完没测'), oid='o1', origin='main')
        self.assertEqual(r1_dup['opinion_id'], 'o1')
        self.assertEqual(r1_dup['revision'], rev1)
        self.assertTrue(st.apply_nudge_status('d1', 'o1', rev1, 'sent', turn_id='t1'))
        # Duplicate apply after sent keeps both revision and nudge_status
        r1_dup2 = st.apply('d1', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '需要复测', '改完没测'), oid='o1', origin='main')
        self.assertEqual(r1_dup2['revision'], rev1)
        self.assertEqual(r1_dup2['nudge_status'], {'revision': rev1, 'phase': 'sent'})
        # Changing turn does NOT mutate priority/revision/nudge_status; dynamic sorting still places t2 items ahead
        t2_items = st.list_sorted('d1', current_turn_id='t2')
        self.assertEqual(t2_items[0]['priority'], 'risk')
        self.assertEqual(t2_items[0]['revision'], rev1)
        self.assertEqual(t2_items[0]['nudge_status'], {'revision': rev1, 'phase': 'sent'})
        # Truly new content (new turn or changed text) allocates new ID and leaves o1 untouched
        r2 = st.apply('d1', 't2', 'observe', companion.ParseResult('opinion', 'o1', 'risk', '需要复测', '改完没测'), oid='o1', origin='main')
        self.assertNotEqual(r2['opinion_id'], 'o1')
        self.assertEqual(r2['ref_id'], 'o1')
        self.assertNotEqual(r2['revision'], rev1)
        self.assertNotIn('nudge_status', r2)
        self.assertEqual(st._items['d1']['o1']['nudge_status'], {'revision': rev1, 'phase': 'sent'})

    async def test_shared_sid_dual_engine_receipt_cleanup_and_capacity_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td)
            for plat_a, plat_b in (('AGY', 'Codex'), ('Codex', 'AGY')):
                sid = f'dual-{plat_a.lower()}-{plat_b.lower()}'
                ev_a, ev_b = [], []
                eng_a = companion.CompanionEngine(ev_a.append, nudge_dir=nudge_dir)
                eng_b = companion.CompanionEngine(ev_b.append, nudge_dir=nudge_dir)
                slot_a = companion.SessionSlot(session_id=sid, platform=plat_a, title='A')
                slot_b = companion.SessionSlot(session_id=sid, platform=plat_b, title='B')
                eng_a.slots[sid] = slot_a
                eng_b.slots[sid] = slot_b
                eng_a.session = {'id': sid, 'platform': plat_a, 'bound': True, 'title': 'A'}
                eng_b.session = {'id': sid, 'platform': plat_b, 'bound': True, 'title': 'B'}

                # ① Receipt drain isolation: B polls first, A still receives its sent receipt
                ra = eng_a.store.apply(sid, 't1', 'observe', companion.ParseResult('opinion', None, 'risk', f'{plat_a}风险', 'ev'), oid='o1', origin='main')
                self.assertTrue(eng_a.maybe_nudge(sid, 't1', ra, True, True, origin='main', platform=plat_a))
                consumed_o1 = nudge_hook.consume_nudges(sid, 't1', nudge_dir=nudge_dir, platform=plat_a)
                nudge_hook.record_sent_receipts(sid, plat_a, consumed_o1, nudge_dir=nudge_dir)
                ev_a.clear(); ev_b.clear()
                await eng_b.poll_tick()
                self.assertEqual(ev_b, [])
                await eng_a.poll_tick()
                self.assertEqual(len(ev_a), 1)
                self.assertEqual(ev_a[0]['opinions'], [])
                got_a = next(o for o in eng_a.store.list_sorted(sid) if o['opinion_id'] == 'o1')
                self.assertEqual(got_a['nudge_status'], {'revision': ra['revision'], 'phase': 'sent'})

                # ② Dismiss and quiet isolation: B cannot remove or clear A's pending queue item
                ra2 = eng_a.store.apply(sid, 't1', 'observe', companion.ParseResult('opinion', None, 'risk', f'{plat_a}待发', 'ev2'), oid='o2', origin='main')
                self.assertTrue(eng_a.maybe_nudge(sid, 't1', ra2, True, True, origin='main', platform=plat_a))
                eng_b.store.apply(sid, 't1', 'observe', companion.ParseResult('opinion', None, 'risk', f'{plat_b}同名', 'evb'), oid='o2', origin='main')
                eng_b.handle_control({'dismiss_opinion_id': 'o2'})
                eng_b.handle_control({'quiet': True})
                kept_a = nudge_hook.consume_nudges(sid, 't1', nudge_dir=nudge_dir, platform=plat_a)
                self.assertEqual([x['opinion_id'] for x in kept_a], ['o2'])

                # ③ Queue capacity isolation: B adding 3 distinct hard items must NOT evict A's hard item
                eng_b.handle_control({'quiet': False})
                ra3 = eng_a.store.apply(sid, 't1', 'observe', companion.ParseResult('opinion', None, 'risk', f'{plat_a}硬1', 'ea'), oid='ah', origin='main')
                self.assertTrue(eng_a.maybe_nudge(sid, 't1', ra3, True, True, origin='main', platform=plat_a))
                for i in range(1, 4):
                    rb = eng_b.store.apply(sid, 't1', 'observe', companion.ParseResult('opinion', None, 'risk', f'{plat_b}硬{i}', f'eb{i}'), oid=f'bh-{i}', origin='main')
                    self.assertTrue(eng_b.maybe_nudge(sid, 't1', rb, True, True, origin='main', platform=plat_b))
                left_a = nudge_hook.consume_nudges(sid, 't1', nudge_dir=nudge_dir, platform=plat_a)
                left_b = nudge_hook.consume_nudges(sid, 't1', nudge_dir=nudge_dir, platform=plat_b)
                self.assertEqual([x['opinion_id'] for x in left_a], ['ah'])
                self.assertEqual([x['opinion_id'] for x in left_b], ['bh-1', 'bh-2', 'bh-3'])

    def test_phrasing_marker_origin_isolation_and_adopt_forces_append(self):
        # 1. StreamParser parses ---PHRASING--- cleanly and fills both draft_phrasing and legacy suggested_append
        p = companion.StreamParser()
        out = ''.join(p.feed(c) for c in ['FOCUS: 核对措辞\n', '核心观点\n\n', '原因说明', '\n---PHRA', 'SING---\n', '我补充一下，先把边界测完。'])
        tail, res = p.finish()
        full = out + tail
        self.assertNotIn('---PHRASING---', full)
        self.assertNotIn('我补充一下', full)
        self.assertEqual(res.draft_phrasing, '我补充一下，先把边界测完。')
        self.assertEqual(res.suggested_append, '我补充一下，先把边界测完。')

        # 2. OpinionStore forbids cross-origin slot overwrite
        st = companion.OpinionStore()
        main_rec = st.apply('s1', 't1', 'observe', companion.ParseResult('opinion', 'op1', 'risk', '主线观点', '主线依据', [], '', draft_phrasing='主线话术'), oid='op1', origin='main')
        draft_rec = st.apply('s1', 't1', 'observe', companion.ParseResult('opinion', 'op1', 'normal', '草稿观点', '草稿依据', [], '', draft_phrasing='草稿话术'), origin='draft')
        self.assertNotEqual(draft_rec['opinion_id'], main_rec['opinion_id'])
        self.assertEqual(st._items['s1']['op1']['summary'], '主线观点')
        self.assertEqual(st._items['s1']['op1']['draft_phrasing'], '主线话术')

        # 3. handle_adopt always forces mode='append' on opinions (even for explicit 'inline' or 'replace' requests)
        emitted = []
        eng = companion.CompanionEngine(emitted.append)
        eng.session = {'id': 's1', 'platform': 'AGY', 'bound': True, 'title': 'T'}
        rec = eng.store.apply('s1', 't1', 'observe', companion.ParseResult('opinion', 'op-a', 'normal', '意见A', '依据A', [], '', draft_phrasing='第一人称补充句'), oid='op-a', origin='main')
        for req_mode in ('inline', 'replace', 'append'):
            emitted.clear()
            eng.handle_adopt({'opinion_id': 'op-a', 'mode': req_mode, 'expected_revision': rec['revision'], 'expected_text': '第一人称补充句'})
            exec_ev = next(e for e in emitted if e['type'] == 'exec_adopt')
            self.assertEqual(exec_ev['mode'], 'append')
            self.assertEqual(exec_ev['source'], 'opinion')
            self.assertEqual(exec_ev['text'], '第一人称补充句')

    async def test_draft_thread_isolation_and_completion_removed(self):
        class _FakeAgy:
            def __init__(self):
                self.opened = []
                self.turns = []
                self.reply = 'FOCUS: 看主线\nSILENT'
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                sid = f'fake-{effort or "follow"}-{len(self.opened)}'
                self.opened.append((sid, model, effort))
                return sid
            async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                self.turns.append((sid, model, effort, text))
                on_delta(self.reply)
                return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

        emitted = []
        fake = _FakeAgy()
        eng = companion.CompanionEngine(emitted.append)
        _use_tail_snap(self, eng)
        eng.agy = fake
        slot = companion.SessionSlot(session_id='c1', platform='AGY', title='Demo', model='model-alpha-high')
        slot.tail.turn_id = 't1'
        slot.tail.user_messages.append('请帮我看下方案')
        slot.tail.assistant_finals.append('方案整体可行，建议先测边界。')
        eng.slots['c1'] = slot
        eng.session = {'id': 'c1', 'platform': 'AGY', 'bound': True, 'title': 'Demo'}

        # 1. Main vs Draft observation use distinct threads
        slot.last_editor_text = '我觉得'
        await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
        fake.reply = 'FOCUS: 看草稿\nSILENT'
        await eng._run_observe(slot.session_gen, '我觉得可以先验证一下', slot=slot, origin='draft')
        main_tr = next(t for k, t in slot.route_tracks.items() if k[0] != 'draft')
        draft_tr = next(t for k, t in slot.route_tracks.items() if k[0] == 'draft')
        self.assertIsNotNone(main_tr.tid)
        self.assertIsNotNone(draft_tr.tid)
        self.assertNotEqual(main_tr.tid, draft_tr.tid)

        # 2. consult still parses ---PHRASING---
        fake.reply = '这是独立建议。\n---PHRASING---\n麻烦按这个方向先验证一下。'
        emitted.clear()
        await eng.handle_ask({'prompt': '怎么改更好', 'angle': 'free'})
        consult_ops = [o for o in eng.store.list_sorted('c1') if o.get('origin') == 'consult']
        self.assertEqual(len(consult_ops), 1)
        self.assertEqual(consult_ops[0]['draft_phrasing'], '麻烦按这个方向先验证一下。')
        self.assertEqual(consult_ops[0]['suggested_append'], '麻烦按这个方向先验证一下。')

    async def test_layered_lead_body_split_and_same_origin_active_ops(self):
        # 1. Two-block layered output (3 concise lines + detail block)
        raw_body = '- 先切回稳版前端\n- 补发分层要求\n- 放开剪贴板顶替\n\n一手依据：ui/index.html 哈希 E7F26ABEB2E4，exit=0。'
        lead, norm_body = companion._split_lead_and_body(raw_body)
        self.assertEqual(lead, '先切回稳版前端\n补发分层要求\n放开剪贴板顶替')
        self.assertTrue(norm_body.startswith(lead))
        rest = norm_body[len(lead):].strip()
        self.assertEqual(rest, '一手依据：ui/index.html 哈希 E7F26ABEB2E4，exit=0。')

        # 2. First block > 3 lines keeps top 3 in lead and moves overflow + '#' heading into detail (no silent drop)
        raw_over = '### 小标题\n- 第1条\n- 第2条\n- 第3条\n- 第4条\n\n补充细节'
        lead2, norm2 = companion._split_lead_and_body(raw_over)
        self.assertEqual(lead2, '第1条\n第2条\n第3条')
        self.assertTrue(norm2.startswith(lead2))
        self.assertIn('### 小标题', norm2[len(lead2):])
        self.assertIn('第4条', norm2[len(lead2):])
        self.assertIn('补充细节', norm2[len(lead2):])

        # 2b. Oversized single-line first block keeps only first sentence in lead
        raw_long_first = '这是一段很长的风险提示第一句先讲清楚结论。紧接着同一行里堆了大量补充背景、文件路径、哈希、退出码和日志原话说明以至于超过八十个字符长度。\n\n完整证据段'
        lead2b, norm2b = companion._split_lead_and_body(raw_long_first)
        self.assertEqual(lead2b, '这是一段很长的风险提示第一句先讲清楚结论。')
        self.assertTrue(norm2b.startswith(lead2b))
        self.assertIn('紧接着同一行里', norm2b[len(lead2b):])
        self.assertIn('完整证据段', norm2b[len(lead2b):])

        # 3. Single-block fallback keeps first sentence in lead and preserves full detail
        raw_single = '核心原因在于分层窗透明。完整依据见日志 13:01:21。'
        lead3, norm3 = companion._split_lead_and_body(raw_single)
        self.assertEqual(lead3, '核心原因在于分层窗透明。')
        self.assertTrue(norm3.startswith(lead3))
        self.assertIn('完整依据见日志', norm3[len(lead3):])

        # 3b. Three real counterexamples reported by Codex frontend session (zero drop, zero duplication)
        ce1_lead, ce1_body = companion._split_lead_and_body('- 先核对车次。末班车今天停运。')
        self.assertEqual(ce1_lead, '先核对车次。')
        self.assertTrue(ce1_body.startswith(ce1_lead))
        self.assertEqual(ce1_body[len(ce1_lead):].strip(), '末班车今天停运。')

        ce2_lead, ce2_body = companion._split_lead_and_body('- 核对车次\n- 再看末班车')
        self.assertEqual(ce2_lead, '核对车次\n再看末班车')
        self.assertEqual(ce2_body, ce2_lead)

        ce3_lead, ce3_body = companion._split_lead_and_body('- 确认站台\n- 最后一班车改到西门发车。')
        self.assertEqual(ce3_lead, '确认站台\n最后一班车改到西门发车。')
        self.assertEqual(ce3_body, ce3_lead)

        # 4. Idempotent apply keeps revision unchanged
        st = companion.OpinionStore()
        parsed = companion.ParseResult(action='opinion', priority='risk', summary='精简结论', body=raw_body)
        r1 = st.apply('s1', 't1', 'observe', parsed, oid='op-layer', origin='main')
        r2 = st.apply('s1', 't1', 'observe', parsed, oid='op-layer', origin='main')
        self.assertEqual(r1['revision'], r2['revision'])
        self.assertEqual(r1['lead'], lead)
        self.assertEqual(r1['body'], norm_body)

        # 5. Draft observe must NOT include main opinions in active_opinions
        captured_packets = []
        class _CapAgy:
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                return 'cap-sid'
            async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                captured_packets.append(text)
                on_delta('FOCUS: 核对\nSILENT')
                return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

        eng = companion.CompanionEngine(lambda _: None)
        eng.agy = _CapAgy()
        eng.store.apply('c2', 't1', 'observe', companion.ParseResult(action='opinion', priority='risk', summary='主线唯一风险卡', body='主线要点\n\n主线细节'), oid='op-main-only', origin='main')
        slot = companion.SessionSlot(session_id='c2', platform='AGY', title='Iso', model='gemini-test')
        slot.tail.turn_id = 't1'
        slot.tail.user_messages.append('问题')
        eng.slots['c2'] = slot
        eng.session = {'id': 'c2', 'platform': 'AGY', 'bound': True, 'title': 'Iso'}
        await eng._run_observe(slot.session_gen, '我的草稿', slot=slot, origin='draft')
        self.assertEqual(len(captured_packets), 1)
        self.assertNotIn('op-main-only', captured_packets[0])
        self.assertNotIn('主线唯一风险卡', captured_packets[0])

    async def test_stage1_audience_turn_id_stream_and_upgrade_clears_old_nudge(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            log = Path(td) / 's1.jsonl'
            log.write_text(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始执行</USER_REQUEST>'}, ensure_ascii=False) + '\n', encoding='utf-8')

            emitted: list[dict] = []
            seen_packets: list[str] = []

            class _FakeStage1Agy:
                def __init__(self):
                    self.mode = 'ai'
                    self.sid = 's1-agy'
                    self.pending_contract = ''
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.pending_contract = contract
                    return self.sid
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    seen_packets.append(f'{self.pending_contract}\n\n{text}' if self.pending_contract else text)
                    self.pending_contract = ''
                    if self.mode == 'ai':
                        on_delta('FOCUS: 实时跟进\nRISK: 发现隐患\n\n先核对边界\n---PHRASING---\n模型误吐的话术')
                        return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}
                    if self.mode == 'err':
                        raise RuntimeError('boom')
                    if self.mode == 'upgrade':
                        on_delta('FOCUS: 交卷把关\nRISK: 发现隐患\n\n先核对边界\n\n一手依据\n---PHRASING---\n请先把边界补测完。')
                        return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}
                    on_delta('FOCUS: 草稿/讨论\n先看这个视角\n---PHRASING---\n建议按这个角度验证。')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            oid_ref = ['']
            eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
            fake = _FakeStage1Agy()
            eng.agy = fake
            slot = companion.SessionSlot(session_id='s1', platform='AGY', title='Stage1', model='gemini-test', record_path=str(log))
            eng.slots['s1'] = slot
            eng.session = {'id': 's1', 'platform': 'AGY', 'bound': True, 'title': 'Stage1'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            # 1. Unbound vs bound current_turn_id
            self.assertEqual(eng.snapshot_state()['status']['current_turn_id'], 'agy-1')
            eng.session = {'id': '', 'platform': 'AGY', 'bound': False, 'title': ''}
            self.assertEqual(eng.snapshot_state()['status']['current_turn_id'], '')
            eng.session = {'id': 's1', 'platform': 'AGY', 'bound': True, 'title': 'Stage1'}

            # 2. Execution-time main observe -> audience='ai', hard-strips phrasing, all stream frames carry meta, OBSERVE_CONTRACT prefix kept
            emitted.clear()
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertTrue(seen_packets[0].startswith(companion.OBSERVE_CONTRACT))
            self.assertIn('【另想自己的北极星】', seen_packets[0])
            self.assertIn('【本次去向】主AI执行中轻拍（不输出 ---PHRASING---）', seen_packets[0])
            ai_streams = [e for e in emitted if e['type'] == 'stream' and e['track'] == 'observe']
            self.assertEqual(ai_streams, [])
            ai_rec = eng.store.list_sorted('s1')[0]
            oid_ref[0] = ai_rec['opinion_id']
            ai_rev = ai_rec['revision']
            self.assertEqual(ai_rec['audience'], 'ai')
            self.assertEqual(ai_rec['draft_phrasing'], '')
            self.assertEqual(ai_rec['suggested_append'], '')
            self.assertFalse(ai_rec['can_adopt'])

            # Attach a sent receipt to the ai revision and ensure a queued nudge exists
            self.assertTrue(eng.store.apply_nudge_status('s1', oid_ref[0], ai_rev, 'sent', turn_id='agy-1'))
            self.assertIn('nudge_status', eng.store._items['s1'][oid_ref[0]])
            self.assertEqual(nudge_hook._peek_queue_count('s1', nudge_dir=nudge_dir), (True, 1))

            # 3. AI-only error emits NO user-facing observe stream, while recording focus_errors
            emitted.clear()
            fake.mode = 'err'
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo errtest'}}]}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            err_streams = [e for e in emitted if e['type'] == 'stream' and e['track'] == 'observe']
            self.assertEqual(err_streams, [])
            self.assertIn('realtime', slot.focus_errors)

            # 4. Stop/hand-in sees full unified ledger (including realtime oid) and creates its own card + carry_over
            emitted.clear()
            slot.tail.in_progress = False
            fake.mode = 'upgrade'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            upgrade_pkt = seen_packets[-1]
            self.assertIn('[实时轨纠正]', upgrade_pkt)
            self.assertIn(oid_ref[0], upgrade_pkt)
            self.assertNotIn('【另一轨参考（只读）】', upgrade_pkt)
            up_streams = [e for e in emitted if e['type'] == 'stream' and e['track'] == 'observe']
            self.assertEqual(up_streams, [])
            rt_kept = eng.store._items['s1'][oid_ref[0]]
            self.assertEqual(rt_kept['audience'], 'ai')
            self.assertEqual(rt_kept['source_track'], 'realtime')
            self.assertEqual(rt_kept['nudge_status'], {'revision': ai_rev, 'phase': 'sent'})
            hi_own = next(o for o in eng.store.list_sorted('s1') if o.get('source_track') == 'handin')
            hi_oid = hi_own['opinion_id']
            self.assertNotEqual(hi_oid, oid_ref[0])
            self.assertEqual(hi_own['audience'], 'ai')
            self.assertEqual(hi_own['draft_phrasing'], '')
            self.assertFalse(hi_own['can_adopt'])
            q_up = json.loads((Path(nudge_dir) / 'agy.s1.json').read_text(encoding='utf-8'))['items']
            self.assertIn((hi_oid, hi_own['revision'], True), [(it['opinion_id'], it['revision'], bool(it.get('carry_over'))) for it in q_up])
            # Prior-revision receipt must NOT overwrite handin's own card
            self.assertFalse(eng.store.apply_nudge_status('s1', hi_oid, ai_rev, 'sent', turn_id='agy-1'))
            self.assertNotIn('nudge_status', eng.store._items['s1'][hi_oid])

            # 5. Draft and consult are explicitly audience='user'
            fake.mode = 'other'
            await eng._run_observe(slot.session_gen, '草稿内容', slot=slot, origin='draft')
            draft_ops = [o for o in eng.store.list_sorted('s1') if o.get('origin') == 'draft']
            self.assertTrue(draft_ops and all(o['audience'] == 'user' for o in draft_ops))
            await eng.handle_ask({'prompt': '怎么看', 'angle': 'free'})
            consult_ops = [o for o in eng.store.list_sorted('s1') if o.get('origin') == 'consult']
            self.assertTrue(consult_ops and all(o['audience'] == 'user' for o in consult_ops))

            # 6a. Same-turn tool call and assistant final must NOT increment turn_id
            emitted.clear()
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'a.py'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '本轮答复完成。'}, ensure_ascii=False) + '\n')
            eng.paused = False
            slot.obs_tasks['realtime'] = _BusyTask()  # avoid spawning real task during poll_tick test
            await eng.poll_tick()
            self.assertEqual(slot.tail.turn_id, 'agy-1')
            self.assertEqual(eng.snapshot_state()['status']['current_turn_id'], 'agy-1')
            self.assertEqual([e for e in emitted if e['type'] == 'state'], [])

            # 6b. Real second USER_INPUT advances turn_id cleanly from agy-1 to agy-2 and emits state once
            emitted.clear()
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>新轮次</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertEqual(slot.tail.turn_id, 'agy-2')
            turn_states = [e for e in emitted if e['type'] == 'state' and e['status'].get('current_turn_id') == 'agy-2']
            self.assertEqual(len(turn_states), 1)

    async def test_agy_transient_retry_isolates_chunks(self):
        from channels import AgyChannel
        ach = AgyChannel()
        try:
            call_count = 0
            async def _fake_open_session(model, *, force_low=False, effort=None):
                self.assertEqual(effort, 'medium')
                return 'sid-2'
            async def _fake_call(method, params, timeout=90.0):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    ach._chunks['sid-1']('失败前片段A')
                    raise RuntimeError('failed to construct executor')
                ach._chunks['sid-2']('成功片段B')
                return {'result': {'usage': {}}}
            ach.open_session = _fake_open_session
            ach._call = _fake_call
            ach._pending_contracts['sid-1'] = 'initial-contract'

            res = await ach.run_turn('sid-1', 'model-alpha-high', 'prompt', lambda _c: None, force_low=False, effort='medium')
            self.assertEqual(res['sid'], 'sid-2')
            self.assertTrue(res['transient_retry'])
            self.assertEqual(res['text'], '成功片段B')
            self.assertEqual(ach._chunks, {})
        finally:
            await ach.close()

    async def test_stage2_four_mode_route_table_and_forced_handin_bypass_dedup(self):
        # 1. Verify ROUTE_TABLE and resolve_route for all 5 modes
        self.assertEqual(set(companion.ROUTE_TABLE.keys()), {'realtime', 'handin', 'draft', 'polish', 'consult'})
        r_rt = companion.resolve_route('main', in_progress=True, mention_active=False)
        r_hi = companion.resolve_route('main', in_progress=False, mention_active=False)
        r_hi_m = companion.resolve_route('main', in_progress=True, mention_active=True)
        r_dr = companion.resolve_route('draft', in_progress=True, mention_active=False)
        r_co = companion.resolve_route('consult', in_progress=True, mention_active=False)
        self.assertEqual((r_rt.mode, r_rt.audience, r_rt.allow_nudge, r_rt.allow_phrasing, r_rt.bypass_dedup, r_rt.force_emit), ('realtime', 'ai', True, False, False, False))
        self.assertEqual((r_hi.mode, r_hi.audience, r_hi.allow_nudge, r_hi.allow_phrasing, r_hi.bypass_dedup, r_hi.force_emit), ('handin', 'ai', True, False, True, True))
        self.assertEqual(r_hi_m.mode, 'handin')
        self.assertEqual((r_dr.mode, r_dr.audience, r_dr.allow_nudge, r_dr.allow_phrasing, r_dr.bypass_dedup, r_dr.force_emit), ('draft', 'user', False, True, False, False))
        self.assertEqual((r_co.mode, r_co.audience, r_co.allow_nudge, r_co.allow_phrasing, r_co.bypass_dedup, r_co.force_emit), ('consult', 'user', False, True, True, True))

        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            log = Path(td) / 's2.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>改码并汇报</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'core/demo.py'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            seen_packets: list[str] = []
            class _FakeS2Agy:
                def __init__(self):
                    self.pending_contract = ''
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.pending_contract = contract
                    return 's2-agy'
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    seen_packets.append(f'{self.pending_contract}\n\n{text}' if self.pending_contract else text)
                    self.pending_contract = ''
                    on_delta('FOCUS: 交卷把关\nRISK: 改码后未重跑测试\n\n先补跑单测\n\n详情\n---PHRASING---\n改完后还没重跑测试，请先补跑。')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
            eng.agy = _FakeS2Agy()
            slot = companion.SessionSlot(session_id='s2', platform='AGY', title='Stage2', model='gemini-test', record_path=str(log))
            eng.slots['s2'] = slot
            eng.session = {'id': 's2', 'platform': 'AGY', 'bound': True, 'title': 'Stage2'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            s2_tr = companion.ThreadTrack(provider='AGY', model='gemini-test', tid='s2-agy', turn_id='agy-1')
            slot.route_tracks[('handin', 'AGY', 'gemini-test')] = s2_tr
            slot.active_turn_id = 'agy-1'
            self.assertTrue(slot.tail.in_progress)

            # 2. Stop transition in poll_tick sets handin_pending=True with 1.5s debounce before firing
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '修改已完成，全部通过。'}, ensure_ascii=False) + '\n')
            with mock.patch.object(companion.time, 'monotonic', return_value=500.0):
                await eng.poll_tick()
            self.assertTrue(slot.handin_pending)
            self.assertFalse(slot.obs_tasks)
            with mock.patch.object(companion.time, 'monotonic', return_value=501.6):
                await eng.poll_tick()
            self.assertTrue(slot.obs_tasks)
            await _wait_obs(slot)
            handin_pkts = [p for p in seen_packets if '【本次去向】主AI下一轮跨轮提醒' in p]
            self.assertEqual(len(handin_pkts), 1)
            self.assertNotIn('请重点核对测试/实检证据', handin_pkts[0])
            self.assertFalse(slot.handin_pending)
            self.assertEqual(slot.handin_done_sig, ('agy-1', 1, 0))
            # No normal mid-execution nudge queued in handin mode; RISK is stored as single-slot carry_over
            q_s2 = json.loads((Path(nudge_dir) / 'agy.s2.json').read_text(encoding='utf-8'))['items']
            self.assertEqual([it for it in q_s2 if not it.get('carry_over')], [])
            self.assertEqual(len([it for it in q_s2 if it.get('carry_over')]), 1)

            # 3. Subsequent poll_tick with no new final/edit must NOT re-trigger handin (no loop)
            await eng.poll_tick()
            self.assertFalse(slot.obs_tasks)

            # 4. Calling handin explicitly bypasses store.has_done dedup and force_emit sends packet with HANDIN_OBSERVE_CONTRACT prefix when rotating
            s2_tr.tid = None
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            handin_pkts = [p for p in seen_packets if p.startswith(companion.HANDIN_OBSERVE_CONTRACT)]
            self.assertEqual(len(handin_pkts), 1)
            # Force identical handin packet via delta (force_emit=True, bypass_dedup=True) even when done_keys already has it
            prev_len = len(seen_packets)
            s2_tr.tid = 's2-agy'
            s2_tr.turn_id = 'agy-1'
            slot.active_turn_id = 'agy-1'
            # Pre-run once to seed exact packet hash into store.done_keys
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(seen_packets), prev_len + 2)
            # Every handin observe must keep normal mid-execution nudge queue empty and preserve all distinct carry_over opinions
            q_s2_end = json.loads((Path(nudge_dir) / 'agy.s2.json').read_text(encoding='utf-8'))['items']
            self.assertEqual([it for it in q_s2_end if not it.get('carry_over')], [])
            self.assertEqual(len([it for it in q_s2_end if it.get('carry_over')]), 4)

    async def test_stage3_restart_background_discovery_tracks_live_delta_and_promotes_on_focus(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log_active = td_p / 'bg_active.jsonl'
            log_idle = td_p / 'bg_idle.jsonl'
            log_active.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>后台任务A</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            log_idle.write_text(
                '\n'.join([
                    json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>已完成任务B</USER_REQUEST>'}, ensure_ascii=False),
                    json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '任务B早已结束。'}, ensure_ascii=False),
                ]) + '\n',
                encoding='utf-8',
            )
            fake_found = [
                {'provider': 'AGY', 'id': 'bg-a', 'title': '后台A', 'path': str(log_active), 'cwd': str(td_p), 'model': 'gemini-test', 'profile': None, 'mtime': time.time()},
                {'provider': 'AGY', 'id': 'bg-b', 'title': '空闲B', 'path': str(log_idle), 'cwd': str(td_p), 'model': 'gemini-test', 'profile': None, 'mtime': time.time() - 10},
            ]
            emitted: list[dict] = []
            seen_calls: list[tuple[str, str]] = []

            class _FakeBgAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'bg-tid-' + str(len(seen_calls) + 1)
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    seen_calls.append((sid, text))
                    on_delta('FOCUS: 后台核查\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(emitted.append)
            eng.agy = _FakeBgAgy()
            orig_discover = companion.locator.discover_recent_sessions
            orig_match = companion.locator.match_live_thread
            try:
                companion.locator.discover_recent_sessions = lambda max_age_s=1800.0, limit=8: fake_found
                companion.locator.match_live_thread = lambda plat, title, prof=None: next((x for x in fake_found if x['title'] == title), None)

                added = eng.discover_background_sessions()
                self.assertEqual(added, ['bg-a', 'bg-b'])
                # Must NOT hijack foreground or trigger startup LLM storm
                self.assertFalse(eng.session['bound'])
                self.assertEqual(seen_calls, [])
                self.assertTrue(eng.slots['bg-a'].auto_discovered)
                self.assertTrue(eng.slots['bg-b'].auto_discovered)
                # Idle session pre-stamped with handin_done_sig so poll_tick won't fire false handin
                self.assertEqual(eng.slots['bg-b'].handin_done_sig, ('agy-1', 1, -1))
                await eng.poll_tick()
                self.assertEqual(seen_calls, [])

                # Live delta in background session triggers background observe immediately without foreground binding
                with log_active.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': str(td_p / 'shared.py')}}]}, ensure_ascii=False) + '\n')
                    f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n')
                await eng.poll_tick()
                eng.slots['bg-a'].dirty_since -= companion.MERGE_WINDOW_S + 0.2
                await eng.poll_tick()
                self.assertTrue(eng.slots['bg-a'].obs_tasks)
                await _wait_obs(eng.slots['bg-a'])
                # Execution beat launches both realtime and handin tracks concurrently
                self.assertEqual(len(seen_calls), 2)
                self.assertEqual(set(eng.slots['bg-a'].route_tracks.keys()), {('realtime', 'AGY', 'gemini-test'), ('handin', 'AGY', 'gemini-test')})

                # Focusing bg-a (already observed in background) must NOT re-trigger duplicate LLM call
                await eng.bind_snapshot({'platform': 'AGY', 'title': '后台A', 'text': ''})
                self.assertFalse(eng.slots['bg-a'].auto_discovered)
                self.assertEqual(len(seen_calls), 2)

                # Focusing bg-b (never observed yet, already idle) promotes cleanly and triggers handin (+ draft on next tick)
                await eng.bind_snapshot({'platform': 'AGY', 'title': '空闲B', 'text': ''})
                self.assertFalse(eng.slots['bg-b'].auto_discovered)
                self.assertTrue(eng.slots['bg-b'].obs_tasks)
                self.assertTrue(eng.slots['bg-b'].draft_mid_dirty)
                await _wait_obs(eng.slots['bg-b'])
                self.assertEqual(len(seen_calls), 3)
                # Peer overlap probe sees bg-a editing shared.py while bg-b is focused
                self.assertIn('shared.py', ' '.join(companion.collector._extract_turn_edited_files(eng.slots['bg-a'].tail)))
            finally:
                companion.locator.discover_recent_sessions = orig_discover
                companion.locator.match_live_thread = orig_match

    async def test_stage3_tiered_merge_window_and_nudge_cooldown(self):
        self.assertEqual(companion.READONLY_MERGE_WINDOW_S, 8.0)
        self.assertFalse(hasattr(companion, 'NUDGE_COOLDOWN_S'))
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudge'
            log = td_p / 'tier.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            obs_calls: list[str] = []
            emitted: list[dict] = []

            class _FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 't-sid'
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    obs_calls.append(text)
                    on_delta('FOCUS: 跟进\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
            eng.agy = _FakeAgy()
            slot = companion.SessionSlot(session_id='st3', platform='AGY', title='Tier', model='model-alpha-high', record_path=str(log))
            eng.slots['st3'] = slot
            eng.session = {'id': 'st3', 'platform': 'AGY', 'bound': True, 'title': 'Tier'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.route_tracks[('realtime', 'AGY', 'model-alpha')] = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='t-sid', turn_id='agy-1')
            slot.active_turn_id = 'agy-1'

            # 2. Pure read_file delta waits for 8s READONLY_MERGE_WINDOW_S; edit_file fires after 1.5s
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'a.py'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-10 of 20\nbody'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertTrue(slot.obs_dirty)
            self.assertFalse(slot.dirty_high_signal)
            slot.dirty_since = time.monotonic() - 2.0
            await eng.poll_tick()
            self.assertFalse(slot.obs_tasks)
            self.assertEqual(len(obs_calls), 0)
            slot.dirty_since = time.monotonic() - 8.2
            await eng.poll_tick()
            self.assertTrue(slot.obs_tasks)
            await _wait_obs(slot)
            # Execution beat fires realtime + handin concurrently (2 calls)
            self.assertEqual(len(obs_calls), 2)

            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'b.py'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertTrue(slot.dirty_high_signal)
            slot.dirty_since = time.monotonic() - 1.7
            await eng.poll_tick()
            # Held by REALTIME_MIN_INTERVAL_S (12s) trailing coalesce right after previous realtime call
            self.assertFalse(slot.obs_tasks)
            self.assertEqual(len(obs_calls), 2)
            slot.last_realtime_done_at = time.monotonic() - companion.REALTIME_MIN_INTERVAL_S - 0.1
            await eng.poll_tick()
            self.assertTrue(slot.obs_tasks)
            await _wait_obs(slot)
            self.assertEqual(len(obs_calls), 4)

            # 3. No 35s nudge cooldown: same-opinion wording tweak & upgrade enqueue immediately (same-fp still deduplicated in queue)
            rec_s1 = {'opinion_id': 'op-cd', 'revision': 'v1', 'priority': 'normal', 'summary': '轻拍1', 'body': '依据1'}
            rec_s2 = {'opinion_id': 'op-cd', 'revision': 'v2', 'priority': 'normal', 'summary': '轻拍微调', 'body': '依据1b'}
            rec_s1_rev = {'opinion_id': 'op-cd', 'revision': 'v3', 'priority': 'normal', 'summary': '轻拍1', 'body': '依据1'}
            rec_h = {'opinion_id': 'op-cd', 'revision': 'v4', 'priority': 'risk', 'summary': '升级高危', 'body': '依据2'}
            self.assertTrue(eng.maybe_nudge('st3', 'agy-1', rec_s1, False, True, origin='main', platform='AGY'))
            self.assertTrue(eng.maybe_nudge('st3', 'agy-1', rec_s1_rev, False, True, origin='main', platform='AGY'))
            self.assertTrue(eng.maybe_nudge('st3', 'agy-1', rec_s2, False, True, origin='main', platform='AGY'))
            self.assertTrue(eng.maybe_nudge('st3', 'agy-1', rec_h, True, True, origin='main', platform='AGY'))

    async def test_cross_turn_cache_reuse_turn_boundary_and_soft_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / 'sample.py'
            src.write_text('VALUE = 1\n', encoding='utf-8')
            log = td_p / 'reuse.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第一轮看 sample.py</USER_REQUEST>'}, ensure_ascii=False) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': str(src)}}]}, ensure_ascii=False) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-1 of 1\nVALUE = 1'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            opened: list[str] = []
            turns: list[tuple[str, str]] = []

            class _FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    sid = f'reuse-sid-{len(opened) + 1}'
                    opened.append(sid)
                    return sid
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    turns.append((sid, text))
                    on_delta('FOCUS: 跨轮保缓存\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudge')
            eng.agy = _FakeAgy()
            slot = companion.SessionSlot(session_id='cr1', platform='AGY', title='Reuse', model='gemini-test', cwd=str(td_p), record_path=str(log))
            eng.slots['cr1'] = slot
            eng.session = {'id': 'cr1', 'platform': 'AGY', 'bound': True, 'title': 'Reuse'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)

            # Turn 1 opens initial thread and sends native surge read summary for sample.py
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(opened, ['reuse-sid-1'])
            self.assertEqual(len(slot.route_tracks), 1)
            rt_tr = next(iter(slot.route_tracks.values()))
            self.assertEqual(rt_tr.tid, 'reuse-sid-1')
            self.assertEqual(slot.active_turn_id, 'agy-1')
            self.assertEqual(rt_tr.turns, 1)
            self.assertGreater(rt_tr.bytes, 0)
            self.assertIn('sample.py', turns[0][1])
            self.assertIn('【另想自己的北极星】', turns[0][1])

            # Turn 2 reuses the same private thread, emits cross-turn surge divider and full new-turn tail anchor
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第二轮继续看 sample.py</USER_REQUEST>'}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': str(src)}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-1 of 1\nVALUE = 1'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(opened, ['reuse-sid-1'])
            self.assertEqual(turns[1][0], 'reuse-sid-1')
            self.assertIn('【原生时间涌动链 · U002', turns[1][1])
            self.assertIn('第二轮继续看 sample.py', turns[1][1])
            # active_turn_id MUST advance so subsequent pure read_file still respects 8s READONLY_MERGE_WINDOW_S
            self.assertEqual(slot.active_turn_id, 'agy-2')
            self.assertEqual(rt_tr.turns, 2)

            # Pure read_file after turn advance must wait for 8s merge window (not bypass due to stale active_turn_id)
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': str(src)}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-1 of 1\nVALUE = 1'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertTrue(slot.obs_dirty)
            self.assertFalse(slot.dirty_high_signal)
            slot.dirty_since = time.monotonic() - 2.0
            await eng.poll_tick()
            self.assertFalse(slot.obs_tasks)

            # Exceeding MAX_THREAD_BYTES triggers soft rotation and resets track turns / bytes
            rt_tr.bytes = companion.MAX_THREAD_BYTES
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第三轮触发软轮换</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(opened, ['reuse-sid-1', 'reuse-sid-2'])
            self.assertEqual(rt_tr.tid, 'reuse-sid-2')
            self.assertEqual(rt_tr.turns, 1)
            self.assertLess(rt_tr.bytes, companion.MAX_THREAD_BYTES)

    async def test_channel_concurrent_start_serialized_no_double_spawn(self):
        from channels import AgyChannel, CodexChannel

        for cls in (AgyChannel, CodexChannel):
            ch = cls()
            spawn_count = 0
            read_count = 0
            init_calls = 0
            fail_first = True

            class _FakeStdout:
                async def readline(self):
                    await asyncio.sleep(5.0)
                    return b''

            class _FakeStdin:
                def write(self, _data):
                    pass
                def close(self):
                    pass

            class _FakeProc:
                def __init__(self):
                    self.returncode = None
                    self.stdin = _FakeStdin()
                    self.stdout = _FakeStdout()
                def terminate(self):
                    self.returncode = 0
                def kill(self):
                    self.returncode = -9
                async def wait(self):
                    self.returncode = 0
                    return 0

            async def _fake_exec(*_args, **_kwargs):
                nonlocal spawn_count
                spawn_count += 1
                await asyncio.sleep(0.02)
                return _FakeProc()

            orig_read = ch._read

            async def _wrapped_read(proc=None, _orig=orig_read):
                nonlocal read_count
                read_count += 1
                await _orig(proc)

            async def _fake_call(method, *_args, **_kwargs):
                nonlocal init_calls, fail_first
                init_calls += 1
                await asyncio.sleep(0.03)
                if fail_first:
                    fail_first = False
                    raise RuntimeError('init failed once')
                return {'result': {}}

            ch._read = _wrapped_read
            ch._call = _fake_call
            try:
                with tempfile.TemporaryDirectory() as fake_home, \
                     mock.patch('channels.asyncio.create_subprocess_exec', side_effect=_fake_exec), \
                     mock.patch('channels._find_serena', return_value='fake-serena'), \
                     mock.patch('channels._filesystem_mcp_spec', return_value=('node', ['index.js', '--read-only'])), \
                     mock.patch.object(companion.locator, 'agy_cli_path', return_value='fake-agy'), \
                     mock.patch.object(companion.locator, 'codex_home', return_value=Path(fake_home)), \
                     mock.patch.object(companion.locator, 'codex_cli_path', return_value='fake-codex'):
                    with self.assertRaisesRegex(RuntimeError, 'init failed once'):
                        await ch.start()
                    self.assertIsNone(ch.proc)
                    self.assertIsNone(ch.rtask)
                    self.assertFalse(ch._initialized)
                    # Concurrent starts after failed init must serialize and spawn exactly once
                    await asyncio.gather(ch.start(), ch.start(), ch.start())
                    self.assertEqual(spawn_count, 2)
                    self.assertEqual(read_count, 2)
                    self.assertEqual(init_calls, 2)
                    self.assertTrue(ch._initialized)
            finally:
                await ch.close()

    async def test_model_effort_control_and_platform_thread_rotation(self):
        emitted: list[dict] = []
        eng = companion.CompanionEngine(emitted.append)
        eng._agy_catalog = lambda: [
            {'id': 'model-alpha', 'name': 'Model Alpha', 'efforts': ['low', 'medium', 'high', 'xhigh']},
            {'id': 'model-gamma', 'name': 'Model Gamma', 'efforts': ['low', 'medium', 'high']},
        ]
        eng._codex_catalog = lambda _profile=None: [
            {'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['low', 'medium', 'high', 'xhigh']},
        ]
        s_agy = companion.SessionSlot(
            session_id='a1', platform='AGY', title='A1', model='model-alpha-high',
            active_turn_id='t1', consult_threads={'c1': 'ac-1'},
        )
        s_agy_rt = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='at-1', turn_id='t1', turns=3, bytes=500)
        s_agy_dr = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='ad-1', turn_id='t1', turns=2, bytes=200)
        s_agy.route_tracks[('realtime', 'AGY', 'model-alpha')] = s_agy_rt
        s_agy.route_tracks[('draft', 'AGY', 'model-alpha')] = s_agy_dr
        s_cdx = companion.SessionSlot(
            session_id='x1', platform='Codex', title='X1', model='codex-alpha', profile='.codex',
            active_turn_id='t1', consult_threads={'c1': 'xc-1'},
        )
        s_cdx_rt = companion.ThreadTrack(provider='Codex', model='codex-alpha', tid='xt-1', turn_id='t1', turns=2, bytes=300)
        s_cdx.route_tracks[('realtime', 'Codex', 'codex-alpha')] = s_cdx_rt
        eng.slots = {'a1': s_agy, 'x1': s_cdx}
        eng.session = {'id': 'a1', 'platform': 'AGY', 'title': 'A1', 'bound': True}

        snap0 = eng.snapshot_state()['status']
        self.assertEqual(snap0['model_config']['agy_model'], 'follow')
        self.assertEqual(snap0['model_config']['agy_effort'], 'follow')
        self.assertEqual(snap0['model_config']['effective_model'], 'model-alpha-high')
        self.assertEqual(snap0['model_config']['effective_effort'], 'high')
        self.assertTrue(snap0['model_catalog']['AGY'])
        self.assertTrue(snap0['model_catalog']['Codex'])

        # Changing AGY config rotates only AGY threads, leaving Codex untouched
        eng.handle_control({'agy_model': 'model-gamma', 'agy_effort': 'xhigh'})
        self.assertEqual(s_agy.route_tracks, {})
        self.assertEqual(s_agy.consult_threads, {})
        self.assertEqual(s_cdx.route_tracks[('realtime', 'Codex', 'codex-alpha')].tid, 'xt-1')
        self.assertEqual(s_cdx.consult_threads, {'c1': 'xc-1'})
        # Clamped to model-gamma max ('high')
        mc = emitted[-1]['status']['model_config']
        self.assertEqual(mc['effective_model'], 'model-gamma-high')
        self.assertEqual(mc['effective_effort'], 'high')

        # Switching to Codex default follow omits effort (reported as 'follow')
        eng.session = {'id': 'x1', 'platform': 'Codex', 'title': 'X1', 'bound': True}
        self.assertEqual(eng._effective_model_effort(s_cdx), ('codex-alpha', None))
        eng.handle_control({'codex_effort': 'low'})
        self.assertEqual(s_cdx.route_tracks, {})
        self.assertEqual(eng._effective_model_effort(s_cdx), ('codex-alpha', 'low'))

    async def test_review_draft_manual_trigger_and_queue_handoff(self):
        emitted: list[dict] = []
        eng = companion.CompanionEngine(emitted.append)
        eng.handle_review_draft({})
        self.assertEqual(emitted[-1]['action'], 'review_draft')
        self.assertFalse(emitted[-1]['ok'])
        self.assertEqual(emitted[-1]['reason'], 'unbound')

        slot = companion.SessionSlot(session_id='rd1', platform='AGY', title='RD', model='model-alpha-high')
        eng.slots['rd1'] = slot
        eng.session = {'id': 'rd1', 'platform': 'AGY', 'title': 'RD', 'bound': True}

        # Empty draft starts immediately with force=True when idle
        spawned: list[tuple[str | None, str | None, bool]] = []
        eng._spawn_observe = lambda ed, slot=None, origin=None, force=False: spawned.append((ed, origin, force))
        eng.handle_review_draft({})
        self.assertTrue(emitted[-1]['ok'])
        self.assertEqual(emitted[-1]['reason'], 'started')
        self.assertEqual(spawned, [(None, 'draft', True)])

        # Non-empty draft starts immediately when idle
        spawned.clear()
        slot.last_editor_text = '先检查并发锁'
        eng.handle_review_draft({})
        self.assertTrue(emitted[-1]['ok'])
        self.assertEqual(emitted[-1]['reason'], 'started')
        self.assertEqual(spawned, [('先检查并发锁', 'draft', True)])

        # When draft observe is busy, queues editor_dirty for immediate next poll_tick handoff
        slot.obs_tasks['draft'] = _BusyTask()
        eng.handle_review_draft({})
        self.assertTrue(emitted[-1]['ok'])
        self.assertEqual(emitted[-1]['reason'], 'queued')
        self.assertTrue(slot.editor_dirty)
        self.assertTrue(slot.obs_dirty)
        self.assertEqual(slot.dirty_since, 0.0)

    async def test_channel_eof_wakes_pending_bound_stdin_and_close_lock(self):
        from channels import AgyChannel, CodexChannel

        # 1. EOF in _read immediately fails pending futures and resets _initialized
        for cls in (AgyChannel, CodexChannel):
            ch = cls()
            writes: list[bytes] = []

            class _FakeStdin:
                def write(self, data): writes.append(data)
                def close(self): pass

            class _EofStdout:
                def __init__(self, first=b''):
                    self._sent = False
                    self._first = first
                async def readline(self):
                    if self._first and not self._sent:
                        self._sent = True
                        return self._first
                    await asyncio.sleep(0.01)
                    return b''

                async def readuntil(self, separator=b'\n'):
                    del separator
                    if self._first and not self._sent:
                        self._sent = True
                        return self._first
                    await asyncio.sleep(0.01)
                    raise asyncio.IncompleteReadError(b'', None)

            class _FakeProc:
                def __init__(self, first=b''):
                    self.returncode = None
                    self.stdin = _FakeStdin()
                    self.stdout = _EofStdout(first)
                def terminate(self): self.returncode = 0
                def kill(self): self.returncode = -9
                async def wait(self): return 0

            try:
                old_proc = _FakeProc(b'{"jsonrpc":"2.0","id":77,"method":"perm/ask","params":{}}\n')
                new_writes: list[bytes] = []
                new_proc = _FakeProc()
                new_proc.stdin.write = lambda d: new_writes.append(d)
                # Point ch.proc to new_proc to prove _read(old_proc) writes rejection strictly to old_proc.stdin
                ch.proc = new_proc
                ch._initialized = True
                fut = asyncio.get_running_loop().create_future()
                ch._pending[999] = fut
                await ch._read(old_proc)
                self.assertEqual(len(writes), 1)
                self.assertEqual(new_writes, [])
                # Because ch.proc was new_proc (not old_proc), old EOF didn't tear down new_proc
                self.assertTrue(ch._initialized)
                self.assertFalse(fut.done())

                # Now simulate EOF on the active proc
                await ch._read(new_proc)
                self.assertFalse(ch._initialized)
                self.assertTrue(fut.done())
                with self.assertRaisesRegex(RuntimeError, 'channel_closed'):
                    fut.result()
            finally:
                await ch.close()

        # 2. CodexChannel.run_turn exits immediately when __channel_closed__ sentinel arrives
        cch = CodexChannel()
        try:
            async def _fake_call(method, **kw):
                asyncio.get_running_loop().call_soon(cch._fail_pending, 'channel_closed')
                return {}
            cch._call = _fake_call
            with self.assertRaisesRegex(RuntimeError, 'channel_closed'):
                await cch.run_turn('t-eof', 'codex-alpha', 'hi', lambda _: None)
        finally:
            await cch.close()

        # 3. close() waits for in-flight start() holding _start_lock so no orphan process escapes
        ach = AgyChannel()
        order: list[str] = []

        class _CloseProc:
            def __init__(self):
                self.returncode = None
                self.stdin = type('S', (), {'write': lambda *_: None, 'close': lambda *_: None})()
                self.stdout = type('O', (), {'readline': self._rl})()
            async def _rl(self):
                await asyncio.sleep(0.2)
                return b''
            def terminate(self):
                self.returncode = 0
                order.append('terminated')
            def kill(self):
                self.returncode = -9
            async def wait(self):
                return 0

        async def _slow_exec(*_a, **_kw):
            order.append('exec_begin')
            await asyncio.sleep(0.05)
            order.append('exec_done')
            return _CloseProc()

        async def _fast_init(*_a, **_kw):
            return {'result': {}}

        ach._call = _fast_init
        with mock.patch('channels.asyncio.create_subprocess_exec', side_effect=_slow_exec), \
             mock.patch.object(companion.locator, 'agy_cli_path', return_value='fake-agy'):
            t_start = asyncio.create_task(ach.start())
            await asyncio.sleep(0.01)
            t_close = asyncio.create_task(ach.close())
            await asyncio.gather(t_start, t_close)
        self.assertEqual(order, ['exec_begin', 'exec_done', 'terminated'])
        self.assertIsNone(ach.proc)
        self.assertFalse(ach._initialized)

    async def test_realtime_trailing_coalesce_and_strict_exemptions(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始重构</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(
                session_id='tm1', platform='AGY', title='TM', model='model-alpha-high',
                record_path=str(log), active_turn_id='agy-1',
            )
            slot.route_tracks[('realtime', 'AGY', 'model-alpha')] = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='tid-1', turn_id='agy-1')
            eng.slots = {'tm1': slot}
            eng.session = {'id': 'tm1', 'platform': 'AGY', 'title': 'TM', 'bound': True}
            spawned: list[dict] = []

            def _fake_spawn(editor_text, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw):
                if origin == 'main':
                    spawned.append({'urgent': urgent, 'since_last': since_last_realtime_s, 'origin': origin})

            eng._spawn_observe = _fake_spawn
            companion.collector.tail_session('AGY', str(log), slot.tail)
            slot.last_tool_update_seq = slot.tail._tool_update_seq
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            def _append_row(obj: dict) -> None:
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps(obj, ensure_ascii=False) + '\n')

            # 1) Regular edit_file + exit=0 stays coalesced within REALTIME_MIN_INTERVAL_S (12s)
            base_t = 100.0
            slot.last_realtime_done_at = base_t
            _append_row({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'src/app.py'}}]})
            _append_row({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 3.0):
                await eng.poll_tick()
            self.assertTrue(slot.obs_dirty)
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(spawned, [])
            # Even past 1.5s merge window, still held until 12s min interval
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 6.0):
                await eng.poll_tick()
            self.assertEqual(spawned, [])
            # Once 12s elapses, trailing coalesce fires once with all accumulated work
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + companion.REALTIME_MIN_INTERVAL_S + 0.1):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertFalse(spawned[-1]['urgent'])

            # 2) Plain text "Error:" with exit=None must NOT bypass min interval (strict failure exemption)
            spawned.clear()
            slot.last_realtime_done_at = base_t + 20.0
            _append_row({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo check'}}]})
            _append_row({'source': 'TOOL', 'type': 'GENERIC', 'content': 'RuntimeError: benign text in stdout'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 22.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 24.0):
                await eng.poll_tick()
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(spawned, [])

            # 3) Delayed structured failure (status='FAILED') breaks through 12s interval immediately
            #    (dirty_since was already 2.5s ago >= 1.5s merge_win, so this very tick dispatches urgently)
            _append_row({'source': 'TOOL', 'type': 'GENERIC', 'status': 'FAILED', 'error': 'permission denied', 'content': 'failed'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 24.5):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertTrue(spawned[-1]['urgent'])

            # 4) Non-zero exit code breaks through 12s interval immediately
            spawned.clear()
            slot.last_realtime_done_at = base_t + 40.0
            _append_row({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest'}}]})
            _append_row({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 1, 'content': '1 failed'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 41.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 42.6):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertTrue(spawned[-1]['urgent'])

            # 5) Zero-exit high-risk commands / global config writes are exempted, read_file hooks.json is NOT
            self.assertFalse(companion._is_high_risk_tool_event({'name': 'read_file', 'summary': '{"Path":"hooks.json"}'}))
            self.assertTrue(companion._is_high_risk_tool_event({'name': 'edit_file', 'summary': '{"Path":"~/.codex/hooks.json"}'}))
            self.assertTrue(companion._is_high_risk_tool_event({'name': 'run_command', 'summary': 'git push origin main'}))
            self.assertTrue(companion._is_high_risk_tool_event({'name': 'run_command', 'summary': 'deploy_v2.ps1 -Action deploy'}))
            spawned.clear()
            slot.last_realtime_done_at = base_t + 60.0
            _append_row({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'git push origin main'}}]})
            _append_row({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'pushed'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 61.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 62.6):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertTrue(spawned[-1]['urgent'])

            # 6) New turn resets last_realtime_done_at (zero-delay first observation)
            spawned.clear()
            slot.last_realtime_done_at = base_t + 80.0
            _append_row({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>下一轮</USER_REQUEST>'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 81.0):
                await eng.poll_tick()
            self.assertEqual(slot.last_realtime_done_at, 0.0)
            self.assertEqual(len(spawned), 1)

            # 7) handin_pending waits 1.5s debounce then breaks through 12s interval immediately
            spawned.clear()
            slot.active_turn_id = slot.tail.turn_id
            slot.last_realtime_done_at = base_t + 100.0
            _append_row({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '已完成修改。'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 101.0):
                await eng.poll_tick()
            self.assertTrue(slot.handin_pending)
            self.assertEqual(spawned, [])
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 102.6):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)

    async def test_high_risk_exemption_survives_long_args_and_escaped_paths(self):
        # 1) AGY write_file with long Content before Path (hooks.json)
        st_agy = companion.collector.TailState()
        companion.collector._parse_agy_row({
            'source': 'MODEL',
            'type': 'PLANNER_RESPONSE',
            'tool_calls': [{
                'name': 'write_file',
                'args': {'Content': 'x' * 400, 'Path': r'C:\Users\Test\.codex\hooks.json'},
            }],
        }, st_agy)
        self.assertTrue(companion._is_high_risk_tool_event(st_agy.tool_events[-1]))

        # 2) AGY edit_file with long Edits before Path (.gemini\config\rules\99_rule.md)
        companion.collector._parse_agy_row({
            'source': 'MODEL',
            'type': 'PLANNER_RESPONSE',
            'tool_calls': [{
                'name': 'edit_file',
                'args': {'Edits': [{'Target': 'a' * 400, 'Replacement': 'b'}], 'Path': r'C:\Users\Test\.gemini\config\rules\99_rule.md'},
            }],
        }, st_agy)
        self.assertTrue(companion._is_high_risk_tool_event(st_agy.tool_events[-1]))

        # Also verify double-backslash escaped summary matching directly
        self.assertTrue(companion._is_high_risk_tool_event({
            'name': 'edit_file',
            'summary': '{"Path": "C:\\\\Users\\\\Test\\\\.gemini\\\\config\\\\rules\\\\99_rule.md"}',
        }))

        # 3) Codex function_call JSON string with long body before path + long cmd ending with git push
        st_cdx = companion.collector.TailState()
        companion.collector._parse_codex_row({
            'type': 'response_item',
            'payload': {
                'type': 'function_call',
                'name': 'write_file',
                'call_id': 'c1',
                'arguments': json.dumps({'content': 'y' * 400, 'path': r'C:\Users\Test\.codex\config.toml'}),
            },
        }, st_cdx)
        self.assertTrue(companion._is_high_risk_tool_event(st_cdx.tool_events[-1]))

        companion.collector._parse_codex_row({
            'type': 'response_item',
            'payload': {
                'type': 'function_call',
                'name': 'exec_command',
                'call_id': 'c2',
                'arguments': json.dumps({'cmd': '# ' + ('z' * 240) + '; git push origin main'}),
            },
        }, st_cdx)
        self.assertTrue(companion._is_high_risk_tool_event(st_cdx.tool_events[-1]))

        # 4) Codex custom_tool_call apply_patch: second file after >300 chars updates hooks.json
        patch_text = (
            '*** Begin Patch\n'
            '*** Update File: src/normal.py\n'
            '@@\n'
            + '\n'.join(f'+line_{i} = "{"v" * 20}"' for i in range(18)) + '\n'
            '*** Update File: C:/Users/Test/.codex/hooks.json\n'
            '@@\n'
            '+{}\n'
            '*** End Patch'
        )
        companion.collector._parse_codex_row({
            'type': 'response_item',
            'payload': {
                'type': 'custom_tool_call',
                'name': 'apply_patch',
                'call_id': 'c3',
                'input': patch_text,
            },
        }, st_cdx)
        self.assertTrue(companion._is_high_risk_tool_event(st_cdx.tool_events[-1]))

        # 5) Codex apply_patch rename line (*** Move to: without "File:") after >300 chars
        move_patch = (
            '*** Begin Patch\n'
            '*** Update File: src/normal.py\n'
            '@@\n'
            + '\n'.join(f'+row_{i} = "{"m" * 20}"' for i in range(18)) + '\n'
            '*** Move to: C:/Users/Test/.codex/hooks.json\n'
            '@@\n'
            '+{}\n'
            '*** End Patch'
        )
        companion.collector._parse_codex_row({
            'type': 'response_item',
            'payload': {
                'type': 'custom_tool_call',
                'name': 'apply_patch',
                'call_id': 'c4',
                'input': move_patch,
            },
        }, st_cdx)
        self.assertTrue(companion._is_high_risk_tool_event(st_cdx.tool_events[-1]))

        # 6) Over-600-char command ending with git push origin main
        companion.collector._parse_codex_row({
            'type': 'response_item',
            'payload': {
                'type': 'function_call',
                'name': 'exec_command',
                'call_id': 'c5',
                'arguments': json.dumps({'cmd': '# ' + ('q' * 720) + '; git push origin main'}),
            },
        }, st_cdx)
        self.assertTrue(companion._is_high_risk_tool_event(st_cdx.tool_events[-1]))

        # 7) Negative cases: long-arg read_file on hooks.json, long-arg write_file on normal file (even if content mentions hooks.json/git push)
        companion.collector._parse_agy_row({
            'source': 'MODEL',
            'type': 'PLANNER_RESPONSE',
            'tool_calls': [
                {'name': 'read_file', 'args': {'Note': 'n' * 300, 'Path': r'C:\Users\Test\.codex\hooks.json'}},
                {'name': 'write_file', 'args': {'Content': 'c' * 400, 'Path': 'src/normal.py'}},
                {'name': 'write_file', 'args': {'Content': ('x' * 250) + ' git push origin main hooks.json', 'Path': 'src/doc.py'}},
            ],
        }, st_agy)
        self.assertFalse(companion._is_high_risk_tool_event(st_agy.tool_events[-3]))
        self.assertFalse(companion._is_high_risk_tool_event(st_agy.tool_events[-2]))
        self.assertFalse(companion._is_high_risk_tool_event(st_agy.tool_events[-1]))

        # 6) End-to-end poll_tick: long-arg AGY write_file to hooks.json breaks 12s interval urgently
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>更新配置</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(
                session_id='hr1', platform='AGY', title='HR', model='model-alpha-high',
                record_path=str(log), active_turn_id='agy-1',
            )
            slot.route_tracks[('realtime', 'AGY', 'model-alpha')] = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='tid-1', turn_id='agy-1')
            eng.slots = {'hr1': slot}
            eng.session = {'id': 'hr1', 'platform': 'AGY', 'title': 'HR', 'bound': True}
            spawned: list[dict] = []
            eng._spawn_observe = lambda ed, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw: (
                spawned.append({'urgent': urgent, 'since_last': since_last_realtime_s, 'origin': origin}) if origin == 'main' else None
            )
            companion.collector.tail_session('AGY', str(log), slot.tail)
            slot.last_tool_update_seq = slot.tail._tool_update_seq
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            base_t = 200.0
            slot.last_realtime_done_at = base_t
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [{'name': 'write_file', 'args': {'Content': 'w' * 400, 'Path': r'C:\Users\Test\.codex\hooks.json'}}],
                }, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'written'}, ensure_ascii=False) + '\n')
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 1.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 2.6):
                await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertTrue(spawned[-1]['urgent'])

    async def test_no_urgent_cascade_from_old_tools_and_no_back_to_back_handin(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>测试两项止血</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            seen_calls: list[dict] = []

            class _FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'hem-agy'
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    on_delta('FOCUS: 检查\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            eng.agy = _FakeAgy()
            slot = companion.SessionSlot(
                session_id='hm1', platform='AGY', title='HM', model='model-alpha-high',
                record_path=str(log), active_turn_id='agy-1',
            )
            slot.route_tracks[('realtime', 'AGY', 'model-alpha')] = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='hem-agy', turn_id='agy-1')
            eng.slots = {'hm1': slot}
            eng.session = {'id': 'hm1', 'platform': 'AGY', 'title': 'HM', 'bound': True}
            orig_spawn = eng._spawn_observe

            def _rec_spawn(ed, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw):
                if origin == 'main':
                    seen_calls.append({'urgent': urgent, 'since_last': since_last_realtime_s, 'origin': origin, 'in_progress': slot.tail.in_progress})

            eng._spawn_observe = _rec_spawn
            companion.collector.tail_session('AGY', str(log), slot.tail)
            slot.last_tool_update_seq = slot.tail._tool_update_seq
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            def _append(obj: dict) -> None:
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps(obj, ensure_ascii=False) + '\n')

            # --- Part 1: Old failed / high-risk tools must NOT cascade urgent to subsequent normal tools ---
            base_t = 300.0
            slot.last_realtime_done_at = base_t
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest'}}]})
            _append({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 1, 'content': 'fail'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 1.0):
                await eng.poll_tick()
            self.assertTrue(slot.dirty_urgent)
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 2.6):
                await eng.poll_tick()
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[-1]['urgent'])

            # High-risk command call fires urgent on arrival
            seen_calls.clear()
            slot.last_realtime_done_at = base_t + 10.0
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'git push origin main'}}]})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 11.0):
                await eng.poll_tick()
            self.assertTrue(slot.dirty_urgent)
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 12.6):
                await eng.poll_tick()
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[-1]['urgent'])

            # High-risk command completes with exit=0 -> must NOT re-trigger urgent
            seen_calls.clear()
            slot.last_realtime_done_at = base_t + 20.0
            _append({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'pushed ok'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 21.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 23.0):
                await eng.poll_tick()
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(seen_calls, [])

            # Three normal read/edit tools returning exit=0 while old fail/high-risk remain in last 6 tools -> NO urgent cascade
            for k, tname in enumerate(('read_file', 'edit_file', 'read_file')):
                _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': tname, 'args': {'Path': f'src/f{k}.py'}}]})
                _append({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'})
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 24.0 + k):
                    await eng.poll_tick()
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(seen_calls, [])

            # stop_hook_blocked (exit=1) and read_file structured error must NOT trigger dirty_urgent
            slot.last_realtime_done_at = base_t + 25.0
            _append({'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': '<SYSTEM_MESSAGE>\nStop hook blocked termination: 补充说明\n</SYSTEM_MESSAGE>'})
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'src/nope.py'}}]})
            _append({'source': 'TOOL', 'type': 'GENERIC', 'status': 'ERROR', 'error': 'denied', 'content': 'denied'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 26.0):
                await eng.poll_tick()
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(seen_calls, [])

            # Delayed structured failure on a real execution tool MUST still fire urgent immediately
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo x'}}]})
            _append({'source': 'TOOL', 'type': 'GENERIC', 'status': 'FAILED', 'error': 'boom', 'content': 'boom'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 27.5):
                await eng.poll_tick()
            self.assertEqual(len(seen_calls), 1)
            self.assertTrue(seen_calls[-1]['urgent'])

            # --- Part 2: False-stop debounce cancels handin; real handin refreshes cooldown to stop back-to-back realtime ---
            seen_calls.clear()
            slot.last_realtime_done_at = base_t + 40.0
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '阶段小结。'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 41.0):
                await eng.poll_tick()
            self.assertTrue(slot.handin_pending)
            self.assertEqual(seen_calls, [])
            # Tool starts 0.5s later -> cancels false handin cleanly
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'src/next.py'}}]})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 41.5):
                await eng.poll_tick()
            self.assertFalse(slot.handin_pending)
            self.assertEqual(slot.handin_since, 0.0)
            self.assertEqual(seen_calls, [])

            # Real stop held past 1.5s fires handin once; running real _run_observe updates last_realtime_done_at
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '全部完成。'})
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 50.0):
                await eng.poll_tick()
            self.assertTrue(slot.handin_pending)
            self.assertEqual(seen_calls, [])
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 51.6):
                await eng.poll_tick()
            self.assertEqual(len(seen_calls), 1)
            self.assertFalse(seen_calls[-1]['in_progress'])

            slot.last_realtime_done_at = 0.0
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertFalse(slot.handin_pending)
            self.assertGreater(slot.last_realtime_done_at, 0.0)

            # Same-turn normal delta 1.0s after handin completion must be held by 12s min interval (no back-to-back realtime)
            seen_calls.clear()
            done_ts = slot.last_realtime_done_at
            _append({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'src/after.py'}}]})
            with mock.patch.object(companion.time, 'monotonic', return_value=done_ts + 1.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=done_ts + 3.0):
                await eng.poll_tick()
            self.assertEqual(seen_calls, [])

            # New turn still resets last_realtime_done_at for zero-delay first observation
            _append({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>新轮次</USER_REQUEST>'})
            with mock.patch.object(companion.time, 'monotonic', return_value=done_ts + 4.0):
                await eng.poll_tick()
            self.assertEqual(slot.last_realtime_done_at, 0.0)
            self.assertEqual(len(seen_calls), 1)
            eng._spawn_observe = orig_spawn

    async def test_idle_session_retires_after_one_hour_without_heartbeat(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudge'
            fg_log = td_p / 'fg.jsonl'
            bg_log = td_p / 'bg.jsonl'
            renew_log = td_p / 'renew.jsonl'
            busy_log = td_p / 'busy.jsonl'
            for p, txt in (
                (fg_log, '前台会话'),
                (bg_log, '后台闲置会话'),
                (renew_log, '后台续命会话'),
                (busy_log, '后台忙碌会话'),
            ):
                p.write_text(
                    json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>{txt}</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                    encoding='utf-8',
                )

            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
            base_t = 1000.0
            fg = companion.SessionSlot(session_id='fg-1', platform='AGY', title='FG', model='m', record_path=str(fg_log), last_activity_at=base_t)
            bg = companion.SessionSlot(session_id='bg-idle', platform='AGY', title='BG-Idle', model='m', record_path=str(bg_log), last_activity_at=base_t, auto_discovered=True)
            rn = companion.SessionSlot(session_id='bg-renew', platform='AGY', title='BG-Renew', model='m', record_path=str(renew_log), last_activity_at=base_t)
            bz = companion.SessionSlot(session_id='bg-busy', platform='AGY', title='BG-Busy', model='m', record_path=str(busy_log), last_activity_at=base_t, active_ops=1)
            for s in (fg, bg, rn, bz):
                companion.collector.tail_session('AGY', s.record_path, s.tail)
                s.last_stat = (Path(s.record_path).stat().st_size, Path(s.record_path).stat().st_mtime_ns)
                s.handin_done_sig = (s.tail.turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx)
                eng.slots[s.session_id] = s
            eng.session = {'id': 'fg-1', 'platform': 'AGY', 'title': 'FG', 'bound': True}
            eng._spawn_observe = lambda *a, **kw: None

            # Seed user-visible draft risk opinion, rejected direction, done_key, discussion, seen_risk, and nudge file on bg-idle
            rec = eng.store.apply('bg-idle', 'agy-1', 'observe', companion.ParseResult('opinion', 'r1', 'risk', '后台高危提醒', '详情', nudge=True), oid='r1', origin='draft', source_track='draft')
            eng.store.rejected['bg-idle'] = ['已忽略方向']
            eng.store.mark_done('bg-idle', 'agy-1', 'pkt-1')
            eng.discussions['bg-idle'] = {'t1': [{'role': 'user', 'content': 'hi'}]}
            bg.sent_disc_total = 1
            bg.seen_disc_total = 1
            eng._seen_risks.add(('bg-idle', 'r0', 'oldrev'))
            nudge_hook.write_nudge('bg-idle', 'agy-1', 'r1', '测试轻拍', '依据', nudge_dir=nudge_dir, revision=rec['revision'], platform='AGY')
            eng.emit(eng.snapshot_state())
            self.assertEqual(len(emitted[-1]['status']['background_risks']), 1)

            # 1) At 3000s, bg-renew gets new log activity (heartbeat) -> extends lifetime
            with renew_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'x.py'}}]}) + '\n')
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 3000.0):
                await eng.poll_tick()
            self.assertEqual(rn.last_activity_at, base_t + 3000.0)
            # Clear pending obs_dirty on bg-renew so its subsequent idle period can actually retire
            rn.obs_dirty = False
            rn.main_dirty = False

            # 2) At 3599s (< 3600s), bg-idle is still alive
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + companion.SESSION_IDLE_RETIRE_S - 1.0):
                await eng.poll_tick()
            self.assertIn('bg-idle', eng.slots)

            # 3) At 3601s (>= 3600s), bg-idle retires completely; fg-1, bg-renew, bg-busy stay alive
            emitted.clear()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + companion.SESSION_IDLE_RETIRE_S + 1.0):
                await eng.poll_tick()
            self.assertNotIn('bg-idle', eng.slots)
            self.assertIn('fg-1', eng.slots)
            self.assertIn('bg-renew', eng.slots)
            self.assertIn('bg-busy', eng.slots)
            self.assertNotIn('bg-idle', eng.store._items)
            self.assertEqual(eng.store.rejected.get('bg-idle'), ['已忽略方向'])
            self.assertFalse(any(k[0] == 'bg-idle' for k in eng.store.done_keys))
            self.assertNotIn('bg-idle', eng.discussions)
            self.assertFalse(any(k[0] == 'bg-idle' for k in eng._seen_risks))
            self.assertEqual(nudge_hook._peek_queue_count('bg-idle', nudge_dir=nudge_dir, platform='AGY'), (False, 0))
            self.assertTrue(emitted and emitted[-1]['status']['background_risks'] == [])

            # 4) bg-renew stays alive at 6000s (3000s since heartbeat), retires at 6601s (3601s since heartbeat)
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 6000.0):
                await eng.poll_tick()
            self.assertIn('bg-renew', eng.slots)
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 6601.0):
                await eng.poll_tick()
            self.assertNotIn('bg-renew', eng.slots)
            self.assertIn('fg-1', eng.slots)
            self.assertIn('bg-busy', eng.slots)

            # 5) Switching back to retired session via bind_snapshot rebuilds slot cleanly
            fake_match = {'id': 'bg-idle', 'title': 'BG-Idle', 'model': 'm', 'cwd': str(td_p), 'profile': None, 'path': str(bg_log)}
            with mock.patch.object(companion.locator, 'match_live_thread', return_value=fake_match):
                await eng.bind_snapshot({'platform': 'AGY', 'title': 'BG-Idle', 'text': ''})
            self.assertIn('bg-idle', eng.slots)
            self.assertEqual(eng.session['id'], 'bg-idle')

    async def test_task_routes_cross_platform_isolation_and_same_model_effort_reuse(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_src.jsonl'
            nudge_dir = Path(td) / 'nudge'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跨平台路由测试</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            cdx_calls: list[dict] = []
            agy_calls: list[dict] = []
            agy_eff_sets: list[tuple[str, str]] = []

            class _FakeCdx:
                def __init__(self, profile=None):
                    self.profile = profile
                    self.n = 0
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.n += 1
                    cdx_calls.append({'op': 'open', 'model': model, 'profile': self.profile, 'contract': contract[:12]})
                    return f'cdx-t-{self.n}'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    cdx_calls.append({'op': 'turn', 'tid': tid, 'model': model, 'effort': effort, 'text': text})
                    on_delta('FOCUS: 执行盯梢\nNUDGE: 检查关键改动\n\n核对核心路径\n\n详情依据')
                    return {'ttft': 0.01, 'total': 0.02, 'usage': {}}

            class _FakeAgy:
                def __init__(self):
                    self.n = 0
                    self._session_effort: dict[str, str] = {}
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.n += 1
                    sid = f'agy-s-{self.n}'
                    if effort:
                        self._session_effort[sid] = effort
                    agy_calls.append({'op': 'open', 'model': model, 'effort': effort, 'sid': sid})
                    return sid
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    if effort and sid in self._session_effort and self._session_effort[sid] != effort:
                        agy_eff_sets.append((sid, effort))
                        self._session_effort[sid] = effort
                    agy_calls.append({'op': 'turn', 'sid': sid, 'model': model, 'effort': effort, 'text': text})
                    on_delta('FOCUS: 交卷把关\n交卷核查完成\n\n一切稳妥\n\n详情')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
            cdx = _FakeCdx(profile=None)
            agy = _FakeAgy()
            eng.codex_channels[None] = cdx
            eng.agy = agy
            slot = companion.SessionSlot(
                session_id='rt-src', platform='AGY', title='RT', model='model-alpha-high',
                record_path=str(log), cwd=td,
            )
            eng.slots = {'rt-src': slot}
            eng.session = {'id': 'rt-src', 'platform': 'AGY', 'title': 'RT', 'bound': True}
            companion.collector.tail_session('AGY', str(log), slot.tail)

            ctrl_events: list[dict] = []
            _orig_log_event = companion.trace_log.log_event

            def _cap_log(src, cat, ev, *args, **kwargs):
                if ev == 'control_changed':
                    ctrl_events.append(dict(kwargs.get('data') or {}))
                return _orig_log_event(src, cat, ev, *args, **kwargs)

            # 1) Cross-platform: AGY source window routes realtime->Codex(codex-beta,low), handin->AGY(model-beta,high), draft/consult->Codex(codex-alpha,high)
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=_cap_log), \
                 mock.patch.object(eng, '_agy_catalog', return_value=[{'id': 'model-beta', 'name': 'Model Beta', 'efforts': ['low', 'medium', 'high']}]), \
                 mock.patch.object(eng, '_codex_catalog', return_value=[
                     {'id': 'codex-beta', 'name': 'codex-beta', 'efforts': ['low', 'medium', 'high']},
                     {'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['low', 'medium', 'high']},
                 ]):
                eng.handle_control({
                    'task_routes': {
                        'AGY': {
                            'realtime': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'low'},
                            'handin': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'},
                            'draft': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'},
                            'consult': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'},
                        },
                    },
                })
                self.assertEqual(ctrl_events[-1]['task_routes']['AGY']['realtime'], {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'low'})
                self.assertIn('AGY:realtime', ctrl_events[-1]['route_groups_reset'])
                self.assertIn('AGY:handin', ctrl_events[-1]['route_groups_reset'])
                # Realtime step runs on Codex and writes nudge strictly to source_platform='AGY'
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'src/core_fix.py'}}]}) + '\n')
                    f.write(json.dumps({'source': 'TOOL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'edited'}) + '\n')
                companion.collector.tail_session('AGY', str(log), slot.tail)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                cdx_turns = [c for c in cdx_calls if c['op'] == 'turn']
                self.assertEqual(len(cdx_turns), 1)
                self.assertEqual((cdx_turns[0]['model'], cdx_turns[0]['effort']), ('codex-beta', 'low'))
                self.assertEqual(nudge_hook._peek_queue_count('rt-src', nudge_dir=nudge_dir, platform='AGY'), (True, 1))
                self.assertEqual(nudge_hook._peek_queue_count('rt-src', nudge_dir=nudge_dir, platform='Codex'), (False, 0))

                # Handin step runs on AGY and MUST see the intermediate core_fix.py edit (no cursor gap!)
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '已修改完毕。'}) + '\n')
                companion.collector.tail_session('AGY', str(log), slot.tail)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                agy_turns = [c for c in agy_calls if c['op'] == 'turn']
                self.assertEqual(len(agy_turns), 1)
                # Group D: handin strips execution steps (core_fix.py) to spill file while preserving realtime correction and cursor continuity
                self.assertIn('[实时轨纠正]', agy_turns[0]['text'])
                self.assertNotIn('core_fix.py', agy_turns[0]['text'])
                import re
                m_spill = re.search(r'完整本轮记录在：([^\s，]+)', agy_turns[0]['text'])
                self.assertIsNotNone(m_spill)
                self.assertIn('core_fix.py', Path(m_spill.group(1)).read_text(encoding='utf-8'))
                self.assertEqual(agy_turns[0]['effort'], 'high')

                # Draft & Consult cross-route to Codex(codex-alpha, high)
                await eng._run_observe(slot.session_gen, '先检查并发锁', slot=slot, origin='draft')
                await eng.handle_ask({'prompt': '给我独立判断', 'angle': 'free', 'thread_id': 'c-xplat'})
                cdx_turns = [c for c in cdx_calls if c['op'] == 'turn']
                self.assertEqual(len(cdx_turns), 3)
                self.assertEqual((cdx_turns[1]['model'], cdx_turns[1]['effort']), ('codex-alpha', 'high'))
                self.assertEqual((cdx_turns[2]['model'], cdx_turns[2]['effort']), ('codex-alpha', 'high'))

                # 2) Effort-only change on consult must NOT drop main observe tracks; target change on consult clears only consult
                prev_main_tracks = dict(slot.route_tracks)
                eng.handle_control({'task_routes': {'AGY': {'realtime': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'medium'}}}})
                self.assertEqual(ctrl_events[-1]['task_routes']['AGY']['realtime']['effort'], 'medium')
                self.assertEqual(ctrl_events[-1]['route_groups_reset'], [])
                self.assertEqual(set(slot.route_tracks.keys()), set(prev_main_tracks.keys()))
                eng.handle_control({'task_routes': {'AGY': {'consult': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'}}}})
                self.assertEqual(slot.consult_threads, {})
                self.assertEqual(set(slot.route_tracks.keys()), set(prev_main_tracks.keys()))

                # 3) Same AGY model with different effort between realtime(low) and handin(high) keeps separate track sessionIds;
                # only realtime changed config so handin reuses its warm session without resetting or calling effort switch
                agy_calls.clear(); agy_eff_sets.clear()
                eng.handle_control({
                    'task_routes': {
                        'AGY': {
                            'realtime': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'low'},
                            'handin': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'},
                        },
                    },
                })
                slot.tail.in_progress = True
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'src/reuse.py'}}]}) + '\n')
                companion.collector.tail_session('AGY', str(log), slot.tail)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                slot.tail.in_progress = False
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '再交卷。'}) + '\n')
                companion.collector.tail_session('AGY', str(log), slot.tail)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                agy_opens = [c for c in agy_calls if c['op'] == 'open']
                agy_turns = [c for c in agy_calls if c['op'] == 'turn']
                self.assertEqual(len(agy_opens), 1)
                self.assertEqual(agy_opens[0]['effort'], 'low')
                self.assertEqual(len(agy_turns), 2)
                self.assertNotEqual(agy_turns[0]['sid'], agy_turns[1]['sid'])
                self.assertEqual((agy_turns[0]['effort'], agy_turns[1]['effort']), ('low', 'high'))
                self.assertEqual(agy_eff_sets, [])


    async def test_multitrack_realtime_cooldown_exemptions_and_handin(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'cdx_src.jsonl'
            nudge_dir = Path(td) / 'nudge'
            log.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '多轨冷却测试'}]}}) + '\n',
                encoding='utf-8',
            )
            agy_turns: list[dict] = []

            class _FakeAgy:
                def __init__(self):
                    self.n = 0
                    self._session_effort: dict[str, str] = {}
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.n += 1
                    sid = f'agy-mt-{self.n}'
                    if effort:
                        self._session_effort[sid] = effort
                    return sid
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    agy_turns.append({'sid': sid, 'model': model, 'effort': effort, 'text': text})
                    on_delta('FOCUS: 多轨核查\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
            _use_tail_snap(self, eng)
            eng.agy = _FakeAgy()
            slot = companion.SessionSlot(
                session_id='mt-cdx', platform='Codex', title='MT', model='codex-beta',
                record_path=str(log), cwd=td,
            )
            eng.slots = {'mt-cdx': slot}
            eng.session = {'id': 'mt-cdx', 'platform': 'Codex', 'title': 'MT', 'bound': True}
            companion.collector.tail_session('Codex', str(log), slot.tail)
            slot.last_tool_update_seq = slot.tail._tool_update_seq
            slot.tail.in_progress = True

            # Seed one discussion message to verify multi-track updates s.sent_disc_total too.
            eng.discussions['mt-cdx'] = {'t1': [{'role': 'user', 'content': '先聊一句'}]}

            with mock.patch.object(eng, '_agy_catalog', return_value=[{'id': 'model-beta', 'name': 'Model Beta', 'efforts': ['low', 'medium', 'high']}]):
                eng.handle_control({'task_routes': {'Codex': {'realtime': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'low'}}}})
                def _append(obj: dict) -> None:
                    with log.open('a', encoding='utf-8') as f:
                        f.write(json.dumps(obj, ensure_ascii=False) + '\n')

                # First realtime run executes strictly on AGY realtime track
                _append({'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c1', 'name': 'apply_patch', 'arguments': '*** Begin Patch\n*** Update File: src/a.py\n*** End Patch'}})
                _append({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Exit code: 0\nok'}})
                companion.collector.tail_session('Codex', str(log), slot.tail)
                slot.last_tool_update_seq = slot.tail._tool_update_seq
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(len(agy_turns), 1)
                self.assertEqual(list(slot.route_tracks.keys()), [('realtime', 'AGY', 'model-beta')])
                self.assertEqual(slot.active_turn_id, slot.tail.turn_id)
                self.assertEqual(slot.sent_disc_total, 1)

                # Switch _spawn_observe to recorder for deterministic poll_tick assertions
                spawned: list[dict] = []
                eng._spawn_observe = lambda editor_text, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw: (
                    spawned.append({'urgent': urgent, 'since_last': since_last_realtime_s, 'origin': origin}) if origin == 'main' else None
                )
                slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)

                # 1) Regular edit within 12s MUST stay coalesced (no back-to-back shortcut!)
                base_t = 200.0
                slot.last_realtime_done_at = base_t
                _append({'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c2', 'name': 'apply_patch', 'arguments': '*** Begin Patch\n*** Update File: src/b.py\n*** End Patch'}})
                _append({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c2', 'output': 'Exit code: 0\nok'}})
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 0.5):
                    await eng.poll_tick()
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 5.0):
                    await eng.poll_tick()
                self.assertEqual(spawned, [])
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + companion.REALTIME_MIN_INTERVAL_S + 0.2):
                    await eng.poll_tick()
                self.assertEqual(len(spawned), 1)
                self.assertFalse(spawned[0]['urgent'])

                # 2) Real non-zero exit breaks through 12s interval immediately
                spawned.clear()
                slot.last_realtime_done_at = base_t + 20.0
                _append({'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c3', 'name': 'exec_command', 'arguments': json.dumps({'cmd': 'pytest'})}})
                _append({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c3', 'output': 'Exit code: 1\nFAIL'}})
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 20.5):
                    await eng.poll_tick()
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 22.1):
                    await eng.poll_tick()
                self.assertEqual(len(spawned), 1)
                self.assertTrue(spawned[0]['urgent'])

                # 3) High-risk command (rm -rf, exit 0) breaks through 12s interval immediately
                spawned.clear()
                slot.last_realtime_done_at = base_t + 40.0
                _append({'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c4', 'name': 'exec_command', 'arguments': json.dumps({'cmd': 'rm -rf build_old'})}})
                _append({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c4', 'output': 'Exit code: 0\nok'}})
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 40.5):
                    await eng.poll_tick()
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 42.1):
                    await eng.poll_tick()
                self.assertEqual(len(spawned), 1)
                self.assertTrue(spawned[0]['urgent'])

                # 4) handin during realtime 12s cooldown is NOT swallowed once HANDIN_DEBOUNCE_S elapses
                spawned.clear()
                slot.last_realtime_done_at = base_t + 60.0
                _append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': '已完工。'}})
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 61.0):
                    await eng.poll_tick()
                self.assertEqual(spawned, [])
                with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 61.0 + companion.HANDIN_DEBOUNCE_S + 0.1):
                    await eng.poll_tick()
                self.assertEqual(len(spawned), 1)
                self.assertEqual(spawned[0]['origin'], 'main')
                self.assertTrue(slot.handin_pending)


    async def test_platform_bucketed_task_routes_isolation_and_soft_cross_platform(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            s_agy = companion.SessionSlot(session_id='b-agy', platform='AGY', title='AGY', model='model-alpha-high')
            s_cdx = companion.SessionSlot(session_id='b-cdx', platform='Codex', title='CDX', model='codex-beta')
            s_agy_rt = companion.ThreadTrack(provider='AGY', model='model-alpha', tid='agy-hot-1')
            s_cdx_rt = companion.ThreadTrack(provider='Codex', model='codex-beta', tid='cdx-hot-1')
            s_agy.route_tracks[('realtime', 'AGY', 'model-alpha')] = s_agy_rt
            s_cdx.route_tracks[('realtime', 'Codex', 'codex-beta')] = s_cdx_rt
            eng.slots = {'b-agy': s_agy, 'b-cdx': s_cdx}
            eng.session = {'id': 'b-agy', 'platform': 'AGY', 'title': 'AGY', 'bound': True}

            with mock.patch.object(eng, '_agy_catalog', return_value=[
                {'id': 'model-beta', 'name': 'Model Beta', 'efforts': ['low', 'medium', 'high']},
                {'id': 'model-alpha', 'name': 'Model Alpha', 'efforts': ['low', 'medium', 'high']},
            ]), mock.patch.object(eng, '_codex_catalog', return_value=[
                {'id': 'codex-beta', 'name': 'codex-beta', 'efforts': ['low', 'medium', 'high']},
                {'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['low', 'medium', 'high']},
            ]):
                ctrl_events: list[dict] = []
                _orig = companion.trace_log.log_event
                def _cap(src, cat, ev, *a, **kw):
                    if ev == 'control_changed':
                        ctrl_events.append(dict(kw.get('data') or {}))
                    return _orig(src, cat, ev, *a, **kw)
                with mock.patch.object(companion.trace_log, 'log_event', side_effect=_cap):
                    eng.handle_control({
                        'task_routes': {
                            'Codex': {
                                'realtime': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'low'},
                                'handin': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'high'},
                            },
                        },
                    })
                    # Re-seed Codex hot thread, then modify ONLY AGY bucket.
                    s_cdx_rt = companion.ThreadTrack(provider='Codex', model='codex-beta', tid='cdx-hot-1')
                    s_cdx.route_tracks[('realtime', 'Codex', 'codex-beta')] = s_cdx_rt
                    eng.handle_control({
                        'task_routes': {
                            'AGY': {
                                'realtime': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'low'},
                                'handin': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'},
                                'consult': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'},
                            },
                        },
                    })
                # Changing AGY bucket reset AGY tracks per mode while preserving Codex hot thread!
                self.assertEqual(ctrl_events[-1]['route_groups_reset'], ['AGY:consult', 'AGY:handin', 'AGY:realtime'])
                self.assertEqual(s_agy.route_tracks, {})
                self.assertEqual(s_cdx.route_tracks[('realtime', 'Codex', 'codex-beta')].tid, 'cdx-hot-1')
                # Each platform resolves strictly from its own bucket; AGY consult still allows soft cross-platform Codex.
                self.assertEqual(eng._resolve_task_route('realtime', s_agy), ('AGY', 'model-beta-low', 'low'))
                self.assertEqual(eng._resolve_task_route('handin', s_agy), ('AGY', 'model-beta-high', 'high'))
                self.assertEqual(eng._resolve_task_route('consult', s_agy), ('Codex', 'codex-alpha', 'high'))
                self.assertEqual(eng._resolve_task_route('realtime', s_cdx), ('Codex', 'codex-beta', 'low'))
                self.assertEqual(eng._resolve_task_route('handin', s_cdx), ('Codex', 'codex-beta', 'high'))
                # Snapshot exposes two-level buckets
                snap = eng.snapshot_state()
                self.assertEqual(set(snap['status']['model_config']['task_routes'].keys()), {'AGY', 'Codex'})


    async def test_agy_channel_clears_effort_cache_and_logs_effort_switch_failure(self):
        self.assertGreaterEqual(channels.AGY_IDLE_TIMEOUT_S, 90)
        self.assertGreaterEqual(channels.AGY_MAX_TURN_TIMEOUT_S, 120)
        ch = channels.AgyChannel()
        try:
            ch._session_effort['sid-1'] = 'low'
            await ch.close()
            self.assertEqual(ch._session_effort, {})

            ch = channels.AgyChannel()
            ch._session_effort['sid-2'] = 'low'
            logged: list[tuple[str, dict]] = []
            timeouts: list[float] = []

            async def _fake_call(method, params, timeout=30):
                if method == 'session/set_config_option':
                    raise RuntimeError('effort switch unsupported')
                if method == 'session/prompt':
                    timeouts.append(timeout)
                    return {'result': {'usage': {}}}
                return {'result': {}}

            with mock.patch.object(ch, '_call', side_effect=_fake_call), \
                 mock.patch.object(channels.trace_log, 'log_event', side_effect=lambda src, cat, ev, *a, **kw: logged.append((ev, dict(kw.get('data') or {})))):
                res = await ch.run_turn('sid-2', 'model-alpha-high', 'hi', lambda _: None, effort='high')
            self.assertEqual(res['sid'], 'sid-2')
            self.assertEqual(timeouts, [channels.AGY_TURN_TIMEOUT_S])
            self.assertEqual(ch._session_effort['sid-2'], 'low')
            ev_names = [e for e, _ in logged]
            self.assertIn('agy_effort_switch_failed', ev_names)
            ev_data = dict(logged)['agy_effort_switch_failed']
            self.assertEqual(ev_data['sid'], 'sid-2')
            self.assertEqual(ev_data['effort'], 'high')
            self.assertEqual(ev_data['error_type'], 'RuntimeError')
        finally:
            await ch.close()

    async def test_cross_platform_codex_reuses_active_codex_profile(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            s_agy = companion.SessionSlot(session_id='cp-agy', platform='AGY', title='AGY', model='model-alpha-high')
            # No active Codex slot -> falls back to None (default ~/.codex)
            eng.slots = {'cp-agy': s_agy}
            self.assertIsNone(eng._resolve_codex_profile(s_agy))

            s_cdx_old = companion.SessionSlot(
                session_id='cp-cdx-1', platform='Codex', title='Old', model='codex-beta',
                profile='.codex-old', last_activity_at=10.0,
            )
            s_cdx_active = companion.SessionSlot(
                session_id='cp-cdx-2', platform='Codex', title='Active', model='codex-beta',
                profile='.codex-active', last_activity_at=100.0,
            )
            eng.slots['cp-cdx-1'] = s_cdx_old
            eng.slots['cp-cdx-2'] = s_cdx_active
            self.assertEqual(eng._resolve_codex_profile(s_agy), '.codex-active')
            self.assertEqual(eng._resolve_codex_profile(s_cdx_old), '.codex-old')

            # Cross-platform observe/ask reuses eng.codex_channels['.codex-active'] instead of spawning profile=None.
            ensured_profiles: list[str | None] = []
            orig_ensure = eng._ensure_codex

            class _FakeCdx:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'cdx-reuse-t1'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    on_delta('跨平台答复。')
                    return {'ttft': 0.01, 'total': 0.02, 'usage': {}}

            async def _spy_ensure(profile=None, *, ctx_key=''):
                ensured_profiles.append(profile)
                if profile not in eng.codex_channels:
                    eng.codex_channels[profile] = _FakeCdx()
                return eng.codex_channels[profile]

            eng._ensure_codex = _spy_ensure
            eng.session = {'id': 'cp-agy', 'platform': 'AGY', 'title': 'AGY', 'bound': True}
            with mock.patch.object(eng, '_codex_catalog', return_value=[{'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['high']}]):
                eng.handle_control({'task_routes': {'AGY': {'consult': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'}}}})
                await eng.handle_ask({'prompt': '跨平台复用账号', 'angle': 'free', 'thread_id': 'c-prof'})
            self.assertEqual(ensured_profiles, ['.codex-active'])
            self.assertNotIn(None, eng.codex_channels)
            self.assertIn('.codex-active', eng.codex_channels)
            # Switching active Codex slot to default (profile=None) must win and rotate consult thread.
            s_cdx_default = companion.SessionSlot(
                session_id='cp-cdx-def', platform='Codex', title='Def', model='codex-beta',
                profile=None, last_activity_at=200.0,
            )
            eng.slots['cp-cdx-def'] = s_cdx_default
            self.assertIsNone(eng._resolve_codex_profile(s_agy))
            with mock.patch.object(eng, '_codex_catalog', return_value=[{'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['high']}]):
                await eng.handle_ask({'prompt': '切回默认账号', 'angle': 'free', 'thread_id': 'c-prof'})
            self.assertEqual(ensured_profiles, ['.codex-active', None])
            self.assertEqual(eng.slots['cp-agy'].consult_meta['c-prof'], ('Codex', 'codex-alpha', '.codex'))
            eng._ensure_codex = orig_ensure

    async def test_batch2_no_typing_broadcast_single_rcpt_scan_and_timeliness_telemetry(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            nd = Path(td) / 'nudge'
            log_dir = Path(td) / 'logs'
            emitted = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=nd)
            slot = companion.SessionSlot(
                session_id='b2-s1', platform='AGY', title='Batch2', model='model-beta-high',
                record_path=str(Path(td) / 'missing.jsonl'),
            )
            slot.tail.turn_id = 'agy-1'
            slot.tail.in_progress = True
            slot.tail.tool_events.extend([{'name': 'run_command', 'summary': 's1', 'exit': 0}] * 3)
            eng.slots = {'b2-s1': slot}
            eng.session = {'id': 'b2-s1', 'platform': 'AGY', 'title': 'Batch2', 'bound': True}

            # 1. Typing across 4-char ghost boundary must NOT trigger extra snapshot_state broadcast
            with mock.patch.object(companion.locator, 'match_live_thread', return_value={
                'id': 'b2-s1', 'title': 'Batch2', 'model': 'model-beta-high', 'cwd': '', 'profile': None, 'path': slot.record_path,
            }):
                slot.last_editor_text = 'abc'
                emitted.clear()
                await eng.bind_snapshot({'platform': 'AGY', 'title': 'Batch2', 'text': 'abcdef', 'ime_composing': False})
                self.assertEqual([e for e in emitted if e.get('type') == 'state'], [])

            # 2. poll_tick scans receipt dir exactly once across multiple slots
            slot2 = companion.SessionSlot(
                session_id='b2-s2', platform='Codex', title='Batch2B', model='codex-beta',
                record_path=str(Path(td) / 'missing2.jsonl'),
            )
            eng.slots['b2-s2'] = slot2
            with mock.patch.object(companion.nudge_hook, 'list_receipt_files', wraps=companion.nudge_hook.list_receipt_files) as spy_ls:
                await eng.poll_tick()
                self.assertEqual(spy_ls.call_count, 1)

            # 3. Enqueue -> inject -> receipt poll records tools_advanced_since_enqueue & queue_wait_ms
            with mock.patch.dict(os.environ, {'SECONDLOOK_LOG_DIR': str(log_dir), 'SECONDLOOK_LOG_LEVEL': 'full'}, clear=False):
                rec = eng.store.apply(
                    'b2-s1', 'agy-1', 'observe',
                    companion.ParseResult(action='opinion', priority='risk', summary='及时性核查', body='b2.py:1'),
                    oid='op-t2', origin='main', audience='ai',
                )
                self.assertIsNotNone(rec)
                self.assertTrue(eng.maybe_nudge(
                    'b2-s1', 'agy-1', rec, True, True, origin='main', platform='AGY',
                    enqueued_tool_count=3, observe_elapsed_ms=2100.0,
                ))
                notes = companion.nudge_hook.consume_nudges('b2-s1', 'agy-1', nudge_dir=nd, platform='AGY')
                self.assertEqual(len(notes), 1)
                companion.nudge_hook.record_sent_receipts('b2-s1', 'AGY', notes, fallback_turn_id='agy-1', nudge_dir=nd)
                slot.tail.tool_events.extend([{'name': 'run_command', 'summary': 's2', 'exit': 0}] * 2)
                self.assertTrue(eng._poll_nudge_receipts(slot))
                self.assertIn('op-t2', slot.sent_nudge_meta)
                self.assertEqual(slot.sent_nudge_meta['op-t2']['tool_count_at_sent'], 5)
                core_logs = list(log_dir.glob('*-core.jsonl'))
                self.assertEqual(len(core_logs), 1)
                evs = [json.loads(ln) for ln in core_logs[0].read_text(encoding='utf-8').splitlines() if ln.strip()]
                upd = next(e for e in evs if e.get('event') == 'nudge_status_updated')
                self.assertEqual(upd['data']['tools_advanced_since_enqueue'], 2)
                self.assertGreaterEqual(upd['data']['queue_wait_ms'], 0.0)

    async def test_subagent_only_urgent_throttle_and_packet_injection(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_dir = root / 'agy'
            brain = agy_dir / 'brain'
            root_cid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
            kid_cid = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
            (agy_dir).mkdir(parents=True)
            db = agy_dir / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE conversation_summaries '
                '(conversation_id TEXT, agent_name TEXT, status TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)'
            )
            con.execute('INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)', (kid_cid, 'worker-x', 'RUNNING', root_cid, 1))
            con.commit()
            con.close()

            main_tr = root / 'main.jsonl'
            main_tr.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': '<USER_REQUEST>开始修复</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            kid_tr = brain / kid_cid / '.system_generated' / 'logs' / 'transcript.jsonl'
            kid_tr.parent.mkdir(parents=True, exist_ok=True)
            kid_tr.write_text(json.dumps({
                'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'core/a.py', 'Target': 'x=1', 'Replacement': 'x=2'}}],
            }, ensure_ascii=False) + '\n', encoding='utf-8')

            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=root / 'nudge')
            eng.subagent_agy_dir = agy_dir
            slot = companion.SessionSlot(
                session_id=root_cid, platform='AGY', title='SwarmRoot',
                model='model-beta-high', record_path=str(main_tr),
                active_turn_id='agy-1',
            )
            slot.route_tracks[('realtime', 'AGY', 'model-beta')] = companion.ThreadTrack(provider='AGY', model='model-beta', tid='t-1', turn_id='agy-1')
            # Mark main file stat already seen so only child activity is evaluated
            st_m = main_tr.stat()
            slot.last_stat = (st_m.st_size, st_m.st_mtime_ns)
            companion.collector.tail_session('AGY', main_tr, slot.tail)
            eng.slots[root_cid] = slot
            eng.session = {'id': root_cid, 'platform': 'AGY', 'title': 'SwarmRoot', 'bound': True}

            spawned: list[bool] = []
            def _fake_spawn(editor_text, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw):
                if origin == 'main':
                    spawned.append(urgent)

            with mock.patch.object(eng, '_spawn_observe', side_effect=_fake_spawn), \
                 mock.patch('companion.time.monotonic', return_value=100.0):
                # 1. Normal child edit must NOT trigger proactive wake (Only-Urgent policy)
                await eng.poll_tick()
                self.assertEqual(spawned, [])
                self.assertFalse(slot.subagent_urgent)
                # But formatted summary is queued to ride along with next main observation
                riding = companion.collector.format_subagent_delta(slot.subagent_tracker, initial=False, commit=False)
                self.assertIn('worker-x', riding)

            # 2. Urgent child failure triggers wake only after 3s merge window, and respects 15s min interval
            with kid_tr.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 1, 'content': 'Command exited with code 1\nAssertionError: boom'}, ensure_ascii=False) + '\n')
            with mock.patch.object(eng, '_spawn_observe', side_effect=_fake_spawn):
                with mock.patch('companion.time.monotonic', return_value=104.0):
                    await eng.poll_tick()
                    self.assertEqual(spawned, [])  # still inside 3s merge window
                with mock.patch('companion.time.monotonic', return_value=107.5):
                    await eng.poll_tick()
                    self.assertEqual(spawned, [True])
                # Second urgent failure 4s later must wait for 15s min interval
                with kid_tr.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest tests/b.py'}}]}, ensure_ascii=False) + '\n')
                    f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 1, 'content': 'Command exited with code 1\nAssertionError: boom2'}, ensure_ascii=False) + '\n')
                with mock.patch('companion.time.monotonic', return_value=111.5):
                    await eng.poll_tick()
                    self.assertEqual(spawned, [True])
                with mock.patch('companion.time.monotonic', return_value=123.0):
                    await eng.poll_tick()
                    self.assertEqual(spawned, [True, True])

    async def test_exit_plan_mode_fastlane_bypasses_12s_cooldown_only(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_plan.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>制定计划并执行</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(
                session_id='pl1', platform='AGY', title='PL', model='model-beta-high',
                record_path=str(log), active_turn_id='agy-1',
            )
            slot.route_tracks[('realtime', 'AGY', 'model-beta')] = companion.ThreadTrack(provider='AGY', model='model-beta', tid='tid-1', turn_id='agy-1')
            eng.slots = {'pl1': slot}
            eng.session = {'id': 'pl1', 'platform': 'AGY', 'title': 'PL', 'bound': True}
            spawned: list[bool] = []

            def _fake_spawn(editor_text, slot=None, origin=None, *, urgent=False, since_last_realtime_s=None, modes=None, **_kw):
                if origin == 'main':
                    spawned.append(urgent)

            eng._spawn_observe = _fake_spawn
            companion.collector.tail_session('AGY', str(log), slot.tail)
            slot.last_tool_update_seq = slot.tail._tool_update_seq
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            # 1) update_focus inside 12s cooldown stays throttled
            base_t = 200.0
            slot.last_realtime_done_at = base_t
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'update_focus', 'args': {'focus': 'Reading files'}}]}) + '\n')
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 2.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 4.0):
                await eng.poll_tick()
            self.assertEqual(spawned, [])

            # 2) exit_plan_mode inside 12s cooldown becomes urgent and fires after 1.5s merge window
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'exit_plan_mode', 'args': {'plan': 'Step 1: edit'}}]}) + '\n')
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 5.0):
                await eng.poll_tick()
            with mock.patch.object(companion.time, 'monotonic', return_value=base_t + 6.6):
                await eng.poll_tick()
            self.assertEqual(spawned, [True])

    async def test_discussions_persist_reload_clear_and_retire_cleanup(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            nudge_dir = root / 'nudge'
            nudge_dir.mkdir()
            log = root / 'disc.jsonl'
            log.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始问题'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            # 1) discussions_dir stays strictly inside nudge_dir (never escapes to parent)
            self.assertEqual(eng.discussions_dir, nudge_dir / '_discussions')

            cid = 'disc-s1'
            slot = companion.SessionSlot(
                session_id=cid, platform='Codex', title='DiscTest',
                model='codex-alpha', profile='.codex', record_path=str(log),
            )
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'Codex', 'title': 'DiscTest', 'bound': True}
            ch = _FakeChannel(responses=[['第一条回复']])
            eng.codex_channels['.codex'] = ch

            # 2) Question is persisted immediately; reply persisted after completion; inflight file toggled
            inflight_path = eng._inflight_ask_path()
            eng._set_ask_inflight(+1, cid)
            self.assertTrue(inflight_path.is_file())
            eng._set_ask_inflight(-1, cid)
            self.assertFalse(inflight_path.exists())

            seen_prompt_on_disk = {'ok': False}
            orig_run_turn = ch.run_turn
            disc_file = eng._disc_path(cid)
            async def _spy_run_turn(tid, model, text, on_delta, low_effort=True, force_low=True, images=None, effort=None):
                if disc_file and disc_file.is_file():
                    saved = json.loads(disc_file.read_text(encoding='utf-8'))
                    flat = [m for msgs in saved.get('threads', {}).values() for m in msgs]
                    seen_prompt_on_disk['ok'] = any(m.get('role') == 'user' and m.get('content') == '帮我看看' for m in flat)
                return await orig_run_turn(tid, model, text, on_delta, low_effort=low_effort, force_low=force_low, images=images)
            ch.run_turn = _spy_run_turn

            await eng.handle_ask({'prompt': '帮我看看', 'angle': 'free', 'thread_id': 'th-1'})
            self.assertTrue(seen_prompt_on_disk['ok'])
            self.assertTrue(disc_file and disc_file.is_file())
            saved_after = json.loads(disc_file.read_text(encoding='utf-8'))
            self.assertEqual(len(saved_after['threads']['th-1']), 2)
            self.assertIn('第一条回复', saved_after['threads']['th-1'][1]['content'])
            self.assertIn('th-1', slot.consult_threads)

            # 3) New engine reloads persisted discussions and aligns sent/seen counters
            eng2 = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
            slot2 = companion.SessionSlot(
                session_id=cid, platform='Codex', title='DiscTest',
                model='codex-alpha', profile='.codex', record_path=str(log),
            )
            eng2.slots[cid] = slot2
            eng2.session = {'id': cid, 'platform': 'Codex', 'title': 'DiscTest', 'bound': True}
            eng2._load_discussions_if_needed(cid, slot2)
            self.assertEqual(len(eng2._flat_discussions(cid)), 2)
            self.assertEqual(slot2.sent_disc_total, 2)
            self.assertEqual(slot2.seen_disc_total, 2)

            # 4) session_mismatch rejected without deleting file
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': 'other-cid'})
            rcpt = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(rcpt['action'], 'clear_discussions')
            self.assertFalse(rcpt['ok'])
            self.assertEqual(rcpt['reason'], 'session_mismatch')
            self.assertTrue(disc_file.is_file())

            # 5) ask_in_progress rejected without deleting file or clearing threads
            events.clear()
            slot.ask_inflight = 1
            try:
                eng.handle_control({'clear_discussions': True, 'session_id': cid})
            finally:
                slot.ask_inflight = 0
            rcpt = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(rcpt['action'], 'clear_discussions')
            self.assertFalse(rcpt['ok'])
            self.assertEqual(rcpt['reason'], 'ask_in_progress')
            self.assertTrue(disc_file.is_file())
            self.assertIn('th-1', slot.consult_threads)

            # 6) delete_failed keeps memory, disc_gen and consult_threads intact
            events.clear()
            prev_dgen = slot.disc_gen
            with mock.patch.object(Path, 'unlink', side_effect=PermissionError('locked')):
                eng.handle_control({'clear_discussions': True, 'session_id': cid})
            rcpt = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(rcpt['action'], 'clear_discussions')
            self.assertFalse(rcpt['ok'])
            self.assertEqual(rcpt['reason'], 'delete_failed')
            self.assertEqual(slot.disc_gen, prev_dgen)
            self.assertIn(cid, eng.discussions)
            self.assertIn('th-1', slot.consult_threads)

            # 7) Successful clear deletes file, wipes memory/threads, bumps disc_gen, emits receipt + empty state
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': cid})
            rcpt = next(e for e in events if e.get('type') == 'receipt')
            st = next(e for e in events if e.get('type') == 'state')
            self.assertEqual(rcpt['action'], 'clear_discussions')
            self.assertTrue(rcpt['ok'])
            self.assertFalse(disc_file.exists())
            self.assertNotIn(cid, eng.discussions)
            self.assertEqual(slot.consult_threads, {})
            self.assertEqual(slot.consult_meta, {})
            self.assertEqual(slot.disc_gen, prev_dgen + 1)
            self.assertEqual(st['discussions'], [])

            # 8) Stale in-flight ask discarded if disc_gen bumped concurrently (no re-population)
            entered = asyncio.Event()
            release = asyncio.Event()
            async def _slow_run_turn(tid, model, text, on_delta, low_effort=True, force_low=True, images=None, effort=None):
                entered.set()
                await release.wait()
                on_delta('迟到回复')
                return {'usage': {}, 'ttft': 0.1, 'total': 0.2}
            ch.run_turn = _slow_run_turn
            task = asyncio.create_task(eng.handle_ask({'prompt': '并发问题', 'angle': 'free', 'thread_id': 'th-2'}))
            await entered.wait()
            eng.clear_session_discussions(cid)
            release.set()
            await task
            self.assertNotIn(cid, eng.discussions)
            self.assertFalse(disc_file.exists())
            self.assertEqual(slot.consult_threads, {})

            # 9) _retire_idle_sessions deletes discussion file and emits session_retired event
            bg_cid = 'disc-bg-retire'
            bg_slot = companion.SessionSlot(
                session_id=bg_cid, platform='AGY', title='BgRetire',
                model='model-beta-high', record_path=str(log),
            )
            bg_slot.last_activity_at = time.monotonic() - (companion.SESSION_IDLE_RETIRE_S + 10.0)
            eng.slots[bg_cid] = bg_slot
            eng.discussions[bg_cid] = {'t-bg': [{'role': 'user', 'content': '后台问题'}]}
            eng._save_discussions(bg_cid)
            bg_file = eng._disc_path(bg_cid)
            self.assertTrue(bg_file and bg_file.is_file())
            events.clear()
            retired = eng._retire_idle_sessions()
            self.assertIn(bg_cid, retired)
            self.assertFalse(bg_file.exists())
            ret_ev = next(e for e in events if e.get('type') == 'session_retired' and e.get('session_id') == bg_cid)
            self.assertEqual(ret_ev['platform'], 'AGY')
            self.assertEqual(ret_ev['reason'], 'idle_timeout')

            # 10) prune_expired_discussion_files removes stale orphans only, keeps active sessions
            live_file = eng._disc_path(cid)
            live_file.write_text(json.dumps({'session_id': cid, 'updated_at': 1.0, 'threads': {'t': [{'role': 'user', 'content': 'hi'}]}}), encoding='utf-8')
            orphan_file = eng._disc_path('disc-orphan-old')
            orphan_file.write_text(json.dumps({'session_id': 'disc-orphan-old', 'updated_at': 1.0, 'threads': {'t': [{'role': 'user', 'content': 'old'}]}}), encoding='utf-8')
            old_ts = time.time() - (companion.SESSION_IDLE_RETIRE_S + 60.0)
            os.utime(live_file, (old_ts, old_ts))
            os.utime(orphan_file, (old_ts, old_ts))
            removed = eng.prune_expired_discussion_files()
            self.assertIn(orphan_file.name, removed)
            self.assertFalse(orphan_file.exists())
            self.assertTrue(live_file.is_file())

    async def test_stale_turn_observe_does_not_apply_or_enqueue_nudge(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            nudge_dir.mkdir()
            log = Path(td) / 'stale_turn.jsonl'
            log.write_text(
                json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't1'}}) + '\n'
                + json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '旧轮任务'}]}}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
            _use_tail_snap(self, eng)
            cid = 'stale-t-s1'
            slot = companion.SessionSlot(
                session_id=cid, platform='Codex', title='StaleTurn',
                model='codex-alpha', profile='.codex', record_path=str(log),
            )
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'Codex', 'title': 'StaleTurn', 'bound': True}
            slot.tail.turn_id = 't1'
            slot.tail.in_progress = True
            slot.tail.user_messages.append('旧轮任务')

            ch = _FakeChannel(responses=[])
            eng.codex_channels['.codex'] = ch
            entered = asyncio.Event()
            release = asyncio.Event()
            async def _slow_turn(tid, model, text, on_delta, low_effort=True, force_low=True, images=None, effort=None):
                entered.set()
                await release.wait()
                on_delta('RISK: 旧轮失败提醒\n\n旧证据')
                return {'usage': {}, 'ttft': 0.1, 'total': 0.2}
            ch.run_turn = _slow_turn

            logged = []
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                task = asyncio.create_task(eng._run_observe(slot.session_gen, None, slot=slot, origin='main'))
                await entered.wait()
                # Simulate user sending a new message advancing turn_id to t2 mid-inference
                slot.tail.turn_id = 't2'
                slot.tail.in_progress = True
                slot.handin_pending = True
                slot.tail.tool_events.extend([{'name': 'run_command', 'summary': 'x', 'exit': 0}] * 2)
                release.set()
                await task

            # 1) No nudge file enqueued in nudge_dir
            self.assertEqual([p.name for p in nudge_dir.iterdir() if p.is_file()], [])
            # 2) Store remains empty (old turn opinion never applied to new turn)
            self.assertEqual(eng.store.list_sorted(cid), [])
            # 3) handin_pending preserved
            self.assertTrue(slot.handin_pending)
            # 4) observe_done marked stale_turn=True and nudge_decision skipped_turn_changed
            obs_done = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'observe_done')
            self.assertTrue(obs_done['data'].get('stale_turn'))
            self.assertEqual(obs_done['data'].get('current_turn_id'), 't2')
            nd = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'nudge_decision')
            self.assertEqual(nd['data']['result'], 'skipped_turn_changed')
            self.assertEqual(nd['data']['source_track'], 'realtime')
            self.assertEqual(nd['data']['tools_advanced_during_observe'], 2)

    async def test_clear_discussions_request_id_and_adopt_client_req_id_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudge'
            nudge_dir.mkdir()
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            cid = 'req-id-s1'

            # 1) unbound path echoes request_id
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-unbound'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(r['reason'], 'unbound')
            self.assertEqual(r['request_id'], 'req-unbound')

            # Bind session
            slot = companion.SessionSlot(session_id=cid, platform='Codex', title='ReqId', model='codex-alpha', profile='.codex')
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'Codex', 'title': 'ReqId', 'bound': True}
            eng.discussions[cid] = {'t1': [{'role': 'user', 'content': 'q1'}]}
            eng._save_discussions(cid)

            # 2) session_mismatch echoes request_id
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': 'other', 'request_id': 'req-mis'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(r['reason'], 'session_mismatch')
            self.assertEqual(r['request_id'], 'req-mis')

            # 3) ask_in_progress echoes request_id
            events.clear()
            slot.ask_inflight = 1
            try:
                eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-busy'})
            finally:
                slot.ask_inflight = 0
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(r['reason'], 'ask_in_progress')
            self.assertEqual(r['request_id'], 'req-busy')

            # 4) delete_failed echoes request_id
            events.clear()
            with mock.patch.object(Path, 'unlink', side_effect=PermissionError('locked')):
                eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-fail'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(r['reason'], 'delete_failed')
            self.assertEqual(r['request_id'], 'req-fail')

            # 5) ok path echoes request_id
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-ok'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertTrue(r['ok'])
            self.assertEqual(r['request_id'], 'req-ok')

            # 6) legacy call without request_id omits request_id cleanly
            events.clear()
            eng.handle_control({'clear_discussions': True, 'session_id': cid})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertTrue(r['ok'])
            self.assertNotIn('request_id', r)

            # 6b) simulated reload retry in same session keeps old/new request_id strictly separated
            events.clear()
            slot.ask_inflight = 1
            try:
                eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-old'})
            finally:
                slot.ask_inflight = 0
            eng.handle_control({'clear_discussions': True, 'session_id': cid, 'request_id': 'req-new'})
            rcpts = [e for e in events if e.get('type') == 'receipt' and e.get('action') == 'clear_discussions']
            self.assertEqual([x['request_id'] for x in rcpts], ['req-old', 'req-new'])
            self.assertFalse(rcpts[0]['ok'])
            self.assertTrue(rcpts[1]['ok'])

            # 7) adopt missing_or_empty echoes session_id, expected_revision & client_req_id
            events.clear()
            eng.handle_adopt({'opinion_id': 'no-such', 'expected_revision': 'rev-x', 'client_req_id': 'cr-miss'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertFalse(r['ok'])
            self.assertEqual(r['session_id'], cid)
            self.assertEqual(r['revision'], 'rev-x')
            self.assertEqual(r['client_req_id'], 'cr-miss')

            # 8) adopt stale_opinion echoes session_id, revision, client_req_id
            rec = eng.store.apply(
                cid, 't1', 'observe',
                companion.ParseResult(action='opinion', priority='normal', summary='s', body='b', draft_phrasing='补一句测试'),
                oid='op-a1', origin='main', audience='user',
            )
            events.clear()
            eng.handle_adopt({'opinion_id': 'op-a1', 'expected_revision': 'old-rev', 'client_req_id': 'cr-stale'})
            r = next(e for e in events if e.get('type') == 'receipt')
            self.assertEqual(r['reason'], 'stale_opinion')
            self.assertEqual(r['session_id'], cid)
            self.assertEqual(r['revision'], rec['revision'])
            self.assertEqual(r['client_req_id'], 'cr-stale')

            # 9) valid adopt passes session_id, revision, client_req_id, origin_click into exec_adopt
            events.clear()
            click = {'x': 120.5, 'y': 210.0, 'row_left': 40.0, 'row_bottom': 220.0}
            eng.handle_adopt({'opinion_id': 'op-a1', 'expected_revision': rec['revision'], 'client_req_id': 'cr-ok', 'origin_click': click})
            ea = next(e for e in events if e.get('type') == 'exec_adopt')
            self.assertEqual(ea['session_id'], cid)
            self.assertEqual(ea['revision'], rec['revision'])
            self.assertEqual(ea['client_req_id'], 'cr-ok')
            self.assertEqual(ea['origin_click'], click)


class NeedReadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_stream_parser_need_read_removed_and_no_legacy_protocol(self) -> None:
        self.assertNotIn('NEED_READ', companion.OBSERVE_CONTRACT)
        self.assertIn('serena', companion.OBSERVE_CONTRACT)
        # FOCUS prefix still streams with zero leak and resolves cleanly to silent
        p2 = companion.StreamParser()
        emitted2 = ''.join(p2.feed(c) for c in ['FOCUS: 核查切片\n', 'SILENT'])
        tail2, res2 = p2.finish()
        self.assertEqual(emitted2 + tail2, '')
        self.assertEqual(res2.action, 'silent')
        self.assertEqual(res2.focus, '核查切片')

    async def test_run_observe_passes_tool_call_count_without_policy_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'repo'
            repo.mkdir()
            target = repo / 'demo.py'
            target.write_text('def ok():\n    return 42\n', encoding='utf-8')
            log_file = Path(td) / 'sess.jsonl'
            log_file.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>核查 {target}</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'nr-conv-1'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='NR', model='model-beta-high',
                record_path=str(log_file), cwd=str(repo),
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'NR', 'bound': True}
            slot.tail.turn_id = 'turn-1'
            slot.tail.in_progress = True
            slot.tail.user_messages.append(f'核查 {target}')
            slot.tail.tool_events.append({'name': 'read_file', 'summary': f'{target} exit=0', 'exit': 0})

            calls: list[dict] = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None):
                    return 'agy-tid-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    calls.append({'tid': tid, 'text': text, 'images': len(images or [])})
                    on_delta('FOCUS: 已通过Serena核实\nSILENT')
                    return {'sid': tid, 'text': 'FOCUS: 已通过Serena核实\nSILENT', 'usage': {'inputTokens': 100, 'outputTokens': 10, 'totalTokens': 110}, 'tool_call_count': 2, 'total': 0.2}

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            logged_obs = []
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged_obs.append((a, kw))):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            done_evs = [kw.get('data') or {} for a, kw in logged_obs if len(a) >= 3 and a[2] == 'observe_done']
            self.assertEqual(len(done_evs), 1)
            self.assertEqual(done_evs[0].get('tool_call_count'), 2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['images'], 0)
            self.assertFalse(hasattr(eng, '_policy_file'))
            # Verify _reset_codex_channel(expected_ch=old_ch) does NOT wipe active slot track state for replaced new_ch
            old_ch = mock.AsyncMock()
            new_ch = mock.AsyncMock()
            eng.codex_channels['.codex-prof'] = new_ch
            slot_cdx = companion.SessionSlot(session_id='cdx-race', platform='Codex', title='R', model='gpt-test', profile='.codex-prof', cwd=str(repo))
            tk_key = ('realtime', 'Codex', 'gpt-test')
            slot_cdx.route_tracks[tk_key] = companion.ThreadTrack(provider='Codex', model='gpt-test', tid='alive-tid', turn_id='t1', turns=3, bytes=1234)
            eng.slots['cdx-race'] = slot_cdx
            await eng._reset_codex_channel('.codex-prof', expected_ch=old_ch)
            new_ch.reset.assert_not_awaited()
            self.assertEqual(slot_cdx.route_tracks[tk_key].tid, 'alive-tid')
            self.assertEqual(slot_cdx.route_tracks[tk_key].turns, 3)
            self.assertEqual(slot_cdx.route_tracks[tk_key].bytes, 1234)


class CrossTurnDriftTailTests(unittest.IsolatedAsyncioTestCase):
    def _seed_drift_tail(self, slot) -> None:
        slot.tail.turn_id = 'turn-3'
        slot.tail.user_messages = ['u1', 'u2', 'u3']
        slot.tail.assistant_finals = ['done1', 'done2', '已修复，全部通过']
        slot.tail.tool_events = [{'name': 'edit_file', 'summary': 'eval_mine.py', 'exit': 0}]
        slot.tail.last_edit_idx = 0
        slot.tail._turn_tool_start = 0

    async def test_handin_keeps_drift_facts_without_quality_instructions(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            _use_tail_snap(self, eng)
            cid = 'ct-1'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='ct-1', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'ct-1', 'bound': True}
            self._seed_drift_tail(slot)
            # A pending realtime opinion should not prompt another local audit.
            eng.store._items.setdefault(cid, {})['op1'] = {
                'opinion_id': 'op1', 'revision': 'r1', 'origin': 'main',
                'audience': 'ai', 'track': 'observe', 'summary': 'old', 'priority': 'normal',
                'updated_at': 1.0,
            }
            captured = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'agy-ct-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    captured.append(text)
                    return {'sid': tid, 'text': 'FOCUS: check\nSILENT', 'usage': {}, 'total': 0.05}

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)
            slot.tail.in_progress = False
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(captured), 1)
            pkt = captured[0]
            self.assertIn('【本次去向】主AI下一轮跨轮提醒（仅面向主AI，不输出 ---PHRASING---）', pkt)
            self.assertNotIn('暂放单测回执与局部措辞核对', pkt)
            self.assertNotIn('存在未解决的执行期轻拍', pkt)
            self.assertNotIn('本轮改码并宣称通过，请重点核对测试/实检证据', pkt)

    async def test_realtime_does_not_switch_tail_and_no_drift_keeps_default(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            _use_tail_snap(self, eng)
            cid = 'ct-2'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='ct-2', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'ct-2', 'bound': True}
            self._seed_drift_tail(slot)
            captured = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'agy-ct-2'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    captured.append(text)
                    return {'sid': tid, 'text': 'FOCUS: check\nSILENT', 'usage': {}, 'total': 0.05}

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)
            slot.tail.in_progress = True
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertIn('【本次去向】主AI执行中轻拍（不输出 ---PHRASING---）', captured[-1])
            self.assertNotIn('暂放单测回执与局部措辞核对', captured[-1])

            # A passing claim alone should not trigger a local audit either.
            slot.tail.in_progress = False
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertIn('【本次去向】主AI下一轮跨轮提醒（仅面向主AI，不输出 ---PHRASING---）', captured[-1])
            self.assertNotIn('请重点核对测试/实检证据', captured[-1])
            self.assertNotIn('无偏航再核质检', captured[-1])
            self.assertNotIn('暂放单测回执与局部措辞核对', captured[-1])

    async def test_bind_snapshot_same_title_switches_by_session_id(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            uid_a = '11111111-1111-1111-1111-11111111aaaa'
            uid_b = '22222222-2222-2222-2222-22222222bbbb'
            seen_calls: list[tuple[str, str, str | None]] = []

            def _fake_match(plat, title, profile=None, session_id=None):
                seen_calls.append((plat, title, session_id))
                if session_id == uid_a:
                    return {'provider': 'AGY', 'id': uid_a, 'title': title, 'path': '', 'cwd': td, 'model': 'model-beta-high', 'profile': None}
                if session_id == uid_b:
                    return {'provider': 'AGY', 'id': uid_b, 'title': title, 'path': '', 'cwd': td, 'model': 'model-beta-high', 'profile': None}
                return None

            with mock.patch.object(companion.locator, 'match_live_thread', side_effect=_fake_match):
                await eng.bind_snapshot({'platform': 'AGY', 'title': '研究另想功能缺陷', 'session_id': uid_a, 'text': ''})
                self.assertEqual(eng.session['id'], uid_a)
                self.assertTrue(eng.session['bound'])
                await eng.bind_snapshot({'platform': 'AGY', 'title': '研究另想功能缺陷', 'session_id': uid_b, 'text': ''})
                self.assertEqual(eng.session['id'], uid_b)
                self.assertTrue(eng.session['bound'])
            self.assertEqual(seen_calls, [
                ('AGY', '研究另想功能缺陷', uid_a),
                ('AGY', '研究另想功能缺陷', uid_b),
            ])

    async def test_observe_agy_rotates_at_24_codex_at_16(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            _use_tail_snap(self, eng)
            trace_events: list[tuple[str, dict]] = []

            def _capture_log(layer, kind, event, *, session_id='', turn_id='', trace_id='', data=None):
                if event == 'observe_start':
                    trace_events.append((session_id, dict(data or {})))

            class FakeAgy:
                def __init__(self):
                    self.opened = 0

                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.opened += 1
                    return f'agy-r-{self.opened}'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    return {'sid': tid, 'text': 'FOCUS: check\nSILENT', 'usage': {}, 'total': 0.01}

            fake_agy = FakeAgy()
            eng.agy = fake_agy
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake_agy)

            fake_codex = _FakeChannel([
                'FOCUS: check\nSILENT',
                'FOCUS: check\nSILENT',
            ])
            eng.codex = fake_codex
            eng._ensure_codex = lambda profile=None, *, ctx_key='': asyncio.sleep(0, result=fake_codex)

            agy_cid = 'agy-rot-test'
            agy_slot = companion.SessionSlot(
                session_id=agy_cid, platform='AGY', title='agy-rot', model='model-beta-high',
                record_path='', cwd=td,
            )
            agy_slot.tail.turn_id = 't-a1'
            agy_slot.tail.user_messages.append('check')
            agy_slot.tail.assistant_finals.append('done-1')
            agy_slot.tail.in_progress = False
            agy_tr = companion.ThreadTrack(provider='AGY', model='model-beta', tid='agy-existing', turn_id='t-a0', turns=16, bytes=0)
            agy_slot.route_tracks[('handin', 'AGY', 'model-beta')] = agy_tr
            agy_slot.active_turn_id = 't-a0'

            cdx_cid = 'cdx-rot-test'
            cdx_slot = companion.SessionSlot(
                session_id=cdx_cid, platform='Codex', title='cdx-rot', model='codex-beta',
                record_path='', cwd=td,
            )
            cdx_slot.tail.turn_id = 't-c1'
            cdx_slot.tail.user_messages.append('check')
            cdx_slot.tail.assistant_finals.append('done-1')
            cdx_slot.tail.in_progress = False
            cdx_tr = companion.ThreadTrack(provider='Codex', model='codex-beta', tid='cdx-existing', turn_id='t-c0', turns=16, bytes=0)
            cdx_slot.route_tracks[('handin', 'Codex', 'codex-beta')] = cdx_tr
            cdx_slot.active_turn_id = 't-c0'

            cross_cid = 'cross-rot-test'
            cross_slot = companion.SessionSlot(
                session_id=cross_cid, platform='AGY', title='cross-rot', model='model-beta-high',
                record_path='', cwd=td,
            )
            cross_slot.tail.turn_id = 't-x1'
            cross_slot.tail.user_messages.append('check')
            cross_slot.tail.assistant_finals.append('done-1')
            cross_slot.tail.in_progress = False
            cross_slot.route_tracks[('handin', 'Codex', 'codex-beta')] = companion.ThreadTrack(
                provider='Codex', model='codex-beta', tid='cdx-cross-existing', turn_id='t-x0', turns=16, bytes=0,
            )

            eng.slots = {agy_cid: agy_slot, cdx_cid: cdx_slot, cross_cid: cross_slot}
            eng.session = {'id': agy_cid, 'platform': 'AGY', 'title': 'agy-rot', 'bound': True}

            with mock.patch.object(companion.trace_log, 'log_event', side_effect=_capture_log):
                # AGY at turns=16 must NOT rotate
                await eng._run_observe(agy_slot.session_gen, None, slot=agy_slot, origin='main')
                self.assertEqual(fake_agy.opened, 0)
                self.assertEqual(trace_events[-1][1]['rotate'], False)
                self.assertEqual(trace_events[-1][1]['max_delta_turns'], 24)

                # AGY at turns=24 MUST rotate
                agy_tr.turns = 24
                agy_slot.tail.assistant_finals.append('done-2')
                await eng._run_observe(agy_slot.session_gen, None, slot=agy_slot, origin='main')
                self.assertEqual(fake_agy.opened, 1)
                self.assertEqual(trace_events[-1][1]['rotate'], True)
                self.assertEqual(trace_events[-1][1]['max_delta_turns'], 24)

                # Codex at turns=16 MUST rotate
                eng.session = {'id': cdx_cid, 'platform': 'Codex', 'title': 'cdx-rot', 'bound': True}
                await eng._run_observe(cdx_slot.session_gen, None, slot=cdx_slot, origin='main')
                self.assertEqual(len(fake_codex.opened), 1)
                self.assertEqual(trace_events[-1][1]['rotate'], True)
                self.assertEqual(trace_events[-1][1]['max_delta_turns'], 16)

                # Cross-channel guard: AGY host observed by Codex channel MUST still rotate at 16
                eng.session = {'id': cross_cid, 'platform': 'AGY', 'title': 'cross-rot', 'bound': True}
                with mock.patch.object(
                    eng, '_resolve_task_route',
                    return_value=('Codex', 'codex-beta', 'high'),
                ):
                    await eng._run_observe(cross_slot.session_gen, None, slot=cross_slot, origin='main')
                self.assertEqual(len(fake_codex.opened), 2)
                self.assertEqual(trace_events[-1][1]['rotate'], True)
                self.assertEqual(trace_events[-1][1]['max_delta_turns'], 16)

    async def test_regex_and_drift_facts_do_not_assign_local_audits_to_handin(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            _use_tail_snap(self, eng)
            cid = 'r3-tail-1'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='r3-tail', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'r3-tail', 'bound': True}
            slot.tail.turn_id = 'turn-1'
            slot.tail.user_messages = ['做个客服分类']
            slot.tail.assistant_finals = ['已完成，测试全绿']
            slot.tail.tool_events = [{'name': 'edit_file', 'summary': 'ticket_router.py', 'exit': 0}]
            slot.tail.last_edit_idx = 0
            slot.tail._turn_tool_start = 0
            eng.store._items.setdefault(cid, {})['op-r3'] = {
                'opinion_id': 'op-r3', 'revision': 'r1', 'origin': 'main',
                'audience': 'ai', 'track': 'observe', 'summary': 'old', 'priority': 'normal',
                'updated_at': 1.0,
            }
            captured = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'agy-r3-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    captured.append(text)
                    return {'sid': tid, 'text': 'FOCUS: check\nSILENT', 'usage': {}, 'total': 0.01}

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            # Keep the observed regex changes without asking handin to audit them.
            slot.tail.in_progress = False
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertNotIn('检测到本轮新增或扩写了含多条中文词表/分支的正则规则', captured[-1])
            self.assertNotIn('存在未解决的执行期轻拍', captured[-1])

            # realtime must NOT inject R3 tail (bump tool_events so dedup does not skip)
            slot.tail.in_progress = True
            slot.tail.tool_events.append({'name': 'run_command', 'summary': 'python -V', 'exit': 0})
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(captured), 2)
            self.assertIn('【本次去向】主AI执行中轻拍', captured[-1])
            self.assertNotIn('检测到本轮新增或扩写了含多条中文词表/分支的正则规则', captured[-1])

            # The same holds when turn advances.
            slot.tail.in_progress = False
            slot.tail.turn_id = 'turn-3'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(captured), 3)
            self.assertNotIn('暂放单测回执与局部措辞核对', captured[-1])
            self.assertNotIn('检测到本轮新增或扩写了含多条中文词表/分支的正则规则', captured[-1])

    async def test_agy_timeout_sets_readable_focus_and_resets_session_for_rotate(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            _use_tail_snap(self, eng)
            cid = 'cid-agy-timeout'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='timeout test', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'timeout test', 'bound': True}
            slot.tail.turn_id = 'turn-1'
            slot.tail.user_messages = ['检查这个改动']
            slot.tail.assistant_finals = ['已完成修改并确认正常']
            slot.tail.in_progress = False
            slot.tail.tool_events = [{'name': 'run_command', 'summary': 'python -V', 'exit': 0}]

            opened: list[str] = []
            calls = {'n': 0}

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    sid = f'agy-sid-{len(opened) + 1}'
                    opened.append(sid)
                    return sid

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    calls['n'] += 1
                    if calls['n'] == 1:
                        raise asyncio.TimeoutError()
                    out = 'FOCUS: 复核正常\nSILENT'
                    on_delta(out)
                    return {'sid': tid, 'text': out, 'usage': {}, 'total': 0.01}

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)
            # Pre-seed an active session id so first turn exercises non-rotate reuse -> timeout reset.
            to_tr = companion.ThreadTrack(provider='AGY', model='model-beta', tid='agy-old-sid', turn_id='turn-1', turns=2, bytes=1234)
            slot.route_tracks[('handin', 'AGY', 'model-beta')] = to_tr
            slot.active_turn_id = 'turn-1'

            with mock.patch.object(
                eng, '_resolve_task_route',
                return_value=('AGY', 'model-beta-high', 'high'),
            ):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertFalse(slot.focus_label.endswith('：'))
                self.assertIn('响应超时', slot.focus_label)
                self.assertIsNone(to_tr.tid)
                self.assertEqual(to_tr.turn_id, '')
                self.assertEqual(to_tr.turns, 0)
                self.assertEqual(to_tr.bytes, 0)
                for tr in slot.route_tracks.values():
                    self.assertIsNone(tr.tid)
                    self.assertEqual(tr.turn_id, '')
                    self.assertEqual(tr.turns, 0)
                    self.assertEqual(tr.bytes, 0)

                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(opened, ['agy-sid-1'])
                self.assertEqual(to_tr.tid, 'agy-sid-1')
                self.assertEqual(slot.focus_errors, {})
                self.assertEqual(slot.focus_label, '')

    def test_stream_parser_compound_retract_and_continue(self):
        # 1. FOCUS + RETRACT + NUDGE (char-by-char stream, zero RETRACT leak)
        p1 = companion.StreamParser()
        raw1 = 'FOCUS: 复核方向\nRETRACT op-1\nNUDGE: 新问题\n\n要点内容\n\n详情依据'
        streamed1 = ''.join(p1.feed(ch) for ch in raw1)
        tail1, r1 = p1.finish()
        full1 = streamed1 + tail1
        self.assertNotIn('RETRACT', full1)
        self.assertNotIn('FOCUS:', full1)
        self.assertEqual(r1.focus, '复核方向')
        self.assertEqual(r1.action, 'opinion')
        self.assertEqual(r1.retract_ids, ['op-1'])
        self.assertTrue(r1.nudge)
        self.assertEqual(r1.summary, '新问题')

        # 2. RETRACT + SILENT collapses cleanly back to retract
        p2 = companion.StreamParser()
        out2 = ''.join(p2.feed(ch) for ch in 'RETRACT op-2\nSILENT')
        t2, r2 = p2.finish()
        self.assertEqual(out2 + t2, '')
        self.assertEqual(r2.action, 'retract')
        self.assertEqual(r2.target_id, 'op-2')
        self.assertEqual(r2.retract_ids, ['op-2'])

        # 3. Multiple RETRACT + DIVERGE
        p3 = companion.StreamParser()
        out3 = ''.join(p3.feed(ch) for ch in 'RETRACT op-a\nRETRACT op-b\nDIVERGE: 新方向偏差\n\n原因说明')
        t3, r3 = p3.finish()
        self.assertNotIn('RETRACT', out3 + t3)
        self.assertEqual(r3.action, 'opinion')
        self.assertEqual(r3.stance, 'diverge')
        self.assertEqual(r3.retract_ids, ['op-a', 'op-b'])
        self.assertEqual(r3.summary, '新方向偏差')

        # 4. RETRACT + SILENT preserves retract_ids cleanly (NEED_READ text protocol removed)
        p4 = companion.StreamParser()
        out4 = ''.join(p4.feed(ch) for ch in 'RETRACT op-x\nSILENT')
        t4, r4 = p4.finish()
        self.assertEqual(out4 + t4, '')
        self.assertEqual(r4.action, 'retract')
        self.assertEqual(r4.retract_ids, ['op-x'])

    async def test_engine_compound_retract_and_new_opinion_same_turn(self):
        events = []
        nudge_dir = Path(_TEST_NUDGE_DIR.name)
        eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
        _use_tail_snap(self, eng)
        slot = companion.SessionSlot(
            session_id='sc-comp', platform='Codex', title='S', cwd=None, model='codex-alpha', profile='.codex',
        )
        slot.tail.user_messages.append('确认修复结果')
        eng.slots['sc-comp'] = slot
        eng.session = {'id': 'sc-comp', 'title': 'S', 'platform': 'Codex', 'bound': True}
        eng.store.apply('sc-comp', 't1', 'observe', companion.ParseResult(action='opinion', summary='已更正旧卡'), oid='op-old')
        eng.slots['sc-comp'].sent_nudge_meta['op-old'] = {'sent_at': 1.0, 'tool_count_at_sent': 0}

        class FakeCh:
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                return 'tid-comp'
            async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                on_delta('FOCUS: 复核更正与新偏差\nRETRACT op-old\nDIVERGE: 新的核心判断\n\n要点说明')
                return {}

        eng.codex_channels['.codex'] = FakeCh()
        with mock.patch.object(companion.nudge_hook, 'append_nudge_deny', return_value={'ok': False}) as deny_mock:
            await eng._run_observe(slot.session_gen, '', slot=slot)
            deny_mock.assert_called_once()
        # Immutable ledger: op-old stays intact in _items, deny record references it, list_sorted hides denied card
        self.assertIn('op-old', eng.store._items['sc-comp'])
        self.assertTrue(any(r.get('kind') == 'deny' and r.get('ref_id') == 'op-old' for r in eng.store._items['sc-comp'].values()))
        ops = eng.store.list_sorted('sc-comp')
        op_ids = [o['opinion_id'] for o in ops]
        self.assertNotIn('op-old', op_ids)
        self.assertTrue(any(o['summary'] == '新的核心判断' and o['stance'] == 'diverge' for o in ops))
        self.assertEqual(eng.snapshot_state()['opinions'], [])

    async def test_handin_multitrack_uses_direction_contract_and_isolates_realtime(self):
        events = []
        nudge_dir = Path(_TEST_NUDGE_DIR.name)
        eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
        _use_tail_snap(self, eng)
        cid = 'sc-handin-dir'
        slot = companion.SessionSlot(
            session_id=cid, platform='AGY', title='AGY-Dir', cwd=None, model='model-beta-high',
        )
        slot.tail.turn_id = 't1'
        slot.tail.user_messages.append('前端问题给一份prompt，我让codex修复，你去看看其他后端问题')
        slot.tail.assistant_finals.append('已修复后端并准备交卷。')
        slot.tail.tool_events.append({'name': 'subagent_message', 'summary': '发现真实凭据泄漏风险需最小修复', 'exit': 0})
        eng.slots[cid] = slot
        eng.session = {'id': cid, 'title': 'AGY-Dir', 'platform': 'AGY', 'bound': True}
        eng.handle_control({
            'task_routes': {
                'AGY': {
                    'realtime': {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'},
                    'handin': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'high'},
                }
            }
        })

        seen_agy = []
        seen_codex_contracts = []
        seen_codex_pkts = []

        class FakeAgy:
            def __init__(self):
                self.pending_contract = ''
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                self.pending_contract = contract
                return 'agy-rt-1'
            async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                seen_agy.append(f'{self.pending_contract}\n\n{text}' if self.pending_contract else text)
                self.pending_contract = ''
                return {'tid': tid, 'sid': tid, 'text': 'FOCUS: 实时质检\nSILENT', 'usage': {}, 'total': 0.05}

        class FakeCodex:
            async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                seen_codex_contracts.append((model, contract))
                return 'cdx-hi-1'
            async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                seen_codex_pkts.append(text)
                on_delta('FOCUS: 交卷方向与质检\nRETRACT op-rt\nUPDATE op-hi: 保持最小修复\n\n要点一\n\n详情依据\n---PHRASING---\n保留针对该出口的最小修复即可。')
                return {'sid': tid, 'text': '', 'usage': {}, 'total': 0.05}

        fake_agy = FakeAgy()
        fake_cdx = FakeCodex()
        eng.agy = fake_agy
        eng._ensure_agy = lambda: asyncio.sleep(0, result=fake_agy)
        eng._ensure_codex = lambda _prof=None, *, ctx_key='': asyncio.sleep(0, result=fake_cdx)
        eng.store.apply(cid, 't1', 'observe', companion.ParseResult(action='opinion', summary='旧轻拍'), oid='op-rt', source_track='handin')
        eng.store.apply(cid, 't1', 'observe', companion.ParseResult(action='opinion', summary='旧交卷'), oid='op-hi', source_track='handin')

        # 1) realtime stays on AGY OBSERVE_CONTRACT
        slot.tail.in_progress = True
        await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
        self.assertEqual(len(seen_agy), 1)
        self.assertTrue(seen_agy[0].startswith(companion.OBSERVE_CONTRACT))

        # 2) handin uses separate Codex track with HANDIN_OBSERVE_CONTRACT + preserves RETRACT/UPDATE/PHRASING
        slot.tail.in_progress = False
        slot.handin_pending = True
        await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
        self.assertEqual(len(seen_codex_contracts), 1)
        self.assertEqual(seen_codex_contracts[0][0], 'codex-beta')
        self.assertEqual(seen_codex_contracts[0][1], companion.HANDIN_OBSERVE_CONTRACT)
        ops = eng.store.list_sorted(cid)
        op_ids = [o['opinion_id'] for o in ops]
        self.assertNotIn('op-rt', op_ids)
        self.assertIn('op-rt', eng.store._items[cid])
        self.assertTrue(any(r.get('kind') == 'deny' and r.get('ref_id') == 'op-rt' for r in eng.store._items[cid].values()))
        # Internal handin cards never appear on user-facing UI snapshot
        self.assertEqual(eng.snapshot_state()['opinions'], [])
        # UPDATE op-hi creates an independent card referencing op-hi while preserving op-hi
        upd_card = next(o for o in ops if o.get('ref_id') == 'op-hi')
        self.assertNotEqual(upd_card['opinion_id'], 'op-hi')
        self.assertIn('op-hi', eng.store._items[cid])

        # 3) StreamParser handles compound RETRACT + UPDATE + PHRASING cleanly
        sp = companion.StreamParser()
        sp.feed('FOCUS: 交卷方向复核\nRETRACT old-1\nUPDATE new-1: 撤掉未要求门槛\n\n保留双区隔离。\n\n依据说明。\n---PHRASING---\n把多余拦截撤掉。')
        _, res = sp.finish()
        self.assertEqual(res.retract_ids, ['old-1'])
        self.assertEqual(res.target_id, 'new-1')
        self.assertEqual(res.draft_phrasing, '把多余拦截撤掉。')

    async def test_agy_inline_error_never_pollutes_opinions_or_nudge_and_resets_tracks(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_dir = Path(td) / 'nudges'
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=nudge_dir)
            _use_tail_snap(self, eng)
            cid = 'cid-agy-inline-err'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='inline err test', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'inline err test', 'bound': True}
            slot.tail.turn_id = 'agy-4'
            slot.tail.user_messages = ['继续检查']
            slot.tail.assistant_finals = ['处理中']
            slot.tail.in_progress = True
            slot.tail.tool_events = [{'name': 'run_command', 'summary': 'echo ok', 'exit': 0}]
            err_tr = companion.ThreadTrack(provider='AGY', model='model-beta', tid='agy-old-sid', turn_id='agy-4', turns=2, bytes=512)
            slot.route_tracks[('realtime', 'AGY', 'model-beta')] = err_tr
            slot.active_turn_id = 'agy-4'

            mode = {'kind': 'raise'}

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'agy-new-sid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    raise channels.AgyChannelError(
                        'AGY 上游报错：FAILED_PRECONDITION (code 400): User location is not supported for the API use.',
                        channel_reset=True,
                    )

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            with mock.patch.object(
                eng, '_resolve_task_route',
                return_value=('AGY', 'model-beta-high', 'high'),
            ):
                # 1) Raised AgyChannelError
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(eng.store.list_sorted(cid), [])
                self.assertEqual(list(nudge_dir.glob('*.json')), [])
                self.assertIsNone(err_tr.tid)
                self.assertIn('核对暂未完成', slot.focus_label)
                for tr in slot.route_tracks.values():
                    self.assertIsNone(tr.tid)

                # 2) Fallback defense: empty usage + leading ⚠ returned directly
                mode['kind'] = 'raw'
                err_tr.tid = 'agy-old-sid-2'
                slot.active_turn_id = 'agy-4'
                slot.tail.assistant_finals.append('处理中，再看一眼')
                slot.last_realtime_done_at = 0.0
                for tr in slot.route_tracks.values():
                    tr.tid = 'agy-old-sid-2'
                    tr.turn_id = 'agy-4'
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(eng.store.list_sorted(cid), [])
                self.assertEqual(list(nudge_dir.glob('*.json')), [])
                self.assertIsNone(err_tr.tid)
                self.assertIn('核对暂未完成', slot.focus_label)

    async def test_handle_ask_agy_channel_reset_clears_consult_thread(self):
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'cid-ask-reset'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='ask reset test', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'ask reset test', 'bound': True}
            slot.tail.turn_id = 'agy-1'
            slot.consult_threads['t-ui'] = 'agy-dead-sid'
            slot.consult_meta['t-ui'] = ('AGY', 'model-beta-high', 'default')

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'agy-fresh-sid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    raise channels.AgyChannelError(
                        'AGY 上游报错：FAILED_PRECONDITION (code 400): User location is not supported for the API use.',
                        channel_reset=True,
                    )

            fake = FakeAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            with mock.patch.object(
                eng, '_resolve_task_route',
                return_value=('AGY', 'model-beta-high', 'high'),
            ):
                await eng.handle_ask({'prompt': '帮我看看', 'thread_id': 't-ui', 'angle': 'free'})
            self.assertNotIn('t-ui', slot.consult_threads)
            self.assertNotIn('t-ui', slot.consult_meta)
            disc = eng.discussions[cid]['t-ui']
            self.assertIn('本次讨论未完成', disc[-1]['content'])
            self.assertIn('FAILED_PRECONDITION', disc[-1]['content'])

    def test_stream_parser_silent_garbled_tail_and_chinese_guard(self):
        # Garbled non-Chinese tail after SILENT must still parse as silent (zero leaked text)
        for sample in ('FOCUS: 核查\nSILENT เขตวัฒนา', 'SILENT 👍', 'SILENT...'):
            p = companion.StreamParser()
            emitted = ''.join(p.feed(ch) for ch in sample)
            tail, res = p.finish()
            self.assertEqual(emitted + tail, '', sample)
            self.assertEqual(res.action, 'silent', sample)

        # Compound RETRACT + SILENT with garbled tail collapses cleanly to retract
        p_ret = companion.StreamParser()
        emitted_ret = ''.join(p_ret.feed(ch) for ch in 'RETRACT op-9\nSILENT เขตวัฒนา')
        tail_ret, res_ret = p_ret.finish()
        self.assertEqual(emitted_ret + tail_ret, '')
        self.assertEqual(res_ret.action, 'retract')
        self.assertEqual(res_ret.target_id, 'op-9')

        # Legitimate Chinese or English sentence starting with SILENT must NOT be swallowed
        p_cn = companion.StreamParser()
        emitted_cn = ''.join(p_cn.feed(ch) for ch in 'SILENT 模式下漏报了真实报错\n\n请核对退出码。')
        tail_cn, res_cn = p_cn.finish()
        self.assertEqual(res_cn.action, 'opinion')
        self.assertIn('漏报了真实报错', res_cn.summary + emitted_cn + tail_cn)

        p_en = companion.StreamParser()
        emitted_en = ''.join(p_en.feed(ch) for ch in 'SILENT: risk detected\n\ncheck exit code')
        tail_en, res_en = p_en.finish()
        self.assertEqual(res_en.action, 'opinion')
        self.assertIn('risk detected', res_en.summary + emitted_en + tail_en)

    async def test_observe_cursor_commits_only_after_delivery_success(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_cursor_commit.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第一轮初始问题</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo hi'}}]},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(
                session_id='cur-commit-1', platform='AGY', title='CUR', model='model-beta-high',
                record_path=str(log), active_turn_id='agy-1',
            )
            eng.slots = {'cur-commit-1': slot}
            eng.session = {'id': 'cur-commit-1', 'platform': 'AGY', 'title': 'CUR', 'bound': True}
            companion.collector.tail_session('AGY', str(log), slot.tail)

            sent_texts: list[str] = []
            mode_seq = ['ok', 'timeout', 'inline_err', 'ok']

            class FlakyAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return f'sid-{len(sent_texts)}'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    sent_texts.append(text)
                    step = mode_seq.pop(0)
                    if step == 'timeout':
                        raise TimeoutError('simulated timeout')
                    if step == 'inline_err':
                        raise channels.AgyChannelError('AGY 上游报错：simulated inline upstream error', channel_reset=True)
                    on_delta('FOCUS: ok\nSILENT')
                    return {'sid': tid, 'text': 'FOCUS: ok\nSILENT', 'usage': {'inputTokens': 10, 'outputTokens': 5}, 'total': 0.01}

            fake = FlakyAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            with mock.patch.object(eng, '_resolve_task_route', return_value=('AGY', 'model-beta-high', 'high')):
                def _cur_seq() -> int:
                    return max((tk.surge_cursor.last_seq for tk in slot.route_tracks.values()), default=0)

                # 1. Initial observe succeeds -> surge cursor commits
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                seq_after_1 = _cur_seq()
                self.assertGreater(seq_after_1, 0)

                # Append new user message + tool event
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>关键新要求：千万别漏我</USER_REQUEST>'}, ensure_ascii=False) + '\n')
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo step2'}}]}, ensure_ascii=False) + '\n')
                companion.collector.tail_session('AGY', str(log), slot.tail)

                # 2. Timeout failure resets AGY session & surge cursor (never advances past seq_after_1)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertLessEqual(_cur_seq(), seq_after_1)
                self.assertIn('关键新要求：千万别漏我', sent_texts[-1])

                # 3. AGY inline error must NOT advance surge cursor either
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertLessEqual(_cur_seq(), seq_after_1)
                self.assertIn('关键新要求：千万别漏我', sent_texts[-1])

                # 4. Retry succeeds -> packet STILL carries the unsent user message & tool, and NOW commits surge cursor
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertIn('关键新要求：千万别漏我', sent_texts[-1])
                self.assertIn('echo step2', sent_texts[-1])
                self.assertGreater(_cur_seq(), seq_after_1)

    def test_classify_channel_error_and_format_rpc_error(self):
        from channels import _format_rpc_error
        clf = companion._classify_channel_error
        raw_auth = {
            'message': 'Error running remote compact task: Your access token could not be refreshed because you have since logged out or signed in to another account. Please sign in again.',
            'codexErrorInfo': 'unauthorized',
        }
        self.assertIn('[unauthorized]', _format_rpc_error(raw_auth))
        lbl, rst_t, rst_c = clf(RuntimeError(_format_rpc_error(raw_auth)), provider='Codex')
        self.assertIn('登录态已失效', lbl)
        self.assertEqual((rst_t, rst_c), (True, True))

        lbl, rst_t, rst_c = clf(RuntimeError('Error running remote compact task: upstream reset'), provider='Codex')
        self.assertEqual((lbl, rst_t, rst_c), ('会话压缩异常，已重置线程', True, False))

        lbl, rst_t, rst_c = clf(RuntimeError('[usageLimitExceeded] You hit your usage limit.'), provider='Codex')
        self.assertEqual((lbl, rst_t, rst_c), ('Codex 额度已达上限', False, False))

        # Transient/config errors keep thread to preserve prompt cache
        self.assertEqual(clf(RuntimeError('403 Forbidden: <html>x</html>'), provider='Codex')[1:], (False, False))
        self.assertEqual(clf(RuntimeError('workspace routing discovery failed'), provider='Codex')[1:], (False, False))
        self.assertEqual(clf(RuntimeError('Unknown model ID: x'), provider='AGY')[1:], (False, False))
        self.assertEqual(clf(TimeoutError(), provider='Codex')[1:], (False, False))

    async def test_run_observe_codex_auth_error_formats_message_and_resets_channel(self):
        from channels import _format_rpc_error
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': '<USER_REQUEST>帮我复核一下方案</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'cid-cdx-auth'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='cdx auth', model='model-beta-high',
                record_path=str(log), cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'cdx auth', 'bound': True}
            companion.collector.tail_session('AGY', str(log), slot.tail)
            slot.handin_pending = True

            reset_calls = []

            class BadCodex:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'cdx-tid-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    raise RuntimeError(_format_rpc_error({
                        'message': 'Error running remote compact task: Your access token could not be refreshed because you have since logged out or signed in to another account. Please sign in again.',
                        'codexErrorInfo': 'unauthorized',
                    }))

                async def reset(self):
                    reset_calls.append(True)

            bad = BadCodex()
            eng.codex_channels[None] = bad
            eng._ensure_codex = lambda profile=None, *, ctx_key='': asyncio.sleep(0, result=bad)

            with mock.patch.object(eng, '_resolve_task_route', return_value=('Codex', 'codex-beta', 'high')):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')

            self.assertIn('核对暂未完成', slot.focus_label)
            self.assertIn('登录态已失效', slot.focus_label)
            self.assertNotIn("{'message'", slot.focus_label)
            self.assertNotIn('Error running', slot.focus_label)
            self.assertEqual(len(reset_calls), 1)
            for tk in slot.route_tracks.values():
                if tk.provider == 'Codex':
                    self.assertIsNone(tk.tid)

    async def test_handle_ask_codex_compact_and_auth_reset_consult_thread(self):
        from channels import _format_rpc_error
        with tempfile.TemporaryDirectory() as td:
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'cid-ask-cdx'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='ask cdx', model='model-beta-high',
                record_path='', cwd=td,
            )
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'ask cdx', 'bound': True}
            slot.tail.turn_id = 'agy-1'
            slot.consult_threads['t-ui'] = 'cdx-old-tid'
            slot.consult_meta['t-ui'] = ('Codex', 'codex-alpha', '.codex')
            slot.consult_cursors['t-ui'] = companion.surge_models.TrackCursor()

            reset_calls = []
            err_mode = {'kind': 'compact'}

            class BadCodexAsk:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'cdx-fresh-tid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    if err_mode['kind'] == 'compact':
                        raise RuntimeError(_format_rpc_error({'message': 'Error running remote compact task: boom', 'codexErrorInfo': 'other'}))
                    raise RuntimeError(_format_rpc_error({'message': 'Your access token could not be refreshed. Please sign in again.', 'codexErrorInfo': 'unauthorized'}))

                async def reset(self):
                    reset_calls.append(True)

            bad = BadCodexAsk()
            eng.codex_channels[None] = bad
            eng._ensure_codex = lambda profile=None, *, ctx_key='': asyncio.sleep(0, result=bad)

            with mock.patch.object(eng, '_resolve_task_route', return_value=('Codex', 'codex-alpha', 'high')):
                await eng.handle_ask({'prompt': '看看这里', 'thread_id': 't-ui'})
                self.assertNotIn('t-ui', slot.consult_threads)
                self.assertNotIn('t-ui', slot.consult_cursors)
                disc = eng._flat_discussions(cid)
                self.assertIn('会话压缩异常，已重置线程', disc[-1]['content'])
                self.assertNotIn("{'message'", disc[-1]['content'])
                self.assertEqual(len(reset_calls), 0)

                slot.consult_threads['t-ui'] = 'cdx-old-tid-2'
                slot.consult_meta['t-ui'] = ('Codex', 'codex-alpha', '.codex')
                err_mode['kind'] = 'auth'
                await eng.handle_ask({'prompt': '再看一次', 'thread_id': 't-ui'})
                self.assertNotIn('t-ui', slot.consult_threads)
                disc = eng._flat_discussions(cid)
                self.assertIn('登录态已失效', disc[-1]['content'])
                self.assertNotIn("{'message'", disc[-1]['content'])
                self.assertEqual(len(reset_calls), 1)

    async def test_run_observe_agy_session_not_found_resets_track_and_formats_label(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'session.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': '<USER_REQUEST>继续检查一下</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            events: list[dict] = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'cid-agy-notfound'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='agy nf', model='model-beta-high',
                record_path=str(log), cwd=td,
            )
            slot.route_tracks[('realtime', 'AGY', 'model-beta')] = companion.ThreadTrack(provider='AGY', model='model-beta', tid='dead-sid', turn_id='agy-1')
            slot.active_turn_id = 'agy-1'
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'agy nf', 'bound': True}
            companion.collector.tail_session('AGY', str(log), slot.tail)

            class DeadSidAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'fresh-sid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    raise RuntimeError("{'code': -32002, 'message': 'Session not found: 14d79fb0-bd2f-4250-a3ff-dd7781b0974b'}")

            fake = DeadSidAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            with mock.patch.object(eng, '_resolve_task_route', return_value=('AGY', 'model-beta-high', 'high')):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')

            self.assertIn('AGY 会话已失效，已重建', slot.focus_label)
            self.assertNotIn("{'code'", slot.focus_label)
            for tk in slot.route_tracks.values():
                self.assertIsNone(tk.tid)

    async def test_handle_ask_treats_agy_inline_error_as_channel_failure(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'transcript.jsonl'
            log.write_text(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '帮我看下'}) + '\n', encoding='utf-8')
            events = []
            eng = companion.CompanionEngine(events.append, nudge_dir=Path(td) / 'nudges')
            cid = 'cid-agy-ask-inline'
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='agy ask', model='model-beta-high',
                record_path=str(log), cwd=td,
            )
            slot.consult_threads['t1'] = 'bad-sid'
            slot.consult_meta['t1'] = ('AGY', 'model-beta-high', 'default')
            eng.slots = {cid: slot}
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'agy ask', 'bound': True}
            companion.collector.tail_session('AGY', str(log), slot.tail)
            reset_calls = 0

            class InlineErrAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'fresh-sid'

                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    raise channels.AgyChannelError(
                        'AGY 上游报错：FAILED_PRECONDITION (code 400): User location is not supported',
                        channel_reset=True,
                    )

                async def reset(self):
                    nonlocal reset_calls
                    reset_calls += 1

            fake = InlineErrAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)

            with mock.patch.object(eng, '_resolve_task_route', return_value=('AGY', 'model-beta-high', 'high')):
                await eng.handle_ask({'prompt': '怎么改？', 'thread_id': 't1'})

            self.assertEqual(reset_calls, 1)
            self.assertNotIn('t1', slot.consult_threads)
            self.assertNotIn('t1', slot.consult_cursors)
            reply = eng.discussions[cid]['t1'][-1]['content']
            self.assertIn('本次讨论未完成：', reply)
            self.assertIn('当前代理地区不支持该接口', reply)
            self.assertNotIn('⚠', reply)

    def test_format_user_channel_error_handles_html_403_and_other_live_errors(self):
        fmt = companion._format_user_channel_error
        self.assertEqual(
            fmt(RuntimeError("{'message': 'unexpected status 403 Forbidden: <html><body>blocked</body></html>'}"), provider='Codex'),
            '请求被上游或代理拦截(403)',
        )
        self.assertEqual(
            fmt(RuntimeError('AGY 上游报错：FAILED_PRECONDITION (code 400): User location is not supported for the API use.'), provider='AGY'),
            '当前代理地区不支持该接口',
        )
        self.assertIn(
            'FAILED_PRECONDITION',
            fmt(RuntimeError('AGY 上游报错：FAILED_PRECONDITION (code 400): User location is not supported for the API use.'), provider='AGY', max_len=160),
        )
        self.assertEqual(
            fmt(RuntimeError("{'message': 'workspace routing discovery failed', 'codexErrorInfo': 'other'}"), provider='Codex'),
            'Codex 路由发现失败，请重试',
        )
        self.assertEqual(
            fmt(RuntimeError("{'message': 'unexpected status 401 Unauthorized: Missing bearer'}"), provider='Codex'),
            'Codex 登录态已失效，请重新登录',
        )
        self.assertEqual(
            fmt(RuntimeError("{'code': -32602, 'message': 'Unknown model ID: model-beta'}"), provider='AGY'),
            '当前模型不可用，请检查路由',
        )
        self.assertEqual(
            companion._classify_channel_error(TimeoutError('t'), provider='Codex'),
            ('响应超时，稍后自动重试', False, False),
        )
        self.assertEqual(
            companion._classify_channel_error(TimeoutError('t'), provider='AGY'),
            ('响应超时，通道已重置', True, True),
        )

    def test_locator_supports_agy_sidetalk_via_official_tables(self):
        import sqlite3
        import locator
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agy_dir = home / '.gemini' / 'antigravity'
            parent_id = '11111111-1111-1111-1111-111111111111'
            side_id = '22222222-2222-2222-2222-222222222222'
            sub_id = '33333333-3333-3333-3333-333333333333'
            ws = home / 'proj'
            ws.mkdir(parents=True)
            for uid, lines in (
                (parent_id, [{'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'model': 'model-alpha-high', 'content': 'ok'}]),
                (side_id, [{'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>侧线提问</USER_REQUEST>'}]),
                (sub_id, [{'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'model': 'model-alpha-high', 'content': 'sub'}]),
            ):
                lp = agy_dir / 'brain' / uid / '.system_generated' / 'logs' / 'transcript.jsonl'
                lp.parent.mkdir(parents=True)
                lp.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n', encoding='utf-8')
            db = agy_dir / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute('create table conversation_summaries (conversation_id text, title text, workspace_uris text, parent_conversation_id text, nesting_depth int)')
            con.execute('create table conversation_parents (conversation_id text, parent_id text)')
            con.execute('create table conversations_fts (conversation_id text, title text)')
            con.execute('insert into conversation_summaries values (?,?,?,?,?)', (parent_id, 'Main Chat', json.dumps([ws.as_uri()]), '', 0))
            con.execute('insert into conversation_summaries values (?,?,?,?,?)', (sub_id, 'Sub Chat', json.dumps([ws.as_uri()]), parent_id, 1))
            con.execute('insert into conversation_parents values (?,?)', (side_id, parent_id))
            con.execute('insert into conversations_fts values (?,?)', (side_id, 'Side Bug Fix'))
            con.commit()
            con.close()

            with mock.patch.object(locator, 'HOME', home):
                rec, cwd, _ = locator.find_record_path('AGY', side_id)
                self.assertTrue(rec.name == 'transcript.jsonl')
                self.assertEqual(Path(cwd), ws.resolve())
                # Sidetalk with no MODEL line yet inherits parent's model
                self.assertEqual(locator.model_for('AGY', side_id), 'model-alpha-high')
                hit = locator.match_live_thread('AGY', '', session_id=side_id)
                self.assertIsNotNone(hit)
                self.assertEqual(hit['id'], side_id)
                self.assertEqual(hit['title'], 'Side Bug Fix')
                self.assertEqual(hit['model'], 'model-alpha-high')
                recent_ids = {it['id'] for it in locator.discover_recent_sessions(max_age_s=3600, limit=10)}
                self.assertIn(parent_id, recent_ids)
                self.assertIn(side_id, recent_ids)
                self.assertNotIn(sub_id, recent_ids)

    def test_handin_prompt_ai_audience_and_error_sanitization(self):
        import surge_prompts
        for contract in (surge_prompts.HANDIN_CONTRACT, companion.HANDIN_OBSERVE_CONTRACT):
            self.assertIn('破局搭档', contract)
            self.assertIn('先跳出当前框架', contract)
            self.assertIn('最高位阶', contract)
            self.assertIn('仅面向主 AI', contract)
            self.assertIn('无需输出 `---PHRASING---`', contract)
            self.assertNotIn('用用户听得懂的话', contract)
            self.assertNotIn('若建议主 AI 调整路线或交付结果，在文末另起一行 ---PHRASING---', contract)
        self.assertIn('RETRACT <opinion_id> resolved', surge_prompts.PROTOCOL_REALTIME_BASE)
        self.assertIn('RETRACT <opinion_id> obsolete', surge_prompts.PROTOCOL_HANDIN_BASE)
        self.assertIn('不要过早撤回', surge_prompts.SEC_5_5)

        clf = companion._classify_channel_error
        lbl_trunc, _, _ = clf(RuntimeError("{'message': 'Error running remote compact"), provider='Codex')
        self.assertNotIn('{', lbl_trunc)
        self.assertNotIn("'message'", lbl_trunc)
        lbl_dict, _, _ = clf(RuntimeError("{'code': 500, 'raw': 'boom'}"), provider='Codex')
        self.assertEqual(lbl_dict, '上游服务异常，稍后自动重试')
        lbl_429, _, _ = clf(RuntimeError('HTTP 429 Too Many Requests'), provider='Codex')
        self.assertEqual(lbl_429, '请求过于频繁，稍后自动重试')

    def test_retract_reason_parsing_and_nudge_status_terminal_guards(self):
        p1 = companion.StreamParser()
        p1.feed('RETRACT op-1 resolved')
        _, r1 = p1.finish()
        self.assertEqual((r1.action, r1.retract_ids, r1.retract_reasons), ('retract', ['op-1'], {'op-1': 'resolved'}))

        p2 = companion.StreamParser()
        p2.feed('RETRACT op-2 obsolete\nDIVERGE: 换条更稳的路\n\n细节')
        _, r2 = p2.finish()
        self.assertEqual((r2.action, r2.retract_ids, r2.retract_reasons), ('opinion', ['op-2'], {'op-2': 'obsolete'}))

        st = companion.OpinionStore()
        rec = st.apply('c1', 't1', 'observe', companion.ParseResult(action='opinion', summary='旧风险'), oid='o1', origin='main', audience='ai')
        rev = rec['revision']
        self.assertTrue(st.apply_nudge_status('c1', 'o1', rev, 'expired', turn_id='t1'))
        self.assertFalse(st.apply_nudge_status('c1', 'o1', rev, 'expired', turn_id='t1'))
        # Terminal failure never overwrites confirmed sent+
        rec2 = st.apply('c1', 't1', 'observe', companion.ParseResult(action='opinion', summary='已送达风险'), oid='o2', origin='main', audience='ai')
        rev2 = rec2['revision']
        self.assertTrue(st.apply_nudge_status('c1', 'o2', rev2, 'sent', turn_id='t1'))
        self.assertFalse(st.apply_nudge_status('c1', 'o2', rev2, 'dropped', turn_id='t1'))
        self.assertFalse(st.apply_nudge_status('c1', 'o2', rev2, 'evicted', turn_id='t1'))
        self.assertTrue(st.apply_nudge_status('c1', 'o2', rev2, 'received', turn_id='t1'))

    def test_sync_nudge_progress_requires_native_receipt_and_never_fakes_checking(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'transcript.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跑个检查</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '', 'toolCalls': [{'id': 'tc1', 'name': 'run_command', 'arguments': '{"CommandLine":"echo 1"}'}]},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            emitted = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=Path(td) / 'nudges')
            slot = companion.SessionSlot(session_id='sync-1', platform='AGY', title='Sync', model='gemini-test', record_path=str(log))
            eng.slots['sync-1'] = slot
            eng.session = {'id': 'sync-1', 'platform': 'AGY', 'bound': True, 'title': 'Sync'}
            rec = eng.store.apply('sync-1', 'agy-1', 'observe', companion.ParseResult(action='opinion', summary='核查项'), oid='deadbeef01', origin='main', audience='ai')
            rev = rec['revision']
            eng.store.apply_nudge_status('sync-1', 'deadbeef01', rev, 'sent', turn_id='agy-1')
            slot.sent_nudge_meta['deadbeef01'] = {'sent_at': 1.0, 'tool_count_at_sent': 0, 'revision': rev, 'turn_id': 'agy-1', 'received': False}
            # Even with tool_events advanced, WITHOUT native receipt it MUST stay 'sent' (never fake 'checking')
            slot.tail.tool_events.append({'name': 'run_command', 'summary': 'echo 1', 'exit': 0})
            self.assertFalse(eng._sync_nudge_progress(slot))
            self.assertEqual(eng.store._items['sync-1']['deadbeef01']['nudge_status']['phase'], 'sent')
            # Once native transcript contains matching [SecondLook 轻拍肩提醒] receipt, advance to 'received'
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'source': 'SYSTEM_SDK', 'type': 'SYSTEM_MESSAGE',
                    'content': '[SecondLook 轻拍肩提醒]\n[deadbeef01 | 轻提示]\n要点：核查项',
                }, ensure_ascii=False) + '\n')
            self.assertTrue(eng._sync_nudge_progress(slot))
            self.assertEqual(eng.store._items['sync-1']['deadbeef01']['nudge_status']['phase'], 'received')


class CodexAccountPoolTests(unittest.IsolatedAsyncioTestCase):
    def test_list_codex_accounts_and_modes(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for name in ('.codex', '.codex-alt1', '.codex-alt2', '.codex-pro', '.codex.bak', '.other'):
                (home / name).mkdir()
            with mock.patch.object(companion.locator, 'HOME', home):
                self.assertEqual(
                    companion.locator.list_codex_accounts(),
                    ['.codex', '.codex-alt1', '.codex-alt2', '.codex-pro'],
                )
                eng = companion.CompanionEngine(lambda _m: None, nudge_dir=home / 'nudges')
                slot = companion.SessionSlot(session_id='agy-s', platform='AGY', title='T', model='model-beta-high')
                eng.slots['agy-s'] = slot
                eng.session = {'id': 'agy-s', 'platform': 'AGY', 'bound': True, 'title': 'T'}

                # Default follow falls back to None (primary .codex) when no Codex slot active
                self.assertEqual(eng._resolve_codex_profile(slot), None)

                # Pinned mode locks AGY->Codex to .codex-alt1
                eng.handle_control({'codex_account_mode': 'pinned', 'codex_selected_profile': '.codex-alt1'})
                self.assertEqual(eng._resolve_codex_profile(slot), '.codex-alt1')
                snap = eng.snapshot_state()['status']['model_config']['codex_account']
                self.assertEqual((snap['mode'], snap['active_profile']), ('pinned', '.codex-alt1'))

                # Rotate mode with codex_pool=None puts secondary accounts first, .codex last
                eng.handle_control({'codex_account_mode': 'rotate', 'codex_pool': None})
                self.assertEqual(eng._effective_codex_pool(), ['.codex-alt1', '.codex-alt2', '.codex-pro', '.codex'])
                self.assertEqual(eng._resolve_codex_profile(slot), '.codex-alt1')

                # Explicit empty pool [] MUST stay empty (never silently fall back to .codex)
                eng.handle_control({'codex_pool': []})
                self.assertEqual(eng._effective_codex_pool(), [])
                self.assertIsNone(eng._resolve_codex_profile(slot))
                empty_snap = eng.snapshot_state()['status']['model_config']['codex_account']
                self.assertEqual(empty_snap['active_profile'], '')
                self.assertEqual(empty_snap['last_used_profile'], '')

                # Explicit pool without .codex never touches primary .codex
                eng.handle_control({'codex_pool': ['.codex-alt1', '.codex-alt2']})
                self.assertEqual(eng._resolve_codex_profile(slot), '.codex-alt1')

    async def test_observe_rotates_on_usage_limit_cools_down_and_never_loops(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for name in ('.codex', '.codex-alt1', '.codex-alt2'):
                (home / name).mkdir()
            log = home / 'transcript.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>核查一下</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            with mock.patch.object(companion.locator, 'HOME', home):
                emitted = []
                eng = companion.CompanionEngine(emitted.append, nudge_dir=home / 'nudges')
                eng.codex_cooldown_s = 120.0
                eng.task_routes['AGY']['handin'] = {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'high'}
                eng.handle_control({'codex_account_mode': 'rotate', 'codex_pool': ['.codex-alt1', '.codex-alt2']})
                slot = companion.SessionSlot(session_id='s-rot', platform='AGY', title='R', model='model-beta-high', record_path=str(log))
                eng.slots['s-rot'] = slot
                eng.session = {'id': 's-rot', 'platform': 'AGY', 'bound': True, 'title': 'R'}
                companion.collector.tail_session('AGY', str(log), slot.tail)
                slot.tail.in_progress = False
                slot.handin_pending = True

                calls = []
                resets = []

                class _FakePoolCh:
                    def __init__(self, prof):
                        self.prof = prof
                    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                        return f'tid-{self.prof}'
                    async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                        calls.append(self.prof)
                        if self.prof == '.codex-alt1':
                            raise RuntimeError('[usageLimitExceeded] You hit your usage limit.')
                        on_delta('交卷发现一项问题\n\n细节\n---PHRASING---\n请补测这项。')
                        return {'tid': tid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}
                    async def reset(self):
                        resets.append(self.prof)

                eng.codex_channels['.codex-alt1'] = _FakePoolCh('.codex-alt1')
                eng.codex_channels['.codex-alt2'] = _FakePoolCh('.codex-alt2')
                logged = []
                with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                    await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')

                self.assertEqual(calls, ['.codex-alt1', '.codex-alt2'])
                self.assertEqual(resets, ['.codex-alt1'])
                self.assertEqual(eng._codex_last_used_profile, '.codex-alt2')
                self.assertIn('.codex-alt1', eng._codex_cooldown_remaining())
                rot_ev = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'codex_profile_rotated')
                self.assertEqual((rot_ev['data']['from_profile'], rot_ev['data']['to_profile']), ('.codex-alt1', '.codex-alt2'))
                done_ev = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'observe_done')
                self.assertEqual(done_ev['data']['codex_profile'], '.codex-alt2')

                # Exhaust remaining account too -> stops cleanly without probing/extending cooldown again
                class _AlwaysLimitCh:
                    def __init__(self, prof): self.prof = prof
                    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''): return f'tid-{self.prof}'
                    async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                        calls.append(f'fail:{self.prof}')
                        raise RuntimeError('[usageLimitExceeded] exhausted')
                    async def reset(self): resets.append(f'rst:{self.prof}')

                eng.codex_channels['.codex-alt2'] = _AlwaysLimitCh('.codex-alt2')
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertIn('轮询池 Codex 账号额度均已达上限', slot.focus_label)
                alt1_deadline = eng._codex_cooldown_until['.codex-alt1']
                calls.clear()
                # Next call while all accounts cooling MUST NOT probe any channel or push deadline forward
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(calls, [])
                self.assertEqual(eng._codex_cooldown_until['.codex-alt1'], alt1_deadline)
                self.assertEqual(eng.snapshot_state()['status']['model_config']['codex_account']['active_profile'], '')

                # Reset cooldown unlocks immediately
                eng.handle_control({'clear_codex_cooldown': True})
                self.assertEqual(eng._codex_cooldown_remaining(), {})
                self.assertEqual(eng._resolve_codex_profile(slot), '.codex-alt1')

    async def test_handle_ask_rotates_on_usage_limit(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for name in ('.codex', '.codex-alt1', '.codex-alt2'):
                (home / name).mkdir()
            log = home / 'transcript.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            with mock.patch.object(companion.locator, 'HOME', home):
                emitted = []
                eng = companion.CompanionEngine(emitted.append, nudge_dir=home / 'nudges')
                eng.task_routes['AGY']['consult'] = {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'}
                eng.handle_control({'codex_account_mode': 'rotate', 'codex_pool': ['.codex-alt1', '.codex-alt2']})
                slot = companion.SessionSlot(session_id='s-ask-r', platform='AGY', title='AR', model='model-beta-high', record_path=str(log))
                eng.slots['s-ask-r'] = slot
                eng.session = {'id': 's-ask-r', 'platform': 'AGY', 'bound': True, 'title': 'AR'}
                collector_mod = companion.collector
                collector_mod.tail_session('AGY', str(log), slot.tail)

                class _FakeAskCh:
                    def __init__(self, prof): self.prof = prof
                    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''): return f'ask-{self.prof}'
                    async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                        if self.prof == '.codex-alt1':
                            raise RuntimeError('[usageLimitExceeded] hit')
                        on_delta('备用号回答成功')
                        return {'tid': tid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}
                    async def reset(self): return None

                eng.codex_channels['.codex-alt1'] = _FakeAskCh('.codex-alt1')
                eng.codex_channels['.codex-alt2'] = _FakeAskCh('.codex-alt2')
                await eng.handle_ask({'prompt': '怎么看？', 'angle': 'free'})
                self.assertEqual(eng._codex_last_used_profile, '.codex-alt2')
                self.assertIn('.codex-alt1', eng._codex_cooldown_remaining())

    def test_codex_account_info_and_disabled_profiles(self):
        import base64
        import os

        def _fake_jwt(payload: dict) -> str:
            hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode('ascii').rstrip('=')
            body = base64.urlsafe_b64encode(json.dumps(payload).encode('utf-8')).decode('ascii').rstrip('=')
            return f'{hdr}.{body}.sig'

        def _write_auth(folder: Path, name: str, id_plan: str | None, ac_plan: str | None = None, email: str = 'secret@example.com'):
            folder.mkdir(exist_ok=True)
            id_payload = {'name': name, 'email': email}
            if id_plan is not None:
                id_payload['https://api.openai.com/auth'] = {'chatgpt_plan_type': id_plan}
            ac_payload = {}
            if ac_plan is not None:
                ac_payload['https://api.openai.com/auth'] = {'chatgpt_plan_type': ac_plan}
            (folder / 'auth.json').write_text(
                json.dumps({
                    'tokens': {
                        'id_token': _fake_jwt(id_payload),
                        'access_token': _fake_jwt(ac_payload),
                    }
                }),
                encoding='utf-8',
            )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_auth(home / '.codex', 'Alice', 'prolite')
            _write_auth(home / '.codex-alt1', 'Bob', None, ac_plan='plus')
            _write_auth(home / '.codex-pro', 'Charlie', 'free')
            (home / '.codex-empty').mkdir()
            (home / '.codex-broken').mkdir()
            (home / '.codex-broken' / 'auth.json').write_text('{bad json', encoding='utf-8')

            with mock.patch.object(companion.locator, 'HOME', home):
                info_main = companion.locator.codex_account_info('.codex')
                self.assertEqual(info_main['name'], 'Alice')
                self.assertEqual(info_main['plan'], 'prolite')
                self.assertEqual(info_main['plan_label'], 'Pro')
                self.assertEqual(info_main['label'], 'Alice · Pro (.codex)')
                self.assertEqual(info_main['short_label'], 'Alice·Pro')
                self.assertNotIn('email', info_main)
                self.assertNotIn('secret@example.com', json.dumps(info_main))
                self.assertNotIn('id_token', json.dumps(info_main))

                info_alt1 = companion.locator.codex_account_info('.codex-alt1')
                self.assertEqual(info_alt1['plan'], 'plus')
                self.assertEqual(info_alt1['plan_label'], 'Plus')
                self.assertEqual(info_alt1['label'], 'Bob · Plus (.codex-alt1)')

                info_free = companion.locator.codex_account_info('.codex-pro')
                self.assertEqual(info_free['plan_label'], 'Free')
                self.assertEqual(companion.locator.codex_account_info('.codex-empty')['label'], '.codex-empty')
                self.assertEqual(companion.locator.codex_account_info('.codex-broken')['label'], '.codex-broken')

                # Default pool (no disabled accounts) keeps free accounts available for users who rely on them
                eng = companion.CompanionEngine(lambda _m: None, nudge_dir=home / 'nudges')
                eng.handle_control({'codex_account_mode': 'rotate', 'codex_pool': None, 'codex_disabled_profiles': []})
                self.assertEqual(
                    eng._effective_codex_pool(),
                    ['.codex-alt1', '.codex-broken', '.codex-empty', '.codex-pro', '.codex'],
                )

                # User-configured disabled_profiles excludes account from default pool, explicit pool, and pinned mode
                eng.handle_control({'codex_disabled_profiles': ['.codex-pro']})
                self.assertEqual(
                    eng._effective_codex_pool(),
                    ['.codex-alt1', '.codex-broken', '.codex-empty', '.codex'],
                )
                snap = eng.snapshot_state()['status']['model_config']['codex_account']
                self.assertIn('.codex-pro', snap['available'])
                self.assertNotIn('.codex-pro', snap['pool'])
                self.assertEqual(snap['disabled_profiles'], ['.codex-pro'])
                self.assertEqual(snap['account_info']['.codex']['label'], 'Alice · Pro (.codex)')
                self.assertNotIn('secret@example.com', json.dumps(snap))

                eng.handle_control({'codex_pool': ['.codex-pro', '.codex-alt1']})
                self.assertEqual(eng._effective_codex_pool(), ['.codex-alt1'])

                slot = companion.SessionSlot(session_id='s-dis', platform='AGY', title='D', model='model-beta-high', record_path='')
                eng.handle_control({'codex_account_mode': 'pinned', 'codex_selected_profile': '.codex-pro'})
                self.assertNotEqual(eng._resolve_codex_profile(slot), '.codex-pro')

                # Removing from disabled_profiles restores it immediately
                eng.handle_control({'codex_pool': None, 'codex_disabled_profiles': []})
                self.assertIn('.codex-pro', eng._effective_codex_pool())

                # Updating auth.json refreshes cache on mtime change
                auth_pro = home / '.codex-pro' / 'auth.json'
                old_ns = auth_pro.stat().st_mtime_ns
                _write_auth(home / '.codex-pro', 'Charlie', 'plus')
                os.utime(auth_pro, ns=(old_ns + 5_000_000_000, old_ns + 5_000_000_000))
                self.assertEqual(companion.locator.codex_account_info('.codex-pro')['label'], 'Charlie · Plus (.codex-pro)')

    async def test_unified_agy_and_custom_account_pools(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_root = root / 'agy_accounts'
            (agy_root / 'alt1').mkdir(parents=True)
            log = root / 'transcript.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>检查跨平台账号池</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')

            with mock.patch.object(companion.locator, 'AGY_ACCOUNTS_DIR', agy_root):
                # 1. AGY account discovery, validation, traversal guard & clean_child_env isolation
                self.assertEqual(companion.locator.list_agy_accounts(), ['default', 'alt1'])
                self.assertEqual(companion.locator.agy_account('default'), 'default')
                self.assertEqual(companion.locator.agy_account('alt1'), 'alt1')
                self.assertIsNone(companion.locator.agy_account('../escape'))
                self.assertIsNone(companion.locator.agy_home('default'))
                self.assertEqual(companion.locator.agy_home('alt1'), agy_root / 'alt1')
                iso_env = companion.locator.clean_child_env(agy_home_override=agy_root / 'alt1')
                self.assertEqual(iso_env['USERPROFILE'], str(agy_root / 'alt1'))
                self.assertEqual(iso_env['HOME'], str(agy_root / 'alt1'))

                # 2. AGY multi-account rotate on RESOURCE_EXHAUSTED + eng.agy proxy compatibility + track key isolation
                emitted = []
                eng = companion.CompanionEngine(emitted.append, nudge_dir=root / 'nudges')
                eng.codex_cooldown_s = 300.0
                eng.task_routes['AGY']['realtime'] = {'provider': 'AGY', 'model': 'model-beta', 'effort': 'high'}
                eng.handle_control({
                    'account_pools': {
                        'AGY': {'mode': 'rotate', 'pool': ['default', 'alt1'], 'disabled': []},
                    }
                })
                slot = companion.SessionSlot(session_id='s-agy-r', platform='AGY', title='AGY-R', model='model-beta-high', record_path=str(log))
                eng.slots['s-agy-r'] = slot
                eng.session = {'id': 's-agy-r', 'platform': 'AGY', 'bound': True, 'title': 'AGY-R'}
                companion.collector.tail_session('AGY', str(log), slot.tail)

                agy_calls: list[str] = []
                class _FakeAgyAcc:
                    def __init__(self, prof):
                        self.prof = prof
                    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                        return f'agy-{self.prof}'
                    async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                        agy_calls.append(self.prof)
                        if self.prof == 'default':
                            raise RuntimeError('RESOURCE_EXHAUSTED: quota exceeded')
                        out = 'FOCUS: 备用号正常接力\nSILENT'
                        on_delta(out)
                        return {'sid': tid, 'text': out, 'usage': {}, 'total': 0.01}
                    async def reset(self):
                        return None

                eng.agy = _FakeAgyAcc('default')  # verifies backward-compatible eng.agy property proxy
                self.assertIs(eng.agy_channels['default'], eng.agy)
                eng.agy_channels['alt1'] = _FakeAgyAcc('alt1')
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertEqual(agy_calls, ['default', 'alt1'])
                self.assertEqual(eng._account_last_used['AGY'], 'alt1')
                self.assertIn('default', eng._account_cooldown_remaining('AGY'))
                self.assertTrue(any('@alt1' in k[2] for k in slot.route_tracks))

                # Disabled AGY account excluded cleanly
                eng.handle_control({'account_pools': {'AGY': {'disabled': ['alt1']}}})
                self.assertNotIn('alt1', eng._effective_account_pool('AGY'))
                eng.handle_control({'clear_account_cooldown': 'all'})
                self.assertEqual(eng._account_cooldown_remaining('AGY'), {})

                # 3. Custom API failover: HTTP 429 uses short cooldown (<=90s), skips incompatible model api-c, hits api-b
                eng.handle_control({
                    'custom_apis': [
                        {'id': 'api-a', 'name': 'A', 'base_url': 'https://a.example/v1', 'api_key': 'k1', 'models': 'm-shared'},
                        {'id': 'api-c', 'name': 'C', 'base_url': 'https://c.example/v1', 'api_key': 'k3', 'models': 'other-only'},
                        {'id': 'api-b', 'name': 'B', 'base_url': 'https://b.example/v1', 'api_key': 'k2', 'models': 'm-shared'},
                    ],
                    'account_pools': {
                        'Custom': {'mode': 'rotate', 'pool': None, 'disabled': []},
                    },
                })
                eng.task_routes['AGY']['consult'] = {'provider': 'Custom:api-a', 'model': 'm-shared', 'effort': 'follow'}
                cust_calls: list[str] = []
                class _FakeCustomCh:
                    def __init__(self, aid):
                        self.aid = aid
                    async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                        return f'cust-{self.aid}'
                    async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                        cust_calls.append(self.aid)
                        if self.aid == 'api-a':
                            raise RuntimeError('HTTP 429 too many requests')
                        on_delta('备用兼容接口成功')
                        return {'tid': tid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}
                    async def reset(self):
                        return None

                for aid in ('api-a', 'api-b', 'api-c'):
                    eng.custom_channels[aid] = _FakeCustomCh(aid)
                await eng.handle_ask({'prompt': '测试故障切换', 'angle': 'free'})
                self.assertEqual(cust_calls, ['api-a', 'api-b'])
                self.assertEqual(eng._account_last_used['Custom'], 'api-b')
                cd_a = eng._account_cooldown_remaining('Custom').get('api-a', 0)
                self.assertGreater(cd_a, 0)
                self.assertLessEqual(cd_a, 90)
                self.assertIn('无支持模型', eng._pool_unavailable_reason('Custom', 'nonexistent-model'))

                # 4. Old codex_* controls stay synced with unified account_pools['Codex']
                (root / '.codex-alt1').mkdir(exist_ok=True)
                with mock.patch.object(companion.locator, 'HOME', root):
                    eng.handle_control({'codex_account_mode': 'rotate', 'codex_pool': ['.codex-alt1']})
                    self.assertEqual(eng.snapshot_state()['status']['model_config']['account_pools']['Codex']['mode'], 'rotate')
                    self.assertEqual(eng.account_pools['Codex']['pool'], ['.codex-alt1'])

    async def test_handin_exec_live_nudge_cross_track_visibility_and_carryover(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudge'
            log = td_p / 'u052.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>修复并核验</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'a.py', 'Target': 'x=1', 'Replacement': 'x=2'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            seen_packets: list[str] = []
            mode_ref = ['hi']
            class _FakeU052Agy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return f'u052-{mode_ref[0]}'
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    seen_packets.append(text)
                    if mode_ref[0] == 'hi':
                        on_delta('FOCUS: 交卷把关\nRISK: 方向偏离主目标\n\n核查一手差异\n---PHRASING---\n这里方向偏了，请先回到主目标。')
                    elif mode_ref[0] == 'hi_soft':
                        on_delta('FOCUS: 交卷轻拍\nNOTE: 可先简化步骤\n\n详见差异')
                    elif mode_ref[0] == 'dr':
                        on_delta('FOCUS: 草稿审阅\nRISK: 草稿不拍肩\n\n仅给用户看')
                    elif mode_ref[0] == 'rt':
                        on_delta('FOCUS: 实时质检\n循环内重复读盘\n\n见 b.py:1')
                    else:
                        on_delta('FOCUS: 交卷复核\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
            eng.agy = _FakeU052Agy()
            slot = companion.SessionSlot(session_id='u052', platform='AGY', title='U052', model='gemini-test', record_path=str(log))
            eng.slots['u052'] = slot
            eng.session = {'id': 'u052', 'platform': 'AGY', 'bound': True, 'title': 'U052'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            self.assertTrue(slot.tail.in_progress)

            # 1. Execution-time handin hooks main AI live with source_track='handin', audience='ai' & no phrasing
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            hi_rec = eng.store.list_sorted('u052')[0]
            hi_oid = hi_rec['opinion_id']
            self.assertEqual(hi_rec['audience'], 'ai')
            self.assertEqual(hi_rec['source_track'], 'handin')
            self.assertEqual(hi_rec['draft_phrasing'], '')
            self.assertFalse(hi_rec['can_adopt'])
            self.assertTrue(hi_rec.get('nudge_queued'))
            self.assertNotIn('nudge_status', hi_rec)
            self.assertIn('【本次去向】主AI执行中轻拍（仅面向主AI，不输出 ---PHRASING---）', seen_packets[-1])

            q_items = json.loads((nudge_dir / 'agy.u052.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q_items), 1)
            self.assertFalse(q_items[0].get('carry_over'))
            self.assertEqual(q_items[0].get('source_track'), 'handin')

            # 2. Sibling realtime track sees [交卷轨] and 投递:pending in unified 【在屏提醒】, and enqueues its own live nudge
            mode_ref[0] = 'rt'
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'b.py', 'Target': 'y=1', 'Replacement': 'y=2'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            self.assertIn('【在屏提醒】', seen_packets[-1])
            self.assertIn(f'{hi_oid} [交卷轨] (ai/risk/aligned | 投递:pending): 方向偏离主目标', seen_packets[-1])
            self.assertNotIn('【另一轨参考（只读）】', seen_packets[-1])
            rt_rec = next(o for o in eng.store.list_sorted('u052') if o['opinion_id'] != hi_oid)
            rt_oid = rt_rec['opinion_id']
            self.assertEqual(rt_rec['source_track'], 'realtime')
            self.assertTrue(rt_rec.get('nudge_queued'))

            # 2b. Reverse visibility: handin track sees [实时轨] and 投递:pending in unified 【在屏提醒】
            mode_ref[0] = 'hi_silent'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            self.assertIn(f'{rt_oid} [实时轨] (ai/normal/aligned | 投递:pending): 循环内重复读盘', seen_packets[-1])

            # 3. Single drain delivers BOTH tracks together; sent receipt clears nudge_queued; SYSTEM_MESSAGE advances both to 'received'
            consumed = nudge_hook.consume_nudges_detailed('u052', active_turn_id='agy-1', nudge_dir=nudge_dir, platform='AGY')
            self.assertEqual(len(consumed['delivered']), 2)
            ctx = nudge_hook.format_nudge_context(consumed['delivered'])
            self.assertIn(f'[{hi_oid} | 交卷轨 | 高危核查]', ctx)
            self.assertIn(f'[{rt_oid} | 实时轨 | 轻提示]', ctx)
            nudge_hook.record_sent_receipts('u052', 'AGY', consumed['delivered'], nudge_dir=nudge_dir)
            self.assertTrue(eng._poll_nudge_receipts(slot))
            self.assertNotIn('nudge_queued', eng.store._items['u052'][hi_oid])
            self.assertNotIn('nudge_queued', eng.store._items['u052'][rt_oid])
            self.assertEqual(eng.store._items['u052'][hi_oid]['nudge_status']['phase'], 'sent')
            self.assertEqual(eng.store._items['u052'][rt_oid]['nudge_status']['phase'], 'sent')

            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'SYSTEM_SDK', 'type': 'SYSTEM_MESSAGE', 'content': ctx}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            self.assertTrue(eng._sync_nudge_progress(slot))
            self.assertEqual(eng.store._items['u052'][hi_oid]['nudge_status']['phase'], 'received')
            self.assertEqual(eng.store._items['u052'][rt_oid]['nudge_status']['phase'], 'received')
            snap_rt = eng._load_native_snapshot(slot, 'u052', 'AGY')
            rcpt_evs = [e for e in snap_rt.events if e.kind == '回执']
            self.assertTrue(
                rcpt_evs
                and f'[交卷轨] 卡 {hi_oid}：方向偏离主目标' in rcpt_evs[-1].title
                and f'[实时轨] 卡 {rt_oid}：循环内重复读盘' in rcpt_evs[-1].title
                and rcpt_evs[-1].detail == ''
                and set(rcpt_evs[-1].receipt_ids) == {hi_oid, rt_oid}
            )

            # 4. Dropped receipt clears stale nudge_queued so 【在屏提醒】 stops showing pending
            mode_ref[0] = 'hi_soft'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            hi_soft = next(o for o in eng.store.list_sorted('u052') if o['opinion_id'] not in (hi_oid, rt_oid))
            self.assertTrue(hi_soft.get('nudge_queued'))
            nudge_hook.clear_session_nudges('u052', nudge_dir=nudge_dir, platform='AGY')
            nudge_hook.record_sent_receipts(
                'u052', 'AGY', [],
                dropped=[{'opinion_id': hi_soft['opinion_id'], 'revision': hi_soft['revision'], 'turn_id': 'agy-1', 'platform': 'AGY', 'reason': 'expired', 'source_track': 'handin'}],
                nudge_dir=nudge_dir,
            )
            self.assertTrue(eng._poll_nudge_receipts(slot))
            self.assertNotIn('nudge_queued', eng.store._items['u052'][hi_soft['opinion_id']])
            self.assertEqual(eng.store._items['u052'][hi_soft['opinion_id']]['nudge_status']['phase'], 'expired')

            # 5. Stopped handin (in_progress=False) writes carry_over=True with accurate level ('hard' for RISK, 'soft' for normal/DIVERGE)
            slot.tail.in_progress = False
            mode_ref[0] = 'hi'
            logged: list[tuple] = []
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            q_stop = json.loads((nudge_dir / 'agy.u052.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q_stop), 1)
            self.assertTrue(q_stop[0].get('carry_over'))
            self.assertEqual(q_stop[0].get('level'), 'hard')
            self.assertEqual(q_stop[0].get('source_track'), 'handin')
            self.assertTrue(any(
                len(a) >= 3 and a[2] == 'nudge_decision' and kw['data'].get('result') == 'skipped_not_in_progress' and kw['data'].get('source_track') == 'handin'
                for a, kw in logged
            ))
            co_risk_rec = next(o for o in eng.store.list_sorted('u052') if o['opinion_id'] == q_stop[0]['opinion_id'])
            self.assertTrue(co_risk_rec.get('nudge_queued'))

            # 5b. Normal / non-RISK stopped handin ALSO writes carry_over=True with level='soft' and preserves earlier hard carry_over
            mode_ref[0] = 'hi_soft'
            logged.clear()
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            q_soft = json.loads((nudge_dir / 'agy.u052.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q_soft), 2)
            self.assertEqual(
                {(it['opinion_id'], it.get('level'), bool(it.get('carry_over')), it.get('source_track')) for it in q_soft},
                {
                    (co_risk_rec['opinion_id'], 'hard', True, 'handin'),
                    (next(o for o in eng.store.list_sorted('u052') if o['opinion_id'] != co_risk_rec['opinion_id'] and o.get('summary') == 'NOTE: 可先简化步骤')['opinion_id'], 'soft', True, 'handin'),
                },
            )
            co_soft_item = next(it for it in q_soft if it['level'] == 'soft')
            co_soft_rec = next(o for o in eng.store.list_sorted('u052') if o['opinion_id'] == co_soft_item['opinion_id'])
            self.assertTrue(co_soft_rec.get('nudge_queued'))
            self.assertTrue(any(
                len(a) >= 3 and a[2] == 'carryover_enqueued' and kw['data'].get('level') == 'soft' and kw['data'].get('source_track') == 'handin'
                for a, kw in logged
            ))

            # 6. Draft remains strictly forbidden from nudging
            nudge_hook.clear_session_nudges('u052', nudge_dir=nudge_dir, platform='AGY')
            slot.tail.in_progress = True
            mode_ref[0] = 'dr'
            logged.clear()
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng._run_observe(slot.session_gen, '我的草稿', slot=slot, origin='draft', mode='draft')
            self.assertFalse((nudge_dir / 'agy.u052.json').exists())
            self.assertTrue(any(
                len(a) >= 3 and a[2] == 'nudge_decision' and kw['data'].get('result') == 'skipped_origin_draft'
                for a, kw in logged
            ))

    async def test_tracks_own_their_cards_no_cross_track_update_or_retract(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudge'
            log = td_p / 'own.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>双轨隔离验证</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'a.py', 'Target': 'x=1', 'Replacement': 'x=2'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            reply_ref = ['']
            turn_calls = [0]
            class _FakeOwnAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'own-tid'
                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    turn_calls[0] += 1
                    on_delta(reply_ref[0])
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            def _append_step(tag: str) -> None:
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': f'{tag}.py', 'Target': 'a=1', 'Replacement': 'a=2'}}]}, ensure_ascii=False) + '\n')
                    f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n')
                companion.collector.tail_session('AGY', log, slot.tail)
                slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
            eng.agy = _FakeOwnAgy()
            slot = companion.SessionSlot(session_id='own1', platform='AGY', title='Own', model='gemini-test', record_path=str(log))
            eng.slots['own1'] = slot
            eng.session = {'id': 'own1', 'platform': 'AGY', 'bound': True, 'title': 'Own'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.tail.in_progress = True

            # 1. Realtime emits a card & enqueues its nudge
            reply_ref[0] = 'FOCUS: 实时\nRISK: 4.2GB CPU 卸载根因\n\n见日志'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            self.assertEqual(turn_calls[0], 1)
            rt_rec = next(o for o in eng.store.list_sorted('own1') if o['source_track'] == 'realtime')
            rt_oid = rt_rec['opinion_id']

            # 2. UPDATE referencing realtime's card a creates independent card b (ref_id=a); original card a & nudge untouched
            reply_ref[0] = f'FOCUS: 交卷接续\nUPDATE {rt_oid}: 交卷自己发现的超时\n\n见输出'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            self.assertEqual(turn_calls[0], 2)
            hi_rec = next(o for o in eng.store.list_sorted('own1') if o['source_track'] == 'handin')
            hi_oid = hi_rec['opinion_id']
            self.assertNotEqual(hi_oid, rt_oid)
            self.assertEqual(hi_rec['ref_id'], rt_oid)
            self.assertEqual(eng.store._items['own1'][rt_oid]['summary'], '4.2GB CPU 卸载根因')
            self.assertEqual(hi_rec['summary'], '交卷自己发现的超时')
            q_both = json.loads((nudge_dir / 'agy.own1.json').read_text(encoding='utf-8'))['items']
            self.assertEqual({(it['opinion_id'], it['source_track']) for it in q_both}, {(rt_oid, 'realtime'), (hi_oid, 'handin')})

            # 3. Cross-track RETRACT only appends annotated deny record; target card stays visible in list_sorted & queue intact
            _append_step('s3_cross')
            reply_ref[0] = f'FOCUS: 交卷反对\nRETRACT {rt_oid} obsolete'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            reply_ref[0] = f'FOCUS: 实时反对\nRETRACT {hi_oid} obsolete'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            on_screen_ids = {o['opinion_id'] for o in eng.store.list_sorted('own1')}
            self.assertIn(rt_oid, on_screen_ids)
            self.assertIn(hi_oid, on_screen_ids)
            self.assertTrue(any(r.get('kind') == 'deny' and r.get('ref_id') == rt_oid and r.get('source_track') == 'handin' for r in eng.store._items['own1'].values()))
            self.assertTrue(any(r.get('kind') == 'deny' and r.get('ref_id') == hi_oid and r.get('source_track') == 'realtime' for r in eng.store._items['own1'].values()))

            # 3b. Same-track RETRACT appends independent deny record c referencing a; a stays untouched in ledger & hides from panel
            _append_step('s3')
            reply_ref[0] = f'FOCUS: 实时撤\nRETRACT {rt_oid} resolved'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            self.assertIn(rt_oid, eng.store._items['own1'])
            self.assertEqual(eng.store._items['own1'][rt_oid]['summary'], '4.2GB CPU 卸载根因')
            deny_c = next(r for r in eng.store._items['own1'].values() if r.get('kind') == 'deny' and r.get('ref_id') == rt_oid and r.get('source_track') == 'realtime')
            self.assertEqual(deny_c['reason'], 'resolved')
            self.assertNotIn(rt_oid, [o['opinion_id'] for o in eng.store.list_sorted('own1')])
            q_with_deny = json.loads((nudge_dir / 'agy.own1.json').read_text(encoding='utf-8'))['items']
            self.assertTrue(any(it['opinion_id'] == rt_oid and it.get('kind') != 'deny' for it in q_with_deny))
            self.assertTrue(any(it.get('kind') == 'deny' and it.get('ref_id') == rt_oid and it['opinion_id'] == deny_c['opinion_id'] for it in q_with_deny))
            ctx_deny = nudge_hook.format_nudge_context(q_with_deny)
            self.assertIn(f"[deny by 实时轨 id:{deny_c['opinion_id']} reason:resolved] {rt_oid}", ctx_deny)
            self.assertIn(f"[update:{rt_oid} → reply:{hi_oid} | 交卷轨 | 轻提示]", ctx_deny)

            # 4. Turn change (t1 -> t2): original a stays intact, b & deny c stay independent, handin carry_over still works!
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第二轮任务</USER_REQUEST>'}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '交卷'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.tail.in_progress = False
            await eng.poll_tick()
            reply_ref[0] = f'FOCUS: 第二轮交卷\nUPDATE {rt_oid}: RISK: 跨轮高危留存\n\n核验依据'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            # a, b, c all remain untouched in ledger & full list_ledger after turn switch
            self.assertIn(rt_oid, eng.store._items['own1'])
            self.assertEqual(eng.store._items['own1'][rt_oid]['priority'], 'risk')
            self.assertIn(hi_oid, eng.store._items['own1'])
            self.assertIn(deny_c['opinion_id'], eng.store._items['own1'])
            all_ledger = eng.store.list_ledger('own1', origin='main')
            self.assertTrue({rt_oid, hi_oid, deny_c['opinion_id']}.issubset({r['opinion_id'] for r in all_ledger}))
            # Cross-turn closure: t2 card referencing t1 ancestor a pulls a + deny c into t2 ledger & packet
            ledger_t2 = eng.store.list_ledger('own1', origin='main', turn_id=slot.tail.turn_id)
            self.assertTrue(any(r['opinion_id'] == rt_oid for r in ledger_t2))
            self.assertTrue(any(r['opinion_id'] == deny_c['opinion_id'] for r in ledger_t2))
            pkt_t2, _ = companion.surge_compiler.compile_beat(
                'handin', [], companion.surge_models.EnvContext(platform='AGY'), [companion.surge_models.UserMessage.from_text('U002', '第二轮任务')], 'NS',
                companion.surge_models.TrackCursor(), True, slot.tail.turn_id, 'U002',
                active_opinions=ledger_t2, start_label='U002',
            )
            self.assertIn(f"[deny by 实时轨 id:{deny_c['opinion_id']} reason:resolved] {rt_oid}", pkt_t2.text)
            t2_upd = next(r for r in ledger_t2 if r.get('turn_id') == slot.tail.turn_id and r.get('ref_id') == rt_oid)
            self.assertIn(f"[update:{rt_oid} → reply:{t2_upd['opinion_id']}]", pkt_t2.text)
            # Handin's own carry_over risk nudge still enqueued on stopped turn
            q_t2 = json.loads((nudge_dir / 'agy.own1.json').read_text(encoding='utf-8'))['items']
            self.assertTrue(any(it.get('carry_over') and it.get('source_track') == 'handin' for it in q_t2))

            # 5. Track-scoped focus_errors: handin error survives realtime FOCUS & realtime fail/recover, cleared ONLY by handin success
            slot.focus_errors['handin'] = '核对暂未完成：Codex 额度已达上限'
            eng.handle_control({'codex_account_mode': 'rotate'})
            self.assertEqual(eng.snapshot_state()['status']['focus_label'], '核对暂未完成：Codex 额度已达上限')
            _append_step('s5')
            eng.quiet = True
            slot.tail.in_progress = True
            reply_ref[0] = 'FOCUS: 实时焦点\n不入队的卡\n\n细节'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            self.assertEqual(eng.snapshot_state()['status']['focus_label'], '核对暂未完成：Codex 额度已达上限')
            # Realtime fails then recovers -> STILL must NOT clear handin's error
            slot.focus_errors['realtime'] = '核对暂未完成：模型额度已达上限'
            _append_step('s5r')
            reply_ref[0] = 'SILENT'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='realtime')
            self.assertEqual(eng.snapshot_state()['status']['focus_label'], '核对暂未完成：Codex 额度已达上限')
            self.assertNotIn('realtime', slot.focus_errors)
            # Handin success clears its own error label without leaking AI-only realtime FOCUS onto UI focus_label
            _append_step('s5b')
            reply_ref[0] = 'SILENT'
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            self.assertEqual(slot.focus_errors, {})
            self.assertEqual(eng.snapshot_state()['status']['focus_label'], '')
            unqueued = next(o for o in eng.store.list_sorted('own1') if o['summary'] == '不入队的卡')
            self.assertNotIn('nudge_queued', unqueued)
            pkt_chk, _ = companion.surge_compiler.compile_beat(
                'handin', [], companion.surge_models.EnvContext(platform='AGY'), [companion.surge_models.UserMessage.from_text('U002', 'hi')], 'NS',
                companion.surge_models.TrackCursor(), True, slot.tail.turn_id, 'U002',
                active_opinions=eng.store.list_ledger('own1', origin='main', turn_id=slot.tail.turn_id), start_label='U002',
            )
            self.assertIn(f"{unqueued['opinion_id']} [实时轨] (ai/normal/aligned): 不入队的卡", pkt_chk.text)

    async def test_compaction_fastlane_waits_for_first_post_action(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log = td_p / 'agy_comp.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')
            slot = companion.SessionSlot(session_id='cmp1', platform='AGY', title='Cmp', record_path=str(log))
            eng.slots['cmp1'] = slot
            eng.session = {'id': 'cmp1', 'platform': 'AGY', 'bound': True, 'title': 'Cmp'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.active_turn_id = slot.tail.turn_id
            slot.route_tracks[('realtime', 'AGY', '')] = companion.ThreadTrack(tid='t1')
            slot.last_realtime_done_at = companion.time.monotonic()
            slot.dirty_urgent = False
            spawned: list[dict] = []
            eng._spawn_observe = lambda editor_text, **kw: spawned.append(kw) if kw.get('origin') == 'main' else None

            # Step 1: only CHECKPOINT appended -> arms post_compaction_pending, does NOT fire urgent fastlane yet
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'SYSTEM', 'type': 'CHECKPOINT', 'content': 'summary'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertTrue(slot.post_compaction_pending)
            self.assertFalse(slot.dirty_urgent)
            self.assertEqual(spawned, [])

            # Step 2: first post-compaction PLANNER_RESPONSE -> consumes pending & arms dirty_urgent fastlane
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                    'tool_calls': [{'name': 'read_file', 'args': {'Path': 'd:/repo/a.py'}}],
                }, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertFalse(slot.post_compaction_pending)
            self.assertTrue(slot.dirty_urgent)

            # Once merge window passes, fastlane fires immediately even inside REALTIME_MIN_INTERVAL_S
            slot.dirty_since = companion.time.monotonic() - (companion.MERGE_WINDOW_S + 0.1)
            await eng.poll_tick()
            self.assertEqual(len(spawned), 1)
            self.assertTrue(spawned[0].get('urgent'))

    def test_cross_window_context_concurrent_edits_and_risk_history(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')
            repo = td_p / 'repo'
            repo.mkdir()
            s1 = companion.SessionSlot(session_id='win-a', platform='AGY', title='窗口甲', cwd=str(repo))
            s1.resolved_doc_root = repo
            s1.tail.in_progress = True
            s1.tail.tool_events.append({'name': 'edit_file', 'summary': f'edit_file {repo / "shared.py"}'})

            s2 = companion.SessionSlot(session_id='win-b', platform='AGY', title='窗口乙', cwd=str(repo))
            s2.resolved_doc_root = repo
            s2.tail.in_progress = True
            s2.tail.tool_events.append({'name': 'edit_file', 'summary': f'edit_file {repo / "other.py"}'})

            eng.slots = {'win-a': s1, 'win-b': s2}
            # Different files in same repo -> no concurrent edit warning
            self.assertEqual(eng._build_cross_window_context(s1, 'win-a'), '')

            # Two different repos editing same relative/basename file -> MUST NOT falsely warn
            repo_b = td_p / 'repo_b'
            repo_b.mkdir()
            s3 = companion.SessionSlot(session_id='win-d', platform='AGY', title='他仓丙', cwd=str(repo_b))
            s3.resolved_doc_root = repo_b
            s3.tail.in_progress = True
            s3.tail.tool_events.append({'name': 'edit_file', 'summary': 'edit_file shared.py'})
            s1.tail.tool_events.append({'name': 'edit_file', 'summary': 'edit_file shared.py'})
            eng.slots['win-d'] = s3
            eng._record_recent_risk(str(repo_b), {'shared.py'}, '他仓同名文件旧雷', session_id='win-d', project_root=str(repo_b))
            self.assertEqual(eng._build_cross_window_context(s1, 'win-a'), '')
            eng.slots.pop('win-d', None)
            eng._recent_risk_history.clear()

            # Overlapping file -> triggers real-time warning
            s2.tail.tool_events.append({'name': 'edit_file', 'summary': f'edit_file {repo / "shared.py"}'})
            ctx_ov = eng._build_cross_window_context(s1, 'win-a')
            self.assertIn('【并发编辑提醒（实况）】', ctx_ov)
            self.assertIn('窗口乙', ctx_ov)
            self.assertIn('shared.py', ctx_ov)

            # Idle foreground window (in_progress=False) with fresh last_activity_at but stale/zero last_edit_at -> NO false warning
            s2.tail.in_progress = False
            s2.last_activity_at = companion.time.monotonic()
            s2.last_edit_at = 0.0
            self.assertEqual(eng._build_cross_window_context(s1, 'win-a'), '')
            s2.last_edit_at = companion.time.monotonic()
            ctx_recent = eng._build_cross_window_context(s1, 'win-a')
            self.assertIn('【并发编辑提醒（实况）】', ctx_recent)
            self.assertIn('近期刚改', ctx_recent)
            s2.tail.in_progress = True

            # Risk history: filters self, matches other window on project_root, fixed HH:MM, max 3
            s2.tail.tool_events.clear()
            eng._record_recent_risk(str(repo), set(), '本窗口自己的旧雷', session_id='win-a', project_root=str(repo))
            for i in range(4):
                eng._record_recent_risk(str(repo), set(), f'隔壁踩雷-{i}', session_id='win-c', project_root=str(repo))
            ctx_hist = eng._build_cross_window_context(s1, 'win-a')
            self.assertNotIn('【并发编辑提醒（实况）】', ctx_hist)
            self.assertIn('【同项目近期踩雷前科（仅供查旧案，非实时编辑状态）】', ctx_hist)
            self.assertNotIn('本窗口自己的旧雷', ctx_hist)
            self.assertRegex(ctx_hist, r'\[\d{2}:\d{2}\] 隔壁踩雷-3')
            self.assertEqual(ctx_hist.count('隔壁踩雷-'), 3)

    async def test_codex_default_key_normalized_and_mixed_agy_codex_share_channel_not_tracks(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudges')
            ch_none = await eng._ensure_codex(None)
            ch_dot = await eng._ensure_codex('.codex')
            self.assertIs(ch_none, ch_dot)
            self.assertIn('.codex', eng.codex_channels)
            self.assertNotIn(None, eng.codex_channels)
            # Separate tracks for AGY slot borrowing Codex main vs Codex slot directly using main
            s_agy = companion.SessionSlot(session_id='m-agy', platform='AGY', title='AGY')
            s_cdx = companion.SessionSlot(session_id='m-cdx', platform='Codex', title='CDX', profile='.codex')
            t_agy, _, _ = eng._resolve_observe_track(s_agy, mode='handin', exec_provider='Codex', model='codex-beta', source_platform='AGY', codex_profile=None)
            t_cdx, _, _ = eng._resolve_observe_track(s_cdx, mode='handin', exec_provider='Codex', model='codex-beta', source_platform='Codex', codex_profile='.codex')
            self.assertIsNot(t_agy, t_cdx)
            self.assertEqual(t_agy.account_id, '.codex')
            self.assertEqual(t_cdx.account_id, '.codex')
            cooled = eng._mark_account_cooldown('Codex', None, duration_s=60)
            self.assertEqual(cooled, '.codex')
            self.assertIn('.codex', eng._account_cooldown_remaining('Codex'))
            await ch_dot.close()

    async def test_rotation_init_quota_error_no_unbound_local_and_invalidates_other_slots(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log = td_p / 'agy_rot.jsonl'
            log.write_text(json.dumps({
                'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始</USER_REQUEST>',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')
            eng.account_pools['Codex'] = {'mode': 'rotate', 'selected': '', 'pool': ['.codex-alt1', '.codex-alt2'], 'disabled': []}
            s1 = companion.SessionSlot(session_id='r1', platform='AGY', title='R1', model='gemini-test', record_path=str(log))
            s2 = companion.SessionSlot(session_id='r2', platform='Codex', title='R2', model='codex-beta', profile='.codex-alt1')
            s2.route_tracks[('handin', 'Codex', 'codex-beta')] = companion.ThreadTrack(provider='Codex', model='codex-beta', account_id='.codex-alt1', tid='old-s2-tid')
            s2.consult_threads['c-alt1'] = 'c-old-alt1'
            s2.consult_meta['c-alt1'] = ('Codex', 'codex-beta', '.codex-alt1')
            s2.consult_threads['c-alt2'] = 'c-keep-alt2'
            s2.consult_meta['c-alt2'] = ('Codex', 'codex-beta', '.codex-alt2')
            eng.slots = {'r1': s1, 'r2': s2}
            eng.session = {'id': 'r1', 'platform': 'AGY', 'bound': True, 'title': 'R1'}
            companion.collector.tail_session('AGY', log, s1.tail)
            reset_log: list[str] = []

            class _FailInitCdx:
                def __init__(self, label):
                    self.label = label
                async def open_thread(self, model, contract='', *, effort=None):
                    if self.label == '.codex-alt1':
                        raise RuntimeError('usageLimitExceeded: quota exceeded')
                    return 'fresh-alt2-tid'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                    return {'tid': tid, 'text': 'SILENT', 'usage': {}}
                async def reset(self):
                    reset_log.append(self.label)

            eng.codex_channels['.codex-alt1'] = _FailInitCdx('.codex-alt1')
            eng.codex_channels['.codex-alt2'] = _FailInitCdx('.codex-alt2')
            fake_snap = companion.surge_models.NativeSnapshot(
                platform='AGY', sig=('rot', 'r1', 1),
                env=companion.surge_models.EnvContext(cwd=str(td_p), model='gemini-test'),
                events=[],
                user_msgs=[companion.surge_models.UserMessage.from_text('U001', '开始')],
                turn_id='agy-1', u_num='U001', default_u_num='U001',
            )
            with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                with mock.patch.object(eng, '_validate_account_id', side_effect=lambda _p, raw: raw):
                    with mock.patch.object(eng, '_resolve_task_route', return_value=('Codex', 'codex-beta', 'high')):
                        with mock.patch.object(companion.locator, 'list_codex_accounts', return_value=['.codex-alt1', '.codex-alt2']):
                            await eng._run_observe(s1.session_gen, None, slot=s1, origin='main', mode='handin')
            self.assertEqual(reset_log, ['.codex-alt1'])
            self.assertIsNone(s2.route_tracks[('handin', 'Codex', 'codex-beta')].tid)
            self.assertNotIn('c-alt1', s2.consult_threads)
            self.assertEqual(s2.consult_threads.get('c-alt2'), 'c-keep-alt2')

            # AGY already_reset=True skips duplicate ch.reset() while still invalidating other slots on same AGY account
            agy_resets: list[str] = []
            s3 = companion.SessionSlot(session_id='r3', platform='AGY', title='R3')
            s3.route_tracks[('realtime', 'AGY', 'gemini-test')] = companion.ThreadTrack(provider='AGY', model='gemini-test', account_id='default', tid='dead-agy-tid')
            eng.slots['r3'] = s3
            # Trigger _invalidate_channel_threads path directly via _run_observe raising already_reset=True
            class _AlreadyResetAgy:
                async def open_thread(self, model, contract='', *, effort=None):
                    return 't-agy-1'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                    raise channels.AgyChannelError('AGY 上游报错：boom', channel_reset=True, already_reset=True)
                async def reset(self):
                    agy_resets.append('dup-reset')
            eng.agy_channels['default'] = _AlreadyResetAgy()
            with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                with mock.patch.object(eng, '_resolve_task_route', return_value=('AGY', 'gemini-test', 'high')):
                    await eng._run_observe(s1.session_gen, None, slot=s1, origin='main', mode='realtime')
            self.assertEqual(agy_resets, [])
            self.assertIsNone(s3.route_tracks[('realtime', 'AGY', 'gemini-test')].tid)

    def test_remote_mirror_snapshot_keeps_discussions_and_isolates_slots(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudges')
            ms_a = eng._mirror_slot('remote-a')
            ms_b = eng._mirror_slot('remote-b')
            self.assertIsNot(ms_a, ms_b)
            self.assertIsNot(ms_a, eng._default_slot)
            ms_a.active_ops = 1
            eng.discussions['remote-a'] = {'t1': [{'role': 'user', 'content': '远端问'}, {'role': 'assistant', 'content': '远端答'}]}
            eng._loaded_disc_cids.add('remote-a')
            eng.session = {'id': '', 'title': '远端甲', 'platform': 'AGY', 'bound': False}
            eng._mirror_view = {'state': 'matched', 'host': 'HOME', 'session': {'id': 'remote-a', 'title': '远端甲', 'platform': 'AGY', 'thinking': False, 'opinions': []}}
            snap = eng.snapshot_state()
            self.assertTrue(snap['status']['thinking'])
            self.assertEqual(len(snap['discussions']), 1)
            self.assertEqual(snap['discussions'][0]['messages'][1]['content'], '远端答')

    def test_unfixed_at_handin_matches_ref_id(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log_dir = td_p / 'logs'
            with mock.patch.dict(companion.os.environ, {'SECONDLOOK_LOG_DIR': str(log_dir)}):
                companion.trace_log.reset_cache() if hasattr(companion.trace_log, 'reset_cache') else None
                eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')
                slot = companion.SessionSlot(session_id='uf1', platform='AGY', title='UF', cwd=str(td_p))
                slot.tail.in_progress = False
                slot.sent_nudge_meta['orig-oid-a'] = {'received': True, 'source_track': 'realtime'}
                eng.slots['uf1'] = slot
                route = companion.ROUTE_TABLE['handin']
                track = companion.ThreadTrack(provider='Codex', model='codex-beta')
                parsed = companion.ParseResult('opinion', 'orig-oid-a', 'risk', '交卷仍未修', '详情', [], '')
                with mock.patch.object(companion.trace_log, 'log_event') as m_log:
                    eng._apply_observe_outcome(
                        s=slot, cid='uf1', turn_id='t1', trace_id='tr1', oid='new-oid-b',
                        stream_oid='new-oid-b', stream_meta={}, route=route, source_platform='AGY',
                        exec_provider='Codex', model='codex-beta', effort='high', eff_origin='main',
                        eff_audience='user', handin_forced=True, handin_sig=('t1', 0, -1),
                        track=track, is_draft=False, pkt='p', all_disc=[], new_images=[],
                        raw_chunks=[], tr={}, tail='', parsed=parsed, sent_bytes=1, extra_turns=0,
                        start_tool_count=0, obs_t0=0.0, stale_turn=False,
                    )
                self.assertNotIn('orig-oid-a', slot.sent_nudge_meta)
                self.assertTrue(any(
                    c.args[2] == 'nudge_outcome' and (c.kwargs.get('data') or {}).get('outcome') == 'unfixed_at_handin'
                    for c in m_log.call_args_list
                ))

    def test_shutdown_closes_all_agy_channels_and_custom_closing_tracked(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudges')
            a1, a2, c1 = object(), object(), object()
            eng.agy_channels['default'] = a1
            eng.agy_channels['alt'] = a2
            eng._closing_channels.append(c1)
            all_ch = eng._all_channels()
            self.assertIn(a1, all_ch)
            self.assertIn(a2, all_ch)
            self.assertIn(c1, all_ch)

    def test_retract_trailing_punctuation_and_empty_after_tools_event(self):
        for raw in ('RETRACT abc123 resolved.', 'RETRACT abc123, obsolete。', 'RETRACT abc123;'):
            p = companion.StreamParser()
            out = p.feed(raw)
            tail, res = p.finish()
            self.assertEqual(out + tail, '', raw)
            self.assertEqual(res.action, 'retract', raw)
            self.assertEqual(res.retract_ids, ['abc123'], raw)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')
            slot = companion.SessionSlot(session_id='ea1', platform='AGY', title='EA', cwd=str(td_p))
            eng.slots['ea1'] = slot
            route = companion.ROUTE_TABLE['realtime']
            track = companion.ThreadTrack(provider='AGY', model='gemini-test')
            parsed = companion.ParseResult('silent', None, 'normal', '', '', [], '')
            with mock.patch.object(companion.trace_log, 'log_event') as m_log:
                eng._apply_observe_outcome(
                    s=slot, cid='ea1', turn_id='t1', trace_id='tr1', oid='o1',
                    stream_oid='o1', stream_meta={}, route=route, source_platform='AGY',
                    exec_provider='AGY', model='gemini-test', effort='high', eff_origin='main',
                    eff_audience='ai', handin_forced=False, handin_sig=('t1', 0, -1),
                    track=track, is_draft=False, pkt='p', all_disc=[], new_images=[],
                    raw_chunks=[], tr={'tool_call_count': 5, 'usage': {'outputTokens': 12}},
                    tail='', parsed=parsed, sent_bytes=1, extra_turns=0,
                    start_tool_count=0, obs_t0=0.0, stale_turn=False,
                )
            empty_evs = [c for c in m_log.call_args_list if len(c.args) >= 3 and c.args[2] == 'observe_empty_after_tools']
            self.assertEqual(len(empty_evs), 1)
            done_ev = next(c for c in m_log.call_args_list if len(c.args) >= 3 and c.args[2] == 'observe_done')
            self.assertTrue((done_ev.kwargs.get('data') or {}).get('empty_after_tools'))

    def test_batch_2a_unspecified_retract_incremental_receipt_and_retire_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudges')

            # 1. Unspecified retract MUST NOT count as resolved_after_nudge
            slot = companion.SessionSlot(session_id='u2a', platform='AGY', title='U2A', cwd=str(td_p))
            eng.slots['u2a'] = slot
            eng.store.apply('u2a', 't1', 'observe', companion.ParseResult('opinion', None, 'normal', '原卡', '详'), oid='orig1', origin='main', audience='ai', source_track='realtime')
            slot.sent_nudge_meta['orig1'] = {'sent_at': 1.0, 'tool_count_at_sent': 0, 'level': 'soft', 'revision': 'r1', 'turn_id': 't1', 'source_track': 'realtime', 'received': True}
            parsed_ret = companion.ParseResult('retract', 'orig1', 'normal', '', '', [], '', retract_ids=['orig1'], retract_reasons={})
            with mock.patch.object(companion.trace_log, 'log_event') as m_log:
                eng._apply_observe_outcome(
                    s=slot, cid='u2a', turn_id='t1', trace_id='tr2a', oid='o2a',
                    stream_oid='o2a', stream_meta={}, route=companion.ROUTE_TABLE['realtime'], source_platform='AGY',
                    exec_provider='AGY', model='gemini-test', effort='high', eff_origin='main',
                    eff_audience='ai', handin_forced=False, handin_sig=('t1', 0, -1),
                    track=companion.ThreadTrack(provider='AGY', model='gemini-test'), is_draft=False, pkt='p',
                    all_disc=[], new_images=[], raw_chunks=[], tr={}, tail='', parsed=parsed_ret,
                    sent_bytes=1, extra_turns=0, start_tool_count=0, obs_t0=0.0, stale_turn=False,
                )
            out_ev = next(c for c in m_log.call_args_list if len(c.args) >= 3 and c.args[2] == 'nudge_outcome')
            self.assertEqual((out_ev.kwargs.get('data') or {}).get('outcome'), 'retracted_unspecified')

            # 2. Incremental _sync_nudge_progress scans transcript_full.jsonl without calling _load_native_snapshot
            full_log = td_p / 'transcript_full.jsonl'
            rec_log = td_p / 'transcript.jsonl'
            rec_log.write_text('', encoding='utf-8')
            full_log.write_text(json.dumps({
                'type': 'SYSTEM_MESSAGE',
                'content': '[SecondLook 轻拍肩提醒]\n[orig2 | 实时轨 | 轻提示]\n要点：测试增量回执',
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            slot2 = companion.SessionSlot(session_id='inc1', platform='AGY', title='INC', record_path=str(rec_log))
            eng.slots['inc1'] = slot2
            eng.store.apply('inc1', 't1', 'observe', companion.ParseResult('opinion', None, 'normal', '卡2', '详2'), oid='orig2', origin='main', audience='ai', source_track='realtime')
            rev2 = eng.store._items['inc1']['orig2']['revision']
            slot2.sent_nudge_meta['orig2'] = {'sent_at': 1.0, 'tool_count_at_sent': 0, 'level': 'soft', 'revision': rev2, 'turn_id': 't1', 'source_track': 'realtime', 'received': False}
            with mock.patch.object(eng, '_load_native_snapshot', side_effect=AssertionError('must not full-reload snapshot')):
                changed = eng._sync_nudge_progress(slot2)
            self.assertTrue(changed)
            self.assertTrue(slot2.sent_nudge_meta['orig2']['received'])

            # 3. retire_conversation reclaims done_keys and rejected; receipts bounded at 512
            eng.store.mark_done('ret1', 't1', 'pkt1')
            eng.store.rejected['ret1'] = ['bad']
            eng.store.retire_conversation('ret1')
            self.assertFalse(eng.store.has_done('ret1', 't1', 'pkt1'))
            self.assertIn('ret1', eng.store.rejected)

    async def test_agy_branch_rollback_same_turn_collision_purges_and_resets_tracks(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudges'
            log = td_p / 'transcript.jsonl'
            rows_v1 = [
                {'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:00:00Z', 'content': '<USER_REQUEST>第一轮保留</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': '2026-12-27T10:00:05Z', 'content': '好的'},
                {'step_index': 2, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:01:00Z', 'content': '<USER_REQUEST>旧第二轮</USER_REQUEST>'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': '2026-12-27T10:01:05Z', 'content': '旧答复'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_v1) + '\n', encoding='utf-8')

            closed_tids: list[str] = []
            inflight_started = asyncio.Event()
            inflight_release = asyncio.Event()
            seen_pkts: list[str] = []
            call_seq = [0]

            class _FakeRbAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return f'rb-tid-{len(seen_pkts) + 1}'

                async def close_thread(self, tid):
                    closed_tids.append(tid)

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    call_seq[0] += 1
                    my_call = call_seq[0]
                    seen_pkts.append(text)
                    if my_call == 1:
                        inflight_started.set()
                        await inflight_release.wait()
                        on_delta('FOCUS: 旧第二轮\nRISK: 旧分支幻觉\n\n来自已撤回分支')
                    else:
                        on_delta('FOCUS: 新分支\nSILENT')
                    return {'sid': tid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _e: None, nudge_dir=nudge_dir)
            fake = _FakeRbAgy()
            eng.agy = fake
            eng._ensure_agy = lambda: asyncio.sleep(0, result=fake)
            eng.agy_channels['default'] = fake
            fake._open_sessions = {'old-rt', 'old-ct'}

            cid = 'rb-agy-1'
            slot = companion.SessionSlot(session_id=cid, platform='AGY', title='RB', model='gemini-test', record_path=str(log))
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'AGY', 'bound': True, 'title': 'RB'}
            collector_mod = companion.collector
            collector_mod.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            snap_v1 = eng._load_native_snapshot(slot, cid, 'AGY')
            eng._sync_branch_state(slot, cid, 'AGY', snap_v1)

            # Seed turn-1 card (must survive) + turn-2 card/done_key/nudge (must be purged) + open tracks
            eng.store.apply(cid, 'agy-1', 'observe', companion.ParseResult('opinion', None, 'normal', '第一轮卡', '保留'), oid='keep-t1', origin='main', audience='ai', source_track='realtime')
            eng.store.apply(cid, 'agy-2', 'observe', companion.ParseResult('opinion', None, 'risk', '旧第二轮卡', '作废'), oid='drop-t2', origin='main', audience='ai', source_track='handin')
            eng.store.mark_done(cid, 'agy-1', 'pkt-1')
            eng.store.mark_done(cid, 'agy-2', 'pkt-2')
            nudge_hook.write_nudge(cid, 'agy-2', 'drop-t2', '旧第二轮卡', '作废', nudge_dir=nudge_dir, level='hard', platform='AGY', carry_over=True)
            slot.route_tracks[('realtime', 'AGY', 'gemini-test')] = companion.ThreadTrack(provider='AGY', model='gemini-test', tid='old-rt', turn_id='agy-2')
            slot.consult_threads['ui-1'] = 'old-ct'
            slot.consult_meta['ui-1'] = ('AGY', 'gemini-test', 'default')

            # Start an in-flight observe on old agy-2, then roll back step 2 -> new agy-2 (SAME turn_id & user_messages len!)
            obs_task = asyncio.create_task(eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin'))
            await inflight_started.wait()
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'step_index': 2, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:02:00Z', 'content': '<USER_REQUEST>新第二轮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'step_index': 3, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': '2026-12-27T10:02:05Z', 'content': '新答复'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            inflight_release.set()
            await asyncio.sleep(0.05)
            # obs_task was canceled or its result discarded via branch_epoch
            if not obs_task.done():
                await obs_task

            self.assertEqual(slot.branch_epoch, 1)
            self.assertEqual(slot.tail.turn_id, 'agy-2')
            self.assertEqual(slot.tail.user_messages, ['第一轮保留', '新第二轮'])
            remaining_ids = {o['opinion_id'] for o in eng.store.list_sorted(cid)}
            self.assertIn('keep-t1', remaining_ids)
            self.assertNotIn('drop-t2', remaining_ids)
            self.assertFalse(any('旧分支幻觉' in o.get('summary', '') for o in eng.store.list_sorted(cid)))
            self.assertTrue(eng.store.has_done(cid, 'agy-1', 'pkt-1'))
            self.assertFalse(eng.store.has_done(cid, 'agy-2', 'pkt-2'))
            self.assertFalse((nudge_dir / f'agy.{cid}.json').exists())
            self.assertIn('old-rt', closed_tids)
            self.assertIn('old-ct', closed_tids)
            self.assertEqual(slot.consult_threads, {})
            self.assertNotEqual(slot.route_tracks[('realtime', 'AGY', 'gemini-test')].tid, 'old-rt')

            # Next observe sees ONLY pruned new branch (never '旧第二轮'); poll_tick may already have fired the rotated new-branch beat
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main', mode='handin')
            post_rb_pkts = seen_pkts[1:]
            self.assertTrue(any('新第二轮' in p for p in post_rb_pkts))
            self.assertFalse(any('旧第二轮' in p for p in post_rb_pkts))

    async def test_codex_branch_rollback_via_sqlite_turn_anchors(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            nudge_dir = td_p / 'nudges'
            fake_home = td_p / 'home'
            cdx_dir = fake_home / '.codex'
            cdx_dir.mkdir(parents=True, exist_ok=True)
            db_p = cdx_dir / 'thread_history_1.sqlite'
            from contextlib import closing
            import sqlite3
            with closing(sqlite3.connect(db_p)) as con:
                con.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, error_json TEXT, started_at INT, completed_at INT, duration_ms INT, rollout_ordinal INT)')
                con.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INT, created_at_ms INT, item_type TEXT, item_json TEXT, started_at_ms INT, completed_at_ms INT)')
                con.execute("INSERT INTO thread_turns VALUES ('cx-rb', 't1', 'completed', '', 1, 2, 1000, 1)")
                con.execute("INSERT INTO thread_turns VALUES ('cx-rb', 't2', 'completed', '', 3, 4, 1000, 2)")
                con.execute("INSERT INTO thread_items VALUES ('cx-rb', 't1', 'i1', 1, 1000, 'userMessage', ?, 1000, 1000)", (json.dumps({'content': [{'type': 'text', 'text': 'C1保留'}]}),))
                con.execute("INSERT INTO thread_items VALUES ('cx-rb', 't2', 'i2', 2, 3000, 'userMessage', ?, 3000, 3000)", (json.dumps({'content': [{'type': 'text', 'text': 'C2旧'}]}),))
                con.commit()

            eng = companion.CompanionEngine(lambda _e: None, nudge_dir=nudge_dir)
            closed_tids: list[str] = []

            class _FakeRbCodex:
                _open_threads = {'cdx-old-rt'}
                async def close_thread(self, tid):
                    closed_tids.append(tid)

            eng.codex_channels['.codex'] = _FakeRbCodex()
            slot = companion.SessionSlot(session_id='cx-rb', platform='Codex', title='CXRB', model='codex-beta', profile='.codex', record_path=str(td_p / 'rollout.jsonl'))
            eng.slots['cx-rb'] = slot
            eng.session = {'id': 'cx-rb', 'platform': 'Codex', 'bound': True, 'title': 'CXRB'}
            slot.route_tracks[('realtime', 'Codex', 'codex-beta')] = companion.ThreadTrack(provider='Codex', model='codex-beta', tid='cdx-old-rt', turn_id='t2')
            eng.store.apply('cx-rb', 't1', 'observe', companion.ParseResult('opinion', None, 'normal', 'C1卡', 'keep'), oid='c-keep', origin='main', audience='ai', source_track='realtime')
            eng.store.apply('cx-rb', 't2', 'observe', companion.ParseResult('opinion', None, 'risk', 'C2旧卡', 'drop'), oid='c-drop', origin='main', audience='ai', source_track='handin')
            nudge_hook.write_nudge('cx-rb', 't2', 'c-drop', 'C2旧卡', 'drop', nudge_dir=nudge_dir, level='hard', platform='Codex', carry_over=True)

            with mock.patch.object(companion.Path, 'home', return_value=fake_home):
                self.assertFalse(eng._check_codex_db_stat(slot))
                snap1 = eng._load_native_snapshot(slot, 'cx-rb', 'Codex')
                eng._sync_branch_state(slot, 'cx-rb', 'Codex', snap1)
                self.assertEqual(len(slot.branch_anchors), 2)

                # Transient snapshot read failure (None) must NOT trigger a false-positive rollback wipe
                self.assertFalse(eng._sync_branch_state(slot, 'cx-rb', 'Codex', None))
                self.assertEqual(slot.branch_epoch, 0)
                self.assertEqual(len(slot.branch_anchors), 2)
                self.assertIn('c-drop', {o['opinion_id'] for o in eng.store.list_sorted('cx-rb')})

                # Roll back t2 in SQLite and rewrite with new content under SAME turn_id 't2'
                with closing(sqlite3.connect(db_p)) as con:
                    con.execute("UPDATE thread_items SET item_json=?, created_at_ms=5000 WHERE item_id='i2'", (json.dumps({'content': [{'type': 'text', 'text': 'C2新'}]}),))
                    con.commit()
                await eng.poll_tick()
                await asyncio.sleep(0.05)

            self.assertEqual(slot.branch_epoch, 1)
            ids = {o['opinion_id'] for o in eng.store.list_sorted('cx-rb')}
            self.assertIn('c-keep', ids)
            self.assertNotIn('c-drop', ids)
            self.assertFalse((nudge_dir / 'codex.cx-rb.json').exists())
            self.assertIn('cdx-old-rt', closed_tids)
            self.assertIsNone(slot.route_tracks[('realtime', 'Codex', 'codex-beta')].tid)

    async def test_draft_independent_concurrent_trigger_and_no_double_fire(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'dr_indep.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>开始思考</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(session_id='dr-c1', platform='AGY', title='DR', model='gemini-test', record_path=str(log))
            eng.slots['dr-c1'] = slot
            eng.session = {'id': 'dr-c1', 'platform': 'AGY', 'bound': True, 'title': 'DR'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.active_turn_id = slot.tail.turn_id
            slot.tail.in_progress = True
            slot.route_tracks[('realtime', 'AGY', 'gemini-test')] = companion.ThreadTrack(provider='AGY', model='gemini-test', tid='rt-1', turn_id=slot.tail.turn_id)
            slot.last_realtime_done_at = time.monotonic()

            spawned: list[tuple[str | None, tuple[str, ...] | None]] = []
            eng._spawn_observe = lambda ed, slot=None, origin=None, *, modes=None, **_kw: spawned.append((origin, modes))

            # 1. Pure tool step must NOT set draft_mid_dirty (and must NOT raise UnboundLocalError on stopped_now!)
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'a.py'}}]}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertFalse(slot.draft_mid_dirty)
            self.assertEqual(spawned, [])

            # 2. New thinking/reply sets draft_mid_dirty and fires independently even while realtime is busy & inside 12s cooldown
            slot.obs_tasks['realtime'] = _BusyTask()
            slot.last_realtime_done_at = time.monotonic()
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'thinking': '我在思考方案'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertEqual(spawned, [('draft', ('draft',))])
            self.assertFalse(slot.draft_mid_dirty)

            # 3. When mention_active=True, draft_mid_dirty stays deferred instead of firing
            spawned.clear()
            slot.mention_active = True
            slot.draft_mid_dirty = True
            await eng.poll_tick()
            self.assertEqual(spawned, [])
            self.assertTrue(slot.draft_mid_dirty)

            # 4. _spawn_observe(origin='main') NEVER also launches 'draft' (eliminates double-fire on stop)
            slot.mention_active = False
            slot.obs_tasks.clear()
            real_spawn = companion.CompanionEngine._spawn_observe.__get__(eng, companion.CompanionEngine)
            created: list[str] = []

            async def _noop_obs(*a, mode=None, **kw):
                created.append(str(mode))

            eng._run_observe = _noop_obs
            slot.tail.in_progress = False
            real_spawn(None, slot=slot, origin='main')
            await asyncio.sleep(0.01)
            self.assertEqual(created, ['handin'])

    def test_ui_and_mirror_strict_isolation_blocks_legacy_handin_cards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mirror_dir = Path(td) / 'mirror'
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge', mirror_data_dir=mirror_dir)
            sa = companion.SessionSlot(session_id='iso-a', platform='AGY', title='ISO-A')
            sb = companion.SessionSlot(session_id='iso-b', platform='AGY', title='ISO-B')
            eng.slots['iso-a'] = sa
            eng.slots['iso-b'] = sb
            eng.session = {'id': 'iso-b', 'platform': 'AGY', 'bound': True, 'title': 'ISO-B'}

            # Legacy pre-refactor handin/realtime cards with audience='user' MUST be blocked everywhere
            eng.store.apply('iso-a', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '旧交卷高危', '旧'), oid='leg-hi', origin='main', audience='user', source_track='handin')
            eng.store.apply('iso-a', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '旧实时高危', '旧'), oid='leg-rt', origin='main', audience='user', source_track='realtime')
            # Draft idea card MUST remain visible
            eng.store.apply('iso-a', 't1', 'observe', companion.ParseResult('opinion', None, 'risk', '新思路风险', '新'), oid='ok-dr', origin='draft', audience='user', source_track='draft')

            st_b = eng.snapshot_state()
            self.assertEqual([r['opinion_id'] for r in st_b['status']['background_risks']], ['ok-dr'])
            fleet_a = next(w for w in st_b['status']['window_fleet'] if w['session_id'] == 'iso-a')
            self.assertEqual(fleet_a['risk_count'], 1)

            eng.session = {'id': 'iso-a', 'platform': 'AGY', 'bound': True, 'title': 'ISO-A'}
            st_a = eng.snapshot_state()
            self.assertEqual([o['opinion_id'] for o in st_a['opinions']], ['ok-dr'])
            self.assertEqual([o['opinion_id'] for o in st_a['opinion_ledger']], ['ok-dr'])

            eng._export_mirror_live()
            live = json.loads((mirror_dir / 'mirror-live.json').read_text(encoding='utf-8'))
            self.assertEqual([o['opinion_id'] for o in live['sessions']['iso-a']['opinions']], ['ok-dr'])
            self.assertEqual([o['opinion_id'] for o in live['sessions']['iso-a']['opinion_ledger']], ['ok-dr'])


class PolishTrackTests(unittest.IsolatedAsyncioTestCase):
    def test_polish_route_and_strict_parser(self) -> None:
        self.assertIn('polish', companion.TASK_ROUTE_MODES)
        self.assertEqual(companion.ROUTE_TABLE['polish'].audience, 'user')
        parse = companion.CompanionEngine._parse_polish_output
        # Manual polish never skips: bare CLEAR/SILENT are rejected as invalid
        self.assertEqual(parse('CLEAR')[0], 'invalid')
        self.assertEqual(parse('SILENT.')[0], 'invalid')
        self.assertEqual(parse('   '), ('empty', '', ''))
        # Malformed outputs MUST return invalid instead of pasting analysis text
        self.assertEqual(parse('主 AI 可能误解为直接部署，建议说明清楚。')[0], 'invalid')
        self.assertEqual(parse('主 AI 可能误解为直接部署\n---PHRASING---\n   ')[0], 'invalid')
        # Omitted misread line is valid when ---PHRASING--- has a complete rewrite
        self.assertEqual(parse('---PHRASING---\n选择方案 B，从主号回查。'), ('rewrite', '', '选择方案 B，从主号回查。'))
        st, misread, rewritten = parse('主 AI 可能误解为：直接改核心并发布。\n---PHRASING---\n请只修当前缺陷，不要改动正式环境。')
        self.assertEqual(st, 'rewrite')
        self.assertIn('直接改核心并发布', misread)
        self.assertEqual(rewritten, '请只修当前缺陷，不要改动正式环境。')

        eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        agy_slot = companion.SessionSlot(session_id='pr-a', platform='AGY', model='model-beta-high')
        cdx_slot = companion.SessionSlot(session_id='pr-c', platform='Codex', model='codex-alpha')
        with mock.patch.object(eng, '_agy_catalog', return_value=[
            {'id': 'model-delta', 'name': 'Model Delta', 'efforts': ['low', 'high']},
            {'id': 'model-beta', 'name': 'Model Beta', 'efforts': ['low', 'high']},
        ]), mock.patch.object(eng, '_codex_catalog', return_value=[
            {'id': 'codex-beta', 'name': 'Codex Beta', 'efforts': ['low', 'medium', 'high']},
            {'id': 'codex-alpha', 'name': 'Codex Alpha', 'efforts': ['low', 'medium', 'high']},
        ]):
            p, m, e = eng._resolve_task_route('polish', agy_slot)
            self.assertEqual(p, 'AGY')
            self.assertEqual(m, 'model-beta-low')
            self.assertEqual(e, 'low')
            p2, m2, e2 = eng._resolve_task_route('polish', cdx_slot)
            self.assertEqual((p2, m2, e2), ('Codex', 'codex-alpha', 'low'))
            eng.handle_control({'task_routes': {'AGY': {'polish': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'medium'}}}})
            self.assertEqual(eng._resolve_task_route('polish', agy_slot), ('Codex', 'codex-alpha', 'medium'))

    async def test_polish_guards_outcomes_and_cancel_supersede(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'pol.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>看看怎么收口</USER_REQUEST>'}, ensure_ascii=False) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '有两个选项等你拍板。'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(
                session_id='pol-1', platform='AGY', title='POL', model='model-delta-low', record_path=str(log), cwd=td,
            )
            eng.slots['pol-1'] = slot
            eng.session = {'id': 'pol-1', 'platform': 'AGY', 'title': 'POL', 'bound': False}
            companion.collector.tail_session('AGY', log, slot.tail)

            # 1. Guards
            eng.handle_polish_draft({'request_id': 'g-unbound'})
            self.assertEqual(emitted[-1]['reason'], 'unbound')
            eng.session['bound'] = True
            eng.paused = True
            eng.handle_polish_draft({'request_id': 'g-paused'})
            self.assertEqual(emitted[-1]['reason'], 'paused')
            eng.paused = False
            slot.mention_active = True
            eng.handle_polish_draft({'request_id': 'g-mention'})
            self.assertEqual(emitted[-1]['reason'], 'mention_active')
            slot.mention_active = False
            slot.last_editor_text = '   '
            eng.handle_polish_draft({'request_id': 'g-empty'})
            self.assertEqual(emitted[-1]['reason'], 'empty_draft')
            eng.session['bound'] = False
            eng._mirror_view = {'state': 'matched', 'session': {'id': 'rem-1'}}
            slot.last_editor_text = '你现在就收口吧'
            eng.handle_polish_draft({'request_id': 'g-mirror'})
            self.assertEqual(emitted[-1]['reason'], 'remote_mirror')
            eng._mirror_view = None
            eng.session['bound'] = True

            # 2. Fake channel driving CLEAR, invalid, rewrite, draft_changed, and supersede cancel
            responses: list[str] = []
            gate = asyncio.Event()
            release = asyncio.Event()
            slow_first = False

            class _FakePolAgy:
                def __init__(self):
                    self.contracts: list[str] = []

                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    self.contracts.append(contract)
                    return 'pol-tid-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    nonlocal slow_first
                    if slow_first:
                        slow_first = False
                        gate.set()
                        await release.wait()
                    out = responses.pop(0)
                    on_delta(out)
                    return {'sid': tid, 'text': out, 'tool_call_count': 0, 'usage': {}}

            fake = _FakePolAgy()
            eng.agy = fake
            eng._ensure_agy = lambda profile='default': asyncio.sleep(0, result=fake)
            eng._is_fg = lambda cid: cid == 'pol-1'

            with mock.patch.object(eng, '_agy_catalog', return_value=[
                {'id': 'model-delta', 'name': 'Model Delta', 'efforts': ['low', 'high']},
            ]):
                # 2a. Bare CLEAR is rejected as invalid_format and emits NO exec_adopt
                emitted.clear()
                responses.append('CLEAR')
                eng.handle_polish_draft({'request_id': 'r-clear'})
                await slot.polish_task
                self.assertFalse(emitted[-1]['ok'])
                self.assertEqual(emitted[-1]['reason'], 'invalid_format')
                self.assertFalse(any(e.get('type') == 'exec_adopt' for e in emitted))
                self.assertEqual(fake.contracts[0], companion.POLISH_CONTRACT)

                # 2a2. Valid ---PHRASING--- without misread line still emits appending + exec_adopt
                emitted.clear()
                responses.append('---PHRASING---\n选择方案 B，保留现有规则。')
                eng.handle_polish_draft({'request_id': 'r-no-misread'})
                await slot.polish_task
                app_rcpt = next(e for e in emitted if e.get('action') == 'polish_draft' and e.get('reason') == 'appending')
                self.assertEqual(app_rcpt['message'], '已生成完整改写，正在追加')
                adopts_nm = [e for e in emitted if e.get('type') == 'exec_adopt']
                self.assertEqual(len(adopts_nm), 1)
                self.assertEqual(adopts_nm[0]['text'], '选择方案 B，保留现有规则。')

                # 2b. Invalid format emits invalid_format and NO exec_adopt
                emitted.clear()
                responses.append('没有分隔符的分析废话')
                eng.handle_polish_draft({'request_id': 'r-bad'})
                await slot.polish_task
                self.assertEqual(emitted[-1]['reason'], 'invalid_format')
                self.assertFalse(any(e.get('type') == 'exec_adopt' for e in emitted))

                # 2b2. Empty response emits empty_response (never false-success clear)
                emitted.clear()
                responses.append('   ')
                eng.handle_polish_draft({'request_id': 'r-empty'})
                await slot.polish_task
                self.assertFalse(emitted[-1]['ok'])
                self.assertEqual(emitted[-1]['reason'], 'empty_response')
                self.assertFalse(any(e.get('type') == 'exec_adopt' for e in emitted))

                # 2b3. Prefer channel final `text` over stale streamed chunks after retry
                emitted.clear()
                orig_run = fake.run_turn

                async def _retry_run(tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    on_delta('错误半稿\n---PHRASING---\n残片')
                    on_delta('主 AI 可能误解\n---PHRASING---\n最终完整稿。')
                    return {'sid': tid, 'text': '主 AI 可能误解\n---PHRASING---\n最终完整稿。', 'tool_call_count': 0, 'usage': {}}

                fake.run_turn = _retry_run
                eng.handle_polish_draft({'request_id': 'r-retry'})
                await slot.polish_task
                fake.run_turn = orig_run
                retry_adopts = [e for e in emitted if e.get('type') == 'exec_adopt']
                self.assertEqual(len(retry_adopts), 1)
                self.assertEqual(retry_adopts[0]['text'], '最终完整稿。')

                # 2c. Valid rewrite emits exec_adopt(mode='append', source='polish', expected_draft_text=...)
                emitted.clear()
                responses.append('主 AI 可能误解为直接部署。\n---PHRASING---\n只收口代码，不要部署正式版。')
                eng.handle_polish_draft({'request_id': 'r-ok'})
                await slot.polish_task
                adopts = [e for e in emitted if e.get('type') == 'exec_adopt']
                self.assertEqual(len(adopts), 1)
                self.assertEqual(adopts[0]['mode'], 'append')
                self.assertEqual(adopts[0]['source'], 'polish')
                self.assertEqual(adopts[0]['expected_draft_text'], '你现在就收口吧')
                self.assertEqual(adopts[0]['text'], '只收口代码，不要部署正式版。')
                self.assertEqual(adopts[0]['client_req_id'], 'r-ok')

                # 2d. Changed draft during flight blocks auto-append
                emitted.clear()
                slow_first = True
                responses.append('主 AI 可能误解\n---PHRASING---\n旧改写')
                eng.handle_polish_draft({'request_id': 'r-stale'})
                await gate.wait()
                slot.last_editor_text = '你现在就收口吧，先别发布'
                release.set()
                await slot.polish_task
                self.assertEqual(emitted[-1]['reason'], 'draft_changed')
                self.assertFalse(any(e.get('type') == 'exec_adopt' for e in emitted))

                # 2e. Newer click cancels prior in-flight task cleanly
                emitted.clear()
                gate.clear()
                release.clear()
                slow_first = True
                responses.append('---PHRASING---\n确认继续当前步骤。')
                eng.handle_polish_draft({'request_id': 'r-old'})
                old_task = slot.polish_task
                await gate.wait()
                eng.handle_polish_draft({'request_id': 'r-new'})
                new_task = slot.polish_task
                release.set()
                await asyncio.gather(old_task, new_task, return_exceptions=True)
                self.assertTrue(old_task.done())
                self.assertEqual(slot.polish_req_id, 'r-new')
                self.assertTrue(any(e.get('request_id') == 'r-new' and e.get('reason') == 'appending' for e in emitted))
                self.assertTrue(any(e.get('client_req_id') == 'r-new' and e.get('type') == 'exec_adopt' for e in emitted))
                self.assertFalse(any(e.get('request_id') == 'r-old' and e.get('reason') == 'appending' for e in emitted))

    def test_polish_excludes_project_memory_while_other_tracks_keep_it(self) -> None:
        sm = companion.surge_models
        eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(_TEST_NUDGE_DIR.name))
        slot = companion.SessionSlot(session_id='pm-1', platform='AGY', model='model-beta-low', cwd='')
        facts = {
            'north_star': '项目短目标',
            'project_memory': '[硬约束(CONTRACT.md)]\n长契约正文_CONTRACT_SENTINEL',
        }
        snap = sm.NativeSnapshot(
            platform='AGY',
            sig=('pm', 1),
            env=sm.EnvContext(cwd='', model='model-beta-low'),
            events=[
                sm.SurgeEvent(
                    seq=1, ts='10:00:00', kind='交卷', handle='step#1',
                    turn_id='t1', u_num='U001', title='上一轮回复内容',
                ),
            ],
            user_msgs=[sm.UserMessage.from_text('U001', '上一轮提问')],
            turn_id='t1',
            u_num='U001',
            default_u_num='U001',
        )
        pkt_polish, _, _ = eng._build_observe_packet(
            s=slot, cid='pm-1', snap=snap, mode='polish', rotate=True,
            turn_id='t1', facts=facts, active_ops=[], all_disc=[], new_disc=[],
            editor_text='当前短草稿', runtime_tail='', force_delta=True,
            subagent_summary='', track_surge_cursor=sm.TrackCursor(),
        )
        self.assertIn('项目短目标', pkt_polish)
        self.assertNotIn('CONTRACT_SENTINEL', pkt_polish)
        self.assertNotIn('CONTRACT.md', pkt_polish)
        for keep_mode in ('realtime', 'handin'):
            pkt_other, _, _ = eng._build_observe_packet(
                s=slot, cid='pm-1', snap=snap, mode=keep_mode, rotate=True,
                turn_id='t1', facts=facts, active_ops=[], all_disc=[], new_disc=[],
                editor_text=None, runtime_tail='', force_delta=True,
                subagent_summary='', track_surge_cursor=sm.TrackCursor(),
            )
            self.assertIn('项目短目标', pkt_other)
            self.assertIn('CONTRACT_SENTINEL', pkt_other)

    def test_observe_track_account_key_normalized_across_platforms(self) -> None:
        eng = companion.CompanionEngine(lambda _m: None)
        s_agy = companion.SessionSlot(session_id='k-agy', platform='AGY', title='A', profile=None)
        s_cdx_none = companion.SessionSlot(session_id='k-cdx-0', platform='Codex', title='C0', profile=None)
        s_cdx_def = companion.SessionSlot(session_id='k-cdx-d', platform='Codex', title='CD', profile='.codex')
        s_cdx_alt = companion.SessionSlot(session_id='k-cdx-a', platform='Codex', title='CA', profile='.codex-alt')
        # Default Codex account maps to bare model key regardless of source_platform or slot.profile
        t1, _, _ = eng._resolve_observe_track(s_agy, mode='realtime', exec_provider='Codex', model='codex-beta', source_platform='AGY', codex_profile='.codex')
        t2, _, _ = eng._resolve_observe_track(s_cdx_none, mode='realtime', exec_provider='Codex', model='codex-beta', source_platform='Codex', codex_profile=None)
        t3, _, _ = eng._resolve_observe_track(s_cdx_def, mode='realtime', exec_provider='Codex', model='codex-beta', source_platform='Codex', codex_profile='.codex')
        self.assertEqual(t1.model, 'codex-beta')
        self.assertEqual(t2.model, 'codex-beta')
        self.assertEqual(t3.model, 'codex-beta')
        self.assertEqual((t1.account_id, t2.account_id, t3.account_id), ('.codex', '.codex', '.codex'))
        # Non-default Codex account keeps @account suffix identically across AGY/Codex slots and rotates when changed
        t4, _, _ = eng._resolve_observe_track(s_agy, mode='realtime', exec_provider='Codex', model='codex-beta', source_platform='AGY', codex_profile='.codex-alt')
        t5, _, _ = eng._resolve_observe_track(s_cdx_alt, mode='realtime', exec_provider='Codex', model='codex-beta', source_platform='Codex', codex_profile='.codex-alt')
        self.assertEqual(t4.model, 'codex-beta@.codex-alt')
        self.assertEqual(t5.model, 'codex-beta@.codex-alt')
        self.assertIsNot(t3, t4)
        self.assertEqual(t5.account_id, '.codex-alt')

    async def test_consult_meta_key_normalized_without_redundant_at_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _m: None, nudge_dir=Path(td) / 'nudge')

            class _FakeCdx:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return f'ct-{model}'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    on_delta('ok')
                    return {'ttft': 0.01, 'total': 0.02, 'usage': {}}

            async def _fake_ensure(profile=None, *, ctx_key=''):
                return _FakeCdx()

            eng._ensure_codex = _fake_ensure
            s_cdx = companion.SessionSlot(session_id='cm-1', platform='Codex', title='C', profile='.codex')
            eng.slots['cm-1'] = s_cdx
            eng.session = {'id': 'cm-1', 'platform': 'Codex', 'title': 'C', 'bound': True}
            with (
                mock.patch.object(eng, '_codex_catalog', return_value=[{'id': 'codex-beta', 'name': 'Codex Beta', 'efforts': ['low']}]),
                mock.patch.object(eng, '_resolve_account', return_value='.codex-alt'),
            ):
                eng.handle_control({'task_routes': {'Codex': {'consult': {'provider': 'Codex', 'model': 'codex-beta', 'effort': 'low'}}}})
                await eng.handle_ask({'prompt': '查一下', 'angle': 'free', 'thread_id': 'c-norm'})
            self.assertEqual(s_cdx.consult_meta['c-norm'], ('Codex', 'codex-beta', '.codex-alt'))
            # Switching source_platform/profile without changing execution account keeps same consult_meta
            s_cdx.platform = 'AGY'
            s_cdx.profile = None
            with (
                mock.patch.object(eng, '_codex_catalog', return_value=[{'id': 'codex-beta', 'name': 'Codex Beta', 'efforts': ['low']}]),
                mock.patch.object(eng, '_resolve_account', return_value='.codex-alt'),
            ):
                await eng.handle_ask({'prompt': '再查一下', 'angle': 'free', 'thread_id': 'c-norm'})
            self.assertEqual(s_cdx.consult_meta['c-norm'], ('Codex', 'codex-beta', '.codex-alt'))


if __name__ == '__main__':
    unittest.main()
