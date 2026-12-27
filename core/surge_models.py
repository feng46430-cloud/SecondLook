"""Unified data models and stdlib-only deterministic extractors for native surge context."""
from __future__ import annotations

import ast
import base64
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from typing import Sequence
from urllib.parse import unquote

import trace_log


@dataclass(frozen=True, slots=True)
class UserMessage:
    label: str
    parts: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_text(cls, label: str, text: str = '', media_tags: tuple[str, ...] | list[str] = ()) -> UserMessage:
        segs: list[tuple[str, str]] = []
        t = (text or '').strip()
        if t:
            segs.append(('text', t))
        for m in media_tags:
            ms = str(m or '').strip()
            if ms:
                segs.append(('media', ms))
        return cls(label=label, parts=tuple(segs))

    @property
    def text(self) -> str:
        return '\n'.join(v for k, v in self.parts if k == 'text' and v).strip()

    @property
    def media_tags(self) -> tuple[str, ...]:
        return tuple(v for k, v in self.parts if k == 'media' and v)

    def append_text(self, extra: str) -> UserMessage:
        s = (extra or '').strip()
        if not s:
            return self
        return UserMessage(label=self.label, parts=(*self.parts, ('text', s)))


def render_user_message(um: UserMessage, *, threshold: int = 1200) -> tuple[str, bool]:
    """Render ordered text/media segments verbatim, spilling only oversized text segments."""
    rendered: list[str] = []
    any_spilled = False
    for kind, val in um.parts:
        if not val:
            continue
        if kind == 'media':
            rendered.append(val)
        else:
            disp, was_sp = compact_long_user_paste(val, threshold=threshold)
            if was_sp:
                any_spilled = True
            if disp:
                rendered.append(disp)
    return '\n'.join(rendered).strip(), any_spilled


@dataclass
class NativeSnapshot:
    platform: str
    sig: tuple
    env: EnvContext
    events: list[SurgeEvent]
    user_msgs: list[UserMessage]
    turn_id: str
    u_num: str
    default_u_num: str
    extra_north_star: str = ''
    turn_anchors: tuple[tuple[str, str], ...] = ()


def make_turn_anchor_fp(step_or_id: str, created_at: str, text: str) -> str:
    """Stable per-turn anchor fingerprint separating rollback/rewrite from same-number turn reuse."""
    digest = hashlib.sha256((text or '').encode('utf-8')).hexdigest()[:12]
    return f'{step_or_id}|{created_at}|{digest}'


def detect_branch_rollback(
    prev_anchors: Sequence[tuple[str, str]],
    cur_anchors: Sequence[tuple[str, str]],
) -> tuple[bool, int]:
    """Compare previous vs current active turn anchors. Returns (rolled_back, common_prefix_len)."""
    if not prev_anchors:
        return False, 0
    limit = min(len(prev_anchors), len(cur_anchors))
    common = 0
    while common < limit and prev_anchors[common] == cur_anchors[common]:
        common += 1
    if common < len(prev_anchors):
        return True, common
    return False, len(prev_anchors)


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
            lines.append('跨会话记忆：' + self.memory_summary)
        if self.queued_messages:
            lines.append(f'待执行排队消息（{len(self.queued_messages)}）：')
            for idx_q, qm in enumerate(self.queued_messages, 1):
                lines.append(f'- [{idx_q}] {qm}')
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
    receipt_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class RhythmStats:
    u_num: str = ''
    elapsed_s: float = 0.0
    tool_steps: int = 0
    edit_steps: int = 0
    consec_errors: int = 0
    total_errors: int = 0
    stop_hook_count: int = 0
    last_nudge_steps_ago: int | None = None
    compaction_count: int = 0

    def render(self) -> str:
        dur = _fmt_duration(self.elapsed_s)
        parts = [
            f'耗时 {dur}',
            f'工具 {self.tool_steps} 步（改盘 {self.edit_steps}）',
            f'连续失败 {self.consec_errors}',
        ]
        if self.total_errors > self.consec_errors:
            parts.append(f'累计失败 {self.total_errors}')
        if self.stop_hook_count > 0:
            parts.append(f'拦停 {self.stop_hook_count}')
        if self.compaction_count > 0:
            parts.append(f'失忆压缩 {self.compaction_count}')
        if self.last_nudge_steps_ago is not None:
            parts.append(f'距上次轻拍已过 {self.last_nudge_steps_ago} 步')
        lines = ['【本轮节奏】' + '｜'.join(parts)]
        if self.compaction_count > 0:
            lines.append('（核对提示：本轮发生过上下文压缩，请优先对照尾部用户原话与拍板，核实主 AI 压缩后是否漏条件或推翻约定；未查出偏差不开口。）')
        if self.consec_errors >= 2:
            lines.append('（反查提示：已连续执行失败，请别顺着眼前报错继续打补丁，先回查最早接受的前提或根因；查到一手偏差才开口。）')
        return '\n'.join(lines)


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
    sections: dict[str, int]


_WS_RE = re.compile(r'\s+')
_STDLIB_NAMES: frozenset[str] = getattr(sys, 'stdlib_module_names', frozenset())
_MAX_PY_AST_BYTES = 262_144

READONLY_TOOL_NAMES = frozenset((
    'read_file', 'view_file', 'view_file_outline', 'view_code_item',
    'find_by_name', 'grep_search', 'list_dir', 'read_resource',
    'list_resources', 'read_url_content', 'search_web',
))

HIGH_RISK_CONFIG_RE = re.compile(
    r'(?:^|[\\/])(?:hooks\.json|mcp_config\.json|config\.toml|settings\.json|skills\.json|config\.json|options\.json|agents\.md|\.env)$|'
    r'\.gemini[\\/]+config[\\/]+rules|secondlook[\\/]+app-v2',
    re.I,
)
_GENERIC_HIGH_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('删除/移动', re.compile(r'(?:\bremove-item\b|\brm\s+-[rf]|\brmdir\b|\bdel\s+/[fsq]|shutil\.(?:move|rmtree)|os\.(?:remove|unlink))', re.I)),
    ('Git强操作', re.compile(r'\bgit\s+(?:push|reset\s+--hard|clean\s+-f|checkout\s+--)\b', re.I)),
    ('数据库破坏', re.compile(r'\b(?:drop\s+table|truncate\s+table|delete\s+from)\b', re.I)),
    ('部署发布', re.compile(r'(?:\bdeploy_v2\b|\bdeploy\.ps1\b|-action\s+(?:deploy|rollback|ship)|\b(?:un)?install\.ps1\b|\bnuget\s+push\b|\bcurl\b.*-x\s*(?:post|put|delete))', re.I)),
    ('改系统配置', re.compile(r'(?:hooks\.json|mcp_config\.json|config\.toml|settings\.json|skills\.json|options\.json|agents\.md|\.env\b|schtasks|(?:stop|start|register|unregister)-scheduledtask|\.gemini[\\/]+config[\\/]+rules|secondlook[\\/]+app-v2)', re.I)),
    ('装卸软件', re.compile(r'(?:\bwinget\s+(?:install|uninstall)\b|\bnpm\s+(?:install\s+-g|publish)\b|\bpip\s+uninstall\b)', re.I)),
    ('启停进程', re.compile(r'(?:\bstop-process\b|\btaskkill\b|\brestart-service\b)', re.I)),
)


def is_high_risk_text(text: str) -> bool:
    """Single source of truth for high-risk command/config/path detection."""
    s = text or ''
    if not s:
        return False
    return bool(HIGH_RISK_CONFIG_RE.search(s)) or any(pat.search(s) for _lbl, pat in _GENERIC_HIGH_RISK_PATTERNS)

# Harmless PowerShell session prefixes stripped before single-command checks (supports `&&`, `;`, or newline)
_PS_PREFIX_RE = re.compile(
    r'^(?:(?:Set-Location|cd|sl)\s+[^;&\r\n]+(?:&&|[;\r\n])+\s*|\$(?:OutputEncoding|ProgressPreference|ErrorActionPreference)\s*=\s*[^;&\r\n]+(?:&&|[;\r\n])+\s*)+',
    re.I,
)
# Notice: NO `\b` after `>` because `>` is `\W` and followed by space/dot/quote!
_SHELL_REDIRECT_RE = re.compile(r'(?:>>?|\b(?:Out-File|Set-Content|Add-Content|Tee-Object)\b)', re.I)
_GENERIC_READONLY_HEAD_RE = re.compile(
    r'^(?:get-content|get-childitem|get-item|select-string|test-path|ls\b|dir\b|cat\b|type\b|'
    r'rg\b|fd\b|findstr\b|git\s+(?:status|diff|log|show|rev-parse|branch)\b|pwd\b|where(?:\.exe)?\b|'
    r'sqlite3\b[^\n]*-readonly|duckdb\b[^\n]*-readonly)',
    re.I,
)
_PS_WRAPPER_BOOL_FLAGS = frozenset(('-noprofile', '-nop', '-noninteractive', '-noni', '-nologo', '-nol', '-sta', '-mta'))
_PS_WRAPPER_VAL_FLAGS = frozenset(('-outputformat', '-inputformat', '-executionpolicy', '-ep', '-windowstyle', '-w'))
_PS_WRAPPER_ENC_FLAGS = frozenset(('-encodedcommand', '-enc', '-ec', '-e'))
_PS_WRAPPER_CMD_FLAGS = frozenset(('-command', '-c'))
_PS_WRAPPER_FILE_FLAGS = frozenset(('-file', '-f'))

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
_SYS_MSG_HEADER_RE = re.compile(
    r'\[Message\]\s+timestamp=([^\s]+)\s+sender=([^\s]+)\s+priority=([^\s]+)\s+content=(.*)',
    re.S,
)
_EXIT_RE = re.compile(r'(?:exit(?:_code|\s+code)?|exited with code|returncode)\s*[:=]?\s*(-?\d+)', re.I)
_RANGE_RE = re.compile(r'^L(\d+)-(\d+)(?:/(\d+))?$')


def _one_line(text: str, max_chars: int = 200) -> str:
    s = _WS_RE.sub(' ', (text or '').strip())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + '…'


def default_spill_dir() -> Path:
    """Return local spill directory for externalized oversized surge content."""
    env_dir = str(os.environ.get('SECONDLOOK_SPILL_DIR') or '').strip()
    if env_dir:
        return Path(env_dir)
    base = str(os.environ.get('LOCALAPPDATA') or '').strip() or str(Path.home() / 'AppData' / 'Local')
    return Path(base) / 'SecondLook' / 'spill'


def spill_long_content(
    text: str,
    *,
    title: str = '',
    threshold: int = 2500,
    spill_dir: str | Path | None = None,
    preserve_raw: bool = False,
) -> tuple[str, bool, str]:
    """Keep concise title inline and spill full oversized text atomically for read_text_file."""
    s = (text or '') if preserve_raw else (text or '').strip()
    if len(s) <= threshold:
        return s, False, ''
    sha12 = hashlib.sha256(s.encode('utf-8')).hexdigest()[:12]
    target_dir = Path(spill_dir) if spill_dir is not None else default_spill_dir()
    spill_path = target_dir / f'{sha12}.txt'
    try:
        if not spill_path.is_file():
            target_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix='.sl-spill-', dir=str(target_dir))
            tmp_p = Path(tmp_name)
            try:
                with os.fdopen(fd, 'wb') as fp:
                    fp.write(s.encode('utf-8'))
                os.replace(tmp_p, spill_path)
            finally:
                tmp_p.unlink(missing_ok=True)
    except OSError:
        # Fail-open: never silently lose content if spill dir is unwritable
        return s, False, ''

    raw_title = (title or '').strip()
    if not raw_title:
        for ln in s.splitlines():
            clean_ln = ln.strip()
            if clean_ln:
                raw_title = clean_ln
                break
    clean_title = _one_line(raw_title or '超长内容', 120)
    disp = (
        f'{clean_title}\n'
        f'[完整内容共 {len(s):,} 字，已落盘：{spill_path}，'
        f'可按需用 read_text_file 读取]'
    )
    return disp, True, str(spill_path)


def compact_long_user_paste(
    text: str,
    *,
    threshold: int = 1200,
) -> tuple[str, bool]:
    """Spill oversized user text body to a local file while keeping title + read_text_file instructions."""
    disp, was_spilled, _path = spill_long_content(text, threshold=threshold)
    return disp, was_spilled


_IMAGE_MIME_TO_EXT = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/jpg': '.jpg',
    'image/webp': '.webp',
    'image/gif': '.gif',
}
_IMAGE_EXT_TO_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}
_IMG_STAT_CACHE: dict[tuple[str, int, int], str] = {}


def _fmt_size_kb(size: int) -> str:
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.1f}MB'
    return f'{max(1, round(size / 1024))}KB'


def _write_spill_atomic(dst_p: Path, raw_bytes: bytes, target_dir: Path) -> None:
    if dst_p.is_file():
        return
    target_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.sl-img-', dir=str(target_dir))
    tmp_p = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fp:
            fp.write(raw_bytes)
        os.replace(tmp_p, dst_p)
    finally:
        tmp_p.unlink(missing_ok=True)


def _detect_image_mime_ext(raw_bytes: bytes) -> tuple[str, str] | None:
    """Detect real raster image type from magic bytes (rejects arbitrary non-image files)."""
    if len(raw_bytes) >= 8 and raw_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
        return ('image/png', '.png')
    if len(raw_bytes) >= 3 and raw_bytes.startswith(b'\xff\xd8\xff'):
        return ('image/jpeg', '.jpg')
    if len(raw_bytes) >= 6 and raw_bytes[:6] in (b'GIF87a', b'GIF89a'):
        return ('image/gif', '.gif')
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b'RIFF' and raw_bytes[8:12] == b'WEBP':
        return ('image/webp', '.webp')
    if len(raw_bytes) >= 2 and raw_bytes[:2] == b'BM':
        return ('image/bmp', '.bmp')
    return None


def register_image_ref(
    raw_ref: str,
    *,
    mime: str = '',
    label: str = '',
    spill_dir: str | Path | None = None,
) -> dict | None:
    """Snapshot verified image bytes once into spill_dir by content SHA12 for read_media_file."""
    ref = str(raw_ref or '').strip()
    if not ref:
        return None
    target_dir = Path(spill_dir) if spill_dir is not None else default_spill_dir()
    eff_mime = str(mime or '').strip().lower()

    if ref.startswith('data:image/') and ',' in ref:
        head, b64 = ref.split(',', 1)
        eff_mime = head[5:].split(';', 1)[0].strip().lower() or eff_mime or 'image/png'
        try:
            raw_bytes = base64.b64decode(b64, validate=False)
        except (ValueError, TypeError):
            return None
        detected = _detect_image_mime_ext(raw_bytes)
        if detected is None:
            trace_log.log_event('core', 'spill', 'non_image_rejected', data={'stage': 'data_url'})
            return None
        eff_mime, ext = detected
        sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
        dst_p = target_dir / f'img-{sha12}{ext}'
        try:
            _write_spill_atomic(dst_p, raw_bytes, target_dir)
            size = dst_p.stat().st_size
        except OSError as exc:
            trace_log.log_event('core', 'spill', 'image_spill_error', data={'stage': 'data_url_write', 'error': str(exc)})
            return None
        disp_name = _one_line(label or dst_p.name, 60)
    else:
        if ref.startswith(('http://', 'https://')):
            return None
        p_str = unquote(ref[8:]) if ref.startswith('file:///') else ref
        local_p = Path(p_str)
        try:
            if not local_p.is_file():
                return None
            st = local_p.stat()
        except OSError as exc:
            trace_log.log_event('core', 'spill', 'image_spill_error', data={'stage': 'local_stat', 'path': str(local_p), 'error': str(exc)})
            return None
        size = st.st_size
        stat_key = (str(local_p), size, st.st_mtime_ns)
        cached_sha = _IMG_STAT_CACHE.get(stat_key, '')
        raw_bytes: bytes | None = None
        detected: tuple[str, str] | None = None
        if cached_sha:
            # Find existing snapshot with verified image extension only
            for cand_ext in ('.png', '.jpg', '.gif', '.webp', '.bmp'):
                cand_p = target_dir / f'img-{cached_sha}{cand_ext}'
                if cand_p.is_file():
                    detected = (_IMAGE_EXT_TO_MIME.get(cand_ext, 'image/bmp' if cand_ext == '.bmp' else 'image/png'), cand_ext)
                    dst_p = cand_p
                    sha12 = cached_sha
                    break
        if detected is None:
            try:
                raw_bytes = local_p.read_bytes()
            except OSError as exc:
                trace_log.log_event('core', 'spill', 'image_spill_error', data={'stage': 'local_read', 'path': str(local_p), 'error': str(exc)})
                return None
            detected = _detect_image_mime_ext(raw_bytes)
            if detected is None:
                trace_log.log_event('core', 'spill', 'non_image_rejected', data={'stage': 'local_file', 'path': str(local_p)})
                return None
            eff_mime, dst_ext = detected
            sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
            if len(_IMG_STAT_CACHE) > 2048:
                _IMG_STAT_CACHE.pop(next(iter(_IMG_STAT_CACHE)), None)
            _IMG_STAT_CACHE[stat_key] = sha12
            dst_p = target_dir / f'img-{sha12}{dst_ext}'
        else:
            eff_mime = detected[0]
        try:
            if not dst_p.is_file() and raw_bytes is not None:
                _write_spill_atomic(dst_p, raw_bytes, target_dir)
            size = dst_p.stat().st_size
        except OSError as exc:
            trace_log.log_event('core', 'spill', 'image_spill_error', data={'stage': 'local_write', 'path': str(local_p), 'error': str(exc)})
            return None
        disp_name = _one_line(label or local_p.name, 60)

    return {
        'sha12': sha12,
        'path': str(dst_p),
        'mime': eff_mime,
        'size': size,
        'name': disp_name,
        'tag': f'[附图: {disp_name} ({_fmt_size_kb(size)}) → {dst_p}，可按需用 read_media_file 查看]',
    }


def format_image_ref(
    raw_ref: str,
    *,
    mime: str = '',
    label: str = '',
    cwd_roots: tuple[str, ...] = (),
    spill_dir: str | Path | None = None,
) -> str:
    """Format an image reference pointing to its content-addressed snapshot in spill_dir."""
    info = register_image_ref(raw_ref, mime=mime, label=label, spill_dir=spill_dir)
    if info is not None:
        return str(info['tag'])
    if str(raw_ref or '').strip().lower().startswith('data:'):
        return f"[附图: {label or '内联图片'}]"
    fallback = relpath_clean(raw_ref, cwd_roots) or label or '附件'
    return f'[附图: {fallback}]'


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


def _split_unquoted_shell_chain(cmd: str) -> list[str]:
    """Split a shell command on unquoted `&&`, `||`, or `;` respecting quotes and escapes."""
    segs: list[str] = []
    buf: list[str] = []
    quote = ''
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if quote == "'" and ch == "'":
                if i + 1 < n and cmd[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                quote = ''
            elif quote == '"':
                if ch == '`' and i + 1 < n:
                    buf.append(cmd[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    quote = ''
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ';':
            part = ''.join(buf).strip()
            if part:
                segs.append(part)
            buf.clear()
            i += 1
            continue
        if ch in ('&', '|') and i + 1 < n and cmd[i + 1] == ch:
            part = ''.join(buf).strip()
            if part:
                segs.append(part)
            buf.clear()
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = ''.join(buf).strip()
    if tail:
        segs.append(tail)
    return segs


def _unwrap_pwsh_wrapper(cmd: str) -> str | None:
    """Unwrap `pwsh`/`powershell -Command` or `-EncodedCommand` when there is no outer shell chain."""
    raw = (cmd or '').strip()
    if not raw or len(_split_unquoted_shell_chain(raw)) > 1:
        return None
    if raw.startswith('&'):
        raw = raw[1:].lstrip()
    # Consume leading tokens with original character offsets so `-Command "..."` keeps inner `\"` intact.
    spans: list[tuple[str, int, int]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos].isspace():
            pos += 1
        if pos >= n:
            break
        start = pos
        if raw[pos] in ('"', "'"):
            q = raw[pos]
            pos += 1
            while pos < n:
                ch = raw[pos]
                if q == '"' and ch == '`' and pos + 1 < n:
                    pos += 2
                    continue
                if q == "'" and ch == "'" and pos + 1 < n and raw[pos + 1] == "'":
                    pos += 2
                    continue
                if ch == q:
                    pos += 1
                    break
                pos += 1
        else:
            while pos < n and not raw[pos].isspace():
                pos += 1
        spans.append((raw[start:pos], start, pos))
    if not spans:
        return None
    exe = spans[0][0].strip('"\'')
    if Path(exe).stem.lower() not in ('pwsh', 'powershell'):
        return None
    i = 1
    while i < len(spans):
        flag = spans[i][0].strip('"\'').lower()
        if flag in _PS_WRAPPER_BOOL_FLAGS:
            i += 1
            continue
        if flag in _PS_WRAPPER_VAL_FLAGS:
            i += 2
            continue
        if flag in _PS_WRAPPER_FILE_FLAGS:
            return None
        if flag in _PS_WRAPPER_ENC_FLAGS:
            if i + 2 != len(spans):
                return None
            b64 = spans[i + 1][0].strip('"\'')
            try:
                decoded = base64.b64decode(b64, validate=True).decode('utf-16-le')
            except (ValueError, UnicodeDecodeError):
                return None
            return decoded.strip() or None
        if flag in _PS_WRAPPER_CMD_FLAGS:
            rest = raw[spans[i][2]:].strip()
            if not rest:
                return None
            if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ('"', "'"):
                q = rest[0]
                inner = rest[1:-1]
                if q == '"':
                    inner = inner.replace('\\"', '"').replace('`"', '"')
                else:
                    inner = inner.replace("''", "'")
                return inner.strip() or None
            return rest
        return None
    return None


def classify_command(cmd: str, *, _depth: int = 0) -> tuple[bool, bool, tuple[str, ...]]:
    """Three-way command classifier: (is_readonly, high_risk, risk_tags)."""
    if not cmd:
        return False, False, ()

    risk_tags: list[str] = []
    for label, pat in _GENERIC_HIGH_RISK_PATTERNS:
        if pat.search(cmd):
            risk_tags.append(label)

    stripped_full = _PS_PREFIX_RE.sub('', cmd.strip())

    # Unwrap nested `pwsh` / `powershell` `-Command` / `-EncodedCommand` wrappers safely
    if _depth < 2:
        inner = _unwrap_pwsh_wrapper(stripped_full)
        if inner:
            in_ro, in_hr, in_tags = classify_command(inner, _depth=_depth + 1)
            merged_tags = list(dict.fromkeys([*risk_tags, *in_tags]))
            return (in_ro and not risk_tags), (bool(merged_tags) or in_hr), tuple(merged_tags)
        outer_segs = _split_unquoted_shell_chain(stripped_full)
        if len(outer_segs) > 1 and any(
            _unwrap_pwsh_wrapper(seg) is not None
            for seg in outer_segs
            if seg.strip()
        ):
            all_ro = not risk_tags
            any_hr = bool(risk_tags)
            merged_all = list(risk_tags)
            for seg in outer_segs:
                s_ro, s_hr, s_tags = classify_command(seg, _depth=_depth + 1)
                all_ro = all_ro and s_ro
                any_hr = any_hr or s_hr
                merged_all.extend(s_tags)
            merged_dedup = tuple(dict.fromkeys(merged_all))
            return all_ro, (any_hr or bool(merged_dedup)), merged_dedup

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

    # Cut 2: Generic single-line readonly shell commands (every chained segment must be provably read-only)
    if not risk_tags and '\n' not in stripped_full:
        segs = _split_unquoted_shell_chain(stripped_full)
        if segs and all(
            (s := _PS_PREFIX_RE.sub('', seg).strip())
            and not _SHELL_REDIRECT_RE.search(s)
            and _GENERIC_READONLY_HEAD_RE.search(s)
            for seg in segs
        ):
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


def extract_key_result_line(output: str, exit_code: int | None = None) -> str:
    """Generic result extractor driven primarily by exit_code (spills oversized output to disk)."""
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

    raw_output = output
    if has_marker:
        idx_m = output.find('Command output:')
        if idx_m >= 0:
            after_nl = output.find('\n', idx_m)
            raw_output = output[after_nl + 1:] if after_nl >= 0 else ''
    if exit_code not in (None, 0):
        if len(raw_output) > 2500:
            disp, _sp, _p = spill_long_content(raw_output, title=lines[0], threshold=2500, preserve_raw=True)
            return disp
        return ' ; '.join(lines)

    picked: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        if _RESULT_PRIORITY_RE.search(ln) and ln not in seen:
            seen.add(ln)
            picked.append(ln)
    if not picked and len(lines) == 1:
        picked.append(lines[0])
    summary = ' ; '.join(picked)
    if len(raw_output) <= 2500:
        return summary
    spill_disp, was_sp, spill_path = spill_long_content(
        raw_output, title=(picked[0] if picked else lines[0]), threshold=2500, preserve_raw=True,
    )
    if not was_sp:
        return spill_disp
    if summary:
        inline_sum = summary if len(summary) <= 2000 else (summary[:1999] + '…')
        return f'{inline_sum}\n[完整原始输出共 {len(raw_output):,} 字，已落盘：{spill_path}，可按需用 read_text_file 读取]'
    return spill_disp


def extract_thinking_signal(thinking: str, max_chars: int | None = None) -> tuple[str, bool]:
    """Return full thinking verbatim up to threshold, otherwise keep title + spill full text to file."""
    txt = (thinking or '').strip()
    if not txt:
        return '', False
    limit = 2500 if max_chars is None else max_chars
    if len(txt) <= limit:
        return txt, False
    disp, was_spilled, _p = spill_long_content(txt, threshold=limit)
    return disp, was_spilled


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
        if '\n' in ev.detail:
            head, rest = ev.detail.split('\n', 1)
            body += f'（{head}）\n{rest}'
        else:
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
