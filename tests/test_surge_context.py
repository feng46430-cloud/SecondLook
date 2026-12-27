"""Production unit and CompanionEngine integration tests for Native Surge Context + C1 cadence."""
from __future__ import annotations

import asyncio
import atexit
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_TEST_LOG_DIR = tempfile.TemporaryDirectory(prefix='slv2-surge-log-')
_TEST_SPILL_DIR = tempfile.TemporaryDirectory(prefix='slv2-surge-spill-')
_ORIG_LOG_ENV = os.environ.get('SECONDLOOK_LOG_DIR')
_ORIG_SPILL_ENV = os.environ.get('SECONDLOOK_SPILL_DIR')
os.environ['SECONDLOOK_LOG_DIR'] = _TEST_LOG_DIR.name
os.environ['SECONDLOOK_SPILL_DIR'] = _TEST_SPILL_DIR.name


def _cleanup_test_log_dir() -> None:
    if _ORIG_LOG_ENV is None:
        os.environ.pop('SECONDLOOK_LOG_DIR', None)
    else:
        os.environ['SECONDLOOK_LOG_DIR'] = _ORIG_LOG_ENV
    if _ORIG_SPILL_ENV is None:
        os.environ.pop('SECONDLOOK_SPILL_DIR', None)
    else:
        os.environ['SECONDLOOK_SPILL_DIR'] = _ORIG_SPILL_ENV
    _TEST_LOG_DIR.cleanup()
    _TEST_SPILL_DIR.cleanup()


atexit.register(_cleanup_test_log_dir)

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_DIR = REPO_ROOT / 'core'
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import agy_native  # noqa: E402
from agy_native import AgyNativeSource, _discover_north_star, _extract_edit_summary, _parse_iso_ms, parse_user_input_text  # noqa: E402
from codex_native import CodexNativeSource, _open_ro  # noqa: E402
import companion  # noqa: E402
import surge_compiler  # noqa: E402
import surge_models  # noqa: E402
from surge_compiler import build_full_tail_anchor, compile_beat, get_contract  # noqa: E402
from surge_models import (  # noqa: E402
    EnvContext,
    NativeSnapshot,
    SurgeEvent,
    TrackCursor,
    UserMessage,
    classify_command,
    compact_long_user_paste,
    extract_code_anchors,
    extract_file_range_and_anchor,
    extract_thinking_signal,
    fold_readonly_events,
    relpath_clean,
    strip_win_extended_prefix,
)
import surge_prompts  # noqa: E402


class TestSurgeModulesProd(unittest.TestCase):
    def test_prompts_no_conflict_and_all_five_scenarios(self) -> None:
        rt_pull = get_contract('realtime')
        hi_pull = get_contract('handin')
        self.assertNotIn('NEED_READ', rt_pull)
        self.assertNotIn('NEED_READ', hi_pull)
        self.assertIn('serena', rt_pull)
        self.assertIn('serena', hi_pull)
        self.assertNotIn('仅当你在本轮用户本人原话', rt_pull)
        self.assertNotIn('仅当你在本轮用户本人原话', hi_pull)
        for prompt_text in (rt_pull, hi_pull, companion.DRAFT_OBSERVE_CONTRACT):
            self.assertIn('`FOCUS: <一句话>`', prompt_text)
            self.assertNotIn('不要输出 `FOCUS:`', prompt_text)
        self.assertIn('独立第三者', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('不做工程纠错', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('不做文字秘书', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('---PHRASING---', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('独立专业判断的搭档身份', companion.CONSULT_CONTRACT)
        self.assertIn('---PHRASING---', companion.CONSULT_CONTRACT)
        self.assertIn('你仍然对最终交付承担完整责任', surge_prompts.MAIN_AI_NUDGE_GUIDE)
        self.assertIn('Nano Coding — 实时工程质检员', rt_pull)
        self.assertIn('破局搭档', hi_pull)
        self.assertIn('权重永久高于你与主 AI 之间的任何模型判断或协作关系', rt_pull)
        self.assertIn('严禁用来拦截或否决用户已明确拍板的原话指令', rt_pull)
        self.assertIn('权重永久高于另想的任何提醒以及主 AI 与另想之间的模型协作关系', surge_prompts.MAIN_AI_NUDGE_GUIDE)

        from surge_compiler import compile_beat, get_secondlook_north_star
        from surge_models import EnvContext, TrackCursor
        self.assertEqual(get_secondlook_north_star('realtime'), surge_prompts.REALTIME_NORTH_STAR)
        self.assertEqual(get_secondlook_north_star('handin'), surge_prompts.SECONDLOOK_NORTH_STAR)
        pkt_rt, _ = compile_beat(
            'realtime', [], EnvContext(platform='agy', session_id='s1'),
            [UserMessage.from_text('U001', '检查改动')], 'proj-ns', TrackCursor(), True, 't1', 'U001',
        )
        pkt_hi, _ = compile_beat(
            'handin', [], EnvContext(platform='agy', session_id='s1'),
            [UserMessage.from_text('U001', '检查改动')], 'proj-ns', TrackCursor(), True, 't1', 'U001',
        )
        self.assertIn(surge_prompts.REALTIME_NORTH_STAR, pkt_rt.text)
        self.assertIn(surge_prompts.SECONDLOOK_NORTH_STAR, pkt_hi.text)

        # Verify agy_native._parse_system_message still parses the updated nudge_hook wrapper cleanly
        import nudge_hook
        from agy_native import _parse_system_message
        wrapped = nudge_hook.format_nudge_context([
            {'opinion_id': '124b47aeb1', 'level': 'hard', 'summary': '风险提示', 'evidence': 'x.py:1'},
        ])
        ev_n, _ = _parse_system_message(
            {'source': 'SYSTEM_SDK', 'content': wrapped},
            'step#301', '19:26:00', 2000.0, 't1', 'U010', 301,
        )
        self.assertIsNotNone(ev_n)
        self.assertEqual(ev_n.kind, '回执')
        self.assertEqual(ev_n.detail, '')
        self.assertEqual(ev_n.receipt_ids, ('124b47aeb1',))
        self.assertIn('卡 124b47aeb1', ev_n.title)

    def test_models_classifiers_anchors_and_folding(self) -> None:
        self.assertEqual(strip_win_extended_prefix(r'\\?\C:\demo\project'), r'C:\demo\project')
        self.assertEqual(relpath_clean(r'C:\demo\foo\..\repo\sync\file_sync.py', (r'C:\demo\repo',)), 'sync/file_sync.py')

        self.assertFalse(classify_command('Get-Content a.txt > b.txt')[0])
        self.assertFalse(classify_command('ls > ./out.txt')[0])
        ro_py, hr_py, _ = classify_command("@'\nimport json, pathlib\nprint(pathlib.Path('a.json').read_text())\n'@ | ai-python -")
        self.assertTrue(ro_py and not hr_py)
        ro_rep, hr_rep, tags_rep = classify_command("@'\nprint('abc'.replace('a', 'b'))\n'@ | ai-python -")
        self.assertTrue(ro_rep and not hr_rep and not tags_rep)
        ro_chain, _hr_c, _ = classify_command("@'\nprint('ok')\n'@ | ai-python -; Set-Content important.json '{}'")
        self.assertFalse(ro_chain)
        ro_w, hr_w, tags_w = classify_command('ai-python -I -B -X utf8 -c "import pathlib; pathlib.Path(\'x\').write_text(\'boom\')"')
        self.assertFalse(ro_w)
        self.assertTrue(hr_w and any('Python写/删' in t for t in tags_w))

        ancs, _, _ = extract_code_anchors('# comment\ndef real_fn():\n    pass\n', file_path='foo.py')
        self.assertEqual(ancs, ['real_fn'])
        rng, anc = extract_file_range_and_anchor('Showing lines 1-50 of 100\n# comment\nclass MyBox:\n    pass\n', file_path='foo.py')
        self.assertEqual((rng, anc), ('L1-50/100', 'MyBox'))

        evs_fold = [
            SurgeEvent(1, '10:00:00', '摸底', 'item#aaa', 't1', 'Turn 1', 'read a.py', is_readonly=True, readonly_path='a.py', readonly_range='L1-400'),
            SurgeEvent(2, '10:00:01', '摸底', 'item#bbb', 't1', 'Turn 1', 'read a.py', is_readonly=True, readonly_path='a.py', readonly_range='L401-800'),
            SurgeEvent(3, '10:00:02', '摸底', 'item#ccc', 't1', 'Turn 1', 'read a.py', is_readonly=True, readonly_path='a.py', readonly_range='L801-1054/1054'),
        ]
        folded = fold_readonly_events(evs_fold)
        self.assertEqual(len(folded), 1)
        self.assertIn('L1-1054/1054', folded[0])
        self.assertIn('item#aaa..item#ccc', folded[0])

        t_a = _parse_iso_ms('2026-12-25T10:00:00Z')
        t_b = _parse_iso_ms('2026-12-25T10:00:05')
        self.assertAlmostEqual((t_b - t_a) / 1000.0, 5.0, places=3)

        short_dig, short_t = extract_thinking_signal('首段目标' + ('a' * 220) + '\n\n中间' + ('b' * 220) + '\n\n末段决策。')
        self.assertFalse(short_t)
        self.assertIn('首段目标', short_dig)
        self.assertIn('末段决策', short_dig)
        big_thinking = '首段目标\n' + ('思考细节' * 700) + '\n末段决策。'
        dig, was_t = extract_thinking_signal(big_thinking)
        self.assertTrue(was_t and '首段目标' in dig and '已落盘' in dig and 'read_text_file' in dig)
        spilled_files = list(Path(_TEST_SPILL_DIR.name).glob('*.txt'))
        self.assertTrue(any('末段决策' in p.read_text(encoding='utf-8') for p in spilled_files))

        rp_small, det_small, sp_small = _extract_edit_summary(
            'edit_file',
            {'Path': 'small.py', 'Target': 'a = 1\nb = 2\nc = 3', 'Replacement': 'a = 1\nb = 20\nc = 3'},
        )
        self.assertFalse(sp_small)
        self.assertTrue(rp_small.endswith('small.py'))
        self.assertIn('@@', det_small)
        self.assertIn('-b = 2', det_small)
        self.assertIn('+b = 20', det_small)
        self.assertNotIn('NEED_READ file:', det_small)
        from surge_models import format_event_line
        fmt_small = format_event_line(SurgeEvent(1, '10:00:00', '改盘', 'step#12', 't1', 'U001', rp_small, detail=det_small))
        self.assertIn('（+1/-1行）\n@@', fmt_small)
        self.assertFalse(fmt_small.endswith('）'))

        rp_big, det_big, sp_big = _extract_edit_summary(
            'edit_file',
            {'Path': 'big.py', 'Target': 'x\n' * 1200, 'Replacement': 'y\n' * 1200},
        )
        self.assertTrue(sp_big)
        self.assertNotIn('跳过逐行diff', det_big)
        self.assertTrue(rp_big.endswith('big.py'))
        self.assertIn('已落盘', det_big)

        # Codex fileChange inlines short diffs and spills oversized (>2500 chars) diffs
        from contextlib import closing
        from codex_native import CodexNativeSource
        import sqlite3
        with tempfile.TemporaryDirectory() as cdx_td:
            cdx_root = Path(cdx_td)
            th_db = cdx_root / 'thread_history_1.sqlite'
            with closing(sqlite3.connect(th_db)) as con:
                con.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, error_json TEXT, started_at INTEGER, completed_at INTEGER, duration_ms INTEGER, rollout_ordinal INTEGER)')
                con.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER, created_at_ms INTEGER, item_type TEXT, item_json TEXT, started_at_ms INTEGER, completed_at_ms INTEGER)')
                con.execute('INSERT INTO thread_turns VALUES (?,?,?,?,?,?,?,?)', ('tid-d', 'tu-1', 'completed', '', 0, 1, 1, 1))
                short_chg = json.dumps({'status': 'completed', 'changes': [{'path': 'demo.py', 'kind': {'type': 'update'}, 'diff': '@@ -1,2 +1,2 @@\n-old()\n+new()'}]})
                big_chg = json.dumps({'status': 'completed', 'changes': [{'path': 'huge.py', 'kind': {'type': 'update'}, 'diff': '@@ -1,1 +1,1 @@\n' + '+line_content_1234567890\n' * 130}]})
                con.execute('INSERT INTO thread_items VALUES (?,?,?,?,?,?,?,?,?)', ('tid-d', 'tu-1', 'i1', 1, 1000, 'fileChange', short_chg, 1000, 1001))
                con.execute('INSERT INTO thread_items VALUES (?,?,?,?,?,?,?,?,?)', ('tid-d', 'tu-1', 'i2', 2, 2000, 'fileChange', big_chg, 2000, 2001))
                con.commit()
            src_cdx = CodexNativeSource(cdx_root)
            _, c_evs, _, _ = src_cdx.load_thread('tid-d')
            self.assertEqual(len(c_evs), 2)
            self.assertIn('+new()', c_evs[0].detail)
            self.assertFalse(c_evs[0].truncated)
            self.assertIn('已落盘', c_evs[1].detail)
            self.assertTrue(c_evs[1].truncated)

        u_multi = parse_user_input_text(
            '<USER_REQUEST>@[Quote] A；@[Quote] B</USER_REQUEST>\n'
            '<ADDITIONAL_METADATA>\n'
            '@[Quote] is a [Text Block]:\n第一段\n'
            '@[Quote] is a [Text Block]:\n第二段\n'
            '</ADDITIONAL_METADATA>'
        )
        self.assertIn('[引用原文: 第一段] A；[引用原文: 第二段] B', u_multi)

        long_paste = '头约束\n' + ('日志行 1234567890\n' * 220) + '\n尾底线：严禁擅加限制。'
        compacted, was_ext = compact_long_user_paste(long_paste)
        self.assertTrue(was_ext)
        self.assertIn('头约束', compacted)
        self.assertIn('已落盘', compacted)
        self.assertIn('read_text_file', compacted)
        spilled_files = list(Path(_TEST_SPILL_DIR.name).glob('*.txt'))
        self.assertTrue(any('严禁擅加限制' in p.read_text(encoding='utf-8') for p in spilled_files))

        tail_txt = build_full_tail_anchor([UserMessage.from_text('U001', long_paste)], '目标')
        self.assertIn('已落盘', tail_txt)
        self.assertIn('read_text_file', tail_txt)

    def test_codex_sqlite_ro_encoded_path_and_has_thread(self) -> None:
        with tempfile.TemporaryDirectory(prefix='sl_a%20b_') as td:
            db_dir = Path(td)
            th_db = db_dir / 'thread_history_1.sqlite'
            con = sqlite3.connect(th_db)
            con.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal INT, status TEXT, error_json TEXT, started_at INT, completed_at INT, duration_ms INT)')
            con.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INT, created_at_ms INT, item_type TEXT, item_json TEXT, started_at_ms INT, completed_at_ms INT)')
            con.execute('INSERT INTO thread_turns VALUES ("t1", "turn1", 1, "completed", NULL, 1000, 2000, 1000)')
            con.execute('INSERT INTO thread_items VALUES ("t1", "turn1", "i1", 1, 1000, "imageGeneration", ?, 1000, 1500)', (json.dumps({'savedPath': 'x.png', 'result': 'A' * 5000, 'status': 'completed'}),))
            con.execute('INSERT INTO thread_items VALUES ("t1", "turn1", "i2", 2, 1600, "commandExecution", ?, 1600, 1900)', (json.dumps({'command': 'echo hi', 'exitCode': 0}),))
            con.commit()
            con.close()

            ro_con = _open_ro(th_db)
            self.assertIsNotNone(ro_con)
            ro_con.close()
            cs = CodexNativeSource(codex_dir=db_dir)
            self.assertTrue(cs.has_thread('t1'))
            self.assertFalse(cs.has_thread('missing-id'))
            _e, evs, _u, _n = cs.load_thread('t1')
            self.assertEqual(len(evs), 2)

    def test_exact_north_star_never_borrows_other_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            ns_dir = ws / '.agents' / 'north_star'
            ns_dir.mkdir(parents=True)
            (ns_dir / 'other-uuid.md').write_text('[当前唯一北极星目标] 别的对话', encoding='utf-8')
            (ws / '.agents' / 'north_star.md').write_text('模糊全局文件', encoding='utf-8')
            self.assertEqual(_discover_north_star(ws, 'my-uuid'), '')
            (ns_dir / 'my-uuid.md').write_text('[当前唯一北极星目标] 我的对话', encoding='utf-8')
            self.assertIn('我的对话', _discover_north_star(ws, 'my-uuid'))


class TestCompanionSurgeIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_observe_preparation_failure_releases_slot_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as td:
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(session_id='retry', platform='AGY', model='gemini-test', cwd=td)
            eng.slots['retry'] = slot
            slot.tail.user_messages.append('first message')
            slot.tail.in_progress = True
            with mock.patch.object(eng, '_load_native_snapshot', side_effect=OSError('busy')):
                eng._spawn_observe(None, slot=slot)
                await asyncio.gather(*slot.obs_tasks.values(), return_exceptions=True)
            self.assertFalse(slot.obs_running)
            self.assertEqual(slot.active_ops, 0)
            slot.tail.user_messages.append('second message')
            ch = mock.AsyncMock()
            ch.open_thread.side_effect = ['retry-rt-1', 'retry-hi-1']
            ch.run_turn.return_value = {}
            snap_retry = NativeSnapshot(
                platform='AGY', sig=('retry', '1'),
                env=EnvContext(cwd=td, model='gemini-test'),
                events=[
                    SurgeEvent(seq=1, ts='10:00:00', kind='用户', handle='U001', turn_id='t1', u_num='U001', title='first message'),
                    SurgeEvent(seq=2, ts='10:00:01', kind='用户', handle='U002', turn_id='t2', u_num='U002', title='second message'),
                ],
                user_msgs=[UserMessage.from_text('U001', 'first message'), UserMessage.from_text('U002', 'second message')],
                turn_id='t2', u_num='U002', default_u_num='U001',
            )
            with (
                mock.patch.object(eng, '_ensure_agy', return_value=ch),
                mock.patch.object(eng, '_load_native_snapshot', return_value=snap_retry),
            ):
                eng._spawn_observe(None, slot=slot)
                await asyncio.gather(*slot.obs_tasks.values())
            sent = ch.run_turn.await_args_list[0].args[2]
            self.assertIn('first message', sent)
            self.assertIn('second message', sent)

    async def test_codex_native_and_late_history_use_sent_auth_label(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, 'home', return_value=Path(td)):
            root = Path(td)
            (root / 'lib.py').write_text('FILE_MARKER\n' * 99, encoding='utf-8')
            db_dir = root / '.codex'
            db_dir.mkdir()
            db = db_dir / 'thread_history_1.sqlite'
            with sqlite3.connect(db) as con:
                con.execute('CREATE TABLE thread_turns (thread_id, turn_id, rollout_ordinal, status, error_json, started_at, completed_at, duration_ms)')
                con.execute('CREATE TABLE thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json, started_at_ms, completed_at_ms)')
                for n in (1, 2):
                    con.execute('INSERT INTO thread_turns VALUES ("case", ?, ?, "completed", NULL, 1, 2, 1)', (f't{n}', n))
                    con.execute('INSERT INTO thread_items VALUES ("case", ?, ?, ?, 1, "userMessage", ?, 1, 2)',
                                (f't{n}', f'i{n}', n, json.dumps({'content': ['请读完整 lib.py']})))
            con.close()
            for label, expected in [('Turn 2', 'Turn 2'), ('Turn 1', 'Turn 2'), ('missing_db', '')]:
                eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
                slot = companion.SessionSlot(session_id='case', platform='Codex', model='gpt-test', cwd=td, profile='.codex')
                slot.tail.user_messages = ['请读完整 lib.py'] * 2
                slot.tail.turn_id = 't2'
                slot.tail.in_progress = True
                eng.slots['case'] = slot
                late = db.rename(db.with_suffix('.pending')) if label == 'missing_db' else None
                sent = []
                async def send(tid, model, text, delta, **kw):
                    sent.append(text)
                    delta('SILENT')
                    return {}
                ch = mock.AsyncMock()
                ch.open_thread.return_value = 'obs'
                ch.run_turn.side_effect = send
                try:
                    with mock.patch.object(eng, '_ensure_channel', return_value=ch):
                        await eng._run_observe(slot.session_gen, None, slot=slot)
                finally:
                    if late is not None and late.exists():
                        late.rename(db)
                if label == 'missing_db':
                    # Without native DB, realtime observe skips instead of falling back to collector
                    self.assertEqual(sent, [])
                    # Restoring the native DB allows the SAME session to observe normally on the next run
                    if late is not None and late.exists():
                        late.rename(db)
                    with mock.patch.object(eng, '_ensure_channel', return_value=ch):
                        await eng._run_observe(slot.session_gen, None, slot=slot)
                    self.assertEqual(len(sent), 1)
                    self.assertIn('[Turn 2]', sent[0])
                else:
                    self.assertIn(f'[{expected}]', sent[0])
                    self.assertNotIn('FILE_MARKER', sent[0])
                    self.assertEqual(len(sent), 1)

    async def test_agy_native_c1_cadence_quote_ask_question_and_long_paste(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cid = '11111111-2222-3333-4444-555555555555'
            brain_dir = root / 'brain' / cid
            logs_dir = brain_dir / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True)
            ns_dir = root / 'ws' / '.agents' / 'north_star'
            ns_dir.mkdir(parents=True)
            (ns_dir / f'{cid}.md').write_text('精确项目北极星-Alpha', encoding='utf-8')
            (ns_dir / '99999999-other.md').write_text('绝不能串读的他人目标', encoding='utf-8')

            long_paste = '开头需求\n' + ('日志体 0123456789\n' * 160) + '\n结尾死线：保持精简。'
            rows = [
                {
                    'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1,
                    'created_at': '2026-12-25T10:00:00Z',
                    'content': (
                        f'<USER_REQUEST>请看 @[Quote] 再决定\n{long_paste}</USER_REQUEST>\n'
                        '<ADDITIONAL_METADATA>\n@[Quote] is a [Text Block]:\n保留原生管道\n</ADDITIONAL_METADATA>'
                    ),
                },
                {
                    'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 2,
                    'created_at': '2026-12-25T10:00:01Z',
                    'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': '选哪个方案？', 'options': ['(Recommended) 方案A', '方案B']}]}}],
                },
                {
                    'source': 'MODEL', 'type': 'GENERIC', 'step_index': 3,
                    'created_at': '2026-12-25T10:00:05Z',
                    'content': 'Created At: 2026-12-25T10:00:05Z\nCompleted At: 2026-12-25T10:00:06Z\nA1: (Recommended) 方案A',
                },
            ]
            log_p = logs_dir / 'transcript.jsonl'
            log_p.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            sent: list[str] = []
            sent_images = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 's-obs-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    sent_images.append([im['desc'] for im in images])
                    sent.append(text)
                    on_delta('SILENT')
                    return {'sid': tid, 'text': 'SILENT', 'usage': {'inputTokens': 10, 'outputTokens': 2, 'totalTokens': 12}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.agy = FakeAgy()
            eng._ensure_agy = lambda: asyncio.sleep(0, result=eng.agy)
            slot = companion.SessionSlot(
                session_id=cid, platform='AGY', title='T', model='gemini-test',
                cwd=str(root / 'ws'), record_path=str(log_p),
            )
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'T', 'bound': True}
            companion.collector.tail_session('AGY', log_p, slot.tail)
            slot.tail.in_progress = True

            slot.tail.image_items.append({'desc': 'A'})
            # Beat 1 (rotate): full dual north star + @[Quote] + ask_question answer + externalized long paste
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 1)
            self.assertIn('【另想自己的北极星】', sent[0])
            self.assertIn('精确项目北极星-Alpha', sent[0])
            self.assertNotIn('绝不能串读的他人目标', sent[0])
            self.assertIn('[引用原文: 保留原生管道]', sent[0])
            self.assertIn('(Recommended) 方案A', sent[0])
            self.assertIn('请看 [引用原文: 保留原生管道] 再决定', sent[0])
            self.assertIn('已落盘', sent[0])
            self.assertIn('read_text_file', sent[0])
            spilled_files = list(Path(_TEST_SPILL_DIR.name).glob('*.txt'))
            self.assertTrue(any('结尾死线：保持精简' in p.read_text(encoding='utf-8') for p in spilled_files))

            # Beat 2 (same turn, new tool step): C1 short tail anchor reuse
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 4, 'created_at': '2026-12-25T10:00:08Z', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo beat2'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'step_index': 5, 'created_at': '2026-12-25T10:00:09Z', 'exit_code': 0, 'content': 'Command output:\nbeat2'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 2)
            self.assertIn('【尾锚沿用】', sent[1])
            self.assertNotIn('【另想自己的北极星】', sent[1])

            slot.tail.image_items.append({'desc': 'B'})
            # Beat 3 (new user turn on warm thread): incremental new-turn tail anchor (no full history re-dump)
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 6, 'created_at': '2026-12-25T10:00:15Z', 'content': '<USER_REQUEST>开始第二轮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 3)
            self.assertIn('【本轮新增用户原话', sent[2])
            self.assertIn('【另想自己的北极星】', sent[2])
            self.assertIn('开始第二轮', sent[2])
            self.assertNotIn('请看 [引用原文: 保留原生管道]', sent[2])
            self.assertEqual(sent_images, [[], [], []])
            rt_tr = slot.route_tracks[('realtime', 'AGY', 'gemini-test')]
            rt_tr.tid = None
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(sent_images[-1], [])

    async def test_image_hash_mapping_and_on_demand_need_read(self):
        import base64
        import surge_models
        with tempfile.TemporaryDirectory() as td:
            sp_dir = Path(td) / 'spill'
            raw_local = Path(td) / 'shot.png'
            png_bytes = base64.b64decode('iVBORw0KGgo=')
            raw_local.write_bytes(png_bytes)

            # 1. Local file and data_url both snapshot into spill_dir by content SHA12 without img_index.json
            info_local = surge_models.register_image_ref(str(raw_local), spill_dir=sp_dir)
            self.assertIsNotNone(info_local)
            local_snap = Path(info_local['path'])
            self.assertTrue(local_snap.is_file())
            self.assertEqual(local_snap.parent.resolve(), sp_dir.resolve())
            self.assertTrue(local_snap.name.startswith('img-'))
            self.assertEqual(local_snap.read_bytes(), png_bytes)
            # Overwriting original file must NOT mutate content-addressed snapshot
            raw_local.write_bytes(png_bytes + b'mutated')
            self.assertEqual(local_snap.read_bytes(), png_bytes)
            self.assertIn('read_media_file', info_local['tag'])
            self.assertIn(str(local_snap), info_local['tag'])
            self.assertNotIn('handle', info_local)

            durl = 'data:image/png;base64,' + base64.b64encode(png_bytes + b'xyz').decode('ascii')
            info_durl = surge_models.register_image_ref(durl, label='inline.png', spill_dir=sp_dir)
            self.assertIsNotNone(info_durl)
            self.assertTrue(Path(info_durl['path']).is_file())
            self.assertFalse((sp_dir / 'img_index.json').exists())
            self.assertEqual(surge_models.format_image_ref('data:image/png;base64,!!!bad!!!', label='坏图', spill_dir=sp_dir), '[附图: 坏图]')

            # 2. _reset_channel(expected_ch=old_ch) must NOT reset a newer replaced channel instance
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            old_ch = mock.AsyncMock()
            new_ch = mock.AsyncMock()
            eng.codex_channels[None] = new_ch
            await eng._reset_channel('Codex', None, None, expected_ch=old_ch)
            new_ch.reset.assert_not_awaited()
            await eng._reset_channel('Codex', None, None, expected_ch=new_ch)
            new_ch.reset.assert_awaited_once()

    async def test_native_agy_observe_runs_without_policy_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cid = 'nr-native-1'
            brain_dir = root / 'brain' / cid
            logs_dir = brain_dir / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True)
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1, 'created_at': '2026-12-25T10:00:00Z', 'content': '<USER_REQUEST>核查</USER_REQUEST>'},
            ]
            log_p = logs_dir / 'transcript.jsonl'
            log_p.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            seen_calls: list[str] = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None):
                    return 'nr-sid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    seen_calls.append(text)
                    on_delta('SILENT')
                    return {'sid': tid, 'text': 'SILENT', 'tool_call_count': 1, 'usage': {'inputTokens': 10, 'outputTokens': 2, 'totalTokens': 12}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.agy = FakeAgy()
            eng._ensure_agy = lambda: asyncio.sleep(0, result=eng.agy)
            slot = companion.SessionSlot(session_id=cid, platform='AGY', title='NR', model='gemini-test', cwd=str(root), record_path=str(log_p))
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'NR', 'bound': True}
            companion.collector.tail_session('AGY', log_p, slot.tail)
            slot.tail.in_progress = True

            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(seen_calls), 1)
            self.assertIn('[U001] 核查', seen_calls[0])
            self.assertFalse(hasattr(eng, '_policy_file'))

    async def test_draft_handin_consult_contracts_and_codex_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_p = root / 'codex_fake.jsonl'
            log_p.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '帮我梳理架构'}]}}) + '\n',
                encoding='utf-8',
            )
            opened_contracts: list[str] = []
            sent_texts: list[str] = []

            class FakeCodex:
                async def open_thread(self, model, instructions='', *, effort=None, ctx_key=''):
                    opened_contracts.append(instructions)
                    return f't-{len(opened_contracts)}'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    sent_texts.append(text)
                    on_delta('SILENT')
                    return {'tid': tid, 'text': 'SILENT', 'usage': {}, 'total': 0.01}

            emitted: list[dict] = []
            eng = companion.CompanionEngine(emitted.append, nudge_dir=root / 'nudge')
            eng.codex_channels['.codex'] = FakeCodex()
            slot = companion.SessionSlot(
                session_id='nonexistent-codex-test-id', platform='Codex', title='CDX',
                model='gpt-test', profile='.codex', cwd=str(root), record_path=str(log_p),
            )
            eng.slots[slot.session_id] = slot
            eng.session = {'id': slot.session_id, 'platform': 'Codex', 'title': 'CDX', 'bound': True}
            companion.collector.tail_session('Codex', log_p, slot.tail)
            slot.tail.in_progress = True

            # Draft uses DRAFT_OBSERVE_CONTRACT and keeps dual north star tail anchor even without native snapshot
            await eng._run_observe(slot.session_gen, '我想让同步更稳', slot=slot, origin='draft')
            self.assertEqual(opened_contracts[0], companion.DRAFT_OBSERVE_CONTRACT)
            self.assertIn('【另想自己的北极星】', sent_texts[0])

            # Forced handin with no native snapshot skips AND pushes visible error state to panel
            emitted.clear()
            slot.tail.in_progress = False
            slot.handin_pending = True
            with mock.patch.object(eng, '_resolve_task_route', return_value=('Codex', 'gpt-handin', 'high')):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertIn('交卷未完成', slot.focus_errors.get('handin', ''))
            state_evs = [e for e in emitted if e.get('type') == 'state']
            self.assertTrue(state_evs, 'forced handin failure must push state update to UI')
            self.assertIn('交卷未完成', state_evs[-1]['status']['focus_label'])

            # Consult uses CONSULT_CONTRACT, preserves dual north star AND notes missing native record
            await eng.handle_ask({'prompt': '你怎么看？', 'angle': 'free', 'thread_id': 'c1'})
            self.assertEqual(opened_contracts[-1], companion.CONSULT_CONTRACT)
            self.assertIn('【另想自己的北极星】', sent_texts[-1])
            self.assertIn('暂无可读原生记录', sent_texts[-1])

    async def test_sticky_doc_root_prevents_project_north_star_drop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / 'multi-ws'
            proj = ws / 'sub-proj'
            proj.mkdir(parents=True)
            (proj / 'FALSIFIED_ROUTES.md').write_text('## 已证伪\n- 不要做递归摘要\n', encoding='utf-8')
            (proj / 'CONTRACT.md').write_text('## 核心契约\n- **严禁提前提交**：游标必须发送成功再提交。\n', encoding='utf-8')
            (proj / 'NORTH_STAR.md').write_text('打造可靠搭档', encoding='utf-8')
            cid = 'sticky-ns-1'
            logs_dir = root / 'brain' / cid / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True)
            log_p = logs_dir / 'transcript.jsonl'
            log_p.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1, 'content': f'<USER_REQUEST>先看 {proj / "CONTRACT.md"}</USER_REQUEST>'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            sent: list[str] = []

            class FakeAgy:
                async def open_thread(self, *a, **k): return 's-sticky'
                async def run_turn(self, tid, model, text, on_delta, **k):
                    sent.append(text); on_delta('SILENT')
                    return {'sid': tid, 'text': 'SILENT', 'usage': {'inputTokens': 5, 'outputTokens': 1, 'totalTokens': 6}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.agy = FakeAgy()
            eng._ensure_agy = lambda: asyncio.sleep(0, result=eng.agy)
            slot = companion.SessionSlot(session_id=cid, platform='AGY', title='S', model='gemini-test', cwd=str(ws), record_path=str(log_p))
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'S', 'bound': True}
            companion.collector.tail_session('AGY', log_p, slot.tail)
            slot.tail.in_progress = True

            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(slot.resolved_doc_root, proj.resolve())
            self.assertIn('打造可靠搭档', sent[0])
            self.assertIn('游标必须发送成功再提交', sent[0])

            # Next pure-chat turn (no file paths mentioned) MUST retain sticky doc root without clearing/changing north star
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 2, 'content': '<USER_REQUEST>纯聊天继续讨论</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(slot.resolved_doc_root, proj.resolve())
            self.assertIn('【本轮新增用户原话', sent[1])
            self.assertNotIn('【项目北极星已更新', sent[1])
            self.assertNotIn('（未配置项目北极星）', sent[1])
            # Rotating the track re-anchors full project north star & memory from the sticky doc root
            rt_tr = next(iter(slot.route_tracks.values()))
            rt_tr.tid = None
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertIn('打造可靠搭档', sent[2])
            self.assertIn('游标必须发送成功再提交', sent[2])
            self.assertNotIn('（未配置项目北极星）', sent[2])

    async def test_codex_wal_signature_invalidates_native_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cdx = home / '.codex'
            cdx.mkdir()
            th_db = cdx / 'thread_history_1.sqlite'
            con = sqlite3.connect(th_db)
            con.execute('PRAGMA journal_mode=WAL')
            con.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal INT, status TEXT, error_json TEXT, started_at INT, completed_at INT, duration_ms INT)')
            con.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INT, created_at_ms INT, item_type TEXT, item_json TEXT, started_at_ms INT, completed_at_ms INT)')
            con.execute('INSERT INTO thread_turns VALUES ("t-wal", "turn1", 1, "completed", NULL, 1000, 2000, 1000)')
            con.execute('INSERT INTO thread_items VALUES ("t-wal", "turn1", "i1", 1, 1000, "commandExecution", ?, 1000, 1500)', (json.dumps({'command': 'echo one', 'exitCode': 0}),))
            con.commit()
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            base_stat = th_db.stat()

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=home / 'nudge')
            slot = companion.SessionSlot(session_id='t-wal', platform='Codex', title='W', model='gpt-test', profile='.codex')
            with mock.patch.object(Path, 'home', return_value=home):
                try:
                    c1 = eng._load_native_snapshot(slot, 't-wal', 'Codex')
                    self.assertIsNotNone(c1)
                    self.assertIsInstance(c1, surge_models.NativeSnapshot)
                    self.assertEqual(len(c1.events), 1)
                    self.assertIs(eng._load_native_snapshot(slot, 't-wal', 'Codex'), c1)

                    # Write new row into WAL without changing main sqlite file mtime/size
                    con.execute('INSERT INTO thread_items VALUES ("t-wal", "turn1", "i2", 2, 1600, "commandExecution", ?, 1600, 1700)', (json.dumps({'command': 'echo two', 'exitCode': 0}),))
                    con.commit()
                    self.assertEqual(th_db.stat().st_size, base_stat.st_size)

                    c2 = eng._load_native_snapshot(slot, 't-wal', 'Codex')
                    self.assertIsNotNone(c2)
                    self.assertEqual(len(c2.events), 2)
                    self.assertNotEqual(c1.sig, c2.sig)
                finally:
                    con.close()

    def test_same_turn_tail_delta_patch_and_sec55_only_with_active_opinions(self) -> None:
        env = EnvContext(platform='agy', cwd='D:/demo')
        ev1 = SurgeEvent(1, '10:00:00', '用户', 'U001', 't1', 'U001', '初始需求', pull_ref='step#1')
        cur = TrackCursor()

        # Beat 1: rotate -> full tail anchor; no active opinions -> no SEC_5_5
        p1, st1 = compile_beat('realtime', [ev1], env, [UserMessage.from_text('U001', '做个同步工具')], '目标V1', cur, True, 't1', 'U001')
        cur.commit(st1)
        self.assertTrue(p1.need_full_tail)
        self.assertIn('【另想自己的北极星】', p1.text)
        self.assertNotIn(surge_prompts.SEC_5_5.strip(), p1.text)

        # Beat 2: same turn, user answers ask_question (appended to U001) + project north star updates
        ev2 = SurgeEvent(2, '10:00:05', '拍板选择', 'step#2', 't1', 'U001', '选方案A', pull_ref='step#2')
        u1_with_ans = '做个同步工具\n[拍板选择答复: 方案 → A1: 方案A]'
        ops = [{'opinion_id': 'op-1', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'normal', 'stance': 'aligned', 'summary': '旧提醒'}]
        p2, st2 = compile_beat('realtime', [ev1, ev2], env, [UserMessage.from_text('U001', u1_with_ans)], '目标V2', cur, False, 't1', 'U001', active_opinions=ops)
        cur.commit(st2)
        self.assertFalse(p2.need_full_tail)
        self.assertNotIn('【另想自己的北极星】', p2.text)
        self.assertIn('【项目北极星已更新（替换前拍旧版）】', p2.text)
        self.assertIn('目标V2', p2.text)
        self.assertIn('【本轮新增拍板/补充（追加至 U001）】', p2.text)
        self.assertIn('[拍板选择答复: 方案 → A1: 方案A]', p2.text)
        self.assertNotIn('做个同步工具\n[拍板选择答复', p2.text)
        self.assertIn(surge_prompts.SEC_5_5.strip(), p2.text)
        self.assertIn('你天生对主 AI 的代码保持不置信。', surge_prompts.NANO_INSPECTOR_CORE)
        self.assertIn('甚至主 AI 正在竭力解决的问题本身，也可能是它在此前的工作中亲手制造的。', surge_prompts.NANO_INSPECTOR_CORE)
        self.assertIn('怀疑是你的起点，证据是你的裁决依据。', surge_prompts.NANO_INSPECTOR_CORE)
        self.assertIn('1. 根因优先', surge_prompts.NANO_INSPECTOR_CORE)

        # Beat 3: only trailing whitespace differs -> no redundant patch
        ev3 = SurgeEvent(3, '10:00:09', '命令', 'step#3', 't1', 'U001', 'echo ok', pull_ref='step#3')
        p3, st3 = compile_beat('realtime', [ev1, ev2, ev3], env, [UserMessage.from_text('U001', u1_with_ans + '  \n')], '目标V2', cur, False, 't1', 'U001')
        cur.commit(st3)
        self.assertFalse(p3.need_full_tail)
        self.assertNotIn('【项目北极星已更新', p3.text)
        self.assertNotIn('【本轮新增拍板/补充', p3.text)
        self.assertIn('无新增用户发言', p3.text)

        # Beat 4: prefix mutated (not pure append) -> safely emits full updated entry instead of slicing
        p4, _st4 = compile_beat('realtime', [ev1, ev2, ev3], env, [UserMessage.from_text('U001', '改写了前段：做个更简同步工具')], '目标V2', cur, False, 't1', 'U001')
        self.assertIn('改写了前段：做个更简同步工具', p4.text)

    async def test_draft_cursor_isolated_and_consult_followup_gets_delta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_p = root / 'cdx_iso.jsonl'
            log_p.write_text(
                json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '初始任务'}]}}) + '\n',
                encoding='utf-8',
            )
            sent_by_tid: dict[str, list[str]] = {}
            counter = [0]

            class FakeCodex:
                async def open_thread(self, model, instructions='', *, effort=None, ctx_key=''):
                    counter[0] += 1
                    tid = f't-{counter[0]}'
                    sent_by_tid[tid] = []
                    return tid

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    sent_by_tid[tid].append(text)
                    on_delta('SILENT')
                    return {'tid': tid, 'text': 'SILENT', 'usage': {}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.codex_channels['.codex'] = FakeCodex()
            slot = companion.SessionSlot(session_id='iso-cdx-1', platform='Codex', title='ISO', model='gpt-test', profile='.codex', cwd=str(root), record_path=str(log_p))
            eng.slots[slot.session_id] = slot
            eng.session = {'id': slot.session_id, 'platform': 'Codex', 'title': 'ISO', 'bound': True}
            companion.collector.tail_session('Codex', log_p, slot.tail)
            slot.tail.in_progress = True

            def _iso_snap(*_a, **_kw):
                ums = [UserMessage.from_text(f'U{i:03d}', m) for i, m in enumerate(slot.tail.user_messages, start=1)]
                evs = [SurgeEvent(seq=i, ts='10:00:00', kind='用户', handle=um.label, turn_id='t1', u_num=um.label, title=um.text) for i, um in enumerate(ums, start=1)]
                return NativeSnapshot(
                    platform='Codex', sig=('iso', len(ums)), env=EnvContext(cwd=str(root), model='gpt-test'),
                    events=evs, user_msgs=ums, turn_id='t1', u_num=(ums[-1].label if ums else 'U000'),
                    default_u_num='U001',
                )

            with mock.patch.object(eng, '_load_native_snapshot', side_effect=_iso_snap):
                # 1. Main observe sees initial task
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                main_tid = slot.route_tracks[('realtime', 'Codex', 'gpt-test')].tid
                self.assertEqual(slot.sent_disc_total, 0)

                # 2. New decision arrives + discussion item exists; DRAFT observes first
                eng.discussions[slot.session_id] = {'d1': [{'role': 'user', 'content': '草稿已看讨论'}]}
                with log_p.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '关键决定：保留双轨隔离'}]}}) + '\n')
                companion.collector.tail_session('Codex', log_p, slot.tail)
                await eng._run_observe(slot.session_gen, '我想确认一下', slot=slot, origin='draft')
                self.assertEqual(slot.sent_disc_total, 0, 'Draft MUST NOT advance main sent_disc_total')

                # 3. Main observe MUST still see the new decision and discussion item
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                self.assertIn('关键决定：保留双轨隔离', sent_by_tid[main_tid][-1])
                self.assertIn('草稿已看讨论', sent_by_tid[main_tid][-1])

                # 4. Consult initial + follow-up with new progress + follow-up with no change
                await eng.handle_ask({'prompt': '首问', 'angle': 'free', 'thread_id': 'q1'})
                q_tid = slot.consult_threads['q1']
                with log_p.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '追问前的新决定'}]}}) + '\n')
                companion.collector.tail_session('Codex', log_p, slot.tail)
                await eng.handle_ask({'prompt': '第二次问', 'angle': 'free', 'thread_id': 'q1'})
                self.assertIn('【自上次询问以来的最新进展】', sent_by_tid[q_tid][-1])
                self.assertIn('追问前的新决定', sent_by_tid[q_tid][-1])

                await eng.handle_ask({'prompt': '无变化再问', 'angle': 'free', 'thread_id': 'q1'})
                self.assertNotIn('【自上次询问以来的最新进展】', sent_by_tid[q_tid][-1])

    def test_codex_explicit_fallback_profiles_isolated_and_no_implicit_glob(self) -> None:
        from codex_native import load_native_snapshot as load_codex_snap
        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, 'home', return_value=Path(td)):
            root = Path(td)
            (root / '.codex-a').mkdir()
            bad_dir = root / '.codex-bad'
            bad_dir.mkdir()
            (bad_dir / 'thread_history_1.sqlite').write_text('not a sqlite db', encoding='utf-8')
            ok_dir = root / '.codex-b'
            ok_dir.mkdir()
            db = ok_dir / 'thread_history_1.sqlite'
            with sqlite3.connect(db) as con:
                con.execute('CREATE TABLE thread_turns (thread_id, turn_id, rollout_ordinal, status, error_json, started_at, completed_at, duration_ms)')
                con.execute('CREATE TABLE thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json, started_at_ms, completed_at_ms)')
                con.execute('INSERT INTO thread_turns VALUES ("cross-cid", "t1", 1, "completed", NULL, 1, 2, 1)')
                con.execute('INSERT INTO thread_items VALUES ("cross-cid", "t1", "i1", 1, 1, "userMessage", ?, 1, 2)', (json.dumps({'content': ['显式清单命中的会话']}),))
            con.close()
            # Without explicit fallback_profiles, loader MUST NOT glob/scan other dirs
            self.assertIsNone(load_codex_snap(cid='cross-cid', profile='.codex-a'))
            # With explicit fallback_profiles, broken .codex-bad is isolated and .codex-b succeeds
            snap = load_codex_snap(cid='cross-cid', profile='.codex-a', fallback_profiles=('.codex-bad', '.codex-b'))
            self.assertIsNotNone(snap)
            self.assertEqual(snap.user_msgs[0].text, '显式清单命中的会话')

    def test_long_user_message_image_before_text_and_literal_tag_in_body(self) -> None:
        import base64
        from codex_native import load_native_snapshot as load_codex_snap
        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, 'home', return_value=Path(td)):
            root = Path(td)
            cdx_dir = root / '.codex'
            cdx_dir.mkdir()
            png_durl = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nFAKEPNGDATA').decode('ascii')
            literal_body = '前导长文本\n' + ('填充内容123456\n' * 160) + '\n[附图: 手写伪造标签.png]'
            db = cdx_dir / 'thread_history_1.sqlite'
            with sqlite3.connect(db) as con:
                con.execute('CREATE TABLE thread_turns (thread_id, turn_id, rollout_ordinal, status, error_json, started_at, completed_at, duration_ms)')
                con.execute('CREATE TABLE thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json, started_at_ms, completed_at_ms)')
                con.execute('INSERT INTO thread_turns VALUES ("img-first", "t1", 1, "completed", NULL, 1000, 2000, 1000)')
                # Real image block placed BEFORE oversized text containing literal "[附图: ...]" at the end
                con.execute(
                    'INSERT INTO thread_items VALUES ("img-first", "t1", "i1", 1, 1000, "userMessage", ?, 1000, 1100)',
                    (json.dumps({'content': [{'type': 'image', 'url': png_durl}, {'type': 'text', 'text': literal_body}]}, ensure_ascii=False),),
                )
            con.close()
            snap = load_codex_snap(cid='img-first', profile='.codex')
            self.assertIsNotNone(snap)
            pkt, _ = compile_beat(
                mode='realtime', events=snap.events, env=snap.env, user_messages=snap.user_msgs,
                project_north_star='NS', cursor=TrackCursor(), rotate=True,
                cur_turn_id='t1', cur_u_num='Turn 1', start_label='Turn 1',
            )
            # Real image tag stays visible inline AND text body spills cleanly
            self.assertIn('read_media_file', pkt.text)
            self.assertIn('read_text_file', pkt.text)
            # Literal "[附图: 手写伪造标签.png]" inside user text MUST stay inside spilled file at the EXACT referenced path
            self.assertNotIn('手写伪造标签.png', pkt.text)
            import re as _re
            m_sp = _re.search(r'已落盘：([^\s，\]]+\.txt)', pkt.text)
            self.assertIsNotNone(m_sp)
            self.assertIn('手写伪造标签.png', Path(m_sp.group(1)).read_text(encoding='utf-8'))

    def test_agy_native_snapshot_matches_unified_contract_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_p = root / 'transcript.jsonl'
            log_p.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>测试统一快照</USER_REQUEST>'}) + '\n',
                encoding='utf-8',
            )
            cache: dict = {}
            s1 = agy_native.load_native_snapshot(cid='agy-snap-1', record_path=str(log_p), cwd=str(root), model='gemini-test', cache=cache)
            self.assertIsNotNone(s1)
            self.assertIsInstance(s1, surge_models.NativeSnapshot)
            self.assertEqual(s1.platform, 'AGY')
            self.assertEqual(s1.default_u_num, 'U1')
            self.assertIs(agy_native.load_native_snapshot(cid='agy-snap-1', record_path=str(log_p), cwd=str(root), model='gemini-test', cache=cache), s1)

    def test_agy_pending_tool_result_backfill_and_no_repeat(self) -> None:
        """Unfinished AGY tool calls must emit a completion delta when GENERIC arrives later, without repeating."""
        rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1, 'created_at': '2026-12-25T09:50:00Z', 'content': '<USER_REQUEST>检查状态</USER_REQUEST>'},
            {
                'type': 'PLANNER_RESPONSE', 'step_index': 2, 'created_at': '2026-12-25T09:50:05Z',
                'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': 'Get-ChildItem D:\\demo', 'toolSummary': '先回命令'}},
                    {'name': 'run_command', 'args': {'CommandLine': 'python check_remote.py', 'toolSummary': '后回命令'}},
                ],
            },
            {'type': 'GENERIC', 'step_index': 3, 'created_at': '2026-12-25T09:50:06Z', 'exit_code': 0, 'content': 'Command output:\nok-first\n'},
            {'type': 'GENERIC', 'step_index': 4, 'created_at': '2026-12-25T09:50:12Z', 'exit_code': 0, 'content': 'Command output:\nTraceback (most recent call last):\nRuntimeError: code=127 busy\n'},
        ]
        src = AgyNativeSource(rows, 'agy-pending-test', project_north_star='NS')
        cur = TrackCursor()

        # Beat 1: line 2 (first tool finished, second still pending)
        env1, evs1, u1, tid1, un1 = src.snapshot_at_line(2, start_u_num=1)
        self.assertEqual([e.pending for e in evs1 if e.kind == '命令'], [False, True])
        pkt1, st1 = compile_beat('realtime', evs1, env1, u1, 'NS', cur, True, tid1, un1, start_label='U001', allow_empty_delta=True)
        cur.commit(st1)
        self.assertIn('agy:step#2:1', cur.pending_keys)
        self.assertNotIn('agy:step#2:0', cur.pending_keys)

        # Beat 2: line 3 (second tool result arrives on same seq; must emit completion delta!)
        env2, evs2, u2, tid2, un2 = src.snapshot_at_line(3, start_u_num=1)
        pkt2, st2 = compile_beat('realtime', evs2, env2, u2, 'NS', cur, False, tid2, un2, start_label='U001', allow_empty_delta=True)
        cur.commit(st2)
        self.assertTrue(pkt2.text)
        self.assertIn('[结果返回]', pkt2.text)
        self.assertIn('step#4', pkt2.text)
        self.assertIn('Traceback', pkt2.text)
        self.assertIn('exit=0', pkt2.text)
        self.assertNotIn('先回命令', pkt2.text)
        self.assertEqual(cur.pending_keys, set())

        # Beat 3: polling same line again must produce empty delta (no duplicate backfill)
        pkt3, st3 = compile_beat('realtime', evs2, env2, u2, 'NS', cur, False, tid2, un2, start_label='U001', allow_empty_delta=True)
        cur.commit(st3)
        self.assertEqual(pkt3.text, '')

        # Beat 4: rotate=True clears/rebuilds cleanly without stale [结果返回]
        pkt4, _ = compile_beat('realtime', evs2, env2, u2, 'NS', cur, True, tid2, un2, start_label='U001', allow_empty_delta=True)
        self.assertNotIn('[结果返回]', pkt4.text)
        self.assertIn('step#4', pkt4.text)

    def test_outer_exit_zero_inner_error_not_folded_nor_false_is_error(self) -> None:
        """Inner Traceback/code=127 prevents readonly folding without polluting command is_error count."""
        rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1, 'created_at': '2026-12-25T09:50:00Z', 'content': '<USER_REQUEST>读日志</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'created_at': '2026-12-25T09:50:05Z', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'Get-Content app.log', 'toolSummary': '查日志'}}]},
            {'type': 'GENERIC', 'step_index': 3, 'created_at': '2026-12-25T09:50:06Z', 'exit_code': 0, 'content': 'Command output:\nTraceback (most recent call last):\nRuntimeError: code=127\n'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 4, 'created_at': '2026-12-25T09:50:08Z', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'Get-Content ok.log', 'toolSummary': '查正常日志'}}]},
            {'type': 'GENERIC', 'step_index': 5, 'created_at': '2026-12-25T09:50:09Z', 'exit_code': 0, 'content': 'Command output:\nall green\n'},
        ]
        src = AgyNativeSource(rows, 'agy-inner-err', project_north_star='NS')
        _, evs, _, _, _ = src.snapshot_at_line(4, start_u_num=1)
        cmd_evs = [e for e in evs if e.kind == '命令']
        self.assertEqual(len(cmd_evs), 2)
        self.assertFalse(cmd_evs[0].is_readonly)
        self.assertFalse(cmd_evs[0].is_error)
        self.assertIn('Traceback', cmd_evs[0].detail)
        self.assertTrue(cmd_evs[1].is_readonly)
        rendered = '\n'.join(fold_readonly_events(cmd_evs))
        self.assertIn('Traceback', rendered)
        self.assertIn('step#3', rendered)

    def test_codex_inprogress_command_backfills_on_completion(self) -> None:
        """Codex commandExecution transitioning inProgress -> completed must emit a single completion delta."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            state_db = home / 'state_5.sqlite'
            hist_db = home / 'thread_history_1.sqlite'
            tid = 'codex-pending-1'
            con_s = sqlite3.connect(str(state_db))
            con_s.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, sandbox_policy TEXT, approval_mode TEXT, model TEXT)')
            con_s.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)')
            con_s.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)', (tid, str(home), 'demo', '{"type":"read-only"}', 'never', 'codex-beta'))
            con_s.commit()
            con_s.close()

            con_h = sqlite3.connect(str(hist_db))
            con_h.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT, error_json TEXT, started_at INTEGER, completed_at INTEGER, duration_ms INTEGER)')
            con_h.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER, created_at_ms INTEGER, item_type TEXT, item_json TEXT, started_at_ms INTEGER, completed_at_ms INTEGER)')
            con_h.execute('INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (tid, 't1', 1, 'inProgress', None, 1000, None, None))
            con_h.execute(
                'INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (tid, 't1', 'u1', 1, 1000, 'userMessage', json.dumps({'content': [{'type': 'text', 'text': '跑检查'}]}), 1000, 1000),
            )
            con_h.execute(
                'INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (tid, 't1', 'cmd-1', 2, 2000, 'commandExecution', json.dumps({'command': 'python check.py', 'status': 'inProgress', 'exitCode': None, 'aggregatedOutput': ''}), 2000, None),
            )
            con_h.commit()
            con_h.close()

            src = CodexNativeSource(home)
            env1, evs1, u1, un1 = src.load_thread(tid)
            cur = TrackCursor()
            pkt1, st1 = compile_beat('realtime', evs1, env1, u1, 'NS', cur, True, 't1', un1, start_label='U001', allow_empty_delta=True)
            cur.commit(st1)
            self.assertIn('codex:item#cmd-1', cur.pending_keys)

            # Now command completes in place (same item_id / rollout_ordinal / seq)
            con_h = sqlite3.connect(str(hist_db))
            con_h.execute(
                'UPDATE thread_items SET item_json=?, completed_at_ms=? WHERE thread_id=? AND item_id=?',
                (json.dumps({'command': 'python check.py', 'status': 'completed', 'exitCode': 1, 'aggregatedOutput': 'FAILED: boom'}), 5000, tid, 'cmd-1'),
            )
            con_h.commit()
            con_h.close()

            env2, evs2, u2, un2 = src.load_thread(tid)
            pkt2, st2 = compile_beat('realtime', evs2, env2, u2, 'NS', cur, False, 't1', un2, start_label='U001', allow_empty_delta=True)
            cur.commit(st2)
            self.assertIn('[结果返回]', pkt2.text)
            self.assertIn('FAILED: boom', pkt2.text)
            self.assertEqual(cur.pending_keys, set())

            # Polling again emits empty delta
            pkt3, _ = compile_beat('realtime', evs2, env2, u2, 'NS', cur, False, 't1', un2, start_label='U001', allow_empty_delta=True)
            self.assertEqual(pkt3.text, '')

    def test_real_casepack_cross_beat_result_reproduction(self) -> None:
        """Reproduce Codex's exact casepack sequences: 1738->1743->1747 and 1747->1749->1751."""
        import os
        raw_zp = os.environ.get('SECONDLOOK_CASE_ZIP', '').strip()
        zp = Path(raw_zp) if raw_zp else Path()
        if not raw_zp or not zp.is_file():
            self.skipTest('case pack zip not configured via SECONDLOOK_CASE_ZIP')
        src = AgyNativeSource.from_zip(zp, project_north_star='从零开始构造一个健康的 Agent 体系')

        # Sequence 1: 1738 -> 1743 -> 1747
        cur1 = TrackCursor()
        pkts1 = {}
        for idx, hi in enumerate((1738, 1743, 1747)):
            env, evs, umsgs, tid, un = src.snapshot_at_line(hi, start_u_num=72)
            pkt, st = compile_beat('realtime', evs, env, umsgs, 'NS', cur1, idx == 0, tid, un, start_label='U072', allow_empty_delta=True)
            cur1.commit(st)
            pkts1[hi] = pkt
        self.assertTrue(pkts1[1747].text)
        self.assertIn('step#1387', pkts1[1747].text)
        self.assertIn('Traceback', pkts1[1747].text)

        # Polling 1747 again emits empty delta
        env, evs, umsgs, tid, un = src.snapshot_at_line(1747, start_u_num=72)
        pkt_dup, _ = compile_beat('realtime', evs, env, umsgs, 'NS', cur1, False, tid, un, start_label='U072', allow_empty_delta=True)
        self.assertEqual(pkt_dup.text, '')

        # Sequence 2: 1747 -> 1749 -> 1751
        cur2 = TrackCursor()
        pkts2 = {}
        for idx, hi in enumerate((1747, 1749, 1751)):
            env, evs, umsgs, tid, un = src.snapshot_at_line(hi, start_u_num=72)
            pkt, st = compile_beat('realtime', evs, env, umsgs, 'NS', cur2, idx == 0, tid, un, start_label='U072', allow_empty_delta=True)
            cur2.commit(st)
            pkts2[hi] = pkt
        self.assertGreater(len(pkts2[1751].text), 0)
        self.assertIn('step#1392', pkts2[1751].text)

    def test_in_screen_opinions_show_delivery_phase_and_multi_receipt_ids(self) -> None:
        from agy_native import _parse_system_message

        ev, _ = _parse_system_message(
            {
                'source': 'SYSTEM_SDK',
                'content': (
                    '[SecondLook 轻拍肩提醒]\n'
                    '[aa11bb22 | 轻提示]\n要点：a\n\n'
                    '[cc33dd44 | 上轮交卷未结高危核查]\n要点：b\n\n'
                    '[ee55ff66 | 交卷轨 | 上轮交卷高危核查]\n要点：c\n\n'
                    '[gg77hh88 | 交卷轨 | 上轮交卷跨轮提醒]\n要点：d'
                ),
            },
            'step#99', '10:00:00', 1000.0, 't1', 'U001', 99,
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev.kind, '回执')
        self.assertEqual(ev.detail, '')
        self.assertEqual(ev.receipt_ids, ('aa11bb22', 'cc33dd44', 'ee55ff66', 'gg77hh88'))
        self.assertIn('卡 aa11bb22', ev.title)
        self.assertIn('卡 cc33dd44', ev.title)
        self.assertIn('卡 ee55ff66', ev.title)
        self.assertIn('卡 gg77hh88', ev.title)

        ops = [
            {'opinion_id': 'op-sent', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'normal', 'stance': 'aligned', 'summary': '已送达项', 'nudge_status': {'phase': 'sent'}},
            {'opinion_id': 'op-pend', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'normal', 'stance': 'aligned', 'summary': '待投递项', 'nudge_queued': True},
            {'opinion_id': 'op-unqueued', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'normal', 'stance': 'aligned', 'summary': '未入队项'},
            {'opinion_id': 'op-unlabeled', 'audience': 'ai', 'priority': 'normal', 'stance': 'aligned', 'summary': '无归属旧卡'},
        ]
        pkt, _ = compile_beat(
            'realtime', [], EnvContext(platform='AGY'), [UserMessage.from_text('U001', ' hi ')], 'NS',
            TrackCursor(), True, 't1', 'U001', active_opinions=ops, start_label='U001',
        )
        self.assertIn('投递:sent', pkt.text)
        self.assertIn('op-pend [实时轨] (ai/normal/aligned | 投递:pending)', pkt.text)
        self.assertIn('op-unqueued [实时轨] (ai/normal/aligned): 未入队项', pkt.text)
        self.assertIn('op-unlabeled (ai/normal/aligned): 无归属旧卡', pkt.text)
        self.assertIn('以主 AI 实际改盘、命令输出或最终交付为准', pkt.text)

        hi, _ = compile_beat(
            'handin', [], EnvContext(platform='AGY'), [UserMessage.from_text('U001', ' hi ')], 'NS',
            TrackCursor(), True, 't1', 'U001', active_opinions=ops, start_label='U001',
        )
        self.assertIn('投递:sent', hi.text)
        self.assertIn('op-pend [实时轨] (ai/normal/aligned | 投递:pending)', hi.text)
        self.assertNotIn(surge_prompts.SEC_5_5.strip(), hi.text)
        self.assertNotIn('以主 AI 实际改盘、命令输出或最终交付为准', hi.text)

    def test_pull_clause_and_mcp_contract_wiring(self) -> None:
        rt_pull = get_contract('realtime')
        self.assertIn('serena', rt_pull)
        self.assertIn('filesystem', rt_pull)
        self.assertNotIn('仅当你在本轮用户本人原话', rt_pull)
        self.assertIn('serena', companion.CONSULT_CONTRACT)
        self.assertNotIn('仅当用户在本次提问', companion.CONSULT_CONTRACT)
        self.assertNotIn('NEED_READ', rt_pull)
        self.assertNotIn('NEED_READ', companion.CONSULT_CONTRACT)


class TestAuthorizedFullFileNeedRead(unittest.IsolatedAsyncioTestCase):
    async def test_disc_dirty_gate_prevents_empty_handin_cascade(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'disc_gate.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>完成</USER_REQUEST>'}) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '已搞定'}) + '\n',
                encoding='utf-8',
            )
            spawned = []
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            slot = companion.SessionSlot(session_id='dg1', platform='AGY', title='DG', model='gemini-test', record_path=str(log))
            eng.slots['dg1'] = slot
            eng.session = {'id': 'dg1', 'platform': 'AGY', 'bound': True, 'title': 'DG'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            slot.handin_done_sig = (slot.tail.turn_id, len(slot.tail.assistant_finals), slot.tail.last_edit_idx)
            slot.route_tracks[('handin', 'AGY', 'gemini-test')] = companion.ThreadTrack(provider='AGY', model='gemini-test', tid='dg1-tid', turn_id=slot.tail.turn_id)
            slot.active_turn_id = slot.tail.turn_id
            eng._spawn_observe = lambda ed, slot=None, origin=None, **kw: spawned.append((origin, kw))

            eng.discussions['dg1'] = {'t1': [{'role': 'user', 'content': '追问'}]}
            slot.ask_inflight = 1
            await eng.poll_tick()
            self.assertEqual((spawned, slot.seen_disc_total), ([], 0))

            class _BusyTask:
                def done(self): return False

            slot.ask_inflight = 0
            slot.obs_tasks['handin'] = _BusyTask()
            await eng.poll_tick()
            self.assertEqual(slot.seen_disc_total, 1)
            # Clear the independent draft_mid_dirty trigger before testing handin gate
            slot.draft_mid_dirty = False
            slot.main_dirty = slot.obs_dirty = False
            slot.obs_tasks.clear()
            spawned.clear()
            await eng.poll_tick()
            self.assertEqual(spawned, [])

            eng.task_routes['AGY']['consult'] = {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'}
            class _TimeoutAskCh:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''): return 'ask-to'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                    raise TimeoutError('Codex 响应超时（等待首字思考 >180s）')
                async def reset(self): raise AssertionError('shared Codex process must not be reset on timeout')
            eng.codex_channels[None] = _TimeoutAskCh()
            slot.consult_threads['t1'] = 'ask-old'
            slot.consult_cursors['t1'] = companion.surge_models.TrackCursor()
            logged = []
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                await eng.handle_ask({'prompt': '深入查一下', 'angle': 'free', 'thread_id': 't1'})
            self.assertNotIn('t1', slot.consult_threads)
            self.assertNotIn('t1', slot.consult_cursors)
            self.assertTrue(eng.discussions['dg1']['t1'][-1].get('error'))
            self.assertEqual(slot.seen_disc_total, len(eng._effective_discussions('dg1')))
            self.assertFalse(slot.main_dirty)
            err_ev = next(kw for a, kw in logged if len(a) >= 3 and a[2] == 'ask_error')
            self.assertEqual(err_ev['data']['phase'], 'initial')
            self.assertIn('elapsed_ms', err_ev['data'])

    async def test_codex_channel_idle_timeout_interrupts_without_reset(self):
        from channels import CodexChannel
        ch = CodexChannel()
        calls = []
        async def fake_call(method, **kw):
            calls.append((method, kw))
            return {'turn': {'id': 'turn-99'}} if method == 'turn/start' else {}
        async def fake_reset():
            raise AssertionError('must not kill shared codex process')
        ch._call = fake_call
        ch.reset = fake_reset
        logged = []
        try:
            with mock.patch.object(companion.trace_log, 'log_event', side_effect=lambda *a, **kw: logged.append((a, kw))):
                with self.assertRaises(TimeoutError) as ctx:
                    await ch.run_turn('t-timeout', 'gpt-test', 'hello', lambda _: None, idle_timeout_s=0.05)
            self.assertIn('等待首字思考', str(ctx.exception))
            self.assertEqual([m for m, _ in calls], ['turn/start', 'turn/interrupt'])
            self.assertEqual(calls[1][1]['turnId'], 'turn-99')
            self.assertTrue(any(len(a) >= 3 and a[2] == 'codex_turn_timeout' for a, _kw in logged))
            self.assertNotIn('t-timeout', ch._events)
        finally:
            await ch.close()

    async def test_same_model_realtime_and_handin_own_separate_tracks_and_contracts(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'same_model.jsonl'
            log.write_text(
                json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't1'}}) + '\n'
                + json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '改一下逻辑'}]}}) + '\n',
                encoding='utf-8',
            )
            opened: list[tuple[str, str]] = []
            class _FakeCodex:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    tid = f'cdx-{len(opened) + 1}'
                    opened.append((tid, contract))
                    return tid
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None):
                    on_delta('SILENT')
                    return {'tid': tid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=Path(td) / 'nudge')
            eng.codex_channels['.codex'] = _FakeCodex()
            slot = companion.SessionSlot(session_id='sm-1', platform='Codex', title='SM', model='codex-beta', profile='.codex', record_path=str(log), cwd=td)
            eng.slots['sm-1'] = slot
            eng.session = {'id': 'sm-1', 'platform': 'Codex', 'title': 'SM', 'bound': True}
            companion.collector.tail_session('Codex', log, slot.tail)

            def _sm_snap(*_a, **_kw):
                ums = [UserMessage.from_text(f'U{i:03d}', m) for i, m in enumerate(slot.tail.user_messages, start=1)]
                evs = [SurgeEvent(seq=1, ts='10:00:00', kind='用户', handle='U001', turn_id='t1', u_num='U001', title='改一下逻辑')]
                if slot.tail.assistant_finals:
                    evs.append(SurgeEvent(seq=2, ts='10:00:05', kind='交卷', handle='f1', turn_id='t1', u_num='U001', title=slot.tail.assistant_finals[-1]))
                return NativeSnapshot(
                    platform='Codex', sig=('sm', len(evs)), env=EnvContext(cwd=td, model='codex-beta'),
                    events=evs, user_msgs=ums, turn_id='t1', u_num='U001', default_u_num='U001',
                )

            with mock.patch.object(eng, '_load_native_snapshot', side_effect=_sm_snap):
                slot.tail.in_progress = True
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                slot.tail.in_progress = False
                with log.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': '完成'}]}}) + '\n')
                companion.collector.tail_session('Codex', log, slot.tail)
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')

            self.assertEqual(len(opened), 2)
            self.assertEqual(opened[0][1], companion.OBSERVE_CONTRACT)
            self.assertEqual(opened[1][1], companion.HANDIN_OBSERVE_CONTRACT)
            rt_key = ('realtime', 'Codex', 'codex-beta')
            hi_key = ('handin', 'Codex', 'codex-beta')
            self.assertNotEqual(slot.route_tracks[rt_key].tid, slot.route_tracks[hi_key].tid)

            # Changing Codex.realtime resets ONLY Codex:realtime; Codex:handin stays warm
            with mock.patch.object(eng, '_codex_catalog', return_value=[
                {'id': 'codex-beta', 'name': 'Codex Beta', 'efforts': ['high']},
                {'id': 'codex-alpha', 'name': 'Codex Alpha', 'efforts': ['high']},
            ]):
                eng.handle_control({'task_routes': {'Codex': {'realtime': {'provider': 'Codex', 'model': 'codex-alpha', 'effort': 'high'}}}})
            self.assertNotIn(rt_key, slot.route_tracks)
            self.assertIn(hi_key, slot.route_tracks)

    async def test_realtime_and_handin_start_together_without_blocking_each_other(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log = td_p / 'dual.jsonl'
            log.write_text(
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>双轨齐跑实验</USER_REQUEST>'}, ensure_ascii=False) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'a.py', 'Target': 'x=1', 'Replacement': 'x=2'}}]}, ensure_ascii=False) + '\n'
                + json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            hi_entered = asyncio.Event()
            hi_release = asyncio.Event()
            opened: list[tuple[str, str]] = []
            turns: list[tuple[str, str, str]] = []

            class _DualAgy:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    kind = 'handin' if '破局搭档' in contract else 'realtime'
                    sid = f'{kind}-{len(opened) + 1}'
                    opened.append((sid, contract))
                    return sid

                async def run_turn(self, sid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    turns.append((sid, model, text))
                    if sid.startswith('handin-') and not hi_entered.is_set():
                        hi_entered.set()
                        await hi_release.wait()
                    on_delta('FOCUS: 双轨\nSILENT')
                    return {'sid': sid, 'ttft': 0.01, 'total': 0.02, 'usage': {}}

            fake = _DualAgy()
            eng = companion.CompanionEngine(lambda _: None, nudge_dir=td_p / 'nudge')
            eng.agy = fake
            eng._ensure_agy = lambda profile='default': asyncio.sleep(0, result=fake)
            slot = companion.SessionSlot(
                session_id='dual1', platform='AGY', title='Dual',
                model='model-beta-high', record_path=str(log), cwd=str(td_p),
            )
            eng.slots['dual1'] = slot
            eng.session = {'id': 'dual1', 'platform': 'AGY', 'bound': True, 'title': 'Dual'}
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            self.assertTrue(slot.tail.in_progress)

            # 1. Execution beat launches BOTH realtime and handin simultaneously on separate threads & contracts
            eng._spawn_observe(None, slot=slot, origin='main')
            rt_task = slot.obs_tasks['realtime']
            hi_task = slot.obs_tasks['handin']
            await hi_entered.wait()
            await rt_task
            # Handin is still blocked, but realtime already finished cleanly
            self.assertFalse(eng._mode_running(slot, 'realtime'))
            self.assertTrue(eng._mode_running(slot, 'handin'))
            self.assertEqual(len(opened), 2)
            self.assertTrue(any(c.startswith(surge_prompts.NANO_INSPECTOR_CORE) for _, c in opened))
            self.assertIn(companion.HANDIN_OBSERVE_CONTRACT, [c for _, c in opened])
            rt_turn = next(txt for sid, _, txt in turns if sid.startswith('realtime-'))
            hi_turn = next(txt for sid, _, txt in turns if sid.startswith('handin-'))
            self.assertIn(surge_prompts.REALTIME_NORTH_STAR, rt_turn)
            self.assertIn(surge_prompts.SECONDLOOK_NORTH_STAR, hi_turn)
            self.assertIn('【本次去向】主AI执行中轻拍（仅面向主AI，不输出 ---PHRASING---）', hi_turn)
            self.assertNotIn('无偏航再核质检', hi_turn)

            # 2. New execution delta runs realtime immediately without waiting for slow handin, and sets handin_mid_dirty
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'b.py', 'Target': 'y=1', 'Replacement': 'y=2'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'ok'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log, slot.tail)
            slot.last_stat = (log.stat().st_size, log.stat().st_mtime_ns)
            eng._spawn_observe(None, slot=slot, origin='main')
            await slot.obs_tasks['realtime']
            self.assertTrue(slot.handin_mid_dirty)
            self.assertEqual(len([1 for sid, _, _ in turns if sid.startswith('realtime-')]), 2)

            # 3. Main AI stops while in-flight execution handin is still running: releasing it MUST NOT clear handin_pending
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '完成交付。'}, ensure_ascii=False) + '\n')
            await eng.poll_tick()
            self.assertTrue(slot.handin_pending)
            pending_since = slot.handin_since
            hi_release.set()
            await hi_task
            self.assertTrue(slot.handin_pending)
            self.assertEqual(slot.handin_since, pending_since)
            self.assertEqual(slot.handin_done_sig, ('', -1, -1))

            # 4. Final forced handin runs cleanly after debounce and commits handin_done_sig
            import time
            slot.handin_since = time.monotonic() - companion.HANDIN_DEBOUNCE_S - 0.1
            await eng.poll_tick()
            await slot.obs_tasks['handin']
            self.assertFalse(slot.handin_pending)
            self.assertEqual(slot.handin_done_sig, ('agy-1', 1, 1))
            handin_turns = [txt for sid, _, txt in turns if sid.startswith('handin-')]
            self.assertEqual(len(handin_turns), 2)
            self.assertIn('【本次去向】主AI下一轮跨轮提醒（仅面向主AI，不输出 ---PHRASING---）', handin_turns[-1])
            self.assertNotIn('无偏航再核质检', handin_turns[-1])

            # 5. Without native snapshot, _build_observe_packet returns empty (no collector fallback)
            with mock.patch.object(eng, '_load_native_snapshot', return_value=None):
                fb_rt, _, _ = eng._build_observe_packet(
                    s=slot, cid='dual1', snap=None, mode='realtime', rotate=True,
                    turn_id='t-fb', facts=companion.collector.collect_facts(str(td_p), slot.tail),
                    active_ops=[], all_disc=[], new_disc=[],
                    editor_text=None, runtime_tail='', force_delta=True,
                    subagent_summary='',
                    track_surge_cursor=companion.surge_models.TrackCursor(),
                )
                self.assertEqual(fb_rt, '')

    def test_cross_track_hook_receipt_and_in_screen_opinions(self) -> None:
        from agy_native import _parse_system_message

        ev, _ = _parse_system_message(
            {
                'source': 'SYSTEM_SDK',
                'content': (
                    '[SecondLook 轻拍肩提醒]\n'
                    '[rt112233 | 实时轨 | 轻提示]\n要点：循环内重复读盘\n一手依据：a.py:12\n\n'
                    '[update:rt112233 → reply:hi445566 | 交卷轨 | 高危核查]\n要点：修复方案偏离用户原目标且遗漏真实入口验证\n\n'
                    '[old77889 | 轻提示]\n要点：无标签存量提醒'
                ),
            },
            'step#120', '10:05:00', 1200.0, 't1', 'U002', 120,
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev.kind, '回执')
        self.assertEqual(ev.detail, '')
        self.assertEqual(ev.receipt_ids, ('rt112233', 'hi445566', 'old77889'))
        self.assertIn('[实时轨] 卡 rt112233：循环内重复读盘', ev.title)
        self.assertIn('[交卷轨] 卡 hi445566：修复方案偏离用户原目标且遗漏真实入口验证', ev.title)
        self.assertIn('卡 old77889：无标签存量提醒', ev.title)

        ops = [
            {'opinion_id': 'rt1', 'kind': 'opinion', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'normal', 'stance': 'aligned', 'summary': '实时卡', 'nudge_status': {'phase': 'sent'}},
            {'opinion_id': 'hi1', 'kind': 'opinion', 'ref_id': 'rt1', 'audience': 'user', 'source_track': 'handin', 'priority': 'risk', 'stance': 'aligned', 'summary': '交卷跟进', 'nudge_queued': True},
            {'opinion_id': 'd1', 'kind': 'deny', 'ref_id': 'rt1', 'source_track': 'realtime', 'reason': 'resolved'},
        ]
        pkt_rt, _ = compile_beat(
            'realtime', [], EnvContext(platform='AGY'), [UserMessage.from_text('U002', 'go')], 'NS',
            TrackCursor(), True, 't1', 'U002', active_opinions=ops, start_label='U002',
        )
        self.assertIn('[deny by 实时轨 id:d1 reason:resolved] rt1 [实时轨] (ai/normal/aligned | 投递:sent): 实时卡', pkt_rt.text)
        self.assertIn('[update:rt1 → reply:hi1] [交卷轨] (user/risk/aligned | 投递:pending): 交卷跟进', pkt_rt.text)
        self.assertNotIn('【另一轨参考（只读）】', pkt_rt.text)
        self.assertIn('以主 AI 实际改盘、命令输出或最终交付为准', pkt_rt.text)

    def test_audit_regressions_agy_media_codex_order_raw_spill_rehash_runtime_tail_bad_db(self) -> None:
        import base64
        import io
        import os
        import re as _re
        import surge_models
        from codex_native import load_native_snapshot as load_codex_snap

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp_dir = root / 'spill'

            # 1. AGY USER_INPUT media + oversized text structured separation
            img_p = root / 'agy_shot.png'
            img_p.write_bytes(b'\x89PNG\r\n\x1a\nAGYSHOT')
            long_agy = 'AGY头部\n' + ('日志行\n' * 500) + 'AGY尾部标记'
            agy_src = AgyNativeSource(
                [{
                    'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1,
                    'created_at': '2026-12-27T10:00:00Z',
                    'content': f'<USER_REQUEST>{long_agy}</USER_REQUEST>',
                    'media': [{'mime_type': 'image/png', 'uri': 'file:///' + str(img_p).replace('\\', '/'), 'name': 'agy_shot.png'}],
                }],
                session_id='agy-media-1', workspace_root=root,
            )
            _, a_evs, a_ums, _, _ = agy_src.snapshot_at_line(0, start_u_num=1)
            self.assertEqual(len(a_ums), 1)
            self.assertEqual(len(a_ums[0].media_tags), 1)
            self.assertIn('read_media_file', a_evs[0].title)
            self.assertIn('read_text_file', a_evs[0].title)
            m_sp = _re.search(r'已落盘：([^\s，\]]+\.txt)', a_evs[0].title)
            self.assertIsNotNone(m_sp)
            self.assertIn('AGY尾部标记', Path(m_sp.group(1)).read_text(encoding='utf-8'))

            # 2. Codex interleaved text -> image -> text -> image preserves exact order + bad sqlite skipped with warning
            with mock.patch.object(Path, 'home', return_value=root):
                good_dir = root / '.codex-good'
                bad_dir = root / '.codex-bad'
                good_dir.mkdir()
                bad_dir.mkdir()
                (bad_dir / 'thread_history_1.sqlite').write_bytes(b'not a sqlite db')
                d1 = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nONE').decode('ascii')
                d2 = 'data:image/png;base64,' + base64.b64encode(b'\x89PNG\r\n\x1a\nTWO').decode('ascii')
                db_g = good_dir / 'thread_history_1.sqlite'
                with sqlite3.connect(db_g) as con:
                    con.execute('CREATE TABLE thread_turns (thread_id, turn_id, rollout_ordinal, status, error_json, started_at, completed_at, duration_ms)')
                    con.execute('CREATE TABLE thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json, started_at_ms, completed_at_ms)')
                    con.execute('INSERT INTO thread_turns VALUES ("ord-1", "t1", 1, "completed", NULL, 1000, 2000, 1000)')
                    con.execute(
                        'INSERT INTO thread_items VALUES ("ord-1", "t1", "i1", 1, 1000, "userMessage", ?, 1000, 1100)',
                        (json.dumps({'content': [
                            {'type': 'text', 'text': '说明甲'},
                            {'type': 'image', 'url': d1},
                            {'type': 'text', 'text': '说明乙'},
                            {'type': 'image', 'url': d2},
                        ]}, ensure_ascii=False),),
                    )
                con.close()
                stderr_buf = io.StringIO()
                with mock.patch.object(sys, 'stderr', stderr_buf):
                    snap_g = load_codex_snap(cid='ord-1', profile='.codex-bad', fallback_profiles=('.codex-good',))
                self.assertIsNotNone(snap_g)
                err_txt = stderr_buf.getvalue()
                self.assertIn('skip profile .codex-bad', err_txt)
                self.assertIn('fallback profile .codex-good', err_txt)
                title_ord = snap_g.events[0].title
                p_a = title_ord.index('说明甲')
                p_i1 = title_ord.index('[附图:', p_a)
                p_b = title_ord.index('说明乙', p_i1)
                p_i2 = title_ord.index('[附图:', p_b)
                self.assertTrue(p_a < p_i1 < p_b < p_i2)

            # 3. extract_key_result_line (exit_code=0) spills FULL raw output verbatim (preserving blank lines & indentation)
            raw_cmd_out = 'Command output:\n  indented_head\n\n' + ('噪声详情行-RAW-KEEP-\n' * 160) + '\nTAIL_SENTINEL_XYZ\nRan 3 tests in 0.2s\n'
            res_line = surge_models.extract_key_result_line(raw_cmd_out, exit_code=0)
            self.assertIn('Ran 3 tests', res_line)
            m_cmd = _re.search(r'已落盘：([^\s，\]]+\.txt)', res_line)
            self.assertIsNotNone(m_cmd)
            spilled_cmd = Path(m_cmd.group(1)).read_text(encoding='utf-8')
            self.assertIn('  indented_head\n\n', spilled_cmd)
            self.assertIn('RAW-KEEP-', spilled_cmd)
            self.assertIn('TAIL_SENTINEL_XYZ', spilled_cmd)

            # 4. register_image_ref recomputes sha12 when cache hits but snapshot file is missing, AND rejects non-image files
            mut_img = root / 'mut.png'
            mut_img.write_bytes(b'\x89PNG\r\n\x1a\nAAAA1111')
            info1 = surge_models.register_image_ref(str(mut_img), spill_dir=sp_dir)
            self.assertIsNotNone(info1)
            st1 = mut_img.stat()
            Path(info1['path']).unlink()
            mut_img.write_bytes(b'\x89PNG\r\n\x1a\nBBBB2222')
            os.utime(mut_img, ns=(st1.st_atime_ns, st1.st_mtime_ns))
            info2 = surge_models.register_image_ref(str(mut_img), spill_dir=sp_dir)
            self.assertIsNotNone(info2)
            self.assertNotEqual(info1['sha12'], info2['sha12'])
            self.assertEqual(Path(info2['path']).read_bytes(), b'\x89PNG\r\n\x1a\nBBBB2222')

            fake_img = root / 'secret.env'
            fake_img.write_text('API_KEY=not-an-image\n', encoding='utf-8')
            self.assertIsNone(surge_models.register_image_ref(str(fake_img), spill_dir=sp_dir))
            self.assertEqual(list(sp_dir.glob('*.env')), [])

            # 5. compile_beat does NOT drop runtime_tail on empty delta
            cur = TrackCursor()
            um = [UserMessage.from_text('U001', '问')]
            env_c = EnvContext(platform='AGY')
            _, st_init = compile_beat('consult', [], env_c, um, 'NS', cur, True, 't1', 'U001')
            cur.commit(st_init)
            pkt_rt_note, _ = compile_beat(
                'consult', [], env_c, um, 'NS', cur, False, 't1', 'U001',
                runtime_tail='【注：当前会话暂无可读原生记录】', allow_empty_delta=True,
            )
            self.assertIn('暂无可读原生记录', pkt_rt_note.text)

            # 6. Streaming chunked response hides internal ---PHRASING--- delimiter while emitting normal body
            rep = '这是正常回答正文。\n\n依据说明。\n---PHRASING---\n发给主AI的第一人称措辞。'
            sp = companion.StreamParser()
            streamed = ''.join(sp.feed(rep[i:i + 5]) for i in range(0, len(rep), 5))
            tail_s, pr_s = sp.finish()
            visible = streamed + tail_s
            self.assertIn('这是正常回答正文', visible)
            self.assertNotIn('---PHRASING---', visible)
            self.assertIn('发给主AI的第一人称措辞', pr_s.draft_phrasing)

    def test_rhythm_consecutive_errors_survive_readonly_and_hints_trigger(self) -> None:
        evs = [
            SurgeEvent(seq=1, ts='10:00:00', kind='命令', handle='h1', turn_id='t1', u_num='U001', title='pytest', exit_code=1, is_error=True),
            SurgeEvent(seq=2, ts='10:00:05', kind='摸底', handle='h2', turn_id='t1', u_num='U001', title='read a.py', exit_code=0),
            SurgeEvent(seq=3, ts='10:00:10', kind='命令', handle='h3', turn_id='t1', u_num='U001', title='pytest', exit_code=1, is_error=True),
        ]
        r = surge_compiler._compute_rhythm(evs, 'U001')
        self.assertEqual(r.consec_errors, 2)
        self.assertEqual(r.total_errors, 2)
        txt = r.render()
        self.assertIn('连续失败 2', txt)
        self.assertIn('反查提示', txt)
        self.assertNotIn('累计失败', txt)

        evs_after_ok = evs + [
            SurgeEvent(seq=4, ts='10:00:15', kind='命令', handle='h4', turn_id='t1', u_num='U001', title='pytest', exit_code=0),
        ]
        r2 = surge_compiler._compute_rhythm(evs_after_ok, 'U001')
        self.assertEqual(r2.consec_errors, 0)
        self.assertEqual(r2.total_errors, 2)
        txt2 = r2.render()
        self.assertIn('累计失败 2', txt2)
        self.assertNotIn('反查提示', txt2)

        evs_cmp = [
            SurgeEvent(seq=1, ts='10:00:00', kind='失忆', handle='c1', turn_id='t1', u_num='U001', title='CHECKPOINT'),
        ]
        r3 = surge_compiler._compute_rhythm(evs_cmp, 'U001')
        self.assertEqual(r3.compaction_count, 1)
        self.assertIn('核对提示', r3.render())

    def test_group_d_handin_strips_exec_expands_rt_and_isolates_turn(self) -> None:
        import surge_prompts
        self.assertIn('破局搭档', surge_prompts.HANDIN_CONTRACT)
        self.assertIn('local_peek_sessions', surge_prompts.HANDIN_CONTRACT)
        self.assertIn('git_log', surge_prompts.HANDIN_CONTRACT)
        self.assertIn('search_web', surge_prompts.HANDIN_CONTRACT)
        self.assertIn('web_search', surge_prompts.HANDIN_CONTRACT)
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'SECONDLOOK_SPILL_DIR': td}):
                evs = [
                    SurgeEvent(seq=1, ts='10:00:00', ts_ms=1000, kind='用户', handle='U001', turn_id='t2', u_num='U002', title='帮我收尾'),
                    SurgeEvent(seq=2, ts='10:00:02', ts_ms=2000, kind='想', handle='th1', turn_id='t2', u_num='U002', title='先考虑重写状态机'),
                    SurgeEvent(seq=3, ts='10:00:03', ts_ms=3000, kind='命令', handle='c1', turn_id='t2', u_num='U002', title='pytest -q', detail='[附图: media_123.png]'),
                    SurgeEvent(seq=4, ts='10:00:04', ts_ms=4000, kind='改盘', handle='e1', turn_id='t2', u_num='U002', title='edit a.py'),
                    SurgeEvent(seq=5, ts='10:00:06', ts_ms=6000, kind='交卷', handle='f1', turn_id='t2', u_num='U002', title='已完成修改'),
                ]
                ops = [
                    {'opinion_id': 'rt-live', 'source_track': 'realtime', 'turn_id': 't2', 'audience': 'ai', 'priority': 'risk', 'stance': 'diverge', 'summary': '漏了空分支', 'body': '一手证据：foo.py L12', 'updated_at': 5.0},
                    {'opinion_id': 'rt-old', 'source_track': 'realtime', 'turn_id': 't2', 'audience': 'ai', 'priority': 'normal', 'stance': 'aligned', 'summary': '旧误判', 'body': '不应该展开的正文', 'updated_at': 4.5},
                    {'opinion_id': 'd-rt', 'kind': 'deny', 'ref_id': 'rt-old', 'source_track': 'realtime', 'reason': '已复核'},
                    {'opinion_id': 'hi-cur', 'source_track': 'handin', 'turn_id': 't2', 'audience': 'user', 'priority': 'normal', 'stance': 'diverge', 'summary': '本轮未结案方向'},
                    {'opinion_id': 'hi-prev', 'source_track': 'handin', 'turn_id': 't1', 'audience': 'user', 'priority': 'normal', 'stance': 'diverge', 'summary': '跨轮旧交卷卡'},
                ]
                ums = [UserMessage.from_text('U002', '帮我收尾')]
                pkt, _ = surge_compiler.compile_beat(
                    mode='handin', events=evs, env=EnvContext(cwd=td, model='codex-beta'),
                    user_messages=ums, project_north_star='PNS', cursor=TrackCursor(),
                    rotate=True, cur_turn_id='t2', cur_u_num='U002', active_opinions=ops,
                )
                txt = pkt.text
                self.assertIn('【本轮交卷轨提醒】', txt)
                self.assertIn('本轮未结案方向', txt)
                self.assertNotIn('跨轮旧交卷卡', txt)
                self.assertIn('[脑内考虑(未必落定)', txt)
                self.assertIn('【实时轨一手依据原文】', txt)
                self.assertIn('一手证据：foo.py L12', txt)
                self.assertNotIn('不应该展开的正文', txt)
                self.assertIn('[附图引用] [附图: media_123.png]', txt)
                self.assertNotIn('pytest -q', txt)
                self.assertNotIn('edit a.py', txt)
                self.assertNotIn('【本轮节奏】', txt)
                self.assertIn('已移除全部 2 步底层执行步骤', txt)
                # Spill file must exist with raw execution steps
                spills = list(Path(td).glob('handin_surge_*.txt'))
                self.assertEqual(len(spills), 1)
                self.assertIn('pytest -q', spills[0].read_text(encoding='utf-8'))

                # Realtime track must remain completely untouched
                rt_pkt, _ = surge_compiler.compile_beat(
                    mode='realtime', events=evs, env=EnvContext(cwd=td, model='codex-beta'),
                    user_messages=ums, project_north_star='PNS', cursor=TrackCursor(),
                    rotate=True, cur_turn_id='t2', cur_u_num='U002', active_opinions=ops,
                )
                self.assertIn('【原生时间涌动链', rt_pkt.text)
                self.assertIn('【本轮节奏】', rt_pkt.text)
                self.assertIn('pytest -q', rt_pkt.text)

    def test_agy_rollback_pruning_and_collector_tail_rebuild(self) -> None:
        import tempfile
        from agy_native import AgyNativeSource, extract_turn_anchors, prune_agy_rollback_rows
        import collector
        from surge_models import detect_branch_rollback

        # 1) lt rollback, eq immediate-rewrite rollback, rollback to step 0, double rollback
        rows = [
            {'step_index': 0, 'type': 'USER_INPUT', 'created_at': 't0', 'content': '<USER_REQUEST>U1</USER_REQUEST>'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': 't1', 'content': 'A1'},
            {'step_index': 2, 'type': 'USER_INPUT', 'created_at': 't2', 'content': '<USER_REQUEST>OLD2</USER_REQUEST>'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'created_at': 't3', 'content': 'OLD_A2'},
            # lt rollback to step 2
            {'step_index': 2, 'type': 'USER_INPUT', 'created_at': 't2b', 'content': '<USER_REQUEST>NEW2</USER_REQUEST>'},
            # eq immediate-rewrite rollback at step 2
            {'step_index': 2, 'type': 'USER_INPUT', 'created_at': 't2c', 'content': '<USER_REQUEST>NEW2_FINAL</USER_REQUEST>'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'created_at': 't3c', 'content': 'NEW_A2'},
        ]
        pruned, rb_cnt = prune_agy_rollback_rows(rows)
        self.assertEqual(rb_cnt, 2)
        self.assertEqual([r['step_index'] for r in pruned], [0, 1, 2, 3])
        self.assertIn('NEW2_FINAL', pruned[2]['content'])
        self.assertNotIn('OLD2', str(pruned))
        anchors = extract_turn_anchors(pruned)
        self.assertEqual(len(anchors), 2)
        self.assertEqual([a[0] for a in anchors], ['agy-1', 'agy-2'])

        # Rollback back to step 0
        pruned0, rb0 = prune_agy_rollback_rows(rows + [
            {'step_index': 0, 'type': 'USER_INPUT', 'created_at': 't0_new', 'content': '<USER_REQUEST>REWRITE_ROOT</USER_REQUEST>'},
        ])
        self.assertEqual(rb0, 3)
        self.assertEqual(len(pruned0), 1)
        self.assertIn('REWRITE_ROOT', pruned0[0]['content'])

        # Legacy rows without step_index stay untouched
        legacy = [
            {'type': 'USER_INPUT', 'content': '<USER_REQUEST>L1</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'content': 'LA1'},
        ]
        lp, lrb = prune_agy_rollback_rows(legacy)
        self.assertEqual((len(lp), lrb), (2, 0))

        # AgyNativeSource defaults to prune_rollbacks=True
        src = AgyNativeSource(rows, session_id='rb-src')
        self.assertEqual(src.rollback_count, 2)
        self.assertEqual(len(src.objs), 4)

        # detect_branch_rollback distinguishes normal append vs rewrite at same turn_id
        a1 = extract_turn_anchors(rows[:4])
        a2 = extract_turn_anchors(pruned)
        self.assertEqual(detect_branch_rollback(a1, a2), (True, 1))
        self.assertEqual(detect_branch_rollback(a1[:1], a2), (False, 1))

        # 2) collector.tail_session: initial attach prunes without bumping rollback_epoch; mid-session rollback bumps it
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'transcript.jsonl'
            p.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows[:4]) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', p, st)
            self.assertEqual(st.rollback_epoch, 0)
            self.assertEqual(st.user_messages, ['U1', 'OLD2'])
            self.assertEqual(st.turn_id, 'agy-2')

            with p.open('a', encoding='utf-8') as f:
                for r in rows[4:]:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', p, st)
            self.assertEqual(st.rollback_epoch, 1)
            self.assertEqual(st.user_messages, ['U1', 'NEW2_FINAL'])
            self.assertEqual(st.turn_id, 'agy-2')

            # Initial attach on file that already contains rollbacks prunes silently with rollback_epoch==0
            st_fresh = collector.TailState()
            collector.tail_session('AGY', p, st_fresh)
            self.assertEqual(st_fresh.rollback_epoch, 0)
            self.assertEqual(st_fresh.user_messages, ['U1', 'NEW2_FINAL'])

            # 3) Codex file truncation triggers clean rebuild & bumps rollback_epoch
            cp = Path(td) / 'codex.jsonl'
            c_rows = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'C1'}]}},
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'C2'}]}},
            ]
            cp.write_text('\n'.join(json.dumps(r) for r in c_rows) + '\n', encoding='utf-8')
            cst = collector.TailState()
            collector.tail_session('Codex', cp, cst)
            self.assertEqual(cst.user_messages, ['C1', 'C2'])
            cp.write_text(json.dumps(c_rows[0]) + '\n', encoding='utf-8')
            collector.tail_session('Codex', cp, cst)
            self.assertEqual(cst.rollback_epoch, 1)
            self.assertEqual(cst.user_messages, ['C1'])

    def test_draft_compile_beat_cuts_tool_logs_and_isolates_ai_cards(self) -> None:
        env = EnvContext(platform='agy', session_id='dr-iso')
        u_msgs = [UserMessage.from_text('U001', '帮我想想更简单的方案')]
        evs = [
            SurgeEvent(1, '10:00:00', '用户', 'step#1', 't1', 'U001', '帮我想想更简单的方案'),
            SurgeEvent(2, '10:00:01', '想', 'step#2', 't1', 'U001', '我准备大改整个框架'),
            SurgeEvent(3, '10:00:02', '摸底', 'step#3', 't1', 'U001', 'read_file huge.py', detail='已落盘: C:/spill/a.txt', is_readonly=True, readonly_path='huge.py'),
            SurgeEvent(4, '10:00:03', '改盘', 'step#4', 't1', 'U001', 'edit_file core.py', detail='+x=1'),
            SurgeEvent(5, '10:00:04', '命令', 'step#5', 't1', 'U001', 'pytest -q', detail='passed'),
            SurgeEvent(6, '10:00:05', 'MCP', 'step#6', 't1', 'U001', 'serena find_symbol', detail='foo'),
            SurgeEvent(7, '10:00:06', '回复', 'step#7', 't1', 'U001', '我打算先搭三层抽象'),
        ]
        active_ops = [
            {'opinion_id': 'op-rt-1', 'origin': 'main', 'source_track': 'realtime', 'audience': 'ai', 'turn_id': 't1', 'priority': 'risk', 'summary': '实时内部纠偏'},
            {'opinion_id': 'op-hi-1', 'origin': 'main', 'source_track': 'handin', 'audience': 'ai', 'turn_id': 't1', 'priority': 'normal', 'summary': '交卷内部建议'},
            {'opinion_id': 'op-dr-1', 'origin': 'draft', 'source_track': 'draft', 'audience': 'user', 'turn_id': 't1', 'priority': 'normal', 'summary': '思路在屏卡片'},
        ]
        pkt, staged = compile_beat(
            mode='draft', events=evs, env=env, user_messages=u_msgs,
            project_north_star='少返工', cursor=TrackCursor(), rotate=True,
            cur_turn_id='t1', cur_u_num='U001', active_opinions=active_ops,
            runtime_tail='【本次去向】面向用户', allow_empty_delta=True,
        )
        # Tool logs, spill hints, rhythm header, and AI-only cards are all completely absent
        for forbidden in (' 摸底 ', ' 改盘 ', ' 命令 ', ' MCP ', '已落盘', '【本轮节奏】', '实时内部纠偏', '交卷内部建议', 'huge.py', 'pytest -q', 'serena find_symbol'):
            self.assertNotIn(forbidden, pkt.text)
        # Thinking, reply, user message, and draft's own card stay present
        self.assertIn('[主AI思考 ', pkt.text)
        self.assertIn('我准备大改整个框架', pkt.text)
        self.assertIn('我打算先搭三层抽象', pkt.text)
        self.assertIn('【本轮思路建议（你在屏的卡片）】', pkt.text)
        self.assertIn('思路在屏卡片', pkt.text)

        # Pure tool-only delta beat with stale un-submitted draft text yields empty packet
        cur = TrackCursor()
        cur.commit(staged)
        tool_only_evs = evs + [
            SurgeEvent(8, '10:00:08', '摸底', 'step#8', 't1', 'U001', 'read_file next.py', is_readonly=True, readonly_path='next.py'),
            SurgeEvent(9, '10:00:09', '命令', 'step#9', 't1', 'U001', 'git status'),
        ]
        pkt_empty, _ = compile_beat(
            mode='draft', events=tool_only_evs, env=env, user_messages=u_msgs,
            project_north_star='少返工', cursor=cur, rotate=False,
            cur_turn_id='t1', cur_u_num='U001', active_opinions=active_ops,
            editor_text='旧草稿留在输入框里', runtime_tail='【本次去向】面向用户',
            allow_empty_delta=True, force_emit=False,
        )
        self.assertEqual(pkt_empty.text, '')

    def test_pwsh_7_chaining_encoded_command_and_uncommitted_cursor_guard(self) -> None:
        import base64

        def _enc(s: str) -> str:
            return base64.b64encode(s.encode('utf-16-le')).decode('ascii')

        # 1. PowerShell 7 `&&` prefix & read-only chain
        self.assertEqual(classify_command(r'cd d:\repo && git status && git diff'), (True, False, ()))
        # 2. Chained write is NOT read-only
        ro_w, _hr_w, _tags_w = classify_command(
            'git status && python -c "from pathlib import Path; Path(\'x\').write_text(\'y\')"'
        )
        self.assertFalse(ro_w)
        # 3. Chained high-risk is caught
        ro_p, hr_p, tags_p = classify_command('ls && git push origin main')
        self.assertFalse(ro_p)
        self.assertTrue(hr_p and 'Git强操作' in tags_p)
        # 3b. Trailing Windows backslash inside double quotes must NOT swallow closing quote
        ro_bs, _hr_bs, _tags_bs = classify_command(
            r'rg "foo" "D:\bar\" && python -c "from pathlib import Path; Path(\'x\').write_text(\'y\')"'
        )
        self.assertFalse(ro_bs)
        # 3c. Chained outer command containing pwsh -EncodedCommand must still decode & flag high-risk
        ro_ch_enc, hr_ch_enc, tags_ch_enc = classify_command(
            f'echo ok && pwsh -NoProfile -EncodedCommand {_enc("Remove-Item -Recurse -Force tmp")}'
        )
        self.assertFalse(ro_ch_enc)
        self.assertTrue(hr_ch_enc and '删除/移动' in tags_ch_enc)
        # 4. Plaintext pwsh -Command wrapper
        self.assertEqual(classify_command('pwsh -NoProfile -Command "rg foo core/"'), (True, False, ()))
        ro_pw, hr_pw, tags_pw = classify_command(
            'pwsh -NoProfile -Command "python -c `"from pathlib import Path; Path(\'a\').write_text(\'b\')`""'
        )
        self.assertFalse(ro_pw)
        self.assertTrue(hr_pw and any('Python写/删' in t for t in tags_pw))
        # 5. Encoded pwsh -EncodedCommand wrapper
        self.assertEqual(
            classify_command(f'pwsh -NoProfile -EncodedCommand {_enc("rg foo core/")}'),
            (True, False, ()),
        )
        ro_rm, hr_rm, tags_rm = classify_command(
            f'pwsh -NoProfile -EncodedCommand {_enc("Remove-Item -Recurse -Force tmp")}'
        )
        self.assertFalse(ro_rm)
        self.assertTrue(hr_rm and '删除/移动' in tags_rm)
        ro_sh, hr_sh, tags_sh = classify_command(
            f'pwsh -NoProfile -EncodedCommand {_enc("deploy_v2.ps1 -Action ship")}'
        )
        self.assertFalse(ro_sh)
        self.assertTrue(hr_sh and '部署发布' in tags_sh)
        # 6. DuckDB readonly & deploy_v2 -Action ship
        self.assertEqual(classify_command('duckdb -readonly logs.db "SELECT 1"'), (True, False, ()))
        ro_ds, hr_ds, tags_ds = classify_command('deploy_v2.ps1 -Action ship')
        self.assertFalse(ro_ds)
        self.assertTrue(hr_ds and '部署发布' in tags_ds)

        # 7. Uncommitted cursor guard (last_seq == 0 with rotate=False MUST NOT replay prior turns)
        env = EnvContext(platform='agy', session_id='cur-guard')
        u_msgs = [
            UserMessage.from_text('U001', '第一轮历史任务'),
            UserMessage.from_text('U002', '第二轮当前任务'),
        ]
        evs = [
            SurgeEvent(i, f'10:00:{i:02d}', '摸底', f'step#{i}', 't1', 'U001', f'old_hist_{i}.py', is_readonly=True, readonly_path=f'old_hist_{i}.py')
            for i in range(1, 21)
        ] + [
            SurgeEvent(21, '10:01:00', '用户', 'step#21', 't2', 'U002', '第二轮当前任务'),
            SurgeEvent(22, '10:01:01', '想', 'step#22', 't2', 'U002', '正在核对第二轮'),
        ]
        pkt, _ = compile_beat(
            'realtime', evs, env, u_msgs, 'NS',
            TrackCursor(), False, 't2', 'U002',
        )
        self.assertEqual(pkt.events_in_packet, 2)
        self.assertNotIn('old_hist_1.py', pkt.text)
        self.assertNotIn('old_hist_20.py', pkt.text)
        self.assertIn('正在核对第二轮', pkt.text)

    def test_polish_mode_strips_tools_rhythm_and_opinions_and_keeps_full_draft(self) -> None:
        env = EnvContext(platform='agy', session_id='pol-1')
        u_msgs = [
            UserMessage.from_text('U001', '第一轮旧需求_OLD_USER_SENTINEL'),
            UserMessage.from_text('U002', '帮我把步骤一做了'),
        ]
        evs = [
            SurgeEvent(1, '09:59:00', '用户', 'step#1', 't0', 'U001', '第一轮旧需求_OLD_USER_SENTINEL'),
            SurgeEvent(2, '09:59:10', '交卷', 'step#2', 't0', 'U001', '第一轮旧回复_OLD_AI_SENTINEL'),
            SurgeEvent(3, '10:00:00', '用户', 'step#3', 't1', 'U002', '帮我把步骤一做了'),
            SurgeEvent(4, '10:00:01', '想', 'step#4', 't1', 'U002', 'INTERNAL_THINKING_SHOULD_NOT_APPEAR'),
            SurgeEvent(5, '10:00:02', '命令', 'step#5', 't1', 'U002', 'pytest -q', detail='SECRET_TOOL_LOG_LINE'),
            SurgeEvent(6, '10:00:03', '改码', 'step#6', 't1', 'U002', 'core/foo.py', detail='SECRET_DIFF_BODY'),
            SurgeEvent(7, '10:00:04', '交卷', 'step#7', 't1', 'U002', '已改完步骤一，等待确认是否继续。'),
        ]
        cur = TrackCursor()
        ops = [{'opinion_id': 'op-ai', 'audience': 'ai', 'source_track': 'realtime', 'priority': 'risk', 'stance': 'aligned', 'summary': '内部纠偏卡不应进润色'}]
        # 1. Contract exists, forbids tools, forbids skipping, and isolates prior drafts
        contract = get_contract('polish')
        self.assertIn('严禁调用任何工具', contract)
        self.assertIn('严禁跳过', contract)
        self.assertIn('---PHRASING---', contract)
        self.assertIn('严禁带回之前润色过的旧草稿', contract)
        self.assertNotIn('仅输出单行：CLEAR', contract)
        # 2. First beat keeps ONLY project north star + last user + last AI reply + full draft
        pkt, st = compile_beat(
            'polish', evs, env, u_msgs, 'NS', cur, True, 't1', 'U002',
            active_opinions=ops, recent_discussions=[{'role': 'user', 'content': 'DISC_SHOULD_NOT_APPEAR'}],
            editor_text='你现在就收口吧',
            runtime_tail='RUNTIME_TAIL_SHOULD_NOT_APPEAR', subagent_summary='SUBAGENT_SHOULD_NOT_APPEAR',
        )
        cur.commit(st)
        self.assertIn('【项目北极星】', pkt.text)
        self.assertIn('【上一轮用户输入】', pkt.text)
        self.assertIn('帮我把步骤一做了', pkt.text)
        self.assertIn('【上一轮主AI回复】', pkt.text)
        self.assertIn('已改完步骤一，等待确认是否继续。', pkt.text)
        self.assertIn('【用户当前输入框完整原稿】', pkt.text)
        self.assertIn('你现在就收口吧', pkt.text)
        for forbidden in (
            'OLD_USER_SENTINEL', 'OLD_AI_SENTINEL', 'INTERNAL_THINKING_SHOULD_NOT_APPEAR',
            '[主AI思考', 'SECRET_TOOL_LOG_LINE', 'SECRET_DIFF_BODY',
            '【原生环境脉络】', '【历史讨论】', 'DISC_SHOULD_NOT_APPEAR',
            '【在屏提醒】', '内部纠偏卡不应进润色', '【另想自己的北极星】',
            '【本轮节奏】', '【截至本轮全部用户原话', 'RUNTIME_TAIL_SHOULD_NOT_APPEAR',
            'SUBAGENT_SHOULD_NOT_APPEAR', 'read_text_file',
        ):
            self.assertNotIn(forbidden, pkt.text)
        # 3. Second call (rotate=False) stays fully self-contained with the new draft
        pkt2, _ = compile_beat(
            'polish', evs, env, u_msgs, 'NS', cur, False, 't1', 'U002',
            editor_text='那选B',
        )
        self.assertIn('【上一轮用户输入】', pkt2.text)
        self.assertIn('【上一轮主AI回复】', pkt2.text)
        self.assertIn('【用户当前输入框完整原稿】', pkt2.text)
        self.assertIn('那选B', pkt2.text)
        self.assertNotIn('OLD_USER_SENTINEL', pkt2.text)
        self.assertNotIn('你现在就收口吧', pkt2.text)
        # 4. Empty draft returns empty packet
        pkt_empty, _ = compile_beat('polish', evs, env, u_msgs, 'NS', cur, False, 't1', 'U002', editor_text='   ')
        self.assertEqual(pkt_empty.text, '')

    def test_warm_thread_incremental_new_turns_and_rollback_resync(self) -> None:
        env = EnvContext(platform='agy', cwd='D:/demo')
        base_msgs = [UserMessage.from_text(f'U{i:03d}', f'历史原话-{i}-' + '长中文内容' * 40) for i in range(1, 51)]
        evs = [SurgeEvent(1, '10:00:00', '用户', 'U050', 't50', 'U050', '历史最后一步', pull_ref='step#1')]
        cur = TrackCursor()

        p0, st0 = compile_beat('realtime', evs, env, base_msgs, '目标V1', cur, True, 't50', 'U050')
        cur.commit(st0)
        self.assertTrue(p0.need_full_tail)
        total_bytes = len(p0.text.encode('utf-8'))

        # 10 consecutive new user turns on warm thread + late answer appended to U050 on turn 51
        msgs = list(base_msgs)
        msgs[-1] = msgs[-1].append_text('[拍板选择答复: 方案 → A2: 增量]')
        for step in range(1, 11):
            idx = 50 + step
            u_lbl = f'U{idx:03d}'
            msgs.append(UserMessage.from_text(u_lbl, f'新轮需求-{idx}'))
            evs.append(SurgeEvent(1 + step, f'10:01:{step:02d}', '用户', u_lbl, f't{idx}', u_lbl, f'新轮需求-{idx}', pull_ref=f'step#{1 + step}'))
            pk, stk = compile_beat('realtime', evs, env, msgs, '目标V1', cur, False, f't{idx}', u_lbl)
            cur.commit(stk)
            self.assertFalse(pk.need_full_tail)
            self.assertIn('【本轮新增用户原话', pk.text)
            self.assertIn(f'新轮需求-{idx}', pk.text)
            self.assertNotIn('历史原话-1-', pk.text)
            if step == 1:
                self.assertIn('【上轮补充（追加至 U050）】', pk.text)
                self.assertIn('[拍板选择答复: 方案 → A2: 增量]', pk.text)
            else:
                self.assertNotIn(f'新轮需求-{idx - 1}', pk.text)
            total_bytes += len(pk.text.encode('utf-8'))
        self.assertLess(total_bytes, 180 * 1024)

        # Rollback (user_messages shrinks): forces clean full tail re-anchor without rolled-back turns
        rolled = msgs[:45]
        p_rb, _st_rb = compile_beat('realtime', evs[:1], env, rolled, '目标V1', cur, False, 't45', 'U045')
        self.assertTrue(p_rb.need_full_tail)
        self.assertIn('历史原话-45-', p_rb.text)
        self.assertNotIn('新轮需求-60', p_rb.text)


if __name__ == '__main__':
    unittest.main()
