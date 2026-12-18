import json
import unittest
from unittest.mock import patch
import perspective as p
import nesting as n


class Nesting(unittest.TestCase):
    def setUp(self):
        self.payload=dict(draft='翻牌后十秒内发现异界。',preference='',partial=False,
            history=[dict(role='user',text='只用现有物件。'),dict(role='assistant',text='上一轮回答里有风铃。')])
        self.card=dict(angle='blind',kind='alternative',goal='看到异界',current='店内陈设',finding='变化应可重复。',
            alternative='硬币从天花板落回盘里。',test='核对是否看到硬币。',draft='试试硬币。',origin='只用现有物件',
            counter='看起来像故障。',stamp='s',canCompare=False,evidence='',verdict='仅独立版')
        self.packet=dict(data=dict(provider='Codex',model='same'),card=self.card,
                         turns=[dict(question='不相关的追问',answer='不用本轮携带')])
        self.snap=(json.dumps(self.payload),'s','scope')
        self.raw=dict(verdict='revise',origin='十秒内发现异界',quote='变化应可重复',
                      finding='玩家可能没看到第一幕。',action='让镜中的牌停在原位。',
                      test='请新玩家翻一次牌。',flip='没人发现就回到硬币。')
        mock=patch.object(p,'snapshot',return_value=self.snap)
        self.snapshots=mock.start()
        self.addCleanup(mock.stop)
        mock=patch.object(n.review,'dispatch',return_value=self.raw)
        self.send=mock.start()
        self.addCleanup(mock.stop)

    def test_one_dispatch_and_quote_must_point_to_previous(self):
        second=p.run(self.packet,'audit')
        self.assertEqual(self.send.call_count,1)
        self.assertEqual(self.send.call_args.args[:2],('Codex','same'))
        self.assertNotIn('上一轮回答里有风铃',self.send.call_args.args[2])
        self.assertNotIn('不相关的追问',self.send.call_args.args[2])
        self.assertFalse(second['stop'])
        packet=dict(self.packet,previous=second)
        self.send.return_value=dict(self.raw,quote='变化应可重复')
        with self.assertRaisesRegex(ValueError,'上一层'):
            p.run(packet,'judge')
        self.send.return_value=dict(self.raw,quote='镜中的牌',verdict='keep')
        final=p.run(packet,'judge')
        self.assertEqual('limit',final['stop'])
        self.send.reset_mock()
        with self.assertRaises(ValueError):
            p.run(dict(self.packet,previous=final),'judge')
        self.send.assert_not_called()

    def test_blind_excludes_assistant_card_and_turns(self):
        self.card.update(evidence='风铃',comparison='比较意见',verdict='各有取舍',blindspot='共同盲点')
        self.send.return_value=dict(self.raw,quote='',verdict='branch')
        second=p.run(self.packet,'branch')
        prompt=self.send.call_args.args[2]
        for s in ('硬币','风铃','比较意见','共同盲点','不相关的追问'):
            self.assertNotIn(s,prompt)
        self.assertIn('只用现有物件',prompt)
        packet=dict(self.packet,previous=second)
        self.send.return_value=dict(self.raw,quote='镜中的牌',verdict='keep')
        with self.assertRaises(ValueError):
            p.run(packet,'judge')
        self.send.return_value=dict(self.raw,quote='镜中的牌',verdict='test')
        self.assertEqual('limit',p.run(packet,'judge')['stop'])
        self.assertIn('不能靠投票',self.send.call_args.args[2])

    def test_no_gain_no_call(self):
        for patch_data in [dict(verdict='keep'),dict(verdict='test'),dict(action=self.card['alternative'])]:
            self.send.return_value=dict(self.raw,**patch_data)
            second=p.run(self.packet,'audit')
            self.assertTrue(second['stop'])
            self.send.reset_mock()
            with self.assertRaises(ValueError):
                p.run(dict(self.packet,previous=second),'judge')
            self.send.assert_not_called()

    def test_identical_words_do_not_erase_a_real_character_fix(self):
        for wrong, fixed in [('他说：再等一等… 车来了！','他说：再等一等... 车来了！'),
                             ('测试 A B','测试 AB'),('abc','ABC'),('打开率必须达到百分之九十以上','打开率必须达到百分之八十以上')]:
            self.card['alternative']=wrong
            for step in ('audit','branch'):
                self.send.return_value=dict(self.raw,action=fixed,quote='' if step=='branch' else self.raw['quote'],
                                            verdict='branch' if step=='branch' else 'revise')
                self.assertEqual('',p.run(self.packet,step)['stop'])
            self.card['alternative']=fixed
            self.assertEqual('repeat',p.run(self.packet,'branch')['stop'])

    def test_stale_or_modified_parent_never_dispatched(self):
        second=p.run(self.packet,'audit')
        self.send.reset_mock()
        for changes in [dict(previous=dict(second,action='改写后的内容。')),
                        dict(card=dict(self.card,stamp='other')),dict(card=dict(self.card,canCompare=True)),
                        dict(card=dict(self.card,alternative='换了新的第一层。'))]:
            packet=dict(self.packet,previous=second)
            packet.update(changes)
            with self.assertRaises(ValueError):
                p.run(packet,'judge')
        self.send.assert_not_called()

    def test_source_changed_during_review(self):
        self.snapshots.side_effect=[self.snap,('{}','new','scope')]
        with self.assertRaisesRegex(ValueError,'对话已变化'):
            p.run(self.packet,'audit')
        self.send.assert_called_once()

    def test_unsafe_and_invented_material(self):
        for patch_data in [dict(origin='用户没有说过'),dict(quote='上一轮回答里有风铃'),
                           dict(action='私密账本'),dict(flip=''),dict(finding='字'*300)]:
            self.send.return_value=dict(self.raw,**patch_data)
            with self.assertRaises(ValueError):
                p.run(self.packet,'audit')
        self.send.reset_mock()
        self.payload['draft']='请看 X:/example/work/sample'
        self.snapshots.return_value=(json.dumps(self.payload),'s','scope')
        with self.assertRaises(ValueError):
            p.run(self.packet,'branch')
        self.send.assert_not_called()
