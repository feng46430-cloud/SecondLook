"""Offline checks for source attribution and optional layouts."""
import json
import unittest

import context
import live_codex
import perspective
import review


class Tide(unittest.TestCase):
    def setUp(self):
        self.layout = dict(before='逐本播放', after='封面墙', unit='book', items=[],
                           **{'from':'sequence', 'to':'grid'})
        self.advice = dict(angle='reframe', decision='explore', goal='方便挑书',
                           why='难以回看', change='按编号查阅', draft='也比较一下封面墙。',
                           mark='长视频', sketch=self.layout)

    def test_mark_only_unique_in_latest_draft(self):
        self.assertEqual('长视频', review.checked(self.advice, '剪成长视频')['mark'])
        for text in ('改成逐个介绍', '从长视频改到另一个长视频'):
            self.assertNotIn('mark', review.checked(self.advice,text))
        self.assertNotIn('mark',review.checked(dict(self.advice, mark='哈哈'),'哈哈哈'))

    def test_fixed_decision_never_draws(self):
        result=review.checked(self.advice,'我决定拍长视频。')
        self.assertEqual('keep', result['decision'])
        self.assertNotIn('sketch',result)

    def test_bad_layout_only_drops_drawing(self):
        for patch in [dict(to='sequence'),dict(to='none'),dict(to='bad'),dict(unit='invalid'),
                      dict(items=['A','A']),dict(items=['A',None]),dict(items=['A','密码:示例']),
                      dict(before=''),dict(items=['A']*7),dict(after='甲\n乙')]:
            result=review.checked(dict(self.advice,sketch=dict(self.layout,**patch)),'剪成长视频')
            self.assertIsNone(result['sketch'])
            self.assertEqual('explore',result['decision'])

    def test_revision_tied_to_draft(self):
        packet=json.dumps(dict(v='1',r=[self.advice[k] for k in review.FIELDS+('angle',)],
                               mark='长视频',sketch=self.layout))
        result=live_codex.revision_result(packet,'1','剪成长视频')
        self.assertEqual(self.layout,result['sketch'])
        self.assertEqual('长视频',result['mark'])
        with self.assertRaises(ValueError):
            live_codex.revision_result(packet,'2','剪成长视频')

    def test_comparison(self):
        payload=dict(partial=False,draft='挑书', preference='', history=[dict(role='user',text='方便挑书'),
                     dict(role='assistant',text='逐个剪辑')])
        self.assertNotIn('逐个剪辑',str(perspective.independent_input(payload)))
        card=dict(kind='alternative',angle='reframe',goal='挑书',current='逐个剪辑',
                  finding='难找',test='',draft='',origin='挑书',evidence='逐个剪辑',
                  verdict='各有取舍',comparison='比较',blindspot='',counter='想看内页',sketch=self.layout)
        self.assertEqual(self.layout,perspective.checked(card,payload,comparing=True)['sketch'])
        card['verdict']='无法直接对照'
        self.assertIsNone(perspective.checked(card,payload,comparing=True)['sketch'])
        card['evidence']='编造的话'
        with self.assertRaises(ValueError):
            perspective.checked(card,payload,comparing=True)

    def test_same_layout_contract(self):
        for spec in (live_codex.REVISION,live_codex.ANSWER,perspective.COMPARE_SPEC):
            self.assertEqual(review.PROPERTIES['sketch'],spec['properties']['sketch'])
        self.assertFalse(context.supported('Qwen3'))
