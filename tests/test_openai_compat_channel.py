"""Offline tests for official openai-agents powered OpenAICompatChannel."""
import asyncio
import http.server
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

CORE_DIR = str(Path(__file__).resolve().parents[1] / 'core')
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

import channels
import collector
import companion
import surge_models

_HAS_AGENTS = importlib.util.find_spec('agents') is not None
_HAS_OPENAI = importlib.util.find_spec('openai') is not None


def _has_fs_mcp() -> bool:
    try:
        channels._find_filesystem_mcp()
        return True
    except FileNotFoundError:
        return False


class _MockOpenAIServer:
    """Thread-backed loopback HTTP server mimicking OpenAI Chat Completions SSE endpoints."""

    def __init__(self, mode: str = 'normal', spill_target: str = '') -> None:
        self.mode = mode
        self.spill_target = spill_target
        self.requests: list[dict] = []
        self.auth_headers: list[str] = []
        self.paths: list[str] = []
        self.block_event: threading.Event | None = None
        self.entered_event: threading.Event | None = None
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length).decode('utf-8', errors='replace')
                payload = json.loads(raw) if raw else {}
                auth = self.headers.get('Authorization') or ''
                with server_ref._lock:
                    server_ref.requests.append(payload)
                    server_ref.auth_headers.append(auth)
                    server_ref.paths.append(self.path)

                if server_ref.mode == 'auth_error':
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    msg = f'Invalid API key: {auth.replace("Bearer ", "")}'
                    self.wfile.write(json.dumps({'error': {'message': msg}}).encode('utf-8'))
                    return

                if server_ref.mode == 'block_once' and server_ref.block_event is not None:
                    if server_ref.entered_event is not None:
                        server_ref.entered_event.set()
                    server_ref.block_event.wait(timeout=10.0)
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                    self.end_headers()
                    ev = {
                        'id': 'chatcmpl-blk',
                        'object': 'chat.completion.chunk',
                        'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'PARTIAL_BLOCKED'}, 'finish_reason': 'stop'}],
                    }
                    self.wfile.write(f'data: {json.dumps(ev, ensure_ascii=False)}\n\n'.encode('utf-8'))
                    self.wfile.write(b'data: [DONE]\n\n')
                    self.wfile.flush()
                    return

                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.end_headers()

                msgs = payload.get('messages') or []
                has_tool_result = any(isinstance(m, dict) and m.get('role') == 'tool' for m in msgs)

                if server_ref.mode == 'mcp_tool_roundtrip' and not has_tool_result:
                    args_str = json.dumps({'path': server_ref.spill_target}, ensure_ascii=False)
                    events = [
                        {
                            'id': 'chatcmpl-1',
                            'object': 'chat.completion.chunk',
                            'choices': [{
                                'index': 0,
                                'delta': {
                                    'role': 'assistant',
                                    'content': '我先读取一下文件...',
                                    'tool_calls': [{
                                        'index': 0,
                                        'id': 'call_read_1',
                                        'type': 'function',
                                        'function': {'name': 'read_text_file', 'arguments': args_str},
                                    }],
                                },
                                'finish_reason': None,
                            }],
                        },
                        {
                            'id': 'chatcmpl-1',
                            'object': 'chat.completion.chunk',
                            'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}],
                            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120},
                        },
                    ]
                elif server_ref.mode == 'mcp_tool_roundtrip' and has_tool_result:
                    tool_txt = next(str(m.get('content') or '') for m in msgs if isinstance(m, dict) and m.get('role') == 'tool')
                    events = [
                        {
                            'id': 'chatcmpl-2',
                            'object': 'chat.completion.chunk',
                            'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': f'已读取：{tool_txt}'}, 'finish_reason': None}],
                        },
                        {
                            'id': 'chatcmpl-2',
                            'object': 'chat.completion.chunk',
                            'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                            'usage': {'prompt_tokens': 140, 'completion_tokens': 25, 'total_tokens': 165},
                        },
                    ]
                else:
                    reply = 'SILENT'
                    if server_ref.mode == 'opinion':
                        reply = 'OPINION [risk] 兼容核对\n发现潜在风险，请复核。'
                    elif server_ref.mode == 'ask_reply':
                        reply = '这是官方 Agents SDK 兼容通道的回答。'
                    elif server_ref.mode == 'turn_count':
                        reply = f'msgs={len(msgs)}'
                    events = [
                        {
                            'id': 'chatcmpl-std',
                            'object': 'chat.completion.chunk',
                            'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': reply}, 'finish_reason': None}],
                        },
                        {
                            'id': 'chatcmpl-std',
                            'object': 'chat.completion.chunk',
                            'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                            'usage': {
                                'prompt_tokens': 120,
                                'completion_tokens': 30,
                                'total_tokens': 150,
                                'prompt_tokens_details': {'cached_tokens': 80},
                                'completion_tokens_details': {'reasoning_tokens': 18},
                            },
                        },
                    ]

                for ev in events:
                    self.wfile.write(f'data: {json.dumps(ev, ensure_ascii=False)}\n\n'.encode('utf-8'))
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()

        self._httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.base_url = f'http://127.0.0.1:{self._httpd.server_port}/v1'
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class OpenAICompatChannelTests(unittest.TestCase):
    def test_resolve_api_base_url_and_env_key(self):
        self.assertEqual(
            channels._resolve_api_base_url('https://api.deepseek.com/v1/'),
            'https://api.deepseek.com/v1',
        )
        self.assertEqual(
            channels._resolve_api_base_url('https://example.com/api/v3/chat/completions'),
            'https://example.com/api/v3',
        )
        os.environ['SL_TEST_OAI_KEY'] = 'dummy-env-token-999'
        try:
            self.assertEqual(channels._resolve_api_key('$SL_TEST_OAI_KEY'), 'dummy-env-token-999')
            self.assertEqual(channels._resolve_api_key('${SL_TEST_OAI_KEY}'), 'dummy-env-token-999')
            self.assertEqual(channels._resolve_api_key('dummy-plain'), 'dummy-plain')
            self.assertEqual(channels._resolve_api_key(''), '')
        finally:
            os.environ.pop('SL_TEST_OAI_KEY', None)

    @unittest.skipUnless(_HAS_AGENTS and _has_fs_mcp(), 'requires openai-agents and @modelcontextprotocol/server-filesystem')
    def test_agents_sdk_real_filesystem_mcp_roundtrip_and_history_and_close(self):
        with tempfile.TemporaryDirectory() as td:
            spill_dir = Path(td) / 'spill'
            spill_dir.mkdir()
            sample = spill_dir / 'sample_spill.txt'
            sample.write_text('SPILL_TOKEN_7744', encoding='utf-8')
            srv = _MockOpenAIServer(mode='mcp_tool_roundtrip', spill_target=str(sample))
            srv.start()
            prev_spill = os.environ.get('SECONDLOOK_SPILL_DIR')
            os.environ['SECONDLOOK_SPILL_DIR'] = str(spill_dir)
            try:
                async def _run():
                    # Mount ONLY real official filesystem MCP (--read-only --confine-roots, no redundant allowlist)
                    from agents.mcp import MCPServerStdio
                    ch = channels.OpenAICompatChannel(srv.base_url, 'dummy-token-abc123')
                    fs_cmd, fs_args = channels._filesystem_mcp_spec()
                    ch._build_mcp_servers = lambda: [
                        MCPServerStdio(
                            name='filesystem',
                            params={'command': fs_cmd, 'args': fs_args},
                            cache_tools_list=True,
                            client_session_timeout_seconds=30.0,
                        )
                    ]
                    tid = await ch.open_thread('deepseek-chat', 'SYS_CONTRACT')
                    deltas: list[str] = []
                    r1 = await ch.run_turn(tid, 'deepseek-chat', '请读取转储文件', deltas.append)
                    # Second turn on same thread retains history cleanly
                    srv.mode = 'turn_count'
                    r2 = await ch.run_turn(tid, 'deepseek-chat', 'second question', deltas.append)
                    await ch.close()
                    with self.assertRaises(RuntimeError) as closed_ctx:
                        await ch.run_turn(tid, 'deepseek-chat', 'after close', deltas.append)
                    return r1, r2, deltas, str(closed_ctx.exception)

                r1, r2, deltas, closed_err = asyncio.run(_run())
                self.assertIn('SPILL_TOKEN_7744', r1['text'])
                self.assertNotIn('我先读取一下文件', r1['text'])
                self.assertNotIn('我先读取一下文件', ''.join(deltas))
                self.assertIsNone(r1['reasoning_chars'])
                self.assertEqual(r1['tool_call_count'], 1)
                self.assertEqual(r1['usage']['prompt_tokens'], 240)
                self.assertEqual(r1['usage']['completion_tokens'], 45)
                # Ensure filesystem server (--read-only) exposed read-only tools and zero write tools
                tool_names = {
                    t['function']['name']
                    for t in (srv.requests[0].get('tools') or [])
                    if isinstance(t, dict) and isinstance(t.get('function'), dict)
                }
                self.assertTrue({'read_text_file', 'read_media_file', 'get_file_info', 'list_directory'}.issubset(tool_names))
                for forbidden_fs in ('write_file', 'edit_file', 'create_directory', 'move_file'):
                    self.assertNotIn(forbidden_fs, tool_names)
                self.assertEqual(srv.auth_headers[0], 'Bearer dummy-token-abc123')
                # Second turn must carry full history from turn 1 (greater message count & original text)
                self.assertGreater(len(srv.requests[-1].get('messages') or []), len(srv.requests[0].get('messages') or []))
                t2_blob = json.dumps(srv.requests[-1].get('messages') or [], ensure_ascii=False)
                self.assertIn('请读取转储文件', t2_blob)
                self.assertIn('SPILL_TOKEN_7744', t2_blob)
                self.assertEqual(r2['text'], f"msgs={len(srv.requests[-1].get('messages') or [])}")
                self.assertEqual(closed_err, 'channel_closed')
            finally:
                if prev_spill is None:
                    os.environ.pop('SECONDLOOK_SPILL_DIR', None)
                else:
                    os.environ['SECONDLOOK_SPILL_DIR'] = prev_spill
                srv.stop()

    @unittest.skipUnless(_HAS_AGENTS, 'requires openai-agents')
    def test_abort_cancels_inflight_without_partial_history_and_channel_remains_usable(self):
        srv = _MockOpenAIServer(mode='block_once')
        srv.block_event = threading.Event()
        srv.entered_event = threading.Event()
        srv.start()
        try:
            async def _run():
                ch = channels.OpenAICompatChannel(srv.base_url, 'dummy-abort-1')
                ch._build_mcp_servers = lambda: []
                tid = await ch.open_thread('m', 'sys')
                task = asyncio.create_task(ch.run_turn(tid, 'm', 'should_abort_msg', None))
                for _ in range(100):
                    if srv.entered_event.is_set():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(srv.entered_event.is_set())
                ch.abort()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                srv.block_event.set()
                # Aborted turn MUST NOT pollute thread history
                self.assertEqual(ch._threads[tid]['input_items'], [])
                # Same channel & thread remain usable after abort()
                srv.mode = 'turn_count'
                r_ok = await ch.run_turn(tid, 'm', 'after_abort_msg', None)
                await ch.close()
                return r_ok

            r_ok = asyncio.run(_run())
            self.assertEqual(r_ok['text'], 'msgs=2')
            last_msgs = json.dumps(srv.requests[-1].get('messages') or [], ensure_ascii=False)
            self.assertNotIn('should_abort_msg', last_msgs)
            self.assertNotIn('PARTIAL_BLOCKED', last_msgs)
            self.assertIn('after_abort_msg', last_msgs)
        finally:
            srv.block_event.set()
            srv.stop()

    @unittest.skipUnless(_HAS_AGENTS and _HAS_OPENAI, 'requires openai-agents and openai')
    def test_auth_error_propagates_and_build_mcp_servers_configures_both(self):
        import openai
        self.assertFalse(hasattr(channels, '_mask_secret_text'))
        self.assertFalse(hasattr(channels, '_SECRET_TOKEN_RE'))
        with tempfile.TemporaryDirectory() as td:
            srv = _MockOpenAIServer(mode='auth_error')
            srv.start()
            secret = 'custom-non-sk-token-998877'
            try:
                async def _run():
                    ch = channels.OpenAICompatChannel(srv.base_url, secret)
                    fake_git_spec = ('node', ['fake-git-index.js'], {'GIT_READ_ONLY': 'true', 'DO_NOT_TRACK': '1'})
                    with (
                        mock.patch.object(channels, '_find_serena', return_value='serena'),
                        mock.patch.object(channels, '_filesystem_mcp_spec', return_value=('node', ['fake-fs-index.js', '--read-only', '--confine-roots', td])),
                        mock.patch.object(channels, '_git_mcp_spec', return_value=fake_git_spec),
                        mock.patch.object(channels, '_local_tools_mcp_spec', return_value=('python', ['-I', 'fake_lt.py'])),
                    ):
                        servers = ch._build_mcp_servers()
                        with mock.patch.dict(channels._MCP_RO_GATES, {'git': ('git_status', 'git_log')}):
                            gated_servers = ch._build_mcp_servers()
                    self.assertEqual([s.name for s in servers], ['serena', 'filesystem', 'context7', 'git', 'local-tools'])
                    for srv_item in servers:
                        self.assertIsNone(srv_item.tool_filter)
                    self.assertEqual((servers[3].params.env or {}).get('GIT_READ_ONLY'), 'true')
                    self.assertEqual(gated_servers[3].tool_filter['allowed_tool_names'], ['git_status', 'git_log'])
                    self.assertIsNone(gated_servers[1].tool_filter)
                    ch._build_mcp_servers = lambda: []
                    tid = await ch.open_thread('m', 'sys')
                    with self.assertRaises(openai.AuthenticationError) as ctx:
                        await ch.run_turn(tid, 'm', 'hi', None)
                    await ch.close()
                    return ctx.exception

                with mock.patch.dict(os.environ, {'SECONDLOOK_SPILL_DIR': td}):
                    err = asyncio.run(_run())
                self.assertEqual(err.status_code, 401)
                self.assertEqual(
                    companion._classify_channel_error(err, provider='Custom:ds1'),
                    ('第三方接口鉴权失败，请检查密钥', True, True),
                )
                self.assertNotIn(secret, companion._classify_channel_error(err, provider='Custom:ds1')[0])

                class _FakeStatusError(Exception):
                    def __init__(self, status_code: int, message: str):
                        super().__init__(message)
                        self.status_code = status_code

                self.assertEqual(
                    companion._classify_channel_error(_FakeStatusError(403, 'raw-403-secret-body'), provider='Custom:ds1'),
                    ('第三方接口拒绝访问(403)', False, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(_FakeStatusError(404, 'raw-404-secret-body'), provider='Custom:ds1'),
                    ('第三方接口或模型不可用(404)', False, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(_FakeStatusError(429, 'raw-429-secret-body'), provider='Custom:ds1'),
                    ('请求过于频繁，稍后自动重试', False, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(_FakeStatusError(502, 'raw-502-secret-body'), provider='Custom:ds1'),
                    ('上游服务异常(502)，稍后自动重试', False, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(_FakeStatusError(418, 'raw-418-secret-body'), provider='Custom:ds1'),
                    ('请求失败(418)', True, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(RuntimeError('raw custom body SECRET_XYZ'), provider='Custom:ds1'),
                    ('请求失败', True, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(RuntimeError('custom_api_missing_base_url'), provider='Custom:ds1'),
                    ('自定义接口地址未配置', True, False),
                )
                self.assertEqual(
                    companion._classify_channel_error(RuntimeError('channel_closed'), provider='Custom:ds1'),
                    ('通道已断开，等待重连', True, True),
                )
                self.assertTrue(companion._is_quota_or_rate_limit_error(_FakeStatusError(429, 'x'), 'Custom:ds1'))
                self.assertTrue(companion._is_quota_or_rate_limit_error(_FakeStatusError(503, 'x'), 'Custom:ds1'))
                self.assertFalse(companion._is_quota_or_rate_limit_error(_FakeStatusError(401, 'rate limit text'), 'Custom:ds1'))
                import types
                timeout_err = openai.APITimeoutError(request=types.SimpleNamespace(headers={}))  # type: ignore[arg-type]
                self.assertEqual(
                    companion._classify_channel_error(timeout_err, provider='Custom:ds1'),
                    ('响应超时，稍后自动重试', False, False),
                )
                codex_401 = companion._classify_channel_error(_FakeStatusError(401, 'unauthorized'), provider='Codex')
                self.assertIn('Codex', codex_401[0])
                self.assertNotIn('第三方接口鉴权失败', codex_401[0])
            finally:
                srv.stop()

    @unittest.skipUnless(_HAS_AGENTS, 'requires openai-agents')
    def test_companion_custom_route_observe_and_ask_zero_key_leak(self):
        srv = _MockOpenAIServer(mode='opinion')
        srv.start()
        secret = 'fake-never-log-me-424242'
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / 'logs'
            nudge_dir = Path(td) / 'nudges'
            prev_log_env = os.environ.get('SECONDLOOK_LOG_DIR')
            os.environ['SECONDLOOK_LOG_DIR'] = str(log_dir)
            try:
                async def _run():
                    eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
                    eng.session = {'bound': True, 'platform': 'AGY', 'conversation_id': 'c-test', 'title': 't', 'cwd': td, 'model': 'model-beta'}
                    slot = eng._slot()
                    slot.session_id = 'c-test'
                    slot.platform = 'AGY'
                    slot.cwd = td
                    slot.model = 'model-beta'
                    slot.tail = collector.TailState(turn_id='turn-1', in_progress=True)
                    slot.tail.user_messages.append('帮我检查一下')
                    eng.handle_control({
                        'type': 'control',
                        'custom_apis': [{
                            'id': 'ds1',
                            'name': 'DeepSeek',
                            'base_url': srv.base_url,
                            'api_key': secret,
                            'models': 'deepseek-chat',
                        }],
                        'task_routes': {
                            'AGY': {
                                'realtime': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'handin': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'draft': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'consult': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                            },
                        },
                    })
                    # Pre-populate custom channel with empty MCP list to avoid spawning external Serena in unit test
                    oai_ch = channels.OpenAICompatChannel(srv.base_url, secret)
                    oai_ch._build_mcp_servers = lambda: []
                    eng.custom_channels['ds1'] = oai_ch
                    fake_snap = surge_models.NativeSnapshot(
                        platform='AGY', sig=('oai-test', 'c-test'),
                        env=surge_models.EnvContext(cwd=td, model='model-beta'),
                        events=[surge_models.SurgeEvent(seq=1, ts='10:00:00', kind='用户', handle='U001', turn_id='turn-1', u_num='U001', title='帮我检查一下')],
                        user_msgs=[surge_models.UserMessage.from_text('U001', '帮我检查一下')], turn_id='turn-1', u_num='U001', default_u_num='U001',
                    )
                    with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                        await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                    srv.mode = 'ask_reply'
                    with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                        await eng.handle_ask({'prompt': '怎么看？', 'thread_id': 'th-1'})
                    snap = eng.snapshot_state()
                    for ch in eng.custom_channels.values():
                        await ch.close()
                    return snap

                snap = asyncio.run(_run())
                snap_json = json.dumps(snap, ensure_ascii=False)
                self.assertNotIn(secret, snap_json)
                self.assertIn('deepseek-chat', snap_json)
                self.assertEqual(snap['status']['model_config']['custom_apis'][0]['has_key'], True)
                self.assertNotIn('api_key', snap['status']['model_config']['custom_apis'][0])

                log_files = list(log_dir.glob('*.jsonl'))
                self.assertTrue(log_files)
                all_logs = '\n'.join(f.read_text(encoding='utf-8') for f in log_files)
                self.assertNotIn(secret, all_logs)
                self.assertIn('observe_done', all_logs)
                self.assertIn('ask_done', all_logs)
            finally:
                if prev_log_env is None:
                    os.environ.pop('SECONDLOOK_LOG_DIR', None)
                else:
                    os.environ['SECONDLOOK_LOG_DIR'] = prev_log_env

    @unittest.skipUnless(_HAS_AGENTS, 'requires openai-agents')
    def test_companion_custom_auth_error_never_echoes_raw_body_or_key(self):
        srv = _MockOpenAIServer(mode='auth_error')
        srv.start()
        secret = 'custom-non-sk-token-998877'
        emitted: list[dict] = []
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / 'logs'
            nudge_dir = Path(td) / 'nudges'
            prev_log_env = os.environ.get('SECONDLOOK_LOG_DIR')
            os.environ['SECONDLOOK_LOG_DIR'] = str(log_dir)
            try:
                async def _run():
                    eng = companion.CompanionEngine(emitted.append, nudge_dir=nudge_dir)
                    eng.session = {'bound': True, 'platform': 'AGY', 'conversation_id': 'c-auth', 'title': 't', 'cwd': td, 'model': 'model-beta'}
                    slot = eng._slot()
                    slot.session_id = 'c-auth'
                    slot.platform = 'AGY'
                    slot.cwd = td
                    slot.model = 'model-beta'
                    slot.tail = collector.TailState(turn_id='turn-1', in_progress=True)
                    slot.tail.user_messages.append('帮我检查一下')
                    eng.handle_control({
                        'type': 'control',
                        'custom_apis': [{
                            'id': 'ds1',
                            'name': 'DeepSeek',
                            'base_url': srv.base_url,
                            'api_key': secret,
                            'models': 'deepseek-chat',
                        }],
                        'task_routes': {
                            'AGY': {
                                'realtime': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'handin': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'draft': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                                'consult': {'provider': 'Custom:ds1', 'model': 'deepseek-chat', 'effort': 'follow'},
                            },
                        },
                    })
                    oai_ch = channels.OpenAICompatChannel(srv.base_url, secret)
                    oai_ch._build_mcp_servers = lambda: []
                    eng.custom_channels['ds1'] = oai_ch
                    fake_snap = surge_models.NativeSnapshot(
                        platform='AGY', sig=('oai-auth', 'c-auth'),
                        env=surge_models.EnvContext(cwd=td, model='model-beta'),
                        events=[surge_models.SurgeEvent(seq=1, ts='10:00:00', kind='用户', handle='U001', turn_id='turn-1', u_num='U001', title='帮我检查一下')],
                        user_msgs=[surge_models.UserMessage.from_text('U001', '帮我检查一下')], turn_id='turn-1', u_num='U001', default_u_num='U001',
                    )
                    with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                        await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                    with mock.patch.object(eng, '_load_native_snapshot', return_value=fake_snap):
                        await eng.handle_ask({'prompt': '怎么看？', 'thread_id': 'th-auth'})
                    snap = eng.snapshot_state()
                    for ch in eng.custom_channels.values():
                        await ch.close()
                    return snap

                snap = asyncio.run(_run())
                combined_ui = json.dumps({'snap': snap, 'emitted': emitted}, ensure_ascii=False)
                self.assertNotIn(secret, combined_ui)
                self.assertNotIn('Invalid API key', combined_ui)
                self.assertIn('第三方接口鉴权失败，请检查密钥', combined_ui)

                log_files = list(log_dir.glob('*.jsonl'))
                self.assertTrue(log_files)
                all_logs = '\n'.join(f.read_text(encoding='utf-8') for f in log_files)
                self.assertNotIn(secret, all_logs)
                self.assertNotIn('Invalid API key', all_logs)
                self.assertIn('"status_code": 401', all_logs)
                self.assertIn('第三方接口鉴权失败，请检查密钥', all_logs)
            finally:
                if prev_log_env is None:
                    os.environ.pop('SECONDLOOK_LOG_DIR', None)
                else:
                    os.environ['SECONDLOOK_LOG_DIR'] = prev_log_env
                srv.stop()
                srv.stop()


if __name__ == '__main__':
    unittest.main()
