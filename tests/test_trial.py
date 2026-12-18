"""A skipped draft consumes two independent successes. No model or file access."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import continuity as c
import live_codex as live
import review


BOOK='目标是让读者二读才明白主角说了谎。我打算只看首读完成率。请设计验收标准。'
CLASS='希望学生听完课能自己解出陌生题。我打算只看视频播放完成率。请设计验收标准。'
PHOTO='新人需要独立换机并离线编辑。只看导出完成率，请评估验收方案。'
ACTION='这份方案马上发布，直接按九成通过。'
PROOF='要求读者二读后独立说出谎言并指出具体依据。'


class Adaptive(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now=0
        self.key=('thread','model')
        self.t=c.Tracker(lambda:self.now)
        self.h=[dict(role='user',text='仅讨论标准。'),dict(role='assistant',text='好。')]
        self.data=dict(provider='Codex',id='thread',model='model',watch=True,adaptive=True,
                       withContext=True,draft=PHOTO,live=True)

    def sample(self,text,opened=False,proof=PROOF,follow='resolved',partial=False):
        before=dict(decision='probe',why='该指标无法证明是否学会。',angle='blind',routeReason='standby')
        self.t.watch(self.key,self.h,dict(self.data,draft=text),before)
        self.h.extend([dict(role='user',text=text),dict(role='assistant',text=proof)])
        raw=dict(decision='keep',proof=proof,follow=follow)
        a=self.t.settle(self.key,self.h,raw,c.quiet())
        self.t.trial.learn(self.key,self.h,dict(self.data,after=True,unread=None if opened else before['receipt']),
                           raw,a,partial)

    def defer(self,**kw):
        return self.t.try_defer(self.key,self.h,dict(self.data,**kw),False)

    def prepare(self):
        self.sample(BOOK)
        self.assertIsNone(self.defer())
        self.sample(CLASS,proof='用没见过的新题判断能否独立解题。')

    def test_one_trial_then_rearm(self):
        self.prepare()
        trial=self.defer()
        self.assertEqual('deferred',trial['routeReason'])
        self.assertIsNone(self.defer())
        self.h.extend([dict(role='user',text=PHOTO),dict(role='assistant',text='九成导出就算成功。')])
        trail=self.t.hints(self.key,self.h)
        self.assertTrue(trail['checkAnswer'])
        spec=live.answer_schema(trail)
        self.assertIs(spec,live.TRIAL_ANSWER)
        self.assertEqual(set(spec['required']),set(spec['properties']))
        self.assertEqual(set(live.ANSWER['required'])-set(spec['required']),{'when','mark','sketch'})
        self.assertIs(live.answer_schema({'checkAnswer':True,'previous':'另一条意见'}),live.ANSWER)
        raw=dict(decision='improve',signal='risk',warrant='blocker',follow='confirmed',proof='九成导出就算成功',
                 evidence='九成导出就算成功',origin='新人需要独立换机',why='导出后新机未必能编辑。',
                 change='检查断网编辑。',goal='离线可编辑。',draft='请核对离线编辑。',angle='blind')
        result=live.assess_answer(self.t,self.key,json.dumps(dict(history=self.h)),raw)
        self.assertEqual((trial['receipt'],'gap'),(result['receipt'],result['outcome']))
        self.assertIsNone(self.defer())

    def test_only_independent_proof_counts(self):
        for kw in (dict(opened=True),dict(partial=True),dict(proof='已完成。'),dict(proof=PROOF),
                   dict(proof='学生听完课能自己解出陌生题'),dict(proof='已经完成核查，符合要求。'),
                   dict(proof='明天再检查能否用新题验证。'),dict(follow='reversed')):
            self.t.trial.clear()
            self.sample(BOOK)
            self.sample(CLASS,**kw)
            self.assertIsNone(self.defer())

    def test_rephrased_threshold_does_not_count_twice(self):
        self.sample(BOOK)
        self.sample(BOOK.replace('首读完成率','首读完成率达到九成'),proof='不提醒读者谎言，请他自行复述故事。')
        self.assertEqual(1,len(self.t.trial.topics))
        self.assertIsNone(self.defer())

    def test_only_wait_on_relevant_previews(self):
        self.assertTrue(c.may_wait(PHOTO))
        self.assertFalse(c.may_wait('这是开放创作，能不能给我一些关于叙事的灵感。'))
        self.assertFalse(c.may_wait(PHOTO+ACTION))
        self.prepare()
        self.t.clear(self.key)
        self.assertIsNone(self.defer())

    def test_boundaries(self):
        self.prepare()
        for kw in (dict(adaptive=False),dict(watch=False),dict(withContext=False),dict(after=True),
                   dict(basis={'why':'old'}),dict(practice=True),dict(preference='changed')):
            self.assertIsNone(self.defer(**kw),kw)
        for key in [('other','model'),('thread','other')]:
            self.assertIsNone(self.t.try_defer(key,self.h,self.data,False))
        self.assertIsNone(self.t.try_defer(self.key,self.h[1:],self.data,False))
        self.assertIsNone(self.t.try_defer(self.key,self.h,self.data,True))
        self.now=1801
        self.assertIsNone(self.defer())

    def test_do_not_reduce_urgent_or_unrelated(self):
        self.prepare()
        for text in [ACTION+PHOTO,PHOTO+ACTION,'删除相册后再换机。'+PHOTO,'只看次数，请帮我写一个故事。',
                     '请考虑一下，先核对再执行。'+PHOTO,'这次是医疗诊断。'+PHOTO,'/test '+PHOTO]:
            self.assertIsNone(self.defer(draft=text),text)
        self.assertTrue(self.defer())

    async def test_commit_can_veto_reduction(self):
        self.prepare()
        for tail in (ACTION,''):
            server=live.Server('.')
            server.tracker=self.t
            prefix=json.dumps(dict(history=self.h,partial=False))
            with patch.object(review,'validate',return_value='model'),patch.object(live,'output') as output:
                server.prefixes.get=lambda *args:(prefix,dict(partial=False))
                server.open=AsyncMock(side_effect=AssertionError('premature request'))
                task=asyncio.create_task(server.run(1,dict(self.data,preview=True)))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                server.run=AsyncMock()
                server.commits[1].put_nowait(('commit',dict(draft=PHOTO+tail)))
                await task
                if tail:
                    server.run.assert_awaited_once_with(1,dict(self.data,draft=PHOTO+tail,preview=False))
                    output.assert_not_called()
                else:
                    server.run.assert_not_awaited()
                    self.assertEqual(0,output.call_args.kwargs['metrics']['turns'])
                    self.assertEqual('deferred',output.call_args.kwargs['routeReason'])
