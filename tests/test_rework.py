"""기준 갱신 재작업·승인·재시작 경계를 외부 서비스 없이 검증한다."""
from contextlib import ExitStack
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_runner.execution import codex, prompts, worker
from agent_runner.github import client as github, lifecycle, repository, selection, verification
from agent_runner.notifications import mail
from agent_runner.projects import context
from agent_runner.runtime import errors as failures, state as storage, system


class ReworkTests(unittest.TestCase):
    def setUp(self):
        context.set_project(dict(repo='example/project', actor='example', base_branch='release',
                                 required_checks=[], auto_merge=True))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / 'worktrees' / 'issue-9'
        self.pr = dict(number=10, state='open', draft=False, merged=False, mergeable=True,
                       user={'login': 'example'}, body='Closes #9',
                       head=dict(sha='a' * 40, ref='codex/issue-9-local-agent',
                                 repo=dict(full_name=context.REPO)),
                       base=dict(sha='b' * 40, ref='release'))
        self.state = {'coder': dict(role='coder', number=9, pr=10, grant=1, status='done',
                                    head=self.pr['head']['sha'], base='c' * 40,
                                    worktree=str(self.path))}
        self.behind = 1
        self.grant = 1
        self.review_grant = None

    def api(self, endpoint):
        if '/compare/' in endpoint:
            return {'behind_by': self.behind, 'status': 'diverged' if self.behind else 'ahead'}
        if '/issues/' in endpoint:
            return {'state': 'open'}
        return copy.deepcopy(self.pr)

    def pages(self, endpoint):
        return [] if '/issues?' in endpoint else [copy.deepcopy(self.pr)]

    def mocked_github(self):
        stack = ExitStack()
        stack.enter_context(patch.object(github, 'api', side_effect=self.api))
        stack.enter_context(patch.object(github, 'pages', side_effect=self.pages))
        stack.enter_context(patch.object(selection, 'label_authorization',
                                        side_effect=lambda n, label, **kw: self.grant if n == 9 else self.review_grant))
        return stack

    def candidate(self):
        with self.mocked_github():
            return list(selection.candidates(self.state))

    def test_behind_managed_pr_runs_coder_before_new_independent_review(self):
        key, task = self.candidate()[0]
        self.assertEqual(task['role'], 'coder')
        self.assertEqual((task['number'], task['pr'], task['grant']), (9, 10, 1))
        self.assertEqual(task['rework_reason'], 'behind')
        self.assertEqual(task['rework_attempt'], 1)
        self.assertEqual(task['source_key'], 'coder')
        self.assertEqual(task['worktree'], str(self.path))
        self.state[key] = dict(task, status='done', head='d' * 40)
        self.state['coder']['superseded_by'] = key
        self.pr['head']['sha'] = 'd' * 40
        self.behind = 0
        _, review = self.candidate()[0]
        self.assertEqual(review['role'], 'reviewer')
        self.assertEqual((review['head'], review['base']), ('d' * 40, 'b' * 40))
        self.assertNotIn('review_verified', review)

    def test_conflict_is_distinct_from_clean_behind_and_base_change_alone(self):
        self.pr['mergeable'] = False
        self.assertEqual(self.candidate()[0][1]['rework_reason'], 'conflict')
        self.pr['mergeable'] = True
        self.behind = 0
        self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')
        for status in ('blocked', 'unstable', 'unknown'):
            self.pr['mergeable_state'] = status
            self.assertEqual(self.candidate()[0][1]['role'], 'reviewer')

    def test_review_only_revoked_or_external_head_never_authorizes_coder(self):
        for change in ('review_only', 'revoked', 'head', 'branch'):
            with self.subTest(change=change):
                saved = copy.deepcopy(self.state), copy.deepcopy(self.pr), self.grant
                if change == 'review_only':
                    self.state = {}
                    self.review_grant = 2
                elif change == 'revoked':
                    self.grant = None
                elif change == 'head':
                    self.pr['head']['sha'] = 'e' * 40
                else:
                    self.pr['head']['ref'] = 'manual-branch'
                self.assertFalse(any(t['role'] == 'coder' for _, t in self.candidate()))
                self.state, self.pr, self.grant = saved
                self.review_grant = None

    def test_failed_rework_is_not_repeated_even_after_base_changes_and_restart(self):
        key, task = self.candidate()[0]
        self.state[key] = dict(task, status='blocked', reason='tests')
        storage.save(self.root / 'state.json', self.state)
        self.state = storage.load_state(self.root)
        self.pr['base']['sha'] = 'f' * 40
        self.assertEqual(self.candidate(), [])

    def test_rework_locks_both_issue_and_pr_in_same_order_as_reviewer(self):
        _, task = self.candidate()[0]
        self.assertEqual(storage.task_resources(task, self.state), ['pr-10', 'issue-9'])
        self.assertEqual(storage.task_resources(dict(role='reviewer', number=10), self.state),
                         ['pr-10', 'issue-9'])

    def test_prompt_requires_existing_pr_merge_and_pre_push_checks(self):
        _, task = self.candidate()[0]
        text = prompts.prompt(task, self.path)
        for expected in ('PR #10', 'git merge --no-overwrite-ignore', task['head'], task['base'],
                         'push 직전', '승인', '새 PR', '강제 push'):
            self.assertIn(expected, text)

    def run_worker(self, execute):
        with self.mocked_github(), patch.object(repository, 'prerequisites'), \
                patch.object(system, 'on_ac_power', return_value=True), \
                patch.object(mail, 'send_mail', side_effect=AssertionError('mail forbidden')), \
                patch.object(codex, 'execute', side_effect=execute):
            worker.once(self.root)
        self.state = storage.load_state(self.root)

    def test_failure_retry_and_limit_survive_restart_with_reports_and_notifications(self):
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        calls = []

        def failed(*args, **kwargs):
            calls.append(args[2]['rework_attempt'])
            return dict(outcome='blocked', reason='tests', report='mock failure'), 'mock-logs'

        with patch.object(repository, 'prepare', return_value=self.path):
            for attempt in range(1, 4):
                if attempt > 1:
                    worker.retry(self.root, key)
                self.run_worker(failed)
                record = self.state[key]
                self.assertEqual((record['status'], record['reason'], record['rework_attempt']),
                                 ('blocked', 'tests', attempt))
                self.assertEqual(record['report_dir'], 'mock-logs')
                self.assertEqual(self.candidate(), [])
        self.assertEqual(calls, [1, 2, 3])
        with self.assertRaises(failures.Blocked) as error:
            worker.retry(self.root, key)
        self.assertEqual(error.exception.code, 'rework_limit')
        self.assertEqual(storage.load_state(self.root)[key], record)
        self.assertEqual(len(list((self.root / 'history').glob('*.json'))), 2)
        self.assertEqual(len(json.loads((self.root / 'notifications.json').read_text())), 3)
        self.assertNotIn('superseded_by', self.state['coder'])

    def test_successful_updates_cannot_reset_per_pr_limit(self):
        for attempt in range(1, 4):
            key, task = self.candidate()[0]
            self.assertEqual(task['rework_attempt'], attempt)
            self.state[task['source_key']]['superseded_by'] = key
            head = str(attempt) * 40
            self.state[key] = dict(task, status='done', head=head)
            self.pr['head']['sha'] = head
            self.pr['base']['sha'] = str(attempt + 3) * 40
        storage.save(self.root / 'state.json', self.state)
        key, task = self.candidate()[0]
        self.assertEqual(task['rework_attempt'], 4)
        with patch.object(codex, 'execute') as execute:
            self.run_worker(execute)
            execute.assert_not_called()
        self.assertEqual(self.state[key]['reason'], 'rework_limit')
        self.assertTrue((self.root / 'notifications.json').exists())
        self.assertEqual(self.candidate(), [])

    def test_pending_or_failed_rework_blocks_old_merge_retry_but_not_merged_cleanup(self):
        key, rework = self.candidate()[0]
        old = dict(role='reviewer', number=10, head=rework['head'], base=rework['base'],
                   verdict='clear', review_verified=True, worktree=str(self.path))
        state = dict(self.state, review=old)
        for status in ('running', 'blocked', 'retry_pending'):
            state[key] = dict(rework, status=status)
            with self.mocked_github(), patch.object(verification, 'ci_gate') as ci, \
                    self.assertRaises(failures.Blocked) as error:
                lifecycle.finalize(self.root, 'review', state)
            self.assertEqual(error.exception.code, 'review')
            ci.assert_not_called()
        self.pr.update(merged=True, state='closed', merge_commit_sha='f' * 40)
        with self.mocked_github(), patch('agent_runner.github.cleanup.cleanup') as cleanup, \
                patch.object(verification, 'ci_gate') as ci:
            lifecycle.finalize(self.root, 'review', state)
        cleanup.assert_called_once()
        ci.assert_not_called()
        self.assertEqual(old['cleanup'], 'done')

    def git(self, *args, cwd=None, check=True):
        result = subprocess.run(['git', *args], cwd=cwd or self.repo, text=True,
                                capture_output=True, check=check)
        return result.stdout.strip() if check else result

    def make_repo(self, conflict=False):
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        self.remote = self.root / 'remote.git'
        self.git('init', '--bare', '-q', str(self.remote))
        self.git('init', '-q', '-b', 'release')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.com')
        self.git('remote', 'add', 'origin', f'https://github.com/{context.REPO}.git')
        (self.repo / 'shared.txt').write_text('initial\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        initial = self.git('rev-parse', 'HEAD')
        self.git('worktree', 'add', '-b', self.pr['head']['ref'], str(self.path))
        (self.path / ('shared.txt' if conflict else 'coder.txt')).write_text('coder change\n')
        self.git('add', '.', cwd=self.path)
        self.git('commit', '-qm', 'PR B', cwd=self.path)
        head = self.git('rev-parse', 'HEAD', cwd=self.path)
        (self.repo / 'shared.txt').write_text('PR A merged\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'PR A merged first')
        base = self.git('rev-parse', 'HEAD')
        self.git('push', str(self.remote), 'release', self.pr['head']['ref'])
        self.git('fetch', str(self.remote), 'release:refs/remotes/origin/release')
        self.pr['head']['sha'], self.pr['base']['sha'] = head, base
        self.pr['mergeable'] = not conflict
        self.state['coder'].update(head=head, base=initial)

    def local_transport(self):
        real_run = system.run

        def run(*args, **kwargs):
            if args[:2] == ('git', 'fetch'):
                args = list(args)
                args[args.index('origin')] = str(self.remote)
            return real_run(*args, **kwargs)
        return patch.object(system, 'run', side_effect=run)

    def check_update_and_review(self, conflict):
        self.make_repo(conflict)
        context.PROJECT['auto_merge'] = False
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)
        executed = []

        def execute(root, key, task, path, state, slot=None):
            executed.append(task['role'])
            if task['role'] == 'coder':
                result = self.git('merge', '--no-edit', '--no-overwrite-ignore', task['base'], cwd=path, check=False)
                self.assertEqual(result.returncode, 1 if conflict else 0)
                if conflict:
                    self.assertIn('CONFLICT', result.stdout)
                    (path / 'shared.txt').write_text('PR A merged\ncoder change\n')
                    self.git('add', 'shared.txt', cwd=path)
                    self.git('commit', '-qm', 'resolve conflict', cwd=path)
                with self.mocked_github():
                    selection.rework_pr(task)
                self.git('push', str(self.remote), 'HEAD:refs/heads/' + self.pr['head']['ref'], cwd=path)
                self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=path)
                self.pr['mergeable'] = True
                self.behind = 0
            else:
                self.assertNotEqual(path, self.path)
                self.assertEqual(self.git('branch', '--show-current', cwd=path), '')
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.pr['head']['sha'])
            return dict(outcome='done', verdict='clear', report='mock verified'), 'mock-logs'

        with self.local_transport():
            self.run_worker(execute)
            self.assertEqual(self.state[key]['status'], 'done', self.state[key])
            self.assertEqual(self.state['coder']['superseded_by'], key)
            self.assertEqual(self.state[key]['previous_head'], task['head'])
            self.run_worker(execute)
        self.assertEqual(executed, ['coder', 'reviewer'])
        review = next(r for r in self.state.values() if r.get('role') == 'reviewer')
        self.assertTrue(review['review_verified'])
        self.assertEqual((review['head'], review['base']), (self.pr['head']['sha'], task['base']))
        self.assertNotEqual(review['head'], task['head'])
        self.assertEqual(self.git('status', '--porcelain', cwd=self.path), '')
        for sha in (task['head'], task['base']):
            self.git('merge-base', '--is-ancestor', sha, review['head'])
        with self.mocked_github(), self.assertRaisesRegex(RuntimeError, '최신 결과'):
            verification.verify_result(dict(role='reviewer', number=10, head=task['head'], base=task['base']), self.path)

    def test_clean_base_update_then_fresh_detached_review_in_temporary_git(self):
        self.check_update_and_review(conflict=False)

    def test_conflict_resolution_then_fresh_detached_review_in_temporary_git(self):
        self.check_update_and_review(conflict=True)

    def test_prepare_rechecks_grant_pr_identity_sha_and_preserves_dirty_files(self):
        self.make_repo()
        _, task = self.candidate()[0]
        saved = copy.deepcopy(self.pr)
        for change in ('grant', 'head', 'base', 'branch', 'closed', 'merged', 'dirty'):
            with self.subTest(change=change):
                if change == 'grant':
                    self.grant = None
                elif change in ('head', 'base'):
                    self.pr[change]['sha'] = 'f' * 40
                elif change == 'branch':
                    self.pr['head']['ref'] = 'manual'
                elif change == 'closed':
                    self.pr['state'] = 'closed'
                elif change == 'merged':
                    self.pr['merged'] = True
                else:
                    (self.path / 'keep.txt').write_text('preserve')
                with self.mocked_github(), self.local_transport(), self.assertRaises(failures.Blocked):
                    repository.prepare(self.root, task)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
                self.pr, self.grant = copy.deepcopy(saved), 1
        self.assertEqual((self.path / 'keep.txt').read_text(), 'preserve')

    def test_completion_rejects_missing_base_wrong_pr_or_external_change(self):
        self.make_repo()
        _, task = self.candidate()[0]
        self.git('commit', '--allow-empty', '-qm', 'missing base', cwd=self.path)
        self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=self.path)
        with self.mocked_github(), self.assertRaises(RuntimeError):
            verification.verify_result(task, self.path)
        self.git('merge', '--no-edit', task['base'], cwd=self.path)
        self.pr['head']['sha'] = self.git('rev-parse', 'HEAD', cwd=self.path)
        saved = copy.deepcopy(self.pr)
        for change in ('number', 'head', 'base', 'grant'):
            with self.subTest(change=change):
                if change == 'number':
                    self.pr['number'] = 11
                elif change == 'grant':
                    self.grant = None
                else:
                    self.pr[change]['sha'] = 'f' * 40
                with self.mocked_github(), self.assertRaises(RuntimeError):
                    verification.verify_result(task, self.path)
                self.pr, self.grant = copy.deepcopy(saved), 1

    def test_base_update_preserves_ignored_file_and_blocks_without_push(self):
        self.make_repo()
        (self.repo / 'private.txt').write_text('new tracked file\n')
        self.git('add', 'private.txt')
        self.git('commit', '-qm', 'base adds previously ignored name')
        self.git('push', str(self.remote), 'release')
        self.git('fetch', str(self.remote), 'release:refs/remotes/origin/release')
        self.pr['base']['sha'] = self.git('rev-parse', 'HEAD')
        (self.repo / '.git' / 'info' / 'exclude').write_text('private.txt\n')
        (self.path / 'private.txt').write_text('local fixture to preserve\n')
        key, task = self.candidate()[0]
        storage.save(self.root / 'state.json', self.state)

        with self.local_transport(), patch.object(codex, 'execute') as execute:
            self.run_worker(execute)
            execute.assert_not_called()
        self.assertEqual(self.state[key]['status'], 'blocked')
        self.assertEqual((self.path / 'private.txt').read_text(), 'local fixture to preserve\n')
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.path), task['head'])
        self.assertEqual(self.git('rev-parse', self.pr['head']['ref'], cwd=self.remote), task['head'])


if __name__ == '__main__':
    unittest.main()
