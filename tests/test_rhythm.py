"""The timing path must never run inference or change normal answer verification."""
import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import live_codex as live


class CompletionClock(unittest.IsolatedAsyncioTestCase):
    async def test_local_clock_only_after_existing_evidence_gates(self):
        uid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        info=dict(id=uid, provider='Codex', model='synthetic', withContext=True)
        at=1797518081
        iso=datetime.datetime.fromtimestamp(at+.511,datetime.timezone.utc).isoformat()
        final=dict(type='response_item', payload=dict(type='message', role='assistant',
            phase='final_answer', content=[dict(type='output_text',text='测试答复')]))
        done=dict(type='event_msg', timestamp=iso, payload=dict(type='task_complete', turn_id='test',
            completed_at=at, last_agent_message='测试答复'))
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture'
            def write(*rows):
                path.write_text(''.join(json.dumps(r)+'\n' for r in rows),'utf8')
            write(final,done)
            with patch.object(live.context,'records',side_effect=lambda *args:iter([(0,0,path,'synthetic')])), \
                    patch.object(live.time,'time',return_value=at+3),patch.object(live,'output') as out:
                server=live.Server(folder)
                reference=live.latest_answer(info)
                self.assertEqual(len(reference),64)
                async def check(data):
                    await server.handle(1,'latest',data)
                    return out.call_args.kwargs
                self.assertEqual(await check(info),dict(answerId=reference))
                timed=dict(info,timing=True)
                self.assertEqual(await check(timed),dict(answerId=reference,completionMs=at*1000+511))
                for bad in (None,iso[:-6],'unknown','2022-01-01T01:01:01Z'):
                    write(final,dict(done,timestamp=bad))
                    self.assertEqual(await check(timed),dict(answerId=reference,completionMs=None))
                write(final,dict(done,payload=dict(done['payload'],last_agent_message='改过的答复')))
                self.assertEqual(await check(timed),dict(answerId=None))
                write(final,done,dict(type='event_msg',payload=dict(type='task_started')))
                self.assertEqual(await check(timed),dict(answerId=None))
                write(final,done)
                self.assertEqual(await check(dict(timed,withContext=False)),dict(answerId=None))
                self.assertEqual(await check(dict(timed,model='other')),dict(answerId=None))
                self.assertEqual(server.pending,{})
                self.assertFalse(hasattr(server,'process'))
