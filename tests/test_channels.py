"""Offline tests for CodexChannel exact per-turn tokenUsage.total delta accounting."""
import asyncio
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import channels


class CodexTokenUsageAccountingTests(unittest.IsolatedAsyncioTestCase):
    async def _make_channel(self, open_ids):
        ch = channels.CodexChannel()
        seq = list(open_ids)

        async def fake_start():
            ch._initialized = True

        async def fake_call(method, timeout=30.0, **params):
            if method == 'thread/start':
                return {'approvalPolicy': 'never', 'sandbox': {'type': 'readOnly'}, 'thread': {'id': seq.pop(0)}}
            if method == 'turn/start':
                return {}
            raise AssertionError(f'unexpected method {method}')

        ch.start = fake_start
        ch._call = fake_call
        return ch

    async def _run_scripted_turn(self, ch, tid, events):
        orig_call = ch._call

        async def scripted_call(method, timeout=30.0, **params):
            res = await orig_call(method, timeout=timeout, **params)
            if method == 'turn/start':
                q = ch._events[tid]
                for ev in events:
                    q.put_nowait(ev)
                q.put_nowait(('turn/completed', {'turn': {'status': 'completed'}}))
            return res

        ch._call = scripted_call
        try:
            return await ch.run_turn(tid, 'codex-alpha', 'ping', lambda _: None, effort='high')
        finally:
            ch._call = orig_call

    async def test_new_thread_single_step_exact(self):
        ch = await self._make_channel(['t1'])
        try:
            tid = await ch.open_thread('codex-alpha', 'sys')
            res = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 25000, 'cachedInputTokens': 3584, 'outputTokens': 120, 'reasoningOutputTokens': 40, 'totalTokens': 25120},
                    'total': {'inputTokens': 25000, 'cachedInputTokens': 3584, 'outputTokens': 120, 'reasoningOutputTokens': 40, 'totalTokens': 25120},
                }}),
            ])
            self.assertEqual(res['usage']['inputTokens'], 25000)
            self.assertEqual(res['usage']['cachedInputTokens'], 3584)
            self.assertEqual(res['usage']['outputTokens'], 120)
            self.assertEqual(res['usage']['reasoningOutputTokens'], 40)
            self.assertEqual(res['usage']['totalTokens'], 25120)
        finally:
            await ch.close()

    async def test_new_thread_multi_step_no_first_step_loss(self):
        ch = await self._make_channel(['t1'])
        try:
            tid = await ch.open_thread('codex-alpha', 'sys')
            res = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 25000, 'cachedInputTokens': 3584, 'outputTokens': 100, 'reasoningOutputTokens': 50, 'totalTokens': 25100},
                    'total': {'inputTokens': 25000, 'cachedInputTokens': 3584, 'outputTokens': 100, 'reasoningOutputTokens': 50, 'totalTokens': 25100},
                }}),
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 83, 'cachedInputTokens': 0, 'outputTokens': 20, 'reasoningOutputTokens': 5, 'totalTokens': 103},
                    'total': {'inputTokens': 25083, 'cachedInputTokens': 3584, 'outputTokens': 120, 'reasoningOutputTokens': 55, 'totalTokens': 25203},
                }}),
            ])
            self.assertEqual(res['usage']['inputTokens'], 25083)
            self.assertEqual(res['usage']['cachedInputTokens'], 3584)
            self.assertEqual(res['usage']['outputTokens'], 120)
            self.assertEqual(res['usage']['totalTokens'], 25203)
        finally:
            await ch.close()

    async def test_consecutive_turns_delta_independent(self):
        ch = await self._make_channel(['t1'])
        try:
            tid = await ch.open_thread('codex-alpha', 'sys')
            r1 = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 10000, 'cachedInputTokens': 2000, 'outputTokens': 100, 'totalTokens': 10100},
                    'total': {'inputTokens': 10000, 'cachedInputTokens': 2000, 'outputTokens': 100, 'totalTokens': 10100},
                }}),
            ])
            r2 = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 12000, 'cachedInputTokens': 10000, 'outputTokens': 50, 'totalTokens': 12050},
                    'total': {'inputTokens': 22000, 'cachedInputTokens': 12000, 'outputTokens': 150, 'totalTokens': 22150},
                }}),
            ])
            self.assertEqual(r1['usage']['inputTokens'], 10000)
            self.assertEqual(r2['usage']['inputTokens'], 12000)
            self.assertEqual(r2['usage']['cachedInputTokens'], 10000)
            self.assertEqual(r2['usage']['outputTokens'], 50)
            self.assertEqual(r2['usage']['totalTokens'], 12050)
        finally:
            await ch.close()

    async def test_multiple_threads_isolated(self):
        ch = await self._make_channel(['ta', 'tb'])
        try:
            ta = await ch.open_thread('codex-alpha', 'sys')
            tb = await ch.open_thread('codex-alpha', 'sys')
            await self._run_scripted_turn(ch, ta, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 5000, 'outputTokens': 50, 'totalTokens': 5050},
                    'total': {'inputTokens': 5000, 'outputTokens': 50, 'totalTokens': 5050},
                }}),
            ])
            rb = await self._run_scripted_turn(ch, tb, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 8000, 'outputTokens': 80, 'totalTokens': 8080},
                    'total': {'inputTokens': 8000, 'outputTokens': 80, 'totalTokens': 8080},
                }}),
            ])
            ra2 = await self._run_scripted_turn(ch, ta, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 1000, 'outputTokens': 20, 'totalTokens': 1020},
                    'total': {'inputTokens': 6000, 'outputTokens': 70, 'totalTokens': 6070},
                }}),
            ])
            self.assertEqual(rb['usage']['inputTokens'], 8000)
            self.assertEqual(ra2['usage']['inputTokens'], 1000)
            self.assertEqual(ra2['usage']['outputTokens'], 20)
        finally:
            await ch.close()

    async def test_resume_external_thread_without_baseline(self):
        ch = await self._make_channel([])
        try:
            # Single-step resume: must return last, NOT inflate to historical total
            r1 = await self._run_scripted_turn(ch, 'ext-1', [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 1500, 'cachedInputTokens': 1200, 'outputTokens': 40, 'totalTokens': 1540},
                    'total': {'inputTokens': 91500, 'cachedInputTokens': 71200, 'outputTokens': 3040, 'totalTokens': 94540},
                }}),
            ])
            self.assertEqual(r1['usage']['inputTokens'], 1500)
            self.assertEqual(r1['usage']['totalTokens'], 1540)
            # Subsequent turn uses registered baseline
            r1b = await self._run_scripted_turn(ch, 'ext-1', [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 200, 'outputTokens': 10, 'totalTokens': 210},
                    'total': {'inputTokens': 91700, 'cachedInputTokens': 71200, 'outputTokens': 3050, 'totalTokens': 94750},
                }}),
            ])
            self.assertEqual(r1b['usage']['inputTokens'], 200)
            self.assertEqual(r1b['usage']['outputTokens'], 10)

            # Multi-step resume: reconstructs full turn from first_last + (cur_total - first_total)
            r2 = await self._run_scripted_turn(ch, 'ext-2', [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 4000, 'cachedInputTokens': 1000, 'outputTokens': 60, 'totalTokens': 4060},
                    'total': {'inputTokens': 54000, 'cachedInputTokens': 41000, 'outputTokens': 2060, 'totalTokens': 56060},
                }}),
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 500, 'cachedInputTokens': 0, 'outputTokens': 30, 'totalTokens': 530},
                    'total': {'inputTokens': 54500, 'cachedInputTokens': 41000, 'outputTokens': 2090, 'totalTokens': 56590},
                }}),
            ])
            self.assertEqual(r2['usage']['inputTokens'], 4500)
            self.assertEqual(r2['usage']['cachedInputTokens'], 1000)
            self.assertEqual(r2['usage']['outputTokens'], 90)
            self.assertEqual(r2['usage']['totalTokens'], 4590)
        finally:
            await ch.close()

    async def test_total_rollback_never_negative(self):
        ch = await self._make_channel(['t1'])
        try:
            tid = await ch.open_thread('codex-alpha', 'sys')
            await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 30000, 'outputTokens': 300, 'totalTokens': 30300},
                    'total': {'inputTokens': 30000, 'outputTokens': 300, 'totalTokens': 30300},
                }}),
            ])
            # Single-step rollback
            rb1 = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 2000, 'outputTokens': 50, 'totalTokens': 2050},
                    'total': {'inputTokens': 2000, 'outputTokens': 50, 'totalTokens': 2050},
                }}),
            ])
            self.assertEqual(rb1['usage']['inputTokens'], 2000)
            self.assertTrue(all(v >= 0 for v in rb1['usage'].values() if isinstance(v, int)))

            # Multi-step rollback
            rb2 = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 1000, 'outputTokens': 30, 'totalTokens': 1030},
                    'total': {'inputTokens': 1000, 'outputTokens': 30, 'totalTokens': 1030},
                }}),
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 300, 'outputTokens': 15, 'totalTokens': 315},
                    'total': {'inputTokens': 1300, 'outputTokens': 45, 'totalTokens': 1345},
                }}),
            ])
            self.assertEqual(rb2['usage']['inputTokens'], 1300)
            self.assertEqual(rb2['usage']['outputTokens'], 45)
            self.assertEqual(rb2['usage']['totalTokens'], 1345)
        finally:
            await ch.close()

    async def test_last_only_without_total_compat(self):
        ch = await self._make_channel(['t1'])
        try:
            tid = await ch.open_thread('codex-alpha', 'sys')
            res = await self._run_scripted_turn(ch, tid, [
                ('thread/tokenUsage/updated', {'tokenUsage': {
                    'last': {'inputTokens': 777, 'outputTokens': 23, 'totalTokens': 800},
                }}),
            ])
            self.assertEqual(res['usage'], {'inputTokens': 777, 'outputTokens': 23, 'totalTokens': 800})
        finally:
            await ch.close()


class AgyObserverZeroToolAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_writes_zero_tool_agent_and_keeps_deny_and_default_mode(self):
        self.assertIn('tools: []', channels._AGY_OBSERVER_AGENT_MD)
        ch = channels.AgyChannel()
        captured_cmd: list[str] = []
        captured_calls: list[tuple[str, dict]] = []

        class _FakeProc:
            returncode = None
            stdin = None
            stdout = None

            def kill(self):
                self.returncode = -9

            def terminate(self):
                self.returncode = 0

            async def wait(self):
                return 0

        async def _fake_exec(*cmd, **kwargs):
            captured_cmd.extend(str(x) for x in cmd)
            return _FakeProc()

        async def _fake_read(proc=None):
            await asyncio.sleep(0)

        async def _fake_call(method, params, timeout=90.0):
            captured_calls.append((method, params))
            if method == 'initialize':
                return {'result': {}}
            if method == 'session/new':
                return {'result': {'sessionId': 's-test'}}
            return {'result': {}}

        orig_exec = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = _fake_exec
        ch._read = _fake_read
        ch._call = _fake_call
        try:
            with mock.patch.object(channels.locator, 'agy_cli_path', return_value='fake-agy'):
                await ch.start()
            groot = Path(ch.gem_dir.name)
            agent_file = groot / 'config' / 'agents' / 'observer.md'
            settings_file = groot / 'antigravity-cli' / 'settings.json'
            self.assertTrue(agent_file.is_file())
            self.assertIn('tools: []', agent_file.read_text(encoding='utf-8'))
            self.assertTrue(settings_file.is_file())
            self.assertIn('read_file(*)', settings_file.read_text(encoding='utf-8'))
            self.assertIn('--agent', captured_cmd)
            self.assertIn('observer', captured_cmd)

            captured_calls.clear()
            await ch.open_session('model-beta-high', effort='high')
            mode_calls = [p for m, p in captured_calls if m == 'session/set_config_option' and p.get('configId') == 'mode']
            self.assertEqual(len(mode_calls), 1)
            self.assertEqual(mode_calls[0]['value'], 'default')
            eff_calls = [p for m, p in captured_calls if m == 'session/set_config_option' and p.get('configId') == 'thought_level']
            self.assertEqual(eff_calls[0]['value'], 'high')
        finally:
            asyncio.create_subprocess_exec = orig_exec
            await ch.close()


if __name__ == '__main__':
    unittest.main()
