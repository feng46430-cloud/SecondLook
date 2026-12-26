"""Four-layer Native Surge Context Compiler with C1 per-turn-per-track tail anchor cadence.

Zero external sandbox dependencies: imports self-contained contracts and SecondLook north star
from `surge_prompts`.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
from typing import Sequence

from surge_models import (
    ChannelPayload,
    CompiledPacket,
    EnvContext,
    RhythmStats,
    SurgeEvent,
    TrackCursor,
    _one_line,
    compact_long_user_paste,
    fold_readonly_events,
)
from surge_prompts import (
    CONSULT_CONTRACT,
    DRAFT_CONTRACT,
    HANDIN_CONTRACT,
    HANDIN_CONTRACT_WITH_PULL,
    MAIN_AI_NUDGE_GUIDE,
    REALTIME_CONTRACT,
    REALTIME_CONTRACT_WITH_PULL,
    SEC_5_5,
    SECONDLOOK_NORTH_STAR,
)


def _short_sha(text: str) -> str:
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()[:16]


def get_contract(mode: str, allow_pull: bool = False) -> str:
    """Return fixed Layer-1 contract for realtime/handin/draft/consult track."""
    if mode == 'handin':
        return HANDIN_CONTRACT_WITH_PULL if allow_pull else HANDIN_CONTRACT
    if mode == 'draft':
        return DRAFT_CONTRACT
    if mode == 'consult':
        return CONSULT_CONTRACT
    return REALTIME_CONTRACT_WITH_PULL if allow_pull else REALTIME_CONTRACT


def build_full_tail_anchor(
    user_messages: Sequence[tuple[str, ...]],
    project_north_star: str,
    secondlook_north_star: str | None = None,
    start_label: str = 'U072',
    handle_by_u_num: dict[str, str] | None = None,
    externalized_handles: list[str] | None = None,
) -> str:
    """Full Layer-4 dual north star + incrementally accumulated verbatim user messages.

    Automatically externalizes very long pasted user text (>1,200 chars) into head + pull-handle + tail
    while leaving normal messages untouched word-for-word.
    """
    sl_ns = (secondlook_north_star if secondlook_north_star is not None else SECONDLOOK_NORTH_STAR).strip()
    proj_ns = (project_north_star or '（未配置项目北极星）').strip()
    first_label = user_messages[0][0] if user_messages else start_label
    last_label = user_messages[-1][0] if user_messages else start_label
    hmap = handle_by_u_num or {}
    lines = [
        '【另想自己的北极星】',
        sl_ns,
        '',
        '【项目北极星】',
        proj_ns,
        '',
        f'【截至本轮全部用户原话（含引用还原与拍板选择，共 {len(user_messages)} 条，{first_label}~{last_label}）】',
    ]
    for item in user_messages:
        u_lbl = item[0]
        text = item[1]
        handle = item[2] if len(item) >= 3 and item[2] else hmap.get(u_lbl, '')
        compacted, was_ext = compact_long_user_paste(text, handle)
        if was_ext and handle and externalized_handles is not None and handle not in externalized_handles:
            externalized_handles.append(handle)
        lines.append(f'[{u_lbl}] {compacted}')
    return '\n'.join(lines)


def _compute_rhythm(turn_events: Sequence[SurgeEvent], u_num: str, pull_handles: list[str]) -> RhythmStats:
    tool_kinds = {'摸底', '改盘', '命令', 'MCP', '搜索', '看图', '生图'}
    tool_steps = 0
    edit_steps = 0
    consec_err = 0
    stop_hook_count = 0
    compaction_count = 0
    last_nudge_idx: int | None = None

    for idx, ev in enumerate(turn_events):
        if ev.kind in tool_kinds:
            tool_steps += 1
            if ev.kind == '改盘':
                edit_steps += 1
            if ev.is_error or (ev.exit_code is not None and ev.exit_code != 0):
                consec_err += 1
            else:
                consec_err = 0
        elif ev.kind == '后台结果':
            if ev.is_error or (ev.exit_code is not None and ev.exit_code != 0):
                consec_err += 1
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
        stop_hook_count=stop_hook_count,
        last_nudge_steps_ago=steps_ago,
        compaction_count=compaction_count,
        pull_handles=pull_handles,
    )


def _collect_pull_handles(events: Sequence[SurgeEvent]) -> list[str]:
    """Collect all useful handles including truncated/folded plans, thinking, edits, commands, replies."""
    out: list[str] = []
    seen: set[str] = set()
    high_pri_kinds = {'拍板', '拍板选择', '改盘', '后台结果', '协作回信', '协作', '切换'}
    other_kinds = {'命令', 'MCP', '交卷', '回复', '想'}

    def _add(ref: str) -> None:
        if ref and ref not in seen:
            seen.add(ref)
            out.append(ref)

    for ev in events:
        if ev.truncated or ev.kind in high_pri_kinds or ev.high_risk or ev.is_error or (ev.exit_code is not None and ev.exit_code != 0):
            _add(ev.pull_ref)
    for ev in events:
        if ev.kind in other_kinds:
            _add(ev.pull_ref)
    return out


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
    user_messages: Sequence[tuple[str, str]],
    project_north_star: str,
    cur_turn_id: str,
    rotate: bool,
) -> dict:
    """Compute C1 tail-anchor decision and incremental delta against staged cursor."""
    proj_ns_norm = (project_north_star or '').strip()
    proj_ns_hash = _short_sha(proj_ns_norm)
    last_u_lbl, last_u_txt = (user_messages[-1][0], str(user_messages[-1][1]).strip()) if user_messages else ('', '')
    last_u_sig = _short_sha(last_u_txt)
    need_full_tail = (
        rotate
        or (len(user_messages) != staged.last_full_tail_u_count)
        or (cur_turn_id != staged.last_full_tail_turn_id)
    )
    ns_changed = (not need_full_tail) and (staged.last_project_ns_hash != '') and (proj_ns_hash != staged.last_project_ns_hash)
    prev_u_txt = staged.last_tail_user_text
    if (not need_full_tail) and (staged.last_tail_user_sig != '') and (last_u_sig != staged.last_tail_user_sig):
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
        'ns_changed': ns_changed,
        'delta_u': delta_u,
        'last_u_changed': last_u_changed,
    }


def render_tail_anchor(
    staged: TrackCursor,
    tail_state: dict,
    *,
    user_messages: Sequence[tuple[str, str]],
    project_north_star: str,
    cur_turn_id: str,
    cur_u_num: str,
    start_label: str,
    secondlook_north_star: str | None = None,
    handle_by_u_num: dict[str, str] | None = None,
    externalized_handles: list[str] | None = None,
) -> str:
    """Render full or reuse/delta C1 tail anchor and advance staged tail fields."""
    if tail_state['need_full_tail']:
        tail_txt = build_full_tail_anchor(
            user_messages=user_messages,
            project_north_star=project_north_star,
            secondlook_north_star=secondlook_north_star,
            start_label=start_label,
            handle_by_u_num=handle_by_u_num,
            externalized_handles=externalized_handles,
        )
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
    else:
        tail_txt = (
            f'【尾锚沿用】本轮（{cur_u_num}，共 {len(user_messages)} 条用户原话）'
            '完整双重北极星与原话已在当前会话前拍锚定，无新增用户发言。'
        )
    staged.last_project_ns_hash = tail_state['proj_ns_hash']
    staged.last_tail_user_sig = tail_state['last_u_sig']
    staged.last_tail_user_text = tail_state['last_u_txt']
    return tail_txt


def compile_beat(
    mode: str,
    events: Sequence[SurgeEvent],
    env: EnvContext,
    user_messages: Sequence[tuple[str, str]],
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

    turn_events = [ev for ev in events if ev.u_num == cur_u_num] if cur_u_num else list(events)
    if rotate:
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

    has_draft_text = bool(mode == 'draft' and (editor_text or '').strip())
    has_disc = bool(recent_discussions)
    has_subagent = bool((subagent_summary or '').strip())
    tail_changed = need_full_tail or ns_changed or last_u_changed
    if allow_empty_delta and not rotate and not surge_evs and not tail_changed and not force_emit and not has_draft_text and not has_disc and not has_subagent:
        empty_rhythm = _compute_rhythm(turn_events, cur_u_num, [])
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
            pull_handles=[],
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
            rs = _one_line(str(rj or ''), 140)
            if rs:
                rej_lines.append(f'- {rs}')
        if len(rej_lines) > 1:
            rej_txt = '\n'.join(rej_lines)
            parts.append(rej_txt)
            sections_dict['rejected'] = len(rej_txt)

    if active_opinions:
        op_lines = ['【在屏提醒】']
        has_delivered_ai = False
        for op in active_opinions:
            aud = str(op.get('audience') or '')
            ns = op.get('nudge_status')
            phase = str(ns.get('phase') or '') if isinstance(ns, dict) else ''
            meta_parts = [aud, str(op.get('priority') or ''), str(op.get('stance') or '')]
            if phase:
                meta_parts.append(f'投递:{phase}')
                if aud == 'ai' and phase in ('sent', 'received', 'checking'):
                    has_delivered_ai = True
            elif aud == 'ai':
                meta_parts.append('投递:pending')
            op_lines.append(
                f"- {op.get('opinion_id', '')} ({'/'.join(meta_parts[:3])}"
                f"{' | ' + meta_parts[3] if len(meta_parts) > 3 else ''}): "
                f"{_one_line(str(op.get('summary') or ''), 120)}"
            )
        if has_delivered_ai:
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
            content = _one_line(str(d_item.get('content') or ''), 220)
            if content:
                disc_lines.append(f'- {role}: {content}')
        if len(disc_lines) > 1:
            disc_txt = '\n'.join(disc_lines)
            parts.append(disc_txt)
            sections_dict['discussions'] = len(disc_txt)

    if has_subagent:
        sa_txt = str(subagent_summary).strip()
        parts.append(sa_txt)
        sections_dict['subagents'] = len(sa_txt)

    if rotate:
        prev_finals = [ev for ev in events if ev.u_num != cur_u_num and ev.kind in ('交卷', '回复')]
        prefix_lines: list[str] = []
        if prev_finals:
            pf = prev_finals[-1]
            prefix_lines.append(f'（前轮 {pf.u_num} 收尾摘录：{_one_line(pf.title, 140)}）')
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

    pull_handles = _collect_pull_handles(surge_evs if not rotate else turn_events)
    user_handle_map = {ev.u_num: ev.pull_ref for ev in events if ev.kind == '用户' and ev.pull_ref}
    externalized_handles: list[str] = []

    tail_txt = render_tail_anchor(
        staged,
        tail_state,
        user_messages=user_messages,
        project_north_star=project_north_star,
        cur_turn_id=cur_turn_id,
        cur_u_num=cur_u_num,
        start_label=start_label,
        secondlook_north_star=secondlook_north_star,
        handle_by_u_num=user_handle_map,
        externalized_handles=externalized_handles,
    )

    for eh in externalized_handles:
        if eh not in pull_handles:
            pull_handles.append(eh)
    rhythm = _compute_rhythm(turn_events, cur_u_num, pull_handles)
    rhythm_txt = rhythm.render()
    parts.append(rhythm_txt)
    sections_dict['rhythm'] = len(rhythm_txt)

    if has_draft_text:
        draft_txt = f'【用户当前输入框草稿】\n{(editor_text or "").strip()}'
        parts.append(draft_txt)
        sections_dict['draft'] = len(draft_txt)

    if (runtime_tail or '').strip():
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
        events_in_packet=len(surge_evs),
        folded_lines=len(folded),
        text=full_text,
        surge_chars=surge_chars,
        tail_chars=tail_chars,
        total_chars=len(full_text),
        rhythm=rhythm,
        pull_handles=pull_handles,
        sections=sections_dict,
    )
    return pkt, staged


def build_channel_payload(
    mode: str,
    pkt: CompiledPacket,
    allow_pull: bool = False,
) -> ChannelPayload:
    """Assemble final strongly-typed channel payload for AgyChannel / CodexChannel."""
    contract = get_contract(mode, allow_pull=allow_pull)
    if mode == 'realtime' and pkt.rotate:
        text_in = f'{contract}\n\n{pkt.text}'
        contract_chars = len(contract) + 2
        base_instructions = ''
    elif mode == 'handin':
        text_in = pkt.text
        contract_chars = 0
        base_instructions = contract if pkt.rotate else ''
    else:
        text_in = pkt.text
        contract_chars = 0
        base_instructions = ''

    return ChannelPayload(
        mode=mode,
        text_in=text_in,
        base_instructions=base_instructions,
        contract_inline_chars=contract_chars,
        total_input_chars=len(text_in),
        has_inline_contract=(contract_chars > 0),
        packet=pkt,
    )


def compile_full_turn_input(
    mode: str,
    events: Sequence[SurgeEvent],
    env: EnvContext,
    user_messages: Sequence[tuple[str, str]],
    project_north_star: str,
    cursor: TrackCursor,
    rotate: bool,
    cur_turn_id: str,
    cur_u_num: str,
    active_opinions: Sequence[dict] | None = None,
    allow_pull: bool = False,
    start_label: str = 'U072',
) -> tuple[ChannelPayload, TrackCursor]:
    """One-shot helper compiling all 4 layers (contract + env + surge + rhythm + C1 tail)."""
    pkt, staged = compile_beat(
        mode=mode,
        events=events,
        env=env,
        user_messages=user_messages,
        project_north_star=project_north_star,
        cursor=cursor,
        rotate=rotate,
        cur_turn_id=cur_turn_id,
        cur_u_num=cur_u_num,
        active_opinions=active_opinions,
        start_label=start_label,
    )
    payload = build_channel_payload(mode, pkt, allow_pull=allow_pull)
    return payload, staged
