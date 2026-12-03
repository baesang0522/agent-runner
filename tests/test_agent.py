"""로컬 실행기의 권한·중복·전원·SHA 경계를 외부 서비스 없이 검증한다."""
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch


SPEC = importlib.util.spec_from_file_location(
    'local_agent', Path(__file__).resolve().parents[1] / 'agent.py')
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)
agent.set_project({
    'repo': 'example/project', 'actor': 'example', 'base_branch': 'main',
    'required_checks': [{'name': n, 'app_id': 15368} for n in ('Backend tests', 'Frontend tests')],
    'auto_merge': True,
})



def pull(head='a' * 40, base='b' * 40):
    return {'number': 10, 'state': 'open', 'draft': False, 'user': {'login': agent.OWNER},
            'head': {'sha': head, 'ref': 'codex/issue-9-local-agent',
                     'repo': {'full_name': agent.REPO}},
            'base': {'sha': base, 'ref': 'main'}, 'body': 'Closes #9'}


class LocalAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_only_latest_owner_label_event_authorizes_work(self):
        def event(n, actor, kind='labeled'):
            return {'id': n, 'event': kind, 'label': {'name': 'agent:implement'},
                    'actor': {'login': actor}}
        for events, expected in [([], None), ([event(1, 'stranger')], None),
                                 ([event(1, agent.OWNER)], 1),
                                 ([event(1, agent.OWNER), event(2, agent.OWNER, 'unlabeled')], None),
                                 ([event(1, agent.OWNER), event(2, 'stranger')], None)]:
            with self.subTest(events=events), patch.object(agent, 'pages', return_value=events):
                self.assertEqual(agent.label_authorization(9, 'agent:implement'), expected)

    def test_pagination_keeps_all_pages(self):
        with patch.object(agent, 'run', return_value='[[{"id": 1}], [{"id": 2}]]'):
            self.assertEqual(agent.pages('path'), [{'id': 1}, {'id': 2}])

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
            self.assertFalse(agent.trusted_pr(pr))

    def test_successful_coder_pr_is_reviewed_again_after_head_or_base_change(self):
        state = {'issue-9-1': {'status': 'done', 'role': 'coder', 'pr': 10}}
        with patch.object(agent, 'pages', side_effect=[[], [pull()]]), \
                patch.object(agent, 'label_authorization', return_value=None):
            key, task = list(agent.candidates(state))[0]
        state[key] = dict(task, status='done')
        for pr, count in [(pull(), 0), (pull(head='c' * 40), 1), (pull(base='c' * 40), 1)]:
            with patch.object(agent, 'pages', side_effect=[[], [pr]]), \
                    patch.object(agent, 'label_authorization', return_value=None):
                self.assertEqual(len(list(agent.candidates(state))), count)

    def test_failed_issue_is_not_repeated_without_new_owner_grant(self):
        state = {'issue-9-1': {'status': 'blocked'}}
        for grant, count in [(1, 0), (2, 1)]:
            with patch.object(agent, 'pages', side_effect=[[{'number': 9}], []]), \
                    patch.object(agent, 'label_authorization', return_value=grant):
                self.assertEqual(len(list(agent.candidates(state))), count)

    def test_battery_skips_network_auth_and_work(self):
        with patch.object(agent, 'on_ac_power', return_value=False), \
                patch.object(agent, 'prerequisites') as auth, patch.object(agent, 'prepare') as prepare:
            agent.once(self.root)
        auth.assert_not_called()
        prepare.assert_not_called()
        self.assertFalse((self.root / 'state.json').exists())

    def test_lock_prevents_two_runners(self):
        with agent.locked(self.root):
            with self.assertRaises(BlockingIOError), agent.locked(self.root):
                self.fail('second lock must not be acquired')

    def test_crash_record_blocks_new_work(self):
        agent.save(self.root / 'state.json', {'old': {'status': 'running'}})
        with patch.object(agent, 'on_ac_power', return_value=True), \
                patch.object(agent, 'prerequisites'), patch.object(agent, 'candidates') as tasks:
            with self.assertRaisesRegex(RuntimeError, '이전 실행'):
                agent.once(self.root)
        tasks.assert_not_called()

    def test_error_and_termination_keep_worktree_and_block_task(self):
        path = self.root / 'worktree'
        path.mkdir()
        data = path / 'preserve.txt'
        data.write_text('keep')
        for failure in (RuntimeError('power disconnected'), SystemExit('service stopped')):
            with patch.object(agent, 'on_ac_power', return_value=True), \
                    patch.object(agent, 'prerequisites'), \
                    patch.object(agent, 'candidates', return_value=iter([
                        ('issue-9-1', {'role': 'coder', 'number': 9, 'grant': 1})])), \
                    patch.object(agent, 'prepare', return_value=path), \
                    patch.object(agent, 'execute', side_effect=failure):
                agent.once(self.root)
            self.assertEqual(agent.load_state(self.root)['issue-9-1']['status'], 'blocked')
            self.assertEqual(data.read_text(), 'keep')

    def test_report_alone_does_not_prove_coder_completion(self):
        with patch.object(agent, 'on_ac_power', return_value=True), \
                patch.object(agent, 'prerequisites'), \
                patch.object(agent, 'candidates', return_value=iter([
                    ('issue-9-1', {'role': 'coder', 'number': 9, 'grant': 1})])), \
                patch.object(agent, 'prepare', return_value=self.root), \
                patch.object(agent, 'execute', return_value=({'outcome': 'done', 'report': 'done'}, 'logs')), \
                patch.object(agent, 'verify_result', side_effect=RuntimeError('PR missing')):
            agent.once(self.root)
        self.assertEqual(agent.load_state(self.root)['issue-9-1']['status'], 'blocked')

    def test_changed_sha_cannot_be_reported_as_current_review(self):
        task = {'role': 'reviewer', 'number': 10, 'head': 'a' * 40, 'base': 'b' * 40}
        with patch.object(agent, 'api', return_value=pull(head='c' * 40)):
            with self.assertRaisesRegex(RuntimeError, '최신 결과'):
                agent.verify_result(task, self.root)

    def test_modified_review_worktree_is_rejected(self):
        task = {'role': 'reviewer', 'number': 10, 'head': 'a' * 40, 'base': 'b' * 40}
        with patch.object(agent, 'api', return_value=pull()), \
                patch.object(agent, 'run', side_effect=['a' * 40, ' M src/example.py']):
            with self.assertRaisesRegex(RuntimeError, '소스가 변경'):
                agent.verify_result(task, self.root)

    def test_coder_verifies_local_sha_and_issue_link(self):
        task = {'role': 'coder', 'number': 9}
        with patch.object(agent, 'pages', return_value=[pull()]), \
                patch.object(agent, 'run', side_effect=['codex/issue-9-local-agent', '', 'a' * 40]):
            self.assertEqual(agent.verify_result(task, self.root), {'pr': 10, 'head': 'a' * 40})
        with patch.object(agent, 'pages', return_value=[pull()]), \
                patch.object(agent, 'run', side_effect=['codex/issue-9-local-agent', '', 'c' * 40]):
            with self.assertRaisesRegex(RuntimeError, '원격 HEAD'):
                agent.verify_result(task, self.root)

    def test_power_disconnect_stops_codex_and_caffeinate_without_api_key(self):
        process, awake = MagicMock(), MagicMock()
        process.poll.return_value = None
        process.pid = 123
        state = {'issue-9-1': {'status': 'running'}}
        with patch.object(agent, 'on_ac_power', side_effect=[True, False]), \
                patch.object(agent.subprocess, 'Popen', side_effect=[process, awake]) as popen, \
                patch.object(agent, 'stop_process') as stop, \
                patch.dict(agent.os.environ, {'CODEX_API_KEY': 'not-a-real-key', 'OPENAI_API_KEY': 'dummy'}):
            with self.assertRaisesRegex(RuntimeError, '전원 분리'):
                agent.execute(self.root, 'issue-9-1', {'role': 'coder', 'number': 9}, self.root, state)
        stop.assert_called_once_with(process)
        awake.terminate.assert_called_once()
        env = popen.call_args_list[0].kwargs['env']
        self.assertNotIn('CODEX_API_KEY', env)
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertIn('123', popen.call_args_list[1].args[0])
        self.assertEqual(agent.load_state(self.root)['issue-9-1']['codex_pid'], 123)

    def test_already_gone_process_group_is_reaped_without_error(self):
        process = MagicMock(pid=123)
        with patch.object(agent.os, 'killpg', side_effect=ProcessLookupError):
            agent.stop_process(process)
        process.wait.assert_called_once_with()

    def assert_child_stops(self, parent_exits):
        child_code = ('import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                      'print(os.getpid(), flush=True); time.sleep(60)')
        parent_code = ('import subprocess, sys, time; '
                       f'p = subprocess.Popen([sys.executable, "-c", {child_code!r}], '
                       'stdout=subprocess.PIPE, text=True); '
                       'print(p.stdout.readline().strip(), flush=True); '
                       + ('p.stdout.close()' if parent_exits else 'time.sleep(60)'))
        process = subprocess.Popen([sys.executable, '-c', parent_code], start_new_session=True,
                                   stdout=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], 'child did not start')
            child_pid = int(process.stdout.readline().strip())
            self.assertEqual(os.getpgid(child_pid), process.pid)
            if parent_exits:
                process.wait(timeout=5)
            with patch.object(agent, 'STOP_GRACE_SECONDS', 0.2, create=True):
                agent.stop_process(process)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                result = subprocess.run(['ps', '-o', 'stat=', '-p', str(child_pid)],
                                        text=True, capture_output=True)
                # An orphan may briefly be a zombie until the host init process reaps it.
                if not result.stdout.strip() or result.stdout.strip().startswith('Z'):
                    break
                time.sleep(0.02)
            else:
                self.fail('SIGTERM을 무시하는 자식이 부모 종료 후 계속 실행 중이다')
            self.assertIsNotNone(process.poll())
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
            process.stdout.close()

    def test_child_stops_when_parent_exits_on_sigterm(self):
        self.assert_child_stops(parent_exits=False)

    def test_child_stops_even_when_parent_already_exited(self):
        self.assert_child_stops(parent_exits=True)

    def test_command_keeps_sandbox_chatgpt_auth_and_separate_sessions(self):
        command = agent.codex_command(self.root, self.root / 'out', self.root / 'schema')
        self.assertIn('--approve-for-me', command)
        self.assertNotIn('--sandbox', command)
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertNotIn('resume', command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', command)
        self.assertIn('GitHub Approve·병합', agent.prompt({'role': 'coder', 'number': 9}, self.root))


if __name__ == '__main__':
    unittest.main()
