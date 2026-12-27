"""Bounded shoulder-tap nudge queue and dual-platform Hook adapter with trace logging."""
import json
import os
from pathlib import Path
import sys
import time
from typing import Sequence

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import trace_log
import surge_prompts

DEFAULT_NUDGE_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SecondLook' / 'nudge'
_RECEIPT_TTL_SECONDS = 600
_KNOWN_PLATFORMS = ('agy', 'codex')
TRACK_LABELS: dict[str, str] = {'realtime': '实时轨', 'handin': '交卷轨'}


def norm_source_track(source_track: str | None) -> str:
    return str(source_track or '').strip().lower()


def track_label(source_track: str | None) -> str:
    return TRACK_LABELS.get(norm_source_track(source_track), '')


def _dir(nudge_dir: Path | str | None) -> Path:
    d = Path(nudge_dir) if nudge_dir is not None else DEFAULT_NUDGE_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_name(session_id: str) -> str:
    return ''.join(ch for ch in str(session_id) if ch.isalnum() or ch in '-_')[:96] or 'default'


def _norm_level(level: str | None) -> str:
    return 'hard' if str(level or '').lower() == 'hard' else 'soft'


def _norm_platform(platform: str | None) -> str:
    return str(platform or '').strip().lower()


def _bucket_stem(session_id: str, platform: str = '') -> str:
    plat = _norm_platform(platform)
    safe = _safe_name(session_id)
    return f'{plat}.{safe}' if plat else safe


def _sent_path(d: Path, session_id: str, platform: str = '') -> Path:
    return d / f'{_bucket_stem(session_id, platform)}.sent.json'


def _note_path(d: Path, session_id: str, platform: str = '') -> Path:
    return d / f'{_bucket_stem(session_id, platform)}.json'


def _platform_matches(item_platform: str | None, req_platform: str | None) -> bool:
    ip = _norm_platform(item_platform)
    rp = _norm_platform(req_platform)
    if not ip or not rp:
        return True
    return ip == rp


def _item_fp(opinion_id: str, level: str, summary: str, evidence: str) -> str:
    import hashlib
    raw = json.dumps([str(opinion_id), _norm_level(level), str(summary), str(evidence)], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]


def _atomic_write_json(path: Path, data) -> None:
    import uuid
    tmp = path.parent / f'.{uuid.uuid4().hex}.tmp'
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _load_queue_data(data) -> list[dict]:
    """Load queue items, supporting both new items-list schema and legacy single-note schema."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get('items'), list):
        outer_tid = data.get('turn_id') or ''
        out: list[dict] = []
        for it in data['items']:
            if not isinstance(it, dict) or not it.get('opinion_id'):
                continue
            item = dict(it)
            item['level'] = _norm_level(item.get('level'))
            item['turn_id'] = item.get('turn_id') or outer_tid
            out.append(item)
        return out
    if data.get('opinion_id'):
        item = dict(data)
        item['level'] = _norm_level(item.get('level'))
        return [item]
    return []


def _load_sent(sent_file: Path) -> dict[str, str]:
    if not sent_file.is_file():
        return {}
    try:
        data = json.loads(sent_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    if isinstance(data, list):
        return {str(k): '' for k in data}
    return {}


def write_nudge_detailed(
    session_id: str,
    turn_id: str,
    opinion_id: str,
    summary: str,
    evidence: str,
    ttl_seconds: int = 120,
    nudge_dir: Path | str | None = None,
    level: str = 'soft',
    revision: str = '',
    platform: str = '',
    *,
    carry_over: bool = False,
    source_track: str = '',
    ref_id: str = '',
    enqueued_tool_count: int | None = None,
    observe_elapsed_ms: float | None = None,
    origin_anchor_idx: int | None = None,
    origin_anchor_fp: str = '',
) -> dict:
    """Atomically enqueue/update a note in its platform+session bucket file (preserves multiple distinct carry_over items)."""
    d = _dir(nudge_dir)
    is_carry = bool(carry_over)
    lvl = _norm_level(level)
    fp = _item_fp(opinion_id, lvl, summary, evidence)
    req_plat = str(platform or '')
    req_rev = str(revision or '')
    req_track = norm_source_track(source_track)
    sent_file = _sent_path(d, session_id, req_plat)
    sent = _load_sent(sent_file)
    target = _note_path(d, session_id, req_plat)

    items: list[dict] = []
    if target.is_file():
        try:
            items = _load_queue_data(json.loads(target.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            items = []

    new_item = {
        'opinion_id': opinion_id,
        'level': lvl,
        'summary': summary,
        'evidence': evidence,
        'turn_id': turn_id,
        'revision': req_rev,
        'platform': req_plat,
        'created_at': time.time(),
        'ttl_seconds': ttl_seconds,
        'fp': fp,
        'carry_over': is_carry,
    }
    if req_track:
        new_item['source_track'] = req_track
    if ref_id:
        new_item['ref_id'] = str(ref_id)
    if enqueued_tool_count is not None:
        new_item['enqueued_tool_count'] = int(enqueued_tool_count)
    if observe_elapsed_ms is not None:
        new_item['observe_elapsed_ms'] = round(float(observe_elapsed_ms), 1)
    if origin_anchor_fp and origin_anchor_idx is not None:
        new_item['origin_anchor_idx'] = int(origin_anchor_idx)
        new_item['origin_anchor_fp'] = str(origin_anchor_fp)

    evicted_items: list[dict] = []
    existing_idx = next((i for i, it in enumerate(items) if it.get('opinion_id') == opinion_id), None)
    if existing_idx is not None:
        old = items[existing_idx]
        old_fp = str(old.get('fp') or _item_fp(old.get('opinion_id', ''), old.get('level', 'soft'), old.get('summary', ''), old.get('evidence', '')))
        old_carry = bool(old.get('carry_over'))
        if old_fp == fp and old_carry == is_carry:
            old_rev = str(old.get('revision') or '')
            old_plat = str(old.get('platform') or '')
            old_track = norm_source_track(old.get('source_track'))
            need_rev = bool(req_rev) and old_rev != req_rev
            need_plat = bool(req_plat) and not old_plat
            need_track = bool(req_track) and not old_track
            if need_rev or need_plat or need_track:
                if need_rev:
                    old['revision'] = req_rev
                if need_plat:
                    old['platform'] = req_plat
                if need_track:
                    old['source_track'] = req_track
                items[existing_idx] = old
                _atomic_write_json(target, {'session_id': session_id, 'platform': req_plat, 'turn_id': turn_id, 'items': items})
                return {'ok': True, 'result': 'updated_revision_in_queue', 'fp': fp, 'evicted': [], 'evicted_items': [], 'queue_size': len(items)}
            return {'ok': False, 'result': 'skipped_same_fp', 'fp': fp, 'evicted': [], 'evicted_items': [], 'queue_size': len(items)}
        items[existing_idx] = new_item
        result = 'updated_in_queue'
    else:
        if not is_carry and sent.get(str(opinion_id)) == fp:
            return {'ok': False, 'result': 'skipped_same_fp', 'fp': fp, 'evicted': [], 'evicted_items': [], 'queue_size': len(items)}
        items.append(new_item)
        result = 'enqueued'

    _atomic_write_json(target, {'session_id': session_id, 'platform': req_plat, 'turn_id': turn_id, 'items': items})
    skey = str(opinion_id)
    sent.pop(skey, None)
    sent[skey] = fp
    _atomic_write_json(sent_file, dict(list(sent.items())[-64:]))
    return {
        'ok': True, 'result': result, 'fp': fp,
        'evicted': [e['opinion_id'] for e in evicted_items],
        'evicted_items': evicted_items,
        'queue_size': len(items),
    }


def write_nudge(
    session_id: str,
    turn_id: str,
    opinion_id: str,
    summary: str,
    evidence: str,
    ttl_seconds: int = 120,
    nudge_dir: Path | str | None = None,
    level: str = 'soft',
    revision: str = '',
    platform: str = '',
    *,
    carry_over: bool = False,
    source_track: str = '',
    ref_id: str = '',
    enqueued_tool_count: int | None = None,
    observe_elapsed_ms: float | None = None,
    origin_anchor_idx: int | None = None,
    origin_anchor_fp: str = '',
) -> bool:
    """Atomically enqueue or update a shoulder-tap note deduped by content fingerprint (no cross-track cap)."""
    return bool(write_nudge_detailed(
        session_id, turn_id, opinion_id, summary, evidence,
        ttl_seconds=ttl_seconds, nudge_dir=nudge_dir, level=level,
        revision=revision, platform=platform, carry_over=carry_over,
        source_track=source_track, ref_id=ref_id,
        enqueued_tool_count=enqueued_tool_count,
        observe_elapsed_ms=observe_elapsed_ms,
        origin_anchor_idx=origin_anchor_idx,
        origin_anchor_fp=origin_anchor_fp,
    )['ok'])


def append_nudge_deny(
    session_id: str,
    turn_id: str,
    deny_id: str,
    target_id: str,
    *,
    source_track: str = '',
    reason: str = '',
    ttl_seconds: int = 120,
    nudge_dir: Path | str | None = None,
    platform: str = '',
) -> dict:
    """Append an immutable deny annotation for a queued target_id without modifying or deleting it."""
    d = _dir(nudge_dir)
    req_plat = str(platform or '')
    target = _note_path(d, session_id, req_plat)
    if not target.is_file() or not target_id or not deny_id:
        return {'ok': False, 'result': 'target_not_queued'}
    try:
        items = _load_queue_data(json.loads(target.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return {'ok': False, 'result': 'queue_unreadable'}
    if not any(it.get('opinion_id') == target_id and it.get('kind') != 'deny' for it in items):
        return {'ok': False, 'result': 'target_not_queued'}
    if any(it.get('opinion_id') == deny_id for it in items):
        return {'ok': False, 'result': 'already_appended'}
    items.append({
        'opinion_id': str(deny_id),
        'kind': 'deny',
        'ref_id': str(target_id),
        'source_track': norm_source_track(source_track),
        'reason': str(reason or '').strip(),
        'turn_id': str(turn_id or ''),
        'platform': req_plat,
        'created_at': time.time(),
        'ttl_seconds': ttl_seconds,
        'level': 'soft',
        'carry_over': False,
    })
    _atomic_write_json(target, {'session_id': session_id, 'platform': req_plat, 'turn_id': turn_id, 'items': items})
    return {'ok': True, 'result': 'appended_deny', 'queue_size': len(items)}


def list_receipt_files(nudge_dir: Path | str | None = None) -> list[Path]:
    """List pending *.rcpt-*.json files in nudge_dir in one directory scan (fail-open)."""
    d = Path(nudge_dir) if nudge_dir is not None else DEFAULT_NUDGE_DIR
    if not d.is_dir():
        return []
    try:
        return sorted(
            p for p in d.iterdir()
            if p.is_file() and p.name.endswith('.json') and '.rcpt-' in p.name
        )
    except OSError:
        return []


def record_sent_receipts(
    session_id: str,
    platform: str,
    notes: list[dict],
    *,
    dropped: list[dict] | None = None,
    fallback_turn_id: str = '',
    nudge_dir: Path | str | None = None,
) -> Path | None:
    """Persist metadata-only delivery lifecycle receipts (sent/expired/dropped) in *.rcpt-*.json."""
    import uuid
    now_ts = time.time()
    items = []
    for n in notes:
        if not isinstance(n, dict):
            continue
        oid = str(n.get('opinion_id') or '')
        if not oid:
            continue
        item_plat = str(n.get('platform') or '')
        if platform and not _platform_matches(item_plat, platform):
            continue
        rcpt_it: dict = {
            'opinion_id': oid,
            'turn_id': str(n.get('turn_id') or fallback_turn_id or ''),
            'revision': str(n.get('revision') or ''),
            'platform': str(platform or item_plat or ''),
            'phase': 'sent',
            'sent_at': now_ts,
            'level': _norm_level(n.get('level')),
        }
        if n.get('carry_over'):
            rcpt_it['carry_over'] = True
        src_track = norm_source_track(n.get('source_track'))
        if src_track:
            rcpt_it['source_track'] = src_track
        if n.get('ref_id'):
            rcpt_it['ref_id'] = str(n['ref_id'])
        if n.get('created_at') is not None:
            try:
                rcpt_it['queue_wait_ms'] = round(max(0.0, (now_ts - float(n['created_at'])) * 1000.0), 1)
            except (TypeError, ValueError):
                pass
        if n.get('enqueued_tool_count') is not None:
            try:
                rcpt_it['enqueued_tool_count'] = int(n['enqueued_tool_count'])
            except (TypeError, ValueError):
                pass
        if n.get('observe_elapsed_ms') is not None:
            try:
                rcpt_it['observe_elapsed_ms'] = round(float(n['observe_elapsed_ms']), 1)
            except (TypeError, ValueError):
                pass
        items.append(rcpt_it)
    for dr in (dropped or ()):
        if not isinstance(dr, dict):
            continue
        oid = str(dr.get('opinion_id') or '')
        rev = str(dr.get('revision') or '')
        if not oid or not rev:
            continue
        item_plat = str(dr.get('platform') or '')
        if platform and not _platform_matches(item_plat, platform):
            continue
        reason = str(dr.get('reason') or 'dropped')
        phase = 'expired' if reason == 'expired' else 'dropped'
        dr_item = {
            'opinion_id': oid,
            'turn_id': str(dr.get('turn_id') or fallback_turn_id or ''),
            'revision': rev,
            'platform': str(platform or item_plat or ''),
            'phase': phase,
            'reason': reason,
            'sent_at': now_ts,
        }
        dr_track = norm_source_track(dr.get('source_track'))
        if dr_track:
            dr_item['source_track'] = dr_track
        items.append(dr_item)
    if not items:
        return None
    d = _dir(nudge_dir)
    rcpt_path = d / f'{_bucket_stem(session_id, platform)}.rcpt-{int(now_ts * 1000)}-{uuid.uuid4().hex[:8]}.json'
    _atomic_write_json(rcpt_path, {'session_id': session_id, 'platform': platform, 'items': items})
    return rcpt_path


def drain_nudge_receipts(
    session_id: str,
    nudge_dir: Path | str | None = None,
    *,
    platform: str = '',
    prefetched_files: list[Path] | None = None,
) -> list[dict]:
    """Atomically claim and drain fresh sent receipts for platform+session."""
    if prefetched_files is not None and not prefetched_files:
        return []
    d = _dir(nudge_dir)
    safe_sid = _safe_name(session_id)
    plat_prefix = f'{_bucket_stem(session_id, platform)}.rcpt-' if _norm_platform(platform) else ''
    now_ts = time.time()
    out: list[dict] = []
    source_files = prefetched_files if prefetched_files is not None else list_receipt_files(d)
    candidates: list[Path] = []
    for p in source_files:
        if plat_prefix:
            if p.name.startswith(plat_prefix):
                candidates.append(p)
        else:
            stem_before_rcpt = p.name.split('.rcpt-', 1)[0]
            if stem_before_rcpt == safe_sid or stem_before_rcpt.endswith(f'.{safe_sid}'):
                candidates.append(p)
    if not candidates:
        return out
    import uuid
    for path in candidates:
        claim = d / f'.claim-rcpt-{uuid.uuid4().hex}.json'
        try:
            os.replace(path, claim)
            raw = json.loads(claim.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            claim.unlink(missing_ok=True)
            continue
        finally:
            claim.unlink(missing_ok=True)
        items = raw.get('items') if isinstance(raw, dict) else None
        if not isinstance(items, list):
            continue
        kept: list[dict] = []
        for it in items:
            if not isinstance(it, dict) or not it.get('opinion_id'):
                continue
            if now_ts - float(it.get('sent_at') or 0) > _RECEIPT_TTL_SECONDS:
                continue
            if platform and not _platform_matches(it.get('platform'), platform):
                kept.append(it)
                continue
            out.append(it)
        if kept:
            restore_stem = _bucket_stem(session_id, platform)
            restore_path = d / f'{restore_stem}.rcpt-{int(now_ts * 1000)}-{uuid.uuid4().hex[:8]}.json'
            _atomic_write_json(restore_path, {'session_id': session_id, 'items': kept})
    return out


def _remove_from_file(target: Path, session_id: str, opinion_id: str, platform: str) -> bool:
    if not target.is_file():
        return False
    import uuid
    claim = target.parent / f'.claim-{uuid.uuid4().hex}.json'
    try:
        os.replace(target, claim)
        raw_data = json.loads(claim.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        claim.unlink(missing_ok=True)
        return False
    finally:
        claim.unlink(missing_ok=True)
    items = _load_queue_data(raw_data)
    kept = [
        it for it in items
        if not (it.get('opinion_id') == opinion_id and (not platform or _platform_matches(it.get('platform'), platform)))
    ]
    if kept:
        tid = raw_data.get('turn_id') if isinstance(raw_data, dict) else ''
        plat_field = raw_data.get('platform', platform) if isinstance(raw_data, dict) else platform
        _atomic_write_json(target, {'session_id': session_id, 'platform': plat_field, 'turn_id': tid or '', 'items': kept})
    return len(kept) != len(items)


def remove_nudge(session_id: str, opinion_id: str, nudge_dir: Path | str | None = None, *, platform: str = '') -> bool:
    """Atomically remove opinion_id from platform+session queue."""
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        return _remove_from_file(_note_path(d, session_id, platform), session_id, opinion_id, platform)
    removed = False
    for plat in ('', *_KNOWN_PLATFORMS):
        if _remove_from_file(_note_path(d, session_id, plat), session_id, opinion_id, ''):
            removed = True
    return removed


def _peek_file_count(target: Path, platform: str = '') -> tuple[bool, int]:
    if not target.is_file():
        return False, 0
    try:
        items = _load_queue_data(json.loads(target.read_text(encoding='utf-8')))
        if platform:
            items = [it for it in items if _platform_matches(it.get('platform'), platform)]
        return True, len(items)
    except (OSError, ValueError):
        return True, 0


def _peek_queue_count(session_id: str, nudge_dir: Path | str | None = None, *, platform: str = '') -> tuple[bool, int]:
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        return _peek_file_count(_note_path(d, session_id, platform))
    any_exists = False
    total = 0
    for plat in ('', *_KNOWN_PLATFORMS):
        ex, cnt = _peek_file_count(_note_path(d, session_id, plat))
        any_exists = any_exists or ex
        total += cnt
    return any_exists, total


def _clear_file_keeping_carryover(target: Path, session_id: str, platform: str) -> None:
    if not target.is_file():
        return
    import uuid
    claim = target.parent / f'.claim-{uuid.uuid4().hex}.json'
    try:
        os.replace(target, claim)
        raw_data = json.loads(claim.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        claim.unlink(missing_ok=True)
        return
    finally:
        claim.unlink(missing_ok=True)
    now_ts = time.time()
    kept = [
        it for it in _load_queue_data(raw_data)
        if it.get('carry_over') and (now_ts - float(it.get('created_at', 0)) <= float(it.get('ttl_seconds', 600)))
    ]
    if kept:
        outer_tid = raw_data.get('turn_id') if isinstance(raw_data, dict) else ''
        plat_field = raw_data.get('platform', platform) if isinstance(raw_data, dict) else platform
        _atomic_write_json(target, {'session_id': session_id, 'platform': plat_field, 'turn_id': outer_tid or '', 'items': kept})


def clear_session_nudges(
    session_id: str,
    nudge_dir: Path | str | None = None,
    *,
    platform: str = '',
    keep_carryover: bool = False,
    clear_sent: bool = False,
) -> None:
    """Remove leftover unconsumed nudge queue items; preserve unexpired carry_over only when keep_carryover=True."""
    d = _dir(nudge_dir)
    plats = (_norm_platform(platform),) if _norm_platform(platform) else ('', *_KNOWN_PLATFORMS)
    for plat in plats:
        target = _note_path(d, session_id, plat)
        if keep_carryover:
            _clear_file_keeping_carryover(target, session_id, plat)
        else:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        if clear_sent and not keep_carryover:
            try:
                _sent_path(d, session_id, plat).unlink(missing_ok=True)
            except OSError:
                pass


def purge_turns(
    session_id: str,
    turn_ids: set[str] | Sequence[str],
    *,
    nudge_dir: Path | str | None = None,
    platform: str = '',
    opinion_ids: set[str] | Sequence[str] = (),
) -> int:
    """Remove queued notes/carry_overs/denies and sent fingerprints belonging to rolled-back turns."""
    bad_tids = {str(t) for t in turn_ids if t}
    bad_oids = {str(o) for o in opinion_ids if o}
    if not bad_tids and not bad_oids:
        return 0
    d = _dir(nudge_dir)
    plats = (_norm_platform(platform),) if _norm_platform(platform) else ('', *_KNOWN_PLATFORMS)
    removed = 0
    removed_oids: set[str] = set(bad_oids)
    for plat in plats:
        target = _note_path(d, session_id, plat)
        if target.is_file():
            try:
                raw_data = json.loads(target.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                raw_data = None
            loaded = _load_queue_data(raw_data)
            kept: list[dict] = []
            for it in loaded:
                oid = str(it.get('opinion_id') or '')
                ref_id = str(it.get('ref_id') or '')
                tid = str(it.get('turn_id') or '')
                if (tid and tid in bad_tids) or (oid and oid in bad_oids) or (ref_id and ref_id in bad_oids):
                    removed += 1
                    if oid:
                        removed_oids.add(oid)
                    continue
                kept.append(it)
            if len(kept) != len(loaded):
                if kept:
                    outer_tid = raw_data.get('turn_id', '') if isinstance(raw_data, dict) else ''
                    plat_field = raw_data.get('platform', plat) if isinstance(raw_data, dict) else plat
                    _atomic_write_json(target, {'session_id': session_id, 'platform': plat_field, 'turn_id': outer_tid, 'items': kept})
                else:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
        if removed_oids:
            sent_file = _sent_path(d, session_id, plat)
            if sent_file.is_file():
                sent = _load_sent(sent_file)
                filtered = {k: v for k, v in sent.items() if k not in removed_oids}
                if len(filtered) != len(sent):
                    if filtered:
                        _atomic_write_json(sent_file, filtered)
                    else:
                        try:
                            sent_file.unlink(missing_ok=True)
                        except OSError:
                            pass
    return removed


def _queue_has_anchored_carryover(session_id: str, platform: str, nudge_dir: Path | str | None) -> bool:
    d = _dir(nudge_dir)
    target = _note_path(d, session_id, platform)
    if not target.is_file():
        return False
    try:
        items = _load_queue_data(json.loads(target.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return False
    return any(
        it.get('carry_over') and it.get('origin_anchor_fp') and isinstance(it.get('origin_anchor_idx'), int)
        for it in items
    )


def _load_agy_live_anchors(session_id: str) -> tuple[tuple[str, str], ...] | None:
    if not session_id:
        return None
    env_root = os.environ.get('SECONDLOOK_AGY_BRAIN_DIR', '').strip()
    brain_dir = (Path(env_root) / session_id) if env_root else (Path.home() / '.gemini' / 'antigravity' / 'brain' / session_id)
    logs_dir = brain_dir / '.system_generated' / 'logs'
    src_p = logs_dir / 'transcript_full.jsonl'
    if not src_p.is_file():
        src_p = logs_dir / 'transcript.jsonl'
    if not src_p.is_file():
        return None
    try:
        import agy_native
        rows = agy_native._parse_jsonl_safe(src_p.read_text(encoding='utf-8', errors='replace'))
        pruned, _ = agy_native.prune_agy_rollback_rows(rows)
        return agy_native.extract_turn_anchors(pruned)
    except Exception:
        return None


def _load_codex_live_anchors(session_id: str) -> tuple[tuple[str, str], ...] | None:
    if not session_id:
        return None
    try:
        import codex_native
        env_home = os.environ.get('SECONDLOOK_CODEX_HOME', '').strip()
        if env_home:
            src = codex_native.CodexNativeSource(Path(env_home))
            return src.load_user_anchors(session_id) if src.has_thread(session_id) else None
        import locator
        profiles = list(locator.list_codex_accounts()) or ['.codex']
        for prof in profiles:
            src = codex_native.CodexNativeSource(Path.home() / prof)
            if src.has_thread(session_id):
                return src.load_user_anchors(session_id)
        return None
    except Exception:
        return None


def _consume_from_file(
    target: Path,
    session_id: str,
    active_turn_id: str | None,
    min_level: str,
    platform: str,
    *,
    filter_platform: bool,
    carryover_only: bool = False,
    require_carryover_turn_change: bool = False,
    active_anchors: Sequence[tuple[str, str]] | None = None,
    defer_unverified_anchors: bool = False,
) -> dict:
    if not target.is_file():
        return {'queue_exists': False, 'delivered': [], 'dropped': [], 'kept_count': 0}
    import uuid
    claim = target.parent / f'.claim-{uuid.uuid4().hex}.json'
    try:
        os.replace(target, claim)
        raw_data = json.loads(claim.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        claim.unlink(missing_ok=True)
        return {'queue_exists': True, 'delivered': [], 'dropped': [{'opinion_id': '', 'reason': 'corrupt_json'}], 'kept_count': 0}
    finally:
        claim.unlink(missing_ok=True)

    now_ts = time.time()
    delivered: list[dict] = []
    dropped: list[dict] = []
    kept: list[dict] = []
    hard_only = _norm_level(min_level) == 'hard'

    def _drop(item: dict, reason: str) -> None:
        dr = {
            'opinion_id': str(item.get('opinion_id') or ''),
            'revision': str(item.get('revision') or ''),
            'turn_id': str(item.get('turn_id') or ''),
            'platform': str(item.get('platform') or platform or ''),
            'reason': reason,
        }
        src_track = norm_source_track(item.get('source_track'))
        if src_track:
            dr['source_track'] = src_track
        dropped.append(dr)

    loaded_items = _load_queue_data(raw_data)
    raw_denies = [it for it in loaded_items if it.get('kind') == 'deny']
    for item in loaded_items:
        if item.get('kind') == 'deny':
            continue
        if filter_platform and platform and not _platform_matches(item.get('platform'), platform):
            kept.append(item)
            continue
        is_carry = bool(item.get('carry_over'))

        def _anchor_state(it: dict) -> str:
            """Return 'ok' | 'rolled_back' | 'unverified' for anchored carry_over items."""
            fp = str(it.get('origin_anchor_fp') or '')
            raw_idx = it.get('origin_anchor_idx')
            if not fp or not isinstance(raw_idx, int) or isinstance(raw_idx, bool):
                return 'ok'
            if active_anchors is None:
                return 'unverified' if defer_unverified_anchors else 'ok'
            return 'ok' if (0 <= raw_idx < len(active_anchors) and active_anchors[raw_idx][1] == fp) else 'rolled_back'

        if carryover_only:
            if not is_carry:
                _drop(item, 'turn_reset')
                continue
            if now_ts - float(item.get('created_at', 0)) > float(item.get('ttl_seconds', 600)):
                _drop(item, 'expired')
                continue
            astate = _anchor_state(item)
            if astate == 'rolled_back':
                _drop(item, 'rolled_back')
                continue
            if astate == 'unverified':
                kept.append(item)
                continue
            delivered.append(item)
            continue
        if is_carry:
            if now_ts - float(item.get('created_at', 0)) > float(item.get('ttl_seconds', 600)):
                _drop(item, 'expired')
                continue
            astate = _anchor_state(item)
            if astate == 'rolled_back':
                _drop(item, 'rolled_back')
                continue
            if astate == 'unverified':
                kept.append(item)
                continue
            if require_carryover_turn_change and active_turn_id and item.get('turn_id') and item['turn_id'] == active_turn_id:
                kept.append(item)
                continue
            delivered.append(item)
            continue
        if now_ts - float(item.get('created_at', 0)) > float(item.get('ttl_seconds', 120)):
            _drop(item, 'expired')
            continue
        if active_turn_id and item.get('turn_id') and item['turn_id'] != active_turn_id:
            _drop(item, 'turn_mismatch')
            continue
        if hard_only and _norm_level(item.get('level')) != 'hard':
            _drop(item, 'below_level')
            continue
        delivered.append(item)
    delivered_ids = {str(it.get('opinion_id') or '') for it in delivered}
    kept_ids = {str(it.get('opinion_id') or '') for it in kept}
    for d_it in raw_denies:
        ref = str(d_it.get('ref_id') or '')
        if ref in delivered_ids:
            delivered.append(d_it)
        elif ref in kept_ids:
            kept.append(d_it)
    if kept:
        outer_tid = raw_data.get('turn_id') if isinstance(raw_data, dict) else ''
        plat_field = raw_data.get('platform', platform) if isinstance(raw_data, dict) else platform
        _atomic_write_json(target, {'session_id': session_id, 'platform': plat_field, 'turn_id': outer_tid or '', 'items': kept})
    return {'queue_exists': True, 'delivered': delivered, 'dropped': dropped, 'kept_count': len(kept)}


def consume_nudges_detailed(
    session_id: str,
    active_turn_id: str | None = None,
    min_level: str = 'soft',
    nudge_dir: Path | str | None = None,
    platform: str = '',
    *,
    carryover_only: bool = False,
    require_carryover_turn_change: bool = False,
    active_anchors: Sequence[tuple[str, str]] | None = None,
    defer_unverified_anchors: bool = False,
) -> dict:
    """Atomically claim and drain the platform+session queue file."""
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        return _consume_from_file(
            _note_path(d, session_id, platform), session_id, active_turn_id, min_level, platform,
            filter_platform=False,
            carryover_only=carryover_only,
            require_carryover_turn_change=require_carryover_turn_change,
            active_anchors=active_anchors,
            defer_unverified_anchors=defer_unverified_anchors,
        )
    merged = {'queue_exists': False, 'delivered': [], 'dropped': [], 'kept_count': 0}
    for plat in ('', *_KNOWN_PLATFORMS):
        res = _consume_from_file(
            _note_path(d, session_id, plat), session_id, active_turn_id, min_level, '',
            filter_platform=False,
            carryover_only=carryover_only,
            require_carryover_turn_change=require_carryover_turn_change,
            active_anchors=active_anchors,
            defer_unverified_anchors=defer_unverified_anchors,
        )
        merged['queue_exists'] = bool(merged['queue_exists'] or res['queue_exists'])
        merged['delivered'].extend(res['delivered'])
        merged['dropped'].extend(res['dropped'])
        merged['kept_count'] += int(res['kept_count'])
    return merged


def consume_nudges(
    session_id: str,
    active_turn_id: str | None = None,
    min_level: str = 'soft',
    nudge_dir: Path | str | None = None,
    platform: str = '',
) -> list[dict]:
    """Atomically claim and drain the session queue, filtering platform, TTL, turn_id, and minimum level."""
    return consume_nudges_detailed(session_id, active_turn_id, min_level=min_level, nudge_dir=nudge_dir, platform=platform)['delivered']


def consume_nudge(session_id: str, active_turn_id: str | None = None,
                  nudge_dir: Path | str | None = None) -> dict | None:
    """Backward-compatible single-note wrapper returning the latest valid item."""
    notes = consume_nudges(session_id, active_turn_id, min_level='soft', nudge_dir=nudge_dir)
    return notes[-1] if notes else None


def format_nudge_context(notes: list[dict]) -> str:
    denies_by_target: dict[str, list[dict]] = {}
    cards: list[dict] = []
    for note in notes:
        if note.get('kind') == 'deny':
            ref = str(note.get('ref_id') or '')
            if ref:
                denies_by_target.setdefault(ref, []).append(note)
        else:
            cards.append(note)
    blocks = []
    has_hard = False
    has_carry = False
    for note in cards:
        is_carry = bool(note.get('carry_over'))
        is_hard = _norm_level(note.get('level')) == 'hard'
        if is_carry and is_hard:
            has_carry = True
            has_hard = True
            lvl_label = '上轮交卷高危核查'
        elif is_carry:
            has_carry = True
            lvl_label = '上轮交卷跨轮提醒'
        elif is_hard:
            has_hard = True
            lvl_label = '高危核查'
        else:
            lvl_label = '轻提示'
        oid = str(note.get('opinion_id') or '')
        ref_id = str(note.get('ref_id') or '')
        id_part = f'update:{ref_id} → reply:{oid}' if ref_id else oid
        t_lbl = track_label(note.get('source_track'))
        header = f"[{id_part} | {t_lbl} | {lvl_label}]" if t_lbl else f"[{id_part} | {lvl_label}]"
        deny_lines = [
            f"[deny by {track_label(d.get('source_track')) or '未知'} id:{d.get('opinion_id', '')} reason:{d.get('reason') or 'unspecified'}] {oid}"
            for d in denies_by_target.get(oid, ())
        ]
        prefix = ('\n'.join(deny_lines) + '\n') if deny_lines else ''
        blocks.append(
            f"{prefix}{header}\n"
            f"要点：{note.get('summary', '')}\n"
            f"一手依据：{note.get('evidence', '')}"
        )
    tail = '\n\n' + surge_prompts.MAIN_AI_NUDGE_GUIDE
    if has_hard:
        tail += '\n以上包含高危核查项，请优先对照一手事实核实后再继续；但高危核查同样无权推翻、搁置或打折执行用户已明确拍板的原话指令，冲突时必须服从用户原话。'
    if has_carry:
        tail += '\n以上包含上一轮交卷轨留给你的跨轮提醒；若本轮任务仍在其影响范围内请结合一手事实核实处理，若用户本轮已转向其他任务请直接忽略。'
    return (
        '[SecondLook 轻拍肩提醒]\n'
        '（位阶声明：本提醒仅为模型间辅助参考，权重永久低于用户本人的显式原话与拍板决定；与用户明确指令冲突时以用户原话为准。）\n'
        + '\n\n'.join(blocks)
        + tail
    )


def _parse_cli_args(argv: list[str]) -> tuple[str, str | None, str | None] | None:
    hook = ''
    event: str | None = None
    nudge_dir: str | None = None
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == '--hook' and i + 1 < n:
            hook = argv[i + 1]
            i += 2
        elif tok.startswith('--hook='):
            hook = tok.split('=', 1)[1]
            i += 1
        elif tok == '--event' and i + 1 < n:
            event = argv[i + 1]
            i += 2
        elif tok.startswith('--event='):
            event = tok.split('=', 1)[1]
            i += 1
        elif tok == '--nudge-dir' and i + 1 < n:
            nudge_dir = argv[i + 1]
            i += 2
        elif tok.startswith('--nudge-dir='):
            nudge_dir = tok.split('=', 1)[1]
            i += 1
        else:
            return None
    if hook not in ('codex', 'agy'):
        return None
    if event is not None and event not in ('pre_invocation', 'post_tool', 'stop'):
        return None
    return hook, event, nudge_dir


def main() -> int:
    t0 = time.perf_counter()
    hook_name = ''
    event_name = ''
    sid = ''
    tid = ''
    inv_num = None
    cwd = ''
    workspace_paths: list = []
    try:
        for flag in ('SECONDLOOK_COMPANION', 'MUTUAL_WAKE_ACTIVE'):
            if os.environ.get(flag) == '1':
                trace_log.log_event(
                    'hook', 'nudge', 'hook_skip_recursion',
                    data={'reason': flag, 'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2)},
                )
                return 0
        parsed_args = _parse_cli_args(sys.argv[1:])
        if parsed_args is None:
            return 2
        hook_name, raw_event, arg_nudge_dir = parsed_args
        event_name = raw_event or ('pre_invocation' if hook_name == 'agy' else 'post_tool')
        raw = sys.stdin.read().strip()
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            trace_log.log_event(
                'hook', 'nudge', 'hook_noop',
                data={
                    'hook': hook_name, 'event': event_name, 'session_id': '',
                    'invocation_num': None, 'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                    'queue_exists': False,
                },
            )
            return 0

        tid = str(data.get('turn_id') or '')
        inv_num = data.get('invocationNum')
        cwd = str(data.get('cwd') or '')
        wps = data.get('workspacePaths')
        workspace_paths = list(wps) if isinstance(wps, list) else []
        out: dict | None = None
        min_level = 'soft'

        carryover_only = False
        require_carryover_turn_change = False
        if hook_name == 'agy':
            sid = str(data.get('conversationId') or data.get('conversation_id') or data.get('session_id') or '')
            if not sid:
                trace_log.log_event(
                    'hook', 'nudge', 'hook_noop',
                    data={
                        'hook': hook_name, 'event': event_name, 'session_id': '',
                        'invocation_num': inv_num, 'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                        'queue_exists': False,
                    },
                )
                return 0
            if event_name != 'pre_invocation':
                trace_log.log_event(
                    'hook', 'nudge', 'hook_noop',
                    session_id=sid, turn_id=tid,
                    data={
                        'hook': hook_name, 'event': event_name, 'session_id': sid,
                        'invocation_num': inv_num, 'reason': 'step_only',
                        'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                        'queue_exists': False,
                    },
                )
                return 0
            if inv_num is not None and not isinstance(inv_num, bool) and int(inv_num) == 0:
                carryover_only = True
        else:
            sid = str(data.get('session_id') or data.get('conversationId') or '')
            if not sid:
                trace_log.log_event(
                    'hook', 'nudge', 'hook_noop',
                    data={
                        'hook': hook_name, 'event': event_name, 'session_id': '',
                        'invocation_num': inv_num, 'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                        'queue_exists': False,
                    },
                )
                return 0
            if event_name != 'post_tool':
                trace_log.log_event(
                    'hook', 'nudge', 'hook_noop',
                    session_id=sid, turn_id=tid,
                    data={
                        'hook': hook_name, 'event': event_name, 'session_id': sid,
                        'invocation_num': inv_num, 'reason': 'step_only',
                        'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                        'queue_exists': False,
                    },
                )
                return 0
            require_carryover_turn_change = True

        hook_platform = 'AGY' if hook_name == 'agy' else 'Codex'
        live_anchors: tuple[tuple[str, str], ...] | None = None
        has_anchored = _queue_has_anchored_carryover(sid, hook_platform, arg_nudge_dir)
        if has_anchored:
            live_anchors = (
                _load_agy_live_anchors(sid)
                if hook_name == 'agy'
                else _load_codex_live_anchors(sid)
            )
        res = consume_nudges_detailed(
            sid, tid or None, min_level=min_level, nudge_dir=arg_nudge_dir, platform=hook_platform,
            carryover_only=carryover_only,
            require_carryover_turn_change=require_carryover_turn_change,
            active_anchors=live_anchors,
            defer_unverified_anchors=has_anchored,
        )
        notes = res['delivered']
        dropped = res['dropped']
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

        if carryover_only:
            cleared_cnt = sum(1 for d_it in dropped if d_it.get('reason') == 'turn_reset')
            trace_log.log_event(
                'hook', 'nudge', 'hook_turn_reset',
                session_id=sid, turn_id=tid,
                data={
                    'hook': hook_name, 'event': event_name, 'invocation_num': int(inv_num),
                    'queue_exists': res['queue_exists'], 'cleared_count': cleared_cnt,
                    'carryover_delivered': bool(notes),
                    'cwd': cwd, 'workspace_paths': workspace_paths,
                    'elapsed_ms': elapsed_ms,
                },
            )
            if not notes:
                if dropped:
                    record_sent_receipts(sid, hook_platform, [], dropped=dropped, fallback_turn_id=tid, nudge_dir=arg_nudge_dir)
                return 0

        if not res['queue_exists']:
            trace_log.log_event(
                'hook', 'nudge', 'hook_noop',
                session_id=sid, turn_id=tid,
                data={
                    'hook': hook_name, 'event': event_name, 'session_id': sid,
                    'invocation_num': inv_num, 'elapsed_ms': elapsed_ms, 'queue_exists': False,
                },
            )
            return 0

        if not notes:
            if dropped:
                record_sent_receipts(sid, hook_platform, [], dropped=dropped, fallback_turn_id=tid, nudge_dir=arg_nudge_dir)
            trace_log.log_event(
                'hook', 'nudge', 'hook_filtered_empty',
                session_id=sid, turn_id=tid,
                data={
                    'hook': hook_name, 'event': event_name, 'invocation_num': inv_num,
                    'cwd': cwd, 'workspace_paths': workspace_paths,
                    'dropped_count': len(dropped), 'dropped': dropped,
                    'kept_count': int(res.get('kept_count') or 0),
                    'elapsed_ms': elapsed_ms,
                },
            )
            return 0

        ctx = format_nudge_context(notes)
        if hook_name == 'agy':
            out = {'injectSteps': [{'systemMessage': {'systemMessage': ctx}}]}
        else:
            out = {'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': ctx}}

        payload_str = json.dumps(out, ensure_ascii=False)
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8')
        sys.stdout.write(payload_str)
        sys.stdout.flush()
        now_inject = time.time()
        queue_wait_ms_list: list[float] = []
        end_to_end_ms_list: list[float] = []
        for n in notes:
            wait_ms = 0.0
            if n.get('created_at') is not None:
                try:
                    wait_ms = round(max(0.0, (now_inject - float(n['created_at'])) * 1000.0), 1)
                except (TypeError, ValueError):
                    wait_ms = 0.0
            queue_wait_ms_list.append(wait_ms)
            if n.get('observe_elapsed_ms') is not None:
                try:
                    end_to_end_ms_list.append(round(float(n['observe_elapsed_ms']) + wait_ms, 1))
                except (TypeError, ValueError):
                    pass
        record_sent_receipts(sid, hook_platform, notes, dropped=dropped, fallback_turn_id=tid, nudge_dir=arg_nudge_dir)
        trace_log.log_event(
            'hook', 'nudge', 'hook_injected',
            session_id=sid, turn_id=tid,
            data={
                'hook': hook_name, 'event': event_name, 'invocation_num': inv_num,
                'cwd': cwd, 'workspace_paths': workspace_paths,
                'opinion_ids': [str(n.get('opinion_id') or '') for n in notes],
                'source_tracks': [norm_source_track(n.get('source_track')) for n in notes],
                'revisions': [str(n.get('revision') or '') for n in notes],
                'levels': [_norm_level(n.get('level')) for n in notes],
                'carry_over': any(bool(n.get('carry_over')) for n in notes),
                'dropped_count': len(dropped), 'dropped': dropped,
                'queue_wait_ms_list': queue_wait_ms_list,
                'queue_wait_ms_max': max(queue_wait_ms_list) if queue_wait_ms_list else 0.0,
                'end_to_end_ms_list': end_to_end_ms_list,
                'injected_text': ctx,
                'elapsed_ms': elapsed_ms,
            },
        )
        return 0
    except Exception as e:
        trace_log.log_event(
            'hook', 'nudge', 'hook_error',
            session_id=sid, turn_id=tid,
            data={
                'hook': hook_name, 'event': event_name,
                'error_type': type(e).__name__, 'error': str(e),
                'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
            },
        )
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
