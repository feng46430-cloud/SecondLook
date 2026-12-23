"""Bounded shoulder-tap nudge queue and dual-platform Hook adapter with trace logging."""
import json
import os
from pathlib import Path
import sys
import time

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import trace_log

DEFAULT_NUDGE_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SecondLook' / 'nudge'
MAX_QUEUE_ITEMS = 3
_RECEIPT_TTL_SECONDS = 600
_KNOWN_PLATFORMS = ('agy', 'codex')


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


def _evict_overflow(items: list[dict]) -> list[str]:
    """Enforce MAX_QUEUE_ITEMS per platform+session queue file, evicting oldest soft first."""
    evicted: list[str] = []
    while len(items) > MAX_QUEUE_ITEMS:
        soft_idx = next((i for i, it in enumerate(items) if _norm_level(it.get('level')) == 'soft'), None)
        removed = items.pop(soft_idx if soft_idx is not None else 0)
        evicted.append(str(removed.get('opinion_id') or ''))
    return evicted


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
    enqueued_tool_count: int | None = None,
    observe_elapsed_ms: float | None = None,
) -> dict:
    """Atomically enqueue/update a shoulder-tap note in its platform+session bucket file."""
    d = _dir(nudge_dir)
    lvl = _norm_level(level)
    fp = _item_fp(opinion_id, lvl, summary, evidence)
    req_plat = str(platform or '')
    req_rev = str(revision or '')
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
    }
    if enqueued_tool_count is not None:
        new_item['enqueued_tool_count'] = int(enqueued_tool_count)
    if observe_elapsed_ms is not None:
        new_item['observe_elapsed_ms'] = round(float(observe_elapsed_ms), 1)

    evicted: list[str] = []
    existing_idx = next((i for i, it in enumerate(items) if it.get('opinion_id') == opinion_id), None)
    if existing_idx is not None:
        old = items[existing_idx]
        old_fp = str(old.get('fp') or _item_fp(old.get('opinion_id', ''), old.get('level', 'soft'), old.get('summary', ''), old.get('evidence', '')))
        if old_fp == fp:
            old_rev = str(old.get('revision') or '')
            old_plat = str(old.get('platform') or '')
            need_rev = bool(req_rev) and old_rev != req_rev
            need_plat = bool(req_plat) and not old_plat
            if need_rev or need_plat:
                if need_rev:
                    old['revision'] = req_rev
                if need_plat:
                    old['platform'] = req_plat
                items[existing_idx] = old
                _atomic_write_json(target, {'session_id': session_id, 'platform': req_plat, 'turn_id': turn_id, 'items': items})
                return {'ok': True, 'result': 'updated_revision_in_queue', 'fp': fp, 'evicted': [], 'queue_size': len(items)}
            return {'ok': False, 'result': 'skipped_same_fp', 'fp': fp, 'evicted': [], 'queue_size': len(items)}
        items[existing_idx] = new_item
        result = 'updated_in_queue'
    else:
        if sent.get(str(opinion_id)) == fp:
            return {'ok': False, 'result': 'skipped_same_fp', 'fp': fp, 'evicted': [], 'queue_size': len(items)}
        items.append(new_item)
        evicted = _evict_overflow(items)
        result = 'enqueued'

    _atomic_write_json(target, {'session_id': session_id, 'platform': req_plat, 'turn_id': turn_id, 'items': items})
    skey = str(opinion_id)
    sent.pop(skey, None)
    sent[skey] = fp
    _atomic_write_json(sent_file, dict(list(sent.items())[-64:]))
    return {'ok': True, 'result': result, 'fp': fp, 'evicted': evicted, 'queue_size': len(items)}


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
    enqueued_tool_count: int | None = None,
    observe_elapsed_ms: float | None = None,
) -> bool:
    """Atomically enqueue or update a shoulder-tap note deduped by content fingerprint (max 3 queued)."""
    return bool(write_nudge_detailed(
        session_id, turn_id, opinion_id, summary, evidence,
        ttl_seconds=ttl_seconds, nudge_dir=nudge_dir, level=level,
        revision=revision, platform=platform,
        enqueued_tool_count=enqueued_tool_count,
        observe_elapsed_ms=observe_elapsed_ms,
    )['ok'])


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
    fallback_turn_id: str = '',
    nudge_dir: Path | str | None = None,
) -> Path | None:
    """Persist metadata-only sent receipts after hook stdout write+flush succeeds."""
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
    """Atomically claim and drain fresh sent receipts for platform+session (with legacy flat-file compat)."""
    if prefetched_files is not None and not prefetched_files:
        return []
    d = _dir(nudge_dir)
    safe_sid = _safe_name(session_id)
    legacy_prefix = f'{safe_sid}.rcpt-'
    plat_prefix = f'{_bucket_stem(session_id, platform)}.rcpt-' if _norm_platform(platform) else ''
    now_ts = time.time()
    out: list[dict] = []
    source_files = prefetched_files if prefetched_files is not None else list_receipt_files(d)
    candidates: list[Path] = []
    for p in source_files:
        if plat_prefix:
            if p.name.startswith(plat_prefix) or p.name.startswith(legacy_prefix):
                candidates.append(p)
        else:
            stem_before_rcpt = p.name.split('.rcpt-', 1)[0]
            if stem_before_rcpt == safe_sid or stem_before_rcpt.endswith(f'.{safe_sid}'):
                candidates.append(p)
    if not candidates:
        return out
    import uuid
    for path in candidates:
        is_legacy = path.name.startswith(legacy_prefix)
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
            restore_stem = safe_sid if is_legacy else _bucket_stem(session_id, platform)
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
    """Atomically remove opinion_id from platform+session queue (checking legacy flat file on fallback)."""
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        if _remove_from_file(_note_path(d, session_id, platform), session_id, opinion_id, platform):
            return True
        return _remove_from_file(_note_path(d, session_id, ''), session_id, opinion_id, platform)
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
        ex1, c1 = _peek_file_count(_note_path(d, session_id, platform))
        ex2, c2 = _peek_file_count(_note_path(d, session_id, ''), platform=platform)
        return (ex1 or ex2), (c1 + c2)
    any_exists = False
    total = 0
    for plat in ('', *_KNOWN_PLATFORMS):
        ex, cnt = _peek_file_count(_note_path(d, session_id, plat))
        any_exists = any_exists or ex
        total += cnt
    return any_exists, total


def clear_session_nudges(session_id: str, nudge_dir: Path | str | None = None, *, platform: str = '') -> None:
    """Remove leftover unconsumed nudge queue items for this platform+session (or all buckets when platform omitted)."""
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        try:
            _note_path(d, session_id, platform).unlink(missing_ok=True)
        except OSError:
            pass
        legacy = _note_path(d, session_id, '')
        if legacy.is_file():
            import uuid
            claim = d / f'.claim-{uuid.uuid4().hex}.json'
            try:
                os.replace(legacy, claim)
                raw_data = json.loads(claim.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                claim.unlink(missing_ok=True)
                raw_data = None
            finally:
                claim.unlink(missing_ok=True)
            if raw_data is not None:
                kept = [it for it in _load_queue_data(raw_data) if not _platform_matches(it.get('platform'), platform)]
                if kept:
                    outer_tid = raw_data.get('turn_id') if isinstance(raw_data, dict) else ''
                    _atomic_write_json(legacy, {'session_id': session_id, 'turn_id': outer_tid or '', 'items': kept})
    else:
        for plat in ('', *_KNOWN_PLATFORMS):
            try:
                _note_path(d, session_id, plat).unlink(missing_ok=True)
            except OSError:
                pass
    try:
        (d / f'{_safe_name(session_id)}.state.json').unlink(missing_ok=True)
    except OSError:
        pass


def _consume_from_file(
    target: Path,
    session_id: str,
    active_turn_id: str | None,
    min_level: str,
    platform: str,
    *,
    filter_platform: bool,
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
    for item in _load_queue_data(raw_data):
        if filter_platform and platform and not _platform_matches(item.get('platform'), platform):
            kept.append(item)
            continue
        oid = str(item.get('opinion_id') or '')
        if now_ts - float(item.get('created_at', 0)) > float(item.get('ttl_seconds', 120)):
            dropped.append({'opinion_id': oid, 'reason': 'expired'})
            continue
        if active_turn_id and item.get('turn_id') and item['turn_id'] != active_turn_id:
            dropped.append({'opinion_id': oid, 'reason': 'turn_mismatch'})
            continue
        if hard_only and _norm_level(item.get('level')) != 'hard':
            dropped.append({'opinion_id': oid, 'reason': 'below_level'})
            continue
        delivered.append(item)
    if kept:
        outer_tid = raw_data.get('turn_id') if isinstance(raw_data, dict) else ''
        _atomic_write_json(target, {'session_id': session_id, 'turn_id': outer_tid or '', 'items': kept})
    return {'queue_exists': True, 'delivered': delivered, 'dropped': dropped, 'kept_count': len(kept)}


def consume_nudges_detailed(
    session_id: str,
    active_turn_id: str | None = None,
    min_level: str = 'soft',
    nudge_dir: Path | str | None = None,
    platform: str = '',
) -> dict:
    """Atomically claim and drain the platform+session queue file, falling back to legacy flat file safely."""
    d = _dir(nudge_dir)
    if _norm_platform(platform):
        primary = _consume_from_file(_note_path(d, session_id, platform), session_id, active_turn_id, min_level, platform, filter_platform=False)
        legacy = _consume_from_file(_note_path(d, session_id, ''), session_id, active_turn_id, min_level, platform, filter_platform=True)
        return {
            'queue_exists': bool(primary['queue_exists'] or legacy['queue_exists']),
            'delivered': primary['delivered'] + legacy['delivered'],
            'dropped': primary['dropped'] + legacy['dropped'],
            'kept_count': int(primary['kept_count']) + int(legacy['kept_count']),
        }
    merged = {'queue_exists': False, 'delivered': [], 'dropped': [], 'kept_count': 0}
    for plat in ('', *_KNOWN_PLATFORMS):
        res = _consume_from_file(_note_path(d, session_id, plat), session_id, active_turn_id, min_level, '', filter_platform=False)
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
    blocks = []
    has_hard = False
    for note in notes:
        is_hard = _norm_level(note.get('level')) == 'hard'
        if is_hard:
            has_hard = True
        lvl_label = '高危核查' if is_hard else '轻提示'
        blocks.append(
            f"[{note.get('opinion_id', '')} | {lvl_label}]\n"
            f"要点：{note.get('summary', '')}\n"
            f"一手依据：{note.get('evidence', '')}"
        )
    if has_hard:
        tail = '\n说明：这里存在高危疑点，请先对照一手事实核查，不要直接跳过；属实立即修正，若判定不适用请用一句一手证据简短说明依据后再继续。'
    else:
        tail = '\n说明：请先对照一手事实核实该疑点，属实立即采纳或修正；仅在确认与当前事实不符时才跳过，无需额外解释。'
    return (
        '[SecondLook 轻拍肩提醒]\n'
        + '\n\n'.join(blocks)
        + tail
    )


def format_hook_output(note: dict) -> dict:
    return {'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': format_nudge_context([note])}}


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
                q_exists, q_cnt = _peek_queue_count(sid, arg_nudge_dir, platform='AGY')
                clear_session_nudges(sid, arg_nudge_dir, platform='AGY')
                trace_log.log_event(
                    'hook', 'nudge', 'hook_turn_reset',
                    session_id=sid, turn_id=tid,
                    data={
                        'hook': hook_name, 'event': event_name, 'invocation_num': int(inv_num),
                        'queue_exists': q_exists, 'cleared_count': q_cnt,
                        'cwd': cwd, 'workspace_paths': workspace_paths,
                        'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
                    },
                )
                return 0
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

        hook_platform = 'AGY' if hook_name == 'agy' else 'Codex'
        res = consume_nudges_detailed(sid, tid or None, min_level=min_level, nudge_dir=arg_nudge_dir, platform=hook_platform)
        notes = res['delivered']
        dropped = res['dropped']
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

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
        record_sent_receipts(sid, hook_platform, notes, fallback_turn_id=tid, nudge_dir=arg_nudge_dir)
        trace_log.log_event(
            'hook', 'nudge', 'hook_injected',
            session_id=sid, turn_id=tid,
            data={
                'hook': hook_name, 'event': event_name, 'invocation_num': inv_num,
                'cwd': cwd, 'workspace_paths': workspace_paths,
                'opinion_ids': [str(n.get('opinion_id') or '') for n in notes],
                'revisions': [str(n.get('revision') or '') for n in notes],
                'levels': [_norm_level(n.get('level')) for n in notes],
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
                'error_type': type(e).__name__, 'error': str(e)[:300],
                'elapsed_ms': round((time.perf_counter() - t0) * 1000, 2),
            },
        )
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
