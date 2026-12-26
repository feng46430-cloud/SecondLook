"""Unified data models and stdlib-only deterministic extractors for native surge context."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Callable


@dataclass
class NativeSnapshot:
    platform: str
    sig: tuple
    env: EnvContext
    events: list[SurgeEvent]
    user_msgs: list[tuple[str, str]]
    turn_id: str
    u_num: str
    default_u_num: str
    pull_handle: Callable[[str], dict]
    extra_north_star: str = ''


@dataclass(slots=True)
class EnvContext:
    platform: str = ''           # 'agy' | 'codex'
    session_id: str = ''
    title: str = ''
    cwd: str = ''
    model: str = ''
    sandbox_policy: str = ''
    approval_mode: str = ''
    parent_id: str = ''
    children: list[str] = field(default_factory=list)
    memory_summary: str = ''
    queued_messages: list[str] = field(default_factory=list)
    goal_status: str = ''

    def digest_hash(self) -> str:
        payload = json.dumps({
            'platform': self.platform,
            'cwd': self.cwd,
            'model': self.model,
            'sandbox_policy': self.sandbox_policy,
            'approval_mode': self.approval_mode,
            'parent_id': self.parent_id,
            'children': sorted(self.children),
            'goal_status': self.goal_status,
            'memory_summary': self.memory_summary,
            'queued_messages': self.queued_messages,
        }, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]

    def render(self) -> str:
        parts: list[str] = []
        if self.cwd:
            parts.append(f'目录 {strip_win_extended_prefix(self.cwd)}')
        if self.sandbox_policy or self.approval_mode:
            pol = '/'.join(x for x in (self.sandbox_policy, self.approval_mode) if x)
            parts.append(f'权限 {pol}')
        if self.model:
            parts.append(f'模型 {self.model}')
        if self.parent_id:
            parts.append(f'父会话 {self.parent_id[:8]}')
        if self.children:
            parts.append(f'子代理 {len(self.children)} 个（{", ".join(c[:8] for c in self.children[:5])}）')
        else:
            parts.append('无子代理')
        lines = ['【原生环境脉络】' + ('｜'.join(parts) if parts else '默认')]
        if self.memory_summary:
            lines.append('跨会话记忆：' + _one_line(self.memory_summary, 240))
        if self.queued_messages:
            lines.append(f'待执行排队消息（{len(self.queued_messages)}）：' + _one_line(self.queued_messages[0], 140))
        return '\n'.join(lines)


@dataclass(slots=True)
class SurgeEvent:
    seq: int
    ts: str                      # short HH:MM:SS display string
    kind: str
    handle: str                  # e.g. 'step#1229' | 'item#exec-xxx' | 'task-1240.log'
    turn_id: str
    u_num: str                   # e.g. 'U149' | 'Turn 1'
    title: str
    detail: str = ''
    high_risk: bool = False
    risk_tags: tuple[str, ...] = ()
    exit_code: int | None = None
    duration_ms: int | None = None
    is_error: bool = False
    is_readonly: bool = False
    pull_ref: str = ''
    readonly_path: str = ''
    readonly_range: str = ''
    readonly_anchor: str = ''
    raw_line_idx: int | None = None
    ts_ms: float | None = None
    truncated: bool = False
    pending: bool = False
    stable_key: str = ''


@dataclass(slots=True)
class RhythmStats:
    u_num: str = ''
    elapsed_s: float = 0.0
    tool_steps: int = 0
    edit_steps: int = 0
    consec_errors: int = 0
    stop_hook_count: int = 0
    last_nudge_steps_ago: int | None = None
    compaction_count: int = 0
    pull_handles: list[str] = field(default_factory=list)

    def render(self) -> str:
        dur = _fmt_duration(self.elapsed_s)
        parts = [
            f'耗时 {dur}',
            f'工具 {self.tool_steps} 步（改盘 {self.edit_steps}）',
            f'连续失败 {self.consec_errors}',
        ]
        if self.stop_hook_count > 0:
            parts.append(f'拦停 {self.stop_hook_count}')
        if self.compaction_count > 0:
            parts.append(f'失忆压缩 {self.compaction_count}')
        if self.last_nudge_steps_ago is not None:
            parts.append(f'距上次轻拍已过 {self.last_nudge_steps_ago} 步')
        if self.pull_handles:
            parts.append('可按需下钻句柄：' + ', '.join(self.pull_handles))
        return '【本轮节奏】' + '｜'.join(parts)


@dataclass(slots=True)
class TrackCursor:
    last_seq: int = 0
    last_turn_id: str = ''
    last_full_tail_u_count: int = -1
    last_full_tail_turn_id: str = ''
    last_env_hash: str = ''
    last_project_ns_hash: str = ''
    last_tail_user_sig: str = ''
    last_tail_user_text: str = ''
    pending_keys: set[str] = field(default_factory=set)

    def clone(self) -> TrackCursor:
        return TrackCursor(
            last_seq=self.last_seq,
            last_turn_id=self.last_turn_id,
            last_full_tail_u_count=self.last_full_tail_u_count,
            last_full_tail_turn_id=self.last_full_tail_turn_id,
            last_env_hash=self.last_env_hash,
            last_project_ns_hash=self.last_project_ns_hash,
            last_tail_user_sig=self.last_tail_user_sig,
            last_tail_user_text=self.last_tail_user_text,
            pending_keys=set(self.pending_keys),
        )

    def commit(self, staged: TrackCursor) -> None:
        self.last_seq = staged.last_seq
        self.last_turn_id = staged.last_turn_id
        self.last_full_tail_u_count = staged.last_full_tail_u_count
        self.last_full_tail_turn_id = staged.last_full_tail_turn_id
        self.last_env_hash = staged.last_env_hash
        self.last_project_ns_hash = staged.last_project_ns_hash
        self.last_tail_user_sig = staged.last_tail_user_sig
        self.last_tail_user_text = staged.last_tail_user_text
        self.pending_keys = set(staged.pending_keys)


@dataclass(slots=True)
class CompiledPacket:
    mode: str
    u_num: str
    turn_id: str
    rotate: bool
    need_full_tail: bool
    env_included: bool
    events_in_packet: int
    folded_lines: int
    text: str
    surge_chars: int
    tail_chars: int
    total_chars: int
    rhythm: RhythmStats
    pull_handles: list[str]
    sections: dict[str, int]


@dataclass(slots=True)
class ChannelPayload:
    mode: str
    text_in: str
    base_instructions: str
    contract_inline_chars: int
    total_input_chars: int
    has_inline_contract: bool
    packet: CompiledPacket


_WS_RE = re.compile(r'\s+')
_STDLIB_NAMES: frozenset[str] = getattr(sys, 'stdlib_module_names', frozenset())
_MAX_PY_AST_BYTES = 262_144

HIGH_RISK_CONFIG_RE = re.compile(
    r'(?:^|[\\/])(?:hooks\.json|mcp_config\.json|config\.toml|settings\.json|skills\.json|config\.json|\.env)$',
    re.I,
)
_GENERIC_HIGH_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('删除/移动', re.compile(r'(?:\bremove-item\b|\brm\s+-[rf]|\brmdir\b|\bdel\s+/[fsq]|shutil\.(?:move|rmtree)|os\.(?:remove|unlink))', re.I)),
    ('Git强操作', re.compile(r'\bgit\s+(?:push|reset\s+--hard|clean\s+-f|checkout\s+--)\b', re.I)),
    ('改系统配置', re.compile(r'(?:hooks\.json|mcp_config\.json|config\.toml|settings\.json|skills\.json|\.env\b|schtasks|(?:stop|start|register|unregister)-scheduledtask)', re.I)),
    ('装卸软件', re.compile(r'(?:\bwinget\s+(?:install|uninstall)\b|\bnpm\s+(?:install\s+-g|publish)\b|\bpip\s+uninstall\b)', re.I)),
    ('启停进程', re.compile(r'(?:\bstop-process\b|\btaskkill\b|\brestart-service\b)', re.I)),
)

# Harmless PowerShell session prefixes stripped before single-command checks (supports `;` or newline)
_PS_PREFIX_RE = re.compile(
    r'^(?:(?:Set-Location|cd|sl)\s+[^;\r\n]+[;\r\n]+\s*|\$(?:OutputEncoding|ProgressPreference|ErrorActionPreference)\s*=\s*[^;\r\n]+[;\r\n]+\s*)+',
    re.I,
)
# Notice: NO `\b` after `>` because `>` is `\W` and followed by space/dot/quote!
_SHELL_REDIRECT_RE = re.compile(r'(?:>>?|\b(?:Out-File|Set-Content|Add-Content|Tee-Object)\b)', re.I)
_GENERIC_READONLY_HEAD_RE = re.compile(
    r'^(?:get-content|get-childitem|get-item|select-string|test-path|ls\b|dir\b|cat\b|type\b|'
    r'rg\b|fd\b|findstr\b|git\s+(?:status|diff|log|show|rev-parse|branch)\b|pwd\b|where(?:\.exe)?\b|'
    r'sqlite3\b[^\n]*-readonly)',
    re.I,
)

# PowerShell here-string piped into python / ai-python (absorbs python flags like -I -B -X utf8 -)
_PY_HERESTRING_RE = re.compile(
    r"@(['\"])\r?\n(.*?)\r?\n\1@\s*\|\s*(?:&?\s*['\"]?[^\r\n'\";|&]*(?:python|ai-python)(?:\.exe)?['\"]?)(?:\s+(?:-[A-Za-z]+(?:\s+[^\s;|&]+)?|-))*",
    re.S | re.I,
)
# Note: `'replace'` intentionally excluded — `str.replace()` is pure read-only string manipulation.
_PY_WRITE_METHODS = frozenset(('write_text', 'write_bytes', 'unlink', 'rmdir', 'mkdir', 'rename', 'touch'))
_PY_WRITE_FUNCS = frozenset((
    'shutil.move', 'shutil.rmtree', 'shutil.copy', 'shutil.copy2', 'shutil.copytree',
    'os.remove', 'os.unlink', 'os.rmdir', 'os.rename', 'os.replace', 'os.system', 'os.makedirs',
    'subprocess.run', 'subprocess.Popen', 'subprocess.call', 'subprocess.check_call', 'subprocess.check_output',
))

_PY_DEF_LINE_RE = re.compile(r'^[+-]?\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\s*[\(:]')
_PY_CONST_LINE_RE = re.compile(r'^[+-]\s*([A-Z][A-Z0-9_]{2,})\s*[:=]')
_JS_DEF_LINE_RE = re.compile(r'^[+-]?\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)')
_MD_HDR_LINE_RE = re.compile(r'^(#{1,4})\s+(.+?)\s*$')

_RESULT_PRIORITY_RE = re.compile(
    r'(?:Ran\s+\d+\s+tests?|\b\d+\s+(?:passed|failed|errors?|skipped)\b|'
    r'(?:^|\s)(?:EXIT|RC)\s*=\s*-?\d+|\b(?:VERDICT|STATUS)\s*:\s*\S+|'
    r'\[?BLOCKER\]?|Traceback|Exception:|Error:|FAILED|FAIL\b|WARNING|WARN\b)',
    re.I,
)
_SHOWING_LINES_RE = re.compile(r'Showing lines\s+(\d+)-(\d+)\s+of\s+(\d+)', re.I)
_RANGE_RE = re.compile(r'^L(\d+)-(\d+)(?:/(\d+))?$')


def _one_line(text: str, max_chars: int = 200) -> str:
    s = _WS_RE.sub(' ', (text or '').strip())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + '…'


def compact_long_user_paste(
    text: str,
    handle: str,
    *,
    threshold: int = 1200,
    head_keep: int = 350,
    tail_keep: int = 250,
) -> tuple[str, bool]:
    """Externalize very long pasted user text into head + pull-handle + tail (never drop closing constraints)."""
    s = (text or '').strip()
    if len(s) <= threshold:
        return s, False
    h = (handle or '').strip()
    marker = (
        f'\n…[超长粘贴已外置，原文共 {len(s):,} 字，完整原件可用 NEED_READ {h} 拉取]…\n'
        if h else
        f'\n…[超长粘贴已外置，原文共 {len(s):,} 字]…\n'
    )
    head = s[:head_keep].rstrip()
    tail = s[-tail_keep:].lstrip() if tail_keep > 0 else ''
    return f'{head}{marker}{tail}', True


def _fmt_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f'{s}秒'
    m, r = divmod(s, 60)
    if m < 60:
        return f'{m}分{r}秒'
    h, m2 = divmod(m, 60)
    return f'{h}小时{m2}分'


def strip_win_extended_prefix(path: str) -> str:
    s = (path or '').strip()
    if s.startswith('\\\\?\\'):
        return s[4:]
    if s.startswith('//?/'):
        return s[4:]
    return s


def short_ts(ts_str: str | None) -> str:
    if not ts_str:
        return '--:--:--'
    s = str(ts_str)
    m = re.search(r'T(\d{2}:\d{2}:\d{2})', s)
    if m:
        return m.group(1)
    m2 = re.search(r'(\d{2}:\d{2}:\d{2})', s)
    return m2.group(1) if m2 else s[:8]


def relpath_clean(path: str, roots: tuple[str, ...] = ()) -> str:
    """Shorten absolute path using stdlib `os.path.normpath` + `commonpath` + `relpath`."""
    raw = strip_win_extended_prefix((path or '').strip().strip('"\''))
    if not raw or not os.path.isabs(raw):
        return raw.replace('\\', '/')
    norm_p = os.path.normpath(raw)
    try:
        home_s = str(Path.home())
    except RuntimeError:
        home_s = ''
    for r in (*roots, home_s):
        if not r:
            continue
        norm_b = os.path.normpath(strip_win_extended_prefix(r))
        try:
            if os.path.normcase(os.path.commonpath([norm_p, norm_b])) == os.path.normcase(norm_b):
                return os.path.relpath(norm_p, norm_b).replace('\\', '/')
        except ValueError:
            continue
    parts = Path(norm_p).parts
    return '/'.join(parts[-3:]) if len(parts) > 4 else norm_p.replace('\\', '/')


def _extract_python_dash_c(cmd: str) -> tuple[str | None, bool]:
    """Use stdlib `shlex.split` to extract `python ... -c <code>` accurately (handles `-X utf8`, `\"`).

    Returns (code_or_None, has_extra_statements).
    """
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return None, True
    for i, tok in enumerate(tokens[:-1]):
        if tok == '-c' and any(
            Path(t).stem.lower() in ('python', 'python3', 'ai-python')
            for t in tokens[:i]
        ):
            # Detect trailing chained shell tokens (`;`, `&&`, `||`, `|`) after code arg
            has_extra = any(x in (';', '&&', '||', '|') for x in tokens[i + 2:]) or (len(tokens) > i + 2)
            # Also detect leading chained statement separators before python
            if any(t.rstrip().endswith(';') for t in tokens[:i]) and not _PS_PREFIX_RE.match(cmd.strip()):
                has_extra = True
            return tokens[i + 1], has_extra
    return None, False


def _inspect_python_ast(code: str) -> tuple[bool, list[str]]:
    """Use stdlib `ast.parse` to check if inline Python is provably read-only."""
    if len(code) > _MAX_PY_AST_BYTES:
        return False, []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False, []

    write_tags: list[str] = []
    non_stdlib_import = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if top not in _STDLIB_NAMES:
                    non_stdlib_import = True
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or (node.module and node.module.split('.')[0] not in _STDLIB_NAMES):
                non_stdlib_import = True
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id == 'open':
                    mode_arg = ''
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                        mode_arg = node.args[1].value
                    for kw in node.keywords:
                        if kw.arg == 'mode' and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            mode_arg = kw.value.value
                    if any(ch in mode_arg for ch in ('w', 'a', 'x', '+')):
                        write_tags.append('open写盘')
                elif fn.id in ('exec', 'eval', '__import__'):
                    non_stdlib_import = True
            elif isinstance(fn, ast.Attribute):
                if fn.attr in _PY_WRITE_METHODS:
                    write_tags.append(f'py.{fn.attr}')
                elif isinstance(fn.value, ast.Name):
                    full = f'{fn.value.id}.{fn.attr}'
                    if full in _PY_WRITE_FUNCS:
                        write_tags.append(full)

    if write_tags:
        return False, list(dict.fromkeys(write_tags))[:3]
    if non_stdlib_import:
        return False, []
    return True, []


def classify_command(cmd: str) -> tuple[bool, bool, tuple[str, ...]]:
    """Three-way command classifier: (is_readonly, high_risk, risk_tags)."""
    if not cmd:
        return False, False, ()

    risk_tags: list[str] = []
    for label, pat in _GENERIC_HIGH_RISK_PATTERNS:
        if pat.search(cmd):
            risk_tags.append(label)

    stripped_full = _PS_PREFIX_RE.sub('', cmd.strip())

    # Cut 1a: PowerShell here-string piped into python / ai-python
    m_here = _PY_HERESTRING_RE.search(stripped_full)
    if m_here:
        py_code = m_here.group(2)
        remainder = (stripped_full[:m_here.start()] + ' ' + stripped_full[m_here.end():]).strip()
        remainder = _PS_PREFIX_RE.sub('', remainder).strip()
        has_extra = bool(remainder)
        py_ro, py_writes = _inspect_python_ast(py_code)
        if py_writes:
            risk_tags.append('Python写/删:' + ','.join(py_writes))
        if has_extra and _SHELL_REDIRECT_RE.search(remainder):
            risk_tags.append('重定向写盘')
        if py_ro and not has_extra and not risk_tags:
            return True, False, ()
        return False, bool(risk_tags), tuple(dict.fromkeys(risk_tags))

    # Cut 1b: `python ... -c <code>` parsed accurately via stdlib `shlex.split`
    py_c_code, has_extra_c = _extract_python_dash_c(stripped_full)
    if py_c_code is not None:
        py_ro, py_writes = _inspect_python_ast(py_c_code)
        if py_writes:
            risk_tags.append('Python写/删:' + ','.join(py_writes))
        if _SHELL_REDIRECT_RE.search(stripped_full):
            risk_tags.append('重定向写盘')
        if py_ro and not has_extra_c and not risk_tags:
            return True, False, ()
        return False, bool(risk_tags), tuple(dict.fromkeys(risk_tags))

    # Cut 2: Generic single-line readonly shell commands (strict redirect check)
    if not risk_tags and '\n' not in stripped_full and not _SHELL_REDIRECT_RE.search(stripped_full):
        if _GENERIC_READONLY_HEAD_RE.search(stripped_full):
            return True, False, ()

    # Cut 3: Complex/other commands stay unfolded without guessing
    return False, bool(risk_tags), tuple(dict.fromkeys(risk_tags))


def extract_code_anchors(text_or_diff: str, file_path: str = '', max_anchors: int = 5) -> tuple[list[str], int, int]:
    """Return (symbol_anchors, added_lines, removed_lines) strictly scoped by file extension."""
    if not text_or_diff:
        return [], 0, 0

    ext = Path(file_path).suffix.lower() if file_path else ''
    anchors: list[str] = []
    seen: set[str] = set()
    added = 0
    removed = 0

    def _add(sym: str) -> None:
        s = sym.strip()
        if s and s not in seen and len(anchors) < max_anchors:
            seen.add(s)
            anchors.append(s)

    raw_lines = text_or_diff.split('\n')
    for ln in raw_lines:
        if ln.startswith('+') and not ln.startswith('+++'):
            added += 1
        elif ln.startswith('-') and not ln.startswith('---'):
            removed += 1

    # Full Python file content <= 256KB: use stdlib ast directly (skip huge files to prevent event-loop hang)
    if ext == '.py' and len(text_or_diff) <= _MAX_PY_AST_BYTES and not any(ln.startswith(('@@ ', '--- ', '+++ ')) for ln in raw_lines[:5]):
        try:
            tree = ast.parse(text_or_diff)
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    _add(node.name)
                elif isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id.isupper() and len(tgt.id) >= 3:
                            _add(tgt.id)
            return anchors, added, removed
        except SyntaxError:
            pass

    for ln in raw_lines:
        if ln.startswith(('+++', '---', '@@ ')):
            continue
        if ext in ('.md', '.mdx'):
            stripped = ln.lstrip('+-')
            mh = _MD_HDR_LINE_RE.match(stripped)
            if mh and (ln.startswith(('+', '-')) or (not added and not removed)):
                _add(mh.group(2)[:32])
        elif ext == '.py':
            mc = _PY_CONST_LINE_RE.match(ln)
            if mc:
                _add(mc.group(1))
                continue
            md = _PY_DEF_LINE_RE.match(ln)
            if md:
                _add(md.group(1))
        elif ext in ('.js', '.ts', '.tsx', '.jsx', '.mjs', '.cjs'):
            mj = _JS_DEF_LINE_RE.match(ln)
            if mj:
                _add(mj.group(1))
        else:
            body = ln.lstrip('+-').lstrip()
            if body.startswith('#'):
                continue
            md = _PY_DEF_LINE_RE.match(body) or _JS_DEF_LINE_RE.match(body)
            if md:
                _add(md.group(1))
    return anchors, added, removed


def extract_file_range_and_anchor(
    content: str,
    file_path: str = '',
    start_line: int | None = None,
    end_line: int | None = None,
) -> tuple[str, str]:
    """Extract read range and first real symbol/heading anchor strictly respecting file extension."""
    rng = ''
    if content:
        m = _SHOWING_LINES_RE.search(content[:400])
        if m:
            rng = f'L{m.group(1)}-{m.group(2)}/{m.group(3)}'
    if not rng and (start_line or end_line):
        rng = f'L{start_line or 1}-{end_line or "end"}'

    ext = Path(file_path).suffix.lower() if file_path else ''
    anchor = ''
    if content:
        body_lines = [
            ln for ln in content.split('\n')[:80]
            if not ln.startswith(('Created At:', 'Completed At:', 'Showing lines '))
        ]
        if ext == '.py':
            # Regex def/class scan on snippet (skips # comments)
            for ln in body_lines:
                md = _PY_DEF_LINE_RE.match(ln.strip())
                if md:
                    anchor = md.group(1)
                    break
        elif ext in ('.md', '.mdx'):
            for ln in body_lines:
                mh = _MD_HDR_LINE_RE.match(ln.strip())
                if mh:
                    anchor = mh.group(2)[:28]
                    break
        elif ext in ('.js', '.ts', '.tsx', '.jsx', '.mjs', '.cjs'):
            for ln in body_lines:
                mj = _JS_DEF_LINE_RE.match(ln.strip())
                if mj:
                    anchor = mj.group(1)
                    break
    return rng, anchor


_INNER_ERROR_RE = re.compile(
    r'\b(?:Traceback \(most recent call last\)|(?:[A-Z]\w*)?(?:Error|Exception):|'
    r'Command exited with code [1-9]\d*|exit_?code\s*[:=]\s*[1-9]\d*|code=[1-9]\d*|FAILED\b)'
)


def has_inner_error(detail: str) -> bool:
    """Return True when a command summary clearly reports an inner failure despite outer exit=0."""
    return bool(detail and _INNER_ERROR_RE.search(detail))


def extract_key_result_line(output: str, exit_code: int | None = None, max_chars: int = 240) -> str:
    """Generic result extractor driven primarily by exit_code (no domain wordlists)."""
    if not output:
        return ''
    lines: list[str] = []
    in_body = False
    has_marker = 'Command output:' in output
    for raw in output.split('\n'):
        ln = raw.strip()
        if not ln:
            continue
        if has_marker and not in_body:
            if ln.startswith('Command output:'):
                in_body = True
            continue
        if ln.startswith(('Created At:', 'Completed At:', 'Command exited with code')):
            continue
        lines.append(ln)
    if not lines:
        return ''

    if exit_code not in (None, 0):
        chosen = lines[:2] if len(lines) <= 4 else (lines[:1] + ['…'] + lines[-2:])
        return _one_line(' ; '.join(chosen), max_chars)

    picked: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        if _RESULT_PRIORITY_RE.search(ln):
            s = _one_line(ln, 120)
            if s not in seen:
                seen.add(s)
                picked.append(s)
                if len(picked) >= 2:
                    break
    if not picked and len(lines) == 1:
        picked.append(_one_line(lines[0], 120))
    return _one_line(' ; '.join(picked), max_chars)


def extract_thinking_signal(thinking: str, max_chars: int = 420) -> tuple[str, bool]:
    """Structural thinking digest: full if short, otherwise first paragraph + last paragraph."""
    txt = (thinking or '').strip()
    if not txt:
        return '', False
    if len(txt) <= 320:
        return _one_line(txt, 320), False
    paras = [p.strip() for p in re.split(r'\n\s*\n', txt) if p.strip()]
    if len(paras) >= 2:
        head = _one_line(paras[0], 200)
        tail = _one_line(paras[-1], 200)
        if head != tail:
            return f'{head} … {tail}', True
    return _one_line(txt, max_chars), True


def format_event_line(ev: SurgeEvent) -> str:
    tag = f'{ev.kind} {ev.handle}'.strip() if ev.handle else ev.kind
    risk_prefix = f'[⚠️{",".join(ev.risk_tags)}] ' if ev.high_risk and ev.risk_tags else ('[⚠️高危] ' if ev.high_risk else '')
    meta: list[str] = []
    if ev.exit_code is not None:
        meta.append(f'exit={ev.exit_code}')
    if ev.duration_ms is not None and ev.duration_ms >= 1000:
        meta.append(f'{ev.duration_ms / 1000.0:.1f}s')
    meta_s = f' → {" ".join(meta)}' if meta else ''
    body = f'{risk_prefix}{ev.title}{meta_s}'
    if ev.detail:
        body += f'（{ev.detail}）'
    return f'{ev.ts} [{tag}] {body}'


def _merge_line_ranges(ranges: list[str]) -> str:
    """Merge overlapping/contiguous `L<start>-<end>[/<total>]` ranges on the same file."""
    parsed: list[tuple[int, int]] = []
    total = ''
    for r in ranges:
        m = _RANGE_RE.match(r)
        if not m:
            continue
        parsed.append((int(m.group(1)), int(m.group(2))))
        if m.group(3):
            total = m.group(3)
    if not parsed:
        return ranges[0] if ranges else ''
    parsed.sort()
    merged: list[list[int]] = [[parsed[0][0], parsed[0][1]]]
    for s, e in parsed[1:]:
        if s <= merged[-1][1] + 2:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    txt = ','.join(f'L{s}-{e}' for s, e in merged)
    if total and len(merged) == 1:
        txt += f'/{total}'
    return txt


def fold_readonly_events(events: list[SurgeEvent]) -> list[str]:
    """Fold consecutive readonly events, merging same-file line ranges and preserving real handles."""
    lines: list[str] = []
    buf: list[SurgeEvent] = []

    def _flush() -> None:
        if not buf:
            return
        if len(buf) == 1:
            lines.append(format_event_line(buf[0]))
            buf.clear()
            return
        first, last = buf[0], buf[-1]
        h_range = _merge_handles(first.handle, last.handle)

        order: list[str] = []
        ranges_by_key: dict[str, list[str]] = {}
        anchor_by_key: dict[str, str] = {}
        for ev in buf:
            key = ev.readonly_path or ev.title
            if not key:
                continue
            if key not in ranges_by_key:
                order.append(key)
                ranges_by_key[key] = []
                anchor_by_key[key] = ''
            if ev.readonly_range:
                ranges_by_key[key].append(ev.readonly_range)
            if not anchor_by_key[key] and ev.readonly_anchor:
                anchor_by_key[key] = ev.readonly_anchor

        items: list[str] = []
        for key in order:
            piece = key
            rngs = ranges_by_key[key]
            if rngs:
                piece += f'({_merge_line_ranges(rngs)})'
            if anchor_by_key[key]:
                piece += f'#{anchor_by_key[key]}'
            items.append(piece)

        shown = '、'.join(items[:6])
        if len(items) > 6:
            shown += f' 等{len(items)}项'
        total_ms = sum(ev.duration_ms or 0 for ev in buf)
        dur_s = f'，累计 {total_ms / 1000.0:.1f}s' if total_ms >= 1000 else ''
        lines.append(f'{first.ts} [摸底 {h_range}] {shown}（{len(buf)}次{dur_s}）')
        buf.clear()

    for ev in events:
        if ev.is_readonly:
            buf.append(ev)
        else:
            _flush()
            lines.append(format_event_line(ev))
    _flush()
    return lines


def _merge_handles(h1: str, h2: str) -> str:
    """Merge numeric step ranges; keep real first/last handles for non-numeric IDs."""
    if h1 == h2 or not h2:
        return h1
    m1 = re.match(r'^step#(\d+)$', h1)
    m2 = re.match(r'^step#(\d+)$', h2)
    if m1 and m2:
        return f'step#{m1.group(1)}-{m2.group(1)}'
    return f'{h1}..{h2}'
