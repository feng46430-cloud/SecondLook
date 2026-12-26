"""Codex official native SQLite adapter (strictly read-only `?mode=ro`) + clean lossless Pull handle reader."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from surge_models import (
    EnvContext,
    NativeSnapshot,
    SurgeEvent,
    _one_line,
    classify_command,
    compact_long_user_paste,
    extract_code_anchors,
    extract_key_result_line,
    has_inner_error,
    relpath_clean,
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


def _format_codex_item_readable(item_type: str, obj: dict[str, Any]) -> str:
    """Format Codex thread_item payload cleanly with real newlines (no escaped JSON noise)."""
    if item_type == 'commandExecution':
        parts = [f"command:\n{obj.get('command', '')}"]
        if obj.get('exitCode') is not None:
            parts.append(f"exitCode: {obj['exitCode']}")
        if obj.get('aggregatedOutput'):
            parts.append(f"output:\n{obj['aggregatedOutput']}")
        return '\n\n'.join(parts)
    if item_type == 'fileChange':
        parts = []
        for idx, ch in enumerate(obj.get('changes') or [], start=1):
            if not isinstance(ch, dict):
                continue
            k = ch.get('kind')
            ktype = k.get('type') if isinstance(k, dict) else k
            parts.append(f"file#{idx}: {strip_win_extended_prefix(str(ch.get('path') or ''))} ({ktype})\n{ch.get('diff', '')}")
        return '\n\n'.join(parts)
    if item_type == 'agentMessage':
        return str(obj.get('text') or '')
    return json.dumps(obj, ensure_ascii=False, indent=2)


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
        try:
            con = _open_ro(self.thread_history_db)
            if con is None:
                return False
            with closing(con):
                row = con.execute(
                    'SELECT 1 FROM thread_items WHERE thread_id=? LIMIT 1',
                    (str(thread_id),),
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False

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
                    "SELECT payload_json FROM queued_items WHERE thread_id=? ORDER BY queue_order ASC LIMIT 5",
                    (thread_id,),
                ).fetchall()
                for (pj,) in qrows:
                    po = _safe_json(pj, ctx=f'queued_item:{thread_id}')
                    msg = str(po.get('text') or po.get('message') or pj or '')
                    if msg:
                        env.queued_messages.append(_one_line(msg, 160))

        return env, project_ns

    def load_thread(
        self,
        thread_id: str,
        *,
        max_turns: int | None = None,
        after_ordinal: int = -1,
    ) -> tuple[EnvContext, list[SurgeEvent], list[tuple[str, str]], str]:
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
        user_messages: list[tuple[str, str]] = []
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
                parts: list[str] = []
                for c in (obj.get('content') or []):
                    if isinstance(c, dict):
                        ctype = str(c.get('type') or '')
                        if ctype == 'text' and c.get('text'):
                            parts.append(str(c['text']).strip())
                        elif ctype in ('image', 'localImage'):
                            parts.append(f'[附图: {relpath_clean(str(c.get("path") or c.get("url") or "image"), cwd_roots)}]')
                    elif isinstance(c, str) and c.strip():
                        parts.append(c.strip())
                txt = '\n'.join(parts).strip()
                user_messages.append((cur_u_num, txt))
                ev_title, was_ext = compact_long_user_paste(txt, handle, threshold=2500, head_keep=600, tail_keep=400)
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
                    was_t = len(text) > 800
                    disp = _one_line(text, 800)
                    if was_t:
                        disp += f'（原文共 {len(text)} 字，句柄 {handle}）'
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
                key_res = extract_key_result_line(out, exit_code=exit_code, max_chars=240)
                inner_err = has_inner_error(key_res)
                ro = is_ro and (exit_code in (None, 0)) and (not inner_err)
                was_t = len(cmd) > 220
                cmd_disp = _one_line(cmd, 220)
                if was_t:
                    cmd_disp += f'（原文共 {len(cmd)} 字，句柄 {handle}）'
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
                det = f'+{tot_add}/-{tot_rem}行'
                if all_anchors:
                    det += f'，锚点: {", ".join(all_anchors[:5])}'
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='改盘', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title='、'.join(summaries[:4]) + (f' 等{len(summaries)}文件' if len(summaries) > 4 else ''),
                    detail=det, is_error=(status_l == 'failed'), pull_ref=handle,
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
                    detail=_one_line(str(err), 160) if err else '',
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
                pr = _one_line(str(obj.get('prompt') or ''), 160)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='协作', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'collab.{tool}' + (f'：{pr}' if pr else ''), pull_ref=handle,
                ))
                continue

            if it == 'functionCallOutput':
                nm = str(obj.get('name') or '')
                out_raw = str(obj.get('output') or '')
                was_t = len(out_raw) > 200
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='协作回信', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=f'{nm}：{_one_line(out_raw, 200)}', pull_ref=handle, truncated=was_t,
                ))
                continue

            if it == 'webSearch':
                q = _one_line(str(obj.get('query') or ''), 120)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='搜索', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=q, is_readonly=True, readonly_path=f'search:{q[:40]}', pull_ref=handle,
                ))
                continue

            if it == 'imageView':
                rp = relpath_clean(str(obj.get('path') or ''), cwd_roots)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='看图', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=rp, is_readonly=True, readonly_path=rp, pull_ref=handle,
                ))
                continue

            if it == 'imageGeneration':
                rp = relpath_clean(str(obj.get('savedPath') or ''), cwd_roots)
                _push(SurgeEvent(
                    seq=0, ts=ts, ts_ms=ts_ms, kind='生图', handle=handle, turn_id=tid_s, u_num=u_lbl,
                    title=rp or 'imageGeneration', is_error=bool(obj.get('failure')), pull_ref=handle,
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
                    was_t = len(full_t) > 320
                    _push(SurgeEvent(
                        seq=0, ts=ts, ts_ms=ts_ms, kind='想', handle=handle, turn_id=tid_s, u_num=u_lbl,
                        title=_one_line(full_t, 320), pull_ref=handle, truncated=was_t,
                    ))

        return env, events, user_messages, project_ns

    def pull_handle(self, thread_id: str, handle: str) -> dict[str, Any]:
        """Lossless on-demand pull of raw item_json + clean readable text by item_id."""
        item_id = handle[5:] if handle.startswith('item#') else handle
        con = _open_ro(self.thread_history_db)
        if con is None:
            return {'ok': False, 'handle': handle, 'error': 'thread_history_1.sqlite missing'}
        with closing(con):
            row = con.execute(
                """
                SELECT item_type, item_json FROM thread_items
                WHERE thread_id=? AND item_id=? LIMIT 1
                """,
                (thread_id, item_id),
            ).fetchone()
        if not row:
            return {'ok': False, 'handle': handle, 'error': f'item {item_id} not found in thread {thread_id}'}
        it, raw_json = str(row[0] or ''), str(row[1] or '')
        obj = _safe_json(raw_json, ctx=f'pull:{thread_id}:{item_id}')
        readable = _format_codex_item_readable(it, obj)
        return {
            'ok': True,
            'handle': f'item#{item_id}',
            'item_type': it,
            'bytes': len(raw_json.encode('utf-8')),
            'content': readable,
            'raw_json': raw_json,
            'payload': obj,
        }


def load_native_snapshot(
    *,
    cid: str,
    profile: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    fallback_turn_id: str = '',
    cache: dict | None = None,
    **_ignored,
) -> NativeSnapshot | None:
    """Unified dialect adapter returning a cached NativeSnapshot for a Codex thread."""
    if not cid or cid == 'unbound':
        return None
    codex_dir = Path.home() / (profile or '.codex')
    try:
        src = CodexNativeSource(codex_dir)
        if not src.has_thread(cid):
            return None
    except Exception:
        return None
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
    cur_u_num = events[-1].u_num or (user_msgs[-1][0] if user_msgs else 'Turn 1')
    snap = NativeSnapshot(
        platform='Codex',
        sig=sig,
        env=env,
        events=events,
        user_msgs=user_msgs,
        turn_id=cur_turn_id,
        u_num=cur_u_num,
        default_u_num='Turn 1',
        pull_handle=(lambda h, _s=src, _c=cid: _s.pull_handle(_c, h)),
        extra_north_star=codex_goal,
    )
    if cache is not None:
        cache['Codex'] = snap
    return snap
