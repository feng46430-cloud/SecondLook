"""AGY official native adapter + clean readable lossless Pull handle reader.

Supports both:
- Case-pack ZIP (`case-pack.zip`)
- Live AGY brain directory (`brain/<cid>/`)
"""
from __future__ import annotations

from datetime import datetime, timezone
import difflib
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence
import zipfile

import nudge_hook
from surge_models import (
    EnvContext,
    HIGH_RISK_CONFIG_RE,
    NativeSnapshot,
    READONLY_TOOL_NAMES,
    SurgeEvent,
    UserMessage,
    _EXIT_RE,
    _SYS_MSG_HEADER_RE,
    _one_line,
    classify_command,
    extract_code_anchors,
    extract_file_range_and_anchor,
    extract_key_result_line,
    extract_thinking_signal,
    format_image_ref,
    has_inner_error,
    make_turn_anchor_fp,
    relpath_clean,
    render_user_message,
    short_ts,
    spill_long_content,
)

_USER_REQ_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.S)
_ADD_META_RE = re.compile(r'<ADDITIONAL_METADATA>\s*(.*?)\s*</ADDITIONAL_METADATA>', re.S)
_MENTION_BLOCK_RE = re.compile(
    r'(@\[[^\]]+\])\s+is a \[([^\]]+)\]:\s*(.*?)(?=\n\s*@\[[^\]]+\]\s+is a \[|\Z)',
    re.S,
)
_DURATION_S_RE = re.compile(r'Duration:\s*([^\r\n]+)')
_TASK_ID_RE = re.compile(r'\btask-(\d+)\b', re.I)
_CREATED_RE = re.compile(r'Created At:\s*([^\r\n]+)')
_COMPLETED_RE = re.compile(r'Completed At:\s*([^\r\n]+)')
_BLOCKER_RE = re.compile(r'(?:VERDICT\s*:\s*\S+|\[?BLOCKER\]?|FAIL(?:ED)?|阻断|失败|报错|异常|遗漏|越界)', re.I)
_STOP_HOOK_RE = re.compile(r'Stop hook blocked termination:\s*(.*)', re.S)

_READONLY_TOOLS = READONLY_TOOL_NAMES
_EDIT_TOOLS = frozenset(('edit_file', 'write_file', 'apply_patch', 'replace_file_content'))


def _parse_iso_ms(ts_str: str | None) -> float | None:
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except ValueError:
        return None


def _parse_jsonl_safe(raw: str) -> list[dict[str, Any]]:
    """Parse JSONL tolerating a partial trailing line and dropping non-dict rows."""
    out: list[dict[str, Any]] = []
    lines = raw.split('\n')
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            if idx == len(lines) - 1 or (idx < len(lines) - 1 and not any(l.strip() for l in lines[idx + 1:])):
                break
            print(f'[agy_native] skipped corrupt JSONL line {idx}: {exc}', file=sys.stderr)
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _calc_generic_duration_ms(content: str) -> int | None:
    m1 = _CREATED_RE.search(content[:240])
    m2 = _COMPLETED_RE.search(content[:360])
    if not m1 or not m2:
        return None
    t1 = _parse_iso_ms(m1.group(1))
    t2 = _parse_iso_ms(m2.group(1))
    if t1 is None or t2 is None or t2 < t1:
        return None
    return int(round(t2 - t1))


def _parse_duration_str_ms(dur_s: str) -> int | None:
    if not dur_s:
        return None
    ms = 0
    mm = re.search(r'(\d+)\s*m', dur_s)
    sm = re.search(r'(\d+(?:\.\d+)?)\s*s', dur_s)
    if mm:
        ms += int(mm.group(1)) * 60_000
    if sm:
        ms += int(round(float(sm.group(1)) * 1000))
    return ms if ms > 0 else None


def _split_user_input(raw_content: str, media: Any = None, cwd_roots: tuple[str, ...] = ()) -> tuple[tuple[str, str], ...]:
    """Split user input into ordered ('text'|'media', value) segments."""
    content = raw_content or ''
    m_req = _USER_REQ_RE.search(content)
    req_text = m_req.group(1).strip() if m_req else content.strip()

    mentions: list[str] = []
    m_meta = _ADD_META_RE.search(content)
    if m_meta:
        meta_body = m_meta.group(1)
        for mm in _MENTION_BLOCK_RE.finditer(meta_body):
            tag = mm.group(1).strip()
            kind = mm.group(2).strip()
            body = mm.group(3).strip()
            if body:
                clean_lines = [ln.strip() for ln in body.split('\n') if ln.strip()]
                if tag == '@[Quote]':
                    quote_txt = f'[引用原文: {" / ".join(clean_lines)}]'
                    if '@[Quote]' in req_text:
                        req_text = req_text.replace('@[Quote]', quote_txt, 1)
                    else:
                        mentions.append(quote_txt)
                else:
                    mentions.append(f'[{tag}({kind}): {" / ".join(clean_lines)}]')

    segments: list[tuple[str, str]] = []
    text_parts = [req_text] if req_text else []
    text_parts.extend(mentions)
    body_txt = '\n'.join(text_parts).strip()
    if body_txt:
        segments.append(('text', body_txt))
    if media:
        if isinstance(media, list):
            for item in media:
                if isinstance(item, dict):
                    raw_ref = str(item.get('path') or item.get('url') or item.get('data_url') or item.get('uri') or '').strip()
                    mime = str(item.get('mime_type') or item.get('mimeType') or item.get('mime') or '').strip()
                    label = str(item.get('name') or '').strip()
                    segments.append(('media', format_image_ref(raw_ref, mime=mime, label=label, cwd_roots=cwd_roots)))
                else:
                    segments.append(('media', format_image_ref(str(item), cwd_roots=cwd_roots)))
        else:
            segments.append(('media', '[附图/附件]'))
    return tuple(segments)


def parse_user_input_text(raw_content: str, media: Any = None, cwd_roots: tuple[str, ...] = ()) -> str:
    """Extract clean user request AND inline-expand @[Quote]/@[Side question]/@[ITEM] bodies."""
    segments = _split_user_input(raw_content, media, cwd_roots)
    return '\n'.join(v for _k, v in segments if v).strip()


def _summarize_bg_result(body: str) -> tuple[int | None, int | None, str, str]:
    em = _EXIT_RE.search(body)
    code = int(em.group(1)) if em else None
    dm = _DURATION_S_RE.search(body)
    dur_ms = _parse_duration_str_ms(dm.group(1)) if dm else None
    tm = _TASK_ID_RE.search(body)
    task_ref = f'task-{tm.group(1)}.log' if tm else ''
    key_res = extract_key_result_line(body, exit_code=code)
    return code, dur_ms, task_ref, key_res


def _extract_edit_summary(
    name: str,
    args: dict[str, Any],
    cwd_roots: tuple[str, ...] = (),
) -> tuple[str, str, bool]:
    """Use stdlib `difflib.unified_diff(..., n=2)` for +/- counts, anchors, and inline diff (spill >2500 chars)."""
    raw_path = str(args.get('Path') or args.get('path') or args.get('TargetFile') or '')
    rp = relpath_clean(raw_path, cwd_roots)
    if name == 'write_file':
        content = str(args.get('Content') or '')
        anchors, _, _ = extract_code_anchors(content, file_path=raw_path)
        lines_n = len(content.split('\n')) if content else 0
        mode = '追加' if args.get('Append') else ('覆写' if args.get('Overwrite') else '新建')
        base_detail = f'{mode} {lines_n}行'
        if anchors:
            base_detail += f'，符号: {", ".join(anchors)}'
        body = content.strip()
        if not body:
            return rp, base_detail, False
        disp, was_sp, _p = spill_long_content(body, title=f'{rp} {base_detail}', threshold=2500)
        return rp, f'{base_detail}\n{disp}', was_sp

    if name == 'apply_patch':
        patch_txt = str(args.get('input') or args.get('patch') or '').strip()
        anchors, added, removed = extract_code_anchors(patch_txt, file_path=raw_path)
        base_detail = f'+{added}/-{removed}行'
        if anchors:
            base_detail += f'，锚点: {", ".join(anchors)}'
        if not patch_txt:
            return rp, base_detail, False
        disp, was_sp, _p = spill_long_content(patch_txt, title=f'{rp} {base_detail}', threshold=2500)
        return rp, f'{base_detail}\n{disp}', was_sp

    raw_items = args.get('Edits') or args.get('ReplacementChunks')
    items = [e for e in raw_items if isinstance(e, dict)] if isinstance(raw_items, list) and raw_items else [args]
    diff_lines: list[str] = []
    for e in items:
        t = str(e.get('Target') if e.get('Target') is not None else (e.get('TargetContent') or ''))
        r = str(e.get('Replacement') if e.get('Replacement') is not None else (e.get('ReplacementContent') or ''))
        if not t and not r:
            continue
        diff_lines.extend(
            list(
                difflib.unified_diff(
                    t.split('\n'),
                    r.split('\n'),
                    lineterm='',
                    n=2,
                )
            )[2:]
        )
    hunk_body = '\n'.join(diff_lines)
    anchors, added, removed = extract_code_anchors(hunk_body, file_path=raw_path)
    base_detail = f'+{added}/-{removed}行'
    if anchors:
        base_detail += f'，锚点: {", ".join(anchors)}'
    if not hunk_body:
        return rp, base_detail, False
    disp, was_sp, _p = spill_long_content(hunk_body, title=f'{rp} {base_detail}', threshold=2500)
    return rp, f'{base_detail}\n{disp}', was_sp


def _discover_north_star(workspace_root: Path | None, cid: str = '') -> str:
    """Strictly lookup the exact conversation's north star pin (never borrow other conversations' files)."""
    if not workspace_root or not cid:
        return ''
    cid_l = str(cid).strip().lower()
    if not cid_l:
        return ''
    try:
        ws = Path(workspace_root).expanduser().resolve()
    except OSError:
        return ''
    rel_new = Path('.agents') / 'north_star' / f'{cid_l}.md'
    rel_legacy = Path('research') / cid_l / '.agents' / 'north_star.md'
    for root in (ws, *ws.parents):
        for cp in (root / rel_new, root / rel_legacy):
            try:
                if cp.is_file() and cp.resolve() == cp:
                    txt = cp.read_text(encoding='utf-8-sig', errors='replace').strip()
                    if txt:
                        return txt
            except OSError:
                continue
    return ''


def _parse_system_message(
    row: dict[str, Any],
    step_h: str,
    ts: str,
    ts_ms: float | None,
    cur_turn_id: str,
    cur_u_num: str,
    line_idx: int,
) -> tuple[SurgeEvent | None, str]:
    """Parse one SYSTEM_MESSAGE row. Returns (event_or_None, seen_subagent_id_or_empty)."""
    content = str(row.get('content') or '')
    if '[SecondLook 轻拍肩提醒]' in content:
        track_alt = '|'.join(re.escape(lbl) for lbl in nudge_hook.TRACK_LABELS.values())
        matches = list(re.finditer(
            rf'\[(?:update:[A-Za-z0-9_-]+\s*→\s*reply:)?([A-Za-z0-9_-]+)\s*\|\s*(?:({track_alt})\s*\|\s*)?(?:轻提示|高危核查|上轮交卷高危核查|上轮交卷跨轮提醒|上轮交卷未结高危核查)\](?:\r?\n要点：([^\r\n]+))?',
            content,
        ))
        oids: list[str] = []
        parts: list[str] = []
        for m in matches:
            oid, t_lbl, summ = m.group(1), m.group(2) or '', (m.group(3) or '').strip()
            oids.append(oid)
            summ_1l = ' '.join(summ.split()) if summ else ''
            if len(summ_1l) > 60:
                summ_1l = summ_1l[:60] + '…'
            prefix = f'[{t_lbl}] 卡 {oid}' if t_lbl else f'卡 {oid}'
            parts.append(f'{prefix}：{summ_1l}' if summ_1l else prefix)
        if not oids:
            m_old = re.search(r'\[([a-f0-9]{8,12})\s*\|', content)
            if m_old:
                oids = [m_old.group(1)]
        oid_s = '；'.join(parts) if parts else '轻拍提醒'
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='回执', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'另想轻拍肩已送达主 AI（{oid_s}）',
            detail='',
            receipt_ids=tuple(oids),
            pull_ref=step_h, raw_line_idx=line_idx,
        ), ''

    if 'Stop hook blocked termination:' in content:
        sm = _STOP_HOOK_RE.search(content)
        reason = sm.group(1).replace('</SYSTEM_MESSAGE>', '').strip() if sm else ''
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='拦停', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'Stop Hook 拦停交卷：{reason}',
            high_risk=True, risk_tags=('拦停',), is_error=True, pull_ref=step_h, raw_line_idx=line_idx,
        ), ''

    if row.get('source') == 'SYSTEM_SDK':
        return None, ''

    hm = _SYS_MSG_HEADER_RE.search(content)
    if not hm:
        return None, ''
    sender, priority, body = hm.group(2), hm.group(3), hm.group(4).replace('</SYSTEM_MESSAGE>', '').strip()
    if '/task-' in sender or 'finished with result:' in body or body.lstrip().startswith('Task id ') or 'Background command is still running' in body:
        task_tag = sender.rsplit('/', 1)[-1]
        if 'Background command is still running' in body:
            tm = _TASK_ID_RE.search(body)
            task_ref = f'task-{tm.group(1)}.log' if tm else step_h
            return SurgeEvent(
                seq=0, ts=ts, ts_ms=ts_ms, kind='后台运行中', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                title=f'{task_tag} 仍在运行（{body}）',
                exit_code=None, is_error=False,
                pull_ref=task_ref, raw_line_idx=line_idx,
            ), ''
        code, dur_ms, task_ref, key_res = _summarize_bg_result(body)
        is_err = (code is not None and code != 0)
        pull_ref = task_ref or step_h
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='后台结果', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'{task_tag} 完成' + (f'（{key_res}）' if key_res else ''),
            exit_code=code, duration_ms=dur_ms, is_error=is_err,
            pull_ref=pull_ref, raw_line_idx=line_idx,
        ), ''

    if priority == 'MESSAGE_PRIORITY_HIGH' and not body.lstrip().startswith('[Notice'):
        sa_id = sender.rsplit('/', 1)[-1]
        lines = [ln.strip() for ln in body.split('\n') if ln.strip()]
        sig = [ln for ln in lines[1:] if _BLOCKER_RE.search(ln)]
        lead_disp, was_t, _ = spill_long_content(body, title=(lines[0] if lines else sa_id))
        det = ' | '.join(sig) if was_t else ''
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='协作回信', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'{sa_id}：{lead_disp}',
            detail=det, pull_ref=step_h, raw_line_idx=line_idx, truncated=was_t,
        ), sa_id
    return None, ''


def prune_agy_rollback_rows(rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Prune rolled-back AGY transcript branches whenever integer step_index steps backwards or repeats."""
    active: list[dict[str, Any]] = []
    last_int_step: int | None = None
    rollbacks = 0
    for row in rows:
        si = row.get('step_index')
        if isinstance(si, int) and not isinstance(si, bool):
            if last_int_step is not None and si <= last_int_step:
                rollbacks += 1
                while active:
                    prev_si = active[-1].get('step_index')
                    if isinstance(prev_si, int) and not isinstance(prev_si, bool):
                        if prev_si < si:
                            break
                    active.pop()
            last_int_step = si
        active.append(row)
    return active, rollbacks


def extract_turn_anchors(rows: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """Build ordered (turn_id, anchor_fp) pairs from pruned active AGY rows."""
    anchors: list[tuple[str, str]] = []
    u_idx = 0
    for row in rows:
        if row.get('type') != 'USER_INPUT':
            continue
        if str(row.get('status') or '').upper() == 'CANCELED':
            continue
        u_idx += 1
        step_idx = row.get('step_index')
        step_h = f'step#{step_idx}' if (isinstance(step_idx, int) and not isinstance(step_idx, bool)) else f'u#{u_idx}'
        raw_ts = str(row.get('created_at') or '')
        txt = parse_user_input_text(str(row.get('content') or ''), row.get('media'))
        anchors.append((f'agy-{u_idx}', make_turn_anchor_fp(step_h, raw_ts, txt)))
    return tuple(anchors)


class AgyNativeSource:
    """Read-only official native AGY transcript + assets reader."""

    def __init__(
        self,
        objs: list[dict[str, Any]],
        session_id: str,
        *,
        zip_path: Path | None = None,
        zip_prefix: str = '',
        brain_dir: Path | None = None,
        workspace_root: Path | None = None,
        project_north_star: str = '',
        prune_rollbacks: bool = True,
    ) -> None:
        if prune_rollbacks:
            self.objs, self.rollback_count = prune_agy_rollback_rows(objs)
        else:
            self.objs, self.rollback_count = list(objs), 0
        self.session_id = session_id
        self.zip_path = zip_path
        self.zip_prefix = zip_prefix.rstrip('/')
        self.brain_dir = brain_dir
        self.workspace_root = workspace_root
        self._explicit_north_star = project_north_star
        self.u_indices = [i for i, o in enumerate(self.objs) if o.get('type') == 'USER_INPUT']

    @classmethod
    def from_zip(
        cls,
        zip_path: str | Path,
        member: str = 'transcript/transcript_full.jsonl',
        prefix_dir: str = '',
        session_id: str = '',
        project_north_star: str = '',
    ) -> AgyNativeSource:
        zp = Path(zip_path)
        with zipfile.ZipFile(zp) as zf:
            raw = zf.read(member).decode('utf-8')
        objs = _parse_jsonl_safe(raw)
        return cls(
            objs,
            session_id=session_id,
            zip_path=zp,
            zip_prefix=prefix_dir,
            project_north_star=project_north_star,
            prune_rollbacks=False,
        )

    @classmethod
    def from_brain_dir(
        cls,
        brain_dir: str | Path,
        workspace_root: str | Path | None = None,
        project_north_star: str = '',
    ) -> AgyNativeSource:
        bd = Path(brain_dir)
        logs_dir = bd / '.system_generated' / 'logs'
        full_p = logs_dir / 'transcript_full.jsonl'
        compact_p = logs_dir / 'transcript.jsonl'
        src_p = full_p if full_p.is_file() else compact_p
        if not src_p.is_file():
            raise FileNotFoundError(f'No transcript found under {logs_dir}')
        raw = src_p.read_text(encoding='utf-8', errors='replace')
        objs = _parse_jsonl_safe(raw)
        ws = Path(workspace_root) if workspace_root else None
        return cls(
            objs,
            session_id=bd.name,
            brain_dir=bd,
            workspace_root=ws,
            project_north_star=project_north_star,
        )

    @classmethod
    def from_record_path(
        cls,
        record_path: str | Path,
        *,
        session_id: str = '',
        workspace_root: str | Path | None = None,
        project_north_star: str = '',
    ) -> AgyNativeSource:
        """Load AGY transcript from a live record path, inferring brain_dir when under .system_generated/logs."""
        p = Path(record_path)
        brain_dir: Path | None = None
        src_p = p
        if p.parent.name == 'logs' and p.parent.parent.name == '.system_generated':
            brain_dir = p.parents[2]
            full_p = p.parent / 'transcript_full.jsonl'
            if full_p.is_file():
                src_p = full_p
        raw = src_p.read_text(encoding='utf-8', errors='replace')
        objs = _parse_jsonl_safe(raw)
        ws = Path(workspace_root) if workspace_root else None
        eff_sid = session_id or (brain_dir.name if brain_dir is not None else p.stem)
        return cls(
            objs,
            session_id=eff_sid,
            brain_dir=brain_dir,
            workspace_root=ws,
            project_north_star=project_north_star,
        )

    def get_north_star(self) -> str:
        if self._explicit_north_star:
            return self._explicit_north_star
        return _discover_north_star(self.workspace_root, self.session_id)

    def snapshot_at_line(
        self,
        max_line_idx: int,
        start_u_num: int = 72,
    ) -> tuple[EnvContext, list[SurgeEvent], list[UserMessage], str, str]:
        """Strictly offline zero-future-leakage snapshot up to `max_line_idx` (inclusive).

        EnvContext (model & seen subagents) is strictly derived from rows <= hi.
        """
        hi = min(max_line_idx, len(self.objs) - 1)
        start_idx = self.u_indices[start_u_num - 1] if (1 <= start_u_num <= len(self.u_indices)) else 0
        cwd_roots = (str(self.workspace_root),) if self.workspace_root else ()
        if hi < start_idx:
            env = EnvContext(platform='agy', session_id=self.session_id, cwd=str(self.workspace_root or ''))
            return env, [], [], '', f'U{start_u_num:03d}'

        events: list[SurgeEvent] = []
        user_messages: list[UserMessage] = []
        seen_subagents: list[str] = []
        seen_subagent_set: set[str] = set()
        seq = 0
        u_counter = start_u_num - 1
        cur_u_num = f'U{start_u_num:03d}'
        cur_turn_id = ''
        last_model = ''

        def _record_subagent(sid: str) -> None:
            s = (sid or '').strip()
            if s and s not in seen_subagent_set:
                seen_subagent_set.add(s)
                seen_subagents.append(s)

        def _push(ev: SurgeEvent) -> None:
            nonlocal seq
            seq += 1
            ev.seq = seq
            events.append(ev)

        i = start_idx
        while i <= hi:
            row = self.objs[i]
            rtype = str(row.get('type') or '')
            status = str(row.get('status') or '')
            step_idx = row.get('step_index')
            step_h = f'step#{step_idx}' if isinstance(step_idx, int) else f'line#{i}'
            raw_ts = row.get('created_at')
            ts = short_ts(raw_ts)
            ts_ms = _parse_iso_ms(raw_ts)
            if row.get('model'):
                last_model = str(row['model'])

            # P1 #7: CANCELED step stops right here so canceled tool_calls are never emitted as executed
            if status == 'CANCELED':
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='打断', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                    title=f'原生状态 CANCELED（{rtype}，后续未执行）',
                    pull_ref=step_h, raw_line_idx=i,
                ))
                i += 1
                continue

            if rtype == 'USER_INPUT':
                u_counter += 1
                cur_u_num = f'U{u_counter:03d}'
                cur_turn_id = f'agy-{u_counter}'
                segs = _split_user_input(str(row.get('content') or ''), row.get('media'), cwd_roots)
                um = UserMessage(label=cur_u_num, parts=segs)
                user_messages.append(um)
                ev_title, was_ext = render_user_message(um)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='用户', handle=cur_u_num, turn_id=cur_turn_id, u_num=cur_u_num,
                    title=ev_title, pull_ref=step_h, raw_line_idx=i, truncated=was_ext,
                ))
                i += 1
                continue

            if rtype == 'CHECKPOINT':
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='失忆', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                    title='主 AI 上下文触发官方压缩（CHECKPOINT）',
                    high_risk=True, risk_tags=('上下文压缩',), pull_ref=step_h, raw_line_idx=i,
                ))
                i += 1
                continue

            if rtype == 'SYSTEM_MESSAGE':
                ev_s, sa_id = _parse_system_message(row, step_h, ts, ts_ms, cur_turn_id, cur_u_num, i)
                if sa_id:
                    _record_subagent(sa_id)
                if ev_s is not None:
                    _push(ev_s)
                i += 1
                continue

            if rtype == 'PLANNER_RESPONSE':
                thinking = str(row.get('thinking') or '').strip()
                if thinking:
                    sig_txt, was_trunc = extract_thinking_signal(thinking)
                    if sig_txt:
                        _push(SurgeEvent(
                            seq=0, ts=ts, ts_ms=ts_ms, kind='想', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                            title=sig_txt, pull_ref=step_h, raw_line_idx=i, truncated=was_trunc,
                        ))

                tcs = row.get('tool_calls') or []
                if isinstance(tcs, list) and tcs:
                    # P0 #2: absorb interleaved SYSTEM_MESSAGE rows while pairing parallel GENERIC results
                    paired: list[dict[str, Any] | None] = []
                    interleaved_sys: list[tuple[SurgeEvent, str]] = []
                    j = i + 1
                    while len(paired) < len(tcs) and j <= hi:
                        nxt = self.objs[j]
                        nt = str(nxt.get('type') or '')
                        if nt == 'GENERIC':
                            paired.append(nxt)
                            j += 1
                        elif nt == 'SYSTEM_MESSAGE':
                            nsi = nxt.get('step_index')
                            nh = f'step#{nsi}' if isinstance(nsi, int) else f'line#{j}'
                            nts_raw = nxt.get('created_at')
                            ev_s, sa_id = _parse_system_message(
                                nxt, nh, short_ts(nts_raw), _parse_iso_ms(nts_raw), cur_turn_id, cur_u_num, j,
                            )
                            if ev_s is not None:
                                interleaved_sys.append((ev_s, sa_id))
                            j += 1
                        elif nt in ('USER_INPUT', 'PLANNER_RESPONSE', 'CHECKPOINT'):
                            break
                        else:
                            # Skip unknown/metadata rows without truncating remaining parallel GENERIC results
                            j += 1
                    while len(paired) < len(tcs):
                        paired.append(None)

                    for tc_idx, (tc, gen) in enumerate(zip(tcs, paired)):
                        if not isinstance(tc, dict):
                            continue
                        is_pending = (gen is None)
                        skey = f'agy:{step_h}:{tc_idx}'
                        tname = str(tc.get('name') or '').strip()
                        raw_args = tc.get('args')
                        args = raw_args if isinstance(raw_args, dict) else {}
                        gen_step = gen.get('step_index') if (gen and isinstance(gen.get('step_index'), int)) else step_idx
                        gen_h = f'step#{gen_step}' if isinstance(gen_step, int) else step_h
                        gen_txt = str(gen.get('content') or '') if gen else ''
                        gen_exit = gen.get('exit_code') if gen else None
                        if isinstance(gen_exit, str) and gen_exit.lstrip('-').isdigit():
                            gen_exit = int(gen_exit)
                        elif not isinstance(gen_exit, int):
                            gen_exit = None
                        gen_err = bool(gen.get('error')) or (gen.get('status') == 'ERROR') if gen else False
                        dur_ms = _calc_generic_duration_ms(gen_txt) if gen_txt else None
                        gen_raw_ts = gen.get('created_at') if gen else raw_ts
                        gen_ts = short_ts(gen_raw_ts)
                        gen_ts_ms = _parse_iso_ms(gen_raw_ts)

                        if tname in ('update_focus', 'update_steps'):
                            continue
                        if tname == 'enter_plan_mode':
                            reason_raw = str(args.get('reason') or '').strip()
                            reason_disp, was_t, _ = spill_long_content(reason_raw)
                            _push(SurgeEvent(
                                seq=0, ts=ts, ts_ms=ts_ms, kind='切换', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=f'enter_plan_mode：{reason_disp}' if reason_disp else 'enter_plan_mode',
                                pull_ref=step_h, raw_line_idx=i, truncated=was_t,
                            ))
                            continue
                        if tname == 'exit_plan_mode':
                            plan_txt = str(args.get('plan') or '').strip()
                            disp, was_t, _ = spill_long_content(plan_txt)
                            _push(SurgeEvent(
                                seq=0, ts=ts, ts_ms=ts_ms, kind='拍板', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=f'exit_plan_mode：{disp}',
                                pull_ref=step_h, raw_line_idx=i, truncated=was_t,
                            ))
                            continue
                        if tname == 'ask_question':
                            qs = args.get('questions') or []
                            # Extract clean user answer body (strip Created At / Completed At / Duration headers)
                            ans_lines = [
                                ln.strip() for ln in gen_txt.split('\n')
                                if ln.strip() and not ln.strip().startswith(('Created At:', 'Completed At:', 'Duration:'))
                            ]
                            ans_body = '\n'.join(ans_lines).strip()
                            block_parts: list[str] = []
                            tail_notes: list[str] = []
                            if isinstance(qs, list):
                                for qi, q in enumerate(qs, start=1):
                                    if not isinstance(q, dict):
                                        continue
                                    q_txt = ' '.join(str(q.get('question') or '').split())
                                    opts = q.get('options') or []
                                    opt_strs = [f'({oi}) {" ".join(str(o).split())}' for oi, o in enumerate(opts, start=1) if o]
                                    seg = f'Q{qi}: {q_txt}'
                                    if opt_strs:
                                        seg += ' | 选项: ' + ' ; '.join(opt_strs)
                                    block_parts.append(seg)
                                    tail_notes.append(q_txt)
                            full_choice = '\n'.join(block_parts)
                            if ans_body:
                                full_choice = (full_choice + '\n用户回答: ' + ans_body).strip()
                                # Attach real user choice to current turn's user_messages without altering USER_INPUT count
                                if user_messages:
                                    q_tag = ' / '.join(tail_notes) or '提问选择'
                                    user_messages[-1] = user_messages[-1].append_text(f'[拍板选择答复: {q_tag} → {ans_body}]')
                            if full_choice:
                                first_q = (block_parts[0] if block_parts else 'ask_question')
                                disp, was_t, _ = spill_long_content(full_choice, title=first_q, threshold=1200)
                                if was_t and ans_body:
                                    disp = f'{disp}\n用户回答: {ans_body}'
                            else:
                                disp, was_t = 'ask_question', False
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='拍板选择', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=disp, duration_ms=dur_ms, pull_ref=gen_h, raw_line_idx=i, truncated=was_t,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        if tname in _READONLY_TOOLS:
                            raw_p = str(args.get('Path') or args.get('path') or args.get('query') or args.get('SearchPath') or '')
                            rp = relpath_clean(raw_p, cwd_roots) if ('/' in raw_p or '\\' in raw_p) else _one_line(raw_p, 80)
                            sl = args.get('StartLine') if isinstance(args.get('StartLine'), int) else None
                            el = args.get('EndLine') if isinstance(args.get('EndLine'), int) else None
                            rng, anchor = extract_file_range_and_anchor(gen_txt, file_path=raw_p, start_line=sl, end_line=el)
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='摸底', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=f'{tname} {rp}', is_readonly=True,
                                readonly_path=rp, readonly_range=rng, readonly_anchor=anchor,
                                duration_ms=dur_ms, is_error=gen_err, pull_ref=gen_h, raw_line_idx=i,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        if tname in _EDIT_TOOLS:
                            raw_p = str(args.get('Path') or args.get('path') or args.get('TargetFile') or '')
                            rp, detail, was_sp = _extract_edit_summary(tname, args, cwd_roots)
                            is_cfg = bool(HIGH_RISK_CONFIG_RE.search(raw_p))
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='改盘', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=rp, detail=detail,
                                high_risk=is_cfg, risk_tags=('改系统配置',) if is_cfg else (),
                                duration_ms=dur_ms, is_error=gen_err, pull_ref=gen_h, raw_line_idx=i,
                                truncated=was_sp,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        if tname == 'run_command':
                            cmd = str(args.get('CommandLine') or '')
                            summary_hint = str(args.get('toolSummary') or '').strip()
                            is_ro, hr, rtags = classify_command(cmd)
                            key_res = extract_key_result_line(gen_txt, exit_code=gen_exit)
                            inner_err = has_inner_error(key_res)
                            ro = is_ro and (not gen_err) and (gen_exit in (None, 0)) and (not inner_err)
                            cmd_disp, was_t, _ = spill_long_content(cmd, title=summary_hint)
                            title_s = f'[{summary_hint}] {cmd_disp}' if (summary_hint and not was_t) else cmd_disp
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='命令', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=title_s, detail=key_res,
                                high_risk=hr, risk_tags=rtags,
                                exit_code=gen_exit, duration_ms=dur_ms, is_error=gen_err or (gen_exit not in (None, 0)),
                                is_readonly=ro, readonly_path=(summary_hint or cmd_disp[:48]) if ro else '',
                                pull_ref=gen_h, raw_line_idx=i, truncated=was_t,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        if tname in ('invoke_subagent', 'send_message'):
                            role = str(args.get('Role') or args.get('Recipient') or '')
                            pr = str(args.get('Prompt') or args.get('Message') or '').strip()
                            if tname == 'invoke_subagent' and gen_txt:
                                cid_m = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', gen_txt, re.I)
                                if cid_m:
                                    _record_subagent(cid_m.group(1))
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='协作', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=f'{tname} {role}：{pr}',
                                duration_ms=dur_ms, is_error=gen_err, pull_ref=gen_h, raw_line_idx=i,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        args_dump = json.dumps(args, ensure_ascii=False)
                        args_disp, was_t, _ = spill_long_content(args_dump, title=tname)
                        _push(SurgeEvent(
                            seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='MCP', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                            title=f'{tname} {args_disp}',
                            detail=extract_key_result_line(gen_txt, gen_exit),
                            exit_code=gen_exit, duration_ms=dur_ms, is_error=gen_err,
                            pull_ref=gen_h, raw_line_idx=i, truncated=was_t,
                            pending=is_pending, stable_key=skey,
                        ))

                    for ev_s, sa_id in interleaved_sys:
                        if sa_id:
                            _record_subagent(sa_id)
                        _push(ev_s)

                    content_txt = str(row.get('content') or '').strip()
                    if content_txt:
                        _push(SurgeEvent(
                            seq=0, ts=ts, ts_ms=ts_ms, kind='回复', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                            title=content_txt, pull_ref=step_h, raw_line_idx=i,
                        ))
                    i = j
                    continue

                content_txt = str(row.get('content') or '').strip()
                if content_txt:
                    next_is_boundary = (i + 1 > hi) or (self.objs[i + 1].get('type') == 'USER_INPUT')
                    kind = '交卷' if next_is_boundary else '回复'
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind=kind, handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                        title=content_txt, pull_ref=step_h, raw_line_idx=i,
                    ))
                i += 1
                continue

            i += 1

        # Strictly derived from <= hi rows (zero future leakage in EnvContext)
        env = EnvContext(
            platform='agy',
            session_id=self.session_id,
            cwd=str(self.workspace_root) if self.workspace_root else '',
            model=last_model,
            children=seen_subagents,
        )
        return env, events, user_messages, cur_turn_id, cur_u_num


def load_native_snapshot(
    *,
    cid: str,
    record_path: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    cache: dict | None = None,
    **_ignored,
) -> NativeSnapshot | None:
    """Unified dialect adapter returning a cached NativeSnapshot for an AGY session."""
    rec_p = Path(record_path) if record_path else None
    if rec_p is None or not rec_p.is_file():
        return None
    src_p = rec_p
    if rec_p.parent.name == 'logs' and rec_p.parent.parent.name == '.system_generated':
        full_p = rec_p.parent / 'transcript_full.jsonl'
        if full_p.is_file():
            src_p = full_p
    try:
        st = src_p.stat()
    except OSError:
        return None
    sig = (str(src_p), int(st.st_mtime_ns), int(st.st_size))
    if cache is not None:
        cached = cache.get('AGY')
        if isinstance(cached, NativeSnapshot) and cached.sig == sig:
            return cached
    try:
        src = AgyNativeSource.from_record_path(
            rec_p, session_id=cid, workspace_root=(cwd or None),
        )
        if not src.objs:
            return None
        env, events, user_msgs, n_turn_id, n_u_num = src.snapshot_at_line(len(src.objs) - 1, start_u_num=1)
    except Exception:
        return None
    if not events:
        return None
    if cwd and not env.cwd:
        env.cwd = cwd
    if model and not env.model:
        env.model = model
    snap = NativeSnapshot(
        platform='AGY',
        sig=sig,
        env=env,
        events=events,
        user_msgs=user_msgs,
        turn_id=n_turn_id,
        u_num=n_u_num,
        default_u_num='U1',
        turn_anchors=extract_turn_anchors(src.objs),
    )
    if cache is not None:
        cache['AGY'] = snap
    return snap
