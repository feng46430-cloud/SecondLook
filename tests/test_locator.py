"""Offline tests for core/locator.py."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import locator


class LocatorTests(unittest.TestCase):
    def _setup_fake_agy(self, root: Path, uid: str, title: str, workspace_uris: str, model: str = 'model-alpha-high') -> Path:
        base = root / '.gemini' / 'antigravity'
        log_dir = base / 'brain' / uid / '.system_generated' / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / 'transcript.jsonl').write_text(
            json.dumps({'source': 'MODEL', 'model': model}) + '\n',
            encoding='utf-8',
        )
        db = base / 'conversation_summaries.db'
        con = sqlite3.connect(db)
        con.execute(
            'CREATE TABLE conversation_summaries ('
            'conversation_id TEXT, title TEXT, workspace_uris TEXT, '
            'parent_conversation_id TEXT, nesting_depth INTEGER)'
        )
        con.execute(
            'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)',
            (uid, title, workspace_uris, '', 0),
        )
        con.commit()
        con.close()
        return log_dir / 'transcript.jsonl'

    def test_agy_empty_workspace_binds_cleanly(self):
        for raw_ws in ('', '[]'):
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                uid = '11111111-2222-3333-4444-555555555555'
                tr = self._setup_fake_agy(home, uid, '空工作区排查对话', raw_ws)
                with mock.patch.object(locator, 'HOME', home):
                    path, cwd, rec_model = locator.find_record_path('AGY', uid)
                    self.assertEqual(path, tr.resolve())
                    self.assertIsNone(cwd)
                    self.assertIsNone(rec_model)
                    matched = locator.match_live_thread('AGY', '空工作区排查对话')
                    self.assertIsNotNone(matched)
                    self.assertEqual(matched['id'], uid)
                    self.assertIsNone(matched['cwd'])
                    self.assertEqual(matched['model'], 'model-alpha-high')

    def test_agy_encoded_workspace_decoded(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ws = home / 'My Work'
            ws.mkdir()
            uid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
            uri = 'file:///' + str(ws.resolve()).replace('\\', '/').replace(' ', '%20')
            self._setup_fake_agy(home, uid, '带工作区对话', json.dumps([uri]))
            with mock.patch.object(locator, 'HOME', home):
                path, cwd, _ = locator.find_record_path('AGY', uid)
                self.assertEqual(Path(cwd).resolve(), ws.resolve())
                self.assertTrue(path.is_file())

    def test_agy_truncated_title_unique_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            uid1 = '12345678-1234-1234-1234-123456789001'
            uid2 = '12345678-1234-1234-1234-123456789002'
            self._setup_fake_agy(home, uid1, 'Fixing Frustrating Coding Issues In SecondLook', '')
            with mock.patch.object(locator, 'HOME', home):
                hit = locator.match_live_thread('AGY', 'Fixing Frustrating Coding...')
                self.assertIsNotNone(hit)
                self.assertEqual(hit['id'], uid1)
            # Adding an ambiguous row with the same prefix must return None.
            db = home / '.gemini' / 'antigravity' / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)',
                (uid2, 'Fixing Frustrating Coding Bugs In AnotherRepo', '', '', 0),
            )
            con.commit()
            con.close()
            with mock.patch.object(locator, 'HOME', home):
                self.assertIsNone(locator.match_live_thread('AGY', 'Fixing Frustrating Coding...'))

    def test_model_helpers_and_account_guard(self):
        self.assertEqual(locator.canonical_model('AGY', 'model-alpha-tiered-high'), 'model-alpha-high')
        self.assertEqual(locator.split_agy_model('model-alpha-tiered-high', force_low=True), ('model-alpha', 'low', 'model-alpha-low'))
        self.assertEqual(locator.split_agy_model('model-alpha-high', force_low=False), ('model-alpha', 'high', 'model-alpha-high'))
        self.assertTrue(locator.supports_low_effort('codex-alpha'))
        self.assertFalse(locator.supports_low_effort('gpt-4o', [{'id': 'gpt-4o', 'efforts': ['medium']}]))
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / '.codex').mkdir()
            with mock.patch.object(locator, 'HOME', home):
                self.assertEqual(locator.codex_account('.codex'), '.codex')
                self.assertIsNone(locator.codex_account('../evil'))
                self.assertIsNone(locator.codex_account('.codex/../../evil'))

    def test_discover_recent_sessions_agy_and_codex_filtering_and_dedup(self):
        import os
        import time

        def _make_codex_db(home: Path, prof: str, rows: list[tuple]):
            base = home / prof
            sess_dir = base / 'sessions'
            sess_dir.mkdir(parents=True, exist_ok=True)
            db = base / 'state_5.sqlite'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, model TEXT, '
                'model_provider TEXT, archived INTEGER, name TEXT, title TEXT, source TEXT)'
            )
            con.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
            con.commit()
            con.close()
            return sess_dir

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ws = home / 'ws'
            ws.mkdir()
            now = time.time()

            # AGY: fresh top-level titled + stale top-level
            agy_fresh = '11111111-1111-1111-1111-111111111111'
            agy_stale = '22222222-2222-2222-2222-222222222222'
            tr_fresh = self._setup_fake_agy(home, agy_fresh, 'AGY活跃会话', '')
            os.utime(tr_fresh, (now - 10, now - 10))
            db_a = home / '.gemini' / 'antigravity' / 'conversation_summaries.db'
            tr_stale_dir = home / '.gemini' / 'antigravity' / 'brain' / agy_stale / '.system_generated' / 'logs'
            tr_stale_dir.mkdir(parents=True, exist_ok=True)
            tr_stale = tr_stale_dir / 'transcript.jsonl'
            tr_stale.write_text(json.dumps({'source': 'MODEL', 'model': 'model-alpha-high'}) + '\n', encoding='utf-8')
            os.utime(tr_stale, (now - 7200, now - 7200))
            con = sqlite3.connect(db_a)
            con.execute('INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)', (agy_stale, 'AGY超龄会话', '', '', 0))
            con.commit()
            con.close()

            # Codex profiles: .codex and .codex-account2
            cdx_dup = '33333333-3333-3333-3333-333333333333'
            cdx_sub = '44444444-4444-4444-4444-444444444444'
            cdx_exec = '55555555-5555-5555-5555-555555555555'
            cdx_ok2 = '66666666-6666-6666-6666-666666666666'

            s1 = home / '.codex' / 'sessions'
            s1.mkdir(parents=True, exist_ok=True)
            r_dup1 = s1 / 'dup1.jsonl'; r_dup1.write_text('{}\n', encoding='utf-8'); os.utime(r_dup1, (now - 100, now - 100))
            r_sub = s1 / 'sub.jsonl'; r_sub.write_text('{}\n', encoding='utf-8'); os.utime(r_sub, (now - 5, now - 5))
            r_exec = s1 / 'exec.jsonl'; r_exec.write_text('{}\n', encoding='utf-8'); os.utime(r_exec, (now - 5, now - 5))
            _make_codex_db(home, '.codex', [
                (cdx_dup, str(r_dup1), str(ws), 'codex-beta', 'openai', 0, '重复会话旧版', '', 'vscode'),
                (cdx_sub, str(r_sub), str(ws), 'codex-beta', 'openai', 0, 'Sub', '', '{"subagent":{"thread_spawn":{}}}'),
                (cdx_exec, str(r_exec), str(ws), 'codex-beta', 'openai', 0, '', '无名exec', 'exec'),
            ])

            s2 = home / '.codex-account2' / 'sessions'
            s2.mkdir(parents=True, exist_ok=True)
            r_dup2 = s2 / 'dup2.jsonl'; r_dup2.write_text('{}\n', encoding='utf-8'); os.utime(r_dup2, (now - 20, now - 20))
            r_ok2 = s2 / 'ok2.jsonl'; r_ok2.write_text('{}\n', encoding='utf-8'); os.utime(r_ok2, (now - 50, now - 50))
            _make_codex_db(home, '.codex-account2', [
                (cdx_dup, str(r_dup2), str(ws), 'codex-beta', 'openai', 0, '重复会话新版', '', 'vscode'),
                (cdx_ok2, str(r_ok2), str(ws), 'codex-beta', 'openai', 0, '第二账号会话', '', 'vscode'),
            ])

            with mock.patch.object(locator, 'HOME', home):
                found = locator.discover_recent_sessions(max_age_s=1800.0, limit=8)
                self.assertEqual([x['id'] for x in found], [agy_fresh, cdx_dup, cdx_ok2])
                self.assertEqual(found[1]['profile'], '.codex-account2')
                self.assertEqual(found[1]['title'], '重复会话新版')

                capped = locator.discover_recent_sessions(max_age_s=1800.0, limit=2)
                self.assertEqual([x['id'] for x in capped], [agy_fresh, cdx_dup])

    def test_model_catalog_and_effort_resolution_with_clamp(self):
        # AGY follow & override & clamp (explicit catalog; public repo has no hardcoded model defaults)
        agy_cat = [
            {'id': 'model-alpha', 'name': 'Model Alpha', 'efforts': ['low', 'medium', 'high', 'xhigh']},
            {'id': 'model-gamma', 'name': 'Model Gamma', 'efforts': ['low', 'medium', 'high']},
            {'id': 'model-fixed', 'name': 'Orchestrator', 'efforts': []},
        ]
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-tiered-high', 'follow', 'follow', agy_cat),
            ('model-alpha', 'high', 'model-alpha-high'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'model-gamma', 'xhigh', agy_cat),
            ('model-gamma', 'high', 'model-gamma-high'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'model-fixed', 'low', agy_cat),
            ('model-fixed', None, 'model-fixed'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'follow', 'low', agy_cat),
            ('model-alpha', 'low', 'model-alpha-low'),
        )

        # Codex follow omits effort (None), override clamps, and reads models_cache.json
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cdx = home / '.codex'
            cdx.mkdir()
            cache = {
                'models': [
                    {
                        'slug': 'gpt-test-mini',
                        'display_name': 'GPT Test Mini',
                        'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'medium'}],
                    },
                    {'slug': 'qwen-blocked', 'display_name': 'Blocked', 'supported_reasoning_levels': []},
                ]
            }
            (cdx / 'models_cache.json').write_text(json.dumps(cache), encoding='utf-8')
            with mock.patch.object(locator, 'HOME', home):
                cat = locator.list_codex_models('.codex')
                self.assertEqual(cat, [{'id': 'gpt-test-mini', 'name': 'GPT Test Mini', 'efforts': ['low', 'medium']}])
                self.assertEqual(locator.resolve_codex_model_effort('gpt-test-mini', 'follow', 'follow', cat), ('gpt-test-mini', None))
                self.assertEqual(locator.resolve_codex_model_effort('gpt-test-mini', 'follow', 'xhigh', cat), ('gpt-test-mini', 'medium'))
                self.assertEqual(locator.resolve_codex_model_effort('codex-alpha', 'gpt-test-mini', 'low', cat), ('gpt-test-mini', 'low'))

    def test_list_codex_models_cache_hit_and_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cdx = home / '.codex'
            cdx.mkdir()
            cache_file = cdx / 'models_cache.json'
            cache_v1 = {'models': [{'slug': 'gpt-cache-v1', 'display_name': 'V1', 'supported_reasoning_levels': [{'effort': 'high'}]}]}
            cache_v2 = {'models': [{'slug': 'gpt-cache-v2', 'display_name': 'V2', 'supported_reasoning_levels': [{'effort': 'low'}]}]}
            cache_file.write_text(json.dumps(cache_v1), encoding='utf-8')
            locator._CODEX_MODELS_CACHE.clear()
            with mock.patch.object(locator, 'HOME', home):
                orig_read = Path.read_text
                with mock.patch.object(Path, 'read_text', autospec=True, side_effect=orig_read) as spy_read:
                    r1 = locator.list_codex_models('.codex')
                    r2 = locator.list_codex_models('.codex')
                    self.assertEqual(r1, r2)
                    self.assertEqual(spy_read.call_count, 1)
                    # Mutating returned copy must not pollute cache
                    r1[0]['id'] = 'mutated'
                    self.assertEqual(locator.list_codex_models('.codex')[0]['id'], 'gpt-cache-v1')
                    self.assertEqual(spy_read.call_count, 1)
                    # Updating file size/mtime refreshes cache cleanly
                    cache_file.write_text(json.dumps(cache_v2) + '  ', encoding='utf-8')
                    r3 = locator.list_codex_models('.codex')
                    self.assertEqual(r3[0]['id'], 'gpt-cache-v2')
                    self.assertEqual(spy_read.call_count, 2)

    def test_agy_duplicate_fork_title_binds_by_session_id_and_fallback(self):
        import os
        import time

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            uid_a = '11111111-1111-1111-1111-11111111aaaa'
            uid_b = '22222222-2222-2222-2222-22222222bbbb'
            uid_missing = '33333333-3333-3333-3333-33333333cccc'
            tr_a = self._setup_fake_agy(home, uid_a, '研究另想功能缺陷', '')
            base = home / '.gemini' / 'antigravity'
            db = base / 'conversation_summaries.db'
            # Insert a second top-level row with the exact same title (simulating AGY FORK)
            con = sqlite3.connect(db)
            con.execute(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)',
                (uid_b, '研究另想功能缺陷', '', '', 0),
            )
            con.commit()
            con.close()
            # Initially uid_b has no transcript: exact-title fallback must pick valid uid_a
            with mock.patch.object(locator, 'HOME', home):
                fb1 = locator.match_live_thread('AGY', '研究另想功能缺陷')
                self.assertIsNotNone(fb1)
                self.assertEqual(fb1['id'], uid_a)
                # Unknown session_id must return None rather than misbinding to same-title uid_a
                self.assertIsNone(locator.match_live_thread('AGY', '研究另想功能缺陷', session_id=uid_missing))

            # Now create transcript for uid_b as well
            tr_b_dir = base / 'brain' / uid_b / '.system_generated' / 'logs'
            tr_b_dir.mkdir(parents=True, exist_ok=True)
            tr_b = tr_b_dir / 'transcript.jsonl'
            tr_b.write_text(json.dumps({'source': 'MODEL', 'model': 'model-beta-high'}) + '\n', encoding='utf-8')
            now = time.time()
            os.utime(tr_a, (now - 60, now - 60))
            os.utime(tr_b, (now - 10, now - 10))
            with mock.patch.object(locator, 'HOME', home):
                # Explicit session_id resolves both exact duplicates cleanly (case-insensitive)
                hit_a = locator.match_live_thread('AGY', '研究另想功能缺陷', session_id=uid_a.upper())
                hit_b = locator.match_live_thread('AGY', '研究另想功能缺陷', session_id=uid_b)
                hit_empty_title = locator.match_live_thread('AGY', '', session_id=uid_b)
                self.assertEqual(hit_a['id'], uid_a)
                self.assertEqual(hit_b['id'], uid_b)
                self.assertEqual(hit_empty_title['id'], uid_b)
                self.assertEqual(hit_empty_title['title'], '研究另想功能缺陷')
                # Without session_id, newer transcript mtime wins when no annotations exist
                self.assertEqual(locator.match_live_thread('AGY', '研究另想功能缺陷')['id'], uid_b)

            # Explicit annotation last_user_view_time overrides older transcript mtime
            ann_dir = base / 'annotations'
            ann_dir.mkdir(parents=True, exist_ok=True)
            (ann_dir / f'{uid_a}.pbtxt').write_text('title:"研究另想功能缺陷" last_user_view_time:{seconds:2000000000 nanos:500}\n', encoding='utf-8')
            (ann_dir / f'{uid_b}.pbtxt').write_text('title:"研究另想功能缺陷" last_user_view_time:{seconds:1999999999 nanos:500}\n', encoding='utf-8')
            with mock.patch.object(locator, 'HOME', home):
                self.assertEqual(locator.match_live_thread('AGY', '研究另想功能缺陷')['id'], uid_a)

    def test_codex_markdown_name_archived_conflict_and_ellipsis_title(self):
        def _init_codex_profile(home: Path, prof: str, ws: Path, rows: list[tuple], idx_entries: list[dict] | None = None):
            base = home / prof
            sess_dir = base / 'sessions'
            sess_dir.mkdir(parents=True, exist_ok=True)
            db_rows = []
            for uid, fname, archived, name, title in rows:
                rpath = sess_dir / fname
                rpath.write_text('{}\n', encoding='utf-8')
                db_rows.append((uid, str(rpath), str(ws), 'codex-alpha', 'openai', archived, name, title))
            db = base / 'state_5.sqlite'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, model TEXT, '
                'model_provider TEXT, archived INTEGER, name TEXT, title TEXT)'
            )
            con.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)', db_rows)
            con.commit()
            con.close()
            if idx_entries is not None:
                (base / 'session_index.jsonl').write_text(
                    '\n'.join(json.dumps(e, ensure_ascii=False) for e in idx_entries) + '\n',
                    encoding='utf-8',
                )

        # normalize_display_title preserves snake_case identifiers while stripping Markdown syntax
        self.assertEqual(
            locator.normalize_display_title('fix_bug_in_remote_mirror.py 与 **AI Core Studio** `code_var`'),
            'fix_bug_in_remote_mirror.py 与 AI Core Studio code_var',
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ws = home / 'personal'
            ws.mkdir()

            uid_md = '01a2a6cb-a442-76c3-a456-20e1929c5aef'
            uid_arch = '01a2a6cb-0000-7000-8000-000000000001'
            uid_unnamed = '01a2a6cb-0000-7000-8000-000000000002'
            uid_dup1 = '01a2a6cb-0000-7000-8000-000000000003'
            uid_dup2 = '01a2a6cb-0000-7000-8000-000000000004'
            uid_short = '01a2a6cb-0000-7000-8000-000000000005'
            uid_acct2 = '01a2a6cb-0000-7000-8000-000000000006'
            uid_acct3 = '01a2a6cb-0000-7000-8000-000000000007'

            md_name = '你将作为 **AI Core Studio** 的前端与交互主设计师，与后端/桌面壳侧（AGY）并行协作，打造一款精致…'
            ui_plain = '你将作为 AI Core Studio 的前端与交互主设计师，与后端/桌面壳侧（AGY）并行协作，打造一款精致…'
            unnamed_raw = (
                '请梳理 \\*\\*SecondLook\\*\\* 跨机镜像链路并补齐远程会话测试。\\\n'
                '\\\n\\### 一、排查步骤'
            )

            _init_codex_profile(
                home, '.codex', ws,
                rows=[
                    (uid_md, 'md.jsonl', 0, md_name, ''),
                    (uid_arch, 'arch.jsonl', 1, md_name, ''),
                    (uid_unnamed, 'unnamed.jsonl', 0, '', unnamed_raw),
                    (uid_dup1, 'dup1.jsonl', 0, '共享长前缀测试任务之模块一详细实现记录', ''),
                    (uid_dup2, 'dup2.jsonl', 0, '共享长前缀测试任务之模块二详细实现记录', ''),
                    (uid_short, 'short.jsonl', 0, '短标题测试会话名称完整版本', ''),
                ],
                idx_entries=[
                    {'id': uid_arch, 'thread_name': md_name},
                    {'id': uid_md, 'thread_name': md_name},
                ],
            )
            _init_codex_profile(
                home, '.codex-account2', ws,
                rows=[
                    (uid_acct2, 'acct2.jsonl', 0, '第二账号专属 **Codex** 远端任务', ''),
                    (uid_acct3, 'acct3.jsonl', 0, '跨账号重名冲突测试会话', ''),
                ],
            )
            _init_codex_profile(
                home, '.codex-account3', ws,
                rows=[
                    ('01a2a6cb-0000-7000-8000-000000000008', 'acct3b.jsonl', 0, '跨账号重名冲突测试会话', ''),
                ],
            )

            with mock.patch.object(locator, 'HOME', home):
                # 1. Markdown-normalized name binds cleanly even with archived duplicate in session_index
                hit_md = locator.match_live_thread('Codex', ui_plain, '.codex')
                self.assertIsNotNone(hit_md)
                self.assertEqual(hit_md['id'], uid_md)
                self.assertEqual(hit_md['profile'], '.codex')

                # 2. Unnamed multiline Markdown-escaped threads.title matches via unique ellipsis prefix (>=12 chars)
                hit_unnamed = locator.match_live_thread('Codex', '请梳理 SecondLook 跨机镜像链路…', '.codex')
                self.assertIsNotNone(hit_unnamed)
                self.assertEqual(hit_unnamed['id'], uid_unnamed)

                # 3. Ambiguous active prefix returns None (never misbinds)
                self.assertIsNone(locator.match_live_thread('Codex', '共享长前缀测试任务之模块…', '.codex'))

                # 4. Short ellipsis (<12 chars) and NEW_CHAT placeholders return None
                self.assertIsNone(locator.match_live_thread('Codex', '短标题测试…', '.codex'))
                self.assertIsNone(locator.match_live_thread('Codex', '新聊天', '.codex'))
                self.assertIsNone(locator.match_live_thread('Codex', 'New thread', '.codex'))

                # 5. Mirror resolver finds non-default profile and rejects cross-profile ambiguity
                hit_mirror = locator.match_live_thread_for_mirror('Codex', '第二账号专属 Codex 远端任务')
                self.assertIsNotNone(hit_mirror)
                self.assertEqual(hit_mirror['id'], uid_acct2)
                self.assertEqual(hit_mirror['profile'], '.codex-account2')
                self.assertIsNone(locator.match_live_thread_for_mirror('Codex', '跨账号重名冲突测试会话'))


if __name__ == '__main__':
    unittest.main()
