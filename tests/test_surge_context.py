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
_ORIG_LOG_ENV = os.environ.get('SECONDLOOK_LOG_DIR')
os.environ['SECONDLOOK_LOG_DIR'] = _TEST_LOG_DIR.name


def _cleanup_test_log_dir() -> None:
    if _ORIG_LOG_ENV is None:
        os.environ.pop('SECONDLOOK_LOG_DIR', None)
    else:
        os.environ['SECONDLOOK_LOG_DIR'] = _ORIG_LOG_ENV
    _TEST_LOG_DIR.cleanup()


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
    SurgeEvent,
    TrackCursor,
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
        rt_pull = get_contract('realtime', allow_pull=True)
        hi_pull = get_contract('handin', allow_pull=True)
        rt_no_pull = get_contract('realtime', allow_pull=False)
        hi_no_pull = get_contract('handin', allow_pull=False)
        self.assertNotIn('或 `NEED_READ`', rt_pull)
        self.assertNotIn('或 `NEED_READ`', hi_pull)
        self.assertIn('NEED_READ <handle>', rt_pull)
        self.assertIn('合并在同一行', rt_pull)
        self.assertIn('不要输出 `NEED_READ`', rt_no_pull)
        for prompt_text in (rt_pull, hi_pull, rt_no_pull, hi_no_pull, companion.DRAFT_OBSERVE_CONTRACT):
            self.assertIn('`FOCUS: <一句话>`', prompt_text)
            self.assertNotIn('不要输出 `FOCUS:`', prompt_text)
        self.assertIn('允许用户只表达愿望', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('---PHRASING---', companion.DRAFT_OBSERVE_CONTRACT)
        self.assertIn('独立专业判断的搭档身份', companion.CONSULT_CONTRACT)
        self.assertIn('---PHRASING---', companion.CONSULT_CONTRACT)
        self.assertIn('你仍然对最终交付承担完整责任', surge_prompts.MAIN_AI_NUDGE_GUIDE)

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

        dig, was_t = extract_thinking_signal('首段目标' + ('a' * 220) + '\n\n中间' + ('b' * 220) + '\n\n末段决策。')
        self.assertTrue(was_t and '首段目标' in dig and '末段决策' in dig)

        rp_big, det_big = _extract_edit_summary('edit_file', {'Path': 'big.py', 'Target': 'x\n' * 1200, 'Replacement': 'y\n' * 1200})
        self.assertIn('跳过逐行diff', det_big)
        self.assertTrue(rp_big.endswith('big.py'))

        u_multi = parse_user_input_text(
            '<USER_REQUEST>@[Quote] A；@[Quote] B</USER_REQUEST>\n'
            '<ADDITIONAL_METADATA>\n'
            '@[Quote] is a [Text Block]:\n第一段\n'
            '@[Quote] is a [Text Block]:\n第二段\n'
            '</ADDITIONAL_METADATA>'
        )
        self.assertIn('[引用原文: 第一段] A；[引用原文: 第二段] B', u_multi)

        long_paste = '头约束\n' + ('日志行 1234567890\n' * 220) + '\n尾底线：严禁擅加限制。'
        compacted, was_ext = compact_long_user_paste(long_paste, 'step#20')
        self.assertTrue(was_ext)
        self.assertIn('NEED_READ step#20', compacted)
        self.assertIn('严禁擅加限制', compacted)

        ext_h: list[str] = []
        tail_txt = build_full_tail_anchor([('U001', long_paste, 'step#20')], '目标', externalized_handles=ext_h)
        self.assertEqual(ext_h, ['step#20'])
        self.assertIn('NEED_READ step#20', tail_txt)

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

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None):
                    return 's-obs-1'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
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

            # Beat 1 (rotate): full dual north star + @[Quote] + ask_question answer + externalized long paste
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 1)
            self.assertIn('【另想自己的北极星】', sent[0])
            self.assertIn('精确项目北极星-Alpha', sent[0])
            self.assertNotIn('绝不能串读的他人目标', sent[0])
            self.assertIn('[引用原文: 保留原生管道]', sent[0])
            self.assertIn('(Recommended) 方案A', sent[0])
            self.assertIn('NEED_READ step#1', sent[0])
            self.assertIn('结尾死线：保持精简', sent[0])

            # Beat 2 (same turn, new tool step): C1 short tail anchor reuse
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 4, 'created_at': '2026-12-25T10:00:08Z', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo beat2'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'step_index': 5, 'created_at': '2026-12-25T10:00:09Z', 'exit_code': 0, 'content': 'Command output:\nbeat2'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 2)
            self.assertIn('【尾锚沿用】', sent[1])
            self.assertNotIn('【另想自己的北极星】', sent[1])

            # Beat 3 (new user turn): full tail anchor emitted again
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 6, 'created_at': '2026-12-25T10:00:15Z', 'content': '<USER_REQUEST>开始第二轮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(sent), 3)
            self.assertIn('【另想自己的北极星】', sent[2])
            self.assertIn('开始第二轮', sent[2])

    async def test_native_need_read_batch_unlimited_hops_and_dup_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cid = 'nr-native-1'
            brain_dir = root / 'brain' / cid
            logs_dir = brain_dir / '.system_generated' / 'logs'
            tasks_dir = brain_dir / '.system_generated' / 'tasks'
            logs_dir.mkdir(parents=True)
            tasks_dir.mkdir(parents=True)
            (tasks_dir / 'task-11.log').write_text('TASK_11_LOG_BODY', encoding='utf-8')
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 1, 'created_at': '2026-12-25T10:00:00Z', 'content': '<USER_REQUEST>核查多跳原件</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 10, 'created_at': '2026-12-25T10:00:01Z', 'thinking': 'STEP_10_SECRET', 'content': 'done10'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 12, 'created_at': '2026-12-25T10:00:02Z', 'thinking': 'STEP_12_SECRET', 'content': 'done12'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'step_index': 13, 'created_at': '2026-12-25T10:00:03Z', 'thinking': 'STEP_13_SECRET', 'content': 'done13'},
            ]
            log_p = logs_dir / 'transcript.jsonl'
            log_p.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

            replies = [
                'NEED_READ step#010, task-11.log',  # hop 1 (batch + leading zero normalized)
                'NEED_READ step#12',                # hop 2
                'NEED_READ step#13',                # hop 3 (proves no artificial 1-hop/2-hop cap)
                'SILENT',                           # final verdict
            ]
            calls: list[str] = []

            class FakeAgy:
                async def open_thread(self, model, contract='', *, effort=None):
                    return 'nr-sid'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    calls.append(text)
                    rep = replies.pop(0)
                    on_delta(rep)
                    return {'sid': tid, 'text': rep, 'usage': {'inputTokens': 10, 'outputTokens': 2, 'totalTokens': 12}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.agy = FakeAgy()
            eng._ensure_agy = lambda: asyncio.sleep(0, result=eng.agy)
            slot = companion.SessionSlot(session_id=cid, platform='AGY', title='NR', model='gemini-test', cwd=str(root), record_path=str(log_p))
            eng.slots[cid] = slot
            eng.session = {'id': cid, 'platform': 'AGY', 'title': 'NR', 'bound': True}
            companion.collector.tail_session('AGY', log_p, slot.tail)
            slot.tail.in_progress = True

            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(calls), 4)
            self.assertIn('STEP_10_SECRET', calls[1])
            self.assertIn('TASK_11_LOG_BODY', calls[1])
            self.assertIn('STEP_12_SECRET', calls[2])
            self.assertIn('STEP_13_SECRET', calls[3])

            # Duplicate handle loop guard stops cleanly without hanging
            replies.extend(['NEED_READ step#10', 'NEED_READ step#10', 'SILENT'])
            calls.clear()
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 20, 'created_at': '2026-12-25T10:00:10Z', 'content': '<USER_REQUEST>测试重复句柄</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(len(calls), 3)
            self.assertIn('已在上文提供', calls[2])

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
                async def open_thread(self, model, instructions='', *, effort=None):
                    opened_contracts.append(instructions)
                    return f't-{len(opened_contracts)}'

                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=(), on_reset=None):
                    sent_texts.append(text)
                    on_delta('SILENT')
                    return {'tid': tid, 'text': 'SILENT', 'usage': {}, 'total': 0.01}

            eng = companion.CompanionEngine(lambda _: None, nudge_dir=root / 'nudge')
            eng.codex_channels['.codex'] = FakeCodex()
            slot = companion.SessionSlot(
                session_id='nonexistent-codex-test-id', platform='Codex', title='CDX',
                model='gpt-test', profile='.codex', cwd=str(root), record_path=str(log_p),
            )
            eng.slots[slot.session_id] = slot
            eng.session = {'id': slot.session_id, 'platform': 'Codex', 'title': 'CDX', 'bound': True}
            companion.collector.tail_session('Codex', log_p, slot.tail)
            slot.tail.in_progress = True

            # Draft uses DRAFT_OBSERVE_CONTRACT and fallback still appends dual north star tail anchor
            await eng._run_observe(slot.session_gen, '我想让同步更稳', slot=slot, origin='draft')
            self.assertEqual(opened_contracts[0], companion.DRAFT_OBSERVE_CONTRACT)
            self.assertIn('【另想自己的北极星】', sent_texts[0])

            # Handin on AGY->Codex route uses HANDIN_OBSERVE_CONTRACT
            slot.tail.in_progress = False
            with mock.patch.object(eng, '_resolve_task_route', return_value=('Codex', 'gpt-handin', 'high')):
                await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertEqual(opened_contracts[-1], companion.HANDIN_OBSERVE_CONTRACT)

            # Consult uses CONSULT_CONTRACT and appends dual north star tail anchor
            await eng.handle_ask({'prompt': '你怎么看？', 'angle': 'free', 'thread_id': 'c1'})
            self.assertEqual(opened_contracts[-1], companion.CONSULT_CONTRACT)
            self.assertIn('【另想自己的北极星】', sent_texts[-1])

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

            # Next pure-chat turn (no file paths mentioned) MUST retain project north star & memory
            with log_p.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'step_index': 2, 'content': '<USER_REQUEST>纯聊天继续讨论</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            companion.collector.tail_session('AGY', log_p, slot.tail)
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            self.assertIn('打造可靠搭档', sent[1])
            self.assertIn('游标必须发送成功再提交', sent[1])
            self.assertNotIn('（未配置项目北极星）', sent[1])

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
                    pulled = c2.pull_handle('item#i2')
                    self.assertTrue(pulled.get('ok'))
                finally:
                    con.close()

    def test_same_turn_tail_delta_patch_and_sec55_only_with_active_opinions(self) -> None:
        env = EnvContext(platform='agy', cwd='D:/demo')
        ev1 = SurgeEvent(1, '10:00:00', '用户', 'U001', 't1', 'U001', '初始需求', pull_ref='step#1')
        cur = TrackCursor()

        # Beat 1: rotate -> full tail anchor; no active opinions -> no SEC_5_5
        p1, st1 = compile_beat('realtime', [ev1], env, [('U001', '做个同步工具')], '目标V1', cur, True, 't1', 'U001')
        cur.commit(st1)
        self.assertTrue(p1.need_full_tail)
        self.assertIn('【另想自己的北极星】', p1.text)
        self.assertNotIn(surge_prompts.SEC_5_5.strip(), p1.text)

        # Beat 2: same turn, user answers ask_question (appended to U001) + project north star updates
        ev2 = SurgeEvent(2, '10:00:05', '拍板选择', 'step#2', 't1', 'U001', '选方案A', pull_ref='step#2')
        u1_with_ans = '做个同步工具\n[拍板选择答复: 方案 → A1: 方案A]'
        ops = [{'opinion_id': 'op-1', 'audience': 'ai', 'priority': 'normal', 'stance': 'aligned', 'summary': '旧提醒'}]
        p2, st2 = compile_beat('realtime', [ev1, ev2], env, [('U001', u1_with_ans)], '目标V2', cur, False, 't1', 'U001', active_opinions=ops)
        cur.commit(st2)
        self.assertFalse(p2.need_full_tail)
        self.assertNotIn('【另想自己的北极星】', p2.text)
        self.assertIn('【项目北极星已更新（替换前拍旧版）】', p2.text)
        self.assertIn('目标V2', p2.text)
        self.assertIn('【本轮新增拍板/补充（追加至 U001）】', p2.text)
        self.assertIn('[拍板选择答复: 方案 → A1: 方案A]', p2.text)
        self.assertNotIn('做个同步工具\n[拍板选择答复', p2.text)
        self.assertIn(surge_prompts.SEC_5_5.strip(), p2.text)

        # Beat 3: only trailing whitespace differs -> no redundant patch
        ev3 = SurgeEvent(3, '10:00:09', '命令', 'step#3', 't1', 'U001', 'echo ok', pull_ref='step#3')
        p3, st3 = compile_beat('realtime', [ev1, ev2, ev3], env, [('U001', u1_with_ans + '  \n')], '目标V2', cur, False, 't1', 'U001')
        cur.commit(st3)
        self.assertFalse(p3.need_full_tail)
        self.assertNotIn('【项目北极星已更新', p3.text)
        self.assertNotIn('【本轮新增拍板/补充', p3.text)
        self.assertIn('无新增用户发言', p3.text)

        # Beat 4: prefix mutated (not pure append) -> safely emits full updated entry instead of slicing
        p4, _st4 = compile_beat('realtime', [ev1, ev2, ev3], env, [('U001', '改写了前段：做个更简同步工具')], '目标V2', cur, False, 't1', 'U001')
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
                async def open_thread(self, model, instructions='', *, effort=None):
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

            # 1. Main observe sees initial task
            await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
            main_tid = slot.active_tid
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
            self.assertTrue(callable(s1.pull_handle))
            self.assertTrue(isinstance(s1.pull_handle('step#0'), dict))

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
        self.assertIn('step#4', pkt2.pull_handles)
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
                    '[cc33dd44 | 上轮交卷未结高危核查]\n要点：b'
                ),
            },
            'step#99', '10:00:00', 1000.0, 't1', 'U001', 99,
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev.kind, '回执')
        self.assertEqual(ev.detail, 'ids=aa11bb22,cc33dd44')

        ops = [
            {'opinion_id': 'op-sent', 'audience': 'ai', 'priority': 'normal', 'stance': 'aligned', 'summary': '已送达项', 'nudge_status': {'phase': 'sent'}},
            {'opinion_id': 'op-pend', 'audience': 'ai', 'priority': 'normal', 'stance': 'aligned', 'summary': '待投递项'},
        ]
        pkt, _ = compile_beat(
            'realtime', [], EnvContext(platform='AGY'), [('U001', ' hi ')], 'NS',
            TrackCursor(), True, 't1', 'U001', active_opinions=ops, start_label='U001',
        )
        self.assertIn('投递:sent', pkt.text)
        self.assertIn('投递:pending', pkt.text)
        self.assertIn('以主 AI 实际改盘、命令输出或最终交付为准', pkt.text)


if __name__ == '__main__':
    unittest.main()
