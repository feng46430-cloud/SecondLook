"""Isolated read-only Codex and AGY persistent companion channels."""
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import tomllib
import uuid

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import locator
import surge_models
import trace_log

AGY_IDLE_TIMEOUT_S = 90
AGY_ASK_IDLE_TIMEOUT_S = 180
AGY_MAX_TURN_TIMEOUT_S = 360
AGY_TURN_TIMEOUT_S = AGY_IDLE_TIMEOUT_S
CODEX_IDLE_TIMEOUT_S = 90
CODEX_ASK_IDLE_TIMEOUT_S = 180
OPENAI_TURN_TIMEOUT_S = 120
_STREAM_READ_LIMIT = 32 * 1024 * 1024
_MAX_JSON_LINE_BYTES = 128 * 1024 * 1024
_RPC_ID_HEAD_RE = re.compile(rb'"id"\s*:\s*(\d+)')


def _extract_rpc_id_from_head(head: bytes) -> int | None:
    m = _RPC_ID_HEAD_RE.search(head)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


async def _iter_json_lines(
    stream: asyncio.StreamReader,
    *,
    provider: str,
    max_line_bytes: int = _MAX_JSON_LINE_BYTES,
    on_oversized=None,
):
    """Yield complete newline-delimited JSON lines even above StreamReader's buffer limit."""
    while True:
        try:
            line = await stream.readuntil(b'\n')
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                yield exc.partial
            return
        except asyncio.LimitOverrunError as exc:
            first = await stream.read(exc.consumed)
            if not first:
                return
            head_preview = first[:512]
            total_bytes = len(first)
            oversized = total_bytes > max_line_bytes
            buf = None if oversized else bytearray(first)
            saw_eof = False
            while True:
                try:
                    chunk = await stream.readuntil(b'\n')
                    total_bytes += len(chunk)
                    if not oversized:
                        if total_bytes > max_line_bytes:
                            oversized = True
                            buf = None
                        elif buf is not None:
                            buf.extend(chunk)
                    break
                except asyncio.IncompleteReadError as inc:
                    chunk = inc.partial
                    total_bytes += len(chunk)
                    if not oversized:
                        if total_bytes > max_line_bytes:
                            oversized = True
                            buf = None
                        elif buf is not None:
                            buf.extend(chunk)
                    saw_eof = True
                    break
                except asyncio.LimitOverrunError as ov:
                    chunk = await stream.read(ov.consumed)
                    if not chunk:
                        saw_eof = True
                        break
                    total_bytes += len(chunk)
                    if not oversized:
                        if total_bytes > max_line_bytes:
                            oversized = True
                            buf = None
                        elif buf is not None:
                            buf.extend(chunk)
            if oversized:
                trace_log.log_event(
                    'core', 'channel', 'channel_oversized_line',
                    data={
                        'provider': provider,
                        'bytes': total_bytes,
                        'head': head_preview.decode('utf-8', errors='replace'),
                    },
                )
                if on_oversized is not None:
                    on_oversized(head_preview, total_bytes)
            elif buf is not None:
                yield bytes(buf)
            if saw_eof:
                return
            continue
        if not line:
            return
        yield line

CODEX_OFF = (
    'hooks', 'plugins', 'apps', 'memories', 'browser_use',
    'shell_tool', 'unified_exec', 'shell_snapshot', 'multi_agent', 'multi_agent_v2',
    'sleep_tool', 'image_generation', 'browser_use_external',
    'browser_use_full_cdp_access', 'browser_annotation_api', 'computer_use',
    'in_app_browser', 'in_app_chat', 'in_app_dictation', 'in_app_local_automation',
    'in_app_voice', 'in_app_updates',
    'code_mode_host_output_truncation', 'code_mode_interrupt', 'goals',
    'guardian_approval', 'guardian_include_additional_context',
    'guardian_reuse_parent_compaction', 'skill_search', 'skill_mcp_dependency_install',
    'tool_suggest', 'view_image', 'remote_plugin', 'plugin_sharing',
    'deferred_tool_world_state', 'workspace_dependencies', 'write_stdin_approval',
    'unified_exec_tty', 'compaction_image_budget', 'unified_image_budget',
    'content_item_kinds', 'daemon_auto_start', 'cli_daybreak', 'incremental_tools',
    'mentions_v2', 'untrusted_as_tool_output', 'auth_elicitation',
    'tool_call_mcp_elicitation', 'prediction_preserve_parent_tools',
    'retain_client_tool_outputs',
)
_AGY_DENY = {'permissions': {'deny': ['command(*)', 'write_file(*)', 'edit_file(*)']}}
_AGY_RO_NATIVE_TOOLS = ('read_file', 'search_web', 'read_url', 'read_url_content')
_SERENA_SERVER_NAME = 'serena'
_SERENA_RO_TOOLS = (
    'initial_instructions', 'activate_project', 'list_dir', 'find_file', 'read_file',
    'search_for_pattern', 'get_symbols_overview', 'find_symbol',
    'find_referencing_symbols', 'find_declaration', 'find_implementations',
    'get_diagnostics_for_file', 'get_diagnostics_for_symbol',
)
_FS_SERVER_NAME = 'filesystem'
_CONTEXT7_SERVER_NAME = 'context7'
_CONTEXT7_URL = 'https://mcp.context7.com/mcp'
_GIT_SERVER_NAME = 'git'
_GIT_MCP_ENV: dict[str, str] = {'GIT_READ_ONLY': 'true', 'DO_NOT_TRACK': '1'}
_LOCAL_TOOLS_SERVER_NAME = 'local-tools'

# Unified switchable MCP read-only gate (single source of truth across Codex / AGY / OpenAICompat):
# - None: server itself enforces read-only at startup (all tools on that server are allowed, no redundant whitelist).
# - tuple[str, ...]: gate ON — only listed tool names are allowed (for any future MCP lacking a native read-only lock).
_MCP_RO_GATES: dict[str, tuple[str, ...] | None] = {
    _SERENA_SERVER_NAME: None,       # server-locked via --context serena-ro.yml (fixed_tools)
    _FS_SERVER_NAME: None,           # server-locked via --read-only --confine-roots
    _CONTEXT7_SERVER_NAME: None,     # inherently read-only
    _GIT_SERVER_NAME: None,          # server-locked via GIT_READ_ONLY=true (@cyanheads/git-mcp-server)
    _LOCAL_TOOLS_SERVER_NAME: None,  # inherently read-only
}


def _mcp_gate_tools(server_name: str) -> list[str] | None:
    """Return allowed tool names when a server's internal read-only gate is ON, or None when OFF."""
    gate = _MCP_RO_GATES.get(server_name)
    return list(gate) if gate is not None else None


def _mcp_tool_allowed(server_name: str, tool_name: str) -> bool:
    """Check a mounted MCP tool call against the unified switchable read-only gate."""
    if server_name not in _MCP_RO_GATES:
        return False
    gate = _MCP_RO_GATES[server_name]
    return True if gate is None else (tool_name in gate)


def _serena_home_dir(work_dir: str) -> str:
    """Create an isolated SERENA_HOME so read-only inspection never mutates global config or uninitialized repos."""
    sh = Path(work_dir) / 'serena_home'
    sh.mkdir(parents=True, exist_ok=True)
    cfg = sh / 'serena_config.yml'
    if not cfg.is_file():
        proj_loc = (sh / 'projects' / '$projectFolderName').as_posix()
        cfg.write_text(
            'web_dashboard: false\n'
            'web_dashboard_open_on_launch: false\n'
            f'project_serena_folder_location: {json.dumps(proj_loc)}\n'
            'projects: []\n',
            encoding='utf-8',
        )
    return str(sh)


def _serena_mcp_args(work_dir: str) -> list[str]:
    ctx_path = Path(work_dir) / 'serena-ro.yml'
    if not ctx_path.is_file():
        ctx_path.write_text(
            'description: SecondLook read-only code inspection context\n'
            'prompt: Read-only code inspection.\n'
            'fixed_tools:\n' + ''.join(f'  - {t}\n' for t in _SERENA_RO_TOOLS),
            encoding='utf-8',
        )
    return [
        'start-mcp-server',
        '--context', str(ctx_path),
        '--agent-interface', 'tools',
        '--mode', 'no-memories',
        '--mode', 'no-onboarding',
        '--enable-web-dashboard', 'false',
        '--open-web-dashboard', 'false',
    ]


def _find_filesystem_mcp() -> tuple[str, str]:
    node_exe = shutil.which('node')
    if not node_exe:
        raise FileNotFoundError('node executable not found on PATH')
    cands: list[Path] = []
    appdata = os.environ.get('APPDATA') or ''
    if appdata:
        cands.append(Path(appdata) / 'npm' / 'node_modules' / '@modelcontextprotocol' / 'server-filesystem' / 'dist' / 'index.js')
    bin_hit = shutil.which('mcp-server-filesystem')
    if bin_hit:
        cands.append(Path(bin_hit).resolve().parent / 'node_modules' / '@modelcontextprotocol' / 'server-filesystem' / 'dist' / 'index.js')
    for cand in cands:
        if cand.is_file():
            return node_exe, str(cand)
    raise FileNotFoundError('@modelcontextprotocol/server-filesystem dist/index.js not found')


def _filesystem_mcp_spec() -> tuple[str, list[str]]:
    node_exe, index_js = _find_filesystem_mcp()
    spill_dir = surge_models.default_spill_dir()
    spill_dir.mkdir(parents=True, exist_ok=True)
    roots = [str(spill_dir)]
    if not os.environ.get('SECONDLOOK_SPILL_DIR'):
        for raw_extra in (os.environ.get('SECONDLOOK_EXTRA_FS_ROOTS') or '').split(os.pathsep):
            p_extra = Path(raw_extra.strip()) if raw_extra.strip() else None
            if p_extra is not None and p_extra.is_dir():
                roots.append(str(p_extra))
    return node_exe, [index_js, '--read-only', '--confine-roots', *roots]


_AGY_OBSERVER_AGENT_NAME = 'observer'
_AGY_OBSERVER_AGENT_MD = (
    '---\n'
    'name: observer\n'
    'description: Isolated read-only companion channel with Serena, Filesystem, Context7, Git, Local-Tools MCP, and read-only web lookup\n'
    '---\n'
    '你运行在只读隔离通道中，仅允许按契约调用挂载的 serena、filesystem、context7、git、local-tools 只读 MCP 工具，以及只读原生工具（read_file / search_web / read_url_content）；'
    '严禁尝试文件写入、命令执行或未授权操作。\n'
)
_AGY_TRANSIENT = ('plan model not specified', 'failed to construct executor')
_AGY_INLINE_ERROR_RE = re.compile(r'^\s*⚠\s*(.+)', re.S)


class AgyChannelError(RuntimeError):
    """Raised when AGY ACP returns an inline upstream protocol error instead of model output."""

    def __init__(self, message: str, *, channel_reset: bool = False, already_reset: bool = False) -> None:
        super().__init__(message)
        self.channel_reset = channel_reset
        self.already_reset = already_reset


def _format_rpc_error(raw_err) -> str:
    if isinstance(raw_err, dict):
        code = str(raw_err.get('codexErrorInfo') or raw_err.get('code') or '').strip()
        msg = ' '.join(str(raw_err.get('message') or '').split())
        if msg:
            return f'[{code}] {msg}' if code else msg
    return ' '.join(str(raw_err or '').split()) or 'channel_error'


def _cleanup_tempdir(td: tempfile.TemporaryDirectory | None) -> None:
    if td is None:
        return
    try:
        td.cleanup()
    except OSError:
        shutil.rmtree(td.name, ignore_errors=True)


def _extract_agy_inline_error(text: str, usage: dict | None) -> str | None:
    if usage:
        return None
    m = _AGY_INLINE_ERROR_RE.match(str(text or ''))
    if not m:
        return None
    return ' '.join(m.group(1).strip().split()) or 'AGY 上游返回空用量错误'


def _int_usage_dict(raw) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


def _image_to_data_url(item: dict) -> tuple[str, str, str] | None:
    """Encode an image item to (mime, base64_data, data_url) with no size cap."""
    kind = item.get('kind')
    ref = str(item.get('ref') or '').strip()
    mime = str(item.get('mime') or 'image/png')
    if not ref:
        return None
    if kind == 'data_url' and ref.startswith('data:image/') and ',' in ref:
        head, b64 = ref.split(',', 1)
        mime = head[5:].split(';', 1)[0] or mime
        return (mime, b64, ref)
    if kind == 'local_file':
        try:
            p = Path(ref)
            if not p.is_file():
                return None
            raw = p.read_bytes()
        except OSError:
            return None
        ext = p.suffix.lower().lstrip('.')
        mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif', 'png': 'image/png'}.get(ext, mime)
        b64 = base64.b64encode(raw).decode('ascii')
        return (mime, b64, f'data:{mime};base64,{b64}')
    return None


def _find_serena() -> str:
    hit = shutil.which('serena')
    if hit:
        return hit
    cand = Path.home() / '.local' / 'bin' / 'serena.exe'
    if cand.is_file():
        return str(cand)
    raise FileNotFoundError('serena executable not found on PATH or ~/.local/bin/serena.exe')


def _git_mcp_spec() -> tuple[str, list[str], dict[str, str]] | None:
    """Resolve local @cyanheads/git-mcp-server (read-only via GIT_READ_ONLY=true); never falls back to host git MCP."""
    node_exe = shutil.which('node')
    if not node_exe:
        return None
    cands: list[Path] = []
    appdata = os.environ.get('APPDATA') or ''
    if appdata:
        cands.append(Path(appdata) / 'npm' / 'node_modules' / '@cyanheads' / 'git-mcp-server' / 'dist' / 'index.js')
    bin_hit = shutil.which('git-mcp-server')
    if bin_hit:
        cands.append(Path(bin_hit).resolve().parent / 'node_modules' / '@cyanheads' / 'git-mcp-server' / 'dist' / 'index.js')
    for cand in cands:
        if cand.is_file():
            return node_exe, [str(cand)], dict(_GIT_MCP_ENV)
    return None


def _local_tools_mcp_spec() -> tuple[str, list[str]] | None:
    """Resolve the existing local-tools MCP stdio command from host AGY/Codex configs (no hardcoded paths)."""
    def _valid(cmd: str, args: list[str]) -> tuple[str, list[str]] | None:
        script_arg = next((a for a in args if a.lower().endswith('.py')), '')
        if cmd and Path(cmd).is_file() and script_arg and Path(script_arg).is_file():
            return cmd, args
        return None

    cfg_path = Path.home() / '.gemini' / 'config' / 'mcp_config.json'
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            srv = (cfg.get('mcpServers') or {}).get(_LOCAL_TOOLS_SERVER_NAME) if isinstance(cfg, dict) else None
            if isinstance(srv, dict):
                raw_args = srv.get('args')
                args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
                if hit := _valid(str(srv.get('command') or '').strip(), args):
                    return hit
        except (OSError, ValueError):
            pass
    try:
        cdx_cfg = locator.codex_home() / 'config.toml'
    except Exception:
        cdx_cfg = None
    if cdx_cfg is not None and cdx_cfg.is_file():
        try:
            with cdx_cfg.open('rb') as fp:
                srv = (tomllib.load(fp).get('mcp_servers') or {}).get(_LOCAL_TOOLS_SERVER_NAME)
            if isinstance(srv, dict):
                raw_args = srv.get('args')
                args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
                if hit := _valid(str(srv.get('command') or '').strip(), args):
                    return hit
        except (OSError, ValueError):
            pass
    return None


class CodexChannel:
    """Isolated read-only codex app-server persistent companion channel."""

    def __init__(self, codex_profile: str | None = None) -> None:
        self.profile = codex_profile
        self.work_dir = tempfile.TemporaryDirectory(prefix='slv3-codex-')
        self.proc = self.rtask = None
        self._nid = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._events: dict[str, asyncio.Queue] = {}
        self._thread_totals: dict[str, dict[str, int]] = {}
        self._open_threads: set[str] = set()
        self._start_lock: asyncio.Lock | None = None
        self._start_lock_loop: asyncio.AbstractEventLoop | None = None
        self._initialized = False

    def _get_start_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._start_lock is None or self._start_lock_loop is not loop:
            self._start_lock = asyncio.Lock()
            self._start_lock_loop = loop
        return self._start_lock

    async def start(self) -> None:
        async with self._get_start_lock():
            if self.proc and self.proc.returncode is None and self._initialized:
                return
            if self.rtask:
                self.rtask.cancel()
                self.rtask = None
            if self.proc and self.proc.returncode is None:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
            self._initialized = False
            self._thread_totals.clear()
            self._fail_pending('channel_restarting')
            home = locator.codex_home(self.profile)
            cmd = [locator.codex_cli_path(), 'app-server', '--listen', 'stdio://', '--enable', 'omit_skill_descriptions',
                   '-c', 'web_search="live"', '-c', 'notify=[]', '-c', 'analytics.enabled=false',
                   '-c', 'features.skip_host_skill_discovery=true', '-c', 'project_doc_max_bytes=0']
            for feat in CODEX_OFF:
                cmd += ['--disable', feat]
            cfg = home / 'config.toml'
            if cfg.is_file():
                with cfg.open('rb') as fp:
                    for name in tomllib.load(fp).get('mcp_servers', {}):
                        if name not in (_SERENA_SERVER_NAME, _FS_SERVER_NAME, _CONTEXT7_SERVER_NAME, _GIT_SERVER_NAME, _LOCAL_TOOLS_SERVER_NAME) and re.fullmatch(r'[a-zA-Z0-9_-]+', name):
                            cmd += ['-c', f'mcp_servers.{name}.enabled=false']
            serena_exe = _find_serena()
            serena_home = _serena_home_dir(self.work_dir.name)
            fs_cmd, fs_args = _filesystem_mcp_spec()
            git_spec = _git_mcp_spec()
            lt_spec = _local_tools_mcp_spec()
            sqlite_dir = Path(self.work_dir.name) / 'codex_sqlite'
            sqlite_dir.mkdir(parents=True, exist_ok=True)

            def _append_gate(srv_name: str) -> None:
                gate = _mcp_gate_tools(srv_name)
                if gate is not None:
                    cmd.extend(['-c', f'mcp_servers.{srv_name}.enabled_tools={json.dumps(gate)}'])

            cmd += [
                '-c', f'sqlite_home={json.dumps(sqlite_dir.as_posix())}',
                '-c', f'mcp_servers.{_SERENA_SERVER_NAME}.enabled=true',
                '-c', f'mcp_servers.{_SERENA_SERVER_NAME}.command={json.dumps(serena_exe)}',
                '-c', f'mcp_servers.{_SERENA_SERVER_NAME}.args={json.dumps(_serena_mcp_args(self.work_dir.name))}',
                '-c', f'mcp_servers.{_SERENA_SERVER_NAME}.env.SERENA_HOME={json.dumps(serena_home)}',
            ]
            _append_gate(_SERENA_SERVER_NAME)
            cmd += [
                '-c', f'mcp_servers.{_FS_SERVER_NAME}.enabled=true',
                '-c', f'mcp_servers.{_FS_SERVER_NAME}.command={json.dumps(fs_cmd)}',
                '-c', f'mcp_servers.{_FS_SERVER_NAME}.args={json.dumps(fs_args)}',
            ]
            _append_gate(_FS_SERVER_NAME)
            cmd += [
                '-c', f'mcp_servers.{_CONTEXT7_SERVER_NAME}.enabled=true',
                '-c', f'mcp_servers.{_CONTEXT7_SERVER_NAME}.url={json.dumps(_CONTEXT7_URL)}',
            ]
            _append_gate(_CONTEXT7_SERVER_NAME)
            if git_spec is not None:
                git_cmd, git_args, git_env = git_spec
                cmd += [
                    '-c', f'mcp_servers.{_GIT_SERVER_NAME}.enabled=true',
                    '-c', f'mcp_servers.{_GIT_SERVER_NAME}.command={json.dumps(git_cmd)}',
                    '-c', f'mcp_servers.{_GIT_SERVER_NAME}.args={json.dumps(git_args)}',
                ]
                for k, v in git_env.items():
                    cmd += ['-c', f'mcp_servers.{_GIT_SERVER_NAME}.env.{k}={json.dumps(v)}']
                _append_gate(_GIT_SERVER_NAME)
            else:
                cmd += ['-c', f'mcp_servers.{_GIT_SERVER_NAME}.enabled=false']
                trace_log.log_event('core', 'channel', 'git_mcp_unavailable', data={'provider': 'Codex'})
            if lt_spec is not None:
                lt_cmd, lt_args = lt_spec
                cmd += [
                    '-c', f'mcp_servers.{_LOCAL_TOOLS_SERVER_NAME}.enabled=true',
                    '-c', f'mcp_servers.{_LOCAL_TOOLS_SERVER_NAME}.command={json.dumps(lt_cmd)}',
                    '-c', f'mcp_servers.{_LOCAL_TOOLS_SERVER_NAME}.args={json.dumps(lt_args)}',
                ]
                _append_gate(_LOCAL_TOOLS_SERVER_NAME)
            else:
                cmd += ['-c', f'mcp_servers.{_LOCAL_TOOLS_SERVER_NAME}.enabled=false']
                trace_log.log_event('core', 'channel', 'local_tools_mcp_unavailable', data={'provider': 'Codex'})
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=_STREAM_READ_LIMIT,
                cwd=self.work_dir.name,
                env={**locator.clean_child_env(home), 'SECONDLOOK_COMPANION': '1', 'SERENA_HOME': serena_home},
            )
            self.proc = proc
            rtask = asyncio.create_task(self._read(proc))
            self.rtask = rtask
            try:
                await self._call('initialize', clientInfo={'name': 'secondlook-v3', 'title': 'SecondLook', 'version': '3.1'}, capabilities={'experimentalApi': True})
                self._send({'method': 'initialized', 'params': {}})
                self._initialized = True
            except BaseException:
                self._initialized = False
                rtask.cancel()
                if self.rtask is rtask:
                    self.rtask = None
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), 2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                if self.proc is proc:
                    self.proc = None
                    self._fail_pending('channel_init_failed')
                raise

    @staticmethod
    def _send_to(target, msg: dict) -> None:
        if target is None or getattr(target, 'stdin', None) is None:
            return
        try:
            target.stdin.write((json.dumps({'jsonrpc': '2.0', **msg}, ensure_ascii=False) + '\n').encode('utf-8'))
        except Exception:
            pass

    def _send(self, msg: dict) -> None:
        self._send_to(self.proc, msg)

    def _fail_pending(self, reason: str = 'channel_closed') -> None:
        err = RuntimeError(reason)
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(err)
        for q in list(self._events.values()):
            try:
                q.put_nowait(('__channel_closed__', {'reason': reason}))
            except Exception:
                pass

    async def _call(self, method: str, timeout: float = 30.0, **params) -> dict:
        rid = self._nid; self._nid += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        self._send({'id': rid, 'method': method, 'params': params})
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def _read(self, proc=None) -> None:
        target = proc or self.proc
        if target is None or target.stdout is None:
            return
        def _fail_oversized(head: bytes, total_bytes: int) -> None:
            rid = _extract_rpc_id_from_head(head)
            if rid is not None and (fut := self._pending.pop(rid, None)) and not fut.done():
                fut.set_exception(RuntimeError(f'Codex oversized JSON-RPC response ({total_bytes} bytes)'))
        try:
            async for line in _iter_json_lines(target.stdout, provider='Codex', on_oversized=_fail_oversized):
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if 'id' in msg:
                    if 'method' in msg:
                        self._send_to(target, {'id': msg['id'], 'error': {'code': -32601, 'message': 'read-only'}})
                    elif (fut := self._pending.pop(msg['id'], None)) and not fut.done():
                        fut.set_result(msg['result']) if 'result' in msg else fut.set_exception(RuntimeError(_format_rpc_error(msg.get('error'))))
                elif (tid := (msg.get('params') or {}).get('threadId')) in self._events:
                    self._events[tid].put_nowait((msg.get('method'), msg.get('params') or {}))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            trace_log.log_event(
                'core', 'channel', 'channel_read_error',
                data={'provider': 'Codex', 'error_type': type(exc).__name__, 'error': str(exc), 'returncode': target.returncode},
            )
        finally:
            if self.proc is target:
                self._initialized = False
                self._fail_pending('channel_closed')

    def _remember_thread_total(self, tid: str, total: dict[str, int]) -> None:
        if not tid:
            return
        if tid not in self._thread_totals and len(self._thread_totals) >= 256:
            self._thread_totals.pop(next(iter(self._thread_totals)), None)
        self._thread_totals[tid] = dict(total)

    async def open_thread(self, model: str, contract: str = '', *, effort: str | None = None) -> str:
        await self.start()
        res = await self._call('thread/start', ephemeral=False, threadSource='exec', model=model, modelProvider='openai',
                               approvalPolicy='never', sandbox='read-only', cwd=self.work_dir.name,
                               environments=[], baseInstructions=contract)
        if res.get('approvalPolicy') != 'never' or (res.get('sandbox') or {}).get('type') != 'readOnly':
            raise ValueError('Codex 只读沙箱核验未通过。')
        tid = res['thread']['id']
        self._open_threads.add(tid)
        self._remember_thread_total(tid, {})
        return tid

    async def close_thread(self, tid: str | None) -> None:
        if not tid:
            return
        if not (self.proc and self.proc.returncode is None and self._initialized):
            self._open_threads.discard(tid)
            self._thread_totals.pop(tid, None)
            return
        try:
            await self._call('thread/delete', timeout=10.0, threadId=tid)
        except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
            trace_log.log_event('core', 'channel', 'codex_thread_delete_error', data={'tid': tid, 'error_type': type(exc).__name__})
        else:
            self._open_threads.discard(tid)
            self._thread_totals.pop(tid, None)

    async def run_turn(self, tid: str, model: str, text: str, on_delta, *, low_effort: bool = False, effort: str | None = None, images: list[dict] | None = None, on_reset=None, idle_timeout_s: float = CODEX_IDLE_TIMEOUT_S) -> dict:
        q: asyncio.Queue = asyncio.Queue()
        self._events[tid] = q
        text_only_input = [{'type': 'text', 'text': text}]
        full_input = list(text_only_input)
        skipped_images = []
        for idx, it in enumerate(images or ()):
            if enc := _image_to_data_url(it):
                full_input.append({'type': 'image', 'url': enc[2]})
            elif it.get('kind') == 'local_file':
                skipped_images.append(idx)
        encoded_count = len(full_input) - 1
        kw = dict(threadId=tid, input=full_input)
        eff = str(effort).strip().lower() if effort else ('low' if (low_effort and locator.supports_low_effort(model)) else '')
        if eff:
            kw['effort'] = eff
        usage, ttft, t0 = {}, None, time.perf_counter()
        last_usage: dict = {}
        first_last: dict[str, int] = {}
        first_total: dict[str, int] = {}
        cur_total: dict[str, int] = {}
        usage_events = 0
        attempt_chunks: list[str] = []
        sent_images = encoded_count
        image_fallback = False
        tool_call_count = 0
        turn_id = ''
        try:
            try:
                start_res = await self._call('turn/start', **kw)
            except RuntimeError:
                if encoded_count == 0:
                    raise
                image_fallback = True
                sent_images = 0
                kw['input'] = text_only_input
                start_res = await self._call('turn/start', **kw)
            if isinstance(start_res, dict):
                turn_id = str((start_res.get('turn') or {}).get('id') or '')
            while True:
                method, params = await asyncio.wait_for(q.get(), idle_timeout_s)
                if method == '__channel_closed__':
                    raise RuntimeError(str(params.get('reason') or 'channel_closed'))
                if method == 'item/agentMessage/delta' and (d := params.get('delta')):
                    if ttft is None:
                        ttft = time.perf_counter() - t0
                    attempt_chunks.append(d)
                    on_delta(d)
                elif method == 'item/completed':
                    it = params.get('item') or {}
                    if (
                        isinstance(it, dict)
                        and it.get('type') == 'mcpToolCall'
                        and not it.get('error')
                        and str(it.get('status') or '').lower() in ('completed', 'succeeded', 'success')
                    ):
                        tool_call_count += 1
                elif method == 'thread/tokenUsage/updated':
                    tu = params.get('tokenUsage') or {}
                    raw_last = tu.get('last')
                    if isinstance(raw_last, dict):
                        last_usage = raw_last
                        last_ints = _int_usage_dict(raw_last)
                        if last_ints and not first_last:
                            first_last = last_ints
                    total_ints = _int_usage_dict(tu.get('total'))
                    if total_ints:
                        if not first_total:
                            first_total = total_ints
                        cur_total = total_ints
                    if isinstance(raw_last, dict) or total_ints:
                        usage_events += 1
                elif method == 'turn/completed':
                    if (params.get('turn') or {}).get('status') == 'failed':
                        raise RuntimeError(_format_rpc_error((params.get('turn') or {}).get('error')))
                    break
        except (asyncio.TimeoutError, TimeoutError):
            phase = '流式输出中断' if ttft is not None else '等待首字思考'
            trace_log.log_event(
                'core', 'channel', 'codex_turn_timeout',
                data={
                    'tid': tid, 'model': model, 'effort': eff,
                    'timeout_s': idle_timeout_s, 'phase': phase,
                    'elapsed_s': round(time.perf_counter() - t0, 1),
                },
            )
            self._events.pop(tid, None)
            if turn_id:
                try:
                    await self._call('turn/interrupt', timeout=3.0, threadId=tid, turnId=turn_id)
                except Exception:
                    pass
            raise TimeoutError(f'Codex 响应超时（{phase} >{int(idle_timeout_s)}s）') from None
        finally:
            self._events.pop(tid, None)
        if cur_total:
            if tid in self._thread_totals:
                prev = self._thread_totals[tid]
                rolled_back = any(
                    k in prev and cur_total.get(k, 0) < prev.get(k, 0)
                    for k in ('totalTokens', 'inputTokens')
                )
                if not rolled_back:
                    usage = {k: max(0, cur_total[k] - prev.get(k, 0)) for k in cur_total}
                elif usage_events >= 2 and first_last and first_total:
                    usage = {
                        k: max(0, first_last.get(k, 0) + max(0, cur_total.get(k, 0) - first_total.get(k, 0)))
                        for k in (set(first_last) | set(cur_total))
                    }
                else:
                    usage = last_usage
            else:
                if usage_events >= 2 and first_last and first_total:
                    usage = {
                        k: max(0, first_last.get(k, 0) + max(0, cur_total.get(k, 0) - first_total.get(k, 0)))
                        for k in (set(first_last) | set(cur_total))
                    }
                else:
                    usage = last_usage
            self._remember_thread_total(tid, cur_total)
        else:
            usage = last_usage
        return {
            'tid': tid, 'ttft': ttft, 'total': time.perf_counter() - t0, 'usage': usage,
            'text': ''.join(attempt_chunks),
            'tool_call_count': tool_call_count,
            'skipped_images': skipped_images,
            'image_count': sent_images, 'image_fallback': image_fallback, 'transient_retry': False,
        }

    async def _shutdown_proc_locked(self, reason: str) -> None:
        if self.proc and self.proc.returncode is None and self._initialized and self._open_threads:
            open_ids = list(self._open_threads)
            self._open_threads.clear()
            await asyncio.gather(
                *(self._call('thread/delete', timeout=2.0, threadId=tid) for tid in open_ids),
                return_exceptions=True,
            )
        else:
            self._open_threads.clear()
        self._initialized = False
        self._thread_totals.clear()
        rtask, proc = self.rtask, self.proc
        self.rtask = None
        self.proc = None
        if rtask:
            rtask.cancel()
            await asyncio.gather(rtask, return_exceptions=True)
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:
                proc.kill()
        self._fail_pending(reason)

    async def reset(self) -> None:
        async with self._get_start_lock():
            await self._shutdown_proc_locked('channel_reset')

    async def close(self) -> None:
        async with self._get_start_lock():
            await self._shutdown_proc_locked('channel_closed')
            _cleanup_tempdir(self.work_dir)


class AgyChannel:
    """Isolated read-only agy acp --stdio persistent companion channel."""

    def __init__(self, profile: str = 'default') -> None:
        self.profile = locator.agy_account(profile) or 'default'
        self.work_dir = tempfile.TemporaryDirectory(prefix='slv3-agy-w-')
        self.gem_dir = tempfile.TemporaryDirectory(prefix='slv3-agy-g-')
        self.proc = self.rtask = None
        self._nid = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._chunks: dict[str, object] = {}
        self._session_effort: dict[str, str] = {}
        self._pending_contracts: dict[str, str] = {}
        self._turn_tool_calls: dict[str, int] = {}
        self._open_sessions: set[str] = set()
        self._session_last_activity: dict[str, float] = {}
        self.permission_requests = 0
        self.discovered_models: list[dict] | None = None
        self._start_lock: asyncio.Lock | None = None
        self._start_lock_loop: asyncio.AbstractEventLoop | None = None
        self._initialized = False

    def _get_start_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._start_lock is None or self._start_lock_loop is not loop:
            self._start_lock = asyncio.Lock()
            self._start_lock_loop = loop
        return self._start_lock

    async def start(self) -> None:
        async with self._get_start_lock():
            if self.proc and self.proc.returncode is None and self._initialized:
                return
            if self.rtask:
                self.rtask.cancel()
                self.rtask = None
            if self.proc and self.proc.returncode is None:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
            self._initialized = False
            self._fail_pending('channel_restarting')
            self._session_effort.clear()
            groot = Path(self.gem_dir.name)
            (groot / 'config' / 'agents').mkdir(parents=True, exist_ok=True)
            (groot / 'antigravity-cli').mkdir(parents=True, exist_ok=True)
            (groot / 'config' / 'mcp_config.json').write_text('{"mcpServers":{}}', encoding='utf-8')
            (groot / 'config' / 'config.json').write_text('{"plugins":{}}', encoding='utf-8')
            (groot / 'config' / 'agents' / f'{_AGY_OBSERVER_AGENT_NAME}.md').write_text(_AGY_OBSERVER_AGENT_MD, encoding='utf-8')
            (groot / 'antigravity-cli' / 'settings.json').write_text(json.dumps(_AGY_DENY), encoding='utf-8')
            cmd = [locator.agy_cli_path(), 'acp', '--stdio', '--process-per-session', '--disable-telemetry',
                   '--include-default-customizations=false', '--gemini-dir', str(groot),
                   '--app-data-dir', 'antigravity-cli', '--agent', _AGY_OBSERVER_AGENT_NAME]
            agy_home = locator.agy_home(self.profile)
            serena_home = _serena_home_dir(self.work_dir.name)
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=_STREAM_READ_LIMIT,
                cwd=self.work_dir.name,
                env={**locator.clean_child_env(agy_home_override=agy_home), 'SECONDLOOK_COMPANION': '1', 'SERENA_HOME': serena_home},
            )
            self.proc = proc
            rtask = asyncio.create_task(self._read(proc))
            self.rtask = rtask
            try:
                await self._call('initialize', {'protocolVersion': 1, 'clientCapabilities': {}, 'clientInfo': {'name': 'SecondLook-v3', 'version': '3.1'}}, 30)
                self._initialized = True
            except BaseException:
                self._initialized = False
                rtask.cancel()
                if self.rtask is rtask:
                    self.rtask = None
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), 2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                if self.proc is proc:
                    self.proc = None
                    self._fail_pending('channel_init_failed')
                raise

    @staticmethod
    def _send_to(target, obj: dict) -> None:
        if target is None or getattr(target, 'stdin', None) is None:
            return
        try:
            target.stdin.write((json.dumps({'jsonrpc': '2.0', **obj}, ensure_ascii=False) + '\n').encode('utf-8'))
        except Exception:
            pass

    def _send(self, obj: dict) -> None:
        self._send_to(self.proc, obj)

    def _fail_pending(self, reason: str = 'channel_closed') -> None:
        err = RuntimeError(reason)
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(err)

    async def _call(self, method: str, params: dict, timeout: float = 90.0) -> dict:
        rid = self._nid; self._nid += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        sid = params.get('sessionId') if (method == 'session/prompt' and isinstance(params, dict)) else None
        started = time.monotonic()
        if isinstance(sid, str) and sid:
            self._session_last_activity[sid] = started
        self._send({'id': rid, 'method': method, 'params': params})
        try:
            if isinstance(sid, str) and sid:
                max_timeout_s = max(timeout, AGY_MAX_TURN_TIMEOUT_S)
                while not fut.done():
                    now = time.monotonic()
                    last_act = max(started, self._session_last_activity.get(sid, started))
                    idle_left = timeout - (now - last_act)
                    if idle_left <= 0:
                        raise TimeoutError(f'AGY 响应超时（发呆 >{int(timeout)}s）')
                    total_left = max_timeout_s - (now - started)
                    if total_left <= 0:
                        raise TimeoutError(f'AGY 响应超时（总耗时 >{int(max_timeout_s)}s）')
                    try:
                        await asyncio.wait_for(asyncio.shield(fut), timeout=min(2.0, idle_left, total_left))
                    except asyncio.TimeoutError:
                        continue
                res = fut.result()
            else:
                res = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if 'error' in res:
            raise RuntimeError(_format_rpc_error(res['error']))
        return res

    async def _read(self, proc=None) -> None:
        target = proc or self.proc
        if target is None or target.stdout is None:
            return
        def _fail_oversized(head: bytes, total_bytes: int) -> None:
            rid = _extract_rpc_id_from_head(head)
            if rid is not None and (fut := self._pending.pop(rid, None)) and not fut.done():
                fut.set_exception(RuntimeError(f'AGY oversized JSON-RPC response ({total_bytes} bytes)'))
        try:
            async for line in _iter_json_lines(target.stdout, provider='AGY', on_oversized=_fail_oversized):
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if 'id' in ev and 'method' in ev:
                    raw_params = ev.get('params')
                    params = raw_params if isinstance(raw_params, dict) else {}
                    psid = params.get('sessionId')
                    if isinstance(psid, str) and psid:
                        self._session_last_activity[psid] = time.monotonic()
                    raw_tc = params.get('toolCall')
                    tc = raw_tc if isinstance(raw_tc, dict) else {}
                    raw_args = tc.get('args')
                    tc_args = raw_args if isinstance(raw_args, dict) else {}
                    srv_name = tc_args.get('ServerName')
                    tool_name = tc_args.get('ToolName')
                    is_allowed_mcp = (
                        ev.get('method') == 'session/request_permission'
                        and tc.get('name') == 'call_mcp_tool'
                        and isinstance(srv_name, str)
                        and isinstance(tool_name, str)
                        and _mcp_tool_allowed(srv_name, tool_name)
                    )
                    is_allowed_native_web = (
                        ev.get('method') == 'session/request_permission'
                        and tc.get('name') in _AGY_RO_NATIVE_TOOLS
                    )
                    if is_allowed_mcp or is_allowed_native_web:
                        raw_opts = params.get('options')
                        opts = raw_opts if isinstance(raw_opts, list) else []
                        allow_id = next(
                            (o.get('optionId') for o in opts if isinstance(o, dict) and o.get('kind') == 'allow_once'),
                            None,
                        )
                        if allow_id:
                            self._send_to(target, {'id': ev['id'], 'result': {'outcome': {'outcome': 'selected', 'optionId': allow_id}}})
                            continue
                    self.permission_requests += 1
                    trace_log.log_event(
                        'core', 'channel', 'agy_permission_denied',
                        session_id=(psid if isinstance(psid, str) else ''),
                        data={
                            'method': str(ev.get('method') or ''),
                            'tool': str(tc.get('name') or ''),
                            'server': srv_name if isinstance(srv_name, str) else '',
                            'mcp_tool': tool_name if isinstance(tool_name, str) else '',
                        },
                    )
                    self._send_to(target, {'id': ev['id'], 'result': {'outcome': {'outcome': 'cancelled'}}})
                elif 'id' in ev and (fut := self._pending.pop(ev['id'], None)) and not fut.done():
                    fut.set_result(ev)
                elif ev.get('method') == 'session/update':
                    p = ev.get('params') or {}; upd = p.get('update') or {}
                    usid = p.get('sessionId')
                    if isinstance(usid, str) and usid:
                        self._session_last_activity[usid] = time.monotonic()
                    su = upd.get('sessionUpdate')
                    if su == 'agent_message_chunk' and isinstance(usid, str) and (cb := self._chunks.get(usid)):
                        if c := (upd.get('content') or {}).get('text', ''):
                            cb(c)
                    elif su == 'tool_call':
                        if usid:
                            self._turn_tool_calls[usid] = self._turn_tool_calls.get(usid, 0) + 1
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            trace_log.log_event(
                'core', 'channel', 'channel_read_error',
                data={'provider': 'AGY', 'error_type': type(exc).__name__, 'error': str(exc), 'returncode': target.returncode},
            )
        finally:
            if self.proc is target:
                self._initialized = False
                self._fail_pending('channel_closed')
            self._session_effort.clear()
            self._pending_contracts.clear()

    @staticmethod
    def _parse_catalog(res: dict) -> list[dict] | None:
        if not isinstance(res, dict):
            return None
        cfg_opts = res.get('configOptions') if isinstance(res.get('configOptions'), list) else []
        model_opts: list[dict] = []
        thought_effs: list[str] = []
        for opt in cfg_opts:
            if not isinstance(opt, dict):
                continue
            oid = opt.get('id')
            if oid == 'model' and isinstance(opt.get('options'), list):
                model_opts = [x for x in opt['options'] if isinstance(x, dict) and x.get('value')]
            elif oid == 'thought_level' and isinstance(opt.get('options'), list):
                thought_effs = [str(x['value']).strip().lower() for x in opt['options'] if isinstance(x, dict) and x.get('value')]
        avail = ((res.get('models') or {}).get('availableModels') if isinstance(res.get('models'), dict) else None) or []
        eff_by_family: dict[str, list[str]] = {}
        for m in avail:
            if not isinstance(m, dict) or not m.get('modelId'):
                continue
            mid = str(m['modelId']).strip()
            split = locator.split_agy_model(mid, force_low=False)
            if split:
                fam, eff, _ = split
                lst = eff_by_family.setdefault(fam, [])
                if eff in locator.VALID_EFFORTS and eff not in lst:
                    lst.append(eff)
            else:
                eff_by_family.setdefault(mid, [])
        if not model_opts and not eff_by_family:
            return None
        out: list[dict] = []
        seen: set[str] = set()
        if model_opts:
            for opt in model_opts:
                fam = str(opt['value']).strip()
                if not fam or fam in seen:
                    continue
                seen.add(fam)
                name = str(opt.get('name') or fam).strip() or fam
                effs = eff_by_family.get(fam)
                if effs is None:
                    effs = [e for e in thought_effs if e in locator.VALID_EFFORTS]
                effs = sorted(effs, key=lambda e: locator.VALID_EFFORTS.index(e))
                out.append({'id': fam, 'name': name, 'efforts': effs})
        else:
            for fam, effs in eff_by_family.items():
                effs_sorted = sorted(effs, key=lambda e: locator.VALID_EFFORTS.index(e))
                out.append({'id': fam, 'name': fam, 'efforts': effs_sorted})
        return out or None

    async def open_thread(self, model: str, contract: str = '', *, effort: str | None = None, force_low: bool = False) -> str:
        sid = await self.open_session(model, force_low=force_low, effort=effort)
        if sid and contract:
            self._pending_contracts[sid] = contract
        return sid

    async def open_session(self, model: str, *, force_low: bool = False, effort: str | None = None) -> str:
        await self.start()
        serena_exe = _find_serena()
        serena_home = _serena_home_dir(self.work_dir.name)
        fs_cmd, fs_args = _filesystem_mcp_spec()
        git_spec = _git_mcp_spec()
        lt_spec = _local_tools_mcp_spec()
        mcp_servers = [
            {
                'name': _SERENA_SERVER_NAME,
                'command': serena_exe,
                'args': _serena_mcp_args(self.work_dir.name),
                'env': [{'name': 'SERENA_HOME', 'value': serena_home}],
            },
            {
                'name': _FS_SERVER_NAME,
                'command': fs_cmd,
                'args': fs_args,
                'env': [],
            },
            {
                'type': 'http',
                'name': _CONTEXT7_SERVER_NAME,
                'url': _CONTEXT7_URL,
                'headers': [],
            },
        ]
        if git_spec is not None:
            git_cmd, git_args, git_env = git_spec
            mcp_servers.append({
                'name': _GIT_SERVER_NAME,
                'command': git_cmd,
                'args': git_args,
                'env': [{'name': k, 'value': v} for k, v in git_env.items()],
            })
        else:
            trace_log.log_event('core', 'channel', 'git_mcp_unavailable', data={'provider': 'AGY'})
        if lt_spec is not None:
            lt_cmd, lt_args = lt_spec
            mcp_servers.append({
                'name': _LOCAL_TOOLS_SERVER_NAME,
                'command': lt_cmd,
                'args': lt_args,
                'env': [],
            })
        else:
            trace_log.log_event('core', 'channel', 'local_tools_mcp_unavailable', data={'provider': 'AGY'})
        ev = await self._call('session/new', {'cwd': self.work_dir.name, 'mcpServers': mcp_servers}, 30)
        res = ev.get('result') or {}
        if cat := self._parse_catalog(res):
            self.discovered_models = cat
        sid = res.get('sessionId')
        if sid:
            self._open_sessions.add(sid)
            self._session_last_activity[sid] = time.monotonic()
        split = locator.split_agy_model(model, force_low=force_low)
        eff_req = str(effort).strip().lower() if effort else ''
        if split:
            family, orig_eff, _ = split
            use_eff = eff_req if eff_req in locator.VALID_EFFORTS else orig_eff
            for cid, val in (('mode', 'default'), ('model', family), ('thought_level', use_eff)):
                await self._call('session/set_config_option', {'sessionId': sid, 'configId': cid, 'value': val}, 15)
            if sid:
                self._session_effort[sid] = use_eff
        elif eff_req in locator.VALID_EFFORTS:
            family = locator.canonical_model('AGY', model) or model
            for cid, val in (('mode', 'default'), ('model', family), ('thought_level', eff_req)):
                await self._call('session/set_config_option', {'sessionId': sid, 'configId': cid, 'value': val}, 15)
            if sid:
                self._session_effort[sid] = eff_req
        else:
            await self._call('session/set_mode', {'sessionId': sid, 'modeId': 'default'}, 15)
            await self._call('session/set_model', {'sessionId': sid, 'modelId': locator.canonical_model('AGY', model) or model}, 15)
            if sid:
                self._session_effort[sid] = ''
        return sid

    async def run_turn(self, sid: str, model: str, text: str, on_delta, *, force_low: bool = False, effort: str | None = None, images: list[dict] | None = None, on_reset=None, idle_timeout_s: float = AGY_IDLE_TIMEOUT_S) -> dict:
        ttft, t0 = None, time.perf_counter()
        attempt_chunks: list[str] = []
        stream_state: dict = {'mode': 'pending', 'held': []}
        cur_sid = sid
        tracked_sids = {sid}

        def _reset_stream_state() -> None:
            stream_state['mode'] = 'pending'
            stream_state['held'] = []

        def _make_cb(chunks_buf: list[str]):
            def _cb(chunk: str) -> None:
                nonlocal ttft
                if ttft is None:
                    ttft = time.perf_counter() - t0
                chunks_buf.append(chunk)
                if on_delta is None:
                    return
                mode = stream_state['mode']
                if mode == 'pass':
                    on_delta(chunk)
                    return
                if mode == 'hold_warn':
                    stream_state['held'].append(chunk)
                    return
                # pending: hold only leading whitespace or potential inline '⚠' error prefix
                stream_state['held'].append(chunk)
                joined = ''.join(stream_state['held'])
                stripped = joined.lstrip()
                if not stripped:
                    return
                if stripped[0] == '⚠':
                    stream_state['mode'] = 'hold_warn'
                    return
                stream_state['mode'] = 'pass'
                stream_state['held'] = []
                on_delta(joined)
            return _cb

        pending_contract = self._pending_contracts.get(cur_sid, '')
        eff_text = f'{pending_contract}\n\n{text}' if pending_contract else text
        text_only_prompt = [{'type': 'text', 'text': eff_text}]
        full_prompt = list(text_only_prompt)
        skipped_images = []
        for idx, it in enumerate(images or ()):
            if enc := _image_to_data_url(it):
                full_prompt.append({'type': 'image', 'data': enc[1], 'mimeType': enc[0]})
            elif it.get('kind') == 'local_file':
                skipped_images.append(idx)
        encoded_count = len(full_prompt) - 1
        self._chunks[cur_sid] = _make_cb(attempt_chunks)
        self._turn_tool_calls[cur_sid] = 0
        sent_images = encoded_count
        image_fallback = False
        transient_retry = False
        eff_req = str(effort).strip().lower() if effort else ''
        if eff_req in locator.VALID_EFFORTS and cur_sid in self._session_effort and self._session_effort[cur_sid] != eff_req:
            try:
                await self._call('session/set_config_option', {'sessionId': cur_sid, 'configId': 'thought_level', 'value': eff_req}, 15)
                self._session_effort[cur_sid] = eff_req
            except Exception as e:
                trace_log.log_event(
                    'core', 'channel', 'agy_effort_switch_failed',
                    data={'sid': cur_sid, 'effort': eff_req, 'error_type': type(e).__name__, 'error': str(e)},
                )
        try:
            try:
                res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': full_prompt}, idle_timeout_s)
            except RuntimeError as e:
                if any(k in str(e).lower() for k in _AGY_TRANSIENT) and cur_sid in self._pending_contracts:
                    self._chunks.pop(cur_sid, None)
                    attempt_chunks = []
                    _reset_stream_state()
                    if on_reset is not None:
                        on_reset()
                    transient_retry = True
                    old_sid = cur_sid
                    await self.close_thread(old_sid)
                    cur_sid = await self.open_session(model, force_low=force_low, effort=effort)
                    tracked_sids.add(cur_sid)
                    self._chunks[cur_sid] = _make_cb(attempt_chunks)
                    if eff_req in locator.VALID_EFFORTS:
                        self._session_effort[cur_sid] = eff_req
                    res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': full_prompt}, idle_timeout_s)
                elif encoded_count > 0:
                    self._chunks.pop(cur_sid, None)
                    attempt_chunks = []
                    _reset_stream_state()
                    if on_reset is not None:
                        on_reset()
                    image_fallback = True
                    sent_images = 0
                    self._chunks[cur_sid] = _make_cb(attempt_chunks)
                    res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': text_only_prompt}, idle_timeout_s)
                else:
                    raise
        except (asyncio.TimeoutError, TimeoutError):
            trace_log.log_event(
                'core', 'channel', 'agy_turn_timeout',
                data={'sid': cur_sid, 'timeout_s': idle_timeout_s},
            )
            if self.proc is not None and getattr(self.proc, 'returncode', 1) is None and self._initialized:
                self._send({'method': 'session/cancel', 'params': {'sessionId': cur_sid}})
                await self.close_thread(cur_sid)
                if cur_sid not in self._open_sessions and self.proc is not None and getattr(self.proc, 'returncode', 1) is None and self._initialized:
                    raise AgyChannelError(f'AGY 响应超时（>{int(idle_timeout_s)}s），会话已关闭', channel_reset=False) from None
            await self.reset()
            raise TimeoutError(f'AGY 响应超时（>{int(idle_timeout_s)}s），通道已重置') from None
        finally:
            tool_call_count = sum(self._turn_tool_calls.pop(s, 0) for s in tracked_sids)
            for s in tracked_sids:
                self._chunks.pop(s, None)
        usage = (res.get('result') or {}).get('usage') or {}
        full_text = ''.join(attempt_chunks)
        if inline_err := _extract_agy_inline_error(full_text, usage):
            trace_log.log_event(
                'core', 'channel', 'agy_inline_error',
                data={'sid': cur_sid, 'error': inline_err},
            )
            await self.reset()
            raise AgyChannelError(f'AGY 上游报错：{inline_err}', channel_reset=True, already_reset=True)
        self._pending_contracts.pop(sid, None)
        self._pending_contracts.pop(cur_sid, None)
        if stream_state['held'] and on_delta is not None:
            on_delta(''.join(stream_state['held']))
            stream_state['held'] = []
        return {
            'tid': cur_sid, 'sid': cur_sid, 'ttft': ttft, 'total': time.perf_counter() - t0,
            'usage': usage,
            'text': full_text,
            'tool_call_count': tool_call_count,
            'skipped_images': skipped_images,
            'image_count': sent_images, 'image_fallback': image_fallback, 'transient_retry': transient_retry,
        }

    async def _shutdown_proc_locked(self, reason: str = 'channel_closed') -> None:
        open_ids = list(self._open_sessions)
        if open_ids and self.proc and self.proc.returncode is None and self._initialized:
            await asyncio.gather(
                *(self._call('session/close', {'sessionId': s}, timeout=2.0) for s in open_ids),
                return_exceptions=True,
            )
        self._initialized = False
        rtask, proc = self.rtask, self.proc
        self.rtask = None
        self.proc = None
        if rtask:
            rtask.cancel()
            await asyncio.gather(rtask, return_exceptions=True)
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._fail_pending(reason)
        self._open_sessions.clear()
        self._session_effort.clear()
        self._pending_contracts.clear()
        self._session_last_activity.clear()

    async def close_thread(self, tid: str | None) -> None:
        if not tid:
            return
        self._session_effort.pop(tid, None)
        self._pending_contracts.pop(tid, None)
        self._session_last_activity.pop(tid, None)
        if not self.proc or self.proc.returncode is not None or not self._initialized:
            self._open_sessions.discard(tid)
            return
        try:
            await self._call('session/close', {'sessionId': tid}, timeout=10.0)
        except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
            trace_log.log_event(
                'core', 'channel', 'agy_session_close_failed',
                data={'sid': tid, 'error': str(exc)},
            )
        else:
            self._open_sessions.discard(tid)

    async def reset(self) -> None:
        """Close the stuck child process while preserving temp dirs so next start() recovers cleanly."""
        async with self._get_start_lock():
            await self._shutdown_proc_locked('channel_reset')

    async def close(self) -> None:
        async with self._get_start_lock():
            await self._shutdown_proc_locked('channel_closed')
            _cleanup_tempdir(self.work_dir)
            _cleanup_tempdir(self.gem_dir)


def _resolve_api_base_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL for AsyncOpenAI (strip trailing /chat/completions)."""
    url = str(base_url or '').strip().rstrip('/')
    if not url:
        return ''
    if url.lower().endswith('/chat/completions'):
        return url[: -len('/chat/completions')].rstrip('/')
    return url

def _resolve_api_key(raw: str) -> str:
    val = str(raw or '').strip()
    if not val:
        return ''
    m = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', val)
    if m:
        env_name = m.group(1) or m.group(2)
        return os.environ.get(env_name, '').strip()
    return val

def _extract_agents_usage(raw_usage) -> dict[str, int]:
    """Map openai-agents Usage dataclass into SecondLook token usage dict."""
    if raw_usage is None:
        return {}
    out: dict[str, int] = {}
    for src_k, dst_k in (
        ('input_tokens', 'prompt_tokens'),
        ('output_tokens', 'completion_tokens'),
        ('total_tokens', 'total_tokens'),
    ):
        v = getattr(raw_usage, src_k, None)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[dst_k] = v
    in_det = getattr(raw_usage, 'input_tokens_details', None)
    cached = getattr(in_det, 'cached_tokens', None) if in_det is not None else None
    if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
        out['cached_tokens'] = cached
    out_det = getattr(raw_usage, 'output_tokens_details', None)
    reasoning = getattr(out_det, 'reasoning_tokens', None) if out_det is not None else None
    if isinstance(reasoning, int) and not isinstance(reasoning, bool) and reasoning >= 0:
        out['reasoning_tokens'] = reasoning
    return out


class OpenAICompatChannel:
    """OpenAI-compatible companion channel powered by official openai-agents SDK + read-only MCPs."""

    def __init__(
        self,
        base_url: str,
        api_key: str = '',
        *,
        timeout_s: float = OPENAI_TURN_TIMEOUT_S,
        max_threads: int = 64,
    ) -> None:
        self.base_url = _resolve_api_base_url(base_url)
        self._raw_api_key = str(api_key or '').strip()
        self.timeout_s = float(timeout_s)
        self.max_threads = max(1, int(max_threads))
        self.work_dir = tempfile.TemporaryDirectory(prefix='slv3-oai-')
        self._threads: dict[str, dict] = {}
        self._client = None
        self._active_tasks: set[asyncio.Task] = set()
        self._closed = False

    def _evict_if_needed(self) -> None:
        while len(self._threads) >= self.max_threads:
            oldest = next(iter(self._threads))
            self._threads.pop(oldest, None)

    def _get_client(self):
        if self._client is None:
            from openai import AsyncOpenAI
            key = _resolve_api_key(self._raw_api_key) or 'dummy'
            self._client = AsyncOpenAI(base_url=self.base_url, api_key=key, timeout=self.timeout_s)
        return self._client

    def _build_mcp_servers(self) -> list:
        from agents.mcp import MCPServerStdio, MCPServerStreamableHttp, create_static_tool_filter
        mcp_timeout = max(30.0, self.timeout_s)
        serena_exe = _find_serena()
        serena_home = _serena_home_dir(self.work_dir.name)
        fs_cmd, fs_args = _filesystem_mcp_spec()
        git_spec = _git_mcp_spec()
        lt_spec = _local_tools_mcp_spec()
        clean_env = {**locator.clean_child_env(), 'SECONDLOOK_COMPANION': '1'}

        def _gate_filter(srv_name: str):
            gate = _mcp_gate_tools(srv_name)
            return create_static_tool_filter(allowed_tool_names=gate) if gate is not None else None

        serena_srv = MCPServerStdio(
            name=_SERENA_SERVER_NAME,
            params={
                'command': serena_exe,
                'args': _serena_mcp_args(self.work_dir.name),
                'env': {**clean_env, 'SERENA_HOME': serena_home},
            },
            cache_tools_list=True,
            client_session_timeout_seconds=mcp_timeout,
            tool_filter=_gate_filter(_SERENA_SERVER_NAME),
        )
        fs_srv = MCPServerStdio(
            name=_FS_SERVER_NAME,
            params={'command': fs_cmd, 'args': fs_args, 'env': clean_env},
            cache_tools_list=True,
            client_session_timeout_seconds=mcp_timeout,
            tool_filter=_gate_filter(_FS_SERVER_NAME),
        )
        context7_srv = MCPServerStreamableHttp(
            name=_CONTEXT7_SERVER_NAME,
            params={'url': _CONTEXT7_URL},
            cache_tools_list=True,
            client_session_timeout_seconds=mcp_timeout,
            tool_filter=_gate_filter(_CONTEXT7_SERVER_NAME),
        )
        servers = [serena_srv, fs_srv, context7_srv]
        if git_spec is not None:
            git_cmd, git_args, git_env = git_spec
            servers.append(MCPServerStdio(
                name=_GIT_SERVER_NAME,
                params={'command': git_cmd, 'args': git_args, 'env': {**clean_env, **git_env}},
                cache_tools_list=True,
                client_session_timeout_seconds=mcp_timeout,
                tool_filter=_gate_filter(_GIT_SERVER_NAME),
            ))
        else:
            trace_log.log_event('core', 'channel', 'git_mcp_unavailable', data={'provider': 'OpenAICompat'})
        if lt_spec is not None:
            lt_cmd, lt_args = lt_spec
            servers.append(MCPServerStdio(
                name=_LOCAL_TOOLS_SERVER_NAME,
                params={'command': lt_cmd, 'args': lt_args, 'env': clean_env},
                cache_tools_list=True,
                client_session_timeout_seconds=mcp_timeout,
                tool_filter=_gate_filter(_LOCAL_TOOLS_SERVER_NAME),
            ))
        else:
            trace_log.log_event('core', 'channel', 'local_tools_mcp_unavailable', data={'provider': 'OpenAICompat'})
        return servers

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                trace_log.log_event('core', 'channel', 'oai_client_close_error', data={'error_type': type(exc).__name__})

    async def open_thread(self, model: str, instructions: str = '', *, effort: str | None = None) -> str:
        self._evict_if_needed()
        tid = f'oai-{uuid.uuid4().hex[:12]}'
        self._threads[tid] = {'model': str(model or ''), 'system': str(instructions or ''), 'input_items': []}
        return tid

    async def run_turn(
        self,
        tid: str,
        model: str,
        text: str,
        on_delta,
        *,
        effort: str | None = None,
        images: list[dict] | None = None,
        on_reset=None,
        **_,
    ) -> dict:
        del effort, on_reset
        if not self.base_url:
            raise RuntimeError('custom_api_missing_base_url')
        from agents import Agent, OpenAIChatCompletionsModel, Runner, set_tracing_disabled
        from agents.stream_events import RawResponsesStreamEvent, RunItemStreamEvent
        from openai.types.responses import ResponseCreatedEvent, ResponseTextDeltaEvent

        set_tracing_disabled(True)
        if self._closed:
            raise RuntimeError('channel_closed')
        state = self._threads.get(tid)
        if state is None:
            state = {'model': str(model or ''), 'system': '', 'input_items': []}
            self._threads[tid] = state
        eff_model = str(model or state.get('model') or '')
        loop = asyncio.get_running_loop()
        if state.get('_lock_loop') is not loop:
            state['_lock'] = asyncio.Lock()
            state['_lock_loop'] = loop
        t_lock: asyncio.Lock = state['_lock']

        t0 = time.perf_counter()
        ttft: float | None = None
        chunks: list[str] = []
        full_text = ''
        tool_call_count = 0
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        try:
            async with t_lock:
                if self._closed:
                    raise RuntimeError('channel_closed')
                from contextlib import AsyncExitStack
                async with AsyncExitStack() as stack:
                    servers = self._build_mcp_servers()
                    for srv in servers:
                        await stack.enter_async_context(srv)
                    if self._closed:
                        raise RuntimeError('channel_closed')
                    client = self._get_client()

                    user_content: list[dict] | str = text
                    img_parts: list[dict] = []
                    for it in (images or ()):
                        if enc := _image_to_data_url(it):
                            img_parts.append({'type': 'input_image', 'image_url': enc[2]})
                    if img_parts:
                        user_content = [{'type': 'input_text', 'text': text}] + img_parts

                    history = list(state.get('input_items') or [])
                    run_input = history + [{'role': 'user', 'content': user_content}]

                    agent = Agent(
                        name='SecondLook',
                        instructions=str(state.get('system') or ''),
                        model=OpenAIChatCompletionsModel(model=eff_model, openai_client=client),
                        mcp_servers=servers,
                    )

                    stream_res = Runner.run_streamed(agent, input=run_input, max_turns=12)
                    ev_iter = stream_res.stream_events().__aiter__()
                    while True:
                        try:
                            event = await asyncio.wait_for(ev_iter.__anext__(), timeout=self.timeout_s)
                        except StopAsyncIteration:
                            break
                        if self._closed:
                            raise RuntimeError('channel_closed')
                        if isinstance(event, RawResponsesStreamEvent):
                            if isinstance(event.data, ResponseCreatedEvent):
                                # New model turn starts: discard intermediate tool-narration text
                                chunks.clear()
                            elif isinstance(event.data, ResponseTextDeltaEvent):
                                delta = event.data.delta
                                if delta:
                                    if ttft is None:
                                        ttft = time.perf_counter() - t0
                                    chunks.append(delta)
                        elif isinstance(event, RunItemStreamEvent):
                            if event.name in ('tool_called', 'tool_output'):
                                chunks.clear()
                            if event.name == 'tool_output':
                                tool_call_count += 1
                    full_text = ''.join(chunks)
                    if not full_text and isinstance(getattr(stream_res, 'final_output', None), str):
                        full_text = stream_res.final_output
                    if full_text and on_delta is not None:
                        if ttft is None:
                            ttft = time.perf_counter() - t0
                        on_delta(full_text)
                    usage = _extract_agents_usage(getattr(getattr(stream_res, 'context_wrapper', None), 'usage', None))
                    state['input_items'] = stream_res.to_input_list()
        finally:
            if task is not None:
                self._active_tasks.discard(task)

        return {
            'tid': tid,
            'ttft': ttft,
            'total': time.perf_counter() - t0,
            'usage': usage,
            'text': full_text,
            'reasoning_chars': None,
            'image_count': len(img_parts),
            'image_fallback': False,
            'tool_call_count': tool_call_count,
        }

    async def _cancel_and_wait_tasks(self) -> None:
        cur = asyncio.current_task()
        tasks = [t for t in list(self._active_tasks) if t is not cur]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def abort(self) -> None:
        for t in list(self._active_tasks):
            t.cancel()

    async def close_thread(self, tid: str | None) -> None:
        if tid:
            self._threads.pop(tid, None)

    async def reset(self) -> None:
        if not self._active_tasks:
            await self._close_client()

    async def close(self) -> None:
        self._closed = True
        await self._cancel_and_wait_tasks()
        await self._close_client()
        self._threads.clear()
        _cleanup_tempdir(self.work_dir)
