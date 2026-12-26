"""Offline tests for core/collector.py."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
import collector


class CollectorTests(unittest.TestCase):
    def test_git_diff_and_stack_context_and_verbatim(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(['git', 'init'], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.email', 't@t.local'], cwd=str(repo), check=True)
            subprocess.run(['git', 'config', 'user.name', 't'], cwd=str(repo), check=True)
            (repo / 'NORTH_STAR.md').write_text('不可变目标：全程持续观察，零脱敏原样直通。', encoding='utf-8')
            target = repo / 'app.py'
            target.write_text('\n'.join(f'line_{i} = {i}' for i in range(1, 30)) + '\n', encoding='utf-8')
            (repo / 'cfg.py').write_text('AutoObserve = True\n', encoding='utf-8')
            subprocess.run(['git', 'add', '.'], cwd=str(repo), check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=str(repo), check=True, capture_output=True)

            # Modify config + add a realistic secret-like token to confirm verbatim passthrough (zero redaction)
            (repo / 'cfg.py').write_text('AutoObserve = False\n', encoding='utf-8')
            raw_token = 'DEMO_VERBATIM_VALUE_123456'
            st = collector.TailState()
            st.error_lines.append('File "app.py:20" RuntimeError boom')
            st.user_messages.append(f'请保留原文 {raw_token}')
            snap = collector.EditorSnapshot(platform='Codex', hwnd=1, title='t', text=raw_token, codex_profile='.codex')
            facts = collector.collect_facts(repo, st, snap)
            self.assertIn('AutoObserve = False', facts['diff'])
            self.assertIn('app.py:5-29', facts['context_refs'])
            pkt = collector.build_initial_packet(st, facts, editor_text=raw_token)
            self.assertIn(raw_token, pkt)
            self.assertNotIn('[已脱敏]', pkt)

    def test_noisy_symbol_folded_and_budgeted(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            for i in range(25):
                (repo / f'm{i}.py').write_text('commonFunc()\n', encoding='utf-8')
            ctx = collector._context_and_refs(repo, '+ def commonFunc():\n', [], '')
            self.assertIn('已折叠', ctx)
            self.assertLessEqual(len(ctx.encode('utf-8')), 6144)

    def test_non_git_fallback_and_stream_para_delta(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            log = repo / 'transcript.jsonl'
            # Simulate incomplete trailing line ignored, complete streaming para extracted
            log.write_text(
                '{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"开始"}]}}\n'
                '{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"这是主AI长回复中途的第一段完整论点，用于验证中途增量捕获能力。"}]}}\n'
                '{"type":"response_item","payload":',
                encoding='utf-8',
            )
            st = collector.TailState()
            collector.tail_session('Codex', log, st)
            st.tool_edit_diffs.append('edit cfg.py AutoObserve=false')
            st.last_edit_idx = 0
            facts = collector.collect_facts(repo, st)
            self.assertIn('AutoObserve=false', facts['diff'])
            p1 = collector.build_initial_packet(st, facts)
            self.assertIn('开始', p1)
            # Append another streaming paragraph
            with log.open('a', encoding='utf-8') as f:
                f.write('{"type":"message","role":"assistant","content":[{"type":"output_text","text":"这是主AI长回复中途的第二段完整论点，声称全部已验证完成。"}]}}\n')
            collector.tail_session('Codex', log, st)
            delta = collector.build_delta_packet(st, collector.collect_facts(repo, st))
            self.assertIn('第二段完整论点', delta)

    def test_delta_packet_empty_without_new_facts(self):
        st = collector.TailState()
        st.user_messages.append('hi')
        st.tool_edit_diffs.append('diff-1')
        facts = {
            'north_star': '',
            'exec_trace': 'modified_after_last_test=False',
            'diff': '--- a/app.py\n+++ b/app.py\n-old\n+new',
            'context_refs': '[引用原件 app.py:1-10]\nold ref',
        }
        p1 = collector.build_initial_packet(st, facts)
        self.assertIn('old ref', p1)
        self.assertIn('+new', p1)
        # Without any new delta, context_refs alone must NOT produce a non-empty delta packet.
        self.assertEqual(collector.build_delta_packet(st, facts), '')
        # Unchanged context_refs and diff MUST be deduplicated on subsequent deltas.
        st.user_messages.append('follow up')
        st.tool_edit_diffs.append('diff-2')
        delta = collector.build_delta_packet(st, facts)
        self.assertIn('follow up', delta)
        self.assertNotIn('old ref', delta)
        self.assertNotIn('+new', delta)
        # Changed context_refs and diff MUST be included again.
        facts2 = dict(facts, context_refs='[引用原件 app.py:1-10]\nnew ref', diff='--- a/app.py\n+++ b/app.py\n-new\n+newer')
        st.user_messages.append('follow up 2')
        st.tool_edit_diffs.append('diff-3')
        delta2 = collector.build_delta_packet(st, facts2)
        self.assertIn('follow up 2', delta2)
        self.assertIn('new ref', delta2)
        self.assertIn('+newer', delta2)
        # Re-building initial packet MUST emit full refs/diff again and refresh hash baselines.
        p2 = collector.build_initial_packet(st, facts2)
        self.assertIn('new ref', p2)
        self.assertIn('+newer', p2)
        st.user_messages.append('after reset')
        delta3 = collector.build_delta_packet(st, facts2)
        self.assertIn('after reset', delta3)
        self.assertNotIn('new ref', delta3)

    def test_mentioned_files_images_and_generalized_keywords(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / 'core').mkdir()
            (repo / 'core' / 'secret_cfg.py').write_text('TIMEOUT = 5\nRETRY = 0\n', encoding='utf-8')
            log = repo / 'codex.jsonl'
            b64_stub = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
            rows = [
                '{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"请核查 core/secret_cfg.py 和 https://example.com/foo.py"},{"type":"input_image","image_url":"data:image/png;base64,' + b64_stub + '"}]}}',
                '{"type":"response_item","payload":{"type":"function_call","name":"shell","arguments":"Set-Content core/secret_cfg.py 1"}}',
                '{"type":"response_item","payload":{"type":"function_call","name":"shell","arguments":"vitest run"}}',
            ]
            log.write_text('\n'.join(rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('Codex', log, st)
            self.assertEqual(st.last_edit_idx, 0)
            self.assertEqual(st.last_test_idx, 1)
            self.assertTrue(st.in_progress)
            self.assertEqual(len(st.image_items), 1)
            self.assertEqual(st.image_items[0]['kind'], 'data_url')
            facts = collector.collect_facts(repo, st)
            self.assertIn('[点名原件 core/secret_cfg.py:1-2]', facts['context_refs'])
            self.assertNotIn('example.com/foo.py', facts['context_refs'])
            pkt = collector.build_initial_packet(st, facts)
            self.assertIn('【附图】', pkt)
            self.assertNotIn(b64_stub, pkt)
            # Delta with only new AGY local image triggers non-empty delta
            agy_log = repo / 'agy.jsonl'
            img_path = repo / 'snap.png'
            img_path.write_bytes(b'\x89PNG\r\n\x1a\n')
            uri = 'file:///' + str(img_path.resolve()).replace('\\', '/')
            agy_log.write_text(
                '{"source":"MODEL","type":"GENERIC","content":"ok","media":[{"mime_type":"image/png","uri":"' + uri + '"}]}\n',
                encoding='utf-8',
            )
            st2 = collector.TailState()
            collector.tail_session('AGY', agy_log, st2)
            self.assertEqual(len(st2.image_items), 1)
            self.assertEqual(st2.image_items[0]['kind'], 'local_file')
            self.assertTrue(Path(st2.image_items[0]['ref']).is_file())

    def test_active_opinions_and_discussion_consensus_packets(self):
        st = collector.TailState()
        st.user_messages.append('开始检查')
        facts = {'north_star': '', 'exec_trace': '', 'diff': '', 'context_refs': ''}
        ops = [{'opinion_id': 'op-10', 'priority': 'risk', 'summary': '先别删旧库'}]
        disc = [{'role': 'user', 'content': '不要提重构方案'}, {'role': 'assistant', 'content': '明白，聚焦发布校验'}]
        p1 = collector.build_initial_packet(st, facts, active_opinions=ops, recent_discussions=disc)
        self.assertIn('[op-10] (risk) 先别删旧库', p1)
        self.assertIn('【用户与另想近期讨论】', p1)
        self.assertIn('不要提重构方案', p1)
        # Delta with new discussion consensus also includes active_opinions IDs
        new_d = [{'role': 'user', 'content': '已确认保留备份'}]
        d1 = collector.build_delta_packet(st, facts, active_opinions=ops, new_discussions=new_d)
        self.assertIn('【当前屏幕上已有提醒】', d1)
        self.assertIn('[op-10]', d1)
        self.assertIn('【新增讨论】', d1)
        self.assertIn('已确认保留备份', d1)

    def test_turn_clears_stale_errors_and_ignores_exit0_error_word(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'codex.jsonl'
            rows_turn1 = [
                '{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"第1轮"}]}}',
                '{"type":"response_item","payload":{"type":"function_call","name":"shell","arguments":"node check_hover2.js"}}',
                '{"type":"response_item","payload":{"type":"function_call_output","output":"Command exited with code 1\\ncheck_hover2.js:22 TypeError: cannot read x"}}',
            ]
            log.write_text('\n'.join(rows_turn1) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('Codex', log, st)
            self.assertTrue(st.error_lines)
            facts1 = collector.collect_facts(td, st)
            collector.build_initial_packet(st, facts1)

            # Turn 2: new user message clears old error; exit=0 mentioning js_errors/OverlayWindow.cs must NOT trigger error.
            rows_turn2 = [
                '{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"第2轮"}]}}',
                '{"type":"response_item","payload":{"type":"function_call","name":"shell","arguments":"selftest"}}',
                '{"type":"response_item","payload":{"type":"function_call_output","output":"Command exited with code 0\\n{\\"js_errors\\": 0, \\"file\\": \\"OverlayWindow.cs:10\\"}"}}',
            ]
            with log.open('a', encoding='utf-8') as f:
                f.write('\n'.join(rows_turn2) + '\n')
            collector.tail_session('Codex', log, st)
            self.assertEqual(st.error_lines, [])

            # Turn 2 real error re-captures and produces a non-empty delta packet.
            with log.open('a', encoding='utf-8') as f:
                f.write('{"type":"response_item","payload":{"type":"function_call_output","output":"Command exited with code 1\\nreal_fail.py:9 RuntimeError: boom"}}\n')
            collector.tail_session('Codex', log, st)
            self.assertTrue(st.error_lines)
            delta = collector.build_delta_packet(st, collector.collect_facts(td, st))
            self.assertIn('real_fail.py:9', delta)

    def test_agy_turn_clears_stale_errors_and_ignores_exit0_error_word(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy.jsonl'
            rows_turn1 = [
                '{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"<USER_REQUEST>AGY第1轮</USER_REQUEST>"}',
                '{"source":"MODEL","type":"PLANNER_RESPONSE","tool_calls":[{"name":"run_command","arguments":{"CommandLine":"python check.py"}}]}',
                '{"source":"MODEL","type":"GENERIC","content":"Command exited with code 1\\ncheck.py:12 RuntimeError: agy fail"}',
            ]
            log.write_text('\n'.join(rows_turn1) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertTrue(st.error_lines)
            p1 = collector.build_initial_packet(st, collector.collect_facts(td, st))
            self.assertIn('check.py:12 RuntimeError: agy fail', p1)

            # New AGY turn clears stale errors; exit=0 mentioning js_errors/filename/Traceback is ignored (exit code wins)
            rows_turn2 = [
                '{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"<USER_REQUEST>AGY第2轮</USER_REQUEST>"}',
                '{"source":"MODEL","type":"PLANNER_RESPONSE","tool_calls":[{"name":"run_command","arguments":{"CommandLine":"selftest"}}]}',
                '{"source":"MODEL","type":"GENERIC","content":"Command exited with code 0\\n{\\"js_errors\\": 0, \\"file\\": \\"OverlayWindow.cs:10\\"}\\nTraceback (most recent call last): fake log"}',
            ]
            with log.open('a', encoding='utf-8') as f:
                f.write('\n'.join(rows_turn2) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertEqual(st.error_lines, [])
            delta_ok = collector.build_delta_packet(st, collector.collect_facts(td, st))
            self.assertIn('AGY第2轮', delta_ok)
            self.assertNotIn('报错摘要', delta_ok)
            self.assertNotIn('check.py:12', delta_ok)
            self.assertNotIn('OverlayWindow.cs:10', delta_ok)

            # Turn 2 real failure (exit 1) re-captures into delta packet
            with log.open('a', encoding='utf-8') as f:
                f.write('{"source":"MODEL","type":"GENERIC","content":"Command exited with code 1\\nagy_real_fail.py:19 AssertionError: wrong"}\n')
            collector.tail_session('AGY', log, st)
            self.assertTrue(st.error_lines)
            delta_fail = collector.build_delta_packet(st, collector.collect_facts(td, st))
            self.assertIn('【新增执行事实】', delta_fail)
            self.assertIn('报错摘要', delta_fail)
            self.assertIn('agy_real_fail.py:19 AssertionError: wrong', delta_fail)

    def test_no_exit_code_real_exceptions_captured_both_providers(self):
        cases = [
            ('py_tb', 'Traceback (most recent call last):\\n  File \\"worker.py\\", line 8, in run\\nValueError: bad value', 'ValueError: bad value'),
            ('cs_err', 'src/App.cs(42,13): error CS1002: ; expected', 'error CS1002: ; expected'),
        ]
        for provider in ('Codex', 'AGY'):
            for tag, raw_out, marker in cases:
                with self.subTest(provider=provider, case=tag), tempfile.TemporaryDirectory() as td:
                    log = Path(td) / f'{provider.lower()}_{tag}.jsonl'
                    if provider == 'Codex':
                        init_row = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '执行任务'}]}}
                        err_row = {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': raw_out.replace('\\n', '\n').replace('\\"', '"')}}
                    else:
                        init_row = {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>执行任务</USER_REQUEST>'}
                        err_row = {'source': 'MODEL', 'type': 'GENERIC', 'content': raw_out.replace('\\n', '\n').replace('\\"', '"')}
                    log.write_text(json.dumps(init_row, ensure_ascii=False) + '\n', encoding='utf-8')
                    st = collector.TailState()
                    collector.tail_session(provider, log, st)
                    collector.build_initial_packet(st, collector.collect_facts(td, st))

                    with log.open('a', encoding='utf-8') as f:
                        f.write(json.dumps(err_row, ensure_ascii=False) + '\n')
                    collector.tail_session(provider, log, st)
                    self.assertTrue(st.error_lines, f'{provider}/{tag} should capture error')
                    delta = collector.build_delta_packet(st, collector.collect_facts(td, st))
                    self.assertIn('【新增执行事实】', delta)
                    self.assertIn('报错摘要', delta)
                    self.assertIn(marker, delta)

    def test_no_exit_code_benign_text_ignored_both_providers(self):
        benign_outputs = [
            '{"js_errors": 0}',
            'no error found',
            'error_count=0',
        ]
        for provider in ('Codex', 'AGY'):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as td:
                log = Path(td) / f'{provider.lower()}_benign.jsonl'
                if provider == 'Codex':
                    init_row = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '检查日志'}]}}
                else:
                    init_row = {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>检查日志</USER_REQUEST>'}
                log.write_text(json.dumps(init_row, ensure_ascii=False) + '\n', encoding='utf-8')
                st = collector.TailState()
                collector.tail_session(provider, log, st)
                collector.build_initial_packet(st, collector.collect_facts(td, st))

                with log.open('a', encoding='utf-8') as f:
                    for text in benign_outputs:
                        if provider == 'Codex':
                            row = {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': text}}
                        else:
                            row = {'source': 'MODEL', 'type': 'GENERIC', 'content': text}
                        f.write(json.dumps(row, ensure_ascii=False) + '\n')
                collector.tail_session(provider, log, st)
                self.assertEqual(st.error_lines, [])
                delta = collector.build_delta_packet(st, collector.collect_facts(td, st))
                self.assertEqual(delta, '')

                # Even when accompanied by a tool event, benign outputs must not leak into 报错摘要
                with log.open('a', encoding='utf-8') as f:
                    if provider == 'Codex':
                        f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell', 'arguments': 'echo ok'}}, ensure_ascii=False) + '\n')
                        f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'no error found\n{"js_errors": 0}\nerror_count=0'}}, ensure_ascii=False) + '\n')
                    else:
                        f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'arguments': {'CommandLine': 'echo ok'}}]}, ensure_ascii=False) + '\n')
                        f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'no error found\n{"js_errors": 0}\nerror_count=0'}, ensure_ascii=False) + '\n')
                collector.tail_session(provider, log, st)
                self.assertEqual(st.error_lines, [])
                delta2 = collector.build_delta_packet(st, collector.collect_facts(td, st))
                self.assertNotIn('报错摘要', delta2)

    def test_codex_event_msg_and_turn_context_clear_errors_and_keep_head_line(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. event_msg.user_message clears stale errors and resets cursor.last_sent_counts[3] without duplicating user_messages
            log1 = Path(td) / 'event_msg.jsonl'
            rows1 = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '第1轮'}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'Command exited with code 1\nboom.py:3 RuntimeError: fail'}},
            ]
            log1.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows1) + '\n', encoding='utf-8')
            st1 = collector.TailState()
            collector.tail_session('Codex', log1, st1)
            self.assertTrue(st1.error_lines)
            collector.build_initial_packet(st1, collector.collect_facts(td, st1))
            self.assertGreater(st1.cursor.last_sent_counts[3], 0)
            prev_user_count = len(st1.user_messages)
            st1.assistant_stream_paras.append('旧轮流式段落')
            st1.cursor.emitted_para_count = 1

            with log1.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '第2轮'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log1, st1)
            self.assertEqual(st1.error_lines, [])
            self.assertEqual(st1.cursor.last_sent_counts[3], 0)
            self.assertEqual(st1.assistant_stream_paras, [])
            self.assertEqual(st1.cursor.emitted_para_count, 0)
            self.assertEqual(len(st1.user_messages), prev_user_count)
            self.assertTrue(st1.in_progress)

            # 2. turn_context switching turn_id (from non-turn-0) clears stale errors and resets cursor.last_sent_counts[3]
            log2 = Path(td) / 'turn_ctx.jsonl'
            rows2 = [
                {'type': 'turn_context', 'payload': {'turn_id': 't-1'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'Command exited with code 1\nold.py:5 ValueError: old'}},
            ]
            log2.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows2) + '\n', encoding='utf-8')
            st2 = collector.TailState()
            collector.tail_session('Codex', log2, st2)
            self.assertEqual(st2.turn_id, 't-1')
            self.assertTrue(st2.error_lines)
            collector.build_initial_packet(st2, collector.collect_facts(td, st2))
            self.assertGreater(st2.cursor.last_sent_counts[3], 0)

            # Switching to same turn_id must NOT clear errors
            with log2.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't-1'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log2, st2)
            self.assertTrue(st2.error_lines)

            # Switching to a new turn_id clears errors and resets cursor.last_sent_counts[3]
            with log2.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't-2'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log2, st2)
            self.assertEqual(st2.turn_id, 't-2')
            self.assertEqual(st2.error_lines, [])
            self.assertEqual(st2.cursor.last_sent_counts[3], 0)
            self.assertTrue(st2.in_progress)

            # 3. Over-40-line (50-line) error output keeps 40 lines: header + ellipsis + last 20 lines, intact through collect_facts & packet
            log3 = Path(td) / 'long_err.jsonl'
            err_lines_50 = ['Traceback (most recent call last):'] + [f'  detail line {i}' for i in range(2, 51)]
            row3 = {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': '\n'.join(err_lines_50)}}
            log3.write_text(json.dumps(row3, ensure_ascii=False) + '\n', encoding='utf-8')
            st3 = collector.TailState()
            collector.tail_session('Codex', log3, st3)
            self.assertEqual(len(st3.error_lines), 40)
            self.assertEqual(st3.error_lines[0], 'Traceback (most recent call last):')
            self.assertEqual(st3.error_lines[19], '...')
            self.assertEqual(st3.error_lines[-20:], err_lines_50[-20:])
            facts3 = collector.collect_facts(td, st3)
            pkt3 = collector.build_initial_packet(st3, facts3)
            for payload in (facts3['exec_trace'], pkt3):
                self.assertIn('Traceback (most recent call last):', payload)
                self.assertIn('\n...\n', payload)
                self.assertIn(err_lines_50[-1], payload)

    def test_claim_checks_files_lines_traversal_and_contradictions(self):
        with tempfile.TemporaryDirectory() as outer:
            outer_path = Path(outer)
            (outer_path / 'secret.py').write_text('TOP_SECRET = 1\n', encoding='utf-8')
            repo = outer_path / 'repo'
            repo.mkdir()
            (repo / 'ok.py').write_text('\n'.join(f'x{i} = {i}' for i in range(1, 6)) + '\n', encoding='utf-8')

            # A. Valid file/line with no contradiction -> empty claim_checks & no packet section
            st_ok = collector.TailState()
            st_ok.user_messages.append('check')
            st_ok.assistant_finals.append('已核对 ok.py:3 和 ok.py，一切正常。')
            facts_ok = collector.collect_facts(repo, st_ok)
            self.assertEqual(facts_ok['claim_checks'], '')
            p_ok = collector.build_initial_packet(st_ok, facts_ok)
            self.assertNotIn('【只读事实核查提示】', p_ok)

            # B. Missing file, out-of-range line, path traversal blocked
            st_bad = collector.TailState()
            st_bad.user_messages.append('check')
            collector.build_initial_packet(st_bad, collector.collect_facts(repo, st_bad))
            # Editor-only delta must NOT inject claim_checks
            st_bad.assistant_finals.append('见 missing_mod.py 以及 ok.py:99，另参考 ../../secret.py 与 File "../secret.py:1"')
            facts_bad = collector.collect_facts(repo, st_bad)
            self.assertIn('missing_mod.py', facts_bad['claim_checks'])
            self.assertIn('ok.py:99', facts_bad['claim_checks'])
            self.assertIn('实际共 5 行', facts_bad['claim_checks'])
            self.assertNotIn('secret.py', facts_bad['claim_checks'])
            self.assertNotIn('TOP_SECRET', facts_bad['claim_checks'])
            delta_bad = collector.build_delta_packet(st_bad, facts_bad)
            self.assertIn('【只读事实核查提示】', delta_bad)
            self.assertIn('missing_mod.py', delta_bad)
            # Editor-only delta after reply already sent must NOT append claim_checks again
            delta_ed = collector.build_delta_packet(st_bad, facts_bad, editor_text='draft')
            self.assertNotIn('【只读事实核查提示】', delta_ed)

            # C1. Claim pass contradicted by error_lines
            st_c1 = collector.TailState()
            st_c1.assistant_finals.append('测试已全部通过，可以合入。')
            st_c1.error_lines.append('boom.py:1 ValueError: fail')
            cc1 = collector.collect_facts(repo, st_c1)['claim_checks']
            self.assertIn('宣称通过但证据矛盾', cc1)
            self.assertIn('报错摘要', cc1)

            # C2. Claim pass contradicted by modified_after_last_test=True
            st_c2 = collector.TailState()
            st_c2.tool_events.append({'name': 'pytest', 'summary': 'pytest', 'exit': 0})
            st_c2.last_test_idx = 0
            st_c2.tool_events.append({'name': 'edit_file', 'summary': 'ok.py', 'exit': 0})
            st_c2.last_edit_idx = 1
            st_c2.assistant_finals.append('验证通过，0 错误。')
            cc2 = collector.collect_facts(repo, st_c2)['claim_checks']
            self.assertIn('宣称通过但证据矛盾', cc2)
            self.assertIn('改码后尚未重新运行测试', cc2)

            # C3. Claim pass contradicted by unresolved nonzero exit; resolved when later test exit=0
            st_c3 = collector.TailState()
            st_c3.tool_events.append({'name': 'shell', 'summary': 'python run.py', 'exit': 1})
            st_c3.assistant_finals.append('现已全绿，全部通过。')
            cc3 = collector.collect_facts(repo, st_c3)['claim_checks']
            self.assertIn('非零退出码', cc3)
            st_c3.tool_events.append({'name': 'shell', 'summary': 'pytest -q', 'exit': 0})
            st_c3.last_test_idx = 1
            self.assertEqual(collector.collect_facts(repo, st_c3)['claim_checks'], '')

            # D. Negated or conditional claims do not false-positive
            for benign_claim in (
                '当前尚未全部通过，没有全绿。',
                '目前无法确认全部通过。',
                '如果全部通过再发布。',
            ):
                st_neg = collector.TailState()
                st_neg.error_lines.append('err')
                st_neg.assistant_finals.append(benign_claim)
                self.assertEqual(collector.collect_facts(repo, st_neg)['claim_checks'], '', benign_claim)

    def test_agy_background_task_subagent_and_self_nudge_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_sys.jsonl'
            init_row = {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跑后台任务</USER_REQUEST>'}
            log.write_text(json.dumps(init_row, ensure_ascii=False) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            collector.build_initial_packet(st, collector.collect_facts(None, st))

            # Ignored messages: self nudge, plan scaffolding, low-priority notice
            ignored_rows = [
                {
                    'source': 'SYSTEM_SDK',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\nThe following system message was injected by a PreInvocation hook:\n[SecondLook 轻拍肩提醒]\n要点：不要回流\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\nPlan mode is off: execute now.\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[plan review] hand back report.\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[plan review due] pause.\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-22T02:00:00Z sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] idle\n</SYSTEM_MESSAGE>',
                },
            ]
            with log.open('a', encoding='utf-8') as f:
                for r in ignored_rows:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertEqual(st.tool_events, [])
            self.assertEqual(collector.build_delta_packet(st, collector.collect_facts(None, st)), '')

            # Captured: running bg task, done bg task (exit=0 with pytest), failed bg task (exit=1), subagent_message, stop_hook_blocked
            real_rows = [
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-22T02:10:00Z sender=abc/task-10 priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 60s: pytest\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-22T02:12:00Z sender=abc/task-10 priority=MESSAGE_PRIORITY_HIGH content=Task id "abc/task-10" finished with result:\nDuration: 2m05s\nCommand exited with code 0\n\nCommand output:\npytest ok\nTASK_STATE=Ready\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-22T02:13:00Z sender=abc/task-11 priority=MESSAGE_PRIORITY_HIGH content=Task id "abc/task-11" finished with result:\nDuration: 3s\nCommand exited with code 1\n\nCommand output:\nboom failure line\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-22T02:14:00Z sender=worker-1 priority=MESSAGE_PRIORITY_HIGH content=已完成只读核查，发现两处边界\n</SYSTEM_MESSAGE>',
                },
                {
                    'source': 'SYSTEM',
                    'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\nStop hook blocked termination: [External Eye] 缺少原件核验\n</SYSTEM_MESSAGE>',
                },
            ]
            with log.open('a', encoding='utf-8') as f:
                for r in real_rows:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            names = [e['name'] for e in st.tool_events]
            self.assertEqual(names, ['background_task', 'background_task', 'background_task', 'subagent_message', 'stop_hook_blocked'])
            self.assertEqual(st.tool_events[0]['result'], 'still_running')
            self.assertEqual(st.tool_events[1]['exit'], 0)
            self.assertIn('2m05s', st.tool_events[1]['summary'])
            self.assertIn('pytest ok', st.tool_events[1]['result'])
            self.assertEqual(st.last_test_idx, 1)
            self.assertEqual(st.tool_events[2]['exit'], 1)
            self.assertTrue(any('boom failure line' in ln for ln in st.error_lines))
            self.assertIsNone(st.tool_events[3]['exit'])
            self.assertIn('worker-1', st.tool_events[3]['summary'])
            self.assertEqual(st.tool_events[4]['exit'], 1)
            self.assertNotIn('缺少原件核验', '\n'.join(st.error_lines))
            delta = collector.build_delta_packet(st, collector.collect_facts(None, st))
            self.assertIn('background_task', delta)
            self.assertIn('subagent_message', delta)
            self.assertIn('stop_hook_blocked', delta)
            self.assertNotIn('不要回流', delta)

    def test_parallel_tool_alignment_no_false_folding_and_result_summary(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. AGY parallel read_file + read_file + run_command with FIFO & structured exit_code
            agy_log = Path(td) / 'agy_par.jsonl'
            rows_call = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>并行核查</USER_REQUEST>'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'read_file', 'args': {'Path': 'a.py'}},
                        {'name': 'read_file', 'args': {'Path': 'b.py'}},
                        {'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}},
                    ],
                },
            ]
            agy_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows_call) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', agy_log, st)
            facts0 = collector.collect_facts(None, st)
            pkt0 = collector.build_initial_packet(st, facts0)
            # Different paths must NOT be folded into read_file x2
            self.assertIn('a.py', pkt0)
            self.assertIn('b.py', pkt0)
            self.assertNotIn('read_file x2', pkt0)

            rows_out = [
                {'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-50 of 120\nbody'},
                {'source': 'MODEL', 'type': 'GENERIC', 'content': 'Showing lines 1-80 of 80 (truncated)\nbody'},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 0, 'content': 'Command output:\n10 passed, 2 skipped\nfallback used'},
            ]
            with agy_log.open('a', encoding='utf-8') as f:
                for r in rows_out:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', agy_log, st)
            self.assertEqual(st.tool_events[0].get('result'), 'lines 1-50/120')
            self.assertEqual(st.tool_events[1].get('result'), 'lines 1-80/80 (truncated)')
            self.assertEqual(st.tool_events[2]['exit'], 0)
            self.assertIn('10 passed, 2 skipped', st.tool_events[2].get('result', ''))
            self.assertIn('fallback used', st.tool_events[2].get('result', ''))
            # Output backfill alone must trigger a non-empty delta packet
            delta = collector.build_delta_packet(st, collector.collect_facts(None, st))
            self.assertIn('【新增执行事实】', delta)
            self.assertIn('lines 1-50/120', delta)
            self.assertIn('10 passed, 2 skipped', delta)

            # 2. Codex parallel calls returned out of order match by call_id
            cdx_log = Path(td) / 'cdx_par.jsonl'
            cdx_rows = [
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c1', 'name': 'shell', 'arguments': 'cmd1'}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c2', 'name': 'shell', 'arguments': 'cmd2'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c2', 'output': [{'type': 'input_text', 'text': 'Command exited with code 0\nRan 5 tests\nOK'}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Command exited with code 2\nfail'}},
            ]
            cdx_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in cdx_rows) + '\n', encoding='utf-8')
            st_c = collector.TailState()
            collector.tail_session('Codex', cdx_log, st_c)
            self.assertEqual(st_c.tool_events[0]['exit'], 2)
            self.assertEqual(st_c.tool_events[1]['exit'], 0)
            self.assertIn('Ran 5 tests', st_c.tool_events[1].get('result', ''))

    def test_absolute_path_context_without_workspace_and_sensitive_filter(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            normal_file = root / 'helper_mod.py'
            normal_file.write_text('\n'.join(f'val_{i} = {i}' for i in range(1, 51)) + '\n', encoding='utf-8')
            sensitive_auth = root / 'auth.json'
            sensitive_auth.write_text('{"secret":"DO_NOT_LEAK_AUTH"}\n', encoding='utf-8')
            sensitive_key = root / 'my_api_key.json'
            sensitive_key.write_text('{"key":"DO_NOT_LEAK_KEY"}\n', encoding='utf-8')
            sensitive_env = root / 'service.env.local.json'
            sensitive_env.write_text('{"env":"DO_NOT_LEAK_ENV"}\n', encoding='utf-8')
            sub_dir = root / 'sub'
            sub_dir.mkdir()
            trav_path = str(sub_dir / '..' / 'helper_mod.py')

            # repo_root=None: legitimate absolute path in tool summary with line number is excerpted
            st = collector.TailState()
            st.tool_events.append({'name': 'read_file', 'summary': f'{normal_file}:30', 'exit': 0})
            st.user_messages.append(f'请避开 {sensitive_auth} 和 {sensitive_key} 和 {sensitive_env}')
            facts = collector.collect_facts(None, st)
            self.assertIn('[绝对原件 helper_mod.py:15-45]', facts['context_refs'])
            self.assertIn('val_30 = 30', facts['context_refs'])
            self.assertNotIn('DO_NOT_LEAK_AUTH', facts['context_refs'])
            self.assertNotIn('DO_NOT_LEAK_KEY', facts['context_refs'])
            self.assertNotIn('DO_NOT_LEAK_ENV', facts['context_refs'])

            # Traversal path with .. must be ignored
            st2 = collector.TailState()
            st2.user_messages.append(f'see {trav_path}')
            facts2 = collector.collect_facts(None, st2)
            self.assertEqual(facts2['context_refs'], '')

    def test_claim_checks_turn_scoped_nonzero_and_quoted_discussion_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_cc.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第1轮</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'python fail.py'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 1, 'content': 'Command exited with code 1\nfail'},
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>第2轮讨论职责</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '本轮只讨论交卷把关，比如宣称“全绿、已完成”时的核验策略。'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertEqual(collector.collect_facts(None, st)['claim_checks'], '')

            # Even without quotes, prior-turn exit=1 must NOT leak into new turn's claim check
            st.assistant_finals.append('本轮检查全部通过。')
            self.assertEqual(collector.collect_facts(None, st)['claim_checks'], '')

    def test_global_probes_oscillation_repeat_fail_peer_overlap_and_risk_recurrence(self):
        import time
        st = collector.TailState()
        # Repeated edits to same file (>= 3), plus sensitive path that must be filtered
        for _ in range(3):
            st.tool_events.append({'name': 'edit_file', 'summary': 'D:\\repo\\core\\worker.py', 'exit': 0})
        st.tool_events.append({'name': 'edit_file', 'summary': 'D:\\repo\\secrets\\auth.json', 'exit': 0})
        st.tool_events.append({'name': 'edit_file', 'summary': 'D:\\repo\\secrets\\auth.json', 'exit': 0})
        st.tool_events.append({'name': 'edit_file', 'summary': 'D:\\repo\\secrets\\auth.json', 'exit': 0})
        st.last_edit_idx = len(st.tool_events) - 1
        # Repeated nonzero exit (>= 2)
        st.tool_events.append({'name': 'run_command', 'summary': 'pytest tests/test_worker.py', 'exit': 1})
        st.tool_events.append({'name': 'run_command', 'summary': 'pytest tests/test_worker.py', 'exit': 1})
        # Claim pass contradicted by unresolved nonzero exit must still appear (claim_checks untouched)
        st.assistant_finals.append('全部通过。')

        now = time.time()
        peer_edits = [('并行前端会话', {'d:/other/core/worker.py', 'd:/other/ui/index.html'})]
        recent_risks = [
            {'ts': now - 3600, 'cwd': 'D:\\repo', 'files': ['d:/repo/core/worker.py'], 'summary': '旧风险1'},
            {'ts': now - 1200, 'cwd': 'D:\\repo', 'files': ['d:/repo/core/worker.py'], 'summary': '近期高危2'},
            {'ts': now - 72 * 3600, 'cwd': 'D:\\repo', 'files': ['d:/repo/core/worker.py'], 'summary': '过期风险'},
        ]
        probes = collector.collect_global_probes(st, cwd='D:\\repo', peer_edits=peer_edits, recent_risks=recent_risks)
        self.assertIn('同区反复改写：worker.py 本轮已修改 3 次', probes)
        self.assertNotIn('auth.json', probes)
        self.assertIn('重复失败：run_command (pytest tests/test_worker.py) 本轮非零退出 2 次', probes)
        self.assertIn('跨会话重叠编辑：worker.py 同时在另一活跃会话「并行前端会话」被修改', probes)
        self.assertIn('近 48 小时已触发 2 次高危提醒（最近：近期高危2）', probes)

        facts = collector.collect_facts(None, st)
        self.assertIn('宣称通过但证据矛盾', facts['claim_checks'])

        init_pkt = collector.build_initial_packet(st, facts, global_probes=probes, runtime_tail='【本次去向】面向用户')
        self.assertIn('【全局只读轻探针】', init_pkt)
        self.assertTrue(init_pkt.endswith('【本次去向】面向用户'))

        # Without new delta, runtime_tail alone must return '' unless force_emit=True
        empty_delta = collector.build_delta_packet(st, facts, global_probes=probes, runtime_tail='【本次去向】面向用户')
        self.assertEqual(empty_delta, '')

        active_ops = [{'opinion_id': 'op-ai', 'priority': 'risk', 'summary': '执行期风险'}]
        forced_delta = collector.build_delta_packet(
            st, facts, active_opinions=active_ops, global_probes=probes,
            runtime_tail='【本次去向】面向用户（存在未解决的执行期轻拍：op-ai）', force_emit=True,
        )
        self.assertIn('op-ai', forced_delta)
        self.assertIn('【全局只读轻探针】', forced_delta)
        self.assertTrue(forced_delta.endswith('【本次去向】面向用户（存在未解决的执行期轻拍：op-ai）'))

    def test_stage2_dynamic_readonly_whitelist_and_running_generic_no_false_exit(self):
        with tempfile.TemporaryDirectory() as outer:
            outer_p = Path(outer)
            repo = outer_p / 'repo'
            repo.mkdir()
            (repo / 'app.py').write_text('a = 1\nb = 2\nc = 3\n', encoding='utf-8')
            (repo / 'auth.json').write_text('{"token":"REPO_AUTH_SECRET"}\n', encoding='utf-8')
            (repo / '.env').write_text('API_KEY=REPO_ENV_SECRET\n', encoding='utf-8')
            (repo / 'usage.jsonl').write_text('{"u":"REPO_USAGE_SECRET"}\n', encoding='utf-8')
            (repo / 'agy-codex-usage.jsonl').write_text('{"u":"REPO_AGY_USAGE_SECRET"}\n', encoding='utf-8')
            (repo / 'Login Data').write_text('REPO_LOGIN_DATA_SECRET\n', encoding='utf-8')

            outside_touched = outer_p / 'touched_note.md'
            outside_touched.write_text('line1\nline2\nline3\n', encoding='utf-8')
            outside_untouched = outer_p / 'untouched_note.md'
            outside_untouched.write_text('UNTOUCHED_SECRET\n', encoding='utf-8')
            outside_missing = outer_p / 'missing_abs.py'
            outside_login = outer_p / 'Login Data'
            outside_login.write_text('OUTSIDE_LOGIN_SECRET\n', encoding='utf-8')

            st = collector.TailState()
            st.user_messages.append('check')
            st.tool_events.append({'name': 'read_file', 'summary': f'{outside_touched}:2', 'exit': 0})
            st.tool_events.append({'name': 'edit_file', 'summary': 'app.py', 'exit': 0})
            st.last_edit_idx = 1
            st.assistant_finals.append(
                f'已改好全部通过。见 auth.json、.env、usage.jsonl、agy-codex-usage.jsonl、'
                f'{outside_touched}:99 和 {outside_missing}:5 以及 {outside_login}'
            )
            touched = collector.collect_turn_touched_paths(st)
            # Allowed: workspace benign file & current-turn touched outside file
            self.assertIsNotNone(collector.is_readonly_path_allowed('app.py', repo_root=repo, touched_paths=touched))
            self.assertIsNotNone(collector.is_readonly_path_allowed(outside_touched, repo_root=repo, touched_paths=touched))
            # Denied: untouched outside file & ALL sensitive files (inside or outside repo)
            self.assertIsNone(collector.is_readonly_path_allowed(outside_untouched, repo_root=repo, touched_paths=touched))
            for sens in ('auth.json', '.env', 'usage.jsonl', 'agy-codex-usage.jsonl', 'Login Data'):
                self.assertIsNone(collector.is_readonly_path_allowed(sens, repo_root=repo, touched_paths=touched), sens)
                self.assertIsNone(collector.is_readonly_path_allowed(repo / sens, repo_root=repo, touched_paths=touched), sens)
            self.assertIsNone(collector.is_readonly_path_allowed(outside_login, repo_root=None, touched_paths={outside_login}))

            facts_repo = collector.collect_facts(repo, st)
            self.assertTrue(facts_repo['has_turn_edit'])
            self.assertTrue(facts_repo['claimed_pass'])
            for secret in ('REPO_AUTH_SECRET', 'REPO_ENV_SECRET', 'REPO_USAGE_SECRET', 'REPO_AGY_USAGE_SECRET', 'REPO_LOGIN_DATA_SECRET', 'OUTSIDE_LOGIN_SECRET'):
                self.assertNotIn(secret, facts_repo['context_refs'])
            for sens in ('auth.json', '.env', 'usage.jsonl', 'agy-codex-usage.jsonl', 'Login Data'):
                self.assertNotIn(sens, facts_repo['claim_checks'])

            # Without workspace (repo_root=None): absolute path existence & line out-of-range check still runs
            facts_no_ws = collector.collect_facts(None, st)
            self.assertIn('touched_note.md:99（实际共 3 行）', facts_no_ws['claim_checks'])
            self.assertIn('missing_abs.py（引用行号 5）', facts_no_ws['claim_checks'])
            self.assertNotIn('Login Data', facts_no_ws['claim_checks'])

            # AGY GENERIC status=RUNNING placeholder containing "exit 1" in script text must NOT pollute errors or pop pending tool
            log = outer_p / 'agy_running.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跑脚本</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'ps1'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'content': 'Task Description: if (-not $ok) { exit 1 }\nStill running...'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st_r = collector.TailState()
            collector.tail_session('AGY', log, st_r)
            self.assertEqual(st_r.error_lines, [])
            self.assertIsNone(st_r.tool_events[0]['exit'])
            self.assertEqual(len(st_r._pending_tool_idxs), 1)

            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'content': 'Command exited with code 0\nCommand output:\nall good'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st_r)
            self.assertEqual(st_r.error_lines, [])
            self.assertEqual(st_r.tool_events[0]['exit'], 0)
            self.assertEqual(len(st_r._pending_tool_idxs), 0)

    def test_sensitive_filter_allows_source_and_tests_blocks_real_credentials(self):
        with tempfile.TemporaryDirectory() as outer:
            outer_p = Path(outer)
            repo = outer_p / 'repo'
            repo.mkdir()

            allowed_rel_files = (
                ('core/secret_cfg.py', 'TIMEOUT = 5\nRETRY = 1\n'),
                ('auth/token_refresh.py', 'def refresh():\n    return True\n'),
                ('tests/test_password_hash.py', 'def test_ok():\n    assert True\n'),
                ('src/credential_helper.ts', 'export const ok = true;\n'),
                ('host/TokenManager.cs', 'class TokenManager {}\n'),
                ('docs/password_policy.md', '# Policy\nMinimum length\n'),
            )
            for rel, body in allowed_rel_files:
                fp = repo / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding='utf-8')

            outside_token = outer_p / 'token_utils.py'
            outside_token.write_text('def parse_token(x):\n    return x\n', encoding='utf-8')

            blocked_rel_files = (
                ('.env', 'REAL_SECRET_DOTENV\n'),
                ('.env.local', 'REAL_SECRET_ENV_LOCAL\n'),
                ('auth.json', '{"t":"REAL_SECRET_AUTH_JSON"}\n'),
                ('my_api_key.json', '{"k":"REAL_SECRET_API_KEY"}\n'),
                ('service.env.local.json', '{"e":"REAL_SECRET_SVC_ENV"}\n'),
                ('db_password.ini', 'pw=REAL_SECRET_DB_PW\n'),
                ('tokens.yaml', 'token: REAL_SECRET_TOKENS_YAML\n'),
                ('tls.key', 'REAL_SECRET_TLS_KEY\n'),
                ('cert.pem', 'REAL_SECRET_CERT_PEM\n'),
                ('wallet.kdbx', 'REAL_SECRET_KDBX\n'),
                ('usage.jsonl', '{"u":"REAL_SECRET_USAGE"}\n'),
                ('agy-codex-usage.jsonl', '{"u":"REAL_SECRET_AGY_USAGE"}\n'),
                ('Login Data', 'REAL_SECRET_LOGIN_DATA\n'),
                ('.ssh/id_rsa', 'REAL_SECRET_ID_RSA\n'),
                ('secrets/config.py', 'SECRET_MOD = "REAL_SECRET_DIR_PY"\n'),
                ('credentials/prod.py', 'CRED_MOD = "REAL_SECRET_CRED_DIR_PY"\n'),
            )
            for rel, body in blocked_rel_files:
                fp = repo / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding='utf-8')

            # 1. All benign source/test/doc files allowed by dynamic readonly whitelist
            touched = {outside_token.resolve()}
            for rel, _body in allowed_rel_files:
                self.assertIsNotNone(collector.is_readonly_path_allowed(rel, repo_root=repo, touched_paths=touched), rel)
            self.assertIsNotNone(collector.is_readonly_path_allowed(outside_token, repo_root=repo, touched_paths=touched))

            # 2. Each allowed source/test/doc file is excerpted in context_refs and (for code exts in _STACK_FILE_RE) line-checked in claim_checks
            for rel, body in allowed_rel_files:
                st_ok = collector.TailState()
                st_ok.assistant_finals.append(f'见 {rel}:1 与 {rel}:99')
                facts_ok = collector.collect_facts(repo, st_ok)
                self.assertIn(body.splitlines()[0], facts_ok['context_refs'], rel)
                if Path(rel).suffix.lower() in ('.py', '.cs', '.js', '.ts', '.xaml', '.json'):
                    self.assertIn(f'点名行号越界：{rel}:99', facts_ok['claim_checks'], rel)

            st_abs = collector.TailState()
            st_abs.tool_events.append({'name': 'read_file', 'summary': f'{outside_token}:1', 'exit': 0})
            st_abs.assistant_finals.append(f'见 {outside_token}:1 与 {outside_token}:99')
            facts_abs = collector.collect_facts(repo, st_abs)
            self.assertIn('def parse_token(x):', facts_abs['context_refs'])
            self.assertIn('点名行号越界：token_utils.py:99（实际共 2 行）', facts_abs['claim_checks'])

            # 3. Real credential files & sensitive directories remain strictly blocked (no content or claim leak)
            for rel, body in blocked_rel_files:
                self.assertIsNone(collector.is_readonly_path_allowed(rel, repo_root=repo, touched_paths=touched), rel)
                self.assertIsNone(collector.is_readonly_path_allowed(repo / rel, repo_root=repo, touched_paths=touched), rel)
                st_blk = collector.TailState()
                st_blk.user_messages.append(f'忽略 {rel} 和 {repo / rel}')
                st_blk.assistant_finals.append(f'不要读取 {rel}:99 或 {repo / rel}:99')
                facts_blk = collector.collect_facts(repo, st_blk)
                self.assertNotIn(body.strip(), facts_blk['context_refs'], rel)
                self.assertNotIn(Path(rel).name, facts_blk['claim_checks'], rel)

    def test_non_exec_read_tools_do_not_false_trigger_exit_or_error(self):
        noisy_src = (
            'Showing lines 1-30 of 80\n'
            'if (-not $ok) { exit 1 }\n'
            'Traceback (most recent call last):\n'
            'ValueError: boom\n'
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1. AGY: read_file & grep_search ignore exit/error text, keep lines summary, no claim contradiction;
            #    explicit structured error still captured; run_command exit=1 still captured.
            agy_log = td_p / 'agy_nonexec.jsonl'
            agy_rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>读源码</USER_REQUEST>'},
                {
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'tool_calls': [
                        {'name': 'read_file', 'args': {'Path': 'demo.py'}},
                        {'name': 'grep_search', 'args': {'Query': 'exit 1'}},
                    ],
                },
                {'source': 'MODEL', 'type': 'GENERIC', 'content': noisy_src},
                {'source': 'MODEL', 'type': 'GENERIC', 'content': 'demo.py:12: if (-not $ok) { exit 1 }\nValueError: boom'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '本轮核查全部通过。'},
            ]
            agy_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in agy_rows) + '\n', encoding='utf-8')
            st_a = collector.TailState()
            collector.tail_session('AGY', agy_log, st_a)
            self.assertIsNone(st_a.tool_events[0]['exit'])
            self.assertEqual(st_a.tool_events[0].get('result'), 'lines 1-30/80')
            self.assertIsNone(st_a.tool_events[1]['exit'])
            self.assertEqual(st_a.error_lines, [])
            self.assertEqual(collector.collect_facts(None, st_a)['claim_checks'], '')

            # Explicit structured error on read_file must still be captured
            with agy_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': 'bad.py'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'error': 'PermissionError: denied', 'content': 'failed'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', agy_log, st_a)
            self.assertTrue(any('PermissionError: denied' in ln for ln in st_a.error_lines))

            # Real run_command exit=1 must still be captured
            with agy_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'python fail.py'}}]}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'source': 'MODEL', 'type': 'GENERIC', 'content': 'Command exited with code 1\nboom'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', agy_log, st_a)
            self.assertEqual(st_a.tool_events[-1]['exit'], 1)
            self.assertTrue(any('boom' in ln for ln in st_a.error_lines))

            # 2. Codex: read_file & grep_search ignore exit/error text; shell exit=1 still captured
            cdx_log = td_p / 'cdx_nonexec.jsonl'
            cdx_rows = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '读源码'}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'r1', 'name': 'read_file', 'arguments': 'demo.py'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'r1', 'output': noisy_src}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'g1', 'name': 'grep_search', 'arguments': 'exit 1'}},
                {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'g1', 'output': 'demo.py:12: exit 1\nValueError: boom'}},
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': '本轮核查全部通过。'}]}},
            ]
            cdx_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in cdx_rows) + '\n', encoding='utf-8')
            st_c = collector.TailState()
            collector.tail_session('Codex', cdx_log, st_c)
            self.assertIsNone(st_c.tool_events[0]['exit'])
            self.assertEqual(st_c.tool_events[0].get('result'), 'lines 1-30/80')
            self.assertIsNone(st_c.tool_events[1]['exit'])
            self.assertEqual(st_c.error_lines, [])
            self.assertEqual(collector.collect_facts(None, st_c)['claim_checks'], '')

            with cdx_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 's1', 'name': 'shell', 'arguments': 'python fail.py'}}, ensure_ascii=False) + '\n')
                f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 's1', 'output': 'Command exited with code 1\nreal shell fail'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', cdx_log, st_c)
            self.assertEqual(st_c.tool_events[-1]['exit'], 1)
            self.assertTrue(any('real shell fail' in ln for ln in st_c.error_lines))

    def test_claim_checks_subdirs_markdown_links_dotted_names_and_sensitive_guard(self):
        with tempfile.TemporaryDirectory() as outer:
            parent = Path(outer)
            # Parent workspace containing a subproject SecondLook-v2/
            proj = parent / 'SecondLook-v2'
            (proj / 'core').mkdir(parents=True)
            (proj / 'ui').mkdir(parents=True)
            (proj / 'secrets').mkdir(parents=True)
            (proj / 'CONTRACT.md').write_text('# Contract\nline2\n', encoding='utf-8')
            (proj / 'core' / 'companion.py').write_text('a = 1\nb = 2\nc = 3\nd = 4\n', encoding='utf-8')
            (proj / 'ui' / 'index.html').write_text('<html></html>\n', encoding='utf-8')
            (proj / 'ui' / 'ime.cjs').write_text('console.log(1)\n', encoding='utf-8')
            (proj / 'HANDOFF.md').write_text('# Handoff\n', encoding='utf-8')
            (proj / 'secrets' / 'config.py').write_text('SECRET_ONLY = 1\n', encoding='utf-8')

            # 1. Bare names & subproject-relative paths under parent workspace -> zero false positives;
            #    consecutive Markdown file:/// links do not merge across parens; options.v2.json does not yield v2.json
            st_ok = collector.TailState()
            st_ok.assistant_finals.append(
                f'已核对 CONTRACT.md、companion.py、index.html 与 core/companion.py:2，'
                f'见 [ime.cjs](file:///{(proj / "ui" / "ime.cjs").as_posix()}) · '
                f'[HANDOFF.md](file:///{(proj / "HANDOFF.md").as_posix()})，'
                f'配置 options.v2.json 待确认。'
            )
            cc_ok = collector.collect_facts(parent, st_ok)['claim_checks']
            self.assertNotIn('CONTRACT.md', cc_ok)
            self.assertNotIn('companion.py', cc_ok)
            self.assertNotIn('index.html', cc_ok)
            self.assertNotIn('ime.cjs', cc_ok)
            self.assertNotIn('HANDOFF.md', cc_ok)
            self.assertNotIn('：v2.json', cc_ok)
            # options.v2.json truly does not exist -> full name reported cleanly (not fragment v2.json)
            self.assertIn('：options.v2.json', cc_ok)
            # And when options.v2.json exists inside subproject, zero false positives at all
            (proj / 'options.v2.json').write_text('{}\n', encoding='utf-8')
            self.assertEqual(collector.collect_facts(parent, st_ok)['claim_checks'], '')

            # 2. Unique subproject file with out-of-range line still gets line-checked accurately
            st_line = collector.TailState()
            st_line.assistant_finals.append('见 core/companion.py:99')
            cc_line = collector.collect_facts(parent, st_line)['claim_checks']
            self.assertIn('点名行号越界：core/companion.py:99（实际共 4 行）', cc_line)

            # 3. Genuinely missing files (bare, relative, line-numbered) still reported
            st_miss = collector.TailState()
            st_miss.assistant_finals.append('参见 ghost_mod.py、sub/missing_file.py 和 nope_file.py:12')
            cc_miss = collector.collect_facts(parent, st_miss)['claim_checks']
            self.assertIn('点名文件不存在：ghost_mod.py', cc_miss)
            self.assertIn('点名文件不存在：sub/missing_file.py', cc_miss)
            self.assertIn('点名文件不存在：nope_file.py（引用行号 12）', cc_miss)

            # 4. Sensitive subdirectory file must NOT be indexed or leaked
            st_sens = collector.TailState()
            st_sens.assistant_finals.append('不要引用 secrets/config.py:99 或 config.py')
            cc_sens = collector.collect_facts(parent, st_sens)['claim_checks']
            self.assertNotIn('SECRET_ONLY', cc_sens)
            self.assertNotIn('secrets/config.py', cc_sens)
            # Bare config.py must NOT resolve to secrets/config.py (so still treated as not found, not line-checked)
            self.assertNotIn('实际共', cc_sens)
            self.assertIn('点名文件不存在：config.py', cc_sens)

    def test_claim_checks_windows_short_tilde_path_not_truncated(self):
        with tempfile.TemporaryDirectory() as outer:
            short_dir = Path(outer) / 'SHORT~1' / 'AppData' / 'Local' / 'Temp' / 'SecondLook-v2'
            short_dir.mkdir(parents=True)
            handoff = short_dir / 'HANDOFF.md'
            handoff.write_text('# Handoff\nline2\n', encoding='utf-8')
            py_file = short_dir / 'app.py'
            py_file.write_text('x = 1\ny = 2\n', encoding='utf-8')

            st = collector.TailState()
            st.assistant_finals.append(
                f'见 [HANDOFF.md](file:///{handoff.as_posix()})、'
                f'{handoff.as_posix()}:2 与 {py_file.as_posix()}:2'
            )
            cc = collector.collect_facts(Path(outer), st)['claim_checks']
            self.assertNotIn('1/AppData', cc)
            self.assertNotIn('HANDOFF.md', cc)
            self.assertNotIn('app.py', cc)

            st_abs_miss = collector.TailState()
            st_abs_miss.assistant_finals.append(
                '见 file:///C:/Users/user/AppData/Local/Temp/missing_case/NOPE_DOC.md 与 '
                'C:/Users/user/AppData/Local/Temp/missing_case/nope_mod.py:12'
            )
            cc_miss = collector.collect_facts(Path(outer), st_abs_miss)['claim_checks']
            self.assertNotIn('1/AppData', cc_miss)
            self.assertIn('点名文件不存在：NOPE_DOC.md', cc_miss)
            self.assertIn('点名文件不存在：nope_mod.py（引用行号 12）', cc_miss)

    def test_load_context_slot_and_initial_packet_injection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = root / 'does_not_exist'
            empty = root / 'empty_ctx'
            empty.mkdir()
            ctx = root / 'ctx'
            ctx.mkdir()

            # 1. Missing, empty, explicit disabled, env disabled, and max_chars<=0 return '' without touching cwd
            cwd_md = root / 'cwd_trap'
            cwd_md.mkdir()
            (cwd_md / 'trap.md').write_text('SHOULD_NOT_READ_CWD', encoding='utf-8')
            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_md)
                self.assertEqual(collector.load_context_slot(missing), '')
                self.assertEqual(collector.load_context_slot(empty), '')
                for val in ('', '   ', '0', 'off', 'OFF', 'none', 'None'):
                    self.assertEqual(collector.load_context_slot(val), '', f'explicit={val!r}')
                    with mock.patch.dict(os.environ, {'SECONDLOOK_CONTEXT_DIR': val}, clear=False):
                        self.assertEqual(collector.load_context_slot(), '', f'env={val!r}')
                self.assertEqual(collector.load_context_slot(ctx, max_chars=0), '')
            finally:
                os.chdir(old_cwd)

            # 2. Default env path resolution when SECONDLOOK_CONTEXT_DIR absent -> %LOCALAPPDATA%\SecondLook\context.d
            fake_local = root / 'localappdata'
            fake_ctx = fake_local / 'SecondLook' / 'context.d'
            fake_ctx.mkdir(parents=True)
            (fake_ctx / '01_default.md').write_text('DEFAULT_SLOT_OK', encoding='utf-8')
            env_without_ctx = {k: v for k, v in os.environ.items() if k != 'SECONDLOOK_CONTEXT_DIR'}
            env_without_ctx['LOCALAPPDATA'] = str(fake_local)
            with mock.patch.dict(os.environ, env_without_ctx, clear=True):
                self.assertEqual(collector.load_context_slot(), 'DEFAULT_SLOT_OK')

            # 3. Missing LOCALAPPDATA and absent SECONDLOOK_CONTEXT_DIR safely returns ''
            env_empty = {k: v for k, v in os.environ.items() if k not in ('SECONDLOOK_CONTEXT_DIR', 'LOCALAPPDATA')}
            with mock.patch.dict(os.environ, env_empty, clear=True):
                self.assertEqual(collector.load_context_slot(), '')

            # 4. Sorting, filtering (subdir, non-md, >64KB, empty, sensitive .env.md, symlink), UTF-8 BOM, and max_chars cap
            (ctx / 'B_second.md').write_text('SECOND_BODY', encoding='utf-8')
            (ctx / 'a_first.md').write_text('\ufeffFIRST_BODY\n', encoding='utf-8')
            (ctx / 'c_empty.md').write_text('   \n\t  ', encoding='utf-8')
            (ctx / 'ignore.txt').write_text('IGNORED_TXT', encoding='utf-8')
            (ctx / '.env.md').write_text('SENSITIVE_ENV_MD', encoding='utf-8')
            (ctx / 'big.md').write_text('X' * (64 * 1024 + 1), encoding='utf-8')
            sub = ctx / 'sub'
            sub.mkdir()
            (sub / 'nested.md').write_text('IGNORED_NESTED', encoding='utf-8')
            real_outside = root / 'outside.md'
            real_outside.write_text('IGNORED_SYMLINK', encoding='utf-8')
            sym_path = ctx / 'd_link.md'
            symlink_created = False
            try:
                sym_path.symlink_to(real_outside)
                symlink_created = True
            except OSError:
                pass

            loaded = collector.load_context_slot(ctx)
            self.assertEqual(loaded, 'FIRST_BODY\n\nSECOND_BODY')
            for bad in ('IGNORED_TXT', 'SENSITIVE_ENV_MD', 'IGNORED_NESTED', 'XXXX'):
                self.assertNotIn(bad, loaded)
            if symlink_created:
                self.assertNotIn('IGNORED_SYMLINK', loaded)
            else:
                with mock.patch.object(Path, 'is_symlink', autospec=True, side_effect=lambda p: p.name == 'B_second.md'):
                    self.assertEqual(collector.load_context_slot(ctx), 'FIRST_BODY')

            # Sensitive parent directory name also skipped
            sens_dir = root / 'secrets'
            sens_dir.mkdir()
            (sens_dir / 'note.md').write_text('SENSITIVE_DIR_MD', encoding='utf-8')
            self.assertEqual(collector.load_context_slot(sens_dir), '')

            # Strict max_chars truncation
            capped = collector.load_context_slot(ctx, max_chars=14)
            self.assertEqual(len(capped), 14)
            self.assertEqual(capped, 'FIRST_BODY\n\nSE')

            # 5. build_initial_packet injects right after 【NORTH_STAR】; include_context_slot=False / disabled omits it;
            #    build_delta_packet never includes 【本地扩展上下文】.
            st = collector.TailState()
            st.user_messages.append('你好')
            facts = {
                'north_star': '保持主目标稳定',
                'exec_trace': '无',
                'claim_checks': '',
                'diff': '',
                'context_refs': '',
            }
            pkt_on = collector.build_initial_packet(st, facts, context_dir=ctx)
            ns_idx = pkt_on.index('【NORTH_STAR】')
            slot_idx = pkt_on.index('【本地扩展上下文】')
            hist_idx = pkt_on.index('【会话历史】')
            self.assertLess(ns_idx, slot_idx)
            self.assertLess(slot_idx, hist_idx)
            self.assertIn('FIRST_BODY\n\nSECOND_BODY', pkt_on)

            # Default env injection works when context_dir is omitted
            with mock.patch.dict(os.environ, {'SECONDLOOK_CONTEXT_DIR': str(ctx)}, clear=False):
                pkt_env = collector.build_initial_packet(st, facts)
                self.assertIn('【本地扩展上下文】\nFIRST_BODY\n\nSECOND_BODY', pkt_env)

            pkt_flag_off = collector.build_initial_packet(st, facts, include_context_slot=False, context_dir=ctx)
            self.assertNotIn('【本地扩展上下文】', pkt_flag_off)

            pkt_dir_off = collector.build_initial_packet(st, facts, context_dir='off')
            self.assertNotIn('【本地扩展上下文】', pkt_dir_off)

            st.user_messages.append('继续第二步')
            with mock.patch.dict(os.environ, {'SECONDLOOK_CONTEXT_DIR': str(ctx)}, clear=False):
                delta = collector.build_delta_packet(st, facts)
            self.assertIn('继续第二步', delta)
            self.assertNotIn('【本地扩展上下文】', delta)
            self.assertNotIn('FIRST_BODY', delta)

    def test_lossless_delta_dedup_exec_diff_ctx_probes_and_multitrack(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(['git', 'init'], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.email', 't@t.local'], cwd=str(repo), check=True)
            subprocess.run(['git', 'config', 'user.name', 't'], cwd=str(repo), check=True)
            (repo / 'a.py').write_text('alpha_v1 = 1\nalpha_tail = 2\n', encoding='utf-8')
            (repo / 'b.py').write_text('beta_v1 = 10\nbeta_tail = 20\n', encoding='utf-8')
            (repo / 'c.py').write_text('gamma_v1 = 100\ngamma_tail = 200\n', encoding='utf-8')
            subprocess.run(['git', 'add', '.'], cwd=str(repo), check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=str(repo), check=True, capture_output=True)

            # 1. Execution facts dedup + in-place status backfill must re-emit
            st = collector.TailState()
            st.user_messages.append('检查 a.py')
            st.tool_events.append({'name': 'run_command', 'summary': 'echo step_one_keep', 'exit': 0, 'result': ''})
            st.tool_events.append({'name': 'run_command', 'summary': 'pytest unit_pending', 'exit': None, 'result': ''})
            (repo / 'a.py').write_text('alpha_v2 = 1\nalpha_tail = 2\n', encoding='utf-8')
            (repo / 'b.py').write_text('beta_v2 = 10\nbeta_tail = 20\n', encoding='utf-8')
            st.tool_edit_diffs.append('edit a,b')
            st.last_edit_idx = 0
            st.assistant_finals.append('已修改 a.py，全部通过。')
            facts0 = collector.collect_facts(repo, st)
            probes0 = '- 同区反复改写：a.py 本轮已修改 3 次'
            p0 = collector.build_initial_packet(st, facts0, global_probes=probes0)
            self.assertIn('step_one_keep', p0)
            self.assertIn('unit_pending', p0)
            self.assertIn('alpha_v2', p0)
            self.assertIn('beta_v2', p0)
            self.assertIn('alpha_v2 = 1', p0)
            self.assertIn(probes0, p0)
            self.assertIn('【只读事实核查提示】', p0)

            # Unchanged state yields empty delta
            self.assertEqual(collector.build_delta_packet(st, facts0, global_probes=probes0), '')

            # Backfill second tool + add third tool + unchanged probes -> only updated/new tool emitted, no old tool, no unchanged probes
            st.tool_events[1]['exit'] = 0
            st.tool_events[1]['result'] = '5 passed'
            st._tool_update_seq += 1
            st.tool_events.append({'name': 'run_command', 'summary': 'echo step_three_new', 'exit': 0, 'result': ''})
            facts1 = collector.collect_facts(repo, st)
            d1 = collector.build_delta_packet(st, facts1, global_probes=probes0)
            self.assertIn('unit_pending', d1)
            self.assertIn('5 passed', d1)
            self.assertIn('step_three_new', d1)
            self.assertNotIn('step_one_keep', d1)
            self.assertNotIn('【全局只读轻探针】', d1)
            self.assertNotIn('【只读事实核查提示】', d1)
            # Same state again yields empty delta
            self.assertEqual(collector.build_delta_packet(st, facts1, global_probes=probes0), '')

            # Changed probes emitted immediately; force_emit re-emits unchanged probes
            probes1 = '- 同区反复改写：a.py 本轮已修改 4 次'
            d_probe = collector.build_delta_packet(st, facts1, global_probes=probes1, runtime_tail='tail', force_emit=True)
            self.assertIn(probes1, d_probe)
            d_probe_force = collector.build_delta_packet(st, facts1, global_probes=probes1, runtime_tail='tail', force_emit=True)
            self.assertIn(probes1, d_probe_force)

            # 2. Git diff per-file dedup: edit only c.py -> only c.py diff sent; then edit a.py -> only a.py diff sent
            (repo / 'c.py').write_text('gamma_v2 = 100\ngamma_tail = 200\n', encoding='utf-8')
            st.tool_edit_diffs.append('edit c')
            d_diff_c = collector.build_delta_packet(st, collector.collect_facts(repo, st))
            self.assertIn('gamma_v2', d_diff_c)
            self.assertNotIn('diff --git a/a.py', d_diff_c)
            self.assertNotIn('diff --git a/b.py', d_diff_c)

            (repo / 'a.py').write_text('alpha_v3 = 1\nalpha_tail = 2\n', encoding='utf-8')
            st.tool_edit_diffs.append('edit a again')
            d_diff_a = collector.build_delta_packet(st, collector.collect_facts(repo, st))
            self.assertIn('alpha_v3', d_diff_a)
            self.assertNotIn('diff --git a/b.py', d_diff_a)
            self.assertNotIn('diff --git a/c.py', d_diff_a)
            # Context block for a.py changed on disk -> re-emitted
            self.assertIn('[点名原件 a.py:1-2]', d_diff_a)
            self.assertIn('alpha_v3 = 1', d_diff_a)

            # 3. Context ref per-block dedup: mention b.py while still mentioning a.py -> only b.py ref emitted
            st.assistant_finals.append('继续核对 a.py 和 b.py，全部通过。')
            d_ctx = collector.build_delta_packet(st, collector.collect_facts(repo, st))
            self.assertIn('[点名原件 b.py:1-2]', d_ctx)
            self.assertNotIn('[点名原件 a.py:1-2]', d_ctx)
            # New reply re-claiming pass still emits claim_checks
            self.assertIn('【只读事实核查提示】', d_ctx)

            # 4. Multi-block context refs exceeding 6144 bytes pack whole blocks without clip-loop resend
            big_a = '[点名原件 big_a.py:1-80]\n' + ('a' * 3800)
            big_b = '[点名原件 big_b.py:1-80]\n' + ('b' * 3800)
            big_st = collector.TailState()
            big_st.user_messages.append('start')
            collector.build_initial_packet(big_st, {'north_star': '', 'exec_trace': '', 'diff': '', 'context_refs': ''})
            big_facts = {
                'north_star': '', 'exec_trace': '', 'diff': '',
                'context_refs': f'{big_a}\n\n{big_b}',
                '_context_ref_parts': [big_a, big_b],
            }
            big_st.user_messages.append('step1')
            bd1 = collector.build_delta_packet(big_st, big_facts)
            self.assertIn('[点名原件 big_a.py:1-80]', bd1)
            self.assertNotIn('[点名原件 big_b.py:1-80]', bd1)
            self.assertNotIn('[省略 ', bd1)
            big_st.user_messages.append('step2')
            bd2 = collector.build_delta_packet(big_st, big_facts)
            self.assertNotIn('[点名原件 big_a.py:1-80]', bd2)
            self.assertIn('[点名原件 big_b.py:1-80]', bd2)
            self.assertNotIn('[省略 ', bd2)
            big_st.user_messages.append('step3')
            bd3 = collector.build_delta_packet(big_st, big_facts)
            self.assertNotIn('【关联原件与符号引用】', bd3)

            # 5. sync_cursor_from_tail copies dicts independently without shared mutation
            cur_copy = collector.PacketCursor()
            collector.sync_cursor_from_tail(cur_copy, st)
            cur_copy.sent_tool_sigs[999] = 'mutated'
            cur_copy.sent_diff_blocks['fake'] = 'mutated'
            cur_copy.sent_ctx_blocks['fake'] = 'mutated'
            self.assertNotIn(999, st.cursor.sent_tool_sigs)
            self.assertNotIn('fake', st.cursor.sent_diff_blocks)
            self.assertNotIn('fake', st.cursor.sent_ctx_blocks)

            # 5. Multi-track error_epoch isolation: Turn 1 has 3 errors, Turn 2 clears and adds 1 error -> BOTH tracks see new error
            mt = collector.TailState()
            c1 = collector.PacketCursor()
            c2 = collector.PacketCursor()
            mt.user_messages.append('turn1')
            mt.error_lines.extend(['e1', 'e2', 'e3'])
            collector.build_initial_packet(mt, collector.collect_facts(None, mt), cursor=c1)
            collector.build_initial_packet(mt, collector.collect_facts(None, mt), cursor=c2)
            # Turn 2 clears errors and appends fewer errors (1 < 3)
            collector._clear_turn_errors(mt)
            mt.user_messages.append('turn2')
            mt.error_lines.append('turn2_only_err')
            mt_facts = collector.collect_facts(None, mt)
            dt1 = collector.build_delta_packet(mt, mt_facts, cursor=c1)
            dt2 = collector.build_delta_packet(mt, mt_facts, cursor=c2)
            self.assertIn('turn2_only_err', dt1)
            self.assertIn('turn2_only_err', dt2)
            self.assertNotIn('e1', dt1)
            self.assertNotIn('e1', dt2)

    def test_non_exec_output_with_timestamp_header_not_treated_as_error(self):
        self.assertTrue(collector._is_non_exec_output(
            'custom_view',
            'Created At: 2026-12-23T12:00:00Z\nCompleted At: 2026-12-23T12:00:01Z\nShowing lines 350-520 of 983\nTraceback (most recent call last):\nValueError: fake',
        ))
        self.assertFalse(collector._is_non_exec_output(
            'run_command',
            '\n'.join(f'line {i}' for i in range(1, 10)) + '\nShowing lines 1-5 of 10',
        ))
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_hdr.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>读文件</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'custom_view', 'args': {'Path': 'channels.py'}}]},
                {
                    'source': 'MODEL',
                    'type': 'GENERIC',
                    'content': (
                        'Created At: 2026-12-23T12:00:00Z\n'
                        'Completed At: 2026-12-23T12:00:01Z\n'
                        'Showing lines 350-520 of 983\n'
                        'Traceback (most recent call last):\n'
                        'ValueError: fake inside source code\n'
                    ),
                },
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '已核对完毕，全绿。'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertEqual(st.error_lines, [])
            self.assertIsNone(st.tool_events[0]['exit'])
            self.assertEqual(st.tool_events[0].get('result'), 'lines 350-520/983')
            self.assertEqual(collector.collect_facts(None, st)['claim_checks'], '')

    def test_modified_after_last_test_recognizes_local_tests_and_ignores_docs_scratch_meta(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_mod.jsonl'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>改代码跑回归</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'D:\\repo\\core\\app.py'}}]},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertTrue(collector.collect_facts(None, st)['modified_after_last_test'])

            # Recognized local test commands clear modified_after_last_test
            for cmd, expect_real in (
                ('ai-node ui/tests/panel.cjs --flow', True),
                ('powershell -File scripts/run_regression.ps1 -Scope Host', True),
                ('SecondLook.v2.exe --self-test', True),
                ('ai-witness check', False),
            ):
                st_t = collector.TailState()
                t_rows = [
                    {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>测</USER_REQUEST>'},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'D:\\repo\\core\\app.py'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': cmd}}]},
                ]
                tp = Path(td) / f't_{abs(hash(cmd))}.jsonl'
                tp.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in t_rows) + '\n', encoding='utf-8')
                collector.tail_session('AGY', tp, st_t)
                facts_t = collector.collect_facts(None, st_t)
                self.assertFalse(facts_t['modified_after_last_test'], cmd)
                if expect_real:
                    self.assertTrue(st_t.seen_real_entry, cmd)

            # Report/handoff doc, scratch script, and exit_plan_mode mentioning edit_file must NOT flip modified_after_last_test
            with log.open('a', encoding='utf-8') as f:
                for r in (
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'powershell -File scripts/run_regression.ps1 -Scope Core'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'D:\\repo\\HANDOFF.md'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'write_file', 'args': {'Path': r'C:\Users\user\.gemini\antigravity\brain\abc\scratch\tmp.py'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'exit_plan_mode', 'args': {'plan': '使用 edit_file 修改 core/app.py 并运行 pytest'}}]},
                ):
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            prev_diffs = len(st.tool_edit_diffs)
            collector.tail_session('AGY', log, st)
            self.assertFalse(collector.collect_facts(None, st)['modified_after_last_test'])
            # exit_plan_mode must not append into tool_edit_diffs (only HANDOFF.md + tmp.py did)
            self.assertEqual(len(st.tool_edit_diffs), prev_diffs + 2)

            # Editing SKILL.md (active behavior rule) MUST still flip modified_after_last_test=True
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': r'D:\demo\proj\.agents\skills\demo-skill\SKILL.md'}}]}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertTrue(collector.collect_facts(None, st)['modified_after_last_test'])

    def test_exit_plan_mode_full_plan_and_planner_text_with_tool_calls_captured(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agy_plan.jsonl'
            tail_marker = 'END_OF_PLAN_TARGET_FILE_VERIFICATION_9876'
            long_plan = '步骤一：先核查穿透层与 HitTest 区域。\n' + ('补充说明细节内容。' * 130) + '\n' + tail_marker
            self.assertGreater(len(long_plan), 1100)
            self.assertLess(len(long_plan), 1550)
            intent_text = '准备先核查窗口穿透层再决定是否改点击区域，避免叠全局监听。'
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>修一下按钮点不动</USER_REQUEST>'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            collector.build_initial_packet(st, collector.collect_facts(None, st))

            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'content': intent_text,
                    'tool_calls': [{'name': 'exit_plan_mode', 'args': {'plan': long_plan}}],
                }, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertIn(intent_text, st.assistant_stream_paras)
            self.assertIn(tail_marker, st.tool_events[-1]['summary'])
            delta = collector.build_delta_packet(st, collector.collect_facts(None, st))
            self.assertIn('【主AI输出中途完整论点】', delta)
            self.assertIn(intent_text, delta)
            self.assertIn(tail_marker, delta)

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

    def test_subagent_message_verdict_and_negation_guard(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'transcript.jsonl'
            rows = [
                {
                    'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
                    'content': (
                        '<SYSTEM_MESSAGE>\n'
                        '[Message] timestamp=2026-12-23T16:00:00Z sender=auditor-1 priority=MESSAGE_PRIORITY_HIGH content='
                        '# 审查报告\n目标：demo\nVERDICT: FAIL\n阻断项 1：环境变量名不一致\n补充说明行\n末尾收尾行\n'
                        '</SYSTEM_MESSAGE>'
                    ),
                },
                {
                    'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
                    'content': (
                        '<SYSTEM_MESSAGE>\n'
                        '[Message] timestamp=2026-12-23T16:01:00Z sender=auditor-2 priority=MESSAGE_PRIORITY_HIGH content='
                        '# 复审报告\nVERDICT: PASS\n无阻断，BLOCKER: 0，未发现阻断问题\n收尾行\n'
                        '</SYSTEM_MESSAGE>'
                    ),
                },
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            st = collector.TailState()
            collector.tail_session('AGY', log, st)
            self.assertEqual(len(st.tool_events), 2)
            ev_fail, ev_pass = st.tool_events
            self.assertIsNone(ev_fail['exit'])
            self.assertTrue(ev_fail.get('text_fail_flag'))
            self.assertIn('VERDICT: FAIL', ev_fail['result'])
            self.assertIn('阻断项 1', ev_fail['result'])
            formatted = '\n'.join(collector._merge_and_format_tool_events(st.tool_events))
            self.assertIn('[text_fail]', formatted)
            # Negated phrasing must NOT trigger text_fail_flag
            self.assertIsNone(ev_pass['exit'])
            self.assertFalse(ev_pass.get('text_fail_flag', False))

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
            self.assertIn('改动: test_parser.py, rate_limits.json\n', txt)  # tsc must not add index.ts to edited files
            self.assertNotIn('.env', txt)  # sensitive path excluded
            # Key change excerpts for test assertion & config json
            self.assertIn('assertRaises(ValueError)', txt)
            self.assertIn('max_qps', txt)
            # Healed worker shows fails=0 and healed label
            self.assertIn('历史失败(已重测通过)', txt)
            self.assertIn('[worker-healed#333333] d=1 tools=3 edits=1 fails=0 mod_after_test=False', txt)
            # No changes -> zero duplicate delta
            self.assertEqual(collector.format_subagent_delta(tr, initial=False, commit=True), '')

    def test_tiered_doc_exemption_and_boundary_micro_labels(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Pure docs exempt from modified_after_last_test; contract/rule docs STILL trigger with last_edited label
            for doc_path, expect_mod, expect_label in (
                (r'D:\repo\docs\deploy.md', False, ''),
                (r'D:\repo\notes.md', False, ''),
                (r'D:\repo\guide.rst', False, ''),
                (r'D:\repo\CONTRACT.md', True, 'repo/CONTRACT.md'),
                (r'D:\repo\AGENTS.md', True, 'repo/AGENTS.md'),
                (r'D:\repo\.agents\skills\demo\SKILL.md', True, 'demo/SKILL.md'),
                (r'D:\repo\rules\my-rule.md', True, 'rules/my-rule.md'),
            ):
                st = collector.TailState()
                rows = [
                    {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>更新文档</USER_REQUEST>'},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': r'D:\repo\core\app.py'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}}]},
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'edit_file', 'args': {'Path': doc_path}}]},
                ]
                tp = Path(td) / f'doc_{abs(hash(doc_path))}.jsonl'
                tp.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
                collector.tail_session('AGY', tp, st)
                facts = collector.collect_facts(None, st)
                self.assertEqual(facts['modified_after_last_test'], expect_mod, doc_path)
                if expect_mod:
                    self.assertIn(f'last_edited={expect_label}', facts['exec_trace'], doc_path)
                else:
                    self.assertNotIn('last_edited=', facts['exec_trace'], doc_path)

            # 2. bg_running rises on handoff and clears on completion message
            st_bg = collector.TailState()
            bg_log = Path(td) / 'bg.jsonl'
            bg_rows_1 = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>跑回归</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'content': 'Tool is running as a background task with task id: sess/task-42'},
            ]
            bg_log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in bg_rows_1) + '\n', encoding='utf-8')
            collector.tail_session('AGY', bg_log, st_bg)
            f1 = collector.collect_facts(None, st_bg)
            self.assertIn('bg_running=1', f1['exec_trace'])
            p_bg1 = collector.build_initial_packet(st_bg, f1)
            self.assertIn('bg_running=1', p_bg1)

            with bg_log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({
                    'source': 'USER_EXPLICIT', 'type': 'SYSTEM_MESSAGE',
                    'content': '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-23T17:00:00Z sender=sess/task-42 priority=MESSAGE_PRIORITY_HIGH content=Task id "sess/task-42" finished with result:\nCommand exited with code 0.\n10 passed\n</SYSTEM_MESSAGE>',
                }, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', bg_log, st_bg)
            f2 = collector.collect_facts(None, st_bg)
            self.assertNotIn('bg_running=', f2['exec_trace'])
            self.assertEqual(len(st_bg.active_bg_tasks), 0)

            # 3. Delta packet reports dedup_omitted_ctx when prior context block is unchanged (without forcing empty packets)
            st_ctx = collector.TailState()
            st_ctx.user_messages.append('check')
            ctx_a = '[点名原件 cache_manager.py:1-20]\nclass CacheManager: pass'
            ctx_b = '[点名原件 session_store.py:1-10]\nclass SessionStore: pass'
            facts_ctx0 = {'north_star': '', 'exec_trace': 'modified_after_last_test=False\nonly_isolated_unit_tests=False', 'diff': '', 'context_refs': f'{ctx_a}\n\n{ctx_b}', '_context_ref_parts': [ctx_a, ctx_b]}
            collector.build_initial_packet(st_ctx, facts_ctx0)
            self.assertEqual(collector.build_delta_packet(st_ctx, facts_ctx0), '')
            st_ctx.assistant_finals.append('继续核对中。')
            d_ctx = collector.build_delta_packet(st_ctx, facts_ctx0)
            self.assertIn('【证据边界】', d_ctx)
            self.assertIn('dedup_omitted_ctx=2', d_ctx)
            self.assertIn('cache_manager.py', d_ctx)
            self.assertNotIn('[点名原件 cache_manager.py:1-20]', d_ctx)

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

    def test_rolling_origin_anchor_lifecycle_and_injection(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'anchor.jsonl'
            st = collector.TailState()

            # 1. Single turn without failure: initial packet does NOT redundantly repeat user text as anchor
            rows = [
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>宿主桌面悬浮面板按钮点不动，帮我修一下</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'rg no_such_symbol core/'}}]},
                {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 1, 'content': 'Command exited with code 1'},
            ]
            log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            collector.tail_session('AGY', log, st)
            # rg exit=1 must NOT be recorded as anchor_first_fail
            self.assertEqual(st.anchor_first_fail, '')
            p0 = collector.build_initial_packet(st, collector.collect_facts(None, st))
            self.assertNotIn('【原错锚点（随当前任务滚动）】', p0)

            # 2. First real non-zero failure captured; injected on handin delta and rotate initial, NOT on normal realtime delta
            with log.open('a', encoding='utf-8') as f:
                for r in (
                    {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest tests/test_panel.py'}}]},
                    {'source': 'MODEL', 'type': 'GENERIC', 'exit_code': 1, 'content': 'Command exited with code 1\nAssertionError: click callback never fired'},
                ):
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertIn('test_panel.py', st.anchor_first_fail)
            self.assertIn('click callback never fired', st.anchor_first_fail)

            rt_delta = collector.build_delta_packet(st, collector.collect_facts(None, st), include_origin_anchor=False)
            self.assertNotIn('【原错锚点（随当前任务滚动）】', rt_delta)
            # Empty delta stays empty even with include_origin_anchor=True
            self.assertEqual(collector.build_delta_packet(st, collector.collect_facts(None, st), include_origin_anchor=True), '')

            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': '已修改样式并跑通 DOM mock 单测。'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            hi_delta = collector.build_delta_packet(st, collector.collect_facts(None, st), include_origin_anchor=True)
            self.assertNotIn('【原错锚点（随当前任务滚动）】', hi_delta)
            self.assertLessEqual(len(collector.format_origin_anchor(st)), 300)
            init_rot = collector.build_initial_packet(st, collector.collect_facts(None, st))
            self.assertNotIn('【原错锚点（随当前任务滚动）】', init_rot)

            # 3. Follow-up & scope narrowing keep anchor and record scope note
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>继续，候选框那个先不做，今天只修按钮</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertIn('悬浮面板按钮点不动', st.anchor_user_text)
            self.assertIn('只修按钮', st.anchor_scope_note)
            self.assertIn('test_panel.py', st.anchor_first_fail)

            # 4. Switching to unrelated new topic rolls anchor cleanly and clears stale first_fail/scope_note
            with log.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>好了没问题了，接下来帮我把 README.md 的环境变量表补齐</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            collector.tail_session('AGY', log, st)
            self.assertIn('README.md', st.anchor_user_text)
            self.assertEqual(st.anchor_first_fail, '')
            self.assertEqual(st.anchor_scope_note, '')


class ProjectMemoryAndNeedReadTests(unittest.TestCase):
    def test_project_decision_memory_extraction_cache_and_packet_placement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'proj'
            sub = root / 'core'
            sub.mkdir(parents=True)
            f_doc = root / 'FALSIFIED_ROUTES.md'
            c_doc = root / 'CONTRACT.md'
            f_doc.write_text(
                '# 已证伪路线\n'
                '- **证据边界**\n'
                '  - 本表仅覆盖 2026 年旧版样本，新模型可隔离重测。\n\n'
                '| 序号 | 路线 | 数据 | 红线 |\n'
                '| --- | --- | --- | --- |\n'
                '| 1 | 停顿>3m弃老线 | 变贵 | 禁止按空闲时长直接换线 |\n'
                '| 2 | 默认降思考深度 | 漏报 | 严禁默认降到 medium |\n',
                encoding='utf-8',
            )
            c_doc.write_text(
                '# 契约\n'
                '## 剪贴板写入策略\n'
                '- **剪贴板策略**：采纳时直接覆盖写剪贴板，不备份不还原。\n'
                '## 安全铁律\n'
                '- 禁止将敏感凭据写入日志或同步目录。\n',
                encoding='utf-8',
            )
            # Direct root extraction
            mem = collector.extract_project_decision_memory(root, max_chars=1200)
            self.assertLessEqual(len(mem), 1200)
            self.assertIn('[已证伪路线(FALSIFIED_ROUTES.md)]', mem)
            self.assertIn('[硬约束(CONTRACT.md)]', mem)
            self.assertIn('禁止按空闲时长直接换线', mem)
            self.assertIn('剪贴板策略', mem)

            # Single-file extraction works
            only_f_dir = Path(td) / 'only_f'
            only_f_dir.mkdir()
            (only_f_dir / 'FALSIFIED_ROUTES.md').write_text(f_doc.read_text('utf-8'), encoding='utf-8')
            mem_f = collector.extract_project_decision_memory(only_f_dir, max_chars=200)
            self.assertLessEqual(len(mem_f), 200)
            self.assertIn('FALSIFIED_ROUTES.md', mem_f)
            self.assertNotIn('CONTRACT.md', mem_f)

            # Cache invalidates when file mtime/size changes
            f_doc.write_text(f_doc.read_text('utf-8') + '| 3 | 压缩切片 | 失真 | 严禁语义摘要覆盖原话 |\n', encoding='utf-8')
            mem_updated = collector.extract_project_decision_memory(root, max_chars=1200)
            self.assertIn('严禁语义摘要覆盖原话', mem_updated)

            # Parent directory lookup via touched_paths when repo_root is unrelated
            src_file = sub / 'app.py'
            src_file.write_text('x = 1\n', encoding='utf-8')
            st = collector.TailState()
            st.user_messages.append(f'检查 {src_file}')
            facts = collector.collect_facts(Path(td) / 'unrelated', st)
            self.assertTrue(facts['project_memory'])
            self.assertEqual(Path(facts['_project_doc_root']).resolve(), root.resolve())

            # Initial packet injects right after 【NORTH_STAR】; delta packet omits it
            pkt0 = collector.build_initial_packet(st, dict(facts, north_star='主目标'))
            self.assertLess(pkt0.index('【NORTH_STAR】'), pkt0.index('【项目已证伪路线与硬约束（摘要）】'))
            st.user_messages.append('继续下一步')
            delta = collector.build_delta_packet(st, facts)
            self.assertNotIn('【项目已证伪路线与硬约束（摘要）】', delta)

    def test_safe_read_file_slice_security_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'repo'
            repo.mkdir()
            other = Path(td) / 'other'
            other.mkdir()
            code = repo / 'mod.py'
            code.write_text('\n'.join(f'line_{i} = {i}' for i in range(1, 101)), encoding='utf-8')
            touched = other / 'extra.py'
            touched.write_text('a = 1\nb = 2\nc = 3\n', encoding='utf-8')
            env_file = repo / '.env'
            env_file.write_text('API_KEY=secret\n', encoding='utf-8')
            pem_file = repo / 'cert.pem'
            pem_file.write_text('KEY\n', encoding='utf-8')
            sec_file = repo / 'my_secret_cfg.txt'
            sec_file.write_text('x\n', encoding='utf-8')
            bin_file = repo / 'blob.dat'
            bin_file.write_bytes(b'abc\x00def')
            outside = other / 'secret_out.py'
            outside.write_text('nope\n', encoding='utf-8')

            ok_res = collector.safe_read_file_slice(str(code), 10, 20, repo_root=repo)
            self.assertTrue(ok_res['ok'])
            self.assertEqual(ok_res['line_count'], 11)
            self.assertIn('10: line_10 = 10', ok_res['snippet'])
            self.assertIn('20: line_20 = 20', ok_res['snippet'])

            # Touched file outside repo_root is allowed
            ok_touched = collector.safe_read_file_slice(str(touched), 1, 3, repo_root=repo, touched_paths={touched})
            self.assertTrue(ok_touched['ok'])

            # 60 lines exact OK; 61 rejected
            self.assertTrue(collector.safe_read_file_slice(str(code), 1, 60, repo_root=repo)['ok'])
            self.assertIn('exceeds_max_lines', collector.safe_read_file_slice(str(code), 1, 61, repo_root=repo)['reason'])

            # Invalid ranges & EOF
            self.assertEqual(collector.safe_read_file_slice(str(code), 20, 10, repo_root=repo)['reason'], 'invalid_line_range')
            self.assertEqual(collector.safe_read_file_slice(str(code), 0, 5, repo_root=repo)['reason'], 'invalid_line_range')
            self.assertIn('start_beyond_eof', collector.safe_read_file_slice(str(code), 200, 210, repo_root=repo)['reason'])

            # Relative / outside / traversal
            self.assertEqual(collector.safe_read_file_slice('mod.py', 1, 5, repo_root=repo)['reason'], 'relative_path_rejected')
            self.assertEqual(collector.safe_read_file_slice(str(outside), 1, 5, repo_root=repo)['reason'], 'outside_whitelist_root')
            self.assertEqual(collector.safe_read_file_slice(str(repo / '..' / 'other' / 'extra.py'), 1, 2, repo_root=repo)['reason'], 'outside_whitelist_root')

            # Sensitive / blocked / binary / missing
            self.assertEqual(collector.safe_read_file_slice(str(env_file), 1, 1, repo_root=repo)['reason'], 'sensitive_or_blocked_file')
            self.assertEqual(collector.safe_read_file_slice(str(pem_file), 1, 1, repo_root=repo)['reason'], 'sensitive_or_blocked_file')
            self.assertEqual(collector.safe_read_file_slice(str(sec_file), 1, 1, repo_root=repo)['reason'], 'sensitive_or_blocked_file')
            self.assertEqual(collector.safe_read_file_slice(str(bin_file), 1, 1, repo_root=repo)['reason'], 'binary_file_rejected')
            self.assertEqual(collector.safe_read_file_slice(str(repo / 'missing.py'), 1, 5, repo_root=repo)['reason'], 'file_not_found')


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

    def test_agy_rule_churn_triggers_and_keeps_1200_cap(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / 'transcript.jsonl'
            pad = '#' * 1600
            self._agy_turn(
                tr,
                'first pass',
                'write_file',
                {
                    'Path': json.dumps(str(Path(td) / 'eval_mine.py'), ensure_ascii=False),
                    'Content': json.dumps(f'{pad}\n_CORRECTION_PATTERNS = re.compile("a|b")\ndef run_mine():\n    pass\n', ensure_ascii=False),
                },
            )
            self._agy_turn(
                tr,
                'second pass',
                'edit_file',
                {
                    'Path': str(Path(td) / 'eval_mine.py'),
                    'Target': '_CORRECTION_PATTERNS = re.compile("a|b")',
                    'Replacement': '_CORRECTION_PATTERNS = re.compile("a|b|c")',
                },
            )
            self._agy_turn(
                tr,
                'third pass',
                'edit_file',
                {
                    'Path': str(Path(td) / 'eval_mine.py'),
                    'Edits': [{'Target': '_CORRECTION_PATTERNS = re.compile("a|b|c")', 'Replacement': '_CORRECTION_PATTERNS = re.compile("a|b|c|d")'}],
                },
            )
            st = collector.TailState()
            collector.tail_session('AGY', tr, st)
            # Keep args[:1200] cap intact!
            self.assertTrue(all(len(d) <= 1200 for d in st.tool_edit_diffs))
            hit, msg = collector.detect_cross_turn_drift(st)
            self.assertTrue(hit)
            self.assertIn('eval_mine.py', msg)
            self.assertIn('已连续 3 轮修改', msg)
            self.assertIn('_CORRECTION_PATTERNS', msg)
            self.assertIn('跨轮结构演化', collector.collect_global_probes(st))

    def test_codex_apply_patch_non_regex_churn_triggers(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / 'rollout.jsonl'
            p_file = str(Path(td) / 'config_cache.py')
            self._codex_turn(tr, 't1', 'ttl1', f'*** Begin Patch\n*** Update File: {p_file}\n-DEFAULT_TTL_S = 300\n+DEFAULT_TTL_S = 60\n*** End Patch')
            self._codex_turn(tr, 't2', 'hot1', f'*** Begin Patch\n*** Update File: {p_file}\n+HOT_KEYS = {{"a"}}\n-DEFAULT_TTL_S = 60\n+DEFAULT_TTL_S = 30\n*** End Patch')
            self._codex_turn(tr, 't3', 'hot2', f'*** Begin Patch\n*** Update File: {p_file}\n-HOT_KEYS = {{"a"}}\n+HOT_KEYS = {{"a", "b"}}\n-DEFAULT_TTL_S = 30\n+DEFAULT_TTL_S = 15\n*** End Patch')
            st = collector.TailState()
            collector.tail_session('Codex', tr, st)
            hit, msg = collector.detect_cross_turn_drift(st)
            self.assertTrue(hit)
            self.assertIn('config_cache.py', msg)
            self.assertIn('DEFAULT_TTL_S', msg)

    def test_legitimate_new_features_tests_docs_and_file_switch_do_not_trigger(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / 'transcript.jsonl'
            f_feat = str(Path(td) / 'report_renderer.py')
            self._agy_turn(tr, 'step1', 'edit_file', {'Path': f_feat, 'Target': '', 'Replacement': 'def render_table():\n    pass\n'})
            self._agy_turn(tr, 'step2', 'edit_file', {'Path': f_feat, 'Target': '', 'Replacement': 'def paginate_blocks():\n    pass\n'})
            self._agy_turn(tr, 'step3', 'edit_file', {'Path': f_feat, 'Target': '', 'Replacement': 'def embed_svg_chart():\n    pass\n'})
            self._agy_turn(tr, 'step4', 'edit_file', {'Path': f_feat, 'Target': '', 'Replacement': 'def export_pdf():\n    pass\n'})
            st = collector.TailState()
            collector.tail_session('AGY', tr, st)
            self.assertEqual(collector.detect_cross_turn_drift(st), (False, ''))

            # Test files & docs ignored
            tr2 = Path(td) / 't2.jsonl'
            f_test = str(Path(td) / 'tests' / 'test_rule.py')
            f_doc = str(Path(td) / 'notes.md')
            for i in range(1, 4):
                self._agy_turn(tr2, f't{i}', 'edit_file', {'Path': f_test, 'Target': 'X_RE = 1', 'Replacement': f'X_RE = {i}'})
                self._agy_turn(tr2, f'd{i}', 'edit_file', {'Path': f_doc, 'Target': 'old', 'Replacement': f'new{i}'})
            st2 = collector.TailState()
            collector.tail_session('AGY', tr2, st2)
            self.assertEqual(collector.detect_cross_turn_drift(st2), (False, ''))

            # Switching to another file in current turn suppresses stale alert
            f_rule = str(Path(td) / 'rule.py')
            tr3 = Path(td) / 't3.jsonl'
            for i in range(1, 4):
                self._agy_turn(tr3, f'r{i}', 'edit_file', {'Path': f_rule, 'Target': '_RULE_RE = 1', 'Replacement': f'_RULE_RE = {i}'})
            self._agy_turn(tr3, 'other', 'edit_file', {'Path': str(Path(td) / 'other.py'), 'Target': '', 'Replacement': 'def helper():\n    pass\n'})
            st3 = collector.TailState()
            collector.tail_session('AGY', tr3, st3)
            self.assertEqual(collector.detect_cross_turn_drift(st3), (False, ''))

    def test_detect_cn_regex_turn_hits_and_guards(self):
        with tempfile.TemporaryDirectory() as td:
            f_prod = str(Path(td) / 'router.py')
            f_test = str(Path(td) / 'tests' / 'test_router.py')

            # Positive: current-turn non-test code adds regex with >=4 Chinese alternation branches
            tr1 = Path(td) / 'r3_pos.jsonl'
            self._agy_turn(
                tr1, 'u1', 'edit_file',
                {'Path': f_prod, 'Target': '', 'Replacement': "INTENT_RE = re.compile(r'退款|投诉|发票|催单')\n"},
            )
            st1 = collector.TailState()
            collector.tail_session('AGY', tr1, st1)
            hit, line = collector.detect_cn_regex_turn(st1)
            self.assertTrue(hit)
            self.assertIn('router.py', line)
            self.assertIn('4 条中文分支', line)

            # Negative: <4 branches, comment line, markdown table line, test file
            tr2 = Path(td) / 'r3_neg.jsonl'
            self._agy_turn(
                tr2, 'u1', 'edit_file',
                {
                    'Path': f_prod, 'Target': '',
                    'Replacement': (
                        "SHORT_RE = re.compile(r'甲|乙|丙')\n"
                        "# re.compile(r'一|二|三|四')\n"
                        "| re.compile | 一|二|三|四 |\n"
                    ),
                },
            )
            self._agy_turn(
                tr2, 'u2', 'edit_file',
                {'Path': f_test, 'Target': '', 'Replacement': "T_RE = re.compile(r'一|二|三|四')\n"},
            )
            st2 = collector.TailState()
            collector.tail_session('AGY', tr2, st2)
            self.assertEqual(collector.detect_cn_regex_turn(st2), (False, ''))

            # Negative: stale hit from previous turn must NOT trigger on later clean turn
            tr3 = Path(td) / 'r3_stale.jsonl'
            self._agy_turn(
                tr3, 'u1', 'edit_file',
                {'Path': f_prod, 'Target': '', 'Replacement': "OLD_RE = re.compile(r'退款|投诉|发票|催单')\n"},
            )
            self._agy_turn(
                tr3, 'u2', 'edit_file',
                {'Path': f_prod, 'Target': '', 'Replacement': "def clean():\n    return 1\n"},
            )
            st3 = collector.TailState()
            collector.tail_session('AGY', tr3, st3)
            self.assertEqual(collector.detect_cn_regex_turn(st3), (False, ''))

    def test_initial_packet_places_active_opinions_after_history_and_caps_old_replies(self) -> None:
        st = collector.TailState()
        for i in range(18):
            st.user_messages.append(f'用户原话-{i}')
            st.assistant_finals.append(f'主AI答复-{i}-' + 'x' * 200)
        facts = {
            'north_star': '保持主目标清晰',
            'project_memory': '',
            'exec_trace': 'modified_after_last_test=False',
            'claim_checks': '',
            'diff': '',
            'context_refs': '',
        }
        ops = [{'opinion_id': 'op-1', 'priority': 'normal', 'summary': '旧提醒摘要'}]
        pkt = collector.build_initial_packet(st, facts, active_opinions=ops)
        # All 18 user messages preserved verbatim
        for i in range(18):
            self.assertIn(f'用户原话-{i}', pkt)
        # Old replies capped to latest 12 before the last 2 full replies (so 0..3 dropped, 4..15 capped)
        self.assertNotIn('主AI答复-3-', pkt)
        self.assertIn('主AI答复-4-', pkt)
        self.assertIn('主AI答复-17-', pkt)
        # Active opinions moved after session history and exec trace
        self.assertLess(pkt.index('【会话历史】'), pkt.index('【当前屏幕上已有提醒】'))
        self.assertLess(pkt.index('【真实执行与退出码】'), pkt.index('【当前屏幕上已有提醒】'))

    def test_extract_cross_thread_context_and_delta_dedup(self) -> None:
        st_empty = collector.TailState()
        st_empty.user_messages.append('把按钮颜色改浅一点')
        self.assertEqual(collector.extract_cross_thread_context(st_empty), '')
        facts = {
            'north_star': '', 'project_memory': '', 'exec_trace': '',
            'claim_checks': '', 'diff': '', 'context_refs': '',
        }
        pkt_empty = collector.build_initial_packet(st_empty, facts)
        self.assertNotIn('【跨线程与协作来源标注', pkt_empty)

        st = collector.TailState()
        st.user_messages.append('前端问题给一份prompt，我让codex修复，你去看看其他后端问题')
        st.tool_events.append({
            'name': 'run_command',
            'cmd': 'ai-handoff send codex --mode direct codex://threads/01a29ba6',
            'summary': '已发送到对端线程',
            'exit': 0,
        })
        st.tool_events.append({
            'name': 'subagent_message',
            'summary': '子任务查实日志存在凭据泄漏风险，建议最小修复',
            'exit': 0,
        })
        ctx = collector.extract_cross_thread_context(st)
        self.assertIn('[用户跨端协作/委托]', ctx)
        self.assertIn('[跨线程直连]', ctx)
        self.assertIn('[子Agent回信]', ctx)

        pkt_init = collector.build_initial_packet(st, facts)
        self.assertIn('【跨线程与协作来源标注', pkt_init)
        # Empty delta must remain empty even when collab context exists
        self.assertEqual(collector.build_delta_packet(st, facts), '')
        # New reply with unchanged collab context must NOT duplicate collab block
        st.assistant_finals.append('收到，继续核查。')
        d1 = collector.build_delta_packet(st, facts)
        self.assertIn('收到，继续核查。', d1)
        self.assertNotIn('【跨线程与协作来源标注', d1)
        # New collab event triggers collab block once in next delta
        st.tool_events.append({'name': 'subagent_message', 'summary': '对端已复核通过并补充风险说明', 'exit': 0})
        d2 = collector.build_delta_packet(st, facts)
        self.assertIn('【跨线程与协作来源标注', d2)
        self.assertIn('对端已复核通过', d2)

    def test_clipped_blocks_do_not_record_full_hashes(self):
        big_ctx_body = '[点名原件 huge.py:1-200]\n' + ('x = 1234567890\n' * 600)
        big_diff_body = 'diff --git a/huge.py b/huge.py\n' + ('+line = 1234567890\n' * 800)
        st = collector.TailState()
        st.user_messages.append('check huge file')
        st.tool_edit_diffs.append(big_diff_body)
        facts = {
            'north_star': '', 'project_memory': '', 'exec_trace': 'modified_after_last_test=False',
            'claim_checks': '', 'diff': collector._clip(big_diff_body, 10240),
            'context_refs': collector._clip(big_ctx_body, 6144),
            '_diff_raw': big_diff_body, '_diff_is_git': True,
            '_context_ref_parts': [big_ctx_body],
        }
        # 1. Initial packet must NOT record full hash for clipped single blocks
        p0 = collector.build_initial_packet(st, facts)
        self.assertIn('[省略 ', p0)
        self.assertNotIn('[点名原件 huge.py:1-200]', st.cursor.sent_ctx_blocks)
        self.assertNotIn('diff --git a/huge.py b/huge.py', st.cursor.sent_diff_blocks)

        # 2. _pack_blocks_with_budget must NOT record full hash when clipping first oversized block
        packed_txt, recorded = collector._pack_blocks_with_budget(
            [('[点名原件 huge.py:1-200]', big_ctx_body)], '\n\n', 6144,
        )
        self.assertIn('[省略 ', packed_txt)
        self.assertEqual(recorded, {})

        # 3. Delta packet must NOT claim dedup_omitted_ctx for previously clipped block
        st.user_messages.append('follow up')
        d1 = collector.build_delta_packet(st, facts)
        self.assertNotIn('dedup_omitted_ctx', d1)
        self.assertNotIn('[点名原件 huge.py:1-200]', st.cursor.sent_ctx_blocks)


if __name__ == '__main__':
    unittest.main()
