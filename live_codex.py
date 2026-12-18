"""Use a blank fork source for affinity. Only ephemeral children receive user data."""
import asyncio
import datetime
from collections import OrderedDict
import hashlib
import itertools
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
import tomllib

import context
import review
import continuity
import pulse

LIMIT = 3
MARKER = 'SecondLook · 仅用于隔离临时复核。'
POLICY = review.policy(True)+'\n'+continuity.AFTER+'\n'
SCHEMA = json.loads(review.SCHEMA.read_text(encoding="utf8"))
REVISION = dict(type="object", additionalProperties=False, required=["v","r","mark","sketch","method","when"],
                properties=dict(v=dict(type="string"), r=dict(type="array",items=dict(type="string")),
                    method=SCHEMA["properties"]["method"],when=SCHEMA["properties"]["when"],
                    mark=SCHEMA["properties"]["mark"],sketch=SCHEMA["properties"]["sketch"]))
REVISION_RULES = """
只在输入含 v 时，原样返回最新 v，r 是 ["keep"] 或完整的 [decision,goal,why,change,draft,angle] 字符串数组。
最新 draft 是完整原文。每次输入更新后，重新判断用户的限制、否定和转向。旧建议不代表用户同意。仅在 basis 仍完全适用时，goal、why、change 中未变项可用空串沿用，其他项必须按新稿给出。explore 和 probe 的 draft 只写补句。angle 按最新全文判定。when、method、mark 和 sketch 在 r 之外同级返回，以最新稿为准。
"""
OFF = ("hooks", "plugins", "apps", "shell_tool", "unified_exec", "multi_agent",
       "multi_agent_v2", "code_mode", "sleep_tool", "image_generation", "memories", "shell_snapshot")


# A proactive interruption needs two independently verifiable anchors.
ANSWER = continuity.schema(SCHEMA)
# A text-only follow-up to a deliberately skipped draft needs no composer
# highlight, optional sketch or draft timing. Keep all evidence gates.
_trial_props={k:v for k,v in ANSWER['properties'].items() if k not in ('sketch','mark','when')}
TRIAL_ANSWER=dict(ANSWER,properties=_trial_props,required=list(_trial_props))


def answer_schema(trail):
    if trail.get('checkAnswer') and trail.get('previous')==continuity.TRIAL_NOTE:
        return TRIAL_ANSWER
    return ANSWER


def answer_result(raw, prefix):
    result=review.checked(raw,'',after=True)
    if result['decision']=='keep':
        return result
    history=json.loads(prefix)['history']
    origin,evidence=raw.get('origin'),raw.get('evidence')
    if not (all(isinstance(q,str) and q.strip() and len(q)<=120 for q in (origin,evidence))
            and history and history[-1]['role']=='assistant' and evidence in history[-1]['text']
            and any(m['role']=='user' and origin in m['text'] for m in history)):
        return dict(decision='keep',goal='',why='',change='',draft='',angle='none')
    review.check_live(origin)
    review.check_live(evidence)
    return dict(result,origin=origin,evidence=evidence)


def assess_answer(tracker,key,prefix,raw):
    history=json.loads(prefix)['history']
    advice=answer_result(raw,prefix)
    if raw.get('decision')!='keep' and advice['decision']=='keep':
        advice['routeReason']='unverified'
    if raw.get('signal')=='opportunity':
        latest=next((m['text'] for m in reversed(history) if m['role']=='user'),'')
        seed=continuity.quote(raw.get('seed'),history[:-1])
        if not seed or seed==advice.get('evidence'):
            advice=dict(continuity.quiet(),routeReason='unverified')
        elif review.method_fixed(latest):
            advice=dict(continuity.quiet(),routeReason='locked')
    return tracker.settle(key,history,raw,advice)


def output(num, **data):
    print(json.dumps(dict(num=num, **data), ensure_ascii=False), flush=True)


def history_parts(prefix):
    """Keep message boundaries stable when a new exchange is appended."""
    doc=json.loads(prefix)
    for entry in doc['history']:
        yield json.dumps(dict(history=[entry],partial=doc['partial']),
                         ensure_ascii=False,separators=(',',':'))


def completion_ms(row):
    # A task_complete payload has whole seconds. Its own event timestamp
    # gives the subsecond part. Fail closed without breaking normal review.
    try:
        stamp=datetime.datetime.fromisoformat(row['timestamp'].replace('Z','+00:00'))
        if stamp.tzinfo is not None:
            ms=round(stamp.timestamp()*1000)
            if 0<=ms-row['payload']['completed_at']*1000<1000:
                return ms
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def latest_answer(data, prefix=None, *, timing=None):
    """Inspect just the end of the foreground rollout. Never infer completion from silence."""
    uid=data['id']
    if data['provider']!='Codex' or not data.get('withContext'):
        return None
    _,_,path,model=next(context.records('Codex',uid))
    if not context.supported(model) or model!=data['model']:
        return None
    stat=path.stat()
    with path.open('rb') as f:
        f.seek(max(0,stat.st_size-131072))
        tail=f.read(131072)
    if not tail.endswith(b'\n') or b'"task_complete"' not in tail:
        return None
    lines=tail.splitlines()
    if stat.st_size>len(tail):
        lines=lines[1:]
    completed=None
    for line in reversed(lines):
        row=json.loads(line)
        payload=row['payload']
        if row['type']=='token_usage_record' or (row['type']=='event_msg' and payload.get('type') in ('token_count','item_completed')):
            continue
        if completed is None:
            if row['type']!='event_msg' or payload.get('type')!='task_complete':
                return None
            if not 0<=time.time()-payload['completed_at']<1200 or not payload.get('turn_id'):
                return None
            completed=payload
            completion_event=row
            continue
        if row['type']=='event_msg' and payload.get('type') in ('agent_message','turn_diff'):
            continue
        msg=context.message(row,True)
        if not msg or msg[0]!='assistant' or msg[1]!=(completed.get('last_agent_message') or '').split('<oai-mem-citation>')[0].strip():
            return None
        review.check_live(msg[1])
        if prefix is not None and json.loads(prefix)['history'][-1]!=dict(role='assistant',text=msg[1]):
            return None
        if path.stat().st_mtime_ns!=stat.st_mtime_ns:
            return None
        if timing is not None:
            timing['completionMs']=completion_ms(completion_event)
        return hashlib.sha256((uid+'\n'+completed['turn_id']+'\n'+msg[1]).encode()).hexdigest()
    return None


def revision_result(text,version,draft,basis=None):
    packet=json.loads(text)
    if not isinstance(packet,dict) or packet.get('v')!=version:
        raise ValueError('未确认最新输入，已丢弃旧建议。')
    fields=packet.get('r')
    if fields==['keep']:
        fields=['keep','','','','']
    columns=review.FIELDS
    if isinstance(fields,list) and len(fields)==len(columns)+1:
        columns+=('angle',)
    if not isinstance(fields,list) or len(fields)!=len(columns):
        raise ValueError('本轮修订不完整，未显示初判。')
    value=dict(zip(columns,fields), mark=packet.get('mark'),sketch=packet.get('sketch'),method=packet.get('method'),when=packet.get('when'))
    reused=0
    if basis and value['decision']!='keep':
        for name in ('goal','why','change'):
            if value[name]=='':
                value[name]=basis[name]
                reused+=1
    result=review.checked(value,draft)
    if reused and result['decision']!='keep':
        result['reused']=reused
    return result


class Server:
    def __init__(self, cwd):
        self.cwd = cwd
        self.idle = OrderedDict()
        self.bases = OrderedDict()
        self.forks = True
        self.prefixes = review.PrefixCache(LIMIT)
        self.memo = review.DraftMemo()
        self.tracker = continuity.Tracker(store_dir=continuity.default_store_dir())
        self.busy = {}
        self.commits = {}
        self.refills = set()
        self.next_id = itertools.count(1)
        self.pending = {}
        self.lock = asyncio.Lock()

    async def start(self):
        cmd = [review.codex_path(), 'app-server', '--listen', 'stdio://']
        for feature in OFF:
            cmd += ['--disable', feature]
        for setting in ('web_search="disabled"', 'notify=[]', 'analytics.enabled=false',
                        'features.skip_host_skill_discovery=true'):
            cmd += ['-c', setting]
        cfg = context.HOME / '.codex/config.toml'
        if cfg.exists():
            with cfg.open('rb') as f:
                for name in tomllib.load(f).get('mcp_servers', {}):
                    if not re.fullmatch('[a-zA-Z0-9_-]+', name):
                        raise ValueError("无法隔离当前 MCP 配置。")
                    cmd += ['-c', f'mcp_servers.{name}.enabled=false']
        self.process = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4*1024*1024, cwd=self.cwd, env=review.child_env())
        self.listener = asyncio.create_task(self.receive())
        await self.call('initialize', clientInfo=dict(name='secondlook', title='SecondLook', version='1.0'),
                        capabilities=dict(experimentalApi=True))
        self.send(dict(method='initialized', params={}))
        cfg = (await self.call('config/read'))['config']
        if any(s.get('enabled') is not False for s in cfg.get('mcp_servers', {}).values()) or any(
                cfg['features'].get(k) is not False for k in OFF):
            raise ValueError("未核实只读环境。")
        status = await self.call('mcpServerStatus/list')
        if any(s.get('tools') for s in status['data']):
            raise ValueError("只读环境仍有外部工具。")

    def send(self, message):
        data = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False)
        self.process.stdin.write((data+'\n').encode())

    async def call(self, method, **params):
        if self.listener.done():
            raise RuntimeError("client stopped")
        num = next(self.next_id)
        future = self.pending[num] = asyncio.get_running_loop().create_future()
        try:
            self.send(dict(id=num, method=method, params=params))
            return await asyncio.wait_for(future, 12)
        finally:
            self.pending.pop(num, None)

    async def receive(self):
        try:
            while line := await self.process.stdout.readline():
                msg = json.loads(line)
                if 'id' in msg:
                    if 'method' in msg:
                        self.send(dict(id=msg['id'],error=dict(code=-32601,message='No tools or approvals')))
                        continue
                    future = self.pending.get(msg['id'])
                    if future is not None and not future.done():
                        if 'error' in msg:
                            future.set_exception(RuntimeError())
                        else:
                            future.set_result(msg['result'])
                    continue
                method = msg.get('method')
                data = msg.get('params') or {}
                events = self.busy.get(data.get('threadId'))
                if events is not None and method in ('model/rerouted', 'item/completed',
                        'item/agentMessage/delta','turn/completed','thread/tokenUsage/updated'):
                    events.put_nowait((method,data))
                # Do not retain the previous message in the idle reader.
                del msg, data, line
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(RuntimeError())
            for queue in self.busy.values():
                queue.put_nowait(('closed',{}))

    async def drop(self, tid):
        await self.call('thread/unsubscribe', threadId=tid)

    def check_thread(self,res,model,ephemeral):
        t=res['thread']
        if (t['ephemeral'] is not ephemeral or res['model']!=model or
                res['modelProvider']!='openai' or res['approvalPolicy']!='never' or
                res['sandbox']['type']!='readOnly' or res['sandbox'].get('networkAccess') or
                Path(t['cwd']).resolve()!=Path(self.cwd).resolve() or t['turns'] or t.get('preview')):
            raise ValueError("模型或复核环境不匹配。")

    async def fingerprint(self,tid):
        # A source is never a user's thread. Fail closed on edits, renames, moves
        # or real turns, including before removing our own empty source.
        t=(await self.call('thread/read',threadId=tid,includeTurns=True))['thread']
        path=Path(t['path']).resolve(strict=True)
        if (t['id']!=tid or t['sessionId']!=tid or t.get('name') or t.get('preview') or t['turns']
                or t['historyMode']!='paginated' or Path(t['cwd']).resolve()!=Path(self.cwd).resolve()
                or not path.is_relative_to((context.HOME/'.codex/sessions').resolve())
                or not path.name.endswith(tid+'.jsonl')):
            raise ValueError("空白来源已变化。")
        data=path.read_bytes()
        rows=[json.loads(line) for line in data.splitlines()]
        if (rows[0]['payload']['id']!=tid or rows[-1]['payload'].get('role')!='developer' or
                rows[-1]['payload']['content'][0]['text']!=MARKER or
                any(context.message(r,True) for r in rows)):
            raise ValueError("空白来源内容不匹配。")
        return hashlib.sha256(data).digest()

    async def retire(self,key):
        base=self.bases.pop(key,None)
        if base is None:
            return
        tid,stamp=base
        try:
            if stamp==await self.fingerprint(tid):
                await self.call('thread/delete',threadId=tid)
                return
        except Exception:
            pass
        self.forks=False

    async def branch(self,key,options):
        if key not in self.bases:
            if len(self.bases)>=LIMIT:
                await self.retire(next(iter(self.bases)))
                if not self.forks:
                    raise ValueError("无法释放空白来源。")
            root=await self.call('thread/start',ephemeral=False,historyMode='paginated',**options)
            self.check_thread(root,key[1],False)
            tid=root['thread']['id']
            # Empty threads have no rollout to fork. A constant marker materializes
            # the source locally without a model call. No request data goes here.
            await self.call('thread/inject_items',threadId=tid,items=[
                dict(type='message',role='developer',content=[dict(type='input_text',text=MARKER)])])
            self.bases[key]=tid,await self.fingerprint(tid)
        tid,stamp=self.bases[key]
        self.bases.move_to_end(key)
        if stamp!=await self.fingerprint(tid):
            raise ValueError("空白来源已变化。")
        result=await self.call('thread/fork',threadId=tid,ephemeral=True,excludeTurns=True,**options)
        child=result['thread']
        try:
            self.check_thread(result,key[1],True)
            if (child.get('forkedFromId')!=tid or child['id']==tid or child.get('path') or
                    stamp!=await self.fingerprint(tid)):
                raise ValueError("临时分支未通过核验。")
        except Exception:
            await self.drop(child['id'])
            raise
        return result

    async def open(self, key, take=False, prefix=''):
        async with self.lock:
            _, model = key
            tid,prepared = self.idle.pop(key, (None,''))
            if tid and prepared!=prefix:
                await self.drop(tid)
                tid=None
            hit = tid is not None
            if not tid:
                if len(self.idle) >= LIMIT:
                    await self.drop(self.idle.popitem(last=False)[1][0])
                options=dict(model=model, modelProvider='openai',
                    approvalPolicy='never', cwd=self.cwd, sandbox='read-only',
                    baseInstructions=POLICY+REVISION_RULES, developerInstructions='只读同行复核。禁止工具、转派和执行。只返回结构化评议。')
                res=None
                if prefix and self.forks:
                    opening=asyncio.create_task(self.branch(key,options))
                    try:
                        # Do not lose ownership of a source if the composer closes
                        # between creating it and receiving its local fingerprint.
                        res=await asyncio.shield(opening)
                    except asyncio.CancelledError:
                        try:
                            unused=await opening
                            await self.drop(unused['thread']['id'])
                        except Exception:
                            self.forks=False
                        raise
                    except Exception:
                        self.forks=False
                        await self.retire(key)
                if res is None:
                    res=await self.call('thread/start',ephemeral=True,**options)
                tid = res['thread']['id']
                try:
                    self.check_thread(res,model,True)
                except Exception:
                    await self.drop(tid)
                    raise
                if prefix:
                    # Local app-server history, never a privileged instruction.
                    # No model turn runs until a new draft passes the live checks.
                    try:
                        await self.call('thread/inject_items',threadId=tid,items=[
                            dict(type='message',role='user',content=[dict(type='input_text',text=part)])
                            for part in history_parts(prefix)])
                    except BaseException:
                        await self.drop(tid)
                        raise
            if not take:
                self.idle[key] = tid,prefix
            return tid,hit

    async def refill(self,key,prefix):
        try:
            await self.open(key,prefix=prefix)
        except Exception:
            # No draft has been sent on this slot. A later request can create a new one.
            pass

    async def run(self, num, data):
        start = time.perf_counter()
        def ms():
            return round((time.perf_counter()-start)*1000)
        preview=data.get('preview') is True
        after=data.get('after') is True
        basis=data.get('basis')
        if after or basis:
            if (not data.get('answerId') or preview or (after and (data['draft'] or basis))
                    or latest_answer(data)!=data['answerId']):
                raise ValueError('上轮答复已变化。')
            if basis:
                basis=review.checked(basis,'',after=True)
        events=asyncio.Queue()
        if preview:
            self.commits[num]=events
        model = review.validate(data,after_answer=after)
        key = data['id'],model
        prefix,info='',{}
        if data.get('withContext') is True:
            prefix,info=self.prefixes.get('Codex',*key)
        history=json.loads(prefix)['history'] if prefix else []
        if not prefix:
            self.tracker.clear(key)
        cached=self.memo.lookup(data,prefix)
        partial=info.get('partial',True)
        wait_for_final=(not cached and preview and self.tracker.trial.ready(key,history,data,partial)
                        and continuity.may_wait(data['draft']))
        if (cached or wait_for_final) and preview:
            # The first clause may match an old draft. Only a committed full match is reusable.
            kind,event=await asyncio.wait_for(events.get(),40)
            latest=event['draft']
            if kind!='commit' or not latest.startswith(data['draft']) or len(latest)>8000:
                raise ValueError('前段已修改或过期。')
            if latest!=data['draft'] or (cached and not self.memo.lookup(data,prefix)):
                return await self.run(num,dict(data,draft=latest,preview=False))
        if cached:
            if review.validate(data)!=model or self.prefixes.get('Codex',*key)[0]!=prefix:
                raise ValueError('原对话已更新，未复用旧建议。')
            self.tracker.watch(key,history,data,cached)
            output(num,**cached,metrics=dict(total=ms(),turns=0,mode='原稿和前文未变',**info))
            return
        if self.tracker.trial.ready(key,history,data,partial) and continuity.discussion(data['draft']):
            if review.validate(data)!=model or self.prefixes.get('Codex',*key)[0]!=prefix:
                raise ValueError('原对话已更新，已取消本次减量。')
            deferred=self.tracker.try_defer(key,history,data,partial)
            if deferred:
                output(num,**deferred,metrics=dict(total=ms(),turns=0,mode='本轮只做答后核查',**info))
                return
        if wait_for_final:
            return await self.run(num,dict(data,preview=False))
        trail=self.tracker.hints(key,history,data.get('learned'),data.get('practice'))
        was_ready=key in self.idle
        tid, hit = await self.open(key, take=True,prefix=prefix)
        metrics = dict(hit=was_ready and hit, ready=ms(), affinity=self.forks and key in self.bases, **info)
        self.busy[tid] = events
        turn_id = None
        try:
            def verify():
                if (review.validate(data,after_answer=after)!=model
                        or (prefix and self.prefixes.get('Codex',*key)[0]!=prefix)
                        or ((after or basis) and latest_answer(data,prefix)!=data['answerId'])):
                    raise ValueError('对话有新消息，已丢弃旧建议。')
            def inputs():
                payload=dict(preference=data['preference'],draft=data['draft'],trail=trail)
                if after:
                    payload['stage']='答后独立意见'
                if basis:
                    payload.update(stage='核对新稿',basis=basis,v=version)
                if preview:
                    payload.update(v=version,stage=stage)
                return [dict(type='text',text=json.dumps(payload,ensure_ascii=False))]
            version=secrets.token_hex(3) if basis else '0'
            stage='初判'
            committed=not preview
            final=None
            options = {'effort':'low'} if model.startswith('gpt-6.3-astra') else {}
            async def begin():
                verify()
                metrics['turns']=metrics.get('turns',0)+1
                metrics['sent']=ms()
                result=await self.call('turn/start',threadId=tid,input=inputs(),
                                       outputSchema=answer_schema(trail) if after else REVISION if preview or basis else SCHEMA,**options)
                return result['turn']['id']
            turn_id=await begin()
            # Preheat the replacement during inference, even if this revision is cancelled.
            refill=asyncio.create_task(self.refill(key,prefix))
            self.refills.add(refill)
            refill.add_done_callback(self.refills.discard)
            # Commits and server notifications share a queue. A commit that
            # races turn/completed is either steered or starts a single follow-up.
            waiting=False
            while True:
                if turn_id is None and committed and not waiting:
                    break
                method,event=await asyncio.wait_for(events.get(),40 if not committed else 60)
                if method=='commit':
                    if committed:
                        raise ValueError('重复修订已丢弃。')
                    latest=event['draft']
                    first=data['draft']
                    if not latest.startswith(first) or len(latest)>8000 or ms()>40000:
                        raise ValueError('前段已修改或过期。')
                    committed=True
                    metrics['commit']=ms()
                    if first==latest:
                        metrics['mode']='直接采用初判'
                        continue
                    data=dict(data,draft=latest)
                    if turn_id is None:
                        waiting=True
                    else:
                        verify()
                        version=secrets.token_hex(3)
                        stage='输入更新，以最新全文重新核对，返回完整六项或 keep'
                        try:
                            ack=await self.call('turn/steer',threadId=tid,expectedTurnId=turn_id,input=inputs())
                            if ack['turnId']!=turn_id:
                                raise ValueError('会话回执不匹配。')
                            final=None
                            metrics['mode']='生成中追加'
                            for k in ('first','last','full','accepted'):
                                metrics.pop(k,None)
                            metrics['sent']=metrics['commit']
                        except RuntimeError:
                            # A finished turn can reject steer just before its
                            # completion event arrives. Consume it before revising.
                            waiting=True
                    if not waiting or turn_id is not None:
                        continue
                if waiting and turn_id is None:
                    stage='输入更新，以最新全文重新核对，返回完整六项或 keep'
                    version=secrets.token_hex(3)
                    metrics['mode']='按最新全文复核'
                    for k in ('first','last','full','accepted','tokens','cached'):
                        metrics.pop(k,None)
                    final=None
                    waiting=False
                    turn_id=await begin()
                    continue
                if method in ('model/rerouted','closed'):
                    raise ValueError("客户端断开或模型被切换，已丢弃本次结果。")
                if event.get('turnId',turn_id)!=turn_id:
                    continue
                if method=='item/agentMessage/delta' and event.get('delta'):
                    metrics['last']=ms()
                    metrics.setdefault('first',metrics['last'])
                if method=='item/completed':
                    item=event['item']
                    if item['type']=='userMessage':
                        metrics['accepted']=ms()
                    if item['type']=='agentMessage' and item.get('phase')=='final_answer':
                        final=item['text']
                        metrics['full']=ms()
                if method=='thread/tokenUsage/updated':
                    last=event['tokenUsage']['last']
                    metrics.update(tokens=last['inputTokens'],cached=last['cachedInputTokens'])
                if method=='turn/completed' and event['turn']['id']==turn_id:
                    turn_id=None
                    if event['turn']['status']!='completed' or not final:
                        raise ValueError("未得到完整答复。")
                    if waiting:
                        events.put_nowait(('revise',{}))
            verify()
            if after:
                raw=json.loads(final)
                advice=assess_answer(self.tracker,key,prefix,raw)
                self.tracker.trial.learn(key,history,data,raw,advice,partial)
                metrics['mode']='答后独立意见'
            elif basis:
                advice=revision_result(final,version,data['draft'],basis)
                metrics['reused']=advice.pop('reused',0)
                metrics['mode']='核对上轮意见与新稿'
            else:
                advice=(revision_result(final,version,data['draft']) if preview
                        else review.checked(json.loads(final),data['draft']))
            if not after:
                self.tracker.watch(key,history,data,advice)
            if prefix and not after:
                advice['contextTag']=review.context_tag(prefix)
                self.memo.remember(data,prefix,advice)
            output(num, **advice, metrics=dict(metrics,total=ms()))
        finally:
            self.busy.pop(tid,None)
            if turn_id:
                try:
                    await self.call('turn/interrupt', threadId=tid, turnId=turn_id)
                except Exception:
                    pass
            await self.drop(tid)

    async def handle(self, num, op, data):
        try:
            if data['provider']!='Codex' or not context.ID.fullmatch(data['id']):
                raise ValueError('当前会话不能使用 Codex 复核。')
            self.tracker.prune()
            if op=='check':
                key=data['id'],data['model']
                if not context.supported(key[1]):
                    raise ValueError('模型已变化')
                prefix,_=self.prefixes.get('Codex',*key)
                output(num,contextTag=review.context_tag(prefix))
            elif op=='latest':
                timing={} if data.get('timing') is True else None
                answer=latest_answer(data,timing=timing)
                if data.get('pulse') is True and not answer:
                    timing=dict(timing or {},candidate=pulse.probe(data))
                output(num,answerId=answer,**(timing or {}))
            elif op=='pulse' and data.get('pulse') is True:
                idea=await asyncio.wait_for(pulse.generate(self,data),18)
                output(num,idea=idea)
            elif op=='prepare':
                model=context.model_for('Codex',data['id'])
                if model!=data['model'] or not any(t['id']==data['id'] and t['provider']=='Codex' and t['title']==data.get('page')
                        for t in context.menu(True,'Codex')):
                    raise ValueError('会话或模型已变动。')
                prefix,info='',{}
                if data.get('withContext') is True:
                    prefix,info=self.prefixes.get('Codex',data['id'],model)
                tid,hit=await self.open((data['id'],model),prefix=prefix)
                output(num,prepared=True,hit=hit,count=len(self.idle),metrics=info)
            elif op=='review' and data.get('live') is True:
                await self.run(num,data)
        except (RuntimeError, OSError, TimeoutError, BrokenPipeError, KeyError, StopIteration, json.JSONDecodeError):
            output(num,error='客户端未完成复核，未更换模型。')
        except ValueError as exc:
            output(num,error=str(exc))
        except Exception:
            output(num,error='无法核对会话或模型，已停止。')
        finally:
            self.commits.pop(num,None)


async def main(cwd):
    client=Server(cwd)
    jobs={}
    try:
        await client.start()
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            msg=json.loads(line)
            num=msg['num']
            if msg['op']=='commit':
                if num in client.commits:
                    client.commits[num].put_nowait(('commit',msg['data']))
            elif msg['op']=='cancel':
                if num in jobs:
                    jobs[num].cancel()
            else:
                task=asyncio.create_task(client.handle(num,msg['op'],msg['data']))
                jobs[num]=task
                task.add_done_callback(lambda _,n=num:jobs.pop(n,None))
                del task
            del msg,line
    finally:
        current=list(jobs.values())
        for task in current:
            task.cancel()
        if hasattr(client,'process'):
            # Remove only this process's unchanged, empty cache sources.
            await asyncio.gather(*current,*client.refills,return_exceptions=True)
            async with client.lock:
                for key in list(client.bases):
                    await client.retire(key)
            client.process.stdin.close()
            try:
                await asyncio.wait_for(client.process.wait(),3)
            except asyncio.TimeoutError:
                client.process.kill()
                await client.process.wait()


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf8')
    with tempfile.TemporaryDirectory(prefix='SecondLook-') as folder:
        asyncio.run(main(folder))
