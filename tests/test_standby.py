"""No platform calls. Replay the draft, the exact sent turn and its checked answer."""
import unittest
import json
import continuity as c
import live_codex as live
import review


class Standby(unittest.TestCase):
    def setUp(self):
        self.t=c.Tracker()
        self.key=('topic','model')
        self.h=[dict(role='user',text='旧题要验证独立完成。'),dict(role='assistant',text='上一题已经完成。')]
        self.text='新人需要独立换机并离线编辑。只看导出完成率，请评估验收方案。'
        self.data=dict(watch=True,withContext=True,draft=self.text)
        self.idea=dict(decision='probe',goal='能离线编辑',why='导出完成仍可能无法换机。',change='验证新机离线编辑。',
                       draft='请验证新机能否离线编辑。',angle='blind',method='outcome',when='answer')
        self.answer='验收标准是导出完成率达到九成。'
        self.gap=dict(self.idea,decision='improve',signal='risk',warrant='blocker',origin='新人需要独立换机',
                      evidence='导出完成率达到九成',follow='confirmed',proof='导出完成率达到九成')

    def stage(self,**kw):
        a=review.checked(self.idea,self.text)
        self.t.watch(self.key,self.h,dict(self.data,**kw),a)
        return a

    def turn(self,reply=None,draft=None):
        return self.h+[dict(role='user',text=draft or self.text),dict(role='assistant',text=reply or self.answer)]

    def settle(self,h,**raw):
        return live.assess_answer(self.t,self.key,json.dumps(dict(history=h)),dict(self.gap,**raw))

    def test_answer_requires_an_enabled_watcher(self):
        for switch in ('watch','withContext'):
            self.assertNotIn('routeReason',self.stage(**{switch:False}))
        a=review.checked(self.idea,self.text)
        self.t.watch(self.key,[],self.data,a)
        self.assertNotIn('receipt',a)
        for schema in (live.SCHEMA,live.REVISION,live.ANSWER):
            self.assertIn('when',schema['required'])
        r=[self.idea[k] for k in (*review.FIELDS,'angle')]
        packet=json.dumps(dict(v='2',r=r,when='answer',method='outcome'))
        self.assertEqual('standby',live.revision_result(packet,'2',self.text)['routeReason'])

    def test_urgency_and_decision_override_delay(self):
        for text in ('请马上发布。','直接执行上线。','请删除源文件。','已决定只统计成功率。'):
            self.assertNotIn('routeReason',review.checked(self.idea,self.text+text))
        for kw in (dict(decision='challenge'),dict(method='none'),dict(when='now')):
            self.assertNotIn('routeReason',review.checked(dict(self.idea,**kw),self.text))

    def test_match_is_not_a_copy_or_a_vote(self):
        a=self.stage()
        self.assertNotIn(self.text,str(self.t.drafts))
        self.assertNotIn('previous',self.t.hints(self.key,self.h))
        h=self.turn('新电脑断网编辑保存并重新打开。')
        self.assertNotIn('checkAnswer',self.t.hints(('other','model'),h))
        self.assertTrue(self.t.hints(self.key,h)['checkAnswer'])
        r=self.settle(h,decision='keep',signal='quiet',follow='resolved',proof='断网编辑保存并重新打开')
        self.assertEqual(('keep','covered',a['receipt']),(r['decision'],r['outcome'],r['receipt']))
        self.assertNotIn('priorAngle',r)
        self.assertNotIn('previous',self.t.hints(self.key,h))
        self.assertNotIn('receipt',self.settle(h))

    def test_unseen_same_risk_can_be_delivered_once(self):
        a=self.stage()
        h=self.turn()
        r=self.settle(h)
        self.assertEqual(('improve','gap',a['receipt']),(r['decision'],r['outcome'],r['receipt']))
        self.assertEqual(self.idea['why'],self.t.hints(self.key,h)['previous'])
        self.assertEqual('keep',self.settle(h)['decision'])
        h.extend([dict(role='user',text='请修正。'),dict(role='assistant',text='换机后需要断网保存。')])
        r=self.settle(h,decision='keep',signal='quiet',follow='resolved',proof='换机后需要断网保存')
        self.assertEqual('resolved',r['outcome'])
        self.assertNotIn('previous',self.t.hints(self.key,h))

    def test_commit_changed_or_skipped(self):
        for h in [self.turn(draft=self.text+'只测导出。'),self.turn() + self.turn()[-2:],
                  [dict(role='user',text='任务换了。')]+self.turn()[1:],
                  [self.h[0],dict(role='assistant',text='不是原答复。')]+self.turn()[-2:]]:
            self.stage()
            hints=self.t.hints(self.key,h)
            self.assertNotIn('checkAnswer',hints)
            self.assertNotIn('previous',hints)

    def test_no_credit_for_promises_or_old_quotes(self):
        for proof in ('上一题已经完成','明天再检查','不存在的结论'):
            self.stage()
            r=self.settle(self.turn('明天再检查。'),decision='keep',signal='quiet',follow='resolved',proof=proof)
            self.assertEqual('uncertain',r['outcome'])
        for kw in [dict(origin='旧题要验证独立完成'),dict(evidence='不存在'),dict(proof='不存在')]:
            self.stage()
            r=self.settle(self.turn(),**kw)
            self.assertEqual(('keep','uncertain'),(r['decision'],r['outcome']))

    def test_reuse_rechecks_mode_and_renews_receipt(self):
        memo=review.DraftMemo()
        a=self.stage()
        memo.remember(self.data,'h',a)
        self.assertIsNone(memo.lookup(dict(self.data,watch=False),'h'))
        b=memo.lookup(self.data,'h')
        self.t.watch(self.key,self.h,self.data,b)
        self.assertNotEqual(a['receipt'],b['receipt'])
        self.assertEqual(b['receipt'],self.settle(self.turn())['receipt'])
