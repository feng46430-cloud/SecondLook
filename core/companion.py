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
from typing import Any, Callable
import uuid

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from channels import AGY_ASK_IDLE_TIMEOUT_S, AgyChannel, CODEX_ASK_IDLE_TIMEOUT_S, CodexChannel, OpenAICompatChannel
import agy_native, codex_native, collector, locator, nudge_hook, remote_mirror, surge_compiler, surge_models, surge_prompts, trace_log

_NATIVE_SOURCE_LOADERS: dict[str, Callable[..., surge_models.NativeSnapshot | None]] = {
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
SESSION_IDLE_RETIRE_S = 3600.0
SUBAGENT_DISCOVER_INTERVAL_S = 3.0
SUBAGENT_URGENT_MERGE_S = 3.0
SUBAGENT_URGENT_MIN_INTERVAL_S = 15.0
DEFAULT_DISCUSSIONS_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SecondLook' / 'discussions'
TASK_ROUTE_MODES = ('realtime', 'handin', 'draft', 'polish', 'consult')
PLATFORM_BUCKETS = ('AGY', 'Codex')
_MENTION_SEPS = '，,：:、'

_HIGH_RISK_TOOL_NAME_RE = collector._HIGH_RISK_TOOL_NAME_RE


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


def _http_status_code(e: BaseException) -> int | None:
    sc = getattr(e, 'status_code', None)
    return sc if isinstance(sc, int) and not isinstance(sc, bool) else None


def _classify_channel_error(
    e: BaseException, *, provider: str = '', codex_profile: str | None = None, max_len: int = 28,
) -> tuple[str, bool, bool]:
    """Return (user_label, reset_thread, reset_channel). Only persistent/unknown errors reset thread."""
    is_custom = str(provider or '').lower().startswith('custom:')
    status_code = _http_status_code(e)
    err_cls = type(e).__name__
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or err_cls == 'APITimeoutError':
        if is_custom or err_cls == 'APITimeoutError':
            return '响应超时，稍后自动重试', False, False
        is_agy = provider == 'AGY'
        raw_t = ' '.join(str(e or '').split())
        if max_len > 28 and raw_t:
            return (raw_t if len(raw_t) <= max_len else raw_t[:max_len - 1] + '…'), is_agy, is_agy
        return ('响应超时，通道已重置' if is_agy else '响应超时，稍后自动重试'), is_agy, is_agy
    if is_custom:
        if status_code == 401:
            return '第三方接口鉴权失败，请检查密钥', True, True
        if status_code == 403:
            return '第三方接口拒绝访问(403)', False, False
        if status_code == 404:
            return '第三方接口或模型不可用(404)', False, False
        if status_code == 429:
            return '请求过于频繁，稍后自动重试', False, False
        if status_code is not None and 500 <= status_code < 600:
            return f'上游服务异常({status_code})，稍后自动重试', False, False
        if status_code is not None:
            return f'请求失败({status_code})', True, False
        raw_sentinel = str(e or '').strip()
        if raw_sentinel == 'custom_api_missing_base_url':
            return '自定义接口地址未配置', True, False
        if raw_sentinel in _CHANNEL_ERR_TOKENS:
            return '通道已断开，等待重连', True, True
        if err_cls == 'APIConnectionError':
            return '网络连接失败，稍后自动重试', False, False
        return '请求失败', True, bool(getattr(e, 'channel_reset', False))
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


def _log_error_fields(e: BaseException, *, provider: str = '', label: str = '') -> dict[str, object]:
    sc = _http_status_code(e)
    out: dict[str, object] = {'error_type': type(e).__name__}
    if sc is not None:
        out['status_code'] = sc
    if (
        str(provider or '').lower().startswith('custom:')
        or sc is not None
        or type(e).__module__.startswith('openai')
    ):
        out['error'] = label or _classify_channel_error(e, provider=provider or 'Custom:')[0]
    else:
        out['error'] = str(e)
    return out


def _is_quota_or_rate_limit_error(e: BaseException, provider: str = '') -> bool:
    low = str(e or '').lower()
    prov = str(provider or '').lower()
    if prov.startswith('custom:'):
        sc = _http_status_code(e)
        if sc is not None:
            return sc in (429, 503)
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
    haystack = str(ev.get('target') or ev.get('summary') or '')
    return bool(_HIGH_RISK_TOOL_NAME_RE.search(name) or surge_models.is_high_risk_text(haystack))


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


OBSERVE_CONTRACT = surge_prompts.REALTIME_CONTRACT
HANDIN_OBSERVE_CONTRACT = surge_prompts.HANDIN_CONTRACT
DRAFT_OBSERVE_CONTRACT = surge_prompts.DRAFT_CONTRACT
POLISH_CONTRACT = surge_prompts.POLISH_CONTRACT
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
    retract_ids: list[str] = field(default_factory=list)
    retract_reasons: dict[str, str] = field(default_factory=dict)


class StreamParser:
    """Zero-flicker parser buffering only potential control/marker prefixes for instant short-text emission."""
    _MARKERS = ('\n---QUOTE---', '\n---PHRASING---', '\n---APPEND---')
    _HEAD_PREFIXES = ('SILENT', 'RETRACT', 'RISK:', 'NUDGE:', 'UPDATE ', 'DIVERGE:')
    _RETRACT_LINE_RE = re.compile(
        r'^RETRACT\s+([A-Za-z0-9_-]+)(?:[\s,，:：]+(resolved|obsolete|superseded|self_corrected))?[\s.。,，;；:：!！`*_~]*$',
        re.I,
    )
    _FOCUS_LINE_RE = re.compile(r'^FOCUS\s*[:：]\s*(.+)$', re.I)
    _FOCUS_START_RE = re.compile(r'^FOCUS\s*[:：]', re.I)
    _SILENT_LINE_RE = re.compile(r'^SILENT(?:[\s:：\-—.,。！!~`*_]+(.*))?$')
    _MEANINGFUL_TEXT_RE = re.compile(r'[\u4e00-\u9fffA-Za-z]')

    def __init__(self) -> None:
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
    """Append-only immutable opinion ledger: updates and retracts append independent records referencing ref_id."""
    _NUDGE_PHASE_ORDER = {'sent': 1, 'received': 2, 'checking': 3}
    _NUDGE_TERMINAL_FAIL_PHASES = frozenset(('expired', 'dropped', 'evicted'))

    def __init__(self) -> None:
        self._items: dict[str, dict[str, dict]] = {}
        self.rejected: dict[str, list[str]] = {}
        self.done_keys: set[tuple[str, str, str]] = set()

    def apply(self, conv_id: str, turn_id: str, track: str, res: ParseResult, oid: str | None = None, origin: str | None = None, audience: str = 'user', source_track: str = '') -> dict | None:
        bucket = self._items.setdefault(conv_id, {})
        if res.action == 'silent':
            return None
        if res.action == 'retract' and res.target_id:
            self.retract(
                conv_id, res.target_id, source_track=source_track,
                reason=str(res.retract_reasons.get(res.target_id) or ''),
                turn_id=turn_id,
            )
            return None
        eff_origin = origin or ('consult' if track == 'consult' else 'main')
        eff_audience = 'ai' if audience == 'ai' else 'user'
        eff_source_track = nudge_hook.norm_source_track(source_track)
        eff_ref_id = str(res.target_id or '')
        clean_summary = _clean_plain_line(res.summary)
        lead, norm_body = _split_lead_and_body(res.body)
        # Hard backend switch: AI-directed mid-execution nudges never carry adoptable phrasing.
        eff_phrasing = '' if eff_audience == 'ai' else (res.draft_phrasing or res.suggested_append or '').strip()
        key = oid or uuid.uuid4().hex[:10]
        existing = bucket.get(key)
        if existing is not None:
            if (
                existing.get('kind', 'opinion') == 'opinion'
                and existing.get('track') == track
                and existing.get('origin') == eff_origin
                and existing.get('audience', 'user') == eff_audience
                and existing.get('source_track', '') == eff_source_track
                and existing.get('turn_id') == turn_id
                and existing.get('priority') == res.priority
                and existing.get('stance') == res.stance
                and existing.get('summary') == clean_summary
                and existing.get('body') == norm_body
                and existing.get('quotes') == res.quotes
                and str(existing.get('ref_id') or '') == eff_ref_id
                and (existing.get('draft_phrasing') or existing.get('suggested_append') or '') == eff_phrasing
            ):
                # Identical record: return existing without changing revision or nudge_status.
                return existing
            # Never overwrite an existing record: allocate a fresh unique ID.
            while key in bucket:
                key = uuid.uuid4().hex[:10]
        rec = {
            'opinion_id': key, 'kind': 'opinion', 'track': track, 'origin': eff_origin, 'audience': eff_audience,
            'source_track': eff_source_track,
            'turn_id': turn_id, 'priority': res.priority,
            'stance': res.stance, 'revision': uuid.uuid4().hex[:8],
            'summary': clean_summary, 'lead': lead, 'body': norm_body,
            'quotes': res.quotes, 'anchor_rect': None,
            'draft_phrasing': eff_phrasing,
            'suggested_append': eff_phrasing, 'can_adopt': bool(eff_phrasing),
            'updated_at': time.time(),
        }
        if eff_ref_id:
            rec['ref_id'] = eff_ref_id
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
        if not rec or rec.get('kind') == 'deny':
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

    def retract(
        self,
        conv_id: str,
        opinion_id: str | None,
        *,
        source_track: str = '',
        reason: str = '',
        turn_id: str = '',
        deny_id: str | None = None,
    ) -> dict | None:
        """Append an immutable deny record referencing opinion_id; never mutates or deletes the target card."""
        if not opinion_id:
            return None
        bucket = self._items.setdefault(conv_id, {})
        existing = bucket.get(opinion_id)
        if existing is None or existing.get('kind') == 'deny':
            return None
        b = str(deny_id or uuid.uuid4().hex[:10])
        while b in bucket:
            b = uuid.uuid4().hex[:10]
        deny_rec = {
            'opinion_id': b,
            'kind': 'deny',
            'ref_id': str(opinion_id),
            'source_track': nudge_hook.norm_source_track(source_track),
            'reason': str(reason or '').strip(),
            'turn_id': str(turn_id or existing.get('turn_id') or ''),
            'origin': str(existing.get('origin') or 'main'),
            'track': str(existing.get('track') or 'observe'),
            'updated_at': time.time(),
        }
        bucket[b] = deny_rec
        return deny_rec

    def dismiss(self, conv_id: str, opinion_id: str) -> bool:
        if rec := self._items.get(conv_id, {}).pop(opinion_id, None):
            lst = self.rejected.setdefault(conv_id, [])
            if rec.get('summary') and rec['summary'] not in lst:
                lst.append(rec['summary'])
                del lst[:-10]
            return True
        return False

    def list_sorted(self, conv_id: str, *, current_turn_id: str = '', include_denied: bool = False) -> list[dict]:
        bucket = self._items.get(conv_id, {})
        vals = list(bucket.values())
        self_denied_ids: set[str] = set()
        cross_denies_by_ref: dict[str, list[dict]] = {}
        for r in vals:
            if r.get('kind') != 'deny':
                continue
            ref = str(r.get('ref_id') or '')
            target = bucket.get(ref)
            if not target:
                continue
            d_track = nudge_hook.norm_source_track(r.get('source_track'))
            c_track = nudge_hook.norm_source_track(target.get('source_track'))
            # Only same-track deny hides a card from the active panel; cross-track deny stays as annotation.
            if not d_track or not c_track or d_track == c_track:
                self_denied_ids.add(ref)
            else:
                cross_denies_by_ref.setdefault(ref, []).append({
                    'opinion_id': str(r.get('opinion_id') or ''),
                    'source_track': d_track,
                    'reason': str(r.get('reason') or ''),
                    'turn_id': str(r.get('turn_id') or ''),
                    'updated_at': float(r.get('updated_at') or 0.0),
                })
        cards: list[dict] = []
        for r in vals:
            if r.get('kind') == 'deny':
                continue
            oid_str = str(r.get('opinion_id') or '')
            if not include_denied and oid_str in self_denied_ids:
                continue
            denies = cross_denies_by_ref.get(oid_str)
            if denies:
                sorted_denies = sorted(denies, key=lambda d: d['updated_at'])
                cards.append({**r, 'denies': sorted_denies})
            else:
                cards.append(r)
        if current_turn_id:
            return sorted(
                cards,
                key=lambda x: (
                    0 if (x.get('turn_id') == current_turn_id or x.get('track') == 'consult') else 1,
                    0 if x.get('priority') == 'risk' else 1,
                    -x['updated_at'],
                ),
            )
        return sorted(cards, key=lambda x: (0 if x.get('priority') == 'risk' else 1, -x['updated_at']))

    def list_ledger(self, conv_id: str, *, origin: str | None = None, turn_id: str = '') -> list[dict]:
        """Return append-only observe ledger records for prompt rendering, closing ref_id/deny links across turns."""
        bucket = self._items.get(conv_id, {})
        if not bucket:
            return []
        seed_ids = {
            oid for oid, r in bucket.items()
            if r.get('track') != 'consult'
            and (origin is None or r.get('origin') == origin)
            and (not turn_id or r.get('turn_id') == turn_id)
        }
        closed = set(seed_ids)
        queue = list(seed_ids)
        while queue:
            cur_id = queue.pop()
            cur = bucket.get(cur_id)
            if not cur:
                continue
            ref = str(cur.get('ref_id') or '')
            if ref and ref in bucket and ref not in closed:
                closed.add(ref)
                queue.append(ref)
        for oid, r in bucket.items():
            if r.get('kind') == 'deny' and str(r.get('ref_id') or '') in closed:
                closed.add(oid)
        out = [r for oid, r in bucket.items() if oid in closed]
        out.sort(key=lambda x: float(x.get('updated_at') or 0.0))
        return out

    def has_done(self, conv_id: str, turn_id: str, packet: str) -> bool:
        return (conv_id, turn_id, hashlib.sha256(packet.encode('utf-8')).hexdigest()) in self.done_keys

    def mark_done(self, conv_id: str, turn_id: str, packet: str) -> None:
        self.done_keys.add((conv_id, turn_id, hashlib.sha256(packet.encode('utf-8')).hexdigest()))

    def purge_turns(self, conv_id: str, invalidated_turn_ids: set[str]) -> list[str]:
        """Remove observe records, dependent denies, and done_keys belonging to rolled-back turns."""
        if not invalidated_turn_ids:
            return []
        bucket = self._items.get(conv_id)
        removed_ids: list[str] = []
        if bucket:
            removed_set: set[str] = set()
            for oid, rec in list(bucket.items()):
                if rec.get('track') == 'consult':
                    continue
                if str(rec.get('turn_id') or '') in invalidated_turn_ids:
                    removed_set.add(oid)
            # Also drop deny records whose target was purged on the rolled-back branch.
            changed = True
            while changed:
                changed = False
                for oid, rec in list(bucket.items()):
                    if oid in removed_set:
                        continue
                    if rec.get('kind') == 'deny' and str(rec.get('ref_id') or '') in removed_set:
                        removed_set.add(oid)
                        changed = True
            for oid in removed_set:
                bucket.pop(oid, None)
                removed_ids.append(oid)
            if not bucket:
                self._items.pop(conv_id, None)
        self.done_keys = {
            k for k in self.done_keys
            if not (k[0] == conv_id and k[1] in invalidated_turn_ids)
        }
        return removed_ids

    def purge_conversation(self, conv_id: str) -> None:
        """Drop live opinion cards while preserving lightweight rejected directions and done_keys."""
        self._items.pop(conv_id, None)

    def retire_conversation(self, conv_id: str) -> None:
        """Fully retire an idle conversation, reclaiming done_keys while preserving lightweight rejected directions."""
        self._items.pop(conv_id, None)
        self.done_keys = {k for k in self.done_keys if k[0] != conv_id}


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
    'handin': RouteSpec('handin', 'main', 'ai', True, False, True, True),
    'draft': RouteSpec('draft', 'draft', 'user', False, True, False, False),
    'polish': RouteSpec('polish', 'polish', 'user', False, True, True, True),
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
    account_id: str = ''
    tid: str | None = None
    turn_id: str | None = None
    turns: int = 0
    bytes: int = 0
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
    active_turn_id: str | None = None
    draft_seq: int = 0
    obs_tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    obs_dirty: bool = False
    dirty_since: float = 0.0
    last_editor_text: str = ''
    main_dirty: bool = False
    editor_dirty: bool = False
    last_stat: tuple[int, int] | None = None
    _focus_text: str = ''
    focus_errors: dict[str, str] = field(default_factory=dict)

    @property
    def focus_label(self) -> str:
        return next(iter(self.focus_errors.values()), '') or self._focus_text

    @focus_label.setter
    def focus_label(self, v: str) -> None:
        self._focus_text = v
    active_ops: int = 0
    consult_threads: dict[str, str] = field(default_factory=dict)
    consult_meta: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    consult_cursors: dict[str, surge_models.TrackCursor] = field(default_factory=dict)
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
    handin_mid_dirty: bool = False
    draft_mid_dirty: bool = False
    auto_discovered: bool = False
    dirty_high_signal: bool = False
    dirty_urgent: bool = False
    post_compaction_pending: bool = False
    last_realtime_done_at: float = 0.0
    last_tool_update_seq: int = 0
    last_edit_at: float = 0.0
    last_activity_at: float = field(default_factory=time.monotonic)
    sent_nudge_meta: dict[str, dict] = field(default_factory=dict)
    subagent_tracker: collector.SubagentTracker = field(default_factory=collector.SubagentTracker)
    subagent_urgent: bool = False
    subagent_urgent_since: float = 0.0
    last_subagent_wake_at: float = 0.0
    native_cache: dict = field(default_factory=dict)
    _receipt_scan_path: str = ''
    _receipt_scan_offset: int = 0
    _receipt_scan_ids: set[str] = field(default_factory=set)
    branch_anchors: tuple[tuple[str, str], ...] = ()
    branch_epoch: int = 0
    _last_codex_db_stat: tuple | None = None
    last_draft_idea_sig: tuple[int, int] | None = None
    polish_task: asyncio.Task | None = None
    polish_req_id: str = ''

    @property
    def obs_running(self) -> bool:
        return any(not t.done() for t in self.obs_tasks.values())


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
        self._mirror_ledger_chunks: dict[str, dict[int, list[dict]]] = {}
        self._mirror_ledger_entries: dict[str, list[dict]] = {}
        self._mirror_watch_sig: tuple[int, int] | None = None
        self._loaded_disc_cids: set[str] = set()
        self._inflight_ask_count: int = 0
        self.store = OpinionStore()
        self.paused = False
        self.quiet = False
        self.session: dict = {'id': '', 'title': '', 'platform': '', 'bound': False}
        self._default_slot = SessionSlot(session_id='')
        self._mirror_slots: dict[str, SessionSlot] = {}
        self.slots: dict[str, SessionSlot] = {}
        self.discussions: dict[str, dict[str, list[dict]]] = {}
        self.receipts: dict[str, str] = {}
        self._ime_composing = False
        self._last_emitted_bg_risk = False
        self._last_emitted_bg_sig: tuple = ()
        self._last_emitted_fleet_sig: tuple | None = None
        self._seen_risks: set[tuple[str, str, str]] = set()
        self._pending_mention: str | None = None
        self._mention_since = 0.0
        self._last_sent_mention = ''
        self.codex_channels: dict[str | None, CodexChannel] = {}
        self.agy_channels: dict[str, AgyChannel] = {}
        self.custom_apis: dict[str, dict] = {}
        self.custom_channels: dict[str, OpenAICompatChannel] = {}
        self._closing_channels: list[Any] = []
        self._bg_tasks: set[asyncio.Task] = set()
        self._recent_risk_history: list[dict] = []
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
        try:
            _agy_cli = locator.agy_cli_path() or ''
        except (ValueError, OSError):
            _agy_cli = ''
        try:
            _codex_cli = locator.codex_cli_path() or ''
        except (ValueError, OSError):
            _codex_cli = ''
        self._cli_paths: dict[str, str] = {
            'AGY': _agy_cli,
            'Codex': _codex_cli,
        }
        self._agy_accounts_root: str = str(locator.agy_accounts_root())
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
                items.append({
                    'ts': ts,
                    'session_id': str(ev.get('session_id') or ''),
                    'cwd': str(data.get('cwd') or ''),
                    'project_root': str(data.get('project_root') or ''),
                    'files': list(data.get('files') or ()),
                    'summary': summary,
                })
            self._recent_risk_history = items[-64:]
        except Exception:
            pass

    def _record_recent_risk(
        self,
        cwd: str,
        files: set[str],
        summary: str,
        *,
        session_id: str = '',
        project_root: str = '',
    ) -> None:
        if not summary:
            return
        self._recent_risk_history.append({
            'ts': time.time(),
            'session_id': session_id or '',
            'cwd': cwd or '',
            'project_root': project_root or '',
            'files': sorted(files),
            'summary': summary,
        })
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

    @staticmethod
    def _norm_codex_key(profile: str | None) -> str:
        raw = str(profile or '').strip()
        if not raw or raw.lower() == 'default':
            return '.codex'
        return locator.codex_account(raw) or raw

    def _mirror_slot(self, remote_cid: str) -> SessionSlot:
        key = str(remote_cid or '').strip()
        if not key:
            return self._default_slot
        ms = self._mirror_slots.get(key)
        if ms is None:
            ms = SessionSlot(session_id=key)
            self._mirror_slots[key] = ms
        return ms

    def _all_channels(self) -> list[Any]:
        return (
            list(self.codex_channels.values())
            + list(self.agy_channels.values())
            + list(self.custom_channels.values())
            + list(self._closing_channels)
        )

    @property
    def codex(self) -> CodexChannel | None:
        eff = self._norm_codex_key(self._slot().profile)
        ch = self.codex_channels.get(eff)
        if ch is None and eff == '.codex':
            ch = self.codex_channels.get(None)
        return ch

    @codex.setter
    def codex(self, ch: CodexChannel | None) -> None:
        eff = self._norm_codex_key(self._slot().profile)
        if ch is None:
            self.codex_channels.pop(eff, None)
            if eff == '.codex':
                self.codex_channels.pop(None, None)
        else:
            self.codex_channels[eff] = ch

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

    def _effective_discussions(self, cid: str) -> list[dict]:
        return [m for m in self._flat_discussions(cid) if not m.get('error')]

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
        payload = {'session_id': cid, 'updated_at': time.time(), 'threads': threads}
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
            for tk_ui, old_ctid in list(slot.consult_threads.items()):
                meta = slot.consult_meta.get(tk_ui)
                prov = meta[0] if isinstance(meta, tuple) and meta else ''
                self._schedule_close_tid(prov, old_ctid)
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

    @staticmethod
    def _is_user_visible_card(o: dict) -> bool:
        """Strictly allow only consult and draft (idea partner) cards on user-facing surfaces."""
        if not isinstance(o, dict) or o.get('audience', 'user') == 'ai':
            return False
        if o.get('track') == 'consult' or o.get('origin') == 'consult':
            return True
        return o.get('source_track') == 'draft' or o.get('origin') == 'draft'

    def _user_visible_opinions_and_ledger(self, cid: str, current_turn_id: str = '') -> tuple[list[dict], list[dict]]:
        """Return strictly user-facing opinions and their dependent deny ledger records (zero AI-track leakage)."""
        opinions = [
            o for o in self.store.list_sorted(cid, current_turn_id=current_turn_id)
            if self._is_user_visible_card(o)
        ]
        raw_ledger = self.store.list_ledger(cid)
        kept_ids: set[str] = {
            str(r.get('opinion_id') or '')
            for r in raw_ledger
            if r.get('kind') != 'deny' and self._is_user_visible_card(r) and r.get('opinion_id')
        }
        ledger = [
            r for r in raw_ledger
            if (r.get('kind') != 'deny' and self._is_user_visible_card(r))
            or (r.get('kind') == 'deny' and str(r.get('ref_id') or '') in kept_ids)
        ]
        return opinions, ledger

    def _mark_fg_risks_seen(self, cid: str) -> None:
        if not cid or cid == 'unbound':
            return
        for o in self.store.list_sorted(cid):
            if self._is_user_visible_card(o) and o.get('priority') == 'risk':
                self._seen_risks.add((cid, o['opinion_id'], o.get('revision', '')))

    def _collect_background_risks(self, fg_cid: str) -> list[dict]:
        items: list[tuple[float, dict]] = []
        for other_cid, other_slot in self.slots.items():
            if other_cid == fg_cid:
                continue
            for o in self.store.list_sorted(other_cid):
                if (
                    self._is_user_visible_card(o)
                    and o.get('priority') == 'risk'
                    and (other_cid, o['opinion_id'], o.get('revision', '')) not in self._seen_risks
                ):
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
                if (
                    self._is_user_visible_card(o)
                    and o.get('priority') == 'risk'
                    and (other_cid, o['opinion_id'], o.get('revision', '')) not in self._seen_risks
                ):
                    sig.append((other_cid, o['opinion_id'], o.get('revision', '')))
        sig.sort()
        return tuple(sig)

    def _has_background_risk(self, fg_cid: str) -> bool:
        return bool(self._collect_background_risks(fg_cid))

    def _collect_window_fleet(self, fg_cid: str) -> list[dict]:
        """Build a zero-LLM overview of all active sessions, separating main AI run state from SecondLook review state."""
        items: list[tuple[tuple, dict]] = []
        for sid, slot in self.slots.items():
            if not sid:
                continue
            is_fg = (sid == fg_cid)
            cur_turn = slot.tail.turn_id
            cards = self.store.list_sorted(sid, current_turn_id=cur_turn)
            risk_cards = [] if is_fg else [
                o for o in cards
                if self._is_user_visible_card(o)
                and o.get('priority') == 'risk'
                and (sid, o['opinion_id'], o.get('revision', '')) not in self._seen_risks
            ]
            risk_count = len(risk_cards)
            unread_risk = bool(risk_cards)
            main_running = bool(slot.tail.in_progress)
            sl_thinking = bool(slot.active_ops > 0)
            consec_errors = 0
            start_idx = max(0, int(slot.tail._turn_tool_start))
            pending_idxs = set(slot.tail._pending_tool_idxs)
            events_slice = slot.tail.tool_events[start_idx:]
            for rel_i in range(len(events_slice) - 1, -1, -1):
                abs_i = start_idx + rel_i
                ev = events_slice[rel_i]
                if not isinstance(ev, dict):
                    continue
                tname = str(ev.get('name') or '').strip().lower()
                if tname in surge_models.READONLY_TOOL_NAMES or tname in _NON_URGENT_FAIL_TOOL_NAMES:
                    continue
                if abs_i in pending_idxs or str(ev.get('result') or '').strip().lower() == 'still_running':
                    continue
                if _is_structured_tool_failure(ev):
                    consec_errors += 1
                else:
                    break
            has_error = bool(consec_errors >= 2 or slot.focus_errors)
            if unread_risk:
                state = 'risk'
            elif has_error:
                state = 'error'
            elif main_running:
                state = 'running'
            else:
                state = 'idle'
            title = (slot.title or (Path(slot.cwd).name if slot.cwd else '') or sid[:8]).strip()
            entry = {
                'session_id': sid,
                'platform': slot.platform,
                'title': title,
                'is_fg': is_fg,
                'main_running': main_running,
                'sl_thinking': sl_thinking,
                'consec_errors': consec_errors,
                'has_error': has_error,
                'risk_count': risk_count,
                'unread_risk': unread_risk,
                'state': state,
            }
            sort_key = (
                0 if is_fg else 1,
                0 if unread_risk else 1,
                0 if has_error else 1,
                0 if main_running else 1,
                -float(slot.last_activity_at or 0.0),
            )
            items.append((sort_key, entry))
        items.sort(key=lambda pair: pair[0])
        return [entry for _, entry in items[:8]]

    def _window_fleet_sig(self, fg_cid: str) -> tuple:
        fleet = self._collect_window_fleet(fg_cid)
        return tuple(
            (
                w['session_id'],
                w['is_fg'],
                w['state'],
                w['main_running'],
                w['consec_errors'],
                w['risk_count'],
                w['unread_risk'],
                w['title'][:24],
            )
            for w in fleet
        )

    def _agy_catalog(self) -> list[dict]:
        preferred = [self.agy_channels.get('default')] + [
            ch for k, ch in self.agy_channels.items() if k != 'default'
        ]
        for ch in preferred:
            if ch is not None and (models := getattr(ch, 'discovered_models', None)):
                return list(models)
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
            eff = self._norm_codex_key(acc_id)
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
                    acc: {k: info[k] for k in ('name', 'plan', 'plan_label', 'label', 'short_label')}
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

    def _invalidate_channel_threads(self, provider: str, account_id: str = '') -> None:
        prov = str(provider or '')
        acc = str(account_id or '')
        if prov == 'Codex' and acc:
            acc = self._norm_codex_key(acc)
        elif prov == 'AGY' and acc:
            acc = locator.agy_account(acc) or 'default'
        for sl in list(self.slots.values()) + list(self._mirror_slots.values()):
            for tk in sl.route_tracks.values():
                if tk.provider != prov:
                    continue
                if acc and tk.account_id and tk.account_id != acc:
                    continue
                tk.tid = None
                tk.turn_id = ''
                tk.turns = 0
                tk.bytes = 0
                tk.surge_cursor = surge_models.TrackCursor()
                tk.sent_disc_total = 0
            for tk_ui in list(sl.consult_meta.keys()):
                meta = sl.consult_meta.get(tk_ui)
                if not (isinstance(meta, tuple) and meta and meta[0] == prov):
                    continue
                m_acc = meta[2] if len(meta) >= 3 else ''
                if prov == 'Codex' and m_acc:
                    m_acc = self._norm_codex_key(m_acc)
                elif prov == 'AGY' and m_acc:
                    m_acc = locator.agy_account(m_acc) or 'default'
                if acc and m_acc and m_acc != acc:
                    continue
                old_ctid = sl.consult_threads.pop(tk_ui, None)
                sl.consult_meta.pop(tk_ui, None)
                sl.consult_cursors.pop(tk_ui, None)
                del old_ctid

    async def _reset_channel(
        self,
        provider: str,
        codex_profile: str | None = None,
        agy_profile: str | None = None,
        *,
        expected_ch=None,
    ) -> None:
        if provider == 'Codex':
            await self._reset_codex_channel(codex_profile, expected_ch=expected_ch)
        elif provider == 'AGY':
            eff = locator.agy_account(agy_profile) or 'default'
            ch = self.agy_channels.get(eff)
            if expected_ch is not None and ch is not expected_ch:
                return
            if ch is not None and hasattr(ch, 'reset'):
                try:
                    await ch.reset()
                except Exception:
                    pass
            if ch is not None and self.agy_channels.get(eff) is not ch:
                return
            self._invalidate_channel_threads('AGY', eff)
        elif self._is_custom_provider(provider):
            aid = self._custom_api_id(provider)
            ch = self.custom_channels.get(aid)
            if expected_ch is not None and ch is not expected_ch:
                return
            if ch is not None and hasattr(ch, 'reset'):
                try:
                    await ch.reset()
                except Exception:
                    pass

    async def _reset_codex_channel(
        self,
        profile: str | None,
        *,
        expected_ch=None,
    ) -> None:
        eff = self._norm_codex_key(profile)
        ch = self.codex_channels.get(eff)
        lookup_key: str | None = eff
        if ch is None and eff == '.codex' and None in self.codex_channels:
            ch = self.codex_channels.get(None)
            lookup_key = None
        if expected_ch is not None and ch is not expected_ch:
            return
        if ch is not None and hasattr(ch, 'reset'):
            try:
                await ch.reset()
            except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
                trace_log.log_event('core', 'channel', 'codex_reset_error', data={'error': str(exc)})
        if ch is not None and self.codex_channels.get(lookup_key) is not ch:
            return
        self._invalidate_channel_threads('Codex', eff)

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
            if mode == 'polish':
                if source_platform == 'AGY':
                    cat = self._agy_catalog()
                    cat_ids = {str(m.get('id') or '') for m in cat}
                    del cat_ids
                    pick = s.model or ''
                    fam, eff, label = locator.resolve_agy_model_effort(pick or s.model, pick or 'follow', 'low', cat)
                    return 'AGY', (label or fam or pick or s.model), (eff or 'low')
                if source_platform == 'Codex':
                    cdx_profile = self._resolve_codex_profile(s)
                    cat = self._codex_catalog(cdx_profile)
                    cat_ids = {str(m.get('id') or '') for m in cat}
                    del cat_ids
                    pick = s.model or ''
                    m, eff = locator.resolve_codex_model_effort(pick or s.model, pick or 'follow', 'low', cat)
                    return 'Codex', (m or pick or s.model), (eff or 'low')
                return source_platform, s.model, 'low'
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
                for tk_ui, old_ctid in list(s.consult_threads.items()):
                    meta = s.consult_meta.get(tk_ui)
                    prov = meta[0] if isinstance(meta, tuple) and meta else ''
                    self._schedule_close_tid(prov, old_ctid)
                s.consult_threads.clear()
                s.consult_meta.clear()
                s.consult_cursors.clear()
                continue
            for k in [k for k in s.route_tracks if k[0] == group]:
                old_tr = s.route_tracks.pop(k, None)
                if old_tr is not None:
                    self._schedule_close_tid(old_tr.provider, old_tr.tid)

    def _invalidate_platform_threads(self, platform: str) -> None:
        plat = platform.lower()
        for s in self.slots.values():
            for k in [k for k in s.route_tracks if k[1].lower() == plat]:
                old_tr = s.route_tracks.pop(k, None)
                if old_tr is not None:
                    self._schedule_close_tid(old_tr.provider, old_tr.tid)
            if (s.platform or '').lower() == plat:
                for tk_ui, old_ctid in list(s.consult_threads.items()):
                    meta = s.consult_meta.get(tk_ui)
                    prov = meta[0] if isinstance(meta, tuple) and meta else ''
                    self._schedule_close_tid(prov, old_ctid)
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
            vis_ops, vis_ledger = self._user_visible_opinions_and_ledger(sid)
            sessions_out[sid] = {
                'id': sid,
                'platform': s.platform or '',
                'title': s.title,
                'focus_label': s.focus_label or '',
                'thinking': s.active_ops > 0,
                'turn_id': s.tail.turn_id or '',
                'last_event': s.last_event or '',
                'opinions': vis_ops,
                'opinion_ledger': vis_ledger,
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
                    sid = str(rsess.get('id') or '')
                    if isinstance(rsess.get('opinion_ledger'), list):
                        self._mirror_ledger_entries[sid] = [
                            dict(op) for op in rsess['opinion_ledger'] if isinstance(op, dict)
                        ]
                    elif sid and sid in self._mirror_ledger_entries:
                        rsess['opinion_ledger'] = list(self._mirror_ledger_entries[sid])
                    self._mirror_view = {
                        'state': 'matched',
                        'host': host,
                        'platform': str(rsess.get('platform') or cur_plat),
                        'query_title': cur_title,
                        'session': rsess,
                    }
                    trace_log.log_event(
                        'core', 'binding', 'mirror_synced',
                        session_id=sid,
                        turn_id=str(rsess.get('turn_id') or ''),
                        data={
                            'host': host,
                            'title': str(rsess.get('title') or cur_title),
                            'opinions': len(rsess.get('opinions') or []),
                            'focus': str(rsess.get('focus_label') or ''),
                        },
                    )
                    changed = True
                else:
                    self._mirror_view = {'state': 'not_found', 'host': host, 'platform': cur_plat, 'query_title': cur_title, 'session': None}
                    changed = True
            elif kind == 'ledger':
                q_title = str(ev.get('query_title') or '').strip()
                if q_title and q_title != cur_title:
                    continue
                sid = str(ev.get('session_id') or '').strip()
                l_hash = str(ev.get('ledger_hash') or '')
                c_idx = int(ev.get('chunk_idx') or 0)
                c_total = int(ev.get('chunk_total') or 0)
                raw_entries = ev.get('entries')
                if not sid or c_total <= 0 or not isinstance(raw_entries, list):
                    continue
                chunk_key = f'{sid}:{l_hash}'
                bucket = self._mirror_ledger_chunks.setdefault(chunk_key, {})
                bucket[c_idx] = [dict(op) for op in raw_entries if isinstance(op, dict)]
                if len(bucket) >= c_total and all(i in bucket for i in range(c_total)):
                    flat: list[dict] = []
                    for i in range(c_total):
                        flat.extend(bucket[i])
                    self._mirror_ledger_chunks.pop(chunk_key, None)
                    self._mirror_ledger_entries[sid] = flat
                    if (
                        isinstance(self._mirror_view, dict)
                        and self._mirror_view.get('state') == 'matched'
                        and isinstance(self._mirror_view.get('session'), dict)
                        and str(self._mirror_view['session'].get('id') or '') == sid
                    ):
                        self._mirror_view['session']['opinion_ledger'] = list(flat)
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
            rsess_id = str(rsess.get('id') or '')
            rhost = str(mirror_view.get('host') or '对端')
            rfocus = str(rsess.get('focus_label') or '').strip()
            mslot = self._mirror_slots.get(rsess_id)
            if rsess_id and rsess_id not in self._loaded_disc_cids:
                self._load_discussions_if_needed(rsess_id, mslot or self._default_slot)
            mdisc = self.discussions.get(rsess_id, {})
            eff_session = {
                'id': rsess_id,
                'title': str(rsess.get('title') or self.session.get('title') or ''),
                'platform': str(rsess.get('platform') or self.session.get('platform') or 'AGY'),
                'bound': True,
                'remote': True,
                'remote_host': rhost,
            }
            eff_focus = f'远端镜像 · {rfocus}' if rfocus else f'远端镜像 · {rhost} 正在观察'
            eff_thinking = bool(rsess.get('thinking')) or (mslot.active_ops > 0 if mslot is not None else False)
            opinions = [o for o in (rsess.get('opinions') or []) if self._is_user_visible_card(o)]
            ledger_src = rsess if isinstance(rsess.get('opinion_ledger'), list) else {
                **rsess, 'opinion_ledger': self._mirror_ledger_entries.get(rsess_id, [])
            }
            opinion_ledger = list(remote_mirror.expand_wire_session(ledger_src).get('opinion_ledger') or [])
            eff_turn_id = str(rsess.get('turn_id') or '')
            eff_last_event = str(rsess.get('last_event') or '')
            eff_discussions = [{'thread_id': k, 'messages': v} for k, v in mdisc.items()]
        else:
            eff_session = self.session
            eff_thinking = slot.active_ops > 0
            eff_turn_id = slot.tail.turn_id if self.session.get('bound') else ''
            opinions, raw_vis_ledger = self._user_visible_opinions_and_ledger(cid, current_turn_id=eff_turn_id)
            opinion_ledger = raw_vis_ledger if self.session.get('bound') else []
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
        bg_risks = self._collect_background_risks(cid)
        bg_risk = bool(bg_risks)
        self._last_emitted_bg_risk = bg_risk
        self._last_emitted_bg_sig = self._background_risk_sig(cid)
        window_fleet = self._collect_window_fleet(cid)
        self._last_emitted_fleet_sig = tuple(
            (
                w['session_id'],
                w['is_fg'],
                w['state'],
                w['main_running'],
                w['consec_errors'],
                w['risk_count'],
                w['unread_risk'],
                w['title'][:24],
            )
            for w in window_fleet
        )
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
                'background_risk': bg_risk,
                'background_risks': bg_risks,
                'window_fleet': window_fleet,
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
                    'cli_paths': dict(self._cli_paths),
                    'agy_accounts_root': self._agy_accounts_root,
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
            'opinion_ledger': opinion_ledger,
            'discussions': eff_discussions,
        }

    @staticmethod
    def _track_needs_rotate(track: ThreadTrack, provider: str | None = None) -> bool:
        limit = _max_delta_turns(provider)
        return track.tid is None or track.turns >= limit or track.bytes >= MAX_THREAD_BYTES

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
                        self._closing_channels.append(old_ch)
                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            if hasattr(old_ch, 'work_dir'):
                                from channels import _cleanup_tempdir
                                _cleanup_tempdir(old_ch.work_dir)
                            if old_ch in self._closing_channels:
                                self._closing_channels.remove(old_ch)
                        else:
                            async def _close_and_drop(target_ch=old_ch) -> None:
                                await target_ch.close()
                                if target_ch in self._closing_channels:
                                    self._closing_channels.remove(target_ch)
                            t = loop.create_task(_close_and_drop())
                            self._bg_tasks.add(t)
                            t.add_done_callback(lambda done: (self._bg_tasks.discard(done), None if done.cancelled() else done.exception()))
                    if old_c is not None:
                        custom_apis_changed.append(aid)
                        prov_key = f'Custom:{aid}'.lower()
                        for s in self.slots.values():
                            for k in [k for k in s.route_tracks if k[1].lower() == prov_key]:
                                old_tr = s.route_tracks.pop(k, None)
                                if old_tr is not None:
                                    self._schedule_close_tid(old_tr.provider, old_tr.tid)
                            for tk in [tk for tk, meta in s.consult_meta.items() if meta and meta[0].lower() == prov_key]:
                                old_ctid = s.consult_threads.pop(tk, None)
                                self._schedule_close_tid(f'Custom:{aid}', old_ctid)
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
                                changed_targets.add((bucket_plat, mode))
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
                                changed_targets.add((bucket_plat, mode))
            route_groups_reset = sorted(f'{bp}:{grp}' for bp, grp in changed_targets)
            for bp, grp in changed_targets:
                self._invalidate_route_group(grp, source_platform=bp)
        dismiss_oid = msg.get('dismiss_opinion_id')
        if dismiss_oid:
            if self.store.dismiss(cid, dismiss_oid):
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
                m_sid = str((self._mirror_view.get('session') or {}).get('id') or '').strip()
                if not m_sid:
                    self.emit(_clear_rcpt(req_sid, False, '远端镜像会话缺少标识，无法清空本地讨论', 'unbound'))
                else:
                    ok, err, _ = self.clear_session_discussions(m_sid)
                    ms = self._mirror_slots.get(m_sid)
                    if ok and ms is not None:
                        ms.disc_gen += 1
                        for tk_ui, old_ctid in list(ms.consult_threads.items()):
                            meta = ms.consult_meta.get(tk_ui)
                            prov = meta[0] if isinstance(meta, tuple) and meta else ''
                            self._schedule_close_tid(prov, old_ctid)
                        ms.consult_threads.clear()
                        ms.consult_meta.clear()
                        ms.consult_cursors.clear()
                    if not ok:
                        self.emit(_clear_rcpt(m_sid, False, f'清空本地讨论存档失败：{err}', 'delete_failed'))
                    else:
                        self.emit(_clear_rcpt(m_sid, True, '已清空本会话讨论'))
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
        if len(self.receipts) > 512:
            self.receipts.pop(next(iter(self.receipts)), None)
        if not self._is_remote_mirror_active():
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
        slot.last_activity_at = time.monotonic()
        draft_busy = self._mode_running(slot, 'draft')
        trace_log.log_event(
            'core', 'observe', 'review_draft_triggered',
            session_id=cid, turn_id=slot.tail.turn_id,
            data={'draft_len': len(draft), 'queued': draft_busy, 'empty_draft': not draft.strip()},
        )
        if draft_busy:
            slot.editor_dirty = True
            slot.obs_dirty = True
            slot.dirty_since = 0.0
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'review_draft', 'ok': True, 'can_undo': False,
                'reason': 'queued', 'message': '已排队，当前思路完成后立刻更新',
            })
            return
        slot.editor_dirty = False
        slot.obs_dirty = False
        slot.dirty_since = 0.0
        self._spawn_observe(draft if draft.strip() else None, slot=slot, origin='draft', force=True)
        self.emit({
            'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
            'action': 'review_draft', 'ok': True, 'can_undo': False,
            'reason': 'started', 'message': '正在生成思路建议',
        })

    @staticmethod
    def _parse_polish_output(raw: str) -> tuple[str, str, str]:
        """Parse polisher output strictly into (status, misread, rewritten).

        Manual polish never skips: empty output returns 'empty', and only a present
        `---PHRASING---` with non-empty rewritten text is allowed to auto-append.
        """
        txt = (raw or '').strip()
        if not txt:
            return 'empty', '', ''
        m = re.search(r'(?m)^-{2,}\s*PHRASING\s*-{2,}\s*$', txt, re.I)
        if not m:
            return 'invalid', '', ''
        before = txt[:m.start()].strip()
        after = txt[m.end():].strip()
        if not after:
            return 'invalid', '', ''
        misread_lines = [ln.strip() for ln in before.splitlines() if ln.strip()]
        misread = misread_lines[0] if misread_lines else ''
        return 'rewrite', misread[:160], after

    def handle_polish_draft(self, msg: dict) -> None:
        cid = self._conv_id()
        slot = self._slot()
        req_id = str(msg.get('request_id') or '').strip() or uuid.uuid4().hex[:12]

        def _rcpt(ok_val: bool, reason_val: str, message_val: str, *, session_id: str = cid) -> None:
            r: dict = {
                'type': 'receipt', 'session_id': session_id, 'receipt_id': '', 'opinion_id': '',
                'action': 'polish_draft', 'ok': ok_val, 'can_undo': False,
                'reason': reason_val, 'message': message_val, 'request_id': req_id,
            }
            self.emit(r)

        if self._is_remote_mirror_active():
            m_sid = str(((self._mirror_view or {}).get('session') or {}).get('id') or '')
            _rcpt(False, 'remote_mirror', '当前为远端只读镜像，暂不支持润色', session_id=m_sid)
            return
        if not self.session.get('bound') or cid == 'unbound':
            _rcpt(False, 'unbound', '请先切到 Codex 或 AGY 对话后再润色原话')
            return
        if self.paused:
            _rcpt(False, 'paused', '另想当前已暂停，恢复后再润色原话')
            return
        if slot.mention_active:
            _rcpt(False, 'mention_active', '当前正在直接向另想提问，无需润色')
            return
        draft = slot.last_editor_text
        if not draft.strip():
            _rcpt(False, 'empty_draft', '输入框为空，暂无可润色内容')
            return
        slot.last_activity_at = time.monotonic()
        if slot.polish_task is not None and not slot.polish_task.done():
            slot.polish_task.cancel()
        slot.polish_req_id = req_id
        _rcpt(True, 'started', '正在理清原话…')
        task = asyncio.create_task(self._run_polish(slot.session_gen, draft, req_id, slot=slot))
        slot.polish_task = task

        def _finish(t: asyncio.Task) -> None:
            if slot.polish_task is t:
                slot.polish_task = None
            if not t.cancelled() and (exc := t.exception()) is not None:
                trace_log.log_event(
                    'core', 'polish', 'polish_error',
                    session_id=cid, turn_id=slot.tail.turn_id,
                    data={'request_id': req_id, **_log_error_fields(exc)},
                )

        task.add_done_callback(_finish)

    async def _run_polish(self, gen: int, draft_at_start: str, req_id: str, *, slot: SessionSlot | None = None) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        source_platform = s.platform or self.session.get('platform', '')
        turn_id = s.tail.turn_id
        start_branch_epoch = s.branch_epoch

        def _emit_polish(ok_val: bool, reason_val: str, message_val: str) -> None:
            if s.polish_req_id != req_id or gen != s.session_gen:
                return
            self.emit({
                'type': 'receipt', 'session_id': cid, 'receipt_id': '', 'opinion_id': '',
                'action': 'polish_draft', 'ok': ok_val, 'can_undo': False,
                'reason': reason_val, 'message': message_val, 'request_id': req_id,
            })

        exec_provider, model, effort = self._resolve_task_route('polish', s)
        is_custom_exec = self._is_custom_provider(exec_provider)
        if is_custom_exec:
            custom_cfg = self.custom_apis.get(self._custom_api_id(exec_provider))
            if not custom_cfg or not custom_cfg.get('base_url'):
                _emit_polish(False, 'custom_api_missing', '未配置有效的第三方接口')
                return
        if not cid or cid == 'unbound' or not model or source_platform not in ('Codex', 'AGY') or (exec_provider not in ('Codex', 'AGY') and not is_custom_exec):
            _emit_polish(False, 'unbound', '当前无可用润色模型')
            return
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
        tried_accounts: set[str] = set()
        if pool_plat and self.account_pools[pool_plat]['mode'] == 'rotate' and locked_acc is None:
            reason = self._pool_unavailable_reason(pool_plat, str(model or '') if pool_plat == 'Custom' else '')
            _emit_polish(False, 'pool_exhausted', f'润色暂未完成：{reason}')
            return

        snap, facts = self._packet_context(s, cid, source_platform)

        def _prepare(prof_p: str | None, agy_p: str | None, ep_p: str):
            tr_obj, rot, _max_dt = self._resolve_observe_track(
                s, mode='polish', exec_provider=ep_p, model=model,
                source_platform=source_platform, codex_profile=prof_p, agy_profile=agy_p,
            )
            pkt_txt, st_sc, _ = self._build_observe_packet(
                s=s, cid=cid, snap=snap, mode='polish', rotate=rot,
                turn_id=turn_id, facts=facts, active_ops=[], all_disc=[], new_disc=[],
                editor_text=draft_at_start, runtime_tail='', force_delta=True,
                subagent_summary='', track_surge_cursor=tr_obj.surge_cursor,
            )
            return tr_obj, rot, pkt_txt, st_sc

        track, rotate, pkt, staged_sc = _prepare(locked_cdx_profile, locked_agy_profile, exec_provider)
        if not pkt.strip():
            _emit_polish(False, 'empty_packet', '输入框为空，暂无可润色内容')
            return
        t0 = time.perf_counter()
        trace_log.log_event(
            'core', 'polish', 'polish_start',
            session_id=cid, turn_id=turn_id,
            data={
                'request_id': req_id, 'exec_provider': exec_provider, 'model': model,
                'effort': effort or 'follow', 'rotate': rotate,
                'draft_len': len(draft_at_start), 'packet_len': len(pkt),
            },
        )
        try:
            while True:
                ch = None
                chunks: list[str] = []
                ttft_s: float | None = None

                def _on_delta(chunk: str) -> None:
                    nonlocal ttft_s
                    if ttft_s is None and chunk.strip():
                        ttft_s = time.perf_counter() - t0
                    chunks.append(chunk)

                try:
                    ch = await self._prepare_observe_channel(
                        gen, s, track, exec_provider=exec_provider, rotate=rotate,
                        model=model, effort=effort, obs_contract=POLISH_CONTRACT,
                        turn_id=turn_id, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile,
                    )
                    if ch is None:
                        _emit_polish(False, 'channel_unavailable', '润色通道暂不可用')
                        return
                    turn_res = await self._invoke_observe_channel(
                        track, ch=ch, model=model, text_in=pkt, on_delta=_on_delta, images=[], effort=effort,
                    )
                    if gen != s.session_gen or s.polish_req_id != req_id:
                        return
                    tr = turn_res if isinstance(turn_res, dict) else {}
                    rolled_back = (s.branch_epoch != start_branch_epoch)
                    if not rolled_back:
                        track.surge_cursor.commit(staged_sc)
                        track.turns += 1
                        track.bytes += len(pkt.encode('utf-8'))
                        track.turn_id = turn_id
                    raw_out = str(tr['text']) if 'text' in tr and tr['text'] is not None else ''.join(chunks)
                    status, misread, rewritten = self._parse_polish_output(raw_out)
                    total_ms = round((time.perf_counter() - t0) * 1000, 1)
                    ttft_ms = round((ttft_s * 1000), 1) if ttft_s is not None else total_ms
                    tool_cnt = int(tr.get('tool_call_count') or 0)
                    trace_log.log_event(
                        'core', 'polish', 'polish_done',
                        session_id=cid, turn_id=turn_id,
                        data={
                            'request_id': req_id, 'exec_provider': exec_provider, 'model': model,
                            'effort': effort or 'follow', 'status': status,
                            'draft_len': len(draft_at_start), 'rewritten_len': len(rewritten),
                            'ttft_ms': ttft_ms, 'total_ms': total_ms, 'tool_call_count': tool_cnt,
                        },
                    )
                    if rolled_back or not self._is_fg(cid):
                        _emit_polish(False, 'session_changed', '会话已变化，未自动追加')
                        return
                    if s.last_editor_text != draft_at_start:
                        _emit_polish(False, 'draft_changed', '草稿已继续编辑，未自动追加')
                        return
                    if status == 'empty':
                        _emit_polish(False, 'empty_response', '润色结果为空，未自动追加，请重试')
                        return
                    if status != 'rewrite' or not rewritten.strip():
                        _emit_polish(False, 'invalid_format', '润色结果格式异常，未自动追加，请重试')
                        return
                    rid = uuid.uuid4().hex[:12]
                    self.receipts[rid] = ''
                    if len(self.receipts) > 512:
                        self.receipts.pop(next(iter(self.receipts)), None)
                    _emit_polish(True, 'appending', misread or '已生成完整改写，正在追加')
                    self.emit({
                        'type': 'exec_adopt', 'session_id': cid, 'receipt_id': rid,
                        'opinion_id': '', 'revision': '', 'text': rewritten,
                        'mode': 'append', 'source': 'polish',
                        'expected_draft_text': draft_at_start,
                        'client_req_id': req_id,
                    })
                    return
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
                        await self._reset_channel(exec_provider, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile, expected_ch=ch)
                        self._reset_track(track, tid=None, turn_id='')
                        next_acc = self._resolve_account(
                            pool_plat, s, primary_id=primary_custom_id, exclude=tried_accounts,
                            required_model=str(model or '') if pool_plat == 'Custom' else '',
                        )
                        if next_acc:
                            if pool_plat == 'Codex':
                                locked_cdx_profile = next_acc
                            elif pool_plat == 'AGY':
                                locked_agy_profile = next_acc
                            else:
                                locked_custom_id = next_acc
                                exec_provider = f'Custom:{next_acc}'
                            track, rotate, pkt, staged_sc = _prepare(locked_cdx_profile, locked_agy_profile, exec_provider)
                            continue
                        reason = self._pool_unavailable_reason(pool_plat, str(model or '') if pool_plat == 'Custom' else '')
                        _emit_polish(False, 'pool_exhausted', f'润色暂未完成：{reason}')
                        return
                    raise
        except asyncio.CancelledError:
            return
        except Exception as e:
            label, reset_thread, reset_channel = _classify_channel_error(e, provider=exec_provider)
            trace_log.log_event(
                'core', 'polish', 'polish_error',
                session_id=cid, turn_id=turn_id,
                data={'request_id': req_id, 'exec_provider': exec_provider, **_log_error_fields(e, provider=exec_provider, label=label)},
            )
            if reset_thread:
                self._reset_track(track, tid=None, turn_id='')
            if reset_channel:
                await self._reset_channel(exec_provider, locked_cdx_profile, locked_agy_profile)
            _emit_polish(False, 'error', f'润色暂未完成：{label}')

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
                    source_track: str = '',
                    enqueued_tool_count: int | None = None, observe_elapsed_ms: float | None = None,
                    tools_advanced_during_observe: int | None = None) -> bool:
        oid = str((rec or {}).get('opinion_id') or '')
        rev = str((rec or {}).get('revision') or '')
        level = 'hard' if (rec or {}).get('priority') == 'risk' else 'soft'
        summary = str((rec or {}).get('summary') or '')
        evidence = str((rec or {}).get('body') or '')
        eff_track = nudge_hook.norm_source_track(source_track or (rec or {}).get('source_track'))
        track_kv = {'source_track': eff_track} if eff_track else {}
        if self.quiet:
            trace_log.log_event(
                'core', 'nudge', 'nudge_decision',
                session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
                data={'result': 'skipped_quiet', 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence, 'evicted': [], **track_kv},
            )
            return False
        if not main_active or not rec:
            trace_log.log_event(
                'core', 'nudge', 'nudge_decision',
                session_id=conv_id, turn_id=turn_id, opinion_id=oid, trace_id=trace_id,
                data={'result': skip_reason or 'skipped_not_in_progress', 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence, 'evicted': [], **track_kv},
            )
            return False
        res = nudge_hook.write_nudge_detailed(
            conv_id, turn_id, oid, summary, evidence,
            nudge_dir=self.nudge_dir, level=level,
            revision=rev, platform=platform,
            source_track=eff_track,
            ref_id=str((rec or {}).get('ref_id') or ''),
            enqueued_tool_count=enqueued_tool_count,
            observe_elapsed_ms=observe_elapsed_ms,
        )
        if res['ok']:
            rec['nudge_queued'] = True
        evicted_items = list(res.get('evicted_items') or ())
        status_changed = False
        for ei in evicted_items:
            e_oid = str(ei.get('opinion_id') or '')
            e_rev = str(ei.get('revision') or '')
            e_tid = str(ei.get('turn_id') or turn_id)
            e_track = nudge_hook.norm_source_track(ei.get('source_track'))
            e_track_kv = {'source_track': e_track} if e_track else {}
            if e_oid and e_rev and self.store.apply_nudge_status(conv_id, e_oid, e_rev, 'evicted', turn_id=e_tid):
                status_changed = True
                if (e_rec := self.store._items.get(conv_id, {}).get(e_oid)) is not None:
                    e_rec.pop('nudge_queued', None)
                trace_log.log_event(
                    'core', 'nudge', 'nudge_status_updated',
                    session_id=conv_id, turn_id=e_tid, opinion_id=e_oid,
                    data={'revision': e_rev, 'phase': 'evicted', 'platform': platform, **e_track_kv},
                )
            if e_oid:
                trace_log.log_event(
                    'core', 'nudge', 'nudge_outcome',
                    session_id=conv_id, turn_id=e_tid, opinion_id=e_oid, trace_id=trace_id,
                    data={'outcome': 'never_delivered', 'reason': 'evicted', 'revision': e_rev, 'platform': platform, **e_track_kv},
                )
        if status_changed and self._is_fg(conv_id):
            self.emit(self.snapshot_state())
        ev_data = {
            'result': res['result'], 'origin': origin, 'level': level, 'summary': summary, 'evidence': evidence,
            'evicted': res['evicted'], 'queue_size': res['queue_size'], 'fp': res['fp'],
            **track_kv,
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
                if (q_rec := self.store._items.get(cid, {}).get(oid)) is not None:
                    q_rec.pop('nudge_queued', None)
                src_track = nudge_hook.norm_source_track(
                    it.get('source_track') or (self.store._items.get(cid, {}).get(oid) or {}).get('source_track')
                )
                track_kv = {'source_track': src_track} if src_track else {}
                rcpt_data: dict = {'revision': rev, 'phase': phase, 'platform': item_plat, **track_kv}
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
                        'source_track': src_track,
                        'received': False,
                    }
                    if len(slot.sent_nudge_meta) > 64:
                        slot.sent_nudge_meta.pop(next(iter(slot.sent_nudge_meta)), None)
                elif phase in ('expired', 'dropped') and oid:
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=tid, opinion_id=oid,
                        data={'outcome': 'never_delivered', 'reason': str(it.get('reason') or phase), 'phase': phase, 'revision': rev, 'platform': item_plat, **track_kv},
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
        """Advance nudge_status to 'received' ONLY when a native receipt row confirms the opinion_id (incremental scan)."""
        cid = slot.session_id
        if not cid or not slot.sent_nudge_meta:
            return False
        platform = slot.platform or self.session.get('platform', '')
        if platform != 'AGY' or not slot.record_path:
            return False
        unreceived = {oid: meta for oid, meta in slot.sent_nudge_meta.items() if not meta.get('received')}
        if not unreceived:
            return False
        rec_p = Path(slot.record_path)
        full_p = rec_p.with_name('transcript_full.jsonl')
        scan_p = full_p if full_p.is_file() else rec_p
        scan_key = str(scan_p)
        try:
            file_size = scan_p.stat().st_size
        except OSError:
            return False
        if slot._receipt_scan_path != scan_key or file_size < slot._receipt_scan_offset:
            slot._receipt_scan_path = scan_key
            slot._receipt_scan_offset = 0
            slot._receipt_scan_ids.clear()
        if file_size > slot._receipt_scan_offset:
            try:
                with scan_p.open('rb') as f:
                    f.seek(slot._receipt_scan_offset)
                    chunk = f.read()
                last_nl = chunk.rfind(b'\n')
                if last_nl >= 0:
                    complete = chunk[: last_nl + 1]
                    slot._receipt_scan_offset += len(complete)
                    for raw_ln in complete.splitlines():
                        if b'SecondLook' not in raw_ln:
                            continue
                        try:
                            row = json.loads(raw_ln.decode('utf-8', errors='replace'))
                        except ValueError:
                            continue
                        if not isinstance(row, dict) or row.get('type') != 'SYSTEM_MESSAGE':
                            continue
                        ev, _ = agy_native._parse_system_message(row, '', '', None, '', '', 0)
                        if ev is not None and ev.kind == '回执':
                            for tok in ev.receipt_ids:
                                if tok:
                                    slot._receipt_scan_ids.add(tok)
            except OSError:
                return False
        confirmed_ids = slot._receipt_scan_ids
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
                m_track = nudge_hook.norm_source_track(meta.get('source_track'))
                trace_log.log_event(
                    'core', 'nudge', 'nudge_status_updated',
                    session_id=cid, turn_id=tid, opinion_id=oid,
                    data={'revision': rev, 'phase': 'received', 'platform': platform, **({'source_track': m_track} if m_track else {})},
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

    @staticmethod
    def _mode_running(s: SessionSlot, mode: str) -> bool:
        t = s.obs_tasks.get(mode)
        return t is not None and not t.done()

    def _spawn_observe(
        self,
        editor_text: str | None,
        slot: SessionSlot | None = None,
        origin: str | None = None,
        *,
        urgent: bool = False,
        since_last_realtime_s: float | None = None,
        modes: tuple[str, ...] | None = None,
        force: bool = False,
    ) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        platform = s.platform or self.session.get('platform', '')
        model = s.model or self.active_model
        if self.paused:
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'paused'})
            return
        if not platform or not model:
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'unbound'})
            return
        is_exec = s.tail.in_progress and not s.mention_active
        if modes is not None:
            target_modes = modes
        elif origin == 'draft' or (origin is None and (editor_text or '').strip()):
            target_modes = ('draft',)
        elif is_exec:
            target_modes = ('realtime', 'handin')
        else:
            target_modes = ('handin',)
        for m in target_modes:
            if self._mode_running(s, m):
                trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'obs_running', 'mode': m})
                if is_exec and m == 'handin':
                    s.handin_mid_dirty = True
                if m == 'draft':
                    s.draft_mid_dirty = True
                continue
            if m == 'draft':
                s.draft_mid_dirty = False
            m_origin = 'draft' if m == 'draft' else 'main'
            m_editor = (
                editor_text if editor_text is not None else (s.last_editor_text if s.last_editor_text.strip() else None)
            ) if m == 'draft' else None
            task = asyncio.create_task(self._run_observe(
                s.session_gen, m_editor, slot=s, origin=m_origin,
                urgent=urgent, since_last_realtime_s=since_last_realtime_s, mode=m, force=force,
            ))
            s.obs_tasks[m] = task

            def _make_finish(mode_key: str):
                def finish(t: asyncio.Task) -> None:
                    if s.obs_tasks.get(mode_key) is t:
                        s.obs_tasks.pop(mode_key, None)
                    if not t.cancelled() and (exc := t.exception()) is not None:
                        trace_log.log_event('core', 'observe', 'observe_error', session_id=cid, turn_id=s.tail.turn_id,
                                            data={'mode': mode_key, **_log_error_fields(exc)})
                return finish

            task.add_done_callback(_make_finish(m))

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

    def _check_codex_db_stat(self, slot: SessionSlot) -> bool:
        cid = slot.session_id
        if not cid or cid == 'unbound':
            return False
        prof = str(slot.profile or '.codex').strip() or '.codex'
        db_p = Path.home() / prof / 'thread_history_1.sqlite'
        parts: list[tuple[str, int, int]] = []
        for cand in (db_p, Path(str(db_p) + '-wal')):
            try:
                if cand.is_file():
                    st = cand.stat()
                    parts.append((cand.name, int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                continue
        cur = tuple(parts) if parts else None
        if cur is None:
            return False
        if slot._last_codex_db_stat is None:
            slot._last_codex_db_stat = cur
            return False
        if cur != slot._last_codex_db_stat:
            slot._last_codex_db_stat = cur
            return True
        return False

    @staticmethod
    def _draft_idea_sig(snap: surge_models.NativeSnapshot | None) -> tuple[int, int] | None:
        if snap is None:
            return None
        idea_evs = [ev for ev in snap.events if ev.kind in surge_compiler._DRAFT_IDEA_KINDS]
        return (len(idea_evs), idea_evs[-1].seq if idea_evs else 0)

    def _handle_branch_rollback(
        self,
        slot: SessionSlot,
        cid: str,
        platform: str,
        *,
        prev_anchors: tuple[tuple[str, str], ...],
        cur_anchors: tuple[tuple[str, str], ...],
        keep_count: int,
    ) -> None:
        invalidated_tids = {tid for tid, _ in prev_anchors[keep_count:]}
        slot.branch_epoch += 1
        slot.last_draft_idea_sig = None
        cur_task = asyncio.current_task()
        for t in list(slot.obs_tasks.values()):
            if t is not cur_task and not t.done():
                t.cancel()
        removed_oids = self.store.purge_turns(cid, invalidated_tids)
        removed_set = set(removed_oids)
        for oid in removed_oids:
            slot.sent_nudge_meta.pop(oid, None)
        if removed_set:
            self._seen_risks = {
                k for k in self._seen_risks
                if not (k[0] == cid and k[1] in removed_set)
            }
        nudge_hook.purge_turns(
            cid, invalidated_tids, nudge_dir=self.nudge_dir,
            platform=platform, opinion_ids=removed_oids,
        )
        for tr in list(slot.route_tracks.values()):
            if tr.tid:
                self._schedule_close_tid(tr.provider, tr.tid)
            self._reset_track(tr, tid=None, turn_id='')
        for tk_ui, old_ctid in list(slot.consult_threads.items()):
            meta = slot.consult_meta.get(tk_ui)
            prov = meta[0] if isinstance(meta, tuple) and meta else ''
            self._schedule_close_tid(prov, old_ctid)
        slot.consult_threads.clear()
        slot.consult_meta.clear()
        slot.consult_cursors.clear()
        slot.handin_pending = False
        slot.handin_since = 0.0
        slot.handin_done_sig = ('', -1, -1)
        slot.handin_mid_dirty = False
        slot.draft_mid_dirty = False
        if slot.polish_task is not None and not slot.polish_task.done():
            slot.polish_task.cancel()
        slot.polish_task = None
        slot.polish_req_id = ''
        slot.last_realtime_done_at = 0.0
        slot.focus_errors.clear()
        slot._focus_text = ''
        slot.native_cache.clear()
        slot._receipt_scan_offset = 0
        slot._receipt_scan_ids.clear()
        trace_log.log_event(
            'core', 'collector', 'branch_rollback_detected',
            session_id=cid, turn_id=slot.tail.turn_id,
            data={
                'platform': platform,
                'keep_count': keep_count,
                'prev_turns': len(prev_anchors),
                'cur_turns': len(cur_anchors),
                'invalidated_turns': sorted(invalidated_tids),
                'purged_opinions': removed_oids,
                'branch_epoch': slot.branch_epoch,
            },
        )
        if self._is_fg(cid):
            self.emit(self.snapshot_state())

    def _sync_branch_state(
        self,
        slot: SessionSlot,
        cid: str,
        platform: str,
        snap: surge_models.NativeSnapshot | None = None,
        *,
        force_rollback: bool = False,
    ) -> bool:
        # Single source of truth: compare only native snap.turn_anchors (never mix incompatible fallback formats).
        cur_anchors = snap.turn_anchors if (snap is not None and snap.turn_anchors) else ()
        if not cur_anchors:
            if not force_rollback or not slot.branch_anchors:
                return False
            prev_anchors = slot.branch_anchors
            slot.branch_anchors = ()
            self._handle_branch_rollback(
                slot, cid, platform,
                prev_anchors=prev_anchors, cur_anchors=(), keep_count=0,
            )
            return True
        prev_anchors = slot.branch_anchors
        rolled_back, keep_count = surge_models.detect_branch_rollback(prev_anchors, cur_anchors)
        if force_rollback and not rolled_back and prev_anchors:
            rolled_back = True
            keep_count = min(len(prev_anchors), len(cur_anchors))
        slot.branch_anchors = cur_anchors
        if rolled_back:
            self._handle_branch_rollback(
                slot, cid, platform,
                prev_anchors=prev_anchors, cur_anchors=cur_anchors, keep_count=keep_count,
            )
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
            codex_db_changed = (platform == 'Codex' and self._check_codex_db_stat(slot))
            if rcpt_changed or file_changed:
                self._sync_nudge_progress(slot)
            did_rollback = False
            snap_check: surge_models.NativeSnapshot | None = None
            before = after = self._tail_sig_for(slot.tail)
            prev_tid = slot.tail.turn_id
            prev_err_cnt = len(slot.tail.error_lines)
            prev_in_progress = slot.tail.in_progress
            prev_edit_idx = slot.tail.last_edit_idx
            prev_tool_len = len(slot.tail.tool_events)
            cid_slot = slot.session_id or self._conv_id()
            if file_changed or codex_db_changed:
                prev_compaction_count = slot.tail.compaction_count
                prev_rb_epoch = slot.tail.rollback_epoch
                if file_changed:
                    collector.tail_session(platform, slot.record_path, slot.tail)
                if slot.tail.compaction_count > prev_compaction_count:
                    slot.post_compaction_pending = True
                slot.last_tool_update_seq = slot.tail._tool_update_seq
                after = self._tail_sig_for(slot.tail)
                snap_check = self._load_native_snapshot(slot, cid_slot, platform)
                did_rollback = self._sync_branch_state(
                    slot, cid_slot, platform, snap_check,
                    force_rollback=(slot.tail.rollback_epoch != prev_rb_epoch),
                )
                cur_idea_sig = self._draft_idea_sig(snap_check)
                if did_rollback:
                    slot.last_draft_idea_sig = cur_idea_sig
                    slot.draft_mid_dirty = True
                elif cur_idea_sig is not None and snap_check is not None:
                    idea_changed = False
                    if slot.last_draft_idea_sig is None:
                        if before[0] == 0 or (snap_check.events and snap_check.events[-1].kind in surge_compiler._DRAFT_IDEA_KINDS):
                            idea_changed = True
                    elif cur_idea_sig != slot.last_draft_idea_sig:
                        idea_changed = True
                    slot.last_draft_idea_sig = cur_idea_sig
                    if idea_changed:
                        slot.draft_mid_dirty = True
                if did_rollback and snap_check is not None and not file_changed:
                    slot.tail.turn_id = snap_check.turn_id
                    slot.tail.user_messages = [
                        '\n'.join(v for _k, v in um.parts if v).strip()
                        for um in snap_check.user_msgs
                    ]
                    after = self._tail_sig_for(slot.tail)
                if did_rollback:
                    slot.last_activity_at = now
                    slot.main_dirty = True
                    slot.dirty_high_signal = True
                    slot.dirty_urgent = True
                    self._mark_dirty(slot)
            if file_changed:
                stopped_now = False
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
                    if self._is_fg(cid_slot):
                        self.emit(self.snapshot_state())
                if after != before or prev_in_progress != slot.tail.in_progress:
                    slot.last_activity_at = now
                    new_tools = slot.tail.tool_events[prev_tool_len:]
                    if slot.tail.last_edit_idx > prev_edit_idx or any(
                        any(k in (str(ev.get('name') or '') + ' ' + str(ev.get('summary') or '')).lower() for k in collector._EDIT_KEYWORDS)
                        for ev in new_tools
                    ):
                        slot.last_edit_at = now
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
                    has_post_action = (
                        (after[2] > before[2])
                        or (after[3] > before[3])
                        or (after[4] > before[4])
                    )
                    compaction_fastlane = False
                    if slot.post_compaction_pending and has_post_action:
                        slot.post_compaction_pending = False
                        compaction_fastlane = True
                    is_urgent = (
                        after[1] > before[1]
                        or not slot.tail.in_progress
                        or has_exec_fail
                        or has_plan_handoff
                        or compaction_fastlane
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
                            **({'compaction_fastlane': True} if compaction_fastlane else {}),
                        },
                    )
                    slot.main_dirty = True
                    if (
                        snap_check is None
                        and (
                            after[1] > before[1]
                            or after[2] > before[2]
                            or after[3] > before[3]
                            or slot.tail.turn_id != prev_tid
                            or (prev_in_progress and not slot.tail.in_progress)
                        )
                    ):
                        slot.draft_mid_dirty = True
                    self._mark_dirty(slot)
            cur_disc_total = len(self._effective_discussions(slot.session_id or self._conv_id()))
            if slot.ask_inflight == 0 and cur_disc_total > max(slot.sent_disc_total, slot.seen_disc_total):
                slot.seen_disc_total = cur_disc_total
                slot.last_activity_at = now
                slot.main_dirty = True
                slot.draft_mid_dirty = True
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
            want_exec = slot.tail.in_progress and not slot.mention_active
            main_gate_busy = self._mode_running(slot, 'realtime' if want_exec else 'handin')
            draft_gate_busy = self._mode_running(slot, 'draft')
            has_main_track = any(
                k[0] in ('realtime', 'handin') and tr.tid is not None for k, tr in slot.route_tracks.items()
            )
            want_main_fire = (
                not slot.editor_dirty or slot.main_dirty
            )
            if (slot.obs_dirty and (
                    (slot.editor_dirty and not slot.main_dirty and not draft_gate_busy)
                    or (want_main_fire and not main_gate_busy and not handin_waiting and (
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
                    if not want_exec:
                        slot.handin_mid_dirty = False
                    if slot.editor_dirty:
                        slot.obs_dirty = True
                        slot.dirty_since = now
                    else:
                        slot.editor_dirty = False
                        slot.obs_dirty = False
                        slot.dirty_since = 0.0
                    self._spawn_observe(None, slot=slot, origin='main', urgent=urgent_flag, since_last_realtime_s=since_last)
                elif slot.editor_dirty:
                    slot.editor_dirty = False
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                    slot.dirty_urgent = False
                    self._spawn_observe(slot.last_editor_text if slot.last_editor_text.strip() else None, slot=slot, origin='draft', urgent=urgent_flag, since_last_realtime_s=since_last, force=True)
                else:
                    slot.editor_dirty = False
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                    slot.dirty_urgent = False
                    slot.subagent_urgent = False
                    slot.subagent_urgent_since = 0.0
                    if not want_exec:
                        slot.handin_mid_dirty = False
                    self._spawn_observe(None, slot=slot, origin='main', urgent=urgent_flag, since_last_realtime_s=since_last)
            elif (slot.handin_mid_dirty
                    and want_exec
                    and not self._mode_running(slot, 'handin')):
                slot.handin_mid_dirty = False
                self._spawn_observe(None, slot=slot, origin='main', modes=('handin',))
            elif (slot.subagent_urgent
                    and not main_gate_busy
                    and (now - slot.subagent_urgent_since >= SUBAGENT_URGENT_MERGE_S)
                    and (slot.last_subagent_wake_at <= 0.0 or now - slot.last_subagent_wake_at >= SUBAGENT_URGENT_MIN_INTERVAL_S)):
                slot.subagent_urgent = False
                slot.subagent_urgent_since = 0.0
                slot.last_subagent_wake_at = now
                since_last = round(now - slot.last_realtime_done_at, 2) if slot.last_realtime_done_at > 0 else None
                self._spawn_observe(None, slot=slot, origin='main', urgent=True, since_last_realtime_s=since_last)
            if (slot.draft_mid_dirty
                    and not self._mode_running(slot, 'draft')
                    and not handin_waiting
                    and not slot.mention_active):
                slot.draft_mid_dirty = False
                self._spawn_observe(slot.last_editor_text if slot.last_editor_text.strip() else None, slot=slot, origin='draft', modes=('draft',))
        self._retire_idle_sessions(now)
        self._export_mirror_live()
        cur_cid = self._conv_id()
        if self._last_emitted_fleet_sig is not None and self._window_fleet_sig(cur_cid) != self._last_emitted_fleet_sig:
            self.emit(self.snapshot_state())

    def _retire_idle_sessions(self, now: float | None = None) -> list[str]:
        """Evict background session slots idle past SESSION_IDLE_RETIRE_S while keeping shared channels alive."""
        cur = time.monotonic() if now is None else now
        retired: list[str] = []
        for sid, slot in list(self.slots.items()):
            if self.session.get('bound') and self._is_fg(sid):
                continue
            if slot.obs_running or slot.active_ops > 0 or slot.obs_dirty or slot.handin_pending or slot.handin_mid_dirty or slot.draft_mid_dirty or (slot.polish_task is not None and not slot.polish_task.done()):
                continue
            idle_s = cur - slot.last_activity_at
            if idle_s < SESSION_IDLE_RETIRE_S:
                continue
            slot.session_gen += 1
            for old_tr in slot.route_tracks.values():
                self._schedule_close_tid(old_tr.provider, old_tr.tid)
            for tk_ui, old_ctid in list(slot.consult_threads.items()):
                meta = slot.consult_meta.get(tk_ui)
                prov = meta[0] if isinstance(meta, tuple) and meta else ''
                self._schedule_close_tid(prov, old_ctid)
            self.slots.pop(sid, None)
            self.store.retire_conversation(sid)
            self.discussions.pop(sid, None)
            self._loaded_disc_cids.discard(sid)
            self._delete_discussions_file(sid)
            self._seen_risks = {k for k in self._seen_risks if k[0] != sid}
            nudge_hook.clear_session_nudges(sid, nudge_dir=self.nudge_dir, platform=slot.platform, clear_sent=True)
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
            slot.last_draft_idea_sig = self._draft_idea_sig(self._load_native_snapshot(slot, sid, slot.platform))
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
                        promoted_from_bg = not any(
                            k[0] in ('realtime', 'handin') and tr.tid is not None for k, tr in slot.route_tracks.items()
                        )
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
        if not switched:
            cur_has = bool(slot.last_editor_text.strip())
            if (cur_has, self._ime_composing, slot.mention_active) != (prev_has, prev_ime, prev_mention_active):
                self.emit(self.snapshot_state())
        if newly_created or promoted_from_bg:
            self._check_file_stat(slot)
            collector.tail_session(slot.platform, slot.record_path, slot.tail)
            slot.last_draft_idea_sig = self._draft_idea_sig(self._load_native_snapshot(slot, slot.session_id, slot.platform))
            slot.main_dirty = True
            slot.draft_mid_dirty = True
            target_mode = 'realtime' if (slot.tail.in_progress and not slot.mention_active) else 'handin'
            if not self._mode_running(slot, target_mode):
                slot.main_dirty = False
                if slot.editor_dirty and slot.last_editor_text.strip():
                    slot.obs_dirty = True
                    slot.dirty_since = time.monotonic()
                else:
                    slot.obs_dirty = False
                    slot.dirty_since = 0.0
                self._spawn_observe(None, slot=slot, origin='main')

    async def _ensure_codex(self, profile: str | None = None) -> CodexChannel:
        eff = self._norm_codex_key(profile)
        ch = self.codex_channels.get(eff)
        if ch is None and eff == '.codex':
            ch = self.codex_channels.get(None)
        if ch is None:
            ch = CodexChannel(eff)
            self.codex_channels[eff] = ch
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

    def _schedule_close_channel_thread(self, ch, tid: str | None) -> None:
        if not tid or ch is None or not hasattr(ch, 'close_thread'):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(ch.close_thread(tid))
        self._bg_tasks.add(task)
        task.add_done_callback(lambda t: (self._bg_tasks.discard(t), None if t.cancelled() else t.exception()))

    def _schedule_close_tid(self, provider: str, tid: str | None) -> None:
        if not tid:
            return
        prov = str(provider or '')
        if prov == 'Codex':
            for ch in list(self.codex_channels.values()):
                if tid in getattr(ch, '_open_threads', ()):
                    self._schedule_close_channel_thread(ch, tid)
                    break
        elif prov == 'AGY':
            for ch in list(self.agy_channels.values()):
                if tid in getattr(ch, '_open_sessions', ()):
                    self._schedule_close_channel_thread(ch, tid)
                    break
        elif self._is_custom_provider(prov):
            ch = self.custom_channels.get(self._custom_api_id(prov))
            if ch is not None:
                self._schedule_close_channel_thread(ch, tid)

    @staticmethod
    def _reset_track(track: ThreadTrack, *, tid: str | None, turn_id: str) -> None:
        track.tid = tid
        track.turn_id = turn_id
        track.turns = 0
        track.bytes = 0
        track.surge_cursor = surge_models.TrackCursor()

    def _resolve_observe_track(
        self,
        s: SessionSlot,
        *,
        mode: str,
        exec_provider: str,
        model: str,
        source_platform: str,
        codex_profile: str | None = None,
        agy_profile: str | None = None,
    ) -> tuple[ThreadTrack, bool, int]:
        track_model_key = str(model or '')
        eff_cdx_prof = codex_profile if codex_profile is not None else (self._resolve_codex_profile(s) if exec_provider == 'Codex' else None)
        eff_agy_prof = agy_profile if agy_profile is not None else (self._resolve_account('AGY', s) if exec_provider == 'AGY' else None)
        norm_agy = (locator.agy_account(eff_agy_prof) or 'default') if exec_provider == 'AGY' else ''
        norm_cdx = self._norm_codex_key(eff_cdx_prof) if exec_provider == 'Codex' else ''
        if exec_provider == 'AGY':
            sp = locator.split_agy_model(track_model_key, force_low=False)
            if sp:
                track_model_key = sp[0]
            if norm_agy and norm_agy != 'default':
                track_model_key = f'{track_model_key}@{norm_agy}'
        elif exec_provider == 'Codex' and norm_cdx and norm_cdx != '.codex':
            track_model_key = f'{track_model_key}@{norm_cdx}'
        track_key = (mode, exec_provider, track_model_key)
        track = s.route_tracks.get(track_key)
        if track is None:
            track = ThreadTrack(provider=exec_provider, model=track_model_key)
            s.route_tracks[track_key] = track
        if exec_provider == 'Codex':
            track.account_id = norm_cdx
        elif exec_provider == 'AGY':
            track.account_id = norm_agy
        elif self._is_custom_provider(exec_provider):
            track.account_id = self._custom_api_id(exec_provider)
        max_delta_turns = _max_delta_turns(exec_provider)
        rotate = self._track_needs_rotate(track, exec_provider)
        return track, rotate, max_delta_turns

    def _build_cross_window_context(self, s: SessionSlot, cid: str) -> str:
        def _norm_p(p: str, base: str = '') -> str:
            raw = str(p or '').strip()
            if not raw:
                return ''
            if os.path.isabs(raw):
                return os.path.normcase(os.path.normpath(raw)).replace('\\', '/')
            base_s = str(base or '').strip()
            if not base_s or not os.path.isabs(base_s):
                return ''
            return os.path.normcase(os.path.normpath(os.path.join(base_s, raw))).replace('\\', '/')

        def _norm_files(files, base: str) -> set[str]:
            out: set[str] = set()
            for f in files:
                nf = _norm_p(f, base)
                if nf:
                    out.add(nf)
            return out

        cur_cwd_raw = s.cwd or ''
        cur_files = _norm_files(collector._extract_turn_edited_files(s.tail), cur_cwd_raw)

        sections: list[str] = []

        # Block 1: real-time concurrent file edits across other active windows
        if cur_files:
            now_mono = time.monotonic()
            conflicts: list[str] = []
            for other_cid, other_slot in self.slots.items():
                if other_cid == cid:
                    continue
                if not other_slot.tail.in_progress and (other_slot.last_edit_at <= 0.0 or now_mono - other_slot.last_edit_at > 1800):
                    continue
                other_files = _norm_files(collector._extract_turn_edited_files(other_slot.tail), other_slot.cwd or '')
                if not other_files:
                    continue
                ov = sorted(cur_files & other_files)
                if not ov:
                    continue
                label = other_slot.title or other_cid[:8]
                state_txt = '进行中' if other_slot.tail.in_progress else '近期刚改'
                conflicts.append(f'- 窗口「{label}」（{state_txt}）也涉及：{", ".join(ov[:4])}')
                if len(conflicts) >= 3:
                    break
            if conflicts:
                sections.append('【并发编辑提醒（实况）】\n' + '\n'.join(conflicts))

        # Block 2: recent risk history from other windows on same file or project
        if self._recent_risk_history:
            now_wall = time.time()
            cur_proj_root = _norm_p(str(s.resolved_doc_root or ''))
            cur_cwd = _norm_p(cur_cwd_raw)
            seen_summaries: set[str] = set()
            lessons: list[str] = []
            for item in reversed(self._recent_risk_history):
                ts = float(item.get('ts') or 0.0)
                if ts > 0 and (now_wall - ts > 86400):
                    continue
                item_sid = str(item.get('session_id') or '')
                if item_sid and item_sid == cid:
                    continue
                item_cwd_raw = str(item.get('cwd') or '')
                item_files = _norm_files(item.get('files') or (), item_cwd_raw)
                item_proj_root = _norm_p(str(item.get('project_root') or ''))
                item_cwd = _norm_p(item_cwd_raw)
                file_hit = bool(cur_files and item_files and (cur_files & item_files))
                root_hit = False
                if cur_proj_root and item_proj_root:
                    root_hit = (cur_proj_root == item_proj_root)
                elif not cur_proj_root and not item_proj_root and cur_cwd and item_cwd:
                    root_hit = (cur_cwd == item_cwd)
                if not (file_hit or root_hit):
                    continue
                summ = ' '.join(str(item.get('summary') or '').split())[:120]
                if not summ or summ in seen_summaries:
                    continue
                seen_summaries.add(summ)
                hhmm = time.strftime('%H:%M', time.localtime(ts)) if ts > 0 else '--:--'
                lessons.append(f'- [{hhmm}] {summ}')
                if len(lessons) >= 3:
                    break
            if lessons:
                sections.append('【同项目近期踩雷前科（仅供查旧案，非实时编辑状态）】\n' + '\n'.join(lessons))

        return '\n\n'.join(sections)

    def _build_observe_runtime_tail(
        self,
        s: SessionSlot,
        route: RouteSpec,
        cid: str = '',
    ) -> str:
        eff_cid = cid or s.session_id or self._conv_id()
        if route.mode == 'realtime':
            head = '【本次去向】主AI执行中轻拍（不输出 ---PHRASING---）'
            xw = self._build_cross_window_context(s, eff_cid)
            return f'{head}\n\n{xw}' if xw else head
        if route.mode == 'handin':
            return (
                '【本次去向】主AI执行中轻拍（仅面向主AI，不输出 ---PHRASING---）'
                if (s.tail.in_progress and not s.mention_active)
                else '【本次去向】主AI下一轮跨轮提醒（仅面向主AI，不输出 ---PHRASING---）'
            )
        return '【本次去向】面向用户（独立第三者思路、方向拆弹与关键取舍，不向主AI发轻拍）'

    async def _prepare_observe_channel(
        self,
        gen: int,
        s: SessionSlot,
        track: ThreadTrack,
        *,
        exec_provider: str,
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
            old_tid = track.tid
            tid = await ch.open_thread(model, obs_contract, effort=effort)
            self._reset_track(track, tid=tid, turn_id=turn_id)
            if old_tid and old_tid != tid:
                if old_tid in getattr(ch, '_open_threads', ()) and hasattr(ch, 'close_thread'):
                    await ch.close_thread(old_tid)
                else:
                    self._schedule_close_tid(exec_provider, old_tid)
        return ch

    async def _invoke_observe_channel(
        self,
        track: ThreadTrack,
        *,
        ch,
        model: str,
        text_in: str,
        on_delta,
        images,
        effort: str | None,
    ):
        turn_res = await ch.run_turn(track.tid, model, text_in, on_delta, effort=effort, images=images)
        if isinstance(turn_res, dict) and (new_tid := (turn_res.get('tid') or turn_res.get('sid'))) and new_tid != track.tid:
            track.tid = new_tid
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
    def _resolve_project_north_star(
        s: SessionSlot,
        cid: str,
        facts: dict,
        extra_goal: str = '',
        *,
        include_project_memory: bool = True,
    ) -> str:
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
        if include_project_memory:
            _add(str((facts or {}).get('project_memory') or ''))
        return '\n\n'.join(parts)

    def _load_native_snapshot(self, s: SessionSlot, cid: str, source_platform: str) -> surge_models.NativeSnapshot | None:
        loader = _NATIVE_SOURCE_LOADERS.get(source_platform)
        if loader is None:
            return None
        kw = {}
        if source_platform == 'Codex':
            kw['fallback_profiles'] = locator.list_codex_accounts()
        return loader(
            cid=cid,
            record_path=s.record_path,
            profile=s.profile,
            cwd=s.cwd,
            model=s.model,
            fallback_turn_id=s.tail.turn_id,
            cache=s.native_cache,
            **kw,
        )

    def _packet_context(self, s: SessionSlot, cid: str, platform: str) -> tuple[surge_models.NativeSnapshot | None, dict]:
        snap = self._load_native_snapshot(s, cid, platform)
        facts = collector.collect_facts(s.cwd, s.tail)
        return snap, self._backfill_sticky_doc_root(s, facts)

    def _build_observe_packet(
        self,
        *,
        s: SessionSlot,
        cid: str,
        snap: surge_models.NativeSnapshot | None,
        mode: str,
        rotate: bool,
        turn_id: str,
        facts: dict,
        active_ops: list[dict],
        all_disc: list[dict],
        new_disc: list[dict],
        editor_text: str | None,
        runtime_tail: str,
        force_delta: bool,
        subagent_summary: str,
        track_surge_cursor: surge_models.TrackCursor,
    ) -> tuple[str, surge_models.TrackCursor, bool]:
        """Build packet exclusively via the native surge compiler (no collector fallback)."""
        if snap is None:
            if mode not in ('draft', 'polish', 'consult'):
                return '', track_surge_cursor.clone(), False
            user_msgs = [surge_models.UserMessage.from_text(f'U{i:03d}', str(txt).strip()) for i, txt in enumerate(s.tail.user_messages, start=1)]
            fallback_events: list[surge_models.SurgeEvent] = []
            if mode == 'polish' and s.tail.assistant_finals:
                last_ai_txt = str(s.tail.assistant_finals[-1] or '').strip()
                if last_ai_txt:
                    fallback_events.append(surge_models.SurgeEvent(
                        seq=1, ts='', kind='交卷', handle='final',
                        turn_id=turn_id or s.tail.turn_id or mode,
                        u_num=(user_msgs[-1].label if user_msgs else 'U000'),
                        title=last_ai_txt,
                    ))
            snap = surge_models.NativeSnapshot(
                platform=s.platform or '',
                sig=(f'{mode}-empty', cid, len(user_msgs)),
                env=surge_models.EnvContext(cwd=s.cwd or '', model=s.model or ''),
                events=fallback_events,
                user_msgs=user_msgs,
                turn_id=turn_id or s.tail.turn_id or mode,
                u_num=(user_msgs[-1].label if user_msgs else 'U000'),
                default_u_num='U000',
            )
        rejected = self.store.rejected.get(cid)
        proj_ns = self._resolve_project_north_star(
            s, cid, facts,
            extra_goal=snap.extra_north_star,
            include_project_memory=(mode != 'polish'),
        )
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
            start_label=(snap.user_msgs[0].label if snap.user_msgs else snap.default_u_num),
            rejected_directions=rejected,
            recent_discussions=(all_disc if rotate else new_disc),
            editor_text=editor_text,
            subagent_summary=subagent_summary,
            runtime_tail=runtime_tail,
            force_emit=force_delta,
            allow_empty_delta=(mode in ('realtime', 'handin', 'draft', 'consult')),
        )
        return pkt_obj.text, staged_sc, bool(pkt_obj.need_full_tail)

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
        pkt: str,
        all_disc: list,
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
        codex_profile: str = '',
    ) -> None:
        tools_adv_obs = max(0, len(s.tail.tool_events) - start_tool_count)
        if stale_turn:
            denied_recs: list[dict] = []
            retracted_ids: list[str] = []
            rec = None
        else:
            if tail and eff_audience == 'user' and self._is_fg(cid):
                self.emit({
                    'type': 'stream', 'opinion_id': stream_oid, 'track': 'observe', 'thread_id': None,
                    'delta': tail, 'done': False, 'priority': parsed.priority, 'stance': parsed.stance,
                    **stream_meta,
                })
            pending_retracts = list(parsed.retract_ids)
            if not pending_retracts and parsed.action == 'retract' and parsed.target_id:
                pending_retracts = [parsed.target_id]
            denied_recs = []
            for rid in pending_retracts:
                explicit_tok = str(parsed.retract_reasons.get(str(rid)) or '').lower()
                deny_rec = self.store.retract(
                    cid, rid, source_track=route.mode,
                    reason=explicit_tok or 'unspecified', turn_id=turn_id,
                )
                if deny_rec is not None:
                    denied_recs.append(deny_rec)
            retracted_ids = [str(d['ref_id']) for d in denied_recs]
            if parsed.action == 'opinion':
                rec = self.store.apply(cid, turn_id, 'observe', parsed, oid=oid, origin=eff_origin, audience=eff_audience, source_track=route.mode)
            else:
                rec = None
            exec_live_nudge_window = bool(route.allow_nudge and s.tail.in_progress and not s.mention_active)
            if rec and route.mode == 'handin' and not exec_live_nudge_window:
                if not self.quiet and not s.mention_active:
                    co_level = 'hard' if rec.get('priority') == 'risk' else 'soft'
                    co_anchor_idx = (len(s.branch_anchors) - 1) if s.branch_anchors else None
                    co_anchor_fp = s.branch_anchors[-1][1] if s.branch_anchors else ''
                    co_res = nudge_hook.write_nudge_detailed(
                        cid, turn_id, rec['opinion_id'], rec['summary'], rec['body'],
                        ttl_seconds=600, nudge_dir=self.nudge_dir, level=co_level,
                        revision=rec['revision'], platform=source_platform, carry_over=True,
                        source_track=route.mode, ref_id=str(rec.get('ref_id') or ''),
                        enqueued_tool_count=len(s.tail.tool_events), observe_elapsed_ms=None,
                        origin_anchor_idx=co_anchor_idx, origin_anchor_fp=co_anchor_fp,
                    )
                    if co_res['ok']:
                        rec['nudge_queued'] = True
                    trace_log.log_event(
                        'core', 'nudge', 'carryover_enqueued',
                        session_id=cid, turn_id=turn_id, opinion_id=rec['opinion_id'], trace_id=trace_id,
                        data={'result': co_res['result'], 'level': co_level, 'revision': rec['revision'], 'platform': source_platform, 'source_track': route.mode},
                    )
                ref_oid = str(rec.get('ref_id') or rec['opinion_id'])
                if route.mode == 'handin' and ref_oid in s.sent_nudge_meta:
                    inj_meta_up = s.sent_nudge_meta.pop(ref_oid, None)
                    up_track = nudge_hook.norm_source_track((inj_meta_up or {}).get('source_track'))
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=turn_id, opinion_id=str(rec['opinion_id']), trace_id=trace_id,
                        data={
                            'outcome': 'unfixed_at_handin',
                            'was_received': bool((inj_meta_up or {}).get('received')),
                            'revision': rec['revision'],
                            'platform': source_platform,
                            **({'source_track': up_track} if up_track else {}),
                        },
                    )
            if not is_draft and rec and rec.get('priority') == 'risk':
                self._record_recent_risk(
                    s.cwd or '',
                    set(collector._extract_turn_edited_files(s.tail)),
                    str(rec.get('summary') or ''),
                    session_id=cid,
                    project_root=str(s.resolved_doc_root or ''),
                )
            self.store.mark_done(cid, turn_id, pkt)
            if handin_forced:
                s.handin_done_sig = handin_sig
                cur_sig = (s.tail.turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx)
                if cur_sig == handin_sig:
                    s.handin_pending = False
                    s.handin_since = 0.0
        track.sent_disc_total = len(all_disc)
        if not is_draft:
            s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
            if turn_id and not stale_turn:
                s.active_turn_id = turn_id
        track.turns += 1 + extra_turns
        track.bytes += sent_bytes
        track.turn_id = turn_id
        ttft_ms = round(float(tr['ttft']) * 1000, 1) if isinstance(tr.get('ttft'), (int, float)) else None
        total_ms = round((float(tr['total']) if isinstance(tr.get('total'), (int, float)) else (time.perf_counter() - obs_t0)) * 1000, 1)
        raw_out_str = ''.join(raw_chunks)
        tool_call_count = int(tr.get('tool_call_count') or 0)
        empty_after_tools = (tool_call_count > 0 and not raw_out_str.strip())
        obs_done_data = {
            'model': model, 'effort': effort or 'follow', 'platform': source_platform, 'exec_provider': exec_provider, 'origin': eff_origin, 'audience': eff_audience,
            **({'codex_profile': codex_profile} if exec_provider == 'Codex' and codex_profile else {}),
            'mode': route.mode, 'handin_forced': handin_forced,
            'cwd': s.cwd or '',
            **({'project_root': str(s.resolved_doc_root)} if s.resolved_doc_root else {}),
            'files': sorted(set(collector._extract_turn_edited_files(s.tail))),
            'ttft_ms': ttft_ms, 'total_ms': total_ms,
            'usage': tr.get('usage') or {},
            'tool_call_count': tool_call_count,
            'image_count': int(tr.get('image_count', len(new_images))),
            'image_fallback': bool(tr.get('image_fallback', False)),
            'transient_retry': bool(tr.get('transient_retry', False)),
            'raw_output': raw_out_str,
            **({'empty_after_tools': True} if empty_after_tools else {}),
            'action': parsed.action, 'focus': parsed.focus,
            'priority': parsed.priority, 'stance': parsed.stance,
            'nudge': parsed.nudge, 'target_id': parsed.target_id,
            'ref_id': str(rec.get('ref_id') or '') if rec else '',
            'retracted_ids': retracted_ids,
            'deny_records': [{'id': d['opinion_id'], 'ref_id': d['ref_id'], 'reason': d['reason']} for d in denied_recs],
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
        if empty_after_tools:
            trace_log.log_event(
                'core', 'observe', 'observe_empty_after_tools',
                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                data={
                    'mode': route.mode,
                    'exec_provider': exec_provider,
                    'model': model,
                    'tool_call_count': tool_call_count,
                    'total_ms': total_ms,
                    'usage': tr.get('usage') or {},
                },
            )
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
                        **({'source_track': route.mode} if route.mode else {}),
                        'level': 'hard' if parsed.priority == 'risk' else 'soft',
                        'summary': parsed.summary,
                        'evidence': parsed.body,
                        'evicted': [],
                        'current_turn_id': s.tail.turn_id,
                        'tools_advanced_during_observe': tools_adv_obs,
                    },
                )
        else:
            first_reason = 'unspecified'
            for idx_r, deny_rec in enumerate(denied_recs):
                rid = str(deny_rec['ref_id'])
                d_id = str(deny_rec['opinion_id'])
                explicit_tok = str(deny_rec.get('reason') or '').lower()
                if explicit_tok in ('resolved', 'self_corrected'):
                    retract_kind, event_reason = 'resolved', 'self_corrected'
                elif explicit_tok in ('obsolete', 'superseded'):
                    retract_kind, event_reason = 'obsolete', 'obsolete'
                elif rec is not None:
                    retract_kind, event_reason = 'superseded', 'obsolete'
                else:
                    retract_kind, event_reason = 'unspecified', 'unspecified'
                if idx_r == 0:
                    first_reason = event_reason
                deny_q = nudge_hook.append_nudge_deny(
                    cid, turn_id, d_id, rid,
                    source_track=route.mode, reason=retract_kind,
                    nudge_dir=self.nudge_dir, platform=source_platform,
                )
                inj_meta = s.sent_nudge_meta.get(rid)
                ret_data: dict = {
                    'deny_id': d_id,
                    'source_track': route.mode,
                    'reason': event_reason,
                    'retract_kind': retract_kind,
                    'was_injected': inj_meta is not None,
                    'was_received': bool((inj_meta or {}).get('received')),
                    'deny_appended_to_queue': bool(deny_q.get('ok')),
                }
                if inj_meta is not None:
                    ret_data['tools_after_inject'] = max(0, len(s.tail.tool_events) - int(inj_meta.get('tool_count_at_sent', 0)))
                    ret_data['seconds_after_inject'] = round(max(0.0, time.time() - float(inj_meta.get('sent_at', time.time()))), 2)
                    ret_track = nudge_hook.norm_source_track(inj_meta.get('source_track'))
                    outcome_lbl = (
                        'resolved_after_nudge' if retract_kind == 'resolved'
                        else ('obsolete_after_nudge' if retract_kind in ('obsolete', 'superseded') else 'retracted_unspecified')
                    )
                    trace_log.log_event(
                        'core', 'nudge', 'nudge_outcome',
                        session_id=cid, turn_id=turn_id, opinion_id=rid, trace_id=trace_id,
                        data={
                            'deny_id': d_id,
                            'outcome': outcome_lbl,
                            'retract_kind': retract_kind,
                            'was_received': bool(inj_meta.get('received')),
                            'tools_after_inject': ret_data['tools_after_inject'],
                            'seconds_after_inject': ret_data['seconds_after_inject'],
                            'platform': source_platform,
                            **({'source_track': ret_track} if ret_track else {}),
                        },
                    )
                trace_log.log_event('core', 'observe', 'opinion_retracted', session_id=cid, turn_id=turn_id, opinion_id=rid, trace_id=trace_id, data=ret_data)
            if retracted_ids and not rec and eff_audience == 'user':
                s.last_event = {
                    'kind': 'retracted', 'opinion_id': retracted_ids[0], 'reason': first_reason, 'ts': time.time(),
                }
        if not stale_turn and rec:
            if eff_audience == 'user':
                s.last_event = {
                    'kind': 'opinion', 'opinion_id': rec['opinion_id'], 'stance': rec['stance'],
                    'priority': rec['priority'], 'audience': rec.get('audience', 'user'), 'ts': time.time(),
                }
            if self.quiet:
                skip_reason, main_active = 'skipped_quiet', False
            elif eff_origin != 'main':
                skip_reason, main_active = 'skipped_origin_draft', False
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
                source_track=route.mode,
                enqueued_tool_count=len(s.tail.tool_events), observe_elapsed_ms=total_ms,
                tools_advanced_during_observe=tools_adv_obs,
            )
        if not stale_turn:
            s.focus_errors.pop(route.mode, None)
            if eff_audience == 'user' and parsed.focus:
                s.focus_label = parsed.focus
        if eff_audience == 'user' and self._is_fg(cid):
            self.emit({
                'type': 'stream', 'opinion_id': stream_oid, 'track': 'observe', 'thread_id': None,
                'delta': '', 'done': True, 'priority': parsed.priority, 'stance': parsed.stance,
                **stream_meta,
            })

    async def _run_observe(
        self, gen: int, editor_text: str | None, slot: SessionSlot | None = None,
        origin: str | None = None, *, urgent: bool = False, since_last_realtime_s: float | None = None,
        mode: str | None = None, force: bool = False,
    ) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        source_platform = s.platform or self.session.get('platform', '')
        raw_origin = origin if origin in ('main', 'draft') else ('draft' if (editor_text or '').strip() else 'main')
        route = ROUTE_TABLE[mode] if mode in ('realtime', 'handin', 'draft') else resolve_route(raw_origin, in_progress=s.tail.in_progress, mention_active=s.mention_active)
        exec_provider, model, effort = self._resolve_task_route(route.mode, s)
        eff_origin, eff_audience = route.origin, route.audience
        # Snapshot handin_forced & handin_sig once at entry to prevent TOCTOU race with concurrent stop transitions.
        handin_forced = bool(route.mode == 'handin' and (not s.tail.in_progress or s.mention_active or s.handin_pending))
        effective_bypass_dedup = bool(
            handin_forced if route.mode == 'handin'
            else (force if route.mode == 'draft' else route.bypass_dedup)
        )
        is_custom_exec = self._is_custom_provider(exec_provider)
        if is_custom_exec:
            custom_cfg = self.custom_apis.get(self._custom_api_id(exec_provider))
            if not custom_cfg or not custom_cfg.get('base_url'):
                trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'custom_api_missing', 'mode': route.mode, 'exec_provider': exec_provider})
                return
        if not cid or cid == 'unbound' or not model or source_platform not in ('Codex', 'AGY') or (exec_provider not in ('Codex', 'AGY') and not is_custom_exec):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'unbound', 'mode': route.mode, 'handin_forced': handin_forced})
            return
        turn_id, start_tool_count = s.tail.turn_id, len(s.tail.tool_events)
        start_branch_epoch = s.branch_epoch
        handin_sig = (turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx)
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
            s.focus_errors[route.mode] = f'核对暂未完成：{reason}'
            return
        trace_id, oid = uuid.uuid4().hex[:12], uuid.uuid4().hex[:10]
        stream_meta = {'audience': eff_audience, 'turn_id': turn_id, 'origin': eff_origin}
        all_disc = self._effective_discussions(cid)
        snap, facts = self._packet_context(s, cid, source_platform)
        if self._sync_branch_state(s, cid, source_platform, snap):
            s.main_dirty = True
            s.dirty_high_signal = True
            s.dirty_urgent = True
            self._mark_dirty(s)
            trace_log.log_event(
                'core', 'observe', 'observe_skipped',
                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                data={'reason': 'branch_rollback_detected', 'mode': route.mode, 'branch_epoch': s.branch_epoch},
            )
            return
        if snap is None and route.mode != 'draft':
            trace_log.log_event(
                'core', 'observe', 'observe_skipped',
                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                data={
                    'reason': 'native_snapshot_unavailable', 'origin': eff_origin,
                    'audience': eff_audience, 'mode': route.mode,
                    'handin_forced': handin_forced, 'exec_provider': exec_provider,
                },
            )
            if handin_forced:
                s.focus_errors[route.mode] = '交卷未完成：未能读取当前会话的原生记录'
                if self._is_fg(cid):
                    self.emit(self.snapshot_state())
            return
        user_count = len(s.tail.user_messages)
        active_ops = self.store.list_ledger(cid, origin=eff_origin, turn_id=turn_id)

        def _prepare_attempt(prof_for_attempt: str | None, agy_for_attempt: str | None = None, exec_prov_for_attempt: str | None = None):
            eff_ep = exec_prov_for_attempt or exec_provider
            tr_obj, rot, max_dt = self._resolve_observe_track(
                s, mode=route.mode, exec_provider=eff_ep, model=model,
                source_platform=source_platform, codex_profile=prof_for_attempt, agy_profile=agy_for_attempt,
            )
            n_disc = all_disc[tr_obj.sent_disc_total:]
            n_imgs: list[dict] = []
            r_tail = self._build_observe_runtime_tail(s, route, cid)
            o_con = {
                'realtime': OBSERVE_CONTRACT,
                'handin': HANDIN_OBSERVE_CONTRACT,
                'draft': DRAFT_OBSERVE_CONTRACT,
            }[route.mode]
            f_delta = bool((handin_forced and route.bypass_dedup) or (route.mode == 'draft' and force))
            sa_sum = collector.format_subagent_delta(s.subagent_tracker, initial=rot, commit=False) if not is_draft else ''
            p_txt, st_sc, n_ft = self._build_observe_packet(
                s=s, cid=cid, snap=snap, mode=route.mode, rotate=rot,
                turn_id=turn_id, facts=facts, active_ops=active_ops, all_disc=all_disc, new_disc=n_disc,
                editor_text=editor_text if eff_origin == 'draft' else None,
                runtime_tail=r_tail, force_delta=f_delta,
                subagent_summary=sa_sum, track_surge_cursor=tr_obj.surge_cursor,
            )
            return (tr_obj, rot, max_dt, n_disc, n_imgs, o_con, sa_sum, p_txt, st_sc, n_ft)

        (track, rotate, max_delta_turns,
         new_disc, new_images, obs_contract, subagent_summary,
         pkt, staged_surge_cursor, need_full_tail) = _prepare_attempt(locked_cdx_profile, locked_agy_profile, exec_provider)
        if not pkt.strip():
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'empty_packet', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not is_draft:
                s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
                if turn_id and track.tid is not None:
                    s.active_turn_id = turn_id
            return
        if not effective_bypass_dedup and self.store.has_done(cid, turn_id, pkt):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'dedup_has_done', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not is_draft:
                s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
            return
        start_data = {'platform': source_platform, 'exec_provider': exec_provider, 'model': model, 'effort': effort or 'follow', 'rotate': rotate, 'max_delta_turns': max_delta_turns, 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'handin_direction_contract': (route.mode == 'handin'), 'surge_native': (snap is not None), 'need_full_tail': need_full_tail, 'turn_boundary': bool(route.mode != 'draft' and not rotate and track.turn_id and track.turn_id != turn_id), 'urgent': urgent, 'since_last_realtime_s': since_last_realtime_s, 'packet_len': len(pkt), 'packet': pkt, 'project_memory_len': len(facts.get('project_memory') or ''), 'subagent_summary_len': len(subagent_summary), 'image_count': len(new_images), 'active_opinion_count': len(active_ops), 'new_disc_count': len(new_disc)}
        if exec_provider == 'Codex':
            start_data['codex_profile'] = locked_cdx_label
        trace_log.log_event('core', 'observe', 'observe_start', session_id=cid, turn_id=turn_id, trace_id=trace_id, data=start_data)
        obs_t0, ran_model_call = time.perf_counter(), False
        parser_ref = [StreamParser()]
        _stream_oid = lambda: oid
        self._begin_op(s)
        try:
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
            while True:
                ch = None
                parser, pushed_focus, raw_chunks = StreamParser(), '', []
                parser_ref[0] = parser
                def _on_delta(chunk: str) -> None:
                    nonlocal pushed_focus
                    if gen != s.session_gen or s.branch_epoch != start_branch_epoch: return
                    cur_p = parser_ref[0]
                    raw_chunks.append(chunk); out = cur_p.feed(chunk)
                    if turn_id and s.tail.turn_id and turn_id != s.tail.turn_id: return
                    if cur_p.focus and cur_p.focus != pushed_focus:
                        pushed_focus = cur_p.focus
                        if eff_audience == 'user':
                            s.focus_label = cur_p.focus
                            if self._is_fg(cid): self.emit(self.snapshot_state())
                    if out and eff_audience == 'user' and self._is_fg(cid):
                        self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': out, 'done': False, 'priority': cur_p.priority, 'stance': cur_p.stance, **stream_meta})
                try:
                    ch = await self._prepare_observe_channel(gen, s, track, exec_provider=exec_provider, rotate=rotate, model=model, effort=effort, obs_contract=obs_contract, turn_id=turn_id, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile)
                    if ch is None: return
                    text_in = pkt
                    ran_model_call = True
                    turn_res = await self._invoke_observe_channel(track, ch=ch, model=model, text_in=text_in, on_delta=_on_delta, images=new_images, effort=effort)
                    if gen != s.session_gen: return
                    if pool_plat == 'Codex':
                        self._account_last_used['Codex'] = locked_cdx_label
                    elif pool_plat == 'AGY':
                        self._account_last_used['AGY'] = locked_agy_profile or 'default'
                    elif pool_plat == 'Custom':
                        self._account_last_used['Custom'] = locked_custom_id
                    tr = turn_res if isinstance(turn_res, dict) else {}
                    rolled_back = (s.branch_epoch != start_branch_epoch)
                    stale_turn = (
                        rolled_back
                        or len(s.tail.user_messages) != user_count
                        or bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id)
                    )
                    # Commit delivered cursor on normal turn advance (never on branch rollback).
                    if not rolled_back:
                        track.surge_cursor.commit(staged_surge_cursor)
                        if subagent_summary and not is_draft:
                            collector.format_subagent_delta(s.subagent_tracker, initial=rotate, commit=True)
                    tail, parsed = parser.finish()
                    sent_bytes, extra_turns = len(text_in.encode('utf-8')), 0
                    self._apply_observe_outcome(s=s, cid=cid, turn_id=turn_id, trace_id=trace_id, oid=oid, stream_oid=_stream_oid(), stream_meta=stream_meta, route=route, source_platform=source_platform, exec_provider=exec_provider, model=model, effort=effort, eff_origin=eff_origin, eff_audience=eff_audience, handin_forced=handin_forced, handin_sig=handin_sig, track=track, is_draft=is_draft, pkt=pkt, all_disc=all_disc, new_images=new_images, raw_chunks=raw_chunks, tr=tr, tail=tail, parsed=parsed, sent_bytes=sent_bytes, extra_turns=extra_turns, start_tool_count=start_tool_count, obs_t0=obs_t0, stale_turn=stale_turn, codex_profile=locked_cdx_label)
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
                        await self._reset_channel(exec_provider, codex_profile=locked_cdx_profile, agy_profile=locked_agy_profile, expected_ch=ch)
                        self._reset_track(track, tid=None, turn_id='')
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
                            (track, rotate, max_delta_turns,
                             new_disc, new_images, obs_contract, subagent_summary,
                             pkt, staged_surge_cursor, need_full_tail) = _prepare_attempt(locked_cdx_profile, locked_agy_profile, exec_provider)
                            continue
                        trace_log.log_event(
                            'core', 'account_pool',
                            'codex_pool_exhausted' if pool_plat == 'Codex' else 'account_pool_exhausted',
                            session_id=cid, turn_id=turn_id, trace_id=trace_id,
                            data={'platform': pool_plat, 'tried_profiles': sorted(tried_accounts), 'mode': route.mode},
                        )
                        if handin_forced and (s.tail.turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx) == handin_sig:
                            s.handin_pending = False; s.handin_since = 0.0
                        reason = self._pool_unavailable_reason(pool_plat, str(model or '') if pool_plat == 'Custom' else '')
                        s.focus_errors[route.mode] = f'核对暂未完成：{reason}'
                        if eff_audience == 'user' and self._is_fg(cid):
                            self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': '', 'done': True, **stream_meta})
                        break
                    raise
        except asyncio.CancelledError:
            trace_log.log_event('core', 'observe', 'observe_cancelled', session_id=cid, turn_id=turn_id, trace_id=trace_id, data={'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1)}); return
        except Exception as e:
            cdx_profile = locked_cdx_label if exec_provider == 'Codex' else None
            label, reset_thread, reset_channel = _classify_channel_error(e, provider=exec_provider, codex_profile=cdx_profile)
            trace_log.log_event('core', 'observe', 'observe_error', session_id=cid, turn_id=turn_id, trace_id=trace_id, data={**_log_error_fields(e, provider=exec_provider, label=label), 'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1), 'exec_provider': exec_provider, **({'codex_profile': cdx_profile} if exec_provider == 'Codex' else {})})
            if gen == s.session_gen:
                if handin_forced and (s.tail.turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx) == handin_sig:
                    s.handin_pending = False; s.handin_since = 0.0
                if reset_thread:
                    old_tid = track.tid
                    self._reset_track(track, tid=None, turn_id='')
                    if not reset_channel and old_tid and (cur_ch := locals().get('ch')) is not None and hasattr(cur_ch, 'close_thread'):
                        await cur_ch.close_thread(old_tid)
                if reset_channel:
                    if getattr(e, 'already_reset', False):
                        eff_acc = (
                            self._norm_codex_key(locked_cdx_profile) if exec_provider == 'Codex'
                            else ((locator.agy_account(locked_agy_profile) or 'default') if exec_provider == 'AGY'
                                  else (self._custom_api_id(exec_provider) if self._is_custom_provider(exec_provider) else ''))
                        )
                        self._invalidate_channel_threads(exec_provider, eff_acc)
                    else:
                        await self._reset_channel(exec_provider, locked_cdx_profile, locked_agy_profile, expected_ch=ch)
                s.focus_errors[route.mode] = f'核对暂未完成：{label}'
                if eff_audience == 'user' and self._is_fg(cid): self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': '', 'done': True, **stream_meta})
        finally:
            if gen == s.session_gen:
                if ran_model_call and (route.mode == 'realtime' or handin_forced):
                    s.last_realtime_done_at = time.monotonic()
                self._end_op(s)
                if self._is_fg(cid): self.emit(self.snapshot_state())
                elif self._background_risk_sig(self._conv_id()) != self._last_emitted_bg_sig:
                    ui_snap = self.snapshot_state()
                    trace_log.log_event('core', 'observe', 'background_risks_changed', session_id=self._conv_id(), data={'background_risks': ui_snap['status']['background_risks']})
                    self.emit(ui_snap)

    async def handle_ask(self, msg: dict) -> None:
        prompt = str(msg.get('prompt') or '').strip()
        if not prompt:
            return
        is_mirror = self._is_remote_mirror_active()
        mirror_sess = (self._mirror_view.get('session') or {}) if is_mirror else {}
        angle = str(msg.get('angle') or 'free')
        source = str(msg.get('source') or '')
        extra_meta = {'prompt': prompt, **({'source': source} if source else {})}
        if is_mirror:
            cid = str(mirror_sess.get('id') or '').strip()
            slot = self._mirror_slot(cid)
        else:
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
        def _ask_is_fg() -> bool:
            if is_mirror:
                return self._is_remote_mirror_active() and str((self._mirror_view.get('session') or {}).get('id') or '').strip() == cid
            return self._is_fg(cid)
        source_platform = (str(mirror_sess.get('platform') or '') if is_mirror else (slot.platform or self.session.get('platform', '')))
        route_slot = slot
        if is_mirror and not slot.platform and source_platform in ('Codex', 'AGY'):
            route_slot = SessionSlot(session_id=cid, platform=source_platform, title=str(mirror_sess.get('title') or ''))
        exec_provider, model, effort = self._resolve_task_route('consult', route_slot)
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
            if _ask_is_fg():
                self.emit(self.snapshot_state())
            return
        self._begin_op(slot)
        slot.ask_inflight += 1
        self._set_ask_inflight(+1, cid)
        if _ask_is_fg():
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
                ch = None
                in_append = False
                buf.clear()
                pending_out = ''
                consult_key_model = str(model or '')
                ask_eff_acc = (
                    self._norm_codex_key(locked_cdx_ask) if ask_pool_plat == 'Codex'
                    else ((locator.agy_account(locked_agy_ask) or 'default') if ask_pool_plat == 'AGY' else locked_custom_ask_id)
                )
                consult_key = (exec_provider, consult_key_model, ask_eff_acc)
                ctid = slot.consult_threads.get(tid_ui)
                prev_meta = slot.consult_meta.get(tid_ui)
                if ctid is not None and prev_meta is not None and prev_meta != consult_key:
                    old_ctid = slot.consult_threads.pop(tid_ui, None)
                    slot.consult_meta.pop(tid_ui, None)
                    slot.consult_cursors.pop(tid_ui, None)
                    if old_ctid:
                        self._schedule_close_tid(prev_meta[0], old_ctid)
                    ctid = None
                ask_images: list[dict] = []
                ask_phase = 'initial'

                def _emit_consult_text(text: str) -> None:
                    nonlocal pending_out
                    if not text:
                        return
                    buf.append(text)
                    pending_out += text
                    if out := _flush_consult(False):
                        if _ask_is_fg():
                            self.emit({
                                'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                                'delta': out, 'done': False, 'priority': 'normal', 'stance': consult_stance,
                            })

                def _on_delta(chunk: str) -> None:
                    if not _ask_valid():
                        return
                    _emit_consult_text(chunk)

                def _build_consult_query(*, is_initial: bool) -> tuple[str, surge_models.TrackCursor, list[dict]]:
                    if is_mirror:
                        m_lines = [
                            f"【远端镜像会话上下文】\n标题：{mirror_sess.get('title') or ''}",
                            f"当前焦点：{mirror_sess.get('focus_label') or ''}",
                        ]
                        m_ops = mirror_sess.get('opinions') or []
                        if m_ops:
                            m_lines.append('当前意见：')
                            for op in m_ops:
                                if isinstance(op, dict):
                                    m_lines.append(f"- {op.get('summary') or ''}\n  {op.get('body') or ''}")
                        ctx_m = '\n'.join(m_lines)
                        if is_initial:
                            return f"【视角】{angle}\n\n{ctx_m}\n\n【用户提问】\n{prompt}", surge_models.TrackCursor(), []
                        return f"【视角】{angle}\n\n{ctx_m}\n\n【用户追问】\n{prompt}", surge_models.TrackCursor(), []
                    snap_q, facts_q = self._packet_context(slot, cid, source_platform)
                    if is_initial:
                        staged_sc = surge_models.TrackCursor()
                    else:
                        prev_sc = slot.consult_cursors.get(tid_ui) or surge_models.TrackCursor()
                        staged_sc = prev_sc.clone()
                    active_ops_q = self.store.list_sorted(cid)
                    no_snap_note = '【注：当前会话暂无可读原生记录，以下仅基于已有北极星与用户提问作答】' if snap_q is None else ''
                    ctx_q, staged_sc, _nft = self._build_observe_packet(
                        s=slot, cid=cid, snap=snap_q, mode='consult', rotate=is_initial,
                        turn_id=slot.tail.turn_id, facts=facts_q, active_ops=active_ops_q,
                        all_disc=[], new_disc=[], editor_text=None,
                        runtime_tail=no_snap_note, force_delta=is_initial, subagent_summary='',
                        track_surge_cursor=staged_sc,
                    )
                    if is_initial:
                        return f"【视角】{angle}\n\n{ctx_q}\n\n【用户提问】\n{prompt}", staged_sc, []
                    if ctx_q.strip():
                        return f"【视角】{angle}\n\n【自上次询问以来的最新进展】\n{ctx_q}\n\n【用户追问】\n{prompt}", staged_sc, []
                    return f"【视角】{angle}\n\n【用户追问】\n{prompt}", staged_sc, []

                try:
                    ch = await self._ensure_channel(exec_provider, slot, codex_profile=locked_cdx_ask, agy_profile=locked_agy_ask)
                    if ch is None:
                        raise RuntimeError('自定义 API 未配置或已被删除')
                    is_init_q = ctid is None
                    full_q, staged_sc_q, ask_images = _build_consult_query(is_initial=is_init_q)
                    if is_init_q:
                        ctid = await ch.open_thread(model, CONSULT_CONTRACT, effort=effort)
                        if _ask_valid():
                            slot.consult_threads[tid_ui] = ctid
                            slot.consult_meta[tid_ui] = consult_key
                    turn_kw = {'effort': effort, 'images': ask_images}
                    if isinstance(ch, CodexChannel):
                        turn_kw['idle_timeout_s'] = CODEX_ASK_IDLE_TIMEOUT_S
                    elif isinstance(ch, AgyChannel):
                        turn_kw['idle_timeout_s'] = AGY_ASK_IDLE_TIMEOUT_S
                    ask_res = await ch.run_turn(ctid, model, full_q, _on_delta, **turn_kw)
                    ar_merged = dict(ask_res) if isinstance(ask_res, dict) else {}
                    ask_res = ar_merged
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
                        await self._reset_channel(exec_provider, codex_profile=locked_cdx_ask, agy_profile=locked_agy_ask, expected_ch=ch)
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
            slot.consult_cursors[tid_ui] = staged_sc_q
            if tail := _flush_consult(True):
                if _ask_is_fg():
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
                    'ttft_ms': ttft_ms, 'total_ms': total_ms, 'usage': ar.get('usage') or {}, 'tool_call_count': int(ar.get('tool_call_count') or 0),
                    'image_count': int(ar.get('image_count', len(ask_images))),
                    'image_fallback': bool(ar.get('image_fallback', False)),
                    'transient_retry': bool(ar.get('transient_retry', False)),
                },
            )
            if cid in self.slots:
                slot.seen_disc_total = max(slot.seen_disc_total, len(self._effective_discussions(cid)))
                slot.main_dirty = True
                self._mark_dirty(slot)
            if _ask_is_fg():
                self.emit({
                    'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui,
                    'delta': '', 'done': True, 'priority': 'normal', 'stance': consult_stance,
                })
        except asyncio.CancelledError:
            return
        except Exception as e:
            cdx_profile_err = locked_cdx_ask_label if exec_provider == 'Codex' else None
            label, reset_thread, reset_channel = _classify_channel_error(e, provider=exec_provider, codex_profile=cdx_profile_err, max_len=160)
            trace_log.log_event(
                'core', 'ask', 'ask_error',
                session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
                data={
                    'source': source, 'angle': angle, 'prompt': prompt,
                    **_log_error_fields(e, provider=exec_provider, label=label),
                    'phase': ask_phase,
                    'elapsed_ms': round((time.perf_counter() - ask_t0) * 1000, 1),
                    'exec_provider': exec_provider,
                    **({'codex_profile': cdx_profile_err} if exec_provider == 'Codex' and cdx_profile_err else {}),
                },
            )
            if _ask_valid():
                if reset_thread or isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                    old_ctid = slot.consult_threads.pop(tid_ui, None)
                    slot.consult_meta.pop(tid_ui, None)
                    slot.consult_cursors.pop(tid_ui, None)
                    if not reset_channel and old_ctid and (cur_ch := locals().get('ch')) is not None and hasattr(cur_ch, 'close_thread'):
                        await cur_ch.close_thread(old_ctid)
                if reset_channel:
                    if getattr(e, 'already_reset', False):
                        eff_ask_acc = (
                            self._norm_codex_key(locked_cdx_ask) if exec_provider == 'Codex'
                            else ((locator.agy_account(locked_agy_ask) or 'default') if exec_provider == 'AGY'
                                  else (self._custom_api_id(exec_provider) if self._is_custom_provider(exec_provider) else ''))
                        )
                        self._invalidate_channel_threads(exec_provider, eff_ask_acc)
                    else:
                        await self._reset_channel(exec_provider, locked_cdx_ask, locked_agy_ask, expected_ch=locals().get('ch'))
                disc.append({'role': 'assistant', 'content': f'本次讨论未完成：{label}', 'error': True, **extra_meta})
                self._save_discussions(cid)
                slot.seen_disc_total = max(slot.seen_disc_total, len(self._effective_discussions(cid)))
                if _ask_is_fg():
                    self.emit({'type': 'stream', 'opinion_id': oid, 'track': 'consult', 'thread_id': tid_ui, 'delta': '', 'done': True})
        finally:
            slot.ask_inflight = max(0, slot.ask_inflight - 1)
            self._set_ask_inflight(-1, cid)
            if gen == slot.session_gen:
                self._end_op(slot)
                if _ask_is_fg():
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
            elif mtype == 'review_draft':
                engine.handle_review_draft(msg)
            elif mtype == 'polish_draft':
                engine.handle_polish_draft(msg)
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
        slot_tasks = [
            t for s in engine.slots.values()
            for t in (*s.obs_tasks.values(), s.polish_task)
            if t is not None and not t.done()
        ]
        all_tasks = list(pending) + list(engine._bg_tasks) + slot_tasks
        if all_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*all_tasks, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
        async def _safe_close(target_ch) -> None:
            try:
                await target_ch.close()
            except Exception:
                pass
        all_chs = engine._all_channels()
        if all_chs:
            await asyncio.gather(*(_safe_close(ch) for ch in all_chs), return_exceptions=True)
        engine.close_mirror()
        trace_log.log_event('core', 'lifecycle', 'engine_stop', session_id=engine._conv_id(), data={'slot_count': len(engine.slots)})


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(run_stdio_loop())
