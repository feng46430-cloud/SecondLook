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
        self.assertIn('【用户与另想近期讨论共识】', p1)
        self.assertIn('不要提重构方案', p1)
        # Delta with new discussion consensus also includes active_opinions IDs
        new_d = [{'role': 'user', 'content': '已确认保留备份'}]
        d1 = collector.build_delta_packet(st, facts, active_opinions=ops, new_discussions=new_d)
        self.assertIn('【当前屏幕上已有提醒】', d1)
        self.assertIn('[op-10]', d1)
        self.assertIn('【新增讨论共识】', d1)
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
            # 1. event_msg.user_message clears stale errors and resets _last_sent_counts[3] without duplicating user_messages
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
            self.assertGreater(st1._last_sent_counts[3], 0)
            prev_user_count = len(st1.user_messages)
            st1.assistant_stream_paras.append('旧轮流式段落')
            st1._emitted_para_count = 1

            with log1.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '第2轮'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log1, st1)
            self.assertEqual(st1.error_lines, [])
            self.assertEqual(st1._last_sent_counts[3], 0)
            self.assertEqual(st1.assistant_stream_paras, [])
            self.assertEqual(st1._emitted_para_count, 0)
            self.assertEqual(len(st1.user_messages), prev_user_count)
            self.assertTrue(st1.in_progress)

            # 2. turn_context switching turn_id (from non-turn-0) clears stale errors and resets _last_sent_counts[3]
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
            self.assertGreater(st2._last_sent_counts[3], 0)

            # Switching to same turn_id must NOT clear errors
            with log2.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't-1'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log2, st2)
            self.assertTrue(st2.error_lines)

            # Switching to a new turn_id clears errors and resets _last_sent_counts[3]
            with log2.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 't-2'}}, ensure_ascii=False) + '\n')
            collector.tail_session('Codex', log2, st2)
            self.assertEqual(st2.turn_id, 't-2')
            self.assertEqual(st2.error_lines, [])
            self.assertEqual(st2._last_sent_counts[3], 0)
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
            self.assertEqual(st.tool_events[3]['exit'], 0)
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
            self.assertNotIn(999, st._sent_tool_sigs)
            self.assertNotIn('fake', st._sent_diff_blocks)
            self.assertNotIn('fake', st._sent_ctx_blocks)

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


if __name__ == '__main__':
    unittest.main()
