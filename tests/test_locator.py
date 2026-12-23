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
        cat = [
            {'id': 'codex-alpha', 'name': 'codex-alpha', 'efforts': ['low', 'medium', 'high']},
            {'id': 'codex-no-low', 'name': 'codex-no-low', 'efforts': ['medium', 'high']},
        ]
        self.assertTrue(locator.supports_low_effort('codex-alpha', cat))
        self.assertFalse(locator.supports_low_effort('codex-no-low', cat))
        self.assertTrue(locator.supports_low_effort('codex-unknown'))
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

            # Codex profiles: .codex and .codex-work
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

            s2 = home / '.codex-work' / 'sessions'
            s2.mkdir(parents=True, exist_ok=True)
            r_dup2 = s2 / 'dup2.jsonl'; r_dup2.write_text('{}\n', encoding='utf-8'); os.utime(r_dup2, (now - 20, now - 20))
            r_ok2 = s2 / 'ok2.jsonl'; r_ok2.write_text('{}\n', encoding='utf-8'); os.utime(r_ok2, (now - 50, now - 50))
            _make_codex_db(home, '.codex-work', [
                (cdx_dup, str(r_dup2), str(ws), 'codex-beta', 'openai', 0, '重复会话新版', '', 'vscode'),
                (cdx_ok2, str(r_ok2), str(ws), 'codex-beta', 'openai', 0, '第二账号会话', '', 'vscode'),
            ])

            with mock.patch.object(locator, 'HOME', home):
                found = locator.discover_recent_sessions(max_age_s=1800.0, limit=8)
                self.assertEqual([x['id'] for x in found], [agy_fresh, cdx_dup, cdx_ok2])
                self.assertEqual(found[1]['profile'], '.codex-work')
                self.assertEqual(found[1]['title'], '重复会话新版')

                capped = locator.discover_recent_sessions(max_age_s=1800.0, limit=2)
                self.assertEqual([x['id'] for x in capped], [agy_fresh, cdx_dup])

    def test_model_catalog_and_effort_resolution_with_clamp(self):
        agy_cat = [
            {'id': 'model-alpha', 'name': 'Model Alpha', 'efforts': ['low', 'medium', 'high', 'xhigh']},
            {'id': 'model-beta', 'name': 'Model Beta', 'efforts': ['low', 'medium', 'high']},
            {'id': 'model-fixed', 'name': 'Model Fixed', 'efforts': []},
        ]
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-tiered-high', 'follow', 'follow', agy_cat),
            ('model-alpha', 'high', 'model-alpha-high'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'model-beta', 'xhigh', agy_cat),
            ('model-beta', 'high', 'model-beta-high'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'model-fixed', 'low', agy_cat),
            ('model-fixed', None, 'model-fixed'),
        )
        self.assertEqual(
            locator.resolve_agy_model_effort('model-alpha-high', 'follow', 'low', agy_cat),
            ('model-alpha', 'low', 'model-alpha-low'),
        )

        # Codex follow omits effort (None), override clamps, reads models_cache.json, and returns [] without cache
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agy_cache = home / 'agy_models_cache.json'
            with mock.patch.object(locator, 'HOME', home), mock.patch.dict('os.environ', {'SECONDLOOK_AGY_MODELS_CACHE': str(agy_cache)}):
                self.assertEqual(locator.list_codex_models('.codex'), [])
                self.assertEqual(locator.list_agy_models(), [])
                locator.save_agy_models_cache(agy_cat)
                self.assertEqual(locator.list_agy_models(), agy_cat)

            cdx = home / '.codex'
            cdx.mkdir()
            cache = {
                'models': [
                    {
                        'slug': 'codex-test-mini',
                        'display_name': 'Codex Test Mini',
                        'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'medium'}],
                    },
                ]
            }
            (cdx / 'models_cache.json').write_text(json.dumps(cache), encoding='utf-8')
            with mock.patch.object(locator, 'HOME', home):
                cat = locator.list_codex_models('.codex')
                self.assertEqual(cat, [{'id': 'codex-test-mini', 'name': 'Codex Test Mini', 'efforts': ['low', 'medium']}])
                self.assertEqual(locator.resolve_codex_model_effort('codex-test-mini', 'follow', 'follow', cat), ('codex-test-mini', None))
                self.assertEqual(locator.resolve_codex_model_effort('codex-test-mini', 'follow', 'xhigh', cat), ('codex-test-mini', 'medium'))
                self.assertEqual(locator.resolve_codex_model_effort('codex-alpha', 'codex-test-mini', 'low', cat), ('codex-test-mini', 'low'))

    def test_list_codex_models_cache_hit_and_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cdx = home / '.codex'
            cdx.mkdir()
            cache_file = cdx / 'models_cache.json'
            cache_v1 = {'models': [{'slug': 'codex-cache-v1', 'display_name': 'V1', 'supported_reasoning_levels': [{'effort': 'high'}]}]}
            cache_v2 = {'models': [{'slug': 'codex-cache-v2', 'display_name': 'V2', 'supported_reasoning_levels': [{'effort': 'low'}]}]}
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
                    self.assertEqual(locator.list_codex_models('.codex')[0]['id'], 'codex-cache-v1')
                    self.assertEqual(spy_read.call_count, 1)
                    # Updating file size/mtime refreshes cache cleanly
                    cache_file.write_text(json.dumps(cache_v2) + '  ', encoding='utf-8')
                    r3 = locator.list_codex_models('.codex')
                    self.assertEqual(r3[0]['id'], 'codex-cache-v2')
                    self.assertEqual(spy_read.call_count, 2)
                # Removing file clears cache and returns []
                cache_file.unlink()
                self.assertEqual(locator.list_codex_models('.codex'), [])


if __name__ == '__main__':
    unittest.main()
