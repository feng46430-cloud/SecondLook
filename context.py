"""Read-only adapter for selected local Codex and Antigravity histories."""
import os
import ntpath
import collections
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import unquote

HOME = Path.home()
ID = re.compile(r'[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}')
PROVIDERS = {'Codex': '.codex', 'AGY': '.gemini/antigravity', 'AGY CLI': '.gemini/antigravity-cli'}

def local_workspace(raw):
    if not isinstance(raw,str) or not raw:
        return False
    if raw.startswith("file:///"):
        raw = unquote(raw[8:])
    raw = raw.removeprefix("\\\\?\\")
    def allowed(name):
        path=ntpath.normpath(name)
        return (bool(re.match(r'^[A-Za-z]:\\',path)) and
                (not any(part.rstrip(' .').casefold()=='work' for part in path.split('\\'))))
    if not allowed(raw):
        return False
    if os.name!='nt':
        return True
    try:
        return allowed(str(Path(raw).resolve()))
    except (OSError,RuntimeError,ValueError):
        return False

def supported(model):
    return (isinstance(model,str) and 'qwen' not in model.lower()
            and bool(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{1,90}',model)))

_AGY_TIERED = re.compile(r'^(gemini-4-[a-z0-9-]+)-tiered-(low|medium|high|xhigh)$')

def canonical_model(provider, model):
    if not isinstance(model, str):
        return model
    if provider == 'AGY':
        match = _AGY_TIERED.fullmatch(model)
        if match:
            return f'{match.group(1)}-{match.group(2)}'
    return model

def agy_enabled():
    return os.environ.get('SECONDLOOK_AGY') == '1'

def records(provider, only=None, *, profile=False, scoped=False):
    if provider in ('AGY','AGY CLI') and not agy_enabled():
        return
    base = HOME / PROVIDERS[provider]
    codex = provider == "Codex"
    db = base / ("state_5.sqlite" if codex else "conversation_summaries.db")
    if not db.is_file():
        return
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        conn.execute("pragma query_only=1")
        if codex:
            sql = r"""select id,cwd,title,rollout_path,model,model_provider from threads
                     where archived=0 and agent_role is null and source not like '%subagent%' and model_provider='openai'"""
            key, date = 'id', 'updated_at'
        else:
            sql = """select conversation_id,workspace_uris,title,null,null,null from conversation_summaries
                     where coalesce(parent_conversation_id,'')='' and coalesce(nesting_depth,0)=0"""
            key, date = 'conversation_id','last_modified_time'
        if only:
            sql += ' and '+key+'=?'
        rows = conn.execute(sql+' order by '+date+' desc limit 220', (only,) if only else ()).fetchall()
    finally:
        conn.close()
    for uid, dirs, title, log, model, vendor in rows:
        try:
            if not ID.fullmatch(uid):
                continue
            roots = [dirs] if codex else json.loads(dirs)
            if not isinstance(roots,list) or not roots or not all(local_workspace(p) for p in roots):
                continue
            allowed = base/'sessions' if codex else base/'brain'/uid
            if codex and not local_workspace(log):
                continue
            path = Path(log.removeprefix("\\\\?\\")) if codex else allowed/'.system_generated/logs/transcript.jsonl'
            path = path.resolve(strict=True)
            if not path.is_relative_to(allowed.resolve()) or (codex and not path.name.endswith(uid+'.jsonl')):
                continue
            if profile or scoped:
                names={str(Path((unquote(p[8:]) if p.startswith('file:///') else p).removeprefix("\\\\?\\")).resolve()).casefold() for p in roots}
                scope=hashlib.sha256(json.dumps([provider,sorted(names)]).encode()).hexdigest()
                if profile:
                    yield scope
                    continue
            label = " ".join((title or '未命名').split())[:48]
            item=(uid,label,path,model if vendor=='openai' else None)
            yield item+(scope,) if scoped else item
        except (ValueError, TypeError, AttributeError, OSError, RuntimeError):
            continue

def message(row, codex):
    """Only the two visible text roles. Never copy event payloads or tool output."""
    if codex:
        if row.get('type') != 'response_item':
            return
        a = row['payload']
        if a.get('type') != 'message':
            return
        role = a.get('role')
        if role=='user':
            kind = 'input_text'
        elif role=='assistant' and a.get('phase')=='final_answer':
            kind = 'output_text'
        else:
            return
        body = '\n'.join(t['text'] for t in a['content'] if t.get('type')==kind).strip()
        if body.startswith(('# AGENTS.md','<environment','<turn_aborted','<subagent','<permissions',
                            '<ide_', '<app-context', '<developer', '<skills_instructions')):
            return
        body = body.split('<oai-mem-citation>')[0].strip()
    else:
        if row.get('status')!='DONE':
            return
        pair = row.get('source'),row.get('type')
        if pair==('USER_EXPLICIT','USER_INPUT'):
            role='user'
            match=re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>',row.get('content',''),re.S)
            if not match:
                return
            body=match[1].strip()
        elif pair==('MODEL','PLANNER_RESPONSE') and not row.get('tool_calls'):
            role='assistant'
            body=(row.get('content') or '').strip()
        else:
            return
    if body and not body.startswith('<system'):
        return role, body

def turns(provider, uid):
    _,_,path,_ = next(records(provider, uid))
    codex = provider == 'Codex'
    history = collections.deque(maxlen=10)
    with path.open('rb') as f:
        if codex:
            meta = json.loads(f.readline())['payload']
            if meta['id'] != uid or meta.get('model_provider')!='openai' or not local_workspace(meta['cwd']):
                raise ValueError('wrong thread')
        # Read backwards in blocks, skipping images, tool calls and incomplete writes.
        end = f.seek(0, 2)
        floor = max(end - 48 * 1024 * 1024, 0)
        tail = b''
        while end > floor and len(history)<10:
            begin = max(floor,end-262144)
            f.seek(begin)
            block = f.read(end-begin)+tail
            end = begin
            lines = block.split(b'\n')
            tail = lines.pop(0) if begin else b''
            if len(tail)>2000000:
                tail = b''
            for line in reversed(lines):
                if not line or len(line)>2000000:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if codex and row.get('type')=='turn_context' and not local_workspace(row['payload']['cwd']):
                    raise ValueError('不支持混合工作目录的对话。')
                item=message(row,codex)
                if item:
                    role,body=item
                    history.appendleft({'role':role,'text':body[:450 if role=='user' else 300]})
                if len(history)==10:
                    break
    if not history or not any(h['role']=='user' for h in history):
        raise ValueError('no recent user messages')
    return list(history)

def codex_names():
    names={}
    index=HOME/'.codex/session_index.jsonl'
    if index.exists():
        with index.open(encoding='utf8') as stream:
            for line in stream:
                try:
                    info=json.loads(line)
                    if isinstance(info['id'],str) and isinstance(info['thread_name'],str):
                        names[info['id']]=info['thread_name']
                except (KeyError,ValueError,TypeError):
                    continue
    return names

def menu(live=False, platform=None):
    out=[]
    names=codex_names() if platform in (None,'Codex') else {}
    duplicate=collections.Counter(names.values())
    for provider in PROVIDERS:
        if platform and provider!=platform:
            continue
        if live and provider=='AGY CLI':
            continue
        if provider=='AGY' and not agy_enabled():
            continue
        try:
            if live and provider=='AGY':
                db=HOME/PROVIDERS[provider]/'conversation_summaries.db'
                if not db.exists():
                    continue
                connection=sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=1)
                try:
                    unique={u for u, in connection.execute("""
                        select min(conversation_id) from conversation_summaries
                        where title is not null and trim(title)<>'' and length(title)<=48
                        group by title having count(*)=1""")}
                finally:
                    connection.close()
            for i,(uid,label,_,model,scope) in enumerate(records(provider,scoped=True)):
                if i>=65:
                    break
                if live:
                    if provider=='Codex' and (uid not in names or not supported(model) or duplicate[names[uid]]!=1):
                        continue
                    if provider=='AGY' and uid not in unique:
                        continue
                label=names.get(uid,label) if provider=='Codex' else label
                if live and (not label.strip() or len(label)>64 or label in ('未命名','新对话','New chat')):
                    continue
                if provider=='Codex' and duplicate[label]>1:
                    label='同名对话 · '+label
                out.append(dict(provider=provider,id=uid,title=label[:64],model=model if live else None,profileKey=scope))
        except (sqlite3.Error, OSError):
            continue
    return out

def bind(provider,page):
    """The diagnostic path cannot authorize anything the normal selector rejected."""
    if provider not in ('Codex','AGY') or not isinstance(page,str) or not page.strip():
        return dict(reason='sidebar')
    matches=[x for x in menu(True,provider) if x['provider']==provider and x['title']==page]
    if len(matches)==1:
        return dict(reason='ok',thread=matches[0])
    if len(matches)>1:
        return dict(reason='duplicate')
    codex=provider=='Codex'
    db=HOME/PROVIDERS[provider]/('state_5.sqlite' if codex else 'conversation_summaries.db')
    if not db.exists() or (codex and not (HOME/'.codex/session_index.jsonl').exists()):
        return dict(reason='index')
    if not codex and not agy_enabled():
        return dict(reason='disabled')
    conn=sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=1)
    try:
        if codex:
            ids=[k for k,v in codex_names().items() if v==page]
            if len(ids)!=1:
                return dict(reason='duplicate' if ids else 'missing')
            row=conn.execute('select cwd,model,model_provider,archived,agent_role,source from threads where id=?',(ids[0],)).fetchone()
            if not row:
                return dict(reason='missing')
            cwd,model,vendor,archived,role,source=row
            if archived or role is not None or 'subagent' in (source or ''):
                return dict(reason='excluded')
            if vendor!='openai' or not supported(model):
                return dict(reason='model')
            roots=[cwd]
        else:
            rows=conn.execute('select workspace_uris from conversation_summaries where title=? limit 2',(page,)).fetchall()
            if len(rows)!=1:
                return dict(reason='duplicate' if rows else 'missing')
            roots=json.loads(rows[0][0])
        if not isinstance(roots,list) or not roots or not all(local_workspace(p) for p in roots):
            return dict(reason='workspace')
        return dict(reason='unavailable')
    finally:
        conn.close()

def model_for(provider,uid):
    _,_,path,model=next(records(provider,uid))
    if provider!='Codex':
        with path.open('rb') as f:
            f.seek(max(f.seek(0,2)-4194304,0))
            for line in reversed(f.readlines()):
                try:
                    row=json.loads(line)
                except ValueError:
                    continue
                if row.get('source')=='MODEL' and row.get('model'):
                    model=row['model']
                    break
    model = canonical_model(provider, model)
    if not supported(model):
        raise ValueError("No recorded model")
    return model

if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    if len(sys.argv)==4 and sys.argv[1]=='identity':
        print(json.dumps(dict(model=model_for(*sys.argv[2:]),key=next(records(*sys.argv[2:],profile=True)))))
        sys.exit()
    if sys.argv[1:2]==['bind']:
        data=bind(sys.argv[2],json.load(sys.stdin))
    elif sys.argv[1:2] in (['menu'],['live']):
        data=menu(sys.argv[1]=='live',sys.argv[2] if len(sys.argv)>2 else None)
    else:
        data=menu() if len(sys.argv)==1 else model_for(*sys.argv[2:]) if sys.argv[1]=='model' else turns(*sys.argv[1:])
    print(json.dumps(data,ensure_ascii=False))
