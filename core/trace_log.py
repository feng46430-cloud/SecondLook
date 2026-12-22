"""Fail-open daily JSONL trace logger shared by Core and Hook processes (stdlib only)."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import threading

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_ROTATED_FILES = 3
DEFAULT_RETAIN_DAYS = 14
_VALID_LEVELS = frozenset(('full', 'compact', 'off'))
_LARGE_TEXT_KEYS = frozenset(('packet', 'raw_output', 'body', 'injected_text', 'draft_text', 'prompt', 'reply'))
_LOG_NAME_RE = re.compile(r'^(\d{8})-[A-Za-z0-9_-]+\.jsonl(?:\.\d+)?$')

_lock = threading.Lock()
_cleaned_dirs: set[str] = set()


def get_log_level(level: str | None = None) -> str:
    raw = level if level is not None else os.environ.get('SECONDLOOK_LOG_LEVEL', 'full')
    val = str(raw or '').strip().lower()
    return val if val in _VALID_LEVELS else 'full'


def get_log_dir(log_dir: Path | str | None = None) -> Path:
    if log_dir is not None:
        return Path(log_dir)
    env_dir = os.environ.get('SECONDLOOK_LOG_DIR', '').strip()
    if env_dir:
        return Path(env_dir)
    return Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'SecondLook' / 'logs'


def cleanup_old_logs(log_dir: Path | str | None = None, retain_days: int = DEFAULT_RETAIN_DAYS) -> int:
    """Remove daily JSONL log files older than retain_days. Returns deleted count (fail-open)."""
    removed = 0
    try:
        d = get_log_dir(log_dir)
        if not d.is_dir():
            return 0
        cutoff = (datetime.now().astimezone() - timedelta(days=max(0, int(retain_days)))).date()
        for entry in d.iterdir():
            if not entry.is_file():
                continue
            m = _LOG_NAME_RE.match(entry.name)
            if not m:
                continue
            try:
                file_date = datetime.strptime(m.group(1), '%Y%m%d').date()
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    entry.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
    except Exception:
        return removed
    return removed


def _rotate_if_needed(target: Path, max_bytes: int = MAX_FILE_BYTES, max_files: int = MAX_ROTATED_FILES) -> None:
    if not target.is_file():
        return
    try:
        if target.stat().st_size < max_bytes:
            return
    except OSError:
        return
    oldest = target.with_name(f'{target.name}.{max_files}')
    try:
        oldest.unlink(missing_ok=True)
    except OSError:
        pass
    for idx in range(max_files - 1, 0, -1):
        src = target.with_name(f'{target.name}.{idx}')
        dst = target.with_name(f'{target.name}.{idx + 1}')
        if src.is_file():
            try:
                os.replace(src, dst)
            except OSError:
                pass
    try:
        os.replace(target, target.with_name(f'{target.name}.1'))
    except OSError:
        pass


def _compact_data(data: dict) -> dict:
    out: dict = {}
    for k, v in data.items():
        if k in _LARGE_TEXT_KEYS and isinstance(v, str):
            out[f'{k}_len'] = len(v)
        elif isinstance(v, dict):
            out[k] = _compact_data(v)
        else:
            out[k] = v
    return out


def log_event(
    source: str,
    category: str,
    event: str,
    *,
    session_id: str = '',
    turn_id: str = '',
    opinion_id: str = '',
    trace_id: str = '',
    data: dict | None = None,
    log_dir: Path | str | None = None,
    level: str | None = None,
) -> bool:
    """Append a structured JSONL trace record (fail-open, never raises or blocks main flow)."""
    try:
        lvl = get_log_level(level)
        if lvl == 'off':
            return False
        if lvl == 'compact' and event == 'hook_noop':
            return False

        d = get_log_dir(log_dir)
        d.mkdir(parents=True, exist_ok=True)
        dir_key = os.path.normcase(str(d))

        now_dt = datetime.now().astimezone()
        safe_src = ''.join(ch for ch in str(source) if ch.isalnum() or ch in '-_') or 'core'
        target = d / f"{now_dt.strftime('%Y%m%d')}-{safe_src}.jsonl"
        payload = _compact_data(data) if (lvl == 'compact' and isinstance(data, dict)) else (dict(data) if isinstance(data, dict) else {})
        record = {
            'ts': now_dt.isoformat(timespec='milliseconds'),
            'ts_ms': int(now_dt.timestamp() * 1000),
            'source': str(source),
            'pid': os.getpid(),
            'category': str(category),
            'event': str(event),
            'session_id': str(session_id or ''),
            'turn_id': str(turn_id or ''),
            'opinion_id': str(opinion_id or ''),
            'trace_id': str(trace_id or ''),
            'data': payload,
        }
        line = json.dumps(record, ensure_ascii=False, default=str) + '\n'

        with _lock:
            if dir_key not in _cleaned_dirs:
                _cleaned_dirs.add(dir_key)
                cleanup_old_logs(d, DEFAULT_RETAIN_DAYS)
            _rotate_if_needed(target, MAX_FILE_BYTES, MAX_ROTATED_FILES)
            with target.open('a', encoding='utf-8') as f:
                f.write(line)
        return True
    except Exception:
        return False
