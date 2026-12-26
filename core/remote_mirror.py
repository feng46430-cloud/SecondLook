"""Cross-machine read-only mirror for SecondLook v2 over official UU Remote (uuyc-cli + uuyc-mux).

Design goals:
- Zero cloud/Drive exposure of Work sessions: live snapshots stay in local %LocalAppData%/SecondLook/mirror-live.json.
- Zero extra LLM tokens on the viewer machine: mirrors opinions/focus/thinking computed by the peer machine.
- PTY-safe framing: 100-column wrapped Base64 frames with explicit seq tokens, immune to 220-col terminal wrapping.
- Lazy lifecycle: starts only when an AGY or Codex window title is missing locally; keeps warm 180s on switch-back; cleans up cleanly.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_BIN_NAMES = ('uuyc-cli.exe', 'uuyc-mux.exe')
_FRAME_RE = re.compile(r'@@SLM_S:(\d+)@@([A-Za-z0-9+/=]+)@@SLM_E:\1@@')

SERVER_IDLE_TIMEOUT_S = 600.0
SERVER_POLL_INTERVAL_S = 0.15
WATCH_FRESH_WINDOW_S = 90.0
MAX_WIRE_OPINIONS = 8
MAX_WIRE_BODY_CHARS = 2800
CLIENT_WARM_IDLE_S = 180.0
CLIENT_PING_INTERVAL_S = 25.0
CLIENT_PONG_TIMEOUT_S = 18.0
CLIENT_PROBE_RETRY_S = 30.0
CLIENT_CAPTURE_INTERVAL_S = 0.12


def default_data_dir() -> Path:
    base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData/Local')
    return Path(base) / 'SecondLook'


def mirror_live_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_data_dir()) / 'mirror-live.json'


def mirror_watch_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_data_dir()) / 'mirror-watch.json'


def atomic_write_json(path: Path, obj: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        fd, tmp_name = tempfile.mkstemp(prefix='.slm-', dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
            os.replace(tmp, path)
            return True
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        return False


def read_json_safe(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig', errors='replace'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def encode_frame(seq: int, payload: dict) -> str:
    """Encode payload into a 100-col wrapped Base64 frame safe for interactive PTY transmission."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    b64 = base64.b64encode(raw).decode('ascii')
    lines = [f'@@SLM_S:{seq}@@']
    for i in range(0, len(b64), 100):
        lines.append(b64[i:i + 100])
    lines.append(f'@@SLM_E:{seq}@@')
    return '\n' + '\n'.join(lines) + '\n'


def extract_frames(captured: str, after_seq: int = -1) -> list[tuple[int, dict]]:
    """Extract and decode all complete frames with seq > after_seq from raw PTY capture text."""
    if not captured:
        return []
    flat = re.sub(r'[\r\n\s]', '', captured)
    by_seq: dict[int, dict] = {}
    for m in _FRAME_RE.finditer(flat):
        seq = int(m.group(1))
        if seq <= after_seq or seq in by_seq:
            continue
        try:
            raw = base64.b64decode(m.group(2).encode('ascii'))
            obj = json.loads(raw.decode('utf-8'))
            if isinstance(obj, dict):
                by_seq[seq] = obj
        except (ValueError, UnicodeDecodeError):
            continue
    return sorted(by_seq.items(), key=lambda x: x[0])


def _raw_title_matches(c: str, t: str) -> bool:
    if not c or not t:
        return False
    if c == t:
        return True
    if len(t) >= 40:
        prefix = t[:48]
        if c.startswith(prefix) or (len(c) >= 40 and t.startswith(c)):
            return True
    if t.endswith(('...', '…')):
        prefix = t.rstrip('.…').strip()
        if len(prefix) >= 12 and c.startswith(prefix):
            return True
    return False


def _title_matches(cand_title: str, target_title: str) -> bool:
    c = (cand_title or '').strip()
    t = (target_title or '').strip()
    if _raw_title_matches(c, t):
        return True
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        import locator  # noqa: E402
        nc = locator.normalize_display_title(c)
        nt = locator.normalize_display_title(t)
    except Exception:
        return False
    return _raw_title_matches(nc, nt)


def match_snapshot_session(snapshot: dict | None, platform: str, title: str) -> dict | None:
    """Find matching active session entry in peer mirror-live.json by platform and title."""
    if not isinstance(snapshot, dict) or not title.strip():
        return None
    sessions = snapshot.get('sessions')
    if not isinstance(sessions, dict):
        return None
    plat = (platform or '').strip()
    exact_hits: list[dict] = []
    fuzzy_hits: list[dict] = []
    for sid, rec in sessions.items():
        if not isinstance(rec, dict):
            continue
        if plat and str(rec.get('platform') or '').strip() != plat:
            continue
        rt = str(rec.get('title') or '').strip()
        if not rt:
            continue
        item = dict(rec)
        item.setdefault('id', sid)
        if rt == title.strip():
            exact_hits.append(item)
        elif _title_matches(rt, title):
            fuzzy_hits.append(item)
    hits = exact_hits or fuzzy_hits
    if not hits:
        return None
    hits.sort(key=lambda x: float(x.get('updated_at') or 0.0), reverse=True)
    return hits[0]


def _compact_session_for_wire(sess: dict | None) -> dict | None:
    """Keep mirrored session compact so a single PTY frame never overflows terminal scrollback."""
    if not isinstance(sess, dict):
        return None
    out = dict(sess)
    raw_ops = out.get('opinions')
    if isinstance(raw_ops, list):
        compact_ops: list[dict] = []
        for op in raw_ops[:MAX_WIRE_OPINIONS]:
            if not isinstance(op, dict):
                continue
            item = dict(op)
            body = str(item.get('body') or '')
            if len(body) > MAX_WIRE_BODY_CHARS:
                item['body'] = body[:MAX_WIRE_BODY_CHARS] + '…'
            compact_ops.append(item)
        out['opinions'] = compact_ops
    return out


def _fallback_session_from_logs(platform: str, title: str, data_dir: Path) -> dict | None:
    """Read-only fallback when mirror-live.json does not yet contain the session."""
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        import locator  # noqa: E402
        found = locator.match_live_thread_for_mirror(platform, title)
    except Exception:
        return None
    if not found:
        return None
    cid = str(found.get('id') or '')
    if not cid:
        return None
    focus = ''
    opinions_by_id: dict[str, dict] = {}
    turn_id = ''
    logs_dir = data_dir / 'logs'
    if logs_dir.is_dir():
        core_logs = sorted(logs_dir.glob('*-core.jsonl'), reverse=True)[:1]
        for lp in core_logs:
            try:
                lines = lp.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError:
                continue
            for line in lines:
                if cid not in line or '"observe_done"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get('session_id') != cid or ev.get('event') != 'observe_done':
                    continue
                d = ev.get('data') or {}
                ev_turn = str(ev.get('turn_id') or '')
                if ev_turn and turn_id and ev_turn != turn_id:
                    # Prune prior-turn observe cards just like OpinionStore.prune_stale_observe
                    opinions_by_id = {k: v for k, v in opinions_by_id.items() if v.get('turn_id') == ev_turn}
                if ev_turn:
                    turn_id = ev_turn
                if d.get('focus'):
                    focus = str(d['focus'])
                act = str(d.get('action') or '')
                oid = str(d.get('opinion_id') or ev.get('opinion_id') or '')
                if act == 'retract':
                    tid_del = str(d.get('target_id') or oid)
                    if tid_del:
                        opinions_by_id.pop(tid_del, None)
                elif act == 'opinion' and oid and d.get('summary'):
                    body = str(d.get('body') or '')
                    lead = body.split('\n', 1)[0].strip() if body else ''
                    phr = str(d.get('draft_phrasing') or d.get('suggested_append') or '')
                    opinions_by_id[oid] = {
                        'opinion_id': oid,
                        'track': 'observe',
                        'origin': str(d.get('origin') or 'main'),
                        'audience': str(d.get('audience') or 'user'),
                        'turn_id': turn_id,
                        'priority': str(d.get('priority') or 'normal'),
                        'stance': str(d.get('stance') or 'aligned'),
                        'revision': str(d.get('revision') or uuid.uuid4().hex[:8]),
                        'summary': str(d.get('summary') or ''),
                        'lead': lead,
                        'body': body,
                        'quotes': list(d.get('quotes') or []),
                        'anchor_rect': None,
                        'draft_phrasing': phr,
                        'suggested_append': phr,
                        'can_adopt': bool(phr),
                        'updated_at': float(ev.get('ts_ms') or 0) / 1000.0,
                    }
    ops = sorted(
        opinions_by_id.values(),
        key=lambda x: (0 if x.get('priority') == 'risk' else 1, -float(x.get('updated_at') or 0.0)),
    )[:MAX_WIRE_OPINIONS]
    return {
        'id': cid,
        'platform': platform,
        'title': str(found.get('title') or title),
        'focus_label': focus,
        'thinking': False,
        'turn_id': turn_id,
        'last_event': '',
        'opinions': ops,
        'updated_at': time.time(),
        'source': 'log_fallback',
    }


def run_server(data_dir: Path | None = None, *, idle_timeout_s: float = SERVER_IDLE_TIMEOUT_S) -> int:
    """Peer-side read-only streamer running inside an isolated uuyc-cli term session."""
    ddir = data_dir or default_data_dir()
    live_p = mirror_live_path(ddir)
    watch_p = mirror_watch_path(ddir)
    host_name = os.environ.get('COMPUTERNAME') or 'PEER'

    cmd_q: queue.Queue[str | None] = queue.Queue()

    def _stdin_reader() -> None:
        try:
            for line in sys.stdin:
                cmd_q.put(line.strip())
        except Exception:
            pass
        finally:
            cmd_q.put(None)

    reader = threading.Thread(target=_stdin_reader, daemon=True)
    reader.start()

    seq = 0

    def _emit(payload: dict) -> None:
        nonlocal seq
        seq += 1
        sys.stdout.write(encode_frame(seq, payload))
        sys.stdout.flush()

    _emit({'kind': 'ready', 'host': host_name, 'ts': time.time()})

    target_platform = ''
    target_title = ''
    last_stat_sig: tuple[int, int] | None = None
    last_payload_hash = ''
    last_activity = time.monotonic()

    def _push_current(force: bool = False) -> None:
        nonlocal last_payload_hash
        if not target_title:
            return
        snap = read_json_safe(live_p)
        matched = match_snapshot_session(snap, target_platform, target_title)
        if matched is None:
            matched = _fallback_session_from_logs(target_platform, target_title, ddir)
        matched = _compact_session_for_wire(matched)
        payload = {
            'kind': 'snapshot',
            'host': host_name,
            'platform': target_platform,
            'query_title': target_title,
            'found': matched is not None,
            'session': matched,
            'ts': time.time(),
        }
        sig_obj = {
            'found': payload['found'],
            'query_title': target_title,
            'session': matched,
        }
        sig_hash = hashlib.sha256(
            json.dumps(sig_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        ).hexdigest()
        if force or sig_hash != last_payload_hash:
            last_payload_hash = sig_hash
            _emit(payload)

    while True:
        now = time.monotonic()
        if now - last_activity > idle_timeout_s:
            _emit({'kind': 'bye', 'reason': 'idle_timeout'})
            return 0
        try:
            cmd = cmd_q.get(timeout=SERVER_POLL_INTERVAL_S)
        except queue.Empty:
            cmd = ''

        if cmd is None:
            return 0

        if cmd:
            last_activity = time.monotonic()
            if cmd == 'QUIT':
                _emit({'kind': 'bye', 'reason': 'quit'})
                return 0
            if cmd == 'PING':
                _emit({'kind': 'pong', 'host': host_name, 'ts': time.time()})
                continue
            if cmd.startswith('WATCH '):
                raw_b64 = cmd[6:].strip()
                try:
                    req = json.loads(base64.b64decode(raw_b64.encode('ascii')).decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(req, dict):
                    target_platform = str(req.get('platform') or 'AGY').strip()
                    target_title = str(req.get('title') or '').strip()
                    last_payload_hash = ''
                    if target_title:
                        # Ask peer CompanionEngine to attach this session as background-only if not already tracked.
                        atomic_write_json(watch_p, {
                            'platform': target_platform,
                            'title': target_title,
                            'ts': time.time(),
                        })
                        _push_current(force=True)
                continue

        if target_title:
            try:
                st = live_p.stat()
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
            if sig != last_stat_sig:
                last_stat_sig = sig
                _push_current(force=False)


# ---- Viewer-side UU Remote discovery & persistent mirror client ----

def _has_bins(directory: Path) -> bool:
    return directory.is_dir() and all((directory / name).is_file() for name in _BIN_NAMES)


def _probe_bin_from_running_processes() -> list[Path]:
    found: list[Path] = []
    if os.name != 'nt':
        return found
    ps_cmd = (
        '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; '
        'Get-CimInstance Win32_Process | '
        "Where-Object { $_.Name -match '^GameViewer' -and $_.ExecutablePath } | "
        'Select-Object -ExpandProperty ExecutablePath -Unique'
    )
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        r = subprocess.run(
            ['powershell', '-NoProfile', '-Command', ps_cmd],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=8, creationflags=FLAGS,
        )
        for line in (r.stdout or '').splitlines():
            p = Path(line.strip())
            if not p.name:
                continue
            for cand in (p.parent, p.parent / 'bin'):
                if _has_bins(cand) and cand not in found:
                    found.append(cand)
    return found


def find_gameviewer_bin(env_override: str | None = None) -> Path | None:
    cands: list[Path] = []
    raw_env = env_override if env_override is not None else os.environ.get('UU_REMOTE_BIN', '')
    if raw_env.strip():
        p = Path(raw_env.strip())
        cands.extend([p, p / 'bin'] if p.is_dir() else [p.parent])
    which_cli = shutil.which('uuyc-cli')
    if which_cli:
        cands.append(Path(which_cli).resolve().parent)
    cands.extend(_probe_bin_from_running_processes())
    for env_key in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        base = os.environ.get(env_key)
        if base:
            cands.append(Path(base) / 'NetEase' / 'GameViewer' / 'bin')
            cands.append(Path(base) / 'GameViewer' / 'bin')
    for d in cands:
        if _has_bins(d):
            return d
    return None


def list_online_devices(bin_dir: Path) -> list[dict]:
    try:
        r = subprocess.run(
            [str(bin_dir / 'uuyc-cli.exe'), 'device', 'list'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=10, creationflags=FLAGS,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    out: list[dict] = []
    for line in (r.stdout or '').splitlines():
        m = re.match(r'^\s*(.+?)\s+\(([a-z0-9]+)\)\s*:\s*(\S+)\s*$', line.strip(), re.I)
        if m and m.group(3).lower() == 'online':
            out.append({'name': m.group(1).strip(), 'id': m.group(2), 'status': 'online'})
    return out


class RemoteMirrorClient:
    """Lazy, single-channel persistent mirror client backed by uuyc-mux + uuyc-cli."""

    def __init__(
        self,
        on_event,
        *,
        device_override: str | None = None,
        warm_idle_s: float = CLIENT_WARM_IDLE_S,
    ) -> None:
        self._on_event = on_event
        self._device_override = (device_override or os.environ.get('SECONDLOOK_MIRROR_DEVICE', '')).strip() or None
        self._warm_idle_s = float(warm_idle_s)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._desired_active = False
        self._desired_platform = ''
        self._desired_title = ''
        self._desired_gen = 0
        self._inactive_since = 0.0

        self._bin_dir: Path | None = None
        self._dev_id = ''
        self._dev_name = ''
        self._ns = ''
        self._sess = ''
        self._connected = False
        self._last_seq = -1
        self._sent_gen = -1
        self._last_ping_at = 0.0
        self._last_rx_at = 0.0
        self._next_probe_at = 0.0

    @staticmethod
    def is_disabled() -> bool:
        return os.environ.get('SECONDLOOK_MIRROR_OFF', '').strip() == '1'

    def watch(self, platform: str, title: str) -> None:
        if self.is_disabled():
            return
        plat = (platform or '').strip()
        ttl = (title or '').strip()
        if not ttl:
            self.pause()
            return
        with self._lock:
            changed = (not self._desired_active) or self._desired_platform != plat or self._desired_title != ttl
            self._desired_active = True
            self._desired_platform = plat
            self._desired_title = ttl
            self._inactive_since = 0.0
            if changed:
                self._desired_gen += 1
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run_loop, name='SecondLookRemoteMirror', daemon=True)
                self._thread.start()
        self._wake.set()

    def pause(self) -> None:
        with self._lock:
            if self._desired_active:
                self._desired_active = False
                self._inactive_since = time.monotonic()
        self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=4.0)
        self._teardown_channel()

    def _emit_cb(self, ev: dict) -> None:
        try:
            self._on_event(ev)
        except Exception:
            pass

    def _send_line(self, line: str) -> bool:
        if not self._bin_dir or not self._ns or not self._sess:
            return False
        mux = str(self._bin_dir / 'uuyc-mux.exe')
        try:
            for i in range(0, len(line), 60):
                subprocess.run(
                    [mux, '-L', self._ns, 'send-keys', '-t', self._sess, '-l', line[i:i + 60]],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=8, creationflags=FLAGS,
                )
                if len(line) > 60:
                    time.sleep(0.02)
            subprocess.run(
                [mux, '-L', self._ns, 'send-keys', '-t', self._sess, 'Enter'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=8, creationflags=FLAGS,
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def _capture(self, lines: int = 900) -> str | None:
        if not self._bin_dir or not self._ns or not self._sess:
            return None
        mux = str(self._bin_dir / 'uuyc-mux.exe')
        try:
            r = subprocess.run(
                [mux, '-L', self._ns, 'capture-pane', '-t', self._sess, '-p', '-S', f'-{lines}'],
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=8, creationflags=FLAGS,
            )
            if r.returncode != 0:
                return None
            return r.stdout or ''
        except (OSError, subprocess.SubprocessError):
            return None

    def _teardown_channel(self) -> None:
        bdir = self._bin_dir
        ns = self._ns
        sess = self._sess
        dev_id = self._dev_id
        was_connected = self._connected
        self._connected = False
        self._ns = ''
        self._sess = ''
        self._last_seq = -1
        self._sent_gen = -1
        if bdir and ns and sess:
            mux = str(bdir / 'uuyc-mux.exe')
            cli = str(bdir / 'uuyc-cli.exe')
            if was_connected:
                with contextlib.suppress(Exception):
                    subprocess.run(
                        [mux, '-L', ns, 'send-keys', '-t', sess, '-l', 'QUIT'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=4, creationflags=FLAGS,
                    )
                    subprocess.run(
                        [mux, '-L', ns, 'send-keys', '-t', sess, 'Enter'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=4, creationflags=FLAGS,
                    )
                    time.sleep(0.2)
            with contextlib.suppress(Exception):
                subprocess.run(
                    [mux, '-L', ns, 'kill-server'],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=6, creationflags=FLAGS,
                )
            if dev_id:
                with contextlib.suppress(Exception):
                    subprocess.run(
                        [cli, 'term', '-d', dev_id, 'kill', sess],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=6, creationflags=FLAGS,
                    )

    def _connect(self) -> bool:
        bdir = find_gameviewer_bin()
        if not bdir:
            self._emit_cb({'kind': 'unavailable', 'reason': 'no_uu_remote'})
            return False
        online = list_online_devices(bdir)
        dev: dict | None = None
        if self._device_override:
            for d in online:
                if d['id'].casefold() == self._device_override.casefold() or d['name'].casefold() == self._device_override.casefold():
                    dev = d
                    break
        elif len(online) == 1:
            dev = online[0]
        if not dev:
            self._emit_cb({'kind': 'unavailable', 'reason': 'no_online_peer'})
            return False

        self._bin_dir = bdir
        self._dev_id = dev['id']
        self._dev_name = dev['name']
        host_raw = os.environ.get('COMPUTERNAME') or 'local'
        host_slug = re.sub(r'[^a-z0-9]+', '_', host_raw.lower()).strip('_')[:18] or 'local'
        # Fixed per-host session name so forced kill/redeploy cleanly reclaims any prior orphan without touching user terminals.
        self._ns = f'slm_{host_slug}'
        self._sess = f'slm_{host_slug}'
        self._last_seq = -1
        self._sent_gen = -1

        cli = str(bdir / 'uuyc-cli.exe')
        mux = str(bdir / 'uuyc-mux.exe')
        with contextlib.suppress(Exception):
            subprocess.run([mux, '-L', self._ns, 'kill-server'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, creationflags=FLAGS)
        with contextlib.suppress(Exception):
            subprocess.run([cli, 'term', '-d', self._dev_id, 'kill', self._sess], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, creationflags=FLAGS)
        self._emit_cb({'kind': 'connecting', 'host': self._dev_name})
        try:
            subprocess.run(
                [
                    mux, '-L', self._ns, 'new-session', '-d', '-s', self._sess,
                    '-x', '220', '-y', '60', '--',
                    cli, 'term', '-d', self._dev_id, 'new', self._sess, '--shell', 'powershell',
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, creationflags=FLAGS,
            )
            with contextlib.suppress(Exception):
                subprocess.run(
                    [mux, '-L', self._ns, 'set-option', '-t', self._sess, 'history-limit', '8000'],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, creationflags=FLAGS,
                )
        except (OSError, subprocess.SubprocessError):
            self._teardown_channel()
            return False

        # Wait for PowerShell prompt
        t0 = time.monotonic()
        prompt_ok = False
        while not self._stop.is_set() and time.monotonic() - t0 < 15.0:
            cap = self._capture(60)
            if cap is None:
                break
            if re.search(r'PS\s+[A-Z]:\\.*>', cap):
                prompt_ok = True
                break
            time.sleep(0.1)
        if not prompt_ok:
            self._teardown_channel()
            self._emit_cb({'kind': 'disconnected', 'reason': 'prompt_timeout'})
            return False

        # Launch remote mirror server with a compact, machine-agnostic command
        launch = (
            '$p="$env:LOCALAPPDATA\\SecondLook\\app-v2\\core\\remote_mirror.py";'
            'if(Test-Path $p){ai-python -I -B -X utf8 $p --serve}'
            'else{Write-Output "__SL_MISSING_REMOTE_MIRROR__"}'
        )
        if not self._send_line(launch):
            self._teardown_channel()
            return False

        # Wait for ready frame
        t1 = time.monotonic()
        while not self._stop.is_set() and time.monotonic() - t1 < 12.0:
            cap = self._capture(120)
            if cap is None:
                break
            frames = extract_frames(cap, after_seq=self._last_seq)
            for seq_num, obj in frames:
                self._last_seq = max(self._last_seq, seq_num)
                if obj.get('kind') == 'ready':
                    self._connected = True
                    now = time.monotonic()
                    self._last_rx_at = now
                    self._last_ping_at = now
                    self._emit_cb({'kind': 'connected', 'host': str(obj.get('host') or self._dev_name)})
                    return True
            time.sleep(0.08)

        self._teardown_channel()
        self._emit_cb({'kind': 'disconnected', 'reason': 'server_start_timeout'})
        return False

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                active = self._desired_active
                plat = self._desired_platform
                title = self._desired_title
                gen = self._desired_gen
                inactive_since = self._inactive_since

            now = time.monotonic()
            if not active:
                if self._connected and inactive_since > 0 and (now - inactive_since >= self._warm_idle_s):
                    self._teardown_channel()
                    self._emit_cb({'kind': 'disconnected', 'reason': 'idle_closed'})
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue

            if not self._connected:
                if now < self._next_probe_at:
                    self._wake.wait(timeout=0.5)
                    self._wake.clear()
                    continue
                if not self._connect():
                    self._next_probe_at = time.monotonic() + CLIENT_PROBE_RETRY_S
                    continue

            if gen != self._sent_gen and title:
                req_b64 = base64.b64encode(
                    json.dumps({'platform': plat, 'title': title}, ensure_ascii=False).encode('utf-8')
                ).decode('ascii')
                if not self._send_line(f'WATCH {req_b64}'):
                    self._teardown_channel()
                    self._emit_cb({'kind': 'disconnected', 'reason': 'send_failed'})
                    self._next_probe_at = time.monotonic() + 3.0
                    continue
                self._sent_gen = gen

            cap = self._capture(900)
            if cap is None:
                self._teardown_channel()
                self._emit_cb({'kind': 'disconnected', 'reason': 'pane_lost'})
                self._next_probe_at = time.monotonic() + 3.0
                continue

            frames = extract_frames(cap, after_seq=self._last_seq)
            for seq_num, obj in frames:
                self._last_seq = max(self._last_seq, seq_num)
                self._last_rx_at = time.monotonic()
                kind = obj.get('kind')
                if kind == 'bye':
                    self._teardown_channel()
                    self._emit_cb({'kind': 'disconnected', 'reason': str(obj.get('reason') or 'peer_bye')})
                    break
                if kind == 'snapshot':
                    self._emit_cb(obj)

            if not self._connected:
                continue

            now = time.monotonic()
            if now - self._last_ping_at >= CLIENT_PING_INTERVAL_S:
                self._last_ping_at = now
                if not self._send_line('PING'):
                    self._teardown_channel()
                    self._emit_cb({'kind': 'disconnected', 'reason': 'ping_send_failed'})
                    self._next_probe_at = time.monotonic() + 3.0
                    continue
            elif now - self._last_rx_at >= CLIENT_PING_INTERVAL_S + CLIENT_PONG_TIMEOUT_S:
                self._teardown_channel()
                self._emit_cb({'kind': 'disconnected', 'reason': 'heartbeat_timeout'})
                self._next_probe_at = time.monotonic() + 3.0
                continue

            self._wake.wait(timeout=CLIENT_CAPTURE_INTERVAL_S)
            self._wake.clear()

        self._teardown_channel()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='SecondLook v2 cross-machine read-only mirror')
    ap.add_argument('--serve', action='store_true', help='Run peer-side read-only snapshot streamer')
    ap.add_argument('--data-dir', default='', help='Override SecondLook local data directory')
    args = ap.parse_args(argv)
    if args.serve:
        ddir = Path(args.data_dir) if args.data_dir else None
        return run_server(ddir)
    ap.print_help()
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
