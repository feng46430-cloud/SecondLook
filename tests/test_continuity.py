"""Offline regression tests. Run from the project root with python -m unittest discover -s tests."""
import unittest
import continuity as c


def chat(*messages):
    return [dict(role=('user','assistant')[i%2],text=s) for i,s in enumerate(messages)]


class FollowThrough(unittest.TestCase):
    def setUp(self):
        self.now=0
        self.t=c.Tracker(lambda:self.now)
        self.k=('thread','model')
        self.h=chat('目标是不用教程也能完成导出。无网，暂缓在线预览。','只改了颜色，导出没有验证。')
        self.note=dict(why='没验证实际导出。',angle='blind',decision='challenge',evidence='导出没有验证')
        self.raw=dict(warrant='contradiction',signal='risk',route='暂缓在线预览',target='不用教程也能完成导出')
        self.t.settle(self.k,self.h,self.raw,self.note)

    def later(self,answer,follow='open',proof='',signal='quiet',advice=None):
        self.h+=chat('请继续。',answer)
        return self.t.settle(self.k,self.h,dict(warrant='contradiction',follow=follow,proof=proof,signal=signal),advice or c.quiet())

    def hints(self):
        return self.t.hints(self.k,self.h)

    def test_resolved(self):
        a=self.later('新人已经独立导出成功。','resolved','独立导出成功')
        self.assertEqual(('keep','resolved','blind'),(a['decision'],a['outcome'],a['priorAngle']))
        self.assertNotIn('previous',self.hints())

    def test_no_false_resolution(self):
        for proof in ('导出没有验证','伪造结果','明天再测试'):
            a=self.later('明天再测试。','resolved',proof)
            self.assertNotIn('outcome',a)
            self.assertIn('previous',self.hints())

    def test_confirmed(self):
        a=self.later('实测导出失败。','confirmed','实测导出失败')
        self.assertEqual('confirmed',a['outcome'])
        self.assertNotIn('previous',self.hints())

    def test_reversal_requires_new_quote(self):
        a=self.later('晚点测试','reversed','并不存在','correction',self.note)
        self.assertEqual('keep',a['decision'])
        a=self.later('早有完整的实测记录。','reversed','完整的实测记录','correction',
                     dict(self.note,why='撤回担忧，避免重复测试。'))
        self.assertEqual('correction',a['signal'])
        self.assertEqual('reversed',a['outcome'])
        self.assertNotIn('previous',self.hints())

    def test_deferred_and_retired(self):
        self.later('先整理图片。')
        self.assertIn('deferred',self.hints())
        self.h+=chat('改为纸质交付，不再在线预览。','仅交付纸质。')
        self.t.settle(self.k,self.h,dict(follow='changed',proof='改为纸质交付'),c.quiet())
        for name in ('deferred','previous','lastTarget'):
            self.assertNotIn(name,self.hints())

    def test_opportunity(self):
        self.h+=chat('现在联网了。','仍按原计划等待。')
        a=self.t.settle(self.k,self.h,dict(warrant='new_path',signal='opportunity',seed='暂缓在线预览'),
                        dict(self.note,angle='reframe',why='能恢复在线预览了。'))
        self.assertEqual('opportunity',a['signal'])
        self.assertNotIn('deferred',self.hints())

    def test_invented_seed(self):
        self.h+=chat('继续','已联网。')
        a=self.t.settle(self.k,self.h,dict(warrant='new_path',signal='opportunity',seed='虚构的路线'),
                        dict(self.note,why='使用新路线。'))
        self.assertEqual('keep',a['decision'])

    def test_low_value(self):
        self.h+=chat('按计划继续。','已经安排分步自检。')
        a=self.t.settle(self.k,self.h,dict(signal='risk',warrant='optional'),
                        dict(self.note,why='或许还需要再检查一步。'))
        self.assertEqual('keep',a['decision'])

    def test_no_repeat(self):
        a=self.later('和之前一样。',signal='risk',advice=dict(self.note,why='没验证实际导出！'))
        self.assertEqual('keep',a['decision'])
        self.assertIn('previous',self.hints())

    def test_isolation(self):
        for key in [('thread','other'),('other','model')]:
            self.assertNotIn('previous',self.t.hints(key,self.h))
        self.assertNotIn('previous',self.t.hints(self.k,chat('换任务','好。')))
        self.assertNotIn('previous',self.hints())

    def test_expiration(self):
        self.now=3601
        self.assertNotIn('previous',self.hints())

    def test_no_unsent_draft(self):
        self.t.clear(self.k)
        self.t.observe(self.k,self.h,'尚未发出的句子',self.note)
        self.assertNotIn('尚未发出的句子',str(self.t.drafts))
        self.assertNotIn('previous',self.hints())
        self.h+=chat('这是另一个话题','好。')
        self.assertNotIn('previous',self.hints())

    def test_exact_draft_and_expiration(self):
        self.t.clear(self.k)
        self.t.observe(self.k,self.h,'即将发送的句子',self.note)
        self.h+=chat('即将发送的句子','已处理。')
        self.assertIn('previous',self.hints())
        self.t.clear(self.k)
        self.t.observe(self.k,self.h,'草稿',self.note)
        self.now=601
        self.h+=chat('草稿','好的。')
        self.assertNotIn('previous',self.hints())

    def test_blind_input(self):
        blind=[m for m in self.h if m['role']=='user']
        self.assertNotIn('只改了颜色',str(c.guide(blind+blind)))
        self.assertNotIn('weakPreference',c.guide(self.h,'not-a-mode'))
        self.assertEqual('drift',c.guide(self.h,'drift')['weakPreference'])


if __name__=='__main__':
    unittest.main()
