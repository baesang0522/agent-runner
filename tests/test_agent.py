"""로컬 실행기의 권한·중복·전원·SHA 경계를 외부 서비스 없이 검증한다."""
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tests.initial_publication_fixture import initial_publication

from agent_runner.execution import codex, prompts, worker
from agent_runner.github import client as github, repository, selection, verification
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


def pull(head='a' * 40, base='b' * 40):
    return {'number': 10, 'state': 'open', 'draft': False, 'user': {'login': context.OWNER},
            'head': {'sha': head, 'ref': 'codex/issue-9-local-agent',
                     'repo': {'full_name': context.REPO}},
            'base': {'sha': base, 'ref': 'main'}, 'body': 'Closes #9'}


class LocalAgentTests(unittest.TestCase):
    def setUp(self):
        context.set_project({
            'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
            'required_checks': [{'name': n, 'app_id': 15368} for n in ('Backend tests', 'Frontend tests')],
            'auto_merge': True,
        })
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_only_latest_owner_label_event_authorizes_work(self):
        def event(n, actor, kind='labeled'):
            return {'id': n, 'event': kind, 'label': {'name': 'agent:implement'},
                    'actor': {'login': actor}}
        for events, expected in [([], None), ([event(1, 'stranger')], None),
                                 ([event(1, context.OWNER)], 1),
                                 ([event(1, context.OWNER), event(2, context.OWNER, 'unlabeled')], None),
                                 ([event(1, context.OWNER), event(2, 'stranger')], None)]:
            with self.subTest(events=events), patch.object(github, 'pages', return_value=events):
                self.assertEqual(selection.label_authorization(9, 'agent:implement'), expected)

    def test_pagination_keeps_all_pages(self):
        with patch.object(system, 'run', return_value='[[{"id": 1}], [{"id": 2}]]'):
            self.assertEqual(github.pages('path'), [{'id': 1}, {'id': 2}])

    def test_fork_draft_foreign_author_and_other_base_are_rejected(self):
        for change in ('fork', 'draft', 'author', 'base', 'closed'):
            pr = pull()
            if change == 'fork':
                pr['head']['repo'] = None
            elif change == 'draft':
                pr['draft'] = True
            elif change == 'author':
                pr['user']['login'] = 'stranger'
            elif change == 'base':
                pr['base']['ref'] = 'release'
            else:
                pr['state'] = 'closed'
            self.assertFalse(selection.trusted_pr(pr))

    def test_successful_coder_pr_is_reviewed_again_after_head_or_base_change(self):
        state = {'issue-9-1': {'status': 'done', 'role': 'coder', 'pr': 10}}
        with patch.object(github, 'pages', side_effect=[[], [pull()]]), \
                patch.object(selection, 'label_authorization', return_value=None):
            key, task = list(selection.candidates(state))[0]
        state[key] = dict(task, status='done')
        for pr, count in [(pull(), 0), (pull(head='c' * 40), 1), (pull(base='c' * 40), 1)]:
            with patch.object(github, 'pages', side_effect=[[], [pr]]), \
                    patch.object(selection, 'label_authorization', return_value=None):
                self.assertEqual(len(list(selection.candidates(state))), count)

    def test_failed_issue_is_not_repeated_without_new_owner_grant(self):
        state = {'issue-9-1': {'status': 'blocked'}}
        for grant, count in [(1, 0), (2, 1)]:
            with patch.object(github, 'pages', side_effect=[[{'number': 9}], []]), \
                    patch.object(selection, 'label_authorization', return_value=grant):
                self.assertEqual(len(list(selection.candidates(state))), count)

    def test_battery_skips_network_auth_and_work(self):
        with patch.object(system, 'on_ac_power', return_value=False), \
                patch.object(repository, 'prerequisites') as auth, patch.object(repository, 'prepare') as prepare:
            worker.once(self.root)
        auth.assert_not_called()
        prepare.assert_not_called()
        self.assertFalse((self.root / 'state.json').exists())

    def test_only_github_transport_errors_are_classified_as_connection_failures(self):
        for detail in ('dial tcp 192.0.2.1:443: connect: no route to host',
                       'dial tcp: lookup api.example.test: no such host',
                       'dial tcp: lookup api.example.test: server misbehaving',
                       'net/http: TLS handshake timeout', 'read tcp: connection reset by peer'):
            result = subprocess.CompletedProcess([], 1, '', f'Get "https://api.example.test/user": {detail}')
            with self.subTest(detail=detail), patch('time.sleep'), patch.object(system.subprocess, 'run', return_value=result):
                with self.assertRaises(failures.GitHubConnectionError):
                    github.api('user')
                with self.assertRaises(failures.GitHubConnectionError):
                    github.pages('issues')
                with self.assertRaises(RuntimeError) as error:
                    system.run('git', 'fetch')
                self.assertNotIsInstance(error.exception, failures.GitHubConnectionError)
        for detail in ('gh: Bad credentials (HTTP 401)', 'gh: Forbidden (HTTP 403)',
                       'gh: timeout (HTTP 500)', 'Get "https://api.example.test/user": x509: certificate expired'):
            result = subprocess.CompletedProcess([], 1, '', detail)
            with self.subTest(detail=detail), patch('time.sleep'), patch.object(system.subprocess, 'run', return_value=result):
                with self.assertRaises(RuntimeError) as error:
                    github.api('user')
                self.assertNotIsInstance(error.exception, failures.GitHubConnectionError)
        with patch('time.sleep'), patch.object(system.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['gh', 'api'], 120)):
            with self.assertRaises(failures.GitHubConnectionError):
                github.api('user')
            with self.assertRaises(subprocess.TimeoutExpired):
                system.run('codex', 'login', 'status')

    def test_network_scan_waits_without_notice_then_recovers(self):
        for during_scan in (False, True):
            with self.subTest(during_scan=during_scan), \
                    patch.object(system, 'on_ac_power', return_value=True), \
                    patch.object(repository, 'prerequisites') as prerequisites, \
                    patch.object(selection, 'candidates', return_value=[]) as candidates, \
                    patch.object(repository, 'prepare') as prepare, \
                    patch.object(worker.mail, 'notice') as notice:
                failing = candidates if during_scan else prerequisites
                failing.side_effect = failures.GitHubConnectionError('no route to host')
                worker.once(self.root)
                first = storage.load_state(self.root)['_service']
                self.assertEqual((first['status'], first['reason']), ('network_wait', 'network'))
                worker.once(self.root)
                self.assertEqual(storage.load_state(self.root)['_service']['started_at'], first['started_at'])
                notice.assert_not_called()
                prepare.assert_not_called()
                failing.side_effect = None
                worker.once(self.root)
                self.assertNotIn('_service', storage.load_state(self.root))
                prepare.assert_not_called()
                notice.assert_not_called()

    def test_auth_failure_after_network_wait_still_requires_attention(self):
        storage.save(self.root / 'state.json', {'_service': {
            'status': 'network_wait', 'stage': 'scan', 'reason': 'network', 'started_at': 'old'}})
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(repository, 'prerequisites', side_effect=RuntimeError('HTTP 401')), \
                patch.object(worker.mail, 'notice') as notice:
            worker.once(self.root)
        record = storage.load_state(self.root)['_service']
        self.assertEqual((record['status'], record['reason']), ('blocked', 'service'))
        self.assertNotEqual(record['started_at'], 'old')
        notice.assert_called_once()

    def test_gh_queries_retry_transient_errors_but_not_permission_errors(self):
        offline = subprocess.CompletedProcess([], 1, '', 'error connecting to api.github.com\n'
                                              'check your internet connection or https://githubstatus.com')
        success = subprocess.CompletedProcess([], 0, '{}', '')
        for command in (('gh', 'api', 'user'), ('gh', 'pr', 'view', '1'), ('gh', 'pr', 'checks', '1')):
            with self.subTest(command=command), patch('time.sleep') as delay, \
                    patch.object(system.subprocess, 'run', side_effect=[
                        offline, subprocess.TimeoutExpired(command, 120), success]) as run:
                self.assertEqual(system.run(*command), '{}')
                self.assertEqual([c.args[0] for c in run.call_args_list], [command] * 3)
                self.assertEqual([c.args[0] for c in delay.call_args_list], [1, 2])
            with self.subTest(command=command), patch('time.sleep') as delay, \
                    patch.object(system.subprocess, 'run', return_value=offline) as run:
                with self.assertRaises(failures.GitHubConnectionError):
                    system.run(*command)
                self.assertEqual(run.call_count, 3)
                self.assertEqual(delay.call_count, 2)
            denied = subprocess.CompletedProcess([], 1, '', 'gh: Forbidden (HTTP 403)')
            with self.subTest(command=command), patch('time.sleep') as delay, \
                    patch.object(system.subprocess, 'run', return_value=denied) as run:
                with self.assertRaises(failures.Blocked) as caught:
                    system.run(*command)
                self.assertEqual(caught.exception.code, 'permission')
                self.assertIn('403', str(caught.exception))
                run.assert_called_once()
                delay.assert_not_called()

    def test_network_error_after_task_selection_defers_then_resumes(self):
        key = 'issue-9-1'
        task = {'role': 'coder', 'number': 9, 'grant': 1}
        offline = failures.GitHubConnectionError('no route to host')
        with (patch('time.time', return_value=1000) as clock,
              patch.object(system, 'on_ac_power', return_value=True),
              patch.object(repository, 'prerequisites'),
              patch.object(selection, 'candidates', side_effect=lambda state: [] if key in state else [(key, task)]),
              patch.object(selection, 'validate'),
              patch.object(repository, 'prepare', return_value=self.root),
              initial_publication() as verify,
              patch.object(codex, 'execute', return_value=({'outcome': 'done', 'report': 'done'}, 'logs')) as agent,
              patch.object(worker.mail, 'notice') as notice):
            verify.side_effect = [offline, {'pr': 1, 'head': 'a' * 40, 'base': 'b' * 40}]
            worker.once(self.root)
            state = storage.load_state(self.root)
            record = state[key]
            self.assertEqual((record['status'], record['reason'], record['network_stage']),
                             ('retry_pending', 'network', 'verify'))
            self.assertGreater(record['network_retry_at'], 1000)
            self.assertNotIn('worker_pid', record)
            self.assertNotIn('_service', state)
            worker.once(self.root)
            verify.assert_called_once()
            clock.return_value = record['network_retry_at']
            worker.once(self.root)
            saved = storage.load_state(self.root)[key]
            self.assertEqual(saved['status'], 'done')
            self.assertNotIn('network_retry_at', saved)
            agent.assert_called_once()
            self.assertEqual(verify.call_count, 2)
            notice.assert_not_called()

    def test_lock_prevents_two_runners(self):
        with storage.locked(self.root):
            with self.assertRaises(BlockingIOError), storage.locked(self.root):
                self.fail('second lock must not be acquired')

    def test_crash_record_blocks_new_work(self):
        storage.save(self.root / 'state.json', {'old': {'status': 'running'}})
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(repository, 'prerequisites'), patch.object(selection, 'candidates') as tasks:
            with self.assertRaisesRegex(RuntimeError, '이전 실행'):
                worker.once(self.root)
        tasks.assert_not_called()

    def test_error_and_termination_keep_worktree_and_block_task(self):
        path = self.root / 'worktree'
        path.mkdir()
        data = path / 'preserve.txt'
        data.write_text('keep')
        for failure in (RuntimeError('power disconnected'), SystemExit('service stopped')):
            with initial_publication(), patch.object(system, 'on_ac_power', return_value=True), \
                    patch.object(repository, 'prerequisites'), \
                    patch.object(selection, 'candidates', return_value=iter([
                        ('issue-9-1', {'role': 'coder', 'number': 9, 'grant': 1})])), \
                    patch.object(repository, 'prepare', return_value=path), \
                    patch.object(codex, 'execute', side_effect=failure):
                worker.once(self.root)
            self.assertEqual(storage.load_state(self.root)['issue-9-1']['status'], 'blocked')
            self.assertEqual(data.read_text(), 'keep')

    def test_report_alone_does_not_prove_coder_completion(self):
        with patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(repository, 'prerequisites'), \
                patch.object(selection, 'candidates', return_value=iter([
                    ('issue-9-1', {'role': 'coder', 'number': 9, 'grant': 1})])), \
                patch.object(repository, 'prepare', return_value=self.root), \
                patch.object(codex, 'execute', return_value=({'outcome': 'done', 'report': 'done'}, 'logs')), \
                initial_publication() as publish:
            publish.side_effect = RuntimeError('PR missing')
            worker.once(self.root)
        publish.assert_called_once()
        self.assertEqual(storage.load_state(self.root)['issue-9-1']['status'], 'blocked')

    def test_changed_sha_cannot_be_reported_as_current_review(self):
        task = {'role': 'reviewer', 'number': 10, 'head': 'a' * 40, 'base': 'b' * 40}
        with patch.object(github, 'api', return_value=pull(head='c' * 40)):
            with self.assertRaisesRegex(RuntimeError, '최신 결과'):
                verification.verify_result(task, self.root)

    def test_modified_review_worktree_is_rejected(self):
        task = {'role': 'reviewer', 'number': 10, 'head': 'a' * 40, 'base': 'b' * 40}
        with patch.object(github, 'api', side_effect=[pull(), {'object': {'sha': task['base']}}]), \
                patch.object(system, 'run', side_effect=['a' * 40, ' M src/example.py']):
            with self.assertRaisesRegex(RuntimeError, '소스가 변경'):
                verification.verify_result(task, self.root)

    def test_coder_verifies_local_sha_and_issue_link(self):
        task = {'role': 'coder', 'number': 9}
        with patch.object(github, 'pages', return_value=[pull()]), \
                patch.object(system, 'run', side_effect=['codex/issue-9-local-agent', '', 'a' * 40]):
            self.assertEqual(verification.verify_result(task, self.root), {'pr': 10, 'head': 'a' * 40, 'base': 'b' * 40})
        with patch.object(github, 'pages', return_value=[pull()]), \
                patch.object(system, 'run', side_effect=['codex/issue-9-local-agent', '', 'c' * 40]):
            with self.assertRaisesRegex(RuntimeError, '원격 HEAD'):
                verification.verify_result(task, self.root)

    def test_legacy_coder_resume_cannot_use_a_new_head_with_an_old_model_result(self):
        task = dict(role='coder', number=9, model_completed=True)
        branch = 'codex/issue-9-local-agent'
        with (patch.object(github, 'pages', side_effect=failures.GitHubConnectionError('offline')),
              patch.object(system, 'run', side_effect=[branch, '', 'a' * 40]),
              self.assertRaises(failures.GitHubConnectionError)):
            verification.verify_result(task, self.root)
        with (patch.object(github, 'pages', return_value=[pull(head='c' * 40)]),
              patch.object(system, 'run', side_effect=[branch, '', 'c' * 40]),
              self.assertRaises(failures.Blocked) as caught):
            verification.verify_result(task, self.root)
        self.assertEqual(caught.exception.code, 'sha')

    def test_running_codex_finishes_on_battery_and_releases_caffeinate_without_api_key(self):
        process, awake = MagicMock(), MagicMock()
        process.poll.side_effect = [None, 0]
        process.returncode = 0
        process.pid = 123
        state = {'issue-9-1': {'status': 'running'}}
        with patch.object(system, 'on_ac_power', return_value=False), \
                patch.object(system, 'process_started_at', return_value=1_800_000_000_000_000), \
                patch.object(subprocess, 'Popen', side_effect=[process, awake]) as popen, \
                patch.object(codex, 'stop_process') as stop, \
                patch.dict(os.environ, {'CODEX_API_KEY': 'not-a-real-key', 'OPENAI_API_KEY': 'dummy'}):
            def finish(timeout):
                (Path(state['issue-9-1']['report_dir']) / 'result.json').write_text('{"outcome":"done","report":"ok"}')
            process.wait.side_effect = finish
            result, _ = codex.execute(self.root, 'issue-9-1', {'role': 'coder', 'number': 9}, self.root, state)
            self.assertEqual(result['outcome'], 'done')
        stop.assert_called_once_with(process)
        awake.terminate.assert_called_once()
        env = popen.call_args_list[0].kwargs['env']
        self.assertNotIn('CODEX_API_KEY', env)
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertIn('123', popen.call_args_list[1].args[0])
        stored = storage.load_state(self.root)['issue-9-1']
        self.assertEqual(stored['codex_pid'], 123)
        self.assertEqual(stored['codex_pid_started_at'], 1_800_000_000_000_000)

    def test_already_gone_process_group_is_reaped_without_error(self):
        process = MagicMock(pid=123)
        with patch.object(os, 'killpg', side_effect=ProcessLookupError):
            codex.stop_process(process)
        process.wait.assert_called_once_with()

    def assert_child_stops(self, parent_exits):
        child_code = ('import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                      'print(os.getpid(), flush=True); time.sleep(60)')
        # The child inherits stdout. EOF proves it stopped even if init has not reaped it yet.
        parent_code = ('import subprocess, sys, time; '
                       f'p = subprocess.Popen([sys.executable, "-c", {child_code!r}]); '
                       + ('sys.exit()' if parent_exits else 'time.sleep(60)'))
        process = subprocess.Popen([sys.executable, '-c', parent_code], start_new_session=True,
                                   stdout=subprocess.PIPE, text=True)
        stopped = False
        try:
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], 'child did not start')
            child_pid = int(process.stdout.readline().strip())
            self.assertEqual(os.getpgid(child_pid), process.pid)
            if parent_exits:
                process.wait(timeout=5)
            with patch.object(codex, 'STOP_GRACE_SECONDS', 0.2, create=True):
                codex.stop_process(process)
            self.assertTrue(select.select([process.stdout], [], [], 2)[0],
                            'SIGTERM을 무시하는 자식이 부모 종료 후 계속 실행 중이다')
            self.assertEqual(process.stdout.read(1), '')
            self.assertIsNotNone(process.poll())
            stopped = True
        finally:
            try:
                # EOF and the reaped parent already prove shutdown. Only signal on an incomplete check.
                if not stopped:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait(timeout=5)
            finally:
                process.stdout.close()

    def test_child_stops_when_parent_exits_on_sigterm(self):
        self.assert_child_stops(parent_exits=False)

    def test_child_stops_even_when_parent_already_exited(self):
        self.assert_child_stops(parent_exits=True)

    def test_command_keeps_sandbox_chatgpt_auth_and_separate_sessions(self):
        command = codex.codex_command(self.root, self.root / 'out', self.root / 'schema')
        self.assertIn('--approve-for-me', command)
        self.assertNotIn('--sandbox', command)
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertNotIn('resume', command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', command)
        self.assertIn('GitHub Approve·병합', prompts.prompt({'role': 'coder', 'number': 9}, self.root))


if __name__ == '__main__':
    unittest.main()
