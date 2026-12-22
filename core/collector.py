"""Four-dimension firsthand fact collector and deterministic packet builder (verbatim passthrough)."""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import unquote

_SKIP_DIRS = frozenset(('bin', 'obj', '.git', '__pycache__', 'node_modules', 'local', 'output'))
_CODE_EXTS = frozenset(('.py', '.cs', '.xaml', '.json', '.js', '.ts', '.tsx', '.html', '.css', '.toml', '.md', '.ps1'))
_ABS_WIN_FILE_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^"\'<>|\r\n\t]+?\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css|ps1))(?::(\d+))?(?![A-Za-z0-9_.-])',
    re.I,
)
_SENSITIVE_DIR_NAMES = frozenset((
    '.ssh', '.aws', '.gnupg', '.kube', '.azure', '.gcloud', '.docker',
    '.secrets', 'secrets', 'credentials', 'vault',
))
_SENSITIVE_EXACT_NAMES = frozenset((
    '.env', 'auth.json', '.npmrc', '.netrc', '_netrc', '.pypirc', '.git-credentials',
    'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa', 'known_hosts', 'authorized_keys',
    'cookies', 'cookies.sqlite', 'login data', 'web data', 'local state',
    'agy-codex-usage.jsonl', 'usage.jsonl', 'passwd', 'shadow',
))
_SENSITIVE_KEY_EXTS = frozenset(('.pem', '.key', '.pfx', '.p12', '.kdbx', '.ppk', '.jks', '.keystore'))
_SENSITIVE_DATA_EXTS = frozenset((
    '', '.json', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.env',
    '.txt', '.xml', '.properties', '.plist', '.db', '.sqlite', '.sqlite3',
    '.dat', '.bin', '.bak', '.secret', '.cred', '.creds',
))
_SENSITIVE_DATA_WORD_RE = re.compile(
    r'(?:^|[._-])(?:env\.local|secret|secrets|token|tokens|credential|credentials|password|passwd|private[_-]?key|api[_-]?key|cookies?|vault)(?:$|[._-])',
    re.I,
)
_SHOWING_LINES_RE = re.compile(r'Showing lines\s+(\d+)-(\d+)\s+of\s+(\d+)', re.I)
_RESULT_SIGNAL_RE = re.compile(
    r'(?:Ran\s+\d+\s+tests?|\b\d+\s+(?:passed|failed|skipped|errors?)\b|\b(?:PASSED|FAILED|SKIPPED|all_ok|VERIFIED|degraded|fallback)\b|^\s*OK(?:\s*\(.*\))?\s*$|^\s*STATUS\s*:|警告|跳过|降级)',
    re.I,
)
_SYS_MSG_HEADER_RE = re.compile(
    r'\[Message\]\s+timestamp=([^\s]+)\s+sender=([^\s]+)\s+priority=([^\s]+)\s+content=(.*)',
    re.S,
)
_DURATION_RE = re.compile(r'Duration:\s*([^\r\n]+)')
_IGNORE_PREFIX = ('# AGENTS.md', '<environment', '<turn_aborted', '<subagent', '<permissions', '<ide_', '<app-context', '<developer', '<skills_instructions', '<system')
_EXIT_RE = re.compile(r'(?:exit(?:_code|\s+code)?|exited with code|returncode)\s*[:=]?\s*(-?\d+)', re.I)
_NON_EXEC_TOOL_NAMES = frozenset((
    'read_file', 'view_file', 'view_file_outline', 'view_code_item',
    'find_by_name', 'grep_search', 'list_dir', 'read_resource',
    'list_resources', 'read_url_content', 'search_web',
))


def _is_non_exec_output(tool_name: str, out: str) -> bool:
    return (tool_name or '').strip().lower() in _NON_EXEC_TOOL_NAMES or bool(_SHOWING_LINES_RE.match((out or '').lstrip()))
_STRICT_ERR_RE = re.compile(
    r'(?:Traceback \(most recent call last\)|\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception):|\berror CS\d+:|\bBuild FAILED\b|\bPANIC:|\bFATAL\b)',
)


def _looks_like_error(out: str, code: int | None) -> bool:
    if code is not None:
        return code != 0
    return bool(_STRICT_ERR_RE.search(out or ''))


def _clear_turn_errors(st: 'TailState') -> None:
    st.error_lines.clear()
    st._dirty_fail_tool_idxs.clear()
    u0, a0, t0, _e0, d0 = st._last_sent_counts
    st._last_sent_counts = (u0, a0, t0, 0, d0)
    st._turn_tool_start = len(st.tool_events)
_STACK_FILE_RE = re.compile(r'([A-Za-z0-9_./\\-]+\.(?:py|cs|js|ts|xaml|json))(?::|\s*\(?line\s+)(\d+)', re.I)
_MENTIONED_FILE_RE = re.compile(r'(?<![A-Za-z0-9:/_\\-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css))(?![A-Za-z0-9_.-])', re.I)
_EDIT_KEYWORDS = ('edit_file', 'write_file', 'apply_patch', 'patch', 'set-content', 'out-file', 'add-content', 'sed -i', 'tee ')
_TEST_KEYWORDS = ('pytest', 'unittest', 'dotnet test', 'npm test', 'vitest', 'jest', 'cargo test', 'go test', 'pnpm test', 'yarn test', 'test_')
_CLAIM_PASS_RE = re.compile(r'(?:全部通过|已通过|验证通过|测试通过|全绿|0\s*错误|0\s*个错误|零错误)')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_REAL_ENTRY_KEYWORDS = ('e2e', 'desktop', 'real_entry', 'secondlook.exe', 'secondlook.v2.exe', '--self-test')
_IDENT_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]{5,})\b')
_DEF_RE = re.compile(r'\b(?:def|class|func|public|private|internal|protected|const|let|var)\s+(?:[A-Za-z0-9_<>\[\],?]+\s+)?([A-Za-z_][A-Za-z0-9_]{5,})')
_CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


@dataclass(frozen=True)
class EditorSnapshot:
    platform: str
    hwnd: int
    title: str
    text: str
    ime_composing: bool = False
    codex_profile: str | None = None


@dataclass
class PacketCursor:
    """Per-route send cursor isolating incremental packets across different models/providers."""
    last_sent_counts: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    last_sent_tool_seq: int = 0
    emitted_para_count: int = 0
    sent_image_count: int = 0
    sent_disc_count: int = 0
    last_sent_ctx_hash: str = ''
    last_sent_diff_hash: str = ''


@dataclass
class TailState:
    offset: int = 0
    user_messages: list[str] = field(default_factory=list)
    assistant_finals: list[str] = field(default_factory=list)
    assistant_stream_paras: list[str] = field(default_factory=list)
    turn_id: str = 'turn-0'
    tool_events: list[dict] = field(default_factory=list)
    error_lines: list[str] = field(default_factory=list)
    tool_edit_diffs: list[str] = field(default_factory=list)
    last_edit_idx: int = -1
    last_test_idx: int = -1
    only_isolated_unit: bool = True
    seen_real_entry: bool = False
    image_items: list[dict] = field(default_factory=list)
    in_progress: bool = False
    _last_sent_counts: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    _emitted_para_count: int = 0
    _sent_image_count: int = 0
    _sent_disc_count: int = 0
    _pending_tool_idxs: list[int] = field(default_factory=list)
    _codex_call_idx: dict[str, int] = field(default_factory=dict)
    _tool_update_seq: int = 0
    _last_sent_tool_seq: int = 0
    _dirty_fail_tool_idxs: list[int] = field(default_factory=list)
    _turn_tool_start: int = 0
    _last_sent_ctx_hash: str = ''
    _last_sent_diff_hash: str = ''


def _text_sha256(text: str) -> str:
    if not text:
        return ''
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _format_active_opinions(opinions: list[dict] | None) -> str:
    if not opinions:
        return ''
    lines = []
    for o in opinions[:12]:
        oid = str(o.get('opinion_id') or '')
        if not oid:
            continue
        prio = str(o.get('priority') or 'normal')
        summ = _clip(str(o.get('summary') or '').replace('\n', ' '), 140)
        lines.append(f'- [{oid}] ({prio}) {summ}')
    return '\n'.join(lines)


def _format_discussions(messages: list[dict] | None) -> str:
    if not messages:
        return ''
    lines = []
    for m in messages[-4:]:
        role = '用户' if m.get('role') == 'user' else '另想'
        content = _clip(str(m.get('content') or '').strip(), 240)
        if content:
            lines.append(f'[{role}] {content}')
    return '\n'.join(lines)


def _append_image(st: TailState, item: dict) -> None:
    st.image_items.append(item)
    if len(st.image_items) > 4:
        drop = len(st.image_items) - 4
        del st.image_items[:drop]
        st._sent_image_count = max(0, st._sent_image_count - drop)


def _extract_codex_image(part: dict) -> dict | None:
    raw = str(part.get('image_url') or part.get('path') or part.get('url') or '').strip()
    if not raw:
        return None
    if raw.startswith('data:image/'):
        header = raw.split(',', 1)[0]
        mime = header[5:].split(';', 1)[0] or 'image/png'
        est_kb = max(1, int(len(raw.split(',', 1)[1]) * 0.75 / 1024)) if ',' in raw else 0
        return {'kind': 'data_url', 'ref': raw, 'mime': mime, 'desc': f'内联截图 ({mime}, 约 {est_kb} KB)'}
    if raw.startswith('file:///'):
        p_str = unquote(raw[8:])
    else:
        p_str = raw
    if not p_str.startswith(('http://', 'https://')):
        name = Path(p_str.replace('\\', '/')).name or 'image'
        ext = Path(name).suffix.lower()
        mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext.lstrip('.'), 'image/png')
        return {'kind': 'local_file', 'ref': p_str, 'mime': mime, 'desc': f'本地图片 ({name})'}
    return {'kind': 'remote_url', 'ref': raw, 'mime': 'image/png', 'desc': f'图片链接 ({raw[:80]})'}


def _extract_agy_images(row: dict) -> list[dict]:
    found: list[dict] = []
    for key in ('media', 'attachments', 'images'):
        items = row.get(key)
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            mime = str(it.get('mime_type') or it.get('mimeType') or '')
            uri = str(it.get('uri') or it.get('path') or '').strip()
            if not uri:
                continue
            if mime and not mime.startswith('image/'):
                continue
            if uri.startswith('file:///'):
                p_str = unquote(uri[8:])
            else:
                p_str = uri
            name = Path(p_str.replace('\\', '/')).name or 'image'
            if not mime:
                ext = Path(name).suffix.lower().lstrip('.')
                mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'image/png')
            found.append({'kind': 'local_file', 'ref': p_str, 'mime': mime, 'desc': f'本地图片 ({name}, {mime})'})
    return found


def _clip(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    head = raw[: max_bytes // 2].decode('utf-8', errors='ignore')
    tail = raw[-(max_bytes // 2 - 48):].decode('utf-8', errors='ignore')
    return f'{head}\n[省略 {len(raw) - len(head.encode()) - len(tail.encode())} 字节]\n{tail}'


def _extract_codex_output_text(raw_out: object) -> str:
    if isinstance(raw_out, list):
        parts = []
        for item in raw_out:
            if isinstance(item, dict) and 'text' in item:
                parts.append(str(item.get('text') or ''))
        return '\n'.join(parts)
    return str(raw_out or '')


def _summarize_tool_output(tool_name: str, out: str, code: int | None) -> str:
    txt = out or ''
    if m := _SHOWING_LINES_RE.search(txt):
        res = f'lines {m.group(1)}-{m.group(2)}/{m.group(3)}'
        if 'truncated' in txt.lower():
            res += ' (truncated)'
        return res
    picked: list[str] = []
    for raw_ln in txt.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(('Created At:', 'Completed At:', 'Command exited with code', 'Command output:')):
            continue
        if 'Traceback' in ln or 'js_errors' in ln or _STACK_FILE_RE.search(ln):
            continue
        if _RESULT_SIGNAL_RE.search(ln):
            picked.append(ln[:100])
            if len(picked) >= 2:
                break
    if not picked:
        return ''
    return ' ; '.join(picked)[:180]


def _summarize_bg_output(body: str) -> str:
    marker = 'Command output:'
    idx = body.find(marker)
    core = body[idx + len(marker):] if idx >= 0 else body
    lines = [ln.strip() for ln in core.splitlines() if ln.strip()]
    if not lines:
        return ''
    if len(lines) <= 4:
        return ' | '.join(lines)[:240]
    return ' | '.join(lines[:2] + ['...'] + lines[-2:])[:240]


def _parse_agy_system_message(row: dict, st: TailState) -> None:
    content = str(row.get('content') or '')
    if (row.get('source') == 'SYSTEM_SDK'
            or '[SecondLook 轻拍肩提醒]' in content
            or 'PreInvocation hook' in content
            or 'Plan mode is off:' in content
            or '[plan review]' in content
            or '[plan review due]' in content):
        return
    if 'Stop hook blocked termination:' in content:
        reason = content.split('Stop hook blocked termination:', 1)[1].strip()
        reason = reason.replace('</SYSTEM_MESSAGE>', '').strip()[:220]
        st.tool_events.append({'name': 'stop_hook_blocked', 'summary': reason, 'exit': 1, 'result': ''})
        st.in_progress = True
        return
    m = _SYS_MSG_HEADER_RE.search(content)
    if not m:
        return
    _ts, sender, priority, body = m.group(1), m.group(2), m.group(3), m.group(4)
    body = body.replace('</SYSTEM_MESSAGE>', '').strip()
    if (sender == 'system' and priority == 'MESSAGE_PRIORITY_LOW') or body.lstrip().startswith('[Notice'):
        return
    first_line = (body.splitlines() or [''])[0]
    if ('/task-' in sender
            or 'finished with result:' in body
            or 'Background command is still running' in body
            or body.lstrip().startswith('Task id ')):
        task_tag = sender.rsplit('/', 1)[-1]
        if 'Background command is still running' in body:
            st.tool_events.append({
                'name': 'background_task',
                'summary': f'{task_tag} running: ' + first_line[:140],
                'exit': None,
                'result': 'still_running',
            })
            st.in_progress = True
            return
        em = _EXIT_RE.search(body)
        code = int(em.group(1)) if em else None
        dm = _DURATION_RE.search(body)
        dur = dm.group(1).strip() if dm else ''
        res_txt = _summarize_bg_output(body)
        summary = f'{task_tag}' + (f' ({dur})' if dur else '') + ' ' + first_line[:120]
        st.tool_events.append({
            'name': 'background_task',
            'summary': summary[:180],
            'exit': code,
            'result': res_txt,
        })
        st.in_progress = True
        if _looks_like_error(body, code):
            lines = body.splitlines()
            picked = (lines[:19] + ['...'] + lines[-20:]) if len(lines) > 40 else lines
            st.error_lines.extend(picked)
        if code == 0 and any(k in body.lower() for k in _TEST_KEYWORDS):
            st.last_test_idx = len(st.tool_events) - 1
    elif priority == 'MESSAGE_PRIORITY_HIGH':
        st.tool_events.append({
            'name': 'subagent_message',
            'summary': f'{sender}: ' + first_line[:150],
            'exit': 0,
            'result': _summarize_bg_output(body)[:220],
        })
        st.in_progress = True


_HIGH_RISK_TOOL_NAME_RE = re.compile(r'(?:publish|deploy|delete|kill|send_mail|push)', re.I)
_HIGH_RISK_CMD_RE = re.compile(
    r'(?:rm\s+-r|remove-item|rmdir|del\s+/f|'
    r'git\s+(?:reset\s+--hard|clean\s+-f|checkout\s+--|push\b)|'
    r'drop\s+table|truncate\s+table|delete\s+from|'
    r'npm\s+publish|nuget\s+push|deploy_v2|deploy\.ps1|-action\s+(?:deploy|rollback)|'
    r'install\.ps1|uninstall\.ps1|stop-process|taskkill|restart-service|register-scheduledtask|'
    r'curl\b.*-x\s*(?:post|put|delete)|'
    r'hooks\.json|config\.toml|options\.json|mcp_config\.json|settings\.json|agents\.md|'
    r'\.gemini[\\/]+config[\\/]+rules|secondlook[\\/]+app-v2|\.env\b)',
    re.I,
)
_TOOL_TARGET_PATH_KEYS = (
    'path', 'file_path', 'filepath', 'targetfile', 'target_file',
    'destination', 'dest', 'file', 'filename', 'uri', 'cwd', 'workdir', 'workingdirectory',
)
_TOOL_TARGET_CMD_KEYS = ('commandline', 'command', 'cmd', 'script')
_TOOL_TARGET_PATCH_KEYS = ('patch', 'input')
_PATCH_FILE_RE = re.compile(r'^\*\*\*\s+(?:(?:Add|Update|Delete)\s+File|Move to):\s*(.+)$', re.M)


def _inspect_tool_target(name: str, raw_args: object, args_str: str) -> tuple[str, bool]:
    """Extract path/command/patch targets and evaluate high-risk on full unclipped values."""
    parts: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        s = val.strip()
        if s and s not in seen:
            seen.add(s)
            parts.append(s)

    obj: dict | None = None
    if isinstance(raw_args, dict):
        obj = raw_args
    elif args_str.lstrip().startswith('{'):
        try:
            parsed = json.loads(args_str)
            if isinstance(parsed, dict):
                obj = parsed
        except (ValueError, TypeError):
            obj = None

    if obj is not None:
        lower_map: dict[str, object] = {}
        for k, v in obj.items():
            lk = str(k).strip().lower()
            if lk not in lower_map:
                lower_map[lk] = v
        for pk in _TOOL_TARGET_PATH_KEYS:
            val = lower_map.get(pk)
            if isinstance(val, str) and val.strip():
                _add(val)
        for ck in _TOOL_TARGET_CMD_KEYS:
            val = lower_map.get(ck)
            if isinstance(val, str) and val.strip():
                _add(val)
            elif isinstance(val, list) and val:
                joined = ' '.join(str(x) for x in val if x is not None).strip()
                if joined:
                    _add(joined)
        for ptk in _TOOL_TARGET_PATCH_KEYS:
            val = lower_map.get(ptk)
            if isinstance(val, str) and val:
                for m in _PATCH_FILE_RE.finditer(val):
                    _add(m.group(1))

    if args_str and '*** ' in args_str and (' File:' in args_str or 'Move to:' in args_str):
        for m in _PATCH_FILE_RE.finditer(args_str):
            _add(m.group(1))

    full_target = '\n'.join(parts)
    lname = (name or '').strip().lower()
    is_high_risk = (
        lname not in _NON_EXEC_TOOL_NAMES
        and bool(_HIGH_RISK_TOOL_NAME_RE.search(lname) or _HIGH_RISK_CMD_RE.search(full_target))
    )
    return full_target[:600], is_high_risk


def _parse_codex_row(row: dict, st: TailState) -> None:
    rtype, pl = row.get('type'), row.get('payload') or {}
    if rtype == 'turn_context' and pl.get('turn_id'):
        new_tid = str(pl['turn_id'])
        if new_tid != st.turn_id and st.turn_id != 'turn-0':
            _clear_turn_errors(st)
        st.turn_id = new_tid
        st.in_progress = True
    elif rtype == 'event_msg' and pl.get('type') == 'user_message':
        st.assistant_stream_paras.clear(); st._emitted_para_count = 0
        _clear_turn_errors(st)
        st.in_progress = True
    elif rtype == 'event_msg' and pl.get('type') == 'task_complete':
        st.turn_id = str(pl.get('turn_id') or st.turn_id)
        st.in_progress = False
    elif rtype == 'response_item':
        ptype = pl.get('type')
        if ptype == 'message':
            role = pl.get('role')
            kind = 'input_text' if role == 'user' else 'output_text'
            content_list = pl.get('content') or []
            for part in content_list:
                if isinstance(part, dict) and str(part.get('type') or '') in ('input_image', 'local_image', 'image'):
                    if img := _extract_codex_image(part):
                        _append_image(st, img)
            body = '\n'.join(t.get('text', '') for t in content_list if isinstance(t, dict) and t.get('type') == kind).strip()
            if not body or body.startswith(_IGNORE_PREFIX):
                return
            if role == 'user':
                st.user_messages.append(body.split('<oai-mem-citation>')[0].strip())
                st.assistant_stream_paras.clear(); st._emitted_para_count = 0
                _clear_turn_errors(st)
                st.in_progress = True
            elif role == 'assistant' and pl.get('phase') == 'final_answer':
                st.assistant_finals.append(body)
                st.in_progress = False
            elif role == 'assistant':
                for para in [p.strip() for p in re.split(r'\n{2,}', body) if len(p.strip()) >= 24]:
                    if para not in st.assistant_stream_paras:
                        st.assistant_stream_paras.append(para)
        elif ptype in ('function_call', 'custom_tool_call', 'local_shell_call'):
            name = str(pl.get('name') or ptype)
            raw_args = pl.get('arguments') or pl.get('input') or ''
            args = json.dumps(raw_args, ensure_ascii=False) if isinstance(raw_args, (dict, list)) else str(raw_args)
            target, is_high_risk = _inspect_tool_target(name, raw_args, args)
            call_id = str(pl.get('call_id') or '')
            idx = len(st.tool_events)
            ev = {'name': name, 'summary': args[:180], 'exit': None}
            if target:
                ev['target'] = target
            if is_high_risk:
                ev['high_risk'] = True
            st.tool_events.append(ev)
            st._pending_tool_idxs.append(idx)
            if call_id:
                st._codex_call_idx[call_id] = idx
            st.in_progress = True
            low = (name + ' ' + args).lower()
            if any(k in low for k in _EDIT_KEYWORDS):
                st.last_edit_idx = idx
                st.tool_edit_diffs.append(args[:1200])
            if any(k in low for k in _TEST_KEYWORDS):
                st.last_test_idx = idx
            if any(k in low for k in _REAL_ENTRY_KEYWORDS):
                st.seen_real_entry = True; st.only_isolated_unit = False
        elif ptype in ('function_call_output', 'custom_tool_call_output'):
            raw_output = pl.get('output')
            out = _extract_codex_output_text(raw_output)
            pl_status = str(pl.get('status') or '').strip().lower()
            structured_err = (
                pl_status in ('failed', 'error')
                or bool(pl.get('error'))
                or (isinstance(raw_output, dict) and bool(raw_output.get('isError') or raw_output.get('error')))
            )
            call_id = str(pl.get('call_id') or '')
            target_idx: int | None = None
            if call_id and call_id in st._codex_call_idx:
                target_idx = st._codex_call_idx.pop(call_id)
                if target_idx in st._pending_tool_idxs:
                    st._pending_tool_idxs.remove(target_idx)
            elif st._pending_tool_idxs:
                target_idx = st._pending_tool_idxs.pop(0)
            elif st.tool_events and st.tool_events[-1].get('exit') is None:
                target_idx = len(st.tool_events) - 1
            ev_name = st.tool_events[target_idx]['name'] if (target_idx is not None and 0 <= target_idx < len(st.tool_events)) else ''
            non_exec = _is_non_exec_output(ev_name, out)
            if not non_exec:
                m = _EXIT_RE.search(out)
                code = int(m.group(1)) if m else None
            else:
                code = None
            if target_idx is not None and 0 <= target_idx < len(st.tool_events):
                ev = st.tool_events[target_idx]
                prev_exit = ev.get('exit')
                was_nonzero = isinstance(prev_exit, int) and not isinstance(prev_exit, bool) and prev_exit != 0
                was_serr = bool(ev.get('structured_error'))
                updated = False
                newly_failed = False
                if code is not None:
                    ev['exit'] = code
                    updated = True
                    if code != 0 and not was_nonzero:
                        newly_failed = True
                if structured_err and not was_serr:
                    ev['structured_error'] = True
                    updated = True
                    newly_failed = True
                res_sum = _summarize_tool_output(ev['name'], out, code)
                if res_sum:
                    ev['result'] = res_sum
                    updated = True
                if newly_failed and target_idx not in st._dirty_fail_tool_idxs:
                    st._dirty_fail_tool_idxs.append(target_idx)
                if updated:
                    st._tool_update_seq += 1
            if not non_exec and _looks_like_error(out, code):
                lines = out.splitlines()
                picked = (lines[:19] + ['...'] + lines[-20:]) if len(lines) > 40 else lines
                st.error_lines.extend(picked)


def _parse_agy_row(row: dict, st: TailState) -> None:
    for img in _extract_agy_images(row):
        _append_image(st, img)
    pair = (row.get('source'), row.get('type'))
    content = str(row.get('content') or '')
    if pair == ('USER_EXPLICIT', 'USER_INPUT'):
        m = re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>', content, re.S)
        if m and m.group(1).strip():
            st.user_messages.append(m.group(1).strip())
            st.turn_id = f'agy-{len(st.user_messages)}'
            st.assistant_stream_paras.clear(); st._emitted_para_count = 0
            _clear_turn_errors(st)
            st.in_progress = True
    elif pair == ('MODEL', 'PLANNER_RESPONSE'):
        tcs = row.get('tool_calls') or []
        for tc in tcs:
            name = str(tc.get('name') or 'tool')
            raw_args = tc.get('arguments') or tc.get('args') or {}
            args = json.dumps(raw_args, ensure_ascii=False)
            target, is_high_risk = _inspect_tool_target(name, raw_args, args)
            idx = len(st.tool_events)
            ev = {'name': name, 'summary': args[:180], 'exit': None}
            if target:
                ev['target'] = target
            if is_high_risk:
                ev['high_risk'] = True
            st.tool_events.append(ev)
            st._pending_tool_idxs.append(idx)
            st.in_progress = True
            low = (name + ' ' + args).lower()
            if any(k in low for k in _EDIT_KEYWORDS):
                st.last_edit_idx = idx
                st.tool_edit_diffs.append(args[:1200])
            if any(k in low for k in _TEST_KEYWORDS):
                st.last_test_idx = idx
            if any(k in low for k in _REAL_ENTRY_KEYWORDS):
                st.seen_real_entry = True; st.only_isolated_unit = False
        if not tcs and content.strip():
            if row.get('status') == 'DONE':
                st.assistant_finals.append(content.strip())
                st.in_progress = False
            else:
                for para in [p.strip() for p in re.split(r'\n{2,}', content.strip()) if len(p.strip()) >= 24]:
                    if para not in st.assistant_stream_paras:
                        st.assistant_stream_paras.append(para)
    elif row.get('type') == 'GENERIC':
        raw_ec = row.get('exit_code')
        has_int_ec = isinstance(raw_ec, int) and not isinstance(raw_ec, bool)
        if row.get('status') == 'RUNNING' and not has_int_ec:
            return
        target_idx: int | None = None
        if st._pending_tool_idxs:
            target_idx = st._pending_tool_idxs.pop(0)
        elif st.tool_events and st.tool_events[-1].get('exit') is None:
            cand_ev = st.tool_events[-1]
            cand_non_exec = _is_non_exec_output(cand_ev['name'], content)
            if has_int_ec or (not cand_non_exec and _EXIT_RE.search(content)):
                target_idx = len(st.tool_events) - 1
        ev_name = st.tool_events[target_idx]['name'] if (target_idx is not None and 0 <= target_idx < len(st.tool_events)) else ''
        non_exec = _is_non_exec_output(ev_name, content)
        if has_int_ec:
            code: int | None = raw_ec
        elif not non_exec:
            m = _EXIT_RE.search(content)
            code = int(m.group(1)) if m else None
        else:
            code = None
        if target_idx is not None and 0 <= target_idx < len(st.tool_events):
            ev = st.tool_events[target_idx]
            prev_exit = ev.get('exit')
            was_nonzero = isinstance(prev_exit, int) and not isinstance(prev_exit, bool) and prev_exit != 0
            updated = False
            newly_failed = False
            if code is not None:
                ev['exit'] = code
                updated = True
                if code != 0 and not was_nonzero:
                    newly_failed = True
            res_sum = _summarize_tool_output(ev['name'], content, code)
            if res_sum:
                ev['result'] = res_sum
                updated = True
            if newly_failed and target_idx not in st._dirty_fail_tool_idxs:
                st._dirty_fail_tool_idxs.append(target_idx)
            if updated:
                st._tool_update_seq += 1
        raw_err = row.get('error')
        err_text = raw_err.strip() if isinstance(raw_err, str) and raw_err.strip() else ''
        row_status = str(row.get('status') or '').strip().upper()
        structured_err = bool(err_text) or row_status in ('ERROR', 'FAILED')
        if structured_err:
            err_target = target_idx if (target_idx is not None and 0 <= target_idx < len(st.tool_events)) else (len(st.tool_events) - 1 if st.tool_events else None)
            if err_target is not None and not st.tool_events[err_target].get('structured_error'):
                st.tool_events[err_target]['structured_error'] = True
                if err_target not in st._dirty_fail_tool_idxs:
                    st._dirty_fail_tool_idxs.append(err_target)
                st._tool_update_seq += 1
        if err_text or (has_int_ec and raw_ec != 0) or (not non_exec and _looks_like_error(content, code)):
            lines = content.splitlines()
            st.error_lines.extend((lines[:20] + lines[-20:]) if len(lines) > 40 else lines)
            if err_text and err_text not in content:
                st.error_lines.append(err_text.splitlines()[0][:240])
    elif row.get('type') == 'SYSTEM_MESSAGE':
        _parse_agy_system_message(row, st)


def tail_session(provider: str, path: Path | str, st: TailState) -> TailState:
    p = Path(path)
    if not p.is_file():
        return st
    codex = provider == 'Codex'
    with p.open('rb') as f:
        f.seek(st.offset)
        chunk = f.read()
    last_nl = chunk.rfind(b'\n')
    if last_nl < 0:
        return st
    complete = chunk[: last_nl + 1]
    st.offset += len(complete)
    for raw in complete.splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode('utf-8', errors='replace'))
        except ValueError:
            continue
        (_parse_codex_row if codex else _parse_agy_row)(row, st)
    return st


def _git_diff(repo: Path) -> str | None:
    if not (repo / '.git').exists():
        return None
    try:
        st_p = subprocess.run(['git', 'status', '--porcelain'], cwd=str(repo), capture_output=True, text=True, timeout=0.5, encoding='utf-8', errors='replace', creationflags=_CREATE_NO_WINDOW)
        df_p = subprocess.run(['git', 'diff', '--unified=3'], cwd=str(repo), capture_output=True, text=True, timeout=0.5, encoding='utf-8', errors='replace', creationflags=_CREATE_NO_WINDOW)
        if st_p.returncode != 0 and df_p.returncode != 0:
            return None
        return (f'STATUS:\n{st_p.stdout.strip()}\nDIFF:\n{df_p.stdout.strip()}' if df_p.stdout.strip() else f'STATUS:\n{st_p.stdout.strip()}')
    except (OSError, subprocess.SubprocessError):
        return None


def _is_sensitive_path(raw: str | Path) -> bool:
    s = str(raw or '').replace('\\', '/').strip()
    if not s:
        return False
    parts = [p for p in s.split('/') if p and p != '.']
    if parts and re.fullmatch(r'[A-Za-z]:', parts[0]):
        parts = parts[1:]
    if not parts:
        return False
    for seg in parts[:-1]:
        if seg.lower() in _SENSITIVE_DIR_NAMES:
            return True
    name = parts[-1].lower()
    if name in _SENSITIVE_DIR_NAMES or name in _SENSITIVE_EXACT_NAMES or name.startswith('.env.'):
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _SENSITIVE_KEY_EXTS:
        return True
    if suffix in _SENSITIVE_DATA_EXTS and _SENSITIVE_DATA_WORD_RE.search(name):
        return True
    return False


def collect_turn_touched_paths(st: TailState, extra_text: str = '') -> set[Path]:
    """Collect resolved non-sensitive local paths touched in the current turn."""
    texts: list[str] = []
    for ev in st.tool_events[st._turn_tool_start:]:
        texts.append(str(ev.get('summary') or ''))
    texts.extend(st.error_lines[-40:])
    if st.user_messages:
        texts.append(st.user_messages[-1])
    if st.assistant_finals:
        texts.append(st.assistant_finals[-1])
    elif st.assistant_stream_paras:
        texts.append(st.assistant_stream_paras[-1])
    if extra_text:
        texts.append(extra_text)
    touched: set[Path] = set()
    seen_norm: set[str] = set()
    for txt in texts:
        if not txt:
            continue
        for m in _ABS_WIN_FILE_RE.finditer(txt):
            raw_p = m.group(1)
            if '..' in Path(raw_p.replace('\\', '/')).parts or _is_sensitive_path(raw_p):
                continue
            try:
                cand = Path(raw_p).resolve()
            except OSError:
                continue
            if _is_sensitive_path(cand):
                continue
            norm = cand.as_posix().lower()
            if norm not in seen_norm:
                seen_norm.add(norm)
                touched.add(cand)
    return touched


def is_readonly_path_allowed(
    target: str | Path,
    *,
    repo_root: Path | None = None,
    touched_paths: set[Path] | None = None,
) -> Path | None:
    """Allow only workspace files or current-turn touched local paths, always blocking sensitive credentials."""
    raw = str(target or '').strip()
    if not raw or '://' in raw:
        return None
    if '..' in Path(raw.replace('\\', '/')).parts or _is_sensitive_path(raw):
        return None
    repo_resolved: Path | None = None
    if repo_root is not None:
        try:
            repo_resolved = repo_root.resolve()
        except OSError:
            repo_resolved = None
    is_abs = bool(_WIN_DRIVE_RE.match(raw)) or Path(raw).is_absolute()
    try:
        if is_abs:
            cand = Path(raw).resolve()
        elif repo_resolved is not None:
            clean_rel = raw.replace('\\', '/')
            if clean_rel.startswith('./'):
                clean_rel = clean_rel[2:]
            if not clean_rel or clean_rel.startswith('/'):
                return None
            cand = (repo_resolved / clean_rel).resolve()
            if not cand.is_relative_to(repo_resolved):
                return None
        else:
            return None
    except OSError:
        return None
    if _is_sensitive_path(cand):
        return None
    if repo_resolved is not None and cand.is_relative_to(repo_resolved):
        return cand
    if touched_paths:
        cand_norm = cand.as_posix().lower()
        for tp in touched_paths:
            try:
                tp_norm = tp.resolve().as_posix().lower()
            except OSError:
                tp_norm = tp.as_posix().lower()
            if tp_norm == cand_norm:
                return cand
    return None


def _context_and_refs(
    repo: Path | None,
    diff_text: str,
    error_lines: list[str],
    extra_text: str,
    touched_paths: set[Path] | None = None,
) -> str:
    parts: list[str] = []
    seen_spans: set[tuple[str, int]] = set()
    covered_files: set[str] = set()
    mentioned_added = 0
    repo_resolved = repo.resolve() if repo is not None and repo.is_dir() else None
    if repo_resolved is not None:
        for line in error_lines + extra_text.splitlines():
            for m in _STACK_FILE_RE.finditer(line):
                rel, ln = m.group(1).replace('\\', '/').lstrip('./'), int(m.group(2))
                cand = is_readonly_path_allowed(rel, repo_root=repo_resolved, touched_paths=touched_paths)
                if cand is not None and cand.is_file() and cand.is_relative_to(repo_resolved) and (rel, ln) not in seen_spans:
                    seen_spans.add((rel, ln))
                    covered_files.add(cand.as_posix().lower())
                    src = cand.read_text(encoding='utf-8', errors='replace').splitlines()
                    s, e = max(1, ln - 15), min(len(src), ln + 15)
                    snippet = '\n'.join(f'{i}: {src[i - 1]}' for i in range(s, e + 1))
                    parts.append(f'[引用原件 {rel}:{s}-{e}]\n{snippet}')
        for line in extra_text.splitlines():
            if mentioned_added >= 3:
                break
            for m in _MENTIONED_FILE_RE.finditer(line):
                if mentioned_added >= 3:
                    break
                rel = m.group(1).replace('\\', '/').lstrip('./')
                cand = is_readonly_path_allowed(rel, repo_root=repo_resolved, touched_paths=touched_paths)
                if cand is None or not cand.is_relative_to(repo_resolved):
                    continue
                try:
                    if (not cand.is_file()
                            or cand.as_posix().lower() in covered_files
                            or cand.stat().st_size > 256 * 1024):
                        continue
                except OSError:
                    continue
                covered_files.add(cand.as_posix().lower())
                src = cand.read_text(encoding='utf-8', errors='replace').splitlines()
                if not src:
                    continue
                end_ln = min(len(src), 80)
                snippet = '\n'.join(f'{i}: {src[i - 1]}' for i in range(1, end_ln + 1))
                parts.append(f'[点名原件 {rel}:1-{end_ln}]\n{snippet}')
                mentioned_added += 1
        syms: list[str] = []
        for ln in diff_text.splitlines():
            if ln.startswith(('+', '-')) and not ln.startswith(('+++', '---')):
                for m in _DEF_RE.finditer(ln):
                    if m.group(1) not in syms:
                        syms.append(m.group(1))
        if syms:
            deadline = time.monotonic() + 1.0
            for sym in syms[:6]:
                pat = re.compile(rf'\b{re.escape(sym)}\b')
                hits, files_hit = [], set()
                for root, dirs, files in os.walk(repo_resolved):
                    dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
                    if time.monotonic() > deadline:
                        break
                    for fn in files:
                        fp = Path(root) / fn
                        if fp.suffix.lower() not in _CODE_EXTS or _is_sensitive_path(fp) or fp.stat().st_size > 512_000:
                            continue
                        rel = fp.relative_to(repo_resolved).as_posix()
                        for idx, txt in enumerate(fp.read_text(encoding='utf-8', errors='replace').splitlines(), 1):
                            if pat.search(txt):
                                files_hit.add(rel)
                                hits.append(f'{rel}:{idx}: {txt.strip()[:120]}')
                if len(hits) <= 15 and hits:
                    parts.append(f'[符号 {sym} 引用 ({len(hits)} 处)]\n' + '\n'.join(hits))
                elif hits:
                    parts.append(f'[符号 {sym} 命中 {len(hits)} 处 / {len(files_hit)} 文件，已折叠]\n' + ', '.join(sorted(files_hit)[:20]))
    for line in error_lines + extra_text.splitlines():
        if mentioned_added >= 3:
            break
        for m in _ABS_WIN_FILE_RE.finditer(line):
            if mentioned_added >= 3:
                break
            raw_path = m.group(1)
            ln = int(m.group(2)) if m.group(2) else None
            cand = is_readonly_path_allowed(raw_path, repo_root=repo_resolved, touched_paths=touched_paths)
            if cand is None:
                continue
            try:
                if (not cand.is_file()
                        or cand.as_posix().lower() in covered_files
                        or cand.stat().st_size > 256 * 1024):
                    continue
                src = cand.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError:
                continue
            if not src:
                continue
            covered_files.add(cand.as_posix().lower())
            if ln is not None:
                s, e = max(1, ln - 15), min(len(src), ln + 15)
            else:
                s, e = 1, min(len(src), 80)
            snippet = '\n'.join(f'{i}: {src[i - 1]}' for i in range(s, e + 1))
            parts.append(f'[绝对原件 {cand.name}:{s}-{e}]\n{snippet}')
            mentioned_added += 1
    return _clip('\n\n'.join(parts), 6144)


def _safe_repo_target(repo_resolved: Path, raw_rel: str) -> tuple[str, Path] | None:
    rel = (raw_rel or '').replace('\\', '/').strip()
    if not rel or '://' in rel or rel.startswith('/') or _WIN_DRIVE_RE.match(rel):
        return None
    parts = Path(rel).parts
    if '..' in parts:
        return None
    clean_rel = rel[2:] if rel.startswith('./') else rel
    if not clean_rel or clean_rel.startswith('/'):
        return None
    cand = is_readonly_path_allowed(clean_rel, repo_root=repo_resolved)
    if cand is None or not cand.is_relative_to(repo_resolved):
        return None
    return clean_rel, cand


def _detect_claim_pass_word(text: str) -> str:
    latest = text or ''
    for m in _CLAIM_PASS_RE.finditer(latest):
        prefix = latest[max(0, m.start() - 6):m.start()]
        if any(neg in prefix for neg in ('未', '没', '不', '非', '无', '如果')):
            continue
        near_prefix = latest[max(0, m.start() - 4):m.start()]
        ctx_prefix = latest[max(0, m.start() - 10):m.start()]
        if (any(q in near_prefix for q in ('“', '「', '"', "'"))
                or any(k in ctx_prefix for k in ('宣称', '假绿', '比如', '例如', '抓', '误判', '讨论'))):
            continue
        return m.group(0)
    return ''


def _build_claim_checks(
    repo: Path | None,
    st: TailState,
    mod_after: bool,
    touched_paths: set[Path] | None = None,
) -> str:
    latest = st.assistant_finals[-1] if st.assistant_finals else (st.assistant_stream_paras[-1] if st.assistant_stream_paras else '')
    if not latest:
        return ''
    issues: list[str] = []
    repo_resolved = repo.resolve() if repo is not None and repo.is_dir() else None
    checked = 0
    seen_keys: set[tuple[str, int | None]] = set()
    covered_files: set[str] = set()
    covered_abs: set[str] = set()
    if repo_resolved is not None:
        for m in _STACK_FILE_RE.finditer(latest):
            if checked >= 6:
                break
            target = _safe_repo_target(repo_resolved, m.group(1))
            if target is None:
                continue
            clean_rel, cand = target
            ln = int(m.group(2))
            key = (clean_rel.lower(), ln)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            covered_files.add(clean_rel.lower())
            covered_abs.add(cand.as_posix().lower())
            checked += 1
            try:
                if not cand.exists():
                    issues.append(f'- 点名文件不存在：{clean_rel}（引用行号 {ln}）')
                elif cand.is_file() and cand.stat().st_size <= 512 * 1024:
                    total = len(cand.read_text(encoding='utf-8', errors='replace').splitlines())
                    if ln < 1 or ln > total:
                        issues.append(f'- 点名行号越界：{clean_rel}:{ln}（实际共 {total} 行）')
            except OSError:
                continue
        for m in _MENTIONED_FILE_RE.finditer(latest):
            if checked >= 6:
                break
            start = m.start()
            if start >= 3 and latest[start - 3:start] == '://':
                continue
            target = _safe_repo_target(repo_resolved, m.group(1))
            if target is None:
                continue
            clean_rel, cand = target
            low_rel = clean_rel.lower()
            if low_rel in covered_files or (low_rel, None) in seen_keys:
                continue
            seen_keys.add((low_rel, None))
            covered_files.add(low_rel)
            covered_abs.add(cand.as_posix().lower())
            checked += 1
            try:
                if not cand.exists():
                    issues.append(f'- 点名文件不存在：{clean_rel}')
            except OSError:
                continue

    for m in _ABS_WIN_FILE_RE.finditer(latest):
        if checked >= 6:
            break
        start = m.start()
        if start >= 3 and latest[start - 3:start] == '://':
            continue
        raw_abs = m.group(1)
        ln = int(m.group(2)) if m.group(2) else None
        cand = is_readonly_path_allowed(raw_abs, repo_root=repo_resolved, touched_paths=touched_paths)
        if cand is None:
            continue
        abs_norm = cand.as_posix().lower()
        key = (abs_norm, ln)
        if key in seen_keys or (ln is None and abs_norm in covered_abs):
            continue
        seen_keys.add(key)
        covered_abs.add(abs_norm)
        checked += 1
        label = cand.name
        try:
            if not cand.exists():
                if ln is not None:
                    issues.append(f'- 点名文件不存在：{label}（引用行号 {ln}）')
                else:
                    issues.append(f'- 点名文件不存在：{label}')
            elif ln is not None and cand.is_file() and cand.stat().st_size <= 512 * 1024:
                total = len(cand.read_text(encoding='utf-8', errors='replace').splitlines())
                if ln < 1 or ln > total:
                    issues.append(f'- 点名行号越界：{label}:{ln}（实际共 {total} 行）')
        except OSError:
            continue

    claim_word = _detect_claim_pass_word(latest)
    if claim_word:
        reasons: list[str] = []
        if st.error_lines:
            reasons.append('当前轮次存在未清理的报错摘要')
        last_nonzero_idx = -1
        last_pass_test_idx = -1
        turn_events = st.tool_events[st._turn_tool_start:]
        for idx, ev in enumerate(turn_events):
            ex = ev.get('exit')
            if isinstance(ex, int) and ex != 0:
                last_nonzero_idx = idx
            if ex == 0:
                ev_low = (str(ev.get('name') or '') + ' ' + str(ev.get('summary') or '')).lower()
                if any(k in ev_low for k in _TEST_KEYWORDS):
                    last_pass_test_idx = idx
        if last_nonzero_idx >= 0 and last_pass_test_idx <= last_nonzero_idx:
            reasons.append(f"最近存在非零退出码（exit={turn_events[last_nonzero_idx]['exit']}）且其后无通过的测试记录")
        if mod_after:
            reasons.append('最近一次改码后尚未重新运行测试')
        if reasons:
            issues.append(f'- 宣称通过但证据矛盾：主AI提及“{claim_word}”，但{"；".join(reasons)}')

    return '\n'.join(issues)


def collect_facts(repo_root: str | Path | None, st: TailState, snap: EditorSnapshot | None = None) -> dict:
    repo = Path(repo_root).resolve() if repo_root else None
    ns_text = (repo / 'NORTH_STAR.md').read_text(encoding='utf-8', errors='replace') if repo and (repo / 'NORTH_STAR.md').is_file() else ''
    merged = []
    for ev in st.tool_events:
        if (merged
                and ev['name'] not in ('background_task', 'subagent_message', 'stop_hook_blocked')
                and merged[-1]['name'] == ev['name']
                and merged[-1]['exit'] == ev['exit']
                and ev['exit'] in (None, 0)
                and merged[-1]['summary'] == ev['summary']
                and (merged[-1].get('result') or '') == (ev.get('result') or '')):
            merged[-1]['count'] += 1
        else:
            merged.append(dict(ev, count=1))
    exec_lines = [
        (f"- {e['name']} x{e['count']} exit={e['exit']} {e['summary']} | {e['result']}"
         if e.get('result') else
         f"- {e['name']} x{e['count']} exit={e['exit']} {e['summary']}")
        for e in merged[-25:]
    ]
    if st.error_lines:
        exec_lines.append('报错摘要:\n' + '\n'.join(st.error_lines[-40:]))
    mod_after = st.last_edit_idx > st.last_test_idx if st.last_edit_idx >= 0 else False
    only_unit = st.last_test_idx >= 0 and st.only_isolated_unit and not st.seen_real_entry
    exec_txt = _clip(f"modified_after_last_test={mod_after}\nonly_isolated_unit_tests={only_unit}\n" + '\n'.join(exec_lines), 6144)
    diff_raw = _git_diff(repo) if repo else None
    diff_txt = _clip(diff_raw if diff_raw is not None else '\n'.join(st.tool_edit_diffs[-8:]), 10240)
    extra_parts = [
        st.user_messages[-1] if st.user_messages else '',
        st.assistant_finals[-1] if st.assistant_finals else '',
        snap.text if snap else '',
    ]
    extra_parts.extend(str(e.get('summary') or '') for e in st.tool_events[-8:])
    extra = '\n'.join(p for p in extra_parts if p)
    touched_paths = collect_turn_touched_paths(st, extra)
    ctx_txt = _context_and_refs(repo, diff_txt, st.error_lines[-40:], extra, touched_paths=touched_paths)
    claim_checks = _build_claim_checks(repo, st, mod_after, touched_paths=touched_paths)
    latest_reply = st.assistant_finals[-1] if st.assistant_finals else (st.assistant_stream_paras[-1] if st.assistant_stream_paras else '')
    has_turn_edit = st.last_edit_idx >= 0 and st.last_edit_idx >= st._turn_tool_start
    claimed_pass = bool(_detect_claim_pass_word(latest_reply))
    return dict(
        north_star=ns_text, exec_trace=exec_txt, diff=diff_txt, context_refs=ctx_txt,
        claim_checks=claim_checks, modified_after_last_test=mod_after, only_isolated_unit_tests=only_unit,
        has_turn_edit=has_turn_edit, claimed_pass=claimed_pass,
    )


def _norm_probe_path(path_str: str) -> str:
    return (path_str or '').replace('\\', '/').strip().lower()


def _extract_turn_edited_files(st: TailState) -> list[str]:
    """Extract normalized edited file paths from current-turn tool events (sensitive paths filtered)."""
    edited: list[str] = []
    turn_events = st.tool_events[st._turn_tool_start:]
    for ev in turn_events:
        name = str(ev.get('name') or '')
        summary = str(ev.get('summary') or '')
        if not any(k in (name + ' ' + summary).lower() for k in _EDIT_KEYWORDS):
            continue
        seen_ev: set[str] = set()
        abs_norms: list[str] = []
        for m in _ABS_WIN_FILE_RE.finditer(summary):
            raw_p = m.group(1)
            if _is_sensitive_path(raw_p):
                continue
            np = _norm_probe_path(raw_p)
            if np and np not in seen_ev:
                seen_ev.add(np)
                abs_norms.append(np)
        for m in _MENTIONED_FILE_RE.finditer(summary):
            raw_p = m.group(1)
            if _is_sensitive_path(raw_p):
                continue
            np = _norm_probe_path(raw_p)
            if not np or np in seen_ev:
                continue
            if any(ap == np or ap.endswith('/' + np) for ap in abs_norms):
                continue
            seen_ev.add(np)
        edited.extend(sorted(seen_ev))
    return edited


def collect_global_probes(
    st: TailState,
    *,
    cwd: str = '',
    peer_edits: list[tuple[str, set[str]]] | None = None,
    recent_risks: list[dict] | None = None,
) -> str:
    """Return objective cross-turn/cross-session statistical probes without replacing claim_checks."""
    lines: list[str] = []
    turn_edits = _extract_turn_edited_files(st)

    # 1. Repeated edits to the same file in the current turn (>= 3)
    edit_counts: dict[str, int] = {}
    for np in turn_edits:
        edit_counts[np] = edit_counts.get(np, 0) + 1
    osc_items = sorted(((cnt, np) for np, cnt in edit_counts.items() if cnt >= 3), key=lambda x: (-x[0], x[1]))
    for cnt, np in osc_items[:3]:
        lines.append(f'- 同区反复改写：{Path(np).name} 本轮已修改 {cnt} 次')

    # 2. Repeated nonzero exit for the same command category in the current turn (>= 2)
    fail_counts: dict[tuple[str, str], int] = {}
    for ev in st.tool_events[st._turn_tool_start:]:
        ex = ev.get('exit')
        if not (isinstance(ex, int) and ex != 0):
            continue
        name = str(ev.get('name') or 'tool').strip()
        brief = re.sub(r'\s+', ' ', str(ev.get('summary') or '').strip())[:36]
        key = (name, brief)
        fail_counts[key] = fail_counts.get(key, 0) + 1
    fail_items = sorted(((cnt, k) for k, cnt in fail_counts.items() if cnt >= 2), key=lambda x: (-x[0], x[1]))
    for cnt, (name, brief) in fail_items[:3]:
        lines.append(f'- 重复失败：{name} ({brief}) 本轮非零退出 {cnt} 次')

    # 3. Overlapping edits across active peer sessions
    cur_file_set = set(turn_edits)
    if cur_file_set and peer_edits:
        cur_basenames: dict[str, str] = {}
        for np in cur_file_set:
            cur_basenames[Path(np).name] = np
        overlap_hits: list[str] = []
        seen_overlap: set[tuple[str, str]] = set()
        for peer_title, p_files in peer_edits:
            if not p_files:
                continue
            title_short = (peer_title or '未命名会话').strip()[:24]
            for pf in sorted(p_files):
                p_norm = _norm_probe_path(pf)
                p_base = Path(p_norm).name
                matched_base = ''
                if p_norm in cur_file_set:
                    matched_base = p_base
                elif p_base in cur_basenames:
                    matched_base = p_base
                if matched_base and (title_short, matched_base) not in seen_overlap:
                    seen_overlap.add((title_short, matched_base))
                    overlap_hits.append(f'- 跨会话重叠编辑：{matched_base} 同时在另一活跃会话「{title_short}」被修改')
                    if len(overlap_hits) >= 3:
                        break
            if len(overlap_hits) >= 3:
                break
        lines.extend(overlap_hits)

    # 4. Recent risk recurrence within 48 hours on the same workspace or overlapping files
    if recent_risks:
        now_ts = time.time()
        cutoff = now_ts - 48 * 3600
        cwd_norm = _norm_probe_path(cwd)
        cur_bases = {Path(p).name for p in cur_file_set}
        matched_risks: list[dict] = []
        for it in recent_risks:
            try:
                ts = float(it.get('ts') or 0.0)
            except (TypeError, ValueError):
                continue
            if ts < cutoff:
                continue
            r_cwd = _norm_probe_path(str(it.get('cwd') or ''))
            r_files = {_norm_probe_path(str(f)) for f in (it.get('files') or ()) if f}
            r_bases = {Path(f).name for f in r_files}
            same_cwd = bool(cwd_norm and r_cwd and r_cwd == cwd_norm)
            file_hit = bool(cur_file_set and (cur_file_set & r_files or cur_bases & r_bases))
            if same_cwd or file_hit:
                matched_risks.append(it)
        if len(matched_risks) >= 2:
            matched_risks.sort(key=lambda x: float(x.get('ts') or 0.0))
            latest_sum = str(matched_risks[-1].get('summary') or '').replace('\n', ' ').strip()[:36]
            lines.append(f'- 近期同类高危复发：当前工作区/相关文件近 48 小时已触发 {len(matched_risks)} 次高危提醒（最近：{latest_sum}）')

    return '\n'.join(lines)


def build_initial_packet(
    st: TailState,
    facts: dict,
    rejected_directions: list[str] | None = None,
    editor_text: str = '',
    active_opinions: list[dict] | None = None,
    recent_discussions: list[dict] | None = None,
    global_probes: str = '',
    runtime_tail: str = '',
    cursor: PacketCursor | None = None,
) -> str:
    early = [f"[旧轮答复] {_clip(a, 240)}" for a in st.assistant_finals[:-2]]
    recent = [f"[主AI回复]\n{a}" for a in st.assistant_finals[-2:]]
    users = [f"[用户原话]\n{u}" for u in st.user_messages]
    rej = rejected_directions[-10:] if rejected_directions else []
    img_desc = '\n'.join(f"- {it['desc']}" for it in st.image_items)
    op_txt = _format_active_opinions(active_opinions)
    disc_txt = _format_discussions(recent_discussions)
    blocks = [
        f"【NORTH_STAR】\n{facts['north_star']}" if facts['north_star'] else '',
        f"【当前屏幕上已有提醒】\n{op_txt}" if op_txt else '',
        f"【用户与另想近期讨论共识】\n{disc_txt}" if disc_txt else '',
        '【会话历史】\n' + '\n\n'.join(users + early + recent),
        f"【附图】\n{img_desc}" if img_desc else '',
        ('【rejected_directions】\n' + '\n'.join(f'- {r}' for r in rej)) if rej else '',
        f"【真实执行与退出码】\n{facts['exec_trace']}",
        f"【只读事实核查提示】\n{facts['claim_checks']}" if facts.get('claim_checks') else '',
        f"【变更 diff】\n{facts['diff']}" if facts['diff'] else '',
        f"【关联原件与符号引用】\n{facts['context_refs']}" if facts['context_refs'] else '',
        f"【当前编辑区】\n{editor_text}" if editor_text else '',
        f"【全局只读轻探针】\n{global_probes}" if global_probes else '',
        runtime_tail if runtime_tail else '',
    ]
    counts = (len(st.user_messages), len(st.assistant_finals), len(st.tool_events), len(st.error_lines), len(st.tool_edit_diffs))
    ctx_hash = _text_sha256(facts.get('context_refs') or '')
    diff_hash = _text_sha256(facts.get('diff') or '')
    if cursor is not None:
        cursor.last_sent_counts = counts
        cursor.last_sent_tool_seq = st._tool_update_seq
        cursor.emitted_para_count = len(st.assistant_stream_paras)
        cursor.sent_image_count = len(st.image_items)
        if recent_discussions is not None:
            cursor.sent_disc_count = len(recent_discussions)
        cursor.last_sent_ctx_hash = ctx_hash
        cursor.last_sent_diff_hash = diff_hash
    else:
        st._last_sent_counts = counts
        st._last_sent_tool_seq = st._tool_update_seq
        st._emitted_para_count = len(st.assistant_stream_paras)
        st._sent_image_count = len(st.image_items)
        if recent_discussions is not None:
            st._sent_disc_count = len(recent_discussions)
        st._last_sent_ctx_hash = ctx_hash
        st._last_sent_diff_hash = diff_hash
    return _clip('\n\n'.join(b for b in blocks if b), 96 * 1024)


def build_delta_packet(
    st: TailState,
    facts: dict,
    new_rejected: list[str] | None = None,
    editor_text: str | None = None,
    active_opinions: list[dict] | None = None,
    new_discussions: list[dict] | None = None,
    global_probes: str = '',
    runtime_tail: str = '',
    force_emit: bool = False,
    turn_boundary: str = '',
    cursor: PacketCursor | None = None,
) -> str:
    if cursor is not None:
        u0, a0, t0, e0, d0 = cursor.last_sent_counts
        e0 = min(e0, len(st.error_lines))
        img0 = cursor.sent_image_count
        para0 = cursor.emitted_para_count
        tseq0 = cursor.last_sent_tool_seq
        ctx_h0 = cursor.last_sent_ctx_hash
        diff_h0 = cursor.last_sent_diff_hash
    else:
        u0, a0, t0, e0, d0 = st._last_sent_counts
        img0 = st._sent_image_count
        para0 = st._emitted_para_count
        tseq0 = st._last_sent_tool_seq
        ctx_h0 = st._last_sent_ctx_hash
        diff_h0 = st._last_sent_diff_hash
    parts: list[str] = []
    has_delta = False
    has_new_reply_or_exec = False
    if len(st.user_messages) > u0:
        parts.append('【新增用户原话】\n' + '\n'.join(st.user_messages[u0:]))
        has_delta = True
    if len(st.image_items) > img0:
        new_imgs = st.image_items[img0:]
        parts.append('【附图】\n' + '\n'.join(f"- {it['desc']}" for it in new_imgs))
        if cursor is not None:
            cursor.sent_image_count = len(st.image_items)
        else:
            st._sent_image_count = len(st.image_items)
        has_delta = True
    if disc_txt := _format_discussions(new_discussions):
        parts.append(f'【新增讨论共识】\n{disc_txt}')
        has_delta = True
    if len(st.assistant_stream_paras) > para0:
        parts.append('【主AI输出中途完整论点】\n' + '\n\n'.join(st.assistant_stream_paras[para0:]))
        if cursor is not None:
            cursor.emitted_para_count = len(st.assistant_stream_paras)
        else:
            st._emitted_para_count = len(st.assistant_stream_paras)
        has_delta = True
        has_new_reply_or_exec = True
    if len(st.assistant_finals) > a0:
        parts.append('【主AI最新回复】\n' + '\n\n'.join(st.assistant_finals[a0:]))
        has_delta = True
        has_new_reply_or_exec = True
    if len(st.tool_events) > t0 or len(st.error_lines) > e0 or st._tool_update_seq > tseq0:
        parts.append(f"【新增执行事实】\n{facts['exec_trace']}")
        has_delta = True
        has_new_reply_or_exec = True
    if has_new_reply_or_exec and facts.get('claim_checks'):
        parts.append(f"【只读事实核查提示】\n{facts['claim_checks']}")
    if len(st.tool_edit_diffs) > d0 and facts['diff']:
        diff_txt = str(facts['diff'])
        diff_hash = _text_sha256(diff_txt)
        if diff_hash != diff_h0:
            parts.append(f"【最新 diff】\n{diff_txt}")
            if cursor is not None:
                cursor.last_sent_diff_hash = diff_hash
            else:
                st._last_sent_diff_hash = diff_hash
            has_delta = True
    if new_rejected:
        parts.append('【rejected_directions】\n' + '\n'.join(f'- {r}' for r in new_rejected[-10:]))
        has_delta = True
    if editor_text is not None:
        parts.append(f"【当前编辑区】\n{editor_text}")
        has_delta = True
    counts = (len(st.user_messages), len(st.assistant_finals), len(st.tool_events), len(st.error_lines), len(st.tool_edit_diffs))
    if cursor is not None:
        cursor.last_sent_counts = counts
        cursor.last_sent_tool_seq = st._tool_update_seq
    else:
        st._last_sent_counts = counts
        st._last_sent_tool_seq = st._tool_update_seq
    if not has_delta and not (force_emit and runtime_tail):
        return ''
    if op_txt := _format_active_opinions(active_opinions):
        parts.insert(0, f'【当前屏幕上已有提醒】\n{op_txt}')
    if turn_boundary:
        parts.insert(0, turn_boundary)
    ctx_txt = str(facts.get('context_refs') or '')
    if ctx_txt:
        ctx_hash = _text_sha256(ctx_txt)
        if ctx_hash != ctx_h0:
            parts.append(f"【关联原件与符号引用】\n{ctx_txt}")
            if cursor is not None:
                cursor.last_sent_ctx_hash = ctx_hash
            else:
                st._last_sent_ctx_hash = ctx_hash
    if global_probes:
        parts.append(f"【全局只读轻探针】\n{global_probes}")
    if runtime_tail:
        parts.append(runtime_tail)
    return '\n\n'.join(parts)
