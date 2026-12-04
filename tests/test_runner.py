"""공통 실행기 설정과 프로젝트 간 격리를 검증한다."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import agent
import runner


class CommonRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / 'projects.json'
        self.data = {'mail_root': str(self.root / 'common'), 'projects': {
            'one': {'repo': 'team-one/app', 'actor': 'coder-one', 'base_branch': 'develop',
                    'state_dir': str(self.root / 'one'), 'required_checks': [{'name':'Unit', 'app_id':15368}],
                    'test_commands': ['python -m unittest'], 'auto_merge': True},
            'two': {'repo': 'team-two/web', 'actor': 'coder-two', 'base_branch': 'release/stable',
                    'state_dir': str(self.root / 'two'), 'required_checks': [{'name':'Browser', 'app_id':15368}],
                    'test_commands': ['npm test'], 'auto_merge': True},
        }}
        self.write()
        agent.set_project(self.data['projects']['one'],self.data['mail_root'])

    def write(self):
        self.config.write_text(json.dumps(self.data))

    def test_different_project_changes_repo_actor_base_checks_and_commands(self):
        loaded = runner.load_config(self.config)
        runner.select(loaded, 'one')
        self.assertEqual((agent.REPO,agent.ACTOR,agent.BASE),('team-one/app','coder-one','develop'))
        self.assertEqual(agent.REQUIRED_CHECKS, {'Unit':15368})
        prompt = agent.prompt({'role':'coder','number':1}, self.root)
        self.assertIn('python -m unittest', prompt)
        self.assertNotIn('npm test', prompt)
        runner.select(loaded, 'two')
        self.assertEqual((agent.REPO,agent.OWNER,agent.ACTOR,agent.BASE),('team-two/web','team-two','coder-two','release/stable'))
        self.assertEqual(agent.REQUIRED_CHECKS, {'Browser':15368})
        prompt = agent.prompt({'role':'coder','number':1}, self.root)
        self.assertIn('npm test', prompt)
        self.assertNotIn('python -m unittest', prompt)
        self.assertNotIn('tests/backend', prompt)
        self.assertNotIn('KCS_HARNESS', prompt)

    def test_owner_organization_does_not_replace_authorized_user(self):
        runner.select(self.data, 'one')
        def event(actor):
            return [{'id':1,'event':'labeled','label':{'name':'agent:implement'},'actor':{'login':actor}}]
        with patch.object(agent,'pages',return_value=event('team-one')):
            self.assertIsNone(agent.label_authorization(1,'agent:implement'))
        with patch.object(agent,'pages',return_value=event('coder-one')):
            self.assertEqual(agent.label_authorization(1,'agent:implement'),1)

    def test_duplicate_or_nested_state_roots_are_rejected(self):
        for root in (self.root/'one', self.root/'one/child', self.root/'common'):
            with self.subTest(root=root):
                data=copy.deepcopy(self.data)
                data['projects']['two']['state_dir']=str(root)
                self.config.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    runner.load_config(self.config)

    def test_duplicate_repo_and_missing_ci_rejected(self):
        self.data['projects']['two']['repo']='TEAM-ONE/APP'
        self.write()
        with self.assertRaises(ValueError):
            runner.load_config(self.config)
        self.data['projects'].pop('two')
        self.data['projects']['one']['required_checks']=[]
        self.write()
        with self.assertRaises(ValueError):
            runner.load_config(self.config)

    def test_round_robin_uses_separate_worker_processes(self):
        child=MagicMock()
        child.wait.return_value=0
        child.poll.return_value=0
        with patch.object(runner.subprocess,'Popen',return_value=child) as start:
            runner.schedule(self.config,self.data)
            runner.schedule(self.config,self.data)
        commands=[c.args[0] for c in start.call_args_list]
        self.assertIn('one',commands[0])
        self.assertIn('two',commands[1])
        self.assertIn(str(self.config),commands[0])
        self.assertEqual(commands[0][-1],'once')
        self.assertEqual(len(commands), 4)

    def test_single_project_launches_two_workers_before_waiting(self):
        self.data['projects'].pop('two')
        child = MagicMock()
        child.poll.return_value = 0
        with patch.object(runner.subprocess, 'Popen', return_value=child) as start:
            def wait():
                self.assertEqual(start.call_count, 2)
                return 0
            child.wait.side_effect = wait
            self.assertEqual(runner.schedule(self.config, self.data), 0)
        self.assertTrue(all('one' in call.args[0] for call in start.call_args_list))

    def test_overlapping_scheduler_does_not_start_another_worker(self):
        with agent.locked(Path(self.data['mail_root'])):
            with patch.object(runner.subprocess,'Popen') as start:
                with self.assertRaises(BlockingIOError):
                    runner.schedule(self.config,self.data)
        start.assert_not_called()

    def test_same_issue_numbers_keep_separate_history(self):
        for name in ('one','two'):
            root=runner.select(self.data,name)
            root.mkdir()
            agent.save(root/'state.json',{'issue-1-1': {'status':name}})
        self.assertEqual(agent.load_state(self.root/'one')['issue-1-1']['status'],'one')
        self.assertEqual(agent.load_state(self.root/'two')['issue-1-1']['status'],'two')

    def test_metrics_use_shared_root_with_project_isolation_for_write_and_status(self):
        run_id = agent.uuid.UUID(int=1)
        for name in ('one', 'two'):
            root = runner.select(self.data, name)
            root.mkdir()
            record = dict(role='coder', number=1, status='running', started_at=agent.stamp())
            with patch.object(agent.uuid, 'uuid4', return_value=run_id):
                started = agent.start_timing(root, 'issue-1-1', record)
            record.update(status='done', finished_at=agent.stamp())
            agent.finish_timing(root, record, started)
            agent.save(root / 'state.json', {'issue-1-1': record})
            self.assertFalse((root / 'metrics').exists())
        for name in ('one', 'two'):
            root = runner.select(self.data, name)
            path = Path(self.data['mail_root']) / 'metrics' / name / f'{run_id.hex}.json'
            metric = json.loads(path.read_text())
            self.assertEqual(metric['repo'], self.data['projects'][name]['repo'])
            self.assertEqual(agent.read_timing(root, metric), metric)
            self.assertIn(str(path), agent.timing_status(root))
            self.assertNotIn('기록이 불완전', agent.timing_status(root))
        agent.set_project(self.data['projects']['one'])
        self.assertEqual(agent.metrics_dir(self.root), self.root / 'metrics')

    def test_shared_mail_config_is_not_read_from_project_files(self):
        mail_root=Path(self.data['mail_root'])
        mail_root.mkdir()
        agent.save(mail_root/'settings.json',{'sender':'common@example.com','smtp_test_accepted_at':'verified'})
        project_root=runner.select(self.data,'one')
        project_root.mkdir()
        agent.save(project_root/'settings.json',{'sender':'wrong@example.com'})
        self.assertEqual(agent.settings(project_root)['sender'],'common@example.com')

    def test_project_ci_names_work_without_backend_frontend_assumptions(self):
        runner.select(self.data,'two')
        check={'name':'Browser','bucket':'pass','link':'https://github.com/team-two/web/actions/runs/1/job/2'}
        t={'number':1,'head':'head','base':'base'}
        result={'head_sha':'head','event':'pull_request','status':'completed','conclusion':'success',
                'pull_requests':[{'number':1,'head':{'sha':'head'},'base':{'sha':'base'}}]}
        with patch.object(agent,'run',return_value=json.dumps([check])), patch.object(agent,'api',return_value=result):
            agent.ci_gate(t)

    def test_scheduler_error_notice_is_deduplicated_until_recovery(self):
        root=Path(self.data['mail_root'])
        with patch.object(agent,'flush_mail'):
            runner.mark_service_error(root, ValueError('private detail'))
            runner.mark_service_error(root, ValueError('private detail'))
            self.assertEqual(len(json.loads((root/'notifications.json').read_text())),1)
            self.assertNotIn('private detail',(root/'notifications.json').read_text())
            runner.mark_service_error(root,None)
            runner.mark_service_error(root,ValueError('again'))
            self.assertEqual(len(json.loads((root/'notifications.json').read_text())),2)

    def test_pending_supervisor_mail_is_retried_after_recovery(self):
        root = Path(self.data['mail_root'])
        root.mkdir()
        agent.save(root / 'settings.json', {
            'sender': 'sender@example.com', 'recipient': 'recipient@example.com'})
        with patch.object(agent, 'send_mail', side_effect=[OSError('offline'), None]) as send, \
                patch.object(agent.time, 'time', return_value=1000) as now:
            runner.mark_service_error(root, ValueError('configuration error'))
            box_path = root / 'notifications.json'
            self.assertEqual(next(iter(json.loads(box_path.read_text()).values()))['status'], 'pending')
            now.return_value = 1061
            runner.mark_service_error(root, None)
            runner.mark_service_error(root, None)
        self.assertEqual(send.call_count, 2)
        box = json.loads(box_path.read_text())
        self.assertEqual(len(box), 1)
        self.assertEqual(next(iter(box.values()))['status'], 'sent')
        self.assertEqual(json.loads((root / 'supervisor-status.json').read_text())['status'], 'recovered')

    def test_reconfiguring_mail_preserves_existing_keychain_item_name(self):
        root=Path(self.data['mail_root'])
        root.mkdir()
        agent.save(root/'settings.json',{'keychain_service':'Existing.smtp','smtp_test_accepted_at':'old'})
        agent.configure(root,'sender@example.com','recipient@example.com',60)
        settings=agent.settings(root)
        self.assertEqual(settings['keychain_service'],'Existing.smtp')
        self.assertNotIn('smtp_test_accepted_at',settings)

    def test_repo_default_branch_used_when_registering(self):
        self.data['projects']={}
        self.write()
        metadata={'full_name':'org/new','name':'new','default_branch':'trunk'}
        protection={'required_status_checks':{'checks':[{'context':'Build','app_id':15368}]}}
        with patch.object(agent,'api',side_effect=[metadata,protection,{'login':'operator'}]), \
                patch.object(agent,'run',return_value='git@github.com:org/new.git'), \
                patch.object(agent,'install'):
            runner.register(self.config,'org/new',self.root,'new',None)
        project=runner.load_config(self.config)['projects']['new']
        self.assertEqual(project['base_branch'],'trunk')
        self.assertEqual(project['actor'],'operator')
        self.assertEqual(project['required_checks'],[{'name':'Build','app_id':15368}])


if __name__=='__main__':
    unittest.main()
