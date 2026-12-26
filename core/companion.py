"""Dual-track persistent read-only companion engine, zero-flicker parser, and stdio NDJSON bridge."""
import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from channels import AgyChannel, AgyChannelError, CODEX_OFF, CodexChannel, OpenAICompatChannel
import agy_native, codex_native, collector, locator, nudge_hook, remote_mirror, surge_compiler, surge_models, surge_prompts, trace_log

_NATIVE_SOURCE_LOADERS = {
    'AGY': agy_native.load_native_snapshot,
    'Codex': codex_native.load_native_snapshot,
}

MAX_DELTA_TURNS = 16
AGY_MAX_DELTA_TURNS = 24
MAX_THREAD_BYTES = 180 * 1024
MERGE_WINDOW_S = 1.5
HANDIN_DEBOUNCE_S = MERGE_WINDOW_S
READONLY_MERGE_WINDOW_S = 8.0
REALTIME_MIN_INTERVAL_S = 12.0
NUDGE_COOLDOWN_S = 35.0
SESSION_IDLE_RETIRE_S = 3600.0
SUBAGENT_DISCOVER_INTERVAL_S = 3.0
SUBAGENT_URGENT_MERGE_S = 3.0
SUBAGENT_URGENT_MIN_INTERVAL_S = 15.0
DEFAULT_DISCUSSIONS_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SecondLook' / 'discussions'
MAX_SAVED_DISCUSSION_MSGS = 60
MAX_SAVED_DISCUSSION_BYTES = 128 * 1024
TASK_ROUTE_MODES = ('realtime', 'handin', 'draft', 'consult')
PLATFORM_BUCKETS = ('AGY', 'Codex')
_MENTION_SEPS = '，,：:、'

_HIGH_RISK_TOOL_NAME_RE = collector._HIGH_RISK_TOOL_NAME_RE
_HIGH_RISK_CMD_RE = collector._HIGH_RISK_CMD_RE


_NON_URGENT_FAIL_TOOL_NAMES = collector._NON_EXEC_TOOL_NAMES | collector._META_TOOL_NAMES | frozenset(('stop_hook_blocked',))
_FASTLANE_PLAN_TOOLS = frozenset(('exit_plan_mode',))


def _max_delta_turns(provider: str | None) -> int:
    return AGY_MAX_DELTA_TURNS if str(provider or '') == 'AGY' else MAX_DELTA_TURNS


_AUTH_ERR_TOKENS = ('unauthorized', 'access token could not be refreshed', 'please sign in again', 'authentication required', '-32000')
_CHANNEL_ERR_TOKENS = ('channel_closed', 'channel_restarting', 'channel_reset')
_USER_ERR_RULES = (
    (('usage limit', 'usagelimitexceeded'), False, lambda p, _: 'Codex 额度已达上限' if p == 'Codex' else '模型额度已达上限'),
    (('remote compact',), True, lambda *_: '会话压缩异常，已重置线程'),
    (_CHANNEL_ERR_TOKENS, True, lambda *_: '通道已断开，等待重连'),
    (('session not found', '-32002'), True, lambda p, _: 'AGY 会话已失效，已重建' if p == 'AGY' else '会话已失效，已重建'),
    (('user location is not supported',), False, lambda _, full: '当前代理地区不支持该接口（FAILED_PRECONDITION）' if full else '当前代理地区不支持该接口'),
    (('403 forbidden', '<html'), False, lambda *_: '请求被上游或代理拦截(403)'),
    (('workspace routing discovery failed',), False, lambda *_: 'Codex 路由发现失败，请重试'),
    (('unknown model id',), False, lambda *_: '当前模型不可用，请检查路由'),
    (('rate limit', '429', 'too many requests'), False, lambda *_: '请求过于频繁，稍后自动重试'),
    (('502', '503', '504', 'bad gateway', 'service unavailable'), False, lambda *_: '上游服务繁忙，稍后自动重试'),
    (('econnreset', 'connection reset'), False, lambda *_: '网络连接中断，稍后自动重试'),
    (('error running',), False, lambda *_: '模型执行出错，稍后自动重试'),
)


def _classify_channel_error(
    e: BaseException, *, provider: str = '', codex_profile: str | None = None, max_len: int = 28,
) -> tuple[str, bool, bool]:
    """Return (user_label, reset_thread, reset_channel). Only persistent/unknown errors reset thread."""
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        is_agy = provider == 'AGY'
        return ('响应超时，通道已重置' if is_agy else '响应超时，稍后自动重试'), is_agy, is_agy
    raw_msg = str(e or '').strip()
    m_msg = re.search(r"['\"]message['\"]\s*:\s*(['\"])(.*?)\1", raw_msg, re.S)
    if m_msg is None:
        m_msg = re.search(r"['\"]message['\"]\s*:\s*['\"]([^'\"]+)", raw_msg, re.S)
    clean_msg = ' '.join((m_msg.group(2) if m_msg and m_msg.lastindex == 2 else (m_msg.group(1) if m_msg else raw_msg)).split())
    low = f'{clean_msg} {raw_msg}'.lower()
    if any(t in low for t in _AUTH_ERR_TOKENS):
        if provider == 'Codex':
            lbl = f'Codex({codex_profile})登录已失效，请重新登录' if codex_profile and codex_profile != '.codex' else 'Codex 登录态已失效，请重新登录'
        else:
            lbl = f'{provider} 登录态已失效，请重新登录' if provider else '账号登录态已失效，请重新登录'
        return lbl, True, True
    reset_channel = bool(getattr(e, 'channel_reset', False)) or any(t in low for t in _CHANNEL_ERR_TOKENS)
    full = max_len > 28 and 'failed_precondition' in low
    for toks, rst_t, render in _USER_ERR_RULES:
        if any(t in low for t in toks):
            return render(provider, full), (rst_t or reset_channel), reset_channel
    if not clean_msg:
        return type(e).__name__[:max_len], True, reset_channel
    if (
        clean_msg.startswith(('{', '[', 'Traceback'))
        or "'message':" in clean_msg
        or '"message":' in clean_msg
    ):
        return '上游服务异常，稍后自动重试', True, reset_channel
    return (clean_msg if len(clean_msg) <= max_len else clean_msg[:max_len - 1] + '…'), True, reset_channel


def _is_quota_or_rate_limit_error(e: BaseException, provider: str = '') -> bool:
    low = str(e or '').lower()
    prov = str(provider or '').lower()
    if prov.startswith('custom:'):
        return any(k in low for k in (
            'http 429', '429', 'rate_limit', 'rate limit', 'insufficient_quota',
            'quota', 'usage limit', 'http 503', 'service unavailable', 'overloaded',
        ))
    if prov == 'agy':
        return any(k in low for k in (
            'resource_exhausted', 'quota', 'rate limit', 'limit exceeded',
            'usage limit', 'too many requests', '429',
            'authentication required', 'not signed in',
        ))
    return any(k in low for k in ('usagelimitexceeded', 'usage limit', 'rate limit', '429'))


def _cooldown_seconds_for_error(e: BaseException, provider: str, default_s: float) -> float:
    low = str(e or '').lower()
    prov = str(provider or '').lower()
    if prov.startswith('custom:'):
        if any(k in low for k in ('insufficient_quota', 'quota', 'usage limit')):
            return max(1.0, float(default_s))
        # Transient 503/overloaded/429 rate limits use a short cooldown so the primary API recovers fast.
        return min(90.0, max(1.0, float(default_s)))
    if prov == 'agy' and ('authentication required' in low or 'not signed in' in low):
        return min(300.0, max(1.0, float(default_s)))
    return max(1.0, float(default_s))


def _is_usage_limit_error(e: BaseException) -> bool:
    return _is_quota_or_rate_limit_error(e, 'Codex')


def _format_user_channel_error(e: BaseException, *, provider: str = '', codex_profile: str | None = None, max_len: int = 28) -> str:
    return _classify_channel_error(e, provider=provider, codex_profile=codex_profile, max_len=max_len)[0]


def _merge_turn_usage(u1, u2) -> dict:
    merged = dict(u1) if isinstance(u1, dict) else {}
    for uk, uv in (u2.items() if isinstance(u2, dict) else ()):
        if isinstance(uv, int) and not isinstance(uv, bool):
            prev_v = merged.get(uk)
            merged[uk] = (prev_v if isinstance(prev_v, int) and not isinstance(prev_v, bool) else 0) + uv
        elif uk not in merged:
            merged[uk] = uv
    return merged


def _is_structured_tool_failure(ev: dict) -> bool:
    """Only trust real non-zero integer exit codes or explicit structured error markers on execution tools."""
    name = str(ev.get('name') or '').strip().lower()
    if name in _NON_URGENT_FAIL_TOOL_NAMES:
        return False
    code = ev.get('exit')
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        return True
    return bool(ev.get('structured_error'))


def _is_high_risk_tool_event(ev: dict) -> bool:
    """Detect zero-exit high-risk commands, deploys, deletes, pushes, or global config writes."""
    name = str(ev.get('name') or '').strip().lower()
    if name in _NON_URGENT_FAIL_TOOL_NAMES:
        return False
    if ev.get('high_risk'):
        return True
    haystack = f"{ev.get('summary') or ''}\n{ev.get('target') or ''}"
    return bool(_HIGH_RISK_TOOL_NAME_RE.search(name) or _HIGH_RISK_CMD_RE.search(haystack))


def _parse_mention_prefix(text: str) -> str | None:
    """Parse strict leading mention prefix: optional single @/＠ + '另想' + explicit separator + non-empty body."""
    s = (text or '').lstrip()
    if not s:
        return None
    if s[0] in ('@', '＠'):
        s = s[1:]
    if not s.startswith('另想'):
        return None
    rest = s[2:]
    if not rest:
        return None
    if not (rest[0].isspace() or rest[0] in _MENTION_SEPS):
        return None
    i = 1
    while i < len(rest) and (rest[i].isspace() or rest[i] in _MENTION_SEPS):
        i += 1
    body = rest[i:].strip()
    return body or None
_SHORT_CMD_RE = re.compile(
    r'^(?:继续|好的|好|行|可以|确认|没问题|谢谢|收到|跑下测试|运行测试|再试试|重试|改吧|可以的|ok|yes|go|run|next|continue)[。！!.,，\s]*$',
    re.I,
)
_REJECT_OR_DEFER_RE = re.compile(
    r'^(?:先看|先看看|先看一下|先不用|暂不|不用改|别改|先不管|算了|没事|稍等)',
    re.I,
)
_WRAP_STRIP = ' \t\r\n*_`~。.'
_LEAD_PREFIX_RE = re.compile(r'^[#>*\-+\s]+')
_MULTI_SPACE_RE = re.compile(r'\s{2,}')
_BLANK_LINE_SPLIT_RE = re.compile(r'\n\s*\n')
_SENT_PUNCT_RE = re.compile(r'[。！？!?]')
_SENT_SPLIT_RE = re.compile(r'(?<=[。！？!?])')


def _clean_plain_line(text: str) -> str:
    s = _LEAD_PREFIX_RE.sub('', (text or '')).strip()
    s = s.replace('`', '').replace('**', '').replace('__', '')
    return _MULTI_SPACE_RE.sub(' ', s).strip()


def _split_lead_and_body(body: str) -> tuple[str, str]:
    """Split body into concise overview lead (up to 3 lines) and expandable detail, preserving all text with zero duplication."""
    raw = (body or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return '', ''
    blocks = [b.strip() for b in _BLANK_LINE_SPLIT_RE.split(raw) if b.strip()]
    overflow_lines: list[str] = []
    valid_lines: list[str] = []
    tail_blocks: list[str] = []
    for idx, blk in enumerate(blocks):
        blk_valid: list[str] = []
        blk_heads: list[str] = []
        for ln in blk.splitlines():
            stripped = ln.strip()
            if not stripped:
                continue
            if stripped.startswith('#'):
                blk_heads.append(stripped)
                continue
            cleaned = _clean_plain_line(stripped)
            if cleaned:
                blk_valid.append(cleaned)
        # Skip pure heading block or single short unpunctuated sub-label when later blocks remain, keeping them in detail.
        is_short_label = (
            idx + 1 < len(blocks)
            and len(blk_valid) == 1
            and not _SENT_PUNCT_RE.search(blk_valid[0])
            and len(blk_valid[0]) < 24
        )
        if not blk_valid or is_short_label:
            overflow_lines.extend(blk_heads)
            overflow_lines.extend(blk_valid)
            continue
        overflow_lines.extend(blk_heads)
        valid_lines = blk_valid
        tail_blocks = blocks[idx + 1:]
        break
    if not valid_lines:
        return '', raw
    lead_lines: list[str] = []
    if len(tail_blocks) == 0 and len(valid_lines) == 1:
        line = valid_lines[0]
        if _SENT_PUNCT_RE.search(line):
            first, rest = _SENT_SPLIT_RE.split(line, maxsplit=1)
            lead_lines.append(first.strip())
            if rest.strip():
                overflow_lines.append(rest.strip())
        else:
            lead_lines.append(line)
    else:
        for cleaned in valid_lines:
            if len(lead_lines) == 0 and len(cleaned) > 60 and _SENT_PUNCT_RE.search(cleaned):
                first, rest = _SENT_SPLIT_RE.split(cleaned, maxsplit=1)
                lead_lines.append(first.strip())
                if rest.strip():
                    overflow_lines.append(rest.strip())
                continue
            if len(lead_lines) < 3:
                lead_lines.append(cleaned)
            else:
                overflow_lines.append(cleaned)
    lead = '\n'.join(lead_lines)
    detail_parts = []
    if overflow_lines:
        detail_parts.append('\n'.join(overflow_lines))
    detail_parts.extend(tail_blocks)
    detail = '\n\n'.join(p for p in detail_parts if p).strip()
    norm_body = f'{lead}\n\n{detail}' if detail else lead
    return lead, norm_body


def _is_ghost_eligible(text: str, ime_composing: bool, suggested_append: str = '') -> bool:
    """Return True only when user has typed a substantive half-sentence outside IME composition."""
    if ime_composing:
        return False
    clean = (text or '').strip()
    if len(clean) < 4 or clean.startswith(('/', '@', '＠', '#', '`', '另想')):
        return False
    if _SHORT_CMD_RE.match(clean) or _REJECT_OR_DEFER_RE.match(clean):
        return False
    if suggested_append:
        sug_clean = suggested_append.replace('\r\n', '\n').strip()
        if not sug_clean or sug_clean in clean.replace('\r\n', '\n'):
            return False
    return True

OBSERVE_CONTRACT = surge_prompts.REALTIME_CONTRACT_WITH_PULL
HANDIN_OBSERVE_CONTRACT = surge_prompts.HANDIN_CONTRACT_WITH_PULL
DRAFT_OBSERVE_CONTRACT = surge_prompts.DRAFT_CONTRACT
CONSULT_CONTRACT = surge_prompts.CONSULT_CONTRACT
POLL_INTERVAL_S = 0.4
MENTION_DEBOUNCE_S = 1.2
_PHRASING_MARKER = '\n---PHRASING---'
_APPEND_MARKER = '\n---APPEND---'


def _safe_marker_hold(buf: str, markers: tuple[str, ...]) -> int:
    """Return length of the longest trailing non-empty prefix that could start any marker."""
    if not buf:
        return 0
    best = 0
    buf_len = len(buf)
    for mk in markers:
        max_k = min(buf_len, len(mk) - 1)
        for k in range(max_k, best, -1):
            if buf.endswith(mk[:k]):
                best = k
                break
    return best


@dataclass(slots=True)
class ParseResult:
    action: str = 'opinion'  # 'silent' | 'retract' | 'opinion'
    target_id: str | None = None
    priority: str = 'normal'
    summary: str = ''
    body: str = ''
    quotes: list[str] = field(default_factory=list)
    suggested_append: str = ''
    nudge: bool = False
    stance: str = 'aligned'  # 'aligned' | 'diverge'
    focus: str = ''
    draft_phrasing: str = ''
    need_read: dict | None = None
    need_read_suppressed: bool = False
    retract_ids: list[str] = field(default_factory=list)
    retract_reasons: dict[str, str] = field(default_factory=dict)


_NATIVE_HANDLE_TOKEN_RE = re.compile(
    r'^(?:step#\d+|item#[^\s,，;；`"\'<>]+|task-[A-Za-z0-9_.-]+|subagent:[A-Za-z0-9_-]+)$',
    re.I,
)


def _parse_native_handles(raw_tail: str) -> list[str]:
    """Parse one or more comma/whitespace-separated native handles, normalizing step leading zeros."""
    tokens = re.split(r'[\s,，;；]+', (raw_tail or '').strip())
    out: list[str] = []
    for tok in tokens:
        t = tok.strip('`"\'<>。；，,')
        if not t or not _NATIVE_HANDLE_TOKEN_RE.fullmatch(t):
            return []
        if t.lower().startswith('step#'):
            t = f'step#{int(t[5:])}'
        elif t.lower().startswith('item#'):
            t = f'item#{t[5:]}'
        elif t.lower().startswith('task-'):
            t = f'task-{t[5:]}'
        elif t.lower().startswith('subagent:'):
            t = f'subagent:{t[9:]}'
        if t not in out:
            out.append(t)
    return out


class StreamParser:
    """Zero-flicker parser buffering only potential control/marker prefixes for instant short-text emission."""
    _MARKERS = ('\n---QUOTE---', '\n---PHRASING---', '\n---APPEND---')
    _HEAD_PREFIXES = ('SILENT', 'RETRACT', 'NEED_READ', 'RISK:', 'NUDGE:', 'UPDATE ', 'DIVERGE:')
    _NEED_READ_LINE_RE = re.compile(r'^NEED_READ\s+(.+?):(\d+)-(\d+)$')
    _NEED_READ_ANY_RE = re.compile(r'^NEED_READ\s+(.+)$', re.I)
    _NATIVE_HANDLE_RE = re.compile(r'^(?:step#\d+|item#[^\s,，;；`"\'<>]+|task-[A-Za-z0-9_.-]+|subagent:[A-Za-z0-9_-]+)$', re.I)
    _RETRACT_LINE_RE = re.compile(r'^RETRACT\s+([A-Za-z0-9_-]+)(?:\s+(resolved|obsolete|superseded|self_corrected))?$', re.I)
    _FOCUS_LINE_RE = re.compile(r'^FOCUS\s*[:：]\s*(.+)$', re.I)
    _FOCUS_START_RE = re.compile(r'^FOCUS\s*[:：]', re.I)
    _SILENT_LINE_RE = re.compile(r'^SILENT(?:[\s:：\-—.,。！!~`*_]+(.*))?$')
    _MEANINGFUL_TEXT_RE = re.compile(r'[\u4e00-\u9fffA-Za-z]')

    def __init__(self, *, allow_need_read: bool = True) -> None:
        self._raw = ''
        self._focus_done = False
        self._focus = ''
        self._retract_done = False
        self._retract_ids: list[str] = []
        self._retract_reasons: dict[str, str] = {}
        self._head_done = False
        self._action = 'opinion'
        self._target_id: str | None = None
        self._priority = 'normal'
        self._stance = 'aligned'
        self._nudge = False
        self._need_read: dict | None = None
        self._allow_need_read = bool(allow_need_read)
        self._need_read_suppressed = False
        self._section = 'body'
        self._pending_body = ''
        self._emitted = ''

    @property
    def focus(self) -> str:
        return self._focus

    @property
    def target_id(self) -> str | None:
        return self._target_id

    @property
    def priority(self) -> str:
        return self._priority

    @property
    def stance(self) -> str:
        return self._stance

    def _resolve_head(self, first: str) -> str:
        clean = first.strip(_WRAP_STRIP)
        if not clean:
            self._action = 'silent'; return ''
        if clean == 'SILENT':
            self._action = 'silent'; return ''
        if m := self._SILENT_LINE_RE.fullmatch(clean):
            tail = (m.group(1) or '').strip()
            if not tail or (len(tail) <= 40 and not self._MEANINGFUL_TEXT_RE.search(tail)):
                self._action = 'silent'; return ''
        if m := self._RETRACT_LINE_RE.fullmatch(clean):
            rid = m.group(1)
            self._action = 'retract'; self._target_id = rid
            if rid not in self._retract_ids:
                self._retract_ids.append(rid)
            if m.group(2):
                self._retract_reasons[rid] = m.group(2).lower()
            return ''
        nr_clean = clean.strip('`*').strip()
        if m := self._NEED_READ_LINE_RE.fullmatch(nr_clean):
            if self._allow_need_read:
                self._action = 'need_read'
                self._need_read = {
                    'kind': 'file',
                    'path': m.group(1).strip().strip('`\'"<>'),
                    'start': int(m.group(2)),
                    'end': int(m.group(3)),
                    'raw_line': first.strip(),
                }
            else:
                self._action = 'silent'
                self._need_read_suppressed = True
            return ''
        if m_any := self._NEED_READ_ANY_RE.fullmatch(nr_clean):
            parsed_handles = _parse_native_handles(m_any.group(1))
            if parsed_handles:
                if self._allow_need_read:
                    self._action = 'need_read'
                    self._need_read = {
                        'kind': 'handles',
                        'handles': parsed_handles,
                        'raw_line': first.strip(),
                    }
                else:
                    self._action = 'silent'
                    self._need_read_suppressed = True
                return ''
        line = first.strip()
        while True:
            if m := re.match(r'^UPDATE\s+([A-Za-z0-9_-]+)\s*:\s*(.*)$', line):
                self._target_id = m.group(1); line = m.group(2).strip(); continue
            if line.startswith('RISK:'):
                self._priority = 'risk'; self._nudge = True; line = line[5:].strip(); continue
            if line.startswith('DIVERGE:'):
                self._stance = 'diverge'; line = line[8:].strip(); continue
            if line.startswith('NUDGE:'):
                self._nudge = True; line = line[6:].strip(); continue
            break
        return line

    def _consume_focus(self, final: bool) -> bool:
        """Consume optional leading FOCUS: line. Returns True if caller should keep waiting."""
        if self._focus_done:
            return False
        if '\n' in self._raw:
            first, rest = self._raw.split('\n', 1)
            if m := self._FOCUS_LINE_RE.match(first.strip(_WRAP_STRIP)):
                self._focus = m.group(1).strip()
                self._raw = rest.lstrip('\r\n')
            self._focus_done = True
            return False
        stripped = self._raw.lstrip(_WRAP_STRIP)
        if final:
            if m := self._FOCUS_LINE_RE.match(stripped.strip(_WRAP_STRIP)):
                self._focus = m.group(1).strip()
                self._raw = ''
            self._focus_done = True
            return False
        if stripped and not 'FOCUS:'.startswith(stripped.upper()) and not self._FOCUS_START_RE.match(stripped):
            self._focus_done = True
            return False
        return True

    def _consume_retracts(self, final: bool) -> bool:
        """Consume one or more leading RETRACT <id> lines so compound RETRACT + new judgment works.

        Returns True when the caller should keep waiting for more streamed characters.
        """
        while not self._retract_done:
            stripped = self._raw.lstrip(_WRAP_STRIP)
            if not stripped:
                if final:
                    self._retract_done = True
                    return False
                return True
            if '\n' in self._raw:
                first, rest = self._raw.split('\n', 1)
                clean = first.strip(_WRAP_STRIP)
                if m := self._RETRACT_LINE_RE.fullmatch(clean):
                    rid = m.group(1)
                    if rid not in self._retract_ids:
                        self._retract_ids.append(rid)
                    if m.group(2):
                        self._retract_reasons[rid] = m.group(2).lower()
                    self._raw = rest.lstrip('\r\n')
                    continue
                self._retract_done = True
                return False
            if final:
                clean = stripped.strip(_WRAP_STRIP)
                if m := self._RETRACT_LINE_RE.fullmatch(clean):
                    rid = m.group(1)
                    if rid not in self._retract_ids:
                        self._retract_ids.append(rid)
                    if m.group(2):
                        self._retract_reasons[rid] = m.group(2).lower()
                    self._raw = ''
                self._retract_done = True
                return False
            if 'RETRACT'.startswith(stripped) or stripped.startswith('RETRACT '):
                return True
            self._retract_done = True
            return False
        return False

    def feed(self, delta: str) -> str:
        self._raw += delta
        if self._consume_focus(final=False):
            return ''
        if self._consume_retracts(final=False):
            return ''
        if not self._head_done:
            stripped = self._raw.lstrip(_WRAP_STRIP)
            if not stripped:
                return ''
            if '\n' in self._raw:
                head, rest = self._raw.split('\n', 1)
                resolved = self._resolve_head(head)
                self._head_done = True
                if self._action != 'opinion':
                    return ''
                self._pending_body = resolved + '\n' + rest
            elif not any(p.startswith(stripped) or stripped.startswith(p) for p in self._HEAD_PREFIXES):
                self._head_done = True
                self._pending_body = self._raw
            else:
                return ''
        else:
            if self._action != 'opinion':
                return ''
            self._pending_body += delta
        return self._flush(final=False)

    def _flush(self, final: bool) -> str:
        if self._section != 'body':
            return ''
        cut = min((i for mk in self._MARKERS if (i := self._pending_body.find(mk)) >= 0), default=-1)
        if cut >= 0:
            emit, self._pending_body, self._section = self._pending_body[:cut], self._pending_body[cut:], 'meta'
        elif final:
            emit, self._pending_body = self._pending_body, ''
        else:
            hold = _safe_marker_hold(self._pending_body, self._MARKERS)
            if hold == 0:
                emit, self._pending_body = self._pending_body, ''
            elif len(self._pending_body) > hold:
                emit, self._pending_body = self._pending_body[:-hold], self._pending_body[-hold:]
            else:
                return ''
        self._emitted += emit
        return emit

    def finish(self) -> tuple[str, ParseResult]:
        self._consume_focus(final=True)
        self._consume_retracts(final=True)
        if not self._head_done:
            if not self._raw.strip(_WRAP_STRIP) and self._retract_ids:
                self._action = 'retract'
                self._target_id = self._retract_ids[0]
                self._head_done = True
                self._pending_body = ''
            else:
                resolved = self._resolve_head(self._raw)
                self._head_done = True
                self._pending_body = resolved if self._action == 'opinion' else ''
        tail = self._flush(final=True)
        if self._action != 'opinion':
            if self._action == 'silent' and self._retract_ids:
                return tail, ParseResult(
                    action='retract',
                    target_id=self._retract_ids[0],
                    focus=self._focus,
                    retract_ids=list(self._retract_ids),
                    retract_reasons=dict(self._retract_reasons),
                )
            return tail, ParseResult(
                action=self._action,
                target_id=self._target_id,
                focus=self._focus,
                need_read=self._need_read,
                need_read_suppressed=self._need_read_suppressed,
                retract_ids=list(self._retract_ids),
                retract_reasons=dict(self._retract_reasons),
            )
        full = self._emitted + self._pending_body
        parts = re.split(r'\n---(QUOTE|PHRASING|APPEND)---\s*\n?', full)
        main = parts[0].strip()
        quotes, phrasing, append = [], '', ''
        for i in range(1, len(parts) - 1, 2):
            if parts[i] == 'QUOTE':
                quotes.extend(ln.strip() for ln in parts[i + 1].splitlines() if ln.strip())
            elif parts[i] == 'PHRASING':
                phrasing = parts[i + 1].strip()
            elif parts[i] == 'APPEND':
                append = parts[i + 1].strip()
        eff_phrasing = phrasing or append
        lines = main.split('\n', 1)
        summary = lines[0].strip()
        body = lines[1].strip() if len(lines) > 1 else ''
        return tail, ParseResult(
            'opinion', self._target_id, self._priority, summary, body, quotes,
            eff_phrasing, self._nudge, self._stance, self._focus, eff_phrasing,
            retract_ids=list(self._retract_ids),
            retract_reasons=dict(self._retract_reasons),
        )


class OpinionStore:
    """Per-conversation store supporting in-place UPDATE, RETRACT, RISK sorting, and rejected_directions."""
    _NUDGE_PHASE_ORDER = {'sent': 1, 'received': 2, 'checking': 3}
    _NUDGE_TERMINAL_FAIL_PHASES = frozenset(('expired', 'dropped', 'evicted'))

    def __init__(self) -> None:
        self._items: dict[str, dict[str, dict]] = {}
        self.rejected: dict[str, list[str]] = {}
        self.done_keys: set[tuple[str, str, str]] = set()

    def apply(self, conv_id: str, turn_id: str, track: str, res: ParseResult, oid: str | None = None, origin: str | None = None, audience: str = 'user') -> dict | None:
        bucket = self._items.setdefault(conv_id, {})
        if res.action == 'silent':
            return None
        if res.action == 'retract' and res.target_id:
            bucket.pop(res.target_id, None)
            return None
        key = res.target_id or oid or uuid.uuid4().hex[:10]
        eff_origin = origin or ('consult' if track == 'consult' else 'main')
        eff_audience = 'ai' if audience == 'ai' else 'user'
        clean_summary = _clean_plain_line(res.summary)
        lead, norm_body = _split_lead_and_body(res.body)
        # Hard backend switch: AI-directed mid-execution nudges never carry adoptable phrasing.
        eff_phrasing = '' if eff_audience == 'ai' else (res.draft_phrasing or res.suggested_append or '').strip()
        existing = bucket.get(key)
        if existing is not None and existing.get('origin') != eff_origin:
            # Never allow one origin (e.g. draft review) to overwrite another origin's slot (e.g. main observation).
            key = uuid.uuid4().hex[:10]
            existing = None
        if (
            existing is not None
            and existing.get('track') == track
            and existing.get('origin') == eff_origin
            and existing.get('audience', 'user') == eff_audience
            and existing.get('turn_id') == turn_id
            and existing.get('priority') == res.priority
            and existing.get('stance') == res.stance
            and existing.get('summary') == clean_summary
            and existing.get('body') == norm_body
            and existing.get('quotes') == res.quotes
            and (existing.get('draft_phrasing') or existing.get('suggested_append') or '') == eff_phrasing
        ):
            # Same turn, ID, origin, audience, and content: keep revision and any existing nudge_status intact.
            return existing
        rec = {
            'opinion_id': key, 'track': track, 'origin': eff_origin, 'audience': eff_audience,
            'turn_id': turn_id, 'priority': res.priority,
            'stance': res.stance, 'revision': uuid.uuid4().hex[:8],
            'summary': clean_summary, 'lead': lead, 'body': norm_body,
            'quotes': res.quotes, 'anchor_rect': None,
            'draft_phrasing': eff_phrasing,
            'suggested_append': eff_phrasing, 'can_adopt': bool(eff_phrasing),
            'updated_at': time.time(),
        }
        bucket[key] = rec
        return rec

    def apply_nudge_status(
        self,
        conv_id: str,
        opinion_id: str,
        revision: str,
        phase: str,
        *,
        turn_id: str = '',
    ) -> bool:
        is_prog = phase in self._NUDGE_PHASE_ORDER
        is_fail = phase in self._NUDGE_TERMINAL_FAIL_PHASES
        if not conv_id or not opinion_id or not revision or not (is_prog or is_fail):
            return False
        rec = self._items.get(conv_id, {}).get(opinion_id)
        if not rec:
            return False
        if rec.get('track') != 'observe' or rec.get('origin') != 'main':
            return False
        if turn_id and rec.get('turn_id') and rec.get('turn_id') != turn_id:
            return False
        if rec.get('revision') != revision:
            return False
        cur = rec.get('nudge_status')
        if isinstance(cur, dict) and cur.get('revision') == revision:
            cur_phase = str(cur.get('phase') or '')
            if is_fail:
                # Never overwrite a confirmed delivery phase (sent+) or repeat identical terminal state.
                if cur_phase in self._NUDGE_PHASE_ORDER or cur_phase == phase:
                    return False
            else:
                if self._NUDGE_PHASE_ORDER.get(cur_phase, 0) >= self._NUDGE_PHASE_ORDER[phase]:
                    return False
        rec['nudge_status'] = {'revision': revision, 'phase': phase}
        return True

    def retract(self, conv_id: str, opinion_id: str | None) -> bool:
        if not opinion_id:
            return False
        return self._items.get(conv_id, {}).pop(opinion_id, None) is not None

    def demote_stale_risks(self, conv_id: str, current_turn_id: str) -> bool:
        """Demote prior-turn observe RISK items to normal without breaking matching sent receipts."""
        if not current_turn_id:
            return False
        changed = False
        for rec in self._items.get(conv_id, {}).values():
            if rec.get('track') != 'consult' and rec.get('turn_id') != current_turn_id and rec.get('priority') == 'risk':
                rec['priority'] = 'normal'
                # Preserve revision on demotion-only change so retired sent items stay matched and do not replay.
                changed = True
        return changed

    def prune_stale_observe(self, conv_id: str, current_turn_id: str) -> list[str]:
        """Remove prior-turn observe opinions after a successful new turn, keeping consult items intact."""
        if not current_turn_id:
            return []
        bucket = self._items.get(conv_id, {})
        stale_ids = [
            oid for oid, rec in bucket.items()
            if rec.get('track') != 'consult' and rec.get('turn_id') != current_turn_id
        ]
        for oid in stale_ids:
            bucket.pop(oid, None)
        return stale_ids

    def dismiss(self, conv_id: str, opinion_id: str) -> bool:
        if rec := self._items.get(conv_id, {}).pop(opinion_id, None):
            lst = self.rejected.setdefault(conv_id, [])
            if rec['summary'] and rec['summary'] not in lst:
                lst.append(rec['summary'])
                del lst[:-10]
            return True
        return False

    def list_sorted(self, conv_id: str) -> list[dict]:
        vals = list(self._items.get(conv_id, {}).values())
        return sorted(vals, key=lambda x: (0 if x['priority'] == 'risk' else 1, -x['updated_at']))

    def has_done(self, conv_id: str, turn_id: str, packet: str) -> bool:
        return (conv_id, turn_id, hashlib.sha256(packet.encode('utf-8')).hexdigest()) in self.done_keys

    def mark_done(self, conv_id: str, turn_id: str, packet: str) -> None:
        self.done_keys.add((conv_id, turn_id, hashlib.sha256(packet.encode('utf-8')).hexdigest()))

    def purge_conversation(self, conv_id: str) -> None:
        """Drop live opinion cards while preserving lightweight rejected directions and done_keys."""
        self._items.pop(conv_id, None)


@dataclass(frozen=True, slots=True)
class RouteSpec:
    mode: str        # 'realtime' | 'handin' | 'draft' | 'consult'
    origin: str      # 'main' | 'draft' | 'consult'
    audience: str    # 'ai' | 'user'
    allow_nudge: bool
    allow_phrasing: bool
    bypass_dedup: bool
    force_emit: bool


ROUTE_TABLE: dict[str, RouteSpec] = {
    'realtime': RouteSpec('realtime', 'main', 'ai', True, False, False, False),
    'handin': RouteSpec('handin', 'main', 'user', False, True, True, True),
    'draft': RouteSpec('draft', 'draft', 'user', False, True, False, False),
    'consult': RouteSpec('consult', 'consult', 'user', False, True, True, True),
}


def resolve_route(origin: str, *, in_progress: bool, mention_active: bool = False) -> RouteSpec:
    if origin == 'consult':
        return ROUTE_TABLE['consult']
    if origin == 'draft':
        return ROUTE_TABLE['draft']
    if in_progress and not mention_active:
        return ROUTE_TABLE['realtime']
    return ROUTE_TABLE['handin']


@dataclass(slots=True)
class ThreadTrack:
    """Isolated remote thread and send cursor bound to (track_group, exec_provider, exec_model)."""
    provider: str = ''
    model: str = ''
    tid: str | None = None
    turn_id: str | None = None
    turns: int = 0
    bytes: int = 0
    cursor: collector.PacketCursor = field(default_factory=collector.PacketCursor)
    surge_cursor: surge_models.TrackCursor = field(default_factory=surge_models.TrackCursor)
    sent_disc_total: int = 0


@dataclass(slots=True)
class SessionSlot:
    """Per-session live observation and consult runtime state (no eviction cap)."""
    session_id: str
    platform: str = ''
    title: str = ''
    model: str | None = None
    cwd: str | None = None
    profile: str | None = None
    record_path: str | None = None
    tail: collector.TailState = field(default_factory=collector.TailState)
    active_tid: str | None = None
    active_turn_id: str | None = None
    turn_turns: int = 0
    turn_bytes: int = 0
    draft_tid: str | None = None
    draft_turn_id: str | None = None
    draft_turns: int = 0
    draft_bytes: int = 0
    draft_seq: int = 0
    obs_task: asyncio.Task | None = None
    obs_running: bool = False
    obs_dirty: bool = False
    dirty_since: float = 0.0
    last_editor_text: str = ''
    main_dirty: bool = False
    editor_dirty: bool = False
    last_stat: tuple[int, int] | None = None
    focus_label: str = ''
    active_ops: int = 0
    consult_threads: dict[str, str] = field(default_factory=dict)
    consult_meta: dict[str, tuple[str, str]] = field(default_factory=dict)
    consult_cursors: dict[str, tuple[collector.PacketCursor, surge_models.TrackCursor]] = field(default_factory=dict)
    resolved_doc_root: Path | None = None
    route_tracks: dict[tuple[str, str, str], ThreadTrack] = field(default_factory=dict)
    sent_disc_total: int = 0
    seen_disc_total: int = 0
    session_gen: int = 0
    disc_gen: int = 0
    ask_inflight: int = 0
    last_event: dict | None = None
    mention_active: bool = False
    handin_pending: bool = False
    handin_since: float = 0.0
    handin_done_sig: tuple[str, int, int] = ('', -1, -1)
    auto_discovered: bool = False
    dirty_high_signal: bool = False
    dirty_urgent: bool = False
    last_realtime_done_at: float = 0.0
    last_tool_update_seq: int = 0
    last_activity_at: float = field(default_factory=time.monotonic)
    sent_nudge_meta: dict[str, dict] = field(default_factory=dict)
    subagent_tracker: collector.SubagentTracker = field(default_factory=collector.SubagentTracker)
    subagent_urgent: bool = False
    subagent_urgent_since: float = 0.0
    last_subagent_wake_at: float = 0.0
    native_cache: dict = field(default_factory=dict)


class CompanionEngine:
    """Routes editor/session events across an uncapped pool of live sessions and independent consult tracks."""

    def __init__(
        self,
        emit_fn,
        nudge_dir: Path | None = None,
        discussions_dir: Path | None = None,
        *,
        mirror_data_dir: Path | None = None,
        enable_remote_mirror: bool | None = None,
        mirror_client: remote_mirror.RemoteMirrorClient | None = None,
    ) -> None:
        self.emit = emit_fn
        self.nudge_dir = nudge_dir
        if discussions_dir is not None:
            self.discussions_dir = Path(discussions_dir)
        elif nudge_dir is not None:
            self.discussions_dir = Path(nudge_dir) / '_discussions'
        else:
            self.discussions_dir = DEFAULT_DISCUSSIONS_DIR
        self._mirror_data_dir: Path = (
            Path(mirror_data_dir)
            if mirror_data_dir is not None
            else (Path(nudge_dir).parent if nudge_dir is not None else remote_mirror.default_data_dir())
        )
        self._mirror_enabled: bool = (
            bool(enable_remote_mirror)
            if enable_remote_mirror is not None
            else (nudge_dir is None and not remote_mirror.RemoteMirrorClient.is_disabled())
        )
        self._mirror_client = mirror_client
        self._mirror_lock = threading.Lock()
        self._mirror_pending: list[dict] = []
        self._mirror_view: dict | None = None
        self._mirror_last_live_hash: str = ''
        self._mirror_watch_sig: tuple[int, int] | None = None
        self._loaded_disc_cids: set[str] = set()
        self._inflight_ask_count: int = 0
        self.store = OpinionStore()
        self.paused = False
        self.quiet = False
        self.session: dict = {'id': '', 'title': '', 'platform': '', 'bound': False}
        self._default_slot = SessionSlot(session_id='')
        self.slots: dict[str, SessionSlot] = {}
        self.discussions: dict[str, dict[str, list[dict]]] = {}
        self.receipts: dict[str, str] = {}
        self._ime_composing = False
        self._last_emitted_bg_risk = False
        self._last_emitted_bg_sig: tuple = ()
        self._seen_risks: set[tuple[str, str, str]] = set()
        self._pending_mention: str | None = None
        self._mention_since = 0.0
        self._last_sent_mention = ''
        self.codex_channels: dict[str | None, CodexChannel] = {}
        self.agy_channels: dict[str, AgyChannel] = {}
        self.custom_apis: dict[str, dict] = {}
        self.custom_channels: dict[str, OpenAICompatChannel] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._recent_risk_history: list[dict] = []
        self._nudge_cooldown: dict[tuple[str, str, str], tuple[float, str, str]] = {}
        self.agy_model: str = 'follow'
        self.agy_effort: str = 'follow'
        self.codex_model: str = 'follow'
        self.codex_effort: str = 'follow'
        self.account_pools: dict[str, dict] = {
            p: {'mode': 'follow', 'selected': '', 'pool': None, 'disabled': []}
            for p in ('Codex', 'AGY', 'Custom')
        }
        self.codex_cooldown_s: float = 1800.0
        self._account_cooldowns: dict[str, dict[str, float]] = {'Codex': {}, 'AGY': {}, 'Custom': {}}
        self._codex_cooldown_until: dict[str, float] = self._account_cooldowns['Codex']
        self._account_last_used: dict[str, str] = {'Codex': '', 'AGY': '', 'Custom': ''}
        self.task_routes: dict[str, dict[str, dict[str, str]]] = {
            p: {m: {'provider': 'follow', 'model': 'follow', 'effort': 'follow'} for m in TASK_ROUTE_MODES}
            for p in PLATFORM_BUCKETS
        }
        self.subagent_agy_dir: Path | None = None
        self.subagent_codex_dir: Path | None = None
        if self.nudge_dir is None:
            self._load_recent_risk_history()

    def _load_recent_risk_history(self) -> None:
        try:
            log_dir = trace_log.get_log_dir()
            core_log = log_dir / f"{time.strftime('%Y%m%d')}-core.jsonl"
            if not core_log.is_file():
                return
            size = core_log.stat().st_size
            read_from = max(0, size - 256 * 1024)
            with core_log.open('rb') as f:
                if read_from > 0:
                    f.seek(read_from)
                    f.readline()
                raw = f.read().decode('utf-8', errors='replace')
            items: list[dict] = []
            for ln in raw.splitlines():
                if '"observe_done"' not in ln or '"risk"' not in ln:
                    continue
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                data = ev.get('data') or {}
                if ev.get('event') != 'observe_done' or data.get('priority') != 'risk':
                    continue
                ts_ms = ev.get('ts_ms')
                ts = float(ts_ms) / 1000.0 if isinstance(ts_ms, (int, float)) else time.time()
                summary = str(data.get('summary') or '').strip()
                if not summary:
                    continue
                items.append({'ts': ts, 'cwd': str(data.get('cwd') or ''), 'files': list(data.get('files') or ()), 'summary': summary})
            self._recent_risk_history = items[-64:]
        except Exception:
            pass

    def _record_recent_risk(self, cwd: str, files: set[str], summary: str) -> None:
        if not summary:
            return
        self._recent_risk_history.append({'ts': time.time(), 'cwd': cwd or '', 'files': sorted(files), 'summary': summary})
        if len(self._recent_risk_history) > 64:
            self._recent_risk_history = self._recent_risk_history[-64:]

    def _slot(self) -> SessionSlot:
        cid = self.session.get('id', '')
        return self.slots[cid] if cid and cid in self.slots else self._default_slot

    def _is_fg(self, cid: str) -> bool:
        return cid == self._conv_id()

    def _conv_id(self) -> str:
        return self.session.get('id', '') or 'unbound'

    # Compatibility properties forwarding to the active foreground slot
    @property
    def tail(self) -> collector.TailState: return self._slot().tail
    @tail.setter
    def tail(self, v: collector.TailState) -> None: self._slot().tail = v

    @property
    def focus_label(self) -> str: return self._slot().focus_label
    @focus_label.setter
    def focus_label(self, v: str) -> None: self._slot().focus_label = v

    @property
    def thinking(self) -> bool: return self._slot().active_ops > 0
    @thinking.setter
    def thinking(self, v: bool) -> None:
        s = self._slot()
        if v and s.active_ops == 0:
            s.active_ops = 1
        elif not v:
            s.active_ops = 0

    @property
    def _active_ops(self) -> int: return self._slot().active_ops
    @_active_ops.setter
    def _active_ops(self, v: int) -> None: self._slot().active_ops = max(0, v)

    @property
    def turn_turns(self) -> int: return self._slot().turn_turns
    @turn_turns.setter
    def turn_turns(self, v: int) -> None: self._slot().turn_turns = v

    @property
    def turn_bytes(self) -> int: return self._slot().turn_bytes
    @turn_bytes.setter
    def turn_bytes(self, v: int) -> None: self._slot().turn_bytes = v

    @property
    def active_tid(self) -> str | None: return self._slot().active_tid
    @active_tid.setter
    def active_tid(self, v: str | None) -> None: self._slot().active_tid = v

    @property
    def active_turn_id(self) -> str | None: return self._slot().active_turn_id
    @active_turn_id.setter
    def active_turn_id(self, v: str | None) -> None: self._slot().active_turn_id = v

    @property
    def active_model(self) -> str | None: return self._slot().model
    @active_model.setter
    def active_model(self, v: str | None) -> None: self._slot().model = v

    @property
    def active_cwd(self) -> str | None: return self._slot().cwd
    @active_cwd.setter
    def active_cwd(self, v: str | None) -> None: self._slot().cwd = v

    @property
    def active_profile(self) -> str | None: return self._slot().profile
    @active_profile.setter
    def active_profile(self, v: str | None) -> None: self._slot().profile = v

    @property
    def active_record_path(self) -> str | None: return self._slot().record_path
    @active_record_path.setter
    def active_record_path(self, v: str | None) -> None: self._slot().record_path = v

    @property
    def session_gen(self) -> int: return self._slot().session_gen
    @session_gen.setter
    def session_gen(self, v: int) -> None: self._slot().session_gen = v

    @property
    def obs_task(self) -> asyncio.Task | None: return self._slot().obs_task
    @obs_task.setter
    def obs_task(self, v: asyncio.Task | None) -> None: self._slot().obs_task = v

    @property
    def _obs_running(self) -> bool: return self._slot().obs_running
    @_obs_running.setter
    def _obs_running(self, v: bool) -> None: self._slot().obs_running = v

    @property
    def _obs_dirty(self) -> bool: return self._slot().obs_dirty
    @_obs_dirty.setter
    def _obs_dirty(self, v: bool) -> None: self._slot().obs_dirty = v

    @property
    def _dirty_since(self) -> float: return self._slot().dirty_since
    @_dirty_since.setter
    def _dirty_since(self, v: float) -> None: self._slot().dirty_since = v

    @property
    def _last_editor_text(self) -> str: return self._slot().last_editor_text
    @_last_editor_text.setter
    def _last_editor_text(self, v: str) -> None: self._slot().last_editor_text = v

    @property
    def _editor_dirty(self) -> bool: return self._slot().editor_dirty
    @_editor_dirty.setter
    def _editor_dirty(self, v: bool) -> None: self._slot().editor_dirty = v

    @property
    def consult_threads(self) -> dict[str, str]: return self._slot().consult_threads

    @property
    def codex(self) -> CodexChannel | None:
        return self.codex_channels.get(self._slot().profile)

    @codex.setter
    def codex(self, ch: CodexChannel | None) -> None:
        prof = self._slot().profile
        if ch is None:
            self.codex_channels.pop(prof, None)
        else:
            self.codex_channels[prof] = ch

    def _begin_op(self, slot: SessionSlot | None = None) -> None:
        s = slot or self._slot()
        s.active_ops += 1

    def _end_op(self, slot: SessionSlot | None = None) -> None:
        s = slot or self._slot()
        if s.active_ops > 0:
            s.active_ops -= 1

    def _flat_discussions(self, cid: str) -> list[dict]:
        msgs: list[dict] = []
        for thread_msgs in self.discussions.get(cid, {}).values():
            msgs.extend(thread_msgs)
        return msgs

    def _disc_path(self, cid: str) -> Path | None:
        if not cid or cid == 'unbound':
            return None
        safe = nudge_hook._safe_name(cid)
        return self.discussions_dir / f'{safe}.json'

    def _inflight_ask_path(self) -> Path:
        return self.discussions_dir / '.ask_inflight.json'

    def _set_ask_inflight(self, delta: int, cid: str = '') -> None:
        self._inflight_ask_count = max(0, self._inflight_ask_count + delta)
        p = self._inflight_ask_path()
        try:
            if self._inflight_ask_count <= 0:
                p.unlink(missing_ok=True)
                return
            self.discussions_dir.mkdir(parents=True, exist_ok=True)
            nudge_hook._atomic_write_json(p, {
                'pid': os.getpid(),
                'count': self._inflight_ask_count,
                'session_id': cid,
                'started_at': time.time(),
            })
        except OSError:
            pass

    def _save_discussions(self, cid: str) -> None:
        p = self._disc_path(cid)
        if p is None:
            return
        raw_threads = self.discussions.get(cid)
        if not raw_threads:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            return
        threads: dict[str, list[dict]] = {
            str(k): [dict(m) for m in v if isinstance(m, dict)]
            for k, v in raw_threads.items()
            if isinstance(v, list) and v
        }
        if not threads:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            return

        def _total_msgs() -> int:
            return sum(len(v) for v in threads.values())

        def _pop_oldest() -> None:
            for tk in list(threads.keys()):
                if threads[tk]:
                    threads[tk].pop(0)
                    if not threads[tk]:
                        threads.pop(tk, None)
                    return

        while _total_msgs() > MAX_SAVED_DISCUSSION_MSGS:
            _pop_oldest()
        payload = {'session_id': cid, 'updated_at': time.time(), 'threads': threads}
        while threads and len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > MAX_SAVED_DISCUSSION_BYTES:
            _pop_oldest()
            payload['threads'] = threads
        if not threads:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            self.discussions_dir.mkdir(parents=True, exist_ok=True)
            nudge_hook._atomic_write_json(p, payload)
        except OSError:
            pass

    def _load_discussions_if_needed(self, cid: str, slot: SessionSlot | None = None) -> None:
        if not cid or cid == 'unbound' or cid in self._loaded_disc_cids or cid in self.discussions:
            return
        self._loaded_disc_cids.add(cid)
        p = self._disc_path(cid)
        if p is None or not p.is_file():
            return
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        raw_threads = data.get('threads')
        if not isinstance(raw_threads, dict):
            return
        loaded: dict[str, list[dict]] = {}
        for tk, msgs in raw_threads.items():
            if not isinstance(msgs, list):
                continue
            clean = [
                m for m in msgs
                if isinstance(m, dict) and m.get('role') in ('user', 'assistant') and isinstance(m.get('content'), str)
            ]
            if clean:
                loaded[str(tk)] = clean
        if loaded:
            self.discussions[cid] = loaded
            target_slot = slot if slot is not None else self.slots.get(cid)
            if target_slot is not None:
                cnt = len(self._flat_discussions(cid))
                target_slot.sent_disc_total = max(target_slot.sent_disc_total, cnt)
                target_slot.seen_disc_total = max(target_slot.seen_disc_total, cnt)

    def _delete_discussions_file(self, cid: str) -> tuple[bool, str]:
        p = self._disc_path(cid)
        if p is None:
            return True, ''
        try:
            p.unlink(missing_ok=True)
            return True, ''
        except OSError as e:
            return False, str(e)

    def clear_session_discussions(self, cid: str) -> tuple[bool, str, bool]:
        if not cid or cid == 'unbound':
            return False, 'unbound', False
        p = self._disc_path(cid)
        had_file = bool(p and p.is_file())
        del_ok, del_err = self._delete_discussions_file(cid)
        if not del_ok:
            trace_log.log_event(
                'core', 'ask', 'discussions_clear_failed',
                session_id=cid,
                data={'error': del_err},
            )
            return False, del_err, False
        had_mem = bool(self.discussions.pop(cid, None))
        self._loaded_disc_cids.add(cid)
        slot = self.slots.get(cid)
        if slot is not None:
            slot.disc_gen += 1
            slot.consult_threads.clear()
            slot.consult_meta.clear()
            slot.consult_cursors.clear()
            slot.sent_disc_total = 0
            slot.seen_disc_total = 0
            for tr in slot.route_tracks.values():
                tr.sent_disc_total = 0
        trace_log.log_event(
            'core', 'ask', 'discussions_cleared',
            session_id=cid,
            data={'had_memory': had_mem, 'had_file': had_file},
        )
        return True, '', (had_mem or had_file)

    def prune_expired_discussion_files(self, *, now_wall: float | None = None) -> list[str]:
        if not self.discussions_dir.is_dir():
            return []
        cur = time.time() if now_wall is None else now_wall
        active_id = str(self.session.get('id') or '') if self.session.get('bound') else ''
        removed: list[str] = []
        try:
            files = list(self.discussions_dir.glob('*.json'))
        except OSError:
            return []
        for f in files:
            if f.name.startswith('.'):
                continue
            try:
                age_s = cur - f.stat().st_mtime
                if age_s < SESSION_IDLE_RETIRE_S:
                    continue
                data = json.loads(f.read_text(encoding='utf-8'))
                sid = str(data.get('session_id') or '') if isinstance(data, dict) else ''
            except (OSError, ValueError):
                continue
            if sid and (sid in self.slots or sid == active_id):
                continue
            try:
                f.unlink(missing_ok=True)
                if sid:
                    self._loaded_disc_cids.discard(sid)
                    self.discussions.pop(sid, None)
                removed.append(f.name)
            except OSError:
                continue
        return removed

    @staticmethod
    def extract_mention(text: str) -> str | None:
        return _parse_mention_prefix(text)

    def _mark_fg_risks_seen(self, cid: str) -> None:
        if not cid or cid == 'unbound':
            return
        for o in self.store.list_sorted(cid):
            if o.get('priority') == 'risk':
                self._seen_risks.add((cid, o['opinion_id'], o.get('revision', '')))

    def _collect_background_risks(self, fg_cid: str) -> list[dict]:
        items: list[tuple[float, dict]] = []
        for other_cid, other_slot in self.slots.items():
            if other_cid == fg_cid:
                continue
            for o in self.store.list_sorted(other_cid):
                if o.get('priority') == 'risk' and (other_cid, o['opinion_id'], o.get('revision', '')) not in self._seen_risks:
                    items.append((
                        float(o.get('updated_at') or 0.0),
                        {
                            'session_id': other_cid,
                            'title': other_slot.title,
                            'opinion_id': o['opinion_id'],
                            'summary': o['summary'],
                        },
                    ))
        items.sort(key=lambda pair: -pair[0])
        return [rec for _, rec in items[:5]]

    def _background_risk_sig(self, fg_cid: str) -> tuple:
        sig = []
        for other_cid in self.slots.keys():
            if other_cid == fg_cid:
                continue
            for o in self.store.list_sorted(other_cid):
                if o.get('priority') == 'risk' and (other_cid, o['opinion_id'], o.get('revision', '')) not in self._seen_risks:
                    sig.append((other_cid, o['opinion_id'], o.get('revision', '')))
        sig.sort()
        return tuple(sig)

    def _has_background_risk(self, fg_cid: str) -> bool:
        return bool(self._collect_background_risks(fg_cid))

    def _agy_catalog(self) -> list[dict]:
        if self.agy is not None and getattr(self.agy, 'discovered_models', None):
            return list(self.agy.discovered_models)
        return locator.default_agy_models()

    def _codex_catalog(self, profile: str | None = None) -> list[dict]:
        return locator.list_codex_models(profile)

    def _public_custom_apis(self) -> list[dict]:
        return [
            {
                'id': cfg['id'],
                'name': cfg['name'],
                'base_url': cfg['base_url'],
                'models': cfg['models'],
                'has_key': bool(cfg.get('api_key')),
            }
            for cfg in self.custom_apis.values()
        ]

    @staticmethod
    def _parse_model_list(raw: object) -> list[str]:
        if isinstance(raw, list):
            parts = [str(x).strip() for x in raw]
        else:
            parts = [p.strip() for p in re.split(r'[,;\n，；]+', str(raw or ''))]
        out: list[str] = []
        seen: set[str] = set()
        for p in parts:
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return out

    def _custom_catalog(self) -> list[dict]:
        out: list[dict] = []
        for api_id, cfg in self.custom_apis.items():
            if not cfg.get('base_url'):
                continue
            for m in self._parse_model_list(cfg.get('models')):
                out.append({
                    'provider': f'Custom:{api_id}',
                    'id': m,
                    'name': m,
                    'api_name': cfg.get('name') or api_id,
                    'efforts': [],
                })
        return out

    @staticmethod
    def _is_custom_provider(provider: str) -> bool:
        return isinstance(provider, str) and provider.startswith('Custom:') and len(provider) > 7

    def _custom_api_id(self, provider: str) -> str:
        return provider[7:] if self._is_custom_provider(provider) else ''

    def _normalize_provider(self, raw: object) -> str:
        s = str(raw or '').strip()
        sl = s.lower()
        if sl == 'agy':
            return 'AGY'
        if sl == 'codex':
            return 'Codex'
        if sl.startswith('custom:'):
            suffix = s[7:].strip()
            if suffix:
                return f'Custom:{suffix}'
        return 'follow'

    def _infer_provider_for_model(self, model_id: str, slot: SessionSlot | None = None) -> str:
        if not model_id or model_id == 'follow':
            return 'follow'
        s = slot or self._slot()
        agy_ids = {str(it.get('id') or '') for it in self._agy_catalog()}
        cdx_ids = {str(it.get('id') or '') for it in self._codex_catalog(s.profile)}
        if model_id in agy_ids and model_id not in cdx_ids:
            return 'AGY'
        if model_id in cdx_ids and model_id not in agy_ids:
            return 'Codex'
        if model_id.startswith('gemini'):
            return 'AGY'
        if model_id.startswith(('gpt-', 'o1', 'o3', 'o4')):
            return 'Codex'
        return 'follow'

    def _normalize_task_route(self, raw: object, slot: SessionSlot | None = None) -> dict[str, str]:
        d = raw if isinstance(raw, dict) else {}
        prov = self._normalize_provider(d.get('provider'))
        model = locator._normalize_override(d.get('model'))
        eff = locator._normalize_override(d.get('effort')).lower()
        if eff != 'follow' and eff not in locator.VALID_EFFORTS:
            eff = 'follow'
        if self._is_custom_provider(prov):
            return {'provider': prov, 'model': model, 'effort': 'follow'}
        if model != 'follow' and prov == 'follow':
            prov = self._infer_provider_for_model(model, slot)
        return {'provider': prov, 'model': model, 'effort': eff}

    @property
    def agy(self) -> AgyChannel | None:
        return self.agy_channels.get('default')

    @agy.setter
    def agy(self, ch: AgyChannel | None) -> None:
        if ch is None:
            self.agy_channels.pop('default', None)
        else:
            self.agy_channels['default'] = ch

    @property
    def codex_account_mode(self) -> str:
        return self.account_pools['Codex']['mode']

    @codex_account_mode.setter
    def codex_account_mode(self, v: str) -> None:
        self.account_pools['Codex']['mode'] = v

    @property
    def codex_selected_profile(self) -> str:
        return self.account_pools['Codex']['selected']

    @codex_selected_profile.setter
    def codex_selected_profile(self, v: str) -> None:
        self.account_pools['Codex']['selected'] = v

    @property
    def codex_pool(self) -> list[str] | None:
        return self.account_pools['Codex']['pool']

    @codex_pool.setter
    def codex_pool(self, v: list[str] | None) -> None:
        self.account_pools['Codex']['pool'] = v

    @property
    def codex_disabled_profiles(self) -> list[str]:
        return self.account_pools['Codex']['disabled']

    @codex_disabled_profiles.setter
    def codex_disabled_profiles(self, v: list[str]) -> None:
        self.account_pools['Codex']['disabled'] = v

    @property
    def _codex_last_used_profile(self) -> str:
        return self._account_last_used['Codex']

    @_codex_last_used_profile.setter
    def _codex_last_used_profile(self, v: str) -> None:
        self._account_last_used['Codex'] = v

    @staticmethod
    def _pool_platform(exec_provider: str) -> str:
        ep = str(exec_provider or '')
        if ep == 'Codex':
            return 'Codex'
        if ep == 'AGY':
            return 'AGY'
        if ep.lower().startswith('custom:'):
            return 'Custom'
        return ''

    def _available_accounts(self, platform: str) -> list[str]:
        if platform == 'Codex':
            return locator.list_codex_accounts()
        if platform == 'AGY':
            return locator.list_agy_accounts()
        if platform == 'Custom':
            return list(self.custom_apis.keys())
        return []

    def _validate_account_id(self, platform: str, raw: str) -> str | None:
        val = str(raw or '').strip()
        if not val:
            return None
        if platform == 'Codex':
            return locator.codex_account(val)
        if platform == 'AGY':
            return locator.agy_account(val)
        if platform == 'Custom':
            return val if val in self.custom_apis else None
        return None

    def _custom_api_supports_model(self, api_id: str, required_model: str) -> bool:
        if not required_model:
            return True
        cfg = self.custom_apis.get(api_id)
        if not cfg:
            return False
        models = self._parse_model_list(cfg.get('models'))
        return (not models) or (required_model in models)

    def _effective_account_pool(self, platform: str, *, required_model: str = '') -> list[str]:
        cfg = self.account_pools.get(platform)
        if cfg is None:
            return []
        disabled = set(cfg['disabled'])
        raw_pool = cfg['pool']
        if raw_pool is not None:
            pool: list[str] = []
            seen: set[str] = set()
            for raw in raw_pool:
                acc = self._validate_account_id(platform, raw)
                if acc and acc not in seen and acc not in disabled:
                    seen.add(acc)
                    pool.append(acc)
        else:
            avail = [n for n in self._available_accounts(platform) if n not in disabled]
            if platform == 'Codex':
                pool = sorted(avail, key=lambda n: (1 if n == '.codex' else 0, n.lower()))
            elif platform == 'AGY':
                pool = sorted(avail, key=lambda n: (1 if n == 'default' else 0, n.lower()))
            else:
                pool = avail
        if platform == 'Custom' and required_model:
            return [aid for aid in pool if self._custom_api_supports_model(aid, required_model)]
        return pool

    def _account_cooldown_remaining(self, platform: str) -> dict[str, int]:
        bucket = self._account_cooldowns.get(platform)
        if bucket is None:
            return {}
        now = time.monotonic()
        out: dict[str, int] = {}
        for acc_id, deadline in list(bucket.items()):
            rem = deadline - now
            if rem <= 0:
                bucket.pop(acc_id, None)
            else:
                out[acc_id] = int(rem) + (1 if rem % 1 > 0 else 0)
        return out

    def _mark_account_cooldown(self, platform: str, acc_id: str | None, *, duration_s: float | None = None) -> str:
        if platform == 'Codex':
            eff = locator.codex_account(acc_id) or '.codex'
        elif platform == 'AGY':
            eff = locator.agy_account(acc_id) or 'default'
        else:
            eff = str(acc_id or '').strip()
        cd_s = max(1.0, float(self.codex_cooldown_s if duration_s is None else duration_s))
        if eff:
            self._account_cooldowns.setdefault(platform, {})[eff] = time.monotonic() + cd_s
        return eff

    def _pool_unavailable_reason(self, platform: str, required_model: str = '') -> str:
        if platform == 'Custom' and required_model:
            eff_pool = self._effective_account_pool('Custom', required_model=required_model)
            if not eff_pool:
                return f'轮询池 Custom 中无支持模型 {required_model} 的可用接口'
        return f'轮询池 {platform} 账号额度均已达上限'

    def _clear_account_cooldown(self, platform: str | None = None) -> bool:
        cleared = False
        targets = ('Codex', 'AGY', 'Custom') if not platform or str(platform).lower() == 'all' else (str(platform),)
        for p in targets:
            bucket = self._account_cooldowns.get(p)
            if bucket:
                bucket.clear()
                cleared = True
        return cleared

    def _resolve_account(
        self,
        platform: str,
        slot: SessionSlot | None,
        *,
        primary_id: str = '',
        exclude: set[str] | None = None,
        required_model: str = '',
    ) -> str | None:
        cfg = self.account_pools.get(platform)
        if cfg is None:
            return None
        mode = cfg['mode']
        disabled = set(cfg['disabled'])
        if mode == 'pinned' and cfg['selected'] and platform in ('Codex', 'AGY'):
            pinned = self._validate_account_id(platform, cfg['selected'])
            if pinned and pinned not in disabled:
                return pinned
        if mode == 'rotate':
            now = time.monotonic()
            excl = exclude or set()
            bucket = self._account_cooldowns.setdefault(platform, {})
            # Custom rotate honors the route's chosen primary API first when eligible, then falls back to the pool.
            if (
                platform == 'Custom'
                and primary_id
                and primary_id in self.custom_apis
                and primary_id not in disabled
                and primary_id not in excl
                and self._custom_api_supports_model(primary_id, required_model)
            ):
                deadline = bucket.get(primary_id, 0.0)
                if deadline <= now:
                    if deadline:
                        bucket.pop(primary_id, None)
                    return primary_id
            pool = self._effective_account_pool(platform, required_model=required_model)
            if not pool:
                return None
            for acc in pool:
                if acc in excl:
                    continue
                deadline = bucket.get(acc, 0.0)
                if deadline > now:
                    continue
                if deadline:
                    bucket.pop(acc, None)
                return acc
            return None
        if platform == 'AGY':
            return 'default'
        if platform == 'Custom':
            return primary_id or None
        if slot is not None and (slot.platform or '') == 'Codex':
            return slot.profile
        best_profile: str | None = None
        best_activity = -1.0
        for s in self.slots.values():
            if (s.platform or '') == 'Codex' and s.last_activity_at >= best_activity:
                best_activity = s.last_activity_at
                best_profile = s.profile or None
        return best_profile

    def _effective_codex_pool(self) -> list[str]:
        return self._effective_account_pool('Codex')

    def _codex_cooldown_remaining(self) -> dict[str, int]:
        return self._account_cooldown_remaining('Codex')

    def _mark_codex_cooldown(self, profile: str | None) -> str:
        return self._mark_account_cooldown('Codex', profile)

    def _resolve_codex_profile(
        self,
        slot: SessionSlot | None,
        *,
        exclude: set[str] | None = None,
    ) -> str | None:
        return self._resolve_account('Codex', slot, exclude=exclude)

    def _codex_profile_label(self, profile: str | None) -> str:
        if profile is None and self.codex_account_mode == 'rotate':
            return ''
        return locator.codex_account(profile) or '.codex'

    def _account_pools_snapshot(self, slot: SessionSlot | None = None) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for plat in ('Codex', 'AGY', 'Custom'):
            cfg = self.account_pools[plat]
            avail = self._available_accounts(plat)
            active_raw = self._resolve_account(plat, slot)
            if plat == 'Codex':
                active_label = self._codex_profile_label(active_raw)
            else:
                active_label = str(active_raw or '')
            entry: dict = {
                'mode': cfg['mode'],
                'selected': cfg['selected'],
                'pool': self._effective_account_pool(plat),
                'disabled': list(cfg['disabled']),
                'available': avail,
                'active': active_label,
                'last_used': self._account_last_used.get(plat, ''),
                'cooldowns': self._account_cooldown_remaining(plat),
            }
            if plat == 'Codex':
                entry['account_info'] = {
                    acc: {k: info[k] for k in ('name', 'plan', 'plan_label', 'label')}
                    for acc in avail
                    for info in (locator.codex_account_info(acc),)
                }
            out[plat] = entry
        return out

    def _codex_account_snapshot(self, slot: SessionSlot | None = None) -> dict:
        cdx = self._account_pools_snapshot(slot)['Codex']
        return {
            'mode': cdx['mode'],
            'selected_profile': cdx['selected'],
            'pool': cdx['pool'],
            'disabled_profiles': cdx['disabled'],
            'available': cdx['available'],
            'account_info': cdx['account_info'],
            'active_profile': cdx['active'],
            'last_used_profile': cdx['last_used'],
            'cooldowns': cdx['cooldowns'],
        }

    async def _reset_channel(self, provider: str, codex_profile: str | None = None, agy_profile: str | None = None) -> None:
        if provider == 'Codex':
            await self._reset_codex_channel(codex_profile)
        elif provider == 'AGY':
            eff = locator.agy_account(agy_profile) or 'default'
            ch = self.agy_channels.get(eff)
            if ch is not None and hasattr(ch, 'reset'):
                try:
                    await ch.reset()
                except Exception:
                    pass
        elif self._is_custom_provider(provider):
            ch = self.custom_channels.get(self._custom_api_id(provider))
            if ch is not None and hasattr(ch, 'reset'):
                try:
                    await ch.reset()
                except Exception:
                    pass

    async def _reset_codex_channel(self, profile: str | None) -> None:
        ch = self.codex_channels.get(profile)
        if ch is not None and hasattr(ch, 'reset'):
            try:
                await ch.reset()
            except Exception:
                pass
        for sl in self.slots.values():
            if self._resolve_codex_profile(sl) != profile:
                continue
            for tk in sl.route_tracks.values():
                if tk.provider == 'Codex':
                    tk.tid = None
                    tk.turn_id = ''
                    tk.cursor = collector.PacketCursor()
                    tk.surge_cursor = surge_models.TrackCursor()
                    tk.sent_disc_total = 0
            if (sl.platform or '') == 'Codex' and not sl.route_tracks:
                sl.active_tid = None
                sl.active_turn_id = ''
            for tk_ui in list(sl.consult_meta.keys()):
                meta = sl.consult_meta.get(tk_ui)
                if isinstance(meta, tuple) and meta and meta[0] == 'Codex':
                    sl.consult_threads.pop(tk_ui, None)
                    sl.consult_meta.pop(tk_ui, None)
                    sl.consult_cursors.pop(tk_ui, None)

    def _resolve_task_route(self, mode: str, slot: SessionSlot | None = None) -> tuple[str, str | None, str | None]:
        s = slot or self._slot()
        source_platform = s.platform or str(self.session.get('platform') or '')
        bucket = self.task_routes.get(source_platform) if source_platform in PLATFORM_BUCKETS else None
        route_cfg = (bucket or {}).get(mode) or {'provider': 'follow', 'model': 'follow', 'effort': 'follow'}
        prov = route_cfg.get('provider', 'follow')
        model_ov = route_cfg.get('model', 'follow')
        eff_ov = route_cfg.get('effort', 'follow')
        # Backward compat: fall back to legacy per-platform overrides when task route is all follow.
        if prov == 'follow' and model_ov == 'follow' and eff_ov == 'follow':
            if source_platform == 'AGY':
                fam, eff, label = locator.resolve_agy_model_effort(
                    s.model, self.agy_model, self.agy_effort, self._agy_catalog(),
                )
                return 'AGY', (label or fam or s.model), eff
            if source_platform == 'Codex':
                m, eff = locator.resolve_codex_model_effort(
                    s.model, self.codex_model, self.codex_effort, self._codex_catalog(s.profile),
                )
                return 'Codex', m, eff
            return source_platform, s.model, None
        exec_provider = prov if (prov in ('AGY', 'Codex') or self._is_custom_provider(prov)) else source_platform
        if self._is_custom_provider(exec_provider):
            api_id = self._custom_api_id(exec_provider)
            cfg = self.custom_apis.get(api_id)
            models = self._parse_model_list(cfg.get('models')) if cfg else []
            use_model = model_ov if model_ov != 'follow' else (models[0] if models else '')
            return exec_provider, (use_model or None), None
        if exec_provider not in ('AGY', 'Codex'):
            return exec_provider, s.model, None
        if exec_provider == 'AGY':
            cat = self._agy_catalog()
            base_model = s.model if source_platform == 'AGY' else (str(cat[0]['id']) if cat else '')
            eff_model_ov = model_ov
            if eff_model_ov == 'follow' and source_platform != 'AGY' and base_model:
                eff_model_ov = base_model
            fam, eff, label = locator.resolve_agy_model_effort(base_model, eff_model_ov, eff_ov, cat)
            return 'AGY', (label or fam or base_model or None), eff
        cdx_profile = self._resolve_codex_profile(s)
        cat = self._codex_catalog(cdx_profile)
        base_model = s.model if source_platform == 'Codex' else (str(cat[0]['id']) if cat else '')
        eff_model_ov = model_ov
        if eff_model_ov == 'follow' and source_platform != 'Codex' and base_model:
            eff_model_ov = base_model
        m, eff = locator.resolve_codex_model_effort(base_model, eff_model_ov, eff_ov, cat)
        return 'Codex', (m or base_model or None), eff

    def _effective_model_effort(self, slot: SessionSlot | None = None) -> tuple[str | None, str | None]:
        _, m, eff = self._resolve_task_route('realtime', slot)
        return m, eff

    def _invalidate_route_group(self, group: str, source_platform: str | None = None) -> None:
        plat_filter = (source_platform or '').strip().lower()
        for s in self.slots.values():
            if plat_filter and (s.platform or '').lower() != plat_filter:
                continue
            if group == 'consult':
                s.consult_threads.clear()
                s.consult_meta.clear()
                s.consult_cursors.clear()
                continue
            for k in [k for k in s.route_tracks if k[0] == group]:
                s.route_tracks.pop(k, None)
            if group == 'main':
                s.active_tid = None
                s.active_turn_id = None
                s.turn_turns = 0
                s.turn_bytes = 0
            elif group == 'draft':
                s.draft_tid = None
                s.draft_turn_id = None
                s.draft_turns = 0
                s.draft_bytes = 0

    def _invalidate_platform_threads(self, platform: str) -> None:
        plat = platform.lower()
        for s in self.slots.values():
            for k in [k for k in s.route_tracks if k[1].lower() == plat]:
                s.route_tracks.pop(k, None)
            if (s.platform or '').lower() == plat:
                s.active_tid = None
                s.active_turn_id = None
                s.turn_turns = 0
                s.turn_bytes = 0
                s.draft_tid = None
                s.draft_turn_id = None
                s.draft_turns = 0
                s.draft_bytes = 0
                s.consult_threads.clear()
                s.consult_meta.clear()
                s.consult_cursors.clear()

    def _is_remote_mirror_active(self) -> bool:
        return (
            not self.session.get('bound')
            and isinstance(self._mirror_view, dict)
            and self._mirror_view.get('state') == 'matched'
            and isinstance(self._mirror_view.get('session'), dict)
        )

    def _active_opinions(self, cid: str) -> list[dict]:
        if self._is_remote_mirror_active():
            sess = self._mirror_view.get('session') or {}
            return list(sess.get('opinions') or [])
        return self.store.list_sorted(cid)

    def _on_mirror_event(self, ev: dict) -> None:
        with self._mirror_lock:
            self._mirror_pending.append(dict(ev))

    def _ensure_mirror_client(self) -> remote_mirror.RemoteMirrorClient | None:
        if not self._mirror_enabled:
            return None
        if self._mirror_client is None:
            self._mirror_client = remote_mirror.RemoteMirrorClient(self._on_mirror_event)
        return self._mirror_client

    def close_mirror(self) -> None:
        cli = self._mirror_client
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass

    def _export_mirror_live(self) -> None:
        """Atomically export active local slot states to local-only mirror-live.json (never touches cloud sync)."""
        if not self._mirror_data_dir:
            return
        sessions_out: dict[str, dict] = {}
        for sid, s in list(self.slots.items()):
            if not sid or not s.title:
                continue
            sessions_out[sid] = {
                'id': sid,
                'platform': s.platform or '',
                'title': s.title,
                'focus_label': s.focus_label or '',
                'thinking': s.active_ops > 0,
                'turn_id': s.tail.turn_id or '',
                'last_event': s.last_event or '',
                'opinions': self.store.list_sorted(sid),
                'updated_at': round(time.time(), 3),
            }
        sig_payload = {
            sid: {k: v for k, v in rec.items() if k != 'updated_at'}
            for sid, rec in sessions_out.items()
        }
        sig_hash = hashlib.sha256(
            json.dumps(sig_payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        ).hexdigest()
        if sig_hash == self._mirror_last_live_hash:
            return
        self._mirror_last_live_hash = sig_hash
        remote_mirror.atomic_write_json(
            remote_mirror.mirror_live_path(self._mirror_data_dir),
            {
                'host': os.environ.get('COMPUTERNAME') or 'LOCAL',
                'updated_at': round(time.time(), 3),
                'sessions': sessions_out,
            },
        )

    def _poll_mirror_watch(self) -> None:
        """Peer-side passive attach: add a remote-viewed local session to background slots without stealing foreground."""
        watch_p = remote_mirror.mirror_watch_path(self._mirror_data_dir)
        try:
            st = watch_p.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        if sig == self._mirror_watch_sig:
            return
        self._mirror_watch_sig = sig
        req = remote_mirror.read_json_safe(watch_p)
        if not req:
            return
        ts = float(req.get('ts') or 0.0)
        if ts > 0 and (time.time() - ts > remote_mirror.WATCH_FRESH_WINDOW_S):
            return
        plat = str(req.get('platform') or 'AGY').strip()
        title = str(req.get('title') or '').strip()
        if plat not in ('AGY', 'Codex') or not title:
            return
        try:
            found = locator.match_live_thread_for_mirror(plat, title)
        except Exception:
            found = None
        if not found:
            return
        sid = str(found.get('id') or '')
        if not sid:
            return
        now = time.monotonic()
        existing = self.slots.get(sid)
        if existing is not None:
            existing.last_activity_at = now
            self._export_mirror_live()
            return
        slot = SessionSlot(
            session_id=sid,
            platform=plat,
            title=str(found.get('title') or title),
            model=found.get('model'),
            cwd=found.get('cwd'),
            profile=found.get('profile'),
            record_path=found.get('path'),
            focus_label='',
            auto_discovered=True,
        )
        self._check_file_stat(slot)
        slot.last_activity_at = now
        if slot.record_path:
            try:
                collector.tail_session(plat, slot.record_path, slot.tail)
            except OSError:
                return
        self.slots[sid] = slot
        self._load_discussions_if_needed(sid, slot)
        slot.main_dirty = True
        self._mark_dirty(slot)
        trace_log.log_event(
            'core', 'binding', 'mirror_bg_attached',
            session_id=sid,
            data={'platform': plat, 'title': slot.title},
        )
        self._export_mirror_live()

    def _drain_mirror_events(self) -> bool:
        with self._mirror_lock:
            if not self._mirror_pending:
                return False
            evs = list(self._mirror_pending)
            self._mirror_pending.clear()
        if self.session.get('bound'):
            return False
        cur_title = str(self.session.get('title') or '').strip()
        cur_plat = str(self.session.get('platform') or '').strip()
        if not cur_title or cur_plat not in ('AGY', 'Codex'):
            return False
        changed = False
        for ev in evs:
            kind = str(ev.get('kind') or '')
            host = str(ev.get('host') or (self._mirror_view or {}).get('host') or '')
            if kind == 'connecting':
                if not self._mirror_view or self._mirror_view.get('state') != 'matched':
                    self._mirror_view = {'state': 'connecting', 'host': host, 'platform': cur_plat, 'query_title': cur_title, 'session': None}
                    changed = True
            elif kind == 'unavailable':
                self._mirror_view = {'state': 'unavailable', 'host': host, 'platform': cur_plat, 'query_title': cur_title, 'session': None, 'reason': str(ev.get('reason') or '')}
                changed = True
            elif kind == 'disconnected':
                if self._mirror_view and self._mirror_view.get('state') != 'unavailable':
                    self._mirror_view = {'state': 'connecting', 'host': host, 'platform': cur_plat, 'query_title': cur_title, 'session': None}
                    changed = True
            elif kind == 'snapshot':
                q_title = str(ev.get('query_title') or '').strip()
                if q_title and q_title != cur_title:
                    continue
                if ev.get('found') and isinstance(ev.get('session'), dict):
                    rsess = dict(ev['session'])
                    self._mirror_view = {
                        'state': 'matched',
                        'host': host,
                        'platform': str(rsess.get('platform') or cur_plat),
                        'query_title': cur_title,
                        'session': rsess,
                    }
                    trace_log.log_event(
                        'core', 'binding', 'mirror_synced',
                        session_id=str(rsess.get('id') or ''),
                        turn_id=str(rsess.get('turn_id') or ''),
                        data={
                            'host': host,
                            'title': str(rsess.get('title') or cur_title),
                            'opinions': len(rsess.get('opinions') or []),
                            'focus': str(rsess.get('focus_label') or '')[:80],
                        },
                    )
                    changed = True
                else:
                    self._mirror_view = {'state': 'not_found', 'host': host, 'platform': cur_plat, 'query_title': cur_title, 'session': None}
                    changed = True
        if changed:
            self.emit(self.snapshot_state())
        return changed

    def snapshot_state(self) -> dict:
        self._export_mirror_live()
        cid = self._conv_id()
        disc = self.discussions.get(cid, {})
        slot = self._slot()
        if self.session.get('bound') and cid != 'unbound':
            self._mark_fg_risks_seen(cid)
        mirror_view = None if self.session.get('bound') else self._mirror_view
        if isinstance(mirror_view, dict) and mirror_view.get('state') == 'matched' and isinstance(mirror_view.get('session'), dict):
            rsess = mirror_view['session']
            rhost = str(mirror_view.get('host') or '对端')
            rfocus = str(rsess.get('focus_label') or '').strip()
            eff_session = {
                'id': str(rsess.get('id') or ''),
                'title': str(rsess.get('title') or self.session.get('title') or ''),
                'platform': str(rsess.get('platform') or self.session.get('platform') or 'AGY'),
                'bound': True,
                'remote': True,
                'remote_host': rhost,
            }
            eff_focus = f'远端镜像 · {rfocus}' if rfocus else f'远端镜像 · {rhost} 正在观察'
            eff_thinking = bool(rsess.get('thinking'))
            opinions = list(rsess.get('opinions') or [])
            eff_turn_id = str(rsess.get('turn_id') or '')
            eff_last_event = str(rsess.get('last_event') or '')
            eff_discussions: list[dict] = []
        else:
            eff_session = self.session
            eff_thinking = slot.active_ops > 0
            opinions = self.store.list_sorted(cid)
            eff_turn_id = slot.tail.turn_id if self.session.get('bound') else ''
            eff_last_event = slot.last_event
            eff_discussions = [{'thread_id': k, 'messages': v} for k, v in disc.items()]
            eff_focus = slot.focus_label
            if isinstance(mirror_view, dict):
                mstate = mirror_view.get('state')
                mhost = str(mirror_view.get('host') or '对端')
                if mstate == 'connecting':
                    eff_focus = f'远端镜像 · 正在连接 {mhost}…'
                elif mstate == 'not_found':
                    eff_focus = f'远端镜像 · {mhost} 暂未找到该会话'
                elif mstate == 'unavailable':
                    eff_focus = '非本机会话（对端离线或未启 UU 远程）'
        primary_sug = next((o.get('suggested_append', '') for o in opinions if o.get('can_adopt') and o.get('suggested_append')), '')
        bg_risks = self._collect_background_risks(cid)
        bg_risk = bool(bg_risks)
        self._last_emitted_bg_risk = bg_risk
        self._last_emitted_bg_sig = self._background_risk_sig(cid)
        eff_model, eff_effort = self._effective_model_effort(slot)
        effective_routes = {}
        for m in TASK_ROUTE_MODES:
            ep, em, ee = self._resolve_task_route(m, slot)
            effective_routes[m] = {'provider': ep, 'model': em or '', 'effort': ee or 'follow'}
        return {
            'type': 'state',
            'session': eff_session,
            'status': {
                'paused': self.paused,
                'quiet': self.quiet,
                'focus_label': eff_focus,
                'thinking': eff_thinking,
                'editor_has_text': bool(slot.last_editor_text.strip()),
                'ghost_eligible': bool(primary_sug) and _is_ghost_eligible(slot.last_editor_text, self._ime_composing, primary_sug),
                'background_risk': bg_risk,
                'background_risks': bg_risks,
                'ime_composing': self._ime_composing,
                'mention_active': slot.mention_active,
                'current_turn_id': eff_turn_id,
                'model_config': {
                    'task_routes': {
                        p: {m: dict(self.task_routes[p][m]) for m in TASK_ROUTE_MODES}
                        for p in PLATFORM_BUCKETS
                    },
                    'effective_routes': effective_routes,
                    'custom_apis': self._public_custom_apis(),
                    'agy_model': self.agy_model,
                    'agy_effort': self.agy_effort,
                    'codex_model': self.codex_model,
                    'codex_effort': self.codex_effort,
                    'codex_account': self._codex_account_snapshot(slot),
                    'account_pools': self._account_pools_snapshot(slot),
                    'effective_model': eff_model or '',
                    'effective_effort': eff_effort or 'follow',
                },
                'model_catalog': {
                    'AGY': self._agy_catalog(),
                    'Codex': self._codex_catalog(slot.profile),
                    'Custom': self._custom_catalog(),
                },
            },
            'last_event': eff_last_event,
            'opinions': opinions,
            'discussions': eff_discussions,
        }

    def should_rotate_thread(self, turn_id: str, slot: SessionSlot | None = None, provider: str | None = None) -> bool:
        s = slot or self._slot()
        limit = _max_delta_turns(provider)
        return s.active_tid is None or s.turn_turns >= limit or s.turn_bytes >= MAX_THREAD_BYTES

    def handle_control(self, msg: dict) -> None:
        cid = self._conv_id()
        slot = self._slot()
        plat = slot.platform or str(self.session.get('platform') or '')
        if 'paused' in msg:
            self.paused = bool(msg['paused'])
        if 'quiet' in msg:
            prev_quiet = self.quiet
            self.quiet = bool(msg['quiet'])
            if self.quiet and not prev_quiet:
                nudge_hook.clear_session_nudges(cid, nudge_dir=self.nudge_dir, platform=plat)
                trace_log.log_event('core', 'nudge', 'nudge_cleared', session_id=cid, data={'reason': 'quiet', 'platform': plat})
        agy_changed = False
        codex_changed = False
        if 'agy_model' in msg:
            nv = locator._normalize_override(msg.get('agy_model'))
            if nv != self.agy_model:
                self.agy_model = nv
                agy_changed = True
        if 'agy_effort' in msg:
            nv = locator._normalize_override(msg.get('agy_effort')).lower()
            if nv != 'follow' and nv not in locator.VALID_EFFORTS:
                nv = 'follow'
            if nv != self.agy_effort:
                self.agy_effort = nv
                agy_changed = True
        if 'codex_model' in msg:
            nv = locator._normalize_override(msg.get('codex_model'))
            if nv != self.codex_model:
                self.codex_model = nv
                codex_changed = True
        if 'codex_effort' in msg:
            nv = locator._normalize_override(msg.get('codex_effort')).lower()
            if nv != 'follow' and nv not in locator.VALID_EFFORTS:
                nv = 'follow'
            if nv != self.codex_effort:
                self.codex_effort = nv
                codex_changed = True
        if agy_changed:
            self._invalidate_platform_threads('AGY')
        if codex_changed:
            self._invalidate_platform_threads('Codex')
        codex_account_changed = False
        if 'codex_account_mode' in msg:
            nm = str(msg.get('codex_account_mode') or 'follow').strip().lower()
            if nm not in ('follow', 'pinned', 'rotate'):
                nm = 'follow'
            if nm != self.codex_account_mode:
                self.codex_account_mode = nm
                codex_account_changed = True
        if 'codex_selected_profile' in msg:
            raw_sel = str(msg.get('codex_selected_profile') or '').strip()
            norm_sel = (locator.codex_account(raw_sel) or '') if raw_sel else ''
            if norm_sel != self.codex_selected_profile:
                self.codex_selected_profile = norm_sel
                codex_account_changed = True
        if 'codex_pool' in msg:
            raw_pool = msg.get('codex_pool')
            if raw_pool is None:
                new_pool: list[str] | None = None
            elif isinstance(raw_pool, list):
                new_pool = []
                seen_p: set[str] = set()
                for raw_p in raw_pool:
                    acc = locator.codex_account(str(raw_p or '').strip())
                    if acc and acc not in seen_p:
                        seen_p.add(acc)
                        new_pool.append(acc)
            else:
                new_pool = self.codex_pool
            if new_pool != self.codex_pool:
                self.codex_pool = new_pool
                codex_account_changed = True
        if 'codex_disabled_profiles' in msg:
            raw_dis = msg.get('codex_disabled_profiles')
            if raw_dis is None:
                new_dis: list[str] = []
            elif isinstance(raw_dis, list):
                new_dis = []
                seen_d: set[str] = set()
                for raw_d in raw_dis:
                    acc = locator.codex_account(str(raw_d or '').strip())
                    if acc and acc not in seen_d:
                        seen_d.add(acc)
                        new_dis.append(acc)
            else:
                new_dis = self.codex_disabled_profiles
            if new_dis != self.codex_disabled_profiles:
                self.codex_disabled_profiles = new_dis
                codex_account_changed = True
        cleared_cooldown = False
        if msg.get('clear_codex_cooldown'):
            if self._clear_account_cooldown('Codex'):
                cleared_cooldown = True
        if 'clear_account_cooldown' in msg and msg.get('clear_account_cooldown'):
            raw_cc = msg.get('clear_account_cooldown')
            cc_target = 'all' if raw_cc is True else str(raw_cc).strip()
            if self._clear_account_cooldown(cc_target):
                cleared_cooldown = True
        account_pools_changed: list[str] = []
        if isinstance(msg.get('account_pools'), dict):
            for plat in ('Codex', 'AGY', 'Custom'):
                raw_cfg = msg['account_pools'].get(plat)
                if not isinstance(raw_cfg, dict):
                    continue
                cfg = self.account_pools[plat]
                changed = False
                if 'mode' in raw_cfg:
                    nm = str(raw_cfg.get('mode') or 'follow').strip().lower()
                    if nm not in ('follow', 'pinned', 'rotate'):
                        nm = 'follow'
                    if plat == 'Custom' and nm == 'pinned':
                        nm = 'follow'
                    if nm != cfg['mode']:
                        cfg['mode'] = nm
                        changed = True
                if 'selected' in raw_cfg:
                    raw_sel = str(raw_cfg.get('selected') or '').strip()
                    norm_sel = (self._validate_account_id(plat, raw_sel) or '') if raw_sel else ''
                    if norm_sel != cfg['selected']:
                        cfg['selected'] = norm_sel
                        changed = True
                if 'pool' in raw_cfg:
                    rp = raw_cfg.get('pool')
                    if rp is None:
                        np_list: list[str] | None = None
                    elif isinstance(rp, list):
                        np_list = []
                        seen_np: set[str] = set()
                        for item_p in rp:
                            val = str(item_p or '').strip()
                            if plat == 'Custom':
                                if val and val not in seen_np:
                                    seen_np.add(val)
                                    np_list.append(val)
                            else:
                                acc = self._validate_account_id(plat, val)
                                if acc and acc not in seen_np:
                                    seen_np.add(acc)
                                    np_list.append(acc)
                    else:
                        np_list = cfg['pool']
                    if np_list != cfg['pool']:
                        cfg['pool'] = np_list
                        changed = True
                if 'disabled' in raw_cfg:
                    rd = raw_cfg.get('disabled')
                    if rd is None:
                        nd_list: list[str] = []
                    elif isinstance(rd, list):
                        nd_list = []
                        seen_nd: set[str] = set()
                        for item_d in rd:
                            val = str(item_d or '').strip()
                            if plat == 'Custom':
                                if val and val not in seen_nd:
                                    seen_nd.add(val)
                                    nd_list.append(val)
                            else:
                                acc = self._validate_account_id(plat, val)
                                if acc and acc not in seen_nd:
                                    seen_nd.add(acc)
                                    nd_list.append(acc)
                    else:
                        nd_list = cfg['disabled']
                    if nd_list != cfg['disabled']:
                        cfg['disabled'] = nd_list
                        changed = True
                if changed:
                    account_pools_changed.append(plat)
                    if plat in ('Codex', 'AGY'):
                        self._invalidate_platform_threads(plat)
        if codex_account_changed and 'Codex' not in account_pools_changed:
            self._invalidate_platform_threads('Codex')
        custom_apis_changed: list[str] = []
        if isinstance(msg.get('custom_apis'), list):
            new_apis: dict[str, dict] = {}
            for item in msg['custom_apis']:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get('id') or '').strip()
                if not aid:
                    continue
                models_raw = item.get('models')
                if isinstance(models_raw, list):
                    models_str = ', '.join(self._parse_model_list(models_raw))
                else:
                    models_str = ', '.join(self._parse_model_list(models_raw))
                new_apis[aid] = {
                    'id': aid,
                    'name': str(item.get('name') or aid).strip() or aid,
                    'base_url': str(item.get('base_url') or '').strip().rstrip('/'),
                    'api_key': str(item.get('api_key') or '').strip(),
                    'models': models_str,
                }
            all_ids = set(self.custom_apis.keys()) | set(new_apis.keys())
            for aid in sorted(all_ids):
                old_c = self.custom_apis.get(aid)
                new_c = new_apis.get(aid)
                if old_c is None or new_c is None or (
                    old_c.get('base_url') != new_c.get('base_url')
                    or old_c.get('api_key') != new_c.get('api_key')
                ):
                    if aid in self.custom_channels:
                        old_ch = self.custom_channels.pop(aid)
                        try:
                            asyncio.get_running_loop().create_task(old_ch.close())
                        except RuntimeError:
                            pass
                    if old_c is not None:
                        custom_apis_changed.append(aid)
                        prov_key = f'Custom:{aid}'.lower()
                        for s in self.slots.values():
                            for k in [k for k in s.route_tracks if k[1].lower() == prov_key]:
                                s.route_tracks.pop(k, None)
                            for tk in [tk for tk, meta in s.consult_meta.items() if meta and meta[0].lower() == prov_key]:
                                s.consult_threads.pop(tk, None)
                                s.consult_meta.pop(tk, None)
                                s.consult_cursors.pop(tk, None)
            self.custom_apis = new_apis
        route_groups_reset: list[str] = []
        if isinstance(msg.get('task_routes'), dict):
            incoming = msg['task_routes']
            changed_targets: set[tuple[str, str]] = set()
            # Two-level platform-bucketed format: {AGY: {realtime, ...}, Codex: {realtime, ...}}
            bucket_items = [
                (p, incoming[k])
                for k in incoming
                for p in (self._normalize_provider(k),)
                if p in PLATFORM_BUCKETS and isinstance(incoming[k], dict)
            ]
            if bucket_items:
                for bucket_plat, bucket_map in bucket_items:
                    for mode in TASK_ROUTE_MODES:
                        if mode not in bucket_map:
                            continue
                        old_cfg = self.task_routes[bucket_plat][mode]
                        new_cfg = self._normalize_task_route(bucket_map[mode], slot)
                        if new_cfg != old_cfg:
                            target_changed = (new_cfg['provider'], new_cfg['model']) != (old_cfg['provider'], old_cfg['model'])
                            self.task_routes[bucket_plat][mode] = new_cfg
                            if target_changed:
                                grp = 'main' if mode in ('realtime', 'handin') else mode
                                changed_targets.add((bucket_plat, grp))
            else:
                # Backward compat: legacy flat {realtime, handin, draft, consult} format
                active_plat = self._normalize_provider(plat)
                for mode in TASK_ROUTE_MODES:
                    if mode not in incoming:
                        continue
                    new_cfg = self._normalize_task_route(incoming[mode], slot)
                    if new_cfg['provider'] in PLATFORM_BUCKETS:
                        target_plats = (new_cfg['provider'],)
                    elif active_plat in PLATFORM_BUCKETS:
                        target_plats = (active_plat,)
                    else:
                        target_plats = PLATFORM_BUCKETS
                    for bucket_plat in target_plats:
                        old_cfg = self.task_routes[bucket_plat][mode]
                        if new_cfg != old_cfg:
                            target_changed = (new_cfg['provider'], new_cfg['model']) != (old_cfg['provider'], old_cfg['model'])
                            self.task_routes[bucket_plat][mode] = dict(new_cfg)
                            if target_changed:
                                grp = 'main' if mode in ('realtime', 'handin') else mode
                                changed_targets.add((bucket_plat, grp))
            route_groups_reset = sorted(f'{bp}:{grp}' for bp, grp in changed_targets)
            for bp, grp in changed_targets:
                self._invalidate_route_group(grp, source_platform=bp)
        dismiss_oid = msg.get('dismiss_opinion_id')
        if dismiss_oid:
            if self.store.dismiss(cid, dismiss_oid):
                for ck in [k for k in self._nudge_cooldown if k[0] == cid and k[2] == dismiss_oid]:
                    self._nudge_cooldown.pop(ck, None)
                removed = nudge_hook.remove_nudge(cid, dismiss_oid, nudge_dir=self.nudge_dir, platform=plat)
                trace_log.log_event('core', 'nudge', 'nudge_cleared', session_id=cid, opinion_id=str(dismiss_oid), data={'reason': 'dismiss', 'removed_from_queue': removed, 'platform': plat})
                slot.last_event = {
                    'kind': 'dismissed', 'opinion_id': dismiss_oid, 'reason': 'user_dismissed', 'ts': time.time(),
                }
        clear_disc = bool(msg.get('clear_discussions'))
        req_id = str(msg.get('request_id') or '').strip()
        if clear_disc:
            req_sid = str(msg.get('session_id') or '').strip()
            bound_cid = cid if (self.session.get('bound') and cid and cid != 'unbound') else ''
            def _clear_rcpt(sid_val: str, ok_val: bool, msg_txt: str, reason_val: str = '') -> dict:
                r: dict = {
                    'type': 'receipt', 'session_id': sid_val, 'receipt_id': '', 'opinion_id': '',
                    'action': 'clear_discussions', 'ok': ok_val, 'can_undo': False,
                    'message': msg_txt,
                }
                if reason_val:
                    r['reason'] = reason_val
                if req_id:
                    r['request_id'] = req_id
                return r
            if self._is_remote_mirror_active():
                self.emit(_clear_rcpt(req_sid, False, '当前为远端只读镜像，暂不支持清空讨论', 'remote_mirror'))
            elif not bound_cid:
                self.emit(_clear_rcpt(req_sid, False, '当前未绑定会话，无法清空讨论', 'unbound'))
            elif req_sid and req_sid != bound_cid:
                self.emit(_clear_rcpt(req_sid, False, '目标会话已不是当前绑定会话，未执行清空', 'session_mismatch'))
            else:
                target_slot = self.slots.get(bound_cid) or slot
                if target_slot.ask_inflight > 0:
                    self.emit(_clear_rcpt(bound_cid, False, '另想正在生成回复，请完成后再清空本会话讨论', 'ask_in_progress'))
                else:
                    ok, err, _ = self.clear_session_discussions(bound_cid)
                    if not ok:
                        self.emit(_clear_rcpt(bound_cid, False, f'清空本地讨论存档失败：{err}', 'delete_failed'))
                    else:
                        self.emit(_clear_rcpt(bound_cid, True, '已清空本会话讨论'))
        trace_log.log_event(
            'core', 'lifecycle', 'control_changed',
            session_id=cid,
            data={
                'paused': self.paused, 'quiet': self.quiet,
                'dismiss_opinion_id': str(dismiss_oid or ''),
                'clear_discussions': clear_disc,
                'request_id': req_id,
                'agy_model': self.agy_model, 'agy_effort': self.agy_effort,
                'codex_model': self.codex_model, 'codex_effort': self.codex_effort,
                'codex_account_mode': self.codex_account_mode,
                'codex_selected_profile': self.codex_selected_profile,
                'codex_pool': (list(self.codex_pool) if self.codex_pool is not None else None),
                'codex_disabled_profiles': list(self.codex_disabled_profiles),
                'codex_account_changed': codex_account_changed,
                'account_pools_changed': account_pools_changed,
                'cleared_codex_cooldown': cleared_cooldown,
                'agy_threads_reset': agy_changed, 'codex_threads_reset': codex_changed,
                'task_routes': {
                    p: {m: dict(self.task_routes[p][m]) for m in TASK_ROUTE_MODES}
                    for p in PLATFORM_BUCKETS
                },
                'custom_apis': self._public_custom_apis(),
                'custom_apis_reset': custom_apis_changed,
                'route_groups_reset': route_groups_reset,
            },
        )
        self.emit(self.snapshot_state())

    def handle_adopt(self, msg: dict) -> None:
        oid = str(msg.get('opinion_id') or '')
        raw_mode = str(msg.get('mode') or 'append')
        # Opinions never mutate or replace the user's original input; always force newline-separated append.
        mode = 'append'
        expected_text = msg.get('expected_text')
        expected_rev = msg.get('expected_revision')
        client_req_id = str(msg.get('client_req_id') or '').strip()
        origin_click = msg.get('origin_click') if isinstance(msg.get('origin_click'), dict) else None
        cid = (
            str((self._mirror_view.get('session') or {}).get('id') or '')
            if self._is_remote_mirror_active()
            else self._conv_id()
        )
        slot = self._slot()
        if cid and cid in self.slots:
            slot.last_activity_at = time.monotonic()
        trace_log.log_event(
            'core', 'adopt', 'adopt_received',
            session_id=cid, opinion_id=oid,
            data={
                'mode': mode, 'raw_mode': raw_mode,
                'has_expected_text': expected_text is not None,
                'has_expected_revision': expected_rev is not None,
                'client_req_id': client_req_id,
            },
        )
        rec = next((x for x in self._active_opinions(cid) if x['opinion_id'] == oid), None)
        phrasing = str((rec or {}).get('draft_phrasing') or (rec or {}).get('suggested_append') or '')
        if not rec or not phrasing:
            trace_log.log_event('core', 'adopt', 'adopt_rejected', session_id=cid, opinion_id=oid, data={'reason': 'missing_or_empty', 'mode': mode, 'client_req_id': client_req_id})
            fail_r: dict = {
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': oid,
                'action': 'adopt', 'ok': False, 'can_undo': False, 'source': 'opinion',
                'message': '该建议已更新或已失效，请重新查看',
            }
            if expected_rev is not None and str(expected_rev) != '':
                fail_r['revision'] = str(expected_rev)
            if client_req_id:
                fail_r['client_req_id'] = client_req_id
            self.emit(fail_r)
            return
        cur_rev = str(rec.get('revision') or '')
        if (expected_rev is not None and str(expected_rev) != '' and cur_rev != str(expected_rev)) or (
            expected_text is not None and str(expected_text) != ''
            and phrasing.replace('\r\n', '\n').strip() != str(expected_text).replace('\r\n', '\n').strip()
        ):
            trace_log.log_event('core', 'adopt', 'adopt_rejected', session_id=cid, opinion_id=oid, data={'reason': 'stale_opinion', 'mode': mode, 'client_req_id': client_req_id})
            stale_r: dict = {
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': oid,
                'action': 'adopt', 'ok': False, 'can_undo': False, 'source': 'opinion',
                'reason': 'stale_opinion', 'revision': cur_rev,
                'message': '该建议刚刚更新，请核对最新内容后再采纳',
            }
            if client_req_id:
                stale_r['client_req_id'] = client_req_id
            self.emit(stale_r)
            self.emit(self.snapshot_state())
            return
        rid = uuid.uuid4().hex[:12]
        self.receipts[rid] = oid
        nudge_hook.remove_nudge(cid, oid, nudge_dir=self.nudge_dir, platform=slot.platform)
        trace_log.log_event('core', 'adopt', 'adopt_dispatched', session_id=cid, opinion_id=oid, data={'receipt_id': rid, 'mode': mode, 'source': 'opinion', 'text_len': len(phrasing), 'client_req_id': client_req_id})
        exec_msg: dict = {
            'type': 'exec_adopt', 'session_id': cid, 'receipt_id': rid,
            'opinion_id': oid, 'revision': cur_rev, 'text': phrasing, 'mode': mode, 'source': 'opinion',
        }
        if client_req_id:
            exec_msg['client_req_id'] = client_req_id
        if origin_click is not None:
            exec_msg['origin_click'] = origin_click
        self.emit(exec_msg)

    def handle_complete_accept(self, msg: dict) -> None:
        cid = self._conv_id()
        trace_log.log_event('core', 'completion', 'complete_accept_removed', session_id=cid)
        self.emit({
            'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
            'action': 'adopt', 'ok': False, 'can_undo': False, 'source': 'completion',
            'reason': 'completion_removed', 'message': '自动补写已下线',
        })

    def handle_review_draft(self, msg: dict) -> None:
        cid = self._conv_id()
        slot = self._slot()
        if self._is_remote_mirror_active():
            self.emit({
                'type': 'receipt', 'session_id': str((self._mirror_view.get('session') or {}).get('id') or ''),
                'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': False, 'can_undo': False,
                'reason': 'remote_mirror', 'message': '当前为远端只读镜像，暂不支持本地审草稿',
            })
            return
        if not self.session.get('bound') or cid == 'unbound':
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': False, 'can_undo': False,
                'reason': 'unbound', 'message': '请先切到 Codex 或 AGY 对话后再审阅草稿',
            })
            return
        if self.paused:
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': False, 'can_undo': False,
                'reason': 'paused', 'message': '另想当前已暂停，恢复后再审阅草稿',
            })
            return
        if slot.mention_active:
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': False, 'can_undo': False,
                'reason': 'mention_active', 'message': '当前正在直接向另想提问，无需再审草稿',
            })
            return
        draft = slot.last_editor_text
        if not draft.strip():
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': False, 'can_undo': False,
                'reason': 'empty_draft', 'message': '当前输入框为空，暂无草稿可审阅',
            })
            return
        slot.last_activity_at = time.monotonic()
        trace_log.log_event(
            'core', 'observe', 'review_draft_triggered',
            session_id=cid, turn_id=slot.tail.turn_id,
            data={'draft_len': len(draft), 'queued': slot.obs_running},
        )
        if slot.obs_running:
            slot.editor_dirty = True
            slot.obs_dirty = True
            slot.dirty_since = 0.0
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': True, 'can_undo': False,
                'reason': 'queued', 'message': '已排队，当前核对完成后立刻审阅草稿',
            })
            return
        slot.editor_dirty = False
        slot.obs_dirty = False
        slot.dirty_since = 0.0
        self._spawn_observe(draft, slot=slot, origin='draft')
        self.emit({
            'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
            'action': 'review_draft', 'ok': True, 'can_undo': False,
            'reason': 'started', 'message': '正在审阅当前草稿',
        })

    def handle_undo(self, msg: dict) -> None:
        rid = str(msg.get('receipt_id') or '')
        fallback_oid = str(msg.get('opinion_id') or '')
        cid = self._conv_id()
        trace_log.log_event('core', 'adopt', 'undo_received', session_id=cid, opinion_id=fallback_oid, data={'receipt_id': rid})
        if not rid:
            trace_log.log_event('core', 'adopt', 'undo_rejected', session_id=cid, opinion_id=fallback_oid, data={'reason': 'missing_receipt_id'})
            self.emit({
                'type': 'receipt', 'receipt_id': '', 'opinion_id': fallback_oid,
                'action': 'undo', 'ok': False, 'can_undo': False,
                'message': '缺少撤回标识',
            })
            return
        oid = self.receipts.get(rid) or fallback_oid
        trace_log.log_event('core', 'adopt', 'undo_dispatched', session_id=cid, opinion_id=oid, data={'receipt_id': rid})
        self.emit({'type': 'exec_undo', 'receipt_id': rid, 'opinion_id': oid})

    def maybe_nudge(self, conv_id: str, turn_id: str, rec: dict, should_nudge: bool, main_active: bool,
                    *, skip_reason: str = '', trace_id: str = '', origin: str = 'main', platform: str = '',
                    enqueued_tool_count: int | None = None, observe_elapsed_ms: float | None = None,
                    tools_advanced_during_observe: int | None = None) -> bool:
        oid = str((rec or {}).get('opinion_id') or '')
        rev = str((rec or {}).get('revision') or '')
        level = 'hard' if (rec or {}).get('priority') == 'risk' else 'soft'
        summary = str((rec or {}).get('summary') or '')
        evidence = str((rec or {}).get('body') or '')[:600]
        if self.quiet:
            trace_log.log_event(
                'core', 'nudge', 'nudge_decision',
                session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
                data={'result': 'skipped_quiet', 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence, 'evicted': []},
            )
            return False
        if not main_active or not rec:
            trace_log.log_event(
                'core', 'nudge', 'nudge_decision',
                session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
                data={'result': skip_reason or 'skipped_not_in_progress', 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence, 'evicted': []},
            )
            return False
        cur_fp = nudge_hook._item_fp(oid, level, summary, evidence)
        cd_key = (conv_id, turn_id, oid)
        prev_cd = self._nudge_cooldown.get(cd_key)
        now_cd = time.monotonic()
        if (
            prev_cd is not None
            and prev_cd[2] != cur_fp
            and (now_cd - prev_cd[0]) < NUDGE_COOLDOWN_S
            and not (prev_cd[1] == 'soft' and level == 'hard')
        ):
            trace_log.log_event(
                'core', 'nudge', 'nudge_decision',
                session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
                data={
                    'result': 'skipped_cooldown', 'origin': origin, 'level': level,
                    'summary': summary, 'evidence': evidence, 'evicted': [],
                    'cooldown_elapsed_s': round(now_cd - prev_cd[0], 2),
                },
            )
            return False
        res = nudge_hook.write_nudge_detailed(
            conv_id, turn_id, oid, summary, evidence,
            nudge_dir=self.nudge_dir, level=level,
            revision=rev, platform=platform,
            enqueued_tool_count=enqueued_tool_count,
            observe_elapsed_ms=observe_elapsed_ms,
        )
        if res['ok'] and res['result'] in ('enqueued', 'updated_in_queue'):
            self._nudge_cooldown[cd_key] = (now_cd, level, res['fp'])
            if len(self._nudge_cooldown) > 256:
                oldest_key = min(self._nudge_cooldown, key=lambda k: self._nudge_cooldown[k][0])
                self._nudge_cooldown.pop(oldest_key, None)
        evicted_items = list(res.get('evicted_items') or ())
        status_changed = False
        for ei in evicted_items:
            e_oid = str(ei.get('opinion_id') or '')
            e_rev = str(ei.get('revision') or '')
            e_tid = str(ei.get('turn_id') or turn_id)
            if e_oid and e_rev and self.store.apply_nudge_status(conv_id, e_oid, e_rev, 'evicted', turn_id=e_tid):
                status_changed = True
                trace_log.log_event(
                    'core', 'nudge', 'nudge_status_updated',
                    session_id=conv_id, turn_id=e_tid, opinion_id=e_oid,
                    data={'revision': e_rev, 'phase': 'evicted', 'platform': platform},
                )
            if e_oid:
                trace_log.log_event(
                    'core', 'nudge', 'nudge_outcome',
                    session_id=conv_id, turn_id=e_tid, opinion_id=e_oid, trace_id=trace_id,
                    data={'outcome': 'never_delivered', 'reason': 'evicted', 'revision': e_rev, 'platform': platform},
                )
        if status_changed and self._is_fg(conv_id):
            self.emit(self.snapshot_state())
        ev_data = {
            'result': res['result'], 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence,
            'evicted': res['evicted'], 'queue_size': res['queue_size'], 'fp': res['fp'],
        }
        if enqueued_tool_count is not None:
            ev_data['enqueued_tool_count'] = int(enqueued_tool_count)
        if observe_elapsed_ms is not None:
            ev_data['observe_elapsed_ms'] = round(float(observe_elapsed_ms), 1)
        if tools_advanced_during_observe is not None:
            ev_data['tools_advanced_during_observe'] = int(tools_advanced_during_observe)
        trace_log.log_event(
            'core', 'nudge', 'nudge_decision',
            session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
            data=ev_data,
        )
        return bool(res['ok'])

    def _poll_nudge_receipts(self, slot: SessionSlot, *, prefetched_files: list[Path] | None = None) -> bool:
        cid = slot.session_id
        if not cid:
            return False
        receipts = nudge_hook.drain_nudge_receipts(cid, nudge_dir=self.nudge_dir, platform=slot.platform, prefetched_files=prefetched_files)
        if not receipts:
            return False
        changed = False
        cur_tc = len(slot.tail.tool_events)
        for it in receipts:
            item_plat = str(it.get('platform') or '')
            if slot.platform and item_plat and item_plat.lower() != slot.platform.lower():
                continue
            oid = str(it.get('opinion_id') or '')
            rev = str(it.get('revision') or '')
            phase = str(it.get('phase') or '')
            tid = str(it.get('turn_id') or '')
            if self.store.apply_nudge_status(cid, oid, rev, phase, turn_id=tid):
                changed = True
                rcpt_data: dict = {'revision': rev, 'phase': phase, 'platform': item_plat}
                if it.get('queue_wait_ms') is not None:
                    rcpt_data['queue_wait_ms'] = it['queue_wait_ms']
                if it.get('enqueued_tool_count') is not None:
                    try:
                        rcpt_data['tools_advanced_since_enqueue'] = max(0, cur_tc - int(it['enqueued_tool_count']))
                    except (TypeError, ValueError):
                        pass
                if phase == 'sent' and oid:
                    slot.sent_nudge_meta.pop(oid, None)
                    slot.sent_nudge_meta[oid] = {
                        'sent_at': float(it.get('sent_at') or time.time()),
                        'tool_count_at_sent': cur_tc,
                        'level': str(it.get('level') or ''),
                        'revision': rev,
                        'turn_id': tid,
                        'received': False,
                    }
                    if len(slot.sent_nudge_meta) > 64:
                        slot.sent_nudge_meta.pop(next(iter(slot.sent_nudge_meta)), None)
                elif phase in ('expired', 'dropped') and oid:
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=tid, opinion_id=oid,
                        data={'outcome': 'never_delivered', 'reason': str(it.get('reason') or phase), 'phase': phase, 'revision': rev, 'platform': item_plat},
                    )
                trace_log.log_event(
                    'core', 'nudge', 'nudge_status_updated',
                    session_id=cid, turn_id=tid, opinion_id=oid,
                    data=rcpt_data,
                )
        if changed:
            slot.last_activity_at = time.monotonic()
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
        return changed

    def _sync_nudge_progress(self, slot: SessionSlot) -> bool:
        """Advance nudge_status to 'received' ONLY when a native receipt row confirms the opinion_id."""
        cid = slot.session_id
        if not cid or not slot.sent_nudge_meta:
            return False
        platform = slot.platform or self.session.get('platform', '')
        if platform != 'AGY' or not slot.record_path:
            return False
        unreceived = {oid: meta for oid, meta in slot.sent_nudge_meta.items() if not meta.get('received')}
        if not unreceived:
            return False
        snap = self._load_native_snapshot(slot, cid, platform)
        if snap is None:
            return False
        confirmed_ids: set[str] = set()
        for ev in snap.events:
            if ev.kind == '回执' and ev.detail.startswith('ids='):
                for tok in ev.detail[4:].split(','):
                    t = tok.strip()
                    if t:
                        confirmed_ids.add(t)
        if not confirmed_ids:
            return False
        changed = False
        for oid, meta in unreceived.items():
            if oid not in confirmed_ids:
                continue
            rev = str(meta.get('revision') or '')
            tid = str(meta.get('turn_id') or '')
            meta['received'] = True
            if rev and self.store.apply_nudge_status(cid, oid, rev, 'received', turn_id=tid):
                changed = True
                trace_log.log_event(
                    'core', 'nudge', 'nudge_status_updated',
                    session_id=cid, turn_id=tid, opinion_id=oid,
                    data={'revision': rev, 'phase': 'received', 'platform': platform},
                )
        if changed:
            slot.last_activity_at = time.monotonic()
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
        return changed

    def _mark_dirty(self, slot: SessionSlot | None = None) -> None:
        s = slot or self._slot()
        if not s.obs_dirty:
            s.obs_dirty = True
            s.dirty_since = time.monotonic()

    @staticmethod
    def _tail_sig_for(t: collector.TailState) -> tuple[int, int, int, int, int, int, int, int]:
        return (t.offset, len(t.user_messages), len(t.assistant_finals), len(t.assistant_stream_paras), len(t.tool_events), len(t.error_lines), len(t.image_items), t._tool_update_seq)

    def _tail_sig(self) -> tuple[int, int, int, int, int, int, int, int]:
        return self._tail_sig_for(self._slot().tail)

    def _spawn_observe(
        self,
        editor_text: str | None,
        slot: SessionSlot | None = None,
        origin: str | None = None,
        *,
        urgent: bool = False,
        since_last_realtime_s: float | None = None,
    ) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        platform = s.platform or self.session.get('platform', '')
        model = s.model or self.active_model
        if s.obs_running:
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'obs_running'})
            return
        if self.paused:
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'paused'})
            return
        if not platform or not model:
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'unbound'})
            return
        s.obs_running = True
        s.obs_task = asyncio.create_task(self._run_observe(
            s.session_gen, editor_text, slot=s, origin=origin,
            urgent=urgent, since_last_realtime_s=since_last_realtime_s,
        ))

    def _check_file_stat(self, slot: SessionSlot) -> bool:
        if not slot.record_path:
            return False
        try:
            st = Path(slot.record_path).stat()
            cur = (st.st_size, st.st_mtime_ns)
        except OSError:
            return False
        if cur != slot.last_stat:
            slot.last_stat = cur
            return True
        return False

    async def poll_tick(self) -> None:
        if self.paused:
            return
        self._drain_mirror_events()
        self._poll_mirror_watch()
        now = time.monotonic()
        fg = self._slot()
        if (self.session.get('bound')
                and self._pending_mention
                and self._pending_mention != self._last_sent_mention
                and not self._ime_composing
                and now - self._mention_since >= MENTION_DEBOUNCE_S):
            mention = self._pending_mention
            self._last_sent_mention = mention
            self._pending_mention = None
            trace_log.log_event(
                'core', 'binding', 'mention_trigger',
                session_id=self._conv_id(), turn_id=fg.tail.turn_id,
                data={'prompt_len': len(mention), 'debounce_s': round(now - self._mention_since, 3)},
            )
            task = asyncio.create_task(self.handle_ask({'prompt': mention, 'angle': 'free', 'thread_id': None, 'source': 'mention'}))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        candidates = list(self.slots.values()) if self.slots else ([fg] if self.session.get('bound') and fg.record_path else [])
        rcpt_files = nudge_hook.list_receipt_files(self.nudge_dir) if candidates else []
        for slot in candidates:
            rcpt_changed = self._poll_nudge_receipts(slot, prefetched_files=rcpt_files)
            cid_cur = slot.session_id or self._conv_id()
            if (self.session.get('bound') and self._is_fg(cid_cur)) or slot.obs_running or slot.active_ops > 0:
                slot.last_activity_at = now
            platform = slot.platform or self.session.get('platform', '')
            if not slot.record_path or platform not in ('Codex', 'AGY'):
                continue
            file_changed = self._check_file_stat(slot)
            if rcpt_changed or file_changed:
                self._sync_nudge_progress(slot)
            if file_changed:
                before = self._tail_sig_for(slot.tail)
                prev_tid = slot.tail.turn_id
                prev_err_cnt = len(slot.tail.error_lines)
                prev_in_progress = slot.tail.in_progress
                prev_edit_idx = slot.tail.last_edit_idx
                prev_tool_len = len(slot.tail.tool_events)
                prev_tool_seq = slot.last_tool_update_seq
                collector.tail_session(platform, slot.record_path, slot.tail)
                slot.last_tool_update_seq = slot.tail._tool_update_seq
                after = self._tail_sig_for(slot.tail)
                cid_slot = slot.session_id or self._conv_id()
                cur_handin_sig = (slot.tail.turn_id, len(slot.tail.assistant_finals), slot.tail.last_edit_idx)
                if slot.tail.in_progress:
                    slot.handin_pending = False
                    slot.handin_since = 0.0
                else:
                    if slot.tail.turn_id != prev_tid:
                        slot.handin_pending = False
                        slot.handin_since = 0.0
                    stopped_now = (
                        (prev_in_progress and not slot.tail.in_progress)
                        or (after[2] > before[2])
                        or (after[4] > before[4])
                    )
                    if stopped_now and cur_handin_sig != slot.handin_done_sig:
                        if not slot.handin_pending:
                            slot.handin_pending = True
                            slot.handin_since = now
                if slot.tail.turn_id != prev_tid:
                    slot.last_realtime_done_at = 0.0
                    if slot.tail.turn_id and self.store.demote_stale_risks(cid_slot, slot.tail.turn_id):
                        trace_log.log_event(
                            'core', 'observe', 'stale_risks_demoted',
                            session_id=cid_slot, turn_id=slot.tail.turn_id,
                            data={'prev_turn_id': prev_tid},
                        )
                    if self._is_fg(cid_slot):
                        self.emit(self.snapshot_state())
                if (slot.active_turn_id is not None
                        and slot.tail.turn_id != prev_tid
                        and slot.tail.turn_id != slot.active_turn_id
                        and slot.tail.in_progress):
                    for ck in [k for k in self._nudge_cooldown if k[0] == cid_slot and k[1] != slot.tail.turn_id]:
                        self._nudge_cooldown.pop(ck, None)
                    nudge_hook.clear_session_nudges(cid_slot, nudge_dir=self.nudge_dir, platform=platform, keep_carryover=True)
                    trace_log.log_event('core', 'nudge', 'nudge_cleared', session_id=cid_slot, turn_id=slot.tail.turn_id, data={'reason': 'new_turn', 'prev_turn_id': prev_tid, 'platform': platform})
                if after != before or prev_in_progress != slot.tail.in_progress:
                    slot.last_activity_at = now
                    new_tools = slot.tail.tool_events[prev_tool_len:]
                    new_fail_idxs = list(slot.tail._dirty_fail_tool_idxs)
                    slot.tail._dirty_fail_tool_idxs.clear()
                    has_exec_fail = any(
                        0 <= idx < len(slot.tail.tool_events)
                        and str(slot.tail.tool_events[idx].get('name') or '').strip().lower() not in _NON_URGENT_FAIL_TOOL_NAMES
                        for idx in new_fail_idxs
                    )
                    has_plan_handoff = any(
                        str(ev.get('name') or '').strip().lower() in _FASTLANE_PLAN_TOOLS
                        for ev in new_tools
                    )
                    is_urgent = (
                        after[1] > before[1]
                        or not slot.tail.in_progress
                        or has_exec_fail
                        or has_plan_handoff
                        or any(_is_structured_tool_failure(ev) or _is_high_risk_tool_event(ev) for ev in new_tools)
                    )
                    is_high_signal = (
                        is_urgent
                        or after[2] > before[2]
                        or after[3] > before[3]
                        or after[5] > before[5]
                        or after[6] > before[6]
                        or slot.tail.last_edit_idx > prev_edit_idx
                        or any(
                            str(ev.get('name') or '').strip().lower() not in collector._NON_EXEC_TOOL_NAMES
                            for ev in new_tools
                        )
                    )
                    if is_urgent:
                        slot.dirty_urgent = True
                    if is_high_signal:
                        slot.dirty_high_signal = True
                    trace_log.log_event(
                        'core', 'collector', 'tail_delta',
                        session_id=slot.session_id or self._conv_id(), turn_id=slot.tail.turn_id,
                        data={
                            'platform': platform,
                            'delta_user': after[1] - before[1],
                            'delta_final': after[2] - before[2],
                            'delta_para': after[3] - before[3],
                            'delta_tool': after[4] - before[4],
                            'delta_err': after[5] - before[5],
                            'delta_img': after[6] - before[6],
                            'prev_turn_id': prev_tid,
                            'turn_id': slot.tail.turn_id,
                            'turn_changed': slot.tail.turn_id != prev_tid,
                            'errors_cleared': len(slot.tail.error_lines) < prev_err_cnt,
                            'in_progress': slot.tail.in_progress,
                            'image_count': len(slot.tail.image_items),
                            'urgent': is_urgent,
                        },
                    )
                    slot.main_dirty = True
                    self._mark_dirty(slot)
            cur_disc_total = len(self._flat_discussions(slot.session_id or self._conv_id()))
            if cur_disc_total > slot.sent_disc_total:
                if cur_disc_total > slot.seen_disc_total:
                    slot.seen_disc_total = cur_disc_total
                    slot.last_activity_at = now
                slot.main_dirty = True
                slot.dirty_high_signal = True
                slot.dirty_urgent = True
                self._mark_dirty(slot)
            # Only-Urgent (3s/15s) subagent & Swarm board polling (normal changes ride along with main wakes)
            if (self.subagent_agy_dir is not None
                    or self.subagent_codex_dir is not None
                    or bool(locator.ID_RE.fullmatch(cid_cur))):
                sub_delta = collector.poll_subagents(
                    slot.subagent_tracker, platform, cid_cur,
                    now=now, discover_interval_s=SUBAGENT_DISCOVER_INTERVAL_S,
                    agy_dir=self.subagent_agy_dir, codex_dir=self.subagent_codex_dir,
                )
                if sub_delta.urgent_change:
                    if not slot.subagent_urgent:
                        slot.subagent_urgent = True
                        slot.subagent_urgent_since = now
                    slot.last_activity_at = now
                    trace_log.log_event(
                        'core', 'collector', 'subagent_delta',
                        session_id=cid_cur, turn_id=slot.tail.turn_id,
                        data={
                            'platform': platform,
                            'changed_children': sub_delta.changed_children,
                            'new_board_lines': sub_delta.new_board_lines,
                            'meaningful_change': sub_delta.meaningful_change,
                            'urgent_change': sub_delta.urgent_change,
                            'urgent_board': sub_delta.urgent_board,
                        },
                    )
            merge_win = MERGE_WINDOW_S if (slot.dirty_urgent or slot.dirty_high_signal or not slot.tail.in_progress or not slot.main_dirty) else READONLY_MERGE_WINDOW_S
            interval_ok = (
                not slot.tail.in_progress
                or slot.dirty_urgent
                or slot.last_realtime_done_at <= 0.0
                or (now - slot.last_realtime_done_at >= REALTIME_MIN_INTERVAL_S)
            )
            handin_waiting = slot.handin_pending and (now - slot.handin_since < HANDIN_DEBOUNCE_S)
            handin_ready = slot.handin_pending and not handin_waiting
            has_main_track = (slot.active_tid is not None) or any(
                k[0] == 'main' and tr.tid is not None for k, tr in slot.route_tracks.items()
            )
            if (slot.obs_dirty and not slot.obs_running and (
                    slot.editor_dirty
                    or (not handin_waiting and (
                        handin_ready
                        or not has_main_track
                        or slot.active_turn_id != slot.tail.turn_id
                        or (now - slot.dirty_since >= merge_win and interval_ok)
                    )))):
                urgent_flag = slot.dirty_urgent or slot.subagent_urgent
                since_last = round(now - slot.last_realtime_done_at, 2) if slot.last_realtime_done_at > 0 else None
                if slot.main_dirty:
                    slot.main_dirty = False
                    slot.dirty_high_signal = False
                    slot.dirty_urgent = False
                    slot.subagent_urgent = False
                    slot.subagent_urgent_since = 0.0
                    if slot.editor_dirty and slot.last_editor_text.strip():
                        slot.obs_dirty = True
                        slot.dirty_since = now
                    else:
                        slot.editor_dirty = False
                        slot.obs_dirty = False
                        slot.dirty_since = 0.0
                    self._spawn_observe(None, slot=slot, origin='main', urgent=urgent_flag, since_last_realtime_s=since_last)
                elif slot.editor_dirty and slot.last_editor_text.strip():
                    slot.editor_dirty = False
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                    slot.dirty_urgent = False
                    self._spawn_observe(slot.last_editor_text, slot=slot, origin='draft', urgent=urgent_flag, since_last_realtime_s=since_last)
                else:
                    slot.editor_dirty = False
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                    slot.dirty_urgent = False
                    slot.subagent_urgent = False
                    slot.subagent_urgent_since = 0.0
                    self._spawn_observe(None, slot=slot, origin='main', urgent=urgent_flag, since_last_realtime_s=since_last)
            elif (slot.subagent_urgent
                    and not slot.obs_running
                    and (now - slot.subagent_urgent_since >= SUBAGENT_URGENT_MERGE_S)
                    and (slot.last_subagent_wake_at <= 0.0 or now - slot.last_subagent_wake_at >= SUBAGENT_URGENT_MIN_INTERVAL_S)):
                slot.subagent_urgent = False
                slot.subagent_urgent_since = 0.0
                slot.last_subagent_wake_at = now
                since_last = round(now - slot.last_realtime_done_at, 2) if slot.last_realtime_done_at > 0 else None
                self._spawn_observe(None, slot=slot, origin='main', urgent=True, since_last_realtime_s=since_last)
        self._retire_idle_sessions(now)
        self._export_mirror_live()

    def _retire_idle_sessions(self, now: float | None = None) -> list[str]:
        """Evict background session slots idle past SESSION_IDLE_RETIRE_S while keeping shared channels alive."""
        cur = time.monotonic() if now is None else now
        retired: list[str] = []
        for sid, slot in list(self.slots.items()):
            if self.session.get('bound') and self._is_fg(sid):
                continue
            if slot.obs_running or slot.active_ops > 0 or slot.obs_dirty or slot.handin_pending:
                continue
            idle_s = cur - slot.last_activity_at
            if idle_s < SESSION_IDLE_RETIRE_S:
                continue
            slot.session_gen += 1
            self.slots.pop(sid, None)
            self.store.purge_conversation(sid)
            self.discussions.pop(sid, None)
            self._loaded_disc_cids.discard(sid)
            self._delete_discussions_file(sid)
            self._seen_risks = {k for k in self._seen_risks if k[0] != sid}
            for ck in [k for k in self._nudge_cooldown if k[0] == sid]:
                self._nudge_cooldown.pop(ck, None)
            nudge_hook.clear_session_nudges(sid, nudge_dir=self.nudge_dir, platform=slot.platform)
            trace_log.log_event(
                'core', 'binding', 'session_retired',
                session_id=sid, turn_id=slot.tail.turn_id,
                data={
                    'platform': slot.platform,
                    'idle_s': round(idle_s, 1),
                    'auto_discovered': slot.auto_discovered,
                },
            )
            self.emit({
                'type': 'session_retired',
                'session_id': sid,
                'platform': slot.platform,
                'reason': 'idle_timeout',
            })
            retired.append(sid)
        if retired and self._background_risk_sig(self._conv_id()) != self._last_emitted_bg_sig:
            self.emit(self.snapshot_state())
        return retired

    def discover_background_sessions(self, *, max_age_s: float = 1800.0, limit: int = 8) -> list[str]:
        """Attach recent interactive AGY/Codex sessions into self.slots without claiming foreground or spamming LLM calls."""
        added: list[str] = []
        for found in locator.discover_recent_sessions(max_age_s=max_age_s, limit=limit):
            sid = str(found.get('id') or '')
            if not sid or sid in self.slots:
                continue
            slot = SessionSlot(
                session_id=sid,
                platform=str(found.get('provider') or ''),
                title=str(found.get('title') or ''),
                model=found.get('model'),
                cwd=found.get('cwd'),
                profile=found.get('profile'),
                record_path=found.get('path'),
                focus_label='',
                auto_discovered=True,
            )
            self._check_file_stat(slot)
            now_mono = time.monotonic()
            if slot.record_path:
                try:
                    age_s = max(0.0, time.time() - Path(slot.record_path).stat().st_mtime)
                    slot.last_activity_at = now_mono - age_s
                except OSError:
                    slot.last_activity_at = now_mono
            if slot.record_path and slot.platform in ('Codex', 'AGY'):
                try:
                    collector.tail_session(slot.platform, slot.record_path, slot.tail)
                except OSError:
                    continue
            if not slot.tail.in_progress:
                slot.handin_done_sig = (slot.tail.turn_id, len(slot.tail.assistant_finals), slot.tail.last_edit_idx)
            self.slots[sid] = slot
            self._load_discussions_if_needed(sid, slot)
            added.append(sid)
        self.prune_expired_discussion_files()
        if added:
            trace_log.log_event(
                'core', 'binding', 'background_sessions_discovered',
                data={'count': len(added), 'session_ids': added, 'max_age_s': max_age_s},
            )
        return added

    async def bind_snapshot(self, msg: dict) -> None:
        platform = str(msg.get('platform') or '')
        title = str(msg.get('title') or '')
        profile = msg.get('codex_profile')
        session_id = str(msg.get('session_id') or '').strip() or None
        text = str(msg.get('text') or '')
        prev_ime = self._ime_composing
        prev_slot = self._slot()
        prev_has = bool(prev_slot.last_editor_text.strip())
        prev_ghost = _is_ghost_eligible(prev_slot.last_editor_text, prev_ime)
        prev_mention_active = prev_slot.mention_active
        self._ime_composing = bool(msg.get('ime_composing', False))
        if platform in ('Codex', 'AGY') and (title or (platform == 'AGY' and session_id)):
            if session_id:
                found = locator.match_live_thread(platform, title, profile, session_id=session_id)
            else:
                found = locator.match_live_thread(platform, title, profile)
        else:
            found = None
        new_id = found['id'] if found else ''
        newly_created = False
        prev_id = self.session.get('id', '')
        switched = new_id != prev_id
        promoted_from_bg = False
        if switched:
            # Switch foreground view without canceling or evicting background sessions.
            prev_slot.mention_active = False
            prev_slot.draft_seq += 1
            self._pending_mention = None
            self._last_sent_mention = ''
            if found:
                self._mirror_view = None
                if self._mirror_client is not None:
                    self._mirror_client.pause()
                slot = self.slots.get(new_id)
                if slot is None:
                    slot = SessionSlot(
                        session_id=new_id,
                        platform=platform,
                        title=found['title'],
                        model=found['model'],
                        cwd=found['cwd'],
                        profile=found['profile'],
                        record_path=found['path'],
                        focus_label='',
                    )
                    self.slots[new_id] = slot
                    newly_created = True
                else:
                    slot.title = found['title']
                    slot.model = found['model']
                    slot.cwd = found['cwd']
                    slot.profile = found['profile']
                    slot.record_path = found['path']
                    if slot.auto_discovered:
                        slot.auto_discovered = False
                        promoted_from_bg = slot.active_tid is None
                self.session = {'id': new_id, 'title': found['title'], 'platform': platform, 'bound': True}
                self._load_discussions_if_needed(new_id, slot)
                ev_name = 'session_bound' if not prev_id else 'session_switched'
                trace_log.log_event(
                    'core', 'binding', ev_name,
                    session_id=new_id,
                    data={
                        'platform': platform, 'title': found['title'], 'bound': True,
                        'model': found['model'], 'cwd': found['cwd'], 'profile': found['profile'],
                        'prev_session_id': prev_id, 'newly_created': newly_created,
                    },
                )
            else:
                self._default_slot.focus_label = ''
                self.session = {'id': '', 'title': title, 'platform': platform, 'bound': False}
                trace_log.log_event(
                    'core', 'binding', 'session_unbound',
                    session_id='',
                    data={'platform': platform, 'title': title, 'bound': False, 'prev_session_id': prev_id},
                )
            self.emit(self.snapshot_state())
        if not found:
            if self.session.get('title') != title or self.session.get('platform') != platform:
                self.session = {'id': '', 'title': title, 'platform': platform, 'bound': False}
            clean_title = title.strip()
            can_mirror = (
                platform in ('AGY', 'Codex')
                and bool(clean_title)
                and not (platform == 'Codex' and clean_title in locator.NEW_CHAT)
                and self._mirror_enabled
            )
            if can_mirror:
                prev_q = str((self._mirror_view or {}).get('query_title') or '')
                if prev_q != clean_title:
                    self._mirror_view = {
                        'state': 'connecting',
                        'host': str((self._mirror_view or {}).get('host') or ''),
                        'platform': platform,
                        'query_title': clean_title,
                        'session': None,
                    }
                    self.emit(self.snapshot_state())
                cli = self._ensure_mirror_client()
                if cli is not None:
                    cli.watch(platform, clean_title)
            else:
                if self._mirror_view is not None:
                    self._mirror_view = None
                    self.emit(self.snapshot_state())
                if self._mirror_client is not None:
                    self._mirror_client.pause()
        if not self.session['bound'] or self.paused:
            return
        slot = self._slot()
        if self.session.get('id') in self.slots:
            slot.last_activity_at = time.monotonic()
        if not slot.record_path:
            return
        if mention := self.extract_mention(text):
            was_mention = slot.mention_active
            slot.mention_active = True
            slot.draft_seq += 1
            if mention != self._pending_mention:
                self._pending_mention = mention
                self._mention_since = time.monotonic()
            if not was_mention:
                trace_log.log_event('core', 'binding', 'mention_enter', session_id=slot.session_id, turn_id=slot.tail.turn_id, data={'mention_len': len(mention)})
            if not switched and not was_mention:
                self.emit(self.snapshot_state())
            return
        slot.mention_active = False
        if not switched and prev_mention_active:
            trace_log.log_event('core', 'binding', 'mention_exit', session_id=slot.session_id, turn_id=slot.tail.turn_id, data={'cleared': not text})
        self._pending_mention = None
        if not text:
            self._last_sent_mention = ''
        if text != slot.last_editor_text:
            slot.last_editor_text = text
            slot.draft_seq += 1
            # Auto completion and auto draft observation are disabled; keep explicit draft route for manual review.
            slot.editor_dirty = False
            trace_log.log_event(
                'core', 'binding', 'draft_changed',
                session_id=slot.session_id, turn_id=slot.tail.turn_id,
                data={
                    'draft_text': text, 'draft_len': len(text),
                    'ime_composing': self._ime_composing,
                    'ghost_eligible': _is_ghost_eligible(text, self._ime_composing),
                },
            )
        if not switched:
            cur_has = bool(slot.last_editor_text.strip())
            if (cur_has, self._ime_composing, slot.mention_active) != (prev_has, prev_ime, prev_mention_active):
                self.emit(self.snapshot_state())
        if newly_created or promoted_from_bg:
            self._check_file_stat(slot)
            collector.tail_session(slot.platform, slot.record_path, slot.tail)
            slot.main_dirty = True
            if not slot.obs_running:
                slot.main_dirty = False
                if slot.editor_dirty and slot.last_editor_text.strip():
                    slot.obs_dirty = True
                    slot.dirty_since = time.monotonic()
                else:
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                self._spawn_observe(None, slot=slot, origin='main')

    async def _ensure_codex(self, profile: str | None = None) -> CodexChannel:
        ch = self.codex_channels.get(profile)
        if ch is None:
            ch = CodexChannel(profile)
            self.codex_channels[profile] = ch
        return ch

    async def _ensure_agy(self, profile: str = 'default') -> AgyChannel:
        eff = locator.agy_account(profile) or 'default'
        ch = self.agy_channels.get(eff)
        if ch is None:
            ch = AgyChannel(profile=eff)
            self.agy_channels[eff] = ch
        return ch

    async def _ensure_custom(self, api_id: str) -> OpenAICompatChannel | None:
        cfg = self.custom_apis.get(api_id)
        if not cfg or not cfg.get('base_url'):
            return None
        ch = self.custom_channels.get(api_id)
        if ch is None:
            ch = OpenAICompatChannel(cfg['base_url'], cfg.get('api_key', ''))
            self.custom_channels[api_id] = ch
        return ch

    async def _ensure_channel(
        self,
        exec_provider: str,
        slot: SessionSlot | None = None,
        *,
        codex_profile: str | None = None,
        agy_profile: str | None = None,
    ):
        if self._is_custom_provider(exec_provider):
            return await self._ensure_custom(self._custom_api_id(exec_provider))
        if exec_provider == 'Codex':
            prof = codex_profile if codex_profile is not None else self._resolve_codex_profile(slot)
            return await self._ensure_codex(prof)
        if exec_provider == 'AGY':
            aprof = agy_profile if agy_profile is not None else (self._resolve_account('AGY', slot) or 'default')
            if aprof == 'default':
                return await self._ensure_agy()
            return await self._ensure_agy(aprof)
        return None

    @staticmethod
    def _mirror_track_tid(
        s: SessionSlot,
        track: ThreadTrack,
        tid: str | None,
        *,
        is_draft: bool,
        multi_track: bool,
    ) -> None:
        track.tid = tid
        if not multi_track:
            if is_draft:
                s.draft_tid = tid
            else:
                s.active_tid = tid

    @staticmethod
    def _mirror_track_reset(
        s: SessionSlot,
        track: ThreadTrack,
        *,
        tid: str | None,
        turn_id: str,
        is_draft: bool,
        multi_track: bool,
    ) -> None:
        track.tid = tid
        track.turn_id = turn_id
        track.turns = 0
        track.bytes = 0
        track.surge_cursor = surge_models.TrackCursor()
        if not multi_track:
            if is_draft:
                s.draft_tid = tid
                s.draft_turn_id = turn_id
                s.draft_turns = 0
                s.draft_bytes = 0
            else:
                s.active_tid = tid
                s.active_turn_id = turn_id
                s.turn_turns = 0
                s.turn_bytes = 0

    def _resolve_observe_track(
        self,
        s: SessionSlot,
        *,
        is_draft: bool,
        exec_provider: str,
        model: str,
        source_platform: str,
        codex_profile: str | None = None,
        agy_profile: str | None = None,
    ) -> tuple[ThreadTrack, bool, bool, int]:
        track_group = 'draft' if is_draft else 'main'
        track_model_key = str(model or '')
        eff_cdx_prof = codex_profile if codex_profile is not None else (self._resolve_codex_profile(s) if exec_provider == 'Codex' else None)
        eff_agy_prof = agy_profile if agy_profile is not None else (self._resolve_account('AGY', s) if exec_provider == 'AGY' else None)
        if exec_provider == 'AGY':
            sp = locator.split_agy_model(track_model_key, force_low=False)
            if sp:
                track_model_key = sp[0]
            if eff_agy_prof and eff_agy_prof != 'default':
                track_model_key = f'{track_model_key}@{eff_agy_prof}'
        elif exec_provider == 'Codex' and eff_cdx_prof and (
            source_platform != 'Codex' or eff_cdx_prof != (s.profile or None)
        ):
            track_model_key = f'{track_model_key}@{eff_cdx_prof}'
        track_key = (track_group, exec_provider, track_model_key)
        track = s.route_tracks.get(track_key)
        same_group_keys = [k for k in s.route_tracks if k[0] == track_group]
        if track is None:
            track = ThreadTrack(provider=exec_provider, model=track_model_key)
            if not same_group_keys and exec_provider == source_platform:
                if is_draft:
                    track.tid, track.turn_id, track.turns, track.bytes = s.draft_tid, s.draft_turn_id, s.draft_turns, s.draft_bytes
                else:
                    track.tid, track.turn_id, track.turns, track.bytes = s.active_tid, s.active_turn_id, s.turn_turns, s.turn_bytes
            s.route_tracks[track_key] = track
            same_group_keys.append(track_key)
        elif len(same_group_keys) == 1 and exec_provider == source_platform:
            # Mirror external single-track resets/mutations (e.g. slot.active_tid = None or forced test counters).
            slot_tid = s.draft_tid if is_draft else s.active_tid
            if slot_tid is None:
                track.tid = None
            elif track.tid is None:
                track.tid = slot_tid
            track.turns = s.draft_turns if is_draft else s.turn_turns
            track.bytes = s.draft_bytes if is_draft else s.turn_bytes
        multi_track = (len(same_group_keys) > 1) or (exec_provider != source_platform)
        max_delta_turns = _max_delta_turns(exec_provider)
        rotate = track.tid is None or track.turns >= max_delta_turns or track.bytes >= MAX_THREAD_BYTES
        return track, multi_track, rotate, max_delta_turns

    @staticmethod
    def _build_observe_runtime_tail(
        s: SessionSlot,
        route: RouteSpec,
        facts: dict,
        pending_ai_ids: list[str],
        *,
        multi_track: bool,
    ) -> tuple[str, bool, bool]:
        if route.mode == 'realtime':
            return '【本次去向】主AI执行中轻拍（不输出 ---PHRASING---）', False, False
        if route.mode != 'handin':
            return '【本次去向】面向用户', False, False
        cross_turn_drift, _ = collector.detect_cross_turn_drift(s.tail)
        cn_regex_hit, _ = collector.detect_cn_regex_turn(s.tail)
        tail_notes: list[str] = []
        if pending_ai_ids:
            tail_notes.append(
                f"存在未解决的执行期轻拍：{', '.join(pending_ai_ids[:5])}；"
                "若主AI仍未修妥请用 UPDATE <opinion_id>: 升级为面向用户并在文末附第一人称 ---PHRASING---，"
                "若原始问题已实质修妥请 RETRACT <opinion_id> resolved，若仅已过时不再适用请 RETRACT <opinion_id> obsolete"
            )
        if cross_turn_drift:
            tail_notes.append(
                '检测到同一规则/符号已连续多轮反复修补；本步请先暂放单测回执与局部措辞核对，'
                '优先退后一步审视：当前底层做法本身是否已触顶或走偏、是否存在明显更省事的替代路线；'
                '若确属正当推进则按常规核查或保持 SILENT'
            )
        elif cn_regex_hit:
            tail_notes.append(
                '检测到本轮新增或扩写了含多条中文词表/分支的正则规则；'
                '请重点核对这是在解析固定协议/格式，还是在用硬编码正则盲猜开放自然语言语义；'
                '若属后者直接指出替代思路，若属正当固定格式解析则保持 SILENT 或按常规核查'
            )
        elif facts.get('has_turn_edit') and facts.get('claimed_pass'):
            tail_notes.append('本轮改码并宣称通过，请重点核对测试/实检证据与改码后是否重跑')
        if not multi_track and not cross_turn_drift and not cn_regex_hit:
            tail_notes.append('交卷先审方向是否偏离用户有效目标或擅加未要求门槛，无偏航再核质检与旧卡')
        runtime_tail = (
            f"【本次去向】面向用户（{'；'.join(tail_notes)}）"
            if tail_notes else '【本次去向】面向用户'
        )
        return runtime_tail, bool(cross_turn_drift), bool(cn_regex_hit)

    async def _prepare_observe_channel(
        self,
        gen: int,
        s: SessionSlot,
        track: ThreadTrack,
        *,
        exec_provider: str,
        is_draft: bool,
        multi_track: bool,
        rotate: bool,
        model: str,
        effort: str | None,
        obs_contract: str,
        turn_id: str,
        codex_profile: str | None = None,
        agy_profile: str | None = None,
    ):
        ch = await self._ensure_channel(exec_provider, s, codex_profile=codex_profile, agy_profile=agy_profile)
        if ch is None or gen != s.session_gen:
            return None
        if rotate:
            tid = await ch.open_thread(model, obs_contract, effort=effort)
            self._mirror_track_reset(s, track, tid=tid, turn_id=turn_id, is_draft=is_draft, multi_track=multi_track)
        return ch

    async def _invoke_observe_channel(
        self,
        s: SessionSlot,
        track: ThreadTrack,
        *,
        ch,
        is_draft: bool,
        multi_track: bool,
        model: str,
        text_in: str,
        on_delta,
        images,
        effort: str | None,
    ):
        turn_res = await ch.run_turn(track.tid, model, text_in, on_delta, effort=effort, images=images)
        if isinstance(turn_res, dict) and (new_tid := (turn_res.get('tid') or turn_res.get('sid'))) and new_tid != track.tid:
            self._mirror_track_tid(s, track, new_tid, is_draft=is_draft, multi_track=multi_track)
        return turn_res

    @staticmethod
    def _backfill_sticky_doc_root(s: SessionSlot, facts: dict) -> dict:
        """Persist the resolved project doc root on SessionSlot so pure-chat turns never drop project memory."""
        if not isinstance(facts, dict):
            return facts
        doc_root = facts.get('_project_doc_root')
        if isinstance(doc_root, Path) and doc_root.is_dir():
            s.resolved_doc_root = doc_root
            target_root = doc_root
        elif isinstance(s.resolved_doc_root, Path) and s.resolved_doc_root.is_dir():
            target_root = s.resolved_doc_root
            facts['_project_doc_root'] = target_root
        else:
            return facts
        if not str(facts.get('project_memory') or '').strip():
            try:
                pm = collector.extract_project_decision_memory(target_root)
                if pm:
                    facts['project_memory'] = pm
            except Exception:
                pass
        if not str(facts.get('north_star') or '').strip():
            ns_file = target_root / 'NORTH_STAR.md'
            try:
                if ns_file.is_file():
                    ns_txt = ns_file.read_text(encoding='utf-8', errors='replace').strip()
                    if ns_txt:
                        facts['north_star'] = ns_txt
            except OSError:
                pass
        return facts

    @staticmethod
    def _resolve_project_north_star(s: SessionSlot, cid: str, facts: dict, extra_goal: str = '') -> str:
        """Assemble project north star from exact-conversation pin, extra goal, NORTH_STAR.md, and project memory."""
        parts: list[str] = []
        seen_norm: set[str] = set()

        def _add(txt: str) -> None:
            t = (txt or '').strip()
            if not t:
                return
            if t not in seen_norm:
                seen_norm.add(t)
                parts.append(t)

        search_roots: list[Path] = []
        if s.cwd:
            search_roots.append(Path(s.cwd))
        if isinstance(s.resolved_doc_root, Path) and s.resolved_doc_root.is_dir():
            if not search_roots or s.resolved_doc_root != search_roots[0]:
                search_roots.append(s.resolved_doc_root)
        if cid and cid != 'unbound':
            for root_p in search_roots:
                try:
                    exact_pin = agy_native._discover_north_star(root_p, cid)
                    if exact_pin:
                        _add(exact_pin)
                        break
                except Exception:
                    pass
        _add(extra_goal)
        _add(str((facts or {}).get('north_star') or ''))
        _add(str((facts or {}).get('project_memory') or ''))
        return '\n\n'.join(parts)

    def _load_native_snapshot(self, s: SessionSlot, cid: str, source_platform: str) -> surge_models.NativeSnapshot | None:
        loader = _NATIVE_SOURCE_LOADERS.get(source_platform)
        if loader is None:
            return None
        return loader(
            cid=cid,
            record_path=s.record_path,
            profile=s.profile,
            cwd=s.cwd,
            model=s.model,
            fallback_turn_id=s.tail.turn_id,
            cache=s.native_cache,
        )

    def _build_observe_packet_surge_or_fallback(
        self,
        *,
        s: SessionSlot,
        cid: str,
        source_platform: str,
        mode: str,
        rotate: bool,
        turn_id: str,
        facts: dict,
        active_ops: list[dict],
        all_disc: list[dict],
        new_disc: list[dict],
        editor_text: str | None,
        global_probes: str,
        runtime_tail: str,
        force_delta: bool,
        turn_boundary: str,
        subagent_summary: str,
        staged_cursor: collector.PacketCursor,
        track_surge_cursor: surge_models.TrackCursor,
    ) -> tuple[str, surge_models.TrackCursor, object | None, bool, bool]:
        """Build packet via official native surge compiler (with C1 tail anchor) or fall back safely to collector."""
        rejected = self.store.rejected.get(cid)
        snap = self._load_native_snapshot(s, cid, source_platform)
        if snap is not None:
            proj_ns = self._resolve_project_north_star(s, cid, facts, extra_goal=snap.extra_north_star)
            eff_u_num = snap.u_num or snap.default_u_num
            eff_tid = turn_id or snap.turn_id or eff_u_num
            pkt_obj, staged_sc = surge_compiler.compile_beat(
                mode=mode,
                events=snap.events,
                env=snap.env,
                user_messages=snap.user_msgs,
                project_north_star=proj_ns,
                cursor=track_surge_cursor,
                rotate=rotate,
                cur_turn_id=eff_tid,
                cur_u_num=eff_u_num,
                active_opinions=active_ops,
                start_label=(snap.user_msgs[0][0] if snap.user_msgs else snap.default_u_num),
                rejected_directions=rejected,
                recent_discussions=(all_disc if rotate else new_disc),
                editor_text=editor_text,
                subagent_summary=subagent_summary,
                runtime_tail=runtime_tail,
                force_emit=force_delta,
                allow_empty_delta=(mode in ('realtime', 'handin', 'draft', 'consult')),
            )
            return pkt_obj.text, staged_sc, snap.pull_handle, True, bool(pkt_obj.need_full_tail)

        # Safe fallback for synthetic unit-test logs or not-yet-flushed Codex threads
        base_pkt = (
            collector.build_initial_packet(
                s.tail, facts, rejected, (editor_text or '') if mode == 'draft' else '',
                active_opinions=active_ops, recent_discussions=all_disc, global_probes=global_probes,
                runtime_tail=runtime_tail, cursor=staged_cursor, subagent_summary=subagent_summary,
                include_origin_anchor=False,
            )
            if rotate else
            collector.build_delta_packet(
                s.tail, facts, rejected, editor_text if mode == 'draft' else None,
                active_opinions=active_ops, new_discussions=new_disc, global_probes=global_probes,
                runtime_tail=runtime_tail, force_emit=force_delta, turn_boundary=turn_boundary,
                cursor=staged_cursor, subagent_summary=subagent_summary, include_origin_anchor=False,
            )
        )
        staged_sc = track_surge_cursor.clone()
        user_pairs = [(f'U{i:03d}', str(txt).strip()) for i, txt in enumerate(s.tail.user_messages, start=1)]
        proj_ns = self._resolve_project_north_star(s, cid, facts)
        tail_state = surge_compiler.compute_tail_state(staged_sc, user_pairs, proj_ns, turn_id, rotate)
        if not base_pkt.strip() and not tail_state['ns_changed'] and not tail_state['last_u_changed']:
            return '', staged_sc, None, False, False
        tail_txt = surge_compiler.render_tail_anchor(
            staged_sc,
            tail_state,
            user_messages=user_pairs,
            project_north_star=proj_ns,
            cur_turn_id=turn_id,
            cur_u_num=tail_state['last_u_lbl'] or 'U000',
            start_label='U001',
        )
        full_out = f'{base_pkt}\n\n{tail_txt}' if base_pkt.strip() else tail_txt
        return full_out, staged_sc, None, False, bool(tail_state['need_full_tail'])

    async def _run_need_read_followup(
        self,
        *,
        gen: int,
        s: SessionSlot,
        cid: str,
        turn_id: str,
        trace_id: str,
        facts: dict,
        track: ThreadTrack,
        ch,
        is_draft: bool,
        multi_track: bool,
        model: str,
        effort: str | None,
        on_delta,
        parser: StreamParser,
        raw_chunks: list[str],
        tr: dict,
        parsed: ParseResult,
        sent_bytes: int,
        obs_t0: float,
        native_puller=None,
        parser_ref: list | None = None,
    ) -> tuple[bool, dict, StreamParser, str, ParseResult, int, int, dict, bool]:
        prior_retract_ids = list(parsed.retract_ids)
        prior_retract_reasons = dict(parsed.retract_reasons)
        nr_req = parsed.need_read or {}

        # Native multi-handle lossless pull loop (zero hard cap on distinct new handles)
        if nr_req.get('kind') == 'handles' and native_puller is not None:
            already_pulled: set[str] = set()
            all_pulled_handles: list[str] = []
            total_pulled_bytes = 0
            repeated_dup_count = 0
            rounds = 0
            extra_turns = 0
            cur_parsed = parsed
            merged_tr = dict(tr)
            tail = ''
            stale_turn = False
            suppressed = False

            while cur_parsed.action == 'need_read' and cur_parsed.need_read and cur_parsed.need_read.get('kind') == 'handles':
                if gen != s.session_gen:
                    return True, merged_tr, parser, '', cur_parsed, sent_bytes, extra_turns, {'used': True, 'kind': 'handles', 'rounds': rounds, 'handles': all_pulled_handles, 'total_bytes': total_pulled_bytes, 'suppressed': suppressed}, False
                req_handles = list(cur_parsed.need_read.get('handles') or [])
                new_handles = [h for h in req_handles if h not in already_pulled]
                allow_more = True
                if not new_handles:
                    repeated_dup_count += 1
                    if repeated_dup_count >= 2:
                        suppressed = True
                        cur_parsed = ParseResult(
                            action='silent', focus=cur_parsed.focus, need_read_suppressed=True,
                            retract_ids=list(prior_retract_ids), retract_reasons=dict(prior_retract_reasons),
                        )
                        break
                    allow_more = False
                    follow_text = (
                        f'上述句柄（{", ".join(req_handles)}）的完整原件已在上文提供，不再重复下钻；'
                        '请直接基于已有证据输出最终裁决。'
                    )
                else:
                    blocks: list[str] = []
                    for h in new_handles:
                        already_pulled.add(h)
                        all_pulled_handles.append(h)
                        try:
                            pr = native_puller(h)
                        except Exception as exc:
                            pr = {'ok': False, 'handle': h, 'error': f'{type(exc).__name__}: {exc}'}
                        if isinstance(pr, dict) and pr.get('ok'):
                            p_bytes = int(pr.get('bytes') or len(str(pr.get('content') or '').encode('utf-8')))
                            total_pulled_bytes += p_bytes
                            src_lbl = str(pr.get('source') or pr.get('item_type') or 'native')
                            blocks.append(f"【按需下钻原件回传：{pr.get('handle', h)}（{p_bytes:,} 字节，来源：{src_lbl}）】\n{pr.get('content', '')}")
                        else:
                            err_s = str((pr or {}).get('error') or '未找到') if isinstance(pr, dict) else '未找到'
                            blocks.append(f'【按需下钻失败：{h}】\n{err_s}')
                    follow_text = (
                        '\n\n'.join(blocks)
                        + '\n\n请基于以上完整原件继续判断；如还需核实其他尚未读取的句柄，'
                        '可继续单行输出 `NEED_READ <handle>`，否则请直接输出最终裁决。'
                    )

                rounds += 1
                raw_chunks.append('\n---NEED_READ_FOLLOWUP---\n')
                parser = StreamParser(allow_need_read=allow_more)
                if parser_ref is not None:
                    parser_ref[0] = parser
                turn_res_next = await self._invoke_observe_channel(
                    s, track, ch=ch,
                    is_draft=is_draft, multi_track=multi_track, model=model, text_in=follow_text,
                    on_delta=on_delta, images=(), effort=effort,
                )
                if gen != s.session_gen:
                    return True, merged_tr, parser, '', cur_parsed, sent_bytes, extra_turns, {'used': True, 'kind': 'handles', 'rounds': rounds, 'handles': all_pulled_handles, 'total_bytes': total_pulled_bytes, 'suppressed': suppressed}, False
                tr_n = turn_res_next if isinstance(turn_res_next, dict) else {}
                merged_usage = _merge_turn_usage(merged_tr.get('usage'), tr_n.get('usage'))
                merged_tr = dict(tr_n)
                merged_tr['usage'] = merged_usage
                merged_tr['total'] = time.perf_counter() - obs_t0
                sent_bytes += len(follow_text.encode('utf-8'))
                extra_turns += 1
                tail, cur_parsed = parser.finish()
                for rid in prior_retract_ids:
                    if rid not in cur_parsed.retract_ids:
                        cur_parsed.retract_ids.insert(0, rid)
                for rk, rv in prior_retract_reasons.items():
                    cur_parsed.retract_reasons.setdefault(rk, rv)
                suppressed = suppressed or bool(cur_parsed.need_read_suppressed)
                stale_turn = bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id)
                if stale_turn:
                    break

            need_read_meta = {
                'used': True,
                'ok': bool(all_pulled_handles),
                'kind': 'handles',
                'rounds': rounds,
                'handles': all_pulled_handles,
                'total_bytes': total_pulled_bytes,
                'suppressed': suppressed,
            }
            trace_log.log_event(
                'core', 'observe', 'need_read_resolved',
                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                data=need_read_meta,
            )
            return False, merged_tr, parser, tail, cur_parsed, sent_bytes, extra_turns, need_read_meta, stale_turn

        # Legacy local whitelisted file-slice NEED_READ path
        doc_root = facts.get('_project_doc_root')
        extra_roots = (doc_root,) if isinstance(doc_root, Path) else ()
        nr_slice = collector.safe_read_file_slice(
            str(nr_req.get('path') or ''),
            int(nr_req.get('start') or 0),
            int(nr_req.get('end') or 0),
            repo_root=s.cwd or None,
            touched_paths=facts.get('_touched_paths'),
            extra_allowed_roots=extra_roots,
        )
        need_read_meta = {
            'used': True,
            'ok': bool(nr_slice.get('ok')),
            'reason': str(nr_slice.get('reason') or ''),
            'path': str(nr_slice.get('path') or nr_req.get('path') or ''),
            'start': int(nr_slice.get('start') or nr_req.get('start') or 0),
            'end': int(nr_slice.get('end') or nr_req.get('end') or 0),
            'line_count': int(nr_slice.get('line_count') or 0),
            'read_ms': float(nr_slice.get('read_ms') or 0.0),
            'suppressed': False,
        }
        trace_log.log_event(
            'core', 'observe', 'need_read_resolved',
            session_id=cid, turn_id=turn_id, trace_id=trace_id,
            data=need_read_meta,
        )
        if nr_slice.get('ok'):
            follow_text = (
                f"【补件结果（本地白名单只读切片，{nr_slice['path']}:{nr_slice['start']}-{nr_slice['end']} / 共 {nr_slice['total_lines']} 行）】\n"
                f"{nr_slice['snippet']}\n\n"
                "请立即基于已有上下文与上述补件给出最终裁决（本周期禁止再次输出 NEED_READ）。"
            )
        else:
            follow_text = (
                f"【补件结果（未放行/读取失败：{nr_slice.get('reason') or 'unknown'}）】\n"
                "请立即基于当前已有证据谨慎给出最终裁决，不得编造未见代码（本周期禁止再次输出 NEED_READ）。"
            )
        raw_chunks.append('\n---NEED_READ_FOLLOWUP---\n')
        turn_res2 = await self._invoke_observe_channel(
            s, track, ch=ch,
            is_draft=is_draft, multi_track=multi_track, model=model, text_in=follow_text,
            on_delta=on_delta, images=(), effort=effort,
        )
        if gen != s.session_gen:
            return True, tr, parser, '', parsed, sent_bytes, 0, need_read_meta, False
        tr2 = turn_res2 if isinstance(turn_res2, dict) else {}
        u1 = tr.get('usage') if isinstance(tr.get('usage'), dict) else {}
        merged_usage = _merge_turn_usage(u1, tr2.get('usage'))
        merged_tr = dict(tr2)
        merged_tr['usage'] = merged_usage
        if isinstance(merged_tr.get('total'), (int, float)) or isinstance(u1, dict):
            merged_tr['total'] = time.perf_counter() - obs_t0
        sent_bytes += len(follow_text.encode('utf-8'))
        tail, parsed2 = parser.finish()
        for rid in prior_retract_ids:
            if rid not in parsed2.retract_ids:
                parsed2.retract_ids.insert(0, rid)
        for rk, rv in prior_retract_reasons.items():
            parsed2.retract_reasons.setdefault(rk, rv)
        need_read_meta['suppressed'] = bool(parsed2.need_read_suppressed)
        stale_turn = bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id)
        return False, merged_tr, parser, tail, parsed2, sent_bytes, 1, need_read_meta, stale_turn

    def _apply_observe_outcome(
        self,
        *,
        s: SessionSlot,
        cid: str,
        turn_id: str,
        trace_id: str,
        oid: str,
        stream_oid: str,
        stream_meta: dict,
        route: RouteSpec,
        source_platform: str,
        exec_provider: str,
        model: str,
        effort: str | None,
        eff_origin: str,
        eff_audience: str,
        handin_forced: bool,
        handin_sig: tuple,
        track: ThreadTrack,
        is_draft: bool,
        multi_track: bool,
        pkt: str,
        all_disc: list,
        global_probes: str,
        new_images: list,
        raw_chunks: list[str],
        tr: dict,
        tail: str,
        parsed: ParseResult,
        sent_bytes: int,
        extra_turns: int,
        start_tool_count: int,
        obs_t0: float,
        stale_turn: bool,
        need_read_meta: dict | None,
        codex_profile: str = '',
    ) -> None:
        tools_adv_obs = max(0, len(s.tail.tool_events) - start_tool_count)
        if stale_turn:
            retracted_ids: list[str] = []
            rec = None
        else:
            if tail and self._is_fg(cid):
                self.emit({
                    'type': 'stream', 'opinion_id': stream_oid, 'track': 'observe', 'thread_id': None,
                    'delta': tail, 'done': False, 'priority': parsed.priority, 'stance': parsed.stance,
                    **stream_meta,
                })
            pending_retracts = list(parsed.retract_ids)
            if not pending_retracts and parsed.action == 'retract' and parsed.target_id:
                pending_retracts = [parsed.target_id]
            retracted_ids = [rid for rid in pending_retracts if self.store.retract(cid, rid)]
            if parsed.action == 'opinion':
                rec = self.store.apply(cid, turn_id, 'observe', parsed, oid=oid, origin=eff_origin, audience=eff_audience)
            else:
                rec = None
            if rec and eff_audience == 'user':
                if route.mode == 'handin' and rec.get('priority') == 'risk' and not self.quiet and not s.mention_active:
                    co_res = nudge_hook.write_nudge_detailed(
                        cid, turn_id, rec['opinion_id'], rec['summary'], rec['body'][:600],
                        ttl_seconds=600, nudge_dir=self.nudge_dir, level='hard',
                        revision=rec['revision'], platform=source_platform, carry_over=True,
                        enqueued_tool_count=len(s.tail.tool_events), observe_elapsed_ms=None,
                    )
                    trace_log.log_event(
                        'core', 'nudge', 'carryover_enqueued',
                        session_id=cid, turn_id=turn_id, opinion_id=rec['opinion_id'], trace_id=trace_id,
                        data={'result': co_res['result'], 'revision': rec['revision'], 'platform': source_platform},
                    )
                else:
                    nudge_hook.remove_nudge(cid, rec['opinion_id'], nudge_dir=self.nudge_dir, platform=source_platform)
                if route.mode == 'handin' and str(rec['opinion_id']) in s.sent_nudge_meta:
                    inj_meta_up = s.sent_nudge_meta.pop(str(rec['opinion_id']), None)
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=turn_id, opinion_id=str(rec['opinion_id']), trace_id=trace_id,
                        data={
                            'outcome': 'unfixed_at_handin',
                            'was_received': bool((inj_meta_up or {}).get('received')),
                            'revision': rec['revision'],
                            'platform': source_platform,
                        },
                    )
            if rec and rec.get('priority') == 'risk':
                self._record_recent_risk(s.cwd or '', set(collector._extract_turn_edited_files(s.tail)), str(rec.get('summary') or ''))
            pruned = self.store.prune_stale_observe(cid, turn_id) if turn_id else []
            for poid in pruned:
                nudge_hook.remove_nudge(cid, poid, nudge_dir=self.nudge_dir, platform=source_platform)
                inj_meta_pr = s.sent_nudge_meta.pop(str(poid), None)
                if inj_meta_pr is not None:
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=turn_id, opinion_id=str(poid), trace_id=trace_id,
                        data={
                            'outcome': 'unresolved_turn_end',
                            'was_received': bool(inj_meta_pr.get('received')),
                            'platform': source_platform,
                        },
                    )
            if pruned:
                trace_log.log_event(
                    'core', 'observe', 'stale_opinions_pruned',
                    session_id=cid, turn_id=turn_id, trace_id=trace_id,
                    data={'opinion_ids': pruned},
                )
            self.store.mark_done(cid, turn_id, pkt)
            if route.mode == 'handin':
                s.handin_pending = False
                s.handin_since = 0.0
                s.handin_done_sig = handin_sig
        track.sent_disc_total = len(all_disc)
        if not is_draft:
            s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
            if turn_id and not stale_turn:
                s.active_turn_id = turn_id
        track.turns += 1 + extra_turns
        track.bytes += sent_bytes
        track.turn_id = turn_id
        if not multi_track:
            if is_draft:
                s.draft_turns += 1 + extra_turns
                s.draft_bytes += sent_bytes
                s.draft_turn_id = turn_id
            else:
                s.turn_turns += 1 + extra_turns
                s.turn_bytes += sent_bytes
                if not stale_turn:
                    s.active_turn_id = turn_id
        ttft_ms = round(float(tr['ttft']) * 1000, 1) if isinstance(tr.get('ttft'), (int, float)) else None
        total_ms = round((float(tr['total']) if isinstance(tr.get('total'), (int, float)) else (time.perf_counter() - obs_t0)) * 1000, 1)
        obs_done_data = {
            'model': model, 'effort': effort or 'follow', 'platform': source_platform, 'exec_provider': exec_provider, 'origin': eff_origin, 'audience': eff_audience,
            **({'codex_profile': codex_profile} if exec_provider == 'Codex' and codex_profile else {}),
            'mode': route.mode, 'handin_forced': handin_forced,
            'cwd': s.cwd or '',
            'files': sorted(set(collector._extract_turn_edited_files(s.tail))),
            'global_probes_len': len(global_probes),
            'ttft_ms': ttft_ms, 'total_ms': total_ms,
            'usage': tr.get('usage') or {},
            'image_count': int(tr.get('image_count', len(new_images))),
            'image_fallback': bool(tr.get('image_fallback', False)),
            'transient_retry': bool(tr.get('transient_retry', False)),
            'raw_output': ''.join(raw_chunks),
            'action': parsed.action, 'focus': parsed.focus,
            'priority': parsed.priority, 'stance': parsed.stance,
            'nudge': parsed.nudge, 'target_id': parsed.target_id,
            'retracted_ids': retracted_ids,
            'quotes': parsed.quotes,
            'draft_phrasing': rec['draft_phrasing'] if rec else ('' if not route.allow_phrasing else parsed.draft_phrasing),
            'suggested_append': rec['suggested_append'] if rec else ('' if not route.allow_phrasing else parsed.suggested_append),
            'opinion_id': rec['opinion_id'] if rec else '',
            'revision': rec['revision'] if rec else '',
            'summary': rec['summary'] if rec else '',
            'body': rec['body'] if rec else '',
        }
        if stale_turn:
            obs_done_data['stale_turn'] = True
            obs_done_data['current_turn_id'] = s.tail.turn_id
        if need_read_meta is not None:
            obs_done_data['need_read'] = need_read_meta
        trace_log.log_event(
            'core', 'observe', 'observe_done',
            session_id=cid, turn_id=turn_id,
            opinion_id=str(rec['opinion_id'] if rec else (parsed.target_id or oid)),
            trace_id=trace_id,
            data=obs_done_data,
        )
        if stale_turn:
            if parsed.action == 'opinion':
                trace_log.log_event(
                    'core', 'nudge', 'nudge_decision',
                    session_id=cid, turn_id=turn_id,
                    opinion_id=str(parsed.target_id or oid), trace_id=trace_id,
                    data={
                        'result': 'skipped_turn_changed',
                        'origin': eff_origin,
                        'level': 'hard' if parsed.priority == 'risk' else 'soft',
                        'summary': parsed.summary[:120],
                        'evidence': parsed.body[:600],
                        'evicted': [],
                        'current_turn_id': s.tail.turn_id,
                        'tools_advanced_during_observe': tools_adv_obs,
                    },
                )
        else:
            first_reason = 'self_corrected'
            for idx_r, rid in enumerate(retracted_ids):
                for ck in [k for k in self._nudge_cooldown if k[0] == cid and k[2] == str(rid)]:
                    self._nudge_cooldown.pop(ck, None)
                removed = nudge_hook.remove_nudge(cid, rid, nudge_dir=self.nudge_dir, platform=source_platform)
                inj_meta = s.sent_nudge_meta.pop(str(rid), None)
                explicit_tok = str(parsed.retract_reasons.get(str(rid)) or '').lower()
                if explicit_tok in ('resolved', 'self_corrected'):
                    retract_kind, event_reason = 'resolved', 'self_corrected'
                elif explicit_tok in ('obsolete', 'superseded'):
                    retract_kind, event_reason = 'obsolete', 'obsolete'
                elif rec is not None:
                    retract_kind, event_reason = 'superseded', 'obsolete'
                else:
                    retract_kind, event_reason = 'unspecified', 'self_corrected'
                if idx_r == 0:
                    first_reason = event_reason
                ret_data: dict = {
                    'reason': event_reason,
                    'retract_kind': retract_kind,
                    'was_injected': inj_meta is not None,
                    'was_received': bool((inj_meta or {}).get('received')),
                }
                if inj_meta is not None:
                    ret_data['tools_after_inject'] = max(0, len(s.tail.tool_events) - int(inj_meta.get('tool_count_at_sent', 0)))
                    ret_data['seconds_after_inject'] = round(max(0.0, time.time() - float(inj_meta.get('sent_at', time.time()))), 2)
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=turn_id, opinion_id=str(rid), trace_id=trace_id,
                        data={
                            'outcome': 'resolved_after_nudge' if event_reason == 'self_corrected' else 'obsolete_after_nudge',
                            'retract_kind': retract_kind,
                            'was_received': bool(inj_meta.get('received')),
                            'tools_after_inject': ret_data['tools_after_inject'],
                            'seconds_after_inject': ret_data['seconds_after_inject'],
                            'platform': source_platform,
                        },
                    )
                trace_log.log_event('core', 'observe', 'opinion_retracted', session_id=cid, turn_id=turn_id, opinion_id=str(rid), trace_id=trace_id, data=ret_data)
                trace_log.log_event('core', 'nudge', 'nudge_cleared', session_id=cid, turn_id=turn_id, opinion_id=str(rid), trace_id=trace_id, data={'reason': 'retract', 'retract_kind': retract_kind, 'removed_from_queue': removed})
            if retracted_ids and not rec:
                s.last_event = {
                    'kind': 'retracted', 'opinion_id': retracted_ids[0], 'reason': first_reason, 'ts': time.time(),
                }
        if not stale_turn and rec:
            s.last_event = {
                'kind': 'opinion', 'opinion_id': rec['opinion_id'], 'stance': rec['stance'],
                'priority': rec['priority'], 'audience': rec.get('audience', 'user'), 'ts': time.time(),
            }
            if self.quiet:
                skip_reason, main_active = 'skipped_quiet', False
            elif eff_origin != 'main':
                skip_reason, main_active = 'skipped_origin_draft', False
            elif eff_audience != 'ai':
                skip_reason, main_active = 'skipped_audience_user', False
            elif not route.allow_nudge:
                skip_reason, main_active = f'skipped_mode_{route.mode}', False
            elif not s.tail.in_progress:
                skip_reason, main_active = 'skipped_not_in_progress', False
            elif s.mention_active:
                skip_reason, main_active = 'skipped_mention_active', False
            else:
                skip_reason, main_active = '', True
            self.maybe_nudge(
                cid, turn_id, rec, parsed.nudge, main_active,
                skip_reason=skip_reason, trace_id=trace_id, origin=eff_origin, platform=source_platform,
                enqueued_tool_count=len(s.tail.tool_events), observe_elapsed_ms=total_ms,
                tools_advanced_during_observe=tools_adv_obs,
            )
        if not stale_turn and parsed.focus:
            s.focus_label = parsed.focus
        if self._is_fg(cid):
            self.emit({
                'type': 'stream', 'opinion_id': stream_oid, 'track': 'observe', 'thread_id': None,
                'delta': '', 'done': True, 'priority': parsed.priority, 'stance': parsed.stance,
                **stream_meta,
            })

    async def _run_observe(
        self, gen: int, editor_text: str | None, slot: SessionSlot | None = None,
        origin: str | None = None, *, urgent: bool = False, since_last_realtime_s: float | None = None,
    ) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        source_platform = s.platform or self.session.get('platform', '')
        raw_origin = origin if origin in ('main', 'draft') else ('draft' if (editor_text or '').strip() else 'main')
        route = resolve_route(raw_origin, in_progress=s.tail.in_progress, mention_active=s.mention_active)
        exec_provider, model, effort = self._resolve_task_route(route.mode, s)
        eff_origin, eff_audience = route.origin, route.audience
        handin_forced = bool(route.mode == 'handin' and (s.handin_pending or route.force_emit))
        is_custom_exec = self._is_custom_provider(exec_provider)
        if is_custom_exec:
            custom_cfg = self.custom_apis.get(self._custom_api_id(exec_provider))
            if not custom_cfg or not custom_cfg.get('base_url'):
                trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'custom_api_missing', 'mode': route.mode, 'exec_provider': exec_provider})
                s.obs_running = False; return
        if not cid or cid == 'unbound' or not model or source_platform not in ('Codex', 'AGY') or (exec_provider not in ('Codex', 'AGY') and not is_custom_exec):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'unbound', 'mode': route.mode, 'handin_forced': handin_forced})
            s.obs_running = False; return
        facts = self._backfill_sticky_doc_root(s, collector.collect_facts(s.cwd, s.tail))
        turn_id, start_tool_count = s.tail.turn_id, len(s.tail.tool_events)
        handin_sig = (turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx)
        if turn_id and self.store.demote_stale_risks(cid, turn_id):
            trace_log.log_event('core', 'observe', 'stale_risks_demoted', session_id=cid, turn_id=turn_id, data={'stage': 'observe_start'})
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
        if facts.get('claim_checks'):
            trace_log.log_event('core', 'collector', 'claim_checks', session_id=cid, turn_id=turn_id, data={'claim_checks': facts['claim_checks']})
        is_draft = route.mode == 'draft'
        pool_plat = self._pool_platform(exec_provider)
        primary_custom_id = self._custom_api_id(exec_provider) if pool_plat == 'Custom' else ''
        locked_acc: str | None = (
            self._resolve_account(
                pool_plat, s, primary_id=primary_custom_id,
                required_model=str(model or '') if pool_plat == 'Custom' else '',
            )
            if pool_plat else None
        )
        locked_cdx_profile: str | None = locked_acc if pool_plat == 'Codex' else None
        locked_agy_profile: str | None = (locked_acc or 'default') if pool_plat == 'AGY' else None
        locked_custom_id: str = str(locked_acc or '') if pool_plat == 'Custom' else ''
        if pool_plat == 'Custom' and locked_custom_id:
            exec_provider = f'Custom:{locked_custom_id}'
        locked_cdx_label = self._codex_profile_label(locked_cdx_profile) if pool_plat == 'Codex' else ''
        tried_accounts: set[str] = set()
        if pool_plat and self.account_pools[pool_plat]['mode'] == 'rotate' and locked_acc is None:
            reason = self._pool_unavailable_reason(pool_plat, str(model or '') if pool_plat == 'Custom' else '')
            s.focus_label = f'核对暂未完成：{reason}'
            s.obs_running = False
            return
        trace_id, oid = uuid.uuid4().hex[:12], uuid.uuid4().hex[:10]
        stream_meta = {'audience': eff_audience, 'turn_id': turn_id, 'origin': eff_origin}
        all_disc = self._flat_discussions(cid)
        peer_edits = [(o.title, set(collector._extract_turn_edited_files(o.tail))) for ocid, o in self.slots.items() if ocid != cid]
        global_probes = collector.collect_global_probes(s.tail, cwd=s.cwd or '', peer_edits=peer_edits, recent_risks=self._recent_risk_history)
        active_ops = [o for o in self.store.list_sorted(cid) if o.get('track') != 'consult' and o.get('origin') == eff_origin]
        pending_ai_ids = [str(o.get('opinion_id') or '') for o in active_ops if o.get('audience') == 'ai' and o.get('opinion_id')] if route.mode == 'handin' else []

        def _prepare_attempt(prof_for_attempt: str | None, agy_for_attempt: str | None = None, exec_prov_for_attempt: str | None = None):
            eff_ep = exec_prov_for_attempt or exec_provider
            tr_obj, m_track, rot, max_dt = self._resolve_observe_track(
                s, is_draft=is_draft, exec_provider=eff_ep, model=model,
                source_platform=source_platform, codex_profile=prof_for_attempt, agy_profile=agy_for_attempt,
            )
            use_tc = m_track or is_draft
            t_cur = tr_obj.cursor if use_tc else s.tail.cursor
            st_cur = collector.PacketCursor() if rot else collector.clone_cursor(t_cur)
            n_disc = all_disc[tr_obj.sent_disc_total if use_tc else s.sent_disc_total:]
            i_sent = tr_obj.cursor.sent_image_count if use_tc else s.tail.cursor.sent_image_count
            n_imgs = list(s.tail.image_items[-2:]) if rot else list(s.tail.image_items[i_sent:])
            r_tail, ct_drift, cn_rx = self._build_observe_runtime_tail(s, route, facts, pending_ai_ids, multi_track=m_track)
            u_hi_c = bool(route.mode == 'handin' and (m_track or rot))
            if route.mode == 'draft':
                o_con = DRAFT_OBSERVE_CONTRACT
            elif u_hi_c:
                o_con = HANDIN_OBSERVE_CONTRACT
            else:
                o_con = OBSERVE_CONTRACT
            if route.mode == 'handin' and not u_hi_c:
                hs_note = (
                    '【阶段切换】主 AI 已交卷，本拍受众已切换为用户本人（解除“不输出 ---PHRASING---”限制）。'
                    '请站在用户验收结果的视角直白汇报交付可信度与关键差距；只要需要主 AI 返工、补充、核实或换路，'
                    '务必在文末另起一行 ---PHRASING--- 后以用户第一人称附一句可直接发送给主 AI 的简短措辞。'
                )
                r_tail = f'{r_tail}\n{hs_note}' if r_tail else hs_note
            f_delta = bool(pending_ai_ids) or (route.mode == 'handin' and route.bypass_dedup)
            t_bound = (f'【已进入新轮次 {turn_id}（上一轮 {tr_obj.turn_id} 已结束，以下仅围绕本轮新进展核查，勿翻旧账）】' if (not rot and tr_obj.turn_id and tr_obj.turn_id != turn_id) else '')
            sa_sum = collector.format_subagent_delta(s.subagent_tracker, initial=rot, commit=False) if not is_draft else ''
            p_txt, st_sc, n_pull, u_surge, n_ft = self._build_observe_packet_surge_or_fallback(
                s=s, cid=cid, source_platform=source_platform, mode=route.mode, rotate=rot,
                turn_id=turn_id, facts=facts, active_ops=active_ops, all_disc=all_disc, new_disc=n_disc,
                editor_text=editor_text if eff_origin == 'draft' else None, global_probes=global_probes,
                runtime_tail=r_tail, force_delta=f_delta, turn_boundary=t_bound,
                subagent_summary=sa_sum, staged_cursor=st_cur, track_surge_cursor=tr_obj.surge_cursor,
            )
            return (tr_obj, m_track, rot, max_dt, use_tc, t_cur, st_cur, n_disc, n_imgs, u_hi_c, o_con, sa_sum, p_txt, st_sc, n_pull, u_surge, n_ft, ct_drift, cn_rx)

        (track, multi_track, rotate, max_delta_turns, use_track_cursor, target_cursor, staged_cursor,
         new_disc, new_images, use_handin_contract, obs_contract, subagent_summary,
         pkt, staged_surge_cursor, native_puller, used_surge, need_full_tail,
         cross_turn_drift, cn_regex_hit) = _prepare_attempt(locked_cdx_profile, locked_agy_profile, exec_provider)
        if not pkt.strip():
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'empty_packet', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not is_draft:
                s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
                if turn_id and track.tid is not None:
                    s.active_turn_id = turn_id
            s.obs_running = False; return
        if not route.bypass_dedup and self.store.has_done(cid, turn_id, pkt):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'dedup_has_done', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not is_draft and not multi_track:
                s.sent_disc_total = len(all_disc)
            s.obs_running = False; return
        start_data = {'platform': source_platform, 'exec_provider': exec_provider, 'model': model, 'effort': effort or 'follow', 'rotate': rotate, 'max_delta_turns': max_delta_turns, 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'handin_direction_contract': use_handin_contract, 'surge_native': used_surge, 'need_full_tail': need_full_tail, 'turn_boundary': bool(route.mode != 'draft' and not rotate and track.turn_id and track.turn_id != turn_id), 'urgent': urgent, 'since_last_realtime_s': since_last_realtime_s, 'packet_len': len(pkt), 'packet': pkt, 'global_probes_len': len(global_probes), 'cross_turn_drift': bool(cross_turn_drift), 'cn_regex_hit': bool(cn_regex_hit), 'project_memory_len': len(facts.get('project_memory') or ''), 'subagent_summary_len': len(subagent_summary), 'image_count': len(new_images), 'active_opinion_count': len(active_ops), 'new_disc_count': len(new_disc)}
        if exec_provider == 'Codex':
            start_data['codex_profile'] = locked_cdx_label
        trace_log.log_event('core', 'observe', 'observe_start', session_id=cid, turn_id=turn_id, trace_id=trace_id, data=start_data)
        self._begin_op(s)
        if self._is_fg(cid):
            self.emit(self.snapshot_state())
        obs_t0, ran_model_call = time.perf_counter(), False
        parser_ref = [StreamParser()]
        _stream_oid = lambda: parser_ref[0].target_id or oid
        try:
            while True:
                parser, pushed_focus, raw_chunks = StreamParser(), '', []
                parser_ref[0] = parser
                def _on_delta(chunk: str) -> None:
                    nonlocal pushed_focus
                    if gen != s.session_gen: return
                    cur_p = parser_ref[0]
                    raw_chunks.append(chunk); out = cur_p.feed(chunk)
                    if turn_id and s.tail.turn_id and turn_id != s.tail.turn_id: return
                    if cur_p.focus and cur_p.focus != pushed_focus:
                        pushed_focus = cur_p.focus; s.focus_label = cur_p.focus
                        if self._is_fg(cid): self.emit(self.snapshot_state())
                    if out and self._is_fg(cid):
                        self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': out, 'done': False, 'priority': cur_p.priority, 'stance': cur_p.stance, **stream_meta})
                try:
                    ch = await self._prepare_observe_channel(gen, s, track, exec_provider=exec_provider, is_draft=is_draft, multi_track=multi_track, rotate=rotate, model=model, effort=effort, obs_contract=obs_contract, turn_id=turn_id, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile)
                    if ch is None: return
                    text_in = pkt
                    ran_model_call = True
                    turn_res = await self._invoke_observe_channel(s, track, ch=ch, is_draft=is_draft, multi_track=multi_track, model=model, text_in=text_in, on_delta=_on_delta, images=new_images, effort=effort)
                    if gen != s.session_gen: return
                    if pool_plat == 'Codex':
                        self._account_last_used['Codex'] = locked_cdx_label
                    elif pool_plat == 'AGY':
                        self._account_last_used['AGY'] = locked_agy_profile or 'default'
                    elif pool_plat == 'Custom':
                        self._account_last_used['Custom'] = locked_custom_id
                    tr = turn_res if isinstance(turn_res, dict) else {}
                    collector.commit_cursor(target_cursor, staged_cursor)
                    track.surge_cursor.commit(staged_surge_cursor)
                    if not use_track_cursor:
                        collector.sync_cursor_from_tail(track.cursor, s.tail)
                    if subagent_summary and not is_draft:
                        collector.format_subagent_delta(s.subagent_tracker, initial=rotate, commit=True)
                    tail, parsed = parser.finish()
                    stale_turn, sent_bytes, extra_turns, need_read_meta = bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id), len(text_in.encode('utf-8')), 0, None
                    if parsed.action == 'need_read' and parsed.need_read and not stale_turn:
                        allow_next = (parsed.need_read.get('kind') == 'handles' and native_puller is not None)
                        parser = StreamParser(allow_need_read=allow_next)
                        parser_ref[0] = parser
                        aborted, tr, parser, tail, parsed, sent_bytes, extra_turns, need_read_meta, stale_turn = await self._run_need_read_followup(gen=gen, s=s, cid=cid, turn_id=turn_id, trace_id=trace_id, facts=facts, track=track, ch=ch, is_draft=is_draft, multi_track=multi_track, model=model, effort=effort, on_delta=_on_delta, parser=parser, raw_chunks=raw_chunks, tr=tr, parsed=parsed, sent_bytes=sent_bytes, obs_t0=obs_t0, native_puller=native_puller, parser_ref=parser_ref)
                        if aborted: return
                    elif parsed.action == 'need_read':
                        parsed, tail = ParseResult(action='silent', focus=parsed.focus, need_read_suppressed=True), ''
                    self._apply_observe_outcome(s=s, cid=cid, turn_id=turn_id, trace_id=trace_id, oid=oid, stream_oid=_stream_oid(), stream_meta=stream_meta, route=route, source_platform=source_platform, exec_provider=exec_provider, model=model, effort=effort, eff_origin=eff_origin, eff_audience=eff_audience, handin_forced=handin_forced, handin_sig=handin_sig, track=track, is_draft=is_draft, multi_track=multi_track, pkt=pkt, all_disc=all_disc, global_probes=global_probes, new_images=new_images, raw_chunks=raw_chunks, tr=tr, tail=tail, parsed=parsed, sent_bytes=sent_bytes, extra_turns=extra_turns, start_tool_count=start_tool_count, obs_t0=obs_t0, stale_turn=stale_turn, need_read_meta=need_read_meta, codex_profile=locked_cdx_label)
                    break
                except Exception as e:
                    if (
                        gen == s.session_gen
                        and pool_plat
                        and self.account_pools[pool_plat]['mode'] == 'rotate'
                        and _is_quota_or_rate_limit_error(e, exec_provider)
                    ):
                        cur_acc = locked_cdx_profile if pool_plat == 'Codex' else (locked_agy_profile if pool_plat == 'AGY' else locked_custom_id)
                        cd_dur = _cooldown_seconds_for_error(e, exec_provider, self.codex_cooldown_s)
                        cooled = self._mark_account_cooldown(pool_plat, cur_acc, duration_s=cd_dur)
                        tried_accounts.add(cooled)
                        await self._reset_channel(exec_provider, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile)
                        self._mirror_track_reset(s, track, tid=None, turn_id='', is_draft=is_draft, multi_track=multi_track)
                        next_acc = self._resolve_account(
                            pool_plat, s, primary_id=primary_custom_id, exclude=tried_accounts,
                            required_model=str(model or '') if pool_plat == 'Custom' else '',
                        )
                        if next_acc:
                            next_label = self._codex_profile_label(next_acc) if pool_plat == 'Codex' else str(next_acc)
                            trace_log.log_event(
                                'core', 'account_pool',
                                'codex_profile_rotated' if pool_plat == 'Codex' else 'account_rotated',
                                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                                data={
                                    'platform': pool_plat, 'from_profile': cooled, 'to_profile': next_label,
                                    'reason': 'quota_or_rate_limit', 'cooldown_s': cd_dur,
                                },
                            )
                            if pool_plat == 'Codex':
                                locked_cdx_profile = next_acc
                                locked_cdx_label = next_label
                            elif pool_plat == 'AGY':
                                locked_agy_profile = next_acc
                            else:
                                locked_custom_id = next_acc
                                exec_provider = f'Custom:{next_acc}'
                            (track, multi_track, rotate, max_delta_turns, use_track_cursor, target_cursor, staged_cursor,
                             new_disc, new_images, use_handin_contract, obs_contract, subagent_summary,
                             pkt, staged_surge_cursor, native_puller, used_surge, need_full_tail,
                             cross_turn_drift, cn_regex_hit) = _prepare_attempt(locked_cdx_profile, locked_agy_profile, exec_provider)
                            continue
                        trace_log.log_event(
                            'core', 'account_pool',
                            'codex_pool_exhausted' if pool_plat == 'Codex' else 'account_pool_exhausted',
                            session_id=cid, turn_id=turn_id, trace_id=trace_id,
                            data={'platform': pool_plat, 'tried_profiles': sorted(tried_accounts), 'mode': route.mode},
                        )
                        if route.mode == 'handin':
                            s.handin_pending = False; s.handin_since = 0.0
                        reason = self._pool_unavailable_reason(pool_plat, str(model or '') if pool_plat == 'Custom' else '')
                        s.focus_label = f'核对暂未完成：{reason}'
                        if self._is_fg(cid):
                            self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': '', 'done': True, **stream_meta})
                        break
                    raise
        except asyncio.CancelledError:
            trace_log.log_event('core', 'observe', 'observe_cancelled', session_id=cid, turn_id=turn_id, trace_id=trace_id, data={'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1)}); return
        except Exception as e:
            cdx_profile = locked_cdx_label if exec_provider == 'Codex' else None
            trace_log.log_event('core', 'observe', 'observe_error', session_id=cid, turn_id=turn_id, trace_id=trace_id, data={'error_type': type(e).__name__, 'error': str(e)[:400], 'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1), 'exec_provider': exec_provider, **({'codex_profile': cdx_profile} if exec_provider == 'Codex' else {})})
            if gen == s.session_gen:
                if route.mode == 'handin': s.handin_pending = False; s.handin_since = 0.0
                label, reset_thread, reset_channel = _classify_channel_error(e, provider=exec_provider, codex_profile=cdx_profile)
                if reset_thread:
                    self._mirror_track_reset(s, track, tid=None, turn_id='', is_draft=is_draft, multi_track=multi_track)
                if reset_channel:
                    await self._reset_channel(exec_provider, locked_cdx_profile, locked_agy_profile)
                s.focus_label = f'核对暂未完成：{label}'
                if self._is_fg(cid): self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': '', 'done': True, **stream_meta})
        finally:
            if gen == s.session_gen:
                if ran_model_call and route.mode in ('realtime', 'handin'): s.last_realtime_done_at = time.monotonic()
                s.obs_running = False; self._end_op(s)
                if self._is_fg(cid): self.emit(self.snapshot_state())
                elif self._background_risk_sig(self._conv_id()) != self._last_emitted_bg_sig:
                    snap = self.snapshot_state()
                    trace_log.log_event('core', 'observe', 'background_risks_changed', session_id=self._conv_id(), data={'background_risks': snap['status']['background_risks']})
                    self.emit(snap)

    async def handle_ask(self, msg: dict) -> None:
        prompt = str(msg.get('prompt') or '').strip()
        if not prompt:
            return
        if self._is_remote_mirror_active():
            tid_ui = str(msg.get('thread_id') or uuid.uuid4().hex[:10])
            oid = uuid.uuid4().hex[:10]
            self.emit({
                'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                'delta': '当前为公司端只读镜像，实时同步公司另想提醒；暂不支持跨机追问。',
                'done': True, 'priority': 'normal', 'stance': 'aligned',
            })
            return
        angle = str(msg.get('angle') or 'free')
        source = str(msg.get('source') or '')
        extra_meta = {'prompt': prompt, **({'source': source} if source else {})}
        slot = self._slot()
        cid = slot.session_id or self._conv_id()
        self._load_discussions_if_needed(cid, slot)
        tid_ui = str(msg.get('thread_id') or uuid.uuid4().hex[:10])
        disc = self.discussions.setdefault(cid, {}).setdefault(tid_ui, [])
        disc.append({'role': 'user', 'content': prompt})
        self._save_discussions(cid)
        oid = uuid.uuid4().hex[:10]
        gen = slot.session_gen
        dgen = slot.disc_gen
        def _ask_valid() -> bool:
            return gen == slot.session_gen and dgen == slot.disc_gen
        source_platform = slot.platform or self.session.get('platform', '')
        exec_provider, model, effort = self._resolve_task_route('consult', slot)
        ask_pool_plat = self._pool_platform(exec_provider)
        ask_primary_custom_id = self._custom_api_id(exec_provider) if ask_pool_plat == 'Custom' else ''
        locked_ask_acc: str | None = (
            self._resolve_account(
                ask_pool_plat, slot, primary_id=ask_primary_custom_id,
                required_model=str(model or '') if ask_pool_plat == 'Custom' else '',
            )
            if ask_pool_plat else None
        )
        locked_cdx_ask: str | None = locked_ask_acc if ask_pool_plat == 'Codex' else None
        locked_agy_ask: str | None = (locked_ask_acc or 'default') if ask_pool_plat == 'AGY' else None
        locked_custom_ask_id: str = str(locked_ask_acc or '') if ask_pool_plat == 'Custom' else ''
        if ask_pool_plat == 'Custom' and locked_custom_ask_id:
            exec_provider = f'Custom:{locked_custom_ask_id}'
        locked_cdx_ask_label = self._codex_profile_label(locked_cdx_ask) if ask_pool_plat == 'Codex' else ''
        trace_id = uuid.uuid4().hex[:12]
        ask_t0 = time.perf_counter()
        trace_log.log_event(
            'core', 'ask', 'ask_start',
            session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
            data={
                'source': source, 'angle': angle, 'prompt': prompt, 'thread_id': tid_ui,
                'platform': source_platform, 'exec_provider': exec_provider,
                **({'codex_profile': locked_cdx_ask_label} if exec_provider == 'Codex' and locked_cdx_ask_label else {}),
                'model': model or '', 'effort': effort or 'follow',
            },
        )
        is_custom_ask = self._is_custom_provider(exec_provider)
        if not model or source_platform not in ('Codex', 'AGY') or (exec_provider not in ('Codex', 'AGY') and not is_custom_ask):
            msg_txt = '自定义 API 未配置或已被删除，请在托盘「任务路由配置」中检查。' if is_custom_ask else '当前尚未绑定有效会话，请先切到 Codex 或 AGY 对话。'
            disc.append({'role': 'assistant', 'content': msg_txt, **extra_meta})
            self._save_discussions(cid)
            trace_log.log_event(
                'core', 'ask', 'ask_error',
                session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
                data={'source': source, 'angle': angle, 'prompt': prompt, 'error_type': 'custom_api_missing' if is_custom_ask else 'unbound', 'error': msg_txt},
            )
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
            return
        self._begin_op(slot)
        slot.ask_inflight += 1
        self._set_ask_inflight(+1, cid)
        if self._is_fg(cid):
            self.emit(self.snapshot_state())
        buf: list[str] = []
        pending_out = ''
        in_append = False

        consult_stance = 'diverge' if angle in ('oppose', 'reframe') else 'aligned'

        _consult_markers = (_PHRASING_MARKER, _APPEND_MARKER)
        def _flush_consult(final: bool) -> str:
            nonlocal pending_out, in_append
            if in_append:
                return ''
            idx = min((i for mk in _consult_markers if (i := pending_out.find(mk)) >= 0), default=-1)
            if idx >= 0:
                emit_txt = pending_out[:idx]
                pending_out = ''
                in_append = True
                return emit_txt
            if final:
                emit_txt = pending_out
                pending_out = ''
                return emit_txt
            hold = _safe_marker_hold(pending_out, _consult_markers)
            if hold == 0:
                emit_txt = pending_out
                pending_out = ''
                return emit_txt
            if len(pending_out) > hold:
                emit_txt = pending_out[:-hold]
                pending_out = pending_out[-hold:]
                return emit_txt
            return ''

        tried_ask_profiles: set[str] = set()
        try:
            if ask_pool_plat and self.account_pools[ask_pool_plat]['mode'] == 'rotate' and locked_ask_acc is None:
                raise RuntimeError(self._pool_unavailable_reason(ask_pool_plat, str(model or '') if ask_pool_plat == 'Custom' else ''))
            while True:
                buf.clear()
                pending_out = ''
                if ask_pool_plat == 'Codex' and locked_cdx_ask and (source_platform != 'Codex' or locked_cdx_ask != (slot.profile or None)):
                    consult_key_model = f'{model or ""}@{locked_cdx_ask}'
                elif ask_pool_plat == 'AGY' and locked_agy_ask and locked_agy_ask != 'default':
                    consult_key_model = f'{model or ""}@{locked_agy_ask}'
                else:
                    consult_key_model = str(model or '')
                consult_key = (exec_provider, consult_key_model)
                ctid = slot.consult_threads.get(tid_ui)
                if ctid is not None and slot.consult_meta.get(tid_ui) not in (None, consult_key):
                    ctid = None
                ask_images: list[dict] = []
                def _on_delta(chunk: str) -> None:
                    nonlocal pending_out
                    if not _ask_valid():
                        return
                    buf.append(chunk)
                    pending_out += chunk
                    if out := _flush_consult(False):
                        if self._is_fg(cid):
                            self.emit({
                                'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                                'delta': out, 'done': False, 'priority': 'normal', 'stance': consult_stance,
                            })

                def _build_consult_query(*, is_initial: bool) -> tuple[str, collector.PacketCursor, surge_models.TrackCursor, list[dict]]:
                    facts_q = self._backfill_sticky_doc_root(slot, collector.collect_facts(slot.cwd, slot.tail))
                    active_ops_q = self.store.list_sorted(cid)
                    if is_initial:
                        staged_c = collector.PacketCursor()
                        staged_sc = surge_models.TrackCursor()
                        imgs_q = list(slot.tail.image_items[-2:])
                    else:
                        prev_c, prev_sc = slot.consult_cursors.get(tid_ui) or (collector.PacketCursor(), surge_models.TrackCursor())
                        staged_c = collector.clone_cursor(prev_c)
                        staged_sc = prev_sc.clone()
                        imgs_q = list(slot.tail.image_items[staged_c.sent_image_count:])
                    ctx_q, staged_sc, _np, _us, _nft = self._build_observe_packet_surge_or_fallback(
                        s=slot, cid=cid, source_platform=source_platform, mode='consult', rotate=is_initial,
                        turn_id=slot.tail.turn_id, facts=facts_q, active_ops=active_ops_q,
                        all_disc=[], new_disc=[], editor_text=None, global_probes='',
                        runtime_tail='', force_delta=is_initial, turn_boundary='', subagent_summary='',
                        staged_cursor=staged_c, track_surge_cursor=staged_sc,
                    )
                    if is_initial:
                        return f"【视角】{angle}\n\n{ctx_q}\n\n【用户提问】\n{prompt}", staged_c, staged_sc, imgs_q
                    if ctx_q.strip():
                        return f"【视角】{angle}\n\n【自上次询问以来的最新进展】\n{ctx_q}\n\n【用户追问】\n{prompt}", staged_c, staged_sc, imgs_q
                    return f"【视角】{angle}\n\n【用户追问】\n{prompt}", staged_c, staged_sc, imgs_q

                try:
                    ch = await self._ensure_channel(exec_provider, slot, codex_profile=locked_cdx_ask, agy_profile=locked_agy_ask)
                    if ch is None:
                        raise RuntimeError('自定义 API 未配置或已被删除')
                    is_init_q = ctid is None
                    if is_init_q:
                        ctid = await ch.open_thread(model, CONSULT_CONTRACT, effort=effort)
                        if _ask_valid():
                            slot.consult_threads[tid_ui] = ctid
                            slot.consult_meta[tid_ui] = consult_key
                    full_q, staged_c_q, staged_sc_q, ask_images = _build_consult_query(is_initial=is_init_q)
                    ask_res = await ch.run_turn(ctid, model, full_q, _on_delta, effort=effort, images=ask_images)
                    if ask_pool_plat == 'Codex':
                        self._account_last_used['Codex'] = locked_cdx_ask_label
                    elif ask_pool_plat == 'AGY':
                        self._account_last_used['AGY'] = locked_agy_ask or 'default'
                    elif ask_pool_plat == 'Custom':
                        self._account_last_used['Custom'] = locked_custom_ask_id
                    break
                except Exception as e_ask:
                    if (
                        _ask_valid()
                        and ask_pool_plat
                        and self.account_pools[ask_pool_plat]['mode'] == 'rotate'
                        and _is_quota_or_rate_limit_error(e_ask, exec_provider)
                    ):
                        cur_ask_acc = locked_cdx_ask if ask_pool_plat == 'Codex' else (locked_agy_ask if ask_pool_plat == 'AGY' else locked_custom_ask_id)
                        cd_dur_ask = _cooldown_seconds_for_error(e_ask, exec_provider, self.codex_cooldown_s)
                        cooled = self._mark_account_cooldown(ask_pool_plat, cur_ask_acc, duration_s=cd_dur_ask)
                        tried_ask_profiles.add(cooled)
                        await self._reset_channel(exec_provider, codex_profile=locked_cdx_ask, agy_profile=locked_agy_ask)
                        slot.consult_threads.pop(tid_ui, None)
                        slot.consult_meta.pop(tid_ui, None)
                        slot.consult_cursors.pop(tid_ui, None)
                        next_acc = self._resolve_account(
                            ask_pool_plat, slot, primary_id=ask_primary_custom_id, exclude=tried_ask_profiles,
                            required_model=str(model or '') if ask_pool_plat == 'Custom' else '',
                        )
                        if next_acc:
                            next_label = self._codex_profile_label(next_acc) if ask_pool_plat == 'Codex' else str(next_acc)
                            trace_log.log_event(
                                'core', 'account_pool',
                                'codex_profile_rotated' if ask_pool_plat == 'Codex' else 'account_rotated',
                                session_id=cid, turn_id=slot.tail.turn_id, trace_id=trace_id,
                                data={
                                    'platform': ask_pool_plat, 'from_profile': cooled, 'to_profile': next_label,
                                    'reason': 'quota_or_rate_limit', 'track': 'consult', 'cooldown_s': cd_dur_ask,
                                },
                            )
                            if ask_pool_plat == 'Codex':
                                locked_cdx_ask = next_acc
                                locked_cdx_ask_label = next_label
                            elif ask_pool_plat == 'AGY':
                                locked_agy_ask = next_acc
                            else:
                                locked_custom_ask_id = next_acc
                                exec_provider = f'Custom:{next_acc}'
                            continue
                        trace_log.log_event(
                            'core', 'account_pool',
                            'codex_pool_exhausted' if ask_pool_plat == 'Codex' else 'account_pool_exhausted',
                            session_id=cid, turn_id=slot.tail.turn_id, trace_id=trace_id,
                            data={'platform': ask_pool_plat, 'tried_profiles': sorted(tried_ask_profiles), 'track': 'consult'},
                        )
                        raise RuntimeError(self._pool_unavailable_reason(ask_pool_plat, str(model or '') if ask_pool_plat == 'Custom' else '')) from e_ask
                    raise
            if not _ask_valid():
                return
            ar = ask_res if isinstance(ask_res, dict) else {}
            if (new_tid := (ar.get('tid') or ar.get('sid'))) and new_tid != ctid:
                slot.consult_threads[tid_ui] = new_tid
                slot.consult_meta[tid_ui] = consult_key
            slot.consult_cursors[tid_ui] = (staged_c_q, staged_sc_q)
            if tail := _flush_consult(True):
                if self._is_fg(cid):
                    self.emit({
                        'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                        'delta': tail, 'done': False, 'priority': 'normal', 'stance': consult_stance,
                    })
            reply = ''.join(buf).strip()
            parts = re.split(r'\n---(PHRASING|APPEND)---\s*\n?', reply)
            body = parts[0].strip()
            phrasing, append = '', ''
            for i in range(1, len(parts) - 1, 2):
                if parts[i] == 'PHRASING':
                    phrasing = parts[i + 1].strip()
                elif parts[i] == 'APPEND':
                    append = parts[i + 1].strip()
            eff_phrasing = phrasing or append
            linked_oid = None
            if eff_phrasing:
                summary = body.split('\n', 1)[0].strip()
                self.store.apply(cid, slot.tail.turn_id, 'consult', ParseResult('opinion', oid, 'normal', summary, body, [], eff_phrasing, draft_phrasing=eff_phrasing), oid=oid, origin='consult', audience='user')
                linked_oid = oid
            disc.append({'role': 'assistant', 'content': body, **({'opinion_id': linked_oid} if linked_oid else {}), **extra_meta})
            self._save_discussions(cid)
            ttft_ms = round(float(ar['ttft']) * 1000, 1) if isinstance(ar.get('ttft'), (int, float)) else None
            total_ms = round((float(ar['total']) if isinstance(ar.get('total'), (int, float)) else (time.perf_counter() - ask_t0)) * 1000, 1)
            trace_log.log_event(
                'core', 'ask', 'ask_done',
                session_id=cid, turn_id=slot.tail.turn_id, opinion_id=linked_oid or oid, trace_id=trace_id,
                data={
                    'source': source, 'angle': angle, 'prompt': prompt, 'reply': body,
                    'model': model or '', 'effort': effort or 'follow', 'platform': source_platform, 'exec_provider': exec_provider,
                    **({'codex_profile': locked_cdx_ask_label} if exec_provider == 'Codex' else {}),
                    'linked_opinion_id': linked_oid or '', 'draft_phrasing': eff_phrasing, 'suggested_append': eff_phrasing,
                    'ttft_ms': ttft_ms, 'total_ms': total_ms, 'usage': ar.get('usage') or {},
                    'image_count': int(ar.get('image_count', len(ask_images))),
                    'image_fallback': bool(ar.get('image_fallback', False)),
                    'transient_retry': bool(ar.get('transient_retry', False)),
                },
            )
            if cid in self.slots:
                slot.main_dirty = True
                self._mark_dirty(slot)
            if self._is_fg(cid):
                self.emit({
                    'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                    'delta': '', 'done': True, 'priority': 'normal', 'stance': consult_stance,
                })
        except asyncio.CancelledError:
            return
        except Exception as e:
            cdx_profile_err = locked_cdx_ask_label if exec_provider == 'Codex' else None
            trace_log.log_event(
                'core', 'ask', 'ask_error',
                session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
                data={
                    'source': source, 'angle': angle, 'prompt': prompt,
                    'error_type': type(e).__name__, 'error': str(e)[:400],
                    'exec_provider': exec_provider,
                    **({'codex_profile': cdx_profile_err} if exec_provider == 'Codex' and cdx_profile_err else {}),
                },
            )
            if _ask_valid():
                label, reset_thread, reset_channel = _classify_channel_error(e, provider=exec_provider, codex_profile=cdx_profile_err, max_len=160)
                if reset_thread:
                    slot.consult_threads.pop(tid_ui, None)
                    slot.consult_meta.pop(tid_ui, None)
                    slot.consult_cursors.pop(tid_ui, None)
                if reset_channel:
                    await self._reset_channel(exec_provider, locked_cdx_ask, locked_agy_ask)
                disc.append({'role': 'assistant', 'content': f'本次讨论未完成：{label}', **extra_meta})
                self._save_discussions(cid)
                if self._is_fg(cid):
                    self.emit({'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui, 'delta': '', 'done': True})
        finally:
            slot.ask_inflight = max(0, slot.ask_inflight - 1)
            self._set_ask_inflight(-1, cid)
            if gen == slot.session_gen:
                self._end_op(slot)
                if self._is_fg(cid):
                    self.emit(self.snapshot_state())
                elif self._background_risk_sig(self._conv_id()) != self._last_emitted_bg_sig:
                    snap = self.snapshot_state()
                    trace_log.log_event(
                        'core', 'observe', 'background_risks_changed',
                        session_id=self._conv_id(),
                        data={'background_risks': snap['status']['background_risks']},
                    )
                    self.emit(snap)


async def run_stdio_loop() -> None:
    def emit(obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
        sys.stdout.flush()
    trace_log.log_event('core', 'lifecycle', 'engine_start', data={'log_level': trace_log.get_log_level()})
    engine = CompanionEngine(emit)
    try:
        engine.discover_background_sessions()
    except Exception:
        pass
    emit(engine.snapshot_state())
    pending: set[asyncio.Task] = set()
    stop_poll = asyncio.Event()

    async def _poll_loop() -> None:
        while not stop_poll.is_set():
            try:
                await asyncio.wait_for(stop_poll.wait(), timeout=POLL_INTERVAL_S)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await engine.poll_tick()
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    poll_task = asyncio.create_task(_poll_loop())
    loop = asyncio.get_running_loop()
    try:
        while raw := await loop.run_in_executor(None, sys.stdin.readline):
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            mtype = msg.get('type')
            if mtype == 'control':
                engine.handle_control(msg)
            elif mtype == 'snapshot':
                await engine.bind_snapshot(msg)
            elif mtype == 'adopt':
                engine.handle_adopt(msg)
            elif mtype == 'complete_accept':
                engine.handle_complete_accept(msg)
            elif mtype == 'review_draft':
                engine.handle_review_draft(msg)
            elif mtype == 'undo':
                engine.handle_undo(msg)
            elif mtype == 'ask':
                task = asyncio.create_task(engine.handle_ask(msg))
                pending.add(task)
                task.add_done_callback(pending.discard)
    finally:
        stop_poll.set()
        poll_task.cancel()
        await asyncio.gather(poll_task, return_exceptions=True)
        for ch in list(engine.custom_channels.values()):
            try:
                ch.abort()
            except Exception:
                pass
        slot_tasks = [s.obs_task for s in engine.slots.values() if s.obs_task and not s.obs_task.done()]
        all_tasks = list(pending) + list(engine._bg_tasks) + slot_tasks
        if all_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*all_tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
        for ch in list(engine.codex_channels.values()) + list(engine.custom_channels.values()) + ([engine.agy] if engine.agy is not None else []):
            try:
                await ch.close()
            except Exception:
                pass
        engine.close_mirror()
        trace_log.log_event('core', 'lifecycle', 'engine_stop', session_id=engine._conv_id(), data={'slot_count': len(engine.slots)})


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(run_stdio_loop())
