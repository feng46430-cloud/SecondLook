"""Run one platform-native, read-only second opinion. No shared agent session."""
import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import context as ctx
import continuity
from urllib.parse import unquote

ROOT=Path(__file__).resolve().parent
SCHEMA=ROOT/'review.schema.json'
SENSITIVE = re.compile(r"(?i)(?:-----BEGIN [^-]*PRIVATE KEY|(?:sk-|ghp_|github_pat_|AIza|xox[bp]-)[a-zA-Z0-9_-]{15,}|bearer\s+[a-z0-9._-]{10,}|(?:password|api[_-]?key|secret|access_token|密码|口令|密钥)\s*[:=：]\s*\S+|私密账本)")

def check(text):
    if re.search(r'(?i)[a-z]:[\\/]+(?:[^\\/\r\n]+[\\/]+)*work(?:[\\/]|$)',unquote(text)):
        raise ValueError('含工作目录路径，已跳过复核。')
    decoded=unquote(text)
    if SENSITIVE.search(decoded):
        raise ValueError("疑似包含凭据或私密账本。请取消历史或移除敏感内容。")

def child_env():
    env=os.environ.copy()
    if env.get('MUTUAL_WAKE_ACTIVE')=='1':
        raise ValueError("当前进程是接审方，已停止递归。")
    for name in list(env):
        if name.startswith('CODEX_') or name in ('OPENAI_API_KEY','GEMINI_API_KEY','GOOGLE_API_KEY'):
            env.pop(name,None)
    # NO_PROXY alone masks Windows proxy discovery. Honor an enabled loopback
    # proxy for child processes only, keeping explicit environment overrides.
    if os.name=='nt' and not any(k.lower() in ('http_proxy','https_proxy','all_proxy') for k in env):
        from urllib.request import getproxies_registry
        proxies=getproxies_registry()
        for protocol in ('http','https'):
            value=proxies.get(protocol,'')
            if re.fullmatch(r'https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/?',value,re.I):
                env[protocol.upper()+'_PROXY']=value
    env['MUTUAL_WAKE_ACTIVE']='1'
    return env

def run(command, prompt, folder):
    env=child_env()
    proc=subprocess.run(command, input=prompt, capture_output=True, cwd=folder, env=env,
                        timeout=150, encoding='utf8',errors='replace', creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode:
        msg=proc.stderr.lower()
        cause='请检查平台登录、连接和模型可用性。'
        if 'quota' in msg or 'usage limit' in msg:
            cause='请检查模型额度。'
        if 'not supported' in msg or 'not found' in msg:
            cause='当前客户端可能不支持此型号或参数。'
        raise ValueError(f'平台复核失败 ({proc.returncode})。'+cause+'没有改用其他模型。')
    return proc.stdout.strip(),proc.stderr

def codex_path():
    candidates=[Path(x) for x in (os.environ.get('CODEX_APP_RUNTIME_CLI_PATH',''),shutil.which('codex.exe',path=os.pathsep.join(d for d in os.get_exec_path() if d and Path(d).is_absolute())) or '') if x]
    candidates.extend((ctx.HOME/'AppData/Roaming/npm/node_modules/@openai/codex/node_modules/@openai').glob('codex-win32-x64/vendor/*/bin/codex.exe'))
    for p in candidates:
        if p.is_absolute() and p.is_file() and p.name.lower()=='codex.exe':
            return str(p)
    raise ValueError("未找到 Windows 版 Codex CLI。")

def agy_path():
    candidates=[Path(x) for x in (
        os.environ.get('SECONDLOOK_AGY_CLI_PATH',''),
        str(ctx.HOME/'.local/bin/agy.exe'),
        str(ctx.HOME/'AppData/Local/agy/bin/agy.exe'),
        shutil.which('agy.exe',path=os.pathsep.join(d for d in os.get_exec_path() if d and Path(d).is_absolute())) or '',
    ) if x]
    for p in candidates:
        if p.is_absolute() and p.is_file() and p.name.lower()=='agy.exe':
            return str(p)
    raise ValueError("未找到 AGY CLI。")

def agy_policy():
    policy=ROOT/'agy-readonly-settings.json'
    deny=json.loads(policy.read_text(encoding='utf-8-sig'))['permissions']['deny']
    required='command run_command execute_command read_file view_file write_file edit_file list_dir grep_search find_by_name read_url read_url_content search_web mcp call_mcp_tool invoke_subagent browser_subagent'
    if not isinstance(deny,list) or not all(key+'(*)' in deny for key in required.split()):
        raise ValueError('AGY 只读配置不完整，已停止。')
    return policy

def agy_command(model, schema):
    if not ctx.agy_enabled():
        raise ValueError("AGY 尚未启用。")
    policy=agy_policy()
    cli=agy_path()
    return cli,[cli,'--model',model,'--mode','plan','--settings',str(policy),
                '--disable-slash-commands','--output-format','stream-json','--json-schema',str(schema),
                '--print-timeout','135s','--input-format','stream-json','--print=']

def verify_agy_result(raw, model, cli):
    events=[json.loads(line) for line in raw.splitlines() if line.strip()]
    packet=next(e['result'] for e in events if e.get('event')=='result')
    cid=packet.get('conversation_id') or events[0]['conversation_id']
    if packet.get('status')!='SUCCESS' or not ctx.ID.fullmatch(cid):
        raise ValueError("AGY 复核未成功。")
    record=ctx.HOME/'.gemini/antigravity-cli/brain'/cid/'.system_generated/logs/transcript.jsonl'
    for _ in range(12):
        if record.is_file():
            models={ctx.canonical_model('AGY',r['model']) for r in map(json.loads,record.read_text(encoding='utf8').splitlines()) if r.get('source')=='MODEL' and r.get('model')}
            if models:
                if models!={model}:
                    raise ValueError("AGY 返回型号与选择不一致，结果未采用。")
                if packet.get('structured_output'):
                    return packet['structured_output']
                return json.loads(packet['response']) if isinstance(packet['response'],str) else packet['response']
        time.sleep(.25)
    raise ValueError("无法核实 AGY 本次实际会话型号，结果未采用。")

def dispatch(provider, model, prompt, folder, live=False, *, schema=SCHEMA):
    model=ctx.canonical_model(provider,model)
    if provider not in ('AGY','Codex') or not ctx.supported(model):
        raise ValueError("未确认原平台和模型，未提交。")
    if provider=='Codex':
        cmd=[codex_path(),'exec','--ephemeral','--ignore-user-config','--skip-git-repo-check',
             '--sandbox','read-only','--model',model,'--output-schema',str(schema),'-c','web_search="disabled"']
        if live and model.startswith('gpt-6.3-astra'):
            cmd+=['-c','model_reasoning_effort="low"']
        for flag in ('hooks','plugins','apps','shell_tool','unified_exec','multi_agent','multi_agent_v2'):
            cmd+=['--disable',flag]
        result,log=run(cmd+['-'],prompt,folder)
        actual=re.search(r'(?m)^model:\s*(\S+)',log)
        if not actual or actual[1]!=model:
            raise ValueError("未能核实 Codex 实际会话型号，结果未采用。")
        return json.loads(result)
    cli,cmd=agy_command(model,schema)
    data=json.dumps({'event':'user','message':{'content':prompt}},ensure_ascii=False)
    raw,_=run(cmd,data+'\n',folder)
    return verify_agy_result(raw,model,cli)

def check_live(text):
    check(text)
    decoded=unquote(text)
    if re.search(r'(?i)(?:私密账本|BEGIN [A-Z ]*KEY|[\w+.-]+:[^@\s]+@|[A-Za-z0-9+_/-]{40,}|(?:令牌|验证码|口令|密码|私钥|密钥|token|password|api[_-]?key|secret)\s*["\x27]?\s*(?:[=:：]|是|\s)\s*\S+)',decoded):
        raise ValueError('可能包含敏感信息，已跳过自动建议。')

# Budget the actual serialized UTF-8 bytes, including JSON escapes. This also
# bounds the token count for byte-level tokenizers without a model download.
PREFIX_BYTES = 128 * 1024

def packed(role, body):
    return json.dumps(dict(role=role,text=body),ensure_ascii=False,separators=(',',':')).encode()

def read_prefix(path,provider,uid,previous=None):
    codex=provider=='Codex'
    entries=[]
    size=total=filtered=0
    latest_answer=None
    digest=hashlib.sha256()
    appended=False
    with path.open('rb') as f:
        if previous:
            # Prove that the old bytes haven't been edited or replaced. Hashing
            # raw blocks avoids parsing tool output and repacking old messages.
            offset,fingerprint,prior_entries,prior_total,prior_filtered,prior_answer=previous
            while offset:
                block=f.read(min(offset,1024*1024))
                if not block:
                    break
                digest.update(block)
                offset-=len(block)
            if not offset and digest.digest()==fingerprint:
                entries=prior_entries.copy()
                size=sum(len(v)+1 for _,v in entries)
                total,filtered=prior_total,prior_filtered
                latest_answer=prior_answer
                appended=True
            else:
                f.seek(0)
                digest=hashlib.sha256()
        if codex and not appended:
            line=f.readline()
            digest.update(line)
            first=json.loads(line)
            meta=first['payload']
            if first['type']!='session_meta' or meta['id']!=uid or meta.get('model_provider')!='openai' or not ctx.local_workspace(meta['cwd']):
                raise ValueError('会话来源变动，已停止。')
        for line in f:
            digest.update(line)
            if not line.endswith(b'\n'):
                raise ValueError('对话还在写入，请稍后再试。')
            row=json.loads(line)
            if codex:
                if row['type']=='turn_context' and not ctx.local_workspace(row['payload']['cwd']):
                    raise ValueError('无法核实会话来源，已停止。')
                if row['type']=='session_meta' or (row['type']=='event_msg' and
                        row['payload'].get('type') in ('thread_rolled_back','thread_reverted')):
                    raise ValueError('历史存在分支或撤销，请手动核对。')
            item=ctx.message(row,codex)
            if not item:
                continue
            role,body=item
            if role=="assistant":
                latest_answer=None
            total+=1
            try:
                check_live(body)
            except ValueError:
                filtered+=1
                continue
            value=packed(role,body)
            if len(value)>PREFIX_BYTES//4:
                # Keep both ends of an unusually long single message.
                value=packed(role,body[:2400]+'\n[中间节选省略]\n'+body[-2400:])
                filtered+=1
            if role=="assistant":
                latest_answer=value
            entries.append((role,value))
            size+=len(value)+1
            if size>PREFIX_BYTES-256:
                # Make room in blocks. Keep the opening, recent exchange, then
                # earlier user decisions in chronological order before old replies.
                keep={0,len(entries)-1}
                size=sum(len(entries[j][1])+1 for j in keep)
                for j in range(len(entries)-2,0,-1):
                    if size+len(entries[j][1])+1> PREFIX_BYTES//2:
                        break
                    keep.add(j)
                    size+=len(entries[j][1])+1
                # Preserve earlier constraints and deferred routes before generic recency.
                budget=PREFIX_BYTES//8
                for j in range(len(entries)-2,0,-1):
                    if j in keep:
                        continue
                    role,value=entries[j]
                    cost=len(value)+1
                    if cost>budget or size+cost>PREFIX_BYTES*7//8:
                        continue
                    pattern=continuity.CUE if role=='user' else continuity.ROUTE
                    if pattern.search(json.loads(value)['text']):
                        budget-=cost
                        size+=cost
                        keep.add(j)
                for kind in ('user','assistant'):
                    for j in range(len(entries)-2,0,-1):
                        cost=len(entries[j][1])+1
                        if j not in keep and entries[j][0]==kind and size+cost<=PREFIX_BYTES*7//8:
                            keep.add(j)
                            size+=cost
                entries=[entries[j] for j in sorted(keep)]
        # A filtered or evicted answer must never be replaced by an older one.
        latest=latest_answer is not None and any(v is latest_answer for _,v in entries)
        state=f.tell(),digest.digest(),entries,total,filtered,latest_answer if latest else None
    if not any(role=='user' for role,_ in entries):
        raise ValueError('没有可安全使用的用户前文，请手动核对。')
    partial=bool(filtered or len(entries)<total)
    prefix='{"history":['+b','.join(v for _,v in entries).decode()+'],"partial":'+('true' if partial else 'false')+'}'
    return prefix,dict(messages=len(entries),partial=partial,hasLatestAnswer=latest),state,appended

class DraftMemo:
    """One live host, one exact draft. Never persist the source, never extend on reads."""
    def __init__(self, clock=time.monotonic):
        self.clock=clock
        self.entry=None

    @staticmethod
    def stamp(data,prefix):
        if not prefix or data.get('after') or data.get('basis') or not data.get('withContext'):
            return None
        material=[data.get(k) for k in ('provider','id','model','page','preference','learned','practice','watch','draft')]
        return hashlib.sha256(json.dumps([prefix,material],ensure_ascii=False).encode()).digest()

    def remember(self,data,prefix,advice):
        stamp=self.stamp(data,prefix)
        if stamp is not None:
            value=dict(advice)
            if value['decision']=='keep':
                value['draft']=''
            self.entry=(self.clock(),stamp,value)

    def lookup(self,data,prefix):
        if not self.entry:
            return None
        start,stamp,value=self.entry
        if self.clock()-start>=90:
            self.entry=None
            return None
        if stamp==self.stamp(data,prefix):
            return dict(value,draft=data['draft'] if value['decision']=='keep' else value['draft'])
        return None


class PrefixCache:
    def __init__(self,limit=3):
        self.limit=limit
        self.recent=collections.OrderedDict()

    def get(self,provider,uid,model):
        _,_,path,recorded=next(ctx.records(provider,uid))
        if provider=='Codex' and model!=recorded:
            raise ValueError('会话型号已变化。')
        key=provider,uid,model
        def version():
            s=path.stat()
            return path,s.st_ino,s.st_size,s.st_mtime_ns
        stamp=version()
        old=self.recent.pop(key,None)
        hit=old is not None and old[0]==stamp
        if hit:
            _,prefix,info,state=old
        else:
            previous=old[3] if old and old[0][:2]==stamp[:2] and old[0][2]<stamp[2] else None
            # Tool progress may append records without changing either visible role.
            # Only accept a stable read. Callers still compare the full content stamp.
            for attempt in range(3):
                try:
                    prefix,info,state,hit=read_prefix(path,provider,uid,previous)
                except ValueError as exc:
                    if str(exc)!='对话还在写入，请稍后再试。' or attempt==2:
                        raise
                    previous=None
                else:
                    if version()==stamp:
                        break
                    previous=state
                time.sleep(0.06)
                stamp=version()
            else:
                raise ValueError('对话刚刚更新，未使用旧前文。')
        self.recent[key]=(stamp,prefix,info,state)
        if len(self.recent)>self.limit:
            self.recent.popitem(last=False)
        return prefix,dict(info,localHit=hit)

def validate(data, *, after_answer=False):
    provider=data['provider']
    uid=data['id']
    live=data.get('live') is True
    if provider not in ('Codex','AGY') or not ctx.ID.fullmatch(uid):
        raise ValueError("未确认对话所属平台，未提交。")
    if live:
        matches=[t['id'] for t in ctx.menu(True,provider) if t['provider']==provider and t['title']==data.get('page')]
        if matches!=[uid] or data['history']:
            raise ValueError('无法唯一匹配当前平台的对话，已停止自动建议。')
        check_live(data['draft']+'\n'+data['preference'])
    model=ctx.model_for(provider,uid)
    if model!=ctx.canonical_model(provider,data['model']):
        raise ValueError("对话型号刚刚变化，请刷新会话再看。")
    if data['history'] and data['history']!=ctx.turns(provider,uid):
        raise ValueError("对话有新内容，请重新勾选并核对上下文。")
    for item in [data['draft'],data['preference']]+[h['text'] for h in data['history']]:
        check(item)
    if not data['draft'].strip() and not after_answer:
        raise ValueError("先输入草稿。")
    return model

DIRECTIONS=json.loads((ROOT/'directions.json').read_text(encoding='utf8'))
PROPERTIES=json.loads(SCHEMA.read_text(encoding='utf8'))['properties']
ANGLES=set(PROPERTIES['angle']['enum'])


def policy(live=False):
    rules=(ROOT/'review.txt').read_text(encoding='utf8')
    rules+='\n'+DIRECTIONS['auto']+'\n'+continuity.RULES+'\n'
    if live:
        rules+='\n'+(ROOT/'live.txt').read_text(encoding='utf8')
    return rules


def context_tag(prefix):
    return hashlib.sha256(prefix.encode()).hexdigest()


def local_tag(data):
    # Local only. Do not dispatch a turn when checking a displayed card.
    model=validate(dict(data,history=[],draft='',preference='',live=True),after_answer=True)
    prefix,_=PrefixCache().get(data['provider'],data['id'],model)
    return dict(contextTag=context_tag(prefix))


def review(data):
    provider=data['provider']
    model=validate(data)
    live=data.get('live') is True
    payload={k:data[k] for k in ('history','preference','draft')}
    info={}
    prompt=policy(live)+'\n'
    if live and data.get('withContext') is True:
        cache=PrefixCache()
        prefix,info=cache.get(provider,data['id'],model)
        prompt+=prefix+'\n'
        del payload['history']
    messages=json.loads(prefix)['history'] if info else payload['history']
    payload['trail']=continuity.guide_with_anchors(provider,data['id'],model,messages,data.get('learned'))
    if data.get('practice') is True:
        payload['trail']['practice']=continuity.PRACTICE
    prompt+=json.dumps(payload,ensure_ascii=False)
    folder=tempfile.mkdtemp(prefix='SecondLook-')
    try:
        advice=dispatch(provider,model,prompt,folder,live)
    finally:
        try: os.rmdir(folder)
        except OSError: pass
    result=checked(advice,data['draft'],live=live)
    if info:
        if validate(data)!=model or cache.get(provider,data['id'],model)[0]!=prefix:
            raise ValueError('会话已变化，未采用旧建议。')
        result['contextTag']=context_tag(prefix)
        result['timing']=('前文节选' if info['partial'] else '前文')+f" {info['messages']} 条"
    return result

FIELDS=('decision','goal','why','change','draft')

def method_fixed(draft):
    """Conservative veto on unsolicited alternatives, never on contradictions."""
    # Only explicit decisions in this draft. Later reconsideration wins.
    marks=re.finditer(
        r'(?P<fixed>我(?:们)?(?:已经|已|最终)?(?:决定(?!不了|不下|是否|吗)|定好|选定|拍板|敲定)'
        r'|(?:已经|现已|方案已)(?:拍板|敲定|定好|选定)|就按(?:这个|原|现有|之前|上面)'
        r'|(?:不要|不准|不许|别)(?:再)?(?:换|改|调整|质疑)(?:方案|方向|思路|做法|方法)'
        r'|(?:只能|必须)(?:使用|采用|用|沿用)|(?:方案|方向|做法)(?:已经|已)?定了)'
        r'|(?P<open>还没决定|不一定|不局限|不限(?:制)?(?:方案|方向|思路|做法|方法)|'
        r'也可以换|重新考虑|有没有更好|还有别的|只是举例|举个例子|欢迎反驳|帮我挑战)',draft)
    last=None
    for marker in marks:
        last=marker.lastgroup
    return last=='fixed'


def sketch(value):
    if not isinstance(value,dict):
        return None
    spec=PROPERTIES['sketch']['properties']
    if any(value.get(k) not in spec[k]['enum'] for k in ('from','to','unit')):
        return None
    if 'none' in (value['from'],value['to']) or value['from']==value['to']:
        return None
    labels=value.get('items')
    if not isinstance(labels,list) or len(labels)==1 or len(labels)>6:
        return None
    pair=[value.get(k) for k in ('before','after')]
    if pair[0]==pair[1] or not all(isinstance(s,str) and 0<len(s.strip())<=10 and len(s.splitlines())==1 for s in pair+labels):
        return None
    try:
        for s in pair+labels:
            check_live(s)
    except ValueError:
        return None
    if pair[0].strip()==pair[1].strip() or len(set(s.strip() for s in labels))!=len(labels):
        return None
    return {k:value[k] for k in spec}


def checked(advice,original,*,live=True,after=False):
    if not isinstance(advice,dict) or not all(isinstance(advice.get(k),str) for k in FIELDS):
        raise ValueError('平台返回内容不完整。')
    result={k:advice[k].strip() for k in FIELDS}
    decision=result['decision']
    angle=advice.get('angle')
    if angle is not None and angle not in ANGLES:
        raise ValueError('未识别的判断角度。')
    if (decision=='keep' or (live and not after and decision in ('improve','explore')
            and (decision=='explore' or angle=='reframe') and method_fixed(original))):
        return dict(decision='keep',goal='',why='',change='',draft=original,angle='none')
    if decision not in ('improve','challenge','explore','probe'):
        raise ValueError('平台没有返回可识别的建议。')
    if not all(result.values()):
        raise ValueError('平台返回内容不完整。')
    for value in result.values():
        (check_live if live else check)(value)
    if decision in ('explore','probe'):
        # This field is appended to an untouched draft. Never concatenate a
        # second full copy, an old answer, or a multi-paragraph replacement.
        extra=result['draft']
        source=original.strip()
        if (after or not source or len(extra)>240 or len(extra.splitlines())!=1
                or extra in source or (len(source)>=8 and source in extra)):
            raise ValueError('未得到可单独追加的补句，已保留原文。')
    if angle=='none':
        return dict(decision='keep',goal='',why='',change='',draft=original,angle='none')
    fragment=advice.get('mark')
    if (not after and isinstance(fragment,str) and 2<=len(fragment.strip())<=32
            and len(fragment.strip().splitlines())==1 and original.find(fragment.strip())>=0
            and original.find(fragment.strip())==original.rfind(fragment.strip())):
        result['mark']=fragment.strip()
    result['sketch']=sketch(advice.get('sketch'))
    result['angle']=angle or {'explore':'reframe','challenge':'oppose','probe':'blind','improve':'focus'}[decision]
    if advice.get('method')=='outcome' and decision!='explore':
        result['method']='outcome'
        if (live and not after and decision=='probe' and advice.get('when')=='answer'
                and not re.search(r'立即|马上|直接执行|照做|已决定|按此执行|发给|提交|上线|发布|下单|支付|转账|删除|覆盖|销毁|危险|安全|不可逆|publish|deploy|delete|overwrite|payment|right now',original,re.I)):
            result['routeReason']='standby'
    return result

if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf8')
    try:
        data=json.load(sys.stdin)
        answer=local_tag(data) if sys.argv[1:]==['check'] else review(data)
    except json.JSONDecodeError:
        answer=dict(error='平台没有返回有效的结构化建议。')
    except ValueError as exc:
        answer=dict(error=str(exc))
    except subprocess.TimeoutExpired:
        answer=dict(error='等待超时，原稿仍然保留。')
    except Exception as exc:
        answer=dict(error='无法核对模型、上下文或只读配置，已停止。'+type(exc).__name__)
    print(json.dumps(answer,ensure_ascii=False))
