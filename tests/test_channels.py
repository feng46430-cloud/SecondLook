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

    async def test_call_timeout_cleans_pending_and_run_turn_timeout_resets_channel(self):
        ch = channels.AgyChannel()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await ch._call('session/prompt', {'sessionId': 's1', 'prompt': []}, timeout=0.01)
            self.assertEqual(ch._pending, {})

            reset_calls = 0

            async def _fake_reset():
                nonlocal reset_calls
                reset_calls += 1
                ch._initialized = False
                ch.proc = None
                ch._pending.clear()
                ch._session_effort.clear()

            async def _hang_call(method, params, timeout=90.0):
                raise asyncio.TimeoutError()

            ch._initialized = True
            ch.proc = object()
            ch._session_effort['s1'] = 'high'
            ch.reset = _fake_reset
            ch._call = _hang_call
            with self.assertRaises(TimeoutError) as ctx:
                await ch.run_turn('s1', 'model-beta-high', 'ping', lambda _: None, effort='high')
            self.assertEqual(reset_calls, 1)
            self.assertFalse(ch._initialized)
            self.assertIsNone(ch.proc)
            self.assertEqual(ch._session_effort, {})
            self.assertTrue(str(ctx.exception).strip())
            self.assertIn('超时', str(ctx.exception))
            self.assertTrue(Path(ch.work_dir.name).exists())
            self.assertTrue(Path(ch.gem_dir.name).exists())
        finally:
            await ch.close()

    async def test_agy_inline_error_empty_usage_suppresses_delta_resets_and_raises(self):
        ch = channels.AgyChannel()
        try:
            reset_calls = 0

            async def _fake_reset():
                nonlocal reset_calls
                reset_calls += 1
                ch._initialized = False
                ch.proc = None

            async def _err_call(method, params, timeout=90.0):
                cb = ch._chunks.get(params.get('sessionId'))
                if cb:
                    cb('\n')
                    cb('⚠ FAILED_PRECONDITION (code 400): ')
                    cb('User location is not supported for the API use.\n')
                return {'result': {'usage': {}}}

            emitted: list[str] = []
            ch._initialized = True
            ch.proc = object()
            ch.reset = _fake_reset
            ch._call = _err_call
            with self.assertRaises(channels.AgyChannelError) as ctx:
                await ch.run_turn('s1', 'model-beta-high', 'ping', emitted.append, effort='high')
            self.assertTrue(ctx.exception.channel_reset)
            self.assertIn('FAILED_PRECONDITION', str(ctx.exception))
            self.assertEqual(emitted, [])
            self.assertEqual(reset_calls, 1)
        finally:
            await ch.close()

    async def test_agy_warning_prefix_with_real_usage_flushes_and_succeeds(self):
        ch = channels.AgyChannel()
        try:
            reset_calls = 0

            async def _fake_reset():
                nonlocal reset_calls
                reset_calls += 1

            async def _ok_call(method, params, timeout=90.0):
                cb = ch._chunks.get(params.get('sessionId'))
                if cb:
                    cb('⚠ ')
                    cb('高风险操作提示，请先核实')
                return {'result': {'usage': {'inputTokens': 100, 'outputTokens': 20}}}

            emitted: list[str] = []
            ch._initialized = True
            ch.proc = object()
            ch.reset = _fake_reset
            ch._call = _ok_call
            res = await ch.run_turn('s1', 'model-beta-high', 'ping', emitted.append, effort='high')
            self.assertEqual(reset_calls, 0)
            self.assertEqual(''.join(emitted), '⚠ 高风险操作提示，请先核实')
            self.assertEqual(res['text'], '⚠ 高风险操作提示，请先核实')
            self.assertEqual(res['usage'], {'inputTokens': 100, 'outputTokens': 20})
        finally:
            ch.proc = None
            await ch.close()

    async def test_agy_normal_stream_emits_immediately(self):
        ch = channels.AgyChannel()
        try:
            emitted: list[str] = []

            async def _ok_call(method, params, timeout=90.0):
                cb = ch._chunks.get(params.get('sessionId'))
                if cb:
                    cb('FOCUS: 核查\n')
                    cb('SILENT')
                return {'result': {'usage': {'inputTokens': 50, 'outputTokens': 5}}}

            ch._initialized = True
            ch.proc = None
            ch._call = _ok_call
            res = await ch.run_turn('s1', 'model-beta-high', 'ping', emitted.append, effort='high')
            self.assertEqual(emitted, ['FOCUS: 核查\n', 'SILENT'])
            self.assertEqual(res['text'], 'FOCUS: 核查\nSILENT')
        finally:
            ch.proc = None
            await ch.close()

    async def test_agy_call_formats_rpc_error_and_close_cleans_tempdirs(self):
        ch = channels.AgyChannel()
        work_path = Path(ch.work_dir.name)
        gem_path = Path(ch.gem_dir.name)
        try:
            async def _fake_send(obj):
                fut = ch._pending.get(obj['id'])
                if fut and not fut.done():
                    fut.set_result({'id': obj['id'], 'error': {'code': -32002, 'message': 'Session not found'}})

            ch._send = lambda obj: asyncio.get_running_loop().create_task(_fake_send(obj))
            with self.assertRaises(RuntimeError) as ctx:
                await ch._call('session/prompt', {'sessionId': 's1'}, timeout=5.0)
            self.assertEqual(str(ctx.exception), '[-32002] Session not found')
            self.assertNotIn("{'code'", str(ctx.exception))
        finally:
            ch.proc = None
            await ch.close()
        self.assertFalse(work_path.exists())
        self.assertFalse(gem_path.exists())

    async def test_agy_open_thread_injects_contract_once_and_preserves_on_failure(self):
        ch = channels.AgyChannel()
        sent_prompts: list[str] = []
        mode = ['fail']
        try:
            async def _fake_open_session(model, *, force_low=False, effort=None):
                return 's-contract'

            async def _fake_call(method, params, timeout=90.0):
                sent_prompts.append(params['prompt'][0]['text'])
                if mode[0] == 'fail':
                    raise RuntimeError('transient boom')
                return {'result': {'usage': {'inputTokens': 10, 'outputTokens': 2}}}

            ch._initialized = True
            ch.proc = None
            ch.open_session = _fake_open_session
            ch._call = _fake_call

            tid = await ch.open_thread('model-beta-high', 'SYS_CONTRACT', effort='high')
            self.assertEqual(tid, 's-contract')

            # First turn fails -> contract MUST stay pending
            with self.assertRaises(RuntimeError):
                await ch.run_turn(tid, 'model-beta-high', 'FIRST_PKT', None, effort='high')
            self.assertTrue(sent_prompts[-1].startswith('SYS_CONTRACT\n\nFIRST_PKT'))

            # Retry succeeds -> contract injected and consumed; response exposes unified 'tid'
            mode[0] = 'ok'
            r1 = await ch.run_turn(tid, 'model-beta-high', 'RETRY_PKT', None, effort='high')
            self.assertEqual(r1['tid'], 's-contract')
            self.assertEqual(r1['sid'], 's-contract')
            self.assertEqual(sent_prompts[-1], 'SYS_CONTRACT\n\nRETRY_PKT')

            # Second turn -> NO duplicate contract prefix
            r2 = await ch.run_turn(tid, 'model-beta-high', 'SECOND_PKT', None, effort='high')
            self.assertEqual(r2['tid'], 's-contract')
            self.assertEqual(sent_prompts[-1], 'SECOND_PKT')

            # Unified lifecycle interface across all 3 concrete channel classes
            oai = channels.OpenAICompatChannel('http://127.0.0.1:9/v1', 'k')
            for cls_obj in (ch, channels.CodexChannel(), oai):
                for m in ('open_thread', 'run_turn', 'reset', 'close'):
                    self.assertTrue(callable(getattr(cls_obj, m)))
                if cls_obj is not ch:
                    await cls_obj.reset()
                    await cls_obj.close()
        finally:
            ch.proc = None
            await ch.close()


if __name__ == '__main__':
    unittest.main()
