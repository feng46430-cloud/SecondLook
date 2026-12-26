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
import threading
import time
import tomllib
import urllib.error
import urllib.request
import uuid

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import locator
import trace_log

AGY_TURN_TIMEOUT_S = 120
OPENAI_TURN_TIMEOUT_S = 120

CODEX_OFF = (
    'hooks', 'plugins', 'apps', 'memories', 'browser_use', 'code_mode_host',
    'shell_tool', 'unified_exec', 'shell_snapshot', 'multi_agent', 'multi_agent_v2',
    'code_mode', 'sleep_tool', 'image_generation', 'browser_use_external',
    'browser_use_full_cdp_access', 'browser_annotation_api', 'computer_use',
    'in_app_browser', 'in_app_chat', 'in_app_dictation', 'in_app_local_automation',
    'in_app_voice', 'in_app_updates', 'code_mode_host_grpc',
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
_AGY_DENY = {'permissions': {'deny': ['command(*)', 'read_file(*)', 'write_file(*)', 'read_url(*)', 'mcp(*)']}}
_AGY_OBSERVER_AGENT_NAME = 'observer'
_AGY_OBSERVER_AGENT_MD = (
    '---\n'
    'name: observer\n'
    'description: Isolated read-only companion channel with zero tools\n'
    'tools: []\n'
    '---\n'
    '你运行在纯文本只读隔离通道中，没有任何文件、命令、网络或 MCP 工具可用。'
    '请严格遵循首条用户消息中的输出契约，仅基于已提供的文本内容直接判断并输出。\n'
)
_AGY_TRANSIENT = ('plan model not specified', 'failed to construct executor')
_AGY_INLINE_ERROR_RE = re.compile(r'^\s*⚠\s*(.+)', re.S)


class AgyChannelError(RuntimeError):
    """Raised when AGY ACP returns an inline upstream protocol error instead of model output."""

    def __init__(self, message: str, *, channel_reset: bool = False) -> None:
        super().__init__(message)
        self.channel_reset = channel_reset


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


def _image_to_data_url(item: dict, max_bytes: int = 2 * 1024 * 1024) -> tuple[str, str, str] | None:
    """Encode an image item to (mime, base64_data, data_url) within max_bytes."""
    kind = item.get('kind')
    ref = str(item.get('ref') or '').strip()
    mime = str(item.get('mime') or 'image/png')
    if not ref:
        return None
    if kind == 'data_url' and ref.startswith('data:image/') and ',' in ref:
        head, b64 = ref.split(',', 1)
        mime = head[5:].split(';', 1)[0] or mime
        if len(b64) * 3 // 4 > max_bytes:
            return None
        return (mime, b64, ref)
    if kind == 'local_file':
        try:
            p = Path(ref)
            if not p.is_file() or p.stat().st_size > max_bytes:
                return None
            raw = p.read_bytes()
        except OSError:
            return None
        ext = p.suffix.lower().lstrip('.')
        mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif', 'png': 'image/png'}.get(ext, mime)
        b64 = base64.b64encode(raw).decode('ascii')
        return (mime, b64, f'data:{mime};base64,{b64}')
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
                   '-c', 'web_search="disabled"', '-c', 'notify=[]', '-c', 'analytics.enabled=false',
                   '-c', 'features.skip_host_skill_discovery=true', '-c', 'project_doc_max_bytes=0']
            for feat in CODEX_OFF:
                cmd += ['--disable', feat]
            cfg = home / 'config.toml'
            if cfg.is_file():
                with cfg.open('rb') as fp:
                    for name in tomllib.load(fp).get('mcp_servers', {}):
                        if re.fullmatch(r'[a-zA-Z0-9_-]+', name):
                            cmd += ['-c', f'mcp_servers.{name}.enabled=false']
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
                cwd=self.work_dir.name, env={**locator.clean_child_env(home), 'SECONDLOOK_COMPANION': '1'},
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
        try:
            while line := await target.stdout.readline():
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
        res = await self._call('thread/start', ephemeral=True, model=model, modelProvider='openai',
                               approvalPolicy='never', sandbox='read-only', cwd=self.work_dir.name,
                               environments=[], baseInstructions=contract)
        if res.get('approvalPolicy') != 'never' or (res.get('sandbox') or {}).get('type') != 'readOnly':
            raise ValueError('Codex 只读沙箱核验未通过。')
        tid = res['thread']['id']
        self._remember_thread_total(tid, {})
        return tid

    async def run_turn(self, tid: str, model: str, text: str, on_delta, *, low_effort: bool = False, effort: str | None = None, images: list[dict] | None = None, on_reset=None) -> dict:
        q: asyncio.Queue = asyncio.Queue()
        self._events[tid] = q
        text_only_input = [{'type': 'text', 'text': text}]
        full_input = list(text_only_input)
        encoded_count = 0
        for it in (images or [])[-2:]:
            if enc := _image_to_data_url(it):
                full_input.append({'type': 'image', 'url': enc[2]})
                encoded_count += 1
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
        try:
            try:
                await self._call('turn/start', **kw)
            except RuntimeError:
                if encoded_count == 0:
                    raise
                image_fallback = True
                sent_images = 0
                kw['input'] = text_only_input
                await self._call('turn/start', **kw)
            while True:
                method, params = await asyncio.wait_for(q.get(), 90)
                if method == '__channel_closed__':
                    raise RuntimeError(str(params.get('reason') or 'channel_closed'))
                if method == 'item/agentMessage/delta' and (d := params.get('delta')):
                    if ttft is None:
                        ttft = time.perf_counter() - t0
                    attempt_chunks.append(d)
                    on_delta(d)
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
            'image_count': sent_images, 'image_fallback': image_fallback, 'transient_retry': False,
        }

    async def _shutdown_proc_locked(self, reason: str) -> None:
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
            cmd = [locator.agy_cli_path(), 'acp', '--stdio', '--disable-telemetry',
                   '--include-default-customizations=false', '--gemini-dir', str(groot),
                   '--app-data-dir', 'antigravity-cli', '--agent', _AGY_OBSERVER_AGENT_NAME]
            agy_home = locator.agy_home(self.profile)
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
                cwd=self.work_dir.name,
                env={**locator.clean_child_env(agy_home_override=agy_home), 'SECONDLOOK_COMPANION': '1'},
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
        self._send({'id': rid, 'method': method, 'params': params})
        try:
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
        try:
            while line := await target.stdout.readline():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if 'id' in ev and 'method' in ev:
                    self.permission_requests += 1
                    self._send_to(target, {'id': ev['id'], 'result': {'outcome': {'outcome': 'cancelled'}}})
                elif 'id' in ev and (fut := self._pending.pop(ev['id'], None)) and not fut.done():
                    fut.set_result(ev)
                elif ev.get('method') == 'session/update':
                    p = ev.get('params') or {}; upd = p.get('update') or {}
                    su = upd.get('sessionUpdate')
                    if su == 'agent_message_chunk' and (cb := self._chunks.get(p.get('sessionId'))):
                        if c := (upd.get('content') or {}).get('text', ''):
                            cb(c)
                    elif su == 'tool_call':
                        tsid = p.get('sessionId')
                        if tsid:
                            self._turn_tool_calls[tsid] = self._turn_tool_calls.get(tsid, 0) + 1
        except asyncio.CancelledError:
            pass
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

    async def discover_models(self) -> list[dict] | None:
        """Dynamically query available AGY models/efforts via session/new and persist local cache when supported."""
        try:
            await self.start()
            ev = await self._call('session/new', {'cwd': self.work_dir.name, 'mcpServers': []}, 30)
            res = ev.get('result') or {}
            cat = self._parse_catalog(res)
            if cat:
                self.discovered_models = cat
                _save_cache = getattr(locator, 'save_agy_models_cache', None)
                if callable(_save_cache):
                    _save_cache(cat)
            return cat
        except Exception:
            return None

    async def open_thread(self, model: str, contract: str = '', *, effort: str | None = None, force_low: bool = False) -> str:
        sid = await self.open_session(model, force_low=force_low, effort=effort)
        if sid and contract:
            self._pending_contracts[sid] = contract
        return sid

    async def open_session(self, model: str, *, force_low: bool = False, effort: str | None = None) -> str:
        await self.start()
        ev = await self._call('session/new', {'cwd': self.work_dir.name, 'mcpServers': []}, 30)
        res = ev.get('result') or {}
        if cat := self._parse_catalog(res):
            self.discovered_models = cat
            _save_cache = getattr(locator, 'save_agy_models_cache', None)
            if callable(_save_cache):
                _save_cache(cat)
        sid = res.get('sessionId')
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

    async def run_turn(self, sid: str, model: str, text: str, on_delta, *, force_low: bool = False, effort: str | None = None, images: list[dict] | None = None, on_reset=None) -> dict:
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
        encoded_count = 0
        for it in (images or [])[-2:]:
            if enc := _image_to_data_url(it):
                full_prompt.append({'type': 'image', 'data': enc[1], 'mimeType': enc[0]})
                encoded_count += 1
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
                    data={'sid': cur_sid, 'effort': eff_req, 'error_type': type(e).__name__, 'error': str(e)[:200]},
                )
        try:
            try:
                res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': full_prompt}, AGY_TURN_TIMEOUT_S)
            except RuntimeError as e:
                if any(k in str(e).lower() for k in _AGY_TRANSIENT):
                    self._chunks.pop(cur_sid, None)
                    attempt_chunks = []
                    _reset_stream_state()
                    if on_reset is not None:
                        on_reset()
                    transient_retry = True
                    cur_sid = await self.open_session(model, force_low=force_low, effort=effort)
                    tracked_sids.add(cur_sid)
                    self._chunks[cur_sid] = _make_cb(attempt_chunks)
                    if eff_req in locator.VALID_EFFORTS:
                        self._session_effort[cur_sid] = eff_req
                    res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': full_prompt}, AGY_TURN_TIMEOUT_S)
                elif encoded_count > 0:
                    self._chunks.pop(cur_sid, None)
                    attempt_chunks = []
                    _reset_stream_state()
                    if on_reset is not None:
                        on_reset()
                    image_fallback = True
                    sent_images = 0
                    self._chunks[cur_sid] = _make_cb(attempt_chunks)
                    res = await self._call('session/prompt', {'sessionId': cur_sid, 'prompt': text_only_prompt}, AGY_TURN_TIMEOUT_S)
                else:
                    raise
        except (asyncio.TimeoutError, TimeoutError):
            trace_log.log_event(
                'core', 'channel', 'agy_turn_timeout',
                data={'sid': cur_sid, 'timeout_s': AGY_TURN_TIMEOUT_S},
            )
            await self.reset()
            raise TimeoutError(f'AGY 响应超时（>{AGY_TURN_TIMEOUT_S}s），通道已重置')
        finally:
            tool_call_count = sum(self._turn_tool_calls.pop(s, 0) for s in tracked_sids)
            for s in tracked_sids:
                self._chunks.pop(s, None)
        usage = (res.get('result') or {}).get('usage') or {}
        full_text = ''.join(attempt_chunks)
        if inline_err := _extract_agy_inline_error(full_text, usage):
            trace_log.log_event(
                'core', 'channel', 'agy_inline_error',
                data={'sid': cur_sid, 'error': inline_err[:300]},
            )
            await self.reset()
            raise AgyChannelError(f'AGY 上游报错：{inline_err}', channel_reset=True)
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
            'image_count': sent_images, 'image_fallback': image_fallback, 'transient_retry': transient_retry,
        }

    async def _shutdown_proc_locked(self) -> None:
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
        self._fail_pending('channel_closed')
        self._session_effort.clear()
        self._pending_contracts.clear()

    async def reset(self) -> None:
        """Close the stuck child process while preserving temp dirs so next start() recovers cleanly."""
        async with self._get_start_lock():
            await self._shutdown_proc_locked()

    async def close(self) -> None:
        async with self._get_start_lock():
            await self._shutdown_proc_locked()
            _cleanup_tempdir(self.work_dir)
            _cleanup_tempdir(self.gem_dir)


def _resolve_chat_endpoint(base_url: str) -> str:
    url = str(base_url or '').strip().rstrip('/')
    if not url:
        return ''
    if url.lower().endswith('/chat/completions'):
        return url
    return url + '/chat/completions'


def _resolve_api_key(raw: str) -> str:
    val = str(raw or '').strip()
    if not val:
        return ''
    m = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', val)
    if m:
        env_name = m.group(1) or m.group(2)
        return os.environ.get(env_name, '').strip()
    return val


def _normalize_openai_usage(raw) -> dict[str, int | float]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int | float] = {}
    for k in ('prompt_tokens', 'completion_tokens', 'total_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    p_details = raw.get('prompt_tokens_details')
    if isinstance(p_details, dict):
        cv = p_details.get('cached_tokens')
        if isinstance(cv, int) and not isinstance(cv, bool):
            out['cached_tokens'] = cv
    if 'cached_tokens' not in out and 'prompt_cache_hit_tokens' in out:
        out['cached_tokens'] = out['prompt_cache_hit_tokens']
    c_details = raw.get('completion_tokens_details')
    if isinstance(c_details, dict):
        rv = c_details.get('reasoning_tokens')
        if isinstance(rv, int) and not isinstance(rv, bool):
            out['reasoning_tokens'] = rv
    oc = raw.get('opencode')
    if isinstance(oc, dict):
        for src_k, dst_k in (('list_cost', 'opencode_list_cost'), ('allowance', 'opencode_allowance')):
            nv = oc.get(src_k)
            if isinstance(nv, (int, float)) and not isinstance(nv, bool):
                out[dst_k] = float(nv)
        oc_tok = oc.get('tokens')
        if isinstance(oc_tok, dict):
            cr = oc_tok.get('cache_read')
            if isinstance(cr, int) and not isinstance(cr, bool) and 'cached_tokens' not in out:
                out['cached_tokens'] = cr
    return out


class OpenAICompatChannel:
    """Zero-dependency OpenAI-compatible HTTP/SSE companion channel (stdlib only)."""

    def __init__(
        self,
        base_url: str,
        api_key: str = '',
        *,
        timeout_s: float = OPENAI_TURN_TIMEOUT_S,
        max_threads: int = 64,
    ) -> None:
        self.base_url = str(base_url or '').strip().rstrip('/')
        self.endpoint = _resolve_chat_endpoint(self.base_url)
        self._raw_api_key = str(api_key or '').strip()
        self.timeout_s = float(timeout_s)
        self.max_threads = max(1, int(max_threads))
        self._threads: dict[str, dict] = {}
        self._no_stream_options = False
        self._closed = False
        self._active_resps: set = set()
        self._resp_lock = threading.Lock()

    def _redact(self, text: str, key: str) -> str:
        s = str(text or '')
        if key:
            s = s.replace(key, '***')
        if self._raw_api_key and not self._raw_api_key.startswith('$'):
            s = s.replace(self._raw_api_key, '***')
        return s

    def _evict_if_needed(self) -> None:
        while len(self._threads) >= self.max_threads:
            oldest = next(iter(self._threads))
            self._threads.pop(oldest, None)

    async def open_thread(self, model: str, instructions: str = '', *, effort: str | None = None) -> str:
        self._evict_if_needed()
        tid = f'oai-{uuid.uuid4().hex[:12]}'
        self._threads[tid] = {'model': str(model or ''), 'system': str(instructions or ''), 'messages': []}
        return tid

    def _sync_stream_request(
        self,
        payload: dict,
        key: str,
        on_chunk,
        on_reasoning,
        tid: str = '',
    ) -> tuple[str, int, dict[str, int | float]]:
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream, application/json',
            'User-Agent': 'SecondLook/2.0 (OpenAI-Compatible Client)',
        }
        if key:
            headers['Authorization'] = f'Bearer {key}'
        if tid and 'opencode.ai' in self.endpoint.lower():
            headers['x-opencode-session'] = str(tid)
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers=headers,
            method='POST',
        )
        chunks: list[str] = []
        reasoning_chars = 0
        usage: dict[str, int] = {}
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                with self._resp_lock:
                    if self._closed:
                        raise RuntimeError('channel_closed')
                    self._active_resps.add(resp)
                try:
                    ctype = str(resp.headers.get('Content-Type') or '').lower()
                    if 'application/json' in ctype and 'event-stream' not in ctype:
                        body = json.loads(resp.read().decode('utf-8', errors='replace'))
                        if isinstance(body, dict):
                            usage = _normalize_openai_usage(body.get('usage'))
                            choices = body.get('choices') or []
                            if choices and isinstance(choices[0], dict):
                                msg = choices[0].get('message') or {}
                                rtxt = msg.get('reasoning_content')
                                if isinstance(rtxt, str) and rtxt:
                                    reasoning_chars += len(rtxt)
                                    on_reasoning(rtxt)
                                txt = msg.get('content')
                                if isinstance(txt, str) and txt:
                                    chunks.append(txt)
                                    on_chunk(txt)
                        return ''.join(chunks), reasoning_chars, usage

                    for raw_line in resp:
                        if self._closed:
                            break
                        line = raw_line.decode('utf-8', errors='replace').strip()
                        if not line or line.startswith(':'):
                            continue
                        if not line.startswith('data:'):
                            continue
                        data_str = line[5:].strip()
                        if data_str == '[DONE]':
                            break
                        try:
                            evt = json.loads(data_str)
                        except ValueError:
                            continue
                        if not isinstance(evt, dict):
                            continue
                        if isinstance(evt.get('usage'), dict):
                            usage = _normalize_openai_usage(evt['usage'])
                        choices = evt.get('choices') or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        delta = choices[0].get('delta') or {}
                        if isinstance(delta, dict):
                            rtxt = delta.get('reasoning_content')
                            if isinstance(rtxt, str) and rtxt:
                                reasoning_chars += len(rtxt)
                                on_reasoning(rtxt)
                            txt = delta.get('content')
                            if isinstance(txt, str) and txt:
                                chunks.append(txt)
                                on_chunk(txt)
                finally:
                    with self._resp_lock:
                        self._active_resps.discard(resp)
        except urllib.error.HTTPError as e:
            err_body = ''
            try:
                err_body = e.read().decode('utf-8', errors='replace')[:400]
            except Exception:
                pass
            raise _HttpStatusError(e.code, self._redact(f'HTTP {e.code}: {err_body or e.reason}', key)) from None
        except Exception as e:
            raise RuntimeError(self._redact(f'{type(e).__name__}: {e}', key)) from None
        return ''.join(chunks), reasoning_chars, usage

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
        if not self.endpoint:
            raise RuntimeError('custom_api_missing_base_url')
        state = self._threads.get(tid)
        if state is None:
            state = {'model': str(model or ''), 'system': '', 'messages': []}
            self._threads[tid] = state
        key = _resolve_api_key(self._raw_api_key)
        loop = asyncio.get_running_loop()
        t0 = time.perf_counter()
        ttft: float | None = None

        def _mark_ttft() -> None:
            nonlocal ttft
            if ttft is None:
                ttft = time.perf_counter() - t0

        def _emit_chunk(chunk: str) -> None:
            _mark_ttft()
            if on_delta is not None:
                loop.call_soon_threadsafe(on_delta, chunk)

        def _emit_reasoning(_chunk: str) -> None:
            _mark_ttft()

        messages: list[dict] = []
        if state['system']:
            messages.append({'role': 'system', 'content': state['system']})
        messages.extend(state['messages'])

        img_parts: list[dict] = []
        for it in (images or [])[-2:]:
            if enc := _image_to_data_url(it):
                img_parts.append({'type': 'image_url', 'image_url': {'url': enc[2]}})

        sent_images = len(img_parts)
        image_fallback = False

        def _build_payload(*, with_images: bool, with_stream_options: bool) -> dict:
            user_content: object = text
            if with_images and img_parts:
                user_content = [{'type': 'text', 'text': text}] + img_parts
            pl: dict = {
                'model': str(model or state.get('model') or ''),
                'messages': messages + [{'role': 'user', 'content': user_content}],
                'stream': True,
            }
            if with_stream_options:
                pl['stream_options'] = {'include_usage': True}
            return pl

        use_images = sent_images > 0
        use_so = not self._no_stream_options
        full_text = ''
        reasoning_chars = 0
        usage: dict[str, int] = {}

        for _attempt in range(3):
            payload = _build_payload(with_images=use_images, with_stream_options=use_so)
            try:
                full_text, reasoning_chars, usage = await asyncio.to_thread(
                    self._sync_stream_request, payload, key, _emit_chunk, _emit_reasoning, tid,
                )
                break
            except _HttpStatusError as e:
                if e.status == 400 and use_so:
                    use_so = False
                    self._no_stream_options = True
                    if on_reset is not None:
                        on_reset()
                    continue
                if e.status in (400, 422) and use_images:
                    use_images = False
                    image_fallback = True
                    sent_images = 0
                    if on_reset is not None:
                        on_reset()
                    continue
                raise RuntimeError(str(e)) from None

        state['messages'].append({'role': 'user', 'content': text})
        state['messages'].append({'role': 'assistant', 'content': full_text})
        return {
            'tid': tid,
            'ttft': ttft,
            'total': time.perf_counter() - t0,
            'usage': usage,
            'text': full_text,
            'reasoning_chars': reasoning_chars,
            'image_count': sent_images,
            'image_fallback': image_fallback,
        }

    def abort(self) -> None:
        self._closed = True
        with self._resp_lock:
            resps = list(self._active_resps)
            self._active_resps.clear()
        for r in resps:
            try:
                r.close()
            except Exception:
                pass

    async def reset(self) -> None:
        self.abort()

    async def close(self) -> None:
        self.abort()
        self._threads.clear()


class _HttpStatusError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
