"""Offline tests for core/trace_log.py and end-to-end core/hook trace emission."""
import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

CORE = Path(__file__).resolve().parents[1] / 'core'
sys.path.insert(0, str(CORE))
import companion, nudge_hook, trace_log


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


class TraceLogTests(unittest.TestCase):
    def test_levels_sources_envelope_and_hook_noop_filter(self):
        with tempfile.TemporaryDirectory() as td:
            day = datetime.now().astimezone().strftime('%Y%m%d')
            # full: keeps large text and hook_noop
            self.assertTrue(trace_log.log_event(
                'core', 'observe', 'observe_done',
                session_id='s1', turn_id='t1', opinion_id='op1', trace_id='tr1',
                data={'packet': '完整数据包原文', 'raw_output': '完整原始输出', 'body': '正文内容', 'image_count': 0},
                log_dir=td, level='full',
            ))
            self.assertTrue(trace_log.log_event(
                'hook', 'nudge', 'hook_noop',
                session_id='s1', turn_id='t1',
                data={'hook': 'agy', 'event': 'pre_invocation', 'queue_exists': False, 'elapsed_ms': 1.2},
                log_dir=td, level='full',
            ))
            self.assertTrue(trace_log.log_event(
                'host', 'ui', 'panel_shown',
                session_id='s1', data={'ok': True},
                log_dir=td, level='full',
            ))
            core_rows = _read_jsonl(Path(td) / f'{day}-core.jsonl')
            hook_rows = _read_jsonl(Path(td) / f'{day}-hook.jsonl')
            host_rows = _read_jsonl(Path(td) / f'{day}-host.jsonl')
            self.assertEqual(len(core_rows), 1)
            self.assertEqual(len(hook_rows), 1)
            self.assertEqual(len(host_rows), 1)
            env = core_rows[0]
            for key in ('ts', 'ts_ms', 'source', 'pid', 'category', 'event', 'session_id', 'turn_id', 'opinion_id', 'trace_id', 'data'):
                self.assertIn(key, env)
            self.assertEqual(env['source'], 'core')
            self.assertEqual(env['trace_id'], 'tr1')
            self.assertEqual(env['data']['packet'], '完整数据包原文')

            # compact: still skips hook_noop, preserves text keys verbatim (no redaction)
            self.assertFalse(trace_log.log_event(
                'hook', 'nudge', 'hook_noop', session_id='s1', data={'queue_exists': False},
                log_dir=td, level='compact',
            ))
            self.assertTrue(trace_log.log_event(
                'core', 'ask', 'ask_done',
                session_id='s1', trace_id='tr2',
                data={
                    'packet': '12345', 'raw_output': 'abcdef', 'body': '你好',
                    'injected_text': 'xyz', 'draft_text': '草稿', 'prompt': '问题', 'reply': '回答',
                },
                log_dir=td, level='compact',
            ))
            core_rows2 = _read_jsonl(Path(td) / f'{day}-core.jsonl')
            cd = core_rows2[-1]['data']
            for k, expected in (('packet', '12345'), ('raw_output', 'abcdef'), ('body', '你好'), ('injected_text', 'xyz'), ('draft_text', '草稿'), ('prompt', '问题'), ('reply', '回答')):
                self.assertEqual(cd[k], expected)
                self.assertNotIn(f'{k}_len', cd)

            # off: no-op
            before_cnt = len(core_rows2)
            self.assertFalse(trace_log.log_event('core', 'lifecycle', 'engine_start', log_dir=td, level='off'))
            self.assertEqual(len(_read_jsonl(Path(td) / f'{day}-core.jsonl')), before_cnt)

    def test_cleanup_old_logs_and_rotation_and_fail_open(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            now_dt = datetime.now().astimezone()
            old_day = (now_dt - timedelta(days=15)).strftime('%Y%m%d')
            keep_day = (now_dt - timedelta(days=13)).strftime('%Y%m%d')
            (d / f'{old_day}-core.jsonl').write_text('{}\n', encoding='utf-8')
            (d / f'{old_day}-hook.jsonl.1').write_text('{}\n', encoding='utf-8')
            (d / f'{keep_day}-core.jsonl').write_text('{}\n', encoding='utf-8')
            deleted = trace_log.cleanup_old_logs(d, retain_days=14)
            self.assertEqual(deleted, 2)
            self.assertFalse((d / f'{old_day}-core.jsonl').exists())
            self.assertFalse((d / f'{old_day}-hook.jsonl.1').exists())
            self.assertTrue((d / f'{keep_day}-core.jsonl').exists())

            # Fail-open when log_dir points to a regular file
            blocker = d / 'not-a-dir'
            blocker.write_text('x', encoding='utf-8')
            self.assertFalse(trace_log.log_event('core', 'lifecycle', 'engine_start', log_dir=blocker, level='full'))

    def test_companion_and_hook_emit_structured_trace_events(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / 'logs'
            nudge_dir = Path(td) / 'nudge'
            day = datetime.now().astimezone().strftime('%Y%m%d')
            env = dict(os.environ)
            env['SECONDLOOK_LOG_DIR'] = str(log_dir)
            env['SECONDLOOK_LOG_LEVEL'] = 'full'

            # 1. Companion end-to-end trace emission
            class _Ch:
                async def open_thread(self, model, contract='', *, effort=None, ctx_key=''):
                    return 'tid-1'
                async def run_turn(self, tid, model, text, on_delta, *, effort=None, images=None, on_reset=None):
                    on_delta('FOCUS: 核查日志\n')
                    on_delta('RISK: 发现问题\n\n细节依据\n---QUOTE---\n原句片段')
                    return {'ttft': 0.05, 'total': 0.2, 'usage': {'input': 10}, 'image_count': 0, 'image_fallback': False, 'transient_retry': False}

            async def run_flow():
                log_file = Path(td) / 's.jsonl'
                log_file.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '执行任务'}]}}) + '\n', encoding='utf-8')
                eng = companion.CompanionEngine(lambda _: None, nudge_dir=nudge_dir)
                eng.codex_channels['.codex'] = _Ch()
                fake_meta = {'provider': 'Codex', 'id': 's-tr', 'title': 'TraceDemo', 'path': str(log_file), 'cwd': td, 'model': 'codex-alpha', 'profile': '.codex'}
                import surge_models
                fake_snap = surge_models.NativeSnapshot(
                    platform='Codex', sig=('trace-test', 's-tr'),
                    env=surge_models.EnvContext(cwd=td, model='codex-alpha'),
                    events=[surge_models.SurgeEvent(seq=1, ts='10:00:00', kind='用户', handle='U001', turn_id='t1', u_num='U001', title='执行任务')],
                    user_msgs=[surge_models.UserMessage.from_text('U001', '执行任务')], turn_id='t1', u_num='U001', default_u_num='U001',
                )
                with (
                    mock.patch.object(companion.locator, 'match_live_thread', return_value=fake_meta),
                    mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap),
                ):
                    await eng.bind_snapshot({'platform': 'Codex', 'title': 'TraceDemo', 'codex_profile': '.codex', 'text': ''})
                    if eng.slots['s-tr'].obs_tasks:
                        await asyncio.gather(*list(eng.slots['s-tr'].obs_tasks.values()))
                    await eng.handle_ask({'prompt': '怎么看？', 'angle': 'free', 'thread_id': 'u1', 'source': 'panel'})
                    eng.handle_adopt({'opinion_id': 'missing', 'mode': 'append'})
                    eng.handle_undo({'receipt_id': '', 'opinion_id': 'missing'})
                    eng.handle_control({'quiet': True})

            with mock.patch.dict(os.environ, {'SECONDLOOK_LOG_DIR': str(log_dir), 'SECONDLOOK_LOG_LEVEL': 'full'}):
                asyncio.run(run_flow())

            core_rows = _read_jsonl(log_dir / f'{day}-core.jsonl')
            core_events = {r['event']: r for r in core_rows}
            for ev_name in (
                'session_bound', 'observe_start', 'observe_done',
                'nudge_decision', 'ask_start', 'ask_done',
                'adopt_received', 'adopt_rejected', 'undo_received', 'undo_rejected',
                'control_changed', 'nudge_cleared',
            ):
                self.assertIn(ev_name, core_events, f'missing core event {ev_name}')
            start_tids = {r['trace_id'] for r in core_rows if r['event'] == 'observe_start'}
            done_tids = {r['trace_id'] for r in core_rows if r['event'] == 'observe_done'}
            self.assertTrue(start_tids and start_tids == done_tids)
            self.assertIn('raw_output', core_events['observe_done']['data'])
            self.assertEqual(core_events['observe_done']['data']['ttft_ms'], 50.0)
            nudge_decisions = [r['data'] for r in core_rows if r['event'] == 'nudge_decision']
            nudge_results = {d['result'] for d in nudge_decisions}
            self.assertIn('enqueued', nudge_results)
            self.assertEqual(
                {d.get('source_track') for d in nudge_decisions if d['result'] == 'enqueued'},
                {'realtime', 'handin'},
            )

            # 2. Hook subprocess trace emission (noop, injected, filtered_empty, turn_reset, skip_recursion)
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', str(nudge_dir)],
                           input=json.dumps({'conversationId': 'h1', 'invocationNum': 1}),
                           env=env, text=True, capture_output=True, encoding='utf-8', check=True)
            nudge_hook.write_nudge('h1', 't1', 'op-h1', '注入要点', 'f.py:1', nudge_dir=nudge_dir, level='soft', platform='AGY')
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', str(nudge_dir)],
                           input=json.dumps({'conversationId': 'h1', 'turn_id': 't1', 'invocationNum': 1}),
                           env=env, text=True, capture_output=True, encoding='utf-8', check=True)
            nudge_hook.write_nudge('h1', 't1', 'op-h2', '将被过滤', 'f.py:2', nudge_dir=nudge_dir, level='soft', platform='Codex')
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--event', 'post_tool', '--nudge-dir', str(nudge_dir)],
                           input=json.dumps({'session_id': 'h1', 'turn_id': 't2'}),
                           env=env, text=True, capture_output=True, encoding='utf-8', check=True)
            nudge_hook.write_nudge('h1', 't1', 'op-h3', '清盘用', 'f.py:3', nudge_dir=nudge_dir, level='hard', platform='AGY')
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', str(nudge_dir)],
                           input=json.dumps({'conversationId': 'h1', 'invocationNum': 0}),
                           env=env, text=True, capture_output=True, encoding='utf-8', check=True)
            rec_env = dict(env)
            rec_env['SECONDLOOK_COMPANION'] = '1'
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', str(nudge_dir)],
                           input=json.dumps({'session_id': 'h1'}),
                           env=rec_env, text=True, capture_output=True, encoding='utf-8', check=True)

            hook_events = {r['event']: r for r in _read_jsonl(log_dir / f'{day}-hook.jsonl')}
            for ev_name in ('hook_noop', 'hook_injected', 'hook_filtered_empty', 'hook_turn_reset', 'hook_skip_recursion'):
                self.assertIn(ev_name, hook_events, f'missing hook event {ev_name}')
            self.assertIn('注入要点', hook_events['hook_injected']['data']['injected_text'])
            self.assertEqual(hook_events['hook_filtered_empty']['data']['dropped'][0]['reason'], 'turn_mismatch')
            self.assertEqual(hook_events['hook_turn_reset']['data']['cleared_count'], 1)


if __name__ == '__main__':
    unittest.main()
