"""공통 설정 브리지와 새 Codex 프로세스 경계를 임시 데이터로 검사한다."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from agent_runner.execution import codex
from agent_runner.notifications import mail
from agent_runner.projects import context, settings
from agent_runner.runtime import state as storage
from menubar import bridge


class RoleModelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / 'project'
        self.config = self.root / 'projects.json'
        storage.save(self.config, {'mail_root': str(self.root), 'projects': {}})
        common = patch.object(context, 'MAIL_ROOT', self.root)
        common.start()
        self.addCleanup(common.stop)

    def request(self, *args, code=0):
        with patch('sys.argv', ['bridge', '--config', str(self.config), *args]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bridge.main(), code, out.getvalue())
        return json.loads(out.getvalue())

    def save(self, coder, reviewer, **kwargs):
        return self.request('save-models', '--coder=' + coder, '--reviewer=' + reviewer, **kwargs)

    def test_catalog_candidates_and_legacy_defaults(self):
        catalog = {'models': [{'slug': 'model-a', 'visibility': 'list'}, {'slug': 'hidden', 'visibility': 'hide'}]}
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(catalog), '')) as run:
            result = self.request('models')
        self.assertEqual(run.call_args.args[0][:3], ['codex', 'debug', 'models'])
        self.assertEqual(result['choices'], ['model-a'])
        self.assertEqual(result['models'], {'coder': '', 'reviewer': ''})
        self.assertFalse(result.get('catalog_error'))
        self.assertFalse((self.root / 'settings.json').exists())

    def test_cli_usage_precedes_large_final_json(self):
        result = json.dumps({'report': 'x' * 20000})
        (self.root / 'result.json').write_text(result)
        (self.root / 'execution.log').write_text('model: actual\nreasoning effort: medium\ntokens used\n80,970\n' + result)
        codex.launch_summary(self.root, 'verify', '검증', 0)
        summary = json.loads((self.root / 'launch.json').read_text())
        self.assertEqual((summary['tokens'], summary['prompt_bytes']), (80970, 6))

    def test_coder_effort_round_trip_and_legacy_save(self):
        self.request('save-models', '--coder=a', '--reviewer=b', '--effort=medium')
        self.save('a', 'b')
        catalog = {'models': [dict(slug='a', visibility='list', supported_reasoning_levels=[dict(effort='medium')])]}
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(catalog), '')):
            result = self.request('models')
        self.assertEqual(result['effort'], 'medium')
        self.assertEqual(result['efforts'], {'a': ['medium']})
        self.request('save-models', '--coder=a', '--reviewer=b', '--effort=invalid', code=1)
        self.assertEqual(settings.coder_effort(settings.read(self.root)), 'medium')
        self.request('save-models', '--coder=a', '--reviewer=b', '--effort=')
        self.assertEqual(settings.coder_effort(settings.read(self.root)), '')
        args = codex.codex_command(self.root, 'out', 'schema', 'gpt-6.2-astra')
        self.assertFalse(any('reasoning_effort' in arg for arg in args))

    def test_catalog_failure_keeps_saved_models_editable(self):
        self.save('model-a', '')
        for failure in [FileNotFoundError(), subprocess.TimeoutExpired('codex', 10), ValueError()]:
            with self.subTest(failure=failure), patch('subprocess.run', side_effect=failure):
                result = self.request('models')
                self.assertEqual(result['models'], {'coder': 'model-a', 'reviewer': ''})
                self.assertEqual(result['choices'], [])
                self.assertTrue(result['catalog_error'])

    def test_invalid_saved_id_can_be_corrected_through_bridge(self):
        path = self.root / 'settings.json'
        for invalid in ('bad model', 123):
            with self.subTest(invalid=invalid), patch('subprocess.run', side_effect=FileNotFoundError()):
                storage.save(path, {'role_models': {'coder': invalid, 'reviewer': 'model-b'}})
                result = self.request('models')
                models = result['models']
                self.assertIn(str(invalid), models['coder'])
                self.assertEqual(models['reviewer'], 'model-b')
                self.assertIn('coder', result['model_error'])
                self.assertIn('error', self.save(models['coder'], models['reviewer'], code=1))
                self.assertEqual(settings.read(self.root)['role_models']['coder'], invalid)
                self.save('model-a', models['reviewer'])
                reloaded = self.request('models')
                self.assertEqual(reloaded['models'], {'coder': 'model-a', 'reviewer': 'model-b'})
                self.assertFalse(reloaded.get('model_error'))

    def test_mail_cli_reports_settings_lock_contention(self):
        runner = [sys.executable, str(Path(__file__).resolve().parents[1] / 'runner.py'),
                  '--config', str(self.config)]
        configure = ['configure-mail', '--sender', 'a@example.com', '--recipient', 'b@example.com']
        with settings.edit(self.root):
            for args in (configure, ['mail-test']):
                with self.subTest(command=args[0]):
                    result = subprocess.run([*runner, *args], capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('사용 중', result.stderr)
            self.assertEqual(settings.read(self.root), {})
        subprocess.run([*runner, *configure], check=True, timeout=10)
        self.assertEqual(settings.read(self.root)['sender'], 'a@example.com')

    def test_saves_preserve_other_settings_and_fail_atomically(self):
        path = self.root / 'settings.json'
        storage.save(path, {'keychain_service': 'test', 'smtp_test_accepted_at': 'ok', 'extra': 123})
        self.save('model-a', 'model-b')
        self.assertEqual(mail.settings(self.root)['smtp_test_accepted_at'], 'ok')
        mail.configure(self.root, 'a@example.com', 'b@example.com', 7)
        expected = mail.settings(self.root)
        self.assertEqual(expected['role_models'], {'coder': 'model-a', 'reviewer': 'model-b'})
        self.assertEqual(expected['task_timeout_seconds'], 420)
        self.assertEqual(expected['extra'], 123)
        for bad in ['--oss', 'a/b', 'a b', 'a\nb', 'a;id', 'a' * 129]:
            self.assertIn('error', self.save('', bad, code=1))
        with settings.edit(self.root):
            self.assertIn('error', self.save('', '', code=1))
            with self.assertRaises(BlockingIOError):
                mail.configure(self.root, 'a@example.com', 'b@example.com', 1)
            with self.assertRaises(BlockingIOError), patch.object(mail, 'send_mail') as send:
                mail.mail_test(self.root)
            send.assert_not_called()
        with patch.object(storage, 'save', side_effect=OSError('disk full')):
            self.assertIn('disk full', self.save('', '', code=1)['error'])
        self.assertEqual(mail.settings(self.root), expected)

    def test_worker_reads_complete_settings_during_save(self):
        self.save('old-coder', 'old-reviewer')
        replace = Path.replace

        def before_publish(temp, target):
            self.assertEqual(settings.read(self.root)['role_models'],
                             {'coder': 'old-coder', 'reviewer': 'old-reviewer'})
            return replace(temp, target)

        with patch.object(Path, 'replace', before_publish):
            self.save('new-coder', 'new-reviewer')
        self.assertEqual(settings.read(self.root)['role_models'],
                         {'coder': 'new-coder', 'reviewer': 'new-reviewer'})

    def test_invalid_persisted_model_or_role_cannot_start_a_process(self):
        storage.save(self.root / 'settings.json', {'role_models': {'coder': '--oss'}})
        for role in ('coder', 'other'):
            with self.subTest(role=role), patch.object(codex.prompts, 'prompt', return_value='test'), \
                    patch.object(codex.system, 'on_ac_power', return_value=True), \
                    patch('subprocess.Popen') as start, self.assertRaises(ValueError):
                codex.execute(self.project, 'key', dict(role=role, number=1), self.project, {'key': {}})
            start.assert_not_called()

    def test_each_launch_reads_current_role_and_records_request_without_fallback(self):
        self.save('model-a', 'model-b')
        for role, model, rework in [('coder', 'model-a', False), ('reviewer', 'model-b', False),
                                    ('coder', 'new-model', True), ('reviewer', '', False)]:
            task = dict(role=role, number=1, rework=rework)
            record = dict(task, timing={'run_id': 'fixture-run'})
            child, awake = MagicMock(pid=123), MagicMock()
            child.returncode = 1

            def finish():
                if role == 'reviewer' and model == 'model-b':
                    self.save('new-model', '')
                    settings.save_models(self.root, 'new-model', '', 'medium')
                env = start.call_args_list[0].kwargs['env']
                scratch = Path(env['UV_PROJECT_ENVIRONMENT']).parent.resolve()
                artifacts = Path(env['RUNNER_ARTIFACT_DIR'])
                self.assertEqual(artifacts.parent, scratch)
                self.assertEqual(Path(env['TMPDIR']), scratch)
                self.assertFalse(artifacts.is_relative_to(self.project.resolve()))
                (artifacts / 'preview.html').write_text('preview')
                if rework:
                    self.assertEqual(scratch.parent.resolve(), Path(tempfile.gettempdir()).resolve())
                    self.assertEqual(Path(env['UV_CACHE_DIR']).parent.resolve(), scratch)
                    self.assertEqual(Path(env['RUFF_CACHE_DIR']).parent.resolve(), scratch)
                log = start.call_args_list[0].kwargs['stderr']
                print('model: reported-model\nreasoning effort: high', file=log)
                print('ERROR: model_not_found', file=log, flush=True)
                return 1

            child.poll.side_effect = finish
            with patch.object(codex.prompts, 'prompt', return_value='test'), \
                    patch.object(codex.system, 'on_ac_power', return_value=True), \
                    patch.object(codex.system, 'process_started_at', return_value=1_800_000_000_000_000), \
                    patch('subprocess.Popen', side_effect=[child, awake]) as start, \
                    patch.object(codex, 'stop_process'), self.assertRaisesRegex(RuntimeError, '모델을 사용할 수 없어') as error:
                codex.execute(self.project, 'key', task, self.project, {'key': record})
            self.assertIn(model or '기본 설정', str(error.exception))
            self.assertEqual(start.call_count, 2)
            args = start.call_args_list[0].args[0]
            self.assertFalse(Path(start.call_args_list[0].kwargs['env']['UV_PROJECT_ENVIRONMENT']).parent.exists())
            if rework:
                self.assertNotIn('--add-dir', args)
                self.assertNotIn('--approve-for-me', args)
                self.assertIn('approval_policy="never"', args)
                self.assertEqual(args[args.index('--sandbox') + 1], 'workspace-write')
                self.assertEqual(start.call_args_list[0].kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
            if model:
                self.assertEqual(args[args.index('--model') + 1], model)
            else:
                self.assertNotIn('--model', args)
            if role == 'coder' and rework:
                self.assertIn('model_reasoning_effort="medium"', args)
            else:
                self.assertFalse(any('reasoning_effort' in arg for arg in args))
            self.assertEqual(storage.load_state(self.project)['key']['requested_model'], model)
            log = (Path(record['report_dir']) / 'execution.log').read_text()
            summary = json.loads((Path(record['report_dir']) / 'launch.json').read_text())
            self.assertEqual((summary['model'], summary['effort'], summary['prompt_bytes']), ('reported-model', 'high', 4))
            self.assertIn(role, log)
            self.assertIn(model or '기본 설정', log)
