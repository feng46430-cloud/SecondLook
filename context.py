"""Read-only adapter for selected local Codex and Antigravity histories."""
import os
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
    if raw.startswith("file:///"):
        raw = unquote(raw[8:])
    raw = raw.removeprefix("\\\\?\\")
    # Accept local desktop workspaces irrespective of drive, directory or junction.
    return bool(re.match(r'^[A-Za-z]:[\\/]',raw))

def supported(model):
    return (isinstance(model,str) and 'qwen' not in model.lower()
            and bool(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{1,90}',model)))

def records(provider, only=None, *, profile=False, scoped=False):
    if provider!='Codex' and (provider!='AGY' or os.environ.get('SECONDLOOK_AGY')!='1'):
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
                item=message(row,codex)
                if item:
                    role,body=item
                    history.appendleft({'role':role,'text':body[:450 if role=='user' else 300]})
                if len(history)==10:
                    break
    if not history or not any(h['role']=='user' for h in history):
        raise ValueError('no recent user messages')
    return list(history)

def menu(live=False, platform=None):
    out=[]
    names={}
    index=HOME/'.codex/session_index.jsonl'
    if platform in (None,'Codex') and index.exists():
        for line in index.open(encoding='utf8'):
            try:
                info=json.loads(line)
                names[info['id']]=info['thread_name']
            except (KeyError,ValueError):
                continue
    duplicate=collections.Counter(names.values())
    for provider in PROVIDERS:
        if platform and provider!=platform:
            continue
        if provider!='Codex' and (provider!='AGY' or os.environ.get('SECONDLOOK_AGY')!='1'):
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
                out.append(dict(provider=provider,id=uid,title=label[:64],model=model if live else None,profileKey=scope if live else None))
        except (sqlite3.Error, OSError):
            continue
    return out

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
    if not supported(model):
        raise ValueError("No recorded model")
    return model

if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    if len(sys.argv)==4 and sys.argv[1]=='identity':
        print(json.dumps(dict(model=model_for(*sys.argv[2:]),key=next(records(*sys.argv[2:],profile=True)))))
        sys.exit()
    if sys.argv[1:2] in (['menu'],['live']):
        data=menu(sys.argv[1]=='live',sys.argv[2] if len(sys.argv)>2 else None)
    else:
        data=menu() if len(sys.argv)==1 else model_for(*sys.argv[2:]) if sys.argv[1]=='model' else turns(*sys.argv[1:])
    print(json.dumps(data,ensure_ascii=False))
