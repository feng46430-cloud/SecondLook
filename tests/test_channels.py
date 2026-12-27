"""Offline tests for CodexChannel exact per-turn tokenUsage.total delta accounting."""
import asyncio
import importlib.util
import json
from pathlib import Path
import shutil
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
        self.assertIn('serena', channels._AGY_OBSERVER_AGENT_MD)
        self.assertNotIn('tools: []', channels._AGY_OBSERVER_AGENT_MD)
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
            agent_txt = agent_file.read_text(encoding='utf-8')
            self.assertNotIn('tools: []', agent_txt)
            self.assertIn('serena', agent_txt)
            self.assertTrue(settings_file.is_file())
            settings_txt = settings_file.read_text(encoding='utf-8')
            self.assertIn('write_file(*)', settings_txt)
            self.assertIn('command(*)', settings_txt)
            self.assertNotIn('read_file(*)', settings_txt)
            self.assertIn('--agent', captured_cmd)
            self.assertIn('observer', captured_cmd)

            captured_calls.clear()
            with (
                mock.patch.object(channels, '_find_serena', return_value='serena'),
                mock.patch.object(channels, '_filesystem_mcp_spec', return_value=('node', ['fake-fs-index.js', '--read-only', '--confine-roots', str(groot)])),
            ):
                await ch.open_session('model-beta-high', effort='high')
            new_calls = [p for m, p in captured_calls if m == 'session/new']
            self.assertEqual(len(new_calls), 1)
            serena_servers = [s for s in (new_calls[0].get('mcpServers') or []) if s.get('name') == 'serena']
            self.assertEqual(len(serena_servers), 1)
            serena_args = serena_servers[0].get('args') or []
            self.assertIn('--context', serena_args)
            ctx_path = Path(serena_args[serena_args.index('--context') + 1])
            self.assertTrue(ctx_path.is_file())
            ctx_txt = ctx_path.read_text(encoding='utf-8')
            listed_tools = [ln.strip()[2:].strip() for ln in ctx_txt.splitlines() if ln.strip().startswith('- ')]
            self.assertEqual(set(listed_tools), set(channels._SERENA_RO_TOOLS))
            fs_servers = [s for s in (new_calls[0].get('mcpServers') or []) if s.get('name') == 'filesystem']
            self.assertEqual(len(fs_servers), 1)
            fs_args = fs_servers[0].get('args') or []
            self.assertIn('--read-only', fs_args)
            self.assertIn('--confine-roots', fs_args)
            self.assertEqual(
                channels._MCP_RO_GATES,
                {'serena': None, 'filesystem': None, 'context7': None, 'git': None, 'local-tools': None},
            )
            git_servers = [s for s in (new_calls[0].get('mcpServers') or []) if s.get('name') == 'git']
            if channels._git_mcp_spec() is not None:
                self.assertEqual(len(git_servers), 1)
                git_env_map = {e['name']: e['value'] for e in (git_servers[0].get('env') or [])}
                self.assertEqual(git_env_map.get('GIT_READ_ONLY'), 'true')
            mode_calls = [p for m, p in captured_calls if m == 'session/set_config_option' and p.get('configId') == 'mode']
            self.assertEqual(len(mode_calls), 1)
            self.assertEqual(mode_calls[0]['value'], 'default')
            eff_calls = [p for m, p in captured_calls if m == 'session/set_config_option' and p.get('configId') == 'thought_level']
            self.assertEqual(eff_calls[0]['value'], 'high')
        finally:
            asyncio.create_subprocess_exec = orig_exec
            await ch.close()

    async def test_agy_permission_validation_and_codex_enabled_tools_and_status(self):
        # 1. AgyChannel._read: server-locked read-only MCPs (gate=None) allow all server tools including list_directory,
        # while malformed args, unmounted servers, and native write/exec tools are cancelled & logged.
        ch = channels.AgyChannel()
        sent_msgs: list[dict] = []
        ch._send_to = lambda _target, msg: sent_msgs.append(msg)

        msgs = [
            # Malformed string args must be rejected cleanly (no AttributeError)
            {'id': 1, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': 'not-a-dict'}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            # Read-only filesystem tools (server-locked via --read-only --confine-roots) must ALL be approved
            {'id': 2, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'filesystem', 'ToolName': 'list_directory'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 3, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'filesystem', 'ToolName': 'read_text_file'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            # Allowed serena read_file must be approved
            {'id': 4, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'serena', 'ToolName': 'read_file'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            # Server-locked read-only git tools must be approved
            {'id': 5, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'git', 'ToolName': 'git_log'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 6, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'git', 'ToolName': 'git_blame'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            # Unmounted/unknown MCP server must be rejected
            {'id': 7, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'evil-mcp', 'ToolName': 'anything'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            # Read-only local-tools peek and native read-only web lookup approved; native write/exec cancelled
            {'id': 8, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'local-tools', 'ToolName': 'local_peek_sessions'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 9, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'search_web', 'args': {'query': 'test'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 10, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'read_url', 'args': {'url': 'https://example.com'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 13, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'read_file', 'args': {'Path': 'FALSIFIED_ROUTES.md'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 11, 'method': 'session/request_permission', 'params': {'sessionId': 'agy-sid-deny-test', 'toolCall': {'name': 'write_file', 'args': {'Path': 'x'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 12, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'ls'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
        ]

        class _FakeStdout:
            def __init__(self, lines):
                self._lines = list(lines)

            async def readline(self):
                return self._lines.pop(0) if self._lines else b''

            async def readuntil(self, separator=b'\n'):
                del separator
                if not self._lines:
                    raise asyncio.IncompleteReadError(b'', None)
                return self._lines.pop(0)

        class _FakeTarget:
            returncode = None
            stdout = _FakeStdout([(json.dumps(m) + '\n').encode('utf-8') for m in msgs])

        ch.proc = _FakeTarget()
        denied_events: list[dict] = []
        with mock.patch.object(channels.trace_log, 'log_event', side_effect=lambda *a, **kw: denied_events.append({'args': a, 'session_id': kw.get('session_id'), 'data': kw.get('data')})):
            await ch._read(ch.proc)
        outcomes = {m['id']: m['result']['outcome']['outcome'] for m in sent_msgs}
        self.assertEqual(outcomes, {
            1: 'cancelled', 2: 'selected', 3: 'selected', 4: 'selected',
            5: 'selected', 6: 'selected', 7: 'cancelled', 8: 'selected',
            9: 'selected', 10: 'selected', 11: 'cancelled', 12: 'cancelled',
            13: 'selected',
        })
        self.assertEqual(ch.permission_requests, 4)
        denied_only = [e for e in denied_events if e['args'][2] == 'agy_permission_denied']
        self.assertEqual(len(denied_only), 4)
        self.assertTrue(any(e['data'].get('tool') == 'write_file' and e['session_id'] == 'agy-sid-deny-test' for e in denied_only))
        await ch.close()

        # 1b. Switchable internal read-only gate ON: turning on a single gate entry filters AGY calls without per-tool patches
        ch_gated = channels.AgyChannel()
        gated_msgs_out: list[dict] = []
        ch_gated._send_to = lambda _target, msg: gated_msgs_out.append(msg)
        gated_in = [
            {'id': 1, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'git', 'ToolName': 'git_log'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
            {'id': 2, 'method': 'session/request_permission', 'params': {'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'git', 'ToolName': 'git_commit'}}, 'options': [{'optionId': 'ok', 'kind': 'allow_once'}]}},
        ]
        ch_gated.proc = type('_T', (), {'returncode': None, 'stdout': _FakeStdout([(json.dumps(m) + '\n').encode('utf-8') for m in gated_in])})()
        with mock.patch.dict(channels._MCP_RO_GATES, {'git': ('git_status', 'git_log')}):
            await ch_gated._read(ch_gated.proc)
        self.assertEqual({m['id']: m['result']['outcome']['outcome'] for m in gated_msgs_out}, {1: 'selected', 2: 'cancelled'})
        await ch_gated.close()

        # 2. CodexChannel.start: passes GIT_READ_ONLY=true, omits redundant enabled_tools when gate=None,
        # and automatically injects enabled_tools when the unified gate is enabled for a server.
        cdx = channels.CodexChannel('.codex-test')
        cdx_cmd: list[str] = []

        class _CdxFakeProc:
            returncode = None
            stdin = None
            stdout = None

            def terminate(self):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            async def wait(self):
                return 0

        async def _cdx_exec(*cmd, **kwargs):
            cdx_cmd.extend(str(x) for x in cmd)
            return _CdxFakeProc()

        async def _cdx_read(proc=None):
            await asyncio.sleep(0)

        async def _cdx_call(method, **kwargs):
            return {}

        cdx._read = _cdx_read
        cdx._call = _cdx_call
        import tempfile
        fake_git_spec = ('node', ['fake-git-index.js'], {'GIT_READ_ONLY': 'true', 'DO_NOT_TRACK': '1'})
        with (
            tempfile.TemporaryDirectory() as fake_home,
            mock.patch.object(channels.locator, 'codex_home', return_value=Path(fake_home)),
            mock.patch.object(asyncio, 'create_subprocess_exec', side_effect=_cdx_exec),
            mock.patch.object(channels.locator, 'codex_cli_path', return_value='fake-codex'),
            mock.patch.object(channels, '_find_serena', return_value='fake-serena'),
            mock.patch.object(channels, '_filesystem_mcp_spec', return_value=('node', ['index.js', '--read-only'])),
            mock.patch.object(channels, '_git_mcp_spec', return_value=fake_git_spec),
            mock.patch.object(channels, '_local_tools_mcp_spec', return_value=('python', ['-I', 'fake_lt.py'])),
        ):
            await cdx.start()
        try:
            self.assertIn('web_search="live"', cdx_cmd)
            self.assertNotIn('web_search="disabled"', cdx_cmd)
            self.assertIn('mcp_servers.git.env.GIT_READ_ONLY="true"', cdx_cmd)
            self.assertIn('mcp_servers.git.env.DO_NOT_TRACK="1"', cdx_cmd)
            # Default gates are OFF -> no redundant enabled_tools injected
            self.assertFalse(any('.enabled_tools=' in x for x in cdx_cmd))
        finally:
            await cdx.close()

        # 2a. With unified gate ON for git, CodexChannel automatically injects enabled_tools from the single gate
        cdx_gated = channels.CodexChannel('.codex-test')
        cdx_gated_cmd: list[str] = []

        async def _cdx_exec_gated(*cmd, **kwargs):
            cdx_gated_cmd.extend(str(x) for x in cmd)
            return _CdxFakeProc()

        cdx_gated._read = _cdx_read
        cdx_gated._call = _cdx_call
        with (
            tempfile.TemporaryDirectory() as fake_home,
            mock.patch.dict(channels._MCP_RO_GATES, {'git': ('git_status', 'git_log')}),
            mock.patch.object(channels.locator, 'codex_home', return_value=Path(fake_home)),
            mock.patch.object(asyncio, 'create_subprocess_exec', side_effect=_cdx_exec_gated),
            mock.patch.object(channels.locator, 'codex_cli_path', return_value='fake-codex'),
            mock.patch.object(channels, '_find_serena', return_value='fake-serena'),
            mock.patch.object(channels, '_filesystem_mcp_spec', return_value=('node', ['index.js', '--read-only'])),
            mock.patch.object(channels, '_git_mcp_spec', return_value=fake_git_spec),
            mock.patch.object(channels, '_local_tools_mcp_spec', return_value=('python', ['-I', 'fake_lt.py'])),
        ):
            await cdx_gated.start()
        try:
            git_et_arg = next(x for x in cdx_gated_cmd if 'mcp_servers.git.enabled_tools=' in x)
            self.assertEqual(json.loads(git_et_arg.split('=', 1)[1]), ['git_status', 'git_log'])
            self.assertFalse(any('mcp_servers.filesystem.enabled_tools=' in x for x in cdx_gated_cmd))
        finally:
            await cdx_gated.close()

        # 2b. Missing optional git MCP / local-tools must NOT block CodexChannel.start() or inherit host git MCP
        cdx_nogit = channels.CodexChannel('.codex-test')
        cdx_nogit_cmd: list[str] = []

        async def _cdx_exec_nogit(*cmd, **kwargs):
            cdx_nogit_cmd.extend(str(x) for x in cmd)
            return _CdxFakeProc()

        cdx_nogit._read = _cdx_read
        cdx_nogit._call = _cdx_call
        with (
            tempfile.TemporaryDirectory() as fake_home,
            mock.patch.object(channels.locator, 'codex_home', return_value=Path(fake_home)),
            mock.patch.object(asyncio, 'create_subprocess_exec', side_effect=_cdx_exec_nogit),
            mock.patch.object(channels.locator, 'codex_cli_path', return_value='fake-codex'),
            mock.patch.object(channels, '_find_serena', return_value='fake-serena'),
            mock.patch.object(channels, '_filesystem_mcp_spec', return_value=('node', ['index.js', '--read-only'])),
            mock.patch.object(channels, '_git_mcp_spec', return_value=None),
            mock.patch.object(channels, '_local_tools_mcp_spec', return_value=None),
        ):
            (Path(fake_home) / 'config.toml').write_text(
                '[mcp_servers.git]\ncommand = "host-git"\n[mcp_servers.local-tools]\ncommand = "host-lt"\n',
                encoding='utf-8',
            )
            await cdx_nogit.start()
        try:
            self.assertIn('mcp_servers.git.enabled=false', cdx_nogit_cmd)
            self.assertFalse(any('mcp_servers.git.enabled=true' in x for x in cdx_nogit_cmd))
            self.assertIn('mcp_servers.local-tools.enabled=false', cdx_nogit_cmd)
            self.assertFalse(any('mcp_servers.local-tools.enabled=true' in x for x in cdx_nogit_cmd))
        finally:
            await cdx_nogit.close()

        # 3. CodexChannel.run_turn counts only explicit successful terminal mcpToolCall statuses
        cdx2 = channels.CodexChannel('.codex-test')
        q = asyncio.Queue()
        cdx2._events['t1'] = q
        cdx2._initialized = True
        cdx2.proc = _CdxFakeProc()

        async def _emit_after_start(method, **kwargs):
            active_q = cdx2._events['t1']
            for it in (
                {'type': 'mcpToolCall', 'status': 'completed'},
                {'type': 'mcpToolCall', 'status': 'failed'},
                {'type': 'mcpToolCall', 'status': 'cancelled'},
                {'type': 'mcpToolCall'},  # missing status MUST NOT count
                {'type': 'mcpToolCall', 'status': 'completed', 'error': 'boom'},
                {'type': 'mcpToolCall', 'status': 'succeeded'},
            ):
                active_q.put_nowait(('item/completed', {'item': it}))
            active_q.put_nowait(('turn/completed', {'turn': {'status': 'completed'}}))
            return {'turn': {'id': 'turn-1'}}

        cdx2._call = _emit_after_start
        res = await cdx2.run_turn('t1', 'gpt-test', 'hi', lambda _d: None, idle_timeout_s=5.0)
        self.assertEqual(res['tool_call_count'], 2)
        await cdx2.close()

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
            async def _fake_open_session(model, *, force_low=False, effort=None, ctx_key=''):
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


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _has_fs_mcp() -> bool:
    try:
        channels._find_filesystem_mcp()
        return True
    except (FileNotFoundError, OSError):
        return False


def _has_local_tools_mcp() -> bool:
    try:
        return channels._local_tools_mcp_spec() is not None
    except Exception:
        return False


def _has_git_mcp() -> bool:
    try:
        return channels._git_mcp_spec() is not None
    except Exception:
        return False


def _has_codex_cli() -> bool:
    try:
        return bool(shutil.which('codex')) or Path(channels.locator.codex_cli_path()).is_file()
    except Exception:
        return False


def _has_agy_cli() -> bool:
    try:
        return Path(channels.locator.agy_cli_path()).is_file()
    except Exception:
        return False


class RealReadOnlyMcpAndLifecycleE2ETests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(_has_module('mcp') and _has_local_tools_mcp(), 'requires mcp and local-tools MCP')
    async def test_local_tools_mcp_real_readonly_peek_and_reclaim(self):
        import os
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        spec = channels._local_tools_mcp_spec()
        self.assertIsNotNone(spec, 'local-tools MCP must be resolvable on this machine')
        lt_cmd, lt_args = spec
        env = {**os.environ, 'LOCAL_TOOLS_MCP_NO_LOG': '1'}
        params = StdioServerParameters(command=lt_cmd, args=lt_args, env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as sess:
                await sess.initialize()
                tl = await sess.list_tools()
                names = {t.name for t in tl.tools}
                self.assertEqual(names, {'local_peek_sessions'})
                res = await sess.call_tool('local_peek_sessions', {'action': 'list', 'limit': 2})
                self.assertFalse(res.is_error)
                self.assertTrue(res.content and len(res.content[0].text) > 0)

    @unittest.skipUnless(_has_module('mcp') and _has_git_mcp(), 'requires mcp and @cyanheads/git-mcp-server')
    async def test_git_mcp_real_readonly_multi_repo_and_reclaim(self):
        import subprocess
        import tempfile
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        repo_main = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix='sl-git-e2e-') as td:
            repo2 = Path(td) / 'second_repo'
            repo2.mkdir()
            (repo2 / 'billing.py').write_text('def charge():\n    return "idempotent"\n', encoding='utf-8')
            git_env = {
                **__import__('os').environ,
                'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@local',
                'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@local',
            }
            subprocess.check_call(['git', 'init', '-b', 'main'], cwd=repo2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.check_call(['git', 'add', 'billing.py'], cwd=repo2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.check_call(
                ['git', 'commit', '-m', 'guard: keep idempotent check because retries can double-charge'],
                cwd=repo2, env=git_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

            def _git_pids() -> set[int]:
                raw = subprocess.check_output(
                    [
                        'powershell', '-NoProfile', '-Command',
                        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | Where-Object { $_.CommandLine -like '*git-mcp-server*' } | Select-Object -ExpandProperty ProcessId",
                    ],
                    text=True,
                ).strip()
                return {int(tok) for tok in raw.splitlines() if tok.strip().isdigit()}

            git_spec = channels._git_mcp_spec()
            self.assertIsNotNone(git_spec, '@cyanheads/git-mcp-server must be installed for live E2E verification')
            assert git_spec is not None
            git_cmd, git_args, git_env_override = git_spec
            pids_before = _git_pids()
            params = StdioServerParameters(
                command=git_cmd,
                args=git_args,
                env={**__import__('os').environ, **git_env_override},
            )
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as sess:
                    await sess.initialize()
                    tl = await sess.list_tools()
                    names = {t.name for t in tl.tools}
                    expected_ro = {
                        'git_set_working_dir', 'git_status', 'git_diff', 'git_log',
                        'git_show', 'git_blame', 'git_reflog', 'git_list_refs', 'git_changelog_analyze',
                    }
                    self.assertEqual(names, expected_ro)
                    for forbidden in (
                        'git_add', 'git_commit', 'git_reset', 'git_restore', 'git_clean',
                        'git_switch', 'git_branch', 'git_push', 'git_merge', 'git_rebase', 'git_worktree',
                    ):
                        self.assertNotIn(forbidden, names)

                    r_log1 = await sess.call_tool('git_log', {'path': str(repo_main), 'limit': 2})
                    self.assertFalse(r_log1.is_error)
                    self.assertIn('Hash', r_log1.content[0].text)

                    r_show1 = await sess.call_tool('git_show', {'path': str(repo_main), 'ref': 'HEAD'})
                    self.assertFalse(r_show1.is_error)
                    self.assertTrue(len(r_show1.content[0].text) > 20)

                    # Same server instance switches cleanly to a second repo via path
                    r_log2 = await sess.call_tool('git_log', {'path': str(repo2), 'limit': 2})
                    self.assertFalse(r_log2.is_error)
                    self.assertIn('double-charge', r_log2.content[0].text)

                    r_show2 = await sess.call_tool('git_show', {'path': str(repo2), 'ref': 'HEAD'})
                    self.assertFalse(r_show2.is_error)
                    self.assertIn('idempotent', r_show2.content[0].text)

                    # Direct write call must be rejected by server read-only mode
                    with self.assertRaises(Exception):
                        res_w = await sess.call_tool('git_commit', {'path': str(repo2), 'message': 'must fail'})
                        if res_w.is_error:
                            raise RuntimeError(res_w.content[0].text)

            # Confirm zero NEW orphaned git-mcp-server node.exe processes leaked by this test
            await asyncio.sleep(0.2)
            leaked = _git_pids() - pids_before
            self.assertEqual(leaked, set(), f'Expected 0 leaked git-mcp-server node.exe PIDs, got {leaked}')

    @unittest.skipUnless(_has_module('mcp') and shutil.which('serena') is not None, 'requires mcp and serena')
    async def test_serena_real_init_activate_read_zero_repo_and_global_pollution(self):
        import re
        import tempfile
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        global_cfg = Path.home() / '.serena' / 'serena_config.yml'
        cfg_before = global_cfg.read_text(encoding='utf-8') if global_cfg.is_file() else None
        with tempfile.TemporaryDirectory(prefix='sl-serena-e2e-') as td:
            root = Path(td)
            unreg_proj = root / 'unreg_proj'
            unreg_proj.mkdir()
            (unreg_proj / 'hello.py').write_text('def greet():\n    return "HELLO_UNREG_42"\n', encoding='utf-8')
            (unreg_proj / 'broken.py').write_text('def bad():\n    return undefined_symbol_xyz\n', encoding='utf-8')

            cfg_proj = root / 'cfg_proj'
            (cfg_proj / '.serena').mkdir(parents=True)
            (cfg_proj / 'app.py').write_text('def check():\n    return "HELLO_CFG_99"\n', encoding='utf-8')

            work_dir = root / 'work'
            work_dir.mkdir()
            serena_home = channels._serena_home_dir(str(work_dir))
            args = channels._serena_mcp_args(str(work_dir))
            env = {**__import__('os').environ, 'SERENA_HOME': serena_home}
            params = StdioServerParameters(command=channels._find_serena(), args=args, env=env)
            orig_proj_yml = ''
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as sess:
                    await sess.initialize()
                    r0 = await sess.call_tool('initial_instructions', {})
                    self.assertFalse(r0.is_error)
                    t0 = r0.content[0].text
                    m = re.search(r'session id is `([^`]+)`', t0)
                    self.assertIsNotNone(m, 'initial_instructions must return a session id')
                    sid = m.group(1)

                    r1 = await sess.call_tool('activate_project', {'project': str(unreg_proj), 'session': sid})
                    self.assertFalse(r1.is_error)
                    r1_read = await sess.call_tool('read_file', {'relative_path': 'hello.py'})
                    self.assertFalse(r1_read.is_error)
                    self.assertIn('HELLO_UNREG_42', r1_read.content[0].text)
                    r1_diag = await sess.call_tool('get_diagnostics_for_file', {'relative_path': 'broken.py'})
                    self.assertFalse(r1_diag.is_error)
                    self.assertIn('undefined_symbol_xyz', r1_diag.content[0].text)

                    # Reuse a complete Serena 2.1.0 project.yml fixture so we verify no overwrite occurs on valid configs
                    gen_yml = Path(serena_home) / 'projects' / 'unreg_proj' / 'project.yml'
                    self.assertTrue(gen_yml.is_file())
                    orig_proj_yml = gen_yml.read_text(encoding='utf-8').replace('unreg_proj', 'cfg_proj')
                    (cfg_proj / '.serena' / 'project.yml').write_text(orig_proj_yml, encoding='utf-8')

                    r2 = await sess.call_tool('activate_project', {'project': str(cfg_proj), 'session': sid})
                    self.assertFalse(r2.is_error)
                    r2_read = await sess.call_tool('read_file', {'relative_path': 'app.py'})
                    self.assertFalse(r2_read.is_error)
                    self.assertIn('HELLO_CFG_99', r2_read.content[0].text)

            self.assertFalse((unreg_proj / '.serena').exists(), 'must not write .serena/ into uninitialized repo')
            self.assertEqual((cfg_proj / '.serena' / 'project.yml').read_text(encoding='utf-8'), orig_proj_yml)
            cfg_after = global_cfg.read_text(encoding='utf-8') if global_cfg.is_file() else None
            self.assertEqual(cfg_after, cfg_before, 'must not mutate global ~/.serena/serena_config.yml')

    @staticmethod
    def _tree_pids(root_pid: int) -> dict[int, str]:
        import subprocess
        ps = (
            '$all = Get-CimInstance Win32_Process; '
            '$v = [System.Collections.Generic.HashSet[int]]::new(); '
            '$q = [System.Collections.Generic.Queue[int]]::new(); '
            f'[void]$v.Add({root_pid}); $q.Enqueue({root_pid}); '
            '$out = @(); '
            'while ($q.Count -gt 0) { '
            '$p0 = $q.Dequeue(); '
            'foreach ($ch in ($all | Where-Object { $_.ParentProcessId -eq $p0 })) { '
            'if ($v.Add([int]$ch.ProcessId)) { $q.Enqueue([int]$ch.ProcessId); $out += "$($ch.ProcessId):$($ch.CreationDate.Ticks)" } '
            '} }; $out -join ","'
        )
        raw = subprocess.check_output(['powershell', '-NoProfile', '-Command', ps], text=True).strip()
        out: dict[int, str] = {}
        for tok in raw.split(','):
            if ':' in tok:
                pid_s, ticks_s = tok.split(':', 1)
                if pid_s.isdigit():
                    out[int(pid_s)] = ticks_s
        return out

    @staticmethod
    def _alive_with_ticks(pid_map: dict[int, str]) -> list[int]:
        import subprocess
        if not pid_map:
            return []
        checks = ','.join(str(pid) for pid in pid_map)
        ps = (
            f'$ids = @({checks}); '
            '$out = @(); '
            'foreach ($id in $ids) { '
            '$p = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue; '
            'if ($p) { $out += "$id`:$($p.CreationDate.Ticks)" } }; '
            '$out -join ","'
        )
        raw = subprocess.check_output(['powershell', '-NoProfile', '-Command', ps], text=True).strip()
        alive: list[int] = []
        for tok in raw.split(','):
            if ':' in tok:
                pid_s, ticks_s = tok.split(':', 1)
                if pid_s.isdigit() and pid_map.get(int(pid_s)) == ticks_s:
                    alive.append(int(pid_s))
        return alive

    @unittest.skipUnless(_has_codex_cli() and shutil.which('serena') is not None and _has_fs_mcp(), 'requires codex CLI, serena, and filesystem MCP')
    async def test_codex_channel_close_thread_reclaims_mcp_descendants_and_isolates_sqlite(self):
        import sqlite3

        ch = channels.CodexChannel(codex_profile='.codex')
        try:
            await ch.start()
            root_pid = ch.proc.pid
            t1 = await ch.open_thread('codex-beta', 'sys')
            await asyncio.sleep(1.5)
            p_after_t1 = self._tree_pids(root_pid)
            self.assertGreaterEqual(len(p_after_t1), 2)

            t2 = await ch.open_thread('codex-beta', 'sys')
            await asyncio.sleep(1.5)
            p_after_t2 = self._tree_pids(root_pid)
            t2_new_pids = {pid: tk for pid, tk in p_after_t2.items() if pid not in p_after_t1}
            self.assertGreaterEqual(len(t2_new_pids), 2)

            # Verify close_thread(t1) unloads t1 and terminates every PID spawned for t1
            await ch.close_thread(t1)
            await asyncio.sleep(1.5)
            loaded = await ch._call('thread/loaded/list')
            self.assertEqual(loaded.get('data'), [t2])
            self.assertEqual(self._alive_with_ticks(p_after_t1), [], f't1 MCP descendants still alive: {p_after_t1}')

            iso_db = Path(ch.work_dir.name) / 'codex_sqlite' / 'state_5.sqlite'
            self.assertTrue(iso_db.is_file(), 'isolated sqlite_home must hold state_5.sqlite')
            serena_logs = list((Path(ch.work_dir.name) / 'serena_home' / 'logs').rglob('*.txt'))
            self.assertTrue(serena_logs, 'codex.exe must pass SERENA_HOME to spawned serena MCP child')
            mcp_st = await ch._call('mcpServerStatus/list', timeout=20.0)
            c7_entry = next((s for s in (mcp_st.get('data') or []) if s.get('name') == 'context7'), None)
            self.assertIsNotNone(c7_entry, 'context7 remote MCP must be registered on CodexChannel')
            self.assertEqual(sorted((c7_entry.get('tools') or {}).keys()), ['query-docs', 'resolve-library-id'])
            real_db = Path.home() / '.codex' / 'state_5.sqlite'
            if real_db.is_file():
                con = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
                try:
                    found = con.execute(
                        'SELECT id FROM threads WHERE id IN (?, ?)', (t1, t2),
                    ).fetchall()
                finally:
                    con.close()
                self.assertEqual(found, [], 'companion threads must never leak into ~/.codex/state_5.sqlite')
        finally:
            await ch.close()

    async def test_iter_json_lines_handles_over_32mb_and_fails_oversized_rpc_id(self) -> None:
        # 1. Valid 34 MB single JSON line exceeds StreamReader's default 32 MB limit yet parses intact
        reader = asyncio.StreamReader(limit=1024)
        big_payload = json.dumps({'id': 7, 'result': {'blob': 'a' * (34 * 1024 * 1024)}}).encode('utf-8') + b'\n'
        reader.feed_data(big_payload)
        reader.feed_eof()
        got = [ln async for ln in channels._iter_json_lines(reader, provider='Codex')]
        self.assertEqual(len(got), 1)
        parsed = json.loads(got[0])
        self.assertEqual(parsed['id'], 7)
        self.assertEqual(len(parsed['result']['blob']), 34 * 1024 * 1024)

        # 2. Oversized line > max_line_bytes fails matching RPC id immediately and keeps reading next normal line
        reader2 = asyncio.StreamReader(limit=1024)
        oversized_line = b'{"id": 42, "result": "' + (b'x' * (80 * 1024)) + b'"}\n'
        normal_line = b'{"id": 43, "result": {"ok": true}}\n'
        reader2.feed_data(oversized_line + normal_line)
        reader2.feed_eof()
        pending: dict[int, asyncio.Future] = {42: asyncio.get_running_loop().create_future()}
        def _on_ov(head: bytes, total: int) -> None:
            rid = channels._extract_rpc_id_from_head(head)
            if rid is not None and (fut := pending.pop(rid, None)) and not fut.done():
                fut.set_exception(RuntimeError(f'oversized ({total})'))
        fut42 = pending[42]
        got2 = [ln async for ln in channels._iter_json_lines(reader2, provider='Codex', max_line_bytes=64 * 1024, on_oversized=_on_ov)]
        self.assertTrue(fut42.done())
        with self.assertRaises(RuntimeError):
            fut42.result()
        self.assertEqual(len(got2), 1)
        self.assertEqual(json.loads(got2[0]), {'id': 43, 'result': {'ok': True}})

    async def test_agy_channel_idle_timeout_keeps_active_turn_alive_and_isolates_timeout(self) -> None:
        ch = channels.AgyChannel()
        ch._initialized = True
        ch._open_sessions.update({'s-active', 's-hung'})
        sent: list[dict] = []
        reset_called = False

        class _FakeProc:
            returncode = None

        ch.proc = _FakeProc()
        ch._send = lambda obj: sent.append(obj)
        orig_call = ch._call
        async def _fake_call(method: str, params: dict, timeout: float = 10.0) -> dict:
            if method == 'session/prompt':
                return await orig_call(method, params, timeout=timeout)
            sent.append({'method': method, 'params': params})
            return {'result': {}}
        async def _fake_reset() -> None:
            nonlocal reset_called
            reset_called = True
        ch._call = _fake_call
        ch.reset = _fake_reset

        # 1. Active updates keep session alive past idle_timeout_s
        async def _pump_activity() -> None:
            for _ in range(3):
                await asyncio.sleep(0.08)
                ch._session_last_activity['s-active'] = channels.time.monotonic()
            for fut in list(ch._pending.values()):
                if not fut.done():
                    fut.set_result({'result': {'usage': {}}})
        pump = asyncio.create_task(_pump_activity())
        res = await ch._call('session/prompt', {'sessionId': 's-active', 'prompt': [{'type': 'text', 'text': 'hi'}]}, timeout=0.18)
        await pump
        self.assertEqual(res, {'result': {'usage': {}}})

        # 2. Truly idle hung session cancels & closes ONLY itself without resetting channel or touching s-active
        with self.assertRaises(channels.AgyChannelError) as ctx:
            await ch.run_turn('s-hung', 'gemini-test', 'hi', None, idle_timeout_s=0.12)
        self.assertFalse(ctx.exception.channel_reset)
        self.assertFalse(reset_called)
        self.assertNotIn('s-hung', ch._open_sessions)
        self.assertIn('s-active', ch._open_sessions)
        self.assertTrue(any(m.get('method') == 'session/cancel' and m['params']['sessionId'] == 's-hung' for m in sent))
        self.assertTrue(any(m.get('method') == 'session/close' and m['params']['sessionId'] == 's-hung' for m in sent))

    @unittest.skipUnless(_has_agy_cli() and shutil.which('serena') is not None and _has_fs_mcp(), 'requires agy CLI, serena, and filesystem MCP')
    async def test_agy_channel_process_per_session_close_reclaims_all_descendants(self) -> None:
        ch = channels.AgyChannel()
        try:
            await ch.start()
            root_pid = ch.proc.pid
            import os
            agy_m = (os.environ.get('SECONDLOOK_E2E_AGY_MODEL') or '').strip()
            if not agy_m:
                self.skipTest('set SECONDLOOK_E2E_AGY_MODEL to run live AGY lifecycle E2E')
            s1 = await ch.open_thread(agy_m, 'read-only')
            await asyncio.sleep(1.5)
            p_after_s1 = self._tree_pids(root_pid)
            self.assertGreaterEqual(len(p_after_s1), 2)

            s2 = await ch.open_thread(agy_m, 'read-only')
            await asyncio.sleep(1.5)
            p_after_s2 = self._tree_pids(root_pid)
            s2_new = {pid: tk for pid, tk in p_after_s2.items() if pid not in p_after_s1}
            self.assertGreaterEqual(len(s2_new), 2)

            await ch.close_thread(s1)
            await asyncio.sleep(1.5)
            self.assertEqual(self._alive_with_ticks(p_after_s1), [], f's1 descendants still alive: {p_after_s1}')

            await ch.close_thread(s2)
            await asyncio.sleep(1.5)
            self.assertEqual(self._alive_with_ticks(s2_new), [], f's2 descendants still alive: {s2_new}')
        finally:
            await ch.close()


if __name__ == '__main__':
    unittest.main()
