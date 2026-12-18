"""Two isolated, opt-in readings. The check operation never calls a model."""
import hashlib
import json
import subprocess
import sys
import tempfile

import context
import review
import continuity
import nesting

SCHEMA = review.ROOT / 'perspective.schema.json'
SPEC = json.loads(SCHEMA.read_text(encoding='utf8'))
POLICY = (review.ROOT / 'perspective.txt').read_text(encoding='utf8')


COMPARE_SCHEMA = review.ROOT / 'compare.schema.json'
COMPARE_SPEC = json.loads(COMPARE_SCHEMA.read_text(encoding='utf8'))
COMPARE_POLICY = (review.ROOT / 'compare.txt').read_text(encoding='utf8')


DIRECTIONS=review.DIRECTIONS


def lens(data):
    mode, learned = data.get('mode','auto'), data.get('learned','auto')
    if mode not in DIRECTIONS or learned not in DIRECTIONS:
        raise ValueError('未识别的复核方向。')
    hint = DIRECTIONS[mode]+(' 已主动要求独立思考，none 时也直接给能用的独立版。对照阶段允许按新证据改判角度。' if mode=='auto' else ' angle 填 '+mode+'。')
    if mode=='auto' and learned!='auto':
        hint+=' 仅在同样有价值时，按用户以往评价优先考虑这个角度：'+DIRECTIONS[learned]
    return '本轮角度（服从用户明确边界，不改变阶段和格式）：'+hint


def clean(value):
    if not isinstance(value,str) or not value.strip() or len(value)>4000:
        raise ValueError('内容为空或过长，请缩短后重试。')
    review.check_live(value)
    return value.strip()


def route(raw):
    options=raw['options']
    if not isinstance(options,list) or not 2<=len(options)<=4:
        raise ValueError('没有得到可供试走的选项。')
    items=[dict(label=clean(o['label']),outcome=clean(o['outcome'])) for o in options]
    if any(len({o[k] for o in items})!=len(items) for k in ('label','outcome')):
        raise ValueError('试走选项重复。')
    return dict(title=clean(raw['title']),start=clean(raw['start']),options=items)


def extend(data,packet,payload,stamp,mode):
    card=packet['card']
    if card.get('stamp')!=stamp or card.get('canCompare') is not False:
        raise ValueError('请在同一轮对照完成后继续。')
    compared=bool(card.get('evidence'))
    safe=checked(card,payload,comparing=compared)
    safe['alternative']=clean(card['alternative'])
    if not compared:
        payload=independent_input(payload)
    turns=packet.get('turns',[])
    if not isinstance(turns,list) or len(turns)>3:
        raise ValueError('请只带最近三轮追问。')
    payload.update(card=safe,turns=[dict(question=clean(t['question']),answer=clean(t['answer'])) for t in turns])
    if mode=='ask':
        payload['question']=clean(packet['question'])
        if len(payload['question'])>1000:
            raise ValueError('追问请控制在 1000 字内。')
    name='discussion' if mode=='ask' else 'experiment'
    policy=(review.ROOT/(name+'.txt')).read_text(encoding='utf8')
    prompt=policy+'\n'+DIRECTIONS['auto']+'\n根据这次追问或推演自动调整角度，只返回本次要求的字段，不输出 angle。\n'+json.dumps(payload,ensure_ascii=False,separators=(',',':'))
    with tempfile.TemporaryDirectory(prefix='SecondLook-') as folder:
        raw=review.dispatch(data['provider'],data['model'],prompt,folder,True,
                            schema=review.ROOT/(name+'.schema.json'))
    if mode=='ask':
        return dict(answer=clean(raw['answer']),draft=clean(raw['draft']))
    return dict(scene=clean(raw['scene']),criterion=clean(raw['criterion']),
                a=route(raw['a']),b=route(raw['b']))


def snapshot(data, cache):
    live = data['live'] is True
    full = data['withContext'] is True
    provider, uid = data['provider'], data['id']
    if (full and not live) or len(data['draft']) > 8000:
        raise ValueError('请检查前文选择和草稿长度。')
    if not data['draft'].strip() and not (full or data['history']):
        raise ValueError('写点想法，或到手动页勾选近期问答，再点「另想一下」。')
    if not data.get('page') or [t['id'] for t in context.menu(True,provider)
            if t['provider']==provider and t['title']==data['page']] != [uid]:
        raise ValueError('未能唯一确认当前对话。请展开侧栏并检查对话标题。')
    model = review.validate(data, after_answer=True)
    if full:
        prefix, info = cache.get(provider, uid, model)
        payload = json.loads(prefix)
        if not info["hasLatestAnswer"]:
            payload["omittedAnswer"]=bool(info["partial"] or last_answer(payload))
            payload["history"]=[m for m in payload["history"] if m["role"]=="user"]
        scope = ('前文节选' if info['partial'] else '当前对话') + f" {info['messages']} 条"
    else:
        payload = dict(history=data['history'], partial=True)
        scope = f"已选问答 {len(data['history'])} 条" if data['history'] else '仅草稿'
    if not data['draft'].strip() and not any(x['role']=='user' for x in payload['history']):
        raise ValueError('没有可用的用户原话。请先写下你的想法。')
    payload.update(draft=data['draft'], preference=data['preference'])
    body = json.dumps(payload, ensure_ascii=False, separators=(',',':'))
    key = [provider, uid, data['page'], model, live, full, lens(data), body]
    stamp = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
    return body, stamp, model+' · '+scope+(' · 偏好' if data['preference'] else '')


def independent_input(payload):
    # A new object, not a redacted copy. Never include assistant text, title,
    # role metadata, tool messages, earlier reviews or the local fingerprint.
    return dict(history=[dict(role='user',text=m['text']) for m in payload['history']
                         if m['role']=='user'], draft=payload['draft'],
                preference=payload['preference'], partial=payload['partial'])


def last_answer(payload):
    return next((m['text'] for m in reversed(payload['history'])
                 if m['role']=='assistant' and m['text'].strip()),'')


def checked(raw, payload, *, comparing=False):
    spec = COMPARE_SPEC if comparing else SPEC
    keys=[k for k in spec['required'] if k!='sketch']
    if not isinstance(raw,dict) or not all(isinstance(raw.get(k),str) for k in keys):
        raise ValueError('没有返回完整的内容。')
    result = {k:raw[k].strip() for k in keys}
    for key,value in result.items():
        options=spec['properties'][key].get('enum')
        if options and value not in options:
            raise ValueError('没有得到有效的判断。')
        review.check_live(value)
    if not result['counter'] or not result['finding'] or not result['goal']:
        raise ValueError('没有得到明确的目标与判断。')
    users=[payload['draft']]+[m['text'] for m in payload['history'] if m['role']=='user']
    if result['origin'] and not any(result['origin'] in text for text in users):
        raise ValueError('用户原话无法核实，已丢弃。')
    if comparing:
        result['sketch']=None if result['verdict']=='无法直接对照' else review.sketch(raw.get('sketch'))
        if not result['comparison'] or not result['current'] or not result['evidence']:
            raise ValueError('对照缺少结论或原文依据。')
        if result['evidence'] not in last_answer(payload):
            raise ValueError('引文与当前回答不符。')
        if result['kind']=='drift' and not result['origin']:
            raise ValueError('目标变化缺少原话依据。')
    elif not result['alternative']:
        raise ValueError('没有得到可单独阅读的初稿。')
    return result


def ask(data, payload, *, comparing):
    policy, schema = (COMPARE_POLICY,COMPARE_SCHEMA) if comparing else (POLICY,SCHEMA)
    packet=dict(payload,trail=continuity.guide_with_anchors(data['provider'],data['id'],data['model'],payload['history'],data.get('learned','auto')))
    prompt=policy+'\n'+lens(data)+'\n'+json.dumps(packet,ensure_ascii=False,separators=(',',':'))
    # Each dispatch gets an empty directory and a new read-only process.
    with tempfile.TemporaryDirectory(prefix='SecondLook-') as folder:
        raw=review.dispatch(data['provider'],data['model'],prompt,folder,True,schema=schema)
    return checked(raw,payload,comparing=comparing)


def run(packet, mode='first'):
    if mode not in ('first','check','compare','ask','trial',*nesting.STAGES):
        raise ValueError('无法识别的复核步骤。')
    data=packet if mode in ('first','check') else packet['data']
    cache=review.PrefixCache()
    body,stamp,scope=snapshot(data,cache)
    if mode=='check':
        return dict(stamp=stamp)
    payload=json.loads(body)
    if mode in nesting.STAGES:
        result=nesting.evaluate(data,packet,payload,stamp,mode,checked,independent_input)
        if snapshot(data,cache)[1]!=stamp:
            raise ValueError('对话已变化，已丢弃本层结果。')
        return result
    if mode in ('ask','trial'):
        result=extend(data,packet,payload,stamp,mode)
        if snapshot(data,cache)[1]!=stamp:
            raise ValueError('对话已变化，已丢弃过时的结果。')
        return result
    blind=independent_input(payload)
    available=bool(last_answer(payload))
    if mode=='first':
        first=ask(data,blind,comparing=False)
        status='独立版' if available else '仅独立版'
        note='' if available else '没有可核对的最新回答，本次只生成独立版。'
        if payload.get('omittedAnswer'):
            note='前文经过过滤或节选，无法确认最新回答，未拿旧回答作对照。'
        count=len(blind['history'])
        source=f'用户发言 {count} 条' if count else '仅草稿'
        if count and data['draft'].strip():
            source+='和草稿'
        scope=data['model']+' · '+source+(' · 偏好' if data['preference'] else '')
        result=dict(first,evidence='',verdict=status,comparison=note,canCompare=available)
    else:
        saved=packet['first']
        if not available or saved.get('stamp')!=stamp or saved.get('canCompare') is not True:
            raise ValueError('没有同一轮的初稿和回答，未提交对照。')
        first=checked(saved,blind)
        # Only the first-stage content crosses over. In particular no UI state,
        # request identifiers, local file names or clipboard data.
        try:
            second=ask(data,dict(payload,independent=first),comparing=True)
            result=dict(second,alternative=first['alternative'],canCompare=False)
        except (ValueError,subprocess.TimeoutExpired,OSError,StopIteration,KeyError,TypeError) as exc:
            reason='等待对照超时' if isinstance(exc,subprocess.TimeoutExpired) else '未取得可核实的对照结论'
            result=dict(first,verdict='对照未完成',comparison=reason+'，已保留独立版。',evidence='',canCompare=False)
            scope=saved['scope']
    if snapshot(data,cache)[1]!=stamp:
        raise ValueError('对话已更新，旧结果已丢弃。')
    return dict(result,scope=scope,stamp=stamp)


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf8')
    try:
        response = run(json.load(sys.stdin), sys.argv[1] if len(sys.argv)>1 else 'first')
    except json.JSONDecodeError:
        response = dict(error='未收到有效的结构化意见。')
    except subprocess.TimeoutExpired:
        response = dict(error='等待超时，原文已保留。')
    except ValueError as exc:
        response = dict(error=str(exc))
    except Exception:
        response = dict(error='无法确认对话、模型或只读环境。未切换到其他平台。')
    print(json.dumps(response,ensure_ascii=False))
