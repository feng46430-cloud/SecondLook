"""Isolated unit and integration tests for cross-machine read-only remote mirroring."""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

_TEST_LOG_DIR = tempfile.TemporaryDirectory(prefix='slv2-mirror-log-')
_ORIG_LOG_ENV = os.environ.get('SECONDLOOK_LOG_DIR')
os.environ['SECONDLOOK_LOG_DIR'] = _TEST_LOG_DIR.name


def _cleanup_test_log_dir() -> None:
    if _ORIG_LOG_ENV is None:
        os.environ.pop('SECONDLOOK_LOG_DIR', None)
    else:
        os.environ['SECONDLOOK_LOG_DIR'] = _ORIG_LOG_ENV
    _TEST_LOG_DIR.cleanup()


atexit.register(_cleanup_test_log_dir)

CORE_DIR = Path(__file__).resolve().parents[1] / 'core'
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import companion  # noqa: E402
import locator  # noqa: E402
import remote_mirror  # noqa: E402
import trace_log  # noqa: E402


class _FakeMirrorClient:
    def __init__(self) -> None:
        self.watched: list[tuple[str, str]] = []
        self.paused_count = 0
        self.closed = False

    def watch(self, platform: str, title: str) -> None:
        self.watched.append((platform, title))

    def pause(self) -> None:
        self.paused_count += 1

    def close(self) -> None:
        self.closed = True


class RemoteMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_log_event = trace_log.log_event
        trace_log.log_event = lambda *a, **kw: None

    def tearDown(self) -> None:
        trace_log.log_event = self._orig_log_event

    def test_01_frame_encode_and_extract_survives_pty_wrapping_and_split_delimiters(self) -> None:
        payload = {
            'kind': 'snapshot',
            'host': 'OFFICE-PC',
            'found': True,
            'session': {
                'id': 'aaf4f661-28e8-4723-ab01-96367bd5161f',
                'title': '中文长标题测试与引号"标点',
                'opinions': [{'summary': '核查冻结边界', 'body': '正文含换行\n第二行；' * 15}],
            },
        }
        frame1 = remote_mirror.encode_frame(1, payload)
        # 故意把起止定界符和 Base64 正文都按 17 列强行折行并塞入空格与 \r\n
        mangled = '\r\n'.join(frame1[i:i + 17] + '  ' for i in range(0, len(frame1), 17))
        out = remote_mirror.extract_frames('noise prefix ' + mangled + ' trailing', after_seq=0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], 1)
        self.assertEqual(out[0][1], payload)
        # after_seq 过滤已消费帧
        self.assertEqual(remote_mirror.extract_frames(mangled, after_seq=1), [])

    def test_02_match_snapshot_session_exact_prefix_ellipsis_and_platform(self) -> None:
        long_title = 'Refactoring QA Toolchain Batch 0 Initialization And Extended Verification Details'
        snap = {
            'sessions': {
                'sid-1': {
                    'id': 'sid-1',
                    'platform': 'AGY',
                    'title': long_title,
                    'updated_at': 100.0,
                },
                'sid-2': {
                    'id': 'sid-2',
                    'platform': 'Codex',
                    'title': long_title,
                    'updated_at': 200.0,
                },
            }
        }
        m1 = remote_mirror.match_snapshot_session(snap, 'AGY', long_title)
        self.assertIsNotNone(m1)
        self.assertEqual(m1['id'], 'sid-1')
        m2 = remote_mirror.match_snapshot_session(snap, 'AGY', 'Refactoring QA Toolchain…')
        self.assertIsNotNone(m2)
        self.assertEqual(m2['id'], 'sid-1')
        m3 = remote_mirror.match_snapshot_session(snap, 'AGY', long_title[:50])
        self.assertIsNotNone(m3)
        self.assertEqual(m3['id'], 'sid-1')

    def test_02b_match_snapshot_session_codex_markdown_normalized(self) -> None:
        snap = {
            'sessions': {
                'agy-1': {
                    'id': 'agy-1',
                    'platform': 'AGY',
                    'title': '你将作为 AI Core Studio 的前端与交互主设计师，与后端/桌面壳侧（AGY）并行协作，打造一款精致…',
                    'updated_at': 300.0,
                },
                'cdx-1': {
                    'id': 'cdx-1',
                    'platform': 'Codex',
                    'title': '你将作为 **AI Core Studio** 的前端与交互主设计师，与后端/桌面壳侧（AGY）并行协作，打造一款精致…',
                    'updated_at': 200.0,
                },
            }
        }
        plain_query = '你将作为 AI Core Studio 的前端与交互主设计师，与后端/桌面壳侧（AGY）并行协作，打造一款精致…'
        matched = remote_mirror.match_snapshot_session(snap, 'Codex', plain_query)
        self.assertIsNotNone(matched)
        self.assertEqual(matched['id'], 'cdx-1')
        self.assertEqual(matched['platform'], 'Codex')

    def test_03_server_subprocess_streams_initial_and_live_updates_and_writes_watch_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            live_p = remote_mirror.mirror_live_path(ddir)
            remote_mirror.atomic_write_json(live_p, {
                'host': 'OFFICE-TEST',
                'updated_at': time.time(),
                'sessions': {
                    'aaf4f661-28e8-4723-ab01-96367bd5161f': {
                        'id': 'aaf4f661-28e8-4723-ab01-96367bd5161f',
                        'platform': 'AGY',
                        'title': 'Remote Task Alpha',
                        'focus_label': '核对边界',
                        'thinking': False,
                        'turn_id': 'agy-1',
                        'opinions': [{'opinion_id': 'op1', 'summary': '第一条提醒', 'priority': 'normal'}],
                        'updated_at': time.time(),
                    }
                },
            })

            proc = subprocess.Popen(
                [sys.executable, '-I', '-B', '-X', 'utf8', str(CORE_DIR / 'remote_mirror.py'), '--serve', '--data-dir', str(ddir)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding='utf-8', errors='replace',
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None
                req_b64 = base64.b64encode(json.dumps({'platform': 'AGY', 'title': 'Remote Task Alpha'}).encode('utf-8')).decode('ascii')
                proc.stdin.write(f'WATCH {req_b64}\n')
                proc.stdin.flush()
                time.sleep(0.35)
                # 更新 live 快照，触发增量推流
                remote_mirror.atomic_write_json(live_p, {
                    'host': 'OFFICE-TEST',
                    'updated_at': time.time(),
                    'sessions': {
                        'aaf4f661-28e8-4723-ab01-96367bd5161f': {
                            'id': 'aaf4f661-28e8-4723-ab01-96367bd5161f',
                            'platform': 'AGY',
                            'title': 'Remote Task Alpha',
                            'focus_label': '复核闭环',
                            'thinking': True,
                            'turn_id': 'agy-2',
                            'opinions': [],
                            'updated_at': time.time(),
                        }
                    },
                })
                time.sleep(0.35)
                proc.stdin.write('PING\nQUIT\n')
                proc.stdin.flush()
                out, err = proc.communicate(timeout=8)
                self.assertEqual(proc.returncode, 0, msg=err)
            finally:
                if proc.poll() is None:
                    proc.kill()

            frames = [obj for _, obj in remote_mirror.extract_frames(out, after_seq=0)]
            kinds = [f.get('kind') for f in frames]
            self.assertIn('ready', kinds)
            self.assertIn('pong', kinds)
            self.assertIn('bye', kinds)
            snaps = [f for f in frames if f.get('kind') == 'snapshot']
            self.assertGreaterEqual(len(snaps), 2)
            self.assertEqual(snaps[0]['session']['focus_label'], '核对边界')
            self.assertEqual(snaps[-1]['session']['focus_label'], '复核闭环')
            self.assertTrue(snaps[-1]['session']['thinking'])
            # 验证 watch 信号文件已写入
            watch_req = remote_mirror.read_json_safe(remote_mirror.mirror_watch_path(ddir))
            self.assertIsNotNone(watch_req)
            self.assertEqual(watch_req['title'], 'Remote Task Alpha')

    def test_04_companion_engine_mirror_isolation_switch_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            nudge_dir = base / 'nudge'
            disc_dir = base / 'discussions'
            mirror_dir = base / 'mirror'
            emitted: list[dict] = []
            fake_cli = _FakeMirrorClient()
            eng = companion.CompanionEngine(
                emitted.append,
                nudge_dir=nudge_dir,
                discussions_dir=disc_dir,
                mirror_data_dir=mirror_dir,
                enable_remote_mirror=True,
                mirror_client=fake_cli,
            )

            orig_match = locator.match_live_thread
            local_tr = base / 'local_tr.jsonl'
            local_tr.write_text('', encoding='utf-8')

            def _fake_match(prov: str, title: str, profile=None):
                if prov == 'AGY' and title == 'Local Home Chat':
                    return {'provider': 'AGY', 'id': '11111111-1111-1111-1111-111111111111', 'title': title, 'path': str(local_tr), 'cwd': str(base), 'model': 'model-alpha-high', 'profile': None}
                return None

            locator.match_live_thread = _fake_match
            try:
                # 1. 切到公司远端会话 A（本机不存在）
                asyncio.run(eng.bind_snapshot({'platform': 'AGY', 'title': 'Office Task A', 'text': ''}))
                self.assertEqual(fake_cli.watched[-1], ('AGY', 'Office Task A'))
                st_conn = eng.snapshot_state()
                self.assertFalse(st_conn['session']['bound'])
                self.assertIn('正在连接', st_conn['status']['focus_label'])

                # 2. 收到远端快照 -> 前端直接看到 remote=True 与卡片，但本地 store 与 nudge 完全干净
                eng._on_mirror_event({
                    'kind': 'snapshot',
                    'host': 'CHINAMI-FFF2OVT',
                    'query_title': 'Office Task A',
                    'found': True,
                    'session': {
                        'id': '22222222-2222-2222-2222-222222222222',
                        'platform': 'AGY',
                        'title': 'Office Task A',
                        'focus_label': '核查配置边界',
                        'thinking': False,
                        'turn_id': 'agy-9',
                        'opinions': [{
                            'opinion_id': 'opA', 'track': 'observe', 'origin': 'main', 'audience': 'user',
                            'turn_id': 'agy-9', 'priority': 'risk', 'stance': 'diverge', 'revision': 'rev12345',
                            'summary': '确认试用冻结边界', 'lead': '先确认再改', 'body': '详细说明',
                            'quotes': [], 'anchor_rect': None, 'draft_phrasing': '先确认当前是否仍在冻结期再动代码。',
                            'suggested_append': '先确认当前是否仍在冻结期再动代码。', 'can_adopt': True, 'updated_at': 100.0,
                        }],
                    },
                })
                asyncio.run(eng.poll_tick())
                st_a = eng.snapshot_state()
                self.assertTrue(st_a['session']['bound'])
                self.assertTrue(st_a['session']['remote'])
                self.assertEqual(st_a['session']['id'], '22222222-2222-2222-2222-222222222222')
                self.assertEqual(st_a['status']['focus_label'], '远端镜像 · 核查配置边界')
                self.assertEqual(len(st_a['opinions']), 1)
                self.assertEqual(st_a['opinions'][0]['summary'], '确认试用冻结边界')
                # 严格验证隔离：绝不写本地 store、绝不落盘 nudge 或 discussions
                self.assertEqual(eng.store.list_sorted('22222222-2222-2222-2222-222222222222'), [])
                self.assertFalse(nudge_dir.exists())
                self.assertFalse(disc_dir.exists())

                # 3. 镜像态下采纳话术可下发 exec_adopt；审草稿与追问温和拒绝且不写盘
                emitted.clear()
                eng.handle_adopt({'opinion_id': 'opA', 'expected_revision': 'rev12345'})
                self.assertTrue(any(m.get('type') == 'exec_adopt' and m.get('session_id') == '22222222-2222-2222-2222-222222222222' for m in emitted))
                emitted.clear()
                eng.handle_review_draft({})
                self.assertTrue(any(m.get('type') == 'receipt' and m.get('reason') == 'remote_mirror' for m in emitted))
                emitted.clear()
                asyncio.run(eng.handle_ask({'prompt': '追问一下'}))
                self.assertTrue(any(m.get('type') == 'stream' and '只读镜像' in m.get('delta', '') for m in emitted))
                self.assertFalse(disc_dir.exists())

                # 4. 直接从远端会话 A 切换到远端会话 B（验证会话标题同步更新，过期 A 快照被丢弃）
                asyncio.run(eng.bind_snapshot({'platform': 'AGY', 'title': 'Office Task B', 'text': ''}))
                self.assertEqual(fake_cli.watched[-1], ('AGY', 'Office Task B'))
                eng._on_mirror_event({
                    'kind': 'snapshot', 'host': 'CHINAMI-FFF2OVT', 'query_title': 'Office Task A',
                    'found': True, 'session': {'id': '22222222-2222-2222-2222-222222222222', 'platform': 'AGY', 'title': 'Office Task A', 'opinions': []},
                })
                eng._on_mirror_event({
                    'kind': 'snapshot', 'host': 'CHINAMI-FFF2OVT', 'query_title': 'Office Task B',
                    'found': True, 'session': {'id': '33333333-3333-3333-3333-333333333333', 'platform': 'AGY', 'title': 'Office Task B', 'focus_label': '观察 B', 'opinions': []},
                })
                asyncio.run(eng.poll_tick())
                st_b = eng.snapshot_state()
                self.assertEqual(st_b['session']['id'], '33333333-3333-3333-3333-333333333333')
                self.assertEqual(st_b['status']['focus_label'], '远端镜像 · 观察 B')

                # 5. 切回家里本机会话 -> 立即退出镜像并 pause 热备
                asyncio.run(eng.bind_snapshot({'platform': 'AGY', 'title': 'Local Home Chat', 'text': ''}))
                self.assertEqual(fake_cli.paused_count, 1)
                st_local = eng.snapshot_state()
                self.assertTrue(st_local['session']['bound'])
                self.assertNotIn('remote', st_local['session'])
                self.assertEqual(st_local['session']['id'], '11111111-1111-1111-1111-111111111111')
            finally:
                locator.match_live_thread = orig_match

    def test_05_peer_passive_background_attach_does_not_steal_foreground(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mirror_dir = base / 'mirror'
            tr_fg = base / 'fg.jsonl'
            tr_bg = base / 'bg.jsonl'
            tr_fg.write_text('', encoding='utf-8')
            tr_bg.write_text('', encoding='utf-8')
            eng = companion.CompanionEngine(
                lambda _: None,
                nudge_dir=base / 'nudge',
                discussions_dir=base / 'disc',
                mirror_data_dir=mirror_dir,
                enable_remote_mirror=False,
            )
            orig_match = locator.match_live_thread

            def _fake_match(prov: str, title: str, profile=None):
                if title == 'Office Foreground':
                    return {'provider': 'AGY', 'id': 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'title': title, 'path': str(tr_fg), 'cwd': str(base), 'model': 'model-alpha-high', 'profile': None}
                if title == 'Remote Newly Created':
                    return {'provider': 'AGY', 'id': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 'title': title, 'path': str(tr_bg), 'cwd': str(base), 'model': 'model-alpha-high', 'profile': None}
                return None

            locator.match_live_thread = _fake_match
            try:
                asyncio.run(eng.bind_snapshot({'platform': 'AGY', 'title': 'Office Foreground', 'text': ''}))
                remote_mirror.atomic_write_json(remote_mirror.mirror_watch_path(mirror_dir), {
                    'platform': 'AGY',
                    'title': 'Remote Newly Created',
                    'ts': time.time(),
                })
                eng._poll_mirror_watch()
                # 前台仍是 Office Foreground，未被抢占
                self.assertEqual(eng.session['id'], 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
                # 新会话已挂载进后台槽位并导出到 mirror-live.json
                self.assertIn('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', eng.slots)
                live = remote_mirror.read_json_safe(remote_mirror.mirror_live_path(mirror_dir))
                self.assertIsNotNone(live)
                self.assertIn('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', live['sessions'])
            finally:
                locator.match_live_thread = orig_match

    def test_06_companion_engine_codex_remote_mirror_and_new_chat_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            emitted: list[dict] = []
            fake_cli = _FakeMirrorClient()
            eng = companion.CompanionEngine(
                emitted.append,
                nudge_dir=base / 'nudge',
                discussions_dir=base / 'disc',
                mirror_data_dir=base / 'mirror',
                enable_remote_mirror=True,
                mirror_client=fake_cli,
            )
            orig_match = locator.match_live_thread
            local_tr = base / 'local_cdx.jsonl'
            local_tr.write_text('', encoding='utf-8')

            def _fake_match(prov: str, title: str, profile=None):
                if prov == 'Codex' and title == 'Local Codex Chat':
                    return {
                        'provider': 'Codex',
                        'id': 'cccccccc-cccc-cccc-cccc-cccccccccccc',
                        'title': title,
                        'path': str(local_tr),
                        'cwd': str(base),
                        'model': 'codex-alpha',
                        'profile': '.codex',
                    }
                return None

            locator.match_live_thread = _fake_match
            try:
                # 1. Codex NEW_CHAT placeholders must never trigger remote mirror watch
                for placeholder in ('新聊天', 'New thread', 'New chat'):
                    asyncio.run(eng.bind_snapshot({'platform': 'Codex', 'title': placeholder, 'text': ''}))
                self.assertEqual(fake_cli.watched, [])

                # 2. Remote Codex title missing locally starts mirror watch and renders mirrored state
                remote_title = 'Office Codex Task Alpha'
                asyncio.run(eng.bind_snapshot({'platform': 'Codex', 'title': remote_title, 'text': ''}))
                self.assertEqual(fake_cli.watched, [('Codex', remote_title)])
                eng._on_mirror_event({
                    'kind': 'snapshot',
                    'host': 'OFFICE-PC',
                    'query_title': remote_title,
                    'found': True,
                    'session': {
                        'id': 'dddddddd-dddd-dddd-dddd-dddddddddddd',
                        'platform': 'Codex',
                        'title': remote_title,
                        'focus_label': '检查 Codex 远端进度',
                        'thinking': False,
                        'turn_id': 'cdx-7',
                        'opinions': [{
                            'opinion_id': 'opCdx', 'track': 'observe', 'origin': 'main', 'audience': 'user',
                            'turn_id': 'cdx-7', 'priority': 'normal', 'stance': 'diverge', 'revision': 'rev99999',
                            'summary': '远端 Codex 建议', 'lead': '先复测再提交', 'body': '细节',
                            'quotes': [], 'anchor_rect': None, 'draft_phrasing': '', 'suggested_append': '',
                            'can_adopt': False, 'updated_at': 200.0,
                        }],
                    },
                })
                asyncio.run(eng.poll_tick())
                st = eng.snapshot_state()
                self.assertTrue(st['session']['bound'])
                self.assertTrue(st['session']['remote'])
                self.assertEqual(st['session']['platform'], 'Codex')
                self.assertEqual(st['session']['id'], 'dddddddd-dddd-dddd-dddd-dddddddddddd')
                self.assertEqual(st['status']['focus_label'], '远端镜像 · 检查 Codex 远端进度')
                self.assertEqual(len(st['opinions']), 1)

                # 3. Switching back to local Codex session exits mirror and pauses client
                paused_before = fake_cli.paused_count
                asyncio.run(eng.bind_snapshot({'platform': 'Codex', 'title': 'Local Codex Chat', 'text': ''}))
                self.assertEqual(fake_cli.paused_count, paused_before + 1)
                st_local = eng.snapshot_state()
                self.assertTrue(st_local['session']['bound'])
                self.assertNotIn('remote', st_local['session'])
                self.assertEqual(st_local['session']['id'], 'cccccccc-cccc-cccc-cccc-cccccccccccc')
            finally:
                locator.match_live_thread = orig_match


if __name__ == '__main__':
    unittest.main(verbosity=2)
