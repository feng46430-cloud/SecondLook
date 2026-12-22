"""Offline tests for core/collector.py."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == '__main__':
    unittest.main()
