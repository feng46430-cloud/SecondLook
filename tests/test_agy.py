"""Offline regression tests for AGY pipeline, model aliases, persistent anchors and deep insights."""
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import context
import continuity
import live_agy
import perspective
import review


def _iso(seconds_ago=5):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')


def _make_agy_home(root: Path, uid: str, title: str, rows: list[dict]):
    agy_dir = root / '.gemini' / 'antigravity'
    agy_dir.mkdir(parents=True, exist_ok=True)
    db = agy_dir / 'conversation_summaries.db'
    conn = sqlite3.connect(db)
    try:
        conn.execute("""create table conversation_summaries (
            conversation_id text, workspace_uris text, title text,
            parent_conversation_id text, nesting_depth integer, last_modified_time integer
        )""")
        conn.execute(
            "insert into conversation_summaries values (?,?,?,?,?,?)",
            (uid, json.dumps(['file:///X:/example/demo']), title, '', 0, 1700000000),
        )
        conn.commit()
    finally:
        conn.close()
    log = agy_dir / 'brain' / uid / '.system_generated' / 'logs' / 'transcript.jsonl'
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf8')
    return log


@mock.patch.dict(os.environ, {'SECONDLOOK_AGY': '1'})
class AgyPipeline(unittest.TestCase):
    def test_canonical_model_aliases(self):
        self.assertEqual('gemini-4-hydrogen-xhigh', context.canonical_model('AGY', 'gemini-4-hydrogen-tiered-xhigh'))
        self.assertEqual('gemini-4-hydrogen-high', context.canonical_model('AGY', 'gemini-4-hydrogen-tiered-high'))
        self.assertEqual('gemini-4-neon-high', context.canonical_model('AGY', 'gemini-4-neon-high'))
        self.assertEqual('gemini-4-hydrogen-tiered-xhigh', context.canonical_model('Codex', 'gemini-4-hydrogen-tiered-xhigh'))
        self.assertFalse(context.supported('Qwen3'))

    @mock.patch.dict(os.environ, {'SECONDLOOK_AGY': '0'})
    def test_agy_disabled_gate(self):
        self.assertEqual([], list(context.records('AGY')))
        with self.assertRaisesRegex(ValueError, 'AGY'):
            review.dispatch('AGY', 'gemini-4-neon-high', 'test', '.')

    def test_agy_command_and_readonly_policy(self):
        policy = review.agy_policy()
        deny = json.loads(policy.read_text(encoding='utf-8-sig'))['permissions']['deny']
        self.assertTrue(all(k + '(*)' in deny for k in ('command', 'read_file', 'write_file', 'search_web', 'mcp', 'browser_subagent')))
        with mock.patch('review.agy_path', return_value='mock-cli.exe'):
            cli, cmd = review.agy_command('gemini-4-neon-high', review.SCHEMA)
        self.assertEqual('mock-cli.exe', cli)
        self.assertIn('--disable-slash-commands', cmd)
        self.assertIn('--mode', cmd)
        self.assertIn('plan', cmd)

    def test_verify_agy_result_checks_model(self):
        cid = '11111111-2222-3333-4444-555555555555'
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rec = home / '.gemini/antigravity-cli/brain' / cid / '.system_generated/logs/transcript.jsonl'
            rec.parent.mkdir(parents=True, exist_ok=True)
            rec.write_text(json.dumps({'source': 'MODEL', 'model': 'gemini-4-hydrogen-tiered-xhigh'}) + '\n', encoding='utf8')
            raw = json.dumps({
                'event': 'result',
                'result': {'status': 'SUCCESS', 'conversation_id': cid, 'structured_output': {'ok': True}},
            })
            with mock.patch.object(context, 'HOME', home):
                out = review.verify_agy_result(raw, 'gemini-4-hydrogen-xhigh', 'mock-cli.exe')
                self.assertEqual({'ok': True}, out)
            with mock.patch.object(context, 'HOME', home):
                with self.assertRaisesRegex(ValueError, '不一致'):
                    review.verify_agy_result(raw, 'gemini-4-neon-high', 'mock-cli.exe')

    def test_agy_latest_answer_detection(self):
        uid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rows = [
                {'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                 'created_at': _iso(20), 'content': '<USER_REQUEST>帮我把导出做到零学习成本。</USER_REQUEST>'},
                {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': _iso(5), 'model': 'gemini-4-hydrogen-tiered-xhigh',
                 'content': '代码写完了，已经全部完成可以直接使用。'},
            ]
            log = _make_agy_home(home, uid, '导出体验优化', rows)
            data = dict(provider='AGY', id=uid, model='gemini-4-hydrogen-xhigh', withContext=True)
            with mock.patch.object(context, 'HOME', home):
                self.assertEqual('gemini-4-hydrogen-xhigh', context.model_for('AGY', uid))
                aid = live_agy.latest_answer(data)
                self.assertIsNotNone(aid)
                self.assertEqual(64, len(aid))
                # Mid-turn tool_calls must not trigger after-answer.
                rows.append({'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                             'created_at': _iso(2), 'model': 'gemini-4-hydrogen-tiered-xhigh',
                             'tool_calls': [{'name': 'read_file'}]})
                log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf8')
                self.assertIsNone(live_agy.latest_answer(data))
                # Stale completed answer (>1200s old) must not trigger.
                stale_rows = [rows[0], dict(rows[1], created_at=_iso(1500))]
                log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in stale_rows) + '\n', encoding='utf8')
                self.assertIsNone(live_agy.latest_answer(data))
                # Partial trailing line (no newline) must not trigger.
                log.write_bytes(json.dumps(rows[1], ensure_ascii=False).encode('utf8'))
                self.assertIsNone(live_agy.latest_answer(data))

    def test_platform_scoped_menu(self):
        with mock.patch('context.records', return_value=[]) as recs, mock.patch('pathlib.Path.exists', return_value=False):
            context.menu(True, 'Codex')
            recs.assert_called_once_with('Codex', scoped=True)
            recs.reset_mock()
            context.menu(False, 'AGY')
            recs.assert_called_once_with('AGY', scoped=True)


class DeepInsightAndAnchors(unittest.TestCase):
    def test_evidence_gap_and_sycophancy_gating(self):
        t = continuity.Tracker(lambda: 0)
        k = ('AGY', 'thread-1', 'gemini-4-neon-high')
        h = [
            dict(role='user', text='最初目标是让新手零教程完成导出。'),
            dict(role='assistant', text='已经全部完成，编译通过，可以直接使用。'),
        ]
        hints = continuity.guide(h)
        self.assertIn('originGoal', hints)
        self.assertIn('evidenceCheck', hints)
        advice = dict(why='只验证了编译，未验新手实操导出。', angle='blind', decision='challenge', evidence='编译通过')
        # new_path or optional warrant must suppress evidence_gap / sycophancy.
        for bad_warrant in ('new_path', 'optional'):
            t.clear(k)
            res = t.settle(k, h, dict(signal='evidence_gap', warrant=bad_warrant), advice)
            self.assertEqual('keep', res['decision'])
        t.clear(k)
        res = t.settle(k, h, dict(signal='evidence_gap', warrant='contradiction',
                                  target='让新手零教程完成导出', assumption='编译通过即代表可用'), advice)
        self.assertEqual('evidence_gap', res['signal'])
        self.assertEqual('challenge', res['decision'])

        # Sycophancy signal passes with contradiction warrant.
        h2 = h + [
            dict(role='user', text='我觉得还是保留弹窗更好吧？'),
            dict(role='assistant', text='完全同意，弹窗确实更合适。'),
        ]
        res2 = t.settle(k, h2, dict(signal='sycophancy', warrant='contradiction'),
                        dict(why='AI 无新证据顺从改口，旧流失风险未解。', angle='oppose', decision='challenge', evidence='完全同意'))
        self.assertEqual('sycophancy', res2['signal'])

    def test_fixation_cue_detection(self):
        h = [
            dict(role='user', text='目标是提高首次导入成功率。'),
            dict(role='assistant', text='我帮你再改一下弹窗文案。'),
            dict(role='user', text='还是不行，再调一下按钮字号。'),
            dict(role='assistant', text='已微调字号，再试一次。'),
            dict(role='user', text='依然流失很多，继续优化文案。'),
            dict(role='assistant', text='我再改一版文案并打补丁。'),
        ]
        hints = continuity.guide(h)
        self.assertTrue(hints.get('fixationSuspected'))

    def test_persistent_anchor_store_and_blind_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            k = ('AGY', 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', 'gemini-4-neon-high')
            h = [
                dict(role='user', text='最初目标是减少用户主动操作。暂缓云端同步。'),
                dict(role='assistant', text='这里我们默认保留独立悬浮窗，先做按钮菜单。'),
            ]
            t1 = continuity.Tracker(lambda: 0, store_dir=store)
            t1.settle(k, h, dict(
                warrant='contradiction', signal='risk',
                target='减少用户主动操作', route='暂缓云端同步', assumption='默认保留独立悬浮窗',
            ), dict(why='增加了额外按钮点击。', angle='drift', decision='challenge', evidence='先做按钮菜单'))

            # New Tracker instance simulates app restart.
            t2 = continuity.Tracker(lambda: 10, store_dir=store)
            restored = t2.hints(k, h)
            self.assertEqual('减少用户主动操作', restored['originGoal'])
            self.assertEqual('减少用户主动操作', restored['lastTarget'])
            self.assertEqual('暂缓云端同步', restored['deferred'])
            self.assertEqual('默认保留独立悬浮窗', restored['sharedAssumption'])
            self.assertEqual('增加了额外按钮点击。', restored['previous'])

            # Blind (user-only) input must NEVER receive assistant-only quotes from store!
            blind = perspective.independent_input(dict(history=h, draft='继续精简', preference='', partial=False))
            blind_hints = continuity.guide_with_anchors('AGY', k[1], k[2], blind['history'], store_dir=store)
            self.assertEqual('减少用户主动操作', blind_hints['originGoal'])
            self.assertNotIn('sharedAssumption', blind_hints)
            self.assertNotIn('默认保留独立悬浮窗', str(blind_hints))

            # Unrelated history or key gets nothing.
            other_h = [dict(role='user', text='写一首春天的诗'), dict(role='assistant', text='春风吹又生。')]
            self.assertNotIn('previous', t2.hints(k, other_h))
            self.assertNotIn('originGoal', continuity.read_anchors(store, k, other_h))
            self.assertNotIn('previous', t2.hints(('AGY', 'other-id', k[2]), h))

            # Clear removes persisted anchor file.
            t2.clear(k)
            self.assertEqual({}, continuity.read_anchors(store, k, h))


if __name__ == '__main__':
    unittest.main()
