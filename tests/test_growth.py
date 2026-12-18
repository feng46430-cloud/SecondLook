"""Run offline. Model output is only supplied at validation boundaries."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch
import os
import tempfile
import context
import continuity as c
import live_codex as codex
import review


class CommittedDraft(unittest.IsolatedAsyncioTestCase):
    async def test_cached_first_clause_must_wait_for_commit(self):
        data=dict(provider='Codex',id='one',model='test',draft='只数首遍读完的人。',
                  withContext=True,preview=True)
        prefix=json.dumps(dict(history=[dict(role='user',text='希望第二遍才读懂。')]))
        for extra,changed in [('',False),('这轮改为只测首遍。',False),('',True)]:
            with self.subTest(extra=extra,changed=changed), patch.object(review,'validate',return_value='test'), \
                    patch.object(codex,'output') as output:
                server=codex.Server('.')
                server.tracker=Mock()
                server.prefixes.get=Mock(return_value=(prefix,{}))
                server.memo.remember(data,prefix,dict(decision='keep',draft=data['draft']))
                task=asyncio.create_task(server.run(1,data))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                output.assert_not_called()
                server.run=AsyncMock()
                if changed:
                    server.prefixes.get.return_value=(prefix+' ',{})
                server.commits[1].put_nowait(('commit',dict(draft=data['draft']+extra)))
                if changed:
                    with self.assertRaisesRegex(ValueError,'原对话已更新'):
                        await task
                    output.assert_not_called()
                elif extra:
                    await task
                    server.run.assert_awaited_once_with(1,dict(data,preview=False,draft=data['draft']+extra))
                    output.assert_not_called()
                else:
                    await task
                    server.run.assert_not_awaited()
                    self.assertEqual(0,output.call_args.kwargs['metrics']['turns'])


class Growth(unittest.TestCase):
    @unittest.skipUnless(os.name=='nt','Windows DPAPI')
    def test_anchor_encrypted_and_bound_to_conversation(self):
        with tempfile.TemporaryDirectory() as d:
            key=('Codex','test','model')
            t=c.Tracker(store_dir=d)
            t.settle(key,self.h,self.idea,self.idea)
            path=c._anchor_path(d,key)
            self.assertNotIn('重读开头',path.read_text(encoding='utf8'))
            self.assertEqual(2,json.loads(path.read_bytes())['v'])
            self.assertIn('previous',c.Tracker(store_dir=d).hints(key,self.h))
            other=('Codex','different','model')
            c._anchor_path(d,other).write_bytes(path.read_bytes())
            self.assertNotIn('previous',c.Tracker(store_dir=d).hints(other,self.h))

    def test_full_basis_can_inherit_non_draft_fields_only(self):
        msg=dict(v='42',r=['probe','','','','请验证新条件。','blind'],method='outcome')
        base=dict(goal='核对指标',why='不能证明结果',change='增加证据',draft='旧问法')
        a=codex.revision_result(json.dumps(msg),'42','这是新原稿',base)
        self.assertEqual(3,a['reused'])
        self.assertEqual('请验证新条件。',a['draft'])
        with self.assertRaises(ValueError):
            codex.revision_result(json.dumps(msg),'42','这是新原稿')
        msg['r'][4]=''
        with self.assertRaises(ValueError):
            codex.revision_result(json.dumps(msg),'42','这是新原稿',base)

    def test_no_stale_draft(self):
        now=0
        memo=review.DraftMemo(lambda:now)
        data=dict(provider='Codex',id='one',page='a',draft='约定四十秒',withContext=True,
                  preference='',model='a',practice=False)
        memo.remember(data,'history',dict(decision='keep',draft=data['draft']))
        self.assertNotIn(data['draft'],str(memo.entry))
        self.assertEqual('keep',memo.lookup(dict(data,preview=True),'history')['decision'])
        self.assertIsNone(memo.lookup(data,'new'))
        for key,v in dict(id='two',model='b',provider='AGY',draft='约定六十秒',practice=True,
                          preference='其他',page='c',basis=self.idea,after=True,withContext=False).items():
            self.assertIsNone(memo.lookup(dict(data,**{key:v}),'history'),key)
        now=90
        self.assertIsNone(memo.lookup(data,'history'))
        memo.remember(data,'',self.idea)
        self.assertIsNone(memo.lookup(data,''))

    def test_scope(self):
        self.assertTrue(context.local_workspace('X:/example/demo'))
        for path in (r'\\?\X:\example\work\sample', 'file:///X:/demo/%77ork/sample',
                     'X:/example/../work', 'X:/WORK', 'file://server/share'):
            self.assertFalse(context.local_workspace(path), path)
        for text in (r'X:\demo\work\sample', 'file:///X:/demo/%77ork/sample'):
            with self.assertRaises(ValueError):
                review.check_live(text)

    def setUp(self):
        self.h = [dict(role='user',text='我希望读者重读开头。比如换个视角。'),
                  dict(role='assistant',text='可以让旁观者讲同一个场景。')]
        self.prefix = json.dumps(dict(history=self.h))
        self.idea = dict(decision='improve',angle='reframe',signal='opportunity',
                         warrant='alternative',seed='读者重读开头',origin='读者重读开头',
                         evidence='旁观者讲同一个场景',goal='重读才懂',
                         why='视角也可以不变。',change='试着让结尾重释第一句。',
                         draft='保留原版，同时试写一个让开头变义的结尾。')

    def check_idea(self,**kw):
        raw=dict(self.idea,**kw)
        return codex.assess_answer(c.Tracker(), ('thread','model'), self.prefix, raw)

    def test_alternative_needs_real_quotes(self):
        result=self.check_idea()
        self.assertEqual('opportunity',result['signal'])
        self.assertEqual('option',result['routeReason'])
        for k in ('seed','evidence','origin'):
            r=self.check_idea(**{k:'不在记录里'})
            self.assertEqual('keep',r['decision'])
            self.assertEqual('unverified',r['routeReason'])

    def test_alternative_respects_commitment(self):
        self.h[0]['text']+='我决定沿用旁观者。'
        self.prefix=json.dumps(dict(history=self.h))
        self.assertEqual('locked',self.check_idea()['routeReason'])
        self.assertEqual('keep',self.check_idea()['decision'])
        self.assertEqual('keep',self.check_idea(signal='risk')['decision'])

    def test_short_revision_and_safe_transfer(self):
        draft='目标是文件能打开，只数导出按钮的点击次数。'
        msg=dict(v='abc',r=['probe','验证可用性','点击仍可能导出空文件',
                            '实际打开输出','请核对文件能否重新打开。','blind'],method='outcome')
        a=codex.revision_result(json.dumps(msg),'abc',draft)
        self.assertEqual('outcome',a['method'])
        self.assertEqual('probe',a['decision'])
        with self.assertRaises(ValueError):
            codex.revision_result(json.dumps(msg),'xyz',draft)
        for broken in ('第一行\n第二行', draft, 'a'*250):
            msg['r'][4]=broken
            with self.assertRaises(ValueError):
                codex.revision_result(json.dumps(msg),'abc',draft)

    def test_method_scope_and_schema(self):
        self.assertNotIn('practice',c.guide([],practice=False))
        self.assertIn('practice',c.guide([],practice=True))
        self.assertNotIn('practice',c.guide([],practice='yes'))
        for spec in (codex.SCHEMA,codex.REVISION,codex.ANSWER):
            self.assertIn('method',spec['required'])
            self.assertEqual(set(spec['properties']),set(spec['required']))
        self.assertIn('alternative',codex.ANSWER['properties']['warrant']['enum'])

    def test_keep_does_not_claim_a_method(self):
        self.assertNotIn('method',review.checked(dict(self.idea,decision='keep',method='outcome'),''))
        self.assertNotIn('method',review.checked(dict(self.idea,method='unknown'),'继续考虑其他方法。'))
        self.assertEqual('keep',self.check_idea(warrant='optional')['decision'])
