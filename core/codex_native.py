"""Codex official native SQLite adapter (strictly read-only `?mode=ro`) + clean lossless Pull handle reader."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Sequence

from surge_models import (
    EnvContext,
    NativeSnapshot,
    SurgeEvent,
    UserMessage,
    classify_command,
    extract_code_anchors,
    extract_key_result_line,
    format_image_ref,
    has_inner_error,
    make_turn_anchor_fp,
    register_image_ref,
    relpath_clean,
    render_user_message,
    spill_long_content,
    strip_win_extended_prefix,
)


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    con = sqlite3.connect(f'{db_path.as_uri()}?mode=ro', uri=True, timeout=3.0)
    con.execute('PRAGMA busy_timeout = 3000')
    return con


def _ms_to_hhmmss(ms: int | float | None) -> str:
    if ms is None:
        return '--:--:--'
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).astimezone()
        return dt.strftime('%H:%M:%S')
    except (ValueError, OSError, OverflowError):
        return '--:--:--'


def _safe_json(text: Any, *, ctx: str = '') -> dict[str, Any]:
    if not text:
        return {}
    if isinstance(text, dict):
        return text
    try:
        obj = json.loads(str(text))
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError) as exc:
        print(f'[codex_native] invalid JSON ({ctx}): {exc}', file=sys.stderr)
        return {}


def _as_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    return [val] if val else []


def _extract_codex_user_segments(obj: dict[str, Any], cwd_roots: tuple[str, ...] = ()) -> tuple[tuple[str, str], ...]:
    segments: list[tuple[str, str]] = []
    text_buf: list[str] = []
    for c in (obj.get('content') or []):
        if isinstance(c, dict):
            ctype = str(c.get('type') or '')
            if ctype == 'text' and c.get('text'):
                text_buf.append(str(c['text']).strip())
            elif ctype in ('image', 'localImage'):
                if text_buf:
                    merged = '\n'.join(text_buf).strip()
                    if merged:
                        segments.append(('text', merged))
                    text_buf.clear()
                raw_ref = str(c.get('path') or c.get('url') or c.get('image_url') or '').strip()
                segments.append(('media', format_image_ref(raw_ref, cwd_roots=cwd_roots)))
        elif isinstance(c, str) and c.strip():
            text_buf.append(c.strip())
    if text_buf:
        merged = '\n'.join(text_buf).strip()
        if merged:
            segments.append(('text', merged))
    return tuple(segments)


def _codex_user_anchor(turn_id: str, item_id: Any, created_ms: Any, start_ms: Any, segments: tuple[tuple[str, str], ...]) -> tuple[str, str]:
    raw_ms = created_ms if created_ms is not None else start_ms
    ts_str = str(int(raw_ms)) if isinstance(raw_ms, (int, float)) else ''
    raw_text = '\n'.join(v for _k, v in segments if v).strip()
    return (str(turn_id or ''), make_turn_anchor_fp(f'item#{item_id}', ts_str, raw_text))


class CodexNativeSource:
    """Strictly read-only reader over `~/.codex/` native SQLite databases."""

    def __init__(self, codex_dir: str | Path | None = None) -> None:
        self.codex_dir = Path(codex_dir) if codex_dir else (Path.home() / '.codex')
        self.thread_history_db = self.codex_dir / 'thread_history_1.sqlite'
        self.state_db = self.codex_dir / 'state_5.sqlite'
        self.memories_db = self.codex_dir / 'memories_1.sqlite'
        self.goals_db = self.codex_dir / 'goals_1.sqlite'
        self.queue_db = self.codex_dir / 'queue_1.sqlite'

    def has_thread(self, thread_id: str) -> bool:
        """Read-only probe checking whether thread_id exists in thread_history_1.sqlite."""
        if not thread_id:
            return False
        con = _open_ro(self.thread_history_db)
        if con is None:
            return False
        with closing(con):
            row = con.execute(
                'SELECT 1 FROM thread_items WHERE thread_id=? LIMIT 1',
                (str(thread_id),),
            ).fetchone()
            return row is not None

    def list_recent_threads(self, limit: int = 10) -> list[dict[str, Any]]:
        con = _open_ro(self.thread_history_db)
        if con is None:
            return []
        with closing(con):
            rows = con.execute(
                """
                SELECT thread_id, COUNT(*) AS cnt, MAX(created_at_ms) AS last_ms
                FROM thread_items
                GROUP BY thread_id
                ORDER BY last_ms DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out = []
            for tid, cnt, last_ms in rows:
                types = dict(
                    con.execute(
                        "SELECT item_type, COUNT(*) FROM thread_items WHERE thread_id=? GROUP BY item_type",
                        (tid,),
                    ).fetchall()
                )
                out.append({'thread_id': tid, 'item_count': cnt, 'last_ms': last_ms, 'item_types': types})
            return out

    def find_thread_with_items(self, required_types: tuple[str, ...]) -> str | None:
        con = _open_ro(self.thread_history_db)
        if con is None:
            return None
        with closing(con):
            placeholders = ','.join('?' for _ in required_types)
            sql = f"""
                SELECT thread_id
                FROM thread_items
                WHERE item_type IN ({placeholders})
                GROUP BY thread_id
                HAVING COUNT(DISTINCT item_type) = ?
                ORDER BY MAX(created_at_ms) DESC
                LIMIT 1
            """
            row = con.execute(sql, (*required_types, len(required_types))).fetchone()
            return str(row[0]) if row else None

    def get_latest_goal(self) -> dict[str, Any] | None:
        con = _open_ro(self.goals_db)
        if con is None:
            return None
        with closing(con):
            row = con.execute(
                """
                SELECT thread_id, goal_id, objective, status, updated_at_ms
                FROM thread_goals
                ORDER BY updated_at_ms DESC
                LIMIT 1
                """
            ).fetchone()
            if not row:
                return None
            return {
                'thread_id': row[0],
                'goal_id': row[1],
                'objective': str(row[2] or ''),
                'status': str(row[3] or ''),
                'updated_at_ms': row[4],
            }

    def _load_env_and_goal(self, thread_id: str) -> tuple[EnvContext, str]:
        env = EnvContext(platform='codex', session_id=thread_id)
        project_ns = ''

        con_s = _open_ro(self.state_db)
        if con_s is not None:
            with closing(con_s):
                row = con_s.execute(
                    """
                    SELECT cwd, title, sandbox_policy, approval_mode, model
                    FROM threads WHERE id=? LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if row:
                    env.cwd = strip_win_extended_prefix(str(row[0] or ''))
                    env.title = str(row[1] or '')
                    sp_raw = str(row[2] or '')
                    sp_obj = _safe_json(sp_raw, ctx=f'sandbox_policy:{thread_id}')
                    env.sandbox_policy = str(sp_obj.get('type') or sp_raw)[:48]
                    env.approval_mode = str(row[3] or '')
                    env.model = str(row[4] or '')
                p_row = con_s.execute(
                    "SELECT parent_thread_id FROM thread_spawn_edges WHERE child_thread_id=? LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if p_row and p_row[0]:
                    env.parent_id = str(p_row[0])
                c_rows = con_s.execute(
                    "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=?",
                    (thread_id,),
                ).fetchall()
                env.children = [str(r[0]) for r in c_rows if r and r[0]]

        con_g = _open_ro(self.goals_db)
        if con_g is not None:
            with closing(con_g):
                grow = con_g.execute(
                    """
                    SELECT objective, status FROM thread_goals
                    WHERE thread_id=? ORDER BY updated_at_ms DESC LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if grow and grow[0]:
                    project_ns = str(grow[0]).strip()
                    env.goal_status = str(grow[1] or '')

        con_m = _open_ro(self.memories_db)
        if con_m is not None:
            with closing(con_m):
                mrow = con_m.execute(
                    """
                    SELECT rollout_summary FROM stage1_outputs
                    WHERE thread_id=? ORDER BY generated_at DESC LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if mrow and mrow[0]:
                    env.memory_summary = str(mrow[0]).strip()

        con_q = _open_ro(self.queue_db)
        if con_q is not None:
            with closing(con_q):
                qrows = con_q.execute(
                    "SELECT payload_json FROM queued_items WHERE thread_id=? ORDER BY queue_order ASC",
                    (thread_id,),
                ).fetchall()
                for (pj,) in qrows:
                    po = _safe_json(pj, ctx=f'queued_item:{thread_id}')
                    msg = str(po.get('text') or po.get('message') or pj or '').strip()
                    if msg:
                        env.queued_messages.append(msg)

        return env, project_ns

    def load_user_anchors(self, thread_id: str) -> tuple[tuple[str, str], ...]:
        """Lightweight read-only query returning (turn_id, anchor_fp) from thread_history_1.sqlite only."""
        if not thread_id:
            return ()
        con = _open_ro(self.thread_history_db)
        if con is None:
            return ()
        with closing(con):
            rows = con.execute(
                """
                SELECT turn_id, item_id, created_at_ms, started_at_ms, item_json
                FROM thread_items
                WHERE thread_id=? AND item_type='userMessage'
                ORDER BY rollout_ordinal ASC
                """,
                (str(thread_id),),
            ).fetchall()
        out: list[tuple[str, str]] = []
        for tid, item_id, created_ms, start_ms, item_json in rows:
            obj = _safe_json(item_json, ctx=f'{thread_id}:{item_id}')
            segs = _extract_codex_user_segments(obj)
            out.append(_codex_user_anchor(str(tid or ''), item_id, created_ms, start_ms, segs))
        return tuple(out)

    def load_thread(
        self,
        thread_id: str,
        *,
        max_turns: int | None = None,
        after_ordinal: int = -1,
    ) -> tuple[EnvContext, list[SurgeEvent], list[UserMessage], str]:
        """Load structured native surge events from SQLite with optional incremental `after_ordinal`.

        Strips base64 `$.result` from `imageGeneration` inside SQL to prevent multi-MB OOM spikes.
        """
        env, project_ns = self._load_env_and_goal(thread_id)
        con = _open_ro(self.thread_history_db)
        if con is None:
            raise FileNotFoundError(f'Missing {self.thread_history_db}')

        with closing(con):
            turn_rows = con.execute(
                """
                SELECT turn_id, status, error_json, started_at, completed_at, duration_ms
                FROM thread_turns
                WHERE thread_id=?
                ORDER BY rollout_ordinal ASC
                """,
                (thread_id,),
            ).fetchall()
            turn_map: dict[str, int] = {}
            allowed_turns: set[str] | None = None
            for idx, (tid, *_rest) in enumerate(turn_rows, start=1):
                turn_map[str(tid)] = idx
            if max_turns is not None and turn_rows:
                allowed_turns = {str(r[0]) for r in turn_rows[:max_turns]}

            item_rows = con.execute(
                """
                SELECT turn_id, item_id, rollout_ordinal, created_at_ms, item_type,
                       CASE WHEN item_type='imageGeneration' THEN json_remove(item_json, '$.result')
                            ELSE item_json END,
                       started_at_ms, completed_at_ms
                FROM thread_items
                WHERE thread_id=? AND rollout_ordinal > ?
                ORDER BY rollout_ordinal ASC
                """,
                (thread_id, after_ordinal),
            ).fetchall()

        events: list[SurgeEvent] = []
        user_messages: list[UserMessage] = []
        seq = 0
        u_idx = 0
        cur_u_num = 'Turn 1'

        def _push(ev: SurgeEvent) -> None:
            nonlocal seq
            seq += 1
            ev.seq = seq
            events.append(ev)

        cwd_roots = (env.cwd,) if env.cwd else ()

        for turn_id, item_id, _ord_val, created_ms, item_type, item_json, start_ms, end_ms in item_rows:
            tid_s = str(turn_id or '')
            if allowed_turns is not None and tid_s not in allowed_turns:
                continue
            t_no = turn_map.get(tid_s)
            u_lbl = f'Turn {t_no}' if t_no else cur_u_num
            obj = _safe_json(item_json, ctx=f'{thread_id}:{item_id}')
            raw_ms = created_ms if created_ms is not None else start_ms
            ts_ms = float(raw_ms) if isinstance(raw_ms, (int, float)) else None
            ts = _ms_to_hhmmss(raw_ms)
            handle = f'item#{item_id}'
            it = str(item_type or '')

            if it == 'userMessage':
                u_idx += 1
                cur_u_num = f'Turn {t_no or u_idx}'
                segments = _extract_codex_user_segments(obj, cwd_roots=cwd_roots)
                um = UserMessage(label=cur_u_num, parts=segments)
                user_messages.append(um)
                ev_title, was_ext = render_user_message(um)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='用户', handle=cur_u_num, turn_id=tid_s, u_num=u_lbl,
                    title=ev_title, pull_ref=handle, truncated=was_ext,
                ))
                continue

            if it == 'agentMessage':
                phase = str(obj.get('phase') or '')
                text = str(obj.get('text') or '').strip()
                if not text:
                    continue
                if phase == 'commentary':
                    disp, was_t, _ = spill_long_content(text)
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind='想', handle=handle, turn_id=tid_s, u_num=u_lbl,
                        title=disp, pull_ref=handle, truncated=was_t,
                    ))
                elif phase == 'final_answer':
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind='交卷', handle=handle, turn_id=tid_s, u_num=u_lbl,
                        title=text, pull_ref=handle,
                    ))
                else:
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind='回复', handle=handle, turn_id=tid_s, u_num=u_lbl,
                        title=text, pull_ref=handle,
                    ))
                continue

            if it == 'contextCompaction':
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='失忆', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title='Codex 官方上下文压缩（contextCompaction）',
                    high_risk=True, risk_tags=('上下文压缩',), pull_ref=handle,
                ))
                continue

            if it == 'commandExecution':
                cmd = str(obj.get('command') or '')
                cas = obj.get('commandActions') or []
                if isinstance(cas, list) and len(cas) == 1 and isinstance(cas[0], dict) and cas[0].get('command'):
                    cmd = str(cas[0]['command'])
                status_l = str(obj.get('status') or '').strip().lower()
                exit_code = obj.get('exitCode')
                if not isinstance(exit_code, int):
                    exit_code = None
                dur_ms = obj.get('durationMs')
                if not isinstance(dur_ms, int):
                    dur_ms = int(end_ms - start_ms) if (isinstance(start_ms, int) and isinstance(end_ms, int) and end_ms >= start_ms) else None
                out = str(obj.get('aggregatedOutput') or '')
                is_pending = (
                    status_l in ('inprogress', 'in_progress', 'running', 'pending')
                    or (not status_l and exit_code is None and not out and dur_ms is None)
                )
                is_ro, hr, rtags = classify_command(cmd)
                key_res = extract_key_result_line(out, exit_code=exit_code)
                inner_err = has_inner_error(key_res)
                ro = is_ro and (exit_code in (None, 0)) and (not inner_err)
                cmd_disp, was_t, _ = spill_long_content(cmd)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='命令', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=cmd_disp, detail=key_res,
                    high_risk=hr, risk_tags=rtags,
                    exit_code=exit_code, duration_ms=dur_ms,
                    is_error=(exit_code is not None and exit_code != 0) or (status_l == 'failed'),
                    is_readonly=ro, readonly_path=cmd_disp[:48] if ro else '',
                    pull_ref=handle, truncated=was_t,
                    pending=is_pending, stable_key=f'codex:{handle}',
                ))
                continue

            if it == 'fileChange':
                status_l = str(obj.get('status') or '').strip().lower()
                is_pending = status_l in ('inprogress', 'in_progress', 'running', 'pending')
                changes = obj.get('changes') or []
                summaries: list[str] = []
                all_anchors: list[str] = []
                diff_chunks: list[tuple[str, str]] = []
                tot_add = 0
                tot_rem = 0
                for ch in changes:
                    if not isinstance(ch, dict):
                        continue
                    raw_fp = str(ch.get('path') or '')
                    rp = relpath_clean(raw_fp, cwd_roots)
                    kind_obj = ch.get('kind')
                    ktype = str(kind_obj.get('type') if isinstance(kind_obj, dict) else (kind_obj or 'edit'))
                    diff = str(ch.get('diff') or '')
                    ancs, ad, rm = extract_code_anchors(diff, file_path=raw_fp)
                    tot_add += ad
                    tot_rem += rm
                    all_anchors.extend(a for a in ancs if a not in all_anchors)
                    summaries.append(f'{rp}({ktype})')
                    if diff.strip():
                        diff_chunks.append((rp, diff.strip()))
                det = f'+{tot_add}/-{tot_rem}行'
                if all_anchors:
                    det += f'，锚点: {", ".join(all_anchors)}'
                was_sp = False
                if diff_chunks:
                    body = (
                        diff_chunks[0][1]
                        if len(diff_chunks) == 1
                        else '\n'.join(f'--- {rp} ---\n{txt}' for rp, txt in diff_chunks)
                    )
                    disp, was_sp, _p = spill_long_content(
                        body, title=f'{"、".join(summaries)} {det}', threshold=2500,
                    )
                    det = f'{det}\n{disp}'
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='改盘', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title='、'.join(summaries),
                    detail=det, is_error=(status_l == 'failed'), pull_ref=handle,
                    truncated=was_sp,
                    pending=is_pending, stable_key=f'codex:{handle}',
                ))
                continue

            if it == 'mcpToolCall':
                status_l = str(obj.get('status') or '').strip().lower()
                is_pending = status_l in ('inprogress', 'in_progress', 'running', 'pending')
                srv = str(obj.get('server') or '')
                tool = str(obj.get('tool') or '')
                ro_hint = bool(obj.get('readOnlyHint'))
                dur_ms = obj.get('durationMs') if isinstance(obj.get('durationMs'), int) else None
                err = obj.get('error')
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='MCP', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'{srv}.{tool}' + (' [只读]' if ro_hint else ''),
                    detail=str(err) if err else '',
                    duration_ms=dur_ms, is_error=bool(err) or (status_l == 'failed'),
                    is_readonly=ro_hint and not err,
                    readonly_path=f'{srv}.{tool}' if ro_hint else '',
                    pull_ref=handle,
                    pending=is_pending, stable_key=f'codex:{handle}',
                ))
                continue

            if it == 'subAgentActivity':
                kind_s = str(obj.get('kind') or '')
                ap = str(obj.get('agentPath') or '')
                atid = str(obj.get('agentThreadId') or '')[:8]
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='协作', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'子代理 {ap or atid} → {kind_s}', pull_ref=handle,
                ))
                continue

            if it == 'collabAgentToolCall':
                tool = str(obj.get('tool') or '')
                pr = str(obj.get('prompt') or '').strip()
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='协作', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'collab.{tool}' + (f'：{pr}' if pr else ''), pull_ref=handle,
                ))
                continue

            if it == 'functionCallOutput':
                nm = str(obj.get('name') or '')
                out_raw = str(obj.get('output') or '')
                out_disp, was_t, _ = spill_long_content(out_raw, title=nm)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='协作回信', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'{nm}：{out_disp}', pull_ref=handle, truncated=was_t,
                ))
                continue

            if it == 'webSearch':
                q = str(obj.get('query') or '').strip()
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='搜索', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=q, is_readonly=True, readonly_path=f'search:{q[:40]}', pull_ref=handle,
                ))
                continue

            if it == 'imageView':
                raw_p = str(obj.get('path') or '')
                rp = relpath_clean(raw_p, cwd_roots)
                info = register_image_ref(raw_p) if raw_p else None
                ttl = f"{rp} → {info['path']}" if info else rp
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='看图', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=ttl, is_readonly=True, readonly_path=rp, pull_ref=handle,
                ))
                continue

            if it == 'imageGeneration':
                raw_p = str(obj.get('savedPath') or '')
                rp = relpath_clean(raw_p, cwd_roots)
                info = register_image_ref(raw_p) if raw_p else None
                ttl = f"{rp} → {info['path']}" if (info and rp) else (rp or 'imageGeneration')
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='生图', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=ttl, is_error=bool(obj.get('failure')), pull_ref=handle,
                ))
                continue

            if it == 'sleep':
                dur_ms = obj.get('durationMs') if isinstance(obj.get('durationMs'), int) else None
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='等待', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title='sleep', duration_ms=dur_ms,
                ))
                continue

            if it == 'reasoning':
                texts = [str(x) for x in (_as_list(obj.get('summary')) + _as_list(obj.get('content'))) if x]
                if texts:
                    full_t = ' '.join(texts)
                    disp, was_t, _ = spill_long_content(full_t)
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind='想', handle=handle, turn_id=tid_s, u_num=u_lbl,
                        title=disp, pull_ref=handle, truncated=was_t,
                    ))

        return env, events, user_messages, project_ns


def load_native_snapshot(
    *,
    cid: str,
    profile: str | None = None,
    fallback_profiles: Sequence[str] = (),
    cwd: str | None = None,
    model: str | None = None,
    fallback_turn_id: str = '',
    cache: dict | None = None,
    **_ignored,
) -> NativeSnapshot | None:
    """Unified dialect adapter returning a cached NativeSnapshot for a Codex thread."""
    if not cid or cid == 'unbound':
        return None
    src: CodexNativeSource | None = None
    matched_prof = ''
    seen_profs: set[str] = set()
    requested_prof = str(profile or '.codex').strip()
    for prof in (requested_prof, *(fallback_profiles or ())):
        p_name = str(prof or '').strip()
        if not p_name or p_name in seen_profs:
            continue
        seen_profs.add(p_name)
        try:
            cand_src = CodexNativeSource(Path.home() / p_name)
            if cand_src.has_thread(cid):
                src = cand_src
                matched_prof = p_name
                break
        except (OSError, sqlite3.Error) as exc:
            print(f'[codex_native] skip profile {p_name}: {exc}', file=sys.stderr)
            continue
    if src is None:
        return None
    if matched_prof and matched_prof != requested_prof:
        print(f'[codex_native] thread {cid} resolved via fallback profile {matched_prof} (requested {requested_prof})', file=sys.stderr)
    db_sig_parts: list[tuple[str, int, int]] = []
    for db_p in (src.thread_history_db, src.state_db, src.goals_db, src.queue_db, src.memories_db):
        for cand in (db_p, Path(str(db_p) + '-wal')):
            try:
                if cand.is_file():
                    st = cand.stat()
                    db_sig_parts.append((cand.name, int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                continue
    sig = (str(src.thread_history_db), cid, tuple(db_sig_parts))
    if cache is not None:
        cached = cache.get('Codex')
        if isinstance(cached, NativeSnapshot) and cached.sig == sig:
            return cached
    try:
        env, events, user_msgs, codex_goal = src.load_thread(cid)
    except Exception:
        return None
    if not events:
        return None
    if cwd and not env.cwd:
        env.cwd = cwd
    if model and not env.model:
        env.model = model
    cur_turn_id = events[-1].turn_id or fallback_turn_id or 'turn-1'
    cur_u_num = events[-1].u_num or (user_msgs[-1].label if user_msgs else 'Turn 1')
    turn_anchors = src.load_user_anchors(cid)
    snap = NativeSnapshot(
        platform='Codex',
        sig=sig,
        env=env,
        events=events,
        user_msgs=user_msgs,
        turn_id=cur_turn_id,
        u_num=cur_u_num,
        default_u_num='Turn 1',
        extra_north_star=codex_goal,
        turn_anchors=turn_anchors,
    )
    if cache is not None:
        cache['Codex'] = snap
    return snap
