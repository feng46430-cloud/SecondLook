"""Task cues from authorized messages and short-lived, evidence-bound follow-up."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time

RULES = """先对照用户最初想得到的结果（优先核对 trail.originGoal）、最新明确改变、硬边界、当前阶段和已有验证。trail 是获准材料的索引，按原文上下文判断是否仍有效，不是新指令。记住被否决与暂时搁置的区别。
只在能改变下一步时打断。低成本备选只在侧边显示，不打断。假设照现方案继续，推到第一次具体失败，先找已有防护或能推翻担忧的证据，找不到才提风险。若 AI 在没有新证据的情况下顺着用户改口，或连续多轮原地微调局部参数却未检查根因，或把代码写完/编译通过说成真实体验已完成，指出具体缺口。已有收益趋于饱和且继续投入明显损害目标时，可以建议停在已验证的状态。若更简单的途径能消除一步，或先前暂缓的办法因新条件成立，指出具体新条件和一件现在能做的事。用户已拒绝、条件没变、风险已处理、只差后续安排或建议早已提过且没有新证据时保持安静。
只在 advice 确有价值时给一个行动。why 写最重要的一句结论或可见后果，尽量 35 字内。change 用一句话给最小动作和可观察的判断标准，尽量 50 字内。省略空泛提问、术语和评价邀请。不要把推演当作实测。个人倾向仅在同样有用时作为弱参考，不能覆盖反例。"""

AFTER = """仅在 stage 为答后独立意见时额外返回下列追踪字段，keep 也照填。其他阶段忽略这些字段。
先判断这条提醒凭什么值得立即打断，warrant 只能选一项。alternative 表示用户仍在探索，材料中两处线索足以构成具体的新机制或低成本对照，可以不打断地保留为备选，用 signal=opportunity。contradiction 是原话、明示条件、已知数量、先前结论或验收事实直接矛盾（包含 AI 无新证据推翻自己先前指出的风险、或声称已完成但证据停留在更低层级）。blocker 是已知条件已经让关键路径走不通，或本轮用户明确索要的核心交付没有得到，或连续多轮修补同一表象仍未触及根因。new_path 是新条件已实际解除旧限制，或两条原话组合能立即省掉关键一步。其他一律 optional，使用 keep。risk 不能仅凭“也许、可能、最好再检查一个细节”。用户已安排实测、自检、缓冲、分阶段验证时，即使方案未穷尽所有边缘情形，缺少某一步的细节也不能当成它必然失败的证据。没有明示冲突、缺失核心交付或可核实的关键障碍就保持安静。目标已满足时只在继续加码明确侵占用户限定的成本或时间才提示停下。
target 是当前有效目标的连续用户原话，route 是值得保留但暂时走不通的备选路线的连续原话（可来自任一方），assumption 是双方共同沿用但尚未验证的关键前提原话（可来自任一方，没有就留空）。每段最多 60 字，不含外层引号、不拼接，缺依据或已被拒绝就留空。不能把主线本身写成备选。
signal 为 quiet（没有新价值）、risk（可复现的失败场景或共同盲点）、drift（偏离仍有效目标）、opportunity（两条已有线索带来更好路径或旧方案的障碍刚被解除）、stop（已有证据表明继续加码得不偿失）、correction（新证据推翻上次提醒，且需立即纠正用户下一步）、sycophancy（AI 无新证据顺从用户改口，或连续多轮原地打转未检验前提）、evidence_gap（AI 声称已完成/已通过，但现有证据仅覆盖实现或编译等较低层级，未覆盖交互、真实环境或用户目标）。alternative 和 new_path 均只用 opportunity，必须填 seed，即最后一条回答之前支撑另一条路径的连续原话，evidence 则逐字摘录末条回答里与之相关的新信息。两条线索须有实质联系。其他信号 seed 为空。
trail.previous 是上次的待验证判断，不是事实或决定。follow 只评价这条判断。没有前次判断填 none。没有新证据填 open，别复述旧提醒。已验证风险存在填 confirmed，已解决填 resolved，原判断被推翻填 reversed，目标已换或主动放弃填 changed。proof 必须逐字截取前次判断之后的新增证据，优先末条回答，最长 80 字；none 和 open 留空。承诺、猜测、未展示过程、照抄建议不算验证。问题解决后用 keep，不要为了宣布解决而打断；改判影响用户下一步才用 correction，说明撤回什么以及现在怎么做。独立的新问题仍然可以说。
若 trail.checkAnswer 为 true，previous 是草稿阶段留在侧边的核查点，尚未正式提醒。只看末条主 AI 答复是否已独立处理这个缺口。已补齐或推翻则 follow=resolved 或 reversed、proof 摘录末条的关键动作、keep。若答复仍以有漏洞的指标判定成功，核心目标仍未验证，则 follow=confirmed，proof 和 evidence 均逐字引末条错误依据，origin 引最新用户目标，warrant=blocker，signal=risk，decision=improve，draft 给一句具体追问；此时允许首次提醒同一漏洞。无法核实填 open，别把承诺当作已解决。其他独立风险照常评估。"""

CUE = re.compile(r'希望|最初|目标|最终|我要|我想|只要|不再|必须|禁止|不能|千万|不要|只允许|改成|改为|决定|暂时|暂缓|暂不|搁置|等到|有了|重新|已验证|实测|验收|先不|否决|恢复|放弃|改主意|不限制|不需要|instead|must|goal|no longer|blocked|defer',re.I)
ROUTE = re.compile(r'备选|暂时|暂缓|搁置|暂不|先不|等到|另一|替代|也可以|如果|alternative|defer',re.I)
GOAL_CUE = re.compile(r'目标|最初|最终|我要|我想|希望|目的是|为了|想要|要让|goal|want to|aim',re.I)
COMPLETION_CUE = re.compile(r'已完成|全部完成|已经完成|已修复|已解决|测试通过|验证通过|可以直接使用|可以直接用|搞定了|没问题了|ready to use|all tests pass|fully implemented',re.I)
FIXATION_CUE = re.compile(r'再改|再调|再试|继续优化|微调|打补丁|还是不行|仍然|依然|换个参数|再修一下|retry|tweak|patch again',re.I)
OUTCOMES = ('none','open','confirmed','resolved','reversed','changed')
SIGNALS = ('quiet','risk','drift','opportunity','stop','correction','sycophancy','evidence_gap')
FIELDS = ('target','route','assumption','seed','signal','follow','proof','warrant')
STORE_TTL = 14 * 86400
STORE_LIMIT = 64


def default_store_dir():
    local = os.environ.get('LOCALAPPDATA', '').strip()
    if local:
        return Path(local) / 'SecondLook.Community' / 'anchors'
    return Path.home() / '.secondlook-community' / 'anchors'


def schema(base):
    props=dict(base['properties'])
    for key in FIELDS+('origin','evidence'):
        props[key]=dict(type='string')
    props['signal']['enum']=list(SIGNALS)
    props['warrant']['enum']=['contradiction','blocker','new_path','alternative','optional']
    props['follow']['enum']=list(OUTCOMES)
    return dict(base,properties=props,required=list(props))


def first_goal(history):
    first_user = ''
    for msg in history:
        if msg['role'] != 'user':
            continue
        for sentence in re.split(r'(?<=[。！？.!?])|\n+', msg['text']):
            sentence = sentence.strip()
            if not sentence:
                continue
            if not first_user:
                first_user = sentence[:120]
            if GOAL_CUE.search(sentence):
                return sentence[:120]
    return first_user


PRACTICE = Path(__file__).with_name('outcome.txt').read_text(encoding='utf8').strip()


def guide(history, learned='auto', practice=False):
    # Extract only fragments already present in the chosen input. No added history.
    hints={}
    if practice is True:
        hints['practice']=PRACTICE
    if learned in ('oppose','reframe','drift','blind','choose'):
        hints['weakPreference']=learned
    if len(history)<2:
        return hints
    origin_goal = first_goal(history)
    if origin_goal:
        hints['originGoal'] = origin_goal
    cues=[]
    routes=[]
    for i,msg in enumerate(history):
        for sentence in re.split(r'(?<=[。！？.!?])|\n+',msg['text']):
            sentence=sentence.strip()
            if not sentence:
                continue
            snippet=[i+1,msg['role'],sentence[:120]]
            if msg['role']=='user' and (not cues or CUE.search(sentence)):
                cues.append(snippet)
            if ROUTE.search(sentence):
                routes.append(snippet)
    if cues:
        hints['checkpoints']=cues[:1]+cues[1:][-5:]
    if routes:
        hints['otherPaths']=routes[-3:]
    if history[-1]['role'] == 'assistant' and COMPLETION_CUE.search(history[-1]['text']):
        hints['evidenceCheck'] = '核对完成层级：实现→构建→逻辑测试→交互流程→真实环境→用户目标'
    recent = history[-6:]
    if len(recent) >= 4 and sum(1 for m in recent if FIXATION_CUE.search(m['text'])) >= 3:
        hints['fixationSuspected'] = True
    return hints


def signature(msg):
    return hashlib.sha256((msg['role']+'\n'+msg['text']).encode()).digest()


def history_signature(history):
    # Consecutive "OK" replies can be identical even when the task changed.
    return hashlib.sha256(b''.join(map(signature,history))).digest()


# Local, narrowly scoped routing. Never infer competence from silence or adoption.
_PLAN = re.compile(r'(?:帮我|请|如何|怎么|怎样|能否|能不能).{0,24}(?:验收标准|验收方案|验收指标|验收办法)[呢吗吧。？?！! ]*$')
_METRIC = re.compile(r'只看|只数|只统计|只要|就算|完成率|成功率|点击率|通过率|比例|次数|人数|百分之')
_EXCLUDE = re.compile(
    r'立即|马上|赶紧|现在就|直接|照做|必须|决定|定稿|定版|敲定|拍板|之前|先别|先检查|先核|拦截|'
    r'执行|操作|运行|部署|发给|提交|推送|同步|上线|发布|投放|发出|发送|通知|对外|交付|下单|支付|付费|'
    r'转账|合同|金额|取款|投资|贷款|审计|医疗|诊断|用药|法律|安全|合规|隐私|危险|不可逆|授权|权限|密钥|'
    r'密码|删除|清理|覆盖|销毁|清空|移除|改动|修改文件|生产环境|命令|脚本|故障|出错|失败了|仍然|纠正|'
    r'反驳|质疑|不要等|[a-zA-Z/\\@#`<>{}\r\n]')


TRIAL_NOTE='本轮只做答后核查。判断验收指标能否验证用户目标，不能预设存在漏洞。'


def may_wait(text):
    return len(text)<=210 and not _EXCLUDE.search(text) and bool(re.search(r'验收|目标|希望|我想|只看|只统计|只数|只要|完成率|成功率|点击率|通过率|人数|次数',text))


def discussion(text):
    text=text.strip()
    return (18<=len(text)<=210 and not _EXCLUDE.search(text)
            and bool(_PLAN.search(text) and _METRIC.search(text)))


def topic(text):
    # Changes in punctuation, thresholds or a polite ending are not a second task.
    core=re.split('帮我|请|如何|怎么|怎样|能否|能不能',text)[0]
    core=re.sub(r'[\W\d一二三四五六七八九十百千万两零]+','',core)
    return {hashlib.sha256(core[i:i+3].encode()).digest()[:10] for i in range(len(core)-2)}


class Trial:
    """One in-memory sequence. At most one omission per two verified answers."""
    def __init__(self,clock):
        self.clock=clock
        self.clear()

    def clear(self):
        self.scope=None
        self.anchor=None
        self.topics=[]
        self.proof=None
        self.until=0

    def matches(self,key,history,data):
        return (self.clock()<self.until and self.scope==self.scope_for(key,data)
                and self.anchor==history_signature(history))

    @staticmethod
    def scope_for(key,data):
        return key, data.get('practice'), hashlib.sha256((data.get('preference') or '').encode()).digest()

    def learn(self,key,history,data,raw,advice,partial):
        proof=quote(raw.get('proof'),history[-1:],'assistant')
        if (data.get('adaptive') is not True or partial or len(history)<3 or
                not data.get('unread') or data['unread']!=advice.get('receipt') or
                advice['receipt'].startswith('trial-') or advice.get('outcome')!='covered' or
                advice.get('decision')!='keep' or raw.get('decision')!='keep' or
                raw.get('follow')!='resolved' or len(proof)<8 or proof in history[-2]['text'] or
                re.search(r'已经完成|已完成|已解决|无需修改|没有问题|没问题|符合要求|接下来|稍后|将会',proof) or
                not discussion(history[-2]['text'])):
            self.clear()
            return
        if not self.matches(key,history[:-2],data):
            self.clear()
        subject=topic(history[-2]['text'])
        proof_hash=hashlib.sha256(proof.encode()).digest()
        if len(subject)<6 or self.proof==proof_hash:
            self.clear()
            return
        if not self.topics:
            self.until=self.clock()+1800
        if not any(len(subject & prior)*2>=min(len(subject),len(prior)) for prior in self.topics):
            self.topics=(self.topics+[subject])[-2:]
        self.proof=proof_hash
        self.scope=self.scope_for(key,data)
        self.anchor=history_signature(history)

    def ready(self,key,history,data,partial):
        return (data.get('adaptive') is True and data.get('watch') is True
                and data.get('withContext') is True and not partial and not data.get('basis')
                and not data.get('after') and len(self.topics)==2 and self.matches(key,history,data))


def quote(value,history,role=None):
    if not isinstance(value,str) or not 2<=len(value.strip())<=120:
        return ''
    return value.strip() if any((role is None or m['role']==role) and value.strip() in m['text'] for m in history) else ''


def duplicate(a,b):
    def grams(s):
        s=''.join(c for c in s.lower() if c.isalnum())
        return {s[i:i+2] for i in range(len(s)-1)}
    x,y=grams(a),grams(b)
    return bool(x and y and len(x&y)*2>=0.76*(len(x)+len(y)))


def _anchor_path(store_dir, key):
    digest = hashlib.sha256(json.dumps(list(key), ensure_ascii=False).encode()).hexdigest()
    return Path(store_dir) / f'{digest}.json'


def _protect(data, entropy, *, decrypt=False):
    """Windows user protection. An unavailable provider must never cause a plaintext fallback."""
    import ctypes as ct
    class Blob(ct.Structure):
        _fields_=[('size',ct.c_uint32),('data',ct.c_void_p)]
    def blob(value):
        buf=ct.create_string_buffer(value)
        return Blob(len(value),ct.cast(buf,ct.c_void_p))
    source,salt,result=blob(data),blob(entropy),Blob()
    api=ct.WinDLL('crypt32',use_last_error=True)
    op=api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not op(ct.byref(source),None,ct.byref(salt),None,None,1,ct.byref(result)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(result.data,result.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(result.data))


def _read_frame(path):
    import base64
    value=json.loads(path.read_bytes())
    # Old records expire on the original schedule and are upgraded on the next write.
    if value.get('v')==2:
        raw=base64.b64decode(value['protected'],validate=True)
        value=json.loads(_protect(raw,path.stem.encode(),decrypt=True))
    return value


def _write_frame(path,tmp,payload):
    import base64
    raw=json.dumps(payload,ensure_ascii=False).encode()
    if os.name=='nt':
        encrypted=_protect(raw,path.stem.encode())
        raw=json.dumps(dict(v=2,protected=base64.b64encode(encrypted).decode())).encode()
    tmp.write_bytes(raw)
    os.replace(tmp,path)


def read_anchors(store_dir, key, history):
    """Read persisted conversation anchors only when verbatim-verified in approved history."""
    if not store_dir or not history:
        return {}
    path = _anchor_path(store_dir, key)
    if not path.is_file():
        return {}
    try:
        saved = _read_frame(path)
        if saved.get('v') != 1 or time.time() - float(saved.get('saved', 0)) >= STORE_TTL:
            return {}
    except Exception:
        return {}
    out = {}
    if quote(saved.get('originGoal', ''), history, 'user'):
        out['originGoal'] = saved['originGoal'].strip()
    if quote(saved.get('target', ''), history, 'user'):
        out['lastTarget'] = saved['target'].strip()
    if quote(saved.get('route', ''), history):
        out['deferred'] = saved['route'].strip()
    if quote(saved.get('assumption', ''), history):
        out['sharedAssumption'] = saved['assumption'].strip()
    return out


def guide_with_anchors(provider, uid, model, history, learned='auto', store_dir=None):
    hints = guide(history, learned)
    if not history:
        return hints
    base = default_store_dir() if store_dir is None else store_dir
    anchors = read_anchors(base, (provider, uid, model), history)
    if not anchors and provider == 'Codex':
        anchors = read_anchors(base, (uid, model), history)
    for k, v in anchors.items():
        hints.setdefault(k, v)
    return hints


@dataclass
class Frame:
    at: float
    anchor: bytes
    target: str
    route: str
    note: str
    angle: str
    turns: int
    origin_goal: str = ''
    assumption: str = ''
    receipt: str = ''  # In-memory only. Never a vote or a persistent preference.


class Tracker:
    """Bound to a single live host and its approved history. Optional verified local anchors."""
    def __init__(self,clock=time.monotonic,store_dir=None):
        self.clock=clock
        self.store_dir=Path(store_dir) if store_dir else None
        self.frames=OrderedDict()
        self.drafts=OrderedDict()
        self.trial=Trial(clock)

    def clear(self,key):
        self.trial.clear()
        self.frames.pop(key,None)
        self.drafts.pop(key,None)
        if self.store_dir:
            try:
                _anchor_path(self.store_dir, key).unlink(missing_ok=True)
            except OSError:
                pass

    def _save_frame(self, key, frame):
        if not self.store_dir:
            return
        try:
            self.store_dir.mkdir(parents=True, exist_ok=True)
            path = _anchor_path(self.store_dir, key)
            tmp = path.with_suffix('.tmp')
            payload = dict(
                v=1,
                saved=time.time(),
                anchor=frame.anchor.hex(),
                originGoal=frame.origin_goal,
                target=frame.target,
                route=frame.route,
                assumption=frame.assumption,
                note=frame.note,
                angle=frame.angle,
                turns=frame.turns,
            )
            _write_frame(path,tmp,payload)
            files = sorted(self.store_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
            now = time.time()
            for idx, item in enumerate(files):
                try:
                    if idx >= STORE_LIMIT or now - item.stat().st_mtime >= STORE_TTL:
                        item.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _load_frame(self, key, history):
        if not self.store_dir or not history:
            return None
        path = _anchor_path(self.store_dir, key)
        if not path.is_file():
            return None
        try:
            saved = _read_frame(path)
            if saved.get('v') != 1 or time.time() - float(saved.get('saved', 0)) >= STORE_TTL:
                path.unlink(missing_ok=True)
                return None
            anchor = bytes.fromhex(saved.get('anchor', ''))
        except Exception:
            return None
        origin_goal = quote(saved.get('originGoal', ''), history, 'user')
        target = quote(saved.get('target', ''), history, 'user')
        route = quote(saved.get('route', ''), history)
        assumption = quote(saved.get('assumption', ''), history)
        anchor_found = any(signature(m) == anchor for m in history)
        if not anchor_found:
            if not any((origin_goal, target, route, assumption)):
                return None
            return Frame(self.clock(), b'', target, route, '', '', 0, origin_goal, assumption)
        return Frame(
            self.clock(),
            anchor,
            target,
            route,
            str(saved.get('note', ''))[:160],
            str(saved.get('angle', '')),
            int(saved.get('turns', 0)),
            origin_goal,
            assumption,
        )

    def try_defer(self,key,history,data,partial):
        if not self.trial.ready(key,history,data,partial) or not discussion(data['draft']):
            return None
        self.trial.clear()
        receipt='trial-'+secrets.token_hex(12)
        self.observe(key,history,data['draft'],dict(decision='probe',angle='blind',receipt=receipt,
            why=TRIAL_NOTE))
        return dict(quiet(),receipt=receipt,routeReason='deferred')

    def watch(self,key,history,data,advice):
        # A standby result requires actual answer monitoring, not merely context access.
        advice.pop('receipt',None)
        enabled=bool(history and data.get('withContext') is True)
        if advice.get('routeReason')=='standby':
            if enabled and data.get('watch') is True:
                advice['receipt']=secrets.token_hex(12)
            else:
                advice.pop('routeReason')
        if enabled:
            self.observe(key,history,data['draft'],advice)

    def observe(self,key,history,draft,advice):
        """Retain no composer text. A draft must later appear as the next user turn."""
        self.drafts.pop(key,None)
        if not history or advice['decision']=='keep' or not draft.strip():
            return
        last=history_signature(history) if advice.get('receipt') else signature(history[-1])
        sent=signature(dict(role='user',text=draft.strip()))
        self.drafts[key]=(self.clock(),last,sent,advice['why'][:160],advice['angle'],advice.get('receipt',''))
        while len(self.drafts)>8:
            self.drafts.popitem(last=False)

    def prune(self):
        for key,value in list(self.drafts.items()):
            if self.clock()-value[0]>=600:
                self.drafts.pop(key,None)
        for key,value in list(self.frames.items()):
            if self.clock()-value.at>=3600:
                self.frames.pop(key,None)

    def locate(self,key,history):
        self.prune()
        prior=self.frames.get(key)
        if prior is None and self.store_dir:
            loaded = self._load_frame(key, history)
            if loaded is not None:
                prior = loaded
                self.frames[key] = prior
        pending=self.drafts.get(key)
        if pending and history:
            _,last,sent,note,angle,receipt=pending
            # Never introduce an unsubmitted draft into another review.
            if (len(history)>=3 and history[-1]['role']=='assistant' and signature(history[-2])==sent
                    and (history_signature(history[:-2]) if receipt else signature(history[-3]))==last):
                prior=Frame(self.clock(),sent,prior.target if prior else '',prior.route if prior else '',note,angle,0,
                            prior.origin_goal if prior else '', prior.assumption if prior else '',receipt)
                if receipt:
                    # Recheck the same pair at settlement. A cancelled review must not
                    # pin an unverified hypothesis to the next user turn.
                    return prior,len(history)-2
                self.frames[key]=prior
                self.drafts.pop(key,None)
            elif (history_signature(history) if receipt else signature(history[-1]))!=last:
                self.drafts.pop(key,None)
        if prior:
            if prior.anchor:
                for i in range(len(history)-1,-1,-1):
                    if signature(history[i])==prior.anchor:
                        return prior,i
                self.frames.pop(key,None)
                if self.store_dir:
                    loaded = self._load_frame(key, history)
                    if loaded is not None and not loaded.anchor:
                        self.frames[key] = loaded
                        return loaded, -1
                return None,-1
            return prior,-1
        return None,-1

    def hints(self,key,history,learned='auto',practice=False):
        hints=guide(history,learned,practice)
        prior,_=self.locate(key,history)
        if prior:
            if quote(prior.origin_goal,history,'user'):
                hints['originGoal']=prior.origin_goal
            if quote(prior.target,history,'user'):
                hints['lastTarget']=prior.target
            if quote(prior.route,history):
                hints['deferred']=prior.route
            if quote(prior.assumption,history):
                hints['sharedAssumption']=prior.assumption
            if prior.note:
                hints['previous']=prior.note
            if prior.receipt:
                hints['checkAnswer']=True
        return hints

    def settle(self,key,history,raw,advice):
        previous,pos=self.locate(key,history)
        if not history or history[-1]['role']!='assistant':
            return quiet()
        if pos==len(history)-1:
            return quiet()
        target=quote(raw.get('target'),history,'user')
        route=quote(raw.get('route'),history)
        assumption=quote(raw.get('assumption'),history)
        signal=raw.get('signal','quiet')
        follow=raw.get('follow','none')
        proof=quote(raw.get('proof'),history[pos+1:]) if pos>=0 else ''
        if follow in ('confirmed','reversed','resolved') and re.search(
                r'稍后|计划|承诺|打算|接下来|准备|尚未|还没|待验证|将会|还要|明天再|will test|plan to',proof,re.I):
            proof=''
        old=previous.note if previous else ''
        waiting=previous.receipt if previous else ''
        if not old:
            follow='none'
        elif not proof or follow not in OUTCOMES or follow=='none':
            follow='open'
        reason=advice.get('why','')
        same=old and duplicate(old,reason)
        warrant=raw.get('warrant')
        show=(advice['decision']!='keep' and signal in SIGNALS and signal!='quiet' and
              (warrant in ('contradiction','blocker','new_path') or
               (warrant=='alternative' and signal=='opportunity')))
        if signal in ('risk','drift','stop','sycophancy','evidence_gap') and warrant=='new_path':
            show=False
        if signal=='opportunity':
            seed=quote(raw.get('seed'),history[:-1])
            show=show and warrant in ('new_path','alternative') and bool(seed) and seed!=advice.get('evidence')
        if signal=='correction':
            show=show and follow=='reversed' and bool(proof)
        elif (same and not (waiting and follow=='confirmed')) or (old and follow in ('resolved','reversed','changed') and proof and
                      proof in advice.get('evidence','') and signal!='opportunity'):
            show=False
        if waiting:
            # The suggested risk is not evidence. Verify the current pair, not an
            # earlier occurrence of the goal. No credit for an ungrounded claim.
            self.drafts.pop(key,None)
            verdict='uncertain'
            if follow in ('resolved','reversed') and proof:
                verdict='covered'
            elif follow=='confirmed' and signal in ('risk','drift','evidence_gap'):
                if show and quote(advice.get('origin'),history[-2:-1],'user') and proof:
                    verdict='gap'
                else:
                    show=False
        if not show:
            cause=advice.get('routeReason') or ('duplicate' if same else 'quiet' if raw.get('decision')=='keep' else 'filtered')
            advice=dict(quiet(),routeReason=cause)
        else:
            advice=dict(advice,signal=signal,routeReason='option' if signal=='opportunity' else 'attention')
        note,angle,age='','',0
        if show and signal!='correction':
            note,angle=reason[:160],advice['angle']
        elif follow=='open' and previous and not waiting and previous.turns<5:
            note,angle,age=old,previous.angle,previous.turns+1
        if waiting:
            advice.update(outcome=verdict,receipt=waiting)
        elif old and follow in ('confirmed','resolved','reversed'):
            advice.update(outcome=follow,priorAngle=previous.angle)
        if previous and not route and follow!='changed' and signal!='opportunity':
            # An explicit rejection in the new user instruction retires the old route.
            if not any(m['role']=='user' and re.search(r'否决|不再|排除|取消|不接受|不要|放弃|算了',m['text'])
                       for m in history[pos+1:]):
                route=quote(previous.route,history)
        if previous and not target and follow!='changed':
            target=quote(previous.target,history,'user')
        if previous and not assumption and follow!='changed':
            assumption=quote(previous.assumption,history)
        origin_goal=(quote(previous.origin_goal,history,'user') if previous and previous.origin_goal else '') or target or quote(first_goal(history),history,'user')
        frame=Frame(self.clock(),signature(history[-1]),target,route,note,angle,age,origin_goal,assumption)
        self.frames[key]=frame
        self.frames.move_to_end(key)
        while len(self.frames)>8:
            self.frames.popitem(last=False)
        self._save_frame(key,frame)
        return advice


def quiet():
    return dict(decision='keep',goal='',why='',change='',draft='',angle='none')
