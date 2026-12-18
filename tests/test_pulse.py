import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import context
import live_codex as live
import pulse
import review


class Pulse(unittest.IsolatedAsyncioTestCase):
    question='我想做个推理游戏，玩家已经知道凶手，第二遍怎么才能让他愿意重新调查？'
    idea='把玩家换到辩护席，重新找出一审伪证。'

    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path=Path(folder.name)/'fixture'
        self.data=dict(provider='Codex',id='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            page='QA',model='synthetic',withContext=True,pulse=True)
        self.patch(context,'records',side_effect=lambda *a:iter([(0,0,self.path,'synthetic')]))
        self.menu=self.patch(context,'menu',return_value=[dict(provider='Codex',title='QA',id=self.data['id'])])
        self.output=self.patch(live,'output')
        self.server=live.Server(folder.name)
        self.write()

    def patch(self,obj,key,**kw):
        p=patch.object(obj,key,**kw)
        self.addCleanup(p.stop)
        return p.start()

    def write(self,text=None,*,age=1,extra=(),tid='a'):
        stamp=time.time()-age
        self.start=dict(type='event_msg',timestamp=datetime.datetime.fromtimestamp(stamp,datetime.timezone.utc).isoformat(),
                        payload=dict(type='task_started',turn_id=tid,started_at=int(stamp)))
        self.msg=self.user(text or self.question)
        self.rows=[self.start,self.user('# AGENTS.md instructions\n\nprivate metadata'),self.msg,*extra]
        self.save()

    def save(self):
        self.path.write_text(''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in self.rows),encoding='utf8')

    @staticmethod
    def user(text):
        return dict(type='response_item',payload=dict(type='message',role='user',content=[dict(type='input_text',text=text)]))

    def test_waveform_has_no_post_send_candidate(self):
        self.rows=self.rows[:2]
        self.save()
        self.assertIsNone(pulse.probe(self.data))
        self.rows.append(self.msg)
        self.save()
        self.assertIsNotNone(pulse.probe(self.data))

    def test_only_valid_new_message(self):
        info=pulse.probe(self.data)
        self.assertEqual(set(info),{'key','started','age','draft'})
        self.assertNotIn('private',str(info))
        for change in (dict(provider='AGY'),dict(withContext=False),dict(model='other'),dict(pulse=False)):
            self.assertIsNone(pulse.probe(dict(self.data,**change)))
        for evt in ('task_complete','turn_aborted','task_cancelled'):
            self.write(extra=[dict(type='event_msg',payload=dict(type=evt))])
            self.assertIsNone(pulse.probe(self.data))
        for m in (self.user(self.question), self.user('算了'),self.user('<reply>改口</reply>'),
                  dict(type='response_item',payload=dict(type='message',role='assistant',phase='final_answer'))):
            self.write(extra=[m])
            self.assertIsNone(pulse.probe(self.data))
        self.write(age=13)
        with self.assertRaises(ValueError):
            pulse.verify(self.data,info['key'],True)
        self.write(age=46)
        self.assertIsNone(pulse.probe(self.data))
        self.write(tid='b')
        self.assertNotEqual(info['key'],pulse.probe(self.data)['key'])
        self.menu.return_value*=2
        with self.assertRaises(ValueError):
            pulse.verify(self.data,pulse.probe(self.data)['key'],True)

    def test_fail_closed_and_speech_repair(self):
        for q in ('继续','我在想这个活动怎么做，算了，按原计划。','这个方案不用再发散，直接执行就行了，谢谢。',
                  '我觉得这个设计很好，只改里面的两个错字，其他别动。','<send_user_message_question_reply>我想看看怎么做',
                  self.question+'密码是 abcdef',self.question+'私密账本',self.question+' X:/work/example',
                  self.question+' https://example.org','/push '+self.question):
            self.write(q)
            self.assertIsNone(pulse.probe(self.data),q)
        self.write('我想让人看字幕，不对，我其实希望人闭着眼听也能知道角色在什么地方，怎么做？')
        self.assertIsNotNone(pulse.probe(self.data))
        self.msg['payload']['content'].append(dict(type='input_image'))
        self.save()
        self.assertIsNone(pulse.probe(self.data))
        self.path.write_bytes(b'incomplete')
        self.assertIsNone(pulse.probe(self.data))

    def test_invalid_result(self):
        for result in (None,{},dict(idea='普通提示',anchor='凶手'),dict(idea=self.idea,anchor='外星人'),
                       dict(idea='试试看\n写两段文字',anchor='凶手'),dict(idea='字'*43,anchor='凶手'),
                       dict(idea=self.question,anchor='凶手')):
            self.assertEqual(pulse.checked(result,self.question),'')
        with self.assertRaises(ValueError):
            pulse.checked(dict(idea='我的密码是 abc',anchor='凶手'),self.question)

    async def run_one(self,steer):
        sent=[]
        async def call(method,**kw):
            sent.append(method)
            if method=='thread/start':
                self.assertTrue(kw['ephemeral'])
                self.assertEqual(kw['sandbox'],'read-only')
                return dict(thread=dict(id='test',cwd=self.server.cwd,ephemeral=True,turns=[]),
                    model='synthetic',modelProvider='openai',approvalPolicy='never',sandbox=dict(type='readOnly'))
            if method=='turn/start':
                self.assertEqual(json.loads(kw['input'][0]['text']),dict(message=self.question))
                if steer:
                    self.rows.append(self.user('不对，停一下。'))
                    self.save()
                q=self.server.busy['test']
                q.put_nowait(('item/completed',dict(item=dict(type='agentMessage',phase='final_answer',
                    text=json.dumps(dict(idea=self.idea,anchor='凶手'))))))
                q.put_nowait(('turn/completed',dict(turn=dict(id='run',status='completed'))))
                return dict(turn=dict(id='run'))
            self.assertEqual(method,'thread/unsubscribe')
        self.server.call=call
        await self.server.handle(1,'latest',self.data)
        self.assertEqual(sent,[])
        data=dict(self.data,pulseKey=self.output.call_args.kwargs['candidate']['key'])
        await self.server.handle(2,'pulse',data)
        self.assertFalse(self.server.busy)
        self.assertEqual(sent,['thread/start','turn/start','thread/unsubscribe'])
        return self.output.call_args.kwargs

    async def test_native_route(self):
        self.assertEqual(await self.run_one(False),dict(idea=self.idea))

    async def test_steer_before_result(self):
        self.assertNotIn('idea',await self.run_one(True))
