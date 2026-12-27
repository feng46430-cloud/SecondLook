"""Four-layer Native Surge Context Compiler with C1 per-turn-per-track tail anchor cadence.

Zero external sandbox dependencies: imports self-contained contracts and SecondLook north star
from `surge_prompts`.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import re
from typing import Sequence

import nudge_hook
from surge_models import (
    CompiledPacket,
    EnvContext,
    RhythmStats,
    SurgeEvent,
    TrackCursor,
    UserMessage,
    compact_long_user_paste,
    default_spill_dir,
    fold_readonly_events,
    render_user_message,
)
from surge_prompts import (
    CONSULT_CONTRACT,
    DRAFT_CONTRACT,
    HANDIN_CONTRACT,
    POLISH_CONTRACT,
    REALTIME_CONTRACT,
    REALTIME_NORTH_STAR,
    SEC_5_5,
    SECONDLOOK_NORTH_STAR,
)

_HANDIN_EXPLICIT_PATH_KINDS = frozenset((
    '用户', '拍板', '拍板选择', '回复', '交卷', '想',
    '切换', '打断', '拦停', '失忆',
))
_DRAFT_IDEA_KINDS = frozenset((
    '用户', '拍板', '拍板选择', '想', '回复', '交卷',
    '切换', '打断', '失忆',
))
_IMG_TAG_RE = re.compile(r'\[附图[^\]]*\]')


def _format_opinion_line(
    op: dict,
    denies_by_target: dict[str, list[dict]],
) -> tuple[str, str]:
    """Return (formatted '- ...' line, delivery phase)."""
    oid = str(op.get('opinion_id') or '')
    ref_id = str(op.get('ref_id') or '')
    id_expr = f'[update:{ref_id} → reply:{oid}]' if ref_id else oid
    deny_prefix = ' '.join(
        f"[deny by {nudge_hook.track_label(d.get('source_track')) or '未知'} id:{d.get('opinion_id', '')} reason:{d.get('reason') or 'unspecified'}]"
        for d in denies_by_target.get(oid, ())
    )
    head = f'{deny_prefix} {id_expr}' if deny_prefix else id_expr
    aud = str(op.get('audience') or '')
    src_lbl = nudge_hook.track_label(op.get('source_track'))
    track_tag = f' [{src_lbl}]' if src_lbl else ''
    ns = op.get('nudge_status')
    phase = str(ns.get('phase') or '') if isinstance(ns, dict) else ''
    if not phase and op.get('nudge_queued'):
        phase = 'pending'
    meta_parts = [aud, str(op.get('priority') or ''), str(op.get('stance') or '')]
    if phase:
        meta_parts.append(f'投递:{phase}')
    line = (
        f"- {head}{track_tag} ({'/'.join(meta_parts[:3])}"
        f"{' | ' + meta_parts[3] if len(meta_parts) > 3 else ''}): "
        f"{' '.join(str(op.get('summary') or '').split())}"
    )
    return line, phase


def _format_rt_ts_hhmmss(ts_ms: int | None) -> str:
    if ts_ms is None or ts_ms <= 0:
        return '??:??:??'
    import datetime
    try:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
    except (OSError, OverflowError, ValueError):
        return '??:??:??'
    return dt.strftime('%H:%M:%S')


def _trim_polish_text(text: str, *, max_chars: int, head_chars: int, tail_chars: int) -> str:
    """Trim overly long last-turn context inline without emitting any spill/tool hint."""
    clean = (text or '').strip()
    if len(clean) <= max_chars:
        return clean
    return f'{clean[:head_chars].rstrip()}\n……（中间省略 {len(clean) - head_chars - tail_chars} 字）……\n{clean[-tail_chars:].lstrip()}'


def _short_sha(text: str) -> str:
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()[:16]


def get_secondlook_north_star(mode: str) -> str:
    """Return track-specific north star (Nano inspector for realtime, empty for polish, partner for others)."""
    if mode == 'polish':
        return ''
    return REALTIME_NORTH_STAR if mode == 'realtime' else SECONDLOOK_NORTH_STAR


def get_contract(mode: str) -> str:
    """Return fixed Layer-1 contract for realtime/handin/draft/polish/consult track."""
    if mode == 'handin':
        return HANDIN_CONTRACT
    if mode == 'draft':
        return DRAFT_CONTRACT
    if mode == 'polish':
        return POLISH_CONTRACT
    if mode == 'consult':
        return CONSULT_CONTRACT
    return REALTIME_CONTRACT


def build_full_tail_anchor(
    user_messages: Sequence[UserMessage],
    project_north_star: str,
    secondlook_north_star: str | None = None,
    start_label: str = 'U072',
) -> str:
    """Full Layer-4 dual north star + incrementally accumulated verbatim user messages.

    Automatically externalizes very long pasted user text (>1,200 chars) by keeping its title
    and spilling the full text to a local file for read_text_file drill-down.
    """
    sl_ns = (secondlook_north_star if secondlook_north_star is not None else SECONDLOOK_NORTH_STAR).strip()
    proj_ns = (project_north_star or '（未配置项目北极星）').strip()
    first_label = user_messages[0].label if user_messages else start_label
    last_label = user_messages[-1].label if user_messages else start_label
    lines: list[str] = []
    if sl_ns:
        lines.extend([
            '【另想自己的北极星】',
            sl_ns,
            '',
        ])
    lines.extend([
        '【项目北极星】',
        proj_ns,
        '',
        f'【截至本轮全部用户原话（含引用还原与拍板选择，共 {len(user_messages)} 条，{first_label}~{last_label}）】',
    ])
    for um in user_messages:
        compacted, _was_ext = render_user_message(um)
        lines.append(f'[{um.label}] {compacted}')
    return '\n'.join(lines)


def _compute_rhythm(turn_events: Sequence[SurgeEvent], u_num: str) -> RhythmStats:
    tool_kinds = {'摸底', '改盘', '命令', 'MCP', '搜索', '看图', '生图'}
    exec_kinds = {'改盘', '命令', 'MCP'}
    tool_steps = 0
    edit_steps = 0
    consec_err = 0
    total_err = 0
    stop_hook_count = 0
    compaction_count = 0
    last_nudge_idx: int | None = None

    for idx, ev in enumerate(turn_events):
        is_fail = ev.is_error or (ev.exit_code is not None and ev.exit_code != 0)
        if ev.kind in tool_kinds:
            tool_steps += 1
            if ev.kind == '改盘':
                edit_steps += 1
            if ev.kind in exec_kinds:
                if is_fail:
                    consec_err += 1
                    total_err += 1
                else:
                    consec_err = 0
            elif is_fail:
                total_err += 1
        elif ev.kind == '后台结果':
            if is_fail:
                consec_err += 1
                total_err += 1
            else:
                consec_err = 0
        elif ev.kind == '拦停':
            stop_hook_count += 1
        elif ev.kind == '失忆':
            compaction_count += 1
        elif ev.kind == '回执':
            last_nudge_idx = idx

    # Prefer native millisecond timestamps (immune to UTC/local mixing & midnight rollover)
    elapsed_s = 0.0
    ms_vals = [ev.ts_ms for ev in turn_events if ev.ts_ms is not None]
    if len(ms_vals) >= 2:
        elapsed_s = max(0.0, (ms_vals[-1] - ms_vals[0]) / 1000.0)

    steps_ago = None
    if last_nudge_idx is not None:
        steps_ago = sum(1 for ev in turn_events[last_nudge_idx + 1:] if ev.kind in tool_kinds)

    return RhythmStats(
        u_num=u_num,
        elapsed_s=elapsed_s,
        tool_steps=tool_steps,
        edit_steps=edit_steps,
        consec_errors=consec_err,
        total_errors=total_err,
        stop_hook_count=stop_hook_count,
        last_nudge_steps_ago=steps_ago,
        compaction_count=compaction_count,
    )


def _render_surge_by_turn(events: Sequence[SurgeEvent], show_turn_dividers: bool) -> list[str]:
    """Render events folded within each user turn; insert explicit divider on cross-turn delta."""
    if not events:
        return []
    if not show_turn_dividers:
        return fold_readonly_events(list(events))

    lines: list[str] = []
    cur_u: str | None = None
    bucket: list[SurgeEvent] = []
    distinct_turns = {ev.u_num for ev in events if ev.u_num}
    multi_turn = len(distinct_turns) > 1

    def _flush() -> None:
        if bucket:
            lines.extend(fold_readonly_events(bucket))
            bucket.clear()

    for ev in events:
        if ev.u_num != cur_u:
            _flush()
            cur_u = ev.u_num
            if multi_turn and cur_u:
                lines.append(f'--- 进入 {cur_u} ---')
        bucket.append(ev)
    _flush()
    return lines


def compute_tail_state(
    staged: TrackCursor,
    user_messages: Sequence[UserMessage],
    project_north_star: str,
    cur_turn_id: str,
    rotate: bool,
) -> dict:
    """Compute C1 tail-anchor decision and incremental delta against staged cursor."""
    proj_ns_norm = (project_north_star or '').strip()
    proj_ns_hash = _short_sha(proj_ns_norm)
    if user_messages:
        last_um = user_messages[-1]
        last_u_lbl = last_um.label
        last_u_txt = '\n'.join(v for _k, v in last_um.parts if v).strip()
    else:
        last_u_lbl, last_u_txt = '', ''
    last_u_sig = _short_sha(last_u_txt)
    need_full_tail = (
        rotate
        or (staged.last_full_tail_u_count < 0)
        or (len(user_messages) < staged.last_full_tail_u_count)
    )
    new_ums: tuple[UserMessage, ...] = ()
    prev_u_lbl = ''
    prev_u_delta = ''
    if (not need_full_tail) and (len(user_messages) > staged.last_full_tail_u_count):
        new_ums = tuple(user_messages[staged.last_full_tail_u_count:])
        prev_idx = staged.last_full_tail_u_count - 1
        if prev_idx >= 0:
            prev_cur_txt = '\n'.join(v for _k, v in user_messages[prev_idx].parts if v).strip()
            prev_saved = staged.last_tail_user_text
            if prev_saved and prev_cur_txt != prev_saved:
                prev_u_lbl = user_messages[prev_idx].label
                prev_u_delta = (
                    compact_long_user_paste(prev_cur_txt[len(prev_saved):].strip(), threshold=1200)[0]
                    if prev_cur_txt.startswith(prev_saved)
                    else render_user_message(user_messages[prev_idx])[0]
                )
    ns_changed = (not need_full_tail) and (staged.last_project_ns_hash != '') and (proj_ns_hash != staged.last_project_ns_hash)
    prev_u_txt = staged.last_tail_user_text
    if (not need_full_tail) and (not new_ums) and (staged.last_tail_user_sig != '') and (last_u_sig != staged.last_tail_user_sig):
        delta_u = last_u_txt[len(prev_u_txt):].strip() if (prev_u_txt and last_u_txt.startswith(prev_u_txt)) else last_u_txt
        last_u_changed = bool(delta_u)
    else:
        delta_u = ''
        last_u_changed = False
    return {
        'proj_ns_norm': proj_ns_norm,
        'proj_ns_hash': proj_ns_hash,
        'last_u_lbl': last_u_lbl,
        'last_u_txt': last_u_txt,
        'last_u_sig': last_u_sig,
        'need_full_tail': need_full_tail,
        'new_ums': new_ums,
        'prev_u_lbl': prev_u_lbl,
        'prev_u_delta': prev_u_delta,
        'ns_changed': ns_changed,
        'delta_u': delta_u,
        'last_u_changed': last_u_changed,
    }


def render_tail_anchor(
    staged: TrackCursor,
    tail_state: dict,
    *,
    user_messages: Sequence[UserMessage],
    project_north_star: str,
    cur_turn_id: str,
    cur_u_num: str,
    start_label: str,
    secondlook_north_star: str | None = None,
) -> str:
    """Render full or reuse/delta C1 tail anchor and advance staged tail fields."""
    if tail_state['need_full_tail']:
        tail_txt = build_full_tail_anchor(
            user_messages=user_messages,
            project_north_star=project_north_star,
            secondlook_north_star=secondlook_north_star,
            start_label=start_label,
        )
        staged.last_full_tail_u_count = len(user_messages)
        staged.last_full_tail_turn_id = cur_turn_id
    elif tail_state['new_ums']:
        prev_cnt = max(0, staged.last_full_tail_u_count)
        new_ums: tuple[UserMessage, ...] = tail_state['new_ums']
        first_new = new_ums[0].label
        last_new = new_ums[-1].label
        tail_chunks = [
            f'【尾锚沿用】本轮（{cur_u_num}，共 {len(user_messages)} 条用户原话）'
            f'此前 {prev_cnt} 条用户原话与项目目标已在当前会话前拍锚定。'
        ]
        sl_ns = (secondlook_north_star if secondlook_north_star is not None else SECONDLOOK_NORTH_STAR).strip()
        if sl_ns:
            tail_chunks.append(f'【另想自己的北极星】\n{sl_ns}')
        if tail_state['ns_changed']:
            tail_chunks.append(
                '【项目北极星已更新（替换前拍旧版）】\n'
                + (tail_state['proj_ns_norm'] or '（已清空项目北极星）')
            )
        if tail_state['prev_u_delta']:
            tail_chunks.append(f"【上轮补充（追加至 {tail_state['prev_u_lbl']}）】\n{tail_state['prev_u_delta']}")
        new_lines = [f'【本轮新增用户原话（{first_new}~{last_new}，共 {len(new_ums)} 条）】']
        for um in new_ums:
            compacted, _was_ext = render_user_message(um)
            new_lines.append(f'[{um.label}] {compacted}')
        tail_chunks.append('\n'.join(new_lines))
        tail_txt = '\n\n'.join(tail_chunks)
        staged.last_full_tail_u_count = len(user_messages)
        staged.last_full_tail_turn_id = cur_turn_id
    elif tail_state['ns_changed'] or tail_state['last_u_changed']:
        tail_chunks = [
            f'【尾锚沿用】本轮（{cur_u_num}，共 {len(user_messages)} 条用户原话）'
            '完整双重北极星与原话已在当前会话前拍锚定。'
        ]
        if tail_state['ns_changed']:
            tail_chunks.append(
                '【项目北极星已更新（替换前拍旧版）】\n'
                + (tail_state['proj_ns_norm'] or '（已清空项目北极星）')
            )
        if tail_state['last_u_changed'] and tail_state['delta_u']:
            tail_chunks.append(f"【本轮新增拍板/补充（追加至 {tail_state['last_u_lbl']}）】\n{tail_state['delta_u']}")
        tail_txt = '\n\n'.join(tail_chunks)
        staged.last_full_tail_turn_id = cur_turn_id
    else:
        tail_txt = (
            f'【尾锚沿用】本轮（{cur_u_num}，共 {len(user_messages)} 条用户原话）'
            '完整双重北极星与原话已在当前会话前拍锚定，无新增用户发言。'
        )
        staged.last_full_tail_turn_id = cur_turn_id
    staged.last_project_ns_hash = tail_state['proj_ns_hash']
    staged.last_tail_user_sig = tail_state['last_u_sig']
    staged.last_tail_user_text = tail_state['last_u_txt']
    return tail_txt


def compile_beat(
    mode: str,
    events: Sequence[SurgeEvent],
    env: EnvContext,
    user_messages: Sequence[UserMessage],
    project_north_star: str,
    cursor: TrackCursor,
    rotate: bool,
    cur_turn_id: str,
    cur_u_num: str,
    active_opinions: Sequence[dict] | None = None,
    secondlook_north_star: str | None = None,
    start_label: str = 'U072',
    *,
    rejected_directions: Sequence[str] | None = None,
    recent_discussions: Sequence[dict] | None = None,
    editor_text: str | None = None,
    subagent_summary: str = '',
    runtime_tail: str = '',
    force_emit: bool = False,
    allow_empty_delta: bool = False,
) -> tuple[CompiledPacket, TrackCursor]:
    """Compile one realtime/handin/draft/consult beat (Layers 2-4) using native surge stream + C1 tail-anchor cadence.

    Returns (CompiledPacket, staged_cursor). Caller MUST call `cursor.commit(staged_cursor)`
    ONLY after channel send succeeds.
    """
    staged = cursor.clone()
    sections_dict: dict[str, int] = {}
    parts: list[str] = []

    if mode == 'polish':
        draft_clean = (editor_text or '').strip()
        empty_rhythm = _compute_rhythm([], cur_u_num)
        if not draft_clean:
            staged.last_turn_id = cur_turn_id
            return CompiledPacket(
                mode='polish', u_num=cur_u_num, turn_id=cur_turn_id,
                rotate=rotate, need_full_tail=False, env_included=False,
                events_in_packet=0, folded_lines=0, text='',
                surge_chars=0, tail_chars=0, total_chars=0,
                rhythm=empty_rhythm, sections={},
            ), staged
        proj_clean = (project_north_star or '').strip()
        if proj_clean:
            proj_txt = f'【项目北极星】\n{proj_clean}'
            parts.append(proj_txt)
            sections_dict['project_north_star'] = len(proj_txt)
        if user_messages:
            u_clean = _trim_polish_text(
                (user_messages[-1].text or '').strip(),
                max_chars=2400, head_chars=1600, tail_chars=600,
            )
            if u_clean:
                u_txt = f'【上一轮用户输入】\n{u_clean}'
                parts.append(u_txt)
                sections_dict['last_user'] = len(u_txt)
        last_ai_txt = ''
        for ev in reversed(events):
            if ev.kind in ('交卷', '回复') and (ev.title or '').strip():
                last_ai_txt = _trim_polish_text(
                    ev.title.strip(),
                    max_chars=3000, head_chars=1800, tail_chars=1000,
                )
                break
        if last_ai_txt:
            ai_txt = f'【上一轮主AI回复】\n{last_ai_txt}'
            parts.append(ai_txt)
            sections_dict['last_ai'] = len(ai_txt)
        draft_txt = f'【用户当前输入框完整原稿】\n{draft_clean}'
        parts.append(draft_txt)
        sections_dict['draft'] = len(draft_txt)
        full_text = '\n\n'.join(parts)
        staged.last_turn_id = cur_turn_id
        return CompiledPacket(
            mode='polish', u_num=cur_u_num, turn_id=cur_turn_id,
            rotate=rotate, need_full_tail=False, env_included=False,
            events_in_packet=1 if last_ai_txt else 0, folded_lines=0,
            text=full_text, surge_chars=0, tail_chars=0,
            total_chars=len(full_text), rhythm=empty_rhythm,
            sections=sections_dict,
        ), staged

    turn_events = [ev for ev in events if ev.u_num == cur_u_num] if cur_u_num else list(events)
    if rotate or staged.last_seq <= 0:
        surge_evs = list(turn_events)
    else:
        completed_emit: list[SurgeEvent] = []
        if staged.pending_keys:
            for ev in events:
                if ev.seq <= staged.last_seq and ev.stable_key and (ev.stable_key in staged.pending_keys) and not ev.pending:
                    if ev.kind == '摸底' and not ev.is_error and not ev.detail:
                        continue
                    completed_emit.append(
                        replace(ev, title=f'[结果返回] {ev.title}', is_readonly=False)
                    )
        surge_evs = completed_emit + [ev for ev in events if ev.seq > staged.last_seq]

    tail_state = compute_tail_state(staged, user_messages, project_north_star, cur_turn_id, rotate)
    need_full_tail = tail_state['need_full_tail']
    ns_changed = tail_state['ns_changed']
    last_u_changed = tail_state['last_u_changed']

    draft_evs = [ev for ev in surge_evs if ev.kind in _DRAFT_IDEA_KINDS] if mode == 'draft' else surge_evs
    has_draft_text = bool(mode == 'draft' and force_emit and (editor_text or '').strip())
    has_disc = bool(recent_discussions)
    has_subagent = bool((subagent_summary or '').strip()) if mode != 'draft' else False
    has_runtime_tail = bool((runtime_tail or '').strip()) if mode != 'draft' else False
    tail_changed = need_full_tail or ns_changed or last_u_changed or bool(tail_state.get('new_ums'))
    effective_surge_evs = draft_evs if mode == 'draft' else surge_evs
    if allow_empty_delta and not rotate and not effective_surge_evs and not tail_changed and not force_emit and not has_draft_text and not has_disc and not has_subagent and not has_runtime_tail:
        empty_rhythm = _compute_rhythm(turn_events, cur_u_num)
        empty_pkt = CompiledPacket(
            mode=mode,
            u_num=cur_u_num,
            turn_id=cur_turn_id,
            rotate=rotate,
            need_full_tail=False,
            env_included=False,
            events_in_packet=0,
            folded_lines=0,
            text='',
            surge_chars=0,
            tail_chars=0,
            total_chars=0,
            rhythm=empty_rhythm,
            sections={},
        )
        return empty_pkt, staged

    env_hash = env.digest_hash()
    env_included = rotate or (env_hash != staged.last_env_hash)
    if env_included:
        env_txt = env.render()
        parts.append(env_txt)
        sections_dict['env'] = len(env_txt)
        staged.last_env_hash = env_hash

    if rejected_directions:
        rej_lines = ['【用户已拒绝方向（勿重复提）】']
        for rj in rejected_directions:
            rs = ' '.join(str(rj or '').split())
            if rs:
                rej_lines.append(f'- {rs}')
        if len(rej_lines) > 1:
            rej_txt = '\n'.join(rej_lines)
            parts.append(rej_txt)
            sections_dict['rejected'] = len(rej_txt)

    rt_timeline_entries: list[tuple[int | None, str]] = []
    if active_opinions:
        denies_by_target: dict[str, list[dict]] = {}
        cards: list[dict] = []
        for op in active_opinions:
            if op.get('kind') == 'deny':
                ref = str(op.get('ref_id') or '')
                if ref:
                    denies_by_target.setdefault(ref, []).append(op)
            else:
                cards.append(op)

        if cards and mode == 'draft':
            kept_dr_lines: list[str] = []
            for op in cards:
                oid = str(op.get('opinion_id') or '')
                src_track = nudge_hook.norm_source_track(op.get('source_track'))
                origin = str(op.get('origin') or '')
                # Strict isolation wall: draft (idea partner) NEVER sees realtime/handin internal cards.
                if src_track != 'draft' and origin != 'draft':
                    continue
                if str(op.get('audience') or 'user') == 'ai':
                    continue
                denies_for = denies_by_target.get(oid, ())
                if any(nudge_hook.norm_source_track(d.get('source_track')) == 'draft' for d in denies_for):
                    continue
                op_turn = str(op.get('turn_id') or '')
                if cur_turn_id and op_turn and op_turn != cur_turn_id:
                    continue
                op_line, _phase = _format_opinion_line(op, denies_by_target)
                kept_dr_lines.append(op_line)
            if kept_dr_lines:
                op_txt = '【本轮思路建议（你在屏的卡片）】\n' + '\n'.join(kept_dr_lines) + '\n\n' + SEC_5_5.strip()
                parts.append(op_txt)
                sections_dict['opinions'] = len(op_txt)
        elif cards and mode == 'handin':
            kept_hi_lines: list[str] = []
            for op in cards:
                oid = str(op.get('opinion_id') or '')
                src_track = nudge_hook.norm_source_track(op.get('source_track'))
                denies_for = denies_by_target.get(oid, ())
                if src_track == 'realtime':
                    op_line, _phase = _format_opinion_line(op, denies_by_target)
                    raw_updated = float(op.get('updated_at') or 0.0)
                    rt_ms = int(raw_updated * 1000) if raw_updated > 0 else None
                    is_self_retracted = any(
                        nudge_hook.norm_source_track(d.get('source_track')) == 'realtime'
                        for d in denies_for
                    )
                    entry = f'{_format_rt_ts_hhmmss(rt_ms)} [实时轨纠正] {op_line[2:]}'
                    if not is_self_retracted:
                        body_full = str(op.get('body') or '').strip()
                        if body_full:
                            indented = '\n'.join('  ' + bl for bl in body_full.splitlines())
                            entry += f'\n  【实时轨一手依据原文】\n{indented}'
                    rt_timeline_entries.append((rt_ms, entry))
                elif src_track == 'handin':
                    is_self_retracted = any(
                        nudge_hook.norm_source_track(d.get('source_track')) == 'handin'
                        for d in denies_for
                    )
                    if is_self_retracted:
                        continue
                    op_turn = str(op.get('turn_id') or '')
                    if cur_turn_id and op_turn and op_turn != cur_turn_id:
                        continue
                    op_line, _phase = _format_opinion_line(op, denies_by_target)
                    kept_hi_lines.append(op_line)
            if kept_hi_lines:
                op_txt = '【本轮交卷轨提醒】\n' + '\n'.join(kept_hi_lines)
                parts.append(op_txt)
                sections_dict['opinions'] = len(op_txt)
        elif cards:
            op_lines = ['【在屏提醒】']
            has_delivered_nudge = False
            for op in cards:
                op_line, phase = _format_opinion_line(op, denies_by_target)
                if phase in ('sent', 'received', 'checking'):
                    has_delivered_nudge = True
                op_lines.append(op_line)
            if has_delivered_nudge:
                op_lines.append(
                    '（标注为 sent/received/checking 的轻拍已送达主 AI；核查其后续行动时，'
                    '请以主 AI 实际改盘、命令输出或最终交付为准，判断它是否真正改道，'
                    '切勿仅凭口头回应或局部小修就误判已解决。）'
                )
            op_lines.append('')
            op_lines.append(SEC_5_5.strip())
            op_txt = '\n'.join(op_lines)
            parts.append(op_txt)
            sections_dict['opinions'] = len(op_txt)

    if has_disc:
        disc_lines = ['【用户与另想近期讨论】']
        for d_item in recent_discussions or ():
            if not isinstance(d_item, dict):
                continue
            role = '用户' if d_item.get('role') == 'user' else '另想'
            raw_disc = str(d_item.get('content') or '').strip()
            if raw_disc:
                disc_lines.append(f'- {role}: {raw_disc}')
        if len(disc_lines) > 1:
            disc_txt = '\n'.join(disc_lines)
            parts.append(disc_txt)
            sections_dict['discussions'] = len(disc_txt)

    if has_subagent and mode != 'draft':
        sa_txt = str(subagent_summary).strip()
        parts.append(sa_txt)
        sections_dict['subagents'] = len(sa_txt)

    if mode == 'draft':
        prefix_lines = []
        if rotate:
            prev_finals = [ev for ev in events if ev.u_num != cur_u_num and ev.kind in ('交卷', '回复')]
            if prev_finals:
                pf = prev_finals[-1]
                prefix_lines.append(f'（前轮 {pf.u_num} 收尾摘录：{pf.title}）')
            header = f'【本轮对话与主AI思考脉络 · {cur_u_num}（轮转全量）】'
        else:
            header = f'【本轮对话与主AI思考脉络 · {cur_u_num}（增量 +{len(draft_evs)} 条）】'
        folded = []
        for ev in draft_evs:
            rendered_lines = fold_readonly_events([ev])
            if rendered_lines:
                blk = '\n'.join(rendered_lines)
                if ev.kind == '想':
                    blk = blk.replace('[想 ', '[主AI思考 ', 1)
                folded.append(blk)
        surge_lines = [header] + prefix_lines + (folded if folded else ['（本拍无新增对话或思考）'])
    elif mode == 'handin':
        raw_folded = _render_surge_by_turn(surge_evs, show_turn_dividers=not rotate)
        prefix_lines: list[str] = []
        if rotate:
            prev_finals = [ev for ev in events if ev.u_num != cur_u_num and ev.kind in ('交卷', '回复')]
            if prev_finals:
                pf = prev_finals[-1]
                prefix_lines.append(f'（前轮 {pf.u_num} 收尾摘录：{pf.title}）')
            header = f'【本轮时间轴（主AI思考、表达与实时轨纠正） · {cur_u_num}（轮转全量）】'
            raw_header = f'【原生时间涌动链 · {cur_u_num}（轮转全量）】'
        else:
            header = f'【本轮时间轴（主AI思考、表达与实时轨纠正） · {cur_u_num}（增量 +{len(surge_evs)} 条）】'
            raw_header = f'【原生时间涌动链 · {cur_u_num}（增量 +{len(surge_evs)} 条）】'
        dropped_exec = 0
        timeline_items: list[tuple[int, int, str]] = []
        tie = 0
        last_ev_ms = 0
        for ev in surge_evs:
            ev_ms = int(ev.ts_ms) if ev.ts_ms is not None else (last_ev_ms + 1)
            if ev_ms > last_ev_ms:
                last_ev_ms = ev_ms
            if ev.kind in _HANDIN_EXPLICIT_PATH_KINDS:
                rendered_lines = fold_readonly_events([ev])
                if rendered_lines:
                    blk = '\n'.join(rendered_lines)
                    if ev.kind == '想':
                        blk = blk.replace('[想 ', '[脑内考虑(未必落定) ', 1)
                    timeline_items.append((ev_ms, tie, blk))
            else:
                img_tags = _IMG_TAG_RE.findall(f'{ev.title or ""}\n{ev.detail or ""}')
                if img_tags:
                    timeline_items.append((ev_ms, tie, f'{ev.ts} [附图引用] {" ".join(img_tags)}'))
                dropped_exec += 1
            tie += 1
        for rt_ms, rt_entry in rt_timeline_entries:
            sort_ms = rt_ms if rt_ms is not None else (last_ev_ms + 1)
            timeline_items.append((sort_ms, tie, rt_entry))
            tie += 1
        timeline_items.sort(key=lambda x: (x[0], x[1]))
        folded = [t[2] for t in timeline_items]
        surge_lines = [header] + prefix_lines + (folded if folded else ['（本拍无新增事件）'])
        if dropped_exec > 0:
            raw_text = '\n'.join([raw_header, *prefix_lines, *raw_folded])
            spill_dir = default_spill_dir()
            spill_dir.mkdir(parents=True, exist_ok=True)
            spill_path = spill_dir / f'handin_surge_{_short_sha(raw_text)[:12]}.txt'
            if not spill_path.is_file():
                spill_path.write_text(raw_text, encoding='utf-8')
            surge_lines.append(
                f'（已移除全部 {dropped_exec} 步底层执行步骤；'
                f'如需核对具体源码、命令输出或原始过程，完整本轮记录在：{spill_path}，可按需用 read_text_file 或代码工具查证。）'
            )
    else:
        if rotate:
            prev_finals = [ev for ev in events if ev.u_num != cur_u_num and ev.kind in ('交卷', '回复')]
            prefix_lines = []
            if prev_finals:
                pf = prev_finals[-1]
                prefix_lines.append(f'（前轮 {pf.u_num} 收尾摘录：{pf.title}）')
            header = f'【原生时间涌动链 · {cur_u_num}（轮转全量）】'
            folded = _render_surge_by_turn(surge_evs, show_turn_dividers=False)
            surge_lines = [header] + prefix_lines + (folded if folded else ['（本轮暂无新增事件）'])
        else:
            header = f'【原生时间涌动链 · {cur_u_num}（增量 +{len(surge_evs)} 条）】'
            folded = _render_surge_by_turn(surge_evs, show_turn_dividers=True)
            surge_lines = [header] + (folded if folded else ['（本拍无新增事件）'])

    surge_txt = '\n'.join(surge_lines)
    parts.append(surge_txt)
    sections_dict['surge'] = len(surge_txt)

    if events:
        max_seq = max(ev.seq for ev in events)
        if max_seq > staged.last_seq:
            staged.last_seq = max_seq
    staged.pending_keys = {ev.stable_key for ev in events if ev.pending and ev.stable_key}
    staged.last_turn_id = cur_turn_id

    tail_txt = render_tail_anchor(
        staged,
        tail_state,
        user_messages=user_messages,
        project_north_star=project_north_star,
        cur_turn_id=cur_turn_id,
        cur_u_num=cur_u_num,
        start_label=start_label,
        secondlook_north_star=(
            secondlook_north_star if secondlook_north_star is not None else get_secondlook_north_star(mode)
        ),
    )

    rhythm = _compute_rhythm(turn_events, cur_u_num)
    if mode not in ('handin', 'draft'):
        rhythm_txt = rhythm.render()
        parts.append(rhythm_txt)
        sections_dict['rhythm'] = len(rhythm_txt)

    if has_draft_text:
        draft_txt = f'【用户当前输入框草稿】\n{(editor_text or "").strip()}'
        parts.append(draft_txt)
        sections_dict['draft'] = len(draft_txt)

    if has_runtime_tail:
        rt_txt = runtime_tail.strip()
        parts.append(rt_txt)
        sections_dict['runtime_tail'] = len(rt_txt)

    # Layer 4 dual north star + verbatim user messages ALWAYS stays at the very end
    parts.append(tail_txt)
    sections_dict['tail'] = len(tail_txt)

    full_text = '\n\n'.join(parts)
    surge_chars = sections_dict.get('surge', 0) + sections_dict.get('rhythm', 0)
    tail_chars = sections_dict.get('tail', 0)

    pkt = CompiledPacket(
        mode=mode,
        u_num=cur_u_num,
        turn_id=cur_turn_id,
        rotate=rotate,
        need_full_tail=need_full_tail,
        env_included=env_included,
        events_in_packet=len(effective_surge_evs),
        folded_lines=len(folded),
        text=full_text,
        surge_chars=surge_chars,
        tail_chars=tail_chars,
        total_chars=len(full_text),
        rhythm=rhythm,
        sections=sections_dict,
    )
    return pkt, staged
