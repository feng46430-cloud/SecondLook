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
            # No cross-track 3-item cap: all 4 normal items stay queued without evicting soft items
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h2', '重2', 'e4', nudge_dir=td, level='hard'))
            raw = json.loads((Path(td) / 'q1.json').read_text(encoding='utf-8'))
            self.assertEqual([it['opinion_id'] for it in raw['items']], ['s1', 'h1', 's2', 'h2'])

            # Same content deduped; updated content replaces in-place without duplicating queue entry
            self.assertFalse(nudge_hook.write_nudge('q1', 't1', 'h1', '重1', 'e2', nudge_dir=td, level='hard'))
            self.assertTrue(nudge_hook.write_nudge('q1', 't1', 'h1', '重1-更新', 'e2-new', nudge_dir=td, level='hard'))
            notes = nudge_hook.consume_nudges('q1', 't1', min_level='soft', nudge_dir=td)
            self.assertEqual([it['opinion_id'] for it in notes], ['s1', 'h1', 's2', 'h2'])
            self.assertEqual(notes[1]['summary'], '重1-更新')
            self.assertEqual(notes[1]['evidence'], 'e2-new')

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

            # clear_session_nudges deletes queue file
            nudge_hook.write_nudge('cl1', 't1', 'c', '要点C', 'evC', nudge_dir=td, level='hard')
            nudge_hook.clear_session_nudges('cl1', nudge_dir=td)
            self.assertFalse((Path(td) / 'cl1.json').exists())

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
        self.assertTrue(ctx_soft.startswith('[SecondLook 轻拍肩提醒]\n'))
        self.assertIn('权重永久低于用户本人的显式原话与拍板决定', ctx_soft)
        self.assertIn('独立思考者', ctx_soft)
        self.assertIn('找到决定分歧的关键事实', ctx_soft)
        self.assertIn('你仍然对最终交付承担完整责任', ctx_soft)
        self.assertNotIn('以上包含高危核查项', ctx_soft)

        ctx_hard = nudge_hook.format_nudge_context([
            {'opinion_id': 'op-h', 'level': 'hard', 'summary': '高危隐患', 'evidence': 'b.py:2'},
        ])
        self.assertTrue(ctx_hard.startswith('[SecondLook 轻拍肩提醒]\n'))
        self.assertIn('权重永久低于用户本人的显式原话与拍板决定', ctx_hard)
        self.assertIn('高危核查', ctx_hard)
        self.assertIn('以上包含高危核查项', ctx_hard)
        self.assertIn('高危核查同样无权推翻、搁置或打折执行用户已明确拍板的原话指令', ctx_hard)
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
            self.assertEqual(res_ov['evicted'], [])
            self.assertEqual(res_ov['evicted_items'], [])
            items_ov = json.loads((td_p / 'agy.ov1.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(
                [(it['opinion_id'], it.get('revision'), bool(it.get('carry_over'))) for it in items_ov],
                [('co-1', 'r-co', True), ('n-0', 'r-0', False), ('n-1', 'r-1', False), ('n-2', 'r-2', False), ('n-3', 'r-3', False)],
            )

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
            self.assertIn('上轮交卷高危核查', ctx0)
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

    def test_source_track_persistence_format_receipt_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            # Missing source_track gets backfilled on same fp, but existing source_track is NOT overwritten
            r1 = nudge_hook.write_nudge_detailed('st1', 't1', 'op1', '要点1', 'ev1', nudge_dir=td, level='soft', revision='r1', platform='AGY', source_track='')
            self.assertTrue(r1['ok'])
            r2 = nudge_hook.write_nudge_detailed('st1', 't1', 'op1', '要点1', 'ev1', nudge_dir=td, level='soft', revision='r1', platform='AGY', source_track='realtime')
            self.assertEqual(r2['result'], 'updated_revision_in_queue')
            r3 = nudge_hook.write_nudge_detailed('st1', 't1', 'op1', '要点1', 'ev1', nudge_dir=td, level='soft', revision='r1', platform='AGY', source_track='handin')
            self.assertEqual(r3['result'], 'skipped_same_fp')

            nudge_hook.write_nudge('st1', 't1', 'op2', '要点2', 'ev2', nudge_dir=td, level='hard', revision='r2', platform='AGY', source_track='handin')
            nudge_hook.write_nudge('st1', 't1', 'op3', '要点3', 'ev3', nudge_dir=td, level='hard', revision='r3', platform='AGY', carry_over=True, source_track='handin')
            nudge_hook.write_nudge('st1', 't1', 'op4', '旧格式', 'ev4', nudge_dir=td, level='soft', revision='r4', platform='AGY')

            res = nudge_hook.consume_nudges_detailed('st1', active_turn_id='t1', nudge_dir=td, platform='AGY')
            by_id = {n['opinion_id']: n for n in res['delivered']}
            self.assertEqual(by_id['op1'].get('source_track'), 'realtime')
            self.assertEqual(by_id['op2'].get('source_track'), 'handin')
            self.assertEqual(by_id['op3'].get('source_track'), 'handin')
            self.assertNotIn('source_track', by_id['op4'])

            ctx = nudge_hook.format_nudge_context(res['delivered'])
            self.assertIn('[op1 | 实时轨 | 轻提示]', ctx)
            self.assertIn('[op2 | 交卷轨 | 高危核查]', ctx)
            self.assertIn('[op3 | 交卷轨 | 上轮交卷高危核查]', ctx)
            self.assertIn('[op4 | 轻提示]', ctx)

            nudge_hook.record_sent_receipts(
                'st1', 'AGY', res['delivered'],
                dropped=[{'opinion_id': 'op-d', 'revision': 'rd', 'turn_id': 't1', 'platform': 'AGY', 'reason': 'expired', 'source_track': 'handin'}],
                nudge_dir=td,
            )
            rcpts = {r['opinion_id']: r for r in nudge_hook.drain_nudge_receipts('st1', nudge_dir=td, platform='AGY')}
            self.assertEqual(rcpts['op1'].get('source_track'), 'realtime')
            self.assertEqual(rcpts['op2'].get('source_track'), 'handin')
            self.assertEqual(rcpts['op-d'].get('source_track'), 'handin')

    def test_soft_carryover_preserves_level_and_delivers_on_both_hooks(self):
        script = str(Path(nudge_hook.__file__).resolve())
        with tempfile.TemporaryDirectory() as td:
            # 1) Soft carry_over keeps level='soft' and renders without hard-risk tail
            r_agy = nudge_hook.write_nudge_detailed(
                'sc-agy', 't1', 'hi-s1', '建议换条更简路径', '见方案对比',
                ttl_seconds=600, nudge_dir=td, level='soft', revision='rs1',
                platform='AGY', carry_over=True, source_track='handin',
            )
            self.assertTrue(r_agy['ok'])
            q_agy = json.loads((Path(td) / 'agy.sc-agy.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(q_agy[0]['level'], 'soft')
            self.assertTrue(q_agy[0]['carry_over'])

            ctx_preview = nudge_hook.format_nudge_context(q_agy)
            self.assertIn('[hi-s1 | 交卷轨 | 上轮交卷跨轮提醒]', ctx_preview)
            self.assertNotIn('高危核查', ctx_preview)
            self.assertNotIn('用户尚未在面板中采纳或忽略', ctx_preview)

            # 1b) Distinct hard carry_over coexists with soft carry_over (never wiped); same opinion_id retry skips same fp
            r_hard = nudge_hook.write_nudge_detailed(
                'sc-agy', 't1', 'hi-h1', '漏掉边界校验', '见 core/demo.py:12',
                ttl_seconds=600, nudge_dir=td, level='hard', revision='rh1',
                platform='AGY', carry_over=True, source_track='handin',
            )
            self.assertEqual(r_hard['result'], 'enqueued')
            r_same_id = nudge_hook.write_nudge_detailed(
                'sc-agy', 't1', 'hi-s1', '建议换条更简路径', '见方案对比',
                ttl_seconds=600, nudge_dir=td, level='soft', revision='rs1',
                platform='AGY', carry_over=True, source_track='handin',
            )
            self.assertEqual(r_same_id['result'], 'skipped_same_fp')
            q_both = json.loads((Path(td) / 'agy.sc-agy.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q_both), 2)
            self.assertEqual(
                {(it['opinion_id'], it['level'], bool(it['carry_over'])) for it in q_both},
                {('hi-s1', 'soft', True), ('hi-h1', 'hard', True)},
            )

            # 2) AGY invocationNum=0 delivers BOTH soft and hard carry_over together once
            pa0 = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'sc-agy', 'turn_id': 't2', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            out_agy = json.loads(pa0.stdout)['injectSteps'][0]['systemMessage']['systemMessage']
            self.assertIn('[hi-s1 | 交卷轨 | 上轮交卷跨轮提醒]', out_agy)
            self.assertIn('建议换条更简路径', out_agy)
            self.assertIn('[hi-h1 | 交卷轨 | 上轮交卷高危核查]', out_agy)
            self.assertIn('漏掉边界校验', out_agy)

            # 3) Codex post_tool keeps both soft+hard carry_over on same turn and delivers both on next turn
            nudge_hook.write_nudge(
                'sc-cdx', 't1', 'hi-c1', 'Codex跨轮破局建议', '见差异',
                ttl_seconds=600, nudge_dir=td, level='soft', revision='rc1',
                platform='Codex', carry_over=True, source_track='handin',
            )
            nudge_hook.write_nudge(
                'sc-cdx', 't1', 'hi-ch1', 'Codex高危提醒', '见日志',
                ttl_seconds=600, nudge_dir=td, level='hard', revision='rch1',
                platform='Codex', carry_over=True, source_track='handin',
            )
            pc_same = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'sc-cdx', 'turn_id': 't1'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertEqual(pc_same.stdout.strip(), '')
            pc_next = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': 'sc-cdx', 'turn_id': 't2'}),
                text=True, capture_output=True, encoding='utf-8', check=True,
            )
            self.assertIn('[hi-c1 | 交卷轨 | 上轮交卷跨轮提醒]', pc_next.stdout)
            self.assertIn('Codex跨轮破局建议', pc_next.stdout)
            self.assertIn('[hi-ch1 | 交卷轨 | 上轮交卷高危核查]', pc_next.stdout)
            self.assertIn('Codex高危提醒', pc_next.stdout)

    def test_rollback_purge_and_agy_pre_delivery_anchor_guard(self):
        import os
        import agy_native
        script = str(Path(nudge_hook.__file__).resolve())
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            brain_root = td_p / 'brains'
            cid = 'rb-hook-1'
            logs_dir = brain_root / cid / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True, exist_ok=True)
            tx = logs_dir / 'transcript.jsonl'
            base_rows = [
                {'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:00:00Z', 'content': '<USER_REQUEST>第一轮</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-12-27T10:00:05Z', 'content': '好的'},
                {'step_index': 2, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:01:00Z', 'content': '<USER_REQUEST>旧第二轮</USER_REQUEST>'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-12-27T10:01:05Z', 'content': '旧方案'},
            ]
            tx.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in base_rows) + '\n', encoding='utf-8')
            anchors = agy_native.extract_turn_anchors(base_rows)
            idx_t2, fp_t2 = len(anchors) - 1, anchors[-1][1]

            env = {**os.environ, 'SECONDLOOK_AGY_BRAIN_DIR': str(brain_root)}

            # 1) Normal advance to Turn 3 -> anchored carry_over from Turn 2 IS delivered
            nudge_hook.write_nudge(
                cid, 'agy-2', 'co-ok', '正常跨轮提醒', '依据',
                ttl_seconds=600, nudge_dir=td, level='soft', revision='r1',
                platform='AGY', carry_over=True, source_track='handin',
                origin_anchor_idx=idx_t2, origin_anchor_fp=fp_t2,
            )
            with tx.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'step_index': 4, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:02:00Z', 'content': '<USER_REQUEST>第三轮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            p_ok = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': cid, 'turn_id': 'agy-3', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertIn('正常跨轮提醒', p_ok.stdout)
            nudge_hook.drain_nudge_receipts(cid, nudge_dir=td, platform='AGY')

            # 2) Rollback Turn 2 -> rewritten Turn 2 BEFORE poll_tick runs -> carry_over is dropped as rolled_back
            nudge_hook.write_nudge(
                cid, 'agy-2', 'co-bad', '已撤回旧分支提醒', '旧依据',
                ttl_seconds=600, nudge_dir=td, level='hard', revision='r2',
                platform='AGY', carry_over=True, source_track='handin',
                origin_anchor_idx=idx_t2, origin_anchor_fp=fp_t2,
            )
            with tx.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'step_index': 2, 'type': 'USER_INPUT', 'created_at': '2026-12-27T10:03:00Z', 'content': '<USER_REQUEST>新第二轮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            p_rb = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': cid, 'turn_id': 'agy-2', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertEqual(p_rb.stdout.strip(), '')
            rcpts = nudge_hook.drain_nudge_receipts(cid, nudge_dir=td, platform='AGY')
            self.assertEqual([(r['opinion_id'], r['phase'], r.get('reason')) for r in rcpts], [('co-bad', 'dropped', 'rolled_back')])

            # 2b) Unreadable/missing transcript keeps anchored carry_over deferred in queue (never fires blindly)
            nudge_hook.write_nudge(
                'rb-missing', 'agy-2', 'co-defer', '暂未核实提醒', '依据',
                ttl_seconds=600, nudge_dir=td, level='hard', revision='r3',
                platform='AGY', carry_over=True, source_track='handin',
                origin_anchor_idx=0, origin_anchor_fp='step#0|t0|deadbeef0000',
            )
            p_def = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'agy', '--nudge-dir', td],
                input=json.dumps({'conversationId': 'rb-missing', 'turn_id': 'agy-3', 'invocationNum': 0}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertEqual(p_def.stdout.strip(), '')
            self.assertTrue((td_p / 'agy.rb-missing.json').exists())

            # 3) purge_turns removes target turn items & sent fps while preserving earlier turns
            nudge_hook.write_nudge('pg1', 'agy-1', 'keep-1', '保留', 'e1', nudge_dir=td, level='soft', platform='AGY')
            nudge_hook.write_nudge('pg1', 'agy-2', 'drop-2', '作废', 'e2', nudge_dir=td, level='hard', platform='AGY', carry_over=True)
            removed = nudge_hook.purge_turns('pg1', {'agy-2'}, nudge_dir=td, platform='AGY', opinion_ids={'drop-2'})
            self.assertEqual(removed, 1)
            q_left = json.loads((td_p / 'agy.pg1.json').read_text(encoding='utf-8'))['items']
            self.assertEqual([it['opinion_id'] for it in q_left], ['keep-1'])
            # Purged opinion_id can be re-enqueued cleanly on the rewritten branch
            self.assertTrue(nudge_hook.write_nudge('pg1', 'agy-2', 'drop-2', '作废', 'e2', nudge_dir=td, level='hard', platform='AGY'))

    def test_codex_pre_delivery_anchor_guard_normal_keep_and_rollback(self):
        from contextlib import closing
        import os
        import sqlite3
        import codex_native
        script = str(Path(nudge_hook.__file__).resolve())
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cdx_home = td_p / 'cdx'
            cdx_home.mkdir(parents=True, exist_ok=True)
            db_p = cdx_home / 'thread_history_1.sqlite'
            cid = 'cdx-rb-hook'
            with closing(sqlite3.connect(db_p)) as con:
                con.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, error_json TEXT, started_at INT, completed_at INT, duration_ms INT, rollout_ordinal INT)')
                con.execute('CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INT, created_at_ms INT, item_type TEXT, item_json TEXT, started_at_ms INT, completed_at_ms INT)')
                con.execute("INSERT INTO thread_turns VALUES (?, 't1', 'completed', '', 1, 2, 1000, 1)", (cid,))
                con.execute("INSERT INTO thread_turns VALUES (?, 't2', 'completed', '', 3, 4, 1000, 2)", (cid,))
                con.execute("INSERT INTO thread_items VALUES (?, 't1', 'i1', 1, 1000, 'userMessage', ?, 1000, 1000)", (cid, json.dumps({'content': [{'type': 'text', 'text': '第一轮'}]})))
                con.execute("INSERT INTO thread_items VALUES (?, 't2', 'i2', 2, 3000, 'userMessage', ?, 3000, 3000)", (cid, json.dumps({'content': [{'type': 'text', 'text': '旧第二轮'}]})))
                con.commit()
            anchors = codex_native.CodexNativeSource(cdx_home).load_user_anchors(cid)
            idx_t2, fp_t2 = len(anchors) - 1, anchors[-1][1]
            env = {**os.environ, 'SECONDLOOK_CODEX_HOME': str(cdx_home)}

            # 1) Same turn keeps anchored carry_over; next turn delivers it
            nudge_hook.write_nudge(
                cid, 't2', 'cdx-co-ok', 'Codex正常跨轮', '依据',
                ttl_seconds=600, nudge_dir=td, level='soft', revision='r1',
                platform='Codex', carry_over=True, source_track='handin',
                origin_anchor_idx=idx_t2, origin_anchor_fp=fp_t2,
            )
            p_same = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': cid, 'turn_id': 't2'}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertEqual(p_same.stdout.strip(), '')
            with closing(sqlite3.connect(db_p)) as con:
                con.execute("INSERT INTO thread_turns VALUES (?, 't3', 'completed', '', 5, 6, 1000, 3)", (cid,))
                con.execute("INSERT INTO thread_items VALUES (?, 't3', 'i3', 3, 5000, 'userMessage', ?, 5000, 5000)", (cid, json.dumps({'content': [{'type': 'text', 'text': '第三轮'}]})))
                con.commit()
            p_next = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': cid, 'turn_id': 't3'}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertIn('Codex正常跨轮', p_next.stdout)
            nudge_hook.drain_nudge_receipts(cid, nudge_dir=td, platform='Codex')

            # 2) Rolled-back & rewritten t2 drops anchored carry_over with reason='rolled_back'
            nudge_hook.write_nudge(
                cid, 't2', 'cdx-co-bad', 'Codex旧分支提醒', '旧依据',
                ttl_seconds=600, nudge_dir=td, level='hard', revision='r2',
                platform='Codex', carry_over=True, source_track='handin',
                origin_anchor_idx=idx_t2, origin_anchor_fp=fp_t2,
            )
            with closing(sqlite3.connect(db_p)) as con:
                con.execute("UPDATE thread_items SET item_json=?, created_at_ms=7000 WHERE item_id='i2'", (json.dumps({'content': [{'type': 'text', 'text': '新第二轮'}]}),))
                con.commit()
            p_rb = subprocess.run(
                [sys.executable, '-I', '-B', '-X', 'utf8', script, '--hook', 'codex', '--nudge-dir', td],
                input=json.dumps({'session_id': cid, 'turn_id': 't2'}),
                text=True, capture_output=True, encoding='utf-8', check=True, env=env,
            )
            self.assertEqual(p_rb.stdout.strip(), '')
            rcpts = nudge_hook.drain_nudge_receipts(cid, nudge_dir=td, platform='Codex')
            self.assertEqual([(r['opinion_id'], r['phase'], r.get('reason')) for r in rcpts], [('cdx-co-bad', 'dropped', 'rolled_back')])

    def test_append_only_ref_id_and_deny_annotation(self):
        with tempfile.TemporaryDirectory() as td:
            # Fill queue with 3 normal items (a, n2, n3)
            self.assertTrue(nudge_hook.write_nudge('d1', 't1', 'a', '原要点', 'ev-a', nudge_dir=td, level='hard', revision='ra', platform='AGY', source_track='realtime'))
            self.assertTrue(nudge_hook.write_nudge('d1', 't1', 'n2', '项2', 'ev-2', nudge_dir=td, level='soft', revision='r2', platform='AGY', source_track='realtime'))
            self.assertTrue(nudge_hook.write_nudge('d1', 't1', 'n3', '项3', 'ev-3', nudge_dir=td, level='soft', revision='r3', platform='AGY', source_track='realtime'))
            # Append deny for 'a' MUST NOT delete 'a' or evict n2/n3
            dr = nudge_hook.append_nudge_deny('d1', 't1', 'b', 'a', source_track='realtime', reason='resolved', nudge_dir=td, platform='AGY')
            self.assertTrue(dr['ok'])
            q = json.loads((Path(td) / 'agy.d1.json').read_text(encoding='utf-8'))['items']
            self.assertEqual(len(q), 4)
            self.assertTrue(any(it['opinion_id'] == 'a' and it.get('kind') != 'deny' for it in q))
            # Update card 'u1' referencing 'a' carries ref_id and formats [update:a → reply:u1]
            self.assertTrue(nudge_hook.write_nudge('d1', 't1', 'u1', '新要点', 'ev-u', nudge_dir=td, level='soft', revision='ru1', platform='AGY', source_track='handin', ref_id='a'))
            consumed = nudge_hook.consume_nudges_detailed('d1', active_turn_id='t1', nudge_dir=td, platform='AGY')
            ctx = nudge_hook.format_nudge_context(consumed['delivered'])
            self.assertIn('[deny by 实时轨 id:b reason:resolved] a\n[a | 实时轨 | 高危核查]', ctx)
            self.assertIn('[update:a → reply:u1 | 交卷轨 | 轻提示]', ctx)
            # Target not in queue does not append orphan deny
            dr2 = nudge_hook.append_nudge_deny('d1', 't1', 'b2', 'missing', source_track='handin', reason='obsolete', nudge_dir=td, platform='AGY')
            self.assertFalse(dr2['ok'])

    def test_clear_session_nudges_preserves_sent_unless_clear_sent(self):
        with tempfile.TemporaryDirectory() as td:
            nudge_hook.write_nudge('cs1', 't1', 'op1', '要点', 'ev', nudge_dir=td, level='soft', revision='r1', platform='AGY')
            res = nudge_hook.consume_nudges_detailed('cs1', active_turn_id='t1', nudge_dir=td, platform='AGY')
            nudge_hook.record_sent_receipts('cs1', 'AGY', res['delivered'], nudge_dir=td)
            sent_p = Path(td) / 'agy.cs1.sent.json'
            self.assertTrue(sent_p.is_file())
            # Mute toggle (default clear_sent=False) MUST keep .sent.json dedup ledger
            nudge_hook.clear_session_nudges('cs1', nudge_dir=td, platform='AGY', keep_carryover=False)
            self.assertTrue(sent_p.is_file())
            # Session retire (clear_sent=True) removes .sent.json
            nudge_hook.clear_session_nudges('cs1', nudge_dir=td, platform='AGY', keep_carryover=False, clear_sent=True)
            self.assertFalse(sent_p.is_file())


if __name__ == '__main__':
    unittest.main()
