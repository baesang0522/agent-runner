"""러너가 작업 커밋의 필수 검증과 게시를 이어서 처리하는 경로."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_runner.execution import checks, codex, discard, prompts, worker
from agent_runner.github import client, repository, selection, verification
from agent_runner.projects import context
from agent_runner.runtime import errors, state as storage, system


class RequiredChecksTests(unittest.TestCase):
    def setUp(self):
        git_config = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        git_config.start()
        self.addCleanup(git_config.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q', '-b', 'main')
        self.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        self.git(self.repo, 'config', 'user.name', 'Test')
        self.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/example/project.git')
        self.git(self.repo, 'commit', '--allow-empty', '-qm', 'initial')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.base)
        self.branch = 'codex/issue-9-local-agent'
        self.path = self.root / 'worktrees' / 'issue-9'
        self.git(self.repo, 'worktree', 'add', '-qb', self.branch, str(self.path))
        self.setup = 'mkdir "$UV_PROJECT_ENVIRONMENT" && touch "$UV_PROJECT_ENVIRONMENT/prepared"'
        self.test = 'test -f "$UV_PROJECT_ENVIRONMENT/prepared" && test -f code.py'
        context.set_project(dict(repo='example/project', actor='example', base_branch='main',
                                 required_checks=[], setup_commands=[self.setup], test_commands=[self.test]))
        self.key = 'issue-9'
        self.record = dict(role='coder', number=9, grant=10)
        self.state = {self.key: self.record}
        self.events = []
        self.remote = ''
        self.pull = None
        self.fail_preflight = False
        self.fail_test = False
        self.move_head = False
        self.fail_push = False
        self.lose_push_response = False
        self.dry_run_failures = 0
        self.revoke_after_test = False

    def git(self, path, *args):
        return subprocess.check_output(['git', '-C', str(path), *args], text=True).strip()

    def agent(self, root, key, state, path, slot, **phase):
        if phase.get('rework_phase') == 'edit':
            self.events.append('resolve')
            self.assertEqual(state[key]['transaction']['conflicts'], ['code.py'])
            (path / 'code.py').write_text('print("both")\n')
            return dict(changes=[dict(path='code.py', sha256=hashlib.sha256((path / 'code.py').read_bytes()).hexdigest())])
        self.record = state[key]
        self.events.append('agent')
        if self.record['role'] == 'coder':
            text = 'print("repaired")\n' if self.record.get('repair_from') else 'print("test")\n'
            (path / 'code.py').write_text(text)
            self.git(path, 'add', 'code.py')
            self.git(path, 'commit', '-qm', 'fix: 변경 추가')
        self.record['report'] = '검증 대상 코드'

    def supervised(self, root, key, state, slot, args, env, log, deadline):
        argv = args[args.index('--') + 1:]
        self.assertEqual(args[:2], ['codex', 'sandbox'])
        self.assertIn('--include-managed-config', args)
        self.assertNotIn('GH_TOKEN', env)
        self.assertEqual(env['UV_CACHE_DIR'], str(root / 'caches' / 'uv'))
        self.assertNotEqual(Path(env['UV_PROJECT_ENVIRONMENT']).parent, Path(env['UV_CACHE_DIR']).parent)
        if '--dry-run' in argv:
            self.events.append('dry-run')
            self.assertIn(f'--force-with-lease=refs/heads/{self.branch}:{self.remote}', argv)
            self.assertTrue((Path(env['UV_PROJECT_ENVIRONMENT']) / 'prepared').is_file())
            if self.dry_run_failures:
                self.dry_run_failures -= 1
                print("fatal: unable to access 'https://github.com/example/project.git/': Could not resolve host: github.com", file=log)
                return 128
            return 0
        if argv[-1] == self.setup:
            self.events.append('setup')
        elif argv[-1] == self.test:
            self.events.append('test')
            if self.fail_test:
                return 1
        else:
            self.events.append('preflight')
            if self.fail_preflight:
                return 1
        code = subprocess.run(argv, cwd=self.path, env=env, stdout=log, stderr=log).returncode
        if argv[-1] == self.test and self.move_head:
            self.git(self.path, 'commit', '--allow-empty', '-qm', 'unexpected')
        return code

    def invoke(self, *, once=False):
        run = system.run

        def validate(task, state):
            if self.revoke_after_test and 'test' in self.events:
                raise errors.Blocked('permission')

        def transport(*args, **kwargs):
            if args[:3] == ('git', 'ls-remote', '--heads'):
                return f'{self.remote}\trefs/heads/{self.branch}' if self.remote else ''
            if args[:2] == ('git', 'push'):
                self.events.append('push')
                self.assertIn(f'--force-with-lease=refs/heads/{self.branch}:{self.remote}', args)
                if self.fail_push:
                    raise RuntimeError('push failed')
                self.remote = args[-1].split(':', 1)[0]
                if getattr(self, 'advance_after_push', False):
                    self.git(self.repo, 'commit', '--allow-empty', '-qm', 'parallel')
                    self.base = self.git(self.repo, 'rev-parse', 'HEAD')
                    self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.base)
                if self.lose_push_response:
                    raise errors.GitHubConnectionError('push response lost')
                return ''
            if args[:3] == ('gh', 'pr', 'create'):
                self.events.append('pr')
                self.pull = dict(number=12, state='open', draft=False, user={'login': 'example'},
                                 body=Path(args[-1]).read_text(), base={'ref': 'main', 'sha': self.base},
                                 head={'ref': self.branch, 'sha': self.remote, 'repo': {'full_name': context.REPO}})
                if getattr(self, 'lose_create_response', False):
                    raise errors.GitHubConnectionError('PR response lost')
                return f'https://github.com/{context.REPO}/pull/12'
            return run(*args, **kwargs)

        with (patch.object(repository, 'check_state_location'),
              patch.object(repository, 'prepare', return_value=self.path),
              patch.object(selection, 'validate', side_effect=validate),
              patch.object(selection, 'current_base', side_effect=lambda: self.base),
              patch.object(client, 'pages', side_effect=lambda query: [self.pull] if self.pull else []),
              patch.object(worker, 'agent_result', side_effect=self.agent),
              patch.object(system, 'on_ac_power', return_value=True),
              patch.object(system, 'run', side_effect=transport),
              patch.object(codex, 'supervised', side_effect=self.supervised),
              patch.dict(os.environ, GH_TOKEN='test')):
            if once:
                with (patch.object(repository, 'prerequisites'), patch.object(worker.mail, 'flush_mail'),
                      patch.object(selection, 'candidates', return_value=[(self.key, self.record)])):
                    worker.once(self.root)
                self.state = storage.load_state(self.root)
                self.record = self.state[self.key]
            else:
                worker.execute_verified(self.root, self.key, self.state, None)

    def test_local_commit_is_verified_before_push_and_pr(self):
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'push', 'pr'])
        self.assertEqual(self.record['head'], self.remote)
        self.assertEqual(self.record['pr'], 12)
        self.assertIn('Closes #9', self.pull['body'])
        self.assertTrue(checks.same_result(self.record, self.remote, self.base))

    def test_ci_publication_and_review_run_only_local_steps(self):
        context.PROJECT.update(verification_mode='ci', test_commands=['false # full suite', 'false # app build'])
        context.REQUIRED_CHECKS = {'Example CI': 15368}
        self.record['verification_mode'] = 'ci'
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'dry-run', 'push', 'pr'])
        self.assertEqual(self.record['ci_verification'], dict(status='pending', pr=12, head=self.remote,
                                                            base=self.base, required=['Example CI']))
        self.assertIn('필수 CI 대기 (Example CI)', self.pull['body'])
        self.assertNotIn('false #', self.pull['body'])
        self.path = self.root / 'worktrees' / 'pr-12-review'
        self.git(self.repo, 'worktree', 'add', '--detach', str(self.path), self.remote)
        self.key = 'review'
        self.record = self.state[self.key] = dict(role='reviewer', number=12, head=self.remote,
                                                  base=self.base, verification_mode='ci')
        self.events.clear()
        with patch.object(verification, 'verify_result', return_value={}):
            context.PROJECT['setup_commands'] = []
            self.invoke()
            self.assertEqual(self.events, ['agent'])
            self.events.clear()
            context.PROJECT.update(setup_commands=[self.setup], local_test_commands=[self.test])
            self.invoke()
        self.assertEqual(self.events, ['preflight', 'setup', 'test', 'agent'])

    def test_ci_reviewer_reuses_only_matching_registered_results(self):
        context.PROJECT.update(verification_mode='ci', test_commands=['false # full suite'],
                               local_test_commands=[' false # full suite ', self.test])
        context.REQUIRED_CHECKS = {'Example CI': 15368}
        self.record['verification_mode'] = 'ci'
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'push', 'pr'])
        source = self.record
        source['status'] = 'done'
        self.path = self.root / 'worktrees' / 'pr-12-review'
        self.git(self.repo, 'worktree', 'add', '--detach', str(self.path), self.remote)
        self.key = 'review'
        self.record = self.state[self.key] = dict(role='reviewer', number=12, source_key='issue-9',
                                                  head=self.remote, base=self.base, verification_mode='ci')
        self.events.clear()
        with patch.object(verification, 'verify_result', return_value={}):
            self.invoke()
            self.assertEqual(self.events, ['agent'])
            self.assertEqual(self.record['runner_checks']['reused_from'], 'issue-9')
            self.assertIn(source['report'], prompts.prompt(self.record, self.path))
            folder = Path(source['runner_checks']['report_dir'])
            for change in ('head', 'base', 'commands', 'environment_id'):
                saved = source['runner_checks']
                stale = dict(source, runner_checks=dict(saved, **{change: 'stale'}))
                with self.subTest(change=change):
                    self.assertFalse(checks.reuse_for_review(self.root, self.record, stale))
            proof = json.loads((folder / 'result.json').read_text())
            proof['steps'][1]['exit_code'] = 1
            storage.save(folder / 'result.json', proof)
            self.events.clear()
            self.invoke()
            self.assertEqual(self.events, ['preflight', 'setup', 'test', 'agent'])
            self.assertNotIn('reused_from', self.record['runner_checks'])

    def test_ci_mode_with_empty_commands_still_publishes_through_runner(self):
        context.PROJECT.update(verification_mode='ci', test_commands=[])
        context.REQUIRED_CHECKS = {'Example CI': 15368}
        self.record['verification_mode'] = 'ci'
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'dry-run', 'push', 'pr'])
        self.assertEqual(self.record['ci_verification']['status'], 'pending')

    def test_existing_local_task_keeps_registered_tests_after_project_switch(self):
        context.PROJECT['verification_mode'] = 'ci'
        self.invoke()
        self.assertIn('test', self.events)
        self.assertNotIn('ci_verification', self.record)

    def test_read_only_environment_is_cleaned_after_verification(self):
        self.setup += (' && mkdir "$UV_PROJECT_ENVIRONMENT/read-only"'
                       ' && touch "$UV_PROJECT_ENVIRONMENT/read-only/dependency"'
                       ' && chmod 0500 "$UV_PROJECT_ENVIRONMENT/read-only"'
                       ' "${UV_PROJECT_ENVIRONMENT%/*}"')
        context.PROJECT['setup_commands'] = [self.setup]

        self.invoke()

        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'push', 'pr'])
        folder = Path(self.record['runner_checks']['report_dir'])
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         ['0-setup.log', '1-test.log', '2-push.log', 'result.json'])

    def confirm_discard_during_publication(self, *, after_push):
        active_state = storage.active_state

        def acquire(root, key):
            latest = storage.load_state(root)
            if bool(self.remote) == after_push and latest.get(key, {}).get('publication_head'):
                latest[key].update(status='discarding', cancel_requested_at=storage.stamp())
                storage.save(root / 'state.json', latest)
            return active_state(root, key)

        with patch.object(storage, 'active_state', side_effect=acquire):
            self.invoke(once=True)
        self.assertEqual(self.record['status'], 'discarding')
        self.assertIsNone(self.pull)
        self.assertEqual(self.events.count('push'), int(after_push))

    def test_cancel_before_push_starts_no_publication(self):
        self.confirm_discard_during_publication(after_push=False)

    def test_cancel_after_push_retains_remote_head_without_creating_pr(self):
        self.confirm_discard_during_publication(after_push=True)
        self.assertEqual(self.remote, self.record['initial_remote'])

    def check_locked_publication(self, stage, change):
        active_state = storage.active_state
        wrote_body = False
        write_text = Path.write_text

        def write(path, *args, **kwargs):
            nonlocal wrote_body
            if path.name == 'body.md':
                wrote_body = True
            return write_text(path, *args, **kwargs)

        def acquire(root, key):
            latest = active_state(root, key)
            if (wrote_body if stage == 'pr' else latest.get(key, {}).get('publication_head')):
                if change == 'permission':
                    self.revoke_after_test = True
                elif change == 'sha':
                    latest[key]['runner_checks']['head'] = 'stale'
                else:
                    self.base = 'changed'
            return latest

        with (patch.object(Path, 'write_text', write), patch.object(storage, 'active_state', side_effect=acquire),
              self.assertRaises(errors.Blocked) as caught):
            self.invoke()
        self.assertEqual(caught.exception.code, change)
        self.assertEqual(self.events.count('push'), int(stage == 'pr'))
        self.assertNotIn('pr', self.events)

    def test_initial_push_rechecks_grant_under_lock(self):
        self.check_locked_publication('push', 'permission')

    def test_initial_push_rechecks_base_under_lock(self):
        self.check_locked_publication('push', 'base_changed')

    def test_pr_creation_rechecks_grant_under_lock(self):
        self.check_locked_publication('pr', 'permission')

    def test_pr_creation_rechecks_base_under_lock(self):
        self.check_locked_publication('pr', 'base_changed')

    def test_pr_creation_rechecks_verification_under_lock(self):
        self.check_locked_publication('pr', 'sha')

    def test_empty_local_commands_respect_cancel_before_push(self):
        context.PROJECT['test_commands'] = []
        instruction = prompts.prompt(self.record, self.path)
        self.assertIn('실제 push·PR 생성·수정은 실행기', instruction)
        self.confirm_discard_during_publication(after_push=False)
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'dry-run'])

    def test_empty_local_commands_retain_completed_push_and_pr_on_cancel(self):
        context.PROJECT['test_commands'] = []
        publish = worker.publication.publish

        def cancel_after_create(root, key, *args):
            result = publish(root, key, *args)
            with storage.locked(root):
                latest = storage.load_state(root)
                latest[key].update(status='discarding', cancel_requested_at=storage.stamp())
                storage.save(root / 'state.json', latest)
            return result

        with patch.object(worker.publication, 'publish', side_effect=cancel_after_create):
            self.invoke(once=True)
        self.assertEqual(self.record['status'], 'discarding')
        self.assertEqual(self.events.count('agent'), 1)
        self.assertEqual((self.events.count('push'), self.events.count('pr')), (1, 1))
        self.assertEqual((self.record['initial_remote'], self.record['published_pr']), (self.remote, 12))
        self.assertIn(self.remote, discard.remote_notice(self.record))
        self.assertIn('PR #12', discard.remote_notice(self.record))

    def test_existing_candidate_requires_its_registered_checks_on_retry(self):
        self.fail_test = True
        with self.assertRaises(errors.Blocked):
            self.invoke()
        context.PROJECT['test_commands'] = []
        with self.assertRaises(errors.Blocked) as caught:
            self.invoke()
        self.assertEqual(caught.exception.code, 'requirements')
        self.assertNotIn('push', self.events)

    def test_legacy_network_retry_verifies_existing_pr_without_new_publication(self):
        self.record.update(model_completed=True, network_retry_at=1)
        with patch.object(verification, 'verify_result', return_value={'pr': 12, 'head': 'published'}) as verify:
            self.invoke()
        verify.assert_called_once_with(self.record, self.path)
        self.assertEqual((self.record['pr'], self.record['head']), (12, 'published'))
        self.assertEqual(self.events, [])

    def test_confirmed_initial_push_cannot_recreate_deleted_branch_during_base_recovery(self):
        self.advance_after_push = True
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'retry_pending')
        self.assertEqual(self.record['initial_remote'], self.remote)
        self.remote = ''
        self.invoke(once=True)
        self.assertEqual((self.record['status'], self.record['reason']), ('blocked', 'sha'))
        self.assertEqual(self.events.count('push'), 1)
        self.assertIsNone(self.pull)

    def test_lost_create_response_reuses_existing_pr(self):
        self.lose_create_response = True
        self.invoke()
        self.assertEqual(self.record['pr'], 12)
        self.assertEqual(self.events.count('pr'), 1)
        self.assertEqual(self.events.count('push'), 1)

    def test_lost_push_response_is_reconciled_before_creating_pr(self):
        self.lose_push_response = True
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'push', 'pr'])
        self.assertEqual(self.record['head'], self.remote)
        self.assertEqual(self.record['pr'], 12)

    def test_verifier_rejects_runner_state_in_the_sandbox_temporary_root(self):
        with self.assertRaises(errors.Blocked) as raised:
            checks.preflight(self.root, self.key, self.state, self.path, None)
        self.assertEqual(raised.exception.code, 'permission')
        self.assertFalse((self.root / 'caches').exists())

    def test_environment_failure_stops_before_coder(self):
        self.fail_preflight = True
        with self.assertRaises(errors.Blocked) as raised:
            self.invoke()
        self.assertEqual(raised.exception.code, 'environment')
        self.assertEqual(self.events, ['preflight'])
        self.assertNotIn('local_candidate', self.record)

    def test_failed_test_resumes_without_coder_or_publishing_unverified_head(self):
        self.fail_test = True
        with self.assertRaises(errors.Blocked) as raised:
            self.invoke()
        self.assertEqual(raised.exception.code, 'tests')
        saved = self.record['local_candidate']
        self.assertFalse(self.remote)
        self.assertIsNone(self.pull)

        self.fail_test = False
        self.invoke()
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'setup', 'test', 'dry-run', 'push', 'pr'])
        self.assertEqual(saved, self.remote)

    def test_initial_push_dry_run_rechecks_approval_after_test(self):
        self.revoke_after_test = True
        with self.assertRaises(errors.Blocked) as raised:
            self.invoke()
        self.assertEqual(raised.exception.code, 'permission')
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test'])
        self.assertNotIn('runner_checks', self.record)

    def test_initial_push_dry_run_dns_retry_reuses_tests_and_environment(self):
        self.dry_run_failures = 3
        with patch.object(checks.time, 'sleep'), self.assertRaises(errors.GitHubConnectionError) as raised:
            self.invoke()
        self.assertEqual(raised.exception.stage, 'push')
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'dry-run', 'dry-run'])
        self.assertNotIn('runner_checks', self.record)
        saved = self.record['local_candidate']
        folder = checks.dry_run_folder(self.root, self.key, self.record)
        self.assertTrue((folder / 'environment' / 'uv-env' / 'prepared').is_file())
        self.state = storage.load_state(self.root)
        self.record = self.state[self.key]
        self.events.clear()
        self.invoke()
        self.assertEqual(self.events, ['dry-run', 'push', 'pr'])
        self.assertEqual(self.remote, saved)
        self.assertNotIn('dry_run_resume', self.record)
        self.assertFalse((folder / 'environment').exists())
        self.assertEqual(Path(self.record['runner_checks']['report_dir']), folder)
        proof = json.loads((folder / 'result.json').read_text())
        self.assertEqual(proof['base'], self.base)
        self.assertEqual([step['kind'] for step in proof['steps']],
                         ['setup', 'test', 'push', 'push', 'push', 'push'])
        self.assertEqual([step['exit_code'] for step in proof['steps']], [0, 0, 128, 128, 128, 0])

    def test_interrupted_dry_run_keeps_environment_until_child_exits(self):
        self.dry_run_failures = 3
        with patch.object(checks.time, 'sleep'), self.assertRaises(errors.GitHubConnectionError):
            self.invoke()
        folder = checks.dry_run_folder(self.root, self.key, self.record)
        self.record['status'] = 'running'
        storage.save_task(self.root, self.key, self.record)

        with (patch.object(storage, 'worker_slot', return_value=nullcontext(None)),
              patch.object(worker.mail, 'flush_mail'), patch.object(worker.mail, 'notice'),
              patch.object(system, 'recorded_pid_alive', side_effect=lambda record, name: name == 'codex_pid') as alive):
            with self.assertRaises(errors.Blocked) as active:
                worker.once(self.root)
            self.assertEqual(active.exception.code, 'active_process')
            self.assertTrue((folder / 'environment').is_dir())

            alive.side_effect = None
            alive.return_value = False
            with self.assertRaises(errors.Blocked) as interrupted:
                worker.once(self.root)
            self.assertEqual(interrupted.exception.code, 'interrupted')

        saved = storage.load_state(self.root)[self.key]
        self.assertEqual(saved['status'], 'blocked')
        self.assertNotIn('dry_run_resume', saved)
        self.assertFalse((folder / 'environment').exists())
        self.assertTrue((folder / 'result.json').is_file())

    def assert_dns_retry_reverifies(self, change_config):
        self.dry_run_failures = 3
        with patch.object(checks.time, 'sleep'), self.assertRaises(errors.GitHubConnectionError):
            self.invoke()
        folder = checks.dry_run_folder(self.root, self.key, self.record)
        change_config()
        self.events.clear()
        self.invoke()
        self.assertEqual(self.events, ['setup', 'test', 'dry-run', 'push', 'pr'])
        self.assertFalse((folder / 'environment').exists())
        self.assertEqual(self.record['runner_checks']['base'], self.base)

    def test_dns_retry_still_rechecks_approval_before_dry_run(self):
        self.dry_run_failures = 3
        with patch.object(checks.time, 'sleep'), self.assertRaises(errors.GitHubConnectionError):
            self.invoke()
        folder = checks.dry_run_folder(self.root, self.key, self.record)
        self.revoke_after_test = True

        with self.assertRaises(errors.Blocked) as raised:
            self.invoke()

        self.assertEqual(raised.exception.code, 'permission')
        self.assertEqual(self.events, ['preflight', 'agent', 'setup', 'test', 'dry-run', 'dry-run', 'dry-run'])
        self.assertFalse((folder / 'environment').exists())
        self.assertFalse(self.remote)

    def test_dns_retry_reverifies_after_base_changes(self):
        def advance():
            self.git(self.repo, 'commit', '--allow-empty', '-qm', 'parallel change')
            self.base = self.git(self.repo, 'rev-parse', 'HEAD')
            self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.base)
            self.record['timing'] = dict(run_id='1' * 32, stages=[])
            with self.assertRaises(errors.Blocked) as changed:
                self.invoke()
            self.assertEqual(changed.exception.code, 'base_changed')
            with (patch.object(selection, 'validate'), patch.object(selection, 'current_base', return_value=self.base),
                  patch.object(verification, 'remote_branch_head', return_value='')):
                worker.recover_base(self.root, self.key, self.record, self.state)
        self.assert_dns_retry_reverifies(advance)
        self.git(self.path, 'merge-base', '--is-ancestor', self.base, self.remote)
        self.assertEqual(self.record['base_recoveries'], 1)
        self.assertEqual(self.record['used_rework_attempts'], 0)

    def test_dns_retry_reverifies_after_environment_changes(self):
        with patch.dict(os.environ, LANG='C'):
            self.assert_dns_retry_reverifies(lambda: os.environ.update(LANG='en_US.UTF-8'))

    def test_dns_retry_reverifies_after_registered_command_changes(self):
        def change_command():
            self.test += ' && true'
            context.PROJECT['test_commands'] = [self.test]

        self.assert_dns_retry_reverifies(change_command)

    def test_initial_failure_automatically_repairs_and_spends_last_attempt(self):
        self.record['used_rework_attempts'] = 4
        self.fail_test = True
        result = dict(outcome='done', reason='none', code_defect=True, report='regression')
        with patch.object(codex, 'execute', return_value=(result, 'logs')) as diagnose:
            self.invoke(once=True)
            self.assertEqual(self.record['status'], 'retry_pending', self.record)
            rejected = self.record['repair_from']
            self.assertTrue(diagnose.call_args.args[2]['report_only'])
            self.assertFalse((self.root / 'notifications.json').exists())
            self.fail_test = False
            self.invoke(once=True)
        self.assertEqual(self.record['status'], 'done', self.record)
        self.assertEqual(self.record['used_rework_attempts'], 5)
        self.assertEqual(self.git(self.path, 'rev-parse', 'HEAD^'), rejected)
        self.assertEqual(self.events.count('test'), 2)
        self.assertEqual(self.record['pr'], 12)

    def test_parallel_base_moves_during_first_test_and_preparation_can_resume(self):
        original = self.supervised

        def parallel(*args):
            code = original(*args)
            if self.events[-1] == 'test' and self.events.count('test') == 1:
                (self.repo / 'parallel.txt').write_text('other issue')
                self.git(self.repo, 'add', 'parallel.txt')
                self.git(self.repo, 'commit', '-qm', 'parallel')
                self.base = self.git(self.repo, 'rev-parse', 'HEAD')
                self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.base)
            return code

        self.supervised = parallel
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'retry_pending', self.record)
        self.assertFalse(self.remote)
        self.assertFalse((self.root / 'notifications.json').exists())
        original_head = self.record['local_candidate']
        with patch.object(worker.rework, 'begin', side_effect=errors.Blocked('operation')):
            self.invoke(once=True)
        self.assertNotIn('transaction', self.record)
        with (patch.object(repository, 'check_state_location'), patch.object(selection, 'validate'),
              patch.object(verification, 'remote_branch_head', return_value='')):
            worker.retry(self.root, self.key)
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'done', self.record)
        self.assertEqual(self.record['base_recoveries'], 1)
        self.assertEqual(self.record['used_rework_attempts'], 0)
        self.assertEqual(self.events.count('agent'), 1)
        self.assertEqual(self.events.count('test'), 2)
        self.assertEqual(self.events.count('push'), 1)
        self.assertEqual(self.events.count('pr'), 1)
        self.git(self.path, 'merge-base', '--is-ancestor', original_head, self.remote)
        self.git(self.path, 'merge-base', '--is-ancestor', self.base, self.remote)

    def test_initial_conflict_preserves_implementation_and_charges_one_edit(self):
        self.fail_push = True
        self.invoke(once=True)
        old = self.record['local_candidate']
        (self.repo / 'code.py').write_text('print("parallel")\n')
        self.git(self.repo, 'add', 'code.py')
        self.git(self.repo, 'commit', '-qm', 'parallel')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', self.base)
        self.fail_push = False
        worker.retry(self.root, self.key)
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'retry_pending', self.record)
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'done', self.record)
        self.assertEqual(self.record['used_rework_attempts'], 1)
        self.assertEqual(self.events.count('agent'), 1)
        self.assertEqual(self.events.count('resolve'), 1)
        self.assertEqual(self.git(self.path, 'rev-parse', 'HEAD^1'), old)
        self.assertEqual(self.git(self.path, 'rev-parse', 'HEAD^2'), self.base)

    def test_diagnosed_environment_preserves_manual_recovery_without_edit(self):
        self.fail_test = True
        failure = dict(probe='manual', command='test', diagnostic='denied',
                       comparison='isolated control denied', action='restore tool')
        result = dict(outcome='blocked', reason='environment', code_defect=False,
                      environment_failure=failure, report='environment')
        with patch.object(codex, 'execute', return_value=(result, 'logs')):
            self.invoke(once=True)
        self.assertEqual(self.record['environment_failure'], failure)
        with self.assertRaises(errors.Blocked):
            worker.retry(self.root, self.key)
        worker.retry(self.root, self.key, environment_fix='restored and checked')
        self.fail_test = False
        self.invoke(once=True)
        self.assertEqual(self.record['status'], 'done')
        self.assertEqual(self.events.count('agent'), 1)
        self.assertEqual(self.record.get('used_rework_attempts', 0), 0)

    def test_initial_limit_never_starts_sixth_edit(self):
        self.record['used_rework_attempts'] = 5
        self.fail_test = True
        result = dict(outcome='done', reason='none', code_defect=True, report='regression')
        with patch.object(codex, 'execute', return_value=(result, 'logs')):
            self.invoke(once=True)
        self.assertEqual(self.record['reason'], 'rework_limit')
        self.assertEqual(self.events.count('agent'), 1)
        self.assertFalse(self.remote)

    def test_explicit_repair_creates_and_verifies_a_successor(self):
        self.fail_test = True
        with self.assertRaises(errors.Blocked):
            self.invoke()
        rejected = self.record['local_candidate']
        self.record.update(status='blocked', reason='tests')
        storage.save(self.root / 'state.json', self.state)

        worker.retry(self.root, self.key, repair_code=True)
        self.state = storage.load_state(self.root)
        self.record = self.state[self.key]
        self.assertEqual(self.record['repair_from'], rejected)
        self.assertEqual(self.record['repair_checks'][0]['head'], rejected)
        self.assertFalse(self.record['local_candidate'])
        self.fail_test = False
        self.invoke()

        self.assertEqual(self.events.count('agent'), 2)
        self.assertNotEqual(self.remote, rejected)
        self.assertEqual(self.git(self.path, 'rev-parse', 'HEAD^'), rejected)
        self.assertTrue(checks.same_result(self.record, self.remote, self.base))

    def test_unknown_remote_tip_change_blocks_even_when_ancestor(self):
        self.fail_push = True
        with self.assertRaisesRegex(RuntimeError, 'push failed'):
            self.invoke()
        self.assertEqual(self.record['runner_checks']['push_remote'], '')
        self.remote = self.base
        self.fail_push = False
        self.events.clear()

        with self.assertRaises(errors.Blocked) as changed:
            self.invoke()
        self.assertEqual(changed.exception.code, 'sha')
        self.assertEqual(self.events, [])

    def test_head_changed_by_test_cannot_be_published(self):
        self.move_head = True
        with self.assertRaises(errors.Blocked) as raised:
            self.invoke()
        self.assertEqual(raised.exception.code, 'sha')
        self.assertFalse(self.remote)
        self.assertNotIn('runner_checks', self.record)

    def test_reviewer_gets_runner_results_from_exact_revision(self):
        self.invoke()
        self.path = self.root / 'worktrees' / 'pr-12-review'
        self.git(self.repo, 'worktree', 'add', '--detach', str(self.path), self.remote)
        self.key = 'review'
        self.record = self.state[self.key] = dict(role='reviewer', number=12, head=self.remote, base=self.base)
        self.events.clear()

        with patch.object(verification, 'verify_result', return_value={}):
            self.invoke()
        self.assertEqual(self.events, ['preflight', 'setup', 'test', 'agent'])
        self.assertTrue(checks.same_result(self.record, self.remote, self.base))
        self.assertFalse(checks.same_result(self.record, self.remote, 'a' * 40))
        context.PROJECT['test_commands'] = ['false']
        self.assertFalse(checks.same_result(self.record, self.remote, self.base))
