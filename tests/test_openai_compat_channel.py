import asyncio
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

CORE_DIR = str(Path(__file__).resolve().parents[1] / 'core')
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

import channels
import collector
import companion


class _MockOpenAIServer:
    """Thread-backed loopback HTTP server mimicking OpenAI/DeepSeek SSE endpoints."""

    def __init__(self, mode: str = 'normal') -> None:
        self.mode = mode
        self.requests: list[dict] = []
        self.auth_headers: list[str] = []
        self.user_agents: list[str] = []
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
                ua = self.headers.get('User-Agent') or ''
                with server_ref._lock:
                    server_ref.requests.append(payload)
                    server_ref.auth_headers.append(auth)
                    server_ref.user_agents.append(ua)

                if server_ref.mode == 'auth_error':
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    msg = f'Invalid API key: {auth.replace("Bearer ", "")}'
                    self.wfile.write(json.dumps({'error': {'message': msg}}).encode('utf-8'))
                    return

                if server_ref.mode == 'reject_stream_options' and 'stream_options' in payload:
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"error":"unsupported stream_options"}')
                    return

                if server_ref.mode == 'reject_images':
                    last_content = (payload.get('messages') or [{}])[-1].get('content')
                    if isinstance(last_content, list):
                        self.send_response(400)
                        self.send_header('Content-Type', 'application/json')
                        self.end_headers()
                        self.wfile.write(b'{"error":"vision not supported"}')
                        return

                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.end_headers()

                events = [
                    {'choices': [{'delta': {'reasoning_content': '先核对改动范围与测试。'}}]},
                    {'choices': [{'delta': {'content': 'SILENT'}}]},
                    {
                        'choices': [{'delta': {}, 'finish_reason': 'stop'}],
                        'usage': {
                            'prompt_tokens': 120,
                            'completion_tokens': 30,
                            'total_tokens': 150,
                            'prompt_cache_hit_tokens': 80,
                            'prompt_cache_miss_tokens': 40,
                            'completion_tokens_details': {'reasoning_tokens': 18},
                        },
                    },
                ]
                if server_ref.mode == 'opinion':
                    events[1] = {'choices': [{'delta': {'content': 'OPINION [risk] 兼容核对\n发现潜在风险，请复核。'}}]}
                elif server_ref.mode == 'ask_reply':
                    events[1] = {'choices': [{'delta': {'content': '这是自定义兼容 API 的回答。'}}]}
                elif server_ref.mode == 'turn_count':
                    n = len(payload.get('messages') or [])
                    events[1] = {'choices': [{'delta': {'content': f'msgs={n}'}}]}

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
    def test_resolve_endpoint_and_env_key(self):
        self.assertEqual(
            channels._resolve_chat_endpoint('https://api.deepseek.com/v1/'),
            'https://api.deepseek.com/v1/chat/completions',
        )
        self.assertEqual(
            channels._resolve_chat_endpoint('https://example.com/api/v3/chat/completions'),
            'https://example.com/api/v3/chat/completions',
        )
        os.environ['SL_TEST_OAI_KEY'] = 'dummy-env-token-999'
        try:
            self.assertEqual(channels._resolve_api_key('$SL_TEST_OAI_KEY'), 'dummy-env-token-999')
            self.assertEqual(channels._resolve_api_key('${SL_TEST_OAI_KEY}'), 'dummy-env-token-999')
            self.assertEqual(channels._resolve_api_key('dummy-plain'), 'dummy-plain')
            self.assertEqual(channels._resolve_api_key(''), '')
        finally:
            os.environ.pop('SL_TEST_OAI_KEY', None)

    def test_stream_reasoning_separation_usage_and_history(self):
        srv = _MockOpenAIServer(mode='turn_count')
        srv.start()
        try:
            async def _run():
                ch = channels.OpenAICompatChannel(srv.base_url, 'dummy-token-abc123')
                tid = await ch.open_thread('deepseek-chat', 'SYS_CONTRACT')
                deltas: list[str] = []
                r1 = await ch.run_turn(tid, 'deepseek-chat', 'first', deltas.append)
                r2 = await ch.run_turn(tid, 'deepseek-chat', 'second', deltas.append)
                await ch.close()
                return r1, r2, deltas

            r1, r2, deltas = asyncio.run(_run())
            self.assertEqual(r1['text'], 'msgs=2')
            self.assertEqual(r2['text'], 'msgs=4')
            self.assertEqual(''.join(deltas), 'msgs=2msgs=4')
            self.assertNotIn('先核对改动范围', ''.join(deltas))
            self.assertGreater(r1['reasoning_chars'], 0)
            self.assertEqual(r1['usage']['prompt_tokens'], 120)
            self.assertEqual(r1['usage']['completion_tokens'], 30)
            self.assertEqual(r1['usage']['cached_tokens'], 80)
            self.assertEqual(r1['usage']['prompt_cache_hit_tokens'], 80)
            self.assertEqual(r1['usage']['prompt_cache_miss_tokens'], 40)
            self.assertEqual(r1['usage']['reasoning_tokens'], 18)
            self.assertEqual(srv.requests[0]['messages'][0], {'role': 'system', 'content': 'SYS_CONTRACT'})
            self.assertEqual(srv.auth_headers[0], 'Bearer dummy-token-abc123')
            self.assertIn('SecondLook/2.0', srv.user_agents[0])
            # OpenCode nested allowance/cache_read normalization
            oc_usage = channels._normalize_openai_usage({
                'prompt_tokens': 100,
                'completion_tokens': 20,
                'opencode': {'list_cost': 0.01, 'allowance': 0.006, 'tokens': {'cache_read': 64}},
            })
            self.assertEqual(oc_usage['cached_tokens'], 64)
            self.assertAlmostEqual(oc_usage['opencode_list_cost'], 0.01)
            self.assertAlmostEqual(oc_usage['opencode_allowance'], 0.006)
        finally:
            srv.stop()

    def test_fallback_stream_options_and_images_and_redact_error(self):
        # 1. stream_options 400 fallback
        srv_so = _MockOpenAIServer(mode='reject_stream_options')
        srv_so.start()
        try:
            async def _run():
                ch = channels.OpenAICompatChannel(srv_so.base_url, 'dummy-so-1')
                tid = await ch.open_thread('m', 'sys')
                res = await ch.run_turn(tid, 'm', 'hi', None)
                await ch.close()
                return res

            res = asyncio.run(_run())
            self.assertEqual(res['text'], 'SILENT')
            self.assertEqual(len(srv_so.requests), 2)
            self.assertIn('stream_options', srv_so.requests[0])
            self.assertNotIn('stream_options', srv_so.requests[1])
        finally:
            srv_so.stop()

        # 2. vision image 400 fallback
        srv_img = _MockOpenAIServer(mode='reject_images')
        srv_img.start()
        try:
            async def _run():
                ch = channels.OpenAICompatChannel(srv_img.base_url, 'dummy-img-1')
                tid = await ch.open_thread('m', 'sys')
                imgs = [{'kind': 'data_url', 'ref': 'data:image/png;base64,aGVsbG8='}]
                reset_called = []
                res = await ch.run_turn(tid, 'm', 'hi', None, images=imgs, on_reset=lambda: reset_called.append(True))
                await ch.close()
                return res, reset_called

            res, reset_called = asyncio.run(_run())
            self.assertTrue(res['image_fallback'])
            self.assertEqual(res['image_count'], 0)
            self.assertEqual(res['text'], 'SILENT')
            self.assertTrue(reset_called)
        finally:
            srv_img.stop()

        # 3. HTTP 401 redacts real API key
        srv_err = _MockOpenAIServer(mode='auth_error')
        srv_err.start()
        try:
            secret = 'fake-ultra-sensitive-token-778899'

            async def _run():
                ch = channels.OpenAICompatChannel(srv_err.base_url, secret)
                tid = await ch.open_thread('m', 'sys')
                with self.assertRaises(RuntimeError) as ctx:
                    await ch.run_turn(tid, 'm', 'hi', None)
                await ch.close()
                return str(ctx.exception)

            err_msg = asyncio.run(_run())
            self.assertNotIn(secret, err_msg)
            self.assertIn('***', err_msg)
        finally:
            srv_err.stop()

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
                    await eng._run_observe(slot.session_gen, None, slot=slot, origin='main')
                    srv.mode = 'ask_reply'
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

                # Check every single written trace log file for secret leakage
                log_files = list(log_dir.glob('*.jsonl'))
                self.assertTrue(log_files)
                all_logs = '\n'.join(f.read_text(encoding='utf-8') for f in log_files)
                self.assertNotIn(secret, all_logs)
                self.assertIn('observe_done', all_logs)
                self.assertIn('ask_done', all_logs)
                self.assertIn('prompt_cache_hit_tokens', all_logs)
            finally:
                if prev_log_env is None:
                    os.environ.pop('SECONDLOOK_LOG_DIR', None)
                else:
                    os.environ['SECONDLOOK_LOG_DIR'] = prev_log_env
                srv.stop()


if __name__ == '__main__':
    unittest.main()
