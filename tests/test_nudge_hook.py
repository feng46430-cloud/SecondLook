"""Offline tests for core/nudge_hook.py."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

CORE = Path(__file__).resolve().parents[1] / 'core'
sys.path.insert(0, str(CORE))
import nudge_hook

_TEST_LOG_DIR = None
_ORIG_LOG_ENV = None


def setUpModule():
    global _TEST_LOG_DIR, _ORIG_LOG_ENV
    _TEST_LOG_DIR = tempfile.TemporaryDirectory(prefix='slv2-hook-log-')
    _ORIG_LOG_ENV = os.environ.get('SECONDLOOK_LOG_DIR')
    os.environ['SECONDLOOK_LOG_DIR'] = _TEST_LOG_DIR.name


def tearDownModule():
    if _ORIG_LOG_ENV is None:
        os.environ.pop('SECONDLOOK_LOG_DIR', None)
    else:
        os.environ['SECONDLOOK_LOG_DIR'] = _ORIG_LOG_ENV
    if _TEST_LOG_DIR is not None:
        _TEST_LOG_DIR.cleanup()


class NudgeHookTests(unittest.TestCase):
    def test_atomic_single_use_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            ok1 = nudge_hook.write_nudge('sess-1', 't1', 'op-1', '风险要点', 'api_gateway.py:5', nudge_dir=td)
            ok_dup = nudge_hook.write_nudge('sess-1', 't1', 'op-1', '风险要点', 'api_gateway.py:5', nudge_dir=td)
            self.assertTrue(ok1)
            self.assertFalse(ok_dup)
            got = nudge_hook.consume_nudge('sess-1', 't1', nudge_dir=td)
            self.assertIsNotNone(got)
            self.assertEqual(got['opinion_id'], 'op-1')
            self.assertIsNone(nudge_hook.consume_nudge('sess-1', 't1', nudge_dir=td))

    def test_ttl_and_turn_mismatch_cleaned(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_hook.write_nudge('sess-2', 't1', 'op-2', '过期', 'ev', ttl_seconds=0, nudge_dir=td)
            time.sleep(0.05)
            self.assertIsNone(nudge_hook.consume_nudge('sess-2', 't1', nudge_dir=td))
            nudge_hook.write_nudge('sess-2', 't1', 'op-3', '换轮', 'ev', ttl_seconds=60, nudge_dir=td)
            self.assertIsNone(nudge_hook.consume_nudge('sess-2', 't2', nudge_dir=td))
            self.assertFalse((Path(td) / 'sess-2.json').exists())

    def test_queue_cap_and_fingerprint_dedup_and_update(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 's1', '轻1', 'e1', nudge_dir=td, level='soft'))
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h1', '重1', 'e2', nudge_dir=td, level='hard'))
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 's2', '轻2', 'e3', nudge_dir=td, level='soft'))
            # 4th item evicts oldest soft (s1), keeping [h1, s2, h2]
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h2', '重2', 'e4', nudge_dir=td, level='hard'))
            raw = json.loads((Path(td) / 'q1.json').read_text(encoding='utf-8'))
            self.assertEqual([it['opinion_id'] for it in raw['items']], ['h1', 's2', 'h2'])

            # Same content deduped; updated content replaces in-place without duplicating queue entry
            self.assertFalse(nudge_hook.write_nudge('q1', 't1', 'h1', '重1', 'e2', nudge_dir=td, level='hard'))
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h1', '重1-更新', 'e2-new', nudge_dir=td, level='hard'))
            notes = nudge_hook.consume_nudges('q1', 't1', min_level='soft', nudge_dir=td)
            self.assertEqual([it['opinion_id'] for it in notes], ['h1', 's2', 'h2'])
            self.assertEqual(notes[0]['summary'], '重1-更新')
            self.assertEqual(notes[0]['evidence'], 'e2-new')

            # After consumption: identical content deduped; updated content allowed to re-enqueue
            self.assertFalse(nudge_hook.write_nudge('q1', 't1', 'h1', '重1-更新', 'e2-new', nudge_dir=td, level='hard'))
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h1', '重1-再更新', 'e2-v3', nudge_dir=td, level='hard'))
            notes2 = nudge_hook.consume_nudges('q1', 't1', min_level='soft', nudge_dir=td)
            self.assertEqual(len(notes2), 1)
            self.assertEqual(notes2[0]['summary'], '重1-再更新')

    def test_remove_clear_and_legacy_schema_compat(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_hook.write_nudge('rm1', 't1', 'a', '要点A', 'evA', nudge_dir=td, level='soft')
            nudge_hook.write_nudge('rm1', 't1', 'b', '要点B', 'evB', nudge_dir=td, level='hard')
            self.assertTrue(nudge_hook.remove_nudge('rm1', 'a', nudge_dir=td))
            self.assertFalse(nudge_hook.remove_nudge('rm1', 'missing', nudge_dir=td))
            self.assertTrue((Path(td) / 'rm1.json').exists())
            self.assertTrue(nudge_hook.remove_nudge('rm1', 'b', nudge_dir=td))
            self.assertFalse((Path(td) / 'rm1.json').exists())

            # clear_session_nudges deletes queue file and any legacy .state.json residue
            nudge_hook.write_nudge('cl1', 't1', 'c', '要点C', 'evC', nudge_dir=td, level='hard')
            (Path(td) / 'cl1.state.json').write_text('{"soft_consumed": 2}', encoding='utf-8')
            nudge_hook.clear_session_nudges('cl1', nudge_dir=td)
            self.assertFalse((Path(td) / 'cl1.json').exists())
            self.assertFalse((Path(td) / 'cl1.state.json').exists())

            # Legacy single-note schema consumed safely as soft
            (Path(td) / 'leg.json').write_text(json.dumps({
                'session_id': 'leg', 'turn_id': 't1', 'opinion_id': 'old-op',
                'summary': '旧单条', 'evidence': 'ev', 'created_at': time.time(), 'ttl_seconds': 60,
            }, ensure_ascii=False), encoding='utf-8')
            got = nudge_hook.consume_nudges('leg', 't1', min_level='soft', nudge_dir=td)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]['level'], 'soft')

    def test_no_soft_rate_limit_and_invocation_zero_reset(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            # 4 consecutive soft batches in the same turn all deliver without rate limiting or .state.json creation
            for i in range(1, 5):
                self.assertTrue(nudge_hook.write_nudge('flow', 't1', f's-{i}', f'轻提醒{i}', f'e{i}', nudge_dir=td, level='soft'))
                got = nudge_hook.consume_nudges('flow', 't1', min_level='soft', nudge_dir=td)
                self.assertEqual([x['opinion_id'] for x in got], [f's-{i}'])
            self.assertFalse((Path(td) / 'flow.state.json').exists())

            # AGY invocationNum == 0 clears stale queue, then invocationNum == 1 delivers fresh note
            nudge_hook.write_nudge('agy-inv', 't1', 'stale-1', '旧轮遗留', 'e1', nudge_dir=td, level='hard', platform='AGY')
            p0 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'agy-inv', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(p0.stdout.strip(), '')
            self.assertFalse((Path(td) / 'agy.agy-inv.json').exists())

            nudge_hook.write_nudge('agy-inv', 't2', 'fresh-1', '本轮新提醒', 'e2', nudge_dir=td, level='soft', platform='AGY')
            p1 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'agy-inv', 'invocationNum': 1}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            ctx = json.loads(p1.stdout)['injectSteps'][0]['systemMessage']['systemMessage']
            self.assertIn('本轮新提醒', ctx)
            self.assertIn('独立思考者', ctx)
            self.assertIn('你仍然对最终交付承担完整责任', ctx)

    def test_any_workspace_path_or_omitted_cwd_allowed(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            cases = [
                {'session_id': 'w1', 'turn_id': 't1', 'cwd': 'D:/OtherScope/demo-proj'},
                {'session_id': 'w2', 'turn_id': 't1', 'workspacePaths': ['C:/Users/demo/Desktop']},
                {'session_id': 'w3', 'turn_id': 't1'},
            ]
            for idx, payload in enumerate(cases, 1):
                sid = payload['session_id']
                nudge_hook.write_nudge(sid, 't1', f'op-{idx}', f'不限目录{idx}', 'e1', nudge_dir=td, level='soft', platform='Codex')
                pr = subprocess.run(
                    [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                    input=json.dumps(payload), text=True, capture_output=True, encoding='utf-8', check=True,
                )
                ctx = json.loads(pr.stdout)['hookSpecificOutput']['additionalContext']
                self.assertIn(f'不限目录{idx}', ctx)
                self.assertIn('独立思考者', ctx)
                self.assertIn('你仍然对最终交付承担完整责任', ctx)

    def test_format_nudge_context_non_binding_tone(self):
        ctx_soft = nudge_hook.format_nudge_context([
            {'opinion_id': 'op-s', 'level': 'soft', 'summary': '可参考点', 'evidence': 'a.py:1'},
        ])
        self.assertIn('轻提示', ctx_soft)
        self.assertIn('独立思考者', ctx_soft)
        self.assertIn('找到决定分歧的关键事实', ctx_soft)
        self.assertIn('你仍然对最终交付承担完整责任', ctx_soft)
        self.assertNotIn('以上包含高危核查项', ctx_soft)

        ctx_hard = nudge_hook.format_nudge_context([
            {'opinion_id': 'op-h', 'level': 'hard', 'summary': '高危隐患', 'evidence': 'b.py:2'},
        ])
        self.assertIn('高危核查', ctx_hard)
        self.assertIn('以上包含高危核查项', ctx_hard)
        self.assertIn('你仍然对最终交付承担完整责任', ctx_hard)

        ctx_mix = nudge_hook.format_nudge_context([
            {'opinion_id': 'op-s', 'level': 'soft', 'summary': '轻', 'evidence': 'a.py:1'},
            {'opinion_id': 'op-h', 'level': 'hard', 'summary': '重', 'evidence': 'b.py:2'},
        ])
        self.assertIn('以上包含高危核查项', ctx_mix)

    def test_tiered_consume_stop_vs_active(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_hook.write_nudge('tier1', 't1', 's1', '轻', 'e1', nudge_dir=td, level='soft')
            self.assertEqual(nudge_hook.consume_nudges('tier1', 't1', min_level='hard', nudge_dir=td), [])
            self.assertFalse((Path(td) / 'tier1.json').exists())

            nudge_hook.write_nudge('tier2', 't1', 's2', '轻2', 'e2', nudge_dir=td, level='soft')
            nudge_hook.write_nudge('tier2', 't1', 'h2', '重2', 'e3', nudge_dir=td, level='hard')
            hard_only = nudge_hook.consume_nudges('tier2', 't1', min_level='hard', nudge_dir=td)
            self.assertEqual([x['opinion_id'] for x in hard_only], ['h2'])
            self.assertFalse((Path(td) / 'tier2.json').exists())

    def test_cli_hook_codex_and_agy(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            # Codex post_tool (default event)
            nudge_hook.write_nudge('s-codex', 't9', 'op-codex', 'codex实证要点', 'file.py:10', nudge_dir=td, level='soft', platform='Codex')
            payload_c = json.dumps({'session_id': 's-codex', 'turn_id': 't9'})
            p1 = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                                input=payload_c, text=True, capture_output=True, encoding='utf-8', check=True)
            out1 = json.loads(p1.stdout)
            self.assertEqual(out1['hookSpecificOutput']['hookEventName'], 'PostToolUse')
            self.assertIn('codex实证要点', out1['hookSpecificOutput']['additionalContext'])
            p2 = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                                input=payload_c, text=True, capture_output=True, encoding='utf-8', check=True)
            self.assertEqual(p2.stdout.strip(), '')

            # Codex stop: step-only bottom line (no consumption, no block decision, queue preserved)
            nudge_hook.write_nudge('s-cstop', 't9', 'op-ch', '高危拦截', 'a.py:1', nudge_dir=td, level='hard', platform='Codex')
            for active_flag in (True, False):
                ps_skip = subprocess.run(
                    [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--event', 'stop', '--nudge-dir', td],
                    input=json.dumps({'session_id': 's-cstop', 'turn_id': 't9', 'stop_hook_active': active_flag}),
                    text=True, capture_output=True, encoding='utf-8', check=True,
                )
                self.assertEqual(ps_skip.stdout.strip(), '')
                self.assertTrue((Path(td) / 'codex.s-cstop.json').exists())

            # AGY pre_invocation (conversationId) -> strict protojson injectSteps
            nudge_hook.write_nudge('s-agy', 't9', 'op-agy', 'agy实证要点', 'file.py:10', nudge_dir=td, level='soft', platform='AGY')
            pa1 = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                                 input=json.dumps({'conversationId': 's-agy', 'turn_id': 't9'}),
                                 text=True, capture_output=True, encoding='utf-8', check=True)
            out_a1 = json.loads(pa1.stdout)
            self.assertIn('agy实证要点', out_a1['injectSteps'][0]['systemMessage']['systemMessage'])

            # AGY stop: step-only bottom line (no consumption, no continue decision, queue preserved)
            nudge_hook.write_nudge('s-astop', 't9', 'op-ah', 'agy高危', 'b.py:2', nudge_dir=td, level='hard', platform='AGY')
            for skip_payload in (
                {'conversationId': 's-astop', 'continuationActive': True},
                {'conversationId': 's-astop', 'terminationReason': 'USER_CANCELED'},
                {'conversationId': 's-astop', 'terminationReason': 'ERROR'},
                {'conversationId': 's-astop', 'continuationActive': False},
            ):
                pa_s = subprocess.run(
                    [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--event', 'stop', '--nudge-dir', td],
                    input=json.dumps(skip_payload), text=True, capture_output=True, encoding='utf-8', check=True,
                )
                self.assertEqual(pa_s.stdout.strip(), '')
            self.assertTrue((Path(td) / 'agy.s-astop.json').exists())

            # Self-recursion immunity env vars & fail-open on corrupt stdin/file
            nudge_hook.write_nudge('s-env', 't1', 'op-env', '不应触发', 'c.py:1', nudge_dir=td, level='hard', platform='Codex')
            for flag in ('SECONDLOOK_COMPANION', 'MUTUAL_WAKE_ACTIVE'):
                env = dict(os.environ)
                env[flag] = '1'
                pe = subprocess.run(
                    [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                    input=json.dumps({'session_id': 's-env', 'turn_id': 't1'}),
                    env=env, text=True, capture_output=True, encoding='utf-8', check=True,
                )
                self.assertEqual(pe.stdout.strip(), '')
            self.assertTrue((Path(td) / 'codex.s-env.json').exists())

            pf1 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input='{corrupt json', text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pf1.stdout.strip(), '')
            (Path(td) / 's-bad.json').write_text('{bad file', encoding='utf-8')
            pf2 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 's-bad'}), text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pf2.stdout.strip(), '')

    def test_sent_receipt_only_after_stdout_flush_and_exact_metadata(self):
        import io
        from unittest import mock

        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            # Enqueue / remove / clear alone must NOT create any sent receipt
            nudge_hook.write_nudge('rc-0', 't1', 'o0', '仅入队', 'e0', nudge_dir=td, level='soft', revision='rev-0', platform='AGY')
            nudge_hook.remove_nudge('rc-0', 'o0', nudge_dir=td)
            nudge_hook.write_nudge('rc-0', 't1', 'o1', '待清', 'e1', nudge_dir=td, level='soft', revision='rev-1', platform='AGY')
            nudge_hook.clear_session_nudges('rc-0', nudge_dir=td)
            self.assertEqual(nudge_hook.drain_nudge_receipts('rc-0', nudge_dir=td), [])

            # Batch: 1 expired + 2 delivered -> unified lifecycle receipt carries all 3 (sent + expired)
            nudge_hook.write_nudge('rc-1', 't2', 'exp-1', '过期', 'e0', ttl_seconds=0, nudge_dir=td, level='soft', revision='rev-exp', platform='AGY')
            time.sleep(0.05)
            nudge_hook.write_nudge('rc-1', 't2', 'ok-1', '有效1', 'e1', ttl_seconds=60, nudge_dir=td, level='soft', revision='rev-a', platform='AGY')
            nudge_hook.write_nudge('rc-1', 't2', 'ok-2', '有效2', 'e2', ttl_seconds=60, nudge_dir=td, level='hard', revision='rev-b', platform='AGY')
            p = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'rc-1', 'turn_id': 't2', 'invocationNum': 1}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertIn('有效1', p.stdout)
            self.assertIn('有效2', p.stdout)
            rcpts = nudge_hook.drain_nudge_receipts('rc-1', nudge_dir=td)
            self.assertEqual([(r['opinion_id'], r['revision'], r['turn_id'], r['platform'], r['phase']) for r in rcpts], [
                ('ok-1', 'rev-a', 't2', 'AGY', 'sent'),
                ('ok-2', 'rev-b', 't2', 'AGY', 'sent'),
                ('exp-1', 'rev-exp', 't2', 'AGY', 'expired'),
            ])
            # Second drain is empty
            self.assertEqual(nudge_hook.drain_nudge_receipts('rc-1', nudge_dir=td), [])

            # If stdout.flush raises BrokenPipeError, NO receipt file may be written
            nudge_hook.write_nudge('rc-err', 't3', 'fail-1', '失败写出', 'e3', ttl_seconds=60, nudge_dir=td, level='hard', revision='rev-f', platform='Codex')

            class _BrokenStdout(io.StringIO):
                def flush(self):
                    raise BrokenPipeError('pipe closed')

            fake_in = io.StringIO(json.dumps({'session_id': 'rc-err', 'turn_id': 't3'}))
            fake_out = _BrokenStdout()
            with mock.patch.object(sys, 'argv', ['nudge_hook.py', '--hook', 'codex', '--nudge-dir', td]), \
                 mock.patch.object(sys, 'stdin', fake_in), \
                 mock.patch.object(sys, 'stdout', fake_out):
                rc = nudge_hook.main()
            self.assertEqual(rc, 0)
            self.assertEqual(nudge_hook.drain_nudge_receipts('rc-err', nudge_dir=td), [])
            self.assertEqual(list(Path(td).glob('rc-err.rcpt-*.json')), [])

    def test_cross_platform_isolation_and_pending_revision_sync(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            # AGY item stored in agy.shared-1.json must NOT be consumed or acknowledged by Codex; preserved for AGY
            nudge_hook.write_nudge('shared-1', 't1', 'o-agy', 'AGY提醒', 'ev1', nudge_dir=td, level='hard', revision='r1', platform='AGY')
            self.assertTrue((Path(td) / 'agy.shared-1.json').exists())
            self.assertFalse((Path(td) / 'shared-1.json').exists())
            pc = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'shared-1', 'turn_id': 't1'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pc.stdout.strip(), '')
            self.assertEqual(nudge_hook.drain_nudge_receipts('shared-1', nudge_dir=td), [])
            self.assertTrue((Path(td) / 'agy.shared-1.json').exists())

            pa = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'shared-1', 'turn_id': 't1', 'invocationNum': 1}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertIn('AGY提醒', pa.stdout)
            rcpts_a = nudge_hook.drain_nudge_receipts('shared-1', nudge_dir=td)
            self.assertEqual([(r['opinion_id'], r['revision'], r['platform']) for r in rcpts_a], [('o-agy', 'r1', 'AGY')])

            # Reverse: Codex item survives AGY consume AND AGY invocationNum==0 reset
            nudge_hook.write_nudge('shared-2', 't1', 'o-cod', 'Codex提醒', 'ev2', nudge_dir=td, level='hard', revision='r2', platform='Codex')
            self.assertTrue((Path(td) / 'codex.shared-2.json').exists())
            pa0 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'shared-2', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pa0.stdout.strip(), '')
            pa1 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'shared-2', 'turn_id': 't1', 'invocationNum': 1}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pa1.stdout.strip(), '')
            self.assertEqual(nudge_hook.drain_nudge_receipts('shared-2', nudge_dir=td), [])

            pc2 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'shared-2', 'turn_id': 't1'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertIn('Codex提醒', pc2.stdout)
            rcpts_c = nudge_hook.drain_nudge_receipts('shared-2', nudge_dir=td)
            self.assertEqual([(r['opinion_id'], r['revision'], r['platform']) for r in rcpts_c], [('o-cod', 'r2', 'Codex')])

            # Same session + same opinion_id across platforms coexist in separate physical files
            self.assertTrue(nudge_hook.write_nudge('shared-3', 't1', 'same-op', '相同内容', 'ev', nudge_dir=td, level='soft', revision='ra', platform='AGY'))
            self.assertTrue(nudge_hook.write_nudge('shared-3', 't1', 'same-op', '相同内容', 'ev', nudge_dir=td, level='soft', revision='rc', platform='Codex'))
            self.assertTrue((Path(td) / 'agy.shared-3.json').exists())
            self.assertTrue((Path(td) / 'codex.shared-3.json').exists())
            got_a = nudge_hook.consume_nudges('shared-3', 't1', nudge_dir=td, platform='AGY')
            got_c = nudge_hook.consume_nudges('shared-3', 't1', nudge_dir=td, platform='Codex')
            self.assertEqual([(x['revision'], x['platform']) for x in got_a], [('ra', 'AGY')])
            self.assertEqual([(x['revision'], x['platform']) for x in got_c], [('rc', 'Codex')])

            # Pending unconsumed same-fp revision update syncs revision in-place; after consumption, same-fp stays skipped
            r_enq = nudge_hook.write_nudge_detailed('rev-sync', 't1', 'o-rs', '要点', '依据', nudge_dir=td, level='hard', revision='v1', platform='Codex')
            self.assertEqual(r_enq['result'], 'enqueued')
            r_upd = nudge_hook.write_nudge_detailed('rev-sync', 't1', 'o-rs', '要点', '依据', nudge_dir=td, level='hard', revision='v2', platform='Codex')
            self.assertEqual(r_upd['result'], 'updated_revision_in_queue')
            self.assertEqual(r_upd['queue_size'], 1)
            r_same = nudge_hook.write_nudge_detailed('rev-sync', 't1', 'o-rs', '要点', '依据', nudge_dir=td, level='hard', revision='v2', platform='Codex')
            self.assertFalse(r_same['ok'])
            self.assertEqual(r_same['result'], 'skipped_same_fp')
            delivered = nudge_hook.consume_nudges('rev-sync', 't1', nudge_dir=td, platform='Codex')
            self.assertEqual([x['revision'] for x in delivered], ['v2'])
            # Already consumed: must NOT re-enqueue or rebind even with a different revision
            r_after = nudge_hook.write_nudge_detailed('rev-sync', 't1', 'o-rs', '要点', '依据', nudge_dir=td, level='hard', revision='v3', platform='Codex')
            self.assertFalse(r_after['ok'])
            self.assertEqual(r_after['result'], 'skipped_same_fp')
            self.assertFalse((Path(td) / 'codex.rev-sync.json').exists())

    def test_stage3_split_files_and_three_bottom_lines(self):
        import io
        from unittest import mock

        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1. Physical split files for queue, sent dedup, and receipt; scoped consume strictly ignores legacy flat files
            self.assertTrue(nudge_hook.write_nudge('mix', 't1', 'oa', 'AGY条', 'e1', nudge_dir=td, level='soft', revision='ra', platform='AGY'))
            self.assertTrue(nudge_hook.write_nudge('mix', 't1', 'oc', 'CDX条', 'e2', nudge_dir=td, level='hard', revision='rc', platform='Codex'))
            self.assertTrue((td_p / 'agy.mix.json').exists())
            self.assertTrue((td_p / 'agy.mix.sent.json').exists())
            self.assertTrue((td_p / 'codex.mix.json').exists())
            self.assertTrue((td_p / 'codex.mix.sent.json').exists())
            self.assertFalse((td_p / 'mix.json').exists())

            # Unscoped legacy flat file is ignored when consuming with an explicit platform
            (td_p / 'mix.json').write_text(json.dumps({
                'session_id': 'mix', 'turn_id': 't1',
                'items': [
                    {'opinion_id': 'leg-a', 'platform': 'AGY', 'level': 'soft', 'summary': '旧AGY', 'evidence': 'e', 'created_at': time.time(), 'ttl_seconds': 60},
                    {'opinion_id': 'leg-c', 'platform': 'Codex', 'level': 'soft', 'summary': '旧CDX', 'evidence': 'e', 'created_at': time.time(), 'ttl_seconds': 60},
                ],
            }, ensure_ascii=False), encoding='utf-8')
            got_a = nudge_hook.consume_nudges('mix', 't1', nudge_dir=td, platform='AGY')
            self.assertEqual([x['opinion_id'] for x in got_a], ['oa'])
            self.assertTrue((td_p / 'codex.mix.json').exists())
            self.assertTrue((td_p / 'mix.json').exists())
            got_c = nudge_hook.consume_nudges('mix', 't1', nudge_dir=td, platform='Codex')
            self.assertEqual([x['opinion_id'] for x in got_c], ['oc'])
            self.assertTrue((td_p / 'mix.json').exists())

            # 2. Bottom line 1 (recursion guard), bottom line 2 (step-only stop noop), bottom line 3 (flush before receipt)
            nudge_hook.write_nudge('b3', 't2', 'op-b3', '底线', 'e3', nudge_dir=td, level='hard', revision='rv1', platform='Codex')
            env_rec = dict(os.environ)
            env_rec['SECONDLOOK_COMPANION'] = '1'
            pr = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--event', 'post_tool', '--nudge-dir', td],
                input=json.dumps({'session_id': 'b3', 'turn_id': 't2'}),
                env=env_rec, text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pr.stdout.strip(), '')
            self.assertTrue((td_p / 'codex.b3.json').exists())

            ps = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--event', 'stop', '--nudge-dir', td],
                input=json.dumps({'session_id': 'b3', 'turn_id': 't2', 'stop_hook_active': False}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(ps.stdout.strip(), '')
            self.assertTrue((td_p / 'codex.b3.json').exists())

            class _FlushFail(io.StringIO):
                def flush(self):
                    raise BrokenPipeError('closed')

            with mock.patch.object(sys, 'argv', ['nudge_hook.py', '--hook', 'codex', '--event', 'post_tool', '--nudge-dir', td]), \
                 mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'session_id': 'b3', 'turn_id': 't2'}))), \
                 mock.patch.object(sys, 'stdout', _FlushFail()):
                self.assertEqual(nudge_hook.main(), 0)
            self.assertEqual(list(td_p.glob('codex.b3.rcpt-*.json')), [])

            nudge_hook.write_nudge('b3', 't2', 'op-b3-ok', '成功回执', 'e4', nudge_dir=td, level='soft', revision='rv2', platform='Codex')
            ok_buf = io.StringIO()
            with mock.patch.object(sys, 'argv', ['nudge_hook.py', '--hook', 'codex', '--event', 'post_tool', '--nudge-dir', td]), \
                 mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'session_id': 'b3', 'turn_id': 't2'}))), \
                 mock.patch.object(sys, 'stdout', ok_buf):
                self.assertEqual(nudge_hook.main(), 0)
            self.assertIn('成功回执', ok_buf.getvalue())
            self.assertEqual(len(list(td_p.glob('codex.b3.rcpt-*.json'))), 1)
            rcpts = nudge_hook.drain_nudge_receipts('b3', nudge_dir=td, platform='Codex')
            self.assertEqual([(r['opinion_id'], r['revision'], r['platform']) for r in rcpts], [('op-b3-ok', 'rv2', 'Codex')])
            self.assertEqual(nudge_hook.drain_nudge_receipts('b3', nudge_dir=td, platform='Codex'), [])

    def test_prefetched_receipt_files_cli_parser_and_latency_telemetry(self):
        import io
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            log_dir = td_p / 'logs'
            nudge_hook.write_nudge(
                'lat1', 't5', 'op-lat', '延迟核查', 'lat.py:1',
                nudge_dir=td, level='hard', revision='rv-lat', platform='AGY',
                enqueued_tool_count=10, observe_elapsed_ms=1250.5,
            )
            # Empty prefetched list avoids scanning dir completely
            self.assertEqual(nudge_hook.drain_nudge_receipts('lat1', nudge_dir=td, platform='AGY', prefetched_files=[]), [])
            # Invalid CLI flag returns exit code 2
            self.assertEqual(nudge_hook._parse_cli_args(['--bad']), None)
            self.assertEqual(nudge_hook._parse_cli_args(['--hook', 'agy', '--event=pre_invocation']), ('agy', 'pre_invocation', None))

            ok_buf = io.StringIO()
            with mock.patch.dict(os.environ, {'SECONDLOOK_LOG_DIR': str(log_dir), 'SECONDLOOK_LOG_LEVEL': 'full'}, clear=False), \
                 mock.patch.object(sys, 'argv', ['nudge_hook.py', '--hook=agy', '--event=pre_invocation', f'--nudge-dir={td}']), \
                 mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'conversationId': 'lat1', 'turn_id': 't5'}))), \
                 mock.patch.object(sys, 'stdout', ok_buf):
                self.assertEqual(nudge_hook.main(), 0)
            self.assertIn('延迟核查', ok_buf.getvalue())

            # Receipt carries queue_wait_ms, enqueued_tool_count, observe_elapsed_ms, level
            pref = nudge_hook.list_receipt_files(td)
            self.assertEqual(len(pref), 1)
            rcpts = nudge_hook.drain_nudge_receipts('lat1', nudge_dir=td, platform='AGY', prefetched_files=pref)
            self.assertEqual(len(rcpts), 1)
            self.assertEqual(rcpts[0]['enqueued_tool_count'], 10)
            self.assertEqual(rcpts[0]['observe_elapsed_ms'], 1250.5)
            self.assertEqual(rcpts[0]['level'], 'hard')
            self.assertGreaterEqual(rcpts[0]['queue_wait_ms'], 0.0)

            # hook_injected log carries queue_wait_ms_list, queue_wait_ms_max, end_to_end_ms_list
            hook_logs = list(log_dir.glob('*-hook.jsonl'))
            self.assertEqual(len(hook_logs), 1)
            evs = [json.loads(ln) for ln in hook_logs[0].read_text(encoding='utf-8').splitlines() if ln.strip()]
            inj = next(e for e in evs if e.get('event') == 'hook_injected')
            self.assertEqual(len(inj['data']['queue_wait_ms_list']), 1)
            self.assertGreaterEqual(inj['data']['queue_wait_ms_max'], 0.0)
            self.assertEqual(len(inj['data']['end_to_end_ms_list']), 1)
            self.assertGreaterEqual(inj['data']['end_to_end_ms_list'][0], 1250.5)

    def test_unified_queue_carryover_and_dropped_receipts_agy_and_codex(self):
        script = str(CORE / 'nudge_hook.py')
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) Normal overflow eviction returns evicted_items metadata and never evicts carry_over
            nudge_hook.write_nudge('ov1', 't1', 'co-1', '跨轮高危', 'ev-co', ttl_seconds=600, nudge_dir=td, level='hard', revision='r-co', platform='AGY', carry_over=True)
            for idx in range(3):
                nudge_hook.write_nudge('ov1', 't1', f'n-{idx}', f'普通{idx}', 'ev', nudge_dir=td, level='soft', revision=f'r-{idx}', platform='AGY')
            res_ov = nudge_hook.write_nudge_detailed('ov1', 't1', 'n-3', '普通3', 'ev', nudge_dir=td, level='soft', revision='r-3', platform='AGY')
            self.assertEqual(res_ov['evicted'], ['n-0'])
            self.assertEqual(res_ov['evicted_items'][0]['revision'], 'r-0')
            items_ov = json.loads((td_p / 'agy.ov1.json').read_text(encoding='utf-8'))['items']
            self.assertTrue(any(it['opinion_id'] == 'co-1' and it.get('carry_over') for it in items_ov))

            # 2) clear_session_nudges(keep_carryover=True) keeps carry_over while dropping normal notes
            nudge_hook.clear_session_nudges('ov1', nudge_dir=td, platform='AGY', keep_carryover=True)
            items_kept = json.loads((td_p / 'agy.ov1.json').read_text(encoding='utf-8'))['items']
            self.assertEqual([it['opinion_id'] for it in items_kept], ['co-1'])

            # 3) AGY invocationNum==0 drops old normal notes (receipt phase=dropped) and delivers carry_over once
            nudge_hook.write_nudge('ov1', 't1', 'old-mid', '旧中途', 'ev-mid', nudge_dir=td, level='soft', revision='r-mid', platform='AGY')
            pa0 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'ov1', 'turn_id': 't2', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            out0 = json.loads(pa0.stdout)
            ctx0 = out0['injectSteps'][0]['systemMessage']['systemMessage']
            self.assertIn('上轮交卷未结高危核查', ctx0)
            self.assertIn('跨轮高危', ctx0)
            self.assertNotIn('旧中途', ctx0)
            rcpts0 = nudge_hook.drain_nudge_receipts('ov1', nudge_dir=td, platform='AGY')
            by_id0 = {r['opinion_id']: r['phase'] for r in rcpts0}
            self.assertEqual(by_id0, {'co-1': 'sent', 'old-mid': 'dropped'})
            # Single-shot: second invocationNum==0 emits nothing
            pa0_dup = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'ov1', 'turn_id': 't2', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pa0_dup.stdout.strip(), '')

            # 4) Codex post_tool keeps carry_over on SAME turn, delivers once on NEXT turn
            nudge_hook.write_nudge('cdx-co', 't10', 'c-co', 'Codex未结高危', 'ev-c', ttl_seconds=600, nudge_dir=td, level='hard', revision='rc-1', platform='Codex', carry_over=True)
            pc_same = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'cdx-co', 'turn_id': 't10'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pc_same.stdout.strip(), '')
            self.assertTrue((td_p / 'codex.cdx-co.json').exists())

            pc_next = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'cdx-co', 'turn_id': 't11'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertIn('Codex未结高危', pc_next.stdout)
            self.assertFalse((td_p / 'codex.cdx-co.json').exists())
            rcpts_c = nudge_hook.drain_nudge_receipts('cdx-co', nudge_dir=td, platform='Codex')
            self.assertEqual([(r['opinion_id'], r['phase'], r.get('carry_over')) for r in rcpts_c], [('c-co', 'sent', True)])

            # 5) turn_mismatch non-carry item emits dropped receipt even with empty stdout
            nudge_hook.write_nudge('tm1', 't1', 'tm-old', '旧轮普通', 'ev', nudge_dir=td, level='soft', revision='rv-tm', platform='Codex')
            pc_tm = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'tm1', 'turn_id': 't2'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pc_tm.stdout.strip(), '')
            rcpts_tm = nudge_hook.drain_nudge_receipts('tm1', nudge_dir=td, platform='Codex')
            self.assertEqual([(r['opinion_id'], r['phase'], r.get('reason')) for r in rcpts_tm], [('tm-old', 'dropped', 'turn_mismatch')])


if __name__ == '__main__':
    unittest.main()
