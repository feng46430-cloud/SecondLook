"""Persistent local helper for AGY live reviews, after-answer checks and continuity."""
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

import context
import continuity
import live_codex
import review

LIMIT = 3
POLICY = review.policy(True) + '\n' + continuity.AFTER + '\n'
SCHEMA = json.loads(review.SCHEMA.read_text(encoding='utf8'))
ANSWER = continuity.schema(SCHEMA)
REVISION = live_codex.REVISION
REVISION_RULES = live_codex.REVISION_RULES


def output(num, **data):
    print(json.dumps(dict(num=num, **data), ensure_ascii=False), flush=True)


def _recent_iso(stamp, now=None):
    if not isinstance(stamp, str) or not stamp.strip():
        return False
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    age = (time.time() if now is None else now) - parsed.timestamp()
    return -30 <= age < 1200


def latest_answer(data, prefix=None, *, now=None):
    """Inspect the end of an AGY desktop transcript. Never infer completion from silence."""
    uid = data['id']
    if data['provider'] != 'AGY' or not data.get('withContext'):
        return None
    _, _, path, _ = next(context.records('AGY', uid))
    model = context.model_for('AGY', uid)
    if not context.supported(model) or model != context.canonical_model('AGY', data['model']):
        return None
    stat = path.stat()
    with path.open('rb') as f:
        f.seek(max(0, stat.st_size - 262144))
        tail = f.read(262144)
    if not tail.endswith(b'\n'):
        return None
    lines = tail.splitlines()
    if stat.st_size > len(tail):
        lines = lines[1:]
    for line in reversed(lines):
        if not line.strip():
            continue
        row = json.loads(line)
        if (row.get('source') != 'MODEL' or row.get('type') != 'PLANNER_RESPONSE'
                or row.get('status') != 'DONE' or row.get('tool_calls')):
            return None
        if not _recent_iso(row.get('created_at'), now=now):
            return None
        msg = context.message(row, False)
        if not msg or msg[0] != 'assistant':
            return None
        review.check_live(msg[1])
        if prefix is not None:
            history = json.loads(prefix)['history']
            if not history or history[-1] != dict(role='assistant', text=msg[1]):
                return None
        if path.stat().st_mtime_ns != stat.st_mtime_ns:
            return None
        step = str(row.get('step_index', ''))
        return hashlib.sha256((uid + '\n' + step + '\n' + msg[1]).encode()).hexdigest()
    return None


class Server:
    def __init__(self, cwd):
        self.cwd = cwd
        self.prefixes = review.PrefixCache(LIMIT)
        self.memo = review.DraftMemo()
        self.tracker = continuity.Tracker(store_dir=continuity.default_store_dir())

    async def dispatch_agy(self, model, prompt, schema_obj):
        cli, base_cmd = review.agy_command(model, review.SCHEMA)
        with tempfile.TemporaryDirectory(prefix='SecondLook-agy-') as folder:
            schema_path = Path(folder) / 'schema.json'
            schema_path.write_text(json.dumps(schema_obj, ensure_ascii=False), encoding='utf8')
            cmd = list(base_cmd)
            cmd[cmd.index('--json-schema') + 1] = str(schema_path)
            payload = json.dumps({'event': 'user', 'message': {'content': prompt}}, ensure_ascii=False) + '\n'
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=folder,
                env=review.child_env(),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(payload.encode('utf8')), 145)
            except BaseException:
                if proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                raise
            if proc.returncode:
                msg = raw_err.decode('utf8', 'replace').lower()
                cause = '请检查平台登录、连接和模型可用性。'
                if 'quota' in msg or 'usage limit' in msg:
                    cause = '请检查模型额度。'
                if 'not supported' in msg or 'not found' in msg or 'not recognized' in msg:
                    cause = '当前客户端可能不支持此型号或参数。'
                raise ValueError(f'平台复核失败 ({proc.returncode})。' + cause + '没有改用其他模型。')
            raw = raw_out.decode('utf8', 'replace').strip()
            return await asyncio.to_thread(review.verify_agy_result, raw, model, cli)

    async def run(self, num, data):
        start = time.perf_counter()

        def ms():
            return round((time.perf_counter() - start) * 1000)

        after = data.get('after') is True
        basis = data.get('basis')
        if after or basis:
            if (not data.get('answerId') or (after and (data['draft'] or basis))
                    or latest_answer(data) != data['answerId']):
                raise ValueError('上轮答复已变化。')
            if basis:
                basis = review.checked(basis, '', after=True)
        model = review.validate(data, after_answer=after)
        key = ('AGY', data['id'], model)
        prefix, info = '', {}
        if data.get('withContext') is True:
            prefix, info = self.prefixes.get('AGY', data['id'], model)
        history = json.loads(prefix)['history'] if prefix else []
        if not prefix:
            self.tracker.clear(key)
        trail = self.tracker.hints(key, history, data.get('learned'),data.get('practice'))

        def verify():
            if (review.validate(data, after_answer=after) != model
                    or (prefix and self.prefixes.get('AGY', data['id'], model)[0] != prefix)
                    or ((after or basis) and latest_answer(data, prefix) != data['answerId'])):
                raise ValueError('对话有新消息，已丢弃旧建议。')

        version = secrets.token_hex(3) if basis else '0'
        cached = self.memo.lookup(data,prefix)
        if cached:
            verify()
            self.tracker.watch(key,history,data,cached)
            output(num,**cached,metrics=dict(total=ms(),turns=0,mode='原稿和前文未变',**info))
            return
        partial=info.get('partial',True)
        if self.tracker.trial.ready(key,history,data,partial) and continuity.discussion(data['draft']):
            verify()
            deferred=self.tracker.try_defer(key,history,data,partial)
            if deferred:
                output(num,**deferred,metrics=dict(total=ms(),turns=0,mode='本轮只做答后核查',**info))
                return
        payload = dict(preference=data['preference'], draft=data['draft'], trail=trail)
        if after:
            payload['stage'] = '答后独立意见'
            schema = live_codex.answer_schema(trail)
            rules = POLICY
        elif basis:
            payload.update(stage='核对新稿', basis=basis, v=version)
            schema = REVISION
            rules = POLICY + REVISION_RULES
        else:
            schema = SCHEMA
            rules = review.policy(True)

        prompt = rules + '\n' + ((prefix + '\n') if prefix else '') + json.dumps(payload, ensure_ascii=False)
        verify()
        metrics = dict(ready=ms(), turns=1, **info)
        metrics['sent'] = ms()
        raw = await self.dispatch_agy(model, prompt, schema)
        verify()
        if after:
            advice = live_codex.assess_answer(self.tracker,key,prefix,raw)
            self.tracker.trial.learn(key,history,data,raw,advice,partial)
            metrics['mode'] = '答后独立意见'
        elif basis:
            advice = live_codex.revision_result(json.dumps(raw, ensure_ascii=False), version, data['draft'],basis)
            metrics['reused']=advice.pop('reused',0)
            metrics['mode'] = '核对上轮意见与新稿'
        else:
            advice = review.checked(raw, data['draft'])
        if not after:
            self.tracker.watch(key,history,data,advice)
        if prefix and not after:
            advice['contextTag'] = review.context_tag(prefix)
            self.memo.remember(data,prefix,advice)
        output(num, **advice, metrics=dict(metrics, total=ms()))

    async def handle(self, num, op, data):
        try:
            if data.get('provider') != 'AGY' or not context.ID.fullmatch(data.get('id', '')):
                raise ValueError('当前会话不能使用 AGY 复核。')
            self.tracker.prune()
            if op == 'check':
                model = context.canonical_model('AGY', data['model'])
                if not context.supported(model):
                    raise ValueError('模型已变化')
                prefix, _ = self.prefixes.get('AGY', data['id'], model)
                output(num, contextTag=review.context_tag(prefix))
            elif op == 'latest':
                output(num, answerId=latest_answer(data))
            elif op == 'prepare':
                model = context.model_for('AGY', data['id'])
                if (model != context.canonical_model('AGY', data.get('model'))
                        or not any(t['id'] == data['id'] and t['provider'] == 'AGY' and t['title'] == data.get('page')
                                   for t in context.menu(True, 'AGY'))):
                    raise ValueError('会话或模型已变动。')
                info = {}
                if data.get('withContext') is True:
                    _, info = self.prefixes.get('AGY', data['id'], model)
                output(num, prepared=True, hit=bool(info.get('localHit')), metrics=info)
            elif op == 'review' and data.get('live') is True:
                await self.run(num, data)
        except asyncio.CancelledError:
            raise
        except (RuntimeError, OSError, TimeoutError, BrokenPipeError, KeyError, StopIteration, json.JSONDecodeError):
            output(num, error='AGY 客户端未完成复核，未更换模型。')
        except ValueError as exc:
            output(num, error=str(exc))
        except Exception:
            output(num, error='无法核对 AGY 会话或模型，已停止。')


async def main(cwd):
    client = Server(cwd)
    jobs = {}
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            msg = json.loads(line)
            num = msg['num']
            if msg['op'] == 'cancel':
                if num in jobs:
                    jobs[num].cancel()
            else:
                task = asyncio.create_task(client.handle(num, msg['op'], msg['data']))
                jobs[num] = task
                task.add_done_callback(lambda _, n=num: jobs.pop(n, None))
                del task
            del msg, line
    finally:
        current = list(jobs.values())
        for task in current:
            task.cancel()
        await asyncio.gather(*current, return_exceptions=True)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf8')
    with tempfile.TemporaryDirectory(prefix='SecondLook-agy-host-') as folder:
        asyncio.run(main(folder))
