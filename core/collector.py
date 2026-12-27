"""Four-dimension firsthand fact collector and deterministic packet builder (verbatim passthrough)."""
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time

import agy_native
import surge_models

_SKIP_DIRS = frozenset(('bin', 'obj', '.git', '__pycache__', 'node_modules'))
_CODE_EXTS = frozenset(('.py', '.cs', '.xaml', '.json', '.js', '.ts', '.tsx', '.html', '.css', '.toml', '.md', '.ps1'))
_ABS_WIN_FILE_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^"\'<>|\r\n\t\[\]\(\)`]+?\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css|ps1))(?::(\d+))?(?![A-Za-z0-9_.-])',
    re.I,
)
_BG_HANDOFF_RE = re.compile(r'(?:running as a background task|background task with task id)', re.I)
_BG_TASK_ID_RE = re.compile(r'\btask-\d+\b', re.I)
_RESULT_SIGNAL_RE = re.compile(
    r'(?:Ran\s+\d+\s+tests?|\b\d+\s+(?:passed|failed|skipped|errors?)\b|\b(?:PASSED|FAILED|SKIPPED|all_ok|VERIFIED|degraded|fallback)\b|^\s*OK(?:\s*\(.*\))?\s*$|^\s*STATUS\s*:|警告|跳过|降级)',
    re.I,
)
_SUMMARY_PRIORITY_RE = re.compile(
    r'(?:===\s*[^=\r\n]{1,60}\b(?:RC|EXIT)\s*=\s*-?\d+[^\r\n]*===|'
    r'^\s*(?:EXIT|RC)[A-Za-z0-9_]*\s*=\s*-?\d+\b|'
    r'\[SELF-TEST\s+(?:PASS|FAIL)\]|'
    r'(?:^|\s)(?:VERIFY|WITNESS|核验结论)\s*[:：]|'
    r'\b[A-Z][A-Z0-9_-]{2,}\s*:\s*(?:PASS|FAIL)\b|'
    r'Ran\s+\d+\s+tests?|'
    r'\b\d+\s+(?:passed|failed|skipped|errors?)\b|'
    r'\b(?:degraded|fallback)\b|'
    r'^\s*OK(?:\s*\(.*\))?\s*$)',
    re.I,
)
_STRUCTURED_KV_RE = re.compile(
    r'\b(?:all_ok|strict_ok|js_errors|page_errors|console_errors|real_click_ok|'
    r'button_clickable|clickable|hit_target|diff_ratio|overflow_count|blank_ratio|'
    r'written|skipped|mismatch|verdict|checksum_unchanged|window_visible|ipc_ok)\s*[:=]\s*[^\s,;]+',
    re.I,
)
_VERIFY_JSON_OBJ_RE = re.compile(r'\{[^{}]{2,1200}\}')
_VERIFY_JSON_EXACT_KEYS = frozenset((
    'all_ok', 'strict_ok', 'passed', 'failed', 'verdict',
    'written', 'skipped', 'mismatch', 'hit_target', 'clickable',
))
_VERIFY_JSON_SUFFIXES = (
    '_ok', '_errors', '_count', '_ratio', '_clickable',
    '_visible', '_present', '_unchanged', '_delta',
)
_FAIL_PRIORITY_RE = re.compile(
    r'(?:(?<!\b0\s)\b(?:FAIL|FAILED|MISMATCH)\b(?!\s*[:=]\s*0\b)|'
    r'\b[1-9]\d*\s+(?:failed|errors?)\b|'
    r'\b(?:failed|errors?|js_errors|page_errors|console_errors|overflow_count|mismatch)\s*[:=]\s*[1-9]\d*|'
    r'\b(?:all_ok|strict_ok|real_click_ok|button_clickable|clickable|window_visible)\s*[:=]\s*false\b|'
    r'(?:EXIT|RC)[A-Za-z0-9_]*\s*=\s*-?[1-9]\d*)',
    re.I,
)
_CODE_LINE_NOISE_RE = re.compile(r'(?:^\d+:\s|\b(?:def|if|return|assert|import|class)\b|(?<![A-Za-z0-9_])self\.)')
_ZERO_WARNING_ONLY_RE = re.compile(r'^(?:0\s*个?\s*警告|0\s+warnings?(?:\s*,?\s*0\s+errors?)?)$', re.I)
_DURATION_RE = re.compile(r'Duration:\s*([^\r\n]+)')
_IGNORE_PREFIX = ('# AGENTS.md', '<environment', '<turn_aborted', '<subagent', '<permissions', '<ide_', '<app-context', '<developer', '<skills_instructions', '<system')
_NON_EXEC_TOOL_NAMES = surge_models.READONLY_TOOL_NAMES


def _is_non_exec_output(tool_name: str, out: str) -> bool:
    if (tool_name or '').strip().lower() in _NON_EXEC_TOOL_NAMES:
        return True
    head_lines = (out or '').lstrip().splitlines()[:6]
    return any(surge_models._SHOWING_LINES_RE.match(ln.lstrip()) for ln in head_lines)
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
    st._pending_tool_idxs.clear()
    st._codex_call_idx.clear()
    st._error_epoch += 1
    st._turn_tool_start = len(st.tool_events)
_STACK_FILE_RE = re.compile(r'([A-Za-z0-9_./\\-]+\.(?:py|cs|js|ts|xaml|json))(?::|\s*\(?line\s+)(\d+)', re.I)
_MENTIONED_FILE_RE = re.compile(r'(?<![A-Za-z0-9:/_\\.~-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css))(?![A-Za-z0-9_.-])', re.I)
_EDIT_KEYWORDS = ('edit_file', 'write_file', 'apply_patch', 'patch', 'set-content', 'out-file', 'add-content', 'sed -i', 'tee ')
_TEST_KEYWORDS = (
    'pytest', 'unittest', 'dotnet test', 'npm test', 'vitest', 'jest',
    'cargo test', 'go test', 'pnpm test', 'yarn test', 'test_',
    'run_regression', 'panel.cjs', 'playwright', 'panel.spec', 'ai-task test', '-action check',
    '--self-test', 'ai-witness', 'ai-bench',
    'ai-eval', 'ai-task web', 'paint.cjs', 'choice_probe.cjs', 'batch_matrix',
)
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_REAL_ENTRY_KEYWORDS = (
    'e2e', 'desktop', 'real_entry', 'secondlook.exe', 'secondlook.v2.exe',
    '--self-test', 'panel.cjs', 'playwright', 'panel.spec', 'run_regression',
    '-action check', '-action ship',
)
_META_TOOL_NAMES = frozenset(('exit_plan_mode', 'enter_plan_mode', 'update_focus', 'update_steps', 'ask_question', 'send_message', 'manage_task', 'manage_subagents'))
_NON_CODE_ASSET_EXTS = frozenset(('.txt', '.csv', '.log', '.png', '.jpg', '.jpeg', '.webp', '.svg'))
_PURE_DOC_EXTS = frozenset(('.md', '.markdown', '.rst', '.adoc', '.docx', '.pdf'))
_CONTRACT_RULE_DOC_BASENAMES = frozenset((
    'contract.md', 'agents.md', 'claude.md', 'gemini.md',
    'skill.md', 'north_star.md', 'prompt.md', 'system_prompt.md',
))
_CONTRACT_RULE_DOC_PATH_PARTS = (
    '/.gemini/config/rules/', '/.agents/skills/', '/.gemini/config/skills/',
    '/rules/', '/prompts/', '/agents/',
)
_DOC_LOG_BASENAMES = frozenset(('handoff.md', 'report.md', 'readme.md', 'changelog.md', 'falsified_routes.md', 'blind_review_pack.md', 'blind_review_result.md'))
_SCRATCH_PATH_PARTS = ('/.gemini/antigravity/brain/', '/scratch/', '/reports/')


def _format_tool_summary(name: str, raw_args: object, args_str: str) -> str:
    if (name or '').strip().lower() == 'exit_plan_mode' and isinstance(raw_args, dict) and raw_args.get('plan'):
        return str(raw_args.get('plan') or '').strip()
    return (args_str or '').strip()


def _extract_edit_target_path(raw_args: object, args_str: str) -> str:
    if isinstance(raw_args, dict):
        for k in ('Path', 'path', 'TargetFile', 'file_path', 'target_file'):
            val = raw_args.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    m = _ABS_WIN_FILE_RE.search(args_str or '')
    if m:
        return m.group(1)
    m2 = _MENTIONED_FILE_RE.search(args_str or '')
    if m2:
        return m2.group(1)
    return ''


def _is_code_edit_event(name: str, raw_args: object, args_str: str) -> bool:
    n_low = (name or '').strip().lower()
    if n_low in _NON_EXEC_TOOL_NAMES or n_low in _META_TOOL_NAMES:
        return False
    if not any(k in (n_low + ' ' + (args_str or '').lower()) for k in _EDIT_KEYWORDS):
        return False
    raw_p = _extract_edit_target_path(raw_args, args_str)
    if raw_p:
        p_norm = raw_p.replace('\\', '/').lower()
        if any(seg in p_norm for seg in _SCRATCH_PATH_PARTS):
            return False
        base = p_norm.rsplit('/', 1)[-1]
        if base in _DOC_LOG_BASENAMES:
            return False
        if Path(base).suffix.lower() in _NON_CODE_ASSET_EXTS:
            return False
        if Path(base).suffix.lower() in _PURE_DOC_EXTS:
            if base in _CONTRACT_RULE_DOC_BASENAMES or any(seg in p_norm for seg in _CONTRACT_RULE_DOC_PATH_PARTS):
                return True
            return False
    return True
_IDENT_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]{5,})\b')
_DEF_RE = re.compile(r'\b(?:def|class|func|public|private|internal|protected|const|let|var)\s+(?:[A-Za-z0-9_<>\[\],?]+\s+)?([A-Za-z_][A-Za-z0-9_]{5,})')
_CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


_WS_RUN_RE = re.compile(r'\s+')
_PARA_SPLIT_RE = re.compile(r'\n{2,}')
_AGY_USER_REQ_RE = re.compile(r'<USER_REQUEST>(.*?)</USER_REQUEST>', re.S)
_CTX_LABEL_PREFIX_RE = re.compile(r'^(?:引用原件|点名原件|符号|绝对原件)\s+')
_LINE_RANGE_SUFFIX_RE = re.compile(r':\d+(?:-\d+)?$')
_DIFF_GIT_SPLIT_RE = re.compile(r'(?m)(?=^diff --git )')
_DIFF_DASH_SPLIT_RE = re.compile(r'(?m)(?=^--- )')


@dataclass(frozen=True, slots=True)
class EditorSnapshot:
    platform: str
    hwnd: int
    title: str
    text: str
    ime_composing: bool = False
    codex_profile: str | None = None


@dataclass(slots=True)
class TailState:
    offset: int = 0
    user_messages: list[str] = field(default_factory=list)
    assistant_finals: list[str] = field(default_factory=list)
    assistant_stream_paras: list[str] = field(default_factory=list)
    turn_id: str = 'turn-0'
    tool_events: list[dict] = field(default_factory=list)
    error_lines: list[str] = field(default_factory=list)
    tool_edit_diffs: list[str] = field(default_factory=list)
    track_edit_diffs: bool = False
    last_edit_idx: int = -1
    last_test_idx: int = -1
    active_bg_tasks: set[str] = field(default_factory=set)
    only_isolated_unit: bool = True
    seen_real_entry: bool = False
    image_items: list[dict] = field(default_factory=list)
    in_progress: bool = False
    compaction_count: int = 0
    _pending_tool_idxs: list[int] = field(default_factory=list)
    _codex_call_idx: dict[str, int] = field(default_factory=dict)
    _tool_update_seq: int = 0
    _error_epoch: int = 0
    _dirty_fail_tool_idxs: list[int] = field(default_factory=list)
    _turn_tool_start: int = 0
    _last_agy_step_index: int | None = None
    rollback_epoch: int = 0


def _text_sha256(text: str) -> str:
    if not text:
        return ''
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _format_discussions(messages: list[dict] | None) -> str:
    if not messages:
        return ''
    lines = []
    for m in messages:
        role = '用户' if m.get('role') == 'user' else '另想'
        content = str(m.get('content') or '').strip()
        if content:
            lines.append(f'[{role}] {content}')
    return '\n'.join(lines)


def _append_image(st: TailState, item: dict) -> None:
    st.image_items.append(item)


def _extract_codex_image(part: dict) -> dict | None:
    raw = str(part.get('image_url') or part.get('path') or part.get('url') or '').strip()
    if not raw:
        return None
    if raw.startswith('data:image/'):
        header = raw.split(',', 1)[0]
        mime = header[5:].split(';', 1)[0] or 'image/png'
        return {'kind': 'marker', 'mime': mime}
    if not raw.startswith(('http://', 'https://')):
        ext = Path(raw.replace('\\', '/')).suffix.lower().lstrip('.')
        mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'image/png')
        return {'kind': 'marker', 'mime': mime}
    return {'kind': 'marker', 'mime': 'image/png'}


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
            if not mime:
                ext = Path(uri.replace('\\', '/')).suffix.lower().lstrip('.')
                mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext, 'image/png')
            found.append({'kind': 'marker', 'mime': mime})
    return found


def _extract_codex_output_text(raw_out: object) -> str:
    if isinstance(raw_out, list):
        parts = []
        for item in raw_out:
            if isinstance(item, dict) and 'text' in item:
                parts.append(str(item.get('text') or ''))
        return '\n'.join(parts)
    return str(raw_out or '')


def _is_verify_json_key(key: str) -> bool:
    lk = (key or '').strip().lower()
    if not lk:
        return False
    return lk in _VERIFY_JSON_EXACT_KEYS or lk.endswith(_VERIFY_JSON_SUFFIXES)


def _format_tail_verify_json(txt: str) -> str:
    tail = txt[-3000:]
    for m in reversed(list(_VERIFY_JSON_OBJ_RE.finditer(tail))):
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        matched = [k for k in obj.keys() if _is_verify_json_key(str(k))]
        if not matched:
            continue
        parts: list[str] = []
        for k in sorted(matched, key=lambda x: str(x).lower()):
            v = obj[k]
            if isinstance(v, bool):
                parts.append(f'{k}={str(v).lower()}')
            elif isinstance(v, (int, float)) or (isinstance(v, str) and len(v) <= 48):
                parts.append(f'{k}={v}')
        if parts:
            s = ', '.join(parts)
            return (s[:197] + '…') if len(s) > 200 else s
    return ''


def _summarize_tool_output(tool_name: str, out: str, code: int | None) -> str:
    if (tool_name or '').strip().lower() in _NON_EXEC_TOOL_NAMES:
        txt = out or ''
        if m := surge_models._SHOWING_LINES_RE.search(txt):
            res = f'lines {m.group(1)}-{m.group(2)}/{m.group(3)}'
            if 'truncated' in txt.lower():
                res += ' (truncated)'
            return res
        return ''
    txt = out or ''
    if m := surge_models._SHOWING_LINES_RE.search(txt):
        res = f'lines {m.group(1)}-{m.group(2)}/{m.group(3)}'
        if 'truncated' in txt.lower():
            res += ' (truncated)'
        return res

    # 1. Tail-first structured JSON verification object (avoids blind js_errors suppression)
    json_summary = _format_tail_verify_json(txt)
    if json_summary:
        return json_summary

    # 2. Tail-first plain summary lines: preserve failure/non-zero lines first, then latest summary/kv lines (max 2)
    tail_lines = txt[-3000:].splitlines()
    fail_hits: list[tuple[int, str]] = []
    pri_hits: list[tuple[int, str]] = []
    kv_hits: list[tuple[int, str]] = []
    for idx in range(len(tail_lines) - 1, -1, -1):
        ln = _WS_RUN_RE.sub(' ', tail_lines[idx].strip())
        if not ln:
            continue
        if ln.startswith(('Created At:', 'Completed At:', 'Command exited with code', 'Command output:')):
            continue
        if 'Traceback' in ln or _STACK_FILE_RE.search(ln) or _CODE_LINE_NOISE_RE.search(ln):
            continue
        if _ZERO_WARNING_ONLY_RE.match(ln):
            continue
        short = ln[:120]
        is_summary = bool(_SUMMARY_PRIORITY_RE.search(ln))
        is_kv = bool(_STRUCTURED_KV_RE.search(ln))
        if not (is_summary or is_kv):
            continue
        if _FAIL_PRIORITY_RE.search(ln):
            if not any(s == short for _, s in fail_hits):
                fail_hits.append((idx, short))
        elif is_summary:
            if not any(s == short for _, s in pri_hits):
                pri_hits.append((idx, short))
        else:
            if not any(s == short for _, s in kv_hits):
                kv_hits.append((idx, short))
    chosen: list[tuple[int, str]] = []
    for pool in (fail_hits, pri_hits, kv_hits):
        for item in pool:
            if len(chosen) >= 2:
                break
            if not any(s == item[1] for _, s in chosen):
                chosen.append(item)
        if len(chosen) >= 2:
            break
    if chosen:
        chosen.sort(key=lambda x: x[0])
        return ' ; '.join(s for _, s in chosen)[:220]

    # 3. Fallback to legacy forward scan (still skipping source noise & 0-warning lines)
    picked: list[str] = []
    for raw_ln in txt.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(('Created At:', 'Completed At:', 'Command exited with code', 'Command output:')):
            continue
        if 'Traceback' in ln or _STACK_FILE_RE.search(ln) or _CODE_LINE_NOISE_RE.search(ln):
            continue
        if _ZERO_WARNING_ONLY_RE.match(ln):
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


_SUBAGENT_SIGNAL_RE = re.compile(
    r'(?:VERDICT\s*:\s*(?:FAIL|PASS)|FAIL(?:ED)?|\[?BLOCKER\]?|阻断|失败|报错|异常|'
    r'Traceback|Error:|Exception:|exit(?:_code|\s+code)?\s*[:=]?\s*-?[1-9]\d*|'
    r'未验证|漏掉|遗漏|越界|WARNING|CAUTION)',
    re.I,
)
_SUBAGENT_HARD_FAIL_RE = re.compile(
    r'(?:VERDICT\s*:\s*FAIL|Traceback \(most recent call last\)|'
    r'exit(?:_code|\s+code)?\s*[:=]?\s*-?[1-9]\d*|\b[1-9]\d*\s+failed\b)',
    re.I,
)
_SUBAGENT_BLOCKER_RE = re.compile(r'(\[?BLOCKER\]?|阻断)', re.I)
_SUBAGENT_NEG_PREFIX_RE = re.compile(r'(?:无|零|未见|未发现|没有|不含|不存在|并非|不是|已清零|0\s*个?|no\s+|zero\s+|without\s+)$', re.I)
_SUBAGENT_NEG_SUFFIX_RE = re.compile(r'^\s*(?:[:=是为]\s*(?:0|none|null|false)\b|已修复|已清零|已解决|已解除|清零)', re.I)


def _has_subagent_fail_signal(text: str) -> bool:
    """Detect unambiguous failure/blocker statements while excluding negated phrasing."""
    if not text:
        return False
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if _SUBAGENT_HARD_FAIL_RE.search(ln):
            return True
        for m in _SUBAGENT_BLOCKER_RE.finditer(ln):
            prefix = ln[max(0, m.start() - 12):m.start()]
            suffix = ln[m.end():m.end() + 14]
            if _SUBAGENT_NEG_PREFIX_RE.search(prefix) or _SUBAGENT_NEG_SUFFIX_RE.search(suffix):
                continue
            return True
    return False


def _summarize_subagent_message(body: str) -> tuple[str, bool]:
    """Keep lead line plus highest-signal lines (verdict/blocker/error) without fabricating exit codes."""
    lines = [ln.strip() for ln in (body or '').splitlines() if ln.strip()]
    if not lines:
        return '', False
    picked: list[str] = []
    seen: set[str] = set()

    def _add(ln: str) -> None:
        c = ' '.join(ln.split())
        if c and c not in seen:
            seen.add(c)
            picked.append(c)

    _add(lines[0])
    for ln in lines[1:]:
        if _SUBAGENT_SIGNAL_RE.search(ln):
            _add(ln)
    if len(picked) == 1 and len(lines) > 1:
        _add(lines[-1])
    return ' | '.join(picked), _has_subagent_fail_signal(body or '')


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
    m = surge_models._SYS_MSG_HEADER_RE.search(content)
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
            st.active_bg_tasks.add(task_tag)
            st.tool_events.append({
                'name': 'background_task',
                'summary': f'{task_tag} running: ' + first_line[:140],
                'exit': None,
                'result': 'still_running',
            })
            st.in_progress = True
            return
        st.active_bg_tasks.discard(task_tag)
        for k in [x for x in list(st.active_bg_tasks) if x.startswith('ev-')]:
            st.active_bg_tasks.discard(k)
        em = surge_models._EXIT_RE.search(body)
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
            st.error_lines.extend(body.splitlines())
        if code == 0 and any(k in body.lower() for k in _TEST_KEYWORDS):
            st.last_test_idx = len(st.tool_events) - 1
    elif priority == 'MESSAGE_PRIORITY_HIGH':
        res_summary, has_fail_sig = _summarize_subagent_message(body)
        ev = {
            'name': 'subagent_message',
            'summary': f'{sender}: {first_line}',
            'exit': None,
            'result': res_summary,
        }
        if has_fail_sig:
            ev['text_fail_flag'] = True
        st.tool_events.append(ev)
        st.in_progress = True


_HIGH_RISK_TOOL_NAME_RE = re.compile(r'(?:publish|deploy|delete|kill|send_mail|push)', re.I)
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
        and bool(_HIGH_RISK_TOOL_NAME_RE.search(lname) or surge_models.is_high_risk_text(full_target))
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
        st.assistant_stream_paras.clear()
        _clear_turn_errors(st)
        st.in_progress = True
    elif rtype == 'event_msg' and pl.get('type') == 'task_complete':
        st.turn_id = str(pl.get('turn_id') or st.turn_id)
        st.in_progress = False
    elif rtype == 'compacted':
        st.compaction_count += 1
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
                u_body = body.split('<oai-mem-citation>')[0].strip()
                st.user_messages.append(u_body)
                st.assistant_stream_paras.clear()
                _clear_turn_errors(st)
                st.in_progress = True
            elif role == 'assistant' and pl.get('phase') == 'final_answer':
                st.assistant_finals.append(body)
                st.in_progress = False
            elif role == 'assistant':
                for para in [p.strip() for p in _PARA_SPLIT_RE.split(body) if len(p.strip()) >= 24]:
                    if para not in st.assistant_stream_paras:
                        st.assistant_stream_paras.append(para)
        elif ptype in ('function_call', 'custom_tool_call', 'local_shell_call'):
            name = str(pl.get('name') or ptype)
            raw_args = pl.get('arguments') or pl.get('input') or ''
            args = json.dumps(raw_args, ensure_ascii=False) if isinstance(raw_args, (dict, list)) else str(raw_args)
            target, is_high_risk = _inspect_tool_target(name, raw_args, args)
            call_id = str(pl.get('call_id') or '')
            idx = len(st.tool_events)
            ev = {'name': name, 'summary': _format_tool_summary(name, raw_args, args), 'exit': None}
            if target:
                ev['target'] = target
            if is_high_risk:
                ev['high_risk'] = True
            st.tool_events.append(ev)
            st._pending_tool_idxs.append(idx)
            if call_id:
                st._codex_call_idx[call_id] = idx
            st.in_progress = True
            n_low = name.strip().lower()
            if n_low not in _NON_EXEC_TOOL_NAMES and n_low not in _META_TOOL_NAMES:
                low = (n_low + ' ' + args).lower()
                if any(k in low for k in _EDIT_KEYWORDS):
                    if _is_code_edit_event(name, raw_args, args):
                        st.last_edit_idx = idx
                    if st.track_edit_diffs:
                        st.tool_edit_diffs.append(args)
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
            elif not call_id and st._pending_tool_idxs:
                target_idx = st._pending_tool_idxs.pop(0)
            elif not call_id and st.tool_events and st.tool_events[-1].get('exit') is None:
                target_idx = len(st.tool_events) - 1
            ev_name = st.tool_events[target_idx]['name'] if (target_idx is not None and 0 <= target_idx < len(st.tool_events)) else ''
            non_exec = _is_non_exec_output(ev_name, out)
            if not non_exec:
                m = surge_models._EXIT_RE.search(out)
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
                st.error_lines.extend(out.splitlines())


def _pop_agy_pending(st: TailState, has_int_ec: bool, content: str) -> int | None:
    """Pop matching pending AGY tool index, resyncing forward on missing result rows."""
    if not st._pending_tool_idxs:
        return None
    non_exec_or_meta = _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
    head_idx = st._pending_tool_idxs[0]
    head_name = (st.tool_events[head_idx]['name'] if 0 <= head_idx < len(st.tool_events) else '').strip().lower()
    head_lines = (content or '').lstrip().splitlines()[:6]
    is_showing_lines = any(surge_models._SHOWING_LINES_RE.match(ln.lstrip()) for ln in head_lines)
    if has_int_ec and head_name in non_exec_or_meta:
        for pos, cand_idx in enumerate(st._pending_tool_idxs):
            cand_name = (st.tool_events[cand_idx]['name'] if 0 <= cand_idx < len(st.tool_events) else '').strip().lower()
            if cand_name not in non_exec_or_meta:
                del st._pending_tool_idxs[:pos]
                return st._pending_tool_idxs.pop(0)
    elif is_showing_lines and head_name not in _NON_EXEC_TOOL_NAMES:
        for pos, cand_idx in enumerate(st._pending_tool_idxs):
            cand_name = (st.tool_events[cand_idx]['name'] if 0 <= cand_idx < len(st.tool_events) else '').strip().lower()
            if cand_name in _NON_EXEC_TOOL_NAMES:
                del st._pending_tool_idxs[:pos]
                return st._pending_tool_idxs.pop(0)
    return st._pending_tool_idxs.pop(0)


def _parse_agy_row(row: dict, st: TailState) -> None:
    for img in _extract_agy_images(row):
        _append_image(st, img)
    pair = (row.get('source'), row.get('type'))
    content = str(row.get('content') or '')
    if row.get('type') == 'USER_INPUT':
        if str(row.get('status') or '').upper() == 'CANCELED':
            return
        m = _AGY_USER_REQ_RE.search(content)
        u_body = m.group(1).strip() if (m and m.group(1).strip()) else content.strip()
        st.user_messages.append(u_body)
        st.turn_id = f'agy-{len(st.user_messages)}'
        st.assistant_stream_paras.clear()
        _clear_turn_errors(st)
        st.in_progress = True
    elif pair == ('MODEL', 'PLANNER_RESPONSE'):
        tcs = row.get('tool_calls') or []
        if tcs or row.get('status') == 'DONE':
            st._pending_tool_idxs.clear()
        for tc in tcs:
            name = str(tc.get('name') or 'tool')
            raw_args = tc.get('arguments') or tc.get('args') or {}
            args = json.dumps(raw_args, ensure_ascii=False)
            target, is_high_risk = _inspect_tool_target(name, raw_args, args)
            idx = len(st.tool_events)
            ev = {'name': name, 'summary': _format_tool_summary(name, raw_args, args), 'exit': None}
            if target:
                ev['target'] = target
            if is_high_risk:
                ev['high_risk'] = True
            st.tool_events.append(ev)
            st._pending_tool_idxs.append(idx)
            st.in_progress = True
            n_low = name.strip().lower()
            if n_low not in _NON_EXEC_TOOL_NAMES and n_low not in _META_TOOL_NAMES:
                low = (n_low + ' ' + args).lower()
                if any(k in low for k in _EDIT_KEYWORDS):
                    if _is_code_edit_event(name, raw_args, args):
                        st.last_edit_idx = idx
                    if st.track_edit_diffs:
                        st.tool_edit_diffs.append(args)
                if any(k in low for k in _TEST_KEYWORDS):
                    st.last_test_idx = idx
                if any(k in low for k in _REAL_ENTRY_KEYWORDS):
                    st.seen_real_entry = True; st.only_isolated_unit = False
        if content.strip():
            if not tcs and row.get('status') == 'DONE':
                st.assistant_finals.append(content.strip())
                st.in_progress = False
                for k in [x for x in list(st.active_bg_tasks) if x.startswith('ev-')]:
                    st.active_bg_tasks.discard(k)
            else:
                min_len = 16 if tcs else 24
                for para in [p.strip() for p in _PARA_SPLIT_RE.split(content.strip()) if len(p.strip()) >= min_len]:
                    if para not in st.assistant_stream_paras:
                        st.assistant_stream_paras.append(para)
    elif row.get('type') == 'CHECKPOINT':
        st.compaction_count += 1
    elif row.get('type') == 'GENERIC':
        raw_ec = row.get('exit_code')
        has_int_ec = isinstance(raw_ec, int) and not isinstance(raw_ec, bool)
        if row.get('status') == 'RUNNING' and not has_int_ec:
            if _BG_HANDOFF_RE.search(content):
                target_idx = _pop_agy_pending(st, False, content)
                if target_idx is not None and 0 <= target_idx < len(st.tool_events):
                    ev = st.tool_events[target_idx]
                    m_tid = _BG_TASK_ID_RE.search(content)
                    bg_key = m_tid.group(0).lower() if m_tid else f'ev-{target_idx}'
                    ev['_bg_task_id'] = bg_key
                    st.active_bg_tasks.add(bg_key)
                    if not ev.get('result'):
                        ev['result'] = 'background_running'
                        st._tool_update_seq += 1
            return
        target_idx: int | None = None
        if st._pending_tool_idxs:
            target_idx = _pop_agy_pending(st, has_int_ec, content)
        elif st.tool_events and st.tool_events[-1].get('exit') is None:
            cand_ev = st.tool_events[-1]
            cand_non_exec = _is_non_exec_output(cand_ev['name'], content)
            if has_int_ec or (not cand_non_exec and surge_models._EXIT_RE.search(content)):
                target_idx = len(st.tool_events) - 1
        ev_name = st.tool_events[target_idx]['name'] if (target_idx is not None and 0 <= target_idx < len(st.tool_events)) else ''
        non_exec = _is_non_exec_output(ev_name, content)
        if has_int_ec:
            code: int | None = raw_ec
        elif not non_exec:
            m = surge_models._EXIT_RE.search(content)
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
                if ev.get('_bg_task_id'):
                    st.active_bg_tasks.discard(str(ev['_bg_task_id']))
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
            st.error_lines.extend(content.splitlines())
            if err_text and err_text not in content:
                st.error_lines.append(err_text)
    elif row.get('type') == 'SYSTEM_MESSAGE':
        _parse_agy_system_message(row, st)


def _reset_tail_state(st: TailState) -> None:
    """Clear parsed conversation state on rollback/rewrite while keeping track_edit_diffs and rollback_epoch."""
    st.offset = 0
    st.user_messages.clear()
    st.assistant_finals.clear()
    st.assistant_stream_paras.clear()
    st.turn_id = 'turn-0'
    st.tool_events.clear()
    st.error_lines.clear()
    st.tool_edit_diffs.clear()
    st.last_edit_idx = -1
    st.last_test_idx = -1
    st.active_bg_tasks.clear()
    st.only_isolated_unit = True
    st.seen_real_entry = False
    st.image_items.clear()
    st.in_progress = False
    st.compaction_count = 0
    st._pending_tool_idxs.clear()
    st._codex_call_idx.clear()
    st._tool_update_seq = 0
    st._error_epoch = 0
    st._dirty_fail_tool_idxs.clear()
    st._turn_tool_start = 0
    st._last_agy_step_index = None


def _parse_complete_rows(complete: bytes) -> list[dict]:
    rows: list[dict] = []
    for raw in complete.splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode('utf-8', errors='replace'))
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _agy_delta_has_rollback(delta_rows: list[dict], last_step: int | None) -> bool:
    cur = last_step
    for row in delta_rows:
        si = row.get('step_index')
        if isinstance(si, int) and not isinstance(si, bool):
            if cur is not None and si <= cur:
                return True
            cur = si
    return False


def _last_int_step(rows: list[dict], fallback: int | None = None) -> int | None:
    cur = fallback
    for row in rows:
        si = row.get('step_index')
        if isinstance(si, int) and not isinstance(si, bool):
            cur = si
    return cur


def tail_session(provider: str, path: Path | str, st: TailState) -> TailState:
    p = Path(path)
    if not p.is_file():
        return st
    try:
        file_size = p.stat().st_size
    except OSError:
        return st
    codex = provider == 'Codex'
    parse_row = _parse_codex_row if codex else _parse_agy_row

    def _replay_full(end_bytes: int | None, *, bump_epoch: bool) -> TailState:
        with p.open('rb') as f:
            raw_all = f.read() if end_bytes is None else f.read(end_bytes)
        last_nl_all = raw_all.rfind(b'\n')
        if last_nl_all < 0:
            _reset_tail_state(st)
            if bump_epoch:
                st.rollback_epoch += 1
            return st
        complete_all = raw_all[: last_nl_all + 1]
        all_rows = _parse_complete_rows(complete_all)
        if not codex:
            all_rows, _ = agy_native.prune_agy_rollback_rows(all_rows)
        _reset_tail_state(st)
        if bump_epoch:
            st.rollback_epoch += 1
        st.offset = len(complete_all)
        for row in all_rows:
            parse_row(row, st)
        if not codex:
            st._last_agy_step_index = _last_int_step(all_rows, None)
        return st

    if file_size < st.offset:
        return _replay_full(None, bump_epoch=True)

    prev_offset = st.offset
    with p.open('rb') as f:
        f.seek(prev_offset)
        chunk = f.read()
    last_nl = chunk.rfind(b'\n')
    if last_nl < 0:
        return st
    complete = chunk[: last_nl + 1]
    delta_rows = _parse_complete_rows(complete)

    if not codex and _agy_delta_has_rollback(delta_rows, st._last_agy_step_index):
        if prev_offset > 0:
            return _replay_full(prev_offset + len(complete), bump_epoch=True)
        pruned_rows, _ = agy_native.prune_agy_rollback_rows(delta_rows)
        st.offset = len(complete)
        for row in pruned_rows:
            parse_row(row, st)
        st._last_agy_step_index = _last_int_step(pruned_rows, None)
        return st

    st.offset = prev_offset + len(complete)
    for row in delta_rows:
        parse_row(row, st)
    if not codex:
        st._last_agy_step_index = _last_int_step(delta_rows, st._last_agy_step_index)
    return st


def collect_turn_touched_paths(st: TailState, extra_text: str = '') -> set[Path]:
    """Collect resolved local paths touched in the current turn."""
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
            try:
                cand = Path(raw_p).resolve()
            except OSError:
                continue
            norm = cand.as_posix().lower()
            if norm not in seen_norm:
                seen_norm.add(norm)
                touched.add(cand)
    return touched


# Match absolute paths first so their suffix never becomes a second, relative reference.


def collect_facts(
    repo_root: str | Path | None, st: TailState, snap: EditorSnapshot | None = None,
) -> dict:
    repo = Path(repo_root).resolve() if repo_root else None
    ns_text = (repo / 'NORTH_STAR.md').read_text(encoding='utf-8', errors='replace') if repo and (repo / 'NORTH_STAR.md').is_file() else ''
    if repo and _doc_root_has_project_memory(repo):
        doc_root = repo
    else:
        extra_parts = [
            st.user_messages[-1] if st.user_messages else '',
            st.assistant_finals[-1] if st.assistant_finals else '',
            snap.text if snap else '',
        ]
        extra_parts.extend(str(e.get('summary') or '') for e in st.tool_events)
        extra = '\n'.join(p for p in extra_parts if p)
        touched_paths = collect_turn_touched_paths(st, extra)
        doc_root = _resolve_project_doc_root(repo, touched_paths=touched_paths)
    project_memory = extract_project_decision_memory(doc_root) if doc_root is not None else ''
    return dict(
        north_star=ns_text, project_memory=project_memory, _project_doc_root=doc_root,
    )


def _norm_probe_path(path_str: str) -> str:
    return (path_str or '').replace('\\', '/').strip().lower()


def _extract_turn_edited_files(st: TailState) -> list[str]:
    """Extract normalized edited file paths from current-turn tool events."""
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
            np = _norm_probe_path(raw_p)
            if np and np not in seen_ev:
                seen_ev.add(np)
                abs_norms.append(np)
        for m in _MENTIONED_FILE_RE.finditer(summary):
            raw_p = m.group(1)
            np = _norm_probe_path(raw_p)
            if not np or np in seen_ev:
                continue
            if any(ap == np or ap.endswith('/' + np) for ap in abs_norms):
                continue
            seen_ev.add(np)
        edited.extend(sorted(seen_ev))
    return edited


_SUBAGENT_CONFIG_EXTS = frozenset(('.json', '.toml', '.yaml', '.yml', '.ini', '.conf', '.cfg'))
_SUBAGENT_WRITE_PATH_RE = re.compile(
    r'(?:(?:^|[|;&\r\n]\s*)\b(?:Set-Content|Out-File|Add-Content)\b\s+(?:-(?:Path|LiteralPath|FilePath)\s+)?["\']?([^\s"\'|;&>]+\.(?:py|cs|js|ts|tsx|jsx|json|toml|ya?ml|ini|cfg|conf|md|html|css|ps1|svg))|'
    r'(?:\bopen\s*\(\s*r?["\']([^"\']+)["\']\s*,\s*["\'][wa][^"\']*["\'])|'
    r'["\']([^"\']+\.(?:py|cs|js|ts|tsx|jsx|json|toml|ya?ml|ini|cfg|conf|md|html|css|ps1|svg))["\']\s*\)\.write_(?:text|bytes)\s*\(|'
    r'(?<![-=])>{1,2}\s*["\']?([^\s"\'|;&]+?\.(?:py|cs|js|ts|tsx|jsx|json|toml|ya?ml|ini|cfg|conf|md|html|css|ps1|svg)))',
    re.I,
)
_SUBAGENT_ERR_SKIP_RE = re.compile(
    r'^(?:Log\s*:\s*file:///|Created At:|Completed At:|Command exited with code|Command output:|file:///|[A-Za-z]:[\\/][^\s]+$|\.{3}$|[-=*]{3,}$)',
    re.I,
)
_SUBAGENT_DISCOVER_INTERVAL_S = 3.0


@dataclass(slots=True)
class SubagentRecord:
    id: str
    role: str
    provider: str
    path: Path
    depth: int = 1
    status: str = ''
    tail: TailState = field(default_factory=lambda: TailState(track_edit_diffs=True))
    last_stat: tuple[int, int] | None = None
    last_card_hash: str = ''
    sent_card_hash: str = ''
    key_change_notes: list[str] = field(default_factory=list)
    seen_edit_count: int = 0
    seen_pass_test_count: int = 0
    seen_fail_count: int = 0
    last_fail_idx: int = -1
    last_pass_test_idx: int = -1
    last_active_at: float = 0.0


@dataclass(slots=True)
class SubagentPollDelta:
    changed_children: int = 0
    meaningful_change: bool = False
    urgent_change: bool = False
    new_board_lines: int = 0
    urgent_board: bool = False


@dataclass(slots=True)
class SubagentTracker:
    root_cid: str = ''
    provider: str = ''
    children: dict[str, SubagentRecord] = field(default_factory=dict)
    plan_text: str = ''
    plan_sent: bool = False
    board_path: Path | None = None
    board_offset: int = 0
    pending_board_lines: list[str] = field(default_factory=list)
    last_discover_at: float = 0.0
    last_sent_summary_hash: str = ''


def _clean_filename_token(raw: str) -> str:
    s = (raw or '').strip()
    s = s.replace('\\\\', '/').replace('\\', '/')
    # Unwrap JSON/shell quotes left in truncated tool summaries
    s = s.strip('"\'` ,;)]}')
    if not s or '://' in s:
        return ''
    name = s.rsplit('/', 1)[-1].strip('"\'` ,;)]}')
    if not name or name in ('.', '..'):
        return ''
    return name


def _is_test_or_config_path(raw_path: str) -> bool:
    clean = (raw_path or '').strip().replace('\\\\', '/').replace('\\', '/').strip('"\'`')
    if not clean:
        return False
    low = clean.lower()
    base = low.rsplit('/', 1)[-1]
    if base.startswith('test_') or '_test.' in base or '.test.' in base or '.spec.' in base or '/tests/' in low:
        return True
    return Path(base).suffix.lower() in _SUBAGENT_CONFIG_EXTS


def _extract_edit_snippet_from_diff(raw_diff: str) -> str:
    if not raw_diff:
        return ''
    txt = raw_diff.strip()
    if txt.startswith('{'):
        try:
            obj = json.loads(txt)
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            path_val = str(obj.get('Path') or obj.get('path') or obj.get('TargetFile') or '')
            if not path_val:
                patch_txt = str(obj.get('patch') or obj.get('input') or '')
                return _extract_edit_snippet_from_diff(patch_txt) if patch_txt else ''
            if not _is_test_or_config_path(path_val):
                return ''
            fname = _clean_filename_token(path_val)
            if not fname:
                return ''
            old_s = new_s = ''
            edits = obj.get('Edits')
            if isinstance(edits, list) and edits and isinstance(edits[0], dict):
                old_s, new_s = str(edits[0].get('Target') or ''), str(edits[0].get('Replacement') or '')
            elif 'Target' in obj or 'Replacement' in obj:
                old_s, new_s = str(obj.get('Target') or ''), str(obj.get('Replacement') or '')
            elif 'Content' in obj or 'content' in obj:
                body = ' '.join(str(obj.get('Content') or obj.get('content') or '').split())
                return f'{fname} (+{body})' if body else ''
            old_line, new_line = ' '.join(old_s.split()), ' '.join(new_s.split())
            return f'{fname} (-{old_line} -> +{new_line})' if (old_line or new_line) else ''
    cur_file = old_ln = new_ln = ''
    for ln in txt.splitlines():
        if ln.startswith('*** ') and 'File:' in ln:
            cand = ln.split('File:', 1)[1].strip()
            cur_file = _clean_filename_token(cand) if _is_test_or_config_path(cand) else ''
            old_ln = new_ln = ''
        elif cur_file and ln.startswith('-') and not ln.startswith('---') and not old_ln:
            old_ln = ' '.join(ln[1:].split())
        elif cur_file and ln.startswith('+') and not ln.startswith('+++') and not new_ln:
            new_ln = ' '.join(ln[1:].split())
            if old_ln or new_ln:
                return f'{cur_file} (-{old_ln} -> +{new_ln})'
    return f'{cur_file} (-{old_ln} -> +{new_ln})' if (cur_file and (old_ln or new_ln)) else ''


def _extract_subagent_edited_files(st: TailState) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()

    def _add(raw_p: str) -> None:
        base = _clean_filename_token(raw_p)
        if base and base not in seen:
            seen.add(base)
            files.append(base)

    for ev in st.tool_events:
        n_low = str(ev.get('name') or '').strip().lower()
        if n_low in _NON_EXEC_TOOL_NAMES or n_low in _META_TOOL_NAMES:
            continue
        tgt = str(ev.get('target') or '')
        if n_low in ('edit_file', 'write_file', 'replace_file_content', 'multi_replace_file_content', 'apply_patch'):
            if tgt:
                for ln in tgt.splitlines():
                    if ln.strip():
                        _add(ln)
                        break
        elif n_low in ('exec', 'run_command', 'shell', 'shell_command', 'exec_command', 'bash', 'custom_tool_call'):
            for m in _PATCH_FILE_RE.finditer(tgt):
                _add(m.group(1))
            if not tgt:
                continue
            for m in _SUBAGENT_WRITE_PATH_RE.finditer(tgt):
                picked = next((g for g in m.groups() if g), '')
                if picked and not picked.startswith(('-', '$')):
                    _add(picked)
    return files


_NON_TEST_EDIT_TOOLS = frozenset(('edit_file', 'write_file', 'replace_file_content', 'multi_replace_file_content', 'apply_patch'))


def _is_real_test_event(ev: dict) -> bool:
    n_low = str(ev.get('name') or '').strip().lower()
    if n_low in _NON_EXEC_TOOL_NAMES or n_low in _META_TOOL_NAMES or n_low in _NON_TEST_EDIT_TOOLS:
        return False
    hay = f"{n_low} {ev.get('summary') or ''} {ev.get('target') or ''}".lower()
    return any(k in hay for k in _TEST_KEYWORDS)


def _pick_real_error_line(error_lines: list[str]) -> str:
    for raw in reversed(error_lines):
        ln = (raw or '').strip()
        if not ln:
            continue
        if _SUBAGENT_ERR_SKIP_RE.search(ln):
            continue
        return ' '.join(ln.split())
    return ''


def _open_sqlite_ro(db_path: Path, timeout_s: float = 0.5) -> sqlite3.Connection:
    con = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=timeout_s)
    con.execute('PRAGMA query_only=1')
    return con


def discover_child_sessions(
    provider: str,
    root_cid: str,
    *,
    agy_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> tuple[dict[str, dict], Path | None]:
    """Strictly read-only discovery of nested AGY/Codex child sessions and Swarm members."""
    found: dict[str, dict] = {}
    board_path: Path | None = None
    if not root_cid:
        return found, board_path
    if provider == 'AGY':
        base = Path(agy_dir) if agy_dir is not None else (Path.home() / '.gemini' / 'antigravity')
        db = base / 'conversation_summaries.db'
        brain = base / 'brain'
        if db.is_file():
            try:
                with closing(_open_sqlite_ro(db)) as con:
                    frontier = [(root_cid, 0)]
                    seen_parents = {root_cid}
                    while frontier:
                        pid, depth = frontier.pop(0)
                        rows = con.execute(
                            'SELECT conversation_id, agent_name, status, nesting_depth '
                            'FROM conversation_summaries WHERE parent_conversation_id = ?',
                            (pid,),
                        ).fetchall()
                        for cid, agent_name, status, ndepth in rows:
                            cid_s = str(cid or '').strip()
                            if not cid_s:
                                continue
                            tr = brain / cid_s / '.system_generated' / 'logs' / 'transcript.jsonl'
                            if cid_s not in found:
                                found[cid_s] = {
                                    'id': cid_s,
                                    'role': str(agent_name or 'subagent').strip() or 'subagent',
                                    'status': str(status or ''),
                                    'depth': int(ndepth if ndepth is not None else depth + 1),
                                    'path': tr,
                                }
                            if cid_s not in seen_parents:
                                seen_parents.add(cid_s)
                                frontier.append((cid_s, depth + 1))
            except (OSError, sqlite3.Error, ValueError):
                pass
        sdir = brain / root_cid / '.system_generated' / 'swarm'
        if sdir.is_dir():
            bp = sdir / 'board.jsonl'
            if bp.is_file():
                board_path = bp
            mjson = sdir / 'members.json'
            if mjson.is_file():
                try:
                    members = json.loads(mjson.read_text(encoding='utf-8', errors='replace')).get('members') or {}
                    for mname, info in members.items():
                        if mname == 'coordinator' or not isinstance(info, dict):
                            continue
                        wcid = str(info.get('conversation_id') or '').strip()
                        if not wcid:
                            continue
                        tr = brain / wcid / '.system_generated' / 'logs' / 'transcript.jsonl'
                        if wcid in found:
                            found[wcid]['role'] = str(mname)
                            found[wcid]['status'] = str(info.get('phase') or found[wcid].get('status') or '')
                        else:
                            found[wcid] = {
                                'id': wcid,
                                'role': str(mname),
                                'status': str(info.get('phase') or ''),
                                'depth': 1,
                                'path': tr,
                            }
                except (OSError, ValueError):
                    pass
    elif provider == 'Codex':
        if codex_dir is not None:
            prof_dirs = [Path(codex_dir)]
        else:
            prof_dirs = sorted(p for p in Path.home().glob('.codex*') if p.is_dir())
        for pdir in prof_dirs:
            db = pdir / 'state_5.sqlite'
            if not db.is_file():
                continue
            try:
                with closing(_open_sqlite_ro(db)) as con:
                    frontier = [(root_cid, 0)]
                    seen_parents = {root_cid}
                    while frontier:
                        pid, depth = frontier.pop(0)
                        rows = con.execute(
                            'SELECT id, source, rollout_path FROM threads WHERE source LIKE ?',
                            (f'%"{pid}"%',),
                        ).fetchall()
                        for cid, raw_src, rpath in rows:
                            cid_s = str(cid or '').strip()
                            if not cid_s or cid_s == root_cid:
                                continue
                            role = 'subagent'
                            try:
                                src = json.loads(raw_src) if raw_src else {}
                                spawn = (src.get('subagent') or {}).get('thread_spawn') or {}
                                raw_role = str(spawn.get('agent_path') or spawn.get('agent_nickname') or 'subagent')
                                role = raw_role.split('/')[-1].strip() or 'subagent'
                            except (ValueError, AttributeError):
                                pass
                            rp = Path(str(rpath)) if rpath else Path('')
                            if cid_s not in found:
                                found[cid_s] = {
                                    'id': cid_s,
                                    'role': role,
                                    'status': 'codex',
                                    'depth': depth + 1,
                                    'path': rp,
                                }
                            if cid_s not in seen_parents:
                                seen_parents.add(cid_s)
                                frontier.append((cid_s, depth + 1))
            except (OSError, sqlite3.Error, ValueError):
                continue
    return found, board_path


def _load_swarm_plan_text(board_path: Path | None) -> str:
    if board_path is None:
        return ''
    plan_p = board_path.parent / 'plan.json'
    if not plan_p.is_file():
        return ''
    try:
        pl = json.loads(plan_p.read_text(encoding='utf-8', errors='replace'))
        goal = pl.get('goal') or {}
        tasks = pl.get('tasks') or {}
        g_title = ' '.join(str(goal.get('title') or '').split())
        g_line = ' '.join(str(goal.get('line') or '').split())
        out = f'SWARM_GOAL: {g_title} | {g_line}' if (g_title or g_line) else ''
        if isinstance(tasks, dict) and tasks:
            t_items = [f'{k}:{" ".join(str(v).split())}' for k, v in tasks.items()]
            t_line = 'SWARM_TASKS: ' + ' ; '.join(t_items)
            out = (out + '\n' + t_line) if out else t_line
        return out
    except (OSError, ValueError):
        return ''


def _build_subagent_card(rec: SubagentRecord) -> tuple[str, int]:
    st = rec.tail
    edits = _extract_subagent_edited_files(st)
    risks = [
        str(ev.get('name') or 'tool')
        for ev in st.tool_events
        if ev.get('high_risk') and str(ev.get('name') or '').strip().lower() not in _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
    ]
    tests = [ev for ev in st.tool_events if _is_real_test_event(ev)]
    fail_evs = [
        (i, ev) for i, ev in enumerate(st.tool_events)
        if str(ev.get('name') or '').strip().lower() not in _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
        and ((isinstance(ev.get('exit'), int) and not isinstance(ev.get('exit'), bool) and ev['exit'] != 0) or ev.get('structured_error'))
    ]
    last_fail_idx = fail_evs[-1][0] if fail_evs else -1
    last_pass_idx = -1
    for i, ev in enumerate(st.tool_events):
        if _is_real_test_event(ev) and isinstance(ev.get('exit'), int) and not isinstance(ev.get('exit'), bool) and ev['exit'] == 0:
            last_pass_idx = i
    rec.last_fail_idx = last_fail_idx
    rec.last_pass_test_idx = last_pass_idx
    healed = bool(fail_evs) and last_pass_idx > last_fail_idx and st.last_edit_idx <= last_pass_idx
    unresolved_fails = 0 if healed else len(fail_evs)
    mod_after = st.last_edit_idx > st.last_test_idx if st.last_edit_idx >= 0 else False
    latest_err = _pick_real_error_line(st.error_lines) if not healed else ''
    final_msg = st.assistant_finals[-1] if st.assistant_finals else ''

    lines = [
        f'[{rec.role}#{rec.id[:6]}] d={rec.depth} tools={len(st.tool_events)} edits={len(edits)} fails={unresolved_fails} mod_after_test={mod_after}'
    ]
    if edits:
        lines.append('  改动: ' + ', '.join(edits))
    if rec.key_change_notes:
        lines.append('  关键变更: ' + ' ; '.join(rec.key_change_notes))
    if risks:
        lines.append('  高危: ' + ', '.join(dict.fromkeys(risks)))
    if tests:
        last_t = tests[-1]
        lines.append(f"  最近测试: {last_t['name']} exit={last_t.get('exit')} {last_t.get('result') or ''}")
    if fail_evs:
        _, lf = fail_evs[-1]
        label = '历史失败(已重测通过)' if healed else '失败'
        lines.append(f"  {label}: {lf['name']} exit={lf.get('exit')} {lf.get('target') or lf.get('summary') or ''}")
    if latest_err:
        lines.append('  末报错: ' + latest_err)
    if final_msg:
        lines.append('  交付: ' + final_msg)
    card = '\n'.join(lines)
    priority = (unresolved_fails * 100) + (40 if risks else 0) + (30 if mod_after else 0) + min(len(st.tool_events), 25)
    return card, priority


def poll_subagents(
    tracker: SubagentTracker,
    provider: str,
    root_cid: str,
    *,
    now: float | None = None,
    discover_interval_s: float = _SUBAGENT_DISCOVER_INTERVAL_S,
    agy_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> SubagentPollDelta:
    """Incrementally poll child sessions and Swarm board using strictly read-only handles."""
    delta = SubagentPollDelta()
    if provider not in ('AGY', 'Codex') or not root_cid:
        return delta
    ts = time.monotonic() if now is None else now
    if tracker.root_cid != root_cid or tracker.provider != provider:
        tracker.root_cid = root_cid
        tracker.provider = provider
        tracker.children.clear()
        tracker.plan_text = ''
        tracker.plan_sent = False
        tracker.board_path = None
        tracker.board_offset = 0
        tracker.pending_board_lines.clear()
        tracker.last_discover_at = 0.0
        tracker.last_sent_summary_hash = ''

    if tracker.last_discover_at <= 0.0 or (ts - tracker.last_discover_at >= discover_interval_s):
        tracker.last_discover_at = ts
        discovered, bp = discover_child_sessions(provider, root_cid, agy_dir=agy_dir, codex_dir=codex_dir)
        for cid, meta in discovered.items():
            rec = tracker.children.get(cid)
            if rec is None:
                tracker.children[cid] = SubagentRecord(
                    id=cid, role=meta['role'], provider=provider, path=meta['path'],
                    depth=meta['depth'], status=meta['status'], last_active_at=ts,
                )
            else:
                rec.role = meta['role']
                rec.status = meta['status']
                if meta['path'] and not rec.path.is_file():
                    rec.path = meta['path']
        if bp is not None and bp.is_file():
            if tracker.board_path != bp:
                tracker.board_path = bp
                tracker.board_offset = 0
                tracker.plan_text = _load_swarm_plan_text(bp)

    # Incremental Swarm board read
    if tracker.board_path is not None and tracker.board_path.is_file():
        try:
            with tracker.board_path.open('rb') as f:
                f.seek(tracker.board_offset)
                chunk = f.read()
            last_nl = chunk.rfind(b'\n')
            if last_nl >= 0:
                complete = chunk[: last_nl + 1]
                tracker.board_offset += len(complete)
                for raw_ln in complete.splitlines():
                    if not raw_ln.strip():
                        continue
                    try:
                        o = json.loads(raw_ln.decode('utf-8', errors='replace'))
                    except ValueError:
                        continue
                    seq = o.get('seq', '?')
                    ag = str(o.get('agent') or '?')
                    kind = str(o.get('kind') or 'msg')
                    txt_raw = str(o.get('text') or '')
                    line = f'#{seq} [{ag}/{kind}] {txt_raw}'
                    tracker.pending_board_lines.append(line)
                    delta.new_board_lines += 1
                    if kind != 'brief':
                        delta.meaningful_change = True
                        if _has_subagent_fail_signal(txt_raw):
                            delta.urgent_board = True
                            delta.urgent_change = True
        except OSError:
            pass

    # Incremental child transcript tailing
    for rec in tracker.children.values():
        p = rec.path
        if not p or not p.is_file():
            continue
        try:
            st_info = p.stat()
            cur_stat = (st_info.st_size, st_info.st_mtime_ns)
        except OSError:
            continue
        if cur_stat == rec.last_stat:
            continue
        rec.last_stat = cur_stat
        prev_tools = len(rec.tail.tool_events)
        prev_finals = len(rec.tail.assistant_finals)
        prev_edits = len(rec.tail.tool_edit_diffs)
        prev_fail_idx = rec.last_fail_idx
        prev_pass_idx = rec.last_pass_test_idx
        tail_session(provider, p, rec.tail)
        # Extract key test/config edit snippets from newly appended edits, then clear buffer
        had_new_edits = len(rec.tail.tool_edit_diffs) > prev_edits
        if had_new_edits:
            for raw_d in rec.tail.tool_edit_diffs[prev_edits:]:
                note = _extract_edit_snippet_from_diff(raw_d)
                if note and note not in rec.key_change_notes:
                    rec.key_change_notes.append(note)
            if len(rec.key_change_notes) > 8:
                del rec.key_change_notes[:-8]
            rec.tail.tool_edit_diffs.clear()
        card, _ = _build_subagent_card(rec)
        card_hash = _text_sha256(card)[:16]
        if card_hash != rec.last_card_hash:
            rec.last_card_hash = card_hash
            rec.last_active_at = ts
            delta.changed_children += 1
            new_evs = rec.tail.tool_events[prev_tools:]
            has_non_readonly_ev = any(
                str(ev.get('name') or '').strip().lower() not in _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
                for ev in new_evs
            )
            has_new_final = len(rec.tail.assistant_finals) > prev_finals
            has_new_risk = any(
                ev.get('high_risk') and str(ev.get('name') or '').strip().lower() not in _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
                for ev in new_evs
            )
            has_new_unresolved_fail = (
                rec.last_fail_idx > prev_fail_idx
                and not (rec.last_pass_test_idx > rec.last_fail_idx and rec.tail.last_edit_idx <= rec.last_pass_test_idx)
            )
            has_new_pass = rec.last_pass_test_idx > prev_pass_idx
            if has_non_readonly_ev or has_new_final or had_new_edits or has_new_pass:
                delta.meaningful_change = True
            if has_new_risk or has_new_unresolved_fail:
                delta.urgent_change = True
    return delta


def format_subagent_delta(
    tracker: SubagentTracker,
    *,
    initial: bool = False,
    commit: bool = False,
) -> str:
    """Format deduplicated child hard-ledger cards and Swarm board deltas."""
    parts: list[str] = []
    if tracker.plan_text and (initial or not tracker.plan_sent):
        parts.append(tracker.plan_text)
    if tracker.pending_board_lines:
        parts.append('SWARM_BOARD:\n' + '\n'.join(tracker.pending_board_lines))

    scored_cards: list[tuple[int, float, SubagentRecord, str, str]] = []
    for rec in tracker.children.values():
        if not rec.tail.tool_events and not rec.tail.assistant_finals:
            continue
        card, prio = _build_subagent_card(rec)
        chash = _text_sha256(card)[:16]
        if initial or chash != rec.sent_card_hash:
            scored_cards.append((prio, rec.last_active_at, rec, card, chash))
    scored_cards.sort(key=lambda x: (-x[0], -x[1]))
    if scored_cards:
        parts.append('\n\n'.join(item[3] for item in scored_cards))

    text = '\n\n'.join(parts).strip()
    if commit:
        if tracker.plan_text:
            tracker.plan_sent = True
        if tracker.pending_board_lines:
            tracker.pending_board_lines.clear()
        for _, _, rec, _, chash in scored_cards:
            rec.sent_card_hash = chash
        if text:
            tracker.last_sent_summary_hash = _text_sha256(text)[:16]
    return text


# --- P2-1: Deterministic project decision/falsified-route memory extractor ---
_PROJECT_MEMORY_DOC_NAMES = ('FALSIFIED_ROUTES.md', 'CONTRACT.md')
_PROJECT_MEMORY_CACHE_MAX = 32
_PROJECT_MEMORY_CACHE: dict[str, tuple[tuple[int, int, int, int], str]] = {}
_PM_MD_DECOR_RE = re.compile(r'\*\*|__|`')
_PM_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\([^)]+\)')
_PM_CN_PAREN_RE = re.compile(r'（[^（）]{1,40}）')
_PM_WS_RE = re.compile(r'\s+')
_PM_CONSTRAINT_MARKER_RE = re.compile(r'禁区|红线|铁律|策略|原则|严禁|禁止|不得|规范')


def _pm_clean_md(text: str, *, strip_parens: bool = False) -> str:
    s = _PM_MD_LINK_RE.sub(r'\1', text or '')
    s = _PM_MD_DECOR_RE.sub('', s)
    if strip_parens:
        s = _PM_CN_PAREN_RE.sub('', s)
    return _PM_WS_RE.sub(' ', s).strip()


def _pm_clip_line(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip('，,；;、:： ') + '…'


def _pm_pack_lines_waterfill(items: list[str], budget: int, *, min_cap: int = 24) -> list[str]:
    if not items or budget <= 0:
        return []
    n = len(items)
    avail = max(n * min_cap, budget - (n - 1))
    lo, hi = min_cap, max(len(x) for x in items)
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        if sum(min(len(x), mid) for x in items) <= avail:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    out: list[str] = []
    used = 0
    for item in items:
        clipped = _pm_clip_line(item, best)
        extra = len(clipped) + (1 if out else 0)
        if used + extra > budget:
            break
        out.append(clipped)
        used += extra
    return out


def _extract_falsified_doc(path: Path, budget: int) -> list[str]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    raw_items: list[str] = []
    in_boundary = False
    boundary_notes: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s.startswith('## '):
            in_boundary = False
            continue
        if s.startswith('- **证据边界'):
            in_boundary = True
            continue
        if in_boundary:
            if s.startswith('- ') and not raw.startswith('  '):
                in_boundary = False
            elif s.startswith('- '):
                boundary_notes.append(_pm_clean_md(s[2:], strip_parens=True))
    if boundary_notes:
        raw_items.append('边界:' + boundary_notes[-1])
    for raw in lines:
        s = raw.strip()
        if not (s.startswith('|') and s.endswith('|')):
            continue
        cells = [c.strip() for c in s.strip('|').split('|')]
        if len(cells) < 4 or not re.fullmatch(r'\d+', cells[0]):
            continue
        idx = cells[0]
        conclusion = _pm_clean_md(cells[-1], strip_parens=True) or _pm_clean_md(cells[1], strip_parens=True)
        if conclusion:
            raw_items.append(f'{idx}.{conclusion}')
    return _pm_pack_lines_waterfill(raw_items, budget, min_cap=28)


def _extract_contract_doc(path: Path, budget: int) -> list[str]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    sec_buckets: list[list[str]] = []
    cur_bucket: list[str] | None = None
    cur_section = ''
    seen: set[str] = set()
    for raw in lines:
        s = raw.strip()
        if s.startswith('## '):
            cur_section = _pm_clean_md(s[3:], strip_parens=True)
            cur_bucket = []
            sec_buckets.append(cur_bucket)
            continue
        if not raw.startswith('- ') or cur_bucket is None:
            continue
        is_bold = s.startswith('- **')
        in_norm_sec = bool(_PM_CONSTRAINT_MARKER_RE.search(cur_section))
        cleaned = _pm_clean_md(s[2:], strip_parens=True)
        if not cleaned or cleaned.endswith(('：', ':')):
            continue
        if (is_bold and _PM_CONSTRAINT_MARKER_RE.search(cleaned)) or in_norm_sec:
            first_sent = cleaned.split('。', 1)[0].strip()
            if first_sent and not first_sent.endswith(('：', ':')) and first_sent not in seen:
                seen.add(first_sent)
                cur_bucket.append('-' + first_sent)
    non_empty = [b for b in sec_buckets if b]
    if not non_empty:
        return []
    ordered: list[str] = []
    idx = 0
    while True:
        progressed = False
        for b in non_empty:
            if idx < len(b):
                ordered.append(b[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return _pm_pack_lines_waterfill(ordered, budget, min_cap=36)


def _doc_root_has_project_memory(d: Path) -> bool:
    try:
        return any((d / name).is_file() for name in _PROJECT_MEMORY_DOC_NAMES)
    except OSError:
        return False


def _resolve_project_doc_root(
    repo_root: Path | None,
    touched_paths: set[Path] | None = None,
) -> Path | None:
    if repo_root is not None:
        try:
            resolved_repo = repo_root.resolve()
        except OSError:
            resolved_repo = None
        if resolved_repo is not None and _doc_root_has_project_memory(resolved_repo):
            return resolved_repo
    if not touched_paths:
        return None
    counts: dict[str, tuple[int, Path]] = {}
    for tp in touched_paths:
        try:
            cur = tp.resolve()
        except OSError:
            continue
        start = cur if cur.is_dir() else cur.parent
        d = start
        for _ in range(5):
            if _doc_root_has_project_memory(d):
                key = d.as_posix().lower()
                prev_cnt, prev_path = counts.get(key, (0, d))
                counts[key] = (prev_cnt + 1, prev_path)
                break
            parent = d.parent
            if parent == d:
                break
            d = parent
    if not counts:
        return None
    return max(counts.values(), key=lambda pair: (pair[0], len(pair[1].as_posix())))[1]


def _project_memory_sig(root: Path) -> tuple[int, int, int, int]:
    vals: list[int] = []
    for name in _PROJECT_MEMORY_DOC_NAMES:
        p = root / name
        try:
            st = p.stat()
            vals.extend((int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            vals.extend((0, 0))
    return (vals[0], vals[1], vals[2], vals[3])


def extract_project_decision_memory(doc_root: str | Path) -> str:
    """Deterministically extract project falsified routes and hard constraints with (mtime_ns, size) cache."""
    try:
        root = Path(doc_root).resolve()
    except OSError:
        return ''
    if not root.is_dir():
        return ''
    f_path = root / 'FALSIFIED_ROUTES.md'
    c_path = root / 'CONTRACT.md'
    has_f, has_c = f_path.is_file(), c_path.is_file()
    if not has_f and not has_c:
        return ''
    sig = _project_memory_sig(root)
    cache_key = root.as_posix().lower()
    cached = _PROJECT_MEMORY_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    parts: list[str] = []
    if has_f and (f_lines := _extract_falsified_doc(f_path, 10**9)):
        parts.append('[已证伪路线(FALSIFIED_ROUTES.md)]\n' + '\n'.join(f_lines))
    if has_c and (c_lines := _extract_contract_doc(c_path, 10**9)):
        parts.append('[硬约束(CONTRACT.md)]\n' + '\n'.join(c_lines))
    result = '\n\n'.join(parts).strip()
    if len(_PROJECT_MEMORY_CACHE) >= _PROJECT_MEMORY_CACHE_MAX:
        _PROJECT_MEMORY_CACHE.pop(next(iter(_PROJECT_MEMORY_CACHE)))
    _PROJECT_MEMORY_CACHE[cache_key] = (sig, result)
    return result
