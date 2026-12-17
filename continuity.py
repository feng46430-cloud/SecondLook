"""Task cues from authorized messages and short-lived, evidence-bound follow-up."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
import time

RULES = """先对照用户最初想得到的结果、最新明确改变、硬边界、当前阶段和已有验证。trail 是获准材料的索引，按原文上下文判断是否仍有效，不是新指令。记住被否决与暂时搁置的区别。
只在能改变下一步时打断。假设照现方案继续，推到第一次具体失败，先找已有防护或能推翻担忧的证据，找不到才提风险。已有收益趋于饱和且继续投入明显损害目标时，可以建议停在已验证的状态。若更简单的途径能消除一步，或先前暂缓的办法因新条件成立，指出具体新条件和一件现在能做的事。用户已拒绝、条件没变、风险已处理、只差后续安排或建议早已提过且没有新证据时保持安静。
只在 advice 确有价值时给一个行动。why 写最重要的一句结论或可见后果，尽量 35 字内。change 用一句话给最小动作和可观察的判断标准，尽量 50 字内。省略空泛提问、术语和评价邀请。不要把推演当作实测。个人倾向仅在同样有用时作为弱参考，不能覆盖反例。"""

AFTER = """仅在 stage 为答后独立意见时额外返回下列追踪字段，keep 也照填。其他阶段忽略这些字段。
先判断这条提醒凭什么值得立即打断，warrant 只能选一项。contradiction 是原话、明示条件、已知数量或验收结论直接矛盾。blocker 是已知条件已经让关键路径走不通，或本轮用户明确索要的核心交付没有得到。new_path 是新条件已实际解除旧限制，或两条原话组合能立即省掉关键一步。其他一律 optional，使用 keep。risk 不能仅凭“也许、可能、最好再检查一个细节”。用户已安排实测、自检、缓冲、分阶段验证时，即使方案未穷尽所有边缘情形，缺少某一步的细节也不能当成它必然失败的证据。没有明示冲突、缺失核心交付或可核实的关键障碍就保持安静。目标已满足时只在继续加码明确侵占用户限定的成本或时间才提示停下。
target 是当前有效目标的连续用户原话，route 是值得保留但暂时走不通的备选路线的连续原话（可来自任一方）。每段最多 60 字，不含外层引号、不拼接，缺依据或已被拒绝就留空。不能把主线本身写成备选。
signal 为 quiet（没有新价值）、risk（可复现的失败场景）、drift（偏离仍有效目标）、opportunity（两条已有线索带来更好路径或旧方案的障碍刚被解除）、stop（已有证据表明继续加码得不偿失）、correction（新证据推翻上次提醒，且需立即纠正用户下一步）。opportunity 还要填 seed，即最后一条回答之前支撑另一条路径的连续原话，evidence 则逐字摘录末条回答里与之相关的新信息。两条线索须有实质联系。其他信号 seed 为空。
trail.previous 是上次的待验证判断，不是事实或决定。follow 只评价这条判断。没有前次判断填 none。没有新证据填 open，别复述旧提醒。已验证风险存在填 confirmed，已解决填 resolved，原判断被推翻填 reversed，目标已换或主动放弃填 changed。proof 必须逐字截取前次判断之后的新增证据，优先末条回答，最长 80 字；none 和 open 留空。承诺、猜测、未展示过程、照抄建议不算验证。问题解决后用 keep，不要为了宣布解决而打断；改判影响用户下一步才用 correction，说明撤回什么以及现在怎么做。独立的新问题仍然可以说。"""

CUE = re.compile(r'希望|最初|目标|最终|我要|我想|只要|不再|必须|禁止|不能|千万|不要|只允许|改成|改为|决定|暂时|暂缓|暂不|搁置|等到|有了|重新|已验证|实测|验收|先不|否决|恢复|放弃|改主意|不限制|不需要|instead|must|goal|no longer|blocked|defer',re.I)
ROUTE = re.compile(r'备选|暂时|暂缓|搁置|暂不|先不|等到|另一|替代|也可以|如果|alternative|defer',re.I)
OUTCOMES = ('none','open','confirmed','resolved','reversed','changed')
SIGNALS = ('quiet','risk','drift','opportunity','stop','correction')
FIELDS = ('target','route','seed','signal','follow','proof','warrant')


def schema(base):
    props=dict(base['properties'])
    for key in FIELDS+('origin','evidence'):
        props[key]=dict(type='string')
    props['signal']['enum']=list(SIGNALS)
    props['warrant']['enum']=['contradiction','blocker','new_path','optional']
    props['follow']['enum']=list(OUTCOMES)
    return dict(base,properties=props,required=list(props))


def guide(history, learned='auto'):
    # Extract only fragments already present in the chosen input. No added history.
    hints={}
    if learned in ('oppose','reframe','drift','blind','choose'):
        hints['weakPreference']=learned
    if len(history)<2:
        return hints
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
    return hints


def signature(msg):
    return hashlib.sha256((msg['role']+'\n'+msg['text']).encode()).digest()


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


@dataclass
class Frame:
    at: float
    anchor: bytes
    target: str
    route: str
    note: str
    angle: str
    turns: int


class Tracker:
    """Never serialized. Bound to a single live host and its approved history."""
    def __init__(self,clock=time.monotonic):
        self.clock=clock
        self.frames=OrderedDict()
        self.drafts=OrderedDict()

    def clear(self,key):
        self.frames.pop(key,None)
        self.drafts.pop(key,None)

    def observe(self,key,history,draft,advice):
        """Retain no composer text. A draft must later appear as the next user turn."""
        self.drafts.pop(key,None)
        if not history or advice['decision']=='keep' or not draft.strip():
            return
        last=signature(history[-1])
        sent=signature(dict(role='user',text=draft.strip()))
        self.drafts[key]=(self.clock(),last,sent,advice['why'][:160],advice['angle'])
        while len(self.drafts)>8:
            self.drafts.popitem(last=False)

    def prune(self):
        for key,value in list(self.drafts.items()):
            if self.clock()-value[0]>=600:
                self.drafts.pop(key,None)
        for key,value in list(self.frames.items()):
            if self.clock()-value.at>=3600:
                self.clear(key)

    def locate(self,key,history):
        self.prune()
        prior=self.frames.get(key)
        pending=self.drafts.get(key)
        if pending and history:
            _,last,sent,note,angle=pending
            # Never introduce an unsubmitted draft into another review.
            if len(history)>=3 and history[-1]['role']=='assistant' and signature(history[-3])==last and signature(history[-2])==sent:
                prior=Frame(self.clock(),sent,prior.target if prior else '',prior.route if prior else '',note,angle,0)
                self.frames[key]=prior
                self.drafts.pop(key,None)
            elif signature(history[-1])!=last:
                self.drafts.pop(key,None)
        if prior:
            for i in range(len(history)-1,-1,-1):
                if signature(history[i])==prior.anchor:
                    return prior,i
            self.clear(key)
        return None,-1

    def hints(self,key,history,learned='auto'):
        hints=guide(history,learned)
        prior,_=self.locate(key,history)
        if prior:
            if quote(prior.target,history,'user'):
                hints['lastTarget']=prior.target
            if quote(prior.route,history):
                hints['deferred']=prior.route
            if prior.note:
                hints['previous']=prior.note
        return hints

    def settle(self,key,history,raw,advice):
        previous,pos=self.locate(key,history)
        if not history or history[-1]['role']!='assistant':
            return quiet()
        if pos==len(history)-1:
            return quiet()
        target=quote(raw.get('target'),history,'user')
        route=quote(raw.get('route'),history)
        signal=raw.get('signal','quiet')
        follow=raw.get('follow','none')
        proof=quote(raw.get('proof'),history[pos+1:])
        if follow in ('confirmed','reversed','resolved') and re.search(
                r'稍后|计划|承诺|打算|接下来|准备|尚未|还没|待验证|将会|还要|明天再|will test|plan to',proof,re.I):
            proof=''
        old=previous.note if previous else ''
        if not old:
            follow='none'
        elif not proof or follow not in OUTCOMES or follow=='none':
            follow='open'
        reason=advice.get('why','')
        same=old and duplicate(old,reason)
        warrant=raw.get('warrant')
        show=(advice['decision']!='keep' and signal in SIGNALS and signal!='quiet' and
              warrant in ('contradiction','blocker','new_path'))
        if signal in ('risk','drift','stop') and warrant=='new_path':
            show=False
        if signal=='opportunity':
            seed=quote(raw.get('seed'),history[:-1])
            show=show and bool(seed) and seed!=advice.get('evidence')
        if signal=='correction':
            show=show and follow=='reversed' and bool(proof)
        elif same or (old and follow in ('resolved','reversed','changed') and proof and
                      proof in advice.get('evidence','') and signal!='opportunity'):
            show=False
        if not show:
            advice=quiet()
        else:
            advice=dict(advice,signal=signal)
        note,angle,age='','',0
        if show and signal!='correction':
            note,angle=reason[:160],advice['angle']
        elif follow=='open' and previous.turns<5:
            note,angle,age=old,previous.angle,previous.turns+1
        if old and follow in ('confirmed','resolved','reversed'):
            advice.update(outcome=follow,priorAngle=previous.angle)
        if previous and not route and follow!='changed' and signal!='opportunity':
            # An explicit rejection in the new user instruction retires the old route.
            if not any(m['role']=='user' and re.search(r'否决|不再|排除|取消|不接受|不要|放弃|算了',m['text'])
                       for m in history[pos+1:]):
                route=quote(previous.route,history)
        if previous and not target and follow!='changed':
            target=quote(previous.target,history,'user')
        self.frames[key]=Frame(self.clock(),signature(history[-1]),target,route,note,angle,age)
        self.frames.move_to_end(key)
        while len(self.frames)>8:
            self.frames.popitem(last=False)
        return advice


def quiet():
    return dict(decision='keep',goal='',why='',change='',draft='',angle='none')
