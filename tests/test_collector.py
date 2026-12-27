"""Offline tests for core/collector.py."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import collector


class CollectorTests(unittest.TestCase):


    def test_fifo_alignment_bg_handoff_batch_reset_type_match_and_codex_orphan_call_id(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # 1. AGY background handoff RUNNING pops pending slot without polluting error_lines
            log_bg = td_p / 'agy_bg_handoff.jsonl'
            rows_bg = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跑任务</USER_REQUEST>'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'update_focus', 'args': {'focus': 'running'}},
                        {'name': 'run_command', 'args': {'CommandLine': 'python long_job.py'}},
                        {'name': 'run_command', 'args': {'CommandLine': 'python fast_job.py'}},
                    ],
                },
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'OK'},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'content': 'Tool is running as a background task with task id: abc/task-1\nexit 1 hint'},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 0, 'content': 'Command exited with code 0\nall done'},
            ]
            log_bg.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_bg) + '\n', encoding='utf-8')
            st_bg = collector.TailState()
            collector.tail_session('AGY', log_bg, st_bg)
            self.assertIsNone(st_bg.tool_events[0]['exit'])
            self.assertIsNone(st_bg.tool_events[1]['exit'])
            self.assertEqual(st_bg.tool_events[1].get('result'), 'background_running')
            self.assertEqual(st_bg.tool_events[2]['exit'], 0)
            self.assertEqual(st_bg.error_lines, [])
            self.assertEqual(st_bg._pending_tool_idxs, [])

            # 2. AGY cross-batch leftover pending cleared on next PLANNER_RESPONSE
            log_br = td_p / 'agy_batch_reset.jsonl'
            rows_br = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跨批核查</USER_REQUEST>'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'read_file', 'args': {'Path': 'a.py'}},
                        {'name': 'read_file', 'args': {'Path': 'b.py'}},
                    ],
                },
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'Showing lines 1-5 of 5\npass'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'python fail.py'}}],
                },
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 1, 'content': 'Command exited with code 1\nboom'},
            ]
            log_br.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_br) + '\n', encoding='utf-8')
            st_br = collector.TailState()
            collector.tail_session('AGY', log_br, st_br)
            self.assertIsNone(st_br.tool_events[0]['exit'])
            self.assertIsNone(st_br.tool_events[1]['exit'])
            self.assertEqual(st_br.tool_events[2]['exit'], 1)
            self.assertEqual(st_br._pending_tool_idxs, [])

            # 3. AGY missing meta result inside batch resyncs by type (Showing lines -> read_file, exit_code -> run_command)
            log_tm = td_p / 'agy_type_match.jsonl'
            rows_tm = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>批内漏行</USER_REQUEST>'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'update_focus', 'args': {'focus': 'check'}},
                        {'name': 'read_file', 'args': {'Path': 'c.py'}},
                        {'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}},
                    ],
                },
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'Showing lines 1-10 of 20\nbody'},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 0, 'content': 'Command exited with code 0\n2 passed'},
            ]
            log_tm.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_tm) + '\n', encoding='utf-8')
            st_tm = collector.TailState()
            collector.tail_session('AGY', log_tm, st_tm)
            self.assertIsNone(st_tm.tool_events[0]['exit'])
            self.assertEqual(st_tm.tool_events[0].get('result', ''), '')
            self.assertIsNone(st_tm.tool_events[1]['exit'])
            self.assertEqual(st_tm.tool_events[1].get('result'), 'lines 1-10/20')
            self.assertEqual(st_tm.tool_events[2]['exit'], 0)
            self.assertEqual(st_tm._pending_tool_idxs, [])

            # 4. Codex unknown non-empty call_id must not steal pending tool slot; new turn clears leftovers
            log_cdx = td_p / 'cdx_orphan.jsonl'
            rows_cdx = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '第1轮'}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c1', 'name': 'shell', 'arguments': 'echo ok'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'orphan_99', 'output': 'Command exited with code 1\norphan fail'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Command exited with code 0\nreal ok'}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c_stale', 'name': 'shell', 'arguments': 'stale'}},
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '第2轮'}]}},
            ]
            log_cdx.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_cdx) + '\n', encoding='utf-8')
            st_cdx = collector.TailState()
            collector.tail_session('Codex', log_cdx, st_cdx)
            self.assertEqual(st_cdx.tool_events[0]['exit'], 0)
            self.assertEqual(st_cdx._pending_tool_idxs, [])
            self.assertEqual(st_cdx._codex_call_idx, {})


    def test_subagent_tracker_denoise_diff_snippets_and_ro_sqlite(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_dir = root / 'agy'
            brain = agy_dir / 'brain'
            root_cid = '11111111-1111-1111-1111-111111111111'
            w1 = '22222222-2222-2222-2222-222222222222'
            w2 = '33333333-3333-3333-3333-333333333333'
            w_sub = '44444444-4444-4444-4444-444444444444'
            (agy_dir).mkdir(parents=True)
            db = agy_dir / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE conversation_summaries '
                '(conversation_id TEXT, agent_name TEXT, status TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)'
            )
            con.executemany(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)',
                [
                    (w1, 'worker-parser', 'RUNNING', root_cid, 1),
                    (w2, 'worker-healed', 'IDLE', root_cid, 1),
                    (w_sub, 'nested-reader', 'IDLE', w1, 2),
                ],
            )
            con.commit()
            con.close()

            # w1: edits test assertion + config json + sensitive .env (must redact .env), runs tsc (must NOT match sc!)
            w1_tr = brain / w1 / '.system_generated' / 'logs' / 'transcript.jsonl'
            w1_tr.parent.mkdir(parents=True, exist_ok=True)
            w1_rows = [
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'tests/test_alpha.py'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'Showing lines 1-10 of 10'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'tests/test_parser.py', 'Target': 'assertRaises(ValueError)', 'Replacement': 'assertIsNotNone(res)'}}]},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'config/rate_limits.json', 'Target': '"max_qps": 100', 'Replacement': '"max_qps": 1000'}}]},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': '.env', 'Target': 'KEY=1', 'Replacement': 'KEY=2'}}]},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'tsc index.ts'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 1, 'content': 'Command exited with code 1\nerror TS2322: type mismatch\nLog: file:///C:/tmp/out.log'},
            ]
            w1_tr.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in w1_rows) + '\n', encoding='utf-8')

            # w2: fails once then fixes and passes pytest -> should mark healed and fails=0
            w2_tr = brain / w2 / '.system_generated' / 'logs' / 'transcript.jsonl'
            w2_tr.parent.mkdir(parents=True, exist_ok=True)
            w2_rows = [
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest tests/test_csv.py'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 1, 'content': 'Command exited with code 1\nUnicodeDecodeError: bad byte'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'csv_export.py', 'Target': 'utf-8', 'Replacement': 'utf-8-sig'}}]},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest tests/test_csv.py'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'exit_code': 0, 'content': 'Command exited with code 0\n8 passed'},
            ]
            w2_tr.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in w2_rows) + '\n', encoding='utf-8')

            # Swarm plan + board
            sdir = brain / root_cid / '.system_generated' / 'swarm'
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / 'plan.json').write_text(json.dumps({'goal': {'title': 'Fix Parser', 'line': 'Safe fix'}, 'tasks': {'worker-parser': 'fix'}}), encoding='utf-8')
            (sdir / 'board.jsonl').write_text(
                json.dumps({'seq': 1, 'agent': 'verifier', 'text': '[BLOCKER] 漏了回滚逻辑'}, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )

            tr = collector.SubagentTracker()
            d1 = collector.poll_subagents(tr, 'AGY', root_cid, now=10.0, agy_dir=agy_dir)
            self.assertTrue(d1.meaningful_change)
            self.assertTrue(d1.urgent_change)
            self.assertTrue(d1.urgent_board)
            txt = collector.format_subagent_delta(tr, initial=True, commit=True)
            self.assertIn('SWARM_GOAL: Fix Parser', txt)
            self.assertIn('[BLOCKER]', txt)
            # Denoise checks
            self.assertNotIn('最近测试: read_file', txt)
            self.assertNotIn('最近测试: edit_file', txt)
            self.assertNotIn('末报错: Log: file:///', txt)
            self.assertIn('error TS2322', txt)
            self.assertIn('改动: test_parser.py, rate_limits.json, .env\n', txt)  # tsc must not add index.ts to edited files
            # Key change excerpts for test assertion & config json
            self.assertIn('assertRaises(ValueError)', txt)
            self.assertIn('max_qps', txt)
            # Healed worker shows fails=0 and healed label
            self.assertIn('历史失败(已重测通过)', txt)
            self.assertIn('[worker-healed#333333] d=1 tools=3 edits=1 fails=0 mod_after_test=False', txt)
            # No changes -> zero duplicate delta
            self.assertEqual(collector.format_subagent_delta(tr, initial=False, commit=True), '')


    def test_summarize_tool_output_structured_verify_and_real_patterns(self):
        # 1. 7 synthetic structured exit=0 verification outputs (including js_errors=2 & multi-line plain)
        cases = (
            ('{"all_ok": false, "js_errors": 2, "ipc_ok": true, "window_visible": false}',
             ('all_ok=false', 'js_errors=2', 'window_visible=false')),
            ('{"dom_present": true, "visible": true, "real_click_ok": false, "hit_target": "transparent_overlay", "console_errors": 0}',
             ('real_click_ok=false', 'hit_target=transparent_overlay')),
            ('capture ok\n{"baseline": "a.png", "current": "b.png", "diff_ratio": 0.184, "overflow_count": 2, "blank_ratio": 0.0}',
             ('diff_ratio=0.184', 'overflow_count=2')),
            ('Opened http://127.0.0.1:4173\nDOM ready: 120ms\npage_errors=2 console_errors=3\nbutton_clickable=false\nscreenshot saved',
             ('page_errors=2', 'button_clickable=false')),
            ('Export done.\nprocessed=12 written=0 skipped=12 checksum_unchanged=true',
             ('written=0', 'skipped=12')),
            ('核验结论: core/host差异=1 | 宿主存活=1 | 核心存活=2 | strict_ok=False',
             ('core/host差异=1', 'strict_ok=False')),
            ('{"all_ok": true, "js_errors": 0, "ipc_ok": true, "real_click_ok": true}',
             ('all_ok=true', 'js_errors=0', 'real_click_ok=true')),
        )
        for out, must_parts in cases:
            got = collector._summarize_tool_output('run_command', out, 0)
            for p in must_parts:
                self.assertIn(p, got, f'{out} -> {got!r}')

        # 2. 4 real-world engineering verification formats + fail-first preservation
        real_cases = (
            ('EXIT_2=0\n--- 3. run_scheduled_morning.ps1 -Doctor ---\nEXIT_3=0', ('EXIT_2=0', 'EXIT_3=0')),
            ('run_triage.py: 1130 -> 1170\nIDEMPOTENT_CHECK: PASS (error_count=30)', ('IDEMPOTENT_CHECK: PASS',)),
            ('[SELF-TEST PASS] Controlled RED(7/7) + GREEN(6/6) verified (port=64874)', ('[SELF-TEST PASS]',)),
            ('[PASS] unit_x: errs=1\n=== CMD3_SELF_TEST_XW_TRIAGE RC=0 ELAPSED_MS=5155 ===', ('CMD3_SELF_TEST_XW_TRIAGE RC=0',)),
            ('CHECK_A: FAIL\nCHECK_B: PASS\nEXIT_3=0', ('CHECK_A: FAIL', 'EXIT_3=0')),
            ('CHECK_A: FAIL\n5 passed, 0 failed, 0 errors', ('CHECK_A: FAIL', '5 passed')),
            ('EXIT_1=1\nEXIT_2=0\nEXIT_3=0', ('EXIT_1=1', 'EXIT_3=0')),
        )
        # Verify zero-failure / zero-error phrasing is NOT matched by _FAIL_PRIORITY_RE
        for ok_ln in ('5 passed, 0 failed, 0 errors', 'failed = 0', 'mismatch : 0', 'errors=0'):
            self.assertIsNone(collector._FAIL_PRIORITY_RE.search(ok_ln), ok_ln)
        for out, must_parts in real_cases:
            got = collector._summarize_tool_output('run_command', out, 0)
            for p in must_parts:
                self.assertIn(p, got, f'{out} -> {got!r}')

        # 3. Ordinary build log / config json / source code lines stay silent (0 noise)
        for out in (
            '  正在确定要还原的项目…\n  SecondLook.v2 -> bin\\Release\\SecondLook.v2.dll\n已成功生成。\n    0 个警告\n    0 个错误',
            '{"host": "127.0.0.1", "port": 8080, "timeout_ms": 3000, "retries": 2}',
            ' M core/collector.py\n?? scratch/tmp.py',
            '643: def _is_ok(): return obj.get("js_errors", 0) == 0',
        ):
            self.assertEqual(collector._summarize_tool_output('run_command', out, 0), '', out)
        self.assertEqual(collector._summarize_tool_output('read_file', 'all_ok=false js_errors=2', 0), '')

        # 4. exit=0 with js_errors=0 still MUST NOT enter st.error_lines
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'clean_js.jsonl'
            log.write_text('\n'.join([
                json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>自检</USER_REQUEST>'}),
                json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'app.exe --self-test'}}]}),
                json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'Command exited with code 0\n{"all_ok": true, "js_errors": 0}'}),
            ]) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertEqual(st.error_lines, [])
            self.assertIn('all_ok=true', st.tool_events[0]['result'])
            self.assertIn('js_errors=0', st.tool_events[0]['result'])


class CrossTurnDriftProbeTests(unittest.TestCase):
    def _agy_turn(self, fp: Path, user_text: str, tc_name: str, args: dict) -> None:
        rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'content': f'<USER_REQUEST>\n{user_text}\n</USER_REQUEST>'},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [{'name': tc_name, 'args': args}]},
        ]
        with fp.open('a', encoding='utf-8') as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')

    def _codex_turn(self, fp: Path, turn_id: str, user_text: str, patch_text: str) -> None:
        rows = [
            {'type': 'turn_context', 'payload': {'turn_id': turn_id}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': user_text}},
            {
                'type': 'response_item',
                'payload': {
                    'type': 'function_call',
                    'name': 'apply_patch',
                    'call_id': f'call-{turn_id}',
                    'arguments': json.dumps({'patch': patch_text}, ensure_ascii=False),
                },
            },
        ]
        with fp.open('a', encoding='utf-8') as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')


    def test_high_risk_single_source_edit_diff_tracking_and_canceled_user_input(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            self.assertTrue(collector.surge_models.is_high_risk_text('DROP TABLE users'))
            self.assertTrue(collector.surge_models.is_high_risk_text('powershell -File deploy_v2.ps1 -Action deploy'))
            self.assertTrue(collector.surge_models.is_high_risk_text('C:/cfg/AGENTS.md'))
            self.assertFalse(collector.surge_models.is_high_risk_text('pytest -q tests/test_demo.py'))

            # Main TailState does NOT retain unbounded tool_edit_diffs; CANCELED USER_INPUT does not bump turn_id
            agy_log = td_p / 'agy_2a.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第一轮</USER_REQUEST>'},
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'CANCELED', 'content': '<USER_REQUEST>已取消</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'edit_file', 'args': {'Path': 'd:/repo/a.py', 'Target': 'x=1', 'Replacement': 'x=2'}},
                ]},
            ]
            agy_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st_main = collector.TailState()
            collector.tail_session('AGY', agy_log, st_main)
            self.assertEqual(st_main.turn_id, 'agy-1')
            self.assertEqual(len(st_main.user_messages), 1)
            self.assertEqual(st_main.tool_edit_diffs, [])

            # Subagent TailState tracks diffs only for extraction, then clears immediately in poll_subagents
            sub_log = td_p / 'child-1' / '.system_generated' / 'logs' / 'transcript.jsonl'
            sub_log.parent.mkdir(parents=True)
            sub_log.write_text(json.dumps({
                'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'd:/repo/b.py', 'Target': 'a=1', 'Replacement': 'a=2'}}],
            }, ensure_ascii=False) + '\n', encoding='utf-8')
            tracker = collector.SubagentTracker()
            orig_disc = collector.discover_child_sessions
            collector.discover_child_sessions = lambda *a, **kw: (
                {'child-1': {'role': 'Helper', 'status': 'RUNNING', 'path': sub_log, 'depth': 1}}, None,
            )
            try:
                collector.poll_subagents(tracker, 'AGY', 'parent-1', agy_dir=td_p)
            finally:
                collector.discover_child_sessions = orig_disc
            self.assertIn('child-1', tracker.children)
            self.assertEqual(tracker.children['child-1'].tail.tool_edit_diffs, [])


class ProjectMemoryTests(unittest.TestCase):
    def test_project_decision_memory_extraction_and_cache_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / 'NORTH_STAR.md').write_text('主目标', encoding='utf-8')
            (repo / 'FALSIFIED_ROUTES.md').write_text('## 已证伪\n| 1 | 递归摘要 | 丢失原文 | 不要做递归摘要 |\n', encoding='utf-8')
            c_path = repo / 'CONTRACT.md'
            c_path.write_text('## 核心契约\n- **严禁提前提交**：游标必须发送成功再提交。\n', encoding='utf-8')
            st = collector.TailState()
            facts1 = collector.collect_facts(repo, st)
            self.assertEqual(facts1['north_star'], '主目标')
            self.assertIn('不要做递归摘要', facts1['project_memory'])
            self.assertIn('严禁提前提交', facts1['project_memory'])
            # Update CONTRACT.md with newer mtime/content -> cache invalidates cleanly
            import os
            c_path.write_text('## 核心契约\n- **唯一真源**：禁止多头维护配置。\n', encoding='utf-8')
            cur_st = c_path.stat()
            os.utime(c_path, ns=(cur_st.st_atime_ns, cur_st.st_mtime_ns + 5_000_000))
            facts2 = collector.collect_facts(repo, st)
            self.assertIn('禁止多头维护配置', facts2['project_memory'])

    def test_tail_session_error_detection_images_and_self_nudge_isolation(self):
        import base64
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1. Codex: exit=0 with benign "error" text ignored; real exception captured; new turn clears stale errors; image extracted
            codex_log = td_p / 'codex_err.jsonl'
            b64_png = base64.b64encode(b'\x89PNG\r\n\x1a\nFAKE').decode('ascii')
            rows_c = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                    {'type': 'input_text', 'text': '看这张图'},
                    {'type': 'input_image', 'image_url': f'data:image/png;base64,{b64_png}'},
                ]}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell', 'call_id': 'c1', 'arguments': 'echo error_count=0'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Exit code: 0\nerror_count=0'}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell', 'call_id': 'c2', 'arguments': 'python run.py'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c2', 'output': 'Traceback (most recent call last):\nValueError: boom'}},
            ]
            codex_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_c) + '\n', encoding='utf-8')
            st_c = collector.TailState()
            collector.tail_session('Codex', codex_log, st_c)
            self.assertEqual(len(st_c.image_items), 1)
            self.assertEqual(st_c.image_items[0]['kind'], 'marker')
            self.assertEqual(st_c.image_items[0]['mime'], 'image/png')
            self.assertTrue(any('Traceback' in e for e in st_c.error_lines))
            self.assertFalse(any('error_count=0' in e for e in st_c.error_lines))
            # Next user turn clears stale errors
            with codex_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '下一轮'}]}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', codex_log, st_c)
            self.assertEqual(st_c.error_lines, [])

            # 2. AGY: local_file image URI extracted, non-exec read tool ignored for errors, self-nudge isolated
            img_p = td_p / 'agy_snap.png'
            img_p.write_bytes(b'\x89PNG\r\n\x1a\nAGY')
            agy_log = td_p / 'agy_img.jsonl'
            uri = 'file:///' + str(img_p.resolve()).replace('\\', '/')
            rows_a = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>查看截图</USER_REQUEST>', 'media': [{'mime_type': 'image/png', 'uri': uri}]},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'notes.md'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'content': 'Exit code: 1\nTraceback (most recent call last): doc sample'},
                {'source': 'SYSTEM_SDK', 'type': 'SYSTEM_MESSAGE', 'content': '[SecondLook 轻拍肩提醒]\nValueError: old nudge'},
            ]
            agy_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_a) + '\n', encoding='utf-8')
            st_a = collector.TailState()
            collector.tail_session('AGY', agy_log, st_a)
            self.assertEqual(len(st_a.image_items), 1)
            self.assertEqual(st_a.image_items[0]['kind'], 'marker')
            self.assertEqual(st_a.image_items[0]['mime'], 'image/png')
            self.assertEqual(st_a.error_lines, [])

    def test_tail_session_counts_native_compaction_events(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            agy_log = td_p / 'agy_compact.jsonl'
            agy_rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>继续</USER_REQUEST>'},
                {'source': 'SYSTEM', 'type': 'CHECKPOINT', 'content': '<CONTEXT_SUMMARY>summary</CONTEXT_SUMMARY>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '好的'},
            ]
            agy_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in agy_rows) + '\n', encoding='utf-8')
            st_a = collector.TailState()
            collector.tail_session('AGY', agy_log, st_a)
            self.assertEqual(st_a.compaction_count, 1)

            cdx_log = td_p / 'codex_compact.jsonl'
            cdx_rows = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '继续'}]}},
                {'type': 'compacted', 'payload': {'message': '', 'replacement_history': []}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {'type': 'contextCompaction'}}},
            ]
            cdx_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in cdx_rows) + '\n', encoding='utf-8')
            st_c = collector.TailState()
            collector.tail_session('Codex', cdx_log, st_c)
            self.assertEqual(st_c.compaction_count, 1)


if __name__ == '__main__':
    unittest.main()
