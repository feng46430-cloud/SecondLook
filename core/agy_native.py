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
from typing import Any
import zipfile

from surge_models import (
    EnvContext,
    HIGH_RISK_CONFIG_RE,
    NativeSnapshot,
    SurgeEvent,
    _one_line,
    classify_command,
    compact_long_user_paste,
    extract_code_anchors,
    extract_file_range_and_anchor,
    extract_key_result_line,
    extract_thinking_signal,
    has_inner_error,
    relpath_clean,
    short_ts,
)

_USER_REQ_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.S)
_ADD_META_RE = re.compile(r'<ADDITIONAL_METADATA>\s*(.*?)\s*</ADDITIONAL_METADATA>', re.S)
_MENTION_BLOCK_RE = re.compile(
    r'(@\[[^\]]+\])\s+is a \[([^\]]+)\]:\s*(.*?)(?=\n\s*@\[[^\]]+\]\s+is a \[|\Z)',
    re.S,
)
_SYS_MSG_HEADER_RE = re.compile(
    r'\[Message\]\s+timestamp=([^\s]+)\s+sender=([^\s]+)\s+priority=([^\s]+)\s+content=(.*)',
    re.S,
)
_EXIT_RE = re.compile(r'(?:exit(?:_code|\s+code)?|exited with code|returncode)\s*[:=]?\s*(-?\d+)', re.I)
_DURATION_S_RE = re.compile(r'Duration:\s*([^\r\n]+)')
_TASK_ID_RE = re.compile(r'\btask-(\d+)\b', re.I)
_CREATED_RE = re.compile(r'Created At:\s*([^\r\n]+)')
_COMPLETED_RE = re.compile(r'Completed At:\s*([^\r\n]+)')
_BLOCKER_RE = re.compile(r'(?:VERDICT\s*:\s*\S+|\[?BLOCKER\]?|FAIL(?:ED)?|阻断|失败|报错|异常|遗漏|越界)', re.I)
_STOP_HOOK_RE = re.compile(r'Stop hook blocked termination:\s*(.*)', re.S)

_READONLY_TOOLS = frozenset((
    'read_file', 'view_file', 'view_file_outline', 'view_code_item',
    'grep_search', 'find_by_name', 'list_dir', 'read_resource',
    'list_resources', 'read_url_content', 'search_web',
))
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


def parse_user_input_text(raw_content: str, media: Any = None, cwd_roots: tuple[str, ...] = ()) -> str:
    """Extract clean user request AND inline-expand @[Quote]/@[Side question]/@[ITEM] bodies."""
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
                    compact = _one_line(' / '.join(clean_lines), 1500)
                    mentions.append(f'[{tag}({kind}): {compact}]')

    parts = [req_text] if req_text else []
    parts.extend(mentions)
    if media:
        if isinstance(media, list):
            names = []
            for item in media:
                if isinstance(item, dict):
                    names.append(str(item.get('path') or item.get('name') or item.get('mime_type') or '附件'))
                else:
                    names.append(str(item)[:60])
            if names:
                parts.append(f'[附图/附件: {", ".join(relpath_clean(n, cwd_roots) for n in names[:4])}]')
        else:
            parts.append('[附图/附件]')
    return '\n'.join(parts).strip()


def _summarize_bg_result(body: str) -> tuple[int | None, int | None, str, str]:
    em = _EXIT_RE.search(body)
    code = int(em.group(1)) if em else None
    dm = _DURATION_S_RE.search(body)
    dur_ms = _parse_duration_str_ms(dm.group(1)) if dm else None
    tm = _TASK_ID_RE.search(body)
    task_ref = f'task-{tm.group(1)}.log' if tm else ''
    key_res = extract_key_result_line(body, exit_code=code, max_chars=240)
    return code, dur_ms, task_ref, key_res


def _extract_edit_summary(name: str, args: dict[str, Any], cwd_roots: tuple[str, ...] = ()) -> tuple[str, str]:
    """Use stdlib `difflib.unified_diff(..., n=0)` for accurate +/- line counts and anchors."""
    raw_path = str(args.get('Path') or args.get('path') or args.get('TargetFile') or '')
    rp = relpath_clean(raw_path, cwd_roots)
    if name == 'write_file':
        content = str(args.get('Content') or '')
        anchors, _, _ = extract_code_anchors(content, file_path=raw_path)
        lines_n = len(content.split('\n')) if content else 0
        mode = '追加' if args.get('Append') else ('覆写' if args.get('Overwrite') else '新建')
        detail = f'{mode} {lines_n}行'
        if anchors:
            detail += f'，符号: {", ".join(anchors)}'
        return rp, detail

    edits = args.get('Edits')
    items = [e for e in edits if isinstance(e, dict)] if isinstance(edits, list) and edits else [args]
    diff_lines: list[str] = []
    for e in items:
        t = str(e.get('Target') or '')
        r = str(e.get('Replacement') or '')
        if not t and not r:
            continue
        t_lines = t.split('\n')
        r_lines = r.split('\n')
        if len(t_lines) + len(r_lines) > 2000:
            return rp, f'大块改写（原{len(t_lines)}行→新{len(r_lines)}行，跳过逐行diff）'
        diff_lines.extend(
            difflib.unified_diff(
                t_lines,
                r_lines,
                lineterm='',
                n=0,
            )
        )
    joined = '\n'.join(diff_lines)
    anchors, added, removed = extract_code_anchors(joined, file_path=raw_path)
    detail = f'+{added}/-{removed}行'
    if anchors:
        detail += f'，锚点: {", ".join(anchors)}'
    return rp, detail


def format_step_pull(rows: list[dict[str, Any]]) -> str:
    """Render readable raw step content without token counts, model metadata, or indent bloat."""
    blocks: list[str] = []
    for r in rows:
        si = r.get('step_index')
        rt = str(r.get('type') or '')
        st = str(r.get('status') or '')
        hdr = f'=== step#{si} {rt} ({st}) ==='
        lines = [hdr]
        if r.get('exit_code') is not None:
            lines.append(f"exit_code: {r['exit_code']}")
        if r.get('error'):
            lines.append(f"error: {r['error']}")
        thinking = str(r.get('thinking') or '').strip()
        if thinking:
            lines.append('thinking:\n' + thinking)
        tcs = r.get('tool_calls') or []
        if isinstance(tcs, list) and tcs:
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get('name') or '')
                args = tc.get('args') if isinstance(tc.get('args'), dict) else {}
                lines.append(f'tool: {tname}')
                for key in ('Path', 'CommandLine', 'toolSummary', 'plan', 'reason', 'Prompt', 'Message', 'Target', 'Replacement', 'Content'):
                    val = args.get(key)
                    if val is not None and str(val) != '':
                        lines.append(f'  {key}:\n{val}' if '\n' in str(val) else f'  {key}: {val}')
                edits = args.get('Edits')
                if isinstance(edits, list) and edits:
                    for idx, e in enumerate(edits, start=1):
                        if isinstance(e, dict):
                            lines.append(f'  edit#{idx} Target:\n{e.get("Target", "")}')
                            lines.append(f'  edit#{idx} Replacement:\n{e.get("Replacement", "")}')
        content = str(r.get('content') or '').strip()
        if content:
            lines.append('content:\n' + content)
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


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
        oids = re.findall(r'\[([A-Za-z0-9_-]+)\s*\|\s*(?:轻提示|高危核查|上轮交卷未结高危核查)\]', content)
        if not oids:
            m_old = re.search(r'\[([a-f0-9]{8,12})\s*\|', content)
            if m_old:
                oids = [m_old.group(1)]
        if not oids:
            oid_s = '轻拍提醒'
        elif len(oids) == 1:
            oid_s = f'卡 {oids[0]}'
        else:
            oid_s = f'卡 {",".join(oids)}'
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='回执', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'另想轻拍肩已送达主 AI（{oid_s}）',
            detail=f'ids={",".join(oids)}' if oids else '',
            pull_ref=step_h, raw_line_idx=line_idx,
        ), ''

    if 'Stop hook blocked termination:' in content:
        sm = _STOP_HOOK_RE.search(content)
        reason = _one_line(sm.group(1).replace('</SYSTEM_MESSAGE>', '') if sm else '', 200)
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
            lead = _one_line(body, 180)
            return SurgeEvent(
                seq=0, ts=ts, ts_ms=ts_ms, kind='后台运行中', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                title=f'{task_tag} 仍在运行（{lead}）',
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
        lines = [ln.strip() for ln in body.split('\n') if ln.strip()]
        lead = _one_line(lines[0] if lines else '', 140)
        sig = [_one_line(ln, 140) for ln in lines[1:] if _BLOCKER_RE.search(ln)][:2]
        det = ' | '.join(sig)
        sa_id = sender.rsplit('/', 1)[-1]
        return SurgeEvent(
            seq=0, ts=ts, ts_ms=ts_ms, kind='协作回信', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
            title=f'{sa_id}：{lead}',
            detail=det, pull_ref=step_h, raw_line_idx=line_idx,
        ), sa_id
    return None, ''


class AgyNativeSource:
    """Read-only official native AGY transcript + assets reader with zero-leakage pull_handle."""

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
    ) -> None:
        self.objs = objs
        self.session_id = session_id
        self.zip_path = zip_path
        self.zip_prefix = zip_prefix.rstrip('/')
        self.brain_dir = brain_dir
        self.workspace_root = workspace_root
        self._explicit_north_star = project_north_star
        self._step_index_map: dict[int, list[dict[str, Any]]] = {}
        for o in objs:
            si = o.get('step_index')
            if isinstance(si, int):
                self._step_index_map.setdefault(si, []).append(o)
        self.u_indices = [i for i, o in enumerate(objs) if o.get('type') == 'USER_INPUT']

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
    ) -> tuple[EnvContext, list[SurgeEvent], list[tuple[str, str]], str, str]:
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
        user_messages: list[tuple[str, str]] = []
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
                expanded = parse_user_input_text(str(row.get('content') or ''), row.get('media'), cwd_roots)
                user_messages.append((cur_u_num, expanded))
                ev_title, was_ext = compact_long_user_paste(expanded, step_h, threshold=2500, head_keep=600, tail_keep=400)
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
                        disp = f'{sig_txt}（共 {len(thinking)} 字，句柄 {step_h}）' if was_trunc else sig_txt
                        _push(SurgeEvent(
                            seq=0, ts=ts, ts_ms=ts_ms, kind='想', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                            title=disp, pull_ref=step_h, raw_line_idx=i, truncated=was_trunc,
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
                            was_t = len(reason_raw) > 260
                            reason = _one_line(reason_raw, 260)
                            if was_t:
                                reason += f'（原文共 {len(reason_raw)} 字，句柄 {step_h}）'
                            _push(SurgeEvent(
                                seq=0, ts=ts, ts_ms=ts_ms, kind='切换', handle=step_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=f'enter_plan_mode：{reason}' if reason else 'enter_plan_mode',
                                pull_ref=step_h, raw_line_idx=i, truncated=was_t,
                            ))
                            continue
                        if tname == 'exit_plan_mode':
                            plan_txt = str(args.get('plan') or '').strip()
                            was_t = len(plan_txt) > 1200
                            disp = _one_line(plan_txt, 1200)
                            if was_t:
                                disp += f'（原文共 {len(plan_txt)} 字，句柄 {step_h}）'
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
                                    q_txt = _one_line(str(q.get('question') or ''), 200)
                                    opts = q.get('options') or []
                                    opt_strs = [f'({oi}) {_one_line(str(o), 160)}' for oi, o in enumerate(opts, start=1) if o]
                                    seg = f'Q{qi}: {q_txt}'
                                    if opt_strs:
                                        seg += ' | 选项: ' + ' ; '.join(opt_strs)
                                    block_parts.append(seg)
                                    tail_notes.append(q_txt[:60])
                            full_choice = '\n'.join(block_parts)
                            if ans_body:
                                full_choice = (full_choice + '\n用户回答: ' + ans_body).strip()
                                # Attach real user choice to current turn's user_messages without altering USER_INPUT count
                                if user_messages:
                                    last_lbl, last_txt = user_messages[-1]
                                    q_tag = ' / '.join(tail_notes[:2]) or '提问选择'
                                    user_messages[-1] = (last_lbl, f'{last_txt}\n[拍板选择答复: {q_tag} → {ans_body}]')
                            was_t = len(full_choice) > 1200
                            if was_t and ans_body:
                                # Never drop user answer when compacting long option blocks
                                keep_q = max(200, 1100 - len(ans_body))
                                disp = f'{full_choice[:keep_q].rstrip()}…\n用户回答: {ans_body}（选项全文句柄 {gen_h}）'
                            else:
                                disp = full_choice or 'ask_question'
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
                            rp, detail = _extract_edit_summary(tname, args, cwd_roots)
                            is_cfg = bool(HIGH_RISK_CONFIG_RE.search(raw_p))
                            _push(SurgeEvent(
                                seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='改盘', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                                title=rp, detail=detail,
                                high_risk=is_cfg, risk_tags=('改系统配置',) if is_cfg else (),
                                duration_ms=dur_ms, is_error=gen_err, pull_ref=gen_h, raw_line_idx=i,
                                pending=is_pending, stable_key=skey,
                            ))
                            continue

                        if tname == 'run_command':
                            cmd = str(args.get('CommandLine') or '')
                            summary_hint = str(args.get('toolSummary') or '').strip()
                            is_ro, hr, rtags = classify_command(cmd)
                            key_res = extract_key_result_line(gen_txt, exit_code=gen_exit, max_chars=240)
                            inner_err = has_inner_error(key_res)
                            ro = is_ro and (not gen_err) and (gen_exit in (None, 0)) and (not inner_err)
                            was_t = len(cmd) > 220
                            cmd_disp = _one_line(cmd, 220)
                            if was_t:
                                cmd_disp += f'（原文共 {len(cmd)} 字，句柄 {gen_h}）'
                            title_s = f'[{summary_hint}] {cmd_disp}' if summary_hint else cmd_disp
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
                            pr = _one_line(str(args.get('Prompt') or args.get('Message') or ''), 200)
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
                        was_t = len(args_dump) > 140
                        _push(SurgeEvent(
                            seq=0, ts=gen_ts, ts_ms=gen_ts_ms, kind='MCP', handle=gen_h, turn_id=cur_turn_id, u_num=cur_u_num,
                            title=f'{tname} {_one_line(args_dump, 140)}',
                            detail=extract_key_result_line(gen_txt, gen_exit, 180),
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

    def pull_handle(self, handle: str, *, max_line_idx: int | None = None) -> dict[str, Any]:
        """Lossless on-demand pull returning clean readable content by official handle."""
        h = (handle or '').strip()
        if h.startswith('step#') and h[5:].isdigit():
            n = int(h[5:])
            h = f'step#{n}'
            if self.brain_dir and max_line_idx is None:
                out_p = self.brain_dir / '.system_generated' / 'steps' / str(n) / 'output.txt'
                if out_p.is_file():
                    raw = out_p.read_text(encoding='utf-8', errors='replace')
                    return {'ok': True, 'handle': h, 'source': str(out_p), 'bytes': len(raw.encode('utf-8')), 'content': raw}
            if max_line_idx is not None:
                hi = min(max_line_idx, len(self.objs) - 1)
                matched = [self.objs[idx] for idx in range(0, hi + 1) if self.objs[idx].get('step_index') == n]
            else:
                matched = self._step_index_map.get(n) or []
            if matched:
                readable = format_step_pull(matched)
                return {
                    'ok': True,
                    'handle': h,
                    'source': f'transcript_full[step_index={n}]',
                    'bytes': len(readable.encode('utf-8')),
                    'content': readable,
                }
            return {'ok': False, 'handle': h, 'error': f'step {n} not found'}

        if h.startswith('task-'):
            fname = h if h.endswith('.log') else f'{h}.log'
            if self.brain_dir:
                tp = self.brain_dir / '.system_generated' / 'tasks' / fname
                if tp.is_file():
                    raw = tp.read_text(encoding='utf-8', errors='replace')
                    return {'ok': True, 'handle': h, 'source': str(tp), 'bytes': len(raw.encode('utf-8')), 'content': raw}
            if self.zip_path and self.zip_prefix:
                member = f'{self.zip_prefix}/system_generated/tasks/{fname}'
                with zipfile.ZipFile(self.zip_path) as zf:
                    if member in zf.namelist():
                        raw = zf.read(member).decode('utf-8', errors='replace')
                        return {'ok': True, 'handle': h, 'source': f'zip:{member}', 'bytes': len(raw.encode('utf-8')), 'content': raw}
            return {'ok': False, 'handle': h, 'error': f'task log {fname} not found'}

        if h.startswith('subagent:'):
            sid = h.split(':', 1)[1].strip()
            if self.brain_dir:
                sp = self.brain_dir / '.system_generated' / 'subagents' / f'{sid}.json'
                if sp.is_file():
                    raw = sp.read_text(encoding='utf-8', errors='replace')
                    return {'ok': True, 'handle': h, 'source': str(sp), 'bytes': len(raw.encode('utf-8')), 'content': raw}
            if self.zip_path and self.zip_prefix:
                member = f'{self.zip_prefix}/subagents/{sid}.json'
                with zipfile.ZipFile(self.zip_path) as zf:
                    if member in zf.namelist():
                        raw = zf.read(member).decode('utf-8', errors='replace')
                        return {'ok': True, 'handle': h, 'source': f'zip:{member}', 'bytes': len(raw.encode('utf-8')), 'content': raw}
            return {'ok': False, 'handle': h, 'error': f'subagent {sid} not found'}

        return {'ok': False, 'handle': h, 'error': 'unsupported handle format'}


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
        pull_handle=src.pull_handle,
    )
    if cache is not None:
        cache['AGY'] = snap
    return snap
