"""Release gates. No platform account or API calls required."""
import json
import os
from pathlib import Path
from unittest import TestCase, mock
import context
import review
import perspective

class Public(TestCase):
    def test_unsupported_model(self):
        for model in ('QWEN3','qwen-coder','foo-qWen','bad model','--help',''):
            self.assertFalse(context.supported(model))
            with self.assertRaises(ValueError):
                review.dispatch('Codex',model,'','.')

    @mock.patch.dict(os.environ, {'SECONDLOOK_AGY':'0'})
    def test_agy_closed(self):
        self.assertEqual(list(context.records('AGY')),[])
        with self.assertRaisesRegex(ValueError,'AGY'):
            review.dispatch('AGY','example','test','.')

    def test_readonly_template(self):
        deny=json.loads((review.ROOT/'agy-readonly-settings.json').read_text())['permissions']['deny']
        self.assertTrue(all(k+'(*)' in deny for k in 'command read_file write_file search_web mcp browser_subagent'.split()))

    def test_sensitive_block(self):
        for text in ('password=example','token%3D123456','验证码是000000','私密账本'):
            with self.assertRaises(ValueError):
                review.check_live(text)

    @mock.patch.dict(os.environ,{'SECONDLOOK_AGY':'1'})
    @mock.patch('context.records',return_value=[])
    @mock.patch('pathlib.Path.exists',return_value=False)
    def test_platform_only(self,_,records):
        context.menu(True,'Codex')
        records.assert_called_once_with('Codex',scoped=True)
        records.reset_mock()
        context.menu(False,'AGY')
        records.assert_called_once_with('AGY',scoped=True)

    @mock.patch('context.menu',return_value=[dict(id='1',provider='Codex',title='same'),dict(id='2',provider='Codex',title='same')])
    @mock.patch('review.dispatch',side_effect=AssertionError('unexpected model call'))
    def test_nonunique(self,*_):
        with self.assertRaisesRegex(ValueError,'唯一'):
            perspective.run(dict(provider='Codex',id='1',page='same',draft='draft',live=True,withContext=False,history=[]))

    @mock.patch('context.menu',return_value=[dict(id='abc',provider='Codex',title='test')])
    @mock.patch('review.validate',return_value='test')
    @mock.patch('perspective.ask',side_effect=AssertionError('unexpected model call'))
    def test_old_comparison_refused(self,*_):
        data=dict(provider='Codex',id='abc',model='test',page='test',live=False,draft='new',preference='',withContext=False,
                  history=[dict(role='user',text='a'),dict(role='assistant',text='b')])
        with self.assertRaisesRegex(ValueError,'同一轮'):
            perspective.run(dict(data=data,first=dict(stamp='old',canCompare=True)),'compare')

    @mock.patch.dict(os.environ,{'SECONDLOOK_AGY':'0'})
    @mock.patch('review.run',side_effect=AssertionError('unexpected CLI'))
    def test_restricted_inputs_and_cli(self,run):
        for path in ('X:/example/work/test', 'file:///X:/example/WoRk/test', '//example/share'):
            self.assertFalse(context.local_workspace(path))
        self.assertEqual(list(context.records('AGY CLI')),[])
        with self.assertRaisesRegex(ValueError,'AGY'):
            review.agy_command('example',review.SCHEMA)
        run.assert_not_called()

    @mock.patch('review.codex_path',return_value='codex.exe')
    @mock.patch('review.run',return_value=('{}','model: example'))
    def test_codex_cli_readonly(self,run,_):
        review.dispatch('Codex','example','placeholder','.')
        cmd=run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--sandbox')+1],'read-only')
        self.assertIn('--ephemeral',cmd)
        self.assertIn('--ignore-user-config',cmd)
        self.assertIn('web_search="disabled"',cmd)

    def test_welcome_and_optional_grants(self):
        source=Path(__file__).resolve().parents[1]
        app=(source/'App.xaml.cs').read_text(encoding='utf-8')
        self.assertLess(app.index('if(!LoadOptions())'),app.index('AddVoiceSwitch(menu)'))
        grant=app.split('if(start.ShowDialog()!=true)return false;')[1].split('return SaveOptions();')[0]
        self.assertIn('ResetOptionalGrants();',grant)
        self.assertIn('Community.Agy=start.Experimental.IsChecked==true;',grant)
        self.assertIn('File.Delete(OptionsFile);ResetOptionalGrants();',app)
        for item in ('follow-voice.enabled','direct-idea.enabled'):
            self.assertIn(item,app)
        welcome=(source/'Welcome.xaml').read_text(encoding='utf-8')
        self.assertNotIn('IsChecked="True"',welcome)
