"""Four-dimension firsthand fact collector and deterministic packet builder (verbatim passthrough)."""
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import unquote

_SKIP_DIRS = frozenset(('bin', 'obj', '.git', '__pycache__', 'node_modules', 'local', 'output'))
_CODE_EXTS = frozenset(('.py', '.cs', '.xaml', '.json', '.js', '.ts', '.tsx', '.html', '.css', '.toml', '.md', '.ps1'))
_ABS_WIN_FILE_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^"\'<>|\r\n\t\[\]\(\)`]+?\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css|ps1))(?::(\d+))?(?![A-Za-z0-9_.-])',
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
    if (tool_name or '').strip().lower() in _NON_EXEC_TOOL_NAMES:
        return True
    head_lines = (out or '').lstrip().splitlines()[:6]
    return any(_SHOWING_LINES_RE.match(ln.lstrip()) for ln in head_lines)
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
    u0, a0, t0, _e0, d0 = st.cursor.last_sent_counts
    st.cursor.last_sent_counts = (u0, a0, t0, 0, d0)
    st._turn_tool_start = len(st.tool_events)
_STACK_FILE_RE = re.compile(r'([A-Za-z0-9_./\\-]+\.(?:py|cs|js|ts|xaml|json))(?::|\s*\(?line\s+)(\d+)', re.I)
_MENTIONED_FILE_RE = re.compile(r'(?<![A-Za-z0-9:/_\\.~-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:py|cs|xaml|js|ts|tsx|json|toml|md|html|css))(?![A-Za-z0-9_.-])', re.I)
_EDIT_KEYWORDS = ('edit_file', 'write_file', 'apply_patch', 'patch', 'set-content', 'out-file', 'add-content', 'sed -i', 'tee ')
_TEST_KEYWORDS = (
    'pytest', 'unittest', 'dotnet test', 'npm test', 'vitest', 'jest',
    'cargo test', 'go test', 'pnpm test', 'yarn test', 'test_',
    'run_regression', 'panel.cjs', '--self-test', 'ai-witness', 'ai-bench',
    'ai-eval', 'ai-task web', 'paint.cjs', 'choice_probe.cjs', 'batch_matrix',
)
_CLAIM_PASS_RE = re.compile(r'(?:全部通过|已通过|验证通过|测试通过|全绿|0\s*错误|0\s*个错误|零错误)')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_REAL_ENTRY_KEYWORDS = ('e2e', 'desktop', 'real_entry', 'secondlook.exe', 'secondlook.v2.exe', '--self-test', 'panel.cjs', 'run_regression')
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
    n_low = (name or '').strip().lower()
    if n_low == 'exit_plan_mode':
        if isinstance(raw_args, dict) and raw_args.get('plan'):
            plan_txt = str(raw_args.get('plan') or '').strip()
            return (plan_txt[:1600] + '…') if len(plan_txt) > 1600 else plan_txt
        return (args_str[:1600] + '…') if len(args_str) > 1600 else args_str
    if n_low == 'update_steps':
        return (args_str[:480] + '…') if len(args_str) > 480 else args_str
    return args_str[:180]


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
_PATCH_FILE_HDR_RE = re.compile(r'^\*\*\*\s+(?:Update|Add)\s+File:\s*(.+)$')


@dataclass(frozen=True, slots=True)
class EditorSnapshot:
    platform: str
    hwnd: int
    title: str
    text: str
    ime_composing: bool = False
    codex_profile: str | None = None


@dataclass(slots=True)
class PacketCursor:
    """Per-route send cursor isolating incremental packets across different models/providers."""
    last_sent_counts: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    last_sent_tool_seq: int = 0
    last_sent_error_epoch: int = 0
    emitted_para_count: int = 0
    sent_image_count: int = 0
    sent_disc_count: int = 0
    last_sent_ctx_hash: str = ''
    last_sent_diff_hash: str = ''
    sent_tool_sigs: dict[int, str] = field(default_factory=dict)
    last_sent_exec_flags: tuple | None = None
    sent_diff_blocks: dict[str, str] = field(default_factory=dict)
    sent_ctx_blocks: dict[str, str] = field(default_factory=dict)
    last_sent_probes_hash: str = ''
    last_sent_claim_hash: str = ''
    last_sent_subagent_hash: str = ''
    last_sent_collab_hash: str = ''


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
    cross_turn_edits: list[dict] = field(default_factory=list)
    last_edit_idx: int = -1
    last_test_idx: int = -1
    active_bg_tasks: set[str] = field(default_factory=set)
    anchor_user_text: str = ''
    anchor_images: list[str] = field(default_factory=list)
    anchor_first_fail: str = ''
    anchor_scope_note: str = ''
    anchor_turn_idx: int = 0
    only_isolated_unit: bool = True
    seen_real_entry: bool = False
    image_items: list[dict] = field(default_factory=list)
    in_progress: bool = False
    cursor: PacketCursor = field(default_factory=PacketCursor)
    _pending_tool_idxs: list[int] = field(default_factory=list)
    _codex_call_idx: dict[str, int] = field(default_factory=dict)
    _tool_update_seq: int = 0
    _error_epoch: int = 0
    _dirty_fail_tool_idxs: list[int] = field(default_factory=list)
    _turn_tool_start: int = 0


def clone_cursor(src: PacketCursor) -> PacketCursor:
    """Return an isolated copy of a PacketCursor (including shallow-copied dict fields)."""
    return PacketCursor(
        last_sent_counts=src.last_sent_counts,
        last_sent_tool_seq=src.last_sent_tool_seq,
        last_sent_error_epoch=src.last_sent_error_epoch,
        emitted_para_count=src.emitted_para_count,
        sent_image_count=src.sent_image_count,
        sent_disc_count=src.sent_disc_count,
        last_sent_ctx_hash=src.last_sent_ctx_hash,
        last_sent_diff_hash=src.last_sent_diff_hash,
        sent_tool_sigs=dict(src.sent_tool_sigs),
        last_sent_exec_flags=src.last_sent_exec_flags,
        sent_diff_blocks=dict(src.sent_diff_blocks),
        sent_ctx_blocks=dict(src.sent_ctx_blocks),
        last_sent_probes_hash=src.last_sent_probes_hash,
        last_sent_claim_hash=src.last_sent_claim_hash,
        last_sent_subagent_hash=src.last_sent_subagent_hash,
        last_sent_collab_hash=src.last_sent_collab_hash,
    )


def commit_cursor(dst: PacketCursor, staged: PacketCursor) -> None:
    """Commit a staged PacketCursor into dst using independent dict copies."""
    dst.last_sent_counts = staged.last_sent_counts
    dst.last_sent_tool_seq = staged.last_sent_tool_seq
    dst.last_sent_error_epoch = staged.last_sent_error_epoch
    dst.emitted_para_count = staged.emitted_para_count
    dst.sent_image_count = staged.sent_image_count
    dst.sent_disc_count = staged.sent_disc_count
    dst.last_sent_ctx_hash = staged.last_sent_ctx_hash
    dst.last_sent_diff_hash = staged.last_sent_diff_hash
    dst.sent_tool_sigs = dict(staged.sent_tool_sigs)
    dst.last_sent_exec_flags = staged.last_sent_exec_flags
    dst.sent_diff_blocks = dict(staged.sent_diff_blocks)
    dst.sent_ctx_blocks = dict(staged.sent_ctx_blocks)
    dst.last_sent_probes_hash = staged.last_sent_probes_hash
    dst.last_sent_claim_hash = staged.last_sent_claim_hash
    dst.last_sent_subagent_hash = staged.last_sent_subagent_hash
    dst.last_sent_collab_hash = staged.last_sent_collab_hash


def sync_cursor_from_tail(cursor: PacketCursor, st: TailState) -> None:
    """Mirror TailState default cursor baselines into a PacketCursor using shallow dict copies."""
    commit_cursor(cursor, st.cursor)


def _text_sha256(text: str) -> str:
    if not text:
        return ''
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


_ANCHOR_SCOPE_RE = re.compile(r'(?:先不做|先别|先不管|只修|只做|改做|暂不|不用做|先跳过|延期)')
_ANCHOR_SWITCH_RE = re.compile(r'(?:没问题了|好了|通过了|接下来|顺便|另外|换个|再帮我|现在有个|还有一个|接着帮我)')
_ANCHOR_CONTINUE_RE = re.compile(r'(?:继续|确认|可以|试试|再看|还是|依然|又报错|还没|为什么|不行|按方案|同样|上面|刚才)')
_SEARCH_CMD_RE = re.compile(r'^(?:\s*["\']?)(?:rg|grep|egrep|fgrep|findstr|select-string)\b', re.I)


def _update_origin_anchor_on_user(st: TailState, user_text: str, new_img_descs: list[str] | None = None) -> None:
    txt = _clip_one_line(user_text or '', 160)
    if not txt:
        return
    imgs = [x for x in (new_img_descs or []) if x]
    if not st.anchor_user_text:
        st.anchor_user_text = txt
        st.anchor_images = imgs[:3]
        st.anchor_turn_idx = len(st.user_messages)
        return
    has_scope = bool(_ANCHOR_SCOPE_RE.search(txt))
    has_switch = bool(_ANCHOR_SWITCH_RE.search(txt))
    has_cont = bool(_ANCHOR_CONTINUE_RE.search(txt))
    should_reset = has_switch or (
        bool(st.assistant_finals)
        and not st.error_lines
        and not has_cont
        and not has_scope
        and len(txt) >= 12
    )
    if should_reset:
        st.anchor_user_text = txt
        st.anchor_images = imgs[:3]
        st.anchor_first_fail = ''
        st.anchor_scope_note = _clip_one_line(txt, 100) if has_scope else ''
        st.anchor_turn_idx = len(st.user_messages)
        return
    if has_scope:
        st.anchor_scope_note = _clip_one_line(txt, 100)
    if imgs:
        for im in imgs:
            if im not in st.anchor_images and len(st.anchor_images) < 3:
                st.anchor_images.append(im)


def _record_anchor_first_fail(st: TailState, ev: dict, out_text: str, code: int | None) -> None:
    if st.anchor_first_fail:
        return
    if not (isinstance(code, int) and not isinstance(code, bool) and code != 0):
        return
    name = str(ev.get('name') or '').strip().lower()
    if name in _NON_EXEC_TOOL_NAMES or name in _META_TOOL_NAMES or name in ('subagent_message', 'stop_hook_blocked'):
        return
    summ = _clip_one_line(str(ev.get('summary') or ''), 80)
    cmd_check = str(ev.get('target') or '').strip() or summ
    if _SEARCH_CMD_RE.search(cmd_check) and code == 1:
        return
    if _is_sensitive_path(summ) or _SENSITIVE_DATA_WORD_RE.search(summ):
        summ = name or 'command'
    err_ln = ''
    for raw_ln in (out_text or '').splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(('Created At:', 'Completed At:', 'Command exited with code', 'Command output:')):
            continue
        err_ln = _clip_one_line(ln, 70)
        break
    snippet = f'{name} exit={code} {summ}' + (f' | {err_ln}' if err_ln else '')
    st.anchor_first_fail = _clip_one_line(snippet, 140)


def format_origin_anchor(st: TailState) -> str:
    if not st.anchor_user_text:
        return ''
    lines = [f'本轮任务起点：{st.anchor_user_text}']
    if st.anchor_images:
        lines.append('最初附件：' + ', '.join(st.anchor_images[:3]))
    if st.anchor_first_fail:
        lines.append(f'首次复现：{st.anchor_first_fail}')
    if st.anchor_scope_note:
        lines.append(f'最新范围：{st.anchor_scope_note}')
    out = '\n'.join(lines)
    return (out[:297] + '…') if len(out) > 300 else out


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
        st.cursor.sent_image_count = max(0, st.cursor.sent_image_count - drop)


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


def _is_verify_json_key(key: str) -> bool:
    lk = (key or '').strip().lower()
    if not lk or _SENSITIVE_DATA_WORD_RE.search(lk):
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
        if m := _SHOWING_LINES_RE.search(txt):
            res = f'lines {m.group(1)}-{m.group(2)}/{m.group(3)}'
            if 'truncated' in txt.lower():
                res += ' (truncated)'
            return res
        return ''
    txt = out or ''
    if m := _SHOWING_LINES_RE.search(txt):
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


def _clip_one_line(text: str, limit: int) -> str:
    s = _WS_RUN_RE.sub(' ', (text or '').strip())
    return (s[: limit - 1] + '…') if len(s) > limit else s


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


def _summarize_subagent_message(body: str, max_chars: int = 450) -> tuple[str, bool]:
    """Keep lead line plus highest-signal lines (verdict/blocker/error) without fabricating exit codes."""
    lines = [ln.strip() for ln in (body or '').splitlines() if ln.strip()]
    if not lines:
        return '', False
    picked: list[str] = []
    seen: set[str] = set()

    def _add(ln: str, lim: int = 160) -> None:
        c = _clip_one_line(ln, lim)
        if c and c not in seen:
            seen.add(c)
            picked.append(c)

    _add(lines[0], 140)
    for ln in lines[1:]:
        if _SUBAGENT_SIGNAL_RE.search(ln):
            _add(ln, 150)
            if len(' | '.join(picked)) >= max_chars or len(picked) >= 5:
                break
    if len(picked) == 1 and len(lines) > 1:
        _add(lines[-1], 140)
    text = ' | '.join(picked)
    if len(text) > max_chars:
        text = text[: max_chars - 1] + '…'
    return text, _has_subagent_fail_signal(body or '')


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
        res_summary, has_fail_sig = _summarize_subagent_message(body, 450)
        ev = {
            'name': 'subagent_message',
            'summary': f'{sender}: ' + _clip_one_line(first_line, 120),
            'exit': None,
            'result': res_summary,
        }
        if has_fail_sig:
            ev['text_fail_flag'] = True
        st.tool_events.append(ev)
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
        st.assistant_stream_paras.clear(); st.cursor.emitted_para_count = 0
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
                u_body = body.split('<oai-mem-citation>')[0].strip()
                st.user_messages.append(u_body)
                st.assistant_stream_paras.clear(); st.cursor.emitted_para_count = 0
                _clear_turn_errors(st)
                _update_origin_anchor_on_user(st, u_body, [it.get('desc', '') for it in st.image_items[-3:] if it.get('desc')])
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
                    _record_cross_turn_edit(st, name, raw_args, args)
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
            elif not call_id and st._pending_tool_idxs:
                target_idx = st._pending_tool_idxs.pop(0)
            elif not call_id and st.tool_events and st.tool_events[-1].get('exit') is None:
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
                        _record_anchor_first_fail(st, ev, out, code)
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


def _pop_agy_pending(st: TailState, has_int_ec: bool, content: str) -> int | None:
    """Pop matching pending AGY tool index, resyncing forward on missing result rows."""
    if not st._pending_tool_idxs:
        return None
    non_exec_or_meta = _NON_EXEC_TOOL_NAMES | _META_TOOL_NAMES
    head_idx = st._pending_tool_idxs[0]
    head_name = (st.tool_events[head_idx]['name'] if 0 <= head_idx < len(st.tool_events) else '').strip().lower()
    head_lines = (content or '').lstrip().splitlines()[:6]
    is_showing_lines = any(_SHOWING_LINES_RE.match(ln.lstrip()) for ln in head_lines)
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
    prev_img_cnt = len(st.image_items)
    for img in _extract_agy_images(row):
        _append_image(st, img)
    new_img_descs = [it.get('desc', '') for it in st.image_items[prev_img_cnt:] if it.get('desc')]
    pair = (row.get('source'), row.get('type'))
    content = str(row.get('content') or '')
    if pair == ('USER_EXPLICIT', 'USER_INPUT'):
        m = _AGY_USER_REQ_RE.search(content)
        if m and m.group(1).strip():
            u_body = m.group(1).strip()
            st.user_messages.append(u_body)
            st.turn_id = f'agy-{len(st.user_messages)}'
            st.assistant_stream_paras.clear(); st.cursor.emitted_para_count = 0
            _clear_turn_errors(st)
            _update_origin_anchor_on_user(st, u_body, new_img_descs)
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
                    _record_cross_turn_edit(st, name, raw_args, args)
                    st.tool_edit_diffs.append(args[:1200])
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
                    clipped_para = para[:800]
                    if clipped_para not in st.assistant_stream_paras:
                        st.assistant_stream_paras.append(clipped_para)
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
                if ev.get('_bg_task_id'):
                    st.active_bg_tasks.discard(str(ev['_bg_task_id']))
                if code != 0 and not was_nonzero:
                    newly_failed = True
                    _record_anchor_first_fail(st, ev, content, code)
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


def _context_and_refs_parts(
    repo: Path | None,
    diff_text: str,
    error_lines: list[str],
    extra_text: str,
    touched_paths: set[Path] | None = None,
) -> list[str]:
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
    return parts


def _context_and_refs(
    repo: Path | None,
    diff_text: str,
    error_lines: list[str],
    extra_text: str,
    touched_paths: set[Path] | None = None,
) -> str:
    return _clip('\n\n'.join(_context_and_refs_parts(repo, diff_text, error_lines, extra_text, touched_paths=touched_paths)), 6144)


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
    sub_index: tuple[dict[str, list[Path]], dict[str, list[Path]]] | None = None

    def _ensure_fallback_index() -> tuple[dict[str, list[Path]], dict[str, list[Path]]]:
        nonlocal sub_index
        if sub_index is not None:
            return sub_index
        by_name: dict[str, list[Path]] = {}
        by_subrel: dict[str, list[Path]] = {}
        seen_resolved: set[str] = set()

        def _add_path(p: Path, rel_posix_low: str | None = None) -> None:
            if _is_sensitive_path(p):
                return
            try:
                rp = p.resolve()
                if not rp.is_file() or _is_sensitive_path(rp):
                    return
            except OSError:
                return
            rkey = rp.as_posix().lower()
            if rkey not in seen_resolved:
                seen_resolved.add(rkey)
                by_name.setdefault(rp.name.lower(), []).append(rp)
            if rel_posix_low is not None:
                lst = by_subrel.setdefault(rel_posix_low, [])
                if rp not in lst:
                    lst.append(rp)

        if touched_paths:
            for tp in touched_paths:
                _add_path(tp)

        if repo_resolved is not None:
            scanned = 0
            max_scan = 4000
            for root, dirs, files in os.walk(repo_resolved, followlinks=False):
                dirs[:] = [
                    d for d in dirs
                    if d not in _SKIP_DIRS
                    and d.lower() not in _SENSITIVE_DIR_NAMES
                    and not (Path(root) / d).is_symlink()
                ]
                if scanned >= max_scan:
                    break
                root_p = Path(root)
                for fn in files:
                    if scanned >= max_scan:
                        break
                    scanned += 1
                    fp = root_p / fn
                    if fp.is_symlink() or _is_sensitive_path(fp):
                        continue
                    try:
                        rp = fp.resolve()
                        if not rp.is_relative_to(repo_resolved) or _is_sensitive_path(rp) or not rp.is_file():
                            continue
                        rel_parts = rp.relative_to(repo_resolved).parts
                    except (OSError, ValueError):
                        continue
                    rel_low = '/'.join(rel_parts).lower()
                    _add_path(rp, rel_low)
                    for drop in (1, 2):
                        if len(rel_parts) > drop:
                            suffix_low = '/'.join(rel_parts[drop:]).lower()
                            lst = by_subrel.setdefault(suffix_low, [])
                            if rp not in lst:
                                lst.append(rp)
        sub_index = (by_name, by_subrel)
        return sub_index

    def _find_fallback_matches(clean_rel: str) -> list[Path]:
        by_name, by_subrel = _ensure_fallback_index()
        low = clean_rel.replace('\\', '/').lstrip('./').lower()
        if '/' in low:
            return list(by_subrel.get(low, ()))
        return list(by_name.get(low, ()))

    abs_spans = [(m.start(), m.end()) for m in _ABS_WIN_FILE_RE.finditer(latest)]

    if repo_resolved is not None:
        for m in _STACK_FILE_RE.finditer(latest):
            if checked >= 6:
                break
            if any(s <= m.start() and m.end() <= e for s, e in abs_spans):
                continue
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
                    matches = _find_fallback_matches(clean_rel)
                    if len(matches) == 1:
                        cand = matches[0]
                    elif len(matches) > 1:
                        continue
                    else:
                        issues.append(f'- 点名文件不存在：{clean_rel}（引用行号 {ln}）')
                        continue
                if cand.is_file() and cand.stat().st_size <= 512 * 1024:
                    total = len(cand.read_text(encoding='utf-8', errors='replace').splitlines())
                    if ln < 1 or ln > total:
                        issues.append(f'- 点名行号越界：{clean_rel}:{ln}（实际共 {total} 行）')
            except OSError:
                continue
        for m in _MENTIONED_FILE_RE.finditer(latest):
            if checked >= 6:
                break
            if any(s <= m.start() and m.end() <= e for s, e in abs_spans):
                continue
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
                if not cand.exists() and not _find_fallback_matches(clean_rel):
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


_CLIP_MARKER_RE = re.compile(r'\n\[省略 \d+ 字节\]\n')
_CTX_BLOCK_RE = re.compile(r'(?m)(?=^\[(?:引用原件|点名原件|符号|绝对原件)\s)')
_UNIFIED_DIFF_START_RE = re.compile(r'(?m)^--- ')
_UNIFIED_DIFF_PLUS_RE = re.compile(r'(?m)^\+\+\+ ')


def _tool_event_sig(ev: dict) -> str:
    raw = (
        f"{ev.get('name') or ''}\x00{ev.get('exit')!r}\x00"
        f"{ev.get('summary') or ''}\x00{ev.get('result') or ''}\x00"
        f"{bool(ev.get('structured_error'))}\x00{bool(ev.get('text_fail_flag'))}"
    )
    return _text_sha256(raw)[:16]


def _merge_and_format_tool_events(events: list[dict], limit: int = 25) -> list[str]:
    merged: list[dict] = []
    for ev in events:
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
    out: list[str] = []
    for e in merged[-limit:]:
        flag = ' [text_fail]' if e.get('text_fail_flag') else ''
        if e.get('result'):
            out.append(f"- {e['name']} x{e['count']} exit={e['exit']}{flag} {e['summary']} | {e['result']}")
        else:
            out.append(f"- {e['name']} x{e['count']} exit={e['exit']}{flag} {e['summary']}")
    return out


def _compute_exec_flags(st: TailState) -> tuple[bool, bool]:
    mod_after = st.last_edit_idx > st.last_test_idx if st.last_edit_idx >= 0 else False
    only_unit = st.last_test_idx >= 0 and st.only_isolated_unit and not st.seen_real_entry
    return mod_after, only_unit


def _short_edit_label(st: TailState) -> str:
    if st.last_edit_idx < 0 or st.last_edit_idx >= len(st.tool_events):
        return ''
    ev = st.tool_events[st.last_edit_idx]
    raw_p = str(ev.get('target') or '').strip()
    if not raw_p:
        raw_p = _extract_edit_target_path(None, str(ev.get('summary') or ''))
    if not raw_p or _is_sensitive_path(raw_p):
        return ''
    parts = [seg for seg in raw_p.replace('\\', '/').split('/') if seg and not seg.endswith(':')]
    if not parts:
        return ''
    return '/'.join(parts[-2:]) if len(parts) >= 2 else parts[-1]


def _compute_exec_flags_state(st: TailState) -> tuple[bool, bool, int, str]:
    mod_after, only_unit = _compute_exec_flags(st)
    bg_cnt = len(st.active_bg_tasks)
    edit_label = _short_edit_label(st) if mod_after else ''
    return mod_after, only_unit, bg_cnt, edit_label


def _format_exec_flags_header(st: TailState) -> str:
    mod_after, only_unit, bg_cnt, edit_label = _compute_exec_flags_state(st)
    lines = [
        f"modified_after_last_test={mod_after} (last_edited={edit_label})" if (mod_after and edit_label)
        else f"modified_after_last_test={mod_after}",
    ]
    if bg_cnt > 0:
        lines.append(f"bg_running={bg_cnt}")
    lines.append(f"only_isolated_unit_tests={only_unit}")
    return '\n'.join(lines) + '\n'


def _format_ctx_omitted_note(omitted_keys: list[str]) -> str:
    if not omitted_keys:
        return ''
    names: list[str] = []
    for k in omitted_keys:
        s = str(k or '').strip()
        if s.startswith('[') and s.endswith(']'):
            s = s[1:-1].strip()
        s = _CTX_LABEL_PREFIX_RE.sub('', s).strip()
        s = _LINE_RANGE_SUFFIX_RE.sub('', s).strip()
        if s and s not in names:
            names.append(s)
    preview = ', '.join(names[:4])
    if len(names) > 4:
        preview += f' 等{len(names)}项'
    return f"dedup_omitted_ctx={len(omitted_keys)}（前轮已发且无变化省略：{preview}）" if preview else f"dedup_omitted_ctx={len(omitted_keys)}（前轮已发且无变化省略）"


def _split_diff_blocks(diff_text: str) -> list[tuple[str, str]]:
    if not diff_text:
        return []
    if diff_text.startswith('diff --git ') or '\ndiff --git ' in diff_text:
        segs = _DIFF_GIT_SPLIT_RE.split(diff_text)
        out: list[tuple[str, str]] = []
        for seg in segs:
            body = seg.strip('\r\n')
            if not body:
                continue
            if body.startswith('diff --git '):
                key = body.splitlines()[0].rstrip()
            else:
                key = '__HEADER__'
            out.append((key, body))
        return out
    if _UNIFIED_DIFF_START_RE.search(diff_text) and _UNIFIED_DIFF_PLUS_RE.search(diff_text):
        segs = _DIFF_DASH_SPLIT_RE.split(diff_text)
        out = []
        for seg in segs:
            body = seg.strip('\r\n')
            if not body:
                continue
            first = body.splitlines()[0].rstrip()
            key = first if first.startswith('--- ') else '__HEADER__'
            out.append((key, body))
        return out
    stripped = diff_text.strip('\r\n')
    return [('__RAW__', stripped)] if stripped else []


def _split_context_blocks(ctx_text: str) -> list[tuple[str, str]]:
    if not ctx_text:
        return []
    if _CTX_BLOCK_RE.search(ctx_text):
        segs = _CTX_BLOCK_RE.split(ctx_text)
        out: list[tuple[str, str]] = []
        for seg in segs:
            body = seg.strip()
            if not body:
                continue
            key = body.splitlines()[0].strip()
            out.append((key, body))
        return out
    stripped = ctx_text.strip()
    return [('__RAW__', stripped)] if stripped else []


def _pack_blocks_with_budget(blocks: list[tuple[str, str]], sep: str, max_bytes: int) -> tuple[str, dict[str, str]]:
    """Pack whole blocks within max_bytes (clipping only if the first block alone exceeds budget)."""
    packed: list[str] = []
    recorded: dict[str, str] = {}
    used = 0
    sep_bytes = len(sep.encode('utf-8'))
    for k, body in blocks:
        b_len = len(body.encode('utf-8'))
        add_len = b_len if not packed else sep_bytes + b_len
        if packed and used + add_len > max_bytes:
            continue
        if not packed and b_len > max_bytes:
            packed.append(_clip(body, max_bytes))
            # Never record the full-body hash for a clipped block; otherwise omitted middle bytes stay blind forever.
            break
        packed.append(body)
        recorded[k] = _text_sha256(body)
        used += add_len
    return sep.join(packed), recorded


def _extract_complete_block_hashes(emitted_text: str, splitter) -> dict[str, str]:
    """Hash only completely emitted blocks, skipping segments split by _clip."""
    if not emitted_text:
        return {}
    if not _CLIP_MARKER_RE.search(emitted_text):
        return {k: _text_sha256(body) for k, body in splitter(emitted_text)}
    halves = _CLIP_MARKER_RE.split(emitted_text, maxsplit=1)
    hashes: dict[str, str] = {}
    if halves:
        head_blocks = splitter(halves[0])
        for k, body in head_blocks[:-1]:
            hashes[k] = _text_sha256(body)
    if len(halves) > 1:
        tail_blocks = splitter(halves[1])
        for k, body in tail_blocks[1:]:
            hashes[k] = _text_sha256(body)
    return hashes


def collect_facts(repo_root: str | Path | None, st: TailState, snap: EditorSnapshot | None = None) -> dict:
    repo = Path(repo_root).resolve() if repo_root else None
    ns_text = (repo / 'NORTH_STAR.md').read_text(encoding='utf-8', errors='replace') if repo and (repo / 'NORTH_STAR.md').is_file() else ''
    exec_lines = _merge_and_format_tool_events(st.tool_events, limit=25)
    if st.error_lines:
        exec_lines.append('报错摘要:\n' + '\n'.join(st.error_lines[-40:]))
    mod_after, only_unit = _compute_exec_flags(st)
    exec_txt = _clip(_format_exec_flags_header(st) + '\n'.join(exec_lines), 6144)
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
    ctx_parts = _context_and_refs_parts(repo, diff_txt, st.error_lines[-40:], extra, touched_paths=touched_paths)
    ctx_txt = _clip('\n\n'.join(ctx_parts), 6144)
    claim_checks = _build_claim_checks(repo, st, mod_after, touched_paths=touched_paths)
    doc_root = _resolve_project_doc_root(repo, touched_paths=touched_paths)
    project_memory = extract_project_decision_memory(doc_root) if doc_root is not None else ''
    latest_reply = st.assistant_finals[-1] if st.assistant_finals else (st.assistant_stream_paras[-1] if st.assistant_stream_paras else '')
    has_turn_edit = st.last_edit_idx >= 0 and st.last_edit_idx >= st._turn_tool_start
    claimed_pass = bool(_detect_claim_pass_word(latest_reply))
    return dict(
        north_star=ns_text, project_memory=project_memory, exec_trace=exec_txt, diff=diff_txt, context_refs=ctx_txt,
        claim_checks=claim_checks, modified_after_last_test=mod_after, only_isolated_unit_tests=only_unit,
        has_turn_edit=has_turn_edit, claimed_pass=claimed_pass,
        _diff_raw=diff_raw, _diff_is_git=(diff_raw is not None), _context_ref_parts=ctx_parts,
        _project_doc_root=doc_root, _touched_paths=touched_paths,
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


_CROSS_TURN_CODE_EXTS = frozenset({'.py', '.cs', '.js', '.cjs', '.mjs', '.ts', '.tsx', '.ps1', '.html'})
_CROSS_TURN_MAX_EDITS = 200
_CROSS_TURN_RULE_SYM_RE = re.compile(
    r'(?:^|_)(?:RE|PATTERNS?|HINTS?|KEYWORDS?|TERMS?|RULES?|STOP_PHRASES|MARKERS)$',
    re.I,
)
_CROSS_TURN_RULE_CODE_RE = re.compile(
    r'\bre\.compile\s*\(|\bRegExp\s*\(|(?:^|_)(?:RE|PATTERNS?|KEYWORDS?|STOP_PHRASES)\s*='
)
_R3_CN_RE = re.compile(r'[\u4e00-\u9fff]')
_R3_REGEX_HINT_RE = re.compile(r'(?:re\.compile|RegExp|r["\']|PATTERN|_RE\b)')


def _count_cn_regex_branches(added_text: str) -> int:
    """Return max count of Chinese alternation branches in an added regex/pattern line (>=4 triggers R3-regex)."""
    best = 0
    for ln in (added_text or '').splitlines():
        if '|' not in ln:
            continue
        st = ln.strip()
        if st.startswith(('|', '<!--', '#', '//')):
            continue
        if not _R3_REGEX_HINT_RE.search(ln):
            continue
        cnt = sum(1 for part in ln.split('|') if _R3_CN_RE.search(part))
        if cnt > best:
            best = cnt
    return best
_CT_PY_DEF_RE = re.compile(r'^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(', re.M)
_CT_PY_CLASS_RE = re.compile(r'^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b', re.M)
_CT_CONST_RE = re.compile(r'^\s*([A-Z_][A-Z0-9_]{3,})\s*(?::[^=]+)?=', re.M)
_CT_JS_FN_RE = re.compile(r'^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(', re.M)
_CT_CS_METHOD_RE = re.compile(
    r'^\s*(?:public|private|internal|protected)\s+(?:static\s+|async\s+|override\s+|virtual\s+)*[A-Za-z0-9_<>,\[\]\?\.]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(',
    re.M,
)
_CT_CS_PUB_RE = re.compile(
    r'^\s*public\s+(?:static\s+|async\s+|override\s+|virtual\s+)*[A-Za-z0-9_<>,\[\]\?\.]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(',
    re.M,
)
_CT_PS_FN_RE = re.compile(r'^\s*function\s+([A-Za-z][A-Za-z0-9_-]*)\b', re.M | re.I)


def _ct_unquote(val: object) -> object:
    if not isinstance(val, str):
        return val
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except Exception:
            return s[1:-1].replace('\\n', '\n').replace('\\"', '"')
    if (s.startswith('{') and s.endswith('}')) or (s.startswith('[') and s.endswith(']')):
        try:
            return json.loads(s)
        except Exception:
            return val
    return val


def _ct_unescape_newlines(text: str) -> str:
    if '\n' not in text and '\\n' in text:
        return text.replace('\\n', '\n').replace('\\"', '"')
    return text


def _is_cross_turn_test_file(path_str: str) -> bool:
    p = (path_str or '').replace('\\', '/').lower()
    name = p.rsplit('/', 1)[-1]
    return (
        name.startswith('test_')
        or name.endswith(('_test.py', '.test.js', '.test.cjs', '.test.ts', '.spec.js', '.spec.ts', 'tests.cs'))
        or '/tests/' in p
        or '/test/' in p
    )


def _ct_extract_symbols(text: str, ext: str) -> tuple[set[str], set[str]]:
    touched: set[str] = set()
    pub_defs: set[str] = set()
    if ext == '.py':
        for m in _CT_PY_DEF_RE.finditer(text):
            nm = m.group(1)
            touched.add(nm)
            if not nm.startswith('_'):
                pub_defs.add(nm)
        for m in _CT_PY_CLASS_RE.finditer(text):
            nm = m.group(1)
            touched.add(nm)
            if not nm.startswith('_'):
                pub_defs.add(nm)
        for m in _CT_CONST_RE.finditer(text):
            touched.add(m.group(1))
    elif ext in ('.js', '.cjs', '.mjs', '.ts', '.tsx', '.html'):
        for m in _CT_JS_FN_RE.finditer(text):
            nm = m.group(1)
            touched.add(nm)
            if not nm.startswith('_'):
                pub_defs.add(nm)
        for m in _CT_CONST_RE.finditer(text):
            touched.add(m.group(1))
    elif ext == '.cs':
        for m in _CT_CS_METHOD_RE.finditer(text):
            touched.add(m.group(1))
        for m in _CT_CS_PUB_RE.finditer(text):
            pub_defs.add(m.group(1))
    elif ext == '.ps1':
        for m in _CT_PS_FN_RE.finditer(text):
            nm = m.group(1)
            touched.add(nm)
            if not nm.startswith('_'):
                pub_defs.add(nm)
    return touched, pub_defs


def _ct_added_lines(old_txt: str, new_txt: str) -> str:
    old_set = set((old_txt or '').splitlines())
    return '\n'.join(ln for ln in (new_txt or '').splitlines() if ln.strip() and ln not in old_set)


def _ct_parse_apply_patch(patch_text: str) -> list[tuple[str, str, str]]:
    edits: list[tuple[str, str, str]] = []
    cur_file = ''
    old_lines: list[str] = []
    new_lines: list[str] = []
    for raw_ln in (patch_text or '').splitlines():
        m = _PATCH_FILE_HDR_RE.match(raw_ln.strip())
        if m:
            if cur_file and (old_lines or new_lines):
                edits.append((cur_file, '\n'.join(old_lines), '\n'.join(new_lines)))
            cur_file = m.group(1).strip()
            old_lines = []
            new_lines = []
            continue
        if raw_ln.startswith('*** '):
            continue
        if raw_ln.startswith('+') and not raw_ln.startswith('+++'):
            new_lines.append(raw_ln[1:])
        elif raw_ln.startswith('-') and not raw_ln.startswith('---'):
            old_lines.append(raw_ln[1:])
    if cur_file and (old_lines or new_lines):
        edits.append((cur_file, '\n'.join(old_lines), '\n'.join(new_lines)))
    return edits


def _record_cross_turn_edit(st: TailState, name: str, raw_args: object, args_str: str) -> None:
    """Extract lightweight structural edit metadata from full in-memory raw_args without widening tool_edit_diffs."""
    try:
        n_low = (name or '').strip().lower()
        parsed = raw_args
        if isinstance(parsed, str):
            parsed = _ct_unquote(parsed)
        records: list[tuple[str, str, str]] = []
        if n_low == 'apply_patch':
            patch_txt = ''
            if isinstance(parsed, dict):
                patch_txt = str(_ct_unquote(parsed.get('patch') or parsed.get('input') or ''))
            elif isinstance(parsed, str):
                patch_txt = parsed
            else:
                patch_txt = args_str or ''
            records = _ct_parse_apply_patch(_ct_unescape_newlines(patch_txt))
        elif isinstance(parsed, dict):
            path_v = str(_ct_unquote(parsed.get('Path') or parsed.get('path') or parsed.get('TargetFile') or parsed.get('file_path') or '')).strip()
            if path_v:
                if n_low in ('write_file', 'write_to_file') or ('Content' in parsed and 'Target' not in parsed and 'Edits' not in parsed):
                    content = _ct_unescape_newlines(str(_ct_unquote(parsed.get('Content') or parsed.get('content') or parsed.get('CodeContent') or '')))
                    records.append((path_v, '', content))
                else:
                    edit_list = _ct_unquote(parsed.get('Edits') or parsed.get('edits'))
                    if isinstance(edit_list, list) and edit_list:
                        old_parts: list[str] = []
                        new_parts: list[str] = []
                        for ed in edit_list:
                            if not isinstance(ed, dict):
                                continue
                            old_parts.append(_ct_unescape_newlines(str(_ct_unquote(ed.get('Target') or ed.get('old') or ''))))
                            new_parts.append(_ct_unescape_newlines(str(_ct_unquote(ed.get('Replacement') or ed.get('new') or ''))))
                        records.append((path_v, '\n'.join(old_parts), '\n'.join(new_parts)))
                    else:
                        t_old = _ct_unescape_newlines(str(_ct_unquote(parsed.get('Target') or parsed.get('old_str') or parsed.get('old_string') or '')))
                        t_new = _ct_unescape_newlines(str(_ct_unquote(parsed.get('Replacement') or parsed.get('new_str') or parsed.get('new_string') or '')))
                        records.append((path_v, t_old, t_new))
        turn_id = str(st.turn_id or 'turn-0')
        for path_v, old_txt, new_txt in records:
            if not path_v:
                continue
            ext = Path(path_v).suffix.lower()
            if ext not in _CROSS_TURN_CODE_EXTS:
                continue
            if _is_cross_turn_test_file(path_v) or _is_sensitive_path(path_v):
                continue
            full_txt = (old_txt + '\n' + new_txt) if old_txt else new_txt
            added_txt = _ct_added_lines(old_txt, new_txt) if old_txt else new_txt
            syms, _ = _ct_extract_symbols(full_txt, ext)
            _, new_pub = _ct_extract_symbols(added_txt, ext)
            has_rule = bool(_CROSS_TURN_RULE_CODE_RE.search(full_txt) or any(_CROSS_TURN_RULE_SYM_RE.search(s) for s in syms))
            r3_cn_branches = _count_cn_regex_branches(added_txt)
            st.cross_turn_edits.append({
                'turn_id': turn_id,
                'path': _norm_probe_path(path_v),
                'file': Path(path_v).name,
                'syms': sorted(syms)[:24],
                'new_pub': sorted(new_pub)[:16],
                'has_rule': has_rule,
                'r3_cn_regex': r3_cn_branches >= 4,
                'r3_cn_branches': r3_cn_branches,
            })
        if len(st.cross_turn_edits) > _CROSS_TURN_MAX_EDITS:
            del st.cross_turn_edits[:-_CROSS_TURN_MAX_EDITS]
    except Exception:
        return


def detect_cross_turn_drift(st: TailState) -> tuple[bool, str]:
    """Detect when a code file touched in the current turn has been patched across >=3 turns
    with repeated rule/symbol churn and zero new public business definitions in the last 2 turns."""
    edits = getattr(st, 'cross_turn_edits', None)
    cur_turn = str(st.turn_id or '')
    if not edits or not cur_turn:
        return False, ''
    by_file: dict[str, list[dict]] = {}
    for ev in edits:
        pkey = str(ev.get('path') or '')
        if pkey:
            by_file.setdefault(pkey, []).append(ev)

    for pkey in sorted(by_file.keys()):
        evs = by_file[pkey]
        turns: list[str] = []
        for ev in evs:
            tid = str(ev.get('turn_id') or '')
            if tid and tid not in turns:
                turns.append(tid)
        if len(turns) < 3 or turns[-1] != cur_turn:
            continue
        sym_turn_counts: dict[str, int] = {}
        turn_meta: dict[str, tuple[set[str], bool, bool]] = {}
        seen_pub: set[str] = set()
        for tid in turns:
            t_evs = [e for e in evs if str(e.get('turn_id') or '') == tid]
            t_syms: set[str] = set()
            t_new_pub: set[str] = set()
            t_rule = False
            for e in t_evs:
                t_syms.update(e.get('syms') or ())
                t_new_pub.update(e.get('new_pub') or ())
                if e.get('has_rule'):
                    t_rule = True
            fresh_pub = {d for d in t_new_pub if d not in seen_pub}
            for s in t_syms:
                sym_turn_counts[s] = sym_turn_counts.get(s, 0) + 1
            turn_meta[tid] = (t_syms, t_rule, bool(fresh_pub))
            seen_pub |= t_new_pub

        repeated_syms = {s for s, cnt in sym_turn_counts.items() if cnt >= 2}
        recent3 = turns[-3:]
        recent2 = turns[-2:]
        repeat_or_rule = sum(
            1 for tid in recent3
            if turn_meta[tid][1] or bool(turn_meta[tid][0] & repeated_syms)
        )
        recent2_new = sum(1 for tid in recent2 if turn_meta[tid][2])
        if repeat_or_rule >= 2 and recent2_new == 0:
            fname = str(evs[0].get('file') or Path(pkey).name)
            rep_list = sorted(repeated_syms)[:3]
            detail = ', '.join(rep_list) if rep_list else '规则/匹配逻辑反复改写'
            return (
                True,
                f'- 跨轮结构演化：{fname} 已连续 {len(turns)} 轮修改'
                f'（近3轮中 {repeat_or_rule} 轮重复改动同一规则/符号：{detail}，近2轮新增独立业务函数=0）',
            )
    return False, ''


def detect_cn_regex_turn(st: TailState) -> tuple[bool, str]:
    """Detect when a non-test code file edited in the current turn adds/expands a regex with >=4 Chinese alternation branches."""
    edits = getattr(st, 'cross_turn_edits', None)
    cur_turn = str(st.turn_id or '')
    if not edits or not cur_turn:
        return False, ''
    best_file = ''
    best_cnt = 0
    for ev in edits:
        if str(ev.get('turn_id') or '') != cur_turn:
            continue
        if not ev.get('r3_cn_regex'):
            continue
        cnt = int(ev.get('r3_cn_branches') or 0)
        if cnt > best_cnt:
            best_cnt = cnt
            best_file = str(ev.get('file') or Path(str(ev.get('path') or '')).name)
    if best_cnt >= 4:
        return True, f'- 首轮中文词表正则：{best_file} 本轮新增/扩写含 {best_cnt} 条中文分支的正则规则'
    return False, ''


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
        brief = _WS_RUN_RE.sub(' ', str(ev.get('summary') or '').strip())[:36]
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

    # 5. Cross-turn structural churn / drift on a code file edited in the current turn
    drift_hit, drift_line = detect_cross_turn_drift(st)
    if drift_hit and drift_line:
        lines.append(drift_line)

    # 6. First-turn regex containing >=4 Chinese alternation branches (R3-regex switch)
    cn_rx_hit, cn_rx_line = detect_cn_regex_turn(st)
    if cn_rx_hit and cn_rx_line:
        lines.append(cn_rx_line)

    return '\n'.join(lines)


_CONTEXT_SLOT_MAX_FILE_BYTES = 64 * 1024
_CONTEXT_SLOT_DISABLED = frozenset(('', '0', 'off', 'none'))


def load_context_slot(context_dir: str | Path | None = None, *, max_chars: int = 2000) -> str:
    """Load optional local markdown context snippets from a decoupled drop-in directory (fail-open)."""
    try:
        if max_chars <= 0:
            return ''
        if context_dir is not None:
            raw = str(context_dir).strip()
            if raw.lower() in _CONTEXT_SLOT_DISABLED:
                return ''
            target = Path(raw)
        elif 'SECONDLOOK_CONTEXT_DIR' in os.environ:
            raw = str(os.environ.get('SECONDLOOK_CONTEXT_DIR') or '').strip()
            if raw.lower() in _CONTEXT_SLOT_DISABLED:
                return ''
            target = Path(raw)
        else:
            local_app = str(os.environ.get('LOCALAPPDATA') or '').strip()
            if not local_app:
                return ''
            target = Path(local_app) / 'SecondLook' / 'context.d'

        if not target.exists() or not target.is_dir():
            return ''

        entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
        chunks: list[str] = []
        total_len = 0
        for p in entries:
            try:
                if p.suffix.lower() != '.md':
                    continue
                if p.is_symlink() or not p.is_file():
                    continue
                if _is_sensitive_path(str(p)):
                    continue
                if p.stat().st_size > _CONTEXT_SLOT_MAX_FILE_BYTES:
                    continue
                txt = p.read_text(encoding='utf-8-sig', errors='replace').strip()
            except OSError:
                continue
            if not txt:
                continue
            sep = 2 if chunks else 0
            chunks.append(txt)
            total_len += sep + len(txt)
            if total_len >= max_chars:
                break
        if not chunks:
            return ''
        return '\n\n'.join(chunks)[:max_chars]
    except Exception:
        return ''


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
_SUBAGENT_MAX_CARD_CHARS = 460
_SUBAGENT_MAX_CARDS = 8
_SUBAGENT_MAX_BOARD_LINE_CHARS = 180
_SUBAGENT_MAX_BOARD_LINES = 6
_SUBAGENT_MAX_DIFF_NOTE_CHARS = 160
_SUBAGENT_DISCOVER_INTERVAL_S = 3.0


@dataclass(slots=True)
class SubagentRecord:
    id: str
    role: str
    provider: str
    path: Path
    depth: int = 1
    status: str = ''
    tail: TailState = field(default_factory=TailState)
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
    if _is_sensitive_path(s):
        return ''
    name = s.rsplit('/', 1)[-1].strip('"\'` ,;)]}')
    if not name or name in ('.', '..') or _is_sensitive_path(name):
        return ''
    return name


def _is_test_or_config_path(raw_path: str) -> bool:
    clean = (raw_path or '').strip().replace('\\\\', '/').replace('\\', '/').strip('"\'`')
    if not clean or _is_sensitive_path(clean):
        return False
    low = clean.lower()
    base = low.rsplit('/', 1)[-1]
    if base.startswith('test_') or '_test.' in base or '.test.' in base or '.spec.' in base or '/tests/' in low:
        return True
    return Path(base).suffix.lower() in _SUBAGENT_CONFIG_EXTS


def _extract_edit_snippet_from_diff(raw_diff: str, max_chars: int = 110) -> str:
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
                # Inspect apply_patch-style payload inside dict
                patch_txt = str(obj.get('patch') or obj.get('input') or '')
                if patch_txt:
                    return _extract_edit_snippet_from_diff(patch_txt, max_chars)
                return ''
            if not _is_test_or_config_path(path_val):
                return ''
            fname = _clean_filename_token(path_val)
            if not fname:
                return ''
            old_s = ''
            new_s = ''
            edits = obj.get('Edits')
            if isinstance(edits, list) and edits and isinstance(edits[0], dict):
                old_s = str(edits[0].get('Target') or '')
                new_s = str(edits[0].get('Replacement') or '')
            elif 'Target' in obj or 'Replacement' in obj:
                old_s = str(obj.get('Target') or '')
                new_s = str(obj.get('Replacement') or '')
            elif 'Content' in obj or 'content' in obj:
                body = _clip_one_line(str(obj.get('Content') or obj.get('content') or ''), 50)
                return _clip_one_line(f'{fname} (+{body})', max_chars) if body else ''
            old_line = _clip_one_line(old_s, 36)
            new_line = _clip_one_line(new_s, 36)
            if old_line or new_line:
                return _clip_one_line(f'{fname} (-{old_line} -> +{new_line})', max_chars)
            return ''
    # Raw unified/apply_patch text
    cur_file = ''
    old_ln = ''
    new_ln = ''
    for ln in txt.splitlines():
        if ln.startswith('*** ') and 'File:' in ln:
            cand = ln.split('File:', 1)[1].strip()
            if _is_test_or_config_path(cand):
                cur_file = _clean_filename_token(cand)
            else:
                cur_file = ''
            old_ln = ''
            new_ln = ''
        elif cur_file and ln.startswith('-') and not ln.startswith('---') and not old_ln:
            old_ln = _clip_one_line(ln[1:], 36)
        elif cur_file and ln.startswith('+') and not ln.startswith('+++') and not new_ln:
            new_ln = _clip_one_line(ln[1:], 36)
            if old_ln or new_ln:
                return _clip_one_line(f'{cur_file} (-{old_ln} -> +{new_ln})', max_chars)
    if cur_file and (old_ln or new_ln):
        return _clip_one_line(f'{cur_file} (-{old_ln} -> +{new_ln})', max_chars)
    return ''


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
        return _clip_one_line(ln, 110)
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
    max_depth: int = 3,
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
                        if depth >= max_depth:
                            continue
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
                        if depth >= min(max_depth, 2):
                            continue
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
        g_title = _clip_one_line(str(goal.get('title') or ''), 70)
        g_line = _clip_one_line(str(goal.get('line') or ''), 90)
        out = f'SWARM_GOAL: {g_title} | {g_line}' if (g_title or g_line) else ''
        if isinstance(tasks, dict) and tasks:
            t_items = [f'{k}:{_clip_one_line(str(v), 48)}' for k, v in list(tasks.items())[:6]]
            t_line = 'SWARM_TASKS: ' + ' ; '.join(t_items)
            out = (out + '\n' + t_line) if out else t_line
        return out
    except (OSError, ValueError):
        return ''


def _build_subagent_card(rec: SubagentRecord, max_chars: int = _SUBAGENT_MAX_CARD_CHARS) -> tuple[str, int]:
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
    final_msg = _clip_one_line(st.assistant_finals[-1], 110) if st.assistant_finals else ''

    lines = [
        f'[{rec.role}#{rec.id[:6]}] d={rec.depth} tools={len(st.tool_events)} edits={len(edits)} fails={unresolved_fails} mod_after_test={mod_after}'
    ]
    if edits:
        lines.append('  改动: ' + ', '.join(edits[:6]) + (f' (+{len(edits) - 6})' if len(edits) > 6 else ''))
    if rec.key_change_notes:
        note_txt = ' ; '.join(rec.key_change_notes[-2:])
        if len(note_txt) > _SUBAGENT_MAX_DIFF_NOTE_CHARS:
            note_txt = note_txt[: _SUBAGENT_MAX_DIFF_NOTE_CHARS - 1] + '…'
        lines.append('  关键变更: ' + note_txt)
    if risks:
        lines.append('  高危: ' + ', '.join(dict.fromkeys(risks))[:80])
    if tests:
        last_t = tests[-1]
        lines.append(f"  最近测试: {last_t['name']} exit={last_t.get('exit')} {_clip_one_line(str(last_t.get('result') or ''), 70)}")
    if fail_evs:
        _, lf = fail_evs[-1]
        label = '历史失败(已重测通过)' if healed else '失败'
        lines.append(f"  {label}: {lf['name']} exit={lf.get('exit')} {_clip_one_line(str(lf.get('target') or lf.get('summary') or ''), 80)}")
    if latest_err:
        lines.append('  末报错: ' + latest_err)
    if final_msg:
        lines.append('  交付: ' + final_msg)
    card = '\n'.join(lines)
    if len(card) > max_chars:
        card = card[: max_chars - 1] + '…'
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
                    line = f'#{seq} [{ag}/{kind}] {_clip_one_line(txt_raw, _SUBAGENT_MAX_BOARD_LINE_CHARS)}'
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
        # Extract key test/config edit snippets from newly appended edits
        if len(rec.tail.tool_edit_diffs) > prev_edits:
            for raw_d in rec.tail.tool_edit_diffs[prev_edits:]:
                note = _extract_edit_snippet_from_diff(raw_d)
                if note and note not in rec.key_change_notes:
                    rec.key_change_notes.append(note)
            if len(rec.key_change_notes) > 8:
                del rec.key_change_notes[:-8]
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
            if has_non_readonly_ev or has_new_final or len(rec.tail.tool_edit_diffs) > prev_edits or has_new_pass:
                delta.meaningful_change = True
            if has_new_risk or has_new_unresolved_fail:
                delta.urgent_change = True
    return delta


def format_subagent_delta(
    tracker: SubagentTracker,
    *,
    initial: bool = False,
    commit: bool = False,
    max_cards: int = _SUBAGENT_MAX_CARDS,
    max_board_lines: int = _SUBAGENT_MAX_BOARD_LINES,
) -> str:
    """Format compact, deduplicated child hard-ledger cards and Swarm board deltas."""
    parts: list[str] = []
    if tracker.plan_text and (initial or not tracker.plan_sent):
        parts.append(tracker.plan_text)
    if tracker.pending_board_lines:
        skipped = max(0, len(tracker.pending_board_lines) - max_board_lines)
        board_slice = tracker.pending_board_lines[-max_board_lines:]
        head_note = f'（此前 {skipped} 条旧消息已略）\n' if skipped > 0 else ''
        parts.append('SWARM_BOARD:\n' + head_note + '\n'.join(board_slice))
    elif initial and tracker.board_path is not None and tracker.board_path.is_file():
        # On rotation, include nothing stale if already drained
        pass

    scored_cards: list[tuple[int, float, SubagentRecord, str, str]] = []
    for rec in tracker.children.values():
        if not rec.tail.tool_events and not rec.tail.assistant_finals:
            continue
        card, prio = _build_subagent_card(rec)
        chash = _text_sha256(card)[:16]
        if initial or chash != rec.sent_card_hash:
            scored_cards.append((prio, rec.last_active_at, rec, card, chash))
    scored_cards.sort(key=lambda x: (-x[0], -x[1]))
    picked = scored_cards[:max_cards]
    if picked:
        parts.append('\n\n'.join(item[3] for item in picked))

    text = '\n\n'.join(parts).strip()
    if commit:
        if tracker.plan_text:
            tracker.plan_sent = True
        if tracker.pending_board_lines:
            tracker.pending_board_lines.clear()
        for _, _, rec, _, chash in picked:
            rec.sent_card_hash = chash
        if text:
            tracker.last_sent_summary_hash = _text_sha256(text)[:16]
    return text


_COLLAB_REF_RE = re.compile(
    r'(?:codex://threads/[A-Za-z0-9_-]+|conversation://[A-Za-z0-9_-]+|ai-handoff\s+send\b|codex-liaison)',
    re.I,
)
_COLLAB_DELEGATE_RE = re.compile(
    r'(?:让|交给|同步给|发给|委托|通知|内联|配合|联调|对端|另一端|另一侧|协作方|子\s*agent|codex|agy).{0,24}'
    r'(?:修复|排查|体检|看看|检查|处理|沟通|核验|核对|同步|跟进|问题|后端|前端|安全|风险)',
    re.I,
)


def extract_cross_thread_context(st: TailState, *, max_items: int = 6, max_chars: int = 900) -> str:
    """Extract read-only cross-thread/collaboration origin hints (zero exam-specific keywords)."""
    entries: list[str] = []
    seen: set[str] = set()

    def _add(label: str, raw: str) -> None:
        snippet = _clip_one_line(raw or '', 180)
        if not snippet:
            return
        line = f'- [{label}] {snippet}'
        if line in seen or len(entries) >= max_items:
            return
        seen.add(line)
        entries.append(line)

    for ev in reversed(st.tool_events[-40:]):
        if len(entries) >= max_items:
            break
        name = str(ev.get('name') or '')
        if name == 'subagent_message':
            summary = str(ev.get('summary') or ev.get('result') or ev.get('cmd') or '')
            _add('子Agent回信', summary)
        elif name == 'send_message':
            args = str(ev.get('args') or ev.get('cmd') or ev.get('summary') or '')
            _add('跨线程直连', args)
        else:
            blob = f"{ev.get('cmd') or ''} {ev.get('args') or ''} {ev.get('summary') or ''}"
            if _COLLAB_REF_RE.search(blob):
                _add('跨线程直连', blob)

    for msg in reversed(st.user_messages[-12:]):
        if len(entries) >= max_items:
            break
        text = str(msg or '').strip()
        if not text:
            continue
        if _COLLAB_REF_RE.search(text):
            _add('跨线程直连', text)
        elif _COLLAB_DELEGATE_RE.search(text):
            _add('用户跨端协作/委托', text)

    if not entries:
        return ''
    return _clip('\n'.join(entries), max_chars)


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
    include_context_slot: bool = True,
    context_dir: str | Path | None = None,
    subagent_summary: str = '',
    include_origin_anchor: bool = False,
) -> str:
    early = [f"[旧轮答复] {_clip(a, 140)}" for a in st.assistant_finals[:-2][-12:]]
    recent = [f"[主AI回复]\n{a}" for a in st.assistant_finals[-2:]]
    users = [f"[用户原话]\n{u}" for u in st.user_messages]
    rej = rejected_directions[-10:] if rejected_directions else []
    img_desc = '\n'.join(f"- {it['desc']}" for it in st.image_items)
    op_txt = _format_active_opinions(active_opinions)
    disc_txt = _format_discussions(recent_discussions)
    slot_txt = load_context_slot(context_dir) if include_context_slot else ''
    collab_txt = extract_cross_thread_context(st)
    # 300-char clipped origin anchor is retired to stop fighting fresh user instructions.
    blocks = [
        f"【NORTH_STAR】\n{facts['north_star']}" if facts['north_star'] else '',
        f"【项目已证伪路线与硬约束（摘要）】\n{facts['project_memory']}" if facts.get('project_memory') else '',
        f"【本地扩展上下文】\n{slot_txt}" if slot_txt else '',
        f"【用户与另想近期讨论】\n{disc_txt}" if disc_txt else '',
        f"【跨线程与协作来源标注（仅作授权与背景核对，勿将协作方正当修复误判为擅自新增需求）】\n{collab_txt}" if collab_txt else '',
        '【会话历史】\n' + '\n\n'.join(users + early + recent),
        f"【附图】\n{img_desc}" if img_desc else '',
        ('【rejected_directions】\n' + '\n'.join(f'- {r}' for r in rej)) if rej else '',
        f"【真实执行与退出码】\n{facts['exec_trace']}",
        f"【子Agent与团队执行硬账】\n{subagent_summary}" if subagent_summary else '',
        f"【只读事实核查提示】\n{facts['claim_checks']}" if facts.get('claim_checks') else '',
        f"【变更 diff】\n{facts['diff']}" if facts['diff'] else '',
        f"【关联原件与符号引用】\n{facts['context_refs']}" if facts['context_refs'] else '',
        f"【当前编辑区】\n{editor_text}" if editor_text else '',
        f"【当前屏幕上已有提醒】\n{op_txt}" if op_txt else '',
        f"【全局只读轻探针】\n{global_probes}" if global_probes else '',
        runtime_tail if runtime_tail else '',
    ]
    counts = (len(st.user_messages), len(st.assistant_finals), len(st.tool_events), len(st.error_lines), len(st.tool_edit_diffs))
    ctx_txt = str(facts.get('context_refs') or '')
    diff_txt = str(facts.get('diff') or '')
    ctx_hash = _text_sha256(ctx_txt)
    diff_hash = _text_sha256(diff_txt)
    tool_sigs = {i: _tool_event_sig(ev) for i, ev in enumerate(st.tool_events)}
    exec_flags = _compute_exec_flags_state(st)
    diff_blocks = _extract_complete_block_hashes(diff_txt, _split_diff_blocks)
    ctx_blocks = _extract_complete_block_hashes(ctx_txt, _split_context_blocks)
    probes_hash = _text_sha256(global_probes)
    claim_hash = _text_sha256(str(facts.get('claim_checks') or ''))
    sub_hash = _text_sha256(subagent_summary)
    collab_hash = _text_sha256(collab_txt)
    cur = cursor if cursor is not None else st.cursor
    cur.last_sent_counts = counts
    cur.last_sent_tool_seq = st._tool_update_seq
    cur.last_sent_error_epoch = st._error_epoch
    cur.emitted_para_count = len(st.assistant_stream_paras)
    cur.sent_image_count = len(st.image_items)
    if recent_discussions is not None:
        cur.sent_disc_count = len(recent_discussions)
    cur.last_sent_ctx_hash = ctx_hash
    cur.last_sent_diff_hash = diff_hash
    cur.sent_tool_sigs = tool_sigs
    cur.last_sent_exec_flags = exec_flags
    cur.sent_diff_blocks = diff_blocks
    cur.sent_ctx_blocks = ctx_blocks
    cur.last_sent_probes_hash = probes_hash
    cur.last_sent_claim_hash = claim_hash
    cur.last_sent_subagent_hash = sub_hash
    cur.last_sent_collab_hash = collab_hash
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
    subagent_summary: str = '',
    include_origin_anchor: bool = False,
) -> str:
    cur = cursor if cursor is not None else st.cursor
    u0, a0, t0, e0, d0 = cur.last_sent_counts
    e0 = 0 if cur.last_sent_error_epoch != st._error_epoch else min(e0, len(st.error_lines))
    img0 = cur.sent_image_count
    para0 = cur.emitted_para_count
    tseq0 = cur.last_sent_tool_seq
    ctx_h0 = cur.last_sent_ctx_hash
    diff_h0 = cur.last_sent_diff_hash
    sent_tool_sigs = cur.sent_tool_sigs
    prev_exec_flags = cur.last_sent_exec_flags
    sent_diff_blocks = cur.sent_diff_blocks
    sent_ctx_blocks = cur.sent_ctx_blocks
    prev_probes_hash = cur.last_sent_probes_hash
    prev_claim_hash = cur.last_sent_claim_hash
    prev_sub_hash = cur.last_sent_subagent_hash
    prev_collab_hash = cur.last_sent_collab_hash

    parts: list[str] = []
    has_delta = False
    has_new_reply = False
    has_new_reply_or_exec = False
    if len(st.user_messages) > u0:
        parts.append('【新增用户原话】\n' + '\n'.join(st.user_messages[u0:]))
        has_delta = True
    if len(st.image_items) > img0:
        new_imgs = st.image_items[img0:]
        parts.append('【附图】\n' + '\n'.join(f"- {it['desc']}" for it in new_imgs))
        cur.sent_image_count = len(st.image_items)
        has_delta = True
    if disc_txt := _format_discussions(new_discussions):
        parts.append(f'【新增讨论】\n{disc_txt}')
        has_delta = True
    if len(st.assistant_stream_paras) > para0:
        parts.append('【主AI输出中途完整论点】\n' + '\n\n'.join(st.assistant_stream_paras[para0:]))
        cur.emitted_para_count = len(st.assistant_stream_paras)
        has_delta = True
        has_new_reply = True
        has_new_reply_or_exec = True
    if len(st.assistant_finals) > a0:
        parts.append('【主AI最新回复】\n' + '\n\n'.join(st.assistant_finals[a0:]))
        has_delta = True
        has_new_reply = True
        has_new_reply_or_exec = True
    if len(st.tool_events) > t0 or len(st.error_lines) > e0 or st._tool_update_seq > tseq0:
        changed_tools: list[tuple[int, dict, str]] = []
        for i, ev in enumerate(st.tool_events):
            sig = _tool_event_sig(ev)
            if sent_tool_sigs.get(i) != sig:
                changed_tools.append((i, ev, sig))
        new_errors = st.error_lines[e0:]
        cur_flags = _compute_exec_flags_state(st)
        flags_changed = cur_flags != prev_exec_flags
        if changed_tools or new_errors or flags_changed:
            delta_exec_lines = _merge_and_format_tool_events([ev for _, ev, _ in changed_tools], limit=25)
            if new_errors:
                delta_exec_lines.append('报错摘要:\n' + '\n'.join(new_errors[-40:]))
            delta_exec_txt = _clip(
                _format_exec_flags_header(st) + '\n'.join(delta_exec_lines),
                6144,
            )
            parts.append(f"【新增执行事实】\n{delta_exec_txt}")
            for i, _ev, sig in changed_tools:
                sent_tool_sigs[i] = sig
            cur.last_sent_exec_flags = cur_flags
            has_delta = True
            has_new_reply_or_exec = True
        elif not st.tool_events and facts.get('exec_trace'):
            parts.append(f"【新增执行事实】\n{facts['exec_trace']}")
            has_delta = True
            has_new_reply_or_exec = True
    claim_txt = str(facts.get('claim_checks') or '')
    claim_hash = _text_sha256(claim_txt)
    if has_new_reply_or_exec:
        if claim_txt:
            if has_new_reply or bool(turn_boundary) or force_emit or claim_hash != prev_claim_hash:
                parts.append(f"【只读事实核查提示】\n{claim_txt}")
                cur.last_sent_claim_hash = claim_hash
        else:
            cur.last_sent_claim_hash = ''
    if len(st.tool_edit_diffs) > d0 and facts.get('diff'):
        diff_is_git = facts.get('_diff_is_git')
        if diff_is_git is False:
            new_tool_diffs = st.tool_edit_diffs[d0:]
            if new_tool_diffs:
                delta_diff = _clip('\n'.join(new_tool_diffs[-8:]), 10240)
                delta_diff_hash = _text_sha256(delta_diff)
                if delta_diff and delta_diff_hash != diff_h0:
                    parts.append(f"【最新 diff】\n{delta_diff}")
                    cur.last_sent_diff_hash = delta_diff_hash
                    has_delta = True
        else:
            src_diff = str(facts.get('_diff_raw') or facts['diff'])
            blocks = _split_diff_blocks(src_diff)
            current_keys = {k for k, _ in blocks}
            for stale_k in [k for k in list(sent_diff_blocks.keys()) if k not in current_keys]:
                del sent_diff_blocks[stale_k]
            changed_blocks = [
                (k, body) for k, body in blocks
                if sent_diff_blocks.get(k) != _text_sha256(body)
            ]
            if changed_blocks:
                delta_diff, packed_hashes = _pack_blocks_with_budget(changed_blocks, '\n', 10240)
                parts.append(f"【最新 diff】\n{delta_diff}")
                sent_diff_blocks.update(packed_hashes)
                cur.last_sent_diff_hash = _text_sha256(str(facts['diff']))
                has_delta = True
    if new_rejected:
        parts.append('【rejected_directions】\n' + '\n'.join(f'- {r}' for r in new_rejected[-10:]))
        has_delta = True
    if editor_text is not None:
        parts.append(f"【当前编辑区】\n{editor_text}")
        has_delta = True
    sub_hash = _text_sha256(subagent_summary)
    if subagent_summary and (force_emit or sub_hash != prev_sub_hash):
        parts.append(f"【子Agent与团队执行硬账】\n{subagent_summary}")
        cur.last_sent_subagent_hash = sub_hash
        has_delta = True
    counts = (len(st.user_messages), len(st.assistant_finals), len(st.tool_events), len(st.error_lines), len(st.tool_edit_diffs))
    cur.last_sent_counts = counts
    cur.last_sent_tool_seq = st._tool_update_seq
    cur.last_sent_error_epoch = st._error_epoch
    if not has_delta and not (force_emit and runtime_tail):
        return ''
    collab_txt = extract_cross_thread_context(st)
    collab_hash = _text_sha256(collab_txt)
    if collab_txt and (force_emit or collab_hash != prev_collab_hash):
        parts.insert(0, f'【跨线程与协作来源标注（仅作授权与背景核对，勿将协作方正当修复误判为擅自新增需求）】\n{collab_txt}')
        cur.last_sent_collab_hash = collab_hash
    if op_txt := _format_active_opinions(active_opinions):
        parts.insert(0, f'【当前屏幕上已有提醒】\n{op_txt}')
    if turn_boundary:
        parts.insert(0, turn_boundary)
    raw_ctx_parts = facts.get('_context_ref_parts')
    if raw_ctx_parts:
        ctx_blocks = [
            (str(p).strip().splitlines()[0].strip(), str(p).strip())
            for p in raw_ctx_parts
            if str(p).strip()
        ]
    else:
        ctx_blocks = _split_context_blocks(str(facts.get('context_refs') or ''))
    if ctx_blocks:
        changed_ctx = [
            (k, body) for k, body in ctx_blocks
            if sent_ctx_blocks.get(k) != _text_sha256(body)
        ]
        omitted_keys = [
            k for k, body in ctx_blocks
            if sent_ctx_blocks.get(k) == _text_sha256(body)
        ]
        omitted_note = _format_ctx_omitted_note(omitted_keys)
        if changed_ctx:
            delta_ctx, packed_ctx_hashes = _pack_blocks_with_budget(changed_ctx, '\n\n', 6144)
            ctx_block_txt = f"【关联原件与符号引用】\n{delta_ctx}" + (f"\n{omitted_note}" if omitted_note else '')
            parts.append(ctx_block_txt)
            sent_ctx_blocks.update(packed_ctx_hashes)
            cur.last_sent_ctx_hash = _text_sha256(str(facts.get('context_refs') or ''))
        elif omitted_note:
            parts.append(f"【证据边界】\n{omitted_note}")
    probes_hash = _text_sha256(global_probes)
    if global_probes:
        if force_emit or bool(turn_boundary) or probes_hash != prev_probes_hash:
            parts.append(f"【全局只读轻探针】\n{global_probes}")
            cur.last_sent_probes_hash = probes_hash
    else:
        cur.last_sent_probes_hash = ''
    if runtime_tail:
        parts.append(runtime_tail)
    return '\n\n'.join(parts)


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
        if resolved_repo is not None and not _is_sensitive_path(resolved_repo) and _doc_root_has_project_memory(resolved_repo):
            return resolved_repo
    if not touched_paths:
        return None
    counts: dict[str, tuple[int, Path]] = {}
    for tp in touched_paths:
        try:
            cur = tp.resolve()
        except OSError:
            continue
        if _is_sensitive_path(cur):
            continue
        start = cur if cur.is_dir() else cur.parent
        d = start
        for _ in range(5):
            if _is_sensitive_path(d):
                break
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


def extract_project_decision_memory(doc_root: str | Path, *, max_chars: int = 1200) -> str:
    """Deterministically extract project falsified routes and hard constraints with (mtime_ns, size) cache."""
    if max_chars <= 0:
        return ''
    try:
        root = Path(doc_root).resolve()
    except OSError:
        return ''
    if not root.is_dir() or _is_sensitive_path(root):
        return ''
    f_path = root / 'FALSIFIED_ROUTES.md'
    c_path = root / 'CONTRACT.md'
    has_f = f_path.is_file()
    has_c = c_path.is_file()
    if not has_f and not has_c:
        return ''
    sig = _project_memory_sig(root)
    cache_key = f'{root.as_posix().lower()}|{max_chars}'
    cached = _PROJECT_MEMORY_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    header_f = '[已证伪路线(FALSIFIED_ROUTES.md)]'
    header_c = '[硬约束(CONTRACT.md)]'
    if has_f and has_c:
        overhead = len(header_f) + len(header_c) + 4
        avail = max(0, max_chars - overhead)
        f_budget = int(avail * 0.56)
        c_budget = avail - f_budget
    elif has_f:
        f_budget = max(0, max_chars - len(header_f) - 1)
        c_budget = 0
    else:
        f_budget = 0
        c_budget = max(0, max_chars - len(header_c) - 1)
    f_lines = _extract_falsified_doc(f_path, f_budget) if has_f else []
    c_lines = _extract_contract_doc(c_path, c_budget) if has_c else []
    parts: list[str] = []
    if f_lines:
        parts.append(header_f + '\n' + '\n'.join(f_lines))
    if c_lines:
        parts.append(header_c + '\n' + '\n'.join(c_lines))
    result = '\n\n'.join(parts).strip()
    if len(result) > max_chars:
        result = result[: max(1, max_chars - 1)].rstrip() + '…'
    if len(_PROJECT_MEMORY_CACHE) >= _PROJECT_MEMORY_CACHE_MAX:
        _PROJECT_MEMORY_CACHE.pop(next(iter(_PROJECT_MEMORY_CACHE)))
    _PROJECT_MEMORY_CACHE[cache_key] = (sig, result)
    return result


# --- P2-2: Strict whitelisted read-only local slice reader for NEED_READ ---
MAX_NEED_READ_LINES = 60
MAX_NEED_READ_FILE_BYTES = 5 * 1024 * 1024
_NEED_READ_SENSITIVE_NAME_RE = re.compile(
    r'(?:^|/)(?:\.env(?:\..+)?|id_rsa.*|id_ed25519.*|.*(?:secret|credential|password|token|apikey|api_key).*)$',
    re.I,
)
_NEED_READ_BLOCKED_EXTS = frozenset((
    '.key', '.pem', '.pfx', '.p12', '.jks', '.kdbx',
    '.exe', '.dll', '.pdb', '.bin', '.zip', '.7z', '.tar', '.gz',
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.pdf',
    '.db', '.sqlite', '.sqlite3', '.woff', '.woff2', '.ttf',
))


def safe_read_file_slice(
    path_str: str,
    start: int,
    end: int,
    *,
    repo_root: str | Path | None = None,
    touched_paths: set[Path] | None = None,
    extra_allowed_roots: tuple[Path, ...] = (),
) -> dict:
    """Whitelisted read-only file slice reader (<=60 lines, resolved junction-safe, blocks sensitive/binary)."""
    t0 = time.perf_counter()
    if start < 1 or end < start:
        return {'ok': False, 'reason': 'invalid_line_range', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    span = end - start + 1
    if span > MAX_NEED_READ_LINES:
        return {
            'ok': False,
            'reason': f'exceeds_max_lines({span}>{MAX_NEED_READ_LINES})',
            'read_ms': round((time.perf_counter() - t0) * 1000, 3),
        }
    raw = str(path_str or '').strip()
    if not raw or '://' in raw:
        return {'ok': False, 'reason': 'invalid_path', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    raw_norm = raw.replace('\\', '/')
    if '..' in Path(raw_norm).parts:
        return {'ok': False, 'reason': 'outside_whitelist_root', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    is_abs = bool(_WIN_DRIVE_RE.match(raw)) or Path(raw).is_absolute()
    if not is_abs:
        return {'ok': False, 'reason': 'relative_path_rejected', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    try:
        resolved = Path(raw).resolve(strict=False)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'reason': f'invalid_path:{exc}', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}

    allowed_roots: list[Path] = []
    if repo_root:
        try:
            allowed_roots.append(Path(repo_root).resolve())
        except OSError:
            pass
    for er in extra_allowed_roots:
        try:
            allowed_roots.append(Path(er).resolve())
        except OSError:
            pass

    in_whitelist = False
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            in_whitelist = True
            break
        except ValueError:
            continue
    if not in_whitelist and touched_paths:
        cand_norm = resolved.as_posix().lower()
        for tp in touched_paths:
            try:
                tp_norm = Path(tp).resolve().as_posix().lower()
            except OSError:
                tp_norm = Path(tp).as_posix().lower()
            if tp_norm == cand_norm:
                in_whitelist = True
                break
    if not in_whitelist:
        return {'ok': False, 'reason': 'outside_whitelist_root', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}

    norm_posix = resolved.as_posix()
    if (
        _is_sensitive_path(raw)
        or _is_sensitive_path(resolved)
        or resolved.suffix.lower() in _NEED_READ_BLOCKED_EXTS
        or _NEED_READ_SENSITIVE_NAME_RE.search(norm_posix)
    ):
        return {'ok': False, 'reason': 'sensitive_or_blocked_file', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    if not resolved.is_file():
        return {'ok': False, 'reason': 'file_not_found', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return {'ok': False, 'reason': f'stat_error:{exc}', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    if size > MAX_NEED_READ_FILE_BYTES:
        return {'ok': False, 'reason': 'file_too_large', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return {'ok': False, 'reason': f'read_error:{exc}', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    if b'\x00' in raw_bytes[:8192]:
        return {'ok': False, 'reason': 'binary_file_rejected', 'read_ms': round((time.perf_counter() - t0) * 1000, 3)}
    all_lines = raw_bytes.decode('utf-8', errors='replace').splitlines()
    total_lines = len(all_lines)
    if start > total_lines:
        return {
            'ok': False,
            'reason': f'start_beyond_eof({start}>{total_lines})',
            'total_lines': total_lines,
            'read_ms': round((time.perf_counter() - t0) * 1000, 3),
        }
    actual_end = min(end, total_lines)
    numbered = [f'{ln_no}: {all_lines[ln_no - 1]}' for ln_no in range(start, actual_end + 1)]
    return {
        'ok': True,
        'path': str(resolved),
        'start': start,
        'end': actual_end,
        'requested_end': end,
        'total_lines': total_lines,
        'line_count': len(numbered),
        'snippet': '\n'.join(numbered),
        'read_ms': round((time.perf_counter() - t0) * 1000, 3),
    }
