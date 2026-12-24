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
from channels import AgyChannel, CODEX_OFF, CodexChannel, OpenAICompatChannel
import collector, locator, nudge_hook, remote_mirror, trace_log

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


def _clean_plain_line(text: str) -> str:
    s = re.sub(r'^[#>*\-+\s]+', '', (text or '')).strip()
    s = s.replace('`', '').replace('**', '').replace('__', '')
    return re.sub(r'\s{2,}', ' ', s).strip()


def _split_lead_and_body(body: str) -> tuple[str, str]:
    """Split body into concise overview lead (up to 3 lines) and expandable detail, preserving all text with zero duplication."""
    raw = (body or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return '', ''
    blocks = [b.strip() for b in re.split(r'\n\s*\n', raw) if b.strip()]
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
            and not re.search(r'[。！？!?]', blk_valid[0])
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
        if re.search(r'[。！？!?]', line):
            first, rest = re.split(r'(?<=[。！？!?])', line, maxsplit=1)
            lead_lines.append(first.strip())
            if rest.strip():
                overflow_lines.append(rest.strip())
        else:
            lead_lines.append(line)
    else:
        for cleaned in valid_lines:
            if len(lead_lines) == 0 and len(cleaned) > 60 and re.search(r'[。！？!?]', cleaned):
                first, rest = re.split(r'(?<=[。！？!?])', cleaned, maxsplit=1)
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


def _extract_lead(body: str) -> str:
    """Extract concise overview lead (1 sentence fallback or up to 3 short bullets), skipping headings."""
    return _split_lead_and_body(body)[0]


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

OBSERVE_CONTRACT = (
    '你是独立于主 AI 的第二思考者。对照目标、真实执行证据与现场改动独立判断；以完整命题、假设条件与后文更正为准，如实区分尚未展示与事实缺失，保留关键否定词、数字与限定条件。\n'
    '已出现在 rejected_directions 中的方向保持安静。\n'
    '输出分层：\n'
    '0. 首行：FOCUS: <一句短人话，点明当前在核查什么>\n'
    '1. 若全无隐患与实质增量，第二行仅输出：SILENT；若主 AI 已自行更正某条旧提醒，仅输出：RETRACT <opinion_id>\n'
    '2. 否则按三层输出：\n'
    '   - 结论行：一句干净核心结论（约 12~26 字人话，不堆代码符号）。即时操作风险加 RISK:，反例/替代路径加 DIVERGE:，执行中需轻拍核查加 NUDGE:，同议题或根因优先用 UPDATE <opinion_id>: 更新旧卡而非叠新卡。\n'
    '   - 空一行后给要点（默认可见）：1~3 行极短动作或判断，每行一句，只写先做什么和核心影响，不放文件路径、哈希、时间戳、进程号或日志原话。\n'
    '   - 再空一行后给详情（展开区）：集中写一手依据（路径、行号、哈希、退出码、原话）与因果分析。\n'
    '3. 文末可选：---QUOTE--- 后原样摘录 1 句待核对短句（约 12~40 字，不改写不省略）；---PHRASING--- 仅在面向用户需转达或补入草稿时输出（以用户第一人称给一句简洁可直发的自然措辞，直击重点、不复述长背景；本次去向标为执行中轻拍时不输出）。\n'
    '补充只读补件协议（严禁滥用）：'
    '仅当某个已给出绝对路径的文件截断处直接决定“是否误报”或“是否漏拦真实隐患”、且仅凭当前上下文无法定案时，'
    '才可放弃本轮裁决并仅输出单行 `NEED_READ <绝对路径>:<起始行>-<结束行>`（单次最多 60 行，全局最多 1 次，不要附带 `FOCUS:` 或其他文字）；'
    '若现有证据已足够判断、问题在于未跑测试/缺运行时证据、或改动清晰无歧义，严禁输出 `NEED_READ`，直接按上述格式给出最终裁决。'
)
CONSULT_CONTRACT = (
    '你是独立于主 AI 的第二思考者，正在与用户直接对话。所有内容原样直读，'
    '围绕用户当前提问与指定视角（angle）直接给出坦诚、有依据、可操作的独立判断；涉及事实与结论时区分一手证据与推测。'
    '若建议适合用户转达或补充给主 AI，可在文末单独输出一行 ---PHRASING--- 后，以用户第一人称视角附一段可直接换行补充给主 AI 的自然措辞（不加固定前缀标签）。'
)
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


@dataclass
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


class StreamParser:
    """Zero-flicker parser buffering only potential control/marker prefixes for instant short-text emission."""
    _MARKERS = ('\n---QUOTE---', '\n---PHRASING---', '\n---APPEND---')
    _HEAD_PREFIXES = ('SILENT', 'RETRACT', 'NEED_READ', 'RISK:', 'NUDGE:', 'UPDATE ', 'DIVERGE:')
    _NEED_READ_LINE_RE = re.compile(r'^NEED_READ\s+(.+?):(\d+)-(\d+)$')
    _FOCUS_LINE_RE = re.compile(r'^FOCUS\s*[:：]\s*(.+)$', re.I)
    _FOCUS_START_RE = re.compile(r'^FOCUS\s*[:：]', re.I)

    def __init__(self, *, allow_need_read: bool = True) -> None:
        self._raw = ''
        self._focus_done = False
        self._focus = ''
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
        if clean == 'SILENT':
            self._action = 'silent'; return ''
        if m := re.fullmatch(r'RETRACT\s+([A-Za-z0-9_-]+)', clean):
            self._action = 'retract'; self._target_id = m.group(1); return ''
        nr_clean = clean.strip('`*').strip()
        if m := self._NEED_READ_LINE_RE.fullmatch(nr_clean):
            if self._allow_need_read:
                self._action = 'need_read'
                self._need_read = {
                    'path': m.group(1).strip().strip('`\'"<>'),
                    'start': int(m.group(2)),
                    'end': int(m.group(3)),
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
            if m := self._FOCUS_LINE_RE.match(stripped):
                self._focus = m.group(1).strip()
                self._raw = ''
            self._focus_done = True
            return False
        if stripped and not 'FOCUS:'.startswith(stripped.upper()) and not self._FOCUS_START_RE.match(stripped):
            self._focus_done = True
            return False
        return True

    def feed(self, delta: str) -> str:
        self._raw += delta
        if self._consume_focus(final=False):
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
        if not self._head_done:
            resolved = self._resolve_head(self._raw)
            self._head_done = True
            self._pending_body = resolved if self._action == 'opinion' else ''
        tail = self._flush(final=True)
        if self._action != 'opinion':
            return tail, ParseResult(
                action=self._action,
                target_id=self._target_id,
                focus=self._focus,
                need_read=self._need_read,
                need_read_suppressed=self._need_read_suppressed,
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
        return tail, ParseResult('opinion', self._target_id, self._priority, summary, body, quotes, eff_phrasing, self._nudge, self._stance, self._focus, eff_phrasing)


class OpinionStore:
    """Per-conversation store supporting in-place UPDATE, RETRACT, RISK sorting, and rejected_directions."""
    _NUDGE_PHASE_ORDER = {'sent': 1, 'received': 2, 'checking': 3}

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
        if not conv_id or not opinion_id or not revision or phase not in self._NUDGE_PHASE_ORDER:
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
        if (isinstance(cur, dict)
                and cur.get('revision') == revision
                and self._NUDGE_PHASE_ORDER.get(str(cur.get('phase') or ''), 0) >= self._NUDGE_PHASE_ORDER[phase]):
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


@dataclass(frozen=True)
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


@dataclass
class ThreadTrack:
    """Isolated remote thread and send cursor bound to (track_group, exec_provider, exec_model)."""
    provider: str = ''
    model: str = ''
    tid: str | None = None
    turn_id: str | None = None
    turns: int = 0
    bytes: int = 0
    cursor: collector.PacketCursor = field(default_factory=collector.PacketCursor)
    sent_disc_total: int = 0


@dataclass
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
        self.agy: AgyChannel | None = None
        self.custom_apis: dict[str, dict] = {}
        self.custom_channels: dict[str, OpenAICompatChannel] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._recent_risk_history: list[dict] = []
        self._nudge_cooldown: dict[tuple[str, str, str], tuple[float, str, str]] = {}
        self.agy_model: str = 'follow'
        self.agy_effort: str = 'follow'
        self.codex_model: str = 'follow'
        self.codex_effort: str = 'follow'
        self.task_routes: dict[str, dict[str, dict[str, str]]] = {
            p: {m: {'provider': 'follow', 'model': 'follow', 'effort': 'follow'} for m in TASK_ROUTE_MODES}
            for p in PLATFORM_BUCKETS
        }
        self.subagent_agy_dir: Path | None = None
        self.subagent_codex_dir: Path | None = None
        self._agy_catalog_probed: bool = False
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
        return locator.list_agy_models()

    def _schedule_agy_catalog_probe(self) -> None:
        if self._agy_catalog_probed or self._agy_catalog():
            return
        self._agy_catalog_probed = True

        async def _probe() -> None:
            try:
                ch = await self._ensure_agy()
                if isinstance(ch, AgyChannel):
                    cat = await ch.discover_models()
                    if cat:
                        self.emit(self.snapshot_state())
            except Exception:
                pass

        try:
            task = asyncio.get_running_loop().create_task(_probe())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            self._agy_catalog_probed = False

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

    def _resolve_codex_profile(self, slot: SessionSlot | None) -> str | None:
        if slot is not None and (slot.platform or '') == 'Codex':
            return slot.profile
        best_profile: str | None = None
        best_activity = -1.0
        for s in self.slots.values():
            if (s.platform or '') == 'Codex' and s.last_activity_at >= best_activity:
                best_activity = s.last_activity_at
                best_profile = s.profile or None
        return best_profile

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
            found = locator.match_live_thread(plat, title)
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
        if not cur_title or cur_plat != 'AGY':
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
                    }
                    if len(slot.sent_nudge_meta) > 64:
                        slot.sent_nudge_meta.pop(next(iter(slot.sent_nudge_meta)), None)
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
            self._poll_nudge_receipts(slot, prefetched_files=rcpt_files)
            cid_cur = slot.session_id or self._conv_id()
            if (self.session.get('bound') and self._is_fg(cid_cur)) or slot.obs_running or slot.active_ops > 0:
                slot.last_activity_at = now
            platform = slot.platform or self.session.get('platform', '')
            if not slot.record_path or platform not in ('Codex', 'AGY'):
                continue
            if self._check_file_stat(slot):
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
                    nudge_hook.clear_session_nudges(cid_slot, nudge_dir=self.nudge_dir, platform=platform)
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
                if platform == 'AGY':
                    self._schedule_agy_catalog_probe()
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
            if platform == 'AGY' and title.strip() and self._mirror_enabled:
                prev_q = str((self._mirror_view or {}).get('query_title') or '')
                if prev_q != title.strip():
                    self._mirror_view = {
                        'state': 'connecting',
                        'host': str((self._mirror_view or {}).get('host') or ''),
                        'platform': platform,
                        'query_title': title.strip(),
                        'session': None,
                    }
                    self.emit(self.snapshot_state())
                cli = self._ensure_mirror_client()
                if cli is not None:
                    cli.watch(platform, title.strip())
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

    async def _ensure_agy(self) -> AgyChannel:
        if self.agy is None:
            self.agy = AgyChannel()
        return self.agy

    async def _ensure_custom(self, api_id: str) -> OpenAICompatChannel | None:
        cfg = self.custom_apis.get(api_id)
        if not cfg or not cfg.get('base_url'):
            return None
        ch = self.custom_channels.get(api_id)
        if ch is None:
            ch = OpenAICompatChannel(cfg['base_url'], cfg.get('api_key', ''))
            self.custom_channels[api_id] = ch
        return ch

    async def _run_observe(
        self,
        gen: int,
        editor_text: str | None,
        slot: SessionSlot | None = None,
        origin: str | None = None,
        *,
        urgent: bool = False,
        since_last_realtime_s: float | None = None,
    ) -> None:
        s = slot or self._slot()
        cid = s.session_id or self._conv_id()
        source_platform = s.platform or self.session.get('platform', '')
        raw_origin = origin if origin in ('main', 'draft') else ('draft' if (editor_text or '').strip() else 'main')
        route = resolve_route(raw_origin, in_progress=s.tail.in_progress, mention_active=s.mention_active)
        exec_provider, model, effort = self._resolve_task_route(route.mode, s)
        eff_origin = route.origin
        eff_audience = route.audience
        handin_forced = bool(route.mode == 'handin' and (s.handin_pending or route.force_emit))
        pkt_editor = (editor_text or '') if eff_origin == 'draft' else ''
        delta_editor = editor_text if eff_origin == 'draft' else None
        is_custom_exec = self._is_custom_provider(exec_provider)
        if is_custom_exec:
            custom_cfg = self.custom_apis.get(self._custom_api_id(exec_provider))
            if not custom_cfg or not custom_cfg.get('base_url'):
                trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'custom_api_missing', 'mode': route.mode, 'exec_provider': exec_provider})
                s.obs_running = False
                return
        if not cid or cid == 'unbound' or not model or source_platform not in ('Codex', 'AGY') or (exec_provider not in ('Codex', 'AGY') and not is_custom_exec):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=s.tail.turn_id, data={'reason': 'unbound', 'mode': route.mode, 'handin_forced': handin_forced})
            s.obs_running = False
            return
        facts = collector.collect_facts(s.cwd, s.tail)
        turn_id = s.tail.turn_id
        start_tool_count = len(s.tail.tool_events)
        handin_sig = (turn_id, len(s.tail.assistant_finals), s.tail.last_edit_idx)
        if turn_id and self.store.demote_stale_risks(cid, turn_id):
            trace_log.log_event(
                'core', 'observe', 'stale_risks_demoted',
                session_id=cid, turn_id=turn_id,
                data={'stage': 'observe_start'},
            )
            if self._is_fg(cid):
                self.emit(self.snapshot_state())
        if facts.get('claim_checks'):
            trace_log.log_event('core', 'collector', 'claim_checks', session_id=cid, turn_id=turn_id, data={'claim_checks': facts['claim_checks']})
        is_draft = route.mode == 'draft'
        track_group = 'draft' if is_draft else 'main'
        track_model_key = str(model or '')
        if exec_provider == 'AGY':
            sp = locator.split_agy_model(track_model_key, force_low=False)
            if sp:
                track_model_key = sp[0]
        elif exec_provider == 'Codex' and source_platform != 'Codex':
            cp = self._resolve_codex_profile(s)
            if cp:
                track_model_key = f'{track_model_key}@{cp}'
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
            if is_draft:
                if s.draft_tid is None:
                    track.tid = None
                elif track.tid is None:
                    track.tid = s.draft_tid
                track.turns = s.draft_turns
                track.bytes = s.draft_bytes
            else:
                if s.active_tid is None:
                    track.tid = None
                elif track.tid is None:
                    track.tid = s.active_tid
                track.turns = s.turn_turns
                track.bytes = s.turn_bytes
        multi_track = (len(same_group_keys) > 1) or (exec_provider != source_platform)
        use_cursor = track.cursor if multi_track else None
        max_delta_turns = _max_delta_turns(exec_provider)
        if is_draft:
            rotate = track.tid is None or track.turns >= max_delta_turns or track.bytes >= MAX_THREAD_BYTES
        else:
            rotate = track.tid is None or track.turns >= max_delta_turns or track.bytes >= MAX_THREAD_BYTES
        active_ops = [o for o in self.store.list_sorted(cid) if o.get('track') != 'consult' and o.get('origin') == eff_origin]
        all_disc = self._flat_discussions(cid)
        disc_sent = track.sent_disc_total if multi_track else s.sent_disc_total
        new_disc = all_disc[disc_sent:]
        img_sent = track.cursor.sent_image_count if multi_track else s.tail._sent_image_count
        new_images = list(s.tail.image_items[-2:]) if rotate else list(s.tail.image_items[img_sent:])
        peer_edits = [
            (other_slot.title, set(collector._extract_turn_edited_files(other_slot.tail)))
            for other_cid, other_slot in self.slots.items()
            if other_cid != cid
        ]
        global_probes = collector.collect_global_probes(
            s.tail, cwd=s.cwd or '', peer_edits=peer_edits, recent_risks=self._recent_risk_history,
        )
        pending_ai_ids = [
            str(o.get('opinion_id') or '')
            for o in active_ops
            if o.get('audience') == 'ai' and o.get('opinion_id')
        ] if route.mode == 'handin' else []
        cross_turn_drift = False
        cn_regex_hit = False
        if route.mode == 'realtime':
            runtime_tail = '【本次去向】主AI执行中轻拍（不输出 ---PHRASING---）'
        elif route.mode == 'handin':
            cross_turn_drift, _ = collector.detect_cross_turn_drift(s.tail)
            cn_regex_hit, _ = collector.detect_cn_regex_turn(s.tail)
            tail_notes: list[str] = []
            if pending_ai_ids:
                tail_notes.append(
                    f"存在未解决的执行期轻拍：{', '.join(pending_ai_ids[:5])}；"
                    "若主AI仍未修妥请用 UPDATE <opinion_id>: 升级为面向用户并按需附 ---PHRASING---，"
                    "若已修妥请 RETRACT <opinion_id>"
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
            runtime_tail = (
                f"【本次去向】面向用户（{'；'.join(tail_notes)}）"
                if tail_notes else '【本次去向】面向用户'
            )
        else:
            runtime_tail = '【本次去向】面向用户'
        force_delta = bool(pending_ai_ids) or (route.mode == 'handin' and route.bypass_dedup)
        prev_turn_id = track.turn_id
        turn_boundary = (
            f'【已进入新轮次 {turn_id}（上一轮 {prev_turn_id} 已结束，以下仅围绕本轮新进展核查，勿翻旧账）】'
            if (not rotate and prev_turn_id and prev_turn_id != turn_id) else ''
        )
        subagent_summary = (
            collector.format_subagent_delta(s.subagent_tracker, initial=rotate, commit=False)
            if not is_draft else ''
        )
        pkt = (
            collector.build_initial_packet(
                s.tail, facts, self.store.rejected.get(cid), pkt_editor,
                active_opinions=active_ops, recent_discussions=all_disc,
                global_probes=global_probes, runtime_tail=runtime_tail,
                cursor=use_cursor,
                subagent_summary=subagent_summary,
                include_origin_anchor=not is_draft,
            )
            if rotate else
            collector.build_delta_packet(
                s.tail, facts, self.store.rejected.get(cid), delta_editor,
                active_opinions=active_ops, new_discussions=new_disc,
                global_probes=global_probes, runtime_tail=runtime_tail,
                force_emit=force_delta,
                turn_boundary=turn_boundary,
                cursor=use_cursor,
                subagent_summary=subagent_summary,
                include_origin_anchor=(route.mode == 'handin'),
            )
        )
        if use_cursor is None:
            # Keep single-track cursor snapshot in sync so later adding a second track never replays stale history.
            collector.sync_cursor_from_tail(track.cursor, s.tail)
        if not pkt.strip():
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'empty_packet', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not is_draft:
                s.sent_disc_total = max(s.sent_disc_total, len(all_disc))
                if turn_id and track.tid is not None:
                    s.active_turn_id = turn_id
            elif not multi_track:
                s.sent_disc_total = len(all_disc)
            s.obs_running = False
            return
        if not route.bypass_dedup and self.store.has_done(cid, turn_id, pkt):
            trace_log.log_event('core', 'observe', 'observe_skipped', session_id=cid, turn_id=turn_id, data={'reason': 'dedup_has_done', 'origin': eff_origin, 'audience': eff_audience, 'mode': route.mode, 'handin_forced': handin_forced, 'exec_provider': exec_provider})
            track.sent_disc_total = len(all_disc)
            if not multi_track:
                s.sent_disc_total = len(all_disc)
            s.obs_running = False
            return
        if subagent_summary and not is_draft:
            collector.format_subagent_delta(s.subagent_tracker, initial=rotate, commit=True)
        trace_id = uuid.uuid4().hex[:12]
        stream_meta = {'audience': eff_audience, 'turn_id': turn_id, 'origin': eff_origin}
        trace_log.log_event(
            'core', 'observe', 'observe_start',
            session_id=cid, turn_id=turn_id, trace_id=trace_id,
            data={
                'platform': source_platform, 'exec_provider': exec_provider, 'model': model, 'effort': effort or 'follow', 'rotate': rotate, 'max_delta_turns': max_delta_turns, 'origin': eff_origin, 'audience': eff_audience,
                'mode': route.mode, 'handin_forced': handin_forced, 'turn_boundary': bool(turn_boundary),
                'urgent': urgent, 'since_last_realtime_s': since_last_realtime_s,
                'packet_len': len(pkt), 'packet': pkt,
                'global_probes_len': len(global_probes),
                'cross_turn_drift': bool(cross_turn_drift),
                'cn_regex_hit': bool(cn_regex_hit),
                'project_memory_len': len(facts.get('project_memory') or ''),
                'subagent_summary_len': len(subagent_summary),
                'image_count': len(new_images),
                'active_opinion_count': len(active_ops),
                'new_disc_count': len(new_disc),
            },
        )
        self._begin_op(s)
        if self._is_fg(cid):
            self.emit(self.snapshot_state())
        oid = uuid.uuid4().hex[:10]
        parser = StreamParser()
        pushed_focus = ''
        raw_chunks: list[str] = []
        obs_t0 = time.perf_counter()

        def _stream_oid() -> str:
            return parser.target_id or oid

        ran_model_call = False
        try:
            cdx_profile = self._resolve_codex_profile(s)
            if is_custom_exec:
                xch = await self._ensure_custom(self._custom_api_id(exec_provider))
                if xch is None:
                    return
                if gen != s.session_gen:
                    return
                if rotate:
                    new_tid = await xch.open_thread(model, OBSERVE_CONTRACT)
                    track.tid = new_tid; track.turn_id = turn_id; track.turns = 0; track.bytes = 0
            elif exec_provider == 'Codex':
                cch = await self._ensure_codex(cdx_profile)
                if gen != s.session_gen:
                    return
                if rotate:
                    new_tid = await cch.open_thread(model, OBSERVE_CONTRACT)
                    track.tid = new_tid; track.turn_id = turn_id; track.turns = 0; track.bytes = 0
                    if not multi_track:
                        if is_draft:
                            s.draft_tid = new_tid; s.draft_turn_id = turn_id; s.draft_turns = 0; s.draft_bytes = 0
                        else:
                            s.active_tid = new_tid; s.active_turn_id = turn_id; s.turn_turns = 0; s.turn_bytes = 0
            else:
                ach = await self._ensure_agy()
                if gen != s.session_gen:
                    return
                if rotate:
                    open_kw = {'effort': effort} if effort is not None else {}
                    new_tid = await ach.open_session(model, force_low=False, **open_kw)
                    track.tid = new_tid; track.turn_id = turn_id; track.turns = 0; track.bytes = 0
                    if not multi_track:
                        if is_draft:
                            s.draft_tid = new_tid; s.draft_turn_id = turn_id; s.draft_turns = 0; s.draft_bytes = 0
                        else:
                            s.active_tid = new_tid; s.active_turn_id = turn_id; s.turn_turns = 0; s.turn_bytes = 0
            text_in = pkt if (exec_provider == 'Codex' or is_custom_exec or not rotate) else (OBSERVE_CONTRACT + '\n\n' + pkt)
            use_tid = track.tid
            def _on_delta(chunk: str) -> None:
                nonlocal pushed_focus
                if gen != s.session_gen:
                    return
                raw_chunks.append(chunk)
                out = parser.feed(chunk)
                if turn_id and s.tail.turn_id and turn_id != s.tail.turn_id:
                    return
                if parser.focus and parser.focus != pushed_focus:
                    pushed_focus = parser.focus
                    s.focus_label = parser.focus
                    if self._is_fg(cid):
                        self.emit(self.snapshot_state())
                if out and self._is_fg(cid):
                    self.emit({
                        'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None,
                        'delta': out, 'done': False, 'priority': parser.priority, 'stance': parser.stance,
                        **stream_meta,
                    })
            turn_eff_kw = {'effort': effort} if effort is not None else {}
            ran_model_call = True
            if is_custom_exec:
                turn_res = await xch.run_turn(use_tid, model, text_in, _on_delta, images=new_images)
            elif exec_provider == 'Codex':
                turn_res = await cch.run_turn(use_tid, model, text_in, _on_delta, low_effort=False, images=new_images, **turn_eff_kw)
            else:
                turn_res = await ach.run_turn(use_tid, model, text_in, _on_delta, force_low=False, images=new_images, **turn_eff_kw)
                if isinstance(turn_res, dict) and turn_res.get('sid'):
                    track.tid = turn_res['sid']
                    if not multi_track:
                        if is_draft:
                            s.draft_tid = turn_res['sid']
                        else:
                            s.active_tid = turn_res['sid']
            if gen != s.session_gen:
                return
            tr = turn_res if isinstance(turn_res, dict) else {}
            tail, parsed = parser.finish()
            stale_turn = bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id)
            sent_bytes = len(text_in.encode('utf-8'))
            extra_turns = 0
            need_read_meta: dict | None = None
            if parsed.action == 'need_read' and parsed.need_read and not stale_turn:
                nr_req = parsed.need_read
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
                parser2 = StreamParser(allow_need_read=False)
                parser = parser2
                raw_chunks.append('\n---NEED_READ_FOLLOWUP---\n')
                use_tid2 = track.tid
                if is_custom_exec:
                    turn_res2 = await xch.run_turn(use_tid2, model, follow_text, _on_delta, images=())
                elif exec_provider == 'Codex':
                    turn_res2 = await cch.run_turn(use_tid2, model, follow_text, _on_delta, low_effort=False, images=(), **turn_eff_kw)
                else:
                    turn_res2 = await ach.run_turn(use_tid2, model, follow_text, _on_delta, force_low=False, images=(), **turn_eff_kw)
                    if isinstance(turn_res2, dict) and turn_res2.get('sid'):
                        track.tid = turn_res2['sid']
                        if not multi_track:
                            if is_draft:
                                s.draft_tid = turn_res2['sid']
                            else:
                                s.active_tid = turn_res2['sid']
                if gen != s.session_gen:
                    return
                tr2 = turn_res2 if isinstance(turn_res2, dict) else {}
                u1 = tr.get('usage') if isinstance(tr.get('usage'), dict) else {}
                u2 = tr2.get('usage') if isinstance(tr2.get('usage'), dict) else {}
                merged_usage = dict(u1)
                for uk, uv in u2.items():
                    if isinstance(uv, int) and not isinstance(uv, bool):
                        prev_v = merged_usage.get(uk)
                        merged_usage[uk] = (prev_v if isinstance(prev_v, int) and not isinstance(prev_v, bool) else 0) + uv
                    elif uk not in merged_usage:
                        merged_usage[uk] = uv
                tr = dict(tr2)
                tr['usage'] = merged_usage
                if isinstance(tr.get('total'), (int, float)) or isinstance(u1, dict):
                    tr['total'] = time.perf_counter() - obs_t0
                sent_bytes += len(follow_text.encode('utf-8'))
                extra_turns = 1
                tail, parsed = parser2.finish()
                need_read_meta['suppressed'] = bool(parsed.need_read_suppressed)
                stale_turn = bool(turn_id and s.tail.turn_id and turn_id != s.tail.turn_id)
            elif parsed.action == 'need_read':
                # Stale turn changed right before follow-up: never fire a second turn.
                parsed = ParseResult(action='silent', focus=parsed.focus, need_read_suppressed=True)
                tail = ''
            tools_adv_obs = max(0, len(s.tail.tool_events) - start_tool_count)
            if stale_turn:
                retracted_ok = False
                rec = None
            else:
                if tail and self._is_fg(cid):
                    self.emit({
                        'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None,
                        'delta': tail, 'done': False, 'priority': parsed.priority, 'stance': parsed.stance,
                        **stream_meta,
                    })
                retracted_ok = False
                if parsed.action == 'retract' and parsed.target_id:
                    retracted_ok = self.store.retract(cid, parsed.target_id)
                    rec = None
                else:
                    rec = self.store.apply(cid, turn_id, 'observe', parsed, oid=oid, origin=eff_origin, audience=eff_audience)
                if rec and eff_audience == 'user':
                    nudge_hook.remove_nudge(cid, rec['opinion_id'], nudge_dir=self.nudge_dir, platform=source_platform)
                if rec and rec.get('priority') == 'risk':
                    self._record_recent_risk(s.cwd or '', set(collector._extract_turn_edited_files(s.tail)), str(rec.get('summary') or ''))
                pruned = self.store.prune_stale_observe(cid, turn_id) if turn_id else []
                for poid in pruned:
                    nudge_hook.remove_nudge(cid, poid, nudge_dir=self.nudge_dir, platform=source_platform)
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
            elif not multi_track:
                s.sent_disc_total = len(all_disc)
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
            elif retracted_ok:
                for ck in [k for k in self._nudge_cooldown if k[0] == cid and k[2] == str(parsed.target_id)]:
                    self._nudge_cooldown.pop(ck, None)
                removed = nudge_hook.remove_nudge(cid, parsed.target_id, nudge_dir=self.nudge_dir, platform=source_platform)
                inj_meta = s.sent_nudge_meta.pop(str(parsed.target_id), None)
                ret_data: dict = {'reason': 'self_corrected', 'was_injected': inj_meta is not None}
                if inj_meta is not None:
                    ret_data['tools_after_inject'] = max(0, len(s.tail.tool_events) - int(inj_meta.get('tool_count_at_sent', 0)))
                    ret_data['seconds_after_inject'] = round(max(0.0, time.time() - float(inj_meta.get('sent_at', time.time()))), 2)
                trace_log.log_event('core', 'observe', 'opinion_retracted', session_id=cid, turn_id=turn_id, opinion_id=str(parsed.target_id), trace_id=trace_id, data=ret_data)
                trace_log.log_event('core', 'nudge', 'nudge_cleared', session_id=cid, turn_id=turn_id, opinion_id=str(parsed.target_id), trace_id=trace_id, data={'reason': 'retract', 'removed_from_queue': removed})
                s.last_event = {
                    'kind': 'retracted', 'opinion_id': parsed.target_id, 'reason': 'self_corrected', 'ts': time.time(),
                }
            elif rec:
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
                    'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None,
                    'delta': '', 'done': True, 'priority': parsed.priority, 'stance': parsed.stance,
                    **stream_meta,
                })
        except asyncio.CancelledError:
            trace_log.log_event('core', 'observe', 'observe_cancelled', session_id=cid, turn_id=turn_id, trace_id=trace_id, data={'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1)})
            return
        except Exception as e:
            trace_log.log_event(
                'core', 'observe', 'observe_error',
                session_id=cid, turn_id=turn_id, trace_id=trace_id,
                data={
                    'error_type': type(e).__name__, 'error': str(e)[:400],
                    'elapsed_ms': round((time.perf_counter() - obs_t0) * 1000, 1),
                    'exec_provider': exec_provider,
                    **({'codex_profile': self._resolve_codex_profile(s)} if exec_provider == 'Codex' else {}),
                },
            )
            if gen == s.session_gen:
                if route.mode == 'handin':
                    s.handin_pending = False
                    s.handin_since = 0.0
                s.focus_label = f'核对暂未完成：{str(e)[:28]}'
                if self._is_fg(cid):
                    self.emit({'type': 'stream', 'opinion_id': _stream_oid(), 'track': 'observe', 'thread_id': None, 'delta': '', 'done': True, **stream_meta})
        finally:
            if gen == s.session_gen:
                if ran_model_call and route.mode in ('realtime', 'handin'):
                    s.last_realtime_done_at = time.monotonic()
                s.obs_running = False
                self._end_op(s)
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
        trace_id = uuid.uuid4().hex[:12]
        ask_t0 = time.perf_counter()
        trace_log.log_event(
            'core', 'ask', 'ask_start',
            session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
            data={'source': source, 'angle': angle, 'prompt': prompt, 'thread_id': tid_ui, 'platform': source_platform, 'exec_provider': exec_provider, 'model': model or '', 'effort': effort or 'follow'},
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

        try:
            cdx_profile_ask = self._resolve_codex_profile(slot) if exec_provider == 'Codex' else None
            consult_key_model = (
                f'{model or ""}@{cdx_profile_ask}'
                if (exec_provider == 'Codex' and source_platform != 'Codex' and cdx_profile_ask)
                else str(model or '')
            )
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

            if is_custom_ask:
                xch = await self._ensure_custom(self._custom_api_id(exec_provider))
                if xch is None:
                    raise RuntimeError('自定义 API 未配置或已被删除')
                if ctid is None:
                    ctid = await xch.open_thread(model, CONSULT_CONTRACT)
                    if _ask_valid():
                        slot.consult_threads[tid_ui] = ctid
                        slot.consult_meta[tid_ui] = consult_key
                    facts = collector.collect_facts(slot.cwd, slot.tail)
                    ask_images = list(slot.tail.image_items[-2:])
                    active_ops = self.store.list_sorted(cid)
                    ctx = collector.build_initial_packet(slot.tail, facts, self.store.rejected.get(cid), active_opinions=active_ops, cursor=collector.PacketCursor())
                    full_q = f"【视角】{angle}\n\n{ctx}\n\n【用户提问】\n{prompt}"
                else:
                    full_q = f"【视角】{angle}\n\n【用户追问】\n{prompt}"
                ask_res = await xch.run_turn(ctid, model, full_q, _on_delta, images=ask_images)
            elif exec_provider == 'Codex':
                cch = await self._ensure_codex(cdx_profile_ask)
                if ctid is None:
                    ctid = await cch.open_thread(model, CONSULT_CONTRACT)
                    if _ask_valid():
                        slot.consult_threads[tid_ui] = ctid
                        slot.consult_meta[tid_ui] = consult_key
                    facts = collector.collect_facts(slot.cwd, slot.tail)
                    ask_images = list(slot.tail.image_items[-2:])
                    active_ops = self.store.list_sorted(cid)
                    ctx = collector.build_initial_packet(slot.tail, facts, self.store.rejected.get(cid), active_opinions=active_ops, cursor=collector.PacketCursor())
                    full_q = f"【视角】{angle}\n\n{ctx}\n\n【用户提问】\n{prompt}"
                else:
                    full_q = f"【视角】{angle}\n\n【用户追问】\n{prompt}"
                ask_eff_kw = {'effort': effort} if effort is not None else {}
                ask_res = await cch.run_turn(ctid, model, full_q, _on_delta, low_effort=False, images=ask_images, **ask_eff_kw)
            else:
                ach = await self._ensure_agy()
                ask_eff_kw = {'effort': effort} if effort is not None else {}
                if ctid is None:
                    ctid = await ach.open_session(model, force_low=False, **ask_eff_kw)
                    if _ask_valid():
                        slot.consult_threads[tid_ui] = ctid
                        slot.consult_meta[tid_ui] = consult_key
                    facts = collector.collect_facts(slot.cwd, slot.tail)
                    ask_images = list(slot.tail.image_items[-2:])
                    active_ops = self.store.list_sorted(cid)
                    ctx = collector.build_initial_packet(slot.tail, facts, self.store.rejected.get(cid), active_opinions=active_ops, cursor=collector.PacketCursor())
                    full_q = CONSULT_CONTRACT + '\n\n' + f"【视角】{angle}\n\n{ctx}\n\n【用户提问】\n{prompt}"
                else:
                    full_q = f"【视角】{angle}\n\n【用户追问】\n{prompt}"
                ask_res = await ach.run_turn(ctid, model, full_q, _on_delta, force_low=False, images=ask_images, **ask_eff_kw)
                if _ask_valid() and isinstance(ask_res, dict) and ask_res.get('sid') and ask_res['sid'] != ctid:
                    slot.consult_threads[tid_ui] = ask_res['sid']
                    slot.consult_meta[tid_ui] = consult_key
            if not _ask_valid():
                return
            ar = ask_res if isinstance(ask_res, dict) else {}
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
            trace_log.log_event(
                'core', 'ask', 'ask_error',
                session_id=cid, turn_id=slot.tail.turn_id, opinion_id=oid, trace_id=trace_id,
                data={
                    'source': source, 'angle': angle, 'prompt': prompt,
                    'error_type': type(e).__name__, 'error': str(e)[:400],
                    'exec_provider': exec_provider,
                    **({'codex_profile': self._resolve_codex_profile(slot)} if exec_provider == 'Codex' else {}),
                },
            )
            if _ask_valid():
                disc.append({'role': 'assistant', 'content': f'本次讨论未完成：{e}', **extra_meta})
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
